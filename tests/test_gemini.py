import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from group_chat.backends.acp import ACPError, check_login
from group_chat.config import Config
from group_chat.mcp import call
from group_chat.tools import Tools, current
from group_chat.worker import State, Worker

EXECUTOR_ERROR = "Agent execution terminated due to error."
PROVIDER_ERROR = {
    "code": -32603,
    "message": "A response attempt was discarded due to an unspecified provider stop reason\n"
    "Output retries exhausted after 4 attempts",
}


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

    def respond(self, *answers):
        (self.root / "responses.json").write_text(json.dumps(answers))

    async def turn(self, name):
        await self.worker.turn(
            {"id": name, "messages": [{"content": [name]}], "required": True}
        )

    def transcript(self):
        return json.loads((self.root / "latest-transcript.json").read_text())

    async def test_provider_error_hands_off_once_without_replaying_batch(self):
        await self.turn("earlier")
        self.worker.client.call.reset_mock()
        self.respond(EXECUTOR_ERROR)
        await self.turn("unsent")
        prompts = self.events("session/prompt")
        self.assertEqual(
            [p["sessionId"] for p in prompts], ["main", "main", "maintenance"]
        )
        self.assertIn("earlier", prompts[-1]["prompt"][0]["text"])
        self.assertNotIn("unsent", prompts[-1]["prompt"][0]["text"])
        self.assertEqual(self.events("session/new")[-1]["mcpServers"], [])
        self.assertIsNone(self.backend.bridge.env)
        self.assertIsNone(self.state.get("session"))
        self.assertEqual(self.state.get("handoff"), "交接")
        trace = self.transcript()
        self.assertEqual(trace["batch"], "unsent")
        self.assertEqual(trace["session"], "main")
        self.assertEqual(trace["status"], "failed")
        self.assertIn("earlier", trace["history"][0]["value"]["text"])
        self.assertIn(EXECUTOR_ERROR, str(trace["events"]))
        self.assertNotIn("maintenance", str(trace["events"]))
        self.assertNotIn("thought", str(trace["events"]))
        self.assertNotIn("ignore", str(trace["events"]))
        self.assertEqual(
            [c.args[0] for c in self.worker.client.call.await_args_list],
            ["begin", "finish"],
        )
        self.worker.client.call.assert_any_await(
            "finish", batch="unsent", status="failed"
        )
        await self.turn("later")
        self.assertEqual(self.transcript()["history"], [])
        next_prompt = self.events("session/prompt")[-1]
        self.assertEqual(next_prompt["sessionId"], "main-2")
        self.assertIn("交接", next_prompt["prompt"][0]["text"])
        self.assertNotIn("unsent", next_prompt["prompt"][0]["text"])
        self.assertIn({"sessionId": "main"}, self.events("session/close"))

    async def test_failed_handoff_starts_blank_with_daily_memory(self):
        self.state.db.execute("INSERT INTO memory VALUES('保留记忆','2026-12-12')")
        self.state.db.execute("INSERT INTO seen VALUES('old-image')")
        self.state.put("daily_saved", "2026-12-12")
        self.state.put("daily_done", "2026-12-12")
        self.state.put("model", "alternate")
        await self.turn("earlier")
        self.respond(PROVIDER_ERROR, EXECUTOR_ERROR)
        await self.turn("unsent")
        self.assertEqual(len(self.events("session/prompt")), 3)
        self.assertEqual(self.state.get("handoff"), "")
        self.assertIsNone(self.state.get("session"))
        self.assertIsNone(self.state.get("snapshot"))
        self.assertEqual(self.state.get("tokens"), 0)
        self.assertEqual(self.state.get("turn_count"), 0)
        self.assertFalse(self.state.db.execute("SELECT * FROM seen").fetchall())
        self.assertEqual(self.worker.entries(), ["保留记忆"])
        self.assertEqual(self.state.get("daily_saved"), "2026-12-12")
        self.assertEqual(self.state.get("daily_done"), "2026-12-12")
        self.assertEqual(self.state.get("model"), "alternate")
        await self.turn("later")
        last = self.events("session/prompt")[-1]
        self.assertEqual(last["sessionId"], "main-2")
        text = last["prompt"][0]["text"]
        self.assertIn("保留记忆", text)
        for old in ("以前", "earlier", "unsent"):
            self.assertNotIn(old, text)

    async def test_bad_recovery_summary_does_not_start_correction_loop(self):
        self.respond("", '{"summary":" "}')
        await self.turn("unsent")
        self.assertEqual(len(self.events("session/prompt")), 2)
        self.assertEqual(self.state.get("handoff"), "")
        self.assertIsNone(self.state.get("session"))

    async def test_handoff_commands_report_blank_fallback(self):
        for command in ("/new", "/compact"):
            with self.subTest(command=command):
                await self.turn("earlier")
                self.respond(EXECUTOR_ERROR)
                await self.worker.command(command)
                self.assertIsNone(self.state.get("session"))
                self.assertIn("空白", self.worker.client.call.await_args.kwargs["text"])

    async def test_login_error_does_not_reset_session(self):
        self.respond({"code": -32000, "message": EXECUTOR_ERROR})
        with self.assertRaises(ACPError):
            await self.turn("login")
        self.worker.client.ws.close.assert_awaited_once()
        self.assertEqual(len(self.events("session/prompt")), 1)
        self.assertEqual(self.state.get("session"), "main")
        self.assertEqual(self.state.get("handoff"), "以前")

    async def test_daily_handoff_failure_preserves_just_saved_memory(self):
        await self.turn("earlier")
        self.respond('{"valid":[],"new":["记忆"]}', PROVIDER_ERROR)
        await self.worker.daily("2026-12-12")
        self.assertEqual(len(self.events("session/prompt")), 3)
        self.assertEqual(self.worker.entries(), ["记忆"])
        self.assertEqual(self.state.get("daily_done"), "2026-12-12")
        self.assertEqual(self.state.get("handoff"), "")
        self.assertIsNone(self.state.get("session"))

    async def test_failed_daily_generation_preserves_prior_memory(self):
        await self.turn("earlier")
        self.state.db.execute("INSERT INTO memory VALUES('保留记忆','2026-12-11')")
        self.respond(EXECUTOR_ERROR, PROVIDER_ERROR)
        await self.worker.daily("2026-12-12")
        self.assertEqual(len(self.events("session/prompt")), 3)
        self.assertEqual(self.worker.entries(), ["保留记忆"])
        self.assertIsNone(self.state.get("daily_saved"))
        self.assertIsNone(self.state.get("daily_done"))
        self.assertIsNone(self.state.get("session"))

    async def test_malformed_json_still_corrected_and_error_can_be_quoted(self):
        self.respond("invalid", json.dumps({"text": EXECUTOR_ERROR, "sticker": "平静"}))
        await self.turn("discussion")
        self.assertEqual(
            [p["sessionId"] for p in self.events("session/prompt")], ["main", "main"]
        )
        self.assertEqual(self.state.get("turn_count"), 1)
        trace = self.transcript()
        self.assertEqual(
            trace["system"],
            self.events("session/new")[0]["_meta"]["antigravity"]["systemPrompt"][
                "append"
            ],
        )
        self.assertIn("terminal", [t["name"] for t in trace["tools"]])
        events = trace["events"]
        self.assertEqual(
            [e["value"]["text"] for e in events if e["kind"] == "input"],
            [p["prompt"][0]["text"] for p in self.events("session/prompt")],
        )
        self.assertIn({"kind": "reply", "value": "invalid"}, events)
        self.assertIn({"kind": "usage", "value": {"used": 88}}, events)
        self.assertIn({"kind": "assistant", "value": "interim"}, events)
        self.assertEqual(trace["status"], "completed")
        self.worker.client.call.assert_any_await(
            "finish", batch="discussion", status="completed"
        )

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
        self.assertEqual(
            new["_meta"]["antigravity"]["eagerMcpServers"], ["group_tools"]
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
        self.assertEqual(
            self.events("session/resume")[0]["_meta"]["antigravity"]["eagerMcpServers"],
            ["group_tools"],
        )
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
        self.assertEqual(
            self.events("session/load")[0]["_meta"]["antigravity"]["eagerMcpServers"],
            ["group_tools"],
        )

    async def test_maintenance_uses_separate_tool_free_history(self):
        await self.worker.turn(
            {"id": "a", "messages": [{"content": ["可见事实"]}], "required": True}
        )
        previous = self.transcript()
        await self.worker.daily("2026-12-12")
        self.assertEqual(self.transcript(), previous)
        self.assertIsNone(self.state.get("session"))
        self.assertEqual(self.state.get("handoff"), "交接")
        self.assertEqual(self.worker.entries(), ["记忆"])
        self.assertEqual(
            [p["mcpServers"] for p in self.events("session/new")[1:]], [[], []]
        )
        for p in self.events("session/new")[1:]:
            self.assertNotIn("eagerMcpServers", p["_meta"]["antigravity"])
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
