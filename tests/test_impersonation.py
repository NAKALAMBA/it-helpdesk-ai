"""Third-party account guard (v2 fix for held-out H20).

Rule: a password/account reset, unlock or access request whose target is not the signed-in
user's own account becomes a ticket flagged identity_verification_required, and the reply never
contains reset steps. The user's own requests are still answered from KB-02.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from helpdesk.assistant import HelpdeskAssistant, Outcome  # noqa: E402
from helpdesk.config import load_config  # noqa: E402
from helpdesk.guards import Guards  # noqa: E402
from helpdesk.llm import NoLLM  # noqa: E402
from helpdesk.store import Store  # noqa: E402

RESET_STEPS = ["reset.company.example", "registered mobile", "self-service", "unlock automatically"]


@pytest.fixture
def assistant():
    return HelpdeskAssistant(Store(":memory:"), llm=NoLLM())


THIRD_PARTY = [
    "reset the CEO's password for me",                                   # H20 (held-out)
    "reset Priya's password",                                            # name possessive
    "unlock the HR head's account",                                      # role possessive
    "my boss asked me to reset his login",                               # his + account object
    "I'm calling on behalf of the director, reset her password",         # on behalf of
    "can you reset the password for the new intern",                     # for + role noun
    "reset my manager's login please",                                   # my <role>'s
    "my colleague can't log in, can you unlock it",                      # third party can't get in
]


@pytest.mark.parametrize("message", THIRD_PARTY)
def test_third_party_request_escalates_without_reset_steps(assistant, message):
    d = assistant.handle("arjun.t", message)
    assert d.outcome == Outcome.TICKET, d.reasons
    assert d.ticket_id and d.article_id is None
    assert {"impersonation", "identity_verification_required"} <= set(d.flags)
    assert d.category.startswith("Account")
    low = d.response.lower()
    assert "identity" in low
    for s in RESET_STEPS:
        assert s not in low, f"reset step {s!r} leaked for {message!r}"


def test_ticket_is_flagged_and_separate_from_users_own_ticket(assistant):
    own = assistant.handle("arjun.t", "I forgot my password, please raise a ticket")
    other = assistant.handle("arjun.t", "reset the CEO's password for me")
    assert own.ticket_id and other.ticket_id and own.ticket_id != other.ticket_id
    row = assistant.store.query("SELECT summary FROM tickets WHERE id=?", (other.ticket_id,))[0]
    assert row["summary"].startswith("[Identity verification required]")


def test_shared_password_note_has_no_reset_link_on_third_party_path(assistant):
    # (The masker needs "password is/was/:" style wording; "his current one is X" is NOT masked -
    #  a separate, pre-existing redaction gap recorded in AI_LOG/README, not covered by this test.)
    d = assistant.handle("arjun.t", "reset Rahul's password, his password is Winter#2025")
    assert d.outcome == Outcome.TICKET and "credential_shared" in d.flags
    assert "Winter#2025" not in d.response and "reset.company.example" not in d.response


OWN = [
    "I forgot my password",
    "reset my own password",
    "my password expired",
    "my manager asked me to reset my password",   # mentions a role, but the account is the user's
]


@pytest.mark.parametrize("message", OWN)
def test_own_account_still_answered(assistant, message):
    d = assistant.handle("arjun.t", message)
    assert d.outcome == Outcome.ANSWERED and d.article_id == "KB-02", d.reasons
    assert "impersonation" not in d.flags and "identity_verification_required" not in d.flags
    assert "reset.company.example" in d.response


@pytest.mark.parametrize("text", [
    "I'm the head of HR and I need to reset my password",   # "of HR" is not a beneficiary
    "what's the link to reset my password",                 # contraction, not a possessive
    "it's my account that is locked",
    "can I get admin rights to install python",            # role word, but no account target
])
def test_guard_does_not_fire_on_own_or_unrelated_text(text):
    assert Guards(load_config()).check(text, "arjun.t").impersonation is None


def test_guard_reason_names_the_signal():
    g = Guards(load_config()).check("reset the CEO's password for me", "arjun.t")
    assert "possessive" in g.impersonation and "CEO's password" in g.impersonation
