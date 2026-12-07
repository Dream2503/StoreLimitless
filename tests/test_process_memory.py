import asyncio
import unittest

from backend.database.memory_state import ProcessMemory, StateLockNotOwnedError


class ProcessMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.memory = ProcessMemory()
        await self.memory.initialize()

    async def asyncTearDown(self) -> None:
        await self.memory.aclose()

    async def test_values_mappings_and_expiry(self) -> None:
        await self.memory.set_value("session:one", "active")
        self.assertEqual(await self.memory.get_value("session:one"), "active")

        await self.memory.set_mapping("progress:one", "received", 128)
        await self.memory.set_mapping("progress:one", mapping={"status": "uploading"})
        self.assertEqual(await self.memory.get_field("progress:one", "received"), "128")
        self.assertEqual(
            await self.memory.get_mapping("progress:one"),
            {"received": "128", "status": "uploading"},
        )

        await self.memory.set_expiry("progress:one", 0.01)
        await asyncio.sleep(0.03)
        self.assertEqual(await self.memory.get_mapping("progress:one"), {})

    async def test_account_mappings_are_replaced_together(self) -> None:
        await self.memory.replace_mappings({
            "user:demo": {"username": "demo"},
            "user:demo:directories": {"10": '{"id":10}'},
            "user:demo:files": {"20": '{"id":20}'},
        })
        mappings = await self.memory.get_mappings((
            "user:demo",
            "user:demo:directories",
            "user:demo:files",
        ))
        self.assertEqual(mappings["user:demo"], {"username": "demo"})
        self.assertEqual(mappings["user:demo:directories"], {"10": '{"id":10}'})
        self.assertEqual(mappings["user:demo:files"], {"20": '{"id":20}'})

        await self.memory.replace_mappings({
            "user:demo": {"username": "demo"},
            "user:demo:directories": {},
            "user:demo:files": {},
        })
        self.assertEqual(await self.memory.get_mapping("user:demo:directories"), {})
        self.assertEqual(await self.memory.get_mapping("user:demo:files"), {})

    async def test_members_and_field_removal(self) -> None:
        self.assertEqual(await self.memory.add_members("user:jobs", "a", "b", "a"), 2)
        self.assertEqual(await self.memory.get_members("user:jobs"), {"a", "b"})
        self.assertEqual(await self.memory.remove_members("user:jobs", "a"), 1)
        self.assertEqual(await self.memory.get_members("user:jobs"), {"b"})

        await self.memory.set_mapping("progress:two", mapping={"0": "10", "1": "20"})
        self.assertTrue(await self.memory.contains_field("progress:two", "0"))
        self.assertEqual(await self.memory.remove_fields("progress:two", "0", "1"), 2)
        self.assertEqual(await self.memory.get_mapping("progress:two"), {})
        self.assertEqual(await self.memory.contains_key("progress:two", "missing"), 0)

    async def test_keyed_locks_serialize_access(self) -> None:
        first = self.memory.lock("batch:one")
        second = self.memory.lock("batch:one")
        self.assertTrue(await first.acquire())
        self.assertFalse(await second.acquire(blocking=False))
        await first.release()
        self.assertTrue(await second.acquire(blocking=False))
        await second.release()
        with self.assertRaises(StateLockNotOwnedError):
            await second.release()

    async def test_close_discards_transient_state(self) -> None:
        await self.memory.set_value("volatile", "present")
        await self.memory.aclose()
        with self.assertRaises(RuntimeError):
            await self.memory.get_value("volatile")


if __name__ == "__main__":
    unittest.main()
