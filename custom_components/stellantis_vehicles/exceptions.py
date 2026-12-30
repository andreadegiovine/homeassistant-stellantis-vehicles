class RateLimitException(Exception):
    pass

class CommunicationError(Exception):
    pass

class LoginServiceUnavailable(CommunicationError):
    """The Stellantis login server is down, so a token request would only fail."""
