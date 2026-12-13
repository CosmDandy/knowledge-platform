import json
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from . import index, query, sections
from .drafts import revision
from .proposals import ProposalError

DAY = 86400
DIMS = "day,op,note,client,version,device,model,project,state,source,rank,opened,repeat,empty,degraded,series,tracked"
SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS notes(
 id TEXT PRIMARY KEY, path TEXT UNIQUE, blob TEXT, digest TEXT, changed INTEGER,
 origin TEXT, active INTEGER DEFAULT 0, last_read INTEGER);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, at INTEGER, day TEXT, op TEXT, note TEXT, section TEXT,
 client TEXT, version TEXT, device TEXT, model TEXT, project TEXT, session TEXT,
 state TEXT, source TEXT, rank INTEGER, opened INTEGER, repeat INTEGER, empty INTEGER,
 degraded INTEGER, series INTEGER, tracked INTEGER, ms REAL, bytes INTEGER, chars INTEGER,
 search INTEGER, target TEXT, fingerprint TEXT, pr INTEGER, published_path TEXT);
CREATE INDEX IF NOT EXISTS timeline ON events(session,op,id);
CREATE INDEX IF NOT EXISTS offers ON events(target,state);
CREATE INDEX IF NOT EXISTS expiry ON events(day);
CREATE TABLE IF NOT EXISTS daily AS SELECT """
    + DIMS
    + """, 0 AS n,ms,bytes,chars,at FROM events WHERE 0;
