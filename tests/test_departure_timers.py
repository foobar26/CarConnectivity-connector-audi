"""departureTimers job: keep the raw timer list (JSON) so it reaches MQTT, log it when it changes."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock

from carconnectivity.garage import Garage

from carconnectivity_connectors.audi.climatization import AudiClimatization
from carconnectivity_connectors.audi.connector import Connector
from carconnectivity_connectors.audi.vehicle import AudiElectricVehicle, AudiVehicle

TIMERS = [
    {
        "id": 1,
        "enabled": True,
        "climatisation": True,
        "recurringTimer": {"departureTimeLocal": "07:30", "repetitionDays": ["monday", "friday"]},
    },
    {"id": 2, "enabled": False, "singleTimer": {"departureDateTimeLocal": "2026-12-18T07:30:00"}},
]


def _vehicle() -> AudiElectricVehicle:
    """Built like the connector does (AudiVehicle promoted), so the object tree is linked both ways."""
    garage = Garage(parent=None)
    vehicle = AudiVehicle(vin="TESTVIN", garage=garage, managing_connector=MagicMock())
    garage.add_vehicle("TESTVIN", vehicle)
    electric = AudiElectricVehicle(garage=garage, origin=vehicle)
    garage.replace_vehicle("TESTVIN", electric)
    return electric


def _apply(vehicle, status) -> MagicMock:
    connector = MagicMock()
    Connector._apply_departure_timers(connector, vehicle, status)
    return connector


def test_raw_timers_stored_as_json():
    vehicle = _vehicle()
    connector = _apply(vehicle, {"carCapturedTimestamp": "2026-12-17T10:00:00Z", "timers": TIMERS})
    assert isinstance(vehicle.climatization, AudiClimatization)
    assert json.loads(vehicle.climatization.departure_timers.raw_data.value) == TIMERS
    connector._update_online_tracking.assert_called_once()


def test_logged_only_when_changed(caplog):
    vehicle = _vehicle()
    with caplog.at_level(logging.INFO, logger="carconnectivity.connectors.audi"):
        _apply(vehicle, {"carCapturedTimestamp": "2026-12-17T10:00:00Z", "timers": TIMERS})
        _apply(vehicle, {"carCapturedTimestamp": "2026-12-17T10:05:00Z", "timers": TIMERS})
    assert sum("Departure timers for TESTVIN" in r.getMessage() for r in caplog.records) == 1


def test_missing_timestamp_ignored():
    vehicle = _vehicle()
    _apply(vehicle, {"timers": TIMERS})
    climatization = vehicle.climatization
    assert not isinstance(climatization, AudiClimatization) or climatization.departure_timers.raw_data.value is None


def test_a6_climatisation_timers_status_in_departure_job_is_used():
    """Live A6 e-tron reply 2026-12-17: departureTimers job carries climatisationTimersStatus, not departureTimersStatus."""
    timers = [{"id": 1, "enabled": False, "recurringTimer": {"startTime": "06:35", "repetitionDays": ["monday"]}}]
    data = {
        "fuelStatus": {},  # status processing is nested under the fuelStatus check
        "departureTimers": {
            "chargingTimersStatus": {"value": {"carCapturedTimestamp": "2026-12-17T14:54:07Z"}},
            "climatisationTimersStatus": {"value": {"carCapturedTimestamp": "2026-12-17T14:54:07Z", "timers": timers}},
        },
    }
    vehicle = _vehicle()
    connector = MagicMock()
    connector._apply_departure_timers.side_effect = lambda *a: Connector._apply_departure_timers(connector, *a)
    Connector._process_vehicle_status_data(connector, vehicle, data)
    connector._apply_departure_timers.assert_called_once()
    assert json.loads(vehicle.climatization.departure_timers.raw_data.value) == timers


# --- writing ---------------------------------------------------------------------------------------------------

import pytest  # noqa: E402
from carconnectivity.errors import SetterError  # noqa: E402

from carconnectivity_connectors.audi.connector import merge_timer_update  # noqa: E402

CURRENT = json.dumps(TIMERS, sort_keys=True)
NEW_2 = {"id": 2, "enabled": True, "singleTimer": {"startDateTime": "2026-12-20T06:00:00Z"}}


def test_merge_replaces_named_timer_and_keeps_others_verbatim():
    merged = merge_timer_update(CURRENT, json.dumps(NEW_2))
    assert merged == [TIMERS[0], NEW_2]


def test_merge_accepts_list():
    first = dict(TIMERS[0], enabled=False)
    assert merge_timer_update(CURRENT, json.dumps([first, NEW_2])) == [first, NEW_2]


@pytest.mark.parametrize(
    "update",
    [
        "not json",
        "[]",
        json.dumps({"id": 9, "enabled": True, "singleTimer": {}}),
        json.dumps({"id": 2, "enabled": "yes", "singleTimer": {}}),
        json.dumps({"id": 2, "enabled": True}),
        json.dumps({"id": 2, "enabled": True, "singleTimer": {}, "recurringTimer": {}}),
    ],
)
def test_merge_rejects_bad_updates(update):
    with pytest.raises(SetterError):
        merge_timer_update(CURRENT, update)


def test_merge_needs_current_timers():
    with pytest.raises(SetterError):
        merge_timer_update(None, json.dumps(NEW_2))


def _writable_vehicle():
    vehicle = _vehicle()
    connector = MagicMock()
    Connector._apply_departure_timers(
        connector, vehicle, {"carCapturedTimestamp": "2026-12-17T10:00:00Z", "timers": TIMERS}, "climatisation/timers"
    )
    return vehicle, connector


def test_attribute_is_writable_with_hook():
    vehicle, connector = _writable_vehicle()
    attribute = vehicle.climatization.departure_timers.raw_data
    assert attribute.is_changeable
    assert vehicle.climatization.departure_timers.api_path == "climatisation/timers"


def test_set_puts_full_list_and_keeps_published_value():
    vehicle, _ = _writable_vehicle()
    attribute = vehicle.climatization.departure_timers.raw_data
    connector = MagicMock()
    connector.session.put.return_value = MagicMock(status_code=202, text='{"data":{"requestID":"x"}}')
    result = Connector._on_departure_timers_set(connector, attribute, json.dumps(NEW_2))
    url = connector.session.put.call_args.args[0]
    assert url.endswith("/vehicles/TESTVIN/climatisation/timers")
    assert json.loads(connector.session.put.call_args.kwargs["data"]) == {"timers": [TIMERS[0], NEW_2]}
    assert result == CURRENT  # unchanged until the car reports the new timers
    connector._command_started.assert_called_once()
    assert connector._command_started.call_args.args == ("climatisation timers",)
    check = connector._command_started.call_args.kwargs["settled_check"]
    assert check() is False  # car still reports the old timers
    # car reports timer 2 applied; it also rolled timer 1 on its own, which must not block
    rolled = dict(TIMERS[0], recurringTimer={"departureTimeLocal": "08:00", "repetitionDays": ["monday"]})
    car_now = [rolled, dict(NEW_2, singleTimer={"startDateTime": "2026-12-20T06:00:00Z", "targetDateTime": "x"})]
    attribute._set_value(json.dumps(car_now, sort_keys=True), measured=datetime.now(tz=timezone.utc))
    assert check() is True


def test_set_raises_on_http_error():
    vehicle, _ = _writable_vehicle()
    attribute = vehicle.climatization.departure_timers.raw_data
    connector = MagicMock()
    connector.session.put.return_value = MagicMock(status_code=400, text="bad request")
    with pytest.raises(SetterError):
        Connector._on_departure_timers_set(connector, attribute, json.dumps(NEW_2))
    connector._command_started.assert_not_called()


def test_timers_applied_compares_only_user_fields():
    from carconnectivity_connectors.audi.connector import timers_applied

    wanted = {5: {"id": 5, "enabled": True, "recurringTimer": {"startTime": "06:00", "recurringOn": {"mondays": True}}}}
    car = [
        {
            "id": 5,
            "enabled": True,
            "recurringTimer": {
                "startTime": "06:00",
                "recurringOn": {"mondays": True},
                "targetTime": "06:00",
                "repetitionDays": ["monday"],
            },
        }
    ]
    assert timers_applied(json.dumps(car), wanted)
    car[0]["enabled"] = False
    assert not timers_applied(json.dumps(car), wanted)
    car[0]["enabled"] = True
    car[0]["recurringTimer"]["startTime"] = "05:00"
    assert not timers_applied(json.dumps(car), wanted)
    assert not timers_applied(None, wanted)
