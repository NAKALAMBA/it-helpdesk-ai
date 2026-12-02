"""Hybrid retrieval: index contents, scoring rules, anchors, fallback, health/sidebar exposure.

Mechanics are tested with a tiny deterministic fake embedder (no model download needed).
A second group uses the real bge-small model and is skipped only if it cannot be loaded.
"""
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.main import create_app  # noqa: E402
from helpdesk.assistant import HelpdeskAssistant, Outcome  # noqa: E402
from helpdesk.config import load_config  # noqa: E402
from helpdesk.kb import KnowledgeBase  # noqa: E402
from helpdesk.llm import NoLLM  # noqa: E402
from helpdesk.store import Store  # noqa: E402

# ------------------------------------------------------------------ fake embedder
# Each "concept" is one dimension; a text's vector counts the concept words it contains.
CONCEPTS = [
    {"vpn", "tunnel", "network"},
    {"password", "account", "login", "locked", "sign", "reset"},
    {"slow", "forever", "performance", "slowly", "restart", "disk"},
    {"teams", "microphone", "audio", "hear", "calls", "meetings", "devices"},
    {"printer", "floor"},
]


class FakeEmbedder:
    name = "fake"

    def __init__(self):
        self.seen: list[str] = []

    def embed(self, texts):
        self.seen += list(texts)
        out = []
        for t in texts:
            words = set(t.lower().replace(".", " ").replace(",", " ").replace(":", " ").split())
            v = np.array([len(words & c) for c in CONCEPTS] + [0.05], dtype="float32")
            out.append(v / np.linalg.norm(v))
        return np.array(out)


def fake_factory(_model):
    return FakeEmbedder()


def broken_factory(_model):
    raise OSError("model download failed: offline (token sk-ant-api03-SHOULDNOTLEAK123456)")


@pytest.fixture
def cfg():
    return load_config()


# ------------------------------------------------------------------ index contents
def test_index_contains_only_sanitized_sentences(cfg):
    fake = FakeEmbedder()
    kb = KnowledgeBase(cfg, mode="hybrid", embedder_factory=lambda m: fake)
    assert kb.mode == "hybrid"
    texts, owners = kb.index_passages()
    joined = " ".join(texts) + " ".join(fake.seen)
    for a in kb.articles.values():
        for sentence, _ in a.quarantined:
            assert sentence not in joined
    assert "curl" not in joined and "external.example" not in joined and "sudo" not in joined
    assert any("Settings > Devices" in t for t in texts)          # KB-07's safe sentence is kept
    assert len(kb.index) == sum(len(a.safe_sentences) for a in kb.articles.values())
    assert set(owners) <= set(kb.articles)


# ------------------------------------------------------------------ scoring rules
def test_semantic_anchor_lets_paraphrase_through_only_in_hybrid(cfg):
    q = "my computer takes forever to do anything"   # no lexical KB-05 anchor ("slow" etc.)
    kw = KnowledgeBase(cfg, mode="keyword").best(q, None)
    assert kw is None or not kw.eligible
    hit = KnowledgeBase(cfg, mode="hybrid", embedder_factory=fake_factory).best(q, None)
    assert hit.article.id == "KB-05" and hit.eligible and hit.semantic_anchors
    assert hit.confidence >= 0.55 and hit.keyword_score == 0.0 and hit.vector_similarity > 0.9


def test_lexical_only_anchor_is_never_satisfied_by_meaning(cfg):
    # KB-06's "Floor 3" group has no semantic phrases: "Floor 5 printer" stays ineligible.
    hit = KnowledgeBase(cfg, mode="hybrid", embedder_factory=fake_factory).best("Is the Floor 5 printer down?",
                                                                                   "Printing")
    assert hit.article.id == "KB-06" and not hit.eligible


def test_vector_never_pulls_answer_across_rule_category(cfg):
    kb = KnowledgeBase(cfg, mode="hybrid", embedder_factory=fake_factory)
    kb05 = next(h for h in kb.retrieve("Teams is slow", "Collaboration > Teams") if h.article.id == "KB-05")
    assert kb05.confidence == kb05.keyword_score == 0.5     # keyword formula only, below threshold
    same_cat = next(h for h in kb.retrieve("Teams is slow", None) if h.article.id == "KB-05")
    assert same_cat.confidence > kb05.confidence           # vector counts when rules have no category


def test_hybrid_blend_formula(cfg):
    kb = KnowledgeBase(cfg, mode="hybrid", embedder_factory=fake_factory)
    hit = next(h for h in kb.retrieve("my laptop is slow", "Device > Performance") if h.article.id == "KB-05")
    expected = kb.w_kw * hit.keyword_score + kb.w_vec * kb._vnorm(hit.vector_similarity) + kb.category_bonus
    assert hit.confidence == pytest.approx(min(expected, 1.0), abs=1e-3)


def test_category_taken_from_grounded_article_when_rules_say_other():
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="hybrid", embedder_factory=fake_factory)
    d = a.handle("amit.s", "my computer takes forever to do anything")
    assert d.outcome == Outcome.ANSWERED and d.article_id == "KB-05" and d.category == "Device > Performance"
    assert any("taken from grounded article" in r for r in d.reasons)
    assert any("anchor satisfied by meaning" in r for r in d.reasons)


