"""Refresh after remote commands, and measured timestamps surviving re-delivery."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from carconnectivity.attributes import FloatAttribute
from carconnectivity.objects import GenericObject
from carconnectivity.errors import CommandError

import carconnectivity_connectors.audi.connector as connector_module
from carconnectivity_connectors.audi import measured_timestamps
from carconnectivity_connectors.audi.connector import Connector

# --- measured timestamps -----------------------------------------------------------


def _ts(hhmmss: str) -> datetime:
    return datetime.fromisoformat(f"2026-11-30T{hhmmss}+00:00")


def _attr() -> FloatAttribute:
    return FloatAttribute(name="odometer", parent=GenericObject(object_id="test", parent=None), tags=set())


def test_redelivered_measurement_keeps_capture_time():
    attr = _attr()
    attr._set_value(17770, measured=_ts("21:29:35"))
    attr._set_value(17770, measured=_ts("21:29:35"))  # next poll, unchanged data
    assert attr.last_updated == _ts("21:29:35")


def test_late_arriving_measurement_is_not_dropped():
    """Seen live 2026-11-30: captured 21:49:57, a poll at 21:50:00 still had old data."""
    attr = _attr()
    attr._set_value(17770, measured=_ts("21:29:35"))
    attr._set_value(17770, measured=_ts("21:29:35"))
    attr._set_value(17775, measured=_ts("21:49:57"))
    assert attr.value == 17775
    assert attr.last_updated == _ts("21:49:57")


def test_older_measurement_still_rejected():
    attr = _attr()
    attr._set_value(17775, measured=_ts("21:49:57"))
    attr._set_value(17770, measured=_ts("21:29:35"))
    assert attr.value == 17775


def test_value_without_measured_time_uses_now():
    attr = _attr()
    before = datetime.now(tz=timezone.utc)
    attr._set_value(1)
    assert attr.last_updated >= before


def test_install_is_idempotent():
    from carconnectivity.attributes import GenericAttribute

    patched = GenericAttribute._set_value
    measured_timestamps.install()
    assert GenericAttribute._set_value is patched


# --- refresh after commands --------------------------------------------------------


def _connector() -> MagicMock:
    c = MagicMock()
    c._stop_event = threading.Event()
    c._wakeup_event = threading.Event()
    c._command_refresh_timer = None
    c._command_sent_at = None
    c._command_refresh_lock = threading.Lock()
    c.car_connectivity.garage.list_vehicles.return_value = []
    for name in ("_schedule_refresh_after_command", "_start_command_refresh_timer", "_has_data_since_command",
                 "_refresh_after_command"):
        setattr(c, name, getattr(Connector, name).__get__(c))
    return c


def _vehicle(c, last_measurement):
    v = MagicMock()
    v.managing_connectors = [c]
    v.last_measurement = last_measurement
    c.car_connectivity.garage.list_vehicles.return_value = [v]
    return v


@pytest.fixture
def fast_schedule(monkeypatch):
    monkeypatch.setattr(connector_module, "COMMAND_REFRESH_DELAYS", (0.05, 0.1, 0.15))


def _wait_idle(c, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        timer = c._command_refresh_timer
        if timer is None:
            return
        timer.join(0.05)
    raise AssertionError("refresh schedule did not finish")


def test_first_refresh_fires_after_first_delay(fast_schedule):
    c = _connector()
    c._schedule_refresh_after_command()
    assert not c._wakeup_event.is_set()
    assert c._wakeup_event.wait(1.0)
    _wait_idle(c)


def test_schedule_runs_all_steps_while_no_new_data(fast_schedule):
    c = _connector()
    _vehicle(c, datetime(2026, 1, 1, tzinfo=timezone.utc))
    refreshes = []
    c._wakeup_event = MagicMock(set=lambda: refreshes.append(time.monotonic()))
    c._schedule_refresh_after_command()
    _wait_idle(c)
    assert len(refreshes) == 3


def test_schedule_stops_once_car_sent_new_data(fast_schedule):
    c = _connector()
    vehicle = _vehicle(c, datetime(2026, 1, 1, tzinfo=timezone.utc))
    refreshes = []

    def refresh():
        refreshes.append(1)
        vehicle.last_measurement = datetime.now(tz=timezone.utc)  # the fetch brought fresh data

    c._wakeup_event = MagicMock(set=refresh)
    c._schedule_refresh_after_command()
    _wait_idle(c)
    assert len(refreshes) == 1


def test_data_from_other_connector_is_ignored(fast_schedule):
    c = _connector()
    v = _vehicle(c, datetime(2099, 1, 1, tzinfo=timezone.utc))
    v.managing_connectors = [object()]
    refreshes = []
    c._wakeup_event = MagicMock(set=lambda: refreshes.append(1))
    c._schedule_refresh_after_command()
    _wait_idle(c)
    assert len(refreshes) == 3


def test_new_command_restarts_the_schedule(monkeypatch):
    monkeypatch.setattr(connector_module, "COMMAND_REFRESH_DELAYS", (30, 60))
    c = _connector()
    c._schedule_refresh_after_command()
    first = c._command_refresh_timer
    c._schedule_refresh_after_command()
    assert first.finished.is_set()  # cancelled
    assert c._command_refresh_timer is not first
    c._command_refresh_timer.cancel()


def test_no_refresh_after_shutdown(fast_schedule):
    c = _connector()
    c._stop_event.set()
    c._schedule_refresh_after_command()
    _wait_idle(c)
    assert not c._wakeup_event.is_set()


def test_successful_command_schedules_refresh():
    c = MagicMock()
    handler = connector_module._refresh_afterwards(lambda self, cmd, args: args)
    assert handler(c, None, {"command": "wake"}) == {"command": "wake"}
    c._schedule_refresh_after_command.assert_called_once()


def test_failed_command_does_not_schedule_refresh():
    c = MagicMock()

    def failing(self, cmd, args):
        raise CommandError("nope")

    with pytest.raises(CommandError):
        connector_module._refresh_afterwards(failing)(c, None, {})
    c._schedule_refresh_after_command.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [
        "air_conditioning_settings_change",
        "air_conditioning_start_stop",
        "wake_sleep",
        "lock_unlock",
        "charging_start_stop",
        "charging_settings_change",
        "window_heating_start_stop",
    ],
)
def test_state_changing_commands_are_decorated(name):
    method = getattr(Connector, f"_Connector__on_{name}")
    assert hasattr(method, "__wrapped__")


def test_schedule_is_increasing_and_bounded():
    delays = connector_module.COMMAND_REFRESH_DELAYS
    assert list(delays) == sorted(set(delays))
    assert delays[0] >= 15  # the car needs time to wake and upload
    assert timedelta(seconds=delays[-1]) <= timedelta(minutes=2)
