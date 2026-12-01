#!/usr/bin/env bash

cmd_list() {
  catalog_workspace_ids
}

cmd_rm() {
  local yes=0 arg args=()
  for arg in "$@"; do
    [[ "$arg" == "--yes" ]] && { yes=1; continue; }
    args+=("$arg")
  done
  set -- "${args[@]}"
  local id="${1:-}"
  if [[ -z "$id" ]]; then
    ui_error "usage: dvw rm <workspace-id> [--yes]"
    return 1
  fi
  if ! catalog_workspace_id_valid "$id"; then
    ui_error "not a workspace id: $id"
    return 1
  fi
  if ! catalog_workspace_get "$id" >/dev/null 2>&1; then
    ui_error "workspace not in catalog: $id"
    ui_info "(if it exists in DevPod but not the catalog, use \`devpod delete $id\` directly)"
    return 1
  fi

  # The flag lives in the catalog entry, so it goes with it.
  local had_always_on
  had_always_on=$(catalog_workspace_always_on "$id" 2>/dev/null) || had_always_on=""
  [[ "$had_always_on" != on ]] \
    || ui_status_warn "$id has always-on set; removing it drops that setting"

  local known_locally=0
  if command -v devpod >/dev/null 2>&1 \
     && devpod list --output json 2>/dev/null \
        | jq -e --arg id "$id" '.[] | select(.id == $id)' >/dev/null; then
    known_locally=1
  fi

  if (( known_locally )); then
    _dvw_load_running_ids
    if printf '%s\n' "$DVW_RUNNING_IDS" | grep -qFx "$id"; then
      if (( ! yes )) && ! ui_confirm "Workspace $id is running. Delete it?"; then
        ui_info "aborted"
        return 1
      fi
    fi
    ui_action "removing" "$id"
    _dvw_run_or_print devpod delete "$id" || {
      ui_error "devpod delete failed; catalog not modified"
      return 1
    }
  else
    ui_action "removing" "$id (catalog-only — not registered with this machine's devpod)"
    if (( ! yes )) && ! ui_confirm "Remove catalog entry only? Remote provider state may be left orphaned."; then
      ui_info "aborted"
      return 1
    fi
  fi

  if [[ "${DVW_DRY_RUN:-}" == "1" ]]; then
    ui_info "[dry-run] would remove $id from catalog"
    return 0
  fi
  catalog_workspace_remove "$id" || {
    ui_status_warn "catalog write failed — run \`dvw doctor\`"
    return 1
  }
  # Strip the per-workspace ssh alias this machine may have registered, so
  # removing a workspace doesn't leave a dangling `Host <id>.devpod` stanza.
  # No-op when no local stanza exists (e.g. catalog-only removal on a machine
  # that never opened it).
  _dvw_remove_ssh_alias "$id"
  [[ "$had_always_on" != on ]] \
    || ui_status_warn "always-on was dropped with $id; if you create it again: dvw always-on $id on"
}

# dvw always-on <id> [on|off]: the stored flag that exempts a workspace from
# the automatic stop. Without a value it prints on or off.
cmd_always_on() {
  local id="${1:-}" value="${2:-}"
  if [[ -z "$id" || "$id" == -* ]] || (($# > 2)) \
     || [[ $# -eq 2 && "$value" != on && "$value" != off ]]; then
    ui_error "usage: dvw always-on <workspace-id> [on|off]"
    return 1
  fi
  if ! catalog_workspace_id_valid "$id"; then
    ui_error "not a workspace id: $id"
    return 1
  fi
  if ! catalog_workspace_get "$id" >/dev/null 2>&1; then
    ui_error "workspace not in catalog: $id"
    return 1
  fi
  if [[ -z "$value" ]]; then
    catalog_workspace_always_on "$id"
    return $?
  fi
  if [[ "${DVW_DRY_RUN:-}" == "1" ]]; then
    ui_info "[dry-run] would set always-on $value for $id"
    return 0
  fi
  catalog_workspace_set_always_on "$id" "$value" || return 1
  ui_status_ok "always-on $value: $id"
}

cmd_stop() {
  local id="${1:-}"
  if [[ -z "$id" ]]; then
    ui_error "usage: dvw stop <workspace-id>"
    return 1
  fi
  ui_action "stopping" "$id"
  _dvw_run_or_print devpod stop "$id"
}

# dvw update — manual, user-invoked in-place update. NEVER called automatically.
# Standalone checkout: pull latest main, re-run the installer, refresh the
# version marker. Submodule checkout (e.g. devMachine pins devpod/dvw): follow
# the parent's pins instead — see lib/update-super.sh.
cmd_update() {
  . "$DVW_ROOT/lib/version.sh"
  if command -v dvw_is_managed_install >/dev/null 2>&1 && dvw_is_managed_install; then
    local managed_updater=""
    if command -v aicoding-auto-update >/dev/null 2>&1; then
      managed_updater=$(command -v aicoding-auto-update)
    elif [[ -x "$HOME/.local/bin/aicoding-auto-update" ]]; then
      managed_updater="$HOME/.local/bin/aicoding-auto-update"
    else
      ui_error "aicoding-auto-update is unavailable for this managed dvw install"
      return 1
    fi
    ui_info "updating managed dvw through the common updater"
    "$managed_updater" --once </dev/null
    return $?
  fi
  local super
  super=$(git -C "$DVW_ROOT" rev-parse --show-superproject-working-tree 2>/dev/null || true)
  if [[ -n "$super" ]]; then
    . "$DVW_ROOT/lib/update-super.sh"
    _dvw_update_superproject "$super"
    return $?
  fi
  ui_info "updating dvw in $DVW_ROOT"
  if ! git -C "$DVW_ROOT" pull --ff-only origin main; then
    ui_error "git pull failed — resolve manually in $DVW_ROOT"; return 1
  fi
  bash "$DVW_ROOT/dvw-install.sh" || { ui_error "dvw-install.sh failed"; return 1; }
  # Refresh the "behind main" cache now that HEAD is current. Without this the
  # cached behind-count (written by the throttled background refresher before
  # the pull) survives the 6h TTL, so `dvw doctor` and the startup nudge keep
  # reporting the pre-update count. Fail-open; reuses the refresher's atomic write.
  if command -v _dvw_update_do_refresh >/dev/null 2>&1; then
    DVW_UPDATE_SYNC=1 _dvw_update_do_refresh || true
  fi
  ui_info "dvw now at $(dvw_installed_version)"
}

# Probe-aware start. The provider probe (set in _dvw_load_probe) tells us
# precisely what state the workspace is in, so each case maps to the safe
# action:
#
#   alive       — already running. No-op; print the connect hint.
#   stale       — running but bind mount is dead. Refuse; point to recreate.
#                 `devpod up` here is the wipe footgun.
#   stopped     — container exists, not running. Safe to start via the
#                 wrapper (which still asks the provider as belt-and-braces).
#   absent      — no container at all. Same: safe `devpod up` via wrapper.
#   unreachable — couldn't query the provider from this machine. Refuse —
#                 starting blind risks the wipe path. Surface the ssh error
#                 captured in DVW_PROBE_ERROR.
#   unknown     — legacy entry without uid/HOST snapshot in catalog. Fall
#                 through to the old behavior so legacy workspaces still work.
cmd_start() {
  local id="${1:-}"
  if [[ -z "$id" ]]; then
    ui_error "usage: dvw start <workspace-id>"
    return 1
  fi
  # Before any liveness check: resets the idle countdown and waits out an
  # automatic stop in flight, so "already running" below cannot be a
  # container that is about to stop.
  if ! catalog_workspace_touch "$id" 2>/dev/null; then
    ui_status_warn "$id: the catalog did not confirm this start; an automatic stop may be in progress. Check with: dvw status"
  fi
  _dvw_ensure_local_devpod_state "$id" || return 1
  _dvw_ensure_ssh_alias "$id" || return 1
  _dvw_resolve_canonical_container "$id" || return 1
  _dvw_reap_stale_masters "$id"

  _dvw_load_probe
  local state="${DVW_PROBE_STATE[$id]:-unknown}"
  case "$state" in
    alive)
      ui_status_ok "$id is already running"
      ui_info "  connect: dvw $id"
      return 0
      ;;
    stale)
      ui_error "$id has a stale workspace bind mount — refusing to start"
      ui_info "  \`devpod up\` against a stale-running container is the wipe footgun."
      ui_info "  recover: dvw recreate $id"
      return 1
      ;;
    unreachable)
      ui_error "$id is unreachable from this machine — refusing to start"
      [[ -n "$DVW_PROBE_ERROR" ]] && ui_info "  ssh: $DVW_PROBE_ERROR"
      ui_info "  fix the network/SSH path to the provider, then retry."
      return 1
      ;;
    stopped|absent|unknown|*) : ;;
  esac

  ui_action "starting" "$id (state=$state)"
  _dvw_safe_devpod_up "$id" --ide none || return 1
  catalog_workspace_set_devpod_state "$id" 2>/dev/null || true
}

