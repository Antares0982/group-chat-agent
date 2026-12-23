import asyncio
import base64
import contextlib
import hashlib
import io
import logging
import json
import aiohttp
from PIL import Image
from image_assets import image_format
from .compression import compress_bytes
from .napcat import ImageLinkRejected

LOG = logging.getLogger(__name__)


def image_preview(data):
    with Image.open(io.BytesIO(data)) as picture:
        animated = getattr(picture, "n_frames", 1) > 1
        if animated:
            picture.seek(0)
            preview = io.BytesIO()
            picture.convert("RGBA").save(preview, format="PNG")
            data = preview.getvalue()
    data, format, _, _ = compress_bytes(data)
    return {
        "type": "image",
        "mimeType": "image/" + format.lower(),
        "data": base64.b64encode(data).decode(),
    }, animated


class Media:
    def __init__(self, root, store, bot, url, read_forward=None):
        self.root = root
        self.root.mkdir(exist_ok=True)
        self.db = store.db
        self.bot = bot
        self.url = url
        self.read_forward = read_forward
        self._locks = {}

    @contextlib.asynccontextmanager
    async def _lock(self, key):
        entry = self._locks.get(key)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._locks[key] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._locks.pop(key, None)

    async def classify(self, digest, preview):
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=70)
        ) as client:
            async with client.post(
                self.url,
                json={"image": f"data:{preview['mimeType']};base64,{preview['data']}"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ValueError(f"Moderation HTTP {response.status}")
                raw = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise ValueError("Moderation response too large")
                try:
                    result = json.loads(raw)
                except (ValueError, RecursionError):
                    raise ValueError("Invalid moderation result") from None
        categories = result.get("categories") if isinstance(result, dict) else None
        if (
            not isinstance(categories, dict)
            or set(categories) != {"self-harm", "sexual", "violence"}
            or any(type(value) is not bool for value in categories.values())
            or type(result.get("flagged")) is not bool
            or result["flagged"] != any(categories.values())
        ):
            raise ValueError("Invalid moderation result")
        flagged = categories["sexual"] or categories["self-harm"]
        if result["flagged"]:
            LOG.warning(
                "Moderation flagged digest=%s categories=%s",
                digest,
                ",".join(sorted(key for key, value in categories.items() if value)),
            )
        return flagged

    def identity(self, file, kind):
        return hashlib.sha256((kind + "\0" + file).encode()).hexdigest()

    async def receive(self, file, kind, identifier, *, fallback_url=None):
        async with self._lock(identifier):
            item = self.db.execute(
                "SELECT * FROM media WHERE id=?", (identifier,)
            ).fetchone()
            if item and item["blocked"]:
                return True
            cached = self.root / item["path"] if item and item["path"] else None
            if cached and cached.is_file():
                reviewed = self.db.execute(
                    "SELECT blocked FROM reviews WHERE endpoint=? AND digest=?",
                    (self.url, item["digest"]),
                ).fetchone()
                if kind != "image" or reviewed:
                    return bool(reviewed and reviewed[0])
                data = cached.read_bytes()
            else:
                data = (
                    await self.bot.image(file, fallback_url=fallback_url)
                    if fallback_url
                    else await self.bot.image(file)
                )
            image_format(data)
            if kind == "image":
                preview, _ = await asyncio.to_thread(image_preview, data)
                digest = hashlib.sha256(base64.b64decode(preview["data"])).hexdigest()
                existing = self.db.execute(
                    "SELECT blocked FROM reviews WHERE endpoint=? AND digest=?",
                    (self.url, digest),
                ).fetchone()
                blocked = (
                    bool(existing[0])
                    if existing
                    else await self.classify(digest, preview)
                )
                with self.db:
                    self.db.execute(
                        "INSERT OR REPLACE INTO reviews VALUES(?,?,?)",
                        (self.url, digest, int(blocked)),
                    )
            else:
                digest = hashlib.sha256(data).hexdigest()
                blocked = False
            filename = identifier if not blocked else None
            if filename:
                (self.root / filename).write_bytes(data)
            else:
                (self.root / identifier).unlink(missing_ok=True)
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO media VALUES(?,?,?,?,?)",
                    (identifier, digest, filename, kind, int(blocked)),
                )
            return blocked

    def quarantine(self, ids):
        with self.db:
            for mid in ids:
                self.db.execute(
                    "INSERT INTO media(id,kind,blocked) VALUES(?,'image',1) ON CONFLICT(id) DO UPDATE SET blocked=1,path=NULL",
                    (mid,),
                )
                (self.root / mid).unlink(missing_ok=True)
                self.db.execute(
                    "UPDATE events SET system=1,body=json_object('id',mid,'content',json_array('[不可见消息]')) WHERE seq IN (SELECT seq FROM event_media WHERE id=?)",
                    (mid,),
                )
                self.db.execute(
                    "UPDATE audience SET used=1,priority=0 WHERE seq IN (SELECT seq FROM event_media WHERE id=?)",
                    (mid,),
                )

    async def read(self, code, mid):
        def visible():
            return self.db.execute(
                "SELECT m.path FROM media m JOIN event_media v ON m.id=v.id JOIN audience a USING(seq) JOIN events e USING(seq) WHERE m.id=? AND a.code=? AND m.blocked=0 AND e.system=0 LIMIT 1",
                (mid, code),
            ).fetchone()

        def visible_forward():
            return self.db.execute(
                "SELECT fm.seq, fm.file, fm.url, fm.kind FROM forward_media fm JOIN audience a USING(seq) JOIN events e USING(seq) WHERE fm.id=? AND a.code=? AND e.system=0 ORDER BY fm.seq DESC LIMIT 1",
                (mid, code),
            ).fetchone()

        row = visible()
        if row and row[0]:
            data = await asyncio.to_thread((self.root / row[0]).read_bytes)
            pending = self.db.execute(
                "SELECT digest FROM legacy_media_checks WHERE id=?", (mid,)
            ).fetchone()
            if pending:
                preview, _ = await asyncio.to_thread(image_preview, data)
                actual = hashlib.sha256(base64.b64decode(preview["data"])).hexdigest()
                verdict = self.db.execute(
                    "SELECT blocked FROM reviews WHERE endpoint=? AND digest=?",
                    (self.url, actual),
                ).fetchone()
                if actual != pending[0] or not verdict or verdict[0]:
                    self.quarantine([mid])
                    raise ValueError(
                        "Archived bytes do not match their moderation receipt"
                    )
                with self.db:
                    self.db.execute(
                        "DELETE FROM legacy_media_checks WHERE id=?", (mid,)
                    )
            if not visible():
                raise ValueError("Image quarantined")
            return data

        fwd = visible_forward()
        if not fwd:
            raise ValueError("Image unavailable")
        try:
            blocked = await self.receive(
                fwd["file"], fwd["kind"], mid, fallback_url=fwd["url"]
            )
        except ImageLinkRejected:
            # One re-expansion refreshes the signed URLs of sibling images too.
            # Resolve the same visible media ID again, never a positional match.
            async with self._lock(("forward", fwd["seq"])):
                fresh = visible_forward()
                if self.read_forward and fresh and fresh["url"] == fwd["url"]:
                    sources = self.db.execute(
                        "SELECT id FROM event_forwards WHERE seq=?", (fwd["seq"],)
                    ).fetchall()
                    for source in sources:
                        with contextlib.suppress(ValueError, RuntimeError, OSError):
                            await self.read_forward(code, source["id"])
                        fresh = visible_forward()
                        if not fresh or fresh["url"] != fwd["url"]:
                            break
            if not fresh:
                raise ValueError("Image unavailable") from None
            url = fresh["url"] if fresh["url"] != fwd["url"] else None
            blocked = await self.receive(
                fresh["file"], fresh["kind"], mid, fallback_url=url
            )
        if blocked:
            raise ValueError("图片未通过内容审核")
        if not visible_forward():
            raise ValueError("Image unavailable")
        item = self.db.execute(
            "SELECT path FROM media WHERE id=? AND blocked=0", (mid,)
        ).fetchone()
        if not item or not item[0]:
            raise ValueError("Image unavailable")
        return await asyncio.to_thread((self.root / item[0]).read_bytes)
