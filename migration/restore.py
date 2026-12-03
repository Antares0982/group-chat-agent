"""Rehearse or stage migration into a fresh directory; never change the input archive."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from group_chat.config import Config
from group_chat.media import image_preview
from group_chat.store import Store, encode
from group_chat.worker import State


def verify(root, manifest):
    for name, expected in manifest["files"].items():
        path = root / name
        if isinstance(expected, dict):
            if not path.is_symlink() or os.readlink(path) != expected["symlink"]:
                raise ValueError("Symlink verification failed")
        else:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError("Archive checksum failed")


def restore(source, target, cfg, reviewed_stage=None):
    os.umask(0o077)
    manifest = json.loads((source / "manifest.json").read_text())
    if manifest["group"] != cfg.group:
        raise ValueError("Archive group mismatch")
    verify(source, manifest)
    # Results from a rehearsal can be reused for bit-identical originals. The
    # legacy verdict still has to match the currently configured endpoint.
    cached = {}
    if reviewed_stage:
        db_path = reviewed_stage / "group-chat-gateway" / "gateway.sqlite"
        with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True) as warm:
            for digest, path in warm.execute(
                "SELECT digest,path FROM media WHERE kind='image' AND blocked=0 AND path IS NOT NULL"
            ):
                original = reviewed_stage / "group-chat-gateway" / "media" / path
                if original.is_file():
                    with original.open("rb") as stream:
                        cached[hashlib.file_digest(stream, "sha256").hexdigest()] = (
                            digest
                        )
    target.mkdir(mode=0o700)
    gw = target / "group-chat-gateway"
    gw.mkdir()
    media = gw / "media"
    media.mkdir()
    store = Store(gw / "gateway.sqlite", cfg)
    records = {}
    grants = {}
    legacy = {}
    identities = set()
    blocked = set()
    filemap = {}
    for code, dbname in [("gpt", "sessions.sqlite"), ("gemini", "groups.sqlite")]:
        db = sqlite3.connect(
            (source / code / dbname).resolve().as_uri() + "?mode=ro", uri=True
        )
        db.row_factory = sqlite3.Row
        legacy[code] = db
        for r in db.execute("SELECT id FROM moderation_messages WHERE flagged=1"):
            blocked.add(r[0].split(":", 2)[-1])
        for r in db.execute(
            "SELECT id,body,message,own,created FROM group_messages ORDER BY sequence"
        ):
            b = json.loads(r["body"])
            mid = str(b["message_id"])
            # The old serializer rendered native mentions as text. Recover their
            # type from original segments, never by rewriting human text.
            original = json.loads(r["message"]) if r["message"] else {}
            for i, part in enumerate(original.get("parts", [])):
                if i < len(b["content"]) and len(part) == 2 and part[0] == "at":
                    b["content"][i] = {"at": str(part[1])}
            grants.setdefault(mid, set()).add(code)
            if r["own"]:
                identities.update([str(b["sender_id"]), str(b["sender_name"])])
            if mid not in records or r["own"]:
                records[mid] = (code, b, r["own"], r["created"])
        for r in db.execute("SELECT * FROM received_images"):
            kind = r["kind"]
            uid = (
                "legacy-" + hashlib.sha256((code + "\0" + r["id"]).encode()).hexdigest()
            )
            filemap[code, r["id"]] = uid
            path = None
            digest = None
            flagged = db.execute(
                "SELECT max(blocked) FROM moderation_images WHERE id=?", (r["id"],)
            ).fetchone()
            bad = bool(flagged[0])
            if r["path"] and not bad:
                work = (source / code / "work").resolve()
                candidate = (work / r["path"]).resolve()
                if candidate.is_relative_to(work) and candidate.is_file():
                    if kind in ("image", "unknown"):
                        checksum = manifest["files"].get(
                            str(candidate.relative_to(source.resolve()))
                        )
                        digest = cached.get(checksum)
                        if not digest:
                            preview, _ = image_preview(candidate.read_bytes())
                            digest = hashlib.sha256(
                                base64.b64decode(preview["data"])
                            ).hexdigest()
                        ok = db.execute(
                            "SELECT 1 FROM moderation_results WHERE url=? AND digest=? AND flagged=0",
                            (cfg.moderation, digest),
                        ).fetchone()
                        if not ok:
                            candidate = None
                    if candidate:
                        path = uid
                        shutil.copyfile(candidate, media / uid)
            with store.db:
                store.db.execute(
                    "INSERT OR REPLACE INTO media VALUES(?,?,?,?,?)",
                    (uid, digest, path, kind, int(bad)),
                )
        with store.db:
            for review in db.execute(
                "SELECT url,digest,flagged FROM moderation_results"
            ):
                store.db.execute(
                    "INSERT INTO reviews VALUES(?,?,?) ON CONFLICT(endpoint,digest) DO UPDATE SET blocked=max(blocked,excluded.blocked)",
                    tuple(review),
                )

    def scrub(text, code):
        for identity in sorted(identities, key=len, reverse=True):
            if identity:
                text = text.replace(identity, cfg.agents[code].name)
        return text

    for mid, (code, b, own, created) in sorted(
        records.items(), key=lambda item: item[1][3]
    ):
        content = []
        for part in b.get("content", []):
            if isinstance(part, str):
                content.append(part)
            elif "at" in part:
                u = str(part["at"])
                if u in identities:
                    content.append(
                        {
                            "mention": {
                                "kind": "agent",
                                "code": code,
                                "name": cfg.agents[code].name,
                            }
                        }
                    )
                elif u == "all":
                    content.append({"at_all": True})
                else:
                    content.append({"mention": {"kind": "user", "id": u}})
            else:
                for k, kind in [("image_id", "image"), ("sticker_id", "sticker")]:
                    if k in part and (code, part[k]) in filemap:
                        uid = filemap[code, part[k]]
                        content.append({"kind": kind, "media": uid})
                        if store.db.execute(
                            "SELECT blocked FROM media WHERE id=?", (uid,)
                        ).fetchone()[0]:
                            blocked.add(mid)
        sender = (
            {"kind": "agent", "code": code, "name": cfg.agents[code].name}
            if own
            else {"kind": "user", "id": b["sender_id"], "name": b["sender_name"]}
        )
        body = {"id": mid, "time": b.get("time"), "sender": sender, "content": content}
        quote = b.get("quote")
        if quote and quote.get("message_id"):
            body["reply"] = str(quote["message_id"])
        hidden = mid in blocked
        store.record(
            {"id": mid, "content": ["[不可见消息]"]} if hidden else body,
            {} if hidden else dict.fromkeys(grants[mid], 0),
            human=not own,
            system=hidden,
            received=created,
        )
    with store.db:
        store.db.execute("UPDATE audience SET used=1")
    workroot = target / "work" / cfg.group
    workroot.mkdir(parents=True)
    for code in cfg.agents:
        root = target / ("group-chat-" + code)
        root.mkdir()
        state = State(root)
        if code not in legacy:
            (workroot / code).mkdir()
            state.db.close()
            continue
        db = legacy[code]
        shutil.copytree(source / code / "work", workroot / code, symlinks=True)
        with state.db:
            for text, day in db.execute("SELECT text,date FROM group_profiles"):
                state.db.execute(
                    "INSERT OR IGNORE INTO memory VALUES(?,?)", (scrub(text, code), day)
                )
            for (path,) in db.execute(
                "SELECT path FROM generated_images ORDER BY sequence"
            ):
                state.db.execute(
                    "INSERT OR IGNORE INTO images(path) VALUES(?)", (path,)
                )
            for path, digest in db.execute(
                "SELECT path,digest FROM image_deliveries WHERE status IN ('sent','unknown','sending')"
            ):
                state.db.execute(
                    "INSERT OR IGNORE INTO sent VALUES(?,?)", (digest, path)
                )
        if code == "gpt":
            row = db.execute("SELECT prompt FROM group_prompts").fetchone()
            if row:
                state.put("prompt", scrub(row[0], code))
            row = db.execute("SELECT model FROM models").fetchone()
            if row:
                state.put("model", row[0])
        row = db.execute("SELECT summary FROM group_handoffs").fetchone()
        hist = store.db.execute(
            "SELECT body FROM events e JOIN audience a USING(seq) WHERE a.code=? AND system=0 ORDER BY seq DESC LIMIT 30",
            (code,),
        ).fetchall()
        tail = [json.loads(r[0]) for r in reversed(hist)]
        state.put(
            "handoff",
            encode({"既有交接": scrub(row[0], code) if row else "", "近期记录": tail}),
        )
        day = db.execute("SELECT day FROM group_profile_runs").fetchone()
        if day:
            state.put("daily_done", day[0])
        state.db.close()
        db.close()
    print(
        "runtime events",
        store.db.execute("SELECT count(*) FROM events").fetchone()[0],
        "per-worker history",
        [
            (r[0], r[1])
            for r in store.db.execute(
                "SELECT code,count(*) FROM audience GROUP BY code"
            )
        ],
        flush=True,
    )
    store.db.close()
    (target / "READY").write_text(
        hashlib.sha256((source / "manifest.json").read_bytes()).hexdigest() + "\n"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("target", type=Path)
    p.add_argument("--reviewed-stage", type=Path)
    args = p.parse_args()
    restore(args.archive, args.target, Config.load(), args.reviewed_stage)
