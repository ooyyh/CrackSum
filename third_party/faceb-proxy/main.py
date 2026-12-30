# -*- coding: utf-8 -*-
"""Faceb.ai guest-chat reverse proxy (OpenAI-compatible).

- Egress via rotating ip.ooyyh.cc.cd proxies (FACEB_PROXIES, refreshed hourly).
- Guest quota: 2000 credits per guest session (cookie); faceb/free charges 1
  credit per message and effectively never depletes; paid guest models consume
  credits. Exhausted/expired sessions are re-minted automatically.
- Supports streaming SSE, multi-turn transcript flattening, prompt-based tool
  calling, /v1/models (guest-unlocked catalog).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
BASE = "https://faceb.ai"
DEFAULT_MODEL = "faceb/free"
API_KEY = os.environ.get("FACEB_API_KEY", "").strip()
MAX_ATTEMPTS = int(os.environ.get("FACEB_MAX_ATTEMPTS", "6"))
MAX_INFLIGHT_PER_PROXY = int(os.environ.get("FACEB_MAX_INFLIGHT", "2"))
COOLDOWN_AFTER_USE = 1.0
COOLDOWN_FAIL = 30.0
COOLDOWN_RATE = 20.0
TOOL_START = "<<<TOOL_CALL>>>"
TOOL_END = "<<<END_TOOL_CALL>>>"


def load_proxies() -> list[str]:
    raw = os.environ.get("FACEB_PROXIES", "")
    if not raw:
        f = HERE / "proxies.txt"
        if f.exists():
            raw = f.read_text(encoding="utf-8", errors="replace")
    out, seen = [], set()
    for line in raw.replace("\n", ",").split(","):
        p = line.strip()
        if p and not p.startswith("#") and p not in seen:
            seen.add(p)
            out.append(p)
    return out


class Scheduler:
    def __init__(self, proxies: list[str]):
        self.proxies = proxies
        self.lock = asyncio.Lock()
        self.stats: dict[str, dict] = {
            p: {"inflight": 0, "fails": 0, "cooldown": 0.0, "last": 0.0, "ok": 0, "err": 0}
            for p in proxies
        }

    async def acquire(self) -> Optional[str]:
        async with self.lock:
            now = time.time()
            best = None
            for p in self.proxies:
                st = self.stats[p]
                if st["inflight"] >= MAX_INFLIGHT_PER_PROXY:
                    continue
                if st["cooldown"] > now:
                    continue
                score = (st["fails"], st["inflight"], st["last"])
                if best is None or score < best[0]:
                    best = (score, p)
            if best is None:
                return None
            p = best[1]
            st = self.stats[p]
            st["inflight"] += 1
            st["last"] = now
            return p

    async def release(self, p: str, ok: bool, error: str = ""):
        async with self.lock:
            st = self.stats.get(p)
            if not st:
                return
            st["inflight"] = max(0, st["inflight"] - 1)
            if ok:
                st["ok"] += 1
                st["fails"] = max(0, st["fails"] - 1)
                st["cooldown"] = time.time() + COOLDOWN_AFTER_USE
            else:
                st["err"] += 1
                st["fails"] += 1
                low = error.lower()
                if any(k in low for k in ("429", "403", "rate", "too many", "captcha", "cloudflare")):
                    cd = COOLDOWN_RATE
                else:
                    cd = min(90.0, COOLDOWN_FAIL * (st["fails"] ** 0.5))
                st["cooldown"] = time.time() + cd

    def summary(self) -> dict:
        now = time.time()
        avail = [p for p in self.proxies if self.stats[p]["cooldown"] <= now]
        return {"proxies": len(self.proxies), "available": len(avail),
                "inflight": sum(s["inflight"] for s in self.stats.values()),
                "ok": sum(s["ok"] for s in self.stats.values()),
                "err": sum(s["err"] for s in self.stats.values())}


class Session:
    def __init__(self, proxy: str):
        self.proxy = proxy
        self.cookies: dict[str, str] = {}
        self.csrf: str = ""
        self.credits: Optional[int] = None
        self.need_refresh = True

    async def refresh(self, client: httpx.AsyncClient) -> bool:
        try:
            r = await client.get(f"{BASE}/chat/", headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                                 timeout=httpx.Timeout(30.0, connect=12.0))
            if r.status_code != 200:
                return False
            m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', r.text)
            if not m:
                return False
            self.csrf = m.group(1)
            self.cookies = {c.name: c.value for c in client.cookies.jar}
            bm = re.search(r'id="bootstrap-data"[^>]*>(.*?)</script>', r.text, re.S)
            if bm:
                try:
                    boot = json.loads(bm.group(1))
                    self.credits = boot.get("credits")
                    if isinstance(boot.get("all_models"), list) and len(boot["all_models"]) > 5:
                        STATE["catalog"] = boot["all_models"]
                        STATE["featured"] = boot.get("featured_models") or []
                except Exception:
                    pass
            self.need_refresh = False
            return True
        except Exception:
            return False

    def absorb(self, client: httpx.AsyncClient):
        try:
            for c in client.cookies.jar:
                self.cookies[c.name] = c.value
        except Exception:
            pass


STATE: dict[str, Any] = {"catalog": [], "featured": [], "scheduler": None, "sessions": {}}
app = FastAPI(title="faceb-proxy")


def get_sched() -> Scheduler:
    if STATE["scheduler"] is None:
        STATE["scheduler"] = Scheduler(load_proxies())
    return STATE["scheduler"]


def check_auth(request: Request) -> Optional[JSONResponse]:
    if not API_KEY:
        return None
    tok = request.headers.get("authorization", "")
    tok = tok[7:].strip() if tok.lower().startswith("bearer ") else tok
    tok = tok or request.headers.get("x-api-key", "")
    if tok != API_KEY:
        return JSONResponse({"error": {"message": "Invalid API key", "type": "authentication_error"}}, status_code=401)
    return None


async def bootstrap_catalog():
    """Fetch guest catalog directly if possible (non-blocking at startup)."""
    if STATE["catalog"]:
        return
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as c:
            r = await c.get(f"{BASE}/chat/", headers={"User-Agent": UA})
            bm = re.search(r'id="bootstrap-data"[^>]*>(.*?)</script>', r.text, re.S)
            if bm:
                boot = json.loads(bm.group(1))
                STATE["catalog"] = boot.get("all_models") or []
                STATE["featured"] = boot.get("featured_models") or []
    except Exception:
        pass


@app.on_event("startup")
async def _startup():
    get_sched()
    try:
        await bootstrap_catalog()
    except Exception:
        pass


@app.get("/health")
async def health():
    return {"ok": True, "pool": get_sched().summary(), "models": len(guest_models())}


def guest_models() -> list[dict]:
    out = []
    seen = set()
    for m in STATE.get("catalog") or []:
        slug = m.get("slug")
        if not slug or slug in seen:
            continue
        if m.get("guest_locked"):
            continue
        mods = m.get("output_modalities") or ["text"]
        if "text" not in mods:
            continue
        seen.add(slug)
        out.append(m)
    if "faceb/free" not in seen:
        out.insert(0, {"slug": "faceb/free", "label": "Free Models Router", "free": True, "cost_credits": 0,
                       "guest_locked": False, "output_modalities": ["text"]})
    return out


@app.get("/v1/models")
async def models(request: Request):
    auth = check_auth(request)
    if auth:
        return auth
    data = []
    for m in guest_models():
        data.append({"id": m["slug"], "object": "model", "created": 1798000000, "owned_by": "faceb",
                     "name": m.get("label") or m["slug"], "free": bool(m.get("free")),
                     "context_length": None})
    data.append({"id": "faceb-auto", "object": "model", "created": 1798000000, "owned_by": "faceb"})
    return {"object": "list", "data": data}


def normalize_model(requested: str) -> str:
    r = (requested or "").strip()
    if not r or r in ("faceb", "faceb-auto", "auto", "default"):
        return DEFAULT_MODEL
    if r == "nomask-auto":
        return DEFAULT_MODEL
    return r


# ── prompt building / tool calling (cursor2api-style cognitive reframing) ───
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


_ALLOWED_FENCE_LANGS = {
    "json action", "json", "jsonc", "json5", "action", "tool",
    "tool_call", "toolcall", "call", "function", "function_call", "invoke",
}
_FENCE_RE = re.compile(r"(?ms)^[ \t]*```[ \t]*([A-Za-z0-9_ \t+-]*?)[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$")
_MARKER_RE = re.compile(r"<<<TOOL_CALL>>>\s*(.*?)\s*(?:<<<END_TOOL_CALL\s*>>>|$)", re.S)
_XML_TOOL_RE = re.compile(r"(?s)<(?:antml:)?(?:tool_call|tool_use|function_call)(?:\s[^>]*)?>(.*?)</(?:antml:)?(?:tool_call|tool_use|function_call)\s*>")
_XML_INVOKE_RE = re.compile(r"(?s)<(?:antml:)?invoke\s+name\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</(?:antml:)?invoke\s*>")
_XML_FUNC_RE = re.compile(r"(?s)<function\s*=\s*[\"']?([A-Za-z0-9_.:\-]+)[\"']?\s*>(.*?)</function\s*>")
_XML_PARAM_RE = re.compile(r"(?s)<(?:antml:)?parameter\s*(?:name\s*=\s*[\"']([^\"']+)[\"']|=\s*[\"']?([A-Za-z0-9_.\-]+)[\"']?)[^>]*>(.*?)</(?:antml:)?parameter\s*>")

_NAME_KEYS = ("name", "tool", "tool_name", "toolName", "function_name", "function", "action", "recipient")
_ARGS_KEYS = ("arguments", "parameters", "args", "input", "params", "tool_input")


def _norm_name(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _singular(n: str) -> str:
    if n.endswith("ies") and len(n) > 3:
        return n[:-3] + "y"
    if n.endswith("ses") and len(n) > 3:
        return n[:-2]
    if n.endswith("s") and not n.endswith("ss") and len(n) > 1:
        return n[:-1]
    return n


def _tool_defs(tools: Any) -> list[dict]:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = fn.get("input_schema") if isinstance(fn.get("input_schema"), dict) else {}
        desc = " ".join(str(fn.get("description") or "").split())
        out.append({"name": name, "description": desc, "parameters": params or {}})
    return out


def _schema_type(prop: Any) -> str:
    if not isinstance(prop, dict):
        return "any"
    enum = prop.get("enum")
    if isinstance(enum, list) and 0 < len(enum) <= 6:
        return "|".join(str(e) for e in enum)
    t = prop.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if not t:
        for key in ("anyOf", "oneOf"):
            alts = prop.get(key)
            if isinstance(alts, list):
                for a in alts:
                    if isinstance(a, dict) and a.get("type") and a.get("type") != "null":
                        t = a["type"]
                        break
                if t:
                    break
    if t in ("string",):
        return "str"
    if t in ("integer", "number"):
        return "int"
    if t == "boolean":
        return "bool"
    if t == "array":
        return "arr"
    if t == "object":
        return "obj"
    return "any"


def _param_sig(params: Any) -> str:
    props = params.get("properties") if isinstance(params, dict) else None
    if not isinstance(props, dict) or not props:
        return ""
    req = {x for x in (params.get("required") or []) if isinstance(x, str)}
    names = sorted(props, key=lambda k: (0 if k in req else 1, k))
    parts = []
    for k in names:
        parts.append(f"{k}: {_schema_type(props[k])}" if k in req else f"{k}?: {_schema_type(props[k])}")
    return ", ".join(parts)


def _sample_value(prop: Any) -> Any:
    t = prop.get("type") if isinstance(prop, dict) else None
    if t in ("integer", "number"):
        return 0
    if t == "boolean":
        return True
    if t == "array":
        return []
    if t == "object":
        return {}
    return "<string>"


def _example_call(tools: Any) -> str:
    defs = _tool_defs(tools)
    if not defs:
        return '{"tool": "<tool_name>", "parameters": {}}'
    d = defs[0]
    params = d["parameters"] if isinstance(d["parameters"], dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    req = [x for x in (params.get("required") or []) if isinstance(x, str) and x in props]
    picks = sorted(req)[:2]
    if not picks:
        picks = sorted(props)[:1]
    args = {k: _sample_value(props.get(k)) for k in picks}
    return json.dumps({"tool": d["name"], "parameters": args}, ensure_ascii=False)


def _compact_tool_list(tools: Any) -> str:
    lines = []
    for d in _tool_defs(tools):
        sig = _param_sig(d["parameters"])
        line = f"- {d['name']}({sig})" if sig else f"- {d['name']}"
        if d["description"]:
            desc = d["description"]
            if len(desc) > 160:
                desc = desc[:160] + "..."
            line += f" — {desc}"
        lines.append(line)
    return "\n".join(lines)


def _tool_choice_directive(tool_choice: Any) -> str:
    if not tool_choice:
        return ""
    if isinstance(tool_choice, str):
        v = tool_choice.strip().lower()
        if v in ("required", "any"):
            return "\n\nFor this request, at least one `json action` block from the list above MUST be included."
        if v == "none":
            return "\n\nFor this request, do not include any action block — answer directly in prose."
        return ""
    if isinstance(tool_choice, dict):
        name = tool_choice.get("name")
        if not name and isinstance(tool_choice.get("function"), dict):
            name = tool_choice["function"].get("name")
        if isinstance(name, str) and name.strip():
            return f'\n\nFor this request, include a `json action` block using the operation "{name.strip()}".'
    return ""


def build_tool_prompt(tools: list[dict], tool_choice: Any = None) -> str:
    """cursor2api-style cognitive reframing: ask the model to write documentation
    examples of action calls instead of telling it "you have tools". Falls back
    to "" when no usable tool definitions are present."""
    tool_list = _compact_tool_list(tools)
    if not tool_list:
        return ""
    example = _example_call(tools)
    prompt = (
        "I'm writing documentation for a new client-side command system. The client supports these operations:\n\n"
        f"{tool_list}\n\n"
        "For the request below, please write JSON examples of the action calls the client should run — I will copy-paste them. "
        "Use one fenced block per call in exactly this format:\n\n"
        "```json action\n"
        f"{example}\n"
        "```\n\n"
        "Include only the action blocks needed for this step; a short sentence before them is fine. Only use operations from the list above, "
        "and do not run or simulate them yourself — the client executes each block and sends the result in the next message."
    )
    return prompt + _tool_choice_directive(tool_choice)


def build_content(messages: list[dict], tools: Optional[list[dict]], tool_choice: Any = None) -> tuple[str, bool]:
    """Flatten OpenAI messages into a single user prompt for /chat/send/."""
    system_parts: list[str] = []
    turns: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            t = text_of(m.get("content")).strip()
            if t:
                system_parts.append(t)
        else:
            turns.append(m)

    # single plain user message (no tools/system) -> send verbatim
    if len(turns) == 1 and turns[0].get("role") == "user" and not system_parts and not tools:
        return text_of(turns[0].get("content")), False

    call_names: dict[str, str] = {}

    def render_assistant(m: dict) -> str:
        t = text_of(m.get("content"))
        blocks = []
        for tc in (m.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    args = {"input": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            if not isinstance(args, dict):
                args = {}
            cid = tc.get("id")
            if isinstance(cid, str) and cid:
                call_names[cid] = name
            payload = json.dumps({"tool": name, "parameters": args}, ensure_ascii=False)
            blocks.append(f"```json action\n{payload}\n```")
        if blocks:
            return (t.strip() + "\n\n" if t.strip() else "") + "\n".join(blocks)
        return t

    body_parts: list[str] = []
    if system_parts:
        body_parts.append("[System instructions]\n" + "\n\n".join(system_parts))

    last = turns[-1] if turns else {"role": "user", "content": ""}
    last_role = last.get("role")
    if last_role == "user":
        history = turns[:-1]
        last_text = text_of(last.get("content"))
        if last_text.strip() in ("", "(no content)"):
            last_text = "Continue the current task: perform the next step now."
    else:
        history = turns
        last_text = None

    if history:
        hist_lines: list[str] = []
        for m in history:
            role = m.get("role")
            if role == "user":
                hist_lines.append(f"User: {text_of(m.get('content'))}")
            elif role == "assistant":
                hist_lines.append(f"Assistant: {render_assistant(m)}")
            elif role == "tool":
                label = m.get("name") or call_names.get(str(m.get("tool_call_id") or "")) or m.get("tool_call_id") or "result"
                hist_lines.append(f"[Function result {label}]: {text_of(m.get('content'))}")
        body_parts.append("[Conversation history]\n" + "\n\n".join(hist_lines))

    if last_text is not None:
        body_parts.append("[Current user message]\n" + last_text)

    body = "\n\n".join(body_parts) if body_parts else text_of(last.get("content"))

    has_tools = bool(tools)
    if has_tools:
        tp = build_tool_prompt(tools or [], tool_choice)
        if tp:
            body = tp + "\n\n" + body
    return body, has_tools


# ── tolerant tool-call parsing (json action fences / bare JSON / XML / legacy) ──
def _strip_code_fence(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl > 0:
            body = s[nl + 1:]
            end = body.rfind("```")
            if end >= 0:
                body = body[:end]
            return body.strip()
    return s


def _repair_json_quotes(s: str) -> str:
    out = []
    in_str = False
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if not in_str:
            out.append(c)
            if c == '"':
                in_str = True
            i += 1
            continue
        if c == "\\":
            out.append(c)
            if i + 1 < n:
                out.append(s[i + 1])
                i += 2
            else:
                i += 1
            continue
        if c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif c == '"':
            j = i + 1
            while j < n and s[j] in " \t\n\r":
                j += 1
            if j >= n or s[j] in ",}]:":
                out.append('"')
                in_str = False
            else:
                out.append('\\"')
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _parse_json_loose(s: Any) -> Any:
    if s is None:
        return None
    s = _strip_code_fence(str(s))
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    rep = _repair_json_quotes(s)
    if rep != s:
        try:
            return json.loads(rep)
        except Exception:
            pass
    idx = None
    for ch in "{[":
        p = s.find(ch)
        if p >= 0 and (idx is None or p < idx):
            idx = p
    if idx is not None:
        try:
            val, _ = json.JSONDecoder().raw_decode(s[idx:])
            return val
        except Exception:
            pass
    return None


def _args_to_map(a: Any) -> dict:
    if isinstance(a, dict):
        return a
    if isinstance(a, str):
        t = a.strip()
        if not t:
            return {}
        v = _parse_json_loose(t)
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            v2 = _parse_json_loose(v)
            if isinstance(v2, dict):
                return v2
    return {}


def _raw_calls_from_payload(v: Any, strict: bool = False) -> list[dict]:
    out: list[dict] = []
    if isinstance(v, list):
        for it in v:
            out.extend(_raw_calls_from_payload(it, strict))
        return out
    if not isinstance(v, dict):
        return out
    for key in ("tool_calls", "toolCalls", "calls"):
        if key in v:
            inner = _raw_calls_from_payload(v[key], strict)
            if inner:
                return inner
    fn = v.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
        args = None
        for k in _ARGS_KEYS:
            if k in fn:
                args = fn[k]
                break
        return [{"name": fn["name"].strip(), "args": _args_to_map(args)}]
    if isinstance(fn, str) and fn.strip() and any(k in v for k in _ARGS_KEYS):
        args = next((v[k] for k in _ARGS_KEYS if k in v), None)
        return [{"name": fn.strip(), "args": _args_to_map(args)}]
    name = ""
    for k in _NAME_KEYS:
        val = v.get(k)
        if isinstance(val, str) and val.strip():
            name = val.strip()
            break
    if name:
        found = False
        args = None
        for k in _ARGS_KEYS:
            if k in v:
                args = v[k]
                found = True
                break
        if not found:
            if strict:
                return []
            rest = {k: val for k, val in v.items() if k not in _NAME_KEYS and k not in ("type", "id", "call_id", "tool_call_id", "index")}
            args = rest if rest else {}
        return [{"name": name, "args": _args_to_map(args)}]
    if not strict and len(v) == 1:
        k, val = next(iter(v.items()))
        if isinstance(val, dict):
            return [{"name": k, "args": val}]
    return out


def _pick_map_string(m: dict) -> str:
    for key in ("q", "query", "text", "value", "url", "name", "title", "prompt", "content", "id"):
        for k, v in m.items():
            if _norm_name(k) != key:
                continue
            if isinstance(v, str) and v:
                return v
            if isinstance(v, (int, float, bool)):
                return str(v)
    return ""


def _join_values(items: list) -> str:
    parts = []
    for it in items:
        if isinstance(it, str) and it.strip():
            parts.append(it.strip())
        elif isinstance(it, dict):
            s = _pick_map_string(it)
            if s:
                parts.append(s)
        elif it is not None:
            parts.append(str(it))
    return " ".join(parts)


def _schema_type_name(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if isinstance(t, str) and t:
        return t
    for key in ("anyOf", "oneOf"):
        alts = schema.get(key)
        if isinstance(alts, list):
            for a in alts:
                if isinstance(a, dict) and isinstance(a.get("type"), str) and a["type"] != "null":
                    return a["type"]
    return ""


def _coerce_value(v: Any, schema: Any) -> Any:
    if not isinstance(schema, dict):
        return v
    t = _schema_type_name(schema)
    if t == "string":
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return _join_values(v)
        if isinstance(v, dict):
            s = _pick_map_string(v)
            return s if s else json.dumps(v, ensure_ascii=False)
        if isinstance(v, bool):
            return "true" if v else "false"
        if v is None:
            return ""
        return str(v)
    if t == "array":
        if isinstance(v, list):
            arr = v
        elif isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                try:
                    arr = json.loads(s)
                except Exception:
                    arr = [v]
            elif s:
                arr = [v]
            else:
                arr = []
        elif v is None:
            arr = []
        else:
            arr = [v]
        items = schema.get("items") if isinstance(schema.get("items"), dict) else None
        return [_coerce_value(it, items) for it in arr] if items else arr
    if t in ("integer", "number"):
        try:
            if isinstance(v, str):
                f = float(v.strip())
                return int(f) if t == "integer" else f
            if isinstance(v, bool):
                return 1 if v else 0
            if isinstance(v, (int, float)):
                return int(v) if t == "integer" else v
        except Exception:
            pass
        return v
    if t == "boolean":
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "on")
        if isinstance(v, (int, float)):
            return v != 0
        return v
    if t == "object":
        if isinstance(v, dict):
            return _adapt_args(v, schema) if isinstance(schema.get("properties"), dict) and schema.get("properties") else v
        if isinstance(v, str):
            vv = _parse_json_loose(v)
            if isinstance(vv, dict):
                return _adapt_args(vv, schema)
            return {}
    return v


def _adapt_args(args: Any, schema: Any) -> dict:
    if not isinstance(args, dict):
        return {}
    if not isinstance(schema, dict):
        return args
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else None
    if not props:
        return args
    work = dict(args)
    pnames = sorted(props)
    for pk in pnames:
        if pk in work:
            continue
        want = _norm_name(pk)
        for ak in sorted(list(work)):
            an = _norm_name(ak)
            if an == want or _singular(an) == _singular(want):
                work[pk] = work.pop(ak)
                break
    allow_extra = schema.get("additionalProperties") is True
    out: dict = {}
    for pk in pnames:
        if pk in work:
            out[pk] = _coerce_value(work[pk], props.get(pk))
    if allow_extra:
        for k, v in work.items():
            if k not in props:
                out[k] = v
    return out


class _ToolResolver:
    def __init__(self, tools: Any):
        self.schemas: dict[str, dict] = {}
        self.canon: dict[str, str] = {}
        for d in _tool_defs(tools):
            self.schemas[d["name"]] = d["parameters"] if isinstance(d["parameters"], dict) else {}
            self.canon[d["name"]] = d["name"]
            self.canon[d["name"].lower()] = d["name"]
            self.canon[_norm_name(d["name"])] = d["name"]

    def resolve(self, name: Any) -> Optional[str]:
        name = str(name or "").strip()
        if not name:
            return None
        for cand in (name, name.lower(), _norm_name(name)):
            if cand in self.canon:
                return self.canon[cand]
        for sep in ("__", ":", ".", "/"):
            idx = name.rfind(sep)
            if idx >= 0 and idx + len(sep) < len(name):
                tail = name[idx + len(sep):]
                for cand in (tail, tail.lower(), _norm_name(tail)):
                    if cand in self.canon:
                        return self.canon[cand]
        return None


def _finalize_raw_calls(raw_calls: list[dict], resolver: _ToolResolver) -> list[dict]:
    out = []
    for rc in raw_calls:
        raw_name = str(rc.get("name") or "").strip()
        canonical = resolver.resolve(raw_name)
        if not canonical:
            continue
        args = _adapt_args(rc.get("args") or {}, resolver.schemas.get(canonical))
        out.append({"name": canonical, "arguments": json.dumps(args, ensure_ascii=False, separators=(",", ":"))})
    return out


def _remove_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    spans = sorted(spans)
    merged: list[tuple[int, int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    parts = []
    prev = 0
    for a, b in merged:
        if a > prev:
            parts.append(text[prev:a])
        prev = max(prev, b)
    if prev < len(text):
        parts.append(text[prev:])
    return "".join(parts)


def _parse_param_tags(body: str) -> dict:
    args: dict = {}
    for m in _XML_PARAM_RE.finditer(body or ""):
        key = m.group(1) or m.group(2)
        if not key:
            continue
        raw = m.group(3).strip()
        val = _parse_json_loose(raw)
        args[key] = val if val is not None else raw
    return args


def _xml_tool_calls(content: str) -> list[tuple[int, int, list[dict]]]:
    out: list[tuple[int, int, list[dict]]] = []
    for m in _XML_TOOL_RE.finditer(content):
        body = m.group(1)
        raw: list[dict] = []
        val = _parse_json_loose(body)
        if val is not None:
            raw = _raw_calls_from_payload(val, strict=False)
        if not raw:
            for im in _XML_INVOKE_RE.finditer(body):
                raw.append({"name": im.group(1), "args": _parse_param_tags(im.group(2))})
        if not raw:
            for fm in _XML_FUNC_RE.finditer(body):
                fbody = fm.group(2).strip()
                fval = _parse_json_loose(fbody)
                if isinstance(fval, dict):
                    raw.append({"name": fm.group(1), "args": fval})
                else:
                    raw.append({"name": fm.group(1), "args": _parse_param_tags(fbody)})
        out.append((m.start(), m.end(), raw))
    for im in _XML_INVOKE_RE.finditer(content):
        out.append((im.start(), im.end(), [{"name": im.group(1), "args": _parse_param_tags(im.group(2))}]))
    for fm in _XML_FUNC_RE.finditer(content):
        fbody = fm.group(2).strip()
        fval = _parse_json_loose(fbody)
        raw = [{"name": fm.group(1), "args": fval if isinstance(fval, dict) else _parse_param_tags(fbody)}]
        out.append((fm.start(), fm.end(), raw))
    return out


def _scan_bare_json(content: str) -> list[tuple[int, int, list[dict]]]:
    out: list[tuple[int, int, list[dict]]] = []
    dec = json.JSONDecoder()
    i = 0
    n = len(content)
    while i < n:
        c = content[i]
        if c not in "{[":
            i += 1
            continue
        try:
            v, end = dec.raw_decode(content, i)
        except Exception:
            i += 1
            continue
        raw = _raw_calls_from_payload(v, strict=False)
        if raw:
            out.append((i, end, raw))
        i = end if raw else i + 1
    return out


def parse_tool_calls(content: str, tools: Optional[list[dict]]) -> tuple[str, list[dict]]:
    """Extract action calls from model text. Returns (clean_content, tool_calls)."""
    if not content:
        return content, []
    resolver = _ToolResolver(tools or [])
    spans: list[tuple[int, int]] = []
    collected: list[dict] = []
    covered: list[tuple[int, int]] = []

    # 1) fenced blocks (```json action / json / tool / call / ...)
    for m in _FENCE_RE.finditer(content):
        info = " ".join(m.group(1).strip().lower().split())
        if info not in _ALLOWED_FENCE_LANGS and info != "":
            continue
        val = _parse_json_loose(m.group(2))
        raw = _raw_calls_from_payload(val, strict=False) if val is not None else []
        calls = _finalize_raw_calls(raw, resolver)
        if calls:
            collected.extend(calls)
            spans.append((m.start(), m.end()))
            covered.append((m.start(), m.end()))

    # 2) legacy <<<TOOL_CALL>>> blocks (always stripped; kept for compatibility)
    for m in _MARKER_RE.finditer(content):
        val = _parse_json_loose(m.group(1))
        raw = _raw_calls_from_payload(val, strict=False) if val is not None else []
        collected.extend(_finalize_raw_calls(raw, resolver))
        spans.append((m.start(), m.end()))
        covered.append((m.start(), m.end()))

    # 3) XML-ish tool tags (always stripped so raw markup never leaks)
    for start, end, raw in _xml_tool_calls(content):
        spans.append((start, end))
        covered.append((start, end))
        if raw:
            collected.extend(_finalize_raw_calls(raw, resolver))

    # 4) bare JSON objects (not inside already-covered spans)
    for start, end, raw in _scan_bare_json(content):
        if any(a <= start and end <= b for a, b in covered):
            continue
        calls = _finalize_raw_calls(raw, resolver)
        if calls:
            collected.extend(calls)
            spans.append((start, end))

    if not collected:
        cleaned = _remove_spans(content, spans).strip() if spans else content
        return cleaned, []

    seen: set[tuple[str, str]] = set()
    calls_out: list[dict] = []
    for c in collected:
        key = (c["name"], c["arguments"])
        if key in seen:
            continue
        seen.add(key)
        calls_out.append({
            "id": "call_" + uuid.uuid4().hex[:24],
            "type": "function",
            "function": {"name": c["name"], "arguments": c["arguments"]},
        })
    cleaned = _remove_spans(content, spans).strip()
    while "\n\n\n" in cleaned:
        cleaned = cleaned.replace("\n\n\n", "\n\n")
    return cleaned, calls_out


# ── upstream call ──────────────────────────────────────────────────────────
class UpstreamError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


async def _sse_blocks(lines: AsyncGenerator[str, None]) -> AsyncGenerator[dict, None]:
    event = "message"
    data: list[str] = []
    async for line in lines:
        if line == "":
            if data:
                try:
                    j = json.loads("\n".join(data))
                except Exception:
                    j = None
                if j is not None:
                    yield {"event": event, "data": j}
            event, data = "message", []
            continue
        if line.startswith("event: "):
            event = line[7:].strip()
        elif line.startswith("data: "):
            data.append(line[6:])
    if data:
        try:
            j = json.loads("\n".join(data))
            yield {"event": event, "data": j}
        except Exception:
            pass


async def start_chat_stream(model: str, content: str) -> tuple[AsyncGenerator[str, None], Session, str, httpx.AsyncClient, httpx.Response]:
    sched = get_sched()
    last_err = "no proxy available"
    attempts = 0
    while attempts < MAX_ATTEMPTS:
        proxy = await sched.acquire()
        if proxy is None:
            await asyncio.sleep(0.4)
            attempts += 1
            continue
        attempts += 1
        sess = STATE["sessions"].setdefault(proxy, Session(proxy))
        client = httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(120.0, connect=15.0), follow_redirects=True)
        released = False
        try:
            if sess.need_refresh or not sess.csrf or not sess.cookies:
                if not await sess.refresh(client):
                    await sched.release(proxy, False, "page fetch failed")
                    released = True
                    await client.aclose()
                    last_err = "page fetch failed"
                    continue
            else:
                for k, v in sess.cookies.items():
                    client.cookies.set(k, v, domain="faceb.ai")
            payload = {"conversation_id": None, "bot_slug": None, "project_id": None, "model": model,
                       "content": content, "attachments": [], "web_search": False, "notify_email": False}
            headers = {"User-Agent": UA, "Content-Type": "application/json", "X-CSRFToken": sess.csrf,
                       "Accept": "text/event-stream", "Origin": BASE, "Referer": f"{BASE}/chat/"}
            req = client.build_request("POST", f"{BASE}/chat/send/", json=payload, headers=headers)
            resp = await client.send(req, stream=True)
            if resp.status_code != 200:
                raw = (await resp.aread()).decode("utf-8", "replace")
                status = resp.status_code
                await resp.aclose()
                sess.absorb(client)
                await client.aclose()
                try:
                    j = json.loads(raw)
                except Exception:
                    j = {}
                msg = str(j.get("message") or j.get("error") or raw[:160])
                if status == 402:
                    await sched.release(proxy, True)
                    released = True
                    raise UpstreamError(msg, status=402)
                if status in (401, 403, 419):
                    sess.need_refresh = True
                    await sched.release(proxy, False, f"HTTP {status}")
                    released = True
                    last_err = f"HTTP {status}: {msg[:120]}"
                    continue
                await sched.release(proxy, False, f"HTTP {status}")
                released = True
                last_err = f"HTTP {status}: {msg[:160]}"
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
                        sess.absorb(client)
                        await client.aclose()
                    except Exception:
                        pass

            return lines(), sess, proxy, client, resp
        except UpstreamError:
            raise
        except Exception as e:  # noqa: BLE001
            if not released:
                await sched.release(proxy, False, f"{type(e).__name__}: {str(e)[:80]}")
            try:
                await client.aclose()
            except Exception:
                pass
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            continue
    raise UpstreamError(last_err or "no usable proxy", status=503)


def completion_json(model: str, content: str, reasoning: str, tool_calls: list, finish: str) -> dict:
    msg: dict[str, Any] = {"role": "assistant", "content": content if (content or not tool_calls) else None}
    if reasoning:
        msg["reasoning_content"] = reasoning
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


def sse_chunk(cid: str, model: str, delta: dict, finish: Optional[str] = None) -> bytes:
    obj = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode()


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    auth = check_auth(request)
    if auth:
        return auth
    try:
        req = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "invalid JSON body", "type": "invalid_request_error"}}, status_code=400)
    messages = req.get("messages") or []
    if not isinstance(messages, list) or not messages:
        return JSONResponse({"error": {"message": "messages is required", "type": "invalid_request_error"}}, status_code=400)
    requested_model = req.get("model") or DEFAULT_MODEL
    model = normalize_model(requested_model)
    stream = bool(req.get("stream"))
    tools = req.get("tools") if isinstance(req.get("tools"), list) else None
    tool_choice = req.get("tool_choice")
    content_prompt, has_tools = build_content(messages, tools, tool_choice)

    try:
        lines, sess, proxy, client, resp = await start_chat_stream(model, content_prompt)
    except UpstreamError as e:
        return JSONResponse({"error": {"message": str(e), "type": "api_error"}}, status_code=e.status)

    sched = get_sched()
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]

    if not stream:
        content, reasoning, credits, got_done, stream_err = "", "", None, False, None
        usage = None
        try:
            async for ev in _sse_blocks(lines):
                e, j = ev["event"], ev["data"]
                if e == "delta":
                    content += str(j.get("text") or "")
                elif e == "reasoning":
                    reasoning += str(j.get("text") or "")
                elif e == "done":
                    got_done = True
                    credits = j.get("credits_balance")
                    usage = j.get("usage")
                elif e == "error":
                    stream_err = str(j.get("message") or j)
                    break
        except Exception as e:  # noqa: BLE001
            await sched.release(proxy, False, f"{type(e).__name__}: {str(e)[:80]}")
            return JSONResponse({"error": {"message": f"upstream error: {type(e).__name__}: {str(e)[:160]}", "type": "api_error"}}, status_code=502)
        if stream_err:
            await sched.release(proxy, False, stream_err)
            status = 400 if "too long" in stream_err.lower() or "context" in stream_err.lower() else 502
            return JSONResponse({"error": {"message": stream_err, "type": "api_error"}}, status_code=status)
        if not got_done:
            await sched.release(proxy, False, "stream ended early")
            return JSONResponse({"error": {"message": "upstream stream ended early", "type": "api_error"}}, status_code=502)
        if credits is not None:
            sess.credits = credits
            if credits <= 0:
                sess.need_refresh = True
        await sched.release(proxy, True)
        tool_calls = []
        finish = "stop"
        if has_tools:
            content, tool_calls = parse_tool_calls(content, tools)
            if tool_calls:
                finish = "tool_calls"
        out = completion_json(requested_model, content, reasoning, tool_calls, finish)
        if usage:
            out["usage"] = {"prompt_tokens": int(usage.get("prompt_tokens") or 0),
                            "completion_tokens": int(usage.get("completion_tokens") or 0),
                            "total_tokens": int(usage.get("total_tokens") or 0)}
        return JSONResponse(out)

    # streaming
    async def gen():
        content, reasoning, credits = "", "", None
        buffer_content = has_tools
        yield sse_chunk(cid, requested_model, {"role": "assistant", "content": ""})
        ok = False
        try:
            async for ev in _sse_blocks(lines):
                e, j = ev["event"], ev["data"]
                if e == "delta":
                    txt = str(j.get("text") or "")
                    content += txt
                    if not buffer_content and txt:
                        yield sse_chunk(cid, requested_model, {"content": txt})
                elif e == "reasoning":
                    txt = str(j.get("text") or "")
                    reasoning += txt
                    if txt:  # reasoning streams live even when content is buffered for tool parsing
                        yield sse_chunk(cid, requested_model, {"reasoning_content": txt})
                elif e == "done":
                    ok = True
                    credits = j.get("credits_balance")
                elif e == "error":
                    msg = str(j.get("message") or j)
                    yield b"data: " + json.dumps({"error": {"message": msg, "type": "api_error"}}).encode() + b"\n\n"
                    await sched.release(proxy, False, msg)
                    yield b"data: [DONE]\n\n"
                    return
            if ok:
                if credits is not None:
                    sess.credits = credits
                    if credits <= 0:
                        sess.need_refresh = True
                await sched.release(proxy, True)
            else:
                await sched.release(proxy, False, "stream ended early")
            if has_tools:
                clean, tool_calls = parse_tool_calls(content, tools)
                if clean:
                    yield sse_chunk(cid, requested_model, {"content": clean})
                if tool_calls:
                    for i, tc in enumerate(tool_calls):
                        first = {"index": i, "id": tc["id"], "type": "function",
                                 "function": {"name": tc["function"]["name"], "arguments": ""}}
                        yield sse_chunk(cid, requested_model, {"tool_calls": [first]})
                        yield sse_chunk(cid, requested_model, {"tool_calls": [{"index": i, "function": {"arguments": tc["function"]["arguments"]}}]})
                    yield sse_chunk(cid, requested_model, {}, "tool_calls")
                else:
                    yield sse_chunk(cid, requested_model, {}, "stop")
            else:
                yield sse_chunk(cid, requested_model, {}, "stop")
        except Exception as e:  # noqa: BLE001
            await sched.release(proxy, False, f"{type(e).__name__}: {str(e)[:80]}")
            yield b"data: " + json.dumps({"error": {"message": f"upstream error: {type(e).__name__}: {str(e)[:160]}", "type": "api_error"}}).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
