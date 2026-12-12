"""Registration, authentication, and account metadata endpoints."""

from __future__ import annotations

import base64
import binascii
import json
from asyncio import to_thread
from contextlib import aclosing
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import aiofiles

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.database.connection import POOL
from backend.database.models import Directory, File, User
from backend.database.models.file import SYSTEM_CLIPBOARD_FILE_NAME
from backend.database.models.user import UserAlreadyExistsError
from backend.database.state_store import MemoryManager
from backend.server.jwt_handler import OAuth2_scheme, get_current_user, get_current_username, get_session_hash, issue_session, revoke_session, verify_token
from hashlib import sha256
from hmac import compare_digest
from backend.server.security import hash_password, verify_password
from core.config import HOST, TRANSFER_PATH
from core.storage import Database, Storage
from core.discord_storage import Discord
from core.transfer import file_upload
from core.ingestion.queue import upload_manager, guard_disk_space
from core.utils import write_log

router: APIRouter = APIRouter()


class LoginRequest(BaseModel):
    """Credentials sent in the POST body instead of the URL query string."""

    username: str
    password: str


@router.post("/register")
async def register(user: User) -> JSONResponse:
    """Register a new user after validating and hashing the password."""

    user.verify()

    if await User.get(user.username):
        write_log("WARNING", Database, "AUTH", user.username, "Registration rejected: username already exists")
        raise HTTPException(status_code=400, detail="Username already registered")

    user.password = hash_password(user.password)
    try:
        await user.save()
    except UserAlreadyExistsError as error:
        write_log("WARNING", Database, "AUTH", user.username, "Registration rejected: username already exists")
        raise HTTPException(status_code=400, detail="Username already registered") from error

    # New accounts receive their hidden clipboard file during registration.
    # The first-open fallback below remains temporarily for accounts created
    # before this initialization was added.
    try:
        async with _clipboard_lock(user.username):
            existing_clipboard = await to_thread(_get_clipboard_file_sync, user.username)
            if existing_clipboard is None:
                await _write_clipboard_document(user.username, [], None)
    except Exception as error:
        # Do not leave a valid account unusable if the external storage provider
        # is temporarily unavailable. Opening Clipboard later retries creation.
        write_log(
            "ERROR",
            Database,
            "CLIPBOARD INIT",
            user.username,
            f"Could not initialize clipboard during registration: {type(error).__name__}: {error}",
        )

    write_log("INFO", Database, "AUTH", user.username, "Account registration completed")
    return JSONResponse({"message": "User registered successfully"})


@router.post("/login")
async def login(credentials: LoginRequest, request: Request) -> tuple[dict[str, str], dict[str, str | int]]:
    """Authenticate a user and return its token plus minimal Home bootstrap metadata."""

    username = credentials.username
    password = credentials.password

    user: User | None = await User.get_from_database(username)

    if not user or not await to_thread(verify_password, password, user.password):
        write_log("WARNING", Database, "AUTH", username, "Login rejected: invalid username or password")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # A successful login is an explicit cache-rebuild event. MemoryManager.set(User)
    # reloads the account's complete directory/file metadata from PostgreSQL.
    await MemoryManager.set(f"user:{user.username}", user)
    await File.purge_expired(user.username)

    access_token, session_id = await issue_session(user.username, request.headers.get("user-agent", ""))

    write_log("INFO", Database, "AUTH", user.username, "Login successful; durable device session created")
    home_directory = await user.home
    return (
        {
            "message": "Login successful",
            "access_token": access_token,
            "token_type": "bearer",
            "session_id": session_id,
        }, {
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "home_directory_id": home_directory.id,
            "home_directory_count": user.home_directory_count,
            "home_file_count": user.home_file_count,
            "favorite_file_count": user.favorite_file_count,
            "favorite_folder_count": user.favorite_folder_count,
        }
    )


