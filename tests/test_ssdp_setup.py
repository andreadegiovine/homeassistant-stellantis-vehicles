"""A config entry of a Stellantis "2.0" app set up in a real Home Assistant instance, on a fake SSDP cloud."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from stellantis_ssdp import State

from custom_components.stellantis_vehicles.const import DOMAIN, INTEGRATION_VERSION

from .ssdp_fakes import EMAIL, PASSWORD, PIN, USER_ID, VIN, FakeCloud, enrolled_soft_token, make_token

CLIENT = "custom_components.stellantis_vehicles.client.ssdp.client"


@pytest.fixture
def cloud(hass):
    cloud = FakeCloud()

    async def integration_setup(hass, config):
        return True

    with patch(f"{CLIENT}.Client", cloud.client_class), \
         patch(f"{CLIENT}.password_login", cloud.password_login), \
         patch("custom_components.stellantis_vehicles.async_setup", integration_setup):
        hass.config.components.update({"frontend", "http", "webhook"})
        yield cloud


def _entry(hass, pin=PIN, enrolled=True):
    state = State(token=make_token(), soft_token=enrolled_soft_token() if enrolled else None)
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, title="MyOpel 2.0", unique_id=f"SD-{USER_ID}_MyOpel 2.0_", data={
        "client": "ssdp", "mobile_app": "MyOpel 2.0", "country_code": "", "customer_id": f"SD-{USER_ID}",
        "email": EMAIL, "password": PASSWORD, "pin_code": pin, "remote_commands": bool(pin and enrolled),
        "ssdp_state": state.to_dict(), "notifications": True, "anonymize_logs": True,
    })
    entry.add_to_hass(hass)
    return entry


def _entity_id(hass, platform, key):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{VIN}_{key}")


def _state(hass, platform, key):
    entity_id = _entity_id(hass, platform, key)
    return hass.states.get(entity_id) if entity_id else None


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_entry_sets_up_the_psa_entities_the_vehicle_reports(hass, cloud):
    entry = _entry(hass)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert cloud.clients[0].brand.name == "OPEL_EU"
    # The telemetry read to list the vehicle serves the first update.
    assert cloud.telemetry_calls == 1

    assert _state(hass, "sensor", "battery").state == "64"
    assert float(_state(hass, "sensor", "autonomy").state) == 184
    assert float(_state(hass, "sensor", "mileage").state) == 48438.9
    assert float(_state(hass, "sensor", "temperature").state) == 12.0
    assert float(_state(hass, "sensor", "service_battery_voltage").state) == 81
    assert _state(hass, "sensor", "days_before_maintenance").state == "80"
    assert _state(hass, "sensor", "type").state == "electric"
    assert _state(hass, "binary_sensor", "battery_plugged").state == "off"
    assert _state(hass, "binary_sensor", "battery_charging").state == "off"
    assert _state(hass, "binary_sensor", "engine").state == "off"
    assert _state(hass, "binary_sensor", "alarm").state == "on"
    assert _state(hass, "binary_sensor", "daylight").state == "off"
    tracker = _state(hass, "device_tracker", "vehicle")
    assert (tracker.attributes["latitude"], tracker.attributes["longitude"]) == (45.46, 9.19)
    # The last trip is read from the cloud at the first update.
    trip = _state(hass, "sensor", "last_trip")
    assert float(trip.state) == 2.9
    assert trip.attributes["avg_speed"] == "21.05 km/h"
    assert trip.attributes["electric_consumption"] == "0.16 kWh"

    # Sections the vehicle does not report get no entity.
    for platform, key in (("binary_sensor", "doors"), ("binary_sensor", "door_driver"), ("binary_sensor", "belt_driver"),
                          ("sensor", "oil_temperature"), ("sensor", "driving_behavior"), ("sensor", "fuel"),
                          ("switch", "avg_speed_correction"), ("switch", "battery_charging_limit"), ("time", "battery_charging_start"),
                          ("button", "charge_limit_on"), ("button", "charge_stop")):
        assert _state(hass, platform, key) is None, key
    for key in ("doors_lock", "doors_unlock", "horn", "lights", "wakeup", "preconditioning_start", "preconditioning_stop", "charge_start"):
        assert _state(hass, "button", key) is not None, key

    coordinator = entry.runtime_data.coordinators[0]
    assert coordinator.update_interval == timedelta(minutes=5)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    assert device.manufacturer == "Opel"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_command_is_sent_and_its_result_recorded(hass, cloud):
    entry = _entry(hass)
    await _setup(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": _entity_id(hass, "button", "doors_lock")}, blocking=True)
    assert cloud.commands == [(VIN, "locking", {"locking": {"state": "lock", "component": "Door"}})]
    coordinator = entry.runtime_data.coordinators[0]
    await hass.async_block_till_done(wait_background_tasks=True)
    assert list(coordinator.command_history.values())[0].endswith("Complete")

    await hass.services.async_call("button", "press", {"entity_id": _entity_id(hass, "button", "preconditioning_start")}, blocking=True)
    assert cloud.commands[-1][1:] == ("preconditioning", {"preconditioning": {"airConditioning": {"immediate": True}}})


@pytest.mark.parametrize(("outcome", "status"), [("timeout", "Timeout"), ("failed", "Failed")])
async def test_command_outcome_not_complete(hass, cloud, outcome, status):
    cloud.outcome = outcome
    entry = _entry(hass)
    await _setup(hass, entry)
    await hass.services.async_call("button", "press", {"entity_id": _entity_id(hass, "button", "horn")}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinators[0]
    assert list(coordinator.command_history.values())[0].endswith(status)


async def test_wrong_pin_refuses_the_command_without_reauthentication(hass, cloud):
    entry = _entry(hass, pin="0000")
    await _setup(hass, entry)
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call("button", "press", {"entity_id": _entity_id(hass, "button", "doors_unlock")}, blocking=True)
    assert not cloud.commands
    assert not any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


@pytest.mark.parametrize(("pin", "enrolled"), [("", False), (PIN, False), ("", True)])
async def test_without_pin_or_sms_activation_the_vehicle_is_read_only(hass, cloud, pin, enrolled):
    entry = _entry(hass, pin=pin, enrolled=enrolled)
    await _setup(hass, entry)
    assert _state(hass, "sensor", "battery").state == "64"
    assert _state(hass, "button", "doors_lock") is None
    assert _state(hass, "binary_sensor", "remote_commands") is None


async def test_rejected_login_starts_a_reauthentication(hass, cloud):
    from stellantis_ssdp import AuthenticationError
    entry = _entry(hass)

    class Refusing(cloud.client_class):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            async def refused():
                raise AuthenticationError("login rejected")
            self.api.list_vehicles = refused

    with patch(f"{CLIENT}.Client", Refusing):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_renewed_tokens_are_stored_and_secrets_kept_out_of_the_configuration(hass, cloud):
    entry = _entry(hass)
    await _setup(hass, entry)
    client = cloud.clients[0]
    renewed = State(token=make_token(serial=42), soft_token=client.state.soft_token)
    client._on_state_change(renewed)
    assert entry.data["ssdp_state"]["token"]["access_token"] == "access-42"
    assert entry.data["ssdp_state"]["soft_token"]["id"] == "device-1"
    config = entry.runtime_data._config
    assert not {"password", "pin_code", "ssdp_state"} & set(config)
    diagnostics = entry.runtime_data.diagnostics()["ssdp"]
    assert diagnostics == {"app": "MyOpel 2.0", "logged_in": True, "remote_commands_set_up": True, "remote_commands": True}
