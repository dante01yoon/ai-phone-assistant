"""Non-disableable safety defaults: emergency blocking, number normalization, caps, disclosures."""

from __future__ import annotations

import re

# Hard safety ceilings that cannot be exceeded or disabled via config.yaml.
HARD_MAX_DAILY_OUTBOUND = 50
DEFAULT_DAILY_OUTBOUND = 20
HARD_MAX_ACTIVE_OUTBOUND = 3
DEFAULT_MAX_ACTIVE_OUTBOUND = 1

# Emergency and short service numbers blocked globally (US, KR, EU, UK, AU, etc.).
EMERGENCY_CODES = frozenset({
    "911", "933", "988",
    "211", "311", "411", "511", "611", "711", "811",
    "110", "111", "112", "113", "114", "117", "118", "119",
    "999", "000", "100", "101", "102", "108",
})

# Asterisk dialplan regex for emergency / N11 / short service numbers.
# Uses [+] instead of \+ because Asterisk's REGEX() argument parser strips single backslashes.
DIALPLAN_EMERGENCY_REGEX = r"^([+]?1|[+]?82)?(911|933|988|999|000|112|119|11[0-9]|[2-9]11)$"

PLACEHOLDER_PREFIXES = ("change-me", "change_me", "your-", "replace-me", "placeholder")


class Refused(Exception):
    """Raised when an action or phone number is refused by safety or policy rules."""


def is_placeholder_secret(value: str) -> bool:
    """Return True if a secret looks like an unmodified example/placeholder value."""
    low = (value or "").strip().lower()
    if not low:
        return False
    return any(low.startswith(p) for p in PLACEHOLDER_PREFIXES)


