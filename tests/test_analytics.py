import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from knowledge import index, query
from knowledge.analytics import DAY, Analytics, day, snapshot
from knowledge.delivery import Delivery
from knowledge.drafts import DraftStore
from knowledge.observation import Observer
from knowledge.proposals import Proposer
from knowledge.reports import report
from tests.test_delivery import Git
from tests.test_snapshot import git, init_repo


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root / "index.db"
        self.vault = self.root / "vault"
        init_repo(
            self.vault,
            {
                "Hub.md": "# Hub\n",
                "Memo.md": '---\ntags: [agent-memory]\nparent: "[[Hub]]"\n---\n# Memo\nTruth.',
                "Other.md": "# Other\n",
            },
        )
        self.store = Analytics(self.root / "usage")
        self.now = int(time.time()) // DAY * DAY + 10
        self.sync()
        self.actor = {"client": "pi", "session": "one", "project": "demo"}

    def sync(self):
        index.sync(self.vault, self.index)
        self.store.sync(self.index, self.vault)

    def usage(self, **kw):
        return report(self.store, self.index, now=self.now, **kw)

    def event(self, op, data, **kw):
        self.store.record(self.now, self.actor, op, kw, data, data.get("state", "ok"), 3.5, 65)

    def search(self, *sources):
        hits = [
            {"path": path, "reason": source, "rank": rank}
            for rank, (path, source) in enumerate(zip(["Other.md", "Memo.md"], sources, strict=False), 1)
        ]
        self.event("search", {"results": hits, **({} if hits else {"semantic": "unavailable"})})

    def read(self, heading=None):
        self.event("read", {"path": "Memo.md", "text": "Test!", "heading": heading})

    def test_attribution_and_scopes(self):
        self.now -= 20
        self.search()
        self.search("keyword", "both")
        self.search("both", "semantic")
        self.read()
        self.now += 20
        self.read("Part")
        self.event("related", {"parents": []}, path="Memo.md")
        self.event("resolve_target", {"path": "Memo.md", "body": "Fact"})
        self.actor["session"] = "two"
        self.read()
        self.actor = {"client": "unknown"}
        self.search("keyword", "keyword")
        self.read()
        data = self.usage()
        self.assertEqual(
            data["search"],
            {
                "searches": 4,
                "empty": 1,
                "tracked": 3,
                "opened": 1,
                "unavailable": 1,
                "mean_ms": 3.5,
                "opened_pct": 33.3,
                "mean_rank": 2,
                "searches_before_read": 3,
            },
        )
        self.assertEqual([s["source"] for s in data["sources"] if s["opens"]], ["semantic"])
        self.assertEqual(
            data["library"], {"indexed": 3, "used": 1, "never_read": 2, "noise": 0, "review": 0, "reused_memory": 1}
        )
        self.assertEqual(len(data["trend"]), 2)
        self.assertEqual(data["agents"][0]["reads_per_session"], 1.5)
        self.assertEqual(data["agents"][0]["chars_per_session"], 7.5)
        self.assertIsNone(data["agents"][1]["reads_per_session"])
        self.assertEqual(data["agents"][1]["untracked_reads"], 1)
        self.assertEqual(self.usage(days=1)["totals"]["reads"], 3)
        scoped = self.usage(project="demo", parent="Hub", memory="agent")
        self.assertEqual(len(scoped["notes"]), 1)
        row = scoped["notes"][0]
        for k, v in {
            "path": "Memo.md",
            "full_reads": 2,
            "section_reads": 1,
            "reads": 3,
            "sessions": 2,
            "repeats": 1,
            "characters": 15,
            "response_bytes": 195,
            "lookups": 1,
            "related": 1,
            "impressions": 2,
            "opens": 1,
            "last_read": self.now,
        }.items():
            self.assertEqual(row[k], v, k)
        self.assertEqual(self.usage(memory="owner")["totals"]["reads"], 0)
        with self.assertRaises(ValueError):
            self.usage(parent="unknown")
        with self.assertRaises(ValueError):
            self.usage(days=-1)

    def test_review_noise_and_retention(self):
        self.now += 91 * DAY
        for _ in range(5):
            self.search("keyword", "semantic")
        for _ in range(3):
            self.read()
        self.assertEqual(self.usage()["library"]["noise"], 1)
        self.assertEqual(self.usage()["library"]["review"], 1)
        before = self.usage(days=0)
        self.store.maintain(self.now)
        old = self.store.root / "backups" / (day(self.now) + ".db")
        self.now += 29 * DAY
        self.store.maintain(self.now)
        self.assertTrue(old.exists())
        self.now += DAY
        self.store.maintain(self.now)
        self.assertFalse(old.exists())
        self.now += 59 * DAY
        self.store.maintain(self.now)
        self.assertEqual(self.usage(days=90)["totals"]["sessions"], 1)
        self.now += DAY
        for _ in range(2):
            self.store.maintain(self.now)
        self.assertEqual(self.usage(days=90)["totals"]["reads"], 0)
        with closing(query.open_ro(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
            self.assertNotIn("session", [r[1] for r in db.execute("PRAGMA table_info(daily)")])
        restored = Analytics(self.root / "restored")
        source = self.store.root / "backups" / (day(self.now) + ".db")
        snapshot(source, restored.path)
        with self.assertRaises(FileExistsError):
            snapshot(source, restored.path)
        self.store = restored
        self.sync()
        after = self.usage(days=0)
        for key in ("totals", "sources", "trend", "agents", "search"):
            self.assertEqual(before[key], after[key], key)
        self.assertIsNone(after["totals"]["sessions"])
        self.assertEqual(self.usage()["library"]["never_read"], 2)

    def test_git_rename(self):
        self.read()
        git(self.vault, "mv", "Memo.md", "Renamed.md")
        self.sync()
        self.assertEqual(self.usage()["notes"][0]["path"], "Renamed.md")
        git(self.vault, "mv", "Renamed.md", "Another.md")
        (self.vault / "Copy.md").write_bytes((self.vault / "Another.md").read_bytes())
        git(self.vault, "add", "Copy.md")
        self.sync()
        row = self.usage()["notes"][0]
        self.assertEqual(row["path"], "Renamed.md")
        self.assertFalse(row["active"])

    def test_hourly_logs_without_client_identity(self):
        observer = Observer(self.store)
        ctx = SimpleNamespace(session=object(), request=None, params={"name": "search"})
        result = {"structuredContent": {"result": json.dumps({"results": []})}}
        for at in (self.now, self.now + 3590):
            with patch("knowledge.observation.time.time", return_value=at):
                observer.finish(ctx, result, 4.5)
        for hour in ("00", "01"):
            path = observer.logs / f"requests-{day(self.now)}T{hour}.jsonl"
            entry = json.loads(path.read_text())
            self.assertIsNone(entry["client"])
            self.assertEqual(entry["ms"], 4.5)
        data = self.usage()
        self.assertEqual(data["search"]["tracked"], 0)
        self.assertIsNone(data["search"]["opened_pct"])
        self.assertEqual(data["agents"][0]["conversations"], 0)

    def test_logs_privacy_and_failures(self):
        observer = Observer(self.store)
        ctx = SimpleNamespace(
            session=SimpleNamespace(client_params=None),
            request=SimpleNamespace(
                headers={
                    "authorization": "Bearer hidden",
                    "x-knowledge-session": "private-session",
                    "x-knowledge-device": "token=unsafe",
                }
            ),
            params={"name": "search", "arguments": {"text": "unrecorded phrase"}},
        )
        result = {
            "structuredContent": {
                "result": json.dumps({"results": [], "debug": "secret=never-log-this", "password": "hidden"})
            }
        }
        observer.finish(ctx, result, 1.25)
        self.assertFalse(list(observer.logs.glob("debug-*")))
        observer.debug = True
        observer.finish(ctx, result, 2.25)
        ctx.params["arguments"]["text"] = "Bearer hidden"
        observer.finish(ctx, result, 2.25)
        observer.finish(ctx, {"isError": True, "content": [{"text": "hidden"}]}, 5)
        ctx.request.headers["x-knowledge-probe"] = "1"
        observer.finish(ctx, result, 2.25)
        del ctx.request.headers["x-knowledge-probe"]
        ctx.params["name"] = "usage"
        observer.finish(ctx, result, 2.25)
        self.assertEqual(self.usage()["search"]["searches"], 3)
        for file in observer.logs.iterdir():
            text = file.read_text()
            self.assertNotRegex(text, "hidden|never-log-this|unsafe|private-session")
            if file.name.startswith("requests"):
                self.assertNotIn("unrecorded", text)
                self.assertEqual(json.loads(text.splitlines()[-1])["state"], "error")
            else:
                self.assertIn("unrecorded", text)
                self.assertIn("[redacted]", text)
            os.utime(file, (self.now, self.now))
        with closing(query.open_ro(self.store.path)) as db:
            self.assertNotRegex("".join(db.iterdump()), "hidden|never-log-this|unrecorded|unsafe|private-session")
        observer.prune(self.now + DAY)
        self.assertFalse(list(observer.logs.glob("debug-*")))
        self.assertTrue(list(observer.logs.glob("requests-*")))
        observer.prune(self.now + 30 * DAY)
        self.assertFalse(list(observer.logs.iterdir()))
        ctx.params["name"] = "search"
        with patch.object(self.store, "write", side_effect=sqlite3.OperationalError()):
            observer.finish(ctx, result, 1)
        self.assertEqual(self.usage()["failures"], {"record": 1})

    def test_merge_requires_actual_content(self):
        gh = Git()
        delivery = Delivery(Proposer(gh, folder="Archive"), DraftStore(self.root / "drafts.db"), {}, self.store)
        for name in ("Added", "Changed", "Removed"):
            args = ("example", name, "First.", None, None, None, self.now)
            self.event("propose_note", delivery.stage_note(*args))
            self.event("propose_note", delivery.stage_note(*args))
        delivery.publish("example")
        pr = gh.prs[0]
        pr.update(state="closed", merged_at="now", merge_commit_sha="actual")
        gh.commits["actual"] = {"tree": "merged"}
        gh.trees["merged"] = {
            "Archive/Added.md": gh.text(pr["head"]["sha"], "Archive/Added.md"),
            "Archive/Changed.md": "Rewritten by reviewer.",
        }
        self.now += 92 * DAY
        self.store.maintain(self.now)
        self.store.reviews(delivery)
        self.store.maintain(self.now)
        data = self.usage(days=0)
        self.assertEqual(data["failures"], {})
        self.assertEqual(data["totals"]["proposed"], 3)
        self.assertEqual(data["totals"]["superseded"], 2)
        self.assertEqual([r["path"] for r in data["notes"] if r["accepted"]], ["Archive/Added.md"])

    def test_search_without_embeddings_and_failed_embedding(self):
        with closing(query.open_ro(self.index)) as con:
            self.event("search", query.search(con, "Truth"))
            with patch.object(query, "_semantic_hits", side_effect=RuntimeError()):
                self.event("search", query.search(con, "Truth", embedder=object()))
        data = self.usage()
        self.assertEqual(data["search"]["unavailable"], 1)
        self.assertEqual(data["totals"]["impressions"], 2)
        self.assertEqual(data["sources"][0]["source"], "keyword")

    def test_review_outcomes(self):
        gh = Git()
        delivery = Delivery(Proposer(gh, folder="Archive"), DraftStore(self.root / "drafts.db"), {}, self.store)

        def edit(text):
            r = delivery.resolve(path=gh.path, heading="vm1", topic="example")
            result = delivery.stage(**r["target"], expected_revision=r["revision"], body=text, now=self.now)
            self.event("propose_edit", result)

        edit("Transient")
        edit("Original.")
        edit("First")
        edit("First")
        edit("Second")
        self.assertEqual(self.usage()["totals"]["proposed"], 3)
        self.assertEqual(self.usage()["totals"]["cancelled"], 1)
        gh.lost_reply = True
        with self.assertRaises(ConnectionError):
            delivery.publish("example")
        self.store = Analytics(self.store.root)
        delivery.analytics = self.store
        delivery.publish("example")
        edit("Third")
        delivery.publish("example")
        self.event("propose_note", delivery.stage_note("new", "Companion", "Fact.", None, None, None, self.now))
        delivery.publish("new")
        self.store.reviews(delivery)
        self.assertEqual(self.usage()["totals"]["in_review"], 3)
        gh.prs[0].update(state="closed", merged_at="now", merge_commit_sha=gh.prs[0]["head"]["sha"])
        gh.prs[1].update(state="closed")
        with patch.object(delivery, "_text", side_effect=OSError()):
            self.store.reviews(delivery)
        self.assertEqual(self.usage()["totals"]["rejected"], 1)
        for _ in range(2):
            self.store.reviews(delivery)
        totals = self.usage()["totals"]
        for key, value in {
            "proposed": 5,
            "accepted": 1,
            "rejected": 1,
            "cancelled": 1,
            "superseded": 2,
            "in_review": 0,
            "drafts": 0,
        }.items():
            self.assertEqual(totals[key], value, key)
        self.assertEqual(self.store.failures, {"review": 1})
