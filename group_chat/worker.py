import argparse
import asyncio
import contextlib
import importlib
import json
import logging
import os
import signal
import sqlite3
import uuid
from datetime import datetime, timedelta

from .backends import GenerationFailed
from .client import Client
from .config import ASSETS, Config, state_dir
from .media import image_preview
from .prompts import DAILY, HANDOFF, SYSTEM
from .protocol import reply
from .stickers import load_stickers
from .store import encode
from .tools import Tools, current
from .transcript import Transcript, recording

LOG = logging.getLogger(__name__)


class InvalidMaintenanceReply(ValueError):
    """A maintenance request finished without a usable result."""


class State:
    def __init__(self, root):
        self.root = root
        self.db = sqlite3.connect(root / "worker.sqlite")
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS memory(text TEXT PRIMARY KEY,day TEXT);
        CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS images(path TEXT PRIMARY KEY,created REAL DEFAULT(unixepoch('subsec')));
        CREATE TABLE IF NOT EXISTS sent(digest TEXT PRIMARY KEY,path TEXT);
        """)

    def get(self, k, default=None):
        r = self.db.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k, v):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", (k, encode(v))
            )

    def invalidate(self):
        self.put("compact_generation", self.get("compact_generation", 0) + 1)
        with self.db:
            self.db.execute("DELETE FROM seen")
            self.db.execute("DELETE FROM settings WHERE key='snapshot'")


class Worker:
    def __init__(self, cfg, code, client, state):
        self.cfg, self.agent, self.client, self.state = (
            cfg,
            cfg.agents[code],
            client,
            state,
        )
        self.work = cfg.work / cfg.group / code
        self.work.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.stickers = load_stickers(self.agent.pack)
        self.system = (
            SYSTEM
            + "\n你的独立身份："
            + encode({"code": code, "name": self.agent.name})
            + "\n同群角色："
            + encode({c: a.name for c, a in cfg.agents.items()})
            + "\n你的表情："
            + encode(list(self.stickers))
        )
        self.group_prompt = ""
        if code in {"gpt", "gemini", "deepseek"}:
            persona = (ASSETS / "personas" / f"{code}.txt").read_bytes().decode("utf-8")
            if code == "gpt":
                self.group_prompt = persona
            else:
                self.system += "\n角色设定：\n" + persona
        self.backend = importlib.import_module(
            "group_chat.backends." + self.agent.backend
        ).Backend(self)
        self.active = None
        self.task = None
        self.job_timeout = None
        self.reminder = None
        self.visible = False

    def entries(self):
        return [
            r[0] for r in self.state.db.execute("SELECT text FROM memory ORDER BY text")
        ]

    def snapshot(self):
        return encode(
            {
                "群设定": self.group_prompt,
                "群记忆": self.entries(),
                "交接摘要": self.state.get("handoff", ""),
            }
        )

    async def notice(self, text):
        await self.client.call("notice", text=text)

    async def remind(self):
        for seconds, kind in [(30, "short"), (270, "long")]:
            await asyncio.sleep(seconds)
            await self.client.call("reminder", batch=self.active["id"], kind=kind)

    async def deliver(self, raw):
        a = self.active
        text, sticker, quote = reply(
            raw, a["required"] and not self.visible, self.stickers, self.cfg.agents
        )
        if quote and not await self.client.call(
            "validate_quote", batch=a["id"], mid=quote
        ):
            raise ValueError("引用不在可见历史中")
        if text or sticker:
            await self.client.call(
                "send",
                batch=a["id"],
                op=uuid.uuid4().hex,
                text=text,
                sticker=sticker,
                quote=quote,
            )
            if text:
                self.visible = True
        return text or bool(self.stickers.get(sticker))

    async def intermediate(self, raw):
        if await self.deliver(raw):
            if self.reminder:
                self.reminder.cancel()
            self.reminder = asyncio.create_task(self.remind())

    async def turn(self, batch):
        self.active = batch
        self.visible = False
        env = Tools(self.agent, self.work, self.state, self.client, batch["id"])
        lease = current.set(env)
        status = "failed"
        timed_out = False
        try:
            if not await self.client.call("begin", batch=batch["id"]):
                return
            if hasattr(self.backend, "prepare"):
                await self.backend.prepare()
            snap = self.snapshot()
            text = encode({"messages": batch["messages"], "background": []})
            injection = "retained"
            if self.state.get("snapshot") != snap:
                if hasattr(self.backend, "snapshot"):
                    await self.backend.snapshot(snap)
                    injection = "developer"
                else:
                    text = "应用快照（替换上次快照）：" + snap + "\n" + text
                    injection = "inline"
            imgs = []
            ids = []
            for m in batch["messages"]:
                for b in [m, m.get("reply")]:
                    if not isinstance(b, dict):
                        continue
                    for part in b.get("content", []):
                        if not isinstance(part, dict) or part.get("kind") != "image":
                            continue
                        mid = part["media"]
                        if (
                            len(imgs) >= self.cfg.image_limit
                            or mid in ids
                            or self.state.db.execute(
                                "SELECT 1 FROM seen WHERE id=?", (mid,)
                            ).fetchone()
                        ):
                            continue
                        try:
                            pr, _ = await asyncio.to_thread(
                                image_preview, await env.media(mid)
                            )
                        except Exception:
                            continue
                        imgs.append(pr)
                        ids.append(mid)
                        text += "\n附图 " + str(len(imgs)) + "：" + mid
            with recording():
                env.transcript = Transcript(self, batch, snap, injection)
            trace = env.transcript
            for attempt in range(3):
                generation = self.state.get("compact_generation", 0)
                if trace:
                    trace.prompt(text, imgs, ids)
                try:
                    raw = await self.backend.ask(text, imgs)
                except GenerationFailed as err:
                    if trace:
                        trace.error(err)
                        trace.save("failed")
                        env.transcript = None
                    # Tools may have taken effect. Never replay this batch.
                    LOG.warning(
                        "generation failed agent=%s batch=%s attempting handoff",
                        self.agent.code,
                        batch["id"],
                    )
                    await self.rotate(recovery=True)
                    return
                if trace:
                    trace.reply(raw)
                if attempt == 0 and generation == self.state.get(
                    "compact_generation", 0
                ):
                    self.state.put("snapshot", snap)
                    with self.state.db:
                        self.state.db.executemany(
                            "INSERT OR IGNORE INTO seen VALUES(?)", [(i,) for i in ids]
                        )
                try:
                    sent = await self.deliver(raw)
                except (ValueError, KeyError, TypeError) as err:
                    if trace:
                        trace.event("invalid", str(err))
                    if attempt == 2:
                        await self.notice("agent 回复解析失败")
                        raise
                    text = "应用纠错：" + str(err) + "。仅修正 JSON，不要重复工具操作。"
                    imgs = []
                else:
                    if trace:
                        trace.data["delivery"] = (
                            "sent"
                            if sent or self.visible or env.deliveries
                            else "silent"
                        )
                    status = "completed"
                    break
            LOG.info(
                "agent turn completed agent=%s batch=%s status=%s",
                self.agent.code,
                batch["id"],
                status,
            )
            if hasattr(self.backend, "record"):
                self.backend.record(batch["messages"], raw)
            self.state.put("turn_count", self.state.get("turn_count", 0) + 1)
        except asyncio.CancelledError:
            status = "canceled"
            timed_out = self.job_timeout is not None and self.job_timeout.expired()
            raise
        except Exception as err:
            timed_out = isinstance(err, TimeoutError)
            if env.transcript:
                env.transcript.error(err)
            raise
        finally:
            if env.transcript:
                env.transcript.save("timeout" if timed_out else status)
            current.reset(lease)
            if self.reminder:
                self.reminder.cancel()
                await asyncio.gather(self.reminder, return_exceptions=True)
                self.reminder = None
            self.active = None
            with contextlib.suppress(ConnectionError, ValueError):
                await self.client.call("finish", batch=batch["id"], status=status)

    async def structured(self, instruction, validate, *, attempts=3):
        text = instruction
        for attempt in range(attempts):
            raw = await self.backend.ask(text, maintenance=True)
            try:
                return validate(json.loads(raw))
            except (TypeError, KeyError, ValueError, AttributeError) as err:
                if attempt + 1 == attempts:
                    raise InvalidMaintenanceReply from err
                text = instruction + "\n上次结果：" + raw + "\n纠正：" + str(err)

    async def rotate(self, *, recovery=False):
        if not self.state.get("session"):
            LOG.info("handoff skipped agent=%s reason=no_session", self.agent.code)
            return

        def check(o):
            s = o["summary"].strip()
            if set(o) != {"summary"} or not 0 < len(s) <= 2000:
                raise ValueError("需要1至2000字摘要")
            return s

        try:
            summary = await self.structured(
                HANDOFF, check, attempts=1 if recovery else 3
            )
        except GenerationFailed:
            # This request was itself a handoff. Do not recurse into recovery.
            summary = ""
        except (InvalidMaintenanceReply, ConnectionError, TimeoutError):
            if not recovery:
                raise
            summary = ""
        with self.state.db:
            for k, v in (
                ("handoff", summary),
                ("session", None),
                ("tokens", 0),
                ("turn_count", 0),
            ):
                self.state.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES(?,?)", (k, encode(v))
                )
            self.state.db.execute("DELETE FROM settings WHERE key='snapshot'")
            self.state.db.execute("DELETE FROM seen")
        if summary:
            LOG.info("handoff completed agent=%s", self.agent.code)
        else:
            LOG.warning(
                "handoff failed agent=%s starting blank session", self.agent.code
            )

    async def daily(self, day):
        entries = self.entries()

        def check(obj):
            valid, new = obj["valid"], obj["new"]
            if (
                set(obj) != {"valid", "new"}
                or not isinstance(valid, list)
                or not isinstance(new, list)
                or any(type(i) is not int or not 1 <= i <= len(entries) for i in valid)
                or len(set(valid)) != len(valid)
            ):
                raise ValueError("无效旧条目序号")
            if any(
                not isinstance(s, str)
                or not 0 < len(s.strip()) <= self.cfg.max_chars
                or not s.isprintable()
                for s in new
            ):
                raise ValueError("无效新条目")
            return [entries[i - 1] for i in valid] + [s.strip() for s in new]

        if self.state.get("daily_saved") != day:
            if not self.state.get("session"):
                return
            end = datetime.combine(
                datetime.fromisoformat(day).date(), self.cfg.summary_time
            )
            instruction = DAILY + encode(
                {
                    "周期": [str(end - timedelta(days=1)), str(end)],
                    "条目": dict(enumerate(entries, 1)),
                    "每条字数上限": self.cfg.max_chars,
                }
            )
            try:
                rows = await self.structured(instruction, check)
            except GenerationFailed:
                LOG.warning(
                    "daily generation failed agent=%s attempting handoff",
                    self.agent.code,
                )
                await self.rotate(recovery=True)
                return
            with self.state.db:
                self.state.db.execute("DELETE FROM memory")
                self.state.db.executemany(
                    "INSERT INTO memory VALUES(?,?)",
                    [(s, day) for s in dict.fromkeys(rows)],
                )
                self.state.db.execute(
                    "DELETE FROM memory WHERE text IN (SELECT text FROM memory ORDER BY day DESC,text DESC LIMIT -1 OFFSET ?)",
                    (self.cfg.max_entries,),
                )
                self.state.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES('daily_saved',?)",
                    (encode(day),),
                )
        if self.agent.daily_handoff:
            await self.rotate()
        self.state.put("daily_done", day)
        LOG.info(
            "daily summary complete agent=%s handoff=%s",
            self.agent.code,
            self.agent.daily_handoff,
        )

    async def command(self, cmd):
        if cmd == "operator_handoff":
            await self.rotate()
            return
        first, _, arg = cmd.partition(" ")
        if first == "/help":
            result = "/status /stop /new /compact /model /group-profile；引用我或在命令后写我的名字或 code。"
        elif first == "/status":
            result = f"{self.agent.name} · {self.state.get('model', self.agent.model)} · {'忙碌' if self.task else '空闲'} · 上下文 {self.state.get('tokens', 0)} tokens · {self.state.get('turn_count', 0)} 批"
        elif first == "/stop":
            result = "已停止。"
        elif first in ("/new", "/compact") and not arg:
            had_session = self.state.get("session")
            if first == "/new":
                await self.rotate()
                result = "交接完成，下轮开始新会话。"
            else:
                result = (
                    "压缩完成。"
                    if had_session and await self.backend.compact()
                    else "没有可压缩的历史。"
                )
                self.state.invalidate()
            if (
                had_session
                and not self.state.get("session")
                and not self.state.get("handoff")
            ):
                result = "交接失败，下轮开始空白会话，已保存的群记忆仍会保留。"
        elif first == "/model":
            options = (
                await self.backend.models()
                if hasattr(self.backend, "models")
                else [self.agent.model]
            )
            if arg and arg not in options:
                result = "此模型不可用。"
            elif arg:
                self.state.put("model", arg)
                result = "下轮使用 " + arg
            else:
                result = (
                    "当前 "
                    + self.state.get("model", self.agent.model)
                    + "\n"
                    + "、".join(options)
                )
        elif first == "/group-profile" and not arg:
            result = "\n".join(self.entries()) or "暂无群记忆。"
        elif first == "/group-profile" and arg == "forget":
            with self.state.db:
                self.state.db.execute("DELETE FROM memory")
            result = "已清除群记忆。"
        else:
            result = "参数无效，请查看 /help。"
        await self.notice(result)

    async def guarded(self, job, timeout):
        try:
            async with asyncio.timeout(timeout) as self.job_timeout:
                await job
        except Exception as err:
            LOG.warning(
                "worker job failed agent=%s error=%s",
                self.agent.code,
                type(err).__name__,
            )
        finally:
            self.job_timeout = None

    async def run(self):
        await self.backend.start()
        LOG.info(
            "worker ready agent=%s model=%s stickers=%d",
            self.agent.code,
            self.agent.model,
            len(self.stickers),
        )
        now = datetime.now()
        due = datetime.combine(now.date(), self.cfg.summary_time)
        if due < now:
            due += timedelta(days=1)
        saved_day = self.state.get("daily_saved")
        if saved_day and saved_day != self.state.get("daily_done"):
            due = datetime.combine(
                datetime.fromisoformat(saved_day).date(), self.cfg.summary_time
            )
        queued = []
        try:
            while not self.client.reader.done():
                try:
                    cmd = await asyncio.wait_for(self.client.commands.get(), 0.4)
                except TimeoutError:
                    cmd = None
                if self.task and self.task.done():
                    await asyncio.gather(self.task, return_exceptions=True)
                    self.task = None
                if cmd in ("/stop", "/new") and self.task:
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)
                    self.task = None
                if cmd in ("/stop", "/new"):
                    queued.clear()
                if cmd in ("/status", "/help"):
                    await self.command(cmd)
                elif cmd:
                    queued.append(cmd)
                if self.task:
                    continue
                if queued:
                    job = self.command(queued.pop(0))
                elif datetime.now() >= due:
                    day = due.date().isoformat()
                    due += timedelta(days=1)
                    if day == self.state.get("daily_done"):
                        continue
                    job = self.daily(day)
                else:
                    batch = await self.client.call("claim")
                    if not batch:
                        continue
                    job = self.turn(batch)
                self.task = asyncio.create_task(self.guarded(job, self.cfg.timeout))
        finally:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            await self.backend.close()


async def run(code):
    cfg = Config.load()
    state = State(state_dir())
    try:
        async with Client(cfg.socket, code) as c:
            worker = Worker(cfg, code, c, state)
            task = asyncio.create_task(worker.run())
            for sig in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(sig, task.cancel)
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGUSR1, c.commands.put_nowait, "operator_handoff"
            )
            try:
                await task
            except asyncio.CancelledError:
                pass
    finally:
        state.db.close()


def main():
    logging.basicConfig(level=logging.INFO)
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("code")
    asyncio.run(run(p.parse_args().code))
