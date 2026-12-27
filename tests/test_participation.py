import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from group_chat.config import Config
from group_chat.gateway import Gateway
from group_chat.router import MODERATION_BLOCKED
from group_chat.store import Store


class Participation(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cfg = Config(
            {
                "group": 123,
                "workdir": str(self.root),
                "agents": {
                    code: {"model": "mock", "name": code.upper(), "probability": 0.1}
                    for code in ("a", "b")
                },
            }
        )
        self.store = Store(self.root / "gateway.sqlite", self.cfg)
        self.addCleanup(lambda: self.store.db.close())
        self.bot = AsyncMock()
        self.gw = Gateway(self.cfg, self.store, self.bot, self.root)
        self.gw.online = {code: AsyncMock(closed=False) for code in self.cfg.agents}
        self.gw.self_id = "99"

    async def incoming(self, mid, segments):
        self.gw.receive(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": 123,
                "message_id": mid,
                "self_id": 99,
                "user_id": 42,
                "message": segments,
            }
        )
        event, peers, _ = self.gw.queue.get_nowait()
        await self.gw.incoming(event, peers, 100)

    def echo(self, mid, segments):
        self.gw.receive(
            {
                "post_type": "message_sent",
                "message_type": "group",
                "group_id": 123,
                "message_id": mid,
                "self_id": 99,
                "user_id": 99,
                "message": segments,
            }
        )

    def counts(self):
        return dict(
            self.store.db.execute("SELECT mid,proactive_agent FROM counted_messages")
        )

    async def test_real_messages_and_send_attribution(self):
        text = {"type": "text", "data": {"text": "hello"}}
        sticker = {"type": "image", "data": {"sub_type": 1}}
        face = {"type": "face", "data": {"id": 1}}
        image = {"type": "image", "data": {"file": "test", "sub_type": 0}}
        self.gw.media.receive = AsyncMock(return_value=True)
        await self.incoming("1", [sticker, face, {"type": "record", "data": {}}])
        await self.incoming("2", [text, image, image, sticker])
        blocked_row = self.store.event("2")
        self.assertEqual(blocked_row["system"], 0)
        self.assertEqual(
            json.loads(blocked_row["body"])["content"], [MODERATION_BLOCKED]
        )
        self.assertEqual(
            dict(
                self.store.db.execute(
                    "SELECT code,priority FROM audience WHERE seq=?",
                    (blocked_row["seq"],),
                )
            ),
            {"a": 0, "b": 0},
        )
        self.assertIsNone(self.store.claim("a", 200))
        await self.incoming("3", [text, sticker])
        await self.incoming("3", [text])
        await self.incoming("4", [{"type": "text", "data": {"text": "/help a"}}])
        self.bot.call.return_value = {"message_id": 5}
        await self.gw.notice("A", "help")
        self.echo(5, [text])
        batch = self.store.claim("a", 200)["id"]
        self.assertTrue(self.store.begin("a", batch))
        self.echo(6, [text])
        self.bot.call.return_value = {"message_id": 6}
        await self.gw.outgoing("a", batch, "img", [], media=(b"image", "image"))
        self.bot.call.return_value = {"message_id": 7}
        await self.gw.outgoing("a", batch, "txt", [("text", "hello")])
        self.echo(7, [text])
        self.echo(8, [{"type": "text", "data": {"text": "A：\n"}}, face])
        self.bot.call.return_value = {"message_id": 8}
        await self.gw.outgoing("a", batch, "face", [("face", "1")])
        self.echo(8, [text, face])
        self.bot.call.return_value = {"message_id": 9}
        await self.gw.outgoing("a", batch, "sticker", [], media=(b"sticker", "sticker"))
        self.store.finish("a", batch, "completed")
        await self.incoming("10", [{"type": "reply", "data": {"id": 7}}, text])
        direct = self.store.claim("a", 205)["id"]
        self.assertTrue(self.store.begin("a", direct))
        self.bot.call.return_value = {"message_id": 11}
        await self.gw.outgoing("a", direct, "reply", [("text", "ok")])
        self.assertEqual(
            self.counts(),
            {
                "2": None,
                "3": None,
                "4": None,
                "5": None,
                "6": "a",
                "7": "a",
                "10": None,
                "11": None,
            },
        )

    def test_warmup_threshold_and_independent_sampling(self):
        db = self.store.db
        db.executemany(
            "INSERT INTO counted_messages VALUES(?,?)",
            [(str(i), "a" if i < 8 else "b" if i < 9 else None) for i in range(19)],
        )
        self.assertEqual(self.store.sample_probability("a"), 1)
        db.execute("UPDATE group_size SET members=10")
        # Warmup threshold stays 2 * members (20), regardless of agent count.
        self.assertEqual(self.store.sample_probability("a"), 1)
        self.store.count_received("20")
        # effective = members (10) + len(agents) (2) - 1 = 11, default freq = 0.8
        # a: active=8, total=20 -> 0.8 * 20 / (8 * 11) = 16 / 88 = 2 / 11
        # b: active=1, total=20 -> 1 * 11 = 11 <= 16 -> 1.0
        self.assertAlmostEqual(self.store.sample_probability("a"), 16 / 88)
        self.assertEqual(self.store.sample_probability("b"), 1)
        self.store.record(
            {"id": "trigger", "content": []},
            {"a": 1, "b": 1},
            human=True,
            can_reset=True,
            received=100,
        )
        with patch("group_chat.store.random.random", return_value=16 / 88):
            self.assertIsNone(self.store.claim("a", 115))
            self.assertIsNone(self.store.claim("a", 999))
            self.assertTrue(self.store.claim("b", 115))
        self.assertEqual(
            tuple(
                db.execute(
                    "SELECT silences,until FROM cadence WHERE code='a'"
                ).fetchone()
            ),
            (0, 0),
        )
        self.store.record(
            {"id": "at", "content": []},
            {"a": 3},
            human=True,
            can_reset=True,
            received=120,
        )
        with patch("group_chat.store.random.random", side_effect=AssertionError):
            self.assertTrue(self.store.claim("a", 121)["required"])
        for i in range(21, 111):
            self.store.count_received(str(i))
        self.assertEqual(self.store.sample_probability("a"), 1)

    def test_custom_adaptive_freq_and_agent_count_formula(self):
        self.store.cfg = Config(
            {
                "group": 123,
                "workdir": str(self.root),
                "agents": {
                    "gpt": {"name": "GPT", "model": "mock"},
                    "gemini": {
                        "name": "Gemini",
                        "model": "mock",
                        "sampling_mode": "adaptive",
                        "freq": 0.4,
                    },
                    "deepseek": {"name": "DeepSeek", "model": "mock"},
                },
            }
        )
        self.store.db.execute("UPDATE group_size SET members=10")
        # effective = 10 + 3 - 1 = 12, total = 20 (>= 2 * 10)
        self.store.db.executemany(
            "INSERT INTO counted_messages VALUES(?,?)",
            [
                (str(i), "gpt" if i < 2 else "gemini" if i < 4 else None)
                for i in range(20)
            ],
        )
        # gpt: freq=0.8 -> 0.8 * 20 / (2 * 12) = 16 / 24 = 2 / 3
        self.assertAlmostEqual(self.store.sample_probability("gpt"), 16 / 24)
        # gemini: freq=0.4 -> 0.4 * 20 / (2 * 12) = 8 / 24 = 1 / 3
        self.assertAlmostEqual(self.store.sample_probability("gemini"), 8 / 24)
        # deepseek: active=0 -> 1.0
        self.assertEqual(self.store.sample_probability("deepseek"), 1.0)

    def test_fixed_sampling_uses_one_draw_per_ordinary_batch(self):
        self.store.cfg = Config(
            {
                "group": 123,
                "workdir": str(self.root),
                "agents": {
                    "a": {
                        "name": "A",
                        "model": "mock",
                        "sampling_mode": "fixed",
                        "probability": 0.1,
                    },
                    "b": {"name": "B", "model": "mock", "sampling_mode": "adaptive"},
                },
            }
        )
        self.assertEqual(self.store.sample_probability("a"), 0.1)
        self.store.db.execute("UPDATE group_size SET members=10")
        self.store.db.executemany(
            "INSERT INTO counted_messages VALUES(?, 'a')",
            [(str(i),) for i in range(50)],
        )
        self.assertEqual(self.store.sample_probability("a"), 0.1)
        self.assertEqual(self.store.sample_probability("b"), 1)

        def record(mid, priority, received):
            self.store.record(
                {"id": mid, "content": []},
                {"a": priority},
                human=True,
                can_reset=True,
                received=received,
            )

        record("first", 1, 100)
        with patch("group_chat.store.random.random", return_value=0.1) as draw:
            self.assertIsNone(self.store.claim("a", 115))
            self.assertIsNone(self.store.claim("a", 180))
            draw.assert_called_once()
        record("second", 1, 181)
        with patch("group_chat.store.random.random", return_value=0.099):
            batch = self.store.claim("a", 196)
        self.assertFalse(batch["direct"])
        self.assertTrue(self.store.begin("a", batch["id"]))
        self.store.finish("a", batch["id"], "completed")
        record("direct", 3, 197)
        with patch("group_chat.store.random.random", side_effect=AssertionError):
            self.assertTrue(self.store.claim("a", 198)["required"])

    def test_fixed_sampling_config(self):
        def agent(**fields):
            cfg = Config(
                {
                    "group": 123,
                    "workdir": str(self.root),
                    "agents": {"a": {"name": "A", "model": "mock", **fields}},
                }
            )
            return cfg.agents["a"]

        for p in (0, 0.1, 1):
            self.assertEqual(
                agent(sampling_mode="fixed", probability=p).fixed_probability, p
            )
        self.assertIsNone(agent(probability=0.1).fixed_probability)
        self.assertEqual(agent().freq, 0.8)
        self.assertEqual(agent(freq=0.4).freq, 0.4)
        self.assertEqual(agent(sampling_mode="adaptive", freq=2).freq, 2.0)
        for f in (0, -0.5, None, True, float("nan"), float("inf"), "0.4"):
            with self.subTest(freq=f), self.assertRaises(ValueError):
                agent(freq=f)
        for p in (None, True, -1, 1.01, float("nan"), "0.1"):
            with self.subTest(p=p), self.assertRaises(ValueError):
                agent(sampling_mode="fixed", probability=p)
        with self.assertRaises(ValueError):
            agent(sampling_mode="unknown")
        # Default tools enabled for all agents unless overridden in [tools].
        self.assertEqual(agent().tools, ("view_forward", "view_image"))
        overridden = Config(
            {
                "group": 123,
                "workdir": str(self.root),
                "agents": {
                    "a": {"name": "A", "model": "mock"},
                    "b": {"name": "B", "model": "mock"},
                },
                "tools": {"view_image": ["a"]},
            }
        )
        self.assertEqual(overridden.agents["a"].tools, ("view_forward", "view_image"))
        self.assertEqual(overridden.agents["b"].tools, ("view_forward",))

        import tomllib

        example = Config(
            tomllib.loads(
                (
                    Path(__file__).resolve().parents[1] / "config.example.toml"
                ).read_text()
            )
        )
        self.assertIsNone(example.agents["gemini"].fixed_probability)
        self.assertEqual(example.agents["gemini"].freq, 0.4)
        self.assertEqual(example.agents["gpt"].freq, 0.8)
        self.assertEqual(example.agents["deepseek"].freq, 0.8)
        self.assertEqual(example.direct_trigger_rate, 0.15)
        self.assertEqual(example.direct_trigger_warmup, 14)
        for agent_cfg in example.agents.values():
            self.assertIn("view_image", agent_cfg.tools)
            self.assertIn("view_forward", agent_cfg.tools)

        def top(**fields):
            return Config(
                {
                    "group": 123,
                    "workdir": str(self.root),
                    "agents": {"a": {"name": "A", "model": "mock"}},
                    **fields,
                }
            )

        self.assertEqual(top().direct_trigger_rate, 0.15)
        self.assertEqual(top().direct_trigger_warmup, 14)
        self.assertEqual(top(direct_trigger_rate=0.2).direct_trigger_warmup, 10)
        self.assertEqual(top(direct_trigger_rate=0.1).direct_trigger_warmup, 20)
        self.assertEqual(top(direct_trigger_rate=1).direct_trigger_warmup, 2)
        for bad in (
            0,
            -0.1,
            1.01,
            None,
            True,
            False,
            float("nan"),
            float("inf"),
            "0.15",
        ):
            with self.subTest(direct_trigger_rate=bad), self.assertRaises(ValueError):
                top(direct_trigger_rate=bad)

    async def test_daily_member_lookup_persists_across_restart_and_failure(self):
        self.bot.call.return_value = {"group_id": 123, "member_count": 50}
        with patch("group_chat.router.time.time", return_value=1000):
            await asyncio.gather(
                self.gw.refresh_group_size(), self.gw.refresh_group_size()
            )
        self.bot.call.assert_awaited_once()
        self.store.count_received("old", reported_at=1)
        self.store.count_received("new")
        self.store.db.close()
        self.store = Store(self.root / "gateway.sqlite", self.cfg)
        self.gw.store = self.store
        self.assertEqual(self.counts(), {"new": None})
        self.bot.call.side_effect = TimeoutError
        with patch("group_chat.router.time.time", return_value=1000 + 86399):
            self.assertEqual(await self.gw.refresh_group_size(), 1)
        with patch("group_chat.router.time.time", return_value=1000 + 86400):
            await self.gw.refresh_group_size()
            await self.gw.refresh_group_size()
        self.assertEqual(self.bot.call.await_count, 2)
        self.assertEqual(
            self.store.db.execute("SELECT members FROM group_size").fetchone()[0], 50
        )
