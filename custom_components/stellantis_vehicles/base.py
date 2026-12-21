import logging
import re
from datetime import datetime, timedelta, UTC
import json
from copy import deepcopy
from typing import Any

from homeassistant.helpers.update_coordinator import ( CoordinatorEntity, DataUpdateCoordinator, UpdateFailed )
from homeassistant.components.device_tracker import ( SourceType, TrackerEntity )
from homeassistant.components.sensor import RestoreSensor
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.text import TextEntity
from homeassistant.components.time import TimeEntity
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.const import ( STATE_UNAVAILABLE, STATE_UNKNOWN, STATE_ON, STATE_OFF)
from homeassistant.exceptions import ( ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError )
from homeassistant.helpers import issue_registry as ir

from .utils import ( time_from_pt_string, get_datetime, date_from_pt_string, time_from_string, parse_timestamp, log_call, vehicle_removed_issue_id, SENSITIVE_DATA_FILTER )

from .const import (
    DOMAIN,
    CLIENT_SPECIFIC_ENTITIES,
    FIELD_MOBILE_APP,
    VEHICLE_TYPE_ELECTRIC,
    VEHICLE_TYPE_HYBRID,
    UPDATE_INTERVAL,
    TRIP_MIN_DISTANCE,
    EMPTY_STATUS_LIMIT,
    COMMAND_HISTORY_LIMIT,
    COMMAND_STATUS_STILL_IN_PROGRESS,
    PENDING_ACTION_TIMEOUT,
    KWH_CORRECTION
)

_LOGGER = logging.getLogger(__name__)
# Attached once, at import: the coordinator used to addFilter() a fresh
# instance on every init (one per vehicle, on every setup and reload), and
# nothing ever removed the old one, so filters stacked on this logger
# (issue #414, PR #593).
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)

class StellantisVehicleCoordinator(DataUpdateCoordinator):
    # Seconds between two polls of the vehicle, unless the user sets another
    # refresh interval.
    default_update_interval = UPDATE_INTERVAL
    # Whether the last trip is built from the statuses (see _track_trip),
    # for clients whose cloud has no trips service.
    builds_trips = False

    def __init__(self, hass:HomeAssistant, config, vehicle, stellantis, translations, config_entry) -> None:
        super().__init__(hass, _LOGGER, config_entry=config_entry, name = DOMAIN, update_interval=timedelta(seconds=self.default_update_interval))

        self._hass = hass
        self._translations = translations
        self._config = config
        self._vehicle = vehicle
        self._stellantis = stellantis
        self._sensors = {}
        self._commands_history = {}
        self._disabled_commands = []
        # Trip in progress (see _track_trip): where and when it started, top speed so far.
        self._trip: dict[str, Any] | None = None
        # action_id of the command currently blocking further remote
        # commands, or None while none is blocking. Set as soon as that
        # command is sent and cleared once it reaches a final status.
        self._pending_action_id: str | None = None
        self._last_trip = None
