"""Tests for strict config validation, safety defaults, number normalization, and packaged prompts."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from phone_assistant.config import ConfigError, load_config
from phone_assistant.prompts import render_inbound_prompt, render_learner_rules, render_outbound_prompt
from phone_assistant.safety import (
    DIALPLAN_EMERGENCY_REGEX,
    HARD_MAX_DAILY_OUTBOUND,
    Refused,
    clamp_daily_outbound_cap,
    contains_disclosure,
    normalize_number,
    redact_secrets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CFG = REPO_ROOT / "config.example.yaml"


def _load_optional_denylist() -> list[str]:
    """Load optional personal denylist from untracked .personal-denylist or PERSONAL_DENYLIST env."""
    tokens: list[str] = []
    env_val = os.environ.get("PERSONAL_DENYLIST", "")
    if env_val:
        tokens.extend(t.strip() for t in env_val.split(",") if t.strip())
    denylist_file = REPO_ROOT / ".personal-denylist"
    if denylist_file.is_file():
        tokens.extend(
            line.strip()
            for line in denylist_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
    return tokens


def test_load_example_config_defaults():
    cfg = load_config(EXAMPLE_CFG, env={"GCP_PROJECT": "demo-proj", "UI_PASSWORD": "real-ui-password-987"})
    assert cfg.owner.name == "Alex Rivera"
    assert cfg.owner.pronoun_possessive == "their"
    assert cfg.llm.gcp_project == "demo-proj"
    assert cfg.storage.recording_enabled is False
    assert cfg.learner.enabled is False
    assert cfg.records.backend == "sqlite"
    assert cfg.agent.daily_outbound_cap == 20
    assert cfg.agent.max_session_rotations == 30
    assert "real-ui-password-987" not in repr(cfg)


def test_strict_yaml_booleans_reject_quoted_strings(tmp_path: Path):
    cfg_file = tmp_path / "quoted.yaml"
    cfg_file.write_text('owner:\n  name: Sam\nstorage:\n  recording_enabled: "false"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML boolean"):
        load_config(cfg_file, env={})


def test_rejects_placeholder_secrets_and_non_loopback_and_inert_mcp(tmp_path: Path):
    cfg_file = tmp_path / "ok.yaml"
    cfg_file.write_text("owner:\n  name: Sam\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="placeholder"):
        load_config(cfg_file, env={"UI_PASSWORD": "change-me-strong-password"})

    with pytest.raises(ConfigError, match="placeholder"):
        load_config(cfg_file, env={"AMI_SECRET": "CHANGE_ME_AMI"})

    non_loop = tmp_path / "nonloop.yaml"
    non_loop.write_text("owner:\n  name: Sam\nagent:\n  bind_host: 0.0.0.0\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="loopback"):
        load_config(non_loop, env={})

    bad_url = tmp_path / "badurl.yaml"
    bad_url.write_text("owner:\n  name: Sam\nagent:\n  control_url: http://10.0.0.5:9093\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="loopback"):
        load_config(bad_url, env={})

    inert_mcp = tmp_path / "mcp.yaml"
    inert_mcp.write_text("owner:\n  name: Sam\nui:\n  mcp_enabled: true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="deferred"):
        load_config(inert_mcp, env={})


def test_config_validation_errors(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("owner:\n  name: ''\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="owner.name"):
        load_config(bad, env={})

    bad_tz = tmp_path / "bad_tz.yaml"
    bad_tz.write_text("owner:\n  name: Sam\n  timezone: Mars/Olympus\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="timezone"):
        load_config(bad_tz, env={})

    bad_pronoun = tmp_path / "bad_pronoun.yaml"
    bad_pronoun.write_text("owner:\n  name: Sam\n  pronouns: invalid\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="pronouns"):
        load_config(bad_pronoun, env={})

    bad_dial = tmp_path / "bad_dial.yaml"
    bad_dial.write_text(
        "owner:\n  name: Sam\ntelephony:\n  default_owner_dial: PJSIP/softphone&PJSIP/911@us-trunk\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="emergency"):
        load_config(bad_dial, env={})


def test_daily_outbound_cap_cannot_be_disabled_or_raised(tmp_path: Path):
    assert clamp_daily_outbound_cap(0) == 1
    assert clamp_daily_outbound_cap(-10) == 1
    assert clamp_daily_outbound_cap(9999) == HARD_MAX_DAILY_OUTBOUND

    cfg_file = tmp_path / "cap.yaml"
    cfg_file.write_text("owner:\n  name: Sam\nagent:\n  daily_outbound_cap: 5000\n", encoding="utf-8")
    cfg = load_config(cfg_file, env={})
    assert cfg.agent.daily_outbound_cap == HARD_MAX_DAILY_OUTBOUND


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("404-555-0123", ("+14045550123", "us")),
        ("+1 (404) 555-0123", ("+14045550123", "us")),
        ("14045550123", ("+14045550123", "us")),
        ("010-1234-5678", ("+821012345678", "kr")),
        ("+82 10 1234 5678", ("+821012345678", "kr")),
        ("test", ("test", "test")),
        ("test-ivr", ("test-ivr", "test")),
    ],
)
def test_normalize_valid_numbers(raw: str, expected: tuple[str, str]):
    assert normalize_number(raw) == expected


@pytest.mark.parametrize(
    "blocked",
    [
        "911",
        "+1911",
        "1911",
        "933",
        "988",
        "211",
        "311",
        "411",
        "511",
        "611",
        "711",
        "811",
        "112",
        "119",
        "+82112",
        "+82119",
        "999",
        "000",
        "1-900-555-0199",
        "1-976-555-0199",
        "12345",
        "",
    ],
)
def test_normalize_blocks_emergency_and_premium(blocked: str):
    with pytest.raises(Refused):
        normalize_number(blocked)


def test_dialplan_emergency_regex_uses_bracket_plus_and_matches():
    assert "[+]?1" in DIALPLAN_EMERGENCY_REGEX
    assert r"\+" not in DIALPLAN_EMERGENCY_REGEX
    for num in ("911", "+1911", "1911", "933", "988", "211", "112", "+82119", "999", "000"):
        assert re.match(DIALPLAN_EMERGENCY_REGEX, num), f"regex missed {num}"
    assert not re.match(DIALPLAN_EMERGENCY_REGEX, "+14045550123")


def test_contains_disclosure_requires_actual_disclosure_text():
    assert contains_disclosure("Hello, how can I help you?", recording_enabled=False) is False
    assert contains_disclosure("Hi, this is Alex's AI assistant.", recording_enabled=False) is True
    assert contains_disclosure("Hi, this is Alex's AI assistant.", recording_enabled=True) is False
    assert (
        contains_disclosure("Hi, this is Alex's AI assistant. This call is being recorded.", recording_enabled=True)
        is True
    )
    assert contains_disclosure("안녕하세요, AI 비서입니다. 이 통화는 녹음됩니다.", recording_enabled=True) is True


def test_packaged_prompts_render_without_repo_prompts_dir_and_without_codeword(tmp_path: Path):
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        """
owner:
  name: "Jordan Lee"
  native_name: "이조던"
  pronouns: "she"
  primary_language: "en"
  secondary_language: "ko"
