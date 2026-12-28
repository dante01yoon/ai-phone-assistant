#!/usr/bin/env python3
"""Executable Asterisk 20 Local-channel e2e harness with a scripted AudioSocket server.

Starts a private Asterisk 20 instance (-C <tmp>/etc/asterisk.conf) on dynamically allocated
ephemeral loopback ports (no external trunk or Gemini API needed) and verifies:
1. Forwarding loop guard (OWN_DID rejected with Hangup 17, zero AudioSocket sessions).
2. Recording OFF -> reaches AudioSocket AND produces zero .wav files.
3. IVR DTMF -> digits queued via AMI PlayDTMF observed in exact order in test/ivrkeys on receiving leg.
4. Owner accept (test-owner) -> two-leg AMI BridgeEnter confirmed with stable Uniqueids.
5. Owner refuse (test-owner-refuse) -> BridgeWatcher returns False.
6. Recording ON -> MixMonitor creates .wav ONLY AFTER Playback(custom/disclosure_rec) succeeds.
7. Missing disclosure prompt -> PLAYBACKSTATUS=FAILED -> non-recording fallback, zero .wav files.
8. Concurrent duplicate ring submission -> synchronous reservation prevents second ring file.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from phone_assistant.agent import Call, PhoneAgent
from phone_assistant.asterisk_config import write_asterisk_configs
from phone_assistant.config import AppConfig, load_config
from phone_assistant.pbx import AMIClient, AsteriskPBX
from phone_assistant.records import SQLiteRecordsStore

AMI_SECRET = "e2e-ami-secret-998877"
SP_PASSWORD = "e2e-softphone-pw-998877"
OWN_DID = "+15550109999"

KIND_HANGUP, KIND_UUID, KIND_AUDIO = 0x00, 0x01, 0x10


def _free_port(sock_type: int = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, sock_type) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _frame(kind: int, payload: bytes = b"") -> bytes:
    return bytes([kind]) + len(payload).to_bytes(2, "big") + payload


def _ast_rx(ast_conf: Path, cmd: str) -> str:
    return subprocess.run(
        ["asterisk", "-C", str(ast_conf), "-rx", cmd],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def _db_get(ast_conf: Path, family: str, key: str) -> str:
    out = _ast_rx(ast_conf, f"database get {family} {key}")
    return out.removeprefix("Value: ").strip() if out.startswith("Value: ") else ""


def _find_asterisk_moddir() -> str:
    for candidate in (
        "/usr/lib/x86_64-linux-gnu/asterisk/modules",
        "/usr/lib/aarch64-linux-gnu/asterisk/modules",
        "/usr/lib/asterisk/modules",
    ):
        if Path(candidate).is_dir():
            return candidate
    raise RuntimeError("Could not locate Asterisk modules directory")


def _write_private_asterisk_env(base: Path) -> Path:
    etc = base / "etc"
    var = base / "var"
    spool = base / "spool"
    run = base / "run"
    log = base / "log"
    for d in (
        etc,
        var / "sounds" / "custom",
        spool / "outgoing",
        spool / "callrec" / "ai",
        spool / "callrec" / "done",
        run,
        log,
    ):
        d.mkdir(parents=True, exist_ok=True)

    doc_src = Path("/usr/share/asterisk/documentation")
    if doc_src.is_dir():
        (var / "documentation").symlink_to(doc_src)
    en_src = Path("/usr/share/asterisk/sounds/en")
    if en_src.is_dir():
        (var / "sounds" / "en").symlink_to(en_src)

    moddir = _find_asterisk_moddir()
    ast_conf = etc / "asterisk.conf"
    ast_conf.write_text(
        f"""[directories]
astetcdir => {etc}
astmoddir => {moddir}
astvarlibdir => {var}
astdbdir => {var}
astkeydir => {var}
astdatadir => {var}
astagidir => {var}
astspooldir => {spool}
astrundir => {run}
astlogdir => {log}

[options]
verbose = 3
debug = 0
""",
        encoding="utf-8",
    )
    (etc / "modules.conf").write_text(
        """[modules]
