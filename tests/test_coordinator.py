"""The PSA coordinator on top of the shared coordinator hooks."""
from unittest.mock import AsyncMock, MagicMock
from datetime import datetime

from homeassistant.components.binary_sensor import BinarySensorEntityDescription

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stellantis_vehicles.const import DOMAIN
from custom_components.stellantis_vehicles.base import StellantisBaseBinarySensor
from custom_components.stellantis_vehicles.client.psa.coordinator import PsaVehicleCoordinator

VEHICLE = {"vin": "VR3TESTVIN0000001", "type": "Electric"}


def _make(hass, status, maintenance=None):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    client = MagicMock()
    client.get_vehicle_status = AsyncMock(return_value=status)
    client.get_vehicle_maintenance = AsyncMock(return_value=maintenance or {})
    client.get_vehicle_last_trip = AsyncMock(return_value={})
    client.send_mqtt_message = AsyncMock(return_value="action-1")
    return PsaVehicleCoordinator(hass, {}, VEHICLE, client, {}, config_entry=entry), client


async def test_update_merges_maintenance_and_stops_polling_it_when_empty(hass):
    status = {"updatedAt": "2026-11-14T10:00:00Z", "ignition": {"type": "Stop"}}
    coordinator, client = _make(hass, status, {"mileageBeforeMaintenance": 1200, "daysBeforeMaintenance": 30, "updatedAt": "x"})
    data = await coordinator._async_update_data()
    assert data["maintenance"]["mileageBeforeMaintenance"] == 1200

    client.get_vehicle_maintenance.return_value = {}
    client.get_vehicle_status.return_value = {"updatedAt": "2026-11-14T10:01:00Z"}
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert client.get_vehicle_maintenance.await_count == 2


async def test_entities_of_other_clients_are_not_created_for_psa(hass):
    coordinator, _ = _make(hass, {})
    assert coordinator.supports("switch", "abrp_sync")
    assert not coordinator.supports("switch", "battery_preheating")
    assert not coordinator.supports("switch", "battery_charging_schedule")
    assert not coordinator.has_vehicle_charge_limit


async def test_mqtt_lock_change_overlays_rest_data(hass):
    status = {"updatedAt": "2026-11-14T10:00:00Z", "doorsState": {"lockedStates": ["Unlocked"], "createdAt": "2026-11-14T10:00:00Z"}}
    coordinator, _ = _make(hass, status)
    coordinator.data = await coordinator._async_update_data()

    # The first event only sets the baseline; a later change wins over REST.
    coordinator.apply_mqtt_event({"timestamp": "2026-11-14T10:00:30Z", "event_counter": 1, "doors": {"locking_state_code": 3}})
    assert coordinator.data["doorsState"]["lockedStates"] == ["Unlocked"]
    coordinator.apply_mqtt_event({"timestamp": "2026-11-14T10:01:00Z", "event_counter": 2, "doors": {"locking_state_code": 1}})
    assert coordinator.data["doorsState"]["lockedStates"] == ["Locked"]
    assert coordinator.diagnostics()["mqtt_state"]["event_counter"] == 2


async def test_mqtt_preconditioning_stop_beats_rest_of_the_same_second(hass):
    started, stopped, later = "2026-11-30T06:23:47Z", "2026-11-30T06:25:14Z", "2026-11-30T06:27:00Z"

    def rest(status, created_at, updated_at):
        return {"updatedAt": updated_at, "preconditioning": {"airConditioning": {"status": status, "createdAt": created_at}}}

    coordinator, client = _make(hass, rest("Enabled", started, started))
    coordinator.data = await coordinator._async_update_data()

    async def poll(status, created_at, updated_at):
        client.get_vehicle_status.return_value = rest(status, created_at, updated_at)
        coordinator.data = await coordinator._async_update_data()
        return coordinator.data["preconditioning"]["airConditioning"]["status"]

    coordinator.apply_mqtt_event({"timestamp": started, "event_counter": 1, "preconditioning": {"status_code": 1}})
    coordinator.apply_mqtt_event({"timestamp": stopped, "event_counter": 2, "preconditioning": {"status_code": 0}})
    assert coordinator.data["preconditioning"]["airConditioning"]["status"] == "Disabled"
    # The server can go back to the old status, stamped with the stop's own second, when the rest of the report is newer.
    assert await poll("Disabled", stopped, "2026-11-30T06:25:20Z") == "Disabled"
    assert await poll("Enabled", stopped, "2026-11-30T06:25:47Z") == "Disabled"
    # A start the server reports later still counts.
    assert await poll("Enabled", later, later) == "Enabled"


