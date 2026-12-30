"""Login service and token state of one account."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from .const import OAUTH_TOKEN_RETRY_BACKOFF


@dataclass
class LoginState:
    """Lives in hass.data per entry, because every setup retry builds a new client."""

    # Why the login service is considered down; None while it is up.
    outage: str | None = None
    next_health_check: datetime | None = None
    # Token requests that failed although the health check had succeeded.
    failed_recoveries: int = 0
    # Timeouts or closed connections in a row.
    connection_failures: int = 0

    # Access token the API answered with a 401, until it accepts it again.
    unauthorized_token: str | None = None
    # Access token issued by a refresh and not accepted by the API yet.
    unproven_token: str | None = None
    # Newly issued tokens the API rejected in a row: the last one, where, and how many.
    rejected_new_token: str | None = None
    rejected_path: str | None = None
    rejected_new_tokens: int = 0
    # Until when those rejections hold back the refresh a 401 triggers.
    refresh_paused_until: datetime | None = None

    @property
    def is_down(self) -> bool:
        return self.outage is not None

    def token_rejected(self, token: str, url: str, now: datetime, retried: bool) -> None:
        """The API answered 401; retried: also after the refresh this request triggered."""
        self.unauthorized_token = token
        if not retried and token != self.unproven_token:
            return
        if token == self.rejected_new_token:
            # Already counted for another request sent at the same time.
            return
        delay = OAUTH_TOKEN_RETRY_BACKOFF[min(self.rejected_new_tokens, len(OAUTH_TOKEN_RETRY_BACKOFF) - 1)]
        self.rejected_new_token = token
        self.rejected_path = _path(url)
        self.rejected_new_tokens += 1
        self.refresh_paused_until = now + timedelta(seconds=delay)

    def token_accepted(self, url: str) -> None:
        """The API accepted the current access token."""
        self.unauthorized_token = None
        self.unproven_token = None
        # Only the request that was rejected: another vehicle may work all along.
        if _path(url) == self.rejected_path:
            self.rejected_path = None
            self.rejected_new_tokens = 0
            self.refresh_paused_until = None


def _path(url: str) -> str:
    # The query of a trips request holds the current time.
    return url.partition("?")[0]
