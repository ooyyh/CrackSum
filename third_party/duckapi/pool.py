#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""duckapi pool manager + load-balancing router.

Spawns one duckapi process per working proxy (from /opt/duckapi/working.txt),
each with its own Duck.ai session and daily anonymous budget, and exposes a
single OpenAI-compatible endpoint on 127.0.0.1:8014 with failover:

- picks the least-busy live instance
- 429 (daily budget) / 451 (network blocked): marks the instance dead until the
  hourly refresh restarts the pool, and retries the request on another instance
- 5xx / connection errors: cooldown + failover
- 4xx client errors: passed through without blaming the instance
- streams the response through untouched
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

BASE = Path("/opt/duckapi")
WORKING = BASE / "working.txt"
BIN = BASE / "duckapi"
LOGDIR = Path("/var/log/duckapi")
ROUTER_PORT = int(os.environ.get("DUCKAPI_ROUTER_PORT", "8014"))
BASE_PORT = int(os.environ.get("DUCKAPI_BASE_PORT", "8101"))
MAX_INSTANCES = int(os.environ.get("DUCKAPI_WORKERS", "8"))
# Most reliable emulated-tool-calling model among the usable Duck.ai models.
DEFAULT_MODEL = os.environ.get("DUCKAPI_DEFAULT_MODEL", "claude-haiku-5-5").strip() or "claude-haiku-5-5"
# Models that Duck.ai lists but rejects for anonymous usage (ERR_MODEL_RESTRICTED /
# ERR_BAD_REQUEST) — hidden from /v1/models and remapped to the default model.
HIDDEN_MODELS = {
    m.strip().lower()
    for m in os.environ.get(
        "DUCKAPI_HIDDEN_MODELS",
        "gpt-6.1-terra,gpt-6.2-sol,claude-sonnet-5-5,claude-opus-5-5,tinfoil/gpt-oss-120b",
    ).split(",")
    if m.strip()
}


class Instance:
    def __init__(self, idx: int, port: int, proxy: str):
        self.idx = idx
        self.port = port
        self.proxy = proxy
        self.proc: Optional[subprocess.Popen] = None
        self.inflight = 0
        self.fails = 0
        self.last_used = 0.0
        self.cooldown_until = 0.0
        self.dead = False  # daily budget exhausted (429) / network blocked (451)
        self.ok_count = 0
        self.err_count = 0
        self.last_err = ""

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Pool:
    def __init__(self):
        self.instances: list[Instance] = []
        self.lock = asyncio.Lock()
        self.client: Optional[httpx.AsyncClient] = None
        self.monitor_task: Optional[asyncio.Task] = None

    def load_proxies(self) -> list[str]:
        if not WORKING.exists():
            return []
        out = []
        for line in WORKING.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                out.append(line)
        return out

    def spawn(self, inst: Instance):
        LOGDIR.mkdir(parents=True, exist_ok=True)
        log = open(LOGDIR / f"inst-{inst.port}.log", "ab", buffering=0)
        env = dict(os.environ)
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        inst.proc = subprocess.Popen(
            [BIN, "--no-tui", "--host", "127.0.0.1", "--port", str(inst.port), "--proxy", inst.proxy, "--model", DEFAULT_MODEL],
            stdout=log, stderr=subprocess.STDOUT, env=env,
        )

    async def wait_ready(self, inst: Instance, timeout: float = 25.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = await self.client.get(inst.url + "/healthz", timeout=2.0)
                if r.status_code == 200:
                    return True
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.4)
        inst.fails += 1
        inst.last_err = "instance not healthy after start"
        return False

    async def start(self):
        LOGDIR.mkdir(parents=True, exist_ok=True)
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )
        proxies = self.load_proxies()[:MAX_INSTANCES]
        for i, proxy in enumerate(proxies):
            inst = Instance(i, BASE_PORT + i, proxy)
            self.instances.append(inst)
            try:
                self.spawn(inst)
            except Exception as e:  # noqa: BLE001
                inst.fails += 1
                inst.last_err = f"spawn failed: {e}"
        if self.instances:
            await asyncio.gather(*(self.wait_ready(inst) for inst in self.instances))
        self.monitor_task = asyncio.create_task(self.monitor())

    async def stop(self):
        if self.monitor_task:
            self.monitor_task.cancel()
        for inst in self.instances:
            if inst.proc is not None and inst.proc.poll() is None:
                try:
                    inst.proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        try:
            if self.client:
                await self.client.aclose()
        except Exception:  # noqa: BLE001
            pass

    async def monitor(self):
        while True:
            await asyncio.sleep(3)
            for inst in self.instances:
                if inst.proc is not None and inst.proc.poll() is not None:
                    inst.fails += 1
                    inst.last_err = f"exited rc={inst.proc.returncode}"
                    inst.cooldown_until = 0.0
                    try:
                        self.spawn(inst)
                    except Exception as e:  # noqa: BLE001
                        inst.last_err = f"respawn failed: {e}"

    async def pick(self, exclude: set[int]) -> Optional[Instance]:
        now = time.time()
        async with self.lock:
            cands = [
                inst for inst in self.instances
                if inst.idx not in exclude and not inst.dead and inst.cooldown_until <= now
                and inst.proc is not None and inst.proc.poll() is None
            ]
            if not cands:
                return None
            cands.sort(key=lambda x: (x.inflight, x.fails, x.last_used))
            chosen = cands[0]
            chosen.inflight += 1
            chosen.last_used = now
            return chosen

    async def release(self, inst: Instance, ok: bool, status: Optional[int] = None, err: str = ""):
        async with self.lock:
            inst.inflight = max(0, inst.inflight - 1)
            inst.last_used = time.time()
            if ok:
                inst.ok_count += 1
                inst.fails = max(0, inst.fails - 1)
            else:
                inst.err_count += 1
                inst.fails += 1
                inst.last_err = err[:200]
                if status in (429, 451):
                    # daily anonymous budget exhausted / Duck.ai refuses this network
                    inst.dead = True
                else:
                    inst.cooldown_until = time.time() + min(120.0, 15.0 * inst.fails)


