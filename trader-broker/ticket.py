#!/usr/bin/env python3
"""Order tickets and the decision log for trader-broker. Standard library only.

This tool never talks to a broker and never places anything. It does its
work around the one moment that matters, your yes:

  show      renders each proposed order as a plain-English ticket plus the
            exact JSON Claude will send: Alpaca's place_stock_order, or with
            "broker": "ibkr" the Interactive Brokers connector's
            create_order_instruction (a draft you approve inside IBKR).
            A bracket order shows its stop-loss, take-profit and the max loss
            at the stop. An order is READY only if trader-risk passed THIS
            exact order today (matched by fingerprint) and nobody has decided
            on it yet.
  approve   records your explicit yes for ONE order, with your reply word for
            word. It refuses "yes to all", "sure", "ok", a yes that names a
            different stock or amount, and any order that is not READY.
  decline   records a no.
  result    records what happened after the Allow once / Deny card:
            placed (with the broker's order id), denied, or failed.
  fill      records a fill in trader/portfolio.json (cash and shares).
  flatten   builds a sell ticket that closes a symbol's open position by
            flat_by. It still goes through trader-risk and your yes.
  account   writes your real cash from IBKR (get_account_balances) and the
            exchange rate into trader/portfolio.json: "cash" becomes what you
            can really spend in US dollars, after the currency-change fee.
  price     writes a live IBKR quote (get_price_snapshot) into
            trader/prices.json, the ask for a buy, so trader-budget and
            trader-risk measure the risk from the price you would really pay.
  log       prints today's decisions.

    python3 ticket.py show                    # every order, READY or not
    python3 ticket.py show --index 1 --json   # one ticket as JSON
    python3 ticket.py approve --index 1 --reply "yes"
    python3 ticket.py result --index 1 --status placed --broker-id 61e6...
    python3 ticket.py fill --symbol TSLA --side buy --qty 8 --price 364.20
    python3 ticket.py flatten --symbol TSLA --qty 8
    python3 ticket.py log
    python3 ticket.py account --cash EUR=10 --cash USD=0 --rate EURUSD=1.0714
    python3 ticket.py price SNAP --ask 5.84 --bid 5.83 --last 5.83

Everything is written to trader/state/broker.json (append only). Dates are
New York dates; --now "2026-10-19 10:15" pins the clock.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sys

ALPACA_FIELDS = ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                 "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                 "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                 "stop_loss_limit_price", "advanced_instructions")
STRING_FIELDS = ("qty", "notional", "limit_price", "stop_price", "trail_price", "trail_percent",
                 "take_profit_limit_price", "stop_loss_stop_price", "stop_loss_limit_price")
TIF_WORDS = {"day": "good for today", "gtc": "good until canceled", "opg": "at the open",
             "cls": "at the close", "ioc": "immediate or cancel", "fok": "fill or kill"}
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
IBKR_TOOL = "create_order_instruction"
IBKR_TYPES = {"market": "MARKET", "limit": "LIMIT"}
IBKR_TIFS = {"day": "DAY", "gtc": "GTC", "opg": "OPG"}
CONID_PLACEHOLDER = "<contract id of %s: search_contracts, exact symbol, US primary listing>"
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}


class TicketError(Exception):
    pass


# ---------------------------------------------------------------- time (New York, no tz files)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))   # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))    # 2:00 EDT
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as New York time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise TicketError("--now wants a time like \"2026-10-19 10:15\" (New York) or ...Z (UTC)")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ny_iso(now_utc):
    """naive UTC -> "2026-10-19T10:15:00-04:00" (New York wall clock with its offset)."""
    off = eastern_offset(now_utc)
    return "%s%+03d:00" % (to_eastern(now_utc).replace(microsecond=0).isoformat(), off)


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def rec_day(rec):
    """The trading day a decision belongs to: its "date" (the day it was made under), else the day of "at"."""
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


# ---------------------------------------------------------------- the order

def fingerprint(order):
    """Same function as trader-risk/check.py: identifies the exact order."""
    core = {k: order[k] for k in ALPACA_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tool_input(order):
    """The exact arguments for place_stock_order: Alpaca's parameter names,
    numbers as strings (its signature types qty, notional and prices as str).
    "why" and "plan" are ours and are never sent."""
    out = {}
    for k in ALPACA_FIELDS:
        if k in order and order[k] is not None:
            out[k] = _str_num(order[k]) if k in STRING_FIELDS else order[k]
    return out


def broker_of(cfg):
    return str((cfg or {}).get("broker", "alpaca")).strip().lower()


def is_paper(cfg):
    """Alpaca: paper unless "paper": false. IBKR: the connector cannot be held
    to a paper account, so it counts as LIVE unless the user wrote "paper": true."""
    cfg = cfg or {}
    if broker_of(cfg) == "ibkr":
        return cfg.get("paper") is True
    return bool(cfg.get("paper", True))


def tool_name(cfg):
    return IBKR_TOOL if broker_of(cfg) == "ibkr" else "place_stock_order"


def ibkr_problems(order):
    """What the IBKR connector cannot send for this order. It drafts STK orders:
    BUY/SELL, MARKET or LIMIT, DAY/GTC/OPG, a whole number of shares."""
    out = []
    typ = str(order.get("type", "market")).lower()
    tif = str(order.get("time_in_force", "day")).lower()
    if order.get("notional") is not None:
        out.append("a dollar (notional) amount; IBKR needs a number of shares")
    q = _f(order.get("qty"))
    if order.get("notional") is None and (q is None or q <= 0 or abs(q - round(q)) > 1e-9):
        out.append("qty %r; use whole shares" % order.get("qty"))
    if typ not in IBKR_TYPES:
        out.append("order type %r; the connector drafts market or limit only" % typ)
    if tif not in IBKR_TIFS:
        out.append("time_in_force %r; use day, gtc or opg" % tif)
    if order.get("extended_hours"):
        out.append("extended_hours; not offered by the connector")
    for k in ("stop_price", "trail_price", "trail_percent", "advanced_instructions"):
        if order.get(k) is not None:
            out.append("%s; not offered by the connector" % k)
    return out


def ibkr_input(order, conid=None):
    """The arguments for the IBKR connector's create_order_instruction. The
    stop-loss and take-profit legs are NOT in it: the connector has no bracket
    orders, so the user sets the stop in IBKR (see the ticket)."""
    sym = str(order.get("symbol", "")).upper()
    out = {"contract_id_ex": str(conid) if conid else CONID_PLACEHOLDER % sym,
           "side": str(order.get("side", "")).upper()}
    q = _f(order.get("qty"))
    if q is not None:
        out["quantity"] = int(q) if q == int(q) else q
    out["order_type"] = IBKR_TYPES.get(str(order.get("type", "market")).lower(), str(order.get("type")).upper())
    if out["order_type"] == "LIMIT" and _f(order.get("limit_price")) is not None:
        out["limit_price"] = _f(order["limit_price"])
    out["time_in_force"] = IBKR_TIFS.get(str(order.get("time_in_force", "day")).lower(),
                                         str(order.get("time_in_force")).upper())
    return out


def call_input(order, cfg, conid=None):
    return ibkr_input(order, conid) if broker_of(cfg) == "ibkr" else tool_input(order)


def ibkr_stop_lines(order):
    """What the user does by hand with IBKR, because the connector has no brackets."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    target = _f(order.get("take_profit_limit_price")) or _f((order.get("plan") or {}).get("target"))
    if str(order.get("side", "")).lower() != "buy" or not stop:
        return []
    q = _str_num(order.get("qty"))
    lines = ["IMPORTANT: the IBKR connector cannot send the stop-loss%s. Only the buy goes to IBKR."
             % (" or the take-profit" if target else ""),
             "Right after the buy fills, put in the stop yourself in the IBKR app:",
             "  SELL %s %s, stop %s, good for today." % (q, order.get("symbol"), _p(stop))]
    if target:
        lines.append("  Take-profit (optional, then link both as OCA in IBKR): SELL %s %s, limit %s."
                     % (q, order.get("symbol"), _p(target)))
    lines.append("Until that stop is in, nothing protects you below %s except watching (trader-alerts)." % _p(stop))
    return lines


