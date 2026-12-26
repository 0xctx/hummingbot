"""
The rules of a HyroTrader account. Its limits are saved with its API key and everything else is read from the account
itself, so the API and every bot container reach the same answer without sharing state, also after a restart.
"""
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

DAY_MS = 24 * 60 * 60 * 1000

# Hyro's limits for funded accounts, in % of the starting balance, less a margin for price moves between two readings.
# They are not required during an evaluation, but keeping to them from the start avoids a surprise when funded.
MAX_MARGIN_PCT = Decimal("25") * Decimal("0.9")
MAX_POSITION_VALUE_PCT = Decimal("200") * Decimal("0.9")

ALL_COINS = "ALL"


@dataclass(frozen=True)
class GuardSettings:
    """Percentages refer to the starting balance. The defaults fit Hyro's strictest programme."""

    starting_balance: Decimal = Decimal("0")  # Without it no position can be opened.
    daily_loss_pct: Decimal = Decimal("3")
    total_loss_pct: Decimal = Decimal("5")
    trade_loss_pct: Decimal = Decimal("1")
    # How much of those three allowances may be used, which leaves room for fees and slippage.
    guard_pct: Decimal = Decimal("60")
    # The widest distance between the entry price and the stop kept on Hyro.
    stop_loss_pct: Decimal = Decimal("5")
    # Closed profit of a day after which no new position is opened. 0 turns it off.
    daily_profit_stop_pct: Decimal = Decimal("4")
    # Value of all positions and open orders together, in USDT. 0 leaves only the limit for funded accounts.
    max_position_value: Decimal = Decimal("0")
    coins: str = "BTC,ETH"

    @classmethod
    def parse(cls, values: Dict[str, Any]) -> "GuardSettings":
        """Empty values mean the default: that is what connectors for public data are created with."""
        parsed = {}
        for name, value in values.items():
            text = "" if value is None else str(value).strip()
            if not text:
                continue
            if name == "coins":
                parsed[name] = text
                continue
            limit = Decimal("100") if name.endswith("_pct") else Decimal("Infinity")
            try:
                number = Decimal(text)
                valid = number.is_finite() and Decimal("0") <= number <= limit
            except ArithmeticError:
                valid = False
            if not valid:
                raise ValueError(f"{name} must be a number from 0 to {limit}, not {text!r}")
            parsed[name] = number
        return cls(**parsed)

    def allowance(self, pct: Decimal) -> Decimal:
        return self.starting_balance * pct / 100 * self.guard_pct / 100

    def stop_price(self, entry_price: Decimal, size: Decimal, is_long: bool) -> Decimal:
        distance = min(self.stop_loss_pct / 100, self.allowance(self.trade_loss_pct) / (entry_price * size))
        return entry_price * (1 - distance if is_long else 1 + distance)

    @property
    def coin_list(self) -> List[str]:
        return [coin.strip().upper() for coin in self.coins.split(",") if coin.strip()]

    def allows_coin(self, coin: str) -> bool:
        return ALL_COINS in self.coin_list or coin.upper() in self.coin_list

    @property
    def position_value_limit(self) -> Decimal:
        funded_limit = self.starting_balance * MAX_POSITION_VALUE_PCT / 100
        return min(funded_limit, self.max_position_value) if self.max_position_value else funded_limit

    @property
    def margin_limit(self) -> Decimal:
        return self.starting_balance * MAX_MARGIN_PCT / 100

    @property
    def daily_profit_stop(self) -> Optional[Decimal]:
        return self.starting_balance * self.daily_profit_stop_pct / 100 if self.daily_profit_stop_pct else None


# Symbol and position index. In one-way mode, orders on both sides belong to the same position.
PositionKey = Tuple[str, int]


