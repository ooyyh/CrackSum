"""Qwen Studio（ai.qwenlm.chat.android）匿名协议。

协议要点（从 App 逆向 + 实测得出）：
  GET  /                          -> acw_tc / x-ap cookie
  POST /api/v2/chats/new          {"chat_mode":"normal","project_id":null}
  POST /api/v2/chat/completions?chat_id=..   只带 1 条 message，stream 必须 true
请求头必须有 x-mini-wua（SecurityGuard 设备签名），身份池由管理端注入。
"""
from __future__ import annotations

import json
import logging
import random
import string
import threading
import time
import uuid
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional

import requests

from .. import egress, settings
from ..egress import pool_for

POOL = pool_for("qwen")
from .base import Upstream, UpstreamError, new_completion, text_of

log = logging.getLogger("qwen")

LOCK = threading.RLock()


class Identity:
    __slots__ = ("umid", "wua", "ua", "used", "dead")

    def __init__(self, umid: str, wua: str, ua: str = "", used: int = 0) -> None:
        self.umid = umid
        self.wua = wua
        self.ua = ua or settings.QWEN_UA
        self.used = used
        self.dead = used >= settings.QWEN_MSGS_PER_ID

    def to_dict(self) -> Dict[str, Any]:
        return {"umid": self.umid, "wua": self.wua, "ua": self.ua,
                "used": self.used, "dead": self.dead}


IDENTS: List[Identity] = []
_DIRTY = False


def _load() -> None:
    f = settings.QWEN_IDENT_FILE
    if not f.exists():
        return
    seen = set()
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        umid, wua = d.get("umid", ""), d.get("wua", "")
        if not umid.startswith("ai") or len(wua) < 100 or umid in seen:
            continue
        IDENTS.append(Identity(umid, wua, d.get("ua", ""), int(d.get("used") or 0)))
        seen.add(umid)


def _save() -> None:
    try:
        f = settings.QWEN_IDENT_FILE
        tmp = f.with_suffix(".tmp")
        tmp.write_text("\n".join(json.dumps(i.to_dict(), ensure_ascii=False) for i in IDENTS) + "\n",
                       encoding="utf-8")
        tmp.replace(f)
    except Exception:
        pass


def _flusher() -> None:
    global _DIRTY
    while True:
        time.sleep(3)
        if _DIRTY:
            with LOCK:
                _save()
                _DIRTY = False


def add_identities(items: List[Dict[str, Any]]) -> int:
    global _DIRTY
    added = 0
    with LOCK:
        seen = {i.umid for i in IDENTS}
        for d in items:
            umid, wua = (d.get("umid") or "").strip(), (d.get("wua") or "").strip()
            if not umid.startswith("ai") or len(wua) < 100 or umid in seen:
                continue
            IDENTS.append(Identity(umid, wua, d.get("ua", "")))
            seen.add(umid)
            added += 1
        _save()
        _DIRTY = False
    return added


def quota_left() -> int:
    with LOCK:
        return sum(max(0, settings.QWEN_MSGS_PER_ID - i.used) for i in IDENTS if not i.dead)


_WUAS: List[str] = []
_WUA_LOCK = threading.Lock()


