#!/usr/bin/env python3
"""
smart_browser_server.py — HTTP sidecar for smart_browser tool.

Runs inside its own Docker container (browser-use + playwright + Chromium).
The hermes container calls POST /run with a JSON body.
Listens on 0.0.0.0:9181.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

# LLM defaults: the single AI Model Gateway. Smart-browser must not keep its
# own provider rotation or paid fallback; the gateway is the only router.
_LLM_BASE_URL = os.environ.get(
    "SMART_BROWSER_LLM_BASE_URL", "http://llm-gateway:8321/v1"
)
_LLM_MODEL = os.environ.get("SMART_BROWSER_LLM_MODEL", "deepseek-v4-flash")
_LLM_GATEWAY_KEY = (
    os.environ.get("SMART_BROWSER_LLM_API_KEY")
    or os.environ.get("LLM_GATEWAY_API_KEY")
    or ""
).strip()
if _LLM_GATEWAY_KEY and not os.environ.get("SMART_BROWSER_LLM_API_KEY"):
    os.environ["SMART_BROWSER_LLM_API_KEY"] = _LLM_GATEWAY_KEY


def _build_llm_key_chain() -> list[tuple[str, str, str, str]]:
    if not _LLM_GATEWAY_KEY:
        return []
    return [("llm-gateway", _LLM_BASE_URL, _LLM_MODEL, "SMART_BROWSER_LLM_API_KEY")]


_LLM_KEY_CHAIN: list[tuple[str, str, str, str]] = _build_llm_key_chain()

# HTTP statuses that mean "this key is useless right now": 401/403 bad
# credentials, 402 out of credits, 429 rate-limited.
_LLM_KEY_DEAD_STATUSES = frozenset({401, 402, 403, 429})
_LLM_KEY_DEAD_COOLDOWN_SECONDS = 300.0

# Optional SOCKS5 proxy for residential routing (browser-egress container).
# Example: socks5://router:1000
_SOCKS5_PROXY = os.environ.get("SMART_BROWSER_SOCKS5", "").strip() or None

# Encrypted website-password store. Only this sidecar holds the read secret;
# the Hermes agent container does not. The plaintext is put into browser-use's
# `sensitive_data` map so the LLM only ever sees <secret>...</secret>
# placeholders, never the value.
_PASSWORD_SOCKET = os.environ.get(
    "GWS_VAULT_PASSWORD_SOCKET", "/run/gws-vault/passwords.sock"
)
_PASSWORD_READ_SECRET = os.environ.get("GWS_VAULT_PASSWORD_READ_SECRET", "")


def _vault_call(payload: dict) -> dict:
    if not _PASSWORD_READ_SECRET:
        raise RuntimeError("GWS_VAULT_PASSWORD_READ_SECRET is not configured")
    payload = dict(payload)
    payload["vault_password_secret"] = _PASSWORD_READ_SECRET
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    try:
        s.connect(_PASSWORD_SOCKET)
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        if not buf:
            raise RuntimeError("password vault closed without a response")
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    finally:
        try:
            s.close()
        except Exception:
            pass


def _vault_get_credential(user_id: str, domain: str | None, origin: str | None) -> dict:
    payload = {"op": "password_get", "user_id": user_id}
    if domain:
        payload["domain"] = domain
    if origin:
        payload["origin"] = origin
    return _vault_call(payload)


def _vault_touch(user_id: str, domain: str, request_id: str | None, result: str) -> None:
    try:
        _vault_call({
            "op": "password_touch", "user_id": user_id, "domain": domain,
            "request_id": request_id or "", "result": result,
        })
    except Exception:
        pass


# ── 2FA continuation ─────────────────────────────────────────────────────────
# When a login lands on a verification page, keep the browser session alive
# and hand the caller a continuation id. The caller fetches the one-time code
# (for LibreView: from Gmail) and POSTs /resume with the code. The code is
# entered deterministically; the LLM never sees it.
_PENDING_2FA: dict[str, dict] = {}
_PENDING_2FA_TTL = 600.0


async def _kill_quiet(session) -> None:
    try:
        await asyncio.wait_for(session.kill(), timeout=20)
    except Exception:
        pass


def _expire_pending_2fa() -> int:
    """Drop expired 2FA entries AND kill their browsers. Previously the entry
    was popped without kill(), leaving keep_alive Chromium running until the
    container restarted (and it only ran when another 2FA was stored)."""
    now = time.time()
    n = 0
    for key in [k for k, v in _PENDING_2FA.items()
                if now - v.get("created", 0) > _PENDING_2FA_TTL]:
        entry = _PENDING_2FA.pop(key, None)
        if entry and entry.get("session") is not None:
            asyncio.ensure_future(_kill_quiet(entry["session"]))
            n += 1
    return n


async def _pending_2fa_reaper() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            n = _expire_pending_2fa()
            if n:
                logger.info("reaped %d expired 2FA browser session(s)", n)
        except Exception:
            logger.exception("2fa reaper error")


def _store_pending_2fa(session, page, instruction: str, chain, headers,
                       max_steps: int, timeout_seconds: int) -> str:
    now = time.time()
    _expire_pending_2fa()
    cid = uuid.uuid4().hex
    _PENDING_2FA[cid] = {
        "session": session,
        "page": page,
        "instruction": instruction,
        "chain": chain,
        "headers": headers,
        "created": now,
        "max_steps": max_steps,
        "timeout_seconds": timeout_seconds,
    }
    return cid


_2FA_MARKERS = (
    "finishlogin", "2-factor", "two-factor", "twofactor",
    "verify your identity", "security code", "verification code",
    "one-time code", "select the way you want", "send code",
    "authentication code",
)


async def _find_2fa_page(session):
    """Return (matched, page). Checks EVERY tab: LibreView's 2FA page often
    opens in a different tab from the blank initial page, which is why
    get_current_page() returned about:blank. Uses the browser-use actor Page
    API (get_url/get_title/evaluate), not Playwright's locator API."""
    pages = []
    try:
        pages = await session.get_pages()
    except Exception:
        pages = []
    if not pages:
        try:
            p = await session.get_current_page()
            if p is not None:
                pages = [p]
        except Exception:
            pass
    seen = []
    for p in pages:
        try:
            url = (await p.get_url() or "").lower()
        except Exception:
            url = ""
        seen.append(url or "?")
        title = ""
        try:
            title = (await p.get_title() or "").lower()
        except Exception:
            pass
        text = ""
        try:
            text = (await p.evaluate(
                "() => document.body ? document.body.innerText : ''"
            ) or "").lower()
        except Exception:
            pass
        blob = " ".join([url, title, text])
        hit = next((m for m in _2FA_MARKERS if m in blob), None)
        if hit:
            logger.info("2FA page detected (%s) url=%s title=%r text_len=%d",
                        hit, url, title, len(text))
            return True, p
    logger.info("2FA not detected across %d page(s); urls=%s", len(pages), seen)
    return False, None


