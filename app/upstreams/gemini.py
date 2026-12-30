# -*- coding: utf-8 -*-
"""Gemini Web 匿名上游。

直接用 gemini_web2api 的 Python 实现（StreamGenerate 协议）。
机房 IP 直连会被判 1007「no permission」，所以走全局出口池，失败换下一条。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from .. import egress, settings
from .base import Upstream, UpstreamError, new_completion, openai_chunk, openai_done, text_of

from .gemini_impl import gemini as g
from .gemini_impl.config import CONFIG, load_config
from .gemini_impl.models import MODELS, resolve_model

log = logging.getLogger("gemini")

try:
    load_config()
except Exception:
    pass

# gemini_impl 里 create_default_context/httpx.Client 都是进程级缓存，
# 换出口时必须重置，否则一直用第一个代理。
_IMPL_LOCK = threading.Lock()


def _flatten(messages: List[Dict[str, Any]]) -> str:
    names = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = [f"{names.get(str(m.get('role')).lower(), 'User')}: {text_of(m.get('content'))}"
             for m in messages]
    parts.append("Assistant:")
    return "\n\n".join(parts)


def _bind_proxy(proxy: Optional[str]) -> None:
    """把出口绑到 gemini_impl，并清掉它缓存的 client。"""
    with _IMPL_LOCK:
        CONFIG["proxy"] = proxy or None
        CONFIG["retry_attempts"] = 1
        g._httpx_client = None


class GeminiUpstream(Upstream):
    name = "gemini"
    models = list(MODELS.keys())

    def owns(self, model: str) -> bool:
        if model in self.models:
            return True
        return model.startswith("gemini")

    def _candidates(self, n: int = 3) -> List[Optional[str]]:
        out: List[Optional[str]] = []
        for _ in range(n):
            px = egress.POOL.pick()
            if px and px not in out:
                out.append(px)
        if not out:
            out = [None]
        return out

    def _call(self, prompt: str, mode: int, think: int, extra):
        """按候选出口依次尝试，返回 (text, proxy)。"""
        last_err: Optional[Exception] = None
        for proxy in self._candidates(3):
            _bind_proxy(proxy)
            try:
                text = g.generate(prompt, mode, think, None, extra)
            except Exception as e:  # noqa: BLE001
                last_err = e
                if proxy:
                    egress.POOL.mark_bad(proxy, 120)
                continue
            if text:
                if proxy:
                    egress.POOL.mark_good(proxy)
                return text, proxy
            # 空响应 = 上游拒答（1007 之类），换出口
            if proxy:
                egress.POOL.mark_bad(proxy, 300)
        if last_err is not None:
            raise UpstreamError(f"gemini: {type(last_err).__name__}: {str(last_err)[:200]}")
        raise UpstreamError("gemini: all egress attempts returned empty")

    async def handle_chat(self, body: Dict[str, Any]):
        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise UpstreamError("messages is required", 400, "invalid_request_error")

        model_name = str(body.get("model") or CONFIG.get("default_model") or "gemini-3.6-flash")
        _name, mode, think, err, extra = resolve_model(model_name)
        if err or mode is None:
            raise UpstreamError(str(err or "unknown model"), 400, "invalid_request_error")

        prompt = _flatten(messages)
        if not body.get("stream"):
            text, _px = await asyncio.to_thread(self._call, prompt, mode, think, extra)
            return new_completion(model_name, text)
        return self._stream(model_name, prompt, mode, think, extra)

    async def _stream(self, model_name, prompt, mode, think, extra) -> AsyncIterator[str]:
        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())
        yield openai_chunk(cid, model_name, created, {"role": "assistant", "content": ""})
        try:
            text, _px = await asyncio.to_thread(self._call, prompt, mode, think, extra)
            step = 160
            for i in range(0, len(text), step):
                yield openai_chunk(cid, model_name, created, {"content": text[i:i + step]})
        except Exception as e:  # noqa: BLE001
            yield "data: " + json.dumps({"error": {
                "message": f"gemini: {type(e).__name__}: {str(e)[:160]}",
                "type": "upstream_error"}}, ensure_ascii=False) + "\n\n"
        finally:
            yield openai_chunk(cid, model_name, created, {}, "stop")
            yield openai_done()
