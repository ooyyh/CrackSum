import { describe, expect, test } from "bun:test";
import { Egress } from "../src/egress.ts";

const A = "http://127.0.0.1:18789";
const B = "http://127.0.0.1:18790";

/** Fake fetch that answers per proxy, recording the order it was called in. */
function fakeFetch(byProxy: Record<string, () => Response | Error>) {
  const calls: string[] = [];
  const impl = (async (_url: string, init: RequestInit & { proxy?: string }) => {
    const via = init.proxy ?? "direct";
    calls.push(via);
    const handler = byProxy[via];
    if (!handler) throw new Error(`unexpected proxy ${via}`);
    const result = handler();
    if (result instanceof Error) throw result;
    return result;
  }) as unknown as typeof fetch;
  return { impl, calls };
}

const ok = (body = "{}") =>
  new Response(body, { status: 200, headers: { "content-type": "application/json" } });
const limited = () => new Response("rate limited", { status: 429 });

describe("egress rotation", () => {
  test("direct mode passes straight through", async () => {
    const { impl, calls } = fakeFetch({ direct: () => ok() });
    const egress = new Egress({ proxies: [], fetchImpl: impl });
    expect(egress.enabled).toBe(false);
    const result = await egress.send("https://api.kilo.ai/api/gateway/models", {});
    expect(result.via).toBe("direct");
    expect(result.upstream.status).toBe(200);
    expect(calls).toEqual(["direct"]);
  });

  test("a 429 on the first exit retries on the next and never reaches the caller", async () => {
    const { impl, calls } = fakeFetch({ [A]: limited, [B]: () => ok('{"ok":true}') });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://example.test/v1/chat/completions", {});
    expect(result.upstream.status).toBe(200);
    expect(calls).toEqual([A, B]);
    expect(result.via).toBe(B);
    expect(result.attempts).toEqual([
      { via: A, status: 429 },
      { via: B, status: 200 },
    ]);
  });

  test("403 rotates too", async () => {
    const { impl, calls } = fakeFetch({
      [A]: () => new Response("blocked", { status: 403 }),
      [B]: () => ok(),
    });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://example.test/v1/models", {});
    expect(result.upstream.status).toBe(200);
    expect(calls.length).toBe(2);
  });

  test("a proxy-side 503 rotates, since it means the tunnel is dead", async () => {
    const { impl, calls } = fakeFetch({
      [A]: () => new Response("WARP unavailable", { status: 503 }),
      [B]: () => ok(),
    });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://example.test/v1/models", {});
    expect(result.upstream.status).toBe(200);
    expect(calls).toEqual([A, B]);
  });

  test("a genuine 400 is returned untouched, with no rotation", async () => {
    const { impl, calls } = fakeFetch({
      [A]: () => new Response('{"error":"bad model"}', { status: 400 }),
      [B]: () => ok(),
    });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://example.test/v1/chat/completions", {});
    expect(result.upstream.status).toBe(400);
    expect(calls).toEqual([A]);
  });

  test("an unreachable exit falls through to the next one", async () => {
    const { impl, calls } = fakeFetch({
      [A]: () => new Error("ECONNREFUSED"),
      [B]: () => ok(),
    });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://example.test/v1/models", {});
    expect(result.upstream.status).toBe(200);
    expect(result.via).toBe(B);
    expect(result.attempts[0]).toEqual({ via: A, status: 0, error: "ECONNREFUSED" });
    expect(calls).toEqual([A, B]);
  });

  test("when every exit 429s the last response is still delivered", async () => {
    const { impl } = fakeFetch({ [A]: limited, [B]: limited });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl, maxAttempts: 2 });
    const result = await egress.send("https://example.test/v1/models", {});
    expect(result.upstream.status).toBe(429);
    expect(result.attempts.length).toBe(2);
  });

  test("aborts are not retried", async () => {
    const controller = new AbortController();
    let n = 0;
    const impl = (async () => {
      n++;
      controller.abort();
      const err = new Error("aborted");
      err.name = "AbortError";
      throw err;
    }) as unknown as typeof fetch;
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    await expect(
      egress.send("https://example.test/v1/models", { signal: controller.signal }),
    ).rejects.toThrow("aborted");
    expect(n).toBe(1);
  });

  test("the cursor spreads calls across exits", async () => {
    const { impl, calls } = fakeFetch({ [A]: () => ok(), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    await egress.send("https://x.test/1", {});
    await egress.send("https://x.test/2", {});
    expect(new Set(calls)).toEqual(new Set([A, B]));
  });
});

