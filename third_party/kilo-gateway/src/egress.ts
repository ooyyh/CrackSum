// Egress pool: send upstream traffic through rotating WARP exits.
//
// Each configured proxy is a `warp-minimal` instance (an HTTP CONNECT proxy
// whose pool already rotates on 429/403). The gateway adds the layer that
// matters for an agent: when the chosen exit answers 429 or 403, the request is
// retried on the *next* exit before a single byte reaches the client, so a rate
// limit inside the tunnel never surfaces downstream.
//
// Bun's fetch takes a `proxy` option per request and always dials a fresh
// CONNECT tunnel — no keep-alive reuse to fight — so a retry is genuinely a new
// egress address, not a replayed request on a poisoned connection.
//
// Callers that need their own exit ask for a **lane**: a stable slot index that
// maps to `proxies[lane % proxies.length]`. A lane does not touch the shared
// cursor, so concurrent requests spread across the pool instead of queueing
// behind one counter, and a request that hit an IP-level 429 can be retried on
// a fresh lane.

export interface EgressAttempt {
  /** Proxy URL, or "direct" when the request skipped the pool. */
  via: string;
  status: number;
  /** Set when the attempt failed before a usable response existed. */
  error?: string;
}

export interface EgressResponse {
  upstream: Response;
  via: string;
  attempts: EgressAttempt[];
  /**
   * Lane the request started on. Null only when the request never touched the
   * pool (`mode: "direct"` or no proxies); a lane request that ended on the
   * direct fallback still reports its lane so the caller can retry there.
   */
  lane: number | null;
  /** Attempts beyond the first: `attempts.length - 1`, clamped at 0. */
  rotated: number;
}

/** Which path an upstream call takes. */
export type EgressMode = "warp" | "direct";

/**
 * Statuses worth another exit. 429/403 are exit-specific rate limits; 502/503/
 * 504 are what a proxy itself returns when its tunnel is dead or its pool is
 * empty. A 4xx that the request caused (400, 401, 404, 422) is never retried.
 */
const ROTATE_STATUSES = new Set([429, 403, 502, 503, 504]);

export interface EgressOptions {
  proxies: string[];
  fetchImpl: typeof fetch;
  /**
   * Max exits tried per upstream call, including the first. Defaults to one
   * pass over the whole pool (`proxies.length`) so a lane walk can reach every
   * configured exit before the direct fallback. An explicit value is clamped to
   * `[1, proxies.length]`.
   */
  maxAttempts?: number;
  /**
   * When the pool cannot serve the request (every exit down, or the whole pool
   * rate-limited on the default budget), try once more without a proxy before
   * giving up. Default true: an agent should lose WARP, not the request.
   */
  directFallback?: boolean;
}

/**
 * Whether this runtime's `fetch` honours the non-standard `proxy` option.
 *
 * Bun does. Node's fetch (undici) has no `proxy` option and no importable
 * dispatcher, and it **silently ignores** an unknown one — so a proxy pool under
 * Node would appear configured while every request went out direct. Detecting
 * that up front is the difference between a degraded pool and a lie.
 */
export function proxySupported(): boolean {
  return typeof (globalThis as { Bun?: unknown }).Bun !== "undefined";
}

export class Egress {
  private readonly proxies: string[];
  private readonly fetchImpl: typeof fetch;
  private readonly maxAttempts: number;
  /** True when the caller pinned `maxAttempts` instead of taking the default. */
  private readonly explicitBudget: boolean;
  /** Round-robin cursor so concurrent callers spread across exits. */
  private cursor = 0;
  /**
   * Exit failure scores. They decay by half every 30 s so one bad minute does
   * not permanently demote a healthy exit — without decay the map only ever grew
   * and a recovered exit stayed last in rotation forever.
   */
  private readonly failures = new Map<string, number>();
  private lastDecay = Date.now();
  private static readonly DECAY_MS = 30_000;

  private readonly supported: boolean;
  private readonly directFallback: boolean;

