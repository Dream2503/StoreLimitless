import unittest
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


if __name__ == "__main__":
    unittest.main()
