"""Regression checks for on-demand clipboard synchronization."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _function(source: str, name: str, *, asynchronous: bool = True) -> ast.AST:
    module = ast.parse(source)
    expected = ast.AsyncFunctionDef if asynchronous else ast.FunctionDef
    return next(node for node in module.body if isinstance(node, expected) and node.name == name)


def test_app_startup_and_login_do_not_sync_clipboard():
    source = (ROOT / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")

    assert "syncClipboardCache" not in source
    assert "AUTH_SESSION_START_EVENT" in source  # Other session handling remains intact.


def test_clipboard_page_fetches_only_when_the_page_mounts_and_waits_for_result():
    source = (
        ROOT / "frontend" / "src" / "pages" / "dashboard" / "components" / "ClipboardPage.jsx"
    ).read_text(encoding="utf-8")
    component = source[source.index("export default function ClipboardPage"):]

    assert "void loadClipboard();" in component
    assert "const freshItems = await syncClipboardCache(token);" in component
    assert "Loading your clipboard…" in component
    assert component.index("await syncClipboardCache(token)") < component.index("await readClipboardCache(token)")


def test_registration_does_not_create_or_download_clipboard_document():
    source = (ROOT / "backend" / "server" / "routers" / "accounts.py").read_text(encoding="utf-8")
    register = ast.get_source_segment(source, _function(source, "register"))
    assert register is not None
    assert "_get_clipboard_file_sync" not in register
    assert "_read_clipboard_document" not in register
    assert "_write_clipboard_document" not in register


def test_authenticated_clipboard_get_is_the_explicit_discord_read_path():
    source = (ROOT / "backend" / "server" / "routers" / "accounts.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    getter = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "list_clipboard_items"
    )
    getter_source = ast.get_source_segment(source, getter)
    reader = next(
        node for node in module.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_read_clipboard_document"
    )
    reader_source = ast.get_source_segment(source, reader)

    assert getter_source is not None and "_read_clipboard_document(file)" in getter_source
    assert 'if file is None:' in getter_source
    assert 'return {"items": []}' in getter_source
    assert reader_source is not None and "file.download_part(" in reader_source