  constructor(opts: EgressOptions) {
    this.proxies = opts.proxies;
    this.fetchImpl = opts.fetchImpl;
    this.supported = proxySupported();
    this.directFallback = opts.directFallback ?? true;
    this.explicitBudget = opts.maxAttempts !== undefined;
    const ceiling = Math.max(1, this.proxies.length);
    this.maxAttempts = Math.max(1, Math.min(opts.maxAttempts ?? ceiling, ceiling));
    if (this.proxies.length > 0 && !this.supported) {
      console.warn(
        `[kilo-gateway] EGRESS_PROXIES is set but this runtime ignores fetch's "proxy" option ` +
          `(${this.proxies.length} prox${this.proxies.length === 1 ? "y" : "ies"} unused). ` +
          `Run under Bun for WARP rotation, or unset EGRESS_PROXIES to silence this.`,
      );
    }
  }

  /** False when proxies are configured but this runtime cannot use them. */
  get enabled(): boolean {
    return this.proxies.length > 0 && this.supported;
  }

  /**
   * Next lane for a caller that wants its own exit (round-robin, monotonic
   * between wraps). Lanes are slot indices: `proxies[lane % proxies.length]`.
   * Advancing a lane advances the same cursor a plain `send` uses, so the two
   * styles interleave without colliding.
   */
  nextLane(): number {
    const n = this.proxies.length;
    if (n <= 0) return 0;
    const lane = this.cursor;
    this.cursor = (this.cursor + 1) % n;
    return lane;
  }

  status(): {
    enabled: boolean;
    proxies: string[];
    max_attempts: number;
    proxy_supported: boolean;
    warning?: string;
  } {
    return {
      enabled: this.enabled,
      proxies: [...this.proxies],
      max_attempts: this.maxAttempts,
      proxy_supported: this.supported,
      ...(this.proxies.length > 0 && !this.supported
        ? { warning: "This runtime ignores fetch's proxy option; egress is direct." }
        : {}),
    };
  }

  /**
   * Exits currently considered unhealthy, for the dashboard and Retry-After
   * decisions (pool.md §11). Sorted by failures descending; an exit drops out
   * once its score decays to zero.
   */
  unhealthy(): { via: string; failures: number }[] {
    this.decay();
    return [...this.failures]
      .filter(([, failures]) => failures > 0)
      .map(([via, failures]) => ({ via, failures }))
      .sort((a, b) => b.failures - a.failures);
  }

