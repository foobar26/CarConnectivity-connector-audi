"""Tests for the human-readable ``last_error`` reporting."""

from __future__ import annotations

import socket
import threading
from unittest.mock import MagicMock

import pytest
import requests
from carconnectivity.enums import ConnectionState
from carconnectivity.errors import (
    APICompatibilityError,
    AuthenticationError,
    RetrievalError,
    TemporaryAuthenticationError,
    TooManyRequestsError,
)
from urllib3.exceptions import NameResolutionError

from carconnectivity_connectors.audi.connector import Connector
from carconnectivity_connectors.audi.error_description import (
    describe_endpoint,
    describe_http_error,
    describe_update_error,
)

VIN = "WAUZZZFN7TN020934"
STATUS_URL = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{VIN}/selectivestatus?jobs=access,charging"


def _response(code, body=None):
    r = MagicMock()
    r.status_code = code
    if body is None:
        r.json.side_effect = requests.exceptions.JSONDecodeError("x", "", 0)
    else:
        r.json.return_value = body
    return r


def test_describe_endpoint_names_job_and_vin_and_drops_query():
    assert describe_endpoint(STATUS_URL) == f"vehicle status (selectivestatus) of {VIN}"


def test_describe_endpoint_unknown_path_falls_back_to_segment():
    assert describe_endpoint("https://x/vehicle/v1/vehicles/" + VIN + "/foo") == f"foo of {VIN}"
    assert describe_endpoint("https://x/vehicle/v2/vehicles") == "vehicle list (vehicles)"


def test_502_is_attributed_to_audi():
    msg = describe_http_error(STATUS_URL, _response(502))
    assert msg.startswith("HTTP 502 Bad Gateway for vehicle status (selectivestatus) of " + VIN)
    assert "Audi's side" in msg
    assert "jobs=" not in msg


def test_server_error_body_is_included():
    body = {"error": {"message": "Bad Gateway", "info": "Upstream timed out", "code": 4100}}
    msg = describe_http_error(STATUS_URL, _response(502, body))
    assert msg.endswith("Server said: Bad Gateway: Upstream timed out")


@pytest.mark.parametrize(
    "code,needle",
    [(401, "login"), (403, "login"), (404, "changed its API"), (400, "rejected"), (503, "Audi's side")],
)
def test_status_meaning(code, needle):
    assert needle in describe_http_error(STATUS_URL, _response(code))


@pytest.mark.parametrize(
    "err,needle",
    [
        (TooManyRequestsError("x"), "Rate limited"),
        (RetrievalError("HTTP 502 Bad Gateway"), "HTTP 502 Bad Gateway. Retrying in 5 min."),
        (APICompatibilityError("x"), "possible API change"),
        (TemporaryAuthenticationError("x"), "Temporary login problem"),
        (AuthenticationError("dead"), "audi_auth0_login.py"),
        (ValueError("boom"), "Unexpected internal error (ValueError)"),
    ],
)
def test_describe_update_error(err, needle):
    assert needle in describe_update_error(err, 300)


def test_loop_sets_last_error_before_error_state():
    """openHAB reacts to connection_state; the reason must already be published by then."""
    c = MagicMock()
    c._stop_event = threading.Event()
    c.interval.value = None
    events = []
    c.last_error._set_value.side_effect = lambda value: events.append(("last_error", value))
    c.connection_state._set_value.side_effect = lambda value: events.append(("state", value))

    def fail():
        c._stop_event.set()
        raise RetrievalError(describe_http_error(STATUS_URL, _response(502)))

    c.fetch_all.side_effect = fail
    Connector._background_loop(c)

    first_error = events.index(("state", ConnectionState.ERROR))
    assert events[first_error - 1][0] == "last_error"
    assert events[first_error - 1][1].startswith("HTTP 502 Bad Gateway for vehicle status")


def _run_loop_failing_once(err: Exception) -> MagicMock:
    c = MagicMock()
    c._stop_event = threading.Event()
    c.interval.value = None
    c.fetch_all.side_effect = err
    c._sleep.side_effect = lambda _interval: c._stop_event.set()
    Connector._background_loop(c)
    return c


@pytest.mark.parametrize(
    "err",
    [
        NameResolutionError("host", MagicMock(), socket.gaierror(-3, "x")),
        requests.exceptions.SSLError("x"),
        ConnectionResetError("x"),
    ],
)
def test_loop_survives_untranslated_network_error(err):
    """A raw network error must wait for the next poll, not end the update thread."""
    c = _run_loop_failing_once(err)
    c._sleep.assert_called_once_with(300)
    c.healthy._set_value.assert_not_called()


def test_loop_still_stops_on_internal_error():
    with pytest.raises(ZeroDivisionError):
        _run_loop_failing_once(ZeroDivisionError("bug"))
