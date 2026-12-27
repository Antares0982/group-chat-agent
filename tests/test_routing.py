import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from group_chat.config import Config
from group_chat.router import MODERATION_BLOCKED, Router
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
            self.assertTrue(self.store.claim("b", 100))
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
        self.assertIsNone(command("/prompt b set x", None, self.cfg.agents))
        self.assertEqual(command("/model b", None, self.cfg.agents), ("b", "/model"))

    async def test_moderation_blocked_message_is_low_priority_context(self):
        # Seed an agent message so we can also test replying to an agent with a blocked image.
        self.store.record(
            {
                "id": "agent-1",
                "sender": {"kind": "agent", "code": "a", "name": "a"},
                "content": ["earlier"],
            },
            {c: 0 for c in "abc"},
            human=False,
            received=10,
        )
        with self.store.db:
            self.store.db.execute("UPDATE audience SET used=1")
            self.store.db.execute("UPDATE chain SET hops=3")

        # Agent c is offline when the blocked message arrives.
        self.r.online.pop("c")
        self.r.media.receive = AsyncMock(return_value=True)
        await self.human(
            100,
            [
                {"type": "reply", "data": {"id": "agent-1"}},
                {"type": "at", "data": {"qq": "222"}},
                {"type": "text", "data": {"text": "secret caption"}},
                {"type": "image", "data": {"file": "bad-1", "sub_type": 0}},
                {"type": "forward", "data": {"id": "fwd-secret"}},
            ],
        )

        # Reaction 479 is sent; classifier is skipped; chain hops are not reset.
        self.r.reaction.assert_awaited_once_with("100", 479)
        self.r.classify.assert_not_awaited()
        self.assertEqual(
            self.store.db.execute("SELECT hops FROM chain").fetchone()[0], 3
        )

        row = self.store.event("100")
        self.assertIsNotNone(row)
        self.assertEqual(row["system"], 0)
        body = json.loads(row["body"])
        self.assertEqual(body["id"], "100")
        self.assertEqual(body["sender"], {"kind": "user", "id": "7", "name": "caller"})
        self.assertEqual(body["reply"], "agent-1")
        self.assertEqual(body["content"], [MODERATION_BLOCKED])
        self.assertNotIn("secret caption", row["body"])
        self.assertNotIn("222", row["body"])
        self.assertEqual(
            dict(
                self.store.db.execute(
                    "SELECT code,priority FROM audience WHERE seq=?", (row["seq"],)
                )
            ),
            {"a": 0, "b": 0},
        )
        # No media or forward grants are attached to the blocked event.
        self.assertEqual(
            self.store.db.execute(
                "SELECT count(*) FROM event_media WHERE seq=?", (row["seq"],)
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.store.db.execute(
                "SELECT count(*) FROM event_forwards WHERE seq=?", (row["seq"],)
            ).fetchone()[0],
            0,
        )
        # Blocked image is quarantined in media table.
        self.assertEqual(
            self.store.db.execute("SELECT blocked FROM media").fetchall()[0][0], 1
        )
        # Cadence is not updated by low-priority blocked messages.
        self.assertEqual(
            self.store.db.execute(
                "SELECT last_arrival FROM cadence WHERE code='a'"
            ).fetchone()[0],
            0,
        )
        # Single (or multiple) blocked messages alone never trigger an agent.
        self.assertIsNone(self.store.claim("a", 100))
        self.assertIsNone(self.store.claim("b", 100))
        await self.human(
            101,
            [{"type": "image", "data": {"file": "bad-2", "sub_type": 0}}],
        )
        self.assertIsNone(self.store.claim("a", 200))

        # Agent c reconnects; a follow-up message quoting the blocked message triggers agents.
        self.r.online["c"] = object()
        await self.human(
            102,
            [
                {"type": "reply", "data": {"id": "100"}},
                {"type": "text", "data": {"text": "怎么被屏蔽了"}},
            ],
        )
        # Quoting a blocked user message does not treat it as an agent message.
        self.assertEqual(
            dict(
                self.store.db.execute(
                    "SELECT code,priority FROM audience WHERE seq=(SELECT seq FROM events WHERE mid='102')"
                )
            ),
            {"a": 1, "b": 1, "c": 1},
        )
        with patch("group_chat.store.random.random", return_value=0):
            batch_a = self.store.claim("a", 200)
            batch_c = self.store.claim("c", 200)
        self.assertIsNotNone(batch_a)
        self.assertEqual([m["id"] for m in batch_a["messages"]], ["100", "101", "102"])
        self.assertEqual(batch_a["messages"][0]["content"], [MODERATION_BLOCKED])
        self.assertEqual(batch_a["messages"][0]["reply"]["id"], "agent-1")
        self.assertEqual(batch_a["messages"][2]["reply"], {"id": "100"})
        # Agent c was offline during 100/101 so only sees 102 with unavailable reply.
        self.assertEqual([m["id"] for m in batch_c["messages"]], ["102"])
        self.assertEqual(
            batch_c["messages"][0]["reply"], {"id": "100", "unavailable": True}
        )

        # Once delivered, a later quote expands the blocked message with its placeholder.
        self.assertTrue(self.store.begin("a", batch_a["id"]))
        self.store.finish("a", batch_a["id"], "completed")
        await self.human(
            103,
            [
                {"type": "reply", "data": {"id": "100"}},
                {"type": "text", "data": {"text": "再看一眼"}},
            ],
        )
        projected = self.store.project("a", self.store.event("103"))
        self.assertEqual(projected["reply"]["id"], "100")
        self.assertEqual(projected["reply"]["content"], [MODERATION_BLOCKED])
        self.assertEqual(
            projected["reply"]["sender"],
            {"kind": "user", "id": "7", "name": "caller"},
        )


class DirectTriggerThrottle(IsolatedAsyncioTestCase):
    def make_router(self, db_path, **extra):
        cfg = Config(
            {
                "group": "123",
                "workdir": self.tmp.name,
                "admin": "999",
                "agents": {k: {"name": k, "model": "mock"} for k in "abc"},
                **extra,
            }
        )
        store = Store(db_path, cfg)
        r = Router(cfg, store, AsyncMock(), Path(self.tmp.name))
        r.online = {c: AsyncMock(closed=False) for c in "abc"}
        r.self_id = "222"
        r.classify = AsyncMock(return_value={"a"})
        r.reaction = AsyncMock()
        r.notice = AsyncMock()
        return cfg, store, r

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg, self.store, self.r = self.make_router(":memory:")
        self.addCleanup(self.store.db.close)

    async def send(self, mid, uid, segments, arrived=50, *, r=None):
        router = r or self.r
        event = {
            "message_id": str(mid),
            "user_id": int(uid),
            "sender": {"nickname": f"u{uid}"},
            "message": segments,
        }
        await router.incoming(event, router.online.copy(), arrived)

    def priorities(self, mid, *, store=None):
        st = store or self.store
        return dict(
            st.db.execute(
                "SELECT code,priority FROM audience WHERE seq=(SELECT seq FROM events WHERE mid=?)",
                (str(mid),),
            )
        )

    def seed_agent_msg(self, mid="agent-1", code="a", *, store=None):
        st = store or self.store
        st.record(
            {
                "id": mid,
                "sender": {"kind": "agent", "code": code, "name": code},
                "content": ["hello"],
            },
            {c: 0 for c in "abc"},
            human=False,
            received=1,
        )

    async def test_warmup_threshold_downgrade_and_recovery(self):
        self.seed_agent_msg()
        text = [{"type": "text", "data": {"text": "normal"}}]
        at_bot = [
            {"type": "at", "data": {"qq": "222"}},
            {"type": "text", "data": {"text": "ping"}},
        ]
        reply_bot = [
            {"type": "reply", "data": {"id": "agent-1"}},
            {"type": "text", "data": {"text": "re"}},
        ]
        # Warmup for default 0.15 is ceil(2 / 0.15) = 14.
        # 11 normal + 1 @bot + 1 reply = 13 messages -> all allowed during warmup.
        for i in range(1, 12):
            await self.send(f"n{i}", 42, text, arrived=10 + i)
            self.assertEqual(self.priorities(f"n{i}"), {"a": 1, "b": 1, "c": 1})
        await self.send("d12", 42, at_bot, arrived=30)
        self.assertEqual(self.priorities("d12"), {"a": 3, "b": 1, "c": 1})
        self.assertEqual(self.r.classify.await_count, 1)
        await self.send("d13", 42, reply_bot, arrived=31)
        self.assertEqual(self.priorities("d13"), {"a": 2, "b": 1, "c": 1})

        # Clear pending candidates so we can check whether throttled messages trigger claim().
        with self.store.db:
            self.store.db.execute("UPDATE audience SET used=1")
            self.store.db.execute("UPDATE chain SET hops=3")

        # Message 14 is @bot: total=14 >= 14, direct=3 >= 0.15*14 (2.1) -> throttled!
        await self.send("d14", 42, at_bot, arrived=40)
        self.assertEqual(self.r.classify.await_count, 1)
        self.r.reaction.assert_not_awaited()
        self.assertEqual(self.priorities("d14"), {"a": 0, "b": 0, "c": 0})
        self.assertEqual(
            self.store.db.execute("SELECT hops FROM chain").fetchone()[0], 3
        )
        body14 = self.store.event("d14")["body"]
        self.assertIn('"unresolved"', body14)
        self.assertNotIn("222", body14)
        self.assertIsNone(self.store.claim("a", 100))

        # Stickers, QQ faces, and blocked images cannot dilute the denominator.
        for i in range(25):
            await self.send(
                f"stk{i}",
                42,
                [
                    {"type": "image", "data": {"sub_type": 1}},
                    {"type": "face", "data": {"id": 1}},
                ],
                arrived=41 + i,
            )
            self.assertEqual(self.priorities(f"stk{i}"), {"a": 0, "b": 0, "c": 0})
        self.r.media.receive = AsyncMock(return_value=True)
        await self.send(
            "blk1",
            42,
            [
                {"type": "text", "data": {"text": "blocked"}},
                {"type": "image", "data": {"file": "bad", "sub_type": 0}},
            ],
            arrived=70,
        )
        blk_row = self.store.event("blk1")
        self.assertEqual(blk_row["system"], 0)
        self.assertEqual(self.priorities("blk1"), {"a": 0, "b": 0, "c": 0})
        self.assertEqual(json.loads(blk_row["body"])["content"], [MODERATION_BLOCKED])
        self.assertIsNone(self.store.claim("a", 200))
        self.assertEqual(
            tuple(
                self.store.db.execute(
                    "SELECT count(*), sum(direct) FROM user_messages WHERE uid='42'"
                ).fetchone()
            ),
            (14, 3),
        )

        # Reply to bot and reply+@bot while throttled: downgraded & counted once each.
        await self.send("d15", 42, reply_bot, arrived=71)
        self.assertEqual(self.priorities("d15"), {"a": 0, "b": 0, "c": 0})
        await self.send(
            "d16",
            42,
            [
                {"type": "reply", "data": {"id": "agent-1"}},
                {"type": "at", "data": {"qq": "222"}},
                {"type": "text", "data": {"text": "both"}},
            ],
            arrived=72,
        )
        self.assertEqual(self.priorities("d16"), {"a": 0, "b": 0, "c": 0})
        self.assertEqual(self.r.classify.await_count, 1)
        self.assertEqual(
            tuple(
                self.store.db.execute(
                    "SELECT count(*), sum(direct) FROM user_messages WHERE uid='42'"
                ).fetchone()
            ),
            (16, 5),
        )

        # Slash commands while throttled are intercepted and downgraded.
        await self.send(
            "cmd1", 42, [{"type": "text", "data": {"text": "/status a"}}], arrived=73
        )
        await self.send(
            "cmd2",
            42,
            [
                {"type": "at", "data": {"qq": "222"}},
                {"type": "text", "data": {"text": " /new a"}},
            ],
            arrived=74,
        )
        await self.send(
            "cmd3",
            42,
            [
                {"type": "reply", "data": {"id": "agent-1"}},
                {"type": "text", "data": {"text": "/stop"}},
            ],
            arrived=75,
        )
        for mid in ("cmd1", "cmd2", "cmd3"):
            self.assertEqual(self.store.event(mid)["system"], 0)
            self.assertEqual(self.priorities(mid), {"a": 0, "b": 0, "c": 0})
        self.r.online["a"].send_json.assert_not_awaited()
        self.r.notice.assert_not_awaited()

        # Fresh user 50: test exact 3/20 == 0.15 boundary and recovery at 3/21.
        for i in range(1, 12):
            await self.send(f"u50-n{i}", 50, text, arrived=100 + i)
        for i in range(12, 15):
            await self.send(f"u50-d{i}", 50, at_bot, arrived=100 + i)
        # 3/14 throttled; send 6 normal msgs -> 3/15 .. 3/20 all >= 0.15 -> still throttled.
        for i in range(15, 21):
            await self.send(f"u50-n{i}", 50, text, arrived=100 + i)
            self.assertEqual(self.priorities(f"u50-n{i}"), {"a": 0, "b": 0, "c": 0})
        # 21st normal msg -> 3/21 < 0.15 -> recovers immediately and resets chain!
        with self.store.db:
            self.store.db.execute("UPDATE chain SET hops=3")
        await self.send("u50-n21", 50, text, arrived=130)
        self.assertEqual(self.priorities("u50-n21"), {"a": 1, "b": 1, "c": 1})
        self.assertEqual(
            self.store.db.execute("SELECT hops FROM chain").fetchone()[0], 0
        )

    async def test_admin_exempt_and_passive_context_visibility(self):
        at_bot = [
            {"type": "at", "data": {"qq": "222"}},
            {"type": "text", "data": {"text": "admin ping"}},
        ]
        # Admin sends 20 consecutive @bot messages + slash command -> never throttled.
        for i in range(1, 21):
            await self.send(f"adm{i}", 999, at_bot, arrived=10 + i)
            self.assertEqual(self.priorities(f"adm{i}"), {"a": 3, "b": 1, "c": 1})
        self.assertEqual(self.r.classify.await_count, 20)
        await self.send(
            "adm-cmd",
            999,
            [{"type": "text", "data": {"text": "/status a"}}],
            arrived=40,
        )
        self.assertEqual(self.store.event("adm-cmd")["system"], 1)
        self.r.online["a"].send_json.assert_awaited_once()

        # Throttled user 42's message does not wake agents, but stays visible as context
        # when another non-throttled user 43 triggers a turn.
        with self.store.db:
            self.store.db.execute("UPDATE audience SET used=1")
            self.store.db.executemany(
                "INSERT INTO user_messages VALUES(?,?,?)",
                [(f"seed{i}", "42", 1 if i < 5 else 0) for i in range(15)],
            )
        await self.send(
            "t-msg", 42, [{"type": "text", "data": {"text": "background"}}], arrived=100
        )
        self.assertEqual(self.priorities("t-msg"), {"a": 0, "b": 0, "c": 0})
        self.assertIsNone(self.store.claim("a", 200))
        await self.send(
            "other-msg",
            43,
            [{"type": "text", "data": {"text": "wake up"}}],
            arrived=110,
        )
        self.assertEqual(self.priorities("other-msg"), {"a": 1, "b": 1, "c": 1})
        with patch("group_chat.store.random.random", return_value=0):
            batch = self.store.claim("a", 200)
        self.assertIsNotNone(batch)
        self.assertEqual([m["id"] for m in batch["messages"]], ["t-msg", "other-msg"])

    async def test_sticker_reply_to_bot_counts_and_exact_decimal_boundary(self):
        # 0.14 * 50 == 7.000000000000001 in IEEE 754 float; must still throttle at 7/50.
        _, store, r = self.make_router(":memory:", direct_trigger_rate=0.14)
        self.addCleanup(store.db.close)
        self.seed_agent_msg(store=store)
        with store.db:
            store.db.executemany(
                "INSERT INTO user_messages VALUES(?,?,?)",
                [(f"m{i}", "42", 1 if i < 6 else 0) for i in range(49)],
            )
        # 50th message is a sticker-only reply to bot: counts as direct=7, total=50 -> throttled!
        await self.send(
            "stk-reply",
            42,
            [
                {"type": "reply", "data": {"id": "agent-1"}},
                {"type": "image", "data": {"sub_type": 1}},
            ],
            arrived=100,
            r=r,
        )
        self.assertEqual(
            self.priorities("stk-reply", store=store), {"a": 0, "b": 0, "c": 0}
        )
        self.assertEqual(
            tuple(
                store.db.execute(
                    "SELECT count(*), sum(direct) FROM user_messages WHERE uid='42'"
                ).fetchone()
            ),
            (50, 7),
        )

    async def test_counts_start_after_deployment_and_persist_across_restart(self):
        db_path = Path(self.tmp.name) / "persist.sqlite"
        _, store1, r1 = self.make_router(db_path)
        # Pre-existing events without user_messages (migrated history) do not count.
        for i in range(20):
            store1.record(
                {
                    "id": f"legacy-{i}",
                    "sender": {"kind": "user", "id": "42", "name": "u42"},
                    "content": [
                        {"mention": {"kind": "agent", "code": "a", "name": "a"}}
                    ],
                },
                {"a": 0, "b": 0, "c": 0},
                human=True,
                received=i,
            )
        at_bot = [
            {"type": "at", "data": {"qq": "222"}},
            {"type": "text", "data": {"text": "hi"}},
        ]
        # First 13 live @bot messages stay in warmup (legacy events ignored).
        for i in range(13):
            await self.send(f"live-{i}", 42, at_bot, arrived=100 + i, r=r1)
            self.assertEqual(
                self.priorities(f"live-{i}", store=store1), {"a": 3, "b": 1, "c": 1}
            )
        store1.db.close()

        # Reopen after restart: 14th message hits ceil(2/0.15)=14 and throttles immediately.
        _, store2, r2 = self.make_router(db_path)
        self.addCleanup(store2.db.close)
        await self.send("live-13", 42, at_bot, arrived=200, r=r2)
        self.assertEqual(
            self.priorities("live-13", store=store2), {"a": 0, "b": 0, "c": 0}
        )
        r2.classify.assert_not_awaited()
