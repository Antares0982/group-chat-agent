import ast
import asyncio
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from group_chat import tools
from group_chat.backends.deepseek import with_preview
from group_chat.bilibili import card_text, video_url
from group_chat.mcp import ToolBridge, call
from group_chat.router import has_chat_content
from group_chat.video_service import arguments, dispatch
from group_chat.video_sheets import cached_sheets, overview_times, window_times


class VideoTests(unittest.IsolatedAsyncioTestCase):
    def test_sheet_sampling_and_intervals(self):
        times, fps = overview_times(60011, [250, 45758, 47759, 49759], [45000])
        self.assertEqual(fps, 1)
        self.assertEqual(times, list(range(0, 60000, 1000)))
        for duration, budget in [(180000, 96), (3600000, 120)]:
            frames = range(0, duration, 1000)
            times, fps = overview_times(duration, frames, [45000, 53000])
            self.assertIsNone(fps)
            self.assertEqual(len(times), budget)
            self.assertEqual(times, sorted(set(times)))
            self.assertLess(times[0], 1000)
            self.assertGreaterEqual(times[-1], duration - 1000)
            self.assertTrue(any(abs(t - 45000) <= 500 for t in times))
        times = window_times(45000, 55000, 3, 60011)
        self.assertEqual((len(times), times[0], times[-1]), (30, 45000, 54667))
        with self.assertRaises(ValueError):
            window_times(0, 60000, 3, 60011)
        for args in (
            {"at": "1", "start": "0", "end": "2"},
            {"start": "0"},
            {"start": "-1", "end": "2"},
            {"start": "0", "end": "2", "fps": True},
            {"start": "0", "end": "2", "fps": 9},
        ):
            with self.assertRaises(ValueError):
                arguments("video_frames", {"video_id": "vid_1234", **args})

    def test_cached_sheets_survive_repeated_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frame = root / "frame.jpg"
            Image.new("RGB", (160, 90), "navy").save(frame)
            video = {"width": 160, "height": 90, "sha256": "abc", "source_path": ""}
            times = list(range(0, 13000, 1000))
            first = cached_sheets(root, video, dict.fromkeys(times, frame), times, 1)
            with patch("group_chat.video_sheets.decode_window") as decode:
                self.assertEqual(first, cached_sheets(root, video, {}, times, 1))
                decode.assert_not_called()
            self.assertEqual(len(first), 2)
            with Image.open(io.BytesIO(base64.b64decode(first[0]["data"]))) as sheet:
                self.assertEqual(sheet.size, (1348, 1110))

    async def test_ready_ingest_delivers_all_sheets_once_per_turn(self):
        images = [
            {"type": "image", "mimeType": "image/jpeg", "data": data}
            for data in ("YWJj", "ZGVm")
        ]
        state = "running"

        class Server:
            def _load_cfg(self):
                return None

            def handle_message(self, request):
                data = {
                    "state": state,
                    "video_id": "vid_1234",
                    "job_id": "job_0123456789ab",
                }
                if request["method"] == "tools/call" and state == "running":
                    assert request["params"]["arguments"]["media"] == "full"
                content = [{"type": "text", "text": json.dumps(data)}]
                return {"id": request["id"], "result": {"content": content}}

        async def serve(reader, writer):
            while line := await reader.readline():
                response = dispatch(Server(), json.loads(line))
                if response:
                    writer.write(json.dumps(response).encode() + b"\n")
                    await writer.drain()
            writer.close()

        agent = SimpleNamespace(tools=["video_ingest"])
        env = tools.Tools(agent, None, None, None, "batch")
        job = {"job_id": "job_0123456789ab"}
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "test.sock")
            bridge = ToolBridge(Path(directory), agent.tools)
            token = tools.current.set(env)
            try:
                await bridge.start()
                async with await asyncio.start_unix_server(serve, path=path):
                    with (
                        patch.object(tools, "VIDEO_SOCKET", path),
                        patch(
                            "group_chat.video_service.video_sheets",
                            return_value=({}, images),
                        ) as sheets,
                    ):
                        pending = await tools.video_ingest("BV1FPmQzEExS")
                        self.assertEqual(pending["state"], "running")
                        sheets.assert_not_called()
                        state = "ready"
                        result = await with_preview(tools.video_ingest)(**job)
                        self.assertEqual(
                            [p.data for p in result.content], [b"abc", b"def"]
                        )
                        self.assertNotIn("previews", result.return_value)
                        again = await tools.video_ingest(**job)
                        self.assertFalse(tools.pop_previews(again))
                        bridge.env = tools.Tools(agent, None, None, None, "other")
                        reply = await call(Path(directory), "video_ingest", job)
                        self.assertEqual(reply["content"][1:], images)
                        self.assertNotIn("YWJj", reply["content"][0]["text"])
            finally:
                tools.current.reset(token)
                await bridge.close()

    def test_card_and_plain_link_identify_the_same_part(self):
        url = "https://www.bilibili.com/video/BV12N4y1M7rh/"
        shared = url + "?share_source=qq&p=2"
        card = json.dumps(
            {"meta": {"detail_1": {"desc": "视频标题", "jumpUrl": shared}}}
        )
        self.assertEqual(card_text(card), "视频标题\n" + url + "?p=2")
        self.assertTrue(has_chat_content([{"type": "json", "data": {"data": card}}]))
        self.assertEqual(
            arguments("video_ingest", {"source": shared})["source"], url + "?p=2"
        )
        self.assertEqual(video_url("BV12N4y1M7rh"), url)
        self.assertEqual(
            video_url("https://b23.tv/JrNSje4?share_medium=android"),
            "https://b23.tv/JrNSje4",
        )
        self.assertIsNone(card_text("null"))
        self.assertIsNone(
            card_text(
                json.dumps(
                    {"meta": {"detail_1": {"qqdocurl": "https://example.com/a"}}}
                )
            )
        )
        for args in (
            {"source": "/tmp/input"},
            {"source": shared, "force": True},
            {"source": shared, "job_id": "job_123"},
        ):
            with self.assertRaises(ValueError):
                arguments("video_ingest", args)

    async def test_worker_reads_mcp_text_and_image(self):
        preview = {"type": "image", "mimeType": "image/jpeg", "data": "YWJj"}
        calls = []

        async def serve(reader, writer):
            for _ in range(3):
                req = json.loads(await reader.readline())
                calls.append(req)
                if "id" in req:
                    result = {
                        "content": [preview, {"type": "text", "text": '{"ok":true}'}]
                    }
                    writer.write(
                        json.dumps({"id": req["id"], "result": result}).encode() + b"\n"
                    )
                    await writer.drain()
            writer.close()

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "test.sock")
            async with await asyncio.start_unix_server(serve, path=path):
                env = SimpleNamespace(agent=SimpleNamespace(tools=["video_frames"]))
                token = tools.current.set(env)
                try:
                    with patch.object(tools, "VIDEO_SOCKET", path):
                        result = await tools.video_frames("vid_1234", "00:30")
                finally:
                    tools.current.reset(token)
        self.assertEqual(result, {"ok": True, "preview": preview})
        self.assertEqual(
            [r["method"] for r in calls],
            ["initialize", "notifications/initialized", "tools/call"],
        )
        self.assertEqual(
            calls[-1]["params"]["arguments"], {"video_id": "vid_1234", "at": "00:30"}
        )

    def test_video_service_modules_parse_under_python_313(self):
        root = Path(__file__).resolve().parents[1] / "group_chat"
        pending = ["__init__.py", "video_service.py"]
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            path = root / name
            tree = ast.parse(
                path.read_text(encoding="utf-8"),
                filename=str(path),
                feature_version=(3, 13),
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                    pending.append(node.module.replace(".", "/") + ".py")
        self.assertIn("bilibili.py", seen)