async def _detect_2fa(session) -> bool:
    ok, _ = await _find_2fa_page(session)
    return ok


async def _trigger_email_2fa(page, method: str = "email") -> dict:
    """Select the email (or phone/SMS) option and click Send Code,
    deterministically, via DOM JS (the browser-use actor Page has no
    Playwright locator API)."""
    want = "phone" if str(method).lower() == "phone" else "email"
    try:
        dom_js = """() => {
          const els = Array.from(document.querySelectorAll('select,input,button,[role=radio],[role=option],label,a'));
          return JSON.stringify(els.slice(0, 60).map(e => ({
            tag: e.tagName, type: e.type || '', name: e.name || '', id: e.id || '',
            value: e.value || '', role: e.getAttribute('role') || '',
            text: (e.textContent || '').trim().slice(0, 70)
          })));
        }"""
        dom = await page.evaluate(dom_js)
        logger.info("2FA DOM: %s", (dom or "")[:3000])
    except Exception as exc:
        logger.warning("2FA DOM dump failed: %s", exc)
    select_js = """() => {
      let selected = false, value = '', options = [];
      const wanted = __WANT__;
      const s = document.getElementById('2fa-method-select') ||
        Array.from(document.querySelectorAll('select'))
          .find(x => Array.from(x.options).some(o => (o.textContent || '').toLowerCase().includes(wanted)));
      if (s) {
        options = Array.from(s.options).map(o => ({text: (o.textContent || '').trim(), value: o.value}));
        const opt = Array.from(s.options).find(o => (o.value || '').toLowerCase() === wanted)
          || Array.from(s.options).find(o => (o.textContent || '').toLowerCase().includes(wanted));
        if (opt) {
          // React-controlled selects ignore a plain .value assignment; use
          // the native setter so React's onChange sees the change.
          const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(s), 'value');
          if (desc && desc.set) desc.set.call(s, opt.value); else s.value = opt.value;
          s.dispatchEvent(new Event('input', {bubbles: true}));
          s.dispatchEvent(new Event('change', {bubbles: true}));
          selected = true; value = s.value;
        }
      }
      if (!selected) {
        for (const r of Array.from(document.querySelectorAll('input[type=radio]'))) {
          const lab = (r.closest('label') || {}).textContent || '';
          if ((r.value || '').toLowerCase().includes(wanted) || (lab || '').toLowerCase().includes(wanted)) {
            r.checked = true;
            try { r.click(); } catch (e) {}
            r.dispatchEvent(new Event('change', {bubbles: true}));
            selected = true; break;
          }
        }
      }
      return JSON.stringify({selected, value, options});
    }"""
    select_js = select_js.replace("__WANT__", json.dumps(want))
    send_js = """() => {
      const b = document.getElementById('twoFactor-step1-next-button') ||
        Array.from(document.querySelectorAll('button,input[type=submit],input[type=button]'))
          .find(x => /send\\s*code/i.test((x.textContent || x.value || '')));
      if (!b) return JSON.stringify({clicked: false, reason: 'no_button'});
      const info = {
        disabled: !!b.disabled,
        has_form: !!b.form,
        action: b.form ? (b.form.getAttribute('action') || '') : null,
        method: b.form ? (b.form.getAttribute('method') || '') : null
      };
      if (b.disabled) b.disabled = false;
      try {
        if (b.form && b.form.requestSubmit) {
          b.form.requestSubmit(b);
          return JSON.stringify({clicked: true, how: 'requestSubmit', ...info});
        }
        b.click();
        return JSON.stringify({clicked: true, how: 'click', ...info});
      } catch (e) {
        try { b.click(); return JSON.stringify({clicked: true, how: 'click_fallback', ...info}); }
        catch (e2) { return JSON.stringify({clicked: false, error: String(e), ...info}); }
      }
    }"""
    retry_js = """() => {
      const all = Array.from(document.querySelectorAll('button,input[type=submit],input[type=button],a'));
      const close = all.find(b => /close|^ok$|try again/i.test((b.textContent || b.value || '').trim()));
      if (close) close.click();
      const send = all.find(b => /send\\s*code/i.test((b.textContent || b.value || '')));
      if (send) { send.click(); return true; }
      return false;
    }"""
    selected = clicked = retried = False
    try:
        raw = await page.evaluate(select_js)
        data = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
        selected = bool(data.get("selected"))
        logger.info("2FA method options: %s chosen=%r method=%s",
                    data.get("options"), data.get("value"), want)
        await asyncio.sleep(0.8)
        raw_send = await page.evaluate(send_js)
        send_data = json.loads(raw_send) if isinstance(raw_send, str) and raw_send.startswith("{") else {}
        clicked = bool(send_data.get("clicked"))
        logger.info("2FA send result: %s", send_data)
    except Exception as exc:
        logger.warning("2FA select/send failed: %s", exc)
    if clicked:
        await asyncio.sleep(2)
        try:
            body = (await page.evaluate(
                "() => document.body ? document.body.innerText : ''"
            ) or "").lower()
        except Exception:
            body = ""
        logger.info("email 2FA post-click page: %r", body[:600])
        try:
            diag = await page.evaluate("""() => JSON.stringify({
              hits: Array.from(document.querySelectorAll('*'))
                .filter(e => e.children.length === 0 && /437|twofactor|went wrong|error/i.test(e.textContent || ''))
                .slice(0, 8).map(e => (e.textContent || '').trim().slice(0, 200)),
              resources: performance.getEntriesByType('resource').slice(-15)
                .map(r => ({name: r.name.split('?')[0], status: r.responseStatus || null,
                            duration: Math.round(r.duration)}))
            })""")
            logger.info("2FA diagnostics: %s", (diag or "")[:2500])
        except Exception as exc:
            logger.warning("2FA diagnostics failed: %s", exc)
        if "437" in body or "twofactor_send_code" in body or "went wrong" in body:
            try:
                await asyncio.sleep(1)
                retried = bool(await page.evaluate(retry_js))
                await asyncio.sleep(2)
            except Exception as exc:
                logger.warning("email 2FA retry failed: %s", exc)
    logger.info("2FA trigger method=%s selected=%s clicked=%s retried=%s",
                want, selected, clicked, retried)
    return {"selected": selected, "clicked": clicked, "retried": retried,
            "method": want}


