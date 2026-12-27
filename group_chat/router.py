import asyncio
import base64
import hashlib
import json
import logging
import time
from datetime import datetime
import aiohttp

from .config import credential
from .bilibili import card_text
from .faces import face_label
from .media import Media
from .prompts import CLASSIFY
from .protocol import command
from .store import encode

LOG = logging.getLogger(__name__)
MAX_FORWARD_DEPTH = 3
FORWARD_DEPTH_EXCEEDED = "嵌套过深无法显示"
MODERATION_BLOCKED = "[消息审核不通过]"
MEDIA_CONCURRENCY = 5


def person(code, name):
    return {"kind": "agent", "code": code, "name": name}


def forward_source(data):
    raw_id = data.get("id") or data.get("res_id") or data.get("resid")
    raw_id = str(raw_id) if raw_id not in (None, "") else None
    content = data.get("content")
    inline = content if isinstance(content, list) and content else None
    return raw_id, inline


def has_chat_content(segments):
    for seg in segments:
        if not isinstance(seg, dict) or not isinstance(seg.get("data"), dict):
            continue
        data = seg["data"]
        if seg.get("type") == "text" and str(data.get("text") or "").strip():
            return True
        if seg.get("type") == "json" and card_text(data.get("data")):
            return True
        if seg.get("type") == "image" and str(data.get("sub_type", 0)) == "0":
            return True
        if seg.get("type") == "forward":
            raw_id, inline = forward_source(data)
            if raw_id or inline is not None:
                return True
    return False


