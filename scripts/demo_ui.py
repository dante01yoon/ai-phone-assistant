#!/usr/bin/env python3
"""Run the real web UI locally with fictional demo calls (no Asterisk, Twilio or Gemini needed).

    PYTHONPATH=src python scripts/demo_ui.py        # then open http://127.0.0.1:8790 (password: demo)

A stand-in for the phone agent's loopback control API serves one scripted live call, so the
Live view, private instructions, take-over and hang-up buttons can be tried end to end.
All names and numbers are fictional (555-01xx range).
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from phone_assistant.config import load_config
from phone_assistant.records import SQLiteRecordsStore
from phone_assistant.ui import run_ui

ROOT = Path(__file__).resolve().parent.parent
AGENT_PORT = 9193
LIVE_UUID = "6f1c2a90-3b7e-4d1a-9c55-0a7e2b4c8d11"

LIVE_SCRIPT = [
    ("sys", "Dialing +1 555-0142 (hold_for_me)"),
    ("them", "Thank you for calling Northwind Utilities. For billing, press 2."),
    ("sys", "Pressed 2"),
    ("them", "Please hold. Your estimated wait time is 14 minutes."),
    ("sys", "On hold - AI audio muted, listening for a live person"),
    ("them", "Hi, this is Maria in billing. How can I help?"),
    ("ai", "Hi Maria, I'm an AI assistant calling for Alex Rivera about a billing question. Connecting Alex now."),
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
        self.t0 = time.time()
        self.state = "live"
        self.extra: list[tuple[str, str]] = []

    def call(self) -> dict:
        shown = min(len(LIVE_SCRIPT), 2 + int((time.time() - self.t0) / 1.5))
        return {
            "uuid": LIVE_UUID,
            "mode": "out",
            "out_mode": "hold_for_me",
            "state": self.state,
            "name": "Northwind Utilities",
            "number": "+15550100142",
            "task": "Reach billing about a late fee; transfer me when a person answers.",
            "started": self.t0,
            "lines": [list(x) for x in LIVE_SCRIPT[:shown] + self.extra],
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
                return self._json(200, agent.call())
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/dial":
                return self._json(200, {"uuid": LIVE_UUID})
            m = re.fullmatch(rf"/calls/{LIVE_UUID}/(say|takeover|hangup)", self.path)
            if not m:
                return self._json(404, {"error": "not found"})
            if m.group(1) == "say":
                agent.extra.append(("sys", f"Private instruction: {body.get('text', '')}"))
            elif m.group(1) == "takeover":
                agent.state = "takeover"
                agent.extra.append(("sys", "Owner took over the call"))
            else:
                agent.state = "ended"
            self._json(200, {"ok": True})

        def log_message(self, *a: object) -> None:
            pass

    ThreadingHTTPServer(("127.0.0.1", AGENT_PORT), H).serve_forever()


def main() -> None:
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
        "UI_PASSWORD": "demo-password-not-for-production",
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

    threading.Thread(target=serve_fake_agent, args=(FakeAgent(),), daemon=True).start()
    print(f"demo data in {work}; sign in with password: {env['UI_PASSWORD']}")
    run_ui(cfg)


if __name__ == "__main__":
    main()
