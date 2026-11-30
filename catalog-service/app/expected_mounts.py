"""Mounts a workspace should have, read from aicoding's canonical devcontainer.json.

A container keeps the mounts it was created with, so it can run the newest
image and still lack one that was added later. The canonical file is the list,
so a new mount there needs no change here.
"""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.request

from .background_cache import BackgroundCache
from .models import MissingMount

_FETCH_TIMEOUT = 5.0
_MAX_BYTES = 256 * 1024
_TARGET_RE = re.compile(r"(?:^|,)(?:target|destination|dst)=([^,]+)")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_FILES = ((".devcontainer", "devcontainer.json"), (".devcontainer.json",))


def _targets(doc: object) -> frozenset[str]:
    mounts = doc.get("mounts", []) if isinstance(doc, dict) else []
    out = set()
    for m in mounts if isinstance(mounts, list) else []:
        if isinstance(m, dict):
            target = m.get("target")
        else:
            found = _TARGET_RE.search(m) if isinstance(m, str) else None
            target = found[1] if found else None
        if isinstance(target, str) and target.startswith("/"):
            out.add(target)
    return frozenset(out)


def _get_json(url: str) -> object:
    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT) as resp:  # noqa: S310
        return json.loads(resp.read(_MAX_BYTES))


def qualified_url(repo: str) -> str:
    """The file at the newest main commit whose tests passed, the one dvw seeds."""
    doc = _get_json(
        f"https://api.github.com/repos/{repo}/actions/workflows/tests.yml/runs"
        "?branch=main&event=push&status=success&per_page=1")
    sha = doc["workflow_runs"][0]["head_sha"]
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise ValueError(f"GitHub returned an invalid commit: {sha!r}")
    return f"https://raw.githubusercontent.com/{repo}/{sha}/devcontainer.json"


def fetch(url: str) -> frozenset[str]:
    doc = _get_json(url)
    if not isinstance(doc, dict) or not isinstance(doc.get("mounts"), list):
        raise ValueError("the canonical devcontainer.json has no mounts list")
    return _targets(doc)


class ExpectedMountsCache(BackgroundCache[frozenset[str]]):
    def __init__(self, repo: str, url: str | None, ttl: float) -> None:
        # Never the URL: an override may carry an access signature.
        super().__init__(f"canonical mounts of {repo}", ttl)
        self._repo = repo
        self._url = url

    def _load(self) -> frozenset[str]:
        return fetch(self._url or qualified_url(self._repo))


def _open_beneath(root: str, parts: tuple[str, ...]) -> int:
    """Open root/parts without following a symlink below root."""
    base = os.O_RDONLY | os.O_CLOEXEC
    fd = os.open(root, base | os.O_DIRECTORY)
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        flags = base | os.O_NOFOLLOW | (os.O_NONBLOCK if last else os.O_DIRECTORY)
        try:
            child = os.open(part, flags, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def _repo_targets(source: str | None) -> frozenset[str] | None:
    """Mount targets in the checkout's own devcontainer file, None when unknown.

    The checkout is written from inside the container, so only a regular file
    of bounded size inside it is read, and only known targets leave this module.
    """
    for parts in _FILES if source else ():
        try:
            fd = _open_beneath(source, parts)
            try:
                # fdopen of a directory raises without closing the descriptor.
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                with os.fdopen(fd, "rb", closefd=False) as f:
                    return _targets(json.loads(f.read(_MAX_BYTES)))
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):  # JSONC counts as unknown
            return None
    return None


def missing_mounts(
    mounts: list[dict], expected: frozenset[str] | None, source: str | None
) -> list[MissingMount] | None:
    """None when it cannot be told, so "unknown" never shows as a warning.

    A container with none of the expected mounts was not built from the
    canonical file, so there is nothing to compare.
    """
    if not expected:
        return None
    have = {m.get("Destination") for m in mounts}
    if have.isdisjoint(expected):
        return None
    missing = sorted(expected - have)
    if not missing:
        return []
    repo = _repo_targets(source)
    return [
        MissingMount(target=t, in_repo=None if repo is None else t in repo)
        for t in missing
    ]