# Force-rebuild the container so a freshly-pushed devcontainer.json (or any
# image/postCreate change) takes effect.
cmd_recreate() {
  local id="${1:-}"
  if [[ -z "$id" ]]; then
    ui_error "usage: dvw recreate <workspace-id>"
    return 1
  fi
  _dvw_ensure_local_devpod_state "$id" || return 1
  _dvw_resolve_canonical_container "$id" || return 1
  _dvw_reap_stale_masters "$id"
  ui_action "pulling" "$(_dvw_blueprint_pin) on $DVW_CATALOG_HOST"
  _dvw_pull_latest >/dev/null || {
    ui_error "couldn't pull the newest image on $DVW_CATALOG_HOST; not rebuilding onto a stale one"
    return 1; }
  ui_action "recreating" "$id"
  _dvw_run_or_print devpod up "$id" --recreate --ide none || return 1
  # devpod up rewrote its own SSH stanza (ForwardAgent yes) — reconcile it.
  # This path bypasses _dvw_safe_devpod_up, so it needs its own call.
  _dvw_ensure_ssh_alias "$id" || true
  catalog_workspace_set_devpod_state "$id" 2>/dev/null || true
}

# Banner + column-aligned colored rows. Columns: id, repo@branch,
# <state-glyph>, last:<ts>, on:<host>. Same 5-state colorization as the
# picker: ● running / ⚠ stale / ○ stopped / ✗ absent / ? unreachable.
#
# Backed by the provider-first probe (one ssh to vossisrv, see
# _dvw_load_probe in connect.sh). The footer surfaces ssh errors for the
# unreachable case so "I can't ask the provider" is never silently rendered
# as "container is down".
cmd_status() {
  _dvw_load_running_ids
  ui_banner "dvw status"
  local raw
  raw=$(catalog_read 2>/dev/null | jq -r \
        --arg alive       "$DVW_ALIVE_IDS" \
        --arg stale       "$DVW_STALE_IDS" \
        --arg stopped     "$DVW_STOPPED_IDS" \
        --arg absent      "$DVW_ABSENT_IDS" \
        --arg unreachable "$DVW_UNREACHABLE_IDS" \
        --arg outdated    "$DVW_OUTDATED_IDS" '
    def lines: split("\n") | map(select(. != ""));
    ($alive | lines)       as $a |
    ($stale | lines)       as $s |
    ($stopped | lines)     as $o |
    ($absent | lines)      as $b |
    ($unreachable | lines) as $u |
    ($outdated | lines)    as $od |
    def shortrepo:
      sub("^git@github\\.com:"; "")
      | sub("^https://github\\.com/"; "")
      | sub("\\.git$"; "");
    .workspaces | sort_by(.last_used_at) | reverse | .[]
    | [
        .id,
        ((.repo | shortrepo) + "@" + .branch),
        (.id as $id
         | (if   ($s | index($id)) then "⚠ stale"
            elif ($a | index($id)) then "● running"
            elif ($o | index($id)) then "○ stopped"
            elif ($b | index($id)) then "✗ absent"
            elif ($u | index($id)) then "? unreachable"
            else                        "? unknown" end)
           + (if ($od | index($id)) then " ⬆" else "" end)),
        ("last:" + .last_used_at),
        ("on:" + .created_on)
      ] | @tsv
  ')
  if [[ -z "$raw" ]]; then
    ui_info "no workspaces in catalog"
    return 0
  fi
  printf '%s\n' "$raw" \
    | column -t -s $'\t' -o '  ·  ' \
    | _ui_colorize_workspace_row \
    | sed 's/^/  /'

  # Footer: surface anything the row colorization can't fully explain.
  if [[ -n "$DVW_UNREACHABLE_IDS" ]]; then
    echo
    ui_status_warn "provider unreachable from this machine"
    [[ -n "$DVW_PROBE_ERROR" ]] && ui_info "  ssh: $DVW_PROBE_ERROR"
    ui_info "  rows shown as \`? unreachable\` reflect the inability to ask the"
    ui_info "  provider — NOT that the containers are down."
  fi
  if [[ -n "$DVW_STALE_IDS" ]]; then
    echo
    while IFS= read -r id; do
      [[ -z "$id" ]] && continue
      ui_status_warn "$id has a stale workspace bind mount — \`dvw recreate $id\` to fix"
    done <<<"$DVW_STALE_IDS"
  fi
  if [[ -n "$DVW_ABSENT_IDS" ]]; then
    echo
    while IFS= read -r id; do
      [[ -z "$id" ]] && continue
      ui_status_warn "$id is in the catalog but no container exists on its provider"
      ui_info "  start it: dvw start $id   |   remove the stale catalog entry: dvw rm $id"
    done <<<"$DVW_ABSENT_IDS"
  fi
  if [[ -n "${DVW_OUTDATED_IDS:-}" ]]; then
    echo
    while IFS= read -r id; do
      [[ -z "$id" ]] && continue
      ui_status_warn "$id is running an image older than the blueprint, \`dvw pin-rebuild $id\` to update"
    done <<<"$DVW_OUTDATED_IDS"
  fi
  _dvw_status_missing_mounts
}

_dvw_status_missing_mounts() {
  local id
  while IFS= read -r id; do
    [[ -z "$id" ]] && continue
    [[ -n "${DVW_PROBE_MOUNTS_RECREATE[$id]:-}" ]] &&
      ui_status_warn "$id lacks mounts its devcontainer.json has: ${DVW_PROBE_MOUNTS_RECREATE[$id]}, \`dvw recreate $id\` to add them"
    [[ -n "${DVW_PROBE_MOUNTS_ADD[$id]:-}" ]] &&
      ui_status_warn "$id lacks mounts: ${DVW_PROBE_MOUNTS_ADD[$id]}, pull its checkout, add any its devcontainer.json still lacks, then \`dvw recreate $id\`"
  done < <(printf '%s\n' "${!DVW_PROBE_MOUNTS_RECREATE[@]}" "${!DVW_PROBE_MOUNTS_ADD[@]}" | sort -u)
  return 0
}

# uv check, extracted for testability. Returns 0 (ok) / 1 (warn).
# Warn-only: without uv, bare `dvw` can't launch the TUI and errors out
# instead (no menu fallback — TUI-only since 2026-08-10).
_dvw_doctor_check_uv() {
  if command -v uv >/dev/null; then
    ui_status_ok "uv: $(uv --version 2>/dev/null)"
    return 0
  fi
  ui_status_warn "uv: not on PATH — bare \`dvw\` will error without it (install: https://docs.astral.sh/uv/)"
  return 1
}

# `devpod up` clones the workspace repo over HTTPS and answers the container's
# credential request by running `git credential fill` on THIS machine, so a
# client without a github HTTPS credential helper can't create workspaces
# from private repos, even when its SSH github auth is fine. Config-only
# check: never touches the network, never reads a credential value.
_dvw_doctor_check_github_https() {
  local helpers
  helpers=$({ git config --get-all credential.https://github.com.helper
              git config --get-all credential.helper; } 2>/dev/null | grep -v '^$' || true)
  if [[ -n "$helpers" ]]; then
    ui_status_ok "github HTTPS auth: git credential helper configured"
    return 0
  fi
  ui_status_warn "github HTTPS auth: no git credential helper — \`dvw new\` clones over HTTPS, so private repos will fail (fix: \`gh auth setup-git\`)"
  return 1
}

# Print one line per running sibling of a duplicated workspace, with the two
# facts that actually decide which to remove:
#
#   tmux `work`  — the resolver's tie-break. The sibling that has one is where
#                  connect routes; removing it is what you must NOT do.
#   /workspaces  — root:root means setup-user never ran, i.e. created and
#                  abandoned before provisioning. That is the dud.
#
# Verdicts are advisory and deliberately conservative: anything that is not
# clearly one or the other prints "unclear" rather than a guess. Never removes
# anything.
_dvw_doctor_sibling_detail() {
  local id="$1" body
  body=$(_catalog_req GET "/v1/workspaces/$id/siblings" 2>/dev/null) || {
    ui_info "           (sibling detail unavailable — catalog service predates /siblings?)"
    return 0
  }
  local cid name tmux owner verdict short
  while IFS=$'\t' read -r cid name tmux owner; do
    [[ -z "$cid" ]] && continue
    if [[ "$tmux" != "-1" ]]; then
      verdict="KEEP    (live tmux \`work\` — connect routes here)"
    elif [[ "$owner" == root:* ]]; then
      verdict="DUD     (never provisioned — /workspaces still $owner)"
    else
      verdict="unclear (provisioned, but no tmux \`work\` session)"
    fi
    short="${cid:0:12}"
    ui_info "           $short  ${name:-?}  $verdict"
  done < <(jq -r '.[] | "\(.container_id)\t\(.container_name // "")\t\(.tmux_work_activity)\t\(.workspaces_owner // "")"' <<<"$body")
}

cmd_doctor() {
  local fail=0 warn=0

  ui_banner "dvw doctor" "health check across all dvw surfaces"

  # Effective client wiring (env > config file > default) up front, so a wrong
  # host is visible here instead of as a mysterious "unreachable" downstream.
  ui_info "catalog endpoint: $(catalog_path)"
  ui_info "catalog transport: bash CLI = per-call SSH+curl socket; TUI may use ssh -L forward — mismatch explains TUI-only failures"
  ui_info "default provider: ${DVW_PROVIDER:-vossisrv}"
  [[ -r "$DVW_CONFIG" ]] && ui_info "config file: $DVW_CONFIG"

  # Provider probe — surfaced first because every cross-machine "container
  # not running" symptom traces back through this. Forces a probe load and
  # reports whether ssh to the provider host succeeded plus the resulting
  # per-state buckets. Read-only on the provider; cannot mutate containers.
  _dvw_load_probe
  _dvw_load_running_ids
  if [[ -n "$DVW_UNREACHABLE_IDS" ]] && [[ -z "$DVW_ALIVE_IDS$DVW_STALE_IDS$DVW_STOPPED_IDS$DVW_ABSENT_IDS" ]]; then
    ui_status_fail "provider probe: unreachable from this machine"
    [[ -n "$DVW_PROBE_ERROR" ]] && ui_info "          ssh: $DVW_PROBE_ERROR"
    fail=$((fail+1))
  elif [[ -n "$DVW_UNREACHABLE_IDS" ]]; then
    ui_status_warn "provider probe: partial (some hosts unreachable)"
    [[ -n "$DVW_PROBE_ERROR" ]] && ui_info "         ssh: $DVW_PROBE_ERROR"
    warn=$((warn+1))
  else
    local n_alive n_stale n_stopped n_absent
    n_alive=$(grep -c . <<<"$DVW_ALIVE_IDS" || true)
    n_stale=$(grep -c . <<<"$DVW_STALE_IDS" || true)
    n_stopped=$(grep -c . <<<"$DVW_STOPPED_IDS" || true)
    n_absent=$(grep -c . <<<"$DVW_ABSENT_IDS" || true)
    ui_status_ok "provider probe: alive=$n_alive stale=$n_stale stopped=$n_stopped absent=$n_absent"
  fi

  # Duplicate sibling containers. NOT the same as orphans: an orphan's workspace
  # id is absent from the catalog, whereas siblings are two live containers for
  # a workspace the catalog knows about — so the orphan check below cannot see
  # them. This state is invisible in `dvw status` too (bulk status picks an
  # arbitrary running winner), yet connect REFUSES it as ambiguous unless one
  # has a tmux `work` session. That combination — "✓ all checks passed" while
  # `dvw <id> --ssh` hard-fails — is what this check exists to end.
  local dup_id dup_n n_dups=0
  for dup_id in "${!DVW_PROBE_SIBLINGS[@]}"; do
    dup_n="${DVW_PROBE_SIBLINGS[$dup_id]}"
    [[ "$dup_n" =~ ^[0-9]+$ ]] || continue
    if (( dup_n > 1 )); then
      if (( n_dups == 0 )); then
        ui_status_warn "duplicate container(s): a workspace has >1 running container — connect will refuse it"
        warn=$((warn+1))
      fi
      n_dups=$((n_dups+1))
      ui_info "         $dup_id · $dup_n running containers"
      _dvw_doctor_sibling_detail "$dup_id"
    fi
  done
  if (( n_dups > 0 )); then
    ui_info "         removal is never automatic — verify, then \`docker rm -f <id>\` on the provider"
  fi

  # Orphan containers: labelled devpod containers whose uid isn't claimed
  # by any agent workspace dir. Tier 1 surface: per-orphan name/state/mount
  # status so the user can decide at a glance whether to inspect further.
  # An orphan may STILL contain uncommitted work or unpushed commits inside
  # its bind-mounted /workspaces dir — never recommend automatic cleanup.
  # The deeper git-state audit (Tier 2) is reachable from the menu when any
  # orphan exists.
  if [[ -n "${DVW_PROBE_ORPHAN_NAMES:-}" ]]; then
    local n_orphans orphan_name
    n_orphans=$(grep -c . <<<"$DVW_PROBE_ORPHAN_NAMES" || true)
    ui_status_warn "$n_orphans orphan container(s) on provider — may contain data, verify before removing"
    warn=$((warn+1))
    while IFS= read -r orphan_name; do
      [[ -z "$orphan_name" ]] && continue
      local info="${DVW_PROBE_ORPHAN_INFO[$orphan_name]:-}"
      if [[ -n "$info" ]]; then
        local o_host o_uid o_state o_mstatus o_msrc o_wsdest
        IFS=$'\t' read -r o_host o_uid o_state o_mstatus o_msrc o_wsdest <<<"$info"
        case "$o_mstatus" in
          alive)
            ui_info "          container $orphan_name · uid $o_uid · $o_state · /workspaces/$o_wsdest mount alive (may contain data)"
            ;;
          deleted)
            ui_info "          container $orphan_name · uid $o_uid · $o_state · /workspaces/$o_wsdest mount stale (deleted inode — workspaces data unrecoverable)"
            ;;
          nomount)
            ui_info "          container $orphan_name · uid $o_uid · $o_state · no /workspaces mount"
            ;;
          *)
            ui_info "          container $orphan_name · uid $o_uid · $o_state · mount status unknown"
            ;;
        esac
      else
        ui_info "          $orphan_name (no detail available)"
      fi
    done <<<"$DVW_PROBE_ORPHAN_NAMES"
    ui_info "         (run \`dvw audit\` for git status / unpushed / stashes inside each)"
  fi

  # catalog readable (served by the catalog service)
  local cat_data
  if cat_data=$(catalog_read 2>&1); then
    ui_status_ok "catalog: readable, version=$(echo "$cat_data" | jq -r .version)"
  else
    ui_status_fail "catalog: $cat_data"
    fail=$((fail+1))
  fi

  # ssh blueprint sync (delegates to ssh-sync.sh, which uses ui_status_*)
  ssh_sync_doctor

  # per-workspace ssh alias coverage: every catalog workspace should resolve a
  # local `<id>.devpod` ProxyCommand. Misses mean this machine can't open them
  # until `dvw <id>` (which now self-registers) or `dvw start <id>` runs.
  local _alias_missing=()
  local _wid
  while IFS= read -r _wid; do
    [[ -z "$_wid" ]] && continue
    _dvw_alias_defined "$_wid" || _alias_missing+=("$_wid")
  done < <(catalog_read 2>/dev/null | jq -r '.workspaces[]?.id' 2>/dev/null)
  if (( ${#_alias_missing[@]} == 0 )); then
    ui_status_ok "ssh aliases: all catalog workspaces resolve locally"
  else
    ui_status_warn "ssh aliases: missing for ${_alias_missing[*]} — run \`dvw <id>\` to register (auto on connect)"
    warn=$((warn+1))
  fi

  # ssh alias CONTENT drift (review 2026-08-21): DevPod rewrites its stanza
  # with `ForwardAgent yes` and an un-pinned ProxyCommand on every `devpod up`,
  # and the #49 reconcile only runs when that workspace is connected from THIS
  # machine — a block that went stale stays stale indefinitely. Agent
  # forwarding is a security failure, not style: both lines exist to keep the
  # workstation's agent out of every container process.
  local _drift_line _drift_id _drift_kind
  local -a _agent_bad=() _fwd_bad=()
  while IFS= read -r _drift_line; do
    [[ -z "$_drift_line" ]] && continue
    IFS=$'\t' read -r _drift_id _drift_kind <<<"$_drift_line"
    case "$_drift_kind" in
      agent) _agent_bad+=("$_drift_id") ;;
      proxy) _fwd_bad+=("$_drift_id") ;;
    esac
  done < <(_dvw_doctor_scan_alias_drift)
  if (( ${#_agent_bad[@]} > 0 )); then
    ui_status_fail "ssh aliases forwarding the agent: ${_agent_bad[*]} (ForwardAgent yes) — run \`dvw <id>\` once to reconcile"
    fail=$((fail+1))
  fi
  if (( ${#_fwd_bad[@]} > 0 )); then
    ui_status_warn "ssh aliases missing --agent-forwarding=false in ProxyCommand: ${_fwd_bad[*]} — devpod re-forwards over its own transport without it"
    warn=$((warn+1))
  fi

  # devpod
  local devpod_providers=""
  local -a needed_providers=() missing_providers=()
  if command -v devpod >/dev/null; then
    ui_status_ok "devpod: $(devpod version 2>/dev/null | head -1)"
    devpod_providers=$(devpod provider list --output json 2>/dev/null | jq -r 'keys[]?' || true)

    # devpod resolves providers by name, not by type — a workspace.json that
    # says provider=vossisrv fails on a machine that only has a generic `ssh`
    # provider, even though both would dial the same host. Diff the catalog's
    # required names against what's installed and surface each gap.
    if catalog_read >/dev/null 2>&1; then
      mapfile -t needed_providers < <(catalog_read | jq -r '.workspaces[].provider // empty' | grep -v '^$' | sort -u)
      local p
      for p in "${needed_providers[@]}"; do
        grep -qx "$p" <<<"$devpod_providers" || missing_providers+=("$p")
      done
    fi

    if [[ -n "$devpod_providers" ]]; then
      ui_status_ok "devpod providers: $(printf '%s\n' "$devpod_providers" | paste -sd, -)"
    elif (( ${#needed_providers[@]} == 0 )); then
      local _p="${DVW_PROVIDER:-vossisrv}"
      ui_status_fail "devpod providers: none configured (run \`devpod provider add ssh --name $_p --option HOST=<user@host>\` then \`devpod provider use $_p\`)"
      fail=$((fail+1))
    fi
    # If devpod_providers is empty AND needed_providers is non-empty, the loop
    # below emits one fail line per missing provider — more actionable than a
    # generic "none configured".

    local p
    for p in "${missing_providers[@]}"; do
      ui_status_fail "provider \"$p\" referenced by catalog but not installed locally (run \`devpod provider add ssh --name $p --option HOST=$p\`)"
      fail=$((fail+1))
    done
  else
    ui_status_fail "devpod: not on PATH (install: https://devpod.sh)"
    fail=$((fail+1))
  fi

  # jq
  if command -v jq >/dev/null; then
    ui_status_ok "jq: $(jq --version)"
  else
    ui_status_fail "jq: not on PATH"
    fail=$((fail+1))
  fi

  # uv (powers the TUI)
  _dvw_doctor_check_uv || warn=$((warn+1))

  # github HTTPS credentials (workspace clones run over HTTPS)
  _dvw_doctor_check_github_https || warn=$((warn+1))

  # dvw version vs origin/main (advisory; never a doctor failure). Guarded so
  # the check is a no-op if update-check.sh wasn't sourced (e.g. a test that
  # sources commands.sh in isolation).
  if command -v dvw_is_managed_install >/dev/null 2>&1 && dvw_is_managed_install; then
    local _dvw_result _dvw_state _dvw_reason _dvw_success
    if _dvw_result=$(dvw_managed_update_result); then
      _dvw_state=$(jq -r '.state // empty' <<<"$_dvw_result")
      _dvw_reason=$(jq -r '.reason // empty' <<<"$_dvw_result")
      _dvw_success=$(jq -r '.successful_version // empty' <<<"$_dvw_result")
      case "$_dvw_state" in
        current|updated)
          ui_status_ok "dvw: managed update $_dvw_state${_dvw_success:+ at ${_dvw_success:0:12}}" ;;
        blocked|conflict|failed)
          ui_status_warn "dvw: managed update $_dvw_state${_dvw_reason:+ — $_dvw_reason}"
          warn=$((warn+1)) ;;
        *)
          ui_status_ok "dvw: managed update status pending" ;;
      esac
    else
      ui_status_ok "dvw: managed update status pending"
    fi
  elif command -v dvw_update_behind_count >/dev/null 2>&1; then
    dvw_update_refresh_if_stale
    local _dvw_behind; _dvw_behind=$(dvw_update_behind_count)
    if [[ -z "$_dvw_behind" ]]; then
      ui_status_ok "dvw: version check pending (run again after network)"
    elif [[ "$_dvw_behind" -gt 0 ]]; then
      # Under a superproject the count is the PARENT's — name it, so the number
      # matches the repo `dvw update` will fast-forward.
      local _dvw_name=dvw
      command -v dvw_update_target_name >/dev/null 2>&1 && _dvw_name=$(dvw_update_target_name)
      ui_status_warn "$_dvw_name: $_dvw_behind commit(s) behind main — run: \`dvw update\`"
    else
      ui_status_ok "dvw: up to date with main"
    fi
  fi

  # Per-workspace registration status. Catalog is the cross-machine source of
  # truth (served by the catalog service); local devpod state is per-machine and may not yet
  # exist for catalog entries created elsewhere — that's fine, the synthesizer
  # in connect.sh will materialize it on first connect. This block is purely
  # informational and never tries to "fix" anything.
  if command -v devpod >/dev/null && catalog_read >/dev/null 2>&1; then
    _dvw_load_stale_ids   # populates DVW_STALE_IDS via parallel SSH probes
    local known_to_devpod
    known_to_devpod=$(devpod list --output json 2>/dev/null | jq -r '.[].id' || true)
    while IFS= read -r id; do
      [[ -z "$id" ]] && continue
      local has_snapshot=0
      if catalog_workspace_get_devpod_state "$id" >/dev/null 2>&1; then
        has_snapshot=1
      fi
      if grep -qx "$id" <<<"$known_to_devpod"; then
        ui_status_ok "workspace \"$id\": registered locally"
      elif (( has_snapshot )); then
        ui_status_ok "workspace \"$id\": pending sync (will register on first \`dvw $id\`)"
      else
        ui_status_warn "workspace \"$id\": legacy entry — no devpod_state snapshot in catalog (\`dvw rm $id\` then \`dvw new\` to migrate)"
        warn=$((warn+1))
      fi
      # Independent of registration: a running container with a stale bind
      # mount looks healthy to devpod but breaks Cursor. Surface as a fail
      # so the user runs `dvw recreate` before clicking connect.
      if [[ -n "$DVW_STALE_IDS" ]] && grep -qx "$id" <<<"$DVW_STALE_IDS"; then
        ui_status_fail "workspace \"$id\": stale bind mount (cwd is deleted) — \`dvw recreate $id\`"
        fail=$((fail+1))
      fi
    done < <(catalog_workspace_ids)
  fi

  # Offer to add any catalog-referenced provider that's missing locally. Fires
  # on the gap (set difference), not on the empty-list case — so a user who
  # has a generic `ssh` provider installed but whose catalog asks for a named
  # `vossisrv` one still gets the prompt.
  if (( ${#missing_providers[@]} > 0 )) && [[ -t 0 ]]; then
    local p
    for p in "${missing_providers[@]}"; do
      if ! ssh -G "$p" >/dev/null 2>&1; then
        echo
        ui_status_warn "can't auto-add provider \"$p\": no matching \`Host $p\` in ~/.ssh/config"
        continue
      fi
      echo
      if ui_confirm "Add devpod SSH provider \"$p\" using SSH host alias \"$p\"?"; then
        ui_action "adding provider" "$p (devpod provider add ssh --name $p --option HOST=$p)"
        if devpod provider add ssh --name "$p" --option "HOST=$p"; then
          ui_status_ok "added provider \"$p\""
          fail=$((fail-1))
        else
          ui_status_warn "failed to add provider \"$p\" (run \`devpod provider add ssh --name $p --option HOST=$p\` manually)"
        fi
      fi
    done
  fi

  echo
  if (( fail > 0 )); then
    printf '%s✗%s %s%d failure(s)%s, %s%d warning(s)%s\n' \
      "$(_ansi "$DVW_RED" bold)" "$(ui_reset)" \
      "$(_ansi "$DVW_RED")" "$fail" "$(ui_reset)" \
      "$(_ansi "$DVW_YELLOW")" "$warn" "$(ui_reset)"
    if [[ -n "${DVW_PROBE_ORPHAN_NAMES:-}" ]]; then
      ui_info "  audit orphans for unsaved work: \`dvw audit\`"
    fi
  elif (( warn > 0 )); then
    printf '%s⚠%s %s%d warning(s)%s\n' \
      "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)" \
      "$(_ansi "$DVW_YELLOW")" "$warn" "$(ui_reset)"
    if [[ -n "${DVW_PROBE_ORPHAN_NAMES:-}" ]]; then
      ui_info "  audit orphans for unsaved work: \`dvw audit\`"
    fi
  else
    printf '%s✓%s %sall checks passed%s\n' \
      "$(_ansi "$DVW_GREEN" bold)" "$(ui_reset)" \
      "$(_ansi "$DVW_SUBTLE")" "$(ui_reset)"
  fi
  return "$fail"
}

# Tier-2 orphan audit: for each orphan container, surface git state inside
# its /workspaces bind mount so the user can decide whether to copy
# anything out before removing. Its own subcommand (`dvw audit`, not run
# automatically from `dvw doctor`) because it does docker exec per orphan
# and can be slow if there are many.
#
# Container-safety: read-only. The remote script never invokes docker
# rm/stop/restart, never writes to any bind mount, never touches the
# catalog. It only runs `git status / log / stash list` (and `docker
# exec` of those, for running orphans).
cmd_orphans_audit() {
  ui_banner "audit orphan containers" "git status / unpushed / stashes inside each"

  _dvw_load_probe
  if [[ -z "${DVW_PROBE_ORPHAN_NAMES:-}" ]]; then
    ui_info "no orphan containers detected"
    return 0
  fi

  # Group orphans by host so we can do one ssh per host.
  declare -A host_orphans=()
  local name info host
  while IFS= read -r name; do
    [[ -z "$name" ]] && continue
    info="${DVW_PROBE_ORPHAN_INFO[$name]:-}"
    [[ -z "$info" ]] && continue
    host=$(awk -F'\t' '{print $1}' <<<"$info")
    [[ -z "$host" ]] && continue
    host_orphans["$host"]+="$name"$'\n'
  done <<<"$DVW_PROBE_ORPHAN_NAMES"

  local h
  for h in "${!host_orphans[@]}"; do
    _dvw_audit_orphans_on_host "$h" "${host_orphans[$h]}"
  done
}

# Run the audit for one host. Bundles all this host's orphans into a single
# ssh round-trip, passes uid/name/state/mountstatus/mountsrc/wsdest as
# positional args (groups of 6). The remote loops, emits a structured
# block per orphan. Output is parsed and rendered client-side.
_dvw_audit_orphans_on_host() {
  local host="$1" names="$2"
  local args=() name info
  while IFS= read -r name; do
    [[ -z "$name" ]] && continue
    info="${DVW_PROBE_ORPHAN_INFO[$name]:-}"
    [[ -z "$info" ]] && continue
    local _h o_uid o_state o_mstatus o_msrc o_wsdest
    IFS=$'\t' read -r _h o_uid o_state o_mstatus o_msrc o_wsdest <<<"$info"
    args+=("$o_uid" "$name" "$o_state" "$o_mstatus" "$o_msrc" "$o_wsdest")
  done <<<"$names"

  if (( ${#args[@]} == 0 )); then
    return 0
  fi

  ui_action "auditing" "$host (${#args[@]} args / $(( ${#args[@]} / 6 )) orphans)"

  local quoted=""
  local arg
  for arg in "${args[@]}"; do
    quoted+=" $(printf '%q' "$arg")"
  done

  local out rc=0
  out=$(ssh -o ConnectTimeout=10 -o BatchMode=yes "$host" "bash -s --$quoted" 2>&1 <<'REMOTE' || rc=$?
set +e
# Args arrive in groups of 6: uid name state mstatus msrc wsdest
while [ "$#" -ge 6 ]; do
  uid="$1"; name="$2"; state="$3"; mstatus="$4"; msrc="$5"; wsdest="$6"
  shift 6
  printf '===ORPHAN_BEGIN===\t%s\t%s\t%s\t%s\t%s\t%s\n' "$uid" "$name" "$state" "$mstatus" "$msrc" "$wsdest"

  case "$mstatus" in
    nomount)
      echo "verdict=no-workspaces-mount"
      echo "===ORPHAN_END==="
      continue
      ;;
    deleted)
      echo "verdict=mount-deleted-unrecoverable"
      echo "===ORPHAN_END==="
      continue
      ;;
  esac

  # mount alive — inspect git state.
  if [ "$state" = "running" ]; then
    out=$(timeout 10 docker exec "$name" sh -c "
      cd /workspaces/$wsdest 2>/dev/null || { echo 'cd_failed'; exit 0; }
      if [ ! -d .git ]; then echo 'no_git'; exit 0; fi
      printf 'branch=%s\n' \"\$(git symbolic-ref --short HEAD 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo unknown)\"
      printf 'modified=%s\n' \"\$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')\"
      upstream=\$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null)
      if [ -n \"\$upstream\" ]; then
        printf 'upstream=%s\n' \"\$upstream\"
        printf 'unpushed=%s\n' \"\$(git rev-list --count '@{u}..' 2>/dev/null | tr -d ' ')\"
      else
        printf 'upstream=none\n'
        printf 'unpushed=unknown\n'
      fi
      printf 'stashes=%s\n' \"\$(git stash list 2>/dev/null | wc -l | tr -d ' ')\"
    " 2>&1)
    erc=$?
    if [ "$erc" -ne 0 ]; then
      echo "verdict=inspect-failed"
      echo "error=$(echo "$out" | head -1)"
    else
      echo "$out"
    fi
  else
    # stopped / exited — read the host-side bind mount source directly.
    if [ ! -d "$msrc" ]; then
      echo "verdict=mountsrc-missing"
      echo "===ORPHAN_END==="
      continue
    fi
    if [ ! -d "$msrc/.git" ]; then
      echo "no_git"
    else
      cd "$msrc" 2>/dev/null
      printf 'branch=%s\n' "$(git symbolic-ref --short HEAD 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo unknown)"
      printf 'modified=%s\n' "$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
      upstream=$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null)
      if [ -n "$upstream" ]; then
        printf 'upstream=%s\n' "$upstream"
        printf 'unpushed=%s\n' "$(git rev-list --count '@{u}..' 2>/dev/null | tr -d ' ')"
      else
        printf 'upstream=none\n'
        printf 'unpushed=unknown\n'
      fi
      printf 'stashes=%s\n' "$(git stash list 2>/dev/null | wc -l | tr -d ' ')"
    fi
  fi
  echo "===ORPHAN_END==="
done
REMOTE
)

  if (( rc != 0 )); then
    ui_status_fail "audit ssh to $host failed (rc=$rc)"
    ui_info "$out"
    return 1
  fi

  _dvw_render_audit_output "$host" "$out"
}

# Render the structured audit output. Walks ORPHAN_BEGIN/END blocks, parses
# key=value lines, emits a colored summary per orphan with a verdict.
_dvw_render_audit_output() {
  local host="$1" out="$2"
  echo
  local in_block=0
  local -a rm_names=()
  local b_uid b_name b_state b_mstatus b_msrc b_wsdest
  local verdict branch modified unpushed stashes upstream err other_flag
  local line
  while IFS= read -r line; do
    if [[ "$line" == "===ORPHAN_BEGIN==="* ]]; then
      in_block=1
      local _marker
      IFS=$'\t' read -r _marker b_uid b_name b_state b_mstatus b_msrc b_wsdest <<<"$line"
      verdict=""; branch=""; modified=""; unpushed=""; stashes=""; upstream=""; err=""; other_flag=""
      continue
    fi
    if [[ "$line" == "===ORPHAN_END===" ]]; then
      in_block=0
      _dvw_print_one_orphan_audit
      [[ -n "$b_name" ]] && rm_names+=("$b_name")
      continue
    fi
    if (( in_block )); then
      case "$line" in
        verdict=*)  verdict="${line#verdict=}" ;;
        branch=*)   branch="${line#branch=}" ;;
        modified=*) modified="${line#modified=}" ;;
        unpushed=*) unpushed="${line#unpushed=}" ;;
        upstream=*) upstream="${line#upstream=}" ;;
        stashes=*)  stashes="${line#stashes=}" ;;
        error=*)    err="${line#error=}" ;;
        no_git)     other_flag="no_git" ;;
        cd_failed)  other_flag="cd_failed" ;;
      esac
    fi
  done <<<"$out"

  echo
  if (( ${#rm_names[@]} )); then
    ui_info "to remove an orphan after verifying it has no data you need, run its"
    ui_info "container name through docker rm -f (the 'container:' field above):"
    local _n
    for _n in "${rm_names[@]}"; do
      ui_info "  ssh $host 'docker rm -f $_n'"
    done
    ui_info "(dvw does not perform this for you on purpose — destructive ops stay manual)"
  fi
}

# Print one orphan's audit summary using the variables set in the calling
# scope (b_*, verdict, branch, modified, unpushed, stashes, upstream, err).
# Verdict emoji: ✓ clean, ⚠ has-work, ✗ unrecoverable, ? unknown.
_dvw_print_one_orphan_audit() {
  local header="container: $b_name   (uid $b_uid · $b_state · /workspaces/$b_wsdest)"
  printf '  %s%s%s\n' "$(_ansi "$DVW_ACCENT" bold)" "$header" "$(ui_reset)"
  case "$verdict" in
    no-workspaces-mount)
      printf '    %s✓%s no /workspaces mount — nothing to lose\n' "$(_ansi "$DVW_GREEN" bold)" "$(ui_reset)"
      return
      ;;
    mount-deleted-unrecoverable)
      printf '    %s✗%s bind mount source on host is gone (deleted inode) — no recoverable data\n' "$(_ansi "$DVW_RED" bold)" "$(ui_reset)"
      printf '    %ssource was: %s%s\n' "$(_ansi "$DVW_SUBTLE")" "$b_msrc" "$(ui_reset)"
      return
      ;;
    mountsrc-missing)
      printf '    %s✗%s bind mount source path missing on host: %s\n' "$(_ansi "$DVW_RED" bold)" "$(ui_reset)" "$b_msrc"
      return
      ;;
    inspect-failed)
      printf '    %s?%s could not inspect: %s\n' "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)" "${err:-unknown}"
      return
      ;;
  esac

  if [[ "$other_flag" == "no_git" ]]; then
    printf '    %s?%s /workspaces/%s has no .git — no git state to lose; check for unsaved files manually\n' \
      "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)" "$b_wsdest"
    return
  fi
  if [[ "$other_flag" == "cd_failed" ]]; then
    printf '    %s?%s cannot cd into /workspaces/%s inside container\n' \
      "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)" "$b_wsdest"
    return
  fi

  # Numeric fields default to 0 / empty.
  local m="${modified:-0}" u="${unpushed:-0}" s="${stashes:-0}"
  local has_work=0
  [[ "$m" != "0" ]] && has_work=1
  [[ "$u" != "0" && "$u" != "unknown" ]] && has_work=1
  [[ "$s" != "0" ]] && has_work=1

  printf '    branch:      %s\n' "${branch:-?}"
  printf '    modified:    %s file(s)\n' "$m"
  if [[ "$upstream" == "none" ]]; then
    printf '    upstream:    none (cannot tell if commits are pushed)\n'
  else
    printf '    upstream:    %s\n' "${upstream:-?}"
    printf '    unpushed:    %s commit(s)\n' "$u"
  fi
  printf '    stashes:     %s\n' "$s"

  if (( has_work )); then
    printf '    %s⚠%s has uncommitted / unpushed / stashed work — copy out before removing\n' \
      "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)"
  elif [[ "$upstream" == "none" ]]; then
    printf '    %s?%s clean working tree but no upstream — unable to confirm commits are pushed\n' \
      "$(_ansi "$DVW_YELLOW" bold)" "$(ui_reset)"
  else
    printf '    %s✓%s clean — no uncommitted/unpushed/stashed git state detected\n' \
      "$(_ansi "$DVW_GREEN" bold)" "$(ui_reset)"
  fi
}

