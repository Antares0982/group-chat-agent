"""Minimal ACP peer run as a subprocess. No network or real credentials."""

import json
import os
import sys
from pathlib import Path

root = Path(os.environ["HOME"])


def send(**msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)


def update(kind, sid, **fields):
    send(
        method="session/update",
        params={"sessionId": sid, "update": {"sessionUpdate": kind, **fields}},
    )


def option(key, values):
    return {
        "id": key,
        "currentValue": values[0],
        "options": [{"value": v} for v in values],
    }


config = [
    option("mode", ["auto", "default"]),
    option("model", ["alternate", "test"]),
    option("thought_level", ["high", "low"]),
]
chat_count = 0
for line in sys.stdin:
    req = json.loads(line)
    with (root / "events").open("a") as log:
        log.write(line)
    method = req["method"]
    params = req["params"]
    sid = params.get("sessionId")
    result = {}
    if method == "initialize":
        result = {
            "protocolVersion": 1,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": True},
                "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
            },
        }
    elif method == "session/list":
        send(id=req["id"], error={"code": -32000})
        continue
    elif method in ("session/new", "session/resume", "session/load"):
        if sid == "missing":
            send(
                id=req["id"],
                error={"code": -32603 if method == "session/resume" else -32002},
            )
            continue
        if not sid and params["mcpServers"]:
            chat_count += 1
            sid = "main" if chat_count == 1 else f"main-{chat_count}"
        result = {"sessionId": sid or "maintenance", "configOptions": config}
    elif method == "session/set_config_option":
        for entry in config:
            if entry["id"] == params["configId"]:
                entry["currentValue"] = params["value"]
        result = {"configOptions": config}
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        if text == "disconnect":
            sys.exit(0)
        if text == "wait":
            continue
        send(
            method="session/request_permission",
            id=999,
            params={"sessionId": sid, "options": []},
        )
        confirm = json.loads(sys.stdin.readline())
        if confirm["result"]["outcome"]["outcome"] != "cancelled":
            raise SystemExit("Unexpected approval")
        if text == "test permissions":
            for target, name, allowed in [
                (sid, "mcp_group_tools_view_image", True),
                ("other", "mcp_group_tools_view_image", False),
                (sid, "mcp_group_tools_send_image", False),
                (sid, "mcp_other_view_image", False),
                (sid, "run_command", False),
            ]:
                send(
                    method="session/request_permission",
                    id=1000,
                    params={
                        "sessionId": target,
                        "toolCall": {
                            "name": name,
                            "title": "Run mcp_group_tools_view_image",
                        },
                        "options": [
                            {"optionId": "always", "kind": "allow_always"},
                            {"optionId": "once", "kind": "allow_once"},
                        ],
                    },
                )
                outcome = json.loads(sys.stdin.readline())["result"]["outcome"]
                expected = (
                    {"outcome": "selected", "optionId": "once"}
                    if allowed
                    else {"outcome": "cancelled"}
                )
                if outcome != expected:
                    raise SystemExit("Unexpected permission outcome")
        update("agent_message_chunk", sid, content={"type": "text", "text": "interim"})
        update("tool_call", sid, toolCallId="42")
        update("agent_thought_chunk", sid, content={"type": "text", "text": "thought"})
        update(
            "agent_message_chunk", "other", content={"type": "text", "text": "ignore"}
        )
        update("usage_update", sid, used=88)
        responses = root / "responses.json"
        if responses.exists() and (queue := json.loads(responses.read_text())):
            answer = queue.pop(0)
            responses.write_text(json.dumps(queue))
            if isinstance(answer, dict):
                send(id=req["id"], error=answer)
                continue
        elif sid == "maintenance":
            answer = (
                '{"valid":[],"new":["记忆"]}'
                if "本周期" in text
                else '{"summary":"交接"}'
            )
        else:
            answer = '{"text":"你好","sticker":"平静"}'
        for part in (answer[:4], answer[4:]):
            update("agent_message_chunk", sid, content={"type": "text", "text": part})
        result = {"stopReason": "end_turn"}
    elif method == "session/cancel":
        break
    send(id=req["id"], result=result)
