"""
HyroTrader's loss rules. Everything is worked out from the account itself, so the API and every bot container reach
the same answer without sharing state, also after a restart.
"""
import os
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

DAY_MS = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class GuardSettings:
    """Each field is read from the environment variable HYRO_<FIELD>. Percentages refer to the starting balance."""

    starting_balance: Decimal = Decimal("0")  # Has no default: without it no position can be opened.
    daily_loss_pct: Decimal = Decimal("5")
    total_loss_pct: Decimal = Decimal("10")
    trade_loss_pct: Decimal = Decimal("3")
    # How much of those three allowances may be used, which leaves room for fees and slippage.
    guard_pct: Decimal = Decimal("60")
    # The widest distance between the entry price and the stop kept on Hyro.
    stop_loss_pct: Decimal = Decimal("5")
    # Hyro's "dynamic" drawdown is measured from the day's highest equity instead of its opening equity.
    trailing_drawdown: Decimal = Decimal("0")

    @classmethod
    def from_env(cls) -> "GuardSettings":
        values = {}
        for field in fields(cls):
            name = f"HYRO_{field.name.upper()}"
            text = os.environ.get(name, "").strip()
            if not text:
                continue
            limit = Decimal("Infinity") if field.name == "starting_balance" else Decimal("100")
            try:
                value = Decimal(text)
                valid = value.is_finite() and Decimal("0") <= value <= limit
            except ArithmeticError:
                valid = False
            if not valid:
                raise ValueError(f"{name} must be a number from 0 to {limit}, not {text!r}")
            values[field.name] = value
        return cls(**values)

    def allowance(self, pct: Decimal) -> Decimal:
        return self.starting_balance * pct / 100 * self.guard_pct / 100

    def stop_price(self, entry_price: Decimal, size: Decimal, is_long: bool) -> Decimal:
        distance = min(self.stop_loss_pct / 100, self.allowance(self.trade_loss_pct) / (entry_price * size))
        return entry_price * (1 - distance if is_long else 1 + distance)


@dataclass(frozen=True)
class LossStatus:
    daily_loss: Decimal
    daily_limit: Decimal
    total_loss: Decimal
    total_limit: Decimal

    @property
    def breach(self) -> Optional[str]:
        if self.total_loss >= self.total_limit:
            return f"total loss {self.total_loss:.2f} USDT has reached the guard's limit of {self.total_limit:.2f}"
        if self.daily_loss >= self.daily_limit:
            return f"today's loss {self.daily_loss:.2f} USDT has reached the guard's limit of {self.daily_limit:.2f}"
        return None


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