async def test_command_goes_through_the_client_and_blocks_the_next_one(hass):
    coordinator, client = _make(hass, {"updatedAt": "2026-11-14T10:00:00Z"})
    await coordinator.send_doors_command("Lock", "lock")
    client.send_mqtt_message.assert_awaited_once_with("/Doors", {"action": "lock"}, VEHICLE)
    assert coordinator.pending_action
    await coordinator.update_command_history("action-1", "0")
    assert not coordinator.pending_action


async def test_mqtt_preconditioning_uses_status_source_time(hass):
    rest_time = "2026-11-30T06:29:43Z"
    change_time = "2026-11-30T06:30:44Z"
    programs = [{"program": 1}]
    status = {
        "updatedAt": rest_time,
        "preconditioning": {"airConditioning": {
            "status": "Disabled", "createdAt": rest_time, "programs": programs}},
        "preconditionning": {"airConditioning": {
            "status": "Disabled", "createdAt": rest_time}},
    }
    coordinator, _ = _make(hass, status)
    coordinator.data = await coordinator._async_update_data()
    entity = StellantisBaseBinarySensor(
        coordinator,
        BinarySensorEntityDescription(key="preconditioning", translation_key="preconditioning"),
        ["preconditioning", "airConditioning", "status"],
        ["preconditioning", "airConditioning", "createdAt"],
        "Enabled",
    )
    label = coordinator.get_translation(
        "component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name",
        "last_updated",
    )
    assert entity.is_on is False
    assert entity.extra_state_attributes[label] == rest_time

    def apply(timestamp, counter, code, **extra):
        coordinator.apply_mqtt_event({
            "timestamp": timestamp, "event_counter": counter,
            "preconditioning": {"status_code": code}, **extra,
        })
        entity.coordinator_update()

    # A first snapshot must not override REST, even when its value differs.
    apply("2026-11-30T06:30:00Z", 1, 1)
    assert entity.is_on is False
    assert entity.extra_state_attributes[label] == rest_time
    apply("2026-11-30T06:30:01Z", 2, 0)
    apply(change_time, 3, 1)
    assert entity.is_on is True
    assert datetime.fromisoformat(entity.extra_state_attributes[label]) == datetime.fromisoformat(change_time)
    for key in ("preconditioning", "preconditionning"):
        climate = coordinator.data[key]["airConditioning"]
        assert climate["status"] == "Enabled"
        assert climate["createdAt"] == rest_time
        assert datetime.fromisoformat(climate["_mqtt_status_updated_at"]) == datetime.fromisoformat(change_time)
    assert coordinator.data["preconditioning"]["airConditioning"]["programs"] == programs

    # Repeated climate values in a new event must not manufacture a new time.
    apply("2026-11-30T06:31:00Z", 4, 1, doors={"locking_state_code": 1})
    assert datetime.fromisoformat(entity.extra_state_attributes[label]) == datetime.fromisoformat(change_time)
    # Out-of-order and unknown values do not overwrite the known state/time.
    apply("2026-11-30T06:30:30Z", 5, 0)
    apply("2026-11-30T06:31:10Z", 6, 99)
    assert entity.is_on is True
    assert datetime.fromisoformat(entity.extra_state_attributes[label]) == datetime.fromisoformat(change_time)

    # A fresh REST observation wins, even when the binary value stays ON.
    newer = "2026-11-30T06:32:00Z"
    coordinator.data = {"updatedAt": newer, "preconditioning": {
        "airConditioning": {"status": "Enabled", "createdAt": newer}}}
    coordinator._prepare_new_data(coordinator.data)
    entity.coordinator_update()
    assert entity.is_on is True
    assert entity.extra_state_attributes[label] == newer
    assert "_mqtt_status_updated_at" not in coordinator.data["preconditioning"]["airConditioning"]

    # A later known MQTT OFF change must use its own timestamp, not REST time.
    off_time = "2026-11-30T06:33:00Z"
    apply(off_time, 7, 0)
    assert entity.is_on is False
    assert datetime.fromisoformat(entity.extra_state_attributes[label]) == datetime.fromisoformat(off_time)
