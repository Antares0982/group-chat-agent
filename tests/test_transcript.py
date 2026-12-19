import asyncio
import json
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from openai_codex.generated.v2_all import ThreadItem, ThreadTokenUsage, Turn

from group_chat.config import Config
from group_chat.transcript import FILENAME, clean
from group_chat.worker import State, Worker

EXPORT = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1]
        / ".agents/skills/export-pi-transcript/scripts/export_transcript.py"
    )
)


def event(method, **fields):
    return SimpleNamespace(method=method, payload=SimpleNamespace(**fields))


def item(kind, **fields):
    body = ThreadItem.model_validate({"type": kind, "id": kind, **fields})
    return event("item/completed", item=body)


class CodexTranscript(IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / FILENAME
        self.state = State(root)
        self.addCleanup(self.state.db.close)
        cfg = Config(
            {
                "group": "123",
                "workdir": str(root / "work"),
                "agents": {"gpt": {"name": "GPT", "model": "test"}},
                "tools": {"terminal": ["gpt"]},
            }
        )
        with patch("group_chat.backends.gpt.AsyncCodex"):
            self.worker = Worker(cfg, "gpt", AsyncMock(), self.state)
        self.worker.backend.codex._client.request = AsyncMock()
        self.state.put("session", "thread")
        self.thread = self.worker.backend.thread = AsyncMock()
        self.thread.id = "thread"
        self.thread.read.return_value = SimpleNamespace(
            thread=SimpleNamespace(turns=[])
        )
        self.turn = self.thread.turn.return_value
        self.turn.id = "turn"
        self.batch = {"id": "batch", "required": False, "messages": []}

    def read(self):
        return EXPORT["parse"](self.path.read_text(), "gpt")

    async def test_full_turn_and_private_rendering(self):
        old = Turn(
            id="old",
            status="completed",
            items=[
                {
                    "id": "msg",
                    "type": "userMessage",
                    "content": [
                        {"type": "text", "text": "历史输入"},
                        {"type": "image", "url": "data:image/png;base64,YWJjZA=="},
                    ],
                },
                {"type": "reasoning", "id": "hidden", "content": ["private thought"]},
                {"id": "answer", "type": "agentMessage", "text": "历史回复"},
            ],
        )
        self.thread.read.return_value.thread.turns.append(old)
        self.batch["messages"] = [{"content": [{"kind": "image", "media": "img1"}]}]
        preview = {"type": "image", "mimeType": "image/png", "data": "YWJjZA=="}
        counts = {
            "totalTokens": 123,
            "inputTokens": 100,
            "outputTokens": 23,
            "reasoningOutputTokens": 7,
            "cachedInputTokens": 9,
        }

        async def stream():
            yield item("reasoning", content=["private thought"])
            yield item(
                "agentMessage",
                phase="commentary",
                text='{"text":"稍等","sticker":"平静"}',
            )
            yield item(
                "commandExecution",
                command="pwd",
                cwd="/work",
                commandActions=[],
                status="completed",
                aggregatedOutput="/work",
                source="agent",
                exitCode=0,
            )
            yield item(
                "mcpToolCall",
                server="group_tools",
                tool="view_image",
                arguments={"image_id": "img1"},
                result={"content": [preview]},
                status="completed",
            )
            yield event(
                "thread/tokenUsage/updated",
                token_usage=ThreadTokenUsage(last=counts, total=counts),
            )
            yield item("contextCompaction")
            yield item("agentMessage", phase="final_answer", text='{"text":null}')
            yield event(
                "turn/completed", turn=Turn(id="turn", status="completed", items=[])
            )

        self.turn.stream = stream
        with (
            patch("group_chat.tools.Tools.media", AsyncMock(return_value=b"abcd")),
            patch("group_chat.worker.image_preview", return_value=(preview, None)),
        ):
            await self.worker.turn(self.batch)
        self.thread.read.assert_awaited_once_with(include_turns=True)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        data = self.read()
        self.assertEqual(data["injection"], "developer")
        self.assertEqual(data["snapshot"], json.loads(self.worker.snapshot()))
        self.assertEqual(
            data["events"][0]["value"]["images"],
            [{"media": "img1", "mimeType": "image/png", "bytes": 4, "type": "image"}],
        )
        self.assertEqual(data["delivery"], "sent")
        markdown = EXPORT["render"](data)
        for value in (
            "历史输入",
            "历史回复",
            "稍等",
            "pwd",
            "view_image",
            "cached_input_tokens",
            "上下文压缩",
            "img1",
        ):
            self.assertIn(value, markdown)
        for value in ("private thought", "YWJjZA=="):
            self.assertNotIn(value, self.path.read_text())

    async def test_silence_history_failure_and_no_request(self):
        self.thread.read.side_effect = RuntimeError("private message")

        async def stream():
            yield item("agentMessage", phase="final_answer", text='{"text":null}')
            yield event(
                "turn/completed", turn=Turn(id="turn", status="completed", items=[])
            )

        self.turn.stream = stream
        await self.worker.turn(self.batch)
        previous = self.read()
        self.assertEqual(previous["delivery"], "silent")
        self.assertTrue(previous["notes"])
        self.assertNotIn("private message", str(previous))
        self.worker.client.call.return_value = False
        await self.worker.turn(self.batch)
        self.assertEqual(self.read(), previous)
        self.worker.client.call.return_value = True
        with patch(
            "group_chat.transcript.os.replace", side_effect=OSError("disk full")
        ):
            await self.worker.turn(self.batch)
        self.assertEqual(self.read(), previous)
        self.assertFalse(list(self.path.parent.glob(".transcript-*")))
        self.worker.client.call.assert_any_await(
            "finish", batch="batch", status="completed"
        )

    async def test_timeout_interrupts_and_preserves_partial_output(self):
        async def stream():
            yield event(
                "item/agentMessage/delta", item_id="partial", delta="未完的回复"
            )
            await asyncio.Future()

        self.turn.stream = stream
        await self.worker.guarded(self.worker.turn(self.batch), 0.25)
        self.turn.interrupt.assert_awaited_once()
        data = self.read()
        self.assertEqual(data["status"], "timeout")
        self.assertEqual(data["events"][-1], {"kind": "partial", "value": "未完的回复"})

    def test_redaction(self):
        data = clean(
            {
                "headers": {"Authorization": "secret", "api_key": "secret"},
                "token": "secret",
                "diagnostic": "Bearer secret",
                "preview": {
                    "type": "image",
                    "data": "YWJjZA==",
                    "mimeType": "image/jpeg",
                },
            }
        )
        self.assertNotIn("secret", str(data))
        self.assertEqual(data["preview"]["bytes"], 4)
