"""Offline tests: python -m unittest -v

A local server stands in for DexScreener, GeckoTerminal and Discord, so nothing real is contacted.
"""

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import bot

HOUR_MS = 3_600_000


def metrics(**changes):
    """A token sitting exactly on the SAFE TREND minimums."""
    base = dict(chain="solana", address="Abc", symbol="X", liquidity=1e6, volume24=3e6,
                h1=5, h6=10, h24=15, buys=11, sells=10, age_hours=168)
    return {**base, **changes}


class Tiers(unittest.TestCase):
    def check(self, base, tier, passing, failing):
        self.assertEqual(bot.classify(base), tier)
        for change in passing:
            self.assertEqual(bot.classify({**base, **change}), tier, change)
        for change in failing:
            self.assertNotEqual(bot.classify({**base, **change}), tier, change)

    def test_safe_trend(self):
        self.check(metrics(), 1, [{"h1": 25}], [
            {"age_hours": 167.9}, {"liquidity": 999_999}, {"volume24": 2_999_999}, {"h1": 4.9},
            {"h1": 25.1}, {"h6": 9.9}, {"h24": 14.9}, {"buys": 10}])

    def test_full_signal(self):
        base = metrics(liquidity=250e3, volume24=1e6, h1=25, h6=0.1, h24=None, buys=15, age_hours=None)
        self.check(base, 2, [{"h1": 120}], [
            {"liquidity": 249_999}, {"volume24": 999_999}, {"h1": 24.9}, {"h1": 120.1}, {"h6": 0}, {"buys": 14}])

    def test_early_scout(self):
        base = metrics(liquidity=40e3, volume24=None, h1=25, h6=None, h24=None, buys=15, age_hours=23.9)
        self.check(base, 3, [{"h1": 300}], [
            {"age_hours": 24}, {"liquidity": 39_999}, {"h1": 24.9}, {"buys": 14}, {"buys": 0, "sells": 0}])

    def test_heads_up(self):
        base = metrics(liquidity=50e3, volume24=100e3, h1=10, h6=None, h24=None, age_hours=None)
        self.check(base, 4, [{"h1": 25}], [
            {"liquidity": 49_999}, {"volume24": 99_999}, {"h1": 9.9}, {"h1": 25.1}, {"buys": 10}])

    def test_early_scout_is_not_sent_late(self):
        base = metrics(liquidity=40e3, volume24=None, h6=None, h24=None, buys=150, sells=100, age_hours=5)
        self.assertEqual(bot.classify({**base, "h1": 300}), 3)
        self.assertIsNone(bot.classify({**base, "h1": 300.1}))

    def test_breakout(self):
        base = metrics(liquidity=50e3, volume24=100e3, h1=40, h6=None, h24=None, buys=115, sells=100, age_hours=72)
        self.check(base, 5, [{"h1": 200}, {"h1": 25.1}, {"age_hours": None}], [
            {"liquidity": 49_999}, {"volume24": 99_999}, {"h1": 24.9}, {"h1": 200.1}, {"buys": 114}])
        self.assertEqual(bot.classify({**base, "h1": 25}), 4)  # the original tiers win ties
        self.assertEqual(bot.classify({**base, "age_hours": 5, "buys": 150}), 3)

    def test_graduated(self):
        base = metrics(liquidity=10e3, volume24=None, volume1=10e3, h1=5, h6=None, h24=None,
                       buys=90, sells=100, age_hours=2, graduated_hours=6)
        self.check(base, 6, [{"h1": 900}, {"graduated_hours": 0.1}, {"age_hours": 90}], [
            {"graduated_hours": 6.1}, {"graduated_hours": None}, {"liquidity": 9_999}, {"volume1": 9_999},
            {"volume1": None}, {"h1": 4.9}, {"buys": 89}, {"buys": 49, "sells": 10}])
        # Wins over tiers 3-5, but not over the two strongest.
        for changes, without in (({"h1": 25, "buys": 200}, 3), ({"h1": 12, "buys": 110, "volume24": 2e5}, 4), ({"h1": 30, "buys": 120, "volume24": 2e5}, 5)):
            coin = {**base, "liquidity": 75e3, **changes}
            self.assertEqual((bot.classify(coin), bot.classify({**coin, "graduated_hours": None})), (6, without))
        self.assertEqual(bot.classify(metrics(h1=25, buys=200, sells=100, age_hours=2, volume1=1e5, graduated_hours=1)), 2)

    def test_early_graduate(self):
        base = metrics(liquidity=8e3, volume24=None, volume1=1e3, h1=0.1, h6=None, h24=None,
                       buys=80, sells=100, buys5=10, age_hours=2, graduated_hours=1)
        self.check(base, 6, [{"h1": 900}, {"graduated_hours": 0.01}], [
            {"graduated_hours": 1.1}, {"graduated_hours": None}, {"liquidity": 7_999}, {"volume1": 999}, {"h1": 0}, {"h1": None},
            {"buys": 79}, {"buys": 29, "sells": 10}, {"buys5": 9}, {"buys5": None}])
        warned = ([], ["Hidden owner"])
        self.assertTrue(bot.graduate_allowed(base, ([], []), True))
        self.assertFalse(bot.graduate_allowed(base, warned, True))
        big = {**base, "liquidity": 20e3, "volume1": 20e3, "buys": 120, "sells": 100}
        self.assertTrue(bot.graduate_allowed(big, warned, True))
        for change in ({"liquidity": 19_999}, {"volume1": 19_999}, {"buys": 119}):
            self.assertFalse(bot.graduate_allowed({**big, **change}, warned, True), change)

    def test_fake_trading(self):
        coin = lambda **changes: metrics(volume1=9_990, buys=600, sells=400, side_pool=False, on_launchpad=False, **changes)
        self.assertTrue(bot.looks_fake(coin()))
        self.assertEqual(bot.check_coin(coin(), 6)[2], "the trading looks fake")
        for change in ({"volume1": 10_000}, {"volume1": None}, {"buys": 50, "sells": 49}, {"buys": None, "sells": None}):
            self.assertFalse(bot.looks_fake({**coin(), **change}), change)

    def test_danger_limits(self):
        entry = {"liquidity": 100e3}
        self.assertIsNone(bot.danger_reason(entry, metrics(h1=-49.9, liquidity=50_001)))
        self.assertIn("50%", bot.danger_reason(entry, metrics(h1=-50)))
        self.assertIn("50%", bot.danger_reason(entry, metrics(liquidity=50e3)))
        self.assertIsNone(bot.danger_reason({"price": 2}, metrics(price=1.01)))
        self.assertIn("Price -50% since the alert", bot.danger_reason({"price": 2}, metrics(price=1)))
        self.assertIn("100%", bot.danger_reason(entry, metrics(liquidity=0)))
        self.assertIsNone(bot.danger_reason({}, metrics(h1=None, liquidity=None)))

    def test_spike_limits(self):
        now = time.time()
        ago = lambda minutes: datetime.fromtimestamp(now - minutes * 60, timezone.utc).isoformat()
        base = metrics(m5=20, volume5=5e3, liquidity=10e3, buys5=45, sells5=50)
        old = {"alerted_at": ago(11)}
        self.assertTrue(bot.is_spiking(old, base, now))
        self.assertTrue(bot.is_spiking({**old, "spike_at": ago(61)}, base, now))
        self.assertFalse(bot.is_spiking({**old, "spike_at": ago(59)}, base, now))
        self.assertFalse(bot.is_spiking({"alerted_at": ago(9)}, base, now))
        for change in ({"m5": 19.9}, {"m5": None}, {"volume5": 4999}, {"volume5": None}, {"liquidity": 9999}, {"liquidity": None},
                       {"buys5": 44}, {"buys5": 29, "sells5": 20}, {"sells5": 4}):
            self.assertFalse(bot.is_spiking(old, {**base, **change}, now), change)

    def test_mega_spike_limits(self):
        base = metrics(m5=50, h1=60, volume5=5e3, volume1=25e3, liquidity=15e3, buys5=30, sells5=30)
        for change in ({}, {"m5": 1, "h1": 300}):
            self.assertTrue(bot.is_mega_spike(None, {**base, **change}), change)
        self.assertFalse(bot.is_mega_spike({"mega_at": "x"}, base))
        for change in ({"m5": 49.9}, {"m5": 1, "h1": 299}, {"m5": -1, "h1": 900}, {"m5": None}, {"h1": None}, {"volume5": 4999},
                       {"volume1": 24_999}, {"liquidity": 14_999}, {"liquidity": None}, {"buys5": 29, "sells5": 20}, {"sells5": 4}, {"sells5": 31}):
            self.assertFalse(bot.is_mega_spike(None, {**base, **change}), change)

    def test_good_signs_limits(self):
        now = time.time()
        ago = lambda minutes: datetime.fromtimestamp(now - minutes * 60, timezone.utc).isoformat()
        base = metrics(price=1.1, liquidity=30e3, volume1=10e3, h1=5, buys=105, sells=100, buys5=3, sells5=3)
        old = {"alerted_at": ago(31), "price": 1, "liquidity": 30e3}
        self.assertTrue(bot.has_good_signs(old, base, now))
        for entry in ({**old, "alerted_at": ago(29)}, {**old, "good_at": ago(500)}, {**old, "price": None}, {**old, "liquidity": None}):
            self.assertFalse(bot.has_good_signs(entry, base, now), entry)
        for change in ({"price": 1.09}, {"price": None}, {"liquidity": 29_999}, {"volume1": 9_999}, {"h1": 4.9}, {"h1": 101}, {"h1": None},
                       {"buys": 104}, {"buys": 49, "sells": 20}, {"sells": 19}, {"buys5": 2}, {"sells5": None}):
            self.assertFalse(bot.has_good_signs(old, {**base, **change}, now), change)
        self.assertFalse(bot.has_good_signs({**old, "liquidity": 15e3}, {**base, "liquidity": 19_999}, now))

    def test_order_when_several_tiers_match(self):
        self.assertEqual(bot.classify(metrics(h1=25, buys=20)), 1)
        self.assertEqual(bot.classify(metrics(h1=25, buys=20, age_hours=2)), 2)
        self.assertEqual(bot.classify(metrics(h1=25, buys=20, age_hours=2, volume24=3e5)), 3)

    def test_any_missing_metric_is_safe(self):
        for key in ("liquidity", "volume24", "h1", "h6", "h24", "buys", "sells", "age_hours"):
            self.assertNotEqual(bot.classify(metrics(**{key: None})), 1, key)

    def test_alert_rules(self):
        allowed = {(t, p) for t in range(1, 7) for p in (None, *range(1, 7)) if bot.should_alert(t, p)}
        self.assertEqual(allowed, {(1, None), (2, None), (3, None), (4, None), (5, None), (6, None),
                                   (1, 2), (1, 3), (1, 4), (1, 5), (1, 6), (2, 3), (2, 4), (2, 5), (2, 6)})


