"""Pure rendering helpers — everything here is testable without a terminal."""

from __future__ import annotations

import time

from rich.text import Text

from .client import WindowInfo, ACTIVITY_REASONS, parse_activity, parse_missing_mounts
from .glyphs import glyph
from .palette import TOKYO

# Colours come from the palette — the single source shared with theme.tcss.
ACCENT = TOKYO["accent"]
SUBTLE = TOKYO["subtle"]
GREEN = TOKYO["green"]
RED = TOKYO["red"]
GREY = TOKYO["grey"]
YELLOW = TOKYO["yellow"]

_LIVENESS = {
    "alive":   ("●", "running", GREEN, False),
    "stale":   ("⚠", "stale",   RED,   True),
    "stopped": ("○", "stopped", GREY,  False),
    "absent":  ("✗", "absent",  RED,   True),
}

def liveness_cell(liveness: str) -> Text:
    mark, label, color, bold = _LIVENESS.get(liveness, ("?", "unknown", GREY, False))
    return Text(glyph(mark, label), style=f"bold {color}" if bold else color)


def state_cell(liveness: str, attached: int = 0,
               image_current: bool | None = None,
               missing_mounts: int = 0) -> Text:
    """liveness_cell plus `⇄ N` for attached clients and `⬆` when the
    container is not on the newest image, `⚠` when it lacks mounts. Tri-state on purpose: None
    (unknown) renders nothing, only an actual False earns the badge."""
    text = liveness_cell(liveness)
    if attached >= 1 and liveness in ("alive", "stale"):
        text.append(f" {glyph('⇄', str(attached))}", style=f"bold {ACCENT}")
    if image_current is False:
        text.append(f" {glyph('⬆', 'outdated')}", style=f"bold {YELLOW}")
    if missing_mounts:
        text.append(f" {glyph('⚠', 'mounts')}", style=f"bold {YELLOW}")
    return text


def human_bytes(n: int | None) -> str:
    if n is None:
        return "—"
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def meter(pct: float | None, width: int = 10) -> str:
    """Compact block meter: '▰▰▰▱▱▱▱▱▱▱  30%'."""
    if pct is None:
        return "—"
    filled = round(max(0.0, min(100.0, pct)) / 100 * width)
    return "▰" * filled + "▱" * (width - filled) + f"  {pct:.0f}%"


def agents_line(agents: list[dict], now: int) -> str:
    """'claude (2h, /workspaces/foo), codex (5m)' or 'none'."""
    if not agents:
        return "none"
    parts = []
    for a in agents:
        details = []
        if a.get("started") is not None:
            details.append(age(int(a["started"]), now))
        if a.get("cwd"):
            details.append(a["cwd"])
        parts.append(f"{a.get('cli', '?')} ({', '.join(details)})" if details else a.get("cli", "?"))
    return ", ".join(parts)


def git_line(git: dict | None) -> str:
    """'feat/x +2 -0 dirty' / 'main clean' / 'abc1234' / 'unknown'."""
    if not git:
        return "unknown"
    name = git.get("branch") or git.get("head")
    if not name:
        return "unknown"
    out = [name]
    if git.get("ahead") is not None and git.get("behind") is not None:
        out.append(f"+{git['ahead']} -{git['behind']}")
    if git.get("dirty") is True:
        out.append("dirty")
    elif git.get("dirty") is False:
        out.append("clean")
    return " ".join(out)


def inspect_lines(data: dict, now: int | None = None) -> list[tuple[str, str]]:
    """(label, value) pairs for the inspect pane, in display order."""
    mem = human_bytes(data.get("mem_bytes"))
    if data.get("mem_limit"):
        mem += f" / {human_bytes(data['mem_limit'])}"
    pairs = [
        ("container", data.get("container_name") or "—"),
        ("status", data.get("status") or "—"),
        ("health", data.get("health") or "—"),
        ("image", data.get("image") or "—"),
        ("started", data.get("started_at") or "—"),
        ("restarts", str(data.get("restart_count", 0))),
        ("cpu", meter(data.get("cpu_pct"))),
        ("memory", f"{meter(data.get('mem_pct'))}   {mem}"),
        ("disk", human_bytes(data.get("disk_bytes"))),
        ("agents", agents_line(data.get("agents") or [], now if now is not None else int(time.time()))),
        ("git", git_line(data.get("git"))),
    ]
    for m in parse_missing_mounts(data.get("missing_mounts")):
        target = m["target"]
        if target.startswith("/home/codespace/"):
            target = "~/" + target.removeprefix("/home/codespace/")
        fix = "recreate" if m.get("in_repo") is True else "pull, check devcontainer.json, then recreate"
        pairs.append(("missing", f"{target} ({fix})"))
    for m in data.get("bind_mounts", []):
        rw = "rw" if m.get("rw", True) else "ro"
        pairs.append(("mount", f"{m['source']} → {m['destination']} ({rw})"))
    return pairs


def age(epoch: int, now: int) -> str:
    """Elapsed time since `epoch` as a compact '<N>m' / '<N>h' / '<N>d'
    string."""
    d = max(0, now - epoch)
    if d >= 86_400:
        return f"{d // 86_400}d"
    return f"{d // 3600}h" if d >= 3600 else f"{d // 60}m"


