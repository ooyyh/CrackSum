// Web-standard core: one `handle(request, env) -> Response`, like mistral-vibe's
// `src/core.js`. The only Node import is `node:crypto`, used for the models
// ETag (already a dependency of the request path via `proxy.ts`), so the same
// code backs the Bun entry, the Node entry and the tests.
//
// `env` is a plain record of configuration plus two optional hooks:
//   env.UI_HTML      the dashboard shell (both servers read it from disk)
//   env.SAVE_KEYS    (unused today; kept so the shape matches the template)

import { createHash } from "node:crypto";
import type { Config } from "./config.ts";
import { VERSION } from "./config.ts";
import type { Store } from "./db.ts";
import { clampMaxTokens } from "./catalog.ts";
import type { Catalog, CatalogModel } from "./catalog.ts";
import type { Egress } from "./egress.ts";
import type { UpstreamPool } from "./keypool.ts";
import { canAdminister } from "./accounts.ts";
import { authenticate, releaseQuotaFor } from "./security.ts";
import { PROXY_PATHS, handleProxy } from "./proxy.ts";
import { handleApi } from "./api.ts";
import { handleAuth } from "./authapi.ts";
import type { ResponseCache } from "./responsecache.ts";

export interface CoreEnv {
  cfg: Config;
  store: Store;
  catalog: Catalog;
  startedAt: number;
  egress: Egress;
  /** Upstream Kilo credentials borrowed for anonymous traffic. */
  pool: UpstreamPool;
  fetchImpl: typeof fetch;
  ui: string;
  /** Exact-response cache; absent in the Workers pass-through variant. */
  cache?: ResponseCache;
}

const FAVICON = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#121216"/><path d="M9 9v14M23 9v14M9 16h14" stroke="#ffdc03" stroke-width="2.5" stroke-linecap="round"/></svg>`;

const SECURITY_HEADERS: Record<string, string> = {
  "x-content-type-options": "nosniff",
  "referrer-policy": "no-referrer",
  "content-security-policy":
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
};

function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...headers },
  });
}

function corsHeaders(cfg: Config): Record<string, string> {
  return {
    "access-control-allow-origin": cfg.corsOrigin,
    "access-control-allow-methods": "GET, POST, PATCH, DELETE, OPTIONS",
    "access-control-allow-headers":
      "Authorization, Content-Type, X-Api-Key, Anthropic-Version, Anthropic-Beta, X-Admin-Token, X-Gateway-Source",
    "access-control-expose-headers":
      "x-request-id, x-gateway-upstream-status, x-gateway-egress, x-gateway-egress-retries, x-gateway-tier, x-gateway-degraded, x-ratelimit-limit, x-ratelimit-remaining, x-ratelimit-reset, retry-after",
    "access-control-max-age": "86400",
  };
}

function withHeaders(res: Response, headers: Record<string, string>): Response {
  const merged = new Headers(res.headers);
  for (const [name, value] of Object.entries(headers)) {
    if (!merged.has(name)) merged.set(name, value);
  }
  return new Response(res.body, { status: res.status, statusText: res.statusText, headers: merged });
}

function html(body: string): Response {
  return new Response(body, {
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-cache",
      ...SECURITY_HEADERS,
    },
  });
}

/**
 * POST paths whose body may declare an output-token ceiling, on the
 * OpenAI-compatible wire only.
 *
 * `/v1/messages` is deliberately absent: the Anthropic surface is a faithful
 * passthrough (body, `anthropic-version`, `anthropic-beta`, `x-api-key` cross
 * untouched), and Anthropic clients size `max_tokens` deliberately. Clamping
 * there would silently mutate a request the gateway promised not to rewrite.
 * Do not re-add it. `/v1/messages/count_tokens` and `/v1/embeddings` carry no
 * output budget and are excluded for the same reason.
 */
const CLAMP_PATHS: Record<string, true> = {
  "/v1/chat/completions": true,
  "/v1/responses": true,
  "/v1/completions": true,
};

const MODELS_CACHE_CONTROL = "public, max-age=60";

/**
 * Anthropic-shaped callers ask for the catalog with `anthropic-version`
 * (every SDK sends it), with an `x-api-key` credential and no Bearer header, or
 * explicitly with `?format=anthropic`.
 */
function wantsAnthropicModels(req: Request, url: URL): boolean {
  if ((url.searchParams.get("format") ?? "").toLowerCase() === "anthropic") return true;
  if (req.headers.get("anthropic-version") !== null) return true;
  return req.headers.get("x-api-key") !== null && req.headers.get("authorization") === null;
}

