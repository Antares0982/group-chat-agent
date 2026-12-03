import asyncio
import base64
import hashlib
import json
import logging
import time
from datetime import datetime
import aiohttp

from .config import credential
from .faces import face_label
from .media import Media
from .prompts import CLASSIFY
from .protocol import command
from .store import encode

LOG = logging.getLogger(__name__)


def person(code, name):
    return {"kind": "agent", "code": code, "name": name}


class Router:
    def __init__(self, cfg, store, bot, root):
        self.cfg, self.store, self.bot = cfg, store, bot
        self.media = Media(root / "media", store, bot, cfg.moderation)
        self.online = {}
        self.transports = {}
        self.queue = asyncio.Queue()
        self.self_id = None
        self.member_cache = {}
        self.stickers = {}

    def receive(self, event):
        if (
            event.get("post_type") == "message"
            and event.get("message_type") == "group"
            and str(event.get("group_id")) == self.cfg.group
        ):
            self.self_id = str(event["self_id"])
            if str(event.get("user_id")) != self.self_id:
                self.queue.put_nowait((event, self.online.copy(), time.time()))

    async def ingest(self):
        while True:
            event, peers, arrived = await self.queue.get()
            try:
                await self.incoming(event, peers, arrived)
            except Exception as e:
                LOG.warning("group ingress failed: %s", type(e).__name__)
            finally:
                self.queue.task_done()

    async def classify(self, body):
        cfg = self.cfg.classifier

        def render(b):
            return [b["sender"]["name"], b["content"]]

        rows = self.store.db.execute(
            "SELECT body FROM events WHERE system=0 ORDER BY seq DESC LIMIT 6"
        ).fetchall()
        roster = [
            {"code": c, "name": a.name, "aliases": a.aliases}
            for c, a in self.cfg.agents.items()
        ]
        user = {
            "recent": [render(json.loads(r[0])) for r in reversed(rows)],
            "current": render(body),
        }
        if body.get("reply"):
            q = self.store.event(body["reply"])
            if q and not q["system"]:
                user["quote"] = render(json.loads(q["body"]))
        data = {
            "model": cfg.get("model", "gpt-6-luna"),
            "reasoning_effort": "low",
            "messages": [
                {"role": "system", "content": CLASSIFY + "\n" + encode(roster)},
                {"role": "user", "content": encode(user)},
            ],
        }
        async with aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=25)
        ) as client:
            async with client.post(
                cfg.get("base_url", "https://api.openai.com/v1").rstrip("/")
                + "/chat/completions",
                json=data,
                headers={
                    "Authorization": "Bearer "
                    + credential("classifier").read_text().strip()
                },
                allow_redirects=False,
            ) as resp:
                resp.raise_for_status()
                out = json.loads(
                    (await resp.json())["choices"][0]["message"]["content"]
                )
        if (
            not isinstance(out, dict)
            or set(out) != {"targets"}
            or not isinstance(out["targets"], list)
            or any(
                not isinstance(c, str) or c not in self.cfg.agents
                for c in out["targets"]
            )
        ):
            raise ValueError("Invalid classification")
        return set(out["targets"])

    async def reaction(self, mid, emoji):
        try:
            await self.bot.call(
                "set_msg_emoji_like",
                {"message_id": int(mid), "emoji_id": str(emoji), "set": True},
            )
        except Exception as e:
            LOG.warning("reaction failed: %s", type(e).__name__)

    async def member(self, uid):
        if uid == self.self_id:
            raise ValueError("共享账号不是可 @ 的真人目标")
        cached = self.member_cache.get(uid)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        data = await self.bot.call(
            "get_group_member_info",
            {"group_id": int(self.cfg.group), "user_id": int(uid), "no_cache": True},
        )
        if str(data.get("user_id")) != uid:
            raise ValueError("无法验证群成员")
        self.member_cache[uid] = (time.time(), data)
        return data

    async def incoming(self, e, peers, arrived):
        mid = str(e["message_id"])
        if self.store.event(mid):
            return
        uid = str(e["user_id"])
        sender = e.get("sender", {})
        body = {
            "id": mid,
            "time": datetime.fromtimestamp(e.get("time") or arrived).isoformat(
                timespec="seconds"
            ),
            "sender": {
                "kind": "user",
                "id": uid,
                "name": sender.get("card") or sender.get("nickname") or uid,
            },
            "content": [],
        }
        real_at = False
        normal = False
        assets = []
        for seg in e["message"]:
            typ = seg["type"]
            d = seg["data"]
            if typ == "reply":
                body["reply"] = str(d["id"])
                continue
            if typ == "text":
                val = d["text"]
                normal |= bool(val.strip())
            elif typ == "at":
                target = str(d["qq"])
                if target == self.self_id:
                    real_at = True
                    val = {"account_mention": True}
                elif target == "all":
                    val = {"at_all": True}
                else:
                    try:
                        member = await self.member(target)
                    except (ValueError, RuntimeError, ConnectionError):
                        member = {}
                    val = {
                        "mention": {
                            "kind": "user",
                            "id": target,
                            "name": member.get("card")
                            or member.get("nickname")
                            or target,
                        }
                    }
            elif typ == "face":
                val = face_label(str(d["id"]))
            elif typ in {"image", "mface"}:
                kind = (
                    "sticker"
                    if typ == "mface" or str(d.get("sub_type", 0)) != "0"
                    else "image"
                )
                file = d.get("file_id") or d.get("file") or d.get("url")
                if not file:
                    val = "[图片不可用]"
                else:
                    identity = self.media.identity(d.get("file_unique") or file, kind)
                    assets.append((file, kind, identity))
                    val = {"media": identity, "kind": kind}
                normal |= kind == "image"
            else:
                val = "[不支持的消息类型]"
            body["content"].append(val)
        for file, kind, identity in assets:
            try:
                blocked = await self.media.receive(file, kind, identity)
            except Exception:
                self.store.record(
                    {"id": mid, "content": ["[不可见消息]"]},
                    {},
                    human=True,
                    system=True,
                )
                raise
            if blocked:
                self.media.quarantine([i for _, k, i in assets if k == "image"])
                self.store.record(
                    {"id": mid, "content": ["[不可见消息]"]},
                    {},
                    human=True,
                    system=True,
                )
                await self.reaction(mid, 479)
                return
        quoted = self.store.event(body.get("reply", ""))
        owner = None
        if quoted and not quoted["system"]:
            owner = json.loads(quoted["body"])["sender"].get("code")
        text = "".join(x for x in body["content"] if isinstance(x, str))
        op = command(text, owner, self.cfg.agents) if not assets else None
        if op and not (real_at or owner or op[0]):
            op = None
        if op:
            target, request = op
            seq = self.store.record(
                {"id": mid, "content": ["[系统命令]"]}, {}, human=True, system=True
            )
            if not target or not seq:
                await self.notice("系统", "请引用目标消息，或使用 /命令 名称 [参数]。")
                return
            if peers.get(target) is None or peers.get(target) is not self.online.get(
                target
            ):
                await self.notice("系统", "目标暂时离线。")
                return
            if (
                request.startswith(
                    ("/prompt set", "/prompt clear", "/group-profile forget")
                )
                and not self.cfg.members_can_edit
                and uid != self.cfg.admin
            ):
                if (await self.member(uid)).get("role") not in {"owner", "admin"}:
                    await self.notice(self.cfg.agents[target].name, "权限不足。")
                    return
            if request in ("/stop", "/new"):
                self.store.cancel(target, seq)
            await peers[target].send_json({"command": request, "seq": seq})
            return
        targets = {owner} if owner else set()
        if real_at and not owner:
            try:
                targets = await self.classify(body)
            except Exception as err:
                LOG.warning("classifier failed: %s", type(err).__name__)
            if not targets:
                await self.reaction(mid, 10067)
        replacement = [
            {"mention": person(c, self.cfg.agents[c].name)} for c in sorted(targets)
        ] or [{"mention": {"kind": "unresolved"}}]
        body["content"] = [
            part
            for item in body["content"]
            for part in (
                replacement
                if isinstance(item, dict) and "account_mention" in item
                else [item]
            )
        ]
        audience = {
            code: (
                2
                if owner == code
                else 3
                if code in targets
                else int(normal or real_at or bool(owner))
            )
            for code, p in peers.items()
            if self.online.get(code) is p
        }
        self.store.record(
            body,
            audience,
            human=True,
            can_reset=normal or real_at or bool(owner),
            received=arrived,
        )

    def ensure_worker(self, code, batch=None):
        peer = self.online.get(code)
        transport = self.transports.get(code)
        if (
            peer is None
            or getattr(peer, "closed", False)
            or (transport and transport.is_closing())
        ):
            raise ConnectionError("Worker disconnected")
        if batch is not None:
            self.store.turn(code, batch)

    async def notice(self, name, text, *, before_send=None):
        await self.bot.call(
            "send_group_msg",
            {
                "group_id": int(self.cfg.group),
                "message": [{"type": "text", "data": {"text": name + "：\n" + text}}],
            },
            before_send=before_send,
        )

    async def outgoing(self, code, batch, op, parts, quote=None, media=None):
        t = self.store.turn(code, batch)
        if quote and not self.store.visible(code, quote):
            raise ValueError("不能引用这条消息")
        label = self.cfg.agents[code].name
        seg = [{"type": "reply", "data": {"id": quote}}] if quote else []
        if media is None or media[1] != "sticker":
            seg.append({"type": "text", "data": {"text": label + "：\n"}})
        content = []
        targets = set()
        for k, v in parts:
            if k == "user":
                member = await self.member(v)
                seg.append({"type": "at", "data": {"qq": v}})
                content.append(
                    {
                        "mention": {
                            "kind": "user",
                            "id": v,
                            "name": member.get("card") or member.get("nickname") or v,
                        }
                    }
                )
            elif k == "agent":
                a = self.cfg.agents[v]
                targets.add(v)
                seg.append({"type": "text", "data": {"text": "@" + a.name}})
                content.append({"mention": person(v, a.name)})
            elif k == "face":
                seg.append({"type": "face", "data": {"id": v}})
                content.append(face_label(v))
            else:
                seg.append({"type": "text", "data": {"text": v}})
                content.append(v)
        if media:
            data, kind = media
            identifier = self.media.identity(
                hashlib.sha256(data).hexdigest(), "outgoing-" + kind
            )
            seg.append(
                {
                    "type": "image",
                    "data": {
                        "file": "base64://" + base64.b64encode(data).decode(),
                        "sub_type": int(kind == "sticker"),
                    },
                }
            )
            content.append({"media": identifier, "kind": kind})
            (self.media.root / identifier).write_bytes(data)
            with self.store.db:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO media VALUES(?,?,?,?,0)",
                    (identifier, identifier, identifier, kind),
                )
        target = None
        if quote:
            target = json.loads(self.store.visible(code, quote)["body"])["sender"].get(
                "code"
            )
            if target:
                targets.add(target)
        peers = self.online.copy()
        if code not in peers or getattr(peers[code], "closed", False):
            raise ConnectionError("Worker disconnected")
        self.store.turn(code, batch)
        with self.store.db:
            if not self.store.db.execute(
                "INSERT OR IGNORE INTO sends(op,code,status) VALUES(?,?,'sending')",
                (op, code),
            ).rowcount:
                raise ValueError("发送已尝试，结果可能未知")
        receipt = await self.bot.call(
            "send_group_msg",
            {"group_id": int(self.cfg.group), "message": seg},
            before_send=lambda: self.ensure_worker(code, batch),
        )
        mid = str(receipt["message_id"])
        body = {
            "id": mid,
            "sender": person(code, label),
            "content": content,
            "time": datetime.now().isoformat(timespec="seconds"),
        }
        if quote:
            body["reply"] = quote
        audience = {
            c: (2 if c == target else 3) if c != code and c in targets else 0
            for c, peer in peers.items()
            if self.online.get(c) is peer
        }
        self.store.record(
            body, audience, human=False, epoch=t["epoch"], receipt=(op, batch)
        )
        return mid
