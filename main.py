#!/usr/bin/env python3
"""Pump.fun paper sprint bot: aged deep-dip buyer.

Protocol agent-fun/replay/v2: the harness says hello, then sends one
batch of chain events per slot; the bot answers each batch with orders.
A coin qualifies when it is old enough to have a price history, has
fallen hard from its recent high, and buyers are stepping back in.
Positions exit on take-profit, stop-loss, a hard slot cap, or a big
sell hitting the coin while we hold it.
"""
import json
import sys
from collections import deque

STAKE = 11_000_000          # 0.011 SOL per coin
MIN_AGE_SLOTS = 40          # coin must have traded for a while
DIP_RATIO = 0.66            # price at most 66% of the window high
WINDOW_SLOTS = 40           # look-back for the high
MIN_BUYERS = 5              # distinct buyers in the window
MIN_REAL_RESERVES = 2_500_000_000   # 2.5 SOL real reserves
TAKE_PROFIT = 1.20
STOP_LOSS = 0.92
MAX_HOLD_SLOTS = 60
BIG_SELL = 500_000_000      # 0.5 SOL single sell = get out
MAX_POSITIONS = 5
SLIPPAGE_BPS = 1500


class Coin:
    __slots__ = ("first_slot", "prices", "buyers", "inflow", "reserves",
                 "creator", "last_price")

    def __init__(self, slot):
        self.first_slot = slot
        self.prices = deque()       # (slot, price)
        self.buyers = deque()       # (slot, user)
        self.inflow = deque()       # (slot, signed sol)
        self.reserves = 0
        self.creator = None
        self.last_price = None


def main():
    coins = {}
    positions = {}   # mint -> {"tokens": int, "entry_price": float, "slot": int}
    pending_buy = {}  # mint -> slot ordered
    traded = set()    # one buy per coin, ever
    order_seq = 0
    out = sys.stdout

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        seq = msg["seq"]
        slot = msg["slot"]
        orders = []

        # fills tell us what we actually hold
        for fill in msg.get("fills", []):
            mint = fill.get("mint")
            if fill.get("side") == "buy" and mint in pending_buy:
                price = coins[mint].last_price if mint in coins else None
                positions[mint] = {
                    "tokens": int(fill.get("token_amount", 0)),
                    "entry_price": price,
                    "slot": slot,
                }
                del pending_buy[mint]
            elif fill.get("side") == "sell" and mint in positions:
                del positions[mint]

        big_sells = set()
        for ev in msg.get("events", []):
            if ev.get("event") != "TradeEvent":
                continue
            mint = ev["mint"]
            eslot = ev.get("slot", slot)
            coin = coins.get(mint)
            if coin is None:
                coin = coins[mint] = Coin(eslot)
            vsol = int(ev["virtual_sol_reserves"])
            vtok = int(ev["virtual_token_reserves"])
            if vtok > 0:
                coin.last_price = vsol / vtok
                coin.prices.append((eslot, coin.last_price))
            coin.reserves = int(ev["real_sol_reserves"])
            coin.creator = ev.get("creator")
            sol = int(ev["sol_amount"])
            if ev["is_buy"]:
                coin.buyers.append((eslot, ev["user"]))
                coin.inflow.append((eslot, sol))
            else:
                coin.inflow.append((eslot, -sol))
                if sol >= BIG_SELL:
                    big_sells.add(mint)
            cutoff = slot - WINDOW_SLOTS
            while coin.prices and coin.prices[0][0] < cutoff:
                coin.prices.popleft()
            while coin.buyers and coin.buyers[0][0] < cutoff:
                coin.buyers.popleft()
            while coin.inflow and coin.inflow[0][0] < cutoff:
                coin.inflow.popleft()

        # exits first
        for mint in list(positions):
            pos = positions[mint]
            coin = coins.get(mint)
            price = coin.last_price if coin else None
            reason = None
            if mint in big_sells:
                reason = "big sell"
            elif slot - pos["slot"] >= MAX_HOLD_SLOTS:
                reason = "slot cap"
            elif price and pos["entry_price"]:
                if price >= pos["entry_price"] * TAKE_PROFIT:
                    reason = "take profit"
                elif price <= pos["entry_price"] * STOP_LOSS:
                    reason = "stop loss"
            if reason and pos["tokens"] > 0:
                order_seq += 1
                orders.append({
                    "side": "sell",
                    "client_id": f"s{order_seq}",
                    "mint": mint,
                    "token_amount": str(pos["tokens"]),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                del positions[mint]

        # entries: aged coins in a deep dip with buyers returning
        if len(positions) + len(pending_buy) < MAX_POSITIONS:
            candidates = []
            for mint, coin in coins.items():
                if mint in positions or mint in pending_buy or mint in traded:
                    continue
                if slot - coin.first_slot < MIN_AGE_SLOTS:
                    continue
                if coin.last_price is None or not coin.prices:
                    continue
                if coin.reserves < MIN_REAL_RESERVES:
                    continue
                high = max(p for _, p in coin.prices)
                if coin.last_price > high * DIP_RATIO:
                    continue
                if len({u for _, u in coin.buyers}) < MIN_BUYERS:
                    continue
                if sum(v for _, v in coin.inflow) <= 0:
                    continue
                candidates.append((coin.last_price / high, mint))
            candidates.sort()
            for _, mint in candidates:
                if len(positions) + len(pending_buy) >= MAX_POSITIONS:
                    break
                if len(orders) >= 16:
                    break
                order_seq += 1
                orders.append({
                    "side": "buy",
                    "client_id": f"b{order_seq}",
                    "mint": mint,
                    "quote_lamports": str(STAKE),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                pending_buy[mint] = slot
                traded.add(mint)

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
