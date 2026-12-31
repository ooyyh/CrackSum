// Live free-model catalog for Kilo Gateway, cached for CATALOG_TTL_MS.
//
// Selection rule: Kilo marks free models explicitly (`isFree`). Older catalog
// snapshots only expose zero pricing, so that is kept as a fallback. A model
// qualifying either way is exposed with the full capability row the
// `/v1/models` contract requires (spec: models-endpoint.md §2.1/§3) so that
// downstream pickers can negotiate tools, vision, reasoning and limits
// without guessing.

export interface CatalogArchitecture {
  input_modalities: string[];
  output_modalities: string[];
  tokenizer: string | null;
  instruct_type: string | null;
}

export interface CatalogTopProvider {
  context_length: number | null;
  max_completion_tokens: number | null;
  is_moderated: boolean;
}

export interface CatalogCapabilities {
  tools: boolean;
  vision: boolean;
  reasoning: boolean;
  json_mode: boolean;
  parallel_tool_calls: boolean;
  streaming: boolean;
}

export interface CatalogPricing {
  prompt: string;
  completion: string;
  request: string;
  image: string;
}

export interface CatalogModel {
  id: string;
  object: "model";
  created: number;
  owned_by: string;
  root: string;
  parent: null;
  name: string;
  display_name: string;
  description: string;
  context_length: number | null;
  max_completion_tokens: number | null;
  architecture: CatalogArchitecture;
  top_provider: CatalogTopProvider;
  capabilities: CatalogCapabilities;
  supported_parameters: string[];
  pricing: CatalogPricing;
  per_request_limits: null;
  free: true;
}

interface UpstreamModel {
  id?: unknown;
  name?: unknown;
  display_name?: unknown;
  description?: unknown;
  isFree?: unknown;
  pricing?: Record<string, unknown> | null;
  context_length?: unknown;
  max_completion_tokens?: unknown;
  created?: unknown;
  created_at?: unknown;
  release_date?: unknown;
  tool_call?: unknown;
  supports_tools?: unknown;
  reasoning?: unknown;
  supports_reasoning?: unknown;
  json_mode?: unknown;
  supports_json_mode?: unknown;
  parallel_tool_calls?: unknown;
  supports_parallel_tool_calls?: unknown;
  supported_parameters?: unknown;
  top_provider?: { context_length?: unknown; max_completion_tokens?: unknown } | null;
  architecture?: { input_modalities?: unknown; output_modalities?: unknown; tokenizer?: unknown; instruct_type?: unknown } | null;
  modalities?: { input?: unknown; output?: unknown } | null;
  limit?: { context?: unknown; output?: unknown } | null;
}

const MODALITIES = ["text", "image", "audio", "video", "pdf"];
const BASE_PARAMETERS = [
  "max_tokens",
  "temperature",
  "top_p",
  "stop",
  "stream",
  "stream_options",
  "tools",
  "tool_choice",
];
const ZERO_PRICING: CatalogPricing = { prompt: "0", completion: "0", request: "0", image: "0" };

export const DEFAULT_MAX_TOKENS = 8192;

const zero = (v: unknown): boolean => {
  if (v === undefined || v === null || v === "") return true;
  const n = Number.parseFloat(String(v));
  return Number.isFinite(n) && n === 0;
};

export function isFreeModel(m: UpstreamModel): boolean {
  if (!m || typeof m !== "object") return false;
  const id = typeof m.id === "string" ? m.id : "";
  const name = typeof m.name === "string" ? m.name : id;
  if (m.isFree === true) return true;
  const p = m.pricing ?? {};
  return zero(p.prompt) && zero(p.completion) && /free/i.test(name);
}

/** Canonical model key: lowercase, no provider prefix, no `-latest`/`-YYYYMMDD`, dots and underscores as dashes. */
export function canonicalId(id: string): string {
  let out = id.trim().toLowerCase();
  const slash = out.indexOf("/");
  if (slash >= 0) out = out.slice(slash + 1);
  let changed = true;
  while (changed && out) {
    changed = false;
    if (out.endsWith("-latest")) {
      out = out.slice(0, -"-latest".length);
      changed = true;
    }
    const dated = /-(\d{8})$/.exec(out);
    if (dated) {
      out = out.slice(0, dated.index);
      changed = true;
    }
  }
  return out.replace(/[._]/g, "-");
}