# `dvw config` — view or persist the per-machine client config (lib/config.sh).
#   dvw config                # show effective values + the file path
#   dvw config set KEY VALUE   # write KEY into the config file
# Runs without the catalog being reachable — it's how you fix a wrong host.
cmd_config() {
  local action="${1:-show}"
  case "$action" in
    show)
      printf 'config file: %s%s\n' "$DVW_CONFIG" \
        "$([[ -r "$DVW_CONFIG" ]] || printf ' (none yet)')"
      printf 'effective values (env > file > default):\n'
      printf '  DVW_CATALOG_HOST  = %s\n' "${DVW_CATALOG_HOST:-vossisrv}"
      printf '  DVW_CATALOG_SOCK  = %s\n' "${DVW_CATALOG_SOCK:-/run/dvw-catalog/catalog.sock}"
      printf '  DVW_PROVIDER      = %s\n' "${DVW_PROVIDER:-vossisrv}"
      printf '  DVW_CATALOG_TOKEN = %s\n' "${DVW_CATALOG_TOKEN:+<set>}"
      ;;
    set)
      shift
      local key="${1:-}" val="${2:-}"
      if [[ -z "$key" || $# -lt 2 ]]; then
        ui_error "usage: dvw config set KEY VALUE"; return 1
      fi
      if [[ " $DVW_CONFIG_KEYS " != *" $key "* ]]; then
        ui_error "unknown config key: $key (known: $DVW_CONFIG_KEYS)"; return 1
      fi
      dvw_config_set "$key" "$val"
      ui_status_ok "set $key in $DVW_CONFIG"
      ;;
    *)
      ui_error "usage: dvw config [show | set KEY VALUE]"; return 1
      ;;
  esac
}

