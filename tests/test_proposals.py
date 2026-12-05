import datetime
import unittest
from unittest.mock import patch

from knowledge.proposals import ProposalError, Proposer, slugify, validate_topic
from tests.test_delivery import Git


class ProposalValidationTests(unittest.TestCase):
    def setUp(self):
        self.gh = Git()
        self.p = Proposer(self.gh, folder="Archive")
        self.date = datetime.date(2026, 1, 2)

    def test_slug_is_ascii(self):
        self.assertEqual(slugify("Миграция памяти Claude!"), "migratsiya-pamyati-claude")
        self.assertEqual(slugify("Щука"), "shchuka")
        self.assertTrue(slugify("日本語").startswith("topic-"))
        self.assertEqual(slugify("日本語"), slugify("日本語"))
        self.assertTrue(slugify("Проверка Knowledge MCP").isascii())

    def test_note_follows_the_owner_template(self):
        text = self.p.render_note("Сервис", "Первая строка.", ["Example", "[[Сеть]]"], ["Proxy"], ["svc"], self.date)
        self.assertEqual(text, (
            '---\ncreated: 2026-01-02\nupdated: 2026-01-02\naliases:\n  - "svc"\n'
            'parent:\n  - "[[Example]]"\n  - "[[Сеть]]"\nlinks:\n  - "[[Proxy]]"\n'
            "tags:\n  - agent-memory\n---\n# Сервис\n\nПервая строка.\n"))
        text = self.p.render_note("Title", "# Own heading\n\n---\n\nFact.", None, None, None, self.date)
        self.assertIn("aliases:\nparent:\nlinks:\ntags:", text)
        self.assertTrue(text.endswith("---\n# Own heading\n\n---\n\nFact.\n"))

    def test_validation(self):
        for branch in ("master", "main", "feature/x", "knowledge/", "knowledge", "knowledge/../master"):
            with self.assertRaises(ProposalError):
                self.p._guard(branch)
        self.p._guard("knowledge/anything")
        for path in ("Archive/../secret.md", "Archive/.git/hidden.md", "Archive//empty.md", "Other/note.md",
                     "Archive/ note.md", "Archive/back\\slash.md", "Archive/\x00bad.md"):
            with self.assertRaises(ProposalError):
                self.p.note_target(path)
        for title in (" ", " a", "a/b", "a: b", "a.", "\u202eabc", "ф" * 120 + "a", "魔" * 100):
            with self.assertRaises(ProposalError):
                self.p.note_path(title)
        self.assertEqual(self.p.note_path("Cafe\u0301"), "Archive/Café.md")
        for topic in ("", "\rfoo", "secret=" + "z" * 12):
            with self.assertRaises(ProposalError):
                validate_topic(topic)
        for body in ("  ", "---\r\ntags: [manual]\r\n---\r\n", "---\ntags: [manual]", "a\x00b",
                     "token: " + "z" * 12):
            with self.assertRaises(ProposalError):
                self.p.render_note("Title", body, None, None, None, self.date)
        for meta in ("a|b", "test\r", "password=" + "z" * 12):
            with self.assertRaises(ProposalError):
                self.p.render_note("Title", "Prose", [meta], None, None, self.date)
        self.assertEqual(self.gh.calls, [])

    def test_cleanup_needs_two_sightings_and_protects_pending_batches_and_paged_reviews(self):
        for i in range(100):
            self.gh.refs[f"other/{i}"] = "c0"
            self.gh.request("POST", "/pulls", {"head": f"other/{i}"})
        self.gh.refs.update({"knowledge/keep": "c0", "knowledge/gone": "c0", "knowledge/pending": "c0"})
        self.gh.request("POST", "/pulls", {"head": "knowledge/keep"})
        self.assertEqual(self.p.cleanup({"knowledge/pending"}), [])
        self.assertEqual(self.p.cleanup({"knowledge/pending"}), ["knowledge/gone"])
        self.assertIn("knowledge/keep", self.gh.refs)
        self.assertIn("knowledge/pending", self.gh.refs)

    def test_forge_errors_do_not_report_response_text(self):
        with (patch.object(self.gh, "request", return_value=(500, {"message": "unexpected remote content"})),
              self.assertRaisesRegex(ProposalError, r"^GitHub GET failed \(HTTP 500\)$")):
            self.p._call("GET", "/any")