describe("runtime honesty", () => {
  test("enabled is false when the runtime ignores fetch's proxy option", async () => {
    const { proxySupported } = await import("../src/egress.ts");
    const egress = new Egress({ proxies: ["http://127.0.0.1:9"], fetchImpl: fetch });
    // Under Bun, proxy is honoured; the assertion tracks the runtime so the
    // contract (enabled === supported) is what is pinned.
    expect(egress.enabled).toBe(proxySupported());
    const status = egress.status();
    expect(status.proxy_supported).toBe(proxySupported());
    if (!proxySupported()) {
      expect(status.warning).toBeTruthy();
    }
  });
});

describe("failure decay", () => {
  test("a recovered exit returns to rotation", async () => {
    const A = "http://127.0.0.1:18789";
    const B = "http://127.0.0.1:18790";
    const { impl } = fakeFetch({ [A]: () => new Error("down"), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    await egress.send("https://x.test/1", {}); // A fails, is scored
    // Simulate the decay window elapsing.
    (egress as unknown as { lastDecay: number }).lastDecay = Date.now() - 60_000;
    // Two halvings empty the score, so A is eligible again.
    const order = (egress as unknown as { order: () => string[] }).order();
    expect(order).toContain(A);
  });
});

describe("direct fallback", () => {
  test("every exit down falls back to direct instead of failing the request", async () => {
    const calls: string[] = [];
    const impl = (async (_url: string, init: RequestInit & { proxy?: string }) => {
      const via = init.proxy ? "proxied" : "direct";
      calls.push(via);
      if (init.proxy) throw new Error("ECONNREFUSED");
      return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
    }) as unknown as typeof fetch;

    const egress = new Egress({ proxies: ["http://127.0.0.1:9"], fetchImpl: impl });
    const result = await egress.send("https://x.test/v1/models", {});
    expect(result.upstream.status).toBe(200);
    expect(result.via).toBe("direct");
    expect(calls).toEqual(["proxied", "direct"]);
  });

  test("fallback can be disabled, preserving the transport error", async () => {
    const impl = (async (_url: string, init: RequestInit & { proxy?: string }) => {
      if (init.proxy) throw new Error("ECONNREFUSED");
      return new Response("{}", { status: 200 });
    }) as unknown as typeof fetch;
    const egress = new Egress({ proxies: ["http://127.0.0.1:9"], fetchImpl: impl, directFallback: false });
    await expect(egress.send("https://x.test/v1/models", {})).rejects.toThrow("ECONNREFUSED");
  });

  test("a proxy that answers with a status is not treated as a transport failure", async () => {
    const calls: string[] = [];
    const impl = (async (_url: string, init: RequestInit & { proxy?: string }) => {
      calls.push(init.proxy ? "proxied" : "direct");
      return new Response("rate limited", { status: 429 });
    }) as unknown as typeof fetch;
    const egress = new Egress({ proxies: ["http://127.0.0.1:9"], fetchImpl: impl, maxAttempts: 1 });
    const result = await egress.send("https://x.test/v1/models", {});
    // The exit answered (429): that is a rate limit, not a dead tunnel, so the
    // caller sees the real status rather than a silent direct retry.
    expect(result.upstream.status).toBe(429);
    expect(calls).toEqual(["proxied"]);
  });
});

describe("lane affinity", () => {
  const C = "http://127.0.0.1:18791";

  test("distinct lanes start on distinct exits", async () => {
    const { impl, calls } = fakeFetch({ [A]: () => ok(), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const first = await egress.send("https://x.test/1", {}, "warp", 0);
    const second = await egress.send("https://x.test/2", {}, "warp", 1);
    expect(calls).toEqual([A, B]);
    expect(first.via).toBe(A);
    expect(second.via).toBe(B);
    expect(first.lane).toBe(0);
    expect(second.lane).toBe(1);
  });

  test("a lane starting out of order rotates forward on a 429", async () => {
    const { impl, calls } = fakeFetch({ [A]: () => ok(), [B]: limited });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    const result = await egress.send("https://x.test/v1/models", {}, "warp", 1);
    expect(calls).toEqual([B, A]);
    expect(result.via).toBe(A);
    expect(result.attempts).toEqual([
      { via: B, status: 429 },
      { via: A, status: 200 },
    ]);
    expect(result.rotated).toBe(1);
  });

  test("a lane does not advance the shared cursor", async () => {
    const { impl, calls } = fakeFetch({ [A]: () => ok(), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    await egress.send("https://x.test/lane", {}, "warp", 1);
    await egress.send("https://x.test/plain", {});
    expect(calls).toEqual([B, A]);
  });

  test("three proxies all 429ing walk the pool then fall back to direct", async () => {
    const { impl, calls } = fakeFetch({ [A]: limited, [B]: limited, [C]: limited, direct: () => ok() });
    const egress = new Egress({ proxies: [A, B, C], fetchImpl: impl });
    const result = await egress.send("https://x.test/v1/models", {}, "warp", 0);
    expect(result.via).toBe("direct");
    expect(result.upstream.status).toBe(200);
    expect(result.attempts.map((a) => a.via)).toEqual([A, B, C, "direct"]);
    // Three pool rotations (C is the third attempt), then the direct escape,
    // which is itself recorded in `attempts`: rotated === attempts.length - 1.
    expect(result.attempts.slice(0, 3).map((a) => a.via)).toEqual([A, B, C]);
    expect(result.rotated).toBe(3);
    expect(calls).toEqual([A, B, C, "direct"]);
  });

  test("maxAttempts defaults to a full pass over the pool", async () => {
    const { impl, calls } = fakeFetch({ [A]: limited, [B]: limited, [C]: limited, direct: () => ok() });
    const egress = new Egress({ proxies: [A, B, C], fetchImpl: impl });
    expect(egress.status().max_attempts).toBe(3);
    const result = await egress.send("https://x.test/v1/models", {});
    expect(result.attempts.slice(0, 3).length).toBe(3);
    expect(calls).toEqual([A, B, C, "direct"]);
  });

  test("an explicit maxAttempts still returns the last exit's 429", async () => {
    const { impl, calls } = fakeFetch({ [A]: limited, [B]: limited, direct: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl, maxAttempts: 2 });
    const result = await egress.send("https://x.test/v1/models", {});
    expect(result.upstream.status).toBe(429);
    expect(result.via).toBe(B);
    expect(result.rotated).toBe(1);
    expect(calls).toEqual([A, B]);
  });

  test("maxAttempts is clamped to the pool size", () => {
    const { impl } = fakeFetch({ [A]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl, maxAttempts: 50 });
    expect(egress.status().max_attempts).toBe(2);
  });
});

describe("lanes", () => {
  test("nextLane is monotonic and wraps at the pool size", () => {
    const { impl } = fakeFetch({ [A]: () => ok(), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    expect([egress.nextLane(), egress.nextLane(), egress.nextLane(), egress.nextLane()]).toEqual([0, 1, 0, 1]);
  });

  test("nextLane is 0 with an empty pool", () => {
    const { impl } = fakeFetch({ direct: () => ok() });
    const egress = new Egress({ proxies: [], fetchImpl: impl });
    expect(egress.nextLane()).toBe(0);
  });
});

describe("unhealthy reporting", () => {
  test("lists the failing exit first and drops it after the decay window", async () => {
    const { impl } = fakeFetch({ [A]: () => new Error("down"), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    await egress.send("https://x.test/1", {});
    expect(egress.unhealthy()).toEqual([{ via: A, failures: 1 }]);

    (egress as unknown as { lastDecay: number }).lastDecay = Date.now() - 60_000;
    expect(egress.unhealthy()).toEqual([]);
  });

  test("sorts by failures descending", async () => {
    const { impl } = fakeFetch({ [A]: () => new Error("down"), [B]: () => new Error("down") });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl, directFallback: false });
    await expect(egress.send("https://x.test/1", {})).rejects.toThrow("down");
    await expect(egress.send("https://x.test/2", {})).rejects.toThrow("down");
    const rows = egress.unhealthy();
    expect(rows.length).toBe(2);
    expect(rows[0].failures).toBeGreaterThanOrEqual(rows[1].failures);
    expect(rows.every((r) => typeof r.via === "string")).toBe(true);
  });
});

describe("lane affinity under failure scoring", () => {
  test("a lane skips a higher-scoring start exit for a healthier one", async () => {
    const { impl, calls } = fakeFetch({ [A]: () => new Error("down"), [B]: () => ok() });
    const egress = new Egress({ proxies: [A, B], fetchImpl: impl });
    // Score A once so it sorts last regardless of the lane start.
    await expect(
      egress.send("https://x.test/1", {}, "warp", 0),
    ).resolves.toMatchObject({ via: B });
    calls.length = 0;
    const result = await egress.send("https://x.test/2", {}, "warp", 0);
    expect(calls).toEqual([B]);
    expect(result.via).toBe(B);
  });

  test("the default budget reaches the fifth exit", async () => {
    const P = [0, 1, 2, 3, 4].map((i) => `http://127.0.0.1:1880${i}`);
    const { impl, calls } = fakeFetch({
      [P[0]]: limited,
      [P[1]]: limited,
      [P[2]]: limited,
      [P[3]]: limited,
      [P[4]]: () => ok('{"ok":true}'),
      direct: () => ok(),
    });
    const egress = new Egress({ proxies: P, fetchImpl: impl });
    const result = await egress.send("https://x.test/v1/models", {}, "warp", 0);
    expect(calls).toEqual(P);
    expect(result.via).toBe(P[4]);
    expect(result.attempts.length).toBe(5);
    expect(result.rotated).toBe(4);
  });
});
