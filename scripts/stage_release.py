#!/usr/bin/env python3
"""Stage a release from `git archive` (tracked files only) via a private 0700 temp directory.

Security properties:
- Exports ONLY tracked files from `git archive <ref>` for the explicit release paths;
  untracked local secrets (e.g. .env, src/.env.local, alt-sa.json, *.key) can NEVER be staged.
- Extracts into a private 0700 temporary directory and validates BEFORE publishing.
- Atomically moves the validated tree into the destination only after validation succeeds.
- On ANY error, deletes the private temporary directory and leaves no destination behind.
"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

RELEASE_PATHS = (
    "pyproject.toml",
    "README.md",
    "config.example.yaml",
    ".env.example",
    "Makefile",
    "src",
    "scripts",
    "deploy",
    "docs",
)

FORBIDDEN_NAMES = frozenset({
    ".env",
    "config.yaml",
    "gcp-sa.json",
    ".personal-denylist",
})


def verify_staged_tree(staged: str | Path) -> None:
    """Reject any secret-pattern or world-writable file inside a staged tree."""
    root = Path(staged)
    for item in root.rglob("*"):
        name = item.name
        low = name.lower()
        if (
            name in FORBIDDEN_NAMES
            or (".env" in low and name != ".env.example")
            or low.endswith((".pem", ".key", ".p12", ".pfx"))
            or ("sa.json" in low or "credentials.json" in low or "service-account" in low)
        ):
            raise RuntimeError(f"Forbidden secret/config file found in staged tree: {item}")
        if item.is_symlink():
            raise RuntimeError(f"Symlink not permitted in staged tree: {item}")
        if item.is_file():
            mode = stat.S_IMODE(item.stat().st_mode)
            if mode & 0o002:
                raise RuntimeError(f"World-writable file in staged tree: {item} ({oct(mode)})")


def _apply_final_modes(root: Path) -> None:
    root.chmod(0o755)
    for item in root.rglob("*"):
        rel = item.relative_to(root)
        if item.is_dir():
            item.chmod(0o755)
        elif item.is_file():
            is_exec = rel.parts[0] == "scripts" and item.suffix in (".sh", ".py")
            item.chmod(0o755 if is_exec else 0o644)


def stage_release(src_root: str | Path, dest_dir: str | Path, *, ref: str = "HEAD") -> Path:
    src = Path(src_root).resolve()
    dest = Path(dest_dir).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Determine which release paths actually exist in the target git ref
    ls = subprocess.run(
        ["git", "-C", str(src), "ls-tree", "--name-only", ref],
        check=True,
        capture_output=True,
        text=True,
    )
    tracked_top = set(ls.stdout.splitlines())
    paths = [p for p in RELEASE_PATHS if p in tracked_top]
    if not paths:
        raise RuntimeError(f"No release paths found in git ref {ref!r} of {src}")

    # Create a private 0700 temp dir on the same filesystem as dest for atomic rename
    tmp_dir = Path(tempfile.mkdtemp(prefix=".stage-tmp-", dir=str(dest.parent)))
    tmp_dir.chmod(0o700)
    try:
        arch = subprocess.run(
            ["git", "-C", str(src), "archive", "--format=tar", ref, "--", *paths],
            check=True,
            capture_output=True,
        )
        with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as tf:
            tf.extractall(tmp_dir, filter="data")

        # Validate inside the private 0700 dir BEFORE making anything readable or touching dest
        verify_staged_tree(tmp_dir)
        _apply_final_modes(tmp_dir)

        # Atomic publish (replace existing dest cleanly if present)
        if dest.exists():
            backup = Path(tempfile.mkdtemp(prefix=".stage-old-", dir=str(dest.parent)))
            backup.rmdir()
            os.rename(dest, backup)
            try:
                os.rename(tmp_dir, dest)
            except Exception:
                os.rename(backup, dest)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            os.rename(tmp_dir, dest)
        return dest
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage tracked release files from git archive without secrets")
    parser.add_argument("--src", default=".", help="Source git repository root")
    parser.add_argument("--dest", default="/opt/ai-phone-assistant/src-repo", help="Destination directory")
    parser.add_argument("--ref", default="HEAD", help="Git ref/commit to archive (default: HEAD)")
    args = parser.parse_args()
    out = stage_release(args.src, args.dest, ref=args.ref)
    print("staged release cleanly to", out)


if __name__ == "__main__":
    main()
