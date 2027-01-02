// Spots pump.fun graduates on the blockchain within seconds and alerts the clean ones.
// Read-only: no wallet, no trading. bot.py handles every other alert and all updates.

const HELIUS = "https://mainnet.helius-rpc.com/?api-key="; // our own free key, 1M lookups a month
// Free and read-only, but they often refuse Cloudflare, so they are only the backup.
const RPCS = { "blockchain A": "https://solana-rpc.publicnode.com", "blockchain B": "https://api.mainnet-beta.solana.com" };
const PUMP_MIGRATION = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg";
const DEX = "https://api.dexscreener.com";
const RUGCHECK = "https://api.rugcheck.xyz/v1";
const LIVE_PRICE = "https://lite-api.jup.ag/price/v3";
const LAUNCHPADS = new Set(["pumpfun", "meteoradbc", "flapsh", "launchlab", "fourmeme", "moonshot"]);
const COPYCAT_LIQUIDITY = 1000; // same as bot.py

const MINUTE = 60_000;
const WATCH_MINUTES = 15; // how long a graduate can still get a fast alert
const PAPER_MINUTES = 60;
const NEW_MINUTES = 60; // how long a new pump.fun coin is followed
const ALMOST_CAP = [6_000, 30_000]; // market cap in dollars; coins start near 2K and graduate near 25K
const ASK_LIMIT = 100; // coins per Jupiter request
const LEVELS = [0.3, 0.5, 0.7, 0.8, 1.25, 1.5, 2, 3, 5, 10];
const CHECKS = [1, 2, 3, 5, 10, 15, 30, 45, 60];

const num = (v) => (v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v));
export const newState = () => ({ coins: {}, sigs: {}, pause: {}, started: 0, errors: {}, lastTick: 0 });

// ---------- Requests ----------

