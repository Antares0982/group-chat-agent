import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from PIL import Image

from group_chat.config import Config
from group_chat.gateway import Gateway
from group_chat.store import Store
from group_chat.worker import Worker, State


class GatewayBehavior(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = Config(
            {
                "group": "123",
                "workdir": temp.name,
                "agents": {k: {"name": k.upper(), "model": "mock"} for k in "abc"},
            }
        )
        self.store = Store(":memory:", self.cfg)
        self.addCleanup(self.store.db.close)
        self.bot = AsyncMock()
        self.gateway = Gateway(self.cfg, self.store, self.bot, self.root)
        self.gateway.online = {c: object() for c in "abc"}
        self.gateway.self_id = "99"

    async def test_receipt_and_echo(self):
        self.store.record(
            {
                "id": "7",
                "content": ["test"],
                "sender": {"kind": "user", "id": "8", "name": "User"},
            },
            {"a": 3},
            human=True,
            can_reset=True,
            received=1,
        )
        batch = self.store.claim("a", 10)
        self.assertTrue(self.store.begin("a", batch["id"]))
        self.bot.call.return_value = {"message_id": 87}
        await self.gateway.outgoing(
            "a", batch["id"], "send-1", [("text", "hey "), ("agent", "b")]
        )
        segments = self.bot.call.await_args.args[1]["message"]
        self.assertEqual(segments[0]["data"]["text"], "A：\n")
        view = self.store.project("b", self.store.event("87"))
        self.assertEqual(view["sender"], {"kind": "agent", "code": "a", "name": "A"})
        self.assertEqual(
            view["content"],
            ["hey ", {"mention": {"kind": "agent", "code": "b", "name": "B"}}],
        )
        self.assertEqual(
            self.store.db.execute("SELECT status FROM sends").fetchone()[0], "sent"
        )
        self.gateway.receive(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 123,
                "self_id": 99,
                "user_id": 99,
            }
        )
        self.assertTrue(self.gateway.queue.empty())
        self.gateway.classify = AsyncMock()
        await self.gateway.incoming(
            {
                "message_id": 88,
                "user_id": 43,
                "message": [
                    {"type": "reply", "data": {"id": 87}},
                    {"type": "at", "data": {"qq": "99"}},
                ],
            },
            self.gateway.online.copy(),
            100,
        )
        self.gateway.classify.assert_not_awaited()
        self.assertEqual(
            dict(
                self.store.db.execute(
                    "SELECT code,priority FROM audience WHERE seq=(SELECT seq FROM events WHERE mid='88')"
                )
            ),
            dict(a=2, b=1, c=1),
        )

    async def test_sticker_keeps_virtual_sender_and_quote_owner(self):
        self.store.record(
            {
                "id": "7",
                "content": ["hi"],
                "sender": {"kind": "user", "id": "8", "name": "U"},
            },
            {"a": 3},
            human=True,
            can_reset=True,
            received=1,
        )
        batch = self.store.claim("a", 10)["id"]
        self.assertTrue(self.store.begin("a", batch))
        self.bot.call.return_value = {"message_id": 89}
        await self.gateway.outgoing(
            "a", batch, "sticker", [], quote="7", media=(b"sticker", "sticker")
        )
        parts = self.bot.call.await_args.args[1]["message"]
        self.assertEqual([s["type"] for s in parts], ["reply", "image"])
        self.assertEqual(
            self.store.project("b", self.store.event("89"))["sender"]["code"], "a"
        )
        self.bot.call.return_value = {"message_id": 90}
        await self.gateway.outgoing("a", batch, "image", [], media=(b"image", "image"))
        self.assertEqual(
            self.bot.call.await_args.args[1]["message"][0]["data"]["text"], "A：\n"
        )

    async def test_moderation_shared_and_quarantine(self):
        buf = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buf, format="PNG")
        self.bot.image.return_value = buf.getvalue()
        media = self.gateway.media
        media.classify = AsyncMock(return_value=False)
        for key in ["one", "two", "one"]:
            self.assertFalse(await media.receive(key, "image", key))
        media.classify.assert_awaited_once()
        self.store.record(
            {
                "id": "1",
                "content": [{"kind": "image", "media": "one"}],
                "sender": {"kind": "user", "name": "A"},
            },
            {"a": 3},
            human=True,
            can_reset=True,
            received=1,
        )
        batch = self.store.claim("a", 100)
        media.quarantine(["one"])
        self.assertFalse(self.store.begin("a", batch["id"]))
        with self.assertRaises(ValueError):
            await media.read("a", "one")

    async def test_simultaneous_last_hop(self):
        self.store.db.execute("UPDATE chain SET hops=2,epoch=3")
        self.store.record(
            {
                "id": "1",
                "content": [],
                "sender": {"kind": "agent", "code": "c", "name": "C"},
            },
            {"a": 3, "b": 3},
            human=False,
            epoch=3,
            received=1,
        )
        claims = {c: self.store.claim(c, 100) for c in "ab"}
        self.assertTrue(self.store.begin("a", claims["a"]["id"]))
        self.assertFalse(self.store.begin("b", claims["b"]["id"]))
        self.assertEqual(
            self.store.db.execute("SELECT hops FROM chain").fetchone()[0], 3
        )

    async def test_zero_memory_removes_expired_entries(self):
        w = object.__new__(Worker)
        w.agent = self.cfg.agents["a"]
        w.cfg = self.cfg
        w.state = State(self.root)
        self.addCleanup(w.state.db.close)
        w.state.put("session", "existing")
        w.state.db.execute("INSERT INTO memory VALUES('obsolete','2025-01-01')")
        w.backend = AsyncMock()
        w.backend.ask.return_value = '{"valid":[],"new":[]}'
        await w.daily("2026-01-01")
        self.assertEqual(w.entries(), [])

    async def test_operator_handoff_saves_summary_without_sending_to_qq(self):
        w = object.__new__(Worker)
        w.agent = self.cfg.agents["a"]
        w.state = State(self.root)
        self.addCleanup(w.state.db.close)
        w.state.put("session", "existing")
        w.state.put("snapshot", "old")
        w.client = AsyncMock()
        w.backend = AsyncMock()
        w.backend.ask.return_value = '{"summary":"本轮交接"}'
        await w.command("operator_handoff")
        self.assertEqual(w.state.get("handoff"), "本轮交接")
        self.assertIsNone(w.state.get("session"))
        self.assertIsNone(w.state.get("snapshot"))
        await w.command("operator_handoff")
        w.backend.ask.assert_awaited_once()
        w.client.call.assert_not_awaited()
