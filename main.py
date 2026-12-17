"""Dec-17 pump.fun paper sprint bot: crowd-confirmed pullback scalper.

Idea, in one paragraph: most fresh pump.fun coins die immediately, so this
bot never snipes a launch. It watches each new coin until a real crowd has
shown up (many distinct buyers), the price has already proven it can run
well above launch, and then it only buys the first orderly pullback from
that peak -- provided sellers are still a minority of flow and the creator
has not sold. Exits are mechanical and fast: a hard stop, a take-profit, a
trailing stop once a trade is working, a short time stop, and an immediate
exit if the creator sells into us. A small-stake "filler" lane, paced by
elapsed slots, keeps the round-trip count comfortably above the guardrail
minimum even in a quiet window. Paper money only; deterministic; no clock,
no randomness, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal -----------------------------------------------------------
MIN_BUYERS = 9               # distinct buyers before a coin is "confirmed"
MIN_PEAK_RATIO = 1.50        # peak price vs launch price
PULLBACK_LO = 0.85           # buy zone: current price as a fraction of peak
PULLBACK_HI = 0.92
MAX_SELL_SHARE = 0.35        # sell SOL / (buy SOL + sell SOL)
MAX_COIN_AGE_SLOTS = 90    # ignore stale coins for the main lane
BASE_STAKE = int(0.32 * SOL)
STAKE_PER_BUYER = int(0.004 * SOL)
MAX_STAKE = int(0.50 * SOL)

# --- filler lane (guardrail insurance, small stakes) ------------------------
FILLER_TARGET_COINS = 44
FILLER_MIN_BUYERS = 6
FILLER_MIN_PEAK = 1.30
FILLER_MAX_SELL_SHARE = 0.40
FILLER_STAKE = int(0.02 * SOL)
WINDOW_SLOTS_ESTIMATE = 54000  # ~6 hours of slots

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 1.35           # exit at +35% vs entry
STOP_LOSS = 0.95             # exit at -5% vs entry
TRAIL_ARM = 1.22             # trailing stop arms after +22%
TRAIL_GIVEBACK = 0.92        # ...and fires on an 8% fall from the trade peak
TIME_STOP_SLOTS = 45
EQUITY_HALT = int(8.5 * SOL)  # stop opening new trades below this equity
SLIPPAGE_BPS = 3000


class Coin:
    """Everything the bot remembers about one mint."""

    __slots__ = (
        "creator", "born_slot", "launch_price", "peak_price", "buyers",
        "buy_sol", "sell_sol", "creator_sold", "decided",
    )

    def __init__(self, creator, slot, price):
        self.creator = creator
        self.born_slot = slot
        self.launch_price = price
        self.peak_price = price
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.creator_sold = False
        self.decided = False


class Scalper:
    def __init__(self):
        self.coins = {}
        self.entry_slot = {}     # mint -> slot our buy was decided
        self.trade_peak = {}     # mint -> best price ratio since entry
        self.selling = set()     # mints with a sell already sent
        self.traded = set()      # mints we have ever bought
        self.first_slot = None

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def price_of(curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def observe(self, batch):
        touched = []
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                price = vq / vt if vt else 0.0
                self.coins[mint] = Coin(event.get("creator"), event["slot"], price)
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    vq = int(event["virtual_quote_reserves"])
                    vt = int(event["virtual_token_reserves"])
                    coin = Coin(event.get("creator"), event["slot"], vq / vt if vt else 0.0)
                    self.coins[mint] = coin
                amount = int(event["sol_amount"])
                if event["is_buy"]:
                    coin.buyers.add(event["user"])
                    coin.buy_sol += amount
                else:
                    coin.sell_sol += amount
                    if event["user"] == coin.creator:
                        coin.creator_sold = True
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                if vt:
                    coin.peak_price = max(coin.peak_price, vq / vt)
                    if coin.launch_price <= 0:
                        coin.launch_price = vq / vt
                if mint not in touched:
                    touched.append(mint)
        return touched

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            total += int(self.price_of(state.curves.get(mint)) * holding.token_amount)
        return total

    # -- exits ---------------------------------------------------------------
    def exit_orders(self, state, slot, room):
        orders = []
        for mint in sorted(state.positions):
            if len(orders) >= room or mint in self.selling:
                continue
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or holding.cost_lamports <= 0:
                continue
            entry_price = holding.cost_lamports / holding.token_amount
            ratio = self.price_of(curve) / entry_price if entry_price else 1.0
            peak = max(self.trade_peak.get(mint, ratio), ratio)
            self.trade_peak[mint] = peak
            coin = self.coins.get(mint)
            age = slot - self.entry_slot.get(mint, slot)
            should_exit = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_GIVEBACK)
                or age >= TIME_STOP_SLOTS
                or (coin is not None and coin.creator_sold)
            )
            if should_exit:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.selling.add(mint)
        return orders

    # -- entries -------------------------------------------------------------
    def signal(self, coin, price, slot):
        if coin.decided or coin.creator_sold or price <= 0:
            return False
        if slot - coin.born_slot > MAX_COIN_AGE_SLOTS:
            return False
        if len(coin.buyers) < MIN_BUYERS or coin.launch_price <= 0:
            return False
        if coin.peak_price < coin.launch_price * MIN_PEAK_RATIO:
            return False
        flow = coin.buy_sol + coin.sell_sol
        if flow <= 0 or coin.sell_sol / flow > MAX_SELL_SHARE:
            return False
        return coin.peak_price * PULLBACK_LO <= price <= coin.peak_price * PULLBACK_HI

    def filler_signal(self, coin, price, slot):
        if coin.decided or coin.creator_sold or price <= 0:
            return False
        if slot - coin.born_slot > MAX_COIN_AGE_SLOTS:
            return False
        if len(coin.buyers) < FILLER_MIN_BUYERS or coin.launch_price <= 0:
            return False
        if coin.peak_price < coin.launch_price * FILLER_MIN_PEAK:
            return False
        flow = coin.buy_sol + coin.sell_sol
        if flow <= 0 or coin.sell_sol / flow > FILLER_MAX_SELL_SHARE:
            return False
        return coin.peak_price * 0.88 <= price <= coin.peak_price * 0.98

    def entry_orders(self, state, slot, room, touched):
        if room <= 0 or self.equity(state) < EQUITY_HALT:
            return []
        caps = state.hello["caps"]
        free = state.free_cash_lamports()
        tx = state.tx_fee_lamports()
        slots_left = min(caps["max_open_positions"], 4) - state.committed_position_count()
        elapsed = slot - (self.first_slot or slot)
        paced_target = min(
            FILLER_TARGET_COINS,
            int(FILLER_TARGET_COINS * elapsed / (WINDOW_SLOTS_ESTIMATE * 0.8)) + 6,
        )
        want_filler = len(self.traded) + len(state.positions) < paced_target

        # Rank candidates by crowd size so the best-confirmed coins win slots.
        candidates = []
        for mint in touched:
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if mint in self.traded or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            price = self.price_of(curve)
            if self.signal(coin, price, slot):
                stake = min(MAX_STAKE, BASE_STAKE + STAKE_PER_BUYER * len(coin.buyers))
                candidates.append((0, len(candidates), mint, stake))
            elif want_filler and self.filler_signal(coin, price, slot):
                candidates.append((1, len(candidates), mint, FILLER_STAKE))
        candidates.sort()

        orders = []
        for _lane, _neg_buyers, mint, stake in candidates:
            if len(orders) >= room or slots_left <= 0:
                break
            amount = min(stake, state.max_buy_lamports(mint))
            if amount < stake:  # only trade when the size cap allows a real stake
                continue
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.coins[mint].decided = True
            self.traded.add(mint)
            self.entry_slot[mint] = slot
            self.trade_peak[mint] = 1.0
            free -= amount + tx
            slots_left -= 1
        return orders

    # -- main callback -------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = self.observe(batch)
        # A mint whose position vanished has finished its round trip.
        for mint in list(self.selling):
            if mint not in state.positions:
                self.selling.discard(mint)
                self.trade_peak.pop(mint, None)
        room = state.hello["caps"]["max_orders_per_batch"]
        orders = self.exit_orders(state, slot, room)
        orders += self.entry_orders(state, slot, room - len(orders), touched)
        return orders


BOT = Scalper()

if __name__ == "__main__":
    makefun_bot.run(BOT.on_batch)