#        self._total_trip = None
        self._phase_offset = 0
        self._empty_status_count = 0
        self._vehicle_removed = False
        # Remote services the vehicle's subscription covers; None until
        # async_lookup_supported_features has succeeded (if the client has one).
        self._supported_features: dict[str, dict[str, Any]] | None = None

    @property
    def supported_features(self) -> dict[str, dict[str, Any]] | None:
        """ Remote services the vehicle's subscription covers.

        None means unknown (lookup pending or failed), {} means no services; a
        caller gating on this must treat None as "allowed".
        """
        return self._supported_features

    async def async_lookup_supported_features(self) -> None:
        """ Look up the remote services the vehicle supports. Nothing to look up by default. """

    def diagnostics(self) -> dict[str, Any]:
        """ Client-specific runtime state for the diagnostics download. """
        return {}

    def supports(self, platform: str, key: str) -> bool:
        """ Whether the client can serve the entity ``key`` of a platform. """
        return key not in CLIENT_SPECIFIC_ENTITIES.get(platform, ())

    # Whether the vehicle holds its own charge limit. If not, the limit is
    # enforced by this integration, which stops the charge at the value of
    # the charge limit number.
    has_vehicle_charge_limit = False

    @property
    def vehicle_charge_limit(self) -> int | None:
        """ Charge limit (%) held by the vehicle (see has_vehicle_charge_limit), None if unknown. """
        return None

    async def send_charge_limit_value_command(self, name: str, value: int) -> None:
        """ Set the charge limit held by the vehicle (see vehicle_charge_limit). """
        raise NotImplementedError

    @log_call
    async def _async_update_data(self) -> dict[str, Any] | None:
        """ Update vehicle data from the cloud client. """
        _LOGGER.debug("Coordinator config: %s", self._config)
        self._apply_refresh_interval_override()

        new_data = await self._fetch_new_data()
        if not new_data:
            return await self._handle_empty_status()

        self._empty_status_count = 0
        self._clear_vehicle_removed()
        self._on_status_received(new_data)

        if self._is_stale(new_data):
            return self.data

        self._prepare_new_data(new_data)

        await self.after_async_update_data(new_data)
        return new_data

    def _apply_refresh_interval_override(self) -> None:
        """ Consume the startup stagger and apply a user-configured refresh interval, if any. """
        if self._phase_offset:
            # The one-time startup stagger has been consumed, go back to the
            # normal cadence (a number_refresh_interval override, if any, is
            # re-applied just below).
            self._phase_offset = 0
            self.update_interval = timedelta(seconds=self.default_update_interval)

        refresh_interval = self._sensors.get("number_refresh_interval")
        if refresh_interval and refresh_interval > 0 and refresh_interval != self.update_interval.total_seconds():
            self.update_interval = timedelta(seconds=refresh_interval)

    def _on_status_received(self, new_data:dict[str, Any]) -> None:
        """ Hook: a non-empty status arrived (called before the staleness check). """

    def _prepare_new_data(self, new_data:dict[str, Any]) -> None:
        """ Hook: adjust a fresh status in place before it reaches the entities. """

    async def _fetch_vehicle_data(self) -> dict[str, Any] | None:
        """ Fetch the vehicle status from the client; clients may add more data to it. """
        return await self._stellantis.get_vehicle_status(self._vehicle)

    async def _send_remote_command(self, service: str, message: dict[str, Any]) -> str | None:
        """ Hand a command to the client; returns its action id, or None if it was not sent. """
        raise NotImplementedError

    async def _fetch_new_data(self) -> dict[str, Any] | None:
        """ Fetch the vehicle data, translating API errors. """
        try:
            return await self._fetch_vehicle_data()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            _LOGGER.debug("Error communicating with Stellantis API: %s", err)
            raise UpdateFailed(
                "Error communicating with Stellantis API, enable debug logging for details"
            ) from err

    async def _handle_empty_status(self) -> dict[str, Any] | None:
        """ Handle an empty status response: tolerate a short gap, fail on a sustained outage. """
        # Keep the last known data instead of blanking every entity on a
        # single empty response (404 / empty body).
        self._empty_status_count += 1
        _LOGGER.debug(
            "Empty vehicle status response (%s in a row), keeping last known data",
            self._empty_status_count,
        )

        if self._empty_status_count < EMPTY_STATUS_LIMIT:
            # Short gap: keep the last known data. ``self.data`` is still None
            # if this is the very first refresh, so fall back to an empty
            # dict - coordinator.data must never be None once entities exist,
            # several of them subscript it directly.
            return self.data or {}

        if self._empty_status_count % EMPTY_STATUS_LIMIT == 0 and not self._vehicle_removed:
            # Periodically check whether the vehicle was unpaired.
            await self._reconcile_vehicle()

        # Sustained outage: surface it so entities go unavailable.
        raise UpdateFailed("Empty vehicle status response")

    def _is_stale(self, new_data:dict[str, Any]) -> bool:
        """ Whether new_data's updatedAt is not newer than the currently held data. """
        if "updatedAt" not in new_data or not self.data or "updatedAt" not in self.data:
            return False
        current_dt = parse_timestamp(self.data["updatedAt"])
        new_dt = parse_timestamp(new_data["updatedAt"])
        if current_dt is None or new_dt is None:
            _LOGGER.debug("Invalid updatedAt values, proceeding with update without timestamp comparison")
            return False
        if new_dt <= current_dt:
            _LOGGER.debug("API did not return updated vehicle data, skipping sensor update")
            return True
        return False

    def stagger_first_poll(self, offset_seconds):
        """ Push this vehicle's next poll back once so several vehicles do not all
        poll at the same instant after a restart. """
        offset_seconds = int(offset_seconds)
        if offset_seconds <= 0:
            return
        self._phase_offset = offset_seconds
        self.update_interval = timedelta(seconds=self.default_update_interval + offset_seconds)

    async def _reconcile_vehicle(self) -> None:
        """ Re-fetch the account vehicle list to check whether this vehicle was unpaired.

        Sets ``self._vehicle_removed`` and raises a repair issue only when the
        vehicle is confirmed gone from the account.
        """
        vin = self._vehicle["vin"]
        try:
            live = await self._stellantis.get_user_vehicles(force=True)
        except Exception as err:
            _LOGGER.debug("Could not refresh the vehicle list for %s: %s", vin, err)
            return
        live_vins = {vehicle.get("vin") for vehicle in live}
        if not live_vins or vin in live_vins:
            # List unavailable or the vehicle is still there: keep polling.
            return
        self._vehicle_removed = True
        _LOGGER.warning("Vehicle %s is no longer linked to this Stellantis account", vin)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            vehicle_removed_issue_id(vin),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="vehicle_removed",
            translation_placeholders={"vin": vin},
        )

    def _clear_vehicle_removed(self) -> None:
        """ Vehicle answered again: drop the repair issue and log the recovery once.

        The issue is persistent, so it can outlive the in-memory flag across a reload or restart.
        """
        ir.async_delete_issue(self._hass, DOMAIN, vehicle_removed_issue_id(self._vehicle["vin"]))
        if self._vehicle_removed:
            self._vehicle_removed = False
            _LOGGER.info("Vehicle %s is reachable again", self._vehicle["vin"])

    def get_translation(self, path, default = None):
        """ Get translation from path. """
        return self._translations.get(path, default)

    @property
    def vehicle_type(self):
        """ Vehicle type. """
        return self._vehicle["type"]

    @property
    def command_history(self):
        """ Commands history. """
        if not self._commands_history:
            return {}
        history_items = []
        for action_id in self._commands_history:
            action_name = self._commands_history[action_id]["name"]
            action_updates = self._commands_history[action_id]["updates"]
            for update in action_updates:
                status = update["info"]
                translation_path = f"component.stellantis_vehicles.entity.sensor.command_status.state.{status}"
                status = self.get_translation(translation_path, status)
                history_items.append((update["date"], f"{action_name}: {status}"))
        history_items.sort(key=lambda x: x[0], reverse=True)
        return {
            item[0].strftime("%d/%m/%y %H:%M:%S:%f")[:-4]: item[1]
            for item in history_items
        }

    @property
    def pending_action(self) -> bool:
        """ Pending action. """
        if self._pending_action_id is None:
            return False
        pending_command = self._commands_history.get(self._pending_action_id)
        if not pending_command:
            return False
        last_activity_at = pending_command["updates"][-1]["date"] if pending_command["updates"] else pending_command["sent_at"]
        return (get_datetime() - last_activity_at).total_seconds() < PENDING_ACTION_TIMEOUT

    def _prune_command_history(self):
        """ Drop the oldest command-history entries beyond COMMAND_HISTORY_LIMIT.

        Every sent command adds an entry that would otherwise never be
        removed, growing this dict (and the linear sort in command_history)
        for as long as the coordinator lives.
        """
        excess = len(self._commands_history) - COMMAND_HISTORY_LIMIT
        for _ in range(max(0, excess)):
            oldest_id = next(iter(self._commands_history))
            del self._commands_history[oldest_id]

    async def update_command_history(self, action_id: str, update: str | None = None) -> None:
        """ Update command history. """
        if action_id not in self._commands_history:
            return
        if update:
            self._commands_history[action_id]["updates"].append({"info": update, "date": get_datetime()})
            if update == "not_compatible":
                disabled_name = self._commands_history[action_id]["name"]
                if disabled_name not in self._disabled_commands:
                    self._disabled_commands.append(disabled_name)
            if update not in COMMAND_STATUS_STILL_IN_PROGRESS and self._pending_action_id == action_id:
                self._pending_action_id = None
        self.async_update_listeners()

    def update_command_history_rate_limit(self, name):
        current_datetime = get_datetime()
        self._commands_history.update({current_datetime.time(): {"name": name, "updates": [{"info": "rate_limit", "date": current_datetime}]}})
        self._prune_command_history()
        self.async_update_listeners()

    async def send_command(self, name: str, service: str, message: dict[str, Any]) -> None:
        """ Send a command to the vehicle. """
        if self.pending_action:
            pending_name = self._commands_history[self._pending_action_id]["name"]
            raise ServiceValidationError(
                translation_domain = DOMAIN,
                translation_key = "command_already_pending",
                translation_placeholders = {"name": name, "pending_name": pending_name}
            )
        try:
            action_id = await self._send_remote_command(service, message)
        except ConfigEntryAuthFailed as e:
            _LOGGER.warning("Authentication failed while sending command '%s' to vehicle '%s': %s", name, self._vehicle['vin'], str(e))
            self.config_entry.async_start_reauth(self.hass)
            action_id = None
        except Exception as e:
            _LOGGER.error("Failed to send command %s: %s", name, str(e))
            raise
        if action_id is None:
            _LOGGER.error("Failed to send command %s: it was not sent to the vehicle", name)
            raise HomeAssistantError(
                translation_domain = DOMAIN,
                translation_key = "command_not_sent",
                translation_placeholders = {"name": name}
            )
        # service/message are kept so a 400 "invalid token" response for
        # this action_id can be retried with its own payload instead of
        # whatever command was sent last account-wide (see _on_mqtt_message).
        # sent_at is the fallback pending_action uses before any update
        # has arrived yet (see pending_action).
        self._commands_history.update({action_id: {"name": name, "updates": [], "service": service, "message": message, "retried": False, "sent_at": get_datetime()}})
        self._prune_command_history()
        self._pending_action_id = action_id
        self.async_update_listeners()
        # Followed only now that the command is in the history its outcome is recorded in.
        waiter = self._command_result_waiter(action_id)
        if waiter is not None:
            self.config_entry.async_create_background_task(self.hass, self._follow_remote_command(action_id, waiter), f"{DOMAIN} remote command result")

    def _command_result_waiter(self, action_id: str):
        """ Awaitable telling whether the vehicle carried a sent command out, for clients that poll for it; None otherwise. """
        return None

    def _command_not_applied(self, action_id: str) -> None:
        """ Hook: the vehicle did not carry a sent command out (or did not confirm it in time). """

    async def send_abrp_data(self, new_data: dict[str, Any]) -> None:
        """ Send vehicle data to ABRP. """
        last_position = new_data.get("lastPosition")
        if not isinstance(last_position, dict):
            last_position = {}
        coordinates = last_position.get("geometry", {}).get("coordinates") or []
        heading = last_position.get("properties", {}).get("heading")

        tlm = {
            "utc": int(get_datetime().astimezone(UTC).timestamp()),
            "soc": None,
            "power": None,
            "speed": None,
            "lat": None,
            "lon": None,
            "is_charging": False,
            "is_dcfc": False,
            "is_parked": False
        }

        if self._sensors.get("battery") is not None:
            tlm["soc"] = self._sensors.get("battery")
        if self._sensors.get("speed") is not None:
            tlm["speed"] = self._sensors.get("speed")
        if len(coordinates) >= 2:
            tlm["lat"] = float(coordinates[1])
            tlm["lon"] = float(coordinates[0])
        if self._sensors.get("battery_charging") is not None:
            tlm["is_charging"] = self._sensors.get("battery_charging") == "InProgress"
        if self._sensors.get("battery_charging_type") is not None:
            tlm["is_dcfc"] = tlm["is_charging"] and self._sensors.get("battery_charging_type") == "Quick"
        if self._sensors.get("engine") is not None:
            tlm["is_parked"] = self._sensors.get("engine") == "Stop"
        if self._sensors.get("battery_health_resistance") is not None:
            tlm["soh"] = float(self._sensors.get("battery_health_resistance"))
        if self._sensors.get("battery_health_capacity") is not None:
            tlm["soh"] = float(self._sensors.get("battery_health_capacity"))
        if heading is not None:
            tlm["heading"] = float(heading)
        if len(coordinates) == 3:
            tlm["elevation"] = float(coordinates[2])
        if self._sensors.get("temperature") is not None:
            tlm["ext_temp"] = self._sensors.get("temperature")
        if self._sensors.get("mileage") is not None:
            tlm["odometer"] = self._sensors.get("mileage")
        if self._sensors.get("autonomy") is not None:
            tlm["est_battery_range"] = self._sensors.get("autonomy")

        params = {"tlm": json.dumps(tlm), "token": self._sensors.get("text_abrp_token")}
        await self._stellantis.send_abrp_data(params)


    async def after_async_update_data(self, new_data: dict[str, Any]) -> None:
        """ Apply changes and do actions after vehicle data update.

        ``new_data`` is passed explicitly (here and in the methods called from
        here) because ``self.data`` is not updated by the framework until this
        whole update cycle returns. ``self._sensors``, kept up to date
        independently by the entities, is read the normal way via ``self``.
        """
        if self.builds_trips:
            self._track_trip(new_data)
        if self.vehicle_type in [VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID]:
            await self._sync_abrp_if_enabled(new_data)

    def command_available(self, key: str) -> bool | None:
        """ Whether the command entity ``key`` can be used now; None leaves it to the entity's own rules. """
        return None

    async def _follow_remote_command(self, action_id: str, wait) -> bool:
        """ Record in the command history whether the vehicle carried a sent command out.

        ``wait`` is awaited for the outcome: True done, False not confirmed in
        time. A status refresh follows a command carried out. Returns whether it was.
        """
        try:
            update = "0" if await wait else "300"
        except Exception as err:
            _LOGGER.warning("Could not read the result of a remote command for vehicle %s: %s", self._vehicle["vin"], err)
            update = "failed"
        await self.update_command_history(action_id, update)
        if update == "0":
            await self.async_request_refresh()
        else:
            self._command_not_applied(action_id)
        return update == "0"

    def _track_trip(self, data: dict[str, Any]) -> None:
        """ Build the last trip from the statuses, for clients without a trips service.

        A trip runs from the first status showing the vehicle ready or moving
        to the first one showing it stopped; it is as precise as the polling,
        and one in progress is lost if Home Assistant restarts.
        """
        kinetic = data.get("kinetic") or {}
        driving = bool(kinetic.get("moving")) or (data.get("ignition") or {}).get("type") == "StartUp"
        mileage = (data.get("odometer") or {}).get("mileage")
        electric = next((energy for energy in data.get("energies") or [] if energy.get("type") == "Electric"), {})
        residual = (((electric.get("extension") or {}).get("electric") or {}).get("battery") or {}).get("load", {}).get("residual")
        moment = parse_timestamp(data.get("updatedAt")) or get_datetime()

        if driving and self._trip is None:
            if mileage is not None:
                self._trip = {"start": moment, "mileage": mileage, "residual": residual, "max_speed": 0.0}
        if self._trip is None:
            return
        self._trip["max_speed"] = max(self._trip["max_speed"], kinetic.get("speed") or 0.0)
        if driving:
            return

        trip, self._trip = self._trip, None
        duration = (moment - trip["start"]).total_seconds()
        if mileage is None or mileage - trip["mileage"] < TRIP_MIN_DISTANCE or duration <= 0:
            return
        distance = round(mileage - trip["mileage"], 1)
        last_trip = {
            "id": trip["start"].isoformat(),
            "distance": distance,
            "duration": duration,
            "startMileage": trip["mileage"],
            # Average in m/s and top speed in km/h, as the PSA trips report them.
            "kinetic": {"avgSpeed": distance * 1000 / duration, "maxSpeed": trip["max_speed"]},
        }
        if trip["residual"] is not None and residual is not None and trip["residual"] > residual:
            consumption = trip["residual"] - residual
            last_trip["energyConsumptions"] = [{"type": "Electric", "consumption": consumption, "avgConsumption": consumption / distance * 100}]
        self._last_trip = last_trip

    async def _sync_abrp_if_enabled(self, new_data: dict[str, Any]) -> None:
        """ Push the current status to ABRP if sync is enabled with a valid token. """
        if not self._sensors.get("switch_abrp_sync"):
            return
        token = self._sensors.get("text_abrp_token")
        if not token or len(token) != 36:
            return
        await self.send_abrp_data(new_data)

