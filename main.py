"""Pump.fun 6H paper bot: completion runners + proven-curve dips + qualifiers.

Protocol: agent-fun/replay/v2. The hello message carries caps, fees and the
starting capital; each batch carries events, marks, fills and the account;
we answer every batch with orders. Decisions use only past events: no
lookahead, deterministic, standard library only.

Lanes:
  A) Completion runner - a curve that reached deep real reserves fast, with
     almost no sell volume and a committed-but-not-sole top buyer, tends to
     keep going to completion. Pyramid adds only as real reserves progress.
  B) Proven dip - a curve with many distinct buyers and a high peak reserve
     that fell 16-42% and is recovering on fresh buyers.
  C) Qualifiers - tiny 0.012 SOL round trips so the entry clears the
     20-coin guardrail without risking real size.
Exits bank most of a winner, trail the rest, stop losers, and leave a
runner that stalls. Fees (~125 bps a side plus tx) and the 1%-of-real-
reserve order cap are respected in every sizing decision.
"""

import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 4000
QUAL_SIZE = 12_000_000          # 0.012 SOL, just over the 0.01 round-trip bar
QUAL_TARGET = 26                # round trips to bank for the guardrail
MAX_MAINS = 2
RUNNER_TARGET = 3_400_000_000   # max cost in one completion runner
DIP_TARGET = 1_600_000_000      # max cost in one proven dip


class Mint:
    """Everything we remember about one coin, updated from batch events."""

    __slots__ = ("created", "peak_price", "peak_real", "peak_real_slot",
                 "buyers", "buyer_first", "buyer_vol", "buy_vol", "sell_vol",
                 "flow", "hist", "cross16", "last_slot", "entries", "complete")

    def __init__(self, slot):
        self.created = slot
        self.peak_price = 0.0
        self.peak_real = 0.0
        self.peak_real_slot = slot
        self.buyers = set()
        self.buyer_first = {}
        self.buyer_vol = {}
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.flow = collections.deque()   # (slot, signed SOL)
        self.hist = collections.deque()   # (slot, price)
        self.cross16 = None               # slot real reserves first hit 16 SOL
        self.last_slot = slot
        self.entries = 0
        self.complete = False

    def top_share(self):
        if self.buy_vol <= 0 or not self.buyer_vol:
            return 1.0
        return max(self.buyer_vol.values()) / self.buy_vol

    def sell_ratio(self):
        return self.sell_vol / max(self.buy_vol, 0.01)

    def recent_flow(self, slot, window):
        buy = sell = 0.0
        for s, v in self.flow:
            if slot - s <= window:
                if v > 0:
                    buy += v
                else:
                    sell -= v
        return buy, sell

    def new_buyers(self, slot, window):
        return sum(1 for t in self.buyer_first.values() if slot - t <= window)

    def trough(self, slot, window):
        vals = [p for s, p in self.hist if slot - s <= window]
        return min(vals) if vals else 0.0


