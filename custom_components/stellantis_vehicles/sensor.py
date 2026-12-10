import logging
from time import ( strftime, gmtime )
from copy import deepcopy

from homeassistant.core import HomeAssistant
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.const import ( UnitOfLength, UnitOfSpeed, UnitOfEnergy, UnitOfVolume, UnitOfPower, PERCENTAGE )
from homeassistant.components.sensor.const import ( SensorDeviceClass )
from homeassistant.const import EntityCategory

from .base import ( StellantisBaseSensor, StellantisRestoreSensor )
from .utils import ( get_datetime, sort_dict )

from .const import (
    SENSORS_DEFAULT,
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID,
    MS_TO_KMH_CONVERSION,
    KWH_CORRECTION
)

_LOGGER = logging.getLogger(__name__)

# Read-only platform, all state is provided by the coordinator.
PARALLEL_UPDATES = 0

async def async_setup_entry(hass:HomeAssistant, entry, async_add_entities) -> None:
    stellantis = entry.runtime_data
    entities = []

    vehicles = await stellantis.get_user_vehicles()

    for vehicle in vehicles:
        coordinator = await stellantis.async_get_coordinator(vehicle)

        for key in SENSORS_DEFAULT:
            default_value = SENSORS_DEFAULT.get(key, {})
            sensor_engine_limit = default_value.get("engine", [])
            if not sensor_engine_limit or coordinator.vehicle_type in sensor_engine_limit:
                if default_value.get("value_map", None) and default_value.get("updated_at_map", None):
                    description = SensorEntityDescription(
                        name = key,
                        key = key,
                        translation_key = key,
                        icon = default_value.get("icon", None),
                        unit_of_measurement = default_value.get("unit_of_measurement", None),
                        device_class = default_value.get("device_class", None),
                        state_class = default_value.get("state_class", None),
                        suggested_display_precision = default_value.get("suggested_display_precision", None)
                    )
                    entities.extend([StellantisBaseSensor(coordinator, description, default_value.get("value_map"), default_value.get("updated_at_map"), default_value.get("available", None))])

        if coordinator.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            description = SensorEntityDescription(
                name = "last_charge",
                key = "last_charge",
                translation_key = "last_charge",
                icon = "mdi:ev-station",
                device_class = SensorDeviceClass.TIMESTAMP,
                entity_category = EntityCategory.DIAGNOSTIC
            )
            entities.extend([StellantisLastChargeSensor(coordinator, description)])

        description = SensorEntityDescription(
            name = "type",
            key = "type",
            translation_key = "type",
            icon = "mdi:car-info",
            entity_category = EntityCategory.DIAGNOSTIC
        )
        entities.extend([StellantisTypeSensor(coordinator, description)])

        if stellantis.remote_commands:
            description = SensorEntityDescription(
                name = "command_status",
                key = "command_status",
                translation_key = "command_status",
                icon = "mdi:format-list-bulleted-type",
                entity_category = EntityCategory.DIAGNOSTIC
            )
            entities.extend([StellantisCommandStatusSensor(coordinator, description)])

        description = SensorEntityDescription(
            name = "last_trip",
            key = "last_trip",
            translation_key = "last_trip",
            icon = "mdi:map-marker-path",
            unit_of_measurement = UnitOfLength.KILOMETERS,
            device_class = SensorDeviceClass.DISTANCE,
            entity_category = EntityCategory.DIAGNOSTIC
        )
        entities.extend([StellantisLastTripSensor(coordinator, description)])

#         description = SensorEntityDescription(
#             name = "total_trip",
#             key = "total_trip",
#             translation_key = "total_trip",
#             icon = "mdi:map-marker-path"
#         )
#         entities.extend([StellantisTotalTripSensor(coordinator, description)])

#         await coordinator.async_request_refresh()

    async_add_entities([entity for entity in entities if entity._coordinator.supports("sensor", entity._key)])


class StellantisTypeSensor(StellantisRestoreSensor):
    def coordinator_update(self):
        self._attr_native_value = self._coordinator.vehicle_type.lower()

class StellantisCommandStatusSensor(StellantisRestoreSensor):
    def coordinator_update(self):
        command_history = self._coordinator.command_history
        if command_history:
            self._attr_native_value = command_history[next(iter(command_history))]

