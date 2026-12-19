"""Private, best-effort diagnostics for one group-chat turn."""

import contextlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .backends import GenerationFailed
from .tools import current

LOG = logging.getLogger(__name__)
FILENAME = "latest-transcript.json"
DATA_URL = re.compile(
    r"data:(image/[\w.+-]+);base64,([a-zA-Z0-9+/=_-]+)", re.IGNORECASE
)
SECRET = re.compile(
    r"(?i)(\bbearer\s+|\b(?:api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|"
    r"password|authorization|cookie)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)([^\s\"'&,;]+)"
)
PRIVATE_KEYS = {
    "authorization",
    "cookie",
    "setcookie",
    "password",
    "apikey",
    "token",
    "accesstoken",
    "refreshtoken",
    "signature",
    "encryptedcontent",
    "reasoningcontent",
}


def image_info(mime, data):
    size = len(data) if isinstance(data, bytes) else len(data.rstrip("=")) * 3 // 4
    return {"type": "image", "mimeType": mime, "bytes": size}


def clean(value):
    """Keep media positions, never serialize provider objects or transport metadata."""
    if isinstance(value, dict):
        if isinstance(value.get("data"), (str, bytes)) and (
            value.get("type") == "image" or "mimeType" in value
        ):
            return image_info(value.get("mimeType"), value["data"])
        return {
            k: clean(v)
            for k, v in value.items()
            if k != "_meta"
            and k.lower().replace("_", "").replace("-", "") not in PRIVATE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, str):
        value = DATA_URL.sub(
            lambda m: f"[{m[1]} {len(m[2].rstrip('=')) * 3 // 4} bytes]", value
        )
        return SECRET.sub(r"\1[redacted]", value)
    if isinstance(value, bytes):
        return {"bytes": len(value)}
    return value


@contextlib.contextmanager
def recording():
    # Never turn a diagnostics error into a failed send, retry or tool call.
    try:
        yield
    except Exception as err:  # noqa: BLE001 - diagnostics must not fail a turn
        LOG.warning("transcript capture failed error=%s", type(err).__name__)


def active():
    env = current.get()
    return env.transcript if env else None


class Transcript:
    def __init__(self, worker, batch, snapshot, injection):
        self.path = worker.state.root / FILENAME
        self.started = time.monotonic()
        self.session = None
        self.history = []
        self.events = []
        self.data = {
            "version": 1,
            "agent": worker.agent.code,
            "backend": worker.agent.backend,
            "model": worker.state.get("model", worker.agent.model),
            "effort": worker.agent.effort,
            "batch": batch["id"],
            "started": datetime.now(UTC).isoformat(),
            "system": worker.system,
            "snapshot": json.loads(snapshot),
            "injection": injection,
            "tools": [],
            "history": self.history,
            "events": self.events,
            "notes": [],
        }

    def event(self, kind, value):
        self.events.append({"kind": kind, "value": value})

    def prompt(self, text, images, ids):
        with recording():
            attachments = [
                {"media": mid, **image_info(img["mimeType"], img["data"])}
                for mid, img in zip(ids, images)
            ]
            self.event("input", {"text": text, "images": attachments})

    def reply(self, raw):
        # Preserve distinct raw provider text (e.g. ACP Markdown fences).
        for i in range(len(self.events) - 1, -1, -1):
            event = self.events[i]
            if event["kind"] == "input":
                break
            if event["kind"] == "assistant":
                if event["value"] == raw:
                    self.events.pop(i)
                break
        self.event("reply", raw)

    def error(self, err):
        detail = {"type": type(err).__name__}
        for key in ("code", "status_code", "status"):
            value = getattr(err, key, None)
            if isinstance(value, int):
                detail[key] = value
        if isinstance(err, GenerationFailed):
            detail["message"] = str(err)
        self.event("error", detail)

    def resume_gemini(self, session, db):
        """ACP resume does not replay history. Carry forward only this session's events."""
        if self.path.exists():
            with recording():
                prev = json.loads(self.path.read_text())
                if (
                    prev["version"] == 1
                    and prev["agent"] == self.data["agent"]
                    and prev["backend"] == "gemini"
                    and prev["session"] == session
                ):
                    self.history.extend(prev["history"])
                    self.history.extend(prev["events"])
                    self.data["notes"].extend(prev["notes"])
                    return
        for messages, reply in db.execute(
            "SELECT messages,reply FROM gemini_history WHERE sid=? ORDER BY rowid",
            (session,),
        ):
            self.history.extend(
                [
                    {"kind": "messages", "value": json.loads(messages)},
                    {"kind": "assistant", "value": reply},
                ]
            )
        if self.history:
            self.data["notes"].append(
                "旧版 Gemini 历史仅包含已完成的可见群消息和回复。"
            )

    def tool(self, name, args, *, bridge=False, call_id=None):
        # The MCP bridge has no provider call ID. Match each execution once, in order.
        for event in reversed(self.events):
            if event["kind"] == "input":
                break
            if event["kind"] != "tool":
                continue
            tool = event["value"]
            if call_id and tool.get("id") == call_id:
                return tool
            if tool["name"] != name or tool.get("arguments") != args:
                continue
            if bridge and not tool.get("bridge"):
                tool["bridge"] = True
                return tool
            if not bridge and not tool.get("id") and tool.get("bridge"):
                tool["id"] = call_id
                return tool
        tool = {"name": name, "arguments": args, "id": call_id, "bridge": bridge}
        self.event("tool", tool)
        return tool

    def save(self, status):
        if not self.session:
            return
        with recording():
            self.data.update(
                session=self.session,
                status=status,
                duration_ms=round((time.monotonic() - self.started) * 1000),
            )
            contents = json.dumps(
                clean(self.data), ensure_ascii=False, separators=(",", ":")
            )
            # mkstemp uses 0600 even if a caller didn't set the worker umask.
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".transcript-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(contents + "\n")
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