  /**
   * Forward one upstream call. Retries only when the failure is exit-specific
   * (429/403) or the proxy itself is unreachable — never on a 4xx/5xx that the
   * request itself caused, and never once a body has been handed to the caller.
   *
   * `mode: "direct"` bypasses the pool entirely, for callers that opted out of
   * WARP; it degrades to direct when no proxies are configured.
   *
   * Pass `lane` to start on a specific slot and walk forward from it without
   * touching the shared cursor. Omitting it keeps round-robin behaviour.
   */
  async send(
    url: string,
    init: RequestInit,
    mode: EgressMode = "warp",
    lane?: number,
  ): Promise<EgressResponse> {
    const attempts: EgressAttempt[] = [];
    if (mode === "direct" || !this.enabled) {
      const upstream = await this.fetchImpl(url, init);
      attempts.push({ via: "direct", status: upstream.status });
      return { upstream, via: "direct", attempts, lane: null, rotated: 0 };
    }

    const n = this.proxies.length;
    const slot = lane === undefined || !Number.isFinite(lane) ? null : Math.trunc(lane);
    const start = slot === null ? this.nextLane() : ((slot % n) + n) % n;
    const order = this.orderedFrom(start);
    const limit = Math.min(this.maxAttempts, order.length);
    let lastError: unknown = null;
    let exhaustedPool = false;

    for (let i = 0; i < limit; i++) {
      const via = order[i];
      let upstream: Response;
      try {
        upstream = await this.fetchImpl(url, this.withProxy(init, via));
      } catch (err) {
        if (init.signal?.aborted || (err instanceof Error && (err.name === "AbortError" || err.name === "TimeoutError"))) {
          throw err;
        }
        attempts.push({ via, status: 0, error: err instanceof Error ? err.message : String(err) });
        lastError = err;
        this.failures.set(via, (this.failures.get(via) ?? 0) + 1);
        continue;
      }
      if (ROTATE_STATUSES.has(upstream.status) && i + 1 < limit) {
        // Drain the discarded body so the socket is released, then rotate.
        attempts.push({ via, status: upstream.status });
        await upstream.body?.cancel().catch(() => {});
        this.failures.set(via, (this.failures.get(via) ?? 0) + 1);
        continue;
      }
      if (ROTATE_STATUSES.has(upstream.status) && this.directFallback && !this.explicitBudget) {
        // The default budget walks the whole pool; every exit refusing at the
        // exit level means the WARP addresses themselves are limited, so escape
        // to direct rather than hand the caller a pool-wide 429.
        attempts.push({ via, status: upstream.status });
        await upstream.body?.cancel().catch(() => {});
        this.failures.set(via, (this.failures.get(via) ?? 0) + 1);
        exhaustedPool = true;
        break;
      }
      attempts.push({ via, status: upstream.status });
      if (upstream.status < 500) this.failures.delete(via);
      return { upstream, via, attempts, lane: lane ?? start, rotated: Math.max(0, attempts.length - 1) };
    }

    // The pool could not serve the request (tunnels dead, or every exit
    // rate-limited on the full walk). Losing the tunnel must not become a
    // downstream error: retry once without a proxy, which is the difference
    // between "WARP restarted" and "the agent broke".
    if (this.directFallback) {
      try {
        const upstream = await this.fetchImpl(url, init);
        attempts.push({ via: "direct", status: upstream.status });
        console.warn(
          `[kilo-gateway] all ${this.proxies.length} egress exits failed${exhaustedPool ? " (rate-limited)" : ""}; served directly ` +
            `(${attempts.map((a) => `${a.via}:${a.status || a.error}`).join(" → ")})`,
        );
        return {
          upstream,
          via: "direct",
          attempts,
          lane: lane ?? start,
          rotated: Math.max(0, attempts.length - 1),
        };
      } catch (err) {
        attempts.push({ via: "direct", status: 0, error: err instanceof Error ? err.message : String(err) });
        lastError = err;
      }
    }

    // Direct failed too: surface the real transport error so the caller records
    // a true cause instead of a synthetic one.
    throw lastError ?? new Error("all egress exits failed");
  }

  /** Halve every failure score per elapsed decay window. */
  private decay(): void {
    const now = Date.now();
    const elapsed = now - this.lastDecay;
    if (elapsed < Egress.DECAY_MS) return;
    this.lastDecay = now;
    const halvings = Math.floor(elapsed / Egress.DECAY_MS);
    const factor = 0.5 ** halvings;
    for (const [proxy, score] of this.failures) {
      const next = Math.floor(score * factor);
      if (next <= 0) this.failures.delete(proxy);
      else this.failures.set(proxy, next);
    }
  }

  /**
   * Proxies in rotation order, starting at the cursor. Kept for the no-lane
   * path and as a read-only probe of the current ordering.
   */
  private order(): string[] {
    return this.orderedFrom(this.nextLane());
  }

  /** Proxies in rotation order, starting at slot `start`. */
  private orderedFrom(start: number): string[] {
    this.decay();
    const ordered = [...this.proxies.slice(start), ...this.proxies.slice(0, start)];
    // Stable sort keeps the round-robin order among equally healthy exits.
    return ordered.sort((a, b) => (this.failures.get(a) ?? 0) - (this.failures.get(b) ?? 0));
  }

  private withProxy(init: RequestInit, proxy: string): RequestInit {
    // `proxy` is a Bun extension to RequestInit; the DOM type does not model it.
    return { ...init, proxy } as RequestInit;
  }
}
