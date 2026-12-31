// Transparent proxy for Kilo Gateway's wire protocols.
//
// Requests are forwarded untouched (including SSE) so the gateway is wire-
// transparent; the only local work is credential handling, usage accounting
// and one row per request for the dashboard.

import { randomUUID } from "node:crypto";
import type { Config } from "./config.ts";
import type { RequestRecord, Store } from "./db.ts";
import type { Egress, EgressMode } from "./egress.ts";
import { classifyFailure, type UpstreamPool } from "./keypool.ts";
import type { AuthContext } from "./security.ts";
import { looksLikeKiloKey } from "./security.ts";
import { UsageScanner, emptyUsage, extractError, extractModel, usageFromPayload } from "./usage.ts";
import { cacheKey, type ResponseCache } from "./responsecache.ts";

export const PROXY_PATHS: Record<string, true> = {
  "/v1/chat/completions": true,
  "/v1/messages": true,
  "/v1/messages/count_tokens": true,
  "/v1/responses": true,
  "/v1/completions": true,
  "/v1/embeddings": true,
};

export interface ProxyDeps {
  cfg: Config;
  store: Store;
  fetchImpl: typeof fetch;
  cors: Record<string, string>;
  egress?: Egress;
  /** Upstream credential pool; informed when a pooled key is rejected. */
  pool?: UpstreamPool;
  /** Exact-response cache; nil disables it (every request is a miss). */
  cache?: ResponseCache;
}

function jsonResponse(body: unknown, status: number, headers: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...headers },
  });
}

function clientAddress(req: Request): string {
  const forwarded = req.headers.get("x-forwarded-for");
  const real = req.headers.get("x-real-ip");
  const value = forwarded?.split(",")[0]?.trim() || real?.trim() || "";
  return value.slice(0, 100);
}

function requestSource(req: Request): string {
  const value = (req.headers.get("x-gateway-source") || "").trim().toLowerCase();
  return value === "dashboard" ? "dashboard" : "api";
}

/**
 * Wire-faithful upstream headers.
 *
 * Kilo's gateway serves Anthropic's `/v1/messages` natively, so an Anthropic
 * client's headers must survive unchanged: `anthropic-version`, `anthropic-beta`,
 * and the `x-api-key` credential style. Rewriting `x-api-key` into
 * `Authorization: Bearer` would be an unverifiable transformation of a working
 * request, so the client's own auth header is forwarded *as sent* and a Bearer
 * form is added alongside it when a credential is known.
 */
/**
 * The query string to forward upstream.
 *
 * `?token=` is one of the ways a client may authenticate (see
 * `presentedToken`). It must not cross the egress boundary: forwarding it would
 * write the caller's credential into the upstream's access logs. Every other
 * parameter is passed through untouched, because some upstreams key behavior
 * off them.
 */
function forwardSearch(url: URL): string {
  if (!url.searchParams.has("token")) return url.search;
  const forwarded = new URLSearchParams(url.searchParams);
  forwarded.delete("token");
  const search = forwarded.toString();
  return search === "" ? "" : `?${search}`;
}

/**
 * Buffers a request body, giving up as soon as it exceeds `limit`.
 * Returns `null` when the body was too large.
 */