class StellantisBaseEntity(CoordinatorEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator)

        self._coordinator: StellantisVehicleCoordinator = coordinator
        self._hass = self._coordinator._hass
        self._config = self._coordinator._config
        self._vehicle = self._coordinator._vehicle
        self._stellantis = self._coordinator._stellantis
        self._data = {}

        self._key = description.key

        key_formatted = re.sub(r'(?<!^)(?=[A-Z])', '_', self._key).lower()

        self.entity_description     = description
        self._attr_translation_key  = description.translation_key
        self._attr_has_entity_name  = True
        self._attr_unique_id        = self._vehicle["vin"] + "_" + key_formatted
        self._attr_extra_state_attributes = {}
        self._attr_suggested_unit_of_measurement = None
        self._attr_available = True

        if hasattr(description, "unit_of_measurement"):
            self._attr_native_unit_of_measurement = description.unit_of_measurement

        if hasattr(description, "device_class"):
            self._attr_device_class = description.device_class

        if hasattr(description, "state_class"):
            self._attr_state_class = description.state_class

        if hasattr(description, "entity_category"):
            self._attr_entity_category = description.entity_category

    @property
    def device_info(self):
        """ Core device info. """
        return {
            "identifiers": {
                (DOMAIN, self._vehicle["vin"], self._vehicle["type"])
            },
            "name": self._vehicle["vin"],
            "model": self._coordinator.get_translation(f"component.stellantis_vehicles.entity.sensor.type.state.{self._vehicle["type"].lower()}", self._vehicle["type"]) + " - " + self._vehicle["vin"],
            "manufacturer": self._vehicle.get("brand") or self._config[FIELD_MOBILE_APP]
        }

    def value_was_updated(self):
        """ Check if value was changed. """
        current_value = self._coordinator._sensors.get(self._key)
        self.get_value(self._value_map)
        new_value = self._coordinator._sensors.get(self._key)
        return current_value != new_value

    def get_updated_at_from_map(self, updated_at_map):
        """ Get data updated_at from map. """
        return self.get_value_from_map(updated_at_map)

    def get_value_from_map(self, value_map):
        """ Get data value from map. """
        vehicle_data = self._coordinator.data
        value = None
        for key in value_map:
            if value is None: # first key in the map
                if key in vehicle_data:
                    value = vehicle_data[key]
            else: # following keys in the map (value has been set with result of previous key)
                if isinstance(key, dict):
                    if isinstance(value, list): # key is a dict and value a list
                        # Use dictionnary in map as key_field, key_value to look for in value list
                        key_field, key_value = next(iter(key.items()))
                        # Select value in list with key_field matching to key_value
                        value = next((item for item in value if item.get(key_field) == key_value), None)
                    else: # set value to None if key is dictionnary and value not a list
                        value = None
                elif isinstance(key, int) or key in value:
                    value = value[key]
                else: # value not an array and key not found in value
                    value = None
            if value is None: # Stop iteration immediately if None value encountered at this stage
                break

        return value

    def get_value(self, value_map):
        """ Get entity value and convert to HASS style. """
        key = self._key
        if hasattr(self, '_sensor_key'):
            key = self._sensor_key

        value = self.get_value_from_map(value_map)

        if key == "mileage":
            if (not value or float(value) == 0) and self._coordinator._sensors.get('mileage') and float(self._coordinator._sensors.get('mileage')) > 0:
                value = self._coordinator._sensors.get('mileage')

        if value is not None or key not in self._coordinator._sensors:
            self._coordinator._sensors[key] = value

        if value is None:
            return None

        if key == "fuel_consumption_total":
            value = float(value)/100

        if key in ["time_battery_charging_start", "battery_charging_end"]:
            if key == "time_battery_charging_start":
                value = time_from_pt_string(value)
                self._coordinator._sensors[key] = value
            if key == "battery_charging_end":
                new_updated_at = get_datetime()
                value = date_from_pt_string(value, new_updated_at)
                charge_limit_on = self._coordinator._sensors.get("switch_battery_charging_limit", False)
                charge_limit = self._coordinator._sensors.get("number_battery_charging_limit")
                current_battery = self._coordinator._sensors.get("battery")
                if charge_limit_on and charge_limit and int(float(current_battery)) < 100:
                    now_timestamp = datetime.timestamp(new_updated_at)
                    value_timestamp = datetime.timestamp(value)
                    diff = value_timestamp - now_timestamp
                    limit_diff = (diff / (100 - int(float(current_battery)))) * (int(charge_limit) - int(float(current_battery)))
                    value = get_datetime(datetime.fromtimestamp((now_timestamp + limit_diff)))

        if key in ["battery_capacity", "battery_residual"]:
            if int(value) < 1:
                value = None
            else:
                value = float(value) / 1000

            # https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/issues/272
            correction_on = self._coordinator._sensors.get("switch_battery_values_correction", False)
            if value and correction_on:
                value = value * KWH_CORRECTION

        if key in ["coolant_temperature", "oil_temperature", "air_temperature"]:
            value = float(value)

            # Convert to Celsius if reported in Fahrenheit
            country = self._coordinator._config.get("country_code", "").upper()
            fahrenheit_countries = {"US", "BS", "BZ", "KY", "PW", "FM", "MH", "GU", "MP", "AS", "VI", "LR", "MM", "GB"}  # Adjust this list if needed

            if country in fahrenheit_countries:
                value = (value - 32) * 5.0 / 9.0

        if key == 'battery':
            value = int(value)
            # Read the autonomy from the current payload rather than from the
            # retained sensor cache: the cache keeps the previous value when the
            # field is absent (sleeping car), so a stale 0 would zero a fresh
            # battery level and freeze the sensor. Also skip the guard when a
            # charge just finished, as the API can report 100% with autonomy 0
            # until the vehicle wakes up.
            autonomy = self.get_value_from_map(["energies", {"type": "Electric"}, "autonomy"])
            charging_status = self.get_value_from_map(["energies", {"type": "Electric"}, "extension", "electric", "charging", "status"])
            if value > 90 and autonomy is not None and autonomy == 0 and charging_status != "Finished":
                # https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/pull/476
                value = 0

        if isinstance(value, str):
            value = value.lower()

        return value

    @property
    def available_command(self):
        """ Base availability property for remote commands. """
        commands_available = bool(self._stellantis and self._stellantis.commands_available)
        command_is_enabled = self.name not in self._coordinator._disabled_commands
        return commands_available and command_is_enabled

    @callback
    def _handle_coordinator_update(self):
        """ Coordinator handler. """
        self.coordinator_update()
        self.async_write_ha_state()

    def coordinator_update(self):
        """ Actions on coordinator update. """
        raise NotImplementedError


