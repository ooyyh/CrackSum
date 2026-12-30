# -*- coding: utf-8 -*-
"""GLM（chat.z.ai）匿名上游。

用 GLM4Free 的纯 Python 客户端：guest 会话 + `generate_za_signature` 签名。
每个进程第一次请求时 initialize 一次，之后复用 token/chat_id。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, List

from .. import egress, settings
from ..egress import pool_for

POOL = pool_for("glm")
from .base import Upstream, UpstreamError, new_completion, openai_chunk, openai_done, text_of

from .glm_impl import ZChat

log = logging.getLogger("glm")

BOT: ZChat | None = None
BOT_LOCK = threading.Lock()


def _flatten(messages: List[Dict[str, Any]]) -> str:
    names = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = [f"{names.get(str(m.get('role')).lower(), 'User')}: {text_of(m.get('content'))}"
             for m in messages]
    parts.append("Assistant:")
    return "\n\n".join(parts)


def _apply_proxy(proxy: str | None) -> None:
    """glm_impl 用模块级 requests，靠环境变量把出口挂上。"""
    import os
    if proxy:
        os.environ["HTTP_PROXY"] = proxy
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["http_proxy"] = proxy
        os.environ["https_proxy"] = proxy
    else:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.pop(k, None)


def _get_bot(proxy: str | None = None) -> ZChat:
    global BOT
    with BOT_LOCK:
        if BOT is not None and getattr(BOT, "user_id", None):
            return BOT
        _apply_proxy(proxy)
        bot = ZChat()
        if proxy:
            bot.session.proxies = {"http": proxy, "https": proxy}
        bot.initialize()
        if not getattr(bot, "user_id", None):
            raise UpstreamError("glm: guest init failed", 502)
        BOT = bot
        return bot


def _reset_bot() -> None:
    global BOT
    with BOT_LOCK:
        BOT = None


class GlmUpstream(Upstream):
    _attempt = 0
    name = "glm"
    models = settings.GLM_MODELS or ["glm-5.3-flash","glm-4.7"]

    def owns(self, model: str) -> bool:
        if model in self.models:
            return True
        return model.startswith("glm")

    def _prepare(self) -> str:
        proxy = POOL.pick()
        try:
            import requests
            # glm_impl 用的是模块级 requests，靠 Session 挂代理
            _ = requests
        except Exception:
            pass
        return proxy or ""

    async def handle_chat(self, body: Dict[str, Any]):
        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise UpstreamError("messages is required", 400, "invalid_request_error")
        model = str(body.get("model") or self.models[0])
        prompt = _flatten(messages)
        stream = bool(body.get("stream"))

        GlmUpstream._attempt += 1
        proxy = None if (GlmUpstream._attempt == 1 or not POOL.working) else POOL.pick()

        def run() -> str:
            bot = _get_bot(proxy)
            if proxy:
                bot.session.proxies = {"http": proxy, "https": proxy}
            try:
                return bot.chat(prompt) or ""
            except Exception:
                _reset_bot()
                bot = _get_bot(proxy)
                if proxy:
                    bot.session.proxies = {"http": proxy, "https": proxy}
                return bot.chat(prompt) or ""

        if not stream:
            try:
                text = await asyncio.to_thread(run)
            except UpstreamError:
                raise
            except Exception as e:  # noqa: BLE001
                _reset_bot()
                raise UpstreamError(f"glm: {type(e).__name__}: {str(e)[:200]}")
            if not text:
                raise UpstreamError("empty glm response")
            return new_completion(model, text)

        return self._stream(model, run)

    async def _stream(self, model: str, run) -> AsyncIterator[str]:
        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())
        yield openai_chunk(cid, model, created, {"role": "assistant", "content": ""})
        try:
            text = await asyncio.to_thread(run)
            if text:
                step = 120
                for i in range(0, len(text), step):
                    yield openai_chunk(cid, model, created, {"content": text[i:i + step]})
        except Exception as e:  # noqa: BLE001
            yield "data: " + json.dumps({"error": {
                "message": f"glm: {type(e).__name__}: {str(e)[:160]}",
                "type": "upstream_error"}}, ensure_ascii=False) + "\n\n"
        finally:
            yield openai_chunk(cid, model, created, {}, "stop")
            yield openai_done()
