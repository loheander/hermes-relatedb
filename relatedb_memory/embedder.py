"""Local vector embedding pipeline using fastembed.

See ADR-0006. This is the only module in ``relatedb_memory`` that imports
``fastembed``.
"""

from __future__ import annotations

import hashlib
import math
import struct
import threading
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from .config import DEFAULT_EMBEDDING_MODEL

DEFAULT_EMBEDDING_DIM = 384

_MODEL_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, Any] = {}
_EMBEDDER_CACHE: dict[str, FastEmbedEmbedder] = {}


#: Longest text, in characters, embedded as one vector. ``bge-small-en-v1.5`` reads at most 512 tokens
#: and silently drops the rest; 1200 characters stay under that even at about 2.5 characters per token
#: (code, URLs, non-English text), so no captured text is cut (ADR-0020).
MAX_EMBED_CHARS = 1200

_BREAKS = ("\n\n", "\n", ". ", "? ", "! ", " ")


def chunk_text(text: str, max_chars: int = MAX_EMBED_CHARS) -> list[str]:
    """Split ``text`` into pieces of at most ``max_chars`` characters, preferring paragraph,
    line, sentence and word boundaries. Concatenating the pieces gives ``text`` back; a text
    that already fits is returned whole (empty text gives ``[]``).
    """
    if max_chars < 1:
        raise ValueError(f"max_chars must be a positive integer, got {max_chars!r}")
    if not text:
        return []
    pieces: list[str] = []
    rest = text
    while len(rest) > max_chars:
        window = rest[:max_chars]
        cut = 0
        for sep in _BREAKS:
            at = window.rfind(sep)
            if at > max_chars // 2:
                cut = at + len(sep)
                break
        if cut == 0:
            cut = max_chars
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


@runtime_checkable
class Embedder(Protocol):
    """Protocol implemented by local and test embedders."""

    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_one(self, text: str) -> list[float]: ...

    def embed_query(self, text: str) -> list[float]: ...


def _warmup_numpy() -> Any:
    """Import numpy via Hermes's warm-up contract when available."""
    try:
        from agent.memory_provider import import_memory_provider_module
    except ImportError:
        import numpy as np

        return np
    return import_memory_provider_module("numpy")


def format_vector(values: Sequence[float] | Any, expected_dim: int | None = None) -> list[float]:
    """Convert an embedding array/sequence to a ``FLOAT32``-compatible ``list[float]``."""
    if hasattr(values, "tolist"):
        raw = values.tolist()
    else:
        raw = list(values)
    # Round-trip through float32 so values match Relate FLOAT32 storage precision.
    vec = [struct.unpack("!f", struct.pack("!f", float(x)))[0] for x in raw]
    if expected_dim is not None and len(vec) != expected_dim:
        raise ValueError(f"Expected embedding of dimension {expected_dim}, got {len(vec)}")
    return vec


def _load_fastembed_model(model_name: str) -> Any:
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(model_name)
        if cached is not None:
            return cached
        _warmup_numpy()
        from fastembed import TextEmbedding

        model = TextEmbedding(model_name=model_name)
        _MODEL_CACHE[model_name] = model
        return model


class FastEmbedEmbedder:
    """Lazy, thread-safe wrapper around ``fastembed.TextEmbedding``."""

    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL) -> None:
        self.model_name = model_name
        self._dim: int | None = None

    @property
    def dim(self) -> int:
        if self._dim is None:
            model = _load_fastembed_model(self.model_name)
            dim = getattr(model, "dim", None)
            if dim is None:
                sample = next(iter(model.embed(["dimension probe"])))
                dim = len(sample)
            self._dim = int(dim)
        return self._dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        model = _load_fastembed_model(self.model_name)
        encoded = list(model.embed(items))
        expected = self.dim
        return [format_vector(row, expected_dim=expected) for row in encoded]

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]

    def embed_query(self, text: str) -> list[float]:
        model = _load_fastembed_model(self.model_name)
        if hasattr(model, "query_embed"):
            encoded = list(model.query_embed([text]))
            return format_vector(encoded[0], expected_dim=self.dim)
        return self.embed_one(text)


class FakeEmbedder:
    """Deterministic, zero-network embedder for unit and integration tests."""

    def __init__(self, dim: int = DEFAULT_EMBEDDING_DIM) -> None:
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
            raise ValueError(f"dim must be a positive integer, got {dim!r}")
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]

    def embed_one(self, text: str) -> list[float]:
        raw: list[float] = []
        counter = 0
        while len(raw) < self._dim:
            digest = hashlib.sha256(f"{counter}:{text}".encode("utf-8")).digest()
            for i in range(0, len(digest), 4):
                if len(raw) >= self._dim:
                    break
                word = int.from_bytes(digest[i : i + 4], "big", signed=False)
                raw.append((word / 0xFFFFFFFF) * 2.0 - 1.0)
            counter += 1
        norm = math.sqrt(sum(v * v for v in raw)) or 1.0
        return format_vector([v / norm for v in raw], expected_dim=self._dim)

    def embed_query(self, text: str) -> list[float]:
        return self.embed_one(text)


def get_embedder(model_name: str = DEFAULT_EMBEDDING_MODEL) -> FastEmbedEmbedder:
    """Return a cached ``FastEmbedEmbedder`` for ``model_name``."""
    with _MODEL_LOCK:
        embedder = _EMBEDDER_CACHE.get(model_name)
        if embedder is None:
            embedder = FastEmbedEmbedder(model_name)
            _EMBEDDER_CACHE[model_name] = embedder
        return embedder