class StellantisBaseDevice(StellantisBaseEntity, TrackerEntity):
    @property
    def entity_picture(self):
        """ Entity picture. """
        if "picture" in self._coordinator._vehicle:
            return str(self._coordinator._vehicle["picture"])
        return None

    @property
    def force_update(self):
        """ Force update. """
        return False

    @property
    def _last_position(self):
        """ Last known position feature. """
        last_position = self._coordinator.data.get("lastPosition")
        return last_position if isinstance(last_position, dict) else {}

    @property
    def _coordinates(self):
        """ GPS coordinates [lon, lat, alt] of the last known position. """
        geometry = self._last_position.get("geometry") or {}
        coordinates = geometry.get("coordinates")
        return coordinates if isinstance(coordinates, list) else []

    @property
    def _position_properties(self):
        """ Properties of the last known position. """
        properties = self._last_position.get("properties")
        return properties if isinstance(properties, dict) else {}

    @property
    def latitude(self):
        """ Latitude. """
        return float(self._coordinates[1]) if len(self._coordinates) >= 2 else None

    @property
    def longitude(self):
        """ Longitude. """
        return float(self._coordinates[0]) if len(self._coordinates) >= 2 else None

    @property
    def location_accuracy(self):
        """ Location accuracy. """
        return 10 if len(self._coordinates) >= 2 else None

    @property
    def source_type(self):
        """ Source type. """
        return SourceType.GPS

    @property
    def extra_state_attributes(self):
        """ Extra state attributes. """
        attributes = dict(self._attr_extra_state_attributes)
        coordinates = self._coordinates
        properties = self._position_properties
        attributes["altitude"] = float(coordinates[2]) if len(coordinates) == 3 else None
        attributes["fix_status"] = properties.get("fixStatus")
        attributes["signal_quality"] = properties.get("signalQuality")
        attributes["position_updated_at"] = properties.get("createdAt")
        return attributes

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisRestoreSensor(StellantisBaseEntity, RestoreSensor):
    async def async_added_to_hass(self):
        """Restore entity data on system restart."""
        await super().async_added_to_hass()

        # Preferred path: restore native sensor data (avoids unit conversion issues)
        sensor_data = await self.async_get_last_sensor_data()
        restored_state = None
        value = None

        if sensor_data is not None and sensor_data.native_value is not None:
            value = sensor_data.native_value
            # If a native unit was stored, ensure our entity reflects it
            if getattr(sensor_data, "native_unit_of_measurement", None):
                self._attr_native_unit_of_measurement = sensor_data.native_unit_of_measurement
        else:
            # Fallback for older stored states (or first run)
            restored_state = await self.async_get_last_state()
            if restored_state and restored_state.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
                value = restored_state.state
                if self._key == "battery_charging_end":
                    value = datetime.fromisoformat(value)

        if value is not None:
            self._attr_native_value = value
            self._coordinator._sensors[self._key] = value

        if self._key not in ["command_status"]: # TODO: remove this check on future release, need to remove dummy attributes
            # Restore attributes from the last state record (if present)
            if restored_state is None:
                restored_state = await self.async_get_last_state()
            if restored_state:
                for key, attr_val in restored_state.attributes.items():
                    # TODO: remove this check on future release, need to rename the attribute
                    if key in ["updated_at", "Updated at", "Aggiornato al"]:
                        key = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
                    self._attr_extra_state_attributes[key] = attr_val

        self.coordinator_update()

    def coordinator_update(self):
        """Coordinator update."""
        return True