class Router:
    def __init__(self, cfg, store, bot, root):
        self.cfg, self.store, self.bot = cfg, store, bot
        self.media = Media(
            root / "media", store, bot, cfg.moderation, self.read_forward
        )
        self.online = {}
        self.transports = {}
        self.queue = asyncio.Queue()
        self._commit_queue = asyncio.Queue()
        self._inflight = {}
        self._prefetch_tasks = set()
        self._media_sem = asyncio.Semaphore(MEDIA_CONCURRENCY)
        self.self_id = None
        self.member_cache = {}
        self.stickers = {}

    def has_inflight(self, cutoff):
        if not self.queue.empty():
            return True
        return any(arrived <= cutoff for arrived in self._inflight.values())

    def _extract_assets(self, segments):
        assets = []
        for seg in segments:
            if not isinstance(seg, dict) or not isinstance(seg.get("data"), dict):
                continue
            typ = seg.get("type")
            if typ not in {"image", "mface"}:
                continue
            d = seg["data"]
            kind = (
                "sticker"
                if typ == "mface" or str(d.get("sub_type", 0)) != "0"
                else "image"
            )
            file = d.get("file_id") or d.get("file") or d.get("url")
            if file:
                identity = self.media.identity(d.get("file_unique") or file, kind)
                assets.append((file, kind, identity))
        return assets

    async def _fetch_asset(self, file, kind, identity):
        async with self._media_sem:
            try:
                return await self.media.receive(file, kind, identity), None
            except Exception as err:
                return None, err

    async def _prefetch_event(self, event):
        if self.store.event(str(event["message_id"])):
            return {}
        assets = self._extract_assets(event.get("message") or [])
        if not assets:
            return {}
        unique = list(dict.fromkeys(assets))
        results = await asyncio.gather(
            *(self._fetch_asset(f, k, i) for f, k, i in unique)
        )
        return dict(zip(unique, results))

    def receive(self, event):
        if (
            event.get("post_type") in {"message", "message_sent"}
            and event.get("message_type") == "group"
            and str(event.get("group_id")) == self.cfg.group
        ):
            self.self_id = str(event["self_id"])
            if has_chat_content(event.get("message") or []):
                self.store.count_received(event["message_id"], event.get("time"))
            if (
                event["post_type"] == "message"
                and str(event.get("user_id")) != self.self_id
            ):
                self.queue.put_nowait((event, self.online.copy(), time.time()))

    async def ingest(self):
        async def dispatch():
            while True:
                event, peers, arrived = await self.queue.get()
                token = object()
                self._inflight[token] = arrived
                task = asyncio.create_task(self._prefetch_event(event))
                self._prefetch_tasks.add(task)
                task.add_done_callback(self._prefetch_tasks.discard)
                self._commit_queue.put_nowait((token, event, peers, arrived, task))

        async def commit():
            while True:
                token, event, peers, arrived, task = await self._commit_queue.get()
                try:
                    prefetched = await task
                    await self.incoming(event, peers, arrived, prefetched=prefetched)
                except Exception as e:
                    LOG.warning("group ingress failed: %s", type(e).__name__)
                finally:
                    self._inflight.pop(token, None)
                    self._commit_queue.task_done()
                    self.queue.task_done()

        tasks = [asyncio.create_task(dispatch()), asyncio.create_task(commit())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            for t in list(self._prefetch_tasks):
                t.cancel()
            await asyncio.gather(*tasks, *self._prefetch_tasks, return_exceptions=True)
            self._inflight.clear()

    async def refresh_group_size(self):
        now = time.time()
        with self.store.db:
            next_check = self.store.db.execute(
                "SELECT next_check FROM group_size"
            ).fetchone()[0]
            if next_check > now:
                return next_check - now
            next_check = now + 86400
            self.store.db.execute("UPDATE group_size SET next_check=?", (next_check,))
        try:
            group = await self.bot.call(
                "get_group_info", {"group_id": int(self.cfg.group), "no_cache": True}
            )
            members = group["member_count"]
            if (
                type(members) is not int
                or members < 1
                or str(group["group_id"]) != self.cfg.group
            ):
                raise ValueError("Invalid group size")
            with self.store.db:
                self.store.db.execute("UPDATE group_size SET members=?", (members,))
            LOG.info("group size refreshed members=%d", members)
        except (
            ConnectionError,
            RuntimeError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
            aiohttp.ClientError,
        ) as err:
            LOG.warning("group size refresh failed: %s", type(err).__name__)
        return max(0, next_check - time.time())

    async def track_group_size(self):
        while True:
            await self.bot.connected.wait()
            await asyncio.sleep(await self.refresh_group_size())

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

    async def _expand_forward(self, raw_id, inline, depth, ancestors, seq, media_rows):
        if inline is not None:
            raw_nodes = inline
        else:
            raw_nodes = await self.bot.forward(raw_id)
        messages = []
        for item in raw_nodes:
            if not isinstance(item, dict):
                continue
            node = (
                item["data"]
                if item.get("type") == "node" and isinstance(item.get("data"), dict)
                else item
            )
            sender_obj = (
                node.get("sender") if isinstance(node.get("sender"), dict) else {}
            )
            uid = (
                node.get("user_id")
                or node.get("uin")
                or sender_obj.get("user_id")
                or sender_obj.get("uin")
            )
            uid_str = str(uid) if uid not in (None, "") else ""
            name = (
                sender_obj.get("card")
                or sender_obj.get("nickname")
                or node.get("nickname")
                or node.get("name")
                or uid_str
                or "未知用户"
            )
            sender = {"kind": "user", "name": str(name)}
            if uid_str and uid_str != self.self_id:
                sender["id"] = uid_str
            raw_segments = (
                node.get("message")
                if isinstance(node.get("message"), list)
                else node.get("content")
            )
            if isinstance(raw_segments, str):
                raw_segments = [{"type": "text", "data": {"text": raw_segments}}]
            elif not isinstance(raw_segments, list):
                raw_segments = []
            content = []
            for seg in raw_segments:
                if not isinstance(seg, dict) or not isinstance(seg.get("data"), dict):
                    continue
                typ = seg.get("type")
                d = seg["data"]
                if typ == "reply":
                    continue
                if typ == "text":
                    val = str(d.get("text") or "")
                elif typ == "json":
                    val = card_text(d.get("data")) or "[不支持的消息类型]"
                elif typ == "at":
                    target = str(d.get("qq") or "")
                    if target == "all":
                        val = {"at_all": True}
                    elif not target or target == self.self_id:
                        val = {"mention": {"kind": "unresolved"}}
                    else:
                        try:
                            member = await self.member(target)
                        except (
                            ValueError,
                            RuntimeError,
                            ConnectionError,
                            TimeoutError,
                        ):
                            member = {}
                        val = {
                            "mention": {
                                "kind": "user",
                                "id": target,
                                "name": member.get("card")
                                or member.get("nickname")
                                or d.get("name")
                                or target,
                            }
                        }
                elif typ == "face":
                    val = (
                        face_label(str(d["id"]))
                        if "id" in d and d["id"] is not None
                        else "[不支持的消息类型]"
                    )
                elif typ in {"image", "mface"}:
                    kind = (
                        "sticker"
                        if typ == "mface" or str(d.get("sub_type", 0)) != "0"
                        else "image"
                    )
                    file = d.get("file_id") or d.get("file")
                    url = d.get("url") if isinstance(d.get("url"), str) else None
                    if (
                        isinstance(file, str)
                        and file.startswith("https://")
                        and not url
                    ):
                        url = file
                        file = None
                    locator = d.get("file_unique") or file or url
                    if not locator:
                        val = "[图片不可用]"
                    else:
                        identity = self.media.identity(str(locator), kind)
                        media_rows.append(
                            (
                                identity,
                                seq,
                                str(file) if file else None,
                                url,
                                kind,
                            )
                        )
                        val = {"media": identity, "kind": kind}
                elif typ == "forward":
                    if depth >= MAX_FORWARD_DEPTH:
                        val = FORWARD_DEPTH_EXCEEDED
                    else:
                        child_id, child_inline = forward_source(d)
                        if child_id and child_id in ancestors:
                            val = FORWARD_DEPTH_EXCEEDED
                        elif not child_id and child_inline is None:
                            val = "[转发消息不可用]"
                        else:
                            next_ancestors = (
                                ancestors | {child_id} if child_id else ancestors
                            )
                            try:
                                nested = await self._expand_forward(
                                    child_id,
                                    child_inline,
                                    depth + 1,
                                    next_ancestors,
                                    seq,
                                    media_rows,
                                )
                                val = {"forward": {"messages": nested}}
                            except (
                                ValueError,
                                RuntimeError,
                                ConnectionError,
                                TimeoutError,
                            ):
                                val = "[转发消息不可用]"
                else:
                    val = "[不支持的消息类型]"
                content.append(val)
            entry = {"sender": sender, "content": content}
            ts = node.get("time")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
                entry["time"] = datetime.fromtimestamp(ts).isoformat(timespec="seconds")
            messages.append(entry)
        return messages

    async def read_forward(self, code, fid):
        row = self.store.visible_forward(code, fid)
        if not row:
            raise ValueError("Forward message unavailable")
        inline = json.loads(row["inline"]) if row["inline"] else None
        raw_id = row["raw_id"]
        ancestors = {raw_id} if raw_id else set()
        media_rows = []
        messages = await self._expand_forward(
            raw_id, inline, 1, ancestors, row["seq"], media_rows
        )
        if media_rows:
            with self.store.db:
                self.store.db.executemany(
                    """INSERT INTO forward_media(id,seq,file,url,kind) VALUES(?,?,?,?,?)
                       ON CONFLICT(id,seq) DO UPDATE SET
                         file=COALESCE(excluded.file, file),
                         url=COALESCE(excluded.url, url)""",
                    media_rows,
                )
        return {"forward_id": row["id"], "messages": messages}

    async def incoming(self, e, peers, arrived, *, prefetched=None):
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
        normal = has_chat_content(e["message"])
        real_at = False
        assets = []
        forwards = []
        for seg in e["message"]:
            typ = seg["type"]
            d = seg["data"]
            if typ == "reply":
                body["reply"] = str(d["id"])
                continue
            if typ == "text":
                val = d["text"]
            elif typ == "json":
                val = card_text(d.get("data")) or "[不支持的消息类型]"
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
                    except ValueError, RuntimeError, ConnectionError:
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
            elif typ == "forward":
                raw_id, inline = forward_source(d)
                if not raw_id and inline is None:
                    val = "[转发消息不可用]"
                else:
                    key = (
                        "forward\0" + raw_id
                        if raw_id
                        else "forward-inline\0" + encode(inline)
                    )
                    fid = hashlib.sha256(key.encode()).hexdigest()
                    forwards.append(
                        (fid, raw_id, encode(inline) if inline is not None else None)
                    )
                    val = {"forward": fid}
            else:
                val = "[不支持的消息类型]"
            body["content"].append(val)
        if prefetched is None and len(assets) > 1:
            unique = list(dict.fromkeys(assets))
            results = await asyncio.gather(
                *(self._fetch_asset(f, k, i) for f, k, i in unique)
            )
            prefetched = dict(zip(unique, results))
        for file, kind, identity in assets:
            try:
                if prefetched is not None and (file, kind, identity) in prefetched:
                    blocked, err = prefetched[(file, kind, identity)]
                    if err is not None:
                        raise err
                else:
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
                body["content"] = [MODERATION_BLOCKED]
                audience = {
                    code: 0 for code, p in peers.items() if self.online.get(code) is p
                }
                self.store.record(
                    body,
                    audience,
                    human=True,
                    can_reset=False,
                    received=arrived,
                )
                await self.reaction(mid, 479)
                return
        quoted = self.store.event(body.get("reply", ""))
        owner = None
        if quoted and not quoted["system"]:
            owner = json.loads(quoted["body"])["sender"].get("code")
        direct_bot = real_at or bool(owner)
        countable = normal or direct_bot
        user_msg = (uid, direct_bot) if countable else None
        throttled = self.store.user_throttled(
            uid, countable=countable, direct=direct_bot
        )
        text = "".join(x for x in body["content"] if isinstance(x, str))
        op = (
            command(text, owner, self.cfg.agents)
            if not throttled and not assets and not forwards
            else None
        )
        if op and not (real_at or owner or op[0]):
            op = None
        if op:
            target, request = op
            seq = self.store.record(
                {"id": mid, "content": ["[系统命令]"]},
                {},
                human=True,
                system=True,
                user_message=user_msg,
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
                request == "/group-profile forget"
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
        targets = set() if throttled else ({owner} if owner else set())
        if real_at and not owner and not throttled:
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
        if throttled:
            audience = {
                code: 0 for code, p in peers.items() if self.online.get(code) is p
            }
            LOG.info("user throttled uid=%s mid=%s direct=%s", uid, mid, direct_bot)
        else:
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
            can_reset=False if throttled else (normal or real_at or bool(owner)),
            received=arrived,
            forwards=forwards,
            user_message=user_msg,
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
        receipt = await self.bot.call(
            "send_group_msg",
            {
                "group_id": int(self.cfg.group),
                "message": [{"type": "text", "data": {"text": name + "：\n" + text}}],
            },
            before_send=before_send,
        )
        if text.strip():
            self.store.count_received(receipt["message_id"])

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
            body,
            audience,
            human=False,
            epoch=t["epoch"],
            receipt=(op, batch),
            countable=bool(media and media[1] == "image")
            or any(kind == "text" and value.strip() for kind, value in parts),
        )
        return mid
