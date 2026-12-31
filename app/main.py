"""CrackSum 统一网关。

一个进程、一个端口，所有上游共用一个出口池。

    GET  /health                    健康 + 出口池/上游状态
    GET  /v1/models                 汇总所有上游模型
    POST /v1/chat/completions       按 model 自动路由到对应上游
    POST /admin/identities          (qwen) 注入游客身份
    GET  /admin/egress              出口池状态
    POST /admin/egress/refresh      手动刷新出口池
    GET  /admin/upstreams           上游清单
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import auth, egress, settings, upstreams
from .upstreams import UpstreamError
from .upstreams import qwen as qwen_mod

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("gateway")

STATS = {"requests": 0, "errors": 0, "streams": 0}
STARTED = time.time()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ups = upstreams.bootstrap()
    log.info("upstreams: %s", [u.name for u in ups])
    task = asyncio.create_task(egress.POOL.loop())
    log.info("egress refresher started")
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="CrackSum Gateway", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "uptime": int(time.time() - STARTED),
        "upstreams": [{"name": u.name, "models": u.models} for u in upstreams.all_upstreams()],
        "egress": egress.POOL.stats(),
        "qwen_messages_left": qwen_mod.quota_left() if settings.ENABLE_QWEN else 0,
        **STATS,
    }


@app.get("/v1/models")
async def models(request: Request):
    err = auth.check(request)
    if err:
        return err
    return {"object": "list", "data": upstreams.models()}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    err = auth.check(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={
            "error": {"message": "invalid JSON", "type": "invalid_request_error"}})

    model = str(body.get("model") or "")
    up = upstreams.route(model)
    if up is None:
        return JSONResponse(status_code=503, content={
            "error": {"message": "no upstream enabled", "type": "server_error"}})

    STATS["requests"] += 1
    stream = bool(body.get("stream"))
    # 非流式请求必须在上游前面的 Cloudflare 101s 之前返回，
    # 否则客户端拿到的是 CF 的 HTML 504 而不是我们的 JSON。
    budget = float(settings.REQUEST_BUDGET_SECONDS)
    try:
        if stream:
            result = await up.handle_chat(body)
        else:
            result = await asyncio.wait_for(up.handle_chat(body), timeout=budget)
    except asyncio.TimeoutError:
        STATS["errors"] += 1
        return JSONResponse(status_code=504, content={
            "error": {"message": (f"{up.name}: upstream did not answer in {budget:.0f}s — "
                                  "use \"stream\": true for slow free upstreams"),
                      "type": "upstream_timeout"}})
    except UpstreamError as e:
        STATS["errors"] += 1
        return JSONResponse(status_code=e.status, content={
            "error": {"message": str(e), "type": e.kind}})
    except Exception as e:  # noqa: BLE001
        STATS["errors"] += 1
        log.exception("upstream %s failed", up.name)
        return JSONResponse(status_code=502, content={
            "error": {"message": f"{type(e).__name__}: {str(e)[:300]}",
                      "type": "upstream_error"}})

    if isinstance(result, dict):
        return result

    STATS["streams"] += 1
    return StreamingResponse(result, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no",
                                      "X-Upstream": up.name})


# --------------------------------------------------------------------------- #
# admin
# --------------------------------------------------------------------------- #
@app.post("/admin/qwen-wua")
async def add_qwen_wua(request: Request):
    """注入 x-mini-wua（不绑 UMID，配随机 UMID 就是新身份）。"""
    err = auth.check_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"message": "invalid JSON"}})
    items = body if isinstance(body, list) else [body]
    got = []
    for it in items:
        w = (it.get("wua") if isinstance(it, dict) else it) or ""
        if isinstance(w, str) and len(w) >= 100:
            got.append(w.strip())
    if not got:
        return {"added": 0, "total": 0}
    f = settings.QWEN_WUA_FILE
    have = []
    if f.exists():
        have = [l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
    merged = list(dict.fromkeys(have + got))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(merged) + "\n", encoding="utf-8")
    try:
        from .upstreams import qwen as _q
        _q._load_wuas()
    except Exception:
        pass
    return {"added": len(merged) - len(have), "total": len(merged)}


@app.post("/admin/identities")
async def add_identities(request: Request):
    err = auth.check_admin(request)
    if err:
        return err
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"message": "bad json"}})
    items = payload if isinstance(payload, list) else (payload.get("identities") or [payload])
    added = qwen_mod.add_identities(items)
    return {"added": added, "messages_left": qwen_mod.quota_left()}


@app.get("/admin/egress")
async def egress_status(request: Request):
    err = auth.check_admin(request)
    if err:
        return err
    st = egress.POOL.stats()
    return {"stats": st,
            "pools": {n: t.alive()[:20] for n, t in egress.POOL.targets.items()}}


@app.post("/admin/egress/refresh")
async def egress_refresh(request: Request):
    err = auth.check_admin(request)
    if err:
        return err
    n = await egress.POOL.refresh()
    return {"working": n}


@app.get("/admin/upstreams")
async def list_upstreams(request: Request):
    err = auth.check_admin(request)
    if err:
        return err
    return {"upstreams": [{"name": u.name, "models": u.models}
                          for u in upstreams.all_upstreams()]}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT,
                workers=1, log_level="info")
