"""Optional Telegram adapter: cleanly split into Notifications and Authenticated Commands.

- TelegramNotifier: one-way live call cards and ring alerts (redacts secrets before truncating).
- TelegramCommandHandler: authenticated owner-only control plane verifying both chat_id and sender user_id.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import urllib.error
import urllib.request
from typing import Any

from .config import AppConfig
from .safety import Refused, normalize_number, redact_secrets


def pretty_number(number: str) -> str:
    m = re.fullmatch(r"\+1(\d{3})(\d{3})(\d{4})", number or "")
    return f"+1 {m[1]}-{m[2]}-{m[3]}" if m else (number or "unknown")


WHO = {"them": "Caller", "ai": "AI", "owner": "Owner", "system": "System"}
STATE = {
    "dialing": "Dialing",
    "live": "Live (AI)",
    "takeover": "Owner took over",
    "ended": "Ended",
}


class TelegramNotifier:
    """One-way Telegram notification delivery (no command execution)."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.token = cfg.secrets.telegram_bot_token
        self.chat_id = cfg.secrets.telegram_chat_id
        self.live_url_base = f"{cfg.ui.public_url}/live/" if cfg.ui.public_url else ""
        self.did_display = pretty_number(cfg.telephony.us_did)

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def _api_sync(self, method: str, **params: Any) -> Any:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 15) as r:
                return json.loads(r.read())["result"]
        except urllib.error.HTTPError as exc:
            # Redact secrets BEFORE truncating so partial tokens can never leak
            raw_err = exc.read().decode(errors="replace")
            redacted = redact_secrets(raw_err, self.cfg.secrets.all_values())
            raise RuntimeError(f"telegram {method} failed (HTTP {exc.code}): {redacted[:200]}") from None

    async def api(self, method: str, **params: Any) -> Any:
        return await asyncio.to_thread(self._api_sync, method, **params)

    def render_card(self, call: Any) -> str:
        prefix = f"Outbound ({call.out_mode}) -> " if call.mode == "out" else "Inbound: "
        head = f"{prefix}<b>{html.escape(pretty_number(call.number))}</b>"
        if call.vip:
            head += f" [VIP: {html.escape(call.vip)}]"
        if call.name and call.mode == "out":
            head += f" ({html.escape(call.name)})"
        status = "Ring requested..." if call.ringing else STATE.get(call.state, call.state)
        lines = [
            f"<b>{WHO.get(s, s)}:</b> {html.escape(t.strip()[:300])}"
            for s, t in call.lines[-10:]
            if t.strip()
        ]
        body = "\n".join(lines) or "<i>(no transcript yet)</i>"
        text = f"{head}\n{status}\n\n{body}"
        if call.state == "ended":
            m = call.message or call.result or {}
            if call.recording_declined:
                text += "\n\nRecording declined; call ended without saving."
            elif call.spam:
                text += "\n\nEnded as spam."
            elif m:
                text += "\n\nSummary: " + html.escape(" | ".join(str(v) for v in m.values() if v)[:600])
        return text[-4000:]

    def buttons(self, call: Any) -> dict[str, Any]:
        if call.state == "ended":
            return {"inline_keyboard": []}
        rows: list[list[dict[str, str]]] = []
        if self.cfg.notifications.telegram_commands_enabled:
            row = [{"text": "Hang up", "callback_data": f"hang:{call.uuid}"}]
            if call.state == "live" and not call.ringing:
                row.insert(0, {"text": "Take over", "callback_data": f"take:{call.uuid}"})
            rows.append(row)
        if self.live_url_base:
            rows.append([{"text": "Open live view", "url": self.live_url_base + call.uuid}])
        return {"inline_keyboard": rows}

    async def send_live_card(self, call: Any) -> None:
        if not self.enabled:
            return
        sent = await self.api(
            "sendMessage",
            chat_id=self.chat_id,
            text=self.render_card(call),
            parse_mode="HTML",
            reply_markup=self.buttons(call),
        )
        shown = None
        while True:
            done = call.state == "ended"
            if done:
                await asyncio.sleep(1)
            view = (self.render_card(call), json.dumps(self.buttons(call)))
            if view != shown:
                try:
                    await self.api(
                        "editMessageText",
                        chat_id=self.chat_id,
                        message_id=sent["message_id"],
                        text=view[0],
                        parse_mode="HTML",
                        reply_markup=json.loads(view[1]),
                    )
                    shown = view
                except Exception as exc:
                    if "not modified" not in str(exc):
                        print("telegram edit failed", flush=True)
            if done:
                return
            await asyncio.sleep(self.cfg.notifications.telegram_edit_interval_s)

    async def send_ring_alert(self, call: Any, who: str, _reason: str) -> None:
        if not self.enabled:
            return
        # Do not include untrusted model-provided reason strings in logs or alerts
        text = (
            f"<b>Transfer request</b>: {html.escape(who or pretty_number(call.number))}\n"
            f"Your phone is being rung ({html.escape(self.did_display)}). Answer and press <b>1</b> to connect."
        )
        try:
            await self.api("sendMessage", chat_id=self.chat_id, text=text, parse_mode="HTML")
        except Exception:
            print("telegram ring alert failed", flush=True)