def _load_wuas() -> None:
    """读 WUA 池（一行一个）。"""
    global _WUAS
    f = settings.QWEN_WUA_FILE
    try:
        if f.exists():
            lines = [l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
            with _WUA_LOCK:
                _WUAS = lines
            log.info("qwen: %d WUA(s) loaded", len(lines))
    except Exception as e:  # noqa: BLE001
        log.warning("qwen WUA load failed: %s", str(e)[:100])


_WUA_IDX = [0]


def _synth_identity() -> Optional[Identity]:
    """随机 UMID + 轮换 WUA。

    实测：一个 WUA ≈ 10 条额度（按设备算，跟 UMID / IP 无关），
    所以必须让每个合成身份轮到不同 WUA，否则一个 WUA 被打满整池都废。
    """
    with _WUA_LOCK:
        if not _WUAS:
            return None
        wua = _WUAS[_WUA_IDX[0] % len(_WUAS)]
        _WUA_IDX[0] += 1
    umid = "ai" + "".join(random.choice("0123456789abcdef") for _ in range(32))
    return Identity(umid, wua, getattr(settings, "QWEN_UA", ""), 0)


def _pick() -> Optional[Identity]:
    now = time.time()
    with LOCK:
        alive = [i for i in IDENTS if not i.dead and i.used < settings.QWEN_MSGS_PER_ID]
        if alive:
            alive.sort(key=lambda i: i.used)
            return alive[0]
    # 真身份用完 -> 用「随机 UMID + WUA」合成一个
    return _synth_identity()


def _mark_used(ident: Identity) -> None:
    global _DIRTY
    with LOCK:
        ident.used += 1
        if ident.used >= settings.QWEN_MSGS_PER_ID:
            ident.dead = True
        _DIRTY = True


_WUA_USED: dict = {}


def _kill(ident: Identity) -> None:
    global _DIRTY
    with LOCK:
        ident.dead = True
        ident.used = max(ident.used, settings.QWEN_MSGS_PER_ID)
        _DIRTY = True


def _headers(ident: Identity) -> Dict[str, str]:
    return {
        "User-Agent": ident.ua,
        "x-device-id": ident.umid,
        "x-utdid": "".join(random.choice(string.ascii_letters + string.digits) for _ in range(24)),
        "x-appkey": settings.QWEN_APPKEY,
        "x-app-ver": settings.QWEN_APPVER,
        "x-mini-wua": ident.wua,
        "x-request-id": str(uuid.uuid4()),
        "source": "app",
        "Accept-Language": "zh-CN",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _msg(text: str) -> List[Dict[str, Any]]:
    return [{"chat_type": "t2t", "content": text, "role": "user",
             "timestamp": int(time.time()), "models": [settings.QWEN_MODEL],
             "files": [], "childrenIds": [], "user_action": "chat"}]


def _flatten(messages: List[Dict[str, Any]]) -> str:
    names = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = [f"{names.get(str(m.get('role')).lower(), 'User')}: {text_of(m.get('content'))}"
             for m in messages]
    parts.append("Assistant:")
    return "\n\n".join(parts)


class _Throttled(Exception):
    pass


class _QuotaDone(Exception):
    pass


def _open(ident: Identity, text: str, budget: float = 30.0) -> requests.Response:
    """开一条 SSE：先直连（云主机 IP 通常干净），再轮换出口池。"""
    last: Optional[Exception] = None
    tries = max(2, settings.UPSTREAM_RETRIES * 2)
    for attempt in range(tries):
        if attempt == 0 and settings.QWEN_ALLOW_DIRECT:
            proxy = None
        else:
            proxy = POOL.pick()
        sess = requests.Session()
        sess.trust_env = False
        px = egress.proxies_for(proxy)
        if px:
            sess.proxies = px
        h = _headers(ident)
        try:
            r = sess.get("https://chat.qwen.ai/", headers=h, timeout=(4, min(8, budget)), stream=True)
            r.close()
            r = sess.post("https://chat.qwen.ai/api/v2/chats/new", headers=h,
                          data=json.dumps({"chat_mode": "normal", "project_id": None}),
                          timeout=(4, min(12, budget)))
            if r.status_code in (419, 403, 429):
                POOL.mark_bad(proxy)
                last = _Throttled(f"new {r.status_code}")
                continue
            j = r.json()
            if not j.get("success"):
                blob = json.dumps(j, ensure_ascii=False)
                if "RateLimited" in blob:
                    raise _QuotaDone(blob[:160])
                if "Unauthorized" in blob:
                    raise _QuotaDone(blob[:160])
                last = RuntimeError(blob[:160])
                continue
            cid = j["data"]["id"]
            body = {"stream": True, "incremental_output": True, "chat_id": cid,
                    "chat_mode": "normal", "model": settings.QWEN_MODEL,
                    "messages": _msg(text), "timestamp": int(time.time())}
            r = sess.post(f"https://chat.qwen.ai/api/v2/chat/completions?chat_id={cid}",
                          headers=h, data=json.dumps(body, ensure_ascii=False),
                          timeout=(4, min(settings.QWEN_TIMEOUT, budget)), stream=True)
            if r.status_code in (419, 403, 429):
                r.close()
                POOL.mark_bad(proxy)
                last = _Throttled(f"chat {r.status_code}")
                continue
            if r.status_code != 200:
                t = r.text[:160]
                r.close()
                last = RuntimeError(f"chat {r.status_code}: {t}")
                continue
            POOL.mark_good(proxy)
            return r
        except (_Throttled, _QuotaDone):
            raise
        except Exception as e:
            last = e
    if isinstance(last, _QuotaDone):
        raise last
    raise _Throttled(str(last or "no egress"))


def _parse(line: bytes) -> Optional[Dict[str, Any]]:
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


def _events(messages: List[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    last: Optional[Exception] = None
    deadline = time.time() + float(__import__("os").environ.get("QWEN_BUDGET", "45"))
    for _ in range(4):
        remaining = deadline - time.time()
        if remaining < 8:
            break
        ident = _pick()
        if ident is None:
            raise _QuotaDone("no guest identity left")
        try:
            resp = _open(ident, _flatten(messages), budget=remaining)
        except _QuotaDone as e:
            _kill(ident)
            last = e
            continue
        except _Throttled as e:
            last = e
            time.sleep(1 + random.random())
            continue
        _mark_used(ident)
        got_content = False
        try:
            for line in resp.iter_lines():
                ev = _parse(line)
                if ev is None:
                    continue
                for ch in ev.get("choices") or []:
                    if (ch.get("delta") or {}).get("content"):
                        got_content = True
                        break
                yield ev
            if got_content:
                return
            # 什么都没吐出来：这个身份废了，换下一个
            _kill(ident)
            last = RuntimeError("empty qwen stream")
        finally:
            resp.close()
    raise last or RuntimeError("upstream unavailable")


class QwenUpstream(Upstream):
    name = "qwen"
    models = [settings.QWEN_MODEL]

    @classmethod
    def bootstrap(cls) -> None:
        _load()
        _load_wuas()
        threading.Thread(target=_flusher, daemon=True).start()

    async def handle_chat(self, body: Dict[str, Any]):
        messages = body.get("messages") or []
        chars = sum(len(text_of(m.get("content"))) for m in messages)
        if chars > settings.QWEN_MAX_INPUT_CHARS:
            raise UpstreamError(f"input {chars} chars over limit", 400, "invalid_request_error")

        import asyncio

        if not body.get("stream"):
            def collect():
                parts, usage = [], {}
                for ev in _events(messages):
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        c = (ch.get("delta") or {}).get("content") or ""
                        if c:
                            parts.append(c)
                return "".join(parts), usage

            try:
                text, usage = await asyncio.wait_for(
                    asyncio.to_thread(collect),
                    timeout=float(__import__("os").environ.get("QWEN_HTTP_BUDGET", "55")))
            except asyncio.TimeoutError:
                raise UpstreamError("qwen: upstream timeout (no answer in budget)", 504,
                                    "upstream_timeout")
            except _QuotaDone as e:
                raise UpstreamError(f"quota exhausted: {e}", 429, "rate_limit_error")
            if not text:
                raise UpstreamError("empty upstream response")
            return new_completion(settings.QWEN_MODEL, text, {
                "prompt_tokens": int(usage.get("input_tokens") or 0),
                "completion_tokens": int(usage.get("output_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0)})

        return self._stream(messages)

    async def _stream(self, messages: List[Dict[str, Any]]) -> AsyncIterator[str]:
        from ..utils import to_async
        from .base import openai_chunk, openai_done
        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        created = int(time.time())

        def gen() -> Iterator[str]:
            usage: Dict[str, Any] = {}
            yield openai_chunk(cid, settings.QWEN_MODEL, created,
                               {"role": "assistant", "content": ""})
            try:
                for ev in _events(messages):
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        c = (ch.get("delta") or {}).get("content") or ""
                        if c:
                            yield openai_chunk(cid, settings.QWEN_MODEL, created, {"content": c})
            except Exception as e:
                yield "data: " + json.dumps(
                    {"error": {"message": f"{type(e).__name__}: {str(e)[:200]}",
                               "type": "upstream_error"}}, ensure_ascii=False) + "\n\n"
            finally:
                yield openai_chunk(cid, settings.QWEN_MODEL, created, {}, "stop", {
                    "prompt_tokens": int(usage.get("input_tokens") or 0),
                    "completion_tokens": int(usage.get("output_tokens") or 0),
                    "total_tokens": int(usage.get("total_tokens") or 0)})
                yield openai_done()

        async for chunk in to_async(gen()):
            yield chunk
