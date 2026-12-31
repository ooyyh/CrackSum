// Upstream credential pool: round-robin rotation with three distinct failure
// regimes — rate limit (short cooldown), period cap (long cooldown) and a dead
// credential (terminal) — instead of one flat "benched" timer.
//
// Why it matters here: the gateway serves Kilo's free tier, which is throttled
// per upstream credential. One key burns out fast under an agentic client, so
// the pool spreads load and benches a key the upstream rejects, instead of
// surfacing that rejection downstream.
//
// The pool is additive to the tier model:
//   * callers with their own `sk-…` Kilo key always win — that key is used.
//   * otherwise a pooled key is picked; when every pooled key is unavailable
//     (i.e. "all logins hit quota"), the request falls through to the anonymous
//     tier, which egresses through WARP.
//
// Conflating the three regimes is the bug this file exists to avoid: a merely
// rate-limited key recovers in ~60 s, a key that burned its monthly cap must
// not be retried until the period resets, and a revoked key must never be
// presented again (`dead` is terminal — retrying a 401 is how a pool turns one
// bad credential into a thundering herd).

import {
  existsSync,
  readFileSync,
  writeFileSync,
  chmodSync,
  mkdirSync,
  renameSync,
  rmSync,
} from "node:fs";
import { createHash } from "node:crypto";
import { homedir } from "node:os";
import { dirname } from "node:path";

/** Default RPM cooldown, and the floor for any `cooling` transition. */
const RPM_COOLDOWN_MS = 60_000;
/** `upstream_error` base cooldown; §7 caps its exponential at 300 s. */
const UPSTREAM_COOLDOWN_MS = 30_000;
const UPSTREAM_COOLDOWN_CAP_MS = 300_000;
/** `exhausted` fallback when neither a header nor a body names the reset. */
const PERIOD_FALLBACK_MS = 24 * 60 * 60 * 1000;
/** `exhausted` is never shorter than this — a reset is authoritative. */
const PERIOD_FLOOR_MS = 60 * 60 * 1000;
/** A `Retry-After` at or above this means "period cap", not "slow down". */
const LONG_RETRY_AFTER_S = 3600;
/** Probation: consecutive same-class failures multiply the cooldown, cap 8×. */
const PROBATION_AFTER = 3;
const PROBATION_MAX_FACTOR = 8;
/** `policy_block` cooldown: a region/WAF/IP refusal, not the credential itself. */
const POLICY_COOLDOWN_MS = 24 * 60 * 60 * 1000;

/**
 * Body signals that a 429 is a spent period allowance, not a throttle. The
 * words are per-period on purpose: a plain "rate limit exceeded: requests per
 * minute" must stay `rate_limited`, so no bare `rate`/`limit` alternative.
 */
const CAP_BODY_RE =
  /quota|insufficient_quota|billing|credit|exhaust|per-?day|per-?month|per-?hour|free-models|daily limit|daily-limit|monthly/i;
/** A 403 that names the credential itself is terminal; anything else is policy. */
const AUTH_BODY_RE = /invalid_api_key|authentication_error|invalid key|revoked/i;

/**
 * Lifecycle of a pooled credential (§3).
 * - `serving`   eligible for rotation.
 * - `cooling`   RPM/concurrency refusal; short, self-clearing ETA.
 * - `exhausted` period cap; ETA is the authoritative reset.
 * - `dead`      credential/policy rejection; terminal, never eligible again.
 */
export type KeyState = "serving" | "cooling" | "exhausted" | "dead";

/** What the upstream told us, independent of the state it drives (§5). */
export type FailureClass =
  | "rate_limited"
  | "cap_exhausted"
  | "auth_dead"
  | "policy_block"
  | "upstream_error"
  | "none";

export interface KeyPoolState {
  key: string;
  /**
   * Stable opaque identifier (a short digest of the credential). A mask is for
   * display and can collide; this cannot, so the dashboard uses it to remove a
   * specific credential without ever handling the secret.
   */
  id: string;
  /** Seconds until the key is usable again; 0 when available or terminal. */
  cooldown_s: number;
  state: KeyState;
  /** Epoch ms when a `cooling`/`exhausted` key becomes eligible; null otherwise. */
  until: number | null;
  reason: string | null;
  consec_fail: number;
}