function strings(value: unknown, fallback: string[]): string[] {
  if (!Array.isArray(value)) return fallback;
  const out = value.filter((v): v is string => typeof v === "string");
  return out.length ? out : fallback;
}

function modalities(value: unknown, fallback: string[]): string[] {
  const list = strings(value, fallback).filter((v) => MODALITIES.includes(v));
  return list.length ? list : fallback;
}

function numberOrNull(value: unknown): number | null {
  const n = typeof value === "number" ? value : Number.parseFloat(String(value ?? ""));
  return Number.isFinite(n) ? n : null;
}

function epochSeconds(value: unknown): number {
  if (typeof value === "number" && Number.isFinite(value)) {
    if (value <= 0) return 0;
    return Math.floor(value > 1e11 ? value / 1000 : value);
  }
  if (typeof value === "string" && value.trim()) {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return epochSeconds(numeric);
    const parsed = Date.parse(value);
    if (Number.isFinite(parsed)) return Math.floor(parsed / 1000);
  }
  return 0;
}

function deriveParameters(capabilities: CatalogCapabilities, declared?: unknown): string[] {
  const derived = new Set(BASE_PARAMETERS);
  if (capabilities.reasoning) {
    derived.add("reasoning");
    derived.add("reasoning_effort");
  }
  if (capabilities.vision) derived.add("image_url");
  if (capabilities.json_mode) derived.add("response_format");
  if (Array.isArray(declared)) {
    const extras = declared.filter((v): v is string => typeof v === "string" && derived.has(v));
    return [...new Set(extras)].sort();
  }
  return [...derived].sort();
}

export function toCatalogModel(m: UpstreamModel): CatalogModel | null {
  if (typeof m.id !== "string" || !m.id) return null;
  const id = m.id;
  const slash = id.indexOf("/");
  const ownedBy = slash > 0 ? id.slice(0, slash) : "kilo";
  const contextLength = numberOrNull(m.context_length ?? m.top_provider?.context_length ?? m.limit?.context);
  const maxCompletion = numberOrNull(
    m.top_provider?.max_completion_tokens ?? m.max_completion_tokens ?? m.limit?.output,
  );
  const inputModalities = modalities(
    m.architecture?.input_modalities ?? m.modalities?.input,
    ["text"],
  );
  const outputModalities = modalities(
    m.architecture?.output_modalities ?? m.modalities?.output,
    ["text"],
  );
  const name = typeof m.name === "string" && m.name ? m.name : id;
  const capabilities: CatalogCapabilities = {
    tools: !(m.tool_call === false || m.supports_tools === false),
    vision: inputModalities.includes("image") || inputModalities.includes("pdf"),
    reasoning: m.reasoning === true || m.supports_reasoning === true,
    json_mode: m.json_mode === true || m.supports_json_mode === true,
    parallel_tool_calls: m.parallel_tool_calls === true || m.supports_parallel_tool_calls === true,
    streaming: true,
  };
  return {
    id,
    object: "model",
    created: epochSeconds(m.created ?? m.release_date ?? m.created_at),
    owned_by: ownedBy,
    root: id,
    parent: null,
    name,
    display_name: name,
    description: typeof m.description === "string" ? m.description : "",
    context_length: contextLength,
    max_completion_tokens: maxCompletion,
    architecture: {
      input_modalities: inputModalities,
      output_modalities: outputModalities,
      tokenizer: typeof m.architecture?.tokenizer === "string" ? m.architecture.tokenizer : null,
      instruct_type: typeof m.architecture?.instruct_type === "string" ? m.architecture.instruct_type : null,
    },
    top_provider: {
      context_length: contextLength,
      max_completion_tokens: maxCompletion,
      is_moderated: false,
    },
    capabilities,
    supported_parameters: deriveParameters(capabilities, m.supported_parameters),
    pricing: { ...ZERO_PRICING },
    per_request_limits: null,
    free: true,
  };
}

function dataArray(payload: unknown): unknown[] {
  if (Array.isArray(payload)) return payload;
  if (payload && typeof payload === "object" && "data" in payload) {
    const data = payload.data;
    if (Array.isArray(data)) return data;
  }
  return [];
}

