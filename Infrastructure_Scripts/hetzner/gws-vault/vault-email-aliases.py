#!/usr/bin/env python3
"""Write the vault's "any address -> main email" map for apps without vault access.

Usage:
    vault-email-aliases.py <outfile>

One person can sign in with several Google addresses; the gws-vault records
which addresses belong to which user. Apps that must treat those as one
person, but must NOT hold the vault socket (it hands out OAuth tokens), read
this file instead. First consumer: content-api (dra-content app/identity.py),
mounted read-only at /run/dra-identity.

Main email per vault user: their first @draas.com address, otherwise the first
email entered (the vault appends, so list order == entry order). A vault
user_id that is itself an email address (e.g. a legacy "pebblyshark69@gmail.com"
id) also maps to that user's main email.

Output: {"generated_at": "...", "aliases": {"<address>": "<main email>"}}

Fail-SAFE, not fail-empty: on any vault error the previous file is left in
place (exit 1). A stale alias map only lags a newly added address; an empty
one would split every user into duplicates. Consumers refuse sign-in only if
the file is missing or unreadable.

Env: GWS_VAULT_SOCKET (default /run/gws-vault/token/vault.sock),
     GWS_VAULT_SECRET (else read from /etc/gws-vault.env or /opt/hermes/.env).
"""
import datetime
import json
import os
import socket
import sys

PRIMARY_DOMAIN = "@draas.com"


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
    for path in ("/etc/gws-vault.env", "/opt/hermes/.env"):
        secret = secret or _secret_from_env_file(path)
    return secret


def vault_call(payload: dict) -> dict:
    path = os.environ.get("GWS_VAULT_SOCKET", "/run/gws-vault/token/vault.sock")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(path)
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    if not buf:
        raise RuntimeError("vault closed connection without a response")
    return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))


def main_email(emails: list) -> str | None:
    clean = []
    for e in emails or []:
        e = str(e).strip().lower()
        if e and e not in clean:
            clean.append(e)
    for e in clean:
        if e.endswith(PRIMARY_DOMAIN):
            return e
    return clean[0] if clean else None


def build_aliases(identities: list) -> dict:
    aliases: dict = {}
    for user in identities:
        main = main_email(user.get("emails") or [])
        if not main:
            continue
        for e in user.get("emails") or []:
            aliases[str(e).strip().lower()] = main
    # Second pass so a real email always wins over an email-shaped user_id.
    for user in identities:
        main = main_email(user.get("emails") or [])
        uid = str(user.get("user_id") or "").strip().lower()
        if main and "@" in uid:
            aliases.setdefault(uid, main)
    return aliases


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: vault-email-aliases.py <outfile>", file=sys.stderr)
        return 2
    outfile = sys.argv[1]
    try:
        secret = load_secret()
        if not secret:
            raise RuntimeError("GWS_VAULT_SECRET not found")
        resp = vault_call({"op": "list_identities", "vault_secret": secret})
        if not resp.get("ok"):
            raise RuntimeError(f"list_identities failed: {resp.get('error')}")
        aliases = build_aliases(resp.get("identities") or [])
        if not aliases:
            raise RuntimeError("vault returned no email identities")
    except Exception as exc:  # noqa: BLE001
        print(f"vault read failed ({exc}); keeping previous {outfile}", file=sys.stderr)
        return 1
    doc = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "aliases": dict(sorted(aliases.items())),
    }
    tmp = outfile + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")
    os.chmod(tmp, 0o644)  # content-api runs unprivileged (uid 10001)
    os.replace(tmp, outfile)
    print(f"email aliases -> {outfile}: {len(aliases)} addresses")
    return 0


if __name__ == "__main__":
    sys.exit(main())
