"""charging.batteryStatus must drive the electric level while the car charges.

During charging the backend keeps the parking-time carCapturedTimestamp on
fuelStatus.rangeStatus / measurements.fuelLevelStatus, so only batteryStatus
carries a fresh timestamp (seen live 2026-11-30: level stuck at 36% for hours
while batteryStatus already reported 100%).
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

from carconnectivity.drive import ElectricDrive
from carconnectivity.garage import Garage

from carconnectivity_connectors.audi.connector import Connector
from carconnectivity_connectors.audi.vehicle import AudiCombustionVehicle, AudiHybridVehicle


def _garage() -> Garage:
    return Garage(parent=None)


def _vehicle() -> AudiHybridVehicle:
    vehicle = AudiHybridVehicle(vin="TESTVIN", garage=_garage(), managing_connector=MagicMock())
    drive = ElectricDrive(drive_id="secondary", drives=vehicle.drives)
    drive.enabled = True
    vehicle.drives.add_drive(drive)
    return vehicle


def _apply(vehicle, status) -> MagicMock:
    connector = MagicMock()
    Connector._apply_battery_status(connector, vehicle, status)
    return connector


def _ts(hhmm: str) -> datetime:
    return datetime.fromisoformat(f"2026-11-30T{hhmm}:00+00:00")


def test_battery_status_overrides_stale_range_status():
    vehicle = _vehicle()
    drive = vehicle.get_electric_drive()
    # Parked/plugged in: rangeStatus captured at 14:40.
    drive.level._set_value(36, measured=_ts("14:40"))
    # Charging progress only shows up in batteryStatus.
    _apply(vehicle, {"carCapturedTimestamp": "2026-11-30T16:38:50Z", "currentSOC_pct": 100, "cruisingRangeElectric_km": 88})
    assert drive.level.value == 100
    assert drive.range.value == 88
    # A later poll re-delivering the stale rangeStatus must not roll it back.
    drive.level._set_value(36, measured=_ts("14:40"))
    assert drive.level.value == 100


def test_older_battery_status_does_not_override_newer_value():
    vehicle = _vehicle()
    drive = vehicle.get_electric_drive()
    drive.level._set_value(80, measured=_ts("18:00"))
    _apply(vehicle, {"carCapturedTimestamp": "2026-11-30T16:00:00Z", "currentSOC_pct": 50})
    assert drive.level.value == 80


def test_updates_online_tracking_with_capture_time():
    vehicle = _vehicle()
    connector = _apply(vehicle, {"carCapturedTimestamp": "2026-11-30T16:38:50Z", "currentSOC_pct": 99})
    connector._update_online_tracking.assert_called_once()
    assert connector._update_online_tracking.call_args.kwargs["last_measurement"] == datetime(
        2026, 11, 30, 16, 38, 50, tzinfo=timezone.utc
    )


def test_ignored_without_timestamp_or_electric_drive():
    vehicle = _vehicle()
    _apply(vehicle, {"currentSOC_pct": 99})
    assert vehicle.get_electric_drive().level.value is None

    combustion = AudiCombustionVehicle(vin="TESTVIN2", garage=_garage(), managing_connector=MagicMock())
    _apply(combustion, {"carCapturedTimestamp": "2026-11-30T16:38:50Z", "currentSOC_pct": 99})  # no error
