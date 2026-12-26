from typing import Optional

from hummingbot.connector.derivative.bybit_perpetual import (
    bybit_perpetual_constants as BYBIT_CONSTANTS,
    bybit_perpetual_web_utils as bybit_web_utils,
)
from hummingbot.connector.derivative.hyro_perpetual import hyro_perpetual_constants as CONSTANTS
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.connections.data_types import RESTMethod


async def get_current_server_time(
    throttler: Optional[AsyncThrottler] = None, domain: str = CONSTANTS.DEFAULT_DOMAIN
) -> float:
    """Returns the Hyro server time in milliseconds."""
    throttler = throttler or bybit_web_utils.create_throttler()
    api_factory = bybit_web_utils.build_api_factory_without_time_synchronizer_pre_processor(throttler=throttler)
    rest_assistant = await api_factory.get_rest_assistant()
    endpoint = BYBIT_CONSTANTS.SERVER_TIME_PATH_URL
    response = await rest_assistant.execute_request(
        url=bybit_web_utils.get_rest_url_for_endpoint(endpoint=endpoint, domain=domain),
        throttler_limit_id=bybit_web_utils.get_rest_api_limit_id_for_endpoint(endpoint),
        method=RESTMethod.GET,
    )
    return float(response["time"])