class StellantisBaseSensor(StellantisRestoreSensor):
    def __init__(self, coordinator, description, value_map=None, updated_at_map=None, available=None) -> None:
        super().__init__(coordinator, description)

        if value_map is None:
            value_map = []
        if updated_at_map is None:
            updated_at_map = []

        self._value_map = deepcopy(value_map)
        self._updated_at_map = deepcopy(updated_at_map)

        self._available = available

    @property
    def available(self):
        """ Base availability rules. """
        result = True
        if not self._available:
            return result
        for rule in self._available:
            if not result:
                break
            for key in rule:
                if not result:
                    break
                if result and key in self._coordinator._sensors:
                    if isinstance(rule[key], list):
                        result = self._coordinator._sensors.get(key) in rule[key]
                    else:
                        result = rule[key] == self._coordinator._sensors.get(key)
        return result

    def coordinator_update(self):
        """ Coordinator update. """
        previous_raw = self._coordinator._sensors.get(self._key)
        new_value = self.get_value(self._value_map)
        raw_changed = previous_raw != self._coordinator._sensors.get(self._key)
        # Re-evaluate transformed values (e.g. battery recovering once autonomy
        # becomes non-zero, or capacity/residual after toggling correction) even
        # when the raw cached value did not change. Skip battery_charging_end
        # because its value is computed relative to current wall-clock time.
        if raw_changed or (self._key != "battery_charging_end" and new_value is not None and new_value != self._attr_native_value):
            label = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
            self._attr_extra_state_attributes[label] = self.get_updated_at_from_map(self._updated_at_map)
            self._attr_native_value = new_value


