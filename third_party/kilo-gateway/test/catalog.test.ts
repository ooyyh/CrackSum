import { describe, expect, test } from "bun:test";
import {
  Catalog,
  DEFAULT_MAX_TOKENS,
  canonicalId,
  clampMaxTokens,
  isFreeModel,
  toCatalogModel,
} from "../src/catalog.ts";
import { jsonResponse } from "./helpers.ts";

const free = { isFree: true };

describe("free model selection", () => {
  test("accepts the explicit isFree flag", () => {
    expect(isFreeModel({ id: "vendor/model:free", isFree: true, pricing: { prompt: "2", completion: "2" } })).toBe(true);
  });

  test("falls back to zero pricing plus a free name", () => {
    expect(isFreeModel({ id: "vendor/model:free", pricing: { prompt: "0", completion: "0" } })).toBe(true);
    expect(isFreeModel({ id: "vendor/model:free", pricing: { prompt: "0.1", completion: "0" } })).toBe(false);
    expect(isFreeModel({ id: "vendor/model", pricing: { prompt: "0", completion: "0" } })).toBe(false);
  });

  test("ignores malformed rows", () => {
    expect(isFreeModel({})).toBe(false);
    expect(isFreeModel({ id: "x", pricing: { prompt: "nope", completion: "0" } })).toBe(false);
  });
});

describe("catalog mapping", () => {
  test("maps context, modalities and provider", () => {
    const model = toCatalogModel({
      id: "nvidia/thing:free",
      name: "Thing",
      description: "A thing",
      context_length: 1000,
      top_provider: { max_completion_tokens: 200 },
      architecture: { input_modalities: ["text", "image"] },
    });
    expect(model).not.toBeNull();
    expect(model?.id).toBe("nvidia/thing:free");
    expect(model?.owned_by).toBe("nvidia");
    expect(model?.context_length).toBe(1000);
    expect(model?.max_completion_tokens).toBe(200);
    expect(model?.architecture.input_modalities).toEqual(["text", "image"]);
  });

  test("rejects rows without an id", () => {
    expect(toCatalogModel({ name: "Nameless" })).toBeNull();
  });

  test("emits every contractual field with the right types", () => {
    const model = toCatalogModel({
      ...free,
      id: "vendor/thing",
      name: "Thing",
      description: "A thing",
      context_length: 128000,
      max_completion_tokens: 8000,
      created: "2025-09-29T00:00:00Z",
    });
    expect(model).not.toBeNull();
    if (!model) return;
    expect(model.object).toBe("model");
    expect(model.created).toBe(1759104000);
    expect(model.owned_by).toBe("vendor");
    expect(model.root).toBe("vendor/thing");
    expect(model.parent).toBeNull();
    expect(model.name).toBe("Thing");
    expect(model.display_name).toBe("Thing");
    expect(model.description).toBe("A thing");
    expect(model.context_length).toBe(128000);
    expect(model.max_completion_tokens).toBe(8000);
    expect(model.architecture).toEqual({
      input_modalities: ["text"],
      output_modalities: ["text"],
      tokenizer: null,
      instruct_type: null,
    });
    expect(model.top_provider).toEqual({
      context_length: 128000,
      max_completion_tokens: 8000,
      is_moderated: false,
    });
    expect(model.capabilities).toEqual({
      tools: true,
      vision: false,
      reasoning: false,
      json_mode: false,
      parallel_tool_calls: false,
      streaming: true,
    });
    expect(model.pricing).toEqual({ prompt: "0", completion: "0", request: "0", image: "0" });
    for (const value of Object.values(model.pricing)) expect(typeof value).toBe("string");
    expect(model.per_request_limits).toBeNull();
    expect(model.free).toBe(true);
    const sorted = [...model.supported_parameters].sort();
    expect(model.supported_parameters).toEqual(sorted);
    expect(model.supported_parameters).toContain("max_tokens");
    expect(model.supported_parameters).not.toContain("logprobs");
    expect(model.supported_parameters).not.toContain("presence_penalty");
    expect(model.supported_parameters).not.toContain("frequency_penalty");
  });

  test("advertises reasoning only when upstream declares it", () => {
    const inferred = toCatalogModel({ ...free, id: "vendor/quiet", name: "Quiet" });
    expect(inferred?.capabilities.reasoning).toBe(false);
    expect(inferred?.supported_parameters).not.toContain("reasoning");
    expect(inferred?.supported_parameters).not.toContain("reasoning_effort");

    const declared = toCatalogModel({ ...free, id: "vendor/thinker", name: "Thinker", reasoning: true });
    expect(declared?.capabilities.reasoning).toBe(true);
    expect(declared?.supported_parameters).toContain("reasoning");
    expect(declared?.supported_parameters).toContain("reasoning_effort");
  });

  test("derives vision from input modalities and lists image_url", () => {
    const model = toCatalogModel({
      ...free,
      id: "vendor/eyes",
      name: "Eyes",
      architecture: { input_modalities: ["text", "image"] },
    });
    expect(model?.capabilities.vision).toBe(true);
    expect(model?.supported_parameters).toContain("image_url");
    expect(model?.architecture.output_modalities).toEqual(["text"]);
  });

  test("keeps only honour-able upstream parameter declarations", () => {
    const model = toCatalogModel({
      ...free,
      id: "vendor/narrow",
      name: "Narrow",
      supported_parameters: ["max_tokens", "logprobs", "reasoning_effort", "temperature"],
    });
    expect(model?.supported_parameters).toEqual(["max_tokens", "temperature"]);
  });

  test("canonicalId normalises snapshots, aliases and separators", () => {
    expect(canonicalId("vendor/Model-X")).toBe("model-x");
    expect(canonicalId("vendor/model-x-latest")).toBe("model-x");
    expect(canonicalId("vendor/model-x-20250101")).toBe("model-x");
    expect(canonicalId("Provider/Model_Name.v2")).toBe("model-name-v2");
  });
});

