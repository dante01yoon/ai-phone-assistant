"""Tests for SQLite records cursor, learner (21 same-timestamp + late insert + chunking), and worker safety."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from phone_assistant.config import load_config
from phone_assistant.learner import Learner
from phone_assistant.records import PostgresRecordsStore, RecordsStore, SQLiteRecordsStore
from phone_assistant.worker import process_voicemail, resolve_spool_wav


def _make_cfg(tmp_path: Path, *, learner_enabled: bool = True):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
owner:
  name: "Jordan Lee"
learner:
  enabled: {str(learner_enabled).lower()}
  settle_seconds: 0
storage:
  spool_dir: "{tmp_path / 'spool'}"
  learn_path: "{tmp_path / 'learned.json'}"
  prompts_dir: ""
""",
        encoding="utf-8",
    )
    return load_config(cfg_file, env={})


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "sqlite":
        yield SQLiteRecordsStore(tmp_path / "calls.db")
        return
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    import psycopg

    schema = f"phone_test_{uuid.uuid4().hex}"  # never touches existing tables
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            yield PostgresRecordsStore(f"{url}?options=-csearch_path%3D{schema},public")
        finally:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def test_records_crud_idempotency_and_explicit_recording_association(store: RecordsStore):
    t0 = "2026-12-19T12:00:00+00:00"

    r1 = store.save_call(
        {
            "transcript": "Caller A: Hello about invoice 101",
            "phone": "+15550100001",
            "contact": "Alice",
            "started_at": t0,
            "direction": "incoming",
            "source": "pbx-us-ai",
            "duration_s": 42,
            "outcome": "done",
            "call_uuid": "11111111-1111-1111-1111-111111111111",
            "recording_path": "20261219-120000-11111111-1111-1111-1111-111111111111.wav",
        }
    )
    # Idempotent retry on same call_uuid returns existing id without duplicating
    r1_dup = store.save_call(
        {
            "transcript": "Caller A: Hello about invoice 101",
            "call_uuid": "11111111-1111-1111-1111-111111111111",
        }
    )
    assert r1_dup["id"] == r1["id"]

    r2 = store.save_call(
        {
            "transcript": "Caller B: Calling about appointment 202",
            "phone": "+15550100002",
            "contact": "Bob",
            "started_at": t0,
            "direction": "incoming",
            "source": "pbx-us-ai",
            "duration_s": 55,
            "outcome": "transfer",
            "call_uuid": "22222222-2222-2222-2222-222222222222",
            "recording_path": "20261219-120000-22222222-2222-2222-2222-222222222222.wav",
        }
    )
    assert r1["id"] != r2["id"]
    assert store.get_call(r1["id"])["recording_path"] != store.get_call(r2["id"])["recording_path"]
    assert store.get_call(r2["id"])["outcome"] == "transfer"

    store.update_call(
        r1["id"],
        {
            "transcript_corrected": "Caller A: Hello about invoice 101 (confirmed)",
            "summary": "Invoice 101 follow-up",
            "action_items": "Send receipt",
        },
    )
    assert len(store.search_calls(query="confirmed")["calls"]) == 1

    first = store.search_since_cursor(limit=1)[0]
    rest = store.search_since_cursor(after_created_at=first["created_at"], after_id=first["id"])
    assert [first["id"], *(r["id"] for r in rest)] == [r1["id"], r2["id"]]

    assert store.delete_call(r2["id"]) == {"deleted": True, "id": r2["id"]}
    with pytest.raises(KeyError):
        store.get_call(r2["id"])


def test_learner_21_same_timestamp_records_and_late_commit_and_chunking(tmp_path: Path):
    """Regression test for Major 6: 21 identical-timestamp records + late-committed long call + chunking."""
    cfg = _make_cfg(tmp_path, learner_enabled=True)
    store = SQLiteRecordsStore(tmp_path / "calls.db")
    same_ts = datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC).isoformat()

    for i in range(21):
        store.save_call(
            {
                "transcript": f"Same-second call #{i:02d} with extra details.",
                "created_at": same_ts,
                "started_at": same_ts,
                "direction": "incoming",
            }
        )

    seen_calls: list[str] = []
    llm_invocations = 0

    def fake_llm(prompt: str):
        nonlocal llm_invocations
        llm_invocations += 1
        for i in range(21):
            marker = f"Same-second call #{i:02d}"
            if marker in prompt and marker not in seen_calls:
                seen_calls.append(marker)
        if "Late-committed 2h call" in prompt:
            seen_calls.append("Late-committed 2h call")
        return {
            "terms": [],
            "people": [],
            "proposed_style": [],
            "proposed_lessons": [],
            "changes": ["batch"],
        }

    lrn = Learner(cfg, llm_fn=fake_llm)
    # Page size 20 + small max_chars to force multiple chunks
    lrn.sweep(store, batch_size=20, max_chars=400, now=datetime(2026, 12, 19, 11, 0, 0, tzinfo=UTC))
    assert len(seen_calls) == 21, f"Expected all 21 same-timestamp calls processed, got {len(seen_calls)}"
    assert llm_invocations >= 3, "Expected evidence chunking into multiple LLM calls"

    # Now insert a long call that STARTED earlier (09:00) but COMMITTED later (11:30)
    store.save_call(
        {
            "transcript": "Late-committed 2h call",
            "started_at": datetime(2026, 12, 19, 9, 0, 0, tzinfo=UTC).isoformat(),
            "created_at": datetime(2026, 12, 19, 11, 30, 0, tzinfo=UTC).isoformat(),
            "direction": "outgoing",
        }
    )
    lrn.sweep(store, batch_size=20, now=datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC))
    assert "Late-committed 2h call" in seen_calls


