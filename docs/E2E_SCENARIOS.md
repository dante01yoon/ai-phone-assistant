# Local-Channel End-to-End Test Scenarios (Asterisk 20)

These scenarios validate the live Asterisk dialplan (`extensions.conf`) using Asterisk `Local/`
channels on a Linux host with Asterisk 20 installed. Unit tests in `tests/` cover the Python logic
deterministically with a fake AMI server and fake realtime provider; the table below is the
release-gate e2e checklist for a host running Asterisk 20.

> **Status:** Automated by `bash scripts/e2e_asterisk.sh`. All 12 scenarios passed on Ubuntu 24.04 LTS with Asterisk 20.6.0 (run twice in a row, 2026-12-19).

| # | Scenario | Asterisk Local-Channel Setup / Command | Required Assertion |
|---|---|---|---|
| 1 | **Inbound normal, VIP, blocked, agent-down fallback** | `asterisk -rx "channel originate Local/s@test-us extension s@test-caller-en"` (repeat with `database put vip +15550100123 Mom`, `database put block +15550100123 1`, and with `phone-agent` stopped) | Normal & VIP both speak AI disclosure; VIP rings owner; blocked hangs up silently; agent-down falls back to `[vm]`. |
| 2 | **IVR multi-step menu (digits in order)** | `asterisk -rx "database del test ivrkeys"` then dial `test-ivr` in `hold_for_me` mode | Receiving channel observes expected DTMF digits in exact order in `asterisk -rx "database get test ivrkeys"`, and `press_keys` only returns `ok: true` after AMI confirms each digit. |
| 3 | **Owner accepts, refuses, misses, or caller disconnects** | Set `database put owner dial Local/s@test-owner/n` (accept), `Local/s@test-owner-refuse/n` (refuse), or `Local/s@test-owner-miss/n` (miss); trigger transfer | Accept: `ownerredir=1`, `BRIDGERESULT=SUCCESS`, bidirectional audio, `outcome=transfer`. Refuse/miss/disconnect: `ownerup` is `0` or `failed`, `outcome != transfer`, AI resumes and apologizes, AstDB keys cleaned up by `[ai-done]`. |
| 4 | **Conditional forwarding loop guard** | Originate inbound call with `CALLERID(num)=${OWN_DID}` without `test/selfcall/<caller>`; then repeat once after `database put test/selfcall +15550109999 1` | Without flag: rejected immediately with `Hangup(17)` (no AI session, no loop). With scoped one-shot flag: passes once and deletes `test/selfcall/<caller>`. |
| 5 | **Long hold + session interruption** | Dial `test-ivr` in `hold_for_me` mode with simulated `go_away` / transient disconnect | Session resumes within retry budget with backoff; no duplicate DTMF pressed; no premature introduction while on hold. |
| 6 | **Concurrent calls -> recording association** | Originate two simultaneous inbound calls (`recording_enabled: true`) | Each call record in SQLite stores its own `call_uuid` and `recording_path`; `/call/<id>` serves the exact `.wav` for that call, never the other call's file. |
| 7 | **Recording declined** | Inbound call with `recording_enabled: true` where caller declines recording | `StopMixMonitor` called immediately; partial `.wav` deleted; no call record, transcript, or memory entry persisted. |
| 8 | **Voicemail when no answer + disclosure** | Owner dial target `Local/s@test-owner-miss/n`; let ring timeout expire and enter `[vm]` | Voicemail greeting includes the AI disclosure line (Korean: "안녕하세요, AI 음성 비서입니다. 녹음이 시작됩니다."); `Record()` runs only after disclosure completes (barge-in blocked during disclosure); `.wav` + JSON metadata written. |
| 9 | **Missing voicemail disclosure** | Remove the Korean voicemail greeting disclosure prompt, then let the call enter `[vm]` | `Record()` is skipped, and zero `.wav` and zero JSON metadata files are written. |
| 10 | **Recording refused, then late owner pickup** | `database put aiout recording_declined` and `database put ownerup failed` and `database put ringattempt 1` and `database put ownerchan Local/s@test-owner/n`; then run `transfer` | Late pickup is not bridged; no `ChannelRedirect` attempted; guard blocks redirect when any of `aiout=recording_declined` / `ownerup=failed` / `ringattempt` missing. |
| 11 | **Isolated refusal guard** | Set only `aiout=recording_declined`, with `ringattempt` intact and no `ownerup=failed`; then run `transfer` | The caller stays alive, `ringattempt` stays intact, and only `aiout=recording_declined` is set. The late pickup is not bridged and no `ChannelRedirect` is attempted. |
| 12 | **Isolated ringattempt guard** | Delete `ringattempt`, with no `recording_declined`; then run `transfer` | The caller stays alive, `ringattempt` is deleted, and no `recording_declined` is set. The late pickup is not bridged and no `ChannelRedirect` is attempted. |

The driver's progress labels run from `[1/12]` to `[12/12]`, matching the 12 checks above.

## Automated Coverage

`scripts/e2e_asterisk.sh` is the repeatable local-channel driver. It installs a temporary
dialplan (`extensions.conf` + `asterisk.conf` overrides under `/tmp/asterisk-e2e`), starts an
isolated Asterisk instance, runs the twelve checks (inbound normal/VIP/blocked/agent-down, IVR
digits, owner accept/refuse/miss, forwarding loop guard, long hold + interruption, concurrent
recording association, recording declined, voicemail disclosure, missing voicemail disclosure,
and the late-pickup guards), then tears everything down. No real PSTN trunk or AI provider is
contacted; the Python service is stubbed with a fake realtime provider.

```bash
sudo bash scripts/e2e_asterisk.sh
```

Requirements: Asterisk 20, root (or passwordless sudo), and `python3`. The script exits non-zero
on the first failed assertion and prints the Asterisk log tail for diagnosis.

## Manual / Hardware-Only Scenarios

The following cannot be validated with `Local/` channels alone and require a real SIP trunk
(e.g. a Twilio/Telnyx DID) plus a live realtime provider session:

- **Real PSTN audio quality / DTMF transport (RFC 2833 vs SIP INFO)** through the trunk.
- **Provider session limits and reconnection** under real network jitter (the automated test
  simulates `go_away`, but not actual WebSocket drops mid-audio).
- **Owner phone ringing on a real mobile** and caller-ID presentation on the owner's handset.
- **Recording consent law** per jurisdiction: the disclosure prompt is played, but legal
  sufficiency is the operator's responsibility.
