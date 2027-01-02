// node --test test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { addGraduate, addNew, almostPasses, buildMessage, newState, notePrice, passes, scamSigns, summarize, tick } from "./src/watcher.js";

const MINT = "Abcpump";
const report = (extra = {}) => ({ score: 1, risks: [], ...extra });
const whale = { name: "Single holder ownership", value: "36.0%", level: "warn" };
const pool = (extra = {}) => ({
  dexId: "pumpswap", baseToken: { address: MINT, symbol: "TOK" }, priceUsd: "0.00002", liquidity: { usd: 10000 }, marketCap: 20000,
  volume: { h1: 9000, h24: 9000 }, priceChange: { m5: 20, h1: 20, h6: 20 }, pairCreatedAt: 1e12,
  txns: { h1: { buys: 100, sells: 80 }, m5: { buys: 100, sells: 80 } }, ...extra,
});

function world(extra = {}) {
  const w = { time: 1e12, pools: [pool()], report: report(), price: 0.00002, search: [], sent: [], urls: [], saves: 0, status: {}, mints: [MINT, "So111"], ...extra };
  w.io = {
    now: () => w.time, save: async () => { w.saves++; }, send: async (m) => { w.sent.push(m); return "sent"; },
    fetch: async (url, opts) => {
      w.urls.push(url);
      const kind = url.includes("helius") ? "key" : url.includes("mainnet-beta") ? "rpc2" : url.includes("publicnode") ? "rpc" : url.includes("rugcheck") ? "rug" : url.includes("/tokens/v2/") ? "spare" : url.includes("jup.ag") ? "jup" : url.includes("/search") ? "search" : "dex";
      if (w.status[kind]) return new Response("", { status: w.status[kind] });
      if (!kind.startsWith("rpc") && kind !== "key") return Response.json({ spare: w.spare || [], rug: w.report, jup: { [MINT]: { usdPrice: w.price } }, search: { pairs: w.search }, dex: w.pools }[kind]);
      return Response.json({ result: JSON.parse(opts.body).method === "getTransaction" ? w.mints && { meta: { postTokenBalances: w.mints.map((mint) => ({ mint })) } }
        : [{ signature: "sig", err: null, blockTime: 1e9 - 5 }, { signature: "bad", err: {}, blockTime: 1e9 - 5 }, { signature: "old", err: null, blockTime: 1e9 - 4000 }] });
    },
  };
  return w;
}
const look = async (s, w, times = 1, step = 5000) => { for (let i = 0; i < times; i++) { await tick(s, w.io); w.time += step; } };