/** Per-credential bookkeeping, keyed by `keyId` and persisted as such. */
interface KeyRecord {
  state: KeyState;
  until: number | null;
  reason: string | null;
  consecFail: number;
  /** Last failure class, so probation only counts same-class repeats. */
  lastClass: FailureClass;
}

function servingRecord(): KeyRecord {
  return { state: "serving", until: null, reason: null, consecFail: 0, lastClass: "none" };
}

const FAILURE_CLASSES: readonly FailureClass[] = [
  "rate_limited",
  "cap_exhausted",
  "auth_dead",
  "policy_block",
  "upstream_error",
  "none",
];

/** Narrows a persisted value to the exported union; `null` for anything else. */
function asFailureClass(value: unknown): FailureClass | null {
  return typeof value === "string" && (FAILURE_CLASSES as readonly string[]).includes(value)
    ? (value as FailureClass)
    : null;
}

/** Narrows parsed JSON to a plain object; `null` for anything else. */
function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? Object.fromEntries(Object.entries(value))
    : null;
}

/** Short, stable, non-reversible identifier for a credential. */
export function keyId(key: string): string {
  return createHash("sha256").update(key).digest("hex").slice(0, 12);
}

/**
 * Deterministic ±10 % jitter, in `[0.90, 1.10]`.
 *
 * Deterministic per key on purpose: synchronised cooldowns recreate the burst
 * that caused them, but `Math.random()` makes the pool impossible to assert on.
 */
function jitterFactor(key: string): number {
  return 0.9 + (parseInt(keyId(key).slice(0, 8), 16) % 21) / 100;
}

function retryAfterSeconds(headers: Headers | null | undefined): number | null {
  const raw = headers?.get("retry-after");
  if (!raw) return null;
  const trimmed = raw.trim();
  if (/^\d+(\.\d+)?$/.test(trimmed)) return Number(trimmed);
  // The HTTP-date form is legal too.
  const at = Date.parse(trimmed);
  if (Number.isFinite(at)) return Math.max(0, (at - Date.now()) / 1000);
  return null;
}

/**
 * `x-ratelimit-remaining: 0` on a 429 means the allowance, not the RPM budget,
 * is spent — but only with a long reset, which `resetHeaderSeconds` supplies.
 */
function remainingIsZero(headers: Headers | null | undefined): boolean {
  const raw = headers?.get("x-ratelimit-remaining");
  return raw !== null && raw !== undefined && raw.trim() === "0";
}

/**
 * Reset distance from `x-ratelimit-reset`, in seconds from now. The header is
 * epoch seconds on most providers and a relative countdown on a few; values
 * below 1e9 are treated as relative.
 */
function resetHeaderSeconds(headers: Headers | null | undefined): number | null {
  const raw = headers?.get("x-ratelimit-reset");
  if (!raw) return null;
  const n = Number(raw.trim());
  if (!Number.isFinite(n) || n <= 0) return null;
  return n >= 1e9 ? Math.max(0, n - Date.now() / 1000) : n;
}

/** Pulls a period reset out of an error body, in epoch ms. */
function resetFromBody(body: string | null | undefined, now: number): number | null {
  if (!body) return null;
  for (const match of body.matchAll(
    /"?(?:resets?_at|reset_at|resetAt|resetsAt|resets?_in|reset_in|retry_after|retryAfter)"?\s*[:=]\s*"?([^",}\s]+)"?/gi,
  )) {
    const raw = match[1];
    if (/^\d+(\.\d+)?$/.test(raw)) {
      const n = Number(raw);
      if (n > 1e12) return n; // epoch milliseconds
      if (n > 1e9) return n * 1000; // epoch seconds
      return now + n * 1000; // relative seconds
    }
    const parsed = Date.parse(raw);
    if (Number.isFinite(parsed) && parsed > now) return parsed;
  }
  return null;
}

