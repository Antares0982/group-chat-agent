"""Serve the group-facing subset of Video2Agent MCP on a local Unix socket."""

import asyncio
import json
import os
import re
from pathlib import Path

from .bilibili import video_url

SOCKET = "/run/group-chat-video/mcp.sock"
FIELDS = {
    "video_ingest": {"source", "job_id"},
    "video_read": {"video_id", "start"},
    "video_digest": {"video_id"},
    "video_frames": {"video_id", "at"},
}


def arguments(name, supplied):
    if (
        name not in FIELDS
        or not isinstance(supplied, dict)
        or supplied.keys() - FIELDS[name]
    ):
        raise ValueError("Unknown video tool or argument")
    if any(not isinstance(v, str) or len(v) > 4096 for v in supplied.values()):
        raise ValueError("Expected text arguments")
    args = dict(supplied)
    if name == "video_ingest":
        if bool(args.get("source")) == bool(args.get("job_id")):
            raise ValueError("Provide either source or job_id")
        if args.get("source"):
            args["source"] = video_url(args["source"])
        elif not re.fullmatch(r"job_[0-9a-f]{12}", args["job_id"]):
            raise ValueError("Invalid job_id")
        args["wait_seconds"] = 15
    elif not re.fullmatch(r"vid_[0-9a-f]+", args.get("video_id", "")):
        raise ValueError("Use the video_id returned by video_ingest")
    if name == "video_frames" and not args.get("at"):
        raise ValueError("Provide a timestamp")
    return args


def dispatch(server, request):
    method = request.get("method")
    if "id" not in request:
        return None
    if method == "tools/call":
        params = request.get("params", {})
        name = params.get("name")
        try:
            args = arguments(name, params.get("arguments", {}))
        except ValueError as exc:
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32602, "message": str(exc)},
            }
        request = {**request, "params": {"name": name, "arguments": args}}
    elif method not in {"initialize", "tools/list", "ping"}:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": "Unknown method"},
        }
    response = server.handle_message(request)
    if method == "initialize" and "result" in response:
        response["result"]["capabilities"] = {"tools": {}}
    if method == "tools/list" and "result" in response:
        tools = []
        for tool in response["result"]["tools"]:
            name = tool["name"]
            if name in FIELDS:
                schema = tool["inputSchema"]
                schema["properties"] = {
                    k: v for k, v in schema["properties"].items() if k in FIELDS[name]
                }
                if name == "video_frames":
                    schema["required"] = ["video_id", "at"]
                tools.append(tool)
        response["result"]["tools"] = tools
    return response


async def serve(reader, writer):
    from video2agent.mcp_server import McpServer

    server = McpServer()
    try:
        while line := await reader.readline():
            request = json.loads(line)
            response = await asyncio.to_thread(dispatch, server, request)
            if response is not None:
                writer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
    except (ValueError, AttributeError, TypeError, ConnectionError):
        pass
    finally:
        server.close()
        writer.close()


async def run():
    Path(SOCKET).unlink(missing_ok=True)
    async with await asyncio.start_unix_server(serve, path=SOCKET) as listener:
        os.chmod(SOCKET, 0o660)
        await listener.serve_forever()


if __name__ == "__main__":
    asyncio.run(run())