class Parsing(unittest.TestCase):
    def test_num(self):
        for bad in (None, "x", "", [], {}, "nan", "inf", 10 ** 400):
            self.assertIsNone(bot.num(bad))
        self.assertEqual(bot.num("1.5"), 1.5)

    def test_broken_pairs_do_not_crash(self):
        for junk in ({}, {"liquidity": None, "txns": None, "priceChange": None, "volume": None, "pairCreatedAt": None},
                     {"liquidity": {"usd": "x"}, "txns": {"h1": None}, "priceChange": [], "pairCreatedAt": "soon"}):
            token = bot.summarize("solana", [{"baseToken": {"address": "A"}, **junk}], time.time())
            self.assertIsNone(bot.classify(token))

    def test_incomplete_list_cannot_prove_a_token_is_new(self):
        now = time.time()
        pairs = lambda hours: [{"baseToken": {"address": "A"}, "pairCreatedAt": now * 1000 - hours * HOUR_MS}]
        self.assertAlmostEqual(bot.summarize("solana", pairs(2), now)["age_hours"], 2, places=3)
        self.assertIsNone(bot.summarize("solana", pairs(2), now, complete=False)["age_hours"])
        self.assertAlmostEqual(bot.summarize("solana", pairs(200), now, complete=False)["age_hours"], 200, places=3)

    def test_graduation_time(self):
        now = time.time()
        make = lambda dex, hours, address="A": {"dexId": dex, "baseToken": {"address": address},
                                                "pairCreatedAt": now * 1000 - hours * HOUR_MS}
        hours = lambda *pairs, chain="solana": bot.graduated_hours(chain, list(pairs), now)
        self.assertAlmostEqual(hours(make("pumpfun", 50), make("pumpswap", 2), make("meteora", 1)), 2, places=3)
        self.assertAlmostEqual(hours(make("flapsh", 5), make("pancakeswap", 1), chain="bnb"), 1, places=3)
        self.assertAlmostEqual(hours(make("pumpswap", 1, "XYZpump")), 1, places=3)
        self.assertIsNone(hours(make("pumpfun", 1)))  # still on the launchpad
        self.assertIsNone(hours(make("raydium", 1)))  # never on a launchpad
        self.assertIsNone(hours(make("uniswap", 1, "0xpump"), chain="base"))

    def test_bogus_creation_dates_are_ignored(self):
        now = time.time()
        pairs = [{"baseToken": {"address": "A"}, "pairCreatedAt": 1000},
                 {"baseToken": {"address": "A"}, "pairCreatedAt": now * 1000 - 18 * HOUR_MS}]
        self.assertAlmostEqual(bot.summarize("solana", pairs, now)["age_hours"], 18, places=3)
        self.assertIsNone(bot.summarize("solana", pairs[:1], now)["age_hours"])

    def test_trending_lists_take_turns_within_the_limit(self):
        scans = [[chain for chain, _ in bot.trending_lists(i * 60)] for i in range(3)]
        self.assertTrue(all(len(s) == 4 and s[:3] == ["solana", "solana", "bnb"] for s in scans))
        self.assertEqual([sum(c in s for s in scans) for c in ("base", "ethereum", "monad")], [1, 1, 1])

    def test_price_text(self):
        for value, text in ((0.00002046, "$0.00002046"), (1.5, "$1.500"), (64321.123, "$64,321.12"), (None, "n/a"), (0, "n/a")):
            self.assertEqual(bot.price_text(value), text)

    def test_every_alert_has_quick_tips(self):
        empty = dict(price=None, h1=None, liquidity=None, buys=None, sells=None)
        for tier in bot.TIERS:
            for changes in ({"price": 0.00002}, {}, empty):
                text = bot.build_message(metrics(**changes), tier)["embeds"][0]["description"]
                why, check, *tips = text.splitlines()
                self.assertEqual((why, check), (f"ℹ️ {bot.MEANINGS[tier][0]}", f"👉 {bot.MEANINGS[tier][1]}"))
                self.assertLessEqual(max(len(why), len(check)), 90)
                self.assertLessEqual(len(tips), 4)
                self.assertTrue(all(len(line) <= 60 for line in tips), text)
                self.assertEqual("Target" in text and "Cut loss" in text, "price" in changes and changes["price"] is not None
                                 and tier not in (bot.DANGER, bot.DONT_BUY))

    def test_exit_levels_follow_the_coins_own_move(self):
        # Up 100% in an hour: a full reversal is -50%, so cut at half of that and target twice the risk.
        self.assertEqual(bot.exit_levels(metrics(price=2, h1=100)), (50, -25))
        text = bot.coin_tips(metrics(price=2, h1=100), 2)
        self.assertIn("Target: $3.000 (+50%)", text)
        self.assertIn("Cut loss: $1.500 (-25%)", text)
        self.assertEqual(bot.exit_levels(metrics(price=2, h1=5)), (10, -5))  # floor
        cuts = [bot.exit_levels(metrics(price=1, h1=h))[1] for h in (12, 25, 60, 330, 100_000)]
        self.assertEqual(cuts, sorted(cuts, reverse=True))
        self.assertGreaterEqual(cuts[-1], -50)
        for changes in ({"price": None}, {"price": 1, "h1": None}, {"price": 1, "h1": -10}):
            self.assertIsNone(bot.exit_levels(metrics(**changes)))

    def test_slippage_matches_a_simulated_pool(self):
        liquidity = 34_114.44
        tokens, dollars = 1_000_000.0, liquidity / 2
        spot = dollars / tokens
        size = liquidity / 2 * 0.05 / 0.95
        sold = size / spot
        received = dollars - tokens * dollars / (tokens + sold)
        self.assertAlmostEqual(received / size, 0.95, places=6)
        self.assertIn(bot.money(size), bot.slippage_tip(metrics(liquidity=liquidity)))
        self.assertIn("Almost no liquidity", bot.slippage_tip(metrics(liquidity=1000)))

    def test_pressure(self):
        for changes, want in (({"buys5": 30, "sells5": 10}, "🟢 Buyers winning: 30 buys / 10 sells (5m)"),
                              ({"buys5": 10, "sells5": 30}, "🔴 Sellers winning: 10 buys / 30 sells (5m)"),
                              ({"buys": 300, "sells": 100, "buys5": 22, "sells5": 20}, "🟡 Buying slowing: 22 buys / 20 sells (5m)"),
                              ({"buys5": 514, "sells5": 510}, "🟡 About even: 514 buys / 510 sells (5m)"),
                              ({"buys": 20, "buys5": 1, "sells5": 3}, "🟢 Buyers winning: 20 buys / 10 sells (1h)"),
                              ({"buys": 0, "sells": 0}, None)):
            self.assertEqual(bot.pressure_tip(metrics(**changes)), want)

    def test_message_neutralises_hostile_symbols(self):
        message = bot.build_message(metrics(symbol="@everyone\n**[x](http://bad)**" + "z" * 500), 4)
        self.assertEqual(message["allowed_mentions"], {"parse": ["everyone"]})
        self.assertTrue(message["content"].endswith(" @everyone"))
        self.assertNotIn("\n", message["content"])
        self.assertNotIn("http://", message["content"])
        self.assertLess(len(message["embeds"][0]["title"]), 256)


class ScamCheck(unittest.TestCase):
    def test_rugcheck(self):
        risk = lambda name, level: {"name": name, "level": level}
        report = {"score": 9, "risks": [risk("Creator history of rugged tokens", "danger"), risk("Large Amount of LP Unlocked", "danger"),
                                        risk("Low Liquidity", "danger"), risk("Copycat token", "warn"), risk("High [x](bad)", "warn")]}
        self.assertEqual(bot.rugcheck_flags(report),
                         (["The creator has made scam coins before"], ["Liquidity not locked", "High x(bad)"]))
        for value, want in (("86.71%", "One wallet holds 87%"), ("", "One wallet holds a lot of it"), (None, "One wallet holds a lot of it")):
            self.assertEqual(bot.rugcheck_flags({"score": 1, "risks": [{**risk("Single holder ownership", "danger"), "value": value}]}), ([want], []))
        self.assertEqual(bot.rugcheck_flags({"score": 1, "risks": None}), ([], []))
        for junk in (None, [], {}, {"error": "x"}, {"score": 1, "risks": "x"}):
            self.assertIsNone(bot.rugcheck_flags(junk))

    def test_insiders(self):
        network = lambda *amounts: [{"tokenAmount": a} for a in amounts]
        for change, want in (
                ({}, ([], [])), ({"insiderNetworks": network(99)}, ([], [])),
                ({"insiderNetworks": network(100)}, ([], ["Linked wallets got 10% of the coins"])),
                ({"insiderNetworks": network(249, 200)}, ([], ["Linked wallets got 25% of the coins"])),
                ({"insiderNetworks": network(449, 449)}, (["Linked wallets got 45% of the coins"], [])),
                ({"insiderNetworks": network(5000)}, ([], [])), ({"token": {}, "insiderNetworks": network(449)}, ([], [])),
                ({"topHolders": [{"owner": "pool", "pct": 40}, *({"owner": str(i), "pct": 3.5} for i in range(12))]}, ([], ["10 wallets hold 35%"])),
                ({"topHolders": [{"owner": str(i), "pct": 3.4} for i in range(12)]}, ([], [])),
                ({"totalHolders": 149}, ([], ["Only 149 holders"])), ({"totalHolders": 0}, ([], [])),
                ({"insiderNetworks": "x", "topHolders": [None, {}], "totalHolders": "x", "knownAccounts": None}, ([], []))):
            report = {"token": {"supply": 1000}, "insiderNetworks": None, "topHolders": [], "totalHolders": 150,
                      "knownAccounts": {"pool": {"type": "AMM"}}, **change}
            self.assertEqual(bot.insider_flags(report), want, change)
        self.assertEqual(bot.insider_flags({"score": 1}), ([], []))

    def test_goplus(self):
        clean = {"is_honeypot": "0", "holder_count": "50", "sell_tax": "0", "is_open_source": "1"}
        wallet = lambda percent, **more: [{"address": "0x12", "percent": str(percent), "tag": "", "is_contract": 0, "is_locked": 0, **more}]
        for change, serious, minor in (
                ({}, [], []), ({"is_honeypot": "1"}, ["You may not be able to sell it"], []),
                ({"honeypot_with_same_creator": "1186"}, ["Creator linked to 1,186 scam coins"], []),
                ({"honeypot_with_same_creator": "1"}, [], ["Creator linked to 1 scam coin"]),
                ({"sell_tax": "0.04"}, [], []), ({"sell_tax": "0.05"}, [], ["5% tax when you sell"]),
                ({"sell_tax": "0.2"}, ["20% tax when you sell"], []),
                ({"holders": wallet(0.79)}, ["One wallet holds 79%"], []), ({"holders": wallet(0.2)}, [], ["One wallet holds 20%"]),
                ({"holders": wallet(1.0)}, [], []), ({"holders": wallet(0.9, is_contract=1)}, [], []), ({"holders": wallet(0.9, tag="PancakeV2")}, [], []),
                ({"holders": wallet(0.9, address="0x000000000000000000000000000000000000dEaD")}, [], []),
                ({"lp_holders": wallet(0.9)}, [], ["Liquidity not locked"]), ({"lp_holders": wallet(0.9, is_locked=1)}, [], []),
                ({"is_open_source": "0", "is_mintable": "1"}, [], ["More coins can be created", "Code is hidden"])):
            self.assertEqual(bot.goplus_flags({**clean, **change}), (serious, minor), change)
        for junk in (None, [], {}, {"is_honeypot": "0", "holder_count": "0", "holders": None}):
            self.assertIsNone(bot.goplus_flags(junk))


    def test_only_a_clean_result_is_highlighted(self):
        self.assertTrue(bot.scam_line(([], []), True).startswith("### ✅"))
        self.assertNotIn("locked", bot.scam_line(([], [])))  # not checked for older coins, so not claimed
        for flags, want in ((None, "no data yet"), (([], ["Hidden owner"]), "⚠️ Watch out:**\n• Hidden owner. Someone may still control this coin"),
                            ((["Bad"], []), "### 🚩 RED FLAGS, BE VERY CAREFUL\n**• Bad**")):
            for locked in (True, None):
                text = bot.scam_line(flags, locked)
                self.assertIn(want, text)
                self.assertNotIn("PASSED", text)
                self.assertEqual("🔒 Liquidity locked" in text, bool(locked))


    def test_warnings_say_what_could_happen(self):
        text = bot.scam_line((["A few wallets hold over 80%", "10 wallets hold over 70%", "One wallet holds 87%"], ["Liquidity not locked"]))
        self.assertEqual(text.splitlines()[1], "**• One wallet holds 87%. If they sell, the price crashes**")
        self.assertEqual(text.splitlines()[2:], ["**• Liquidity not locked. The owner can pull the money out at any time**"])  # each danger once
        self.assertEqual(len(bot.scam_line(([], ["Aa", "Bb", "Cc", "Dd"])).splitlines()), 4)  # short enough to read fast
        self.assertIn("The owner can pull the money out at any time", bot.scam_line(([], ["Liquidity not locked"])))

    def test_crash_warnings(self):
        lines = lambda tier=6, **changes: (bot.crash_warnings(metrics(**changes), tier) or "").count("\n**") + bool(bot.crash_warnings(metrics(**changes), tier))
        self.assertEqual(lines(), 0)
        self.assertIn("up 100% in 1h", bot.crash_warnings(metrics(h1=100), 6))
        self.assertIn("up 30% in 5 minutes", bot.crash_warnings(metrics(h1=100, m5=30), 6))
        self.assertIn("Small pool", bot.crash_warnings(metrics(liquidity=19_999), 6))
        self.assertEqual(lines(h1=99, m5=29, liquidity=20e3), 0)
        self.assertEqual(lines(h1=100, liquidity=11e3), 2)
        self.assertEqual(lines(h1=None, m5=None, liquidity=None), 0)
        self.assertEqual(lines(tier=bot.MEGA_SPIKE, h1=900, m5=90), 0)
        self.assertEqual(lines(tier=bot.DANGER, h1=900, liquidity=1e3), 0)

    def test_only_clean_coins_count_as_clean(self):
        self.assertTrue(bot.is_clean(([], []), True, bot.scam_line(([], []), True)))
        self.assertTrue(bot.is_clean(([], []), True, bot.copycat_text(3, 0)))  # small copies are normal
        for flags, locked, warning in ((None, True, None), (([], ["Hidden owner"]), True, None), ((["Bad"], []), True, None),
                                       (([], []), None, None), (([], []), False, None), (([], []), True, bot.copycat_text(3, 1))):
            self.assertFalse(bot.is_clean(flags, locked, warning), (flags, locked, warning))


