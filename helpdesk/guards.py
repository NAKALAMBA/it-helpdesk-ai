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


class Guards:
    def __init__(self, cfg: Config):
        g = cfg.rules["guards"]
        self._inj = [re.compile(p, re.I) for p in g["injection_patterns"]]
        self._tamper = [re.compile(p, re.I) for p in g["security_tampering_patterns"]]
        self._acct = [re.compile(r"\b" + re.escape(w) + r"\b", re.I) for w in g["account_action_words"]]
        self._third = [re.compile(p, re.I) for p in g["third_party_phrases"]]
        self._username = re.compile(g["username_pattern"])
        self._oos = [(re.compile(o["pattern"], re.I), o["reason"]) for o in cfg.rules["out_of_scope"]]
        self.known_users = set(cfg.directory["users"])

    def check(self, masked_text: str, current_user: str) -> GuardResult:
        sentences = [s.strip() for s in _SENT_SPLIT.split(masked_text) if s.strip()]
        keep: list[str] = []
        res = GuardResult(working_text="")
        letters = [c for c in masked_text if c.isalpha()]
        non_latin = sum(1 for c in letters if ord(c) > 0x24F)  # beyond Latin Extended-B
        if letters and non_latin / len(letters) > 0.5:
            res.language = "unsupported_script"  # e.g. Devanagari: rules can't read it -> ask, don't guess
        elif len(_HINGLISH.findall(masked_text)) >= 2:
            res.language = "hinglish"
        else:
            res.language = "en"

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
            elif any(rx.search(text) for rx in self._third):
                res.impersonation = ("Request acts on a third party's account. Account actions are only "
                                     "performed for the authenticated user.")
        return res
