"""Byte-accurate progress helpers for torrent ingestion."""
from __future__ import annotations


def selected_file_downloaded_bytes(handle, file_index: int, file_size: int) -> int:
    """Return accurate received bytes for one file, including partial pieces.

    file_progress(1) opts into piece-granularity accounting and hides every
    byte in an unfinished piece. The default call includes partial-piece bytes;
    piece verification remains a separate gate in TorrentPieceLayout.
    """
    values = handle.file_progress()
    index = int(file_index)
    if index < 0 or index >= len(values):
        raise RuntimeError(f"libtorrent returned no progress entry for file index {index}")
    return min(max(0, int(file_size)), max(0, int(values[index])))