HELP_TEXT = (
    "Commands:\n"
    "/hold <number> <department/goal> — silent hold-for-me (navigates IVR, transfers when human answers)\n"
    "/call <number> <task> — outbound AI task call\n"
    "/vip <number> <label> — add VIP caller\n"
    "/unvip <number> — remove VIP caller\n"
    "/vips — list VIP callers\n"
    "/code <word|off> — set/disable transfer code word\n"
    "/ring <us-number> — set mobile number for owner transfers\n"
    "/learn <note> — teach memory directly\n"
    "/forget <note> — remove from memory\n"
    "/approve — approve pending learned rules\n"
    "/memory — view learned memory\n"
    "/status — active calls and settings"
)


class TelegramCommandHandler:
    """Authenticated owner-only Telegram command plane (verifies chat_id AND sender user_id)."""

    def __init__(
        self,
        cfg: AppConfig,
        agent: Any,
        pbx: Any,
        learner: Any,
        notifier: TelegramNotifier,
    ) -> None:
        self.cfg = cfg
        self.agent = agent
        self.pbx = pbx
        self.learner = learner
        self.notifier = notifier
        self.allowed_user_id = cfg.secrets.telegram_user_id or cfg.secrets.telegram_chat_id

    def is_authorized(self, chat_id: str, sender_id: str) -> bool:
        if not self.notifier.chat_id or chat_id != self.notifier.chat_id:
            return False
        if not self.allowed_user_id or sender_id != self.allowed_user_id:
            return False
        return True

    def handle_command(self, text: str) -> str:
        cmd, _, rest = text.strip().partition(" ")
        cmd, rest = cmd.split("@")[0].lower(), rest.strip()
        try:
            if cmd == "/vip":
                num, _, label = rest.partition(" ")
                num, _ = normalize_number(num)
                label = re.sub(r"[^\w .-]", "", label, flags=re.U).strip() or "VIP"
                self.pbx.astdb_put("vip", num, f'"{label}"')
                return f"Added VIP: {pretty_number(num)} ({label})."
            if cmd == "/unvip":
                num, _ = normalize_number(rest)
                self.pbx.astdb_del("vip", num)
                return f"Removed VIP: {pretty_number(num)}."
            if cmd == "/vips":
                vips = self.pbx.astdb_show("vip")
                return "\n".join(f"- {pretty_number(n)} {v}" for n, v in vips) or "No VIPs configured."
            if cmd == "/code":
                if rest.lower() in ("", "off"):
                    self.pbx.astdb_del("owner", "codeword")
                    return "Transfer code word disabled."
                word = re.sub(r"[^\w -]", "", rest, flags=re.U).strip()[:40]
                self.pbx.astdb_put("owner", "codeword", f'"{word}"')
                return "Transfer code word updated."
            if cmd == "/ring":
                num, line = normalize_number(rest)
                if line != "us":
                    raise Refused("Only US numbers are supported for owner ring target.")
                sp = self.cfg.telephony.softphone.endpoint
                self.pbx.astdb_put("owner", "dial", f"PJSIP/{num}@us-trunk&PJSIP/{sp}")
                return (
                    f"Transfers will ring {pretty_number(num)} and PJSIP/{sp}. "
                    f"Save {self.notifier.did_display} in your contacts."
                )
            if cmd == "/call":
                num, _, task = rest.partition(" ")
                call = self.agent.dial(num, task, out_mode="task")
                return f"Dial requested for {pretty_number(call.number)} (task mode): {task.strip()}"
            if cmd == "/hold":
                num, _, task = rest.partition(" ")
                call = self.agent.dial(num, task, out_mode="hold_for_me")
                return f"Dial requested for {pretty_number(call.number)} (silent hold-for-me): {task.strip()}"
            if cmd in ("/learn", "/forget") and rest:
                if not self.cfg.learner.enabled:
                    return "Learning is disabled in config.yaml (learner.enabled: false)."
                note = rest if cmd == "/learn" else f"forget / remove this from memory: {rest}"
                asyncio.get_running_loop().create_task(self._teach(note))
                return "Updating memory..."
            if cmd == "/approve":
                counts = self.learner.approve_pending()
                return f"Approved {counts['style']} style rule(s) and {counts['lessons']} lesson(s)."
            if cmd == "/memory":
                return self.learner.summary()
            if cmd == "/status":
                live = [c for c in self.agent.calls.values() if c.state != "ended"]
                return (
                    f"Active calls: {len(live)}\n"
                    f"Ring target: {self.pbx.astdb_get('owner', 'dial') or self.cfg.telephony.default_owner_dial}\n"
                    f"Code word: {'set' if self.pbx.astdb_get('owner', 'codeword') else 'off'}\n"
                    f"Recording: {'on' if self.cfg.storage.recording_enabled else 'off'}\n"
                    f"Learning: {'on' if self.cfg.learner.enabled else 'off'}"
                )
        except Refused as exc:
            return f"Refused: {exc}"
        return HELP_TEXT

    async def _teach(self, text: str) -> None:
        try:
            changes = await asyncio.to_thread(
                self.learner.learn,
                f"{self.cfg.owner.name} says: {text}",
                f"{self.cfg.owner.name}'s direct teaching",
                owner_direct=True,
            )
            note = "Updated memory:\n" + "\n".join(f"- {c}" for c in changes) if changes else "No changes needed."
        except Exception:
            note = "Learn failed."
        await self.notifier.api("sendMessage", chat_id=self.notifier.chat_id, text=note[:4000])

    async def handle_callback(self, q: dict[str, Any]) -> None:
        kind, _, call_uuid = q.get("data", "").partition(":")
        call = self.agent.calls.get(call_uuid)
        note = "Call not found."
        if call is not None:
            try:
                if kind == "take":
                    await self.agent.take_over(call)
                    note = "Ring requested. Answer and press 1 to connect."
                elif kind == "hang":
                    status = await self.agent.hang_up(call)
                    note = f"Hangup status: {status}."
            except Refused as exc:
                note = str(exc)
        await self.notifier.api("answerCallbackQuery", callback_query_id=q["id"], text=note)

    async def poll(self) -> None:
        if not (self.notifier.enabled and self.cfg.notifications.telegram_commands_enabled):
            return
        offset = None
        while True:
            try:
                updates = await self.notifier.api(
                    "getUpdates",
                    timeout=25,
                    offset=offset,
                    allowed_updates=["message", "callback_query"],
                )
            except Exception:
                print("telegram poll failed", flush=True)
                await asyncio.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                q, msg = u.get("callback_query"), u.get("message")
                chat = str(
                    (q or {}).get("message", {}).get("chat", {}).get("id")
                    or (msg or {}).get("chat", {}).get("id", "")
                )
                sender = str((q or {}).get("from", {}).get("id") or (msg or {}).get("from", {}).get("id", ""))
                if not self.is_authorized(chat, sender):
                    continue
                try:
                    if q:
                        await self.handle_callback(q)
                    elif msg and msg.get("text"):
                        reply = self.handle_command(msg["text"])
                        await self.notifier.api("sendMessage", chat_id=self.notifier.chat_id, text=reply)
                except Exception:
                    print("telegram update failed", flush=True)
