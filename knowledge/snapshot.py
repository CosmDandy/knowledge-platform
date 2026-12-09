import base64
import io
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .proposals import ProposalError, name_key

POLL_SECONDS = 30
MAX_AGE_SECONDS = 90


class SnapshotUnavailable(ProposalError):
    state = "unavailable"


def review_file_keys(files):
    return frozenset(name_key(path) for file in files for path in (file["filename"], file.get("previous_filename"))
                     if path)


@dataclass(frozen=True)
class View:
    base: str
    reviews: tuple
    files: dict
    trees: dict
    blobs: dict
    checked_at: float

    def text(self, path, sha):
        blob = self.trees[sha].get(path)
        if blob is None:
            raise ProposalError("target is missing or is not a regular Git file")
        try:
            return self.blobs[blob].decode()
        except UnicodeError as exc:
            raise ProposalError("target must be valid UTF-8 Markdown") from exc

    def age_ms(self):
        return round((time.monotonic() - self.checked_at) * 1000)


class Snapshot:
    def __init__(self, proposer, base_ref, directory, remote, token):
        self.p, self.base_ref = proposer, base_ref
        self.directory, self.remote = Path(directory), remote
        self.env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "2",
                                 "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
                                 "GIT_CONFIG_VALUE_0": "Authorization: Basic " + base64.b64encode(
                                     f"x-access-token:{token}".encode()).decode(),
                                 "GIT_CONFIG_KEY_1": "http.followRedirects", "GIT_CONFIG_VALUE_1": "false"}
        self.wake = threading.Event()
        self._lock = threading.Lock()
        self._generation = 0
        self._ready = -1
        self._view = None

    def invalidate(self):
        with self._lock:
            self._generation += 1
            self.wake.set()

    def current(self):
        with self._lock:
            view = self._view
            if self._ready != self._generation or view is None or view.age_ms() > MAX_AGE_SECONDS * 1000:
                raise SnapshotUnavailable("GitHub snapshot is not ready or is stale; retry after background refresh")
            return view

    def _git(self, *args, data=None):
        return subprocess.run(("git", "--git-dir", str(self.directory), *args), input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env,
                              check=True, timeout=90).stdout

    def _tree(self, sha):
        tree = {}
        for entry in self._git("ls-tree", "-r", "-z", sha, "--", self.p.folder + "/").split(b"\0"):
            if not entry:
                continue
            metadata, path = entry.split(b"\t", 1)
            mode, kind, blob = metadata.split()
            if kind == b"blob" and mode in (b"100644", b"100755") and path.endswith(b".md"):
                tree[path.decode(errors="surrogateescape")] = blob
        return tree

    def _blobs(self, trees, previous):
        needed = {blob for tree in trees.values() for blob in tree.values()}
        blobs = {blob: content for blob, content in previous.items() if blob in needed}
        missing = sorted(needed - blobs.keys())
        if missing:
            out = io.BytesIO(self._git("cat-file", "--batch", data=b"".join(blob + b"\n" for blob in missing)))
            for blob in missing:
                header = out.readline().split()
                if len(header) != 3 or header[:2] != [blob, b"blob"]:
                    raise SnapshotUnavailable("GitHub snapshot is missing a Git blob")
                blobs[blob] = out.read(int(header[2]))
                if out.read(1) != b"\n":
                    raise SnapshotUnavailable("GitHub snapshot has an incomplete Git blob")
        return blobs

    def _refs(self):
        base = self.base_ref(self.p.base)
        reviews = sorted(self.p._open_prs(), key=lambda pr: pr["number"])
        return base, tuple({"number": pr["number"], "html_url": pr["html_url"],
                            "head": {"ref": pr["head"]["ref"], "sha": pr["head"]["sha"]}} for pr in reviews)

    @staticmethod
    def _version(base, reviews):
        return base, tuple((pr["number"], pr["head"]["ref"], pr["head"]["sha"]) for pr in reviews)

    def refresh(self):
        with self._lock:
            generation, previous = self._generation, self._view
        checked_at = time.monotonic()
        base, reviews = self._refs()
        version = self._version(base, reviews)
        if previous is not None and version == self._version(previous.base, previous.reviews):
            view = View(base, reviews, previous.files, previous.trees, previous.blobs, checked_at)
        else:
            old_heads = {pr["number"]: pr["head"]["sha"] for pr in previous.reviews} if previous else {}
            files = {pr["number"]: (previous.files[pr["number"]]
                     if previous and previous.base == base and old_heads.get(pr["number"]) == pr["head"]["sha"]
                     else review_file_keys(self.p.pages(f"/pulls/{pr['number']}/files"))) for pr in reviews}
            commits = {base, *(pr["head"]["sha"] for pr in reviews)}
            trees = {sha: tree for sha, tree in previous.trees.items() if sha in commits} if previous else {}
            if commits - trees.keys():
                if not (self.directory / "HEAD").is_file():
                    self._git("init", "--bare")
                self._git("-c", "maintenance.autoDetach=false", "-c", "gc.autoDetach=false", "fetch",
                          "--depth=1", "--prune", "--no-tags", "--no-recurse-submodules", self.remote,
                          f"+refs/heads/{self.p.base}:refs/snapshot/base",
                          f"+refs/heads/{self.p.prefix}/*:refs/snapshot/reviews/*")
                for sha in commits - trees.keys():
                    trees[sha] = self._tree(sha)
            blobs = self._blobs(trees, previous.blobs if previous else {})
            checked_at = time.monotonic()
            if version != self._version(*self._refs()):
                raise SnapshotUnavailable("GitHub refs changed during snapshot refresh")
            view = View(base, reviews, files, trees, blobs, checked_at)
        with self._lock:
            if generation == self._generation:
                self._view, self._ready = view, generation
