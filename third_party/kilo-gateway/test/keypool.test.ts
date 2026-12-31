// Upstream credential pool: round-robin over eligible keys, a per-key state
// machine (serving/cooling/exhausted/dead) derived from the upstream's answer,
// and the fall-through to the anonymous tier once every key is benched. This is
// the mechanic mistral-vibe uses, and it is what makes "all logins hit quota →
// anonymous" work at the credential level.

import { afterAll, afterEach, beforeAll, describe, expect, setSystemTime, test } from "bun:test";
import type { Server } from "bun";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { UpstreamPool, classifyFailure, keyId, maskKey } from "../src/keypool.ts";
import { Store } from "../src/db.ts";
import { Catalog } from "../src/catalog.ts";
import { createApp } from "../src/app.ts";
import { generateKey } from "../src/security.ts";
import { jsonResponse, makeConfig } from "./helpers.ts";

const FREE = "kilo-auto/free";

/** A temp directory per test — never the real `~/.kilo-gateway`. */
function tempFile(name = "keys.json"): string {
  return join(mkdtempSync(join(tmpdir(), "kilo-pool-")), name);
}

/** Moves the clock forward without sleeping. */
function advance(ms: number): void {
  setSystemTime(new Date(Date.now() + ms));
}

function headers(init: Record<string, string> = {}): Headers {
  return new Headers(init);
}

afterEach(() => {
  setSystemTime();
});

describe("failure classification", () => {
  test("status and body map to the four classes", () => {
    expect(classifyFailure(200)).toBe("none");
    expect(classifyFailure(204)).toBe("none");
    expect(classifyFailure(401)).toBe("auth_dead");
    expect(classifyFailure(402)).toBe("cap_exhausted");
    expect(classifyFailure(400)).toBe("none");
    expect(classifyFailure(404)).toBe("none");
    expect(classifyFailure(413)).toBe("none");
    expect(classifyFailure(422)).toBe("none");
    expect(classifyFailure(500)).toBe("upstream_error");
    expect(classifyFailure(502)).toBe("upstream_error");
    expect(classifyFailure(429)).toBe("rate_limited");
  });

  test("a 429 is the period cap when the body says quota or the Retry-After is long", () => {
    expect(classifyFailure(429, null, '{"error":{"code":"insufficient_quota"}}')).toBe("cap_exhausted");
    expect(classifyFailure(429, null, '{"error":{"message":"You exceeded your current QUOTA"}}')).toBe(
      "cap_exhausted",
    );
    expect(classifyFailure(429, headers({ "retry-after": "7200" }), "slow down")).toBe("cap_exhausted");
    expect(classifyFailure(429, headers({ "retry-after": "30" }), "rate limit reached")).toBe("rate_limited");
  });

  test("403 policy blocks are distinct from dead credentials", () => {
    // A body naming the credential is terminal; region/WAF refusals are not.
    expect(classifyFailure(403, null, '{"error":{"code":"invalid_api_key"}}')).toBe("auth_dead");
    expect(classifyFailure(403, null, '{"error":{"type":"authentication_error"}}')).toBe("auth_dead");
    expect(classifyFailure(403, null, '{"error":{"type":"permission_error"}}')).toBe("policy_block");
    expect(classifyFailure(403, null, "This country is not supported")).toBe("policy_block");
    expect(classifyFailure(403)).toBe("policy_block");
  });

  test("a daily cap body reads as exhausted, a per-minute one as throttled", () => {
    expect(classifyFailure(429, null, "rate limit exceeded: free-models-per-day")).toBe("cap_exhausted");
    expect(classifyFailure(429, null, "rate limit exceeded: requests per minute")).toBe("rate_limited");
  });

  test("429 with an emptied allowance and a long reset is cap exhausted", () => {
    expect(
      classifyFailure(429, headers({ "x-ratelimit-remaining": "0", "x-ratelimit-reset": "7200" }), ""),
    ).toBe("cap_exhausted");
    // Remaining zero but a near reset: still just a throttle.
    expect(
      classifyFailure(429, headers({ "x-ratelimit-remaining": "0", "x-ratelimit-reset": "30" }), "slow down"),
    ).toBe("rate_limited");
  });
});

