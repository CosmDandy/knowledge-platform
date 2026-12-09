"""Durable topic drafts. An empty heading reserves a new note; other rows edit sections."""
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager, nullcontext

from .proposals import ProposalError, validate_body

IDLE_SECONDS = 30 * 60
MAX_AGE_SECONDS = 24 * 60 * 60


def revision(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class DraftStore:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS sections (
                path TEXT NOT NULL, heading TEXT NOT NULL, topic TEXT NOT NULL,
                base_revision TEXT NOT NULL, body TEXT NOT NULL,
                first_at INTEGER NOT NULL, changed_at INTEGER NOT NULL,
                PRIMARY KEY (path, heading))""")
            if not any(row[1] == "spec" for row in db.execute("PRAGMA table_info(sections)")):
                db.execute("ALTER TABLE sections ADD COLUMN spec TEXT NOT NULL DEFAULT '{}'")
            db.execute("""CREATE TABLE IF NOT EXISTS note_receipts (
                name TEXT PRIMARY KEY, topic TEXT NOT NULL, requested_topic TEXT NOT NULL,
                fingerprint TEXT NOT NULL, pr INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS topic_activity (
                topic TEXT PRIMARY KEY, changed_at INTEGER NOT NULL)""")
            db.execute("CREATE TABLE IF NOT EXISTS bindings(topic TEXT PRIMARY KEY, pr INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS successors(topic TEXT PRIMARY KEY, successor TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS batches(topic TEXT PRIMARY KEY, id TEXT NOT NULL, items TEXT NOT NULL,
                parent TEXT, sha TEXT, failure TEXT)""")

    @contextmanager
    def read_view(self):
        with closing(sqlite3.connect(self.path, timeout=0)) as db:
            db.execute("BEGIN")
            yield db

    def _read_db(self, db):
        return nullcontext(db) if db is not None else closing(sqlite3.connect(self.path))

    def read(self, path, heading, *, db=None):
        with self._read_db(db) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM sections WHERE path=? AND heading=?", (path, heading)).fetchone()
            return dict(row) if row else None

    def owners(self, path, *, db=None):
        """An open review disappearing must not route a frozen draft into a second topic."""
        with self._read_db(db) as con:
            return list(con.execute("""SELECT topic,pr FROM (
                SELECT topic FROM sections WHERE path=? UNION
                SELECT b.topic FROM batches b,json_each(b.items) i WHERE json_extract(i.value,'$.path')=?
                ) LEFT JOIN bindings USING(topic)""", (path, path)))

    def current_topic(self, topic, *, db=None):
        with self._read_db(db) as con:
            while row := con.execute("SELECT successor FROM successors WHERE topic=?", (topic,)).fetchone():
                topic = row[0]
        return topic

    def note_receipt(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM note_receipts WHERE name=?", (name,)).fetchone()

    def note_reservation(self, name):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            for row in db.execute("""SELECT path,topic,body,first_at,spec,0 AS frozen FROM sections WHERE heading=''
                UNION ALL SELECT json_extract(i.value,'$.path'),b.topic,json_extract(i.value,'$.body'),
                json_extract(i.value,'$.first_at'),json_extract(i.value,'$.spec'),1
                FROM batches b,json_each(b.items) i WHERE json_extract(i.value,'$.heading')=''"""):
                spec = json.loads(row["spec"])
                if spec["name"] == name:
                    return dict(row) | {"spec": spec}
        return None

    def stage(self, *, path, heading, topic, base_revision, expected_revision, body, now, pr=None, spec=None,
              max_files=None, review_paths=()):
        """The resolver supplies the canonical target and the current source revision."""
        with closing(sqlite3.connect(self.path)) as db, db:
            # Two agents may have read the same section before either staged an update.
            db.execute("BEGIN IMMEDIATE")
            target = (path, heading)
            bound = db.execute("SELECT pr FROM bindings WHERE topic=?", (topic,)).fetchone()
            if bound and pr != bound[0]:
                raise ProposalError("the review for this draft changed; inspect its status")
            row = db.execute("SELECT topic, base_revision, body FROM sections WHERE path=? AND heading=?",
                             target).fetchone()
            if row and (row[0] != topic or row[1] != base_revision):
                raise ProposalError("draft source changed; resolve the section again")
            current = revision(row[2]) if row else base_revision
            new = revision(body) if body or not base_revision.startswith(("child:", "absent:")) else base_revision
            if current == new:
                return "unchanged"
            if expected_revision != current:
                raise ProposalError("stale revision; read the current section again")
            if new == base_revision:
                db.execute("DELETE FROM sections WHERE path=? AND heading=?", target)
                if not db.execute("SELECT 1 FROM sections WHERE topic=? LIMIT 1", (topic,)).fetchone():
                    db.execute("DELETE FROM topic_activity WHERE topic=?", (topic,))
                    db.execute("DELETE FROM bindings WHERE topic=? AND topic NOT IN (SELECT topic FROM batches)", (topic,))
                    return "withdrawn"
                outcome = "withdrawn"
            else:
                if max_files is not None:
                    files = {r[0] for r in db.execute("""SELECT path FROM sections WHERE topic=? UNION
                        SELECT json_extract(i.value,'$.path') FROM batches b,json_each(b.items) i WHERE b.topic=?""",
                                                       (topic, topic))} | set(review_paths)
                    if path not in files and len(files) >= max_files:
                        raise ProposalError("review file limit exceeded; no change staged")
                if heading:
                    validate_body(body)
                db.execute("""INSERT INTO sections(path, heading, topic, base_revision, body, first_at, changed_at, spec)
                              VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(path,heading) DO UPDATE SET
                              body=excluded.body, changed_at=excluded.changed_at, spec=excluded.spec""",
                           (*target, topic, base_revision, body, now, now, json.dumps(spec or {})))
                outcome = "staged"
            db.execute("""INSERT INTO topic_activity VALUES(?,?) ON CONFLICT(topic) DO UPDATE SET
                          changed_at=excluded.changed_at""", (topic, now))
            if pr is not None:
                db.execute("INSERT OR IGNORE INTO bindings VALUES(?,?)", (topic, pr))
            return outcome

    def batch(self, topic, *, db=None):
        with self._read_db(db) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM batches LEFT JOIN bindings USING(topic) WHERE topic=?", (topic,)).fetchone()
            return (dict(row) | {"items": json.loads(row["items"])}) if row else None

    def freeze(self, topic):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM batches WHERE topic=?", (topic,)).fetchone():
                rows = [dict(r) for r in db.execute("SELECT * FROM sections WHERE topic=? ORDER BY path,heading", (topic,))]
                if rows:
                    db.execute("INSERT INTO batches(topic,id,items) VALUES(?,?,?)",
                               (topic, uuid.uuid4().hex, json.dumps(rows)))
                    db.execute("DELETE FROM sections WHERE topic=?", (topic,))
                    db.execute("DELETE FROM topic_activity WHERE topic=?", (topic,))
        return self.batch(topic)

    def prepared(self, topic, parent, sha):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE batches SET parent=?,sha=? WHERE topic=?", (parent, sha, topic))

    def after_merge(self, topic):
        """Move the frozen batch and newer edits together; a merged branch must never be reused."""
        new = "draft-" + uuid.uuid4().hex
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE batches SET topic=?,parent=NULL,sha=NULL,failure=NULL WHERE topic=?", (new, topic))
            db.execute("UPDATE sections SET topic=? WHERE topic=?", (new, topic))
            db.execute("UPDATE topic_activity SET topic=? WHERE topic=?", (new, topic))
            db.execute("DELETE FROM bindings WHERE topic=?", (topic,))
            db.execute("INSERT INTO successors VALUES (?,?)", (topic, new))
        return new

    def bind(self, topic, pr):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO bindings VALUES(?,?)", (topic, pr))

    def finish(self, topic, pr=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if pr is not None:
                row = db.execute("SELECT items FROM batches WHERE topic=?", (topic,)).fetchone()
                for item in json.loads(row[0]):
                    if not item["heading"]:
                        spec = json.loads(item["spec"])
                        db.execute("INSERT INTO note_receipts VALUES (?,?,?,?,?)",
                                   (spec["name"], topic, spec["requested_topic"], spec["fingerprint"], pr))
            db.execute("DELETE FROM batches WHERE topic=?", (topic,))
            db.execute("DELETE FROM bindings WHERE topic=? AND topic NOT IN (SELECT topic FROM sections)", (topic,))

    def failed(self, topic, code):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE batches SET failure=? WHERE topic=?", (code, topic))

    def pending(self, *, db=None):
        with self._read_db(db) as con:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute("""SELECT topic,'staged' AS state, COUNT(*) AS changes,
                MIN(first_at) AS since, NULL AS failure FROM sections GROUP BY topic UNION ALL
                SELECT topic,'publishing',json_array_length(items),NULL,failure FROM batches ORDER BY topic""")]

    def due_topics(self, now):
        with closing(sqlite3.connect(self.path)) as db:
            return [r[0] for r in db.execute("""SELECT s.topic FROM sections s LEFT JOIN topic_activity a USING(topic)
                GROUP BY s.topic, a.changed_at HAVING COALESCE(a.changed_at, MAX(s.changed_at)) <= ?
                OR MIN(s.first_at) <= ? UNION SELECT topic FROM batches ORDER BY 1""",
                                            (now - IDLE_SECONDS, now - MAX_AGE_SECONDS))]
