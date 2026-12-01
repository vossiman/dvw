#!/usr/bin/env bats
# dvw-catalog must come back UP when docker.service is restarted.
#
# The unit declares Requires=docker.service, which propagates STOP but not
# START: `systemctl stop docker.service` takes dvw-catalog down with it, and
# starting docker again leaves it dead. Observed 2026-08-20 on vossisrv during
# the Docker data-root migration — the service sat inactive for 20 minutes
# after docker came back, with no error anywhere to hint at it.
#
# The fix is the reverse dependency: WantedBy=docker.service in [Install], so
# `systemctl enable` drops a symlink into docker.service.wants/ and starting
# docker pulls dvw-catalog up with it.

setup() {
  DVW_ROOT="${BATS_TEST_DIRNAME}/../.."
  UNIT="$DVW_ROOT/catalog-service/deploy/dvw-catalog.service"
}

@test "unit is WantedBy docker.service so it restarts with docker" {
  run grep -E '^WantedBy=.*\bdocker\.service\b' "$UNIT"
  [ "$status" -eq 0 ]
}

@test "unit keeps WantedBy=multi-user.target for normal boot" {
  run grep -E '^WantedBy=.*\bmulti-user\.target\b' "$UNIT"
  [ "$status" -eq 0 ]
}

@test "unit still orders itself After=docker.service" {
  run grep -E '^After=.*\bdocker\.service\b' "$UNIT"
  [ "$status" -eq 0 ]
}

# --- enablement symlinks must actually be rewritten on existing hosts ---------
#
# daemon-reload does NOT touch [Install] symlinks and `enable` only adds missing
# ones, so a changed WantedBy= silently fails to land on hosts installed before
# the change. `reenable` rewrites them.

@test "host-install.sh reenables (not just enables) the service" {
  INSTALL="$DVW_ROOT/catalog-service/deploy/host-install.sh"
  grep -qE '^\s*sudo systemctl reenable dvw-catalog\.service' "$INSTALL"
  ! grep -qE '^\s*sudo systemctl enable dvw-catalog\.service' "$INSTALL" || false
}

@test "host-update.sh reenables when the unit files changed" {
  grep -qE 'systemctl reenable dvw-catalog\.service' \
    "$DVW_ROOT/catalog-service/deploy/host-update.sh"
}

@test "sudoers drop-in permits the reenable used by host-update.sh" {
  grep -qE 'NOPASSWD:.*systemctl reenable dvw-catalog\.service' \
    "$DVW_ROOT/catalog-service/deploy/host-install.sh"
}

@test "catalog unit keeps AF_INET/AF_INET6 for the registry lookup; only the proxy unit is AF_UNIX-only" {
  grep -qx 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6' "$DVW_ROOT/catalog-service/deploy/dvw-catalog.service"
  grep -q 'latest_image.py' "$DVW_ROOT/catalog-service/deploy/dvw-catalog.service"
  grep -qx 'RestrictAddressFamilies=AF_UNIX' "$DVW_ROOT/catalog-service/deploy/dvw-docker-proxy.service"
}

@test "proxy socket unit is 0600 for the rendered user and the service runs as dvw-proxy in docker group" {
  grep -qx 'SocketMode=0600' "$DVW_ROOT/catalog-service/deploy/dvw-docker-proxy.socket"
  grep -qx 'SocketUser=vossi' "$DVW_ROOT/catalog-service/deploy/dvw-docker-proxy.socket"
  grep -qx 'User=dvw-proxy' "$DVW_ROOT/catalog-service/deploy/dvw-docker-proxy.service"
  grep -qx 'SupplementaryGroups=docker' "$DVW_ROOT/catalog-service/deploy/dvw-docker-proxy.service"
  # -x, not a plain substring match: the catalog unit's comment block
  # deliberately says "NO SupplementaryGroups=docker" to explain why.
  ! grep -qx 'SupplementaryGroups=docker' "$DVW_ROOT/catalog-service/deploy/dvw-catalog.service" || false
}

@test "host-install renders SocketUser and installs both proxy units; compose proxy is gone" {
  grep -q 'SocketUser=vossi\$/SocketUser=\$USER' "$DVW_ROOT/catalog-service/deploy/host-install.sh"
  grep -q 'dvw-docker-proxy.socket dvw-docker-proxy.service' "$DVW_ROOT/catalog-service/deploy/host-install.sh"
  grep -q 'useradd --system' "$DVW_ROOT/catalog-service/deploy/host-install.sh"
  [ ! -e "$DVW_ROOT/catalog-service/deploy/docker-proxy.compose.yml" ]
  # host-install.sh may mention the port only to warn about a leftover proxy.
  ! grep -vE "^[[:space:]]*(#|echo .*>&2$|if ss -ltn 2>/dev/null [|] grep -q '127.0.0.1:2375'; then$)" \
      "$DVW_ROOT/catalog-service/deploy/host-install.sh" | grep -q '2375' || false
  ! grep -q '2375' "$DVW_ROOT/catalog-service/deploy/host-update.sh" || false
}
