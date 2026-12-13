import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from group_chat.backends.acp import check_login
from group_chat.config import Config
from group_chat.mcp import call
from group_chat.tools import Tools, current
from group_chat.worker import State, Worker


class GeminiACP(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, STATE_DIRECTORY=str(self.root)))
        create = asyncio.create_subprocess_exec
        fake = Path(__file__).with_name("fake_agy.py").resolve()

        async def spawn(cmd, *args, **kw):
            self.assertEqual(args[0], "acp")
            self.assertIn("--include-default-customizations=false", args)
            self.assertIn("--sandbox", args)
            self.assertNotIn("--dangerously-skip-permissions", args)
            self.assertNotIn("CREDENTIALS_DIRECTORY", kw["env"])
            return await create(sys.executable, "-I", str(fake), **kw)

        self.enterContext(patch("asyncio.create_subprocess_exec", spawn))
        self.state = State(self.root)
        self.addCleanup(self.state.db.close)
        self.state.put("session", "adk-id")
        self.state.put("tokens", 2000)
        self.state.put("snapshot", "stale")
        self.state.put("handoff", "以前")
        cfg = Config(
            {
                "group": 123,
                "workdir": str(self.root / "work"),
                "agents": {
                    "gemini": {"name": "哈基米", "model": "test", "daily_handoff": True}
                },
                "tools": {"terminal": ["gemini"]},
            }
        )
        self.worker = Worker(cfg, "gemini", AsyncMock(), self.state)
        self.backend = self.worker.backend
        self.addAsyncCleanup(self.backend.close)
        await self.backend.start()

    def events(self, method):
        return [
            d["params"]
            for d in map(json.loads, (self.root / "events").read_text().splitlines())
            if d["method"] == method
        ]

    async def test_login_required(self):
        self.assertEqual(await check_login(), 1)

    async def test_approve_only_active_registered_mcp_calls_once(self):
        env = Tools(
            self.worker.agent, self.worker.work, self.state, self.worker.client, "a"
        )
        lease = current.set(env)
        try:
            await self.backend.ask("test permissions")
        finally:
            current.reset(lease)
        acp = self.backend.acp
        request = {
            "sessionId": "main",
            "toolCall": {"name": "mcp_group_tools_view_image"},
            "options": [{"kind": "allow_once", "optionId": "once"}],
        }
        self.assertEqual(acp.permission("main", request), {"outcome": "cancelled"})
        self.backend.bridge.env = env
        request["options"][0]["kind"] = "allow_always"
        self.assertEqual(acp.permission("main", request), {"outcome": "cancelled"})

    async def test_migrate_resume_model_and_images(self):
        self.assertIsNone(self.state.get("session"))
        self.assertIsNone(self.state.get("snapshot"))
        self.assertEqual(self.state.get("handoff"), "以前")
        image = {"type": "image", "data": "YQ==", "mimeType": "image/png"}
        answer = await self.backend.ask("hello", [image])
        self.assertEqual(json.loads(answer)["text"], "你好")
        self.assertEqual(self.state.get("tokens"), 88)
        self.assertEqual(self.events("session/prompt")[0]["prompt"][1], image)
        (new,) = self.events("session/new")
        self.assertIn(
            self.worker.system, new["_meta"]["antigravity"]["systemPrompt"]["append"]
        )
        self.assertIn("terminal", new["mcpServers"][0]["args"])
        self.assertNotIn("send_image", new["mcpServers"][0]["args"])
        self.assertEqual(
            [c["value"] for c in self.events("session/set_config_option")],
            ["default", "test", "low"],
        )
        await self.backend.acp.close()
        await self.backend.ask("resume")
        self.assertEqual(self.events("session/resume")[0]["sessionId"], "main")
        await self.worker.command("/model alternate")
        await self.backend.ask("next")
        self.assertEqual(
            self.events("session/set_config_option")[-1]["value"], "alternate"
        )

    async def test_missing_session_resets_snapshot(self):
        self.state.put("session", "missing")
        self.state.put("snapshot", "old")
        await self.backend.prepare()
        self.assertEqual(self.state.get("session"), "main")
        self.assertIsNone(self.state.get("snapshot"))
        self.assertEqual(len(self.events("session/load")), 1)

    async def test_maintenance_uses_separate_tool_free_history(self):
        await self.worker.turn(
            {"id": "a", "messages": [{"content": ["可见事实"]}], "required": True}
        )
        await self.worker.daily("2026-12-12")
        self.assertIsNone(self.state.get("session"))
        self.assertEqual(self.state.get("handoff"), "交接")
        self.assertEqual(self.worker.entries(), ["记忆"])
        self.assertEqual(
            [p["mcpServers"] for p in self.events("session/new")[1:]], [[], []]
        )
        for p in self.events("session/prompt")[1:]:
            self.assertEqual(p["sessionId"], "maintenance")
            self.assertIn("可见事实", p["prompt"][0]["text"])
        self.assertEqual(len(self.events("session/close")), 2)

    async def test_compact_before_snapshot(self):
        await self.worker.turn({"id": "a", "messages": [], "required": True})
        self.state.put("tokens", 150000)
        await self.worker.turn({"id": "b", "messages": [], "required": True})
        self.assertIn("交接", self.events("session/prompt")[-1]["prompt"][0]["text"])

    async def test_disconnect_does_not_resubmit(self):
        with self.assertRaises(ConnectionError):
            await self.backend.ask("disconnect")
        self.assertEqual(len(self.events("session/prompt")), 1)
        await self.backend.ask("next")
        self.assertEqual(len(self.events("session/resume")), 1)

    async def test_cancel_notifies_agent(self):
        task = asyncio.create_task(self.backend.ask("wait"))
        async with asyncio.timeout(5):
            while not (self.root / "events").exists() or not self.events(
                "session/prompt"
            ):
                await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.events("session/cancel"), [{"sessionId": "main"}])

    async def test_tool_permissions_and_preview(self):
        self.assertTrue((await call(self.root, "view_image", {}))["isError"])
        self.backend.bridge.env = Tools(
            self.worker.agent, self.worker.work, self.state, self.worker.client, "a"
        )
        self.assertTrue((await call(self.root, "send_image", {}))["isError"])
        preview = {"type": "image", "data": "YWJj", "mimeType": "image/png"}
        with patch.dict(
            "group_chat.mcp.REGISTRY",
            view_image=AsyncMock(
                return_value={"preview": preview, "path": "image.png"}
            ),
        ):
            result = await call(self.root, "view_image", {"image_id": "id"})
        self.assertEqual(result["content"][1], preview)
