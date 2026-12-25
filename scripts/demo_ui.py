#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["PyYAML>=6.0,<7"]
# ///
"""Run the real web UI locally with fictional demo calls (no Asterisk, Twilio or Gemini needed).

    uv run scripts/demo_ui.py                 # then open http://127.0.0.1:8790 (password: demo)
    uv run scripts/demo_ui.py --export site   # write the same pages as a static site instead

A stand-in for the phone agent's loopback control API serves one scripted live call, so the
Live view, private instructions, take-over and hang-up buttons can be tried end to end.
Every Dial replays that call from the start. All names and numbers are fictional (555-01xx range).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from phone_assistant.config import AppConfig, load_config  # noqa: E402
from phone_assistant.records import SQLiteRecordsStore  # noqa: E402
from phone_assistant.safety import hold_for_me_handoff_line  # noqa: E402
from phone_assistant.ui import PhoneUIApp, run_ui  # noqa: E402

REPO_URL = "https://github.com/dante01yoon/ai-phone-assistant"
AGENT_PORT = 9193
LIVE_UUID = "6f1c2a90-3b7e-4d1a-9c55-0a7e2b4c8d11"

DIALING_S = 2.0
BRIDGED_S = 23.0
# (seconds after Dial, speaker, text). The 14-minute hold is compressed to a few seconds.
LIVE_SCRIPT = [
    (0.0, "system", "Scripted demo: no call is placed and the hold is shortened."),
    (2.0, "them", "Thank you for calling Northwind Utilities. For billing, press 2."),
    (5.0, "system", "DTMF queued: 2"),
    (7.0, "them", "Please hold. Your estimated wait time is 14 minutes."),
    (15.0, "them", "Hi, this is Maria in billing. How can I help?"),
    (17.0, "system", "Ring requested for Alex Rivera (representative answered)"),
    (18.0, "ai", hold_for_me_handoff_line("Alex Rivera", recording_enabled=False)),
    (BRIDGED_S, "system", "Alex Rivera bridged (bridge SUCCESS)."),
]

DEMO_CALLS = [
    {
        "minutes_ago": 18,
        "source": "ai",
        "direction": "in",
        "phone": "+15550100188",
        "contact": "Dr. Kim's Dental Office",
        "duration_s": 74,
        "outcome": "message",
        "summary": "Appointment reminder: cleaning moved to Tue 3:30 PM; call back to confirm.",
        "action_items": "- Confirm Tue 3:30 PM cleaning (555-0188)",
        "transcript": (
            "AI: Hi, this is Alex Rivera's AI assistant. This call may be recorded. How can I help?\n"
            "Caller: Hi, this is Dr. Kim's office. We need to move Alex's cleaning to Tuesday at 3:30.\n"
            "AI: Got it - Tuesday at 3:30 PM. Should Alex call back to confirm?\n"
            "Caller: Yes please, at 555-0188.\n"
            "AI: I'll pass that along. Thank you!"
        ),
    },
    {
        "minutes_ago": 95,
        "source": "ai",
        "direction": "out",
        "phone": "+15550100142",
        "contact": "Northwind Utilities (hold for me)",
        "duration_s": 1043,
        "outcome": "transfer",
        "summary": "Navigated IVR (billing = 2), waited 16 min on hold, handed off to a live agent.",
        "action_items": "- Ask for the late-fee credit reference number",
        "transcript": (
            "IVR: For billing, press 2.\n[DTMF 2]\n[hold 16m 03s - AI silent]\n"
            "Agent: Hi, this is Maria in billing.\n"
            "AI: Hi Maria, I'm an AI assistant calling for Alex Rivera. Connecting Alex now.\n[transferred to owner]"
        ),
    },
    {
        "minutes_ago": 240,
        "source": "ai",
        "direction": "in",
        "phone": "+15550100117",
        "contact": "Unknown",
        "duration_s": 21,
        "outcome": "spam",
        "summary": "Spam - extended car warranty offer. Hung up politely.",
        "action_items": "",
        "transcript": "Caller: We've been trying to reach you about your car's extended warranty...\nAI: Thanks, we're not interested. Goodbye.",
    },
    {
        "minutes_ago": 60 * 26,
        "source": "ai",
        "direction": "in",
        "phone": "+15550100163",
        "contact": "Jordan (VIP)",
        "duration_s": 312,
        "outcome": "transfer",
        "summary": "VIP caller - transferred to owner immediately.",
        "action_items": "",
        "transcript": "AI: Hi Jordan, connecting you to Alex now.\n[transferred to owner]",
    },
    {
        "minutes_ago": 60 * 30,
        "source": "ai",
        "direction": "in",
        "phone": "+15550100121",
        "contact": "서울 부동산 (Seoul Realty)",
        "duration_s": 96,
        "outcome": "message",
        "summary": "한국어 통화: 계약서 사본을 이메일로 보냈다고 전해 달라고 함.",
        "action_items": "- 이메일로 받은 계약서 사본 확인",
        "transcript": (
            "AI: 안녕하세요, Alex Rivera의 AI 비서입니다. 무엇을 도와드릴까요?\n"
            "발신자: 서울 부동산입니다. 계약서 사본을 이메일로 보냈다고 전해 주세요.\n"
            "AI: 네, 계약서 사본을 이메일로 보내셨다고 전해 드리겠습니다."
        ),
    },
]


class FakeAgent:
    """Mimics the loopback control API of phone-agent for one scripted live call."""

    def __init__(self) -> None:
        self.restart()
        self.t0 = None

    def restart(self) -> None:
        self.t0: float | None = time.time()
        self.stopped: tuple[float, str] | None = None  # (elapsed, final state) once the visitor takes over or hangs up
        self.extra: list[tuple[float, str, str]] = []

    def elapsed(self) -> float:
        return 0.0 if self.t0 is None else time.time() - self.t0

    def watch(self) -> dict:
        """The Live view opened: start the script on first view so nobody arrives after it ended."""
        if self.t0 is None:
            self.restart()
        return self.call()

    def act(self, action: str, text: str = "") -> None:
        at = self.elapsed()
        if action == "say":
            self.extra.append((at, "owner", text))
        elif action == "takeover":
            self.stopped = (at, "takeover")
            self.extra.append((at, "system", "Alex Rivera bridged (bridge SUCCESS)."))
        else:
            self.stopped = (at, "ended")
            self.extra.append((at, "system", "Hangup confirmed via AMI."))

    def call(self) -> dict:
        at = self.elapsed()
        if self.stopped:
            at, state = self.stopped
        else:
            state = "dialing" if self.t0 and at < DIALING_S else "takeover" if at >= BRIDGED_S else "live"
        shown = [x for x in LIVE_SCRIPT if x[0] <= at] + self.extra
        return {
            "uuid": LIVE_UUID,
            "mode": "out",
            "out_mode": "hold_for_me",
            "state": state,
            "name": "Northwind Utilities",
            "number": "+15550100142",
            "task": "Reach billing about a late fee; transfer me when a person answers.",
            "started": self.t0 or time.time(),
            "lines": [[who, text] for _, who, text in sorted(shown, key=lambda x: x[0])],
        }


def serve_fake_agent(agent: FakeAgent) -> None:
    class H(BaseHTTPRequestHandler):
        def _json(self, code: int, obj: dict) -> None:
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self) -> None:
            if self.path == "/calls":
                return self._json(200, {"calls": [agent.call()]})
            if self.path == f"/calls/{LIVE_UUID}":
                return self._json(200, agent.watch())
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/dial":
                agent.restart()
                return self._json(200, {"uuid": LIVE_UUID})
            m = re.fullmatch(rf"/calls/{LIVE_UUID}/(say|takeover|hangup)", self.path)
            if not m:
                return self._json(404, {"error": "not found"})
            agent.act(m.group(1), str(body.get("text", "")))
            self._json(200, {"ok": True})

        def log_message(self, *a: object) -> None:
            pass

    ThreadingHTTPServer(("127.0.0.1", AGENT_PORT), H).serve_forever()


# Static site only: answers the UI's own /api calls in the browser with the same script.
STATIC_JS = """
const DEMO = __DEMO__;
const store = {get: () => JSON.parse(sessionStorage.demo || 'null'), set: s => { sessionStorage.demo = JSON.stringify(s); return s; }};
const fresh = () => store.set({t0: Date.now(), stopped: null, extra: []});
function demoCall() {
  const s = store.get() || fresh();
  let at = (Date.now() - s.t0) / 1000;
  let state = at < DEMO.dialing ? 'dialing' : at >= DEMO.bridged ? 'takeover' : 'live';
  if (s.stopped) [at, state] = s.stopped;
  const shown = DEMO.script.filter(x => x[0] <= at).concat(s.extra).sort((a, b) => a[0] - b[0]);
  return {...DEMO.call, state, lines: shown.map(x => [x[1], x[2]])};
}
window.fetch = async (path, opt) => {
  const body = opt && opt.body ? JSON.parse(opt.body) : {};
  const s = store.get(), at = s ? (Date.now() - s.t0) / 1000 : 0;
  if (path === '/api/dial') { fresh(); return Response.json({uuid: DEMO.call.uuid}); }
  if (path.endsWith('/say')) { s.extra.push([at, 'owner', body.text]); store.set(s); }
  else if (path.endsWith('/takeover')) { s.stopped = [at, 'takeover']; s.extra.push([at, 'system', 'Alex Rivera bridged (bridge SUCCESS).']); store.set(s); }
  else if (path.endsWith('/hangup')) { s.stopped = [at, 'ended']; s.extra.push([at, 'system', 'Hangup confirmed via AMI.']); store.set(s); }
  return Response.json(demoCall());
};
addEventListener('DOMContentLoaded', () => {
  const q = (new URLSearchParams(location.search).get('q') || '').trim(), box = document.querySelector('input[name=q]');
  if (!q || !box) return;
  box.value = q;
  document.querySelectorAll('td a[href*="call/"]').forEach(a => {
    const id = a.getAttribute('href').match(/call\\/(\\d+)/)[1];
    a.closest('tr').hidden = !DEMO.search[id].includes(q.toLowerCase());
  });
});
"""


def export_site(cfg: AppConfig, store: SQLiteRecordsStore, out: Path) -> None:
    """Write every demo page to `out` as static files with relative links (works under any base path)."""
    call = FakeAgent().call()
    app = PhoneUIApp(cfg, store)
    app.agent_request = lambda *a, **k: (200, {"calls": [call]})  # type: ignore[method-assign]
    ids = [c["id"] for c in store.search_calls(limit=50)["calls"]]
    demo = {
        "dialing": DIALING_S,
        "bridged": BRIDGED_S,
        "script": LIVE_SCRIPT,
        "call": call,
        "search": {i: " ".join(str(v) for v in store.get_call(i).values()).lower() for i in ids},
    }
    js = STATIC_JS.replace("__DEMO__", json.dumps(demo, ensure_ascii=False).replace("<", "\\u003c"))
    desc = "Try the AI Phone Assistant web UI in your browser: a scripted hold-for-me call with fictional data."
    head = (
        "<html lang=en>"
        f"<meta name=description content='{desc}'><meta property=og:title content='AI Phone Assistant demo'>"
        f"<meta property=og:description content='{desc}'>"
        f"<meta property=og:image content='{REPO_URL.replace('github.com', 'raw.githubusercontent.com')}/main/docs/assets/screenshots/05-live-call.png'>"
        f"<script>{js}</script>"
    )
    note = (
        "<div class=live><b>Browser demo.</b> The real UI on fictional data. No call is placed and nothing leaves "
        f"this page. <a href='/live/{LIVE_UUID}'>Watch the live call</a> or replay it from "
        f"<a href='/dial'>Dial</a>. <a href='{REPO_URL}'>Source on GitHub</a></div>"
    )
    pages = {
        "": app.calls_page(""),
        "dial": app.dial_page(),
        "live": app.live_list_page(),
        "status": app.status_page(),
        f"live/{LIVE_UUID}": app.live_page(LIVE_UUID),
    } | {f"call/{i}": app.call_page(i) for i in ids}
    for path, page in pages.items():
        up = "../" * len(path.split("/")) if path else "./"
        page = page.replace("<!doctype html>", "<!doctype html>" + head, 1).replace("<main>", "<main>" + note, 1)
        page = re.sub(r"<form method=post action=\"/logout\".*?</form>", "", page)
        page = re.sub(r"(href=['\"]|location\.href = ')/", rf"\g<1>{up}", page)
        (out / path).mkdir(parents=True, exist_ok=True)
        (out / path / "index.html").write_text(page, encoding="utf-8")
    print(f"wrote {len(pages)} pages to {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run or export the demo UI with fictional data")
    parser.add_argument("--export", type=Path, metavar="DIR", help="write a static copy of the demo to DIR and exit")
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="apa-demo-"))
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    raw["records"]["sqlite_path"] = str(work / "calls.db")
    raw["agent"]["control_url"] = f"http://127.0.0.1:{AGENT_PORT}"
    raw["ui"]["public_url"] = "http://127.0.0.1:8790"
    for k in ("spool_dir", "outgoing_dir"):
        raw["storage"][k] = str(work / k)
        (work / k).mkdir()
    raw["storage"]["learn_path"] = str(work / "learned.json")
    (work / "config.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    env = {
        "UI_PASSWORD": "demo",
        "UI_SESSION_SECRET": "demo-session-secret-0123456789abcdef",
        "CONTROL_API_TOKEN": "demo-control-token-0123456789",
        "AMI_SECRET": "demo-ami-secret-0123456789",
        "SOFTPHONE_PASSWORD": "demo-softphone-0123456789",
        "GCP_PROJECT": "demo-project",
    }
    cfg = load_config(work / "config.yaml", env=env)

    store = SQLiteRecordsStore(work / "calls.db")
    store.init_schema()
    now = datetime.now(UTC)
    for c in reversed(DEMO_CALLS):
        at = (now - timedelta(minutes=c["minutes_ago"])).isoformat()
        store.save_call({k: v for k, v in c.items() if k != "minutes_ago"} | {"started_at": at, "created_at": at})

    if args.export:
        return export_site(cfg, store, args.export)
    threading.Thread(target=serve_fake_agent, args=(FakeAgent(),), daemon=True).start()
    print(f"Demo data in {work}\nOpen {cfg.ui.public_url} and sign in with password: {env['UI_PASSWORD']}  (Ctrl+C to stop)", flush=True)
    try:
        run_ui(cfg)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
