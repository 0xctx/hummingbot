import logging
from typing import Optional

from hummingbot.data_feed.candles_feed.bybit_perpetual_candles.bybit_perpetual_candles import BybitPerpetualCandles
from hummingbot.data_feed.candles_feed.hyro_perpetual_candles import constants as CONSTANTS
from hummingbot.logger import HummingbotLogger


class HyroPerpetualCandles(BybitPerpetualCandles):
    """Bybit v5 klines served by the Hyro simulator."""

    _logger: Optional[HummingbotLogger] = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @property
    def name(self):
        return f"hyro_perpetual_{self._trading_pair}"

    @property
    def rest_url(self):
        return CONSTANTS.REST_URL

    @property
    def wss_url(self):
        return CONSTANTS.WSS_URL
