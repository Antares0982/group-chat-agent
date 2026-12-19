"""MCP stdio adapter for tools registered in the worker process."""

import asyncio
import contextlib
import inspect
import json
import secrets
import sys
from functools import cache
from pathlib import Path

from pydantic import create_model

from .tools import REGISTRY, current, tool_failure
from .transcript import recording


class ToolBridge:
    """Serve whitelisted MCP calls only while the owning turn is live."""

    def __init__(self, root, names):
        self.root = root
        self.names = sorted(set(names).intersection(REGISTRY))
        self.args = ["-I", "-m", "group_chat.mcp", str(root), *self.names]
        self.env = None
        self.server = None
        self.running = set()

    async def start(self):
        self.token = secrets.token_hex(32)
        (self.root / "tools.token").write_text(self.token)
        sock = self.root / "tools.sock"
        sock.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(
            self.handle, sock, limit=40 * 1024**2
        )

    async def revoke(self):
        self.env = None
        tasks = list(self.running)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        if self.server:
            self.server.close()
            await self.revoke()
            await self.server.wait_closed()

    async def dispatch(self, reader):
        env = self.env
        token, name, args = json.loads(await reader.readline())
        if (
            env is None
            or self.env is not env
            or not secrets.compare_digest(token, self.token)
            or name not in self.names
        ):
            raise ValueError("工具当前不可用")
        lease = current.set(env)
        tool = None
        if env.transcript:
            with recording():
                tool = env.transcript.tool(name, args, bridge=True)
        try:
            result = await REGISTRY[name](**args)
            if tool:
                tool.update(status="completed", result=dict(result))
        except asyncio.CancelledError:
            if tool:
                tool["status"] = "canceled"
            raise
        except Exception as err:
            message = (
                str(err) if isinstance(err, ValueError) else tool_failure(name, err)
            )
            if tool:
                tool.update(status="failed", error=message)
            if isinstance(err, ValueError):
                raise
            raise ValueError(message) from err
        finally:
            current.reset(lease)
        extra = result.pop("preview", None)
        content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
        if extra:
            content.append(extra)
        return {"content": content}

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.running.add(task)
        try:
            try:
                response = await self.dispatch(reader)
            except Exception as err:
                message = (
                    str(err) if isinstance(err, ValueError) else type(err).__name__
                )
                response = {
                    "isError": True,
                    "content": [{"type": "text", "text": message}],
                }
            writer.write((json.dumps(response) + "\n").encode())
            await writer.drain()
        finally:
            self.running.discard(task)
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()


@cache
def schema(f):
    fields = {
        n: (p.annotation, ... if p.default is inspect.Parameter.empty else p.default)
        for n, p in inspect.signature(f).parameters.items()
    }
    return create_model(f.__name__ + "Args", **fields).model_json_schema()


def definitions(names):
    return [
        {
            "name": n,
            "description": REGISTRY[n].__doc__,
            "inputSchema": schema(REGISTRY[n]),
        }
        for n in names
    ]


async def call(path, name, args):
    reader, writer = await asyncio.open_unix_connection(
        str(path / "tools.sock"), limit=40 * 1024**2
    )
    try:
        writer.write(
            (
                json.dumps([(path / "tools.token").read_text(), name, args]) + "\n"
            ).encode()
        )
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


def main():
    path = Path(sys.argv[1])
    names = sys.argv[2:]
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        method = req["method"]
        params = req.get("params", {})
        response = {"jsonrpc": "2.0", "id": req["id"]}
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "group-tools", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": definitions(names)}
            elif method == "tools/call" and params["name"] in names:
                result = asyncio.run(
                    call(path, params["name"], params.get("arguments", {}))
                )
            elif method == "ping":
                result = {}
            else:
                raise ValueError("Unknown method")
            response["result"] = result
        except Exception as e:
            response["error"] = {"code": -32602, "message": type(e).__name__}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
