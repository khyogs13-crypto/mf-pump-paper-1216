"""Broad-flow momentum bot for the pump.fun 6-hour paper-trading replay.

Protocol: the harness sends a hello line, then one batch per slot; this bot
answers every batch with a list of orders (possibly empty).  All decisions use
only events from the current and earlier batches -- no lookahead, no clock, no
randomness, so two runs produce byte-identical order logs.

Idea: most new pump.fun coins die within minutes.  The ones that keep running
show *broad* buying first: many distinct wallets buying, buy volume clearly
above sell volume, and reserves climbing without one wallet dominating the
flow.  This bot waits for that signature instead of sniping the create, sizes
each entry up to the harness cap (1% of real reserves), and then manages the
position with a hard stop, a trailing exit once the trade has paid, a creator
-dump exit and a time stop.  At most five positions are open at once (the
harness cap), stakes are capped, and a coin that stopped us out is blacklisted
so the bot cannot revenge-trade the same mint.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filter (broad-flow momentum, anti-chase) ---------------------------
# Dev-window lesson: buying broad flow after it has already run is buying the
# top.  The strict tier therefore demands a coin that has proven itself
# (price well above create) but has NOT run inside the recent window, so the
# entry is a continuation after a pause, not a chase.  Because the final
# window is only 6 hours and the guardrail needs round trips on at least 20
# distinct coins, the filter loosens in tiers when the bot falls behind the
# pace that guardrail requires -- and those filler entries stake far less, so
# meeting the guardrail cannot sink the book.
WINDOW_SLOTS = 240          # recent-flow window, in slots
MIN_AGE_SLOTS = 8           # let the first bundle/dev buys print first
MAX_AGE_SLOTS = 9000        # stale coins rarely restart; skip them
MAX_REAL_RESERVES = 68 * SOL        # avoid the last stretch before completion
MIN_WINDOW_TRADES = 12
MAX_SINGLE_BUYER_SHARE = 0.45       # one wallet must not be the whole flow
# Per tier: (min real reserves, min window buy volume, min buy share,
#            min unique buyers, max in-window price run, min price vs create,
#            stake cap)
TIERS = (
    (4 * SOL, 2 * SOL, 0.62, 7, 1.20, 1.50, 300_000_000),
    (3 * SOL, 1_200_000_000, 0.58, 6, 1.35, 1.25, 180_000_000),
    (2 * SOL, 700_000_000, 0.55, 5, 1.60, 1.08, 60_000_000),
)
# Guardrail pacing: aim for 26 distinct coins over a ~100k-slot window
# (6 hours at the observed slot rate), loosening one tier per 3 coins behind.
PACE_TARGET_COINS = 34
PACE_WINDOW_SLOTS = 100_000

# --- sizing ------------------------------------------------------------------
MIN_STAKE = 25_000_000              # 0.025 SOL; above the 0.01 guardrail floor
CASH_FRACTION_CAP = 0.30            # never commit more than 30% of free cash

# --- exits -------------------------------------------------------------------
STOP_LOSS = 0.90                    # exit at -10% from entry price
TRAILING_ARM = 1.10                 # trailing exit arms at +10%
TRAILING_GIVEBACK = 0.90            # then exit 10% below the peak price
TAKE_PROFIT = 1.35                  # bank a +35% move outright
RESERVE_DRAIN = 0.72                # real reserves fell 28% from entry: leave
TIME_STOP_SLOTS = 2500              # the window is only 6 hours; recycle slots
STALE_SLOTS = 700                   # no progress after this long: leave
STALE_PRICE = 1.04
REENTRY_COOLDOWN_SLOTS = 3000
MAX_ENTRIES_PER_MINT = 2
SLIPPAGE_BPS = 1200                 # bonding curves move fast; 12% tolerance
SELL_RETRY_SLOTS = 40               # resend a refused sell after this gap


class CoinFlow:
    """Rolling per-mint flow statistics built only from past batch events."""

    __slots__ = (
        "created_slot", "creator", "creator_sold", "window", "buy_volume",
        "sell_volume", "window_trades", "buyer_volume", "create_price",
        "price_marks", "entries", "last_exit_slot", "blacklisted",
    )

    def __init__(self, created_slot, creator, create_price):
        self.created_slot = created_slot
        self.creator = creator
        self.creator_sold = False
        self.window = deque()          # (slot, is_buy, quote_lamports, user)
        self.buy_volume = 0
        self.sell_volume = 0
        self.window_trades = 0
        self.buyer_volume = {}         # user -> buy lamports inside window
        self.create_price = create_price
        self.price_marks = deque()     # (slot, price) sparse marks for run check
        self.entries = 0
        self.last_exit_slot = -10**9
        self.blacklisted = False

    def add_trade(self, slot, is_buy, quote, user):
        self.window.append((slot, is_buy, quote, user))
        self.window_trades += 1
        if is_buy:
            self.buy_volume += quote
            self.buyer_volume[user] = self.buyer_volume.get(user, 0) + quote
        else:
            self.sell_volume += quote
            if user == self.creator:
                self.creator_sold = True

    def prune(self, slot):
        """Drop window trades older than WINDOW_SLOTS, keeping sums exact."""
        cutoff = slot - WINDOW_SLOTS
        window = self.window
        while window and window[0][0] < cutoff:
            _, is_buy, quote, user = window.popleft()
            self.window_trades -= 1
            if is_buy:
                self.buy_volume -= quote
                left = self.buyer_volume.get(user, 0) - quote
                if left > 0:
                    self.buyer_volume[user] = left
                else:
                    self.buyer_volume.pop(user, None)
            else:
                self.sell_volume -= quote
        while self.price_marks and self.price_marks[0][0] < cutoff:
            self.price_marks.popleft()


class Position:
    """What the bot remembers about one open (or pending) position."""

    __slots__ = ("entry_slot", "entry_price", "peak_price", "entry_reserves",
                 "stake", "sell_sent_slot")

    def __init__(self, entry_slot, entry_price, entry_reserves, stake):
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.entry_reserves = entry_reserves
        self.stake = stake
        # Slot of the last sell order sent, or None.  A sell can be rejected
        # (slippage on a fast dump); without a retry the position would sit
        # in a slot forever, so a still-held position is sold again, wider.
        self.sell_sent_slot = None


coins = {}        # mint -> CoinFlow, insertion ordered (deterministic)
positions = {}    # mint -> Position for buys we sent and have not exited
first_slot = None           # slot of the first batch seen (pace clock)
distinct_entered = set()    # mints ever bought, for guardrail pacing


def current_tier(slot):
    """Filter tier from guardrail pace: 0 strict, 1 medium, 2 filler."""
    if first_slot is None:
        return 0
    elapsed = max(0, slot - first_slot)
    expected = PACE_TARGET_COINS * min(elapsed, PACE_WINDOW_SLOTS) / PACE_WINDOW_SLOTS
    behind = expected - len(distinct_entered)
    if behind > 6:
        return 2
    if behind > 2:
        return 1
    return 0


def curve_price(curve):
    """Spot price in lamports per token unit, as a float ratio of reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def ingest_events(state, batch):
    """Fold this batch's events into the flow statistics (past data only)."""
    slot = batch["slot"]
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            curve = state.curves.get(mint)
            price = curve_price(curve)
            if mint not in coins:
                coins[mint] = CoinFlow(event["slot"], event.get("creator"), price)
            touched.append(mint)
        elif kind == "TradeEvent":
            flow = coins.get(mint)
            if flow is None:
                # First seen mid-life (sampled universe): age unknown, treat the
                # first trade slot as creation so the age filter stays honest.
                curve = state.curves.get(mint)
                flow = CoinFlow(event["slot"], event.get("creator"),
                                curve_price(curve))
                coins[mint] = flow
            flow.add_trade(event["slot"], bool(event["is_buy"]),
                           int(event["quote_amount"]), event["user"])
            touched.append(mint)
        # CompleteEvent: the curve is done; state.curves already marks it.
    for mint in touched:
        flow = coins[mint]
        flow.prune(slot)
        price = curve_price(state.curves.get(mint))
        if price > 0:
            if not flow.price_marks or slot - flow.price_marks[-1][0] >= 20:
                flow.price_marks.append((slot, price))
    return touched


