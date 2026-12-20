"""Configuration loading and strict validation from config.yaml + environment variables."""

from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .safety import (
    clamp_daily_outbound_cap,
    clamp_max_active_outbound,
    has_control_chars,
    is_placeholder_secret,
)

PRONOUN_MAP = {
    "he": ("he", "him", "his"),
    "she": ("she", "her", "her"),
    "they": ("they", "them", "their"),
}

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfigError(ValueError):
    """Raised when configuration is missing required fields or invalid."""


def _strict_bool(val: Any, key: str, default: bool) -> bool:
    """Require an actual YAML boolean; reject quoted strings like 'false' or 'true'."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise ConfigError(f"{key} must be a YAML boolean (true/false), got {type(val).__name__}: {val!r}")


def _validate_no_ctrl(val: str, key: str) -> str:
    if has_control_chars(val):
        raise ConfigError(f"{key} must not contain control characters")
    return val


def _validate_loopback(host: str, key: str) -> str:
    h = _validate_no_ctrl(host.strip(), key)
    if h.lower() not in LOOPBACK_HOSTS:
        raise ConfigError(f"{key} must be loopback (127.0.0.1/localhost) on single-host topology, got {h!r}")
    return h


def _validate_loopback_url(url: str, key: str) -> str:
    u = _validate_no_ctrl(url.strip().rstrip("/"), key)
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ConfigError(f"{key} must be a loopback http://127.0.0.1:<port> URL, got {u!r}")
    return u


def _validate_identifier(val: str, key: str) -> str:
    v = _validate_no_ctrl(val.strip(), key)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
        raise ConfigError(f"{key} must match [A-Za-z0-9_-]{{1,64}}, got {v!r}")
    return v


def _validate_host_port(val: str, key: str) -> str:
    v = _validate_no_ctrl(val.strip(), key)
    host, sep, port = v.rpartition(":")
    if not sep or not port.isdigit() or not (1 <= int(port) <= 65535):
        raise ConfigError(f"{key} must be host:port, got {v!r}")
    if not host or any(c.isspace() or c in ";[]" for c in host):
        raise ConfigError(f"{key} has invalid host in {v!r}")
    return v


def _validate_ip(val: str, key: str) -> str:
    v = _validate_no_ctrl(val.strip(), key)
    try:
        ipaddress.ip_address(v)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a valid IP address, got {v!r}") from exc
    return v


def _validate_cidr_list(vals: Any, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    items = tuple(default if vals is None else vals)
    out: list[str] = []
    for item in items:
        s = _validate_no_ctrl(str(item).strip(), key)
        try:
            ipaddress.ip_network(s, strict=False)
        except ValueError as exc:
            raise ConfigError(f"{key} contains invalid CIDR {s!r}") from exc
        out.append(s)
    return tuple(out)


def _validate_did(val: str, key: str) -> str:
    v = _validate_no_ctrl(val.strip(), key)
    if v and not re.fullmatch(r"\+?[0-9]{7,15}", v):
        raise ConfigError(f"{key} must be an E.164/digits phone number, got {v!r}")
    return v


def _validate_dial_target(val: str, key: str) -> str:
    v = _validate_no_ctrl(val.strip(), key)
    if not re.fullmatch(r"[A-Za-z0-9_/+@.&:-]{1,128}", v):
        raise ConfigError(f"{key} contains disallowed characters: {v!r}")
    from .safety import is_emergency_or_service_number

    for leg in v.split("&"):
        leg = leg.strip()
        if not leg:
            raise ConfigError(f"{key} contains an empty dial leg: {v!r}")
        # Extract destination part after technology prefix (e.g. PJSIP/+1911@us-trunk -> +1911)
        dest = leg.split("/", 1)[1] if "/" in leg else leg
        dest = dest.split("@", 1)[0]
        if is_emergency_or_service_number(dest):
            raise ConfigError(f"{key} contains an emergency/service number leg: {leg!r}")
    return v


@dataclass(frozen=True)
class OwnerConfig:
    name: str
    native_name: str = ""
    pronouns: str = "they"
    primary_language: str = "en"
    secondary_language: str = ""
    timezone: str = "America/New_York"
    work_hours_start: str = "09:00"
    work_hours_end: str = "18:00"

    @property
    def pronoun_subject(self) -> str:
        return PRONOUN_MAP[self.pronouns][0]

    @property
    def pronoun_object(self) -> str:
        return PRONOUN_MAP[self.pronouns][1]

    @property
    def pronoun_possessive(self) -> str:
        return PRONOUN_MAP[self.pronouns][2]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class SoftphoneConfig:
    endpoint: str = "softphone"
    username: str = "softphone"
    bind: str = "127.0.0.1:5060"
    public_domain: str = "pbx.example.com:5060"


@dataclass(frozen=True)
class TwilioTrunkConfig:
    bind: str = "0.0.0.0:5062"
    external_ip: str = "203.0.113.10"
    local_nets: tuple[str, ...] = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    termination_domain: str = "your-trunk.pstn.twilio.com"
    signaling_ips: tuple[str, ...] = (
        "54.172.60.0/30",
        "54.244.51.0/30",
        "168.86.128.0/18",
    )


@dataclass(frozen=True)
class TelephonyConfig:
    us_did: str = "+15550100000"
    kr_did: str = ""
    user_agent: str = "ai-phone-assistant"
    default_owner_dial: str = "PJSIP/softphone"
    softphone: SoftphoneConfig = field(default_factory=SoftphoneConfig)
    twilio: TwilioTrunkConfig = field(default_factory=TwilioTrunkConfig)


@dataclass(frozen=True)
class AsteriskConfig:
    agent_host: str = "127.0.0.1"
    agent_port: int = 9092
    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_user: str = "phoneagent"


@dataclass(frozen=True)
class AgentConfig:
    bind_host: str = "127.0.0.1"
    audiosocket_port: int = 9092
    control_port: int = 9093
    control_url: str = "http://127.0.0.1:9093"
    max_active_outbound: int = 1
    daily_outbound_cap: int = 20
    dial_timeout_s: int = 75
    max_inbound_s: int = 360
    max_outbound_s: int = 7200
    ring_timeout_s: int = 40
    max_session_rotations: int = 30
    max_session_error_retries: int = 3
    retry_backoff_base_s: float = 1.0
    retry_backoff_max_s: float = 15.0
    debug_dump_audio: bool = False


@dataclass(frozen=True)
class LLMConfig:
    gcp_project: str = ""
    live_model: str = "gemini-3.8-live"
    live_location: str = "us-central1"
    voice_name: str = "Aoede"
    learn_model: str = "gemini-3.7-flash"
    learn_location: str = "global"


@dataclass(frozen=True)
class STTConfig:
    model: str = "whisper-base"
    min_seconds: float = 1.5


@dataclass(frozen=True)
class RecordsConfig:
    backend: str = "sqlite"
    sqlite_path: str = "/var/lib/phone-assistant/calls.db"


@dataclass(frozen=True)
class LearnerConfig:
    enabled: bool = False
    settle_seconds: int = 600
    sweep_interval_seconds: int = 300


@dataclass(frozen=True)
class UIConfig:
    bind_host: str = "127.0.0.1"
    port: int = 8790
    public_url: str = "https://phone.example.com"


@dataclass(frozen=True)
class NotificationsConfig:
    telegram_edit_interval_s: float = 2.5
    telegram_commands_enabled: bool = True


@dataclass(frozen=True)
class StorageConfig:
    recording_enabled: bool = False
    recording_retention_days: int = 30
    spool_dir: str = "/var/spool/asterisk/callrec"
    outgoing_dir: str = "/var/spool/asterisk/outgoing"
    learn_path: str = "/var/lib/phone-assistant/learned.json"
    prompts_dir: str = ""


@dataclass(frozen=True)
class SecretsConfig:
    """Loaded from environment variables only; never serialized or shown in repr."""

    ui_password: str = field(default="", repr=False)
    ui_token: str = field(default="", repr=False)
    ui_session_secret: str = field(default="", repr=False)
    control_api_token: str = field(default="", repr=False)
    ami_secret: str = field(default="", repr=False)
    softphone_password: str = field(default="", repr=False)
    database_url: str = field(default="", repr=False)
    calendar_ics_url: str = field(default="", repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = field(default="", repr=False)
    telegram_user_id: str = field(default="", repr=False)

    def all_values(self) -> list[str]:
        return [
            v
            for v in (
                self.ui_password,
                self.ui_token,
                self.ui_session_secret,
                self.control_api_token,
                self.ami_secret,
                self.softphone_password,
                self.database_url,
                self.calendar_ics_url,
                self.telegram_bot_token,
            )
            if v
        ]


@dataclass(frozen=True)
class AppConfig:
    owner: OwnerConfig
    telephony: TelephonyConfig
    asterisk: AsteriskConfig
    agent: AgentConfig
    llm: LLMConfig
    stt: STTConfig
    records: RecordsConfig
    learner: LearnerConfig
    ui: UIConfig
    notifications: NotificationsConfig
    storage: StorageConfig
    secrets: SecretsConfig = field(repr=False)
    config_dir: Path = Path(".")

    def prompts_override_path(self) -> Path | None:
        if not self.storage.prompts_dir:
            return None
        p = Path(self.storage.prompts_dir)
        return p if p.is_absolute() else (self.config_dir / p).resolve()


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    val = data.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"Section '{key}' must be a mapping")
    return val


def _validate_secret(val: str, name: str) -> str:
    if val and has_control_chars(val):
        raise ConfigError(f"{name} must not contain control characters")
    if is_placeholder_secret(val):
        raise ConfigError(f"{name} is still set to an example placeholder value; set a real secret")
    return val


def load_config(
    path: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> AppConfig:
    """Load and strictly validate AppConfig from YAML file + environment variables."""
    environ = os.environ if env is None else env
    cfg_path = Path(path or environ.get("CONFIG_PATH", "config.yaml"))
    if not cfg_path.is_file():
        raise ConfigError(f"Config file not found: {cfg_path}")

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError("Top-level config.yaml must be a YAML mapping")

    owner_d = _section(raw, "owner")
    owner_name = _validate_no_ctrl(str(owner_d.get("name", "")).strip(), "owner.name")
    if not owner_name:
        raise ConfigError("owner.name is required")
    pronouns = str(owner_d.get("pronouns", "they")).strip().lower()
    if pronouns not in PRONOUN_MAP:
        raise ConfigError(f"owner.pronouns must be one of {sorted(PRONOUN_MAP)}, got {pronouns!r}")
    tz_name = str(owner_d.get("timezone", "America/New_York")).strip()
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid owner.timezone: {tz_name!r}") from exc

    owner = OwnerConfig(
        name=owner_name,
        native_name=_validate_no_ctrl(str(owner_d.get("native_name", "")).strip(), "owner.native_name"),
        pronouns=pronouns,
        primary_language=str(owner_d.get("primary_language", "en")).strip() or "en",
        secondary_language=str(owner_d.get("secondary_language", "")).strip(),
        timezone=tz_name,
        work_hours_start=str(owner_d.get("work_hours_start", "09:00")).strip(),
        work_hours_end=str(owner_d.get("work_hours_end", "18:00")).strip(),
    )

    tel_d = _section(raw, "telephony")
    sp_d = _section(tel_d, "softphone")
    tw_d = _section(tel_d, "twilio")
    term_dom = _validate_no_ctrl(
        str(tw_d.get("termination_domain", "your-trunk.pstn.twilio.com")).strip(),
        "telephony.twilio.termination_domain",
    )
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", term_dom):
        raise ConfigError(f"Invalid telephony.twilio.termination_domain: {term_dom!r}")

    telephony = TelephonyConfig(
        us_did=_validate_did(str(tel_d.get("us_did", "+15550100000")), "telephony.us_did"),
        kr_did=_validate_did(str(tel_d.get("kr_did", "")), "telephony.kr_did"),
        user_agent=_validate_identifier(str(tel_d.get("user_agent", "ai-phone-assistant")), "telephony.user_agent"),
        default_owner_dial=_validate_dial_target(
            str(tel_d.get("default_owner_dial", "PJSIP/softphone")), "telephony.default_owner_dial"
        ),
        softphone=SoftphoneConfig(
            endpoint=_validate_identifier(str(sp_d.get("endpoint", "softphone")), "telephony.softphone.endpoint"),
            username=_validate_identifier(str(sp_d.get("username", "softphone")), "telephony.softphone.username"),
            bind=_validate_host_port(str(sp_d.get("bind", "127.0.0.1:5060")), "telephony.softphone.bind"),
            public_domain=_validate_host_port(
                str(sp_d.get("public_domain", "pbx.example.com:5060")), "telephony.softphone.public_domain"
            ),
        ),
        twilio=TwilioTrunkConfig(
            bind=_validate_host_port(str(tw_d.get("bind", "0.0.0.0:5062")), "telephony.twilio.bind"),
            external_ip=_validate_ip(str(tw_d.get("external_ip", "203.0.113.10")), "telephony.twilio.external_ip"),
            local_nets=_validate_cidr_list(
                tw_d.get("local_nets"),
                "telephony.twilio.local_nets",
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"),
            ),
            termination_domain=term_dom,
            signaling_ips=_validate_cidr_list(
                tw_d.get("signaling_ips"),
                "telephony.twilio.signaling_ips",
                ("54.172.60.0/30", "54.244.51.0/30", "168.86.128.0/18"),
            ),
        ),
    )

    ast_d = _section(raw, "asterisk")
    asterisk = AsteriskConfig(
        agent_host=_validate_loopback(str(ast_d.get("agent_host", "127.0.0.1")), "asterisk.agent_host"),
        agent_port=int(ast_d.get("agent_port", 9092)),
        ami_host=_validate_loopback(str(ast_d.get("ami_host", "127.0.0.1")), "asterisk.ami_host"),
        ami_port=int(ast_d.get("ami_port", 5038)),
        ami_user=_validate_identifier(str(ast_d.get("ami_user", "phoneagent")), "asterisk.ami_user"),
    )

    ag_d = _section(raw, "agent")
    agent = AgentConfig(
        bind_host=_validate_loopback(str(ag_d.get("bind_host", "127.0.0.1")), "agent.bind_host"),
        audiosocket_port=int(ag_d.get("audiosocket_port", 9092)),
        control_port=int(ag_d.get("control_port", 9093)),
        control_url=_validate_loopback_url(
            str(ag_d.get("control_url", "http://127.0.0.1:9093")), "agent.control_url"
        ),
        max_active_outbound=clamp_max_active_outbound(ag_d.get("max_active_outbound")),
        daily_outbound_cap=clamp_daily_outbound_cap(ag_d.get("daily_outbound_cap")),
        dial_timeout_s=int(ag_d.get("dial_timeout_s", 75)),
        max_inbound_s=int(ag_d.get("max_inbound_s", 360)),
        max_outbound_s=int(ag_d.get("max_outbound_s", 7200)),
        ring_timeout_s=int(ag_d.get("ring_timeout_s", 40)),
        max_session_rotations=max(0, int(ag_d.get("max_session_rotations", 30))),
        max_session_error_retries=max(0, int(ag_d.get("max_session_error_retries", 3))),
        retry_backoff_base_s=max(0.01, float(ag_d.get("retry_backoff_base_s", 1.0))),
        retry_backoff_max_s=max(0.02, float(ag_d.get("retry_backoff_max_s", 15.0))),
        debug_dump_audio=_strict_bool(ag_d.get("debug_dump_audio"), "agent.debug_dump_audio", False),
    )

    llm_d = _section(raw, "llm")
    llm = LLMConfig(
        gcp_project=_validate_no_ctrl(
            str(environ.get("GCP_PROJECT") or llm_d.get("gcp_project", "")).strip(), "llm.gcp_project"
        ),
        live_model=str(environ.get("LIVE_MODEL") or llm_d.get("live_model", "gemini-3.8-live")).strip(),
        live_location=str(llm_d.get("live_location", "us-central1")).strip(),
        voice_name=str(llm_d.get("voice_name", "Aoede")).strip(),
        learn_model=str(environ.get("LEARN_MODEL") or llm_d.get("learn_model", "gemini-3.7-flash")).strip(),
        learn_location=str(llm_d.get("learn_location", "global")).strip(),
    )

    stt_d = _section(raw, "stt")
    stt = STTConfig(
        model=str(environ.get("STT_MODEL") or stt_d.get("model", "whisper-base")).strip(),
        min_seconds=float(stt_d.get("min_seconds", 1.5)),
    )

    rec_d = _section(raw, "records")
    backend = str(rec_d.get("backend", "sqlite")).strip().lower()
    if backend not in ("sqlite", "postgres"):
        raise ConfigError(f"records.backend must be 'sqlite' or 'postgres', got {backend!r}")
    records = RecordsConfig(
        backend=backend,
        sqlite_path=_validate_no_ctrl(
            str(rec_d.get("sqlite_path", "/var/lib/phone-assistant/calls.db")).strip(), "records.sqlite_path"
        ),
    )

    lrn_d = _section(raw, "learner")
    learner = LearnerConfig(
        enabled=_strict_bool(lrn_d.get("enabled"), "learner.enabled", False),
        settle_seconds=max(0, int(lrn_d.get("settle_seconds", 600))),
        sweep_interval_seconds=max(10, int(lrn_d.get("sweep_interval_seconds", 300))),
    )

    ui_d = _section(raw, "ui")
    for inert_key in ("mcp_enabled", "mcp_bind_host", "mcp_port"):
        if inert_key in ui_d:
            raise ConfigError(f"ui.{inert_key} is not supported (MCP adapter is deferred out of Phase 1 core)")
    ui = UIConfig(
        bind_host=_validate_no_ctrl(str(ui_d.get("bind_host", "127.0.0.1")).strip(), "ui.bind_host"),
        port=int(ui_d.get("port", 8790)),
        public_url=_validate_no_ctrl(
            str(ui_d.get("public_url", "https://phone.example.com")).rstrip("/"), "ui.public_url"
        ),
    )

    notif_d = _section(raw, "notifications")
    notifications = NotificationsConfig(
        telegram_edit_interval_s=max(0.5, float(notif_d.get("telegram_edit_interval_s", 2.5))),
        telegram_commands_enabled=_strict_bool(
            notif_d.get("telegram_commands_enabled"), "notifications.telegram_commands_enabled", True
        ),
    )

    st_d = _section(raw, "storage")
    spool_dir = _validate_no_ctrl(
        str(st_d.get("spool_dir", "/var/spool/asterisk/callrec")).strip(), "storage.spool_dir"
    )
    if any(ch in spool_dir for ch in ";'\"`$()"):
        raise ConfigError(f"storage.spool_dir contains disallowed characters: {spool_dir!r}")
    storage = StorageConfig(
        recording_enabled=_strict_bool(st_d.get("recording_enabled"), "storage.recording_enabled", False),
        recording_retention_days=max(0, int(st_d.get("recording_retention_days", 30))),
        spool_dir=spool_dir,
        outgoing_dir=_validate_no_ctrl(
            str(st_d.get("outgoing_dir", "/var/spool/asterisk/outgoing")).strip(), "storage.outgoing_dir"
        ),
        learn_path=_validate_no_ctrl(
            str(st_d.get("learn_path", "/var/lib/phone-assistant/learned.json")).strip(), "storage.learn_path"
        ),
        prompts_dir=_validate_no_ctrl(str(st_d.get("prompts_dir", "")).strip(), "storage.prompts_dir"),
    )

    secrets = SecretsConfig(
        ui_password=_validate_secret(environ.get("UI_PASSWORD", ""), "UI_PASSWORD"),
        ui_token=_validate_secret(environ.get("UI_TOKEN", ""), "UI_TOKEN"),
        ui_session_secret=_validate_secret(environ.get("UI_SESSION_SECRET", ""), "UI_SESSION_SECRET"),
        control_api_token=_validate_secret(environ.get("CONTROL_API_TOKEN", ""), "CONTROL_API_TOKEN"),
        ami_secret=_validate_secret(environ.get("AMI_SECRET", ""), "AMI_SECRET"),
        softphone_password=_validate_secret(environ.get("SOFTPHONE_PASSWORD", ""), "SOFTPHONE_PASSWORD"),
        database_url=environ.get("DATABASE_URL", ""),
        calendar_ics_url=environ.get("CALENDAR_ICS_URL", ""),
        telegram_bot_token=_validate_secret(environ.get("TELEGRAM_BOT_TOKEN", ""), "TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=environ.get("TELEGRAM_CHAT_ID", ""),
        telegram_user_id=environ.get("TELEGRAM_USER_ID", ""),
    )

    return AppConfig(
        owner=owner,
        telephony=telephony,
        asterisk=asterisk,
        agent=agent,
        llm=llm,
        stt=stt,
        records=records,
        learner=learner,
        ui=ui,
        notifications=notifications,
        storage=storage,
        secrets=secrets,
        config_dir=cfg_path.resolve().parent,
    )