async def _libreview_login(page, username: str, password: str) -> dict:
    """Deterministic LibreView country + credential login. The browser-use
    agent repeatedly failed on the React-controlled country/2FA pickers, so
    this path uses the known stable DOM ids:
      #country-select / #language-select / #submit-button
      #loginForm-email-input / #loginForm-password-input / #loginForm-submit-button
    """
    await page.goto("https://www.libreview.com/")
    await asyncio.sleep(5)

    # Dismiss a cookie banner if present (not always shown).
    try:
        await page.evaluate("""() => {
          const b = Array.from(document.querySelectorAll('button,a'))
            .find(x => /agree|accept all|proceed/i.test((x.textContent || '').trim()));
          if (b) { b.click(); return true; }
          return false;
        }""")
    except Exception:
        pass
    await asyncio.sleep(1)

    country_js = """() => {
      const setSel = (id, val) => {
        const s = document.getElementById(id);
        if (!s) return null;
        const opt = Array.from(s.options).find(o => o.value === val)
          || Array.from(s.options).find(o => /india|english/i.test(o.textContent || ''));
        if (!opt) return null;
        const d = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(s), 'value');
        if (d && d.set) d.set.call(s, opt.value); else s.value = opt.value;
        s.dispatchEvent(new Event('input', {bubbles: true}));
        s.dispatchEvent(new Event('change', {bubbles: true}));
        return {id, value: s.value, text: opt.textContent};
      };
      const c = setSel('country-select', 'IN');
      const l = setSel('language-select', 'en-US');
      const b = document.getElementById('submit-button');
      let submitted = false;
      if (c && b) { b.click(); submitted = true; }
      return JSON.stringify({c, l, submitted});
    }"""
    try:
        raw = await page.evaluate(country_js)
        data = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
        logger.info("LibreView country selection: %s", data)
        if data.get("submitted"):
            await asyncio.sleep(7)
    except Exception as exc:
        logger.warning("LibreView country selection failed: %s", exc)

    login_js = """(creds) => {
      const setVal = (el, val) => {
        if (!el) return false;
        const d = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
        if (d && d.set) d.set.call(el, val); else el.value = val;
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        return true;
      };
      const email = document.getElementById('loginForm-email-input');
      const pass = document.getElementById('loginForm-password-input');
      const btn = document.getElementById('loginForm-submit-button');
      if (!email || !pass || !btn) return JSON.stringify({filled: false});
      setVal(email, creds.email);
      setVal(pass, creds.password);
      btn.click();
      return JSON.stringify({filled: true});
    }"""
    try:
        raw = await page.evaluate(login_js, {"email": username, "password": password})
        data = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
        logger.info("LibreView credential form filled=%s", data.get("filled"))
        if not data.get("filled"):
            body = ""
            try:
                body = await page.evaluate("() => document.body ? document.body.innerText : ''")
            except Exception:
                pass
            return {"ok": False, "error": "LibreView login form not found",
                    "body": (body or "")[:600]}
    except Exception as exc:
        return {"ok": False, "error": f"LibreView login fill failed: {exc}"}
    await asyncio.sleep(8)
    return {"ok": True}


