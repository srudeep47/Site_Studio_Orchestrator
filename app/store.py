from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator

_TERMINAL_STATES = {"approved", "rejected", "failed", "cancelled"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


class RunStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        connection = sqlite3.connect(self.database_path, timeout=15)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    base_revision TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS idempotency (
                    project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    PRIMARY KEY (project_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    sequence INTEGER NOT NULL,
                    stage TEXT NOT NULL,
                    state TEXT NOT NULL,
                    message TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, sequence)
                );
                """
            )

    def create_run(
        self,
        run_id: str,
        project_id: str,
        base_revision: str,
        request: dict[str, Any],
        initial_state: dict[str, Any],
        idempotency_key: str,
    ) -> tuple[str, bool]:
        request_json = encode_json(request)
        request_hash = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT request_hash, run_id FROM idempotency "
                "WHERE project_id=? AND idempotency_key=?",
                (project_id, idempotency_key),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ValueError("Idempotency key was already used with a different request")
                return str(existing["run_id"]), True

            now = utc_now()
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    project_id,
                    base_revision,
                    "queued",
                    request_json,
                    encode_json(initial_state),
                    now,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO idempotency VALUES (?, ?, ?, ?)",
                (project_id, idempotency_key, request_hash, run_id),
            )
            connection.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    1,
                    "supervisor",
                    "queued",
                    "Generation request accepted.",
                    now,
                    "{}",
                ),
            )
        return run_id, False

    def update_run(self, run_id: str, status: str, state: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE runs SET status=?, state_json=?, updated_at=? WHERE run_id=?",
                (status, encode_json(state), utc_now(), run_id),
            )

    def append_event(
        self,
        run_id: str,
        stage: str,
        state: str,
        message: str,
        metadata: dict[str, str | int | bool] | None = None,
    ) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence "
                "FROM events WHERE run_id=?",
                (run_id,),
            ).fetchone()
            connection.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    row["next_sequence"],
                    stage,
                    state,
                    message[:500],
                    now,
                    encode_json(metadata or {}),
                ),
            )
            if state not in _TERMINAL_STATES:
                connection.execute(
                    "UPDATE runs SET status=?, updated_at=? WHERE run_id=?",
                    (state, now, run_id),
                )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "project_id": row["project_id"],
            "base_revision": row["base_revision"],
            "status": row["status"],
            "request": json.loads(row["request_json"]),
            "state": json.loads(row["state_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT run_id, status, created_at, state_json FROM runs "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "status": row["status"],
                "created_at": row["created_at"],
                "state": json.loads(row["state_json"]),
            }
            for row in rows
        ]

    def get_events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM events WHERE run_id=? AND sequence>? ORDER BY sequence",
                (run_id, after),
            ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "sequence": row["sequence"],
                "stage": row["stage"],
                "state": row["state"],
                "message": row["message"],
                "timestamp": row["timestamp"],
                "metadata": json.loads(row["metadata_json"]),
            }
            for row in rows
        ]

    def recoverable_runs(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT run_id, state_json, status FROM runs "
                "WHERE status IN ('queued', 'planning', 'generating', 'verifying', "
                "'repairing', 'quality_review')"
            ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "state": json.loads(row["state_json"]),
                "status": row["status"],
            }
            for row in rows
        ]
