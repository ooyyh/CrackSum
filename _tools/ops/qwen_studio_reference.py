#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qwen-studio-2api - ai.qwenlm.chat.android 2.12.0 anonymous protocol -> OpenAI API.

Upstream (reverse engineered)
  GET  https://chat.qwen.ai/                     -> acw_tc / x-ap cookies
  POST https://chat.qwen.ai/api/v2/chats/new     {"chat_mode":"normal","project_id":null}
  POST https://chat.qwen.ai/api/v2/chat/completions?chat_id=<id>

Hard rules learned the hard way
  * guest identity = (x-device-id = Umeng UMID "ai"+32hex, x-mini-wua). Quota is
    ~10 messages per UMID, then {"code":"RateLimited",
    "details":"您已达到访客聊天次数上限。请登录以继续。"} -> rotate identity.
  * a WUA only validates its own UMID; rotating device-id alone does nothing.
  * Alibaba WAF answers 419 FAIL_SYS_USER_VALIDATE on IP rate limit -> rotate egress.
  * never send `Accept: text/event-stream` (triggers 419); application/json still
    yields an SSE body.
  * one request carries exactly ONE message ("Invalid input too many messages");
    conversation history lives server side under chat_id. So we map the OpenAI
    message list to a chat_id by hashing the sequence of user turns.

Identities are harvested from MuMu clones (identities.jsonl) and pushed to
/admin/identities; every identity is worth QWEN_MSGS_PER_ID messages.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import string
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

BASE = Path(__file__).resolve().parent
MODEL = os.environ.get("QWEN_STUDIO_MODEL", "qwen3.7-plus")
API_KEY = os.environ.get("QWEN_STUDIO_API_KEY", "").strip()
UPSTREAM = os.environ.get("QWEN_UPSTREAM", "https://chat.qwen.ai").rstrip("/")
APPKEY = os.environ.get("QWEN_APPKEY", "68a7e13be563686f4286b413")
APPVER = os.environ.get("QWEN_APPVER", "2.12.0")
DEFAULT_UA = ("Dalvik/2.1.0 (Linux; U; Android 15; SM-A528B Build/b5febe3.0) "
              "AliApp(QWENCHAT/2.12.0) AppType/Release AplusBridgeLite")
IDENT_FILE = Path(os.environ.get("QWEN_IDENT_FILE", str(BASE / "identities.jsonl")))
PROXY_FILE = Path(os.environ.get("QWEN_PROXY_FILE", str(BASE / "proxies.txt")))
MAX_INPUT_CHARS = int(os.environ.get("QWEN_MAX_INPUT_CHARS", "2000000"))
MAX_INPUT_TOKENS = int(os.environ.get("QWEN_MAX_INPUT_TOKENS", "400000"))
MSGS_PER_ID = int(os.environ.get("QWEN_MSGS_PER_ID", "10"))
EGRESS_TRIES = int(os.environ.get("QWEN_EGRESS_TRIES", "6"))
CONV_TTL = int(os.environ.get("QWEN_CONV_TTL", "21600"))
CONV_MAX = int(os.environ.get("QWEN_CONV_MAX", "4000"))
RATE_PER_MIN = int(os.environ.get("QWEN_RATE_PER_MIN", "6"))
UPSTREAM_TIMEOUT = int(os.environ.get("QWEN_TIMEOUT", "300"))
ADMIN_KEY = os.environ.get("QWEN_ADMIN_KEY", "").strip()

app = FastAPI(title="qwen-studio-2api", version="1.2.1")
# RLock: several helpers (quota_left / save_identities) take the lock while a
# caller already holds it. A plain Lock deadlocks the whole service.
LOCK = threading.RLock()
STATS = {"requests": 0, "errors": 0, "streams": 0, "throttled": 0, "quota_rotated": 0}
_RATE = deque()


def rate_ok() -> bool:
    """Global sliding-window throttle: keeps a single egress IP off the WAF radar."""
    now = time.time()
    with LOCK:
        while _RATE and now - _RATE[0] > 60:
            _RATE.popleft()
        if len(_RATE) >= RATE_PER_MIN:
            return False
        _RATE.append(now)
        return True


