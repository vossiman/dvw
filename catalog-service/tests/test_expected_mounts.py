from __future__ import annotations

import json
import os

import pytest

from app import expected_mounts as em
from app.models import MissingMount

H = "/home/codespace/"
EXPECTED = frozenset({H + ".claude", H + ".gemini"})


def have(*names):
    return [{"Destination": H + n, "Type": "bind"} for n in names]


def repo(tmp_path, *names, text=None, rel=".devcontainer/devcontainer.json"):
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps(
        {"mounts": [f"source=x,target={H}{n},type=bind" for n in names]}))
    return str(tmp_path)


def test_complete_container_reports_nothing_missing():
    assert em.missing_mounts(have(".claude", ".gemini"), EXPECTED, None) == []


def test_missing_mount_says_whether_a_recreate_is_enough(tmp_path):
    src = repo(tmp_path, ".claude", ".gemini")
    assert em.missing_mounts(have(".claude"), EXPECTED, src) == [
        MissingMount(target=H + ".gemini", in_repo=True)]
    src = repo(tmp_path, ".claude")
    assert em.missing_mounts(have(".claude"), EXPECTED, src) == [
        MissingMount(target=H + ".gemini", in_repo=False)]


def test_root_level_devcontainer_file_counts(tmp_path):
    src = repo(tmp_path, ".gemini", rel=".devcontainer.json")
    assert em.missing_mounts(have(".claude"), EXPECTED, src)[0].in_repo is True


@pytest.mark.parametrize("expected", [None, frozenset()])
def test_unknown_canonical_list_is_never_a_warning(expected):
    assert em.missing_mounts(have(".claude"), expected, None) is None


def test_container_not_built_from_the_canonical_file_is_not_judged():
    assert em.missing_mounts(have("other"), EXPECTED, None) is None
    assert em.missing_mounts([], EXPECTED, None) is None


@pytest.mark.parametrize("text", ["// jsonc\n{}", "", "[1", "[" * 200_000])
def test_unreadable_repo_file_leaves_the_fix_unknown(tmp_path, text):
    src = repo(tmp_path, text=text)
    assert em.missing_mounts(have(".claude"), EXPECTED, src)[0].in_repo is None


def test_symlink_and_fifo_in_the_checkout_are_not_followed(tmp_path):
    (tmp_path / "real").write_text(json.dumps({"mounts": [f"target={H}.gemini"]}))
    (tmp_path / ".devcontainer").mkdir()
    path = tmp_path / ".devcontainer" / "devcontainer.json"
    path.symlink_to(tmp_path / "real")
    assert em.missing_mounts(have(".claude"), EXPECTED, str(tmp_path))[0].in_repo is None
    path.unlink()
    os.mkfifo(path)
    assert em.missing_mounts(have(".claude"), EXPECTED, str(tmp_path))[0].in_repo is None


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, n):
        return self.body[:n]


def test_fetch_reads_string_and_object_mounts(monkeypatch):
    doc = {"mounts": ["source=${localEnv:HOME}/a,target=/a,type=bind,readonly",
                      {"source": "b", "target": "/b"}, "source=c", 7]}
    monkeypatch.setattr(em.urllib.request, "urlopen",
                        lambda url, timeout: Response(json.dumps(doc).encode()))
    assert em.fetch("https://x") == {"/a", "/b"}


def test_failed_or_empty_fetch_is_unknown_and_keeps_the_last_good_list(monkeypatch):
    answers = [json.dumps({"mounts": ["target=/a"]}).encode(), b"{}", b"not json"]
    monkeypatch.setattr(em.urllib.request, "urlopen",
                        lambda url, timeout: Response(answers.pop(0)))
    cache = em.ExpectedMountsCache("https://x", ttl=0.0)
    assert cache.get() == {"/a"}
    assert cache.get() == {"/a"}
    assert cache.get() == {"/a"}
    monkeypatch.setattr(em, "fetch", lambda url: (_ for _ in ()).throw(OSError("down")))
    assert em.ExpectedMountsCache("https://x", 900.0).get() is None


def test_status_many_reports_missing_mounts(monkeypatch, tmp_path):
    from tests.test_resolver import FakeContainer, _inspector

    bad = FakeContainer("c1", "n1", "u1", "/workspaces/a", source=repo(tmp_path, ".gemini"))
    bad.attrs["Mounts"] += have(".claude")
    good = FakeContainer("c2", "n2", "u2", "/workspaces/b")
    good.attrs["Mounts"] += have(".claude", ".gemini")
    insp = _inspector([bad, good], monkeypatch)
    res = {s.id: s for s in insp.status_many(["a", "b", "gone"], None, EXPECTED)}
    assert res["a"].missing_mounts == [MissingMount(target=H + ".gemini", in_repo=True)]
    assert res["b"].missing_mounts == []
    assert res["gone"].missing_mounts is None
    assert insp.status_many(["a"])[0].missing_mounts is None
