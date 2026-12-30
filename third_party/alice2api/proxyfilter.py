#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hourly proxy filter for alice2api.

Stage 1: HTTP GET https://alice.yandex.ru/ through each candidate proxy.
Stage 2: pure WebSocket Alice handshake + real "Reply with exactly one word: OK"
         through the fastest stage-1 proxies (proves the proxy can carry uni.ws).

Writes proxies.txt (http://host:port per line) and proxy_state.json.
Keeps the old file when fewer than --min proxies pass.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Tuple

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from alice_ws import Alice  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
SOURCES = [
    "https://ip.ooyyh.cc.cd/api/v1/web.txt",
    "https://ip.ooyyh.cc.cd/api/v1/https.txt",
]
# Already ip.ooyyh-filtered pools from the other routes; cross-checking them for
# Alice gives a much higher stage-2 hit rate than raw free proxies (whose exits
# are often blocked/403 by Yandex).
LOCAL_SOURCES = [
    ("/opt/gemini-web2api/proxies.env", "PROXY"),
    ("/opt/glm-zai-2api/proxy.txt", None),
    ("/opt/kilo-gateway/proxies.env", "EGRESS_PROXIES"),
    ("/opt/chatgpt-proxy/proxies.env", "CHATGPT_PROXIES"),
    ("/opt/nomask-proxy/proxies.env", "NOMASK_PROXIES"),
    ("/opt/faceb-proxy/proxies.env", "FACEB_PROXIES"),
]
LOCAL_TXT = ["/opt/duckapi/working.txt"]


def _norm(x: str) -> str:
    x = x.strip()
    if not x:
        return ""
    if not x.startswith(("http://", "https://", "socks5://", "socks4://")):
        x = "http://" + x
    return x


def load_local() -> List[str]:
    out: List[str] = []
    for path, key in LOCAL_SOURCES:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        values: List[str] = []
        if key:
            m = re.search(rf"^{re.escape(key)}\s*=\s*(.+)$", text, re.M)
            if m:
                values = m.group(1).split(",")
        else:
            values = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        n0 = len(out)
        out.extend(_norm(v) for v in values if _norm(v))
        if len(out) > n0:
            print(f"[filter] local {path}: +{len(out)-n0}", flush=True)
    for path in LOCAL_TXT:
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        n0 = len(out)
        out.extend(_norm(x) for x in lines if x.strip() and not x.strip().startswith("#"))
        if len(out) > n0:
            print(f"[filter] local {path}: +{len(out)-n0}", flush=True)
    return out


async def fetch_remote(timeout: float) -> List[str]:
    out: List[str] = []
    headers = {"User-Agent": UA, "Accept": "text/plain,*/*"}
    async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True) as c:
        for url in SOURCES:
            try:
                r = await c.get(url)
                if r.status_code != 200:
                    print(f"[filter] source {url}: HTTP {r.status_code}", flush=True)
                    continue
                n0 = len(out)
                for line in r.text.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if not line.startswith(("http://", "https://", "socks5://", "socks4://")):
                        line = "http://" + line
                    out.append(line)
                print(f"[filter] source {url}: +{len(out)-n0} (total {len(out)})", flush=True)
            except Exception as e:
                print(f"[filter] source {url} failed: {type(e).__name__}: {e}", flush=True)
    out = list(dict.fromkeys(x for x in out if x))
    return out


async def stage1(proxies: List[str], conc: int, timeout: float) -> List[Tuple[float, str]]:
    sem = asyncio.Semaphore(conc)
    good: List[Tuple[float, str]] = []

    done = 0

    async def one(p: str):
        nonlocal done
        async with sem:
            t0 = time.time()
            try:
                async def probe():
                    async with httpx.AsyncClient(proxy=p, timeout=timeout, follow_redirects=True,
                                                 headers={"User-Agent": UA}) as c:
                        async with c.stream("GET", "https://alice.yandex.ru/") as r:
                            if r.status_code != 200:
                                return False
                            n = 0
                            async for chunk in r.aiter_raw(16384):
                                n += len(chunk)
                                if n >= 32768:
                                    break
                            return n > 0
                if await asyncio.wait_for(probe(), timeout=timeout + 2):
                    good.append((time.time() - t0, p))
            except Exception:
                pass
            finally:
                done += 1
                if done % 200 == 0:
                    print(f"[filter] stage1 progress {done}/{len(proxies)} ok={len(good)}", flush=True)

    await asyncio.gather(*[one(p) for p in proxies])
    good.sort(key=lambda x: x[0])
    return good