@router.post("/logout")
async def logout(token: str = Depends(OAuth2_scheme)) -> JSONResponse:
    """Revoke session-bound private stream and download links for this login."""

    username = verify_token(token)
    if username is None:
        write_log("INFO", Database, "AUTH", "unknown", "Logout request used an already expired or invalid session")
        return JSONResponse({"message": "Session already expired"})

    await revoke_session(token, username)
    write_log("INFO", Database, "AUTH", username, "Session revoked; signed out")
    return JSONResponse({"message": "Signed out"})


def _session_public_id(token_hash: str) -> str:
    # Separate display identifiers from stored authentication hashes.
    return sha256(("storelimitless-session:" + token_hash).encode("utf-8")).hexdigest()


def _list_device_sessions(username: str, current_hash: str):
    with POOL.connection() as connection:
        rows = connection.execute(
            "SELECT token_hash, created_at, user_agent FROM public.device_sessions WHERE username = %s ORDER BY created_at DESC",
            (username,),
        ).fetchall()
    return [
        {"id": _session_public_id(str(row["token_hash"])),
         "current": compare_digest(str(row["token_hash"]), current_hash),
         "created_at": row["created_at"], "user_agent": row["user_agent"] or ""}
        for row in rows
    ]


@router.get("/sessions")
async def list_device_sessions(username: str = Depends(get_current_username), token: str = Depends(OAuth2_scheme)):
    return {"sessions": await to_thread(_list_device_sessions, username, get_session_hash(token))}


def _revoke_other_devices(username: str, current_hash: str, public_id: str | None):
    with POOL.connection() as connection:
        # Serialize management operations with login (which locks the user
        # row) so two devices revoking each other cannot deadlock on session rows.
        connection.execute("SELECT username FROM public.users WHERE username = %s FOR UPDATE", (username,)).fetchone()
        # Authorize the current session again inside the transaction, then
        # restrict every deletion to the authenticated account and other sessions.
        current = connection.execute(
            "SELECT token_hash FROM public.device_sessions WHERE username = %s AND token_hash = %s FOR SHARE",
            (username, current_hash),
        ).fetchone()
        if current is None:
            raise HTTPException(401, "Session has ended")
        if public_id is None:
            connection.execute(
                "DELETE FROM public.device_sessions WHERE username = %s AND token_hash <> %s",
                (username, current_hash),
            )
        else:
            rows = connection.execute(
                "SELECT token_hash FROM public.device_sessions WHERE username = %s AND token_hash <> %s",
                (username, current_hash),
            ).fetchall()
            target = next((str(row["token_hash"]) for row in rows
                           if compare_digest(_session_public_id(str(row["token_hash"])), public_id)), None)
            if target is None:
                raise HTTPException(404, "Other session not found")
            connection.execute("DELETE FROM public.device_sessions WHERE username = %s AND token_hash = %s AND token_hash <> %s",
                               (username, target, current_hash))
        connection.commit()


@router.delete("/sessions/others")
async def revoke_other_sessions(username: str = Depends(get_current_username), token: str = Depends(OAuth2_scheme)):
    await to_thread(_revoke_other_devices, username, get_session_hash(token), None)
    return {"message": "Other sessions signed out"}


@router.delete("/sessions/{session_id}")
async def revoke_device_session(session_id: str, username: str = Depends(get_current_username), token: str = Depends(OAuth2_scheme)):
    if len(session_id) != 64 or any(char not in "0123456789abcdef" for char in session_id):
        raise HTTPException(404, "Session not found")
    await to_thread(_revoke_other_devices, username, get_session_hash(token), session_id)
    return {"message": "Session signed out"}


@router.get("/metadata")
async def get_metadata(user: User = Depends(get_current_user)) -> JSONResponse:
    """Return account metadata. Add future account-level metadata fields here."""

    active_files: list[File] = await File.get_all(user.username)
    trashed_files: list[File] = await File.get_all(user.username, trash=True)
    storage_used_bytes: int = sum(max(0, int(file.size or 0)) for file in (*active_files, *trashed_files))
    return JSONResponse({"storage_used_bytes": storage_used_bytes})


