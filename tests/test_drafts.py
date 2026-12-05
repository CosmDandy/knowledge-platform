import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from knowledge.drafts import IDLE_SECONDS, MAX_AGE_SECONDS, DraftStore, revision
from knowledge.proposals import ProposalError


class DraftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "drafts.db"
        self.store = DraftStore(self.path)

    def stage(self, body, expected="old", now=0, heading="vm-1", **overrides):
        args = {"path": "Machines.md", "heading": heading, "topic": "machines", "base_revision": revision("old"),
                "expected_revision": revision(expected), "body": body, "now": now}
        return self.store.stage(**(args | overrides))

    def test_coalesce_and_restart(self):
        self.assertEqual(self.stage("first"), "staged")
        self.assertEqual(self.stage("final", "first", 5), "staged")
        self.assertEqual(self.stage("final", "first", 6), "unchanged")
        reopened = DraftStore(self.path)
        row = reopened.read("Machines.md", "vm-1")
        self.assertEqual((row["body"], row["first_at"], row["changed_at"]), ("final", 0, 5))
        self.assertEqual(reopened.due_topics(5 + IDLE_SECONDS), ["machines"])

    def test_noop_and_withdraw(self):
        self.assertEqual(self.stage("old"), "unchanged")
        self.stage("new")
        self.assertEqual(self.stage("old", "new"), "withdrawn")
        self.assertEqual(self.store.due_topics(MAX_AGE_SECONDS), [])

    def test_restore_empty_source_but_do_not_stage_empty_replacement(self):
        empty = {"base_revision": revision("")}
        self.stage("draft", expected="", **empty)
        with self.assertRaisesRegex(ProposalError, "stale revision"):
            self.stage("", expected="", **empty)
        self.assertEqual(self.stage("", expected="draft", **empty), "withdrawn")
        self.assertIsNone(DraftStore(self.path).read("Machines.md", "vm-1"))
        with self.assertRaisesRegex(ProposalError, "non-empty"):
            self.stage("")

    def test_withdrawal_resets_only_its_topics_idle_deadline(self):
        self.stage("first")
        self.stage("independent", heading="vm-3", topic="other-topic")
        self.stage("second", heading="vm-2", now=1000)
        self.stage("old", expected="second", heading="vm-2", now=1799)
        reopened = DraftStore(self.path)
        self.assertEqual(reopened.due_topics(IDLE_SECONDS), ["other-topic"])
        self.assertEqual(reopened.due_topics(1799 + IDLE_SECONDS - 1), ["other-topic"])
        self.assertEqual(reopened.due_topics(1799 + IDLE_SECONDS), ["machines", "other-topic"])

    def test_age_limit_is_shared_across_sections(self):
        self.stage("first")
        self.stage("other", now=MAX_AGE_SECONDS - 1, heading="vm-2")
        self.assertEqual(self.store.due_topics(MAX_AGE_SECONDS - 1), [])
        self.assertEqual(self.store.due_topics(MAX_AGE_SECONDS), ["machines"])

    def test_concurrent_writers_do_not_overwrite(self):
        barrier = Barrier(2)

        def attempt(body):
            barrier.wait(timeout=5)
            try:
                return self.stage(body)
            except ProposalError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, ("first", "second")),
                                  ["staged", "stale revision; read the current section again"])

    def test_changed_source_is_not_silently_adopted(self):
        self.stage("draft")
        for overrides in ({"base_revision": revision("external edit")}, {"topic": "other"}):
            with self.assertRaisesRegex(ProposalError, "source changed"):
                self.stage("next", "draft", **overrides)
        self.assertEqual(self.store.read("Machines.md", "vm-1")["body"], "draft")

    def test_additive_migration_keeps_prototype_staged_and_frozen_rows(self):
        self.stage("frozen")
        batch = self.store.freeze("machines")
        self.store.prepared("machines", "base", "commit")
        self.stage("waiting", heading="vm-2", now=42)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("ALTER TABLE sections DROP COLUMN spec")
            db.execute("UPDATE batches SET items=json_remove(items, '$[0].spec')")
            db.execute("DROP TABLE note_receipts")
            db.execute("DROP TABLE successors")
        restored = DraftStore(self.path)
        self.assertEqual(restored.read("Machines.md", "vm-2")["spec"], "{}")
        self.assertEqual(restored.read("Machines.md", "vm-2")["body"], "waiting")
        recovered = restored.batch("machines")
        self.assertEqual((recovered["id"], recovered["parent"], recovered["sha"]), (batch["id"], "base", "commit"))
        self.assertEqual(recovered["items"][0]["body"], "frozen")

    def test_invalid_body_is_not_persisted(self):
        with self.assertRaisesRegex(ProposalError, "credential"):
            self.stage("token: " + "z" * 12)
        self.assertIsNone(self.store.read("Machines.md", "vm-1"))
