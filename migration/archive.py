"""Export one legacy group into a new, private directory on the source host."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from datetime import datetime, timezone


def read_db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return db


def export(path, target, selectors, *, ids=(), folders=(), media=(), digests=()):
    with read_db(path) as src, sqlite3.connect(target) as dest:
        for name, items in (
            ("threads", ids),
            ("folders", folders),
            ("media", media),
            ("digests", digests),
        ):
            src.execute(f"CREATE TEMP TABLE selected_{name}(id PRIMARY KEY)")
            src.executemany(
                f"INSERT OR IGNORE INTO selected_{name} VALUES(?)",
                ((x,) for x in items),
            )
        dest.execute("CREATE TABLE source_schema(name,type,sql)")
        schema = src.execute(
            "SELECT name,type,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        dest.executemany("INSERT INTO source_schema VALUES(?,?,?)", schema)
        counts = {}
        for name, typ, _ in schema:
            if typ != "table":
                continue
            columns = [r[1] for r in src.execute(f'PRAGMA table_info("{name}")')]
            where, args = selectors(name, set(columns))
            if where is None:
                continue
            rows = src.execute(f'SELECT * FROM "{name}" WHERE ' + where, args)
            dest.execute(
                f'CREATE TABLE "{name}"('
                + ",".join('"' + c + '"' for c in columns)
                + ")"
            )
            dest.executemany(
                f'INSERT INTO "{name}" VALUES(' + ",".join("?" for c in columns) + ")",
                rows,
            )
            counts[name] = dest.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Corrupt archive")
        return counts


def archive(group, out, codex, work, gemini):
    if not group.isdecimal():
        raise ValueError("Invalid group number")
    os.umask(0o077)
    out.mkdir(mode=0o700)
    key = "group-" + group
    native = codex / "codex"
    counts = {}
    missing = []
    with read_db(codex / "sessions.sqlite") as db:
        folder, active = db.execute(
            "SELECT folder,thread FROM sessions WHERE key=?", (key,)
        ).fetchone()
    if Path(folder).name != folder:
        raise ValueError("Invalid workspace name")
    cwd = work / folder
    with read_db(native / "state_5.sqlite") as db:
        roots = {
            str(r[0])
            for r in db.execute(
                "SELECT id FROM threads WHERE cwd=? OR cwd LIKE ?",
                (str(cwd), str(cwd) + "/%"),
            )
        }
        if active:
            roots.add(active)
        edges = db.execute(
            "SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges"
        ).fetchall()
        while children := {b for a, b in edges if a in roots and b not in roots}:
            roots.update(children)
        rollouts = [
            r[0]
            for r in db.execute(
                "SELECT rollout_path,id FROM threads WHERE rollout_path IS NOT NULL"
            )
            if r[1] in roots
        ]
    for code, state, db_name, src_work, threads in [
        ("gpt", codex, "sessions.sqlite", cwd, roots),
        ("gemini", gemini, "groups.sqlite", gemini / "work" / key, set()),
    ]:
        base = out / code
        base.mkdir()
        if src_work.is_symlink():
            raise ValueError("Expected a real workspace")
        shutil.copytree(src_work, base / "work", symlinks=True)
        for path in sorted(
            state.glob("sessions*.sqlite" if code == "gpt" else db_name)
        ):
            with read_db(path) as src:
                tables = {
                    r[0]
                    for r in src.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table'"
                    )
                }
                sessions = src.execute(
                    "SELECT folder,thread FROM sessions WHERE key=?", (key,)
                ).fetchall()
                folders = {r[0] for r in sessions}
                tids = threads | {r[1] for r in sessions if r[1]}
                images = (
                    {
                        r[0]
                        for r in src.execute(
                            "SELECT id FROM received_images WHERE key=?", (key,)
                        )
                    }
                    if "received_images" in tables
                    else set()
                )
                digests = (
                    {
                        r[1]
                        for r in src.execute("SELECT id,digest FROM moderation_images")
                        if r[0] in images
                    }
                    if "moderation_images" in tables
                    else set()
                )

            def select(name, cols):
                if "group_id" in cols:
                    return "group_id=?", (group,)
                if "key" in cols:
                    return "key=?", (key,)
                if "folder" in cols:
                    return "folder IN selected_folders", ()
                if "thread" in cols:
                    return "thread IN selected_threads", ()
                if name == "moderation_images":
                    return "id IN selected_media", ()
                if name == "moderation_results":
                    return "digest IN selected_digests", ()
                if "id" in cols:
                    return "id LIKE ?", ("%:" + key + ":%",)
                return None, ()

            counts[f"{code}/{path.name}"] = export(
                path,
                base / path.name,
                select,
                ids=tids,
                folders=folders,
                media=images,
                digests=digests,
            )
    dest = out / "gpt/codex"
    dest.mkdir()

    def native_select(name, cols):
        if "thread_id" in cols:
            return "thread_id IN selected_threads", ()
        if name == "threads":
            return "id IN selected_threads", ()
        if name == "thread_spawn_edges":
            return (
                "parent_thread_id IN selected_threads AND child_thread_id IN selected_threads",
                (),
            )
        if name == "jobs":
            return "job_key IN selected_threads", ()
        if name == "project_roots":
            return "path=? OR path LIKE ?", (str(cwd), str(cwd) + "/%")
        if name in ("projects", "project_idempotency_keys"):
            col = "id" if name == "projects" else "project_id"
            return (
                col
                + " IN (SELECT project_id FROM project_roots WHERE path=? OR path LIKE ?)",
                (str(cwd), str(cwd) + "/%"),
            )
        if name == "thread_sections":
            return (
                "id IN (SELECT thread_section_id FROM threads WHERE id IN selected_threads)",
                (),
            )
        if name == "rollout_migration_skipped_rollouts":
            return (
                "rollout_path IN (SELECT rollout_path FROM threads WHERE id IN selected_threads)",
                (),
            )
        return None, ()

    for path in sorted(native.glob("*.sqlite")):
        counts["gpt/codex/" + path.name] = export(
            path, dest / path.name, native_select, ids=roots
        )
    # Indexing may lag. Read the session metadata header of orphaned rollouts.
    paths = set(map(Path, rollouts))
    for directory in ("sessions", "archived_sessions"):
        for p in (native / directory).rglob("*.jsonl"):
            if p in paths or p.is_symlink():
                continue
            with p.open("rb") as f:
                line = f.readline(8 * 1024 * 1024)
            try:
                meta = json.loads(line).get("payload", {})
            except (ValueError, AttributeError):
                continue
            if meta.get("cwd") == str(cwd) or meta.get("id") in roots:
                paths.add(p)
    for path in paths:
        rel = path.resolve().relative_to(native.resolve())
        if path.is_symlink():
            raise ValueError("Unexpected rollout symlink")
        if not path.is_file():
            missing.append(str(rel))
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)

    def adk(name, cols):
        if "user_id" in cols:
            return "user_id=?", (key,)
        if name == "app_states":
            return "app_name IN (SELECT app_name FROM sessions WHERE user_id=?)", (key,)
        return None, ()

    counts["gemini/gemini.sqlite"] = export(
        gemini / "gemini.sqlite", out / "gemini/gemini.sqlite", adk
    )
    transcript = codex / "latest-transcript.md"
    if transcript.is_file() and not transcript.is_symlink():
        with transcript.open("rb") as stream:
            prefix = stream.read(32768).decode("utf-8", errors="ignore")
        try:
            framed = prefix.split("## 请求定位", 1)[1].split("json\n", 1)[1]
            metadata, _ = json.JSONDecoder().raw_decode(framed)
        except (IndexError, ValueError):
            metadata = {}
        if metadata.get("thread") in roots:
            shutil.copy2(transcript, out / "gpt/latest-transcript.md")
    manifest = {}
    for p in sorted(out.rglob("*")):
        if p.is_symlink():
            manifest[str(p.relative_to(out))] = {"symlink": os.readlink(p)}
        elif p.is_file():
            with p.open("rb") as f:
                manifest[str(p.relative_to(out))] = hashlib.file_digest(
                    f, "sha256"
                ).hexdigest()
    (out / "manifest.json").write_text(
        json.dumps(
            dict(
                group=group,
                time=datetime.now(timezone.utc).isoformat(),
                tables=counts,
                files=manifest,
                unavailable_rollouts=missing,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )
    print(
        json.dumps(
            {
                "files": len(manifest),
                "rollouts": len(paths) - len(missing),
                "unavailable_rollouts": len(missing),
                "gpt_messages": counts["gpt/sessions.sqlite"]["group_messages"],
                "gemini_messages": counts["gemini/groups.sqlite"]["group_messages"],
                "adk_events": counts["gemini/gemini.sqlite"]["events"],
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group")
    parser.add_argument("output", type=Path)
    parser.add_argument("--codex", type=Path, default=Path("/var/lib/qq-codex-agent"))
    parser.add_argument("--work", type=Path, default=Path("/var/lib/qq-codex-work"))
    parser.add_argument("--gemini", type=Path, default=Path("/var/lib/qq-gemini-data"))
    a = parser.parse_args()
    archive(a.group, a.output, a.codex, a.work, a.gemini)
