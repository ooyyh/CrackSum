# -*- coding: utf-8 -*-
"""chat.z.ai 的阿里云滑块验证码 —— 纯协议实现（captcha.go 的 Python 移植）。

流程：
  DeviceData = AES128CBC(KEY_HE, join([appKey,"W",AES128CBC(KEY_O,c),"W20220202","CLOUD",""]))
  InitCaptchaV3(DeviceData) -> CertifyId
  track = {TrackList:{startTime}, TrackStartTime, VerifyTime, arg=generateArg(CertifyId)}
  data  = encrypt(b64(zlib(aliHash(track,"0000") + track)))
  VerifyCaptchaV3(CaptchaVerifyParam={certifyId,data,deviceToken,sceneId}) -> securityToken
  captcha_verify_param = b64({certifyId,isSign:true,sceneId,securityToken})

不需要浏览器，只需要一个 deviceToken（SG_WEB#<hash>-h-<ts>-<rand> 的 base64）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import random
import time
import uuid
import zlib
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import httpx

# --- 常量（来自 Z.AI 前端，公开值） ----------------------------------------
# Z.AI 前端里嵌的阿里云验证码 AccessKey（属于站点自己的公开凭据，不进仓库）
# 取值见 D3-vin/GLM-ZAI-2API 的 internal/app/captcha.go，运行时注入：
#   ZAI_CAPTCHA_AK / ZAI_CAPTCHA_SK
CAPTCHA_AK = os.environ.get("ZAI_CAPTCHA_AK", "").strip()
CAPTCHA_SK = os.environ.get("ZAI_CAPTCHA_SK", "").strip()
SCENE_ID = os.environ.get("ZAI_CAPTCHA_SCENE", "didk33e0").strip()

INIT_URL = "https://no8xfe.captcha-open-southeast.aliyuncs.com/"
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


# --- AES-128-CBC + 固定 IV ------------------------------------------------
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


# --- Aliyun RPC 签名 -------------------------------------------------------
def _enc(s: str) -> str:
    return quote(s, safe="-_.~")


def aliyun_signature(params: Dict[str, str], secret: str) -> str:
    canonical = "&".join(f"{_enc(k)}={_enc(params[k])}" for k in sorted(params))
    string_to_sign = "POST&" + _enc("/") + "&" + _enc(canonical)
    mac = hmac.new((secret + "&").encode(), string_to_sign.encode(), hashlib.sha1)
    return base64.b64encode(mac.digest()).decode()


def _query(params: Dict[str, str]) -> str:
    return "&".join(f"{_enc(k)}={_enc(params[k])}" for k in sorted(params))


def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --- 自研流密码 / hash -----------------------------------------------------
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


# --- 阿里云两次调用 --------------------------------------------------------
def init_captcha(device_data: str = "", attach: bool = False) -> str:
    if not (CAPTCHA_AK and CAPTCHA_SK):
        raise RuntimeError("set ZAI_CAPTCHA_AK / ZAI_CAPTCHA_SK")
    params = {
        "AccessKeyId": CAPTCHA_AK,
        "Action": "InitCaptchaV3",
        "Format": "JSON",
        "Language": "en",
        "Mode": "popup",
        "SceneId": SCENE_ID,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "Timestamp": _ts(),
        "UpLang": "true",
        "Version": "2023-03-05",
    }
    if attach and device_data:
        params["DeviceData"] = device_data
    params["Signature"] = aliyun_signature(params, CAPTCHA_SK)

    with httpx.Client(timeout=30, trust_env=True) as c:
        r = c.post(INIT_URL, content=_query(params),
                   headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "User-Agent": UA})
    body = r.text
    try:
        return (r.json() or {}).get("CertifyId") or ""
    except Exception:
        raise RuntimeError(f"InitCaptchaV3: {r.status_code} {body[:200]}")


def verify_captcha(certify_id: str, data_value: str, device_token: str) -> Tuple[str, str]:
    cvp = json.dumps({
        "certifyId": certify_id,
        "data": data_value,
        "deviceToken": device_token,
        "sceneId": SCENE_ID,
    }, separators=(",", ":"), ensure_ascii=False)

    params = {
        "AccessKeyId": CAPTCHA_AK,
        "Action": "VerifyCaptchaV3",
        "Format": "JSON",
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "Timestamp": _ts(),
        "Version": "2023-03-05",
        "SceneId": SCENE_ID,
        "CertifyId": certify_id,
        "CaptchaVerifyParam": cvp,
        "SignatureNonce": str(uuid.uuid4()),
    }
    params["Signature"] = aliyun_signature(params, CAPTCHA_SK)

    with httpx.Client(timeout=30, trust_env=True) as c:
        r = c.post(VERIFY_URL, content=_query(params),
                   headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "User-Agent": UA, "Referer": ""})
    try:
        d = r.json()
    except Exception:
        raise RuntimeError(f"VerifyCaptchaV3: {r.status_code} {r.text[:200]}")

    res = (d or {}).get("Result") or {}
    if d.get("Success") and res.get("VerifyResult"):
        st, ci = res.get("securityToken") or "", res.get("certifyId") or ""
        if st and ci:
            final = json.dumps({"certifyId": ci, "isSign": True, "sceneId": SCENE_ID,
                                "securityToken": st}, separators=(",", ":"), ensure_ascii=False)
            return base64.b64encode(final.encode()).decode(), ""
    return "", f"verify failed: {json.dumps(d)[:220]}"


# --- 一次完整流程 ----------------------------------------------------------
def make_device_token(fp: Optional[str] = None) -> str:
    """造一个 SG_WEB#<hash>-h-<ts>-<rand> 形态的 deviceToken。"""
    fp = fp or hashlib.sha1(os.urandom(16)).hexdigest()[:32]
    raw = f"SG_WEB#{fp}-h-{int(time.time() * 1000)}-{random.randint(100000, 999999)}"
    return base64.b64encode(raw.encode()).decode()


def captcha_payload(device_token: str, prefix: str = "no8xfe", region: str = "sgp") -> Tuple[str, str]:
    """跑完 Init→track→hash→zlib→encrypt→Verify，返回 base64 的 captcha_verify_param。"""
    fp = fingerprint_from_token(device_token)
    dd = ""
    attach = False
    if fp:
        try:
            dd = generate_device_data(SCENE_ID, prefix, region, fp)
            attach = True
        except Exception:
            attach = False

    certify_id = init_captcha(dd, attach)
    if not certify_id:
        return "", "initCaptcha returned empty CertifyId"

    now = int(time.time() * 1000)
    track = {
        "TrackList": {"fi": "", "ks": "", "mc": "", "mp": "", "mu": "", "startTime": now,
                      "tc": "", "te": "", "tmv": ""},
        "TrackStartTime": now,
        "VerifyTime": now + 15 + random.randint(0, 26),
        "arg": generate_arg(certify_id),
    }
    raw = json.dumps(track, separators=(",", ":"), ensure_ascii=False)
    combined = ali_hash(raw, "0000") + raw
    final_val = encrypt(base64.b64encode(zlib.compress(combined.encode())))
    return verify_captcha(certify_id, final_val, device_token)


if __name__ == "__main__":
    tok = os.environ.get("ZAI_DEVICE_TOKEN") or make_device_token()
    print("deviceToken:", tok[:28], "...")
    payload, err = captcha_payload(tok)
    print("err:", err or "-")
    print("payload:", (payload[:80] + "...") if payload else "(empty)")
    if payload:
        print("decoded:", base64.b64decode(payload).decode()[:200])
