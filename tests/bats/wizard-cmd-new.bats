#!/usr/bin/env bats
#
# cmd_new flag-driven flow (gum wizard removed 2026-08-11). Local bare
# repos stand in for remotes; devpod + catalog are stubbed.

bats_require_minimum_version 1.5.0

setup() {
  export HOME="$BATS_TEST_TMPDIR/home"
  mkdir -p "$HOME"
  source "$DVW_ROOT/dvw"
  export DVW_BLUEPRINT_DEVCONTAINER_URL="file://$BATS_TEST_TMPDIR/absent.json"
  # A "remote" with one commit on main.
  REMOTE="$BATS_TEST_TMPDIR/remote.git"
  git init -q --bare "$REMOTE"
  (
    tmp=$(mktemp -d) && cd "$tmp" && git init -q -b main \
      && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init \
      && git remote add origin "$REMOTE" && git push -q origin main
  )
  EMPTY_REMOTE="$BATS_TEST_TMPDIR/empty.git"
  git init -q --bare "$EMPTY_REMOTE"
  # A "remote" with one commit on main that already carries a devcontainer.
  DEVC_REMOTE="$BATS_TEST_TMPDIR/devc.git"
  git init -q --bare "$DEVC_REMOTE"
  (
    tmp=$(mktemp -d) && cd "$tmp" && git init -q -b main \
      && mkdir -p .devcontainer && printf '{"stub": true}\n' > .devcontainer/devcontainer.json \
      && git add -A \
      && git -c user.name=t -c user.email=t@t commit -q -m init \
      && git remote add origin "$DEVC_REMOTE" && git push -q origin main
  )
  # Stubs: catalog knows nothing, devpod succeeds and records.
  catalog_workspace_get() { return 1; }
  catalog_default() { :; }
  catalog_workspace_add() { echo "cat-add:$1" >> "$BATS_TEST_TMPDIR/calls"; }
  catalog_repo_upsert() { :; }
  catalog_workspace_set_devpod_state() { :; }
  devpod() {
    case "$1" in
      list) printf '[]' ;;
      up) echo "up:$2" >> "$BATS_TEST_TMPDIR/calls" ;;
    esac
  }
}

@test "cmd_new: missing --repo errors with usage" {
  run cmd_new --name x --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q -- "--repo"
  echo "$output" | grep -q "usage: dvw new"
}

@test "cmd_new: always creates with devpod --ide none and stores no ide" {
  devpod() {
    case "$1" in
      list) printf '[]' ;;
      up) echo "up:$*" >> "$BATS_TEST_TMPDIR/calls" ;;
    esac
  }
  catalog_workspace_add() { echo "cat-add:$*" >> "$BATS_TEST_TMPDIR/calls"; }
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  grep -q -- "--ide none" "$BATS_TEST_TMPDIR/calls"
  grep -q "cat-add:wsx $REMOTE main" "$BATS_TEST_TMPDIR/calls"
  ! grep -qE "cat-add:.*(ssh|cursor)" "$BATS_TEST_TMPDIR/calls" || false
}

@test "cmd_new: --ide is no longer accepted" {
  run cmd_new --repo "$REMOTE" --branch main --name x --ide cursor --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q "unknown argument: --ide"
}

@test "cmd_new: --repo followed by a flag-shaped value errors with usage" {
  run cmd_new --repo --name x --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q "usage: dvw new"
}

@test "cmd_new: seeding fails before remote mutation when CI selector is unavailable" {
  local surrounding_home="$BATS_TEST_TMPDIR/enrolled-home"
  mkdir -p "$surrounding_home/.local/bin"
  cat > "$surrounding_home/.local/bin/aicoding-select" <<'EOF'
#!/bin/sh
touch "$INHERITED_SELECTOR_CALLED"
printf '%040d\n' 1
EOF
  chmod +x "$surrounding_home/.local/bin/aicoding-select"
  export HOME="$surrounding_home"
  export INHERITED_SELECTOR_CALLED="$BATS_TEST_TMPDIR/inherited-selector-called"

  unset DVW_BLUEPRINT_DEVCONTAINER_URL
  command() {
    [[ "$1" == -v && "$2" == aicoding-select ]] && return 1
    builtin command "$@"
  }
  [ "$(_dvw_blueprint_selector_path)" = "$surrounding_home/.local/bin/aicoding-select" ]
  export HOME="$BATS_TEST_TMPDIR/test-home"
  mkdir -p "$HOME"
  _new_resolve_branches() { echo "REMOTE SHOULD NOT BE READ" >&2; return 2; }

  run cmd_new --repo "$REMOTE" --branch main --name wsx --seed-devcontainer --yes

  [ "$status" -eq 1 ]
  [[ "$output" == *"aicoding-select is unavailable"* ]]
  [[ "$output" == *"minimal common updater"* ]]
  [[ "$output" != *"REMOTE SHOULD NOT BE READ"* ]]
  [ ! -e "$BATS_TEST_TMPDIR/calls" ]
  [ ! -e "$INHERITED_SELECTOR_CALLED" ]
}

