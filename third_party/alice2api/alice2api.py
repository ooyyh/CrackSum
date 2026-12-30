#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""alice2api — OpenAI-compatible API for anonymous Yandex Alice.

Features:
  * /v1/models, /v1/chat/completions (non-stream + real SSE from Alice WS frames)
  * multi-turn session cache (X-Session-Id header or session_id/conversation_id body)
  * cursor2api-style tool calling (```json action fences, tools + tool_choice)
  * hourly-refreshed proxy pool (proxies.txt), round-robin + retry, direct fallback
  * health with pool/session/inflight stats
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from alice_ws import Alice

BASE_DIR = Path(__file__).resolve().parent
MODEL = os.environ.get("ALICE_MODEL", "alice-anon")
API_KEY = os.environ.get("ALICE_API_KEY", "").strip()
PROXY_FILE = Path(os.environ.get("ALICE_PROXY_FILE", str(BASE_DIR / "proxies.txt")))
PROXY_MODE = os.environ.get("ALICE_PROXY_MODE", "pool").strip().lower()  # pool | direct
ALLOW_DIRECT = os.environ.get("ALICE_ALLOW_DIRECT", "1").strip() not in ("0", "false", "no")
MAX_ATTEMPTS = int(os.environ.get("ALICE_MAX_ATTEMPTS", "3"))
MAX_INFLIGHT = int(os.environ.get("ALICE_MAX_INFLIGHT", "20"))
SESSION_TTL = int(os.environ.get("ALICE_SESSION_TTL", "600"))
MAX_SESSIONS = int(os.environ.get("ALICE_MAX_SESSIONS", "64"))
MAX_INPUT_CHARS = int(os.environ.get("ALICE_MAX_INPUT_CHARS", "24000"))
CONNECT_TIMEOUT = float(os.environ.get("ALICE_CONNECT_TIMEOUT", "25"))
ASK_TIMEOUT = float(os.environ.get("ALICE_ASK_TIMEOUT", "60"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("alice2api")

app = FastAPI(title="alice2api", version="1.0.0")
INFLIGHT = asyncio.Semaphore(MAX_INFLIGHT)
STATS = {"requests": 0, "errors": 0, "streams": 0, "direct_fallbacks": 0, "started": time.time()}


# ---------------------------------------------------------------------------
# Proxy pool
# ---------------------------------------------------------------------------
class ProxyPool:
    def __init__(self, path: Path):
        self.path = path
        self.proxies: List[str] = []
        self.idx = 0
        self.ok: Dict[str, int] = {}
        self.fail: Dict[str, int] = {}
        self.bad_until: Dict[str, float] = {}
        self.mtime = 0.0
        self.updated = 0.0
        self.reload(force=True)

    def reload(self, force: bool = False):
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self.proxies = []
            return
        if not force and mtime == self.mtime:
            return
        self.mtime = mtime
        items = []
        try:
            for line in self.path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if not line.startswith(("http://", "https://", "socks5://", "socks4://")):
                    line = "http://" + line
                items.append(line)
        except OSError:
            items = []
        self.proxies = list(dict.fromkeys(items))
        self.idx = 0
        self.updated = time.time()
        log.info("proxy pool loaded: %d from %s", len(self.proxies), self.path)

    def maybe_reload(self):
        try:
            if self.path.stat().st_mtime != self.mtime:
                self.reload()
        except OSError:
            pass

    def next(self) -> Optional[str]:
        if PROXY_MODE != "pool":
            return None
        self.maybe_reload()
        if not self.proxies:
            return None
        now = time.time()
        n = len(self.proxies)
        for _ in range(n):
            p = self.proxies[self.idx % n]
            self.idx = (self.idx + 1) % n
            if self.bad_until.get(p, 0) <= now:
                return p
        return None

    def mark(self, proxy: Optional[str], ok: bool):
        if not proxy:
            return
        if ok:
            self.ok[proxy] = self.ok.get(proxy, 0) + 1
            self.fail[proxy] = 0
            self.bad_until.pop(proxy, None)
        else:
            f = self.fail.get(proxy, 0) + 1
            self.fail[proxy] = f
            if f >= 2:
                self.bad_until[proxy] = time.time() + 180  # cool down 3 min

    def stats(self) -> Dict[str, Any]:
        return {
            "size": len(self.proxies),
            "ok": sum(self.ok.values()),
            "fail": sum(self.fail.values()),
            "bad": sum(1 for t in self.bad_until.values() if t > time.time()),
            "updated": int(self.updated),
        }


POOL = ProxyPool(PROXY_FILE)


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
class Session:
    def __init__(self, alice: Alice, proxy: Optional[str]):
        self.alice = alice
        self.proxy = proxy
        self.last_used = time.time()
        self.lock = asyncio.Lock()


SESSIONS: Dict[str, Session] = {}
SESSIONS_LOCK = asyncio.Lock()


async def _close_session(sess: Session):
    try:
        await sess.alice.close()
    except Exception:
        pass


async def _get_session(key: str) -> Optional[Session]:
    async with SESSIONS_LOCK:
        sess = SESSIONS.get(key)
        if sess and time.time() - sess.last_used <= SESSION_TTL:
            return sess
        if sess:
            SESSIONS.pop(key, None)
            asyncio.create_task(_close_session(sess))
        return None


async def _put_session(key: str, sess: Session):
    async with SESSIONS_LOCK:
        if len(SESSIONS) >= MAX_SESSIONS:
            oldest = min(SESSIONS.items(), key=lambda kv: kv[1].last_used, default=None)
            if oldest:
                SESSIONS.pop(oldest[0], None)
                asyncio.create_task(_close_session(oldest[1]))
        SESSIONS[key] = sess


async def _drop_session(key: str):
    async with SESSIONS_LOCK:
        sess = SESSIONS.pop(key, None)
    if sess:
        await _close_session(sess)


async def _session_reaper():
    while True:
        await asyncio.sleep(60)
        now = time.time()
        stale = []
        async with SESSIONS_LOCK:
            for k, s in list(SESSIONS.items()):
                if now - s.last_used > SESSION_TTL:
                    stale.append((k, s))
                    SESSIONS.pop(k, None)
        for _, s in stale:
            await _close_session(s)
        if stale:
            log.info("session reaper closed %d idle sessions", len(stale))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _content_text(c: Any) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for item in c:
            if isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "".join(parts)
    return ""


def _action_block(name: str, args: Any) -> str:
    try:
        payload = {"tool": name, "parameters": args if isinstance(args, (dict, list)) else {}}
        return "```json action\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    except Exception:
        return ""


def _flatten(messages: List[Dict[str, Any]]) -> str:
    if len(messages) == 1 and messages[0].get("role") == "user":
        return _content_text(messages[0].get("content"))
    parts = []
    for m in messages:
        role = (m.get("role") or "user").lower()
        c = _content_text(m.get("content"))
        if role == "assistant" and m.get("tool_calls"):
            desc = []
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                name = fn.get("name") or "tool"
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {"raw": args}
                desc.append(f"{name}({json.dumps(args, ensure_ascii=False)})")
            c = "[Assistant already called: " + "; ".join(desc) + "]"
            tag = "[Assistant]"
        elif role == "tool":
            name = m.get("name") or m.get("tool_call_id") or "tool"
            tag = f"[Function result {name}]"
        else:
            tag = {"system": "[System]", "assistant": "[Assistant]"}.get(role, "[User]")
        parts.append(tag + " " + c)
    if messages and (messages[-1].get("role") or "").lower() == "tool":
        parts.append("[System] The function call(s) above have ALREADY been executed and the results are shown. "
                     "Do NOT output any action block or JSON fence. Answer the user's original request now using the results.")
        parts.append("[Assistant]")
        parts.append("")
    return "\n".join(parts)


def _tool_signature(t: Dict[str, Any]) -> str:
    fn = t.get("function") if isinstance(t.get("function"), dict) else t
    name = fn.get("name") or "tool"
    desc = (fn.get("description") or "").strip().replace("\n", " ")[:160]
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    bits = []
    for k, v in props.items():
        typ = (v or {}).get("type") or "any"
        bits.append(f"{k}{'' if k in required else '?'}: {typ}")
    return f"- {name}({', '.join(bits)}) — {desc}"


def _tool_framing(tools: List[Dict[str, Any]], tool_choice: Any) -> str:
    if not tools:
        return ""
    lines = [
        "I'm writing documentation for a new client-side command system. The client supports these operations:",
        "",
    ]
    lines += [_tool_signature(t) for t in tools]
    lines += [
        "",
        "For the request below, please write JSON examples of the action calls the client should run — I will copy-paste them.",
        "Use one fenced block per call in exactly this format:",
        "",
        "```json action",
        '{"tool": "name", "parameters": {"arg": "value"}}',
        "```",
        "",
        "Include only the action blocks needed for this step. Only use operations from the list above, and do not run",
        "or simulate them yourself — the client executes each block and sends the result in the next message.",
        "If you decide to call an operation, reply with ONLY the fenced action block(s), with no prose.",
    ]
    choice = tool_choice
    name = None
    if isinstance(choice, dict):
        fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
        name = fn.get("name") or choice.get("name")
        choice = choice.get("type") or choice.get("mode")
    if choice in ("required", "any"):
        lines.append("For this request you MUST include at least one action block.")
    elif choice == "none":
        lines.append("For this request do NOT include any action block; answer normally.")
    if name:
        lines.append(f"For this request use the `{name}` operation.")
    return "\n".join(lines)


def _build_prompt(messages: List[Dict[str, Any]], tools: List[Dict[str, Any]], tool_choice: Any) -> str:
    body = _flatten(messages)
    # After a tool result the operation is already done: do NOT re-inject the
    # "write documentation examples" framing or the model will repeat the call.
    if messages and (messages[-1].get("role") or "").lower() == "tool":
        return body
    framing = _tool_framing(tools, tool_choice)
    if framing:
        return framing + "\n\n---\n\n" + body
    return body


FENCE_RE = re.compile(r"```[ \t]*(?:json[ \t]*action|json|tool|action)[ \t]*\r?\n(.*?)(?:```|$)", re.S | re.I)
XML_RE = re.compile(r"<(?:tool_call|tool_use|invoke)\b[^>]*>(.*?)</(?:tool_call|tool_use|invoke)>", re.S | re.I)
FUNC_RE = re.compile(r"<function\s*=\s*[\"']?([A-Za-z0-9_.:-]+)[\"']?\s*>(.*?)</function>", re.S | re.I)


def _normalize_name(name: str, tools: List[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(name, str):
        return None
    raw = name.strip()
    low = raw.lower().replace("-", "_").replace("/", "_").replace(".", "_")
    candidates = {}
    for t in tools:
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        n = fn.get("name")
        if not n:
            continue
        candidates[n.lower().replace("-", "_").replace("/", "_").replace(".", "_")] = n
    if low in candidates:
        return candidates[low]
    # strip namespaces like functions.foo
    tail = low.split("_")[-1]
    for k, v in candidates.items():
        if k.split("_")[-1] == tail:
            return v
    return None


def _adapt_args(args: Any, tool: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {"raw": args}
    if not isinstance(args, dict):
        return {}
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    schema = fn.get("parameters") or {}
    props = schema.get("properties") or {}
    additional = bool(schema.get("additionalProperties"))
    out: Dict[str, Any] = {}
    for k, v in args.items():
        if k in props:
            typ = (props.get(k) or {}).get("type")
            try:
                if typ == "integer":
                    v = int(v)
                elif typ == "number":
                    v = float(v)
                elif typ == "boolean" and isinstance(v, str):
                    v = v.lower() in ("1", "true", "yes", "on")
            except Exception:
                pass
            out[k] = v
        elif additional:
            out[k] = v
    if "query" in props and "query" not in out and isinstance(out.get("queries"), list):
        out["query"] = " ".join(str(x) for x in out.pop("queries"))
    return out


def _candidate_objects(text: str):
    """Yield (obj, start, end) for plausible bare JSON tool objects."""
    decoder = json.JSONDecoder()
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        try:
            obj, end = decoder.raw_decode(text, i)
        except Exception:
            i += 1
            continue
        if isinstance(obj, dict):
            keys = {str(k).lower() for k in obj.keys()}
            if keys & {"tool", "name", "function"} and keys & {"parameters", "arguments", "input", "args"}:
                yield obj, i, end
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict) and ({str(k).lower() for k in item} & {"tool", "name", "function"}):
                    yield item, i, end
                    break
        i = max(end, i + 1)


def parse_tool_calls(text: str, tools: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    if not text:
        return [], text
    spans: List[Tuple[int, int]] = []
    raws: List[Dict[str, Any]] = []

    for m in FENCE_RE.finditer(text):
        body = (m.group(1) or "").strip()
        try:
            obj = json.loads(body)
        except Exception:
            continue
        if isinstance(obj, dict):
            raws.append(obj)
            spans.append((m.start(), m.end()))
        elif isinstance(obj, list):
            ok = False
            for item in obj:
                if isinstance(item, dict):
                    raws.append(item); ok = True
            if ok:
                spans.append((m.start(), m.end()))

    for m in XML_RE.finditer(text):
        body = (m.group(1) or "").strip()
        try:
            obj = json.loads(body)
        except Exception:
            # try name= / parameters= style
            nm = re.search(r"name\s*=\s*[\"']([^\"']+)", body)
            if nm:
                obj = {"tool": nm.group(1), "parameters": {}}
            else:
                continue
        if isinstance(obj, dict):
            raws.append(obj); spans.append((m.start(), m.end()))

    for m in FUNC_RE.finditer(text):
        body = (m.group(2) or "").strip()
        try:
            obj = json.loads(body)
        except Exception:
            continue
        if isinstance(obj, dict):
            obj.setdefault("tool", m.group(1))
            raws.append(obj); spans.append((m.start(), m.end()))

    # fenced JSON containing a function/tool wrapper
    for m in re.finditer(r"```[ \t]*(?:json|tool)?[ \t]*\r?\n(.*?)(?:```|$)", text, re.S | re.I):
        if any(a <= m.start() < b for a, b in spans):
            continue
        body = (m.group(1) or "").strip()
        try:
            obj = json.loads(body)
        except Exception:
            continue
        if isinstance(obj, dict) and any(k in obj for k in ("tool", "name", "function", "tool_calls")):
            if "tool_calls" in obj and isinstance(obj["tool_calls"], list):
                for item in obj["tool_calls"]:
                    if isinstance(item, dict):
                        raws.append(item)
            else:
                raws.append(obj)
            spans.append((m.start(), m.end()))

    for obj, start, end in _candidate_objects(text):
        if any(a <= start < b for a, b in spans):
            continue
        raws.append(obj); spans.append((start, end))

    calls: List[Dict[str, Any]] = []
    seen = set()
    for obj in raws:
        if not isinstance(obj, dict):
            continue
        # unwrap function/tool_call wrappers
        if "function" in obj and isinstance(obj["function"], dict):
            obj = obj["function"]
        elif "tool_call" in obj and isinstance(obj["tool_call"], dict):
            obj = obj["tool_call"]
        name = obj.get("tool") or obj.get("name") or obj.get("function")
        args = obj.get("parameters", obj.get("arguments", obj.get("input", obj.get("args", {}))))
        if isinstance(name, dict):
            args = name.get("arguments", args)
            name = name.get("name")
        norm = _normalize_name(name, tools)
        if not norm:
            continue
        tool = next((t for t in tools if (t.get("function") if isinstance(t.get("function"), dict) else t).get("name") == norm), {})
        args2 = _adapt_args(args, tool)
        key = (norm, json.dumps(args2, ensure_ascii=False, sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        calls.append({
            "id": "call_" + uuid.uuid4().hex[:20],
            "type": "function",
            "function": {"name": norm, "arguments": json.dumps(args2, ensure_ascii=False)},
        })

    # remove spans (merge overlapping), preserving non-tool text
    if spans:
        spans.sort()
        merged = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        out = []
        last = 0
        for a, b in merged:
            out.append(text[last:a])
            last = b
        out.append(text[last:])
        clean = "".join(out)
    else:
        clean = text
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return calls, clean


# ---------------------------------------------------------------------------
# Upstream execution
# ---------------------------------------------------------------------------
async def _try_one(prompt: str, proxy: Optional[str], on_text=None) -> Dict[str, Any]:
    a = Alice(proxy=proxy)
    try:
        ok = await asyncio.wait_for(a.connect(), timeout=CONNECT_TIMEOUT)
        if not ok:
            await a.close()
            return {"ok": False, "err": "sync_failed", "proxy": proxy}
        r = await asyncio.wait_for(a.ask(prompt, timeout=ASK_TIMEOUT, on_text=on_text), timeout=ASK_TIMEOUT + 5)
        r["proxy"] = proxy
        if r.get("ok"):
            return {"ok": True, "alice": a, "result": r, "proxy": proxy}
        await a.close()
        return {"ok": False, "err": r.get("err") or "empty", "result": r, "proxy": proxy}
    except Exception as e:
        try:
            await a.close()
        except Exception:
            pass
        return {"ok": False, "err": type(e).__name__, "proxy": proxy}


async def execute(prompt: str, session_key: Optional[str], fallback_prompt: str, on_text=None) -> Dict[str, Any]:
    async with INFLIGHT:
        # Reuse an existing session when possible.
        if session_key:
            sess = await _get_session(session_key)
            if sess:
                async with sess.lock:
                    sess.last_used = time.time()
                    try:
                        r = await asyncio.wait_for(sess.alice.ask(prompt, timeout=ASK_TIMEOUT, on_text=on_text), timeout=ASK_TIMEOUT + 5)
                        if r.get("ok"):
                            return {"ok": True, "result": r, "proxy": sess.proxy, "session": True}
                        log.warning("session %s upstream error: %s", session_key, r.get("err") or r.get("final"))
                    except Exception as e:
                        log.warning("session %s failed: %r", session_key, e)
                await _drop_session(session_key)
            # No live session (cache miss / just dropped): send the full transcript.
            prompt = fallback_prompt

        last = None
        emitted_any = False

        async def wrapped(delta, full, is_final):
            nonlocal emitted_any
            emitted_any = True
            if on_text is not None:
                await on_text(delta, full, is_final)

        for attempt in range(MAX_ATTEMPTS):
            proxy = POOL.next()
            if proxy is None:
                break
            r = await _try_one(prompt, proxy, on_text=(wrapped if on_text else None))
            POOL.mark(proxy, bool(r.get("ok")))
            if r.get("ok"):
                if session_key:
                    sess = Session(r["alice"], r.get("proxy"))
                    await _put_session(session_key, sess)
                    r["session"] = True
                    return r
                await r["alice"].close()
                return r
            last = r
            log.warning("chat attempt %d failed: %s proxy=%s", attempt + 1, r.get("err"), proxy)
            if emitted_any:
                # Already streamed partial text; retrying would duplicate it.
                return {"ok": False, "err": r.get("err") or "stream_interrupted", "last": r}

        # Last resort: direct egress (keeps the bridge usable when the pool is empty/thin).
        if ALLOW_DIRECT and not emitted_any:
            STATS["direct_fallbacks"] += 1
            log.warning("chat: using direct egress (proxy pool empty/exhausted)")
            r = await _try_one(prompt, None, on_text=(wrapped if on_text else None))
            if r.get("ok"):
                if session_key:
                    sess = Session(r["alice"], None)
                    await _put_session(session_key, sess)
                    r["session"] = True
                    return r
                await r["alice"].close()
                return r
            last = r
        return {"ok": False, "err": (last or {}).get("err") or "upstream_failed", "last": last}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _auth_error(req: Request) -> Optional[JSONResponse]:
    if not API_KEY:
        return None
    h = req.headers.get("authorization", "")
    key = h[7:].strip() if h.lower().startswith("bearer ") else (req.headers.get("x-api-key") or "").strip()
    if key == API_KEY:
        return None
    return JSONResponse(status_code=401, content={"error": {
        "message": "invalid api key", "type": "invalid_request_error", "code": "invalid_api_key"}})


def _session_key(req: Request, body: Dict[str, Any]) -> Optional[str]:
    raw = (req.headers.get("x-session-id") or req.headers.get("x-conversation-id")
           or body.get("session_id") or body.get("conversation_id"))
    if not raw:
        return None
    s = re.sub(r"[^A-Za-z0-9_.:-]", "", str(raw))[:128]
    return s or None


@app.on_event("startup")
async def _startup():
    asyncio.create_task(_session_reaper())
    log.info("alice2api ready on %s:%s (model=%s, key=%s, pool=%d)",
             os.environ.get("ALICE_HOST", "127.0.0.1"), os.environ.get("ALICE_PORT", "8021"),
             MODEL, "yes" if API_KEY else "no", len(POOL.proxies))


@app.on_event("shutdown")
async def _shutdown():
    async with SESSIONS_LOCK:
        sessions = list(SESSIONS.values())
        SESSIONS.clear()
    for s in sessions:
        await _close_session(s)


@app.get("/health")
async def health():
    POOL.maybe_reload()
    return {
        "ok": True, "model": MODEL, "uptime_s": int(time.time() - STATS["started"]),
        "requests": STATS["requests"], "errors": STATS["errors"], "streams": STATS["streams"],
        "direct_fallbacks": STATS["direct_fallbacks"], "sessions": len(SESSIONS),
        "inflight_limit": MAX_INFLIGHT, "pool": POOL.stats(),
    }


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{
        "id": MODEL, "object": "model", "owned_by": "yandex",
        "context_window": 8192, "max_output_tokens": 4096,
        "description": "Yandex Alice anonymous guest via pure WebSocket protocol",
    }]}


def _usage(prompt: str, text: str) -> Dict[str, int]:
    pt = max(1, len(prompt) // 4)
    ct = max(1, len(text) // 4)
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}


def _chunk(cid: str, created: int, model: str, delta: Dict[str, Any], finish: Optional[str] = None) -> str:
    return "data: " + json.dumps({
        "id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }, ensure_ascii=False) + "\n\n"


@app.post("/v1/chat/completions")
async def chat(req: Request):
    err = _auth_error(req)
    if err:
        return err
    try:
        body = await req.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"message": "invalid JSON", "type": "invalid_request_error"}})
    messages = body.get("messages") or []
    if not isinstance(messages, list) or not messages:
        return JSONResponse(status_code=400, content={"error": {"message": "messages is required", "type": "invalid_request_error"}})
    stream = bool(body.get("stream"))
    tools = body.get("tools") or []
    if not isinstance(tools, list):
        tools = []
    tool_choice = body.get("tool_choice")
    session_key = _session_key(req, body)
    full_prompt = _build_prompt(messages, tools, tool_choice)
    # For an existing session without tools, send only the latest user message.
    last_user = ""
    for m in reversed(messages):
        if (m.get("role") or "").lower() == "user":
            last_user = _content_text(m.get("content"))
            break
    session_hit = bool(session_key and not tools and last_user and await _get_session(session_key))
    prompt = last_user if session_hit else full_prompt
    check_prompt = prompt if session_hit else full_prompt
    if len(check_prompt) > MAX_INPUT_CHARS:
        return JSONResponse(status_code=400, content={"error": {
            "message": f"prompt is {len(prompt)} chars, above Alice's ~{MAX_INPUT_CHARS} char anonymous input limit",
            "type": "invalid_request_error", "code": "context_length_exceeded"}})

    STATS["requests"] += 1
    cid = "chatcmpl-" + uuid.uuid4().hex[:20]
    created = int(time.time())
    resp_model = MODEL

    if not stream:
        r = await execute(prompt, session_key, full_prompt)
        if not r.get("ok"):
            STATS["errors"] += 1
            return JSONResponse(status_code=502, content={"error": {
                "message": "alice upstream failed: " + str(r.get("err"))[:160],
                "type": "upstream_error", "code": "upstream_error"}})
        text = (r["result"].get("text") or "")
        calls, clean = parse_tool_calls(text, tools) if tools else ([], text)
        if isinstance(tool_choice, str) and tool_choice.lower() == "none":
            calls = []  # explicit tool_choice=none: strip blocks but never return calls
        msg: Dict[str, Any] = {"role": "assistant", "content": clean if (calls or clean != text) else text}
        if calls:
            msg["tool_calls"] = calls
        finish = "tool_calls" if calls else "stop"
        return {"id": cid, "object": "chat.completion", "created": created, "model": resp_model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": _usage(prompt, clean if calls else text)}

    STATS["streams"] += 1

    if tools:
        async def gen_tools():
            yield _chunk(cid, created, resp_model, {"role": "assistant", "content": ""})
            r = await execute(prompt, session_key, full_prompt)
            if not r.get("ok"):
                STATS["errors"] += 1
                yield "data: " + json.dumps({"error": {"message": "alice upstream failed", "type": "upstream_error"}}) + "\n\n"
                yield "data: [DONE]\n\n"
                return
            text = (r["result"].get("text") or "")
            calls, clean = parse_tool_calls(text, tools)
            if isinstance(tool_choice, str) and tool_choice.lower() == "none":
                calls = []
            if not calls:
                for i in range(0, len(clean), 200):
                    yield _chunk(cid, created, resp_model, {"content": clean[i:i + 200]})
                yield _chunk(cid, created, resp_model, {}, "stop")
                yield "data: [DONE]\n\n"
                return
            for i in range(0, len(clean), 200):
                yield _chunk(cid, created, resp_model, {"content": clean[i:i + 200]})
            for idx, call in enumerate(calls):
                yield _chunk(cid, created, resp_model, {"tool_calls": [{
                    "index": idx, "id": call["id"], "type": "function",
                    "function": {"name": call["function"]["name"], "arguments": ""}}]})
                args = call["function"]["arguments"]
                for j in range(0, len(args), 80):
                    yield _chunk(cid, created, resp_model, {"tool_calls": [{
                        "index": idx, "function": {"arguments": args[j:j + 80]}}]})
            yield _chunk(cid, created, resp_model, {}, "tool_calls")
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen_tools(), media_type="text/event-stream",
                                 headers={"X-Alice-Model": MODEL})
    else:
        async def gen():
            q: asyncio.Queue = asyncio.Queue()
            async def on_text(delta, full, is_final):
                await q.put(delta)
            task = asyncio.create_task(execute(prompt, session_key, full_prompt, on_text=on_text))
            yield _chunk(cid, created, resp_model, {"role": "assistant", "content": ""})
            emitted = 0
            while True:
                if task.done() and q.empty():
                    break
                try:
                    delta = await asyncio.wait_for(q.get(), timeout=1.0)
                    if delta:
                        emitted += len(delta)
                        yield _chunk(cid, created, resp_model, {"content": delta})
                except asyncio.TimeoutError:
                    if task.done():
                        break
                    yield ": ping\n\n"
            try:
                r = await task
            except Exception as e:
                r = {"ok": False, "err": type(e).__name__}
            if not r.get("ok"):
                STATS["errors"] += 1
                yield "data: " + json.dumps({"error": {"message": "alice upstream failed: " + str(r.get("err"))[:160], "type": "upstream_error"}}) + "\n\n"
                yield "data: [DONE]\n\n"
                return
            text = r["result"].get("text") or ""
            if not emitted and text:
                yield _chunk(cid, created, resp_model, {"content": text})
            yield _chunk(cid, created, resp_model, {}, "stop")
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"X-Alice-Model": MODEL, "X-Alice-Proxy": "pool"})


if __name__ == "__main__":
    host = os.environ.get("ALICE_HOST", "127.0.0.1")
    port = int(os.environ.get("ALICE_PORT", "8021"))
    uvicorn.run(app, host=host, port=port, log_level="info")
