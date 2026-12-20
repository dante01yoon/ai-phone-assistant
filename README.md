# AI Phone Assistant

An open-source, self-hosted, bilingual AI phone assistant you control. It screens forwarded US calls, navigates phone menus (IVR), waits silently on hold (`hold_for_me`), and bridges you into the live conversation when a human is ready.

> **Status:** Developer preview (Phase 1, Milestone 1). Supports **one** deployment stack: **single Ubuntu 24.04 LTS host (systemd + Asterisk 20) + Twilio US Elastic SIP Trunking + Google Cloud Vertex AI (Gemini Live)**. Korean is supported as a conversation/prompt language; a Korean SIP trunk is not bundled. **Outbound recording is off/unsupported in this preview.**

## What It Does

- **Inbound screening:** Answers forwarded calls, discloses it is an AI assistant, takes structured messages, checks calendar availability (optional ICS), and transfers VIP / code-word / urgent callers to your phone (VIP and code-word triggers are enforced in code outside the model, with code-word redaction).
- **Silent Hold-for-Me (`hold_for_me`):** Places an outbound call, navigates automated IVR menus via AMI `PlayDTMF`, suppresses outgoing AI audio while on hold, and when a live human answers, speaks one short handoff line and transfers to you immediately.
- **Outbound Task Calls (`task`):** Calls on your behalf with an explicit AI disclosure, follows your task instructions, accepts live private mid-call instructions, and lets you take over at any time.
- **Authenticated Web UI + Optional Telegram:** View call records, watch live transcripts, send private mid-call instructions, or take over / hang up.

## Architecture (Single Linux Host)

```text
PSTN <-> Twilio US Elastic SIP Trunk (UDP 5062 + RTP 10000-20000)
                |
         [ Asterisk 20 ]  (extensions.conf, pjsip, loopback AMI 127.0.0.1:5038)
            |        ^
   AudioSocket       |  AMI PlayDTMF / BridgeEnter / opt-in MixMonitor / AstDB / call files
  (127.0.0.1:9092)   |
            v        |
      [ phone-agent ] <---> Google Cloud Vertex AI (Gemini Live)
         |       ^
         |       |  Authenticated Control API (127.0.0.1:9093, Bearer token)
         v       |
   [ SQLite / Postgres ] <--- [ phone-ui ] (127.0.0.1:8790, login + Secure cookies)
         ^
         |
   [ phone-worker ] (voicemail STT + recording retention cleanup)

   Optional: [ Telegram Adapter ] (notifications + sender-authenticated owner commands)
```

## Data Flows & Privacy (Important)

Self-hosting gives you control over your infrastructure and database, **not** local-only processing:

| Data | Destination |
|---|---|
| **Live call audio, transcription & session-resumption state** | **Google Cloud Vertex AI (Gemini Live)** in real time (and provider-side resumption tokens) |
| **PSTN voice & SIP signaling** | **Twilio** (your own Elastic SIP Trunk account) |
| **Live call cards & alerts (optional)** | **Telegram** (only if `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` are configured) |
| **Call records & transcripts** | Your Linux host (SQLite by default, or optional PostgreSQL) |
| **Audio recordings (OFF by default)** | Your Linux host (`storage.recording_enabled: false` disables recording at EVERY entry point; auto-pruned after `recording_retention_days`) |
| **Self-learning memory (OFF by default)** | Sent to Vertex AI (`llm.learn_model`) only if you enable `learner.enabled: true` |

## Quick Start

1. **Install Python 3.12 package & run checks locally:**
   ```bash
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev]"
   make check
   ```
2. **Configure (keep real secrets ONLY under `/etc/phone-assistant`, NEVER in the repo checkout):**
   - Copy `config.example.yaml` to `/etc/phone-assistant/config.yaml` (or a local path outside the checkout for dev) and fill in your name, Twilio DID, public IP, and GCP project. See [docs/CONFIG.md](docs/CONFIG.md).
   - Copy `.env.example` to `/etc/phone-assistant/.env` (`chmod 640`, `chown root:phoneassistant`) and replace ALL placeholder secrets (`UI_PASSWORD`/`UI_TOKEN`, `UI_SESSION_SECRET`, `CONTROL_API_TOKEN`, `AMI_SECRET`, `SOFTPHONE_PASSWORD`). Placeholder values are rejected at startup. Do **not** store real `.env` or service-account JSON files inside the repository tree.