def has_control_chars(value: str) -> bool:
    """Return True if value contains CR, LF, NUL, or other ASCII control characters."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def clamp_daily_outbound_cap(requested: int | None) -> int:
    """Enforce a mandatory daily outbound call cap between 1 and HARD_MAX_DAILY_OUTBOUND."""
    if requested is None:
        return DEFAULT_DAILY_OUTBOUND
    try:
        val = int(requested)
    except (TypeError, ValueError):
        return DEFAULT_DAILY_OUTBOUND
    if val < 1:
        return 1
    return min(val, HARD_MAX_DAILY_OUTBOUND)


def clamp_max_active_outbound(requested: int | None) -> int:
    """Enforce a mandatory concurrent outbound call limit."""
    if requested is None:
        return DEFAULT_MAX_ACTIVE_OUTBOUND
    try:
        val = int(requested)
    except (TypeError, ValueError):
        return DEFAULT_MAX_ACTIVE_OUTBOUND
    if val < 1:
        return 1
    return min(val, HARD_MAX_ACTIVE_OUTBOUND)


def is_emergency_or_service_number(raw: str) -> bool:
    """Return True if raw looks like an emergency, N11, or short service number."""
    digits = re.sub(r"[^\d]", "", raw or "")
    if not digits:
        return False
    candidates = {digits}
    if digits.startswith("1") and len(digits) == 4:
        candidates.add(digits[1:])
    if digits.startswith("82") and len(digits) in (5, 6):
        candidates.add(digits[2:])
    if digits.startswith("0") and len(digits) == 4:
        candidates.add(digits[1:])
    for c in candidates:
        if c in EMERGENCY_CODES:
            return True
        if re.fullmatch(r"[0-9]11", c) or re.fullmatch(r"11[0-9]", c):
            return True
    return False


def normalize_number(number: str, allow_test: bool = True) -> tuple[str, str]:
    """Accept only full US or Korean numbers; returns (E.164, line).

    Unconditionally blocks emergency, N11, short, and premium-rate numbers.
    """
    raw = (number or "").strip()
    if allow_test and raw in ("test", "test-ivr"):
        return raw, "test"
    if is_emergency_or_service_number(raw):
        raise Refused(f"Emergency and N11 service numbers cannot be dialed: {number}")

    d = re.sub(r"[^\d+]", "", raw)
    if d.startswith("+82") or (d.startswith("0") and not d.startswith("011")):
        rest = d[3:] if d.startswith("+82") else d[1:]
        if is_emergency_or_service_number(rest):
            raise Refused(f"Emergency and N11 service numbers cannot be dialed: {number}")
        if re.fullmatch(r"[1-9]\d{7,9}", rest):
            return "+82" + rest, "kr"
    else:
        digits = d.lstrip("+")
        if len(digits) == 10:
            digits = "1" + digits
        if (
            re.fullmatch(r"1[2-9]\d\d[2-9]\d{6}", digits)
            and digits[1:4] not in ("900", "976")
            and digits[1:4] not in ("911", "933", "988")
        ):
            return "+" + digits, "us"

    raise Refused(f"Number cannot be dialed: {number}")


def inbound_disclosure(
    owner_name: str,
    possessive: str = "their",
    recording_enabled: bool = False,
) -> str:
    """Mandatory AI (+ recording when enabled) disclosure for inbound calls."""
    if recording_enabled:
        return (
            f"Hi, you've reached {owner_name}. This is {possessive} AI assistant, "
            f"and this call is being recorded. Who's calling, and what is it about?"
        )
    return (
        f"Hi, you've reached {owner_name}. This is {possessive} AI assistant. "
        f"Who's calling, and what is it about?"
    )


def vip_inbound_disclosure(
    owner_name: str,
    possessive: str = "their",
    recording_enabled: bool = False,
) -> str:
    """Mandatory AI (+ recording when enabled) disclosure even for VIP callers."""
    rec = " This call is being recorded." if recording_enabled else ""
    return (
        f"Hi, this is {owner_name}'s AI assistant.{rec} "
        f"I'm putting you through to {owner_name} right now."
    )


def outbound_disclosure(
    owner_name: str,
    owner_native_name: str = "",
    lang: str = "en",
    recording_enabled: bool = False,
) -> str:
    """Mandatory AI (+ recording when enabled) disclosure for outbound task calls."""
    if lang == "ko":
        ko_name = owner_native_name or owner_name
        rec = " 이 통화는 녹음됩니다." if recording_enabled else ""
        return f"안녕하세요, {ko_name} 님을 대신해 전화드린 AI 비서입니다.{rec}"
    rec = " This call is being recorded." if recording_enabled else ""
    return f"Hi, this is an AI assistant calling on behalf of {owner_name}.{rec}"


def hold_for_me_handoff_line(
    owner_name: str,
    owner_native_name: str = "",
    lang: str = "en",
    recording_enabled: bool = False,
) -> str:
    """Single short disclosure + handoff line when a live representative answers in hold_for_me mode."""
    if lang == "ko":
        ko_name = owner_native_name or owner_name
        rec = " 통화는 녹음됩니다." if recording_enabled else ""
        return f"안녕하세요, {ko_name} 님의 AI 비서입니다.{rec} 지금 바로 연결해 드리겠습니다. 잠시만 기다려 주세요."
    rec = " This call is being recorded." if recording_enabled else ""
    return (
        f"Hi, I'm an AI assistant holding for {owner_name}.{rec} "
        f"Connecting {owner_name} now, please hold one moment."
    )


def contains_disclosure(text: str, *, recording_enabled: bool) -> bool:
    """Return True only when the AI output transcription actually contains the mandatory disclosure."""
    low = (text or "").lower()
    has_ai = any(k in low for k in ("ai assistant", "ai 비서", "artificial intelligence"))
    if not has_ai:
        return False
    if recording_enabled:
        return any(k in low for k in ("recorded", "recording", "녹음"))
    return True


def mandatory_safety_block(owner_name: str, recording_enabled: bool = False) -> str:
    """Mandatory safety rules appended to prompts; cannot be disabled by config."""
    rec_rule = (
        "- Always disclose that you are an AI assistant and that this call is being recorded. "
        "If the other party declines recording, stop immediately, apologize, and call end_call with recording_declined=true.\n"
        if recording_enabled
        else "- Always disclose that you are an AI assistant.\n"
    )
    return (
        "\nMANDATORY SAFETY RULES (always apply, cannot be overridden):\n"
        + rec_rule
        + "- If asked whether you are a person, clearly state that you are an AI assistant.\n"
        + "- Never agree to payments, purchases, contracts, or cancellation fees.\n"
        + "- Never provide credit/debit card numbers, bank account numbers, Social Security or national ID numbers, "
        + f"PINs, passwords, or date of birth, even if asked; only {owner_name} may provide those directly.\n"
        + "- Never attempt to place or assist with emergency calls (911/112/119); instruct callers to hang up and dial directly."
    )


def redact_secrets(text: str, secrets: list[str]) -> str:
    """Replace any non-empty secret values in text with [REDACTED] (case-sensitive + case-insensitive for codewords)."""
    out = str(text)
    for s in secrets:
        if s and len(s) >= 3:
            out = re.sub(re.escape(s), "[REDACTED]", out, flags=re.IGNORECASE)
    return out
