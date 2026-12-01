"""Failed remote commands are published to last_command_error once per request."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import carconnectivity_connectors.audi.connector as connector_module
from carconnectivity_connectors.audi.connector import Connector


def _unlock(status: str, request_id: str = "c822fe6d") -> dict:
    """Shape seen live 2026-11-30 for a failed unlock."""
    return {
        "access": {
            "accessStatus": {
                "value": {"doorLockStatus": "locked"},
                "requests": [
                    {
                        "status": status,
                        "operation": "unlock",
                        "requestId": request_id,
                        "group": 7,
                        "info": "Your request failed. Please try again later.",
                    }
                ],
            }
        }
    }


def _connector(seen=()) -> MagicMock:
    c = MagicMock()
    c._reported_failed_requests = set(seen)
    return c


def _report(c, data):
    Connector._report_failed_commands(c, "TESTVIN", data)


def test_failed_unlock_is_published_readably():
    c = _connector()
    _report(c, _unlock("fail_connection_problem"))
    c.last_command_error._set_value.assert_called_once()
    message = c.last_command_error._set_value.call_args.args[0]
    assert message.endswith("unlock failed: no connection to the car")


def test_same_failure_is_published_once():
    c = _connector()
    _report(c, _unlock("fail_connection_problem"))
    _report(c, _unlock("fail_connection_problem"))
    assert c.last_command_error._set_value.call_count == 1


def test_running_request_is_ignored():
    c = _connector()
    _report(c, _unlock("in_progress"))
    c.last_command_error._set_value.assert_not_called()
    c._clear_command_error.assert_not_called()


def test_successful_request_clears_error():
    c = _connector()
    _report(c, _unlock("successful", "ok1"))
    c._clear_command_error.assert_called_once()
    _report(c, _unlock("successful", "ok1"))  # same request again
    c._clear_command_error.assert_called_once()


def test_success_listed_at_startup_does_not_clear():
    c = MagicMock()
    c._reported_failed_requests = None
    _report(c, _unlock("successful", "old"))
    c._clear_command_error.assert_not_called()


def test_clear_publishes_empty_text():
    c = MagicMock()
    c.last_command_error.value = "01.12. 00:38 lock failed: no connection to the car"
    Connector._clear_command_error(c)
    c.last_command_error._set_value.assert_called_once_with("")


def test_clear_after_restart_still_publishes():
    """Seen live 2026-12-01: after a restart the value was None but the broker kept the old error."""
    c = MagicMock()
    c.last_command_error.value = None
    Connector._clear_command_error(c)
    c.last_command_error._set_value.assert_called_once_with("")


def test_clear_is_not_repeated_once_cleared():
    c = MagicMock()
    c.last_command_error.value = ""
    Connector._clear_command_error(c)
    c.last_command_error._set_value.assert_not_called()


def test_old_failures_seen_at_startup_are_not_reported():
    c = MagicMock()
    c._reported_failed_requests = None
    _report(c, _unlock("fail_connection_problem", "old"))
    c.last_command_error._set_value.assert_not_called()
    _report(c, _unlock("fail_ignition_on", "new"))
    assert c.last_command_error._set_value.call_args.args[0].endswith("unlock failed: ignition is on")


def test_unknown_failure_status_is_still_readable():
    at = datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc)
    text = connector_module.describe_failed_request({"status": "fail_vehicle_offline", "operation": "start"}, at)
    assert text.endswith("start failed: vehicle offline")


def test_message_includes_date_and_time():
    at = datetime(2026, 12, 1, 12, 30, tzinfo=timezone.utc).astimezone()
    text = connector_module.describe_failed_request({"status": "fail_connection_problem", "operation": "lock"}, at)
    assert text == f"{at.strftime('%d.%m. %H:%M')} lock failed: no connection to the car"
    assert text[2] == "." and text[5] == "."
