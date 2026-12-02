"""Password-shaped token masking (no cue word needed).

Any token of 8+ chars with >= 3 of {upper, lower, digit, symbol} is masked before anything is
stored or logged, except known-safe shapes (ticket IDs, KB IDs, usernames, asset tags, URLs,
product+version names).
"""
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from helpdesk.assistant import HelpdeskAssistant  # noqa: E402
from helpdesk.llm import NoLLM  # noqa: E402
from helpdesk.redact import redact  # noqa: E402
from helpdesk.store import Store  # noqa: E402


@pytest.fixture
def assistant():
    return HelpdeskAssistant(Store(":memory:"), llm=NoLLM())


def everything_stored(a: HelpdeskAssistant) -> str:
    q = a.store.query
    return json.dumps(q("SELECT * FROM tickets") + q("SELECT * FROM conversations") + q("SELECT * FROM audit_log"))


# (secret, message that raises a ticket so the secret would reach tickets/history/audit)
CASES = [
    ("Winter#2025", "My laptop is very slow, please raise a ticket. his current one is Winter#2025"),
    ("Summer2024!", "try Summer2024! for her account"),                # third-party -> identity ticket
    ("Pa55word#1", "Outlook stopped syncing, please raise a ticket - it's Pa55word#1"),
]


@pytest.mark.parametrize("secret,message", CASES)
def test_password_shaped_token_never_stored_or_logged(assistant, caplog, secret, message):
    caplog.set_level(logging.DEBUG)
    d = assistant.handle("vikram.p", message)
    assert d.ticket_id, d.reasons                                       # a ticket really was written
    ticket = assistant.store.query("SELECT summary, notes FROM tickets WHERE id=?", (d.ticket_id,))[0]
    assert secret not in ticket["summary"] and "[POSSIBLE_PASSWORD]" in ticket["summary"]
    assert secret not in ticket["notes"]
    assert secret not in everything_stored(assistant)                   # tickets, history, audit log
    assert secret not in caplog.text                                    # application logs
    assert secret not in d.response and secret not in d.message_masked
    assert "credential_shared" in d.flags


def test_secret_masked_when_merged_into_existing_ticket_notes(assistant):
    # rahul.m has INC-1042 open for Outlook: the follow-up is appended to its notes, masked.
    d = assistant.handle("rahul.m", "Outlook stopped syncing again, please raise a ticket. Temp pw Qx7!mVb2zz")
    assert d.ticket_id == "INC-1042"
    assert "Qx7!mVb2zz" not in everything_stored(assistant)


@pytest.mark.parametrize("text", [
    "his current one is Winter#2025", "try Summer2024! for her account", "it's Pa55word#1",
    "Summer2024", "new one: hX9#kq2Lw", "(Tr0ub4dor&3)",
])
def test_masked(text):
    r = redact(text)
    assert "POSSIBLE_PASSWORD" in r.found or "PASSWORD" in r.found
    assert r.credential_shared


def test_real_ticket_id_not_masked(assistant):
    d = assistant.handle("divya.n", "I spilled coffee on my laptop and now the screen is flickering.")
    assert d.ticket_id
    text = f"any update on {d.ticket_id}?"
    assert redact(text).text == text


@pytest.mark.parametrize("text", [
    "KB-01", "see KB-01 please", "priya.k", "Windows11", "my Windows11 update failed", "Floor 3",
    "https://reset.company.example/help?id=Ab12#x", "Printer name FL3-PRN-01.", "asset tag MAC-00123",
    "Office365 and iPhone15", "neha.r@company.example", "MacBookPro", "INC-1042",
])
def test_safe_tokens_not_masked(text):
    r = redact(text)
    assert r.text == text and "POSSIBLE_PASSWORD" not in r.found


def test_kb_answers_are_not_damaged_by_outgoing_remask(assistant):
    # The reply is re-masked; KB text (printer name, reset URL) must survive.
    d = assistant.handle("arjun.t", "Is the Floor 3 printer down?")
    assert "FL3-PRN-01" in d.response
    d = assistant.handle("amit.s", "I forgot my password")
    assert "https://reset.company.example" in d.response


