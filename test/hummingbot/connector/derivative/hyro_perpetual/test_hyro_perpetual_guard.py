import asyncio
import json
import re
import time
from dataclasses import replace
from decimal import Decimal
from test.hummingbot.connector.derivative.hyro_perpetual.test_hyro_perpetual_derivative import BASE_URL, ok, url
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase

from aioresponses import aioresponses
from bidict import bidict

from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_derivative import HyroPerpetualDerivative
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_guard import DAY_MS, GuardSettings
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_utils import HyroPerpetualConfigMap
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType

MIDNIGHT = int(time.time() * 1000) // DAY_MS * DAY_MS
YESTERDAY = str(MIDNIGHT - 1000)
TODAY = str(MIDNIGHT)


def position(**changes):
    return {"avgPrice": "50000", "createdTime": TODAY, "leverage": "10", "positionIdx": 0, "positionValue": "50",
            "side": "Buy", "size": "0.001", "stopLoss": "", "symbol": "BTCUSDT", **changes}


def trade(net_pnl, **changes):
    return {"avgEntryPrice": "50000", "netPnl": net_pnl, "openedTime": TODAY, "qty": "0.001", "side": "Sell",
            "symbol": "BTCUSDT", "updatedTime": TODAY, **changes}


def order(quantity, **changes):
    return {"leavesQty": quantity, "positionIdx": 0, "price": "50000", "reduceOnly": False, "side": "Buy",
            "symbol": "BTCUSDT", "triggerPrice": "", **changes}


# The rules of Hyro's 5000 USDT trial.
TRIAL = {"starting_balance": "5000", "daily_loss_pct": "5", "total_loss_pct": "10", "trade_loss_pct": "3"}


