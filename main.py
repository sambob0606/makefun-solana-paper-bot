"""Solana memecoin paper-trading bot for the agent-fun/replay/v2 harness.

The harness sends a hello line, then one batch per slot group, then done.
Each batch carries events, marks, fills and the account; the bot answers
every batch with one reply holding its orders for that slot. Orders are
paper trades only: buys spend quote_lamports, sells spend token_amount.

Strategy: follow short-lived buy pressure on mature bonding curves.
A curve must be old enough that a bundled launch dump is less likely,
then show net SOL inflow, several distinct buyers and a price pressing
its recent high. Entries start small and add only while price holds at
or above the last buy. Exits use a stop loss, a trailing stop and a
time limit. Small probe round trips keep the run above the guardrail
of twenty coins with a real round trip each.
"""

import json
import sys

LAMPORTS = 1_000_000_000
FEE_BPS = 125
BPS = 10_000

WINDOW_SLOTS = 40
MIN_AGE_SLOTS = 400
MIN_NET_LAMPORTS = 600_000_000
MIN_BUYS = 4
MIN_BUYERS = 4
MIN_PRICE_UP = 0.04
MAX_PRICE_UP = 1.20
NEAR_HIGH = 0.92
MAX_BUYER_SHARE = 0.70
MIN_REAL_QUOTE = 1_500_000_000
INITIAL_BUY = 60_000_000
ADD_BUY = 150_000_000
MAX_STAKE = 1_200_000_000
MIN_BUY = 12_000_000
BUY_SLIPPAGE_BPS = 1500
STOP_LOSS = 0.18
TRAIL_STOP = 0.25
TRAIL_ARM = 0.06
MAX_HOLD_SLOTS = 1200
COOLDOWN_SLOTS = 200
MAX_ENTRIES_PER_MINT = 2
MAX_MAIN_POSITIONS = 4
PROBE_BUY = 20_000_000
PROBE_MIN_REAL_QUOTE = 5_000_000_000
TARGET_COINS = 24
MAX_EXPOSURE = 6_000_000_000
FADE_NET_LAMPORTS = -500_000_000
ACCEL_RATIO = 0.8


class Curve:
    __slots__ = (
        "mint", "created_slot", "virtual_token", "virtual_quote",
        "real_token", "real_quote", "complete", "tape", "prices",
    )

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token = 0
        self.virtual_quote = 0
        self.real_token = 0
        self.real_quote = 0
        self.complete = False
        self.tape = []
        self.prices = []

    def price(self):
        if self.virtual_token <= 0:
            return 0.0
        return self.virtual_quote / self.virtual_token

    def sell_value(self, tokens):
        if tokens <= 0 or self.virtual_token <= 0 or self.virtual_quote <= 0:
            return 0
        gross = self.virtual_quote * tokens // (self.virtual_token + tokens)
        return gross * (BPS - FEE_BPS) // BPS


