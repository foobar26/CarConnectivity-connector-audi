"""departureTimers job: keep the raw timer list (JSON) so it reaches MQTT, log it when it changes."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

from carconnectivity.garage import Garage

from carconnectivity_connectors.audi.climatization import AudiClimatization
from carconnectivity_connectors.audi.connector import Connector
from carconnectivity_connectors.audi.vehicle import AudiElectricVehicle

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
    return AudiElectricVehicle(vin="TESTVIN", garage=Garage(parent=None), managing_connector=MagicMock())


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
    connector._apply_departure_timers.side_effect = lambda v, s: Connector._apply_departure_timers(connector, v, s)
    Connector._process_vehicle_status_data(connector, vehicle, data)
    connector._apply_departure_timers.assert_called_once()
    assert json.loads(vehicle.climatization.departure_timers.raw_data.value) == timers