storage:
  recording_enabled: true
  prompts_dir: ""
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file, env={})

    in_normal = render_inbound_prompt(cfg)
    in_vip = render_inbound_prompt(cfg, vip="Mom")
    out_task = render_outbound_prompt(cfg, callee="Acme Clinic", task="Reschedule visit", lang="en", out_mode="task")
    out_hold = render_outbound_prompt(cfg, callee="Tax Agency", task="Billing desk", lang="en", out_mode="hold_for_me")
    out_ko = render_outbound_prompt(cfg, callee="병원", task="예약 변경", lang="ko", out_mode="task")
    lrn = render_learner_rules(cfg)

    # Mandatory disclosures (including VIP!); outbound recording is off in preview so outbound prompts must NOT claim recording
    assert "AI assistant" in in_normal and "this call is being recorded" in in_normal
    assert "AI assistant" in in_vip and "this call is being recorded" in in_vip
    assert "Jordan Lee" in out_task and "this call is being recorded" not in out_task
    assert "SILENT HOLD-FOR-ME RULES" in out_hold and "Jordan Lee" in out_hold and "this call is being recorded" not in out_hold
    assert "이조던" in out_ko and "녹음됩니다" not in out_ko
    for prompt in (in_normal, in_vip, out_task, out_hold, out_ko):
        assert "Never agree to payments" in prompt
        assert "Social Security" in prompt

    # Optional personal denylist check (untracked .personal-denylist or PERSONAL_DENYLIST env)
    for token in _load_optional_denylist():
        for text in (in_normal, in_vip, out_task, out_hold, out_ko, lrn):
            assert token not in text


def test_redact_secrets_case_insensitive():
    out = redact_secrets("caller said BlueBird and token=my-secret-1234", ["bluebird", "my-secret-1234"])
    assert "BlueBird" not in out
    assert "my-secret-1234" not in out
    assert out.count("[REDACTED]") == 2