3. **Deploy on Ubuntu 24.04 LTS with Asterisk 20:**
   - Follow [deploy/systemd/README.md](deploy/systemd/README.md) to install with `[stt-whisper]`, generate spoken prompts (`scripts/generate_sounds.py`), render Asterisk configs (`phone-asterisk-config`), and start `phone-agent`, `phone-ui`, and `phone-worker`.
   - Put `phone-ui` (`127.0.0.1:8790`) behind HTTPS (Caddy, nginx, or Tailscale).
4. **Run the executable Asterisk 20 Local-channel e2e harness (on Ubuntu 24.04):**
   ```bash
   sudo apt-get update && sudo apt-get install -y asterisk python3.12 python3.12-venv sox espeak-ng
   bash scripts/e2e_asterisk.sh
   ```
   Starts a private Asterisk 20 instance on non-default loopback ports (no external trunk or Gemini API needed) and verifies forwarding loop guard, recording-off, IVR DTMF order, owner accept/refuse `BridgeEnter`, and post-disclosure recording. See [docs/E2E_SCENARIOS.md](docs/E2E_SCENARIOS.md).

## Important Operational Notes

- **Outbound Caller ID is your Twilio DID, not your mobile number.** Conditional forwarding preserves inbound reachability on your mobile number; outbound calls originate from your Twilio DID.
- **Security defaults:**
  - Web UI requires `UI_PASSWORD` or `UI_TOKEN` (fails closed if unset), uses `HttpOnly` + `Secure` cookies (on HTTPS `public_url`), and sets `Cache-Control: no-store`.
  - Internal Control API (`127.0.0.1:9093`) and AudioSocket (`127.0.0.1:9092`) are enforced loopback-only; Control API requires `CONTROL_API_TOKEN`.
  - Asterisk AMI (`127.0.0.1:5038`) is loopback-only with minimal permissions (`read=call`, `write=call`; no `system` or `command`).
- **Non-disableable safety defaults:**
  - AI disclosure is always injected; inbound recording (when opted in) is controlled deterministically by Asterisk: `MixMonitor` / `Record()` starts ONLY after `Playback(custom/disclosure_rec)` / `Playback(custom/greet_rec_*)` returns `PLAYBACKSTATUS=SUCCESS`. Outbound recording is off/unsupported in this preview.
  - Emergency and N11/short service numbers (`911`, `933`, `988`, `211`–`811`, `112`, `119`, `999`, `000`) are blocked in Python normalization and in the Asterisk dialplan (`[from-softphone]`, `[out]`, and `[owner-ring]`).
  - Daily outbound calls are capped in code (`1`–`50`, default `20`).
  - The assistant refuses to authorize payments, contracts, or share card/SSN/ID/DOB details.

## Cost Notes

You pay your own providers directly:
- **Twilio Elastic SIP Trunking:** Monthly DID rental + per-minute US origination/termination (two PSTN legs are billed while bridged to your mobile phone).
- **Google Cloud Vertex AI (Gemini Live):** Billed per audio input/output minute. Long holds stream audio continuously and dominate cost per successful handoff.
- **Linux VM:** A 2 vCPU VM with a static IPv4 address.

## Legal & Safety Disclaimers

This project is software for personal experimentation and is **not legal advice**.

- **Emergency calls (911 / E911 / 112 / 119) are NOT supported.** Emergency numbers are intentionally blocked. Do not use this system as a primary phone line.
- **Call recording consent laws:** Recording is **OFF by default** at every entry point (`storage.recording_enabled: false`). All-party consent jurisdictions (e.g. CA, FL, IL, MD, MA, PA, WA) require prior consent from all parties before recording. Consult legal counsel before enabling recording.
- **AI voice & outbound calling regulations (TCPA / FCC):** In the US, AI-generated voices are covered by TCPA restrictions on artificial/prerecorded voices (47 CFR §64.1200). Calling mobile numbers with an AI voice may require prior express consent even for a single non-marketing call.

## License

[GNU AGPL-3.0](LICENSE). If you run a modified version as a network service, you must offer its source to its users.
