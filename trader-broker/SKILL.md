---
name: trader-broker
description: >-
  Order Executor. Sends approved orders to your broker, paper trading by
  default, never without your yes. Shows each order as a plain ticket (a
  bracket shows its stop-loss, take-profit and the max loss at the stop)
  plus the exact JSON for Alpaca's place_stock_order or the Interactive
  Brokers connector's create_order_instruction, records your yes word for
  word, then Claude's own Allow once / Deny card (Alpaca) or IBKR's own
  Submit button (Interactive Brokers) asks again. Builds the
  sell ticket that closes a day trade by your flat-by time, records fills,
  and logs each trade's max loss so trader-risk can hold the daily limit.
  Covers setting up Alpaca's official MCP server in Claude Desktop (paper by
  default, keys in env vars, never in chat), the Interactive Brokers
  connector, and setting order tools to "Needs approval". Use when the user
  says "place the order", "buy it", "execute", "send it to my broker",
  "close my position", "flatten", "get me out", "connect Alpaca", "connect
  IBKR", "Interactive Brokers", "set up paper trading", or after
  /trader-risk passes.
argument-hint: "[order number]"
---

# trader-broker

The Order Executor is the only skill in this pack that can lead to a real
order, so it is the strictest. An order reaches the market only after three
separate gates, every time, for every order:

1. **trader-risk passed this exact order today** (matched by fingerprint).
2. **The user typed an explicit yes for this one order** in the chat.
3. **The user confirmed it a second time outside the chat.** Alpaca: Allow
   once on Claude's own permission card (the order tool is set to "Needs
   approval"). Interactive Brokers: Submit on the instruction inside IBKR,
   because the connector only drafts it.

