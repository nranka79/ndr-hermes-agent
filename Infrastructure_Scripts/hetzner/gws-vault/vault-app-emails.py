#!/usr/bin/env python3
"""Derive an app's email allowlist from the gws-vault (single source of truth).

Usage:
    vault-app-emails.py <app> <outfile>

Reads every identity from the vault (Unix socket, admin secret) and writes
the list of emails allowed to use ``<app>`` (e.g. ``chat``, ``voice``) to
``<outfile>`` — one email per line. Authorization is decided by the vault's
own ``check_access`` op so this script never duplicates access logic.

Fail-closed: if the vault cannot be reached, or returns no usable data, the
output file is written EMPTY (deny everyone) and the script exits non-zero.
Never ship a stale allowlist.

Env:
    GWS_VAULT_SOCKET    socket path (default /run/gws-vault/token/vault.sock)
    GWS_VAULT_SECRET    admin secret (also read from /etc/gws-vault.env
                        or /opt/hermes/.env when not set)
"""

import json
import os
import socket
import sys


def _secret_from_env_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("GWS_VAULT_SECRET="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def load_secret() -> str:
    secret = os.environ.get("GWS_VAULT_SECRET", "")
    if secret:
        return secret
    for path in ("/etc/gws-vault.env", "/opt/hermes/.env"):
        secret = _secret_from_env_file(path)
        if secret:
            return secret
    return ""


def vault_call(payload: dict) -> dict:
    socket_path = os.environ.get("GWS_VAULT_SOCKET", "/run/gws-vault/token/vault.sock")
    data = (json.dumps(payload) + "\n").encode("utf-8")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(socket_path)
        s.sendall(data)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise RuntimeError("vault closed connection without a response")
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        try:
            s.close()
        except Exception:
            pass


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: vault-app-emails.py <app> <outfile>", file=sys.stderr)
        return 2
    app, outfile = sys.argv[1], sys.argv[2]
    secret = load_secret()
    if not secret:
        print("GWS_VAULT_SECRET not found in env or env files", file=sys.stderr)
        return _write_fail_closed(outfile)

    allowed = set()
    try:
        resp = vault_call({"op": "list_identities", "vault_secret": secret})
        if not resp.get("ok"):
            raise RuntimeError(f"list_identities failed: {resp.get('error')}")
        users = resp.get("identities", [])
        for user in users:
            emails = user.get("emails") or []
            if not emails:
                continue
            first = emails[0]
            check = vault_call({
                "op": "check_access",
                "vault_secret": secret,
                "identity_type": "email",
                "identity_value": first,
                "app": app,
            })
            if check.get("allowed"):
                allowed.update(e.lower() for e in emails)
    except Exception as exc:  # noqa: BLE001
        print(f"vault access failed ({exc}) — writing EMPTY allowlist", file=sys.stderr)
        return _write_fail_closed(outfile)

    tmp = outfile + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for email in sorted(allowed):
            fh.write(email + "\n")
    os.replace(tmp, outfile)
    print(f"{app} allowlist -> {outfile}: {len(allowed)} emails")
    return 0


def _write_fail_closed(outfile: str) -> int:
    open(outfile, "w", encoding="utf-8").close()
    print(f"EMPTIED {outfile} (fail-closed)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())