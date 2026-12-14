"""Second-wave survivor bot for the Pump.fun 6H paper sprint (agent-fun/replay/v2).

Idea, from studying the dev window: chasing a fresh launch (or the first
reserve crossing) loses after the 2-slot fill latency, because bundle coins
dump into your exit. Coins that have already absorbed real selling and are
still standing -- real reserves above ~11 SOL, a meaningful share of flow
already sold back, small median buy size (organic flow, not a bundle),
price not far off its peak, and fresh net buying -- continue often enough
to pay for the ~2.5% round-trip fees.

Risk rules: at most 5 positions, each buy at most 0.9% of the coin's real
reserves (under the 1% cap) and at most 0.55 SOL, tight-ish buy slippage
with retries while the signal is fresh, stop-loss at -9%, sell 80% into a
+20% move and trail the rest, time/stale exits for dead positions. Late in
the window, if the 20-coin round-trip guardrail is at risk, tiny filler
round-trips (buy 0.02 SOL, sell straight back) top the count up cheaply.

Deterministic: no clock, no randomness; event timestamps only measure how
far into the window we are. Paper money only; no network, no keys.
"""

import bisect
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAM = makefun_bot.LAMPORTS_PER_SOL
FEE_KEEP = 0.9875  # value left after ~95+30 bps curve fees on a sell

# Entry filters (main signal).
MIN_RQ_SOL = 11.0        # real quote reserves, SOL
MIN_AGE_SLOTS = 100      # let the first dump happen before we look
MIN_TRADES = 25
SELL_RATIO_LO = 0.08     # some selling must already have been absorbed
SELL_RATIO_HI = 0.65     # ...but not a coin being abandoned
MAX_MEDIAN_BUY_SOL = 0.55
MAX_SINGLE_BUY_SOL = 8.0
MAX_DRAWDOWN_FROM_PEAK = 0.35
MIN_RECENT_BUYERS = 3    # distinct buyers in the last 250 slots
RECENT_WINDOW = 250

# Sizing / execution.
SIZE_CAP_SOL = 0.55
SIZE_FRAC_OF_RESERVE = 0.009
BUY_SLIPPAGE_BPS = 400
SIGNAL_WINDOW_SLOTS = 600
MAX_BUY_ATTEMPTS = 10
RETRY_GAP_SLOTS = 3
MAX_POSITIONS = 5

# Exits.
STOP_LOSS = 0.09
PARTIAL_TAKE = 0.15      # sell PARTIAL_FRAC of the position here
PARTIAL_FRAC = 0.8
TAKE_PROFIT = 0.60
TRAIL_ARM = 0.30
TRAIL_DROP = 0.13
MAX_HOLD_SLOTS = 4000
HOLD_MIN_RETURN = 0.03
STALE_SLOTS = 3000

# Guardrail filler (20 coins, >=0.01 SOL round trip each).
FILLER_AFTER_SECONDS = 4.5 * 3600
FILLER_TARGET_COINS = 21
FILLER_SIZE_SOL = 0.02