async function readCapped(req: Request, limit: number): Promise<ArrayBuffer | null> {
  if (!req.body) return new ArrayBuffer(0);
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      total += value.byteLength;
      if (total > limit) {
        await reader.cancel("body too large").catch(() => {});
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock?.();
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out.buffer;
}

function upstreamHeaders(req: Request, auth: AuthContext): Headers {
  const headers = new Headers();
  headers.set("content-type", req.headers.get("content-type") || "application/json");
  const accept = req.headers.get("accept");
  if (accept) headers.set("accept", accept);

  // Anthropic protocol headers ride through untouched.
  for (const name of ["anthropic-version", "anthropic-beta"]) {
    const value = req.headers.get(name);
    if (value) headers.set(name, value);
  }

  // The credential to present upstream, in whichever forms the caller may use.
  const bearer = auth.upstreamKey ?? "";
  const xApiKey = req.headers.get("x-api-key") ?? "";
  // `x-api-key` is forwarded only when it *is* an upstream credential: either
  // the gateway resolved one, or the caller sent a real Kilo key. A `kg_`
  // gateway secret must never cross the egress boundary (see the invariant in
  // `.agents/memory.md`), so it is neither forwarded nor mirrored into Bearer.
  const forwardable = bearer !== "" || looksLikeKiloKey(xApiKey);

  if (xApiKey && forwardable) {
    // Anthropic clients put the key in x-api-key; keep it exactly where it was.
    headers.set("x-api-key", bearer && !looksLikeKiloKey(xApiKey) ? bearer : xApiKey);
  }
  if (bearer) {
    headers.set("authorization", `Bearer ${bearer}`);
  } else if (xApiKey && looksLikeKiloKey(xApiKey)) {
    // Client presented only the Anthropic style; mirror it into Bearer too, so
    // the request works whether the gateway reads either header.
    headers.set("authorization", `Bearer ${xApiKey}`);
  } else if (auth.mode === "open") {
    const raw = req.headers.get("authorization");
    if (raw && looksLikeKiloKey(raw)) headers.set("authorization", raw);
  }
  return headers;
}

function outputHeaders(upstream: Response, deps: ProxyDeps, requestId: string): Record<string, string> {
  const out: Record<string, string> = {
    ...deps.cors,
    "x-request-id": requestId,
    "x-gateway-upstream-status": String(upstream.status),
  };
  // The ladder's own headers are new, so this response opts them into the CORS
  // exposure list rather than relying on `core.ts`'s static set.
  if (out["access-control-expose-headers"] !== undefined) {
    out["access-control-expose-headers"] +=
      ", x-gateway-attempts, x-gateway-keys-tried, x-gateway-pool";
  }
  const copy = [
    "content-type",
    "cache-control",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "retry-after",
    "openai-processing-ms",
    // Anthropic wire: the SDK reads these, and they are the only place the
    // upstream exposes its own request id and token budgets.
    "request-id",
    "anthropic-ratelimit-requests-limit",
    "anthropic-ratelimit-requests-remaining",
    "anthropic-ratelimit-requests-reset",
    "anthropic-ratelimit-tokens-limit",
    "anthropic-ratelimit-tokens-remaining",
    "anthropic-ratelimit-tokens-reset",
    "anthropic-ratelimit-input-tokens-limit",
    "anthropic-ratelimit-input-tokens-remaining",
    "anthropic-ratelimit-input-tokens-reset",
    "anthropic-ratelimit-output-tokens-limit",
    "anthropic-ratelimit-output-tokens-remaining",
    "anthropic-ratelimit-output-tokens-reset",
  ];
  for (const name of copy) {
    const value = upstream.headers.get(name);
    if (value) out[name] = value;
  }
  const ctype = out["content-type"] || "";
  if (ctype.includes("text/event-stream")) {
    out["cache-control"] = "no-cache, no-transform";
    out["x-accel-buffering"] = "no";
  }
  return out;
}

export async function handleProxy(
  req: Request,
  url: URL,
  path: string,
  auth: AuthContext,
  deps: ProxyDeps,
): Promise<Response> {
  const started = performance.now();
  const requestId = randomUUID();
  const { cfg, store } = deps;

  let rawBody: ArrayBuffer | null = null;
  if (req.method === "POST") {
    // Refuse an oversized body before buffering it: the declared length is
    // advisory, so the stream is counted as it is read and abandoned the moment
    // it crosses the cap. Without this a 500 MB prompt would be fully buffered
    // before being rejected.
    const declared = Number(req.headers.get("content-length") || 0);
    if (declared > cfg.maxBodyBytes) {
      // Rejected before any upstream work: the quota slot reserved during
      // authentication must come back, or clients lose quota to bad requests.
      if (auth.key) store.releaseQuota(auth.key.id, auth.quotaTicket);
      return jsonResponse(
        {
          error: {
            type: "request_too_large",
            message: `Request body exceeds the ${cfg.maxBodyBytes} byte limit.`,
          },
        },
        413,
        { ...deps.cors, "x-request-id": requestId },
      );
    }
    rawBody = await readCapped(req, cfg.maxBodyBytes);
    if (rawBody === null) {
      if (auth.key) store.releaseQuota(auth.key.id, auth.quotaTicket);
      return jsonResponse(
        {
          error: {
            type: "request_too_large",
            message: `Request body exceeds the ${cfg.maxBodyBytes} byte limit.`,
          },
        },
        413,
        { ...deps.cors, "x-request-id": requestId },
      );
    }
  }
  const bodyText = rawBody ? new TextDecoder().decode(rawBody) : null;
  const model = extractModel(bodyText);
  const source = requestSource(req);
  const client = clientAddress(req);

  // Exact-response cache: a byte-identical, non-streaming request is served
  // without an upstream call. Streaming requests bypass it — an SSE stream
  // cannot be re-served byte-faithfully through this path. The hit check sits
  // after `record` is declared below, so it is deferred to first use.
  const wantsStream = (() => {
    if (!bodyText) return false;
    try {
      return (JSON.parse(bodyText) as { stream?: unknown })?.stream === true;
    } catch {
      return true; // unparseable body: let the upstream answer it
    }
  })();
  const cacheable = deps.cache !== undefined && req.method === "POST" && !wantsStream && bodyText !== null;
  const cacheKeyHash = cacheable ? cacheKey(model ?? "", bodyText) : null;

  let finished = false;
  let egressVia: string | null = null;
  let egressRetries = 0;
  const record = (opts: {
    status: number;
    upstreamStatus: number | null;
    stream: boolean;
    prompt?: number;
    completion?: number;
    total?: number;
    cost?: number | null;
    ttft?: number | null;
    error?: string | null;
  }): void => {
    if (finished) return;
    finished = true;
    const row: RequestRecord = {
      id: requestId,
      ts: Date.now(),
      key_id: auth.key?.id ?? null,
      key_name: auth.key?.name ?? (auth.mode === "admin" ? "dashboard" : null),
      method: req.method,
      path,
      model,
      status: opts.status,
      upstream_status: opts.upstreamStatus,
      stream: opts.stream,
      duration_ms: performance.now() - started,
      ttft_ms: opts.ttft ?? null,
      prompt_tokens: opts.prompt ?? 0,
      completion_tokens: opts.completion ?? 0,
      total_tokens: opts.total ?? (opts.prompt ?? 0) + (opts.completion ?? 0),
      cost_usd: opts.cost ?? null,
      client,
      error: opts.error ?? null,
      source,
      egress: egressVia,
      egress_retries: egressRetries,
    };
    try {
      store.insertRequest(row);
    } catch (err) {
      console.error(`[kilo-gateway] failed to record request ${requestId}:`, err);
    } finally {
      // The row now exists, so the reservation that admitted this request is
      // superseded by the counted row. Releasing unconditionally also covers the
      // paths where nothing was reserved (anonymous/admin traffic).
      if (auth.key) store.releaseQuota(auth.key.id, auth.quotaTicket);
    }
  };

  // Cache lookup, after `record` exists so a hit is still analytics-visible.
  if (cacheable && cacheKeyHash) {
    const hit = deps.cache!.get(cacheKeyHash);
    if (hit) {
      record({
        status: hit.status,
        upstreamStatus: null,
        stream: false,
        prompt: 0,
        completion: 0,
        total: 0,
        cost: 0,
        ttft: performance.now() - started,
        error: null,
      });
      return new Response(hit.body, {
        status: hit.status,
        headers: {
          ...deps.cors,
          "content-type": hit.contentType,
          "x-request-id": requestId,
          "x-kilo-gateway-cache": "hit",
        },
      });
    }
  }

  // Kill the upstream fetch when the client hangs up or the upstream stalls.
  const timeout = AbortSignal.timeout(cfg.upstreamTimeoutMs);
  const signal = AbortSignal.any([req.signal, timeout]);
  const upstreamUrl = `${cfg.upstream}${path}${forwardSearch(url)}`;

  // ---- Attempt ladder -------------------------------------------------------
  //
  // Credentials are chosen per attempt, not once. A gateway key may pin its own
  // upstream credential, and a caller may present a real Kilo key; those are
  // fixed for the whole request (their error is theirs). Everything else
  // borrows from the pool on each attempt, so a 429 from one account becomes a
  // retry on the next instead of the client's error.
  //
  //   A. a real credential, direct egress (the caller's own, or pooled)
  //   B. anonymous + rotating proxy lanes, only once no pooled key can serve
  //   C. one unauthenticated direct attempt (ANON_EGRESS=direct operators)
  const pinned = auth.key?.egress === "direct" || auth.key?.egress === "warp" ? auth.key.egress : null;
  // A caller's own Kilo key (`sk-…`/`pk-…`) is genuinely theirs: a 429 is their
  // answer, and it must never be turned into anonymous proxy traffic. A gateway
  // key pinned to a specific upstream credential is the gateway's own, so it
  // degrades like any borrowed credential — it just cannot rotate.
  const callerKey = auth.mode === "open" && !auth.pooled ? auth.upstreamKey : null;
  const pinnedKey = auth.key?.upstream_key ?? null;
  // A key past its own quota is throttled, not anonymous: when the pool still
  // has a `serving` credential the request borrows it instead of dropping to the
  // anonymous tier ("real keys first, always"). `authenticate()` already handed
  // back a null credential, so the borrow happens here; the context keeps
  // `mode: "open"` so quota accounting is unchanged and no reservation is made.
  const degradedBorrow = auth.degraded === undefined ? false : (deps.pool?.available().length ?? 0) > 0;
  const credential: "caller" | "pinned" | "pooled" | "anonymous" =
    auth.degraded !== undefined
      ? degradedBorrow
        ? "pooled"
        : "anonymous"
      : callerKey !== null
        ? "caller"
        : pinnedKey !== null
          ? "pinned"
          : (deps.pool?.size ?? 0) > 0
            ? "pooled"
            : "anonymous";
  const hasCredential = credential === "pooled" || credential === "pinned" || credential === "caller";
  /** Only a caller-owned credential is terminal; everything else may degrade. */
  const mayFallThrough = credential !== "caller";

  // §5 retry budget: one slot per pooled credential, plus room to retry. The
  // floor of two keeps a one-key pool retryable; there is no ceiling tied to
  // the pool, because a budget below the pool's size would strand a `serving`
  // credential and hand the client a 429 while it could still have served.
  const keyBudget = Math.max(2, (deps.pool?.size ?? 0) + 2);
  /** Global sanity ceiling across every tier (A + B + C); never skips a credential. */
  const maxTotalAttempts = keyBudget + 5;
  /** Key selections allowed in tier A: enough to walk the whole pool. */
  const maxAttempts = keyBudget;
  const anonMode: EgressMode = cfg.anonEgress;
  // A gateway key with no upstream credential of its own keeps its own egress
  // policy; once its *borrowed* credentials are spent it falls to the anonymous
  // proxy rotation, which is the tier that exists for exactly that case. A key
  // past its own quota always degrades to proxies, whatever it pinned.
  const keyMode: EgressMode = pinned ?? (cfg.authEgress === "warp" ? "warp" : "direct");
  const fallbackMode: EgressMode = auth.degraded
    ? "warp"
    : credential === "pooled"
      ? anonMode
      : auth.mode === "key"
        ? keyMode
        : anonMode;

  let attempts = 0;
  /** Key selections spent from tier A's own budget (one per credential). */
  let keyAttempts = 0;
  const keysTried = new Set<string>();
  let upstream: Response | null = null;
  // Last rejected response, kept so exhaustion returns upstream's own words.
  let rejected: { status: number; statusText: string; headers: Headers; text: string } | null = null;
  let transportError: unknown = null;
  // The tier the client is served on: its own key tier unless the ladder had to
  // reach the anonymous proxy lanes (or it was already degraded past quota).
  let tier: "key" | "anonymous" =
    auth.mode === "key" && !auth.degraded ? "key" : auth.degraded !== undefined && degradedBorrow ? "key" : "anonymous";
  let poolExhausted = false;
  /** One same-credential retry is allowed for a transient 5xx (§5). */
  let retriedKey = false;
  // A status the caller caused (400/404/413/422) ends the ladder immediately:
  // rotating cannot help, and every attempt would burn another credential.
  let callerFault = false;

  const attempt = async (key: string | null, mode: EgressMode, lane?: number, pooled = false): Promise<Response> => {
    const attemptAuth: AuthContext = { ...auth, upstreamKey: key, pooled };
    const init: RequestInit = { method: req.method, headers: upstreamHeaders(req, attemptAuth), signal };
    if (rawBody) init.body = rawBody;
    if (mode === "warp" && deps.egress?.enabled) {
      const result = await deps.egress.send(upstreamUrl, init, "warp", lane);
      egressVia = result.via;
      const rotated = Math.max(0, result.rotated);
      egressRetries += rotated;
      if (rotated > 0) {
        console.warn(
          `[kilo-gateway] request ${requestId} rotated egress ${rotated}× → ${egressVia} ` +
            `(${result.attempts.map((a) => `${a.via}:${a.status || a.error}`).join(" → ")})`,
        );
      }
      return result.upstream;
    }
    egressVia = "direct";
    return deps.fetchImpl(upstreamUrl, init);
  };

  // Tier A: a real credential. Classify before anything reaches the client, so
  // a rejected key becomes another attempt rather than the caller's 429.
  // A pinned credential is fixed, but the pool behind it is still a real
  // credential source: try it before ever reaching for anonymous proxy traffic.
  let stage: "caller" | "pinned" | "pooled" =
    credential === "caller" ? "caller" : credential === "pinned" ? "pinned" : "pooled";
  if (hasCredential) {
    for (let i = 0; keyAttempts < maxAttempts && attempts < maxTotalAttempts; i++) {
      let key: string | null;
      if (stage === "caller") {
        key = callerKey;
      } else if (stage === "pinned") {
        key = pinnedKey;
      } else {
        key = deps.pool?.next() ?? null;
        if (key === null) break; // every pooled credential is benched
      }
      // One credential selected spends one key slot; the upstream call itself is
      // counted separately. A transport error charges only the global attempt
      // counter, because no credential was actually exercised — charging both
      // would let one failed connection consume two budget slots.
      attempts += 1;
      if (key !== null) keysTried.add(key);

      let res: Response;
      try {
        res = await attempt(key, keyMode, undefined, stage === "pooled");
      } catch (err) {
        transportError = err;
        // §5: a transport failure is an upstream failure, not the caller's.
        if (stage === "pooled") deps.pool?.observe(503, key);
        if (!mayFallThrough) break;
        continue;
      }
      keyAttempts += 1;

      if (classifyFailure(res.status, res.headers) === "none") {
        // A 2xx, or a status the request itself caused (400/404/413/422).
        // Neither is worth another credential, and neither penalises the key.
        upstream = res;
        callerFault = res.status >= 400;
        if (stage === "pooled" && res.status < 400) {
          deps.pool?.observe(res.status, key); // a success is a recovery
        }
        break;
      }

      // A rejection is drained once: its body is the evidence the classifier
      // needs (`insufficient_quota`), and the last one may be returned verbatim.
      const text = await res.text().catch(() => "");
      rejected = { status: res.status, statusText: res.statusText, headers: res.headers, text };
      if (stage === "pooled") deps.pool?.observe(res.status, key, { headers: res.headers, body: text });
      const cls = classifyFailure(res.status, res.headers, text);

      if (!mayFallThrough) {
        // The caller's own credential: a 429/401 is genuinely theirs and must
        // not fall through to anonymous. Only a 5xx earns one retry, on the
        // same credential.
        if (cls !== "upstream_error" || i > 0) break;
        continue;
      }
      // A pinned credential cannot rotate, but the pool can: a rejection here
      // moves to the pooled accounts instead of ending tier A.
      if (stage === "pinned") {
        if ((deps.pool?.available().length ?? 0) === 0) break;
        stage = "pooled";
        continue;
      }

      // §5: a 5xx is transient, so a pooled key gets one more try before the
      // ladder moves to a different account.
      if (cls === "upstream_error" && !retriedKey && keyAttempts < maxAttempts && attempts < maxTotalAttempts && key !== null) {
        retriedKey = true;
        attempts += 1;
        try {
          const retry = await attempt(key, keyMode, undefined, true);
          if (classifyFailure(retry.status, retry.headers) === "none") {
            upstream = retry;
            callerFault = retry.status >= 400;
            break;
          }
          const retryText = await retry.text().catch(() => "");
          rejected = { status: retry.status, statusText: retry.statusText, headers: retry.headers, text: retryText };
          deps.pool?.observe(retry.status, key, { headers: retry.headers, body: retryText });
        } catch (err) {
          transportError = err;
        }
      }
    }
  }

  // Tier B: anonymous, rotating the proxy exit per lane. The egress layer walks
  // its own exits inside a single send; a 429 that survives that means the
  // addresses themselves are limited, so a fresh lane is taken.
  //
  // Entry requires the pool to actually have nothing usable: a spent key budget
  // is not the same thing as a spent pool, and emitting a pooled 429 while a
  // `serving` credential existed is exactly the failure this gate prevents.
  const noUsableKey = (deps.pool?.available().length ?? 0) === 0;
  let lanesTried = 0;
  if (
    !upstream &&
    !callerFault &&
    mayFallThrough &&
    noUsableKey &&
    fallbackMode === "warp" &&
    deps.egress?.enabled
  ) {
    // Whatever credential the caller holds, being served here means the proxy
    // tier answered: no usable key served the request.
    tier = "anonymous";
    // Lanes get their own budget, independent of the key budget: an empty pool
    // must not shrink the ladder to two lanes and strand the third proxy.
    const laneBudget = Math.min(deps.egress.status().proxies.length || 1, 3);
    for (; lanesTried < laneBudget && attempts < maxTotalAttempts; lanesTried++) {
      attempts += 1;
      if (lanesTried > 0) egressRetries += 1; // a fresh lane is another exit tried
      let res: Response;
      try {
        res = await attempt(null, "warp", deps.egress.nextLane());
      } catch (err) {
        transportError = err;
        continue;
      }
      if (res.status >= 200 && res.status < 300) {
        upstream = res;
        break;
      }
      const text = await res.text().catch(() => "");
      rejected = { status: res.status, statusText: res.statusText, headers: res.headers, text };
      if (classifyFailure(res.status, res.headers, text) === "none") {
        callerFault = true; // a 4xx the request caused: never rotated further
        break;
      }
    }
  }

  // Tier C: one direct attempt without a credential. This is the historic
  // anonymous behaviour, the whole tier for `ANON_EGRESS=direct` operators, and
  // the last resort once every proxy lane has been refused. It is skipped when
  // the egress layer's own direct fallback already ran: repeating it would send
  // the same request to the same address twice. It also requires the pool to be
  // unusable, exactly like tier B: a half-tried pool must finish tier A, not
  // escape to an anonymous attempt that returns the pooled 429 anyway.
  const proxyGaveUp = lanesTried > 0 && egressVia !== "direct";
  if (
    !upstream &&
    !callerFault &&
    mayFallThrough &&
    noUsableKey &&
    (fallbackMode === "direct" || !deps.egress?.enabled || proxyGaveUp) &&
    attempts < maxTotalAttempts
  ) {
    attempts += 1;
    try {
      const res = await attempt(null, "direct");
      if (res.status >= 200 && res.status < 300) {
        upstream = res;
      } else {
        rejected = {
          status: res.status,
          statusText: res.statusText,
          headers: res.headers,
          text: await res.text().catch(() => ""),
        };
      }
    } catch (err) {
      transportError = err;
    }
  }

  // Budget spent with nothing acceptable: return the last upstream response
  // verbatim rather than inventing an error (§5/§11).
  if (!upstream) {
    if (rejected) {
      upstream = new Response(rejected.text, {
        status: rejected.status,
        statusText: rejected.statusText,
        headers: rejected.headers,
      });
      // §11: a benched pool is an expected condition, so the client is told
      // when to come back instead of being left with a bare 429. A caller-caused
      // 4xx is not pool state, so it never earns this guidance.
      if (!callerFault && stage === "pooled" && (deps.pool?.available().length ?? 0) === 0) {
        poolExhausted = true;
      }
    } else {
      const message =
        transportError instanceof Error
          ? transportError.message
          : transportError === null
            ? "no upstream attempt was available"
            : String(transportError);
      // `record` releases the reservation, so this path is already covered.
      record({ status: 502, upstreamStatus: null, stream: false, error: `Upstream fetch failed: ${message}` });
      return jsonResponse(
        { error: { type: "upstream_error", message: `Upstream fetch failed: ${message}` } },
        502,
        { ...deps.cors, "x-request-id": requestId },
      );
    }
  }

  const headers = outputHeaders(upstream, deps, requestId);
  if (egressVia) {
    headers["x-gateway-egress"] = egressVia;
    if (egressRetries > 0) headers["x-gateway-egress-retries"] = String(egressRetries);
  }
  if (attempts > 1) headers["x-gateway-attempts"] = String(attempts);
  if (keysTried.size > 1) headers["x-gateway-keys-tried"] = String(keysTried.size);
  headers["x-gateway-tier"] = tier;
  if (auth.degraded) {
    headers["x-gateway-degraded"] = auth.degraded.reason;
    headers["retry-after"] = auth.degraded.retryAfter;
  }
  if (poolExhausted) {
    headers["x-gateway-pool"] = "exhausted";
    const at = deps.pool?.retryAt() ?? null;
    if (at !== null) headers["retry-after"] = String(Math.max(1, Math.ceil((at - Date.now()) / 1000)));
  }
  const contentType = upstream.headers.get("content-type") || "";
  const isSse = contentType.includes("text/event-stream");
  const headersAt = performance.now() - started;

  if (!isSse) {
    let payload: ArrayBuffer;
    try {
      payload = await upstream.arrayBuffer();
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      record({ status: 502, upstreamStatus: upstream.status, stream: false, error: message });
      return jsonResponse(
        { error: { type: "upstream_error", message: `Upstream body failed: ${message}` } },
        502,
        { ...deps.cors, "x-request-id": requestId },
      );
    }
    const text = new TextDecoder().decode(payload);
    let usage = emptyUsage();
    if (contentType.includes("json")) {
      try {
        const parsed: unknown = JSON.parse(text);
        usage = usageFromPayload(parsed) ?? usage;
      } catch {
        /* non-JSON 200 bodies are passed through untouched */
      }
    }
    record({
      status: upstream.status,
      upstreamStatus: upstream.status,
      stream: false,
      prompt: usage.prompt,
      completion: usage.completion,
      total: usage.total,
      cost: usage.cost,
      ttft: headersAt,
      error: upstream.status >= 400 ? extractError(text) : null,
    });
    // A successful answer is the cache's only write: failures may be transient
    // and a streamed reply is not handled here.
    if (cacheable && cacheKeyHash && upstream.status >= 200 && upstream.status < 300) {
      deps.cache!.put(cacheKeyHash, {
        status: upstream.status,
        contentType: upstream.headers.get("content-type") || "application/json",
        body: text,
        storedAt: Date.now(),
      });
    }
    return new Response(payload, { status: upstream.status, headers });
  }

  const reader = upstream.body?.getReader();
  if (!reader) {
    const text = await upstream.text().catch(() => "");
    record({
      status: upstream.status,
      upstreamStatus: upstream.status,
      stream: true,
      ttft: headersAt,
      error: upstream.status >= 400 ? extractError(text) : null,
    });
    return new Response(text, { status: upstream.status, headers });
  }

  const scanner = new UsageScanner();
  const decoder = new TextDecoder();
  let ttft: number | null = null;

  const body = new ReadableStream<Uint8Array>({
    async pull(controller) {
      try {
        const { done, value } = await reader.read();
        if (done) {
          scanner.finish();
          const u = scanner.usage;
          record({
            status: upstream.status,
            upstreamStatus: upstream.status,
            stream: true,
            prompt: u.prompt,
            completion: u.completion,
            total: u.total,
            cost: u.cost,
            ttft,
          });
          controller.close();
          return;
        }
        if (ttft === null) ttft = performance.now() - started;
        if (value) {
          try {
            scanner.push(decoder.decode(value, { stream: true }));
          } catch {
            /* usage accounting is best-effort; the stream is untouched */
          }
        }
        controller.enqueue(value);
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        const u = scanner.finish();
        record({
          status: 502,
          upstreamStatus: upstream.status,
          stream: true,
          prompt: u.prompt,
          completion: u.completion,
          total: u.total,
          cost: u.cost,
          ttft,
          error: `Stream interrupted: ${message}`,
        });
        controller.error(err);
      }
    },
    cancel(reason) {
      const u = scanner.finish();
      record({
        status: 499,
        upstreamStatus: upstream.status,
        stream: true,
        prompt: u.prompt,
        completion: u.completion,
        total: u.total,
        cost: u.cost,
        ttft,
        error: "client disconnected",
      });
      reader.cancel(reason).catch(() => {});
    },
  });

  return new Response(body, { status: upstream.status, headers });
}