/**
 * Classifies an upstream result (§5).
 *
 * Order matters: a 429 is the ambiguous case, so it is split into a short
 * throttle and a spent period; a 400/404/422 must *never* penalise a key — that
 * is how a caller's malformed tool schema becomes a pool outage.
 */
export function classifyFailure(
  status: number,
  headers?: Headers | null,
  body?: string | null,
): FailureClass {
  if (status >= 200 && status < 300) return "none";
  if (status === 401) return "auth_dead";
  if (status === 402) return "cap_exhausted";
  if (status === 403) {
    // Only a body that names the credential is terminal. A bare 403, or one
    // about region/country/permission/WAF, is an exit or policy refusal: the
    // key may be perfectly healthy behind a different egress.
    const authBody = body !== null && body !== undefined && AUTH_BODY_RE.test(body);
    return authBody ? "auth_dead" : "policy_block";
  }
  if (status === 429) {
    const quota = body !== null && body !== undefined && CAP_BODY_RE.test(body);
    const longRetry = (retryAfterSeconds(headers) ?? 0) >= LONG_RETRY_AFTER_S;
    const spent = remainingIsZero(headers) && (resetHeaderSeconds(headers) ?? 0) >= LONG_RETRY_AFTER_S;
    return quota || longRetry || spent ? "cap_exhausted" : "rate_limited";
  }
  if (status >= 500) return "upstream_error";
  return "none";
}

export class UpstreamPool {
  private keys: string[];
  private cursor = 0;
  private readonly records = new Map<string, KeyRecord>();
  private readonly path: string | null;

  /**
   * @param keys   initial credentials (env `KILO_KEYS`, comma-separated)
   * @param path   keys file to persist to; `null` disables writes (Worker)
   */
  constructor(keys: string[] = [], path: string | null = null) {
    this.keys = [...new Set(keys.filter(Boolean))];
    this.path = path;
  }

  /** Loads `~/.kilo-gateway/keys.json`, the file the dashboard edits. */
  static fromDisk(file = defaultKeysPath()): UpstreamPool {
    const pool = new UpstreamPool([], file);
    if (existsSync(file)) {
      try {
        const parsed = asRecord(JSON.parse(readFileSync(file, "utf8")));
        const keys = parsed?.keys;
        if (Array.isArray(keys)) {
          pool.keys = [...new Set(keys.filter((k): k is string => typeof k === "string" && k !== ""))];
        }
        const states = asRecord(parsed?.states);
        if (states) pool.restoreStates(states);
      } catch (err) {
        // A truncated file still contains recognisable keys; salvage them rather
        // than starting with none, which would silently drop every credential.
        const salvaged = salvageKeys(readFileSync(file, "utf8"));
        if (salvaged.length > 0) {
          pool.keys = salvaged;
          console.warn(
            `[kilo-gateway] ${file} was unreadable (${err instanceof Error ? err.message : err}); ` +
              `recovered ${salvaged.length} credential${salvaged.length === 1 ? "" : "s"}`,
          );
        } else {
          console.warn(`[kilo-gateway] ignoring unreadable ${file}:`, err instanceof Error ? err.message : err);
        }
      }
    }
    return pool;
  }

