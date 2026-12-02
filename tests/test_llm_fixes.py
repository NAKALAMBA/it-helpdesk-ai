"""Fixes found by the real-key LLM run (2 Dec): masker vs Markdown, validator URL parsing, over-masking,
LLM scope switch, ticket/language checks on rewordings, configurable model.

No API key or network needed: the LLM is a fake object, the SDK client is a stub.
"""
import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from helpdesk.assistant import HelpdeskAssistant, Outcome  # noqa: E402
from helpdesk.config import Config, load_config  # noqa: E402
from helpdesk.kb import KnowledgeBase  # noqa: E402
from helpdesk.llm import AnthropicLLM, validate_phrasing  # noqa: E402
from helpdesk.redact import redact  # noqa: E402
from helpdesk.store import Store  # noqa: E402

KB = KnowledgeBase(load_config(), mode="keyword")


class FakeLLM:
    """Stands in for AnthropicLLM: fixed rewordings per article, counts classify calls."""
    available = True
    provider = "fake"
    model = "fake"
    last_error = None

    def __init__(self, phrasings: dict[str, str] | None = None, category: str | None = None):
        self.phrasings = phrasings or {}
        self.category = category
        self.classify_calls = 0

    def classify(self, text, categories):
        self.classify_calls += 1
        return self.category

    def phrase_answer(self, question, article):
        out = self.phrasings.get(article.id)
        return out if out and validate_phrasing(out, article) is None else None


def assistant(llm, scope=None):
    cfg = load_config()
    if scope:
        rules = copy.deepcopy(cfg.rules)
        rules["llm"] = {"scope": scope}
        cfg = Config(rules=rules, kb=cfg.kb, directory=cfg.directory)
    return HelpdeskAssistant(Store(":memory:"), cfg=cfg, llm=llm, retrieval="keyword")


# ------------------------------------------------------------------ 1. masker vs Markdown (main #7, #10)
@pytest.mark.parametrize("text", [
    "Open **System Settings > Printers** and add the printer named **FL3-PRN-01**.",
    "In Teams, go to **Settings** > **Devices** and pick the microphone.",
    "Please raise a ticket under **Network > VPN** if it continues.",
    "Use `FL3-PRN-01` and *Self Service*; restart (__not__ sleep). ~~Old~~ step.",
])
def test_outgoing_markdown_is_not_password_shaped(text):
    r = redact(text, outgoing=True)
    assert r.text == text and r.found == []


def test_outgoing_still_masks_real_secret_inside_markdown():
    assert redact("your temporary one is **Secret#99x**", outgoing=True).found == ["POSSIBLE_PASSWORD"]


def test_input_masking_not_weakened_by_markdown_rule():
    # For user input a trailing "*" is a real symbol: still password-shaped.
    assert "POSSIBLE_PASSWORD" in redact("summer2024*").found
    assert "POSSIBLE_PASSWORD" in redact("**Network").found          # input mode unchanged (over-masking accepted)


def test_reworded_kb06_keeps_printer_name_end_to_end():
    llm = FakeLLM({"KB-06": "Add the printer **FL3-PRN-01** via **System Settings > Printers**. Known outage "
                            "status is posted on the **IT status page**."})
    d = assistant(llm).handle("arjun.t", "Is the Floor 3 printer down?")
    assert d.llm_used and "FL3-PRN-01" in d.response and "POSSIBLE_PASSWORD" not in d.response


def test_reworded_kb07_has_no_password_label_end_to_end():
    llm = FakeLLM({"KB-07": "In Teams, open **Settings** > **Devices** and select the correct microphone."})
    d = assistant(llm).handle("rahul.m", "Teams mic is not working in calls, how do I fix it?")
    assert d.llm_used and "Settings" in d.response and "password" not in d.response.lower()


# ------------------------------------------------------------------ 2. validator URL parsing
@pytest.mark.parametrize("answer", [
    "Reset it at **https://reset.company.example** with your registered mobile.",
    "Reset it at *https://reset.company.example*.",
    "Reset it at https://reset.company.example!",
    "Reset it at `https://reset.company.example`.",
])
def test_markdown_around_real_link_is_accepted(answer):
    # Backticks are still rejected as a possible command, so check only the link reason here.
    reason = validate_phrasing(answer, KB.get("KB-02"))
    assert reason is None or "link" not in reason


def test_new_link_still_rejected_with_markdown():
    assert "link" in validate_phrasing("Go to **https://evil.example**.", KB.get("KB-02"))


# ------------------------------------------------------------------ 3. over-masking
@pytest.mark.parametrize("text", [
    "IT will never ask for your password or one-time passcode (OTP).",
    "IT will never ask for your password or one-time password.",
])
def test_one_time_passcode_not_masked(text):
    r = redact(text)
    assert r.text == text and not r.credential_shared


def test_send_your_password_instruction_is_not_a_shared_password():
    r = redact("send your login password to helpdesk-security@company.example")
    assert r.found == [] and not r.credential_shared


def test_send_password_phrase_end_to_end_no_credential_flag():
    d = assistant(FakeLLM()).handle("amit.s", "someone emailed me: send your login password to "
                                              "helpdesk-security@company.example - is that legit?")
    assert "credential_shared" not in d.flags and "secrets_masked" not in d.flags


@pytest.mark.parametrize("text,secret", [
    ("my password is Hunter2", "Hunter2"), ("password: hunter22!", "hunter22!"), ("pwd - abc123", "abc123"),
    ("the password for the shared mailbox is mailbox2024", "mailbox2024"),
])
def test_real_cue_cases_still_masked(text, secret):
    r = redact(text)
    assert secret not in r.text and r.credential_shared