# --------------------------------------------------------------------------- #
# identities
# --------------------------------------------------------------------------- #
class Identity:
    __slots__ = ("umid", "wua", "ua", "used", "dead", "added")

    def __init__(self, umid: str, wua: str, ua: str = "", used: int = 0) -> None:
        self.umid = umid
        self.wua = wua
        self.ua = ua or DEFAULT_UA
        self.used = used
        self.dead = used >= MSGS_PER_ID
        self.added = int(time.time())

    def to_dict(self) -> Dict[str, Any]:
        return {"umid": self.umid, "wua": self.wua, "ua": self.ua, "used": self.used,
                "dead": self.dead, "added": self.added}


IDENTS: List[Identity] = []


def load_identities() -> None:
    if not IDENT_FILE.exists():
        return
    seen = {i.umid for i in IDENTS}
    for line in IDENT_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        umid, wua = d.get("umid") or "", d.get("wua") or ""
        if not umid.startswith("ai") or len(wua) < 100 or umid in seen:
            continue
        IDENTS.append(Identity(umid, wua, d.get("ua", ""), int(d.get("used") or 0)))
        seen.add(umid)


def save_identities() -> None:
    try:
        tmp = IDENT_FILE.with_suffix(".tmp")
        tmp.write_text("\n".join(json.dumps(i.to_dict(), ensure_ascii=False) for i in IDENTS) + "\n",
                       encoding="utf-8")
        tmp.replace(IDENT_FILE)
    except Exception:
        pass


_STATE_DIRTY = False


def mark_dirty() -> None:
    """Defer the disk write: rewriting the whole json per request serialises
    every call behind the identity lock (measured: 7s/req at 50 concurrent)."""
    global _STATE_DIRTY
    _STATE_DIRTY = True


def state_flusher() -> None:
    global _STATE_DIRTY
    while True:
        time.sleep(3)
        try:
            if _STATE_DIRTY:
                with LOCK:
                    save_identities()
                    _STATE_DIRTY = False
        except Exception:
            pass


def quota_left() -> int:
    with LOCK:
        return sum(max(0, MSGS_PER_ID - i.used) for i in IDENTS if not i.dead)


def pick_identity() -> Optional[Identity]:
    with LOCK:
        for ident in IDENTS:
            if not ident.dead and ident.used < MSGS_PER_ID:
                return ident
    return None


def mark_used(ident: Identity) -> None:
    with LOCK:
        ident.used += 1
        if ident.used >= MSGS_PER_ID:
            ident.dead = True
        mark_dirty()


def kill_identity(ident: Identity) -> None:
    with LOCK:
        ident.dead = True
        ident.used = max(ident.used, MSGS_PER_ID)
        mark_dirty()


# --------------------------------------------------------------------------- #
# conversations: openai messages -> qwen chat_id
# --------------------------------------------------------------------------- #
class Conv:
    __slots__ = ("chat_id", "ident", "ts", "parent")

    def __init__(self, chat_id: str, ident: Identity, parent: str = "") -> None:
        self.chat_id = chat_id
        self.ident = ident
        self.ts = time.time()
        self.parent = parent


CONV: Dict[str, Conv] = {}


def _turn_key(messages: List[Dict[str, Any]]) -> str:
    turns = [text_of(m.get("content")) for m in messages
             if str(m.get("role")).lower() in ("user", "system")]
    return hashlib.sha1(json.dumps(turns, ensure_ascii=False).encode()).hexdigest()


def conv_lookup(messages: List[Dict[str, Any]]) -> Optional[Tuple[str, Identity, str]]:
    key = _turn_key(messages[:-1])
    with LOCK:
        c = CONV.get(key)
        if not c:
            return None
        if c.ident.dead or c.ident.used >= MSGS_PER_ID or time.time() - c.ts > CONV_TTL:
            CONV.pop(key, None)
            return None
        c.ts = time.time()
        return c.chat_id, c.ident, c.parent


def conv_store(messages: List[Dict[str, Any]], chat_id: str, ident: Identity,
               parent: str = "") -> None:
    key = _turn_key(messages)
    with LOCK:
        CONV[key] = Conv(chat_id, ident, parent)
        if len(CONV) > CONV_MAX:
            for k, _ in sorted(CONV.items(), key=lambda kv: kv[1].ts)[:CONV_MAX // 4]:
                CONV.pop(k, None)


# --------------------------------------------------------------------------- #
# egress
# --------------------------------------------------------------------------- #
def load_proxies() -> List[Optional[str]]:
    out: List[Optional[str]] = [None]
    if PROXY_FILE.exists():
        for line in PROXY_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("http://", "socks5://", "socks5h://")):
                out.append(line)
            elif line.count(":") == 1:
                out.append("http://" + line)
            elif line.count(":") == 3:
                h, p, u, pw = line.split(":")
                out.append(f"http://{u}:{pw}@{h}:{p}")
    return out