describe("pool rotation", () => {
  test("round-robins across usable keys", () => {
    const pool = new UpstreamPool(["a-key-1", "b-key-2"]);
    expect(pool.size).toBe(2);
    const picked = [pool.next(), pool.next(), pool.next()];
    expect(new Set(picked)).toEqual(new Set(["a-key-1", "b-key-2"]));
  });

  test("a 429 cools the key, a 402 exhausts it, and a 401 kills it", () => {
    const pool = new UpstreamPool(["k1", "k2", "k3"]);
    expect(pool.observe(429, "k1")).toBe("rate_limited");
    expect(pool.observe(402, "k2")).toBe("cap_exhausted");
    expect(pool.observe(401, "k3")).toBe("auth_dead");

    expect(pool.available()).toEqual([]);
    expect(pool.next()).toBeNull();
    const byId = new Map(pool.state().map((s) => [s.id, s]));
    expect(byId.get(keyId("k1"))?.state).toBe("cooling");
    expect(byId.get(keyId("k2"))?.state).toBe("exhausted");
    expect(byId.get(keyId("k3"))?.state).toBe("dead");
    expect(byId.get(keyId("k1"))?.cooldown_s).toBeGreaterThan(0);
    expect(byId.get(keyId("k2"))?.cooldown_s).toBeGreaterThan(0);
    // A dead key has no ETA at all.
    expect(byId.get(keyId("k3"))?.until).toBeNull();
    expect(byId.get(keyId("k3"))?.cooldown_s).toBe(0);
  });

  test("a benched key reports no usable credential at all", () => {
    const pool = new UpstreamPool(["k1", "k2"]);
    pool.coolDown("k1");
    pool.coolDown("k2");
    expect(pool.next()).toBeNull();
    expect(pool.state().every((s) => s.cooldown_s > 0)).toBe(true);
  });

  test("a key is masked for display", () => {
    expect(maskKey("sk-abcdefghijklmnop")).toBe("sk-abc…mnop");
    expect(maskKey("short")).toBe("sho…");
  });

  test("add/remove work by full key or masked form", () => {
    const pool = new UpstreamPool();
    expect(pool.add("first-key-123")).toBe(true);
    expect(pool.add("first-key-123")).toBe(false); // no duplicates
    expect(pool.remove(maskKey("first-key-123"))).toBe("removed");
    expect(pool.size).toBe(0);
  });
});

