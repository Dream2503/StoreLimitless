"""Account-scoped file library; never returns storage links."""
from __future__ import annotations

from asyncio import to_thread
from math import isfinite
import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.database.connection import POOL
from backend.database.state_store import MemoryManager
from backend.database.models import User
from backend.server.jwt_handler import get_current_user

router = APIRouter()

_COLUMNS = """
    CAST(f.id AS text) AS id, f.name, f.type, f.size, f.description, d.path AS directory,
    COALESCE(f.tags @> '["favorite"]'::jsonb, FALSE) AS favorite,
    COALESCE((SELECT string_agg(tag, ', ' ORDER BY ordinal)
        FROM jsonb_array_elements_text(COALESCE(f.tags, '[]'::jsonb))
        WITH ORDINALITY AS tags(tag, ordinal)), '') AS tags,
    CASE WHEN f.resume_state->>'kind' IN ('video', 'audio')
         THEN COALESCE((f.resume_state->>'position_seconds')::double precision, 0)
         ELSE 0 END AS position_seconds,
    CASE WHEN f.resume_state->>'kind' IN ('video', 'audio')
         THEN COALESCE((f.resume_state->>'duration_seconds')::double precision, 0)
         ELSE 0 END AS duration_seconds,
    f.resume_state
"""
_FROM = """
    FROM public.files f JOIN public.directories d ON d.id = f.directory_id
    WHERE f.username = %s AND d.username = f.username
      AND f.deleted_at IS NULL AND d.deleted_at IS NULL
      AND f.name NOT IN ('.clipboard.json', '.__folder__')
"""
_MODES = {
    "all": ("TRUE", "lower(f.name), f.id"),
    "favorites": ("f.tags @> '[\"favorite\"]'::jsonb", "lower(f.name), f.id"),
    "recent": ("f.modified_at IS NOT NULL", "f.modified_at DESC, f.id DESC"),
    "continue": ("(f.resume_state <> '{}'::jsonb AND (f.resume_state->>'kind' NOT IN ('video', 'audio') OR COALESCE((f.resume_state->>'position_seconds')::double precision, 0) > 0))", "f.modified_at DESC, f.id DESC"),
    "videos": ("(left(lower(f.type), 6) = 'video/' OR lower(f.name) ~ '[.](mkv|mp4|webm|mov|avi|m4v|ts|mpeg|mpg)$')", "lower(f.name), f.id"),
    "music": ("(left(lower(f.type), 6) = 'audio/' OR lower(f.name) ~ '[.](mp3|flac|wav|m4a|ogg|opus|aac)$')", "lower(f.name), f.id"),
    "photos": ("(left(lower(f.type), 6) = 'image/' OR lower(f.name) ~ '[.](jpg|jpeg|png|gif|webp|avif|heic|bmp)$')", "lower(f.name), f.id"),
    "tagged": ("jsonb_array_length(COALESCE(f.tags, '[]'::jsonb)) > 0", "lower(f.name), f.id"),
}


class ActivityUpdate(BaseModel):
    favorite: bool | None = None
    tags: str | list[str] | None = None
    opened: bool = False
    clear_recent: bool = False
    clear_playback: bool = False
    clear_activity: bool = False
    position_seconds: float | None = None
    duration_seconds: float | None = None
    media_kind: Literal["video", "audio"] | None = None
    resume_state: dict[str, Any] | None = None


def _normalize_tags(raw: str | list[str]) -> list[str]:
    values, seen = [], set()
    parts = raw if isinstance(raw, list) else raw.split(",")
    for part in parts:
        tag = part.strip()
        if tag.casefold() == "favorite":
            tag = "favorite"
        if tag and tag.casefold() not in seen:
            if len(tag) > 50 or len(values) >= 12:
                raise HTTPException(422, "Use at most 12 tags of up to 50 characters")
            seen.add(tag.casefold())
            values.append(tag)
    result = ", ".join(values)
    if len(result) > 500:
        raise HTTPException(422, "Tags are too long")
    return values


def _resume_number(state: dict[str, Any], key: str, minimum: float, maximum: float, *, integer: bool = False):
    value = state.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise HTTPException(422, f"Invalid resume state field: {key}")
    if not minimum <= value <= maximum or (integer and int(value) != value):
        raise HTTPException(422, f"Invalid resume state field: {key}")
    return int(value) if integer else float(value)


