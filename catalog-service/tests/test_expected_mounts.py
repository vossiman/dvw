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
    answers = [json.dumps({"mounts": ["target=/a"]}).encode(), b"{}", b"not json",
               b'{"mounts": []}']
    monkeypatch.setattr(em.urllib.request, "urlopen",
                        lambda url, timeout: Response(answers.pop(0)))
    cache = em.ExpectedMountsCache("o/r", "https://x", ttl=0.0)
    assert cache.get() == {"/a"}
    assert cache.get() == {"/a"}
    assert cache.get() == {"/a"}
    assert cache.get() == frozenset()  # an explicitly empty list is an answer
    monkeypatch.setattr(em, "fetch", lambda url: (_ for _ in ()).throw(OSError("down")))
    assert em.ExpectedMountsCache("o/r", "https://x", 900.0).get() is None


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


def test_default_list_comes_from_the_newest_commit_with_passing_tests(monkeypatch):
    sha, seen = "a" * 40, []

    def urlopen(url, timeout):
        seen.append(url)
        doc = ({"workflow_runs": [{"head_sha": sha}]} if "api.github.com" in url
               else {"mounts": ["target=/a"]})
        return Response(json.dumps(doc).encode())

    monkeypatch.setattr(em.urllib.request, "urlopen", urlopen)
    assert em.ExpectedMountsCache("o/r", None, 900.0).get() == {"/a"}
    assert "branch=main" in seen[0] and "status=success" in seen[0]
    assert seen[1] == f"https://raw.githubusercontent.com/o/r/{sha}/devcontainer.json"


@pytest.mark.parametrize("runs", [[], [{"head_sha": "main"}], [{}]])
def test_no_qualified_commit_is_unknown(monkeypatch, runs):
    monkeypatch.setattr(em.urllib.request, "urlopen", lambda url, timeout: Response(
        json.dumps({"workflow_runs": runs}).encode()))
    assert em.ExpectedMountsCache("o/r", None, 900.0).get() is None


def test_symlinked_devcontainer_directory_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "devcontainer.json").write_text(json.dumps({"mounts": [f"target={H}.gemini"]}))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".devcontainer").symlink_to(outside)
    assert em.missing_mounts(have(".claude"), EXPECTED, str(checkout))[0].in_repo is None


def test_read_error_in_one_checkout_is_unknown_not_a_failure(tmp_path, monkeypatch):
    src = repo(tmp_path, ".gemini")

    def broken(fd):
        raise OSError(5, "EIO")

    monkeypatch.setattr(em.os, "fstat", broken)
    assert em.missing_mounts(have(".claude"), EXPECTED, src)[0].in_repo is None


def test_nested_mount_listed_first_does_not_hide_the_checkout(monkeypatch, tmp_path):
    from tests.test_resolver import FakeContainer, _inspector

    c = FakeContainer("c1", "n1", "u1", "/workspaces/a", source=repo(tmp_path, ".gemini"))
    c.attrs["Mounts"] = [{"Destination": "/workspaces/a/cache", "Source": "/nowhere"},
                         *c.attrs["Mounts"], *have(".claude")]
    insp = _inspector([c], monkeypatch)
    assert insp.status_many(["a"], None, EXPECTED)[0].missing_mounts[0].in_repo is True


def test_ambiguous_siblings_get_no_mount_advice(monkeypatch):
    from tests.test_resolver import FakeContainer, _inspector

    cs = [FakeContainer(f"c{i}", f"n{i}", f"u{i}", "/workspaces/a") for i in (1, 2)]
    for c in cs:
        c.attrs["Mounts"] += have(".claude")
    row = _inspector(cs, monkeypatch).status_many(["a"], None, EXPECTED)[0]
    assert row.running_siblings == 2 and row.missing_mounts is None


def test_directory_at_the_config_path_leaks_no_descriptor(tmp_path):
    (tmp_path / ".devcontainer" / "devcontainer.json").mkdir(parents=True)
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        assert em.missing_mounts(have(".claude"), EXPECTED, str(tmp_path))[0].in_repo is None
    assert len(os.listdir("/proc/self/fd")) == before


def test_failed_override_fetch_never_logs_the_url(monkeypatch, caplog):
    monkeypatch.setattr(em.urllib.request, "urlopen",
                        lambda url, timeout: Response(b"{}"))
    assert em.ExpectedMountsCache("o/r", "https://x/f?sig=SIGNATURE", 9.0).get() is None
    assert caplog.text and "SIGNATURE" not in caplog.text


def test_stopped_duplicates_get_no_mount_advice(monkeypatch):
    from tests.test_resolver import FakeContainer, _inspector

    def stopped(i, dest):
        c = FakeContainer(f"c{i}", f"n{i}", f"u{i}", dest, status="exited")
        c.attrs["Mounts"] += have(".claude")
        return c

    insp = _inspector([stopped(1, "/workspaces/a"), stopped(2, "/workspaces/a"),
                       stopped(3, "/workspaces/b")], monkeypatch)
    res = {s.id: s for s in insp.status_many(["a", "b"], None, EXPECTED)}
    assert res["a"].liveness == "stopped" and res["a"].missing_mounts is None
    assert len(res["b"].missing_mounts) == 1
