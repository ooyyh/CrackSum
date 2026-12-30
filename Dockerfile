FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000 \
    CRACKSUM_DATA=/data \
    CAPTCHA_CDN_CACHE=/app/glm_captcha_node/cdn-cache \
    CAPTCHA_STALL_MS=20000

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*

# ---- Node（glm 的验证码 solver.js 用它，纯 JS + happy-dom，不需要浏览器）----
RUN curl -fsSL https://nodejs.org/dist/v22.21.1/node-v22.21.1-linux-x64.tar.xz \
        | tar -xJ -C /usr/local --strip-components=1 \
    && node -v && npm -v

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# ---- 验证码 solver（solver.js + happy-dom/undici）+ 预热 CDN 缓存 ----
COPY glm_captcha_node ./glm_captcha_node
RUN cd glm_captcha_node \
    && (npm ci --omit=dev --no-audit --no-fund || npm install --omit=dev --no-audit --no-fund) \
    && node -e "require('happy-dom'); console.log('happy-dom ok')" \
    && mkdir -p cdn-cache \
    && (node solver.js didk33e0 cn no8xfe >/dev/null 2>&1 || true) \
    && du -sh cdn-cache 2>/dev/null || true

COPY app ./app

RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

# 单进程 / 单端口 / 单一出口池
CMD ["sh", "-c", "exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --log-level info"]
