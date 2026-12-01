"""Async read-only client for the dvw catalog service over a unix socket.

The bash launcher guarantees the socket (DVW_TUI_SOCKET) before the TUI
starts; on the box it's the service socket, remotely it's an ssh -L forward.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import httpx


class CatalogError(Exception):
    """Catalog unreachable or returned an error response."""


@dataclass
class WindowInfo:
    """A single tmux window in a container's snapshot from
    `GET /v1/containers/windows`."""

    window_id: str
    name: str
    active: bool = False
    activity: int = -1
    waiting_since: int | None = None
    command: str = ""


@dataclass
class WorkspaceWindows:
    """A workspace's window snapshot. Deliberately omits container_id —
    the TUI never uses it."""

    workspace_id: str
    attached: int = 0
    windows: list[WindowInfo] = field(default_factory=list)


def parse_missing_mounts(value: object) -> list[dict]:
    """Empty for an old server (no field) and for "unknown" (null)."""
    if not isinstance(value, list):
        return []
    return [m for m in value if isinstance(m, dict) and isinstance(m.get("target"), str)]


@dataclass
class Workspace:
    id: str
    repo: str
    branch: str
    provider: str
    last_used_at: str | None = None
    created_on: str | None = None
    liveness: str = "unknown"  # merged in from /containers/status
    attached: int = 0  # merged in from /containers/status
    image_current: bool | None = None  # merged in from /containers/status
    missing_mounts: list[dict] = field(default_factory=list)  # ditto
    activity: dict | None = None
    always_on: bool | None = None  # stored flag; None = not reported

    @property
    def short_repo(self) -> str:
        r = self.repo
        for prefix in ("git@github.com:", "https://github.com/"):
            r = r.removeprefix(prefix)
        return r.removesuffix(".git")

    @classmethod
    def from_api(cls, d: dict) -> "Workspace":
        return cls(
            id=d["id"],
            repo=d.get("repo", ""),
            branch=d.get("branch", ""),
            provider=d.get("provider", ""),
            last_used_at=d.get("last_used_at"),
            created_on=d.get("created_on"),
            always_on=d["always_on"] if isinstance(d.get("always_on"), bool) else None,
        )


class CatalogClient:
    def __init__(
        self,
        socket_path: str | None = None,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        socket_path = socket_path or os.environ.get("DVW_TUI_SOCKET", "")
        if token is None:
            token = os.environ.get("DVW_CATALOG_TOKEN") or None
        headers = {"authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=socket_path),
            base_url="http://dvw/v1",
            headers=headers,
            timeout=10.0,
        )

    async def _get(self, path: str) -> object:
        try:
            resp = await self._client.get(path)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CatalogError(str(exc)) from exc

    async def workspaces(self) -> list[Workspace]:
        return [Workspace.from_api(d) for d in await self._get("/workspaces")]

    async def statuses(self) -> dict[str, dict]:
        return {d["id"]: d for d in await self._get("/containers/status")}

    async def workspaces_with_status(self) -> list[Workspace]:
        ws = await self.workspaces()
        statuses = await self.statuses()
        activities = await self.activities()
        for w in ws:
            s = statuses.get(w.id, {})
            w.activity = activities.get(w.id)
            w.liveness = s.get("liveness", "unknown")
            try:
                w.attached = max(0, int(s.get("attached", 0) or 0))
            except (TypeError, ValueError):
                w.attached = 0
            v = s.get("image_current")
            w.image_current = v if isinstance(v, bool) else None
            w.missing_mounts = parse_missing_mounts(s.get("missing_mounts"))
        return ws

    async def activities(self) -> dict[str, dict]:
        """Unknown on old servers or malformed observations."""
        try:
            body = await self._get("/containers/activity")
        except CatalogError:
            return {}
        if not isinstance(body, list):
            return {}
        out = {}
        seen = set()
        for entry in body:
            if not isinstance(entry, dict):
                continue
            workspace_id = entry.get("workspace_id")
            if not isinstance(workspace_id, str) or not workspace_id:
                continue
            if workspace_id in seen:
                out.pop(workspace_id, None)
                continue
            seen.add(workspace_id)
            clean = parse_activity(entry)
            if clean is not None:
                out[workspace_id] = clean
        return out

    async def inspect(self, workspace_id: str) -> dict:
        return await self._get(f"/workspaces/{workspace_id}/inspect")

    async def orphans(self) -> list[dict]:
        return await self._get("/containers/orphans")

    async def repos(self) -> list[str]:
        return [d["url"] for d in await self._get("/repos")]

    async def windows(self) -> dict[str, WorkspaceWindows]:
        """Per-workspace tmux window snapshots. Fail-open: any catalog
        error, HTTP error, or malformed body yields {} — the old-server
        case where the TUI simply has no window info to render. Malformed
        entries and windows are skipped individually."""
        try:
            body = await self._get("/containers/windows")
        except CatalogError:
            return {}
        if not isinstance(body, list):
            return {}
        out: dict[str, WorkspaceWindows] = {}
        duplicate_ids: set[str] = set()
        for entry in body:
            if not isinstance(entry, dict):
                continue
            try:
                workspace_id = entry["workspace_id"]
            except (KeyError, TypeError):
                continue
            # Servers predating canonical window collection can emit one
            # entry per sibling. Never let response order choose window ids
            # that attach will route to a different container.
            if workspace_id in duplicate_ids:
                continue
            if workspace_id in out:
                out.pop(workspace_id)
                duplicate_ids.add(workspace_id)
                continue
            windows: list[WindowInfo] = []
            for w in entry.get("windows") or []:
                if not isinstance(w, dict):
                    continue
                try:
                    windows.append(WindowInfo(
                        window_id=w["window_id"],
                        name=w["name"],
                        active=bool(w.get("active", False)),
                        activity=int(w.get("activity", -1)),
                        waiting_since=(
                            None if w.get("waiting_since") is None
                            else int(w["waiting_since"])
                        ),
                        command=w.get("command", ""),
                    ))
                except (KeyError, TypeError, ValueError):
                    continue
            try:
                attached = max(0, int(entry.get("attached", 0) or 0))
            except (TypeError, ValueError):
                attached = 0
            out[workspace_id] = WorkspaceWindows(
                workspace_id=workspace_id, attached=attached, windows=windows,
            )
        return out

    async def health(self) -> dict:
        return await self._get("/health")

    async def aclose(self) -> None:
        await self._client.aclose()


ACTIVITY_REASONS = {
    "tmux": "tmux", "cursor": "Cursor connected", "vscode": "VS Code connected",
    "terminal": "terminal", "agent": "agent", "t3": "T3 server",
}
ACTIVITY_SIGNALS = ("tmux_sessions", "terminals", "agents", "cursor_connections",
                    "vscode_connections", "t3_servers")


def _parse_signals(value: object) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in ACTIVITY_SIGNALS:
        if key not in value:
            continue
        n = value[key]
        if n is None or (type(n) is int and 0 <= n <= 100000):
            out[key] = n
        else:
            return {}
    return out


def _parse_stop(value: object) -> dict | None:
    if not isinstance(value, dict) or value.get("result") not in ("stopped", "failed"):
        return None
    at, idle = value.get("at"), value.get("idle_seconds")
    if type(at) not in (int, float) or not 0 <= at <= 253402300799:
        return None
    if idle is not None and (type(idle) is not int or not 0 <= idle <= 10**12):
        return None
    return {"result": value["result"], "at": at, "idle_seconds": idle}


T3_STATES = ("off", "running", "down", "unknown")


def parse_activity(entry: object) -> dict | None:
    """Only render bounded numeric values and known labels from the wire."""
    if not isinstance(entry, dict) or type(entry.get("observation_only")) is not bool:
        return None
    state = entry.get("state")
    if not isinstance(state, str) or state not in {"active", "idle", "always-on", "unknown", "stopped"}:
        return None
    reasons = entry.get("reasons")
    if not isinstance(reasons, list) or any(
        not isinstance(r, str) or r not in ACTIVITY_REASONS for r in reasons
    ):
        return None
    clean = {"state": state, "reasons": list(dict.fromkeys(reasons)),
             "observation_only": entry["observation_only"],
             "signals": _parse_signals(entry.get("signals")),
             "stop": _parse_stop(entry.get("stop"))}
    # Both fields are absent on services before DVW-36, where a stored flag
    # hid the t3 reason. A value from a newer service reads as unknown.
    flag, t3 = entry.get("always_on"), entry.get("t3")
    if "always_on" not in entry:
        if state != "stopped":      # which hid the flag
            flag = state == "always-on" and "t3" not in reasons
        t3 = "running" if "t3" in reasons or clean["signals"].get("t3_servers") else "unknown"
    clean["always_on"] = flag if type(flag) is bool else None
    clean["t3"] = t3 if isinstance(t3, str) and t3 in T3_STATES else "unknown"
    for field in ("observed_at", "idle_since", "idle_seconds", "remaining_seconds", "timeout_seconds"):
        value = entry.get(field, 3600 if field == "timeout_seconds" else None)
        limit = 253402300799 if field.endswith("_at") or field == "idle_since" else 10**12
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= limit):
            return None
        if field.endswith("seconds") and value is not None and type(value) is not int:
            return None
        clean[field] = value
    if clean["timeout_seconds"] is None or clean["timeout_seconds"] <= 0:
        return None
    if state == "idle" and any(clean[k] is None for k in ("observed_at", "idle_since", "idle_seconds", "remaining_seconds")):
        return None
    if state == "active" and not reasons:
        return None
    return clean
