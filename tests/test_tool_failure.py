import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import ClientResponseError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from group_chat.backends import deepseek
from group_chat.config import Config
from group_chat.mcp import call
from group_chat.worker import State, Worker

URL = "https://example.org/article"
ANSWER = '{"text":"网页读取失败（HTTP 404）。","sticker":"平静","reply":null}'


class ToolFailure(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "model").write_text("test-only")
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(root)))
        self.cfg = Config(
            {
                "group": "123",
                "workdir": str(root / "work"),
                "agents": {
                    c: {"name": c, "model": "test"} for c in ("gemini", "deepseek")
                },
                "tools": {"fetch_url": ["gemini", "deepseek"]},
            }
        )
        self.state = State(root)
        self.addCleanup(self.state.db.close)
        self.client = AsyncMock()
        self.fetch = self.enterContext(
            patch(
                "group_chat.tools.web_request",
                side_effect=ClientResponseError(
                    None, (), status=404, message="private response"
                ),
            )
        )

    def worker(self, code):
        worker = Worker(self.cfg, code, self.client, self.state)
        self.addAsyncCleanup(worker.backend.close)
        return worker

    async def expect_reply(self, worker):
        await worker.turn({"id": "test", "required": True, "messages": []})
        self.fetch.assert_awaited_once_with("fetch_url", "fetch", {"url": URL})
        sends = [c for c in self.client.call.await_args_list if c.args == ("send",)]
        self.assertEqual(
            [c.kwargs["text"] for c in sends], ["网页读取失败（HTTP 404）。"]
        )
        self.client.call.assert_any_await("finish", batch="test", status="completed")

    async def gemini(self):
        worker = self.worker("gemini")
        backend = worker.backend
        await backend.start()
        backend.session = AsyncMock()
        backend.configure = AsyncMock()
        backend.sid = "test"

        async def prompt(method, params, update):
            self.assertEqual(method, "session/prompt")
            update(
                {
                    "sessionUpdate": "tool_call",
                    "name": "mcp_group_tools_fetch_url",
                    "rawInput": {"url": URL},
                    "toolCallId": "call-1",
                }
            )
            reply = await call(self.state.root, "fetch_url", {"url": URL})
            self.assertTrue(reply["isError"])
            self.assertEqual(reply["content"][0]["text"], "工具服务返回 HTTP 404")
            update(
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call-1",
                    "status": "failed",
                }
            )
            update(
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": ANSWER},
                }
            )
            return {"stopReason": "end_turn"}

        backend.request = prompt
        return worker

    def transcript(self):
        return json.loads((self.state.root / "latest-transcript.json").read_text())

    async def test_gemini_continues_after_fetch_error(self):
        await self.expect_reply(await self.gemini())
        events = self.transcript()["events"]
        (tool,) = [e["value"] for e in events if e["kind"] == "tool"]
        self.assertEqual(tool["arguments"], {"url": URL})
        self.assertEqual(tool["error"], "工具服务返回 HTTP 404")
        self.assertEqual(tool["id"], "call-1")
        self.assertNotIn("private response", str(events))

    async def test_deepseek_continues_after_fetch_error(self):
        async def model(messages, info):
            self.assertEqual(
                info.model_settings["extra_body"]["response_format"],
                {"type": "json_object"},
            )
            last = messages[-1].parts[-1]
            if isinstance(last, ToolReturnPart):
                self.assertEqual(last.tool_name, "fetch_url")
                self.assertEqual(last.outcome, "failed")
                self.assertEqual(last.content, "工具服务返回 HTTP 404")
                return ModelResponse(parts=[TextPart(ANSWER)])
            return ModelResponse(parts=[ToolCallPart("fetch_url", {"url": URL})])

        with (
            patch.object(deepseek, "DeepSeekProvider"),
            patch.object(
                deepseek, "DeepSeekChatModel", return_value=FunctionModel(model)
            ),
        ):
            worker = self.worker("deepseek")
            await self.expect_reply(worker)
            trace = self.transcript()
            events = trace["events"]
            self.assertEqual(trace["history"], [])
            self.assertIn("fetch_url", [t["name"] for t in trace["tools"]])
            self.assertEqual(
                [e["value"] for e in events if e["kind"] == "request"], [1, 2]
            )
            self.assertEqual(sum(e["kind"] == "usage" for e in events), 2)
            (result,) = [e["value"] for e in events if e["kind"] == "tool-return"]
            self.assertEqual(result["result"], "工具服务返回 HTTP 404")
            self.assertNotIn("private response", str(trace))
            self.assertNotIn("test-only", str(trace))
            await worker.turn({"id": "next", "required": True, "messages": []})
            self.assertIn(ANSWER, str(self.transcript()["history"]))

    async def test_deepseek_correction_is_not_a_future_example(self):
        calls = []

        async def model(messages, info):
            calls.append((messages, info))
            return ModelResponse(parts=[TextPart(next(outputs))])

        outputs = iter(["bad output", "   ", ANSWER, '{"text":null}', "摘要"])
        with (
            patch.object(deepseek, "DeepSeekProvider"),
            patch.object(
                deepseek, "DeepSeekChatModel", return_value=FunctionModel(model)
            ),
        ):
            worker = self.worker("deepseek")
            await worker.turn({"id": "first", "required": True, "messages": []})
            await worker.turn({"id": "next", "required": False, "messages": []})
            self.assertTrue(await worker.backend.compact())

        self.assertEqual(len(calls), 5)
        for _, info in calls[:4]:
            self.assertEqual(
                info.model_settings["extra_body"]["response_format"],
                {"type": "json_object"},
            )
            self.assertIn('{"text":null}', info.instructions)
        self.assertIn("bad output", str(calls[1][0]))
        for _, info in calls[1:3]:
            self.assertEqual(info.model_settings["tool_choice"], "none")
        history = str(calls[3][0])
        self.assertIn(ANSWER, history)
        self.assertNotIn("bad output", history)
        self.assertNotIn("应用纠错", history)
        self.assertNotIn("response_format", calls[-1][1].model_settings["extra_body"])
        sends = [c for c in self.client.call.await_args_list if c.args == ("send",)]
        self.assertEqual(len(sends), 1)

    async def test_cancel_during_gemini_tool_stops_the_turn(self):
        worker = await self.gemini()
        entered = asyncio.Event()
        canceled = asyncio.Event()

        async def wait_for_cancel(*args):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                canceled.set()

        self.fetch.side_effect = wait_for_cancel
        task = asyncio.create_task(
            worker.turn({"id": "test", "required": True, "messages": []})
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(canceled.is_set())
        self.assertEqual(self.transcript()["status"], "canceled")
        self.assertEqual(self.transcript()["events"][-1]["value"]["status"], "canceled")
        self.client.call.assert_any_await("finish", batch="test", status="canceled")
        self.assertFalse(
            any(c.args == ("send",) for c in self.client.call.await_args_list)
        )
