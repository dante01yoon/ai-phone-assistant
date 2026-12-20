"""Narrowly scoped Asterisk PBX integration: exact AMI ActionID, Uniqueid BridgeWatcher, AstDB, call files."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import AppConfig
from .safety import has_control_chars


@dataclass(frozen=True)
class DTMFResult:
    ok: bool
    queued_digits: str
    failed_at: str = ""
    error: str = ""


def parse_ami_packet(raw: str) -> dict[str, str]:
    """Parse an AMI key-value packet into a lowercase-key dict."""
    out: dict[str, str] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        out[k.strip().lower()] = v.strip()
    return out


def _check_ami_value(val: object, name: str) -> str:
    s = str(val)
    if has_control_chars(s):
        raise ValueError(f"AMI parameter '{name}' contains disallowed control characters")
    return s


class BridgeWatcher:
    """Active AMI Events:call subscription opened BEFORE owner ring submission.

    Correlates stable channel Uniqueids (not mutable channel names) in the SAME BridgeUniqueid.
    """

    def __init__(
        self,
        client: AMIClient,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._client = client
        self._reader = reader
        self._writer = writer
        self._closed = False

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._client._logoff(self._writer)

    async def wait(
        self,
        caller_uniqueid: str,
        get_owner_uniqueid: Callable[[], str],
        get_owner_status: Callable[[], str],
        *,
        timeout_s: float = 40.0,
        poll_interval_s: float = 0.2,
    ) -> tuple[bool, str]:
        """Return (True, bridge_id) ONLY when BOTH caller_uniqueid and owner_uniqueid enter the SAME bridge."""
        bridges: dict[str, set[str]] = {}
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False, "timeout waiting for BridgeEnter"
                status = get_owner_status()
                if status in ("0", "failed"):
                    return False, f"owner leg ended with status={status}"
                try:
                    pkt = await self._client._read_packet(self._reader, timeout=min(poll_interval_s, rem))
                except TimeoutError:
                    continue
                except asyncio.IncompleteReadError:
                    return False, "AMI connection closed"

                ev = pkt.get("event", "")
                bid = pkt.get("bridgeuniqueid", "")
                uid = pkt.get("uniqueid", "")
                if ev == "BridgeEnter" and bid and uid:
                    members = bridges.setdefault(bid, set())
                    members.add(uid)
                    owner_uid = get_owner_uniqueid()
                    if caller_uniqueid in members and owner_uid and owner_uid in members:
                        return True, bid
                elif ev == "BridgeLeave" and bid and uid:
                    if bid in bridges:
                        bridges[bid].discard(uid)
                elif ev == "BridgeDestroy" and bid:
                    bridges.pop(bid, None)
        except Exception as exc:
            return False, str(exc)
        finally:
            await self.close()


class AMIClient:
    """Async Asterisk Manager Interface client bound to loopback with strict ActionID matching."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        secret: str,
        *,
        digit_delay_s: float = 0.35,
        pause_delay_s: float = 0.5,
        timeout_s: float = 10.0,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.secret = secret
        self.digit_delay_s = digit_delay_s
        self.pause_delay_s = pause_delay_s
        self.timeout_s = timeout_s

    async def _read_packet(self, reader: asyncio.StreamReader, timeout: float | None = None) -> dict[str, str]:
        raw = (
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout or self.timeout_s)
        ).decode("utf-8", errors="replace")
        return parse_ami_packet(raw)

    async def _action(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        **kv: object,
    ) -> dict[str, str]:
        action_id = uuid.uuid4().hex[:12]
        fields = {"ActionID": action_id, **{k: _check_ami_value(v, k) for k, v in kv.items()}}
        payload = "".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n"
        writer.write(payload.encode("utf-8"))
        await writer.drain()

        deadline = time.monotonic() + self.timeout_s
        while True:
            rem = max(0.05, deadline - time.monotonic())
            pkt = await self._read_packet(reader, timeout=rem)
            # Require EXACT ActionID match on every response (reject missing or mismatched ActionID)
            if "response" not in pkt or pkt.get("actionid") != action_id:
                continue
            if pkt.get("response") != "Success":
                raise RuntimeError(pkt.get("message") or f"AMI error: {pkt.get('response')}")
            return pkt

    async def _open_and_login(self, *, events: str = "off") -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not self.secret:
            raise RuntimeError("AMI_SECRET not configured")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.timeout_s
        )
        await asyncio.wait_for(reader.readline(), timeout=self.timeout_s)  # AMI banner
        await self._action(
            reader, writer, Action="Login", Username=self.username, Secret=self.secret, Events=events
        )
        return reader, writer

    async def _logoff(self, writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        try:
            writer.write(b"Action: Logoff\r\n\r\n")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def open_bridge_watcher(self) -> BridgeWatcher:
        """Open an AMI Events:call subscription BEFORE originating the owner ring."""
        reader, writer = await self._open_and_login(events="call")
        return BridgeWatcher(self, reader, writer)

    async def send_dtmf(self, channel: str, keys: str) -> DTMFResult:
        """Queue DTMF digits via AMI PlayDTMF, verifying exact ActionID Success on every digit.

        Pauses ('w') are executed as delays and are NOT counted as queued digits.
        """
        clean = re.sub(r"[^0-9*#w]", "", keys or "")[:30]
        if not any(c in "0123456789*#" for c in clean):
            return DTMFResult(ok=False, queued_digits="", error="no DTMF digits to send")
        if not channel:
            return DTMFResult(ok=False, queued_digits="", error="channel not found")

        queued: list[str] = []
        writer: asyncio.StreamWriter | None = None
        current_digit = ""
        try:
            reader, writer = await self._open_and_login(events="off")
            for k in clean:
                if k == "w":
                    if self.pause_delay_s > 0:
                        await asyncio.sleep(self.pause_delay_s)
                    continue
                current_digit = k
                await self._action(reader, writer, Action="PlayDTMF", Channel=channel, Digit=k, Duration=200)
                queued.append(k)
                if self.digit_delay_s > 0:
                    await asyncio.sleep(self.digit_delay_s)
            return DTMFResult(ok=True, queued_digits="".join(queued))
        except Exception as exc:
            return DTMFResult(ok=False, queued_digits="".join(queued), failed_at=current_digit, error=str(exc))
        finally:
            await self._logoff(writer)

    async def stop_mixmonitor(self, channel: str) -> tuple[bool, str]:
        """Stop MixMonitor via AMI (requires write=call). Surfaces errors."""
        if not channel:
            return False, "channel not found"
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await self._open_and_login(events="off")
            await self._action(reader, writer, Action="StopMixMonitor", Channel=channel)
            return True, ""
        except Exception as exc:
            return False, str(exc)
        finally:
            await self._logoff(writer)

    async def hangup_channel(self, channel: str) -> tuple[bool, str]:
        """Hang up an active channel via AMI."""
        if not channel:
            return False, "channel not found"
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await self._open_and_login(events="off")
            await self._action(reader, writer, Action="Hangup", Channel=channel)
            return True, ""
        except Exception as exc:
            return False, str(exc)
        finally:
            await self._logoff(writer)


class AsteriskPBX:
    """Single-host Asterisk integration (CLI AstDB + AMI + atomic call files)."""

    def __init__(self, cfg: AppConfig, ami: AMIClient | None = None) -> None:
        self.cfg = cfg
        self.ami = ami or AMIClient(
            host=cfg.asterisk.ami_host,
            port=cfg.asterisk.ami_port,
            username=cfg.asterisk.ami_user,
            secret=cfg.secrets.ami_secret,
        )

    def cli(self, command: str) -> str:
        return subprocess.run(
            ["asterisk", "-rx", command], capture_output=True, text=True, check=False
        ).stdout.strip()

    def astdb(self, *args: str) -> str:
        for a in args:
            if has_control_chars(a):
                raise ValueError("AstDB argument contains control characters")
        return self.cli("database " + " ".join(args))

    def astdb_get(self, family: str, key: str) -> str:
        out = self.astdb("get", family, key)
        return out.removeprefix("Value: ").strip() if out.startswith("Value: ") else ""

    def astdb_put(self, family: str, key: str, value: str) -> str:
        return self.astdb("put", family, key, value)

    def astdb_del(self, family: str, key: str) -> str:
        return self.astdb("del", family, key)

    def astdb_show(self, family: str) -> list[tuple[str, str]]:
        out = self.astdb("show", family)
        return [(n, v.strip()) for n, v in re.findall(rf"/{re.escape(family)}/(\S+)\s*:\s*(.*)", out)]

    def trunk_ready(self, line: str) -> bool:
        out = self.cli(f"pjsip show endpoint {line}-trunk")
        return bool(out) and "Unable to find" not in out

    def _write_call_file(self, filename: str, lines: list[str]) -> Path:
        for line in lines:
            if has_control_chars(line):
                raise ValueError("Call file line contains control characters")
        outgoing = Path(self.cfg.storage.outgoing_dir)
        tmp = outgoing.parent / f"tmp-{filename}"
        dest = outgoing / filename
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.rename(tmp, dest)
        return dest

    def place_outbound_call(self, call_uuid: str, number: str, line: str) -> Path:
        if line == "test":
            ctx = "test-ivr" if number == "test-ivr" else "test-callee-en"
            channel = f"Local/s@{ctx}/n"
        else:
            dial_num = number if line == "us" else "0" + number[3:]
            channel = f"PJSIP/{dial_num}@{line}-trunk"
        wait_time = max(15, self.cfg.agent.dial_timeout_s - 15)
        lines = [
            f"Channel: {channel}",
            "Context: ai-out",
            "Extension: s",
            "Priority: 1",
            f"WaitTime: {wait_time}",
            "MaxRetries: 0",
            f"Setvar: __AUID={call_uuid}",
            f"Setvar: __LINE={line}",
        ]
        if line == "us" and self.cfg.telephony.us_did:
            lines.append(f"CallerID: <{self.cfg.telephony.us_did}>")
        return self._write_call_file(f"{call_uuid}.call", lines)

    def remove_outbound_call_file(self, call_uuid: str) -> bool:
        dest = Path(self.cfg.storage.outgoing_dir) / f"{call_uuid}.call"
        try:
            dest.unlink()
            return True
        except FileNotFoundError:
            return False

    def remove_owner_ring_file(self, ring_id: str) -> bool:
        dest = Path(self.cfg.storage.outgoing_dir) / f"ring-{ring_id}.call"
        try:
            dest.unlink()
            return True
        except FileNotFoundError:
            return False

    def place_owner_ring(self, call_uuid: str, ring_id: str) -> Path:
        """Write an owner-ring call file (attempt ID already stored in DB(ringattempt/<call_uuid>))."""
        lines = [
            "Channel: Local/s@owner-ring/n",
            "Context: owner-pickup",
            "Extension: s",
            "Priority: 1",
            "WaitTime: 30",
            "MaxRetries: 0",
            f"Setvar: __AUID={call_uuid}",
            f"Setvar: __RING_ID={ring_id}",
        ]
        return self._write_call_file(f"ring-{ring_id}.call", lines)

    async def open_bridge_watcher(self) -> BridgeWatcher:
        return await self.ami.open_bridge_watcher()

    async def send_dtmf(self, call_uuid: str, keys: str) -> DTMFResult:
        chan = self.astdb_get("aichan", call_uuid)
        return await self.ami.send_dtmf(chan, keys)

    async def stop_recording(self, call_uuid: str) -> tuple[bool, str]:
        chan = self.astdb_get("aichan", call_uuid)
        return await self.ami.stop_mixmonitor(chan)

    async def hangup_call(self, call_uuid: str) -> tuple[bool, str]:
        chan = self.astdb_get("aichan", call_uuid)
        return await self.ami.hangup_channel(chan)

    async def hangup_owner_ring(self, ring_id: str) -> tuple[bool, str]:
        chan = self.astdb_get("ownerchan", ring_id)
        if not chan:
            return False, "owner channel not active"
        return await self.ami.hangup_channel(chan)