Two yeses from the user, one PASS from the rules. No yes, no order.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/ticket.py" show                     # every ticket, READY or not
python3 "${CLAUDE_SKILL_DIR}/ticket.py" approve --index 1 --reply "yes"
python3 "${CLAUDE_SKILL_DIR}/ticket.py" approve --index 1 --reply "yes" --conid 76792991   # IBKR
python3 "${CLAUDE_SKILL_DIR}/ticket.py" result --index 1 --status placed --broker-id ID --filled-qty 8 --filled-price 364.20
python3 "${CLAUDE_SKILL_DIR}/ticket.py" fill --symbol TSLA --side sell --qty 8 --price 370.04
python3 "${CLAUDE_SKILL_DIR}/ticket.py" flatten --symbol TSLA --qty 8
python3 "${CLAUDE_SKILL_DIR}/ticket.py" log
```

`ticket.py` never talks to a broker. It renders tickets, checks that a reply
is a real yes for that order, builds the flatten ticket, and keeps the log in
`trader/state/broker.json`. `--now "2026-10-19 10:15"` pins the clock (New York time).

## What it reads and writes

| file | what |
| --- | --- |
| `trader/orders.json` | the proposed orders (trader-budget writes it; `flatten` replaces it) |
| `trader/state/risk.json` | trader-risk's verdicts; only a PASS from today is READY |
| `trader/state/broker.json` | every yes, no, placed, failed and filled, with each entry's max loss |
| `trader/portfolio.json` | cash and shares, updated by `fill` and by `result --filled-qty` |
| `trader/plan.json` | the flat-by time for `flatten` |

## Setup A: Alpaca (official MCP server, Claude Desktop)

Alpaca's own server is github.com/alpacahq/alpaca-mcp-server (MIT). It runs on
the user's computer inside Claude Desktop. It is not in Claude's connector
directory. It trades on a **paper** account unless told otherwise. Checked
against its source on 2026-10-20 (version 2.4.0).

1. The user makes an Alpaca account and creates **paper trading** API keys in
   the Alpaca dashboard. Paper keys are separate from live keys.
2. The user installs `uv` (it provides `uvx`), from docs.astral.sh/uv.
3. In Claude Desktop: Settings > Developer > Edit Config. That opens
   `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`,
   Windows: `%APPDATA%\Claude\`). The user adds this block (also in
   `claude_desktop_config.example.json` here) and types their own keys into the file:

```json
{
  "mcpServers": {
    "alpaca": {
      "command": "uvx",
      "args": ["alpaca-mcp-server"],
      "env": {
        "ALPACA_API_KEY": "paste your paper key here, in this file only",
        "ALPACA_SECRET_KEY": "paste your paper secret here, in this file only",
        "ALPACA_PAPER_TRADE": "true",
        "ALPACA_TOOLSETS": "account,trading,stock-data"
      }
    }
  }
}
```

   The `env` block hands the keys to the server as environment variables.
   **Keys never go in the chat.** Never ask for them, never read this file
   back into the conversation, and if the user pastes a key anyway, tell them
   to delete that message and make new keys in the Alpaca dashboard.
   `ALPACA_PAPER_TRADE` is already true by default; writing it makes it
   visible. `ALPACA_TOOLSETS` is optional and hides the tools they do not need.
4. Restart Claude Desktop.
5. **Set the tool permissions.** Customize > Connectors (Settings > Connectors
   in older versions), open alpaca, and for each tool pick Always allow, Needs
   approval or Blocked:
   - `place_stock_order`: **Needs approval**. Never Always allow.
   - every other tool that places, changes, cancels or closes anything
     (`cancel_order_by_id`, `replace_order_by_id`, `close_position`,
     `update_account_config`): Needs approval.
   - `place_option_order`, `place_crypto_order`, `close_all_positions`,
     `cancel_all_orders`, `exercise_options_position`,
     `do_not_exercise_options_position`: **Blocked** unless the user has a
     reason and says so.
   - read-only tools (`get_account_info`, `get_all_positions`, `get_open_position`,
     `get_orders`, `get_clock`, `get_stock_snapshot`, `get_stock_latest_quote`):
     Always allow is fine.
6. Check it: ask Claude for the Alpaca account info (read only) and confirm
   in the Alpaca dashboard that it is the paper account.

In Claude Code instead of Claude Desktop, keep the order tool on ask in
`.claude/settings.json`: `"permissions": {"ask": ["mcp__alpaca__place_stock_order"]}`,
and never put an order tool in `allow`.

**Bracket orders on Alpaca.** `place_stock_order` takes
`take_profit_limit_price` and `stop_loss_stop_price` (and an optional
`stop_loss_limit_price`). When either is there, the server sets
`order_class` to "bracket" by itself; trader-budget writes it anyway so the
ticket shows it. A bracket is whole shares only, with `time_in_force` day or
gtc. After the entry fills, the stop-loss and the take-profit wait at the
broker as two orders that cancel each other. They are day orders too, so they
end at the close: one more reason to be flat by then.

## Setup B: Interactive Brokers (connector in Claude's directory)

Interactive Brokers publishes a verified connector: claude.ai/directory/interactive-brokers
(connector URL `https://api.ibkr.com/v1/api/mcp`). Add it from Customize >
Connectors > Browse connectors and sign in to IBKR there, not in the chat.
Checked against the connector's own tool descriptions on 2026-12-19; IBKR
changes it, so call `whats_new` and re-check when something looks different.

What the connector does, in this pack's words:

- `get_flow_type` says how orders work for this sign-in. **REVIEW_AND_APPROVE**:
  Claude can only create an *order instruction*, a draft. It reaches the
  market only after the user opens the link and presses Submit in IBKR.
  This pack only supports REVIEW_AND_APPROVE. If it says **AUTONOMOUS**
  (live orders straight from Claude), stop and tell the user: this pack
  does not use `submit_order`.
- `create_order_instruction` drafts a stock order: `contract_id_ex`, `side`
  BUY/SELL, `quantity`, `order_type` MARKET or LIMIT, `limit_price`,
  `time_in_force` DAY, GTC, OPG (and ERL/EPD, which this pack does not use).
  **No stop orders and no brackets.** It returns a link: always give it to the user.
- `search_contracts` finds the contract id: take the row whose `symbol` is
  exactly the ticker (US primary listing) and pass its
  `underlying_contract_id` as a string to `ticket.py --conid`.
- Read only: `get_account_summary`, `get_account_balances`,
  `get_account_positions`, `get_account_orders`, `get_account_trades`,
  `get_order_instructions`, `get_price_snapshot`.
- `delete_order_instruction` removes a draft the user no longer wants.