class StellantisBaseBinarySensor(StellantisBaseEntity, BinarySensorEntity):
    def __init__(self, coordinator, description, value_map=None, updated_at_map=None, on_value=None) -> None:
        super().__init__(coordinator, description)

        if value_map is None:
            value_map = []
        if updated_at_map is None:
            updated_at_map = []

        self._value_map = deepcopy(value_map)
        self._updated_at_map = deepcopy(updated_at_map)

        self._on_value = on_value

        self._attr_device_class = description.device_class

        self.coordinator_update()

    def coordinator_update(self):
        """ Coordinator update. """
        changed = self.value_was_updated()
        # PSA preconditioning can be updated by MQTT while its REST section
        # still carries an older createdAt. Refresh the effective status source
        # time even when a subsequent REST observation has the same value.
        climate_status = self._updated_at_map == ["preconditioning", "airConditioning", "createdAt"]
        if changed or (climate_status and self.get_value_from_map(self._value_map) is not None):
            label = self._coordinator.get_translation("component.stellantis_vehicles.entity.sensor.mileage.state_attributes.last_updated.name", "last_updated")
            updated_at = self.get_updated_at_from_map(self._updated_at_map)
            if climate_status:
                updated_at = self.get_updated_at_from_map(
                    [*self._updated_at_map[:-1], "_mqtt_status_updated_at"]
                ) or updated_at
            self._attr_extra_state_attributes[label] = updated_at
            value = self.get_value(self._value_map)
            if value is None:
                return
            elif isinstance(value, list):
                self._attr_is_on = self._on_value in value
            else:
                self._attr_is_on = str(value).lower() == str(self._on_value).lower()


