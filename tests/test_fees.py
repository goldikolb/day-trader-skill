"""Fees and currency: IBKR commissions, the euro-to-dollar change, real buying power.

The worked case is the dry run of Monday 2026-12-21: SNAP, 1 share, entry 5.82, stop 5.70,
target 5.94, on a 10 EUR account with no US dollars. The gain at the target (0.12) is less
than the fees for the buy and the sell, so both trader-budget and trader-risk refuse it."""

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

size = load("trader-budget", "size")
check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")

NOW = "2026-12-21 10:06"
TODAY = "2026-12-21"
SNAP_PLAN = {"symbol": "SNAP", "side": "buy", "date": TODAY, "entry": 5.82, "stop": 5.70, "target": 5.94,
             "setup": "orb", "entry_time": "10:00 AM", "flat_by": "15:55"}
SMALL = {"budget": 10.5, "cash_buffer_pct": 10, "max_position_pct": 90, "max_order_usd": 9.5, "min_order_usd": 1,
         "max_loss_per_trade_usd": 1, "max_daily_loss_usd": 2, "max_trades_per_day": 1, "max_orders_per_day": 3,
         "min_reward_risk": 1.0, "require_stop": True, "no_entries_before": "09:45", "no_entries_after": "15:30",
         "flat_by": "15:55", "fractional": False, "broker": "ibkr", "paper": False, "account_currency": "EUR"}
EUR_ACCOUNT = {"cash": 10.71, "cash_by_currency": {"EUR": 10.0, "USD": 0.0}, "currency": "EUR",
               "fx": {"EURUSD": 1.0714, "as_of": "2026-12-21T15:01:00Z", "fx_pct": 0.03}, "positions": []}


def small(**over):
    c = dict(SMALL)
    c.update(over)
    return c


def bracket(sym, qty, entry, stop, target):
    return {"symbol": sym, "side": "buy", "qty": str(qty), "type": "market", "time_in_force": "day",
            "order_class": "bracket", "take_profit_limit_price": "%.2f" % target,
            "stop_loss_stop_price": "%.2f" % stop, "plan": {"entry": entry, "stop": stop, "target": target}}


def block_of(path):
    text = open(os.path.join(ROOT, path), encoding="utf-8").read()
    start = text.index("# ---------------------------------------------------------------- fees and currency")
    end = text.index("def _fee_num(x):")
    return text[start:end]


class Commissions(unittest.TestCase):
    def test_both_copies_of_the_fee_rules_are_the_same(self):
        self.assertEqual(block_of("trader-budget/size.py"), block_of("trader-risk/check.py"))

    def test_fixed_on_a_cheap_order_charges_one_percent_not_the_minimum(self):
        m = size.fee_model({"fees": "ibkr_pro_fixed"})
        # 0.005 a share -> min 1.00 -> capped at 1% of 5.82 = 0.0582; + 0.003 exchange + CAT, up to the cent
        self.assertEqual(size.order_fee(m, 1, 5.82, "buy"), 0.07)

    def test_fixed_on_a_normal_order_charges_the_minimum(self):
        m = size.fee_model({"fees": "ibkr_pro_fixed"})
        self.assertEqual(size.order_fee(m, 8, 364.18, "buy"), 1.03)

    def test_a_sell_adds_the_regulatory_fees(self):
        m = size.fee_model({"fees": "ibkr_pro_fixed"})
        # 1.00 + 0.30 exchange + 0.0003 CAT + 0.0206 SEC + 0.0195 FINRA TAF = 1.3404
        self.assertEqual(size.order_fee(m, 100, 10.0, "sell"), 1.35)
        self.assertEqual(size.order_fee(m, 100, 10.0, "buy"), 1.31)

    def test_tiered(self):
        m = size.fee_model({"fees": "ibkr_pro_tiered"})
        self.assertEqual(size.order_fee(m, 100, 10.0, "buy"), 0.68)

    def test_overrides_and_none(self):
        self.assertEqual(size.order_fee(size.fee_model({"fees": "none"}), 100, 10.0, "sell"), 0.0)
        m = size.fee_model({"fees": {"plan": "custom", "per_share_usd": 0, "min_per_order_usd": 2.5,
                                     "max_pct_of_value": None, "extra_per_share_usd": 0, "regulatory": False}})
        self.assertEqual(size.order_fee(m, 1, 5.0, "buy"), 2.5)

    def test_the_default_depends_on_the_broker(self):
        self.assertEqual(size.fee_model({"broker": "alpaca"})["plan"], "none")
        m = size.fee_model({"broker": "ibkr"})
        self.assertEqual((m["plan"], m["assumed"]), ("ibkr_pro_fixed", True))
        self.assertFalse(size.fee_model({"broker": "ibkr", "fees": "ibkr_pro_fixed"})["assumed"])

    def test_an_unknown_plan_is_an_error(self):
        with self.assertRaises(ValueError):
            size.fee_model({"fees": "cheap"})

    def test_currency_change_only_for_the_dollars_you_do_not_have(self):
        m = size.fee_model({"fees": "ibkr_pro_fixed", "account_currency": "EUR"})
        f = size.trip_fees(m, 1, 5.82, 5.94, usd_native=0.0)
        self.assertEqual((f["buy"], f["sell"], f["fx_usd"], f["fx"], f["total"]), (0.07, 0.07, 5.89, 0.01, 0.15))
        self.assertEqual(size.trip_fees(m, 1, 5.82, 5.94, usd_native=20.0)["fx"], 0.0)
        usd = size.fee_model({"fees": "ibkr_pro_fixed"})
        self.assertEqual(size.trip_fees(usd, 1, 5.82, 5.94)["fx"], 0.0)


