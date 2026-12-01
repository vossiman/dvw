"""Local Docker inspection — the whole reason the service lives on vossisrv.

Everything dvw used to do over SSH (enumerate containers, match the
/workspaces/<id> bind mount, tie-break siblings by tmux activity, detect
orphans and stale bind mounts) happens here against the local Docker socket,
authoritatively and in milliseconds.

docker-py is synchronous/blocking; callers run these methods in a threadpool
(see app/deps.py) so the event loop is never stalled.
"""

from __future__ import annotations

import grp
import os
import pwd
import re
import subprocess
import threading
import time
from typing import Protocol

import docker
import requests
from docker.models.containers import Container

from .config import Settings
from .expected_mounts import missing_mounts
from .latest_image import LatestImage, image_current
from .models import (
    AgentProc,
    BindMount,
    CanonicalContainer,
    ContainerInspect,
    GitState,
    Orphan,
    SiblingContainer,
    WaitingWindow,
    WindowInfo,
    WorkspaceStatus,
    WorkspaceWindows,
)
from .activity import ActivitySample
from .stopper import StopRefused, StopUncertain
from .fleet import FleetMember, parse_docker_time
from .probe import ProbeMissing, ProbeReport, run_probe
from .t3_envs import t3_enabled


def _ws_id_from_mounts(mounts: list[dict], prefix: str) -> str | None:
    # Match ONLY an exact /workspaces/<id> destination (one trailing segment),
    # so this agrees with the resolver's exact-match candidate selection. A
    # nested mount like /workspaces/foo/bar is not a workspace root and is
    # ignored rather than mis-keyed as "foo".
    for m in mounts:
        dest = m.get("Destination", "")
        if dest.startswith(prefix):
            seg = dest[len(prefix):]
            if seg and "/" not in seg:
                return seg
    return None


def _workspace_mount(mounts: list[dict], prefix: str) -> dict | None:
    for m in mounts:
        if m.get("Destination", "").startswith(prefix):
            return m
    return None


def _source_of(mounts: list[dict], destination: str) -> str | None:
    return next((m.get("Source") for m in mounts
                 if m.get("Destination") == destination), None)


_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _running_digests(attrs: dict) -> set[str]:
    """Every digest the container's own inspect data names for its image.

    "Image" is the image ID: the config digest on the classic store, the
    manifest digest on the containerd store. A container created from a
    pinned "<repo>@sha256:..." ref also carries that digest in Config.Image.
    A tag ("...:latest") names no digest, so it contributes nothing.
    """
    out = set()
    for ref in (attrs.get("Image"), (attrs.get("Config") or {}).get("Image")):
        if isinstance(ref, str):
            out.update(_DIGEST_RE.findall(ref))
    return out


class Inspector(Protocol):
    def ping(self) -> bool: ...
    def resolve(self, ws_id: str) -> CanonicalContainer: ...
    def inspect(
        self, ws_id: str, latest: LatestImage | None = None,
        expected: frozenset[str] | None = None,
    ) -> ContainerInspect: ...
    def status_many(
        self, ids: list[str], latest: LatestImage | None = None,
        expected: frozenset[str] | None = None,
    ) -> list[WorkspaceStatus]: ...
    def siblings(self, ws_id: str) -> list[SiblingContainer]: ...
    def orphans(self, catalog_ids: set[str]) -> list[Orphan]: ...
    def waiting_windows(self) -> list[WaitingWindow]: ...
    def windows_many(self) -> list[WorkspaceWindows]: ...
    def activity_many(self, ids: list[str], fresh: bool = False) -> list[ActivitySample]: ...
    def stop_container(self, cid: str, grace: int) -> None: ...
    def container_state(self, cid: str) -> tuple[str, str | None] | None: ...
    def forget_snapshot(self, cid: str) -> None: ...


