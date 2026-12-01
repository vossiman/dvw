#!/usr/bin/env bats
#
# dvw always-on, and what happens to the flag on recreate and rm (DVW-36).
# The catalog is a one-workspace fake behind the stubbed HTTP transport; it
# logs every request, and PATCH only touches the fields it is sent.

setup() {
  TMPDIR=$(mktemp -d)
  export HOME="$TMPDIR"
  export STUB_BIN="$TMPDIR/stubbin"
  mkdir -p "$STUB_BIN"
  export PATH="$STUB_BIN:/usr/bin:/bin"
  export DVW_CATALOG_HOST=stub
  export DVW_CATALOG_SOCK="$TMPDIR/not-a-socket.sock"
  export STATE="$TMPDIR/state.json" REQUESTS="$TMPDIR/requests"
  : > "$REQUESTS"
  echo '{"id":"w1","repo":"r","branch":"main","always_on":false}' > "$STATE"
  load "lib/catalog-stub.bash"
  catalog_route() {
    printf '%s %s %s\n' "$1" "$2" "$3" >> "$REQUESTS"
    case "$1 $2" in
      "GET /v1/workspaces/w1"|"POST /v1/workspaces/w1/touch")
        if [[ -s "$STATE" ]]; then _stub_emit "$(cat "$STATE")" 200
        else _stub_emit '{}' 404; fi ;;
      "PATCH /v1/workspaces/w1")
        jq -c --argjson p "$3" '. + $p' "$STATE" > "$STATE.new" && mv "$STATE.new" "$STATE"
        _stub_emit "$(cat "$STATE")" 200 ;;
      "DELETE /v1/workspaces/w1") : > "$STATE"; _stub_emit '' 204 ;;
      "GET /v1/workspaces/w1/container")
        _stub_emit '{"workspace_id":"w1","container_id":null}' 200 ;;
      "GET /v1/workspaces/w1/inspect") _stub_emit '{"image_current":true}' 200 ;;
      *) _stub_emit '{"error":"no route"}' 404 ;;
    esac
  }
  catalog_stub_install
  cat > "$STUB_BIN/devpod" <<'SH'
#!/usr/bin/env bash
case "$1 $2" in
  "context list") echo '[{"name":"default","default":true}]' ;;
  "list --output") echo '[{"id":"w1"}]' ;;
esac
SH
  chmod +x "$STUB_BIN/devpod"
  source "$DVW_ROOT/dvw"
  ui_progress() { shift; "$@"; }
  dvw_update_refresh_if_stale() { :; }
  dvw_update_maybe_nudge() { :; }
  catalog_init_if_missing() { :; }
  ssh_sync_refresh() { :; }
  wsl_bridge_refresh() { :; }
}

teardown() {
  rm -rf "$TMPDIR"
}

flag() { jq -r .always_on "$STATE"; }

@test "always-on without a value prints only the stored value" {
  run main always-on w1
  [ "$status" -eq 0 ]
  [ "$output" = "off" ]
  ! grep -q '^PATCH' "$REQUESTS" || false
}

@test "always-on on, then off, sends only that field and is read back" {
  run main always-on w1 on
  [ "$status" -eq 0 ]
  grep -qx 'PATCH /v1/workspaces/w1 {"always_on":true}' "$REQUESTS"
  run main always-on w1
  [ "$output" = "on" ]
  run main always-on w1 off
  [ "$status" -eq 0 ]
  grep -qx 'PATCH /v1/workspaces/w1 {"always_on":false}' "$REQUESTS"
  run main always-on w1
  [ "$output" = "off" ]
}

@test "always-on rejects a missing id, another value and extra arguments" {
  for args in "" "w1 yes" "w1 on off" "--help"; do
    run main always-on $args
    [ "$status" -eq 1 ]
    [[ "$output" == *"usage: dvw always-on <workspace-id> [on|off]"* ]]
  done
  ! grep -q '^PATCH' "$REQUESTS" || false
}

@test "always-on on an unknown workspace fails" {
  run main always-on nope on
  [ "$status" -eq 1 ]
  [[ "$output" == *"not in catalog: nope"* ]]
  ! grep -q '^PATCH' "$REQUESTS" || false
}

@test "always-on refuses an id that is not one workspace before any request" {
  for id in '{w1,w2}' '[v-w]1' . .. 'w1/../w2' 'w1?x=1'; do
    run main always-on "$id" on
    [ "$status" -eq 1 ]
    [[ "$output" == *"not a workspace id"* ]]
  done
  [ ! -s "$REQUESTS" ]
}

@test "the update nudge goes to stderr, so the value stands alone" {
  dvw_update_maybe_nudge() { echo "nudge for $1"; }
  [ "$(main always-on w1 2>/dev/null)" = "off" ]
  [[ "$(main always-on w1 2>&1)" == *"nudge for always-on"* ]]
}

@test "other commands keep the nudge on stdout" {
  dvw_update_maybe_nudge() { echo "nudge for $1"; }
  cmd_status() { :; }
  [[ "$(main status 2>/dev/null)" == *"nudge for status"* ]]
}

