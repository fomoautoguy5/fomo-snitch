"""Offline tests: python -m unittest -v

A local server stands in for DexScreener and Discord, so nothing real is contacted.
"""

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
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
        base = metrics(liquidity=75e3, volume24=None, h1=25, h6=None, h24=None, buys=20, age_hours=23.9)
        self.check(base, 3, [{"h1": 5000}], [
            {"age_hours": 24}, {"liquidity": 74_999}, {"h1": 24.9}, {"buys": 19}, {"buys": 0, "sells": 0}])

    def test_heads_up(self):
        base = metrics(liquidity=100e3, volume24=250e3, h1=10, h6=None, h24=None, age_hours=None)
        self.check(base, 4, [{"h1": 25}], [
            {"liquidity": 99_999}, {"volume24": 249_999}, {"h1": 9.9}, {"h1": 25.1}, {"buys": 10}])

    def test_order_when_several_tiers_match(self):
        self.assertEqual(bot.classify(metrics(h1=25, buys=20)), 1)
        self.assertEqual(bot.classify(metrics(h1=25, buys=20, age_hours=2)), 2)
        self.assertEqual(bot.classify(metrics(h1=25, buys=20, age_hours=2, volume24=3e5)), 3)

    def test_any_missing_metric_is_safe(self):
        for key in ("liquidity", "volume24", "h1", "h6", "h24", "buys", "sells", "age_hours"):
            self.assertNotEqual(bot.classify(metrics(**{key: None})), 1, key)

    def test_alert_rules(self):
        allowed = {(t, p) for t in (1, 2, 3, 4) for p in (None, 1, 2, 3, 4) if bot.should_alert(t, p)}
        self.assertEqual(allowed, {(1, None), (2, None), (3, None), (4, None), (1, 2), (1, 3), (1, 4), (2, 3), (2, 4)})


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

    def test_message_neutralises_hostile_symbols(self):
        message = bot.build_message(metrics(symbol="@everyone\n**[x](http://bad)**" + "z" * 500), 4)
        self.assertEqual(message["allowed_mentions"], {"parse": []})
        self.assertNotIn("\n", message["content"])
        self.assertNotIn("http://", message["content"])
        self.assertLess(len(message["embeds"][0]["title"]), 256)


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
        kind = next(k for k in ("token-boosts", "token-pairs", "tokens") if k in self.path)
        if kind in s.broken:
            return self.reply(400)
        if kind == "token-boosts":
            return self.reply(200, s.boosts)
        chain, addresses = self.path.split("/v1/")[1].split("/")
        source = s.full if kind == "token-pairs" else s.batch
        self.reply(200, [p for a in addresses.split(",") for p in source.get(f"{chain}/{a}", [])])

    def do_POST(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.attempts += 1
        if s.discord != 204:
            return self.reply(s.discord)
        s.posts.append(body)
        self.reply(204)


def pair(address, h1=12, liquidity=300e3, age_hours=500, **changes):
    return {"baseToken": {"address": address, "symbol": "TOK"}, "liquidity": {"usd": liquidity},
            "volume": {"h24": 2e6}, "priceChange": {"h1": h1, "h6": 5, "h24": 5},
            "txns": {"h1": {"buys": 20, "sells": 10}},
            "pairCreatedAt": time.time() * 1000 - age_hours * HOUR_MS, **changes}


class EndToEnd(unittest.TestCase):
    A = "0xAbCdEf0000000000000000000000000000000001"

    def setUp(self):
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        self.api.paths, self.api.posts, self.api.attempts = [], [], 0
        self.api.broken, self.api.discord = set(), 204
        self.api.boosts = [{"chainId": "bsc", "tokenAddress": self.A}]
        self.api.batch = self.api.full = {}
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "alerted_coins.json"
        base = f"http://127.0.0.1:{self.api.server_port}"
        for patch in (mock.patch.object(bot, "API", base), mock.patch.object(bot, "STATE_FILE", self.state),
                      mock.patch.dict("os.environ", {"DISCORD_WEBHOOK": base + "/hook"}),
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
        for broken in ({"token-boosts"}, {"tokens", "token-pairs"}):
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
