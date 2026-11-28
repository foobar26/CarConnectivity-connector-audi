"""Human-readable descriptions of connector errors.

These end up in the connector's ``last_error`` attribute (published e.g. via MQTT) so that
notifications can say *what* went wrong instead of just "error".
"""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import Any, Optional
from urllib.parse import urlparse

from carconnectivity.errors import (
    APICompatibilityError,
    AuthenticationError,
    RetrievalError,
    TemporaryAuthenticationError,
    TooManyRequestsError,
)

# Friendly names for the vehicle API endpoints we poll; anything else falls back to its path segment.
_ENDPOINT_NAMES = {
    "selectivestatus": "vehicle status",
    "parkingposition": "parking position",
    "capabilities": "vehicle capabilities",
    "vehicles": "vehicle list",
}

_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_MAX_DETAIL = 160


def describe_endpoint(url: str) -> str:
    """'https://.../vehicles/<VIN>/selectivestatus?jobs=...' -> 'vehicle status (selectivestatus) of <VIN>'."""
    try:
        parts = [p for p in urlparse(url).path.split("/") if p]
    except (TypeError, ValueError):
        return str(url)
    if not parts:
        return str(url)
    vin = next((p for p in parts if _VIN_RE.match(p)), None)
    last = parts[-1]
    name = _ENDPOINT_NAMES.get(last)
    label = f"{name} ({last})" if name else last
    return f"{label} of {vin}" if vin and vin != last else label


def _status_text(code: int) -> str:
    try:
        return f"HTTP {code} {HTTPStatus(code).phrase}"
    except ValueError:
        return f"HTTP {code}"


def _status_meaning(code: int) -> str:
    if code in (401, 403):
        return "access denied - login or permissions problem"
    if code == 404:
        return "endpoint not found - Audi may have changed its API"
    if code == 429:
        return "rate limited - too many requests"
    if 500 <= code < 600:
        return "problem on Audi's side, usually temporary"
    if 400 <= code < 500:
        return "request rejected by Audi"
    return "unexpected response"


def _server_detail(response: Any) -> Optional[str]:
    """Pull a short message out of a CARIAD-style error body, if there is one."""
    try:
        body = response.json()
    except Exception:  # pylint: disable=broad-except
        return None
    if not isinstance(body, dict):
        return None
    err = body.get("error", body)
    if not isinstance(err, dict):
        return str(err)[:_MAX_DETAIL] if err else None
    texts = [str(err[k]) for k in ("message", "info", "description") if err.get(k)]
    detail = ": ".join(dict.fromkeys(texts))
    return detail[:_MAX_DETAIL] or None


def describe_http_error(url: str, response: Any) -> str:
    code = int(getattr(response, "status_code", 0) or 0)
    msg = f"{_status_text(code)} for {describe_endpoint(url)} ({_status_meaning(code)})"
    detail = _server_detail(response)
    if detail:
        msg += f". Server said: {detail}"
    return msg


def _minutes(seconds: float) -> str:
    minutes = seconds / 60
    return f"{minutes:g} min" if minutes >= 1 else f"{seconds:g} s"


def describe_update_error(err: BaseException, interval: float) -> str:
    """One-line explanation of why an update cycle failed, including what happens next."""
    text = str(err) or type(err).__name__
    retry = f"Retrying in {_minutes(interval)}."
    if isinstance(err, TooManyRequestsError):
        return f"Rate limited by Audi (HTTP 429, too many requests). Pausing for 15 min. ({text})"
    if isinstance(err, RetrievalError):
        return f"{text}. {retry}"
    if isinstance(err, APICompatibilityError):
        return f"Unexpected data from Audi (possible API change): {text}. {retry}"
    if isinstance(err, TemporaryAuthenticationError):
        return f"Temporary login problem: {text}. {retry}"
    if isinstance(err, AuthenticationError):
        return (
            f"Login rejected: {text}. The connector has stopped; if the refresh token is dead, "
            "re-run tools/audi_auth0_login.py and restart the service."
        )
    name = type(err).__name__
    if name in ("MissingTokenError", "MissingCodeError", "TokenExpiredError"):
        return f"OAuth token problem ({name}): {text}. {retry}"
    return f"Unexpected internal error ({name}): {text}. The connector has stopped; check the service log."
