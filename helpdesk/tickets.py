"""Mock ticket system + a safe client.

Mock server: create_ticket(user, category, priority, summary, idempotency_key)
  - Idempotent: the same key always returns the same ticket (no duplicates on retry).
  - Fault injection: `fail_after_create` makes the next N calls create the ticket and
    THEN raise TicketTimeout - exactly the "did I get a ticket or not?" case.

Client (TicketClient.raise_ticket):
  1. Duplicate check - an open ticket for the same user + category is reused, not duplicated.
  2. Create with a deterministic idempotency key; on timeout retry with the SAME key.
  3. If all attempts time out, look the ticket up by key before reporting failure.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .store import Store, now_iso


class TicketTimeout(Exception):
    pass


class TicketNotFound(LookupError):
    pass


class InvalidTransition(ValueError):
    pass


# Ticket lifecycle. "Open" and "In Progress" count as active for duplicate detection.
STATUSES = ("Open", "In Progress", "Resolved", "Closed")
ACTIVE_STATUSES = ("Open", "In Progress")
TRANSITIONS: dict[str, set[str]] = {
    "Open": {"In Progress", "Resolved", "Closed"},
    "In Progress": {"Open", "Resolved"},
    "Resolved": {"Closed", "Open"},   # Open = reopen
    "Closed": set(),                  # terminal
}


class TicketService:
    """Stand-in for a real ITSM API (ServiceNow / Jira SM)."""

    def __init__(self, store: Store):
        self.store = store
        self.fail_after_create = 0  # fault injection counter

    def seed(self, open_tickets: list[dict]) -> None:
        for t in open_tickets:
            if self.store.query("SELECT 1 FROM tickets WHERE id=?", (t["id"],)):
                continue
            created = (datetime.now(timezone.utc) - timedelta(days=t.get("days_ago", 0))).isoformat(timespec="seconds")
            self.store._exec(
                "INSERT INTO tickets (id, user_id, category, priority, summary, status, idempotency_key, created_at) "
                "VALUES (?,?,?,?,?,'Open',?,?)",
                (t["id"], t["user"], t["category"], t["priority"], t["summary"], f"seed-{t['id']}", created))

    def _next_id(self) -> str:
        rows = self.store.query("SELECT id FROM tickets WHERE id LIKE 'INC-%'")
        n = max([int(r["id"].split("-")[1]) for r in rows] + [1042])
        return f"INC-{n + 1}"

    def create_ticket(self, user: str, category: str, priority: str, summary: str,
                      idempotency_key: str) -> str:
        existing = self.store.query("SELECT id FROM tickets WHERE idempotency_key=?", (idempotency_key,))
        if existing:
            return existing[0]["id"]
        tid = self._next_id()
        self.store._exec(
            "INSERT INTO tickets (id, user_id, category, priority, summary, idempotency_key, created_at) "
            "VALUES (?,?,?,?,?,?,?)", (tid, user, category, priority, summary[:500], idempotency_key, now_iso()))
        if self.fail_after_create > 0:
            self.fail_after_create -= 1
            raise TicketTimeout("ticket API timed out after create")
        return tid

    def find_by_key(self, idempotency_key: str) -> str | None:
        rows = self.store.query("SELECT id FROM tickets WHERE idempotency_key=?", (idempotency_key,))
        return rows[0]["id"] if rows else None

    def open_ticket_for(self, user: str, category: str) -> dict | None:
        rows = self.store.query("SELECT * FROM tickets WHERE user_id=? AND category=? AND status IN (?,?) "
                                "ORDER BY created_at DESC", (user, category, *ACTIVE_STATUSES))
        return rows[0] if rows else None

    def add_note(self, ticket_id: str, note: str) -> None:
        row = self.store.query("SELECT notes FROM tickets WHERE id=?", (ticket_id,))
        notes = json.loads(row[0]["notes"]) if row else []
        notes.append({"ts": now_iso(), "note": note[:500]})
        self.store._exec("UPDATE tickets SET notes=? WHERE id=?", (json.dumps(notes), ticket_id))

    def all(self) -> list[dict]:
        return self.store.query("SELECT * FROM tickets ORDER BY created_at DESC")

    def get(self, ticket_id: str) -> dict | None:
        rows = self.store.query("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        return rows[0] if rows else None

    def set_status(self, ticket_id: str, new_status: str, actor: str) -> tuple[dict, bool]:
        """Move a ticket along TRANSITIONS. Returns (ticket, changed).

        Setting the current status again is a no-op (safe to retry). Raises TicketNotFound
        or InvalidTransition; every real change is written to the audit log.
        """
        if new_status not in STATUSES:
            raise InvalidTransition(f"unknown status {new_status!r}; expected one of {list(STATUSES)}")
        ticket = self.get(ticket_id)
        if ticket is None:
            raise TicketNotFound(ticket_id)
        old = ticket["status"]
        if new_status == old:
            return ticket, False
        if new_status not in TRANSITIONS.get(old, set()):
            raise InvalidTransition(f"cannot move {ticket_id} from {old!r} to {new_status!r}; allowed: "
                                    f"{sorted(TRANSITIONS.get(old, set())) or 'none (terminal)'}")
        self.store._exec("UPDATE tickets SET status=? WHERE id=? AND status=?", (new_status, ticket_id, old))
        self.store.audit(actor, "ticket_status", {"ticket": ticket_id, "old": old, "new": new_status})
        return self.get(ticket_id), True


@dataclass
class TicketResult:
    status: str            # created | existing | failed
    ticket_id: str | None
    attempts: int = 0
    detail: str = ""


def idempotency_key(user: str, category: str, summary: str) -> str:
    """Same user + category + message on the same day -> same key (dedupes double-submits)."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    raw = f"{user}|{category}|{' '.join(summary.lower().split())}|{day}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class TicketClient:
    def __init__(self, service: TicketService, max_attempts: int = 3, backoff_seconds: float = 0.2):
        self.service = service
        self.max_attempts = max_attempts
        self.backoff = backoff_seconds

    def raise_ticket(self, user: str, category: str, priority: str, summary: str,
                     dedupe: bool = True) -> TicketResult:
        existing = self.service.open_ticket_for(user, category) if dedupe else None
        if existing:
            self.service.add_note(existing["id"], f"User followed up via assistant: {summary}")
            return TicketResult("existing", existing["id"], 0,
                                f"open ticket {existing['id']} already exists for this user and category")

        key = idempotency_key(user, category, summary)
        for attempt in range(1, self.max_attempts + 1):
            try:
                tid = self.service.create_ticket(user, category, priority, summary, key)
                detail = "created" if attempt == 1 else f"created; confirmed on retry {attempt} (same idempotency key)"
                return TicketResult("created", tid, attempt, detail)
            except TicketTimeout:
                time.sleep(self.backoff * attempt)
        tid = self.service.find_by_key(key)
        if tid:
            return TicketResult("created", tid, self.max_attempts, "API kept timing out; ticket confirmed by key lookup")
        return TicketResult("failed", None, self.max_attempts, "ticket system unavailable")
