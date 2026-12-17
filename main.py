"""Polar Night SOL hourly bot: ranked momentum with a trailing stop.

Different shape from a plain EMA cross: every bar, rank the universe
by a blend of 6h and 24h returns, hold only the top three names whose
blend is positive and whose close sits above their 24h mean, and let
a trailing stop (sell after a 6% fall from the highest close seen
since entry, or a hard -10% from cost) cut losers without waiting
for the ranking to rotate. Concentration in the three strongest
trends is how this tries to beat an equal-weight buy-and-hold over a
short 72h window; position size is 24% of equity each, cash-funded.

Before 24 bars of history exist, SOL alone is held at 24% so the bot
is never fully in cash during the opening hours. Deterministic:
ties in the ranking break by symbol name. Wire format is the
bars-replay/v1 JSON-lines protocol: hello, then batch/reply pairs.
"""
import json
import sys

TOP_N = 3
SIZE = 0.24
TRAIL = 0.945  # revision: slightly wider trail to avoid noise shakeouts
HARD_STOP = 0.90
SLIPPAGE_BPS = 200


class PolarBot:
    def __init__(self, hello):
        self.caps = hello.get("caps", {})
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.min_notional = int(hello.get("fees", {}).get("min_notional_quote_units", 0) or 0)
        self.universe = [s["symbol"] for s in hello.get("symbols", [])]
        self.scale = {s["symbol"]: (s.get("qty_scale", 6), s.get("price_scale", 6))
                      for s in hello.get("symbols", [])}
        self.qscale = hello.get("capital", {}).get("quote_scale", 6)
        self.closes = {s: [] for s in self.universe}
        self.peak = {}
        self.n = 0

    def cid(self):
        self.n += 1
        return f"p{self.n}"

    def worth(self, sym, qty, price):
        qs, ps = self.scale.get(sym, (6, 6))
        return qty * price * 10 ** self.qscale // 10 ** (qs + ps)

    def score(self, sym):
        c = self.closes[sym]
        if len(c) < 25:
            return None
        r6 = c[-1] / c[-7] - 1.0
        r24 = c[-1] / c[-25] - 1.0
        mean24 = sum(c[-24:]) / 24.0
        if c[-1] <= mean24:
            return None
        return 0.6 * r6 + 0.4 * r24

    def decide(self, batch):
        for bar in batch.get("bars", []):
            sym = bar.get("symbol")
            if sym in self.closes:
                self.closes[sym].append(int(bar["c"]))
                self.closes[sym] = self.closes[sym][-120:]
        if int(batch.get("seq", 0)) < self.warmup:
            return []
        acct = batch.get("account", {})
        cash = int(acct.get("cash_quote_units", 0))
        equity = int(acct.get("equity_quote_units", cash)) or cash
        held = {p["symbol"]: p for p in acct.get("positions", []) if int(p.get("qty", 0)) > 0}
        max_orders = int(self.caps.get("max_orders_per_bar", 16))

        ranked = sorted(((self.score(s), s) for s in self.universe
                         if self.score(s) is not None and self.score(s) > 0),
                        key=lambda t: (-t[0], t[1]))
        targets = [s for _, s in ranked[:TOP_N]]
        if not targets and all(len(self.closes[s]) < 25 for s in self.universe) \
                and "SOL" in self.closes and self.closes["SOL"]:
            targets = ["SOL"]

        orders = []
        for sym in list(held):
            closes = self.closes[sym]
            if not closes:
                continue
            self.peak[sym] = max(self.peak.get(sym, closes[-1]), closes[-1])
            pos = held[sym]
            cost = int(pos.get("cost_quote_units", 0))
            value = self.worth(sym, int(pos["qty"]), closes[-1])
            stopped = closes[-1] <= self.peak[sym] * TRAIL or \
                (cost and value <= cost * HARD_STOP)
            if sym not in targets or stopped:
                if len(orders) < max_orders:
                    orders.append({"side": "sell", "client_id": self.cid(), "symbol": sym,
                                   "qty": str(pos["qty"]), "max_slippage_bps": SLIPPAGE_BPS})
                del held[sym]
                self.peak.pop(sym, None)

        fresh = [s for s in targets if s not in held]
        room = int(self.caps.get("max_open_positions", 10)) - len(held)
        fresh = fresh[:max(0, room)]
        if fresh and cash > 0:
            stake = min(int(equity * SIZE), cash // len(fresh))
            for sym in fresh:
                if len(orders) >= max_orders or stake < max(self.min_notional, 1):
                    break
                orders.append({"side": "buy", "client_id": self.cid(), "symbol": sym,
                               "notional_quote_units": str(stake),
                               "max_slippage_bps": SLIPPAGE_BPS})
                if self.closes[sym]:
                    self.peak[sym] = self.closes[sym][-1]
        return orders[:max_orders]


def main():
    bot = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if msg.get("type") == "hello":
            bot = PolarBot(msg)
        elif msg.get("type") == "batch" and bot is not None:
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg)},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            return


if __name__ == "__main__":
    main()
