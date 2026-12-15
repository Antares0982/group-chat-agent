"""Copy one group-chat worker's latest completed turn from Pi."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

AGENTS = ("gpt", "gemini", "deepseek")


def export(host, agent="gpt"):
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
            f"sudo -n -u {user} cat /var/lib/{user}/latest-transcript.md",
        ],
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    if result.returncode:
        raise ValueError(f"No saved transcript for {agent}. Check SSH and sudo access.")
    # Worker.turn writes the message array on one line. A reply can span lines.
    try:
        header, messages, raw = result.stdout.split("\n\n", 2)
        reply = json.loads(raw)
        if (
            header != "# 最近群聊轮次"
            or not result.stdout.endswith("\n")
            or not isinstance(json.loads(messages), list)
            or not isinstance(reply, dict)
            or "text" not in reply
        ):
            raise ValueError
    except ValueError:
        raise ValueError("Unexpected or incomplete transcript") from None
    return result.stdout


def save_output(text, path, agent="gpt"):
    if path is None:
        descriptor, name = tempfile.mkstemp(
            prefix=f"group-chat-{agent}-transcript-", suffix=".md", dir="/tmp"
        )
        path = Path(name)
    else:
        path = path.expanduser().absolute()
        if any(
            (parent / ".git").is_file() or (parent / ".git/HEAD").is_file()
            for parent in path.resolve().parents
        ):
            raise ValueError("Choose an output path outside Git repositories")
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
    parser.add_argument("--agent", choices=AGENTS, default="gpt")
    parser.add_argument("--host", default="pi")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        print(save_output(export(args.host, args.agent), args.output, args.agent))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
