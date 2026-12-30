# -*- coding: utf-8 -*-
"""Kilo（api.kilo.ai/api/gateway）匿名上游。

纯反代：请求原样转发，响应原样透传（本身就是 OpenAI 格式）。
匿名 `kilo-auto/free` 由上游路由到各个免费模型，不需要 key，也不需要 WARP。
"""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Dict, List

import httpx

from .. import settings
from .base import Upstream, UpstreamError

log = logging.getLogger("kilo")

BASE = "https://api.kilo.ai/api/gateway"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")


class KiloUpstream(Upstream):
    name = "kilo"
    models = settings.KILO_MODELS or ["kilo-auto/free"]

    def owns(self, model: str) -> bool:
        if model in self.models:
            return True
        return model.startswith(("kilo-", "kilo/"))

    async def list_models(self) -> List[Dict[str, Any]]:
        return await super().list_models()

    def _headers(self) -> Dict[str, str]:
        h = {
            "User-Agent": UA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://kilo.ai",
            "Referer": "https://kilo.ai/",
        }
        if settings.KILO_KEY:
            h["Authorization"] = f"Bearer {settings.KILO_KEY}"
        return h

    async def handle_chat(self, body: Dict[str, Any]):
        payload = dict(body)
        payload.setdefault("model", self.models[0])
        stream = bool(payload.get("stream"))
        url = BASE + "/chat/completions"
        client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), trust_env=False)
        try:
            if not stream:
                r = await client.post(url, headers=self._headers(), json=payload)
                await client.aclose()
                if r.status_code != 200:
                    raise UpstreamError(f"kilo HTTP {r.status_code}: {r.text[:200]}",
                                        502 if r.status_code >= 500 else r.status_code)
                return r.json()

            req = client.build_request("POST", url, headers=self._headers(), json=payload)
            resp = await client.send(req, stream=True)
            if resp.status_code != 200:
                raw = (await resp.aread()).decode("utf-8", "replace")
                await resp.aclose()
                await client.aclose()
                raise UpstreamError(f"kilo HTTP {resp.status_code}: {raw[:200]}",
                                    502 if resp.status_code >= 500 else resp.status_code)

            async def relay() -> AsyncIterator[str]:
                try:
                    async for line in resp.aiter_lines():
                        if line:
                            yield line + "\n\n"
                finally:
                    await resp.aclose()
                    await client.aclose()

            return relay()
        except UpstreamError:
            try:
                await client.aclose()
            except Exception:
                pass
            raise
        except Exception as e:  # noqa: BLE001
            try:
                await client.aclose()
            except Exception:
                pass
            raise UpstreamError(f"kilo unreachable: {type(e).__name__}: {str(e)[:160]}")
