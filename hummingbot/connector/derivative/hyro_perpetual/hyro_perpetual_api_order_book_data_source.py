import asyncio
from decimal import Decimal
from typing import Any, Dict, List

from hummingbot.connector.derivative.bybit_perpetual import (
    bybit_perpetual_constants as BYBIT_CONSTANTS,
    bybit_perpetual_web_utils as bybit_web_utils,
)
from hummingbot.connector.derivative.bybit_perpetual.bybit_perpetual_api_order_book_data_source import (
    BybitPerpetualAPIOrderBookDataSource,
)
from hummingbot.connector.derivative.hyro_perpetual import hyro_perpetual_constants as CONSTANTS
from hummingbot.core.data_type.funding_info import FundingInfoUpdate
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, WSJSONRequest
from hummingbot.core.web_assistant.ws_assistant import WSAssistant


class HyroPerpetualAPIOrderBookDataSource(BybitPerpetualAPIOrderBookDataSource):
    """
    Hyro speaks Bybit's v5 protocol with two differences that matter here:
    - the order book and ticker streams push a full snapshot about once per second and never a delta
    - every topic must be its own subscription argument (Bybit's "topic.A|B" form is rejected)
    """

    async def _subscribe_to_channels(self, ws: WSAssistant, trading_pairs: List[str]):
        try:
            symbols = [
                await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
                for trading_pair in trading_pairs
            ]
            for topic in (
                BYBIT_CONSTANTS.WS_TRADES_TOPIC,
                BYBIT_CONSTANTS.WS_ORDER_BOOK_EVENTS_TOPIC,
                BYBIT_CONSTANTS.WS_INSTRUMENTS_INFO_TOPIC,
            ):
                payload = {"op": "subscribe", "args": [f"{topic}.{symbol}" for symbol in symbols]}
                await ws.send(WSJSONRequest(payload=payload))  # not rate-limited
            self.logger().info("Subscribed to public order book, trade and funding info channels...")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().exception("Unexpected error occurred subscribing to order book trading and delta streams...")
            raise

    def _channel_originating_message(self, event_message: Dict[str, Any]) -> str:
        if "topic" not in event_message:
            if event_message.get("success") is False:
                # Raising reconnects instead of trading on a book that will never update.
                raise IOError(f"Hyro rejected a public subscription: {event_message.get('ret_msg')}")
            return ""
        channel = super()._channel_originating_message(event_message)
        if channel == self._diff_messages_queue_key and event_message["type"] == "snapshot":
            channel = self._snapshot_messages_queue_key
        return channel

    async def _parse_order_book_snapshot_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        symbol = raw_message["topic"].split(".")[-1]
        trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(symbol)
        message_queue.put_nowait(self._snapshot_message(trading_pair, raw_message["data"], int(raw_message["ts"])))

    async def _parse_funding_info_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        symbol = raw_message["topic"].split(".")[-1]
        trading_pair = await self._connector.trading_pair_associated_to_exchange_symbol(symbol)
        entry = raw_message["data"]
        info_update = FundingInfoUpdate(trading_pair)
        if entry.get("indexPrice"):
            info_update.index_price = Decimal(entry["indexPrice"])
        if entry.get("markPrice"):
            info_update.mark_price = Decimal(entry["markPrice"])
        if entry.get("nextFundingTime"):
            info_update.next_funding_utc_timestamp = int(entry["nextFundingTime"]) // 1000
        if entry.get("fundingRate"):
            info_update.rate = Decimal(entry["fundingRate"])
        message_queue.put_nowait(info_update)

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        response = await self._request_order_book_snapshot(trading_pair)
        return self._snapshot_message(trading_pair, response["result"], int(response["result"]["ts"]))

    async def _request_order_book_snapshot(self, trading_pair: str) -> Dict[str, Any]:
        endpoint = BYBIT_CONSTANTS.ORDER_BOOK_ENDPOINT
        rest_assistant = await self._api_factory.get_rest_assistant()
        return await rest_assistant.execute_request(
            url=bybit_web_utils.get_rest_url_for_endpoint(
                endpoint=endpoint, trading_pair=trading_pair, domain=self._domain),
            throttler_limit_id=bybit_web_utils.get_rest_api_limit_id_for_endpoint(endpoint),
            params={
                "category": "linear",
                "symbol": await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair),
                "limit": CONSTANTS.ORDER_BOOK_SNAPSHOT_DEPTH,
            },
            method=RESTMethod.GET,
        )

    def _snapshot_message(self, trading_pair: str, data: Dict[str, Any], timestamp_ms: int) -> OrderBookMessage:
        timestamp = timestamp_ms * 1e-3
        bids, asks = self._get_bids_and_asks_from_ws_msg_data(data)
        return OrderBookMessage(
            message_type=OrderBookMessageType.SNAPSHOT,
            content={
                "trading_pair": trading_pair,
                "update_id": self._nonce_provider.get_tracking_nonce(timestamp=timestamp),
                "bids": bids,
                "asks": asks,
            },
            timestamp=timestamp,
        )
