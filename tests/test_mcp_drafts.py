"""MCP initialize/list_tools/call_tool over stdio with a process-local, GET-only forge."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from knowledge.drafts import DraftStore
from knowledge.sections import PILOT_PARENT, PILOT_PATH
from tests.test_delivery import Git
from tests.test_snapshot import init_repo, record

GENERIC_PATH = "01 Архив/Synthetic.md"
PILOT_TEXT = f"# Machines\n\n## {PILOT_PARENT}\n\n| ВМ | Purpose |\n| --- | --- |\n| `vm-demo` | Training |\n\n## Neighbour\nKeep.\n"


def run_fixture():
    from knowledge import index, server

    class ReadOnlyGit(Git):
        def request(self, method, url, body=None):
            assert method == "GET", "proposal attempted a forge mutation"
            return super().request(method, url, body)

    index.sync(Path(server.DB).parent, server.DB)
    if server.analytics:
        server.analytics.attempt(server.analytics.sync, server.DB, Path(server.DB).parent)
    if server.proposer:
        forge = ReadOnlyGit()
        notes = {PILOT_PATH: PILOT_TEXT, GENERIC_PATH: "# Synthetic\n## Scope\nOriginal.\n"}
        remote = Path(server.DB).parent / "fixture-git"
        forge.refs["master"] = record(forge, init_repo(remote, notes), notes)
        server.proposer.gh = forge
        server.snapshot.remote = str(remote)
        server.snapshot.refresh()
    server.mcp.run(transport="stdio")


class WireTests(unittest.TestCase):
    def run_mcp(self, scenario, *, authorized=True, pilot=False, analytics=False):
        with tempfile.TemporaryDirectory() as tmp:
            if analytics == "broken":
                (Path(tmp) / "analytics").touch()
            params = StdioServerParameters(command=sys.executable, args=["-m", "tests.test_mcp_drafts"], env={
                "KNOWLEDGE_ANALYTICS": str(Path(tmp) / "analytics") if analytics else "",
                "KNOWLEDGE_DB": str(Path(tmp) / "index.db"), "KNOWLEDGE_SEMANTIC": "off",
                "KNOWLEDGE_GITHUB_TOKEN": "local-fixture" if authorized else "",
                "KNOWLEDGE_DRAFT_ROUTES": json.dumps({"code-kvt": {"vm": PILOT_PATH}}) if pilot else "",
            })

            async def run():
                with anyio.fail_after(20):
                    async with stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
                        hello = await mcp.initialize()
                        self.assertIn("Staged is not an opened PR", hello.instructions)
                        tools = (await mcp.list_tools()).tools
                        self.assertEqual({t.name for t in tools}, {
                            "search", "read", "related", "status", "resolve_target",
                            "propose_note", "propose_edit", "list_proposals",
                        } | ({"usage"} if analytics else set()))
                        self.assertEqual({t.name for t in tools if t.annotations.read_only_hint is False},
                                         {"propose_note", "propose_edit"})
                        edit = next(t for t in tools if t.name == "propose_edit")
                        self.assertIn("expected_revision", edit.input_schema["properties"])

                        async def call(tool, **args):
                            result = await mcp.call_tool(tool, args)
                            self.assertFalse(result.is_error, result.content)
                            return json.loads(result.structured_content["result"])

                        await scenario(call)

            anyio.run(run)
            db = Path(tmp) / "drafts.db"
            return DraftStore(db).pending() if db.exists() else None

    def test_broken_analytics_does_not_break_mcp(self):
        async def scenario(call):
            self.assertEqual((await call("search", text="Missing"))["results"], [])
            self.assertIn("record", (await call("status"))["analytics_failures"])
            self.assertEqual(await call("usage"), {"error": "analytics unavailable"})

        self.run_mcp(scenario, authorized=False, analytics="broken")

    def test_analytics_on_wire(self):
        async def scenario(call):
            r = await call("resolve_target", topic="test", path=GENERIC_PATH, heading="Scope")
            await call("propose_edit", **r["target"], expected_revision=r["revision"], body="New prose.")
            await call("search", text="Missing")
            await call("read", path="Missing.md")
            data = await call("usage")
            self.assertEqual(data["failures"], {})
            self.assertEqual(data["search"]["empty"], 1)
            self.assertEqual(data["totals"]["reads"], 0)
            self.assertEqual(data["totals"]["lookups"], 1)
            self.assertEqual(data["totals"]["drafts"], 1)
            self.assertEqual(data, await call("usage"))
        self.run_mcp(scenario, analytics=True)

    def test_generic_and_note_with_no_optional_resolver(self):
        async def scenario(call):
            args = {"topic": "example", "path": GENERIC_PATH, "heading": "Scope"}
            old = await call("propose_edit", topic="example", path=GENERIC_PATH, body="Old whole-note format")
            self.assertIn("whole-note edits are no longer supported", old["error"])
            self.assertEqual((await call("resolve_target", project="code-kvt", kind="vm", object_name="vm-demo"))["state"],
                             "conflict")
            r = await call("resolve_target", **args)
            self.assertEqual(r["body"], "Original.")
            self.assertGreaterEqual(r["snapshot_age_ms"], 0)
            self.assertEqual((await call("status"))["drafts"], [])
            self.assertEqual((await call("propose_edit", **r["target"], expected_revision=r["revision"],
                                         body=r["body"]))["state"], "unchanged")
            self.assertEqual((await call("status"))["drafts"], [])
            a = await call("propose_edit", **r["target"], expected_revision=r["revision"], body="New prose.")
            self.assertEqual(a["state"], "staged")
            b = await call("propose_edit", **r["target"], expected_revision=r["revision"], body="Another author.")
            self.assertEqual(b["state"], "conflict")
            self.assertEqual((await call("propose_edit", **r["target"], expected_revision=a["revision"],
                                         body=r["body"]))["state"], "withdrawn")
            n = await call("propose_note", topic="example", title="Synthetic companion", body="Fact.")
            self.assertEqual(n["state"], "staged")
            self.assertNotIn("pr", n)
            self.assertEqual(await call("list_proposals"), [])
            n = await call("propose_note", topic="example", title="Synthetic companion", withdraw=True,
                           expected_revision=n["revision"])
            self.assertEqual(n["state"], "withdrawn")

        self.assertEqual(self.run_mcp(scenario), [])

    def test_pilot_get_only_and_explicit_fact(self):
        async def scenario(call):
            r = await call("resolve_target", project="code-kvt", kind="vm", object_name="vm-demo")
            self.assertTrue(r["can_create_child"])
            self.assertEqual(r["body"], "")
            self.assertEqual((await call("status"))["drafts"], [])
            args = r["target"] | {"expected_revision": r["revision"]}
            no_fact = await call("propose_edit", **args, body="An unverified observation.")
            self.assertEqual(no_fact["state"], "conflict")
            self.assertEqual((await call("propose_edit", **args, body="", verified_fact=True))["state"], "unchanged")
            self.assertEqual((await call("status"))["drafts"], [])
            child = await call("propose_edit", **args, body="Verified durable fact.", verified_fact=True)
            self.assertEqual(child["state"], "staged")
            self.assertNotIn("pr", child)
            self.assertEqual((await call("propose_note", topic=child["topic"], title="vm-demo", body="Standalone"))["state"],
                             "conflict")
            self.assertEqual((await call("propose_note", topic=child["topic"], title="Another note", body="Fact."))["state"],
                             "staged")
            self.assertEqual(await call("list_proposals"), [])

        drafts = self.run_mcp(scenario, pilot=True)
        self.assertEqual([(r["state"], r["changes"]) for r in drafts], [("staged", 2)])

    def test_no_write_credentials(self):
        async def scenario(call):
            self.assertEqual((await call("status"))["notes"], 0)
            self.assertEqual((await call("propose_note", topic="example", title="Synthetic", body="Fact."))["state"],
                             "disabled")
            self.assertEqual((await call("propose_edit", body="Fact."))["state"], "disabled")

        self.assertIsNone(self.run_mcp(scenario, authorized=False))


if __name__ == "__main__":
    run_fixture()