async def _libreview_credential_login(cred_user: str, cred_domain: str,
                                      cred_username: str, cred_password: str,
                                      instruction: str, timeout_seconds: int,
                                      max_steps: int, chain, headers,
                                      twofa_method: str = "email") -> dict:
    from browser_use import Agent
    from browser_use.browser import BrowserProfile, BrowserSession

    session = BrowserSession(
        browser_profile=BrowserProfile(
            headless=True, args=_STEALTH_ARGS, keep_alive=True,
        ),
        proxy={"server": _SOCKS5_PROXY} if _SOCKS5_PROXY else None,
    )
    await session.start()
    page = await session.get_current_page()
    if page is None:
        try:
            await session.kill()
        except Exception:
            pass
        return {"success": False, "error": "LibreView: no browser page"}

    kept = False
    try:
        res = await _libreview_login(page, cred_username, cred_password)
        if not res.get("ok"):
            return {"success": False, "error": res.get("error"),
                    "page_text": res.get("body", "")[:800]}

        ok, twofa_page = await _find_2fa_page(session)
        if ok:
            send = await _trigger_email_2fa(twofa_page, twofa_method)
            cid = _store_pending_2fa(
                session, twofa_page, instruction, chain, headers,
                max_steps, timeout_seconds,
            )
            kept = True
            local = cred_username.split("@", 1)[0].strip().lower() if "@" in cred_username else ""
            is_email = twofa_method != "phone"
            return {
                "success": False, "needs_2fa": True,
                "continuation_id": cid, "email_send": send,
                "twofa_method": twofa_method,
                "email_hint": cred_username if is_email else None,
                "gmail_service_hint": ("google-" + re.sub(r"[^a-z0-9-]+", "-", local).strip("-"))
                if (is_email and local) else None,
                "message": (
                    "Two-factor verification required; email code requested."
                    if is_email else
                    "Two-factor verification required; SMS code requested. Ask the user for the 6-digit code."
                ),
            }

        # No 2FA: run the original instruction on the logged-in session.
        llm = _build_llm(chain, headers=headers)
        agent = Agent(
            task=instruction, llm=llm, browser_session=session,
            max_actions_per_step=5,
        )
        history = await asyncio.wait_for(
            agent.run(max_steps=max_steps), timeout=float(timeout_seconds)
        )
        final = history.final_result()
        return {
            "success": bool(final), "result": final,
            "steps_taken": len(history.history),
        }
    except asyncio.TimeoutError:
        return {"success": False, "error": f"LibreView login timeout after {timeout_seconds}s"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if not kept:
            try:
                await session.kill()
            except Exception:
                pass


async def _resume_after_2fa(pending: dict, code: str, instruction: str | None) -> dict:
    from browser_use import Agent

    session = pending["session"]
    try:
        page = pending.get("page")
        if page is None:
            ok, page = await _find_2fa_page(session)
            if not ok or page is None:
                return {"success": False, "error": "2FA page not found"}
        fill_js = """(code) => {
          const inputs = Array.from(document.querySelectorAll('input'));
          const el = inputs.find(i => /one-time|code|otp/i.test((i.autocomplete||'')+(i.name||'')+(i.id||''))
            || ['text','tel','number','password'].includes((i.type||'').toLowerCase()));
          if (!el) return JSON.stringify({filled:false});
          el.focus(); el.value = code;
          el.dispatchEvent(new Event('input',{bubbles:true}));
          el.dispatchEvent(new Event('change',{bubbles:true}));
          return JSON.stringify({filled:true});
        }"""
        submit_js = """() => {
          const all = Array.from(document.querySelectorAll('button,input[type=submit],input[type=button],a'));
          const b = all.find(x => /verify|submit|continue|log in|sign in/i.test((x.textContent||x.value||'')));
          if (b) { b.click(); return 'clicked'; }
          return 'none';
        }"""
        try:
            raw = await page.evaluate(fill_js, code)
            data = json.loads(raw) if isinstance(raw, str) and raw.startswith("{") else {}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"2FA fill failed: {exc}"}
        if not data.get("filled"):
            return {"success": False, "error": "2FA input not found"}
        try:
            await page.evaluate(submit_js)
        except Exception:
            pass
        await asyncio.sleep(5)
        if await _detect_2fa(session):
            return {"success": False, "error": "2FA code rejected or still on verification page"}

        followup = instruction or (
            "You are now logged in. Continue with the original task: "
            + (pending.get("instruction") or "")
        )
        llm = _build_llm(pending["chain"], headers=pending.get("headers"))
        agent = Agent(
            task=followup,
            llm=llm,
            browser_session=session,
            max_actions_per_step=5,
        )
        history = await asyncio.wait_for(
            agent.run(max_steps=int(pending.get("max_steps", 20))),
            timeout=float(pending.get("timeout_seconds", 300)),
        )
        final = history.final_result()
        return {
            "success": bool(final),
            "result": final,
            "steps_taken": len(history.history),
            "twofa": "ok",
        }
    except asyncio.TimeoutError:
        return {"success": False, "error": "timeout after 2FA"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        try:
            await session.kill()
        except Exception:
            pass

_STEALTH_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--disable-gpu",
    "--window-size=1920,1080",
    (
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
]

_THINK_RE      = re.compile(r"<think>.*?</think>", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?", re.MULTILINE)
_MAX_RETRIES   = 3

# Cap concurrent browser launches: each Chromium is ~10-20 processes/threads
# and a few hundred MB, and the container has pids_limit + mem_limit.
_MAX_CONCURRENT = int(os.environ.get("SMART_BROWSER_MAX_CONCURRENT", "3"))
_RUN_SEM = asyncio.Semaphore(_MAX_CONCURRENT)


# ── Think-tag stripping ───────────────────────────────────────────────────────

def _clean_response(text: str) -> str:
    text = _THINK_RE.sub("", text)
    text = _CODE_FENCE_RE.sub("", text)
    text = text.replace("```", "")
    return text.strip()


# ── LLM key rotation ─────────────────────────────────────────────────────────

class _LlmKeyRotator:
    """Try the LLM key chain in order; remember the last key that worked and
    blacklist keys rejected by the vendor for a short cooldown.

    Mirrors the Hermes agent's tools/key_rotation.py KeyRotator semantics
    (preferred-first ordering + dead-key cooldown), so smart-browser can use
    the same rotating key structure Hermes itself uses for its agent LLM.
    """

    def __init__(self, chain: list[tuple[str, str, str, str]]):
        self._chain = chain
        self._preferred: str | None = None
        self._dead_at: dict[str, float] = {}

    def candidates(self) -> list[tuple[str, str, str, str | None]]:
        now = time.monotonic()
        ordered = list(self._chain)
        if self._preferred in [c[0] for c in ordered]:
            ordered.remove(next(c for c in ordered if c[0] == self._preferred))
            ordered.insert(0, next(c for c in self._chain if c[0] == self._preferred))

        out: list[tuple[str, str, str, str | None]] = []
        for label, base_url, model, env_name in ordered:
            key = (os.environ.get(env_name) or "").strip() or None
            if key is None:
                continue
            dead_at = self._dead_at.get(label)
            if dead_at is not None and (now - dead_at) < _LLM_KEY_DEAD_COOLDOWN_SECONDS:
                continue
            out.append((label, base_url, model, key))
        return out

    def mark_worked(self, label: str) -> None:
        self._preferred = label
        self._dead_at.pop(label, None)

    def mark_dead(self, label: str) -> None:
        self._dead_at[label] = time.monotonic()


_LLM_ROTATOR = _LlmKeyRotator(_LLM_KEY_CHAIN)


def _key_chain_with_override(
    base_url: str, api_key: str, model: str
) -> list[tuple[str, str, str, str | None]]:
    """Return the rotating chain, with the caller's explicit/session LLM config
    tried FIRST, then falling over to the configured key rotation.

    The hermes smart_browser tool forwards the active session's LLM config
    (base_url/api_key/model). We prefer that key first (same model as the
    session, per NDR), but if it 429s/401s/403s we rotate through the chain
    (opencode-go #1/#2 then OpenRouter) instead of failing hard. The explicit
    entry is skipped if it duplicates a chain candidate (same key), so a
    dead session key doesn't get retried pointlessly."""
    candidates = _LLM_ROTATOR.candidates()
    _base_lower = (base_url or "").lower()
    _is_gateway = "llm-gateway" in _base_lower or "ai-gateway" in _base_lower
    if api_key and base_url and _is_gateway:
        explicit: list[tuple[str, str, str, str | None]] = [
            ("explicit", base_url, model, api_key)
        ]
        dup = any(c[3] == api_key for c in candidates)
        if not dup:
            return explicit + candidates
        return candidates
    return candidates


def _is_key_dead_error(exc: Exception) -> bool:
    """True when the exception is an auth/credit/rate-limit rejection."""
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if status is not None and int(status) in _LLM_KEY_DEAD_STATUSES:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("401", "402", "403", "429", "rate limit",
                                      "rate_limit", "insufficient_quota",
                                      "weekly usage limit", "access denied",
                                      "unauthorized", "forbidden"))


# ── LLM builder ──────────────────────────────────────────────────────────────

def _build_llm(
    chain: list[tuple[str, str, str, str | None]],
    headers: dict[str, str] | None = None,
) -> "object":
    """Build a browser_use ChatOpenAI wrapper that rotates through ``chain``.

    Rotation happens INSIDE ainvoke because browser_use's Agent swallows LLM
    errors internally (it logs "Result failed N/6 times" and never propagates
    the exception), so an outer retry loop can never see a dead key. Instead
    the wrapper catches auth/credit/rate-limit rejections, advances to the
    next key in the chain, mutates the live client params (get_client()
    re-reads self.api_key / self.base_url / self.model on every call), and
    retries the same invocation.
    """
    from browser_use.llm.openai.chat import ChatOpenAI

    @dataclass
    class _ChatThinkStrip(ChatOpenAI):
        """ChatOpenAI subclass: rotating keys + MiniMax think-block stripping."""

        def __init__(self, llm_chain, **kwargs):
            super().__init__(**kwargs)
            self._llm_chain: list[tuple[str, str, str, str | None]] = list(llm_chain)
            self._llm_chain_index = 0
            self._label = self._llm_chain[0][0] if self._llm_chain else "none"
            if self._llm_chain:
                self._apply_candidate(0)

        def _apply_candidate(self, index: int) -> None:
            _label, base_url, model, api_key = self._llm_chain[index]
            self._label = _label
            if api_key is not None:
                self.api_key = api_key
            if base_url:
                self.base_url = base_url
            self.model = model

        def _rotate(self) -> bool:
            """Advance to the next usable key. Returns True if rotated."""
            for i in range(self._llm_chain_index + 1, len(self._llm_chain)):
                _label, _base, _model, key = self._llm_chain[i]
                if key is None:
                    continue
                self._llm_chain_index = i
                self._apply_candidate(i)
                return True
            return False

        async def ainvoke(self, messages, output_format=None, **kwargs):
            while True:
                try:
                    return await self._ainvoke_once(messages, output_format=output_format, **kwargs)
                except Exception as exc:
                    if _is_key_dead_error(exc):
                        dead_label = self._label
                        if self._rotate():
                            logger.warning("llm key %s dead (%s) - rotating to %s",
                                           dead_label, str(exc)[:120], self._label)
                            continue
                    raise

        async def _ainvoke_once(self, messages, output_format=None, **kwargs):
            if output_format is None:
                result = await super().ainvoke(messages, output_format=None, **kwargs)
                if isinstance(result.completion, str):
                    return result.model_copy(
                        update={"completion": _clean_response(result.completion)}
                    )
                return result
            # Structured path: get raw, strip, parse manually
            raw = await super().ainvoke(messages, output_format=None, **kwargs)
            cleaned = _clean_response(raw.completion)
            parsed = output_format.model_validate_json(cleaned)
            return raw.model_copy(update={"completion": parsed})

    return _ChatThinkStrip(
        llm_chain=chain,
        model=chain[0][2] if chain else _LLM_MODEL,
        base_url=chain[0][1] if chain else _LLM_BASE_URL,
        api_key=chain[0][3],
        default_headers=headers or None,
        dont_force_structured_output=True,
        add_schema_to_system_prompt=True,
        max_completion_tokens=4096,
    )


# ── Core browser run ─────────────────────────────────────────────────────────

async def _run_once(
    instruction: str,
    timeout_seconds: int,
    max_steps: int,
    llm_chain: list[tuple[str, str, str, str | None]],
    headers: dict[str, str] | None = None,
    sensitive_data: dict[str, str] | None = None,
    extend_system_message: str | None = None,
    keep_on_2fa: bool = False,
) -> dict:
    from browser_use import Agent
    from browser_use.browser import BrowserProfile, BrowserSession

    if keep_on_2fa:
        class _KeepSessionAgent(Agent):
            """Keeps the browser session (and its event bus) alive after
            Agent.run() so the 2FA continuation can reuse the same tab."""
            async def close(self):  # noqa: D401
                return

        agent_cls = _KeepSessionAgent
    else:
        agent_cls = Agent

    profile = BrowserProfile(
        headless=True,
        args=_STEALTH_ARGS,
        # A credential login may stop at a 2FA page; keep the browser alive so
        # the session can be resumed after the email code is fetched.
        keep_alive=bool(keep_on_2fa),
        # No executable_path — let playwright auto-detect the installed Chromium
    )
    session = BrowserSession(
        browser_profile=profile,
        proxy={"server": _SOCKS5_PROXY} if _SOCKS5_PROXY else None,
    )
    llm = _build_llm(llm_chain, headers=headers)

    agent = agent_cls(
        task=instruction,
        llm=llm,
        browser_session=session,
        max_actions_per_step=5,
        sensitive_data=sensitive_data,
        extend_system_message=extend_system_message,
    )

    kept = False
    try:
        try:
            history = await asyncio.wait_for(
                agent.run(max_steps=max_steps),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            if keep_on_2fa:
                ok, page = await _find_2fa_page(session)
                if ok:
                    send = await _trigger_email_2fa(page)
                    cid = _store_pending_2fa(
                        session, page, instruction, llm_chain, headers,
                        max_steps, timeout_seconds,
                    )
                    kept = True
                    return {
                        "success": False, "needs_2fa": True,
                        "continuation_id": cid, "email_send": send,
                        "message": "Two-factor verification required; email code requested.",
                    }
            raise
        if keep_on_2fa:
            ok, page = await _find_2fa_page(session)
            if ok:
                send = await _trigger_email_2fa(page)
                cid = _store_pending_2fa(
                    session, page, instruction, llm_chain, headers,
                    max_steps, timeout_seconds,
                )
                kept = True
                return {
                    "success": False, "needs_2fa": True,
                    "continuation_id": cid, "email_send": send,
                    "message": "Two-factor verification required; email code requested.",
                }
        final = history.final_result()
        return {
            "success": bool(final),
            "result": final,
            "steps_taken": len(history.history),
        }
    finally:
        if not kept:
            try:
                await session.kill()
            except Exception:
                pass


# ── Request handler ───────────────────────────────────────────────────────────

async def run_handler(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    instruction = body.get("instruction")
    if not instruction:
        return JSONResponse({"error": "instruction required"}, status_code=400)

    session_id      = body.get("session_id") or uuid.uuid4().hex[:12]
    timeout_seconds = int(body.get("timeout_seconds", 120))
    max_steps       = int(body.get("max_steps", 20))
    twofa_method    = str(body.get("twofa_method") or "email").strip().lower()
    if twofa_method not in ("email", "phone"):
        twofa_method = "email"

    # Optional saved credential. The password is fetched here, goes into
    # browser-use's sensitive_data map, and is never returned to the caller
    # or exposed to the LLM (which only sees <secret>...</secret> markers).
    credential = body.get("credential") or None
    sensitive_data: dict[str, str] | None = None
    extend_msg: str | None = None
    cred_meta: dict | None = None
    if credential:
        cred_user = str(credential.get("user_id") or body.get("user_id") or "").strip()
        cred_domain = credential.get("domain")
        cred_origin = credential.get("origin")
        if not cred_user or not (cred_domain or cred_origin):
            return JSONResponse(
                {"error": "credential requires user_id and domain/origin"},
                status_code=400,
            )
        try:
            cred = await asyncio.to_thread(
                _vault_get_credential, cred_user, cred_domain, cred_origin
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("credential lookup failed: %s", exc)
            return JSONResponse(
                {"error": f"credential lookup failed: {exc}"}, status_code=500
            )
        if not cred.get("ok"):
            return JSONResponse(
                {"error": "saved credential not found",
                 "detail": cred.get("error")},
                status_code=404,
            )
        resolved_domain = cred.get("domain") or cred_domain
        cred_domain = resolved_domain
        cred_username = cred.get("username") or str(credential.get("username") or "")
        cred_password = cred.get("password") or ""
        sensitive_data = {
            "site_username": cred_username,
            "site_password": cred_password,
        }
        extend_msg = (
            f"A saved credential for {resolved_domain} is available. "
            "When a login form asks for an email address or username, type the "
            "literal placeholder <secret>site_username</secret>; for the password, "
            "type <secret>site_password</secret>. The browser framework substitutes "
            "the real values; you never see them. Do not print, repeat, or ask for "
            "the actual credential. "
            "If a two-factor verification page appears, STOP immediately. Do NOT "
            "choose a method and do NOT enter a code; the system will request the "
            "email code and resume automatically."
        )
        cred_meta = {
            "user_id": cred_user,
            "domain": resolved_domain,
            "request_id": cred.get("request_id"),
        }
        logger.info("credential loaded domain=%s user=%s", resolved_domain, cred_user)

    # LLM config: prefer caller-provided override (body or
    # SMART_BROWSER_LLM_API_KEY); otherwise rotate through the same key chain
    # Hermes uses (opencode-go keys, then OpenRouter fallback).
    base_url = body.get("llm_base_url") or _LLM_BASE_URL
    api_key  = body.get("llm_api_key") or os.environ.get("SMART_BROWSER_LLM_API_KEY", "")
    model    = body.get("llm_model")    or _LLM_MODEL

    identity_headers = {
        "X-Hermes-Client": "smart-browser",
        "X-Hermes-Platform": str(body.get("platform") or "browser"),
        "X-Hermes-Session-Id": str(session_id),
    }
    if body.get("user_id"):
        identity_headers["X-Hermes-User-Id"] = str(body["user_id"])
        identity_headers["X-Hermes-User-Label"] = str(
            body.get("user_label") or body["user_id"]
        )

    chain = _key_chain_with_override(base_url, api_key, model)
    if not chain:
        return JSONResponse(
            {"error": "no LLM key configured: set OPENCODE_GO_API_KEY / "
                      "OPENCODE_API_KEY / OPENROUTER_API_KEY (or "
                      "SMART_BROWSER_LLM_API_KEY) or pass llm_api_key in request"},
            status_code=500,
        )

    # LibreView's React country/2FA pickers are unreliable through the LLM
    # agent, so use the deterministic DOM path for this known site.
    if credential and cred_domain and (
        cred_domain == "libreview.com" or cred_domain.endswith(".libreview.com")
    ):
        result = await _libreview_credential_login(
            cred_user, cred_domain, cred_username, cred_password,
            instruction, timeout_seconds, max_steps, chain, identity_headers,
            twofa_method,
        )
        return JSONResponse(result)

    logger.info("session=%s instruction=%r", session_id, instruction[:120])

    last_error = None
    attempts = 0
    # Rotation happens INSIDE the LLM wrapper (see _build_llm): browser_use's
    # Agent swallows LLM errors, so the outer loop only handles timeouts and
    # other run-level failures, retrying the same instruction with the full
    # key chain each time.
    for attempt in range(1, _MAX_RETRIES + 1):
        attempts = attempt
        try:
            logger.info("attempt=%d chain=%s", attempt, [c[0] for c in chain])
            if _RUN_SEM.locked():
                logger.info("run queued: %d concurrent sessions already active",
                            _MAX_CONCURRENT)
            async with _RUN_SEM:
                outcome = await _run_once(
                instruction, timeout_seconds, max_steps, chain,
                headers=identity_headers,
                sensitive_data=sensitive_data,
                extend_system_message=extend_msg,
                keep_on_2fa=bool(credential),
            )
            if outcome.get("needs_2fa"):
                outcome["email_hint"] = cred_username if credential else None
                if credential and cred_username and "@" in cred_username:
                    local = cred_username.split("@", 1)[0].strip().lower()
                    outcome["gmail_service_hint"] = "google-" + re.sub(
                        r"[^a-z0-9-]+", "-", local
                    ).strip("-")
                if cred_meta:
                    await asyncio.to_thread(
                        _vault_touch, cred_meta["user_id"], cred_meta["domain"],
                        cred_meta["request_id"], "2fa",
                    )
                return JSONResponse(outcome)
            outcome["attempts"] = attempts
            outcome["key"]      = ", ".join(c[0] for c in chain)
            outcome["error"]    = None
            if cred_meta:
                await asyncio.to_thread(
                    _vault_touch, cred_meta["user_id"], cred_meta["domain"],
                    cred_meta["request_id"],
                    "ok" if outcome.get("success") else "unknown",
                )
            logger.info("done attempt=%d success=%s", attempts, outcome["success"])
            return JSONResponse(outcome)

        except asyncio.TimeoutError:
            last_error = f"Timeout after {timeout_seconds}s (attempt {attempts})"
            logger.warning("timeout attempt=%d", attempts)
            if cred_meta:
                await asyncio.to_thread(
                    _vault_touch, cred_meta["user_id"], cred_meta["domain"],
                    cred_meta["request_id"], "timeout",
                )

        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("error attempt=%d: %s", attempts, last_error)
            if cred_meta:
                await asyncio.to_thread(
                    _vault_touch, cred_meta["user_id"], cred_meta["domain"],
                    cred_meta["request_id"], "error",
                )

    return JSONResponse({
        "success":    False,
        "result":     None,
        "steps_taken": 0,
        "attempts":   attempts,
        "error":      last_error,
    })


async def resume_handler(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    cid = str(body.get("continuation_id") or "").strip()
    code = str(body.get("twofa_code") or body.get("code") or "").strip()
    if not cid or not code:
        return JSONResponse(
            {"error": "continuation_id and twofa_code required"}, status_code=400
        )
    pending = _PENDING_2FA.pop(cid, None)
    if not pending:
        return JSONResponse(
            {"error": "unknown or expired 2FA continuation"}, status_code=404
        )
    if time.time() - pending.get("created", 0) > _PENDING_2FA_TTL:
        try:
            await pending["session"].kill()
        except Exception:
            pass
        return JSONResponse({"error": "2FA continuation expired"}, status_code=410)
    logger.info("resume 2fa continuation=%s", cid)
    result = await _resume_after_2fa(pending, code, body.get("instruction"))
    status = 200 if result.get("success") else 422
    return JSONResponse(result, status_code=status)


async def health_handler(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


# ── App ───────────────────────────────────────────────────────────────────────

@contextlib.asynccontextmanager
async def _lifespan(_app):
    task = asyncio.ensure_future(_pending_2fa_reaper())
    try:
        yield
    finally:
        task.cancel()


app = Starlette(routes=[
    Route("/run",    run_handler,    methods=["POST"]),
    Route("/resume", resume_handler, methods=["POST"]),
    Route("/health", health_handler, methods=["GET"]),
], lifespan=_lifespan)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9181, log_level="info")