describe("catalog cache", () => {
  test("fetches once and serves the cached list", async () => {
    let calls = 0;
    const fake = (async () => {
      calls++;
      return jsonResponse({
        data: [
          { id: "a/free:free", name: "Free A", isFree: true },
          { id: "b/paid", name: "Paid", isFree: false, pricing: { prompt: "1", completion: "1" } },
        ],
      });
    }) as unknown as typeof fetch;
    const catalog = new Catalog("http://upstream", 60_000, fake);
    const first = await catalog.load();
    const second = await catalog.load();
    expect(first.map((m) => m.id)).toEqual(["a/free:free"]);
    expect(second).toBe(first);
    expect(calls).toBe(1);
    expect(catalog.status().total).toBe(2);
  });

  test("keeps the last good snapshot when a refresh fails", async () => {
    let fail = false;
    const fake = (async () => {
      if (fail) return jsonResponse({ error: "down" }, 503);
      return jsonResponse({ data: [{ id: "a/free:free", name: "Free", isFree: true }] });
    }) as unknown as typeof fetch;
    const catalog = new Catalog("http://upstream", 0, fake);
    await catalog.load();
    fail = true;
    const models = await catalog.load(true);
    expect(models).toHaveLength(1);
    expect(catalog.error).toContain("503");
  });

  test("deduplicates aliases to one row per model", async () => {
    const fake = (async () =>
      jsonResponse({
        data: [
          { id: "vendor/Model-X", name: "Model X", isFree: true },
          { id: "vendor/model-x-latest", name: "Model X", isFree: true, context_length: 128000, max_completion_tokens: 8000 },
          { id: "vendor/model-x-20250101", name: "Model X", isFree: true, context_length: 128000, max_completion_tokens: 8000, reasoning: true },
        ],
      })) as unknown as typeof fetch;
    const catalog = new Catalog("http://upstream", 60_000, fake);
    const models = await catalog.load();
    expect(models).toHaveLength(1);
    expect(models[0].context_length).toBe(128000);
    expect(models[0].capabilities.reasoning).toBe(true);
  });

  test("resolves by exact id, canonical id and friendly name", async () => {
    const fake = (async () =>
      jsonResponse({
        data: [{ id: "vendor/Model-X", name: "Model X", isFree: true }],
      })) as unknown as typeof fetch;
    const catalog = new Catalog("http://upstream", 60_000, fake);
    await catalog.load();
    expect(catalog.get("vendor/Model-X")?.name).toBe("Model X");
    expect(catalog.get("vendor/model-x-latest")?.id).toBe("vendor/Model-X");
    expect(catalog.get("model x")?.id).toBe("vendor/Model-X");
    expect(catalog.get("nope")).toBeNull();
    expect(catalog.ids()).toContain("vendor/Model-X");
    expect(catalog.ids()).toContain("model-x");
  });
});

