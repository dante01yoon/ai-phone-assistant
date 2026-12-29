"""Deterministic regression & mutation-killing tests for AMI ActionID, Uniqueid BridgeWatcher,
aiout-before-AudioSocket-close ordering, tool replay protection, timeout outcome, split codeword
redaction, hold_for_me audio gating rollback, and authenticated control API."""

from __future__ import annotations

import asyncio
import json
import struct
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from phone_assistant.agent import KIND_HANGUP, KIND_UUID, Call, PhoneAgent, busy_blocks_from_ics, frame
from phone_assistant.config import load_config
from phone_assistant.pbx import AMIClient, DTMFResult
from phone_assistant.records import SQLiteRecordsStore
from phone_assistant.safety import Refused


class FakeBridgeWatcher:
    def __init__(self, result: tuple[bool, str], delay_s: float = 0.0) -> None:
        self.result = result
        self.delay_s = delay_s
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def wait(self, _caller_uid, _get_owner_uid, _get_owner_status, *, timeout_s: float = 40.0):
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        return self.result


class FakePBX:
    def __init__(
        self,
        *,
        dtmf_result: DTMFResult | None = None,
        bridge_result: tuple[bool, str] = (True, "bridge-42"),
        bridge_delay_s: float = 0.0,
        ring_error: Exception | None = None,
        dial_error: Exception | None = None,
    ) -> None:
        self.db: dict[tuple[str, str], str] = {}
        self.events: list[str] = []
        self.dtmf_result = dtmf_result or DTMFResult(ok=True, queued_digits="2")
        self.dtmf_count = 0
        self.bridge_result = bridge_result
        self.bridge_delay_s = bridge_delay_s
        self.ring_error = ring_error
        self.dial_error = dial_error
        self.recording_stopped: list[str] = []
        self.owner_rings: list[tuple[str, str]] = []
        self.hangups: list[str] = []

    def astdb_get(self, family: str, key: str) -> str:
        return self.db.get((family, key), "")

    def astdb_put(self, family: str, key: str, value: str) -> str:
        self.db[(family, key)] = value
        self.events.append(f"astdb_put:{family}:{value}")
        return ""

    def astdb_del(self, family: str, key: str) -> str:
        self.db.pop((family, key), None)
        return ""

    def trunk_ready(self, _line: str) -> bool:
        return True

    def place_outbound_call(self, _call_uuid: str, _number: str, _line: str) -> None:
        if self.dial_error:
            raise self.dial_error

    def remove_outbound_call_file(self, _call_uuid: str) -> bool:
        return True

    def remove_owner_ring_file(self, ring_id: str) -> bool:
        self.events.append(f"remove_owner_ring_file:{ring_id}")
        return True

    def place_owner_ring(self, call_uuid: str, ring_id: str) -> None:
        if self.ring_error:
            raise self.ring_error
        self.events.append(f"place_owner_ring:{ring_id}")
        self.owner_rings.append((call_uuid, ring_id))

    async def open_bridge_watcher(self) -> FakeBridgeWatcher:
        self.events.append("open_bridge_watcher")
        await asyncio.sleep(0.01)
        return FakeBridgeWatcher(self.bridge_result, self.bridge_delay_s)

    async def send_dtmf(self, _call_uuid: str, _keys: str) -> DTMFResult:
        self.dtmf_count += 1
        return self.dtmf_result

    async def stop_recording(self, call_uuid: str) -> tuple[bool, str]:
        self.recording_stopped.append(call_uuid)
        return True, ""

    async def hangup_call(self, call_uuid: str) -> tuple[bool, str]:
        self.hangups.append(call_uuid)
        return True, ""

    async def hangup_owner_ring(self, ring_id: str) -> tuple[bool, str]:
        self.hangups.append(f"owner:{ring_id}")
        return True, ""


