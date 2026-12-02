"""REST API tests (FastAPI TestClient). Each test gets a fresh in-memory store, no LLM."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.main import create_app  # noqa: E402
from helpdesk.assistant import HelpdeskAssistant  # noqa: E402
from helpdesk.llm import NoLLM  # noqa: E402
from helpdesk.store import Store  # noqa: E402


@pytest.fixture
def assistant():
    return HelpdeskAssistant(Store(":memory:"), llm=NoLLM())


@pytest.fixture
def client(assistant):
    return TestClient(create_app(assistant))


def chat(client, message, user="divya.n", key="key-1", session="s-1", headers=None):
    h = {"Idempotency-Key": key} if key else {}
    h.update(headers or {})
    return client.post("/chat", json={"user_id": user, "message": message, "session_id": session}, headers=h)


def tickets_for(assistant, user):
    return assistant.store.query("SELECT id FROM tickets WHERE user_id=?", (user,))


# ------------------------------------------------------------------ happy paths
def test_chat_answered(client):
    r = chat(client, "My VPN keeps disconnecting every 10 minutes on my MacBook.", user="amit.s")
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "Answered"
    assert body["category"] == "Network > VPN" and body["article_id"] == "KB-01"
    assert body["ticket_id"] is None and body["session_id"] == "s-1"
    assert set(body) == {"outcome", "category", "priority", "article_id", "ticket_id", "response", "flags",
                         "session_id", "conversation_id"}
    assert r.headers["Idempotent-Replayed"] == "false"


def test_chat_raises_ticket_and_ticket_endpoints(client):
    r = chat(client, "I spilled coffee on my laptop and now the screen is flickering.")
    body = r.json()
    assert r.status_code == 200 and body["outcome"] == "Ticket raised" and body["priority"] == "High"
    tid = body["ticket_id"]
    t = client.get(f"/tickets/{tid}")
    assert t.status_code == 200 and t.json()["user_id"] == "divya.n" and t.json()["status"] == "Open"
    listed = client.get("/tickets", params={"user_id": "divya.n"}).json()
    assert [x["id"] for x in listed] == [tid]
    assert "idempotency_key" not in t.json()


def test_secret_masked_in_api_response(client):
    r = chat(client, "I'm locked out, my password is Winter#2025", user="neha.r")
    assert r.status_code == 200
    assert "Winter#2025" not in r.text
    assert "credential_shared" in r.json()["flags"]


# ------------------------------------------------------------------ idempotency
def test_duplicate_idempotency_key_replays_without_new_ticket(client, assistant):
    msg = "I spilled coffee on my laptop and now the screen is flickering."
    first = chat(client, msg, key="retry-abc")
    second = chat(client, msg, key="retry-abc")
    assert first.status_code == second.status_code == 200
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert len(tickets_for(assistant, "divya.n")) == 1
    # The pipeline did not run again: still exactly one conversation recorded.
    assert assistant.store.query("SELECT COUNT(*) AS n FROM conversations")[0]["n"] == 1


def test_replay_holds_even_for_no_dedupe_category(client, assistant):
    # "Other" tickets are never merged by the pipeline, so only the Idempotency-Key prevents a duplicate.
    msg = "My desk phone handset is broken, please raise a ticket."
    a = chat(client, msg, user="arjun.t", key="k-other")
    b = chat(client, msg, user="arjun.t", key="k-other")
    assert a.json()["ticket_id"] and a.json()["ticket_id"] == b.json()["ticket_id"]
    assert len(tickets_for(assistant, "arjun.t")) == 1


def test_idempotency_key_reused_with_different_body_is_409(client):
    assert chat(client, "My VPN keeps disconnecting.", user="amit.s", key="same").status_code == 200
    r = chat(client, "Teams mic is not working.", user="amit.s", key="same")
    assert r.status_code == 409
    assert "different request body" in r.json()["detail"]


def test_idempotency_keys_are_scoped_per_user(client):
    assert chat(client, "My VPN keeps disconnecting.", user="amit.s", key="shared").status_code == 200
    r = chat(client, "Teams mic is not working.", user="rahul.m", key="shared")
    assert r.status_code == 200 and r.headers["Idempotent-Replayed"] == "false"


def test_missing_idempotency_key_is_400(client):
    r = chat(client, "My VPN keeps disconnecting.", key=None)
    assert r.status_code == 400 and "Idempotency-Key" in r.json()["detail"]


def test_malformed_idempotency_key_is_400(client):
    assert chat(client, "VPN drops", key="bad key with spaces").status_code == 400


def test_rate_limited_is_429_and_not_cached(client, assistant):
    assistant.rate_limit = 0
    r = chat(client, "My VPN keeps disconnecting.", user="amit.s", key="rl")
    assert r.status_code == 429 and r.json()["outcome"] == "Rate limited"
    assistant.rate_limit = 100
    again = chat(client, "My VPN keeps disconnecting.", user="amit.s", key="rl")
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "false"


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize("payload", [
    {"message": "hi", "session_id": "s"},                                   # missing user_id
    {"user_id": "amit.s", "session_id": "s"},                               # missing message
    {"user_id": "amit.s", "message": "hi"},                                 # missing session_id
    {"user_id": "amit s; drop", "message": "hi", "session_id": "s"},        # bad user_id
    {"user_id": "amit.s", "message": "x" * 10_001, "session_id": "s"},      # too long
    {"user_id": "amit.s", "message": 123, "session_id": "s"},               # wrong type
    {"user_id": "amit.s", "message": "hi", "session_id": "s", "role": "admin"},  # unknown field
])
def test_chat_validation_errors_are_422(client, payload):
    r = client.post("/chat", json=payload, headers={"Idempotency-Key": "v"})
    assert r.status_code == 422
    assert r.json()["request_id"]


def test_validation_error_does_not_echo_secret(client):
    secret = "Hunter2-Secret!"
    r = client.post("/chat", json={"user_id": "bad id", "message": f"my password is {secret}", "session_id": "s"},
                    headers={"Idempotency-Key": "v"})
    assert r.status_code == 422
    assert secret not in r.text


def test_unknown_user_is_refused_not_crashed(client):
    r = chat(client, "VPN drops", user="ghost.user")
    assert r.status_code == 200 and r.json()["outcome"] == "Refused" and "unknown_user" in r.json()["flags"]


# ------------------------------------------------------------------ tickets
def test_unknown_ticket_is_404(client):
    r = client.get("/tickets/INC-9999")
    assert r.status_code == 404 and "INC-9999" in r.json()["detail"]
    assert client.patch("/tickets/INC-9999/status", json={"status": "Resolved"}).status_code == 404


def test_list_tickets_filters_and_validation(client):
    assert [t["id"] for t in client.get("/tickets", params={"status": "Open"}).json()] == ["INC-1042"]
    assert client.get("/tickets", params={"status": "Bogus"}).status_code == 422
    assert client.get("/tickets", params={"limit": 0}).status_code == 422


def test_status_allowed_transitions(client, assistant):
    r = client.patch("/tickets/INC-1042/status", json={"status": "In Progress", "actor": "lead.anita"})
    assert r.status_code == 200
    assert r.json()["changed"] is True and r.json()["previous_status"] == "Open"
    assert r.json()["ticket"]["status"] == "In Progress"
    assert client.patch("/tickets/INC-1042/status", json={"status": "Resolved"}).json()["ticket"]["status"] == "Resolved"
    assert client.patch("/tickets/INC-1042/status", json={"status": "Closed"}).status_code == 200
    audit = [a for a in assistant.store.audit_log() if a["action"] == "ticket_status"]
    assert len(audit) == 3 and any(a["actor"] == "lead.anita" for a in audit)


def test_status_same_value_is_noop(client):
    r = client.patch("/tickets/INC-1042/status", json={"status": "Open"})
    assert r.status_code == 200 and r.json()["changed"] is False


@pytest.mark.parametrize("path,target", [
    (["Closed"], "Open"),                  # closed is terminal
    (["In Progress"], "Closed"),           # must resolve first
    (["Resolved", "Closed"], "Resolved"),  # no way back from Closed
])
def test_status_disallowed_transitions_are_409(client, path, target):
    for s in path:
        assert client.patch("/tickets/INC-1042/status", json={"status": s}).status_code == 200
    r = client.patch("/tickets/INC-1042/status", json={"status": target})
    assert r.status_code == 409 and "cannot move" in r.json()["detail"]


def test_status_unknown_value_is_422(client):
    assert client.patch("/tickets/INC-1042/status", json={"status": "Deleted"}).status_code == 422


def test_in_progress_ticket_still_deduplicates(client):
    client.patch("/tickets/INC-1042/status", json={"status": "In Progress"})
    r = chat(client, "Outlook stopped syncing again, please raise a ticket.", user="rahul.m")
    assert r.json()["outcome"] == "Existing ticket updated" and r.json()["ticket_id"] == "INC-1042"


# ------------------------------------------------------------------ health / ops
class _LeakyLLM:
    """Stub that holds a fake key and an error message that echoes it."""
    provider = "anthropic"
    model = "claude-opus-5-5"
    available = False
    api_key = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKE"
    last_error = "HTTP 401 invalid x-api-key sk-ant-api03-FAKEFAKEFAKEFAKEFAKE"


def test_health_reports_llm_without_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", _LeakyLLM.api_key)
    c = TestClient(create_app(HelpdeskAssistant(Store(":memory:"), llm=_LeakyLLM())))
    r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["db"] == "ok"
    assert body["llm"]["provider"] == "anthropic" and body["llm"]["available"] is False
    assert "FAKEFAKE" not in r.text and "api_key" not in body["llm"]


def test_health_503_when_db_down(assistant, client):
    assistant.store.conn.close()
    r = client.get("/health")
    assert r.status_code == 503 and r.json()["db"] == "error"


def test_chat_503_when_db_down(assistant, client):
    assistant.store.conn.close()
    r = chat(client, "My VPN keeps disconnecting.", user="amit.s")
    assert r.status_code == 503 and r.headers["Retry-After"]


def test_request_id_generated_and_propagated(client):
    r = client.get("/health")
    assert len(r.headers["X-Request-ID"]) == 32
    r = client.get("/health", headers={"X-Request-ID": "trace-123"})
    assert r.headers["X-Request-ID"] == "trace-123"
    r = client.get("/health", headers={"X-Request-ID": "bad id\nwith newline"})
    assert r.headers["X-Request-ID"] != "bad id\nwith newline"


def test_request_id_in_logs_and_no_message_text(client, caplog):
    caplog.set_level("INFO", logger="helpdesk")
    chat(client, "my password is Zebra#4455 and VPN drops", user="amit.s", headers={"X-Request-ID": "rid-42"})
    tagged = [r for r in caplog.records if getattr(r, "request_id", None) == "rid-42"]
    names = {r.name for r in tagged}
    assert "helpdesk.api" in names and "helpdesk" in names  # access log AND pipeline log carry the ID
    assert any("POST /chat -> 200" in r.getMessage() for r in tagged)
    assert "Zebra#4455" not in caplog.text
