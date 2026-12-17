#!/usr/bin/env python3
"""Polar Night SOL hourly paper-trading bot (agent-fun/bars-replay/v1).

Paper money only: no wallet, no network, no randomness, no clock reads,
so the two graded replays produce byte-identical action logs.

Idea: in a 72-hour window the buy-and-hold baseline owns every symbol,
including the ones falling. This bot instead concentrates on the few
symbols whose trend is actually rising, sizes the whole book by market
breadth (how many symbols are up over 12h), and steps aside into cash
when nothing trends. Losers are cut quickly; winners get room via a
trailing stop. Rebalancing every 4 hours keeps turnover (and the
10bp fee + 5bp slippage) low while still rotating into strength.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -------------------------------------------------
EMA_FAST = 8            # hours
EMA_SLOW = 21           # hours
LOOKBACKS = ((3, 0.45), (12, 0.35), (36, 0.20))  # (hours, score weight)
EMA_GAP_WEIGHT = 1.5
DOWNSIDE_WEIGHT = 0.6   # penalty on downside deviation of hourly steps
REBALANCE_EVERY = 4     # hours between rotations
BASKET = 3              # max names held after a rotation
MAX_WEIGHT = 0.24       # under the 25% harness cap
STOP_LOSS = -0.045      # cut a position down 4.5% from cost
TRAIL_ARM = 0.07        # trailing stop arms after +7%
TRAIL_GIVEBACK = 0.045  # ...and exits after giving back 4.5 points
COOLDOWN_BARS = 8       # hours a stopped-out name stays banned
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 600
HISTORY_CAP = 120
FAST_ALPHA = 2.0 / (EMA_FAST + 1)
SLOW_ALPHA = 2.0 / (EMA_SLOW + 1)


class Track:
    """Per-symbol history the strategy needs, updated once per bar."""

    __slots__ = ("closes", "first_open", "ema_fast", "ema_slow", "peak_return")

    def __init__(self, open_price, close_price):
        self.closes = [close_price]
        self.first_open = open_price
        self.ema_fast = close_price
        self.ema_slow = close_price
        self.peak_return = 0.0

    def add(self, close_price):
        self.ema_fast += FAST_ALPHA * (close_price - self.ema_fast)
        self.ema_slow += SLOW_ALPHA * (close_price - self.ema_slow)
        self.closes.append(close_price)
        if len(self.closes) > HISTORY_CAP:
            del self.closes[0]

    def ret(self, hours):
        """Return over the last `hours` bars (from the first open if short)."""
        latest = self.closes[-1]
        if len(self.closes) > hours:
            base = self.closes[-1 - hours]
        else:
            base = self.first_open
        return latest / base - 1.0 if base > 0 else 0.0

    def downside_deviation(self, hours=12):
        """Std-dev-like measure counting only down steps: crash risk."""
        window = self.closes[-(hours + 1):]
        if len(window) < 3:
            return 0.0
        total = 0.0
        for prev, cur in zip(window, window[1:]):
            step = cur / prev - 1.0
            if step < 0:
                total += step * step
        return (total / (len(window) - 1)) ** 0.5

    def score(self):
        momentum = sum(weight * self.ret(hours) for hours, weight in LOOKBACKS)
        ema_gap = self.ema_fast / self.ema_slow - 1.0 if self.ema_slow > 0 else 0.0
        return momentum + EMA_GAP_WEIGHT * ema_gap - DOWNSIDE_WEIGHT * self.downside_deviation()


tracks = {}
banned_until = {}       # symbol -> first elapsed bar it may be bought again
pending_buys = None     # (symbols, {symbol: weight}) awaiting sell proceeds
filled_trades = 0
peak_equity = 0


def ingest(bars):
    for bar in bars:
        close = float(bar["c"])
        track = tracks.get(bar["symbol"])
        if track is None:
            tracks[bar["symbol"]] = Track(float(bar["o"]), close)
        else:
            track.add(close)


def exposure_for_breadth(breadth):
    """Total book weight by how many symbols trend up over 12h."""
    if breadth >= 5:
        return 0.92
    if breadth >= 3:
        return 0.78
    if breadth >= 1:
        return 0.50
    return 0.0  # polar night: nothing rising, sit in cash


def target_weights(ranked, scores, exposure):
    """Score-proportional weights for the basket, capped per name."""
    if not ranked or exposure <= 0:
        return {}
    raw = {s: max(scores[s], 0.01) for s in ranked}
    total = sum(raw.values())
    weights = {}
    for symbol in ranked:
        weights[symbol] = min(MAX_WEIGHT, exposure * raw[symbol] / total)
    # If the cap clipped the leader, hand the leftover to the others.
    leftover = exposure - sum(weights.values())
    for symbol in ranked:
        if leftover <= 0:
            break
        room = MAX_WEIGHT - weights[symbol]
        add = min(room, leftover)
        weights[symbol] += add
        leftover -= add
    return weights


def place_buys(state, orders, weights, skip):
    """Buy toward target weights with cash on hand; True if underfunded."""
    minimum = int(state.hello["fees"]["min_notional_quote_units"])
    dust = state.equity * 2 // 100
    cash_left = state.cash
    underfunded = False
    for symbol in sorted(weights, key=lambda s: (-weights[s], s)):
        if symbol in skip or len(orders) >= state.hello["caps"]["max_orders_per_bar"]:
            continue
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        wanted = int(state.equity * weights[symbol]) - held_value
        if wanted <= dust:
            continue
        amount = min(wanted, state.weight_room(symbol))
        if amount > cash_left:
            amount = cash_left
            underfunded = True
        # Thin pools punish size: halve the order while the modelled
        # price impact alone would eat more than 1.5% of it, rather
        # than paying that toll on the full target weight.
        impact = state.impact_bps(symbol, amount)
        while impact is not None and impact > 150 and amount >= minimum * 2:
            amount //= 2
            impact = state.impact_bps(symbol, amount)
        if amount < minimum:
            underfunded = True
            continue
        orders.append({
            "side": "buy", "symbol": symbol,
            "notional_quote_units": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        cash_left -= amount
    return underfunded


def sell_all(state, orders, symbol):
    held = state.positions.get(symbol)
    if held and held.qty > 0 and len(orders) < state.hello["caps"]["max_orders_per_bar"]:
        orders.append({
            "side": "sell", "symbol": symbol, "qty": held.qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        })
        return True
    return False


def on_batch(state, batch):
    global pending_buys, filled_trades, peak_equity
    filled_trades += sum(1 for f in batch["fills"] if f.get("status") == "filled")
    ingest(batch["bars"])
    if state.warming_up:
        return []

    elapsed = batch["seq"] - state.warmup_bars
    peak_equity = max(peak_equity, state.equity)
    orders = []
    exiting = set()

    # 1) Risk exits every bar, before any rotation logic.
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        track = tracks.get(symbol)
        if track is None or held.cost <= 0:
            continue
        open_return = state.value(symbol, held.qty) / held.cost - 1.0
        track.peak_return = max(track.peak_return, open_return)
        stopped = open_return <= STOP_LOSS
        trailed = (track.peak_return >= TRAIL_ARM
                   and open_return <= track.peak_return - TRAIL_GIVEBACK)
        if (stopped or trailed) and sell_all(state, orders, symbol):
            exiting.add(symbol)
            banned_until[symbol] = elapsed + COOLDOWN_BARS
            track.peak_return = 0.0

    # 2) Finish buys that yesterday's sells had to fund first.
    if pending_buys is not None and elapsed % REBALANCE_EVERY != 0:
        weights = pending_buys
        pending_buys = None
        place_buys(state, orders, weights, exiting)
        return orders

    # 3) Between rotations only the minimum-trade guardrail acts.
    if elapsed % REBALANCE_EVERY != 0:
        if elapsed >= 56 and filled_trades < 8 and not orders and state.positions:
            largest = max(sorted(state.positions),
                          key=lambda s: state.value(s, state.positions[s].qty))
            qty = state.positions[largest].qty * 15 // 100
            if qty > 0:
                orders.append({
                    "side": "sell", "symbol": largest, "qty": qty,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    # 4) Rotation: rank everything, keep only positive-score leaders.
    universe = [e["symbol"] for e in state.hello["symbols"] if e["symbol"] in tracks]
    scores = {s: tracks[s].score() for s in universe}
    breadth = sum(1 for s in universe if tracks[s].ret(12) > 0)
    exposure = exposure_for_breadth(breadth)
    # Portfolio-level brake: after a 10% equity drawdown, halve the book
    # so the 25% max-drawdown guardrail stays far away.
    if peak_equity > 0 and state.equity < peak_equity * 0.90:
        exposure *= 0.5
    if elapsed == 0 and state.warmup_bars == 0:
        exposure *= 0.5  # one bar of history: start at half size

    ranked = sorted(
        (s for s in universe
         if scores[s] > 0 and banned_until.get(s, -1) <= elapsed),
        key=lambda s: (-scores[s], s),
    )[:BASKET]
    weights = target_weights(ranked, scores, exposure)

    # Exit names that fell out of the basket; trim names far overweight.
    for symbol in sorted(state.positions):
        if symbol in exiting:
            continue
        if symbol not in weights:
            if sell_all(state, orders, symbol):
                exiting.add(symbol)
                if symbol in tracks:
                    tracks[symbol].peak_return = 0.0
        else:
            held = state.positions[symbol]
            value = state.value(symbol, held.qty)
            target_value = state.equity * weights[symbol]
            if value > target_value * 1.35 + state.equity * 0.02:
                qty = int(held.qty * (1.0 - target_value / value))
                if qty > 0 and len(orders) < state.hello["caps"]["max_orders_per_bar"]:
                    orders.append({
                        "side": "sell", "symbol": symbol, "qty": qty,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })

    if place_buys(state, orders, weights, exiting) and weights:
        pending_buys = weights
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
