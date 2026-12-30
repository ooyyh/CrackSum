#!/usr/bin/env python3
"""Pure-protocol Yandex Alice anonymous chat over wss://alice.yandex.ru/uni.ws.

Deployed for alice2api. Templates live in ./out2 (syncstate.json / textinput_12.json).
Supports HTTP proxy for both the cookie prefetch (httpx) and the WebSocket
(websockets >= 14 `proxy=`).
"""
import asyncio
import copy
import datetime
import json
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path

import httpx
import websockets

BASE_DIR = Path(__file__).resolve().parent
DUMP = os.environ.get("ALICE_DUMP")
WS_URL = "wss://alice.yandex.ru/uni.ws"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"

TPL_SYNC = json.load(open(BASE_DIR / "out2" / "syncstate.json", encoding="utf-8"))
TPL_TI = json.load(open(BASE_DIR / "out2" / "textinput_12.json", encoding="utf-8"))


def dumpraw(raw):
    if DUMP:
        try:
            with open(DUMP, "a", encoding="utf-8") as f:
                f.write(raw + "\n")
        except Exception:
            pass


def new_id():
    return str(uuid.uuid4())


def extract_texts(jr):
    """Return the current full answer text from a json_response object."""
    out = []
    br = (jr or {}).get("base_response") or {}
    if br.get("text"):
        out.append(br["text"])
    for card in br.get("cards") or []:
        tc = card.get("text_card") or {}
        if tc.get("text"):
            out.append(tc["text"])
        nb = card.get("neuro_structured_blocks_card")
        if nb and nb.get("plain_text"):
            out.append(nb["plain_text"])
    return out


def _extract_text(jr):
    texts = extract_texts(jr)
    return texts[-1] if texts else ""


