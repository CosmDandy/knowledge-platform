"""MCP server over streamable HTTP.

The vault is read-only. Proposals go through the durable queue to a review branch.
Without KNOWLEDGE_GITHUB_TOKEN the write tools are disabled and reading still works.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import auth, embeddings, index, query, sections
from .analytics import Analytics
from .dashboard import Dashboard
from .delivery import Delivery
from .drafts import DraftStore
from .observation import Observer
from .proposals import DEFAULT_MAX_OPEN_PRS, GitHub, ProposalError, Proposer, name_key, validate_label
from .reports import report
from .snapshot import POLL_SECONDS, Snapshot

VAULT = os.environ.get("KNOWLEDGE_VAULT", "/vault")
DB = os.environ.get("KNOWLEDGE_DB", "/data/knowledge.db")
# Folders to index; the default keeps the diary and the library out of reach of every tailnet node.
INCLUDE = [p.strip() for p in os.environ.get("KNOWLEDGE_INCLUDE", "01 Архив").split(",") if p.strip()]
INTERVAL = int(os.environ.get("KNOWLEDGE_SYNC_INTERVAL", "300"))

# Shown to the client's model whenever the server is connected: what this is and how to use it.
INSTRUCTIONS = """\
BLUF: Main memory layer. Search it before guessing.
CONTENT: Owner's notes and agent memory (agent_memory: true) on projects: hosts, services, people, decisions, reasons.
FIND: search (parent="<project hub>" = one project). read = full note. related = parents, children, links.
WRITE: Only verified durable facts, not diagnostics, copied inventory or session logs.
propose_note stages a new note; propose_edit takes only section prose and a revision from resolve_target.
For code-kvt/vm use the exact canonical VM name; creation of a child needs a separately verified first fact.
Do not guess targets or make standalone VM notes. On conflict, resolve again; never bypass the queue.
Staged is not an opened PR; review is not merged. Use list_proposals for open reviews; search reads the vault."""
mcp = MCPServer("knowledge", instructions=INSTRUCTIONS)
_LOCAL_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_FORGE_READ = ToolAnnotations(readOnlyHint=True)
_DRAFT_WRITE = ToolAnnotations(readOnlyHint=False)
analytics = Analytics(path) if (path := os.environ.get("KNOWLEDGE_ANALYTICS")) else None
if analytics:
    observer = Observer(analytics, os.environ.get("KNOWLEDGE_DEBUG_LOG") == "on")
    mcp.middleware.append(observer)
# Semantic search is opt-in: KNOWLEDGE_SEMANTIC=on loads the model (about 800 MB of RAM); otherwise the
# server is keyword-only and never touches it.
embedder = (embeddings.Embedder(os.environ.get("KNOWLEDGE_MODEL_DIR"))
            if os.environ.get("KNOWLEDGE_SEMANTIC", "off") == "on" else None)


def _title_exists(title: str) -> bool:
    con = query.open_ro(DB)
    try:
        key = name_key(title)
        return any(name_key(row[0]) == key for row in con.execute("SELECT title FROM notes"))
    finally:
        con.close()


def _make_proposer() -> Proposer | None:
    token = os.environ.get("KNOWLEDGE_GITHUB_TOKEN")
    if not token:
        return None
    gh = GitHub(os.environ.get("KNOWLEDGE_GITHUB_REPO", "CosmDandy/knowledge"), token)
    return Proposer(
        gh,
        prefix=os.environ.get("KNOWLEDGE_BRANCH_PREFIX", "knowledge"),
        base=os.environ.get("KNOWLEDGE_BASE_BRANCH", "master"),
        folder=os.environ.get("KNOWLEDGE_NOTES_FOLDER", "01 Архив"),
        max_open=int(os.environ.get("KNOWLEDGE_MAX_OPEN_PRS", DEFAULT_MAX_OPEN_PRS)),
        max_files=int(os.environ.get("KNOWLEDGE_MAX_FILES_PER_PR", "20")),
        exists=_title_exists,
    )


def _make_delivery(proposer):
    if proposer is None:
        return None
    routes = json.loads(os.environ.get("KNOWLEDGE_DRAFT_ROUTES", "").strip() or "{}")
    if routes not in ({}, {"code-kvt": {"vm": sections.PILOT_PATH}}):
        raise ValueError("only the approved code-kvt/vm draft route can be configured")
    return Delivery(proposer, DraftStore(os.path.join(os.path.dirname(DB), "drafts.db")), routes, analytics)


proposer = _make_proposer()
delivery = _make_delivery(proposer)
snapshot = (Snapshot(proposer, delivery._ref, os.path.join(os.path.dirname(DB), "snapshot.git"),
                     f"https://github.com/{proposer.gh.repo}.git", proposer.gh.token) if delivery else None)
# Cleanup and delivery must never change refs concurrently. Admission only uses the queue lock.
_publication_lock = threading.Lock()
_WRITE_OFF = json.dumps({"state": "disabled", "error": "writing is disabled: KNOWLEDGE_GITHUB_TOKEN is not set"})


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _ro(fn, *args):
    con = query.open_ro(DB)
    try:
        return _j(fn(con, *args))
    finally:
        con.close()


@mcp.tool(annotations=_LOCAL_READ)
def search(text: str, limit: int = 10, memory: str = "all", parent: str | None = None) -> str:
    """Find notes by words (BM25). Exact names, hostnames and IPs match literally.

    text: the query. limit: 1-50 (default 10).
    memory: "all" (default), "agent" (only agent notes) or "owner" (only the owner's).
    parent: a project hub note (title, alias or path); searches it and everything under it.
    Each hit has path, title, heading, snippet, agent_memory.
    """
    return _ro(query.search, text, min(limit, 50), memory, "hybrid", embedder, parent)


@mcp.tool(annotations=_LOCAL_READ)
def read(path: str, heading: str | None = None) -> str:
    """Read a note, or one section of it by heading, by its vault-relative path."""
    return _ro(query.read_note, path, heading)


@mcp.tool(annotations=_LOCAL_READ)
def related(path: str) -> str:
    """Parents, children, outgoing links and backlinks of a note."""
    return _ro(query.related, path)


@mcp.tool(annotations=_LOCAL_READ)
def status() -> str:
    """Index health and, when writing is enabled, optional routes, pending topics and delivery failures."""
    result = json.loads(_ro(query.status))
    if delivery:
        result["drafts"] = delivery.store.pending()
        result["routes"] = {project: sorted(kinds) for project, kinds in delivery.routes.items()}
    if analytics:
        result["analytics_failures"] = dict(analytics.failures)
    return _j(result)


if analytics:
    @mcp.tool(annotations=_LOCAL_READ)
    async def usage(view: str = "overview", days: int = 30, project: str = "", parent: str = "",
                    memory: str = "all", path: str = "", offset: int = 0, limit: int = 20) -> str:
        """Usage analytics: overview, notes, library, agents, search or trend. Days in UTC; 0 = all.
        Filter activity by project, notes by parent or memory (owner/agent/all). Search totals are project-wide.
        For notes, use exact path or page by offset and limit (1-100). Session metrics available for 1-90 days.
        """
        try:
            data = await anyio.to_thread.run_sync(report, analytics, DB, days, project, parent, memory)
        except ValueError as exc:
            return _j({"error": str(exc)})
        except sqlite3.Error:
            return _j({"error": "analytics unavailable"})
        if view == "overview":
            return _j({k: data[k] for k in ("totals", "library", "search", "from", "through", "failures")})
        if view == "search":
            return _j({"summary": data[view], "sources": data["sources"]})
        if view not in ("notes", "agents", "library", "trend"):
            return _j({"error": "unknown view"})
        rows = data[view]
        if view == "library":
            return _j(rows)
        if view == "notes" and path:
            rows = [r for r in rows if r["path"] == path]
        start = max(offset, 0)
        return _j({"count": len(rows), "rows": rows[start:start + max(1, min(100, limit))]})


@mcp.tool(annotations=_FORGE_READ)
async def resolve_target(project: str | None = None, kind: str | None = None, object_name: str | None = None,
                         path: str | None = None, heading: str | None = None, topic: str | None = None) -> str:
    """Read exact section prose and revision without staging. Pass project/kind/exact object name for the
    registered pilot, or path/heading/topic for an existing section. Copy target and revision into propose_edit.
    A pilot target with can_create_child and no prose is eligibility, not permission to copy inventory.
    """
    if delivery is None:
        return _WRITE_OFF

    def run():
        return _j(delivery.resolve(project, kind, object_name, path=path, heading=heading, topic=topic,
                                   view=snapshot.current()))

    try:
        return await anyio.to_thread.run_sync(run)
    except ProposalError as exc:
        return _j({"state": getattr(exc, "state", "conflict"), "error": str(exc)})
    except sqlite3.Error:
        return _j({"state": "unavailable", "error": "draft queue unavailable; retry the section lookup"})


async def _draft_call(operation):
    if delivery is None:
        return _WRITE_OFF

    def run():
        with delivery.lock:
            return _j(operation())

    try:
        return await anyio.to_thread.run_sync(run)
    except ProposalError as exc:
        return _j({"state": "conflict", "error": str(exc)})
    except (OSError, sqlite3.Error):
        return _j({"state": "conflict", "error": "proposal source or queue unavailable; inspect status and retry"})


@mcp.tool(annotations=_DRAFT_WRITE)
async def propose_note(topic: str, title: str, body: str | None = None, parent: str | list[str] | None = None,
                       links: list[str] | None = None, aliases: list[str] | None = None,
                       expected_revision: str | None = None, withdraw: bool = False) -> str:
    """Stage a NEW note (not a PR). Use one topic for related edits and notes. Plain title, note prose
    without frontmatter or credentials; parent, links and aliases are optional. Identical retries do not
    reset the clock. To replace or withdraw an unfrozen draft supply its returned revision; for withdrawal
    set withdraw=true and omit body. Outcomes: staged, unchanged, withdrawn, conflict, disabled.
    """
    return await _draft_call(lambda: delivery.stage_note(topic, title, body, parent, links, aliases, int(time.time()),
                                                         expected_revision=expected_revision, withdraw=withdraw))


@mcp.tool(annotations=_DRAFT_WRITE)
async def propose_edit(body: str, topic: str | None = None, path: str | None = None, reason: str | None = None,
                       heading: str | None = None, expected_revision: str | None = None, project: str | None = None,
                       kind: str | None = None, object_name: str | None = None, verified_fact: bool = False) -> str:
    """Stage section prose only (not a PR). Pass the target from resolve_target and expected_revision.
    Whole-note bodies, headings and credentials are not accepted. Restore source prose to withdraw a draft.
    For a missing pilot child, supply nonempty prose and verified_fact=true only after separately verifying
    a new durable fact; empty prose cancels an unfrozen child. Outcomes: staged, unchanged, withdrawn,
    conflict, disabled. On conflict, read again; do not retry against an unread revision.
    """
    def stage():
        if reason is not None:  # compatible legacy field, not persisted or sent to GitHub
            validate_label(reason)
            if len(reason) > 300:
                raise ProposalError("reason must be at most 300 characters")
        return delivery.stage(project, kind, object_name, expected_revision, body, int(time.time()),
                              path=path, heading=heading, topic=topic, verified_fact=verified_fact)

    return await _draft_call(stage)


@mcp.tool(annotations=_FORGE_READ)
async def list_proposals() -> str:
    """Open proposals (one PR per topic) waiting for review."""
    if proposer is None:
        return _WRITE_OFF
    try:
        return _j(await anyio.to_thread.run_sync(proposer.list_open))
    except ProposalError as e:
        return _j({"error": str(e)})
    except OSError:
        return _j({"error": "GitHub unavailable; retry the review lookup"})


def _analytics_tick():
    analytics.attempt(analytics.sync, DB, VAULT)
    analytics.attempt(observer.prune, time.time())
    analytics.attempt(analytics.maintain, time.time())
    if delivery:
        analytics.attempt(analytics.reviews, delivery)


def _maintenance() -> None:
    """Reindex and delete finished topic branches. Logs never contain note text."""
    while True:  # the first pass runs at once: it loads the model and embeds what the quick startup sync left
        # A broad except is deliberate: a failed tick must not kill the thread, the next one retries.
        try:
            started = time.monotonic()
            result = index.sync(VAULT, DB, include=INCLUDE, embedder=embedder)
            if analytics:
                _analytics_tick()
            if result["embedded"]:
                print(f"embedded {result['embedded']} chunks in {time.monotonic() - started:.0f}s",
                      file=sys.stderr, flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"sync failed: {type(e).__name__}", file=sys.stderr, flush=True)
        if proposer:
            try:
                with _publication_lock:
                    protected = ({proposer.prefix + "/" + r["topic"] for r in delivery.store.pending()}
                                 if delivery else set())
                    deleted = proposer.cleanup(protected)
                if deleted:
                    print(f"deleted {len(deleted)} finished topic branches", file=sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"cleanup failed: {type(e).__name__}", file=sys.stderr, flush=True)
        time.sleep(INTERVAL)


def _draft_tick(now: int) -> None:
    for topic in delivery.store.due_topics(now):
        with _publication_lock:
            try:
                changed = delivery.publish(topic, due_at=now)
            except Exception as exc:  # noqa: BLE001 - retry each durable batch independently
                code = str(exc) if isinstance(exc, ProposalError) else type(exc).__name__
                delivery.store.failed(topic, code[:150])
                if snapshot:
                    snapshot.wake.set()
            else:
                if changed and snapshot:
                    snapshot.invalidate()


def _draft_worker() -> None:
    while True:
        try:
            _draft_tick(int(time.time()))
        except Exception as exc:  # noqa: BLE001
            print(f"draft worker failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def _snapshot_worker() -> None:
    while True:
        snapshot.wake.clear()
        try:
            snapshot.refresh()
        except Exception as exc:  # noqa: BLE001
            print(f"snapshot refresh failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        snapshot.wake.wait(POLL_SECONDS)


def _start_draft_workers() -> None:
    if delivery:
        threading.Thread(target=_snapshot_worker, daemon=True).start()
        threading.Thread(target=_draft_worker, daemon=True).start()


def main() -> None:
    index.sync(VAULT, DB, include=INCLUDE)
    if analytics:
        _analytics_tick()
    _start_draft_workers()
    mcp.run(transport="stdio")


def main_http() -> None:
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    result = index.sync(VAULT, DB, include=INCLUDE)  # words first: search works while vectors are still computed
    print(f"indexed {result['total']} notes from {INCLUDE or 'whole vault'}; "
          f"writing {'enabled' if proposer else 'disabled'}; semantic {'on' if embedder else 'off'}",
          file=sys.stderr, flush=True)
    if analytics:
        analytics.attempt(analytics.sync, DB, VAULT)
    threading.Thread(target=_maintenance, daemon=True).start()
    _start_draft_workers()
    host = os.environ.get("KNOWLEDGE_HOST", "127.0.0.1")
    # The port is published on the tailnet address only, and every request needs the bearer token.
    app = mcp.streamable_http_app(
        host=host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if os.environ.get("KNOWLEDGE_AUTH", "on") != "off":
        app = auth.BearerAuth(app, auth.load_token())
    else:
        print("WARNING: auth is off, anyone who reaches the port can read and propose notes",
              file=sys.stderr, flush=True)
    if analytics and (password := os.environ.get("KNOWLEDGE_DASHBOARD_PASSWORD_FILE")):
        try:
            app = Dashboard(app, analytics, DB, auth.load_token(password))
        except (SystemExit, UnicodeError):
            analytics.failures["dashboard"] += 1
            print("analytics dashboard disabled: invalid password file", file=sys.stderr, flush=True)
    config = uvicorn.Config(app, host=host, port=int(os.environ.get("KNOWLEDGE_PORT", "7234")),
                            log_level="info", access_log=False)
    anyio.run(uvicorn.Server(config).serve)


if __name__ == "__main__":
    main_http()