test("a clean graduate is alerted once, and saved before it is sent", async () => {
  const s = newState(), w = world();
  await look(s, w, 5);
  assert.equal(w.sent.length, 1);
  assert.ok(w.saves >= 1);
  assert.deepEqual(Object.keys(s.coins), [MINT]);
  const m = w.sent[0];
  assert.match(m.content, /^# 🌟 NO SCAM SIGNS FOUND 🌟\n🎓 GRADUATED \(HIGH RISK\): TOK on solana @everyone$/);
  assert.match(m.embeds[0].description, /Graduated 5 seconds ago, \$9\.00K traded since/);
  assert.match(m.embeds[0].description, /Target: \$0\.00002333 \(\+17%\)/);
  assert.match(m.embeds[0].url, /Abcpump$/);
});

test("coins with warnings are left to bot.py, and a selling whale is never forgotten", async () => {
  const s = newState(), w = world({ report: report({ risks: [whale] }) });
  await look(s, w, 3);
  w.report = report();
  await look(s, w, 10);
  assert.equal(w.sent.length, 0);
  assert.equal(s.coins[MINT].whale, 36);
  assert.deepEqual(s.coins[MINT].signs, ["A wallet that held 36% has been selling"]);
});

test("no alert without a scam check or after a crash", async () => {
  for (const extra of [{ status: { rug: 500 } }, { status: { rug: 404 } }, { price: 0.00001 }, { report: {} }]) {
    const w = world(extra);
    await look(newState(), w, 5);
    assert.equal(w.sent.length, 0, JSON.stringify(extra));
  }
});

test("a transaction that is not readable yet is tried again", async () => {
  const s = newState(), w = world({ mints: null });
  await look(s, w, 2);
  assert.equal(w.sent.length, 0);
  w.mints = [MINT];
  await look(s, w, 3);
  assert.equal(w.sent.length, 1);
});

test("a blocked site is paused and recorded, and nothing crashes", async () => {
  const s = newState(), w = world({ status: { rpc: 429, rpc2: 429 } });
  await look(s, w, 2, 1000);
  assert.equal(s.errors["blockchain A"].count, 1); // the second look waited
  assert.equal(s.rpcFailed, 1);
  const other = world({ status: { rpc: 429 } }); // one blocked site is not a problem
  await look(newState(), other, 1);
  assert.equal(other.sent.length, 1);
  w.time += 5000;
  w.status = {};
  await look(s, w, 4);
  assert.equal(w.sent.length, 1);
  for (const kind of ["dex", "jup", "search"]) await look(newState(), world({ status: { [kind]: 500 } }), 2);
});

test("our own key is used first, stays out of the saved state, and has backups", async () => {
  const s = newState(), w = world();
  w.io.key = "SECRET";
  await look(s, w, 2);
  assert.equal(w.sent.length, 1);
  assert.ok(w.urls.some((u) => u.endsWith("api-key=SECRET")) && !w.urls.some((u) => u.includes("publicnode")));
  const broken = world({ status: { key: 401 } }), b = newState();
  broken.io.key = "SECRET";
  await look(b, broken, 2);
  assert.equal(broken.sent.length, 1);
  const real = broken.io.fetch;
  broken.io.fetch = async (url, o) => { if (url.includes("SECRET")) throw new TypeError(`cannot reach ${url}`); return real(url, o); };
  await look(b, broken, 2);
  assert.equal(b.errors["blockchain key"].last, "TypeError");
  assert.ok(!JSON.stringify([s, b]).includes("SECRET"));
});

test("the live feed works without the blockchain sites", async () => {
  const s = newState(), w = world({ status: { rpc: 429, rpc2: 403 } });
  for (const bad of [undefined, "", "a b", "<x>"]) addGraduate(s, bad, w.time);
  addGraduate(s, MINT, w.time);
  await look(s, w, 1);
  assert.equal(w.sent.length, 1);
  addGraduate(s, MINT, w.time); // reported twice
  await look(s, w, 3);
  assert.equal(w.sent.length, 1);
  assert.deepEqual(Object.keys(s.coins), [MINT]);
});

test("Jupiter takes over when DexScreener refuses, without counting launchpad trades", async () => {
  const s = newState(), w = world({ status: { dex: 429, jup: 429 } });
  const row = (volume, buys, sells, usdPrice) => [{ id: MINT, symbol: "TOK", graduatedPool: "P", usdPrice, liquidity: 4500, mcap: 20000, createdAt: new Date(w.time - 6e5).toISOString(),
    stats5m: { numBuys: buys, numSells: sells }, stats1h: { buyVolume: volume / 2, sellVolume: volume / 2, numBuys: buys, numSells: sells } }];
  w.spare = row(50000, 900, 800, 0.00002);
  await look(s, w, 2);
  assert.equal(w.sent.length, 0); // 50K was traded, but all of it before graduating
  w.spare = row(56000, 960, 840, 0.000025);
  await look(s, w, 1);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].embeds[0].description, /\$6\.00K traded since/);
  assert.equal(s.coins[MINT].alert.by, "Jupiter");
  assert.equal(s.coins[MINT].early.max, 1.25);
});

