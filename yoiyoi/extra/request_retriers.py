"""Retries module"""

# structured logging
import structlog

# httpx exceptions
from httpx import (
    ConnectError,
    ConnectTimeout,
    ProxyError,
    ReadError,
    ReadTimeout,
    RemoteProtocolError,
)

# telegram exceptions
from telegram.error import RetryAfter

# hardcore retrying
from tenacity import AsyncRetrying, RetryCallState, stop_after_attempt

# link types and other info
from yoiyoi.extra import RETRY_MAX_TIMEOUT, RETRY_MAX_TRIES, RETRY_MIN_TIMEOUT

# get logger
log = structlog.get_logger(__name__)


def wait_fixed_time(retry_state: RetryCallState) -> int:
    """Waits fixed time before next retry depending on exception

    Args:
        retry_state (RetryCallState): retry state

    Returns:
        int: time to wait
    """
    if not (exception := retry_state.outcome.exception()):
        return RETRY_MIN_TIMEOUT
    # telegram retry after error
    if isinstance(exception, RetryAfter):
        log.warning("Telegram limit exceeded: waiting %d s.", exception.retry_after + 1)
        return exception.retry_after + 1
    # connection failures: proxy health has already dealt with the proxy
    if isinstance(exception, ConnectError | ConnectTimeout | ProxyError):
        return RETRY_MIN_TIMEOUT
    # slow or broken transfers
    if isinstance(exception, ReadError | ReadTimeout | RemoteProtocolError):
        return RETRY_MAX_TIMEOUT
    log.debug("Retrying request because of %r.", exception)
    # other errors
    return RETRY_MIN_TIMEOUT


def failed_request(retry_state: RetryCallState) -> None:
    """Returns None if request failed

    Args:
        retry_state (RetryCallState): retry state

    Returns:
        None
    """
    exception = retry_state.outcome.exception()
    log.warning(
        "Gave up on %s after %d attempts: %r.",
        getattr(retry_state.fn, "__name__", "call"),
        retry_state.attempt_number,
        exception,
        url=retry_state.kwargs.get("url") or next(iter(retry_state.args), None),
    )


def retry_request(func, *, reraise=True):
    """Decorator that retries telegram send function

    Args:
        func (Callable): telegram send function
    """

    def wrapper(f):
        return AsyncRetrying(
            reraise=reraise,
            stop=stop_after_attempt(RETRY_MAX_TRIES),
            wait=wait_fixed_time,
            retry_error_callback=failed_request,
        ).wraps(f)

    return wrapper(func) if func else wrapper
