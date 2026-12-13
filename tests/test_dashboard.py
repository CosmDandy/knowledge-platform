import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path

from knowledge.analytics import Analytics
from knowledge.auth import BearerAuth
from knowledge.dashboard import ASSETS, Dashboard
from knowledge.reports import report
from tests.test_auth import TOKEN, inner

PASSWORD = "p" * 48
BASIC = b"Basic " + base64.b64encode(("owner:" + PASSWORD).encode())
BEARER = b"Bearer " + TOKEN.encode()


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Analytics(tmp.name)
        self.index = Path(tmp.name) / "index.db"
        self.app = Dashboard(BearerAuth(inner, TOKEN), self.store, self.index, PASSWORD)

    def request(self, path, auth=BASIC, method="GET", query=b""):
        sent = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "path": path,
            "method": method,
            "query_string": query,
            "headers": [(b"authorization", auth)],
        }

        async def receive():
            await asyncio.Event().wait()

        asyncio.run(self.app(scope, receive, send))
        return sent[0]["status"], dict(sent[0]["headers"]), b"".join(m["body"] for m in sent[1:])

    def test_isolated_credentials_and_routes(self):
        for path in [*ASSETS, "/api/usage"]:
            for auth in (b"", BEARER):
                status, headers, _ = self.request(path, auth)
                self.assertEqual(status, 401)
                self.assertTrue(headers[b"www-authenticate"].startswith(b"Basic"))
            self.assertEqual(self.request(path, method="POST")[0], 405)
        for path in ASSETS:
            status, headers, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertTrue(body)
            self.assertIn(b"frame-ancestors 'none'", headers[b"content-security-policy"])
        self.assertEqual(self.request("/mcp")[0], 401)
        self.assertEqual(self.request("/mcp", BEARER)[0], 200)
        self.assertEqual(self.request("/analytics.db")[0], 401)
        self.assertEqual(self.request("/api/usage")[0], 503)

    def test_filtered_report(self):
        from knowledge import index

        vault = self.index.parent / "vault"
        vault.mkdir()
        (vault / "Note.md").write_text("# Note\nPrivate text.")
        index.sync(vault, self.index)
        self.store.sync(self.index, vault)
        for query in [b"days=oops", b"memory=other", b"parent=missing"]:
            self.assertEqual(self.request("/api/usage", query=query)[0], 400)
        status, headers, body = self.request("/api/usage", query=b"days=7&memory=owner&parent=Note")
        self.assertEqual(status, 200)
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertEqual(json.loads(body), report(self.store, self.index, days=7, memory="owner", parent="Note"))
        self.assertNotIn(b"Private text", body)
