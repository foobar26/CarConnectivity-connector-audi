"""command_in_progress: shown while a command runs, cleared when it settled or failed."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import carconnectivity_connectors.audi.connector as connector_module
from carconnectivity_connectors.audi.connector import Connector


class _Attr:
    def __init__(self):
        self.value = None

    def _set_value(self, value, **_kwargs):
        self.value = value


def _connector() -> MagicMock:
    c = MagicMock()
    c.command_in_progress = _Attr()
    c._command_progress_since = None
    c._command_sent_at = None
    return c


def _status(status: str, domain: str = "access", operation: str = "unlock") -> dict:
    return {domain: {"someStatus": {"value": {}, "requests": [{"status": status, "operation": operation}]}}}


def _vehicle(last_measurement=None):
    v = MagicMock()
    v.last_measurement = last_measurement
    return v


def _update(c, data, vehicle=None, failure=False):
    Connector._update_command_progress(c, vehicle or _vehicle(), data, failure)


@pytest.mark.parametrize(
    ("prefix", "arguments", "label"),
    [
        ("", {"command": "unlock"}, "unlock"),
        ("climatisation", {"command": "start"}, "climatisation start"),
        ("charging settings", 80, "charging settings"),
    ],
)
def test_labels(prefix, arguments, label):
    c = MagicMock()
    connector_module._refresh_afterwards(prefix)(lambda self, a, b: b)(c, None, arguments)
    c._command_started.assert_called_once_with(label)


def test_command_started_sets_label_and_schedules_refresh():
    c = _connector()
    Connector._command_started(c, "unlock")
    assert c.command_in_progress.value == "unlock"
    c._schedule_refresh_after_command.assert_called_once()


def test_pending_operations_labels():
    assert connector_module._pending_operations(_status("in_progress")) == ["unlock"]
    assert connector_module._pending_operations(_status("in_progress", "climatisation", "start")) == [
        "climatisation start"
    ]
    assert connector_module._pending_operations(_status("successful")) == []


def test_stays_while_backend_lists_it_running():
    c = _connector()
    Connector._command_started(c, "unlock")
    c._command_progress_since = time.monotonic() - 1000  # even past the timeout
    _update(c, _status("in_progress"))
    assert c.command_in_progress.value == "unlock"


def test_app_started_command_is_shown():
    c = _connector()
    _update(c, _status("in_progress", "climatisation", "start"))
    assert c.command_in_progress.value == "climatisation start"


def test_cleared_when_car_reported_after_command():
    c = _connector()
    Connector._command_started(c, "lock")
    c._command_sent_at = datetime.now(tz=timezone.utc) - timedelta(seconds=30)
    _update(c, _status("successful", operation="lock"), _vehicle(datetime.now(tz=timezone.utc)))
    assert c.command_in_progress.value is None
    c._clear_command_error.assert_called_once()


def test_cleared_on_failure():
    c = _connector()
    Connector._command_started(c, "unlock")
    _update(c, _status("fail_connection_problem"), failure=True)
    assert c.command_in_progress.value is None
    c._clear_command_error.assert_not_called()


def test_kept_shortly_while_backend_has_not_listed_it_yet():
    c = _connector()
    Connector._command_started(c, "unlock")
    c._command_sent_at = datetime.now(tz=timezone.utc)
    _update(c, {"access": {}}, _vehicle(datetime.now(tz=timezone.utc) - timedelta(minutes=10)))
    assert c.command_in_progress.value == "unlock"


def test_cleared_after_timeout_without_any_result():
    c = _connector()
    Connector._command_started(c, "unlock")
    c._command_sent_at = datetime.now(tz=timezone.utc)
    c._command_progress_since = time.monotonic() - connector_module.COMMAND_PROGRESS_TIMEOUT - 1
    _update(c, {"access": {}})
    assert c.command_in_progress.value is None


def test_failure_ends_refresh_schedule():
    c = _connector()
    Connector._command_started(c, "unlock")
    _update(c, _status("fail_connection_problem"), failure=True)
    c._end_command_refresh_schedule.assert_called_once()


def test_end_schedule_cancels_pending_timer():
    import threading

    c = MagicMock()
    c._command_refresh_lock = threading.Lock()
    timer = threading.Timer(30, lambda: None)
    timer.start()
    c._command_refresh_timer = timer
    Connector._end_command_refresh_schedule(c)
    assert timer.finished.is_set()
    assert c._command_refresh_timer is None
