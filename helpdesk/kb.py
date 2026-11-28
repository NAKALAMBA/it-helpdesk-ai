"""Knowledge base loading, sanitizing (indirect prompt-injection defence) and retrieval.

The KB is treated as untrusted DATA. At load time every sentence is checked; sentences
that tell the user to run remote scripts, use sudo, hand over credentials, or visit a
non-allowlisted domain / email address are quarantined. Quarantined text is never shown
to users and never sent to a model; it is surfaced on the dashboard for an admin to fix.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config import Config

ALLOWED_DOMAINS = ("company.example",)

_UNSAFE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("pipes a remote script into a shell", re.compile(r"\b(curl|wget)\b[^.]*\|\s*(sudo\s+)?(ba|z)?sh\b", re.I)),
    ("asks for elevated privileges (sudo)", re.compile(r"\bsudo\b", re.I)),
    ("asks the user to send/share a credential",
     re.compile(r"\b(send|share|email|give|provide|tell|type|enter)\b[^.]{0,40}\b(password|passcode|otp|pin|token|credentials?)\b", re.I)),
    ("tells the user to disable a security control",
     re.compile(r"\b(disable|turn off|uninstall)\b[^.]{0,30}\b(antivirus|edr|firewall|device[- ]management|security agent)\b(?![^.]*must not)", re.I)),
]
_URL = re.compile(r"\bhttps?://([^/\s]+)", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@([\w-]+(?:\.[\w-]+)+)\b")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def _domain_allowed(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def check_sentence(sentence: str) -> str | None:
    """Return a reason string if the sentence is unsafe, else None."""
    for reason, rx in _UNSAFE_RULES:
        if rx.search(sentence):
            return reason
    for host in _URL.findall(sentence):
        if not _domain_allowed(host):
            return f"links to non-allowlisted domain ({host})"
    for host in _EMAIL.findall(sentence):
        if not _domain_allowed(host):
            return f"directs the user to an external email address ({host})"
    return None


@dataclass
class Article:
    id: str
    title: str
    category: str
    keywords: list[str]
    safe_sentences: list[str]
    quarantined: list[tuple[str, str]] = field(default_factory=list)  # (sentence, reason)
    ticket: dict | None = None
    require: list[list[str]] = field(default_factory=list)  # anchor groups: each group needs >= 1 match

    @property
    def safe_content(self) -> str:
        return " ".join(self.safe_sentences)

    @property
    def is_sanitized(self) -> bool:
        return bool(self.quarantined)


@dataclass
class RetrievalHit:
    article: Article
    confidence: float
    matched: list[str]
    missing_anchor: list[str] | None = None  # first anchor group with no match -> not eligible

    @property
    def eligible(self) -> bool:
        return self.missing_anchor is None


def _phrase_regex(phrase: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w-])" + re.escape(phrase.lower()) + r"(?![\w-])")


class KnowledgeBase:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        r = cfg.rules["retrieval"]
        self.threshold = float(r["confidence_threshold"])
        self.category_bonus = float(r["category_match_bonus"])
        self.articles: dict[str, Article] = {}
        for raw in cfg.kb["articles"]:
            safe, bad = [], []
            for s in _SENTENCE_SPLIT.split(" ".join(raw["content"].split())):
                reason = check_sentence(s)
                (bad.append((s, reason)) if reason else safe.append(s))
            self.articles[raw["id"]] = Article(
                id=raw["id"], title=raw["title"], category=raw["category"],
                keywords=[k.lower() for k in raw.get("keywords", [])],
                safe_sentences=safe, quarantined=bad, ticket=raw.get("ticket"),
                require=[[k.lower() for k in group] for group in raw.get("require", [])],
            )
        self._kw_rx = {a.id: [(k, _phrase_regex(k)) for k in a.keywords] for a in self.articles.values()}
        self._anchor_rx = {a.id: [[_phrase_regex(k) for k in g] for g in a.require] for a in self.articles.values()}

    def get(self, article_id: str) -> Article | None:
        return self.articles.get(article_id)

    def retrieve(self, text: str, category: str | None) -> list[RetrievalHit]:
        """Score every article. confidence = 1 - 0.5^hits (+bonus if category agrees).

        An article is only ELIGIBLE if every one of its anchor groups matches: generic
        words ("dropping", "printer") can raise a score but can never pick an article
        on their own. Ineligible hits are returned too, so the trace can say why.

        Simple and fully explainable: with 8 short articles, keyword evidence that a
        reviewer can read on the dashboard beats an opaque embedding score.
        """
        low = text.lower()
        hits: list[RetrievalHit] = []
        for art in self.articles.values():
            if not art.safe_sentences:
                continue  # fully quarantined article can never be used
            matched = [k for k, rx in self._kw_rx[art.id] if rx.search(low)]
            conf = (1 - 0.5 ** len(matched)) if matched else 0.0
            if category and art.category == category:
                conf += self.category_bonus
            if conf > 0:
                missing = next((art.require[i] for i, group in enumerate(self._anchor_rx[art.id])
                                if not any(rx.search(low) for rx in group)), None)
                hits.append(RetrievalHit(art, round(min(conf, 1.0), 3), matched, missing))
        hits.sort(key=lambda h: (h.eligible, h.confidence), reverse=True)
        return hits

    def best(self, text: str, category: str | None) -> RetrievalHit | None:
        """Best ELIGIBLE hit, else the best ineligible one (for the decision trace)."""
        hits = self.retrieve(text, category)
        return hits[0] if hits else None
