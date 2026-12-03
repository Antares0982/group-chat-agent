"""Codex stdio adapter for tools registered in the worker process."""

import asyncio
import inspect
import json
import sys
from pathlib import Path
from pydantic import create_model
from .tools import REGISTRY


def schema(f):
    fields = {
        n: (p.annotation, ... if p.default is inspect.Parameter.empty else p.default)
        for n, p in inspect.signature(f).parameters.items()
    }
    return create_model(f.__name__ + "Args", **fields).model_json_schema()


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
                result = {
                    "tools": [
                        {
                            "name": n,
                            "description": REGISTRY[n].__doc__,
                            "inputSchema": schema(REGISTRY[n]),
                        }
                        for n in names
                    ]
                }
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