@router.delete("/cache")
async def clear_transfer_cache(user: User = Depends(get_current_user)) -> JSONResponse:
    """Clear reusable downloaded storage chunks only on a LOCAL backend."""

    if HOST != "LOCAL":
        raise HTTPException(status_code=403, detail="Cache clearing is available only on a local backend.")
    cleared_files, cleared_bytes = await Storage.clear_cache()
    write_log(
        "INFO",
        Database,
        "CACHE",
        user.username,
        f"Cleared {cleared_files} downloaded cache chunks ({cleared_bytes} bytes)",
    )
    return JSONResponse({
        "cleared_files": cleared_files,
        "cleared_bytes": cleared_bytes,
    })



# The clipboard is one hidden JSON text file per account in /home. Each
# entry is an object with its own UUID and timestamp, so create/copy/delete
# operations rewrite the same stored file instead of creating database rows.
CLIPBOARD_IMAGE_MIME_TYPES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
}


class ClipboardAttachment(BaseModel):
    """One independent attachment in a composite clipboard entry."""

    file_data: str
    mime_type: str | None = None
    name: str | None = None


class ClipboardCreateRequest(BaseModel):
    """A composite text/title/attachments entry or a backward-compatible legacy clip."""

    content: str | None = None
    title: str | None = None
    attachments: list[ClipboardAttachment] | None = None
    image_data: str | None = None
    file_data: str | None = None
    mime_type: str | None = None
    name: str | None = None


MAX_CLIPBOARD_ATTACHMENTS = 20


def _validate_clipboard_image(image_data: str) -> tuple[str, int]:
    """Validate a base64 data URL and return its MIME type and decoded size."""

    header, separator, encoded = image_data.partition(",")
    prefix = "data:"
    suffix = ";base64"
    if not separator or not header.startswith(prefix) or not header.endswith(suffix):
        raise HTTPException(status_code=400, detail="Clipboard image must use a base64 image data URL")

    mime_type = header[len(prefix):-len(suffix)].lower()
    signature = CLIPBOARD_IMAGE_MIME_TYPES.get(mime_type)
    if signature is None:
        raise HTTPException(status_code=415, detail="Clipboard images must be PNG, JPEG, or WebP")

    if not encoded:
        raise HTTPException(status_code=400, detail="Clipboard image data is empty")

    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Clipboard image data is not valid base64") from error

    if not image_bytes:
        raise HTTPException(status_code=400, detail="Clipboard image data is empty")
    if len(image_bytes) > MAX_CLIPBOARD_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Clipboard files must be 10 MB or smaller")
    if base64.b64encode(image_bytes).decode("ascii") != encoded:
        raise HTTPException(status_code=400, detail="Clipboard image data is not canonical base64")

    if mime_type == "image/webp":
        valid_signature = len(image_bytes) >= 12 and image_bytes.startswith(signature) and image_bytes[8:12] == b"WEBP"
    else:
        valid_signature = image_bytes.startswith(signature)
    if not valid_signature:
        raise HTTPException(status_code=400, detail="Clipboard image content does not match its MIME type")

    return mime_type, len(image_bytes)


MAX_CLIPBOARD_FILE_BYTES = 10_000_000