  /**
   * Boot recovery (§3): a future `until` survives the restart, a past one turns
   * the key back into `serving`, and `dead` is terminal forever.
   */
  private restoreStates(states: Record<string, unknown>): void {
    const now = Date.now();
    for (const key of this.keys) {
      const id = keyId(key);
      const raw = states[id];
      if (typeof raw !== "object" || raw === null) continue;
      const entry = raw as Record<string, unknown>;
      const state = entry.state;
      if (state !== "serving" && state !== "cooling" && state !== "exhausted" && state !== "dead") continue;
      const until = typeof entry.until === "number" && Number.isFinite(entry.until) ? entry.until : null;
      const reason = typeof entry.reason === "string" ? entry.reason : null;
      const consecFail =
        typeof entry.consec_fail === "number" && Number.isFinite(entry.consec_fail)
          ? Math.max(0, Math.trunc(entry.consec_fail))
          : 0;
      // `last_class` is optional: files written before it existed default to
      // `none`, which simply restarts probation instead of failing the load.
      const lastClass = asFailureClass(entry.last_class) ?? "none";
      if (state === "dead") {
        this.records.set(id, {
          state: "dead",
          until: null,
          reason,
          consecFail,
          lastClass: lastClass === "none" ? "auth_dead" : lastClass,
        });
        continue;
      }
      if ((state === "cooling" || state === "exhausted") && until !== null && until > now) {
        this.records.set(id, { state, until, reason, consecFail, lastClass });
      } else {
        // Past reset, or `serving`: eligible again, probation counter retained.
        this.records.set(id, { state: "serving", until: null, reason: null, consecFail, lastClass });
      }
    }
  }

  get size(): number {
    return this.keys.length;
  }

  /** The record for a key; an absent record means "pristine, serving". */
  private recordOf(key: string): KeyRecord {
    return this.records.get(keyId(key)) ?? servingRecord();
  }

  /**
   * Flips `cooling`/`exhausted` keys whose timer has elapsed back to `serving`.
   * `consecFail` is deliberately retained: recovery is a probe, and a canary
   * that fails the same way must double the cooldown instead of starting over.
   */
  private refresh(now = Date.now()): void {
    for (const record of this.records.values()) {
      if ((record.state === "cooling" || record.state === "exhausted") && record.until !== null && record.until <= now) {
        record.state = "serving";
        record.until = null;
        record.reason = null;
      }
    }
  }

  /** Keys that can serve right now. */
  available(): string[] {
    this.refresh();
    return this.keys.filter((key) => this.recordOf(key).state === "serving");
  }

  /** True when the pool is non-empty and nothing can serve (§11). */
  allBenched(): boolean {
    return this.size > 0 && this.available().length === 0;
  }

  /**
   * Next usable key, round-robin over the eligible set ordered by a stable hash
   * of `keyId`, so the rotation does not churn as keys are added or removed.
   */
  next(): string | null {
    const eligible = this.available();
    if (eligible.length === 0) return null;
    // Stable hash of `keyId` (fixed-width hex sorts as its numeric value), so
    // ordering does not churn as keys are added or removed.
    const ordered = [...eligible].sort((a, b) => keyId(a).localeCompare(keyId(b)));
    return ordered[this.cursor++ % ordered.length];
  }

  /**
   * Earliest future recovery across `cooling`/`exhausted`, or `null` when
   * nothing recovers (everything `dead`, or the pool is empty). `dead` is
   * excluded on purpose: it would otherwise report a bogus ETA forever.
   */
  retryAt(): number | null {
    const now = Date.now();
    this.refresh(now);
    let earliest: number | null = null;
    for (const record of this.records.values()) {
      if ((record.state !== "cooling" && record.state !== "exhausted") || record.until === null) continue;
      if (record.until <= now) continue;
      if (earliest === null || record.until < earliest) earliest = record.until;
    }
    return earliest;
  }

  /** Benches a key with a short cooldown; defaults to the 60 s RPM floor. */
  coolDown(key: string, ms = RPM_COOLDOWN_MS): void {
    const id = keyId(key);
    const record = this.records.get(id) ?? servingRecord();
    record.state = "cooling";
    record.until = Date.now() + Math.max(1, ms * jitterFactor(key));
    record.reason = "rate_limited";
    this.records.set(id, record);
    this.save();
  }

  /** Returns a key to `serving` and forgets its failure history. */
  reset(key: string): void {
    const target = this.keys.includes(key) ? key : this.keys.find((candidate) => keyId(candidate) === key);
    if (target === undefined) return;
    this.records.set(keyId(target), servingRecord());
    this.save();
  }