def _normalize_resume_state(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate compact, type-specific resume data without accepting arbitrary client storage."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or len(raw) > 12:
        raise HTTPException(422, "Invalid file resume state")
    kind = raw.get("kind")
    allowed = {
        "video": {"kind", "position_seconds", "duration_seconds", "audio_index", "subtitle_index", "subtitle_enabled"},
        "audio": {"kind", "position_seconds", "duration_seconds"},
        "pdf": {"kind", "page", "page_count", "offset", "zoom", "fit_width"},
        "office": {"kind", "unit", "slide", "slide_count", "offset", "zoom", "scroll_ratio"},
        "text": {"kind", "line", "line_count", "scroll_left_ratio"},
        "markdown": {"kind", "scroll_ratio"},
        "image": {"kind", "zoom", "scroll_x", "scroll_y"},
    }
    if not isinstance(kind, str) or kind not in allowed or set(raw) - allowed[kind]:
        raise HTTPException(422, "Unsupported file resume state")
    state: dict[str, Any] = {"kind": kind}
    if kind in {"video", "audio"}:
        if "position_seconds" in raw:
            state["position_seconds"] = _resume_number(raw, "position_seconds", 0, 315360000)
        if "duration_seconds" in raw:
            state["duration_seconds"] = _resume_number(raw, "duration_seconds", 0, 315360000)
        if ("position_seconds" in state) != ("duration_seconds" in state):
            raise HTTPException(422, "Position and duration must be provided together")
        if "position_seconds" in state and state["duration_seconds"] <= 0:
            raise HTTPException(422, "Invalid playback duration")
        if kind == "video":
            for key in ("audio_index", "subtitle_index"):
                if key in raw:
                    state[key] = _resume_number(raw, key, 0, 10000, integer=True)
            if "subtitle_enabled" in raw:
                if not isinstance(raw["subtitle_enabled"], bool):
                    raise HTTPException(422, "Invalid subtitle enabled state")
                state["subtitle_enabled"] = raw["subtitle_enabled"]
    elif kind == "pdf":
        state["page"] = _resume_number(raw, "page", 1, 100000, integer=True)
        state["offset"] = _resume_number(raw, "offset", 0, 1) if "offset" in raw else 0.0
        state["zoom"] = _resume_number(raw, "zoom", 0.25, 3) if "zoom" in raw else 1.0
        if "fit_width" in raw and not isinstance(raw["fit_width"], bool):
            raise HTTPException(422, "Invalid file resume fit mode")
        state["fit_width"] = raw.get("fit_width", True)
        if "page_count" in raw:
            state["page_count"] = _resume_number(raw, "page_count", state["page"], 100000, integer=True)
    elif kind == "office":
        unit = raw.get("unit")
        if not isinstance(unit, str) or unit not in {"slide", "document"}:
            raise HTTPException(422, "Invalid Office resume unit")
        state["unit"] = unit
        state["zoom"] = _resume_number(raw, "zoom", 0.5, 3) if "zoom" in raw else 1.0
        if unit == "slide":
            state["slide"] = _resume_number(raw, "slide", 1, 100000, integer=True)
            state["offset"] = _resume_number(raw, "offset", 0, 1) if "offset" in raw else 0.0
            if "slide_count" in raw:
                state["slide_count"] = _resume_number(raw, "slide_count", state["slide"], 100000, integer=True)
        else:
            state["scroll_ratio"] = _resume_number(raw, "scroll_ratio", 0, 1)
    elif kind == "text":
        state["line"] = _resume_number(raw, "line", 1, 100000000, integer=True)
        state["scroll_left_ratio"] = _resume_number(raw, "scroll_left_ratio", 0, 1) if "scroll_left_ratio" in raw else 0.0
        if "line_count" in raw:
            state["line_count"] = _resume_number(raw, "line_count", state["line"], 100000000, integer=True)
    elif kind == "markdown":
        state["scroll_ratio"] = _resume_number(raw, "scroll_ratio", 0, 1)
    else:
        state["zoom"] = _resume_number(raw, "zoom", 0.25, 5)
        state["scroll_x"] = _resume_number(raw, "scroll_x", 0, 1) if "scroll_x" in raw else 0.0
        state["scroll_y"] = _resume_number(raw, "scroll_y", 0, 1) if "scroll_y" in raw else 0.0
    if len(json.dumps(state, separators=(",", ":"), allow_nan=False)) > 1024:
        raise HTTPException(422, "File resume state is too large")
    return state


def _list(username: str, mode: str, query: str, offset: int, limit: int):
    condition, order = _MODES[mode]
    with POOL.connection() as connection:
        return connection.execute(
            "SELECT " + _COLUMNS + _FROM + " AND " + condition +
            " AND (strpos(lower(f.name), lower(%s)) > 0 OR strpos(lower(f.tags::text), lower(%s)) > 0)"
            " ORDER BY " + order + " LIMIT %s OFFSET %s",
            (username, query, query, limit + 1, offset),
        ).fetchall()


@router.get("/library")
async def list_library(
    mode: Literal["all", "favorites", "recent", "continue", "videos", "music", "photos", "tagged"] = "favorites",
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0, le=1000000),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
):
    rows = await to_thread(_list, user.username, mode, q.strip(), offset, limit)
    return {"items": rows[:limit], "has_more": len(rows) > limit}


