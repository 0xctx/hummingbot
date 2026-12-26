import asyncio
import time
from dataclasses import replace
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from hummingbot.connector.derivative.bybit_perpetual import (
    bybit_perpetual_constants as BYBIT_CONSTANTS,
    bybit_perpetual_web_utils as bybit_web_utils,
)
from hummingbot.connector.derivative.bybit_perpetual.bybit_perpetual_derivative import BybitPerpetualDerivative
from hummingbot.connector.derivative.hyro_perpetual import (
    hyro_perpetual_constants as CONSTANTS,
    hyro_perpetual_web_utils as web_utils,
)
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_api_order_book_data_source import (
    HyroPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.derivative.hyro_perpetual.hyro_perpetual_guard import (
    DAY_MS,
    AccountStatus,
    GuardSettings,
    PendingOrder,
    held_over_midnight,
    opening_equity,
    read_exposures,
    value_and_margin,
)
from hummingbot.connector.derivative.position import Position
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PositionSide, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


class HyroPerpetualDerivative(BybitPerpetualDerivative):
    """
    HyroTrader's simulator (https://sim-bybit.hyro.trade). It implements a subset of Bybit's v5 API for USDT
    perpetuals, so this class only overrides what differs from Bybit.
    """

    web_utils = web_utils

    def __init__(
        self,
        balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
        rate_limits_share_pct: Decimal = Decimal("100"),
        hyro_perpetual_api_key: str = None,
        hyro_perpetual_secret_key: str = None,
        trading_pairs: Optional[List[str]] = None,
        trading_required: bool = True,
        domain: str = CONSTANTS.DEFAULT_DOMAIN,
        **guard_settings: Any,
    ):
        self.guard_settings = GuardSettings.parse(guard_settings)
        self._rate_limited_pairs = set(trading_pairs or [])
        self._status_lock = asyncio.Lock()
        self._account_status: Optional[AccountStatus] = None
        self._account_status_time = float("-inf")
        self._breached_day: Optional[int] = None
        # Orders the last reading of the account may not include yet.
        self._recent_orders: Dict[str, PendingOrder] = {}
        self._midnight_prices: Dict[Tuple[int, str], Decimal] = {}
        self._own_stops: Dict[Tuple[str, int], Decimal] = {}
        super().__init__(
            balance_asset_limit=balance_asset_limit,
            rate_limits_share_pct=rate_limits_share_pct,
            bybit_perpetual_api_key=hyro_perpetual_api_key,
            bybit_perpetual_secret_key=hyro_perpetual_secret_key,
            trading_pairs=trading_pairs,
            trading_required=trading_required,
            domain=domain,
        )

    @property
    def name(self) -> str:
        return CONSTANTS.EXCHANGE_NAME

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return super().rate_limits_rules + CONSTANTS.RATE_LIMITS

    def supported_position_modes(self) -> List[PositionMode]:
        return [PositionMode.ONEWAY, PositionMode.HEDGE]

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        # Bybit's default time provider always asks api.bybit.com, whatever the domain.
        return bybit_web_utils.build_api_factory(
            throttler=self._throttler,
            time_synchronizer=self._time_synchronizer,
            time_provider=lambda: web_utils.get_current_server_time(throttler=self._throttler, domain=self._domain),
            auth=self._auth,
        )

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return HyroPerpetualAPIOrderBookDataSource(
            self.trading_pairs,
            connector=self,
            api_factory=self._web_assistants_factory,
            domain=self._domain,
        )

    async def _make_trading_pairs_request(self) -> Any:
        return await self._request_instruments()

    async def _make_trading_rules_request(self) -> Any:
        return await self._request_instruments()

    async def _request_instruments(self) -> List[Dict[str, Any]]:
        # Hyro ignores the category: asking for inverse contracts returns the linear ones again.
        response = await self._api_get(
            path_url=self.trading_pairs_request_path, params={"category": "linear", "limit": 1000})
        self._validate_exchange_response(response)
        return response["result"]["list"]

    async def _fetch_account_position_mode(self) -> Optional[PositionMode]:
        response = await self._api_get(path_url=CONSTANTS.ACCOUNT_INFO_PATH_URL, is_auth_required=True)
        self._validate_exchange_response(response)
        return CONSTANTS.POSITION_MODES.get(response["result"]["positionMode"])

    async def _trading_pair_position_mode_set(self, mode: PositionMode, trading_pair: str) -> Tuple[bool, str]:
        # Hyro switches the whole account ("only the coin form of switch-mode is supported").
        response = await self._api_post(
            path_url=BYBIT_CONSTANTS.SET_POSITION_MODE_URL,
            data={
                "category": "linear",
                "coin": CONSTANTS.COLLATERAL_TOKEN,
                "mode": BYBIT_CONSTANTS.POSITION_MODE_MAP[mode]},
            is_auth_required=True)
        if response["retCode"] in (BYBIT_CONSTANTS.RET_CODE_OK, BYBIT_CONSTANTS.RET_CODE_MODE_NOT_MODIFIED):
            return True, ""
        return False, f"{self._format_ret_code_for_print(response['retCode'])} - {response['retMsg']}"

    async def _update_balances(self):
        # Hyro has no v5/account/withdrawal; the wallet response already carries the free margin.
        response = await self._api_get(
            path_url=BYBIT_CONSTANTS.GET_WALLET_BALANCE_PATH_URL,
            params={"accountType": "UNIFIED"},
            is_auth_required=True)
        self._validate_exchange_response(response)
        account = response["result"]["list"][0]

        total_balances = {coin["coin"]: Decimal(coin["equity"]) for coin in account["coin"]}
        self._account_balances.clear()
        self._account_balances.update(total_balances)
        self._account_available_balances.clear()
        self._account_available_balances.update({
            coin: max(Decimal(account["totalAvailableBalance"]), Decimal("0"))
            if coin == CONSTANTS.COLLATERAL_TOKEN else Decimal("0")
            for coin in total_balances
        })

    async def _update_positions(self):
        for trading_pair in self._trading_pairs:
            response = await self._api_get(
                path_url=BYBIT_CONSTANTS.GET_POSITIONS_PATH_URL,
                params={
                    "category": "linear",
                    "symbol": await self.exchange_symbol_associated_to_pair(trading_pair)},
                is_auth_required=True,
                trading_pair=trading_pair)
            self._validate_exchange_response(response)
            for position in response["result"]["list"]:
                self._apply_position(trading_pair, position)

    async def _process_account_position_event(self, position_msg: Dict[str, Any]):
        trading_pair = await self.trading_pair_associated_to_exchange_symbol(symbol=position_msg["symbol"])
        self._apply_position(trading_pair, position_msg)
        safe_ensure_future(self._update_balances())
        if self.guard_settings.starting_balance and Decimal(str(position_msg["size"] or "0")):
            safe_ensure_future(self._refresh_after_position_event())

    def _apply_position(self, trading_pair: str, data: Dict[str, Any]):
        # A flat leg has an empty side, so in hedge mode only positionIdx tells which leg was closed.
        position_idx = int(data.get("positionIdx") or 0)
        is_long = (position_idx == BYBIT_CONSTANTS.POSITION_IDX_HEDGE_BUY
                   or position_idx == BYBIT_CONSTANTS.POSITION_IDX_ONEWAY and data["side"] == "Buy")
        position_side = PositionSide.LONG if is_long else PositionSide.SHORT
        position_key = self._perpetual_trading.position_key(trading_pair, position_side)
        amount = Decimal(str(data["size"] or "0"))
        if amount == Decimal("0"):
            self._perpetual_trading.remove_position(position_key)
            return
        self._perpetual_trading.set_position(position_key, Position(
            trading_pair=trading_pair,
            position_side=position_side,
            unrealized_pnl=Decimal(str(data.get("unrealisedPnl") or "0")),
            entry_price=Decimal(str(data.get("avgPrice") or data.get("entryPrice"))),
            amount=amount if is_long else -amount,
            leverage=Decimal(str(data["leverage"])),
        ))

    async def _request_order_status_data(self, tracked_order: InFlightOrder) -> Dict:
        # Hyro drops an order from v5/order/realtime as soon as it is filled or cancelled.
        response = await super()._request_order_status_data(tracked_order=tracked_order)
        if response["result"]["list"]:
            return response
        params = {
            "category": "linear",
            "symbol": await self.exchange_symbol_associated_to_pair(tracked_order.trading_pair)}
        if tracked_order.exchange_order_id is not None:
            params["orderId"] = tracked_order.exchange_order_id
        else:
            params["orderLinkId"] = tracked_order.client_order_id
        response = await self._api_get(
            path_url=CONSTANTS.ORDER_HISTORY_PATH_URL, params=params, is_auth_required=True)
        self._validate_exchange_response(response)
        orders = [order for order in response["result"]["list"]
                  if order["orderLinkId"] == tracked_order.client_order_id]
        if not orders:
            raise IOError(f"{BYBIT_CONSTANTS.RET_MSG_ORDER_NOT_EXISTS}: {tracked_order.client_order_id}")
        response["result"]["list"] = orders
        return response

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        response = await self._request_order_status_data(tracked_order=tracked_order)
        return self._order_update(tracked_order, response["result"]["list"][0])

    def _process_order_event_message(self, order_msg: Dict[str, Any]):
        # Orders placed outside this bot (manually, or a position's TP/SL) arrive here too and are not tracked.
        tracked_order = self._order_tracker.all_updatable_orders.get(str(order_msg["orderLinkId"]))
        if tracked_order is not None:
            self._order_tracker.process_order_update(self._order_update(tracked_order, order_msg))

    def _order_update(self, tracked_order: InFlightOrder, order_msg: Dict[str, Any]) -> OrderUpdate:
        return OrderUpdate(
            trading_pair=tracked_order.trading_pair,
            update_timestamp=self.current_timestamp,
            new_state=CONSTANTS.ORDER_STATE[order_msg["orderStatus"]],
            client_order_id=tracked_order.client_order_id,
            exchange_order_id=order_msg["orderId"],
        )

    async def _fetch_last_fee_payment(self, trading_pair: str) -> Tuple[int, Decimal, Decimal]:
        # Hyro has no v5/account/transaction-log, so funding payments cannot be itemised. They still reach the
        # wallet balance; (0, -1, -1) is the base class's "no payment known" value.
        return 0, Decimal("-1"), Decimal("-1")

    async def _api_request(self, path_url, *args, trading_pair: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        # hummingbot-api starts connectors without trading pairs, and Bybit's limits only cover those given at start.
        if trading_pair is not None and trading_pair not in self._rate_limited_pairs:
            self._throttler.add_rate_limits(bybit_web_utils.build_rate_limits([trading_pair]))
            self._rate_limited_pairs.add(trading_pair)
        return await super()._api_request(path_url, *args, trading_pair=trading_pair, **kwargs)

    # === Loss guard ===

    async def _place_order(
        self,
        order_id: str,
        trading_pair: str,
        amount: Decimal,
        trade_type: TradeType,
        order_type: OrderType,
        price: Decimal,
        position_action: PositionAction = PositionAction.NIL,
        **kwargs,
    ) -> Tuple[str, float]:
        async def send(action: PositionAction) -> Tuple[str, float]:
            return await super(HyroPerpetualDerivative, self)._place_order(
                order_id, trading_pair, amount, trade_type, order_type, price, action, **kwargs)

        if position_action == PositionAction.CLOSE:
            return await send(PositionAction.CLOSE)

        # In one-way mode Hummingbot's strategies also close with PositionAction.OPEN, so what counts is the position.
        # Such an order is sent as reduce-only: it is always allowed and can never open anything.
        position = await self._current_position(trading_pair, trade_type, position_action)
        size = Decimal(position["size"] or "0")
        only_closes = amount <= size and (position["side"] == "Buy") != (trade_type == TradeType.BUY)
        if only_closes and order_type == OrderType.MARKET:
            return await send(PositionAction.CLOSE)
        try:
            # Any failure to read the account ends up here as an exception, and nothing is opened.
            await self._reserve_order(
                order_id, trading_pair, amount, trade_type, price, position_action, Decimal(position["leverage"]))
        except Exception as refusal:
            if only_closes:
                return await send(PositionAction.CLOSE)
            # The base class only shows a general message, which blames the API key.
            self.logger().warning(f"{trade_type.name} {amount} {trading_pair} was not sent. {refusal}")
            raise
        try:
            result = await send(position_action)
        except BaseException:
            self._recent_orders.pop(order_id, None)
            raise
        self._recent_orders[order_id] = replace(self._recent_orders[order_id], accepted=time.monotonic())
        return result

    async def _reserve_order(
        self,
        order_id: str,
        trading_pair: str,
        amount: Decimal,
        trade_type: TradeType,
        price: Decimal,
        position_action: PositionAction,
        leverage: Decimal,
    ):
        """Raises if the order would break a rule of the account, otherwise counts it until a reading includes it."""
        coin = trading_pair.split("-")[0]
        if not self.guard_settings.allows_coin(coin):
            raise IOError(f"Hyro guard: this account may only trade {self.guard_settings.coins}, not {coin}")
        # The first reading of the account is done alongside, the check below then finds it fresh.
        last_price, _ = await asyncio.gather(self._get_last_traded_price(trading_pair), self.account_status())
        if not price.is_finite() or price <= 0:
            price = Decimal(str(last_price))
        order = PendingOrder(
            key=(await self.exchange_symbol_associated_to_pair(trading_pair),
                 self._get_position_idx(trade_type, position_action)),
            is_buy=trade_type == TradeType.BUY, value=amount * price, leverage=leverage)

        for max_age in (CONSTANTS.ACCOUNT_STATUS_MAX_AGE, 0):
            refusal = await self.loss_breach(max_age) or self._size_refusal(order)
            # Nothing is awaited between the check and this line, so orders sent together cannot overlook each other.
            if refusal is None:
                self._recent_orders[order_id] = order
                return
            # Orders cancelled or closed since the last reading may have made room.
        raise IOError(f"Hyro guard: new positions are blocked, {refusal}")

    def _size_refusal(self, order: PendingOrder) -> Optional[str]:
        settings, status = self.guard_settings, self._account_status
        if settings.daily_profit_stop is not None and status.closed_profit >= settings.daily_profit_stop:
            return f"today's closed profit has reached {settings.daily_profit_stop:.2f} USDT"
        value, margin = value_and_margin(status, [*self._recent_orders.values(), order])
        if value > settings.position_value_limit:
            return f"all positions would be worth {value:.2f} USDT, more than {settings.position_value_limit:.2f}"
        if margin > settings.margin_limit:
            return f"{margin:.2f} USDT of margin would be in use, more than {settings.margin_limit:.2f}"
        return None

    async def _current_position(
        self, trading_pair: str, trade_type: TradeType, position_action: PositionAction
    ) -> Dict[str, Any]:
        """The position the order would change. Its size is 0 if there is none."""
        response = await self._api_get(
            path_url=BYBIT_CONSTANTS.GET_POSITIONS_PATH_URL,
            params={"category": "linear", "symbol": await self.exchange_symbol_associated_to_pair(trading_pair)},
            is_auth_required=True,
            trading_pair=trading_pair)
        self._validate_exchange_response(response)
        position_idx = self._get_position_idx(trade_type, position_action)
        return next(position for position in response["result"]["list"] if int(position["positionIdx"]) == position_idx)

    async def loss_breach(self, max_age: float = CONSTANTS.ACCOUNT_STATUS_MAX_AGE) -> Optional[str]:
        """Why trading is blocked, or None. A limit that was reached keeps trading blocked until 00:00 UTC."""
        breach = (await self.account_status(max_age)).breach
        if breach is None and self._breached_day == self._today():
            return "a loss limit was reached earlier today (UTC)"
        return breach

    @staticmethod
    def _today() -> int:
        return int(time.time() * 1000) // DAY_MS

    async def account_status(self, max_age: float = CONSTANTS.ACCOUNT_STATUS_MAX_AGE) -> AccountStatus:
        """The account against the guard's limits. Every refresh also makes sure that open positions have a stop on Hyro."""
        if not self.guard_settings.starting_balance:
            raise ValueError("Hyro guard: add the key again with the starting_balance of this Hyro account")
        oldest = time.monotonic() - max_age
        async with self._status_lock:
            if self._account_status is None or self._account_status_time < oldest:
                started = time.monotonic()
                # Orders first: one that fills in between is then counted twice instead of not at all.
                orders = await self._guard_pages(
                    BYBIT_CONSTANTS.QUERY_ACTIVE_ORDER_PATH_URL,
                    {"settleCoin": CONSTANTS.COLLATERAL_TOKEN, "limit": 50})
                positions = await self._open_positions()
                self._account_status = await self._request_account_status(positions, orders)
                self._account_status_time = started
                self._recent_orders = {
                    order_id: order for order_id, order in self._recent_orders.items() if order.accepted >= started}
                if self._account_status.breach:
                    self._breached_day = self._today()
                await self._place_stops(positions)
            return self._account_status

    async def close_everything(self) -> int:
        """Cancels all orders and closes all positions of the account, whoever opened them. Returns how many were open."""
        await self._guard_post(CONSTANTS.CANCEL_ALL_PATH_URL, {"settleCoin": CONSTANTS.COLLATERAL_TOKEN})
        positions = await self._open_positions()
        for position in positions:
            await self._close_position(position)
        return len(positions)

    async def _refresh_after_position_event(self):
        try:
            await self.account_status(max_age=0)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception("Hyro guard: could not check the stop of a changed position")

    async def _open_positions(self) -> List[Dict[str, Any]]:
        positions = await self._guard_pages(
            BYBIT_CONSTANTS.GET_POSITIONS_PATH_URL, {"settleCoin": CONSTANTS.COLLATERAL_TOKEN, "limit": 200})
        return [position for position in positions if Decimal(position["size"] or "0")]

    async def _request_account_status(
        self, positions: List[Dict[str, Any]], orders: List[Dict[str, Any]]
    ) -> AccountStatus:
        today = self._today()
        midnight = today * DAY_MS
        response, closed_today = await asyncio.gather(
            self._api_get(
                path_url=BYBIT_CONSTANTS.GET_WALLET_BALANCE_PATH_URL,
                params={"accountType": "UNIFIED"},
                is_auth_required=True),
            # Newest first. Hyro ignores startTime here.
            self._guard_pages(
                CONSTANTS.CLOSED_PNL_PATH_URL, {"limit": 100},
                keep=lambda trade: int(trade["updatedTime"]) >= midnight))
        self._validate_exchange_response(response)
        account = response["result"]["list"][0]
        equity = Decimal(account["totalEquity"])
        held = held_over_midnight(positions, closed_today, midnight)
        prices = {symbol: await self._midnight_price(symbol, midnight) for symbol, _, _ in held}
        reference = opening_equity(Decimal(account["totalWalletBalance"]), closed_today, held, prices)

        settings = self.guard_settings
        return AccountStatus(
            daily_loss=reference - equity,
            daily_limit=settings.allowance(settings.daily_loss_pct),
            total_loss=settings.starting_balance - equity,
            total_limit=settings.allowance(settings.total_loss_pct),
            closed_profit=sum((Decimal(trade["netPnl"]) for trade in closed_today), Decimal("0")),
            exposures=read_exposures(positions, orders),
            margin=Decimal(account["totalInitialMargin"]))

    async def _midnight_price(self, symbol: str, midnight: int) -> Decimal:
        key = (midnight, symbol)
        if key not in self._midnight_prices:
            response = await self._api_get(
                path_url=CONSTANTS.KLINE_PATH_URL,
                params={"category": "linear", "symbol": symbol, "interval": "1",
                        "startTime": midnight, "endTime": midnight + 5 * 60 * 1000, "limit": 5})
            self._validate_exchange_response(response)
            candles = response["result"]["list"]
            if not candles:
                raise IOError(f"Hyro guard: no price for {symbol} at 00:00 UTC")
            self._midnight_prices[key] = Decimal(min(candles, key=lambda candle: int(candle[0]))[1])
        return self._midnight_prices[key]

    async def _place_stops(self, positions: List[Dict[str, Any]]):
        for position in positions:
            try:
                await self._place_stop(position)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger().exception(f"Hyro guard: {position['symbol']} has no up-to-date stop on Hyro")

    async def _place_stop(self, position: Dict[str, Any]):
        symbol, position_idx, is_long = position["symbol"], int(position["positionIdx"]), position["side"] == "Buy"
        trading_pair = await self.trading_pair_associated_to_exchange_symbol(symbol=symbol)
        if trading_pair not in self.trading_rules:
            await self._update_trading_rules()
        stop = self.quantize_order_price(trading_pair, self.guard_settings.stop_price(
            Decimal(position["avgPrice"]), Decimal(position["size"]), is_long))
        current = Decimal(position["stopLoss"] or "0")
        if current == stop:
            return
        is_tighter = current > stop if is_long else current < stop
        if current and is_tighter and current != self._own_stops.get((symbol, position_idx)):
            return  # Somebody chose a closer stop.
        response = await self._api_post(
            path_url=CONSTANTS.TRADING_STOP_PATH_URL,
            data={"category": "linear", "symbol": symbol, "positionIdx": position_idx,
                  "tpslMode": "Full", "stopLoss": f"{stop:f}"},
            is_auth_required=True)
        if response["retCode"] == CONSTANTS.RET_CODE_STOP_ALREADY_PASSED:
            self.logger().warning(f"Hyro guard: closing {symbol}, the price is already past its stop at {stop:f}")
            await self._close_position(position)
            return
        self._validate_exchange_response(response)
        self._own_stops[(symbol, position_idx)] = stop
        self.logger().info(f"Hyro guard: stop for {symbol} placed on Hyro at {stop:f}")

    async def _close_position(self, position: Dict[str, Any]):
        await self._guard_post(BYBIT_CONSTANTS.PLACE_ACTIVE_ORDER_PATH_URL, {
            "symbol": position["symbol"],
            "side": "Sell" if position["side"] == "Buy" else "Buy",
            "orderType": "Market",
            "qty": position["size"],
            "reduceOnly": True,
            "positionIdx": int(position["positionIdx"]),
            "orderLinkId": f"hyroguard{time.time_ns()}",
        })

    async def _guard_post(self, path_url: Dict[str, str], data: Dict[str, Any]):
        response = await self._api_post(path_url=path_url, data={"category": "linear", **data}, is_auth_required=True)
        self._validate_exchange_response(response)

    async def _guard_pages(self, path_url: Dict[str, str], params: Dict[str, Any], keep=lambda row: True) -> List[Dict]:
        """Reads all pages, or up to the first row that is not wanted."""
        rows, cursor = [], ""
        while True:
            response = await self._api_get(
                path_url=path_url,
                params={"category": "linear", **params, **({"cursor": cursor} if cursor else {})},
                is_auth_required=True)
            self._validate_exchange_response(response)
            page = response["result"]["list"]
            wanted = [row for row in page if keep(row)]
            rows += wanted
            cursor = response["result"].get("nextPageCursor")
            if not cursor or not page or len(wanted) < len(page):
                return rows
