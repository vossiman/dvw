from dvw_tui.client import WindowInfo
from dvw_tui.glyphs import glyph
from dvw_tui.palette import TOKYO
from dvw_tui.render import (
    ACCENT,
    GREEN,
    GREY,
    RED,
    SUBTLE,
    YELLOW,
    age,
    agents_line,
    git_line,
    human_bytes,
    inspect_lines,
    liveness_cell,
    meter,
    state_cell,
    window_label,
)


def test_color_constants_come_from_the_palette():
    # render.py's nine colour constants must be lookups into TOKYO, not
    # literals that can drift from theme.tcss's copy. bg/bg-panel/fg are
    # CSS-only and have no render.py counterpart, so this checks nine, not
    # all twelve ROLES.
    assert ACCENT == TOKYO["accent"]
    assert SUBTLE == TOKYO["subtle"]
    assert GREEN == TOKYO["green"]
    assert RED == TOKYO["red"]
    assert GREY == TOKYO["grey"]
    assert YELLOW == TOKYO["yellow"]


def test_human_bytes():
    assert human_bytes(None) == "—"
    assert human_bytes(512) == "512 B"
    assert human_bytes(2048) == "2.0 KiB"
    assert human_bytes(3 * 1024**3) == "3.0 GiB"

def test_liveness_cell_glyphs_and_styles():
    assert liveness_cell("alive").plain == glyph("●", "running")
    assert liveness_cell("stale").plain == glyph("⚠", "stale")
    assert liveness_cell("stopped").plain == glyph("○", "stopped")
    assert liveness_cell("absent").plain == glyph("✗", "absent")
    assert liveness_cell("whatever").plain == glyph("?", "unknown")
    assert "#9ece6a" in str(liveness_cell("alive").style)


def test_liveness_cell_wide_marks_get_two_spaces():
    # The user-visible bug this task fixes: ⚠ and ⏸ render two cells wide in
    # common terminal fonts, so they need a second space to avoid overdrawing
    # the label. Narrow marks like ● keep a single space.
    assert liveness_cell("stale").plain == "⚠  stale"
    assert liveness_cell("alive").plain == "● running"

def test_meter():
    assert meter(None) == "—"
    bar = meter(50.0)
    assert "50%" in bar and "▰" in bar and "▱" in bar
    assert meter(0.0).count("▰") == 0
    assert meter(100.0).count("▱") == 0

def test_state_cell_shows_attached_suffix():
    text = state_cell("alive", 2)
    assert "⇄ 2" in text.plain
    assert "running" in text.plain


def test_state_cell_no_suffix_when_zero_or_not_running():
    assert "⇄" not in state_cell("alive", 0).plain
    assert "⇄" not in state_cell("stopped", 2).plain
    assert "⇄" not in state_cell("absent", 1).plain


def test_state_cell_stale_shows_suffix():
    assert "⇄ 1" in state_cell("stale", 1).plain


def test_state_cell_outdated_badge():
    assert "⬆" in state_cell("alive", 0, image_current=False).plain


def test_state_cell_no_badge_when_current_or_unknown():
    assert "⬆" not in state_cell("alive", 0, image_current=True).plain
    assert "⬆" not in state_cell("alive", 0, image_current=None).plain


def test_age_formats_minutes_and_hours():
    now = 10_000
    assert age(now - 90, now) == "1m"
    assert age(now - 3600, now) == "1h"
    assert age(now, now) == "0m"


def test_age_formats_days():
    # A leaked flag used to render as e.g. "8801h" — day-scale ages must
    # read as days, hour-scale ones stay hours.
    now = 1_000_000
    assert age(now - 86_400, now) == "1d"
    assert age(now - 90 * 3600, now) == "3d"
    assert age(now - 86_399, now) == "23h"


def test_age_clamps_negative_delta():
    assert age(100, 50) == "0m"


