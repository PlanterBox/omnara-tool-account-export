"""Read-only Omnara API client: GET only, bounded retries, no redirects, token never surfaced."""

from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlsplit

import httpx

from . import __version__

DEFAULT_BASE = "https://api.omnara.com/v1"
ATTEMPTS = 4
MAX_DELAY = 60.0
PAGE = 100


class ApiError(Exception):
    """An API or transport failure. `code` is the API's stable error code."""

    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status, self.code = status, code


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_base(base: str) -> str:
    """Return the base URL without a trailing slash; ValueError unless https or loopback http."""
    parts = urlsplit(base)
    _ = parts.port  # ValueError for a port that is not a number in range
    host = parts.hostname or ""
    secure = parts.scheme == "https" or (parts.scheme == "http" and _is_loopback(host))
    if not host or not secure or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("OMNARA_API must be a plain https URL (http is allowed for loopback only)")
    return base.rstrip("/")


class Client:
    def __init__(self, base: str, token: str, *, transport=None, sleep=time.sleep):
        self.base = check_base(base)
        self._token = token
        self._sleep = sleep
        self._http = httpx.Client(
            headers={"Authorization": f"Bearer {token}", "User-Agent": f"omnara-utils/{__version__}"},
            follow_redirects=False,
            timeout=60.0,
            transport=transport,
            # An environment proxy must never carry a plain-http loopback request (and its token) away.
            trust_env=not _is_loopback(urlsplit(self.base).hostname or ""),
        )

    def close(self) -> None:
        self._http.close()

    def get(self, path: str, params: dict | None = None) -> httpx.Response:
        """The only way this tool talks to the API. Retries 424, 429, 5xx and transport errors."""
        for attempt in range(ATTEMPTS):
            last = attempt == ATTEMPTS - 1
            delay = 0.5 * 2**attempt
            try:
                response = self._http.request("GET", self.base + path, params=params)
            except httpx.TransportError as exc:
                if last:
                    raise ApiError(f"GET {path} failed: {type(exc).__name__}", code="transport") from None
            else:
                status = response.status_code
                if status == 200:
                    return response
                if last or not (status in (424, 429) or status >= 500):
                    raise self._error(path, response)
                after = response.headers.get("Retry-After", "")
                if after.isdigit():
                    delay = max(delay, float(after))
            self._sleep(min(delay, MAX_DELAY))
        raise AssertionError("unreachable")

    def _error(self, path: str, response: httpx.Response) -> ApiError:
        status = response.status_code
        try:
            body = response.json()
            code, message = str(body.get("code", "")), str(body.get("error", ""))
        except (ValueError, AttributeError):
            code, message = "", response.text
        code, message = (text.replace(self._token, "[token]")[:200] for text in (code, message))
        return ApiError(f"GET {path} failed: HTTP {status} {code}: {message}", status=status, code=code)

    def json(self, path: str, params: dict | None = None) -> dict:
        response = self.get(path, params)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ApiError(f"GET {path} returned an unexpected response", status=response.status_code)
        return body

    def pages(self, path: str, params: dict | None = None):
        """Every row of a cursor-paginated list."""
        cursor, seen = None, set()
        while True:
            query = {**(params or {}), "limit": PAGE, **({"cursor": cursor} if cursor else {})}
            body = self.json(path, query)
            if not isinstance(body.get("data"), list):
                raise ApiError(f"GET {path} returned no data list")
            yield from body["data"]
            # Required by the spec. Anything else must not pass for the last page.
            cursor = body.get("next_cursor", False)
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor:
                raise ApiError(f"GET {path} returned no valid next_cursor")
            if cursor in seen:
                raise ApiError(f"GET {path} repeated a pagination cursor")
            seen.add(cursor)
