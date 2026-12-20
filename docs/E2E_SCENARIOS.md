# Local-Channel End-to-End Test Scenarios (Asterisk 20)

These scenarios validate the live Asterisk dialplan (`extensions.conf`) using Asterisk `Local/`
channels on a Linux host with Asterisk 20 installed. Unit tests in `tests/` cover the Python logic
deterministically with a fake AMI server and fake realtime provider; the table below is the
release-gate e2e checklist for a host running Asterisk 20.

> **Status:** Unverified in this local macOS dev environment (no Asterisk 20 daemon running here).
> Run on the target Linux host after `phone-asterisk-config`.

| # | Scenario | Asterisk Local-Channel Setup / Command | Required Assertion |
|---|---|---|---|
| 1 | **Inbound normal, VIP, blocked, agent-down fallback** | `asterisk -rx "channel originate Local/s@test-us extension s@test-caller-en"` (repeat with `database put vip +15550100123 Mom`, `database put block +15550100123 1`, and with `phone-agent` stopped) | Normal & VIP both speak AI disclosure; VIP rings owner; blocked hangs up silently; agent-down falls back to `[vm]`. |
| 2 | **IVR multi-step menu (digits in order)** | `asterisk -rx "database del test ivrkeys"` then dial `test-ivr` in `hold_for_me` mode | Receiving channel observes expected DTMF digits in exact order in `asterisk -rx "database get test ivrkeys"`, and `press_keys` only returns `ok: true` after AMI confirms each digit. |
| 3 | **Owner accepts, refuses, misses, or caller disconnects** | Set `database put owner dial Local/s@test-owner/n` (accept), `Local/s@test-owner-refuse/n` (refuse), or `Local/s@test-owner-miss/n` (miss); trigger transfer | Accept: `ownerredir=1`, `BRIDGERESULT=SUCCESS`, bidirectional audio, `outcome=transfer`. Refuse/miss/disconnect: `ownerup` is `0` or `failed`, `outcome != transfer`, AI resumes and apologizes, AstDB keys cleaned up by `[ai-done]`. |
| 4 | **Conditional forwarding loop guard** | Originate inbound call with `CALLERID(num)=${OWN_DID}` without `test/selfcall/<caller>`; then repeat once after `database put test/selfcall +15550109999 1` | Without flag: rejected immediately with `Hangup(17)` (no AI session, no loop). With scoped one-shot flag: passes once and deletes `test/selfcall/<caller>`. |
| 5 | **Long hold + session interruption** | Dial `test-ivr` in `hold_for_me` mode with simulated `go_away` / transient disconnect | Session resumes within retry budget with backoff; no duplicate DTMF pressed; no premature introduction while on hold. |
| 6 | **Concurrent calls -> recording association** | Originate two simultaneous inbound calls (`recording_enabled: true`) | Each call record in SQLite stores its own `call_uuid` and `recording_path`; `/call/<id>` serves the exact `.wav` for that call, never the other call's file. |
| 7 | **Recording declined** | Inbound call with `recording_enabled: true` where caller declines recording | `StopMixMonitor` called immediately; partial `.wav` deleted; no call record, transcript, or memory entry persisted. |
