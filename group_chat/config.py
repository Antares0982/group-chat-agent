import os
import re
import tomllib
from dataclasses import dataclass
from datetime import time
from pathlib import Path

ASSETS = Path(__file__).parent / "assets"
CODE = re.compile(r"[a-z][a-z0-9_-]{0,30}")


@dataclass(frozen=True)
class AgentConfig:
    code: str
    name: str
    backend: str
    model: str
    aliases: tuple[str, ...]
    tools: tuple[str, ...]
    fixed_probability: float | None
    daily_handoff: bool
    pack: Path
    compact_tokens: int
    effort: str


class Config:
    def __init__(self, raw):
        self.group = str(raw["group"])
        if not re.fullmatch(r"[1-9][0-9]*", self.group):
            raise ValueError("Expected a group number")
        self.socket = Path(raw.get("socket", "/run/group-chat/gateway.sock"))
        self.napcat = raw.get("napcat", "ws://127.0.0.1:3001")
        self.moderation = raw.get("moderation", "http://127.0.0.1:18765/moderate")
        self.work = Path(raw["workdir"])
        self.classifier = raw.get("classifier", {})
        self.admin = str(raw.get("admin", ""))
        self.members_can_edit = raw.get("members_can_edit", False)
        self.limit = int(raw.get("pending_limit", 100))
        self.interval = int(raw.get("observation_interval", 60))
        self.gap = int(raw.get("conversation_gap", 300))
        self.image_limit = int(raw.get("image_limit", 5))
        self.summary_time = time.fromisoformat(raw.get("summary_time", "05:00"))
        self.max_entries = int(raw.get("memory_entries", 50))
        self.max_chars = int(raw.get("memory_chars", 40))
        self.timeout = int(raw.get("task_timeout", 3600))
        self.agents = {}
        acl = raw.get("tools", {})
        for code, row in raw["agents"].items():
            if not CODE.fullmatch(code) or not CODE.fullmatch(row.get("backend", code)):
                raise ValueError("Invalid agent code or backend")
            name = row["name"]
            if not name.strip() or re.search(r"[\x00-\x1f：]", name):
                raise ValueError("Invalid agent name")
            mode = row.get("sampling_mode", "adaptive")
            probability = None
            if mode == "fixed":
                probability = row.get("probability")
                if type(probability) not in (int, float) or not 0 <= probability <= 1:
                    raise ValueError(
                        f"{code}: fixed sampling requires a probability between 0 and 1"
                    )
            elif mode != "adaptive":
                raise ValueError(f"{code}: sampling_mode must be adaptive or fixed")
            self.agents[code] = AgentConfig(
                code,
                name,
                row.get("backend", code),
                row["model"],
                tuple(row.get("aliases", ())),
                tuple(sorted(k for k, v in acl.items() if code in v)),
                probability,
                row.get("daily_handoff", False),
                Path(row.get("sticker_pack", ASSETS / "stickers" / code)),
                int(row.get("compact_tokens", 150000)),
                row.get("effort", "low"),
            )
        if len(set(a.name for a in self.agents.values())) != len(self.agents):
            raise ValueError("Duplicate display name")
        if any(set(codes) - self.agents.keys() for codes in acl.values()):
            raise ValueError("Unknown agent in tool permissions")
        if (
            not 0 < self.interval <= self.gap
            or min(self.limit, self.max_entries, self.max_chars, self.timeout) < 1
        ):
            raise ValueError("Invalid group limits")

    @classmethod
    def load(cls):
        path = Path(os.environ.get("GROUP_CHAT_CONFIG", str(credential("config"))))
        return cls(tomllib.loads(path.read_text()))


def credential(name):
    return Path(os.environ.get("CREDENTIALS_DIRECTORY", "/run/credentials")) / name


def state_dir():
    return Path(os.environ["STATE_DIRECTORY"])
