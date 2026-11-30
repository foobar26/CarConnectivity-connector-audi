"""Refresh after remote commands, and measured timestamps surviving re-delivery."""

from __future__ import annotations

import threading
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
    c._wakeup_event = threading.Event()
    c._command_refresh_timer = None
    c._command_refresh_lock = threading.Lock()
    c._refresh_after_command = lambda: Connector._refresh_after_command(c)
    return c


@pytest.fixture
def short_delay(monkeypatch):
    monkeypatch.setattr(connector_module, "COMMAND_REFRESH_DELAY", 0.05)


def test_refresh_fires_after_delay(short_delay):
    c = _connector()
    Connector._schedule_refresh_after_command(c)
    assert not c._wakeup_event.is_set()
    assert c._wakeup_event.wait(1.0)


def test_new_command_restarts_the_wait(monkeypatch):
    monkeypatch.setattr(connector_module, "COMMAND_REFRESH_DELAY", 30)
    c = _connector()
    Connector._schedule_refresh_after_command(c)
    first = c._command_refresh_timer
    Connector._schedule_refresh_after_command(c)
    assert first.finished.is_set()  # cancelled
    assert c._command_refresh_timer is not first
    c._command_refresh_timer.cancel()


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


def test_timedelta_sanity():
    assert timedelta(seconds=connector_module.COMMAND_REFRESH_DELAY) >= timedelta(seconds=60)