describe("pool state machine", () => {
  test("an rpm 429 cools for about a minute and the key skips one rotation", () => {
    const pool = new UpstreamPool(["k1", "k2"]);
    // Rotation order is a stable hash of the key id, not insertion order.
    expect(new Set([pool.next(), pool.next()])).toEqual(new Set(["k1", "k2"]));
    pool.observe(429, "k1", { headers: headers({ "retry-after": "1" }), body: "rate limit reached" });

    const state = pool.state().find((s) => s.id === keyId("k1"));
    expect(state?.state).toBe("cooling");
    // max(60 s, Retry-After) with ±10 % jitter.
    expect(state?.cooldown_s).toBeGreaterThanOrEqual(54);
    expect(state?.cooldown_s).toBeLessThanOrEqual(66);

    // Only the healthy key rotates while the other cools.
    expect([pool.next(), pool.next(), pool.next()]).toEqual(["k2", "k2", "k2"]);

    advance(70_000);
    expect(new Set([pool.next(), pool.next(), pool.next()])).toEqual(new Set(["k1", "k2"]));
  });

  test("a quota 429 exhausts the key for at least an hour", () => {
    const pool = new UpstreamPool(["k1"]);
    expect(pool.observe(429, "k1", { body: '{"error":{"code":"insufficient_quota"}}' })).toBe("cap_exhausted");
    const state = pool.state()[0];
    expect(state.state).toBe("exhausted");
    expect(state.until! - Date.now()).toBeGreaterThanOrEqual(60 * 60 * 1000);
    expect(pool.next()).toBeNull();

    // Short of the reset, it stays out.
    advance(30 * 60 * 1000);
    expect(pool.next()).toBeNull();
  });

  test("Retry-After: 7200 on a 429 exhausts for about two hours", () => {
    const pool = new UpstreamPool(["k1"]);
    expect(pool.observe(429, "k1", { headers: headers({ "retry-after": "7200" }) })).toBe("cap_exhausted");
    const state = pool.state()[0];
    expect(state.state).toBe("exhausted");
    // No jitter on a period boundary.
    expect(Math.abs(state.until! - (Date.now() + 2 * 60 * 60 * 1000))).toBeLessThanOrEqual(1000);
    expect(pool.retryAt()).toBe(state.until!);
  });

  test("a free-models-per-day 429 exhausts the key, not a one-minute cool", () => {
    const pool = new UpstreamPool(["k1"]);
    expect(pool.observe(429, "k1", { body: "rate limit exceeded: free-models-per-day" })).toBe("cap_exhausted");
    const state = pool.state()[0];
    expect(state.state).toBe("exhausted");
    expect(state.until! - Date.now()).toBeGreaterThanOrEqual(60 * 60 * 1000);
    advance(2 * 60 * 1000);
    expect(pool.next()).toBeNull();
  });

  test("an rpm 429 body stays a short cool", () => {
    const pool = new UpstreamPool(["k1"]);
    expect(pool.observe(429, "k1", { body: "rate limit exceeded: requests per minute" })).toBe("rate_limited");
    const state = pool.state()[0];
    expect(state.state).toBe("cooling");
    expect(state.cooldown_s).toBeGreaterThanOrEqual(54);
    expect(state.cooldown_s).toBeLessThanOrEqual(66);
  });

  test("a policy 403 benches for a day, not forever", () => {
    const pool = new UpstreamPool(["k1", "k2"]);
    expect(pool.observe(403, "k1", { body: '{"error":{"type":"permission_error","message":"country not allowed"}}' }))
      .toBe("policy_block");
    const benched = pool.state().find((s) => s.id === keyId("k1"))!;
    expect(benched.state).toBe("cooling");
    expect(benched.until! - Date.now()).toBeGreaterThanOrEqual(23 * 60 * 60 * 1000);
    expect(benched.until! - Date.now()).toBeLessThanOrEqual(24 * 60 * 60 * 1000 + 1000);
    expect(pool.next()).toBe("k2");

    advance(24 * 60 * 60 * 1000 + 1000);
    expect(pool.available()).toEqual(["k1", "k2"]);

    // A credential-naming 403 still kills the key for good.
    const dead = new UpstreamPool(["k3"]);
    expect(dead.observe(403, "k3", { body: '{"error":{"code":"invalid_api_key"}}' })).toBe("auth_dead");
    advance(24 * 60 * 60 * 1000);
    expect(dead.state()[0].state).toBe("dead");
    expect(dead.available()).toEqual([]);
  });

  test("a 401 kills the key permanently", () => {
    const pool = new UpstreamPool(["k1", "k2"]);
    expect(pool.observe(401, "k1")).toBe("auth_dead");
    expect(pool.state()[0].state).toBe("dead");

    for (let i = 0; i < 5; i += 1) {
      advance(24 * 60 * 60 * 1000);
      expect(pool.next()).toBe("k2");
      expect(pool.available()).toEqual(["k2"]);
    }
    // A dead key has no ETA, so it never sets the retry hint.
    expect(pool.retryAt()).toBeNull();
  });

  test("client errors never penalise a key", () => {
    for (const status of [400, 404, 422]) {
      const pool = new UpstreamPool(["k1"]);
      expect(pool.observe(status, "k1", { body: "bad request" })).toBe("none");
      expect(pool.state()[0]).toMatchObject({ state: "serving", until: null, consec_fail: 0 });
      expect(pool.next()).toBe("k1");
    }
  });

  test("a success clears the failure record", () => {
    const pool = new UpstreamPool(["k1"]);
    pool.observe(500, "k1");
    expect(pool.state()[0].consec_fail).toBe(1);
    advance(60_000);
    expect(pool.observe(200, "k1")).toBe("none");
    expect(pool.state()[0]).toMatchObject({ state: "serving", until: null, consec_fail: 0 });
  });

  test("allBenched tracks the eligibility of the pool", () => {
    expect(new UpstreamPool().allBenched()).toBe(false);
    const pool = new UpstreamPool(["k1", "k2"]);
    expect(pool.allBenched()).toBe(false);
    pool.observe(401, "k1");
    expect(pool.allBenched()).toBe(false);
    pool.observe(401, "k2");
    expect(pool.allBenched()).toBe(true);
  });

  test("retryAt returns the earliest ETA across cooling and exhausted keys", () => {
    const pool = new UpstreamPool(["k1", "k2", "k3"]);
    pool.observe(429, "k1", { headers: headers({ "retry-after": "120" }) });
    pool.observe(429, "k2", { body: "insufficient_quota" });
    pool.observe(401, "k3");

    const states = pool.state();
    expect(new Set(states.map((s) => s.state))).toEqual(new Set(["cooling", "exhausted", "dead"]));
    const earliest = Math.min(...states.filter((s) => s.until !== null).map((s) => s.until!));
    expect(pool.retryAt()).toBe(earliest);
    expect(pool.retryAt()).toBe(states.find((s) => s.state === "cooling")!.until!);
  });

  test("probation doubles the cooldown after three consecutive failures", () => {
    const pool = new UpstreamPool(["k1"]);
    const cooldowns: number[] = [];
    for (let i = 0; i < 4; i += 1) {
      pool.observe(429, "k1");
      cooldowns.push(pool.state()[0].cooldown_s);
    }
    // The first three all get the base minute; the fourth is the canary failing
    // again in the same class, so it doubles.
    expect(cooldowns.slice(0, 3).every((s) => s >= 54 && s <= 66)).toBe(true);
    expect(cooldowns[3]).toBeGreaterThanOrEqual(cooldowns[0] * 2 - 1);
    expect(pool.state()[0].consec_fail).toBe(4);
  });

  test("a null key is a no-op and reset returns a key to service", () => {
    const pool = new UpstreamPool(["k1"]);
    expect(pool.observe(401, null)).toBe("none");
    expect(pool.state()[0].state).toBe("serving");

    pool.observe(401, "k1");
    expect(pool.next()).toBeNull();
    pool.reset("k1");
    expect(pool.next()).toBe("k1");
    expect(pool.state()[0]).toMatchObject({ state: "serving", consec_fail: 0, until: null, reason: null });
  });
});

