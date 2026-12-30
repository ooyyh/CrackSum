# CrackSum Gateway

一个进程、一个端口、一个出口池，把 9 个 AI 上游统一成 OpenAI 兼容接口。

## 设计

Koyeb 免费实例只有 512MB，原本 9 个项目各跑一个服务（Go / Bun / Python 混合）会同时爆端口和内存。
这里把协议实现全部合并进一个 Python 网关：

- **一个端口**：`PORT`（默认 8000）
- **一个出口池**：`app/egress.py` 全局唯一，所有上游共用，只扫一轮
- **一套鉴权**：`GATEWAY_KEY` 管所有上游，`/admin/*` 各自可选
- **零外部二进制**：没有 Go / Node / Bun 子进程，`docker run` 只有一个 uvicorn

## 上游与状态

| model | 上游 | 实现 | 实测 |
|---|---|---|---|
| `qwen3.7-plus` | chat.qwen.ai（Studio 匿名） | `app/upstreams/qwen.py` | 需 `/admin/identities` 注入设备身份，否则 429 |
| `alice-anon` | alice.yandex.ru | `alice.py` + `alice_ws.py` | ✅ 流式 6s / 非流式 78s |
| `deepseek-v4-1-flash-1214-abliterated` | nomask | `nomask.py` | ⚠️ 40s~100s+，经常顶到超时 |
| `faceb/free` | faceb.ai | `faceb.py` | ✅ 21s |
| `auto` | chatgpt（匿名注册） | `chatgpt*.py` | ❌ 上游 `RemoteProtocolError`，匿名链路被断 |
| `kilo-auto/free` | api.kilo.ai | `kilo.py` | ✅ 3s |
| `gemini-*` | gemini.google.com | `gemini.py` + `gemini_impl/` | ✅ 10~40s（并发抢出口 + 粘住能过 Google 的 IP） |
| `glm-*` | chat.z.ai | `glm.py` + `glm_impl.py` + `glm_captcha_node/` | ✅ 阿里云验证码用 `solver.js`（Node + happy-dom，无浏览器）解，guest 会话池轮换 |
| `duck/*` | duck.ai | 未实现 | ⛔ 按请求下发随机混淆 JS + 图片验证码，机房 IP 直接 418，默认 `ENABLE_DUCK=0` |

> 慢上游请用 `"stream": true`：非流式请求超过 85s 会被网关判超时（Cloudflare 101s 会先把连接掐掉）。


## glm 是怎么打通的（无浏览器）

1. `glm_captcha_node/solver.js`（源自 GLM-ZAI-2API 的 captcha_node）在 Node + happy-dom 里
   跑阿里云 `InitCaptchaV3 → FeiLin 设备指纹 → VerifyCaptchaV3`，输出
   `VERIFY_PARAM=<b64>`，内容就是 z.ai 要的 `captcha_verify_param`
   （`{certifyId, sceneId, isSign:true, securityToken}`）
2. `app/upstreams/glm_captcha.py` 调它（优先远程解算服务 `ZAI_SOLVER_URL`，失败回落本地 node）
3. `glm.py` 维护 guest 会话池（z.ai 的 guest 一条就废）+ 专用出口 `ZAI_PROXY`
4. `glm_impl.py` 按 z.ai 的流式补丁协议（`edit_index`/`edit_content` + `delta_content`）拼正文，
   并剥掉开头的 `<details>` 思考块

duck 仍然关着：上游是**图片人机验证**（"选出所有含鸭子的方格"），不是协议问题。

## 接口

```
GET  /health                    健康 + 出口池状态 + 上游清单
GET  /v1/models                 所有上游模型
POST /v1/chat/completions       OpenAI 兼容（stream 支持）
POST /admin/identities          注入 Qwen 游客身份 [{umid, wua, ua}]
GET  /admin/egress              出口池状态
POST /admin/egress/refresh      手动刷新出口池
GET  /admin/upstreams           上游清单
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | 8000 | 监听端口（Koyeb 自动注入） |
| `GATEWAY_KEY` | 空 | 统一 API key，空则不校验 |
| `GATEWAY_ADMIN_KEY` | 空 | admin 接口 key |
| `EGRESS_SOURCE_URLS` | ip.ooyyh 三源 | 代理源，逗号分隔 |
| `EGRESS_TARGET` | 40 | 每次刷新保留多少可用出口 |
| `EGRESS_REFRESH_SECONDS` | 3600 | 刷新间隔 |
| `EGRESS_MAX_CANDIDATES` | 600 | 单次最多测多少候选 |
| `EGRESS_PROBE_*` | 8s / 60 并发 | 探活超时与并发 |
| `ENABLE_QWEN/ALICE/NOMASK/FACEB/CHATGPT/KILO/GEMINI` | 1 | 上游开关 |
| `ENABLE_GLM` / `ENABLE_DUCK` | 0 | 需验证码通道，默认关 |
| `QWEN_MAX_INPUT_CHARS` | 2000000 | 输入字符上限（实测 2M 字符 ≈ 409k tokens） |
| `QWEN_MAX_INPUT_TOKENS` | 400000 | 估算 token 上限（中文按 1.5 字符/token） |

## 本地运行

```bash
pip install -r requirements.txt
GATEWAY_KEY=demo python -m uvicorn app.main:app --port 8000
curl -s localhost:8000/health | jq
```

## 添加一个上游

1. 在 `app/upstreams/` 新建模块，继承 `base.Upstream`，实现 `handle_chat()`
2. 出口一律用 `egress.POOL.pick() / mark_bad() / mark_good()`
3. 在 `app/upstreams/__init__.py` 的 `bootstrap()` 里登记

`third_party/` 保留了原始项目源码，方便对照协议。
