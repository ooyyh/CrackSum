# -*- coding: utf-8 -*-
"""ChatGPT（Android 匿名）上游。

复用 chatgpt_client.ChatGPTSession / SessionPool：
- 匿名走 /backend-anon/，每个 device_id 有消息额度
- 多轮由 SessionPool 按历史哈希保持同一会话树
- 出口统一走 app.egress.POOL
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from .. import settings
from .base import Upstream, UpstreamError, new_completion, openai_chunk, openai_done, text_of
from .chatgpt_client import ChatGPTSession, SessionPool, fetch_anon_models, QuotaExceededError

log = logging.getLogger("chatgpt")

DEFAULT_MODEL = "auto"


class ChatgptUpstream(Upstream):
    name = "chatgpt"
    models = [DEFAULT_MODEL]

    def __init__(self) -> None:
        self.pool = SessionPool()
        self._loaded = False

    @classmethod
    def bootstrap(cls) -> None:
        pass

    async def _ensure_models(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            ms = await fetch_anon_models()
            ids = []
            for m in ms or []:
                slug = m.get("slug") or m.get("id") or m.get("model")
                if slug and slug not in ids:
                    ids.append(slug)
            if ids:
                self.models = ids[:24]
                log.info("chatgpt models: %s", self.models[:6])
        except Exception as e:  # noqa: BLE001
            log.warning("fetch anon models failed: %s", e)

    async def list_models(self) -> List[Dict[str, Any]]:
        await self._ensure_models()
        return await super().list_models()

    def owns(self, model: str) -> bool:
        if model in self.models:
            return True
        return model.startswith(("gpt-", "o1", "o3", "o4", "chatgpt"))

    async def handle_chat(self, body: Dict[str, Any]):
        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise UpstreamError("messages is required", 400, "invalid_request_error")
        await self._ensure_models()

        stream = bool(body.get("stream"))
        model = str(body.get("model") or DEFAULT_MODEL)

        last = ""
        for m in reversed(messages):
            if str(m.get("role")).lower() == "user":
                last = text_of(m.get("content"))
                break
        if not last:
            raise UpstreamError("no user message", 400, "invalid_request_error")

        system_prompt = ""
        for m in messages:
            if str(m.get("role")).lower() == "system":
                system_prompt += text_of(m.get("content")) + "\n"

        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())

        try:
            _key, session = await self.pool.get(messages, system_prompt=system_prompt.strip())
            resolved = ChatGPTSession._resolve_model(model)
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(f"session init failed: {type(e).__name__}: {str(e)[:120]}")

        if not stream:
            parts: List[str] = []
            try:
                async for frag in session.stream_message(last, model=resolved):
                    if frag:
                        parts.append(frag)
            except QuotaExceededError as e:
                raise UpstreamError(f"quota exceeded: {e}", 429, "rate_limit_error")
            except Exception as e:  # noqa: BLE001
                raise UpstreamError(f"{type(e).__name__}: {str(e)[:200]}")
            text = "".join(parts)
            if not text:
                raise UpstreamError("empty upstream response")
            return new_completion(model, text)

        return self._stream(session, last, resolved, model, cid, created)

    async def _stream(self, session, last, resolved, model, cid, created) -> AsyncIterator[str]:
        yield openai_chunk(cid, model, created, {"role": "assistant", "content": ""})
        try:
            async for frag in session.stream_message(last, model=resolved):
                if frag:
                    yield openai_chunk(cid, model, created, {"content": frag})
        except QuotaExceededError as e:
            yield "data: " + json.dumps({"error": {
                "message": f"quota exceeded: {e}", "type": "rate_limit_error"}},
                ensure_ascii=False) + "\n\n"
        except Exception as e:  # noqa: BLE001
            yield "data: " + json.dumps({"error": {
                "message": f"{type(e).__name__}: {str(e)[:200]}", "type": "upstream_error"}},
                ensure_ascii=False) + "\n\n"
        finally:
            yield openai_chunk(cid, model, created, {}, "stop")
            yield openai_done()