# The workspace URL stays canonical HTTPS even when this host can only probe
# github over SSH. Stub _fetch_remote_branches to fail for the HTTPS URL and
# answer for its SSH equivalent (exactly what _github_https_to_ssh produces):
# devpod/catalog must get the HTTPS form, host-side probes the SSH form, and
# the user gets a warning that the clone itself may fail without HTTPS auth.
@test "cmd_new: keeps HTTPS for the workspace when only the SSH probe answers" {
  _fetch_remote_branches() {
    case "$1" in
      https://github.com/foo/bar.git) return 1 ;;
      git@github.com:foo/bar.git) printf 'main\n'; return 0 ;;
      *) return 1 ;;
    esac
  }
  _branch_has_devcontainer() { echo "devc-probe:$1" >> "$BATS_TEST_TMPDIR/calls"; return 0; }
  run cmd_new --repo https://github.com/foo/bar.git --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  echo "$output" | grep -q "answered github only over SSH"
  grep -q "up:https://github.com/foo/bar.git@main" "$BATS_TEST_TMPDIR/calls"
  grep -q "devc-probe:git@github.com:foo/bar.git" "$BATS_TEST_TMPDIR/calls"
}

# Pasting the SSH form is fine: it converts to HTTPS up front and everything
# downstream (probe, devpod, catalog) sees the canonical URL.
@test "cmd_new: converts a pasted SSH URL to HTTPS" {
  _fetch_remote_branches() {
    case "$1" in
      https://github.com/foo/bar.git) printf 'main\n'; return 0 ;;
      *) return 1 ;;
    esac
  }
  _branch_has_devcontainer() { return 0; }
  run cmd_new --repo git@github.com:foo/bar.git --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  echo "$output" | grep -q "using HTTPS form for github"
  grep -q "up:https://github.com/foo/bar.git@main" "$BATS_TEST_TMPDIR/calls"
}

@test "cmd_new: happy path creates workspace non-interactively" {
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  grep -q "up:${REMOTE}@main" "$BATS_TEST_TMPDIR/calls"
  grep -q "cat-add:wsx" "$BATS_TEST_TMPDIR/calls"
}

# WIRING: `devpod up` writes its own SSH stanza with `ForwardAgent yes`
# (--configure-ssh defaults true). cmd_new calls devpod directly rather than
# through _dvw_safe_devpod_up, so it needs its own reconcile call — without it
# every freshly created workspace starts life forwarding the whole keyring.
@test "cmd_new: reconciles the ssh alias after a successful devpod up" {
  _dvw_ensure_ssh_alias() { echo "reconciled:$1" >> "$BATS_TEST_TMPDIR/calls"; return 0; }
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  grep -qx "reconciled:wsx" "$BATS_TEST_TMPDIR/calls"
}

@test "cmd_new: does NOT reconcile when devpod up failed" {
  devpod() {
    case "$1" in
      list) printf '[]' ;;
      up) echo "up:$2" >> "$BATS_TEST_TMPDIR/calls"; return 1 ;;
      delete) : ;;
    esac
  }
  _dvw_ensure_ssh_alias() { echo "reconciled:$1" >> "$BATS_TEST_TMPDIR/calls"; return 0; }
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -ne 0 ]
  ! grep -q "reconciled:wsx" "$BATS_TEST_TMPDIR/calls" || false
}

@test "cmd_new: nonexistent branch errors naming available branches" {
  run cmd_new --repo "$REMOTE" --branch nope --name wsx --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q "main"
}

@test "cmd_new: empty repo without --init-empty errors naming the flag" {
  run cmd_new --repo "$EMPTY_REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q -- "--init-empty"
}

@test "cmd_new: empty repo with --init-empty seeds and proceeds" {
  run cmd_new --repo "$EMPTY_REMOTE" --name wsx --init-empty --yes
  [ "$status" -eq 0 ]
  git --git-dir "$EMPTY_REMOTE" rev-parse refs/heads/main   # branch now exists
  grep -q "up:" "$BATS_TEST_TMPDIR/calls"
}

@test "cmd_new: missing devcontainer without --seed-devcontainer warns but proceeds" {
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 0 ]
  echo "$output" | grep -qi "no devcontainer"
  echo "$output" | grep -q -- "--seed-devcontainer"
}

@test "cmd_new: without --yes, non-TTY fails closed before devpod up" {
  run cmd_new --repo "$REMOTE" --branch main --name wsx < /dev/null
  [ "$status" -eq 1 ]
  ! grep -q "up:" "$BATS_TEST_TMPDIR/calls" 2>/dev/null || false
}

@test "cmd_new: name colliding with catalog errors" {
  catalog_workspace_get() { [[ "$1" == "wsx" ]]; }
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q "already exists in catalog"
}

@test "cmd_new: name colliding with devpod store errors" {
  devpod() { case "$1" in list) printf '[{"id":"wsx"}]' ;; esac; }
  run cmd_new --repo "$REMOTE" --branch main --name wsx --yes
  [ "$status" -eq 1 ]
  echo "$output" | grep -q "already exists in DevPod"
}

