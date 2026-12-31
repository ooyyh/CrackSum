// Response cache, /api/state and the one-api billing views: the blueprint
// surfaces that sit outside the wire-transparent proxy.

import { describe, expect, test } from "bun:test";
import { ResponseCache, cacheKey, canonicalize } from "../src/responsecache.ts";
import { makeConfig } from "./helpers.ts";
import { Store } from "../src/db.ts";

describe("canonicalization", () => {
  test("key order does not change the hash", () => {
    const a = cacheKey("m", { model: "x", messages: [{ role: "user", content: "hi" }] });
    const b = cacheKey("m", { messages: [{ content: "hi", role: "user" }], model: "x" });
    expect(a).toBe(b);
  });

  test("stream knobs are ignored", () => {
    const a = cacheKey("m", { messages: [], model: "x", stream: true, stream_options: {} });
    const b = cacheKey("m", { messages: [], model: "x" });
    expect(a).toBe(b);
  });

  test("different bodies hash apart", () => {
    const a = cacheKey("m", { messages: [{ role: "user", content: "a" }], model: "x" });
    const b = cacheKey("m", { messages: [{ role: "user", content: "b" }], model: "x" });
    expect(a).not.toBe(b);
  });

  test("canonicalize sorts recursively", () => {
    expect(canonicalize({ b: 1, a: { d: 2, c: 3 } })).toEqual({ a: { c: 3, d: 2 }, b: 1 });
  });
});

describe("ResponseCache", () => {
  test("put then get round-trips", () => {
    const cache = new ResponseCache({});
    cache.put("k", { status: 200, contentType: "application/json", body: "hello", storedAt: Date.now() });
    const hit = cache.get("k");
    expect(hit?.body).toBe("hello");
    const stats = cache.stats();
    expect(stats.hits).toBe(1);
    expect(stats.misses).toBe(0);
  });

  test("misses are counted, not invented", () => {
    const cache = new ResponseCache({});
    expect(cache.get("nope")).toBeNull();
    expect(cache.stats().misses).toBe(1);
  });

  test("errors are never stored", () => {
    const cache = new ResponseCache({});
    cache.put("k", { status: 502, contentType: "application/json", body: "x", storedAt: Date.now() });
    expect(cache.get("k")).toBeNull();
  });

  test("oversized bodies are refused", () => {
    const cache = new ResponseCache({});
    cache.put("k", { status: 200, contentType: "text/plain", body: "x".repeat(2_000_000), storedAt: Date.now() });
    expect(cache.get("k")).toBeNull();
  });

  test("expired entries are dropped on read", () => {
    const cache = new ResponseCache({ ttlMs: 1 });
    cache.put("k", { status: 200, contentType: "text/plain", body: "x", storedAt: Date.now() - 10 });
    expect(cache.get("k")).toBeNull();
  });

  test("disk tier survives a new instance", () => {
    const dir = `${process.env.TMPDIR ?? "/tmp"}/kg-cache-test-${Date.now()}`;
    const first = new ResponseCache({ dataDir: dir });
    first.put("k", { status: 200, contentType: "application/json", body: "persisted", storedAt: Date.now() });
    const second = new ResponseCache({ dataDir: dir });
    expect(second.get("k")?.body).toBe("persisted");
  });
});

describe("billing views", () => {
  test("subscription and usage answer the one-api shapes", async () => {
    const { createHandler } = await import("../src/core.ts");
    const { Catalog } = await import("../src/catalog.ts");
    const { Egress } = await import("../src/egress.ts");
    const { UpstreamPool } = await import("../src/keypool.ts");
    const store = new Store(":memory:");
    const env = {
      cfg: makeConfig(),
      store,
      catalog: new Catalog("https://upstream.invalid", 60_000),
      startedAt: Date.now(),
      egress: new Egress({
        proxies: [],
        fetchImpl: (async () => new Response("{}", { status: 404 })) as unknown as typeof fetch,
      }),
      pool: new UpstreamPool([]),
      fetchImpl: async () => new Response("{}", { status: 404 }),
      ui: "<html></html>",
    };
    const handler = createHandler(env as never);
    const sub = await handler(new Request("http://x/dashboard/billing/subscription"));
    expect(sub.status).toBe(200);
    const subBody = (await sub.json()) as { object: string; hard_limit_usd: number };
    expect(subBody.object).toBe("billing_subscription");
    const usage = await handler(new Request("http://x/dashboard/billing/usage"));
    expect(usage.status).toBe(200);
    const usageBody = (await usage.json()) as { object: string; total_usage: number };
    expect(usageBody.object).toBe("list");
    expect(usageBody.total_usage).toBe(0);
  });
});
