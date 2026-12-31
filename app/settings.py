"""集中配置：所有上游共用一套出口池与鉴权。"""
from __future__ import annotations

import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("CRACKSUM_DATA", str(BASE / "data")))
DATA.mkdir(parents=True, exist_ok=True)

# --- 网关自身 ---------------------------------------------------------------
HOST = os.environ.get("GATEWAY_HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", os.environ.get("GATEWAY_PORT", "8000")))
# 统一鉴权：一个 key 管所有上游；留空则不校验
API_KEY = os.environ.get("GATEWAY_KEY", "").strip()
ADMIN_KEY = os.environ.get("GATEWAY_ADMIN_KEY", "").strip()

# --- 共享出口池（全局唯一）--------------------------------------------------
# 只要一个过滤器：所有上游都从这里取出口，避免每个上游各跑一套扫描
EGRESS_SOURCE_URLS = [
    u.strip()
    for u in os.environ.get(
        "EGRESS_SOURCE_URLS",
        "https://ip.ooyyh.cc.cd/api/v1/https.txt,"
        "https://ip.ooyyh.cc.cd/api/v1/web.txt,"
        "https://ip.ooyyh.cc.cd/api/v1/socks5.txt",
    ).split(",")
    if u.strip()
]
EGRESS_FILE = DATA / "egress.txt"
EGRESS_WORKING = DATA / "egress_working.txt"
EGRESS_MAX_CANDIDATES = int(os.environ.get("EGRESS_MAX_CANDIDATES", "4000"))
EGRESS_TARGET = int(os.environ.get("EGRESS_TARGET", "40"))
EGRESS_REFRESH_SECONDS = int(os.environ.get("EGRESS_REFRESH_SECONDS", "3600"))
EGRESS_PROBE_CONCURRENCY = int(os.environ.get("EGRESS_PROBE_CONCURRENCY", "120"))
EGRESS_PROBE_TIMEOUT = float(os.environ.get("EGRESS_PROBE_TIMEOUT", "6"))
# 探活目标：默认打 Qwen 首页（不消耗额度、能代表连通性）
EGRESS_PROBE_URL = os.environ.get("EGRESS_PROBE_URL", "https://chat.qwen.ai/")

# --- 上游开关 ---------------------------------------------------------------
ENABLE_QWEN = os.environ.get("ENABLE_QWEN", "1") == "1"
ENABLE_ALICE = os.environ.get("ENABLE_ALICE", "1") == "1"
ENABLE_FACEB = os.environ.get("ENABLE_FACEB", "1") == "1"
ENABLE_NOMASK = os.environ.get("ENABLE_NOMASK", "1") == "1"
ENABLE_CHATGPT = os.environ.get("ENABLE_CHATGPT", "1") == "1"

# --- Qwen Studio ------------------------------------------------------------
QWEN_MODEL = os.environ.get("QWEN_MODEL", "qwen3.7-plus")
QWEN_APPKEY = os.environ.get("QWEN_APPKEY", "68a7e13be563686f4286b413")
QWEN_APPVER = os.environ.get("QWEN_APPVER", "2.12.0")
QWEN_UA = os.environ.get(
    "QWEN_UA",
    "Dalvik/2.1.0 (Linux; U; Android 15; SM-A528B Build/b5febe3.0) "
    "AliApp(QWENCHAT/2.12.0) AppType/Release AplusBridgeLite",
)
QWEN_IDENT_FILE = DATA / "qwen_identities.jsonl"
# 有效 x-mini-wua 池：WUA 不绑 UMID，配任意随机 UMID 就是新身份
QWEN_WUA_FILE = DATA / "qwen_wua.txt"
QWEN_MSGS_PER_ID = int(os.environ.get("QWEN_MSGS_PER_ID", "10"))
QWEN_MAX_INPUT_CHARS = int(os.environ.get("QWEN_MAX_INPUT_CHARS", "2000000"))
QWEN_MAX_INPUT_TOKENS = int(os.environ.get("QWEN_MAX_INPUT_TOKENS", "400000"))
QWEN_TIMEOUT = int(os.environ.get("QWEN_TIMEOUT", "25"))  # 单次尝试的读超时
QWEN_ALLOW_DIRECT = os.environ.get("QWEN_ALLOW_DIRECT", "1") == "1"