@test "new --list-branches: prints resolved url then branches, rc 0" {
  run cmd_new --list-branches "$REMOTE"
  [ "$status" -eq 0 ]
  [ "$(echo "$output" | sed -n 1p)" = "$REMOTE" ]
  echo "$output" | sed -n 2p | grep -qx "main"
}

@test "new --list-branches: empty repo rc 3, url still printed" {
  run cmd_new --list-branches "$EMPTY_REMOTE"
  [ "$status" -eq 3 ]
  [ "$(echo "$output" | sed -n 1p)" = "$EMPTY_REMOTE" ]
}

@test "new --list-branches: unreachable repo rc 2" {
  run cmd_new --list-branches "$BATS_TEST_TMPDIR/does-not-exist.git"
  [ "$status" -eq 2 ]
}

# TUI contract: line 1 is what the wizard adopts as the workspace repo, so it
# must be the canonical HTTPS URL even when only the SSH probe answered.
@test "new --list-branches: prints canonical HTTPS url when input was SSH and only SSH answers" {
  _fetch_remote_branches() {
    case "$1" in
      git@github.com:foo/bar.git) printf 'dev\nmain\n'; return 0 ;;
      *) return 1 ;;
    esac
  }
  run cmd_new --list-branches git@github.com:foo/bar.git
  [ "$status" -eq 0 ]
  [ "$(echo "$output" | sed -n 1p)" = "https://github.com/foo/bar.git" ]
  echo "$output" | sed -n 2p | grep -qx "dev"
  echo "$output" | sed -n 3p | grep -qx "main"
}

@test "new --list-branches: expands owner/name shorthand to HTTPS" {
  _fetch_remote_branches() {
    case "$1" in
      https://github.com/foo/bar.git) printf 'main\n'; return 0 ;;
      *) return 1 ;;
    esac
  }
  run cmd_new --list-branches foo/bar
  [ "$status" -eq 0 ]
  [ "$(echo "$output" | sed -n 1p)" = "https://github.com/foo/bar.git" ]
}

@test "new --check-devcontainer: missing devcontainer rc 1" {
  run cmd_new --check-devcontainer "$REMOTE" main
  [ "$status" -eq 1 ]
}

@test "new --check-devcontainer: present devcontainer rc 0" {
  run cmd_new --check-devcontainer "$DEVC_REMOTE" main
  [ "$status" -eq 0 ]
}

@test "new --check-devcontainer: unreachable repo rc 2" {
  run cmd_new --check-devcontainer "$BATS_TEST_TMPDIR/does-not-exist.git" main
  [ "$status" -eq 2 ]
}

# Regression for a bug where ui_progress's backgrounded marker subshell
# inherited the caller's stdout: when _fetch_remote_branches runs inside a
# `$(...)` command substitution, that fd IS the substitution's pipe, and the
# marker's `sleep 0.8` grandchild held the pipe's write end open until the
# sleep expired — so a fast, local ls-remote still took ~0.8s (paid twice
# when the HTTPS->SSH retry fires) instead of returning immediately.
#
# FIFOs order the steps, so the result does not depend on elapsed time. The
# `read -t` limits only stop a hang when the marker is broken.
@test "_fetch_remote_branches: does not wait on the progress marker" {
  local started="$BATS_TEST_TMPDIR/started" release="$BATS_TEST_TMPDIR/release"
  mkfifo "$started" "$release"
  exec 7<>"$started" 8<>"$release"

  # In the marker: write to the inherited stdout and stderr, then block.
  sleep() {
    printf 'sha\trefs/heads/LEAKED\n'
    printf 'sha\trefs/heads/LEAKED\n' >&2
    printf 'started\n' >&7
    read -r -t 60 -u 8 || true
    touch "$BATS_TEST_TMPDIR/marker-outlived-command"
    return 1
  }
  # A marker that was killed first dies on the pending TERM, not on this.
  wait() { printf 'go\n' >&8; builtin wait "$@"; }
  _new_git_ls_remote_heads() {
    read -r -t 60 -u 7 || return 99
    git ls-remote --heads "$1" 2>/dev/null
  }

  run --separate-stderr _fetch_remote_branches "$REMOTE"
  exec 7>&- 8>&-
  [ "$status" -eq 0 ]
  [ "$output" = "main" ]
  [ ! -e "$BATS_TEST_TMPDIR/marker-outlived-command" ]
}

# Companion regression: confirm the fix didn't neuter the marker itself —
# it must still reach stderr on a slow command.
@test "ui_progress: marker hint reaches stderr for a slow command" {
  local hint=""
  mkfifo "$BATS_TEST_TMPDIR/stderr"
  exec 7<>"$BATS_TEST_TMPDIR/stderr"

  # The delay passes at once; the command runs until the hint has arrived.
  sleep() { :; }
  until_hint() { read -r -t 60 -u 7 hint; }

  ui_progress "marker-test" until_hint >/dev/null 2>&7
  exec 7>&-
  [[ "$hint" == *marker-test* ]]
}