interface MetaEntry {
  context_length?: number;
  max_completion_tokens?: number;
  capabilities?: Partial<CatalogCapabilities>;
}

let metaWarned = false;

function readModelMeta(): Record<string, MetaEntry> {
  const raw = process.env.MODEL_META;
  if (!raw || !raw.trim()) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("not an object");
    return parsed as Record<string, MetaEntry>;
  } catch {
    if (!metaWarned) {
      metaWarned = true;
      console.warn("MODEL_META is not valid JSON; ignoring overrides");
    }
    return {};
  }
}

function applyMeta(model: CatalogModel, meta: Record<string, MetaEntry>): CatalogModel {
  const entry = Object.keys(meta).find(
    (key) => key === model.id || canonicalId(key) === canonicalId(model.id),
  );
  const patch = entry === undefined ? undefined : meta[entry];
  if (!patch) return model;
  const context = typeof patch.context_length === "number" ? patch.context_length : model.context_length;
  const maxOut =
    typeof patch.max_completion_tokens === "number"
      ? patch.max_completion_tokens
      : model.max_completion_tokens;
  const capabilities: CatalogCapabilities = patch.capabilities
    ? { ...model.capabilities, ...patch.capabilities }
    : model.capabilities;
  return {
    ...model,
    context_length: context,
    max_completion_tokens: maxOut,
    top_provider: { context_length: context, max_completion_tokens: maxOut, is_moderated: false },
    capabilities,
    supported_parameters: deriveParameters(capabilities),
  };
}

/** Rows are scored so dedupe keeps the most informative spelling of a model. */
function richness(model: CatalogModel): number {
  const caps = model.capabilities;
  const flags = [caps.tools, caps.vision, caps.reasoning, caps.json_mode, caps.parallel_tool_calls];
  return (
    (model.context_length !== null ? 1 : 0) +
    (model.max_completion_tokens !== null ? 1 : 0) +
    flags.filter(Boolean).length
  );
}

function prefer(a: CatalogModel, b: CatalogModel): CatalogModel {
  const ra = richness(a);
  const rb = richness(b);
  if (ra !== rb) return ra > rb ? a : b;
  if (a.id.length !== b.id.length) return a.id.length < b.id.length ? a : b;
  return a.id < b.id ? a : b;
}

function findModel(models: CatalogModel[], id: unknown): CatalogModel | null {
  if (typeof id !== "string" || !id) return null;
  const exact = models.find((m) => m.id === id);
  if (exact) return exact;
  const canonical = canonicalId(id);
  const canonicalMatch = models.find((m) => canonicalId(m.id) === canonical);
  if (canonicalMatch) return canonicalMatch;
  const lower = id.toLowerCase();
  return (
    models.find(
      (m) => m.name.toLowerCase() === lower || m.display_name.toLowerCase() === lower,
    ) ?? null
  );
}

export function clampMaxTokens(
  models: CatalogModel[],
  bodyText: string,
): { text: string; model: CatalogModel | null; clamped: boolean } | null {
  let body: unknown;
  try {
    body = JSON.parse(bodyText);
  } catch {
    return null;
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) {
    return { text: bodyText, model: null, clamped: false };
  }
  const record = body as Record<string, unknown>;
  const model = findModel(models, record.model);
  const declared = model?.max_completion_tokens ?? DEFAULT_MAX_TOKENS;
  const usedKey =
    record.max_completion_tokens !== undefined
      ? "max_completion_tokens"
      : record.max_tokens !== undefined
        ? "max_tokens"
        : null;
  if (!usedKey) return { text: bodyText, model, clamped: false };
  const raw = record[usedKey];
  const requested =
    typeof raw === "number" && Number.isFinite(raw)
      ? raw
      : typeof raw === "string" && raw.trim() !== "" && Number.isFinite(Number(raw))
        ? Number(raw)
        : null;
  if (requested === null) return { text: bodyText, model, clamped: false };
  const effective = Math.min(requested, declared);
  if (effective === requested) return { text: bodyText, model, clamped: false };
  const copy: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(record)) copy[key] = value;
  copy[usedKey] = effective;
  return { text: JSON.stringify(copy), model, clamped: true };
}