def _validate_clipboard_file(file_data: str) -> tuple[str, int]:
    """Validate an arbitrary base64 data URL and enforce the 10 MiB per-file maximum."""

    header, separator, encoded = file_data.partition(",")
    if not separator or not header.startswith("data:") or not header.endswith(";base64"):
        raise HTTPException(status_code=400, detail="Clipboard files must use a base64 data URL")

    mime_type = header[5:-7].strip().lower()
    mime_parts = mime_type.split("/", 1)
    mime_token_characters = "!#$&^_.+-"
    if len(mime_parts) != 2 or any(
            not part or not all(character.isascii() and (character.isalnum() or character in mime_token_characters) for character in part)
            for part in mime_parts
    ):
        raise HTTPException(status_code=400, detail="Clipboard file MIME type is invalid")
    if not encoded:
        raise HTTPException(status_code=400, detail="Clipboard file data is empty")

    # Reject an obviously oversized encoded payload before allocating decoded bytes.
    maximum_encoded_length = ((MAX_CLIPBOARD_FILE_BYTES + 2) // 3) * 4
    if len(encoded) > maximum_encoded_length:
        raise HTTPException(status_code=413, detail="Clipboard files must be 10 MB or smaller")

    try:
        file_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Clipboard file data is not valid base64") from error

    if not file_bytes:
        raise HTTPException(status_code=400, detail="Clipboard file data is empty")
    if len(file_bytes) > MAX_CLIPBOARD_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Clipboard files must be 10 MB or smaller")
    if base64.b64encode(file_bytes).decode("ascii") != encoded:
        raise HTTPException(status_code=400, detail="Clipboard file data is not canonical base64")

    image_signature = CLIPBOARD_IMAGE_MIME_TYPES.get(mime_type)
    if image_signature is not None:
        if mime_type == "image/webp":
            valid_signature = len(file_bytes) >= 12 and file_bytes.startswith(image_signature) and file_bytes[8:12] == b"WEBP"
        else:
            valid_signature = file_bytes.startswith(image_signature)
        if not valid_signature:
            raise HTTPException(status_code=400, detail="Clipboard file content does not match its image MIME type")

    if mime_type == "application/pdf" and not file_bytes.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Clipboard PDF content does not match its MIME type")

    return mime_type, len(file_bytes)


def _get_clipboard_file_sync(username: str) -> File | None:
    """Read the single active clipboard file's metadata from the existing files table."""

    with POOL.connection() as connection:
        row = connection.execute(
            """
            SELECT f.id, f.directory_id, f.name, f.type, f.size, f.modified_at,
                   f.deleted_at, f.username, f.public_slug,
                   COALESCE(cardinality(fl.links), 0) AS total_parts
            FROM public.files AS f
            INNER JOIN public.directories AS d
                ON d.id = f.directory_id AND d.username = f.username
            LEFT JOIN public.file_links AS fl ON fl.file_id = f.id
            WHERE f.username = %s
              AND d.path = '/home'
              AND f.name = %s
              AND f.deleted_at IS NULL
            ORDER BY f.id DESC
            LIMIT 1;
            """,
            (username, SYSTEM_CLIPBOARD_FILE_NAME),
        ).fetchone()

    if row is None:
        return None
    return File(
        **{
            **row,
            "links": [],
            "links_loaded": False,
            "cached_part_count": int(row.get("total_parts") or 0),
        }
    )


def _get_clipboard_home_sync(username: str) -> int:
    """Return the user's home directory ID for the clipboard document."""

    with POOL.connection() as connection:
        directory = connection.execute(
            """
            SELECT id
            FROM directories
            WHERE username = %s AND path = '/home' AND deleted_at IS NULL
            LIMIT 1;
            """,
            (username,),
        ).fetchone()

    if directory is None:
        raise RuntimeError("The user's home directory could not be found")

    return int(directory["id"])


async def _read_clipboard_document(file: File) -> list[dict[str, object]]:
    """Download and decode the account's clipboard document from Discord storage."""

    await file.ensure_links()
    total_size = max(0, int(file.size or 0))
    chunk_size = int(Discord.MAX_SIZE)

    # Clipboard metadata is necessarily decoded as one JSON document, but the
    # storage parts are copied into exactly one bounded accumulator rather than
    # retained as a list and then joined into a second complete-file allocation.
    from core.resources.manager import resource_manager

    async with resource_manager.reservation(
        total_size * 2 + 256 * 1024,
        category="clipboard_document_decode",
        priority=55,
    ):
        raw_buffer = bytearray()
        for part_index in range(len(file.links)):
            expected_size = min(chunk_size, max(0, total_size - part_index * chunk_size))
            part = await file.download_part(part_index, expected_size)
            if len(raw_buffer) + len(part) > total_size:
                raise ValueError("The clipboard file contains more bytes than its metadata declares")
            raw_buffer.extend(part)
            del part

        if len(raw_buffer) != total_size:
            raise ValueError("The clipboard file is incomplete")

        document_bytes = bytes(raw_buffer)
        del raw_buffer
        document = json.loads(document_bytes.decode("utf-8"))
        del document_bytes
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ValueError("The clipboard file has an unsupported format")

    raw_items = document.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("The clipboard file does not contain a valid entries list")

    items: list[dict[str, object]] = []
    for value in raw_items:
        if not isinstance(value, dict):
            continue
        item_id = value.get("id")
        created_at = value.get("created_at")
        entry_type = str(value.get("type") or "text")
        if not isinstance(item_id, str) or not isinstance(created_at, str):
            continue

        if entry_type == "entry":
            content = value.get("content")
            title = value.get("title")
            raw_attachments = value.get("attachments")
            if not isinstance(content, str) or not isinstance(raw_attachments, list):
                continue
            if title is not None and not isinstance(title, str):
                continue

            attachments: list[dict[str, object]] = []
            for attachment in raw_attachments[:MAX_CLIPBOARD_ATTACHMENTS]:
                if not isinstance(attachment, dict):
                    continue
                file_data = attachment.get("file_data")
                if not isinstance(file_data, str):
                    continue
                try:
                    mime_type, size = _validate_clipboard_file(file_data)
                except HTTPException:
                    continue
                stored_mime_type = str(attachment.get("mime_type") or mime_type).lower()
                if stored_mime_type != mime_type:
                    continue
                attachments.append({
                    "file_data": file_data,
                    "mime_type": mime_type,
                    "size": size,
                    "name": str(attachment.get("name") or "Clipboard file")[:255],
                })

            if not content.strip() and not attachments:
                continue
            normalized_title = str(title or "").strip()[:255]
            items.append({
                "id": item_id,
                "type": "entry",
                "title": normalized_title or None,
                "content": content,
                "attachments": attachments,
                "created_at": created_at,
            })
            continue

        if entry_type == "image":
            image_data = value.get("image_data")
            if not isinstance(image_data, str):
                continue
            try:
                mime_type, image_size = _validate_clipboard_image(image_data)
            except HTTPException:
                continue
            stored_mime_type = str(value.get("mime_type") or mime_type).lower()
            if stored_mime_type != mime_type:
                continue
            name = str(value.get("name") or "Clipboard image")[:255]
            items.append({
                "id": item_id,
                "type": "image",
                "image_data": image_data,
                "mime_type": mime_type,
                "size": image_size,
                "name": name,
                "created_at": created_at,
            })
            continue

        if entry_type == "file":
            file_data = value.get("file_data")
            if not isinstance(file_data, str):
                continue
            try:
                mime_type, size = _validate_clipboard_file(file_data)
            except HTTPException:
                continue
            stored_mime_type = str(value.get("mime_type") or mime_type).lower()
            if stored_mime_type != mime_type:
                continue
            name = str(value.get("name") or "Clipboard file")[:255]
            items.append({
                "id": item_id,
                "type": "file",
                "file_data": file_data,
                "mime_type": mime_type,
                "size": size,
                "name": name,
                "created_at": created_at,
            })
            continue

        content = value.get("content")
        if not isinstance(content, str):
            continue
        items.append({
            "id": item_id,
            "type": "text",
            "content": content,
            "created_at": created_at,
        })

    return items


async def _write_clipboard_document(username: str, items: list[dict[str, object]], file: File | None) -> File:
    """Create the account's clipboard file once, then replace its contents on later edits."""

    payload = json.dumps(
        {"version": 1, "username": username, "items": items},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    file_path = TRANSFER_PATH / username / "clipboard" / uuid4().hex / SYSTEM_CLIPBOARD_FILE_NAME
    async with upload_manager.file_task_slot(
        label=SYSTEM_CLIPBOARD_FILE_NAME, username=username,
        size=len(payload), root=file_path.parent, source_type="clipboard",
    ):
        file_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            async with aiofiles.open(file_path, "wb") as output:
                guard_disk_space(len(payload))
                await output.write(payload)

            if file is None:
                directory_id = await to_thread(_get_clipboard_home_sync, username)
                file = File(
                    directory_id=directory_id,
                    name=SYSTEM_CLIPBOARD_FILE_NAME,
                    type="application/json",
                    size=0,
                    modified_at=datetime.now(timezone.utc),
                    links=[],
                    username=username,
                )
                async with aclosing(file_upload(
                        file,
                        file_path,
                        queue_slot_held=True,
                        total_size=len(payload),
                )) as upload_stream:
                    async for _ in upload_stream:
                        pass
            else:
                previous_links = list(file.links)
                previous_size = int(file.size or 0)
                previous_modified_at = file.modified_at
                file.links = []
                file.size = 0
                try:
                    async with aclosing(file_upload(
                            file,
                            file_path,
                            intermediate=True,
                            queue_slot_held=True,
                            total_size=len(payload),
                    )) as upload_stream:
                        async for _ in upload_stream:
                            pass

                    file.modified_at = datetime.now(timezone.utc)
                    await file.update()
                except Exception:
                    file.links = previous_links
                    file.size = previous_size
                    file.modified_at = previous_modified_at
                    raise

            return file
        finally:
            file_path.unlink(missing_ok=True)
            try:
                file_path.parent.rmdir()
            except OSError:
                pass


def _clipboard_lock(username: str):
    """Return a state-store lock so concurrent clients cannot overwrite each other's changes."""

    return MemoryManager.lock(
        "clipboard:file:" + username,
        timeout=300,
        blocking_timeout=300,
    )


@router.get("/clipboard")
async def list_clipboard_items(user: User = Depends(get_current_user)) -> dict[str, list[dict[str, object]]]:
    """Read entries from one account-owned file; initialize that file empty on first use."""

    async with _clipboard_lock(user.username):
        file = await to_thread(_get_clipboard_file_sync, user.username)
        if file is None:
            await _write_clipboard_document(user.username, [], None)
            file = await to_thread(_get_clipboard_file_sync, user.username)

        if file is None:
            raise HTTPException(status_code=502, detail="The clipboard file could not be initialized")

        try:
            items = await _read_clipboard_document(file)
        except Exception as error:
            write_log("ERROR", Database, "CLIPBOARD", user.username, f"Could not read clipboard file: {type(error).__name__}: {error}")
            raise HTTPException(status_code=502, detail="The stored clipboard file could not be read") from error

    return {"items": items}


def _build_clipboard_entry(
        request: ClipboardCreateRequest,
        item_id: str,
        created_at: str,
) -> dict[str, object]:
    """Validate and normalize either a composite entry or a legacy single-item request."""

    is_composite = request.title is not None or request.attachments is not None
    has_text = request.content is not None
    has_image = request.image_data is not None
    has_file = request.file_data is not None

    if is_composite:
        if has_image or has_file:
            raise HTTPException(status_code=400, detail="Use attachments for files in a composite clipboard entry")
        title = str(request.title or "").strip()
        if len(title) > 255:
            raise HTTPException(status_code=400, detail="Clipboard titles must be 255 characters or fewer")
        content = request.content or ""
        requested_attachments = request.attachments or []
        if len(requested_attachments) > MAX_CLIPBOARD_ATTACHMENTS:
            raise HTTPException(
                status_code=413,
                detail=f"A clipboard entry can contain at most {MAX_CLIPBOARD_ATTACHMENTS} attachments",
            )

        attachments: list[dict[str, object]] = []
        for attachment in requested_attachments:
            mime_type, size = _validate_clipboard_file(attachment.file_data)
            if attachment.mime_type and attachment.mime_type.strip().lower() != mime_type:
                raise HTTPException(status_code=400, detail="Clipboard attachment MIME type does not match its data URL")
            attachments.append({
                "file_data": attachment.file_data,
                "mime_type": mime_type,
                "size": size,
                "name": str(attachment.name or "Clipboard file").strip()[:255] or "Clipboard file",
            })

        if not content.strip() and not attachments:
            raise HTTPException(status_code=400, detail="Add text or at least one attachment before saving")
        return {
            "id": item_id,
            "type": "entry",
            "title": title or None,
            "content": content,
            "attachments": attachments,
            "created_at": created_at,
        }

    if sum((has_text, has_image, has_file)) != 1:
        raise HTTPException(status_code=400, detail="Provide exactly one clipboard text, image, or file")

    if has_image:
        mime_type, image_size = _validate_clipboard_image(request.image_data or "")
        item = {
            "id": item_id,
            "type": "image",
            "image_data": request.image_data or "",
            "mime_type": mime_type,
            "size": image_size,
            "name": str(request.name or "Clipboard image").strip()[:255] or "Clipboard image",
            "created_at": created_at,
        }
    elif has_file:
        mime_type, size = _validate_clipboard_file(request.file_data or "")
        if request.mime_type and request.mime_type.strip().lower() != mime_type:
            raise HTTPException(status_code=400, detail="Clipboard file MIME type does not match its data URL")
        item = {
            "id": item_id,
            "type": "file",
            "file_data": request.file_data or "",
            "mime_type": mime_type,
            "size": size,
            "name": str(request.name or "Clipboard file").strip()[:255] or "Clipboard file",
            "created_at": created_at,
        }
    else:
        content = request.content or ""
        if not content.strip():
            raise HTTPException(status_code=400, detail="Clipboard text cannot be empty")
        item = {
            "id": item_id,
            "type": "text",
            "content": content,
            "created_at": created_at,
        }
    return item


@router.post("/clipboard", status_code=201)
async def create_clipboard_item(
        request: ClipboardCreateRequest,
        user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Append one clipboard entry by rewriting the user's single clipboard file."""

    item = _build_clipboard_entry(
        request,
        item_id=str(uuid4()),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    async with _clipboard_lock(user.username):
        file = await to_thread(_get_clipboard_file_sync, user.username)
        items = await _read_clipboard_document(file) if file is not None else []
        await _write_clipboard_document(user.username, [item, *items], file)

    return item


@router.put("/clipboard/{item_id}")
async def update_clipboard_item(
        item_id: str,
        request: ClipboardCreateRequest,
        user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Replace one existing entry while preserving its stable ID and creation time."""

    try:
        normalized_id = str(UUID(item_id))
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(status_code=404, detail="Clipboard entry not found") from error

    async with _clipboard_lock(user.username):
        file = await to_thread(_get_clipboard_file_sync, user.username)
        if file is None:
            raise HTTPException(status_code=404, detail="Clipboard entry not found")

        items = await _read_clipboard_document(file)
        existing_index = next(
            (index for index, item in enumerate(items) if item["id"] == normalized_id),
            None,
        )
        if existing_index is None:
            raise HTTPException(status_code=404, detail="Clipboard entry not found")

        existing = items[existing_index]
        replacement = _build_clipboard_entry(
            request,
            item_id=normalized_id,
            created_at=str(existing["created_at"]),
        )
        items[existing_index] = replacement
        await _write_clipboard_document(user.username, items, file)

    return replacement


@router.delete("/clipboard/{item_id}")
async def delete_clipboard_item(
        item_id: str,
        user: User = Depends(get_current_user),
) -> dict[str, bool]:
    """Remove one metadata-tagged entry by rewriting the same clipboard file."""

    try:
        normalized_id = str(UUID(item_id))
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(status_code=404, detail="Clipboard entry not found") from error

    async with _clipboard_lock(user.username):
        file = await to_thread(_get_clipboard_file_sync, user.username)
        if file is None:
            raise HTTPException(status_code=404, detail="Clipboard entry not found")

        items = await _read_clipboard_document(file)
        remaining = [item for item in items if item["id"] != normalized_id]
        if len(remaining) == len(items):
            raise HTTPException(status_code=404, detail="Clipboard entry not found")

        await _write_clipboard_document(user.username, remaining, file)

    return {"deleted": True}
