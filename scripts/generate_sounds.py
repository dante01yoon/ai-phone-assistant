#!/usr/bin/env python3
"""Generate intelligible spoken 8 kHz mono PCM WAV prompts for Asterisk custom/ sounds.

Uses `espeak-ng` (Linux, `apt-get install espeak-ng sox`) or `say` (macOS) + `sox` when available
to synthesize spoken disclosures, owner-accept prompt, and voicemail greetings from config.yaml.
Pass `--allow-tone-fallback` ONLY for headless CI / automated Local-channel e2e where no TTS binary exists.
"""

from __future__ import annotations

import argparse
import math
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

from phone_assistant.config import load_config


def prompt_texts(owner_name: str) -> dict[str, str]:
    return {
        "disclosure_rec.wav": f"Hello, you have reached {owner_name}'s AI assistant. This call is being recorded.",
        "disclosure_norec.wav": f"Hello, you have reached {owner_name}'s AI assistant.",
        "owner_accept.wav": "Incoming transferred call from your AI assistant. Press 1 to connect.",
        "greet_en.wav": f"You have reached {owner_name}. No message recording is enabled on this line. Goodbye.",
        "greet_ko.wav": f"You have reached {owner_name}. No message recording is enabled on this line. Goodbye.",
        "greet_rec_en.wav": f"You have reached {owner_name}. This voicemail is being recorded. Please leave a message after the beep.",
        "greet_rec_ko.wav": f"You have reached {owner_name}. This voicemail is being recorded. Please leave a message after the beep.",
        "test_caller_en.wav": "Hi, this is a test caller asking to schedule a meeting tomorrow afternoon.",
        "test_callee_en1.wav": "Hello, thank you for calling test clinic. How can I help you today?",
        "test_callee_en4.wav": "Owner connected and speaking now.",
        "test_ivr_menu.wav": "Press 2 for a representative, or press 0 for the operator.",
        "test_ivr_hold.wav": "Please hold while we connect you to the next available representative.",
        "test_ivr_agent.wav": "Hello, this is a live representative speaking.",
    }


def _synthesize_spoken(text: str, out_wav: Path) -> bool:
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    sox = shutil.which("sox")
    say = shutil.which("say")
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.wav"
        if espeak:
            subprocess.run([espeak, "-w", str(raw), text], check=True)
        elif say:
            aiff = Path(td) / "raw.aiff"
            subprocess.run(["say", "-o", str(aiff), text], check=True)
            if sox:
                subprocess.run([sox, str(aiff), "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer", str(out_wav)], check=True)
                return True
            afconvert = shutil.which("afconvert")
            if afconvert:
                subprocess.run([afconvert, "-f", "WAVE", "-d", "LEI16@8000", "-c", "1", str(aiff), str(out_wav)], check=True)
                return True
            return False
        else:
            return False
        if sox:
            subprocess.run([sox, str(raw), "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer", str(out_wav)], check=True)
            return True
        shutil.copy2(raw, out_wav)
        return True


def _write_tone_wav(path: Path, duration_s: float = 0.5, freq_hz: float = 440.0, rate: int = 8000) -> None:
    n = int(rate * duration_s)
    frames = bytearray()
    for i in range(n):
        sample = int(6000 * math.sin(2.0 * math.pi * freq_hz * i / rate))
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))


def generate_all(
    out_dir: str | Path,
    owner_name: str = "the owner",
    *,
    allow_tone_fallback: bool = False,
) -> list[Path]:
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, text in prompt_texts(owner_name).items():
        p = dest / name
        if not _synthesize_spoken(text, p):
            if not allow_tone_fallback:
                raise RuntimeError(
                    "No speech synthesizer found (install `espeak-ng sox` on Ubuntu 24.04) "
                    "to generate intelligible disclosure and owner-accept prompts."
                )
            _write_tone_wav(p)
        p.chmod(0o644)
        written.append(p)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate spoken WAV prompts for Asterisk custom/ sounds")
    parser.add_argument("--config", default=None, help="Optional config.yaml (reads owner.name)")
    parser.add_argument("--out-dir", default="/usr/share/asterisk/sounds/custom")
    parser.add_argument("--allow-tone-fallback", action="store_true", help="Fallback to tones in headless CI only")
    args = parser.parse_args()
    owner_name = load_config(args.config).owner.name if args.config else "the owner"
    for p in generate_all(args.out_dir, owner_name, allow_tone_fallback=args.allow_tone_fallback):
        print("wrote", p)


if __name__ == "__main__":
    main()
