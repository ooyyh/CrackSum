# kilo-gateway

Kilo Gateway's free models behind one OpenAI/Anthropic-compatible endpoint — managed `kg_` keys,
per-key quotas that degrade to an anonymous tier instead of failing, request analytics, rotating
egress, an exact-response cache, and a single-file dashboard. One process + SQLite; no runtime npm
dependencies; the same Web-standard core backs Bun, Node and a Cloudflare Worker.

## Start here

Read `.agents/state.md`, then `.agents/memory.md`, before substantive work. `.agents/` is gitignored
local context. After a large verified change, run the **sync** skill.

## Normative references

Behaviour is defined by two installed skills; the code follows them, and a divergence is a bug to
either fix or record in `.agents/memory.md`:

- `~/.omp/agent/skills/llm-gateway-standard/` — `references/pool.md` (credential lifecycle, failure
  classification, selection, cooldowns) and `references/models-endpoint.md` (`/v1/models` row
  contract, Anthropic shape, ETag, `max_tokens` clamping on the OpenAI wire).
- `~/.omp/agent/skills/proxy-pool-rotation/` — proxy pooling, lane affinity and egress rotation.

## Commands

```sh
bun src/server.ts                                 # Bun or Node entry (npm start)
node src/server.ts                                # explicit Node 22+
bun src/main.ts                                   # Bun-only: idleTimeout + body cap
bun src/authflow.ts http://127.0.0.1:8080 --out ./credentials.json   # device sign-in
bun test                                          # full suite, no network
bun node_modules/typescript/bin/tsc --noEmit      # typecheck (a global tsc shim breaks on Termux)
bun build --compile src/server.ts --outfile dist/kilo-gateway
cd cfwork && npx wrangler deploy                  # Cloudflare Worker, pass-through
```

## Layout

| Path | Role |
|---|---|
| `src/main.ts` | Bun entry (`Bun.serve`): `idleTimeout`, `maxRequestBodySize` |
| `src/server.ts` | `node:http` entry — Bun and Node; retention + shutdown |
| `src/app.ts` | `createApp()` / `coreEnv()` shim; loads `ui.html` |
| `src/core.ts` | `handle()` — every route, CORS, error mapping, dashboard shell |
| `src/proxy.ts` | `/v1/*` passthrough, body cap, cache, egress, usage → one `requests` row |
| `src/security.ts` | `kg_` keys, `authenticate()`, quota degrade, `releaseQuotaFor()` |
| `src/accounts.ts` | RFC 8628 device flow, bearer tokens, `kg_session`, `canAdminister()` |
| `src/authapi.ts` | `/api/auth/*` |
| `src/authflow.ts` | terminal device-flow CLI |
| `src/api.ts` | `/api/*` dashboard JSON, `/api/state`, billing views, CSV export |
| `src/db.ts` | `Store`: schema, migrations, keys, requests, quotas, users |
| `src/sqlite.ts` | `node:sqlite` adapter (works on Bun too) |
| `src/catalog.ts` | TTL free-model catalog; full `/v1/models` rows, canonical ids, `clampMaxTokens()` |
| `src/egress.ts` | CONNECT proxy lanes, failure decay, direct fallback |
| `src/keypool.ts` | four-state credential pool (`serving`/`cooling`/`exhausted`/`dead`) |
| `src/responsecache.ts` | canonical-hash exact-response cache (memory + disk) |
| `src/usage.ts` | JSON/SSE usage parsing, model and error extraction |
| `src/shared.ts`, `src/json.ts` | `startOfUtcDay()`, `isRecord()` |
| `src/ui.html` | single-file dashboard |
| `cfwork/` | pass-through Worker (`nodejs_compat`, no SQLite or dashboard) |
| `test/` | `bun test` suites + fake upstream on an ephemeral port |

## Conventions

- ESM with explicit `.ts` import suffixes; `verbatimModuleSyntax` — use `import type`.
- Every config value has a default; the gateway must run with no environment at all. `MODEL_META`
  (`src/catalog.ts`) and `DASHBOARD` (`src/core.ts`) are read straight from `process.env`; do not
  add a third such read — put new settings in `src/config.ts`.
- `createApp()` / `coreEnv()` stay dependency-injected (`fetchImpl`, `ui`, `startedAt`, `egress`,
  `pool`, `cache`) so tests need no network or real database.
- The admin token and `kg_` secrets never go upstream; only a SHA-256 of a `kg_` key is stored. Real
  Kilo keys (`sk-`/`pk-`) pass through untouched. `?token=` is stripped before forwarding.
- **Pool-state invariant.** `classifyFailure()` decides state, never the HTTP status alone: a `429`
  naming quota/billing/credit or per-period wording (`free-models-per-day`, `per-month`,
  `daily limit`), or with `Retry-After` ≥ 1 h, or with `x-ratelimit-remaining: 0` and a reset ≥ 1 h,
  is `cap_exhausted` (`exhausted`); any other `429` is `rate_limited` (`cooling`); `401` is `dead`
  and terminal forever; a `403` is `dead` only when its body names the credential
  (`invalid_api_key`, `authentication_error`, `invalid key`, `revoked`), otherwise it is
  `policy_block` — a 24 h `cooling`, since a region/WAF/IP refusal is not the key's fault; `5xx` is
  `cooling`; `400`/`404`/`413`/`422` never penalises a credential. `dead` is never retried, never
  resurrected by a later success, and survives a restart. State persists under `keyId` (a digest),
  never the raw credential. Short `cooling` cooldowns carry deterministic ±10 % jitter;
  `exhausted` resets and the 24 h `policy_block` do not.
- **Routing invariant.** Tier A spends a key budget of `max(2, pool.size + 2)` attempts — no
  fixed ceiling — under a global ceiling of `keyBudget + 5` across every tier; tier B gives the
  proxy lanes their own budget of `min(proxies, 3)`. Tiers B and C both require `noUsableKey`
  (the pool has zero `serving` credentials), so a half-tried pool finishes tier A rather than
  escaping to an anonymous attempt. A degraded `kg_` key borrows a `serving` pooled credential
  before it falls to the anonymous tier. A `4xx` the caller caused ends the ladder immediately.
  An upstream `429` is returned only when no usable credential exists, and then with
  `x-gateway-pool: exhausted` + `retry-after`; never synthesise an error when a real upstream
  response exists — return it verbatim.
- **Models-contract invariant.** One row per canonical model (dedupe by `canonicalId`), one
  `GET /v1/models/{id}` with a `model_not_found` 404, the Anthropic envelope for Anthropic-shaped
  callers, a shape-keyed ETag with `If-None-Match` 304, `200 []` (never `5xx`) on an empty catalog,
  and `max_tokens` clamped down only — never up, never on `/v1/embeddings` or
  `/v1/messages/count_tokens`. `CLAMP_PATHS` is `/v1/chat/completions`, `/v1/responses` and
  `/v1/completions`: `/v1/messages` is a faithful Anthropic passthrough whose `max_tokens` is
  never rewritten.
- Runtime state (`data/`, `logs/`, `.env`, `.agents/`) is gitignored — keep it that way.
- `RESPONSE_CACHE` is wired in both entries (`src/main.ts` via `createApp()`/`coreEnv()`,
  `src/server.ts` by building `CoreEnv` directly); `test/cache.test.ts` pins the behaviour on the
  shared `coreEnv()` path (hit, and `RESPONSE_CACHE=0` off).
- `bun test` runs 227 tests (measured 2026-12-06); update `.agents/memory.md` if that changes.