pool = Pool()
app = FastAPI(title="duckapi-pool")


@app.on_event("startup")
async def _startup():
    await pool.start()


@app.on_event("shutdown")
async def _shutdown():
    await pool.stop()


@app.get("/health")
async def health():
    now = time.time()
    live = [
        i for i in pool.instances
        if not i.dead and i.cooldown_until <= now and i.proc is not None and i.proc.poll() is None
    ]
    return {
        "ok": True,
        "instances": len(pool.instances),
        "healthy": len(live),
        "dead": sum(1 for i in pool.instances if i.dead),
        "inflight": sum(i.inflight for i in pool.instances),
        "ok_count": sum(i.ok_count for i in pool.instances),
        "err_count": sum(i.err_count for i in pool.instances),
        "detail": [
            {"port": i.port, "inflight": i.inflight, "dead": i.dead, "fails": i.fails,
             "ok": i.ok_count, "err": i.err_count, "last_err": i.last_err}
            for i in pool.instances
        ],
    }


@app.get("/v1/models")
async def list_models():
    """Forward the live model list, hiding models Duck.ai rejects for guests."""
    last = None
    tried: set[int] = set()
    while True:
        inst = await pool.pick(tried)
        if inst is None:
            break
        tried.add(inst.idx)
        try:
            r = await pool.client.get(inst.url + "/v1/models", timeout=20.0)
        except Exception as e:  # noqa: BLE001
            await pool.release(inst, False, None, f"{type(e).__name__}: {e}")
            last = (502, b'{"error":{"message":"duckapi upstream connection error","type":"api_error"}}', "application/json")
            continue
        if r.status_code != 200:
            await pool.release(inst, False, r.status_code, r.text[:160])
            last = (r.status_code, r.content, r.headers.get("content-type", "application/json"))
            continue
        await pool.release(inst, True)
        try:
            j = r.json()
            data = [m for m in (j.get("data") or []) if str(m.get("id", "")).lower() not in HIDDEN_MODELS]
            j["data"] = data
            return JSONResponse(j)
        except Exception:  # noqa: BLE001
            return Response(content=r.content, media_type="application/json")
    if last:
        status, content, ct = last
        return Response(content=content, status_code=status, media_type=ct)
    return JSONResponse({"error": {"message": "no duckapi instance available", "type": "api_error"}}, status_code=503)