describe("max token clamping", () => {
  const model = toCatalogModel({
    ...free,
    id: "vendor/capped",
    name: "Capped",
    context_length: 128000,
    max_completion_tokens: 8000,
  });
  const models = model ? [model] : [];

  test("clamps an over-ask to the declared limit", () => {
    const result = clampMaxTokens(models, JSON.stringify({ model: "vendor/capped", max_tokens: 32000 }));
    expect(result?.clamped).toBe(true);
    expect(result?.model?.id).toBe("vendor/capped");
    expect(JSON.parse(result!.text).max_tokens).toBe(8000);
  });

  test("never clamps upward", () => {
    const result = clampMaxTokens(models, JSON.stringify({ model: "vendor/capped", max_tokens: 100 }));
    expect(result?.clamped).toBe(false);
    expect(JSON.parse(result!.text).max_tokens).toBe(100);
  });

  test("falls back to the default ceiling for an unknown model", () => {
    const result = clampMaxTokens(models, JSON.stringify({ model: "ghost", max_tokens: 32000 }));
    expect(result?.model).toBeNull();
    expect(result?.clamped).toBe(true);
    expect(JSON.parse(result!.text).max_tokens).toBe(DEFAULT_MAX_TOKENS);
    expect(DEFAULT_MAX_TOKENS).toBe(8192);
  });

  test("does not invent a limit when the unknown model omits max_tokens", () => {
    const result = clampMaxTokens(models, JSON.stringify({ model: "ghost" }));
    expect(result).toEqual({ text: JSON.stringify({ model: "ghost" }), model: null, clamped: false });
  });

  test("returns null for malformed JSON", () => {
    expect(clampMaxTokens(models, "{not json")).toBeNull();
  });
});

describe("MODEL_META overrides", () => {
  test("applies context length and capability overrides last", async () => {
    const previous = process.env.MODEL_META;
    process.env.MODEL_META = JSON.stringify({
      "vendor/aliased": { context_length: 200000, capabilities: { reasoning: true } },
    });
    try {
      const fake = (async () =>
        jsonResponse({
          data: [{ id: "vendor/aliased-latest", name: "Aliased", isFree: true, context_length: 1000 }],
        })) as unknown as typeof fetch;
      const catalog = new Catalog("http://upstream", 60_000, fake);
      const [row] = await catalog.load();
      expect(row.context_length).toBe(200000);
      expect(row.capabilities.reasoning).toBe(true);
      expect(row.supported_parameters).toContain("reasoning_effort");
      expect("meta_source" in row).toBe(false);
    } finally {
      if (previous === undefined) delete process.env.MODEL_META;
      else process.env.MODEL_META = previous;
    }
  });

  test("ignores malformed MODEL_META", async () => {
    const previous = process.env.MODEL_META;
    process.env.MODEL_META = "{oops";
    try {
      const fake = (async () =>
        jsonResponse({ data: [{ id: "vendor/plain", name: "Plain", isFree: true, context_length: 4096 }] })) as unknown as typeof fetch;
      const catalog = new Catalog("http://upstream", 60_000, fake);
      const [row] = await catalog.load();
      expect(row.context_length).toBe(4096);
    } finally {
      if (previous === undefined) delete process.env.MODEL_META;
      else process.env.MODEL_META = previous;
    }
  });
});