# dvw attach — jump to the tmux window most recently flagged @waiting by
# agent-notify (spec: devMachine 2026-08-09-agent-waiting-phone-notify).
#
# Zero waiting -> report and return 0 — no menu, TUI-only since 2026-08-10.
# One -> connect straight in, window pre-selected. More than one -> a
# picker, newest-first (the service already sorts /v1/containers/waiting
# that way).
cmd_attach() {
  local raw rc=0
  raw=$(_catalog_req GET /v1/containers/waiting 2>/dev/null) || rc=$?
  # _catalog_req distinguishes "transport never reached the service" (rc=2)
  # from "service answered with an HTTP error" (rc=1) — see
  # lib/catalog-http-lib.sh:23-25. Collapsing either into count=0 would tell
  # the user "nothing waiting" when the truth is "couldn't check", the same
  # distinction connect-resolver.sh:72 makes via DVW_PROBE_ERROR. Report and
  # return the matching code in both cases — no menu, TUI-only since
  # 2026-08-10.
  if [[ "$rc" -eq 2 ]]; then
    ui_error "attach: catalog service unreachable — can't check for waiting windows"
    return 2
  elif [[ "$rc" -eq 1 ]]; then
    ui_error "attach: catalog service returned an error checking waiting windows"
    return 1
  fi

  local count
  count=$(jq -r 'length' <<<"${raw:-[]}" 2>/dev/null || echo 0)
  if [[ "$count" -eq 0 ]]; then
    ui_info "nothing waiting — no window is flagged"
    return 0
  fi

  local ws win
  if [[ "$count" -eq 1 ]]; then
    ws=$(jq -r '.[0].workspace_id' <<<"$raw")
    win=$(jq -r '.[0].window_id' <<<"$raw")
  else
    # Rows: "<workspace-id>  <window-name>  <window-id>", newest first (API
    # order preserved by jq). Workspace id first column, window id last, so
    # `awk '{print $1}'`/`'{print $NF}'` can pull each back out of the
    # column-aligned selection regardless of name width.
    local rows sel
    rows=$(jq -r '.[] | "\(.workspace_id)\t\(.window_name)\t\(.window_id)"' <<<"$raw" \
      | column -t -s $'\t')
    # fzf-preferred, numbered-list fallback (no interactive picker is
    # required — dvw doesn't hard-require fzf anywhere else).
    if command -v fzf >/dev/null; then
      sel=$(printf '%s\n' "$rows" | fzf --prompt='attach> ' --height=40% --reverse) || return 1
    else
      # Rows are already column-aligned; print them indexed, read one number.
      local n i=0 line pick
      n=$(wc -l <<<"$rows")
      while IFS= read -r line; do
        i=$((i+1))
        printf '%2d) %s\n' "$i" "$line"
      done <<<"$rows"
      if [[ ! -t 0 && "${DVW_ASSUME_TTY:-}" != "1" ]]; then
        ui_error "attach: multiple windows waiting and no way to pick non-interactively"
        return 1
      fi
      printf 'attach #> ' >&2
      IFS= read -r pick || pick=""
      if [[ ! "$pick" =~ ^[0-9]+$ ]]; then
        ui_error "invalid selection: ${pick:-<empty>}"
        return 1
      fi
      # Base-10, not bash's default (leading-zero digits like "08"/"09" would
      # otherwise be parsed as octal and throw "value too great for base").
      pick=$((10#$pick))
      if (( pick < 1 || pick > n )); then
        ui_error "invalid selection: ${pick:-<empty>}"
        return 1
      fi
      sel=$(sed -n "${pick}p" <<<"$rows")
    fi
    ws=$(awk '{print $1}' <<<"$sel")
    win=$(awk '{print $NF}' <<<"$sel")
  fi

  if [[ -z "$ws" || -z "$win" ]]; then
    ui_error "attach: could not determine a workspace/window to connect to"
    return 1
  fi

  ui_action "attach" "$ws ($win)"
  cmd_connect "$ws" --ssh --window "$win"
}
