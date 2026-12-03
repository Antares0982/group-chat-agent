import json
import re

from .faces import parse_faces
from .stickers import unique_names

MARK = re.compile(r"(\[at:(agent|user):([^\[\]\s]{1,64})\])")
COMMANDS = {
    "/new",
    "/stop",
    "/compact",
    "/status",
    "/help",
    "/model",
    "/prompt",
    "/group-profile",
}


def text_parts(text, agents):
    result = []
    start = 0

    def plain(s):
        if "[at:" in s:
            raise ValueError("无效的 @ 标记")
        result.extend(parse_faces(s))

    for m in MARK.finditer(text):
        plain(text[start : m.start()])
        k, v = m.group(2, 3)
        if k == "agent" and v not in agents:
            raise ValueError("未知 agent")
        if k == "user" and not re.fullmatch("[1-9][0-9]*", v):
            raise ValueError("无效群成员")
        result.append((k, v))
        start = m.end()
    plain(text[start:])
    return result


def reply(text, required, stickers, agents):
    obj = json.loads(text, object_pairs_hook=unique_names)
    if (
        not isinstance(obj, dict)
        or obj.keys() - {"text", "sticker", "reply"}
        or "text" not in obj
    ):
        raise ValueError("回复应为 text/sticker/reply JSON")
    value = obj["text"]
    if value is not None and not isinstance(value, str):
        raise ValueError("text 应是文字或 null")
    value = (value or "").strip()
    parts = text_parts(value, agents)
    if required and not any(k == "text" and v.strip() for k, v in parts):
        raise ValueError("直接 @ 必须回复非空文字")
    if (
        value
        and "sticker" not in obj
        or "sticker" in obj
        and obj["sticker"] not in stickers
    ):
        raise ValueError("请选择有效表情")
    quote = obj.get("reply")
    if quote is not None and (
        not isinstance(quote, str) or not quote or not (value or obj.get("sticker"))
    ):
        raise ValueError("引用无效")
    return value, obj.get("sticker"), quote


def chunks(parts, limit=1500):
    chunk = []
    size = 0
    for k, v in parts:
        while v:
            n = min(limit - size, len(v)) if k == "text" else 1
            chunk.append((k, v[:n] if k == "text" else v))
            v = v[n:] if k == "text" else ""
            size += n
            if size == limit:
                yield chunk
                chunk = []
                size = 0
    if chunk:
        yield chunk


def command(text, owner, agents):
    words = text.strip().split(maxsplit=2)
    if not words or words[0] not in COMMANDS:
        return None
    targets = {alias: c for c, a in agents.items() for alias in (c, a.name)}
    target = owner
    if len(words) > 1 and words[1] in targets:
        explicit = targets[words[1]]
        if target and target != explicit:
            return None, "目标冲突"
        target = explicit
        rest = words[2] if len(words) > 2 else ""
    else:
        rest = text.strip()[len(words[0]) :].strip()
    return target, (words[0] + " " + rest).strip()