class Snapshot:
    """Everything one `dvw-probe` exec tells us about a running container.

    One exec answers every field, so the values are stored eagerly. A
    container whose probe is missing or broken gets the empty snapshot with
    `probe` recording which; nothing is fetched on demand any more.
    """

    __slots__ = ("report", "probe", "activity", "attached", "windows")

    def __init__(
        self,
        activity: int = -1,
        attached: int = 0,
        windows: list[WindowInfo] | None = None,
        report: ProbeReport | None = None,
        probe: str = "failed",
    ):
        self.activity = activity
        self.attached = attached
        self.windows = windows if windows is not None else []
        self.report = report
        self.probe = probe

    def known_attached(self) -> int | None:
        """The attached count; always known now that every snapshot is eager.

        Kept so status_many can reuse a snapshot without a second exec.
        """
        return self.attached


class DockerInspector:
    # Attached-client metadata is useful but must never make the bulk
    # liveness endpoint wait for Docker's per-call timeout once per workspace.
    # Shared slots bound both fan-out and the number of probes left running
    # after a response has used up its small best-effort budget.
    _attached_probe_workers = 4
    _attached_probe_budget = 0.25

    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = docker.DockerClient(
            base_url=settings.docker_host, timeout=settings.docker_timeout
        )
        self._attached_slots = threading.BoundedSemaphore(
            self._attached_probe_workers
        )
        # Shared across requests and the activity sampler, so a container is
        # exec'd once per window instead of once per caller. Overlapping
        # probes see each other in /proc; single-flight keeps them apart.
        self._snap_lock = threading.Lock()
        self._snap_cache: dict[str, tuple[tuple, float, Snapshot]] = {}
        # cid -> [lock, holders]; holders counts callers between fetching the
        # flight and leaving it, so cleanup never swaps a lock someone holds.
        self._snap_flights: dict[str, list] = {}

    # ---- helpers ----------------------------------------------------------

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False

    def _devpod_containers(self) -> list[Container]:
        return self._client.containers.list(
            all=True, filters={"label": self._settings.devpod_id_label}
        )

    def _target_dest(self, ws_id: str) -> str:
        return f"{self._settings.workspace_mount_prefix}{ws_id}"

    def _candidates(self, ws_id: str) -> list[Container]:
        # Running containers only, matching legacy `docker ps` (no -a): the
        # canonical container for connect/exec is necessarily running, and
        # tmux activity is only meaningful on running containers. (Stopped
        # containers still surface via status_many/orphans, which list all.)
        target = self._target_dest(ws_id)
        out = []
        for c in self._devpod_containers():
            if c.status != "running":
                continue
            mounts = c.attrs.get("Mounts", [])
            if any(m.get("Destination") == target for m in mounts):
                out.append(c)
        return out

    # ---- the one exec per container per request ---------------------------

    def _snapshot(self, c: Container, memo: dict[str, Snapshot] | None = None) -> Snapshot:
        """One `dvw-probe` exec per container per window.

        `memo` is per request: resolve/status_many/windows_many/inspect pass
        one dict down so a request sees one consistent snapshot per container.
        Below it, a short-TTL cache shared with other requests and the
        activity sampler collapses their execs into one.
        A container without the probe (exit 126/127) reports "missing" and a
        probe that exists but broke (any other non-zero exit, or unusable
        output) reports "failed"; both get the empty snapshot. There is no
        tmux fallback: every workspace ships the probe via aicoding boot sync.
        """
        if memo is not None and c.id in memo:
            return memo[c.id]
        snap = self._shared_snapshot(c)
        if memo is not None:
            memo[c.id] = snap
        return snap

    def _shared_snapshot(self, c: Container) -> Snapshot:
        ttl = self._settings.probe_snapshot_ttl
        if c.status != "running":
            return self._probe_snapshot(c)
        # TTL <= 0 disables reuse only; probes of one container still never overlap.
        cache = ttl > 0
        key = (c.id, c.attrs.get("State", {}).get("StartedAt"))
        with self._snap_lock:
            hit = self._fresh_snapshot(c.id, key, ttl) if cache else None
            if hit is not None:
                return hit
            flight = self._snap_flights.get(c.id)
            if flight is None:
                flight = self._snap_flights[c.id] = [threading.Lock(), 0]
            flight[1] += 1
        try:
            with flight[0]:
                if cache:
                    with self._snap_lock:
                        hit = self._fresh_snapshot(c.id, key, ttl)
                    if hit is not None:
                        return hit
                snap = self._probe_snapshot(c)
                if not cache:
                    return snap
                now = time.monotonic()
                with self._snap_lock:
                    for cid in [k for k, (_, at, _) in self._snap_cache.items() if now - at >= ttl]:
                        self._snap_cache.pop(cid, None)
                        held = self._snap_flights.get(cid)
                        if held is not None and held[1] == 0:
                            self._snap_flights.pop(cid, None)
                    self._snap_cache[c.id] = (key, now, snap)
                return snap
        finally:
            with self._snap_lock:
                flight[1] -= 1
                if flight[1] == 0 and c.id not in self._snap_cache:
                    self._snap_flights.pop(c.id, None)

    def _fresh_snapshot(self, cid: str, key: tuple, ttl: float) -> Snapshot | None:
        entry = self._snap_cache.get(cid)
        if entry and entry[0] == key and 0 <= time.monotonic() - entry[1] < ttl:
            return entry[2]
        return None

    def _probe_snapshot(self, c: Container) -> Snapshot:
        if c.status != "running":
            return Snapshot(probe="failed")
        try:
            report = run_probe(c)
        except ProbeMissing:
            return Snapshot(probe="missing")
        if report is None:
            return Snapshot(probe="failed")
        return Snapshot(
            activity=report.work_activity(),
            attached=report.work_attached(),
            windows=report.work_windows(),
            report=report,
            probe="partial" if report.partial else "ok",
        )

    def _tmux_work_activity(
        self, c: Container, memo: dict[str, Snapshot] | None = None
    ) -> int:
        return self._snapshot(c, memo).activity

    def _tmux_work_attached(
        self, c: Container, memo: dict[str, Snapshot] | None = None
    ) -> int:
        return self._snapshot(c, memo).attached

    def _work_session_windows(
        self, c: Container, memo: dict[str, Snapshot] | None = None
    ) -> tuple[int, list[WindowInfo]]:
        s = self._snapshot(c, memo)
        return s.attached, s.windows

    def _uid(self, c: Container) -> str | None:
        return c.labels.get(self._settings.devpod_id_label)

    def _workspaces_owner(self, c: Container) -> str | None:
        """`user:group` owning the workspace, or None if unreadable.

        Read host-side from the bind mount's Source rather than by exec'ing
        into the container, so the socket proxy never needs EXEC for this.
        root:root means the devcontainer's setup-user step never ran — the
        container was created and abandoned before provisioning. That is what
        distinguishes a dud sibling from the real one, and uid 0 is root in
        both namespaces, so the discriminator survives the move. Non-root
        names now resolve against the HOST passwd database.
        """
        if c.status != "running":
            return None
        mount = _workspace_mount(
            c.attrs.get("Mounts", []), self._settings.workspace_mount_prefix
        )
        source = mount.get("Source") if mount else None
        if not source:
            return None
        try:
            st = os.stat(source)
        except OSError:
            return None
        try:
            user = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            user = str(st.st_uid)
        try:
            group = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group = str(st.st_gid)
        return f"{user}:{group}"

    def siblings(self, ws_id: str) -> list[SiblingContainer]:
        """Per-container detail for every RUNNING candidate of a workspace.

        Deliberately NOT part of status_many: this execs into every
        candidate, which is far too expensive for the bulk hot path. Callers should
        only ask for workspaces that status_many already flagged with
        running_siblings > 1.
        """
        memo: dict[str, Snapshot] = {}
        out = []
        for c in self._candidates(ws_id):
            out.append(
                SiblingContainer(
                    container_id=c.id,
                    container_name=c.name,
                    created=c.attrs.get("Created"),
                    state=c.status,
                    tmux_work_activity=self._tmux_work_activity(c, memo),
                    workspaces_owner=self._workspaces_owner(c),
                )
            )
        return out

    def _liveness(self, c: Container | None) -> str:
        if c is None:
            return "absent"
        if c.status != "running":
            return "stopped"
        # Running: distinguish alive vs stale (bind-mount source gone).
        mount = _workspace_mount(
            c.attrs.get("Mounts", []), self._settings.workspace_mount_prefix
        )
        src = mount.get("Source") if mount else None
        if src and not os.path.isdir(src):
            return "stale"
        pid = (c.attrs.get("State") or {}).get("Pid")
        if pid:
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
                if "(deleted)" in cwd:
                    return "stale"
            except OSError:
                pass  # /proc not readable from here; source check above stands
        return "alive"

    # ---- resolver (hot path) ---------------------------------------------

    def _resolve_candidates(
        self, ws_id: str, cands: list[Container],
        *, probe_single_activity: bool = True,
        memo: dict[str, Snapshot] | None = None,
    ) -> CanonicalContainer:
        """Apply the one canonical-container policy to an existing candidate list.

        Window collection already has all containers in hand, so sharing the
        decision itself avoids a second Docker listing while ensuring attach
        and display can never choose different siblings.

        probe_single_activity=False skips the snapshot exec on the (common)
        single-candidate path for callers that only need the canonical
        container id and discard tmux_work_activity (windows_many,
        status_many). The choice of container is identical either way; the
        sibling tie-break below always probes because activity IS the
        decision there.
        """
        memo = {} if memo is None else memo
        if not cands:
            return CanonicalContainer(workspace_id=ws_id, container_id=None)

        if len(cands) == 1:
            # Single (running) candidate is chosen unconditionally, even with
            # no tmux session — matches legacy.
            c = cands[0]
            return CanonicalContainer(
                workspace_id=ws_id,
                container_id=c.id,
                container_name=c.name,
                devpod_uid=self._uid(c),
                state=c.status,
                tmux_work_activity=(
                    self._tmux_work_activity(c, memo) if probe_single_activity
                    else -1
                ),
            )

        # >= 2 candidates: the sibling case. Tie-break by tmux `work` activity.
        scored = [(self._tmux_work_activity(c, memo), c.attrs.get("Created", ""), c)
                  for c in cands]
        with_tmux = [t for t in scored if t[0] != -1]

        if not with_tmux:
            # Pathological: multiple containers for one workspace, none with a
            # live `work` session. Legacy REFUSES to guess (status 1); we
            # signal ambiguity and pick nothing rather than route into the
            # wrong sibling.
            return CanonicalContainer(
                workspace_id=ws_id,
                container_id=None,
                ambiguous=True,
                resolved_by="ambiguous-no-tmux",
                sibling_ids=[c.id for _, _, c in scored],
            )

        # Highest activity wins; newest `Created` only as a deterministic
        # breaker WITHIN the with-tmux set (never promotes a no-tmux sibling).
        with_tmux.sort(key=lambda t: (t[0], t[1]), reverse=True)
        activity, _, winner = with_tmux[0]
        siblings = [c.id for _, _, c in scored if c.id != winner.id]
        return CanonicalContainer(
            workspace_id=ws_id,
            container_id=winner.id,
            container_name=winner.name,
            devpod_uid=self._uid(winner),
            state=winner.status,
            tmux_work_activity=activity,
            sibling_ids=siblings,
        )

    def resolve(self, ws_id: str) -> CanonicalContainer:
        return self._resolve_candidates(ws_id, self._candidates(ws_id))

    # ---- deep inspect -----------------------------------------------------

    def inspect(
        self, ws_id: str, latest: LatestImage | None = None,
        expected: frozenset[str] | None = None,
    ) -> ContainerInspect:
        # One memo for the whole request: resolve()'s tie-break exec and the
        # snapshot read below are the same exec on the same container.
        memo: dict[str, Snapshot] = {}
        resolved = self._resolve_candidates(
            ws_id, self._candidates(ws_id), memo=memo
        )
        if resolved.container_id is None:
            return ContainerInspect(
                workspace_id=ws_id,
                liveness="absent",
                latest_image=latest.ref if latest else None,
            )
        c = self._client.containers.get(resolved.container_id)
        c.reload()
        a = c.attrs
        state = a.get("State", {})
        mounts = a.get("Mounts", [])
        ws_mount = _workspace_mount(mounts, self._settings.workspace_mount_prefix)
        source = ws_mount.get("Source") if ws_mount else None

        info = ContainerInspect(
            workspace_id=ws_id,
            container_id=c.id,
            container_name=c.name,
            devpod_uid=self._uid(c),
            devpod_user=c.labels.get("devpod.user"),
            status=state.get("Status"),
            running=bool(state.get("Running")),
            exit_code=state.get("ExitCode"),
            health=(state.get("Health") or {}).get("Status"),
            created=a.get("Created"),
            started_at=state.get("StartedAt"),
            # Config.Image, not c.image: the latter is a GET /images call,
            # which the docker socket proxy denies.
            image=(a.get("Config") or {}).get("Image") or a.get("Image"),
            restart_count=a.get("RestartCount", 0),
            workspace_source=source,
            bind_mounts=[
                BindMount(
                    source=m.get("Source", ""),
                    destination=m.get("Destination", ""),
                    rw=m.get("RW", True),
                )
                for m in mounts
                if m.get("Type") == "bind"
            ],
            liveness=self._liveness(c),
        )
        info.image_digest = a.get("Image") or None
        info.latest_image = latest.ref if latest else None
        info.image_current = image_current(_running_digests(a), latest)
        info.missing_mounts = missing_mounts(
            mounts, expected, _source_of(mounts, self._target_dest(ws_id)))
        if info.running:
            cpu, mem, mem_limit, mem_pct = self._cpu_mem(c)
            info.cpu_pct, info.mem_bytes = cpu, mem
            info.mem_limit, info.mem_pct = mem_limit, mem_pct
        snap = self._snapshot(c, memo)
        info.probe = snap.probe
        if snap.report is not None:
            info.agents = [AgentProc(**ag.model_dump()) for ag in (snap.report.agents or [])]
            info.git = (
                GitState(**snap.report.git.model_dump())
                if snap.report.git else None
            )
            # Docker stats win when present; the probe's cgroup read is the
            # fallback for a proxy that denies /stats.
            cg = snap.report.cgroup
            if info.running and info.mem_bytes is None and cg and cg.mem_current is not None:
                info.mem_bytes = cg.mem_current
                info.mem_limit = cg.mem_max
        if source:
            info.disk_bytes = self._disk_usage(source)
        return info

    def _cpu_mem(self, c: Container):
        try:
            s = c.stats(stream=False)
        except Exception:
            return None, None, None, None
        try:
            cpu, pre = s["cpu_stats"], s["precpu_stats"]
            cpu_delta = (
                cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
            )
            sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
            ncpu = cpu.get("online_cpus") or len(
                cpu["cpu_usage"].get("percpu_usage") or [1]
            )
            cpu_pct = (cpu_delta / sys_delta) * ncpu * 100.0 if sys_delta > 0 else 0.0
            mem = s["memory_stats"]
            usage = mem.get("usage", 0) - mem.get("stats", {}).get("inactive_file", 0)
            limit = mem.get("limit", 0)
            mem_pct = round(usage / limit * 100, 1) if limit else 0.0
            return round(cpu_pct, 1), usage, limit, mem_pct
        except (KeyError, ZeroDivisionError, TypeError):
            return None, None, None, None

    def _disk_usage(self, source: str) -> int | None:
        """Host-side `du -sb` on the bind-mount source. Cheap, no daemon call."""
        try:
            out = subprocess.run(
                ["du", "-sb", source],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if out.returncode == 0:
                return int(out.stdout.split()[0])
        except (subprocess.SubprocessError, ValueError, IndexError):
            pass
        return None

    def activity_many(self, ids: list[str], fresh: bool = False) -> list[ActivitySample]:
        """Read-only background samples; duplicate running siblings are unknown.

        Do not use the status endpoint's 250ms attachment deadline: an activity
        absence decision needs the complete probe. One pass runs at a time.
        """
        sampled_at = time.monotonic()
        by_workspace = {}
        for c in self._devpod_containers():
            wid = _ws_id_from_mounts(c.attrs.get("Mounts", []), self._settings.workspace_mount_prefix)
            if wid in ids and c.status == "running":
                by_workspace.setdefault(wid, []).append(c)
        result = []
        for wid in dict.fromkeys(ids):
            candidates = by_workspace.get(wid, [])
            sample = ActivitySample(wid, sampled_at=sampled_at)
            result.append(sample)
            if not candidates:
                sample.running = False
                continue
            if len(candidates) != 1:
                sample.note = f"{len(candidates)} running containers"
                continue
            c = candidates[0]
            sample.container_id = c.id
            sample.started_at = c.attrs.get("State", {}).get("StartedAt")
            sample.running = True
            try:
                # fresh: the stop decision must not rest on a cached snapshot.
                report = (self._probe_snapshot(c) if fresh else self._snapshot(c)).report
            except Exception:
                sample.note = "probe unavailable"
                continue
            # Container timestamps share the host clock. Stale, future or old
            # reports cannot establish absence, even if otherwise well formed.
            if report is None:
                sample.note = "no probe report"
                continue
            if not -5 <= time.time() - report.ts <= 90:
                sample.note = "probe report out of time window"
                continue
            sample.complete = not report.partial
            if report.partial:
                sample.note = "partial probe report"
            if report.activity is None:
                sample.note = sample.note or "probe reports no activity block"
            else:
                sample.signals = report.activity.model_dump(exclude={"tmux_unmeasured"})
                if report.activity.tmux_unmeasured:
                    sample.note = sample.note or f"tmux unmeasured: {report.activity.tmux_unmeasured}"
            # Older probes can still establish positive tmux/agent evidence.
            if report.tmux and report.tmux.sessions:
                sample.signals["tmux_sessions"] = len(report.tmux.sessions)
            sample.signals["agents"] = len(report.agents) if report.agents is not None else None
        # Read as late as possible. A first `t3-start` writes the file only once
        # its server is ready, so a server still starting can be missed.
        for sample in result:
            sample.t3_enabled, sample.t3_error = t3_enabled(
                self._settings.t3_envs_root, sample.workspace_id)
        return result

    # ---- fleet proof -------------------------------------------------------

    def stop_container(self, cid: str, grace: int) -> None:
        """The only mutating Docker call in the catalog. docker-py waits
        docker_timeout + grace for the answer."""
        try:
            self._client.api.stop(cid, timeout=grace)
        except docker.errors.APIError as exc:
            # The proxy answers 502 when dockerd broke off after the request
            # was forwarded: the container may or may not have stopped.
            if exc.status_code == 502:
                raise StopUncertain("proxy 502") from None
            raise StopRefused(f"docker: {exc}") from None
        except (requests.exceptions.RequestException, OSError) as exc:
            raise StopUncertain(type(exc).__name__) from None

    def container_state(self, cid: str) -> tuple[str, str | None] | None:
        """(status, StartedAt) of exactly this container, or None when gone."""
        try:
            attrs = self._client.api.inspect_container(cid)
        except docker.errors.NotFound:
            return None
        state = attrs.get("State", {})
        return state.get("Status"), state.get("StartedAt")

    def forget_snapshot(self, cid: str) -> None:
        with self._snap_lock:
            self._snap_cache.pop(cid, None)

    def fleet_members(self) -> list[FleetMember]:
        """Every running devpod container, duplicates included, one probe each."""
        members = []
        for c in self._devpod_containers():
            if c.status != "running":
                continue
            mounts = {m.get("Destination"): m.get("Source")
                      for m in c.attrs.get("Mounts", [])
                      if m.get("Type") == "bind" and m.get("Destination")}
            report = self._snapshot(c).report
            members.append(FleetMember(
                container_id=c.id,
                started_at=parse_docker_time(c.attrs.get("State", {}).get("StartedAt")),
                mounts=mounts,
                report=report,
            ))
        return members

    def running_container_ids(self) -> set[str]:
        """Cheap change detector: one list call, no per-container inspect."""
        return {c.id for c in self._client.containers.list(
            sparse=True, filters={"label": self._settings.devpod_id_label})
            if c.status == "running"}

    # ---- bulk status (replaces _dvw_load_probe) --------------------------

    def _attached_many(
        self, containers: list[Container],
        memo: dict[str, Snapshot] | None = None,
    ) -> dict[str, int]:
        """Best-effort attached counts within one bounded response budget.

        A shared semaphore bounds probes across overlapping/repeated requests.
        There is deliberately no work queue: when all slots are occupied by
        slow Docker calls, later probes immediately retain the API's safe
        compatibility default 0 instead of building an unbounded backlog.
        """
        deadline = time.monotonic() + self._attached_probe_budget
        attached: dict[str, int] = {}
        result_lock = threading.Lock()
        workers: list[threading.Thread] = []

        def probe(c: Container, seed: dict[str, Snapshot]) -> None:
            try:
                # Each worker gets its OWN dict, seeded on this thread with
                # the snapshot the request already built for that container.
                # The request memo itself is never shared across threads.
                count = self._tmux_work_attached(c, seed)
                with result_lock:
                    attached[c.id] = count
            except Exception:
                # _tmux_work_attached itself is fail-open, but keep the bulk
                # endpoint robust if a future implementation raises.
                return
            finally:
                self._attached_slots.release()

        for c in containers:
            if not self._attached_slots.acquire(blocking=False):
                continue
            snap = memo.get(c.id) if memo else None
            worker = threading.Thread(
                target=probe,
                args=(c, {c.id: snap} if snap is not None else {}),
                name="dvw-attached",
                daemon=True,
            )
            try:
                worker.start()
            except Exception:
                self._attached_slots.release()
                continue
            workers.append(worker)

        for worker in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(remaining)
        with result_lock:
            return dict(attached)

    def status_many(
        self, ids: list[str], latest: LatestImage | None = None,
        expected: frozenset[str] | None = None,
    ) -> list[WorkspaceStatus]:
        # Group containers per destination in one pass over devpod
        # containers, then answer each id locally. Running containers keep
        # the full group so duplicates can be resolved canonically below;
        # stopped ones only need a representative for liveness.
        running_by_dest: dict[str, list[Container]] = {}
        stopped_by_dest: dict[str, Container] = {}
        ambiguous: set[str] = set()
        prefix = self._settings.workspace_mount_prefix
        for c in self._devpod_containers():
            wid = _ws_id_from_mounts(c.attrs.get("Mounts", []), prefix)
            if wid is None:
                continue
            if c.status == "running":
                running_by_dest.setdefault(wid, []).append(c)
            else:
                if stopped_by_dest.setdefault(wid, c) is not c:
                    ambiguous.add(wid)
        ambiguous -= running_by_dest.keys()

        # Pick each workspace's container with the same canonical policy as
        # attach/windows, so container_id/attached can never come from the
        # wrong sibling. The tie-break execs only run for actual duplicates;
        # the common single-candidate case stays exec-free.
        memo: dict[str, Snapshot] = {}
        selected: dict[str, Container] = {}
        for ws_id in dict.fromkeys(ids):
            running = running_by_dest.get(ws_id, [])
            if len(running) == 1:
                selected[ws_id] = running[0]
            elif running:
                resolved = self._resolve_candidates(
                    ws_id, running, probe_single_activity=False, memo=memo
                )
                canonical = next(
                    (c for c in running if c.id == resolved.container_id),
                    None,
                )
                # ambiguous-no-tmux: the resolver refuses to pick, but every
                # sibling reports the same liveness here and running_siblings
                # already flags the duplication — keep the first listed.
                selected[ws_id] = canonical if canonical else running[0]
                if canonical is None:
                    ambiguous.add(ws_id)
            elif ws_id in stopped_by_dest:
                selected[ws_id] = stopped_by_dest[ws_id]

        selected_running = {
            c.id: c for c in selected.values() if c.status == "running"
        }
        # The sibling tie-break above already snapshotted its candidates; a
        # count it knows is reused as is. Containers it did not touch go
        # through the bounded fan-out below, which also carries the snapshot
        # so the container is not probed twice.
        attached: dict[str, int] = {}
        pending: list[Container] = []
        for cid, c in selected_running.items():
            snap = memo.get(cid)
            known = snap.known_attached() if snap is not None else None
            if known is not None:
                attached[cid] = known
            else:
                pending.append(c)
        attached.update(self._attached_many(pending, memo))

        out = []
        for ws_id in ids:
            c = selected.get(ws_id)
            attrs = c.attrs if c else {}
            mounts = attrs.get("Mounts", [])
            out.append(
                WorkspaceStatus(
                    id=ws_id,
                    liveness=self._liveness(c),
                    container_id=c.id if c else None,
                    devpod_uid=self._uid(c) if c else None,
                    running_siblings=len(running_by_dest.get(ws_id, [])),
                    attached=attached.get(c.id, 0) if c else 0,
                    image_digest=attrs.get("Image") or None,
                    latest_image=latest.ref if latest else None,
                    image_current=image_current(_running_digests(attrs), latest),
                    # No advice about a container the resolver refused to pick.
                    missing_mounts=None if ws_id in ambiguous else missing_mounts(
                        mounts, expected, _source_of(mounts, self._target_dest(ws_id))),
                )
            )
        return out

    # ---- orphans ----------------------------------------------------------

    def orphans(self, catalog_ids: set[str]) -> list[Orphan]:
        prefix = self._settings.workspace_mount_prefix
        out = []
        for c in self._devpod_containers():
            mounts = c.attrs.get("Mounts", [])
            wid = _ws_id_from_mounts(mounts, prefix)
            if wid is not None and wid in catalog_ids:
                continue
            ws_mount = _workspace_mount(mounts, prefix)
            source = ws_mount.get("Source") if ws_mount else None
            if ws_mount is None:
                mount_status = "nomount"
            elif source and os.path.isdir(source):
                mount_status = "alive"
            else:
                mount_status = "deleted"
            out.append(
                Orphan(
                    container_id=c.id,
                    container_name=c.name,
                    devpod_uid=self._uid(c),
                    workspace_id=wid,
                    state=c.status,
                    mount_status=mount_status,
                    mount_source=source,
                )
            )
        return out

    # ---- waiting windows ---------------------------------------------------

    def waiting_windows(self) -> list[WaitingWindow]:
        """All @waiting-flagged windows, newest first. Since the tree-view
        work this is a projection of the same snapshot that serves
        /containers/windows — one exec per container, not two."""
        out: list[WaitingWindow] = []
        for ww in self.windows_many():
            for w in ww.windows:
                if w.waiting_since is None:
                    continue
                out.append(WaitingWindow(
                    workspace_id=ww.workspace_id,
                    container_id=ww.container_id,
                    window_id=w.window_id,
                    window_name=w.name,
                    waiting_since=w.waiting_since,
                ))
        out.sort(key=lambda w: w.waiting_since, reverse=True)
        return out

    # ---- window snapshot (tree view) ---------------------------------------

    def windows_many(self) -> list[WorkspaceWindows]:
        """Window snapshots from the same canonical containers attach uses.

        A workspace with multiple running siblings and no live tmux session is
        deliberately omitted: resolve() refuses to guess in that case, so
        exposing either sibling's window ids would make display and attach
        disagree.
        """
        out: list[WorkspaceWindows] = []
        memo: dict[str, Snapshot] = {}
        prefix = self._settings.workspace_mount_prefix
        by_workspace: dict[str, list[Container]] = {}
        for c in self._devpod_containers():
            if c.status != "running":
                continue
            ws_id = _ws_id_from_mounts(c.attrs.get("Mounts", []), prefix)
            if ws_id is None:
                continue
            by_workspace.setdefault(ws_id, []).append(c)

        for ws_id, candidates in by_workspace.items():
            # probe_single_activity=False: only the container id is used
            # here, so the common single-candidate case must stay at one
            # exec per container (the window snapshot itself), not two.
            resolved = self._resolve_candidates(
                ws_id, candidates, probe_single_activity=False, memo=memo
            )
            if resolved.container_id is None:
                continue
            canonical = next(
                c for c in candidates if c.id == resolved.container_id
            )
            attached, windows = self._work_session_windows(canonical, memo)
            out.append(WorkspaceWindows(
                workspace_id=ws_id, container_id=canonical.id,
                attached=attached, windows=windows))
        return out
