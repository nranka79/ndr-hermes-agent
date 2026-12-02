# gws-vault — host-side token/password vault

The vault runs on the Hetzner host (`91.99.219.247`) as a systemd service, **not** in Docker.
Hermes and the other containers reach it over a Unix domain socket. It is the single source of
truth for user identities (`/opt/gws-vault/identities`), per-user Google OAuth tokens
(`/opt/gws-vault/tokens`) and the encrypted website-password store
(`/opt/gws-vault/passwords`).

These files previously existed **only on the host** and were unversioned. They are mirrored here
so the socket layout and the reasoning behind it survive the next incident. **The host is still
authoritative** — edit there, then copy back here. Nothing in this directory is deployed
automatically.

| file | host path |
|---|---|
| `gws-vault.service` | `/etc/systemd/system/gws-vault.service` |
| `gws-vault-server` | `/usr/local/bin/gws-vault-server` |
| `gws-vault-monitor.sh` | `/opt/hermes/bin/gws-vault-monitor.sh` (cron `*/15`) |
| `vault-gateway.py` | `/opt/hermes/scripts/vault-gateway.py` (`vault-gateway.service`) |
| `vault-app-emails.py` | `/opt/hermes/scripts/vault-app-emails.py` (`vault-app-emails.service`) |
| `gws-vault.env.example` | `/etc/gws-vault.env` — **secrets, never committed** |
| `retired/` | the superseded remount workaround, kept as the incident record |

## The invariant: never bind-mount the socket FILE

`_serve_socket()` does `unlink()` then `bind()` on **every** daemon start, so the socket gets a
**new inode** each time. A Docker single-file bind mount pins the *inode*, not the path, so after
a vault restart the container holds a dead socket and gets `ECONNREFUSED` forever — until the
container itself is recreated.

That failure is silent and total:

1. `tools/gws_vault_client.py` raises `VaultError`.
2. `tools/_user_registry.py::find_user_by_identity` catches it with a bare
   `except Exception: logger.debug(...); return None, None` — **indistinguishable from "no such
   user"**.
3. `gateway/platforms/identity_resolver.py` logs
   `not found in registry — session runs anonymous`.
4. `tools/gws_auth.py::_current_telegram_id` then raises
   `No session user context (HERMES_SESSION_USER_ID not set)`.

Net effect: **every** session on Telegram, `chat.ahfl.in` and `jobs.ahfl.in` runs anonymous and
no Drive / Sheets / Gmail call can resolve a token. All three front doors are only
oauth2-proxy/Telegram shells in front of the same agent container, so one dead mount breaks all
three at once. The user-visible symptom is "it says my identity is not available" — which reads
like an account problem, not an infrastructure one.

### Current layout (correct)

Each socket lives in its **own** directory, and consumers mount that **directory** onto
`/run/gws-vault`, so the container-side path is unchanged and resolution happens per `connect()`:

```
/run/gws-vault/
├── token/vault.sock         <- real token socket      (0666)
├── pw/passwords.sock        <- real password socket   (0660)
├── vault.sock     -> token/vault.sock      <- compat symlink, ExecStartPost
└── passwords.sock -> pw/passwords.sock     <- compat symlink, ExecStartPost
```

| container | mount | sees |
|---|---|---|
| `hermes-hermes-1` (agent) | `/run/gws-vault/token:/run/gws-vault` | `vault.sock` only |
| `hermes-jobs-board-1` | `/run/gws-vault/token:/run/gws-vault:ro` | `vault.sock` only |
| `browser-egress-1` | `/run/gws-vault/pw:/run/gws-vault` | `passwords.sock` only |
| `hermes-apps-1` | `/run/gws-vault:/run/gws-vault` | both, via the symlinks |

Two properties this preserves deliberately:

- **Container paths stay `/run/gws-vault/{vault,passwords}.sock`.** Dozens of skill references,
  cron scripts and `hermes-data/**` docs hardcode them. Only the *host* layout changed.
- **The agent container still cannot see `passwords.sock`.** That was the whole reason the
  original single-file mounts existed; the per-directory split keeps the isolation without
  pinning an inode. (`hermes-apps-1` needs both, which is why it mounts the parent and why the
  symlinks exist at all.)

The relative symlink targets (`token/vault.sock`, not `/run/gws-vault/token/vault.sock`) matter:
they resolve correctly inside a container that mounts the parent. `/run` is tmpfs, so
`gws-vault.service` recreates them with `ExecStartPost` on every start.

### Verifying

```sh
/opt/hermes/bin/gws-vault-monitor.sh && tail -1 /var/log/gws-vault-monitor.log

# The regression test. Before the per-directory layout this broke the agent.
systemctl restart gws-vault && sleep 5
for c in hermes-hermes-1 hermes-jobs-board-1 hermes-apps-1; do
  echo "$c $(docker exec $c stat -L -c %i /run/gws-vault/vault.sock)"; done
stat -c %i /run/gws-vault/token/vault.sock      # all four numbers must match
```

The monitor **connects**; it does not compare inodes. See below for why.

## History

### 2026-12-02, 06:35–08:15 UTC — second outage, same root cause
`unattended-upgrades` ran 06:34:55–06:35:38 (`libsqlite3-0 libexpat1 libsasl2-2 ca-certificates
libslang2 libsndfile1 rsync sqlite3`) and the post-upgrade service restart bounced `gws-vault` at
06:35:29 — the first vault restart since 26 Nov. `hermes-hermes-1` kept inode `12210997` against
the live `13541934` and made **zero** vault calls for 100 minutes
(`journalctl -u gws-vault | grep peer_uid=10000` was empty while host callers logged 702 hits).

The guard built after the first outage did not fire, because it had a TOCTOU race:

```sh
while [ $i -lt 60 ]; do
    [ -S /run/gws-vault/vault.sock ] && [ -S /run/gws-vault/passwords.sock ] && break
    sleep 1; i=$((i + 1))
done
```

The old socket **files survive a `systemctl stop`** — the daemon only unlinks them at the *next*
start — so `-S` was already true for the **dead** inode, the wait loop exited instantly, and the
script `stat`ed the host socket before the vault had rebound:

```
06:35:29 hermes-hermes-1:     vault.sock current (inode 12210997)    <- read the DEAD inode
06:35:29 hermes-jobs-board-1: vault.sock stale (host 13541934, ...) -> docker restart
06:35:44 browser-egress-1:    passwords.sock stale (...) -> docker restart
```

One `docker exec` round-trip later the vault had rebound, so entries 2 and 3 were judged
correctly. `hermes-hermes-1` was **first** in the hardcoded list, so it always lost that race —
and it is the only one that serves Drive.

Fix: the per-directory layout above, plus `gws-vault-monitor.sh`. The remount service and its
`ExecStartPost` drop-in were removed; a check that can report a dead socket as "current" is worse
than no check, because it reads like an all-clear.

### 2026-11-26, 06:54–09:46 UTC — first outage
Same mechanism, first occurrence. Mitigated at the time with
`retired/gws-vault-remount.sh` + `retired/gws-vault-remount.service`, which restarted
containers whose socket inode no longer matched the host's. Superseded.

## Known follow-up (not yet done)

`tools/_user_registry.py` still swallows `VaultError` into `logger.debug` and returns
`(None, None)`, so "the vault is down" and "this user does not exist" remain indistinguishable in
the logs, and `identity_resolver.py` still reports the misleading
`not found in registry — session runs anonymous`. Catching `VaultError` separately, logging it at
`ERROR`, and saying *"vault unreachable"* would have turned both outages from hours of
head-scratching into one grep.
