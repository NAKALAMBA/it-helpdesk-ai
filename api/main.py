"""REST API over HelpdeskAssistant.

Run:  uvicorn api.main:app --port 8000      (docs at http://localhost:8000/docs)

Endpoints
  POST  /chat                    decision JSON; requires an Idempotency-Key header
  GET   /tickets                 list tickets (filters: user_id, status; limit/offset)
  GET   /tickets/{id}            one ticket
  PATCH /tickets/{id}/status     move a ticket along the allowed lifecycle
  GET   /health                  DB, LLM and retrieval status (never the API key)

Security notes
  - user_id is trusted from the caller. In production this service must sit behind a gateway
    that authenticates the employee (SSO) and sets user_id itself; there is no auth here.
  - Request bodies are never logged. Validation errors never echo the submitted input back,
    because a rejected message can still contain a password.
  - Only a SHA-256 of the request is kept for idempotency, never the raw message.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from helpdesk.assistant import HelpdeskAssistant, Outcome
from helpdesk.config import default_db_path
from helpdesk.llm import build_llm, llm_status
from helpdesk.store import Store
from helpdesk.tickets import STATUSES, InvalidTransition, TicketNotFound

API_VERSION = "2.0.0"
IDEMPOTENCY_TTL_HOURS = 24
MAX_MESSAGE_CHARS = 10_000  # hard cap; the pipeline also truncates to rules.yaml max_message_chars
_ID = r"^[A-Za-z0-9._@-]{1,64}$"
_IDEM_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# ------------------------------------------------------------------ logging with request IDs
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
log = logging.getLogger("helpdesk.api")


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def _configure_logging() -> None:
    """Attach one handler to the 'helpdesk' logger so pipeline logs carry the request ID too."""
    root = logging.getLogger("helpdesk")
    if any(getattr(h, "_helpdesk_api", False) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler._helpdesk_api = True  # type: ignore[attr-defined]
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [req=%(request_id)s] %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


# ------------------------------------------------------------------ models
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(..., pattern=_ID, description="Directory user ID (set by the auth gateway in production)")
    message: str = Field(..., max_length=MAX_MESSAGE_CHARS)
    session_id: str = Field(..., pattern=r"^[A-Za-z0-9._-]{1,128}$")


class ChatResponse(BaseModel):
    outcome: Literal[tuple(Outcome.ALL)]  # type: ignore[valid-type]
    category: str | None
    priority: str | None
    article_id: str | None
    ticket_id: str | None
    response: str
    flags: list[str]
    session_id: str
    conversation_id: int | None


class TicketNote(BaseModel):
    ts: str
    note: str


class Ticket(BaseModel):
    id: str
    user_id: str
    category: str
    priority: str
    summary: str
    status: str
    created_at: str
    notes: list[TicketNote]


class StatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal[STATUSES]  # type: ignore[valid-type]
    actor: str = Field("api", pattern=_ID, description="Who made the change (written to the audit log)")


class StatusChange(BaseModel):
    ticket: Ticket
    changed: bool
    previous_status: str


class Health(BaseModel):
    status: Literal["ok", "degraded"]   # degraded: DB down (503) or embedding retrieval fell back (200)
    version: str
    db: Literal["ok", "error"]
    llm: dict
    retrieval: dict | None              # {mode, requested, model, indexed_sentences, error}


class ErrorBody(BaseModel):
    detail: str | list
    request_id: str


def _ticket(row: dict) -> Ticket:
    return Ticket(**{k: row[k] for k in ("id", "user_id", "category", "priority", "summary", "status",
                                         "created_at")}, notes=json.loads(row.get("notes") or "[]"))


def _request_hash(req: ChatRequest) -> str:
    raw = json.dumps({"user_id": req.user_id, "message": req.message, "session_id": req.session_id},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


# ------------------------------------------------------------------ app factory
def create_app(assistant: HelpdeskAssistant | None = None) -> FastAPI:
    """Build the app. Tests pass an in-memory assistant; otherwise one is created lazily
    on the first request (so importing this module never touches the disk)."""
    _configure_logging()
    app = FastAPI(title="IT Helpdesk AI API", version=API_VERSION,
                  description="REST layer over the policy-driven helpdesk assistant.")
    state = {"assistant": assistant}
    init_lock = threading.Lock()
    # One pipeline run at a time: makes "idempotency lookup -> handle -> store response" atomic
    # and keeps duplicate-ticket detection race-free on a single SQLite file.
    chat_lock = threading.Lock()

    def get_assistant() -> HelpdeskAssistant:
        if state["assistant"] is None:
            with init_lock:
                if state["assistant"] is None:
                    state["assistant"] = HelpdeskAssistant(Store(default_db_path()), llm=build_llm())
        return state["assistant"]

    # -------------------------------------------------------------- middleware / errors
    @app.middleware("http")
    async def request_id_mw(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error %s %s", request.method, request.url.path)
            response = JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
        response.headers["X-Request-ID"] = rid
        # Method, path and status only: never the body, query string or headers.
        log.info("%s %s -> %s (%.1f ms)", request.method, request.url.path, response.status_code,
                 (time.perf_counter() - start) * 1000)
        request_id_var.reset(token)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        # Drop "input"/"ctx" so a rejected message (which may hold a secret) is never echoed.
        errors = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
                  for e in exc.errors()]
        return JSONResponse({"detail": errors, "request_id": request_id_var.get()}, status_code=422)

    @app.exception_handler(HTTPException)
    async def http_handler(request: Request, exc: HTTPException):
        return JSONResponse({"detail": exc.detail, "request_id": request_id_var.get()},
                            status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(sqlite3.Error)
    async def db_handler(request: Request, exc: sqlite3.Error):
        log.error("database error: %s", type(exc).__name__)
        return JSONResponse({"detail": "storage unavailable, please retry", "request_id": request_id_var.get()},
                            status_code=503, headers={"Retry-After": "5"})

    errors = {400: {"model": ErrorBody}, 404: {"model": ErrorBody}, 409: {"model": ErrorBody},
              422: {"model": ErrorBody}, 503: {"model": ErrorBody}}

    # -------------------------------------------------------------- routes
    @app.post("/chat", response_model=ChatResponse,
              responses={400: errors[400], 409: errors[409], 422: errors[422], 429: {"model": ChatResponse},
                         503: errors[503]})
    def chat(body: ChatRequest,
             idempotency_key: str | None = Header(None, alias="Idempotency-Key",
                                                  description="Unique per logical request; retries reuse it"),
             assistant: HelpdeskAssistant = Depends(get_assistant)):
        """Run one message through the decision pipeline.

        Retrying with the same Idempotency-Key and the same body returns the stored decision
        (header `Idempotent-Replayed: true`) without re-running the pipeline, so a retry can
        never raise a second ticket. Reusing a key with a different body is a 409.
        """
        if not idempotency_key:
            raise HTTPException(400, "Idempotency-Key header is required")
        if not _IDEM_KEY.match(idempotency_key):
            raise HTTPException(400, "Idempotency-Key must be 1-255 chars of letters, digits, '.', '_', ':' or '-'")
        req_hash = _request_hash(body)
        with chat_lock:
            stored = assistant.store.idempotent_get(body.user_id, idempotency_key, IDEMPOTENCY_TTL_HOURS)
            if stored:
                if stored["request_hash"] != req_hash:
                    raise HTTPException(409, "Idempotency-Key was already used with a different request body")
                log.info("idempotent replay user=%s", body.user_id)
                return JSONResponse(stored["response"], status_code=stored["status_code"],
                                    headers={"Idempotent-Replayed": "true"})
            d = assistant.handle(body.user_id, body.message)
            result = ChatResponse(outcome=d.outcome, category=d.category, priority=d.priority,
                                  article_id=d.article_id, ticket_id=d.ticket_id, response=d.response,
                                  flags=d.flags, session_id=body.session_id,
                                  conversation_id=d.conversation_id).model_dump()
            if d.outcome == Outcome.RATE_LIMITED:
                # Not stored: a retry with the same key after the window should be processed.
                return JSONResponse(result, status_code=429)
            assistant.store.idempotent_put(body.user_id, idempotency_key, req_hash, 200, result)
        log.info("chat user=%s session=%s outcome=%s ticket=%s", body.user_id, body.session_id, d.outcome,
                 d.ticket_id)
        return JSONResponse(result, headers={"Idempotent-Replayed": "false"})

    @app.get("/tickets", response_model=list[Ticket], responses={422: errors[422], 503: errors[503]})
    def list_tickets(user_id: str | None = Query(None, pattern=_ID),
                     status: Literal[STATUSES] | None = Query(None),  # type: ignore[valid-type]
                     limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                     assistant: HelpdeskAssistant = Depends(get_assistant)):
        rows = assistant.ticket_service.all()
        if user_id:
            rows = [r for r in rows if r["user_id"] == user_id]
        if status:
            rows = [r for r in rows if r["status"] == status]
        return [_ticket(r) for r in rows[offset:offset + limit]]

    @app.get("/tickets/{ticket_id}", response_model=Ticket, responses={404: errors[404], 503: errors[503]})
    def get_ticket(ticket_id: str = Path(..., pattern=r"^[A-Za-z0-9-]{1,32}$"),
                   assistant: HelpdeskAssistant = Depends(get_assistant)):
        row = assistant.ticket_service.get(ticket_id)
        if row is None:
            raise HTTPException(404, f"ticket {ticket_id} not found")
        return _ticket(row)

    @app.patch("/tickets/{ticket_id}/status", response_model=StatusChange,
               responses={404: errors[404], 409: errors[409], 422: errors[422], 503: errors[503]})
    def update_status(body: StatusUpdate, ticket_id: str = Path(..., pattern=r"^[A-Za-z0-9-]{1,32}$"),
                      assistant: HelpdeskAssistant = Depends(get_assistant)):
        """Move a ticket along the lifecycle (see helpdesk.tickets.TRANSITIONS):

        Open -> In Progress | Resolved | Closed; In Progress -> Open | Resolved;
        Resolved -> Closed | Open (reopen); Closed is terminal.
        Setting the current status again is a no-op (200, changed=false), so retries are safe.
        """
        current = assistant.ticket_service.get(ticket_id)
        if current is None:
            raise HTTPException(404, f"ticket {ticket_id} not found")
        try:
            row, changed = assistant.ticket_service.set_status(ticket_id, body.status, body.actor)
        except TicketNotFound:
            raise HTTPException(404, f"ticket {ticket_id} not found") from None
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from None
        if changed:
            log.info("ticket %s status %s -> %s by %s", ticket_id, current["status"], body.status, body.actor)
        return StatusChange(ticket=_ticket(row), changed=changed, previous_status=current["status"])

    @app.get("/health", response_model=Health, responses={503: {"model": Health}})
    def health():
        """Liveness + dependencies. LLM info comes from llm_status(), which whitelists non-secret fields.

        Retrieval is "hybrid", "keyword" (configured) or "keyword-fallback" (embedding model failed to
        load; the service still answers, keyword-only). Fallback reports status "degraded" with HTTP 200.
        """
        try:
            assistant = get_assistant()
            assistant.store.query("SELECT 1")
            db_ok = True
        except Exception as e:  # noqa: BLE001 - report, don't crash the health check
            log.error("health: database check failed (%s)", type(e).__name__)
            assistant, db_ok = state["assistant"], False
        llm = llm_status(assistant.llm) if assistant is not None else llm_status(None)
        retrieval = assistant.kb.status() if assistant is not None else None
        fell_back = bool(retrieval and retrieval["mode"] == "keyword-fallback")
        body = Health(status="ok" if db_ok and not fell_back else "degraded", version=API_VERSION,
                      db="ok" if db_ok else "error", llm=llm, retrieval=retrieval).model_dump()
        return JSONResponse(body, status_code=200 if db_ok else 503)

    return app


app = create_app()
