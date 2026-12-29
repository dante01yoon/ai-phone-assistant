"""Call records persistence: unified interface with SQLite default and optional PostgreSQL.

Supports durable (created_at, id) ingestion-order cursor queries so learner sweeps never skip
records with identical timestamps or late-committed long calls.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from .config import AppConfig

UPDATABLE_FIELDS = (
    "contact",
    "phone",
    "started_at",
    "direction",
    "source",
    "duration_s",
    "outcome",
    "summary",
    "action_items",
    "transcript_corrected",
    "call_uuid",
    "recording_path",
)

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    source TEXT,
    direction TEXT,
    phone TEXT,
    contact TEXT,
    duration_s INTEGER,
    outcome TEXT,
    transcript TEXT NOT NULL,
    summary TEXT,
    action_items TEXT,
    transcript_corrected TEXT,
    call_uuid TEXT UNIQUE,
    recording_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_started ON calls (COALESCE(started_at, created_at));
CREATE INDEX IF NOT EXISTS idx_calls_created_id ON calls (created_at, id);
CREATE INDEX IF NOT EXISTS idx_calls_uuid ON calls (call_uuid);
"""

POSTGRES_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE TABLE IF NOT EXISTS calls (
    id bigserial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    source text,
    direction text,
    phone text,
    contact text,
    duration_s int,
    outcome text,
    transcript text NOT NULL,
    summary text,
    action_items text,
    transcript_corrected text,
    call_uuid text UNIQUE,
    recording_path text
);
ALTER TABLE calls ADD COLUMN IF NOT EXISTS outcome text;
CREATE INDEX IF NOT EXISTS calls_transcript_trgm ON calls USING gin (transcript gin_trgm_ops);
CREATE INDEX IF NOT EXISTS calls_contact_trgm ON calls USING gin (contact gin_trgm_ops);
CREATE INDEX IF NOT EXISTS calls_started ON calls (coalesce(started_at, created_at));
CREATE INDEX IF NOT EXISTS calls_created_id ON calls (created_at, id);
CREATE INDEX IF NOT EXISTS calls_uuid_idx ON calls (call_uuid);
"""


class RecordsStore(Protocol):
    def init_schema(self) -> None: ...
    def save_call(self, data: dict[str, Any]) -> dict[str, Any]: ...
    def search_calls(
        self,
        *,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        order: str = "desc",
    ) -> dict[str, Any]: ...
    def search_since_cursor(
        self,
        *,
        after_created_at: str | None = None,
        after_id: int = 0,
        until_created_at: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...
    def get_call(self, call_id: int) -> dict[str, Any]: ...
    def get_call_by_uuid(self, call_uuid: str) -> dict[str, Any] | None: ...
    def update_call(self, call_id: int, fields: dict[str, Any]) -> dict[str, Any]: ...
    def delete_call(self, call_id: int) -> dict[str, Any]: ...


def _clean_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if v is not None:
            out[k] = v.isoformat() if isinstance(v, datetime) else v
    return out


def _normalize_iso_utc(ts: str | None) -> str | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


class SQLiteRecordsStore:
    """Zero-config local SQLite call records store (default)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SQLITE_SCHEMA)
            # Safe migration for existing SQLite files missing `outcome`
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(calls)").fetchall()}
            if "outcome" not in cols:
                conn.execute("ALTER TABLE calls ADD COLUMN outcome TEXT")

    def save_call(self, data: dict[str, Any]) -> dict[str, Any]:
        transcript = str(data.get("transcript", "")).strip()
        if not transcript:
            raise ValueError("transcript is required")
        created_iso = _normalize_iso_utc(data.get("created_at")) or datetime.now(UTC).isoformat()
        cols = ["created_at", "transcript"]
        vals: list[Any] = [created_iso, transcript]
        for k in UPDATABLE_FIELDS:
            v = data.get(k)
            if v not in (None, ""):
                cols.append(k)
                vals.append(_normalize_iso_utc(v) if k == "started_at" else v)
        placeholders = ",".join("?" for _ in cols)
        conflict_clause = " ON CONFLICT(call_uuid) DO NOTHING" if "call_uuid" in cols else ""
        with self._connect() as conn:
            cur = conn.execute(
                f"INSERT INTO calls ({','.join(cols)}) VALUES ({placeholders}){conflict_clause}", vals
            )
            if cur.rowcount == 0 and data.get("call_uuid"):
                row = conn.execute("SELECT id FROM calls WHERE call_uuid = ?", (str(data["call_uuid"]),)).fetchone()
                if row is not None:
                    return {"saved": True, "id": int(row["id"]), "existing": True}
            assert cur.lastrowid is not None  # set by every successful INSERT
            return {"saved": True, "id": cur.lastrowid}

    def search_calls(
        self,
        *,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        order: str = "desc",
    ) -> dict[str, Any]:
        where: list[str] = []
        args: list[Any] = []
        if query:
            like = f"%{query.lower()}%"
            where.append(
                "(lower(transcript) LIKE ? OR lower(COALESCE(transcript_corrected,'')) LIKE ? "
                "OR lower(COALESCE(summary,'')) LIKE ? OR lower(COALESCE(contact,'')) LIKE ?)"
            )
            args.extend([like, like, like, like])
        if since:
            where.append("COALESCE(started_at, created_at) >= ?")
            args.append(_normalize_iso_utc(since))
        if until:
            where.append("COALESCE(started_at, created_at) < ?")
            args.append(_normalize_iso_utc(until))
        direction = "ASC" if order.lower() == "asc" else "DESC"
        lim = max(1, min(int(limit or 10), 50))
        args.append(lim)
        sql = (
            "SELECT id, created_at, COALESCE(started_at, created_at) AS at, contact, phone, direction, source, "
            "outcome, summary, call_uuid, recording_path, substr(transcript, 1, 200) AS preview FROM calls"
            + (" WHERE " + " AND ".join(where) if where else "")
            + f" ORDER BY at {direction}, id {direction} LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return {"calls": [_clean_row(dict(r)) for r in rows]}

    def search_since_cursor(
        self,
        *,
        after_created_at: str | None = None,
        after_id: int = 0,
        until_created_at: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Ingestion-order ascending cursor query with stable (created_at, id) tie-breaker."""
        where: list[str] = []
        args: list[Any] = []
        if after_created_at:
            ts = _normalize_iso_utc(after_created_at)
            where.append("(created_at > ? OR (created_at = ? AND id > ?))")
            args.extend([ts, ts, int(after_id)])
        if until_created_at:
            where.append("created_at <= ?")
            args.append(_normalize_iso_utc(until_created_at))
        args.append(max(1, min(int(limit or 20), 100)))
        sql = (
            "SELECT * FROM calls"
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY created_at ASC, id ASC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [_clean_row(dict(r)) for r in rows]

    def get_call(self, call_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if not row:
            raise KeyError(f"no call {call_id}")
        return _clean_row(dict(row))

    def get_call_by_uuid(self, call_uuid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM calls WHERE call_uuid = ?", (call_uuid,)).fetchone()
        return _clean_row(dict(row)) if row else None

    def update_call(self, call_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        cols = [k for k in UPDATABLE_FIELDS if k in fields]
        if not cols:
            raise ValueError("nothing to change")
        vals = [_normalize_iso_utc(fields[k]) if k == "started_at" else fields[k] for k in cols]
        vals.append(call_id)
        set_clause = ",".join(f"{k} = ?" for k in cols)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE calls SET {set_clause} WHERE id = ?", vals)
            if cur.rowcount == 0:
                raise KeyError(f"no call {call_id}")
        return {"updated": True, "id": call_id}

    def delete_call(self, call_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM calls WHERE id = ?", (call_id,))
            if cur.rowcount == 0:
                raise KeyError(f"no call {call_id}")
        return {"deleted": True, "id": call_id}


class PostgresRecordsStore:
    """Optional PostgreSQL call records store (install with `pip install .[postgres]`)."""

    def __init__(self, database_url: str) -> None:
        if not database_url:
            raise ValueError("DATABASE_URL is required for postgres backend")
        self.database_url = database_url
        self.init_schema()

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.database_url, row_factory=dict_row, autocommit=True)

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(POSTGRES_SCHEMA)

    def save_call(self, data: dict[str, Any]) -> dict[str, Any]:
        transcript = str(data.get("transcript", "")).strip()
        if not transcript:
            raise ValueError("transcript is required")
        cols = ["transcript"] + [k for k in UPDATABLE_FIELDS if data.get(k) not in (None, "")]
        vals = [data[k] for k in cols]
        placeholders = ",".join(["%s"] * len(cols))
        conflict_clause = " ON CONFLICT (call_uuid) DO NOTHING" if "call_uuid" in cols else ""
        with self._connect() as conn:
            row = conn.execute(
                f"INSERT INTO calls ({','.join(cols)}) VALUES ({placeholders}){conflict_clause} RETURNING id", vals
            ).fetchone()
            if row is None and data.get("call_uuid"):
                row = conn.execute(
                    "SELECT id FROM calls WHERE call_uuid = %s", [str(data["call_uuid"])]
                ).fetchone()
                return {"saved": True, "id": int(row["id"]), "existing": True}
        return {"saved": True, "id": int(row["id"])}

    def search_calls(
        self,
        *,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10,
        order: str = "desc",
    ) -> dict[str, Any]:
        where: list[str] = []
        args: list[Any] = []
        if query:
            where.append(
                "(transcript ILIKE %s OR transcript_corrected ILIKE %s OR summary ILIKE %s OR contact ILIKE %s)"
            )
            args.extend([f"%{query}%"] * 4)
        if since:
            where.append("coalesce(started_at, created_at) >= %s")
            args.append(since)
        if until:
            where.append("coalesce(started_at, created_at) < %s")
            args.append(until)
        direction = "ASC" if order.lower() == "asc" else "DESC"
        args.append(max(1, min(int(limit or 10), 50)))
        sql = (
            "SELECT id, created_at, coalesce(started_at, created_at) AS at, contact, phone, direction, source, "
            "outcome, summary, call_uuid, recording_path, left(transcript, 200) AS preview FROM calls"
            + (" WHERE " + " AND ".join(where) if where else "")
            + f" ORDER BY at {direction}, id {direction} LIMIT %s"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return {"calls": [_clean_row(r) for r in rows]}

    def search_since_cursor(
        self,
        *,
        after_created_at: str | None = None,
        after_id: int = 0,
        until_created_at: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        args: list[Any] = []
        if after_created_at:
            where.append("(created_at > %s OR (created_at = %s AND id > %s))")
            args.extend([after_created_at, after_created_at, int(after_id)])
        if until_created_at:
            where.append("created_at <= %s")
            args.append(until_created_at)
        args.append(max(1, min(int(limit or 20), 100)))
        sql = (
            "SELECT * FROM calls"
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY created_at ASC, id ASC LIMIT %s"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [_clean_row(r) for r in rows]

    def get_call(self, call_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM calls WHERE id = %s", [call_id]).fetchone()
        if not row:
            raise KeyError(f"no call {call_id}")
        return _clean_row(row)

    def get_call_by_uuid(self, call_uuid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM calls WHERE call_uuid = %s", [call_uuid]).fetchone()
        return _clean_row(row) if row else None

    def update_call(self, call_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        cols = [k for k in UPDATABLE_FIELDS if k in fields]
        if not cols:
            raise ValueError("nothing to change")
        set_clause = ",".join(f"{k} = %s" for k in cols)
        with self._connect() as conn:
            rc = conn.execute(
                f"UPDATE calls SET {set_clause} WHERE id = %s",
                [fields[k] for k in cols] + [call_id],
            ).rowcount
        if not rc:
            raise KeyError(f"no call {call_id}")
        return {"updated": True, "id": call_id}

    def delete_call(self, call_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            rc = conn.execute("DELETE FROM calls WHERE id = %s", [call_id]).rowcount
        if not rc:
            raise KeyError(f"no call {call_id}")
        return {"deleted": True, "id": call_id}


def build_records_store(cfg: AppConfig) -> RecordsStore:
    """Create the configured RecordsStore (SQLite default, optional Postgres)."""
    if cfg.records.backend == "postgres":
        return PostgresRecordsStore(cfg.secrets.database_url or os.environ.get("DATABASE_URL", ""))
    return SQLiteRecordsStore(cfg.records.sqlite_path)
