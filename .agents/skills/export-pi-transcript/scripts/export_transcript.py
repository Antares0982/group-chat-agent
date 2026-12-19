"""Copy the latest visible LLM turn of each group-chat worker from Pi."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

AGENTS = ("gpt", "gemini", "deepseek")
LABELS = {
    "input": "模型输入",
    "messages": "群消息",
    "userMessage": "用户消息",
    "user-prompt": "用户消息",
    "system-prompt": "系统指令",
    "assistant": "模型输出",
    "commentary": "中间回复",
    "partial": "未完成的输出",
    "tool": "工具调用",
    "tool-call": "工具请求",
    "tool-return": "工具结果",
    "mcpToolCall": "MCP 工具",
    "commandExecution": "终端命令",
    "contextCompaction": "上下文压缩",
    "imageGeneration": "图片生成",
    "usage": "Token 用量",
    "reply": "返回给 worker 的回复",
    "invalid": "回复校验失败",
    "stop": "停止原因",
    "error": "错误",
    "turn": "Codex 轮次",
    "request": "模型请求序号",
}


def parse(text, agent):
    try:
        data = json.loads(text)
        if (
            data["version"] != 1
            or data["agent"] != agent
            or data["status"] not in ("completed", "failed", "canceled", "timeout")
            or not isinstance(data["duration_ms"], int)
            or not isinstance(data["snapshot"], dict)
            or not all(
                isinstance(data[k], str)
                for k in (
                    "started",
                    "backend",
                    "session",
                    "model",
                    "effort",
                    "batch",
                    "system",
                    "injection",
                )
            )
            or not all(
                isinstance(data[k], list)
                for k in ("notes", "tools", "history", "events")
            )
            or not data["events"]
            or data["events"][0]["kind"] != "input"
        ):
            raise ValueError
        if datetime.fromisoformat(data["started"]).isoformat() != data["started"]:
            raise ValueError
        for event in data["history"] + data["events"]:
            if not isinstance(event["kind"], str) or "value" not in event:
                raise ValueError
            if event["kind"] == "input" and not isinstance(event["value"]["text"], str):
                raise ValueError
        if data["status"] == "completed" and (
            data["events"][-1]["kind"] != "reply"
            or not isinstance(data["events"][-1]["value"], str)
        ):
            raise ValueError
    except (TypeError, KeyError, ValueError, RecursionError):
        raise ValueError("记录不完整、角色不符或格式过旧，请检查 worker 版本") from None
    return data


def export(host, agent):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host):
        raise ValueError("Expected an SSH host alias")
    if agent not in AGENTS:
        raise ValueError("Unknown group-chat worker")
    user = f"group-chat-{agent}"
    result = subprocess.run(
        [
            "ssh",
            "-n",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            f"sudo -n -u {user} cat /var/lib/{user}/latest-transcript.json",
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    if result.returncode == 255:
        raise ValueError("SSH 连接失败，请检查主机别名和认证")
    if result.returncode:
        if "sudo:" in (result.stderr or ""):
            raise ValueError("sudo 读取失败，请检查非交互授权")
        raise ValueError("无法读取新记录，请确认已部署新版 worker 且至少有一轮群聊调用")
    return parse(result.stdout, agent)


def block(value):
    """Keep all private, untrusted content inside a literal Markdown block."""
    is_text = isinstance(value, str)
    text = value if is_text else json.dumps(value, indent=2, ensure_ascii=False)
    fence = "~" * max(3, max((len(m) + 1 for m in re.findall("~+", text)), default=0))
    language = "text" if is_text else "json"
    return f"{fence}{language}\n{text}\n{fence}"


def prompt_blocks(text):
    # The worker submits one JSON envelope line, optionally preceded by a
    # snapshot and followed by image labels. Expand only that envelope.
    for line in text.split("\n"):
        if line.startswith('{"messages":'):
            try:
                yield block(json.loads(line))
                continue
            except (ValueError, RecursionError):
                pass
        yield block(line)


def timeline(events):
    output = []
    for event in events:
        kind, value = event["kind"], event["value"]
        output.append("### " + LABELS.get(kind, "后端事件"))
        if kind == "input":
            output.extend(prompt_blocks(value["text"]))
            if value.get("images"):
                output.append(block(value["images"]))
        elif kind in ("userMessage", "user-prompt"):
            content = value.get("content", []) if isinstance(value, dict) else value
            for part in content if isinstance(content, list) else [content]:
                if isinstance(part, dict) and part.get("type") == "text":
                    part = part.get("text")
                if isinstance(part, str):
                    output.extend(prompt_blocks(part))
                else:
                    output.append(block(part))
        elif kind in ("tool", "tool-return", "commandExecution") and isinstance(
            value, dict
        ):
            fields = dict(value)
            fields.pop("bridge", None)
            result = fields.pop("result", fields.pop("aggregatedOutput", None))
            output.append(block(fields))
            if result is not None:
                output.append(block(result))
        elif kind not in LABELS:
            output.append(block(event))
        else:
            output.append(block(value))
    return output


def render(data):
    info = {
        k: data[k]
        for k in (
            "agent",
            "backend",
            "model",
            "effort",
            "started",
            "duration_ms",
            "session",
            "batch",
            "status",
            "delivery",
        )
        if k in data
    }
    parts = [
        f"# {data['agent']} · 最近一轮群聊",
        block(info),
        "仅含应用可见的上下文。SDK 内部提示、隐藏推理和图片原文不在记录中。",
        *(block(note) for note in data["notes"]),
        "## 系统指令",
        block(data["system"]),
        "## 应用快照",
        block({"injection": data["injection"], **data["snapshot"]}),
        "## 工具定义",
        block(data["tools"]),
        "## 会话历史",
        *(timeline(data["history"]) or ["没有可用的历史记录。"]),
        "## 本轮交互",
        *timeline(data["events"]),
    ]
    if not any(e["kind"] == "usage" for e in data["events"]):
        parts.append("本轮没有可用的 token 统计。")
    return "\n\n".join(parts) + "\n"


def outside_git(path):
    path = path.expanduser().absolute()
    if any(
        (parent / ".git").is_file() or (parent / ".git/HEAD").is_file()
        for parent in path.resolve().parents
    ):
        raise ValueError("Choose an output path outside Git repositories")
    return path


def save_output(text, path, agent="gpt"):
    if path is None:
        descriptor, name = tempfile.mkstemp(
            prefix=f"group-chat-{agent}-transcript-", suffix=".md", dir="/tmp"
        )
        path = Path(name)
    else:
        path = outside_git(path)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agent", choices=AGENTS, help="only export this worker (default: all)"
    )
    parser.add_argument("--host", default="pi")
    parser.add_argument(
        "--output", type=Path, help="new directory, or a new file with --agent"
    )
    args = parser.parse_args()
    directory = None
    failed = False
    for agent in (args.agent,) if args.agent else AGENTS:
        try:
            data = export(args.host, agent)
            path = args.output
            if not args.agent:
                if directory is None:
                    if args.output:
                        folder = outside_git(args.output)
                        folder.mkdir(mode=0o700)
                        directory = folder
                    else:
                        directory = Path(
                            tempfile.mkdtemp(
                                prefix="group-chat-transcripts-", dir="/tmp"
                            )
                        )
                path = directory / f"{agent}.md"
            saved = save_output(render(data), path, agent)
            print(agent, data["started"], data["status"], saved, sep="\t")
        except (
            OSError,
            ValueError,
            subprocess.SubprocessError,
            RecursionError,
        ) as error:
            print(f"{agent}: {error}", file=sys.stderr)
            failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
