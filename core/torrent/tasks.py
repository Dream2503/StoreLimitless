"""Per-file torrent ingestion through Upload Manager and isolated native sessions.

Every admitted selected file owns its own libtorrent session, handle, staging
root, and disk reservation. This permits the same info-hash to run concurrently
without duplicate handles or shared native storage ownership inside one session.
"""
from __future__ import annotations

import asyncio
from asyncio import CancelledError, create_task, gather, sleep, to_thread
from datetime import datetime, timezone
from pathlib import Path
from shutil import rmtree
from time import monotonic
from uuid import uuid4

from backend.database.models import Directory, File
from backend.database.state_store import MemoryManager
from core.config import TRANSFER_PATH
from core.discord_storage import Discord
from core.resources.manager import read_memory_environment, resource_manager
from core.ingestion.groups import (
    drain_group_members,
    ensure_group_parent,
    group_file_slot,
    new_group_id,
    register_group_file_task,
    start_group_member,
    sync_group_file_task,
)
from core.ingestion.queue import guard_reserved_space, max_staging_file_size, upload_manager
from core.torrent.performance import create_torrent_session, enable_torrent_alert_categories
from core.torrent.pieces import (
    ProgressiveTorrentUploader,
    TorrentPieceLayout,
    torrent_peak_staging_requirement,
)
from core.torrent.recovery import is_completed_torrent_file
from core.transfers.progress import Progress, TransferRateTracker
from core.utils import get_file_mime_type, sanitize_sensitive_urls, write_log


