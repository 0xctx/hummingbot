from hummingbot.connector.derivative.bybit_perpetual import bybit_perpetual_constants as BYBIT_CONSTANTS
from hummingbot.core.api_throttler.data_types import LinkedLimitWeightPair, RateLimit
from hummingbot.core.data_type.common import PositionMode
from hummingbot.core.data_type.in_flight_order import OrderState

EXCHANGE_NAME = "hyro_perpetual"

# The Hyro URLs live next to Bybit's, keyed by this domain, in bybit_perpetual_constants.
DEFAULT_DOMAIN = "hyro_perpetual"

COLLATERAL_TOKEN = "USDT"

# Without an explicit limit Hyro returns only 25 levels.
ORDER_BOOK_SNAPSHOT_DEPTH = 200

# The inherited request helpers index every endpoint by market, so both keys are needed.
ACCOUNT_INFO_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/account/info",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/account/info"}
ORDER_HISTORY_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/order/history",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/order/history"}

CLOSED_PNL_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/position/closed-pnl",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/position/closed-pnl"}
KLINE_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/market/kline",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/market/kline"}
TRADING_STOP_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/position/trading-stop",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/position/trading-stop"}
CANCEL_ALL_PATH_URL = {
    BYBIT_CONSTANTS.LINEAR_MARKET: "v5/order/cancel-all",
    BYBIT_CONSTANTS.NON_LINEAR_MARKET: "v5/order/cancel-all"}

# The stop is on the wrong side of the last price, so it would already have triggered.
RET_CODE_STOP_ALREADY_PASSED = 110093

# How old the reading of the account may be when an order is placed.
ACCOUNT_STATUS_MAX_AGE = 5

RATE_LIMITS = [
    RateLimit(limit_id=path_url[BYBIT_CONSTANTS.LINEAR_MARKET], limit=10, time_interval=1,
              linked_limits=[LinkedLimitWeightPair(BYBIT_CONSTANTS.GET_LIMIT_ID)])
    for path_url in (ACCOUNT_INFO_PATH_URL, ORDER_HISTORY_PATH_URL, CLOSED_PNL_PATH_URL, KLINE_PATH_URL,
                     BYBIT_CONSTANTS.GET_POSITIONS_PATH_URL, BYBIT_CONSTANTS.QUERY_ACTIVE_ORDER_PATH_URL)
] + [
    RateLimit(limit_id=path_url[BYBIT_CONSTANTS.LINEAR_MARKET], limit=10, time_interval=1,
              linked_limits=[LinkedLimitWeightPair(BYBIT_CONSTANTS.POST_LIMIT_ID)])
    for path_url in (TRADING_STOP_PATH_URL, CANCEL_ALL_PATH_URL, BYBIT_CONSTANTS.PLACE_ACTIVE_ORDER_PATH_URL)
]

POSITION_MODES = {
    BYBIT_CONSTANTS.POSITION_MODE_API_ONEWAY: PositionMode.ONEWAY,
    BYBIT_CONSTANTS.POSITION_MODE_API_HEDGE: PositionMode.HEDGE,
}

ORDER_STATE = {
    **BYBIT_CONSTANTS.ORDER_STATE,
    "Untriggered": OrderState.OPEN,
    "Triggered": OrderState.OPEN,
    "PartiallyFilledCanceled": OrderState.CANCELED,
    "Deactivated": OrderState.CANCELED,
}
