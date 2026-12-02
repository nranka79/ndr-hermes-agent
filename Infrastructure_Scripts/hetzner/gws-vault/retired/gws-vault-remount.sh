#!/bin/sh
# Re-attach containers that bind-mount a SINGLE gws-vault socket file.
#
# Why: gws-vault unlinks and recreates /run/gws-vault/{vault,passwords}.sock
# on every start. A container that bind-mounts the socket FILE (not the dir)
# keeps the old, dead inode -> "Connection refused" -> Hermes runs every
# session anonymous ("no user identity"). Outage 2026-11-26 06:54-09:46 UTC.
#
# The single-file mounts are deliberate (passwords.sock must not be visible
# to the agent container), so instead of mounting the dir we restart only
# the containers whose socket inode no longer matches the host's.
#
# Run by gws-vault-remount.service, triggered (non-blocking) from the
# ExecStartPost in gws-vault.service.d/remount-consumers.conf.
set -u

# container:socket pairs to check
PAIRS="hermes-hermes-1:/run/gws-vault/vault.sock
hermes-jobs-board-1:/run/gws-vault/vault.sock
browser-egress-1:/run/gws-vault/passwords.sock"

# Wait (max 60s) for the vault to create both sockets.
i=0
while [ $i -lt 60 ]; do
    [ -S /run/gws-vault/vault.sock ] && [ -S /run/gws-vault/passwords.sock ] && break
    sleep 1; i=$((i + 1))
done

echo "$PAIRS" | while IFS=: read -r c sock; do
    docker inspect "$c" >/dev/null 2>&1 || { echo "$c: not present, skipped"; continue; }
    [ "$(docker inspect -f '{{.State.Running}}' "$c")" = "true" ] || { echo "$c: not running, skipped"; continue; }
    host_ino=$(stat -c %i "$sock" 2>/dev/null || echo none)
    cont_ino=$(docker exec "$c" stat -c %i "$sock" 2>/dev/null || echo none)
    if [ "$host_ino" = "$cont_ino" ]; then
        echo "$c: $sock current (inode $host_ino)"
    else
        echo "$c: $sock stale (host $host_ino, container $cont_ino) -> docker restart"
        docker restart "$c" || echo "$c: restart FAILED"
    fi
done
exit 0
