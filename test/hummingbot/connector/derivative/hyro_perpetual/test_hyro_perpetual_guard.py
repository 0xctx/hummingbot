import json
import os
import time
from decimal import Decimal
from test.hummingbot.connector.derivative.hyro_perpetual.test_hyro_perpetual_derivative import ok, url
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import patch

from aioresponses import aioresponses
from bidict import bidict

from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_derivative import HyroPerpetualDerivative
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_guard import DAY_MS, GuardSettings
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType

MIDNIGHT = int(time.time() * 1000) // DAY_MS * DAY_MS
YESTERDAY = str(MIDNIGHT - 1000)
TODAY = str(MIDNIGHT)


def position(**changes):
    return {"avgPrice": "50000", "createdTime": TODAY, "positionIdx": 0, "side": "Buy", "size": "0.001",
            "stopLoss": "", "symbol": "BTCUSDT", **changes}


def trade(net_pnl, **changes):
    return {"avgEntryPrice": "50000", "netPnl": net_pnl, "openedTime": TODAY, "qty": "0.001", "side": "Sell",
            "symbol": "BTCUSDT", "updatedTime": TODAY, **changes}


class HyroPerpetualGuardTests(IsolatedAsyncioWrapperTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.connector = self.create_connector(HYRO_STARTING_BALANCE="5000")

    def create_connector(self, **env):
        with patch.dict(os.environ, env):
            connector = HyroPerpetualDerivative(
                hyro_perpetual_api_key="key", hyro_perpetual_secret_key="secret", trading_pairs=["BTC-USDT"])
        connector._set_trading_pair_symbol_map(bidict({"BTCUSDT": "BTC-USDT"}))
        connector._time_synchronizer.add_time_offset_ms_sample(0)
        connector._trading_rules["BTC-USDT"] = TradingRule("BTC-USDT", min_price_increment=Decimal("0.1"))
        return connector

    def mock_account(self, api, balance, equity=None, closed=(), positions=(), older_trades=False):
        api.get(url("v5/account/wallet-balance"), body=ok({"list": [
            {"totalWalletBalance": balance, "totalEquity": equity or balance}]}))
        api.get(url("v5/position/closed-pnl"), body=ok({"list": list(closed), "nextPageCursor": "older" if older_trades else ""}))
        api.get(url("v5/position/list"), body=ok({"list": list(positions), "nextPageCursor": ""}))

    @staticmethod
    def posted(api, path):
        return [json.loads(call.kwargs["data"]) for (method, address), calls in api.requests.items()
                if method == "POST" and address.path == f"/{path}" for call in calls]

    async def place(self, connector, action):
        return await connector._place_order(
            "id", "BTC-USDT", Decimal("0.001"), TradeType.BUY, OrderType.MARKET, Decimal("NaN"), action)

    @aioresponses()
    async def test_losses_match_the_figures_hyro_reports(self, api):
        # Recorded on 2026-12-26, when Hyro reported a daily loss of 0.0310248 and a total loss of 44.059483214.
        self.mock_account(api, "4955.940516786", closed=[
            trade("-0.0310248"), trade("-5.0611776", updatedTime=YESTERDAY, openedTime=YESTERDAY)], older_trades=True)
        status = await self.connector.loss_status()
        self.assertEqual(Decimal("0.0310248"), status.daily_loss)
        self.assertEqual(Decimal("44.059483214"), status.total_loss)
        self.assertEqual((Decimal("150"), Decimal("300")), (status.daily_limit, status.total_limit))
        self.assertIsNone(status.breach)

    @aioresponses()
    async def test_a_gain_held_over_midnight_counts_towards_the_daily_loss(self, api):
        # Long 0.1 from 50000, worth 51000 at midnight and 49900 now: the day started 100 up and is 10 down.
        self.mock_account(api, "5000", equity="4990", positions=[
            position(size="0.1", createdTime=YESTERDAY, stopLoss="49900")])
        api.get(url("v5/market/kline"), body=ok({"list": [
            [str(MIDNIGHT + 60000), "1", "1", "1", "1"], [TODAY, "51000", "1", "1", "1"]]}))
        self.assertEqual(Decimal("110"), (await self.connector.loss_status()).daily_loss)

    @aioresponses()
    async def test_new_positions_are_blocked_for_the_day_but_closing_is_not(self, api):
        self.mock_account(api, "4850", closed=[trade("-150")])
        with self.assertRaisesRegex(IOError, "today's loss 150.00 USDT"):
            await self.place(self.connector, PositionAction.OPEN)
        # The loss shrinks below the limit, the block stays.
        self.connector._loss_status_time = float("-inf")
        self.mock_account(api, "4900", closed=[trade("-100")])
        with self.assertRaisesRegex(IOError, "earlier today"):
            await self.place(self.connector, PositionAction.OPEN)
        self.assertEqual([], self.posted(api, "v5/order/create"))

        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        await self.place(self.connector, PositionAction.CLOSE)
        self.assertEqual(1, len(self.posted(api, "v5/order/create")))

        self.connector._breached_day -= 1
        api.post(url("v5/order/create"), body=ok({"orderId": "2"}))
        await self.place(self.connector, PositionAction.OPEN)

    @aioresponses()
    async def test_a_pair_unknown_at_start_can_be_traded(self, api):
        with patch.dict(os.environ, {"HYRO_STARTING_BALANCE": "5000"}):
            connector = HyroPerpetualDerivative(hyro_perpetual_api_key="key", hyro_perpetual_secret_key="secret")
        connector._set_trading_pair_symbol_map(bidict({"BTCUSDT": "BTC-USDT"}))
        connector._time_synchronizer.add_time_offset_ms_sample(0)
        self.mock_account(api, "5000")
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        self.assertEqual("1", (await self.place(connector, PositionAction.OPEN))[0])

    @aioresponses()
    async def test_total_loss_blocks_new_positions(self, api):
        self.mock_account(api, "4700")
        with self.assertRaisesRegex(IOError, "total loss 300.00 USDT"):
            await self.place(self.connector, PositionAction.OPEN)

    @aioresponses()
    async def test_nothing_is_opened_when_the_losses_are_unknown(self, api):
        api.get(url("v5/position/list"), status=500)
        with self.assertRaises(IOError):
            await self.place(self.connector, PositionAction.OPEN)
        with self.assertRaisesRegex(ValueError, "HYRO_STARTING_BALANCE"):
            await self.place(self.create_connector(HYRO_STARTING_BALANCE=""), PositionAction.OPEN)
        self.assertEqual([], self.posted(api, "v5/order/create"))

    @aioresponses()
    async def test_trailing_drawdown_is_measured_from_the_days_peak(self, api):
        connector = self.create_connector(HYRO_STARTING_BALANCE="5000", HYRO_TRAILING_DRAWDOWN="1")
        for equity, loss in (("5100", "0"), ("5040", "60")):
            self.mock_account(api, "5000", equity=equity)
            self.assertEqual(Decimal(loss), (await connector.loss_status(max_age=0)).daily_loss)

    async def stop_for(self, api, **changes):
        self.mock_account(api, "5000", positions=[position(**changes)])
        api.post(url("v5/position/trading-stop"), body=ok({}))
        before = len(self.posted(api, "v5/position/trading-stop"))
        await self.connector.loss_status(max_age=0)
        return [request["stopLoss"] for request in self.posted(api, "v5/position/trading-stop")[before:]]

    @aioresponses()
    async def test_open_positions_get_a_stop_on_hyro(self, api):
        self.assertEqual(["47500.0"], await self.stop_for(api))
        self.assertEqual([], await self.stop_for(api, stopLoss="47500"))
        # The guard moves its own stop, also further away, when the average entry changes.
        self.assertEqual(["45600.0"], await self.stop_for(api, avgPrice="48000", stopLoss="47500"))
        # A closer stop set by somebody else is kept, a wider one is replaced.
        self.assertEqual([], await self.stop_for(api, stopLoss="49000"))
        self.assertEqual(["47500.0"], await self.stop_for(api, stopLoss="40000"))
        self.assertEqual(["52500.0"], await self.stop_for(api, side="Sell"))
        # 0.1 BTC is 5000 USDT, where the 90 USDT allowed per trade are reached after 1.8%.
        self.assertEqual(["49100.0"], await self.stop_for(api, size="0.1"))

    @aioresponses()
    async def test_a_position_already_past_its_stop_is_closed(self, api):
        self.mock_account(api, "5000", positions=[position()])
        api.post(url("v5/position/trading-stop"), body=json.dumps({"retCode": 110093, "retMsg": "Stop Loss must be"}))
        api.post(url("v5/order/create"), body=ok({}))
        await self.connector.loss_status()
        order = self.posted(api, "v5/order/create")[0]
        self.assertEqual(("Sell", "0.001", True), (order["side"], order["qty"], order["reduceOnly"]))

    @aioresponses()
    async def test_close_everything(self, api):
        api.post(url("v5/order/cancel-all"), body=ok({}))
        api.get(url("v5/position/list"), body=ok({"list": [
            position(positionIdx=1), position(positionIdx=2, side="Sell"), position(size="0", side="")]}))
        api.post(url("v5/order/create"), body=ok({}), repeat=True)
        self.assertEqual(2, await self.connector.close_everything())
        self.assertEqual([("Sell", 1), ("Buy", 2)],
                         [(o["side"], o["positionIdx"]) for o in self.posted(api, "v5/order/create")])

    def test_invalid_settings_are_refused(self):
        for value in ("5%", "-1", "101", "NaN"):
            with patch.dict(os.environ, {"HYRO_DAILY_LOSS_PCT": value}), self.assertRaises(ValueError):
                GuardSettings.from_env()
