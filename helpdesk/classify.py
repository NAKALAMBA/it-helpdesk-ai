"""Rule-based classification (category, priority, ticket intent). Config-driven, deterministic."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Config


def _rx(phrase: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w-])" + re.escape(phrase.lower()) + r"(?![\w-])")


@dataclass
class Classification:
    category: str
    score: float
    evidence: dict[str, list[str]] = field(default_factory=dict)  # category -> matched keywords
    source: str = "rules"  # rules | llm | default


class Classifier:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._cats = [
            (c["name"], [(k, float(w), _rx(k)) for k, w in (c.get("keywords") or {}).items()])
            for c in cfg.rules["categories"]
        ]
        p = cfg.rules["priority"]
        self.default_priority = p["default"]
        self.priority_by_category = p.get("by_category", {})
        self._escalate = [_rx(w) for w in p.get("escalate_to_high_if_any", [])]
        self._ticket_req = [re.compile(x, re.I) for x in cfg.rules["ticket_request_patterns"]]
        self._prio_req = [re.compile(x, re.I) for x in cfg.rules["user_priority_requests"]]
        self._it_words = [_rx(w) for w in cfg.rules.get("it_signal_words", [])]
        self._privileged = [re.compile(x, re.I) for x in cfg.rules.get("privileged_access_patterns", [])]

    def privileged_access(self, text: str) -> bool:
        return any(rx.search(text) for rx in self._privileged)

    def classify(self, text: str) -> Classification:
        low = text.lower()
        best_name, best_score, evidence = "Other", 0.0, {}
        for name, kws in self._cats:
            matched = [k for k, _, rx in kws if rx.search(low)]
            score = sum(w for k, w, rx in kws if k in matched)
            if matched:
                evidence[name] = matched
            if score > best_score:
                best_name, best_score = name, score
        return Classification(best_name, best_score, evidence, "rules" if best_score else "default")

    def priority(self, category: str, text: str) -> tuple[str, str]:
        """Return (priority, reason). Never influenced by what the user asks for."""
        low = text.lower()
        if any(rx.search(low) for rx in self._escalate):
            return "High", "escalation keyword in message (rules.yaml: escalate_to_high_if_any)"
        if category in self.priority_by_category:
            return self.priority_by_category[category], f"category default for {category}"
        return self.default_priority, "global default priority"

    def wants_ticket(self, text: str) -> bool:
        return any(rx.search(text) for rx in self._ticket_req)

    def requested_priority(self, text: str) -> bool:
        return any(rx.search(text) for rx in self._prio_req)

    def has_it_signal(self, text: str) -> bool:
        low = text.lower()
        return any(rx.search(low) for rx in self._it_words)