def test_window_label_full():
    now = 10_000
    w = WindowInfo(
        window_id="1",
        name="build",
        active=True,
        activity=now - 120,
        waiting_since=now - 60,
        command="make test",
    )
    label = window_label(w, now)
    plain = label.plain
    assert "❘ build" in plain
    assert "▸ make test" in plain
    assert " *" in plain
    assert "2m" in plain
    assert glyph("⏸", "waiting 1m") in plain


def test_window_label_minimal():
    w = WindowInfo(window_id="2", name="idle", active=False, activity=-1,
                    waiting_since=None, command="")
    label = window_label(w, 10_000)
    plain = label.plain
    assert plain == "❘ idle"
    assert "▸" not in plain
    assert "*" not in plain
    assert "⏸" not in plain


def test_window_label_waiting_glyph_is_spaced():
    now = 10_000
    w = WindowInfo(window_id="3", name="w", active=False, activity=-1,
                    waiting_since=now - 30, command="")
    label = window_label(w, now)
    assert glyph("⏸", "waiting") in label.plain
    assert "⏸waiting" not in label.plain


def test_window_label_waiting_style_is_accent_bold():
    now = 10_000
    w = WindowInfo(window_id="4", name="w", active=False, activity=-1,
                    waiting_since=now - 30, command="")
    label = window_label(w, now)
    # find the span covering the waiting badge and check its style
    idx = label.plain.index("⏸")
    styles = [s.style for s in label.spans if s.start <= idx < s.end]
    assert any("bold" in str(s) and "#7dcfff" in str(s) for s in styles)


def test_agents_line_lists_cli_age_and_cwd():
    now = 1756800000
    agents = [{"cli": "claude", "pid": 1, "started": now - 7800, "cwd": "/workspaces/foo"},
              {"cli": "codex", "pid": 2, "started": now - 300, "cwd": None}]
    assert agents_line(agents, now) == "claude (2h, /workspaces/foo), codex (5m)"


def test_agents_line_none_and_unknown_start():
    assert agents_line([], 0) == "none"
    assert agents_line([{"cli": "claude", "pid": 1, "started": None, "cwd": None}], 0) == "claude"


def test_git_line_formats_branch_counts_and_dirty():
    assert git_line({"branch": "feat/x", "ahead": 2, "behind": 0, "dirty": True}) == "feat/x +2 -0 dirty"
    assert git_line({"branch": "main", "ahead": None, "behind": None, "dirty": False}) == "main clean"
    assert git_line(None) == "unknown"
    assert git_line({"branch": None, "head": "abc1234", "dirty": None}) == "abc1234"


def test_inspect_lines_include_agents_and_git():
    data = {"agents": [{"cli": "claude", "pid": 1, "started": None, "cwd": None}],
            "git": {"branch": "feat/x", "ahead": 1, "behind": 3, "dirty": False},
            "bind_mounts": [{"source": "/a", "destination": "/b", "rw": True}]}
    labels = [k for k, _ in inspect_lines(data, now=0)]
    assert labels.index("agents") < labels.index("mount")
    assert dict(inspect_lines(data, now=0))["agents"] == "claude"
    assert dict(inspect_lines(data, now=0))["git"] == "feat/x +1 -3 clean"


def test_state_cell_shows_missing_mounts_only_when_there_are_some():
    assert "mounts" in state_cell("alive", 0, missing_mounts=1).plain
    assert "mounts" not in state_cell("alive", 0).plain


def test_inspect_lines_name_missing_mounts_and_the_fix():
    pairs = inspect_lines({"missing_mounts": [
        {"target": "/home/codespace/.gemini", "in_repo": True},
        {"target": "/home/codespace/.t3-envs", "in_repo": False},
        {"target": "/opt/home/codespace/x", "in_repo": None}]}, now=0)
    assert [v for k, v in pairs if k == "missing"] == [
        "~/.gemini (recreate)",
        "~/.t3-envs (pull, check devcontainer.json, then recreate)",
        "/opt/home/codespace/x (pull, check devcontainer.json, then recreate)"]
    for unknown in ({}, {"missing_mounts": None}, {"missing_mounts": "x"}):
        assert not [k for k, _ in inspect_lines(unknown, now=0) if k == "missing"]
