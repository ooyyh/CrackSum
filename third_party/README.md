# third_party

这里是各上游的**原始实现**，按语言分两类。

## 已合并进网关（Python）

这些的协议逻辑已经搬到 `app/upstreams/`，构建镜像时**不需要**它们，
保留源码只为对照和回滚。

| 目录 | 上游 | 原端口 | 备注 |
|---|---|---|---|
| `alice2api/` | Alice | 8021 | WebSocket 协议，24k 字符上下文 |
| `duckapi/` | duck.ai | 8014 | Go 二进制 + Python 路由，未合并 |
| `faceb-proxy/` | faceb | 8013 | |
| `nomask-proxy/` | NoMask | 8011 | |
| `chatgpt-proxy/` | ChatGPT 匿名 | 8010 | 代码量最大（9k 行） |

## 需要独立部署（Go / Bun）

Koyeb 单容器 512MB 内存装不下多个运行时，所以这四个只能单独跑，
网关通过反向代理接入（后续版本支持 `UPSTREAM_PROXY_<NAME>`）。

| 目录 | 上游 | 语言 | 约行数 |
|---|---|---|---|
| `glm-zai-2api/` | z.ai | Go | 13853 |
| `kilo-gateway/` | Kilo | Bun/TS | 10363 |
| （gemini-web2api） | Gemini | Go 二进制 | 无源码 |
| （duckapi 的 Go 二进制） | duck.ai | Go | 无源码 |

## 注意

- 这些目录里的 `.env` / `proxies.env` / `proxies.txt` / `working.txt` 已被
  `.gitignore` 排除，**不要提交任何密钥或代理凭据**。
- 每个项目自带 `hourly_refresh.sh` + systemd unit，是原服务器上的部署方式，
  仅供参考。