autoload=yes
noload => chan_sip.so
noload => res_hep.so
noload => res_hep_pjsip.so
noload => res_hep_rtcp.so
""",
        encoding="utf-8",
    )
    return ast_conf


def _render_cfg(base: Path, ports: dict[str, int], *, recording_enabled: bool) -> AppConfig:
    cfg_file = base / "config.yaml"
    cfg_file.write_text(
        f"""
owner:
  name: "Test Owner"
telephony:
  us_did: "{OWN_DID}"
  default_owner_dial: "Local/s@test-owner/n"
  softphone:
    endpoint: "softphone"
    username: "softphone"
    bind: "127.0.0.1:{ports['sip_local']}"
    public_domain: "127.0.0.1:{ports['sip_local']}"
  twilio:
    bind: "127.0.0.1:{ports['sip_trunk']}"
    external_ip: "127.0.0.1"
    termination_domain: "example.pstn.twilio.com"
asterisk:
  agent_host: "127.0.0.1"
  agent_port: {ports['audiosocket']}
  ami_host: "127.0.0.1"
  ami_port: {ports['ami']}
  ami_user: "phoneagent"
agent:
  bind_host: "127.0.0.1"
  audiosocket_port: {ports['audiosocket']}
  ring_timeout_s: 15
storage:
  recording_enabled: {str(recording_enabled).lower()}
  spool_dir: "{base / 'spool' / 'callrec'}"
  outgoing_dir: "{base / 'spool' / 'outgoing'}"
  prompts_dir: ""
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file, env={"AMI_SECRET": AMI_SECRET, "SOFTPHONE_PASSWORD": SP_PASSWORD})
    write_asterisk_configs(cfg, base / "etc")
    return cfg


class PrivateAsteriskPBX(AsteriskPBX):
    """AsteriskPBX subclass that routes CLI commands to our private -C asterisk.conf."""

    def __init__(self, cfg: AppConfig, ast_conf: Path, ami: AMIClient) -> None:
        super().__init__(cfg, ami=ami)
        self.ast_conf = ast_conf

    def cli(self, command: str) -> str:
        return _ast_rx(self.ast_conf, command)


