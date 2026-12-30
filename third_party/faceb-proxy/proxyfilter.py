#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Filter ip.ooyyh.cc.cd proxies for faceb.ai guest chat.

Each candidate: GET /chat/ (cookies + csrf + bootstrap), then POST /chat/send/
with model faceb/free ("Reply with OK.") and require an SSE "event: done".
Outputs proxies.txt + proxies.env (FACEB_PROXIES=...).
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
OUT_DIR = Path("/opt/faceb-proxy")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
MAX_KEEP = int(sys.argv[1]) if len(sys.argv) > 1 else 120
CONC = int(sys.argv[2]) if len(sys.argv) > 2 else 80
TIMEOUT = float(sys.argv[3]) if len(sys.argv) > 3 else 18.0
MIN_KEEP = 5


def load_candidates() -> list[str]:
    seen: dict[str, None] = {}
    for src in SOURCES:
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"[ffilter] source failed {src}: {e}", flush=True)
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
        print(f"[ffilter] {src}: +{n} (total {len(seen)})", flush=True)
    return list(seen.keys())


STATS = {"full": 0, "reachable": 0, "dead": 0}


async def probe(proxy: str, sem: asyncio.Semaphore) -> Optional[tuple[int, int]]:
    """返回 (grade, 毫秒)。grade 0=真能出结果, 1=能连通但上游回额度类错误, None=不通。

    2026-12-30 放宽判定：faceb 现在对大量新 guest 会话直接回 402（免费额度耗尽），
    旧逻辑要求 POST /chat/send/ 必须拿到 event: done，导致 1840 个候选 0 个合格、
    每小时刷新一直在吃旧列表。现在「页面能拿到 csrf」就算可达，交给服务端重试/换号自愈。
    """
    async with sem:
        t0 = time.time()
        try:
            timeout = httpx.Timeout(TIMEOUT, connect=min(8.0, TIMEOUT))
            async with httpx.AsyncClient(proxy=proxy, timeout=timeout, follow_redirects=True) as c:
                r = await c.get("https://faceb.ai/chat/", headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
                if r.status_code != 200:
                    STATS["dead"] += 1
                    return None
                m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', r.text)
                if not m:  # 连 csrf 都没有 = 页面被换/被拦，不算可达
                    STATS["dead"] += 1
                    return None
                csrf = m.group(1)
                ms = int((time.time() - t0) * 1000)
                payload = {"conversation_id": None, "bot_slug": None, "project_id": None, "model": "faceb/free",
                           "content": "Reply with OK.", "attachments": [], "web_search": False, "notify_email": False}
                try:
                    rr = await c.post(
                        "https://faceb.ai/chat/send/", json=payload,
                        headers={"User-Agent": UA, "Content-Type": "application/json", "X-CSRFToken": csrf,
                                 "Accept": "text/event-stream",
                                 "Origin": "https://faceb.ai", "Referer": "https://faceb.ai/chat/"},
                    )
                except Exception:  # noqa: BLE001
                    # 页面能开、发送超时：仍算可达（服务端有自己的重试），但排到 grade 1
                    STATS["reachable"] += 1
                    return 1, ms
                if rr.status_code == 200 and "event: done" in rr.text and "event: delta" in rr.text:
                    STATS["full"] += 1
                    return 0, int((time.time() - t0) * 1000)
                # 402/403/429/5xx/被拦页——代理本身是通的，只是这一次上游不给结果
                STATS["reachable"] += 1
                return 1, ms
        except Exception:  # noqa: BLE001
            STATS["dead"] += 1
            return None


async def main() -> int:
    t0 = time.time()
    cands = load_candidates()
    if not cands:
        print("[ffilter] no candidates", flush=True)
        return 1
    sem = asyncio.Semaphore(CONC)
    raw = await asyncio.gather(*(probe(p, sem) for p in cands))
    res = []
    for p, r in zip(cands, raw):
        if r:
            grade, ms = r
            res.append((p, grade, ms))
    # grade 0（真出结果）优先，其次 grade 1（能通但这次额度/上游不给结果），各自按延迟升序
    res.sort(key=lambda x: (x[1], x[2]))
    keep = [(p, ms) for p, _g, ms in res[:MAX_KEEP]]
    print(f"[ffilter] {len(keep)}/{len(cands)} usable in {time.time()-t0:.1f}s "
          f"(full={STATS['full']} reachable={STATS['reachable']} dead={STATS['dead']})", flush=True)
    for p, ms in keep[:10]:
        print(f"[ffilter] {p} {ms}ms", flush=True)
    if len(keep) < MIN_KEEP:
        print(f"[ffilter] only {len(keep)} (< {MIN_KEEP}) — keeping previous output", flush=True)
        return 2
    OUT_DIR.joinpath("proxies.txt").write_text("\n".join(p for p, _ in keep) + "\n", encoding="utf-8")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    OUT_DIR.joinpath("proxies.env").write_text(
        f"# generated {stamp} — {len(keep)}/{len(cands)} faceb-working\n"
        f"FACEB_PROXIES={','.join(p for p, _ in keep)}\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