"""
)


def git_blobs(root):
    root = Path(root).resolve()
    if not (root / ".git").exists():
        return {}
    raw = subprocess.check_output(
        ["git", "-c", f"safe.directory={root}", "-C", str(root), "ls-files", "--stage", "-z"],
        timeout=10,
        stderr=subprocess.DEVNULL,
    )
    blobs = {}
    for line in raw.decode(errors="surrogateescape").split("\0"):
        if line:
            info, path = line.split("\t", 1)
            blobs[path] = info.split()[1]
    return blobs


def day(at):
    return datetime.fromtimestamp(at, UTC).date().isoformat()


def snapshot(source, destination):
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(uuid4().hex + ".tmp")
    try:
        with closing(query.open_ro(source)) as src, closing(sqlite3.connect(tmp)) as dst:
            for table in ("notes", "events", "daily"):
                src.execute(f"SELECT 1 FROM {table} LIMIT 1")
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("invalid analytics backup")
        destination.hardlink_to(tmp)
    finally:
        tmp.unlink(missing_ok=True)


class Analytics:
    def __init__(self, directory):
        self.root = Path(directory)
        self.path = self.root / "analytics.db"
        self.failures = Counter()

    def attempt(self, fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            self.failures[fn.__name__] += 1
            print(f"analytics {fn.__name__} failed: {type(exc).__name__}", file=sys.stderr, flush=True)

    @contextmanager
    def write(self):
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def sync(self, index, root):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        blobs = self.attempt(git_blobs, root) or {}
        with closing(query.open_ro(index)) as con:
            current = {row["id"]: row for row in con.execute("SELECT id,hash,tags FROM notes")}
        with self.write() as db:
            old = {row["path"]: row for row in db.execute("SELECT * FROM notes WHERE active")}
            previous = Counter(r["blob"] for r in old.values())
            counts = Counter(blobs.values())
            removed = {old[p]["blob"]: old[p] for p in old.keys() - current.keys()}
            db.execute("UPDATE notes SET active=0 WHERE active")
            for path, row in current.items():
                blob = blobs.get(path)
                prior = removed.get(blob)
                if (
                    path not in old
                    and blob
                    and prior
                    and previous[blob] == counts[blob] == 1
                    and prior["digest"] == row["hash"]
                    and not self.lookup(db, path)
                ):
                    db.execute("UPDATE notes SET path=? WHERE id=?", (path, prior["id"]))
                origin = "agent" if query.AGENT_TAG in json.loads(row["tags"]) else "owner"
                db.execute(
                    """INSERT INTO notes(id,path,blob,digest,changed,origin,active) VALUES(?,?,?,?,?,?,1)
                    ON CONFLICT(path) DO UPDATE SET active=1,blob=excluded.blob,origin=excluded.origin,
                    changed=CASE WHEN digest IS excluded.digest THEN changed ELSE excluded.changed END,
                    digest=excluded.digest""",
                    (str(uuid4()), path, blob, row["hash"], int(time.time()), origin),
                )

    @staticmethod
    def lookup(db, path):
        row = db.execute("SELECT id FROM notes WHERE path=?", (path,)).fetchone()
        return row[0] if row else None

    def record(self, at, actor, op, args, data, state, ms, size):
        session = actor.get("session")
        with self.write() as db:

            def emit(kind, path=None, heading=None, **values):
                note = self.lookup(db, path) if path else None
                if path and not note:
                    note = str(uuid4())
                    db.execute(
                        "INSERT INTO notes(id,path,origin) VALUES(?,?,?)",
                        (note, path, "agent" if kind == "propose_note" else None),
                    )
                fields = dict(
                    at=at,
                    day=day(at),
                    op=kind,
                    note=note,
                    section=revision(heading) if heading else None,
                    state=state,
                    tracked=int(bool(session)),
                    **actor,
                    **values,
                )
                columns = ",".join(fields)
                return db.execute(
                    f"INSERT INTO events({columns}) VALUES({','.join('?' * len(fields))})", tuple(fields.values())
                ).lastrowid

            stats = {"ms": ms, "bytes": size}
            if not isinstance(data, dict) or "error" in data or state == "error":
                emit(op, **stats)
                return
            if op == "search":
                hits = data["results"]
                request = emit(op, empty=int(not hits), degraded=int(data.get("semantic") == "unavailable"), **stats)
                for hit in hits:
                    emit("hit", hit["path"], hit.get("heading"), search=request, source=hit["reason"], rank=hit["rank"])
                return
            path = data.get("path") or (args.get("path") if op == "related" else None)
            heading = data.get("heading")
            if op == "read":
                note = self.lookup(db, path)
                stats.update(chars=len(data["text"]), source="section" if heading else "full")
                if session:
                    stats["repeat"] = (
                        db.execute(
                            "SELECT 1 FROM events WHERE session=? AND op='read' AND note=? LIMIT 1", (session, note)
                        ).fetchone()
                        is not None
                    )
                    last = (
                        db.execute(
                            "SELECT max(id) FROM events WHERE session=? AND op='read' AND state='ok'", (session,)
                        ).fetchone()[0]
                        or 0
                    )
                    stats["series"] = db.execute(
                        "SELECT count(*) FROM events WHERE session=? AND op='search' AND state='ok' AND id>?",
                        (session, last),
                    ).fetchone()[0]
                    hit = db.execute(
                        """SELECT id,search FROM events WHERE op='hit' AND session=? AND note=?
                                       ORDER BY id DESC LIMIT 1""",
                        (session, note),
                    ).fetchone()
                    if hit:
                        db.execute("UPDATE events SET opened=1 WHERE id IN (?,?)", tuple(hit))
                        stats["search"] = hit["search"]
            if op.startswith("propose_") and state in ("staged", "withdrawn"):
                target = revision(json.dumps([path, heading or ""]))
                db.execute(
                    "UPDATE events SET state=? WHERE target=? AND state='staged'",
                    ("superseded" if state == "staged" else "cancelled", target),
                )
                if state == "staged":
                    stats.update(target=target, fingerprint=data["revision"].split(":")[-1])
            emit(op, path, heading, **stats)
            if op == "read":
                db.execute("UPDATE notes SET last_read=max(coalesce(last_read,0),?) WHERE path=?", (at, path))

    def batch(self, items, number=None, frozen=False):
        with self.write() as db:
            for item in items:
                key = revision(json.dumps([item["path"], item["heading"]]))
                state = "frozen" if frozen else "published" if number else "unchanged"
                db.execute(
                    """UPDATE events SET state=?,pr=?,published_path=? WHERE target=? AND fingerprint=?
                       AND state IN ('staged','frozen')""",
                    (state, number, item["path"], key, revision(item["body"])),
                )

    def finished(self, store, topic, number):
        self.batch(store.batch(topic)["items"], number)

    def reviews(self, delivery):
        pending = {}
        with closing(query.open_ro(self.path)) as db:
            for row in db.execute("""SELECT id,pr,section,fingerprint,published_path,target FROM events
                                    WHERE state='published' ORDER BY id DESC"""):
                pending.setdefault(row["pr"], []).append(row)
        for number, rows in pending.items():
            self.attempt(self.review, delivery, number, rows)

    def review(self, delivery, number, rows):
        pr = delivery.p._call("GET", f"/pulls/{number}")
        if pr["state"] == "open":
            return
        texts = {}
        accepted = set()
        updates = []
        for row in rows:
            state = "rejected"
            if pr.get("merged_at"):
                path = row["published_path"]
                if path not in texts:
                    texts[path] = delivery._text(path, pr["merge_commit_sha"], missing_ok=True)
                text = texts[path]
                if row["section"] and text is not None:
                    stack = []
                    try:
                        paths = (
                            index.push_heading(stack, level, title) for level, title, _, _ in sections.headings(text)
                        )
                        heading = next((name for name in paths if revision(name) == row["section"]), None)
                        text = sections.section(text, heading).body if heading else None
                    except ProposalError:
                        text = None
                state = "superseded"
                if row["target"] not in accepted and text is not None and revision(text) == row["fingerprint"]:
                    accepted.add(row["target"])
                    state = "accepted"
            updates.append((state, row["id"], number))
        with self.write() as db:
            db.executemany("UPDATE events SET state=? WHERE id=? AND pr=? AND state='published'", updates)

    def maintain(self, now):
        cutoff = day(now - 89 * DAY)
        with self.write() as db:
            expired = "day<? AND state NOT IN ('staged','frozen','published')"
            db.execute(
                f"""INSERT INTO daily SELECT {DIMS},count(*),sum(ms),sum(bytes),sum(chars),max(at)
                            FROM events WHERE {expired} GROUP BY {DIMS}""",
                (cutoff,),
            )
            db.execute(f"DELETE FROM events WHERE {expired}", (cutoff,))
            db.execute("UPDATE events SET session=NULL WHERE day<? AND session IS NOT NULL", (cutoff,))
        backups = self.root / "backups"
        dest = backups / f"{day(now)}.db"
        if not dest.exists():
            snapshot(self.path, dest)
        for path in backups.glob("????-??-??.db"):
            if path.stem < day(now - 29 * DAY):
                path.unlink()