test("one Jupiter request is enough, and it can pass a coin before DexScreener does", async () => {
  const s = newState(), w = world({ pools: [pool({ volume: { h1: 100, h24: 100 } })] });
  const row = (volume, buys, sells, usdPrice) => [{ id: MINT, symbol: "TOK", graduatedPool: "P", usdPrice, liquidity: 4500, mcap: 20000,
    stats5m: { numBuys: buys, numSells: sells }, stats1h: { buyVolume: volume, numBuys: buys, numSells: sells } }];
  w.spare = row(50000, 900, 800, 0.00002);
  await look(s, w, 2);
  assert.equal(w.sent.length, 0);
  w.spare = row(56000, 960, 840, 0.000025);
  await look(s, w, 1);
  assert.equal(w.sent.length, 1);
  assert.equal(w.urls.filter((u) => u.includes("/price/v3")).length, 0);
  assert.equal(w.urls.filter((u) => u.includes("/tokens/v2/")).length, 3);
});

test("a clean coin with a bigger namesake is sent with a warning and without the gold banner", async () => {
  const w = world({ search: [{ baseToken: { address: "X", symbol: "$tok" }, liquidity: { usd: 50000 } }] });
  await look(newState(), w, 5);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].content, /^. GRADUATED/u);
  assert.match(w.sent[0].embeds[0].description, /COPYCAT RISK: 1 bigger coin has this name\. Match the address!/);
});

const climber = (id, extra = {}) => ({ id, symbol: id, launchpad: "pump.fun", usdPrice: 0.000015, mcap: 15000,
  stats5m: { priceChange: 200, numBuys: 60, numSells: 20, buyVolume: 4000, sellVolume: 2000 }, stats1h: { priceChange: 200, numBuys: 60, numSells: 20 }, ...extra });

test("a new coin racing to graduation is posted once, seconds after it is made, without a ping", async () => {
  const s = newState(), w = world({ mints: null, spare: [climber("New1", { mcap: 4000 })] });
  addNew(s, "New1", w.time);
  await look(s, w, 2);
  assert.equal(w.sent.length, 0);
  w.spare = [climber("New1")];
  await look(s, w, 5);
  assert.equal(w.sent.length, 1);
  assert.equal(w.sent[0].content, "🔥 ABOUT TO GRADUATE (EXTREME RISK): New1 on solana");
  assert.deepEqual(w.sent[0].allowed_mentions, { parse: [] });
  assert.match(w.sent[0].embeds[0].description, /Worth \$15\.00K now, \$6\.00K traded in 5 minutes[^]*Made 10 seconds ago/);
  assert.equal(s.almost.New1.sent, "sent");
  w.spare = [climber("New1", { graduatedPool: "P", usdPrice: 0.00003 })];
  addGraduate(s, "New1", w.time);
  await look(s, w, 1);
  assert.equal(s.almost.New1.late.max, 2);
  assert.ok(!s.fresh.New1 && s.coins.New1); // it can still get its GRADUATED alert
});

test("no early post for scams, repeated names or coins that are not climbing", async () => {
  const s = newState(), w = world({ mints: null, report: report({ risks: [{ name: "Creator history of rugged tokens", level: "danger" }] }), spare: [climber("Bad")] });
  addNew(s, "Bad", w.time);
  await look(s, w, 4);
  assert.equal(w.sent.length, 0);
  w.report = report({ token: { supply: 100 }, insiderNetworks: [{ tokenAmount: 69 }] });
  await look(s, w, 4);
  assert.equal(w.sent.length, 0);
  w.report = report();
  w.spare = [climber("One", { symbol: "SAME" }), climber("Two", { symbol: "$same" })];
  for (const m of ["One", "Two"]) addNew(s, m, w.time);
  await look(s, w, 4);
  assert.equal(w.sent.length, 1);
  for (const change of [{ mcap: 5999 }, { mcap: 30001 }, { graduatedPool: "P" }, { launchpad: "stonkfun" }, { usdPrice: null }, { stats5m: {} },
    ...[{ priceChange: -1 }, { numBuys: 19, numSells: 10 }, { numSells: 2 }, { numSells: 56 }, { buyVolume: 900, sellVolume: 599 }, { numBuys: 700 }].map((x) => ({ stats5m: { ...climber("x").stats5m, ...x } }))])
    assert.ok(!almostPasses(climber("x", change)), JSON.stringify(change));
  assert.ok(almostPasses(climber("x")) && !almostPasses(undefined));
});