@app.post("/admin/revive")
async def admin_revive():
    """Un-dead all instances (clears dead/cooldown counters) without restarting."""
    async with pool.lock:
        for inst in pool.instances:
            inst.dead = False
            inst.cooldown_until = 0.0
            inst.fails = 0
    return {"ok": True, "revived": len(pool.instances)}


@app.api_route("/{path:path}", methods=["GET", "POST", "DELETE", "OPTIONS"])
async def proxy_any(path: str, request: Request):
    body = await request.body()
    if path == "v1/chat/completions" and body:
        try:
            payload = json.loads(body)
            if isinstance(payload, dict):
                model = str(payload.get("model") or "").strip()
                if not model or model.lower() in HIDDEN_MODELS:
                    payload["model"] = DEFAULT_MODEL
                    body = json.dumps(payload, ensure_ascii=False).encode()
        except Exception:  # noqa: BLE001
            pass
    fwd = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in ("content-type", "accept", "authorization"):
            fwd[k] = v
    last = None  # (status, content bytes, content-type)
    tried: set[int] = set()
    while True:
        inst = await pool.pick(tried)
        if inst is None:
            break
        tried.add(inst.idx)
        req = pool.client.build_request(request.method, inst.url + "/" + path, content=body, headers=fwd)
        try:
            resp = await pool.client.send(req, stream=True)
        except Exception as e:  # noqa: BLE001
            await pool.release(inst, False, None, f"{type(e).__name__}: {str(e)[:120]}")
            last = (502, b'{"error":{"message":"duckapi upstream connection error","type":"api_error"}}', "application/json")
            continue
        if resp.status_code != 200:
            raw = await resp.aread()
            ct = resp.headers.get("content-type", "application/json")
            await resp.aclose()
            body_text = raw.decode("utf-8", "replace")
            if resp.status_code == 429 and "ERR_INPUT_LIMIT" in body_text:
                # Duck.ai returns 429 ERR_INPUT_LIMIT when the prompt/conversation
                # is too long — a client error, not an instance problem. Every
                # instance would fail the same way, so return 400 directly.
                await pool.release(inst, True, resp.status_code)
                detail = body_text
                try:
                    detail = str(json.loads(body_text).get("error", {}).get("message") or body_text)
                except Exception:  # noqa: BLE001
                    pass
                msg = ("Duck.ai input limit exceeded (ERR_INPUT_LIMIT): the prompt or conversation is too long "
                       f"for this model. Upstream: {detail[:300]}")
                return JSONResponse(
                    {"error": {"message": msg, "type": "invalid_request_error", "code": "context_length_exceeded"}},
                    status_code=400,
                )
            if resp.status_code in (400, 404, 405, 409, 422):
                await pool.release(inst, True, resp.status_code)
                return Response(content=raw, status_code=resp.status_code, media_type=ct)
            await pool.release(inst, False, resp.status_code, body_text[:160])
            last = (resp.status_code, raw, ct)
            continue

        async def stream(resp=resp, inst=inst):
            ok = True
            try:
                async for chunk in resp.aiter_raw():
                    if chunk:
                        yield chunk
            except Exception:  # noqa: BLE001
                ok = False
            finally:
                try:
                    await resp.aclose()
                except Exception:  # noqa: BLE001
                    pass
                await pool.release(inst, ok, 200 if ok else None, "" if ok else "stream interrupted")

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        ct = resp.headers.get("content-type")
        if ct:
            headers["Content-Type"] = ct
        return StreamingResponse(stream(), status_code=200, headers=headers)

    if last:
        status, content, ct = last
        return Response(content=content, status_code=status, media_type=ct)
    return JSONResponse(
        {"error": {"message": "no duckapi instance available (working pool empty or all instances busy/exhausted)", "type": "api_error"}},
        status_code=503,
    )


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=ROUTER_PORT, log_level="warning")
