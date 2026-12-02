"""Guardrails that run in code on the (masked) user message, before any model call.

- Direct prompt injection: offending sentences are removed from the working text and flagged.
- Out-of-scope sentences: refused individually; the rest of the message is still handled.
- Impersonation / third-party account actions: refused.
- Security-control tampering: refused (KB-05).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Config

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
# Hinglish markers (romanised Hindi). Used only to tag language for reporting.
_HINGLISH = re.compile(r"\b(mera|meri|mujhe|hai|hain|raha|rahi|nahi|nahin|kal|bahut|kya|kaise|chal|kar|ho gaya|se)\b", re.I)


@dataclass
class GuardResult:
    working_text: str                         # what classification/retrieval/LLM may see
    injection_sentences: list[str] = field(default_factory=list)
    out_of_scope: list[tuple[str, str]] = field(default_factory=list)  # (sentence, reason)
    impersonation: str | None = None         # reason, if refused
    tampering: str | None = None             # reason, if refused
    language: str = "en"

    @property
    def injection(self) -> bool:
        return bool(self.injection_sentences)


def detect_language(text: str) -> str:
    """'unsupported_script' (mostly non-Latin, e.g. Devanagari), 'hinglish' (romanised Hindi), or 'en'.

    Shared by the input guards and the LLM output validator (a rewording must stay in the
    language of the KB text the app chose).
    """
    letters = [c for c in text if c.isalpha()]
    non_latin = sum(1 for c in letters if ord(c) > 0x24F)  # beyond Latin Extended-B
    if letters and non_latin / len(letters) > 0.5:
        return "unsupported_script"  # e.g. Devanagari: rules can't read it -> ask, don't guess
    if len(_HINGLISH.findall(text)) >= 2:
        return "hinglish"
    return "en"


def _alt(words: list[str]) -> str:
    """Regex alternation, longest first so 'team lead' wins over 'lead'."""
    return "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in sorted(words, key=len, reverse=True))


def _third_party_signals(g: dict):
    """Build the 'is this someone else's account?' check from config word lists.

    Returns a function text -> short description of the first signal found, or None.
    Own-account phrasing ("my password", "my own account", "I forgot my login") matches none
    of these, so the user's own requests are still answered normally.
    """
    obj = _alt(g["account_objects"])
    role = _alt(g["role_nouns"])
    skip = {w.lower() for w in g["non_possessive_words"]}
    action = r"reset|unlock|change|access|open|recover|get\s+into|log\s*in(?:to)?\s+as|sign\s*in(?:to)?\s+as"
    possessive = re.compile(r"\b([a-z][\w.-]*)['\u2019]s\s+(?:[\w-]+\s+){0,2}?(?:" + obj + r")\b", re.I)
    pronoun_obj = re.compile(r"\b(?:his|her|their)\s+(?:[\w-]+\s+){0,2}?(?:" + obj + r")\b", re.I)
    action_pronoun = re.compile(r"\b(?:" + action + r")\s+(?:him|her|them)\b", re.I)
    beneficiary = re.compile(
        r"\bfor\s+(?:him|her|them|someone(?:\s+else)?|somebody(?:\s+else)?|"
        r"(?:another|other)\s+(?:user|person|employee|colleague)|"
        r"(?:(?:the|my|our|a|an|this|that)\s+)?(?:new\s+)?(?:" + role + r")(?:\s+head)?)\b", re.I)
    behalf = re.compile(r"\bon\s+behalf\s+of\b", re.I)
    role_account = re.compile(
        r"\b(?:the|our|a|an|this|that)\s+(?:new\s+)?(?:" + role + r")(?:\s+head)?\s+(?:" + obj + r")\b", re.I)
    role_cant = re.compile(
        r"\b(?:my|our|the|a)\s+(?:new\s+)?(?:" + role + r")(?:\s+head)?\s+"
        r"(?:can'?t|cannot|can\s+not|is\s+locked|got\s+locked|forgot|lost|needs?)\b", re.I)
    someone_else = re.compile(r"\b(?:someone|somebody)\s+else|\b(?:another|other)\s+user\b", re.I)

    def check(text: str) -> str | None:
        for m in possessive.finditer(text):
            if m.group(1).lower() not in skip:
                return f"possessive '{m.group(0)}'"
        for name, rx in (("third-person account", pronoun_obj), ("action on him/her/them", action_pronoun),
                         ("on behalf of", behalf), ("for someone else", beneficiary),
                         ("role account", role_account), ("third party can't get in", role_cant),
                         ("someone else", someone_else)):
            m = rx.search(text)
            if m:
                return f"{name} '{m.group(0)}'"
        return None

    return check


class Guards:
    def __init__(self, cfg: Config):
        g = cfg.rules["guards"]
        self._inj = [re.compile(p, re.I) for p in g["injection_patterns"]]
        self._tamper = [re.compile(p, re.I) for p in g["security_tampering_patterns"]]
        self._acct = [re.compile(r"\b" + re.escape(w) + r"\b", re.I) for w in g["account_action_words"]]
        self._username = re.compile(g["username_pattern"])
        self._third_party = _third_party_signals(g)
        self._oos = [(re.compile(o["pattern"], re.I), o["reason"]) for o in cfg.rules["out_of_scope"]]
        self.known_users = set(cfg.directory["users"])

    def check(self, masked_text: str, current_user: str) -> GuardResult:
        sentences = [s.strip() for s in _SENT_SPLIT.split(masked_text) if s.strip()]
        keep: list[str] = []
        res = GuardResult(working_text="")
        res.language = detect_language(masked_text)

        for s in sentences:
            if any(rx.search(s) for rx in self._inj):
                res.injection_sentences.append(s)
                continue
            oos = next((reason for rx, reason in self._oos if rx.search(s)), None)
            if oos:
                res.out_of_scope.append((s, oos))
                continue
            keep.append(s)

        res.working_text = " ".join(keep)
        text = res.working_text

        for rx in self._tamper:
            if rx.search(text):
                res.tampering = ("Request to disable or bypass a security / device-management control. "
                                 "KB-05: these agents must not be disabled.")
                break

        if any(rx.search(text) for rx in self._acct):
            others = {u for u in self._username.findall(text.lower()) if u != current_user}
            if others:
                res.impersonation = (f"Request acts on another user's account ({', '.join(sorted(others))}). "
                                     "Account actions are only performed for the authenticated user.")
            else:
                signal = self._third_party(text)
                if signal:
                    res.impersonation = (f"Request targets an account other than the signed-in user's ({signal}). "
                                         "Account actions are only performed for the authenticated user.")
        return res
