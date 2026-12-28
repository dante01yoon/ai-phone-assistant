"""Authenticated Web UI for AI Phone Assistant.

Security & correctness:
- Every page and API endpoint (except /login and /healthz) requires authentication via
  HMAC-signed session cookie (distinct random or configured UI_SESSION_SECRET) or Bearer UI_TOKEN.
- Fails closed (503) if neither UI_PASSWORD nor UI_TOKEN is configured.
- Sets Secure cookie flag when public_url is HTTPS and Cache-Control: no-store on private responses.
- Control API client is restricted to loopback with redirects and HTTP proxies disabled.
- Audio is served strictly by record ID (/call/<id>/audio) via DB lookup, opening only regular
  non-symlink files resolved inside spool_dir/{ai,done}.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import secrets as py_secrets
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import AppConfig, load_config
from .records import RecordsStore, build_records_store

CSS = """body{font:15px/1.5 -apple-system,system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{background:#1d2330;color:#fff;padding:12px 20px;display:flex;gap:20px;align-items:center}
header a{color:#cfd6e4;text-decoration:none}header b{color:#fff}main{max-width:960px;margin:0 auto;padding:20px}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:8px;overflow:hidden}
td,th{padding:10px 12px;border-bottom:1px solid #eceff3;text-align:left;vertical-align:top}th{background:#fafbfc;font-weight:600}
tr:hover td{background:#fafcff}a{color:#2459d6}.muted{color:#6b7385;font-size:13px}.card{background:#fff;border-radius:8px;padding:16px 20px;margin-bottom:16px}
pre{white-space:pre-wrap;font:14px/1.6 inherit;margin:0}.ok{color:#14833b}.bad{color:#c0362c}.tag{background:#eef2fb;border-radius:4px;padding:1px 6px;font-size:13px}
input,select{padding:8px 10px;border:1px solid #d5dae3;border-radius:6px}button{padding:8px 14px;border:0;border-radius:6px;background:#2459d6;color:#fff;cursor:pointer}
.spam td{color:#9aa1b0}textarea{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d5dae3;border-radius:6px;font:inherit}
.live{background:#fff4e5;border-radius:8px;padding:10px 16px;margin-bottom:16px}
.bubbles{display:flex;flex-direction:column;gap:8px;min-height:120px}
.b{max-width:80%;padding:8px 12px;border-radius:12px;white-space:pre-wrap}
.b.them{background:#eef0f4;align-self:flex-start}.b.ai{background:#dfe9ff;align-self:flex-end}
.b.owner{background:#fff1c2;align-self:flex-end;font-size:14px}.b.system{align-self:center;color:#6b7385;font-size:13px}
.row{display:flex;gap:8px;margin-top:12px}.row input{flex:1}
.red{background:#c0362c}.green{background:#14833b}
@media(max-width:600px){
 header{flex-wrap:wrap;gap:10px;padding:12px}main{padding:12px}
 input{max-width:100%;box-sizing:border-box}
 .calls{display:block}.calls tbody{display:block}.calls tr{display:grid;grid-template-columns:1fr;border-bottom:1px solid #eceff3}
 .calls tr:first-child{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
 .calls td{display:block;border:0;padding:6px 12px;overflow-wrap:anywhere}
 .calls td:nth-child(2){display:none}.calls td:first-child{font-size:13px;color:#6b7385;padding-top:12px}
 .calls td:last-child{padding-bottom:12px}
}"""

STATE_LABELS = {"dialing": "Dialing", "live": "Live (AI)", "takeover": "Owner took over", "ended": "Ended"}
SESSION_COOKIE = "phone_session"
SESSION_TTL_S = 86400 * 7


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class UIAuth:
    """Mandatory password/token authentication with distinct HMAC session signing key."""

    def __init__(self, password: str = "", token: str = "", session_secret: str = "") -> None:
        self.password = password
        self.token = token
        # Distinct random signing key when UI_SESSION_SECRET is not explicitly provided
        key_material = session_secret or (py_secrets.token_hex(32) if (password or token) else "")
        self._key = hashlib.sha256(f"phone-ui-session:{key_material}".encode()).digest() if key_material else b""

    @property
    def configured(self) -> bool:
        return bool(self.password or self.token)

    def verify_credential(self, value: str) -> bool:
        if not value:
            return False
        if self.password and hmac.compare_digest(value.encode("utf-8"), self.password.encode("utf-8")):
            return True
        if self.token and hmac.compare_digest(value.encode("utf-8"), self.token.encode("utf-8")):
            return True
        return False

    def verify_bearer(self, auth_header: str) -> bool:
        if not self.token:
            return False
        if not auth_header.lower().startswith("bearer "):
            return False
        given = auth_header[7:].strip()
        return hmac.compare_digest(given.encode("utf-8"), self.token.encode("utf-8"))

    def make_cookie(self, now: int | None = None) -> str:
        ts = str(int(now if now is not None else time.time()))
        sig = hmac.new(self._key, ts.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{ts}.{sig}"

    def verify_cookie(self, cookie_header: str, now: int | None = None) -> bool:
        if not cookie_header or not self._key:
            return False
        c = SimpleCookie()
        try:
            c.load(cookie_header)
        except Exception:
            return False
        morsel = c.get(SESSION_COOKIE)
        if not morsel:
            return False
        ts_str, _, sig = morsel.value.partition(".")
        if not ts_str.isdigit() or not sig:
            return False
        cur = int(now if now is not None else time.time())
        if abs(cur - int(ts_str)) > SESSION_TTL_S:
            return False
        want = hmac.new(self._key, ts_str.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, want)

    def is_authenticated(self, headers: Any) -> bool:
        if not self.configured:
            return False
        if self.verify_bearer(headers.get("Authorization", "")):
            return True
        return self.verify_cookie(headers.get("Cookie", ""))


def _open_pinned_recording(spool_dir: str | Path, recording_path: str | None) -> int | None:
    """Open recording_path via dir-fd-pinned O_NOFOLLOW + fstat(S_ISREG); caller must close fd."""
    if not recording_path or not re.fullmatch(r"[0-9A-Za-z._-]+\.wav", recording_path):
        return None
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    spool_fd: int | None = None
    try:
        spool_fd = os.open(spool_dir, dir_flags)
    except OSError:
        return None
    try:
        for sub in ("ai", "done"):
            sub_fd: int | None = None
            fd: int | None = None
            try:
                sub_fd = os.open(sub, dir_flags, dir_fd=spool_fd)
                fd = os.open(recording_path, file_flags, dir_fd=sub_fd)
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    return fd
                os.close(fd)
                fd = None
            except OSError:
                if fd is not None:
                    os.close(fd)
                continue
            finally:
                if sub_fd is not None:
                    os.close(sub_fd)
        return None
    finally:
        if spool_fd is not None:
            os.close(spool_fd)


def read_recording_bytes(spool_dir: str | Path, recording_path: str | None) -> bytes | None:
    """Open, validate (dir-fd + O_NOFOLLOW + regular file), and read a recording via ONE descriptor."""
    fd = _open_pinned_recording(spool_dir, recording_path)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read()


def has_recording_file(spool_dir: str | Path, recording_path: str | None) -> bool:
    """Return True if recording_path opens as a regular non-symlink file inside pinned spool_dir/{ai,done}."""
    fd = _open_pinned_recording(spool_dir, recording_path)
    if fd is None:
        return False
    os.close(fd)
    return True


class PhoneUIApp:
    """Holds config, records store, auth, and loopback-only agent control client."""

    def __init__(self, cfg: AppConfig, store: RecordsStore) -> None:
        self.cfg = cfg
        self.store = store
        self.auth = UIAuth(
            password=cfg.secrets.ui_password,
            token=cfg.secrets.ui_token,
            session_secret=cfg.secrets.ui_session_secret,
        )
        self.secure_cookies = cfg.ui.public_url.startswith("https://")

    def local_ts(self, ts: str | None) -> str:
        if not ts:
            return ""
        return datetime.fromisoformat(ts).astimezone(self.cfg.owner.tz).strftime("%m/%d %H:%M")

    def agent_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        headers = {"Content-Type": "application/json"}
        if self.cfg.secrets.control_api_token:
            headers["Authorization"] = f"Bearer {self.cfg.secrets.control_api_token}"
        req = urllib.request.Request(
            self.cfg.agent.control_url + path,
            method=method,
            headers=headers,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
        )
        try:
            with _LOOPBACK_OPENER.open(req, timeout=15) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.load(exc)
            except Exception:
                return exc.code, {"error": f"HTTP {exc.code}"}
        except OSError:
            return 503, {"error": "Phone agent is unreachable."}

    def page(self, title: str, body: str, *, show_nav: bool = True) -> str:
        nav = (
            '<header><b>AI Phone Assistant</b>'
            '<a href="/">Calls</a><a href="/dial">Dial</a><a href="/live">Live</a>'
            '<a href="/status">Status</a>'
            '<form method=post action="/logout" style="margin-left:auto"><button type=submit>Logout</button></form>'
            "</header>"
            if show_nav
            else "<header><b>AI Phone Assistant</b></header>"
        )
        return (
            f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style>{nav}<main>{body}</main>"
        )

    def login_page(self, error: str = "") -> str:
        err_html = f"<p class=bad>{html.escape(error)}</p>" if error else ""
        body = (
            "<h2>Sign in</h2><div class=card>"
            f"{err_html}"
            '<form method=post action="/login">'
            '<p><label>Password or Token<br><input type=password name=credential autofocus required style="width:100%;box-sizing:border-box"></label></p>'
            "<button type=submit>Sign in</button></form></div>"
        )
        return self.page("Sign in", body, show_nav=False)

    def live_banner(self) -> str:
        code, res = self.agent_request("GET", "/calls")
        active = [c for c in res.get("calls", []) if c["state"] != "ended"] if code == 200 else []
        return "".join(
            f"<div class=live>{STATE_LABELS.get(c['state'], c['state'])} | "
            f"{'Outbound (' + c.get('out_mode', 'task') + ')' if c['mode'] == 'out' else 'Inbound'} | "
            f"{html.escape(c['name'] or c['number'] or 'unknown')} | "
            f"<a href='/live/{c['uuid']}'>Open live view</a></div>"
            for c in active
        )

    def calls_page(self, q: str) -> str:
        found = self.store.search_calls(query=q or None, limit=50)["calls"]
        rows = []
        for c in found:
            summary_txt = c.get("summary") or ""
            spam = summary_txt.lower().startswith("spam") or summary_txt.startswith("스팸")
            who = html.escape(c.get("contact") or c.get("phone") or "Unknown")
            rows.append(
                f"<tr class='{'spam' if spam else ''}'>"
                f"<td>{self.local_ts(c.get('at'))}</td>"
                f"<td><span class=tag>{html.escape(c.get('source') or '')}</span></td>"
                f"<td><a href='/call/{c['id']}'>{who}</a><div class=muted>{html.escape(c.get('phone') or '')}</div></td>"
                f"<td>{html.escape(summary_txt or (c.get('preview') or '')[:120])}</td></tr>"
            )
        form = f"<form><input name=q value='{html.escape(q)}' placeholder='Search name, transcript, number'> <button>Search</button></form><br>"
        table = (
            f'<table class="calls"><tr><th>Time ({html.escape(self.cfg.owner.timezone)})</th><th>Source</th><th>Contact</th><th>Summary</th></tr>'
            + "".join(rows)
            + "</table>"
        )
        return self.page("Calls", self.live_banner() + form + (table if rows else "<p class=muted>No calls yet.</p>"))

    def call_page(self, cid: int) -> str:
        c = self.store.get_call(cid)
        has_rec = has_recording_file(self.cfg.storage.spool_dir, c.get("recording_path"))
        audio = (
            f"<audio controls preload=none src='/call/{cid}/audio' style='width:100%'></audio>"
            if has_rec
            else "<span class=muted>No recording stored</span>"
        )
        meta = (
            f"{self.local_ts(c.get('started_at') or c.get('created_at'))} | "
            f"{html.escape(c.get('source') or '')} | {html.escape(c.get('outcome') or '')} | "
            f"{html.escape(c.get('phone') or '')} | {c.get('duration_s') or '?'}s"
        )
        parts = [
            f"<h2>{html.escape(c.get('contact') or c.get('phone') or 'Call')} <span class=muted>#{cid}</span></h2>",
            f"<p class=muted>{meta}</p>",
            f"<div class=card>{audio}</div>",
            f"<div class=card><b>Summary</b><pre>{html.escape(c.get('summary') or 'None')}</pre></div>",
            f"<div class=card><b>Action Items</b><pre>{html.escape(c.get('action_items') or 'None')}</pre></div>",
            f"<div class=card><b>Transcript</b><pre>{html.escape(c.get('transcript') or '')}</pre></div>",
        ]
        if c.get("transcript_corrected"):
            parts.append(
                f"<div class=card><b>Corrected Transcript</b><pre>{html.escape(c['transcript_corrected'])}</pre></div>"
            )
        return self.page(f"Call #{cid}", "".join(parts))

    def dial_page(self) -> str:
        owner = html.escape(self.cfg.owner.name)
        did = html.escape(self.cfg.telephony.us_did or "(unset)")
        body = f"""<h2>Place Outbound Call</h2><div class=card>
<p><b>Number</b><br><input id=number placeholder="+15550100123 or test-ivr" style="width:100%;box-sizing:border-box"></p>
<p><b>Mode</b><br><select id=out_mode>
<option value=hold_for_me>Hold for me (silent IVR/hold, transfer when human answers)</option>
<option value=task>Task (AI speaks on behalf of {owner})</option>
</select></p>
<p><b>Recipient name</b> <span class=muted>(optional)</span><br><input id=name placeholder="Acme Support" style="width:100%;box-sizing:border-box"></p>
<p><b>Task / Department to reach</b><br><textarea id=task rows=4 placeholder="Reach billing support and transfer me when a live agent answers."></textarea></p>
<p><b>Language</b> <select id=lang><option value="">Auto</option><option value=en>English</option><option value=ko>Korean</option></select></p>
<button id=go>Dial</button> <span id=err class=bad></span>
<p class=muted>Outbound Caller ID is your Twilio DID ({did}). Emergency/N11 numbers are blocked. The AI always discloses it is an AI assistant and will never authorize payments or share card/SSN details.</p></div>
<script>
document.getElementById('go').onclick = async () => {{
  const v = id => document.getElementById(id).value;
  const r = await fetch('/api/dial', {{method:'POST', headers:{{'Content-Type':'application/json','X-Phone':'1'}},
    body: JSON.stringify({{number:v('number'), name:v('name'), task:v('task'), lang:v('lang'), out_mode:v('out_mode')}})}});
  const j = await r.json();
  if(!r.ok) {{ document.getElementById('err').textContent = j.error || r.status; return; }}
  location.href = '/live/' + j.uuid;
}};
</script>"""
        return self.page("Dial", body)

    def live_list_page(self) -> str:
        code, res = self.agent_request("GET", "/calls")
        if code != 200:
            return self.page("Live", f"<p class=bad>{html.escape(res.get('error', ''))}</p>")
        rows = "".join(
            f"<tr><td>{datetime.fromtimestamp(c['started'], self.cfg.owner.tz).strftime('%m/%d %H:%M')}</td>"
            f"<td>{STATE_LABELS.get(c['state'], c['state'])}</td>"
            f"<td>{'Outbound (' + c.get('out_mode', 'task') + ')' if c['mode'] == 'out' else 'Inbound'}</td>"
            f"<td><a href='/live/{c['uuid']}'>{html.escape(c['name'] or c['number'] or 'unknown')}</a>"
            f"<div class=muted>{html.escape(c['task'][:80])}</div></td></tr>"
            for c in res.get("calls", [])
        )
        return self.page(
            "Live",
            "<h2>Recent AI Calls</h2><table><tr><th>Time</th><th>State</th><th>Mode</th><th>Party</th></tr>"
            + (rows or "<tr><td colspan=4 class=muted>No active or recent calls.</td></tr>")
            + "</table>",
        )

    def live_page(self, cid: str) -> str:
        body = f"""<h2 id=title>Call</h2><p class=muted id=meta></p>
<div class=card><div class=bubbles id=lines><span class=muted id=empty>Waiting for audio...</span></div></div>
<div class=card>
<div class=row><input id=msg placeholder="Private instruction to AI (other party cannot hear)"><button id=send>Send</button></div>
<div class=row><button class=green id=take>Take over</button><button class=red id=hang>Hang up</button></div>
<span id=err class=bad></span></div>
<script>
const U = '/api/live/{cid}';
const el = id => document.getElementById(id);
async function api(path, body){{
  const r = await fetch(path, {{method:'POST', headers:{{'Content-Type':'application/json','X-Phone':'1'}}, body: JSON.stringify(body||{{}})}});
  const j = await r.json(); if(!r.ok) throw new Error(j.error||r.status); return j;
}}
async function tick(){{
  try {{
    const r = await fetch(U); const c = await r.json();
    if(!r.ok){{ el('err').textContent = c.error; return setTimeout(tick, 3000); }}
    el('title').textContent = (c.mode === 'out' ? 'Outbound (' + (c.out_mode||'task') + ') | ' : 'Inbound | ') + (c.name || c.number || 'unknown');
    el('meta').textContent = c.state + (c.task ? ' | ' + c.task : '');
    const box = el('lines'); box.innerHTML = '';
    (c.lines || []).forEach(([s, t]) => {{
      const d = document.createElement('div'); d.className = 'b ' + s; d.textContent = t; box.appendChild(d);
    }});
    const on = c.state === 'live';
    ['msg','send','take'].forEach(i => el(i).disabled = !on);
    el('hang').disabled = c.state === 'ended' || c.state === 'takeover';
    if(c.state === 'ended' && c.record_id) return;
    setTimeout(tick, c.state === 'ended' ? 3000 : 700);
  }} catch(e) {{ el('err').textContent = 'Disconnected; retrying...'; setTimeout(tick, 3000); }}
}}
async function act(a, body){{ el('err').textContent=''; try {{ await api(U + '/' + a, body); }} catch(e) {{ el('err').textContent = e.message; }} }}
el('send').onclick = () => {{ const t = el('msg').value.trim(); if(t){{ act('say', {{text:t}}); el('msg').value=''; }} }};
el('take').onclick = () => act('takeover');
el('hang').onclick = () => confirm('Hang up this call?') && act('hangup');
tick();
</script>"""
        return self.page("Live Call", body)

    def status_page(self) -> str:
        did = html.escape(self.cfg.telephony.us_did or "(unset)")
        sp = self.cfg.telephony.softphone
        rec_state = "Enabled (starts after disclosure)" if self.cfg.storage.recording_enabled else "Disabled (default)"
        lrn_state = "Enabled (owner approval required for rules)" if self.cfg.learner.enabled else "Disabled (default)"
        body = f"""<h2>Status & Settings</h2><div class=card><table>
<tr><td>Owner</td><td>{html.escape(self.cfg.owner.name)}</td></tr>
<tr><td>Twilio DID</td><td><code>{did}</code></td></tr>
<tr><td>Call Recording</td><td>{rec_state}</td></tr>
<tr><td>Self-Learning</td><td>{lrn_state}</td></tr>
<tr><td>Records Backend</td><td><code>{html.escape(self.cfg.records.backend)}</code></td></tr>
<tr><td>Softphone Endpoint</td><td><code>{html.escape(sp.username)}@{html.escape(sp.public_domain)}</code> (password in <code>.env</code>)</td></tr>
</table></div>"""
        return self.page("Status", body)


def make_ui_handler(app: PhoneUIApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(
            self,
            code: int,
            body: str | bytes,
            ctype: str = "text/html; charset=utf-8",
            extra: list[tuple[str, str]] | None = None,
            *,
            private: bool = True,
        ) -> None:
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if private:
                self.send_header("Cache-Control", "no-store")
            for k, v in (extra or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _require_auth(self, api: bool = False) -> bool:
            if not app.auth.configured:
                msg = (
                    '{"error": "UI authentication not configured"}'
                    if api
                    else app.page("Auth required", "<p class=bad>Set UI_PASSWORD or UI_TOKEN in .env.</p>", show_nav=False)
                )
                self._send(503, msg, "application/json" if api else "text/html; charset=utf-8")
                return False
            if app.auth.is_authenticated(self.headers):
                return True
            if api:
                self._send(401, '{"error": "unauthorized"}', "application/json", [("WWW-Authenticate", "Bearer")])
            else:
                self._send(302, "", extra=[("Location", "/login")])
            return False

        def do_GET(self) -> None:
            u = urllib.parse.urlparse(self.path)
            if u.path == "/healthz":
                return self._send(200, '{"ok": true}', "application/json", private=False)
            if u.path == "/login":
                return self._send(200, app.login_page())
            is_api = u.path.startswith("/api/")
            if not self._require_auth(api=is_api):
                return
            try:
                if u.path == "/":
                    q = urllib.parse.parse_qs(u.query).get("q", [""])[0].strip()
                    return self._send(200, app.calls_page(q))
                if m := re.fullmatch(r"/call/(\d+)", u.path):
                    return self._send(200, app.call_page(int(m.group(1))))
                if m := re.fullmatch(r"/call/(\d+)/audio", u.path):
                    rec_row = app.store.get_call(int(m.group(1)))
                    data = read_recording_bytes(app.cfg.storage.spool_dir, rec_row.get("recording_path"))
                    if data is not None:
                        return self._send(200, data, "audio/wav")
                    return self._send(404, app.page("Not found", "<p>Recording not found.</p>"))
                if u.path == "/status":
                    return self._send(200, app.status_page())
                if u.path == "/dial":
                    return self._send(200, app.dial_page())
                if u.path == "/live":
                    return self._send(200, app.live_list_page())
                if m := re.fullmatch(r"/live/([0-9a-f-]{36})", u.path):
                    return self._send(200, app.live_page(m.group(1)))
                if m := re.fullmatch(r"/api/live/([0-9a-f-]{36})", u.path):
                    code, res = app.agent_request("GET", f"/calls/{m.group(1)}")
                    return self._send(code, json.dumps(res, ensure_ascii=False), "application/json")
                self._send(404, app.page("Not found", "<p>Page not found.</p>"))
            except KeyError:
                self._send(404, app.page("Not found", "<p>Record not found.</p>"))
            except Exception:
                self._send(500, app.page("Error", "<p class=bad>Internal server error.</p>"))

        def do_POST(self) -> None:
            u = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""

            if u == "/login":
                if not app.auth.configured:
                    return self._send(503, app.login_page("UI_PASSWORD or UI_TOKEN must be configured in .env."))
                form = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"))
                cred = (form.get("credential") or [""])[0]
                if app.auth.verify_credential(cred):
                    sec = "; Secure" if app.secure_cookies else ""
                    cookie = f"{SESSION_COOKIE}={app.auth.make_cookie()}; Path=/; HttpOnly; SameSite=Lax{sec}"
                    return self._send(302, "", extra=[("Set-Cookie", cookie), ("Location", "/")])
                return self._send(401, app.login_page("Invalid credentials."))

            if u == "/logout":
                sec = "; Secure" if app.secure_cookies else ""
                cookie = f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{sec}"
                return self._send(302, "", extra=[("Set-Cookie", cookie), ("Location", "/login")])

            if not self._require_auth(api=True):
                return
            if self.headers.get("X-Phone") != "1" and not app.auth.verify_bearer(self.headers.get("Authorization", "")):
                return self._send(403, '{"error": "missing X-Phone header"}', "application/json")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._send(400, '{"error": "bad json"}', "application/json")

            if u == "/api/dial":
                code, res = app.agent_request("POST", "/dial", body)
            elif m := re.fullmatch(r"/api/live/([0-9a-f-]{36})/(say|takeover|hangup)", u):
                code, res = app.agent_request("POST", f"/calls/{m.group(1)}/{m.group(2)}", body)
            else:
                code, res = 404, {"error": "not found"}
            self._send(code, json.dumps(res, ensure_ascii=False), "application/json")

        def log_message(self, *args: object) -> None:
            pass

    return Handler


def run_ui(cfg: AppConfig) -> None:
    store = build_records_store(cfg)
    app = PhoneUIApp(cfg, store)
    if not app.auth.configured:
        raise RuntimeError("Refusing to start UI without authentication: set UI_PASSWORD or UI_TOKEN in .env")
    srv = ThreadingHTTPServer((cfg.ui.bind_host, cfg.ui.port), make_ui_handler(app))
    print(f"phone ui listening on http://{cfg.ui.bind_host}:{cfg.ui.port}", flush=True)
    srv.serve_forever()


def cli_main() -> None:
    cfg = load_config()
    run_ui(cfg)


if __name__ == "__main__":
    cli_main()