class StellantisLastTripSensor(StellantisRestoreSensor):
    def coordinator_update(self):
        last_trip = self._coordinator._last_trip
        if not last_trip:
            return

        state = None
        if "distance" in last_trip:
            state = last_trip["distance"]
        self._attr_native_value = state

        attributes = {}
        if "duration" in last_trip and float(last_trip["duration"]) > 0:
            attributes["duration"] = strftime("%H:%M:%S", gmtime(last_trip["duration"]))
        if "startMileage" in last_trip:
            attributes["start_mileage"] = str(last_trip["startMileage"]) + " " + UnitOfLength.KILOMETERS
        if "kinetic" in last_trip:
            if "avgSpeed" in last_trip["kinetic"] and float(last_trip["kinetic"]["avgSpeed"]) > 0:
                # The unit of avgSpeed differs between vehicles (m/s or km/h): use distance and duration when available.
                if float(last_trip.get("distance") or 0) > 0 and float(last_trip.get("duration") or 0) > 0:
                    avg_speed_kmh = float(last_trip["distance"]) / float(last_trip["duration"]) * 3600
                else:
                    avg_speed_kmh = float(last_trip["kinetic"]["avgSpeed"]) * MS_TO_KMH_CONVERSION
                attributes["avg_speed"] = str(round(avg_speed_kmh, 2)) + " " + UnitOfSpeed.KILOMETERS_PER_HOUR
            if "maxSpeed" in last_trip["kinetic"] and float(last_trip["kinetic"]["maxSpeed"]) > 0:
                max_speed_kmh = float(last_trip["kinetic"]["maxSpeed"])
                attributes["max_speed"] = str(round(max_speed_kmh, 2)) + " " + UnitOfSpeed.KILOMETERS_PER_HOUR
        if "energyConsumptions" in last_trip:
            for consumption in last_trip["energyConsumptions"]:
                if "type" not in consumption:
                    continue
                if consumption["type"] == VEHICLE_TYPE_ELECTRIC:
                    consumption_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
                    avg_consumption_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR+"/100"+UnitOfLength.KILOMETERS
                    divide = 1000
                    correction_on = self._coordinator._sensors.get("switch_battery_values_correction", False)
                    if correction_on:
                        divide = divide / KWH_CORRECTION
                else:
                    consumption_unit_of_measurement = UnitOfVolume.LITERS
                    avg_consumption_unit_of_measurement = UnitOfVolume.LITERS+"/100"+UnitOfLength.KILOMETERS
                    divide = 100
                if "consumption" in consumption and round(float(consumption["consumption"])/divide, 2) > 0:
                    attributes[consumption["type"].lower() + "_consumption"] = str(round(float(consumption["consumption"])/divide, 2)) + " " + consumption_unit_of_measurement
                if "avgConsumption" in consumption and round(float(consumption["avgConsumption"])/divide, 2) > 0:
                    attributes[consumption["type"].lower() + "_avg_consumption"] = str(round(float(consumption["avgConsumption"])/divide, 2)) + " " + avg_consumption_unit_of_measurement
        self._attr_extra_state_attributes = attributes

# class StellantisTotalTripSensor(StellantisRestoreSensor):
#     def coordinator_update(self):
#         total_trip = self._coordinator._total_trip
#         if not total_trip:
#             return
#         totals = total_trip["totals"]
#         trips = total_trip["trips"]
#         included = len(trips)
#         results = {}
#         inde = 1
#         for trip in trips:
#             _LOGGER.error(inde)
#             inde = inde + 1
#             for engine in trip["engine"]:
#                 if engine + "_distance" not in results:
#                     results[engine + "_distance"] = 0
#                 if engine + "_consumption" not in results:
#                     results[engine + "_consumption"] = 0
#                 results[engine + "_distance"] = results[engine + "_distance"] + trip["engine"][engine]["distance"]
#                 results[engine + "_consumption"] = results[engine + "_consumption"] + trip["engine"][engine]["consumption"]
#                 results[engine + "_avg_consumption"] = results[engine + "_consumption"] / results[engine + "_distance"] * 100
#
#         self._attr_native_value = str(included) + "/" + str(totals)
#         self._attr_extra_state_attributes = results