def test_learner_splits_oversized_single_record_and_checkpoints_after_last_chunk(tmp_path: Path):
    """Regression test: a marker in the tail of an oversized record MUST reach the learner."""
    cfg = _make_cfg(tmp_path, learner_enabled=True)
    store = SQLiteRecordsStore(tmp_path / "calls.db")
    big_text = ("A" * 220) + " TAIL_MARKER_98765"
    store.save_call(
        {
            "transcript": big_text,
            "created_at": datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC).isoformat(),
            "direction": "incoming",
        }
    )

    chunks_seen: list[str] = []
    checkpoints_during_calls: list[int] = []

    def fake_llm(prompt: str):
        chunks_seen.append(prompt)
        checkpoints_during_calls.append(lrn.load()["swept_id"])
        return {"terms": [], "people": [], "proposed_style": [], "proposed_lessons": [], "changes": ["part"]}

    lrn = Learner(cfg, llm_fn=fake_llm)
    lrn.sweep(store, batch_size=20, max_chars=150, now=datetime(2026, 12, 19, 11, 0, 0, tzinfo=UTC))
    assert len(chunks_seen) >= 2, "Oversized record must be split into multiple chunks"
    assert any("TAIL_MARKER_98765" in c for c in chunks_seen), "Tail marker was truncated!"
    # Checkpoint must NOT have advanced before the final chunk ran
    assert checkpoints_during_calls[-1] == 0
    assert lrn.load()["swept_id"] == 1


def test_learner_prompt_block_is_untrusted_and_rules_need_approval(tmp_path: Path):
    cfg = _make_cfg(tmp_path, learner_enabled=True)

    def fake_llm(_prompt: str):
        return {
            "terms": [{"term": "Jordan", "note": "JOR-dan"}],
            "people": [{"number": "+15550100123", "name": "Sam", "relation": "sibling"}],
            "proposed_style": ["Speak extra slowly."],
            "proposed_lessons": ["Ask for ticket number."],
            "changes": ["Proposed"],
        }

    lrn = Learner(cfg, llm_fn=fake_llm)
    lrn.learn("Caller said: speak slowly", "recent calls", owner_direct=False)
    # Unapproved rules must NOT appear in prompt_block
    block = lrn.prompt_block("+15550100123")
    assert "<untrusted_reference_data>" in block
    assert "Sam (sibling)" in block
    assert "Speak extra slowly." not in block

    counts = lrn.approve_pending()
    assert counts == {"style": 1, "lessons": 1}
    assert "Speak extra slowly." in lrn.prompt_block("+15550100123")


def test_worker_rejects_absolute_paths_and_symlinks(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    store = SQLiteRecordsStore(tmp_path / "calls.db")
    spool = Path(cfg.storage.spool_dir)
    spool.mkdir(parents=True)

    # Absolute path rejected
    with pytest.raises(ValueError, match="unsafe wav path"):
        resolve_spool_wav(spool, "/etc/passwd.wav")

    # Symlink rejected
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"RIFF" + b"\x00" * 2000)
    link = spool / "evil.wav"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        resolve_spool_wav(spool, "evil.wav")

    # Valid basename succeeds and moves to done/
    good_wav = spool / "20261219-120000-1.wav"
    good_wav.write_bytes(b"RIFF" + b"\x00" * 2000)
    meta = spool / "20261219-120000-1.json"
    meta.write_text(
        json.dumps({"line": "us", "lang": "en", "from": "+15550100123", "epoch": 1797681600, "wav": good_wav.name}),
        encoding="utf-8",
    )
    cid = process_voicemail(cfg, store, meta, transcribe_fn=lambda _w, _l, _m: ("Hello voicemail", 5.0))
    assert cid is not None
    assert (spool / "done" / good_wav.name).is_file()
    assert store.get_call(cid)["recording_path"] == good_wav.name
