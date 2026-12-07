import unittest
from unittest.mock import patch

from backend.server.app import validate_single_process_backend


class SingleProcessDeploymentTests(unittest.TestCase):
    def test_default_configuration_allows_one_process(self) -> None:
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("WEB_CONCURRENCY", None)
            validate_single_process_backend()

    def test_one_worker_is_allowed(self) -> None:
        with patch.dict("os.environ", {"WEB_CONCURRENCY": "1"}):
            validate_single_process_backend()

    def test_multiple_workers_are_rejected(self) -> None:
        for value in ("2", "4", "0", "auto"):
            with self.subTest(value=value), patch.dict("os.environ", {"WEB_CONCURRENCY": value}):
                with self.assertRaisesRegex(RuntimeError, "WEB_CONCURRENCY=1"):
                    validate_single_process_backend()

    def test_gunicorn_is_rejected(self) -> None:
        with patch.dict("os.environ", {"SERVER_SOFTWARE": "gunicorn/23.0.0"}):
            with self.assertRaisesRegex(RuntimeError, "Gunicorn workers are not supported"):
                validate_single_process_backend()


if __name__ == "__main__":
    unittest.main()