test("posted coins keep being tracked when many others are followed", async () => {
  const s = newState(), w = world({ mints: null, spare: [climber("Hit")] });
  addNew(s, "Hit", w.time);
  await look(s, w, 1);
  for (let i = 0; i < 60; i++) { addNew(s, `New${i}`, w.time); s.coins[`Grad${i}`] = { at: w.time - 20 * 60_000, seen: 0 }; }
  w.spare = [climber("Hit", { usdPrice: 0.00003 })];
  w.urls.length = 0;
  await look(s, w, 1);
  assert.ok(w.urls.find((u) => u.includes("/tokens/v2/")).includes("Hit"));
  assert.equal(s.almost.Hit.late.max, 2);
});

test("new coins that go nowhere are forgotten, and requests stay small", async () => {
  const s = newState(), w = world({ mints: null });
  for (let i = 0; i < 300; i++) addNew(s, `Dead${i}`, w.time);
  await look(s, w, 1);
  const url = w.urls.find((u) => u.includes("/tokens/v2/"));
  assert.ok(url.split(",").length <= 100);
  await look(s, w, 4, 60_000);
  assert.equal(Object.keys(s.fresh).length, 0);
});

test("rules", () => {
  const t = summarize([pool()], 1e12);
  assert.ok(passes(t));
  assert.ok(passes({ ...t, volume1: 1000, buys: 40, sells: 30 }));
  for (const change of [{ liquidity: 7999 }, { volume1: 999 }, { h1: 0 }, { buys: 29 }, { sells: 126 }, { buys5: 9 }, { buys5: null }, { price: null }, { sidePool: true },
    { buys: 600, sells: 400 }]) assert.ok(!passes({ ...t, ...change }), JSON.stringify(change));
  assert.ok(!passes(summarize([pool({ dexId: "pumpfun" })], 1e12)));
  assert.ok(!passes(summarize([pool(), pool({ dexId: "meteoradbc", liquidity: null })], 1e12)));
});

test("scam signs", () => {
  assert.deepEqual(scamSigns(report()), []);
  assert.equal(scamSigns(null), null);
  assert.equal(scamSigns({ risks: [] }), null);
  assert.deepEqual(scamSigns(report({ risks: [{ name: "Large Amount of LP Unlocked" }, whale, { name: "Low Liquidity" }] })), ["Liquidity not locked", "One wallet holds 36%"]);
  assert.deepEqual(scamSigns(report({ token: { supply: 100 }, insiderNetworks: [{ tokenAmount: 45 }, { tokenAmount: 9 }], totalHolders: 134 })), ["Linked wallets got 45%", "Only 134 holders"]);
  assert.deepEqual(scamSigns(report({ topHolders: [{ owner: "pool", pct: 60 }, { owner: "a", pct: 40 }], knownAccounts: { pool: { type: "AMM" } } })), ["10 wallets hold 40%"]);
});

test("pretend trades and message safety", () => {
  const e = { price: 2, at: 0, max: 1, min: 1, path: {}, hit: {} };
  for (const [minute, price] of [[1, 3], [3, 4.2], [20, 0.5], [70, 50]]) notePrice(e, price, minute * 60000);
  assert.deepEqual([e.max, e.min, e.hit[1.5], e.hit[2], e.hit[0.3], e.path[1], e.path[15]], [2.1, 0.25, 1, 3, 20, 1.5, 0.25]);
  const t = summarize([pool({ baseToken: { address: MINT, symbol: "@here\n[x](y)" } })], 1e12);
  assert.match(buildMessage(t, { at: 1e12 }, { total: 1, bigger: 0 }, 1e12).content, /\\@here \\\[x\\\]\\\(y\\\)/);
});
