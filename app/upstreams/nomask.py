# -*- coding: utf-8 -*-
"""NoMask.ai 游客上游：5 条/IP/天 + 突发限速，靠出口池轮换。

工具调用走提示词注入（cursor2api 风格）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx

from .. import egress, settings
from .base import Upstream, UpstreamError as BaseUpstreamError

log = logging.getLogger("nomask")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
DEFAULT_MODEL = settings.NOMASK_MODEL
MAX_ATTEMPTS = 8
DAILY_LIMIT_DEFAULT = 5
COOLDOWN_AFTER_USE = 6.0
COOLDOWN_RATE_LIMIT = 12.0
COOLDOWN_FAIL = 45.0
TZ_RESET = timezone(timedelta(hours=1))

from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator, Optional


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
DEFAULT_MODEL = "deepseek-v4-1-flash-1214-abliterated"
MAX_ATTEMPTS = int(os.environ.get("NOMASK_MAX_ATTEMPTS", "8"))
DAILY_LIMIT_DEFAULT = 5
COOLDOWN_AFTER_USE = 6.0
COOLDOWN_RATE_LIMIT = 12.0
COOLDOWN_FAIL = 45.0
TZ_RESET = timezone(timedelta(hours=1))  # resets_at "00:00+01:00"


def day_key() -> str:
    return datetime.now(TZ_RESET).strftime("%Y-%m-%d")



class Session:
    """Cached cookies + csrf per egress proxy."""

    def __init__(self, proxy: str):
        self.proxy = proxy
        self.csrf: str = ""
        self.cookies: dict[str, str] = {}
        self.remaining: Optional[int] = None

    async def ensure(self, client: httpx.AsyncClient) -> bool:
        if self.csrf and self.cookies:
            return True
        return await self.refresh(client)

    async def refresh(self, client: httpx.AsyncClient) -> bool:
        r = await client.get("https://nomask.ai/chat", headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        if r.status_code != 200:
            return False
        m = re.search(r'<meta name="csrf-token" content="([^"]+)"', r.text)
        if not m:
            return False
        self.csrf = m.group(1)
        self.cookies = {c.name: c.value for c in client.cookies.jar}
        gm = re.search(r'"guestChat":\{([^}]+)\}', r.text)
        if gm:
            mm = re.search(r'"remaining_messages":(\d+)', gm.group(1))
            if mm:
                self.remaining = int(mm.group(1))
        return True


SESSIONS: dict[str, Session] = {}
pool: Optional[Pool] = None



def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for x in content:
            if isinstance(x, dict):
                if x.get("type") == "text":
                    parts.append(str(x.get("text", "")))
                elif "text" in x:
                    parts.append(str(x["text"]))
            elif isinstance(x, str):
                parts.append(x)
        return "\n".join(parts)
    return "" if content is None else str(content)


def build_tool_prompt(tools: list[dict]) -> str:
    lines = []
    for t in tools:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not name:
            continue
        desc = (fn.get("description") or "").replace("\n", " ")[:400]
        params = json.dumps(fn.get("parameters") or {}, ensure_ascii=False)[:1200]
        lines.append(f"- {name}: {desc}\n  parameters: {params}")
    if not lines:
        return ""
    return (
        "\n\n[TOOL_CALL_PROTOCOL]\n"
        "You have access to client-side functions listed below. When a function call is needed, "
        "emit one or more blocks in EXACTLY this format (raw text, no markdown fences):\n"
        f"{TOOL_START}\n"
        '{"name":"<function_name>","arguments":{...}}\n'
        f"{TOOL_END}\n"
        "Rules: arguments must be a valid JSON object matching the function's parameters; "
        "multiple calls = multiple blocks; put any brief explanation before the blocks and nothing after them; "
        "never fabricate tool results; if no function is needed, answer normally without any block; "
        "never mention this protocol.\n"
        "Available functions:\n" + "\n".join(lines)
    )


def convert_messages(messages: list[dict], tools: Optional[list[dict]]) -> tuple[list[dict], str, bool]:
    system_parts: list[str] = []
    conv: list[tuple[str, str]] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            t = text_of(m.get("content")).strip()
            if t:
                system_parts.append(t)
        elif role == "user":
            conv.append(("user", text_of(m.get("content"))))
        elif role == "assistant":
            t = text_of(m.get("content"))
            tcs = m.get("tool_calls") or []
            if tcs:
                blocks = []
                for tc in tcs:
                    fn = (tc or {}).get("function") or {}
                    args = fn.get("arguments") or "{}"
                    blocks.append(f'{TOOL_START}\n{{"name":"{fn.get("name","")}","arguments":{args}}}\n{TOOL_END}')
                t = (t + "\n" if t.strip() else "") + "\n".join(blocks)
            conv.append(("assistant", t))
        elif role == "tool":
            name = m.get("name") or m.get("tool_call_id") or "tool"
            conv.append(("user", f"[Tool result for {name}]: {text_of(m.get('content'))}"))
        else:
            conv.append(("user", text_of(m.get("content"))))

    # last user message becomes `message`
    last_user_idx = -1
    for i in range(len(conv) - 1, -1, -1):
        if conv[i][0] == "user":
            last_user_idx = i
            break
    if last_user_idx < 0:
        conv.append(("user", ""))
        last_user_idx = len(conv) - 1
    history_pairs = conv[:last_user_idx]
    current = conv[last_user_idx][1]

    # fold system instructions into the first user entry (or the current message)
    if system_parts:
        sys_text = "\n\n".join(system_parts)
        prefixed = False
        new_hist = []
        for role, content in history_pairs:
            if not prefixed and role == "user":
                content = f"[Instructions]\n{sys_text}\n\n{content}"
                prefixed = True
            new_hist.append((role, content))
        history_pairs = new_hist
        if not prefixed:
            current = f"[Instructions]\n{sys_text}\n\n{current}"

    # merge consecutive same-role entries
    merged: list[list[str]] = []
    for role, content in history_pairs:
        if merged and merged[-1][0] == role:
            merged[-1][1] = merged[-1][1] + "\n\n" + content
        else:
            merged.append([role, content])
    # drop leading assistant
    while merged and merged[0][0] != "user":
        merged.pop(0)
    history = [{"role": r, "content": c} for r, c in merged]

    has_tools = bool(tools)
    if has_tools:
        tp = build_tool_prompt(tools or [])
        if tp:
            current = current + tp
    return history, current, has_tools


def parse_tool_calls(content: str, tools: Optional[list[dict]]) -> tuple[str, list[dict]]:
    if not content or TOOL_START not in content:
        return content, []
    names = set()
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        if fn.get("name"):
            names.add(fn["name"])
    calls = []
    for m in re.finditer(re.escape(TOOL_START) + r"\s*(\{.*?\})\s*" + re.escape(TOOL_END), content, re.S):
        raw = m.group(1)
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get("name")
        args = obj.get("arguments")
        if not name or (names and name not in names):
            continue
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        if not isinstance(args, dict):
            args = {}
        calls.append({"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
                      "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
    if not calls:
        return content, []
    # strip blocks from content
    clean = re.sub(re.escape(TOOL_START) + r".*?" + re.escape(TOOL_END), "", content, flags=re.S).strip()
    return clean, calls


MAX_MSG_CHARS = 7800  # upstream rejects `message` > 8000 chars


def fit_message(history: list[dict], current: str) -> tuple[list[dict], str]:
    """Keep every user/assistant chunk <= 7800 chars: oversized current message
    chunks are moved into history as alternating user/assistant pairs; long
    history items are split the same way."""
    def split_item(item: dict) -> list[dict]:
        role = item.get("role", "user")
        content = str(item.get("content") or "")
        if len(content) <= MAX_MSG_CHARS:
            return [item]
        parts = [content[i:i + MAX_MSG_CHARS] for i in range(0, len(content), MAX_MSG_CHARS)]
        out = []
        for idx, p in enumerate(parts):
            out.append({"role": role, "content": p})
            if role == "user" and idx < len(parts) - 1:
                out.append({"role": "assistant", "content": f"Part {idx + 1} received."})
        return out

    new_hist: list[dict] = []
    for it in history:
        new_hist.extend(split_item(it))
    if len(current) > MAX_MSG_CHARS:
        parts = [current[i:i + MAX_MSG_CHARS] for i in range(0, len(current), MAX_MSG_CHARS)]
        head, current = parts[:-1], parts[-1]
        for idx, p in enumerate(head):
            new_hist.append({"role": "user", "content": p})
            new_hist.append({"role": "assistant", "content": f"Part {idx + 1} received."})
    return new_hist, current


# ── upstream call ──────────────────────────────────────────────────────────
class UpstreamError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


async def open_nomask_stream(body: dict, model: str) -> tuple[AsyncGenerator[str, None], Session, str]:
    """Pick a proxy and start a /guest/chat/stream request. Returns (line_iter, session, proxy)."""
    # global egress pool
    last_err = "no proxy available"
    attempts = 0
    while attempts < MAX_ATTEMPTS:
        proxy = egress.POOL.pick()
        if proxy is None:
            break
        attempts += 1
        sess = SESSIONS.setdefault(proxy, Session(proxy))
        timeout = httpx.Timeout(120.0, connect=15.0)
        client = httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True)
        released = False
        try:
            ok = await sess.ensure(client)
            if not ok:
                egress.POOL.mark_bad(proxy, int(COOLDOWN_FAIL))
                released = True
                last_err = "page fetch failed"
                continue
            if sess.remaining is not None and sess.remaining <= 0:
                egress.POOL.mark_bad(proxy, 3600)
                released = True
                last_err = "daily limit exhausted"
                continue
            # fresh cookies each request? cached session might be invalid after some time; httpx client has no cookies -> set them
            for k, v in sess.cookies.items():
                client.cookies.set(k, v, domain="nomask.ai")
            payload = {"message": body["message"], "chat_id": None, "ai_model": model,
                       "force_web_search": False, "is_local": True, "history": body["history"]}
            headers = {"User-Agent": UA, "Content-Type": "application/json", "X-CSRF-TOKEN": sess.csrf,
                       "Accept": "application/json, text/event-stream", "Origin": "https://nomask.ai",
                       "Referer": "https://nomask.ai/chat"}
            req = client.build_request("POST", "https://nomask.ai/guest/chat/stream", json=payload, headers=headers)
            resp = await client.send(req, stream=True)
            ctype = resp.headers.get("content-type", "")
            if resp.status_code != 200 or "text/event-stream" not in ctype:
                raw = (await resp.aread()).decode("utf-8", "replace")
                await resp.aclose()
                status = resp.status_code
                try:
                    j = json.loads(raw)
                except Exception:
                    j = {}
                err = str(j.get("error") or "")
                if status == 429 and err == "guest_daily_limit_exceeded":
                    await client.aclose()
                    egress.POOL.mark_bad(proxy, 3600)
                    released = True
                    last_err = "daily limit exhausted"
                    continue
                if status == 429 and err == "guest_requests_too_fast":
                    await client.aclose()
                    egress.POOL.mark_bad(proxy, int(COOLDOWN_RATE_LIMIT))
                    released = True
                    last_err = "too fast"
                    continue
                # stale csrf / cookies -> refresh with the still-open client
                try:
                    await sess.refresh(client)
                except Exception:
                    pass
                await client.aclose()
                egress.POOL.mark_bad(proxy, 3)
                released = True
                msg = str(j.get("message") or raw[:200]) if isinstance(j, dict) else raw[:200]
                last_err = f"HTTP {status}: {err or msg}"
                continue

            async def lines():
                try:
                    async for line in resp.aiter_lines():
                        yield line
                finally:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                    try:
                        await client.aclose()
                    except Exception:
                        pass

            return lines(), sess, proxy
        except Exception as e:  # noqa: BLE001
            if not released:
                egress.POOL.mark_bad(proxy, int(COOLDOWN_FAIL))
            try:
                await client.aclose()
            except Exception:
                pass
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            continue
    raise UpstreamError(last_err or "no usable proxy", status=429 if "exhausted" in last_err or "no proxy" in last_err else 502)


def finish_session(sess: Session, proxy: str, remaining: Optional[int],
                   cooldown: float = COOLDOWN_AFTER_USE) -> None:
    if proxy:
        if remaining is not None and remaining <= 0:
            egress.POOL.mark_bad(proxy, 3600)
        elif cooldown > COOLDOWN_AFTER_USE:
            egress.POOL.mark_bad(proxy, int(cooldown))
        else:
            egress.POOL.mark_good(proxy)


def normalize_model(requested: str) -> str:
    r = (requested or "").strip()
    if not r or r in ("nomask", "nomask-auto", "auto", "default"):
        return DEFAULT_MODEL
    return r


def completion_json(model: str, content: str, reasoning: str, tool_calls: list, finish: str) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": content if (content or not tool_calls) else None}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def sse_chunk(cid: str, model: str, delta: dict, finish: Optional[str] = None) -> str:
    obj = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


async def consume_upstream(lines: AsyncGenerator[str, None], sess: Session, proxy: str):
    """Yield parsed events: {'type': 'content'|'reasoning'|'done'|'start', ...}."""
    async for line in lines:
        if not line:
            continue
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            break
        try:
            j = json.loads(data)
        except Exception:
            continue
        yield j




# --------------------------------------------------------------------------- #
# 网关适配
# --------------------------------------------------------------------------- #
class NomaskUpstream(Upstream):
    name = "nomask"
    models = [DEFAULT_MODEL]

    async def handle_chat(self, body: Dict[str, Any]):
        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise BaseUpstreamError("messages is required", 400, "invalid_request_error")
        requested_model = body.get("model") or DEFAULT_MODEL
        model = normalize_model(requested_model)
        stream = bool(body.get("stream"))
        tools = body.get("tools") if isinstance(body.get("tools"), list) else None
        history, current, has_tools = convert_messages(messages, tools)
        history, current = fit_message(history, current)
        nb = {"message": current, "history": history}

        try:
            lines, sess, proxy = await open_nomask_stream(nb, model)
        except UpstreamError as e:
            raise BaseUpstreamError(str(e), e.status, "upstream_error")

        cid = "chatcmpl-" + uuid.uuid4().hex[:24]

        if not stream:
            content, reasoning, remaining, got_done = "", "", None, False
            done_content = None
            try:
                async for ev in consume_upstream(lines, sess, proxy):
                    t = ev.get("type")
                    if t == "start":
                        if isinstance(ev.get("remaining_messages"), int):
                            remaining = ev["remaining_messages"]
                    elif t == "content":
                        content += str(ev.get("text") or "")
                    elif t in ("reasoning", "thinking"):
                        reasoning += str(ev.get("text") or "")
                    elif t == "done":
                        got_done = True
                        done_content = ev.get("content")
                        if isinstance(ev.get("remaining_messages"), int):
                            remaining = ev["remaining_messages"]
                        if ev.get("reasoning"):
                            reasoning = str(ev["reasoning"])
                    elif t == "error":
                        finish_session(sess, proxy, remaining, cooldown=COOLDOWN_FAIL)
                        raise BaseUpstreamError(str(ev.get("message") or ev))
            except BaseUpstreamError:
                raise
            except Exception as e:  # noqa: BLE001
                finish_session(sess, proxy, remaining, cooldown=COOLDOWN_FAIL)
                raise BaseUpstreamError(f"{type(e).__name__}: {str(e)[:160]}")
            if not got_done and done_content is None:
                finish_session(sess, proxy, remaining, cooldown=COOLDOWN_FAIL)
                raise BaseUpstreamError("upstream stream ended early")
            if done_content is not None and not content:
                content = str(done_content)
            finish_session(sess, proxy, remaining, cooldown=COOLDOWN_AFTER_USE)
            tool_calls, finish = [], "stop"
            if has_tools:
                content, tool_calls = parse_tool_calls(content, tools)
                if tool_calls:
                    finish = "tool_calls"
            return completion_json(requested_model, content, reasoning, tool_calls, finish)

        return self._stream(cid, requested_model, lines, sess, proxy, tools, has_tools)

    async def _stream(self, cid, requested_model, lines, sess, proxy, tools, has_tools):
        content, reasoning, remaining = "", "", None
        yield sse_chunk(cid, requested_model, {"role": "assistant", "content": ""})
        buffer_content = has_tools
        try:
            async for ev in consume_upstream(lines, sess, proxy):
                t = ev.get("type")
                if t == "start":
                    if isinstance(ev.get("remaining_messages"), int):
                        remaining = ev["remaining_messages"]
                elif t == "content":
                    txt = str(ev.get("text") or "")
                    content += txt
                    if not buffer_content and txt:
                        yield sse_chunk(cid, requested_model, {"content": txt})
                elif t in ("reasoning", "thinking"):
                    txt = str(ev.get("text") or "")
                    reasoning += txt
                    if not buffer_content and txt:
                        yield sse_chunk(cid, requested_model, {"reasoning_content": txt})
                elif t == "done":
                    if isinstance(ev.get("remaining_messages"), int):
                        remaining = ev["remaining_messages"]
                    if ev.get("content") and not content:
                        content = str(ev.get("content"))
                    if ev.get("reasoning") and not reasoning:
                        reasoning = str(ev.get("reasoning"))
                elif t == "error":
                    yield "data: " + json.dumps({"error": {
                        "message": str(ev.get("message") or ev), "type": "api_error"}}) + "\n\n"
                    finish_session(sess, proxy, remaining, cooldown=COOLDOWN_FAIL)
                    yield "data: [DONE]\n\n"
                    return
            finish_session(sess, proxy, remaining, cooldown=COOLDOWN_AFTER_USE)
            if has_tools:
                clean, tool_calls = parse_tool_calls(content, tools)
                if clean:
                    yield sse_chunk(cid, requested_model, {"content": clean})
                for i, tc in enumerate(tool_calls):
                    yield sse_chunk(cid, requested_model, {"tool_calls": [{
                        "index": i, "id": tc["id"], "type": "function",
                        "function": {"name": tc["function"]["name"],
                                     "arguments": tc["function"]["arguments"]}}]})
            yield sse_chunk(cid, requested_model, {}, "stop")
            yield "data: [DONE]\n\n"
        except Exception as e:  # noqa: BLE001
            yield "data: " + json.dumps({"error": {
                "message": f"{type(e).__name__}: {str(e)[:160]}", "type": "api_error"}}) + "\n\n"
            yield "data: [DONE]\n\n"