async def stage2(cands: List[Tuple[float, str]], conc: int, timeout: float) -> List[Tuple[float, str]]:
    sem = asyncio.Semaphore(conc)
    good: List[Tuple[float, str]] = []

    async def one(item: Tuple[float, str]):
        _, p = item
        async with sem:
            t0 = time.time()
            a = Alice(proxy=p)
            try:
                ok = await asyncio.wait_for(a.connect(), timeout=timeout)
                if not ok:
                    return
                r = await asyncio.wait_for(a.ask("Reply with exactly one word: OK", timeout=timeout), timeout=timeout + 3)
                if r.get("ok") and (r.get("text") or "").strip():
                    good.append((time.time() - t0, p))
            except Exception:
                return
            finally:
                await a.close()

    await asyncio.gather(*[one(x) for x in cands])
    good.sort(key=lambda x: x[0])
    return good


async def main_async(args) -> int:
    t0 = time.time()
    remote = await fetch_remote(30)
    local = load_local()
    print(f"[filter] candidates: remote={len(remote)} local={len(local)}", flush=True)
    if not remote and not local:
        print("[filter] no candidates -> keep old pool", flush=True)
        return 1
    # Local pools were already ip.ooyyh-filtered for other targets. Skip the
    # expensive HTTP stage for them; stage2 (real Alice WS + real answer) is the
    # authoritative test. Raw free proxies get stage1 first.
    s1_local = [(0.0, p) for p in local]
    s1_remote = await stage1(remote[: args.remote_limit], args.stage1_conc, args.stage1_timeout)
    seen = set(p for _, p in s1_local)
    s1 = s1_local + [(ms, p) for ms, p in s1_remote if p not in seen]
    print(f"[filter] stage1: local={len(s1_local)} remote={len(s1_remote)}/{min(len(remote), args.remote_limit)} "
          f"in {time.time()-t0:.1f}s", flush=True)
    if not s1:
        print("[filter] no stage1 survivors -> keep old pool", flush=True)
        return 1
    s2 = await stage2(s1[: args.stage2_limit], args.stage2_conc, args.stage2_timeout)
    print(f"[filter] stage2: {len(s2)}/{min(len(s1), args.stage2_limit)} alice-ws-ok in {time.time()-t0:.1f}s", flush=True)
    keep = s2[: args.max]
    state = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "candidates": len(remote) + len(local), "stage1": len(s1), "stage2": len(s2), "kept": len(keep),
        "elapsed_s": round(time.time() - t0, 1),
        "proxies": [{"proxy": p, "ms": int(ms * 1000)} for ms, p in keep],
    }
    out = BASE_DIR / "proxies.txt"
    old = 0
    try:
        old = sum(1 for x in out.read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#"))
    except OSError:
        pass
    if len(keep) < args.min:
        print(f"[filter] only {len(keep)} usable (< {args.min}); keep old pool ({old})", flush=True)
        (BASE_DIR / "proxy_state.json").write_text(json.dumps({
            **state, "kept": old, "skipped_small": True}, ensure_ascii=False, indent=1), encoding="utf-8")
        return 1
    out.write_text("# generated by proxyfilter.py " + state["generated"] + "\n" +
                   "\n".join(p for _, p in keep) + "\n", encoding="utf-8")
    (BASE_DIR / "proxy_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    for ms, p in keep[:15]:
        print(f"[filter] {p} {int(ms*1000)}ms", flush=True)
    print(f"[filter] wrote {len(keep)} proxies in {time.time()-t0:.1f}s", flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=60)
    ap.add_argument("--min", type=int, default=8)
    ap.add_argument("--stage1-conc", type=int, default=60)
    ap.add_argument("--stage2-conc", type=int, default=20)
    ap.add_argument("--stage1-timeout", type=float, default=8.0)
    ap.add_argument("--stage2-timeout", type=float, default=18.0)
    ap.add_argument("--stage2-limit", type=int, default=200)
    ap.add_argument("--remote-limit", type=int, default=600)
    args = ap.parse_args()
    rc = asyncio.run(main_async(args))
    sys.exit(rc)


if __name__ == "__main__":
    main()