class Alice:
    def __init__(self, proxy=None):
        self.seq = 1
        self.dialog_id = new_id()
        self._sub_dialog = None
        self.ws = None
        self.yandexuid = None
        self.cookies = ""
        self.proxy = proxy
        self.uuid = None
        self.device_id = None
        self.session_id = None

    async def connect(self):
        hx_kwargs = {}
        if self.proxy:
            hx_kwargs["proxy"] = self.proxy
        async with httpx.AsyncClient(
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
            timeout=30,
            **hx_kwargs,
        ) as c:
            try:
                # Only the response headers/cookies matter; do not download the
                # ~2.3 MB page for every connection.
                async with c.stream("GET", "https://alice.yandex.ru/") as r:
                    async for _chunk in r.aiter_raw(16384):
                        break
                self.cookies = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
                self.yandexuid = c.cookies.get("yandexuid")
            except Exception as e:
                print("prefetch err", repr(e)[:160], flush=True)
        if not self.yandexuid or not str(self.yandexuid).isdigit():
            self.yandexuid = str(secrets.randbelow(10**18)).zfill(19)
        self.uuid = str(self.yandexuid).zfill(32)
        self.device_id = self.uuid
        headers = {"Origin": "https://alice.yandex.ru", "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
        if self.cookies:
            headers["Cookie"] = self.cookies
        ws_kwargs = {}
        if self.proxy:
            ws_kwargs["proxy"] = self.proxy
        try:
            self.ws = await websockets.connect(
                WS_URL, additional_headers=headers, origin="https://alice.yandex.ru",
                max_size=2**22, open_timeout=30, ping_interval=None, **ws_kwargs,
            )
        except TypeError:
            # websockets < 14
            self.ws = await websockets.connect(
                WS_URL, extra_headers=headers, origin="https://alice.yandex.ru",
                max_size=2**22, open_timeout=30, ping_interval=None, **ws_kwargs,
            )
        # SynchronizeState
        sync = copy.deepcopy(TPL_SYNC)
        mid = new_id()
        sync["event"]["header"]["messageId"] = mid
        sync["event"]["header"]["seqNumber"] = 1
        pl = sync["event"]["payload"]
        pl["uuid"] = self.uuid
        pl["yandexuid"] = str(self.yandexuid)
        pl["vins"]["application"]["device_id"] = self.device_id
        await self.ws.send(json.dumps(sync, ensure_ascii=False))
        self.seq = 2
        t0 = time.time()
        while time.time() - t0 < 20:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=20)
            except asyncio.TimeoutError:
                break
            m = json.loads(raw)
            h = m.get("directive", {}).get("header", {})
            if h.get("name") == "Ping":
                await self._pong(h)
            if h.get("name") == "SynchronizeStateResponse":
                self.session_id = (m.get("directive", {}).get("payload") or {}).get("SessionId")
                return True
        return False

    async def _pong(self, h):
        await self.ws.send(json.dumps({
            "event": {"header": {"namespace": "System", "name": "Pong", "messageId": new_id(),
                                 "refMessageId": h.get("messageId")}, "payload": {}}
        }))
        self.seq += 1

    async def _sub(self):
        if self._sub_dialog == self.dialog_id:
            return
        self._sub_dialog = self.dialog_id
        await self.ws.send(json.dumps({
            "event": {"header": {"namespace": "System", "name": "ClientSubscriptionState",
                                 "messageId": new_id(), "seqNumber": self.seq},
                      "payload": {"subscriptions": [{"id": self.dialog_id, "state": {"full_content": {}}}],
                                  "additional_options": {"incognito_options": {"enabled": False}}}}
        }))
        self.seq += 1

    async def ask(self, prompt, timeout=45.0, on_text=None):
        """Send a text input and wait for the final answer.

        on_text(delta, full, is_final) is awaited for each text update; this is
        used by alice2api to emit real SSE deltas as the upstream frames arrive.
        """
        if self.ws is None:
            ok = await self.connect()
            if not ok:
                return {"ok": False, "err": "sync_failed"}
        await self._sub()
        ti = copy.deepcopy(TPL_TI)
        mid = new_id()
        ti["event"]["header"]["messageId"] = mid
        ti["event"]["header"]["seqNumber"] = self.seq
        self.seq += 1
        pl = ti["event"]["payload"]
        now = datetime.datetime.utcnow()
        pl["application"].update(
            uuid=self.uuid, device_id=self.device_id, os_version=UA.lower(),
            client_time=now.strftime("%Y%m%dT%H%M%S"), timestamp=str(int(time.time())),
        )
        pl["header"].update(request_id=mid, dialog_id=self.dialog_id)
        pl["request"]["event"]["text"] = prompt
        await self.ws.send(json.dumps(ti, ensure_ascii=False))

        t0 = time.time()
        prev = ""
        final_text = ""
        final = False
        quota = None
        n_frames = 0
        dirs = set()
        while time.time() - t0 < timeout:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=max(1.0, timeout - (time.time() - t0)))
            except asyncio.TimeoutError:
                break
            except websockets.exceptions.ConnectionClosed as e:
                print("WS CLOSED:", repr(e)[:200], flush=True)
                break
            n_frames += 1
            dumpraw(raw)
            m = json.loads(raw)
            d = m.get("directive") or {}
            h = d.get("header") or {}
            name = h.get("name")
            if name == "Ping":
                await self._pong(h)
                continue
            p = d.get("payload") or {}
            for dd in (p.get("directives") or []):
                if isinstance(dd, dict) and dd.get("name"):
                    dirs.add(dd["name"])
            resp = p.get("response")
            if isinstance(resp, dict):
                ts = ((resp.get("alice_2_effective_settings") or {}).get("trial_state"))
                if ts:
                    quota = ts
                for dd in (resp.get("directives") or []):
                    if isinstance(dd, dict) and dd.get("name"):
                        dirs.add(dd["name"])
            jr = p.get("json_response")
            if isinstance(jr, dict):
                rid = jr.get("request_id") or h.get("refMessageId")
                if rid and rid != mid:
                    continue  # replay / stale frame
                full = _extract_text(jr)
                if full and full != prev:
                    delta = full[len(prev):] if full.startswith(prev) else full
                    prev = full
                    final_text = full
                    if on_text is not None:
                        try:
                            await on_text(delta, full, bool(jr.get("is_last")))
                        except Exception as e:
                            print("on_text err", repr(e)[:120], flush=True)
                if jr.get("is_last"):
                    final = True
                    break
        return {
            "ok": final and bool(final_text),
            "final": final,
            "text": final_text,
            "quota": quota,
            "dirs": sorted(dirs),
            "s": round(time.time() - t0, 1),
            "frames": n_frames,
        }

    async def close(self):
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None


async def main():
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly one word: OK"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    a = Alice()
    ok = await a.connect()
    print("sync:", ok, "dialog:", a.dialog_id, "uuid:", a.uuid, flush=True)
    for i in range(n):
        r = await a.ask(prompt)
        print(json.dumps({"turn": i + 1, **r}, ensure_ascii=False), flush=True)
        if n > 1:
            await asyncio.sleep(2)
    await a.close()


if __name__ == "__main__":
    asyncio.run(main())
