import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import os
import signal
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from image_assets import read_image, save_image

from .config import credential
from .image_api import image_request, request_image
from .media import image_preview
from .video_service import SOCKET as VIDEO_SOCKET

current = contextvars.ContextVar("group_chat_turn", default=None)
LOG = logging.getLogger(__name__)


def tool_failure(name, error):
    turn = current.get()
    status = error.status if isinstance(error, aiohttp.ClientResponseError) else None
    LOG.warning(
        "tool failed agent=%s batch=%s tool=%s error=%s http_status=%s",
        turn.agent.code if turn else None,
        turn.batch if turn else None,
        name,
        type(error).__name__,
        status,
    )
    if status:
        reason = f"工具服务返回 HTTP {status}"
    elif isinstance(error, TimeoutError):
        reason = "工具调用超时"
    else:
        reason = f"工具调用失败（{type(error).__name__}）"
    if name in {"send_image", "generate_image"}:
        reason += "。请勿自动重复提交，本次操作结果可能未知"
    return reason


class Tools:
    def __init__(self, agent, work, state, client, batch):
        self.agent, self.work, self.state, self.client, self.batch = (
            agent,
            work,
            state,
            client,
            batch,
        )
        self.generations = set()
        self.deliveries = set()
        self.shown_videos = set()
        self.transcript = None

    async def media(self, mid):
        raw = await self.client.call("media", batch=self.batch, id=mid)
        return base64.b64decode(raw, validate=True)


def ctx(name):
    env = current.get()
    if env is None or name not in env.agent.tools:
        raise ValueError("当前任务未启用此工具")
    return env


async def web_request(name, endpoint, payload):
    ctx(name)
    headers = {"Authorization": "Bearer " + credential("search").read_text().strip()}
    async with aiohttp.ClientSession(
        trust_env=True, timeout=aiohttp.ClientTimeout(total=45)
    ) as client:
        async with client.post(
            "https://api.deepseek.com/v1/tools/" + endpoint,
            json=payload,
            headers=headers,
            allow_redirects=False,
        ) as resp:
            resp.raise_for_status()
            body = await resp.json()
            return body.get("data", body)


async def search_web(query: str) -> dict:
    """Search the public web. Returns source titles, URLs and excerpts."""
    data = await web_request("search_web", "search", {"query": query[:128], "count": 5})
    return {
        "results": [
            {k: r[k] for k in ("title", "url", "snippet", "summary", "date") if k in r}
            for r in data.get("results", [])
        ]
    }


async def fetch_url(url: str) -> dict:
    """Read a public web page."""
    if urlsplit(url).scheme not in ("https", "http"):
        raise ValueError("Expected a web URL")
    data = await web_request("fetch_url", "fetch", {"url": url})
    return {
        "url": url,
        "title": data.get("title"),
        "content": data.get("content", "")[:16000],
    }


async def view_image(image_id: str) -> dict:
    """Open a visible image; returns a workspace file and a preview."""
    e = ctx("view_image")
    data = await e.media(image_id)
    path = await asyncio.to_thread(save_image, e.work, data)
    preview, _ = await asyncio.to_thread(image_preview, data)
    return {"path": path, "preview": preview}


async def view_forward(forward_id: str) -> dict:
    """Read a visible QQ forwarded message as JSON. Nested forwards are expanded automatically; open images with view_image."""
    e = ctx("view_forward")
    return await e.client.call("forward", batch=e.batch, id=forward_id)


def pop_previews(result):
    preview = result.pop("preview", None)
    return [preview] if preview else result.pop("previews", [])


async def video_call(name, **arguments):
    turn = ctx(name)
    async with asyncio.timeout(600):
        reader, writer = await asyncio.open_unix_connection(
            VIDEO_SOCKET, limit=32 * 1024**2
        )
        try:

            def send(method, params, seq=None):
                request = {"jsonrpc": "2.0", "method": method, "params": params}
                if seq is not None:
                    request["id"] = seq
                writer.write(json.dumps(request).encode() + b"\n")

            send(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "group-chat-agent", "version": "1"},
                },
                1,
            )
            await writer.drain()
            if "result" not in json.loads(await reader.readline()):
                raise ValueError("Video2Agent initialization failed")
            send("notifications/initialized", {})
            send("tools/call", {"name": name, "arguments": arguments}, 2)
            await writer.drain()
            reply = json.loads(await reader.readline())
        finally:
            writer.close()
            await writer.wait_closed()
    if "error" in reply:
        return {"error": reply["error"]["message"]}
    parts = reply["result"]["content"]
    result = json.loads(next(p["text"] for p in parts if p["type"] == "text"))
    images = [p for p in parts if p["type"] == "image"]
    if images and name == "video_ingest":
        video_id = result["video_id"]
        if video_id in turn.shown_videos:
            result["next_step"] = (
                "The sheets for this video were already shown this turn."
            )
            return result
        turn.shown_videos.add(video_id)
    if len(images) == 1:
        result["preview"] = images[0]
    elif images:
        result["previews"] = images
    return result