def _update(username: str, fid: int, payload: ActivityUpdate):
    tags = _normalize_tags(payload.tags) if payload.tags is not None else None
    position, duration = payload.position_seconds, payload.duration_seconds
    resume_state = _normalize_resume_state(payload.resume_state)
    if (payload.opened and payload.clear_recent) or (payload.clear_playback and (position is not None or resume_state is not None)) or (
            payload.clear_activity and (payload.opened or payload.clear_recent or payload.clear_playback or position is not None or resume_state is not None)
    ):
        raise HTTPException(422, "Conflicting activity update")
    if (position is None) != (duration is None):
        raise HTTPException(422, "Position and duration must be provided together")
    if payload.media_kind is not None and position is None:
        raise HTTPException(422, "Media kind requires a playback position")
    if position is not None:
        if not isfinite(position) or not isfinite(duration) or not 0 <= position <= duration <= 315360000 or duration <= 0:
            raise HTTPException(422, "Invalid playback position")
        if position >= duration:
            position = 0
            duration = 0
    with POOL.connection() as connection:
        owned = connection.execute(
            """SELECT f.id, COALESCE(f.tags, '[]'::jsonb) AS tags, COALESCE(f.resume_state, '{}'::jsonb) AS resume_state
               FROM public.files f JOIN public.directories d ON d.id = f.directory_id
               WHERE f.id = %s AND f.username = %s AND d.username = f.username
                 AND f.deleted_at IS NULL AND d.deleted_at IS NULL
                 AND f.name NOT IN ('.clipboard.json', '.__folder__') FOR UPDATE OF f""",
            (fid, username),
        ).fetchone()
        if owned is None:
            raise HTTPException(404, "File not found")
        raw_existing_tags = owned["tags"] or []
        if isinstance(raw_existing_tags, str):
            try:
                raw_existing_tags = json.loads(raw_existing_tags)
            except (TypeError, ValueError):
                raw_existing_tags = []
        existing_tags = [
            str(tag).strip()
            for tag in raw_existing_tags
            if isinstance(tag, str) and str(tag).strip()
        ]

        if tags is not None or payload.favorite is not None:
            next_tags = list(tags) if tags is not None else list(existing_tags)
            contains_favorite = any(tag.casefold() == "favorite" for tag in next_tags)
            next_favorite = payload.favorite if payload.favorite is not None else contains_favorite
            next_tags = [tag for tag in next_tags if tag.casefold() != "favorite"]
            if next_favorite:
                next_tags.append("favorite")
            serialized_tags = json.dumps(next_tags, ensure_ascii=False) if next_tags else None
            connection.execute(
                """UPDATE public.files
                   SET tags = %s::jsonb
                   WHERE username = %s AND id = %s""",
                (serialized_tags, username, fid),
            )
        # "opened" and "clear_recent" remain accepted for older clients, but
        # there is intentionally no last_opened column or recent-activity table.
        if payload.clear_activity or payload.clear_playback:
            connection.execute(
                "UPDATE public.files SET resume_state = '{}'::jsonb WHERE username = %s AND id = %s",
                (username, fid),
            )
        if position is not None:
            if duration == 0:
                connection.execute(
                    "UPDATE public.files SET resume_state = '{}'::jsonb WHERE username = %s AND id = %s",
                    (username, fid),
                )
            else:
                existing_state = owned["resume_state"] or {}
                if isinstance(existing_state, str):
                    try:
                        existing_state = json.loads(existing_state)
                    except (TypeError, ValueError):
                        existing_state = {}
                playback_state = dict(existing_state) if isinstance(existing_state, dict) else {}
                playback_state.update({
                    "kind": payload.media_kind or playback_state.get("kind") or "video",
                    "position_seconds": position,
                    "duration_seconds": duration,
                })
                normalized = _normalize_resume_state(playback_state)
                connection.execute(
                    "UPDATE public.files SET resume_state = %s::jsonb WHERE username = %s AND id = %s",
                    (json.dumps(normalized, separators=(",", ":"), allow_nan=False), username, fid),
                )
        if resume_state is not None:
            existing_state = owned["resume_state"] or {}
            if isinstance(existing_state, str):
                try:
                    existing_state = json.loads(existing_state)
                except (TypeError, ValueError):
                    existing_state = {}
            if isinstance(existing_state, dict) and existing_state.get("kind") == resume_state.get("kind"):
                merged_state = {**existing_state, **resume_state}
            else:
                merged_state = resume_state
            normalized = _normalize_resume_state(merged_state)
            connection.execute(
                "UPDATE public.files SET resume_state = %s::jsonb WHERE username = %s AND id = %s",
                (json.dumps(normalized, separators=(",", ":"), allow_nan=False), username, fid),
            )
        result = connection.execute("SELECT " + _COLUMNS + _FROM + " AND f.id = %s", (username, fid)).fetchone()
        connection.commit()
        return result


@router.patch("/library/file/{fid}")
async def update_activity(fid: int, payload: ActivityUpdate, user: User = Depends(get_current_user)):
    result = await to_thread(_update, user.username, fid, payload)
    try:
        cached = await MemoryManager.get(f"user:{user.username}:files {fid}", "File")
        cached.favorite = bool(result["favorite"])
        cached.tags = [part.strip() for part in str(result["tags"] or "").split(",") if part.strip()]
        cached.resume_state = dict(result["resume_state"] or {})
        await MemoryManager.set(f"user:{user.username}:files", cached)
    except KeyError:
        MemoryManager.mark_metadata_dirty(user.username)
    except Exception:
        # PostgreSQL is authoritative. Defer cache repair rather than returning
        # a failed PATCH after the activity update has already committed.
        MemoryManager.mark_metadata_dirty(user.username)
    return result