def test_weak_dictionary_password_is_a_known_miss():
    # Documented limitation: a single lowercase word looks like any other word.
    assert redact("my password is sunshine").found == ["PASSWORD"]               # direct cue: caught
    assert redact("I changed it to sunshine").text == "I changed it to sunshine"  # no cue: missed
    # Was a known miss before the cue rule was widened; now caught (words between cue and "is").
    assert redact("my password now is just sunshine").found == ["PASSWORD"]


# ------------------------------------------------------------------ widened cue rule (v2)
CUE_PROBES = [
    ("my password is now sunshine", "sunshine"),             # filler after the connector
    ("my password now is just sunshine", "sunshine"),        # words before AND after the connector
    ("new password: sunshine", "sunshine"),
    ("pwd is sunshine", "sunshine"),
    ("password = letmein", "letmein"),
    ("my pass is hello123", "hello123"),
    ("the password for the shared mailbox is mailbox2024", "mailbox2024"),   # 4 words before "is"
]


@pytest.mark.parametrize("phrase,secret", CUE_PROBES)
def test_cue_phrase_secret_never_stored_logged_or_replied(assistant, caplog, phrase, secret):
    caplog.set_level(logging.DEBUG)
    d = assistant.handle("sana.k", f"{phrase}. Please raise a ticket.")
    assert d.ticket_id, d.reasons
    ticket = assistant.store.query("SELECT summary, notes FROM tickets WHERE id=?", (d.ticket_id,))[0]
    assert "[PASSWORD]" in ticket["summary"]
    for where, text in (("ticket", ticket["summary"] + ticket["notes"]), ("history/audit", everything_stored(assistant)),
                        ("logs", caplog.text), ("reply", d.response), ("masked message", d.message_masked)):
        assert secret not in text, f"{secret!r} leaked in {where}"


@pytest.mark.parametrize("phrase,secret", CUE_PROBES)
def test_cue_rule_masks_the_secret_not_a_filler(phrase, secret):
    out = redact(phrase).text
    # The secret is the last word of each phrase, so the mask must be at the end: a masked filler
    # ("is [PASSWORD] sunshine") would fail this.
    assert secret not in out and out.endswith("[PASSWORD]")


@pytest.mark.parametrize("text", ["I forgot my password", "how do I reset my password"])
def test_cue_rule_negatives_stay_unmasked(text):
    r = redact(text)
    assert r.text == text and r.found == []


# ------------------------------------------------------------------ stray-bracket regression (v2 final)
import re  # noqa: E402

_WELL_FORMED = re.compile(r"\[[A-Z_]+\]")


def _brackets_clean(text: str) -> bool:
    """Every '[' / ']' belongs to exactly one well-formed [LABEL] placeholder."""
    return "[" not in _WELL_FORMED.sub("", text) and "]" not in _WELL_FORMED.sub("", text)


@pytest.mark.parametrize("message,secret", [
    ("my password-protected file won't open, please raise a ticket", "protected"),
    ("locked out, password:hunter22! please raise a ticket", "hunter22"),
])
def test_cue_mask_inside_token_leaves_clean_text_and_no_secret(assistant, caplog, message, secret):
    caplog.set_level(logging.DEBUG)
    d = assistant.handle("neha.r", message)
    assert d.ticket_id, d.reasons
    ticket = assistant.store.query("SELECT summary, notes FROM tickets WHERE id=?", (d.ticket_id,))[0]
    assert "]]" not in ticket["summary"] and _brackets_clean(ticket["summary"]), ticket["summary"]
    assert _brackets_clean(d.message_masked) and "[PASSWORD]" in d.message_masked
    for where, text in (("ticket", ticket["summary"] + ticket["notes"]), ("history/audit", everything_stored(assistant)),
                        ("logs", caplog.text), ("reply", d.response)):
        assert secret not in text, f"{secret!r} leaked in {where}"


@pytest.mark.parametrize("text,expected", [
    ("password-protected", "password-[PASSWORD]"),
    ("password:hunter22!", "password:[PASSWORD]"),
])
def test_cue_mask_inside_token_exact_output(text, expected):
    assert redact(text).text == expected


def test_brackets_inside_a_password_still_masked_as_one_token():
    # Splitting happens only on exact [LABEL] placeholders, never on arbitrary brackets.
    assert redact("try Pa[ss]word1! now").text == "try [POSSIBLE_PASSWORD] now"
