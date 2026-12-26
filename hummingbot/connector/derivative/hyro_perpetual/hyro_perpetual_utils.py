from dataclasses import fields
from decimal import Decimal
from typing import Any

from pydantic import ConfigDict, Field, SecretStr, ValidationInfo, field_validator

from hummingbot.client.config.config_data_types import BaseConnectorConfigMap
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_guard import GuardSettings
from hummingbot.core.data_type.trade_fee import TradeFeeSchema

# Rates Hyro reported on real executions (feeRateBps: 2 maker, 4 taker).
DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=Decimal("0.0002"),
    taker_percent_fee_decimal=Decimal("0.0004"),
)

CENTRALIZED = True

EXAMPLE_PAIR = "BTC-USDT"


def limit_field(name: str, prompt: str) -> Any:
    default = getattr(GuardSettings, name)
    return Field(default=default, json_schema_extra={
        "prompt": f"{prompt} (default {default})" if default else prompt,
        "is_connect_key": True,  # Hands the value to the connector together with the key.
        "prompt_on_new": True,
    })


class HyroPerpetualConfigMap(BaseConnectorConfigMap):
    connector: str = "hyro_perpetual"
    hyro_perpetual_api_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Hyro API key",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    hyro_perpetual_secret_key: SecretStr = Field(
        default=...,
        json_schema_extra={
            "prompt": "Enter your Hyro API secret",
            "is_secure": True,
            "is_connect_key": True,
            "prompt_on_new": True,
        }
    )
    starting_balance: Decimal = limit_field(
        "starting_balance", "REQUIRED to trade: starting balance of this Hyro account in USDT, for example 2500")
    daily_loss_pct: Decimal = limit_field("daily_loss_pct", "Hyro's daily loss limit in %")
    total_loss_pct: Decimal = limit_field("total_loss_pct", "Hyro's maximum loss in %")
    trade_loss_pct: Decimal = limit_field("trade_loss_pct", "Largest loss of one position in %")
    guard_pct: Decimal = limit_field("guard_pct", "Share of these three limits that may be used, in %")
    stop_loss_pct: Decimal = limit_field("stop_loss_pct", "Widest stop kept on Hyro, in % from the entry price")
    daily_profit_stop_pct: Decimal = limit_field(
        "daily_profit_stop_pct", "Closed profit in % after which no position is opened that day, 0 for none")
    max_position_value: Decimal = limit_field(
        "max_position_value", "Largest value of all positions together in USDT, 0 for 1.8 times the starting balance")
    coins: str = limit_field("coins", "Coins this account may trade, or ALL. Use different ones for each account")
    model_config = ConfigDict(title="hyro_perpetual")

    @field_validator(*(field.name for field in fields(GuardSettings)), mode="before")
    @classmethod
    def validate_limit(cls, value: Any, info: ValidationInfo):
        return getattr(GuardSettings.parse({info.field_name: value}), info.field_name)


KEYS = HyroPerpetualConfigMap.model_construct()
