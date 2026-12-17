"""SSDP telemetries and trips translated into the layout the shared entities read."""
import copy

from custom_components.stellantis_vehicles.client.ssdp.status import normalize_status, normalize_trip, vehicle_type

from .ssdp_fakes import TELEMETRY, TRIP


def test_telemetry_of_an_electric_vehicle():
    assert vehicle_type(TELEMETRY) == "Electric"
    data = normalize_status(TELEMETRY)
    # The sections move out of "vehicle"; privacy and environment stay.
    assert data["odometer"]["mileage"] == 48438.9
    assert data["ignition"]["type"] == "Stop"
    assert data["privacy"]["state"] == "None"
    assert data["environment"]["air"]["temp"] == 12.0
    assert data["alarm"]["status"]["activation"] == "Active"
    assert data["maintenance"]["daysBeforeMaintenance"] == 80
    electric = data["energies"][0]
    assert (electric["level"], electric["autonomy"]) == (64.0, 184)
    charging = electric["extension"]["electric"]["charging"]
    assert (charging["chargingRate"], charging["nextDelayedTime"]) == (0, "PT8H")
    assert data["energy"] == [{"type": "Electric", "updatedAt": "2026-12-17T07:52:00.000Z"}]
    # location becomes lastPosition, dated with the status.
    position = data["lastPosition"]
    assert position["geometry"]["coordinates"] == [9.19, 45.46]
    assert position["properties"]["createdAt"] == "2026-12-17T07:52:00.000Z"
    assert "location" not in data and "vehicle" not in data
    # The input is left as it was.
    assert "lastPosition" not in TELEMETRY["vehicle"]


def test_doors_and_engine_types():
    telemetry = copy.deepcopy(TELEMETRY)
    telemetry["vehicle"]["doorsState"] = {"lockedState": ["Locked", "RearDoorsLocked"], "opening": [{"identifier": "Driver", "state": "Closed"}]}
    assert normalize_status(telemetry)["doorsState"]["lockedStates"] == ["Locked", "RearDoorsLocked"]
    telemetry["vehicle"]["energies"].append({"type": "Fuel", "level": 50, "autonomy": 400})
    assert vehicle_type(telemetry) == "Hybrid"
    telemetry["vehicle"]["energies"] = [{"type": "Fuel", "level": 50, "autonomy": 400}]
    assert vehicle_type(telemetry) == "Thermic"


def test_empty_telemetry_is_no_data():
    assert normalize_status({}) == {}
    assert normalize_status({"vehicle": {}}) == {}


def test_trip_in_the_psa_format():
    trip = normalize_trip(TRIP)
    assert trip["distance"] == 2.9 and trip["duration"] == 496 and trip["startMileage"] == 48436.0
    # Reported in km/h, handed to the sensor in m/s as PSA reports it.
    assert round(trip["kinetic"]["avgSpeed"] * 3.6, 2) == 21.05
    assert trip["energyConsumptions"] == [{"type": "Electric", "consumption": 160.0, "avgConsumption": 5517.241}]
    assert normalize_trip({"stats": {"distance": {"total": 1}}}) is None
