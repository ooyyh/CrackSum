"""全局唯一的出口池。

所有上游共用这一个池子：只有一轮扫描、一份可用列表、一套黑名单。
上游只需要 `pick()` 拿一个代理（或 None 表示直连），失败时 `mark_bad()`。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Dict, List, Optional

import httpx

from . import settings

log = logging.getLogger("egress")


class EgressPool:
    def __init__(self) -> None:
        self.candidates: List[str] = []
        self.working: List[str] = []
        self.bad: Dict[str, float] = {}
        self.last_refresh = 0.0
        self.refreshing = False
        self._lock = asyncio.Lock()

    # ---------------- 选择 ----------------
    def pick(self) -> Optional[str]:
        """返回一个可用出口；None = 直连。"""
        now = time.time()
        with_ok = [p for p in self.working if now >= self.bad.get(p, 0)]
        if not with_ok:
            return None
        # 优先选没被标记过的
        fresh = [p for p in with_ok if p not in self.bad]
        pool = fresh or with_ok
        return random.choice(pool)

    def mark_bad(self, proxy: Optional[str], seconds: int = 900) -> None:
        if proxy:
            self.bad[proxy] = time.time() + seconds

    def mark_good(self, proxy: Optional[str]) -> None:
        if proxy:
            self.bad.pop(proxy, None)

    def stats(self) -> dict:
        now = time.time()
        alive = [p for p in self.working if now >= self.bad.get(p, 0)]
        return {
            "working": len(self.working),
            "alive": len(alive),
            "banned": len([p for p in self.working if now < self.bad.get(p, 0)]),
            "last_refresh": int(self.last_refresh),
        }

    # ---------------- 刷新 ----------------
    async def _fetch(self) -> List[str]:
        out: List[str] = []
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, trust_env=False) as c:
            for url in settings.EGRESS_SOURCE_URLS:
                try:
                    r = await c.get(url)
                    for line in r.text.splitlines():
                        line = line.strip()
                        if line and ":" in line and not line.startswith("#"):
                            out.append(line if "://" in line else "http://" + line)
                except Exception as e:
                    log.warning("fetch %s failed: %s", url, e)
        return list(dict.fromkeys(out))

    async def _probe(self, proxy: str) -> Optional[str]:
        # httpx>=0.28 删掉了按请求传 proxy= 的参数，必须每个代理单独建 client
        try:
            async with httpx.AsyncClient(proxy=proxy, trust_env=False, verify=False,
                                         follow_redirects=True,
                                         timeout=settings.EGRESS_PROBE_TIMEOUT) as client:
                r = await client.get(settings.EGRESS_PROBE_URL,
                                     headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code in (200, 302, 403):
                return proxy
        except Exception:
            pass
        return None

    async def refresh(self) -> int:
        if self.refreshing:
            return len(self.working)
        self.refreshing = True
        t0 = time.time()
        try:
            cands = await self._fetch()
            if len(cands) > settings.EGRESS_MAX_CANDIDATES:
                random.shuffle(cands)
                cands = cands[: settings.EGRESS_MAX_CANDIDATES]
            self.candidates = cands
            log.info("egress: %d candidates", len(cands))

            good: List[str] = []
            limiter = asyncio.Semaphore(settings.EGRESS_PROBE_CONCURRENCY)

            async def one(px: str) -> None:
                async with limiter:
                    ok = await self._probe(px)
                    if ok and len(good) < settings.EGRESS_TARGET:
                        good.append(ok)

            await asyncio.gather(*[one(p) for p in cands], return_exceptions=True)

            async with self._lock:
                self.working = good
                self.bad.clear()
                self.last_refresh = time.time()
                try:
                    settings.EGRESS_WORKING.write_text("\n".join(good) + "\n", encoding="utf-8")
                except Exception:
                    pass
            log.info("egress: %d working in %.0fs", len(good), time.time() - t0)
            return len(good)
        finally:
            self.refreshing = False

    async def load_cached(self) -> None:
        f = settings.EGRESS_WORKING
        if f.exists():
            lines = [l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.working = lines
            log.info("egress: loaded %d cached", len(lines))

    async def loop(self) -> None:
        await self.load_cached()
        while True:
            try:
                await self.refresh()
            except Exception as e:
                log.warning("refresh failed: %s", e)
            await asyncio.sleep(settings.EGRESS_REFRESH_SECONDS)


POOL = EgressPool()


def proxies_for(proxy: Optional[str]) -> Optional[dict]:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}
