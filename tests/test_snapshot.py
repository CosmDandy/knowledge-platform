import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge.delivery import Delivery
from knowledge.drafts import DraftStore
from knowledge.proposals import ProposalError, Proposer
from knowledge.snapshot import MAX_AGE_SECONDS, Snapshot, SnapshotUnavailable
from tests.test_delivery import Git


def git(directory, *args):
    return subprocess.check_output(("git", "-C", str(directory), *args), stderr=subprocess.PIPE).decode().strip()


def commit(directory, notes):
    for path, text in notes.items():
        file = directory / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    git(directory, "add", "--", *notes)
    git(directory, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "-c", "commit.gpgsign=false",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Fixture")
    return git(directory, "rev-parse", "HEAD")


def init_repo(directory, notes):
    directory.mkdir()
    git(directory, "init", "-q", "-b", "master")
    return commit(directory, notes)


def record(forge, sha, notes):
    forge.commits[sha] = {"tree": sha, "parents": []}
    forge.trees[sha] = notes
    return sha


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.remote = root / "remote"
        self.forge = Git()
        self.args = {"path": self.forge.path, "heading": "vm1", "topic": "example"}
        self.original = self.forge.trees["tree0"]
        self.base = record(self.forge, init_repo(self.remote, self.original), self.original)
        self.forge.refs["master"] = self.base
        proposer = Proposer(self.forge, folder="Archive")
        self.delivery = Delivery(proposer, DraftStore(root / "drafts.db"), {})
        self.snapshot = Snapshot(proposer, self.delivery._ref, root / "snapshot.git", str(self.remote), "fixture")

    def resolve(self):
        return self.delivery.resolve(**self.args, view=self.snapshot.current())

    def open_review(self, branch, notes):
        git(self.remote, "switch", "-qc", branch, "master")
        head = record(self.forge, commit(self.remote, notes), self.original | notes)
        self.forge.refs[branch] = head
        return self.forge.request("POST", "/pulls", {"head": branch})[1]

    def test_local_read_and_draft_without_forge_calls(self):
        with self.assertRaises(SnapshotUnavailable):
            self.snapshot.current()
        self.snapshot.refresh()
        r = self.resolve()
        self.assertIn("snapshot_age_ms", r)
        self.assertEqual(r["body"], "Original.")
        self.delivery.stage(**r["target"], expected_revision=r["revision"], body="A draft.")
        with patch.object(self.forge, "request", side_effect=AssertionError("unexpected forge call")):
            draft = self.resolve()
            self.assertEqual((draft["source"], draft["body"]), ("draft", "A draft."))
            self.delivery.store.freeze(r["topic"])
            frozen = self.resolve()
            self.assertEqual((frozen["source"], frozen["body"]), ("publishing", "A draft."))

    def test_unchanged_refs_only_check_metadata_and_expiry_fails_fast(self):
        self.snapshot.refresh()
        view = self.snapshot.current()
        self.forge.calls.clear()
        with patch.object(self.snapshot, "_git", side_effect=AssertionError("unexpected Git call")):
            self.snapshot.refresh()
        self.assertEqual(len(self.forge.calls), 2)
        self.assertIs(self.snapshot.current().blobs, view.blobs)
        with (patch("knowledge.snapshot.time.monotonic", return_value=view.checked_at + MAX_AGE_SECONDS + 1),
              self.assertRaises(SnapshotUnavailable)):
            self.resolve()

    def test_new_and_closed_review_change_source_even_with_same_section(self):
        self.snapshot.refresh()
        published = self.resolve()
        review = self.open_review("knowledge/example", {self.forge.path: self.original[self.forge.path] + "\n## Added\nExtra.\n"})
        with self.assertRaisesRegex(ProposalError, "target or review changed"):
            self.delivery.stage(**published["target"], expected_revision=published["revision"], body="Incorrect source.")
        self.assertEqual(self.delivery.store.pending(), [])
        self.snapshot.refresh()
        resolved = self.resolve()
        self.assertEqual((resolved["source"], resolved["body"]), ("review", published["body"]))
        self.assertNotEqual(resolved["revision"], published["revision"])
        review["state"] = "closed"
        with patch.object(self.snapshot, "_git", side_effect=AssertionError("unexpected Git call")):
            self.snapshot.refresh()
        self.assertEqual(self.resolve()["revision"], published["revision"])

    def test_base_push_and_live_revision_check(self):
        self.snapshot.refresh()
        old = self.resolve()
        updated = {self.forge.path: self.original[self.forge.path].replace("Original.", "Updated.")}
        self.forge.refs["master"] = record(self.forge, commit(self.remote, updated), updated)
        with self.assertRaisesRegex(ProposalError, "stale revision"):
            self.delivery.stage(**old["target"], expected_revision=old["revision"], body="Stale edit.")
        self.snapshot.refresh()
        self.assertEqual(self.resolve()["body"], "Updated.")

    def test_only_changed_review_file_list_is_reloaded(self):
        self.open_review("knowledge/first", {"Archive/One.md": "# One\n"})
        second = self.open_review("knowledge/second", {"Archive/Two.md": "# Two\n"})
        self.snapshot.refresh()
        notes = {"Archive/Two.md": "# Two\nChanged.\n"}
        second["head"]["sha"] = record(self.forge, commit(self.remote, notes), self.original | notes)
        self.forge.calls.clear()
        self.snapshot.refresh()
        file_calls = [path for _, path in self.forge.calls if "/files?" in path]
        self.assertEqual(len(file_calls), 1)
        self.assertIn("/pulls/2/files?", file_calls[0])

    def test_invalidated_during_refresh_never_exposes_obsolete_view(self):
        self.snapshot.refresh()
        read_refs = self.snapshot._refs

        def invalidate():
            refs = read_refs()
            self.snapshot.invalidate()
            return refs

        with patch.object(self.snapshot, "_refs", side_effect=invalidate):
            self.snapshot.refresh()
        self.assertTrue(self.snapshot.wake.is_set())
        with self.assertRaises(SnapshotUnavailable):
            self.resolve()
        self.snapshot.refresh()
        self.assertEqual(self.resolve()["body"], "Original.")