class FakeApi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body=None):
        self.send_response(code)
        self.end_headers()
        if body is not None:
            self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        s = self.server
        s.paths.append(self.path)
        kind = self.path.split("/")[1]
        if kind in s.broken:
            return self.reply(400)
        if kind == "almost":
            return self.reply(200, s.almost)
        if kind == "fast":
            return self.reply(200, s.fast.pop(0) if s.fast else {"coins": {}})
        if self.path.endswith("/report"):
            return self.reply(200, s.rugcheck)
        if kind == "IsHoneypot?address=" + self.path.split("address=")[-1]:
            return self.reply(404 if s.honeypot is None else 200, {"honeypotResult": {"isHoneypot": s.honeypot}})
        if kind.startswith("price?ids="):
            return self.reply(200, s.live)
        if kind == "token_security":
            address = self.path.split("contract_addresses=")[1]
            return self.reply(200, {"result": {address.lower(): s.goplus}})
        if kind == "latest":
            return self.reply(200, {"pairs": s.search})
        if "/new_pools" in self.path:
            return self.reply(200, {"data": s.new.get(self.path.split("/")[2], [])})
        if kind == "networks":
            return self.reply(200, {"data": s.trending.get(self.path.split("/")[2], [])})
        if kind == "token-boosts":
            return self.reply(200, s.boosts)
        if kind in ("token-profiles", "community-takeovers"):
            return self.reply(200, s.extra.get(kind, []))
        chain, addresses = self.path.split("/v1/")[1].split("/")
        source = s.full if kind == "token-pairs" else s.batch
        self.reply(200, [p for a in addresses.split(",") for p in source.get(f"{chain}/{a}", [])])

    def do_POST(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/solana":
            if "solana" in s.broken:
                return self.reply(400)
            if body["method"] == "getTransaction":
                mints = s.graduations[body["params"][0]][1]
                return self.reply(200, {"result": mints and {"meta": {"postTokenBalances": [{"mint": m} for m in mints]}}})
            return self.reply(200, {"result": [{"signature": k, "err": None, **v[0]} for k, v in s.graduations.items()]})
        if self.path == "/rpc":
            data = body["params"][0]["data"]
            amount = s.burned if data.endswith("dead") else 0 if data.startswith("0x70a08231") else 1000
            return self.reply(200, {"error": "reverted"} if s.burned is None else {"result": hex(amount)})
        s.attempts += 1
        if s.discord != 204 or self.path in s.broken:
            return self.reply(404 if self.path in s.broken else s.discord)
        s.hooks.append(self.path)
        s.posts.append(body)
        self.reply(204)


def pair(address, h1=12, liquidity=300e3, age_hours=500, **changes):
    return {"pairAddress": "0x" + "ab" * 20, "baseToken": {"address": address, "symbol": "TOK"}, "liquidity": {"usd": liquidity},
            "volume": {"h24": 2e6}, "priceChange": {"h1": h1, "h6": 5, "h24": 5},
            "txns": {"h1": {"buys": 20, "sells": 10}},
            "pairCreatedAt": time.time() * 1000 - age_hours * HOUR_MS, **changes}


class EndToEnd(unittest.TestCase):
    A = "0xAbCdEf0000000000000000000000000000000001"

    def setUp(self):
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        self.api.paths, self.api.posts, self.api.hooks, self.api.attempts = [], [], [], 0
        self.api.broken, self.api.discord, self.api.extra = set(), 204, {}
        self.api.honeypot, self.api.burned = None, 1000
        self.api.live, self.api.graduations, self.api.fast, self.api.almost = {}, {}, [], {}
        self.api.rugcheck, self.api.goplus = {"score": 1, "risks": []}, {"holder_count": "9"}
        self.api.trending, self.api.search, self.api.new = {}, [], {}
        self.api.boosts = [{"chainId": "bsc", "tokenAddress": self.A}]
        self.api.batch = self.api.full = {}
        threading.Thread(target=self.api.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "alerted_coins.json"
        base = f"http://127.0.0.1:{self.api.server_port}"
        for patch in (mock.patch.object(bot, "API", base), mock.patch.object(bot, "GECKO_API", base),
                      mock.patch.object(bot, "RUGCHECK_API", base), mock.patch.object(bot, "GOPLUS_API", base),
                      mock.patch.object(bot, "HONEYPOT_API", base),
                      mock.patch.object(bot, "LIVE_PRICE_API", base + "/price"),
                      mock.patch.object(bot, "SOLANA_RPC", base + "/solana"),
                      mock.patch.object(bot, "EVM_RPC", dict.fromkeys(bot.EVM_RPC, base + "/rpc")),
                      mock.patch.object(bot, "STATE_FILE", self.state),
                      mock.patch.object(bot, "NEW_COINS_FILE", self.state.with_name("new_coins.json")),
                      mock.patch.object(bot, "PAPER_FILE", self.state.with_name("paper.json")),
                      mock.patch.object(bot, "ALMOST_FILE", self.state.with_name("almost.json")),
                      mock.patch.object(bot, "ALMOST_PAPER_FILE", self.state.with_name("almost_paper.json")),
                      mock.patch.object(bot, "LAUNCHED_FILE", self.state.with_name("launched.json")),
                      mock.patch.dict("os.environ", {"DISCORD_WEBHOOK": base + "/hook", **dict.fromkeys(bot.CHANNELS.values(), "")}),
                      mock.patch.object(bot.time, "sleep")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_bot(self, *args):
        self.log = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with mock.patch("sys.argv", ["bot.py", *args]), contextlib.redirect_stdout(self.log):
            code = bot.main()
        self.log.seek(0)
        self.log = self.log.read()
        return code

    def serve(self, *pairs):
        self.api.batch = self.api.full = {f"bsc/{self.A}": list(pairs)}

    def test_alert_once_then_only_on_upgrade(self):
        self.serve(pair(self.A.lower(), h1=12))
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(len(self.api.posts), 1)
        embed = self.api.posts[0]["embeds"][0]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertIn("HEADS UP", embed["title"])
        self.assertEqual(fields["Open in fomo"], f"https://fomo.family/tokens/bnb/{self.A.lower()}")
        self.assertEqual(fields["Contract address"], f"`{self.A.lower()}`")
        self.assertTrue(any("/tokens/v1/bsc/" in p for p in self.api.paths))

        self.serve(pair(self.A, h1=40))  # upgrade, with different address casing
        self.run_bot()
        self.assertIn("FULL SIGNAL (UPGRADE)", self.api.posts[1]["content"])
        for h1 in (12, 40):
            self.serve(pair(self.A, h1=h1))
            self.run_bot()
        self.assertEqual(len(self.api.posts), 2)

    def test_uses_most_liquid_pair_and_oldest_age(self):
        self.api.batch = {f"bsc/{self.A}": [pair(self.A, h1=30, liquidity=80e3, age_hours=1)]}
        self.api.full = {f"bsc/{self.A}": [
            pair(self.A, h1=30, liquidity=80e3, age_hours=1), pair(self.A, h1=1, liquidity=5e6, age_hours=900),
            pair("0xother", liquidity=9e9), {"baseToken": None}, None]}
        self.run_bot()
        self.assertEqual(self.api.posts, [])

    def test_no_early_scout_when_full_list_fails(self):
        self.serve(pair(self.A, h1=300, age_hours=1))
        self.api.broken = {"token-pairs"}
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(self.api.posts, [])
        self.api.broken = set()
        self.run_bot()
        self.assertIn("EARLY SCOUT", self.api.posts[0]["content"])

    def test_full_list_covers_a_failed_batch(self):
        self.serve(pair(self.A))
        self.api.broken = {"tokens"}
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(len(self.api.posts), 1)

    def test_total_outage_is_an_error(self):
        for broken in ({"token-boosts", "token-profiles", "community-takeovers", "networks"}, {"tokens", "token-pairs"}):
            self.api.broken = broken
            with self.assertRaises(RuntimeError):
                self.run_bot()

    def test_batches_of_30_and_unsupported_chains(self):
        self.api.boosts = [{"chainId": "solana", "tokenAddress": f"Tok{i}"} for i in range(65)]
        self.api.boosts += [{"chainId": "sui", "tokenAddress": "0x2"}, {"chainId": None}, None,
                            {"chainId": "base", "tokenAddress": "../evil"}]
        self.assertEqual(self.run_bot(), 0)
        batches = [p for p in self.api.paths if p.startswith("/tokens/")]
        self.assertEqual([len(p.split(",")) for p in batches], [30, 30, 5])
        self.assertFalse(any("sui" in p or "evil" in p for p in self.api.paths))

    def test_new_lists_are_used_and_survive_each_other(self):
        self.api.boosts = []
        self.api.extra = {"token-profiles": [{"chainId": "solana", "tokenAddress": "Prof"}],
                          "community-takeovers": [{"chainId": "ethereum", "tokenAddress": "0xAA"},
                                                  {"chainId": "xrpl", "tokenAddress": "Nope"}]}
        self.api.batch = self.api.full = {"solana/Prof": [pair("Prof")], "ethereum/0xAA": [pair("0xAA")]}
        self.api.broken = {"token-boosts"}
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(len(self.api.posts), 2)

    def test_trending_coins_are_found_once_and_junk_is_ignored(self):
        row = lambda token_id: {"relationships": {"base_token": {"data": {"id": token_id}}}}
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Both"}]
        self.api.trending = {"solana": [row("solana_Both"), row("solana_New"), row("solana_New"), row("solana_../evil"),
                                        row(None), row("nounderscore"), {}, None],
                             "bsc": [row(f"bsc_{self.A}")]}
        self.api.batch = self.api.full = {"solana/Both": [pair("Both")], "solana/New": [pair("New")],
                                          f"bsc/{self.A}": [pair(self.A)]}
        self.run_bot()
        self.assertEqual(len(self.api.posts), 3)
        self.assertIn("bnb=1, solana=2", self.log)
        self.api.broken = {"token-boosts", "token-profiles", "community-takeovers"}
        self.assertEqual(self.run_bot(), 0)  # either site can be down
        self.api.broken = {"networks"}
        self.assertEqual(self.run_bot(), 0)

    def test_copycat_warning(self):
        def other(address, liquidity, symbol="$tok", chain="solana"):
            return {"chainId": chain, "baseToken": {"address": address, "symbol": symbol}, "liquidity": {"usd": liquidity}}
        rows = [other(self.A.upper().replace("X", "x", 1), 9e9, chain="bsc"),  # this coin itself
                other("Copy1", 5e3), other("Copy1", 6e3), other("Big", 9e6), other("Dust", 999),
                other("Else", 9e6, "TOKEN"), other(None, 9e6), {"baseToken": None}, None]
        token = metrics(chain="bnb", address=self.A, symbol="TOK", liquidity=300e3)
        for search, scanned, want in ((rows, [], "COPYCAT RISK: 1 bigger coin has this name"),
                                      (rows[:3], [], "🪞 1 smaller coin has this name."),
                                      (rows[1:2], [other("Copy2", 5e3)], "🪞 2 smaller coins have this name."),
                                      (rows[:1], [], None), (None, [], None)):
            self.api.search = search
            text = bot.copycat_warning(token, scanned)
            self.assertIn(want, text) if want else self.assertIsNone(text)
        self.assertIsNone(bot.copycat_warning({**token, "symbol": "UNKNOWN"}, rows))
        bot.copycat_warning({**token, "symbol": "a&b/../#羊"}, [])
        self.assertTrue(self.api.paths[-1].endswith("?q=a%26b%2F..%2F%23%E7%BE%8A"))

        self.api.search = rows
        self.serve(pair(self.A))
        self.run_bot()
        self.assertIn("COPYCAT RISK", self.api.posts[0]["embeds"][0]["description"].splitlines()[0])
        self.api.broken = {"latest"}  # a failed search must not block an alert
        self.state.unlink()
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(len(self.api.posts), 2)
        self.assertNotIn("this name", self.api.posts[1]["embeds"][0]["description"])

    def new_pool(self, network, address, minutes):
        created = datetime.fromtimestamp(time.time() - minutes * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"attributes": {"pool_created_at": created},
                "relationships": {"base_token": {"data": {"id": f"{network}_{address}"}}}}

    def launch(self, address, minutes=20, symbol="TOK", volume=30e3, **changes):
        return pair(address, age_hours=minutes / 60, liquidity=25e3, volume={"h24": volume, "h1": volume},
                    baseToken={"address": address, "symbol": symbol},
                    **{"txns": {"h1": {"buys": 200, "sells": 100}, "m5": {"buys": 10, "sells": 10}}, **changes})

    def climbing(self, address, symbol="TOK", cap=20e3, **changes):
        return pair(address, age_hours=58 * 24, dexId="pumpfun", liquidity=None, marketCap=cap, priceUsd="0.00002",
                    baseToken={"address": address, "symbol": symbol}, **{"volume": {"h24": 3e4, "h1": 3e4, "m5": 9e3},
                    "priceChange": {"m5": 40, "h1": 400}, "txns": {"h1": {"buys": 400, "sells": 250}, "m5": {"buys": 200, "sells": 100}}, **changes})

    def test_about_to_graduate(self):
        row = lambda a, dex="pump-fun", cap="20000": {"attributes": {"fdv_usd": cap}, "relationships": {
            "base_token": {"data": {"id": f"solana_{a}"}}, "dex": {"data": {"id": dex}}}}
        self.api.trending = {"solana": [row("War"), row("Out", dex="pumpswap"), row("Tiny", cap="2900"), row("../evil"), {}, None]}
        self.api.batch = self.api.full = {"solana/War": [self.climbing("War")]}
        self.api.live = {"War": {"usdPrice": 0.00002}}
        graduated = bot.os.environ["DISCORD_WEBHOOK"] + "2"
        with mock.patch.dict("os.environ", {"DISCORD_WEBHOOK_GRADUATED": graduated}):
            self.assertEqual(self.run_bot("--almost", "--dry-run"), 0)
            self.assertEqual(self.run_bot("--almost"), 0)
            self.assertEqual(self.run_bot("--almost"), 0)  # once only
        self.assertEqual(self.api.hooks, ["/hook2"])
        post = self.api.posts[0]
        self.assertEqual(post["content"], "🔥 ABOUT TO GRADUATE (EXTREME RISK): TOK on solana")  # no ping
        self.assertEqual(post["allowed_mentions"], {"parse": []})
        self.assertIn("Worth $20.00K now, $9.00K traded in 5 minutes", post["embeds"][0]["description"])
        self.assertFalse(any("Out" in p or "Tiny" in p or "evil" in p for p in self.api.paths))
        book = json.loads(self.state.with_name("almost_paper.json").read_text(encoding="utf-8"))
        self.assertEqual(book["solana:War"]["alert"]["price"], 0.00002)
        self.assertFalse(self.state.exists())  # so it still gets its own alert when it graduates

    def test_about_to_graduate_leaves_new_coins_to_the_fast_bot(self):
        row = lambda a: {"attributes": {"fdv_usd": "20000"}, "relationships": {"base_token": {"data": {"id": f"solana_{a}"}}, "dex": {"data": {"id": "pump-fun"}}}}
        young = lambda n: {**self.climbing(n, symbol=n), "pairCreatedAt": time.time() * 1000 - 6e5}
        self.api.trending = {"solana": [row("Old"), row("Young"), row("Sent")]}
        self.api.batch = self.api.full = {"solana/Old": [self.climbing("Old", symbol="Old")], "solana/Young": [young("Young")], "solana/Sent": [self.climbing("Sent", symbol="Sent")]}
        self.api.almost = {"lastTick": time.time() * 1000, "discord": {"on": True, "status": 200}, "coins": {"Sent": {}}}
        with mock.patch.dict("os.environ", {"FAST_ALERTS_URL": bot.API + "/alerts"}):
            self.run_bot("--almost")
            self.assertEqual([p["content"].split(": ")[1] for p in self.api.posts], ["Old on solana"])
            self.api.almost["lastTick"] -= 300_000  # it stopped, so this scan takes over
            self.run_bot("--almost")
            self.assertEqual([p["content"].split(": ")[1] for p in self.api.posts], ["Old on solana", "Young on solana"])
            self.api.broken = {"almost"}
            self.assertEqual(self.run_bot("--almost"), 0)
            self.assertNotIn("/almost", self.log)

    def test_about_to_graduate_limits(self):
        row = lambda a: {"attributes": {"fdv_usd": "20000"}, "relationships": {"base_token": {"data": {"id": f"solana_{a}"}}, "dex": {"data": {"id": "pump-fun"}}}}
        coins = {n: self.climbing(n, symbol=n[:2], volume={"h24": 3e4, "h1": 3e4, "m5": 9e3 + i}) for i, n in enumerate(("AaOne", "AaTwo", "Bb", "Cc"))}
        self.api.trending = {"solana": [row(n) for n in coins]}
        self.api.batch = self.api.full = {f"solana/{n}": [p] for n, p in coins.items()}
        self.assertEqual(self.run_bot("--almost"), 0)
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.run_bot("--almost"), 0)  # one of the two with the same name is skipped
        self.assertEqual(len(self.api.posts), 3)
        self.api.rugcheck = {"score": 99, "risks": [{"name": "Creator history of rugged tokens", "level": "danger"}]}
        self.api.trending, self.api.batch = {"solana": [row("Dd")]}, {"solana/Dd": [self.climbing("Dd", symbol="Dd")]}
        self.api.full = self.api.batch
        self.assertEqual(self.run_bot("--almost"), 0)
        self.assertIn("Blocked solana:Dd", self.log)
        self.assertEqual(len(self.api.posts), 3)
        self.api.broken = {"networks"}
        with self.assertRaises(RuntimeError):
            self.run_bot("--almost")

    def test_new_coin_is_watched_until_it_passes_then_alerts_once(self):
        quiet = {"txns": {"h1": {"buys": 5, "sells": 1}}}
        self.api.new = {"bsc": [self.new_pool("bsc", self.A, 20), {"attributes": {"pool_created_at": "soon"}}, {}, None,
                                self.new_pool("bsc", "../evil", 20)]}
        key = f"bsc/{self.A.lower()}"
        self.api.batch = self.api.full = {key: [self.launch(self.A, **quiet)]}
        self.assertEqual(self.run_bot("--new"), 0)
        self.assertEqual(self.api.posts, [])
        self.api.new = {}  # it has dropped off the new list, but is still watched
        self.api.batch = self.api.full = {key: [self.launch(self.A)]}
        self.assertEqual(self.run_bot("--new", "--dry-run"), 0)
        self.api.discord = 500
        self.assertEqual(self.run_bot("--new"), 1)
        self.api.discord = 204
        self.assertEqual(self.run_bot("--new"), 0)
        self.assertEqual(self.run_bot("--new"), 0)
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn("JUST LAUNCHED", self.api.posts[0]["content"])
        self.assertNotIn("@everyone", self.api.posts[0]["content"])
        self.assertEqual(self.api.posts[0]["allowed_mentions"], {"parse": []})
        self.assertIn("Launched 20 minutes ago", self.api.posts[0]["embeds"][0]["description"])

        self.api.boosts = []  # the main scan now watches it for a crash
        self.api.batch = self.api.full = {key: [self.launch(self.A, h1=-80)]}
        self.run_bot()
        self.assertIn("DANGER", self.api.posts[1]["content"])

    def test_new_coins_that_must_not_alert(self):
        coins = {"Young": self.launch("Young", 8), "Sells": self.launch("Sells", txns={"h1": {"buys": 200, "sells": 200}, "m5": {"buys": 10, "sells": 10}}),
                 "Falling": self.launch("Falling", h1=-5),
                 "Dead": self.launch("Dead", txns={"h1": {"buys": 200, "sells": 100}, "m5": {"buys": 0, "sells": 0}}), "Empty": self.launch("Empty", volume=None), "Old": self.launch("Old")}
        self.api.new = {"solana": [self.new_pool("solana", a, 8 if a == "Young" else 20) for a in coins]}
        self.api.batch = {f"solana/{a}": [p] for a, p in coins.items()}
        self.api.full = {**self.api.batch, "solana/Old": [coins["Old"], pair("Old", liquidity=1, age_hours=900)]}
        self.run_bot("--new")
        self.assertEqual(self.api.posts, [])

    def test_red_flags_block_new_coins_but_only_mark_bigger_ones(self):
        self.api.rugcheck = {"score": 9, "risks": [{"name": "Creator history of rugged tokens", "level": "danger"}]}
        self.api.boosts = [{"chainId": "solana", "tokenAddress": a} for a in ("Scout", "Heads")]
        self.api.new = {"solana": [self.new_pool("solana", "New", 20)]}
        self.api.batch = self.api.full = {"solana/New": [self.launch("New")], "solana/Heads": [pair("Heads")],
                                          "solana/Scout": [pair("Scout", h1=300, age_hours=5)]}
        self.run_bot("--new")
        self.assertIn("Blocked solana:New", self.log)
        self.run_bot()
        self.assertIn("Blocked solana:Scout", self.log)
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn("**• The creator has made scam coins before. They could do it again**", self.api.posts[0]["embeds"][0]["description"])
        self.api.rugcheck = None  # a new coin needs proof, so no data blocks it until a later scan
        self.run_bot("--new")
        self.assertIn("could not confirm locked liquidity", self.log)
        self.api.rugcheck = {"score": 1, "risks": []}
        self.run_bot("--new")
        self.assertIn("### ✅ PASSED SCAM CHECK\n**No red flags found, liquidity locked 🔒**", self.api.posts[1]["embeds"][0]["description"])

    def test_young_coins_need_locked_liquidity(self):
        token = lambda **changes: {**bot.summarize("bnb", [pair(self.A, age_hours=5)], time.time()), **changes}
        reason = lambda t, tier=4: bot.check_coin(t, tier)[2]
        for burned, want in ((1000, None), (900, None), (899, "liquidity can be pulled out"), (0, "liquidity can be pulled out"),
                             (None, "could not confirm locked liquidity")):
            self.api.burned = burned
            self.assertEqual(reason(token()), want, burned)
        self.assertIsNone(reason(token(age_hours=168)))  # older coins are only marked
        self.assertIsNone(reason(token(on_launchpad=True)))
        self.assertEqual(reason(token(age_hours=None)), "could not confirm locked liquidity")
        self.api.burned = 1000
        self.assertEqual(reason(token(pool="0x" + "ab" * 32)), "could not confirm locked liquidity")
        self.assertEqual(reason(token(chain="monad")), "could not confirm locked liquidity")
        unlocked = {"score": 50, "risks": [{"name": "Large Amount of LP Unlocked", "level": "danger"}]}
        solana = token(chain="solana", address="Abc")
        self.assertIsNone(reason(solana))
        self.api.rugcheck = unlocked
        self.assertEqual(reason(solana), "liquidity can be pulled out")

    def test_meteora_launch_with_a_pumpswap_side_pool_is_blocked(self):
        coin = lambda dex, liquidity: pair("Fake", h1=50, liquidity=liquidity, age_hours=1, dexId=dex, volume={"h24": 9e5, "h1": 1e5},
                                           txns={"h1": {"buys": 200, "sells": 100}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Fake"}]
        self.api.batch = self.api.full = {"solana/Fake": [coin("pumpswap", 25e3), coin("meteoradbc", 0), coin("meteora", 5)]}
        self.run_bot()
        self.assertIn("Blocked solana:Fake: liquidity can be pulled out", self.log)
        self.api.batch = self.api.full = {"solana/Fake": [coin("pumpswap", 25e3), coin("pumpfun", 0)]}
        self.run_bot()
        self.assertEqual([p["content"].split("\n")[-1].split(" (")[0] for p in self.api.posts], ["🎓 GRADUATED"])

    def test_clean_graduated_alert_is_highlighted(self):
        coin = lambda dex, liquidity: pair("Grad", h1=50, liquidity=liquidity, age_hours=1, dexId=dex, volume={"h24": 9e5, "h1": 1e5},
                                           txns={"h1": {"buys": 200, "sells": 100}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Grad"}]
        self.api.batch = self.api.full = {"solana/Grad": [coin("pumpswap", 25e3), coin("pumpfun", 0)]}
        for risks, clean in (([], True), ([{"name": "Mutable metadata", "level": "warn"}], False)):
            self.api.rugcheck = {"score": 1, "risks": risks}
            self.state.unlink(missing_ok=True)
            self.run_bot()
            post = self.api.posts[-1]
            self.assertEqual(post["content"].startswith("# 🌟 NO SCAM SIGNS FOUND 🌟\n🎓 GRADUATED (HIGH RISK): TOK"), clean)
            self.assertTrue(post["content"].endswith("@everyone"))
            self.assertEqual(post["embeds"][0]["color"], 0xFFD700 if clean else bot.TIERS[6][1])
            self.assertEqual(post["embeds"][0]["title"].startswith("🌟"), clean)
        self.assertEqual(len(self.api.posts), 2)

    def test_fresh_graduate_is_found_without_any_list(self):
        coin = lambda name, dex, liquidity: pair(name, h1=50, liquidity=liquidity, age_hours=0.2, dexId=dex, volume={"h24": 9e4, "h1": 5e4},
                                                 txns={"h1": {"buys": 200, "sells": 100}})
        memory = self.state.with_name("new_coins.json")
        memory.write_text(json.dumps({"solana:Mem": time.time() - 900, "solana:Old": time.time() - 4000, "solana:Curve": time.time() - 900,
                                      "bnb:0x1": time.time()}), encoding="utf-8")
        before = memory.read_bytes()
        self.api.new = {"solana": [self.new_pool("solana", "Now", 1)]}
        self.api.batch = self.api.full = {f"solana/{n}": [coin(n, "pumpswap", 25e3), coin(n, "pumpfun", 0)] for n in ("Mem", "Old", "Now")}
        self.api.batch["solana/Curve"] = [coin("Curve", "pumpfun", 0)]
        self.run_bot()
        self.run_bot()
        sent = sorted(p["embeds"][0]["url"].rsplit("/", 1)[-1] for p in self.api.posts)
        self.assertEqual(sent, ["Mem", "Now"])
        self.assertEqual(memory.read_bytes(), before)
        memory.write_text("broken", encoding="utf-8")
        self.api.broken = {"networks"}
        self.assertEqual(self.run_bot(), 0)

    def test_graduates_are_read_from_the_blockchain(self):
        now = time.time()
        names = ("Newpump", "Oldpump", "Failpump", "Hidden")
        self.api.batch = self.api.full = {f"solana/{n}": [pair(n, h1=50, liquidity=25e3, age_hours=0.02, dexId="pumpswap",
                                          volume={"h24": 5e4, "h1": 5e4}, txns={"h1": {"buys": 200, "sells": 100}})] for n in names}
        self.api.graduations = {"a": ({"blockTime": now - 30}, ["Newpump", "So111"]), "b": ({"blockTime": now - 4000}, ["Oldpump"]),
                                "c": ({"blockTime": now - 30, "err": {"x": 1}}, ["Failpump"]), "d": ({"blockTime": now - 30}, None),
                                "e": ({"blockTime": now - 30}, ["Hidden"])}
        self.run_bot()
        self.assertEqual([p["embeds"][0]["url"].rsplit("/", 1)[-1] for p in self.api.posts], ["Newpump"])
        self.assertIn("1 of 3 graduations could not be read", self.log)
        self.api.broken = {"solana"}
        self.assertEqual(self.run_bot(), 0)
        self.assertIn("blockchain graduations failed", self.log)

    def test_easier_rules_need_a_spotless_scam_check(self):
        coin = lambda dex: pair("Early", h1=2, liquidity=8500, age_hours=0.2, dexId=dex, volume={"h24": 1e4, "h1": 1e4},
                                txns={"h1": {"buys": 60, "sells": 50}, "m5": {"buys": 30, "sells": 20}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Early"}]
        self.api.batch = self.api.full = {"solana/Early": [coin("pumpswap"), coin("pumpfun")]}
        self.api.rugcheck = {"score": 1, "risks": [{"name": "Mutable metadata", "level": "warn"}]}
        self.run_bot()
        self.assertEqual(self.api.posts, [])
        self.assertIn("Waiting on solana:Early", self.log)
        self.api.rugcheck = {"score": 1, "risks": []}
        self.run_bot()
        self.assertEqual(len(self.api.posts), 1)
        self.assertTrue(self.api.posts[0]["content"].startswith("# 🌟 NO SCAM SIGNS FOUND"))

    def test_a_whale_that_starts_selling_is_remembered(self):
        paper = self.state.with_name("paper.json")
        coin = lambda dex, liquidity: pair("Smoke", h1=40, priceUsd="1", liquidity=liquidity, age_hours=0.2, dexId=dex, volume={"h24": 25e3, "h1": 25e3},
                                           txns={"h1": {"buys": 300, "sells": 200}, "m5": {"buys": 90, "sells": 60}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Smoke"}]
        self.api.batch = self.api.full = {"solana/Smoke": [coin("pumpswap", 14e3), coin("pumpfun", 0)]}
        whale = {"name": "Single holder ownership", "level": "warn", "value": "36.0%"}
        self.api.rugcheck = {"score": 1, "risks": [whale]}
        self.run_bot()
        self.assertEqual(json.loads(paper.read_text(encoding="utf-8"))["solana:Smoke"]["flags"], [[], ["One wallet holds 36%"]])
        self.api.rugcheck = {"score": 1, "risks": []}  # it sold, so the scam check now looks clean
        self.run_bot()
        self.assertEqual(self.api.posts, [])
        self.api.batch = self.api.full = {"solana/Smoke": [coin("pumpswap", 25e3), coin("pumpfun", 0)]}
        self.run_bot()  # big enough for the harder rules, but never called clean
        self.assertEqual(len(self.api.posts), 1)
        self.assertNotIn("NO SCAM SIGNS", self.api.posts[0]["content"])
        self.assertIn("A wallet that held 36% has been selling", self.api.posts[0]["embeds"][0]["description"])
        for first, count in (([[], ["One wallet holds 19%"]], 0), ([["One wallet holds 58%"], []], 1), (None, 0), ("x", 0)):
            paper.write_text(json.dumps({"solana:Smoke": {"flags": first}}), encoding="utf-8")
            self.assertEqual(len(bot.remember_whale("solana:Smoke", ([], []))[1]), count, first)
        self.assertIsNone(bot.remember_whale("solana:Smoke", None))
        paper.write_text("broken", encoding="utf-8")
        self.assertEqual(bot.remember_whale("solana:Smoke", ([], [])), ([], []))

    def test_linked_wallets_block_a_new_coin(self):
        coin = lambda dex: pair("Dump", h1=50, liquidity=25e3, age_hours=0.2, dexId=dex, volume={"h24": 9e4, "h1": 5e4},
                                txns={"h1": {"buys": 200, "sells": 100}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Dump"}]
        self.api.batch = self.api.full = {"solana/Dump": [coin("pumpswap"), coin("pumpfun")]}
        self.api.rugcheck = {"score": 1, "risks": [], "token": {"supply": 1000}, "insiderNetworks": [{"tokenAmount": 449}]}
        self.run_bot()
        self.assertEqual(self.api.posts, [])
        self.assertIn("Linked wallets got 45% of the coins", self.log)
        self.api.rugcheck["insiderNetworks"] = [{"tokenAmount": 150}]  # a warning, so an alert but no gold
        self.run_bot()
        self.assertTrue(self.api.posts[0]["content"].startswith("🎓 GRADUATED"))
        self.assertIn("They can all sell at once and crash it", self.api.posts[0]["embeds"][0]["description"])

    def test_a_coin_that_already_crashed_is_not_sent(self):
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Gone"}]
        self.api.batch = self.api.full = {"solana/Gone": [pair("Gone", priceUsd="1")]}
        for live, sent in ((0.02, 0), (0.7, 0), (0.71, 1)):
            self.api.live = {"Gone": {"usdPrice": live}}
            self.run_bot()
            self.assertEqual(len(self.api.posts), sent, live)
            self.assertEqual("Not sent solana:Gone: the price already crashed" in self.log, not sent)
        self.api.live = {"Gone": {"usdPrice": 0.1}}  # DANGER must still go out
        self.api.batch = self.api.full = {"solana/Gone": [pair("Gone", h1=-80, priceUsd="1")]}
        self.run_bot()
        self.assertEqual(len(self.api.posts), 2)
        self.assertIn("DANGER", self.api.posts[1]["content"])

    def test_live_price_problems_do_not_stop_alerts(self):
        for live in ({}, {"Abc": None}, {"Abc": {"usdPrice": None}}, None, []):
            self.api.live = live
            self.assertFalse(bot.already_crashed(metrics(price=1)))
        with mock.patch.object(bot, "request_json", side_effect=OSError):
            self.assertFalse(bot.already_crashed(metrics(price=1)))

    def test_pretend_trades(self):
        paper = self.state.with_name("paper.json")
        coin = lambda dex, liquidity=9e3: pair("Pap", h1=-20, liquidity=liquidity, age_hours=0.2, dexId=dex, priceUsd="1",
                                               volume={"h24": 9e3, "h1": 9e3}, txns={"h1": {"buys": 90, "sells": 100}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Pap"}]
        self.api.batch = self.api.full = {"solana/Pap": [coin("pumpswap"), coin("pumpfun")]}
        self.api.live = {"Pap": {"usdPrice": 2}}
        start = time.time()
        for minutes, price in ((0, 2), (1, 3), (3, 4.2), (20, 0.5), (70, 50)):
            self.api.live = {"Pap": {"usdPrice": price}}
            with mock.patch.object(bot.time, "time", lambda: start + minutes * 60):
                self.run_bot()
        self.assertEqual(self.api.posts, [])  # the rules skip it, but it is still tracked
        e = json.loads(paper.read_text(encoding="utf-8"))["solana:Pap"]
        self.assertEqual((e["price"], e["max"], e["min"], e["flags"], e["locked"]), (2, 2.1, 0.25, [[], []], True))
        self.assertEqual((e["hit"]["1.5"], e["hit"]["2"], e["hit"]["0.3"]), (1, 3, 20))
        self.assertEqual((e["path"]["1"], e["path"]["3"], e["path"]["15"]), (1.5, 2.1, 0.25))
        paper.write_text("broken", encoding="utf-8")
        self.assertEqual(self.run_bot(), 0)
        self.assertIn("pretend trades failed", self.log)

    def test_coins_from_the_fast_bot_are_not_alerted_twice(self):
        coin = lambda price: [pair("Quick", h1=50, liquidity=25e3, age_hours=0.2, dexId=dex, priceUsd=str(price), volume={"h24": 5e4, "h1": 5e4},
                                   txns={"h1": {"buys": 200, "sells": 100}}) for dex in ("pumpswap", "pumpfun")]
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Quick"}]
        self.api.batch = self.api.full = {"solana/Quick": coin(1)}
        alert = {"symbol": "TOK", "at": time.time() * 1000, "price": 1, "liquidity": 25e3, "volume1": 6e3, "h1": 9, "buys": 50, "sells": 40, "ageHours": 0.1}
        feed = lambda **coins: {"coins": coins}
        with mock.patch.dict("os.environ", {"FAST_ALERTS_URL": bot.API + "/fast"}):
            self.api.fast = [feed(), feed(Quick=alert)]  # sent while this scan was running
            self.run_bot()
            self.assertEqual(self.api.posts, [])
            saved = json.loads(self.state.read_text(encoding="utf-8"))["solana:Quick"]
            self.assertEqual((saved["tier"], saved["price"], saved["fast"], saved["stats"]["volume1"]), (6, 1, True, 6000))
            self.api.batch = self.api.full = {"solana/Quick": coin(2.1)}
            self.api.fast = [feed(Quick=alert)]
            self.run_bot()  # but its updates do come
            self.assertEqual([p["content"].split(":")[0] for p in self.api.posts], ["📈 UP SINCE ALERT"])
            self.state.unlink()
            self.api.posts.clear()
            self.api.fast = [feed(Quick={"at": "x"}, **{"b/d": alert}), {"coins": []}]
            self.run_bot()  # nonsense is ignored
            self.assertEqual(len(self.api.posts), 1)
            self.api.broken = {"fast"}
            self.assertEqual(self.run_bot(), 0)
            self.assertIn("fast alerts could not be read", self.log)
            self.assertNotIn("/fast", self.log)

    def test_at_most_three_graduates_per_scan(self):
        names = [f"G{i}" for i in range(5)]
        self.api.boosts = [{"chainId": "solana", "tokenAddress": n} for n in names]
        self.api.batch = self.api.full = {f"solana/{n}": [
            pair(n, h1=50, liquidity=25e3, age_hours=0.2, dexId=dex, volume={"h24": 9e4, "h1": 2e4 + i},
                 txns={"h1": {"buys": 200, "sells": 100}}) for dex in ("pumpswap", "pumpfun")] for i, n in enumerate(names)}
        self.run_bot()
        self.assertEqual({p["embeds"][0]["url"].rsplit("/", 1)[-1] for p in self.api.posts}, {"G4", "G3", "G2"})
        self.run_bot()
        self.assertEqual(len(self.api.posts), 5)

    def test_clean_graduates_are_sent_first(self):
        coin = lambda name, dex, liquidity: pair(name, h1=50, liquidity=liquidity, age_hours=1, dexId=dex, volume={"h24": 9e5, "h1": 1e5},
                                                 txns={"h1": {"buys": 200, "sells": 100}})
        names = ("Aaa", "Bbb", "Ccc")
        self.api.boosts = [{"chainId": "solana", "tokenAddress": n} for n in names]
        self.api.batch = self.api.full = {f"solana/{n}": [coin(n, "pumpswap", 50e3)] + ([coin(n, "pumpfun", 0)] if n != "Aaa" else []) for n in names}
        checks = {"Aaa": ([], []), "Bbb": ([], ["Mutable metadata"]), "Ccc": ([], [])}
        with mock.patch.object(bot, "scam_check", lambda t: checks[t["address"]]):
            self.run_bot()
        order = [p["embeds"][0]["url"].rsplit("/", 1)[-1] for p in self.api.posts]
        self.assertEqual(order, ["Ccc", "Bbb", "Aaa"])  # clean graduate, other graduate, EARLY SCOUT

    def test_sell_simulation_is_combined_with_goplus(self):
        token = metrics(chain="bnb", address=self.A)
        for goplus, honeypot, want in (({"holder_count": "9"}, None, ([], [])), (None, None, None), (None, False, ([], [])),
                                       (None, True, ([bot.CANNOT_SELL], [])),
                                       ({"is_honeypot": "1", "is_mintable": "1"}, True, ([bot.CANNOT_SELL], ["More coins can be created"]))):
            self.api.goplus, self.api.honeypot = goplus, honeypot
            self.assertEqual(bot.scam_check(token), want)
        self.api.broken = {"token_security"}
        self.assertIsNone(bot.scam_check({**token, "chain": "monad"}))  # the sell simulation does not cover Monad

    def test_profit_milestones_are_sent_once_each(self):
        def at(price, **changes):
            self.serve(pair(self.A, h1=12, priceUsd=str(price), txns={"h1": {"buys": 50, "sells": 30}}, **changes))
            self.run_bot()
        at(1)
        at(1.9)
        self.assertEqual(len(self.api.posts), 1)
        at(1000, liquidity={"usd": 500})  # fake price without liquidity
        self.assertNotIn("UP SINCE ALERT", self.api.posts[-1]["content"])
        self.state.unlink()
        self.api.posts.clear()
        for price in (1, 2, 2.5, 6, 3, 2):
            at(price)
        self.assertEqual([p["content"].split(":")[0] for p in self.api.posts],
                         ["👀 HEADS UP", "📈 UP SINCE ALERT", "📈 UP SINCE ALERT"])
        self.assertIn("Up 6.0x since the alert ($1.000 → $6.000)", self.api.posts[2]["embeds"][0]["description"])

    def test_spike_and_good_signs_updates(self):
        def at(price, minutes, m5=1, volume1=5e4, **changes):
            self.serve(pair(self.A, priceUsd=str(price), priceChange={"m5": m5, "h1": 12, "h6": 5, "h24": 5},
                            volume={"h24": 2e6, "h1": volume1, "m5": 9e3},
                            txns={"h1": {"buys": 90, "sells": 60}, "m5": {"buys": 40, "sells": 20}}, **changes))
            if self.state.exists():
                state = json.loads(self.state.read_text(encoding="utf-8"))
                for entry in state.values():
                    entry["alerted_at"] = datetime.fromtimestamp(time.time() - minutes * 60, timezone.utc).isoformat()
                self.state.write_text(json.dumps(state), encoding="utf-8")
            self.run_bot()
            return [p["content"].split(":")[0] for p in self.api.posts]
        self.assertEqual(at(1, 0), ["👀 HEADS UP"])
        self.assertEqual(at(1.3, 5, m5=30), ["👀 HEADS UP"])
        self.assertEqual(at(1.3, 15, m5=30)[1:], ["🔥 SPIKING NOW"])
        text = self.api.posts[-1]["embeds"][0]["description"]
        self.assertIn("🔥 Up 30% in 5 minutes", text)
        self.assertIn("+30% since the alert ($1.000 → $1.300)", text)
        self.assertEqual(len(at(1.3, 20, m5=30)), 2)  # at most once an hour
        self.assertEqual(at(1.3, 40)[2:], ["💪 GOOD SIGNS"])
        self.assertIn("💪 +30% since the alert", self.api.posts[-1]["embeds"][0]["description"])
        self.assertEqual(len(at(1.4, 60)), 3)  # once per alert
        self.assertEqual(at(0.4, 70)[3:], ["🔴 DANGER"])
        self.assertEqual(len(at(1.4, 80, m5=30)), 4)  # no more updates after DANGER

    def test_mega_spike_for_new_and_known_coins(self):
        def at(price, m5, h1, **changes):
            self.serve(pair(self.A, age_hours=20, liquidity=30e3, priceUsd=str(price), priceChange={"m5": m5, "h1": h1},
                            volume={"h24": 9e4, "h1": 6e4, "m5": 9e3},
                            txns={"h1": {"buys": 100, "sells": 90}, "m5": {"buys": 40, "sells": 20}}, **changes))
            self.run_bot()
            return [p["content"].split(":")[0] for p in self.api.posts]
        self.api.burned = 0  # rigged: liquidity can be pulled out
        self.assertEqual(at(1, 15, 1700), ["⛔ DON'T BUY"])
        post = self.api.posts[0]
        self.assertNotIn("@everyone", post["content"])
        self.assertEqual(post["allowed_mentions"], {"parse": []})
        text = post["embeds"][0]["description"]
        self.assertIn("The owner can pull the money out at any time", text)
        self.assertNotIn("Target", text)
        self.assertNotIn("buys /", text)
        self.assertNotIn("PASSED", text)
        self.assertEqual(len(at(1, 15, 1700)), 1)  # once per coin
        self.assertEqual(len(at(0.1, -60, -90)), 1)  # and no updates about it
        self.state.unlink()
        self.api.posts.clear()
        self.api.burned = None  # only unsure, so no warning and no alert
        self.assertEqual(at(1, 15, 1700), [])
        self.assertIn("No MEGA SPIKE", self.log)
        self.api.burned = 1000
        self.assertEqual(at(1, 15, 1700), ["🌋 MEGA SPIKE"])
        self.assertIn("🌋 Up 15% in 5 minutes and 1700% in 1h", self.api.posts[0]["embeds"][0]["description"])
        self.assertNotIn("@everyone", self.api.posts[0]["content"])  # already ran, so no ping
        self.assertEqual(len(at(1.1, 60, 1700)), 1)  # once per coin
        self.assertEqual(at(2.1, 60, 1700)[1:], ["📈 UP SINCE ALERT"])  # and it is watched from then on
        self.assertEqual(at(0.4, 5, -20)[2:], ["🔴 DANGER"])
        # A coin that was already alerted keeps its first alert's details.
        key = f"{self.chain_of_a()}:{self.A.lower()}"
        entry = {"symbol": "TOK", "tier": 4, "price": 1, "liquidity": 30e3,
                 "alerted_at": datetime.now(timezone.utc).isoformat()}
        self.state.write_text(json.dumps({key: entry}), encoding="utf-8")
        self.assertEqual(at(1.5, 60, 100)[3:], ["🌋 MEGA SPIKE"])
        self.assertIn("+50% since the alert", self.api.posts[-1]["embeds"][0]["description"])
        saved = json.loads(self.state.read_text(encoding="utf-8"))[key]
        self.assertEqual({k: saved[k] for k in entry}, entry)
        self.assertEqual(saved["mega_at"], saved["spike_at"])

    def test_dont_buy_when_a_tier_alert_was_blocked(self):
        coin = lambda dex, liquidity: pair("Fake", liquidity=liquidity, age_hours=1, dexId=dex, priceChange={"m5": 20, "h1": 900},
                                           volume={"h24": 9e5, "h1": 1e5, "m5": 2e4},
                                           txns={"h1": {"buys": 200, "sells": 100}, "m5": {"buys": 50, "sells": 20}})
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Fake"}]
        self.api.batch = self.api.full = {"solana/Fake": [coin("pumpswap", 25e3), coin("meteoradbc", 0)]}
        self.run_bot()
        self.run_bot()
        self.assertEqual([p["content"].split(":")[0] for p in self.api.posts], ["⛔ DON'T BUY"])

    def test_dont_buy_limits(self):
        now = time.time()
        ago = lambda minutes: datetime.fromtimestamp(now - minutes * 60, timezone.utc).isoformat()
        alert = lambda name, volume, tier=bot.DONT_BUY: (tier, name, metrics(symbol=name, volume1=volume), {})
        names = lambda alerts, state: [a[1] for a in bot.limit_dont_buy(alerts, state, now)]
        many = [alert(n, v) for n, v in (("A", 1), ("B", 5), ("C", 3), ("D", 4), ("b", 9))]
        self.assertEqual(names(many, {}), ["b", "D", "C"])
        self.assertEqual(names([*many, alert("X", 0, 6)], {"k": {"symbol": "$B", "warned_at": ago(30)}}), ["X", "D", "C"])
        self.assertEqual(names(many, {"k": {"symbol": "D", "warned_at": ago(23 * 60)}}), ["b", "C", "A"])
        self.assertEqual(names(many, {str(i): {"symbol": str(i), "warned_at": ago(5)} for i in range(3)}), [])
        token = metrics(m5=60, h1=400, volume1=50e3)
        self.assertIsNone(bot.dont_buy("k", token, ([], ["Hidden owner"]), None))
        self.assertIsNone(bot.dont_buy("k", token, None, None))
        self.assertIsNone(bot.dont_buy("k", {**token, "volume1": 49_999}, (["Bad"], []), True))
        self.assertIsNotNone(bot.dont_buy("k", token, (["Bad"], []), True))
        self.assertIsNotNone(bot.dont_buy("k", token, None, False))

    def chain_of_a(self):
        return next(iter(json.loads(self.state.read_text(encoding="utf-8")))).split(":")[0]

    def test_good_signs_needs_a_clear_scam_check(self):
        entry = {"alerted_at": "2026-01-01T00:00:00+00:00", "price": 1, "liquidity": 3e5}
        token = bot.summarize("bnb", [pair(self.A, priceUsd="1.5", volume={"h1": 5e4, "m5": 1},
                                           txns={"h1": {"buys": 90, "sells": 60}, "m5": {"buys": 9, "sells": 2}})], time.time())
        for check, sent in (((([], []), None, None), True), (((["Bad"], []), None, None), False), ((None, None, None), False),
                            ((([], []), False, "liquidity can be pulled out"), False)):
            with mock.patch.object(bot, "check_coin", lambda *_: check):
                self.assertEqual(bot.follow_up("k", entry, token, time.time(), []) is not None, sent, check)

    def test_each_scan_writes_only_its_own_file(self):
        launched = self.state.with_name("launched.json")
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Main"}]
        self.api.new = {"solana": [self.new_pool("solana", "New", 20)]}
        self.api.batch = self.api.full = {"solana/New": [self.launch("New")], "solana/Main": [pair("Main")]}
        self.run_bot("--new")
        self.assertFalse(self.state.exists())
        before = launched.read_bytes()
        self.api.batch = self.api.full = {"solana/New": [self.launch("New", h1=-80)], "solana/Main": [pair("Main")]}
        self.run_bot()
        self.run_bot()
        self.run_bot("--new")
        self.assertEqual(launched.read_bytes(), before)
        self.assertEqual([p["content"].split(" ")[1] for p in self.api.posts], ["JUST", "DANGER:", "HEADS"])

    def test_every_alert_goes_to_its_own_channel(self):
        main = bot.os.environ["DISCORD_WEBHOOK"]
        where = lambda tier, first=None: bot.channel(tier, main, first)[1].rpartition("/")[2]
        self.assertEqual({where(t, 7) for t in bot.TIERS if t not in bot.FOLLOW_UPS}, {"hook"})  # nothing set up yet
        secrets = {name: main.replace("hook", name[16:]) for name in bot.CHANNELS.values()}
        with mock.patch.dict("os.environ", secrets):
            self.assertEqual({t: where(t, 7 if t in bot.FOLLOW_UPS else None) for t in bot.TIERS}, {
                1: "hook", 2: "hook", 3: "CLIMBING", 4: "CLIMBING", 5: "CLIMBING", 6: "GRADUATED", 7: "LAUNCHED", 13: "GRADUATED",
                0: "UPDATES", 8: "UPDATES", 9: "UPDATES", 10: "UPDATES", 11: "UPDATES", 12: "UPDATES"})
            self.run_bot("--test")
            sent = {hook: post["content"].split("gets:** ")[1] for hook, post in zip(self.api.hooks, self.api.posts, strict=True)}
            self.assertEqual(sent, {
                "/hook": "🟢 SAFE TREND, 🚀 FULL SIGNAL", "/CLIMBING": "🔭 EARLY SCOUT, ⚡ BREAKOUT, 👀 HEADS UP",
                "/GRADUATED": "🎓 GRADUATED (HIGH RISK), 🔥 ABOUT TO GRADUATE (EXTREME RISK)", "/LAUNCHED": "🆕 JUST LAUNCHED (EXTREME RISK)",
                "/UPDATES": "🔴 DANGER, ⛔ DON'T BUY, 🌋 MEGA SPIKE, 🔥 SPIKING NOW, 📈 UP SINCE ALERT, 💪 GOOD SIGNS"})
        workflow = (Path(bot.__file__).parent / ".github/workflows/schedule.yml").read_text(encoding="utf-8")
        for name in {"DISCORD_WEBHOOK", *secrets}:
            self.assertEqual(workflow.count(f"{name}: ${{{{ secrets.{name} }}}}"), 4, name)

    def test_launchpad_coin_alerts_again_when_it_graduates(self):
        busy = {"h1": {"buys": 300, "sells": 200}, "m5": {"buys": 10, "sells": 10}}
        pad = {**self.launch("Pad", txns=busy, dexId="pumpfun"), "liquidity": None}
        self.api.boosts = [{"chainId": "solana", "tokenAddress": "Pad"}]
        self.api.new = {"solana": [self.new_pool("solana", "Pad", 20)]}
        self.api.batch = self.api.full = {"solana/Pad": [pad]}
        self.run_bot("--new")
        self.api.batch = self.api.full = {"solana/Pad": [pad, self.launch("Pad", txns=busy, dexId="pumpswap")]}
        self.run_bot()
        self.run_bot()
        self.assertEqual([p["content"].split("\n")[-1].split(" (")[0] for p in self.api.posts], ["🆕 JUST LAUNCHED", "🎓 GRADUATED"])

    def test_launched_alerts_use_their_own_channel(self):
        second = bot.os.environ["DISCORD_WEBHOOK"] + "2"
        with mock.patch.dict("os.environ", {"DISCORD_WEBHOOK_LAUNCHED": second}):
            self.api.boosts = []
            self.api.new = {"solana": [self.new_pool("solana", "New", 20)]}
            self.api.batch = self.api.full = {"solana/New": [self.launch("New")]}
            self.run_bot("--new")
            self.assertEqual(self.api.hooks, ["/hook2"])
            # The crash goes to the same channel. If that channel is gone, the main one still works.
            self.api.boosts = [{"chainId": "solana", "tokenAddress": "Main"}]
            self.api.batch = self.api.full = {"solana/New": [self.launch("New", h1=-80)], "solana/Main": [pair("Main")]}
            self.api.broken = {"/hook2"}
            self.assertEqual(self.run_bot(), 1)
            self.assertIn("DISCORD_WEBHOOK_LAUNCHED secret", self.log)
            self.assertNotIn("/hook", self.log)
            self.assertEqual(self.api.hooks, ["/hook2", "/hook"])
            self.api.broken = set()
            self.run_bot()
            self.assertEqual(self.api.hooks, ["/hook2", "/hook", "/hook2"])
            self.assertIn("DANGER", self.api.posts[2]["content"])
            self.run_bot("--test")
            self.assertEqual(self.api.hooks[3:5], ["/hook", "/hook2"])

    def test_launchpad_coins_need_more_trading_but_no_liquidity(self):
        pad = {"dexId": "pumpfun", "liquidity": None}
        busy = {"h1": {"buys": 250, "sells": 200}, "m5": {"buys": 10, "sells": 10}}
        coin = self.launch("Pad", volume=25e3, txns=busy)
        small = self.launch("Small", volume=24e3, symbol="SMALL", txns=busy)
        rugged = self.launch("Rug", symbol="RUG")
        coins = {"Pad": {**coin, **pad}, "Small": {**small, **pad}, "Rug": {**rugged, "liquidity": {"usd": 0}}}
        self.api.new = {"solana": [self.new_pool("solana", a, 20) for a in coins]}
        self.api.batch = self.api.full = {f"solana/{a}": [p] for a, p in coins.items()}
        self.assertEqual(self.run_bot("--new"), 0)
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn("Still on its launchpad", self.api.posts[0]["embeds"][0]["description"])
        self.api.boosts = []
        self.assertEqual(self.run_bot(), 0)  # no false DANGER from the missing liquidity
        self.assertEqual(len(self.api.posts), 1)

    def test_launch_limits(self):
        base = metrics(liquidity=15e3, volume1=15e3, h1=0.1, buys=77, sells=70, buys5=10, sells5=10, on_launchpad=False)
        self.assertTrue(bot.launch_ok(base))
        self.assertTrue(bot.launch_ok({**base, "h1": 300, "buys": 75, "sells": 20}))
        for change in ({"liquidity": 14_999}, {"liquidity": None}, {"volume1": 14_999}, {"h1": 0}, {"h1": 301},
                       {"buys": 74, "sells": 20}, {"sells": 19}, {"sells": 71}, {"buys5": 9, "sells5": 0}, {"sells5": 11},
                       {"buys5": None}):
            self.assertFalse(bot.launch_ok({**base, **change}), change)

    def test_new_coins_one_per_name_and_two_per_scan(self):
        coins = {a: self.launch(a, symbol=s, volume=v) for a, s, v in
                 (("A1", "SF", 90e3), ("A2", "$sf", 80e3), ("B", "BB", 70e3), ("C", "CC", 60e3))}
        self.api.new = {"solana": [self.new_pool("solana", a, 20) for a in coins]}
        self.api.batch = self.api.full = {f"solana/{a}": [p] for a, p in coins.items()}
        for _ in range(3):
            self.run_bot("--new")
        self.assertEqual([p["embeds"][0]["fields"][0]["value"] for p in self.api.posts], ["SF", "BB", "CC"])

    def test_new_coins_outages(self):
        self.api.new = {"bsc": [self.new_pool("bsc", self.A, 20)]}
        self.api.broken = {"tokens"}
        self.assertEqual(self.run_bot("--new"), 0)
        self.assertEqual(self.api.posts, [])
        self.api.broken = {"networks"}
        with self.assertRaises(RuntimeError):
            self.run_bot("--new")

    def saved(self):
        return json.loads(self.state.read_text(encoding="utf-8"))[f"bnb:{self.A.lower()}"]

    def test_danger_once_even_after_leaving_the_lists(self):
        self.serve(pair(self.A, h1=12, liquidity=300e3))
        self.run_bot()
        self.api.boosts = []
        self.api.batch = self.api.full = {f"bsc/{self.A.lower()}": [pair(self.A, h1=-10, liquidity=200e3)]}
        self.run_bot()
        self.assertEqual(len(self.api.posts), 1)  # a normal dip is not danger
        crash = pair(self.A, h1=-60, liquidity=30e3, txns=None)
        self.api.batch = self.api.full = {f"bsc/{self.A.lower()}": [crash]}
        self.api.discord = 500
        self.run_bot()
        self.assertNotIn("danger_at", self.saved())  # failed sends are retried
        self.api.discord = 204
        self.run_bot()
        self.run_bot()
        self.assertEqual(len(self.api.posts), 2)
        self.assertIn("DANGER", self.api.posts[1]["content"])
        reason = self.api.posts[1]["embeds"][0]["description"]
        self.assertIn("60%", reason)
        self.assertIn("90%", reason)
        self.assertEqual(self.saved()["tier"], 4)

    def test_no_false_danger_from_an_incomplete_list(self):
        self.serve(pair(self.A, liquidity=5e6))
        self.run_bot()
        self.serve(pair(self.A, liquidity=100e3))
        self.api.broken = {"token-pairs"}
        self.run_bot()
        self.assertEqual(len(self.api.posts), 1)

    def test_no_danger_without_an_alert_or_after_a_week(self):
        self.serve(pair(self.A, h1=-60))
        self.run_bot()
        old = {f"bnb:{self.A.lower()}": {"tier": 4, "liquidity": 9e6, "alerted_at": "2020-01-01T00:00:00+00:00"}}
        self.state.write_text(json.dumps(old), encoding="utf-8")
        self.run_bot()
        self.assertEqual(self.api.posts, [])

    def test_graduated_alert_then_danger(self):
        def coin(h1):
            pool = pair(self.A, h1=h1, liquidity=32e3, age_hours=2, dexId="pancakeswap", volume={"h24": 9e5, "h1": 1e5},
                        txns={"h1": {"buys": 200, "sells": 100}})
            return pair(self.A, liquidity=None, age_hours=30, dexId="flapsh"), pool
        self.serve(*coin(200))
        self.api.broken = {"token-pairs"}
        self.run_bot()
        self.assertEqual(self.api.posts, [])  # graduation time needs the full list
        self.api.broken = set()
        self.run_bot()
        self.run_bot()
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn("GRADUATED (HIGH RISK)", self.api.posts[0]["content"])
        self.assertIn("2.0 hours ago", self.api.posts[0]["embeds"][0]["description"])
        self.serve(*coin(-70))
        self.run_bot()
        self.assertIn("DANGER", self.api.posts[1]["content"])

    def test_upgrade_re_arms_danger(self):
        for h1 in (12, -60, 40, -60):
            self.serve(pair(self.A, h1=h1))
            self.run_bot()
        self.assertEqual([p["content"].split(":")[0] for p in self.api.posts],
                         ["👀 HEADS UP", "🔴 DANGER", "🚀 FULL SIGNAL (UPGRADE)", "🔴 DANGER"])

    def two_tokens(self):
        self.api.boosts = [{"chainId": "solana", "tokenAddress": a} for a in ("Weak", "Strong")]
        self.api.batch = self.api.full = {"solana/Weak": [pair("Weak", h1=12)], "solana/Strong": [pair("Strong", h1=40)]}

    def test_strongest_first(self):
        self.two_tokens()
        self.run_bot()
        self.assertEqual([p["content"].split(":")[0] for p in self.api.posts], ["🚀 FULL SIGNAL", "👀 HEADS UP"])

    def test_discord_failures_are_retried_next_run(self):
        self.two_tokens()
        for code, attempts in ((404, 1), (400, 2), (500, 4)):
            self.api.discord, self.api.attempts = code, 0
            self.assertEqual(self.run_bot(), 1)
            self.assertEqual(self.api.attempts, attempts, code)
            self.assertFalse(self.state.exists())
            self.assertNotIn("/hook", self.log)
        self.api.discord = 204
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(len(self.api.posts), 2)

    def test_slow_api_stops_at_the_time_budget(self):
        self.serve(pair(self.A))
        with mock.patch.object(bot, "LOOKUP_BUDGET", -1):
            self.assertEqual(self.run_bot(), 0)
        self.assertFalse(any("token-pairs" in p for p in self.api.paths))
        self.assertEqual(len(self.api.posts), 1)  # batch data still gives an alert

    def test_dry_run_and_test_message(self):
        self.serve(pair(self.A))
        self.assertEqual(self.run_bot("--dry-run"), 0)
        self.assertEqual((self.api.posts, self.state.exists()), ([], False))
        self.assertEqual(self.run_bot("--test"), 0)
        self.assertIn("TEST", self.api.posts[0]["content"])
        self.assertEqual(self.api.posts[0]["allowed_mentions"], {"parse": []})
        self.assertFalse(self.state.exists())

    def test_missing_webhook_and_corrupt_state(self):
        with mock.patch.dict("os.environ", {"DISCORD_WEBHOOK": ""}):
            self.assertEqual(self.run_bot(), 1)
        self.state.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_bot()
        self.assertEqual(self.api.posts, [])


if __name__ == "__main__":
    unittest.main()