Config: `"broker": "ibkr"` in `trader/config.json`. **The connector cannot be
held to a paper account** (IBKR says so), so with ibkr every ticket says LIVE
ACCOUNT, REAL MONEY unless the user writes `"paper": true` themselves, and
even then the ticket asks them to check in IBKR. Tool permissions: set
`create_order_instruction` and `delete_order_instruction` to Needs approval,
and block `submit_order`, `modify_order` and `cancel_order` if they show up.

Money: IBKR sizes nothing for you and the pack's limits are in US dollars.
With a euro account, buying a US stock needs dollars: IBKR converts or lends
them depending on the account type (a cash account changes them at the buy,
AutoFX, about 0.03% on the rate; a margin account can lend them, with
interest). Set `"account_currency": "EUR"` and `"fees"` (`"ibkr_pro_fixed"`
or `"ibkr_pro_tiered"`, whichever the user has) in `trader/config.json`, keep
`allow_margin` false, and write the real balance before each session:

```bash
# from get_account_balances (cash per currency) and get_price_snapshot on EUR.USD
python3 "${CLAUDE_SKILL_DIR}/ticket.py" account --cash EUR=10 --cash USD=0 --rate EURUSD=1.0714
# right before the ticket, from get_price_snapshot on the stock
python3 "${CLAUDE_SKILL_DIR}/ticket.py" price SNAP --ask 5.84 --bid 5.83 --last 5.83
```

`account` writes `trader/portfolio.json`: `cash` is the dollars you can
really spend (USD held plus the euros at the rate, minus the change fee),
next to `cash_by_currency` and the rate; positions are kept. `price` writes
the ask to `trader/prices.json`, which trader-budget and trader-risk use for
15 minutes. After a fill, write the balances again from IBKR.

## Steps with Interactive Brokers

1. `get_flow_type` once per session. Only REVIEW_AND_APPROVE goes on.
   Then `get_account_balances` and `get_price_snapshot` on EUR.USD, and
   `ticket.py account` (above), so sizing uses the real balance.
2. Right before the ticket: `get_price_snapshot` on the stock, `ticket.py
   price SYMBOL --ask ...`, then trader-budget `size.py --write` and
   trader-risk `check.py` again. If the ask ran up, the risk, the
   reward:risk and the fees are measured from it, and the order may now be
   blocked: then it is not offered.
3. `ticket.py show`. Only READY tickets go to the user. A ticket that says
   CANNOT go to IBKR (dollar amount, fractional shares, stop type, ioc...) is
   never offered; it goes back to trader-budget.
4. `search_contracts` for the symbol, pick the exact US row, then
   `ticket.py show --index N --conid <id>` and show that ONE ticket. Ask:
   "Place this order? Reply yes or no."
5. `ticket.py approve --index N --reply "<reply word for word>" --conid <id>`.
   Only after "Recorded your yes", call `create_order_instruction` with
   exactly the JSON it printed. Give the user the link it returns and say
   plainly: nothing is bought until you press Submit in IBKR.
6. `ticket.py result --index N --status placed --broker-id <instruction id>`.
   In this pack "placed" means it left Claude: it counts toward the daily
   limits even if the user never submits it. `--status failed --note ...`
   if the call failed.
7. **The stop is manual.** The ticket prints it: right after the buy fills,
   the user enters SELL qty, stop at the plan's stop, in the IBKR app (and
   the take-profit as a limit sell, linked OCA, if they want it). Until then
   only trader-alerts watches the stop. Say this every time.
8. Fills: `get_account_trades` (period TODAY) or `get_account_orders`
   (`show_completed` true), then `ticket.py fill`.
9. Flat by the close: `get_account_positions` for the qty, `ticket.py
   flatten`, `/trader-risk`, yes, then the user cancels their own stop in
   the IBKR app first (the connector cannot cancel live orders), then
   `create_order_instruction` for the sell and Submit in IBKR.

## Steps: the entry (Alpaca)

1. `ticket.py show`. Only READY tickets go to the user. A ticket that is NOT
   READY or BLOCKED goes back to `/trader-risk`.
2. Show ONE ticket and ask: "Place this order? Reply yes or no." One order
   per question. Never offer "yes to all".
