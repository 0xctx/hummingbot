from unittest import TestCase

from hummingbot.data_feed.candles_feed.candles_factory import CandlesFactory
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.data_feed.candles_feed.hyro_perpetual_candles import HyroPerpetualCandles


class HyroPerpetualCandlesTests(TestCase):
    def test_factory_builds_a_feed_that_only_uses_hyro(self):
        feed = CandlesFactory.get_candle(CandlesConfig(connector="hyro_perpetual", trading_pair="BTC-USDT", interval="1m"))

        self.assertIsInstance(feed, HyroPerpetualCandles)
        self.assertEqual("hyro_perpetual_BTC-USDT", feed.name)
        self.assertEqual("https://sim-bybit.hyro.trade/v5/market/kline", feed.candles_url)
        self.assertEqual("https://sim-bybit.hyro.trade/v5/market/time", feed.health_check_url)
        self.assertEqual("wss://sim-bybit.hyro.trade/v5/public/linear", feed.wss_url)
        self.assertEqual({"op": "subscribe", "args": ["kline.1.BTCUSDT"]}, feed.ws_subscription_payload())