def _money(v):
    f = float(v)
    if f < -0.005:
        return "-" + _money(-f)
    s = "{:,.2f}".format(f)
    return "$" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def is_bracket(order):
    oc = str(order.get("order_class") or "").lower()
    legs = order.get("take_profit_limit_price") is not None or order.get("stop_loss_stop_price") is not None
    return oc == "bracket" or (not oc and legs)


def max_loss(order):
    """(dollars, stop) lost if the stop fills exactly at the stop, or (None, stop)."""
    stop = _f(order.get("stop_loss_stop_price")) or _f((order.get("plan") or {}).get("stop"))
    q = _f(order.get("qty"))
    if not stop or not q:
        return None, stop
    plan = order.get("plan") or {}
    if str(order.get("type", "market")) == "limit" and _f(order.get("limit_price")):
        entry = _f(order["limit_price"])
    elif _f(plan.get("max_loss")) is not None:
        return round(_f(plan["max_loss"]), 2), stop
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        return None, stop
    risk = abs(entry - stop)
    return round(q * int(round(risk * 100)) / 100.0, 2), stop


def plain_parts(order):
    """The ticket in plain words, one part per line."""
    side = str(order.get("side", "")).upper()
    sym = order.get("symbol", "?")
    typ = str(order.get("type", "market"))
    tif = TIF_WORDS.get(str(order.get("time_in_force", "day")), order.get("time_in_force"))
    if is_bracket(order):
        how = "limit %s" % _p(order["limit_price"]) if typ == "limit" and order.get("limit_price") else typ
        parts = ["%s %s %s, %s, %s" % (side, _str_num(order.get("qty")), sym, how, tif)]
        if order.get("stop_loss_stop_price") is not None:
            leg = "stop-loss %s" % _p(order["stop_loss_stop_price"])
            if order.get("stop_loss_limit_price") is not None:
                leg += " (limit %s)" % _p(order["stop_loss_limit_price"])
            parts.append(leg)
        if order.get("take_profit_limit_price") is not None:
            parts.append("take-profit %s" % _p(order["take_profit_limit_price"]))
        loss, stop = max_loss(order)
        if loss is not None:
            plan = order.get("plan") or {}
            fees = _f(plan.get("fees_round_trip"))
            parts.append("max loss about %s%s if the stop fills at %s (it can fill worse in a fast market)"
                         % (_money(loss), " with fees" if fees else "", _p(stop)))
            if fees and _f(plan.get("net_gain_at_target")) is not None:
                parts.append("fees about %s for the round trip: at the take-profit you keep about %s"
                             % (_money(fees), _money(plan["net_gain_at_target"])))
        return parts
    if order.get("notional") is not None:
        what = "%s of %s" % (_money(order["notional"]), sym)
    else:
        q = _str_num(order.get("qty"))
        what = "%s share%s of %s" % (q, "" if q == "1" else "s", sym)
    if typ == "limit":
        how = "limit order at %s" % _money(order.get("limit_price"))
    elif typ == "stop":
        how = "stop order at %s" % _money(order.get("stop_price"))
    elif typ == "stop_limit":
        how = "stop %s, limit %s" % (_money(order.get("stop_price")), _money(order.get("limit_price")))
    else:
        how = "%s order" % typ.replace("_", " ")
    return ["%s %s, %s, %s" % (side, what, how, tif)]