class StellantisBaseButton(StellantisBaseEntity, ButtonEntity):
    @property
    def available(self):
        """ Available. """
        return self.available_command

    async def async_press(self):
        """ Button press. """
        raise NotImplementedError

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisBaseActionButton(StellantisBaseButton):
    def __init__(self, coordinator, description, action) -> None:
        super().__init__(coordinator, description)
        self._action = action


class StellantisRestoreEntity(StellantisBaseEntity, RestoreEntity):
    async def async_added_to_hass(self):
        """ Restore entity data to HASS style on system restart. """
        await super().async_added_to_hass()
        restored_data = await self.async_get_last_state()
        if restored_data and restored_data.state not in [STATE_UNAVAILABLE, STATE_UNKNOWN]:
            value = restored_data.state
            if restored_data.state == STATE_ON:
                value = True
            elif restored_data.state == STATE_OFF:
                value = False
            elif self._sensor_key.startswith("number_"):
                value = float(value)
            elif self._sensor_key.startswith("time_"):
                value = time_from_string(value)
            self._coordinator._sensors[self._sensor_key] = value
        self.coordinator_update()

    def coordinator_update(self):
        """ Coordinator update. """
        return True


class StellantisBaseNumber(StellantisRestoreEntity, NumberEntity):
    def __init__(self, coordinator, description, default_value = None) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"number_{self._key}"
        self._default_value = None
        if default_value:
            self._default_value = float(default_value)

    @property
    def native_value(self):
        """ Native value. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = float(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return self._default_value

    async def async_set_native_value(self, value:float) -> None:
        """ Set native value. """
        self._attr_native_value = value
        self._coordinator._sensors[self._sensor_key] = float(value)
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, float(value))
        await self._coordinator.async_request_refresh()


class StellantisBaseSwitch(StellantisRestoreEntity, SwitchEntity):
    def __init__(self, coordinator, description, default_on = False) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"switch_{self._key}"
        # State used while nothing has been stored for this vehicle yet.
        self._default_on = default_on

    @property
    def is_on(self):
        """ Is on. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = bool(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        # Exposed to the sensors, so they apply the same default.
        self._coordinator._sensors[self._sensor_key] = self._default_on
        return self._default_on

    async def async_turn_on(self, **kwargs:Any) -> None:
        """ Turn on. """
        self._attr_is_on = True
        self._coordinator._sensors[self._sensor_key] = True
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, True)
        await self._coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs:Any) -> None:
        """ Turn off. """
        self._attr_is_on = False
        self._coordinator._sensors[self._sensor_key] = False
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, False)
        await self._coordinator.async_request_refresh()


class StellantisBaseText(StellantisRestoreEntity, TextEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"text_{self._key}"

    @property
    def native_value(self):
        """ Native value. """
        vin = self._coordinator._vehicle['vin']
        value = self._stellantis.get_vehicle_stored_config(vin, self._sensor_key)
        if value is not None:
            self._coordinator._sensors[self._sensor_key] = str(value)
            return value
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return ""

    async def async_set_value(self, value:str) -> None:
        """ Set value. """
        self._attr_native_value = value
        self._coordinator._sensors[self._sensor_key] = str(value)
        vin = self._coordinator._vehicle['vin']
        self._stellantis.update_vehicle_stored_config(vin, self._sensor_key, str(value))
        await self._coordinator.async_request_refresh()


class StellantisBaseTime(StellantisRestoreEntity, TimeEntity):
    def __init__(self, coordinator, description) -> None:
        super().__init__(coordinator, description)
        self._sensor_key = f"time_{self._key}"

    @property
    def native_value(self):
        """ Native value. """
        if self._sensor_key in self._coordinator._sensors:
            return self._coordinator._sensors.get(self._sensor_key)
        return None
