# Configuration Reference

Configuration is split into two files:
- **`config.yaml`** (non-secret settings; copy from `config.example.yaml`; booleans must be unquoted YAML `true`/`false`)
- **`.env`** (secrets only, `chmod 640`, `chown root:phoneassistant`; copy from `.env.example`; placeholder values like `change-me-*` are rejected)

Set `CONFIG_PATH` in `.env` if `config.yaml` is not in the current working directory.

---

## `config.yaml` Keys

### `owner`

| Key | Type | Default | Description |
|---|---|---|---|
| `owner.name` | string (required) | — | Owner's display name used in prompts and UI. |
| `owner.native_name` | string | `""` | Optional name in secondary language (e.g. Korean) used in disclosures. |
| `owner.pronouns` | `"they" \| "he" \| "she"` | `"they"` | Pronouns used in prompt templates. |
| `owner.primary_language` | string | `"en"` | Primary ISO language code (`en`, `ko`, etc.). |
| `owner.secondary_language` | string | `""` | Optional secondary language code for bilingual switching. |
| `owner.timezone` | string (IANA) | `"America/New_York"` | Timezone for calendar checks and UI timestamps. |
| `owner.work_hours_start` | string (`HH:MM`) | `"09:00"` | Start of suggested meeting window. |
| `owner.work_hours_end` | string (`HH:MM`) | `"18:00"` | End of suggested meeting window. |

### `telephony`

| Key | Type | Default | Description |
|---|---|---|---|
| `telephony.us_did` | string (E.164) | `"+15550100000"` | Twilio US DID used for inbound loop guard and outbound Caller ID. |
| `telephony.kr_did` | string | `""` | Optional Korean DID (note: only US Twilio trunk is configured out of the box). |
| `telephony.user_agent` | string | `"ai-phone-assistant"` | Asterisk PJSIP User-Agent header. |
| `telephony.default_owner_dial` | string | `"PJSIP/softphone"` | Fallback Asterisk dial target when AstDB `owner/dial` is unset. |
| `telephony.softphone.endpoint` | string | `"softphone"` | PJSIP endpoint name for your softphone. |
| `telephony.softphone.username` | string | `"softphone"` | SIP username for softphone authentication. |
| `telephony.softphone.bind` | string (`host:port`) | `"127.0.0.1:5060"` | Local/VPN bind address for softphone SIP transport. |
| `telephony.softphone.public_domain` | string (`host:port`) | `"pbx.example.com:5060"` | Host:port displayed on the UI status page. |
| `telephony.twilio.bind` | string (`host:port`) | `"0.0.0.0:5062"` | Public UDP bind address for Twilio SIP signaling. |
| `telephony.twilio.external_ip` | IPv4/IPv6 | `"203.0.113.10"` | Static public IP of this Linux host (NAT traversal). |
| `telephony.twilio.local_nets` | list[CIDR] | `["10.0.0.0/8", ...]` | Private CIDRs excluded from NAT rewriting. |
| `telephony.twilio.termination_domain` | hostname | `"your-trunk.pstn.twilio.com"` | Twilio Elastic SIP Trunk termination URI domain. |
| `telephony.twilio.signaling_ips` | list[CIDR] | Twilio NA CIDRs | Allowed inbound Twilio SIP signaling IP ranges. |

### `asterisk` & `agent`

| Key | Type | Default | Description |
|---|---|---|---|
| `asterisk.agent_host` | loopback | `"127.0.0.1"` | AudioSocket host (loopback enforced). |
| `asterisk.agent_port` | int | `9092` | AudioSocket port. |
| `asterisk.ami_host` | loopback | `"127.0.0.1"` | AMI host (loopback enforced). |
| `asterisk.ami_port` | int | `5038` | AMI port. |
| `asterisk.ami_user` | identifier | `"phoneagent"` | AMI username (secret from `AMI_SECRET` env). |
| `agent.bind_host` | loopback | `"127.0.0.1"` | Bind host for AudioSocket and Control API (loopback enforced). |
| `agent.audiosocket_port` | int | `9092` | AudioSocket TCP port. |
| `agent.control_port` | int | `9093` | Internal authenticated Control API port (never expose). |
| `agent.control_url` | loopback URL | `"http://127.0.0.1:9093"` | URL used by `phone-ui` to reach `phone-agent` (loopback enforced). |
| `agent.max_active_outbound` | int | `1` | Max concurrent outbound calls (clamped `1..3`). |
| `agent.daily_outbound_cap` | int | `20` | Rolling 24h outbound cap (clamped `1..50`; cannot be disabled). |
| `agent.dial_timeout_s` | int | `75` | Seconds before an unanswered outbound call is marked `no_answer`. |
| `agent.max_inbound_s` | int | `360` | Max inbound AI call duration in seconds. |
| `agent.max_outbound_s` | int | `7200` | Max outbound AI call duration in seconds. |
| `agent.ring_timeout_s` | int | `40` | Seconds to wait for AMI `BridgeEnter` confirmation. |
| `agent.max_session_rotations` | int | `30` | Planned `GoAway` session rotation budget per call (covers >2h holds). |
| `agent.max_session_error_retries` | int | `3` | Consecutive transient error / unexpected EOF retry budget. |
| `agent.retry_backoff_base_s` | float | `1.0` | Exponential backoff base delay in seconds. |
| `agent.retry_backoff_max_s` | float | `15.0` | Maximum backoff delay in seconds. |
| `agent.debug_dump_audio` | bool | `false` | Debug raw uplink audio dump (keep `false` in production). |