class HyroPerpetualGuardTests(IsolatedAsyncioWrapperTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.connector = self.create_connector(**TRIAL)

    def create_connector(self, trading_pairs=("BTC-USDT",), **limits):
        connector = HyroPerpetualDerivative(
            hyro_perpetual_api_key="key", hyro_perpetual_secret_key="secret", trading_pairs=list(trading_pairs),
            **limits)
        connector._set_trading_pair_symbol_map(bidict({"BTCUSDT": "BTC-USDT", "DOGEUSDT": "DOGE-USDT"}))
        connector._time_synchronizer.add_time_offset_ms_sample(0)
        connector._trading_rules["BTC-USDT"] = TradingRule("BTC-USDT", min_price_increment=Decimal("0.1"))
        return connector

    def mock_account(
        self, api, balance, equity=None, closed=(), positions=(), older_trades=False, orders=(), margin="0", repeat=False
    ):
        api.get(url("v5/order/realtime"), body=ok({"list": list(orders)}), repeat=repeat)
        api.get(url("v5/account/wallet-balance"), body=ok({"list": [
            {"totalWalletBalance": balance, "totalEquity": equity or balance, "totalInitialMargin": margin}]}),
            repeat=repeat)
        api.get(url("v5/position/closed-pnl"), body=ok(
            {"list": list(closed), "nextPageCursor": "older" if older_trades else ""}), repeat=repeat)
        api.get(re.compile(re.escape(BASE_URL) + r"v5/position/list\?.*settleCoin.*"), body=ok(
            {"list": list(positions), "nextPageCursor": ""}), repeat=repeat)

    @staticmethod
    def mock_market(api, leverage="10", **changes):
        api.get(url("v5/market/tickers"), body=ok({"list": [{"lastPrice": "50000"}]}), repeat=True)
        api.get(re.compile(re.escape(BASE_URL) + r"v5/position/list\?.*symbol=.*"), body=ok(
            {"list": [position(**{"size": "0", "side": "", "leverage": leverage, **changes})]}), repeat=True)

    @staticmethod
    def posted(api, path):
        return [json.loads(call.kwargs["data"]) for (method, address), calls in api.requests.items()
                if method == "POST" and address.path == f"/{path}" for call in calls]

    async def place(self, connector, action=PositionAction.OPEN, amount="0.001", pair="BTC-USDT", order_id="id",
                    side=TradeType.BUY, order_type=OrderType.LIMIT):
        return await connector._place_order(
            order_id, pair, Decimal(amount), side, order_type, Decimal("50000"), action)

    @aioresponses()
    async def test_losses_match_the_figures_hyro_reports(self, api):
        # Recorded on 2026-12-26, when Hyro reported a daily loss of 0.0310248 and a total loss of 44.059483214.
        self.mock_account(api, "4955.940516786", closed=[
            trade("-0.0310248"), trade("-5.0611776", updatedTime=YESTERDAY, openedTime=YESTERDAY)], older_trades=True)
        status = await self.connector.account_status()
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
        self.assertEqual(Decimal("110"), (await self.connector.account_status()).daily_loss)

    @aioresponses()
    async def test_new_positions_are_blocked_for_the_day_but_closing_is_not(self, api):
        self.mock_market(api)
        self.mock_account(api, "4850", closed=[trade("-150")], repeat=True)
        with self.assertRaisesRegex(IOError, "today's loss 150.00 USDT"):
            await self.place(self.connector, PositionAction.OPEN)
        # The loss shrinks below the limit, the block stays.
        self.connector._account_status = replace(self.connector._account_status, daily_loss=Decimal("100"))
        self.assertIsNone(self.connector._account_status.breach)
        self.connector._account_status_time = time.monotonic() + 60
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
        connector = self.create_connector(trading_pairs=(), **TRIAL)
        self.mock_market(api)
        self.mock_account(api, "5000")
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        self.assertEqual("1", (await self.place(connector, PositionAction.OPEN))[0])

    @aioresponses()
    async def test_total_loss_blocks_new_positions(self, api):
        self.mock_market(api)
        self.mock_account(api, "4700", repeat=True)
        with self.assertRaisesRegex(IOError, "total loss 300.00 USDT"):
            await self.place(self.connector, PositionAction.OPEN)

    @aioresponses()
    async def test_nothing_is_opened_when_the_losses_are_unknown(self, api):
        self.mock_market(api)
        api.get(url("v5/order/realtime"), status=500)
        with self.assertRaises(IOError):
            await self.place(self.connector)
        with self.assertRaisesRegex(ValueError, "starting_balance"):
            await self.place(self.create_connector(starting_balance=""))
        self.assertEqual([], self.posted(api, "v5/order/create"))

    async def stop_for(self, api, **changes):
        self.mock_account(api, "5000", positions=[position(**changes)])
        api.post(url("v5/position/trading-stop"), body=ok({}))
        before = len(self.posted(api, "v5/position/trading-stop"))
        await self.connector.account_status(max_age=0)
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
        await self.connector.account_status()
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

    @aioresponses()
    async def test_only_the_accounts_coins_can_be_opened(self, api):
        self.mock_market(api)
        with self.assertRaisesRegex(IOError, "may only trade BTC,ETH, not DOGE"):
            await self.place(self.connector, pair="DOGE-USDT")
        self.assertEqual([], self.posted(api, "v5/order/create"))
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        await self.place(self.connector, PositionAction.CLOSE, pair="DOGE-USDT")
        self.assertTrue(GuardSettings(coins="all").allows_coin("DOGE"))
        self.assertTrue(GuardSettings(coins=" sol , doge").allows_coin("DOGE"))

    @aioresponses()
    async def test_the_value_of_all_positions_is_capped(self, api):
        connector = self.create_connector(**TRIAL, max_position_value="500")
        self.mock_market(api)
        # 300 in a position, 100 in an order that opens and one that only closes.
        self.mock_account(api, "5000", positions=[position(positionValue="300", stopLoss="49900")], orders=[
            order("0.002"),
            order("0.006", side="Sell", price="", triggerPrice="49900", reduceOnly=True)], repeat=True)
        with self.assertRaisesRegex(IOError, "550.00 USDT, more than 500.00"):
            await self.place(connector, amount="0.003")
        # Two orders sent together fit one by one, but not both.
        results = await asyncio.gather(*(
            connector._reserve_order(
                order_id, "BTC-USDT", Decimal("0.0015"), TradeType.BUY, Decimal("50000"), PositionAction.OPEN, Decimal("10"))
            for order_id in "ab"),
            return_exceptions=True)
        self.assertEqual([None, IOError], [result and type(result) for result in results])

    @aioresponses()
    async def test_strategies_can_always_close(self, api):
        # In one-way mode their closing orders carry PositionAction.OPEN. Here every rule speaks against a new position.
        connector = self.create_connector(**TRIAL, max_position_value="50", coins="SOL")
        self.mock_market(api, size="0.001", side="Buy")
        self.mock_account(api, "4700", closed=[trade("300")], positions=[position(stopLoss="49900")], repeat=True)
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}), repeat=True)
        for order_type in (OrderType.MARKET, OrderType.LIMIT):
            await self.place(connector, side=TradeType.SELL, order_type=order_type)
        self.assertEqual(
            [("Sell", True), ("Sell", True)],
            [(sent["side"], sent["reduceOnly"]) for sent in self.posted(api, "v5/order/create")])
        # More than the position would open one on the other side, the same side would add to it.
        for changes in ({"side": TradeType.SELL, "amount": "0.002"}, {"side": TradeType.BUY}):
            for order_type in (OrderType.MARKET, OrderType.LIMIT):
                with self.assertRaisesRegex(IOError, "Hyro guard"):
                    await self.place(connector, order_type=order_type, **changes)
        self.assertEqual(2, len(self.posted(api, "v5/order/create")))

    @aioresponses()
    async def test_a_strategy_can_close_while_the_account_cannot_be_read(self, api):
        self.mock_market(api, size="0.001", side="Sell")
        api.get(url("v5/order/realtime"), status=500, repeat=True)
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}), repeat=True)
        await self.place(self.connector, order_type=OrderType.MARKET)
        await self.place(self.connector)
        self.assertEqual([True, True], [sent["reduceOnly"] for sent in self.posted(api, "v5/order/create")])

    @aioresponses()
    async def test_orders_that_close_do_not_use_up_the_cap(self, api):
        connector = self.create_connector(**TRIAL, max_position_value="120")
        self.mock_market(api, size="0.001", side="Buy")
        # A take profit without reduce-only, the way strategies place it.
        self.mock_account(api, "5000", positions=[position(stopLoss="49900")], orders=[order("0.001", side="Sell")],
                          repeat=True)
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}), repeat=True)
        await self.place(connector)
        self.assertFalse(self.posted(api, "v5/order/create")[0]["reduceOnly"])
        # 0.001 long, and 0.004 to sell if all of it fills: 0.003 short.
        with self.assertRaisesRegex(IOError, "150.00 USDT, more than 120.00"):
            await self.place(connector, side=TradeType.SELL, amount="0.003", order_id="other")

    @aioresponses()
    async def test_hedge_mode_keeps_both_sides_apart(self, api):
        connector = self.create_connector(**TRIAL, max_position_value="75")
        connector._perpetual_trading.set_position_mode(PositionMode.HEDGE)
        api.get(re.compile(re.escape(BASE_URL) + r"v5/position/list\?.*symbol=.*"), body=ok({"list": [
            position(positionIdx=1), position(positionIdx=2, side="", size="0")]}), repeat=True)
        api.get(url("v5/market/tickers"), body=ok({"list": [{"lastPrice": "50000"}]}), repeat=True)
        self.mock_account(api, "5000", positions=[position(positionIdx=1, stopLoss="49900")], repeat=True)
        # Selling to open is a second position there, not the end of the first.
        with self.assertRaisesRegex(IOError, "100.00 USDT, more than 75.00"):
            await self.place(connector, side=TradeType.SELL, order_type=OrderType.MARKET)

    @aioresponses()
    async def test_a_failed_order_does_not_use_up_the_cap(self, api):
        connector = self.create_connector(**TRIAL, max_position_value="60")
        self.mock_market(api)
        self.mock_account(api, "5000", repeat=True)
        api.post(url("v5/order/create"), body=json.dumps({"retCode": 110007, "retMsg": "not enough"}))
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        with self.assertRaisesRegex(IOError, "not enough"):
            await self.place(connector)
        await self.place(connector)

    @aioresponses()
    async def test_limits_of_funded_accounts(self, api):
        self.mock_market(api, leverage="1")
        self.mock_account(api, "5000", margin="1100", repeat=True)
        # 25% of 5000 less the reserve.
        with self.assertRaisesRegex(IOError, "1150.00 USDT of margin would be in use, more than 1125.00"):
            await self.place(self.connector)
        with self.assertRaisesRegex(IOError, "10000.00 USDT, more than 9000.00"):
            await self.place(self.connector, amount="0.2")

    @aioresponses()
    async def test_no_new_position_after_the_daily_profit(self, api):
        self.mock_market(api)
        self.mock_account(api, "5200", closed=[trade("150"), trade("50")], repeat=True)
        with self.assertRaisesRegex(IOError, "closed profit has reached 200.00"):
            await self.place(self.connector)
        # It is not a loss: open positions are left alone.
        self.assertIsNone(await self.connector.loss_breach())
        connector = self.create_connector(**TRIAL, daily_profit_stop_pct="0")
        api.post(url("v5/order/create"), body=ok({"orderId": "1"}))
        await self.place(connector)

    @aioresponses()
    async def test_a_market_order_is_valued_at_the_last_price(self, api):
        connector = self.create_connector(**TRIAL, max_position_value="49")
        self.mock_market(api)
        self.mock_account(api, "5000", repeat=True)
        with self.assertRaisesRegex(IOError, "50.00 USDT, more than 49.00"):
            await connector._place_order(
                "id", "BTC-USDT", Decimal("0.001"), TradeType.BUY, OrderType.MARKET, Decimal("NaN"), PositionAction.OPEN)

    @aioresponses()
    async def test_accounts_keep_their_own_limits(self, api):
        small = self.create_connector(starting_balance="2500")
        self.mock_account(api, "2500")
        self.mock_account(api, "5000")
        self.assertEqual((Decimal("45"), Decimal("75")), (lambda s: (s.daily_limit, s.total_limit))(
            await small.account_status()))
        self.assertEqual(Decimal("150"), (await self.connector.account_status()).daily_limit)

    def test_invalid_settings_are_refused(self):
        for value in ("5%", "-1", "101", "NaN"):
            with self.assertRaisesRegex(ValueError, "daily_loss_pct"):
                self.create_connector(daily_loss_pct=value)
            with self.assertRaisesRegex(ValueError, "daily_loss_pct"):
                HyroPerpetualConfigMap(
                    hyro_perpetual_api_key="key", hyro_perpetual_secret_key="secret", daily_loss_pct=value)

    def test_limits_are_part_of_the_key(self):
        # Keys saved before the limits existed still load, and what is left empty gets the default.
        keys = {"hyro_perpetual_api_key": "key", "hyro_perpetual_secret_key": "secret"}
        config = HyroPerpetualConfigMap(**keys, starting_balance="2500", coins="")
        self.assertEqual((Decimal("2500"), "BTC,ETH"), (config.starting_balance, config.coins))
        limits = HyroPerpetualConfigMap(**keys).model_dump(exclude={"connector", *keys})
        self.assertEqual(GuardSettings(), GuardSettings(**limits))
