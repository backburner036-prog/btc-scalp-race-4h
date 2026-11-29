"""BTC scalp race bot: an EMA(8) slice grid on cbBTC/USDC 1-minute bars.

Idea (found by sweeping the published dev window offline): 1-minute cbBTC
closes mean-revert around a fast EMA while the day drifts up, but a full-size
round trip costs ~40 bps in the dev window (4 bps fee + 2 bps slippage +
~16 bps of pool impact per leg), so big frequent trades lose. The fix is
small $100 slices: at $100 the impact is ~2 bps a leg, a round trip ~15 bps,
and a 14/22 bps band around EMA(11) is wide enough to clear that cost on the
oscillation while the slices stay long enough to catch the drift.

Rules, decided on each bar's close and filled at the next bar's open:
  - EMA(11) of closes, seeded as the mean of the first 11 closes.
  - Flat: buy the first $100 slice as soon as the EMA is seeded.
  - Buy $100 more whenever the close is at least 14 bps below the EMA
    (a dip), while cash remains.
  - Sell one $100 slice whenever the close is at least 22 bps above the
    EMA (a rip), while at least $200 of position remains.
  - Pace keeper: if fewer than 3 of our orders went out in the last
    180 bars, the sell band tightens to 6 bps, so a quiet stretch still
    turns slices over instead of sitting on them.
  - One order per reply, max slippage 100 bps, never more than the cash
    on hand. No network, no wall clock, no randomness: the same bars
    always give the same orders.

Protocol: agent-fun/bars-replay/v1, spoken through the kit's Python shim
(vendor/makefun_bars.py, a byte-identical copy of sdk/makefun_bars.py).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

EMA_SPAN = 11
BUY_BAND_BPS = 14
SELL_BAND_BPS = 22
SELL_BAND_QUIET_BPS = 6
QUIET_WINDOW_BARS = 180
QUIET_MAX_TRADES = 3
SLICE_QUOTE_UNITS = 100_000_000  # $100, the minimum buy notional
SELL_MIN_POSITION_QUOTE_UNITS = 200_000_000  # keep at least ~$100 in
MAX_SLIPPAGE_BPS = 100


class GridBot:
    """The strategy state: one EMA plus the bars of our recent orders."""

    def __init__(self):
        self.warm = []
        self.ema = None
        self.order_bars = []

    def update_ema(self, close):
        """Step EMA(8) with a new close (raw price units, float64)."""
        if self.ema is not None:
            self.ema += (2.0 / (EMA_SPAN + 1)) * (close - self.ema)
            return
        self.warm.append(close)
        if len(self.warm) == EMA_SPAN:
            self.ema = sum(self.warm) / EMA_SPAN

    def recent_trades(self, seq):
        """Orders we sent in the last QUIET_WINDOW_BARS batches."""
        cutoff = seq - QUIET_WINDOW_BARS
        self.order_bars = [b for b in self.order_bars if b > cutoff]
        return len(self.order_bars)

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self.update_ema(float(int(bar["c"])))
        if state.warming_up or self.ema is None:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        pos_value = state.value(SYMBOL, held_qty) if held_qty else 0
        sell_band = SELL_BAND_BPS
        if self.recent_trades(state.seq) < QUIET_MAX_TRADES:
            sell_band = SELL_BAND_QUIET_BPS
        order = None
        if held_qty == 0:
            if state.cash >= SLICE_QUOTE_UNITS:
                order = {"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": SLICE_QUOTE_UNITS,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}
        elif close <= self.ema * (1.0 - BUY_BAND_BPS / 10000.0):
            if state.cash >= SLICE_QUOTE_UNITS:
                order = {"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": SLICE_QUOTE_UNITS,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}
        elif close >= self.ema * (1.0 + sell_band / 10000.0):
            if pos_value >= SELL_MIN_POSITION_QUOTE_UNITS:
                qty = self.slice_qty(state, close)
                if qty > 0:
                    if qty >= held_qty:
                        qty = held_qty
                    order = {"side": "sell", "symbol": SYMBOL, "qty": qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}
        if order is not None:
            self.order_bars.append(state.seq)
            return [order]
        return []

    def slice_qty(self, state, close):
        """Quantity of the symbol worth SLICE_QUOTE_UNITS at `close`.

        Rounded up, so the slice is worth at least $100 at the latest
        close and clears the minimum notional; the caller caps it at
        the quantity held.
        """
        info = state.symbols[SYMBOL]
        quote_scale = state.hello["capital"]["quote_scale"]
        numerator = SLICE_QUOTE_UNITS * 10 ** (info["qty_scale"] + info["price_scale"])
        denominator = close * 10 ** quote_scale
        return -(-numerator // denominator)


def main():
    bot = GridBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
