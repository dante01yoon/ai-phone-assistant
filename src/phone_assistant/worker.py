"""Voicemail STT worker and recording retention cleanup.

Security & reliability:
- Never trusts absolute paths or symlinks from spool metadata; requires a plain .wav basename
  resolved strictly beneath spool_dir.
- Retry-safe ordering: saves record (idempotent on call_uuid) BEFORE moving files to done/.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import AppConfig, load_config
from .records import RecordsStore, build_records_store

_model: Any = None


def load16k_from_fd(wav_fd: int) -> Any:
    """Decode WAV directly from an already-validated file descriptor (zero reopen TOCTOU)."""
    import numpy as np

    os.lseek(wav_fd, 0, os.SEEK_SET)
    raw = subprocess.run(
        ["sox", "-t", "wav", "-", "-t", "raw", "-r", "16000", "-c", "1", "-e", "float", "-b", "32", "-"],
        stdin=wav_fd,
        check=True,
        capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32)


def transcribe(wav_fd: int, lang: str | None, model_name: str) -> tuple[str, float]:
    global _model
    audio = load16k_from_fd(wav_fd)
    if model_name.startswith("whisper-"):
        if _model is None:
            from faster_whisper import WhisperModel

            _model = WhisperModel(model_name[8:], device="cpu", compute_type="int8")
        segments, _ = _model.transcribe(audio, language=lang or None, vad_filter=True, beam_size=5)
        text = " ".join(s.text.strip() for s in segments)
    else:
        if _model is None:
            from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

            _model = (
                AutoProcessor.from_pretrained("CohereLabs/" + model_name),
                AutoModelForSpeechSeq2Seq.from_pretrained("CohereLabs/" + model_name),
            )
        proc, m = _model
        inp = proc.apply_transcription_request(audio, language=lang or None).to(m.device, dtype=m.dtype)
        text = proc.decode(
            m.generate(**inp), skip_special_tokens=True, audio_chunk_index=inp["audio_chunk_index"]
        )[0]
    return text.strip(), len(audio) / 16000


def _validate_regular_file(path: Path) -> int:
    """Open path with O_NOFOLLOW, verify regular file via fstat, and return its byte size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {path}")
        return st.st_size
    finally:
        os.close(fd)


def resolve_spool_wav(spool_dir: Path, raw_wav: str) -> Path:
    """Validate that metadata wav is a plain regular filename inside spool_dir (no absolute paths, no symlinks)."""
    if not raw_wav or "/" in raw_wav or "\\" in raw_wav or not re.fullmatch(r"[0-9A-Za-z._-]+\.wav", raw_wav):
        raise ValueError(f"Rejected unsafe wav path in spool metadata: {raw_wav!r}")
    candidate = spool_dir / raw_wav
    if candidate.is_symlink():
        raise ValueError(f"Rejected symlink wav in spool: {raw_wav!r}")
    resolved_spool = spool_dir.resolve()
    resolved_wav = candidate.resolve()
    if not resolved_wav.is_relative_to(resolved_spool):
        raise ValueError(f"WAV escapes spool_dir: {raw_wav!r}")
    if candidate.exists():
        _validate_regular_file(candidate)
    return candidate


