#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Filter ip.ooyyh.cc.cd proxies for the ChatGPT Android anonymous endpoint.

Phase 1: GET /backend-anon/models through each candidate (HTTP(S) proxies only).
Phase 2: for the fastest phase-1 survivors, run a REAL anonymous chat turn
         (fresh device id + Candidate proxy, model=auto) and keep the ones that
         actually produce a reply, fastest first.
Outputs proxies.txt + proxies.env (CHATGPT_PROXIES=...).
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
import uuid
from pathlib import Path

import httpx

SOURCES = [
    "https://ip.ooyyh.cc.cd/api/v1/web.txt",
    "https://ip.ooyyh.cc.cd/api/v1/https.txt",
]
OUT_DIR = Path("/opt/chatgpt-proxy")
BASE = "https://android.chat.openai.com"
APP_VERSION = "1.2026.223"
UA = f"ChatGPT/{APP_VERSION} (Android 16; sdk_gphone64_arm64; build 2622307)"

MAX_KEEP = int(sys.argv[1]) if len(sys.argv) > 1 else 80
CONC = int(sys.argv[2]) if len(sys.argv) > 2 else 80
TIMEOUT = float(sys.argv[3]) if len(sys.argv) > 3 else 12.0
CHAT_CONC = int(sys.argv[4]) if len(sys.argv) > 4 else 24
CHAT_TIMEOUT = float(sys.argv[5]) if len(sys.argv) > 5 else 25.0
PHASE2_MAX = int(sys.argv[6]) if len(sys.argv) > 6 else 160
MIN_KEEP = 10


def headers(device_id: str) -> dict:
    return {
        "User-Agent": UA,
        "OAI-Package-Name": "com.openai.chatgpt",
        "OAI-Client-Type": "android",
        "OAI-Device-Id": device_id,
        "Accept-Language": "en-US,en;q=0.9",
        "X-Device-Tier": "lower_mid",
        "ChatGPT-Account-ID": "default",
        "ChatGPT-Residency-Region": "no_constraint",
        "Accept": "application/json",
        "X-OpenAI-Target-Path": "/backend-anon/models",
    }


def load_candidates() -> list[str]:
    import urllib.request

    seen: dict[str, None] = {}
    for src in SOURCES:
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=25) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"[cfilter] source failed {src}: {e}", flush=True)
            continue
        n = 0
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "://" not in line:
                line = "http://" + line
            if not re.match(r"^https?://", line, re.I):
                continue
            if line not in seen:
                seen[line] = None
                n += 1
        print(f"[cfilter] {src}: +{n} (total {len(seen)})", flush=True)
    return list(seen.keys())


async def probe_models(proxy: str, sem: asyncio.Semaphore) -> tuple[str, int] | None:
    async with sem:
        t0 = time.time()
        try:
            timeout = httpx.Timeout(TIMEOUT, connect=min(8.0, TIMEOUT))
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, verify=True) as client:
                r = await client.get(
                    BASE + "/backend-anon/models",
                    params={"iim": "false", "supports_model_picker_upgrade_presets": "true"},
                    headers=headers(str(uuid.uuid4())),
                )
            if r.status_code != 200:
                return None
            j = r.json()
            if not (j.get("models") or []):
                return None
            return proxy, int((time.time() - t0) * 1000)
        except Exception:  # noqa: BLE001
            return None


async def probe_chat(proxy: str, sem: asyncio.Semaphore) -> tuple[str, int] | None:
    import chatgpt_client as cc

    async with sem:
        t0 = time.time()
        s = None
        try:
            s = cc.ChatGPTSession(proxy=proxy)
            out = ""

            async def _turn():
                nonlocal out
                async for chunk in s.stream_message("Reply with exactly: OK", model="auto"):
                    out += chunk

            await asyncio.wait_for(_turn(), timeout=CHAT_TIMEOUT)
            if not out.strip():
                return None
            return proxy, int((time.time() - t0) * 1000)
        except Exception:  # noqa: BLE001
            return None
        finally:
            if s is not None:
                try:
                    await s.close()
                except Exception:  # noqa: BLE001
                    pass


async def main() -> int:
    t0 = time.time()
    cands = load_candidates()
    if not cands:
        print("[cfilter] no candidates", flush=True)
        return 1
    sem = asyncio.Semaphore(CONC)
    p1 = [r for r in await asyncio.gather(*(probe_models(p, sem) for p in cands)) if r]
    p1.sort(key=lambda x: x[1])
    print(f"[cfilter] phase1 models: {len(p1)}/{len(cands)} in {time.time()-t0:.1f}s", flush=True)

    # Phase 2: real chat turns on the fastest phase-1 survivors
    t1 = time.time()
    sem2 = asyncio.Semaphore(CHAT_CONC)
    survivors = [p for p, _ in p1[:PHASE2_MAX]]
    p2 = [r for r in await asyncio.gather(*(probe_chat(p, sem2) for p in survivors)) if r]
    p2.sort(key=lambda x: x[1])
    print(f"[cfilter] phase2 chat: {len(p2)}/{len(survivors)} in {time.time()-t1:.1f}s", flush=True)

    keep = [p for p, _ in p2[:MAX_KEEP]]
    if len(keep) < MIN_KEEP:
        print(f"[cfilter] only {len(keep)} chat-working (< {MIN_KEEP}) — keeping previous output", flush=True)
        return 2
    for p, ms in p2[:10]:
        print(f"[cfilter] {p} {ms}ms", flush=True)
    OUT_DIR.joinpath("proxies.txt").write_text("\n".join(keep) + "\n", encoding="utf-8")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    OUT_DIR.joinpath("proxies.env").write_text(
        f"# generated {stamp} — {len(keep)} chat-working (phase1 {len(p1)}/{len(cands)}, phase2 {len(p2)}/{len(survivors)})\n"
        f"CHATGPT_PROXIES={','.join(keep)}\n",
        encoding="utf-8",
    )
    print(f"[cfilter] wrote {len(keep)} proxies in {time.time()-t0:.1f}s total", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