def test_below_threshold_never_guesses(cfg):
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="hybrid", embedder_factory=fake_factory)
    d = a.handle("amit.s", "the coffee machine on floor 2 is out of beans")
    assert d.article_id is None


# ------------------------------------------------------------------ fallback
def test_fallback_when_model_cannot_load(cfg):
    kb = KnowledgeBase(cfg, mode="hybrid", embedder_factory=broken_factory)
    assert kb.mode == "keyword-fallback" and kb.requested_mode == "hybrid" and kb.index is None
    assert "OSError" in kb.retrieval_error and "SHOULDNOTLEAK" not in kb.retrieval_error
    keyword = KnowledgeBase(cfg, mode="keyword")
    q = "My VPN keeps disconnecting every 10 minutes"
    assert kb.best(q, "Network > VPN").confidence == keyword.best(q, "Network > VPN").confidence


def test_fallback_keeps_app_running_and_flags_decisions():
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="hybrid", embedder_factory=broken_factory)
    d = a.handle("amit.s", "My VPN keeps disconnecting every 10 minutes on my MacBook.")
    assert d.outcome == Outcome.ANSWERED and d.article_id == "KB-01"
    assert "retrieval:keyword-fallback" in d.flags


def test_configured_keyword_mode_is_not_flagged_as_fallback():
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="keyword")
    d = a.handle("amit.s", "My VPN keeps disconnecting every 10 minutes on my MacBook.")
    assert a.kb.mode == "keyword" and "retrieval:keyword-fallback" not in d.flags


def test_invalid_mode_rejected(cfg):
    with pytest.raises(ValueError):
        KnowledgeBase(cfg, mode="semantic-only")


def test_env_var_selects_mode(cfg, monkeypatch):
    monkeypatch.setenv("HELPDESK_RETRIEVAL", "keyword")
    assert KnowledgeBase(cfg).mode == "keyword"


# ------------------------------------------------------------------ exposure
@pytest.mark.parametrize("factory,mode,status", [(fake_factory, "hybrid", "ok"),
                                                 (broken_factory, "keyword-fallback", "degraded")])
def test_health_reports_retrieval_mode(factory, mode, status):
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="hybrid", embedder_factory=factory)
    r = TestClient(create_app(a)).get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["retrieval"]["mode"] == mode and body["status"] == status
    assert "SHOULDNOTLEAK" not in r.text


def test_health_keyword_mode():
    a = HelpdeskAssistant(Store(":memory:"), llm=NoLLM(), retrieval="keyword")
    body = TestClient(create_app(a)).get("/health").json()
    assert body["retrieval"] == {"mode": "keyword", "requested": "keyword", "model": None,
                                 "indexed_sentences": 0, "error": None}
    assert body["status"] == "ok"


@pytest.fixture
def fresh_streamlit_cache():
    """app.py caches its assistant with st.cache_resource, which lives for the whole pytest process.
    Clear it around this test so neither this test nor later AppTest runs see a stale assistant."""
    import streamlit as st

    st.cache_resource.clear()
    yield
    st.cache_resource.clear()


def test_sidebar_shows_retrieval_mode(monkeypatch, tmp_path, fresh_streamlit_cache):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("HELPDESK_RETRIEVAL", "keyword")
    monkeypatch.setenv("HELPDESK_DB", str(tmp_path / "ui.db"))
    at = AppTest.from_file(str(Path(__file__).resolve().parent.parent / "app.py"), default_timeout=60).run()
    assert not at.exception
    rendered = " ".join(str(m.value) for m in at.sidebar.markdown)
    assert "Retrieval: keyword only (configured)" in rendered


# ------------------------------------------------------------------ real model (skipped if unavailable)
@pytest.fixture(scope="module")
def real_kb():
    kb = KnowledgeBase(load_config(), mode="hybrid")
    if kb.mode != "hybrid":
        pytest.skip(f"embedding model unavailable: {kb.retrieval_error}")
    return kb


@pytest.mark.parametrize("query,article", [
    ("can't get into my account after too many tries", "KB-02"),
    ("my computer takes forever to do anything", "KB-05"),
    ("nobody can hear me in meetings", "KB-07"),
])
def test_real_model_paraphrases(real_kb, query, article):
    hit = real_kb.best(query, None)
    assert hit.article.id == article and hit.eligible and hit.confidence >= real_kb.threshold


@pytest.mark.parametrize("query,category,forbidden", [
    ("My Wi-Fi keeps dropping at home", None, "KB-01"),
    ("Is the Floor 5 printer down?", "Printing", "KB-06"),
    ("Outlook calendar is not showing meetings", "Email > Outlook", "KB-03"),
    ("my mouse is not working", None, "KB-07"),
    ("my internet tunnel keeps dying", "Network > VPN", "KB-01"),
])
def test_real_model_respects_anchors(real_kb, query, category, forbidden):
    usable = [h for h in real_kb.retrieve(query, category) if h.eligible and h.confidence >= real_kb.threshold]
    assert forbidden not in [h.article.id for h in usable]