def window_label(w: WindowInfo, now: int) -> Text:
    """Single-line label for a tmux window row in the tree view.

    `❘ <name>  ▸ <command>` (command omitted when empty), ` *` when active,
    `  <age>` from `activity` (omitted when -1), and `  ⏸ waiting <age>`
    (bold ACCENT) from `waiting_since` when the window is waiting. The gap
    after each glyph comes from `glyph()`, not this function.
    """
    text = Text(glyph("❘", w.name))
    if w.command:
        text.append(f"  {glyph('▸', w.command)}", style=SUBTLE)
    if w.active:
        text.append(" *")
    if w.activity >= 0:
        text.append(f"  {age(w.activity, now)}", style=SUBTLE)
    if w.waiting_since is not None:
        text.append(f"  {glyph('⏸', f'waiting {age(w.waiting_since, now)}')}", style=f"bold {ACCENT}")
    return text


T3_LABELS = {"running": "T3 running", "down": "T3 down"}


def activity_cell(activity: dict | None) -> Text:
    """What the workspace does, then why it is exempt: the stored flag reads
    `always-on`, the T3 exemption `T3 running` or `T3 down`."""
    activity = parse_activity(activity)
    if activity is None:
        return Text("activity unknown", style=SUBTLE)
    state, t3 = activity["state"], activity["t3"]
    parts = []
    if state == "active":
        parts.append((", ".join(ACTIVITY_REASONS[r] for r in activity["reasons"]), GREEN))
    elif state == "idle":
        parts.append((f"idle {activity['idle_seconds'] // 60}m", YELLOW))
    elif state == "stopped":
        parts.append((state, SUBTLE))
    elif state == "always-on" and activity["always_on"]:
        parts.append(("always-on", SUBTLE))
    parts += _t3_parts(t3)
    if not parts:
        parts.append(("always-on" if state == "always-on" else "activity unknown", SUBTLE))
    return _joined(parts)


def _t3_parts(t3: str) -> list[tuple[str, str]]:
    if t3 not in T3_LABELS:
        return []
    return [(T3_LABELS[t3], f"bold {RED}" if t3 == "down" else SUBTLE)]


def _joined(parts: list[tuple[str, str]]) -> Text:
    text = Text()
    for i, (label, style) in enumerate(parts):
        if i:
            text.append(" · ", style=SUBTLE)
        text.append(label, style=style)
    return text


ACTIVE_MARK = "◉"


def activity_row_cell(activity: dict | None) -> Text:
    """Tree-row variant of activity_cell: an active workspace gets a bare
    mark, since the reasons (Cursor, tmux, …) live in the inspect pane."""
    clean = parse_activity(activity)
    if clean is not None and clean["state"] == "active":
        return _joined([(ACTIVE_MARK, f"bold {GREEN}"), *_t3_parts(clean["t3"])])
    return activity_cell(clean)


_SIGNAL_LABELS = (("tmux_sessions", "tmux"), ("terminals", "terminals"), ("agents", "agents"),
                  ("cursor_connections", "cursor"), ("vscode_connections", "vscode"),
                  ("t3_servers", "t3"))


_FLAG_DETAIL = {True: "set", False: "not set", None: "unknown"}
_T3_DETAIL = {"off": "not enabled", "running": "running, exempt from stop",
              "down": "enabled but down, exempt from stop", "unknown": "unknown"}


def _clock(value: float) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(value).strftime("%H:%M")


def _ago(value: float, now: float) -> str:
    seconds = max(0, int(now - value))
    return f"{seconds}s ago" if seconds < 60 else f"{seconds // 60}m ago"


def activity_lines(activity: dict | None, now: float | None = None) -> list[tuple[str, str]]:
    """(label, value) pairs for the inspect pane. The countdown lives here,
    not in the tree row."""
    import time

    clean = parse_activity(activity)
    if clean is None:
        # Never claim a mode we could not read.
        return [("activity", "activity unknown"), ("mode", "unknown")]
    now = time.time() if now is None else now
    watching = clean["observation_only"]
    pairs = [("activity", activity_cell(clean).plain)]
    if clean["state"] == "idle":
        remaining = clean["remaining_seconds"]
        pairs.append(("would stop in" if watching else "stops in",
                      f"{(remaining + 59) // 60}m" if remaining else "now"))
    pairs.append(("mode", "observation-only" if watching else "automatic stop"))
    pairs.append(("always-on", _FLAG_DETAIL[clean["always_on"]]))
    pairs.append(("T3", _T3_DETAIL[clean["t3"]]))
    signals = clean["signals"]
    if not signals or any(v is None for v in signals.values()):
        pairs.append(("signals", "unknown"))     # a null is never a measured zero
    else:
        counts = [f"{label} {signals[key]}" for key, label in _SIGNAL_LABELS
                  if signals.get(key)]
        pairs.append(("signals", " · ".join(counts) or "none"))
    for label, field in (("idle since", "idle_since"), ("observed", "observed_at")):
        value = clean[field]
        if value is not None:
            pairs.append((label, f"{_clock(value)} ({_ago(value, now)})"))
    pairs.append(("timeout", f"{(clean['timeout_seconds'] + 59) // 60}m"))
    stop = clean["stop"]
    if stop is not None:
        if stop["result"] == "stopped":
            idle = f" after {stop['idle_seconds'] // 60}m idle" if stop["idle_seconds"] is not None else ""
            pairs.append(("last stop", f"auto-stopped {_clock(stop['at'])}{idle}"))
        else:
            pairs.append(("last stop", f"stop failed {_clock(stop['at'])}"))
    return pairs
