"""Publish a frozen topic in one fast-forward commit. Never write to the vault or the base branch."""
import base64
import datetime
import hashlib
import json
import threading
from urllib.parse import quote, urlencode

from . import sections
from .drafts import revision
from .index import scrub
from .proposals import (
    ProposalError,
    name_key,
    slugify,
    validate_body,
    validate_label,
    validate_sensitive,
    validate_topic,
)
from .snapshot import review_file_keys


class Delivery:
    def __init__(self, proposer, store, routes, analytics=None):
        self.analytics = analytics
        self.p, self.store, self.routes = proposer, store, routes
        # Admissions resolve and stage one consistent view. The worker locks only queue transitions,
        # not GitHub I/O, so a newer section edit can build on a frozen batch during delivery.
        self.lock = threading.RLock()
        if not isinstance(routes, dict):
            raise TypeError("draft routes must map projects and kinds to existing note paths")
        for kinds in routes.values():
            if not isinstance(kinds, dict) or not kinds:
                raise ValueError("invalid draft route")
            for path in kinds.values():
                proposer.note_target(path)

    def _reviews(self):
        return self.p._open_prs()

    def _review(self, path, default, *, view=None):
        matches = []
        key = name_key(path)
        for pr in view.reviews if view is not None else self._reviews():
            number = pr["number"]
            if pr["head"]["ref"] == default or key in (view.files[number] if view is not None
                                                      else review_file_keys(self.p.pages(f"/pulls/{number}/files"))):
                matches.append(pr)
        if len(matches) > 1:
            raise ProposalError("ambiguous open reviews: " + ", ".join(str(p["number"]) for p in matches))
        return matches[0] if matches else None

    def _text(self, path, ref, *, missing_ok=False):
        url = f"/contents/{quote(path)}?" + urlencode({"ref": ref})
        if missing_ok:
            status, data = self.p.gh.request("GET", url)
            if status == 404:
                return None
            if status != 200:
                raise ProposalError(f"GitHub GET failed (HTTP {status})")
        else:
            data = self.p._call("GET", url)
        if data.get("type") != "file" or data.get("encoding") != "base64":
            raise ProposalError("target must be an existing Markdown file with inline content")
        try:
            return base64.b64decode(data["content"]).decode()
        except (ValueError, UnicodeError) as exc:
            raise ProposalError("target must be valid UTF-8 Markdown") from exc

    def _select(self, path, default, *, implicit=False, view=None, db=None):
        owners = self.store.owners(path, db=db)
        default = self.store.current_topic(default, db=db)
        if implicit and len(owners) == 1:
            default = owners[0][0]
        pr = self._review(path, self.p.prefix + "/" + default, view=view)
        topic = pr["head"]["ref"].removeprefix(self.p.prefix + "/") if pr else default
        if topic != default and any(r["topic"] == default for r in self.store.pending(db=db)):
            raise ProposalError("the requested topic has pending work and another review owns this path")
        self.p._guard(self.p.prefix + "/" + topic)
        if any(owner != topic or (number is not None and (not pr or pr["number"] != number))
               for owner, number in owners):
            raise ProposalError("a pending draft belongs to a different or closed review; inspect status")
        return topic, pr

    def _review_paths(self, number):
        return {f["filename"] for f in self.p.pages(f"/pulls/{number}/files")} if number is not None else set()

    @staticmethod
    def _revision_scope(result):
        identity = [result[key] for key in ("path", "heading", "topic", "number")]
        return "section:" + revision(json.dumps(identity)) + ":"

    def resolve(self, *args, view=None, **kwargs):
        if view is None:
            result, _ = self._resolve(*args, **kwargs)
        else:
            with self.store.read_view() as db:
                result, _ = self._resolve(*args, view=view, db=db, **kwargs)
            result["snapshot_age_ms"] = view.age_ms()
        result["revision"] = self._revision_scope(result) + result["revision"]
        return result

    def _resolve(self, project=None, kind=None, object_name=None, *, path=None, heading=None, topic=None,
                 view=None, db=None):
        implicit = topic is None
        if any(v is not None for v in (project, kind, object_name)):
            if not all((project, kind, object_name)) or path is not None or heading is not None:
                raise ProposalError("choose project, kind and exact object name, or choose path and heading")
            path = self.routes.get(project, {}).get(kind)
            if not path:
                raise ProposalError("no canonical note registered for this project and kind")
            pilot = (project, kind, path) == ("code-kvt", "vm", sections.PILOT_PATH)
            spec = {"mode": "pilot" if pilot else "route", "project": project, "kind": kind,
                    "object_name": object_name}
            default = slugify(project + " " + kind) + "-" + hashlib.sha256(path.encode()).hexdigest()[:10]
        else:
            if not path or not heading or not topic:
                raise ProposalError("use resolve_target with path, heading and topic for a section edit; "
                                    "whole-note replacement is no longer supported")
            self.p.note_target(path)
            if name_key(path) == name_key(sections.PILOT_PATH):
                raise ProposalError("use the code-kvt/vm resolver for the canonical VM note")
            pilot, spec, default = False, {"mode": "section"}, ""
        validate_label(object_name if object_name is not None else heading)
        chosen, pr = self._select(path, validate_topic(topic) if topic is not None else default,
                                  implicit=implicit, view=view, db=db)

        def base_ref():
            return view.base if view is not None else self._ref(self.p.base)

        ref = pr["head"]["sha"] if pr else base_ref()
        read_text = view.text if view is not None else self._text
        if view is None:
            self._regular(self._entry(ref, path))
        text = read_text(path, ref)
        s, missing = sections.pilot_target(text, object_name) if pilot else (
            sections.section(text, object_name if object_name is not None else heading), None)
        if scrub(s.body) != s.body:
            raise ProposalError("section contains protected material")
        validate_sensitive(s.body)
        validate_label(s.heading)
        if missing and pr:
            self._check_child_source(read_text(path, base_ref()), object_name, missing)
        body, source = s.body, "review" if pr else "published"
        base = missing or revision(body)
        batch = self.store.batch(chosen, db=db)
        for r in batch["items"] if batch else []:
            if (r["path"], r["heading"]) == (path, s.heading):
                if base != r["base_revision"] and body != r["body"]:
                    raise ProposalError("frozen draft conflicts with its source; inspect status")
                body, source, base = r["body"], "publishing", revision(r["body"])
                break
        draft = self.store.read(path, s.heading, db=db)
        if draft:
            if draft["base_revision"] != base or draft["topic"] != chosen:
                raise ProposalError("draft conflicts with its source; inspect the pending topic")
            body, source = draft["body"], "draft"
        target = ({"project": project, "kind": kind, "object_name": object_name} if project is not None else
                  {"path": path, "heading": s.heading, "topic": chosen})
        result = {"target": target, "path": path, "heading": s.heading, "body": body,
                  "revision": revision(body) if draft else base, "base_revision": base,
                  "topic": chosen, "source": source, "pr": pr["html_url"] if pr else None,
                  "number": pr["number"] if pr else None, "can_create_child": bool(missing)}
        if project is not None:
            if not pilot:
                result["target"]["object_name"] = s.heading
            if topic is not None:
                result["target"]["topic"] = chosen
        return result, spec

    def stage(self, project=None, kind=None, object_name=None, expected_revision=None, body="", now=0, *,
              path=None, heading=None, topic=None, verified_fact=False):
        if not expected_revision:
            raise ProposalError("whole-note edits are no longer supported; resolve a section and supply expected_revision")
        body = sections.normalized_body(body)
        if body.strip():
            validate_body(body)
        r, spec = self._resolve(project, kind, object_name, path=path, heading=heading, topic=topic)
        scope = self._revision_scope(r)
        if not expected_revision.startswith(scope):
            raise ProposalError("target or review changed; resolve the section again")
        if (r["base_revision"].startswith("child:") and body and revision(body) != r["revision"]
                and (not verified_fact or not sections.fact_prose(body))):
            raise ProposalError("creation requires a separately verified durable fact, not an inventory entry or placeholder")
        result = self.store.stage(path=r["path"], heading=r["heading"], topic=r["topic"], pr=r["number"],
                                  base_revision=r["base_revision"], expected_revision=expected_revision.removeprefix(scope),
                                  body=body, now=now, spec=spec, max_files=self.p.max_files,
                                  review_paths=self._review_paths(r["number"]))
        current = r["base_revision"] if result == "withdrawn" else r["revision"] if result == "unchanged" else revision(body)
        return {"state": result, "path": r["path"], "heading": r["heading"], "topic": r["topic"],
                "revision": scope + current}

    @staticmethod
    def _note_name(path):
        return name_key(path.rsplit("/", 1)[-1][:-3])

    def stage_note(self, topic, title, body, parent, links, aliases, now, *, expected_revision=None, withdraw=False):
        requested = validate_topic(topic)
        path = self.p.note_path(title)
        if name_key(path) == name_key(sections.PILOT_PATH):
            raise ProposalError("the canonical VM note is not a new-note target")
        name = self._note_name(path)
        title = path.rsplit("/", 1)[-1][:-3]
        absent = "absent:" + revision(name)
        row = self.store.note_reservation(name)
        receipt = self.store.note_receipt(name)
        if withdraw:
            if body is not None or not expected_revision:
                raise ProposalError("withdrawal requires expected_revision and no body")
            if receipt or (row and row["frozen"]):
                raise ProposalError("only an unfrozen draft can be withdrawn")
            if not row:
                return {"state": "unchanged", "path": path, "topic": requested, "revision": absent}
            text, fingerprint = "", None
        else:
            if body is None:
                raise ProposalError("provide nonempty Markdown for the new note")
            first = row["first_at"] if row else now
            date = datetime.datetime.fromtimestamp(first, datetime.UTC).date()
            text = self.p.render_note(title, body.replace("\r\n", "\n"), parent, links, aliases, date)
            fingerprint = revision(text.split("\n", 3)[3])  # omit created/updated, so retries across days match
        if receipt:
            if requested in (receipt["topic"], receipt["requested_topic"]) and fingerprint == receipt["fingerprint"]:
                return {"state": "unchanged", "path": path, "topic": receipt["topic"]}
            raise ProposalError("this note name is reserved by an earlier delivery; inspect the review")
        if row:
            if path != row["path"] or requested not in (row["topic"], row["spec"]["requested_topic"]):
                raise ProposalError("another draft reserves this note name")
            if fingerprint == row["spec"]["fingerprint"]:
                return {"state": "unchanged", "path": path, "topic": row["topic"], "revision": revision(row["body"])}
            if row["frozen"]:
                raise ProposalError("note creation is being delivered; wait for its review before editing")
        labels = []
        if withdraw:
            chosen, number = self.store.owners(path)[0]
        else:
            chosen, pr = self._select(path, row["topic"] if row else requested)
            number = pr["number"] if pr else None
            base = self._ref(self.p.base)
            if self.p.exists(title):
                raise ProposalError("a note with this name is already indexed")
            parent_ref = pr["head"]["sha"] if pr else base
            self._assert_new_names({name}, base, parent_ref)
            self._notes_directory(parent_ref)
            labels = [name_key(value) for value in (title, *self.p._names(aliases, "aliases"))
                      if sections.VM_NAME.fullmatch(value)]
            self._check_pilot_notes(set(labels), base)
        spec = {"name": name, "fingerprint": fingerprint, "pilot_labels": labels,
                "requested_topic": row["spec"]["requested_topic"] if row else requested}
        state = self.store.stage(path=path, heading="", topic=chosen, base_revision=absent,
                                 expected_revision=expected_revision or absent, body=text,
                                 now=now, pr=number, spec=spec, max_files=self.p.max_files,
                                 review_paths=() if withdraw else self._review_paths(number))
        return {"state": state, "path": path, "topic": chosen,
                "revision": absent if state == "withdrawn" else revision(text)}

    def _assert_new_names(self, names, base, parent):
        def duplicate(path):
            return path.casefold().endswith(".md") and self._note_name(path) in names

        for ref in dict.fromkeys((base, parent)):
            tree = self.p._call("GET", f"/git/commits/{ref}")["tree"]["sha"]
            entries = self.p._call("GET", f"/git/trees/{tree}?recursive=1")
            if entries.get("truncated"):
                raise ProposalError("cannot verify unique note names: repository tree is truncated")
            if any(duplicate(e["path"]) for e in entries["tree"]):
                raise ProposalError("a note with this name already exists in Git")
        for pr in self.p.pages("/pulls", state="open", base=self.p.base):
            if any(duplicate(f["filename"]) for f in self.p.pages(f"/pulls/{pr['number']}/files")):
                raise ProposalError("a note with this name is already in an open review")

    def _check_pilot_notes(self, labels, base):
        path = self.routes.get("code-kvt", {}).get("vm")
        if path == sections.PILOT_PATH and labels and labels & sections.pilot_names(self._text(path, base)):
            raise ProposalError("known VMs use the canonical section, not standalone notes")

    def _notes_directory(self, parent):
        if self._entry(parent, self.p.folder)["type"] != "tree":
            raise ProposalError("new notes require an existing Git notes directory")

    def _ref(self, branch):
        status, data = self.p.gh.request("GET", "/git/ref/heads/" + quote(branch))
        if status == 404:
            if branch == self.p.base:
                raise ProposalError("configured base branch not found")
            return None
        if status != 200:
            raise ProposalError(f"cannot read branch: HTTP {status}")
        return data["object"]["sha"]

    def _prepare(self, batch, parent):
        self._check_creations(batch, parent)
        changes = {}
        for r in batch["items"]:
            changes.setdefault(r["path"], []).append(r)
        tree = []
        for path, rows in changes.items():
            if not rows[0]["heading"]:
                if len(rows) != 1:
                    raise ProposalError("note creation cannot overlap a section edit")
                tree.append({"path": path, "mode": "100644", "type": "blob", "content": rows[0]["body"]})
                continue
            entry = self._regular(self._entry(parent, path))
            original = text = self._text(path, parent)
            for row in rows:
                spec = json.loads(row.get("spec", "{}"))
                pilot = spec.get("mode") == "pilot"
                if pilot:
                    s, missing = sections.pilot_target(text, spec["object_name"])
                else:
                    s, missing = sections.section(text, row["heading"]), None
                if s.heading != row["heading"]:
                    raise ProposalError("canonical heading changed; draft retained")
                expected = row["base_revision"]
                if expected.startswith("child:"):
                    if missing != expected:
                        raise ProposalError("VM inventory or child changed externally; draft retained")
                    text = sections.insert_child(text, s, spec["object_name"], row["body"])
                else:
                    if not missing and s.body == row["body"]:
                        continue
                    if missing or revision(s.body) != expected:
                        raise ProposalError("section changed externally; draft retained")
                    text = s.replace(text, row["body"])
                    check, _ = (sections.pilot_target(text, spec["object_name"]) if pilot
                                else (sections.section(text, row["heading"]), None))
                    if check.body != row["body"]:
                        raise ProposalError("replacement would change the Markdown section boundary")
            if text != original:
                tree.append({"path": path, "mode": entry["mode"], "type": "blob", "content": text})
        if not tree:
            return None
        base_tree = self.p._call("GET", f"/git/commits/{parent}")["tree"]["sha"]
        new_tree = self.p._call("POST", "/git/trees", {"base_tree": base_tree, "tree": tree})["sha"]
        stamp = datetime.datetime.fromtimestamp(min(r["first_at"] for r in batch["items"]), datetime.UTC).isoformat()
        author = {"name": "Knowledge MCP", "email": "knowledge-mcp@users.noreply.github.com", "date": stamp}
        sha = self.p._call("POST", "/git/commits", {"tree": new_tree, "parents": [parent], "author": author,
                           "committer": author, "message": f"knowledge: update {batch['topic']}\n\nDraft: {batch['id']}"})["sha"]
        self.store.prepared(batch["topic"], parent, sha)
        return sha

    def _entry(self, parent, path):
        sha = self.p._call("GET", f"/git/commits/{parent}")["tree"]["sha"]
        parts = path.split("/")
        for i, component in enumerate(parts):
            data = self.p._call("GET", f"/git/trees/{sha}")
            entry = next((e for e in data["tree"] if e["path"] == component), None)
            if not entry or (i < len(parts) - 1 and entry["type"] != "tree"):
                raise ProposalError("target path is missing or not a Git directory")
            sha = entry["sha"]
        return entry

    @staticmethod
    def _regular(entry):
        if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
            raise ProposalError("target is not a regular Git file")
        return entry

    def _contains(self, head, commit):
        if not head or not commit:
            return False
        if head == commit:
            return True
        return self.p._call("GET", f"/compare/{commit}...{head}")["status"] in ("identical", "ahead")

    def _check_paths(self, items, branch):
        legacy = {path for kinds in self.routes.values() for path in kinds.values()}
        for row in items:
            path = self.p.note_target(row["path"])
            spec = json.loads(row.get("spec", "{}"))
            if not row["heading"] and (self.p.note_path(path.rsplit("/", 1)[-1][:-3]) != path
                                       or spec.get("name") != self._note_name(path)):
                raise ProposalError("new note is outside the configured creation scope")
            mode = spec.get("mode")
            if mode in ("route", "pilot"):
                if self.routes.get(spec["project"], {}).get(spec["kind"]) != path:
                    raise ProposalError("draft route was removed")
            elif row["heading"] and mode != "section" and path not in legacy:
                raise ProposalError("draft route was removed")
            if name_key(path) == name_key(sections.PILOT_PATH) and mode != "pilot":
                raise ProposalError("the canonical VM note requires a pilot target")
        targets = {name_key(r["path"]) for r in items}
        for pr in self._reviews():
            if pr["head"]["ref"] == branch:
                continue
            for f in self.p.pages(f"/pulls/{pr['number']}/files"):
                if targets.intersection((name_key(f["filename"]), name_key(f.get("previous_filename") or ""))):
                    raise ProposalError("another review now owns this path")

    @staticmethod
    def _check_child_source(text, name, expected):
        _, missing = sections.pilot_target(text, name)
        if missing != expected:
            raise ProposalError("VM inventory or child changed externally; draft retained")

    def _check_creations(self, batch, parent):
        notes = [json.loads(r["spec"]) for r in batch["items"] if not r["heading"]]
        children = [r for r in batch["items"] if r["base_revision"].startswith("child:")]
        if not (notes or children):
            return
        base = self._ref(self.p.base)
        if notes:
            self._assert_new_names({r["name"] for r in notes}, base, parent)
            self._notes_directory(parent)
            self._check_pilot_notes({label for r in notes for label in r.get("pilot_labels", [])}, base)
        if children:
            text = self._text(sections.PILOT_PATH, base)
            for row in children:
                self._check_child_source(text, json.loads(row["spec"])["object_name"], row["base_revision"])

    def _closed(self, branch):
        owner = self.p.gh.repo.split("/")[0]
        return (r for r in self.p.pages("/pulls", state="closed", head=owner + ":" + branch, base=self.p.base)
                if (r["head"].get("repo") or {}).get("full_name") == self.p.gh.repo)

    def _get_review(self, number, branch):
        pr = self.p._call("GET", f"/pulls/{number}")
        if (pr["head"]["ref"] != branch or pr["base"]["ref"] != self.p.base
                or (pr["head"].get("repo") or {}).get("full_name") != self.p.gh.repo):
            raise ProposalError("review target changed")
        return pr

    def _finish(self, topic, pr=None):
        with self.lock:
            if self.analytics:
                self.analytics.attempt(self.analytics.finished, self.store, topic, pr)
            self.store.finish(topic, pr)

    def _next_batch(self, topic):
        # Retry against the new base on the next tick, under the moved topic's failure record.
        with self.lock:
            self.store.after_merge(topic)

    def publish(self, topic, *, due_at=None):
        with self.lock:
            if due_at is not None and topic not in self.store.due_topics(due_at):
                return
            batch = self.store.freeze(topic)
            if batch and self.analytics:
                self.analytics.attempt(self.analytics.batch, batch["items"], None, True)
        if not batch:
            return
        branch = self.p.prefix + "/" + topic
        self.p._guard(branch)
        head = self._ref(branch)
        pr = None
        if batch["pr"]:
            pr = self._get_review(batch["pr"], branch)
            if pr["state"] != "open":
                if not pr.get("merged_at"):
                    raise ProposalError("review closed; draft retained")
                if self._contains(pr["head"]["sha"], batch["sha"]):
                    self._finish(topic, pr["number"])
                    return True
                self._next_batch(topic)
                return True
        else:
            open_prs = list(self._reviews())
            pr = next((p for p in open_prs if p["head"]["ref"] == branch), None)
            if pr:
                pr = self._get_review(pr["number"], branch)
                with self.lock:
                    self.store.bind(topic, pr["number"])
                if pr["state"] != "open":
                    raise ProposalError("review changed during delivery; will check again")
            else:
                previous = next(self._closed(branch), None)
                if previous:
                    if not previous.get("merged_at"):
                        raise ProposalError("review closed; draft retained")
                    if self._contains(previous["head"]["sha"], batch["sha"]):
                        self._finish(topic, previous["number"])
                        return True
                    if not head or previous["head"]["sha"] == head:
                        self._next_batch(topic)
                        return True
                    raise ProposalError("branch changed after its review merged; draft retained")
                if head and not self._contains(head, batch["sha"]):
                    raise ProposalError("branch exists without an open review")
                if len(open_prs) >= self.p.max_open:
                    raise ProposalError("review queue is full")
        if pr and self._contains(pr["head"]["sha"], batch["sha"]):
            # The batch already landed. Record its receipt, even if a later path/limit change
            # would prevent sending the same batch today.
            self._finish(topic, pr["number"])
            return True
        paths = self._review_paths(pr["number"] if pr else None)
        targets = {r["path"] for r in batch["items"]}
        if len(paths | targets) > self.p.max_files:
            raise ProposalError("review file limit exceeded")
        self._check_paths(batch["items"], branch)
        if not batch["sha"]:
            parent = head or self._ref(self.p.base)
            sha = self._prepare(batch, parent)
            if not sha:
                # Identical on a snapshot is not the same as acknowledged by a live review.
                if pr:
                    confirmed = self._get_review(pr["number"], branch)
                    if confirmed["state"] != "open" or confirmed["head"]["sha"] != parent:
                        raise ProposalError("review changed before acknowledgement; draft retained")
                elif self._ref(self.p.base) != parent:
                    raise ProposalError("base changed before acknowledgement; draft retained")
                self._finish(topic)
                return
        else:
            parent, sha = batch["parent"], batch["sha"]
        if not self._contains(head, sha):
            self._check_creations(batch, parent)
        if head is None and not pr:
            if self._ref(self.p.base) != parent:
                self.store.prepared(topic, None, None)
                raise ProposalError("base changed before publication; will recheck the section")
            self.p._call("POST", "/git/refs", {"ref": "refs/heads/" + branch, "sha": sha})
        elif head == parent:
            if pr:
                current = self._get_review(pr["number"], branch)
                if current["state"] != "open" or current["head"]["sha"] != parent:
                    raise ProposalError("review changed before publication; draft retained")
            if self._ref(branch) != parent:
                raise ProposalError("branch changed before publication; draft retained")
            self.p._call("PATCH", "/git/refs/heads/" + quote(branch), {"sha": sha, "force": False})
        elif not self._contains(head, sha):
            raise ProposalError("branch changed during publication; draft retained")
        if not pr:
            self._check_paths(batch["items"], branch)
            self._check_creations(batch, parent)
            # Do not recreate a review which closed between ref publication and PR creation.
            if next(self._closed(branch), None):
                raise ProposalError("review closed during publication; draft retained")
        pr, _ = self.p._ensure_pr(topic, branch, pr)
        confirmed = self._get_review(pr["number"], branch)
        with self.lock:
            self.store.bind(topic, confirmed["number"])
        if confirmed["state"] != "open" and not confirmed.get("merged_at"):
            raise ProposalError("review closed; draft retained")
        if not self._contains(confirmed["head"]["sha"], sha):
            raise ProposalError("review has not acknowledged the batch commit")
        self._finish(topic, confirmed["number"])
        return True