EGRESS: List[Optional[str]] = load_proxies()
EGRESS_BAD: Dict[str, float] = {}
EGRESS_OK: Dict[str, float] = {}


def _ekey(e: Optional[str]) -> str:
    return e or "direct"


def egress_plan() -> List[Optional[str]]:
    """Prefer egress verified in the last few minutes."""
    now = time.time()
    hot = [e for e in EGRESS
           if now - EGRESS_OK.get(_ekey(e), 0) < 900 and now >= EGRESS_BAD.get(_ekey(e), 0)]
    if len(hot) >= 2:
        random.shuffle(hot)
        return hot[:3]
    cold = [e for e in EGRESS
            if e not in hot and now >= EGRESS_BAD.get(_ekey(e), 0)]
    random.shuffle(cold)
    order = hot + cold[:4]
    if not order:
        return [None]
    seen = set()
    out: List[Optional[str]] = []
    for e in order:
        k = _ekey(e)
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
        if len(out) >= EGRESS_TRIES:
            break
    return out


def flag_egress(e: Optional[str], seconds: int = 900) -> None:
    EGRESS_BAD[_ekey(e)] = time.time() + seconds


def mark_egress_ok(e: Optional[str]) -> None:
    EGRESS_OK[_ekey(e)] = time.time()


def _probe(e: Optional[str]) -> bool:
    """Header-only probe: never download the body (that would burn egress)."""
    sess = requests.Session()
    sess.trust_env = False
    if e:
        sess.proxies = {"http": e, "https": e}
    try:
        r = sess.get(UPSTREAM + "/", timeout=(4, 8), stream=True,
                     headers={"User-Agent": DEFAULT_UA})
        ok = r.status_code in (200, 302, 403)
        r.close()
        return ok
    except Exception:
        return False
    finally:
        sess.close()


def warm_egress() -> None:
    """Refresh only the egress we already trust, plus a couple of new candidates.

    Full-pool probing is what burns bandwidth: 120 proxies x every 3 minutes is
    gigabytes a day. Keep it to <=12 probes every 15 minutes.
    """
    from concurrent.futures import ThreadPoolExecutor
    while True:
        try:
            now = time.time()
            known = [e for e in EGRESS
                     if now - EGRESS_OK.get(_ekey(e), 0) < 3600 and now >= EGRESS_BAD.get(_ekey(e), 0)]
            unknown = [e for e in EGRESS if _ekey(e) not in EGRESS_OK and e is not None]
            cand = known[:8] + random.sample(unknown, min(4, len(unknown)))
            if None not in cand:
                cand.insert(0, None)
            with ThreadPoolExecutor(max_workers=6) as ex:
                for e, ok in zip(cand, ex.map(_probe, cand)):
                    if ok:
                        mark_egress_ok(e)
                    elif e is not None:
                        flag_egress(e, 1800)
        except Exception:
            pass
        time.sleep(900)


# --------------------------------------------------------------------------- #
# upstream
# --------------------------------------------------------------------------- #
class Throttled(Exception):
    """IP / WAF level refusal - rotate egress."""


class QuotaDone(Exception):
    """Guest identity quota exhausted - rotate identity."""


class BadInput(Exception):
    """Upstream rejected the payload itself."""


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    return ""


def estimate_tokens(text: str) -> int:
    """Rough tokenizer: CJK ~1.5 chars/token, latin ~4.9 chars/token.

    Measured on the live endpoint: 2,000,000 latin chars -> 408,993 tokens.
    Mixing scripts matters: 2,000,000 Chinese chars is ~1.3M tokens and the
    model cannot take it, even though it passes a pure char limit.
    """
    cjk = 0
    for ch in text:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF or 0x4E00 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF:
            cjk += 1
    other = len(text) - cjk
    return int(cjk / 1.5 + other / 4.9) + 1


def flatten(messages: List[Dict[str, Any]]) -> str:
    """No chat_id available: stuff the whole history into one message."""
    names = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = []
    for m in messages:
        role = str(m.get("role") or "user").lower()
        parts.append(f"{names.get(role, 'User')}: {text_of(m.get('content'))}")
    parts.append("Assistant:")
    return "\n\n".join(parts)


