"""Helpers for deciding whether a torrent member is already durably stored."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.database.models.file import File


def is_completed_torrent_file(
    existing: File | None,
    *,
    directory_id: int,
    name: str,
    size: int,
    expected_parts: int,
) -> bool:
    """Return true only for an exact destination/name/size match with all chunk references."""
    return (
        existing is not None
        and existing.id is not None
        and existing.directory_id == directory_id
        and existing.name == name
        and existing.size == size
        and existing.deleted_at is None
        and existing.links_loaded
        and len(existing.links) == expected_parts
        and all(isinstance(reference, str) and bool(reference) for reference in existing.links)
    )
