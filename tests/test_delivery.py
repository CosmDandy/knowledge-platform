import base64
import hashlib
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlsplit

from knowledge.delivery import Delivery
from knowledge.drafts import IDLE_SECONDS, DraftStore
from knowledge.proposals import ProposalError, Proposer
from knowledge.sections import PILOT_PARENT, PILOT_PATH, normalized_body, section
from knowledge.snapshot import View


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


class Git:
    repo = "owner/vault"
    path = "Archive/Machines.md"

    def __init__(self):
        self.trees, self.commits, self.refs, self.prs = {}, {}, {}, []
        self.trees["tree0"] = {self.path: "---\ntags: [personal]\n---\n# Machines\n## vm1\nOriginal.\n## vm2\nOther.\n"}
        self.commits["c0"] = {"tree": "tree0", "parents": []}
        self.refs["master"] = "c0"
        self.lost_reply = False
        self.calls = []

    def request(self, method, url, body=None):
        self.calls.append((method, url))
        u = urlsplit(url)
        path = unquote(u.path)
        args = {k: v[0] for k, v in parse_qs(u.query).items()}
        if method == "GET" and path == "/pulls":
            offset = (int(args.get("page", 1)) - 1) * 100
            return 200, [r for r in self.prs if r["state"] == args["state"] and
                         ("head" not in args or args["head"].split(":", 1)[1] == r["head"]["ref"])][offset:offset + 100]
        if method == "GET" and path.startswith("/pulls/"):
            r = self.prs[int(path.split("/")[2]) - 1]
            return 200, ([{"filename": p} for p in r["paths"]] if path.endswith("/files") else r)
        if method == "GET" and path.startswith("/git/ref/heads/"):
            head = self.refs.get(path.removeprefix("/git/ref/heads/"))
            return (200, {"object": {"sha": head}}) if head else (404, {})
        if method == "GET" and path.startswith("/contents/"):
            ref = args["ref"]
            try:
                text = self.text(self.refs.get(ref, ref), path.removeprefix("/contents/"))
            except KeyError:
                return 404, {}
            return 200, {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        if method == "GET" and path.startswith("/git/commits/"):
            return 200, {"tree": {"sha": self.commits[path.split("/")[-1]]["tree"]}}
        if method == "GET" and path.startswith("/git/trees/"):
            root, _, folder = path.removeprefix("/git/trees/").partition(":")
            if args.get("recursive"):
                rows = [{"path": p, "type": "blob"} for p in self.trees[root]]
            else:
                rows = []
                prefix = folder + "/" if folder else ""
                for p in self.trees[root]:
                    if not p.startswith(prefix):
                        continue
                    component, slash, _ = p[len(prefix):].partition("/")
                    entry = ({"path": component, "mode": "040000", "type": "tree", "sha": root + ":" + prefix + component}
                             if slash else {"path": component, "mode": "100644", "type": "blob", "sha": "blob"})
                    if entry not in rows:
                        rows.append(entry)
            return 200, {"tree": rows}
        if method == "GET" and path.startswith("/compare/"):
            old, head = path.split("/")[-1].split("...")
            while head != old and self.commits[head]["parents"]:
                head = self.commits[head]["parents"][0]
            return 200, {"status": "ahead" if head == old else "diverged"}
        if method == "POST" and path == "/git/trees":
            merged = self.trees[body["base_tree"]] | {r["path"]: r["content"] for r in body["tree"]}
            sha = digest(merged)
            self.trees[sha] = merged
            return 201, {"sha": sha}
        if method == "POST" and path == "/git/commits":
            sha = digest(body)
            self.commits[sha] = body
            return 201, {"sha": sha}
        if method == "POST" and path == "/git/refs":
            branch = body["ref"].removeprefix("refs/heads/")
            assert branch.startswith("knowledge/") and branch not in self.refs
            self.refs[branch] = body["sha"]
            return 201, {}
        if method == "PATCH" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            assert branch.startswith("knowledge/") and not body["force"]
            if self.refs[branch] not in self.commits[body["sha"]]["parents"]:
                return 409, {}
            self.refs[branch] = body["sha"]
            for pr in self.prs:
                if pr["head"]["ref"] == branch:
                    pr["head"]["sha"] = body["sha"]
                    pr["paths"] = self.diff(body["sha"])
            return 200, {}
        if method == "POST" and path == "/pulls":
            branch, n = body["head"], len(self.prs) + 1
            r = {"head": {"ref": branch, "repo": {"full_name": self.repo}, "sha": self.refs[branch]},
                 "base": {"ref": "master"}, "state": "open", "number": n, "html_url": f"https://example.test/pull/{n}",
                 "title": body.get("title", "Manual review"), "paths": self.diff(self.refs[branch]) or [self.path]}
            self.prs.append(r)
            if self.lost_reply:
                self.lost_reply = False
                raise ConnectionError("lost acknowledgement")
            return 201, r
        if method == "GET" and path.startswith("/git/matching-refs/heads/"):
            prefix = path.removeprefix("/git/matching-refs/heads/")
            return 200, [{"ref": "refs/heads/" + ref} for ref in self.refs if ref.startswith(prefix)]
        if method == "DELETE" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            assert branch.startswith("knowledge/")
            self.refs.pop(branch, None)
            return 204, None
        raise AssertionError((method, path))

    def diff(self, ref):
        base = self.trees[self.commits[self.refs["master"]]["tree"]]
        head = self.trees[self.commits[ref]["tree"]]
        return sorted(p for p in base.keys() | head.keys() if base.get(p) != head.get(p))

    def text(self, sha, path):
        return self.trees[self.commits[sha]["tree"]][path]


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "drafts.db"
        self.gh = Git()
        self.route = {"lab": {"vm": self.gh.path}}
        self.p = Proposer(self.gh, folder="Archive")
        self.restart()

    def restart(self):
        self.d = Delivery(self.p, DraftStore(self.db), self.route)

    def stage(self, name, text, now=0):
        r = self.d.resolve("lab", "vm", name)
        return self.d.stage(**r["target"], expected_revision=r["revision"], body=text, now=now)

    def note(self, title="Companion", *, topic="example", body="Verified fact.", now=0, **kwargs):
        return self.d.stage_note(topic, title, body, kwargs.pop("parent", None), kwargs.pop("links", None),
                                 kwargs.pop("aliases", None), now, **kwargs)

    def generic(self, heading="vm1", topic="example"):
        return self.d.resolve(path=self.gh.path, heading=heading, topic=topic)

    def edit(self, r, body, now=0):
        return self.d.stage(**r["target"], expected_revision=r["revision"], body=body, now=now)

    def test_batch_and_open_review(self):
        for i in range(10):
            r = self.stage("vm1", str(i), i)
        topic = r["topic"]
        self.stage("vm2", "B", 12)
        self.assertEqual(self.gh.refs, {"master": "c0"})
        self.restart()
        self.assertEqual(self.d.store.due_topics(12 + IDLE_SECONDS), [topic])
        self.assertEqual(self.d.resolve("lab", "vm", "vm1")["source"], "draft")
        self.d.publish(topic)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(len(self.gh.commits), 2)
        pr = self.gh.prs[0]
        text = self.gh.text(pr["head"]["sha"], self.gh.path)
        self.assertEqual(text, self.gh.text("c0", self.gh.path).replace("Original.", "9").replace("Other.", "B"))
        self.assertEqual(self.gh.refs["master"], "c0")
        self.assertEqual(self.d.resolve("lab", "vm", "vm1")["source"], "review")
        self.assertEqual(self.stage("vm1", "9")["state"], "unchanged")
        self.assertFalse(self.d.store.pending())
        self.stage("vm1", "Follow-up")
        self.d.publish(topic)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(len(self.gh.commits), 3)

    def test_lost_reply_and_new_edit(self):
        topic = self.stage("vm1", "proposed")["topic"]
        self.gh.lost_reply = True
        with self.assertRaises(ConnectionError):
            self.d.publish(topic)
        self.restart()
        self.assertEqual(self.d.resolve("lab", "vm", "vm1")["source"], "publishing")
        self.stage("vm1", "Original.", 2)
        self.d.publish(topic)
        self.assertEqual(len(self.gh.commits), 2)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(self.d.resolve("lab", "vm", "vm1")["body"], "Original.")
        self.d.publish(topic)
        self.assertFalse(self.d.store.pending())

    def test_unmerged_section_and_two_notes_share_review_by_path(self):
        second = "Archive/Disks.md"
        self.route["lab"]["disk"] = second
        self.gh.trees["tree0"][second] = "# Disks\n## drive-a\nEmpty\n"
        self.gh.trees["review-tree"] = self.gh.trees["tree0"].copy()
        self.gh.trees["review-tree"][self.gh.path] += "## vm3\nUnmerged\n"
        self.gh.commits["review-head"] = {"parents": ["c0"], "tree": "review-tree"}
        self.gh.refs["knowledge/manual"] = "review-head"
        _, pr = self.gh.request("POST", "/pulls", {"head": "knowledge/manual"})
        pr["paths"].append(second)
        self.assertEqual(self.stage("vm3", "New machine")["topic"], "manual")
        target = self.d.resolve("lab", "disk", "drive-a")
        self.d.stage(**target["target"], expected_revision=target["revision"], body="New disk", now=1)
        self.d.publish("manual")
        self.assertEqual(len(self.gh.commits), 3)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertIn("New machine", self.gh.text(pr["head"]["sha"], self.gh.path))
        self.assertIn("New disk", self.gh.text(pr["head"]["sha"], second))

    def test_registered_tools_stage_without_direct_writes(self):
        import asyncio

        from knowledge import index, server

        def call(name, **args):
            reply = asyncio.run(server.mcp.call_tool(name, args))
            self.assertFalse(reply.is_error)
            return json.loads(reply.structured_content["result"])

        index_db = self.db.with_name("index.db")
        index.sync(self.db.parent, index_db)
        view = View("c0", (), {}, {"c0": {self.gh.path: b"blob"}},
                    {b"blob": self.gh.text("c0", self.gh.path).encode()}, time.monotonic())
        snapshot = Mock()
        snapshot.current.return_value = view
        with patch.multiple(server, delivery=self.d, proposer=self.p, snapshot=snapshot, DB=str(index_db)):
            tools = asyncio.run(server.mcp.list_tools())
            self.assertEqual({tool.name for tool in tools}, {
                "search", "read", "related", "status", "resolve_target", "propose_note", "propose_edit", "list_proposals",
            })
            with (patch.object(self.d, "lock", None),
                  patch.object(self.gh, "request", side_effect=AssertionError("unexpected forge call"))):
                r = call("resolve_target", project="lab", kind="vm", object_name="vm2")
            args = r["target"] | {"expected_revision": r["revision"]}
            self.assertEqual(call("propose_edit", **args, body="MCP")["state"], "staged")
            self.assertEqual(call("propose_edit", **args, body="MCP")["state"], "unchanged")
            self.assertEqual(call("propose_edit", **args, body="stale")["state"], "conflict")
            self.assertEqual(call("propose_note", topic=r["topic"], title="Test", body="Test")["state"], "staged")
            self.assertEqual(call("propose_edit", topic="test", path=self.gh.path, body="Test")["state"], "conflict")
            status = call("status")
            self.assertEqual(status["routes"], {"lab": ["vm"]})
            self.assertEqual(status["drafts"][0]["state"], "staged")
            self.assertEqual(self.gh.refs, {"master": "c0"})

    def test_unavailable_forge_after_staging(self):
        topic = self.stage("vm1", "durable")["topic"]
        with patch.object(self.gh, "request", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            self.d.publish(topic)
        self.restart()
        self.assertEqual(self.d.store.due_topics(100), [topic])
        self.d.publish(topic)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertIn("durable", self.gh.text(self.gh.prs[0]["head"]["sha"], self.gh.path))

    def test_identical_unmerged_text_is_not_acknowledged_on_a_closed_review(self):
        topic = self.stage("vm1", "one")["topic"]
        self.d.publish(topic)
        self.stage("vm1", "two")
        pr = self.gh.prs[0]
        head = pr["head"]["sha"]
        self.gh.trees[self.gh.commits[head]["tree"]][self.gh.path] = self.gh.text(head, self.gh.path).replace("one", "two")
        prepare = self.d._prepare

        def closed_during_read(batch, parent):
            value = prepare(batch, parent)
            pr["state"] = "closed"
            return value

        with patch.object(self.d, "_prepare", side_effect=closed_during_read), self.assertRaises(ProposalError):
            self.d.publish(topic)
        self.assertTrue(self.d.store.pending())
        self.assertNotIn("two", self.gh.text("c0", self.gh.path))

    def test_cached_commit_rechecks_path_ownership_and_routes(self):
        topic = self.stage("vm1", "buffered")["topic"]
        real = self.gh.request

        def offline(method, url, body=None):
            if method == "POST" and url == "/git/refs":
                raise ConnectionError
            return real(method, url, body)

        with patch.object(self.gh, "request", side_effect=offline), self.assertRaises(ConnectionError):
            self.d.publish(topic)
        self.restart()
        self.gh.refs["knowledge/another"] = "c0"
        _, other = real("POST", "/pulls", {"head": "knowledge/another"})
        with self.assertRaisesRegex(ProposalError, "owns this path"):
            self.d.publish(topic)
        other["state"] = "closed"
        self.route["lab"]["vm"] = "Archive/Elsewhere.md"
        with self.assertRaisesRegex(ProposalError, "route was removed"):
            self.d.publish(topic)
        self.assertTrue(self.d.store.pending())
        self.assertEqual(len(self.gh.prs), 1)

    def test_base_change_before_ref_is_revalidated_on_retry(self):
        topic = self.stage("vm1", "buffered")["topic"]
        batch = self.d.store.freeze(topic)
        self.d._prepare(batch, "c0")
        changed = self.gh.trees["tree0"].copy()
        changed[self.gh.path] = changed[self.gh.path].replace("Original.", "new base value")
        self.gh.trees["moved-tree"] = changed
        self.gh.commits["moved"] = {"parents": ["c0"], "tree": "moved-tree"}
        self.gh.refs["master"] = "moved"
        self.restart()
        with self.assertRaisesRegex(ProposalError, "base changed"):
            self.d.publish(topic)
        with self.assertRaisesRegex(ProposalError, "changed externally"):
            self.d.publish(topic)
        self.assertTrue(self.d.store.pending())
        self.assertEqual(self.gh.refs, {"master": "moved"})

    def _merged_review(self, stage_before_merge):
        topic = self.stage("vm1", "one")["topic"]
        self.d.publish(topic)
        pr = self.gh.prs[0]
        if stage_before_merge:
            self.stage("vm1", "two")
        pr.update(state="closed", merged_at="today")
        self.gh.refs["master"] = pr["head"]["sha"]
        if not stage_before_merge:
            self.stage("vm1", "two")
        else:
            del self.gh.refs[pr["head"]["ref"]]
        self.restart()
        self.d.publish(topic)
        moved, = self.d.store.due_topics(0)
        self.assertNotEqual(topic, moved)
        self.d.publish(moved)
        self.assertFalse(self.d.store.pending())
        self.assertEqual(len(self.gh.prs), 2)
        self.assertNotEqual(pr["head"]["ref"], self.gh.prs[1]["head"]["ref"])
        self.assertIn("two", self.gh.text(self.gh.prs[1]["head"]["sha"], self.gh.path))
        self.assertNotIn("two", self.gh.text(self.gh.refs["master"], self.gh.path))

    def test_stage_before_merge_with_branch_deleted(self):
        self._merged_review(True)

    def test_stage_after_merge_while_branch_exists(self):
        self._merged_review(False)

    def test_mixed_work_coalesces_after_idle_and_restarts(self):
        self.route.clear()
        original = self.gh.text("c0", self.gh.path)
        self.edit(self.generic(), "Updated section.", 2)
        note = self.note(parent=["[[Example hub]]"], aliases=["Fixture"], now=5)
        self.assertEqual(note["state"], "staged")
        self.assertEqual(self.note(parent=["Example hub"], aliases=["Fixture"], now=86405)["state"], "unchanged")
        self.assertTrue(all(method == "GET" for method, _ in self.gh.calls))
        self.restart()
        self.d.publish("example", due_at=5 + IDLE_SECONDS - 1)
        self.assertEqual(self.gh.refs, {"master": "c0"})
        self.d.publish("example", due_at=5 + IDLE_SECONDS)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(len(self.gh.commits), 2)
        self.assertEqual(len(self.gh.trees), 2)
        self.assertEqual(self.gh.calls.count(("POST", "/git/trees")), 1)
        head = self.gh.prs[0]["head"]["sha"]
        self.assertEqual(self.gh.text(head, self.gh.path), original.replace("Original.", "Updated section."))
        self.assertEqual(self.gh.text(head, note["path"]), (
            '---\ncreated: 1970-01-01\nupdated: 1970-01-01\naliases:\n  - "Fixture"\n'
            'parent:\n  - "[[Example hub]]"\nlinks:\ntags:\n  - agent-memory\n---\n# Companion\n\nVerified fact.\n'))
        self.assertNotIn(note["path"], self.gh.trees["tree0"])
        self.assertEqual(self.note(parent=["Example hub"], aliases=["Fixture"], now=999999)["state"], "unchanged")
        self.assertFalse(self.d.store.pending())

    def test_note_reservations_cas_withdrawal_and_external_duplicates(self):
        draft = self.note("Café")
        with self.assertRaisesRegex(ProposalError, "reserves"):
            self.note("CAFE\u0301", topic="other")
        with self.assertRaisesRegex(ProposalError, "stale revision"):
            self.note("Café", body="Another author.")
        revised = self.note("Café", body="Another author.", expected_revision=draft["revision"])
        with self.assertRaisesRegex(ProposalError, "stale revision"):
            self.note("Café", withdraw=True, body=None, expected_revision=draft["revision"])
        with patch.object(self.gh, "request", side_effect=ConnectionError):
            withdrawn = self.note("Café", withdraw=True, body=None, expected_revision=revised["revision"])
            self.assertEqual(withdrawn["state"], "withdrawn")
            self.assertEqual(self.note("Café", withdraw=True, body=None, expected_revision=revised["revision"])["state"],
                             "unchanged")
        self.assertFalse(self.d.store.pending())
        self.note("Café", topic="other")
        self.d.store.freeze("other")
        self.restart()
        with self.assertRaisesRegex(ProposalError, "reserves"):
            self.note("Café")
        with self.assertRaisesRegex(ProposalError, "being delivered"):
            self.note("Café", topic="other", body="Modified")
        self.gh.trees["tree0"]["Archive/Nested/Cafe\u0301.md"] = "Someone else's note."
        with self.assertRaisesRegex(ProposalError, "exists in Git"):
            self.d.publish("other")
        self.assertTrue(self.d.store.pending())
        self.assertEqual(len(self.gh.commits), 1)
        self.assertEqual(self.gh.refs, {"master": "c0"})

    def test_note_checks_other_reviews_including_foreign_prefix(self):
        review = self.gh.trees["tree0"] | {"Archive/COMPANION.md": "Unmerged."}
        self.gh.trees["review-tree"] = review
        self.gh.commits["other-head"] = {"parents": ["c0"], "tree": "review-tree"}
        self.gh.refs["owner-topic"] = "other-head"
        self.gh.request("POST", "/pulls", {"head": "owner-topic"})
        with self.assertRaisesRegex(ProposalError, "already in an open review"):
            self.note()
        self.assertFalse(self.d.store.pending())

    def test_note_publication_recovers_after_lost_ref_then_pr_receipt(self):
        topic = self.note()["topic"]
        request = self.gh.request

        def lost_ref(method, url, body=None):
            result = request(method, url, body)
            if method == "POST" and url == "/git/refs":
                raise ConnectionError("lost ref receipt")
            return result

        with patch.object(self.gh, "request", side_effect=lost_ref), self.assertRaises(ConnectionError):
            self.d.publish(topic)
        frozen = self.d.store.batch(topic)
        self.assertEqual(self.gh.refs["knowledge/example"], frozen["sha"])
        self.restart()
        self.gh.lost_reply = True
        with self.assertRaises(ConnectionError):
            self.d.publish(topic)
        self.restart()
        self.assertEqual(self.d.store.batch(topic)["id"], frozen["id"])
        self.d.publish(topic)
        self.assertEqual(len(self.gh.commits), 2)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(self.note()["state"], "unchanged")
        self.assertFalse(self.d.store.pending())

    def test_new_section_admitted_during_delivery_and_due_separately(self):
        self.edit(self.generic(), "First.")
        request = self.gh.request
        started, resume = Event(), Event()

        def blocked(method, url, body=None):
            if method == "POST" and url == "/git/trees":
                started.set()
                if not resume.wait(10):
                    raise RuntimeError("delivery not released")
            return request(method, url, body)

        with patch.object(self.gh, "request", side_effect=blocked), ThreadPoolExecutor(max_workers=1) as pool:
            delivery = pool.submit(self.d.publish, "example")
            try:
                self.assertTrue(started.wait(5))
                with self.d.lock:
                    r = self.generic()
                    self.assertEqual((r["source"], r["body"]), ("publishing", "First."))
                    self.assertEqual(self.edit(r, "Second.", now=10)["state"], "staged")
            finally:
                resume.set()
            delivery.result(timeout=10)
        pr = self.gh.prs[0]
        self.assertIn("First.", self.gh.text(pr["head"]["sha"], self.gh.path))
        self.assertEqual(self.d.store.due_topics(10 + IDLE_SECONDS - 1), [])
        self.d.publish("example", due_at=10 + IDLE_SECONDS)
        self.assertIn("Second.", self.gh.text(pr["head"]["sha"], self.gh.path))
        self.assertEqual(len(self.gh.prs), 1)

    def test_limits_and_failed_worker_retry(self):
        from knowledge import server

        self.p.max_files = self.p.max_open = 1
        self.edit(self.generic(), "First.")
        with self.assertRaisesRegex(ProposalError, "file limit"):
            self.note()
        self.d.publish("example")
        self.note(topic="another")
        snapshot = Mock()
        with patch.multiple(server, delivery=self.d, snapshot=snapshot):
            server._draft_tick(IDLE_SECONDS)
            self.assertEqual(self.d.store.batch("another")["failure"], "review queue is full")
            self.gh.prs[0]["state"] = "closed"
            with patch.object(self.gh, "request", side_effect=ConnectionError):
                server._draft_tick(IDLE_SECONDS)
            self.assertEqual(self.d.store.batch("another")["failure"], "ConnectionError")
        self.assertEqual(snapshot.wake.set.call_count, 2)
        snapshot.invalidate.assert_not_called()
        self.restart()
        with patch.multiple(server, delivery=self.d, snapshot=snapshot):
            server._draft_tick(IDLE_SECONDS)
        snapshot.invalidate.assert_called_once_with()
        self.assertEqual(len(self.gh.prs), 2)
        self.assertFalse(self.d.store.pending())

    def test_closed_receipt_with_deleted_ref_is_not_recreated(self):
        note = self.note()
        self.gh.lost_reply = True
        with self.assertRaises(ConnectionError):
            self.d.publish(note["topic"])
        pr = self.gh.prs[0]
        pr["state"] = "closed"
        del self.gh.refs[pr["head"]["ref"]]
        self.restart()
        with self.assertRaisesRegex(ProposalError, "review closed"):
            self.d.publish(note["topic"])
        self.assertEqual(self.gh.refs, {"master": "c0"})
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(len(self.gh.commits), 2)
        self.assertTrue(self.d.store.pending())

    def test_pending_topic_will_not_switch_to_another_review(self):
        self.note(topic="example")
        self.gh.refs["knowledge/manual"] = "c0"
        self.gh.request("POST", "/pulls", {"head": "knowledge/manual"})
        with self.assertRaisesRegex(ProposalError, "another review owns"):
            self.generic()
        self.assertEqual(self.generic(topic="empty-topic")["topic"], "manual")
        self.gh.refs["knowledge/third"] = "c0"
        self.gh.request("POST", "/pulls", {"head": "knowledge/third"})
        with self.assertRaisesRegex(ProposalError, "ambiguous"):
            self.generic(topic="empty-topic")

    def test_successor_keeps_related_work_after_merge(self):
        self.edit(self.generic(), "First.")
        self.d.publish("example")
        old = self.gh.prs[0]
        old.update(state="closed", merged_at="today")
        self.gh.refs["master"] = old["head"]["sha"]
        del self.gh.refs["knowledge/example"]
        self.edit(self.generic(), "Second.")
        self.d.publish("example")
        new = self.d.store.current_topic("example")
        self.assertNotEqual(new, "example")
        self.assertEqual(self.note()["topic"], new)
        self.d.publish(new)
        self.d.publish(new)
        self.assertEqual(len(self.gh.prs), 2)
        self.assertIn("Archive/Companion.md", self.gh.prs[1]["paths"])

    def test_pilot_targets_and_byte_scoped_insertion(self):
        original = (f"---\nowner: true\n---\n# Machines\n## {PILOT_PARENT}\n\n"
                    "| ВМ | Description |\n| --- | --- |\n| `vm-fixture` | Lab |\n\n"
                    "### vm-other\nKeep this.\n## Neighbour\nKeep too.\n").replace("\n", "\r\n")
        self.gh.trees["tree0"][PILOT_PATH] = original
        self.p.folder = "01 Архив"
        self.route.clear()
        self.route["code-kvt"] = {"vm": PILOT_PATH}
        for name in ("absent", "VM-FIXTURE", PILOT_PARENT, "vm-fixture\n## Other"):
            with self.assertRaises(ProposalError):
                self.d.resolve("code-kvt", "vm", name)
        with self.assertRaisesRegex(ProposalError, "canonical VM note"):
            self.d.resolve(path=PILOT_PATH, topic="example", heading=PILOT_PARENT)
        with self.assertRaisesRegex(ProposalError, "standalone"):
            self.note("Machine", aliases=["vm-fixture"])
        def target():
            return self.d.resolve("code-kvt", "vm", "vm-fixture")

        for broken in (original.replace(f"## {PILOT_PARENT}", "## Wrong"),
                       original.replace("| `vm-fixture` | Lab |\r\n", "| `vm-fixture` | Lab |\r\n| VM-FIXTURE | Lab2 |\r\n"),
                       original.replace("### vm-other", f"## {PILOT_PARENT}\r\n### vm-other")):
            self.gh.trees["tree0"][PILOT_PATH] = broken
            with self.assertRaises(ProposalError):
                target()
        self.gh.trees["tree0"][PILOT_PATH] = original
        r = target()
        self.assertTrue(r["can_create_child"])
        self.assertEqual(self.edit(r, "")["state"], "unchanged")
        self.assertFalse(self.d.store.pending())
        with self.assertRaisesRegex(ProposalError, "separately verified"):
            self.edit(r, "Not verified.")
        with self.assertRaisesRegex(ProposalError, "placeholder"):
            self.d.stage(**r["target"], expected_revision=r["revision"], body="TODO: Verify later", verified_fact=True)
        staged = self.d.stage(**r["target"], expected_revision=r["revision"], body="Verified fact.", verified_fact=True)
        self.assertEqual(self.edit(target(), "")["state"], "withdrawn")
        self.assertFalse(self.d.store.pending())
        self.d.stage(**r["target"], expected_revision=r["revision"], body="Verified fact.", verified_fact=True)
        self.gh.trees["tree0"][PILOT_PATH] = original.replace("### vm-other", "### vm-fixture\r\nExternal.\r\n### vm-other")
        with self.assertRaisesRegex(ProposalError, "changed externally"):
            self.d.publish(staged["topic"])
        self.assertEqual(len(self.gh.commits), 1)
        self.gh.trees["tree0"][PILOT_PATH] = original
        self.d.publish(staged["topic"])
        head = self.gh.prs[0]["head"]["sha"]
        self.assertEqual(self.gh.text(head, PILOT_PATH), original.replace(
            "### vm-other", "\r\n### vm-fixture\r\nVerified fact.\r\n\r\n### vm-other"))
        self.assertEqual(self.gh.prs[0]["paths"], [PILOT_PATH])

    def test_pilot_rechecks_published_child_even_when_open_review_is_behind(self):
        original = (f"# Machines\n## {PILOT_PARENT}\n\n| VM | Description |\n| --- | --- |\n| vm-fixture | Lab |\n"
                    "\n## Neighbour\nKeep.\n")
        self.gh.trees["tree0"][PILOT_PATH] = original
        self.p.folder = "01 Архив"
        self.route.clear()
        self.route["code-kvt"] = {"vm": PILOT_PATH}
        self.gh.trees["review-tree"] = self.gh.trees["tree0"] | {PILOT_PATH: original.replace("Keep.", "Pending.")}
        self.gh.commits["review-head"] = {"parents": ["c0"], "tree": "review-tree"}
        self.gh.refs["knowledge/manual"] = "review-head"
        self.gh.request("POST", "/pulls", {"head": "knowledge/manual"})
        r = self.d.resolve("code-kvt", "vm", "vm-fixture")
        self.d.stage(**r["target"], expected_revision=r["revision"], body="Verified fact.", verified_fact=True)
        self.gh.trees["external-tree"] = self.gh.trees["tree0"] | {
            PILOT_PATH: original.replace("## Neighbour", "### vm-fixture\nExternal fact.\n## Neighbour"),
        }
        self.gh.commits["external-head"] = {"parents": ["c0"], "tree": "external-tree"}
        self.gh.refs["master"] = "external-head"
        with self.assertRaisesRegex(ProposalError, "changed externally"):
            self.d.publish("manual")
        self.assertEqual(self.gh.refs["knowledge/manual"], "review-head")
        self.assertTrue(self.d.store.pending())

    def test_protected_content_and_symlink_are_not_writable(self):
        request = self.gh.request
        before = self.gh.text("c0", self.gh.path)
        private = "ghp_" + "x" * 32
        self.gh.trees["tree0"][self.gh.path] = before.replace("Original.", private)
        with self.assertRaisesRegex(ProposalError, "credential"):
            self.generic()
        self.gh.trees["tree0"][self.gh.path] = before
        with self.assertRaisesRegex(ProposalError, "credential"):
            self.edit(self.generic(), private)
        with self.assertRaisesRegex(ProposalError, "credential"):
            self.note(aliases=[private])

        def symlink(method, url, body=None):
            status, data = request(method, url, body)
            if url == "/git/trees/tree0:Archive":
                for entry in data["tree"]:
                    if entry["path"] == "Machines.md":
                        entry["mode"] = "120000"
            return status, data

        with patch.object(self.gh, "request", side_effect=symlink), self.assertRaisesRegex(ProposalError, "regular"):
            self.generic()
        self.assertFalse(self.d.store.pending())
        self.assertTrue(all(method == "GET" for method, _ in self.gh.calls))

    def test_nonsection_text_is_not_a_writable_target(self):
        for note in ("# Note\n<!--\n## retired\n-->\n## VM\nLive\n",
                     "# Note\n<pre>\n## retired\n</pre>\n## VM\nLive\n",
                     "\ufeff---\nfield: |\n  ## retired\n---\n# Note\n## VM\nLive\n"):
            with self.subTest(note=note), self.assertRaises(ProposalError):
                section(note, "retired")

    def test_closed_review_is_not_recreated(self):
        topic = self.stage("vm1", "one")["topic"]
        self.d.publish(topic)
        self.stage("vm1", "two")
        self.gh.prs[0]["state"] = "closed"
        with self.assertRaisesRegex(ProposalError, "review closed"):
            self.d.publish(topic)
        self.assertTrue(self.d.store.pending())
        self.assertEqual(len(self.gh.prs), 1)
        with self.assertRaisesRegex(ProposalError, "closed review"):
            self.stage("vm1", "duplicate")

    def test_conflict_retains_batch_while_unrelated_change_survives(self):
        topic = self.stage("vm1", "ours")["topic"]
        before = self.gh.text("c0", self.gh.path)
        self.gh.trees["tree0"][self.gh.path] = before.replace("Original.", "someone else's")
        with self.assertRaisesRegex(ProposalError, "externally"):
            self.d.publish(topic)
        self.assertTrue(self.d.store.pending())
        self.gh.trees["tree0"][self.gh.path] = before.replace("Other.", "neighbour edit")
        self.d.publish(topic)
        self.assertIn("neighbour edit", self.gh.text(self.gh.prs[0]["head"]["sha"], self.gh.path))

    def test_ambiguity_scope_and_markdown(self):
        with self.assertRaises(ProposalError):
            self.d.resolve("unknown", "vm", "vm1")
        with self.assertRaises(ProposalError):
            self.d.resolve("lab", "vm", "absent")
        with self.assertRaisesRegex(ProposalError, "ambiguous"):
            section("# Root\n## A\n### child\n## B\n### child\n", "child")
        with self.assertRaises(ProposalError):
            normalized_body("some text\n## New sibling")
        with self.assertRaises(ProposalError):
            normalized_body("~~~unclosed")
        with self.assertRaisesRegex(ProposalError, "backtick"):
            normalized_body("```bad`info\n## Actual heading\n```\n")
        self.assertEqual(section("## Real#\nFact.\n## Neighbour ##\nKeep.\n", "Real#").body, "Fact.")
        with self.assertRaisesRegex(ProposalError, "no existing"):
            section("## Real#\nFact.\n", "Real")
        with self.assertRaisesRegex(ProposalError, "Setext"):
            section("## VM\nOld\nNeighbour\n---------\nHidden sibling\n", "VM")
        with self.assertRaises(ProposalError):
            normalized_body("  ## Indented heading")
        self.assertEqual(section("## VM\nOld\n   ### Child\nKeep\n", "VM").body, "Old")
        text = "# Root\r\n## VM\r\nOld\r\n\r\n### Child\r\nKeep\r\n"
        self.assertEqual(section(text, "VM").replace(text, "New"), text.replace("Old", "New"))
        text = "# Root\n## VM"
        self.assertEqual(section(text, "VM").replace(text, "New"), text + "\nNew\n")
