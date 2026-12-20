"""Semantic similarity for reuse-first catalog matching.

``CatalogService.match`` scores a request against each workflow by its words.
That cannot connect "driving directions from Zurich to Bern" to
``RouteViaAPI``: they share no word. An embedding model can. This module
supplies one, optionally:

- ``default_embedder()`` returns a local model (fastembed, ONNX, no torch) or
  ``None`` when the optional dependency is absent or disabled
  (``FW_CATALOG_SEMANTIC=0``). Text never leaves the machine; the model
  weights are downloaded once.
- ``similarities(embedder, request, texts)`` returns the cosine similarity of
  the request to each text, caching passage vectors per process by content.

Similarity alone does not decide reuse: measured on the eval set
(docs/architecture/catalog-match-eval.md), right answers to paraphrases score
0.57-0.83 and requests nothing answers reach 0.68, so it is blended with the
word coverage in ``match``, never used on its own.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
from typing import Any, Protocol

log = logging.getLogger(__name__)

#: The default model: small (about 67 MB), English, and the calibration below
#: (``SIM_FLOOR`` / ``SIM_CEIL``) was measured with it. Another model needs
#: its own calibration, so changing it means re-running the eval.
DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"


class Embedder(Protocol):
    """What ``match`` needs from a model: unit-free vectors for a query and for
    passages. ``name`` keys the passage cache."""

    name: str

    def embed_query(self, text: str) -> list[float]: ...

    def embed_passages(self, texts: list[str]) -> list[list[float]]: ...


class FastEmbedder:
    """A local fastembed model."""

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        from fastembed import TextEmbedding

        self.name = model
        self._model = TextEmbedding(model)

    def embed_query(self, text: str) -> list[float]:
        return [float(x) for x in next(iter(self._model.query_embed([text])))]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [[float(x) for x in v] for v in self._model.passage_embed(texts)]


_DEFAULT: Any = None
_LOADED = False


def default_embedder() -> Embedder | None:
    """The process-wide embedder, loaded on first use; ``None`` when semantic
    matching is off or unavailable. A load failure is logged once, with the
    reason, and matching continues on words alone (the result says which)."""
    global _DEFAULT, _LOADED
    if os.environ.get("FW_CATALOG_SEMANTIC", "1").strip().lower() in ("0", "off", "false", "no"):
        return None
    if not _LOADED:
        _LOADED = True
        model = os.environ.get("FW_CATALOG_EMBED_MODEL", DEFAULT_MODEL)
        try:
            _DEFAULT = FastEmbedder(model)
        except ImportError:
            log.info("catalog semantic matching off: fastembed is not installed")
        except Exception as e:  # noqa: BLE001 - a missing model must not break match
            log.warning("catalog semantic matching off: could not load %s: %s", model, e)
    return _DEFAULT


_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^A-Za-z0-9]+", " ", _CAMEL_RE.sub(" ", text or "")).split())


def entry_text(slug: str, title: str, summary: str, description: str, tags: list[str]) -> str:
    """What a workflow is, as one passage: its name in words first (the last
    part of a qualified slug says what it does), then its prose and tags."""
    name = _words(slug.rsplit(".", 1)[-1])
    parts = [name, _words(slug), summary or "", description or "", ", ".join(tags or [])]
    if title and title != slug:
        parts.insert(1, title)
    return ". ".join(p for p in parts if p)


_CACHE: dict[tuple[str, str], list[float]] = {}


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def similarities(embedder: Embedder, request: str, texts: list[str]) -> list[float]:
    """Cosine similarity of ``request`` to each of ``texts``."""
    keys = [hashlib.sha256(t.encode()).hexdigest() for t in texts]
    missing = [(k, t) for k, t in zip(keys, texts) if (embedder.name, k) not in _CACHE]
    if missing:
        for (k, _), v in zip(missing, embedder.embed_passages([t for _, t in missing])):
            _CACHE[(embedder.name, k)] = _unit(v)
    q = _unit(embedder.embed_query(request))
    return [sum(a * b for a, b in zip(q, _CACHE[(embedder.name, k)])) for k in keys]


#: Calibration of the default model: a similarity at or below SIM_FLOOR adds
#: nothing, at SIM_CEIL it counts as full coverage. Measured on the eval set,
#: where requests nothing answers top out near 0.68 and literal requests score
#: about 0.73-0.86 against their workflow.
SIM_FLOOR = 0.5
SIM_CEIL = 0.85


def scaled(sim: float) -> float:
    """A similarity on the 0-1 scale of word coverage."""
    return max(0.0, min(1.0, (sim - SIM_FLOOR) / (SIM_CEIL - SIM_FLOOR)))
