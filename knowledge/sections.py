"""Resolve existing Markdown sections without letting a draft replace its neighbours."""
import re
from dataclasses import dataclass

from .drafts import revision
from .index import push_heading
from .proposals import MAX_BODY, ProposalError, name_key

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ATX = re.compile(r"^(#{1,6})(?:[ \t]+(.*)|$)")


def headings(text):
    start = 0
    fence = None
    prior_prose = False
    props = bool(re.match(r"^\ufeff?---[ \t]*\r?\n", text))
    for i, line in enumerate(text.splitlines(keepends=True)):
        end = start + len(line)
        raw = line.rstrip("\r\n")
        prior, prior_prose = prior_prose, False
        if props:
            if i and raw.rstrip(" \t") in ("---", "..."):
                props = False
        elif match := FENCE.match(raw):
            marker, tail = match.groups()
            if fence is None:
                if marker.startswith("`") and "`" in tail:
                    raise ProposalError("ambiguous backtick fence needs owner review")
                fence = marker
            elif marker.startswith(fence) and not tail.strip():
                fence = None
        elif fence is None:
            if any(marker in raw for marker in ("<!--", "-->", "%%")):
                raise ProposalError("notes with hidden comments need owner review")
            if re.match(r"^ {0,3}<(?:/?[a-zA-Z][\w-]*(?:[ \t/>]|$)|[?!])", raw):
                raise ProposalError("raw HTML blocks need owner review")
            if prior and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", raw):
                raise ProposalError("a possible Setext heading needs owner review; only ATX sections are writable")
            atx = raw.lstrip(" ") if not raw.startswith("    ") else raw
            if match := ATX.fullmatch(atx):
                title = re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", (match[2] or "").rstrip(" \t"))
                if not title:
                    raise ProposalError("unnamed headings need owner review")
                yield len(match[1]), title, start, end
            else:
                prior_prose = bool(raw.strip())
        start = end


@dataclass(frozen=True)
class Section:
    heading: str
    start: int
    end: int
    body: str

    def replace(self, text, body):
        # Only the prose before the next heading is writable, never its children.
        original = text[self.start:self.end]
        eol = "\r\n" if "\r\n" in text else "\n"
        prefix = original[:len(original) - len(original.lstrip("\r\n"))]
        suffix = original[len(original.rstrip("\r\n")):] if original.strip("\r\n") else eol
        if self.start and text[self.start-1] != "\n":
            prefix = eol + prefix
        return text[:self.start] + prefix + body.replace("\r\n", "\n").replace("\n", eol) + suffix + text[self.end:]


def section(text, name):
    if not name or not name.strip():
        raise ProposalError("a section heading is required")
    entries = list(headings(text))
    stack, matches = [], []
    for i, (level, title, _, start) in enumerate(entries):
        path = push_heading(stack, level, title)
        if level > 1 and name.strip().casefold() in (title.casefold(), path.casefold()):
            end = entries[i+1][2] if i+1 < len(entries) else len(text)
            matches.append(Section(path, start, end, text[start:end].strip("\r\n").replace("\r\n", "\n")))
    if len(matches) != 1:
        if matches:
            raise ProposalError("ambiguous heading; use an exact unambiguous heading path")
        raise ProposalError("no existing section matches; ask the owner before changing the inventory")
    return matches[0]


PILOT_PATH = "01 Архив/Proxmox — ноды и виртуалки.md"
PILOT_PARENT = "ВМ нового парка"
VM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z")


class TargetError(ProposalError):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


def _inventory_rows(text):
    lines = text.splitlines()
    fence, previous, table = None, None, None
    for line in lines:
        if match := FENCE.match(line):
            marker, tail = match.groups()
            if fence is None:
                fence = marker
            elif marker.startswith(fence) and not tail.strip():
                fence = None
            previous = table = None
            continue
        if fence or "|" not in line or line.startswith(("    ", "\t")):
            previous = table = None
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if table and len(cells) == table[0]:
            value = cells[table[1]]
            if value.startswith("`") and value.endswith("`"):
                value = value[1:-1]
            if VM_NAME.fullmatch(value):
                yield value, line
        else:
            table = None
            if previous and len(cells) == len(previous) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                columns = [i for i, c in enumerate(previous) if c.casefold() in ("вм", "vm")]
                if len(columns) > 1:
                    raise TargetError("ambiguous", "inventory has multiple VM columns")
                if columns:
                    table = len(cells), columns[0]
        previous = cells


