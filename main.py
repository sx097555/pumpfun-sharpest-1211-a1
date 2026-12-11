#!/usr/bin/env python3
"""Sharpest-sprint bot: strict early-flow sniper with a guardrail probe fallback.

Protocol agent-fun/replay/v2 (NDJSON on stdin/stdout). Fully deterministic:
no randomness, no wall clock, every iteration that can affect orders is over
explicitly sorted keys.

Strategy (chosen by pairwise local replay of three candidates on the dev
window; see README): most momentum chasing on pump.fun loses after the
~125 bps curve fee, per-tx fees and 2-slot latency, so this bot only buys
young curves showing unusually broad early demand, stakes small, lets the
rare runner run to +80%, cuts at -30%, and otherwise sits in cash. A probe
fallback guarantees the >=20 round-trip guardrail even if signals are rare.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000

# --- entry filters (strict early sniper) ---
MIN_REAL_SOL = 1.0          # below this the 1%-of-real-reserve cap is dust
MAX_REAL_SOL = 6.0          # young curves only; mature momentum tested worse
MAX_AGE_SLOTS = 400         # ~2.7 minutes after creation
FLOW_WINDOW = 120           # slots of flow history scored
MIN_NET_FLOW_SOL = 1.2      # net buy flow inside the window
MIN_BUYS = 8
MIN_USERS = 6               # breadth: many distinct buyers, not one whale
MAX_SELL_RATIO = 0.4        # sells / buys inside the window
STAKE_LAMPORTS = 50_000_000  # 0.05 SOL, further capped by the reserve rule
MIN_BUY_LAMPORTS = 20_000_000

# --- exits ---
TAKE_PROFIT = 0.80
STOP_LOSS = 0.30
TRAIL_ARM = 0.50            # trailing stop arms after +50%
TRAIL_GIVEBACK = 0.25
TIMEOUT_SLOTS = 900

# --- probe fallback (guardrail insurance) ---
PROBE_STAKE = 30_000_000    # 0.03 SOL (>= 0.01 round-trip threshold)
PROBE_TP = 0.08
PROBE_SL = 0.08
PROBE_TIMEOUT = 250
PROBE_START_ELAPSED = 6_000
HORIZON_SLOTS = 45_000      # pace target: 20 round trips by here
ROUND_TRIP_TARGET = 20

BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 2000
DRAWDOWN_HALT = 0.20       # past 20% equity drawdown: no fresh risk buys
                            # (probes still run; guardrail beats pride)


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("vs", "vt", "real", "creator", "created", "last",
                 "flow", "creator_sold", "complete")

    def __init__(self, slot, creator):
        self.vs = 0
        self.vt = 0
        self.real = 0
        self.creator = creator
        self.created = slot
        self.last = slot
        self.flow = deque()          # (slot, signed_lamports, is_buy, user)
        self.creator_sold = False
        self.complete = False

    def price(self):
        return self.vs / self.vt if self.vt > 0 else 0.0


class Bot:
    def __init__(self):
        self.caps = {"max_open_positions": 5,
                     "max_order_bps_of_real_reserve": 100,
                     "max_orders_per_batch": 16}
        self.tx_fee = 105_000
        self.curves = {}
        self.first_slot = None
        self.counter = 0
        self.pending = {}            # client_id -> (side, mint)
        self.pending_mints = set()
        self.entry = {}              # mint -> dict(slot, price, peak, probe)
        self.bought_quote = {}       # mint -> largest filled buy quote
        self.round_trips = set()
        self.traded = set()          # never re-enter a mint we already held
        self.probe_mints = set()
        self.peak_equity = 0
        self.cash = 0

    # ---------- bookkeeping ----------
    def _cid(self):
        self.counter += 1
        return "o%d" % self.counter

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        for key in self.caps:
            if isinstance(caps.get(key), int):
                self.caps[key] = caps[key]
        fees = msg.get("fees") or {}
        self.tx_fee = (_int(fees.get("base_fee_lamports"), 5_000)
                       + _int(fees.get("priority_fee_lamports"), 100_000))
        capital = msg.get("capital") or {}
        self.cash = _int(capital.get("lamports"), 10 * SOL)
        self.peak_equity = self.cash

    def on_event(self, e, slot):
        mint = e.get("mint")
        if not mint:
            return
        kind = e.get("event")
        curve = self.curves.get(mint)
        if kind == "CreateEvent":
            if curve is None:
                curve = Curve(slot, e.get("creator"))
                self.curves[mint] = curve
            curve.vs = _int(e.get("virtual_sol_reserves"))
            curve.vt = _int(e.get("virtual_token_reserves"))
            curve.real = _int(e.get("real_sol_reserves"))
            curve.last = slot
        elif kind == "TradeEvent":
            if curve is None:
                curve = Curve(slot, e.get("creator"))
                self.curves[mint] = curve
            curve.vs = _int(e.get("virtual_sol_reserves"), curve.vs)
            curve.vt = _int(e.get("virtual_token_reserves"), curve.vt)
            curve.real = _int(e.get("real_sol_reserves"), curve.real)
            curve.last = slot
            amount = _int(e.get("sol_amount"))
            is_buy = bool(e.get("is_buy"))
            curve.flow.append((slot, amount if is_buy else -amount,
                               is_buy, e.get("user") or ""))
            while curve.flow and curve.flow[0][0] < slot - FLOW_WINDOW:
                curve.flow.popleft()
            if not is_buy and e.get("user") and e.get("user") == curve.creator:
                curve.creator_sold = True
        elif kind and "Complete" in kind:
            if curve is not None:
                curve.complete = True

    def on_fill(self, fill):
        cid = fill.get("client_id") or ""
        side_mint = self.pending.pop(cid, None)
        mint = fill.get("mint")
        if side_mint is not None:
            self.pending_mints.discard(side_mint[1])
        if not mint or fill.get("status") != "filled":
            return
        side = fill.get("side")
        if side == "buy":
            quote = _int(fill.get("quote_lamports"))
            if quote > self.bought_quote.get(mint, 0):
                self.bought_quote[mint] = quote
            tokens = _int(fill.get("token_amount"))
            slot = _int(fill.get("slot"))
            curve = self.curves.get(mint)
            price = (quote / tokens) if tokens > 0 else (
                curve.price() if curve else 0.0)
            self.entry[mint] = {"slot": slot, "price": price, "peak": price,
                                "probe": mint in self.probe_mints}
            self.traded.add(mint)
        elif side == "sell":
            if self.bought_quote.get(mint, 0) >= SOL // 100:
                self.round_trips.add(mint)
            self.entry.pop(mint, None)

    # ---------- decisions ----------
    def _cap_lamports(self, curve):
        bps = self.caps["max_order_bps_of_real_reserve"]
        return curve.real * bps // 10_000

    def _exit_orders(self, positions, slot):
        orders = []
        for mint in sorted(positions):
            if mint in self.pending_mints:
                continue
            curve = self.curves.get(mint)
            info = self.entry.get(mint)
            if info is None:
                # Position we did not see filled (e.g. first batch): adopt
                # it at the current mark so exits still apply.
                price = curve.price() if curve else 0.0
                cost = positions[mint]["cost"]
                tokens = positions[mint]["tokens"]
                if tokens > 0 and cost > 0:
                    price = cost / tokens
                info = {"slot": slot, "price": price, "peak": price,
                        "probe": mint in self.probe_mints}
                self.entry[mint] = info
            price = curve.price() if curve else 0.0
            if price > info["peak"]:
                info["peak"] = price
            entry_price = info["price"]
            ret = (price / entry_price - 1.0) if entry_price > 0 else 0.0
            age = slot - info["slot"]
            sell = False
            if info["probe"]:
                sell = (ret >= PROBE_TP or ret <= -PROBE_SL
                        or age >= PROBE_TIMEOUT)
            else:
                if ret >= TAKE_PROFIT or ret <= -STOP_LOSS:
                    sell = True
                elif (info["peak"] > entry_price * (1.0 + TRAIL_ARM)
                      and price < info["peak"] * (1.0 - TRAIL_GIVEBACK)):
                    sell = True
                elif age >= TIMEOUT_SLOTS:
                    sell = True
                elif (curve is not None and curve.creator_sold
                      and ret < 0.15):
                    sell = True
                elif curve is not None and curve.complete:
                    sell = True
            if sell:
                cid = self._cid()
                orders.append({"side": "sell", "client_id": cid,
                               "mint": mint,
                               "token_amount": str(positions[mint]["tokens"]),
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.pending[cid] = ("sell", mint)
                self.pending_mints.add(mint)
        return orders

    def _entry_candidates(self, slot, held):
        cands = []
        for mint in sorted(self.curves):
            if mint in held or mint in self.pending_mints \
                    or mint in self.traded:
                continue
            curve = self.curves[mint]
            if curve.complete or slot - curve.last > 30:
                continue
            real_sol = curve.real / SOL
            if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
                continue
            age = slot - curve.created
            if age < 2 or age > MAX_AGE_SLOTS:
                continue
            while curve.flow and curve.flow[0][0] < slot - FLOW_WINDOW:
                curve.flow.popleft()
            net = 0
            buys = 0
            users = set()
            for _, signed, is_buy, user in curve.flow:
                net += signed
                if is_buy:
                    buys += 1
                    users.add(user)
            sells = len(curve.flow) - buys
            if net < MIN_NET_FLOW_SOL * SOL or buys < MIN_BUYS:
                continue
            if len(users) < MIN_USERS:
                continue
            if buys and sells > buys * MAX_SELL_RATIO:
                continue
            if curve.creator_sold:
                continue
            score = net / SOL * 2.0 + buys * 0.05 + len(users) * 0.03
            cands.append((-score, mint))
        cands.sort()
        return [mint for _, mint in cands]

    def _probe_candidate(self, slot, held):
        best = None
        for mint in sorted(self.curves):
            if mint in held or mint in self.pending_mints \
                    or mint in self.round_trips or mint in self.traded:
                continue
            curve = self.curves[mint]
            if curve.complete or slot - curve.last > 20:
                continue
            real_sol = curve.real / SOL
            if 3.0 <= real_sol <= 60.0:
                key = (-curve.real, mint)
                if best is None or key < best[0]:
                    best = (key, mint)
        return best[1] if best else None

    def on_batch(self, msg):
        slot = _int(msg.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for event in msg.get("events") or []:
            self.on_event(event, slot)
        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            curve = self.curves.get(mint) if mint else None
            if curve is not None:
                curve.vs = _int(mark.get("virtual_quote_reserves"), curve.vs)
                curve.vt = _int(mark.get("virtual_token_reserves"), curve.vt)
                curve.real = _int(mark.get("real_quote_reserves"), curve.real)
        for fill in msg.get("fills") or []:
            self.on_fill(fill)

        account = msg.get("account") or {}
        self.cash = _int(account.get("cash_lamports"), self.cash)
        positions = {}
        for pos in account.get("positions") or []:
            mint = pos.get("mint")
            tokens = _int(pos.get("token_amount"))
            if mint and tokens > 0:
                positions[mint] = {"tokens": tokens,
                                   "cost": _int(pos.get("cost_lamports"))}
        held = set(positions)

        # Equity / drawdown guard, marked at curve prices net of curve fee.
        equity = self.cash
        for mint in sorted(positions):
            curve = self.curves.get(mint)
            if curve is not None:
                equity += int(positions[mint]["tokens"] * curve.price()
                              * 0.9875)
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = (1.0 - equity / self.peak_equity) \
            if self.peak_equity > 0 else 0.0
        risk_halted = drawdown > DRAWDOWN_HALT

        orders = self._exit_orders(positions, slot)

        max_orders = self.caps["max_orders_per_batch"]
        open_slots = self.caps["max_open_positions"] - len(positions) \
            - sum(1 for side, _ in self.pending.values() if side == "buy")
        free_cash = self.cash

        if open_slots > 0 and len(orders) < max_orders and not risk_halted:
            for mint in self._entry_candidates(slot, held):
                if open_slots <= 0 or len(orders) >= max_orders:
                    break
                curve = self.curves[mint]
                quote = min(STAKE_LAMPORTS,
                            self._cap_lamports(curve) * 98 // 100,
                            free_cash // 4)
                if quote < MIN_BUY_LAMPORTS or free_cash < quote + self.tx_fee:
                    continue
                cid = self._cid()
                orders.append({"side": "buy", "client_id": cid, "mint": mint,
                               "quote_lamports": str(quote),
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.pending[cid] = ("buy", mint)
                self.pending_mints.add(mint)
                free_cash -= quote + self.tx_fee
                open_slots -= 1

        # Guardrail probe: if round trips are behind pace, buy a small,
        # liquid, fast-cycling position purely to bank a round trip.
        elapsed = slot - self.first_slot
        # Late in the window the pace target steepens: after 30k slots we
        # want the full 20 banked, not merely on schedule.
        horizon = HORIZON_SLOTS if elapsed < 30_000 else 32_000
        pace = ROUND_TRIP_TARGET * min(1.0, elapsed / horizon)
        if (elapsed > PROBE_START_ELAPSED and open_slots > 0
                and len(orders) < max_orders
                and len(self.round_trips) + len(positions) < pace):
            mint = self._probe_candidate(slot, held)
            if mint is not None:
                curve = self.curves[mint]
                quote = min(PROBE_STAKE,
                            self._cap_lamports(curve) * 98 // 100)
                if quote >= SOL // 100 and free_cash >= quote + self.tx_fee:
                    cid = self._cid()
                    orders.append({"side": "buy", "client_id": cid,
                                   "mint": mint,
                                   "quote_lamports": str(quote),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    self.pending[cid] = ("buy", mint)
                    self.pending_mints.add(mint)
                    self.probe_mints.add(mint)

        if len(self.curves) > 4000:
            stale = [m for m in sorted(self.curves)
                     if m not in held and slot - self.curves[m].last > 5000]
            for mint in stale:
                del self.curves[mint]

        return orders[:max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg.get("seq", 0),
                     "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()


# v2 revision: equity drawdown halt (20%) for fresh risk buys, and a
# steepened late-window probe pace so the 20 round-trip guardrail is
# banked well before the end of the 6h window.
