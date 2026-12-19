"""Serve the group-facing subset of Video2Agent MCP on a local Unix socket."""

import asyncio
import json
import logging
import os
import re
from pathlib import Path

from .bilibili import video_url
from .video_sheets import video_sheets

LOG = logging.getLogger(__name__)
SOCKET = "/run/group-chat-video/mcp.sock"
FIELDS = {
    "video_ingest": {"source", "job_id"},
    "video_read": {"video_id", "start"},
    "video_digest": {"video_id"},
    "video_frames": {"video_id", "at", "start", "end", "fps"},
}


def arguments(name, supplied):
    if (
        name not in FIELDS
        or not isinstance(supplied, dict)
        or supplied.keys() - FIELDS[name]
    ):
        raise ValueError("Unknown video tool or argument")
    if any(
        not isinstance(v, str) or len(v) > 4096
        for k, v in supplied.items()
        if k != "fps"
    ):
        raise ValueError("Expected text arguments")
    args = dict(supplied)
    if name == "video_ingest":
        if bool(args.get("source")) == bool(args.get("job_id")):
            raise ValueError("Provide either source or job_id")
        if args.get("source"):
            args["source"] = video_url(args["source"])
            args["media"] = "full"
        elif not re.fullmatch(r"job_[0-9a-f]{12}", args["job_id"]):
            raise ValueError("Invalid job_id")
        args["wait_seconds"] = 15
    elif not re.fullmatch(r"vid_[0-9a-f]+", args.get("video_id", "")):
        raise ValueError("Use the video_id returned by video_ingest")
    if name == "video_frames":
        if args.get("at"):
            if {"start", "end", "fps"} & args.keys():
                raise ValueError("Use either at or a start/end interval.")
        else:
            for key in ("start", "end"):
                if not re.fullmatch(
                    r"(?:\d{1,5}:){0,2}\d{1,7}(?:\.\d{1,3})?", args.get(key, "")
                ):
                    raise ValueError(
                        "Provide at, or both start and end in seconds or HH:MM:SS."
                    )
            fps = args.setdefault("fps", 3)
            if type(fps) is not int or not 1 <= fps <= 8:
                raise ValueError("fps must be an integer from 1 to 8.")
    return args


def frame_response(server, request, args):
    video_id = args["video_id"]
    info, images = video_sheets(server._load_cfg(), video_id, args)
    payload = {"ok": True, "video_id": video_id, "sheets": info}
    content = [{"type": "text", "text": json.dumps(payload)}, *images]
    return {"jsonrpc": "2.0", "id": request["id"], "result": {"content": content}}


def attach_overview(server, result):
    if result.get("isError"):
        return
    content = result["content"]
    part = next(p for p in content if p["type"] == "text")
    data = json.loads(part["text"])
    if data.get("state") != "ready" or not data.get("video_id"):
        return
    try:
        info, images = video_sheets(server._load_cfg(), data["video_id"])
    except Exception:
        LOG.exception("Failed to build video overview sheets")
        data["next_step"] = (
            "Frame sheets unavailable. Use video_frames to inspect the video."
        )
    else:
        data["sheets"] = info
        data["next_step"] = (
            "Read the attached sheets in order, left to right and top to bottom. "
            "Match the timestamps to overview.transcript_preview. Check visible text "
            "against possible transcription errors. Use video_frames for details "
            "or video_read if the transcript is truncated."
        )
        content.extend(images)
    part["text"] = json.dumps(data, ensure_ascii=False)


def dispatch(server, request):
    method = request.get("method")
    if "id" not in request:
        return None
    if method == "tools/call":
        params = request.get("params", {})
        name = params.get("name")
        try:
            args = arguments(name, params.get("arguments", {}))
            if name == "video_frames" and "start" in args:
                return frame_response(server, request, args)
        except ValueError as exc:
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32602, "message": str(exc)},
            }
        except Exception:
            LOG.exception("Failed to extract a video window")
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {
                    "code": -32603,
                    "message": "Could not extract this video interval.",
                },
            }
        request = {**request, "params": {"name": name, "arguments": args}}
    elif method not in {"initialize", "tools/list", "ping"}:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": "Unknown method"},
        }
    response = server.handle_message(request)
    if method == "tools/call" and name == "video_ingest" and "result" in response:
        attach_overview(server, response["result"])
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
                    schema["required"] = ["video_id"]
                    schema["oneOf"] = [
                        {"required": ["at"]},
                        {"required": ["start", "end"]},
                    ]
                    schema["properties"]["fps"]["default"] = 3
                    tool["description"] = (
                        "Inspect a frame at 'at', or request chronological sheets for start to end (exclusive), up to 120 frames."
                    )
                if name == "video_ingest":
                    tool["description"] = (
                        "Index a Bilibili video. Poll with job_id until ready for chronological frame sheets and timestamped transcript."
                    )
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
