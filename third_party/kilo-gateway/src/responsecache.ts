// Exact-response cache: byte-identical requests are served without spending an
// upstream call. Two tiers — an in-memory LRU and a disk directory shared by
// every process pointed at the same DATA_DIR — keyed by a canonicalized hash of
// the request.
//
// Canonicalization sorts object keys and ignores whitespace plus the streaming
// knobs (`stream`, `stream_options`), so the same conversation hashes
// identically no matter which host serialized it. Only successful, non-stream
// completions are cached: a streamed answer cannot be re-served byte-faithfully
// through this path, and an error may be transient.

import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export interface CacheEntry {
  status: number;
  contentType: string;
  body: string;
  storedAt: number;
}

export interface CacheStats {
  entries: number;
  bytes: number;
  hits: number;
  misses: number;
}

const IGNORED_FIELDS = new Set(["stream", "stream_options"]);
const MAX_ENTRY_BYTES = 1_000_000; // never cache a megabyte-sized body
const DEFAULT_MAX_ENTRIES = 256;
const DEFAULT_TTL_MS = 3_600_000;

/** Sorts object keys and drops the streaming knobs. */
export function canonicalize(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      if (IGNORED_FIELDS.has(key)) continue;
      out[key] = canonicalize((value as Record<string, unknown>)[key]);
    }
    return out;
  }
  return value;
}

export function cacheKey(model: string, body: unknown): string {
  const canonical = JSON.stringify({ model, body: canonicalize(body) });
  return createHash("sha256").update(canonical).digest("hex");
}

export class ResponseCache {
  private readonly dir: string | null;
  private readonly mem = new Map<string, CacheEntry>();
  private readonly maxEntries: number;
  private readonly ttlMs: number;
  private hits = 0;
  private misses = 0;

  constructor(opts: { dataDir?: string; maxEntries?: number; ttlMs?: number } = {}) {
    this.maxEntries = opts.maxEntries ?? DEFAULT_MAX_ENTRIES;
    this.ttlMs = opts.ttlMs ?? DEFAULT_TTL_MS;
    if (opts.dataDir) {
      this.dir = join(opts.dataDir, "response-cache");
      try {
        mkdirSync(this.dir, { recursive: true });
      } catch {
        this.dir = null; // a read-only DATA_DIR degrades to memory-only
      }
    } else {
      this.dir = null;
    }
  }

  /** Looks a key up: memory first, then disk. Expired entries are dropped. */
  get(key: string): CacheEntry | null {
    const now = Date.now();
    const mem = this.mem.get(key);
    if (mem) {
      if (now - mem.storedAt > this.ttlMs) {
        this.mem.delete(key);
      } else {
        // LRU refresh: re-insert so the oldest key is last.
        this.mem.delete(key);
        this.mem.set(key, mem);
        this.hits++;
        return mem;
      }
    }
    if (!this.dir) {
      this.misses++;
      return null;
    }
    try {
      const raw = readFileSync(join(this.dir, `${key}.json`), "utf8");
      const entry = JSON.parse(raw) as CacheEntry;
      if (now - entry.storedAt > this.ttlMs) {
        rmSync(join(this.dir, `${key}.json`), { force: true });
        this.misses++;
        return null;
      }
      this.mem.set(key, entry);
      this.trim();
      this.hits++;
      return entry;
    } catch {
      this.misses++;
      return null;
    }
  }

  /** Stores one response. Oversized or non-2xx bodies are refused. */
  put(key: string, entry: CacheEntry): void {
    if (entry.status < 200 || entry.status >= 300) return;
    if (entry.body.length > MAX_ENTRY_BYTES) return;
    this.mem.set(key, entry);
    this.trim();
    if (!this.dir) return;
    try {
      writeFileSync(join(this.dir, `${key}.json`), JSON.stringify(entry));
    } catch {
      // Disk write failure is non-fatal: the memory tier still holds it.
    }
  }

  /** Evicts the oldest keys past the in-memory cap. */
  private trim(): void {
    while (this.mem.size > this.maxEntries) {
      const oldest = this.mem.keys().next();
      if (oldest.done) break;
      this.mem.delete(oldest.value);
    }
  }

  /** Aggregate stats for /api/state. */
  stats(): CacheStats {
    let bytes = 0;
    for (const entry of this.mem.values()) bytes += entry.body.length;
    let entries = this.mem.size;
    if (this.dir) {
      try {
        const files = readdirSync(this.dir).filter((f) => f.endsWith(".json"));
        // The disk tier can outlive the process; report its size honestly.
        entries = Math.max(entries, files.length);
        const cutoff = Date.now() - this.ttlMs;
        for (const file of files) {
          const path = join(this.dir, file);
          try {
            bytes += statSync(path).size;
            if (statSync(path).mtimeMs < cutoff) rmSync(path, { force: true });
          } catch {
            // Lost a race with a concurrent eviction; ignore.
          }
        }
      } catch {
        // Unreadable cache dir counts as empty.
      }
    }
    return { entries, bytes, hits: this.hits, misses: this.misses };
  }
}