async function load(s, io, name, url, body) {
  if ((s.pause[name] || 0) > io.now()) return undefined;
  try {
    const r = await io.fetch(url, {
      method: body ? "POST" : "GET",
      headers: { Accept: "application/json", "User-Agent": "Mozilla/5.0 (compatible; token-alerts/1.0)", ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
      signal: AbortSignal.timeout(6000),
    });
    if (r.ok) {
      (s.ok ||= {})[name] = (s.ok[name] || 0) + 1;
      return await r.json();
    }
    await r.body?.cancel();
    if (r.status === 404) return undefined; // not covered yet
    if (r.status === 429) s.pause[name] = io.now() + 4_000;
    throw new Error(`HTTP ${r.status}`);
  } catch (err) {
    const e = (s.errors[name] ||= { count: 0 });
    Object.assign(e, { count: e.count + 1, last: /^HTTP \d+$/.test(err?.message) ? err.message : String(err?.name) /* never a URL, it can hold the key */, at: io.now() });
    return undefined;
  }
}

async function rpc(s, io, method, params) {
  const sites = io.key ? { "blockchain key": HELIUS + io.key, ...RPCS } : RPCS;
  for (const [name, url] of Object.entries(sites)) {
    const result = (await load(s, io, name, url, { jsonrpc: "2.0", id: 1, method, params }))?.result;
    if (result) {
      s.rpcOk = (s.rpcOk || 0) + 1;
      return result;
    }
  }
  s.rpcFailed = (s.rpcFailed || 0) + 1;
  return undefined;
}

// ---------- Finding graduates ----------

// From the live feed (see index.js), which reports a graduation as it happens.
export function addGraduate(s, mint, now) {
  if (!/^[A-Za-z0-9]{3,60}$/.test(mint || "") || s.coins[mint]) return;
  s.coins[mint] = { at: now, seen: now, by: "feed" };
}

// Every new pump.fun coin, so the ones racing towards graduation are seen while they climb.
export function addNew(s, mint, now) {
  if (!/^[A-Za-z0-9]{3,60}$/.test(mint || "") || s.coins[mint]) return;
  (s.fresh ||= {})[mint] = { at: now };
}

// The backup, in case the live feed drops out.
async function findGraduates(s, io) {
  if (!io.key && io.now() - (s.lastRpc || 0) < 14_000) return;
  s.lastRpc = io.now();
  const rows = await rpc(s, io, "getSignaturesForAddress", [PUMP_MIGRATION, { limit: 15, commitment: "confirmed" }]);
  if (!Array.isArray(rows)) return;
  const now = io.now();
  const fresh = rows.filter((r) => r?.signature && !r.err && !(s.sigs[r.signature] >= 8)
    && r.blockTime * 1000 > Math.max(now - 5 * MINUTE, s.started - MINUTE));
  await Promise.all(fresh.slice(0, 8).map(async (r) => {
    const tx = await rpc(s, io, "getTransaction", [r.signature, { encoding: "jsonParsed", maxSupportedTransactionVersion: 1, commitment: "confirmed" }]);
    const balances = tx?.meta?.postTokenBalances;
    s.sigs[r.signature] = Array.isArray(balances) ? 99 : (s.sigs[r.signature] || 0) + 1; // not ready yet: try again next time
    for (const mint of new Set((balances || []).map((b) => b.mint).filter((m) => /^[A-Za-z0-9]+pump$/.test(m || "")))) {
      if (s.coins[mint]) s.coins[mint].at = Math.min(s.coins[mint].at, r.blockTime * 1000);
      else s.coins[mint] = { at: r.blockTime * 1000, seen: now, by: "blockchain" };
    }
  }));
  const listed = new Set(rows.map((r) => r.signature));
  for (const sig of Object.keys(s.sigs)) if (!listed.has(sig)) delete s.sigs[sig];
}

// ---------- Rules, the same as bot.py ----------

export function summarize(pairs, now) {
  const pools = pairs.filter((p) => !LAUNCHPADS.has(p.dexId));
  if (!pools.length) return null;
  const liq = (p) => num(p.liquidity?.usd) || 0;
  const best = pools.reduce((a, b) => (liq(b) > liq(a) ? b : a));
  const born = Math.min(...pairs.map((p) => num(p.pairCreatedAt)).filter(Boolean));
  const t = (k, side) => num(best.txns?.[k]?.[side]);
  return {
    address: best.baseToken.address, symbol: String(best.baseToken.symbol || "UNKNOWN"), price: num(best.priceUsd),
    liquidity: num(best.liquidity?.usd), cap: num(best.marketCap) ?? num(best.fdv), volume24: num(best.volume?.h24), volume1: num(best.volume?.h1),
    m5: num(best.priceChange?.m5), h1: num(best.priceChange?.h1), h6: num(best.priceChange?.h6),
    buys: t("h1", "buys"), sells: t("h1", "sells"), buys5: t("m5", "buys"), sells5: t("m5", "sells"),
    ageHours: Number.isFinite(born) ? (now - born) / 3_600_000 : null,
    sidePool: best.dexId === "pumpswap" && pairs.some((p) => p.dexId === "meteoradbc"), socials: socials(best),
  };
}

// The backup when DexScreener refuses. Jupiter counts the launchpad's trades too, so only what came after the first look is used.
export function summarizeJupiter(r, c, now) {
  if (!r?.graduatedPool || !num(r.usdPrice)) return null;
  const total = (k) => {
    const x = r[k] || {};
    return { volume: (num(x.buyVolume) || 0) + (num(x.sellVolume) || 0), buys: num(x.numBuys) || 0, sells: num(x.numSells) || 0 };
  };
  const hour = total("stats1h"), five = total("stats5m"), day = total("stats24h");
  c.base ||= { ...hour, price: num(r.usdPrice) };
  const since = (k) => Math.max(0, hour[k] - c.base[k]), change = (num(r.usdPrice) / c.base.price - 1) * 100;
  const born = Date.parse(r.createdAt || r.firstPool?.createdAt || "");
  return {
    address: r.id, symbol: String(r.symbol || "UNKNOWN"), price: num(r.usdPrice), liquidity: num(r.liquidity) === null ? null : 2 * num(r.liquidity), /* it counts only one side of the pool */ cap: num(r.mcap) ?? num(r.fdv),
    volume24: day.volume, volume1: since("volume"), m5: now - c.at < 5 * MINUTE ? change : num(r.stats5m?.priceChange), h1: change, h6: null,
    buys: since("buys"), sells: since("sells"), buys5: Math.min(since("buys"), five.buys), sells5: Math.min(since("sells"), five.sells),
    ageHours: Number.isFinite(born) ? (now - born) / 3_600_000 : null, sidePool: false,
    socials: [r.twitter && "X", r.telegram && "Telegram", r.website && "Website"].filter(Boolean).join(", ") || "None listed", by: "Jupiter",
  };
}

function socials(pair) {
  const rows = Array.isArray(pair.info?.socials) ? pair.info.socials : [];
  const kinds = new Set(rows.map((r) => String(r?.type).toLowerCase()));
  const names = [["twitter", "X"], ["telegram", "Telegram"], ["discord", "Discord"], ["tiktok", "TikTok"]].filter(([k]) => kinds.has(k)).map(([, n]) => n);
  return [...names, ...(pair.info?.websites?.length ? ["Website"] : [])].join(", ") || "None listed";
}

export function passes(t) {
  if (!t || [t.price, t.liquidity, t.volume1, t.h1, t.buys, t.sells, t.buys5].some((v) => v === null)) return false;
  const trades = t.buys + t.sells;
  return !t.sidePool && t.liquidity >= 8000 && t.volume1 >= 1000 && t.h1 > 0 && t.buys >= 30 && t.buys >= 0.8 * t.sells && t.buys5 >= 10
    && !(trades >= 100 && t.volume1 / trades < 10); // tiny trades: bots trading with themselves
}

// Every warning sign in a RugCheck report, or null when there is no usable report.
export function scamSigns(report) {
  if (!report || typeof report !== "object" || !("score" in report) || !(report.risks == null || Array.isArray(report.risks))) return null;
  const signs = [];
  for (const risk of report.risks || []) {
    const name = String(risk?.name);
    if (/^(Low Liquidity|Low amount of LP|Copycat)/.test(name)) continue;
    signs.push(name.includes("LP Unlocked") ? "Liquidity not locked" : name === "Single holder ownership" ? `One wallet holds ${Math.round(parseFloat(risk.value) || 0)}%` : name.slice(0, 50));
  }
  const supply = num(report.token?.supply) || 0;
  const linked = Math.max(0, ...(Array.isArray(report.insiderNetworks) ? report.insiderNetworks : []).map((n) => num(n?.tokenAmount) || 0));
  if (supply && linked / supply >= 0.1 && linked / supply <= 1) signs.push(`Linked wallets got ${Math.round((linked / supply) * 100)}%`);
  const people = (Array.isArray(report.topHolders) ? report.topHolders : [])
    .filter((h) => !["AMM", "LOCKER"].includes(report.knownAccounts?.[h?.owner]?.type)).map((h) => num(h?.pct) || 0).sort((a, b) => b - a);
  const top = people.slice(0, 10).reduce((a, b) => a + b, 0);
  if (top >= 35 && top <= 50) signs.push(`10 wallets hold ${Math.round(top)}%`);
  const holders = num(report.totalHolders);
  if (holders && holders < 150) signs.push(`Only ${holders} holders`);
  return signs;
}

async function checkScam(s, io, mint, c) {
  c.checked = io.now();
  const signs = scamSigns(await load(s, io, "scam check", `${RUGCHECK}/tokens/${mint}/report`));
  if (!signs) return null;
  c.first ||= signs;
  // A huge wallet's warning goes away because it is dumping, so it is never forgotten.
  const whale = Math.max(c.whale || 0, ...signs.map((w) => Number(/^One wallet holds (\d+)%/.exec(w)?.[1] || 0)));
  c.whale = whale;
  return whale >= 20 && !signs.length ? [`A wallet that held ${whale}% has been selling`] : signs;
}

// ---------- The alert, in the same format as bot.py ----------

const money = (v) => {
  if (v === null) return "n/a";
  for (const [size, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) if (v >= size) return `$${(v / size).toFixed(2)}${suffix}`;
  return `$${v.toFixed(0)}`;
};
const percent = (v) => (v === null ? "n/a" : `${v >= 0 ? "+" : ""}${v.toFixed(1)}%`);
const priceText = (v) => (v > 0 ? `$${v.toFixed(Math.max(2, 3 - Math.floor(Math.log10(v))))}` : "n/a");
const nameKey = (v) => String(v || "").trim().replace(/\s+/g, " ").replace(/^\$+/, "").toLowerCase();

function tips(t) {
  let [buys, sells, label] = [t.buys5, t.sells5, "5m"];
  if (sells === null || buys + sells < 10) [buys, sells, label] = [t.buys, t.sells, "1h"];
  const share = buys / (buys + sells), hour = t.buys / (t.buys + t.sells), trades = `${buys} buys / ${sells} sells (${label})`;
  const risk = Math.max((1 - 1 / (1 + Math.max(t.h1, -90) / 100)) / 2, 0.05), size = (t.liquidity / 2) * (0.05 / 0.95);
  return [
    share < 0.45 ? `🔴 Sellers winning: ${trades}` : label === "5m" && share < hour - 0.05 ? `🟡 Buying slowing: ${trades}`
      : share < 0.55 ? `🟡 About even: ${trades}` : `🟢 Buyers winning: ${trades}`,
    `💰 Target: ${priceText(t.price * (1 + risk * 2))} (+${(risk * 200).toFixed(0)}%)`,
    `✂️ Cut loss: ${priceText(t.price * (1 - risk))} (-${(risk * 100).toFixed(0)}%)`,
    t.liquidity ? `💧 Selling ~${money(size)}+ loses 5%+ to slippage` : null,
  ].filter(Boolean).map((l) => `**${l}**`);
}

function parts(t) {
  // Symbols are chosen by strangers, so strip line breaks and escape markdown.
  const symbol = t.symbol.trim().replace(/\s+/g, " ").slice(0, 40).replace(/([\\*_~`|>[\]()<#@:])/g, "\\$1");
  const link = `https://fomo.family/tokens/solana/${t.address}`, field = (name, value, inline = true) => ({ name, value, inline });
  return { symbol, link, fields: [
    field("Token", symbol), field("Chain", "solana"), field("Liquidity", money(t.liquidity)), field("Market cap", money(t.cap)),
    field("24h volume", money(t.volume24)), field("1h change", percent(t.h1)), field("6h change", percent(t.h6)),
    field("1h buys / sells", `${t.buys} / ${t.sells}`), field("Age", t.ageHours === null ? "n/a" : `${t.ageHours.toFixed(1)} hours`),
    field("Socials", t.socials), field("Contract address", `\`${t.address}\``, false), field("Open in fomo", link, false),
  ] };
}

export function buildMessage(t, c, names, now) {
  const { symbol, link, fields } = parts(t), heading = `🎓 GRADUATED (HIGH RISK): ${symbol} on solana`;
  const seconds = Math.round((now - c.at) / 1000);
  const up = t.m5 >= 30 ? `🎢 Already up ${t.m5.toFixed(0)}% in 5 minutes. It could drop right back` : t.h1 >= 100 ? `🎢 Already up ${t.h1.toFixed(0)}% in 1h. It could drop right back` : null;
  const gold = !names.bigger, coins = (n, word) => `${n} ${word} coin${n === 1 ? " has" : "s have"} this name`;
  return {
    content: `${gold ? "# 🌟 NO SCAM SIGNS FOUND 🌟\n" : ""}${heading} @everyone`,
    allowed_mentions: { parse: ["everyone"] },
    embeds: [{
      title: `${gold ? "🌟 " : ""}${heading}`, url: link, color: gold ? 0xffd700 : 0xe67e22,
      description: [
        !gold ? `**⚠️ COPYCAT RISK: ${coins(names.bigger, "bigger")}. Match the address!**` : names.total ? `🪞 ${coins(names.total, "smaller")}. Match the address` : null,
        "### ✅ PASSED SCAM CHECK\n**No red flags found, liquidity locked 🔒** (insiders can still dump it)",
        up && `**${up}**`, t.liquidity < 20_000 ? `**🫧 Small pool (${money(t.liquidity)}). A few big sells can crash it**` : null,
        "ℹ️ Recently moved from its launchpad to open trading, and it's going up.",
        "👉 The riskiest alert. Many of these crash fast, so check it's still rising.",
        `🎓 Graduated ${seconds < 120 ? `${seconds} seconds` : `${Math.round(seconds / 60)} minutes`} ago, ${money(t.volume1)} traded since`, ...tips(t),
      ].filter(Boolean).join("\n"),
      fields, footer: { text: "Formula based on this coin's numbers, not advice" }, timestamp: new Date(now).toISOString(),
    }],
  };
}

async function sameName(s, io, t) {
  const key = nameKey(t.symbol);
  const rows = (await load(s, io, "copycat search", `${DEX}/latest/dex/search?q=${encodeURIComponent(t.symbol.slice(0, 40))}`))?.pairs;
  const others = new Map();
  for (const p of Array.isArray(rows) ? rows : []) {
    const a = p?.baseToken?.address, liq = num(p?.liquidity?.usd) || 0;
    if (a && a !== t.address && liq >= COPYCAT_LIQUIDITY && nameKey(p.baseToken.symbol) === key) others.set(a, Math.max(liq, others.get(a) || 0));
  }
  return { total: others.size, bigger: [...others.values()].filter((l) => l > t.liquidity).length };
}

// ---------- About to graduate ----------

// The same rules as almost_ok() in bot.py, but a little easier, because these numbers are seconds old instead of minutes.
export function almostPasses(r) {
  const x = r?.stats5m || {}, buys = num(x.numBuys) || 0, sells = num(x.numSells) || 0, volume = (num(x.buyVolume) || 0) + (num(x.sellVolume) || 0);
  return !!r && !r.graduatedPool && r.launchpad === "pump.fun" && num(r.usdPrice) > 0 && r.mcap >= ALMOST_CAP[0] && r.mcap <= ALMOST_CAP[1]
    && num(x.priceChange) > 0 && volume >= 1500 && buys >= 20 && sells >= 3 && buys >= 1.1 * sells && volume / (buys + sells) >= 10;
}

export function buildAlmost(r, signs, at, now) {
  const five = r.stats5m || {}, hour = r.stats1h || {}, day = r.stats24h || {}, sum = (x) => (num(x.buyVolume) || 0) + (num(x.sellVolume) || 0);
  const t = {
    address: r.id, symbol: String(r.symbol || "UNKNOWN"), price: num(r.usdPrice), liquidity: null, cap: num(r.mcap), volume24: sum(day),
    h1: num(hour.priceChange) ?? num(five.priceChange), h6: num(r.stats6h?.priceChange), buys: num(hour.numBuys) || 0, sells: num(hour.numSells) || 0,
    buys5: num(five.numBuys) || 0, sells5: num(five.numSells) || 0, ageHours: (now - at) / 3_600_000,
    socials: [r.twitter && "X", r.telegram && "Telegram", r.website && "Website"].filter(Boolean).join(", ") || "None listed",
  };
  const { symbol, link, fields } = parts(t), heading = `🔥 ABOUT TO GRADUATE (EXTREME RISK): ${symbol} on solana`, seconds = Math.round((now - at) / 1000);
  return {
    content: heading, allowed_mentions: { parse: [] }, // no ping until these prove themselves
    embeds: [{
      title: heading, url: link, color: 0xffa500,
      description: [
        signs.length ? `**⚠️ Scam check: ${signs.slice(0, 5).join(", ")}**` : "**✅ Scam check found no red flags** (it can still crash)",
        "ℹ️ Still on pump.fun, climbing towards graduating, and people are buying it fast.",
        "👉 It may never graduate, and many crash right before or after. Check it's still rising.",
        `🔥 Worth ${money(t.cap)} now, ${money(sum(five))} traded in 5 minutes. Most graduate at about $25K`,
        `🐣 Made ${seconds < 120 ? `${seconds} seconds` : `${Math.round(seconds / 60)} minutes`} ago`, ...tips(t),
      ].join("\n"),
      fields, footer: { text: "Formula based on this coin's numbers, not advice" }, timestamp: new Date(now).toISOString(),
    }],
  };
}

// New coins worth asking about: the newest ones, and older ones that are still worth something. Biggest first.
function following(s, now) {
  for (const [mint, c] of Object.entries(s.fresh || {})) {
    const minutes = (now - c.at) / MINUTE;
    if (minutes > NEW_MINUTES || s.coins[mint] || (minutes > 3 && !(c.cap >= 3000)) || (minutes > 15 && !(c.cap >= 4000))) delete s.fresh[mint];
  }
  return Object.entries(s.fresh || {}).filter(([m]) => !s.almost?.[m]).sort(([, a], [, b]) => (b.cap ?? 2000) - (a.cap ?? 2000) || b.at - a.at).slice(0, 45);
}

async function findAlmost(s, io, rows) {
  s.almost ||= {};
  const now = io.now(), recent = new Set(Object.values(s.almost).filter((c) => now - c.at < 60 * MINUTE).map((c) => nameKey(c.symbol)));
  let checks = 0;
  for (const [mint, c] of Object.entries(s.fresh || {})) {
    const r = rows.get(mint);
    if (!r) continue;
    c.cap = num(r.mcap) ?? c.cap;
    if (r.graduatedPool) { delete s.fresh[mint]; continue; } // the GRADUATED rules take over
    if (s.almost[mint] || !almostPasses(r)) continue;
    c.passed ||= now;
    if (recent.has(nameKey(r.symbol)) || now - (c.asked || 0) < 4_000 || checks === 2) continue;
    checks++;
    c.asked = now;
    const report = await load(s, io, "scam check", `${RUGCHECK}/tokens/${mint}/report`), signs = scamSigns(report);
    if (!signs || (report.risks || []).some((x) => x?.level === "danger")
      || signs.some((w) => Number(/^Linked wallets got (\d+)%/.exec(w)?.[1]) >= 25)) continue; // bot.py calls these serious too
    recent.add(nameKey(r.symbol));
    s.almost[mint] = { symbol: String(r.symbol || "UNKNOWN").slice(0, 40), made: c.at, passed: c.passed, at: io.now(), price: num(r.usdPrice), cap: num(r.mcap), signs, late: pretendBuy(num(r.usdPrice), io.now()) };
    await io.save(); // saved before sending, so a restart can never send it twice
    s.almost[mint].sent = await io.send(buildAlmost(r, signs, c.at, io.now()));
  }
  for (const [mint, c] of Object.entries(s.almost)) if (now - c.at > 3 * 24 * 60 * MINUTE) delete s.almost[mint];
}

// ---------- Pretend trades ----------

function pretendBuy(price, now) {
  return { price, at: now, max: 1, min: 1, path: {}, hit: {} };
}

export function notePrice(e, price, now) {
  const times = Number((price / e.price).toFixed(3)), minute = Number(((now - e.at) / MINUTE).toFixed(2));
  if (minute > PAPER_MINUTES + 1) return;
  e.max = Math.max(e.max, times);
  e.min = Math.min(e.min, times);
  for (const l of LEVELS) if (!(l in e.hit) && (l > 1 ? times >= l : times <= l)) e.hit[l] = minute;
  for (const k of CHECKS) if (!(k in e.path) && minute >= k) e.path[k] = times;
}

// ---------- One look ----------

export async function tick(s, io) {
  const start = io.now();
  s.started ||= start;
  await findGraduates(s, io);
  const age = (c) => io.now() - c.at;
  const active = Object.entries(s.coins).filter(([, c]) => age(c) < (PAPER_MINUTES + WATCH_MINUTES + 2) * MINUTE).slice(-50);
  const waiting = active.filter(([, c]) => !c.alert && age(c) < WATCH_MINUTES * MINUTE).slice(-30);

  // One Jupiter request brings prices and trades for every coin. Asking its price list as well used up the limit they share.
  const climbing = following(s, io.now()), tracked = Object.entries(s.almost || {}).filter(([, c]) => age(c) < (PAPER_MINUTES + 2) * MINUTE);
  const ids = [...new Set([...waiting, ...climbing, ...tracked, ...active.reverse()].map(([m]) => m))].slice(0, ASK_LIMIT).join(",");
  const jupiter = async () => {
    const found = await load(s, io, "Jupiter coins", `https://lite-api.jup.ag/tokens/v2/search?query=${ids}`);
    const have = new Set((Array.isArray(found) ? found : []).filter((r) => num(r?.usdPrice)).map((r) => r.id));
    const missing = waiting.map(([m]) => m).filter((m) => !have.has(m)); // these still need a price for the crash check
    return [found, missing.length ? await load(s, io, "live price", `${LIVE_PRICE}?ids=${missing.join(",")}`) : null];
  };
  const [[backup, prices], rows] = await Promise.all([
    ids ? jupiter() : [null, null],
    waiting.length ? load(s, io, "DexScreener", `${DEX}/tokens/v1/solana/${waiting.map(([m]) => m).join(",")}`) : null,
    // An early look, so a big wallet is on record before it starts selling.
    ...waiting.filter(([, c]) => !c.first && io.now() - (c.checked || 0) > 10_000).slice(0, 5).map(([m, c]) => checkScam(s, io, m, c)),
  ]);
  const spare = new Map((Array.isArray(backup) ? backup : []).map((r) => [r?.id, r]));
  const price = (mint) => num(spare.get(mint)?.usdPrice) ?? num(prices?.[mint]?.usdPrice);
  for (const [mint, c] of active) {
    const p = price(mint);
    if (!p) continue;
    c.early ||= pretendBuy(p, io.now());
    notePrice(c.early, p, io.now());
    if (c.late) notePrice(c.late, p, io.now());
  }

  for (const [mint, c] of tracked) if (price(mint)) notePrice(c.late, price(mint), io.now());
  await findAlmost(s, io, spare);

  for (const [mint, c] of waiting) {
    const pairs = Array.isArray(rows) ? rows.filter((p) => p?.baseToken?.address === mint) : [];
    const second = summarizeJupiter(spare.get(mint), c, io.now()); // always read, to set its starting point early
    const first = pairs.length ? summarize(pairs, io.now()) : null;
    const t = first && (passes(first) || !passes(second)) ? first : second; // whichever site shows it first
    if (t) c.symbol = t.symbol.slice(0, 40);
    if (!passes(t)) continue;
    c.passed ||= io.now();
    if (io.now() - (c.asked || 0) < 10_000) continue;
    c.asked = io.now();
    const [signs, names] = await Promise.all([checkScam(s, io, mint, c), sameName(s, io, t)]);
    c.signs = signs;
    if (!signs) c.asked -= 6_000; // no answer: ask again at the next look
    if (!signs || signs.length) continue; // bot.py decides about coins with warnings
    const live = price(mint);
    if (live && live <= 0.7 * t.price) continue; // already crashed
    c.alert = { at: io.now(), price: t.price, liquidity: t.liquidity, volume1: t.volume1, h1: t.h1, buys: t.buys, sells: t.sells, ageHours: t.ageHours, by: t.by || "DexScreener" };
    if (live) c.late = pretendBuy(live, io.now());
    await io.save(); // saved before sending, so a restart can never send it twice
    c.alert.sent = await io.send(buildMessage(t, c, names, io.now()));
  }

  for (const [mint, c] of Object.entries(s.coins)) if (age(c) > 3 * 24 * 60 * MINUTE) delete s.coins[mint];
  s.lastTick = io.now();
  s.tickMs = io.now() - start;
}
