from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from group_chat.config import Config
from group_chat.router import Router
from group_chat.store import Store
from group_chat.protocol import text_parts, command


class Routing(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(
            {
                "group": "123",
                "workdir": self.tmp.name,
                "agents": {
                    k: {
                        "name": k,
                        "model": "mock",
                        "probability": 0.1 if k == "b" else 1,
                    }
                    for k in "abc"
                },
            }
        )
        self.store = Store(":memory:", self.cfg)
        self.addCleanup(self.store.db.close)
        self.r = Router(self.cfg, self.store, AsyncMock(), Path(self.tmp.name))
        self.r.online = {c: object() for c in "abc"}
        self.r.self_id = "222"
        self.r.classify = AsyncMock(return_value=set())
        self.r.reaction = AsyncMock()

    async def human(self, mid, segments):
        event = {
            "message_id": mid,
            "user_id": 7,
            "sender": {"nickname": "caller"},
            "message": segments,
        }
        await self.r.incoming(event, self.r.online.copy(), 50)

    async def test_unresolved_has_normal_priority_for_every_online_agent(self):
        await self.human(
            8,
            [
                {"type": "at", "data": {"qq": "222"}},
                {"type": "text", "data": {"text": "来看看"}},
            ],
        )
        self.r.reaction.assert_awaited_once_with("8", 10067)
        self.assertEqual(
            [r[0] for r in self.store.db.execute("SELECT priority FROM audience")],
            [1, 1, 1],
        )
        self.assertNotIn("222", self.store.event("8")["body"])
        with patch("group_chat.store.random.random", return_value=0.6):
            self.assertIsNone(self.store.claim("b", 100))
            self.assertIsNone(self.store.claim("b", 500))
            self.assertTrue(self.store.claim("a", 100))

    async def test_targets_quotes_and_offline_visibility(self):
        self.r.classify.return_value = {"a", "c"}
        await self.human(1, [{"type": "at", "data": {"qq": "222"}}])
        self.assertEqual(
            dict(self.store.db.execute("SELECT code,priority FROM audience")),
            dict(a=3, b=1, c=3),
        )
        self.r.online.pop("c")
        await self.human(2, [{"type": "text", "data": {"text": "private to online"}}])
        self.r.online["c"] = object()
        await self.human(
            3,
            [
                {"type": "reply", "data": {"id": 2}},
                {"type": "text", "data": {"text": "look"}},
            ],
        )
        self.assertTrue(
            self.store.project("c", self.store.event("3"))["reply"]["unavailable"]
        )
        self.assertIsNone(self.store.visible("c", "2"))

    async def test_peer_chain_is_atomic_and_real_human_resets(self):
        await self.human(1, [{"type": "text", "data": {"text": "hello"}}])
        with patch("group_chat.store.random.random", return_value=0):
            for c in "abc":
                t = self.store.claim(c, 1000)
                self.assertTrue(self.store.begin(c, t["id"]))
                self.store.finish(c, t["id"], "completed")
        epoch = self.store.db.execute("select epoch from chain").fetchone()[0]
        for idx in range(4):
            c = "abc"[idx % 3]
            self.store.record(
                {
                    "id": str(idx + 10),
                    "sender": {"kind": "agent", "code": "other", "name": "peer"},
                    "content": ["hey"],
                },
                {c: 3},
                human=False,
                epoch=epoch,
                received=1000,
            )
            t = self.store.claim(c, 2000)
            if idx == 3:
                self.assertIsNone(t)
            else:
                self.assertTrue(self.store.begin(c, t["id"]))
                self.store.finish(c, t["id"], "completed")
        self.assertEqual(
            self.store.db.execute("select hops from chain").fetchone()[0], 3
        )
        await self.human(20, [{"type": "face", "data": {"id": "1"}}])
        self.assertEqual(
            self.store.db.execute("select hops from chain").fetchone()[0], 3
        )
        await self.human(21, [{"type": "text", "data": {"text": "resume"}}])
        self.assertEqual(
            self.store.db.execute("select hops from chain").fetchone()[0], 0
        )

    def test_typed_mentions(self):
        self.assertEqual(
            text_parts("@a [at:agent:a][at:user:47]", self.cfg.agents),
            [("text", "@a "), ("agent", "a"), ("user", "47")],
        )
        self.assertEqual(
            command("/prompt b set x", None, self.cfg.agents), ("b", "/prompt set x")
        )
