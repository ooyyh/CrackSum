"""上游注册表：新增一个上游只需在这里登记。"""
from __future__ import annotations

from typing import Dict, List, Optional

from .. import settings
from .base import Upstream, UpstreamError, new_completion, openai_chunk, openai_done, text_of
from .qwen import QwenUpstream
from .alice import AliceUpstream
from .nomask import NomaskUpstream
from .faceb import FacebUpstream
from .chatgpt import ChatgptUpstream
from .kilo import KiloUpstream
from .gemini import GeminiUpstream
from .glm import GlmUpstream

_REGISTRY: List[Upstream] = []


def bootstrap() -> List[Upstream]:
    global _REGISTRY
    _REGISTRY = []
    if settings.ENABLE_QWEN:
        QwenUpstream.bootstrap()
        _REGISTRY.append(QwenUpstream())
    if settings.ENABLE_ALICE:
        AliceUpstream.bootstrap()
        _REGISTRY.append(AliceUpstream())
    if settings.ENABLE_NOMASK:
        _REGISTRY.append(NomaskUpstream())
    if settings.ENABLE_FACEB:
        FacebUpstream.bootstrap()
        _REGISTRY.append(FacebUpstream())
    if settings.ENABLE_CHATGPT:
        _REGISTRY.append(ChatgptUpstream())
    if settings.ENABLE_KILO:
        _REGISTRY.append(KiloUpstream())
    if settings.ENABLE_GEMINI:
        _REGISTRY.append(GeminiUpstream())
    if settings.ENABLE_GLM:
        _REGISTRY.append(GlmUpstream())
    return _REGISTRY


def all_upstreams() -> List[Upstream]:
    return _REGISTRY


def route(model: str) -> Optional[Upstream]:
    for u in _REGISTRY:
        if u.owns(model):
            return u
    m = (model or "").lower()
    for u in _REGISTRY:
        if m.startswith(u.name):
            return u
    return _REGISTRY[0] if _REGISTRY else None


def models() -> List[Dict]:
    out: List[Dict] = []
    for u in _REGISTRY:
        for m in u.models:
            out.append({"id": m, "object": "model", "owned_by": u.name})
    return out


__all__ = ["bootstrap", "all_upstreams", "route", "models", "Upstream", "UpstreamError",
           "new_completion", "openai_chunk", "openai_done", "text_of"]