def plain(order):
    """BUY $1,250 of AAPL, market order, good for today
    BUY 8 TSLA, market, good for today / stop-loss 358.32 / take-profit 370.04 / max loss about $46.88 ..."""
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("notional", "qty", "limit_price", "stop_loss_stop_price", "take_profit_limit_price",
              "stop_loss_limit_price"):
        if order.get(k) is not None:
            v = _f(order[k])
            if v is not None:
                nums.append(v)
    loss, _ = max_loss(order)
    if loss is not None:
        nums.append(loss)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = str(order.get("symbol", "")).upper()
    tokens = set(re.findall(r"[A-Z][A-Z.\-]{0,6}", raw.upper()))
    others = {s.upper() for s in batch_symbols} - {sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (
                ", ".join(_str_num(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


# ---------------------------------------------------------------- state

def load_state(path):
    return read_json(path, "broker state", required=False) or {"orders": []}


def latest(state, fp, today):
    """The latest decision recorded today for this fingerprint, or None."""
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today):
    if not risk:
        return None, "trader-risk has not checked these orders (run check.py)"
    if risk.get("date") != today:
        return None, "the risk check is from %s, not today; run check.py again" % risk.get("date")
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            return r, None
    return None, "this exact order was not in the last risk check (it changed or is new); run check.py again"


def status_of(order, risk, state, today):
    """(ready, label, risk_result)"""
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED by trader-risk: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        if st == "approved":
            return False, "APPROVED by you at %s, waiting for the order call to the broker" % rec.get("at"), rv
        return False, "DONE: %s at %s" % (st, rec.get("at")), rv
    return True, "READY: trader-risk PASS, waiting for your yes", rv


def kind_of(order, rv):
    """entry or exit, as trader-risk saw it (older checks: a buy is an entry)."""
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if str(order.get("side", "")).lower() == "buy" else "exit"


# ---------------------------------------------------------------- rendering

def render(order, idx, total, cfg, risk, state, today, conid=None):
    ready, label, rv = status_of(order, risk, state, today)
    broker = broker_of(cfg)
    acct = "PAPER account" if is_paper(cfg) else "LIVE ACCOUNT, REAL MONEY"
    lines = ["ORDER %d of %d, %s, %s" % (idx, total, acct, "Interactive Brokers" if broker == "ibkr" else "Alpaca")]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    if broker == "ibkr":
        if is_paper(cfg):
            lines.append("  note: your config says paper; the IBKR connector cannot be limited to paper.")
            lines.append("  Check in IBKR which account you are signed in to.")
        bad = ibkr_problems(order)
        if bad:
            lines.append("  CANNOT go to IBKR as it is: " + "; ".join(bad) + ".")
            ready = False
        lines.append("  Claude drafts this with the Interactive Brokers connector. IBKR sends it to your")
        lines.append("  IBKR account, and it only goes to the market after you approve it there.")
        lines.append("  Claude will call %s with exactly:" % IBKR_TOOL)
        for l in json.dumps(ibkr_input(order, conid), indent=2).splitlines():
            lines.append("    " + l)
        for l in ibkr_stop_lines(order):
            lines.append("  " + l)
    else:
        lines.append("  Claude will call place_stock_order with exactly:")
        for l in json.dumps(tool_input(order), indent=2).splitlines():
            lines.append("    " + l)
        if is_bracket(order):
            lines.append("  Alpaca places the entry, then the stop-loss and the take-profit as two orders")
            lines.append("  that cancel each other: when one fills, the other is canceled.")
    if ready:
        lines.append("  Reply \"yes\" to place this one order, or \"no\" to skip it.")
        if broker == "ibkr":
            lines.append("  Then IBKR asks again: open the link Claude gives you, check it, and press")
            lines.append("  Submit there. Nothing reaches the market before that.")
        else:
            lines.append("  Claude's own card then asks again: Allow once places it, Deny stops it.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today, conid=None):
    ready, label, rv = status_of(order, risk, state, today)
    loss, stop = max_loss(order)
    out = {"index": idx, "ready": ready, "status": label, "plain": plain(order),
           "fingerprint": fingerprint(order), "paper": is_paper(cfg),
           "broker": broker_of(cfg), "tool": tool_name(cfg),
           "tool_input": call_input(order, cfg, conid), "why": order.get("why", ""),
           "bracket": is_bracket(order), "max_loss": loss, "stop": stop}
    if broker_of(cfg) == "ibkr":
        bad = ibkr_problems(order)
        if bad:
            out["ready"] = False
            out["status"] = "CANNOT go to IBKR as it is: " + "; ".join(bad)
        out["manual_stop"] = ibkr_stop_lines(order)
    return out


# ---------------------------------------------------------------- fills -> portfolio

def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date):
    """Record a filled order in trader/portfolio.json: cash and shares, with a
    cost-basis lot per buy (oldest lots are relieved first on a sell)."""
    pf = read_json(portfolio_path, "portfolio", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("no %s yet and no budget in the config to start it from" % portfolio_path)
        pf = {"cash": float(budget), "positions": []}
    symbol = symbol.upper()
    qty, price = float(qty), float(price)
    if qty <= 0 or price <= 0:
        raise TicketError("a fill needs a positive qty and price")
    cost = round(qty * price, 2)
    pos = None
    for p in pf.setdefault("positions", []):
        if str(p.get("ticker", "")).upper() == symbol:
            pos = p
    if side == "buy":
        if pos is None:
            pos = {"ticker": symbol, "shares": 0.0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date, "shares": qty, "cost": cost})
        pos["shares"] = round(float(pos.get("shares", 0)) + qty, 6)
        pf["cash"] = round(float(pf.get("cash", 0)) - cost, 2)
    else:
        if pos is None or float(pos.get("shares", 0)) + 1e-9 < qty:
            raise TicketError("cannot record selling %s %s: the portfolio holds %s"
                              % (_str_num(qty), symbol, pos.get("shares", 0) if pos else 0))
        left = qty
        for lot in sorted(pos.get("lots", []), key=lambda l: l.get("date", "")):
            if left <= 1e-9:
                break
            take = min(left, float(lot["shares"]))
            per = float(lot["cost"]) / float(lot["shares"]) if float(lot["shares"]) else 0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = round(float(lot["shares"]) - take, 6)
            left -= take
        pos["lots"] = [l for l in pos.get("lots", []) if float(l["shares"]) > 1e-9]
        pos["shares"] = round(float(pos["shares"]) - qty, 6)
        if pos["shares"] <= 1e-9:
            pf["positions"].remove(pos)
        pf["cash"] = round(float(pf.get("cash", 0)) + cost, 2)
    write_json(portfolio_path, pf)
    return pf


def log_fill(state_path, now, today, symbol, side, qty, price):
    """A fill in the log, so trader-risk can count day trades (a buy and a sell the same day)."""
    state = load_state(state_path)
    state.setdefault("orders", []).append({
        "at": ny_iso(now), "date": today, "status": "filled", "symbol": symbol.upper(), "side": side,
        "qty": _str_num(float(qty)), "price": float(price),
        "plain": "%s %s %s at %s" % (side.upper(), _str_num(float(qty)), symbol.upper(), _p(price))})
    write_json(state_path, state)


# ---------------------------------------------------------------- IBKR balances and quotes -> files

def _utc_stamp(now_utc):
    return now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _pairs(items, what):
    """["EUR=10", "USD=0,GBP=1"] -> {"EUR": 10.0, "USD": 0.0, "GBP": 1.0}."""
    out = {}
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip()
            if not part:
                continue
            k, sep, v = part.partition("=")
            k = re.sub(r"[^A-Za-z]", "", k).upper()
            try:
                out[k] = float(v)
            except ValueError:
                raise TicketError("%s wants NAME=NUMBER, like EUR=10, got %r" % (what, part))
            if not sep or not k:
                raise TicketError("%s wants NAME=NUMBER, like EUR=10, got %r" % (what, part))
    return out


def fx_pct_of(cfg):
    fees = (cfg or {}).get("fees")
    if isinstance(fees, dict) and fees.get("fx_pct") is not None:
        return float(fees["fx_pct"])
    return 0.03      # IBKR AutoFX: about 0.03% on the rate (interactivebrokers.com, read 2026-12-21)


def write_account(portfolio_path, cfg, cash, rates, now_utc):
    """Cash per currency + exchange rates -> trader/portfolio.json. Positions are kept.

    "cash" is the US dollars you can spend: the USD you hold plus every other currency
    changed at its rate, minus the currency-change fee. Rounded down to the cent."""
    if not cash:
        raise TicketError("give your cash per currency, like --cash EUR=10 --cash USD=0")
    fx_pct = fx_pct_of(cfg)
    usd = cash.get("USD", 0.0)
    total, used = usd, {}
    for cur, amt in sorted(cash.items()):
        if cur == "USD" or abs(amt) < 1e-9:
            continue
        rate = rates.get(cur + "USD")
        if rate is None and rates.get("USD" + cur):
            rate = 1.0 / rates["USD" + cur]
        if not rate or rate <= 0:
            raise TicketError("no exchange rate for %s: pass --rate %sUSD=... (US dollars for one %s, from "
                              "get_price_snapshot on %s.USD)" % (cur, cur, cur, cur))
        used[cur + "USD"] = rate
        total += amt * rate * (1 - fx_pct / 100.0)
    spend = math.floor(round(total * 100, 6)) / 100.0
    pf = read_json(portfolio_path, "portfolio", required=False) or {}
    pf["cash"] = spend
    pf["cash_by_currency"] = {k: round(v, 2) for k, v in sorted(cash.items())}
    pf["currency"] = str(cfg.get("account_currency") or
                         next((k for k in sorted(cash) if k != "USD"), "USD")).upper()
    pf["fx"] = dict(used, as_of=_utc_stamp(now_utc), fx_pct=fx_pct)
    pf["source"] = "IBKR get_account_balances, written by ticket.py account"
    pf.setdefault("positions", [])
    write_json(portfolio_path, pf)
    return pf


def write_quote(prices_path, symbol, bid, ask, last, now_utc):
    """A live IBKR quote -> trader/prices.json. The price used is the ask (what a buy pays),
    else the last trade. Other symbols in the file are kept."""
    sym = symbol.strip().upper()
    vals = {"bid": bid, "ask": ask, "last": last}
    for k, v in vals.items():
        if v is not None and v <= 0:
            raise TicketError("--%s must be a positive price" % k)
    price, used = (ask, "ask") if ask else (last, "last")
    if not price:
        raise TicketError("give at least --ask (or --last) from get_price_snapshot")
    doc = read_json(prices_path, "prices", required=False) or {}
    stamp = _utc_stamp(now_utc)
    doc.setdefault("prices", {})[sym] = price
    doc.setdefault("detail", {})[sym] = {"bid": bid, "ask": ask, "last": last, "time": stamp, "fetched": stamp,
                                         "source": "ibkr get_price_snapshot (%s)" % used}
    doc["as_of"] = stamp
    doc["source"] = doc.get("source") or "ibkr"
    write_json(prices_path, doc)
    return price, used


# ---------------------------------------------------------------- commands

def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_eastern(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today wants a date like 2026-10-19")
    return now, today


def _load(a):
    doc = read_json(a.orders, "orders file (run trader-budget, or ticket.py flatten, first)")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("no orders in %s" % a.orders)
    cfg = read_json(a.config, "config", required=False) or {}
    risk = read_json(a.risk, "risk check", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    return orders, cfg, risk, state, today, now


def _pick(orders, index):
    if index is None:
        raise TicketError("say which order: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("there is no order %d (there are %d)" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today, a.conid) for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today, a.conid)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\nOne order at a time: a yes covers one ticket, never the batch. Education and tooling, "
          "not financial advice.")
    return 0 if any_ready else 1


def cmd_approve(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today)
    if not ready:
        raise TicketError("order %d is not ready: %s" % (a.index, label))
    if broker_of(cfg) == "ibkr" and ibkr_problems(order):
        raise TicketError("order %d cannot go to IBKR as it is: %s" % (a.index, "; ".join(ibkr_problems(order))))
    ok, why = parse_yes(a.reply, order, [o.get("symbol", "") for o in orders])
    if not ok:
        print("Not recorded: %s. Ask the user again with the ticket for order %d." % (why, a.index))
        return 1
    loss, stop = max_loss(order)
    rec = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "qty": order.get("qty"), "kind": kind_of(order, rv), "max_loss": loss, "stop": stop,
           "plain": plain(order), "status": "approved", "reply": a.reply,
           "paper": is_paper(cfg), "broker": broker_of(cfg)}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
    if broker_of(cfg) == "ibkr":
        print("Now call %s (Interactive Brokers connector) with exactly:" % IBKR_TOOL)
        print(json.dumps(ibkr_input(order, a.conid), indent=2))
        if not a.conid:
            print("Fill in contract_id_ex first: search_contracts %s, the row whose symbol is exactly %s "
                  "(US primary listing), its underlying_contract_id as a string."
                  % (order.get("symbol"), str(order.get("symbol", "")).upper()))
        print("Give the user the link it returns: the order only goes to the market after they press Submit")
        print("in IBKR. Then: ticket.py result --index %d --status placed --broker-id <instruction id>" % a.index)
        print("(or --status failed --note ...). Record the fill later from get_account_trades.")
        for l in ibkr_stop_lines(order):
            print(l)
    else:
        print("Now call place_stock_order with exactly:")
        print(json.dumps(tool_input(order), indent=2))
        print("Claude's card shows Allow once / Deny. Then: ticket.py result --index %d --status "
              "placed|denied|failed" % a.index)
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    rec = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "symbol": str(order.get("symbol", "")).upper(), "side": order.get("side"),
           "plain": plain(order), "status": "declined", "reply": a.reply or "no"}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded: you said no to order %d (%s). Nothing was sent." % (a.index, plain(order)))
    return 0


def cmd_result(a):
    orders, cfg, risk, state, today, now = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    if not rec or rec.get("status") != "approved":
        raise TicketError("order %d has no yes recorded today; a result can only follow an approval" % a.index)
    new = {"at": ny_iso(now), "date": today, "index": a.index, "fingerprint": fp, "symbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status}
    for k in ("qty", "kind", "max_loss", "stop"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    if a.note:
        new["note"] = a.note
    state["orders"].append(new)
    write_json(a.state, state)
    print("Recorded order %d as %s." % (a.index, a.status))
    if a.status == "placed" and a.filled_qty and a.filled_price:
        apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today)
        log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price)
        print("Added the fill to %s." % a.portfolio)
    elif a.status == "placed":
        print("When it fills, record it: ticket.py fill --symbol %s --side %s --qty Q --price P"
              % (rec["symbol"], rec["side"]))
        if rec.get("kind") == "entry" and is_bracket(order):
            print("When the stop-loss or the take-profit fills later, record that sell the same way.")
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_eastern(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date wants a date like 2026-10-19")
    pf = apply_fill(a.portfolio, cfg, a.symbol, a.side, a.qty, a.price, date)
    log_fill(a.state, now, date, a.symbol, a.side, a.qty, a.price)
    print("Recorded %s %s %s at %s on %s in %s. Cash now %s." % (a.side, a.qty, a.symbol.upper(),
                                                                _money(a.price), date, a.portfolio,
                                                                _money(pf["cash"])))
    if "cash_by_currency" in pf:
        print("Your currency balances in %s are now out of date: write them again from IBKR "
              "(get_account_balances, then ticket.py account)." % a.portfolio)
    return 0


def cmd_account(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    pf = write_account(a.portfolio, cfg, _pairs(a.cash, "--cash"), _pairs(a.rate, "--rate"), now)
    parts = ["%s %s" % (_p(v), k) for k, v in pf["cash_by_currency"].items()]
    rates = ["%s %s" % (k, v) for k, v in pf["fx"].items() if k not in ("as_of", "fx_pct")]
    print("Wrote %s: cash %s%s." % (a.portfolio, ", ".join(parts), (" at " + ", ".join(rates)) if rates else ""))
    print("You can spend about %s in US dollars (after about %s%% for changing currency)."
          % (_money(pf["cash"]), ("%.4f" % pf["fx"]["fx_pct"]).rstrip("0").rstrip(".")))
    if pf["cash_by_currency"].get("USD", 0) <= 0 and pf["currency"] != "USD":
        print("No US dollars in the account: IBKR changes %s into dollars at each buy (AutoFX in a cash "
              "account). In a margin account it can lend you the dollars instead, with interest."
              % pf["currency"])
    return 0


def cmd_price(a):
    now = parse_now(a.now)
    price, used = write_quote(a.prices, a.symbol, a.bid, a.ask, a.last, now)
    print("Wrote %s %s (%s, IBKR) to %s at %s New York. trader-budget and trader-risk use it for 15 minutes."
          % (a.symbol.upper(), _p(price), used, a.prices, to_eastern(now).strftime("%H:%M")))
    if used == "last":
        print("No ask given: a buy usually pays the ask, which is a bit higher than the last trade.")
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "config", required=False) or {}
    sym = a.symbol.strip().upper()
    now, today = _clock(a)
    source = "the broker, get_open_position"
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0:
            raise TicketError("--qty wants the number of shares you hold, like --qty 8")
    else:
        pf = read_json(a.portfolio, "portfolio", required=False) or {}
        qty = sum(_f(p.get("shares", p.get("qty"))) or 0 for p in pf.get("positions", [])
                  if str(p.get("ticker") or p.get("symbol") or "").upper() == sym)
        source = a.portfolio
        if qty <= 1e-9:
            raise TicketError("nothing to flatten: no %s shares in %s. Check the broker (get_open_position "
                              "%s) and pass --qty if you do hold some" % (sym, a.portfolio, sym))
    plan = read_json(a.plan, "plan", required=False) or {}
    flat_by = (plan.get("flat_by") if str(plan.get("symbol", "")).upper() == sym else None) \
        or cfg.get("flat_by") or "15:55"
    order = {"symbol": sym, "side": "sell", "qty": _str_num(qty), "type": "market", "time_in_force": "day",
             "why": "flat by %s New York: closes the %s day trade before the close (qty from %s)"
             % (flat_by, sym, source)}
    old = read_json(a.orders, "orders", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {"created_by": "trader-broker", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "proposed",
           "paper": is_paper(cfg),
           "note": "Flatten ticket. Nothing is placed until trader-risk passes it and you say yes in the chat.",
           "source": "ticket.py flatten %s on %s" % (sym, today), "orders": [order]}
    write_json(a.orders, doc)
    print("Flatten %s: %s (flat by %s New York)." % (sym, plain(order), flat_by))
    print("Wrote it to %s%s." % (a.orders, (" (it replaced %d earlier proposal%s)"
                                             % (replaced, "" if replaced == 1 else "s")) if replaced else ""))
    if a.qty is None:
        print("The qty comes from %s. Check it against get_open_position %s before you say yes." % (source, sym))
    print("Next:")
    print("  1. trader-risk: check.py. A sell that only closes what you hold is never blocked by the daily")
    print("     limits or the entry window.")
    print("  2. ticket.py show, then the user's yes for this one order.")
    if broker_of(cfg) == "ibkr":
        print("  3. IBKR: get_account_orders shows any stop or take-profit you put in by hand. Cancel those in")
        print("     the IBKR app first (the connector cannot cancel live orders), then create_order_instruction")
        print("     with the ticket and Submit it in IBKR.")
    else:
        print("  3. If the bracket's stop-loss and take-profit are still open, Alpaca holds these shares for them")
        print("     and rejects a new sell. Cancel them first: get_orders (status open, nested true), then")
        print("     cancel_order_by_id for each open leg (Needs approval). Then place_stock_order with the ticket.")
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("No decisions recorded%s." % ("" if a.all else " today"))
        return 1
    for r in rows:
        extra = (" id " + r["broker_order_id"]) if r.get("broker_order_id") else ""
        reply = (' reply "%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" max loss %s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] == "placed" else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        print("%s  %s %-9s %s%s%s%s" % (r.get("at"), idx, r.get("status"), r.get("plain"), reply, loss, extra))
    placed = sum(1 for r in rows if r.get("status") == "placed")
    print("%d placed%s." % (placed, "" if a.all else " today"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Order tickets and your yes (trader-broker). Never places orders.")
    sub = ap.add_subparsers(dest="cmd")

    def clock(p):
        p.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-10-19 10:15\"")
        p.add_argument("--today", help="YYYY-MM-DD (default: today in New York)")

    def common(p):
        p.add_argument("--orders", default="trader/orders.json")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--risk", default="trader/state/risk.json")
        p.add_argument("--state", default="trader/state/broker.json")
        clock(p)

    p = sub.add_parser("show", help="render the tickets")
    common(p)
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p.add_argument("--conid", help="IBKR contract id from search_contracts (broker ibkr)")
    p = sub.add_parser("approve", help="record the user's explicit yes for one order")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="the user's reply, word for word")
    p.add_argument("--conid", help="IBKR contract id from search_contracts (broker ibkr)")
    p = sub.add_parser("decline", help="record a no")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply")
    p = sub.add_parser("result", help="record what happened after the Allow once / Deny card")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("fill", help="record a fill in trader/portfolio.json")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="YYYY-MM-DD (default: today in New York)")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p = sub.add_parser("flatten", help="a sell ticket that closes a symbol's position by flat_by")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="shares you hold, from get_open_position (default: trader/portfolio.json)")
    p.add_argument("--orders", default="trader/orders.json", help="where the ticket is written")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    clock(p)
    p = sub.add_parser("account", help="write your IBKR cash and exchange rate to trader/portfolio.json")
    p.add_argument("--cash", action="append", required=True, metavar="CUR=AMOUNT",
                   help="cash per currency from get_account_balances, e.g. EUR=10 (repeat, or EUR=10,USD=0)")
    p.add_argument("--rate", action="append", metavar="PAIR=RATE",
                   help="US dollars for one unit, e.g. EURUSD=1.0714 (get_price_snapshot on EUR.USD)")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--now")
    p = sub.add_parser("price", help="write a live IBKR quote to trader/prices.json")
    p.add_argument("symbol")
    p.add_argument("--ask", type=float)
    p.add_argument("--bid", type=float)
    p.add_argument("--last", type=float)
    p.add_argument("--prices", default="trader/prices.json")
    p.add_argument("--now")
    p = sub.add_parser("log", help="today's decisions")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
                "fill": cmd_fill, "flatten": cmd_flatten, "log": cmd_log,
                "account": cmd_account, "price": cmd_price}[a.cmd](a)
    except TicketError as e:
        print("ticket.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
