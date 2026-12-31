"""fomo-snitch: DexScreener -> Discord token alerts.

Alerts only: no wallet, no trading, no AI calls. Standard library only.

    python bot.py             scan and send alerts to DISCORD_WEBHOOK
    python bot.py --dry-run   scan and print; sends and saves nothing
    python bot.py --test      send one test message to DISCORD_WEBHOOK
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.dexscreener.com"
STATE_FILE = Path(__file__).resolve().parent / "alerted_coins.json"
BATCH_SIZE = 30
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; token-alerts/1.0)", "Accept": "application/json"}

DEX_TO_FOMO = {"bsc": "bnb"}
FOMO_TO_DEX = {"bnb": "bsc"}
FOMO_CHAINS = {"solana", "base", "bnb", "ethereum", "monad"}

# Lower number = stronger tier.
TIERS = {
    1: ("🟢 SAFE TREND", 0x2ECC71),
    2: ("🚀 FULL SIGNAL", 0xE74C3C),
    3: ("🔭 EARLY SCOUT", 0x3498DB),
    4: ("👀 HEADS UP", 0xF1C40F),
}


# ---------- HTTP ----------

def request_json(url, payload=None, attempts=4):
    """GET (or POST when payload is given) with retries on 429, 5xx and network errors."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = dict(HEADERS)
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(attempts):
        wait = 2 ** (attempt + 1)
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as err:
            if (err.code != 429 and err.code < 500) or attempt == attempts - 1:
                raise
            try:
                wait = max(wait, float(err.headers.get("Retry-After") or 0))
            except ValueError:
                pass
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
            if attempt == attempts - 1:
                raise
        time.sleep(min(wait, 60))


# ---------- Safe parsing ----------

def num(value):
    """Return a finite float, or None when missing or invalid."""
    try:
        result = float(value)
    except (TypeError, ValueError):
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
    """Return {fomo_chain: [address, ...]} from the latest and top boost lists."""
    tokens, seen, failures = {}, set(), 0
    for name in ("latest", "top"):
        try:
            rows = request_json(f"{API}/token-boosts/{name}/v1")
        except Exception as err:
            failures += 1
            print(f"WARNING: {name} boosts failed: {err}")
            continue
        for row in rows if isinstance(rows, list) else []:
            dex_chain, address = dig(row, "chainId"), dig(row, "tokenAddress")
            if not isinstance(address, str) or not re.fullmatch(r"[A-Za-z0-9]+", address):
                continue
            chain = DEX_TO_FOMO.get(dex_chain, dex_chain)
            if chain not in FOMO_CHAINS or token_key(chain, address) in seen:
                continue
            seen.add(token_key(chain, address))
            tokens.setdefault(chain, []).append(address)
    if failures == 2:
        raise RuntimeError("both DexScreener boost lists failed")
    return tokens


def fetch_pairs(tokens):
    """Return {token_key: [pair, ...]}, keeping pairs where our token is the base token.

    Price change and buy/sell counts describe the base token, so a pair where
    our token is only the quote side would give another coin's numbers.
    """
    grouped, batches, failures = {}, 0, 0
    for chain, addresses in tokens.items():
        wanted = {token_key(chain, a) for a in addresses}
        dex_chain = FOMO_TO_DEX.get(chain, chain)
        for i in range(0, len(addresses), BATCH_SIZE):
            batches += 1
            batch = ",".join(addresses[i:i + BATCH_SIZE])
            try:
                pairs = request_json(f"{API}/tokens/v1/{dex_chain}/{batch}")
            except Exception as err:
                failures += 1
                print(f"WARNING: a {chain} token batch failed: {err}")
                continue
            for pair in pairs if isinstance(pairs, list) else []:
                address = dig(pair, "baseToken", "address")
                if isinstance(address, str) and token_key(chain, address) in wanted:
                    grouped.setdefault(token_key(chain, address), []).append(pair)
    if batches and failures == batches:
        raise RuntimeError("every DexScreener token request failed")

    # The batch endpoint returns one pair per token, and not always the most liquid
    # or the oldest. Load each token's full list so liquidity and age are right.
    for key, batch_pairs in grouped.items():
        chain = key.split(":", 1)[0]
        address = batch_pairs[0]["baseToken"]["address"]
        time.sleep(0.2)  # stay under DexScreener's 300 requests per minute
        try:
            rows = request_json(f"{API}/token-pairs/v1/{FOMO_TO_DEX.get(chain, chain)}/{address}")
        except Exception as err:
            print(f"WARNING: full pair list failed for {key}, using batch data: {err}")
            continue
        for pair in rows if isinstance(rows, list) else []:
            other = dig(pair, "baseToken", "address")
            if isinstance(other, str) and token_key(chain, other) == key:
                batch_pairs.append(pair)
    return grouped


