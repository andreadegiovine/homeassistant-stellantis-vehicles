import logging

from homeassistant.core import HomeAssistant
from homeassistant.components.button import ButtonEntityDescription

from .base import ( StellantisBaseButton, StellantisBaseActionButton )
from .utils import RateLimitException

from .const import (
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID
)

_LOGGER = logging.getLogger(__name__)

# Serialize command calls so a bulk action can't flood the Stellantis cloud.
PARALLEL_UPDATES = 1

async def async_setup_entry(hass:HomeAssistant, entry, async_add_entities) -> None:
    stellantis = entry.runtime_data

    if not stellantis.remote_commands:
        return

    entities = []

    vehicles = await stellantis.get_user_vehicles()

    for vehicle in vehicles:
        coordinator = await stellantis.async_get_coordinator(vehicle)

        description = ButtonEntityDescription(
            name = "wakeup",
            key = "wakeup",
            translation_key = "wakeup",
            icon = "mdi:sleep"
        )
        entities.extend([StellantisWakeUpButton(coordinator, description)])

        description = ButtonEntityDescription(
            name = "doors_lock",
            key = "doors_lock",
            translation_key = "doors_lock",
            icon = "mdi:car-door-lock"
        )
        entities.extend([StellantisDoorButton(coordinator, description, "lock")])

        description = ButtonEntityDescription(
            name = "doors_unlock",
            key = "doors_unlock",
            translation_key = "doors_unlock",
            icon = "mdi:car-door-lock-open"
        )
        entities.extend([StellantisDoorButton(coordinator, description, "unlock")])

        description = ButtonEntityDescription(
            name = "horn",
            key = "horn",
            translation_key = "horn",
            icon = "mdi:bullhorn"
        )
        entities.extend([StellantisHornButton(coordinator, description)])

        description = ButtonEntityDescription(
            name = "lights",
            key = "lights",
            translation_key = "lights",
            icon = "mdi:car-parking-lights"
        )
        entities.extend([StellantisLightsButton(coordinator, description)])

        description = ButtonEntityDescription(
            name = "preconditioning_start",
            key = "preconditioning_start",
            translation_key = "preconditioning_start",
            icon = "mdi:fan"
        )
        entities.extend([StellantisPreconditioningButton(coordinator, description, "activate")])

        description = ButtonEntityDescription(
            name = "preconditioning_stop",
            key = "preconditioning_stop",
            translation_key = "preconditioning_stop",
            icon = "mdi:fan-off"
        )
        entities.extend([StellantisPreconditioningButton(coordinator, description, "deactivate")])

        if coordinator.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            description = ButtonEntityDescription(
                name = "charge_start",
                key = "charge_start",
                translation_key = "charge_start",
                icon = "mdi:battery-charging"
            )
            entities.extend([StellantisChargingStartStopButton(coordinator, description, "immediate")])

            description = ButtonEntityDescription(
                name = "charge_stop",
                key = "charge_stop",
                translation_key = "charge_stop",
                icon = "mdi:battery-off"
            )
            entities.extend([StellantisChargingStartStopButton(coordinator, description, "delayed")])

            description = ButtonEntityDescription(
                name = "charge_limit_on",
                key = "charge_limit_on",
                translation_key = "charge_limit_on",
                icon = "mdi:battery-lock"
            )
            entities.extend([StellantisChargingLimitButton(coordinator, description, "daily")])

            description = ButtonEntityDescription(
                name = "charge_limit_off",
                key = "charge_limit_off",
                translation_key = "charge_limit_off",
                icon = "mdi:battery-lock-open"
            )
            entities.extend([StellantisChargingLimitButton(coordinator, description, "trip")])

    async_add_entities([entity for entity in entities if entity._coordinator.supports("button", entity._key)])


class StellantisWakeUpButton(StellantisBaseButton):
    async def async_press(self):
        try:
            await self._coordinator.send_wakeup_command(self.name)
        except RateLimitException:
            self._coordinator.update_command_history_rate_limit(self.name)

class StellantisDoorButton(StellantisBaseActionButton):
    async def async_press(self):
        await self._coordinator.send_doors_command(self.name, self._action)

class StellantisHornButton(StellantisBaseButton):
    async def async_press(self):
        await self._coordinator.send_horn_command(self.name)

class StellantisLightsButton(StellantisBaseButton):
    async def async_press(self):
        await self._coordinator.send_lights_command(self.name)

class StellantisChargingStartStopButton(StellantisBaseActionButton):
    @property
    def available(self):
        client_rule = self._coordinator.command_available(self._key)
        if client_rule is not None:
            return super().available and client_rule
        if self._coordinator._sensors.get("battery_charging") == "InProgress" and self._key == "charge_start":
            return False
        if self._coordinator._sensors.get("battery_charging") in ["Finished", "Stopped"] and self._key == "charge_stop":
            return False
        charging_inprogress_stopped = self._coordinator._sensors.get("battery_charging") in ["InProgress", "Stopped"]
        charging_finished = self._coordinator._sensors.get("battery_charging") == "Finished"
        current_battery = self._coordinator._sensors.get("battery")
        return super().available and self._coordinator._sensors.get("time_battery_charging_start") and (charging_inprogress_stopped or (charging_finished and current_battery and int(float(current_battery)) < 100))

    async def async_press(self):
        await self._coordinator.send_charge_command(self.name, False, self._action)

class StellantisPreconditioningButton(StellantisBaseActionButton):
    @property
    def available(self) -> bool:
        client_rule = self._coordinator.command_available(self._key)
        if client_rule is not None:
            return bool(super().available and client_rule)
        if self._coordinator.vehicle_type not in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            return False
        # The battery limit applies to starting only.
        if self._action == "deactivate":
            return bool(super().available)

        min_charge = 20
        # Waiting the min value from https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/issues/226
        # min_charge = 50
        # if self._coordinator.vehicle_type == VEHICLE_TYPE_HYBRID:
        #     min_charge = 20
        check_battery_level = self._coordinator._sensors.get("battery") and int(float(self._coordinator._sensors.get("battery"))) >= min_charge
        check_battery_charging = self._coordinator._sensors.get("battery_charging") == "InProgress"

        return bool(super().available and (check_battery_level or check_battery_charging))

    async def async_press(self):
        await self._coordinator.send_preconditioning_command(self.name, self._action)

class StellantisChargingLimitButton(StellantisBaseActionButton):
    async def async_press(self):
        await self._coordinator.send_charge_limit_command(self.name, self._action)