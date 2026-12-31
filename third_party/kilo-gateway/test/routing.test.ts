// Routing ladder: a real credential serves first (rotating when the upstream
// refuses it), then anonymous proxy lanes, then one unauthenticated direct
// attempt. The client must never see a bare 429 while anything can still serve.

import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import type { Server } from "bun";
import { Catalog } from "../src/catalog.ts";
import { Store } from "../src/db.ts";
import { createApp } from "../src/app.ts";
import type { Egress } from "../src/egress.ts";
import { UpstreamPool } from "../src/keypool.ts";
import { generateKey } from "../src/security.ts";
import { jsonResponse, makeConfig } from "./helpers.ts";

const FREE = "kilo-auto/free";

/** The upstream's answer for the current test; `/models` is always served. */
let handler: (req: Request) => Response | Promise<Response> = () => jsonResponse({ ok: true });
/** Non-listing upstream calls in the current test. */
let upstreamCalls = 0;
/** Distinct credentials the upstream has seen in the current test. */
let authSeen = new Set<string>();
/** Egress sends in the current test. */
let egressCalls = 0;

let upstream: Server<undefined>;

beforeAll(() => {
  upstream = Bun.serve({
    port: 0,
    hostname: "127.0.0.1",
    async fetch(req) {
      const url = new URL(req.url);
      if (url.pathname === "/models") return jsonResponse({ data: [{ id: FREE, name: "Free", isFree: true }] });
      upstreamCalls += 1;
      const auth = req.headers.get("authorization");
      if (auth) authSeen.add(auth);
      return handler(req);
    },
  });
});

afterAll(() => upstream.stop(true));

function reset(fn: (req: Request) => Response | Promise<Response>): void {
  handler = fn;
  upstreamCalls = 0;
  authSeen = new Set();
  egressCalls = 0;
}

/** A stand-in for the WARP pool: one lane, serving the request unauthenticated. */
function fakeEgress(): Egress {
  let lane = 0;
  return {
    enabled: true,
    nextLane: () => lane++,
    status: () => ({ enabled: true, proxies: ["proxy-1"], max_attempts: 1, proxy_supported: true }),
    unhealthy: () => [],
    send: async (url: string, init: RequestInit) => {
      egressCalls += 1;
      const res = await fetch(url, init);
      return { upstream: res, via: "proxy-1", attempts: [{ via: "proxy-1", status: res.status }], lane: 0, rotated: 0 };
    },
  } as unknown as Egress;
}

/** Mounts the app on an ephemeral port, wired to the shared fake upstream. */
function mount(deps: { store: Store; pool?: UpstreamPool; egress?: Egress }): { base: string; stop: () => void } {
  const catalog = new Catalog(`http://127.0.0.1:${upstream.port}`, 60_000);
  const app = createApp({
    cfg: makeConfig({ upstream: `http://127.0.0.1:${upstream.port}` }),
    store: deps.store,
    catalog,
    fetchImpl: ((url: string, init: RequestInit) => fetch(url, init)) as unknown as typeof fetch,
    pool: deps.pool,
    egress: deps.egress,
  });
  const server = Bun.serve({ port: 0, hostname: "127.0.0.1", fetch: app.fetch });
  return { base: `http://127.0.0.1:${server.port}`, stop: () => server.stop(true) };
}

function chat(base: string, headers: Record<string, string> = {}): Promise<Response> {
  return fetch(`${base}/v1/chat/completions`, {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify({ model: FREE, messages: [{ role: "user", content: "hi" }] }),
  });
}

function makeKey(store: Store, opts: { rpm?: number } = {}): { secret: string; id: string } {
  const generated = generateKey();
  const id = `key-${Math.random().toString(36).slice(2)}`;
  store.createKey({
    id,
    name: "Routing key",
    prefix: generated.prefix,
    hash: generated.hash,
    rpm: opts.rpm ?? 0,
    daily_limit: 0,
    upstream_key: null,
    egress: null,
  });
  return { secret: generated.secret, id };
}

const OK = () => jsonResponse({ id: "chatcmpl", choices: [{ message: { role: "assistant", content: "hi" } }] });
const RPM_429 = () => jsonResponse({ error: { message: "slow down", code: "rate_limit_exceeded" } }, 429);
const QUOTA_429 = () => jsonResponse({ error: { message: "spent", code: "insufficient_quota" } }, 429);

