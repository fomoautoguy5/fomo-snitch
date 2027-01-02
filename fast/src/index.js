import { DurableObject } from "cloudflare:workers";
import { addGraduate, addNew, newState, tick } from "./watcher.js";

const EVERY = 5000;
const SAVE_EVERY = 60_000;
const FEED = "https://pumpportal.fun/api/data"; // free, no key
const FEED_SILENT = 60_000;

export class Watcher extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    ctx.blockConcurrencyWhile(async () => {
      this.state = (await ctx.storage.get("state")) || newState();
    });
    this.savedAt = 0;
    this.born = Date.now();
  }

  async save() {
    this.savedAt = Date.now();
    await this.ctx.storage.put("state", this.state);
  }

  async send(message) {
    if (this.env.SEND !== "1" || !this.env.DISCORD_WEBHOOK_GRADUATED) return "test only";
    for (let i = 0; i < 2; i++) {
      try {
        const r = await fetch(this.env.DISCORD_WEBHOOK_GRADUATED, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(message), signal: AbortSignal.timeout(6000),
        });
        if (r.ok) return "sent";
        console.log(`Discord refused an alert: HTTP ${r.status}`);
        if (r.status !== 429 && r.status < 500) return `failed ${r.status}`;
      } catch (err) {
        return `failed ${err?.name}`; // it may have arrived, so sending again could repeat it
      }
      await new Promise((done) => setTimeout(done, 1500));
    }
    return "failed";
  }

  // Asks Discord whether the webhook works, without posting. Run by this copy, because an old one can outlive a deploy by minutes.
  async checkDiscord() {
    if (this.discord && Date.now() - this.discord.at < (this.discord.status === 200 ? 3_600_000 : 60_000)) return;
    const result = (this.discord = { on: this.env.SEND === "1", at: Date.now(), status: "no webhook" });
    if (!this.env.DISCORD_WEBHOOK_GRADUATED) return;
    try {
      const r = await fetch(this.env.DISCORD_WEBHOOK_GRADUATED, { signal: AbortSignal.timeout(6000) });
      result.status = r.status;
      await r.body?.cancel();
    } catch (err) {
      result.status = String(err?.name);
    }
  }

  // New coins also work as a heartbeat: one launches every few seconds, so silence means the feed is dead.
  async connect() {
    if (this.feed && Date.now() - this.heard < FEED_SILENT) return;
    try { this.feed?.close(); } catch {}
    this.feed = null;
    if (Date.now() < (this.retryFeed || 0)) return;
    this.retryFeed = Date.now() + 4_000;
    const stats = (this.state.feed ||= { opened: 0, failed: 0, graduates: 0 });
    try {
      // The limit is only for connecting. Left running, it would also cut the open feed.
      const limit = new AbortController(), timer = setTimeout(() => limit.abort(), 6000);
      const r = await fetch(FEED, { headers: { Upgrade: "websocket" }, signal: limit.signal }).finally(() => clearTimeout(timer));
      const ws = r.webSocket;
      if (!ws) throw new Error(`HTTP ${r.status}`);
      ws.accept();
      this.feed = ws;
      this.heard = Date.now();
      stats.opened++;
      const opened = Date.now();
      const lost = (e) => {
        if (this.feed !== ws) return;
        this.feed = null;
        stats.lost = [...(stats.lost || []), `${e.type} ${e.code ?? ""} ${String(e.reason || e.message || "").slice(0, 60)} after ${Math.round((Date.now() - opened) / 1000)}s`].slice(-6);
      };
      ws.addEventListener("close", lost);
      ws.addEventListener("error", lost);
      ws.addEventListener("message", (e) => {
        this.heard = stats.heard = Date.now();
        if (typeof e.data !== "string") return;
        try {
          const m = JSON.parse(e.data);
          if (!m.mint) return;
          if (m.txType === "create" && m.pool === "pump") return addNew(this.state, m.mint, Date.now());
          if (!String(m.txType).startsWith("migrat")) return;
          stats.graduates++;
          addGraduate(this.state, m.mint, Date.now());
        } catch {}
      });
      for (const method of ["subscribeMigration", "subscribeNewToken"]) ws.send(JSON.stringify({ method }));
    } catch (err) {
      stats.failed++;
      stats.last = /^HTTP \d+$/.test(err?.message) ? err.message : String(err?.name);
    }
  }

  async wake() {
    if ((await this.ctx.storage.getAlarm()) === null) await this.ctx.storage.setAlarm(Date.now() + 100);
  }

  async alarm() {
    const start = Date.now();
    // Set first, so a crash can never stop the loop.
    await this.ctx.storage.setAlarm(start + EVERY);
    try {
      await this.connect();
      await tick(this.state, { key: (this.env.HELIUS_KEY || "").trim(), fetch: (...a) => fetch(...a), now: () => Date.now(), save: () => this.save(), send: (m) => this.send(m) });
      if (Date.now() - this.savedAt > SAVE_EVERY) await this.save();
    } catch (err) {
      console.log(`Look failed: ${err?.stack || err}`);
    }
  }

  async report() {
    await this.wake(); // a backup for the timer
    await this.checkDiscord();
    this.state.born = this.born;
    return { ...this.state, discord: this.discord };
  }
}

const watcher = (env) => env.WATCHER.get(env.WATCHER.idFromName("solana"));

export default {
  async scheduled(event, env) {
    await watcher(env).wake();
  },
  // Public coin data only. bot.py reads it so the same coin is not alerted twice.
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    if (!["/alerts", "/results", "/almost"].includes(path)) return new Response("Not found", { status: 404 });
    const s = await watcher(env).report();
    const coins = path === "/results" ? s.coins : path === "/almost" ? s.almost || {} : Object.fromEntries(Object.entries(s.coins)
      .filter(([, c]) => c.alert?.sent === "sent").map(([m, c]) => [m, { symbol: c.symbol, ...c.alert }]));
    return Response.json({ now: Date.now(), lastTick: s.lastTick, tickMs: s.tickMs, rpcOk: s.rpcOk, rpcFailed: s.rpcFailed, born: s.born, discord: s.discord, ok: s.ok, feed: s.feed, errors: s.errors, following: Object.keys(s.fresh || {}).length, coins });
  },
};