@dataclass(frozen=True)
class Exposure:
    """Values in USDT of a position (negative if short) and of the open orders that are not reduce-only."""

    position: Decimal = Decimal("0")
    buys: Decimal = Decimal("0")
    sells: Decimal = Decimal("0")

    @property
    def largest(self) -> Decimal:
        """Value of the position if the worse side fills. An order that closes the position adds nothing."""
        return max(abs(self.position), self.position + self.buys, self.sells - self.position)

    def with_order(self, value: Decimal, is_buy: bool) -> "Exposure":
        return replace(self, buys=self.buys + value) if is_buy else replace(self, sells=self.sells + value)


@dataclass(frozen=True)
class PendingOrder:
    key: PositionKey
    is_buy: bool
    value: Decimal
    leverage: Decimal
    accepted: float = float("inf")


@dataclass(frozen=True)
class AccountStatus:
    daily_loss: Decimal
    daily_limit: Decimal
    total_loss: Decimal
    total_limit: Decimal
    closed_profit: Decimal  # Of today.
    exposures: Dict[PositionKey, "Exposure"]
    margin: Decimal  # Of positions and open orders.

    @property
    def breach(self) -> Optional[str]:
        if self.total_loss >= self.total_limit:
            return f"total loss {self.total_loss:.2f} USDT has reached the guard's limit of {self.total_limit:.2f}"
        if self.daily_loss >= self.daily_limit:
            return f"today's loss {self.daily_loss:.2f} USDT has reached the guard's limit of {self.daily_limit:.2f}"
        return None


def read_exposures(positions: List[Dict[str, Any]], orders: List[Dict[str, Any]]) -> Dict[PositionKey, Exposure]:
    exposures = {}
    for position in positions:
        value = Decimal(position["positionValue"])
        exposures[(position["symbol"], int(position["positionIdx"]))] = Exposure(
            position=value if position["side"] == "Buy" else -value)
    for order in orders:
        if not order["reduceOnly"]:
            key = (order["symbol"], int(order["positionIdx"]))
            value = Decimal(order["leavesQty"] or "0") * Decimal(order["price"] or order["triggerPrice"] or "0")
            exposures[key] = exposures.get(key, Exposure()).with_order(value, order["side"] == "Buy")
    return exposures


def value_and_margin(status: AccountStatus, pending: List[PendingOrder]) -> Tuple[Decimal, Decimal]:
    """Value of all positions and the margin in use if these orders were added to the account."""
    exposures, margin = dict(status.exposures), status.margin
    for order in pending:
        before = exposures.get(order.key, Exposure())
        after = exposures[order.key] = before.with_order(order.value, order.is_buy)
        margin += (after.largest - before.largest) / order.leverage
    return sum((exposure.largest for exposure in exposures.values()), Decimal("0")), margin


def held_over_midnight(
    positions: List[Dict[str, Any]], closed_today: List[Dict[str, Any]], midnight_ms: int
) -> List[Tuple[str, Decimal, Decimal]]:
    """(symbol, entry price, signed size) of everything that was open at 00:00 UTC."""
    held = [(p["symbol"], p["avgPrice"], p["size"], p["side"] == "Buy")
            for p in positions if int(p["createdTime"]) < midnight_ms]
    # A closed trade carries the side of the order that closed it.
    held += [(t["symbol"], t["avgEntryPrice"], t["qty"], t["side"] == "Sell")
             for t in closed_today if int(t["openedTime"]) < midnight_ms]
    return [(symbol, Decimal(entry), Decimal(size) * (1 if is_long else -1)) for symbol, entry, size, is_long in held]


def opening_equity(
    wallet_balance: Decimal,
    closed_today: List[Dict[str, Any]],
    held: List[Tuple[str, Decimal, Decimal]],
    midnight_prices: Dict[str, Decimal],
) -> Decimal:
    """
    Equity at 00:00 UTC: today's results taken back out of the balance, plus what positions held over midnight had
    gained by then. A loss they had by then is ignored, which can only make the guard stricter.
    """
    overnight = sum(((midnight_prices[symbol] - entry) * size for symbol, entry, size in held), Decimal("0"))
    return wallet_balance - sum(Decimal(t["netPnl"]) for t in closed_today) + max(overnight, Decimal("0"))
