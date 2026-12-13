import ast
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from group_chat import tools
from group_chat.bilibili import card_text, video_url
from group_chat.router import has_chat_content
from group_chat.video_service import arguments


class VideoTests(unittest.IsolatedAsyncioTestCase):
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
