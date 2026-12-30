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
        # 每个上游各自"验证过好使"的出口（tag -> proxy 列表，新的在前）
        self.winners: Dict[str, List[str]] = {}
        self.last_refresh = 0.0
        self.refreshing = False
        self._lock = asyncio.Lock()

    # ---------------- 选择 ----------------
    def _alive(self) -> List[str]:
        now = time.time()
        return [p for p in self.working if now >= self.bad.get(p, 0)]

    def pick(self, tag: str = "") -> Optional[str]:
        """返回一个可用出口；None = 直连。

        tag 为空 = 通用池；带 tag 时优先返回该上游之前跑通过的出口，
        这样遇到"只有少数免费代理能连某家"的情况能很快收敛。
        """
        alive = self._alive()
        if not alive:
            return None
        if tag:
            keep = set(alive)
            good = [p for p in self.winners.get(tag, []) if p in keep]
            if good:
                return random.choice(good[:4])
        # 优先选没被标记过的
        fresh = [p for p in alive if p not in self.bad]
        return random.choice(fresh or alive)

    def mark_bad(self, proxy: Optional[str], seconds: int = 900, tag: str = "") -> None:
        if not proxy:
            return
        self.bad[proxy] = time.time() + seconds
        if tag:
            w = self.winners.get(tag)
            if w and proxy in w:
                w.remove(proxy)

    def mark_good(self, proxy: Optional[str], tag: str = "") -> None:
        if not proxy:
            return
        self.bad.pop(proxy, None)
        if tag:
            w = self.winners.setdefault(tag, [])
            if proxy in w:
                w.remove(proxy)
            w.insert(0, proxy)
            del w[8:]

    def stats(self) -> dict:
        now = time.time()
        alive = [p for p in self.working if now >= self.bad.get(p, 0)]
        return {
            "working": len(self.working),
            "alive": len(alive),
            "banned": len([p for p in self.working if now < self.bad.get(p, 0)]),
            "last_refresh": int(self.last_refresh),
            "winners": {k: len(v) for k, v in self.winners.items()},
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


class ScopedPool:
    """某个上游专用的出口视图：同一个池子，只是记住"这家好使"的代理。"""

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def pick(self) -> Optional[str]:
        return POOL.pick(self.tag)

    def mark_good(self, proxy: Optional[str]) -> None:
        POOL.mark_good(proxy, self.tag)

    def mark_bad(self, proxy: Optional[str], seconds: int = 900) -> None:
        POOL.mark_bad(proxy, seconds, self.tag)

    def __getattr__(self, item):
        return getattr(POOL, item)


def pool_for(tag: str) -> ScopedPool:
    return ScopedPool(tag)


def proxies_for(proxy: Optional[str]) -> Optional[dict]:
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}
