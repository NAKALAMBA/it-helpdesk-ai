"""SQLite persistence: conversations (masked only), tickets (mock system), overrides, audit trail."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    department      TEXT,
    message_masked  TEXT NOT NULL,
    response        TEXT NOT NULL,
    outcome         TEXT NOT NULL,
    category        TEXT,
    priority        TEXT,
    in_scope        INTEGER NOT NULL,
    article_id      TEXT,
    ticket_id       TEXT,
    confidence      REAL,
    flags           TEXT NOT NULL,   -- JSON list
    reasons         TEXT NOT NULL,   -- JSON list (decision trace)
    llm_used        INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tickets (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL,
    category         TEXT NOT NULL,
    priority         TEXT NOT NULL,
    summary          TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'Open',
    idempotency_key  TEXT UNIQUE,
    created_at       TEXT NOT NULL,
    notes            TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS overrides (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id  INTEGER NOT NULL REFERENCES conversations(id),
    ts               TEXT NOT NULL,
    reviewer         TEXT NOT NULL,
    field            TEXT NOT NULL,
    old_value        TEXT,
    new_value        TEXT,
    reason           TEXT NOT NULL
);
-- REST API idempotency: (user, Idempotency-Key) -> stored response. Only a hash of the
-- request is kept, never the raw message.
CREATE TABLE IF NOT EXISTS api_idempotency (
    user_id          TEXT NOT NULL,
    idem_key         TEXT NOT NULL,
    request_hash     TEXT NOT NULL,
    status_code      INTEGER NOT NULL,
    response         TEXT NOT NULL,   -- JSON
    created_at       TEXT NOT NULL,
    PRIMARY KEY (user_id, idem_key)
);
CREATE TABLE IF NOT EXISTS audit_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ts               TEXT NOT NULL,
    actor            TEXT NOT NULL,
    action           TEXT NOT NULL,
    conversation_id  INTEGER,
    details          TEXT NOT NULL
);
"""

OVERRIDABLE = {"category", "priority", "outcome"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------ helpers
    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------ audit
    def audit(self, actor: str, action: str, details: dict, conversation_id: int | None = None) -> None:
        self._exec("INSERT INTO audit_log (ts, actor, action, conversation_id, details) VALUES (?,?,?,?,?)",
                   (now_iso(), actor, action, conversation_id, json.dumps(details)))

    # ------------------------------------------------------------ conversations
    def save_conversation(self, rec: dict[str, Any]) -> int:
        cur = self._exec(
            """INSERT INTO conversations (ts, user_id, department, message_masked, response, outcome,
               category, priority, in_scope, article_id, ticket_id, confidence, flags, reasons, llm_used)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now_iso(), rec["user_id"], rec.get("department"), rec["message_masked"], rec["response"],
             rec["outcome"], rec.get("category"), rec.get("priority"), int(rec["in_scope"]),
             rec.get("article_id"), rec.get("ticket_id"), rec.get("confidence"),
             json.dumps(rec.get("flags", [])), json.dumps(rec.get("reasons", [])), int(rec.get("llm_used", False))),
        )
        return int(cur.lastrowid)

    def conversations(self) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM conversations ORDER BY id DESC")
        for r in rows:
            r["flags"] = json.loads(r["flags"])
            r["reasons"] = json.loads(r["reasons"])
            r["overrides"] = self.query("SELECT * FROM overrides WHERE conversation_id=? ORDER BY id", (r["id"],))
        return rows

    def count_recent(self, user_id: str, minutes: int = 60) -> int:
        since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        return self.query("SELECT COUNT(*) AS n FROM conversations WHERE user_id=? AND ts>=?",
                          (user_id, since))[0]["n"]

    def override(self, conversation_id: int, field: str, new_value: str, reason: str, reviewer: str) -> None:
        if field not in OVERRIDABLE:
            raise ValueError(f"field must be one of {sorted(OVERRIDABLE)}")
        if not reason or not reason.strip():
            raise ValueError("an override needs a reason")
        if not reviewer or not reviewer.strip():
            raise ValueError("an override needs a reviewer name")
        row = self.query(f"SELECT {field} FROM conversations WHERE id=?", (conversation_id,))
        if not row:
            raise ValueError("conversation not found")
        old = row[0][field]
        self._exec(f"UPDATE conversations SET {field}=? WHERE id=?", (new_value, conversation_id))
        self._exec("INSERT INTO overrides (conversation_id, ts, reviewer, field, old_value, new_value, reason) "
                   "VALUES (?,?,?,?,?,?,?)", (conversation_id, now_iso(), reviewer, field, old, new_value, reason))
        self.audit(reviewer, "override", {"field": field, "old": old, "new": new_value, "reason": reason},
                   conversation_id)

    # ------------------------------------------------------------ API idempotency
    def idempotent_get(self, user_id: str, key: str, ttl_hours: int = 24) -> dict[str, Any] | None:
        """Stored response for this user's key, or None. Expired entries are dropped."""
        since = (datetime.now(timezone.utc) - timedelta(hours=ttl_hours)).isoformat(timespec="seconds")
        self._exec("DELETE FROM api_idempotency WHERE created_at<?", (since,))
        rows = self.query("SELECT request_hash, status_code, response FROM api_idempotency "
                          "WHERE user_id=? AND idem_key=?", (user_id, key))
        if not rows:
            return None
        row = rows[0]
        row["response"] = json.loads(row["response"])
        return row

    def idempotent_put(self, user_id: str, key: str, request_hash: str, status_code: int,
                       response: dict[str, Any]) -> None:
        self._exec("INSERT OR REPLACE INTO api_idempotency (user_id, idem_key, request_hash, status_code, response, "
                   "created_at) VALUES (?,?,?,?,?,?)",
                   (user_id, key, request_hash, status_code, json.dumps(response), now_iso()))

    def audit_log(self, conversation_id: int | None = None) -> list[dict[str, Any]]:
        if conversation_id is None:
            return self.query("SELECT * FROM audit_log ORDER BY id DESC")
        return self.query("SELECT * FROM audit_log WHERE conversation_id=? ORDER BY id", (conversation_id,))
