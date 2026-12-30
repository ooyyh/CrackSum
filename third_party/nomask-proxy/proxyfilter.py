#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Filter ip.ooyyh.cc.cd proxies for nomask.ai guest chat (5 messages / IP / day).

Each candidate: GET /chat (gets cookies + csrf + guest remaining), if remaining > 0
then POST /guest/chat/stream with a tiny prompt and require an SSE "done" event.
Outputs proxies.txt + proxies.env (NOMASK_PROXIES=...).
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

import httpx

SOURCES = [
    "https://ip.ooyyh.cc.cd/api/v1/web.txt",
    "https://ip.ooyyh.cc.cd/api/v1/https.txt",
]
OUT_DIR = Path("/opt/nomask-proxy")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
MODEL = "deepseek-v4-1-flash-1214-abliterated"
MAX_KEEP = int(sys.argv[1]) if len(sys.argv) > 1 else 150
CONC = int(sys.argv[2]) if len(sys.argv) > 2 else 80
TIMEOUT = float(sys.argv[3]) if len(sys.argv) > 3 else 12.0
MIN_KEEP = 5


def load_candidates() -> list[str]:
    seen: dict[str, None] = {}
    for src in SOURCES:
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=25) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"[nfilter] source failed {src}: {e}", flush=True)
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
        print(f"[nfilter] {src}: +{n} (total {len(seen)})", flush=True)
    return list(seen.keys())


async def probe(proxy: str, sem: asyncio.Semaphore) -> Optional[tuple[str, int, Optional[int]]]:
    async with sem:
        t0 = time.time()
        try:
            timeout = httpx.Timeout(TIMEOUT, connect=min(8.0, TIMEOUT))
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True) as c:
                r = await c.get("https://nomask.ai/chat", headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
                if r.status_code != 200:
                    return None
                m = re.search(r'<meta name="csrf-token" content="([^"]+)"', r.text)
                if not m:
                    return None
                gm = re.search(r'"guestChat":\{([^}]+)\}', r.text)
                if gm:
                    mm = re.search(r'"remaining_messages":(\d+)', gm.group(1))
                    if mm and int(mm.group(1)) <= 0:
                        return None
                csrf = m.group(1)
                body = {"message": "Reply with OK.", "chat_id": None, "ai_model": MODEL,
                        "force_web_search": False, "is_local": True, "history": []}
                rr = await c.post(
                    "https://nomask.ai/guest/chat/stream", json=body,
                    headers={"User-Agent": UA, "Content-Type": "application/json", "X-CSRF-TOKEN": csrf,
                             "Accept": "application/json, text/event-stream", "Origin": "https://nomask.ai",
                             "Referer": "https://nomask.ai/chat"},
                )
                if rr.status_code != 200:
                    return None
                text = rr.text
                if '"type":"done"' not in text and '"type":"content"' not in text:
                    return None
                dm = re.search(r'"type":"done".{0,8000}?"remaining_messages":(\d+)', text, re.S)
                rem_after = int(dm.group(1)) if dm else None
                return proxy, int((time.time() - t0) * 1000), rem_after
        except Exception:  # noqa: BLE001
            return None


async def main() -> int:
    t0 = time.time()
    cands = load_candidates()
    if not cands:
        print("[nfilter] no candidates", flush=True)
        return 1
    sem = asyncio.Semaphore(CONC)
    res = [r for r in await asyncio.gather(*(probe(p, sem) for p in cands)) if r]
    res.sort(key=lambda x: x[1])
    keep = res[:MAX_KEEP]
    print(f"[nfilter] {len(keep)}/{len(cands)} nomask-working in {time.time()-t0:.1f}s", flush=True)
    for p, ms, rem in keep[:10]:
        print(f"[nfilter] {p} {ms}ms remaining_after={rem}", flush=True)
    if len(keep) < MIN_KEEP:
        print(f"[nfilter] only {len(keep)} (< {MIN_KEEP}) — keeping previous output", flush=True)
        return 2
    OUT_DIR.joinpath("proxies.txt").write_text("\n".join(p for p, _, _ in keep) + "\n", encoding="utf-8")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    OUT_DIR.joinpath("proxies.env").write_text(
        f"# generated {stamp} — {len(keep)}/{len(cands)} nomask-working\n"
        f"NOMASK_PROXIES={','.join(p for p, _, _ in keep)}\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