def _pilot_parent(text):
    entries = list(headings(text))
    parents = [i for i, (level, title, _, _) in enumerate(entries) if level == 2 and title == PILOT_PARENT]
    if len(parents) != 1:
        raise TargetError("ambiguous" if parents else "conflict", "canonical VM parent must exist exactly once")
    i = parents[0]
    end = entries[i + 1][2] if i + 1 < len(entries) else len(text)
    return entries, i, end


def pilot_names(text):
    entries, i, end = _pilot_parent(text)
    names = {name_key(value) for value, _ in _inventory_rows(text[entries[i][3]:end])}
    for level, title, _, _ in entries[i + 1:]:
        if level <= 2:
            break
        if VM_NAME.fullmatch(title):
            names.add(name_key(title))
    return names


def pilot_target(text, name):
    """Use only the canonical parent's direct children and exact VM inventory cells."""
    if not VM_NAME.fullmatch(name):
        raise TargetError("unknown", "provide an exact VM name, not a heading path or prose")
    entries, i, end = _pilot_parent(text)
    stack = []
    for level, title, _, _ in entries[:i + 1]:
        parent = push_heading(stack, level, title)
    rows = [(value, line) for value, line in _inventory_rows(text[entries[i][3]:end]) if name_key(value) == name_key(name)]
    if len(rows) > 1:
        raise TargetError("ambiguous", "VM must occur exactly once in the parent inventory")
    children = []
    for j in range(i + 1, len(entries)):
        level, title, _, offset = entries[j]
        if level <= 2:
            break
        if title.casefold() == name.casefold():
            stop = entries[j + 1][2] if j + 1 < len(entries) else len(text)
            children.append((level, title, offset, stop))
    heading = f"{parent} > {name}"
    if children:
        if len(children) != 1:
            raise TargetError("ambiguous", "multiple matching VM headings under the canonical parent")
        level, title, offset, stop = children[0]
        if level != 3 or title != name:
            raise TargetError("conflict", "a noncanonical heading already uses this VM name")
        return Section(heading, offset, stop, text[offset:stop].strip("\r\n").replace("\r\n", "\n")), None
    if not rows or rows[0][0] != name:
        raise TargetError("unknown", "VM must occur exactly once in the parent inventory with this spelling")
    return Section(heading, end, end, ""), "child:" + revision(heading + "\n" + rows[0][1])


def insert_child(text, target, name, body):
    eol = "\r\n" if "\r\n" in text else "\n"
    before, after = text[:target.start], text[target.start:]
    separator = eol if before.endswith(eol) else eol * 2
    new = before + separator + f"### {name}" + eol + body.replace("\n", eol) + eol * 2 + after
    created, missing = pilot_target(new, name)
    if missing or created.heading != target.heading or created.body != body:
        raise TargetError("conflict", "insertion would not create the intended Markdown section")
    return new


def fact_prose(body):
    text = body.strip()
    return bool(re.search(r"[^\W_]", text)) and not re.fullmatch(
        r"(?:todo|tbd|placeholder|n/a|уточнить|заглушка|нет данных)(?:[.!]|:[^\n]*)?", text, re.IGNORECASE)


def normalized_body(body):
    if len(body) > MAX_BODY:
        raise ProposalError(f"body must be at most {MAX_BODY} chars")
    body = body.strip("\r\n").replace("\r\n", "\n")
    if body.startswith("---\n") or "\r" in body or "\0" in body:
        raise ProposalError("send section prose only, without frontmatter or control characters")
    # An unclosed fence could turn all following headings into literal examples.
    marks = list(headings(body + "\n## End-of-draft sentinel\n"))
    if len(marks) != 1 or marks[0][2] != len(body) + 1:
        raise ProposalError("send section prose only, with balanced code fences and no headings")
    return body
