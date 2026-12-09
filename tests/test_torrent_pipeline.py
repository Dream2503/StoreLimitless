import unittest

from core.torrent.pipeline import ReadyParts


class ReadyPartsWindowTests(unittest.TestCase):
    def test_only_admitted_files_are_returned(self):
        pending = ReadyParts(
            [(0, 0, 8), (1, 8, 8), (2, 16, 8)],
            chunk_size=8,
            piece_length=8,
        )

        selected = pending.take(
            lambda _piece: True,
            capacity=8,
            eligible_files={1},
        )

        self.assertEqual([part.file_index for part in selected], [1])

    def test_window_can_be_refilled_without_losing_queued_parts(self):
        pending = ReadyParts(
            [(0, 0, 8), (1, 8, 8), (2, 16, 8)],
            chunk_size=8,
            piece_length=8,
        )

        first_window = pending.take(
            lambda _piece: True,
            capacity=8,
            eligible_files={0, 1},
        )
        second_window = pending.take(
            lambda _piece: True,
            capacity=8,
            eligible_files={2},
        )

        self.assertEqual({part.file_index for part in first_window}, {0, 1})
        self.assertEqual([part.file_index for part in second_window], [2])

    def test_unrestricted_mode_keeps_all_selected_files_eligible(self):
        pending = ReadyParts(
            [(0, 0, 8), (1, 8, 8)],
            chunk_size=8,
            piece_length=8,
        )

        selected = pending.take(lambda _piece: True, capacity=8)

        self.assertEqual({part.file_index for part in selected}, {0, 1})


if __name__ == "__main__":
    unittest.main()