class Budget(unittest.TestCase):
    def test_the_dry_run_trade_is_refused_because_fees_beat_the_gain(self):
        s = size.size_trade(SNAP_PLAN, small(), today=TODAY, usd_native=0.0)
        self.assertEqual(s["qty"], 1)
        self.assertIsNone(size.bracket_order(s))
        self.assertIn("fees: about $0.15", s["refusal"])
        self.assertIn("lose money even if the target is hit", s["refusal"])
        self.assertEqual((s["gain_at_target"], s["net_gain_at_target"]), (0.12, -0.03))
        self.assertIn("-$0.03", size.plan_report(s, None))

    def test_without_fees_it_would_have_passed(self):
        s = size.size_trade(SNAP_PLAN, small(fees="none", account_currency="USD"), today=TODAY)
        self.assertIsNotNone(size.bracket_order(s))
        self.assertNotIn("fees_round_trip", size.bracket_order(s)["plan"])

    def test_fees_count_against_the_max_loss(self):
        # 0.50 risk a share, $10 max loss: 20 shares on price alone; with about $2.14 of fees
        # for the buy and the sell at the stop, 15 (15 x 0.50 + 2.13 = 9.63)
        plan = dict(SNAP_PLAN, entry=50.0, stop=49.5, target=51.0)
        c = small(budget=5000, max_position_pct=100, max_order_usd=5000, max_loss_per_trade_usd=10,
                  account_currency="USD", fees="ibkr_pro_fixed")
        s = size.size_trade(plan, c, today=TODAY)
        self.assertEqual(s["qty"], 15)
        self.assertLessEqual(s["max_loss"], 10)
        self.assertEqual(s["bound_by"], "max loss")
        o = size.bracket_order(s)
        self.assertEqual(o["plan"]["fees_round_trip"], s["fees"]["at_target"]["total"])
        self.assertIn("plus about", o["why"])

    def test_fees_may_not_eat_more_than_half_the_gain(self):
        plan = dict(SNAP_PLAN, entry=50.0, stop=49.0, target=51.0)
        c = small(budget=5000, max_position_pct=100, max_order_usd=5000, max_loss_per_trade_usd=3,
                  account_currency="USD", fees="ibkr_pro_fixed")
        s = size.size_trade(plan, c, today=TODAY)   # 2 shares: gain 2.00, fees about 2.03
        self.assertIsNone(size.bracket_order(s))
        s = size.size_trade(plan, dict(c, max_loss_per_trade_usd=7), today=TODAY)   # 4 shares: gain 4, fees 2.03
        self.assertIn("max_fee_pct_of_gain", s["refusal"])
        s = size.size_trade(plan, dict(c, max_loss_per_trade_usd=7, max_fee_pct_of_gain=60), today=TODAY)
        self.assertIsNotNone(size.bracket_order(s))


