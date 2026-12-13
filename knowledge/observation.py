import json
import re
import time
from datetime import UTC, datetime

import anyio

from .analytics import DAY
from .drafts import revision
from .index import SECRET_LINE
from .proposals import BEARER_SECRET

SENSITIVE = re.compile(
    r"(?i)authorization|bearer\s+|private.key|password|passwd|secret|api.?key|access.?key|credential|"
    r"AKIA[0-9A-Z]{16}|token\b|(?:sk-|xox[baprs]-|glpat-|gh[pousr]_|github_pat_)\S+|://[^/\s]+@|[\w-]{32,}"
)
TOOLS = ("search", "read", "related", "resolve_target", "propose_note", "propose_edit", "list_proposals", "status")


def clean(value):
    if value and re.fullmatch(r"[A-Za-z0-9._:@+ /-]{1,100}", value) and not SENSITIVE.search(value):
        return value
    return None


def actor(ctx, headers):
    params = getattr(ctx.session, "client_params", None)
    info = params.client_info if params else None
    tags = {key: clean(headers.get("x-knowledge-" + key)) for key in ("model", "project", "device")}
    tags["client"] = clean(info.name) if info else None
    tags["version"] = clean(info.version) if info else None
    session = headers.get("x-knowledge-session")
    if session and re.fullmatch("[a-zA-Z0-9_-]{8,128}", session):
        tags["session"] = revision((tags["client"] or "") + ":" + session)
    return tags


def redact(value):
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items() if not SENSITIVE.search(key)}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str) and (SENSITIVE.search(value) or SECRET_LINE.search(value) or BEARER_SECRET.search(value)):
        return "[redacted]"
    return value


class Observer:
    def __init__(self, store, debug=False):
        self.store = store
        self.logs = store.root / "logs"
        self.debug = debug

    def prune(self, now):
        for prefix, ttl in [("requests", 30 * DAY), ("debug", DAY)]:
            for path in self.logs.glob(f"{prefix}-*.jsonl"):
                if path.stat().st_mtime <= now - ttl:
                    path.unlink()

    def log(self, prefix, entry):
        stamp = entry["time"][:13]
        self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.logs / f"{prefix}-{stamp}.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def finish(self, ctx, result, elapsed):
        params = ctx.params or {}
        tool = params.get("name")
        if tool not in TOOLS:
            return
        headers = getattr(ctx.request, "headers", {})
        if headers.get("x-knowledge-probe") == "1":
            return
        tags = actor(ctx, headers)
        args = params.get("arguments") or {}
        raw = ""
        data = None
        state = "error"
        if result and not result.get("isError") and result.get("structuredContent"):
            raw = result["structuredContent"]["result"]
            data = json.loads(raw)
            if isinstance(data, dict):
                state = data.get("state", "error" if "error" in data else "ok")
            else:
                state = "ok"
        size = len(raw.encode())
        at = time.time()
        self.store.attempt(self.store.record, int(at), tags, tool, args, data, state, elapsed, size)
        entry = {
            "time": datetime.fromtimestamp(at, UTC).isoformat(),
            "tool": tool,
            "client": tags["client"],
            "ms": round(elapsed, 2),
            "state": state,
            "bytes": size,
            "section": bool(args.get("heading")),
        }
        if tool == "search" and isinstance(data, dict):
            entry["hits"] = len(data.get("results", []))
            if type(args.get("limit")) is int:
                entry["limit"] = args["limit"]
        self.store.attempt(self.log, "requests", entry)
        if self.debug and data is not None and "error" not in data and state != "error":
            if tool == "search":
                entry["query"] = redact(args.get("text"))
            entry["response"] = redact(data)
            self.store.attempt(self.log, "debug", entry)

    async def __call__(self, ctx, call_next):
        if ctx.method != "tools/call":
            return await call_next(ctx)
        started = time.monotonic()
        result = None
        try:
            result = await call_next(ctx)
            return result
        finally:
            elapsed = (time.monotonic() - started) * 1000
            await anyio.to_thread.run_sync(self.store.attempt, self.finish, ctx, result, elapsed)