function isoCreated(created: number): string {
  const seconds = Number.isFinite(created) && created > 0 ? created : 0;
  return new Date(seconds * 1000).toISOString();
}

/**
 * One Anthropic catalog entry. Anthropic SDKs read `type`, `id`,
 * `display_name` and `created_at` and ignore the rest, so the OpenAI row's
 * extended fields ride along — the only way an Anthropic consumer learns the
 * context window (`models-endpoint.md` §2.2).
 */
function anthropicModelRow(model: CatalogModel): Record<string, unknown> {
  const { object: _object, created, id, display_name, ...rest } = model;
  return {
    type: "model",
    id,
    display_name,
    created_at: isoCreated(created),
    ...rest,
  };
}

/** Weak-safe `If-None-Match` match: comma lists, `*`, and `W/` prefixes. */
function etagMatches(header: string | null, etag: string): boolean {
  if (!header) return false;
  const wanted = etag.replace(/^W\//, "");
  return header.split(",").some((part) => {
    const candidate = part.trim();
    return candidate === "*" || candidate.replace(/^W\//, "") === wanted;
  });
}

/**
 * A JSON response with a shape-keyed ETag over the serialized `data` array, so
 * a refresh that only moves `fetched_at` does not churn the tag and an
 * Anthropic tag can never satisfy an OpenAI request.
 */
function modelsResponse(
  req: Request,
  shape: "openai" | "anthropic",
  data: unknown[],
  body: unknown,
): Response {
  const tag = `"${createHash("sha256").update(shape).update("\n").update(JSON.stringify(data)).digest("hex")}"`;
  const headers = { etag: tag, "cache-control": MODELS_CACHE_CONTROL };
  if (etagMatches(req.headers.get("if-none-match"), tag)) {
    return new Response(null, { status: 304, headers });
  }
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json; charset=utf-8", ...headers },
  });
}

function modelNotFound(id: string): Response {
  return json(
    {
      error: {
        type: "not_found_error",
        code: "model_not_found",
        message: `The model '${id}' does not exist or is not available.`,
      },
    },
    404,
  );
}

/**
 * Rewrites `max_tokens`/`max_completion_tokens` down to the model's declared
 * ceiling (`models-endpoint.md` §5) before the body reaches the proxy. Returns
 * the original request when nothing needs rewriting, when the body cannot be
 * read, or when it is over the proxy's cap — that last case stays with
 * `handleProxy`, which rejects it with a 413 without buffering it.
 */
async function clampRequest(
  req: Request,
  models: CatalogModel[],
  maxBodyBytes: number,
): Promise<Request> {
  if (!req.body) return req;
  const declared = Number(req.headers.get("content-length") || 0);
  if (declared > maxBodyBytes) return req;

  const chunks: Uint8Array[] = [];
  let total = 0;
  const reader = req.clone().body!.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBodyBytes) {
        await reader.cancel().catch(() => {});
        return req;
      }
      chunks.push(value);
    }
  } catch {
    return req;
  }

  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  const text = new TextDecoder().decode(bytes);
  const result = clampMaxTokens(models, text);
  if (!result || !result.clamped) return req;

  let before: Record<string, unknown> = {};
  try {
    before = JSON.parse(text) as Record<string, unknown>;
  } catch {
    // Unreachable: clampMaxTokens only reports `clamped` for parseable JSON.
  }
  const key = before.max_completion_tokens !== undefined ? "max_completion_tokens" : "max_tokens";
  const effective = (JSON.parse(result.text) as Record<string, unknown>)[key];
  console.warn(
    `W_MAX_TOKENS_CLAMPED model=${result.model?.id ?? String(before.model ?? "unknown")} requested=${String(before[key])} effective=${String(effective)}`,
  );

  const headers = new Headers(req.headers);
  headers.set("content-length", String(new TextEncoder().encode(result.text).byteLength));
  return new Request(req.url, { method: req.method, headers, body: result.text, signal: req.signal });
}

/**
 * The whole HTTP surface. `?dash=0` disables the dashboard for one visit, and
 * `DASHBOARD=0` for every visit — the same escape hatch mistral-vibe documents,
 * because the UI is convenience and never a dependency of the API.
 */