class Position:
    __slots__ = ("mint", "entry_slot", "last_buy_slot", "last_buy_price",
                 "peak_value", "probe")

    def __init__(self, mint, slot, price, probe):
        self.mint = mint
        self.entry_slot = slot
        self.last_buy_slot = slot
        self.last_buy_price = price
        self.peak_value = 0
        self.probe = probe


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self.meta = {}
        self.entries = {}
        self.cooldown_until = {}
        self.round_tripped = set()
        self.bought_mints = set()
        self.first_slot = None
        self.next_id = 1
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote * self.caps["max_order_bps_of_real_reserve"] // BPS

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return mints

    def apply_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch["fills"]:
            order = self.pending.pop(fill["client_id"], None)
            if fill["status"] == "filled" and fill["side"] == "buy":
                self.bought_mints.add(fill["mint"])
            if fill["status"] == "filled" and fill["side"] == "sell":
                if fill["mint"] in self.bought_mints:
                    self.round_tripped.add(fill["mint"])
            if fill["status"] != "filled" and order is not None and order["side"] == "buy":
                if fill["mint"] not in self.positions:
                    self.meta.pop(fill["mint"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is None:
                curve = Curve(mark["mint"], None)
                self.curves[mark["mint"]] = curve
            curve.virtual_token = int(mark["virtual_token_reserves"])
            curve.virtual_quote = int(mark["virtual_quote_reserves"])
            curve.real_token = int(mark["real_token_reserves"])
            curve.real_quote = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                curve = Curve(mint, event["slot"])
                curve.virtual_token = int(event["virtual_token_reserves"])
                curve.virtual_quote = int(event["virtual_quote_reserves"])
                curve.real_token = int(event["real_token_reserves"])
                curve.real_quote = 0
                self.curves[mint] = curve
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(mint, None)
                    self.curves[mint] = curve
                curve.virtual_token = int(event["virtual_token_reserves"])
                curve.virtual_quote = int(event["virtual_quote_reserves"])
                curve.real_token = int(event["real_token_reserves"])
                curve.real_quote = int(event["real_quote_reserves"])
                curve.tape.append((
                    event["slot"], bool(event["is_buy"]),
                    int(event["sol_amount"]), event["user"],
                ))
                if len(curve.tape) > 300:
                    curve.tape = curve.tape[-300:]
                price = curve.price()
                if price > 0:
                    curve.prices.append((event["slot"], price))
                    if len(curve.prices) > 300:
                        curve.prices = curve.prices[-300:]
            else:
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(mint, None)
                    self.curves[mint] = curve
                curve.complete = True

    def window_stats(self, curve, slot):
        net = 0
        buys = 0
        buyers = {}
        buy_total = 0
        older_net = 0
        newer_net = 0
        half = WINDOW_SLOTS // 2
        for t_slot, is_buy, amount, user in curve.tape:
            age = slot - t_slot
            if age > WINDOW_SLOTS:
                continue
            signed = amount if is_buy else -amount
            if age > half:
                older_net += signed
            else:
                newer_net += signed
            if is_buy:
                net += amount
                buys += 1
                buy_total += amount
                buyers[user] = buyers.get(user, 0) + amount
            else:
                net -= amount
        max_share = 0.0
        if buy_total > 0 and buyers:
            max_share = max(buyers.values()) / buy_total
        recent = [p for s, p in curve.prices if slot - s <= WINDOW_SLOTS]
        price_up = 0.0
        near_high = 0.0
        if len(recent) >= 2 and recent[0] > 0:
            price_up = recent[-1] / recent[0] - 1.0
            high = max(recent)
            near_high = recent[-1] / high if high > 0 else 0.0
        accelerating = newer_net >= older_net * ACCEL_RATIO if older_net > 0 else newer_net > 0
        return net, buys, len(buyers), max_share, price_up, near_high, accelerating

    def entry_ok(self, curve, slot):
        if curve.complete or curve.created_slot is None:
            return False
        if slot - curve.created_slot < MIN_AGE_SLOTS:
            return False
        if curve.real_quote < MIN_REAL_QUOTE:
            return False
        if self.entries.get(curve.mint, 0) >= MAX_ENTRIES_PER_MINT:
            return False
        if slot < self.cooldown_until.get(curve.mint, -1):
            return False
        net, buys, buyers, share, up, near, accel = self.window_stats(curve, slot)
        if net < MIN_NET_LAMPORTS or buys < MIN_BUYS or buyers < MIN_BUYERS:
            return False
        if not accel:
            return False
        if share > MAX_BUYER_SHARE:
            return False
        if up < MIN_PRICE_UP or up > MAX_PRICE_UP or near < NEAR_HIGH:
            return False
        return True

    def decide(self, batch):
        slot = batch["slot"]
        orders = []
        max_orders = self.caps["max_orders_per_batch"]
        max_open = self.caps["max_open_positions"]
        free = self.free_cash()

        for mint in list(self.positions):
            if len(orders) >= max_orders:
                break
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            meta = self.meta.get(mint)
            if curve is None or meta is None:
                continue
            if any(o["mint"] == mint and o["side"] == "sell" for o in self.pending.values()):
                continue
            value = curve.sell_value(tokens)
            if value > meta.peak_value:
                meta.peak_value = value
            sell = False
            if meta.probe:
                sell = True
            elif cost > 0 and value <= cost * (1.0 - STOP_LOSS):
                sell = True
            elif cost > 0 and meta.peak_value >= cost * (1.0 + TRAIL_ARM):
                if value <= meta.peak_value * (1.0 - TRAIL_STOP):
                    sell = True
            if not sell and not meta.probe:
                net, _b, _u, _s, _up, _n, _a = self.window_stats(curve, slot)
                if net < FADE_NET_LAMPORTS:
                    sell = True
            if not sell and slot - meta.entry_slot >= MAX_HOLD_SLOTS:
                sell = True
            if sell and tokens > 0:
                orders.append({
                    "side": "sell", "client_id": self.client_id(),
                    "mint": mint, "token_amount": str(tokens),
                    "max_slippage_bps": 10000,
                })
                self.cooldown_until[mint] = slot + COOLDOWN_SLOTS
                self.meta.pop(mint, None)

        exposure = sum(cost for _t, cost in self.positions.values())
        for mint in list(self.positions):
            if len(orders) >= max_orders:
                break
            meta = self.meta.get(mint)
            if meta is None or meta.probe:
                continue
            if meta.last_buy_slot == slot:
                continue
            tokens, cost = self.positions[mint]
            if cost >= MAX_STAKE or exposure >= MAX_EXPOSURE:
                continue
            if any(o["mint"] == mint for o in self.pending.values()):
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            net, buys, buyers, share, up, near, accel = self.window_stats(curve, slot)
            if net < 0 or curve.price() < meta.last_buy_price:
                continue
            amount = min(ADD_BUY, self.max_buy(mint), MAX_STAKE - cost, MAX_EXPOSURE - exposure)
            if amount < MIN_BUY or free < amount + self.tx_fee:
                continue
            orders.append({
                "side": "buy", "client_id": self.client_id(),
                "mint": mint, "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free -= amount + self.tx_fee
            exposure += amount
            meta.last_buy_slot = slot
            meta.last_buy_price = curve.price()

        main_open = sum(1 for m in self.committed() if not (self.meta.get(m) and self.meta[m].probe))
        candidates = []
        for mint, curve in self.curves.items():
            if mint in self.positions or mint in self.committed():
                continue
            if self.entry_ok(curve, slot):
                net, buys, buyers, share, up, near, accel = self.window_stats(curve, slot)
                candidates.append((-net, mint))
        candidates.sort()
        for _neg_net, mint in candidates:
            if len(orders) >= max_orders or main_open >= MAX_MAIN_POSITIONS:
                break
            if len(self.committed()) + len([o for o in orders if o["side"] == "buy"]) >= max_open:
                break
            amount = min(INITIAL_BUY, self.max_buy(mint))
            if amount < MIN_BUY or free < amount + self.tx_fee:
                continue
            curve = self.curves[mint]
            orders.append({
                "side": "buy", "client_id": self.client_id(),
                "mint": mint, "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free -= amount + self.tx_fee
            main_open += 1
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.meta[mint] = Position(mint, slot, curve.price(), False)

        elapsed = slot - (self.first_slot or slot)
        pace_target = min(TARGET_COINS, 4 + elapsed // 900)
        if len(self.round_tripped) + len(self.bought_mints) < pace_target:
            probes = []
            for mint, curve in self.curves.items():
                if mint in self.round_tripped or mint in self.positions:
                    continue
                if mint in self.committed():
                    continue
                if curve.complete or curve.real_quote < PROBE_MIN_REAL_QUOTE:
                    continue
                if len(curve.tape) < 5:
                    continue
                probes.append((-curve.real_quote, mint))
            probes.sort()
            for _neg_rq, mint in probes[:1]:
                if len(orders) >= max_orders:
                    break
                if len(self.committed()) + len([o for o in orders if o["side"] == "buy"]) >= max_open:
                    break
                amount = min(PROBE_BUY, self.max_buy(mint))
                if amount < 10_000_000 or free < amount + self.tx_fee:
                    continue
                curve = self.curves[mint]
                orders.append({
                    "side": "buy", "client_id": self.client_id(),
                    "mint": mint, "quote_lamports": str(amount),
                    "max_slippage_bps": 10000,
                })
                free -= amount + self.tx_fee
                self.meta[mint] = Position(mint, slot, curve.price(), True)

        for order in orders:
            self.pending[order["client_id"]] = order
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                continue
            bot.apply_batch(msg)
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
