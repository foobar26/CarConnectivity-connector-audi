"""A transient failure of the refresh_token grant must not kill the connector.

2026-12-05: the refresh POST stalled and ended in RemoteDisconnected; refresh() took
that as a dead token, fell back to the (permanently refused) cold-start login and the
connector stopped. Transient failures now raise TemporaryAuthenticationError, which the
connector's update loop retries on the next poll.
"""

from __future__ import annotations

import socket
import time
from unittest.mock import MagicMock

import pytest
import requests
from carconnectivity.errors import AuthenticationError, TemporaryAuthenticationError

from carconnectivity_connectors.audi.auth.session_manager import SessionUser
from carconnectivity_connectors.audi.auth.we_connect_session_audi import (
    METADATA_STRATEGY_KEY,
    REFRESH_REQUEST_TIMEOUT_S,
    STRATEGY_AUDI_AUTH0,
    WeConnectSession,
)


def _session() -> WeConnectSession:
    session = WeConnectSession(session_user=SessionUser(username="u@example.com", password="p"))
    session.token = {"access_token": "old", "refresh_token": "RT", "expires_at": time.time() - 10}
    session.login = MagicMock(side_effect=AssertionError("cold-start login must not run"))
    return session


def _response(status: int, body: object = None, text: str = "") -> MagicMock:
    response = MagicMock(spec=requests.Response)
    response.status_code = status
    response.text = text
    if isinstance(body, Exception):
        response.json.side_effect = body
    else:
        response.json.return_value = body
    return response


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.ConnectionError("Remote end closed connection without response"),
        requests.exceptions.ReadTimeout("read timed out"),
    ],
)
def test_network_error_is_temporary_and_keeps_token(exc: Exception) -> None:
    session = _session()
    session.websession.post = MagicMock(side_effect=exc)
    with pytest.raises(TemporaryAuthenticationError):
        session.refresh()
    session.login.assert_not_called()
    assert session.token["refresh_token"] == "RT"


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_server_error_is_temporary(status: int) -> None:
    session = _session()
    session.websession.post = MagicMock(return_value=_response(status))
    with pytest.raises(TemporaryAuthenticationError):
        session.refresh()
    session.login.assert_not_called()


def test_unparsable_body_is_temporary() -> None:
    session = _session()
    session.websession.post = MagicMock(return_value=_response(200, ValueError("not json")))
    with pytest.raises(TemporaryAuthenticationError):
        session.refresh()
    session.login.assert_not_called()


def test_rejected_refresh_token_still_falls_back_to_login() -> None:
    session = _session()
    session.websession.post = MagicMock(return_value=_response(400, {"error": "invalid_grant"}, '{"error":"invalid_grant"}'))
    session.login = MagicMock(side_effect=AuthenticationError("login failed"))
    with pytest.raises(AuthenticationError):
        session.refresh()
    session.login.assert_called_once()


def test_refresh_post_has_timeout_and_succeeds() -> None:
    session = _session()
    session.websession.post = MagicMock(
        return_value=_response(200, {"access_token": "new", "expires_in": 3600, "refresh_token": "RT2"})
    )
    session.refresh()
    assert session.websession.post.call_args.kwargs["timeout"] == REFRESH_REQUEST_TIMEOUT_S
    assert session.access_token == "new"
    assert session.token["refresh_token"] == "RT2"


def test_request_does_not_fall_back_to_login_on_transient_refresh_error() -> None:
    """2026-12-11: an Auth0 refresh ReadTimeout reached OpenIDSession.request(), whose
    `except AuthenticationError` caught the TemporaryAuthenticationError subclass and ran
    the dead cold-start login -> StrategyNotSupportedError -> connector stopped."""
    session = _session()
    session.websession.post = MagicMock(side_effect=requests.exceptions.ReadTimeout("read timed out"))
    with pytest.raises(TemporaryAuthenticationError):
        session.get("https://emea.bff.cariad.digital/vehicle/v1/vehicles")
    session.login.assert_not_called()
    assert session.token["refresh_token"] == "RT"


@pytest.mark.parametrize("strategy", [None, STRATEGY_AUDI_AUTH0])
@pytest.mark.parametrize(
    "exc",
    [
        socket.gaierror(-3, "Temporary failure in name resolution"),
        ConnectionRefusedError(111, "Connection refused"),
        TimeoutError("connect timed out"),
    ],
)
def test_connect_failure_on_refresh_is_temporary(monkeypatch, exc: Exception, strategy: str | None) -> None:
    """2026-12-13: with Retry(total=False) urllib3 re-raised a raw NameResolutionError,
    which is no requests.RequestException, so it passed every handler and stopped the
    connector. Runs through the real requests/urllib3 stack; only the lookup is faked."""

    def fail(*_args, **_kwargs):
        raise exc

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    session = _session()
    if strategy is not None:
        session.metadata[METADATA_STRATEGY_KEY] = strategy
    with pytest.raises(TemporaryAuthenticationError):
        session.get("https://emea.bff.cariad.digital/vehicle/v1/vehicles")
    session.login.assert_not_called()
    assert session.token["refresh_token"] == "RT"


_AUTH0_TOKEN = {"access_token": "new", "expires_in": 3600, "refresh_token": "RT2", "id_token": "ID"}


def _stub_transport(monkeypatch) -> MagicMock:
    send = MagicMock(return_value=_response(200, {}))
    monkeypatch.setattr(requests.Session, "request", send)
    return send


@pytest.mark.parametrize("strategy", [None, STRATEGY_AUDI_AUTH0])
def test_next_poll_refreshes_again_after_transient_refresh_error(monkeypatch, strategy: str | None) -> None:
    """2026-12-30: request() cleared the access token before an Auth0 refresh that timed
    out. The next poll saw no access token and ran the dead cold-start login instead of
    refreshing again -> StrategyNotSupportedError -> connector stopped."""
    session = _session()
    if strategy is not None:
        session.metadata[METADATA_STRATEGY_KEY] = strategy
    session.websession.post = MagicMock(
        side_effect=[requests.exceptions.ReadTimeout("read timed out"), _response(200, _AUTH0_TOKEN)]
    )
    send = _stub_transport(monkeypatch)
    url = "https://emea.bff.cariad.digital/vehicle/v1/vehicles"

    with pytest.raises(TemporaryAuthenticationError):
        session.get(url)
    send.assert_not_called()

    session.get(url)
    session.login.assert_not_called()
    assert session.websession.post.call_count == 2
    assert send.call_args.kwargs["headers"]["Authorization"] == "Bearer new"
    assert session.token["refresh_token"] == "RT2"


def test_missing_access_token_is_refreshed_not_logged_in(monkeypatch) -> None:
    """A token store holding only a refresh token must refresh, not cold-start."""
    session = _session()
    session.token = {"refresh_token": "RT"}
    session.websession.post = MagicMock(return_value=_response(200, _AUTH0_TOKEN))
    send = _stub_transport(monkeypatch)
    session.get("https://emea.bff.cariad.digital/vehicle/v1/vehicles")
    session.login.assert_not_called()
    assert send.call_args.kwargs["headers"]["Authorization"] == "Bearer new"


def test_no_tokens_at_all_still_logs_in() -> None:
    session = _session()
    session._token = None
    session.login = MagicMock(side_effect=AuthenticationError("login failed"))
    with pytest.raises(AuthenticationError):
        session.get("https://emea.bff.cariad.digital/vehicle/v1/vehicles")
    session.login.assert_called_once()