def process_voicemail(
    cfg: AppConfig,
    store: RecordsStore,
    meta_path: Path,
    *,
    transcribe_fn: Any = None,
) -> int | None:
    """Process one dialplan-written voicemail JSON+WAV pair using dir-fd-pinned O_NOFOLLOW I/O."""
    spool = Path(cfg.storage.spool_dir)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    if meta_path.parent.resolve() != spool.resolve():
        raise ValueError(f"Rejected metadata outside spool_dir: {meta_path}")
    meta_name = meta_path.name
    done_dir = spool / "done"
    if done_dir.is_symlink():
        raise ValueError("Rejected symlink done/ directory in spool")
    done_dir.mkdir(parents=True, exist_ok=True)

    spool_fd = os.open(spool, dir_flags)
    done_fd = os.open("done", dir_flags, dir_fd=spool_fd)
    call_id: int | None = None
    try:
        # Read metadata JSON via dir-fd O_NOFOLLOW
        mfd = os.open(meta_name, file_flags, dir_fd=spool_fd)
        try:
            if not stat.S_ISREG(os.fstat(mfd).st_mode):
                raise ValueError(f"Not a regular file: {meta_name}")
            with os.fdopen(mfd, "r", encoding="utf-8") as mf:
                mfd = -1
                meta = json.loads(mf.read())
        finally:
            if mfd != -1:
                os.close(mfd)

        raw_wav = str(meta.get("wav", ""))
        resolve_spool_wav(spool, raw_wav)  # validates basename + non-symlink

        wav_fd: int | None = None
        try:
            wav_fd = os.open(raw_wav, file_flags, dir_fd=spool_fd)
            st = os.fstat(wav_fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Not a regular file: {raw_wav}")
            wav_size = st.st_size
        except FileNotFoundError:
            wav_size = 0

        try:
            if wav_size < 1000 or wav_fd is None:
                print("no recording for", meta_name, flush=True)
            else:
                fn = transcribe_fn or transcribe
                text, duration = fn(wav_fd, meta.get("lang"), cfg.stt.model)
                if duration < cfg.stt.min_seconds and not text:
                    print("skip empty", raw_wav, flush=True)
                else:
                    payload = {
                        "transcript": text or "(no speech)",
                        "phone": meta.get("to") or meta.get("from") or None,
                        "contact": meta.get("name") or None,
                        "started_at": datetime.fromtimestamp(meta["epoch"], UTC).isoformat(),
                        "direction": meta.get("direction", "voicemail"),
                        "source": f"pbx-{meta.get('line', '?')}",
                        "duration_s": round(duration),
                        "outcome": "done",
                        "call_uuid": meta.get("call_uuid") or f"vm-{meta_path.stem}",
                        "recording_path": raw_wav,
                    }
                    res = store.save_call(payload)
                    call_id = res["id"]
                    print(f"saved voicemail call {call_id} ({duration:.0f}s)", flush=True)
        finally:
            if wav_fd is not None:
                os.close(wav_fd)

        if wav_size >= 1000:
            os.rename(raw_wav, raw_wav, src_dir_fd=spool_fd, dst_dir_fd=done_fd)
        os.rename(meta_name, meta_name, src_dir_fd=spool_fd, dst_dir_fd=done_fd)
        return call_id
    finally:
        os.close(done_fd)
        os.close(spool_fd)


def prune_old_recordings(spool_dir: str | Path, retention_days: int, now: float | None = None) -> int:
    """Delete regular .wav and .json files older than retention_days in spool_dir/ai and spool_dir/done."""
    if retention_days <= 0:
        return 0
    cutoff = (now if now is not None else time.time()) - retention_days * 86400
    removed = 0
    for sub in ("ai", "done"):
        d = Path(spool_dir) / sub
        if not d.is_dir() or d.is_symlink():
            continue
        for p in d.iterdir():
            if p.is_symlink() or not p.is_file() or p.suffix not in (".wav", ".json"):
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def run_worker(cfg: AppConfig, *, once: bool = False) -> None:
    store = build_records_store(cfg)
    spool = Path(cfg.storage.spool_dir)
    spool.mkdir(parents=True, exist_ok=True)
    last_prune = 0.0
    while True:
        for meta_path in sorted(spool.glob("*.json")):
            try:
                process_voicemail(cfg, store, meta_path)
            except Exception as exc:
                print("worker failed on", meta_path.name, repr(exc), flush=True)
        now = time.time()
        if now - last_prune >= 3600:
            n = prune_old_recordings(spool, cfg.storage.recording_retention_days, now=now)
            if n:
                print(f"pruned {n} expired recording file(s)", flush=True)
            last_prune = now
        if once:
            return
        time.sleep(5)


def cli_main() -> None:
    cfg = load_config()
    run_worker(cfg, once="--once" in sys.argv)


if __name__ == "__main__":
    cli_main()