describe("tier A: pooled credentials rotate on rejection", () => {
  test("a rate-limited first key is benched and the second serves the request", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-pool-a", "sk-pool-b"]);
    reset((req) => (authSeen.size === 1 && req.headers.get("authorization") ? RPM_429() : OK()));
    const app = mount({ store, pool });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      expect(res.headers.get("x-gateway-attempts")).toBe("2");
      expect(res.headers.get("x-gateway-keys-tried")).toBe("2");
      expect(upstreamCalls).toBe(2);
      const states = pool.state().map((s) => s.state);
      expect(states.filter((s) => s === "cooling")).toHaveLength(1);
      expect(states.filter((s) => s === "serving")).toHaveLength(1);
    } finally {
      app.stop();
      store.close();
    }
  });

  test("every key past its cap is exhausted, then the proxy tier serves", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-quota-a", "sk-quota-b"]);
    reset((req) => (req.headers.get("authorization") ? QUOTA_429() : OK()));
    const app = mount({ store, pool, egress: fakeEgress() });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      expect(res.headers.get("x-gateway-tier")).toBe("anonymous");
      expect(res.headers.get("x-gateway-egress")).toBe("proxy-1");
      expect(egressCalls).toBe(1);
      expect(pool.state().every((s) => s.state === "exhausted")).toBe(true);
      expect(res.headers.get("x-gateway-attempts")).toBe("3");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a benched pool plus a failing proxy returns the last error with guidance", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-dead-a", "sk-dead-b"]);
    reset(() => QUOTA_429());
    const app = mount({ store, pool, egress: fakeEgress() });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(429);
      expect(res.headers.get("x-gateway-pool")).toBe("exhausted");
      expect(Number(res.headers.get("retry-after"))).toBeGreaterThanOrEqual(1);
      expect(await res.text()).toContain("insufficient_quota");
      // 2 benched keys + every proxy lane + the direct last resort.
      expect(res.headers.get("x-gateway-attempts")).toBe("4");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a caller-caused 400 is final: no retry, no key penalty", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-untouched"]);
    reset(() => jsonResponse({ error: { message: "bad schema", type: "invalid_request_error" } }, 400));
    const app = mount({ store, pool });
    try {
      const { secret } = makeKey(store, { rpm: 5 });
      const res = await chat(app.base, { authorization: `Bearer ${secret}` });
      expect(res.status).toBe(400);
      expect(res.headers.get("x-gateway-attempts")).toBeNull();
      expect(upstreamCalls).toBe(1);
      expect(pool.state()[0].state).toBe("serving");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("the caller's own Kilo key is never rotated across tiers", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-pool-only"]);
    reset(() => RPM_429());
    const app = mount({ store, pool, egress: fakeEgress() });
    try {
      const res = await chat(app.base, { authorization: "Bearer sk-caller-own" });
      expect(res.status).toBe(429);
      expect(upstreamCalls).toBe(1);
      expect(egressCalls).toBe(0);
      expect(res.headers.get("x-gateway-attempts")).toBeNull();
      // The pooled credential was never presented, so it was never benched.
      expect(pool.state()[0].state).toBe("serving");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a 429 never reaches the client while a serving key remains", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(Array.from({ length: 10 }, (_, i) => `sk-many-${i}`));
    // The first nine credentials are rate limited; the tenth answers.
    reset((req) => (authSeen.size <= 9 && req.headers.get("authorization") ? RPM_429() : OK()));
    const app = mount({ store, pool, egress: fakeEgress() });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      // Every credential was tried: the budget walks the whole pool.
      expect(res.headers.get("x-gateway-keys-tried")).toBe("10");
      expect(res.headers.get("x-gateway-attempts")).toBe("10");
      expect(upstreamCalls).toBe(10);
      // A serving key was left, so the anonymous tiers never ran.
      expect(egressCalls).toBe(0);
      expect(res.headers.get("x-gateway-pool")).toBeNull();
    } finally {
      app.stop();
      store.close();
    }
  });

  test("every key rate limited: the last upstream error reaches the client with guidance", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-all-a", "sk-all-b", "sk-all-c"]);
    reset(() => RPM_429());
    const app = mount({ store, pool }); // no egress: the one direct last resort runs
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(429);
      // One upstream call per pooled credential, plus the direct tier-C attempt.
      expect(upstreamCalls).toBe(4);
      expect(res.headers.get("x-gateway-pool")).toBe("exhausted");
      expect(Number(res.headers.get("retry-after"))).toBeGreaterThanOrEqual(1);
      expect(await res.text()).toContain("rate_limit_exceeded");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a retried request releases exactly one quota reservation", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-r1", "sk-r2", "sk-r3"]);
    // Two rejections, then the third credential answers: three upstream calls.
    reset((req) => (authSeen.size <= 2 && req.headers.get("authorization") ? RPM_429() : OK()));
    const app = mount({ store, pool });
    try {
      const { secret, id } = makeKey(store, { rpm: 2 });
      const first = await chat(app.base, { authorization: `Bearer ${secret}` });
      expect(first.status).toBe(200);
      expect(first.headers.get("x-gateway-attempts")).toBe("3");
      // One request row, one rpm slot — the retries are attempts, not requests.
      expect(store.keyRequestsSince(id, 0)).toBe(1);
      const second = await chat(app.base, { authorization: `Bearer ${secret}` });
      expect(second.status).toBe(200);
      expect(second.headers.get("x-gateway-tier")).toBe("key");
      expect(second.headers.get("x-gateway-degraded")).toBeNull();
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a transient 5xx retries the same key once, then rotates", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-5xx-a", "sk-5xx-b"]);
    reset((req) => {
      const auth = req.headers.get("authorization");
      if (!auth) return OK();
      // The first credentials always answer 500; the second recovers it.
      return authSeen.size === 1 ? jsonResponse({ error: { message: "boom" } }, 500) : OK();
    });
    const app = mount({ store, pool });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      // Attempt 1 (key a, 500), attempt 2 (key a again, 500 leads nowhere so it
      // must rotate) then key b serves: three attempts at most.
      expect(Number(res.headers.get("x-gateway-attempts"))).toBeLessThanOrEqual(3);
      expect(res.headers.get("x-gateway-keys-tried")).toBe("2");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a gateway key pinned to a spent credential falls back to the pool", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-pool-ok"]);
    reset((req) => (req.headers.get("authorization")?.includes("sk-pinned") ? QUOTA_429() : OK()));
    const generated = generateKey();
    const id = `key-pinned-${Math.random().toString(36).slice(2)}`;
    store.createKey({
      id,
      name: "Pinned upstream",
      prefix: generated.prefix,
      hash: generated.hash,
      rpm: 0,
      daily_limit: 0,
      upstream_key: "sk-pinned-spent",
      egress: null,
    });
    const app = mount({ store, pool });
    try {
      const res = await chat(app.base, { authorization: `Bearer ${generated.secret}` });
      expect(res.status).toBe(200);
      expect(res.headers.get("x-gateway-attempts")).toBe("2");
      expect(res.headers.get("x-gateway-tier")).toBe("key");
      expect(upstreamCalls).toBe(2);
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("streaming safety", () => {
  test("a 200 SSE response is accepted on status alone, never retried", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-s1", "sk-s2", "sk-s3"]);
    reset(
      () =>
        new Response('data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n', {
          headers: { "content-type": "text/event-stream" },
        }),
    );
    const app = mount({ store, pool });
    try {
      const res = await fetch(`${app.base}/v1/chat/completions`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ model: FREE, stream: true, messages: [{ role: "user", content: "hi" }] }),
      });
      expect(res.status).toBe(200);
      expect(res.headers.get("content-type")).toContain("text/event-stream");
      expect(res.headers.get("x-gateway-attempts")).toBeNull();
      expect(upstreamCalls).toBe(1);
      expect(pool.state()[0].state).toBe("serving");
      expect(await res.text()).toContain("[DONE]");
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a soft-error stream (200, no deltas) is not retried mid-stream", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-soft-a", "sk-soft-b"]);
    // A 200 stream that carries no delta and no finish reason: accepted, closed.
    reset(() => new Response("data: [DONE]\n\n", { headers: { "content-type": "text/event-stream" } }));
    const app = mount({ store, pool });
    try {
      const res = await fetch(`${app.base}/v1/chat/completions`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ model: FREE, stream: true, messages: [{ role: "user", content: "hi" }] }),
      });
      expect(res.status).toBe(200);
      await res.text(); // drain so the stream closes
      expect(upstreamCalls).toBe(1);
      expect(res.headers.get("x-gateway-attempts")).toBeNull();
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("tier B: proxy lane rotation", () => {
  test("a proxy refused on one lane is retried on a fresh lane", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-spent"]);
    reset((req) => (req.headers.get("authorization") ? QUOTA_429() : OK()));
    let laneCalls = 0;
    let lane = 0;
    const egress = {
      enabled: true,
      nextLane: () => lane++,
      status: () => ({ enabled: true, proxies: ["p1", "p2"], max_attempts: 1, proxy_supported: true }),
      unhealthy: () => [],
      send: async (url: string, init: RequestInit) => {
        laneCalls += 1;
        // The first lane is IP-limited; the second serves the request.
        if (laneCalls === 1) {
          return {
            upstream: QUOTA_429(),
            via: "p1",
            attempts: [{ via: "p1", status: 429 }],
            lane: 0,
            rotated: 0,
          };
        }
        const res = await fetch(url, init);
        return { upstream: res, via: "p2", attempts: [{ via: "p2", status: res.status }], lane: 1, rotated: 0 };
      },
    } as unknown as Egress;
    const app = mount({ store, pool, egress });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      expect(res.headers.get("x-gateway-tier")).toBe("anonymous");
      expect(res.headers.get("x-gateway-egress")).toBe("p2");
      expect(res.headers.get("x-gateway-attempts")).toBe("3"); // 1 key + 2 lanes
      expect(laneCalls).toBe(2);
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("BUG 1: a 429 never surfaces while a serving key exists", () => {
  test("six pooled keys: the sixth serves even though the old budget stopped at five", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(Array.from({ length: 6 }, (_, i) => `sk-six-${i}`));
    // Keys 1-5 are rate limited; the sixth (last) credential answers.
    reset((req) => (authSeen.size <= 5 && req.headers.get("authorization") ? RPM_429() : OK()));
    const app = mount({ store, pool, egress: fakeEgress() });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(200);
      expect(Number(res.headers.get("x-gateway-attempts"))).toBeLessThanOrEqual(8);
      expect(res.headers.get("x-gateway-keys-tried")).toBe("6");
      // Tier B must not run: the pool still had a key, so no proxy was dialled.
      expect(egressCalls).toBe(0);
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("BUG 2: lane rotation is not truncated by the key budget", () => {
  test("an empty pool walks all three proxies before giving up", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool([]);
    reset(() => RPM_429());
    const proxies = ["p1", "p2", "p3"];
    const seen: string[] = [];
    let lane = 0;
    const egress = {
      enabled: true,
      nextLane: () => lane++,
      status: () => ({ enabled: true, proxies, max_attempts: 1, proxy_supported: true }),
      unhealthy: () => [],
      send: async (_url: string, _init: RequestInit, _mode: string, laneIndex?: number) => {
        const via = proxies[(laneIndex ?? 0) % proxies.length];
        seen.push(via);
        egressCalls += 1;
        return {
          upstream: RPM_429(),
          via,
          attempts: [{ via, status: 429 }],
          lane: laneIndex ?? 0,
          rotated: 0,
        };
      },
    } as unknown as Egress;
    const app = mount({ store, pool, egress });
    try {
      const res = await chat(app.base);
      expect(res.status).toBe(429);
      expect(new Set(seen).size).toBe(3); // all three lanes dialled
      expect(Number(res.headers.get("x-gateway-egress-retries"))).toBeGreaterThanOrEqual(1);
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("BUG 3: a kg_ gateway secret never goes upstream", () => {
  test("x-api-key: kg_... is neither forwarded nor mirrored into Authorization", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool([]);
    const seen: { apiKey: string | null; auth: string | null } = { apiKey: null, auth: null };
    reset((req) => {
      seen.apiKey = req.headers.get("x-api-key");
      seen.auth = req.headers.get("authorization");
      return OK();
    });
    const { secret } = makeKey(store);
    const app = mount({ store, pool });
    try {
      // A valid gateway key authenticates the call; the leaked header rides along.
      const res = await chat(app.base, { authorization: `Bearer ${secret}`, "x-api-key": "kg_test_secret" });
      expect(res.status).toBe(200);
      expect(seen.apiKey).not.toBe("kg_test_secret");
      expect(seen.auth ?? "").not.toContain("kg_test_secret");
      expect(seen.auth ?? "").not.toContain(secret);
    } finally {
      app.stop();
      store.close();
    }
  });

  test("a real sk- key in x-api-key still crosses verbatim", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool([]);
    const seen: { apiKey: string | null } = { apiKey: null };
    reset((req) => {
      seen.apiKey = req.headers.get("x-api-key");
      return OK();
    });
    const app = mount({ store, pool });
    try {
      const res = await chat(app.base, { "x-api-key": "sk-real-kilo-key" });
      expect(res.status).toBe(200);
      expect(seen.apiKey).toBe("sk-real-kilo-key");
    } finally {
      app.stop();
      store.close();
    }
  });
});

describe("BUG 4: keys first, even when the gateway key is throttled", () => {
  test("a degraded kg_ key borrows a serving pooled credential", async () => {
    const store = new Store(":memory:");
    const pool = new UpstreamPool(["sk-pool-serve"]);
    let poolCalls = 0;
    reset((req) => {
      if ((req.headers.get("authorization") ?? "").includes("sk-pool-serve")) poolCalls += 1;
      return OK();
    });
    const { secret } = makeKey(store, { rpm: 1 });
    const app = mount({ store, pool });
    try {
      const first = await chat(app.base, { authorization: `Bearer ${secret}` });
      expect(first.status).toBe(200);

      // Over its rpm: the key is throttled but the pool still serves, so the
      // request stays on the key tier with the borrowed credential.
      const second = await chat(app.base, { authorization: `Bearer ${secret}` });
      expect(second.status).toBe(200);
      expect(second.headers.get("x-gateway-degraded")).toBe("rpm");
      expect(second.headers.get("retry-after")).toBe("60");
      expect(second.headers.get("x-gateway-tier")).toBe("key");
      expect(poolCalls).toBe(2);
    } finally {
      app.stop();
      store.close();
    }
  });
});
