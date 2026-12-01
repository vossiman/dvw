# dvw-catalog

Authoritative DevPod workspace **catalog + container resolver**, running on the
Docker host (`vossisrv` in the reference deployment — the install adapts to
whatever user/host you run it on). One small FastAPI service with **local Docker
access** that owns three things:

1. the `catalog.json` (which workspaces exist),
2. generated SSH defaults plus persistent custom overrides, and
3. the *canonical-container resolver* (workspace id → container).

Because the service lives **on the box with the Docker socket**, it answers
"which container is workspace X, right now?" authoritatively and in
milliseconds — no client-side polling, no cross-machine write-races, no slug
heuristics over SSH.

> Design rationale and the full dvw-integration plan live in the devMachine
> repo under `docs/superpowers/specs/` and `docs/superpowers/plans/`.

## Architecture in one picture

```
laptop (Mint / WSL)                         vossisrv (Ubuntu 24.04)
┌────────────────┐   ssh + curl            ┌──────────────────────────────┐
│ dvw (bash)     │ ──unix-socket curl────▶ │ dvw-catalog (FastAPI/uvicorn) │
│  dvw lib/*.sh  │                         │  /run/dvw-catalog/catalog.sock │
└────────────────┘                         │   ├─ catalog.json (atomic)     │
   no sync layer.                          │   ├─ ssh-blueprint*.conf       │
   no open TCP port.                       │   └─ docker.sock ──▶ deep inspect
                                           └──────────────────────────────┘
```

No TCP port is ever opened: uvicorn binds a unix socket, and clients reach it
over the SSH they already use (`ssh vossisrv -- curl --unix-socket …`). SSH key
auth + `0660 vossi:vossi` socket perms *is* the auth boundary.

## API (`/v1`)

| Method & path | Purpose |
|---|---|
| `GET /health` | liveness: docker reachable? store writable? workspace count |
| `GET /catalog` | whole catalog, legacy schema (for `dvw doctor` / jq) |
| `GET /workspaces` | list, MRU order |
| `GET /workspaces/{id}` · `POST` · `PATCH` · `DELETE` | workspace CRUD |
| `POST /workspaces/{id}/touch` | bump `last_used_at` |
| **`GET /workspaces/{id}/container`** | **resolve canonical container** (bind-mount + tmux tie-break) |
| **`GET /workspaces/{id}/inspect`** | **deep inspect**: state, health, mounts, cpu/mem, disk, liveness |
| `GET /repos` · `GET /repos/by-url` · `POST` | repo MRU + per-repo last branch |
| `GET /defaults` · `PUT /defaults` | global provider default |
| `GET /blueprint` · `PUT /blueprint` | effective SSH blueprint; PUT remains compatible with whole-file clients |
| `GET /blueprint/custom` · `PUT /blueprint/custom` | persistent operator overrides with optimistic revision checks |
| `GET /containers/status` | bulk liveness (alive/stale/stopped/absent) — replaces dvw's SSH probe |
| `GET /containers/waiting` | waiting-flagged tmux windows, newest first (bash `dvw attach`) |
| `GET /containers/windows` | per-workspace tmux window snapshot — id/name/active/activity/waiting/command + session attached count (TUI tree) |
| `GET /containers/orphans` | devpod-labelled containers not in the catalog |

Window snapshots and the bulk status endpoint's container pick use the same
canonical-container resolver as attach/connect.
When duplicate running siblings have no tmux-bearing candidate, the workspace is
omitted instead of exposing window ids that cannot be routed safely. Attached
client counts on the bulk status endpoint are best-effort metadata: probes use
four shared slots and a 250 ms response budget, then fall back to zero so slow
or broken tmux/Docker calls cannot hold up liveness.

Interactive docs at `/docs` (over the socket: `ssh vossisrv -- curl --unix-socket … http://localhost/openapi.json`).

## Layout

```
app/                FastAPI service
  main.py           app factory, lifespan, error envelope, router wiring
  config.py         env-driven settings (CATALOG_*)
  models.py         pydantic v2 — legacy catalog.json schema + resolver results
  store.py          atomic single-writer JSON store (tmp+fsync+rename, asyncio.Lock)
  blueprint_store.py generated defaults, legacy migration, overrides, atomic materialization
  docker_inspect.py local docker: resolver, deep inspect, bulk status, orphans
  deps.py           DI providers, auth, threadpool bridge, resolve TTL cache
  routers/          health, catalog, workspaces, repos, defaults, blueprint, containers
clients/            pointer to the dvw bash shim (the shim itself lives in dvw/lib/)
deploy/             systemd units, backup timer, host-install.sh/host-update.sh, socket-proxy hardening
tests/              pytest suite (CRUD, resolver tie-break parity, store)
```