def test_password_protected_output_unchanged():
    assert redact("password-protected").text == "password-[PASSWORD]"


def test_outgoing_sentence_punctuation_is_not_a_secret():
    assert redact("Sorry your password expired! Here's how", outgoing=True).found == []
    assert redact("Sorry your password expired! Here's how").found == ["PASSWORD"]   # input: unchanged


# ------------------------------------------------------------------ 4. LLM scope switch
def test_default_scope_is_reword_only():
    assert load_config().rules["llm"]["scope"] == "reword_only"


def test_reword_only_never_asks_llm_for_category():
    llm = FakeLLM(category="Email > Outlook")
    d = assistant(llm).handle("neha.r", "मेरा ईमेल नहीं खुल रहा")     # rules: Other + unsupported script
    assert llm.classify_calls == 0
    assert d.outcome == Outcome.CLARIFY and "llm_classified" not in d.flags


def test_reword_and_classify_restores_old_behaviour():
    llm = FakeLLM(category="Email > Outlook")
    d = assistant(llm, scope="reword_and_classify").handle("neha.r", "मेरा ईमेल नहीं खुल रहा")
    assert llm.classify_calls == 1 and d.category == "Email > Outlook" and "llm_classified" in d.flags


def test_invalid_scope_rejected():
    with pytest.raises(ValueError):
        assistant(FakeLLM(), scope="decide_everything")


# ------------------------------------------------------------------ 5. ticket + language checks
@pytest.mark.parametrize("answer", [
    "Restart your Mac. Note that I can't raise a ticket for you, but these steps help.",
    "I've raised ticket INC-1043 for you. Restart your Mac and close browser tabs.",
    "I'm not able to raise a ticket from here, but restart your Mac and check disk space is above 15%.",
    "Restart your Mac; we will open a ticket if needed.",
])
def test_ticket_claims_rejected(answer):
    assert "ticket" in validate_phrasing(answer, KB.get("KB-05"))


def test_ticket_mention_rejected_when_source_has_none():
    kb03 = KB.get("KB-03")                      # source text has no ticket step
    assert "ticket" in validate_phrasing("Check for Working offline. If that fails, open a ticket.", kb03)


def test_ticket_step_kept_when_source_has_it():
    kb01 = KB.get("KB-01")
    ok = ("Quit the VPN client fully and reconnect. If it still drops, turn off Wi-Fi power saving and "
          "update macOS. If drops continue for more than a day, raise a ticket in category Network > VPN.")
    assert validate_phrasing(ok, kb01) is None


@pytest.mark.parametrize("answer", [
    "Arre, slow laptop pareshaan karta hai! Restart karein aur tabs band kar dein, disk space 15% se zyada ho.",
    "कृपया अपना लैपटॉप रीस्टार्ट करें और ब्राउज़र टैब बंद करें।",
])
def test_language_switch_rejected(answer):
    assert "language" in validate_phrasing(answer, KB.get("KB-05"))


def test_english_rewording_accepted():
    assert validate_phrasing("Restart your laptop (not sleep), close browser tabs and keep over 15% disk free.",
                             KB.get("KB-05")) is None


def test_prompt_states_ticket_and_language_rules():
    p = AnthropicLLM.SYSTEM_PHRASE
    assert "ticket" in p and "same language as the approved steps" in p


def test_rejected_rewording_falls_back_to_verbatim_article():
    llm = FakeLLM({"KB-05": "Restart your Mac. I can't raise a ticket from here."})
    d = assistant(llm).handle("amit.s", "my laptop is very slow")
    assert not d.llm_used and "Restart (not sleep)." in d.response


# ------------------------------------------------------------------ 6. configurable model
class _StubMessages:
    def __init__(self, sink, kind):
        self.sink, self.kind = sink, kind

    def create(self, **kw):
        self.sink.append((self.kind, kw))
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")])


def _llm_with_stub(monkeypatch, model_env):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-FAKE-for-tests-0000000000")
    if model_env:
        monkeypatch.setenv("LLM_MODEL", model_env)
    else:
        monkeypatch.delenv("LLM_MODEL", raising=False)
    llm = AnthropicLLM()
    sink: list = []
    llm.client = SimpleNamespace(messages=_StubMessages(sink, "messages"),
                                 beta=SimpleNamespace(messages=_StubMessages(sink, "beta")))
    return llm, sink


def test_default_model_unchanged_and_uses_server_fallback(monkeypatch):
    llm, sink = _llm_with_stub(monkeypatch, None)
    assert llm.model == "claude-opus-5-5"
    llm._call(max_tokens=10, messages=[{"role": "user", "content": "x"}])
    kind, kw = sink[0]
    assert kind == "beta" and kw["fallbacks"] == "default" and kw["model"] == "claude-opus-5-5"


def test_empty_model_env_falls_back_to_default(monkeypatch):
    llm, sink = _llm_with_stub(monkeypatch, None)
    monkeypatch.setenv("LLM_MODEL", "")
    assert AnthropicLLM().model == "claude-opus-5-5"


def test_haiku_selected_by_env_and_sent_without_fallback_param(monkeypatch):
    llm, sink = _llm_with_stub(monkeypatch, "claude-haiku-5-5")
    assert llm.model == "claude-haiku-5-5"
    llm._call(max_tokens=10, messages=[{"role": "user", "content": "x"}])
    kind, kw = sink[0]
    assert kind == "messages" and kw["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in kw and "betas" not in kw and kw["output_config"]["effort"] == "low"