async def download_torrent_tasks(
        file: File,
        link: str,
        selected_indices: set[int] | None = None,
        *,
        group_id: str | None = None,
):
    """Import selected torrent files as independent global file tasks."""
    try:
        import libtorrent
    except ImportError as error:
        raise RuntimeError("Torrent downloads require the optional 'python-libtorrent' dependency") from error

    from core.ingestion.sources import (
        raise_torrent_error,
        safe_torrent_component,
        torrent_metadata_discovery,
        torrent_relative_parts,
    )

    storage = Discord
    base_directory = await Directory.get(file.username, did=file.directory_id)
    if base_directory is None or base_directory.id is None:
        raise ValueError("The destination directory no longer exists")

    parent_id = group_id or new_group_id()
    progress = Progress(file.name or "Torrent", "Inspecting torrent metadata", 0)
    progress.ingestion_type = "torrent"
    items: list[dict] = []
    workers = []
    trackers: dict[int, tuple[TransferRateTracker, TransferRateTracker]] = {}
    models: dict[int, File] = {}
    task_roots: dict[int, Path] = {}
    metadata_changed = False
    first_saved_id = None

    def refresh(stage: str | None = None) -> None:
        """Build parent reporting state without re-projecting canonical child tasks.

        Workers synchronize child FileTasks at lifecycle, progress, upload-
        acknowledgement, and terminal boundaries. Parent polling only prepares
        the per-file tray snapshot and aggregate transfer rates.
        """
        progress.transfer = sum(int(item.get("upload_transfer") or 0) for item in items)
        progress.download_transfer = sum(int(item.get("download_transfer") or 0) for item in items)
        progress.total = sum(int(item.get("size") or 0) for item in items)
        progress.download_total = progress.total
        progress.download_active = any(
            bool(item.get("download_active", item.get("status") == "downloading"))
            for item in items
        )
        for item in items:
            index = int(item["file_index"])
            download_tracker, upload_tracker = trackers[index]
            size = int(item.get("size") or 0)
            down, down_eta = download_tracker.sample(
                int(item.get("download_transfer") or 0), size,
                active=bool(item.get("download_active", item.get("status") == "downloading")),
            )
            up, up_eta = upload_tracker.sample(
                int(item.get("upload_transfer") or 0), size,
                active=bool(item.get("upload_active", item.get("status") == "uploading")),
            )
            item["download_speed"], item["download_eta"] = down, down_eta
            item["upload_speed"], item["upload_eta"] = up, up_eta
        progress.download_speed = sum(float(item.get("download_speed") or 0) for item in items)
        progress.upload_speed = sum(float(item.get("upload_speed") or 0) for item in items)
        progress.download_eta = (
            (progress.download_total - progress.download_transfer) / progress.download_speed
            if progress.download_speed > 0 and progress.download_transfer < progress.download_total else None
        )
        progress.upload_eta = (
            (progress.total - progress.transfer) / progress.upload_speed
            if progress.upload_speed > 0 and progress.transfer < progress.total else None
        )
        if stage:
            progress.message = stage
        progress.torrent_items = [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in items
        ]

    async def wait_alert(session, success: str, failures: set[str], timeout: float = 30.0):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            for alert in session.pop_alerts():
                name = type(alert).__name__
                if name == success:
                    return alert
                if name in failures or name == "file_error_alert":
                    raise OSError(
                        "Native torrent storage operation failed: "
                        + sanitize_sensitive_urls(str(alert))[:240]
                    )
            await sleep(.05)
        raise TimeoutError("Native torrent storage operation timed out: " + success)

    def handle_is_in_session(session, handle) -> bool:
        """Check membership through the session API exposed by libtorrent 2.1.x."""
        return any(candidate == handle for candidate in session.get_torrents())

    async def remove_handle(session, handle, *, delete_files: bool) -> None:
        """Close native file handles before a task root can be read or removed."""
        if handle is None:
            return
        handle.pause()
        session.pop_alerts()
        if delete_files:
            options = getattr(libtorrent, "options_t", None)
            delete_flag = getattr(options, "delete_files", None)
            if delete_flag is None:
                raise RuntimeError("Installed libtorrent binding cannot safely delete task storage")
            try:
                session.remove_torrent(handle, delete_flag)
            except Exception as error:
                # Fall back to closing the handle without native deletion. The
                # caller removes the task root itself, but only after it is out
                # of the session and can no longer write to that directory.
                write_log(
                    "WARNING", storage, "TORRENT", file.username,
                    "Native delete request failed; waiting for handle shutdown before manual cleanup: "
                    + sanitize_sensitive_urls(str(error))[:160],
                )
                try:
                    session.remove_torrent(handle)
                except Exception:
                    pass
                deadline = monotonic() + 30
                while handle_is_in_session(session, handle) and monotonic() < deadline:
                    await sleep(.05)
                if handle_is_in_session(session, handle):
                    raise TimeoutError("Native torrent handle remained in session after cancellation")
                return
            # The task reservation stays held until libtorrent confirms that
            # deletion has finished (or failed) and no native handle owns the root.
            while True:
                for alert in session.pop_alerts():
                    name = type(alert).__name__
                    if name == "torrent_deleted_alert":
                        return
                    if name == "torrent_delete_failed_alert":
                        write_log(
                            "WARNING", storage, "TORRENT", file.username,
                            "libtorrent could not delete task staging; removing it after native handle shutdown: "
                            + sanitize_sensitive_urls(str(alert))[:160],
                        )
                        return
                await sleep(.05)
        try:
            session.remove_torrent(handle)
        except Exception as error:
            write_log(
                "WARNING", storage, "TORRENT", file.username,
                "Waiting for native torrent handle shutdown: "
                + sanitize_sensitive_urls(str(error))[:160],
            )
        deadline = monotonic() + 30
        while handle_is_in_session(session, handle) and monotonic() < deadline:
            try:
                session.remove_torrent(handle)
            except Exception:
                pass
            await sleep(.02)
        if handle_is_in_session(session, handle):
            raise TimeoutError("Native torrent handle remained in session after removal")

    async def shield_cleanup(awaitable) -> None:
        cleanup_task = create_task(awaitable)
        try:
            await asyncio.shield(cleanup_task)
        except CancelledError:
            # Repeated cancellation must not release a disk lease while native
            # handles or staging files are still being drained.
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except CancelledError:
                    continue
            if cleanup_task.cancelled():
                raise RuntimeError("Torrent cleanup was unexpectedly cancelled")
            cleanup_error = cleanup_task.exception()
            if cleanup_error is not None:
                raise cleanup_error
            raise

    async def flush_handle(session, handle) -> None:
        session.pop_alerts()
        handle.flush_cache()
        await wait_alert(session, "cache_flushed_alert", set(), timeout=45)

    async def abort_handle(session, handle, file_count: int, piece_count: int) -> None:
        """Disable file and piece requests, flush, then delete this task's native storage."""
        try:
            session.pop_alerts()
            if piece_count:
                handle.prioritize_pieces([0] * piece_count)
            handle.prioritize_files([0] * file_count)
            await wait_alert(session, "file_prio_alert", {"file_error_alert"}, timeout=20)
            await flush_handle(session, handle)
        except Exception as error:
            write_log(
                "WARNING", storage, "TORRENT", file.username,
                "Could not confirm priority shutdown before native handle removal: "
                + sanitize_sensitive_urls(str(error))[:160],
            )
        await remove_handle(session, handle, delete_files=True)

    async def close_native_session(session) -> None:
        """Detach residual handles and drain retained alerts before releasing RAM."""
        if session is None:
            return
        try:
            session.pause()
        except Exception as error:
            write_log(
                "WARNING", storage, "TORRENT", file.username,
                "Could not pause isolated native session: "
                + sanitize_sensitive_urls(str(error))[:160],
            )
        next_warning = monotonic() + 30
        while True:
            handles = list(session.get_torrents())
            if not handles:
                break
            for native_handle in handles:
                try:
                    native_handle.pause()
                except Exception:
                    pass
                try:
                    session.remove_torrent(native_handle)
                except Exception:
                    pass
            if monotonic() >= next_warning:
                next_warning = monotonic() + 30
                write_log(
                    "WARNING", storage, "TORRENT", file.username,
                    f"Waiting for isolated native session to release {len(handles)} handle(s)",
                )
            await sleep(.05)

        # Once the session reports no attached handles, no later storage/piece
        # alert is needed by any file worker. Drop retained native alert objects
        # before the session reference leaves scope and before RAM is released.
        try:
            session.pop_alerts()
        except (AttributeError, RuntimeError, TypeError):
            pass

    async def remove_task_root(task_root: Path) -> None:
        """Keep the task reservation until every native and local staging byte is gone."""
        while task_root.exists():
            try:
                await to_thread(rmtree, task_root)
            except FileNotFoundError:
                return
            except OSError as error:
                write_log(
                    "WARNING", storage, "TORRENT", file.username,
                    "Waiting to clean torrent staging before releasing its reservation: "
                    + sanitize_sensitive_urls(str(error))[:160],
                )
                await sleep(1.0)

    async def process_file(
            item: dict,
            *,
            info,
            torrent_files,
            torrent_name: str,
            peer_hints,
            piece_length: int,
            chunk_size: int,
            file_paths: dict[int, tuple[str, ...]],
            directories: dict[str, Directory],
    ) -> None:
        nonlocal metadata_changed, first_saved_id
        index = int(item["file_index"])
        size = int(item["size"])
        peak = torrent_peak_staging_requirement(size, piece_length)
        task_root = task_roots[index]
        parts = file_paths[index]
        directory_parts = tuple(safe_torrent_component(part) for part in parts[:-1])
        directory_path = str(base_directory.path.joinpath(*directory_parts))
        directory = directories.get(directory_path)
        if directory is None or directory.id is None:
            raise RuntimeError(f"Could not resolve torrent destination: {directory_path}")
        model = models[index]
        local_path = task_root.joinpath(*parts)
        resolved_root = task_root.resolve()

        async with group_file_slot(
            parent_id, item, file.username, size,
            shared_unknown=False,
            source_type="torrent",
            destination_directory=str(directory.path),
            root=task_root,
            peak_staging_requirement=peak,
            source_metadata={
                "torrent_name": torrent_name,
                "piece_length": piece_length,
                "file_index": index,
            },
        ):
            native_session = None
            handle = None
            memory_reservation = None
            try:
                task_root.mkdir(parents=True, exist_ok=True)
                if not local_path.resolve().is_relative_to(resolved_root) or local_path.is_symlink():
                    raise ValueError("Unsafe torrent staging path")

                # A separate session is required because libtorrent permits only
                # one handle per info-hash in a session. Each admitted file owns
                # a distinct session and save path, so priorities, part-files,
                # failures, and cancellation cannot interfere with sibling files.
                item.update(status="processing", message="Preparing isolated native torrent session")
                sync_group_file_task(item)
                memory_reservation = await resource_manager.reserve(
                    resource_manager.config.torrent_session_reservation_bytes,
                    category="libtorrent_session",
                    priority=45,
                )
                rss_before = read_memory_environment().get("process_rss_bytes")
                native_session = create_torrent_session(libtorrent, profile="parallel_file")
                enable_torrent_alert_categories(native_session, libtorrent)
                rss_after = read_memory_environment().get("process_rss_bytes")
                if rss_before is not None and rss_after is not None:
                    # Attribute the measured process-RSS growth at session creation
                    # up to the reservation; concurrent native work remains
                    # conservatively covered by the unobserved estimate.
                    await resource_manager.observe(
                        memory_reservation,
                        min(memory_reservation.reserved_bytes, max(0, rss_after - rss_before)),
                    )
                handle = None
                try:
                    priorities = [0] * int(torrent_files.num_files())
                    priorities[index] = 4
                    params = libtorrent.parse_magnet_uri(link)
                    params.ti = info
                    params.save_path = str(resolved_root)
                    # Apply the admitted file's priorities atomically as the
                    # handle is added; libtorrent exposes the resulting priorities
                    # synchronously through get_file_priorities().
                    params.file_priorities = priorities
                    params.storage_mode = libtorrent.storage_mode_t.storage_mode_sparse
                    flags = libtorrent.torrent_flags
                    params.flags = (
                        params.flags | flags.paused | flags.default_dont_download
                    ) & ~flags.auto_managed & ~flags.upload_mode
                    for flag_name in ("seed_mode", "no_verify_files"):
                        flag = getattr(flags, flag_name, None)
                        if flag is not None:
                            params.flags &= ~flag

                    handle = native_session.add_torrent(params)
                    actual_priorities = list(map(int, handle.get_file_priorities()))
                    if actual_priorities != priorities:
                        # If the binding did not apply add_torrent_params
                        # priorities immediately, request the change explicitly
                        # and wait for libtorrent's asynchronous acknowledgement.
                        native_session.pop_alerts()
                        handle.prioritize_files(priorities)
                        await wait_alert(
                            native_session, "file_prio_alert", {"file_error_alert"}, timeout=30,
                        )
                        actual_priorities = list(map(int, handle.get_file_priorities()))
                    if actual_priorities != priorities:
                        raise RuntimeError("libtorrent did not apply the admitted file priority")

                    offset = int(torrent_files.file_offset(index))
                    layout = TorrentPieceLayout(offset, size, piece_length, chunk_size)
                    def acknowledge_upload(uploaded_bytes: int) -> None:
                        item["upload_transfer"] = uploaded_bytes
                        item["transfer"] = uploaded_bytes
                        item["upload_total"] = size
                        item["upload_active"] = uploaded_bytes < size
                        item["progress_transfer"] = (
                            int(item.get("download_transfer") or 0) + uploaded_bytes
                        ) // 2
                        item["status"] = "uploading"
                        item["message"] = "Uploading verified torrent parts to Discord"
                        sync_group_file_task(item)

                    item.update(status="downloading", message="Downloading selected torrent file")
                    sync_group_file_task(item)
                    handle.resume()
                    for peer in peer_hints:
                        try:
                            handle.connect_peer(peer)
                        except (RuntimeError, TypeError, ValueError):
                            pass

                    progressive = ProgressiveTorrentUploader(
                        handle=handle,
                        session=native_session,
                        layout=layout,
                        storage=storage,
                        filename=model.name,
                        progress=progress,
                        producer=item,
                        on_acknowledged=acknowledge_upload,
                    )
                    try:
                        while True:
                            guard_reserved_space()
                            status = handle.status()
                            raise_torrent_error(status)
                            received = handle.file_progress(1)
                            downloaded = min(size, max(0, int(received[index])))
                            pieces_complete = layout.all_pieces_ready(handle)
                            if pieces_complete:
                                downloaded = size
                            item["download_transfer"] = downloaded
                            item["download_total"] = size
                            item["download_complete"] = pieces_complete
                            item["download_active"] = not pieces_complete
                            item["upload_active"] = not progressive.complete
                            item["progress_transfer"] = (
                                downloaded + int(item.get("upload_transfer") or 0)
                            ) // 2
                            item["status"] = (
                                "uploading" if progressive.submitted else "downloading"
                            )
                            item["message"] = (
                                "Uploading verified torrent parts to Discord"
                                if progressive.submitted
                                else "Downloading selected torrent file"
                            )
                            await progressive.submit_ready_parts()
                            await progressive.collect_completed()
                            # Unchanged polling data is a no-op; revised progress,
                            # state transitions and acknowledgements apply now.
                            sync_group_file_task(item)

                            if pieces_complete and progressive.complete:
                                break
                            await sleep(.05)

                        # Every file byte is represented by a complete, hash-verified
                        # piece and every Discord part has an acknowledgement.
                        if not layout.all_pieces_ready(handle):
                            raise RuntimeError("Torrent file ended before all required pieces were verified")
                        references = progressive.ordered_references()
                        if len(references) != len(layout.parts) or progressive.uploaded_bytes != size:
                            raise RuntimeError("Torrent upload acknowledgements do not match the selected file")
                    finally:
                        # Stop/drain every read or upload worker before closing
                        # the native handle or releasing the staging reservation.
                        await shield_cleanup(progressive.close())

                    # read_piece_alert serves bytes from verified libtorrent storage
                    # while the handle remains active. The full staged file is flushed
                    # only after progressive uploads finish; individual native ranges
                    # are never unlinked or truncated while libtorrent owns the root.
                    await flush_handle(native_session, handle)
                    priorities[index] = 0
                    native_session.pop_alerts()
                    handle.prioritize_files(priorities)
                    await wait_alert(
                        native_session, "file_prio_alert", {"file_error_alert"}, timeout=30,
                    )
                    if list(map(int, handle.get_file_priorities())) != priorities:
                        raise RuntimeError("libtorrent did not disable the completed file priority")
                    await flush_handle(native_session, handle)
                    await remove_handle(native_session, handle, delete_files=False)
                    handle = None
                    await shield_cleanup(close_native_session(native_session))
                    native_session = None
                finally:
                    if handle is not None:
                        await shield_cleanup(
                            abort_handle(
                                native_session, handle,
                                int(torrent_files.num_files()), int(info.num_pieces()),
                            )
                        )

                if not local_path.exists() and size == 0:
                    local_path.parent.mkdir(parents=True, exist_ok=True)
                    local_path.touch()
                if local_path.is_symlink() or not local_path.resolve().is_relative_to(resolved_root):
                    raise ValueError("Unsafe torrent output path")
                if not local_path.is_file() or local_path.stat().st_size != size:
                    raise OSError(
                        f"Torrent file size mismatch for {model.name}: "
                        f"expected={size}, actual={local_path.stat().st_size if local_path.exists() else -1}"
                    )

                expected_parts = (size + chunk_size - 1) // chunk_size
                if len(references) != expected_parts or sum(
                    min(chunk_size, size - part * chunk_size)
                    for part in range(expected_parts)
                ) != size:
                    raise RuntimeError("Torrent upload acknowledgement count does not match file size")

                model.links = references
                if local_path.is_file() and not local_path.is_symlink():
                    from core.file_metadata import describe_local
                    model.description = await describe_local(local_path, model.name, model.type, model.size)
                    model.metadata_checked = True
                await model.save(mark_metadata_dirty=False)
                metadata_changed = True
                if first_saved_id is None:
                    first_saved_id = model.id
                    file.id = first_saved_id

                # The manager lease is intentionally held through this cleanup.
                await remove_task_root(task_root)
                item.update(
                    status="completed", message="Completed",
                    download_transfer=size, download_complete=True,
                    upload_transfer=size, transfer=size, progress_transfer=size,
                )
                sync_group_file_task(item)
                write_log(
                    "INFO", storage, "TORRENT", file.username,
                    f"Completed selected torrent file {model.name} ({size} bytes)",
                )
            except CancelledError:
                item.update(status="cancelled", message="Cancelled")
                sync_group_file_task(item)
                raise
            except Exception as error:
                item.update(
                    status="error",
                    message=sanitize_sensitive_urls(str(error))[:240] or "Torrent file import failed",
                    download_speed=0, upload_speed=0,
                    download_eta=None, upload_eta=None,
                )
                sync_group_file_task(item)
                raise
            finally:
                # Native session shutdown must finish before staged bytes are
                # deleted or the Upload Manager reservation can be released.
                if native_session is not None:
                    await shield_cleanup(close_native_session(native_session))
                    # Drop the last task-local native session reference before
                    # exposing its reserved memory to another admitted file.
                    native_session = None
                # Do not let a removed handle object linger in this task frame.
                # Native workers/readers were already drained before this point.
                handle = None
                # Release RAM only after the native session reference and all
                # attached handles have been dropped. The separate Upload
                # Manager disk lease remains held through complete root removal.
                if memory_reservation is not None:
                    await shield_cleanup(resource_manager.release(
                        memory_reservation,
                        cancelled=item.get("status") == "cancelled",
                    ))
                await shield_cleanup(remove_task_root(task_root))

    parent_root = (TRANSFER_PATH / "torrent-download" / uuid4().hex).resolve()
    try:
        progress.message = "Inspecting torrent metadata"
        info, peer_hints = await torrent_metadata_discovery().resolve(link)
        torrent_files = info.files()
        torrent_name = safe_torrent_component(str(info.name()))
        progress.name = torrent_name
        file_count = int(torrent_files.num_files())
        selected = set(range(file_count)) if selected_indices is None else set(selected_indices)
        if not selected or any(index < 0 or index >= file_count for index in selected):
            raise ValueError("Invalid torrent selection")

        file_paths: dict[int, tuple[str, ...]] = {}
        padding_check = getattr(torrent_files, "pad_file_at", None)
        requested_selected = []
        for index in range(file_count):
            file_paths[index] = torrent_relative_parts(str(torrent_files.file_path(index)))
            symlink = getattr(torrent_files, "symlink", None)
            if callable(symlink) and symlink(index):
                raise ValueError("Torrent symlinks are not supported")
            if index in selected and (not callable(padding_check) or not padding_check(index)):
                requested_selected.append(index)
        if not requested_selected:
            raise ValueError("No uploadable torrent files selected")

        piece_length = int(info.piece_length())
        if piece_length <= 0:
            raise ValueError("Torrent metadata contains an invalid piece length")
        chunk_size = int(storage.MAX_SIZE)
        parent_root.mkdir(parents=True, exist_ok=False)
        destination_parts = {
            index: tuple(safe_torrent_component(part) for part in file_paths[index][:-1])
            for index in requested_selected
        }
        directories = await Directory.ensure_many(
            file.username, base_directory, list(destination_parts.values()),
        )
        ensure_group_parent(
            parent_id,
            username=file.username,
            source_type="torrent",
            name=torrent_name,
            destination_directory=str(base_directory.path),
            metadata={
                "torrent_size": int(info.total_size()),
                "selected_file_count": len(requested_selected),
            },
        )

        max_file_size = max_staging_file_size(2 * piece_length)
        names_by_directory: dict[int, set[str]] = {}
        for index in requested_selected:
            directory_path = str(base_directory.path.joinpath(*destination_parts[index]))
            destination = directories.get(directory_path)
            if destination is None or destination.id is None:
                raise RuntimeError(f"Could not resolve torrent destination: {directory_path}")
            names_by_directory.setdefault(int(destination.id), set()).add(
                safe_torrent_component(file_paths[index][-1])
            )
        # One indexed PostgreSQL lookup checks every selected filename and hydrates
        # all matching chunk references. Avoid one full cache scan/link query per file.
        existing_files = await File.get_many_by_directory_names(file.username, names_by_directory)
        completed_existing = 0
        rejected_oversized = 0
        with upload_manager.batch_parent_refreshes():
            for index in requested_selected:
                parts = file_paths[index]
                directory_path = str(base_directory.path.joinpath(*destination_parts[index]))
                directory = directories.get(directory_path)
                if directory is None or directory.id is None:
                    raise RuntimeError(f"Could not resolve torrent destination: {directory_path}")
                size = int(torrent_files.file_size(index))
                existing = existing_files.get((int(directory.id), safe_torrent_component(parts[-1])))
                expected_existing_parts = (size + chunk_size - 1) // chunk_size
                already_uploaded = is_completed_torrent_file(
                    existing,
                    directory_id=directory.id,
                    name=safe_torrent_component(parts[-1]),
                    size=size,
                    expected_parts=expected_existing_parts,
                )
                task_root = (parent_root / f"file-{index}-{uuid4().hex}").resolve()
                task_roots[index] = task_root
                item = {
                    "file_index": index,
                    "name": "/".join(parts),
                    "path": "/".join(parts),
                    "size": size,
                    "total": size,
                    "transfer": size if already_uploaded else 0,
                    "download_total": size,
                    "download_transfer": size if already_uploaded else 0,
                    "download_complete": already_uploaded,
                    "download_active": False,
                    "upload_active": False,
                    "upload_total": size,
                    "upload_transfer": size if already_uploaded else 0,
                    "download_speed": 0.0,
                    "upload_speed": 0.0,
                    "download_eta": None,
                    "upload_eta": None,
                    "status": "completed" if already_uploaded else "queued",
                    "message": "Already uploaded; skipped" if already_uploaded else "Waiting for global disk capacity",
                }
                items.append(item)
                trackers[index] = (TransferRateTracker(), TransferRateTracker())
                peak = torrent_peak_staging_requirement(size, piece_length)
                await register_group_file_task(
                    parent_id,
                    item,
                    username=file.username,
                    source_type="torrent",
                    destination_directory=str(base_directory.path.joinpath(*destination_parts[index])),
                    estimated_size=size,
                    peak_staging_requirement=peak,
                    root=task_root,
                    source_metadata={"torrent_name": torrent_name, "piece_length": piece_length},
                )
                if already_uploaded:
                    sync_group_file_task(item)
                    completed_existing += 1
                    continue
                if size > max_file_size:
                    rejected_oversized += 1
                    item.update(
                        status="error",
                        message=(
                            f"File exceeds the individual torrent staging limit of {max_file_size} bytes "
                            f"(file size: {size} bytes)"
                        ),
                    )
                    sync_group_file_task(item)
                    continue

                models[index] = File(
                    directory_id=directory.id,
                    name=safe_torrent_component(parts[-1]),
                    type=get_file_mime_type(parts[-1]),
                    size=size,
                    modified_at=datetime.now(timezone.utc),
                    links=[],
                    username=file.username,
                )

        active_indices = set(models)
        if active_indices:
            if not hasattr(libtorrent, "file_prio_alert") or not hasattr(libtorrent, "options_t"):
                raise RuntimeError(
                    "Torrent imports require a libtorrent binding with file_prio_alert and safe delete_files support"
                )
            if not callable(getattr(libtorrent, "session", None)):
                raise RuntimeError("Installed libtorrent binding cannot create isolated per-file sessions")
            with upload_manager.batch_parent_refreshes():
                for item in items:
                    index = int(item["file_index"])
                    if index not in active_indices:
                        continue
                    workers.append(start_group_member(
                        parent_id, item,
                        lambda item=item: process_file(
                            item,
                            info=info,
                            torrent_files=torrent_files,
                            torrent_name=torrent_name,
                            peer_hints=peer_hints,
                            piece_length=piece_length,
                            chunk_size=chunk_size,
                            file_paths=file_paths,
                            directories=directories,
                        ),
                    ))

                while any(not worker.done() for worker in workers):
                    refresh("Downloading and uploading selected torrent files")
                    upload_manager.flush_parent_refresh_batch()
                    yield progress
                    await sleep(.2)
                await gather(*workers, return_exceptions=True)

        refresh()
        failures = sum(item.get("status") == "error" for item in items)
        cancelled = sum(item.get("status") == "cancelled" for item in items)
        if failures:
            progress.message = f"Upload failed: {failures} of {len(items)} selected torrent file(s) failed or exceeded capacity"
        elif cancelled:
            progress.message = "Torrent upload cancelled"
        elif completed_existing == len(items):
            progress.message = f"All {completed_existing} selected torrent file(s) were already uploaded"
        elif rejected_oversized:
            progress.message = f"Torrent import complete with {rejected_oversized} oversized file(s) rejected"
        else:
            progress.message = f"Upload Complete: {len(items)} torrent file(s)"
        refresh(progress.message)
        yield progress
        write_log(
            "INFO" if not failures else "WARNING",
            storage,
            "TORRENT",
            file.username,
            f"Torrent import finished: completed={sum(item.get('status') == 'completed' for item in items)}; "
            f"failed={failures}; cancelled={cancelled}; skipped={completed_existing}",
        )
    except CancelledError:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await drain_group_members(workers)
        with upload_manager.batch_parent_refreshes():
            for item in items:
                sync_group_file_task(item, refresh_parent=False)
        raise
    except Exception as error:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await drain_group_members(workers)
        with upload_manager.batch_parent_refreshes():
            for item in items:
                if item.get("status") not in {"completed", "skipped"}:
                    item.update(
                        status="error",
                        message=sanitize_sensitive_urls(str(error))[:240] or "Torrent import failed",
                        download_speed=0, upload_speed=0,
                        download_eta=None, upload_eta=None,
                    )
                    sync_group_file_task(item, refresh_parent=False)
            refresh("Upload failed: " + sanitize_sensitive_urls(str(error))[:160])
        yield progress
    finally:
        if workers:
            await drain_group_members(workers)
        if metadata_changed:
            MemoryManager.mark_metadata_dirty(file.username)
        if parent_root.exists():
            # Child task roots are removed inside their manager admission
            # contexts. This removes only the now-empty parent directory.
            try:
                await to_thread(rmtree, parent_root)
            except OSError as error:
                write_log(
                    "WARNING", storage, "TORRENT", file.username,
                    "Could not remove empty torrent parent staging directory: "
                    + sanitize_sensitive_urls(str(error))[:160],
                )
        if first_saved_id is not None:
            file.id = first_saved_id
