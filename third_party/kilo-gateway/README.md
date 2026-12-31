<div align="center">

# ⚡ kilo-gateway

**Every free model on Kilo, behind one endpoint.**

OpenAI- and Anthropic-compatible. Anonymous by default. Managed keys, quotas,
analytics and a dashboard — in a single binary with no runtime dependencies.

[Quick start](#quick-start) · [Dashboard](#dashboard) · [Configuration](#configuration) · [Auth](#authentication) · [How it works](#how-it-works)

</div>

---

## Why

Kilo Gateway gives you free access to a rotating catalog of frontier models.
Its API is OpenAI-shaped, which is fine until you want to point a *different*
tool at it, track who used what, cap a runaway agent, or keep a provider blip
from breaking your workflow.

`kilo-gateway` sits in front of it:

- **One endpoint, two wire protocols.** `/v1/chat/completions` (OpenAI) and
  `/v1/messages` (Anthropic) both work. The Anthropic path is a *faithful
  passthrough* — request body, `anthropic-version`, `anthropic-beta`, `x-api-key`
  and the SSE event stream cross the gateway untouched.
- **A real model catalog.** `GET /v1/models` and `GET /v1/models/{id}` serve the
  full capability row — context window, output limit, tools/vision/reasoning,
  supported parameters, string pricing — in either the OpenAI or the Anthropic
  shape, with an ETag. Over-asked `max_tokens` on the OpenAI wire is clamped,
  never forwarded; the Anthropic wire is passed through untouched.
- **Nothing to install.** One compiled binary. No Python, no Node, no Redis, no
  Postgres. State is a SQLite file.
- **Anonymous-first.** It works with zero configuration. Add keys and accounts
  when you want accounting, not before.
- **Never fails on a rate limit.** A rejected upstream credential is classified,
  benched and the request retried on the next one; only when no credential can
  serve does it degrade to rotating anonymous exits instead of returning `429`.
- **Egress you control.** Rotate upstream traffic through WARP or any HTTP
  CONNECT proxy, with direct fallback so a dead tunnel costs latency, not a request.

## Quick start

### One-shot install

<table>
<tr><th>Linux</th><th>Windows</th></tr>
<tr><td>

```sh
curl -fsSL https://raw.githubusercontent.com/dumbzombies/kilo-gateway/main/install.sh | sh
```

</td><td>

```powershell
irm https://raw.githubusercontent.com/dumbzombies/kilo-gateway/main/install.ps1 | iex
```

</td></tr>
<tr><th>Termux (Android)</th><th>From source</th></tr>
<tr><td>

```sh
pkg install bun git
curl -fsSL https://raw.githubusercontent.com/dumbzombies/kilo-gateway/main/install.sh | sh
```

</td><td>

```sh
git clone https://github.com/dumbzombies/kilo-gateway
cd kilo-gateway && bun install
bun src/server.ts
```

</td></tr>
</table>

Then open **http://127.0.0.1:8080/**.

### Talk to it

```bash
# OpenAI wire
curl http://127.0.0.1:8080/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"kilo-auto/free","messages":[{"role":"user","content":"hi"}]}'
```

```bash
# Anthropic wire — point Claude Code or the Anthropic SDK straight at it
export ANTHROPIC_BASE_URL="http://127.0.0.1:8080"
export ANTHROPIC_API_KEY=""            # must be explicitly empty
export ANTHROPIC_AUTH_TOKEN="sk-..."   # your Kilo key, or a kg_ gateway key
export ANTHROPIC_MODEL="anthropic/claude-sonnet-4.5"
```

## Dashboard

A single-file dashboard ships inside the binary — charts, live request log,
streaming playground, key management, account management, egress policy.

```mermaid
flowchart LR
  C[Client<br/>OpenAI or Anthropic] -->|/v1/*| G

  subgraph G[kilo-gateway]
    direction TB
    A[auth<br/>anonymous · kg_ key · account] --> Q[quota<br/>reserve · degrade]
    Q --> E[egress<br/>WARP pool · direct fallback]
    E --> R[records<br/>SQLite]
  end

  E -->|passthrough| U[(Kilo Gateway)]
  R --> D[Dashboard<br/>/]
```

The dashboard needs no login on a fresh install. Set `ADMIN_TOKEN` to close it.

## Authentication

Three credentials, each for a different job.

| Credential | For | Created by |
|---|---|---|
| *none* | anonymous access — the default | — |
| `kg_…` **gateway key** | apps and agents you want metered | Dashboard → API keys |
| **account** (device flow) | humans using the dashboard | `bun src/authflow.ts` |

Gateway keys never leave the box: only a SHA-256 is stored, and the secret is
shown once at creation.

### Signing a terminal in (RFC 8628 device flow)

```bash
bun src/authflow.ts http://127.0.0.1:8080 --out ./credentials.json
```

It prints a code, you approve it in the browser at `/device`, and the terminal
receives a bearer token in a `credentials.json`:

```json
{
  "schemaVersion": 1,
  "apiBaseUrl": "http://127.0.0.1:8080",
  "accessToken": "kgd_…",
  "authStyle": "bearer",
  "expiresAt": "2026-12-25T…",
  "user": { "id": "…", "name": "…", "email": "…" }
}
```

## Quotas that degrade instead of failing

A gateway key can carry `rpm` and `daily_limit`. When it runs out, the request
is **not** rejected — it first borrows a `serving` pooled credential, and only
when the pool has nothing usable does it drop to the anonymous tier, which is
why an agent that hits a limit keeps working:

```http
HTTP/1.1 200 OK
x-gateway-tier: anonymous
x-gateway-degraded: rpm
retry-after: 60
```

`x-gateway-tier` reads `key` when a borrowed credential serves the request, and
`anonymous` only once the pool has nothing `serving` left.

Quota checks and reservations happen in one synchronous step, so a concurrent
burst cannot race past the limit, and reservations are ticketed so a request
that fails or is rejected gives its slot back.

## Upstream credentials and their states

Upstream Kilo credentials (from `KILO_KEYS` or `~/.kilo-gateway/keys.json`) form
a round-robin pool. Every credential carries one of four states, and a rejection
moves it to the right one instead of one flat cooldown:

| State | Cause | Recovers |
|---|---|---|
| `serving` | — | eligible now |
| `cooling` | A rate limit, a `5xx`, or a non-credential `403` | 60 s/`Retry-After`; 30 s `5xx`; 24 h policy |
| `exhausted` | A period cap — `402`, a quota/billing/per-period `429`, or a long reset | at reset, ≥ 1 h |
| `dead` | `401`, or a `403` whose body names the credential | never; remove it and add a new one |

A `403` is split the same way: a body naming the credential (`invalid_api_key`,
`authentication_error`, `invalid key`, `revoked`) is terminal `dead`, but a bare
`403` or one about region, country, permission or WAF is `policy_block` — a
24 h `cooling`, because the key may be healthy behind a different egress.

A `429` is split by body and headers: mention of quota, billing or credit,
per-period wording (`free-models-per-day`, `per-month`, `daily limit`) — or a
`Retry-After` of at least an hour, or `x-ratelimit-remaining: 0` with a reset of
at least an hour — means the period cap, anything else means a short throttle.
A `400`, `404`, `413` or `422` never penalises a credential.

Short `cooling` cooldowns (`rate_limited`, `upstream_error`) carry a
deterministic ±10 % jitter so throttled credentials do not all return at the
same instant; `exhausted` and the 24 h `policy_block` use the authoritative
reset, unjittered. Repeated failures of the same kind double the cooldown,
capped at 8×. State is persisted under a digest of the credential, so a restart
preserves a future reset and `dead` stays dead.

When every credential is benched the response says when to come back:

```http
x-gateway-pool: exhausted
retry-after: 47
```

## Model catalog

`GET /v1/models` lists one row per model (aliases, dated snapshots and friendly
names collapse into a single entry) with the fields a picker needs:
`context_length`, `max_completion_tokens`, `architecture`, `capabilities`,
`supported_parameters` and string-valued `pricing`.

- `GET /v1/models/{id}` returns one row, or `404` with
  `{"error":{"code":"model_not_found"}}`. Exact ids, canonical ids and friendly
  names all resolve.
- Anthropic-shaped callers — anything sending `anthropic-version` or a bare
  `x-api-key`, or passing `?format=anthropic` — get Anthropic's list envelope
  (`data`, `has_more`, `first_id`, `last_id`, `created_at`), with the extended
  fields riding along.
- The list carries an `ETag` and honours `If-None-Match` with `304`; the tag is
  keyed by shape, so an Anthropic tag never satisfies an OpenAI request.
- An upstream failure or an empty catalog still serves the list as `200` with
  `[]` and logs `E_EMPTY_CATALOG` — never a `5xx` that makes every model look gone.
- `max_tokens` / `max_completion_tokens` above the model's declared output limit
  is clamped before forwarding on `/v1/chat/completions`, `/v1/responses` and
  `/v1/completions`, never rejected. `/v1/messages` is a faithful passthrough
  (its `max_tokens` is never rewritten), and `/v1/embeddings` and
  `/v1/messages/count_tokens` bodies are never rewritten either.

## Egress

Set `EGRESS_PROXIES` to one or more HTTP CONNECT proxies (such as
[warp-minimal](https://github.com/therealfreddied/warp-minimal)) and traffic
rotates across them. A `429`, `403` or proxy-side `5xx` on one exit is retried
on the next **before a byte reaches the client**.

| Traffic | Egress |
|---|---|
| Anonymous | WARP pool always (`ANON_EGRESS=direct` opts out) |
| Key, unpinned | `AUTH_EGRESS` (`auto` and `direct` both go direct; `warp` opts in) |
| Key, pinned | `direct` or `warp`, per key |

Every request walks a three-tier ladder. Tier A spends a key budget of
`max(2, pooled credentials + 2)` attempts — one slot per credential plus room
to retry, with no fixed ceiling — and the whole ladder runs under a global
ceiling of `keyBudget + 5` attempts:

| Tier | Attempt | Used when |
|---|---|---|
| A | A real credential, direct by default | A caller key, a key's pinned credential, or a pooled key |
| B | Anonymous, one proxy lane per attempt (at most 3) | No pooled credential can serve |
| C | One anonymous direct attempt | No usable key; `ANON_EGRESS=direct`, no proxies, or every lane refused |

Tier B has its own budget of `min(proxies, 3)` lanes, independent of the key
budget, so an empty pool never strands a third proxy. A `4xx` the caller caused
(`400`, `404`, `413`, `422`) ends the ladder immediately — rotating cannot help
and would burn another credential. When the budget runs out the last upstream
response is returned verbatim; a `429` is never invented.

When every exit is unreachable the gateway retries the request directly rather
than failing it, and says so:

```http
x-gateway-egress: direct
x-gateway-egress-retries: 2
```

The ladder reports what it did:

| Header | Meaning |
|---|---|
| `x-gateway-attempts` | Attempts made, present only when more than one |
| `x-gateway-keys-tried` | Distinct credentials tried, present only when more than one |
| `x-gateway-pool` | `exhausted` when no pooled credential could serve |
| `retry-after` | Seconds until the earliest benched credential recovers |

> **Bun only.** Node's `fetch` has no `proxy` option and silently ignores one,
> so under Node the pool is disabled and `/health` reports
> `"proxy_supported": false`. Rotation needs Bun.

## Configuration

Every value has a safe default. `.env` is loaded automatically.

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8080` | Listen port |
| `HOST` | `127.0.0.1` | Bind address |
| `ADMIN_TOKEN` | *(empty)* | Closes the dashboard; the only thing that does |
| `REQUIRE_KEY` | `0` | Require a key on `/v1` |
| `DATA_DIR` | `./data` | SQLite location |
| `RETENTION_DAYS` | `30` | Request-log retention |
| `KILO_UPSTREAM` | `https://api.kilo.ai/api/gateway` | Upstream base |
| `EGRESS_PROXIES` | *(empty)* | Comma-separated CONNECT proxies |
| `ANON_EGRESS` | `warp` | `warp` or `direct` |
| `AUTH_EGRESS` | `auto` | `auto`, `warp` or `direct` |
| `KILO_KEYS` | *(empty)* | Comma-separated upstream credentials |
| `CATALOG_TTL_MS` | `300000` | Free-model refresh interval |
| `MAX_BODY_BYTES` | `33554432` | Request body cap |
| `UPSTREAM_TIMEOUT_MS` | `900000` | Upstream fetch timeout |
| `ACCESS_LOG` | `0` | Per-request stdout logging |
| `CORS_ORIGIN` | `*` | `Access-Control-Allow-Origin` |
| `RESPONSE_CACHE` | `1` | Exact-response cache; wired in both entries |
| `MODEL_META` | *(empty)* | JSON overrides for catalog rows, read directly by `src/catalog.ts` |
| `DASHBOARD` | *(unset)* | `0` disables the dashboard UI; `?dash=1` overrides once |

`MODEL_META` takes a JSON object keyed by model id (or canonical id), applied
after the upstream catalog:

```sh
MODEL_META='{"kilo-auto/free":{"context_length":256000,"max_completion_tokens":8000,
"capabilities":{"tools":true,"vision":false,"reasoning":true}}}'
```

Invalid JSON is warned once and ignored.

Upstream credentials live in `~/.kilo-gateway/keys.json` (mode `600`), written
atomically, and are also editable from **Settings → Upstream accounts**.

## How it works

```
src/core.ts      Web-standard handle(request, env) — routing, models document, CORS
src/server.ts    node:http entry — runs on Bun AND Node
src/main.ts      Bun entry (idleTimeout, maxRequestBodySize)
src/proxy.ts     wire-transparent forwarding, tier ladder, quotas, usage accounting
src/accounts.ts  device-flow auth, sessions, tokens
src/keypool.ts   four-state credential pool (serving/cooling/exhausted/dead)
src/catalog.ts   free-model catalog: full /v1/models rows, canonical ids, clamping
src/egress.ts    lane affinity, exit rotation, failure decay, direct fallback
src/db.ts        SQLite store; migrations run on boot
cfwork/          pass-through Cloudflare Worker
```

The core is runtime-neutral, so the same code backs the Bun entry, the Node
entry, the Worker, and the tests.

> `src/core.ts` has one exception to "no runtime APIs": it reads
> `process.env.DASHBOARD` directly to allow a UI kill switch. `src/catalog.ts`
> does the same for `MODEL_META`. Those two are the only direct reads; every
> other setting comes through `src/config.ts`.

### Run it your way

```bash
bun src/server.ts                    # Bun (recommended)
node src/server.ts                   # Node 22+
bun build --compile src/server.ts --outfile kilo-gateway   # single binary
cd cfwork && npx wrangler deploy     # Cloudflare Worker (passthrough only)
```

### Develop

```bash
bun test              # 227 tests, no network required
bun run typecheck     # requires `bun install` first
```

## Health

```bash
curl http://127.0.0.1:8080/health
```

```json
{
  "ok": true,
  "version": "1.0.0",
  "uptime_s": 3600,
  "mode": "configured",
  "keys_configured": 3,
  "anonymous": "warp",
  "egress": { "enabled": true, "proxy_supported": true, "proxies": ["…"] }
}
```

`/readyz` reports database and catalog readiness separately, so a load balancer
can distinguish "process up" from "can serve traffic".

## Notes and limits

- **The dashboard is open by default.** Set `ADMIN_TOKEN` before exposing the
  port to anything but localhost.
- **WARP rotation is Bun-only** (see above).
- **`anthropic/claude-sonnet-4.5` and other paid models** need a real Kilo key
  with entitlement; free models never do.
- **Single process.** SQLite is assumed to be owned by one gateway instance.

## License

MIT

<div align="center"><sub>Not affiliated with Kilo. Built for people who want their tools to keep working.</sub></div>