describe("pool persistence", () => {
  test("legacy {keys} files load every key as serving", () => {
    const file = tempFile();
    writeFileSync(file, JSON.stringify({ keys: ["sk-legacy-one", "sk-legacy-two"] }));
    const pool = UpstreamPool.fromDisk(file);
    expect(pool.size).toBe(2);
    expect(pool.state().every((s) => s.state === "serving" && s.until === null)).toBe(true);
    expect(pool.available()).toEqual(["sk-legacy-one", "sk-legacy-two"]);
  });

  test("state is persisted under the key id, never the raw key", () => {
    const file = tempFile();
    const pool = new UpstreamPool([], file);
    pool.add("sk-persisted-key");
    pool.observe(429, "sk-persisted-key");
    const raw = JSON.parse(readFileSync(file, "utf8")) as {
      keys: string[];
      states: Record<string, { state: string; until: number | null; reason: string | null; consec_fail: number }>;
    };
    expect(raw.keys).toEqual(["sk-persisted-key"]);
    expect(Object.keys(raw.states)).toEqual([keyId("sk-persisted-key")]);
    expect(raw.states[keyId("sk-persisted-key")].state).toBe("cooling");
    expect(raw.states[keyId("sk-persisted-key")].consec_fail).toBe(1);
    expect(JSON.stringify(raw.states)).not.toContain("sk-persisted-key");
  });

  test("a future exhausted entry reloads as exhausted, a past one as serving", () => {
    const key = "sk-roundtrip";
    const future = tempFile();
    writeFileSync(
      future,
      JSON.stringify({
        keys: [key],
        states: { [keyId(key)]: { state: "exhausted", until: Date.now() + 3_600_000, reason: "cap", consec_fail: 2 } },
      }),
    );
    const reloaded = UpstreamPool.fromDisk(future);
    expect(reloaded.state()[0]).toMatchObject({ state: "exhausted", consec_fail: 2 });
    expect(reloaded.next()).toBeNull();

    const past = tempFile();
    writeFileSync(
      past,
      JSON.stringify({
        keys: [key],
        states: { [keyId(key)]: { state: "exhausted", until: Date.now() - 1_000, reason: "cap", consec_fail: 2 } },
      }),
    );
    const recovered = UpstreamPool.fromDisk(past);
    expect(recovered.state()[0]).toMatchObject({ state: "serving", until: null, consec_fail: 2 });
    expect(recovered.next()).toBe(key);
  });

  test("probation survives a restart via last_class", () => {
    const key = "sk-probation";
    const file = tempFile();
    writeFileSync(
      file,
      JSON.stringify({
        keys: [key],
        states: {
          [keyId(key)]: {
            state: "serving",
            until: null,
            reason: null,
            consec_fail: 3,
            last_class: "rate_limited",
          },
        },
      }),
    );
    const reloaded = UpstreamPool.fromDisk(file);
    expect(reloaded.state()[0].consec_fail).toBe(3);
    // Fourth same-class failure: probation doubles the base minute.
    expect(reloaded.observe(429, key)).toBe("rate_limited");
    const state = reloaded.state()[0];
    expect(state.consec_fail).toBe(4);
    expect(state.cooldown_s).toBeGreaterThanOrEqual(108);
    expect(state.cooldown_s).toBeLessThanOrEqual(132);
  });

  test("a legacy file without last_class still loads", () => {
    const key = "sk-legacy-state";
    const file = tempFile();
    writeFileSync(
      file,
      JSON.stringify({
        keys: [key],
        states: { [keyId(key)]: { state: "serving", until: null, reason: null, consec_fail: 2 } },
      }),
    );
    const pool = UpstreamPool.fromDisk(file);
    expect(pool.state()[0]).toMatchObject({ state: "serving", consec_fail: 2 });
    // Unknown class restarts probation at one rather than throwing.
    expect(pool.observe(429, key)).toBe("rate_limited");
    expect(pool.state()[0].consec_fail).toBe(1);
  });

  test("last_class is written to the persisted state", () => {
    const file = tempFile();
    const pool = new UpstreamPool(["sk-write-class"], file);
    pool.observe(429, "sk-write-class");
    const raw = JSON.parse(readFileSync(file, "utf8")) as {
      states: Record<string, { last_class?: string }>;
    };
    expect(raw.states[keyId("sk-write-class")].last_class).toBe("rate_limited");
  });

  test("a dead key stays dead across a reload", () => {
    const file = tempFile();
    const pool = new UpstreamPool([], file);
    pool.add("sk-dead-key");
    pool.observe(401, "sk-dead-key");
    const reloaded = UpstreamPool.fromDisk(file);
    expect(reloaded.state()[0].state).toBe("dead");
    expect(reloaded.next()).toBeNull();
  });
});

