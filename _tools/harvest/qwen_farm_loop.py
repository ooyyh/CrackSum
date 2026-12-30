"""Qwen 身份农场守护：额度低于阈值就自动跑一轮 SSAID 轮换补身份。

用法: python qwen_farm_loop.py [--threshold 80] [--interval 120]
"""
import json
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import requests

GATEWAY = "https://helpful-fly-ooyyh-b6b026fa.cloud.mistral.run"
FARM = r"E:\ZProject\register\CrackSum\cracksum-gateway\_tools\harvest\_ssaid_farm.py"
LOG = r"E:\ZProject\register\CrackSum\sgrev\farm_loop.log"
THRESHOLD = 80
INTERVAL = 120


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def left() -> int:
    try:
        h = requests.get(GATEWAY + "/health", timeout=25).json()
        return int(h.get("qwen_messages_left") or 0)
    except Exception as e:
        log(f"health ERR {type(e).__name__} {str(e)[:60]}")
        return -1


def farm_once() -> None:
    log("running one farm round ...")
    r = subprocess.run([sys.executable, FARM, "1"], capture_output=True, text=True,
                       timeout=600)
    for line in (r.stdout or "").splitlines():
        if any(k in line for k in ("ssaid=", "push:", "done", "err", "ERR")):
            log("  " + line.strip()[:160])
    if r.returncode != 0:
        log(f"  farm rc={r.returncode} {(r.stderr or '')[:120]}")


def main():
    args = sys.argv[1:]
    th = THRESHOLD
    iv = INTERVAL
    for i, a in enumerate(args):
        if a == "--threshold" and i + 1 < len(args):
            th = int(args[i + 1])
        if a == "--interval" and i + 1 < len(args):
            iv = int(args[i + 1])
    log(f"farm loop start: threshold={th} interval={iv}s")
    while True:
        n = left()
        log(f"messages_left={n}")
        if n >= 0 and n < th:
            farm_once()
        time.sleep(iv)


if __name__ == "__main__":
    main()
