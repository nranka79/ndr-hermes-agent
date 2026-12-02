#!/usr/bin/env python3
"""Minimal HTTP gateway exposing ONLY vault check_access over the WireGuard link.

Bound to the private tunnel (default 10.77.0.1:8732) — never a public
interface. Callers present the shared vault secret; the gateway verifies it,
proxies check_access to the vault Unix socket, and returns {"allowed": bool}.
Fail-closed: any error -> allowed=False.

Env:
  VAULT_GATEWAY_HOST    (default 10.77.0.1)
  VAULT_GATEWAY_PORT    (default 8732)
  GWS_VAULT_SOCKET      (default /run/gws-vault/token/vault.sock)
  GWS_VAULT_SECRET      (also read from /etc/gws-vault.env)
"""
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = os.environ.get("VAULT_GATEWAY_HOST", "10.77.0.1")
PORT = int(os.environ.get("VAULT_GATEWAY_PORT", "8732"))
SOCKET = os.environ.get("GWS_VAULT_SOCKET", "/run/gws-vault/token/vault.sock")


def _secret() -> str:
    v = os.environ.get("GWS_VAULT_SECRET", "")
    if v:
        return v
    try:
        for line in open("/etc/gws-vault.env", encoding="utf-8"):
            if line.startswith("GWS_VAULT_SECRET="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


SECRET = _secret()


def vault_call(payload: dict) -> dict:
    data = (json.dumps(payload) + "\n").encode("utf-8")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(SOCKET)
        s.sendall(data)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise RuntimeError("vault closed without response")
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        try:
            s.close()
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if urlparse(self.path).path == "/v1/health":
            try:
                vault_call({"op": "list_services", "user_id": "health", "session_uid": "health"})
                self._send(200, {"status": "ok"})
            except Exception:  # noqa: BLE001
                self._send(200, {"status": "vault_unreachable"})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if urlparse(self.path).path != "/v1/check_access":
            return self._send(404, {"error": "not_found"})
        if not SECRET:
            return self._send(503, {"allowed": False, "reason": "gateway_secret_missing"})
        if self.headers.get("X-Vault-Secret", "") != SECRET:
            return self._send(401, {"allowed": False, "reason": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return self._send(400, {"allowed": False, "reason": "bad_request"})
        try:
            resp = vault_call({
                "op": "check_access",
                "vault_secret": SECRET,
                "identity_type": body.get("identity_type", ""),
                "identity_value": body.get("identity_value", ""),
                "app": body.get("app", ""),
            })
            self._send(200, {"allowed": bool(resp.get("allowed")), "user_id": resp.get("user_id", "")})
        except Exception:  # noqa: BLE001
            self._send(200, {"allowed": False, "reason": "vault_unreachable"})

    def log_message(self, fmt, *args):  # noqa: A003
        print(f"[vault-gateway] {self.address_string()} {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"vault-gateway listening on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()