### `llm`, `stt`, `records`, `learner`, `ui`, `notifications`, `storage`

| Key | Type | Default | Description |
|---|---|---|---|
| `llm.gcp_project` | string | `""` | Google Cloud project ID (overridden by `GCP_PROJECT` env). |
| `llm.live_model` | string | `"gemini-3.8-live"` | Gemini Live model ID (overridden by `LIVE_MODEL` env). |
| `llm.live_location` | string | `"us-central1"` | Vertex AI region for Gemini Live. |
| `llm.voice_name` | string | `"Aoede"` | Gemini Live prebuilt voice name. |
| `llm.learn_model` | string | `"gemini-3.7-flash"` | Model used by optional learner (overridden by `LEARN_MODEL` env). |
| `llm.learn_location` | string | `"global"` | Vertex AI region for learner model. |
| `stt.model` | string | `"whisper-base"` | Voicemail STT model (`whisper-*` or `cohere-transcribe-2.0-nano`). |
| `stt.min_seconds` | float | `1.5` | Shorter voicemail recordings with no speech are skipped. |
| `records.backend` | `"sqlite" \| "postgres"` | `"sqlite"` | Persistence backend (`postgres` requires `DATABASE_URL` env). |
| `records.sqlite_path` | string | `"/var/lib/phone-assistant/calls.db"` | SQLite database file path. |
| `learner.enabled` | bool | `false` | **OFF by default.** Enables periodic memory learning (rules require owner `/approve`). |
| `learner.settle_seconds` | int | `600` | Wait time after ingestion before learner sweeps a record. |
| `learner.sweep_interval_seconds` | int | `300` | Interval between learner sweeps. |
| `ui.bind_host` | string | `"127.0.0.1"` | Bind host for Web UI (put behind HTTPS reverse proxy). |
| `ui.port` | int | `8790` | Web UI HTTP port. (External MCP adapter is deferred out of Phase 1 core.) |
| `ui.public_url` | string | `"https://phone.example.com"` | Public HTTPS base URL (enables `Secure` cookies when `https://`). |
| `notifications.telegram_edit_interval_s` | float | `2.5` | Minimum seconds between live Telegram card edits. |
| `notifications.telegram_commands_enabled` | bool | `true` | Set `false` for read-only Telegram notifications. |
| `storage.recording_enabled` | bool | `false` | **OFF by default** at EVERY entry point (AI, voicemail fallback, `*97`). |
| `storage.recording_retention_days` | int | `30` | Delete recordings older than N days (`0` disables pruning). |
| `storage.spool_dir` | string | `"/var/spool/asterisk/callrec"` | Asterisk call recording spool directory. |
| `storage.outgoing_dir` | string | `"/var/spool/asterisk/outgoing"` | Asterisk call-file spool directory. |
| `storage.learn_path` | string | `"/var/lib/phone-assistant/learned.json"` | JSON file for learned memory. |
| `storage.prompts_dir` | string | `""` | Optional override directory for prompt templates (empty = packaged prompts). |

---

## `.env` Secret Variables

| Variable | Required | Description |
|---|---|---|
| `CONFIG_PATH` | Optional | Path to `config.yaml` (defaults to `./config.yaml`). |
| `UI_PASSWORD` | At least one of `UI_PASSWORD`/`UI_TOKEN` | Password for Web UI `/login`. |
| `UI_TOKEN` | At least one of `UI_PASSWORD`/`UI_TOKEN` | Bearer token (and login credential) for Web UI. |
| `UI_SESSION_SECRET` | Recommended | Distinct random HMAC key for UI session cookies (random per-process if omitted). |
| `CONTROL_API_TOKEN` | **Yes** | Shared Bearer token between `phone-ui` and `phone-agent` (`127.0.0.1:9093`). |
| `AMI_SECRET` | **Yes** | Asterisk Manager Interface password (`127.0.0.1:5038`). |
| `SOFTPHONE_PASSWORD` | **Yes** | PJSIP password for your softphone extension. |
| `GCP_PROJECT` | **Yes** | Overrides `llm.gcp_project`. |
| `GOOGLE_APPLICATION_CREDENTIALS` | If off-GCP | Path to Vertex AI service account JSON. |
| `DATABASE_URL` | If `records.backend=postgres` | PostgreSQL connection string. |
| `CALENDAR_ICS_URL` | Optional | Private ICS feed URL for `check_availability`. |
| `TELEGRAM_BOT_TOKEN` | Optional | Telegram Bot API token. |
| `TELEGRAM_CHAT_ID` | Optional | Authorized owner Telegram chat ID. |
| `TELEGRAM_USER_ID` | Optional | Authorized owner Telegram numeric user ID (defaults to `TELEGRAM_CHAT_ID` for private chats). |
