import asyncio
import base64
import contextlib
import json
import logging
import os
import sys
from pathlib import Path

from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox, TextInput
from openai_codex.generated.v2_all import ReasoningEffort, ThreadInjectItemsResponse

from ..mcp import ToolBridge, definitions
from ..tools import current
from ..transcript import active, image_info, recording
from .auth_client import TokenClient

LOG = logging.getLogger(__name__)


def visible_item(item):
    """Select visible Codex items. Never dump arbitrary notification payloads."""
    if item.type == "agentMessage":
        kind = (
            "commentary"
            if item.phase and item.phase.value == "commentary"
            else "assistant"
        )
        return {"kind": kind, "value": item.text}
    if item.type == "imageGeneration":
        value = {"status": item.status, "image": image_info(None, item.result)}
    elif item.type in {
        "userMessage",
        "commandExecution",
        "mcpToolCall",
        "dynamicToolCall",
        "webSearch",
        "contextCompaction",
        "fileChange",
        "imageView",
        "plan",
    }:
        value = item.model_dump(mode="json", exclude_none=True, by_alias=True)
    else:
        return None
    return {"kind": item.type, "value": value}


async def capture_history(trace, thread):
    try:
        async with asyncio.timeout(5):
            response = await thread.read(include_turns=True)
        if any(
            getattr(t.items_view, "value", t.items_view) != "full"
            for t in response.thread.turns
        ):
            trace.data["notes"].append("Codex 仅提供了部分历史轮次的摘要。")
        for turn in response.thread.turns:
            trace.history.append({"kind": "turn", "value": turn.id})
            for item in turn.items:
                if event := visible_item(item.root):
                    trace.history.append(event)
    except Exception as err:  # noqa: BLE001 - keep the actual model request usable
        trace.data["notes"].append(f"Codex 历史读取不完整（{type(err).__name__}）。")


def capture_event(trace, event, partial):
    p = event.payload
    if event.method == "thread/tokenUsage/updated":
        trace.event("usage", p.token_usage.model_dump(mode="json"))
    elif event.method == "item/agentMessage/delta":
        partial.setdefault(p.item_id, []).append(p.delta)
    elif event.method == "item/completed":
        item = p.item.root
        partial.pop(item.id, None)
        if item.type == "mcpToolCall" and item.server == "group_tools":
            tool = trace.tool(item.tool, item.arguments, call_id=item.id)
            if not tool["bridge"]:
                tool["status"] = item.status.value
                if item.result:
                    tool["result"] = item.result.content
                if item.error:
                    tool["error"] = item.error.message
        elif item.type != "userMessage" and (entry := visible_item(item)):
            trace.events.append(entry)
    elif event.method == "turn/completed":
        trace.event("stop", p.turn.status.value)
        if p.turn.error:
            trace.event("error", p.turn.error.message)


