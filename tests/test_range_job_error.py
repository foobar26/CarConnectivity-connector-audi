"""A failed fuelStatus/rangeStatus job must not blank the range.

Seen live 2026-12-05 while charging: the backend answered fuelStatus/rangeStatus with
"Upstream service responded with 504 Gateway Timeout". The connector then disabled all
drives, so total_range and the battery level were published empty and openHAB showed
NULL (no reach) until the next successful poll five minutes later.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from carconnectivity.drive import ElectricDrive
from carconnectivity.garage import Garage

from carconnectivity_connectors.audi.connector import _disable_drives_unless_range_job_failed
from carconnectivity_connectors.audi.vehicle import AudiHybridVehicle

GATEWAY_TIMEOUT = {"error": {"message": "Upstream service responded with 504 Gateway Timeout", "code": None}}


def _vehicle() -> AudiHybridVehicle:
    vehicle = AudiHybridVehicle(vin="TESTVIN", garage=Garage(parent=None), managing_connector=MagicMock())
    vehicle.drives.enabled = True
    drive = ElectricDrive(drive_id="secondary", drives=vehicle.drives)
    drive.enabled = True
    vehicle.drives.add_drive(drive)
    return vehicle


def test_range_sub_job_error_keeps_drives():
    vehicle = _vehicle()
    _disable_drives_unless_range_job_failed(vehicle, {"fuelStatus": {"rangeStatus": GATEWAY_TIMEOUT}})
    assert vehicle.drives.enabled


def test_whole_fuel_status_job_error_keeps_drives():
    vehicle = _vehicle()
    _disable_drives_unless_range_job_failed(vehicle, {"fuelStatus": GATEWAY_TIMEOUT})
    assert vehicle.drives.enabled


def test_missing_range_data_still_disables_drives():
    for data in ({}, {"fuelStatus": {}}, {"fuelStatus": {"rangeStatus": {"value": None}}}):
        vehicle = _vehicle()
        _disable_drives_unless_range_job_failed(vehicle, data)
        assert not vehicle.drives.enabled, data
