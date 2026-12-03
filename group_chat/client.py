import asyncio
import json
import uuid
import aiohttp


class Client:
    def __init__(self, sock, code):
        self.sock, self.code = sock, code
        self.pending = {}
        self.commands = asyncio.Queue()

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=str(self.sock)), trust_env=False
        )
        try:
            self.ws = await self.session.ws_connect(
                "http://localhost/worker/" + self.code,
                max_msg_size=48 * 1024**2,
                heartbeat=20,
            )
        except BaseException:
            await self.session.close()
            raise
        self.reader = asyncio.create_task(self.read())
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()
        await self.session.close()
        await asyncio.gather(self.reader, return_exceptions=True)

    async def read(self):
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                obj = json.loads(msg.data)
                if "command" in obj:
                    self.commands.put_nowait(obj["command"])
                    continue
                future = self.pending.get(obj["id"])
                if future is not None and not future.done():
                    if "error" in obj:
                        future.set_exception(ValueError(obj["error"]))
                    else:
                        future.set_result(obj["result"])
        finally:
            for f in self.pending.values():
                if not f.done():
                    f.set_exception(ConnectionError("Gateway disconnected"))

    async def call(self, action, **params):
        seq = uuid.uuid4().hex
        f = self.pending[seq] = asyncio.get_running_loop().create_future()
        try:
            await self.ws.send_json(dict(id=seq, action=action, params=params))
            try:
                return await asyncio.wait_for(f, 90)
            except ValueError as exc:
                if action == "send":
                    raise RuntimeError("QQ delivery failed or outcome unknown") from exc
                raise
        finally:
            self.pending.pop(seq, None)