class Backend:
    def __init__(self, app):
        self.app = app
        self.thread = None
        self.bridge = ToolBridge(app.state.root, set(app.agent.tools) - {"terminal"})
        self.compacting = None
        opts = (
            'forced_login_method="chatgpt"',
            'cli_auth_credentials_store="ephemeral"',
            'approval_policy="never"',
            'sandbox_mode="workspace-write"',
            "features.shell_tool="
            + ("true" if "terminal" in app.agent.tools else "false"),
            f"model_auto_compact_token_limit={app.agent.compact_tokens}",
            'model_auto_compact_token_limit_scope="total"',
            f'projects.{json.dumps(str(app.work))}.trust_level="trusted"',
            "project_root_markers=[]",
            f"mcp_servers.group_tools.command={json.dumps(sys.executable)}",
            f"mcp_servers.group_tools.args={json.dumps(self.bridge.args)}",
            'mcp_servers.group_tools.default_tools_approval_mode="approve"',
            "mcp_servers.group_tools.tool_timeout_sec=640",
        )
        self.codex = AsyncCodex(
            config=CodexConfig(
                cwd=str(app.work),
                config_overrides=opts,
                env={"CODEX_HOME": str(app.state.root / "codex")},
            )
        )

    async def start(self):
        root = self.app.state.root
        (root / "codex").mkdir(exist_ok=True)
        await self.bridge.start()
        tokens = TokenClient(
            Path(os.environ.get("CODEX_AUTH_SOCKET", "/run/codex-auth/auth.sock"))
        )
        self.codex._client._sync._approval_handler = tokens.handle
        await self.codex.__aenter__()
        await self.codex._client.account_login_start(
            {"type": "chatgptAuthTokens", **await asyncio.to_thread(tokens.fetch)}
        )
        router = self.codex._client._sync._router
        original = router.route_notification
        loop = asyncio.get_running_loop()

        def observe(event):
            original(event)
            loop.call_soon_threadsafe(self.observe, event)

        router.route_notification = observe

    def observe(self, event):
        p = event.payload
        if not self.thread or getattr(p, "thread_id", None) != self.thread.id:
            return
        if event.method == "thread/tokenUsage/updated":
            self.app.state.put("tokens", p.token_usage.last.total_tokens)
        if (
            event.method == "item/completed"
            and getattr(p.item.root, "type", None) == "contextCompaction"
        ):
            self.app.state.invalidate()
        if (
            event.method == "turn/completed"
            and self.compacting
            and not self.compacting.done()
        ):
            self.compacting.set_result(p.turn.status.value == "completed")

    async def close(self):
        await self.bridge.close()
        await self.codex.__aexit__(None, None, None)

    async def get_thread(self):
        s = self.app.state
        if self.thread and self.thread.id == s.get("session"):
            return self.thread
        opts = dict(
            cwd=str(self.app.work),
            approval_mode=ApprovalMode.deny_all,
            sandbox=Sandbox.workspace_write,
            model=s.get("model", self.app.agent.model),
        )
        if s.get("session"):
            self.thread = await self.codex.thread_resume(s.get("session"), **opts)
        else:
            self.thread = await self.codex.thread_start(
                base_instructions=self.app.system, **opts
            )
            s.put("session", self.thread.id)
        return self.thread

    async def ask(self, text, images=(), *, maintenance=False):
        from openai_codex import ImageInput

        thread = await self.get_thread()
        trace = None if maintenance else active()
        if trace and not trace.session:
            await capture_history(trace, thread)
            with recording():
                trace.data["tools"] = definitions(self.bridge.names)
                if "terminal" in self.app.agent.tools:
                    trace.data["tools"].append(
                        {"name": "terminal", "provider": "Codex"}
                    )
        self.bridge.env = None if maintenance else current.get()
        inputs = [TextInput(text)] + [
            ImageInput("data:" + i["mimeType"] + ";base64," + i["data"]) for i in images
        ]
        turn = None
        out = ""
        partial = {}
        try:
            if trace:
                trace.session = thread.id
            turn = await thread.turn(
                inputs,
                model=self.app.state.get("model", self.app.agent.model),
                effort=ReasoningEffort(self.app.agent.effort),
                approval_mode=ApprovalMode.deny_all,
            )
            completed = False
            if trace:
                trace.event("turn", turn.id)
            async for event in turn.stream():
                p = event.payload
                if trace:
                    with recording():
                        capture_event(trace, event, partial)
                if event.method == "item/completed":
                    item = p.item.root
                    if item.type == "agentMessage":
                        if (
                            not maintenance
                            and item.phase
                            and item.phase.value == "commentary"
                        ):
                            await self.app.intermediate(item.text)
                        else:
                            out = item.text
                    elif (
                        item.type == "imageGeneration"
                        and item.status == "completed"
                        and self.bridge.env
                    ):
                        from image_assets import save_image

                        path = save_image(self.app.work, base64.b64decode(item.result))
                        with self.app.state.db:
                            self.app.state.db.execute(
                                "INSERT INTO images(path) VALUES(?)", (path,)
                            )
                elif event.method == "turn/completed":
                    completed = p.turn.status.value == "completed" and not p.turn.error
            if not completed:
                raise RuntimeError("Codex turn did not complete")
            return out
        except asyncio.CancelledError:
            if turn:
                with contextlib.suppress(Exception):
                    await turn.interrupt()
            raise
        finally:
            if trace:
                for fragments in partial.values():
                    trace.event("partial", "".join(fragments))
            await self.bridge.revoke()

    async def snapshot(self, text):
        thread = await self.get_thread()
        await self.codex._client.request(
            "thread/inject_items",
            {
                "threadId": thread.id,
                "items": [
                    {
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                    }
                ],
            },
            response_model=ThreadInjectItemsResponse,
        )

    async def models(self):
        res = await self.codex.models()
        return [
            m.model
            for m in res.data
            if not m.hidden
            and any(
                e.reasoning_effort.value == "medium"
                for e in m.supported_reasoning_efforts
            )
        ]

    async def compact(self):
        thread = await self.get_thread()
        self.compacting = asyncio.get_running_loop().create_future()
        try:
            await thread.compact()
            return await asyncio.wait_for(self.compacting, 900)
        finally:
            self.compacting = None