3. Run `ticket.py approve --index N --reply "<the user's reply, word for word>"`.
   If it prints "Not recorded", the reply was not an explicit yes for this
   order (for example "sure", "yes to all", or a yes that names a different
   stock or amount). Ask again. Never turn a reply into a yes yourself.
4. Only after "Recorded your yes", call `place_stock_order` with exactly the
   JSON the ticket printed. Claude's card appears: Allow once or Deny.
5. Record what happened: `ticket.py result --index N --status placed
   --broker-id <id> --filled-qty Q --filled-price P` (the fill from the
   response or `get_open_position`), or `--status denied`, or `--status failed`
   with `--note`. A failed order is not retried without a new check and a new yes.
   The log keeps the entry's max loss for trader-risk's daily limit.

## Steps: while it is open, and out by the close

- trader-alerts watches the stop, the target and the flat-by time
  (`alerts.py add --from-plan`). The bracket's own orders do the stopping.
- When the stop-loss or the take-profit fills, record it:
  `ticket.py fill --symbol TSLA --side sell --qty 8 --price 358.32`.
- By `flat_by` (15:55 New York), anything still open gets closed:
  1. Ask Alpaca how many shares are held: `get_open_position` (read only).
  2. `ticket.py flatten --symbol TSLA --qty 8` writes a market sell for those
     shares to `trader/orders.json`.
  3. `/trader-risk`. A sell that only closes what the user holds is never
     blocked by the daily limits or the entry window.
  4. `ticket.py show`, then the user's yes for that one order, as above.
  5. The bracket's stop-loss and take-profit still hold those shares, so
     Alpaca rejects a new sell until they are canceled: `get_orders` (status
     open, nested true) shows them; `cancel_order_by_id` each one (Needs
     approval). Then `place_stock_order` with the ticket, then `result`.

## Example: the reel

```
ORDER 1 of 1, PAPER account, Alpaca
  BUY 8 TSLA, market, good for today
  stop-loss 358.32
  take-profit 370.04
  max loss about $46.88 if the stop fills at 358.32 (it can fill worse in a fast market)
  why: opening-range breakout on TSLA: 8 shares, bound by your $50 max loss per trade (8 x 5.86 = $46.88 at the stop)
  READY: trader-risk PASS, waiting for your yes
  Claude will call place_stock_order with exactly:
    {"symbol": "TSLA", "side": "buy", "qty": "8", "type": "market", "time_in_force": "day",
     "order_class": "bracket", "take_profit_limit_price": "370.04", "stop_loss_stop_price": "358.32"}
```

The user replies "yes". Claude records it, calls `place_stock_order`, and the
card reads "Claude wants to use Place stock order" with that JSON and two
buttons: Allow once, Deny. Allow once sends it to the paper account. The
`why` and the plan stay in the file; they are never sent.

## What it never does

- Never places an order without all three gates, and never two orders on one yes.
- Never places orders from a scheduled or background task: nobody is there to say yes.
  That covers IBKR drafts too: no `create_order_instruction` from a scheduled task.
- With IBKR, never uses `submit_order` (AUTONOMOUS flow), and never tells the user
  an order is protected by a stop before they put that stop in themselves.
- Never asks for, reads, stores or repeats API keys or passwords.
- Never switches `ALPACA_PAPER_TRADE` or `"paper"` to live. The user does that themselves.
- Never calls `close_all_positions`, `cancel_all_orders`, option or crypto order tools on its own.
- Never promises a fill price: a market order and a stop fill at whatever the market gives.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default with Alpaca (`"paper": true`). Going live is the user's own decision, in their
  own config. With IBKR there is no paper switch in the connector: treat it as real money.
- Nothing in this pack places an order except trader-broker, and only when all three hold: trader-risk
  passed that exact order today, the user typed an explicit yes for that one order in the chat, and the
  user clicked Allow once on Claude's own card because the order tool is set to "Needs approval"
  (Customize > Connectors > tool permissions). Never set an order tool to "Always allow".
- No options, margin, short selling or leverage unless the config allows it and the user confirms.
- Broker keys live in environment variables or the Claude Desktop config, never in the chat.
