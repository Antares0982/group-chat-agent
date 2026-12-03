import asyncio
import base64
import contextlib
import json
import logging
import os
import secrets
import sys
from pathlib import Path
from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox, TextInput
from openai_codex.generated.v2_all import ReasoningEffort, ThreadInjectItemsResponse
from .auth_client import TokenClient
from ..tools import REGISTRY, current

LOG = logging.getLogger(__name__)


class Backend:
    def __init__(self, app):
        self.app = app
        self.thread = None
        self.env = None
        self.tools = [k for k in app.agent.tools if k in REGISTRY and k != "terminal"]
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
            f"mcp_servers.group_tools.args={json.dumps(['-m', 'group_chat.mcp', str(app.state.root), *self.tools])}",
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
        self.token = secrets.token_hex(32)
        (root / "tools.token").write_text(self.token)
        sock = root / "tools.sock"
        sock.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(self.tool, sock)
        tokens = TokenClient(
            Path(os.environ.get("CODEX_AUTH_SOCKET", "/run/codex-auth/auth.sock"))
        )
        self.codex._client._sync._approval_handler = tokens.handle
        await self.codex.__aenter__()
        await self.codex._client.account_login_start(
            {"type": "chatgptAuthTokens", **await asyncio.to_thread(tokens.fetch)}
        )
        from openai_codex.generated.v2_all import SkillsExtraRootsSetResponse
        from ..config import ASSETS

        await self.codex._client.request(
            "skills/extraRoots/set",
            {"extraRoots": [str(ASSETS / "skills")]},
            response_model=SkillsExtraRootsSetResponse,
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

    async def tool(self, reader, writer):
        try:
            token, name, args = json.loads(await reader.readline())
            if (
                not secrets.compare_digest(token, self.token)
                or self.env is None
                or name not in self.tools
            ):
                raise ValueError("工具当前不可用")
            lease = current.set(self.env)
            try:
                result = await REGISTRY[name](**args)
            finally:
                current.reset(lease)
            extra = result.pop("preview", None)
            content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
            if extra:
                content.append(extra)
            response = {"content": content}
        except Exception as err:
            response = {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": str(err)
                        if isinstance(err, ValueError)
                        else type(err).__name__,
                    }
                ],
            }
        try:
            writer.write((json.dumps(response) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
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
        self.env = None if maintenance else current.get()
        inputs = [TextInput(text)] + [
            ImageInput("data:" + i["mimeType"] + ";base64," + i["data"]) for i in images
        ]
        turn = None
        out = ""
        try:
            turn = await thread.turn(
                inputs,
                model=self.app.state.get("model", self.app.agent.model),
                effort=ReasoningEffort(self.app.agent.effort),
                approval_mode=ApprovalMode.deny_all,
            )
            completed = False
            async for event in turn.stream():
                p = event.payload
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
                        and self.env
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
            self.env = None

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