class StellantisLastChargeSensor(StellantisRestoreSensor):

    def coordinator_update(self):
        in_progress = self._coordinator._sensors.get("battery_charging") == "InProgress"

        # Add mileage attribute
        unit_of_measurement = {
            "initial_percentage": PERCENTAGE,
            "final_percentage": PERCENTAGE,
            "recharged_percent": PERCENTAGE,
            "initial_energy": UnitOfEnergy.KILO_WATT_HOUR,
            "final_energy": UnitOfEnergy.KILO_WATT_HOUR,
            "recharged_energy": UnitOfEnergy.KILO_WATT_HOUR,
            "avg_power": UnitOfPower.KILO_WATT,
            "initial_autonomy": UnitOfLength.KILOMETERS,
            "final_autonomy": UnitOfLength.KILOMETERS,
            "recharged_autonomy": UnitOfLength.KILOMETERS,
            "mileage": UnitOfLength.KILOMETERS
        }

        attributes = deepcopy(self._attr_extra_state_attributes)

        # Remove units of measurement in attributes for being able to calculate
        for attribute in attributes:
            if attribute in unit_of_measurement:
                attributes[attribute] = attributes[attribute].replace(f" {unit_of_measurement[attribute]}", "")
        
        prev_in_progress = "in_progress" in attributes and attributes["in_progress"]

        divide = 1000
        correction_on = self._coordinator._sensors.get("switch_battery_values_correction", False)
        if correction_on:
            divide = divide / KWH_CORRECTION

        if in_progress and not prev_in_progress:
            # Start of charging detected
            self._attr_native_value = get_datetime()          
            attributes = {} # Clear all previous attributes
            attributes["in_progress"] = True
            if self._coordinator._sensors.get("mileage") is not None:
                attributes["mileage"] = round(self._coordinator._sensors.get("mileage")) # add mileage attribute
            if self._coordinator._sensors.get("battery") is not None:
                attributes["initial_percentage"] = round(self._coordinator._sensors.get("battery"))
            if self._coordinator._sensors.get("battery_residual") is not None:
                attributes["initial_energy"] = round(float(self._coordinator._sensors.get("battery_residual")) / divide, 2)
            if self._coordinator._sensors.get("autonomy") is not None:
                attributes["initial_autonomy"] = self._coordinator._sensors.get("autonomy")

        elif prev_in_progress and not in_progress:
            # End of charging detected
            del attributes["in_progress"]
            attributes["final_time"] = get_datetime()
            if self._coordinator._sensors.get("battery") is not None:
                attributes["final_percentage"] = round(self._coordinator._sensors.get("battery"))
            if self._coordinator._sensors.get("battery_residual") is not None:
                attributes["final_energy"] = round(float(self._coordinator._sensors.get("battery_residual")) / divide, 2)
            if self._coordinator._sensors.get("autonomy") is not None:
                attributes["final_autonomy"] = self._coordinator._sensors.get("autonomy")

            duration = get_datetime(attributes["final_time"]) - self._attr_native_value
            attributes["duration"] = strftime("%H:%M:%S", gmtime(duration.total_seconds()))
            
            attributes["recharged_percent"] = round(float(attributes["final_percentage"]) - float(attributes["initial_percentage"]))
            if "initial_energy" in attributes and "final_energy" in attributes:
                recharged_energy = float(attributes["final_energy"]) - float(attributes["initial_energy"])
                attributes["recharged_energy"] = round(recharged_energy, 2)
                attributes["avg_power"] = round(recharged_energy / ((duration.total_seconds() / 60) / 60), 2)
            if "initial_autonomy" in attributes and "final_autonomy" in attributes:
                attributes["recharged_autonomy"] = round(float(attributes["final_autonomy"]) - float(attributes["initial_autonomy"]))

        # Restore units of measurement in attributes
        for attribute in attributes:
            if attribute in unit_of_measurement:
                attributes[attribute] = f"{attributes[attribute]} {unit_of_measurement[attribute]}"

        # Add "in_progress" attribute in ordered_keys otherwise the attribute is removed by the sort 
        # and caused the end of charging detection to fail 
        # Add also new attribute "mileage"
        ordered_keys = [
            "in_progress",
            "mileage",
            "duration",
            "final_time",
            "initial_percentage",
            "final_percentage",
            "recharged_percent",
            "initial_energy",
            "final_energy",
            "recharged_energy",
            "initial_autonomy",
            "final_autonomy",
            "recharged_autonomy",
            "avg_power"
        ]

        self._attr_extra_state_attributes = sort_dict(attributes, ordered_keys)