async def run_scenarios(base: Path, ast_conf: Path, ports: dict[str, int], cfg: AppConfig) -> None:
    ami = AMIClient("127.0.0.1", ports["ami"], "phoneagent", AMI_SECRET, digit_delay_s=0.5, pause_delay_s=0.4)
    pbx = PrivateAsteriskPBX(cfg, ast_conf, ami)
    store = SQLiteRecordsStore(base / "e2e_calls.db")
    agent = PhoneAgent(cfg, store, pbx)

    seen_uuids: list[str] = []
    mode_ref: dict[str, object] = {
        "mode": "quick_done",
        "bridge_result": None,
        "dtmf_result": None,
        "dup_result": None,
        "refuse_late_result": None,
        "guard_refuse_alive": None,
        "guard_stale_alive": None,
    }

    async def handle_as(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readexactly(3)
        payload = await reader.readexactly(int.from_bytes(head[1:], "big"))
        if head[0] != KIND_UUID:
            writer.close()
            return
        h = payload.hex()
        auid = f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
        seen_uuids.append(auid)
        mode = mode_ref["mode"]

        stop_silence = asyncio.Event()

        async def keepalive() -> None:
            while not stop_silence.is_set():
                try:
                    writer.write(_frame(KIND_AUDIO, bytes(320)))
                    await writer.drain()
                except Exception:
                    return
                await asyncio.sleep(0.02)

        ka = asyncio.create_task(keepalive())
        try:
            if mode == "ivr":
                await asyncio.sleep(1.5)
                chan = _db_get(ast_conf, "aichan", auid)
                res = await ami.send_dtmf(chan, "1w2")
                mode_ref["dtmf_result"] = (chan, res, _ast_rx(ast_conf, "core show channels concise"))
                await asyncio.sleep(1.5)
                _ast_rx(ast_conf, f"database put aiout {auid} done")
            elif mode in ("owner_accept", "owner_refuse"):
                caller_uid = _db_get(ast_conf, "aiuid", auid)
                ring_id = uuid.uuid4().hex[:12]
                watcher = await ami.open_bridge_watcher()
                _ast_rx(ast_conf, f"database put ringattempt {auid} {ring_id}")
                pbx.place_owner_ring(auid, ring_id)
                bridged, detail = await watcher.wait(
                    caller_uid,
                    lambda: _db_get(ast_conf, "owneruid", ring_id),
                    lambda: _db_get(ast_conf, "ownerup", ring_id),
                    timeout_s=15.0,
                )
                mode_ref["bridge_result"] = (bridged, detail)
                _ast_rx(ast_conf, f"database put aiout {auid} {'transfer' if bridged else 'done'}")
            elif mode == "dup_ring":
                # Fire two simultaneous transfer_to_owner tool calls via real PhoneAgent against live Asterisk
                call = Call(uuid=auid, mode="in")
                r1, r2 = await asyncio.gather(
                    agent.run_tool(call, "transfer_to_owner", {"reason": "first"}),
                    agent.run_tool(call, "transfer_to_owner", {"reason": "second"}),
                )
                bridged = await call.transfer_task if call.transfer_task else False
                mode_ref["dup_result"] = (r1, r2, bridged)
                _ast_rx(ast_conf, f"database put aiout {auid} {'transfer' if bridged else 'done'}")
            elif mode == "refuse_late_pickup":
                # Start owner ring against test-owner-late (answers after 3s and presses 1),
                # then refuse recording at 0.5s: invalidate ringattempt, set aiout=recording_declined,
                # stop MixMonitor, and hang up caller leg; verify late pickup does NOT bridge!
                caller_uid = _db_get(ast_conf, "aiuid", auid)
                ring_id = uuid.uuid4().hex[:12]
                watcher = await ami.open_bridge_watcher()
                _ast_rx(ast_conf, f"database put ringattempt {auid} {ring_id}")
                pbx.place_owner_ring(auid, ring_id)
                await asyncio.sleep(0.5)
                _ast_rx(ast_conf, f"database put aiout {auid} recording_declined")
                _ast_rx(ast_conf, f"database del ringattempt {auid}")
                await pbx.stop_recording(auid)
                await pbx.hangup_call(auid)
                bridged, detail = await watcher.wait(
                    caller_uid,
                    lambda: _db_get(ast_conf, "owneruid", ring_id),
                    lambda: _db_get(ast_conf, "ownerup", ring_id),
                    timeout_s=8.0,
                )
                mode_ref["refuse_late_result"] = (bridged, detail)
            elif mode == "guard_refuse_alive":
                # Isolate ONLY the aiout=recording_declined guard: caller stays ALIVE & ringattempt stays intact!
                caller_uid = _db_get(ast_conf, "aiuid", auid)
                ring_id = uuid.uuid4().hex[:12]
                watcher = await ami.open_bridge_watcher()
                _ast_rx(ast_conf, f"database put ringattempt {auid} {ring_id}")
                pbx.place_owner_ring(auid, ring_id)
                await asyncio.sleep(0.5)
                # Set ONLY recording_declined (keep ringattempt intact and keep caller leg alive!)
                _ast_rx(ast_conf, f"database put aiout {auid} recording_declined")
                bridged, detail = await watcher.wait(
                    caller_uid,
                    lambda: _db_get(ast_conf, "owneruid", ring_id),
                    lambda: _db_get(ast_conf, "ownerup", ring_id),
                    timeout_s=8.0,
                )
                redir_touched = _db_get(ast_conf, "ownerredir", ring_id)
                mode_ref["guard_refuse_alive"] = (bridged, detail, redir_touched)
            elif mode == "guard_stale_alive":
                # Isolate ONLY the ringattempt!=RING_ID guard: caller stays ALIVE & NO recording_declined!
                caller_uid = _db_get(ast_conf, "aiuid", auid)
                ring_id = uuid.uuid4().hex[:12]
                watcher = await ami.open_bridge_watcher()
                _ast_rx(ast_conf, f"database put ringattempt {auid} {ring_id}")
                pbx.place_owner_ring(auid, ring_id)
                await asyncio.sleep(0.5)
                # Invalidate ONLY ringattempt (no recording_declined, caller leg stays alive!)
                _ast_rx(ast_conf, f"database del ringattempt {auid}")
                bridged, detail = await watcher.wait(
                    caller_uid,
                    lambda: _db_get(ast_conf, "owneruid", ring_id),
                    lambda: _db_get(ast_conf, "ownerup", ring_id),
                    timeout_s=8.0,
                )
                redir_touched = _db_get(ast_conf, "ownerredir", ring_id)
                mode_ref["guard_stale_alive"] = (bridged, detail, redir_touched)
                _ast_rx(ast_conf, f"database put aiout {auid} done")
            else:
                await asyncio.sleep(0.8)
                _ast_rx(ast_conf, f"database put aiout {auid} done")
        finally:
            stop_silence.set()
            ka.cancel()
            try:
                writer.write(_frame(KIND_HANGUP))
                await writer.drain()
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle_as, "127.0.0.1", ports["audiosocket"])
    async with srv:
        # 1. Forwarding loop guard
        before = len(seen_uuids)
        _ast_rx(ast_conf, "channel originate Local/s@test-loop application Wait 2")
        await asyncio.sleep(2.5)
        assert len(seen_uuids) == before, "Forwarding loop guard failed: OWN_DID reached AudioSocket!"
        print("PASS [1/12] forwarding loop guard")

        # 2. Recording OFF -> reaches AudioSocket AND produces zero .wav files
        before = len(seen_uuids)
        mode_ref["mode"] = "quick_done"
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        await asyncio.sleep(3.5)
        assert len(seen_uuids) > before, "Recording OFF call never reached AudioSocket!"
        wavs = list((base / "spool" / "callrec").rglob("*.wav"))
        assert not wavs, f"Recording OFF wrote WAV files: {wavs}"
        print("PASS [2/12] recording OFF reached AudioSocket and produced zero WAV files")

        # 3. IVR DTMF observed in order on receiving leg
        mode_ref["mode"] = "ivr"
        mode_ref["dtmf_result"] = None
        _ast_rx(ast_conf, "database del test ivrkeys")
        auid = str(uuid.uuid4())
        pbx.place_outbound_call(auid, "test-ivr", "test")
        await asyncio.sleep(7.0)
        chan_used, dtmf_res, chans_dump = mode_ref["dtmf_result"] or ("", None, "")
        assert dtmf_res and dtmf_res.ok, f"AMI DTMF failed on chan={chan_used!r}: {dtmf_res} | channels={chans_dump!r}"
        observed = _db_get(ast_conf, "test", "ivrkeys")
        assert "1" in observed and "2" in observed and observed.index("1") < observed.index("2"), (
            f"Receiving leg did not observe 1 then 2 in order: {observed!r}"
        )
        print(f"PASS [3/12] IVR DTMF observed in order ({observed!r})")

        # 4. Owner accept -> two-leg AMI BridgeEnter confirmed
        mode_ref["mode"] = "owner_accept"
        mode_ref["bridge_result"] = None
        _ast_rx(ast_conf, "database put owner dial Local/s@test-owner/n")
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        await asyncio.sleep(9.0)
        assert mode_ref["bridge_result"] and mode_ref["bridge_result"][0] is True, (
            f"Owner accept did not confirm BridgeEnter: {mode_ref['bridge_result']}"
        )
        print(f"PASS [4/12] owner accept BridgeEnter confirmed ({mode_ref['bridge_result'][1]})")

        # 5. Owner refuse -> BridgeEnter returns False
        mode_ref["mode"] = "owner_refuse"
        mode_ref["bridge_result"] = None
        _ast_rx(ast_conf, "database put owner dial Local/s@test-owner-refuse/n")
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        await asyncio.sleep(7.0)
        assert mode_ref["bridge_result"] and mode_ref["bridge_result"][0] is False, (
            f"Owner refuse unexpectedly reported bridge success: {mode_ref['bridge_result']}"
        )
        print("PASS [5/12] owner refuse returns False")

        # 6. Recording ON -> MixMonitor starts AFTER disclosure Playback succeeds
        _render_cfg(base, ports, recording_enabled=True)
        _ast_rx(ast_conf, "dialplan reload")
        before = len(seen_uuids)
        mode_ref["mode"] = "quick_done"
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(48):  # up to 12s (espeak-ng spoken disclosure_rec takes ~5-6s)
            if len(seen_uuids) > before:
                break
            await asyncio.sleep(0.25)
        await asyncio.sleep(1.5)
        assert len(seen_uuids) > before, "Recording ON call never reached AudioSocket!"
        rec_wavs = list((base / "spool" / "callrec" / "ai").glob("*.wav"))
        assert len(rec_wavs) >= 1, "Recording ON did not create WAV after disclosure Playback"
        print(f"PASS [6/12] recording ON created WAV after disclosure ({rec_wavs[0].name})")

        # 7. Missing disclosure prompt -> PLAYBACKSTATUS=FAILED -> non-recording fallback, ZERO new WAVs!
        for w in rec_wavs:
            w.unlink()
        (base / "var" / "sounds" / "custom" / "disclosure_rec.wav").unlink()
        before = len(seen_uuids)
        mode_ref["mode"] = "quick_done"
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(32):
            if len(seen_uuids) > before:
                break
            await asyncio.sleep(0.25)
        await asyncio.sleep(1.5)
        assert len(seen_uuids) > before, "Missing-disclosure call should still reach AudioSocket without recording!"
        after_wavs = list((base / "spool" / "callrec" / "ai").glob("*.wav"))
        assert not after_wavs, f"Missing disclosure prompt still started MixMonitor: {after_wavs}"
        print("PASS [7/12] missing disclosure prompt fell back to non-recording (zero WAVs)")

        # 8. Concurrent duplicate ring submission -> only ONE ring submitted and bridged cleanly
        _render_cfg(base, ports, recording_enabled=False)
        _ast_rx(ast_conf, "dialplan reload")
        _ast_rx(ast_conf, "database put owner dial Local/s@test-owner/n")
        mode_ref["mode"] = "dup_ring"
        mode_ref["dup_result"] = None
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(48):
            if mode_ref["dup_result"] is not None:
                break
            await asyncio.sleep(0.25)
        assert mode_ref["dup_result"] is not None, "Duplicate ring scenario did not complete"
        r1, r2, bridged = mode_ref["dup_result"]
        assert (r1.get("ring_id") is not None) ^ (r2.get("ring_id") is not None), f"Expected exactly 1 ring_id: {r1}, {r2}"
        assert bridged is True, "Single reserved ring attempt failed to bridge"
        print("PASS [8/12] concurrent duplicate ring prevented and single attempt bridged")

        # 9. Missing voicemail disclosure prompt -> Record() skipped -> zero WAVs and zero JSON metadata
        _render_cfg(base, ports, recording_enabled=True)
        _ast_rx(ast_conf, "dialplan reload")
        for f in (base / "spool" / "callrec").rglob("*"):
            if f.is_file():
                f.unlink()
        (base / "var" / "sounds" / "custom" / "greet_rec_ko.wav").unlink()
        _ast_rx(ast_conf, "channel originate Local/s@test-kr application Wait 4")
        await asyncio.sleep(3.5)
        vm_files = [f for f in (base / "spool" / "callrec").rglob("*") if f.is_file()]
        assert not vm_files, f"Missing voicemail disclosure still recorded files: {vm_files}"
        print("PASS [9/12] missing voicemail disclosure skipped Record() (zero WAV/JSON files)")

        # 10. Recording refused while owner ring is pending, then owner picks up late -> not bridged, both legs end
        from scripts.generate_sounds import generate_all

        generate_all(base / "var" / "sounds" / "custom", owner_name="Test Owner", allow_tone_fallback=True)
        _render_cfg(base, ports, recording_enabled=True)
        _ast_rx(ast_conf, "dialplan reload")
        _ast_rx(ast_conf, "database put owner dial Local/s@test-owner-late/n")
        mode_ref["mode"] = "refuse_late_pickup"
        mode_ref["refuse_late_result"] = None
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(60):
            if mode_ref["refuse_late_result"] is not None:
                break
            await asyncio.sleep(0.25)
        assert mode_ref["refuse_late_result"] is not None, "Refusal + late pickup scenario did not finish"
        bridged_late, detail_late = mode_ref["refuse_late_result"]
        assert bridged_late is False, f"Late owner pickup unexpectedly bridged after refusal: {detail_late}"
        await asyncio.sleep(2.5)
        remaining_chans = _ast_rx(ast_conf, "core show channels concise")
        assert not remaining_chans, f"Expected both legs ended after refusal + late pickup, left: {remaining_chans!r}"
        print(f"PASS [10/12] refusal cancelled pending ring; late pickup not bridged and both legs ended ({detail_late})")

        # 11. Isolated refusal guard while caller stays ALIVE (ringattempt intact; ONLY aiout=recording_declined blocks pickup)
        _render_cfg(base, ports, recording_enabled=False)
        _ast_rx(ast_conf, "dialplan reload")
        _ast_rx(ast_conf, "database put owner dial Local/s@test-owner-late/n")
        mode_ref["mode"] = "guard_refuse_alive"
        mode_ref["guard_refuse_alive"] = None
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(60):
            if mode_ref["guard_refuse_alive"] is not None:
                break
            await asyncio.sleep(0.25)
        assert mode_ref["guard_refuse_alive"] is not None, "guard_refuse_alive did not finish"
        b11, d11, redir11 = mode_ref["guard_refuse_alive"]
        assert b11 is False, f"Refusal guard failed to block late pickup while caller alive: {d11}"
        assert redir11 == "", f"Refusal guard failed: ChannelRedirect was attempted (ownerredir={redir11!r})"
        print(f"PASS [11/12] isolated refusal guard blocked late pickup before redirect ({d11})")

        # 12. Isolated ringattempt guard while caller stays ALIVE (no refusal; ONLY ringattempt deletion blocks pickup)
        mode_ref["mode"] = "guard_stale_alive"
        mode_ref["guard_stale_alive"] = None
        _ast_rx(ast_conf, "channel originate Local/s@test-us extension s@test-caller-en")
        for _ in range(60):
            if mode_ref["guard_stale_alive"] is not None:
                break
            await asyncio.sleep(0.25)
        assert mode_ref["guard_stale_alive"] is not None, "guard_stale_alive did not finish"
        b12, d12, redir12 = mode_ref["guard_stale_alive"]
        assert b12 is False, f"Stale ringattempt guard failed to block late pickup while caller alive: {d12}"
        assert redir12 == "", f"Stale ringattempt guard failed: ChannelRedirect was attempted (ownerredir={redir12!r})"
        print(f"PASS [12/12] isolated ringattempt guard blocked late pickup before redirect ({d12})")


