import asyncio
import base64
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, UnixConnector, WSMsgType, web
from PIL import Image

from group_chat import tools
from group_chat.client import Client
from group_chat.config import Config
from group_chat.gateway import Gateway
from group_chat.napcat import ImageLinkRejected, OneBot
from group_chat.store import Store
from group_chat.worker import State, Worker


def png_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


class ForwardSupport(IsolatedAsyncioTestCase):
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

    async def send_forward_event(self, mid, seg_data, *, online=None):
        peers = (
            {c: self.gateway.online[c] for c in online}
            if online is not None
            else self.gateway.online.copy()
        )
        event = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 123,
            "self_id": 99,
            "message_id": mid,
            "user_id": 42,
            "sender": {"nickname": "Alice"},
            "message": [{"type": "forward", "data": seg_data}],
        }
        self.gateway.receive(event)
        ev, _, _ = self.gateway.queue.get_nowait()
        await self.gateway.incoming(ev, peers, 100)

    async def test_forward_collapsed_on_ingress_and_no_auto_attach(self):
        await self.send_forward_event("10", {"id": "fwd-1"})
        self.bot.forward.assert_not_awaited()
        self.bot.image.assert_not_awaited()
        self.assertEqual(
            self.store.db.execute("SELECT mid FROM counted_messages").fetchall()[0][0],
            "10",
        )
        batch = self.store.claim("a", 120)
        self.assertIsNotNone(batch)
        content = batch["messages"][0]["content"]
        self.assertEqual(len(content), 1)
        self.assertIn("forward", content[0])
        fid = content[0]["forward"]
        self.assertIsInstance(fid, str)

        # Worker turn must not attach any images for collapsed forward messages.
        w = object.__new__(Worker)
        w.cfg = self.cfg
        w.agent = self.cfg.agents["a"]
        w.work = self.root / "work-a"
        w.work.mkdir()
        w.state = State(self.root)
        self.addCleanup(w.state.db.close)
        w.group_prompt = ""
        w.system = "test"
        w.stickers = {"平静": None}
        w.client = AsyncMock()
        w.client.call.side_effect = lambda action, **p: (
            True if action == "begin" else None
        )
        w.backend = AsyncMock(spec=["ask"])
        w.backend.ask = AsyncMock(
            return_value='{"text":null,"sticker":"平静","reply":null}'
        )
        w.active = None
        w.reminder = None
        w.visible = False
        await w.turn(batch)
        ask_args = w.backend.ask.await_args.args
        self.assertEqual(ask_args[1], [])
        self.assertIn(fid, ask_args[0])

    async def test_nested_forward_expands_to_depth_3_and_truncates_depth_4(self):
        await self.send_forward_event("20", {"id": "fwd-1"})
        batch = self.store.claim("a", 120)
        self.assertTrue(self.store.begin("a", batch["id"]))
        fid = batch["messages"][0]["content"][0]["forward"]

        fwd_map = {
            "fwd-1": [
                {
                    "user_id": 1001,
                    "time": 1700000001,
                    "sender": {"user_id": 1001, "nickname": "U1"},
                    "message": [
                        {"type": "text", "data": {"text": "layer 1"}},
                        {"type": "forward", "data": {"id": "fwd-2"}},
                    ],
                }
            ],
            "fwd-2": [
                {
                    "type": "node",
                    "data": {
                        "uin": "1002",
                        "name": "U2",
                        "time": 1700000002,
                        "content": [
                            {"type": "text", "data": {"text": "layer 2"}},
                            {"type": "forward", "data": {"id": "fwd-3"}},
                        ],
                    },
                }
            ],
            "fwd-3": [
                {
                    "user_id": 1003,
                    "sender": {"nickname": "U3"},
                    "message": [
                        {"type": "text", "data": {"text": "layer 3"}},
                        {"type": "forward", "data": {"id": "fwd-4"}},
                        {
                            "type": "forward",
                            "data": {
                                "id": "fwd-4-inline",
                                "content": [
                                    {
                                        "user_id": 1004,
                                        "sender": {"nickname": "U4"},
                                        "message": [
                                            {"type": "text", "data": {"text": "hidden"}}
                                        ],
                                    }
                                ],
                            },
                        },
                    ],
                }
            ],
            "fwd-4": [
                {
                    "user_id": 1004,
                    "sender": {"nickname": "U4"},
                    "message": [{"type": "text", "data": {"text": "should not load"}}],
                }
            ],
        }
        fetched = []

        async def fake_forward(raw_id):
            fetched.append(raw_id)
            return fwd_map[raw_id]

        self.bot.forward.side_effect = fake_forward

        async def client_call(action, **params):
            return await self.gateway.rpc("a", action, params)

        client = AsyncMock()
        client.call.side_effect = client_call
        env = tools.Tools(self.cfg.agents["a"], self.root, None, client, batch["id"])
        token = tools.current.set(env)
        try:
            result = await tools.view_forward(fid)
        finally:
            tools.current.reset(token)

        self.assertEqual(fetched, ["fwd-1", "fwd-2", "fwd-3"])
        self.assertEqual(result["forward_id"], fid)
        m1 = result["messages"][0]
        self.assertEqual(m1["sender"], {"kind": "user", "id": "1001", "name": "U1"})
        self.assertEqual(m1["content"][0], "layer 1")
        m2 = m1["content"][1]["forward"]["messages"][0]
        self.assertEqual(m2["sender"], {"kind": "user", "id": "1002", "name": "U2"})
        self.assertEqual(m2["content"][0], "layer 2")
        m3 = m2["content"][1]["forward"]["messages"][0]
        self.assertEqual(m3["sender"], {"kind": "user", "id": "1003", "name": "U3"})
        self.assertEqual(
            m3["content"], ["layer 3", "嵌套过深无法显示", "嵌套过深无法显示"]
        )
        # Ensure output is pure JSON serializable with no image preview.
        json.dumps(result, ensure_ascii=False)
        self.assertNotIn("preview", result)

    async def test_forward_cycle_protection(self):
        await self.send_forward_event("21", {"id": "loop-a"})
        batch = self.store.claim("a", 120)
        self.assertTrue(self.store.begin("a", batch["id"]))
        fid = batch["messages"][0]["content"][0]["forward"]
        self.bot.forward.side_effect = lambda rid: (
            [
                {
                    "user_id": 1,
                    "sender": {"nickname": "A"},
                    "message": [{"type": "forward", "data": {"id": "loop-b"}}],
                }
            ]
            if rid == "loop-a"
            else [
                {
                    "user_id": 2,
                    "sender": {"nickname": "B"},
                    "message": [{"type": "forward", "data": {"id": "loop-a"}}],
                }
            ]
        )
        result = await self.gateway.rpc(
            "a", "forward", {"batch": batch["id"], "id": fid}
        )
        nested = result["messages"][0]["content"][0]["forward"]["messages"][0]
        self.assertEqual(nested["content"], ["嵌套过深无法显示"])

    async def test_forward_image_lazy_moderation_and_visibility(self):
        # Agent c is offline when forward message arrives.
        await self.send_forward_event("30", {"id": "fwd-img"}, online=("a", "b"))
        batch_a = self.store.claim("a", 120)
        batch_b = self.store.claim("b", 120)
        self.assertTrue(self.store.begin("a", batch_a["id"]))
        self.assertTrue(self.store.begin("b", batch_b["id"]))
        fid = batch_a["messages"][0]["content"][0]["forward"]

        # Offline agent c cannot read the forward message.
        self.store.record(
            {
                "id": "31",
                "content": ["hi"],
                "sender": {"kind": "user", "id": "42", "name": "U"},
            },
            {"c": 3},
            human=True,
            can_reset=True,
            received=121,
        )
        batch_c = self.store.claim("c", 130)
        self.assertTrue(self.store.begin("c", batch_c["id"]))
        with self.assertRaises(ValueError):
            await self.gateway.rpc("c", "forward", {"batch": batch_c["id"], "id": fid})

        ok_bytes = png_bytes((10, 200, 10))
        bad_bytes = png_bytes((200, 10, 10))
        self.bot.forward.return_value = [
            {
                "user_id": 55,
                "sender": {"nickname": "Sender"},
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": "ok.png",
                            "file_unique": "u-ok",
                            "url": "https://example.com/ok.png",
                            "sub_type": 0,
                        },
                    },
                    {
                        "type": "image",
                        "data": {
                            "file": "bad.png",
                            "file_unique": "u-bad",
                            "url": "https://example.com/bad.png",
                            "sub_type": 0,
                        },
                    },
                ],
            }
        ]

        # Expanding forward does NOT download or moderate any images.
        self.gateway.media.classify = AsyncMock(return_value=False)
        expanded = await self.gateway.rpc(
            "a", "forward", {"batch": batch_a["id"], "id": fid}
        )
        self.bot.image.assert_not_awaited()
        self.gateway.media.classify.assert_not_awaited()
        img_ok = expanded["messages"][0]["content"][0]["media"]
        img_bad = expanded["messages"][0]["content"][1]["media"]

        # Agent c still cannot view images from an unseen forward message.
        with self.assertRaises(ValueError):
            await self.gateway.rpc("c", "media", {"batch": batch_c["id"], "id": img_ok})
        self.bot.image.assert_not_awaited()

        # Agent a views ok image -> downloads, moderates, returns bytes.
        async def fake_image(file, *, fallback_url=None):
            return ok_bytes if file == "ok.png" else bad_bytes

        self.bot.image.side_effect = fake_image
        encoded = await self.gateway.rpc(
            "a", "media", {"batch": batch_a["id"], "id": img_ok}
        )
        self.assertEqual(base64.b64decode(encoded), ok_bytes)
        self.assertEqual(self.bot.image.await_count, 1)
        self.assertEqual(self.gateway.media.classify.await_count, 1)

        # Agent b expands forward and views the same ok image -> served from cache.
        await self.gateway.rpc("b", "forward", {"batch": batch_b["id"], "id": fid})
        encoded_b = await self.gateway.rpc(
            "b", "media", {"batch": batch_b["id"], "id": img_ok}
        )
        self.assertEqual(base64.b64decode(encoded_b), ok_bytes)
        self.assertEqual(self.bot.image.await_count, 1)
        self.assertEqual(self.gateway.media.classify.await_count, 1)

        # Agent a views bad image -> moderation blocks it without wiping outer event.
        self.gateway.media.classify = AsyncMock(return_value=True)
        with self.assertRaisesRegex(ValueError, "审核"):
            await self.gateway.rpc(
                "a", "media", {"batch": batch_a["id"], "id": img_bad}
            )
        self.assertEqual(self.bot.image.await_count, 2)
        self.assertEqual(self.gateway.media.classify.await_count, 1)
        self.assertEqual(self.store.event("30")["system"], 0)
        # Second attempt rejects immediately from blocked cache.
        with self.assertRaisesRegex(ValueError, "审核"):
            await self.gateway.rpc(
                "b", "media", {"batch": batch_b["id"], "id": img_bad}
            )
        self.assertEqual(self.bot.image.await_count, 2)
        self.assertEqual(self.gateway.media.classify.await_count, 1)

    async def test_onebot_forward_param_and_image_url_fallbacks(self):
        bot = OneBot(self.cfg)
        calls = []

        async def fake_call(action, params):
            calls.append((action, params))
            if action == "get_forward_msg" and "message_id" in params:
                raise RuntimeError("NapCat action failed")
            if action == "get_forward_msg":
                return {"messages": [{"user_id": 1, "message": []}]}
            raise RuntimeError("get_image failed")

        bot.call = fake_call
        msgs = await bot.forward("999")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(
            calls,
            [
                ("get_forward_msg", {"message_id": "999"}),
                ("get_forward_msg", {"id": "999"}),
            ],
        )

        data = png_bytes((0, 0, 255))
        bot._download_image_url = AsyncMock(return_value=data)
        got = await bot.image("missing.png", fallback_url="https://example.com/x.png")
        self.assertEqual(got, data)
        bot._download_image_url.assert_awaited_once_with("https://example.com/x.png")

    async def start_gateway(self):
        self.gateway.online.clear()
        pwd = self.enterContext(patch("group_chat.gateway.pwd"))
        pwd.getpwuid.return_value.pw_name = "group-chat-a"
        app = web.Application()
        app.router.add_get("/worker/{code}", self.gateway.connection)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        path = str(self.root / "gateway.sock")
        await web.UnixSite(runner, path).start()
        return path

    async def test_slow_forward_image_failure_keeps_worker_connected(self):
        await self.send_forward_event("40", {"id": "fwd-slow"})
        batch = self.store.claim("a", 120)
        self.assertTrue(self.store.begin("a", batch["id"]))
        fid = batch["messages"][0]["content"][0]["forward"]
        self.bot.forward.return_value = [
            {"message": [{"type": "image", "data": {"file": "slow.png"}}]}
        ]
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_image(file):
            started.set()
            await release.wait()
            raise ValueError("Image download failed")

        self.bot.image.side_effect = slow_image
        path = await self.start_gateway()
        async with (
            ClientSession(connector=UnixConnector(path=path)) as client,
            client.ws_connect("http://localhost/worker/a", autoping=False) as ws,
        ):
            params = {"batch": batch["id"], "id": fid}
            await ws.send_json({"id": "1", "action": "forward", "params": params})
            result = (await ws.receive_json(timeout=2))["result"]
            mid = result["messages"][0]["content"][0]["media"]
            await ws.send_json(
                {"id": "2", "action": "media", "params": {**params, "id": mid}}
            )
            try:
                await asyncio.wait_for(started.wait(), 2)
                await ws.ping(b"alive")
                pong = await ws.receive(timeout=2)
                self.assertEqual((pong.type, pong.data), (WSMsgType.PONG, b"alive"))
            finally:
                release.set()
            self.assertEqual(
                await ws.receive_json(timeout=2),
                {"id": "2", "error": "Image download failed"},
            )
            await ws.send_json({"id": "3", "action": "forward", "params": params})
            self.assertEqual(
                await ws.receive_json(timeout=2), {"id": "3", "result": result}
            )

    async def test_concurrent_media_and_disconnect(self):
        started = asyncio.Event()
        canceled = asyncio.Event()

        async def read(code, mid):
            if mid == "slow":
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    canceled.set()
            return b"fast"

        await self.send_forward_event("41", {"id": "fwd-concurrent"})
        batch = self.store.claim("a", 120)["id"]
        self.gateway.media.read = read
        path = await self.start_gateway()
        async with asyncio.timeout(3):
            async with Client(path, "a") as client:
                self.assertTrue(await client.call("begin", batch=batch))
                slow = asyncio.create_task(client.call("media", batch=batch, id="slow"))
                await started.wait()
                fast = await client.call("media", batch=batch, id="fast")
                self.assertEqual(base64.b64decode(fast), b"fast")
                self.assertFalse(slow.done())
            with self.assertRaises(ConnectionError):
                await slow
            await canceled.wait()

    async def test_forward_qq_url_precedes_uncached_filename(self):
        bot = OneBot(self.cfg)
        data = png_bytes((0, 0, 255))
        url = "https://multimedia.nt.qq.com.cn/download?test"
        bot.call = AsyncMock(return_value={"base64": base64.b64encode(data).decode()})
        bot._download_image_url = AsyncMock(return_value=data)
        self.assertEqual(await bot.image("file.png", fallback_url=url), data)
        bot._download_image_url.assert_awaited_once_with(url)
        bot.call.assert_not_awaited()

        # An expired link can return an HTML error with a successful HTTP status.
        bot._download_image_url.return_value = b"<html>expired</html>"
        self.assertEqual(await bot.image("file.png", fallback_url=url), data)
        bot.call.assert_awaited_once_with("get_image", {"file": "file.png"})

    async def test_forward_qq_url_still_rejects_non_public_dns(self):
        bot = OneBot(self.cfg)
        url = "https://multimedia.nt.qq.com.cn/download?test"
        records = [(2, 1, 6, "", ("198.18.0.8", 443))]
        with (
            patch.object(
                asyncio.get_running_loop(), "getaddrinfo", return_value=records
            ),
            self.assertRaisesRegex(ValueError, "non-public"),
        ):
            await bot.image(None, fallback_url=url)

    async def test_expired_forward_links_refresh_once_by_media_id(self):
        await self.send_forward_event("42", {"id": "original"})
        batch = self.store.claim("a", 120)
        self.assertTrue(self.store.begin("a", batch["id"]))
        fid = batch["messages"][0]["content"][0]["forward"]
        prefix = "https://multimedia.nt.qq.com.cn/download?"

        def nodes(names, key):
            return [
                {
                    "message": [
                        {
                            "type": "image",
                            "data": {"file": name, "url": prefix + name + key},
                        }
                        for name in names
                    ]
                }
            ]

        self.bot.forward.side_effect = [nodes("ab", "old"), nodes("ba", "new")]
        result = await self.gateway.read_forward("a", fid)
        mids = [item["media"] for item in result["messages"][0]["content"]]
        images = {name: png_bytes(color) for name, color in zip("ab", ["red", "blue"])}
        both_started = asyncio.Barrier(2)

        async def download(url):
            if url.endswith("old"):
                await both_started.wait()
                raise ImageLinkRejected("expired")
            return images[url.removeprefix(prefix).removesuffix("new")]

        bot = OneBot(self.cfg)
        bot._download_image_url = download
        self.gateway.media.bot = bot
        self.gateway.media.classify = AsyncMock(return_value=False)
        async with asyncio.timeout(3):
            results = await asyncio.gather(
                *(self.gateway.media.read("a", mid) for mid in mids)
            )
        self.assertEqual(results, list(images.values()))
        self.assertEqual(self.bot.forward.await_count, 2)
        self.assertEqual(self.gateway.media.classify.await_count, 2)