async def video_ingest(source: str = "", job_id: str = "") -> dict:
    """Index a Bilibili BV ID or URL (including b23.tv). Poll job_id until ready for chronological frame sheets and timestamped speech or subtitles."""
    return await video_call(
        "video_ingest",
        **{k: v for k, v in {"source": source, "job_id": job_id}.items() if v},
    )


async def video_read(video_id: str, start: str = "0") -> dict:
    """Read timestamped speech or subtitles for an indexed video. Resume with next_start_ms followed by ms."""
    return await video_call("video_read", video_id=video_id, start=start)


async def video_digest(video_id: str) -> dict:
    """Summarize indexed evidence and return a contact sheet of video frames when available."""
    return await video_call("video_digest", video_id=video_id)


async def video_frames(
    video_id: str, at: str = "", start: str = "", end: str = "", fps: int = 3
) -> dict:
    """Inspect one full frame at 'at', or get sheets from start (inclusive) to end (exclusive) at 1–8 fps, up to 120 frames. Use seconds or HH:MM:SS."""
    args = {k: v for k, v in {"at": at, "start": start, "end": end}.items() if v}
    if start or end:
        args["fps"] = fps
    return await video_call("video_frames", video_id=video_id, **args)


async def list_images() -> dict:
    """List recent generated images and their workspace paths."""
    e = ctx("list_images")
    rows = e.state.db.execute("SELECT path FROM images ORDER BY created DESC LIMIT 100")
    return {"images": [r[0] for r in rows]}


async def generate_image(
    prompt: str,
    model: str = "gpt-image-2.6-flare",
    images: list[str] | None = None,
    markup: str | None = None,
    output_format: str = "png",
    size: str = "auto",
    quality: str = "auto",
    complexity: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
) -> dict:
    """Generate or edit an image. Use send_image separately for QQ delivery."""
    args = {k: v for k, v in locals().items() if v is not None}
    e = ctx("generate_image")
    signature = json.dumps(args, sort_keys=True)
    if signature in e.generations:
        raise ValueError("本轮已提交相同请求")
    e.generations.add(signature)
    endpoint, body = await asyncio.to_thread(image_request, e.work, args)
    data = await request_image(credential("image"), endpoint, body)
    path = await asyncio.to_thread(
        save_image, e.work, data, "." + output_format.replace("jpeg", "jpg")
    )
    with e.state.db:
        e.state.db.execute("INSERT INTO images(path) VALUES(?)", (path,))
    return {"path": path}


async def send_image(path: str | None = None, resend: bool = False) -> dict:
    """Send a workspace image or the most recent generated image."""
    e = ctx("send_image")
    if path is None:
        row = e.state.db.execute(
            "SELECT path FROM images ORDER BY created DESC LIMIT 1"
        ).fetchone()
        if not row:
            raise ValueError("尚未生成图片")
        path = row[0]
    path, data = await asyncio.to_thread(read_image, e.work, path)
    digest = hashlib.sha256(data).hexdigest()
    if (
        not resend
        and e.state.db.execute(
            "SELECT 1 FROM sent WHERE digest=?", (digest,)
        ).fetchone()
    ):
        raise ValueError("该图片已交付或结果未知")
    with e.state.db:
        e.state.db.execute("INSERT OR REPLACE INTO sent VALUES(?,?)", (digest, path))
    receipts = await e.client.call(
        "send",
        batch=e.batch,
        op=uuid.uuid4().hex,
        image=base64.b64encode(data).decode(),
    )
    e.deliveries.add(digest)
    return {"sent": receipts}


async def terminal(command: str) -> dict:
    """Run a shell command in this agent's offline workspace. Returns stdout, stderr and exit code."""
    e = ctx("terminal")
    closure = Path(os.environ["GROUP_SHELL_CLOSURE"]).read_text().splitlines()
    runtime = Path(os.environ["GROUP_SHELL_RUNTIME"])
    args = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--clearenv",
        "--cap-drop",
        "ALL",
        # An empty /proc keeps the shell offline and compatible with systemd proc protections.
        "--dir",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for path in closure:
        args.extend(("--ro-bind", path, path))
    args.extend(
        (
            "--bind",
            str(e.work),
            "/work",
            "--chdir",
            "/work",
            "--setenv",
            "HOME",
            "/work",
            "--setenv",
            "PATH",
            str(runtime / "bin"),
            "--",
            str(runtime / "bin/bash"),
            "-c",
            command,
        )
    )
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    output = bytearray()
    try:
        async with asyncio.timeout(120):
            while block := await proc.stdout.read(8192):
                output.extend(block[: max(0, 32768 - len(output))])
            await proc.wait()
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    return {"exit_code": proc.returncode, "output": output.decode(errors="replace")}


REGISTRY = {
    f.__name__: f
    for f in (
        terminal,
        search_web,
        fetch_url,
        view_image,
        view_forward,
        video_ingest,
        video_read,
        video_digest,
        video_frames,
        generate_image,
        list_images,
        send_image,
    )
}
