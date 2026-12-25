"""Tests for the no-account demo: the scripted call timeline and the static export."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "demo_ui.py"
spec = importlib.util.spec_from_file_location("demo_ui", SCRIPT)
demo_ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo_ui)


def test_live_call_waits_for_a_viewer_then_runs_to_the_bridge(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(demo_ui.time, "time", lambda: now[0])
    agent = demo_ui.FakeAgent()
    now[0] += 600  # the visitor signs in late
    assert len(agent.watch()["lines"]) == 1

    now[0] += 10
    agent.act("say", "Ask about the late fee")
    assert agent.call()["state"] == "live"
    now[0] += 20
    done = agent.call()
    assert done["state"] == "takeover"
    texts = [t for _, t in done["lines"]]
    assert texts.index("Ask about the late fee") < texts.index("Hi, this is Maria in billing. How can I help?")

    agent.restart()
    now[0] += 6
    agent.act("hangup")
    now[0] += 60
    ended = agent.call()
    assert ended["state"] == "ended"
    assert not any("Maria" in t for _, t in ended["lines"])


def test_static_export_has_only_relative_internal_links(tmp_path):
    subprocess.run([sys.executable, str(SCRIPT), "--export", str(tmp_path)], check=True)
    pages = list(tmp_path.rglob("index.html"))
    assert len(pages) == 5 + len(demo_ui.DEMO_CALLS)
    for page in pages:
        html = page.read_text(encoding="utf-8")
        assert "No call is placed" in html
        assert "/logout" not in html
        assert not re.search(r"""(href=|location\.href = )['"]/""", html)
        for link in re.findall(r"""<a href=['"](\.[^'"]*)""", html):
            assert (page.parent / link / "index.html").is_file(), f"{page}: {link}"
