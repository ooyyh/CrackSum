# -*- coding: utf-8 -*-
"""chat.z.ai 的阿里云验证码：调 glm_captcha_node/solver.js（Node + happy-dom，无浏览器）。

solver.js 的契约：
    node solver.js <scene> <region> <prefix>
    成功时 stdout 打印 VERIFY_PARAM=<base64>
    退出码 0 成功 / 2 超时 / 3 init 失败 / 4 失败 / 5 onError / 6 参数错误
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
import zlib
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import quote

import httpx

from .. import settings

log = logging.getLogger("glm-captcha")

BASE_DIR = Path(__file__).resolve().parent.parent.parent
SOLVER_DIR = Path(os.environ.get("ZAI_SOLVER_DIR", str(BASE_DIR / "glm_captcha_node")))
SCENE_ID = os.environ.get("ZAI_CAPTCHA_SCENE", "didk33e0").strip()
REGION = os.environ.get("ZAI_CAPTCHA_REGION", "cn").strip()
PREFIX = os.environ.get("ZAI_CAPTCHA_PREFIX", "no8xfe").strip()
SOLVER_TIMEOUT = float(os.environ.get("ZAI_SOLVER_TIMEOUT", "22"))

# 旧的纯 Python 阿里云直连参数（保留给调试；正常走 solver）
CAPTCHA_AK = os.environ.get("ZAI_CAPTCHA_AK", "").strip()
CAPTCHA_SK = os.environ.get("ZAI_CAPTCHA_SK", "").strip()
INIT_URL = "https://no8xfe.captcha-open.aliyuncs.com/"
VERIFY_URL = "https://no8xfe-verify.captcha-open-southeast.aliyuncs.com/"

DEVICE_APP_NAME = "saf-captcha"
DEVICE_PLATFORM = "W.10001.c"
DEVICE_APP_VERSION = "W20220202"
AES_KEY_O = "c175a358550d02e2"
AES_KEY_HE = "45f8ac1e1de14397"
ENCRYPT_KEY = "3e627e1b4c63f913"
ARG_CONSTANT = "4xrihv8zb8tf1mfj"
ARG_PERM = [
    32, 50, 10, 51, 6, 44, 37, 16, 46, 11, 62, 19, 43, 25, 23, 30,
    60, 33, 53, 34, 7, 26, 12, 48, 5, 2, 20, 4, 61, 13, 47, 49,
    18, 29, 27, 22, 1, 17, 39, 56, 41, 38, 55, 31, 15, 58, 52, 40,
    8, 57, 45, 35, 59, 36, 42, 54, 63, 3, 24, 28, 14, 9, 0, 21,
]
UA = os.environ.get(
    "ZAI_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
)


# ---------------------------------------------------------------- solver ----
_node_path: Optional[str] = None


def node_binary() -> Optional[str]:
    global _node_path
    if _node_path is None:
        _node_path = shutil.which("node") or ""
    return _node_path or None


def solver_ready() -> bool:
    return bool(node_binary()) and (SOLVER_DIR / "solver.js").exists() \
        and (SOLVER_DIR / "node_modules").exists()


def _solve_remote(scene: str, region: str, prefix: str, url: str = "") -> str:
    """先问远程解算服务（VPS 上跑 solver.js，快且稳）。"""
    url = (url or os.environ.get("ZAI_SOLVER_URL")
           or getattr(settings, "ZAI_SOLVER_URL", "") or "").strip().rstrip("/")
    if not url:
        return ""
    token = (os.environ.get("ZAI_SOLVER_TOKEN") or getattr(settings, "ZAI_SOLVER_TOKEN", "") or "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    for attempt in range(3):
        try:
            with httpx.Client(timeout=float(os.environ.get("ZAI_SOLVER_HTTP_TIMEOUT", "60")),
                              trust_env=False) as c:
                r = c.get(f"{url}/solve", params={"scene": scene, "region": region, "prefix": prefix},
                          headers=headers)
            if r.status_code == 200:
                d = r.json()
                if d.get("param"):
                    log.info("remote solver ok in %ss (cid=%s)", d.get("secs"),
                             _certify_id(d["param"])[:12])
                    return d["param"]
            log.warning("remote solver %s (try %d): %s", r.status_code, attempt + 1, r.text[:100])
        except Exception as e:  # noqa: BLE001
            log.warning("remote solver failed (try %d): %s", attempt + 1, str(e)[:100])
    return ""


def solve_param(scene: str = SCENE_ID, region: str = REGION, prefix: str = PREFIX) -> str:
    """拿到 captcha_verify_param（base64）：远程服务优先，失败回落本地 node。"""
    remote = _solve_remote(scene, region, prefix)
    if remote:
        return remote

    node = node_binary()
    if not node:
        raise RuntimeError("node not found — install node to enable glm captcha")
    if not (SOLVER_DIR / "solver.js").exists():
        raise RuntimeError(f"solver.js missing at {SOLVER_DIR}")

    env = dict(os.environ)
    env.setdefault("NODE_OPTIONS", "--max-old-space-size=192")
    # solver 直连（cloudauth/alicdn 都能直连，走免费代理反而更慢更不稳）
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    # CDN 磁盘缓存（构建时预热，省掉 ~850KB 静态资源下载）
    cache_dir = os.environ.get("CAPTCHA_CDN_CACHE")
    if cache_dir:
        env["CAPTCHA_CDN_CACHE"] = cache_dir
    # 慢机器上 6s 的 stall 阈值太激进，会把正常的 pe.js 判成卡死
    env.setdefault("CAPTCHA_STALL_MS", os.environ.get("ZAI_STALL_MS", "20000"))

    attempts = int(os.environ.get("ZAI_SOLVER_RETRIES", "1"))
    last = ""
    for i in range(attempts):
        t0 = time.time()
        try:
            proc = subprocess.run(
                [node, "solver.js", scene, region, prefix],
                cwd=str(SOLVER_DIR),
                capture_output=True,
                text=True,
                timeout=SOLVER_TIMEOUT,
                env=env,
            )
        except subprocess.TimeoutExpired:
            last = f"local solver timed out after {SOLVER_TIMEOUT:.0f}s"
            log.warning("solver attempt %d failed: %s", i + 1, last)
            break
        out, err = proc.stdout or "", proc.stderr or ""
        m = re.search(r"VERIFY_PARAM=(\S+)", out)
        if m:
            param = m.group(1)
            log.info("solver ok in %.1fs (cid=%s)", time.time() - t0, _certify_id(param)[:12])
            return param
        last = f"rc={proc.returncode} {(err.strip() or out.strip())[:120]}"
        log.warning("solver attempt %d failed: %s", i + 1, last)
        time.sleep(1.5)
    # 可选兜底：配置了远程解算服务就用它
    fb = (os.environ.get("ZAI_SOLVER_FALLBACK_URL")
          or getattr(settings, "ZAI_SOLVER_FALLBACK_URL", "")
          or "http://38.14.255.248:8033").strip()
    if fb:
        alt = _solve_remote(scene, region, prefix, url=fb)
        if alt:
            return alt
    raise RuntimeError(f"solver failed after {attempts}: {last}")


def _certify_id(param: str) -> str:
    try:
        raw = base64.b64decode(param + "=" * (-len(param) % 4)).decode("utf-8", "replace")
        return json.loads(raw).get("certifyId", "")
    except Exception:
        return ""


# ------------------------------------------------ 以下为旧纯 Python 直连实现 ----
# 说明：阿里云现在要求 deviceToken 由 FeiLin 现场产出，这条路只能跑到 VerifyCode
# F001/F014，留作参考，正常运行请用 solve_param()。
def _device_iv() -> bytes:
    words = [808530483, 875902519, 943276354, 1128547654]
    return b"".join(w.to_bytes(4, "big") for w in words)


def _aes_cbc_b64(key_str: str, plaintext: str) -> str:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = key_str.encode()[:16]
    data = plaintext.encode()
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(_device_iv())).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


def generate_device_data(scene_id: str, prefix: str, region: str, app_key: str) -> str:
    c = "#".join([DEVICE_PLATFORM, DEVICE_APP_NAME, scene_id, "captcha-normal", prefix, region])
    e1 = _aes_cbc_b64(AES_KEY_O, c)
    joined = "#".join([app_key, "W", e1, DEVICE_APP_VERSION, "CLOUD", ""])
    return _aes_cbc_b64(AES_KEY_HE, joined)


def fingerprint_from_token(device_token: str) -> str:
    try:
        raw = base64.b64decode(device_token + "=" * (-len(device_token) % 4)).decode("utf-8", "replace")
    except Exception:
        return ""
    parts = raw.split("#", 2)
    if len(parts) < 2:
        return ""
    return parts[1].split("-h-")[0]


def _enc(s: str) -> str:
    return quote(s, safe="-_.~")


def aliyun_signature(params: Dict[str, str], secret: str) -> str:
    import hashlib as _h
    import hmac

    canonical = "&".join(f"{_enc(k)}={_enc(params[k])}" for k in sorted(params))
    string_to_sign = "POST&" + _enc("/") + "&" + _enc(canonical)
    mac = hmac.new((secret + "&").encode(), string_to_sign.encode(), _h.sha1)
    return base64.b64encode(mac.digest()).decode()


def _query(params: Dict[str, str]) -> str:
    return "&".join(f"{_enc(k)}={_enc(params[k])}" for k in sorted(params))


def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ksa(key: str) -> list:
    r = list(ARG_PERM)
    n, rlen = key, 64
    j = 0
    for i in range(rlen):
        j = (((i + j + r[i] + r[j]) >> 1) + ord(n[i % len(n)])) & (rlen - 1)
        if i != j:
            r[i], r[j] = r[j], r[i]
    return r


def _prga(r: list, data: bytes) -> bytes:
    out = bytearray()
    e = a = 0
    for ch in data:
        a = ((e ^ a) + (r[e] ^ r[a])) & 63
        if e != a:
            r[e], r[a] = r[a], r[e]
        m = ch + e + r[e] - a - r[a]
        m ^= (r[e] + r[a])
        m ^= r[(r[e] + r[a]) & 63]
        out.append(m & 0xFF)
        e = (e + 1) & 63
    return bytes(out)


def generate_arg(certify_id: str) -> str:
    return base64.b64encode(_prga(_ksa(ARG_CONSTANT), certify_id.encode())).decode()


def encrypt(plaintext: bytes) -> str:
    return base64.b64encode(_prga(_ksa(ENCRYPT_KEY), plaintext)).decode()


def ali_hash(input_str: str, salt: str) -> str:
    e = [(i << 4) + (i % 16) for i in range(16)]
    f = 16
    j = 0
    for i in range(f):
        j = (((i + j + e[i] + e[j]) >> 1) + ord(salt[i % len(salt)])) & (f - 1)
        e[i], e[j] = e[j], e[i]
    p = q = 0
    for ch in input_str.encode():
        q = ((p ^ q) + (e[p] ^ e[q])) & (f - 1)
        e[p], e[q] = e[q], e[p]
        c = ((ch + p + q) ^ e[p] ^ e[q]) & 0xFF
        e[p] = c
        p = (p + 1) & (f - 1)
    for step in range(2 * f):
        pos = step % f
        if pos:
            e[pos] ^= e[pos - 1]
        else:
            e[0] ^= e[f - 1]
    return "".join(f"{b:02x}" for b in e)


def init_captcha(device_data: str = "", attach: bool = False) -> str:
    if not (CAPTCHA_AK and CAPTCHA_SK):
        raise RuntimeError("set ZAI_CAPTCHA_AK / ZAI_CAPTCHA_SK")
    params = {
        "AccessKeyId": CAPTCHA_AK, "Action": "InitCaptchaV3", "Format": "JSON",
        "Language": "en", "Mode": "popup", "SceneId": SCENE_ID,
        "SignatureMethod": "HMAC-SHA1", "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0", "Timestamp": _ts(), "UpLang": "true",
        "Version": "2023-03-05",
    }
    if attach and device_data:
        params["DeviceData"] = device_data
    params["Signature"] = aliyun_signature(params, CAPTCHA_SK)
    with httpx.Client(timeout=30, trust_env=True) as c:
        r = c.post(INIT_URL, content=_query(params),
                   headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "User-Agent": UA})
    return (r.json() or {}).get("CertifyId") or ""


def make_device_token(fp: Optional[str] = None) -> str:
    fp = fp or hashlib.sha1(os.urandom(16)).hexdigest()[:32]
    raw = f"SG_WEB#{fp}-h-{int(time.time() * 1000)}-{__import__('random').randint(100000, 999999)}"
    return base64.b64encode(raw.encode()).decode()


if __name__ == "__main__":
    print("solver dir:", SOLVER_DIR, "| node:", node_binary(), "| ready:", solver_ready())
    p = solve_param()
    print("param:", p[:70], "...")
    print("decoded:", base64.b64decode(p + "=" * (-len(p) % 4)).decode()[:200])
