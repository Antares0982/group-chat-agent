"""The gateway is the only writer. Delivery rows double as per-agent visibility grants."""

import json
import logging
import random
import sqlite3
import time
import uuid

LOG = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, mid TEXT UNIQUE NOT NULL, body TEXT NOT NULL, received REAL NOT NULL, human INTEGER NOT NULL, epoch INTEGER NOT NULL, system INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audience(code TEXT,seq INTEGER REFERENCES events,priority INTEGER,sampled INTEGER DEFAULT 0,used INTEGER DEFAULT 0, batch TEXT,PRIMARY KEY(code,seq));
CREATE INDEX IF NOT EXISTS candidates ON audience(code,used,batch,seq);
CREATE TABLE IF NOT EXISTS cadence(code TEXT PRIMARY KEY, last REAL DEFAULT 0, last_arrival REAL DEFAULT 0, segment INTEGER DEFAULT 0, silences INTEGER DEFAULT 0, until REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS turns(id TEXT PRIMARY KEY,code TEXT NOT NULL,status TEXT NOT NULL,epoch INTEGER,segment INTEGER,priority INTEGER,caused_by_ai INTEGER, visible INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS chain(singleton INTEGER PRIMARY KEY CHECK(singleton=1),epoch INTEGER,hops INTEGER);
INSERT OR IGNORE INTO chain VALUES(1,0,0);
CREATE TABLE IF NOT EXISTS sends(op TEXT PRIMARY KEY,code TEXT NOT NULL,status TEXT NOT NULL,mid TEXT);
CREATE TABLE IF NOT EXISTS counted_messages(mid TEXT PRIMARY KEY, proactive_agent TEXT) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proactive_messages ON counted_messages(proactive_agent) WHERE proactive_agent IS NOT NULL;
CREATE TABLE IF NOT EXISTS user_messages(mid TEXT PRIMARY KEY, uid TEXT NOT NULL, direct INTEGER NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS user_messages_uid ON user_messages(uid, direct);
CREATE TABLE IF NOT EXISTS group_size(singleton INTEGER PRIMARY KEY CHECK(singleton=1), started INTEGER NOT NULL, members INTEGER, next_check REAL NOT NULL DEFAULT 0);
INSERT OR IGNORE INTO group_size(singleton,started) VALUES(1,unixepoch());
CREATE TABLE IF NOT EXISTS commands(code TEXT,seq INTEGER,command TEXT,PRIMARY KEY(code,seq));
CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY,digest TEXT,path TEXT,kind TEXT,blocked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS reviews(endpoint TEXT,digest TEXT,blocked INTEGER,PRIMARY KEY(endpoint,digest));
CREATE TABLE IF NOT EXISTS legacy_media_checks(id TEXT PRIMARY KEY,digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_media(seq INTEGER,id TEXT,PRIMARY KEY(seq,id));
CREATE TABLE IF NOT EXISTS forwards(id TEXT PRIMARY KEY,raw_id TEXT,inline TEXT);
CREATE TABLE IF NOT EXISTS event_forwards(seq INTEGER,id TEXT,PRIMARY KEY(seq,id));
CREATE TABLE IF NOT EXISTS forward_media(id TEXT,seq INTEGER,file TEXT,url TEXT,kind TEXT,PRIMARY KEY(id,seq));
"""


def encode(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path, cfg):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.cfg = cfg
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO cadence(code) VALUES(?)",
                [(c,) for c in cfg.agents],
            )
        for c in cfg.agents:
            self.disconnect(c)

    def disconnect(self, code):
        with self.db:
            for t in self.db.execute(
                "SELECT id,status FROM turns WHERE code=? AND status IN ('prepared','submitted')",
                (code,),
            ).fetchall():
                if t["status"] == "prepared":
                    self.db.execute(
                        "UPDATE audience SET batch=NULL WHERE batch=?", (t["id"],)
                    )
                self.db.execute(
                    "UPDATE turns SET status=? WHERE id=?",
                    ("abandoned" if t["status"] == "prepared" else "unknown", t["id"]),
                )
            self.db.execute("DELETE FROM commands WHERE code=?", (code,))

    def event(self, mid):
        return self.db.execute(
            "SELECT * FROM events WHERE mid=?", (str(mid),)
        ).fetchone()

    def visible(self, code, mid):
        return self.db.execute(
            "SELECT e.* FROM events e JOIN audience a USING(seq) WHERE a.code=? AND e.mid=? AND e.system=0",
            (code, str(mid)),
        ).fetchone()

    def visible_forward(self, code, fid):
        return self.db.execute(
            "SELECT f.id,f.raw_id,f.inline,e.seq FROM forwards f JOIN event_forwards ef ON f.id=ef.id JOIN audience a ON a.seq=ef.seq JOIN events e ON e.seq=ef.seq WHERE f.id=? AND a.code=? AND e.system=0 ORDER BY e.seq DESC LIMIT 1",
            (str(fid), code),
        ).fetchone()

    def count_received(self, mid, reported_at=None):
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO counted_messages(mid)
                   SELECT ? FROM group_size WHERE (? IS NULL OR ? >= started)
                   AND NOT EXISTS (SELECT 1 FROM events WHERE mid=?)""",
                (str(mid), reported_at, reported_at, str(mid)),
            )

    def sample_probability(self, code):
        agent = self.cfg.agents[code]
        if agent.fixed_probability is not None:
            return agent.fixed_probability
        members = self.db.execute("SELECT members FROM group_size").fetchone()[0]
        if not members:
            return 1.0
        total = self.db.execute("SELECT count(*) FROM counted_messages").fetchone()[0]
        if total < 2 * members:
            return 1.0
        active = self.db.execute(
            "SELECT count(*) FROM counted_messages WHERE proactive_agent=?", (code,)
        ).fetchone()[0]
        effective = members + len(self.cfg.agents) - 1
        if active * effective <= agent.freq * total:
            return 1.0
        return agent.freq * total / (active * effective)

    def user_throttled(self, uid, *, countable=False, direct=False):
        uid = str(uid)
        if self.cfg.admin and uid == self.cfg.admin:
            return False
        total, hits = self.db.execute(
            "SELECT count(*), COALESCE(sum(direct), 0) FROM user_messages WHERE uid=?",
            (uid,),
        ).fetchone()
        if countable:
            total += 1
            hits += int(bool(direct))
        if total < self.cfg.direct_trigger_warmup:
            return False
        return hits >= self.cfg.direct_trigger_ratio * total

    def record(
        self,
        body,
        audience,
        *,
        human,
        can_reset=False,
        epoch=None,
        system=False,
        received=None,
        receipt=None,
        countable=False,
        forwards=(),
        user_message=None,
    ):
        now = time.time() if received is None else received
        with self.db:
            if self.event(body["id"]):
                return None
            if human and can_reset:
                self.db.execute("UPDATE chain SET epoch=epoch+1,hops=0")
            if epoch is None:
                epoch = self.db.execute("SELECT epoch FROM chain").fetchone()[0]
            seq = self.db.execute(
                "INSERT INTO events(mid,body,received,human,epoch,system) VALUES(?,?,?,?,?,?)",
                (body["id"], encode(body), now, human, epoch, system),
            ).lastrowid
            if user_message is not None:
                uid, direct = user_message
                self.db.execute(
                    "INSERT OR IGNORE INTO user_messages(mid,uid,direct) VALUES(?,?,?)",
                    (body["id"], str(uid), int(bool(direct))),
                )
            for fid, raw_id, inline in forwards:
                self.db.execute(
                    """INSERT INTO forwards(id,raw_id,inline) VALUES(?,?,?)
                       ON CONFLICT(id) DO UPDATE SET
                         raw_id=COALESCE(excluded.raw_id, raw_id),
                         inline=COALESCE(excluded.inline, inline)""",
                    (fid, raw_id, inline),
                )
            for item in body.get("content", []):
                if isinstance(item, dict) and "media" in item:
                    self.db.execute(
                        "INSERT OR IGNORE INTO event_media VALUES(?,?)",
                        (seq, item["media"]),
                    )
                if isinstance(item, dict) and "forward" in item:
                    self.db.execute(
                        "INSERT OR IGNORE INTO event_forwards VALUES(?,?)",
                        (seq, item["forward"]),
                    )
            for code, p in audience.items():
                self.db.execute(
                    "INSERT INTO audience(code,seq,priority) VALUES(?,?,?)",
                    (code, seq, p),
                )
                if p > 0:
                    self.db.execute(
                        "UPDATE cadence SET segment=segment+(?-last_arrival>?),silences=CASE WHEN ?-last_arrival>? THEN 0 ELSE silences END,until=CASE WHEN ?-last_arrival>? THEN 0 ELSE until END,last_arrival=? WHERE code=?",
                        (
                            now,
                            self.cfg.gap,
                            now,
                            self.cfg.gap,
                            now,
                            self.cfg.gap,
                            now,
                            code,
                        ),
                    )
                self.db.execute(
                    "UPDATE audience SET used=1 WHERE code=? AND seq IN (SELECT seq FROM audience WHERE code=? AND used=0 AND batch IS NULL AND priority<=1 ORDER BY seq DESC LIMIT -1 OFFSET ?)",
                    (code, code, self.cfg.limit),
                )
            if receipt:
                op, batch = receipt
                # An account echo may already have arrived. The receipt supplies the
                # real turn and knows which text was only a generated sender label.
                if countable:
                    self.db.execute(
                        """INSERT INTO counted_messages(mid,proactive_agent)
                           SELECT ?, CASE WHEN priority=1 THEN code END FROM turns WHERE id=?
                           ON CONFLICT(mid) DO UPDATE SET proactive_agent=excluded.proactive_agent""",
                        (body["id"], batch),
                    )
                else:
                    self.db.execute(
                        "DELETE FROM counted_messages WHERE mid=?", (body["id"],)
                    )
                self.db.execute(
                    "UPDATE sends SET status='sent',mid=? WHERE op=?", (body["id"], op)
                )
                self.db.execute("UPDATE turns SET visible=1 WHERE id=?", (batch,))
            return seq

    def project(self, code, row, batch_ids=()):
        body = json.loads(row["body"])
        if body.get("reply"):
            mid = body["reply"]
            quoted = self.visible(code, mid)
            if not quoted:
                body["reply"] = {"id": mid, "unavailable": True}
            elif mid in batch_ids:
                body["reply"] = {"id": mid}
            else:
                other = json.loads(quoted["body"])
                other.pop("reply", None)
                body["reply"] = other
        return body

    def feedback(self, code, visible, now):
        count = (
            0
            if visible
            else self.db.execute(
                "SELECT silences FROM cadence WHERE code=?", (code,)
            ).fetchone()[0]
            + 1
        )
        delay = min(300, 60 * 2 ** min(3, count - 2)) if count >= 2 else 0
        self.db.execute(
            "UPDATE cadence SET silences=?,until=? WHERE code=?",
            (count, now + delay if delay else 0, code),
        )

    def claim(self, code, now=None, *, has_inflight=None):
        now = time.time() if now is None else now
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM turns WHERE code=? AND status IN ('prepared','submitted')",
                (code,),
            ).fetchone():
                return None
            state = self.db.execute(
                "SELECT * FROM cadence WHERE code=?", (code,)
            ).fetchone()
            rows = self.db.execute(
                "SELECT e.*,a.priority,a.sampled FROM audience a JOIN events e USING(seq) WHERE code=? AND used=0 AND batch IS NULL AND (priority>0 OR received>=?) ORDER BY seq",
                (code, now - 14 * 86400),
            ).fetchall()
            fresh = [r for r in rows if r["priority"] and not r["sampled"]]
            if not fresh:
                return None
            priority = max(r["priority"] for r in rows)
            deadline = min(
                r["received"] + (1 if r["priority"] > 1 else 15) for r in fresh
            )
            if priority < 2:
                deadline = max(
                    deadline, state["last"] + self.cfg.interval, state["until"]
                )
            if now < deadline:
                return None
            if has_inflight and has_inflight(deadline):
                return None
            if priority < 2 and random.random() >= self.sample_probability(code):
                self.db.execute(
                    "UPDATE audience SET sampled=1 WHERE code=? AND used=0 AND batch IS NULL AND priority>0",
                    (code,),
                )
                self.db.execute("UPDATE cadence SET last=? WHERE code=?", (now, code))
                LOG.info(
                    "ordinary sample missed agent=%s candidate_count=%d",
                    code,
                    len(rows),
                )
                return None
            epoch, hops = self.db.execute("SELECT epoch,hops FROM chain").fetchone()
            causal = [r for r in fresh if r["epoch"] == epoch]
            peer_only = not any(r["human"] for r in causal)
            if not causal or (peer_only and hops >= 3):
                self.db.execute(
                    "UPDATE audience SET sampled=1,priority=0 WHERE code=? AND used=0 AND batch IS NULL AND priority>0",
                    (code,),
                )
                LOG.info(
                    "peer trigger suppressed agent=%s epoch=%s hops=%s",
                    code,
                    epoch,
                    hops,
                )
                return None
            batch = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO turns(id,code,status,epoch,segment,priority,caused_by_ai) VALUES(?,?,'prepared',?,?,?,?)",
                (batch, code, epoch, state["segment"], priority, peer_only),
            )
            self.db.executemany(
                "UPDATE audience SET batch=? WHERE code=? AND seq=?",
                [(batch, code, r["seq"]) for r in rows],
            )
            ids = {r["mid"] for r in rows}
            return dict(
                id=batch,
                epoch=epoch,
                required=priority == 3,
                direct=priority > 1,
                messages=[self.project(code, r, ids) for r in rows],
            )

    def begin(self, code, batch):
        with self.db:
            t = self.db.execute(
                "SELECT * FROM turns WHERE id=? AND code=? AND status='prepared'",
                (batch, code),
            ).fetchone()
            if not t:
                return False
            contaminated = self.db.execute(
                "SELECT 1 FROM audience a JOIN events e USING(seq) WHERE a.batch=? AND e.system=1 LIMIT 1",
                (batch,),
            ).fetchone()
            if contaminated:
                self.db.execute(
                    "UPDATE audience SET batch=NULL WHERE batch=?", (batch,)
                )
                self.db.execute(
                    "UPDATE turns SET status='quarantined' WHERE id=?", (batch,)
                )
                return False
            if (
                t["caused_by_ai"]
                and not self.db.execute(
                    "UPDATE chain SET hops=hops+1 WHERE epoch=? AND hops<3",
                    (t["epoch"],),
                ).rowcount
            ):
                LOG.info(
                    "peer trigger suppressed at submit agent=%s epoch=%s",
                    code,
                    t["epoch"],
                )
                self.db.execute(
                    "UPDATE audience SET sampled=1,priority=0,batch=NULL WHERE batch=?",
                    (batch,),
                )
                self.db.execute(
                    "UPDATE turns SET status='suppressed' WHERE id=?", (batch,)
                )
                return False
            self.db.execute("UPDATE turns SET status='submitted' WHERE id=?", (batch,))
            self.db.execute("UPDATE audience SET used=1 WHERE batch=?", (batch,))
            if t["priority"] == 1:
                self.db.execute(
                    "UPDATE cadence SET last=? WHERE code=?", (time.time(), code)
                )
            return True

    def turn(self, code, batch):
        t = self.db.execute(
            "SELECT * FROM turns WHERE code=? AND id=? AND status='submitted'",
            (code, batch),
        ).fetchone()
        if not t:
            raise ValueError("Turn is no longer active")
        return t

    def finish(self, code, batch, status):
        if status not in {"completed", "failed", "canceled"}:
            raise ValueError("Invalid turn result")
        with self.db:
            t = self.turn(code, batch)
            self.db.execute("UPDATE turns SET status=? WHERE id=?", (status, batch))
            segment = self.db.execute(
                "SELECT segment FROM cadence WHERE code=?", (code,)
            ).fetchone()[0]
            if (
                status == "completed"
                and segment == t["segment"]
                and (t["visible"] or t["priority"] == 1)
            ):
                self.feedback(code, bool(t["visible"]), time.time())

    def cancel(self, code, cutoff):
        with self.db:
            self.db.execute(
                "UPDATE turns SET status='canceled' WHERE code=? AND status IN ('prepared','submitted')",
                (code,),
            )
            self.db.execute(
                "UPDATE audience SET used=1 WHERE code=? AND seq<=?", (code, cutoff)
            )
            self.db.execute(
                "UPDATE cadence SET silences=0,until=0 WHERE code=?", (code,)
            )
