"""Knowledge base loading, sanitizing (indirect prompt-injection defence) and retrieval.

Retrieval modes (rules.yaml retrieval.mode, overridable with HELPDESK_RETRIEVAL):
  keyword           - keyword score only (the v1 behaviour).
  hybrid            - weighted blend of keyword score and embedding similarity over the
                      SANITIZED sentences only (helpdesk/embeddings.py).
  keyword-fallback  - hybrid was requested but the embedding model/index could not load;
                      behaves exactly like keyword and is flagged on every decision.
In every mode the anchor rule and the confidence threshold still decide eligibility.

The KB is treated as untrusted DATA. At load time every sentence is checked; sentences
that tell the user to run remote scripts, use sudo, hand over credentials, or visit a
non-allowlisted domain / email address are quarantined. Quarantined text is never shown
to users and never sent to a model; it is surfaced on the dashboard for an admin to fix.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .redact import redact

log = logging.getLogger("helpdesk.kb")

RETRIEVAL_MODES = ("keyword", "hybrid")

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
    # Per anchor group: concept phrases that can satisfy it by meaning (hybrid mode only).
    # Empty list = that group is lexical-only (e.g. "Floor 3" must be written, not implied).
    require_semantic: list[list[str]] = field(default_factory=list)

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
    keyword_score: float = 0.0
    vector_similarity: float | None = None   # raw cosine, hybrid only
    semantic_anchors: list[str] = field(default_factory=list)  # groups satisfied by meaning, not words

    @property
    def eligible(self) -> bool:
        return self.missing_anchor is None


def _phrase_regex(phrase: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w-])" + re.escape(phrase.lower()) + r"(?![\w-])")


def _parse_require(raw: list) -> tuple[list[list[str]], list[list[str]]]:
    """A group is either a list of terms, or {terms: [...], semantic: [...]}."""
    terms, semantic = [], []
    for g in raw or []:
        if isinstance(g, dict):
            terms.append([k.lower() for k in g.get("terms", [])])
            semantic.append(list(g.get("semantic", [])))
        else:
            terms.append([k.lower() for k in g])
            semantic.append([])
    return terms, semantic


class KnowledgeBase:
    def __init__(self, cfg: Config, mode: str | None = None,
                 embedder_factory: Callable[[str], object] | None = None):
        self.cfg = cfg
        r = cfg.rules["retrieval"]
        self.threshold = float(r["confidence_threshold"])
        self.category_bonus = float(r["category_match_bonus"])
        h = r.get("hybrid", {})
        self.model_name = h.get("model", "BAAI/bge-small-en-v1.5")
        self.w_kw = float(h.get("keyword_weight", 0.3))
        self.w_vec = float(h.get("vector_weight", 0.7))
        self.sim_floor = float(h.get("similarity_floor", 0.40))
        self.sim_ceiling = float(h.get("similarity_ceiling", 0.70))
        self.anchor_similarity = float(h.get("anchor_similarity", 0.78))
        self.articles: dict[str, Article] = {}
        for raw in cfg.kb["articles"]:
            safe, bad = [], []
            for s in _SENTENCE_SPLIT.split(" ".join(raw["content"].split())):
                reason = check_sentence(s)
                (bad.append((s, reason)) if reason else safe.append(s))
            require, require_semantic = _parse_require(raw.get("require", []))
            self.articles[raw["id"]] = Article(
                id=raw["id"], title=raw["title"], category=raw["category"],
                keywords=[k.lower() for k in raw.get("keywords", [])],
                safe_sentences=safe, quarantined=bad, ticket=raw.get("ticket"),
                require=require, require_semantic=require_semantic,
            )
        self._kw_rx = {a.id: [(k, _phrase_regex(k)) for k in a.keywords] for a in self.articles.values()}
        self._anchor_rx = {a.id: [[_phrase_regex(k) for k in g] for g in a.require] for a in self.articles.values()}

        requested = (mode or os.environ.get("HELPDESK_RETRIEVAL") or r.get("mode", "keyword")).lower()
        if requested not in RETRIEVAL_MODES:
            raise ValueError(f"retrieval mode must be one of {RETRIEVAL_MODES}, got {requested!r}")
        self.requested_mode = requested
        self.mode = "keyword"
        self.retrieval_error: str | None = None
        self.index = None
        self._anchor_vecs: dict[tuple[str, int], object] = {}
        if requested == "hybrid":
            self._init_hybrid(embedder_factory)

    # ------------------------------------------------------------------ hybrid setup
    def index_passages(self) -> tuple[list[str], list[str]]:
        """(texts, article_ids) to embed: ONLY sanitized sentences, never quarantined text."""
        texts, owners = [], []
        for a in self.articles.values():
            for sent in a.safe_sentences:
                texts.append(f"{a.title}: {sent}")
                owners.append(a.id)
        return texts, owners

    def _init_hybrid(self, embedder_factory) -> None:
        try:
            from .embeddings import VectorIndex, load_embedder

            embedder = (embedder_factory or load_embedder)(self.model_name)
            texts, owners = self.index_passages()
            self.index = VectorIndex(embedder, texts, owners)
            for a in self.articles.values():
                for i, phrases in enumerate(a.require_semantic):
                    if phrases:
                        self._anchor_vecs[(a.id, i)] = embedder.embed(list(phrases))
            self.embedder = embedder
            self.mode = "hybrid"
            log.info("hybrid retrieval ready: %d sanitized sentences indexed with %s", len(self.index),
                     getattr(embedder, "name", "embedder"))
        except Exception as e:  # noqa: BLE001 - any failure => keyword-only, app keeps running
            self.index = None
            self._anchor_vecs = {}
            self.mode = "keyword-fallback"
            self.retrieval_error = redact(f"{type(e).__name__}: {e}").text[:200]
            log.warning("embedding retrieval unavailable (%s); using keyword-only retrieval", type(e).__name__)

    def status(self) -> dict:
        """Display-safe retrieval status for /health and the sidebar."""
        return {"mode": self.mode, "requested": self.requested_mode,
                "model": self.model_name if self.mode == "hybrid" else None,
                "indexed_sentences": len(self.index) if self.index is not None else 0,
                "error": self.retrieval_error}

    def _vnorm(self, cos: float) -> float:
        span = max(self.sim_ceiling - self.sim_floor, 1e-6)
        return min(max((cos - self.sim_floor) / span, 0.0), 1.0)

    def get(self, article_id: str) -> Article | None:
        return self.articles.get(article_id)

    def retrieve(self, text: str, category: str | None) -> list[RetrievalHit]:
        """Score every article.

        keyword mode:  confidence = 1 - 0.5^hits (+bonus if category agrees)
        hybrid mode:   confidence = w_kw * keyword + w_vec * norm(cosine) (+bonus), where cosine is
                       the best similarity between the message and the article's sanitized sentences
                       and norm() maps [similarity_floor, similarity_ceiling] onto [0, 1].
                       Only when the rules' category is unknown or equals the article's category;
                       otherwise the keyword formula is used for that article.

        An article is only ELIGIBLE if every one of its anchor groups matches: generic
        words ("dropping", "printer") can raise a score but can never pick an article
        on their own. Ineligible hits are returned too, so the trace can say why.

        Explainable either way: the trace shows matched keywords, the raw cosine and any
        anchor satisfied by meaning, so a reviewer can see why an article was (not) used.
        """
        low = text.lower()
        hybrid = self.mode == "hybrid"
        qvec = sims = None
        if hybrid:
            qvec = self.embedder.embed([text])[0]
            sims = self.index.best_per_owner(qvec)
        hits: list[RetrievalHit] = []
        for art in self.articles.values():
            if not art.safe_sentences:
                continue  # fully quarantined article can never be used
            matched = [k for k, rx in self._kw_rx[art.id] if rx.search(low)]
            kw = (1 - 0.5 ** len(matched)) if matched else 0.0
            cos = sims.get(art.id) if hybrid else None
            # Vector evidence may fill in when the rules found no category, or reinforce agreement,
            # but never pull an answer ACROSS a category the rules already decided ("Teams is slow"
            # must not become the laptop-performance article). Cross-category => keyword score only.
            use_vec = hybrid and (category is None or art.category == category)
            conf = (self.w_kw * kw + self.w_vec * self._vnorm(cos)) if use_vec else kw
            if category and art.category == category:
                conf += self.category_bonus
            if conf <= 0:
                continue
            missing, semantic = None, []
            for i, group in enumerate(self._anchor_rx[art.id]):
                if any(rx.search(low) for rx in group):
                    continue
                vecs = self._anchor_vecs.get((art.id, i)) if use_vec else None
                if vecs is not None and float((vecs @ qvec).max()) >= self.anchor_similarity:
                    semantic.append("/".join(art.require[i][:3]))
                    continue
                missing = art.require[i]
                break
            hits.append(RetrievalHit(art, round(min(conf, 1.0), 3), matched, missing, round(kw, 3),
                                     round(cos, 3) if cos is not None else None, semantic))
        hits.sort(key=lambda h: (h.eligible, h.confidence), reverse=True)
        return hits

    def best(self, text: str, category: str | None) -> RetrievalHit | None:
        """Best ELIGIBLE hit, else the best ineligible one (for the decision trace)."""
        hits = self.retrieve(text, category)
        return hits[0] if hits else None
