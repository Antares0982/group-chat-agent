import asyncio
import base64
import logging
import os
import pwd
import signal
import socket
import struct

from aiohttp import WSMsgType, web

from image_assets import image_format

from .config import Config, state_dir
from .napcat import OneBot
from .protocol import chunks, text_parts
from .router import Router
from .stickers import load_stickers
from .store import Store

LOG = logging.getLogger(__name__)
MAX_FRAME = 48 * 1024**2
MAX_PENDING = 32


async def send_reply(ws, reply):
    if not ws.closed:
        try:
            await ws.send_json(reply)
        except ConnectionError:
            await ws.close()


class Gateway(Router):
    async def rpc(self, code, op, p):
        if op == "claim":
            return self.store.claim(code, has_inflight=self.has_inflight)
        if op == "begin":
            return self.store.begin(code, p["batch"])
        if op == "finish":
            return self.store.finish(code, p["batch"], p["status"])
        if op == "notice":
            await self.notice(
                self.cfg.agents[code].name,
                p["text"][:4500],
                before_send=lambda: self.ensure_worker(code),
            )
            return
        t = self.store.turn(code, p["batch"])
        if op == "reminder":
            from .config import ASSETS

            name = {"short": "thinking_30s.png", "long": "thinking_too_long.png"}[
                p["kind"]
            ]
            data = (ASSETS / "pics" / name).read_bytes()
            await self.bot.call(
                "send_group_msg",
                {
                    "group_id": int(self.cfg.group),
                    "message": [
                        {
                            "type": "image",
                            "data": {
                                "file": "base64://" + base64.b64encode(data).decode(),
                                "sub_type": 1,
                            },
                        },
                    ],
                },
                before_send=lambda: self.ensure_worker(code, p["batch"]),
            )
            return
        if op == "media":
            return base64.b64encode(await self.media.read(code, p["id"])).decode()
        if op == "forward":
            return await self.read_forward(code, p["id"])
        if op == "validate_quote":
            return bool(self.store.visible(code, p["mid"]))
        if op == "send":
            text = p.get("text", "")
            parts = text_parts(text, self.cfg.agents)
            for k, v in parts:
                if k == "user":
                    await self.member(v)
            quote = p.get("quote")
            if quote and not self.store.visible(code, quote):
                raise ValueError("不能引用这条消息")
            media = None
            if "image" in p:
                if "send_image" not in self.cfg.agents[code].tools:
                    raise ValueError("图片发送未启用")
                data = base64.b64decode(p["image"], validate=True)
                image_format(data)
                media = (data, "image")
            if p.get("sticker"):
                data = self.stickers[code][p["sticker"]]
                if data:
                    media = (data, "sticker")
            receipts = []
            if media:
                receipts.append(
                    await self.outgoing(
                        code,
                        t["id"],
                        p["op"] + "-m",
                        [],
                        quote if not text else None,
                        media,
                    )
                )
            for i, part in enumerate(chunks(parts)):
                receipts.append(
                    await self.outgoing(
                        code,
                        t["id"],
                        p["op"] + f"-{i}",
                        part,
                        quote if i == 0 else None,
                    )
                )
            return receipts
        raise ValueError("Unknown operation")

    async def _respond(self, ws, code, obj, gate):
        async with gate:
            if ws.closed:
                return
            try:
                result = await self.rpc(code, obj["action"], obj.get("params", {}))
                reply = {"id": obj["id"], "result": result}
            except Exception as err:  # noqa: BLE001 - isolate each RPC from its peers
                LOG.warning(
                    "gateway action=%s agent=%s failed=%s",
                    obj.get("action"),
                    code,
                    type(err).__name__,
                )
                reply = {
                    "id": obj["id"],
                    "error": str(err)
                    if isinstance(err, ValueError)
                    else type(err).__name__,
                }
            await send_reply(ws, reply)

    async def connection(self, req):
        code = req.match_info["code"]
        if code not in self.cfg.agents:
            raise web.HTTPNotFound()
        sock = req.transport.get_extra_info("socket")
        _, uid, _ = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if pwd.getpwuid(uid).pw_name != "group-chat-" + code:
            raise web.HTTPForbidden()
        if code in self.online:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=20)
        await ws.prepare(req)
        self.online[code] = ws
        self.transports[code] = req.transport
        LOG.info("worker connected agent=%s", code)
        ordered = asyncio.Lock()
        pending = {}
        try:
            # aiohttp answers pings only while receiving. Keep reading even when
            # NapCat or moderation is slow, and serialize state changes per worker.
            async with asyncio.TaskGroup() as tasks:
                async for msg in ws:
                    if msg.type != WSMsgType.TEXT:
                        break
                    obj = msg.json()
                    if len(pending) >= MAX_PENDING:
                        await send_reply(ws, {"id": obj["id"], "error": "Gateway busy"})
                        continue
                    action = obj["action"]
                    gate = (
                        self._media_sem if action in ("media", "forward") else ordered
                    )
                    task = tasks.create_task(self._respond(ws, code, obj, gate))
                    pending[task] = action
                    task.add_done_callback(pending.pop)
                # Let an already submitted QQ send record its receipt.
                for task, action in pending.items():
                    if action != "send":
                        task.cancel()
        finally:
            LOG.info("worker disconnected agent=%s", code)
            self.transports.pop(code, None)
            self.online.pop(code, None)
            self.store.disconnect(code)
        return ws


async def run():
    cfg = Config.load()
    root = state_dir()
    store = Store(root / "gateway.sqlite", cfg)
    bot = OneBot(cfg)
    gateway = Gateway(cfg, store, bot, root)
    gateway.stickers = {c: load_stickers(a.pack) for c, a in cfg.agents.items()}
    app = web.Application()
    app.router.add_get("/worker/{code}", gateway.connection)
    runner = web.AppRunner(app)
    await runner.setup()
    cfg.socket.unlink(missing_ok=True)
    await web.UnixSite(runner, str(cfg.socket)).start()
    os.chmod(cfg.socket, 0o660)
    notify = os.environ.get("NOTIFY_SOCKET")
    if notify:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(
                b"READY=1",
                notify.replace("@", "\0", 1) if notify.startswith("@") else notify,
            )
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    tasks = [
        asyncio.create_task(c)
        for c in (
            bot.listen(gateway.receive),
            gateway.ingest(),
            gateway.track_group_size(),
            stop.wait(),
        )
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for ws in list(gateway.online.values()):
            await ws.close()
        await runner.cleanup()
        store.db.close()


def main():
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
