import logging

from homeassistant.core import HomeAssistant
from homeassistant.components.binary_sensor import ( BinarySensorEntity, BinarySensorEntityDescription, BinarySensorDeviceClass )
from homeassistant.const import EntityCategory

from .base import ( StellantisBaseBinarySensor, StellantisBaseEntity )

from .const import (
    BINARY_SENSORS_DEFAULT
)

from .utils import parse_preconditioning_programs

_LOGGER = logging.getLogger(__name__)

# Read-only platform, all state is provided by the coordinator.
PARALLEL_UPDATES = 0

async def async_setup_entry(hass:HomeAssistant, entry, async_add_entities) -> None:
    stellantis = entry.runtime_data
    entities = []

    vehicles = await stellantis.get_user_vehicles()

    for vehicle in vehicles:
        coordinator = await stellantis.async_get_coordinator(vehicle)

        for key in BINARY_SENSORS_DEFAULT:
            default_value = BINARY_SENSORS_DEFAULT.get(key, {})
            sensor_engine_limit = default_value.get("engine", [])
            if not sensor_engine_limit or coordinator.vehicle_type in sensor_engine_limit:
                if default_value.get("value_map", None) and default_value.get("updated_at_map", None):
                    description = BinarySensorEntityDescription(
                        name = key,
                        key = key,
                        translation_key = key,
                        icon = default_value.get("icon", None),
                        device_class = default_value.get("device_class", None),
                        entity_category = default_value.get("entity_category", None)
                    )
                    sensor_class = StellantisPreconditioningBinarySensor if key == "preconditioning" else StellantisBaseBinarySensor
                    entities.extend([sensor_class(coordinator, description, default_value.get("value_map"), default_value.get("updated_at_map"), default_value.get("on_value", None))])

        if stellantis.remote_commands:
            description = BinarySensorEntityDescription(
                name = "remote_commands",
                key = "remote_commands",
                translation_key = "remote_commands",
                icon = "mdi:broadcast",
                device_class = BinarySensorDeviceClass.CONNECTIVITY,
                entity_category = EntityCategory.DIAGNOSTIC
            )
            entities.extend([StellantisRemoteCommandsBinarySensor(coordinator, description)])

            description = BinarySensorEntityDescription(
                name = "command_pending",
                key = "command_pending",
                translation_key = "command_pending",
                icon = "mdi:progress-clock",
                entity_category = EntityCategory.DIAGNOSTIC
            )
            entities.extend([StellantisCommandPendingBinarySensor(coordinator, description)])

    async_add_entities([entity for entity in entities if entity._coordinator.supports("binary_sensor", entity._key)])


class StellantisPreconditioningBinarySensor(StellantisBaseBinarySensor):
    def coordinator_update(self) -> None:
        """ Coordinator update, with the vehicle's own programs as an attribute. """
        super().coordinator_update()
        programs = self.get_value_from_map(["preconditioning", "airConditioning", "programs"])
        # A status without the section keeps the last known ones.
        if programs is not None:
            self._attr_extra_state_attributes["programs"] = parse_preconditioning_programs(programs)


class StellantisRemoteCommandsBinarySensor(StellantisBaseEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool:
        """ Remote commands channel state, same check as available_command. """
        return bool(self._stellantis and self._stellantis.commands_available)

    def coordinator_update(self) -> None:
        pass


class StellantisCommandPendingBinarySensor(StellantisBaseEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool:
        """ Pending remote command. """
        return self._coordinator.pending_action

    def coordinator_update(self) -> None:
        pass