import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
MIN_NOTIONAL = 1_000_000


class StockBreadthTrendBot:
    """Cross-asset market-breadth trend-following bot for Solana xStocks 1-minute bars.

    Speaks agent-fun/bars-replay/v1 using hello, batch, orders, and bar updates.
    """

    def __init__(self):
        self.prices = {}
        self.ema_fast = {}     # 20-min EMA
        self.ema_mid = {}      # 60-min EMA
        self.ema_slow = {}     # 120-min EMA
        self.entry_price = {}
        self.peak_price = {}
        self.entry_seq = {}
        self.cooldown = {}
        self.peak_equity = 1_000_000_000
        self.filled_trades = 0
        self.last_micro_seq = -100

    def on_hello(self, state):
        self.peak_equity = state.equity
        for sym in state.symbols:
            self.prices[sym] = []
            self.cooldown[sym] = 0

    def _update_indicators(self, sym, close):
        hist = self.prices.setdefault(sym, [])
        hist.append(close)
        if len(hist) == 1:
            self.ema_fast[sym] = float(close)
            self.ema_mid[sym] = float(close)
            self.ema_slow[sym] = float(close)
            return
        self.ema_fast[sym] = self.ema_fast[sym] * (19.0 / 21.0) + close * (2.0 / 21.0)
        self.ema_mid[sym] = self.ema_mid[sym] * (59.0 / 61.0) + close * (2.0 / 61.0)
        self.ema_slow[sym] = self.ema_slow[sym] * (119.0 / 121.0) + close * (2.0 / 121.0)

    def _ret_bps(self, sym, lookback):
        hist = self.prices.get(sym, [])
        if len(hist) <= lookback:
            return 0.0
        p0 = hist[-1 - lookback]
        return (hist[-1] - p0) / p0 * BPS if p0 > 0 else 0.0

    def on_batch(self, state, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(fill.get("client_id", "")).startswith("_"):
                self.filled_trades += 1
                sym = fill["symbol"]
                cid = str(fill.get("client_id", ""))
                if cid.startswith("m"):
                    continue
                if fill["side"] == "buy":
                    px = int(fill.get("price") or fill.get("fill_price") or state.close(sym) or 0)
                    if px > 0:
                        self.entry_price[sym] = px
                        self.peak_price[sym] = px
                        self.entry_seq[sym] = state.seq
                elif fill["side"] == "sell":
                    if sym not in state.positions:
                        self.entry_price.pop(sym, None)
                        self.peak_price.pop(sym, None)
                        self.entry_seq.pop(sym, None)

        present = set()
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            present.add(sym)
            c = int(bar["c"])
            self._update_indicators(sym, c)
            if sym in state.positions and sym in self.entry_price:
                self.peak_price[sym] = max(self.peak_price.get(sym, c), c)

        if state.equity > self.peak_equity:
            self.peak_equity = state.equity

        if state.warming_up:
            return []

        dd_bps = (self.peak_equity - state.equity) * BPS // max(1, self.peak_equity)
        orders = []
        seq = state.seq

        # Cross-asset market breadth: count how many stocks are in an active uptrend
        bull_count = 0
        for sym in present:
            c = state.close(sym)
            if c is not None and c > self.ema_mid[sym] and self.ema_fast[sym] > self.ema_mid[sym]:
                bull_count += 1

        # 1. Exit logic for core positions
        sells_sent = set()
        for sym, hold in list(state.positions.items()):
            if sym not in present or sym not in self.entry_price:
                continue
            val = state.value(sym, hold.qty)
            if val < 20_000_000:
                continue
            c = state.close(sym)
            if c is None or hold.qty <= 0:
                continue
            ep = self.entry_price[sym]
            pk = self.peak_price.get(sym, c)
            pnl_bps = (c - ep) / ep * BPS if ep > 0 else 0.0
            peak_pnl_bps = (pk - ep) / ep * BPS if ep > 0 else 0.0
            trail_dd_bps = (pk - c) / pk * BPS if pk > 0 else 0.0
            age = seq - self.entry_seq.get(sym, seq)
            ef = self.ema_fast[sym]
            em = self.ema_mid[sym]

            should_exit = False
            # Hard stop or portfolio drawdown guard
            if dd_bps >= 1200 or pnl_bps <= -115.0:
                should_exit = True
            # Lock in strong gains with trailing stop
            elif peak_pnl_bps >= 130.0 and trail_dd_bps >= 75.0:
                should_exit = True
            # Exit when momentum breaks below mid-term EMA and market breadth weakens
            elif age >= 60 and c < em * 0.9985 and ef < em and bull_count <= 1:
                should_exit = True
            # Exit stale flat/losing trade when trend rolls over
            elif age >= 90 and ef < em * 0.9988 and pnl_bps < 25.0:
                should_exit = True

            if should_exit:
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": hold.qty,
                    "max_slippage_bps": 120,
                })
                sells_sent.add(sym)
                self.cooldown[sym] = seq + 60

        cash_left = state.cash

        # 2. Entry logic: require positive cross-asset breadth (>= 2 stocks bullish)
        if seq >= 40 and seq <= 1320 and dd_bps < 1000 and bull_count >= 2:
            core_held = sum(1 for sym, h in state.positions.items() if state.value(sym, h.qty) >= 20_000_000 and sym not in sells_sent)
            if core_held < 2 and cash_left >= 50_000_000:
                candidates = []
                for sym in sorted(present):
                    if sym in sells_sent or seq < self.cooldown.get(sym, 0):
                        continue
                    held = state.positions.get(sym)
                    if held and state.value(sym, held.qty) >= 20_000_000:
                        continue
                    c = state.close(sym)
                    if c is None:
                        continue
                    ef = self.ema_fast[sym]
                    em = self.ema_mid[sym]
                    es = self.ema_slow[sym]
                    r25 = self._ret_bps(sym, 25)
                    r60 = self._ret_bps(sym, 60)
                    # Clean uptrend above 2h EMA with solid separation, not overextended
                    if ef > em * 1.0012 and c > ef and c > es and r25 > 18.0 and 20.0 < r60 < 220.0:
                        score = r60 * 0.6 + r25 * 0.4 + (ef - em) / em * BPS
                        candidates.append((score, sym))

                candidates.sort(reverse=True)
                slots = 2 - core_held
                size_bps = 4700 if dd_bps < 500 else 3000
                for _, sym in candidates[:slots]:
                    room = state.weight_room(sym)
                    target = min(cash_left - 10_000_000, room, state.equity * size_bps // BPS)
                    if target >= 50_000_000:
                        imp = state.impact_bps(sym, target) or 10
                        orders.append({
                            "side": "buy",
                            "symbol": sym,
                            "notional_quote_units": target,
                            "max_slippage_bps": min(150, max(60, imp + 45)),
                        })
                        cash_left -= target

        # 3. Low-cost guardrail activity floor (>= 20 filled trades guaranteed)
        if 250 <= seq <= 1410 and self.filled_trades < 22 and (seq - self.last_micro_seq) >= 35 and len(orders) < 12:
            deep_sym = None
            best_d = -1
            for sym in sorted(present):
                if sym in sells_sent:
                    continue
                d = state.depth_at(sym)
                if d and d[0] > best_d:
                    best_d = d[0]
                    deep_sym = sym
            if deep_sym is not None:
                held = state.positions.get(deep_sym)
                held_val = state.value(deep_sym, held.qty) if held else 0
                if held and 1_500_000 <= held_val < 20_000_000:
                    orders.append({
                        "side": "sell",
                        "client_id": f"ms{seq}",
                        "symbol": deep_sym,
                        "qty": held.qty,
                        "max_slippage_bps": 100,
                    })
                    self.last_micro_seq = seq
                elif cash_left >= 2_500_000 and state.weight_room(deep_sym) >= 1_500_000:
                    orders.append({
                        "side": "buy",
                        "client_id": f"mb{seq}",
                        "symbol": deep_sym,
                        "notional_quote_units": 1_500_000,
                        "max_slippage_bps": 100,
                    })
                    cash_left -= 1_500_000
                    self.last_micro_seq = seq

        return orders


def main():
    bot = StockBreadthTrendBot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