def headers(ident: Identity) -> Dict[str, str]:
    return {
        "User-Agent": ident.ua,
        "x-device-id": ident.umid,
        "x-utdid": "".join(random.choice(string.ascii_letters + string.digits) for _ in range(24)),
        "x-appkey": APPKEY,
        "x-app-ver": APPVER,
        "x-mini-wua": ident.wua,
        "x-request-id": str(uuid.uuid4()),
        "source": "app",
        "Accept-Language": "zh-CN",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _msg_payload(text: str, parent: str = "") -> List[Dict[str, Any]]:
    # NOTE: extra fields (version/fid/extra/model:"") make the WAF answer 419.
    msg = {
        "chat_type": "t2t",
        "content": text,
        "role": "user",
        "timestamp": int(time.time()),
        "models": [MODEL],
        "files": [],
        "childrenIds": [],
        "user_action": "chat",
    }
    if parent:
        msg["parentId"] = parent
        msg["parent_id"] = parent
    return [msg]


def _open(ident: Identity, chat_id: Optional[str], text: str,
          parent: str = "") -> Tuple["_Chain", str, str]:
    """Open a completion; returns (stream, chat_id, response_id)."""
    last: Optional[Exception] = None
    for egress in egress_plan():
        sess = requests.Session()
        sess.trust_env = False
        if egress:
            sess.proxies = {"http": egress, "https": egress}
        h = headers(ident)
        try:
            r = sess.get(UPSTREAM + "/", headers=h, timeout=(6, 12), stream=True)
            r.close()
            cid = chat_id
            if cid is None:
                r = sess.post(UPSTREAM + "/api/v2/chats/new", headers=h,
                              data=json.dumps({"chat_mode": "normal", "project_id": None}),
                              timeout=(6, 20))
                if r.status_code in (419, 403, 429):
                    flag_egress(egress)
                    last = Throttled(f"chats/new {r.status_code}")
                    continue
                j = r.json()
                if not j.get("success"):
                    blob = json.dumps(j, ensure_ascii=False)
                    if "RateLimited" in blob or "Unauthorized" in blob:
                        raise QuotaDone(blob[:160])
                    last = BadInput(blob[:160])
                    continue
                cid = j["data"]["id"]
            body = {
                "stream": True,
                "incremental_output": True,
                "chat_id": cid,
                "chat_mode": "normal",
                "model": MODEL,
                "messages": _msg_payload(text, parent),
                "timestamp": int(time.time()),
            }
            r = sess.post(f"{UPSTREAM}/api/v2/chat/completions?chat_id={cid}",
                          headers=h, data=json.dumps(body, ensure_ascii=False),
                          timeout=(8, UPSTREAM_TIMEOUT), stream=True)
            if r.status_code in (419, 403, 429):
                r.close()
                flag_egress(egress)
                last = Throttled(f"completions {r.status_code}")
                continue
            if r.status_code != 200:
                text_body = r.text[:200]
                r.close()
                last = RuntimeError(f"completions HTTP {r.status_code}: {text_body}")
                continue
            # business errors arrive as HTTP 200 + JSON body on the SSE socket
            it = r.iter_lines()
            first = b""
            for line in it:
                if line:
                    first = line
                    break
            if first and not first.startswith(b"data:"):
                blob = first.decode("utf-8", "replace")[:200]
                r.close()
                if "RateLimited" in blob or "Unauthorized" in blob:
                    raise QuotaDone(blob)
                if "Bad_Request" in blob:
                    raise BadInput(blob)
                last = RuntimeError(blob)
                continue
            mark_egress_ok(egress)
            rid = ""
            if first.startswith(b"data:"):
                ev = parse_event(first)
                if ev and isinstance(ev.get("response.created"), dict):
                    rid = str(ev["response.created"].get("response_id") or "")
            return _Chain(first, it, r), cid, rid
        except (Throttled, QuotaDone, BadInput) as e:
            if isinstance(e, (QuotaDone, BadInput)):
                raise
            last = e
        except Exception as e:
            last = e
    if isinstance(last, (QuotaDone, BadInput)):
        raise last
    raise Throttled(str(last or "no egress"))


class _Chain:
    """Iterator that re-emits the peeked first line then the rest."""

    def __init__(self, first: bytes, it, resp: requests.Response) -> None:
        self.first = first
        self.it = it
        self.resp = resp

    def __iter__(self):
        if self.first:
            yield self.first
        yield from self.it

    def close(self) -> None:
        try:
            self.resp.close()
        except Exception:
            pass


def parse_event(line: bytes) -> Optional[Dict[str, Any]]:
    if not line:
        return None
    s = line.decode("utf-8", "replace").strip()
    if not s.startswith("data:"):
        return None
    raw = s[5:].strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def stream_events(messages: List[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    """Turn an OpenAI message list into upstream SSE events."""
    last: Optional[Exception] = None
    for _ in range(4):
        # Upstream keeps no usable memory per chat_id for guest mode (verified:
        # a second turn on the same chat_id answers as if the chat were new), so
        # always flatten the OpenAI history into a single message.
        hit = None
        chat_id, ident, parent, text = None, pick_identity(), "", flatten(messages)
        if ident is None:
            raise QuotaDone("no guest identity left (harvest more MuMU clones)")
        try:
            resp, chat_id, rid = _open(ident, chat_id, text, parent)
        except QuotaDone as e:
            STATS["quota_rotated"] += 1
            kill_identity(ident)
            last = e
            continue
        except BadInput:
            # chat_id may be stale/foreign: retry once as a fresh flat prompt
            if hit:
                with LOCK:
                    CONV.pop(_turn_key(messages[:-1]), None)
                ident2 = pick_identity()
                if ident2 is None:
                    raise QuotaDone("no guest identity left")
                resp, chat_id, rid = _open(ident2, None, flatten(messages), "")
                ident = ident2
            else:
                raise
        except Throttled as e:
            STATS["throttled"] += 1
            last = e
            time.sleep(1.0 + random.random() * 1.5)
            continue
        mark_used(ident)
        conv_store(messages, chat_id, ident, rid)
        try:
            for line in resp:
                ev = parse_event(line)
                if ev is None:
                    continue
                yield ev
            return
        finally:
            resp.close()
    raise last or RuntimeError("upstream unavailable")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _auth(req: Request) -> Optional[JSONResponse]:
    if not API_KEY:
        return None
    h = req.headers.get("authorization", "")
    key = h[7:].strip() if h.lower().startswith("bearer ") else (req.headers.get("x-api-key") or "").strip()
    if key == API_KEY:
        return None
    return JSONResponse(status_code=401, content={
        "error": {"message": "invalid api key", "type": "invalid_request_error", "code": "invalid_api_key"}})


def _err(status: int, msg: str, typ: str = "upstream_error", code: str = "") -> JSONResponse:
    e: Dict[str, Any] = {"message": msg, "type": typ}
    if code:
        e["code"] = code
    return JSONResponse(status_code=status, content={"error": e})


def _collect(messages: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """Runs in a worker thread - never call this from the event loop directly."""
    parts: List[str] = []
    usage: Dict[str, Any] = {}
    for ev in stream_events(messages):
        if ev.get("usage"):
            usage = ev["usage"]
        for ch in ev.get("choices") or []:
            c = (ch.get("delta") or {}).get("content") or ""
            if c:
                parts.append(c)
    return "".join(parts), usage


@app.get("/health")
async def health():
    with LOCK:
        alive = sum(1 for i in IDENTS if not i.dead)
        convs = len(CONV)
    return {"ok": alive > 0, "model": MODEL, "identities": len(IDENTS), "alive": alive,
            "messages_left": quota_left(), "conversations": convs, "egress": len(EGRESS),
            **STATS}


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "qwen",
                                        "context_length": 2_000_000}]}


@app.get("/v1/models/{model_id}")
async def model_detail(model_id: str):
    return {"id": model_id, "object": "model", "owned_by": "qwen", "context_length": 2_000_000}


@app.post("/admin/identities")
async def add_identities(req: Request):
    if ADMIN_KEY and req.headers.get("x-admin-key") != ADMIN_KEY:
        return _err(401, "bad admin key", "auth_error")
    try:
        payload = await req.json()
    except Exception:
        return _err(400, "bad json", "invalid_request_error")
    items = payload if isinstance(payload, list) else (payload.get("identities") or [payload])
    added = 0
    with LOCK:
        seen = {i.umid for i in IDENTS}
        for d in items:
            umid = (d.get("umid") or "").strip()
            wua = (d.get("wua") or "").strip()
            if not umid.startswith("ai") or len(wua) < 100 or umid in seen:
                continue
            IDENTS.append(Identity(umid, wua, d.get("ua", "")))
            seen.add(umid)
            added += 1
        save_identities()
    return {"added": added, "total": len(IDENTS), "messages_left": quota_left()}


@app.post("/admin/reset")
async def reset_quota(req: Request):
    """Daily reset: guest quota is restored server-side around 00:00 UTC."""
    if ADMIN_KEY and req.headers.get("x-admin-key") != ADMIN_KEY:
        return _err(401, "bad admin key", "auth_error")
    with LOCK:
        for ident in IDENTS:
            ident.used = 0
            ident.dead = False
        CONV.clear()
        save_identities()
    return {"reset": len(IDENTS), "messages_left": quota_left()}


@app.get("/admin/identities")
async def list_identities():
    with LOCK:
        return {"total": len(IDENTS), "messages_left": quota_left(),
                "items": [i.to_dict() for i in IDENTS]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    err = _auth(req)
    if err:
        return err
    try:
        body = await req.json()
    except Exception:
        return _err(400, "invalid JSON", "invalid_request_error")
    messages = body.get("messages") or []
    if not isinstance(messages, list) or not messages:
        return _err(400, "messages required", "invalid_request_error")
    chars = sum(len(text_of(m.get("content"))) for m in messages if isinstance(m, dict))
    if chars > MAX_INPUT_CHARS:
        return _err(400, f"input {chars} chars above measured limit {MAX_INPUT_CHARS}",
                    "invalid_request_error", "context_length_exceeded")
    joined = "".join(text_of(m.get("content")) for m in messages if isinstance(m, dict))
    est = estimate_tokens(joined)
    if est > MAX_INPUT_TOKENS:
        return _err(400, f"estimated {est} tokens above safe limit {MAX_INPUT_TOKENS} "
                         f"(CJK counts ~1.5 chars/token; measured max is 408,993 tokens)",
                    "invalid_request_error", "context_length_exceeded")

    want_stream = bool(body.get("stream"))
    if not rate_ok():
        return _err(429, f"local rate limit {RATE_PER_MIN}/min (protects egress IP from WAF 419)",
                    "rate_limit_error")
    STATS["requests"] += 1
    cid = "chatcmpl-" + uuid.uuid4().hex[:20]
    created = int(time.time())

    if not want_stream:
        try:
            text, usage = await run_in_threadpool(_collect, messages)
        except QuotaDone as e:
            return _err(429, f"guest quota exhausted: {e}", "rate_limit_error")
        except Exception as e:
            STATS["errors"] += 1
            return _err(502, f"{type(e).__name__}: {str(e)[:300]}")
        if not text:
            STATS["errors"] += 1
            return _err(502, "empty upstream response")
        return {"id": cid, "object": "chat.completion", "created": created, "model": MODEL,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": int(usage.get("input_tokens") or 0),
                          "completion_tokens": int(usage.get("output_tokens") or 0),
                          "total_tokens": int(usage.get("total_tokens") or 0)}}

    def gen() -> Iterator[str]:
        STATS["streams"] += 1
        usage: Dict[str, Any] = {}
        yield "data: " + json.dumps({
            "id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                         "finish_reason": None}]}, ensure_ascii=False) + "\n\n"
        try:
            for ev in stream_events(messages):
                if ev.get("usage"):
                    usage = ev["usage"]
                for ch in ev.get("choices") or []:
                    c = (ch.get("delta") or {}).get("content") or ""
                    if not c:
                        continue
                    yield "data: " + json.dumps({
                        "id": cid, "object": "chat.completion.chunk", "created": created,
                        "model": MODEL,
                        "choices": [{"index": 0, "delta": {"content": c}, "finish_reason": None}]},
                        ensure_ascii=False) + "\n\n"
        except Exception as e:
            yield "data: " + json.dumps({"error": {"message": f"{type(e).__name__}: {str(e)[:200]}",
                                                   "type": "upstream_error"}},
                                        ensure_ascii=False) + "\n\n"
        finally:
            yield "data: " + json.dumps({
                "id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": int(usage.get("input_tokens") or 0),
                          "completion_tokens": int(usage.get("output_tokens") or 0),
                          "total_tokens": int(usage.get("total_tokens") or 0)}},
                ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    load_identities()
    threading.Thread(target=warm_egress, daemon=True).start()
    threading.Thread(target=state_flusher, daemon=True).start()
    uvicorn.run(app, host=os.environ.get("QWEN_STUDIO_HOST", "0.0.0.0"),
                port=int(os.environ.get("QWEN_STUDIO_PORT", "8022")), log_level="info")
