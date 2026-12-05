"""Shared proposal validation and GitHub REST operations for the draft worker."""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from .index import SECRET_LINE

FORBIDDEN_TITLE = re.compile(r'[\\/:*?"<>|#^\[\]\n\r\t]')
MAX_BODY = 200_000
LEADING_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*(?:\r?\n|$)")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
BEARER_SECRET = re.compile(r"(?i:\bauthorization[ \t]*:[ \t]*bearer[ \t]+\S{6,})|"
                           r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b")
TOPIC_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
DEFAULT_MAX_OPEN_PRS = 30
# Marks notes that are the agent's memory, not the owner's knowledge. Set only on creation.
AGENT_TAG = "agent-memory"


class ProposalError(Exception):
    """A rejected proposal: the message is meant for the calling agent."""


class GitHub:
    def __init__(self, repo: str, token: str, api: str = "https://api.github.com"):
        self.repo, self.token, self.api = repo, token, api

    def request(self, method: str, path: str, body: dict | None = None):
        """Returns (status, parsed json or None). HTTP errors are returned, not raised."""
        req = urllib.request.Request(
            f"{self.api}/repos/{self.repo}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "knowledge-mcp",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                try:
                    return r.status, json.loads(raw) if raw else None
                except (ValueError, UnicodeError) as exc:
                    raise ProposalError("GitHub returned an invalid response") from exc
        except urllib.error.HTTPError as e:
            with e:
                return e.code, None  # Remote error bodies can include submitted material.


_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
     "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"],
    strict=True,
))


def slugify(topic: str) -> str:
    """ASCII only: GitHub flags non-ASCII branch names as possibly containing hidden characters."""
    slug = "".join(_TRANSLIT.get(c, c) for c in topic.strip().lower())
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")[:50].strip("-")
    return slug or "topic-" + hashlib.sha1(topic.encode()).hexdigest()[:8]


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="/")


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def validate_sensitive(value: str) -> None:
    if SECRET_LINE.search(value) or BEARER_SECRET.search(value) or "PRIVATE KEY" in value:
        raise ProposalError("input looks like it contains a credential: refer to the secret store instead")


def validate_label(value: str) -> None:
    if CONTROL.search(value) or any(unicodedata.category(c) in ("Cf", "Cs") for c in value):
        raise ProposalError("names and metadata must not contain control or invisible format characters")
    validate_sensitive(value)


def validate_topic(topic: str) -> str:
    if not topic.strip() or len(topic) > 160:
        raise ProposalError("name the subject of the proposal (1–160 characters)")
    validate_label(topic)
    slug = slugify(topic)
    # Accept a previously returned server topic (including the pilot's path hash).
    return topic if len(topic) <= 80 and TOPIC_SLUG.fullmatch(topic) else slug


def validate_body(body: str) -> None:
    text = body.strip()
    if not text or len(body) > MAX_BODY:
        raise ProposalError(f"body must be non-empty and at most {MAX_BODY} chars")
    if LEADING_FRONTMATTER.match(text):
        raise ProposalError("body must not include frontmatter; send only the Markdown after the Properties block")
    if CONTROL.search(body.translate({9: None, 10: None, 13: None})):
        raise ProposalError("body must not contain control characters")
    validate_sensitive(body)