export async function handle(req: Request, env: CoreEnv): Promise<Response> {
  const url = new URL(req.url);
  const path = url.pathname;
  const { cfg, store, catalog } = env;
  const cors = corsHeaders(cfg);
  const startedAt = env.startedAt;

  if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });

  const proxyDeps = { cfg, store, fetchImpl: env.fetchImpl, cors, egress: env.egress, pool: env.pool, cache: env.cache };
  const apiDeps = { cfg, store, catalog, startedAt, egress: env.egress, pool: env.pool, cache: env.cache };

  // ---- landing / dashboard ---------------------------------------------------

  const dashQuery = url.searchParams.get("dash");
  const dashboardOff =
    dashQuery === "0" || (dashQuery !== "1" && String(process.env.DASHBOARD ?? "").toLowerCase() === "0");

  if ((path === "/" || path === "/index.html") && req.method === "GET") {
    if (dashboardOff) {
      return json(
        {
          ok: true,
          dashboard: "off",
          hint: "add ?dash=1 for one view, or unset DASHBOARD=0 to enable it",
          api: ["/v1/chat/completions", "/v1/messages", "/v1/models", "/health", "/api/state"],
        },
        200,
        cors,
      );
    }
    return html(env.ui);
  }

  // Device verification page: same shell, booted into the approval pane from
  // ?user_code=, matching the CLI's verification_uri.
  if (path === "/device" && req.method === "GET") return html(env.ui);

  if (path === "/favicon.svg" && req.method === "GET") {
    return new Response(FAVICON, {
      headers: { "content-type": "image/svg+xml", "cache-control": "public, max-age=86400" },
    });
  }

  // ---- health ----------------------------------------------------------------

  if ((path === "/health" || path === "/healthz") && req.method === "GET") {
    return json(
      {
        ok: true,
        service: "kilo-gateway",
        version: VERSION,
        uptime_s: Math.round((Date.now() - startedAt) / 1000),
        mode: store.countKeys() > 0 ? "configured" : "anonymous",
        keys_configured: store.countKeys(),
        anonymous: cfg.anonEgress,
        egress: env.egress.status(),
        upstream: cfg.upstream,
      },
      200,
      cors,
    );
  }

  if (path === "/readyz" && req.method === "GET") {
    let database = true;
    try {
      store.db.query("SELECT 1").get();
    } catch {
      database = false;
    }
    const ready = database && catalog.loaded;
    return json({ ok: ready, database, catalog: catalog.status() }, ready ? 200 : 503, cors);
  }

  // ---- auth ------------------------------------------------------------------

  if (path === "/api/auth-status" && req.method === "GET") {
    return json({
      admin_required: cfg.adminToken !== "",
      key_required: cfg.requireKey,
      version: VERSION,
      account_auth: true,
    });
  }

  if (path.startsWith("/api/auth/")) {
    const handled = await handleAuth(req, url, { cfg, store });
    if (handled) return handled;
  }

  // ---- dashboard API ---------------------------------------------------------

  // one-api-compatible billing views: admin-gated like the rest of the
  // dashboard API, since they expose aggregate usage.
  if (path === "/dashboard/billing/subscription" || path === "/dashboard/billing/usage") {
    if (!canAdminister(req, url, cfg, store)) {
      return json({ error: { message: "Admin token required.", type: "authentication_error", code: "unauthorized" } }, 401, cors);
    }
    return handleApi(req, url, apiDeps);
  }
  if (path.startsWith("/api/")) {
    // Anonymous by default; only ADMIN_TOKEN closes the dashboard.
    if (!canAdminister(req, url, cfg, store)) {
      return json(
        { error: { message: "Admin token required.", type: "authentication_error", code: "unauthorized" } },
        401,
        { "www-authenticate": 'Bearer realm="kilo-gateway"' },
      );
    }
    // The dashboard playground rides the admin session, so it works even when
    // client gateway keys are mandatory.
    if (path === "/api/play/chat/completions" && req.method === "POST") {
      const auth = { mode: "admin" as const, key: null, upstreamKey: null };
      return handleProxy(req, url, "/v1/chat/completions", auth, proxyDeps);
    }
    return handleApi(req, url, apiDeps);
  }

  // ---- model API -------------------------------------------------------------

  if (path.startsWith("/v1/")) {
    if (path === "/v1/models" && req.method === "GET") {
      const outcome = authenticate(req, url, cfg, store, env.pool);
      if (!outcome.ok) return json(outcome.body, outcome.status, outcome.headers);
      // A model listing is metadata, never billable work: the slot reserved
      // while authenticating is returned on every exit path. `finally` covers
      // the throw, the empty catalog and the shaped responses alike.
      try {
        await catalog.load(url.searchParams.get("refresh") === "1");
      } catch {
        // A dead upstream is not an outage of the gateway: the empty list is
        // served with 200 and logged as E_EMPTY_CATALOG below
        // (models-endpoint.md §11). A 500 or 502 makes clients treat every
        // model as gone.
      } finally {
        releaseQuotaFor(outcome, store);
      }

      const models = catalog.current();
      const status = catalog.status();
      if (models.length === 0) console.warn("E_EMPTY_CATALOG catalog has no models");

      if (wantsAnthropicModels(req, url)) {
        const data = models.map(anthropicModelRow);
        return modelsResponse(req, "anthropic", data, {
          data,
          has_more: false,
          first_id: models[0]?.id ?? null,
          last_id: models.at(-1)?.id ?? null,
        });
      }

      return modelsResponse(req, "openai", models, {
        object: "list",
        data: models,
        free_count: models.length,
        kilo_total_models: status.total,
        fetched_at: status.fetched_at,
      });
    }

    // One model by id. `catalog.get` accepts an exact id, a canonical id and a
    // friendly name, so a picker that copies `display_name` still resolves.
    if (path.startsWith("/v1/models/") && req.method === "GET") {
      const outcome = authenticate(req, url, cfg, store, env.pool);
      if (!outcome.ok) return json(outcome.body, outcome.status, outcome.headers);
      try {
        const rawId = path.slice("/v1/models/".length);
        let id: string;
        try {
          id = decodeURIComponent(rawId);
        } catch {
          // Malformed percent escapes are a lookup miss, never a 500.
          id = rawId;
        }
        if (!catalog.loaded) {
          try {
            await catalog.load();
          } catch {
            // Resolution falls through to a 404 for a genuinely empty catalog.
          }
        }
        const model = catalog.get(id);
        if (!model) return modelNotFound(id);
        return new Response(JSON.stringify(model), {
          status: 200,
          headers: {
            "content-type": "application/json; charset=utf-8",
            "cache-control": MODELS_CACHE_CONTROL,
          },
        });
      } finally {
        releaseQuotaFor(outcome, store);
      }
    }

    if (req.method === "POST" && PROXY_PATHS[path]) {
      const outcome = authenticate(req, url, cfg, store, env.pool);
      if (!outcome.ok) return json(outcome.body, outcome.status, outcome.headers);
      try {
        // Clamp before the body is handed over: the proxy forwards bytes
        // untouched, and a too-large `max_tokens` is a silent clamp, not a 400
        // (models-endpoint.md §5). Embeddings and count_tokens carry no output
        // budget and are never rewritten.
        const body = CLAMP_PATHS[path]
          ? await clampRequest(req, catalog.current(), cfg.maxBodyBytes)
          : req;
        return await handleProxy(body, url, path, outcome.auth, proxyDeps);
      } catch (err) {
        // A throw here bypasses `handleProxy`'s own record()/release paths, so
        // the quota slot must be returned explicitly or the key degrades
        // permanently. `releaseQuota` is idempotent per reservation.
        releaseQuotaFor(outcome, store);
        throw err;
      }
    }

    return json(
      {
        error: {
          type: "not_found",
          message: `Unsupported ${req.method} ${path}. Use GET /v1/models or POST /v1/chat/completions, /v1/messages, /v1/responses.`,
        },
      },
      404,
    );
  }

  return json({ error: { type: "not_found", message: `No route for ${req.method} ${path}.` } }, 404);
}

/** The `fetch` handler: CORS, error mapping, and optional access logging. */
export function createHandler(env: CoreEnv): (req: Request) => Promise<Response> {
  const cors = corsHeaders(env.cfg);
  return async function fetchHandler(req: Request): Promise<Response> {
    const url = new URL(req.url);
    const started = performance.now();
    let res: Response;
    try {
      res = await handle(req, env);
    } catch (err) {
      const message = err instanceof Error ? (err.stack ?? err.message) : String(err);
      console.error(`[kilo-gateway] ${req.method} ${url.pathname} failed: ${message}`);
      res = json(
        {
          error: {
            type: "gateway_error",
            message: `Gateway internal error: ${err instanceof Error ? err.message : String(err)}`,
          },
        },
        500,
      );
    }

    const isApiSurface = url.pathname.startsWith("/v1/") || url.pathname.startsWith("/api/");
    if (isApiSurface) res = withHeaders(res, cors);

    if (env.cfg.accessLog) {
      const elapsed = (performance.now() - started).toFixed(1);
      console.log(`${req.method} ${url.pathname} ${res.status} ${elapsed}ms`);
    }
    return res;
  };
}
