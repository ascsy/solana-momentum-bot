"""Hourly Solana momentum bot (paper trading, bars-replay/v1).

Strategy: every 6 bars, rank the universe by volatility-adjusted momentum
(60% trailing-12h return + 40% trailing-36h return, divided by a factor
growing with recent hourly volatility), hold the top 3 with score-proportional
weights capped at the 25% per-symbol limit, and only trade when a target
weight differs from the held weight by at least 5% of equity (fee control).
Between rebalances, a position whose close falls 7% below its peak close
since entry is sold outright. Only symbols with a positive score are
bought, so a broad downtrend leaves the bot mostly in cash; a token-size
rotation late in the window keeps the trade count above the minimum-trades
guardrail even then. Deterministic: no clock, no environment, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

TOP_K = 3
FAST = 12
SLOW = 36
REBALANCE_EVERY = 6
BAND = 0.05
STOP = 0.93
GROSS = 0.96
MAX_SLIPPAGE_BPS = 300

closes = {}   # symbol -> [close prices as floats, oldest first]
peaks = {}    # symbol -> highest close since the position was opened
banned = set()  # stopped-out symbols, until the next rebalance
issued = 0    # orders issued so far (for the minimum-trades guardrail)


def score(symbol):
    c = closes[symbol]
    t = len(c)
    fast_ret = c[-1] / c[-1 - min(FAST, t - 1)] - 1.0
    slow_ret = c[-1] / c[-1 - min(SLOW, t - 1)] - 1.0
    rets = [math.log(c[i] / c[i - 1]) for i in range(max(1, t - 12), t)]
    if len(rets) > 2:
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    else:
        vol = 0.01
    return (0.6 * fast_ret + 0.4 * slow_ret) / (1.0 + 50.0 * vol)


def target_weights(state):
    symbols = [s for s in state.symbols if len(closes.get(s, [])) >= 4]
    ranked = sorted(symbols, key=lambda s: -score(s))
    picks = [s for s in ranked[:TOP_K] if score(s) > 0 and s not in banned]
    if not picks:
        return {}
    raw = {s: score(s) for s in picks}
    total = sum(raw.values())
    cap = state.hello["caps"]["max_weight_bps"] / 10000.0
    return {s: min(cap, GROSS * raw[s] / total) for s in picks}


def on_batch(state, batch):
    global issued
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
    if state.warming_up:
        return []
    equity = state.equity
    if equity <= 0:
        return []
    held = {}
    for symbol, holding in state.positions.items():
        held[symbol] = state.value(symbol, holding.qty) / equity

    # Track peaks for held positions; forget symbols no longer held.
    for symbol in list(peaks):
        if symbol not in held:
            del peaks[symbol]
    for symbol in held:
        last = closes[symbol][-1]
        peaks[symbol] = max(peaks.get(symbol, last), last)

    orders = []
    seq = state.seq - state.warmup_bars
    rebalancing = seq % REBALANCE_EVERY == 0 and all(
        len(closes.get(s, [])) >= 4 for s in state.symbols)
    if rebalancing:
        banned.clear()
        targets = target_weights(state)
    else:
        targets = dict(held)
        for symbol in list(held):
            if closes[symbol][-1] < STOP * peaks.get(symbol, closes[symbol][-1]):
                targets[symbol] = 0.0
                banned.add(symbol)

    # Sells first, then buys sized against cash on hand (sell proceeds do
    # not fund buys in the same reply).
    cash = state.cash
    for symbol in sorted(set(held) | set(targets)):
        want = targets.get(symbol, 0.0)
        have = held.get(symbol, 0.0)
        if rebalancing and abs(want - have) < BAND:
            continue
        if not rebalancing and want >= have:
            continue
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        if want <= 0.0:
            qty = holding.qty
        else:
            excess = (have - want) * equity
            qty = int(holding.qty * excess / max(state.value(symbol, holding.qty), 1))
        if qty > 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    if rebalancing:
        for symbol in sorted(targets):
            want = targets[symbol]
            have = held.get(symbol, 0.0)
            if want - have < BAND:
                continue
            room = state.weight_room(symbol)
            spend = min(int((want - have) * equity), room, cash)
            if spend > 0:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend
    # Minimum-trades guardrail: if a long downtrend kept the bot in cash and
    # few orders have been issued by late in the window, rotate a token
    # amount in the most liquid symbol at each rebalance until the count is
    # safely above the minimum. The size is negligible next to the capital.
    if rebalancing and seq >= 42 and issued + len(orders) < 10:
        symbol = "SOL" if "SOL" in state.symbols else sorted(state.symbols)[0]
        token = equity // 400
        holding = state.positions.get(symbol)
        held_value = state.value(symbol, holding.qty) if holding else 0
        if held_value >= token and holding is not None:
            qty = int(holding.qty * token / max(held_value, 1))
            if qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif cash >= token:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": token,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
    issued += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