describe("pool in the request path", () => {
  let upstream: Server<undefined>;
  let store: Store;
  let gateway: Server<undefined>;
  let base = "";
  const seenAuth: (string | null)[] = [];

  beforeAll(async () => {
    upstream = Bun.serve({
      port: 0,
      hostname: "127.0.0.1",
      fetch(req) {
        const url = new URL(req.url);
        if (url.pathname === "/models") return jsonResponse({ data: [{ id: FREE, isFree: true }] });
        seenAuth.push(req.headers.get("authorization"));
        return jsonResponse({ choices: [{ message: { role: "assistant", content: "ok" } }] });
      },
    });
    store = new Store(":memory:");
    const catalog = new Catalog(`http://127.0.0.1:${upstream.port}`, 60_000);
    const app = createApp({
      cfg: makeConfig({ upstream: `http://127.0.0.1:${upstream.port}` }),
      store,
      catalog,
      pool: new UpstreamPool(["pooled-key-one"]),
    });
    gateway = Bun.serve({ port: 0, hostname: "127.0.0.1", fetch: app.fetch });
    base = `http://127.0.0.1:${gateway.port}`;
    await catalog.load();
  });

  afterAll(() => {
    gateway.stop(true);
    upstream.stop(true);
    store.close();
  });

  function chat(headersInit: Record<string, string> = {}): Promise<Response> {
    return fetch(`${base}/v1/chat/completions`, {
      method: "POST",
      headers: { "content-type": "application/json", ...headersInit },
      body: JSON.stringify({ model: FREE, messages: [{ role: "user", content: "hi" }] }),
    });
  }

  test("an anonymous request borrows a pooled credential upstream", async () => {
    seenAuth.length = 0;
    const res = await chat();
    expect(res.status).toBe(200);
    expect(seenAuth).toEqual(["Bearer pooled-key-one"]);
  });

  test("a caller's own Kilo key always wins over the pool", async () => {
    seenAuth.length = 0;
    await chat({ authorization: "Bearer sk-caller-owned-key" });
    expect(seenAuth).toEqual(["Bearer sk-caller-owned-key"]);
  });

  test("a gateway key is a client credential, not an upstream one", async () => {
    const generated = generateKey();
    store.createKey({
      id: "k1",
      name: "client",
      prefix: generated.prefix,
      hash: generated.hash,
      rpm: 0,
      daily_limit: 0,
      upstream_key: null,
    });
    seenAuth.length = 0;
    await chat({ authorization: `Bearer ${generated.secret}` });
    // No upstream key on the gateway key, so the pooled credential is borrowed.
    expect(seenAuth).toEqual(["Bearer pooled-key-one"]);
  });

  test("once every pooled key is benched, the request still succeeds anonymously", async () => {
    const pool = new UpstreamPool(["k-only"]);
    pool.coolDown("k-only");
    expect(pool.next()).toBeNull();

    const catalog = new Catalog(`http://127.0.0.1:${upstream.port}`, 60_000);
    const app = createApp({
      cfg: makeConfig({ upstream: `http://127.0.0.1:${upstream.port}` }),
      store,
      catalog,
      pool,
    });
    const server = Bun.serve({ port: 0, hostname: "127.0.0.1", fetch: app.fetch });
    try {
      seenAuth.length = 0;
      const res = await fetch(`http://127.0.0.1:${server.port}/v1/chat/completions`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ model: FREE, messages: [{ role: "user", content: "hi" }] }),
      });
      expect(res.status).toBe(200);
      // No credential upstream: the anonymous tier carries the call.
      expect(seenAuth).toEqual([null]);
    } finally {
      server.stop(true);
    }
  });

  test("the dashboard can add and remove pool keys", async () => {
    const added = await fetch(`${base}/api/upstream-keys`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ action: "add", key: "second-pool-key" }),
    });
    expect(added.status).toBe(201);
    const listed = (await (await fetch(`${base}/api/upstream-keys`)).json()) as {
      keys: { key: string }[];
      total: number;
    };
    expect(listed.total).toBe(2);
    expect(listed.keys.some((k) => k.key.startsWith("second"))).toBe(true);

    const removed = await fetch(`${base}/api/upstream-keys`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ action: "remove", key: "second-pool-key" }),
    });
    expect(removed.status).toBe(200);
  });
});
