#!/bin/bash
# gws-vault-monitor.sh — is the token vault actually reachable from every
# consumer container?
#
# Why this exists. gws-vault unlinks and rebinds its sockets on every start.
# When consumers bind-mounted the socket FILE, a vault restart left them
# pinned to a dead inode -> ECONNREFUSED -> tools/_user_registry.py swallowed
# the error, identity_resolver logged "not found in registry", and EVERY
# session on jobs.ahfl.in, chat.ahfl.in and Telegram silently ran anonymous,
# so no Drive/Sheets/Gmail call could resolve a token. It happened twice:
# 2026-11-26 (06:54-09:46 UTC) and 2026-12-02 (06:35-08:15 UTC, triggered by
# unattended-upgrades bouncing the vault). Both times the only signal was a
# user saying "it says my identity is not available".
#
# The sockets now live one-per-directory and consumers mount the DIRECTORY, so
# that failure mode is designed out. This monitor is the proof, not the patch:
# it CONNECTS from inside each container. It deliberately does not compare
# inodes -- the retired gws-vault-remount.sh did exactly that and reported a
# dead socket as "current" because it raced the vault rebinding.
#
# Reuses the alerting path cert-renew.sh and dra-content-monitor.sh use, so
# this host keeps ONE notification channel.
#
# Install:
#   /opt/hermes/bin/gws-vault-monitor.sh
#   cron: */15 * * * * /opt/hermes/bin/gws-vault-monitor.sh >> /var/log/gws-vault-monitor.log 2>&1
set -uo pipefail

LOG=/var/log/gws-vault-monitor.log
STATE=/opt/hermes/hermes-data/gws-vault-monitor.state
CONF=/etc/cert-expiry-alert.env
ENV_FILE=/opt/hermes/.env

# Host-side REAL socket paths (one per directory).
HOST_TOKEN_SOCK=/run/gws-vault/token/vault.sock
HOST_PW_SOCK=/run/gws-vault/pw/passwords.sock
# Legacy compat symlinks the vault unit recreates on every start.
HOST_TOKEN_LINK=/run/gws-vault/vault.sock
HOST_PW_LINK=/run/gws-vault/passwords.sock
# Container-side paths. These are deliberately the LEGACY names: consumers
# mount the host token/ or pw/ directory onto /run/gws-vault, so every skill
# doc and script that hardcodes /run/gws-vault/vault.sock keeps working.
CONT_TOKEN_SOCK=/run/gws-vault/vault.sock
CONT_PW_SOCK=/run/gws-vault/passwords.sock

# container:socket:exec-user
TARGETS="hermes-hermes-1:$CONT_TOKEN_SOCK:hermes
hermes-jobs-board-1:$CONT_TOKEN_SOCK:root
hermes-apps-1:$CONT_TOKEN_SOCK:root
browser-egress-1:$CONT_PW_SOCK:root"

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }

[ -f "$CONF" ] && . "$CONF"
if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] && [ -f "$ENV_FILE" ]; then
  TELEGRAM_BOT_TOKEN="$(grep -m1 "^TELEGRAM_BOT_TOKEN=" "$ENV_FILE" | cut -d= -f2-)"
fi

notify() {
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_ALERT_CHAT_ID:-}" ]; then
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      --data-urlencode "chat_id=${TELEGRAM_ALERT_CHAT_ID}" \
      --data-urlencode "text=$1" >/dev/null && log "telegram sent" || log "telegram FAILED"
  else
    log "telegram not configured; skipping notify"
  fi
}

problems=()

# --- the daemon itself ------------------------------------------------------
systemctl is-active --quiet gws-vault || problems+=("gws-vault.service is $(systemctl is-active gws-vault)")
for s in "$HOST_TOKEN_SOCK" "$HOST_PW_SOCK"; do
  [ -S "$s" ] || problems+=("host socket $s is missing")
done
# The compat symlinks are what hermes-apps and host-side callers resolve
# through; a missing one is an outage for them even though the real socket is up.
for l in "$HOST_TOKEN_LINK" "$HOST_PW_LINK"; do
  [ -S "$l" ] || problems+=("compat symlink $l does not resolve to a live socket")