def sync_positions(state, batch):
    """Drop remembered positions the account no longer holds or never filled."""
    held = set(state.positions)
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    for mint in list(positions):
        if mint not in held and mint not in pending_buys:
            flow = coins.get(mint)
            if flow is not None:
                flow.last_exit_slot = batch["slot"]
            del positions[mint]


def exit_reason(state, mint, pos, slot):
    """Return a short reason string if this position should be sold now."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None  # harness closes completed curves itself
    price = curve_price(curve)
    if price <= 0:
        return None
    if price > pos.peak_price:
        pos.peak_price = price
    flow = coins.get(mint)
    if flow is not None and flow.creator_sold:
        return "creator-dump"
    ratio = price / pos.entry_price if pos.entry_price > 0 else 1.0
    if ratio <= STOP_LOSS:
        return "stop-loss"
    if ratio >= TAKE_PROFIT:
        return "take-profit"
    peak_ratio = pos.peak_price / pos.entry_price if pos.entry_price > 0 else 1.0
    if peak_ratio >= TRAILING_ARM and price <= pos.peak_price * TRAILING_GIVEBACK:
        return "trailing"
    if pos.entry_reserves > 0 and curve.real_quote_reserves < pos.entry_reserves * RESERVE_DRAIN:
        return "reserve-drain"
    age = slot - pos.entry_slot
    if age >= TIME_STOP_SLOTS:
        return "time-stop"
    if age >= STALE_SLOTS and ratio < STALE_PRICE:
        return "stale"
    return None


def entry_score(state, mint, flow, slot, tier):
    """Score a candidate mint, or return None when any filter rejects it.

    The score ranks qualifying coins so that, when position slots are scarce,
    the broadest and strongest flow wins the slot instead of the first seen.
    Thresholds come from the pace tier (see TIERS).
    """
    (min_real, min_buy_volume, min_buy_share, min_buyers,
     max_window_run, min_vs_create, _stake_cap) = TIERS[tier]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or flow.blacklisted:
        return None
    if flow.creator_sold or flow.entries >= MAX_ENTRIES_PER_MINT:
        return None
    if slot - flow.last_exit_slot < REENTRY_COOLDOWN_SLOTS:
        return None
    age = slot - flow.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    real = curve.real_quote_reserves
    if real < min_real or real > MAX_REAL_RESERVES:
        return None
    flow.prune(slot)
    if flow.window_trades < MIN_WINDOW_TRADES:
        return None
    if flow.buy_volume < min_buy_volume:
        return None
    total = flow.buy_volume + flow.sell_volume
    if total <= 0 or flow.buy_volume / total < min_buy_share:
        return None
    unique_buyers = len(flow.buyer_volume)
    if unique_buyers < min_buyers:
        return None
    biggest = max(flow.buyer_volume.values())
    if biggest > flow.buy_volume * MAX_SINGLE_BUYER_SHARE:
        return None
    price = curve_price(curve)
    if price <= 0:
        return None
    if flow.create_price > 0 and price < flow.create_price * min_vs_create:
        return None
    if flow.price_marks:
        window_start_price = flow.price_marks[0][1]
        if window_start_price > 0 and price > window_start_price * max_window_run:
            return None
    # Rank: breadth first, then buy pressure, then reserve depth.
    buy_share = flow.buy_volume / total
    return (unique_buyers * 2.0 + buy_share * 10.0
            + min(flow.buy_volume / SOL, 12.0) + min(real / SOL, 60.0) / 12.0)


def on_batch(state, batch):
    """Decide this slot's orders: exits first, then ranked entries."""
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    touched = ingest_events(state, batch)
    sync_positions(state, batch)
    orders = []

    # 1) Exits: sell the whole holding; a partial exit would pay the fixed
    #    transaction fee twice for the same decision.
    for mint in sorted(positions):
        if len(orders) >= max_orders:
            break
        pos = positions[mint]
        holding = state.positions.get(mint)
        if holding is None:
            continue
        retry = (pos.sell_sent_slot is not None
                 and slot - pos.sell_sent_slot >= SELL_RETRY_SLOTS)
        if pos.sell_sent_slot is not None and not retry:
            continue
        reason = exit_reason(state, mint, pos, slot)
        if reason is None and not retry:
            continue
        # A retry means the first sell was refused while the price ran away;
        # accept any price rather than hold a dead coin to the flatten.
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": holding.token_amount,
                       "max_slippage_bps": 10_000 if retry else SLIPPAGE_BPS})
        pos.sell_sent_slot = slot
        flow = coins.get(mint)
        if flow is not None and reason in ("stop-loss", "creator-dump"):
            flow.blacklisted = True

    # 2) Entries: rank every qualifying coin touched recently, fill free slots.
    free_slots = caps["max_open_positions"] - state.committed_position_count()
    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    if free_slots > 0 and len(orders) < max_orders:
        tier = current_tier(slot)
        stake_cap = TIERS[tier][6]
        candidates = []
        # Only coins with a trade in this batch can newly qualify; scanning
        # every coin ever seen each slot would waste the whole time budget.
        for mint in dict.fromkeys(touched):
            flow = coins.get(mint)
            if flow is None or mint in positions or mint in state.positions:
                continue
            if slot - flow.created_slot > MAX_AGE_SLOTS:
                continue
            score = entry_score(state, mint, flow, slot, tier)
            if score is not None:
                candidates.append((score, mint))
        # Highest score first; mint string breaks ties deterministically.
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for _score, mint in candidates:
            if free_slots <= 0 or len(orders) >= max_orders:
                break
            cap = state.max_buy_lamports(mint)
            stake = min(cap, stake_cap, int(free_cash * CASH_FRACTION_CAP))
            if stake < MIN_STAKE or free_cash < stake + tx_fee:
                continue
            curve = state.curves[mint]
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": stake,
                           "max_slippage_bps": SLIPPAGE_BPS})
            positions[mint] = Position(slot, curve_price(curve),
                                       curve.real_quote_reserves, stake)
            coins[mint].entries += 1
            distinct_entered.add(mint)
            free_cash -= stake + tx_fee
            free_slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
