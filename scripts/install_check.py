#!/usr/bin/env python3
"""Smoke-check generated Asterisk configs, permissions, packaged prompts, and safety invariants."""

from __future__ import annotations

import re
import stat
import tempfile
from pathlib import Path

from phone_assistant.asterisk_config import write_asterisk_configs
from phone_assistant.config import load_config
from phone_assistant.prompts import render_inbound_prompt, render_outbound_prompt

REPO_ROOT = Path(__file__).resolve().parents[1]


def check_configs(recording_enabled: bool) -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg_file = tmp / "config.yaml"
        raw = (REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
        if recording_enabled:
            raw = raw.replace("recording_enabled: false", "recording_enabled: true")
        cfg_file.write_text(raw, encoding="utf-8")

        cfg = load_config(
            cfg_file,
            env={
                "AMI_SECRET": "real-ami-secret-998877",
                "SOFTPHONE_PASSWORD": "real-sp-password-998877",
                "UI_PASSWORD": "real-ui-password-998877",
                "CONTROL_API_TOKEN": "real-ctl-token-998877",
                "GCP_PROJECT": "demo-gcp-project",
            },
        )
        out_dir = tmp / "asterisk"
        written = write_asterisk_configs(cfg, out_dir)
        assert len(written) == 4

        ext = (out_dir / "extensions.conf").read_text(encoding="utf-8")
        ext_code = "\n".join(line for line in ext.splitlines() if not line.lstrip().startswith(";"))
        mgr = (out_dir / "manager.conf").read_text(encoding="utf-8")
        pjsip = (out_dir / "pjsip.conf").read_text(encoding="utf-8")
        trunks = (out_dir / "pjsip_trunks.conf").read_text(encoding="utf-8")

        # File modes: secret files 0640, non-secret 0644
        assert stat.S_IMODE((out_dir / "manager.conf").stat().st_mode) == 0o640
        assert stat.S_IMODE((out_dir / "pjsip.conf").stat().st_mode) == 0o640
        assert stat.S_IMODE((out_dir / "extensions.conf").stat().st_mode) == 0o644

        # Recording policy check (ignore comment lines)
        if recording_enabled:
            assert "Playback(custom/disclosure_rec)" in ext_code
            assert ext_code.index("Playback(custom/disclosure_rec)") < ext_code.index("MixMonitor(")
            assert ext_code.count("PLAYBACKSTATUS") >= 2
            assert "Playback(custom/greet_rec_" in ext_code
            assert "Record(" in ext_code
            assert "System(" not in ext_code
        else:
            assert "Playback(custom/disclosure_norec)" in ext_code
            assert "Record(" not in ext_code
            assert "MixMonitor(" not in ext_code

        # Minimal AMI permissions: read=call, write=call (never command or system)
        mgr_code = "\n".join(line for line in mgr.splitlines() if not line.lstrip().startswith(";"))
        assert "read = call" in mgr_code
        assert "write = call" in mgr_code
        assert "command" not in mgr_code
        assert "system" not in mgr_code

        # Owner takeover: [owner-pickup] validates refusal & ringattempt before redirect; [owner-join] reads ringattempt
        pickup_sec = ext_code.split("[owner-pickup]", 1)[1].split("[owner-join]", 1)[0]
        assert "recording_declined" in pickup_sec and "ringattempt/${AUID}" in pickup_sec
        assert pickup_sec.index("ringattempt/${AUID}") < pickup_sec.index("ChannelRedirect(")
        assert "DB(ringattempt/${AUID})" in ext_code.split("[owner-join]", 1)[1].split("[from-kr]", 1)[0]

        # Emergency regex must use [+] (not \+) and per-leg loop in [owner-ring]
        assert "[+]?1" in ext_code and r"\+?1" not in ext_code
        assert "SHIFT(REMAINING,&)" in ext_code

        # Loopback-only AMI
        assert "bindaddr = 127.0.0.1" in mgr
        assert "deny = 0.0.0.0/0.0.0.0" in mgr
        assert "permit = 127.0.0.1/255.255.255.255" in mgr

        for name, text in (("extensions.conf", ext), ("manager.conf", mgr), ("pjsip.conf", pjsip), ("pjsip_trunks.conf", trunks)):
            assert re.search(r"^\[.+\]$", text, re.MULTILINE), f"missing section in {name}"
            assert "CHANGE_ME" not in text and "change-me" not in text, f"placeholder in {name}"

        assert "AI assistant" in render_inbound_prompt(cfg)
        assert "SILENT HOLD-FOR-ME" in render_outbound_prompt(cfg, callee="Support", task="Billing", out_mode="hold_for_me")


def check_staging_excludes_secrets() -> None:
    """Verify stage_release uses git archive (excludes untracked secrets) and cleans up on failure."""
    import subprocess
    import sys

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts.stage_release import stage_release, verify_staged_tree

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        repo = tmp / "checkout"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

        for rel in ("pyproject.toml", "README.md", "config.example.yaml", ".env.example"):
            (repo / rel).write_text((REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "dummy.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        # Create untracked 0600 local secrets inside allowed dirs!
        for rel in (".env", "src/.env.local", "src/alt-sa.json", "src/x.key"):
            p = repo / rel
            p.write_text("SECRET=1\n", encoding="utf-8")
            p.chmod(0o600)

        dest = tmp / "staged"
        stage_release(repo, dest)
        verify_staged_tree(dest)
        for rel in (".env", "src/.env.local", "src/alt-sa.json", "src/x.key"):
            assert not (dest / rel).exists(), f"Untracked secret leaked into staged tree: {rel}"
        assert (dest / ".env.example").is_file()

        # Now test failed validation: commit a forbidden .key file -> stage_release MUST fail & leave nothing behind!
        (repo / "src" / "bad.key").write_text("PRIVATE KEY\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "src/bad.key"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "bad"], check=True)
        bad_dest = tmp / "staged-fail"
        try:
            stage_release(repo, bad_dest)
            raise AssertionError("Expected stage_release to reject tracked .key file")
        except RuntimeError:
            pass
        assert not bad_dest.exists(), "Failed staging left destination behind!"
        assert not list(tmp.glob(".stage-tmp-*")), "Failed staging left temp dir behind!"


def main() -> None:
    check_configs(recording_enabled=False)
    check_configs(recording_enabled=True)
    check_staging_excludes_secrets()
    print("install-check passed (recording_enabled=false, recording_enabled=true, staging secret exclusion)")


if __name__ == "__main__":
    main()
