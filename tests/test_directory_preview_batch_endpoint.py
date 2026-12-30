"""Regression checks for one streamed request per directory's preview assets."""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_directory_preview_assets_endpoint_streams_all_assets_in_one_response():
    source = (ROOT / "backend" / "server" / "routers" / "directories.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    endpoint = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "get_directory_metadata_assets"
    )
    endpoint_source = ast.get_source_segment(source, endpoint)
    assert endpoint_source is not None
    assert 'allowed_asset_names = {"thumbnail", "video_preview"}' in endpoint_source
    assert "for file_id in requested_ids" in endpoint_source
    assert "for asset_name in asset_names" in endpoint_source
    assert "StreamingResponse(" in endpoint_source
    assert "async def stream_directory_assets()" in endpoint_source
    assert "aiofiles.open(asset_path, \"rb\")" in endpoint_source
    assert "MAX_PREVIEW_ASSET_BATCH_BYTES" not in endpoint_source


def test_directory_preview_endpoint_accepts_the_entire_directory_and_keeps_legacy_route():
    source = (ROOT / "backend" / "server" / "routers" / "directories.py").read_text(encoding="utf-8")
    assert '_PREVIEW_ASSET_DIRECTORY_LIMIT = (' in source
    assert '{"max_length": 10000}' in source
    assert 'if not file_ids or len(file_ids) > 10000:' in source
    assert '@router.post("/directory/{did}/metadata/assets")' in source
    assert '@router.post("/directory/{did}/metadata/assets/batch")' in source


def test_preview_assets_remain_scoped_to_active_files_directly_inside_owned_directory():
    source = (ROOT / "backend" / "server" / "routers" / "directories.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    endpoint = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "get_directory_metadata_assets"
    )
    endpoint_source = ast.get_source_segment(source, endpoint)
    assert endpoint_source is not None
    assert 'Directory.get(user.username, did=did)' in endpoint_source
    assert 'File.get_all(user.username, directory_id=did)' in endpoint_source
    assert 'if item.id is not None and item.deleted_at is None' in endpoint_source
    assert 'file_id in active_ids' in endpoint_source


def test_dashboard_uses_one_low_priority_directory_request_and_aborts_when_inactive():
    source = (
        ROOT / "frontend" / "src" / "pages" / "dashboard" / "hooks" / "useDashboardData.js"
    ).read_text(encoding="utf-8")
    assert '"/metadata/assets/batch"' not in source
    assert len(re.findall(r"/metadata/assets`", source)) == 1
    assert "consumePreviewAssetStream(" in source
    assert 'priority: "low"' in source
    assert "if (!active || !treeLoaded) return;" in source
    assert "previewStreamControllerRef.current?.abort();" in source
