# -*- coding: utf-8 -*-
"""GLM（chat.z.ai）匿名上游。

用 GLM4Free 的纯 Python 客户端：guest 会话 + `generate_za_signature` 签名。
每个进程第一次请求时 initialize 一次，之后复用 token/chat_id。
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, List

from .. import egress, settings
from ..egress import pool_for

POOL = pool_for("zai")
from .base import Upstream, UpstreamError, new_completion, openai_chunk, openai_done, text_of

from .glm_impl import ZChat

log = logging.getLogger("glm")

BOT: ZChat | None = None
BOT_LOCK = threading.Lock()

# z.ai 的 guest 一条就废，所以用会话池：现取现用，后台补
BOTS: List[ZChat] = []
BOTS_LOCK = threading.Lock()
BOT_POOL = int(__import__("os").environ.get("ZAI_GUEST_POOL", "3"))
_bot_refilling = False

# --- captcha_verify_param 池子 -------------------------------------------------
# 每次请求要一个新的 param（solver.js 一次几秒），所以用后台线程预取，
# 请求直接取现成的；取完立刻补一个。
from .glm_captcha import solve_param, solver_ready

PARAMS: List[str] = []
PARAMS_LOCK = threading.Lock()
# 预取会让 param 变旧（z.ai 侧有 TTL），默认现算
PARAM_WANT = int(__import__("os").environ.get("ZAI_PARAM_POOL", "0"))
_refilling = False


def _take_param() -> str:
    with PARAMS_LOCK:
        if PARAMS:
            return PARAMS.pop(0)
    # 池子空了就现场算
    return solve_param()


def _refill() -> None:
    global _refilling
    with PARAMS_LOCK:
        if _refilling:
            return
        need = PARAM_WANT - len(PARAMS)
        _refilling = True
    try:
        while need > 0:
            p = solve_param()
            with PARAMS_LOCK:
                PARAMS.append(p)
            need -= 1
    except Exception as e:  # noqa: BLE001
        log.warning("glm captcha prefetch failed: %s", str(e)[:120])
    finally:
        with PARAMS_LOCK:
            _refilling = False


def warm_params() -> None:
    if not solver_ready():
        return
    threading.Thread(target=_refill, daemon=True).start()


def _flatten(messages: List[Dict[str, Any]]) -> str:
    names = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = [f"{names.get(str(m.get('role')).lower(), 'User')}: {text_of(m.get('content'))}"
             for m in messages]
    parts.append("Assistant:")
    return "\n\n".join(parts)


def _apply_proxy(proxy: str | None) -> None:
    """不要动全局 env（会污染别的上游）；出口只挂在 bot.session 上。"""
    return None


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


def _new_bot(proxy: str | None) -> ZChat:
    bot = ZChat()
    if proxy:
        bot.session.proxies = {"http": proxy, "https": proxy}
    bot.initialize()
    if not getattr(bot, "user_id", None):
        raise UpstreamError("glm: guest init failed", 502)
    return bot


def _take_bot(proxy: str | None) -> ZChat:
    with BOTS_LOCK:
        if BOTS:
            return BOTS.pop(0)
    return _new_bot(proxy)


def _refill_bots(proxy: str | None) -> None:
    global _bot_refilling
    with BOTS_LOCK:
        if _bot_refilling:
            return
        need = BOT_POOL - len(BOTS)
        _bot_refilling = True
    try:
        while need > 0:
            try:
                b = _new_bot(proxy)
            except Exception as e:  # noqa: BLE001
                log.warning("glm guest prefetch failed: %s", str(e)[:100])
                break
            with BOTS_LOCK:
                BOTS.append(b)
            need -= 1
    finally:
        with BOTS_LOCK:
            _bot_refilling = False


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

        # z.ai 对机房 IP 限流（guest 只能建一次）：优先用专用出口，其次池子
        proxy = (settings.ZAI_PROXY or POOL.pick()) if settings.ZAI_PROXY else POOL.pick()

        def run() -> str:
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    bot = _take_bot(proxy)
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    continue
                # 后台补一个
                threading.Thread(target=_refill_bots, args=(proxy,), daemon=True).start()
                try:
                    bot.captcha_param = _take_param()
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    continue
                try:
                    text = bot.chat(prompt) or ""
                    if text.strip():
                        return text
                    last_err = RuntimeError("zai returned empty answer")
                except Exception as e:  # noqa: BLE001
                    last_err = e
                # guest 会话用完即弃（下一个请求换新 guest）
            raise last_err or RuntimeError("glm failed")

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

        self._pending_prompt = prompt
        # 允许按请求覆盖思考强度（low / high / max）
        eff = str(body.get("reasoning_effort") or "").strip().lower()
        self._pending_effort = eff if eff in ("low", "high", "max") else ""
        return self._stream(model, run)

    async def _stream(self, model: str, run) -> AsyncIterator[str]:
        """真流式：worker 线程产出增量，事件循环用 asyncio.Queue 非阻塞地转发。"""
        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())
        yield openai_chunk(cid, model, created, {"role": "assistant", "content": ""})

        proxy = settings.ZAI_PROXY or POOL.pick()
        prompt = self._pending_prompt
        loop = asyncio.get_running_loop()
        q: "asyncio.Queue" = asyncio.Queue()
        DONE = object()

        def worker() -> None:
            try:
                bot = _take_bot(proxy)
                threading.Thread(target=_refill_bots, args=(proxy,), daemon=True).start()
                bot.captcha_param = _take_param()
                if getattr(self, "_pending_effort", ""):
                    bot.effort_override = self._pending_effort
                for delta in bot.chat_deltas(prompt):
                    loop.call_soon_threadsafe(q.put_nowait, delta)
                loop.call_soon_threadsafe(q.put_nowait, DONE)
            except Exception as e:  # noqa: BLE001
                loop.call_soon_threadsafe(q.put_nowait, e)

        threading.Thread(target=worker, daemon=True).start()

        emitted = 0
        last_ping = time.time()
        while True:
            try:
                item = await asyncio.wait_for(q.get(), timeout=2.0)
            except asyncio.TimeoutError:
                if time.time() - last_ping > 5:
                    last_ping = time.time()
                    yield openai_chunk(cid, model, created, {"content": ""})
                continue
            if item is DONE:
                break
            if isinstance(item, Exception):
                if emitted == 0:
                    yield "data: " + json.dumps({
                        "error": {"message": f"glm: {type(item).__name__}: {str(item)[:160]}",
                                  "type": "upstream_error"}}, ensure_ascii=False) + "\n\n"
                break
            if item:
                kind, text = item if isinstance(item, tuple) else ("answer", item)
                emitted += len(text)
                last_ping = time.time()
                if kind == "think":
                    yield openai_chunk(cid, model, created, {"reasoning_content": text})
                else:
                    yield openai_chunk(cid, model, created, {"content": text})

        yield openai_chunk(cid, model, created, {}, "stop")
        yield openai_done()