done

# --- a real connect from inside each consumer -------------------------------
probe() {  # $1=container $2=socket $3=user
  docker exec -u "$3" "$1" python3 -c "
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(5)
try:
    s.connect(\"$2\")
except Exception as exc:
    sys.exit(\"%s: %s\" % (type(exc).__name__, exc))
finally:
    s.close()
" 2>&1
}

for t in $TARGETS; do
  c="${t%%:*}"; rest="${t#*:}"; sock="${rest%%:*}"; u="${rest##*:}"
  docker inspect "$c" >/dev/null 2>&1 || { problems+=("container $c is missing"); continue; }
  [ "$(docker inspect -f "{{.State.Running}}" "$c")" = "true" ] || { problems+=("container $c is not running"); continue; }
  err="$(probe "$c" "$sock" "$u")"
  if [ -n "$err" ]; then
    if echo "$err" | grep -q "OCI runtime exec failed"; then
      # docker exec itself failed -> NOT a vault problem. Usual cause: the
      # container hit pids_limit (leaked/zombie processes). Report that.
      pc="$(docker stats --no-stream --format "{{.PIDs}}" "$c" 2>/dev/null)"
      pl="$(docker inspect -f "{{.HostConfig.PidsLimit}}" "$c" 2>/dev/null)"
      problems+=("$c: docker exec failing (pids ${pc:-?}/${pl:-?}; likely PID limit exhausted by zombies, NOT a vault fault): ${err%%;*}")
    else
      problems+=("$c cannot connect to $sock: $err")
    fi
  fi
done

# --- PID headroom: early warning before docker exec / Chromium starts failing
# browser-egress-1 hit its pids_limit on 2026-12-19 (zombie Chromium children
# of a python PID 1). docker exec then fails, and Chromium cannot spawn helpers.
PID_WARN_PCT=70
for c in browser-egress-1; do
  [ "$(docker inspect -f "{{.State.Running}}" "$c" 2>/dev/null)" = "true" ] || continue
  pc="$(docker stats --no-stream --format "{{.PIDs}}" "$c" 2>/dev/null)"
  pl="$(docker inspect -f "{{.HostConfig.PidsLimit}}" "$c" 2>/dev/null)"
  if [ -n "$pc" ] && [ "${pl:-0}" -gt 0 ] 2>/dev/null && [ $(( pc * 100 / pl )) -ge "$PID_WARN_PCT" ]; then
    problems+=("$c PIDs $pc/$pl (>=${PID_WARN_PCT}%) -- check for zombie/leaked processes: docker top $c")
  fi
done

# --- end-to-end: the agent can still resolve a real identity ----------------
# A reachable socket that answers nonsense is still an outage.
if docker inspect hermes-hermes-1 >/dev/null 2>&1; then
  uid="$(docker exec -u hermes -e PYTHONPATH=/opt/hermes hermes-hermes-1 python3 -c \
    "from tools import gws_vault_client as v; print((v.resolve(\"telegram\",\"7449813913\") or \"\").strip())" 2>/dev/null | tail -1)"
  [ -n "$uid" ] || problems+=("hermes-hermes-1 reached the vault but could not resolve a known identity -- sessions will run anonymous")
fi

# --- report -----------------------------------------------------------------
mkdir -p "$(dirname "$STATE")"
previous="$(cat "$STATE" 2>/dev/null || echo ok)"

if [ "${#problems[@]}" -gt 0 ]; then
  msg="gws-vault: $(printf "%s; " "${problems[@]}")"
  log "PROBLEM $msg"
  count="$(echo "$previous" | grep -oE "^bad:[0-9]+" | cut -d: -f2 || echo 0)"
  count=$(( ${count:-0} + 1 ))
  if [ "$count" -eq 1 ] || [ $(( count % 8 )) -eq 0 ]; then
    notify "$msg"
  fi
  echo "bad:$count" > "$STATE"
else
  log "ok  vault reachable from all consumers; agent resolved identity=${uid:-?}"
  if [ "${previous#bad}" != "$previous" ]; then
    notify "gws-vault: recovered. Socket reachable from all consumer containers."
  fi
  echo ok > "$STATE"
fi
