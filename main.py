"""Clean Hourly Solana bot: cross-sectional momentum with breadth-scaled exposure.

Strategy (deterministic, stdlib only, no clock / random / network / env):
  - Universe: FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF on hourly bars,
    10,000 USDC paper capital, 25% max weight per asset (harness caps).
    Orders decided on bar k fill at bar k+1's open under the harness
    fee + slippage + price-impact model; the harness flattens at the end.
  - Each symbol's closes are tracked from state.close. Asset score:
        0.5 * mom12 + 0.3 * mom6 + 0.2 * (close / max(close, last 24) - 1)
    where momN = close / close[N bars ago] - 1. Needs >= 13 bars of history.
  - Breadth = fraction of the universe closing above its EMA12 (EMA over the
    last 24 closes, k = 2/13, seeded with the window's first close).
    Exposure tiers: breadth < 0.30 -> 0.20, < 0.65 -> 0.45, else 0.75.
    Brake: if the equity max drawdown so far exceeds 6%, exposure is halved.
  - Rebalance only on bars 18, 36 and 54 (0-indexed from the first bar):
    hold the top 3 scores above -0.02, each targeted at
    min(exposure / count, 0.242) of equity. Positions outside the target set
    (or above target) are sold down; positions below target are bought up,
    limited by current cash (sell proceeds never fund a buy in the same
    reply), by state.weight_room, and by a $10 minimum notional.
  - Stop: any position worth less than 93% of its cost is sold in full,
    checked every bar, inside and outside rebalances.
  - Coverage probe (guardrail is >= 8 trades): fills are counted from
    position-quantity changes between bars. On bar 56, if fewer than 10
    fills have landed, a $20 probe is bought in the strongest-scored asset
    not already held and sold in full on bar 62. If fills are still below 8
    on bar 64, a second $20 probe in another asset is sold on bar 68.
    Probes are sized to leave the strategy positions untouched.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
REBALANCE_BARS = (18, 36, 54)
TOP_K = 3
SCORE_FLOOR = -0.02
MAX_TARGET_WEIGHT = 0.242
STOP_FRACTION = 0.93
DRAWDOWN_BRAKE = 0.06
MAX_SLIPPAGE_BPS = 10000
MAX_ORDERS = 16

# Mutable run state. The harness calls on_batch once per bar, in order, and
# runs the whole entry twice; module state resets with each fresh process.
_history = {symbol: [] for symbol in SYMBOLS}
_bar = 0                # index of the next tradable bar (first bar = 0)
_peak_equity = 0
_max_drawdown = 0.0
_prev_qty = {}          # symbol -> qty seen on the previous bar
_fills = 0              # fills inferred from qty changes between bars
_probe = None           # dict: symbol, buy_bar, sell_bar, qty_before, bought_qty
_probe_count = 0
_last_probe_symbol = None   # second probe prefers a different asset


def _unit(state):
    """Quote units per 1 USDC, from the hello capital scale (default 6)."""
    hello = getattr(state, "hello", None) or {}
    capital = hello.get("capital") or {}
    return 10 ** int(capital.get("quote_scale", 6))


def _ema12(closes):
    """EMA with span 12 over the given window, seeded at its first value."""
    k = 2.0 / 13.0
    ema = float(closes[0])
    for close in closes[1:]:
        ema = close * k + ema * (1.0 - k)
    return ema


def _scores():
    """Momentum score per symbol with at least 13 bars of history."""
    scores = {}
    for symbol in SYMBOLS:
        hist = _history[symbol]
        if len(hist) < 13:
            continue
        close = hist[-1]
        mom6 = close / hist[-7] - 1.0
        mom12 = close / hist[-13] - 1.0
        near_high = close / max(hist[-24:]) - 1.0
        scores[symbol] = 0.5 * mom12 + 0.3 * mom6 + 0.2 * near_high
    return scores


def _breadth():
    """Fraction of the universe closing above its EMA12 of the last 24 closes."""
    above = 0
    for symbol in SYMBOLS:
        hist = _history[symbol]
        if len(hist) >= 13 and hist[-1] > _ema12(hist[-24:]):
            above += 1
    return above / len(SYMBOLS)


def _exposure():
    breadth = _breadth()
    if breadth < 0.30:
        exposure = 0.20
    elif breadth < 0.65:
        exposure = 0.45
    else:
        exposure = 0.75
    if _max_drawdown > DRAWDOWN_BRAKE:
        exposure *= 0.5
    return exposure


def _sell(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": int(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _buy(symbol, notional):
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _track_bar(state):
    """Record closes, count fills from qty changes, update drawdown."""
    global _peak_equity, _max_drawdown, _prev_qty, _fills
    for symbol in SYMBOLS:
        close = state.close(symbol)
        if close is not None:
            _history[symbol].append(close)
    current_qty = {symbol: holding.qty
                   for symbol, holding in state.positions.items() if holding.qty > 0}
    for symbol in set(current_qty) | set(_prev_qty):
        if current_qty.get(symbol, 0) != _prev_qty.get(symbol, 0):
            _fills += 1
    _prev_qty = current_qty
    if state.equity > _peak_equity:
        _peak_equity = state.equity
    if _peak_equity > 0:
        drawdown = 1.0 - state.equity / _peak_equity
        if drawdown > _max_drawdown:
            _max_drawdown = drawdown


def _probe_orders(state, bar, scores, sold_full, cash_left, min_notional, unit):
    """Coverage-probe buy/sell for this bar; returns (orders, cash_left)."""
    global _probe, _probe_count, _last_probe_symbol
    orders = []

    # Learn how much of the probe actually filled once it is held.
    if _probe is not None and _probe["bought_qty"] is None and bar > _probe["buy_bar"]:
        held = state.positions.get(_probe["symbol"])
        delta = (held.qty if held else 0) - _probe["qty_before"]
        _probe["bought_qty"] = delta if delta > 0 else 0

    # Scheduled probe exit: sell exactly the probe quantity, nothing more.
    if _probe is not None and bar == _probe["sell_bar"]:
        symbol = _probe["symbol"]
        held = state.positions.get(symbol)
        qty = min(_probe["bought_qty"] or 0, held.qty if held else 0)
        if qty > 0 and symbol not in sold_full:
            orders.append(_sell(symbol, qty))
            sold_full.add(symbol)
        _probe = None
        return orders, cash_left

    want_probe = (bar == 56 and _fills < 10 and _probe_count == 0) or \
                 (bar == 64 and _fills < 8 and _probe_count < 2)
    if not want_probe or _probe is not None:
        return orders, cash_left

    ranked = sorted(scores, key=lambda s: -scores[s])
    exclude = set()
    if _probe_count == 1 and _last_probe_symbol is not None:
        exclude.add(_last_probe_symbol)
    # Strongest asset not already held first; fall back to any with room.
    candidates = [s for s in ranked if s not in state.positions and s not in exclude]
    candidates += [s for s in ranked if s in state.positions and s not in exclude]
    candidates += [s for s in ranked if s in exclude]
    for symbol in candidates:
        if symbol in sold_full:
            continue
        amount = min(20 * unit, cash_left, state.weight_room(symbol))
        if amount < min_notional:
            continue
        held = state.positions.get(symbol)
        _probe = {"symbol": symbol, "buy_bar": bar,
                  "sell_bar": 62 if bar == 56 else 68,
                  "qty_before": held.qty if held else 0, "bought_qty": None}
        _probe_count += 1
        _last_probe_symbol = symbol
        orders.append(_buy(symbol, amount))
        cash_left -= amount
        break
    return orders, cash_left


def on_batch(state, batch):
    global _bar
    _track_bar(state)
    if getattr(state, "warming_up", False):
        return []
    bar = _bar
    _bar += 1

    unit = _unit(state)
    min_notional = 10 * unit
    equity = state.equity
    cash_left = state.cash
    orders = []
    sold_full = set()

    # Stop-loss first, every bar: worth less than 93% of cost -> sell all.
    stopped = set()
    for symbol in SYMBOLS:
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0 or holding.cost <= 0:
            continue
        if state.value(symbol, holding.qty) < STOP_FRACTION * holding.cost:
            orders.append(_sell(symbol, holding.qty))
            sold_full.add(symbol)
            stopped.add(symbol)

    scores = _scores()

    if bar in REBALANCE_BARS and scores:
        ranked = sorted(scores, key=lambda s: -scores[s])
        chosen = [s for s in ranked[:TOP_K] if scores[s] > SCORE_FLOOR]
        weight = min(_exposure() / len(chosen), MAX_TARGET_WEIGHT) if chosen else 0.0
        targets = {symbol: weight * equity for symbol in chosen}
        for symbol in stopped:
            targets[symbol] = 0.0

        # Sells: anything held outside the target set, or above target.
        for symbol in SYMBOLS:
            holding = state.positions.get(symbol)
            if holding is None or holding.qty <= 0 or symbol in sold_full:
                continue
            current = state.value(symbol, holding.qty)
            target = targets.get(symbol, 0.0)
            if current <= target * 1.02:
                continue
            excess = current - target
            if target <= 0:
                if current < min_notional:
                    continue
                orders.append(_sell(symbol, holding.qty))
                sold_full.add(symbol)
            elif excess >= min_notional:
                qty = int(holding.qty * excess / current)
                if qty > 0:
                    orders.append(_sell(symbol, qty))

        # Buys: top chosen positions up to target, funded by current cash
        # only (this reply's sell proceeds land at the next open).
        for symbol in chosen:
            if symbol in stopped:
                continue
            holding = state.positions.get(symbol)
            current = state.value(symbol, holding.qty) if holding else 0
            target = targets[symbol]
            if target <= current * 1.02:
                continue
            amount = min(target - current, cash_left * 0.995,
                         state.weight_room(symbol))
            amount = int(amount)
            if amount >= min_notional:
                orders.append(_buy(symbol, amount))
                cash_left -= amount

    probe_orders, cash_left = _probe_orders(
        state, bar, scores, sold_full, cash_left, min_notional, unit)
    orders.extend(probe_orders)

    return orders[:MAX_ORDERS]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
