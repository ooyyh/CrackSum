#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Refresh the Duck.ai proxy pool.

Stage 1 (httpx): fetch ip.ooyyh candidates and probe duck.ai's status endpoint
  through each proxy (200 + x-vqd-hash-1 header required).
Stage 2 (duckprobe, Go): real chat round trip with the embedded VQD challenge
  solver + Chrome TLS fingerprint; keep the fastest working proxies.

Writes /opt/duckapi/working.txt atomically and exits 0 when the pool was
updated (caller restarts duckapi-pool), 2 when nothing changed, 1 on error.
"""
import argparse
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

BASE_DIR = Path("/opt/duckapi")
SOURCE = "https://ip.ooyyh.cc.cd/api/v1/web.txt"
STATUS_URL = "https://duck.ai/duckchat/v1/status"
UA = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"


def log(msg):
    print(f"[drefresh {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def fetch_candidates() -> list[str]:
    r = httpx.get(SOURCE, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    r.raise_for_status()
    out, seen = [], set()
    non_http = 0
    for line in r.text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "://" not in line:
            line = "http://" + line
        if not line.lower().startswith("http://"):
            non_http += 1
            continue
        if line not in seen:
            seen.add(line)
            out.append(line)
    log(f"source {SOURCE}: {len(out)} http candidates (skipped {non_http} non-http)")
    return out


async def stage1(cands: list[str], conc: int, timeout: float) -> list[tuple[str, int]]:
    sem = asyncio.Semaphore(conc)
    results: list[tuple[str, int]] = []
    done = 0
    t0 = time.time()

    async def one(proxy: str):
        nonlocal done
        async with sem:
            try:
                t = time.time()
                async with httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(timeout, connect=min(6.0, timeout)),
                                             follow_redirects=False, verify=False) as c:
                    r = await c.get(STATUS_URL, headers={
                        "User-Agent": UA, "Accept": "*/*", "x-vqd-accept": "1",
                        "Referer": "https://duck.ai/", "Origin": "https://duck.ai",
                    })
                    if r.status_code == 200 and r.headers.get("x-vqd-hash-1"):
                        results.append((proxy, int((time.time() - t) * 1000)))
            except Exception:  # noqa: BLE001
                pass
            finally:
                done += 1
                if done % 400 == 0:
                    log(f"stage1 progress {done}/{len(cands)} survivors={len(results)}")

    await asyncio.gather(*(one(c) for c in cands))
    results.sort(key=lambda x: x[1])
    log(f"stage1 done in {time.time()-t0:.1f}s: {len(results)}/{len(cands)} status-ok")
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conc1", type=int, default=150)
    ap.add_argument("--timeout1", type=float, default=10.0)
    ap.add_argument("--max-stage1", type=int, default=160, help="candidates passed to duckprobe")
    ap.add_argument("--probe-conc", type=int, default=10)
    ap.add_argument("--probe-timeout", type=float, default=40.0)
    ap.add_argument("--max-keep", type=int, default=16)
    ap.add_argument("--min-keep", type=int, default=3)
    ap.add_argument("--stage1-only", action="store_true")
    ap.add_argument("--out", default=str(BASE_DIR / "working.txt"))
    args = ap.parse_args()

    t0 = time.time()
    cands = fetch_candidates()
    if not cands:
        log("no candidates")
        return 1
    ok = asyncio.run(stage1(cands, args.conc1, args.timeout1))
    s1_path = BASE_DIR / "stage1.txt"
    s1_path.write_text("\n".join(p for p, _ in ok[: args.max_stage1]) + ("\n" if ok else ""), encoding="utf-8")
    log(f"stage1 candidates saved: {min(len(ok), args.max_stage1)} -> {s1_path}")
    if args.stage1_only:
        return 0
    if len(ok) < args.min_keep:
        log(f"stage1 survivors too few ({len(ok)}) — keeping previous pool")
        return 2

    out_new = BASE_DIR / "working.new"
    cmd = ["/opt/duckapi/duckprobe", "-proxies", str(s1_path), "-out", str(out_new),
           "-conc", str(args.probe_conc), "-timeout", f"{args.probe_timeout}s", "-max", str(args.max_keep)]
    log("duckprobe: " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-12:])
    print(tail, flush=True)
    if proc.returncode != 0:
        log(f"duckprobe exited {proc.returncode}: {(proc.stderr or '')[:200]}")
        return 1
    working = [l.strip() for l in out_new.read_text(encoding="utf-8").splitlines() if l.strip()] if out_new.exists() else []
    log(f"stage2 working={len(working)} in {time.time()-t0:.1f}s total")
    if len(working) < args.min_keep:
        log(f"only {len(working)} working (< {args.min_keep}) — keeping previous pool")
        return 2
    dest = Path(args.out)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text("\n".join(working) + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    log(f"pool updated ({len(working)} proxies) -> {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
