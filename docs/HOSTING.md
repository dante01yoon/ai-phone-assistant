# Hosting Guide

This guide covers running your own copy end to end: picking a server, opening the right ports, connecting a phone number, and reaching the web UI safely. The package install itself is in [deploy/systemd/README.md](../deploy/systemd/README.md).

## What you need

| Piece | Minimum | Notes |
|---|---|---|
| Linux server | 2 vCPU, 4 GB RAM, 20 GB disk, **Ubuntu 24.04 LTS** | Must have a **static public IPv4**. Any cloud or a home server works. |
| Phone number + SIP trunk | Twilio Elastic SIP Trunking + one US DID | Other trunks: see [PROVIDERS.md](PROVIDERS.md). |
| Realtime voice model | Google Cloud project with Vertex AI enabled | Service account with `Vertex AI User`. |
| Private access to the UI | Tailscale (recommended) or Caddy/nginx with HTTPS | The UI binds to `127.0.0.1:8790` only. |

## 1. Create the server

Any provider works as long as the server keeps a static IPv4 and you can open UDP ports. Examples:

| Provider | Example size | Static IP |
|---|---|---|
| Google Cloud | `e2-medium` (or `e2-small` with whisper-base STT) | Reserve an external static address |
| AWS | EC2 `t3.medium` / Lightsail 4 GB | Elastic IP / Lightsail static IP |
| Azure | `B2s` | Static public IP resource |
| Hetzner / DigitalOcean / Vultr | 2 vCPU / 4 GB | Public IPv4 included |
| Home server | Any x86_64 or arm64 box | Needs a static IP and port forwarding of the ports below |

Put the server near your trunk's region (for Twilio US, an East or Central US region) to keep audio latency low.

## 2. Open only these ports

| Port | Protocol | Allow from | Why |
|---|---|---|---|
| 5062 | UDP (and TCP if you use it) | Your trunk's signaling IPs (Twilio NA: see `telephony.twilio.signaling_ips` in `config.example.yaml`) | SIP signaling |
| 10000–20000 | UDP | Your trunk's media IP ranges (check Twilio's current list) | RTP audio (Asterisk default range) |
| 22 | TCP | Your IP or Tailscale only | SSH |

Do **not** expose 5038 (AMI), 9092 (AudioSocket), 9093 (control API) or 8790 (UI). They are loopback-only by design.

## 3. Install

Follow [deploy/systemd/README.md](../deploy/systemd/README.md) on the server. It stages only the tracked release files (`scripts/stage_release.py`), installs into a root-owned venv, writes secrets only to `/etc/phone-assistant`, renders Asterisk configs, and starts three systemd units: `phone-agent`, `phone-ui`, `phone-worker`.

Verify before connecting a real number:

```bash
make install-check            # generated config, permissions, staging secret exclusion
bash scripts/e2e_asterisk.sh  # 12 Asterisk scenarios on private loopback ports, no trunk needed
```

## 4. Connect the phone number (Twilio)

1. Buy a US number and create an **Elastic SIP Trunk**.
2. **Origination** (calls coming in): add the URI `sip:<your-static-ip>:5062`.
3. **Termination** (calls going out): pick a termination domain (put it in `telephony.twilio.termination_domain`) and add your server's static IP to the **IP Access Control List**. No SIP password is stored on the server.
4. Assign the number to the trunk and set `telephony.us_did` to it.
5. Recommended: block emergency and premium destinations in Twilio's geo-permissions as well. The software already blocks 911/N11.

## 5. Point your real phone at it

Keep your own mobile number and turn on **conditional call forwarding** (no answer / busy / unreachable) to the Twilio number. The activation codes differ by carrier, so check your carrier's help page. Unanswered calls then go to the assistant, and you still get first ring.

## 6. Reach the UI and alerts

- **Tailscale (recommended):** install Tailscale on the server and run `tailscale serve --bg 8790`. Open the HTTPS URL from your devices, then set `ui.public_url` to it.
- **Caddy:** `phone.example.com { reverse_proxy 127.0.0.1:8790 }`, ideally with an IP allowlist or SSO in front of it.
- **Telegram (optional):** set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_USER_ID` for live call cards, `/call`, and rule approvals.

## 7. Try the UI without any of the above

```bash
uv run scripts/demo_ui.py   # http://127.0.0.1:8790, password: demo
```

This runs the real UI with fictional calls and one scripted live call. No phone line or cloud account is needed. The same pages are published as a [browser demo](https://dante01yoon.github.io/ai-phone-assistant/).

## Operating it

- Logs: `journalctl -u phone-agent -f`
- Asterisk console: `sudo asterisk -rvvv`
- Upgrades: pull the new tag, re-run `scripts/stage_release.py` to a new directory, reinstall the venv, then restart the units.
- Backups: `/etc/phone-assistant` (secrets; store encrypted) and `records.sqlite_path` (call history).
- Costs scale with **AI minutes**. Long holds stream audio the whole time, so `agent.max_outbound_s` and `agent.daily_outbound_cap` are your budget controls.