class Proposer:
    def __init__(self, gh, prefix="knowledge", base="master", folder="01 Архив",
                 max_open=DEFAULT_MAX_OPEN_PRS, max_files=20, exists=lambda title: False):
        self.gh, self.prefix, self.base, self.folder = gh, prefix, base, folder
        self.max_open, self.max_files, self.exists = max_open, max_files, exists
        self._orphans: set[str] = set()

    def _guard(self, branch: str) -> None:
        """The one rule behind every write: only topic branches, never the base branch."""
        if (branch in (self.base, "master", "main") or not branch.startswith(self.prefix + "/")
                or not TOPIC_SLUG.fullmatch(branch.removeprefix(self.prefix + "/"))):
            raise ProposalError("refusing to write outside managed topic branches")

    def _call(self, method, path, body=None, ok=(200, 201, 204)):
        status, data = self.gh.request(method, path, body)
        if status not in ok:
            raise ProposalError(f"GitHub {method} failed (HTTP {status})")
        return data

    def pages(self, route, **params):
        page = 1
        while True:
            query = urllib.parse.urlencode(params | {"per_page": 100, "page": page})
            rows = self._call("GET", route + "?" + query)
            yield from rows
            if len(rows) < 100:
                break
            page += 1

    def _open_prs(self) -> list[dict]:
        return [p for p in self.pages("/pulls", state="open", base=self.base)
                if p["head"]["ref"].startswith(self.prefix + "/")
                and (p["head"].get("repo") or {}).get("full_name") == self.gh.repo]

    def list_open(self) -> list[dict]:
        return [{"topic": p["head"]["ref"][len(self.prefix) + 1:], "branch": p["head"]["ref"],
                 "pr": p["html_url"], "title": p["title"]} for p in self._open_prs()]

    @staticmethod
    def _names(values, what: str) -> list[str]:
        """Plain note names; [[wrapped]] ones are accepted and unwrapped."""
        if not values:
            return []
        out = []
        for v in [values] if isinstance(values, str) else values:
            validate_label(v)
            v = v.strip()
            if wrapped := re.fullmatch(r"\[\[(.+)\]\]", v):
                v = wrapped[1].strip()
            if not v:
                continue
            if len(v) > 120 or re.search(r"[\[\]\n|#^]", v):
                raise ProposalError(f"{what}: plain note names up to 120 chars, without [ ] | # ^ or line breaks")
            out.append(v)
        if len(out) > 20:
            raise ProposalError(f"{what}: at most 20 entries")
        return out

    def note_path(self, title: str) -> str:
        validate_label(title)
        if (not title or len(title) > 120 or len(title.encode()) > 252 or FORBIDDEN_TITLE.search(title)
                or title.startswith(".") or title.endswith(".") or title != title.strip()):
            raise ProposalError("use a plain note title without path separators, special characters or outer spaces")
        return self.note_target(f"{self.folder}/{unicodedata.normalize('NFC', title)}.md")

    def note_target(self, path: str) -> str:
        validate_label(path)
        if (not path.startswith(self.folder + "/") or not path.endswith(".md") or "\\" in path
                or any(not part or part.startswith(".") or part != part.strip() for part in path.split("/"))):
            raise ProposalError("path must be an existing Markdown note within the configured notes folder")
        return path

    def render_note(self, title, body, parent, links, aliases, date: datetime.date) -> str:
        """The owner's template: created, updated, aliases, parent, links, tags, then `# Title`."""
        validate_body(body)
        parents, links, aliases = (self._names(parent, "parent"), self._names(links, "links"),
                                   self._names(aliases, "aliases"))
        today = date.isoformat()

        def field(key, items, wrap):
            return [f"{key}:"] + [f"  - {json.dumps(f'[[{i}]]' if wrap else i, ensure_ascii=False)}" for i in items]

        head = ["---", f"created: {today}", f"updated: {today}"]
        head += field("aliases", aliases, False) + field("parent", parents, True) + field("links", links, True)
        head += ["tags:", f"  - {AGENT_TAG}", "---"]
        text = body.strip()
        if not re.match(r"#\s+\S", text):  # every note opens with its own title
            text = f"# {title}\n\n{text}"
        return "\n".join(head) + "\n" + text + "\n"

    def _ensure_pr(self, topic: str, branch: str, pr):
        """Open the PR for a topic on its first change. Returns (pr, is_new)."""
        self._guard(branch)
        if pr is not None:
            return pr, False
        status, data = self.gh.request("POST", "/pulls", {
            "title": f"knowledge: {topic.strip()[:80]}", "head": branch, "base": self.base,
            "body": "Changes proposed by an agent through the knowledge MCP server. "
                    "Review the diff, then merge or close; the branch is deleted afterwards.",
        })
        if status == 201:
            return data, True
        # 422: a concurrent agent opened it between our check and now
        pr = next((p for p in self._open_prs() if p["head"]["ref"] == branch), None)
        if pr is None:
            raise ProposalError(f"cannot open review (HTTP {status})")
        return pr, False

    def cleanup(self, protected=()) -> list[str]:
        """Delete topic branches that have no open PR (merged or closed).

        A branch must be seen orphaned on two consecutive runs: a branch created a moment ago
        by a concurrent draft delivery has no PR yet and must not be removed.
        """
        open_heads = {p["head"]["ref"] for p in self._open_prs()}
        refs = self._call("GET", f"/git/matching-refs/heads/{self.prefix}/")
        orphans = {r["ref"][len("refs/heads/"):] for r in refs} - open_heads - set(protected)
        deleted = []
        for branch in orphans & self._orphans:
            self._guard(branch)
            status, _ = self.gh.request("DELETE", f"/git/refs/heads/{_q(branch)}")
            if status in (204, 404, 422):
                deleted.append(branch)
        self._orphans = orphans - set(deleted)
        return deleted
