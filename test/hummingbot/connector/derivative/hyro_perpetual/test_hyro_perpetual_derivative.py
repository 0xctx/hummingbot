import asyncio
import json
import re
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock

from aioresponses import aioresponses
from bidict import bidict

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.derivative.hyro_perpetual import hyro_perpetual_web_utils as web_utils
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_derivative import HyroPerpetualDerivative
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.order_book_message import OrderBookMessageType

BASE_URL = "https://sim-bybit.hyro.trade/"
ORDER_ID = "4137a992-3df3-4cd8-b47e-d76a2ee75cb4"
CLIENT_ORDER_ID = "HummingbotBBCUT6638bfc6ffcb6a60210bb"


def ok(result):
    return json.dumps({"retCode": 0, "retMsg": "OK", "result": result, "retExtInfo": {}, "time": 1798302748977})


def url(path):
    return re.compile(re.escape(BASE_URL + path) + r"(\?.*)?$")


class HyroPerpetualDerivativeTests(IsolatedAsyncioWrapperTestCase):
    """Payloads are trimmed copies of messages recorded from sim-bybit.hyro.trade."""

    def setUp(self) -> None:
        super().setUp()
        self.connector = HyroPerpetualDerivative(
            hyro_perpetual_api_key="key", hyro_perpetual_secret_key="secret", trading_pairs=["BTC-USDT", "ETH-USDT"])
        self.connector._set_trading_pair_symbol_map(bidict({"BTCUSDT": "BTC-USDT", "ETHUSDT": "ETH-USDT"}))
        # Skips the clock request that precedes the first REST call.
        self.connector._time_synchronizer.add_time_offset_ms_sample(0)
        self.source = self.connector._create_order_book_data_source()

    def track_order(self):
        self.connector.start_tracking_order(
            order_id=CLIENT_ORDER_ID, exchange_order_id=ORDER_ID, trading_pair="BTC-USDT", trade_type=TradeType.BUY,
            price=Decimal("46827.30"), amount=Decimal("0.001"), order_type=OrderType.LIMIT,
            position_action=PositionAction.OPEN)
        return self.connector.in_flight_orders[CLIENT_ORDER_ID]

    def position(self):
        positions = list(self.connector.account_positions.values())
        self.assertEqual(1, len(positions))
        return positions[0]

    def test_connector_is_discovered_by_name(self):
        settings = AllConnectorSettings.create_connector_settings()["hyro_perpetual"]
        self.assertEqual("HyroPerpetualDerivative", settings.class_name())
        self.assertEqual("hyro_perpetual", self.connector.name)

    @aioresponses()
    async def test_server_time_comes_from_hyro_in_milliseconds(self, mock_api):
        mock_api.get(url("v5/market/time"), body=ok({"timeNano": "1798302748977133595", "timeSecond": "1798302748"}))
        self.assertEqual(1798302748977, await web_utils.get_current_server_time())

    @aioresponses()
    async def test_balances_use_the_wallet_free_margin(self, mock_api):
        mock_api.get(url("v5/account/wallet-balance"), body=ok({"list": [{
            "coin": [{"coin": "USDT", "equity": "4955.971541586"}], "totalAvailableBalance": "4951.253222838"}]}))
        await self.connector._update_balances()
        self.assertEqual(Decimal("4955.971541586"), self.connector.get_balance("USDT"))
        self.assertEqual(Decimal("4951.253222838"), self.connector.available_balances["USDT"])

    @aioresponses()
    async def test_instruments_are_requested_once(self, mock_api):
        mock_api.get(url("v5/market/instruments-info"), body=ok({"list": [{"symbol": "BTCUSDT"}]}))
        self.assertEqual([{"symbol": "BTCUSDT"}], await self.connector._make_trading_rules_request())

    @aioresponses()
    async def test_position_mode_is_read_and_switched_per_account(self, mock_api):
        mock_api.get(url("v5/account/info"), body=ok({"positionMode": 3}))
        self.assertEqual(PositionMode.HEDGE, await self.connector._fetch_account_position_mode())

        mock_api.post(url("v5/position/switch-mode"), body=ok({}))
        self.assertEqual((True, ""), await self.connector._trading_pair_position_mode_set(PositionMode.HEDGE, "BTC-USDT"))
        request = next(calls[0] for (method, _), calls in mock_api.requests.items() if method == "POST")
        self.assertEqual({"category": "linear", "coin": "USDT", "mode": 3}, json.loads(request.kwargs["data"]))

        mock_api.post(url("v5/position/switch-mode"), body=json.dumps({"retCode": 110024, "retMsg": "position exists"}))
        self.assertEqual((False, "ret_code <110024> - position exists"),
                         await self.connector._trading_pair_position_mode_set(PositionMode.ONEWAY, "BTC-USDT"))

    async def test_one_way_position_events(self):
        self.connector._update_balances = AsyncMock()
        message = {"entryPrice": "49276.80", "leverage": "10", "positionIdx": 0, "positionValue": "49.27446",
                   "side": "Sell", "size": "0.001", "symbol": "BTCUSDT", "unrealisedPnl": "-0.00234"}
        await self.connector._process_account_position_event(message)
        self.assertEqual(Decimal("-0.001"), self.position().amount)
        self.assertEqual(Decimal("49276.80"), self.position().entry_price)
        self.assertEqual(Decimal("-0.00234"), self.position().unrealized_pnl)

        # The closing event carries neither side, entry price nor leverage.
        await self.connector._process_account_position_event(
            {"positionIdx": 0, "positionValue": "0", "side": "", "size": "0", "symbol": "BTCUSDT"})
        self.assertEqual({}, self.connector.account_positions)

    def test_hedge_mode_closes_only_the_flat_leg(self):
        self.connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
        leg = {"avgPrice": "49276.80", "leverage": "10", "size": "0.001", "unrealisedPnl": "0"}
        self.connector._apply_position("BTC-USDT", {**leg, "positionIdx": 1, "side": "Buy"})
        self.connector._apply_position("BTC-USDT", {**leg, "positionIdx": 2, "side": "Sell"})
        self.assertEqual(2, len(self.connector.account_positions))

        self.connector._apply_position("BTC-USDT", {"positionIdx": 1, "side": "", "size": "0"})
        self.assertEqual(Decimal("-0.001"), self.position().amount)

    @aioresponses()
    async def test_closed_order_status_falls_back_to_history(self, mock_api):
        order = self.track_order()
        mock_api.get(url("v5/order/realtime"), body=ok({"list": []}))
        mock_api.get(url("v5/order/history"), body=ok({"list": [
            {"orderId": ORDER_ID, "orderLinkId": CLIENT_ORDER_ID, "orderStatus": "Cancelled"}]}))
        update = await self.connector._request_order_status(order)
        self.assertEqual(OrderState.CANCELED, update.new_state)

    @aioresponses()
    async def test_unknown_order_is_reported_as_not_found(self, mock_api):
        order = self.track_order()
        mock_api.get(url("v5/order/realtime"), body=ok({"list": []}))
        mock_api.get(url("v5/order/history"), body=ok({"list": []}))
        with self.assertRaises(IOError) as context:
            await self.connector._request_order_status(order)
        self.assertTrue(self.connector._is_order_not_found_during_status_update_error(context.exception))

    async def test_order_events(self):
        order = self.track_order()
        # A take profit set by hand: unknown to the bot, with a status Bybit's map lacks.
        self.connector._process_order_event_message(
            {"orderId": "other", "orderLinkId": "", "orderStatus": "Untriggered"})
        self.connector._process_order_event_message(
            {"orderId": ORDER_ID, "orderLinkId": CLIENT_ORDER_ID, "orderStatus": "New"})
        await asyncio.sleep(0.01)
        self.assertEqual(OrderState.OPEN, order.current_state)

    async def test_no_funding_payment_is_reported(self):
        self.assertEqual((0, Decimal("-1"), Decimal("-1")), await self.connector._fetch_last_fee_payment("BTC-USDT"))

    async def test_each_symbol_is_its_own_subscription_argument(self):
        ws = AsyncMock()
        await self.source._subscribe_to_channels(ws, ["BTC-USDT", "ETH-USDT"])
        self.assertEqual(
            [["publicTrade.BTCUSDT", "publicTrade.ETHUSDT"],
             ["orderbook.200.BTCUSDT", "orderbook.200.ETHUSDT"],
             ["tickers.BTCUSDT", "tickers.ETHUSDT"]],
            [call.args[0].payload["args"] for call in ws.send.await_args_list])

    async def test_streamed_book_replaces_the_order_book(self):
        message = {"topic": "orderbook.200.BTCUSDT", "type": "snapshot", "ts": 1798302748977, "data": {
            "a": [["49315.10", "0.457"]], "b": [["49315.00", "7.390"]], "s": "BTCUSDT", "u": 7082714}}
        self.assertEqual(self.source._snapshot_messages_queue_key, self.source._channel_originating_message(message))

        queue = asyncio.Queue()
        await self.source._parse_order_book_snapshot_message(message, queue)
        snapshot = queue.get_nowait()
        self.assertEqual(OrderBookMessageType.SNAPSHOT, snapshot.type)
        self.assertEqual("BTC-USDT", snapshot.trading_pair)
        self.assertEqual((49315.10, 49315.00), (snapshot.asks[0].price, snapshot.bids[0].price))

    async def test_ticker_snapshots_update_funding_info(self):
        queue = asyncio.Queue()
        await self.source._parse_funding_info_message({"topic": "tickers.BTCUSDT", "type": "snapshot", "data": {
            "indexPrice": "49339.67", "markPrice": "49315.10", "nextFundingTime": "1798329600000",
            "fundingRate": "0"}}, queue)
        update = queue.get_nowait()
        self.assertEqual(Decimal("49315.10"), update.mark_price)
        self.assertEqual(Decimal("0"), update.rate)
        self.assertEqual(1798329600, update.next_funding_utc_timestamp)

    def test_control_messages(self):
        self.assertEqual("", self.source._channel_originating_message({"op": "pong"}))
        self.assertEqual("", self.source._channel_originating_message({"op": "subscribe", "success": True}))
        with self.assertRaises(IOError):
            self.source._channel_originating_message(
                {"op": "subscribe", "success": False, "ret_msg": "error:handler not found"})
