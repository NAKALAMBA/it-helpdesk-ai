"""Local sentence embeddings + vector index for hybrid retrieval.

- Model: BAAI/bge-small-en-v1.5 via fastembed (ONNX Runtime, no PyTorch). 384-dim, ~63 MB
  quantized model, downloaded once to HELPDESK_MODEL_DIR (default data/models).
- Index: FAISS IndexFlatIP over L2-normalised vectors (= exact cosine similarity).
- Only sanitized KB sentences are ever indexed; KnowledgeBase decides what goes in.

Everything here is optional. If fastembed / faiss / the model cannot be loaded (offline,
install failure, DLL problem), load_embedder() raises and KnowledgeBase falls back to
keyword-only retrieval.
"""
from __future__ import annotations

import contextlib
import logging
import os
from functools import lru_cache
from typing import Protocol

import numpy as np

from .config import ROOT

log = logging.getLogger("helpdesk.embeddings")

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"


def model_dir() -> str:
    return os.environ.get("HELPDESK_MODEL_DIR", str(ROOT / "data" / "models"))


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> np.ndarray: ...


def _normalise(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype="float32")
    n = np.linalg.norm(v, axis=1, keepdims=True)
    return v / np.where(n == 0, 1.0, n)


@contextlib.contextmanager
def _os_trust_store():
    """Verify HTTPS against the OS certificate store while the model downloads.

    Needed on machines behind TLS-inspecting proxies / antivirus, where Python's bundled
    CA list fails. Verification stays ON; it only changes which roots are trusted.
    No-op if the optional `truststore` package is not installed.
    """
    try:
        import truststore
    except ImportError:
        yield
        return
    truststore.inject_into_ssl()
    try:
        yield
    finally:
        truststore.extract_from_ssl()


class FastEmbedder:
    def __init__(self, model: str = DEFAULT_MODEL, cache_dir: str | None = None):
        from fastembed import TextEmbedding  # optional dependency

        with _os_trust_store():
            self._model = TextEmbedding(model, cache_dir=cache_dir or model_dir())
        self.name = f"fastembed:{model}"

    def embed(self, texts: list[str]) -> np.ndarray:
        return _normalise(np.array(list(self._model.embed(texts))))


@lru_cache(maxsize=4)
def load_embedder(model: str = DEFAULT_MODEL) -> FastEmbedder:
    """Load once per process (tests and the API share it). Raises on any failure."""
    return FastEmbedder(model)


class VectorIndex:
    """Exact cosine search over a small set of passages (FAISS inner product)."""

    def __init__(self, embedder: Embedder, texts: list[str], owners: list[str]):
        import faiss  # optional dependency

        if len(texts) != len(owners):
            raise ValueError("texts and owners must align")
        self.embedder = embedder
        self.texts = list(texts)
        self.owners = list(owners)
        vecs = embedder.embed(self.texts)
        self.dim = int(vecs.shape[1])
        self._index = faiss.IndexFlatIP(self.dim)
        self._index.add(vecs)

    def __len__(self) -> int:
        return len(self.texts)

    def best_per_owner(self, query_vec: np.ndarray) -> dict[str, float]:
        """Max cosine similarity between the query and each owner's passages."""
        scores, idx = self._index.search(query_vec.reshape(1, -1).astype("float32"), len(self.texts))
        best: dict[str, float] = {}
        for s, i in zip(scores[0], idx[0]):
            if i < 0:
                continue
            owner = self.owners[i]
            best[owner] = max(best.get(owner, -1.0), float(s))
        return best


if __name__ == "__main__":
    # Pre-download / verify the embedding model before a demo:  python -m helpdesk.embeddings
    import time

    t0 = time.perf_counter()
    emb = load_embedder()
    vec = emb.embed(["warm-up sentence"])
    print(f"OK: {emb.name} ready in {model_dir()} ({vec.shape[1]}-dim, {time.perf_counter() - t0:.1f} s)")
