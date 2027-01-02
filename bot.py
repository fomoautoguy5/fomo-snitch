"""fomo-snitch: DexScreener + GeckoTerminal -> Discord token alerts.

Alerts only: no wallet, no trading, no AI calls. Standard library only.
Alerts go to DISCORD_WEBHOOK unless their own channel is set (see CHANNELS).

    python bot.py             scan and send alerts to DISCORD_WEBHOOK
    python bot.py --dry-run   scan and print; sends and saves nothing
    python bot.py --new       scan brand-new coins instead (add --dry-run to only print)
    python bot.py --test      send one clearly labelled example alert to DISCORD_WEBHOOK
"""

import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.dexscreener.com"
STATE_FILE = Path(__file__).resolve().parent / "alerted_coins.json"
# The scans run at the same time, so each file is only ever written by one of them.
LAUNCHED_FILE = Path(__file__).resolve().parent / "launched_coins.json"      # written by --new, read by both
NEW_COINS_FILE = Path(__file__).resolve().parent / "recent_new_coins.json"  # --new's memory of the last hour
ALMOST_FILE = Path(__file__).resolve().parent / "almost_coins.json"         # only used by --almost
ALMOST_PAPER_FILE = Path(__file__).resolve().parent / "almost_trades.json"  # its pretend trades
PAPER_FILE = Path(__file__).resolve().parent / "paper_trades.json"  # pretend trades, used to tune the rules
BATCH_SIZE = 30
LOOKUP_WORKERS = 5
LOOKUP_BUDGET = 90  # seconds; stops a slow API from using up the whole run
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; token-alerts/1.0)", "Accept": "application/json"}

DEX_TO_FOMO = {"bsc": "bnb"}
FOMO_TO_DEX = {"bnb": "bsc"}
FOMO_CHAINS = {"solana", "base", "bnb", "ethereum", "monad"}

COIN_LISTS = ("token-boosts/latest", "token-boosts/top", "token-profiles/latest", "community-takeovers/latest")

# DexScreener's lists are mostly small promoted coins, so also check what is really being traded.
# GeckoTerminal only finds the coins; every number still comes from DexScreener.
GECKO_API = "https://api.geckoterminal.com/api/v2"
GECKO_NETWORKS = {"solana": "solana", "bnb": "bsc", "base": "base", "ethereum": "eth", "monad": "monad"}