## Develop

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/python -m pytest -q          # no docker daemon required
uv run uvicorn app.main:app --reload   # dev server on http://127.0.0.1:8000
```

The test suite fakes the Docker layer via dependency overrides, so it runs
anywhere. The resolver tie-break tests drive the *real* `DockerInspector`
against a fake docker client to pin dvw's exact semantics.

## Deploy

Runs as a **systemd service on the Docker host** (the reference host is
`vossisrv`), deployed from a git checkout on the box (so updates are `git pull`,
no laptop in the loop). `host-install.sh` rewrites the units' `User=`/`Group=`
to whoever runs it, so it isn't tied to `vossi`.

**First time** — run as your normal user on the host (reference: `vossi@vossisrv`):

```bash
sudo install -d -o "$USER" -g "$USER" /opt/dvw
git clone -b main https://github.com/vossiman/dvw.git /opt/dvw
/opt/dvw/catalog-service/deploy/host-install.sh
```

`host-install.sh` is idempotent: it symlinks `/opt/dvw-catalog` → the checkout
(so the systemd unit is path-stable across pulls), creates the `/var/lib/dvw-catalog`
data dir + its git-backup repo, `uv sync --frozen`s the venv, installs the units,
adds a narrow passwordless-restart sudoers drop-in, reenables + starts everything,
and smoke-tests `/v1/health`.

"Outdated" means a container is not running the image that
`ghcr.io/vossiman/devbox-base:latest` names right now (`CATALOG_LATEST_IMAGE`).
The build moves that tag only after its smoke test passes, so it is the newest
green image. The service resolves the tag on the registry with an anonymous
pull token to every digest a container can report for it (top-level manifest
or index, the host platform's manifest, and the config digest). A container
counts as current when its own image ID matches one of them. The tag string
itself is never compared. Lookup failures are logged and keep the last good
value (or report "unknown" until there is one), and the refresh runs in the
background, so status requests never wait on the registry.

**Backup (DVW-14, DVW-15)** — `dvw-catalog-backup.timer` commits and pushes
the data dir nightly to `CATALOG_BACKUP_REMOTE` from `/opt/dvw-catalog/catalog.env`
(a private GitHub repo, `vossiman/dvw-catalog-data` on vossisrv; the installer
and updater set it as `origin` and register `gh-token-helper` for the push).
Unset means no off-box copy. Set `CATALOG_BACKUP_PUSH_URL` in the same file
to a Kuma push monitor URL and the unit GETs it after each successful push;
a stopped timer or a failing push then shows up as a silent monitor. Unset
means no heartbeat.

**Updates** — one command on the box:

```bash
/opt/dvw/catalog-service/deploy/host-update.sh   # git pull + uv sync + restart
```

**Seeding the catalog** — the service starts with an empty catalog. To import an
existing `catalog.json` and legacy `ssh-blueprint.conf`, copy them into the data
dir, then `restart`. The blueprint migrates on first API access. Use
`restart` (not `stop`/`start`): it's the verb the install's sudoers drop-in
whitelists passwordless, and on this single-writer box nothing mutates the
catalog during the copy, so the on-disk file you just dropped in wins.

```bash
# from wherever the files live, e.g. your dev box:
scp catalog.json       vossi@vossisrv:/var/lib/dvw-catalog/catalog.json
scp ssh-blueprint.conf vossi@vossisrv:/var/lib/dvw-catalog/ssh-blueprint.conf
# then on vossisrv (the .service suffix matches the passwordless sudoers rule):
sudo systemctl restart dvw-catalog.service
```

### Lifecycle coupling to Docker

The unit declares `Requires=docker.service` (it needs the Docker socket) and
`WantedBy=multi-user.target docker.service`.

The second `WantedBy` target is load-bearing and easy to drop by accident.
`Requires=` propagates **stop but not start**: stopping Docker takes
`dvw-catalog` down with it, and starting Docker again does *not* bring it back.
Without the reverse `Wants`, any `systemctl stop docker` — a daemon upgrade, a
`data-root` migration — leaves the service dead indefinitely, with no error in
its journal beyond a clean shutdown. It was found this way on vossisrv on
2026-08-20, 20 minutes after the fact, only because a client call failed.

Because enablement symlinks are written at `enable` time, a change to
`[Install]` reaches an already-installed host only via `systemctl reenable` —
`daemon-reload` does not rewrite them, and plain `enable` only adds what is
missing. Both `host-install.sh` and `host-update.sh` therefore run `reenable`
(the sudoers drop-in whitelists it). To confirm on a host:

```bash
ls -l /etc/systemd/system/docker.service.wants/dvw-catalog.service
```

## SSH blueprint persistence

The effective `ssh-blueprint.conf` is a generated compatibility artifact. Its
sources are:

- managed defaults embedded in the service and versioned with the code;
- `ssh-blueprint.custom.conf`, which contains durable operator overrides; and
- `ssh-blueprint.meta.json`, which records schema and managed-default versions.

On first access, an existing raw blueprint is backed up to
`ssh-blueprint.legacy.bak`. Recognized historical defaults are removed while
unknown content is preserved byte-for-byte as custom configuration. Generated
blocks are always recognized as generated, whatever their version and however
the copy's final newline survived the trip — the documented `scp` seeding path
loses it, and a file dropped in that way must migrate rather than be mistaken
for operator data. Recognizing every version is not a downgrade path, though: a
block generated by a *newer* service is refused with `409` rather than stripped
and re-emitted at this service's version, which would roll back the SSH config
of every client that synced next. That check reads the version out of the marker
itself, so it holds even for a file copied in without its metadata. The effective
file is then written atomically with custom directives first, because OpenSSH
uses the first value it obtains for each parameter.

Note that `GET` writes: it migrates, repairs and rematerializes on demand, so
the data dir has to be writable. Reads never fail on recoverable state — if
generated markers ever end up inside the custom file, the next read strips them
and reports `custom_sanitized`, because a rejected read has no recovery path
through the API and would wedge every later request.

Use `PUT /v1/blueprint/custom` with the revision returned by
`GET /v1/blueprint/custom` (or `If-Match`) for explicit updates. The legacy
whole-file `PUT /v1/blueprint` remains available: it accepts raw custom content
or an effective document generated by this service (any managed version;
trailing newlines are normalized, so a round trip through a shell's `$(...)` is
not mistaken for an edit). Requests with a stale revision, a genuinely edited
managed section, or metadata from a newer service schema return `409` rather
than silently losing or downgrading configuration.

The blocking file I/O runs off the event loop, serialized by a lock held *in the
worker thread*. That placement is deliberate: a disconnected client cancels the
handler task, which cannot stop a thread already mid-write, so a lock owned by
the awaiting coroutine would be released while its writer was still running and
let the next request interleave with it.

Hardening: the service talks to Docker through `dvw-docker-proxy`, a route
allowlisting proxy reachable only over a mode-0600 unix socket, so the
`vossi` user never needs to be in the `docker` group. See
`deploy/docker-proxy.md`.

## Configuration

All env vars are prefixed `CATALOG_` (see `deploy/catalog.env.example`):
`CATALOG_DATA_DIR`, `CATALOG_DOCKER_HOST`, `CATALOG_TOKEN`,
`CATALOG_RESOLVE_CACHE_TTL`, `CATALOG_T3_ENVS_DIR` (see
[Automatic stop](#automatic-stop)), `CATALOG_CANONICAL_REPO` (its `devcontainer.json`
at the newest `main` commit with passing tests is what `missing_mounts` in the
status and inspect responses is measured against) and
`CATALOG_CANONICAL_DEVCONTAINER_URL` (overrides it).
Clients use `DVW_CATALOG_HOST` / `DVW_CATALOG_SOCK`
/ `DVW_CATALOG_TOKEN`.

## Workspace activity and automatic stop

`GET /v1/containers/activity` returns the catalogue's shared activity snapshot.
A background task samples catalogued workspaces every 30 seconds, even with no
TUI open. Each row reports `state`, `reasons`, `signals`, `observed_at`,
`idle_since`, `idle_seconds`, `remaining_seconds`, `timeout_seconds`,
`always_on` (the stored flag), `t3` (`off`, `running`, `down` or `unknown`) and
`observation_only` (`true` while automatic stop is off, `false` when
`CATALOG_ACTIVITY_ENFORCE=true`; see [Automatic stop](#automatic-stop) below),
plus `stop` when an automatic stop was recorded.

The default timeout is 60 minutes. Configure a workspace through the existing
`PATCH /v1/workspaces/{id}` API with `{"idle_timeout_minutes":30}` or
`{"always_on":true}`. The timeout accepts whole minutes from 1 to 10080;
`always_on` defaults to false. Overrides persist in the catalogue. Observation
history is deliberately in memory: service restarts begin a new observation
period. Policy changes also reset idle credit. `dvw always-on <id> [on|off]`
reads and sets the flag. Only `DELETE` drops it, and only `dvw rm` sends that;
a later create starts with it off.

The state `always-on` does not mean the flag is set: a running T3 server gives
it too. Read `always_on` and `t3` to tell them apart. T3 enabled with no server
is `t3: "down"`. On a running workspace without the flag it comes with
`state: "unknown"`, or `active` while a session runs. With the flag set the
state is `always-on`, and without a running container it is `stopped`. It has no state or reason of its own because released clients drop a record
with a value they do not know, while they ignore unknown fields; `unknown` is
also what they can show without claiming that T3 is up or the flag is set.

A live tmux session (including detached), recognized Cursor/VS Code connection,
interactive terminal, or coding agent gives positive activity evidence. Idle
requires every signal to be measured and zero, a complete probe, and a single
running container with a known start time. Missing/old probes, failed scans,
duplicate running siblings and observations older than 90 seconds report
unknown. A gap longer than 90 seconds or a container restart resets idle time.
Slow batches cannot refresh the age of an earlier sample. When the countdown
reaches zero, observation mode only reports that the workspace would stop now;
with automatic stop on, the workspace is stopped (see
[Automatic stop](#automatic-stop)).

The matching `aiCodingBaseSetup` probe extension is required for idle detection.
Older schema-1 probes remain compatible but cannot establish idle. Install/sync
the new blueprint probe in workspaces, redeploy the catalogue service, and update
the TUI client to see this feature end to end.
Validate the observation against real Cursor connect/disconnect and detached
agent sessions before turning on automatic stop.

Detection currently covers the workspace user, default tmux socket (other tmux
servers prevent an absence conclusion), and DevPod TCP connections to recognized
`.cursor-server`/`.vscode-server` executables. Residual IDE processes alone do not
count as connected; unsupported connected IDE transports report unknown when
recognized. Processes hidden from the probe or alternate IDE installation paths
are not universally detectable. Always-on is appropriate for workspaces hosting
services you want available even when no coding session is open. General service
traffic is not treated as coding activity.

### Automatic stop

With `CATALOG_ACTIVITY_ENFORCE=true` the catalog stops a workspace container
once it has accumulated its idle timeout. It is off by default.

- Exempt: workspaces with `always_on: true`; any workspace running a T3 server
  (reported by the probe as `t3_servers`); and any workspace whose T3 is
  enabled but down, meaning `<id>/aicoding/enabled` exists below
  `CATALOG_T3_ENVS_DIR` (default `~/devpod/t3-envs`, empty disables the check).
  `t3-stop` in the container removes that file, and the countdown then starts
  from zero. Anything but a regular file there, and any error other than
  "not found", blocks the stop and is named in
  the history note. The service warns at startup when the folder is missing,
  since every workspace then counts as not enabled.
- Update the Docker proxy first (`dvw-docker-proxy`, see `deploy/docker-proxy.md`).
  With an old proxy every stop is denied and recorded as `stop-failed`.
- Before stopping, the catalog takes a fresh uncached sample and stops only if
  the countdown is unchanged. Any unknown, partial or stale measurement blocks
  the stop.
- `POST /v1/workspaces/{id}/touch` resets the countdown and waits for a stop in
  flight. dvw sends it first on connect and on `dvw start`.
- Outcomes are in `GET /v1/containers/activity` (`stop`) and, durably, in
  `GET /v1/containers/activity/history` (events `stop`, `stop-failed`). Change
  events carry `always_on` and `t3`, and a change of either is an event.
- The probe does not see processes of other users, agents outside its fixed
  list, IDE connections that are not TCP, or background jobs without a
  terminal. Set `always_on` for a workspace that depends on those:
  `dvw always-on <id> on`.
- Rollback: set the variable to `false` and restart `dvw-catalog`.
