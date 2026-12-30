// kilo_proxyfilter.ts — probe ip.ooyyh.cc.cd candidates against the Kilo Gateway
// anonymous free-model endpoint using Bun's fetch `proxy` option (the same path
// the gateway itself uses), and write EGRESS_PROXIES=... for kilo-gateway.
//
// Usage: bun kilo_proxyfilter.ts [--max 120] [--conc 80] [--timeout 20000]

const SOURCES = [
  "https://ip.ooyyh.cc.cd/api/v1/web.txt",
  "https://ip.ooyyh.cc.cd/api/v1/https.txt",
];
const PROBE_URL = "https://api.kilo.ai/api/gateway/chat/completions";
const OUT_ENV = "/opt/kilo-gateway/proxies.env";
const OUT_LIST = "/opt/kilo-gateway/proxies.txt";

const args = process.argv.slice(2);
function arg(name: string, def: string): string {
  const i = args.indexOf("--" + name);
  return i >= 0 && args[i + 1] ? args[i + 1] : def;
}
const MAX = parseInt(arg("max", "120"), 10);
const MIN = parseInt(arg("min", "10"), 10);
const CONC = parseInt(arg("conc", "80"), 10);
const TIMEOUT = parseInt(arg("timeout", "20000"), 10);

async function loadCandidates(): Promise<string[]> {
  const seen = new Set<string>();
  for (const src of SOURCES) {
    try {
      const res = await fetch(src, { signal: AbortSignal.timeout(30_000) });
      if (!res.ok) {
        console.error(`[kfilter] source ${src} HTTP ${res.status}`);
        continue;
      }
      const text = await res.text();
      let added = 0;
      for (const raw of text.split("\n")) {
        let line = raw.trim();
        if (!line || line.startsWith("#")) continue;
        if (!line.includes("://")) line = "http://" + line;
        // Bun's fetch proxy option handles HTTP(S) CONNECT proxies.
        if (!/^https?:\/\//i.test(line)) continue;
        if (!seen.has(line)) {
          seen.add(line);
          added++;
        }
      }
      console.error(`[kfilter] ${src}: +${added} (total ${seen.size})`);
    } catch (e) {
      console.error(`[kfilter] source ${src} failed: ${e}`);
    }
  }
  return [...seen];
}

const BODY = JSON.stringify({
  model: "kilo-auto/free",
  messages: [{ role: "user", content: "Reply with OK only." }],
  max_tokens: 64,
  stream: false,
});

async function probe(proxy: string): Promise<{ ok: boolean; ms: number; note: string }> {
  const t0 = Date.now();
  try {
    const res = await fetch(PROBE_URL, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: BODY,
      // @ts-expect-error Bun extension
      proxy,
      signal: AbortSignal.timeout(TIMEOUT),
    });
    const text = await res.text();
    const ms = Date.now() - t0;
    if (res.status !== 200) return { ok: false, ms, note: `HTTP ${res.status} ${text.slice(0, 80)}` };
    const j = JSON.parse(text);
    const msg = j?.choices?.[0]?.message;
    const textOut = (msg?.content ?? "") + (msg?.reasoning ?? "");
    if (msg && typeof textOut === "string" && textOut.trim() !== "") return { ok: true, ms, note: "ok" };
    return { ok: false, ms, note: "empty " + text.slice(0, 80) };
  } catch (e) {
    return { ok: false, ms: Date.now() - t0, note: String(e).slice(0, 100) };
  }
}

async function main() {
  const cands = await loadCandidates();
  if (!cands.length) {
    console.error("[kfilter] no candidates");
    process.exit(1);
  }
  const t0 = Date.now();
  const results: { proxy: string; ms: number }[] = [];
  let idx = 0;
  const workers: Promise<void>[] = [];
  for (let w = 0; w < CONC; w++) {
    workers.push(
      (async () => {
        while (true) {
          const my = idx++;
          if (my >= cands.length) return;
          const proxy = cands[my];
          const r = await probe(proxy);
          if (r.ok) results.push({ proxy, ms: r.ms });
        }
      })(),
    );
  }
  await Promise.all(workers);
  results.sort((a, b) => a.ms - b.ms);
  const keep = results.slice(0, MAX).map((r) => r.proxy);
  console.error(`[kfilter] ${keep.length}/${cands.length} kilo-anon working in ${((Date.now() - t0) / 1000).toFixed(1)}s`);
  for (const r of results.slice(0, 10)) console.error(`[kfilter] ${r.proxy} ${r.ms}ms`);
  if (keep.length < MIN) {
    console.error(`[kfilter] only ${keep.length} working (< ${MIN}) — keeping previous output`);
    process.exit(2);
  }
  await Bun.write(OUT_LIST, keep.join("\n") + "\n");
  const stamp = new Date().toISOString();
  await Bun.write(
    OUT_ENV,
    `# generated ${stamp} — ${keep.length}/${cands.length} kilo-anon working\nEGRESS_PROXIES=${keep.join(",")}\n`,
  );
}

await main();