def trending_lists(now):
    """Four lists per scan. With fresh_graduates() that makes five, and GeckoTerminal blocks a sixth quick request.

    The 5 minute list comes first because it catches Solana coins within minutes of graduating.
    Base, Ethereum and Monad take turns, one per minute.
    """
    turn = ("base", "ethereum", "monad")[int(now // 60) % 3]
    return [("solana", "5m"), ("solana", "1h"), ("bnb", "1h"), (turn, "1h")]


# Tiers are checked in number order, except GRADUATED, which comes right after 1 and 2.
DANGER = 0
GRADUATED = 6
PROFIT = 8
SPIKE = 9
GOOD_SIGNS = 10
MEGA_SPIKE = 11  # this and DONT_BUY can also be about a coin that was never alerted
DONT_BUY = 12    # a huge spike that fails the scam check
FOLLOW_UPS = (DANGER, PROFIT, SPIKE, GOOD_SIGNS, MEGA_SPIKE, DONT_BUY)
LAUNCHED = 7  # found by the separate --new scan, never by classify()
ALMOST = 13   # found by the separate --almost scan
TIERS = {
    DANGER: ("🔴 DANGER", 0x992D22),
    1: ("🟢 SAFE TREND", 0x2ECC71),
    2: ("🚀 FULL SIGNAL", 0xE74C3C),
    3: ("🔭 EARLY SCOUT", 0x3498DB),
    4: ("👀 HEADS UP", 0xF1C40F),
    5: ("⚡ BREAKOUT", 0x9B59B6),
    GRADUATED: ("🎓 GRADUATED (HIGH RISK)", 0xE67E22),
    PROFIT: ("📈 UP SINCE ALERT", 0x1ABC9C),
    SPIKE: ("🔥 SPIKING NOW", 0xFF4500),
    GOOD_SIGNS: ("💪 GOOD SIGNS", 0x57F287),
    MEGA_SPIKE: ("🌋 MEGA SPIKE", 0xFF00AA),
    DONT_BUY: ("⛔ DON'T BUY", 0x000001),  # 0 would mean "no colour" to Discord
    LAUNCHED: ("🆕 JUST LAUNCHED (EXTREME RISK)", 0x95A5A6),
    ALMOST: ("🔥 ABOUT TO GRADUATE (EXTREME RISK)", 0xFFA500),
}
MEANINGS = {  # top of each alert: (why it fired, what to check)
    DANGER: ("A coin you were alerted about is dropping hard or losing its liquidity.",
             "If you hold it, look now. Low liquidity makes it harder to sell."),
    1: ("Over a week old, $1M+ liquidity, and climbing over 1h, 6h and 24h.",
        "The steadiest alert, but not risk-free. Check it isn't already at its top."),
    2: ("Up 25%+ in 1h with $1M+ traded today and far more buys than sells.",
        "Strong but fast. Check buyers are still winning, as late buyers get hit first."),
    3: ("Less than a day old, up 25%+ in 1h, with buys well ahead of sells.",
        "Early means less proof. Check who holds the most, as one big seller can crash it."),
    4: ("Up 10-25% in 1h with slightly more buys than sells.",
        "An early nudge, not a strong signal. Watch if it keeps climbing first."),
    5: ("Jumped 25%+ in 1h with more buys than sells.",
        "Big jumps often pull back. Check if it's still rising or already falling."),
    DONT_BUY: ("This coin is pumping hard, but it failed the scam check.",
               "The chart may be fake. If you hold it, check right now if you can still sell."),
    MEGA_SPIKE: ("Exploding right now: up 50%+ in 5 minutes or 300%+ in an hour.",
                 "If you hold it, think about taking some profit. Most spikes this big crash hard."),
    SPIKE: ("A coin you were alerted about is shooting up right now.",
            "If you hold it, a spike can be a chance to sell. Buying now means chasing."),
    GOOD_SIGNS: ("Still climbing since its alert, with more buyers and no lost liquidity.",
                 "Healthier than most, but it can still turn. Check buyers are still winning."),
    PROFIT: ("A coin you were alerted about has gone up a lot since then.",
             "If you hold it, decide if you want to take some profit. It can drop just as fast."),
    LAUNCHED: ("Under an hour old, going up, and people are still buying it.",
               "Most new coins die or are scams. Check you can sell it, and who holds the most."),
    ALMOST: ("Still on pump.fun, climbing towards graduating, and people are buying it fast.",
             "It may never graduate, and many crash right before or after. Check it's still rising."),
    GRADUATED: ("Recently moved from its launchpad to open trading, and it's going up.",
                "The riskiest alert. Many of these crash fast, so check it's still rising."),
}
CHANNELS = {  # optional secret for each kind of alert
    3: "DISCORD_WEBHOOK_CLIMBING",
    4: "DISCORD_WEBHOOK_CLIMBING",
    5: "DISCORD_WEBHOOK_CLIMBING",
    GRADUATED: "DISCORD_WEBHOOK_GRADUATED",
    ALMOST: "DISCORD_WEBHOOK_GRADUATED",
    LAUNCHED: "DISCORD_WEBHOOK_LAUNCHED",
    DANGER: "DISCORD_WEBHOOK_UPDATES",
    PROFIT: "DISCORD_WEBHOOK_UPDATES",
    SPIKE: "DISCORD_WEBHOOK_UPDATES",
    MEGA_SPIKE: "DISCORD_WEBHOOK_UPDATES",
    DONT_BUY: "DISCORD_WEBHOOK_UPDATES",
    GOOD_SIGNS: "DISCORD_WEBHOOK_UPDATES",
}
SEND_ORDER = (DANGER, DONT_BUY, MEGA_SPIKE, SPIKE, PROFIT, 1, 2, GRADUATED, ALMOST, 3, 5, 4, GOOD_SIGNS, LAUNCHED)  # most important first

# A token graduates when it leaves its launchpad's bonding curve for a normal trading pool.
LAUNCHPADS = {"pumpfun", "meteoradbc", "flapsh", "launchlab", "fourmeme", "moonshot"}
LAUNCHPAD_SUFFIXES = ("pump", "bonk")  # Solana address endings, for when the launchpad pair is not listed
GRADUATED_HOURS = 6
OLDEST_VALID_MS = 1_577_836_800_000    # 2020; DexScreener sometimes sends dates near 1970

NEW_MINUTES = (10, 60)  # old enough to have survived the first dumps, young enough to be new
ALMOST_CAP = (6_000, 30_000)  # market cap in dollars; coins start near 2K and graduate near 25K
ALMOST_MAX_ALERTS = 2   # per scan, most traded first
GRADUATED_MAX_ALERTS = 3  # per scan, most traded first; the rest get another chance a minute later
NEW_MAX_ALERTS = 2      # per scan, most traded first

WATCH_DAYS = 7          # how long an alerted coin is watched for DANGER
SPIKE_EVERY = 60        # minutes between SPIKE alerts for one coin
SPIKE_WAIT = 10         # minutes after the first alert, which already says the coin is moving
DONT_BUY_PER_HOUR = 3   # and one per coin name per day, because rigged coins are everywhere
GOOD_WAIT = 30          # minutes a coin must hold up before GOOD SIGNS; sent once per alert
MILESTONES = (2, 5, 10)  # times the alert price; each is sent once

RUGCHECK_API = "https://api.rugcheck.xyz/v1"   # free scam checks for Solana
GOPLUS_API = "https://api.gopluslabs.io/api/v1"  # free scam checks for the other chains, about 5 a minute
LIVE_PRICE_API = "https://lite-api.jup.ag/price/v3"  # free; fresher than DexScreener, Solana only
HONEYPOT_API = "https://api.honeypot.is/v2"    # free; simulates selling the coin
EVM_CHAIN_IDS = {"ethereum": 1, "bnb": 56, "base": 8453, "monad": 143}
SOLANA_RPC = "https://solana-rpc.publicnode.com"  # free, read-only blockchain access
PUMP_MIGRATION = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"  # pump.fun uses this account to graduate every coin
EVM_RPC = {chain: f"https://{name}-rpc.publicnode.com" for chain, name in  # free, read-only blockchain access
           (("ethereum", "ethereum"), ("bnb", "bsc"), ("base", "base"))}
YOUNG_HOURS = 7 * 24  # coins younger than this must have locked liquidity
HONEYPOT_CHAINS = ("ethereum", "bnb", "base")
BLOCKED_TIERS = (3, GRADUATED, LAUNCHED, ALMOST)  # new coins with a serious red flag are not alerted at all
COPYCAT_LIQUIDITY = 1_000  # smaller coins with the same name are ignored
DANGER_H1 = -50         # percent price change in 1 hour; smaller dips are normal for these coins
DANGER_PRICE = 0.5      # half the price at the alert, for slower falls
DANGER_LIQUIDITY = 0.5  # half the liquidity at the alert


# ---------- HTTP ----------

def request_json(url, payload=None, attempts=4, timeout=15):
    """GET (or POST when payload is given) with retries on 429, 5xx and network errors."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = dict(HEADERS)
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(attempts):
        wait = 2 ** (attempt + 1)
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as err:
            if (err.code != 429 and err.code < 500) or attempt == attempts - 1:
                raise
            try:
                wait = max(wait, float(err.headers.get("Retry-After") or 0))
            except ValueError:
                pass
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            if attempt == attempts - 1:
                raise
        time.sleep(min(wait, 30))


# ---------- Safe parsing ----------

def num(value):
    """Return a finite float, or None when missing or invalid."""
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if abs(result) != float("inf") and result == result else None


def dig(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def token_key(chain, address):
    # EVM addresses are case-insensitive; Solana addresses are not.
    return f"{chain}:{address if chain == 'solana' else address.lower()}"


# ---------- DexScreener ----------

def fetch_active_tokens():
    """Return {fomo_chain: [address, ...]} from every coin list."""
    tokens, seen, failures = {}, set(), 0

    def add(chain, address):
        if (chain in FOMO_CHAINS and isinstance(address, str) and re.fullmatch(r"[A-Za-z0-9]+", address)
                and token_key(chain, address) not in seen):
            seen.add(token_key(chain, address))
            tokens.setdefault(chain, []).append(address)

    for name in COIN_LISTS:
        try:
            rows = request_json(f"{API}/{name}/v1")
        except Exception as err:
            failures += 1
            print(f"WARNING: {name} list failed: {err}")
            continue
        for row in rows if isinstance(rows, list) else []:
            dex_chain = dig(row, "chainId")
            add(DEX_TO_FOMO.get(dex_chain, dex_chain), dig(row, "tokenAddress"))
    trending = trending_lists(time.time())
    for chain, period in trending:
        try:
            # One attempt: the free limit is low, and the next run is only minutes away.
            rows = dig(request_json(f"{GECKO_API}/networks/{GECKO_NETWORKS[chain]}/trending_pools?duration={period}", attempts=1), "data")
        except Exception as err:
            failures += 1
            print(f"WARNING: {chain} {period} trending list failed: {err}")
            continue
        for row in rows if isinstance(rows, list) else []:
            # IDs look like "solana_<address>".
            token_id = dig(row, "relationships", "base_token", "data", "id")
            add(chain, token_id.partition("_")[2] if isinstance(token_id, str) else None)
    if failures == len(COIN_LISTS) + len(trending):
        raise RuntimeError("every coin list failed")
    return tokens


def own_pairs(rows, chain, wanted):
    """Yield (token_key, pair) for valid pairs whose base token is one we asked for.

    Price change and buy/sell counts describe the base token, so a pair where
    our token is only the quote side would give another coin's numbers.
    """
    for pair in rows if isinstance(rows, list) else []:
        address = dig(pair, "baseToken", "address")
        if isinstance(address, str) and token_key(chain, address) in wanted:
            yield token_key(chain, address), pair


def fetch_pairs(tokens):
    """Return ({token_key: [pair, ...]}, {token_keys whose full pair list loaded})."""
    grouped, addresses_by_key = {}, {}
    for chain, addresses in tokens.items():
        wanted = {token_key(chain, a): a for a in addresses}
        addresses_by_key.update(wanted)
        for i in range(0, len(addresses), BATCH_SIZE):
            batch = ",".join(addresses[i:i + BATCH_SIZE])
            try:
                rows = request_json(f"{API}/tokens/v1/{FOMO_TO_DEX.get(chain, chain)}/{batch}")
            except Exception as err:
                print(f"WARNING: a {chain} token batch failed: {err}")
                continue
            for key, pair in own_pairs(rows, chain, wanted):
                grouped.setdefault(key, []).append(pair)

    # The batch endpoint returns one pair per token, and not always the most liquid
    # or the oldest. Load each token's full list so liquidity and age are right.
    deadline = time.monotonic() + LOOKUP_BUDGET

    def lookup(item):
        key, address = item
        chain = key.split(":", 1)[0]
        if time.monotonic() > deadline:
            return key, None
        try:
            rows = request_json(f"{API}/token-pairs/v1/{FOMO_TO_DEX.get(chain, chain)}/{address}",
                                attempts=2, timeout=10)
        except Exception:
            return key, None
        return key, [pair for _, pair in own_pairs(rows, chain, {key})]

    complete, failed = set(), 0
    with ThreadPoolExecutor(LOOKUP_WORKERS) as pool:
        for key, pairs in pool.map(lookup, addresses_by_key.items()):
            if pairs:
                grouped[key] = pairs
                complete.add(key)
            elif pairs is None:
                failed += 1
    if failed:
        print(f"WARNING: full pair list failed for {failed} of {len(addresses_by_key)} tokens")
    if failed and not grouped:
        raise RuntimeError("every DexScreener token request failed")
    return grouped, complete


def created_ms(pair):
    created = num(dig(pair, "pairCreatedAt"))
    return created if created and created >= OLDEST_VALID_MS else None


def graduated_hours(chain, pairs, now):
    """Hours since the token's first normal pool opened, or None if it did not graduate."""
    pools = [p for p in pairs if dig(p, "dexId") not in LAUNCHPADS]
    from_launchpad = len(pools) < len(pairs) or (
        chain == "solana" and pairs[0]["baseToken"]["address"].endswith(LAUNCHPAD_SUFFIXES))
    opened = [c for c in map(created_ms, pools) if c]
    if not from_launchpad or not opened:
        return None
    return (now - min(opened) / 1000) / 3600


def social_names(pair):
    """Names only. The links are supplied by strangers, so they are not repeated in alerts."""
    rows = dig(pair, "info", "socials")
    kinds = {str(dig(row, "type")).lower() for row in rows} if isinstance(rows, list) else set()
    names = [name for kind, name in (("twitter", "X"), ("telegram", "Telegram"), ("discord", "Discord"), ("tiktok", "TikTok"))
             if kind in kinds]
    return ", ".join(names + (["Website"] if dig(pair, "info", "websites") else [])) or "None listed"


def summarize(chain, pairs, now, complete=True):
    """Metrics from the most liquid pair; age from the oldest known pair.

    With an incomplete pair list the age is only a minimum: it can prove a token
    is old but not that it is new, so a young age is treated as unknown.
    """
    best = max(pairs, key=lambda p: num(dig(p, "liquidity", "usd")) or 0)
    created = [c for c in map(created_ms, pairs) if c]
    age_hours = (now - min(created) / 1000) / 3600 if created else None
    if not complete and age_hours is not None and age_hours < 24:
        age_hours = None
    return {
        "chain": chain,
        "address": best["baseToken"]["address"],
        "symbol": str(dig(best, "baseToken", "symbol") or "UNKNOWN"),
        "price": num(dig(best, "priceUsd")),
        "liquidity": num(dig(best, "liquidity", "usd")),
        "market_cap": num(dig(best, "marketCap")) or num(dig(best, "fdv")),
        "socials": social_names(best),
        "volume24": num(dig(best, "volume", "h24")),
        "volume1": num(dig(best, "volume", "h1")),
        "volume5": num(dig(best, "volume", "m5")),
        "m5": num(dig(best, "priceChange", "m5")),
        "h1": num(dig(best, "priceChange", "h1")),
        "h6": num(dig(best, "priceChange", "h6")),
        "h24": num(dig(best, "priceChange", "h24")),
        "buys": num(dig(best, "txns", "h1", "buys")),
        "sells": num(dig(best, "txns", "h1", "sells")),
        "buys5": num(dig(best, "txns", "m5", "buys")),
        "sells5": num(dig(best, "txns", "m5", "sells")),
        "age_hours": age_hours,
        "on_launchpad": dig(best, "dexId") in LAUNCHPADS,
        "pool": dig(best, "pairAddress"),
        # Meteora launches with their main pool on PumpSwap are a known trick: that pool can be emptied at any time.
        "side_pool": dig(best, "dexId") == "pumpswap" and any(dig(p, "dexId") == "meteoradbc" for p in pairs),
        "graduated_hours": graduated_hours(chain, pairs, now) if complete else None,
    }


# ---------- Tiers ----------

def classify(t):
    """Return the first matching tier (1-6) or None. Missing data never passes a check."""
    def at_least(key, low):
        return t[key] is not None and t[key] >= low

    def between(key, low, high):
        return t[key] is not None and low <= t[key] <= high

    buys, sells, age = t["buys"], t["sells"], t["age_hours"]
    traded = buys is not None and sells is not None and buys > 0

    if (age is not None and age >= 7 * 24
            and at_least("liquidity", 1_000_000) and at_least("volume24", 3_000_000)
            and between("h1", 5, 25) and at_least("h6", 10) and at_least("h24", 15)
            and traded and buys > sells):
        return 1
    if (at_least("liquidity", 250_000) and at_least("volume24", 1_000_000)
            and between("h1", 25, 120) and t["h6"] is not None and t["h6"] > 0
            and traded and buys >= 1.5 * sells):
        return 2
    # Checked before tiers 3-5, so a fresh graduate always gets its own alert and channel.
    if (t.get("graduated_hours") is not None and t["graduated_hours"] <= GRADUATED_HOURS
            and at_least("liquidity", 10_000) and at_least("volume1", 10_000) and at_least("h1", 5)
            and traded and buys >= 50 and buys >= 0.9 * sells):
        return GRADUATED
    if (age is not None and age < 24
            and at_least("liquidity", 40_000) and between("h1", 25, TOO_LATE)
            and traded and buys >= 1.5 * sells):
        return 3
    if (at_least("liquidity", 50_000) and at_least("volume24", 100_000)
            and between("h1", 10, 25) and traded and buys > sells):
        return 4
    if (at_least("liquidity", 50_000) and at_least("volume24", 100_000)
            and between("h1", 25, 200) and traded and buys >= 1.15 * sells):
        return 5
    if early_graduate(t):
        return GRADUATED
    return None


def early_graduate(t):
    """Easier GRADUATED rules for the first hour. main() only accepts them with a spotless scam check."""
    hours, buys, sells = t.get("graduated_hours"), t["buys"], t["sells"]
    if None in (hours, t["liquidity"], t.get("volume1"), t["h1"], buys, sells, t.get("buys5")):
        return False
    return (hours <= 1 and t["liquidity"] >= 8_000 and t["volume1"] >= 1_000 and t["h1"] > 0
            and buys >= 30 and buys >= 0.8 * sells and t["buys5"] >= 10)


def graduate_allowed(t, flags, locked):
    """The better the scam check, the easier the rules. Serious flags never get this far."""
    if flags == ([], []) and locked is True:
        return True
    # Any warning at all: only when the coin is clearly bigger and buyers clearly lead.
    return t["liquidity"] >= 20_000 and t["volume1"] >= 20_000 and t["buys"] >= 1.2 * t["sells"]


def remember_whale(key, flags):
    """Keep the warning about a huge wallet after it starts selling.

    The warning disappears because the wallet is dumping, which is the worst moment to call a coin clean.
    """
    try:
        first = dig(load_state(PAPER_FILE).get(key), "flags")
    except (OSError, ValueError, AttributeError):  # only a helper, so it must never stop an alert
        return flags
    if not flags or not isinstance(first, list) or any(w.startswith("One wallet holds") for w in flags[0] + flags[1]):
        return flags
    for warning in (w for group in first if isinstance(group, list) for w in group):
        held = re.fullmatch(r"One wallet holds (\d+)%", str(warning))
        if held and int(held[1]) >= 20:
            return flags[0], flags[1] + [f"A wallet that held {held[1]}% has been selling"]
    return flags


def looks_fake(t):
    """Bots trading tiny amounts with themselves. Real coins average $20 or more per trade."""
    trades = (t["buys"] or 0) + (t["sells"] or 0)
    return t["volume1"] is not None and trades >= 100 and t["volume1"] / trades < 10


TOO_LATE = 300  # % in an hour. Of 38 EARLY SCOUT and JUST LAUNCHED coins past this, only 4 doubled after the alert


def launch_ok(t):
    """Rules for JUST LAUNCHED, apart from age."""
    # The 5 minute check matters: many fake launches are traded by bots for a few minutes, then abandoned.
    if None in (t["volume1"], t["h1"], t["buys"], t["sells"], t["buys5"], t["sells5"]):
        return False
    if t["on_launchpad"]:
        # DexScreener shows no liquidity for these, so ask for more trading instead.
        big_enough = t["volume1"] >= 25_000 and t["buys"] >= 250
    else:
        big_enough = (t["liquidity"] or 0) >= 15_000 and t["volume1"] >= 15_000 and t["buys"] >= 75
    # Almost no sells can mean holders are unable to sell, and a rise above 1,000% is usually a fake price.
    return (big_enough and 0 < t["h1"] <= TOO_LATE and t["sells"] >= 20 and t["buys"] >= 1.1 * t["sells"]
            and t["buys5"] >= 10 and t["buys5"] >= t["sells5"])


def should_alert(tier, previous_tier):
    """New coins always alert; known coins only on a climb to tier 1 or 2."""
    return previous_tier is None or (tier in (1, 2) and tier < previous_tier)


def graduated_note(t):
    return f"🎓 Graduated {age_text(t['graduated_hours'])} ago, {money(t['volume1'])} traded in 1h"


def is_watched(entry, now):
    """True while an alerted coin is recent and has not had its DANGER alert. DON'T BUY coins were never suggested."""
    if not isinstance(entry, dict) or entry.get("danger_at") or entry.get("tier") == DONT_BUY:
        return False
    try:
        alerted = datetime.fromisoformat(entry["alerted_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return False
    return now - alerted < WATCH_DAYS * 86400


def add_watched(tokens, state, now):
    """Add watched coins that have dropped off the lists, so DANGER can still see them."""
    for key, entry in state.items():
        chain, _, address = key.partition(":")
        if chain not in FOMO_CHAINS or not address or not is_watched(entry, now):
            continue
        if key not in {token_key(chain, a) for a in tokens.get(chain, [])}:
            tokens.setdefault(chain, []).append(address)


def danger_reason(entry, t):
    """Say what went wrong since the alert, or return None."""
    reasons = []
    if t["h1"] is not None and t["h1"] <= DANGER_H1:
        reasons.append(f"📉 Price -{-t['h1']:.0f}% in 1h")
    price = num(entry.get("price"))
    if price and t.get("price") and t["price"] <= price * DANGER_PRICE:
        reasons.append(f"📉 Price -{(1 - t['price'] / price) * 100:.0f}% since the alert")
    before = num(entry.get("liquidity"))
    if before and t["liquidity"] is not None and t["liquidity"] <= before * DANGER_LIQUIDITY:
        reasons.append(f"💧 Liquidity -{(1 - t['liquidity'] / before) * 100:.0f}% "
                       f"({money(before)} → {money(t['liquidity'])})")
    return "\n".join(reasons) or None


# ---------- Copycats ----------

def name_key(symbol):
    return " ".join(str(symbol or "").split()).lstrip("$").casefold()


def same_name_coins(t, pairs):
    """Return {token_key: liquidity} for other coins in pairs that use this coin's name."""
    own, found = token_key(t["chain"], t["address"]), {}
    for pair in pairs:
        chain, address = dig(pair, "chainId"), dig(pair, "baseToken", "address")
        if not isinstance(chain, str) or not isinstance(address, str):
            continue
        key = token_key(DEX_TO_FOMO.get(chain, chain), address)
        liquidity = num(dig(pair, "liquidity", "usd")) or 0
        if (key != own and liquidity >= COPYCAT_LIQUIDITY
                and name_key(dig(pair, "baseToken", "symbol")) == name_key(t["symbol"])):
            found[key] = max(liquidity, found.get(key, 0))
    return found


def copycat_warning(t, scanned_pairs):
    """Warn when other coins use the same name. It cannot tell which one is the original."""
    if name_key(t["symbol"]) in ("", "unknown"):
        return None
    try:
        query = urllib.parse.quote(t["symbol"][:40], safe="")
        rows = dig(request_json(f"{API}/latest/dex/search?q={query}", attempts=2, timeout=10), "pairs")
    except Exception as err:
        print(f"WARNING: copycat search failed: {type(err).__name__}")
        rows = None
    others = same_name_coins(t, [*scanned_pairs, *(rows if isinstance(rows, list) else [])])
    if not others:
        return None
    bigger = sum(liquidity > (t["liquidity"] or 0) for liquidity in others.values())
    return copycat_text(len(others), bigger)


def copycat_text(others, bigger):
    """Loud only when a bigger coin has the name, since popular names nearly always have small copies."""
    def coins(n, kind):
        return f"{n} {kind} coin{' has' if n == 1 else 's have'} this name"

    if bigger:
        return f"**⚠️ COPYCAT RISK: {coins(bigger, 'bigger')}. Match the address!**"
    return f"🪞 {coins(others, 'smaller')}. Match the address"


def profit_step(entry, t):
    """Return the highest new milestone this coin has reached since its alert, or None."""
    before = num(entry.get("price"))
    # Without real liquidity and sellers, a huge price is usually fake.
    tradable = t["on_launchpad"] or (t["liquidity"] or 0) >= 10_000
    if not before or not t["price"] or not tradable or (t["sells"] or 0) < 20:
        return None
    reached = [m for m in MILESTONES if t["price"] >= m * before and m > (num(entry.get("milestone")) or 0)]
    return max(reached, default=None)


def minutes_since(entry, field, now):
    """Minutes since a time saved in the entry, or infinity when there is none."""
    try:
        return (now - datetime.fromisoformat(entry[field]).timestamp()) / 60
    except (KeyError, TypeError, ValueError):
        return float("inf")


def is_spiking(entry, t, now):
    """Up 20%+ in 5 minutes on real trading."""
    if minutes_since(entry, "alerted_at", now) < SPIKE_WAIT or minutes_since(entry, "spike_at", now) < SPIKE_EVERY:
        return False
    if None in (t["m5"], t["volume5"], t["liquidity"], t["buys5"], t["sells5"]):
        return False
    return (t["m5"] >= 20 and t["volume5"] >= 5_000 and t["liquidity"] >= 10_000
            and t["buys5"] >= 30 and t["sells5"] >= 5 and t["buys5"] >= 0.9 * t["sells5"])


def is_mega_spike(entry, t):
    """Up 50%+ in 5 minutes or 300%+ in an hour, and still being bought. Sent once per coin."""
    if dig(entry, "mega_at") or dig(entry, "warned_at") or None in (t["m5"], t["h1"], t["volume5"], t["volume1"], t["liquidity"], t["buys5"], t["sells5"]):
        return False
    return ((t["m5"] >= 50 or t["h1"] >= 300) and t["m5"] > 0 and t["liquidity"] >= 15_000
            and t["volume1"] >= 25_000 and t["volume5"] >= 5_000
            and t["buys5"] >= 30 and t["sells5"] >= 5 and t["buys5"] >= t["sells5"])


def dont_buy(key, t, flags, locked):
    """Return a DON'T BUY alert when something bad was really found, or None when the check is only unsure."""
    serious, minor = flags or ([], [])
    if locked is False and "Liquidity not locked" not in minor:
        minor = [*minor, "Liquidity not locked"]
    if not (serious or locked is False) or (t["volume1"] or 0) < 50_000:
        return None
    note = f"⛔ Up {t['m5']:.0f}% in 5 minutes and {t['h1']:.0f}% in 1h"
    message = build_message(t, DONT_BUY, reason=note, warning=scam_line((serious + minor, [])))
    return DONT_BUY, key, t, without_ping(message)


def without_ping(message):
    return {**message, "content": message["content"].removesuffix(" @everyone"), "allowed_mentions": {"parse": []}}


def limit_dont_buy(alerts, state, now):
    """Keep only the most traded DON'T BUY alerts, within the hourly and per-name limits."""
    warned = [e for e in state.values() if minutes_since(e, "warned_at", now) < 24 * 60]
    names = {name_key(e.get("symbol")) for e in warned}
    left = DONT_BUY_PER_HOUR - sum(minutes_since(e, "warned_at", now) < 60 for e in warned)
    kept = [a for a in alerts if a[0] != DONT_BUY]
    for alert in sorted((a for a in alerts if a[0] == DONT_BUY), key=lambda a: -a[2]["volume1"]):
        name = name_key(alert[2]["symbol"])
        if left > 0 and name not in names:
            names.add(name)
            left -= 1
            kept.append(alert)
    return kept


def mega_spike(key, entry, t, scanned_pairs):
    """Return a MEGA SPIKE alert if the scam check is clear, a DON'T BUY alert if it failed, or None."""
    if not is_mega_spike(entry, t):
        return None
    flags, locked, blocked = check_coin(t, MEGA_SPIKE)
    if blocked or flags is None or flags[0]:
        print(f"No MEGA SPIKE for {key}: {blocked or 'scam check not clear'}")
        return dont_buy(key, t, flags, locked)
    note = f"🌋 Up {t['m5']:.0f}% in 5 minutes and {t['h1']:.0f}% in 1h"
    if num(dig(entry, "price")) and t["price"]:
        note += f"\n📊 {since_alert(entry, t)}"
    message = build_message(t, MEGA_SPIKE, reason=note, warning=warnings(t, scanned_pairs, flags, locked))
    # Past this it is news, not a chance to be early, so nobody is pinged.
    return MEGA_SPIKE, key, t, without_ping(message) if t["h1"] > TOO_LATE else message


def has_good_signs(entry, t, now):
    """Held up for a while since its alert: price up, liquidity kept, buyers ahead, and not in a wild spike."""
    price, before = num(entry.get("price")), num(entry.get("liquidity"))
    if entry.get("good_at") or minutes_since(entry, "alerted_at", now) < GOOD_WAIT or not price or not before:
        return False
    if None in (t["price"], t["liquidity"], t["volume1"], t["h1"], t["buys"], t["sells"], t["buys5"], t["sells5"]):
        return False
    return (t["price"] >= 1.1 * price and t["liquidity"] >= max(before, 20_000) and t["volume1"] >= 10_000
            and 5 <= t["h1"] <= 100 and t["buys"] >= 50 and t["sells"] >= 20 and t["buys"] >= 1.05 * t["sells"]
            and t["buys5"] >= t["sells5"])


def since_alert(entry, t):
    change = (t["price"] / entry["price"] - 1) * 100
    return f"{change:+.0f}% since the alert ({price_text(entry['price'])} → {price_text(t['price'])})"


def follow_up(key, entry, t, now, scanned_pairs):
    """Return an update for a coin that was already alerted, or None."""
    mega = mega_spike(key, entry, t, scanned_pairs)
    if mega:
        return mega
    if is_spiking(entry, t, now):
        note = f"🔥 Up {t['m5']:.0f}% in 5 minutes, {money(t['volume5'])} traded"
        if num(entry.get("price")) and t["price"]:
            note += f"\n📊 {since_alert(entry, t)}"
        return SPIKE, key, t, build_message(t, SPIKE, reason=note, warning=copycat_warning(t, scanned_pairs))
    if has_good_signs(entry, t, now):
        flags, locked, blocked = check_coin(t, GOOD_SIGNS)
        # "Good signs" needs a scam check that answered and found nothing serious.
        if blocked or flags is None or flags[0]:
            print(f"No GOOD SIGNS for {key}: {blocked or 'scam check not clear'}")
            return None
        note = f"💪 {since_alert(entry, t)}\n💧 Liquidity {money(entry['liquidity'])} → {money(t['liquidity'])}"
        return GOOD_SIGNS, key, t, build_message(t, GOOD_SIGNS, reason=note, warning=warnings(t, scanned_pairs, flags, locked))
    return None


# ---------- Scam check ----------

CANNOT_SELL = "You may not be able to sell it"


def scam_check(t):
    """Return (serious red flags, smaller warnings), or None when there is no data."""
    def load(url):
        try:
            return request_json(url, attempts=2, timeout=15)
        except Exception as err:
            if getattr(err, "code", None) != 404:  # 404 only means the coin is not covered yet
                print(f"WARNING: scam check failed: {type(err).__name__} {getattr(err, 'code', None) or ''}")
            return None

    address = t["address"]
    if t["chain"] == "solana":
        # The full report, because the summary leaves out linked wallets.
        report = load(f"{RUGCHECK_API}/tokens/{address}/report")
        flags = rugcheck_flags(report)
        if flags and is_young(t):  # on older coins these numbers are mostly history
            serious, minor = insider_flags(report)
            flags = flags[0] + serious, flags[1] + minor
        return flags
    chain_id = EVM_CHAIN_IDS[t["chain"]]
    flags = goplus_flags(dig(load(f"{GOPLUS_API}/token_security/{chain_id}?contract_addresses={address}"), "result", address.lower()))
    if t["chain"] in HONEYPOT_CHAINS:
        trapped = dig(load(f"{HONEYPOT_API}/IsHoneypot?address={address}&chainID={chain_id}"), "honeypotResult", "isHoneypot")
        if isinstance(trapped, bool):
            serious, minor = flags or ([], [])
            if trapped and CANNOT_SELL not in serious:
                serious = [CANNOT_SELL, *serious]
            flags = serious, minor
    return flags


RUGCHECK_WORDS = {  # RugCheck's names in plain words
    "Creator history of rugged tokens": "The creator has made scam coins before",
    "Top 10 holders high ownership": "10 wallets hold over 70%",
    "High holder concentration": "10 wallets hold over 50%",
    "High ownership": "A few wallets hold over 80%",
    "Mutable metadata": "The creator can change its name and picture",
}
WHAT_IT_MEANS = (  # start of a flag -> what could happen
    ("Linked wallets got", "They can all sell at once and crash it"),
    ("One wallet holds", "If they sell, the price crashes"),
    ("A wallet that held", "It may still be dumping on buyers"),
    ("10 wallets hold", "If they sell, the price crashes"),
    ("A few wallets hold", "If they sell, the price crashes"),
    ("Liquidity not locked", "The owner can pull the money out at any time"),
    (CANNOT_SELL, "Your money could get stuck"),
    ("The creator has made", "They could do it again"),
    ("Creator linked to", "They could do it again"),
    ("Only ", "The trading may be faked"),
    ("Hidden owner", "Someone may still control this coin"),
    ("Trading can be paused", "You could get stuck holding it"),
    ("More coins can be created", "That can crash the price"),
    ("Code is hidden", "Nobody can check what it does"),
)


def insider_flags(report):
    """Signs that a small group controls a new coin. Returns (serious, minor)."""
    serious, minor = [], []
    supply = num(dig(report, "token", "supply")) or 0
    networks = dig(report, "insiderNetworks")
    # Networks can overlap, so use the biggest one instead of adding them up.
    linked = max((num(dig(n, "tokenAmount")) or 0 for n in networks), default=0) if isinstance(networks, list) else 0
    share = linked / supply if supply else 0
    if 0.1 <= share <= 1:
        (serious if share >= 0.25 else minor).append(f"Linked wallets got {share * 100:.0f}% of the coins")
    accounts, holders = dig(report, "knownAccounts"), dig(report, "topHolders")
    people = [num(dig(h, "pct")) or 0 for h in (holders if isinstance(holders, list) else [])
              if dig(accounts, str(dig(h, "owner")), "type") not in ("AMM", "LOCKER")]
    top = sum(sorted(people, reverse=True)[:10])
    if 35 <= top <= 50:  # RugCheck already warns above 50%
        minor.append(f"10 wallets hold {top:.0f}%")
    count = num(dig(report, "totalHolders"))
    if count and count < 150:
        minor.append(f"Only {count:.0f} holders")
    return serious, minor


def rugcheck_flags(report):
    risks = dig(report, "risks")
    if not isinstance(report, dict) or "score" not in report or not isinstance(risks, (list, type(None))):
        return None
    serious, minor = [], []
    for risk in risks or []:
        name = re.sub(r"[^A-Za-z0-9 %.,()-]", "", str(dig(risk, "name")))[:50]
        if "LP Unlocked" in name:
            minor.append("Liquidity not locked")
        elif name.startswith(("Low Liquidity", "Low amount of LP", "Copycat")):
            continue  # already covered by the bot's own checks
        else:
            share = num(str(dig(risk, "value") or "").rstrip("%"))
            text = RUGCHECK_WORDS.get(name, name)
            if name == "Single holder ownership":
                text = f"One wallet holds {share:.0f}%" if share else "One wallet holds a lot of it"
            (serious if dig(risk, "level") == "danger" else minor).append(text)
    return list(dict.fromkeys(serious)), list(dict.fromkeys(minor))


def goplus_flags(data):
    if not isinstance(data, dict):
        return None
    serious, minor = [], []
    yes = lambda key: str(data.get(key)) == "1"
    tax = num(data.get("sell_tax")) or 0
    scams = num(data.get("honeypot_with_same_creator")) or 0
    if yes("is_honeypot") or yes("cannot_sell_all"):
        serious.append(CANNOT_SELL)
    if scams > 0:
        # A single link is weak evidence; large, established coins can have one.
        (serious if scams > 1 else minor).append(f"Creator linked to {scams:,.0f} scam coin{'' if scams == 1 else 's'}")
    if tax >= 0.05:
        (serious if tax >= 0.2 else minor).append(f"{tax * 100:.0f}% tax when you sell")

    def biggest_wallet(key):
        # Contracts, locks and burn addresses are not a person who can dump.
        rows = data.get(key) if isinstance(data.get(key), list) else []
        return max((num(dig(r, "percent")) or 0 for r in rows
                    if not dig(r, "tag") and str(dig(r, "is_contract")) != "1" and str(dig(r, "is_locked")) != "1"
                    and not str(dig(r, "address")).lower().endswith(("dead", "000000"))), default=0)

    top = biggest_wallet("holders")
    if 0.2 <= top < 0.98:  # nearly 100% means the data is from before trading started
        (serious if top >= 0.5 else minor).append(f"One wallet holds {top * 100:.0f}%")
    if biggest_wallet("lp_holders") >= 0.5:
        minor.append("Liquidity not locked")
    for key, text in (("hidden_owner", "Hidden owner"), ("transfer_pausable", "Trading can be paused"),
                      ("is_mintable", "More coins can be created")):
        if yes(key):
            minor.append(text)
    if str(data.get("is_open_source")) == "0":
        minor.append("Code is hidden")
    if not serious and not minor and not num(data.get("holder_count")):
        return None  # GoPlus has not finished looking at this coin
    return serious, minor


def burned_share(chain, pool):
    """Share of a pool's ownership tokens sent to dead addresses, or None if the pool has no such tokens."""
    def call(data):
        result = dig(request_json(EVM_RPC[chain], {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                                   "params": [{"to": pool, "data": data}, "latest"]}, attempts=2), "result")
        return int(result, 16) if isinstance(result, str) and re.fullmatch(r"0x[0-9a-fA-F]+", result) else None

    supply = call("0x18160ddd")  # totalSupply()
    if not supply:
        return None
    dead = [call("0x70a08231" + address.rjust(64, "0")) for address in ("0", "dead")]  # balanceOf(address)
    return sum(amount or 0 for amount in dead) / supply


def liquidity_locked(t, flags):
    """True when nobody can pull the money out, False when somebody can, None when it cannot be confirmed."""
    if t["on_launchpad"]:
        return True  # held by the launchpad itself
    if t["side_pool"]:
        return False
    if t["chain"] == "solana":
        return None if flags is None else "Liquidity not locked" not in flags[1]
    if t["chain"] not in EVM_RPC or not re.fullmatch(r"0x[0-9a-fA-F]{40}", str(t["pool"])):
        return None
    try:
        share = burned_share(t["chain"], t["pool"])
    except Exception as err:
        print(f"WARNING: liquidity check failed: {type(err).__name__}")
        return None
    return None if share is None else share >= 0.9


def is_young(t):
    return t["age_hours"] is None or t["age_hours"] < YOUNG_HOURS


def check_coin(t, tier):
    """Return (scam flags, locked, reason to block this alert or None)."""
    if is_young(t) and t["side_pool"] and not t["on_launchpad"]:
        return None, False, "liquidity can be pulled out"  # already certain, so save the lookup
    if tier in BLOCKED_TIERS and looks_fake(t):
        return None, None, "the trading looks fake"
    flags, locked = scam_check(t), None
    if is_young(t):
        locked = liquidity_locked(t, flags)
        if locked is not True:
            return flags, locked, "liquidity can be pulled out" if locked is False else "could not confirm locked liquidity"
    if flags and flags[0] and (tier in BLOCKED_TIERS or is_young(t)):
        return flags, locked, ", ".join(flags[0])
    return flags, locked, None


def scam_line(flags, locked=None):
    if flags and not any(flags):
        # "###" is Discord's large text. Only a completely clean result gets it.
        return f"### ✅ PASSED SCAM CHECK\n**No red flags found{', liquidity locked 🔒' if locked else ''}** (insiders can still dump it)"
    if locked:
        return "🔒 Liquidity locked\n" + scam_line(flags)
    if flags is None:
        return "🛡️ Scam check: no data yet, be extra careful"
    serious, minor = flags
    # The clearest warnings first: those that say what could happen.
    lines, said = [], set()
    for flag in sorted(serious, key=flag_rank) + sorted(minor, key=flag_rank):
        meaning = dict(WHAT_IT_MEANS).get(flag_start(flag))
        if meaning is None or meaning not in said:  # each danger once, so one cannot crowd out the others
            said.add(meaning)
            lines.append(f"{flag}. {meaning}" if meaning else flag)
    lines = lines[:3]
    if serious:
        return "### 🚩 RED FLAGS, BE VERY CAREFUL\n" + "\n".join(f"**• {line}**" for line in lines)
    return "**⚠️ Watch out:**\n" + "\n".join(f"• {line}" for line in lines)


def flag_start(flag):
    return next((start for start, _ in WHAT_IT_MEANS if flag.startswith(start)), None)


def flag_rank(flag):
    return [*(start for start, _ in WHAT_IT_MEANS), None].index(flag_start(flag))


def crash_warnings(t, tier):
    """Warnings from the coin's own numbers, for coins that could drop fast even if they are not a scam."""
    lines = []
    if tier not in (DANGER, SPIKE, MEGA_SPIKE, DONT_BUY):  # those already say it
        if (t.get("m5") or 0) >= 30:
            lines.append(f"🎢 Already up {t['m5']:.0f}% in 5 minutes. It could drop right back")
        elif (t["h1"] or 0) >= 100:
            lines.append(f"🎢 Already up {t['h1']:.0f}% in 1h. It could drop right back")
    if tier != DANGER and t["liquidity"] and t["liquidity"] < 20_000:
        lines.append(f"🫧 Small pool ({money(t['liquidity'])}). A few big sells can crash it")
    return "\n".join(f"**{line}**" for line in lines) or None


# ---------- State ----------

def load_state(path=None):
    # A corrupt file raises on purpose: starting empty would repeat every old alert.
    path = path or STATE_FILE
    if not path.exists():
        return {}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return state


def save_state(state, path=None):
    path = path or STATE_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------- Discord ----------

def money(value):
    if value is None:
        return "n/a"
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= size:
            return f"${value / size:.2f}{suffix}"
    return f"${value:.0f}"


def percent(value):
    return "n/a" if value is None else f"{value:+.1f}%"


def age_text(hours):
    if hours is None:
        return "n/a"
    return f"{hours:.1f} hours" if hours < 48 else f"{hours / 24:,.0f} days"


def price_text(value):
    """Plain decimal with 4 significant digits, e.g. $0.00002046."""
    if not value or value <= 0:
        return "n/a"
    decimals = max(2, 3 - math.floor(math.log10(value)))
    return f"${value:,.{decimals}f}"


def pressure_tip(t):
    """Who is winning now: the last 5 minutes if there are enough trades, else the last hour."""
    buys, sells, label = t.get("buys5"), t.get("sells5"), "5m"
    if buys is None or sells is None or buys + sells < 10:
        buys, sells, label = t["buys"], t["sells"], "1h"
    if buys is None or sells is None or buys + sells == 0:
        return None
    trades = f"{buys:.0f} buys / {sells:.0f} sells ({label})"
    share = buys / (buys + sells)
    hour_share = t["buys"] / (t["buys"] + t["sells"]) if t["buys"] and t["sells"] is not None else 0
    if share < 0.45:
        return f"🔴 Sellers winning: {trades}"
    if label == "5m" and share < hour_share - 0.05:
        return f"🟡 Buying slowing: {trades}"
    if share < 0.55:
        return f"🟡 About even: {trades}"
    return f"🟢 Buyers winning: {trades}"


def exit_levels(t):
    """Return (target %, cut-loss %) scaled to the coin's own 1h move, or None.

    Cut loss is halfway back to the price an hour ago (at least 5% away, so normal
    wobble does not reach it). Target is twice that distance.
    """
    if not t.get("price") or t["h1"] is None or t["h1"] <= 0:
        return None
    full_drop = 1 - 1 / (1 + t["h1"] / 100)  # the fall if the whole 1h move reverses
    risk = max(full_drop / 2, 0.05)
    return risk * 200, -risk * 100


def slippage_tip(t):
    """Sale size that loses about 5% to slippage in a standard 50/50 pool.

    Selling x into a pool holding q dollars on the other side loses x / (q + x).
    """
    if t["liquidity"] is None:
        return None
    size = t["liquidity"] / 2 * 0.05 / 0.95
    if size < 50:
        return "🚱 Almost no liquidity, may be hard to sell"
    return f"💧 Selling ~{money(size)}+ loses 5%+ to slippage"


def coin_tips(t, tier):
    """Short tips worked out from this coin's own numbers."""
    if tier == DONT_BUY:
        return None  # the trades may be fake, so "buyers winning" would mislead
    lines = [pressure_tip(t)]
    levels = None if tier == DANGER else exit_levels(t)
    if levels:
        for name, change in zip(("💰 Target", "✂️ Cut loss"), levels):
            lines.append(f"{name}: {price_text(t['price'] * (1 + change / 100))} ({change:+.0f}%)")
    lines.append(slippage_tip(t))
    return "\n".join(f"**{line}**" for line in lines if line)


def count(value):
    return "n/a" if value is None else f"{value:.0f}"


def build_message(t, tier, upgraded=False, reason=None, warning=None):
    badge, color = TIERS[tier]
    # Symbols are chosen by strangers, so strip line breaks and escape markdown.
    symbol = re.sub(r"([\\*_~`|>\[\]()<#@:])", r"\\\1", " ".join(t["symbol"].split())[:40])
    link = f"https://fomo.family/tokens/{t['chain']}/{t['address']}"
    heading = f"{badge}{' (UPGRADE)' if upgraded else ''}: {symbol} on {t['chain']}"

    def field(name, value, inline=True):
        return {"name": name, "value": value, "inline": inline}

    return {
        "content": f"{heading} @everyone",
        "allowed_mentions": {"parse": ["everyone"]},  # never users or roles named in a coin symbol
        "embeds": [{
            "title": heading,
            "url": link,
            "color": color,
            "description": "\n".join(filter(None, [warning, crash_warnings(t, tier), f"ℹ️ {MEANINGS[tier][0]}", f"👉 {MEANINGS[tier][1]}", reason, coin_tips(t, tier)])),
            "fields": [
                field("Token", symbol),
                field("Chain", t["chain"]),
                field("Liquidity", money(t["liquidity"])),
                field("Market cap", money(t.get("market_cap"))),
                field("24h volume", money(t["volume24"])),
                field("1h change", percent(t["h1"])),
                field("6h change", percent(t["h6"])),
                field("1h buys / sells", f"{count(t['buys'])} / {count(t['sells'])}"),
                field("Age", age_text(t["age_hours"])),
                field("Socials", t.get("socials") or "None listed"),
                field("Contract address", f"`{t['address']}`", False),
                field("Open in fomo", link, False),
            ],
            "footer": {"text": "Formula based on this coin's numbers, not advice"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    }


def is_clean(flags, locked, warning):
    """True when every scam check answered, nothing was found, and no bigger coin has the same name."""
    return flags == ([], []) and locked is True and "COPYCAT RISK" not in (warning or "")


def highlight(message):
    """Make a clean graduated coin stand out: big banner, gold colour and a star in the title."""
    embed = message["embeds"][0]
    return {**message, "content": f"# 🌟 NO SCAM SIGNS FOUND 🌟\n{message['content']}",
            "embeds": [{**embed, "title": f"🌟 {embed['title']}", "color": 0xFFD700}]}


def send_test(webhook):
    """Send an example alert, so the test covers the same layout as a real one."""
    example = {
        "chain": "solana", "address": "So11111111111111111111111111111111111111112", "symbol": "EXAMPLE", "price": 0.00002046,
        "liquidity": 12_345, "volume24": 654_321, "h1": 123, "h6": 4.5, "h24": 6.7,
        "buys": 20, "sells": 10, "buys5": 9, "sells5": 4, "age_hours": 72,
    }
    message = build_message(example, 4, warning=f"{copycat_text(3, 1)}\n{scam_line(([], []), True)}")
    message["allowed_mentions"] = {"parse": []}  # a test should not ping the server
    message["content"] = "✅ fomo-snitch is connected. This is a TEST with made-up numbers, not a coin alert."
    message["embeds"][0]["title"] = "TEST: this is what an alert looks like"
    channels = {}
    for tier in SEND_ORDER:
        channels.setdefault(channel(tier, webhook)[1], []).append(TIERS[tier][0])
    intro = message["content"]
    for url, names in channels.items():
        sample = {**message, "content": f"{intro}\n**This channel gets:** {', '.join(names)}"}
        request_json(url, highlight(sample) if TIERS[GRADUATED][0] in names else sample)
    print(f"Tested {len(channels)} channels")


# ---------- Sending ----------

def channel(tier, webhook, first_tier=None):
    """Return (secret name, URL) for an alert.

    Follow-up alerts use the updates channel, or else the channel of the coin's first alert.
    """
    for secret in (CHANNELS.get(tier), CHANNELS.get(first_tier)):
        url = os.environ.get(secret or "", "").strip()
        if url:
            return secret, url
    return "DISCORD_WEBHOOK", webhook


def already_crashed(t):
    """True when the live price is 30%+ below the price the alert is based on, which can be a minute old."""
    if t["chain"] != "solana" or not t["price"]:
        return False
    try:
        live = num(dig(request_json(f"{LIVE_PRICE_API}?ids={t['address']}", attempts=1, timeout=6), t["address"], "usdPrice"))
    except Exception as err:
        print(f"WARNING: live price check failed: {type(err).__name__} {getattr(err, 'code', None) or ''}")
        return False
    return live is not None and live <= 0.7 * t["price"]


def deliver(alerts, state, webhook, dry_run, path=None):
    """Send alerts and save each one that Discord accepts. Returns (sent, failed)."""
    sent, failed, down = 0, 0, set()
    for tier, key, token, message in alerts:
        if tier not in (DANGER, DONT_BUY) and already_crashed(token):
            print(f"Not sent {key}: the price already crashed")
            continue  # not saved, so it can still alert later if it recovers
        if dry_run:
            print(json.dumps(message, indent=2, ensure_ascii=False))
            continue
        secret, url = channel(tier, webhook, dig(state.get(key), "tier") if tier in FOLLOW_UPS else None)
        if url in down:
            continue
        try:
            request_json(url, message)
        except Exception as err:
            # Not saved, so the next run tries this coin again.
            failed += 1
            code = getattr(err, "code", None)
            print(f"ERROR: Discord alert failed for {key}: {type(err).__name__} {code or ''}")
            if code == 400:
                continue  # only this message was rejected
            if code in (401, 403, 404):
                print(f"ERROR: Discord refused the webhook. Update the {secret} secret.")
            down.add(url)  # leave this channel's other alerts for the next run
            continue
        sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if tier == DANGER:
            state[key]["danger_at"] = sent_at
        elif tier == DONT_BUY and key in state:
            state[key]["warned_at"] = sent_at
        elif tier == MEGA_SPIKE and key in state:
            state[key]["mega_at"] = state[key]["spike_at"] = sent_at  # so SPIKING NOW does not repeat it
        elif tier == SPIKE:
            state[key]["spike_at"] = sent_at
        elif tier == GOOD_SIGNS:
            state[key]["good_at"] = sent_at
        elif tier == PROFIT:
            state[key]["milestone"] = profit_step(state[key], token)
        else:
            state[key] = {
                "symbol": token["symbol"],
                "tier": tier,
                "tier_name": TIERS[tier][0].split(" ", 1)[1],
                "liquidity": token["liquidity"],
                "price": token["price"],
                # Kept so the rules can be tuned later from how each coin turned out.
                "stats": {name: token[name] for name in ("age_hours", "volume1", "h1", "buys", "sells", "on_launchpad")},
                "alerted_at": sent_at,
            }
            if tier == DONT_BUY:
                state[key]["warned_at"] = sent_at
            if tier == MEGA_SPIKE:
                state[key]["mega_at"] = state[key]["spike_at"] = sent_at
        save_state(state, path)
        sent += 1
        time.sleep(0.5)
    return sent, failed


def warnings(t, scanned_pairs, flags, locked):
    return "\n".join(filter(None, [copycat_warning(t, scanned_pairs), scam_line(flags, locked)]))


# ---------- Brand-new coins ----------

def fetch_new_coins(now):
    """Return {token_key: created_seconds} for pools opened in the last hour."""
    # Solana fills more than a page a minute, so it gets two. Ethereum and Monad are slow, so they take turns.
    lists = [("solana", 1), ("solana", 2), ("bnb", 1), ("base", 1), (("ethereum", "monad")[int(now // 60) % 2], 1)]
    found, failures = {}, 0
    for chain, page in lists:
        try:
            found.update(new_pools(chain, page, now, attempts=3))
        except Exception as err:
            failures += 1
            print(f"WARNING: {chain} new coin list failed: {err}")
    if failures == len(lists):
        raise RuntimeError("every new coin list failed")
    return found


def new_pools(chain, page, now, attempts):
    """One page of GeckoTerminal's newest pools as {token_key: created_seconds}."""
    found = {}
    rows = dig(request_json(f"{GECKO_API}/networks/{GECKO_NETWORKS[chain]}/new_pools?page={page}", attempts=attempts), "data")
    for row in rows if isinstance(rows, list) else []:
        token_id = dig(row, "relationships", "base_token", "data", "id")
        address = token_id.partition("_")[2] if isinstance(token_id, str) else ""
        try:
            created = datetime.fromisoformat(dig(row, "attributes", "pool_created_at").replace("Z", "+00:00")).timestamp()
        except (AttributeError, TypeError, ValueError):
            continue
        if re.fullmatch(r"[A-Za-z0-9]+", address) and now - created <= NEW_MINUTES[1] * 60:
            found[token_key(chain, address)] = int(created)
    return found


def solana_rpc(method, *params):
    return dig(request_json(SOLANA_RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}, attempts=2, timeout=8), "result")


def chain_graduates(now):
    """{token_key: graduated_seconds} for the latest pump.fun graduates, read straight from the blockchain.

    New pool lists are a minute or two behind and skip many coins. This one is seconds behind and has them all.
    """
    rows = solana_rpc("getSignaturesForAddress", PUMP_MIGRATION, {"limit": 40, "commitment": "confirmed"})
    if not isinstance(rows, list):
        raise ValueError("no list of graduations")
    recent = [(r["signature"], r["blockTime"]) for r in rows if isinstance(r, dict) and r.get("signature") and not r.get("err")
              and now - (num(r.get("blockTime")) or 0) <= NEW_MINUTES[1] * 60]

    def coins(item):
        try:
            tx = solana_rpc("getTransaction", item[0], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"})
        except Exception:
            return None
        balances = dig(tx, "meta", "postTokenBalances")
        return {str(dig(b, "mint")) for b in balances if str(dig(b, "mint")).endswith("pump")} if isinstance(balances, list) else None

    found, failed = {}, 0
    with ThreadPoolExecutor(3) as pool:
        for (_, at), mints in zip(recent, pool.map(coins, recent)):
            failed += mints is None
            for mint in mints or ():
                found.setdefault(token_key("solana", mint), at)
    if failed:
        print(f"WARNING: {failed} of {len(recent)} graduations could not be read")
    return found


def fresh_graduates(state, now):
    """Solana addresses from the last hour of new coins that now trade in a normal pool.

    Trending lists can take many minutes to show a coin that just graduated. The new coin scan has usually seen it already.
    """
    try:
        memory = load_state(NEW_COINS_FILE)
    except (OSError, ValueError) as err:  # only a helper, so it must never stop the main scan
        print(f"WARNING: new coin memory could not be read: {type(err).__name__}")
        memory = {}
    known = {key: at for key, at in memory.items() if now - (num(at) or 0) <= NEW_MINUTES[1] * 60}
    graduated = {}
    with ThreadPoolExecutor(2) as pool:
        on_chain, listed = pool.submit(chain_graduates, now), pool.submit(new_pools, "solana", 1, now, 1)
    try:
        known.update(listed.result())
    except Exception as err:
        print(f"WARNING: solana new coin list failed: {err}")
    try:
        graduated = on_chain.result()
        print(f"Graduated on the blockchain: {len(graduated)} coins, {len(graduated.keys() - known.keys())} of them not in the other lists")
    except Exception as err:
        print(f"WARNING: blockchain graduations failed: {type(err).__name__} {err}")
    known.update(graduated)
    addresses = [key.split(":", 1)[1] for key in known if key.startswith("solana:") and key not in state]

    def look(batch):
        try:
            rows = request_json(f"{API}/tokens/v1/solana/{','.join(batch)}", attempts=2)
        except Exception as err:
            print(f"WARNING: a new solana coin batch failed: {err}")
            return []
        return own_pairs(rows, "solana", {token_key("solana", a) for a in batch})

    found = {}
    with ThreadPoolExecutor(LOOKUP_WORKERS) as pool:
        for rows in pool.map(look, [addresses[i:i + BATCH_SIZE] for i in range(0, len(addresses), BATCH_SIZE)]):
            for key, pair in rows:
                t = summarize("solana", [pair], now)
                # A little under the GRADUATED limits, because this first look may be a smaller pool.
                if not t["on_launchpad"] and (t["liquidity"] or 0) >= 6_000 and (t["volume1"] or 0) >= 4_000:
                    found[key.split(":", 1)[1]] = t["volume1"]
    best = sorted(found, key=found.get, reverse=True)[:40]
    print(f"Fresh graduates: {len(best)} of {len(addresses)} new solana coins")
    return best


def busy_coins(keys):
    """Cheap first look, 30 coins per request: keep only the coins that pass the launch rules."""
    busy = {}
    for chain in sorted({key.split(":", 1)[0] for key in keys}):
        addresses = [key.split(":", 1)[1] for key in keys if key.startswith(chain + ":")]
        for i in range(0, len(addresses), BATCH_SIZE):
            batch = addresses[i:i + BATCH_SIZE]
            try:
                rows = request_json(f"{API}/tokens/v1/{FOMO_TO_DEX.get(chain, chain)}/{','.join(batch)}", attempts=2)
            except Exception as err:
                print(f"WARNING: a new {chain} coin batch failed: {err}")
                continue
            for key, pair in own_pairs(rows, chain, {token_key(chain, a) for a in batch}):
                if launch_ok(summarize(chain, [pair], time.time())):
                    busy[key] = key.split(":", 1)[1]
    return busy


def scan_new_coins(webhook, dry_run):
    """Remember new coins for an hour and alert when one gets real trading."""
    now = time.time()
    launched = load_state(LAUNCHED_FILE)
    state = {**launched, **load_state()}
    known = {key: at for key, at in load_state(NEW_COINS_FILE).items() if now - (num(at) or 0) <= NEW_MINUTES[1] * 60}
    known.update(fetch_new_coins(now))
    if not dry_run:
        save_state(known, NEW_COINS_FILE)

    tokens = {}
    for key, address in busy_coins([k for k, at in known.items()
                                    if k not in state and now - at >= NEW_MINUTES[0] * 60]).items():
        tokens.setdefault(key.split(":", 1)[0], []).append(address)
    grouped, complete = fetch_pairs(tokens)

    # The same coin name is often launched many times in a row, so alert one per name per day.
    day_ago = datetime.fromtimestamp(now - 86400, timezone.utc).isoformat()
    names = {name_key(e.get("symbol")) for e in state.values()
             if isinstance(e, dict) and e.get("tier") == LAUNCHED and str(e.get("alerted_at")) > day_ago}
    passed = []
    for key in complete:
        token = summarize(key.split(":", 1)[0], grouped[key], now)
        # Old coins open new pools too; the full pair list shows their real age.
        if launch_ok(token) and token["age_hours"] is not None and token["age_hours"] * 60 <= NEW_MINUTES[1]:
            passed.append((key, token))
    passed.sort(key=lambda item: -item[1]["volume1"])
    alerts = []
    for key, token in passed:
        if len(alerts) < NEW_MAX_ALERTS and name_key(token["symbol"]) not in names:
            flags, locked, blocked = check_coin(token, LAUNCHED)
            if blocked:
                print(f"Blocked {key}: {blocked}")
                continue
            names.add(name_key(token["symbol"]))
            note = f"🆕 Launched {token['age_hours'] * 60:.0f} minutes ago, {money(token['volume1'])} traded in 1h"
            if token["on_launchpad"]:
                note += "\n🐣 Still on its launchpad, not in open trading yet"
            message = build_message(token, LAUNCHED, reason=note, warning=warnings(token, [], flags, locked))
            # Nearly all of these crash, so they are posted without a ping.
            alerts.append((LAUNCHED, key, token, without_ping(message)))
    sent, failed = deliver(alerts, launched, webhook, dry_run, LAUNCHED_FILE)
    print(f"Watching {len(known)} new coins, {len(passed)} passed the rules, {sent} alerts sent, {failed} failed")
    return 1 if failed else 0


# ---------- Pretend trades ----------

PAPER_MINUTES = 60
PAPER_CHECKS = (1, 2, 3, 5, 10, 15, 30, 45, 60)
PAPER_LEVELS = (0.3, 0.5, 0.7, 0.8, 1.25, 1.5, 2, 3, 5, 10)
PAPER_NEW = 8       # per scan, because each one needs a scam check
PAPER_DAYS = 4


def track_paper(grouped, complete, now):
    """Pretend to buy every fresh Solana graduate, alerted or not, and note what its price does for an hour.

    This shows which numbers winners really share, including for coins the rules skipped. No money is involved.
    """
    book = {key: e for key, e in load_state(PAPER_FILE).items() if now - e["at"] < PAPER_DAYS * 86400}
    added = 0
    for key in sorted(complete):
        if added == PAPER_NEW or key in book or not key.startswith("solana:"):
            continue
        t = summarize("solana", grouped[key], now)
        if (t["graduated_hours"] is None or t["graduated_hours"] > 0.5 or t["side_pool"] or not t["price"]
                or (t["liquidity"] or 0) < 6_000 or (t["volume1"] or 0) < 3_000):
            continue
        flags = scam_check(t)
        numbers = ("liquidity", "volume1", "volume5", "m5", "h1", "buys", "sells", "buys5", "sells5", "graduated_hours", "age_hours")
        book[key] = {"symbol": t["symbol"][:20], "at": round(now), "price": None, "listed": t["price"], "stats": {n: t[n] for n in numbers},
                     "flags": flags, "locked": liquidity_locked(t, flags), "path": {}, "hit": {}, "max": 1, "min": 1}
        added += 1

    watched = update_prices(book, now)
    save_state(book, PAPER_FILE)
    print(f"Pretend trades: {added} new, {watched} being watched, {len(book)} in total")


def update_prices(book, now):
    """Note the live price of every pretend trade from the last hour. Returns how many there are."""
    active = [key for key, e in book.items() if now - e["at"] <= PAPER_MINUTES * 60 + 90]
    for i in range(0, len(active), 50):
        ids = [key.split(":", 1)[1] for key in active[i:i + 50]]
        if i:
            time.sleep(1.1)
        prices = request_json(f"{LIVE_PRICE_API}?ids={','.join(ids)}", attempts=1, timeout=10)
        for address in ids:
            price = num(dig(prices, address, "usdPrice"))
            if price:
                note_price(book[f"solana:{address}"], price, now)
    return len(active)


def note_price(e, price, now):
    if e["price"] is None:
        e["price"] = price  # the live price, since that is what a buyer would pay
    times, minute = price / e["price"], round((now - e["at"]) / 60, 1)
    e["max"], e["min"] = max(e["max"], round(times, 3)), min(e["min"], round(times, 3))
    for level in PAPER_LEVELS:
        if str(level) not in e["hit"] and (times >= level if level > 1 else times <= level):
            e["hit"][str(level)] = minute
    for check in PAPER_CHECKS:
        if str(check) not in e["path"] and minute >= check - 0.5:
            e["path"][str(check)] = round(times, 3)


# ---------- About to graduate ----------

def climbing_launchpad_coins():
    """Solana addresses of any age, still on pump.fun, from what is trending right now."""
    found, failures = {}, 0
    for page in range(1, 6):
        try:
            rows = dig(request_json(f"{GECKO_API}/networks/solana/trending_pools?duration=5m&page={page}", attempts=1), "data")
        except Exception as err:
            failures += 1
            print(f"WARNING: trending page {page} failed: {err}")
            continue
        for row in rows if isinstance(rows, list) else []:
            address = str(dig(row, "relationships", "base_token", "data", "id")).partition("_")[2]
            # This list can be a minute behind, so let coins in from well under the limit.
            if (dig(row, "relationships", "dex", "data", "id") == "pump-fun" and re.fullmatch(r"[A-Za-z0-9]+", address)
                    and (num(dig(row, "attributes", "fdv_usd")) or 0) >= ALMOST_CAP[0] / 2):
                found[address] = True
    if failures == 5:
        raise RuntimeError("every trending page failed")
    return list(found)


def almost_ok(t):
    """Rules for ABOUT TO GRADUATE. Age does not matter: old coins can wake up too."""
    if not t["on_launchpad"] or None in (t.get("market_cap"), t["m5"], t["volume5"], t["buys5"], t["sells5"]):
        return False
    return (ALMOST_CAP[0] <= t["market_cap"] <= ALMOST_CAP[1] and t["m5"] > 0 and t["volume5"] >= 3_000
            and t["buys5"] >= 30 and t["sells5"] >= 5 and t["buys5"] >= 1.1 * t["sells5"])


def fast_bot_almost(now):
    """(is it running, {token_keys it already alerted}). It sees new coins within seconds, so this scan leaves those to it."""
    url = os.environ.get("FAST_ALERTS_URL", "").strip()
    if not url:
        return False, set()
    try:
        data = request_json(re.sub(r"/alerts$", "/almost", url), attempts=1, timeout=8)
    except Exception as err:  # never the message: it could show the address
        print(f"WARNING: the fast bot could not be read: {type(err).__name__} {getattr(err, 'code', None) or ''}")
        return False, set()
    sending = dig(data, "discord", "on") is True and dig(data, "discord", "status") == 200
    coins = dig(data, "coins")
    return (sending and now - (num(dig(data, "lastTick")) or 0) / 1000 < 120,
            {token_key("solana", a) for a in coins} if isinstance(coins, dict) else set())


def scan_almost(webhook, dry_run):
    """Alert pump.fun coins that are close to graduating, without a ping."""
    now = time.time()
    state = load_state(ALMOST_FILE)
    addresses = climbing_launchpad_coins()
    grouped, _ = fetch_pairs({"solana": addresses}) if addresses else ({}, set())
    tokens = sorted(((key, summarize("solana", pairs, now)) for key, pairs in grouped.items()), key=lambda i: -(i[1]["volume5"] or 0))
    day_ago = datetime.fromtimestamp(now - 86400, timezone.utc).isoformat()
    # The same name is often launched many times in a row, so alert one per name per hour.
    hour_ago = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
    names = {name_key(e.get("symbol")) for e in state.values() if str(e.get("alerted_at")) > hour_ago}
    graduated = {**load_state(LAUNCHED_FILE), **load_state()}
    running, already = fast_bot_almost(now)
    alerts, passed = [], [(key, t) for key, t in tokens if almost_ok(t) and key not in already
                          and not (running and t["age_hours"] is not None and t["age_hours"] < 1)]
    for key, t in passed:
        if (len(alerts) == ALMOST_MAX_ALERTS or str(dig(state.get(key), "alerted_at") or "") > day_ago or name_key(t["symbol"]) in names
                or dig(graduated.get(key), "tier") == GRADUATED):
            continue
        flags, locked, blocked = check_coin(t, ALMOST)
        if blocked:
            print(f"Blocked {key}: {blocked}")
            continue
        names.add(name_key(t["symbol"]))
        note = f"🔥 Worth {money(t['market_cap'])} now, {money(t['volume5'])} traded in 5 minutes. Most graduate at about $25K"
        alerts.append((ALMOST, key, t, without_ping(build_message(t, ALMOST, reason=note, warning=warnings(t, [], flags, locked)))))
    sent, failed = deliver(alerts, state, webhook, dry_run, ALMOST_FILE)
    print(f"Found {len(addresses)} coins climbing on pump.fun, {len(passed)} passed the rules, {sent} alerts sent, {failed} failed")
    if not dry_run:
        try:
            track_almost(tokens, state, now)
        except Exception as err:  # alerts matter more than statistics
            print(f"WARNING: pretend trades failed: {type(err).__name__} {err}")
    return 1 if failed else 0


def track_almost(tokens, state, now):
    """Pretend to buy every climbing pump.fun coin, alerted or not, to see which ones are worth an alert."""
    book = {key: e for key, e in load_state(ALMOST_PAPER_FILE).items() if now - e["at"] < PAPER_DAYS * 86400}
    for key, t in tokens:
        if key not in book and t["on_launchpad"] and t["price"]:
            numbers = ("market_cap", "volume1", "volume5", "m5", "h1", "buys", "sells", "buys5", "sells5", "age_hours")
            book[key] = {"symbol": t["symbol"][:20], "at": round(now), "price": None, "listed": t["price"],
                         "stats": {n: t.get(n) for n in numbers}, "path": {}, "hit": {}, "max": 1, "min": 1}
        if key in book and key in state and "alert" not in book[key]:
            book[key]["alert"] = {"at": state[key]["alerted_at"], "price": state[key]["price"]}
    watched = update_prices(book, now)
    save_state(book, ALMOST_PAPER_FILE)
    print(f"Pretend trades: {watched} being watched, {len(book)} in total")


# ---------- The fast bot ----------

def add_fast_alerts(state, now):
    """Take over coins the fast bot (the "fast" folder) already alerted: no second alert here, but all updates. Returns their keys."""
    url = os.environ.get("FAST_ALERTS_URL", "").strip()
    if not url:
        return set()
    try:
        coins = dig(request_json(url, attempts=1, timeout=8), "coins")
    except Exception as err:  # never the message: it could show the address
        print(f"WARNING: fast alerts could not be read: {type(err).__name__} {getattr(err, 'code', None) or ''}")
        return set()
    added = set()
    for address, alert in coins.items() if isinstance(coins, dict) else ():
        key, at, price = token_key("solana", address), num(dig(alert, "at")), num(dig(alert, "price"))
        if not at or not price or now - at / 1000 > 86400 or not re.fullmatch(r"[A-Za-z0-9]+", address):
            continue
        if key in state and dig(state[key], "tier") != LAUNCHED:
            continue
        state[key] = {
            "symbol": str(alert.get("symbol") or "UNKNOWN")[:40], "tier": GRADUATED, "tier_name": TIERS[GRADUATED][0].split(" ", 1)[1],
            "liquidity": num(alert.get("liquidity")), "price": price, "fast": True,
            "stats": {"age_hours": num(alert.get("ageHours")), "on_launchpad": False,
                      **{name: num(alert.get(name)) for name in ("volume1", "h1", "buys", "sells")}},
            "alerted_at": datetime.fromtimestamp(at / 1000, timezone.utc).isoformat(timespec="seconds"),
        }
        added.add(key)
    if added:
        print(f"Took over {len(added)} coins from the fast bot")
    return added


# ---------- Main ----------

def main():
    # Windows consoles may not support emoji.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    dry_run = "--dry-run" in sys.argv
    webhook = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if not dry_run and not webhook:
        print("ERROR: DISCORD_WEBHOOK is not set")
        return 1

    if "--test" in sys.argv:
        send_test(webhook)
        print("Test message sent")
        return 0

    if "--new" in sys.argv:
        return scan_new_coins(webhook, dry_run)
    if "--almost" in sys.argv:
        return scan_almost(webhook, dry_run)

    # The main file is newer when a coin is in both, because follow-up alerts are saved there.
    state = {**load_state(LAUNCHED_FILE), **load_state()}
    taken = add_fast_alerts(state, time.time())
    tokens = fetch_active_tokens()
    now = time.time()
    add_watched(tokens, state, now)
    listed = set(tokens.get("solana", []))
    fresh = [a for a in fresh_graduates(state, now) if a not in listed]
    if fresh:
        tokens.setdefault("solana", []).extend(fresh)
    grouped, complete = fetch_pairs(tokens)
    print("Tokens to check: " + (", ".join(f"{c}={len(a)}" for c, a in sorted(tokens.items())) or "none"))

    scanned_pairs = [pair for pairs in grouped.values() for pair in pairs]
    now, matched, alerts = time.time(), 0, []
    for key, pairs in grouped.items():
        token = summarize(key.split(":", 1)[0], pairs, now, key in complete)
        entry = state.get(key)
        # An incomplete pair list may show a smaller pool, which would look like lost liquidity.
        if key in complete and is_watched(entry, now):
            reason = danger_reason(entry, token)
            if reason:
                alerts.append((DANGER, key, token, build_message(
                    token, DANGER, reason=reason, warning=copycat_warning(token, scanned_pairs))))
                continue
            step = profit_step(entry, token)
            if step:
                note = f"📈 Up {token['price'] / entry['price']:.1f}x since the alert ({price_text(entry['price'])} → {price_text(token['price'])})"
                alerts.append((PROFIT, key, token, build_message(token, PROFIT, reason=note)))
                continue
        tier = classify(token)
        matched += tier is not None
        previous = dig(entry, "tier")
        # A coin first alerted on its launchpad (so without liquidity) is worth a second look once it graduates.
        just_graduated = tier == GRADUATED and previous == LAUNCHED and not entry.get("liquidity")
        if tier is not None and (should_alert(tier, previous) or just_graduated):
            flags, locked, blocked = check_coin(token, tier)
            if blocked:
                print(f"Blocked {key}: {blocked}")
                update = dont_buy(key, token, flags, locked) if is_mega_spike(entry, token) else None
                if update:
                    alerts.append(update)
                continue
            if tier == GRADUATED:
                flags = remember_whale(key, flags)
            if tier == GRADUATED and not graduate_allowed(token, flags, locked):
                print(f"Waiting on {key}: its scam check has warnings, so it must pass the harder rules")
                continue
            note = graduated_note(token) if tier == GRADUATED else None
            warning = warnings(token, scanned_pairs, flags, locked)
            message = build_message(token, tier, previous is not None, note, warning)
            if tier == GRADUATED and is_clean(flags, locked, warning):
                message = highlight(message)
            alerts.append((tier, key, token, message))
        elif key in complete and is_watched(entry, now):
            update = follow_up(key, entry, token, now, scanned_pairs)
            if update:
                alerts.append(update)
        elif key in complete and entry is None:
            update = mega_spike(key, None, token, scanned_pairs)
            if update:
                alerts.append(update)
    alerts = limit_dont_buy(alerts, state, now)
    graduates = sorted((a for a in alerts if a[0] == GRADUATED), key=lambda a: -a[2]["volume1"])
    alerts = [a for a in alerts if a[0] != GRADUATED] + graduates[:GRADUATED_MAX_ALERTS]
    # Highlighted graduates go before the other graduates.
    alerts.sort(key=lambda alert: (SEND_ORDER.index(alert[0]), not alert[3]["content"].startswith("# "), alert[1]))

    if any(tier == GRADUATED for tier, *_ in alerts):  # the fast bot may have sent one during this scan
        late = add_fast_alerts(state, now)
        alerts = [a for a in alerts if a[0] != GRADUATED or a[1] not in late]
        taken |= late
    if taken and not dry_run:
        save_state(state)
    sent, failed = deliver(alerts, state, webhook, dry_run)
    print(f"Checked {len(grouped)} tokens, {matched} matched a tier, {sent} alerts sent, {failed} failed")
    if not dry_run:
        try:
            track_paper(grouped, complete, now)
        except Exception as err:  # alerts matter more than statistics
            print(f"WARNING: pretend trades failed: {type(err).__name__} {err}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
