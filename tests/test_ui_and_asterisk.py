"""Tests for UI security (Secure cookie, no-store, record-ID audio, O_NOFOLLOW symlink block),
Asterisk PBX-deterministic disclosure/recording & AMI perms, and Telegram sender auth."""

from __future__ import annotations

import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from phone_assistant.asterisk_config import (
    render_extensions_conf,
    render_manager_conf,
    render_pjsip_conf,
    render_pjsip_trunks_conf,
)
from phone_assistant.bot import TelegramCommandHandler, TelegramNotifier
from phone_assistant.config import load_config
from phone_assistant.records import SQLiteRecordsStore
from phone_assistant.ui import PhoneUIApp, has_recording_file, make_ui_handler, read_recording_bytes


def _make_cfg(
    tmp_path: Path,
    *,
    recording_enabled: bool = False,
    password: str = "real-pw-123",
    token: str = "real-tok-456",
):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
owner:
  name: "Jordan Lee"
telephony:
  us_did: "+15550109999"
  softphone:
    endpoint: "softphone"
    username: "softphone"
ui:
  public_url: "https://phone.example.com"
storage:
  recording_enabled: {str(recording_enabled).lower()}
  spool_dir: "{tmp_path / 'spool'}"
  prompts_dir: ""
""",
        encoding="utf-8",
    )
    return load_config(
        cfg_file,
        env={
            "UI_PASSWORD": password,
            "UI_TOKEN": token,
            "AMI_SECRET": "real-ami-secret-xyz",
            "SOFTPHONE_PASSWORD": "real-sp-secret-xyz",
            "TELEGRAM_BOT_TOKEN": "123456:real-bot-token",
            "TELEGRAM_CHAT_ID": "10001",
            "TELEGRAM_USER_ID": "20002",
        },
    )


def test_ui_security_headers_secure_cookie_and_record_id_audio(tmp_path: Path):
    cfg = _make_cfg(tmp_path, password="my-real-ui-password", token="my-real-ui-token")
    store = SQLiteRecordsStore(tmp_path / "calls.db")
    ai_dir = Path(cfg.storage.spool_dir) / "ai"
    ai_dir.mkdir(parents=True)
    wav = ai_dir / "20261219-120000-u1.wav"
    wav.write_bytes(b"RIFF....WAVE")
    cid = store.save_call({"transcript": "hi", "recording_path": wav.name})["id"]

    app = PhoneUIApp(cfg, store)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_ui_handler(app))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    try:
        data = urllib.parse.urlencode({"credential": "my-real-ui-password"}).encode()
        try:
            opener.open(urllib.request.Request(f"{base}/login", data=data, method="POST"))
            raise AssertionError("expected 302")
        except urllib.error.HTTPError as exc:
            assert exc.code == 302
            cookie = exc.headers["Set-Cookie"]
            assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie
            session_kv = cookie.split(";", 1)[0]

        try:
            opener.open(
                urllib.request.Request(
                    f"{base}/api/dial", data=b"{}", method="POST", headers={"Cookie": session_kv}
                )
            )
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        req = urllib.request.Request(f"{base}/call/{cid}/audio", headers={"Authorization": "Bearer my-real-ui-token"})
        with opener.open(req) as r:
            assert r.status == 200
            assert r.headers["Cache-Control"] == "no-store"
            assert r.read() == b"RIFF....WAVE"
    finally:
        srv.shutdown()


def test_single_descriptor_recording_read_blocks_traversal_and_symlinks(tmp_path: Path):
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir(parents=True)
    f = ai_dir / "20261219-120000-abc.wav"
    f.write_bytes(b"wavdata")
    outside = tmp_path / "secret.wav"
    outside.write_bytes(b"secret")
    sym = ai_dir / "link.wav"
    sym.symlink_to(outside)

    assert has_recording_file(tmp_path, "20261219-120000-abc.wav") is True
    assert read_recording_bytes(tmp_path, "20261219-120000-abc.wav") == b"wavdata"
    assert has_recording_file(tmp_path, "link.wav") is False
    assert read_recording_bytes(tmp_path, "link.wav") is None
    assert read_recording_bytes(tmp_path, "../secret.wav") is None


def test_asterisk_pbx_deterministic_disclosure_recording_and_takeover_ringattempt(tmp_path: Path):
    # Recording OFF (default): NO Record(), NO MixMonitor(), AMI write=call only
    cfg_off = _make_cfg(tmp_path, recording_enabled=False)
    ext_off = render_extensions_conf(cfg_off)
    ext_off_code = "\n".join(line for line in ext_off.splitlines() if not line.lstrip().startswith(";"))
    mgr_off = "\n".join(line for line in render_manager_conf(cfg_off).splitlines() if not line.lstrip().startswith(";"))
    assert "Playback(custom/disclosure_norec)" in ext_off_code
    assert "Record(" not in ext_off_code
    assert "MixMonitor(" not in ext_off_code
    assert "write = call" in mgr_off
    assert "command" not in mgr_off and "system" not in mgr_off

    # Recording ON (opt-in): Playback(custom/disclosure_rec) strictly BEFORE MixMonitor(); AMI still write=call only!
    cfg_on = _make_cfg(tmp_path, recording_enabled=True)
    ext_on = render_extensions_conf(cfg_on)
    ext_on_code = "\n".join(line for line in ext_on.splitlines() if not line.lstrip().startswith(";"))
    mgr_on = "\n".join(line for line in render_manager_conf(cfg_on).splitlines() if not line.lstrip().startswith(";"))
    assert ext_on_code.index("Playback(custom/disclosure_rec)") < ext_on_code.index("MixMonitor(")
    assert ext_on_code.count("PLAYBACKSTATUS") >= 2  # checked in BOTH [ai] and [vm]
    assert "DB_DELETE(aiout/${AUID})" in ext_on_code.split("[ai-done]", 1)[1].split("[owner-ring]", 1)[0]
    assert "Playback(custom/greet_rec_" in ext_on_code
    assert "Record(" in ext_on_code
    assert "System(" not in ext_on_code and "FILE(" in ext_on_code
    assert "write = call" in mgr_on and "system" not in mgr_on

    # Owner takeover: [owner-pickup] uses immutable RING_ID AND checks refusal + ringattempt validity before redirect
    pickup_sec = ext_off_code.split("[owner-pickup]", 1)[1].split("[owner-join]", 1)[0]
    assert 'DB(aiout/${AUID})}" = "recording_declined"' in pickup_sec
    assert 'DB(ringattempt/${AUID})}" != "${RING_ID}"' in pickup_sec
    assert pickup_sec.index("recording_declined") < pickup_sec.index("ChannelRedirect(")
    assert pickup_sec.index("ringattempt/${AUID}") < pickup_sec.index("ChannelRedirect(")
    assert "DB(ringattempt/${AUID})" in ext_off_code.split("[owner-join]", 1)[1].split("[from-kr]", 1)[0]
    assert "Playback(vm-goodbye)" in ext_off_code.split("[owner-join]", 1)[1]

    # Per-leg emergency check in [owner-ring], [+] regex, scoped selfcall
    assert "[+]?1" in ext_off_code and r"\+?1" not in ext_off_code
    assert "SHIFT(REMAINING,&)" in ext_off_code
    assert "test/selfcall/${CLEAN_CID}" in ext_off_code
    assert render_pjsip_conf(cfg_off) and render_pjsip_trunks_conf(cfg_off)


def test_telegram_sender_id_authorization(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    notifier = TelegramNotifier(cfg)
    handler = TelegramCommandHandler(cfg, None, None, None, notifier)
    assert handler.is_authorized("10001", "20002") is True
    assert handler.is_authorized("10001", "99999") is False
    assert handler.is_authorized("99999", "20002") is False


def test_stage_release_git_archive_excludes_untracked_and_cleans_up_on_failure(tmp_path: Path):
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts.stage_release import stage_release

    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    # Untracked local secrets inside allowed dirs
    for rel in ("src/.env.local", "src/alt-sa.json", "src/x.key"):
        p = repo / rel
        p.write_text("SECRET\n", encoding="utf-8")
        p.chmod(0o600)

    dest = tmp_path / "staged"
    stage_release(repo, dest)
    assert (dest / "src" / "app.py").is_file()
    for rel in ("src/.env.local", "src/alt-sa.json", "src/x.key"):
        assert not (dest / rel).exists()

    # Failed validation (tracked forbidden file) leaves NO dest and NO temp dir behind
    (repo / "src" / "tracked.key").write_text("KEY\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "src/tracked.key"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "bad"], check=True)
    bad_dest = tmp_path / "staged-bad"
    try:
        stage_release(repo, bad_dest)
        raise AssertionError("expected stage_release to fail")
    except RuntimeError:
        pass
    assert not bad_dest.exists()
    assert not list(tmp_path.glob(".stage-tmp-*"))
