"""Fake of the PSA cloud behind the aiohttp session of the PSA client."""
import asyncio
from types import SimpleNamespace

import aiohttp


class _Resp:
    def __init__(self, status, body=None):
        self.status, self._body = status, body
    async def text(self): return "x"
    async def json(self):
        await asyncio.sleep(0)  # let requests sent together overlap
        if self._body is None:
            # What aiohttp does with the HTML error page of the login server's proxy.
            raise aiohttp.ContentTypeError(SimpleNamespace(real_url="https://login.example"), (), status=self.status, message="unexpected mimetype: text/html")
        return self._body
    async def __aenter__(self):
        await asyncio.sleep(0)  # let requests sent together overlap
        return self
    async def __aexit__(self, *exc): return False


class Stellantis:
    """Plays the login server and the vehicle API behind aiohttp's session."""
    closed = False

    def __init__(self):
        self.login = 200            # status of the login server, or an exception to raise
        self.health = None          # status of the health endpoint when it differs from the login server
        self.accepted = {"a0"}      # access tokens the vehicle API accepts
        self.rejected_urls = set()  # API requests answered with a 401 whatever the token
        self.accept_new = True      # whether it accepts the tokens issued from now on
        self.issued = 0
        self.token_requests = 0
        self.health_checks = 0

    def request(self, method, url, headers=None, **kwargs):
        if "/am/oauth2/" in url:
            health = url.endswith("/.well-known/openid-configuration")
            if health:
                self.health_checks += 1
            else:
                self.token_requests += 1
            status = self.health if health and self.health else self.login
            if isinstance(status, Exception):
                raise status
            if status != 200:
                return _Resp(status, {} if status < 500 else None)
            if health:
                return _Resp(200)
            self.issued += 1
            if self.accept_new:
                self.accepted = {f"a{self.issued}"}
            return _Resp(200, {"access_token": f"a{self.issued}", "refresh_token": f"r{self.issued}", "expires_in": 3600})
        if url not in self.rejected_urls and (headers or {}).get("Authorization", "").removeprefix("Bearer ") in self.accepted:
            return _Resp(200, {"ok": True})
        return _Resp(401, {})

    async def close(self):
        pass
