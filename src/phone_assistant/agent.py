"""Live AI phone assistant: Asterisk AudioSocket <-> Gemini Live (Vertex AI).

Truthful & safe execution guarantees:
- Disclosure & recording are deterministic in Asterisk: inbound plays custom/disclosure_rec before
  starting MixMonitor; outbound recording is unsupported/off in this preview. No text heuristics.
- Owner takeover subscribes to AMI BridgeEnter BEFORE originating the ring, stores ringattempt/<AUID>
  so both caller and owner legs share the attempt ID, and correlates stable Uniqueids in one bridge.
- Terminal disposition (aiout/<AUID>) is published BEFORE closing AudioSocket (no voicemail race).
- Tool-call replay protection caches executed tool IDs across resumed sessions; timeouts record 'timeout'.
- Code-word detection and redaction run over an accumulated caller transcript window + model reasons.
- hold_for_me opens outgoing audio ONLY after ring submission succeeds, and closes it again on failure.
"""

from __future__ import annotations

import asyncio
import audioop
import hmac
import json
import os
import re
import time
import urllib.request
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from .config import AppConfig, load_config
from .pbx import AsteriskPBX
from .prompts import render_inbound_prompt, render_outbound_prompt
from .records import RecordsStore, build_records_store
from .safety import Refused, normalize_number, redact_secrets

KIND_HANGUP, KIND_UUID, KIND_AUDIO = 0x00, 0x01, 0x10
VALID_OUT_MODES = ("task", "hold_for_me")


def _build_tools(types_mod: Any, tz_name: str, mode: str, out_mode: str = "task") -> list[Any]:
    take_message = types_mod.FunctionDeclaration(
        name="take_message",
        description="Capture the caller's message for the owner (saved when the call finishes).",
        parameters={
            "type": "object",
            "required": ["name", "reason"],
            "properties": {
                "name": {"type": "string", "description": "Caller's name and company if given."},
                "callback_number": {"type": "string"},
                "reason": {"type": "string", "description": "What they want, with any dates, times, and numbers."},
                "urgency": {"type": "string", "enum": ["low", "normal", "high"]},
                "requested_time": {"type": "string", "description": "Requested meeting time, if any."},
            },
        },
    )
    check_availability = types_mod.FunctionDeclaration(
        name="check_availability",
        description="Free and busy times on the owner's calendar for one day.",
        parameters={
            "type": "object",
            "required": ["date"],
            "properties": {"date": {"type": "string", "description": f"YYYY-MM-DD in {tz_name}."}},
        },
    )
    transfer_to_owner = types_mod.FunctionDeclaration(
        name="transfer_to_owner",
        description="Request ringing the owner's phone to bridge this call.",
        parameters={
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "Caller's or representative's name, if known."},
                "reason": {"type": "string", "description": "Urgent reason or representative answered."},
            },
        },
    )
    end_call = types_mod.FunctionDeclaration(
        name="end_call",
        description="Hang up after saying goodbye (or immediately if recording is declined).",
        parameters={
            "type": "object",
            "properties": {
                "spam": {"type": "boolean"},
                "recording_declined": {"type": "boolean"},
                "reason": {"type": "string"},
            },
        },
    )
    report_result = types_mod.FunctionDeclaration(
        name="report_result",
        description="Capture what happened on this outbound call (saved when the call finishes).",
        parameters={
            "type": "object",
            "required": ["result"],
            "properties": {
                "result": {"type": "string", "description": "What was agreed or learned."},
                "success": {"type": "boolean"},
                "follow_up": {"type": "string"},
            },
        },
    )
    press_keys = types_mod.FunctionDeclaration(
        name="press_keys",
        description="Queue phone keypad keys (DTMF) to navigate an automated menu.",
        parameters={
            "type": "object",
            "required": ["keys"],
            "properties": {
                "keys": {"type": "string", "description": "Digits, * and #, in order; w = half-second pause."},
            },
        },
    )

    if mode == "out":
        if out_mode == "hold_for_me":
            return [types_mod.Tool(function_declarations=[press_keys, transfer_to_owner, report_result, end_call])]
        return [
            types_mod.Tool(
                function_declarations=[report_result, press_keys, check_availability, transfer_to_owner, end_call]
            )
        ]
    return [types_mod.Tool(function_declarations=[take_message, check_availability, transfer_to_owner, end_call])]


@dataclass
class Call:
    uuid: str
    mode: str = "in"  # in | out
    out_mode: str = "task"  # task | hold_for_me (for outbound)
    number: str = ""
    name: str = ""
    task: str = ""
    lang: str = "en"
    started: float = field(default_factory=time.time)
    state: str = "live"  # dialing | live | takeover | ended
    lines: list[list[str]] = field(default_factory=list)
    message: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    outcome: str = "done"  # done | transfer | failed | timeout | no_answer | cancel_requested | recording_declined
    spam: bool = False
    recording_declined: bool = False
    recording_path: str = ""
    handoff_allowed: bool = False  # For hold_for_me: outgoing audio muted until ring submission succeeds
    ending: bool = False
    vip: str = ""
    codeword: str = field(default="", repr=False)
    raw_caller_window: str = field(default="", repr=False)
    ringing: bool = False
    active_ring_id: str = ""
    transfers: int = 0
    record_id: int | None = None
    live: Any = None
    transfer_task: asyncio.Task[bool] | None = None
    executed_tool_ids: dict[str, dict[str, Any]] = field(default_factory=dict)
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def heard(self, speaker: str, text: str, secrets: list[str] | None = None) -> None:
        text = re.sub(r"<no speech>|\{pause\}", "", text)
        redact_list = list(secrets or [])
        if self.codeword:
            redact_list.append(self.codeword)
        if not text.strip() and not (self.lines and self.lines[-1][0] == speaker):
            return
        if self.lines and self.lines[-1][0] == speaker:
            # Redact AFTER concatenating so a code word split across two chunks is still redacted!
            combined = self.lines[-1][1] + text
            self.lines[-1][1] = redact_secrets(combined, redact_list) if redact_list else combined
        else:
            cleaned = redact_secrets(text, redact_list) if redact_list else text
            self.lines.append([speaker, cleaned])

    def view(self, full: bool = False) -> dict[str, Any]:
        v = {
            "uuid": self.uuid,
            "mode": self.mode,
            "out_mode": self.out_mode,
            "number": self.number,
            "name": self.name,
            "task": self.task,
            "lang": self.lang,
            "started": self.started,
            "state": self.state,
            "outcome": self.outcome,
            "record_id": self.record_id,
            "recording_path": self.recording_path,
            "vip": self.vip,
            "ringing": self.ringing,
        }
        if full:
            v.update(lines=self.lines, message=self.message, result=self.result)
        return v