def _make_cfg(
    tmp_path: Path,
    *,
    recording_enabled: bool = False,
    control_token: str = "real-ctl-secret-123",
    rotations: int = 5,
    error_retries: int = 2,
    max_inbound_s: int = 360,
):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
owner:
  name: "Jordan Lee"
agent:
  ring_timeout_s: 2
  max_inbound_s: {max_inbound_s}
  max_session_rotations: {rotations}
  max_session_error_retries: {error_retries}
  retry_backoff_base_s: 0.01
  retry_backoff_max_s: 0.02
storage:
  recording_enabled: {str(recording_enabled).lower()}
  spool_dir: "{tmp_path / 'spool'}"
  outgoing_dir: "{tmp_path / 'outgoing'}"
  prompts_dir: ""
""",
        encoding="utf-8",
    )
    return load_config(cfg_file, env={"CONTROL_API_TOKEN": control_token, "AMI_SECRET": "real-ami-secret-123"})


def test_ami_exact_actionid_mutation_killer_and_different_bridges_mutation_killer():
    """Kills two mutations from r2 review:
    1) Wrong ActionID & missing ActionID responses BEFORE the real ActionID Error response.
    2) Two parties entering DIFFERENT bridges (br-1 vs br-2) must NOT confirm bridge success.
    """
    async def run():
        scenario = {"bridge_mode": "same"}

        async def handle_ami(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            writer.write(b"Asterisk Call Manager/9.0.0\r\n")
            await writer.drain()
            while True:
                try:
                    raw = (await reader.readuntil(b"\r\n\r\n")).decode()
                except asyncio.IncompleteReadError:
                    break
                kv = dict(line.split(": ", 1) for line in raw.splitlines() if ": " in line)
                aid = kv.get("ActionID", "")
                act = kv.get("Action", "")
                if act == "Login":
                    writer.write(f"Response: Success\r\nActionID: {aid}\r\nMessage: OK\r\n\r\n".encode())
                    if kv.get("Events") == "call":
                        if scenario["bridge_mode"] == "same":
                            writer.write(
                                b"Event: BridgeEnter\r\nBridgeUniqueid: br-99\r\nUniqueid: uid-caller\r\n\r\n"
                                b"Event: BridgeEnter\r\nBridgeUniqueid: br-99\r\nUniqueid: uid-owner\r\n\r\n"
                            )
                        else:
                            # Parties in DIFFERENT bridges must NOT match!
                            writer.write(
                                b"Event: BridgeEnter\r\nBridgeUniqueid: br-1\r\nUniqueid: uid-caller\r\n\r\n"
                                b"Event: BridgeEnter\r\nBridgeUniqueid: br-2\r\nUniqueid: uid-owner\r\n\r\n"
                            )
                elif act == "PlayDTMF":
                    # Inject a missing-ActionID Success AND a wrong-ActionID Success BEFORE the real Error!
                    writer.write(b"Response: Success\r\nMessage: stale no id\r\n\r\n")
                    writer.write(b"Response: Success\r\nActionID: wrong-id-999\r\nMessage: wrong id\r\n\r\n")
                    if kv["Digit"] == "9":
                        writer.write(f"Response: Error\r\nActionID: {aid}\r\nMessage: Real failure\r\n\r\n".encode())
                    else:
                        writer.write(f"Response: Success\r\nActionID: {aid}\r\nMessage: Queued\r\n\r\n".encode())
                elif act == "Logoff":
                    writer.write(b"Response: Goodbye\r\n\r\n")
                    await writer.drain()
                    break
                await writer.drain()
            writer.close()

        srv = await asyncio.start_server(handle_ami, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            ami = AMIClient("127.0.0.1", port, "phoneagent", "real-ami-secret-123", digit_delay_s=0.0, pause_delay_s=0.0)
            # Must ignore missing/wrong ActionID Success and see the real Error on digit '9'!
            bad = await ami.send_dtmf("PJSIP/us-trunk-1", "1w9")
            assert bad.ok is False and bad.queued_digits == "1" and bad.failed_at == "9"

            # Same bridge -> True
            w1 = await ami.open_bridge_watcher()
            ok1, bid1 = await w1.wait("uid-caller", lambda: "uid-owner", lambda: "", timeout_s=1.0)
            assert ok1 is True and bid1 == "br-99"

            # Different bridges -> False!
            scenario["bridge_mode"] = "different"
            w2 = await ami.open_bridge_watcher()
            ok2, _ = await w2.wait("uid-caller", lambda: "uid-owner", lambda: "", timeout_s=0.25)
            assert ok2 is False

    asyncio.run(run())


def test_split_codeword_redaction_tool_replay_cache_and_hold_gate_rollback(tmp_path: Path):
    """Tests split code-word across chunks, model reason redaction, tool replay cache, and hold gate rollback."""
    async def run():
        cfg = _make_cfg(tmp_path)
        store = SQLiteRecordsStore(tmp_path / "calls.db")
        pbx = FakePBX(bridge_result=(False, "owner refused"))
        pbx.astdb_put("aiuid", "u-1", "uid-1")
        agent = PhoneAgent(cfg, store, pbx)

        # 1) Tool replay protection: same call_id executes send_dtmf ONLY ONCE
        call = Call(uuid="u-1", mode="out", out_mode="hold_for_me")
        r1 = await agent.run_tool(call, "press_keys", {"keys": "2"}, call_id="tid-1")
        r2 = await agent.run_tool(call, "press_keys", {"keys": "2"}, call_id="tid-1")
        assert r1 == r2 and pbx.dtmf_count == 1

        # 2) hold_for_me: ring fails -> handoff_allowed stays False; ring succeeds -> opens, then bridge fails -> re-closes!
        pbx_err = FakePBX(ring_error=OSError("spool err"))
        pbx_err.astdb_put("aiuid", "u-err", "uid-err")
        agent_err = PhoneAgent(cfg, store, pbx_err)
        c_err = Call(uuid="u-err", mode="out", out_mode="hold_for_me")
        res_err = await agent_err.run_tool(c_err, "transfer_to_owner", {"reason": "human"})
        assert res_err["ring_requested"] is False
        assert c_err.handoff_allowed is False

        # Ring succeeds -> opens -> bridge fails -> re-closes!
        res_ok = await agent.run_tool(call, "transfer_to_owner", {"reason": "human"})
        assert res_ok["ring_requested"] is True and call.handoff_allowed is True
        # Watcher opened BEFORE place_owner_ring!
        assert pbx.events.index("open_bridge_watcher") < pbx.events.index(f"place_owner_ring:{res_ok['ring_id']}")
        assert await call.transfer_task is False
        assert call.handoff_allowed is False

        # 3) Split code word across two chunks ("Sesa" + "me42") detected & redacted
        pbx2 = FakePBX(bridge_result=(True, "br-1"))
        pbx2.astdb_put("aiuid", "u-cw", "uid-cw")
        events = [
            SimpleNamespace(
                session_resumption_update=None, go_away=None, data=None, tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False, output_transcription=None, turn_complete=False,
                    input_transcription=SimpleNamespace(text="Hello my word is Sesa"),
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None, go_away=None, data=None, tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False, output_transcription=None, turn_complete=False,
                    input_transcription=SimpleNamespace(text="me42 please connect"),
                ),
            ),
        ]

        class FakeSess:
            def __init__(self):
                self._done = False

            async def send_realtime_input(self, **_kw):
                pass

            async def receive(self):
                if self._done:
                    return
                self._done = True
                for ev in events:
                    yield ev
                cw_call.ending = True

        @asynccontextmanager
        async def factory(_c, _h):
            yield FakeSess()

        agent2 = PhoneAgent(cfg, store, pbx2, live_session_factory=factory)
        cw_call = Call(uuid="u-cw", mode="in", codeword="Sesame42")
        await agent2.run_live_session(cw_call, bytearray())
        if cw_call.transfer_task:
            await cw_call.transfer_task
        assert len(pbx2.owner_rings) == 1
        assert "Sesame42" not in agent2.transcript_of(cw_call)
        assert "[REDACTED]" in agent2.transcript_of(cw_call)

    asyncio.run(run())


def test_aiout_published_before_audiosocket_hangup_shared_trace_and_concurrent_ring_and_sticky_refusal(tmp_path: Path):
    """Kills aiout-after-close mutation via shared event trace; tests concurrent ring prevention & sticky refusal."""
    async def run():
        cfg = _make_cfg(tmp_path)
        store = SQLiteRecordsStore(tmp_path / "calls.db")

        # 1) Shared event trace between AstDB and AudioSocket writer proves aiout is written BEFORE KIND_HANGUP!
        pbx = FakePBX()
        call_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        pbx.astdb_put("aiuid", call_uuid, "uid-a")

        class QuickEndSess:
            def __init__(self):
                self._done = False

            async def send_realtime_input(self, **_kw):
                pass

            async def receive(self):
                if self._done:
                    return
                self._done = True
                agent.calls[call_uuid].ending = True
                yield SimpleNamespace(
                    session_resumption_update=None, go_away=None, data=None, tool_call=None,
                    server_content=SimpleNamespace(
                        interrupted=False, input_transcription=None,
                        output_transcription=SimpleNamespace(text="Goodbye."), turn_complete=True,
                    ),
                )

        @asynccontextmanager
        async def factory(_c, _h):
            yield QuickEndSess()

        agent = PhoneAgent(cfg, store, pbx, live_session_factory=factory)

        # Build an in-memory Reader/Writer pair instrumented into pbx.events
        reader = asyncio.StreamReader()
        reader.feed_data(frame(KIND_UUID, bytes.fromhex(call_uuid.replace("-", ""))))

        class TracedWriter:
            def write(self, data: bytes) -> None:
                if data and data[0] == KIND_HANGUP:
                    pbx.events.append("socket:hangup")

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                pbx.events.append("socket:close")

        await agent.handle_audiosocket(reader, TracedWriter())
        assert pbx.events.index("astdb_put:aiout:done") < pbx.events.index("socket:hangup")

        # 2) Concurrent ring submissions: only ONE ring file written (sync reservation before first await!)
        pbx_c = FakePBX(bridge_result=(False, "timeout"), bridge_delay_s=0.05)
        pbx_c.astdb_put("aiuid", "u-conc", "uid-conc")
        agent_c = PhoneAgent(cfg, store, pbx_c)
        c_conc = Call(uuid="u-conc", mode="in")
        r1, r2 = await asyncio.gather(
            agent_c.run_tool(c_conc, "transfer_to_owner", {"reason": "a"}),
            agent_c.run_tool(c_conc, "transfer_to_owner", {"reason": "b"}),
        )
        assert len(pbx_c.owner_rings) == 1
        assert (r1.get("ring_id") is not None) ^ (r2.get("ring_id") is not None)
        if c_conc.transfer_task:
            await c_conc.transfer_task

        # 3) Sticky refusal: refusal during unanswered owner ring + provider disconnect on tool ack
        #    MUST preserve outcome='recording_declined', cancel handoff, and publish aiout=recording_declined!
        pbx_r = FakePBX(bridge_result=(False, "cancelled"), bridge_delay_s=5.0)
        pbx_r.astdb_put("aiuid", "u-ref", "uid-ref")
        pbx_r.astdb_put("airec", "u-ref", "rec.wav")

        class RefusalDisconnectSess:
            def __init__(self):
                self._done = False

            async def send_realtime_input(self, **_kw):
                pass

            async def send_tool_responses(self, _r):
                # Provider disconnects while acknowledging end_call(recording_declined=True)!
                raise ConnectionError("provider dropped during tool ack")

            async def receive(self):
                if self._done:
                    return
                self._done = True
                yield SimpleNamespace(
                    session_resumption_update=None, go_away=None, data=None, server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="t1", name="end_call", args={"recording_declined": True})]
                    ),
                )

        @asynccontextmanager
        async def ref_factory(_c, _h):
            yield RefusalDisconnectSess()

        agent_r = PhoneAgent(cfg, store, pbx_r, live_session_factory=ref_factory)
        c_ref = Call(uuid="u-ref", mode="in", recording_path="rec.wav")
        # Start an unanswered owner ring first
        ok_ring, _, _ = await agent_r._initiate_owner_ring(c_ref, "VIP")
        assert ok_ring is True
        await agent_r.run_live_session(c_ref, bytearray())
        assert c_ref.recording_declined is True
        assert c_ref.outcome == "recording_declined"
        assert pbx_r.astdb_get("aiout", "u-ref") == "recording_declined"
        assert pbx_r.recording_stopped == ["u-ref"]

    asyncio.run(run())


def test_refusal_through_audiosocket_stalled_ack_cancels_pending_ring_and_hangs_up_caller(tmp_path: Path):
    """Kills both r4 surviving mutations via full handle_audiosocket():
    1) Refusal during pending ring + stalled provider tool ack still completes promptly.
    2) Pending transfer_task is actually cancelled, ringattempt deleted, caller hung up via AMI,
       and aiout=recording_declined written BEFORE socket:hangup (even if ownerredir=1).
    """
    async def run():
        cfg = _make_cfg(tmp_path, recording_enabled=True)
        store = SQLiteRecordsStore(tmp_path / "calls.db")
        pbx = FakePBX(bridge_result=(True, "br-late"), bridge_delay_s=5.0)
        call_uuid = "12121212-3434-5656-7878-909090909090"
        pbx.astdb_put("aiuid", call_uuid, "uid-ref-as")
        pbx.astdb_put("airec", call_uuid, "20261219-120000-ref.wav")

        class StalledAckRefusalSess:
            def __init__(self):
                self._done = False

            async def send_realtime_input(self, **_kw):
                pass

            async def send_tool_responses(self, responses):
                # Block forever if refusal tries to wait for provider ack!
                if any(name == "end_call" for _, name, _ in responses):
                    await asyncio.Event().wait()

            async def receive(self):
                if self._done:
                    return
                self._done = True
                # First start a pending owner ring
                yield SimpleNamespace(
                    session_resumption_update=None, go_away=None, data=None, server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="t-ring", name="transfer_to_owner", args={"reason": "urgent"})]
                    ),
                )
                # Simulate ownerredir=1 already set so skipping the refusal finalizer would hit the redirect branch!
                ring_id = agent.calls[call_uuid].active_ring_id
                pbx.astdb_put("ownerredir", ring_id, "1")
                # Now caller declines recording!
                yield SimpleNamespace(
                    session_resumption_update=None, go_away=None, data=None, server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="t-ref", name="end_call", args={"recording_declined": True})]
                    ),
                )

        @asynccontextmanager
        async def factory(_c, _h):
            yield StalledAckRefusalSess()

        agent = PhoneAgent(cfg, store, pbx, live_session_factory=factory)
        reader = asyncio.StreamReader()
        reader.feed_data(frame(KIND_UUID, bytes.fromhex(call_uuid.replace("-", ""))))

        class TracedWriter:
            def write(self, data: bytes) -> None:
                if data and data[0] == KIND_HANGUP:
                    pbx.events.append("socket:hangup")

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                pbx.events.append("socket:close")

        # Must finish promptly without waiting for stalled send_tool_responses or 5s bridge_delay_s!
        await asyncio.wait_for(agent.handle_audiosocket(reader, TracedWriter()), timeout=1.5)

        call = agent.calls[call_uuid]
        assert call.outcome == "recording_declined"
        assert call.transfer_task is not None and call.transfer_task.cancelled()
        assert any(e.startswith("remove_owner_ring_file:") for e in pbx.events), "must remove queued ring file!"
        assert pbx.astdb_get("ringattempt", call_uuid) == ""
        assert call_uuid in pbx.recording_stopped
        assert call_uuid in pbx.hangups
        assert pbx.events.index("astdb_put:aiout:recording_declined") < pbx.events.index("socket:hangup")
        assert store.search_calls()["calls"] == []

    asyncio.run(run())


def test_control_api_auth_and_hold_for_me_audio_muted(tmp_path: Path):
    async def run():
        cfg = _make_cfg(tmp_path, control_token="real-ctl-token-999")
        store = SQLiteRecordsStore(tmp_path / "calls.db")
        pbx = FakePBX(dial_error=OSError("disk full"))
        agent = PhoneAgent(cfg, store, pbx)

        with pytest.raises(Refused, match="out_mode"):
            agent.dial("test", "check hours", out_mode="")
        with pytest.raises(Refused, match="disk full"):
            agent.dial("test", "check hours", out_mode="hold_for_me")
        assert agent.calls == {} and agent.out_log == []

        # hold_for_me mutes outgoing audio before handoff
        pcm_24k = struct.pack("<24h", *([1000] * 24))

        class HoldSess:
            def __init__(self):
                self._done = False

            async def send_realtime_input(self, **_kw):
                pass

            async def receive(self):
                if self._done:
                    return
                self._done = True
                yield SimpleNamespace(session_resumption_update=None, go_away=None, data=pcm_24k, server_content=None, tool_call=None)
                hold_call.ending = True

        @asynccontextmanager
        async def hfactory(_c, _h):
            yield HoldSess()

        out_buf = bytearray()
        hold_call = Call(uuid="u-h", mode="out", out_mode="hold_for_me")
        await PhoneAgent(cfg, store, pbx, live_session_factory=hfactory).run_live_session(hold_call, out_buf)
        assert len(out_buf) == 0

        # Control API Bearer check
        srv = await asyncio.start_server(agent.handle_control, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]

        async def req(auth: str = "") -> tuple[int, dict]:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            hdr = f"Authorization: {auth}\r\n" if auth else ""
            w.write(f"GET /calls HTTP/1.1\r\nHost: 127.0.0.1\r\n{hdr}\r\n".encode())
            await w.drain()
            raw = (await r.read()).decode()
            w.close()
            head, _, body = raw.partition("\r\n\r\n")
            return int(head.splitlines()[0].split()[1]), json.loads(body)

        async with srv:
            assert (await req())[0] == 401
            assert (await req("Bearer real-ctl-token-999")) == (200, {"calls": []})

    asyncio.run(run())


def test_phone_agent_audio_resampling_available_on_python_313():
    """On Python 3.13 the stdlib audioop module is gone; the agent's resampling must come from audioop-lts."""
    import phone_assistant.agent as agent_mod

    audioop = agent_mod.audioop
    pcm_24k = struct.pack("<24h", *([1000] * 24))
    # 24 kHz -> 8 kHz (used for outbound audio) and 8 kHz -> 16 kHz (used for inbound audio)
    down, _ = audioop.ratecv(pcm_24k, 2, 1, 24000, 8000, None)
    up, _ = audioop.ratecv(b"\x00\x01" * 8, 2, 1, 8000, 16000, None)
    assert len(down) > 0 and len(down) % 2 == 0
    assert len(up) > 0 and len(up) % 2 == 0


def test_calendar_accepts_quoted_and_plain_timezone_ids():
    ics = "BEGIN:VEVENT\nDTSTART;TZID={0}:20270104T090000\nDTEND;TZID={0}:20270104T100000\nEND:VEVENT\n"
    day, tz = date(2027, 1, 4), ZoneInfo("America/New_York")
    for tzid in ("America/Los_Angeles", '"America/Los_Angeles"'):
        assert busy_blocks_from_ics(ics.format(tzid), day, tz) == [("12:00", "13:00")]