def main() -> None:
    from scripts.generate_sounds import generate_all

    ports = {
        "ami": _free_port(socket.SOCK_STREAM),
        "audiosocket": _free_port(socket.SOCK_STREAM),
        "sip_local": _free_port(socket.SOCK_DGRAM),
        "sip_trunk": _free_port(socket.SOCK_DGRAM),
    }

    with tempfile.TemporaryDirectory(prefix="apa-e2e-") as td:
        base = Path(td)
        ast_conf = _write_private_asterisk_env(base)
        generate_all(base / "var" / "sounds" / "custom", owner_name="Test Owner", allow_tone_fallback=True)
        cfg = _render_cfg(base, ports, recording_enabled=False)

        proc = subprocess.Popen(
            ["asterisk", "-C", str(ast_conf), "-f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            booted = False
            for _ in range(120):
                out = _ast_rx(ast_conf, "core waitfullybooted")
                if "fully booted" in out.lower():
                    booted = True
                    break
                time.sleep(0.25)
            if not booted:
                raise RuntimeError("Private Asterisk instance failed to boot within 30s")
            asyncio.run(run_scenarios(base, ast_conf, ports, cfg))
            print("ALL 12 ASTERISK E2E SCENARIOS PASSED")
        finally:
            _ast_rx(ast_conf, "core stop now")
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
