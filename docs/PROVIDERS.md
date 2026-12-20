# Using Other Providers and Clouds

The developer preview is tested with exactly one stack: **Twilio Elastic SIP + Google Vertex AI (Gemini Live) + Ubuntu 24.04**. Everything else below is a porting guide, not a supported configuration. The integration points are small and isolated on purpose, so each swap touches one file.

## Where each provider plugs in

| Layer | Today | File | What a port has to change |
|---|---|---|---|
| SIP trunk | Twilio (IP-ACL auth) | `src/phone_assistant/asterisk_config.py` (`render_pjsip_trunks_conf`, the `twilio` endpoint) | PJSIP endpoint, `identify` match IPs, outbound `Dial()` target |
| Realtime voice model | Gemini Live on Vertex | `src/phone_assistant/agent.py` (`_connect_live`, `_build_tools`) | Session open, audio frames in and out, tool calls, transcripts, resumption |
| Learner / summaries | Gemini on Vertex | `src/phone_assistant/learner.py` | One text-generation call |
| Voicemail STT | faster-whisper or Cohere (local) | `src/phone_assistant/worker.py` | Already pluggable via `stt.model` |
| Records | SQLite or Postgres | `src/phone_assistant/records.py` | Already pluggable via `records.backend` |
| Host | Ubuntu 24.04 + systemd | `deploy/systemd/` | Any Linux that ships Asterisk 20 and Python 3.12 |

## SIP trunks other than Twilio

Asterisk speaks plain SIP, so any trunk that delivers calls to `sip:<ip>:5062` works with small config changes:

- **Telnyx, SignalWire, Plivo, Vonage, Bandwidth:** replace the `twilio` endpoint's `identify` IPs with the provider's signaling ranges and point the outbound `Dial()` at their termination host. Use IP authentication if offered. For credential auth, add a PJSIP `auth` section and keep the password in `.env`, never in `config.yaml`.
- **Korean numbers (070 / 050 / mobile):** Korean carriers need a Korean SIP provider and identity checks. `telephony.kr_did` is reserved for this, but no Korean trunk is bundled. Korean already works as a **conversation language** on a US number.
- Keep the loop guard (calls from your own DID are rejected) and the emergency/N11 blocks in every new outbound path. `scripts/e2e_asterisk.sh` checks both.

## Voice models other than Gemini Live

The agent needs a **bidirectional streaming** model with audio in, audio out, function calling, and transcripts. `agent.py` already has a seam for this: `live_session_factory` lets you inject a different session object, and the tests use it.

| Option | Fit | Notes |
|---|---|---|
| Gemini Live via **Gemini API key** (no Vertex) | Easiest | Same SDK: `genai.Client(api_key=...)` instead of `vertexai=True`. |
| **OpenAI Realtime** (or Azure OpenAI Realtime) | Good | WebSocket session; map `press_keys`, `transfer_to_owner` and `end_call` to Realtime tools; resample 8 kHz telephony audio to the model's rate. |
| STT → LLM → TTS pipeline (Deepgram/Whisper + any LLM + ElevenLabs/Cartesia) | Flexible, more latency | Lets you run open models. Barge-in and silent-hold detection become your job. |
| Fully local (Whisper + local LLM + Piper) | Private, highest latency | Needs a GPU box. Fine for screening, weak for real-time IVR. |

Whatever you choose, the safety rules stay **outside the model**:
- AI disclosure is injected.
- VIP and code-word routing is matched in Python.
- Recording is gated by Asterisk `PLAYBACKSTATUS`.
- A recording refusal is terminal in the PBX.

Port the unit tests in `tests/test_truthful_agent_and_ami.py` along with the model.

## Clouds other than Google Cloud

Compute is just a Linux VM, so any cloud or a home server works (see [HOSTING.md](HOSTING.md)). The only Google-specific piece is **Application Default Credentials** for Vertex:

- **On AWS, Azure, Hetzner and others:** set `GOOGLE_APPLICATION_CREDENTIALS=/etc/phone-assistant/gcp-sa.json` (0640 root:phoneassistant), or use workload identity federation. Or switch to a Gemini API key or another model provider as described above.
- **Records:** use a managed Postgres (RDS, Cloud SQL, Neon, Supabase) via `DATABASE_URL` with `records.backend: postgres`.
- **Containers / Kubernetes:** possible but not recommended for the preview. RTP needs host networking or a large UDP port range, and Asterisk must share loopback with `phone-agent`.

## Contributing a provider

Open an issue first. A provider port is accepted when it includes:
- config schema changes with validation;
- unit tests through the injection seam;
- passing `scripts/e2e_asterisk.sh`;
- a short section in this file.