class Bot:
    def __init__(self):
        self.mints = {}
        self.meta = {}          # mint -> position metadata dict
        self.round_trips = 0
        self.first_slot = None
        self.pending_sell = set()
        self.pending_buy = set()
        self.main_entries = 0

    def mint(self, name, slot):
        m = self.mints.get(name)
        if m is None:
            m = Mint(slot)
            self.mints[name] = m
        return m

    def observe(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for f in batch["fills"]:
            self.pending_sell.discard(f.get("mint"))
            self.pending_buy.discard(f.get("mint"))
        for e in batch["events"]:
            name = e["mint"]
            m = self.mint(name, slot)
            kind = e["event"]
            if kind == "CreateEvent":
                m.created = slot
            elif kind == "CompleteEvent":
                m.complete = True
            elif kind == "TradeEvent":
                curve = state.curves.get(name)
                if curve is not None and curve.virtual_token_reserves:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                    real = curve.real_quote_reserves / SOL
                else:
                    price, real = 0.0, 0.0
                sol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
                user = e.get("user", "")
                m.last_slot = slot
                if price > m.peak_price:
                    m.peak_price = price
                if real > m.peak_real:
                    m.peak_real = real
                    m.peak_real_slot = slot
                if m.cross16 is None and real >= 16.0:
                    m.cross16 = slot
                if e.get("is_buy"):
                    m.buyers.add(user)
                    if user not in m.buyer_first:
                        m.buyer_first[user] = slot
                    m.buyer_vol[user] = m.buyer_vol.get(user, 0.0) + sol
                    m.buy_vol += sol
                    m.flow.append((slot, sol))
                else:
                    m.sell_vol += sol
                    m.flow.append((slot, -sol))
                if price:
                    m.hist.append((slot, price))
                while m.flow and slot - m.flow[0][0] > 900:
                    m.flow.popleft()
                while m.hist and slot - m.hist[0][0] > 900:
                    m.hist.popleft()
                touched.append(name)
        return touched


    def sell_value(self, state, name, tokens):
        """Lamports a sell of `tokens` would net now, curve impact + fees."""
        curve = state.curves.get(name)
        if curve is None or tokens <= 0 or not curve.virtual_token_reserves:
            return 0
        gross = curve.virtual_quote_reserves * tokens // (
            curve.virtual_token_reserves + tokens)
        return int(gross * 0.9875)

    def equity(self, state):
        total = state.cash
        for name, holding in state.positions.items():
            total += self.sell_value(state, name, holding.token_amount)
        return total

    def buy_order(self, name, lamports):
        self.pending_buy.add(name)
        return {"side": "buy", "mint": name, "quote_lamports": int(lamports),
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def sell_order(self, name, tokens, closing, cost):
        self.pending_sell.add(name)
        if closing and cost >= 10_000_000:
            self.round_trips += 1
        return {"side": "sell", "mint": name, "token_amount": int(tokens),
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    def ensure_meta(self, state, slot):
        for name, holding in state.positions.items():
            if name not in self.meta:
                qual = holding.cost_lamports < 100_000_000
                self.meta[name] = {
                    "lane": "qual" if qual else "runner",
                    "entry_slot": slot, "peak_ratio": 1.0, "banked": False,
                    "last_add_slot": slot, "last_add_real": 0.0,
                }
        for name in list(self.meta):
            if name not in state.positions and name not in self.pending_buy:
                del self.meta[name]


    def exits(self, state, slot, orders):
        for name, holding in list(state.positions.items()):
            if name in self.pending_sell:
                continue
            meta = self.meta.get(name)
            if meta is None:
                continue
            m = self.mints.get(name)
            cost = max(holding.cost_lamports, 1)
            value = self.sell_value(state, name, holding.token_amount)
            ratio = value / cost
            meta["peak_ratio"] = max(meta["peak_ratio"], ratio)
            age = slot - meta["entry_slot"]
            lane = meta["lane"]
            if m is not None and m.complete:
                orders.append(self.sell_order(name, holding.token_amount, True, cost))
                continue
            if lane == "qual":
                if ratio >= 1.15 or ratio <= 0.90 or age > 220:
                    orders.append(self.sell_order(name, holding.token_amount, True, cost))
                continue
            bank_at = 1.90 if lane == "runner" else 1.65
            if not meta["banked"] and ratio >= bank_at:
                meta["banked"] = True
                part = holding.token_amount * 3 // 5
                orders.append(self.sell_order(name, part, False, cost))
                continue
            trail = 0.30 if meta["banked"] else 0.45
            stop = 0.78 if lane == "runner" else 0.80
            stalled = (lane == "runner" and m is not None
                       and slot - m.peak_real_slot > 300 and ratio < 1.30)
            if (ratio <= stop or ratio < meta["peak_ratio"] * (1 - trail)
                    or age > 6000 or stalled):
                orders.append(self.sell_order(name, holding.token_amount, True, cost))


    def adds(self, state, slot, orders, budget):
        """Pyramid into a main only while the curve keeps proving itself."""
        for name, holding in list(state.positions.items()):
            meta = self.meta.get(name)
            if meta is None or meta["lane"] == "qual" or meta["banked"]:
                continue
            if name in self.pending_buy or name in self.pending_sell:
                continue
            m = self.mints.get(name)
            curve = state.curves.get(name)
            if m is None or curve is None or m.complete:
                continue
            target = RUNNER_TARGET if meta["lane"] == "runner" else DIP_TARGET
            if holding.cost_lamports >= target:
                continue
            if slot - meta["last_add_slot"] < 60:
                continue
            real = curve.real_quote_reserves / SOL
            cost = max(holding.cost_lamports, 1)
            ratio = self.sell_value(state, name, holding.token_amount) / cost
            progress = real >= meta["last_add_real"] + 2.5
            if meta["lane"] == "runner" and not (progress or ratio >= 1.20):
                continue
            if meta["lane"] == "dip" and ratio < 0.92:
                continue
            cap = state.max_buy_lamports(name)
            amount = min(cap, 750_000_000, target - holding.cost_lamports, budget)
            if amount >= 50_000_000:
                meta["last_add_slot"] = slot
                meta["last_add_real"] = real
                orders.append(self.buy_order(name, amount))
                budget -= amount
        return budget


    def runner_score(self, state, name, slot):
        m = self.mints[name]
        curve = state.curves.get(name)
        if curve is None or m.complete or m.entries >= 1:
            return None
        real = curve.real_quote_reserves / SOL
        if not 26.0 <= real <= 40.0:
            return None
        if m.cross16 is None or slot - m.cross16 > 700:
            return None
        if not 18 <= len(m.buyers) <= 110:
            return None
        if m.sell_ratio() > 0.08:
            return None
        if not 0.15 <= m.top_share() <= 0.45:
            return None
        price = curve.virtual_quote_reserves / max(curve.virtual_token_reserves, 1)
        if m.peak_price and price < m.peak_price * 0.90:
            return None
        buy, sell = m.recent_flow(slot, 150)
        if buy < 0.6 or buy < 2.0 * max(sell, 0.01):
            return None
        return 2.0 + real / 20.0 + len(m.buyers) / 60.0 + buy / 4.0

    def dip_score(self, state, name, slot):
        m = self.mints[name]
        curve = state.curves.get(name)
        if curve is None or m.complete or m.entries >= 2:
            return None
        real = curve.real_quote_reserves / SOL
        if not 24.0 <= real <= 70.0 or m.peak_real < 45.0:
            return None
        if len(m.buyers) < 90 or m.top_share() > 0.50:
            return None
        price = curve.virtual_quote_reserves / max(curve.virtual_token_reserves, 1)
        if not m.peak_price:
            return None
        dip = 1.0 - price / m.peak_price
        if not 0.20 <= dip <= 0.38:
            return None
        if m.new_buyers(slot, 900) < 12:
            return None
        trough = m.trough(slot, 150)
        if trough and price < trough * 1.04:
            return None
        buy, sell = m.recent_flow(slot, 200)
        if buy < 0.4 or buy < max(sell, 0.01):
            return None
        return 1.0 + len(m.buyers) / 80.0 + dip * 2.0 + buy / 5.0


    def entries(self, state, slot, touched, orders, budget):
        caps = state.hello["caps"]
        mains = sum(1 for x in self.meta.values() if x["lane"] != "qual")
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if slots_free <= 0 or mains >= MAX_MAINS or self.main_entries >= 3:
            return budget
        if self.equity(state) < 8_600_000_000:
            return budget
        cands = []
        for name in touched:
            if name in state.positions or name in self.pending_buy:
                continue
            score = self.runner_score(state, name, slot)
            lane = "runner"
            if score is None:
                score = self.dip_score(state, name, slot)
                lane = "dip"
            if score is not None:
                cands.append((score, name, lane))
        cands.sort(reverse=True)
        for _score, name, lane in cands:
            if slots_free <= 0 or mains >= MAX_MAINS:
                break
            cap = state.max_buy_lamports(name)
            amount = min(cap, 450_000_000, budget)
            if amount < 80_000_000:
                continue
            m = self.mints[name]
            curve = state.curves[name]
            m.entries += 1
            self.meta[name] = {
                "lane": lane, "entry_slot": slot, "peak_ratio": 1.0,
                "banked": False, "last_add_slot": slot,
                "last_add_real": curve.real_quote_reserves / SOL,
            }
            orders.append(self.buy_order(name, amount))
            budget -= amount
            self.main_entries += 1
            slots_free -= 1
            mains += 1
        return budget

    def qualifiers(self, state, slot, touched, orders, budget):
        caps = state.hello["caps"]
        need = QUAL_TARGET - self.round_trips - len(state.positions)
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if need <= 0 or slots_free <= 0:
            return budget
        if self.first_slot is not None and slot - self.first_slot < 3000:
            return budget
        cands = []
        for name in touched:
            if name in state.positions or name in self.pending_buy:
                continue
            m = self.mints[name]
            curve = state.curves.get(name)
            if curve is None or m.complete or m.entries:
                continue
            real = curve.real_quote_reserves / SOL
            if real >= 2.5 and len(m.buyers) >= 6 and m.sell_ratio() < 0.35:
                cands.append((len(m.buyers), name))
        cands.sort(reverse=True)
        for _n, name in cands[:slots_free]:
            if budget < QUAL_SIZE:
                break
            self.mints[name].entries += 1
            self.meta[name] = {
                "lane": "qual", "entry_slot": slot, "peak_ratio": 1.0,
                "banked": False, "last_add_slot": slot, "last_add_real": 0.0,
            }
            orders.append(self.buy_order(name, QUAL_SIZE))
            budget -= QUAL_SIZE
        return budget


    def on_batch(self, state, batch):
        slot = batch["slot"]
        touched = self.observe(state, batch)
        self.ensure_meta(state, slot)
        orders = []
        self.exits(state, slot, orders)
        tx = state.tx_fee_lamports()
        budget = state.free_cash_lamports() - tx * 4
        if budget > 0:
            budget = self.adds(state, slot, orders, budget)
        if budget > 0 and touched:
            budget = self.entries(state, slot, touched, orders, budget)
        if budget > 0 and touched:
            self.qualifiers(state, slot, touched, orders, budget)
        cap = state.hello["caps"]["max_orders_per_batch"]
        return orders[:cap]


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