@test "always-on --dry-run changes nothing" {
  run main always-on w1 on --dry-run
  [ "$status" -eq 0 ]
  [[ "$output" == *"would set always-on on for w1"* ]]
  [ "$(flag)" = "false" ]
}

@test "always-on fails when the service rejects the change" {
  catalog_route() {
    case "$1" in
      GET) _stub_emit '{"id":"w1","always_on":false}' 200 ;;
      *)   _stub_emit '{"error":"extra fields"}' 422 ;;
    esac
  }
  catalog_stub_install
  run main always-on w1 on
  [ "$status" -eq 1 ]
  [[ "$output" == *"failed to set always_on"* ]]
}

@test "always-on fails when the service accepts but does not confirm the value" {
  catalog_route() { _stub_emit '{"id":"w1","always_on":false}' 200; }
  catalog_stub_install
  run main always-on w1 on
  [ "$status" -eq 1 ]
}

@test "always-on names a service that does not report the flag" {
  echo '{"id":"w1"}' > "$STATE"
  run main always-on w1
  [ "$status" -eq 1 ]
  [[ "$output" == *"too old"* ]]
}

# Everything below cmd_recreate that talks to the catalog stays real.
prepare_recreate() {
  mkdir -p "$HOME/.devpod/contexts/default/workspaces/w1"
  echo '{"id":"w1","uid":"u2"}' > "$HOME/.devpod/contexts/default/workspaces/w1/workspace.json"
  _dvw_pull_latest() { :; }
  _dvw_reap_stale_masters() { :; }
  _dvw_ensure_ssh_alias() { :; }
  echo '{"id":"w1","repo":"r","branch":"main","always_on":true}' > "$STATE"
}

assert_flag_survived() {
  [ "$(flag)" = "true" ]
  grep -q '^PATCH .*"uid": *"u2"' "$REQUESTS" || grep -q '"uid":"u2"' "$STATE"
  ! grep -q '^DELETE' "$REQUESTS" || false
  ! grep -q '^POST /v1/workspaces ' "$REQUESTS" || false
  ! grep -q 'always_on' "$REQUESTS" || false
  run main always-on w1
  [ "$output" = "on" ]
}

@test "recreate keeps always-on" {
  prepare_recreate
  run main recreate w1
  [ "$status" -eq 0 ]
  assert_flag_survived
}

@test "rebuild keeps always-on" {
  prepare_recreate
  run main rebuild w1
  [ "$status" -eq 0 ]
  assert_flag_survived
}

@test "pin-rebuild keeps always-on" {
  prepare_recreate
  run main pin-rebuild w1
  [ "$status" -eq 0 ]
  assert_flag_survived
}

@test "rm announces that a set always-on is dropped, before and after" {
  _dvw_load_running_ids() { DVW_RUNNING_IDS=""; }
  _dvw_remove_ssh_alias() { echo "-- removed --"; }
  main always-on w1 on
  run main rm w1 --yes
  [ "$status" -eq 0 ]
  grep -q '^DELETE /v1/workspaces/w1' "$REQUESTS"
  [[ "$output" == *"w1 has always-on set"*"-- removed --"*"dvw always-on w1 on"* ]]
}

@test "rm does not claim the loss when the DELETE fails" {
  eval "$(declare -f catalog_route | sed 's/^catalog_route/inner_route/')"
  catalog_route() {
    if [[ "$1" == DELETE ]]; then _stub_emit '{"error":{}}' 500; return; fi
    inner_route "$@"
  }
  catalog_stub_install
  declare -f inner_route >> "$STUB_BIN/.catalog-dispatch.bash"
  _dvw_load_running_ids() { DVW_RUNNING_IDS=""; }
  _dvw_remove_ssh_alias() { echo "-- removed --"; }
  main always-on w1 on
  run main rm w1 --yes
  [ "$status" -eq 1 ]
  [[ "$output" == *"catalog write failed"* ]]
  [[ "$output" != *"was dropped"* && "$output" != *"-- removed --"* ]]
  [ "$(flag)" = "true" ]
}

@test "rm says so before asking, and an aborted rm does not claim the loss" {
  export DVW_ASSUME_TTY=1
  _dvw_load_running_ids() { DVW_RUNNING_IDS="w1"; }
  main always-on w1 on
  run main rm w1 <<< "n"
  [ "$status" -eq 1 ]
  [[ "$output" == *"w1 has always-on set"* ]]
  [[ "$output" != *"was dropped"* ]]
  [ "$(flag)" = "true" ]
}

@test "rm stays quiet when always-on is off" {
  _dvw_load_running_ids() { DVW_RUNNING_IDS=""; }
  run main rm w1 --yes
  [ "$status" -eq 0 ]
  [[ "$output" != *"always-on"* ]]
}

@test "the subcommand list names always-on" {
  export DVW_NO_TUI=1
  run main
  [[ "$output" == *"always-on"* ]]
}
