"""fomo-snitch: DexScreener + GeckoTerminal -> Discord token alerts.

Alerts only: no wallet, no trading, no AI calls. Standard library only.

    python bot.py             scan and send alerts to DISCORD_WEBHOOK
    python bot.py --dry-run   scan and print; sends and saves nothing
    python bot.py --new       send one silent message listing brand-new coins (add --dry-run to only print)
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
NEW_COINS_FILE = Path(__file__).resolve().parent / "new_coins.json"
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

# Tiers are checked in number order. Later additions come after the original four.
DANGER = 0
GRADUATED = 6
TIERS = {
    DANGER: ("🔴 DANGER", 0x992D22),
    1: ("🟢 SAFE TREND", 0x2ECC71),
    2: ("🚀 FULL SIGNAL", 0xE74C3C),
    3: ("🔭 EARLY SCOUT", 0x3498DB),
    4: ("👀 HEADS UP", 0xF1C40F),
    5: ("⚡ BREAKOUT", 0x9B59B6),
    GRADUATED: ("🎓 GRADUATED (HIGH RISK)", 0xE67E22),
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
    GRADUATED: ("Just moved from its launchpad to open trading, and it's pumping.",
                "The riskiest alert. Many of these crash fast, so check it's still rising."),
}
SEND_ORDER = (DANGER, 1, 2, 3, 5, 4, GRADUATED)  # most important first

# A token graduates when it leaves its launchpad's bonding curve for a normal trading pool.
LAUNCHPADS = {"pumpfun", "meteoradbc", "flapsh", "launchlab", "fourmeme", "moonshot"}
LAUNCHPAD_SUFFIXES = ("pump", "bonk")  # Solana address endings, for when the launchpad pair is not listed
GRADUATED_HOURS = 3
OLDEST_VALID_MS = 1_577_836_800_000    # 2020; DexScreener sometimes sends dates near 1970

NEW_MINUTES = 60     # a coin counts as brand new for this long
NEW_PER_CHAIN = 10   # keeps the message readable and under Discord's 6,000 characters
GECKO_PAUSE = 10     # seconds between requests; GeckoTerminal blocks faster use
SILENT = 1 << 12     # Discord flag: show the message without a notification

WATCH_DAYS = 7          # how long an alerted coin is watched for DANGER
COPYCAT_LIQUIDITY = 1_000  # smaller coins with the same name are ignored
DANGER_H1 = -25         # percent price change in 1 hour
DANGER_LIQUIDITY = 0.6  # 60% or less of the liquidity at the alert (a 40% loss)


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
    for chain, network in GECKO_NETWORKS.items():
        try:
            # One attempt: the free limit is low, and the next run is only minutes away.
            rows = dig(request_json(f"{GECKO_API}/networks/{network}/trending_pools?duration=1h", attempts=1), "data")
        except Exception as err:
            failures += 1
            print(f"WARNING: {chain} trending list failed: {err}")
            continue
        for row in rows if isinstance(rows, list) else []:
            # IDs look like "solana_<address>".
            token_id = dig(row, "relationships", "base_token", "data", "id")
            add(chain, token_id.partition("_")[2] if isinstance(token_id, str) else None)
    if failures == len(COIN_LISTS) + len(GECKO_NETWORKS):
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
        "volume24": num(dig(best, "volume", "h24")),
        "volume1": num(dig(best, "volume", "h1")),
        "h1": num(dig(best, "priceChange", "h1")),
        "h6": num(dig(best, "priceChange", "h6")),
        "h24": num(dig(best, "priceChange", "h24")),
        "buys": num(dig(best, "txns", "h1", "buys")),
        "sells": num(dig(best, "txns", "h1", "sells")),
        "buys5": num(dig(best, "txns", "m5", "buys")),
        "sells5": num(dig(best, "txns", "m5", "sells")),
        "age_hours": age_hours,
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
    if (age is not None and age < 24
            and at_least("liquidity", 40_000) and at_least("h1", 25)
            and traded and buys >= 1.5 * sells):
        return 3
    if (at_least("liquidity", 50_000) and at_least("volume24", 100_000)
            and between("h1", 10, 25) and traded and buys > sells):
        return 4
    if (at_least("liquidity", 50_000) and at_least("volume24", 100_000)
            and between("h1", 25, 200) and traded and buys >= 1.15 * sells):
        return 5
    if (t.get("graduated_hours") is not None and t["graduated_hours"] <= GRADUATED_HOURS
            and at_least("liquidity", 20_000) and at_least("volume1", 25_000) and at_least("h1", 10)
            and traded and buys >= 100 and buys >= 1.25 * sells):
        return GRADUATED
    return None


def should_alert(tier, previous_tier):
    """New coins always alert; known coins only on a climb to tier 1 or 2."""
    return previous_tier is None or (tier in (1, 2) and tier < previous_tier)


def graduated_note(t):
    return f"🎓 Graduated {age_text(t['graduated_hours'])} ago, {money(t['volume1'])} traded in 1h"


def is_watched(entry, now):
    """True while an alerted coin is recent and has not had its DANGER alert."""
    if not isinstance(entry, dict) or entry.get("danger_at"):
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
    lines = [pressure_tip(t)]
    levels = None if tier == DANGER else exit_levels(t)
    if levels:
        for name, change in zip(("💰 Target", "✂️ Cut loss"), levels):
            lines.append(f"{name}: {price_text(t['price'] * (1 + change / 100))} ({change:+.0f}%)")
    lines.append(slippage_tip(t))
    return "\n".join(f"**{line}**" for line in lines if line)


def count(value):
    return "n/a" if value is None else f"{value:.0f}"


def clean_symbol(symbol, length=40):
    # Symbols are chosen by strangers, so strip line breaks and escape markdown.
    return re.sub(r"([\\*_~`|>\[\]()<#@:])", r"\\\1", " ".join(symbol.split())[:length])


def fomo_link(chain, address):
    return f"https://fomo.family/tokens/{chain}/{address}"


def build_message(t, tier, upgraded=False, reason=None, warning=None):
    badge, color = TIERS[tier]
    symbol = clean_symbol(t["symbol"])
    link = fomo_link(t["chain"], t["address"])
    heading = f"{badge}{' (UPGRADE)' if upgraded else ''}: {symbol} on {t['chain']}"

    def field(name, value, inline=True):
        return {"name": name, "value": value, "inline": inline}

    return {
        "content": heading,
        "allowed_mentions": {"parse": []},
        "embeds": [{
            "title": heading,
            "url": link,
            "color": color,
            "description": "\n".join(filter(None, [warning, f"ℹ️ {MEANINGS[tier][0]}", f"👉 {MEANINGS[tier][1]}", reason, coin_tips(t, tier)])),
            "fields": [
                field("Token", symbol),
                field("Chain", t["chain"]),
                field("Liquidity", money(t["liquidity"])),
                field("24h volume", money(t["volume24"])),
                field("1h change", percent(t["h1"])),
                field("6h change", percent(t["h6"])),
                field("1h buys / sells", f"{count(t['buys'])} / {count(t['sells'])}"),
                field("Age", age_text(t["age_hours"])),
                field("Contract address", f"`{t['address']}`", False),
                field("Open in fomo", link, False),
            ],
            "footer": {"text": "Formula based on this coin's numbers, not advice"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    }


def send_test(webhook):
    """Send an example alert, so the test covers the same layout as a real one."""
    example = {
        "chain": "solana", "address": "So11111111111111111111111111111111111111112", "symbol": "EXAMPLE", "price": 0.00002046,
        "liquidity": 123_456, "volume24": 654_321, "h1": 12.3, "h6": 4.5, "h24": 6.7,
        "buys": 20, "sells": 10, "buys5": 9, "sells5": 4, "age_hours": 72,
    }
    message = build_message(example, 4, warning=copycat_text(3, 1))
    message["content"] = "✅ fomo-snitch is connected. This is a TEST with made-up numbers, not a coin alert."
    message["embeds"][0]["title"] = "TEST: this is what an alert looks like"
    request_json(webhook, message)


# ---------- Brand-new coins ----------

def fetch_new_coins(now):
    """Return [(token_key, symbol, created_seconds), ...] for coins whose first pool just opened."""
    found, failures = {}, 0
    for chain, network in GECKO_NETWORKS.items():
        time.sleep(GECKO_PAUSE)
        try:
            rows = dig(request_json(f"{GECKO_API}/networks/{network}/new_pools", attempts=3), "data")
        except Exception as err:
            failures += 1
            print(f"WARNING: {chain} new coin list failed: {err}")
            continue
        fresh = {}
        for row in rows if isinstance(rows, list) else []:
            token_id, name = dig(row, "relationships", "base_token", "data", "id"), dig(row, "attributes", "name")
            try:
                created = datetime.fromisoformat(dig(row, "attributes", "pool_created_at").replace("Z", "+00:00")).timestamp()
            except (AttributeError, TypeError, ValueError):
                continue
            address = token_id.partition("_")[2] if isinstance(token_id, str) else ""
            if re.fullmatch(r"[A-Za-z0-9]+", address) and now - created <= NEW_MINUTES * 60:
                # Pool names look like "SYMBOL / SOL".
                fresh[address] = (str(name or "UNKNOWN").split(" / ")[0], created)
        if not fresh:
            continue
        # Old coins open new pools too, so drop any coin DexScreener has known for longer.
        # Coins it does not list yet are kept, because they can be only seconds old.
        try:
            pairs = request_json(f"{API}/tokens/v1/{FOMO_TO_DEX.get(chain, chain)}/{','.join(list(fresh)[:BATCH_SIZE])}")
        except Exception as err:
            print(f"WARNING: could not check the age of new {chain} coins: {err}")
            continue
        old = {key for key, pair in own_pairs(pairs, chain, {token_key(chain, a) for a in fresh})
               if (created_ms(pair) or now * 1000) / 1000 < now - NEW_MINUTES * 60}
        for address, (symbol, created) in fresh.items():
            key = f"{chain}:{address}"
            if token_key(chain, address) not in old:
                found[token_key(chain, address)] = (key, symbol, created)
    if failures == len(GECKO_NETWORKS):
        raise RuntimeError("every new coin list failed")
    return found


def build_new_message(coins, now):
    """One message listing the newest coins on each chain."""
    embeds = []
    for chain in GECKO_NETWORKS:
        mine = sorted((c for c in coins if c[0].startswith(chain + ":")), key=lambda c: -c[2])
        lines = [f"[{clean_symbol(symbol, 12) or 'UNKNOWN'}]({fomo_link(chain, key.partition(':')[2])}) · "
                 f"{max(0, now - created) / 60:.0f}m old" for key, symbol, created in mine[:NEW_PER_CHAIN]]
        if len(mine) > NEW_PER_CHAIN:
            lines.append(f"+{len(mine) - NEW_PER_CHAIN} more")
        if lines:
            embeds.append({"title": chain, "color": 0x95A5A6, "description": "\n".join(lines)})
    return {"content": f"🆕 **JUST LAUNCHED: {len(coins)} new coin{'' if len(coins) == 1 else 's'}**\n"
                       "Minutes old and NOT checked at all. Most die fast and many are scams.",
            "allowed_mentions": {"parse": []}, "flags": SILENT, "embeds": embeds}


def send_new_coins(webhook, dry_run):
    now = time.time()
    seen = {key: at for key, at in load_state(NEW_COINS_FILE).items() if now - (num(at) or 0) < 2 * NEW_MINUTES * 60}
    found = {key: coin for key, coin in fetch_new_coins(now).items() if key not in seen}
    print(f"{len(found)} brand-new coins")
    if not found:
        return 0
    message = build_new_message(list(found.values()), time.time())
    if dry_run:
        print(json.dumps(message, indent=2, ensure_ascii=False))
        return 0
    try:
        request_json(webhook, message)
    except Exception as err:
        print(f"ERROR: new coin message failed: {type(err).__name__} {getattr(err, 'code', None) or ''}")
        return 1
    save_state({**seen, **dict.fromkeys(found, int(now))}, NEW_COINS_FILE)
    return 0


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
        return send_new_coins(webhook, dry_run)

    state = load_state()
    tokens = fetch_active_tokens()
    now = time.time()
    add_watched(tokens, state, now)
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
        tier = classify(token)
        if tier is None:
            continue
        matched += 1
        previous = dig(entry, "tier")
        if should_alert(tier, previous):
            note = graduated_note(token) if tier == GRADUATED else None
            alerts.append((tier, key, token, build_message(
                token, tier, previous is not None, note, copycat_warning(token, scanned_pairs))))
    alerts.sort(key=lambda alert: (SEND_ORDER.index(alert[0]), alert[1]))

    sent, failed = 0, 0
    for tier, key, token, message in alerts:
        if dry_run:
            print(json.dumps(message, indent=2, ensure_ascii=False))
            continue
        try:
            request_json(webhook, message)
        except Exception as err:
            # Not saved, so the next run tries this coin again.
            failed += 1
            code = getattr(err, "code", None)
            print(f"ERROR: Discord alert failed for {key}: {type(err).__name__} {code or ''}")
            if code == 400:
                continue  # only this message was rejected
            if code in (401, 403, 404):
                print("ERROR: Discord refused the webhook. Update the DISCORD_WEBHOOK secret.")
            break  # Discord is unreachable, so leave the rest for the next run
        sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if tier == DANGER:
            state[key]["danger_at"] = sent_at
        else:
            state[key] = {
                "symbol": token["symbol"],
                "tier": tier,
                "tier_name": TIERS[tier][0].split(" ", 1)[1],
                "liquidity": token["liquidity"],
                "alerted_at": sent_at,
            }
        save_state(state)
        sent += 1
        time.sleep(0.5)

    print(f"Checked {len(grouped)} tokens, {matched} matched a tier, {sent} alerts sent, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