  /**
   * Applies an upstream result to a pooled credential.
   *
   * `key === null` is a no-op: the request did not spend a pooled credential,
   * so there is nothing to penalise. The two-argument form (`headers` and
   * `body` omitted) is the historical `proxy.ts` signature and still works.
   */
  observe(
    status: number,
    key: string | null,
    evidence?: { headers?: Headers | null; body?: string | null },
  ): FailureClass {
    if (!key) return "none";
    const cls = classifyFailure(status, evidence?.headers, evidence?.body);
    const id = keyId(key);
    const existing = this.records.get(id);
    const now = Date.now();

    if (cls === "none") {
      if (status < 200 || status >= 300) return "none"; // 400/404/422: no penalty
      // A success is a recovery: clear the failure record, but never resurrect
      // `dead` — the upstream already said that credential is gone.
      if (existing === undefined || existing.state === "dead") return "none";
      if (existing.state === "serving" && existing.consecFail === 0 && existing.until === null && existing.reason === null) {
        return "none";
      }
      this.records.set(id, servingRecord());
      this.save();
      return "none";
    }

    const record = existing ?? servingRecord();
    if (record.state === "dead") return cls; // terminal: never transition again

    const sameClass = record.lastClass === cls;
    const consecFail = sameClass ? record.consecFail + 1 : 1;
    const probation = sameClass && consecFail > PROBATION_AFTER
      ? Math.min(PROBATION_MAX_FACTOR, 2 ** (consecFail - PROBATION_AFTER))
      : 1;

    let state: KeyState;
    let until: number | null;
    if (cls === "auth_dead") {
      state = "dead";
      until = null;
    } else if (cls === "cap_exhausted") {
      state = "exhausted";
      until = this.exhaustedUntil(evidence, now);
    } else if (cls === "rate_limited") {
      const retry = retryAfterSeconds(evidence?.headers) ?? 0;
      const base = Math.max(RPM_COOLDOWN_MS, retry * 1000);
      state = "cooling";
      until = now + base * probation * jitterFactor(key);
    } else if (cls === "policy_block") {
      // Not the credential's fault: bench it long enough that a region/WAF/IP
      // block cannot make the pool re-probe the same refusal every minute.
      state = "cooling";
      until = now + POLICY_COOLDOWN_MS;
    } else {
      // `upstream_error`: §7 is 30 s, doubling on repeats, hard-capped at 300 s.
      const base = Math.min(UPSTREAM_COOLDOWN_CAP_MS, UPSTREAM_COOLDOWN_MS * probation);
      state = "cooling";
      until = now + base * jitterFactor(key);
    }

    this.records.set(id, { state, until, reason: cls, consecFail, lastClass: cls });
    this.save();
    return cls;
  }

  /**
   * The authoritative period reset, in epoch ms (§7 / assignment order):
   * a `Retry-After` of at least an hour, else a reset timestamp in the body,
   * else 24 h — and never less than an hour, and never jittered.
   */
  private exhaustedUntil(
    evidence?: { headers?: Headers | null; body?: string | null },
    now = Date.now(),
  ): number {
    const retry = retryAfterSeconds(evidence?.headers);
    let until: number | null = null;
    if (retry !== null && retry >= LONG_RETRY_AFTER_S) {
      until = now + retry * 1000;
    } else {
      const reset = resetHeaderSeconds(evidence?.headers);
      until = reset !== null && reset >= LONG_RETRY_AFTER_S
        ? now + reset * 1000
        : resetFromBody(evidence?.body, now);
    }
    if (until === null) until = now + PERIOD_FALLBACK_MS;
    return Math.max(until, now + PERIOD_FLOOR_MS);
  }

  state(): KeyPoolState[] {
    const now = Date.now();
    this.refresh(now);
    return this.keys.map((key) => {
      const record = this.recordOf(key);
      const active = record.state === "cooling" || record.state === "exhausted";
      return {
        key: maskKey(key),
        id: keyId(key),
        cooldown_s: active && record.until !== null ? Math.max(0, Math.round((record.until - now) / 1000)) : 0,
        state: record.state,
        until: active ? record.until : null,
        reason: record.state === "serving" ? null : record.reason,
        consec_fail: record.consecFail,
      };
    });
  }

