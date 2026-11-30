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
_FILES = (".devcontainer/devcontainer.json", ".devcontainer.json")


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


def fetch(url: str) -> frozenset[str]:
    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT) as resp:  # noqa: S310
        targets = _targets(json.loads(resp.read(_MAX_BYTES)))
    if not targets:
        raise ValueError(f"no mounts in {url}")
    return targets


class ExpectedMountsCache(BackgroundCache[frozenset[str]]):
    def __init__(self, url: str, ttl: float) -> None:
        super().__init__(f"canonical mounts {url}", ttl)
        self._url = url

    def _load(self) -> frozenset[str]:
        return fetch(self._url)


def _repo_targets(source: str | None) -> frozenset[str] | None:
    """Mount targets in the checkout's own devcontainer file, None when unknown.

    The checkout is written from inside the container, so only a regular file
    of bounded size is read and nothing but known targets leaves this module.
    """
    for name in _FILES if source else ():
        try:
            fd = os.open(os.path.join(source, name),
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            try:
                return _targets(json.loads(f.read(_MAX_BYTES)))
            except (ValueError, RecursionError):  # JSONC, or not JSON at all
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
