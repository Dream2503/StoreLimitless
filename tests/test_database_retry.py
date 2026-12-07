"""Regression tests for bounded retries of transient database reads."""

import unittest

from backend.database.retry import retry_transient_read


class TransientConnectionError(Exception):
    pass


class DatabaseRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_complete_operation_then_returns_result(self) -> None:
        calls = 0

        async def operation() -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise TransientConnectionError("connection dropped")
            return "metadata"

        result = await retry_transient_read(
            operation,
            retryable_errors=(TransientConnectionError,),
            attempts=3,
            base_delay=0,
        )

        self.assertEqual(result, "metadata")
        self.assertEqual(calls, 3)

    async def test_exhausted_retries_reraise_last_connection_error(self) -> None:
        calls = 0

        async def operation() -> None:
            nonlocal calls
            calls += 1
            raise TransientConnectionError("database unavailable")

        with self.assertRaisesRegex(TransientConnectionError, "database unavailable"):
            await retry_transient_read(
                operation,
                retryable_errors=(TransientConnectionError,),
                attempts=3,
                base_delay=0,
            )

        self.assertEqual(calls, 3)

    async def test_non_connection_errors_are_not_retried(self) -> None:
        calls = 0

        async def operation() -> None:
            nonlocal calls
            calls += 1
            raise ValueError("invalid query")

        with self.assertRaisesRegex(ValueError, "invalid query"):
            await retry_transient_read(
                operation,
                retryable_errors=(TransientConnectionError,),
                attempts=3,
                base_delay=0,
            )

        self.assertEqual(calls, 1)

    async def test_invalid_attempt_count_is_rejected(self) -> None:
        async def operation() -> str:
            return "unused"

        with self.assertRaisesRegex(ValueError, "at least one"):
            await retry_transient_read(
                operation,
                retryable_errors=(TransientConnectionError,),
                attempts=0,
            )


if __name__ == "__main__":
    unittest.main()
