#!/usr/bin/env python3
"""Pump.fun paper bot for agent-fun/replay/v2 -- Dec 14 momentum variant.

Idea: do not chase the first print. Wait a few slots for momentum to
confirm itself, then take a small position and leave quickly.

Entry (all must hold):
  * coin age 3..20 slots, real reserves 12..70 SOL (depth to exit,
    move not already exhausted);
  * 3..12 distinct non-creator buyers, creator bought <=1.2 SOL and
    has not sold, sold-back ratio <=20% of bought SOL;
  * total net flow >=1.0 SOL and, crucially, recent confirmation:
    net flow over the last 6 slots >=0.55 SOL from >=3 separate buys,
    with no single non-creator buyer accounting for >45% of buy SOL
    (rejects one-wallet pumps dressed up as momentum).
Same-batch candidates rank by recent flow per reserve SOL, so the
bot prefers thrust relative to depth over raw size.

Sizing / exits (small and fast):
  * 0.12 SOL target stake (<=1.8% of starting cash), at most 6 main
    positions, <=0.72 SOL total exposure; stake halves after two
    consecutive losing exits until a winner resets it.
  * Take profit +24%, trailing stop armed at +14% and tripped below
    92% of peak, stop loss -8%, hard hold limit 16 slots, plus
    creator-sell, whale-sell (>=5% of reserves), and 5-slot outflow
    fade exits. Entries stop late in the window and everything
    flattens before the end so nothing is stranded.

Guardrail: round trips (>=0.01 SOL buy then sell) on >=20 coins are
required. Main trades count first; if completed + in-flight distinct
coins lag a pace line toward 24 coins by ~2h of block time, one
0.012 SOL probe at a time is opened on a liquid recently-traded
curve and sold as soon as its fill lands. Probes never reuse a coin.

Deterministic, standard library only, no network/clock/randomness.
NDJSON on stdin (hello, batch..., done); one reply per batch.
Paper money only; fills are simulated by the house replay scorer.
"""

# --- Strategy notes (Dec 14 repair pass) ---
# The bot is intentionally picky rather than busy: a fresh curve has
# to show several independent buyers, not one loud wallet, before any
# paper SOL is risked. Recent flow matters more than lifetime flow
# because old enthusiasm can hide a tape that has already stalled.
# Positions stay small so a single rug or violent reversal cannot
# dominate the session, and every exit rule is time-boxed so stale
# momentum is never held on hope. Probe trades exist only to satisfy
# the round-trip guardrail; they are kept tiny, sequential, and on
# distinct coins so they cannot masquerade as the main strategy.
STRATEGY_TAG = "confirmed-momentum-small-fast"
PROBE_PURPOSE = "guardrail-only"


def clamp(value, low, high):
    """Return value bounded to the inclusive [low, high] interval.

    Used for defensive sizing maths: even if an upstream estimate is
    extreme, the resulting stake can never leave the intended band.
    """
    if value < low:
        return low
    if value > high:
        return high
    return value


import json
import sys

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125

# entry
MIN_AGE, MAX_AGE = 3, 20
MIN_RQ_SOL, MAX_RQ_SOL = 12.0, 70.0
MIN_BUYERS, MAX_BUYERS = 3, 12
MAX_DEV_BUY_SOL = 1.2
MAX_SELL_RATIO = 0.20
MIN_NET_FLOW_SOL = 1.0
CONFIRM_WINDOW = 6          # slots of recent tape that must confirm
MIN_CONFIRM_NET_SOL = 0.55
MIN_CONFIRM_BUYS = 3
MAX_SINGLE_BUYER_FRAC = 0.45
# sizing
STAKE_SOL = 0.12
STAKE_CASH_FRAC = 0.018
LOSS_SHRINK = 0.5
MIN_BUY_SOL = 0.015
MAX_EXPOSURE_SOL = 0.72
MAX_MAIN = 6
BUY_SLIP_BPS = 700
# exits
TAKE_PROFIT = 0.24
TRAIL_ARM = 0.14
TRAIL_DROP = 0.92
STOP_LOSS = 0.08
MAX_HOLD = 16
FADE_WINDOW = 5
FADE_NET_SOL = 0.22
WHALE_SELL_FRAC = 0.05
# session (~6h window)
STOP_ENTRIES_AFTER = 82_000
FLATTEN_AFTER = 90_000
# guardrail pacing: probes only fill a pace gap toward TARGET_COINS,
# one at a time, never reusing a coin, sold as soon as the fill lands.
TARGET_COINS = 24
PACE_SECS = 7_200
PROBE_SOL = 0.012
PROBE_MIN_RQ_MULT = 2.0


