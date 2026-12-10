import ast
import unittest
from pathlib import Path
from types import SimpleNamespace


from core.torrent.recovery import is_completed_torrent_file


class CompletedTorrentFileTests(unittest.TestCase):
    def make_file(self, **overrides):
        values = {
            "id": 42,
            "directory_id": 7,
            "name": "episode.mkv",
            "type": "video/x-matroska",
            "size": 20,
            "links": ["1399311590616203284/1001", "1399311590616203284/1002"],
            "links_loaded": True,
            "deleted_at": None,
            "username": "tester",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def matches(self, existing, **overrides):
        expected = {
            "directory_id": 7,
            "name": "episode.mkv",
            "size": 20,
            "expected_parts": 2,
        }
        expected.update(overrides)
        return is_completed_torrent_file(existing, **expected)

    def test_exact_durable_file_is_skipped(self):
        self.assertTrue(self.matches(self.make_file()))

    def test_different_directory_is_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(), directory_id=8))

    def test_different_name_is_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(), name="other.mkv"))

    def test_different_size_is_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(), size=21))

    def test_incomplete_chunk_references_are_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(links=["1399311590616203284/1001"])))

    def test_empty_chunk_reference_is_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(links=["", "1399311590616203284/1002"])))

    def test_unpersisted_or_unloaded_file_is_not_skipped(self):
        self.assertFalse(self.matches(self.make_file(id=None)))
        self.assertFalse(self.matches(self.make_file(links_loaded=False, links=[])))

    def test_trashed_file_is_not_skipped(self):
        from datetime import datetime, timezone
        self.assertFalse(self.matches(self.make_file(deleted_at=datetime.now(timezone.utc))))

    def test_folder_imports_use_one_bulk_database_lookup(self):
        """Torrent and HTTP directory retries must not perform one DB/cache lookup per file."""
        root = Path(__file__).resolve().parents[1]
        file_module = ast.parse((root / "backend" / "database" / "models" / "file.py").read_text(encoding="utf-8"))
        file_class = next(node for node in file_module.body if isinstance(node, ast.ClassDef) and node.name == "File")
        bulk_lookup = next(
            node for node in file_class.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_many_by_directory_names"
        )
        calls = {
            node.func.id for node in ast.walk(bulk_lookup)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("to_thread", calls)
        self.assertIn("unnest", (root / "backend" / "database" / "models" / "file.py").read_text(encoding="utf-8"))

        for relative_path in ("core/torrent/tasks.py", "core/ingestion/http_directory.py"):
            source = (root / relative_path).read_text(encoding="utf-8")
            module = ast.parse(source)
            self.assertIn("get_many_by_directory_names", source)
            self.assertFalse(
                any(
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "File"
                    for node in ast.walk(module)
                ),
                f"{relative_path} must not query existing files one at a time",
            )


if __name__ == "__main__":
    unittest.main()
