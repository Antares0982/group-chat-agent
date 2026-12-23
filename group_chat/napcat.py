import asyncio
import base64
import ipaddress
import json
import logging
import socket
import uuid
from typing import cast
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from .config import credential

LOG = logging.getLogger(__name__)

IMAGE_LIMIT = 10 * 1024 * 1024
QQ_IMAGE_URLS = ("https://multimedia.nt.qq.com.cn/", "https://multimedia.nt.qq.com/")


class ImageLinkRejected(ValueError):
    """QQ may have expired the download key in a stored forward."""


class PublicResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET) -> list[ResolveResult]:
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        if any(not ipaddress.ip_address(record[4][0]).is_global for record in records):
            raise ValueError("Image URL resolves to a non-public address")
        return [
            {
                "hostname": host,
                "host": cast(str, record[4][0]),
                "port": port,
                "family": record[0],
                "proto": record[2],
                "flags": socket.AI_NUMERICHOST,
            }
            for record in records
        ]

    async def close(self):
        pass


def image_suffix(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("Unsupported image encoding")


def checked_image(data):
    if not data or len(data) > IMAGE_LIMIT:
        raise ValueError("Image exceeds 10 MiB or is empty")
    image_suffix(data)
    return data


class OneBot:
    def __init__(self, settings):
        self.settings = settings
        self.ws = None
        self.connected = asyncio.Event()
        self.pending = {}
        # asyncio.Lock queues waiters FIFO, including concurrent workers and notices.
        self._send_queue = asyncio.Lock()
        self._next_send = 0.0

    async def call(self, action, params, *, before_send=None):
        if action not in {"send_group_msg", "send_msg", "send_private_msg"}:
            return await self._request(action, params)
        async with self._send_queue:
            loop = asyncio.get_running_loop()
            delay = self._next_send - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            if before_send is not None:
                before_send()
            try:
                return await self._request(action, params)
            finally:
                self._next_send = loop.time() + 1.0

    async def _request(self, action, params):
        ws = self.ws
        if ws is None or ws.closed:
            raise ConnectionError("NapCat disconnected")
        echo = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[echo] = future
        try:
            await ws.send_json({"action": action, "params": params, "echo": echo})
            response = await asyncio.wait_for(future, 30)
            if response.get("status") != "ok" or response.get("retcode") != 0:
                raise RuntimeError("NapCat action failed")
            return response.get("data") or {}
        finally:
            self.pending.pop(echo, None)

    async def _download_image_url(self, url):
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.port not in (None, 443)
        ):
            raise ValueError("NapCat did not provide downloadable image bytes")
        try:
            address = ipaddress.ip_address(parts.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError("Non-public image URL")
        connector = aiohttp.TCPConnector(resolver=PublicResolver())
        async with (
            aiohttp.ClientSession(
                connector=connector,
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as client,
            client.get(url, allow_redirects=False) as response,
        ):
            if response.status in (400, 401, 403) and url.startswith(QQ_IMAGE_URLS):
                raise ImageLinkRejected("QQ image link rejected")
            if response.status != 200:
                raise ValueError("Image download failed")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > IMAGE_LIMIT:
                    raise ValueError("Image exceeds 10 MiB")
            return bytes(data)

    async def image(self, file, *, fallback_url=None):
        # Forwarded filenames may be absent from NapCat's cache. Use the QQ
        # download link first instead of waiting out get_image's 30s timeout.
        if file and fallback_url and fallback_url.startswith(QQ_IMAGE_URLS):
            try:
                return checked_image(await self._download_image_url(fallback_url))
            except ImageLinkRejected:
                raise
            except (ValueError, aiohttp.ClientError, TimeoutError):
                fallback_url = None
        if file:
            try:
                result = await self.call("get_image", {"file": file})
                encoded = result.get("base64")
                if encoded:
                    if (
                        not isinstance(encoded, str)
                        or len(encoded) > (IMAGE_LIMIT + 2) // 3 * 4
                    ):
                        raise ValueError("Image exceeds 10 MiB")
                    return checked_image(base64.b64decode(encoded, validate=True))
                return checked_image(
                    await self._download_image_url(result.get("url", ""))
                )
            except (
                RuntimeError,
                ValueError,
                aiohttp.ClientError,
                TimeoutError,
                ConnectionError,
            ):
                if not fallback_url:
                    raise
        if not fallback_url:
            raise ValueError("NapCat did not provide downloadable image bytes")
        return checked_image(await self._download_image_url(fallback_url))

    async def forward(self, raw_id):
        try:
            result = await self.call("get_forward_msg", {"message_id": str(raw_id)})
        except RuntimeError:
            result = await self.call("get_forward_msg", {"id": str(raw_id)})
        messages = result.get("messages") if isinstance(result, dict) else None
        if isinstance(messages, list):
            return messages
        raise ValueError("Forward message unavailable")

    async def listen(self, receive):
        token = credential("napcat").read_text().strip()
        async with aiohttp.ClientSession(trust_env=False) as client:
            while True:
                try:
                    async with client.ws_connect(
                        self.settings.napcat,
                        params={"access_token": token} if token else {},
                        heartbeat=30,
                        max_msg_size=16 * 1024 * 1024,
                    ) as ws:
                        self.ws = ws
                        self.connected.set()
                        LOG.info("NapCat connected")
                        async for frame in ws:
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                event = json.loads(frame.data)
                            except ValueError:
                                continue
                            if not isinstance(event, dict):
                                continue
                            echo = event.get("echo")
                            if isinstance(echo, str) and echo in self.pending:
                                future = self.pending[echo]
                                if not future.done():
                                    future.set_result(event)
                            else:
                                receive(event)
                except (aiohttp.ClientError, OSError, TimeoutError):
                    LOG.warning("NapCat connection lost")
                finally:
                    self.connected.clear()
                    self.ws = None
                    for future in list(self.pending.values()):
                        if not future.done():
                            future.set_exception(ConnectionError("NapCat disconnected"))
                await asyncio.sleep(3)