  /**
   * Adds a credential. Deliberately does NOT bench it: the user just supplied
   * it and expects the next call to use it. Only an upstream rejection benches.
   */
  add(key: string): boolean {
    const trimmed = key.trim();
    if (!trimmed || this.keys.includes(trimmed)) return false;
    this.keys.push(trimmed);
    this.records.delete(keyId(trimmed));
    this.save();
    return true;
  }

  /**
   * Removes one credential, by full key or by the masked form the dashboard
   * shows.
   *
   * A mask is a display convenience, not an identity: two keys can share one.
   * When a mask matches several keys the removal is refused rather than
   * deleting all of them, and the caller is told to send the full key.
   *
   * @returns `"removed"`, `"not_found"`, or `"ambiguous"`.
   */
  remove(key: string): "removed" | "not_found" | "ambiguous" {
    // An opaque id identifies exactly one credential; full keys do too.
    const byId = this.keys.find((candidate) => keyId(candidate) === key);
    if (byId !== undefined) {
      this.keys = this.keys.filter((candidate) => candidate !== byId);
      this.records.delete(keyId(byId));
      this.save();
      return "removed";
    }
    const exact = this.keys.indexOf(key);
    if (exact >= 0) {
      this.keys.splice(exact, 1);
      this.records.delete(keyId(key));
      this.save();
      return "removed";
    }
    const matches = this.keys.filter((candidate) => maskKey(candidate) === key);
    if (matches.length === 0) return "not_found";
    if (matches.length > 1) return "ambiguous";
    this.keys = this.keys.filter((candidate) => candidate !== matches[0]);
    this.records.delete(keyId(matches[0]));
    this.save();
    return "removed";
  }

  /**
   * Writes atomically: a temp file in the same directory, then `rename`.
   *
   * A direct truncating write leaves a partial file if the process dies
   * mid-write, and this file is the only store of the credentials — losing it
   * silently is worse than failing loudly. `rename` is atomic within a
   * filesystem, so a reader sees either the old file or the new one.
   *
   * State keys are always `keyId` digests, never raw credentials.
   */
  private save(): void {
    if (!this.path) return; // Worker mode: no filesystem
    const states: Record<
      string,
      { state: KeyState; until: number | null; reason: string | null; consec_fail: number; last_class: FailureClass }
    > = {};
    for (const key of this.keys) {
      const record = this.records.get(keyId(key));
      if (record === undefined) continue;
      states[keyId(key)] = {
        state: record.state,
        until: record.until,
        reason: record.reason,
        consec_fail: record.consecFail,
        last_class: record.lastClass,
      };
    }
    const temp = `${this.path}.tmp`;
    try {
      mkdirSync(dirname(this.path), { recursive: true });
      writeFileSync(temp, `${JSON.stringify({ keys: this.keys, states }, null, 2)}\n`, { mode: 0o600 });
      chmodSync(temp, 0o600);
      renameSync(temp, this.path);
    } catch (err) {
      console.error("[kilo-gateway] could not persist upstream keys:", err);
      try {
        rmSync(temp, { force: true });
      } catch {
        /* the temp file is disposable */
      }
    }
  }
}

/**
 * Extracts complete credential-looking string literals from a damaged file.
 *
 * Only matches a *closed* quoted literal, so a value cut in half by a crash is
 * dropped rather than restored as a corrupt key.
 */
export function salvageKeys(text: string): string[] {
  const found = new Set<string>();
  for (const match of text.matchAll(/"((?:sk|pk|kg)-[^"\\]{4,})"/g)) {
    found.add(match[1]);
  }
  return [...found];
}

/** `sk-abc…wxyz` — enough to identify a key, not enough to use it. */
export function maskKey(key: string): string {
  if (key.length <= 10) return `${key.slice(0, 3)}…`;
  return `${key.slice(0, 6)}…${key.slice(-4)}`;
}

export function defaultKeysPath(): string {
  return `${homedir()}/.kilo-gateway/keys.json`;
}
