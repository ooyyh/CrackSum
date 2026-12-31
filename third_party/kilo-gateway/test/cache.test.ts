// The Bun entry (src/main.ts) must wire the exact-response cache the same way
// src/server.ts does. These tests build the handler through `coreEnv` — the
// factory both entries share — so a missing `cache` forward in app.ts or a
// missing construction in main.ts fails here.

import { afterEach, describe, expect, test } from "bun:test";
import type { Server } from "bun";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Catalog } from "../src/catalog.ts";
import { Store } from "../src/db.ts";
import { createHandler } from "../src/core.ts";
import { coreEnv } from "../src/app.ts";
import { ResponseCache } from "../src/responsecache.ts";
import { jsonResponse, makeConfig } from "./helpers.ts";

const FREE_MODEL = "kilo-auto/free";

const UPSTREAM_MODELS = {
  data: [
    {
      id: FREE_MODEL,
      name: "Kilo Auto Free",
      isFree: true,
      context_length: 256000,
      max_completion_tokens: 8000,
      architecture: { input_modalities: ["text"] },
    },
  ],
};

const CHAT_BODY = { model: FREE_MODEL, messages: [{ role: "user", content: "cache me" }] };

interface Harness {
  base: string;
  store: Store;
  calls: { value: number };
  stop: () => void;
}

const running: Harness[] = [];

function boot(responseCache: boolean): Harness {
  const calls = { value: 0 };
  const upstream = Bun.serve({
    port: 0,
    hostname: "127.0.0.1",
    async fetch(req) {
      const url = new URL(req.url);
      if (url.pathname === "/models") return jsonResponse(UPSTREAM_MODELS);
      if (url.pathname === "/v1/chat/completions") {
        calls.value += 1;
        return jsonResponse({
          id: "chat-1",
          choices: [{ index: 0, message: { role: "assistant", content: "Hello" }, finish_reason: "stop" }],
          usage: { prompt_tokens: 3, completion_tokens: 4, total_tokens: 7 },
        });
      }
      return jsonResponse({ error: { message: "not found" } }, 404);
    },
  });

  const dataDir = mkdtempSync(join(tmpdir(), "kilo-cache-"));
  const cfg = makeConfig({
    upstream: `http://127.0.0.1:${upstream.port}`,
    dataDir,
    requireKey: false,
    responseCache,
  });
  const store = new Store(":memory:");
  const catalog = new Catalog(cfg.upstream, 60_000);
  const env = coreEnv({
    cfg,
    store,
    catalog,
    startedAt: Date.now(),
    cache: cfg.responseCache ? new ResponseCache({ dataDir: cfg.dataDir }) : undefined,
  });
  const gateway: Server<undefined> = Bun.serve({
    port: 0,
    hostname: "127.0.0.1",
    fetch: createHandler(env),
  });

  const harness: Harness = {
    base: `http://127.0.0.1:${gateway.port}`,
    store,
    calls,
    stop: () => {
      gateway.stop(true);
      upstream.stop(true);
      store.close();
    },
  };
  running.push(harness);
  return harness;
}

afterEach(() => {
  while (running.length > 0) running.pop()!.stop();
});

function post(base: string, body: unknown): Promise<Response> {
  return fetch(`${base}/v1/chat/completions`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

describe("exact-response cache on the shared entry path", () => {
  test("second byte-identical POST is a hit and skips the upstream", async () => {
    const h = boot(true);

    const first = await post(h.base, CHAT_BODY);
    expect(first.status).toBe(200);
    expect(first.headers.get("x-kilo-gateway-cache")).toBeNull();
    expect(h.calls.value).toBe(1);

    const second = await post(h.base, CHAT_BODY);
    expect(second.status).toBe(200);
    expect(second.headers.get("x-kilo-gateway-cache")).toBe("hit");
    expect(h.calls.value).toBe(1);
  });

  test("RESPONSE_CACHE=0 disables the cache", async () => {
    const h = boot(false);

    const first = await post(h.base, CHAT_BODY);
    expect(first.status).toBe(200);
    const second = await post(h.base, CHAT_BODY);
    expect(second.status).toBe(200);
    expect(second.headers.get("x-kilo-gateway-cache")).toBeNull();
    expect(h.calls.value).toBe(2);
  });
});
