import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import ClientResponseError
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from group_chat.backends import deepseek
from group_chat.config import Config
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

    async def test_gemini_continues_after_fetch_error(self):
        worker = self.worker("gemini")

        async def model(_model, llm_request, stream=False):
            last = llm_request.contents[-1].parts[0]
            if last.function_response:
                self.assertEqual(last.function_response.name, "fetch_url")
                self.assertEqual(
                    last.function_response.response, {"error": "工具服务返回 HTTP 404"}
                )
                part = types.Part.from_text(text=ANSWER)
            else:
                part = types.Part.from_function_call(
                    name="fetch_url", args={"url": URL}
                )
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

        with patch.object(Gemini, "generate_content_async", model):
            await self.expect_reply(worker)

    async def test_deepseek_continues_after_fetch_error(self):
        async def model(messages, info):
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
            await self.expect_reply(self.worker("deepseek"))

    async def test_cancel_during_gemini_tool_stops_the_turn(self):
        worker = self.worker("gemini")
        entered = asyncio.Event()

        async def wait_for_cancel(*args):
            entered.set()
            await asyncio.Future()

        async def model(_model, llm_request, stream=False):
            part = types.Part.from_function_call(name="fetch_url", args={"url": URL})
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

        self.fetch.side_effect = wait_for_cancel
        with patch.object(Gemini, "generate_content_async", model):
            task = asyncio.create_task(
                worker.turn({"id": "test", "required": True, "messages": []})
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.client.call.assert_any_await("finish", batch="test", status="canceled")
        self.assertFalse(
            any(c.args == ("send",) for c in self.client.call.await_args_list)
        )