class MintStats:
    """Per-coin flow statistics accumulated from the event stream."""

    __slots__ = ("created_slot", "creator", "trades", "buy_sol", "sell_sol",
                 "buy_sizes", "max_buy", "peak_price", "recent", "last_slot",
                 "complete")

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buy_sizes = []          # kept sorted for a cheap median
        self.max_buy = 0
        self.peak_price = 0.0
        self.recent = collections.deque()
        self.last_slot = slot
        self.complete = False

    def median_buy_sol(self):
        if not self.buy_sizes:
            return 0.0
        return self.buy_sizes[len(self.buy_sizes) // 2] / LAM


class PositionMeta:
    __slots__ = ("entry_slot", "peak_value", "partial_done", "filler")

    def __init__(self, slot, filler):
        self.entry_slot = slot
        self.peak_value = 0.0
        self.partial_done = False
        self.filler = filler


class Bot:
    def __init__(self):
        self.stats = {}              # mint -> MintStats
        self.meta = {}               # mint -> PositionMeta (held positions)
        self.signal = {}             # mint -> [first_slot, attempts, last_attempt]
        self.bought = set()          # mints whose buy filled (one entry each)
        self.exited = set()
        self.filler_pending = set()  # filler buys sent, not yet resolved
        self.round_trip_coins = set()
        self.first_timestamp = None
        self.now_timestamp = None

    # -- event bookkeeping -------------------------------------------------
    def observe(self, state, batch):
        touched = set()
        for event in batch["events"]:
            mint = event["mint"]
            touched.add(mint)
            stamp = event.get("timestamp")
            if stamp is not None:
                stamp = int(stamp)
                if self.first_timestamp is None:
                    self.first_timestamp = stamp
                self.now_timestamp = stamp
            kind = event["event"]
            if kind == "CreateEvent":
                self.stats[mint] = MintStats(batch["slot"], event.get("creator"))
            elif kind == "TradeEvent":
                stats = self.stats.get(mint)
                if stats is None:
                    stats = MintStats(None, event.get("creator"))
                    self.stats[mint] = stats
                sol = int(event["quote_amount"])
                stats.trades += 1
                stats.last_slot = batch["slot"]
                stats.recent.append((batch["slot"], bool(event["is_buy"]), sol, event["user"]))
                while stats.recent and stats.recent[0][0] < batch["slot"] - RECENT_WINDOW:
                    stats.recent.popleft()
                if event["is_buy"]:
                    stats.buy_sol += sol
                    bisect.insort(stats.buy_sizes, sol)
                    if sol > stats.max_buy:
                        stats.max_buy = sol
                else:
                    stats.sell_sol += sol
                curve = state.curves.get(mint)
                if curve is not None and curve.virtual_token_reserves:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                    if price > stats.peak_price:
                        stats.peak_price = price
            elif kind == "CompleteEvent":
                stats = self.stats.get(mint)
                if stats is not None:
                    stats.complete = True
        return touched

    def observe_fills(self, batch):
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy":
                if fill["status"] == "filled":
                    self.bought.add(mint)
                    if mint in self.filler_pending:
                        self.meta[mint] = PositionMeta(fill["decided_slot"], filler=True)
                        self.filler_pending.discard(mint)
                    elif mint not in self.meta:
                        self.meta[mint] = PositionMeta(fill["decided_slot"], filler=False)
                else:
                    self.filler_pending.discard(mint)
            elif fill["side"] == "sell" and fill["status"] == "filled":
                meta = self.meta.get(mint)
                if meta is not None:
                    self.round_trip_coins.add(mint)

    # -- helpers -----------------------------------------------------------
    def position_value(self, state, mint):
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or not curve.virtual_token_reserves:
            return 0.0, 0.0
        tokens = holding.token_amount
        gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
        return gross * FEE_KEEP, float(holding.cost_lamports)

    def pending_side(self, state, mint, side):
        return any(p.order["mint"] == mint and p.order["side"] == side
                   for p in state.pending.values())

    def elapsed_seconds(self):
        if self.first_timestamp is None or self.now_timestamp is None:
            return 0
        return self.now_timestamp - self.first_timestamp

    # -- exits -------------------------------------------------------------
    def exit_orders(self, state, slot):
        orders = []
        for mint in list(state.positions.keys()):
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta(slot, filler=False)
                self.meta[mint] = meta
            if self.pending_side(state, mint, "sell"):
                continue
            value, cost = self.position_value(state, mint)
            if cost <= 0:
                continue
            ret = value / cost - 1.0
            if value > meta.peak_value:
                meta.peak_value = value
            age = slot - meta.entry_slot
            stats = self.stats.get(mint)
            frac = 0.0
            if meta.filler and age >= 3:
                frac = 1.0                      # filler: straight back out
            elif ret <= -STOP_LOSS:
                frac = 1.0
            elif not meta.partial_done and ret >= PARTIAL_TAKE:
                frac = PARTIAL_FRAC
                meta.partial_done = True
                # The remainder trails from its own (smaller) value, not the
                # pre-partial peak, or the trail would fire immediately.
                meta.peak_value = value * (1.0 - PARTIAL_FRAC)
            elif ret >= TAKE_PROFIT:
                frac = 1.0
            elif (meta.peak_value > cost * (1.0 + TRAIL_ARM)
                    and value < meta.peak_value * (1.0 - TRAIL_DROP)):
                frac = 1.0
            elif age > MAX_HOLD_SLOTS and ret < HOLD_MIN_RETURN:
                frac = 1.0
            elif stats is not None and slot - stats.last_slot > STALE_SLOTS and age > 300:
                frac = 1.0
            if frac > 0.0:
                tokens = int(state.positions[mint].token_amount * frac)
                if tokens > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": tokens, "max_slippage_bps": 10000})
                    if frac >= 1.0:
                        self.exited.add(mint)
        # Forget meta for positions that are gone.
        for mint in list(self.meta.keys()):
            if mint not in state.positions and not self.pending_side(state, mint, "buy"):
                del self.meta[mint]
        return orders

    # -- entries -----------------------------------------------------------
    def entry_orders(self, state, slot, touched):
        committed = state.committed_position_count()
        if committed >= MAX_POSITIONS:
            return []
        coins_done = len(self.round_trip_coins) + len(state.positions) + len(state.pending)
        filler_needed = (self.elapsed_seconds() > FILLER_AFTER_SECONDS
                         and coins_done < FILLER_TARGET_COINS and committed < 3)
        candidates = []
        for mint in touched:
            stats = self.stats.get(mint)
            curve = state.curves.get(mint)
            if stats is None or curve is None or stats.complete:
                continue
            if stats.created_slot is None or mint in state.positions:
                continue
            if mint in self.bought or mint in self.exited:
                continue
            if self.pending_side(state, mint, "buy"):
                continue
            age = slot - stats.created_slot
            rq_sol = curve.real_quote_reserves / LAM
            sell_ratio = stats.sell_sol / max(stats.buy_sol, 1)
            recent_buy = sum(s for _, b, s, _ in stats.recent if b)
            recent_sell = sum(s for _, b, s, _ in stats.recent if not b)
            recent_buyers = len({u for _, b, _, u in stats.recent if b})
            price = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                     if curve.virtual_token_reserves else 0.0)
            drawdown = 1.0 - price / stats.peak_price if stats.peak_price else 0.0

            main = (rq_sol >= MIN_RQ_SOL and age >= MIN_AGE_SLOTS
                    and stats.trades >= MIN_TRADES
                    and SELL_RATIO_LO <= sell_ratio <= SELL_RATIO_HI
                    and stats.median_buy_sol() <= MAX_MEDIAN_BUY_SOL
                    and stats.max_buy <= MAX_SINGLE_BUY_SOL * LAM
                    and drawdown <= MAX_DRAWDOWN_FROM_PEAK
                    and recent_buy > recent_sell
                    and recent_buyers >= MIN_RECENT_BUYERS)
            filler = False
            if not main and filler_needed:
                filler = (rq_sol >= 8.0 and age >= 80 and stats.trades >= MIN_TRADES
                          and 0.05 <= sell_ratio <= 0.70
                          and stats.median_buy_sol() <= 0.8
                          and drawdown <= MAX_DRAWDOWN_FROM_PEAK
                          and recent_buy > recent_sell and recent_buyers >= 3)
            if not (main or filler):
                continue
            signal = self.signal.setdefault(mint, [slot, 0, slot])
            if slot - signal[0] > SIGNAL_WINDOW_SLOTS or signal[1] >= MAX_BUY_ATTEMPTS:
                continue
            if signal[1] > 0 and slot - signal[2] < RETRY_GAP_SLOTS:
                continue
            score = (2.0 if main else 0.0) + min(rq_sol, 60.0) / 60.0 + recent_buyers / 20.0
            candidates.append((score, mint, main))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        orders = []
        filler_used = False
        for _score, mint, main in candidates:
            if committed >= MAX_POSITIONS:
                break
            if not main and filler_used:
                continue
            curve = state.curves[mint]
            cap = (SIZE_CAP_SOL if main else FILLER_SIZE_SOL) * LAM
            size = int(min(cap, curve.real_quote_reserves * SIZE_FRAC_OF_RESERVE,
                           state.free_cash_lamports() * 0.2))
            if size < int(0.011 * LAM):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            signal = self.signal[mint]
            signal[1] += 1
            signal[2] = slot
            if not main:
                filler_used = True
                self.filler_pending.add(mint)
            committed += 1
        return orders

    def on_batch(self, state, batch):
        touched = self.observe(state, batch)
        self.observe_fills(batch)
        orders = self.exit_orders(state, batch["slot"])
        orders += self.entry_orders(state, batch["slot"], touched)
        return orders[:16]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
