"""Single-flight ACP v1 stdio client for a worker's serialized job queue."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys

from ..config import state_dir
from . import GenerationFailed

LOG = logging.getLogger(__name__)


def generation_failed(message):
    # agy 1.5.21 can present a terminal executor error as assistant text.
    text = message.casefold()
    return any(
        marker in text
        for marker in (
            "agent execution terminated due to error",
            "unspecified provider stop reason",
            "response stopped due to an unspecified provider reason",
            "output retries exhausted",
        )
    )


class ACPError(Exception):
    def __init__(self, method, code):
        self.code = code
        super().__init__(f"ACP {method} failed ({code})")


class ACP:
    def __init__(self, root, *, bridge=None):
        self.root = root
        self.bridge = bridge
        # Never discover project settings or hooks in the model-writable workspace.
        self.cwd = root / "acp-workspace"
        self.process = None
        self.seq = 0

    async def start(self):
        self.cwd.mkdir(exist_ok=True, mode=0o700)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.lower()
            in {
                "path",
                "lang",
                "tz",
                "ssl_cert_file",
                "http_proxy",
                "https_proxy",
                "no_proxy",
            }
        }
        self.process = await asyncio.create_subprocess_exec(
            os.environ.get("GROUP_CHAT_AGY", "agy"),
            "acp",
            "--stdio",
            "--disable-telemetry",
            "--sandbox",
            "--include-default-customizations=false",
            cwd=self.cwd,
            env={**env, "HOME": str(self.root)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=48 * 1024**2,
        )
        try:
            hello = await self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "group-chat-agent", "version": "1"},
                },
            )
            caps = hello["agentCapabilities"]
            if hello["protocolVersion"] != 1 or not (
                caps.get("promptCapabilities", {}).get("image")
                and caps.get("loadSession")
                and caps.get("_meta", {})
                .get("antigravity", {})
                .get("systemPrompt", {})
                .get("append")
            ):
                raise RuntimeError("Unsupported agy ACP capabilities")
        except BaseException:
            await self.close()
            raise

    async def close(self):
        p, self.process = self.process, None
        if not p:
            return
        p.stdin.close()
        try:
            await asyncio.wait_for(p.wait(), 2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            await p.wait()

    async def send(self, **fields):
        stream = self.process.stdin
        stream.write(
            json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False).encode()
            + b"\n"
        )
        await stream.drain()

    def permission(self, session_id, request):
        # agy names stdio MCP calls mcp_<server>_<tool>. Its human-readable
        # title and arguments are not authorization data.
        name = request.get("toolCall", {}).get("name")
        if (
            session_id
            and request.get("sessionId") == session_id
            and self.bridge is not None
            and self.bridge.env is not None
            and any(name == f"mcp_group_tools_{tool}" for tool in self.bridge.names)
        ):
            for option in request.get("options", []):
                if option.get("kind") == "allow_once" and option.get("optionId"):
                    return {"outcome": "selected", "optionId": option["optionId"]}
        return {"outcome": "cancelled"}

    async def request(self, method, params, update=None):
        self.seq += 1
        active = params.get("sessionId") if method == "session/prompt" else None
        try:
            async with asyncio.timeout(None if method == "session/prompt" else 60):
                await self.send(id=self.seq, method=method, params=params)
                while True:
                    line = await self.process.stdout.readline()
                    if not line:
                        raise ConnectionError("agy exited")
                    msg = json.loads(line)
                    if "method" in msg:
                        if "id" in msg:
                            if msg["method"] == "session/request_permission":
                                outcome = self.permission(active, msg.get("params", {}))
                                await self.send(
                                    id=msg["id"],
                                    result={"outcome": outcome},
                                )
                            else:
                                await self.send(
                                    id=msg["id"],
                                    error={
                                        "code": -32601,
                                        "message": "Unsupported request",
                                    },
                                )
                        elif msg["method"] == "session/update" and update:
                            event = msg["params"]
                            if event["sessionId"] == params.get("sessionId"):
                                update(event["update"])
                        continue
                    if msg.get("id") != self.seq:
                        raise ConnectionError("Unexpected ACP response")
                    if "error" in msg:
                        error = msg["error"]
                        if (
                            method == "session/prompt"
                            and error["code"] not in (-32000, -32002)
                            and generation_failed(error.get("message", ""))
                        ):
                            raise GenerationFailed(
                                f"agy generation failed (ACP {error['code']}, provider retries exhausted or stopped)"
                            )
                        raise ACPError(method, error["code"])
                    return msg["result"]
        except GenerationFailed:
            # The request already finished. Keep ACP available for the handoff.
            raise
        except ACPError as err:
            LOG.warning("%s", err)
            raise
        except BaseException:
            if method == "session/prompt":
                if self.bridge:
                    await self.bridge.revoke()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self.send(
                            method="session/cancel",
                            params={"sessionId": params["sessionId"]},
                        ),
                        1,
                    )
            # Never replay a submitted turn. A new process can resume on the next job.
            await self.close()
            raise


async def check_login():
    client = ACP(state_dir())
    try:
        await client.start()
        await client.request("session/list", {})
        return 0
    except ACPError as err:
        if err.code != -32000:
            raise
        LOG.warning("Gemini needs login. Run sudo group-chat-gemini-login")
        return 1
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(check_login()))
    except Exception as err:
        LOG.error("agy preflight failed (%s)", type(err).__name__)
        sys.exit(255)