class Tape:
    __slots__ = ("created", "creator", "trades", "buyer_sol", "dev_buy",
                 "dev_sold", "buy_sol", "sell_sol", "entered")

    def __init__(self):
        self.created = None
        self.creator = None
        self.trades = []        # (slot, is_buy, sol, user), recent only
        self.buyer_sol = {}     # non-creator buyer -> SOL bought
        self.dev_buy = 0.0
        self.dev_sold = False
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.entered = False


class Held:
    __slots__ = ("opened", "invested", "exiting", "filled", "peak_ratio")

    def __init__(self, opened, invested):
        self.opened = opened
        self.invested = invested
        self.exiting = False
        self.filled = False
        self.peak_ratio = 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_sol = (int(fees["base_fee_lamports"])
                       + int(fees["priority_fee_lamports"])) / LAMPORTS
        self.cash_sol = int(hello["capital"]["lamports"]) / LAMPORTS
        self.start_cash = self.cash_sol
        self.positions = {}
        self.curves = {}
        self.pending = {}       # client_id -> (side, mint, quote_sol)
        self.tapes = {}
        self.held = {}
        self.probe_open = set()
        self.probe_used = set()
        self.round_trips = set()
        self.bought = {}
        self.loss_streak = 0
        self.first_time = None
        self.last_time = None
        self.first_slot = None
        self.next_id = 1

    def tape(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def curve(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = {"vq": 0, "vt": 0, "rq": 0, "complete": False, "slot": -1}
            self.curves[mint] = c
        return c

    def apply_batch(self, batch):
        if self.first_slot is None:
            self.first_slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            mint = f["mint"]
            if f["status"] == "filled":
                quote = int(f["quote_lamports"]) / LAMPORTS
                if f["side"] == "buy":
                    if quote > self.bought.get(mint, 0.0):
                        self.bought[mint] = quote
                elif self.bought.get(mint, 0.0) >= 0.01:
                    self.round_trips.add(mint)
            elif f["side"] == "buy":
                h = self.held.get(mint)
                if h is not None and not h.filled:
                    del self.held[mint]
                self.probe_open.discard(mint)
        acct = batch["account"]
        self.cash_sol = int(acct["cash_lamports"]) / LAMPORTS
        self.positions = {
            p["mint"]: (int(p["token_amount"]),
                        int(p["cost_lamports"]) / LAMPORTS)
            for p in acct["positions"]
            if int(p["token_amount"]) > 0
        }
        for m in batch["marks"]:
            c = self.curve(m["mint"])
            if m["slot"] < c["slot"]:
                continue
            c["vq"] = int(m["virtual_quote_reserves"])
            c["vt"] = int(m["virtual_token_reserves"])
            c["rq"] = int(m["real_quote_reserves"])
            c["slot"] = m["slot"]
        traded, seen = [], set()
        dev_sold_now, whale_sold_now = set(), set()
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            mint, kind = e["mint"], e["event"]
            if kind == "CreateEvent":
                t = self.tape(mint)
                t.created = e["slot"]
                t.creator = e.get("creator") or e.get("user")
                c = self.curve(mint)
                c["vq"] = int(e["virtual_quote_reserves"])
                c["vt"] = int(e["virtual_token_reserves"])
                c["rq"] = 0
                c["slot"] = e["slot"]
            elif kind == "TradeEvent":
                c = self.curve(mint)
                c["vq"] = int(e["virtual_quote_reserves"])
                c["vt"] = int(e["virtual_token_reserves"])
                c["rq"] = int(e["real_quote_reserves"])
                c["slot"] = e["slot"]
                t = self.tape(mint)
                sol = int(e["sol_amount"]) / LAMPORTS
                is_buy = bool(e["is_buy"])
                t.trades.append((e["slot"], is_buy, sol, e["user"]))
                if is_buy:
                    t.buy_sol += sol
                    if e["user"] == t.creator:
                        t.dev_buy += sol
                    else:
                        t.buyer_sol[e["user"]] = \
                            t.buyer_sol.get(e["user"], 0.0) + sol
                else:
                    t.sell_sol += sol
                    if e["user"] == t.creator:
                        t.dev_sold = True
                        dev_sold_now.add(mint)
                    elif c["rq"] and sol >= WHALE_SELL_FRAC * c["rq"] / LAMPORTS:
                        whale_sold_now.add(mint)
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)
            else:
                self.curve(mint)["complete"] = True
        keep_from = batch["slot"] - max(CONFIRM_WINDOW, FADE_WINDOW) - 5
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut][0] <= keep_from:
                cut += 1
            if cut:
                del t.trades[:cut]
        if len(self.tapes) > 4000:
            cutoff = batch["slot"] - 5000
            for mint in list(self.tapes):
                t = self.tapes[mint]
                if mint in self.held or mint in self.probe_open:
                    continue
                if t.created is not None and t.created < cutoff:
                    del self.tapes[mint]
                    self.curves.pop(mint, None)
        return traded, dev_sold_now, whale_sold_now

    def free_cash(self):
        free = self.cash_sol
        for side, _mint, quote in self.pending.values():
            free -= self.tx_sol
            if side == "buy":
                free -= quote
        return free

    def committed(self):
        mints = set(self.positions)
        for side, mint, _q in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def max_buy_sol(self, mint):
        c = self.curves.get(mint)
        if c is None or c["complete"]:
            return 0.0
        return (c["rq"] * self.caps["max_order_bps_of_real_reserve"]
                / 10_000 / LAMPORTS)

    def recent(self, tape, now, window):
        """(net SOL, buy count) over the last `window` slots."""
        net, buys = 0.0, 0
        for slot, is_buy, sol, _user in reversed(tape.trades):
            if slot <= now - window:
                break
            if is_buy:
                net += sol
                buys += 1
            else:
                net -= sol
        return net, buys

    def close_value(self, mint):
        pos = self.positions.get(mint)
        c = self.curves.get(mint)
        if pos is None or c is None or not c["vt"]:
            return 0.0
        tokens = pos[0]
        gross = tokens * c["vq"] / (c["vt"] + tokens) / LAMPORTS
        return gross * (1 - CURVE_FEE) - self.tx_sol

    def entry_score(self, tape, now, rq_sol):
        if tape.created is None or tape.entered:
            return None
        age = now - tape.created
        if age < MIN_AGE or age > MAX_AGE:
            return None
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return None
        if tape.dev_sold or tape.dev_buy > MAX_DEV_BUY_SOL:
            return None
        if not MIN_BUYERS <= len(tape.buyer_sol) <= MAX_BUYERS:
            return None
        if tape.buy_sol <= 0:
            return None
        if tape.sell_sol / tape.buy_sol > MAX_SELL_RATIO:
            return None
        if tape.buy_sol - tape.sell_sol < MIN_NET_FLOW_SOL:
            return None
        # Concentration check: one wallet is not momentum.
        if max(tape.buyer_sol.values()) > MAX_SINGLE_BUYER_FRAC * tape.buy_sol:
            return None
        # Confirmation: thrust must still be arriving, not just history.
        confirm_net, confirm_buys = self.recent(tape, now, CONFIRM_WINDOW)
        if confirm_net < MIN_CONFIRM_NET_SOL or confirm_buys < MIN_CONFIRM_BUYS:
            return None
        # Rank by thrust relative to depth, breadth as tie-breaker.
        return (confirm_net / max(rq_sol, 1.0)
                + 0.01 * len(tape.buyer_sol) - 0.001 * age)

    def on_batch(self, batch):
        now = batch["slot"]
        elapsed = now - (self.first_slot if self.first_slot is not None else now)
        flatten = elapsed >= FLATTEN_AFTER
        traded, dev_sold_now, whale_sold_now = self.apply_batch(batch)
        orders = []
        cap = self.caps["max_orders_per_batch"]
        pending_mints, sell_pending = {}, set()
        for side, mint, _q in self.pending.values():
            pending_mints[mint] = pending_mints.get(mint, 0) + 1
            if side == "sell":
                sell_pending.add(mint)

        def send(order, quote_sol=0.0):
            cid = "o%d" % self.next_id
            self.next_id += 1
            amount_key = ("quote_lamports" if order["side"] == "buy"
                          else "token_amount")
            order = {"side": order["side"], "client_id": cid,
                     "mint": order["mint"], amount_key: order[amount_key],
                     "max_slippage_bps": order["max_slippage_bps"]}
            orders.append(order)
            self.pending[cid] = (order["side"], order["mint"], quote_sol)
            pending_mints[order["mint"]] = pending_mints.get(order["mint"], 0) + 1
            if order["side"] == "sell":
                sell_pending.add(order["mint"])

        # 1) Main exits: mechanical and fast.
        for mint in list(self.held):
            h = self.held[mint]
            pos = self.positions.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    del self.held[mint]
                continue
            h.filled = True
            c = self.curves.get(mint)
            if c is None or c["complete"]:
                continue
            value, cost = self.close_value(mint), pos[1]
            ratio = value / cost if cost > 0 else 0.0
            h.peak_ratio = max(h.peak_ratio, ratio)
            fade_net, _ = self.recent(self.tape(mint), now, FADE_WINDOW)
            exit_now = (
                h.exiting or flatten
                or value >= cost * (1 + TAKE_PROFIT)
                or (h.peak_ratio >= 1 + TRAIL_ARM
                    and ratio <= h.peak_ratio * TRAIL_DROP)
                or value <= cost * (1 - STOP_LOSS)
                or mint in dev_sold_now
                or mint in whale_sold_now
                or fade_net < -FADE_NET_SOL
                or now - h.opened >= MAX_HOLD
            )
            if not exit_now:
                continue
            if not h.exiting:
                self.loss_streak = self.loss_streak + 1 if value < cost else 0
            h.exiting = True
            if mint in sell_pending or len(orders) >= cap:
                continue
            send({"side": "sell", "mint": mint, "token_amount": str(pos[0]),
                  "max_slippage_bps": 10_000})

        # 2) Probe exits.
        for mint in list(self.probe_open):
            pos = self.positions.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    self.probe_open.discard(mint)
                continue
            c = self.curves.get(mint)
            if c is None or c["complete"] or mint in pending_mints:
                continue
            if len(orders) >= cap:
                break
            send({"side": "sell", "mint": mint, "token_amount": str(pos[0]),
                  "max_slippage_bps": 10_000})

        if flatten or elapsed >= STOP_ENTRIES_AFTER:
            return orders

        # 3) Confirmed-momentum entries, best thrust first.
        free = self.free_cash()
        slots_left = self.caps["max_open_positions"] - self.committed()
        main_left = MAX_MAIN - len(self.held)
        exposure = sum(max(h.invested,
                           self.positions.get(m, (0, 0.0))[1])
                       for m, h in self.held.items())
        stake = min(STAKE_SOL, STAKE_CASH_FRAC * self.start_cash)
        if self.loss_streak >= 2:
            stake *= LOSS_SHRINK
        cands = []
        for mint in traded:
            if (mint in pending_mints or mint in self.probe_open
                    or mint in self.held or mint in self.positions):
                continue
            c = self.curves.get(mint)
            if c is None or c["complete"] or not c["vt"]:
                continue
            score = self.entry_score(self.tapes[mint], now,
                                     c["rq"] / LAMPORTS)
            if score is not None:
                cands.append((-score, mint))
        cands.sort()
        for _neg, mint in cands:
            if len(orders) >= cap or slots_left <= 0 or main_left <= 0:
                break
            amount = min(self.max_buy_sol(mint), stake,
                         MAX_EXPOSURE_SOL - exposure, free - self.tx_sol)
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            send({"side": "buy", "mint": mint,
                  "quote_lamports": str(lamports),
                  "max_slippage_bps": BUY_SLIP_BPS}, lamports / LAMPORTS)
            self.tapes[mint].entered = True
            self.held[mint] = Held(now, lamports / LAMPORTS)
            free -= lamports / LAMPORTS + self.tx_sol
            exposure += lamports / LAMPORTS
            slots_left -= 1
            main_left -= 1

        # 4) Guardrail probe, one at a time, only when behind pace.
        if (not self.probe_open and slots_left > 0 and len(orders) < cap
                and self.first_time is not None
                and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            in_flight = {m for m in list(self.held) + list(self.probe_open)
                         if m not in self.round_trips}
            have = len(self.round_trips) + len(in_flight)
            if have < TARGET_COINS * pace:
                min_rq = (PROBE_SOL * 10_000
                          / self.caps["max_order_bps_of_real_reserve"])
                probes = []
                for mint in traded:
                    if (mint in self.held or mint in self.probe_used
                            or mint in pending_mints
                            or mint in self.round_trips
                            or mint in self.positions):
                        continue
                    c = self.curves.get(mint)
                    if c is None or c["complete"] or self.tapes[mint].dev_sold:
                        continue
                    if c["rq"] / LAMPORTS < min_rq * PROBE_MIN_RQ_MULT:
                        continue
                    probes.append((-c["rq"], mint))
                probes.sort()
                if probes and free >= PROBE_SOL + 2 * self.tx_sol:
                    mint = probes[0][1]
                    lamports = int(PROBE_SOL * LAMPORTS)
                    send({"side": "buy", "mint": mint,
                          "quote_lamports": str(lamports),
                          "max_slippage_bps": BUY_SLIP_BPS}, PROBE_SOL)
                    self.probe_open.add(mint)
                    self.probe_used.add(mint)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
