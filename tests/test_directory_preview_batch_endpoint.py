"""Regression coverage for the combined thumbnail/video montage batch endpoint."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_directory_preview_batch_endpoint_returns_both_asset_types():
    source = (ROOT / "backend" / "server" / "routers" / "directories.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    endpoint = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "get_directory_metadata_assets_batch"
    )
    endpoint_source = ast.get_source_segment(source, endpoint)
    assert endpoint_source is not None
    assert 'allowed_asset_names = {"thumbnail", "video_preview"}' in endpoint_source
    assert 'for asset_name in asset_names' in endpoint_source
    assert '"asset_name": asset_name' in endpoint_source
    assert "MAX_PREVIEW_ASSET_BATCH_BYTES" in endpoint_source


def test_directory_preview_batch_accepts_at_most_16_file_ids():
    source = (ROOT / "backend" / "server" / "routers" / "directories.py").read_text(encoding="utf-8")
    assert '_PREVIEW_ASSET_BATCH_LIMIT = (' in source
    assert 'if not file_ids or len(file_ids) > 16:' in source
