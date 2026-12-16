"""Solana hourly bars bot: momentum rotation with a drawdown brake.

72 hourly bars, 7 assets, long-only. Every 4 bars rank assets by blended
3h/12h momentum, hold the top two while their momentum is positive,
otherwise sit in cash. A 12% equity drawdown forces a 12-bar cash pause.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HISTORY = {}
PEAK_EQUITY = [0]
COOLDOWN_UNTIL = [-1]
REBALANCE_EVERY = 4
TARGET_WEIGHT_BPS = 4500
STOP_LOSS_BPS = 800


def remember(state, batch):
    for bar in batch["bars"]:
        closes = HISTORY.setdefault(bar["symbol"], [])
        closes.append(int(bar["c"]))
        if len(closes) > 40:
            del closes[:-40]


def momentum(symbol):
    closes = HISTORY.get(symbol, [])
    if len(closes) < 4 or closes[-1] <= 0:
        return None
    fast = closes[-1] / closes[-4] - 1.0
    slow_ref = closes[-13] if len(closes) >= 13 else closes[0]
    slow = closes[-1] / slow_ref - 1.0 if slow_ref > 0 else 0.0
    return 0.6 * fast + 0.4 * slow


def ranked_symbols(state):
    scored = []
    for symbol in sorted(state.symbols):
        score = momentum(symbol)
        if score is not None:
            scored.append((score, symbol))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def on_batch(state, batch):
    remember(state, batch)
    if state.warming_up:
        return []
    if state.equity > PEAK_EQUITY[0]:
        PEAK_EQUITY[0] = state.equity
    orders = []
    cap = state.hello["caps"]["max_orders_per_bar"]

    # Drawdown brake: flatten and pause rather than ride a slide.
    if PEAK_EQUITY[0] > 0 and state.equity * 10000 < PEAK_EQUITY[0] * 8800:
        COOLDOWN_UNTIL[0] = state.seq + 12
        PEAK_EQUITY[0] = state.equity
    if state.seq < COOLDOWN_UNTIL[0]:
        for symbol in sorted(state.positions):
            holding = state.positions[symbol]
            if holding.qty > 0 and len(orders) < cap:
                orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                               "max_slippage_bps": 300})
        return orders

    # Per-position stop loss versus recorded cost.
    stopped = set()
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        worth = state.value(symbol, holding.qty)
        if holding.cost > 0 and worth * 10000 < holding.cost * (10000 - STOP_LOSS_BPS):
            if len(orders) < cap:
                orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                               "max_slippage_bps": 300})
                stopped.add(symbol)
    if orders:
        return orders

    if state.seq % REBALANCE_EVERY != 0:
        return []

    # Late-window guard: stop opening fresh risk in the final 3 bars.
    if state.hello.get("bars") and state.seq >= int(state.hello["bars"]) - 3:
        return []
    ranking = ranked_symbols(state)
    if not ranking:
        # No history yet: start diversified in the two steadiest names present.
        starters = [s for s in ("SOL", "JITOSOL", "WETH") if s in state.symbols][:2]
        targets = starters
    else:
        targets = [symbol for score, symbol in ranking[:2] if score > 0.0]

    # Sell anything that fell out of the target set.
    for symbol in sorted(state.positions):
        if symbol not in targets and state.positions[symbol].qty > 0 and len(orders) < cap:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty, "max_slippage_bps": 300})
    if orders:
        return orders  # buys next rebalance, funded by settled cash

    cash = state.cash
    for symbol in targets:
        if len(orders) >= cap:
            break
        held_value = 0
        if symbol in state.positions:
            held_value = state.value(symbol, state.positions[symbol].qty)
        want = state.equity * TARGET_WEIGHT_BPS // 10000 - held_value
        room = state.weight_room(symbol)
        spend = min(want, room, cash * 98 // 100)
        if spend > state.equity // 200:  # skip dust-sized top-ups
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend, "max_slippage_bps": 300})
            cash -= spend
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
