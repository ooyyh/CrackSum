"""全局出口池 —— 一次抓源，按"目标"分池验证 + 分配。

设计要点
--------
* **只抓一轮源**：所有代理源（ip.ooyyh 三个列表）只拉一次，候选去重。
* **按目标验证**：一个代理能连 Google 不等于能连 qwen，所以每个目标单独探活
  （qwen / zai / google / default），结果各自落盘。
* **失败隔离**：`mark_bad(tag)` 只影响这个目标的池子，不会连累别的上游。
* **按需分配**：每个目标有 want 额度，没满就继续从未测过的候选里补，测过的不重复测。
* **跨重启保留**：每个目标一份 `data/egress_<tag>.txt`，启动即用。
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Dict, List, Optional, Set

import httpx

from . import settings

log = logging.getLogger("egress")

# 目标 -> 探活 URL + 想要的条数
TARGET_SPECS: Dict[str, dict] = {
    "qwen": {"probe": "https://chat.qwen.ai/", "want": 150, "max_test": 1200},
    "zai": {"probe": "https://chat.z.ai/", "want": 60, "max_test": 600},
    "google": {"probe": "https://www.google.com/generate_204", "want": 80, "max_test": 800},
    "default": {"probe": settings.EGRESS_PROBE_URL, "want": 250, "max_test": 2000},
}


class _TargetPool:
    def __init__(self, name: str, probe: str, want: int, max_test: int) -> None:
        self.name = name
        self.probe = probe
        self.want = want
        self.max_test = max_test
        self.good: List[str] = []
        self.bad: Dict[str, float] = {}
        self.tested: Set[str] = set()

    # ---- 选择 ----
    def alive(self) -> List[str]:
        now = time.time()
        return [p for p in self.good if now >= self.bad.get(p, 0)]

    def pick(self) -> Optional[str]:
        alive = self.alive()
        if not alive:
            return None
        fresh = [p for p in alive if p not in self.bad]
        return random.choice(fresh or alive)

    def mark_bad(self, proxy: str, seconds: int = 900) -> None:
        self.bad[proxy] = time.time() + seconds

    def mark_good(self, proxy: str) -> None:
        self.bad.pop(proxy, None)
        if proxy not in self.good:
            self.good.append(proxy)

    # ---- 持久化 ----
    def path(self):
        return settings.DATA / f"egress_{self.name}.txt"

    def save(self) -> None:
        try:
            self.path().write_text("\n".join(self.good) + "\n", encoding="utf-8")
        except Exception:
            pass

    def load(self) -> None:
        try:
            f = self.path()
            if f.exists():
                lines = [l.strip() for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
                self.good = lines
        except Exception:
            pass


class EgressPool:
    def __init__(self) -> None:
        self.candidates: List[str] = []
        self.targets: Dict[str, _TargetPool] = {
            name: _TargetPool(name, spec["probe"], spec["want"], spec["max_test"])
            for name, spec in TARGET_SPECS.items()
        }
        self.last_refresh = 0.0
        self.refreshing = False
        self._lock = asyncio.Lock()

    # ---------------- 选择 ----------------
    def pick(self, tag: str = "") -> Optional[str]:
        t = self.targets.get(tag) if tag else None
        if t is not None:
            px = t.pick()
            if px:
                return px
        # 目标池空了 -> 退回 default
        if tag:
            return self.targets["default"].pick()
        return None

    def mark_bad(self, proxy: Optional[str], seconds: int = 900, tag: str = "") -> None:
        if not proxy:
            return
        t = self.targets.get(tag or "default")
        if t:
            t.mark_bad(proxy, seconds)
        if tag != "default":
            # 只在这个目标里拉黑，不动别人的池子
            return
        for other in self.targets.values():
            if other is not t and proxy in other.good:
                other.mark_bad(proxy, seconds)

    def mark_good(self, proxy: Optional[str], tag: str = "") -> None:
        if not proxy:
            return
        t = self.targets.get(tag or "default")
        if t:
            t.mark_good(proxy)

    def stats(self) -> dict:
        out = {"last_refresh": int(self.last_refresh), "candidates": len(self.candidates)}
        for name, t in self.targets.items():
            alive = t.alive()
            out[name] = {"good": len(t.good), "alive": len(alive),
                         "banned": len(t.good) - len(alive), "tested": len(t.tested)}
        # 兼容老字段
        d = self.targets["default"]
        alive = d.alive()
        out.update({"working": len(d.good), "alive_count": len(alive),
                    "banned_count": len(d.good) - len(alive)})
        return out

    # ---------------- 抓源 ----------------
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

    # ---------------- 探活 ----------------
    async def _probe(self, proxy: str, url: str) -> bool:
        """能拿到 HTTP 响应就算通（哪怕是 4xx）。

        注意：阿里 WAF 会对"可疑代理 IP"直接 TLS reset，这类代理对 qwen 根本不可用，
        所以这里必须真的完成一次 HTTPS 请求，不能用 CONNECT 成功当通过。
        """
        if not url:
            return False
        try:
            async with httpx.AsyncClient(proxy=proxy, trust_env=False, verify=False,
                                         follow_redirects=True,
                                         timeout=settings.EGRESS_PROBE_TIMEOUT) as client:
                r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            return r.status_code < 500
        except Exception:
            return False

    async def _fill_target(self, t: _TargetPool, cands: List[str]) -> None:
        need = t.want - len(t.alive())
        if need <= 0:
            return
        if t.name == "default":
            # 公共池直接继承各目标验证通过的（并集）
            for other in self.targets.values():
                if other is t:
                    continue
                for px in other.good:
                    if len(t.good) >= t.want:
                        break
                    t.mark_good(px)
        pool = [c for c in cands if c not in t.tested][: max(need * 3, 120)]
        if not pool:
            # 全部测过了：把标记过期的重测一轮
            now = time.time()
            pool = [c for c in t.good if now >= t.bad.get(c, 0)][:need]
            if not pool:
                return
        limiter = asyncio.Semaphore(settings.EGRESS_PROBE_CONCURRENCY)
        got = 0

        async def one(px: str) -> None:
            nonlocal got
            async with limiter:
                if got >= need:
                    return
                ok = await self._probe(px, t.probe)
                t.tested.add(px)
                if ok:
                    # 严格按目标归属：只有亲自通过该目标探活的才进这个池
                    t.mark_good(px)
                    # 公共池是"任意目标验证通过"的并集，给没有专属目标的上游用
                    if t.name != "default":
                        self.targets["default"].mark_good(px)
                    got += 1
                else:
                    t.mark_bad(px, 1800)

        await asyncio.gather(*[one(p) for p in pool], return_exceptions=True)
        log.info("egress[%s]: +%d (total %d/%d, tested %d)",
                 t.name, got, len(t.alive()), t.want, len(t.tested))

    async def refresh(self) -> int:
        if self.refreshing:
            return len(self.targets["default"].good)
        self.refreshing = True
        t0 = time.time()
        try:
            cands = await self._fetch()
            total = len(cands)
            # 优先保留没测过的（每小时源里新冒出来的 IP 才能进得来）
            tested: Set[str] = set()
            for t in self.targets.values():
                tested |= t.tested
            fresh = [c for c in cands if c not in tested]
            known = [c for c in cands if c in tested]
            random.shuffle(fresh)
            random.shuffle(known)
            if len(fresh) > settings.EGRESS_MAX_CANDIDATES:
                cands = fresh[: settings.EGRESS_MAX_CANDIDATES]
            else:
                cands = fresh + known[: settings.EGRESS_MAX_CANDIDATES - len(fresh)]
            self.candidates = cands
            log.info("egress: %d candidates (%d new / %d seen)", total, len(fresh), len(known))

            # 测过的集合太大就清空一轮，让老 IP 有机会重新验证
            for t in self.targets.values():
                if len(t.tested) > 4000:
                    t.tested.clear()

            # 每个目标并发补货（目标之间互不阻塞）
            await asyncio.gather(
                *[self._fill_target(t, cands) for t in self.targets.values()],
                return_exceptions=True,
            )

            async with self._lock:
                self.last_refresh = time.time()
                for t in self.targets.values():
                    t.save()
            log.info("egress: refresh done in %.0fs %s", time.time() - t0,
                     {n: len(t.alive()) for n, t in self.targets.items()})
            return len(self.targets["default"].good)
        finally:
            self.refreshing = False

    async def load_cached(self) -> None:
        for t in self.targets.values():
            t.load()
        log.info("egress: loaded %s", {n: len(t.good) for n, t in self.targets.items()})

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
    """某上游的出口视图：同一个池子，按 tag 分账。"""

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