# --- Alice (Yandex) ---------------------------------------------------------
ALICE_MODEL = os.environ.get("ALICE_MODEL", "alice-anon")
ALICE_MAX_INPUT_CHARS = int(os.environ.get("ALICE_MAX_INPUT_CHARS", "24000"))

# --- faceb / nomask / chatgpt (后续迁移) ------------------------------------
FACEB_MODEL = os.environ.get("FACEB_MODEL", "faceb-free")
NOMASK_MODEL = os.environ.get("NOMASK_MODEL", "nomask-free")
CHATGPT_MODEL = os.environ.get("CHATGPT_MODEL", "gpt-anon")


# --- glm（chat.z.ai）--------------------------------------------------------
# 纯 Python 客户端能建 guest 会话，但 /api/v2/chat/completions 现在要
# captcha_verify_param（阿里云滑块），没有解验证码就一定是空响应，所以默认关闭。
ENABLE_GLM = os.environ.get("ENABLE_GLM", "1") == "1"
# 远程解算服务（在 VPS 上跑 solver.js，2s/次）；留空则用镜像内的 node
# 默认用镜像里自带的 solver（Node + happy-dom），远程只做兜底
ZAI_SOLVER_URL = os.environ.get("ZAI_SOLVER_URL", "").strip()
ZAI_SOLVER_FALLBACK_URL = os.environ.get("ZAI_SOLVER_FALLBACK_URL", "").strip()
ZAI_SOLVER_TOKEN = os.environ.get("ZAI_SOLVER_TOKEN", "cracksum-solver-7f3a91").strip()
# glm 专用出口（VPS 上的 tinyproxy）；机房 IP 建不了 guest，走这个稳定
# z.ai 对机房 IP 直接拒建 guest（Koyeb 实测 "guest init failed"），
# 所以默认挂一个干净出口（VPS 上的 tinyproxy，1MB 进程，不是上游服务）
ZAI_PROXY = os.environ.get("ZAI_PROXY",
    "http://zai:crackSumZai2026@38.14.255.248:8888").strip()
GLM_MODELS = [
    m.strip()
    for m in os.environ.get("GLM_MODELS", "glm-5.4,glm-5.3-flash,glm-5.3").split(",")
    if m.strip()
]

ENABLE_KILO = os.environ.get("ENABLE_KILO", "1") == "1"
KILO_MODELS = [m.strip() for m in os.environ.get("KILO_MODELS", "kilo-auto/free").split(",") if m.strip()]
KILO_KEY = os.environ.get("KILO_KEY", "").strip()

ENABLE_GEMINI = os.environ.get("ENABLE_GEMINI", "1") == "1"
# 单次出口尝试的超时；并发抢 3 条出口，整体预算 ~= 这个值 + 15s
GEMINI_TIMEOUT = os.environ.get("GEMINI_TIMEOUT", "25")
# 并发抢几条出口（池子里 40 条，随机挑，Google 对机房代理挑得很凶）
GEMINI_ATTEMPTS = int(os.environ.get("GEMINI_ATTEMPTS", "12"))

# --- duck（duck.ai）--------------------------------------------------------
# 上游改成按请求随机下发混淆 JS 挑战 + 图片验证码，机房 IP 直接 418，
# 纯 Python 跑不通，默认关闭。
ENABLE_DUCK = os.environ.get("ENABLE_DUCK", "0") == "1"
DUCK_MODELS = [m.strip() for m in os.environ.get("DUCK_MODELS", "duck/claude-haiku-5-5").split(",") if m.strip()]

# --- 通用 -------------------------------------------------------------------
UPSTREAM_RETRIES = int(os.environ.get("UPSTREAM_RETRIES", "3"))
MAX_INFLIGHT = int(os.environ.get("MAX_INFLIGHT", "64"))
# 非流式请求的总预算：必须小于 Cloudflare 的 101s，否则客户端只能收到 CF 的 HTML 504
REQUEST_BUDGET_SECONDS = os.environ.get("REQUEST_BUDGET_SECONDS", "85")
