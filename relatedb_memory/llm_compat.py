"""Adapters between Dream Mode and the Hermes ``PluginLlm`` facade (#121).

Hermes v1.0.0 loads a memory provider with a collector as ``ctx`` that forwards only ``register_*``
calls to the real ``PluginContext``, so ``ctx.llm`` is missing there, and ``PluginLlm`` accepts only
``text`` and ``image`` input blocks. Both gaps are closed here, without touching the host.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any


def get_llm(ctx: Any) -> Any:
    """The ``llm`` facade of ``ctx``, or of the real plugin context behind a memory-provider collector."""
    try:
        return ctx.llm
    except AttributeError:
        pass
    factory = getattr(ctx, "_plugin_context", None)  # the Hermes collector's real PluginContext
    if callable(factory):
        return factory().llm
    raise AttributeError("llm")


def text_blocks(items: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """One ``text`` block per item: the item as a JSON object, so its ``id``, ``type`` and ``text`` survive."""
    return [{"type": "text", "text": json.dumps(dict(item), ensure_ascii=False)} for item in items]