export class Catalog {
  private models: CatalogModel[] | null = null;
  private total = 0;
  private fetchedAt = 0;
  private lastError: string | null = null;
  private inflight: Promise<CatalogModel[]> | null = null;

  // Plain fields, assigned in the constructor: Node's type stripping rejects
  // TypeScript parameter properties, and this file must run under both runtimes.
  private readonly upstream: string;
  private readonly ttlMs: number;
  private readonly fetchImpl: typeof fetch;

  constructor(upstream: string, ttlMs: number, fetchImpl: typeof fetch = fetch) {
    this.upstream = upstream;
    this.ttlMs = ttlMs;
    this.fetchImpl = fetchImpl;
  }

  get url(): string {
    return `${this.upstream}/models`;
  }

  /**
   * AI Gateway answers the catalog under its client-API prefix
   * (`<host>/api/v1/models`), so a base without the version segment 404s on
   * `<base>/models`. Keep the direct URL first -- that is what every existing
   * deployment and test expects -- and fall back once to the versioned path.
   */
  private get fallbackUrl(): string | null {
    if (this.upstream.endsWith("/v1")) return null;
    return `${this.upstream}/v1/models`;
  }

  get loaded(): boolean {
    return this.models !== null;
  }

  get error(): string | null {
    return this.lastError;
  }

  status(): { loaded: boolean; count: number; total: number; fetched_at: number; error: string | null; age_ms: number } {
    return {
      loaded: this.models !== null,
      count: this.models?.length ?? 0,
      total: this.total,
      fetched_at: this.fetchedAt,
      error: this.lastError,
      age_ms: this.fetchedAt ? Date.now() - this.fetchedAt : 0,
    };
  }

  /** Cached list, or an empty list when the first fetch has not happened. */
  current(): CatalogModel[] {
    return this.models ?? [];
  }

  /** Resolve by exact id, then canonical id, then case-insensitive name. */
  get(id: string): CatalogModel | null {
    return findModel(this.models ?? [], id);
  }

  /** Every routable id: exact ids, friendly names and canonical forms. */
  ids(): string[] {
    const out = new Set<string>();
    for (const model of this.models ?? []) {
      out.add(model.id);
      if (model.name) out.add(model.name);
      if (model.display_name && model.display_name !== model.name) out.add(model.display_name);
      out.add(canonicalId(model.id));
    }
    return [...out];
  }

  async load(force = false): Promise<CatalogModel[]> {
    if (!force && this.models && Date.now() - this.fetchedAt < this.ttlMs) return this.models;
    if (this.inflight) return this.inflight;
    this.inflight = this.fetchCatalog().finally(() => {
      this.inflight = null;
    });
    return this.inflight;
  }

  private async fetchCatalog(): Promise<CatalogModel[]> {
    try {
      const init = {
        headers: { accept: "application/json" },
        signal: AbortSignal.timeout(30_000),
      };
      let res = await this.fetchImpl(this.url, init);
      const fallback = this.fallbackUrl;
      if (res.status === 404 && fallback !== null) res = await this.fetchImpl(fallback, init);
      if (!res.ok) throw new Error(`Kilo models API HTTP ${res.status}`);
      const payload: unknown = await res.json();
      const data = dataArray(payload);
      const all = data.filter((v): v is UpstreamModel => Boolean(v) && typeof v === "object");
      const free = all.filter(isFreeModel);
      const meta = readModelMeta();
      const mapped = free
        .map(toCatalogModel)
        .filter((m): m is CatalogModel => m !== null)
        .map((m) => applyMeta(m, meta));
      const byCanonical = new Map<string, CatalogModel>();
      for (const model of mapped) {
        const key = canonicalId(model.id);
        const existing = byCanonical.get(key);
        byCanonical.set(key, existing ? prefer(existing, model) : model);
      }
      const catalog = [...byCanonical.values()].sort((a, b) => a.id.localeCompare(b.id));
      this.models = catalog;
      this.total = all.length;
      this.fetchedAt = Date.now();
      this.lastError = null;
      return catalog;
    } catch (err) {
      this.lastError = err instanceof Error ? err.message : String(err);
      if (this.models) return this.models;
      throw err;
    }
  }
}