def summarize(chain, pairs, now):
    """Metrics from the most liquid pair; age from the oldest known pair."""
    best = max(pairs, key=lambda p: num(dig(p, "liquidity", "usd")) or 0)
    created = [c for c in (num(dig(p, "pairCreatedAt")) for p in pairs) if c]
    return {
        "chain": chain,
        "address": best["baseToken"]["address"],
        "symbol": str(dig(best, "baseToken", "symbol") or "UNKNOWN"),
        "liquidity": num(dig(best, "liquidity", "usd")),
        "volume24": num(dig(best, "volume", "h24")),
        "h1": num(dig(best, "priceChange", "h1")),
        "h6": num(dig(best, "priceChange", "h6")),
        "h24": num(dig(best, "priceChange", "h24")),
        "buys": num(dig(best, "txns", "h1", "buys")),
        "sells": num(dig(best, "txns", "h1", "sells")),
        "age_hours": (now - min(created) / 1000) / 3600 if created else None,
    }


# ---------- Tiers ----------

def classify(t):
    """Return the first matching tier (1-4) or None. Missing data never passes a check."""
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
            and at_least("liquidity", 75_000) and at_least("h1", 25)
            and traded and buys >= 2 * sells):
        return 3
    if (at_least("liquidity", 100_000) and at_least("volume24", 250_000)
            and between("h1", 10, 25) and traded and buys > sells):
        return 4
    return None


def should_alert(tier, previous_tier):
    """New coins always alert; known coins only on a climb to tier 1 or 2."""
    return previous_tier is None or (tier in (1, 2) and tier < previous_tier)


# ---------- State ----------

def load_state():
    # A corrupt file raises on purpose: starting empty would repeat every old alert.
    if not STATE_FILE.exists():
        return {}
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError(f"{STATE_FILE.name} must contain a JSON object")
    return state


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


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


def build_message(t, tier, upgraded=False):
    badge, color = TIERS[tier]
    # Symbols are chosen by strangers, so strip line breaks and escape markdown.
    symbol = re.sub(r"([\\*_~`|>\[\]()<#@:])", r"\\\1", " ".join(t["symbol"].split())[:40])
    link = f"https://fomo.family/tokens/{t['chain']}/{t['address']}"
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
            "fields": [
                field("Token", symbol),
                field("Chain", t["chain"]),
                field("Liquidity", money(t["liquidity"])),
                field("24h volume", money(t["volume24"])),
                field("1h change", percent(t["h1"])),
                field("6h change", percent(t["h6"])),
                field("Contract address", f"`{t['address']}`", False),
                field("Open in fomo", link, False),
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    }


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
        request_json(webhook, {"content": "✅ fomo-snitch is connected. This is a test message, not a coin alert."})
        print("Test message sent")
        return 0

    state = load_state()
    tokens = fetch_active_tokens()
    grouped = fetch_pairs(tokens)
    print("Active tokens: " + (", ".join(f"{c}={len(a)}" for c, a in sorted(tokens.items())) or "none"))

    now, matched, sent, failed = time.time(), 0, 0, 0
    for key, pairs in grouped.items():
        token = summarize(key.split(":", 1)[0], pairs, now)
        tier = classify(token)
        if tier is None:
            continue
        matched += 1
        previous = dig(state, key, "tier")
        if not should_alert(tier, previous):
            continue
        message = build_message(token, tier, upgraded=previous is not None)
        if dry_run:
            print(json.dumps(message, indent=2, ensure_ascii=False))
            continue
        try:
            request_json(webhook, message)
        except Exception as err:
            # Not saved, so the next run tries this coin again.
            failed += 1
            print(f"ERROR: Discord alert failed for {key}: {type(err).__name__} {getattr(err, 'code', '')}")
            continue
        state[key] = {
            "symbol": token["symbol"],
            "tier": tier,
            "tier_name": TIERS[tier][0].split(" ", 1)[1],
            "alerted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        save_state(state)
        sent += 1
        time.sleep(0.5)

    print(f"Checked {len(grouped)} tokens, {matched} matched a tier, {sent} alerts sent, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