class Risk(unittest.TestCase):
    def test_the_dry_run_order_is_blocked_by_fees(self):
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(), EUR_ACCOUNT, now=check.parse_now(NOW))
        r = res["results"][0]
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertTrue(any(x.startswith("fees: about $0.15") for x in r["reasons"]), r["reasons"])
        self.assertEqual(r["max_loss"], 0.27)
        self.assertTrue(any("no US dollars" in w for w in r["warnings"]))
        self.assertTrue(any("IBKR Pro Fixed is assumed" in w for w in res["warnings"]))

    def test_the_same_order_passes_without_fees(self):
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(fees="none", account_currency="USD"),
                          EUR_ACCOUNT, now=check.parse_now(NOW))
        self.assertEqual(res["results"][0]["verdict"], "PASS", res["results"][0]["reasons"])

    def test_the_live_ask_is_checked_too(self):
        # IBKR ask 5.84 at 10:06: risk 0.14, reward 0.10, reward:risk 0.71
        prices, times = {"SNAP": 5.84}, {"SNAP": check.parse_now(NOW)}
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(fees="none", account_currency="USD"),
                          EUR_ACCOUNT, prices, now=check.parse_now(NOW), price_times=times)
        r = res["results"][0]
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertTrue(any(x.startswith("reward:risk: 0.71") for x in r["reasons"]), r["reasons"])

    def test_fees_come_off_the_cash(self):
        c = small(budget=5000, max_position_pct=100, max_order_usd=5000, max_loss_per_trade_usd=20,
                  cash_buffer_pct=0, account_currency="USD", fees="ibkr_pro_fixed", max_trades_per_day=3,
                  max_daily_loss_usd=100)
        pf = {"cash": 1000.0, "positions": []}
        res = check.check([bracket("ABC", 20, 50.0, 49.5, 51.5)], c, pf, now=check.parse_now(NOW))
        r = res["results"][0]
        # 20 x 50 = 1000 plus the 1.06 buy fee is more than the 1000 cash
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertTrue(any(x.startswith("cash:") for x in r["reasons"]), r["reasons"])

    def test_no_portfolio_with_a_euro_account_warns(self):
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(), None, now=check.parse_now(NOW))
        self.assertTrue(any("no trader/portfolio.json" in w for w in res["warnings"]))

    def test_an_old_exchange_rate_warns(self):
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(), EUR_ACCOUNT,
                          now=check.parse_now("2026-12-23 10:06"))
        self.assertTrue(any("over a day old" in w for w in res["warnings"]))

    def test_alpaca_has_no_fee_lines(self):
        res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(broker="alpaca", paper=True,
                                                                         account_currency="USD"),
                          None, now=check.parse_now(NOW))
        r = res["results"][0]
        self.assertFalse(r["fees_round_trip"])
        self.assertFalse(any("fees" in w for w in res["warnings"]))


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ticket.main(argv)
    return code, out.getvalue(), err.getvalue()


class IbkrFiles(unittest.TestCase):
    def test_account_writes_the_dollars_you_can_spend(self):
        with tempfile.TemporaryDirectory() as d:
            pf_path = os.path.join(d, "portfolio.json")
            with open(pf_path, "w") as fh:
                json.dump({"cash": 1, "positions": [{"ticker": "KO", "shares": 1, "lots": []}]}, fh)
            code, out, err = run(["account", "--cash", "EUR=10,USD=0", "--rate", "EURUSD=1.0714",
                                  "--portfolio", pf_path, "--config", os.path.join(d, "none"), "--now", NOW])
            self.assertEqual(code, 0, err)
            pf = json.load(open(pf_path))
            self.assertEqual(pf["cash"], 10.71)          # 10 x 1.0714 x (1 - 0.03%) = 10.7108
            self.assertEqual(pf["cash_by_currency"], {"EUR": 10.0, "USD": 0.0})
            self.assertEqual(pf["currency"], "EUR")
            self.assertEqual(pf["fx"]["EURUSD"], 1.0714)
            self.assertEqual(pf["positions"][0]["ticker"], "KO")
            self.assertIn("No US dollars", out)

    def test_account_needs_a_rate_for_euros(self):
        with tempfile.TemporaryDirectory() as d:
            code, _, err = run(["account", "--cash", "EUR=10", "--portfolio", os.path.join(d, "p.json"),
                                "--config", os.path.join(d, "none"), "--now", NOW])
            self.assertEqual(code, 1)
            self.assertIn("--rate EURUSD=", err)

    def test_price_writes_the_ask_and_risk_uses_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "prices.json")
            code, out, err = run(["price", "SNAP", "--ask", "5.84", "--bid", "5.83", "--prices", p, "--now", NOW])
            self.assertEqual(code, 0, err)
            prices, times = check.load_prices(json.load(open(p)))
            self.assertEqual(prices["SNAP"], 5.84)
            res = check.check([bracket("SNAP", 1, 5.82, 5.70, 5.94)], small(fees="none", account_currency="USD"),
                              EUR_ACCOUNT, prices, now=check.parse_now(NOW), price_times=times)
            self.assertEqual(res["results"][0]["entry_ref"], 5.84)
            pdoc = json.load(open(p))
            price, t, fresh = size.fresh_price(pdoc, "SNAP", size.parse_now(NOW))
            self.assertEqual((price, fresh), (5.84, True))


if __name__ == "__main__":
    unittest.main()