def busy_blocks_from_ics(ics_text: str, day: Any, tz: Any) -> list[tuple[str, str]]:
    """Parse single VEVENT blocks from an ICS string for a given date."""
    text = re.sub(r"\r?\n[ \t]", "", ics_text)
    blocks: list[tuple[str, str]] = []
    for ev in text.split("BEGIN:VEVENT")[1:]:
        def when(key: str, _ev: str = ev) -> datetime | None:
            m = re.search(rf"^{key}(;[^:]*)?:(\S+)", _ev, re.M)
            if not m:
                return None
            params, v = m.group(1) or "", m.group(2)
            if len(v) == 8:
                return datetime.strptime(v, "%Y%m%d").replace(tzinfo=tz)
            ev_tz: tzinfo = tz
            if v.endswith("Z"):
                ev_tz = UTC
            elif tzid := re.search(r'TZID="?([^";:]+)', params):
                from zoneinfo import ZoneInfo
                ev_tz = ZoneInfo(tzid.group(1))
            return datetime.strptime(v.rstrip("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=ev_tz).astimezone(tz)

        s, e = when("DTSTART"), when("DTEND")
        if s and e and s.date() <= day <= e.date() and not (
            e.date() == day and e.time() == datetime.min.time() and s.date() < day
        ):
            blocks.append(
                (
                    max(s, datetime.combine(day, datetime.min.time(), tz)).strftime("%H:%M"),
                    min(e, datetime.combine(day + timedelta(days=1), datetime.min.time(), tz)).strftime("%H:%M"),
                )
            )
    return sorted(blocks)


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await reader.readexactly(3)
    return head[0], await reader.readexactly(int.from_bytes(head[1:], "big"))


def frame(kind: int, payload: bytes = b"") -> bytes:
    return bytes([kind]) + len(payload).to_bytes(2, "big") + payload


class PhoneAgent:
    """Core realtime phone agent with truthful PBX/AMI verification and authenticated control API."""

    def __init__(
        self,
        cfg: AppConfig,
        store: RecordsStore,
        pbx: AsteriskPBX,
        *,
        notifier: Any = None,
        learner: Any = None,
        live_session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.pbx = pbx
        self.notifier = notifier
        self.learner = learner
        self.live_session_factory = live_session_factory
        self.calls: dict[str, Call] = {}
        self.out_log: list[float] = []

    def _all_redactions(self, call: Call | None = None) -> list[str]:
        vals = self.cfg.secrets.all_values()
        if call and call.codeword:
            vals.append(call.codeword)
        return vals

    def _log(self, *parts: object, call: Call | None = None) -> None:
        msg = " ".join(str(p) for p in parts)
        print(redact_secrets(msg, self._all_redactions(call)), flush=True)

    def remember(self, call: Call) -> None:
        self.calls[call.uuid] = call
        ended = [c for c in self.calls.values() if c.state == "ended"]
        for c in sorted(ended, key=lambda c: c.started)[:-20]:
            self.calls.pop(c.uuid, None)

    def _busy_blocks(self, day: Any) -> list[tuple[str, str]] | None:
        ics_url = self.cfg.secrets.calendar_ics_url
        if not ics_url:
            return None
        text = urllib.request.urlopen(ics_url, timeout=10).read().decode("utf-8", "replace")
        return busy_blocks_from_ics(text, day, self.cfg.owner.tz)

    async def _handle_recording_declined(self, call: Call) -> None:
        """PBX-owned terminal refusal: invalidate attempt, stop recording, and hang up caller immediately
        without waiting for provider tool ack or owner teardown."""
        call.recording_declined = True
        call.outcome = "recording_declined"
        call.ending = True
        # 1. Immediately publish terminal refusal & invalidate ring attempt in AstDB before any await!
        self.pbx.astdb_put("aiout", call.uuid, "recording_declined")
        self.pbx.astdb_del("ringattempt", call.uuid)

        # 2. Cancel pending handoff & remove any queued ring file synchronously
        ring_id = call.active_ring_id
        if ring_id:
            self.pbx.remove_owner_ring_file(ring_id)
            call.ringing = False
            call.active_ring_id = ""
        if call.transfer_task is not None and not call.transfer_task.done():
            call.transfer_task.cancel()

        # 3. Stop MixMonitor & delete partial audio FIRST, then immediately hang up caller leg via AMI
        if call.recording_path:
            ok, err = await self.pbx.stop_recording(call.uuid)
            if not ok:
                self._log("StopMixMonitor failed", call.uuid, err, call=call)
            try:
                (Path(self.cfg.storage.spool_dir) / "ai" / call.recording_path).unlink(missing_ok=True)
            except OSError:
                pass
            call.recording_path = ""

        await self.pbx.hangup_call(call.uuid)
        call.stop.set()

        # 4. Best-effort hangup of any active owner leg (cannot block caller termination above)
        if ring_id:
            await self.pbx.hangup_owner_ring(ring_id)

    async def _initiate_owner_ring(
        self,
        call: Call,
        reason: str,
        who: str = "",
        *,
        by_owner: bool = False,
        out_buf: bytearray | None = None,
    ) -> tuple[bool, str, str]:
        """Reserve attempt synchronously BEFORE first await, open AMI BridgeWatcher, then write call file."""
        if call.ringing or call.state != "live" or call.recording_declined:
            return False, "", "call is not eligible for ringing"
        caller_uid = self.pbx.astdb_get("aiuid", call.uuid)
        if not caller_uid:
            return False, "", "caller channel uniqueid not available"

        # Reserve attempt SYNCHRONOUSLY before any await to prevent concurrent duplicate submissions!
        ring_id = uuid.uuid4().hex[:12]
        call.ringing = True
        call.active_ring_id = ring_id
        call.transfers += 1

        safe_reason = redact_secrets(reason, self._all_redactions(call))
        safe_who = redact_secrets(who, self._all_redactions(call))

        def _rollback() -> None:
            call.ringing = False
            call.active_ring_id = ""
            call.transfers = max(0, call.transfers - 1)

        try:
            watcher = await self.pbx.open_bridge_watcher()
        except Exception as exc:
            _rollback()
            self._log("open_bridge_watcher failed", call.uuid, repr(exc), call=call)
            return False, "", str(exc)

        # Recheck call state after await before submitting ring
        if call.state != "live" or call.recording_declined:
            await watcher.close()
            _rollback()
            return False, "", "call is no longer live"

        self.pbx.astdb_del("ownerup", ring_id)
        self.pbx.astdb_del("ownerredir", ring_id)
        self.pbx.astdb_del("owneruid", ring_id)
        self.pbx.astdb_del("ownerchan", ring_id)
        self.pbx.astdb_put("ringattempt", call.uuid, ring_id)

        try:
            self.pbx.place_owner_ring(call.uuid, ring_id)
        except Exception as exc:
            await watcher.close()
            self.pbx.astdb_del("ringattempt", call.uuid)
            _rollback()
            self._log("place_owner_ring failed", call.uuid, repr(exc), call=call)
            return False, "", str(exc)

        call.lines.append(["system", f"Ring requested for {self.cfg.owner.name} ({safe_reason})"])
        call.transfer_task = asyncio.get_running_loop().create_task(
            self._await_owner_bridge(
                call, ring_id, caller_uid, watcher, safe_reason, safe_who, by_owner=by_owner, out_buf=out_buf
            )
        )
        return True, ring_id, ""

    async def _await_owner_bridge(
        self,
        call: Call,
        ring_id: str,
        caller_uid: str,
        watcher: Any,
        reason: str,
        who: str = "",
        *,
        by_owner: bool = False,
        out_buf: bytearray | None = None,
    ) -> bool:
        """Wait for AMI BridgeEnter confirming BOTH caller_uid and owner_uid in the SAME bridge."""
        if not by_owner and self.notifier is not None:
            asyncio.get_running_loop().create_task(self.notifier.send_ring_alert(call, who, reason))

        try:
            bridged, detail = await watcher.wait(
                caller_uid,
                lambda: self.pbx.astdb_get("owneruid", ring_id),
                lambda: self.pbx.astdb_get("ownerup", ring_id),
                timeout_s=float(self.cfg.agent.ring_timeout_s),
            )
        except asyncio.CancelledError:
            await watcher.close()
            await self.pbx.hangup_owner_ring(ring_id)
            raise

        if not bridged:
            # Invalidate ringattempt BEFORE hanging up expired owner leg so late pickup is blocked in PBX!
            if self.pbx.astdb_get("ringattempt", call.uuid) == ring_id:
                self.pbx.astdb_del("ringattempt", call.uuid)
            await self.pbx.hangup_owner_ring(ring_id)

        self.pbx.astdb_del("owneruid", ring_id)
        self.pbx.astdb_del("ownerchan", ring_id)
        self.pbx.astdb_del("ownerredir", ring_id)
        self.pbx.astdb_del("ownerup", ring_id)

        if bridged and not call.recording_declined:
            call.outcome = "transfer"
            if call.state != "ended":
                call.state = "takeover"
            call.lines.append(["system", f"{self.cfg.owner.name} bridged (bridge {detail})."])
            return True

        call.ringing = False
        call.active_ring_id = ""
        if call.mode == "out" and call.out_mode == "hold_for_me":
            call.handoff_allowed = False
            if out_buf is not None:
                out_buf.clear()
        call.lines.append(["system", f"Transfer to {self.cfg.owner.name} did not bridge ({detail})."])
        if call.state == "live" and call.live is not None and not call.recording_declined:
            msg = (
                f"(Note: {self.cfg.owner.name} did not pick up or the bridge failed. Apologize briefly and offer to take a message.)"
                if call.mode == "in"
                else f"(Note: {self.cfg.owner.name} did not pick up or the bridge failed. Apologize, ask how to follow up, then call report_result.)"
            )
            await self.cue(call, msg)
        return False

    async def run_tool(
        self,
        call: Call,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str = "",
        out_buf: bytearray | None = None,
    ) -> dict[str, Any]:
        """Execute a tool call with replay protection across resumed sessions."""
        if call_id and call_id in call.executed_tool_ids:
            return call.executed_tool_ids[call_id]

        res = await self._execute_tool(call, name, args, out_buf=out_buf)
        if call_id:
            call.executed_tool_ids[call_id] = res
        return res

    async def _execute_tool(
        self, call: Call, name: str, args: dict[str, Any], *, out_buf: bytearray | None = None
    ) -> dict[str, Any]:
        owner = self.cfg.owner
        redactions = self._all_redactions(call)
        if name == "take_message":
            call.message = {
                k: (redact_secrets(v, redactions) if isinstance(v, str) else v) for k, v in args.items()
            }
            return {"captured": True}

        if name == "check_availability":
            try:
                blocks = await asyncio.to_thread(
                    self._busy_blocks, datetime.strptime(args["date"], "%Y-%m-%d").date()
                )
            except Exception as exc:
                self._log("calendar error", repr(exc), call=call)
                blocks = None
            if blocks is None:
                return {"calendar": "unavailable", "say": f"{owner.name} will confirm a time directly."}
            return {
                "busy_times": [f"{a}-{b}" for a, b in blocks] or "free all day",
                "timezone": owner.timezone,
                "note": f"Suggest times outside the busy blocks, between {owner.work_hours_start} and {owner.work_hours_end}.",
            }

        if name == "transfer_to_owner":
            if call.spam or call.transfers >= 2:
                return {"allowed": False, "say": f"{owner.name} cannot take calls right now; take a message instead."}
            if call.ringing:
                return {"allowed": True, "ring_requested": True, "say": f"{owner.name}'s phone is already ringing."}
            # Do NOT open hold_for_me audio gate until ring submission succeeds!
            ok, ring_id, err = await self._initiate_owner_ring(
                call, str(args.get("reason", "requested")), str(args.get("who", "")), out_buf=out_buf
            )
            if not ok:
                return {"allowed": False, "ring_requested": False, "error": err}
            if call.mode == "out" and call.out_mode == "hold_for_me":
                call.handoff_allowed = True
            return {
                "allowed": True,
                "ring_requested": True,
                "ring_id": ring_id,
                "say": f"Ring requested for {owner.name}. Ask them to hold a moment.",
            }

        if name == "press_keys":
            res = await self.pbx.send_dtmf(call.uuid, str(args.get("keys", "")))
            if res.ok:
                call.lines.append(["system", f"DTMF queued: {res.queued_digits}"])
                return {"ok": True, "queued_digits": res.queued_digits, "note": "Listen for what comes next."}
            call.lines.append(["system", f"DTMF failed (queued={res.queued_digits or 'none'}): {res.error}"])
            return {
                "ok": False,
                "queued_digits": res.queued_digits,
                "failed_at": res.failed_at,
                "error": res.error,
            }

        if name == "report_result":
            call.result = {
                k: (redact_secrets(v, redactions) if isinstance(v, str) else v) for k, v in args.items()
            }
            return {"captured": True}

        if name == "end_call":
            if args.get("recording_declined"):
                await self._handle_recording_declined(call)
                return {"ok": True, "recording_declined": True}
            call.spam = bool(args.get("spam"))
            call.ending = True
            return {"ok": True}

        return {"error": f"unknown tool {name}"}

    def _build_system_prompt(self, call: Call) -> str:
        learned = ""
        if self.cfg.learner.enabled and self.learner is not None:
            learned = self.learner.prompt_block(call.number)
        if call.mode == "out":
            return render_outbound_prompt(
                self.cfg,
                callee=call.name or call.number,
                task=call.task,
                lang=call.lang,
                out_mode=call.out_mode,
                learned_block=learned,
            )
        return render_inbound_prompt(self.cfg, vip=call.vip, learned_block=learned)

    @asynccontextmanager
    async def _connect_live(self, call: Call, handle: str | None) -> AsyncIterator[Any]:
        if self.live_session_factory is not None:
            async with self.live_session_factory(call, handle) as sess:
                yield sess
            return

        from google import genai
        from google.genai import types

        client = genai.Client(
            vertexai=True,
            project=self.cfg.llm.gcp_project,
            location=self.cfg.llm.live_location,
        )
        cfg = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=self._build_system_prompt(call),
            tools=_build_tools(types, self.cfg.owner.timezone, call.mode, call.out_mode),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.cfg.llm.voice_name)
                )
            ),
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            session_resumption=types.SessionResumptionConfig(handle=handle),
        )
        async with client.aio.live.connect(model=self.cfg.llm.live_model, config=cfg) as live:
            yield live

    async def _send_opening_turn(self, live: Any, call: Call) -> None:
        if call.mode == "in":
            opening = f"(Phone call connected. Caller ID: {call.number or 'unknown'}. Greet the caller now.)"
        elif call.out_mode == "hold_for_me":
            opening = (
                "(Your outbound hold-for-me call was just answered. Stay silent while listening to menus or hold music. "
                "Use press_keys for menus. Call transfer_to_owner immediately when a live human answers.)"
            )
        else:
            opening = (
                "(Your outbound call was just answered. Listen first: it may be a person, another AI, "
                "or an automated menu. Introduce yourself only when a live person or agent greets you.)"
            )
        await live.send_realtime_input(text=opening)

    async def _send_tool_responses(self, live: Any, responses: list[tuple[str, str, dict[str, Any]]]) -> None:
        if self.live_session_factory is not None:
            await live.send_tool_responses(responses)
            return

        from google.genai import types

        await live.send_tool_response(
            function_responses=[
                types.FunctionResponse(id=fid, name=fname, response=resp) for fid, fname, resp in responses
            ]
        )

    async def run_live_session(self, call: Call, out_buf: bytearray) -> None:
        """Run Gemini Live with separate planned GoAway rotation budget vs transient error budget."""
        resume_state: dict[str, str | None] = {"handle": None}
        rotations = 0
        error_retries = 0
        first = True

        # Deterministic VIP transfer on inbound connect (PBX already played disclosure before AudioSocket)
        if call.mode == "in" and call.vip and not call.ringing and call.transfers == 0:
            await self._initiate_owner_ring(call, "VIP", who=call.vip)

        while True:
            try:
                async with self._connect_live(call, resume_state["handle"]) as live:
                    call.live = live
                    if first:
                        await self._send_opening_turn(live, call)
                        first = False
                    why = await self._downlink(live, call, out_buf, resume_state)
            except Exception as exc:
                call.live = None
                # Sticky refusal: a provider disconnect during tool ack must NEVER overwrite recording_declined!
                if call.recording_declined:
                    return
                if first or not resume_state["handle"]:
                    call.outcome = "failed"
                    raise
                error_retries += 1
                if error_retries > self.cfg.agent.max_session_error_retries:
                    call.outcome = "failed"
                    self._log("live session error retry budget exhausted", repr(exc), call=call)
                    raise RuntimeError(f"session error retry budget exhausted: {exc}") from exc
                delay = min(
                    self.cfg.agent.retry_backoff_base_s * (2 ** (error_retries - 1)),
                    self.cfg.agent.retry_backoff_max_s,
                )
                self._log("live connection lost, retrying in", f"{delay:.2f}s", repr(exc), call=call)
                await asyncio.sleep(delay)
                continue
            finally:
                call.live = None

            if why == "ended":
                return

            if why == "unexpected_eof":
                if not resume_state["handle"]:
                    call.outcome = "failed"
                    raise RuntimeError("live session ended unexpectedly without resumption handle")
                error_retries += 1
                if error_retries > self.cfg.agent.max_session_error_retries:
                    call.outcome = "failed"
                    raise RuntimeError("session unexpected EOF retry budget exhausted")
                delay = min(
                    self.cfg.agent.retry_backoff_base_s * (2 ** (error_retries - 1)),
                    self.cfg.agent.retry_backoff_max_s,
                )
                await asyncio.sleep(delay)
                continue

            if why == "rotate":
                error_retries = 0
                if not resume_state["handle"]:
                    call.outcome = "failed"
                    raise RuntimeError("go_away received without resumption handle")
                rotations += 1
                if rotations > self.cfg.agent.max_session_rotations:
                    call.outcome = "failed"
                    raise RuntimeError("planned session rotation budget exhausted")
                self._log("live session rotating", call.uuid, f"#{rotations}", call=call)

    async def _downlink(
        self,
        live: Any,
        call: Call,
        out_buf: bytearray,
        resume_state: dict[str, str | None],
    ) -> str:
        """Consume messages from a live session. Returns 'ended' | 'rotate' | 'unexpected_eof'."""
        state = None
        secrets = self._all_redactions(call)
        while True:
            received_any = False
            async for m in live.receive():
                received_any = True
                u = getattr(m, "session_resumption_update", None)
                if u and u.resumable and u.new_handle:
                    resume_state["handle"] = u.new_handle
                if getattr(m, "go_away", None):
                    return "rotate"
                if getattr(m, "data", None):
                    if not (call.mode == "out" and call.out_mode == "hold_for_me" and not call.handoff_allowed):
                        pcm8k, state = audioop.ratecv(m.data, 2, 1, 24000, 8000, state)
                        out_buf.extend(pcm8k)
                sc = getattr(m, "server_content", None)
                if sc:
                    if getattr(sc, "interrupted", False):
                        out_buf.clear()
                    if getattr(sc, "input_transcription", None) and sc.input_transcription.text:
                        raw_in = sc.input_transcription.text
                        # Maintain rolling window so a code word split across two chunks is detected & redacted
                        call.raw_caller_window = (call.raw_caller_window + raw_in)[-200:]
                        code_matched = bool(
                            call.mode == "in"
                            and call.codeword
                            and not call.ringing
                            and call.codeword.lower() in call.raw_caller_window.lower()
                        )
                        call.heard("them", raw_in, secrets=secrets)
                        if code_matched:
                            call.raw_caller_window = ""
                            await self._initiate_owner_ring(call, "code word", who=call.name or call.number)
                    if getattr(sc, "output_transcription", None) and sc.output_transcription.text:
                        call.heard("ai", sc.output_transcription.text, secrets=secrets)
                    if getattr(sc, "turn_complete", False) and call.ending:
                        while out_buf:
                            await asyncio.sleep(0.05)
                        await asyncio.sleep(0.2)
                        return "ended"
                tc = getattr(m, "tool_call", None)
                if tc:
                    responses = []
                    for f in tc.function_calls:
                        resp = await self.run_tool(
                            call, f.name, f.args or {}, call_id=str(getattr(f, "id", "")), out_buf=out_buf
                        )
                        if call.recording_declined:
                            # Do NOT wait for provider tool acknowledgment on recording refusal!
                            return "ended"
                        responses.append((f.id, f.name, resp))
                    await self._send_tool_responses(live, responses)
            if not received_any:
                return "ended" if (call.ending or call.recording_declined) else "unexpected_eof"

    async def cue(self, call: Call, text: str) -> None:
        if call.live is None:
            return
        await call.live.send_realtime_input(text=text)

    async def handle_audiosocket(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        kind, payload = await read_frame(reader)
        if kind != KIND_UUID:
            writer.close()
            return
        h = payload.hex()
        call_uuid = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
        call = self.calls.get(call_uuid)
        if call is not None and call.state == "ended":
            try:
                writer.write(frame(KIND_HANGUP))
                await writer.drain()
                writer.close()
            except Exception:
                pass
            return
        if call is None:
            call = Call(uuid=call_uuid)
            info = self.pbx.astdb_get("aiin", call_uuid).split("|", 1)
            call.number, call.name = (info + [""])[:2] if info and info[0] else ("", "")
            call.vip = self.pbx.astdb_get("vip", call.number) if call.number else ""
            call.codeword = self.pbx.astdb_get("owner", "codeword")
            # Recording path is set deterministically by Asterisk AFTER disclosure Playback
            call.recording_path = self.pbx.astdb_get("airec", call_uuid)
            self.remember(call)
        call.state, call.started = "live", time.time()
        self._log("call", call.mode, call.out_mode, call_uuid, call.number, call.vip, call=call)

        card_task = asyncio.create_task(self._tg_card(call)) if self.notifier is not None else None
        out_buf = bytearray()
        last_rx = [time.monotonic()]

        async def player() -> None:
            nxt = time.monotonic()
            while True:
                chunk = bytes(out_buf[:320]).ljust(320, b"\0")
                del out_buf[:320]
                writer.write(frame(KIND_AUDIO, chunk))
                nxt += 0.02
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))

        async def send_audio(pcm: bytes) -> None:
            if call.live is not None:
                try:
                    from google.genai import types
                    await call.live.send_realtime_input(
                        audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                    )
                except Exception:
                    pass

        async def fill_silence() -> None:
            while True:
                await asyncio.sleep(0.02)
                if time.monotonic() - last_rx[0] > 0.06:
                    await send_audio(bytes(640))

        async def nudge() -> None:
            await asyncio.sleep(4)
            if not call.lines and call.live is not None:
                await self.cue(call, "(They answered but have not spoken. Introduce yourself now.)")

        async def uplink() -> None:
            state = None
            while True:
                k, data = await read_frame(reader)
                last_rx[0] = time.monotonic()
                if k == KIND_HANGUP:
                    return
                if k == KIND_AUDIO:
                    pcm16k, state = audioop.ratecv(data, 2, 1, 8000, 16000, state)
                    await send_audio(pcm16k)

        try:
            tasks = [
                asyncio.create_task(uplink()),
                asyncio.create_task(self.run_live_session(call, out_buf)),
                asyncio.create_task(call.stop.wait()),
                asyncio.create_task(player()),
                asyncio.create_task(fill_silence()),
            ]
            if call.mode == "out" and call.out_mode == "task":
                tasks.append(asyncio.create_task(nudge()))
            timeout = self.cfg.agent.max_inbound_s if call.mode == "in" else self.cfg.agent.max_outbound_s
            done, _ = await asyncio.wait(tasks[:3], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for t in tasks:
                t.cancel()
            if not done:
                call.outcome = "timeout"
            else:
                for t in done:
                    exc = t.exception() if not t.cancelled() else None
                    if t is tasks[1] and exc is not None:
                        raise exc
        except Exception as exc:
            self._log("live session failed", repr(exc), call=call)
            if not call.recording_declined:
                call.outcome = "failed"
        finally:
            call.live = None
            # Sticky refusal ALWAYS cancels pending handoff and publishes recording_declined BEFORE closing AudioSocket!
            if call.recording_declined:
                if call.transfer_task is not None and not call.transfer_task.done():
                    call.transfer_task.cancel()
                self.pbx.astdb_put("aiout", call.uuid, "recording_declined")
                try:
                    writer.write(frame(KIND_HANGUP))
                    await writer.drain()
                    writer.close()
                except Exception:
                    pass
            elif (
                call.transfer_task is not None
                and not call.transfer_task.done()
                and call.active_ring_id
                and self.pbx.astdb_get("ownerredir", call.active_ring_id) == "1"
            ):
                # Verified redirect in progress: close AudioSocket, await BridgeEnter, then publish verified outcome.
                try:
                    writer.write(frame(KIND_HANGUP))
                    await writer.drain()
                    writer.close()
                except Exception:
                    pass
                try:
                    await call.transfer_task
                except Exception:
                    pass
                self.pbx.astdb_put("aiout", call.uuid, call.outcome)
            else:
                # Non-redirected path (including unanswered owner ring): publish aiout BEFORE closing AudioSocket!
                if call.transfer_task is not None and not call.transfer_task.done():
                    call.transfer_task.cancel()
                    if call.active_ring_id:
                        await self.pbx.hangup_owner_ring(call.active_ring_id)
                self.pbx.astdb_put("aiout", call.uuid, call.outcome)
                try:
                    writer.write(frame(KIND_HANGUP))
                    await writer.drain()
                    writer.close()
                except Exception:
                    pass
            call.state = "ended"
            self.pbx.astdb_del("ringattempt", call.uuid)

        if not call.recording_declined:
            await asyncio.to_thread(self.finish_call, call)
        if card_task is not None:
            await card_task

    async def _tg_card(self, call: Call) -> None:
        try:
            await self.notifier.send_live_card(call)
        except Exception:
            self._log("telegram card failed", call.uuid, call=call)

    def transcript_of(self, call: Call) -> str:
        base = {"them": "Caller" if call.mode == "in" else "Recipient", "ai": "Assistant"}
        names = {**base, "owner": f"[{self.cfg.owner.name} -> AI]", "system": "[system]"}
        return "\n".join(f"{names.get(s, s)}: {t.strip()}" for s, t in call.lines if t.strip())

    def finish_call(self, call: Call) -> int | None:
        """Persist transcript, structured message/result, and explicit terminal outcome."""
        if call.recording_declined:
            return None
        msg = call.message or {}
        res = call.result or {}
        line = "kr" if call.number.startswith("+82") else "us"
        if call.mode == "out":
            direction = "outgoing"
            source = f"pbx-{line}-ai-{call.out_mode}"
            contact = call.name or None
        else:
            direction = "incoming"
            source = f"pbx-{line}-ai"
            contact = msg.get("name") or call.name or None

        transcript = self.transcript_of(call).strip() or f"(no transcript; outcome={call.outcome})"
        summary_parts: list[str] = []
        action_parts: list[str] = []
        if call.spam:
            summary_parts.append("Spam / telemarketing call ended by AI.")
        if msg:
            who = msg.get("name") or contact or "Caller"
            cb = f" (callback: {msg['callback_number']})" if msg.get("callback_number") else ""
            urg = f" [urgency: {msg['urgency']}]" if msg.get("urgency") else ""
            summary_parts.append(f"{who}{cb}: {msg.get('reason', '')}{urg}".strip())
            if msg.get("requested_time"):
                action_parts.append(f"Requested time: {msg['requested_time']}")
        if res:
            ok_tag = "success" if res.get("success") else "incomplete"
            summary_parts.append(f"[{ok_tag}] {res.get('result', '')}".strip())
            if res.get("follow_up"):
                action_parts.append(str(res["follow_up"]))

        payload: dict[str, Any] = {
            "transcript": transcript,
            "phone": call.number or None,
            "contact": contact,
            "started_at": datetime.fromtimestamp(call.started, UTC).isoformat(),
            "direction": direction,
            "source": source,
            "duration_s": round(max(0.0, time.time() - call.started)),
            "outcome": call.outcome,
            "summary": "\n".join(summary_parts) or None,
            "action_items": "\n".join(action_parts) or None,
            "call_uuid": call.uuid,
            "recording_path": call.recording_path or None,
        }
        try:
            saved = self.store.save_call(payload)
            call.record_id = saved["id"]
            self._log("saved call", call.record_id, "outcome", call.outcome, call=call)
            return call.record_id
        except Exception as exc:
            self._log("save call failed", repr(exc), call=call)
            return None

    # ---- owner controls ----

    def dial(
        self,
        number: str,
        task: str,
        name: str = "",
        lang: str = "",
        out_mode: str = "",
    ) -> Call:
        norm_number, line = normalize_number(number.strip())
        task = task.strip()
        if not task:
            raise Refused("Task description is required.")
        if out_mode not in VALID_OUT_MODES:
            raise Refused(f"Explicit out_mode is required ('hold_for_me' or 'task'), got {out_mode!r}.")
        if line != "test" and not self.pbx.trunk_ready(line):
            raise Refused(f"SIP trunk '{line}-trunk' is not ready.")
        active_out = sum(1 for c in self.calls.values() if c.mode == "out" and c.state in ("dialing", "live"))
        if active_out >= self.cfg.agent.max_active_outbound:
            raise Refused("Another outbound AI call is already active.")
        now = time.time()
        self.out_log[:] = [t for t in self.out_log if now - t < 86400]
        if len(self.out_log) >= self.cfg.agent.daily_outbound_cap:
            raise Refused(f"Daily outbound cap ({self.cfg.agent.daily_outbound_cap}) reached.")

        h = os.urandom(16).hex()
        call_uuid = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
        eff_lang = lang if lang in ("en", "ko") else ("ko" if line == "kr" else self.cfg.owner.primary_language)
        call = Call(
            uuid=call_uuid,
            mode="out",
            out_mode=out_mode,
            number=norm_number,
            name=name.strip(),
            task=task,
            state="dialing",
            lang=eff_lang,
        )
        try:
            self.pbx.place_outbound_call(call.uuid, norm_number, line)
        except Exception as exc:
            raise Refused(f"Failed to submit outbound call file: {exc}") from exc

        self.out_log.append(now)
        self.remember(call)
        try:
            asyncio.get_running_loop().call_later(self.cfg.agent.dial_timeout_s, self.give_up, call)
        except RuntimeError:
            pass
        self._log("dialing", norm_number, out_mode, call=call)
        return call

    def give_up(self, call: Call) -> None:
        if call.state == "dialing":
            call.state, call.outcome = "ended", "no_answer"
            call.lines.append(["system", "No answer."])
            self.finish_call(call)

    async def say(self, call: Call, text: str) -> None:
        text = text.strip()
        if call.state != "live" or call.live is None or not text:
            raise Refused("Cannot send instruction right now.")
        call.lines.append(["owner", text])
        await self.cue(call, f"[Private from {self.cfg.owner.name}; the other person cannot hear this] {text}")

    async def take_over(self, call: Call) -> str:
        if call.state != "live" or call.live is None:
            raise Refused("Call is not currently live.")
        if call.ringing:
            raise Refused("Owner phone is already ringing.")
        ok, ring_id, err = await self._initiate_owner_ring(call, "owner takeover", by_owner=True)
        if not ok:
            raise Refused(f"Could not request owner ring: {err}")
        if call.mode == "out" and call.out_mode == "hold_for_me":
            call.handoff_allowed = True
        await self.cue(
            call,
            f"[Private from {self.cfg.owner.name}; the caller cannot hear this] I want to take this call. "
            f"Tell the other party you are connecting them to {self.cfg.owner.name} now and ask them to hold a moment.",
        )
        return ring_id

    async def hang_up(self, call: Call) -> str:
        if call.state == "dialing":
            unlinked = self.pbx.remove_outbound_call_file(call.uuid)
            ok, _ = await self.pbx.hangup_call(call.uuid)
            call.state = "ended"
            call.outcome = "done" if ok else "cancel_requested"
            note = (
                "Hangup confirmed via AMI."
                if ok
                else ("Cancel requested (spool file removed)." if unlinked else "Cancel requested (spool already consumed).")
            )
            call.lines.append(["system", note])
            self.finish_call(call)
            return "hangup_confirmed" if ok else "cancel_requested"
        call.ending = True
        call.stop.set()
        ok, _ = await self.pbx.hangup_call(call.uuid)
        return "hangup_confirmed" if ok else "hangup_requested"

    # ---- authenticated internal control API ----

    def _control_authed(self, auth_header: str) -> tuple[bool, int]:
        token = self.cfg.secrets.control_api_token
        if not token:
            return False, 503
        given = auth_header[7:] if auth_header.lower().startswith("bearer ") else ""
        if hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
            return True, 200
        return False, 401

    async def handle_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req_line = (await reader.readline()).decode("utf-8", errors="replace")
            method, path, _ = req_line.split(" ", 2)
            headers: dict[str, str] = {}
            while (line := await reader.readline()) not in (b"\r\n", b"\n", b""):
                k, _, v = line.decode("utf-8", errors="replace").partition(":")
                headers[k.strip().lower()] = v.strip()

            ok, auth_code = self._control_authed(headers.get("authorization", ""))
            if not ok:
                code = auth_code
                res: dict[str, Any] = {
                    "error": "control API token not configured" if auth_code == 503 else "unauthorized"
                }
            else:
                length = int(headers.get("content-length", "0") or "0")
                body = json.loads(await reader.readexactly(length)) if length else {}
                code, res = 200, await self.route_control(method, path, body)
        except Refused as exc:
            code, res = 400, {"error": str(exc)}
        except KeyError:
            code, res = 404, {"error": "call not found"}
        except Exception as exc:
            self._log("control error", repr(exc))
            code, res = 500, {"error": "internal error"}

        data = json.dumps(res, ensure_ascii=False).encode("utf-8")
        writer.write(
            f"HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nCache-Control: no-store\r\n"
            f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
            + data
        )
        await writer.drain()
        writer.close()

    async def route_control(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        parts = path.split("?")[0].strip("/").split("/")
        if method == "GET" and parts == ["calls"]:
            return {"calls": [c.view() for c in sorted(self.calls.values(), key=lambda c: -c.started)]}
        if method == "POST" and parts == ["dial"]:
            return self.dial(
                body.get("number", ""),
                body.get("task", ""),
                body.get("name", ""),
                body.get("lang", ""),
                body.get("out_mode", ""),
            ).view()
        if len(parts) >= 2 and parts[0] == "calls":
            call = self.calls[parts[1]]
            if method == "GET" and len(parts) == 2:
                return call.view(full=True)
            if method == "POST" and len(parts) == 3:
                if parts[2] == "say":
                    await self.say(call, body.get("text", ""))
                elif parts[2] == "takeover":
                    await self.take_over(call)
                elif parts[2] == "hangup":
                    await self.hang_up(call)
                else:
                    raise KeyError(path)
                return call.view(full=True)
        raise KeyError(path)


async def run_agent(cfg: AppConfig) -> None:
    from .bot import TelegramCommandHandler, TelegramNotifier
    from .learner import Learner

    if not cfg.secrets.control_api_token:
        raise RuntimeError("CONTROL_API_TOKEN must be set in .env")
    store = build_records_store(cfg)
    pbx = AsteriskPBX(cfg)
    learner = Learner(cfg)
    notifier = TelegramNotifier(cfg)
    agent = PhoneAgent(cfg, store, pbx, notifier=notifier, learner=learner)
    cmd_handler = TelegramCommandHandler(cfg, agent, pbx, learner, notifier)

    async def learn_loop() -> None:
        if not cfg.learner.enabled:
            return
        while True:
            await asyncio.sleep(cfg.learner.sweep_interval_seconds)
            try:
                await asyncio.to_thread(learner.sweep, store)
            except Exception as exc:
                agent._log("learning sweep failed", repr(exc))

    server = await asyncio.start_server(
        agent.handle_audiosocket, cfg.agent.bind_host, cfg.agent.audiosocket_port
    )
    ctl = await asyncio.start_server(
        agent.handle_control, cfg.agent.bind_host, cfg.agent.control_port
    )
    agent._log(
        "phone agent listening on",
        f"{cfg.agent.bind_host}:{cfg.agent.audiosocket_port}",
        "control on",
        f"{cfg.agent.bind_host}:{cfg.agent.control_port}",
        "model",
        cfg.llm.live_model,
        "recording",
        cfg.storage.recording_enabled,
        "learner",
        cfg.learner.enabled,
    )
    async with server, ctl:
        await asyncio.gather(
            server.serve_forever(),
            ctl.serve_forever(),
            cmd_handler.poll(),
            learn_loop(),
        )


def cli_main() -> None:
    cfg = load_config()
    asyncio.run(run_agent(cfg))


if __name__ == "__main__":
    cli_main()
