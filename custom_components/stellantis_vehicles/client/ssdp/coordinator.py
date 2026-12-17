"""Vehicle coordinator of the client of the Stellantis "2.0" apps (SSDP)."""
import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError

import stellantis_ssdp.remote as remote

from ...base import StellantisVehicleCoordinator
from ...const import DOMAIN, SENSORS_DEFAULT, BINARY_SENSORS_DEFAULT
from ...exceptions import CommunicationError
from ...utils import SENSITIVE_DATA_FILTER, rate_limit

from .const import UPDATE_INTERVAL, COMMAND_ENTITIES, OTHER_ENTITIES

_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)

DEFAULTS = {"sensor": SENSORS_DEFAULT, "binary_sensor": BINARY_SENSORS_DEFAULT}


def _resolves(data: Any, path: list) -> bool:
    """Whether a value map path leads somewhere in the status (lists matched by item fields)."""
    value = data
    for key in path:
        if isinstance(key, dict):
            field, wanted = next(iter(key.items()))
            value = next((item for item in value if isinstance(item, dict) and item.get(field) == wanted), None) if isinstance(value, list) else None
        elif isinstance(key, int):
            value = value[key] if isinstance(value, list) and len(value) > key else None
        else:
            value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            return False
    return True


class SsdpVehicleCoordinator(StellantisVehicleCoordinator):
    default_update_interval = UPDATE_INTERVAL

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # The command object of each command just sent, until its outcome is followed.
        self._sent_commands: dict[str, Any] = {}

    def supports(self, platform: str, key: str) -> bool:
        """ The entities whose section the vehicle reports, plus the commands when they are set up.

        The status has the PSA layout, so the PSA entities are reused: one is
        created when the section holding its value is in the first status
        (the value itself can be missing for a while, e.g. the remaining
        charging time while not charging).
        """
        if (platform, key) in COMMAND_ENTITIES:
            energies = COMMAND_ENTITIES[(platform, key)]
            return energies is None or self.vehicle_type in energies
        if key in OTHER_ENTITIES.get(platform, ()):
            return True
        definition = DEFAULTS.get(platform, {}).get(key)
        if not definition or not definition.get("value_map"):
            return False
        return _resolves(self.data or {}, definition["value_map"][:-1] or definition["value_map"])

    def command_available(self, key: str) -> bool | None:
        if key == "charge_start":
            # Charging can start once the vehicle is plugged and not charging yet.
            electric = next((energy for energy in (self.data or {}).get("energies") or [] if energy.get("type") == "Electric"), {})
            charging = ((electric.get("extension") or {}).get("electric") or {}).get("charging") or {}
            return bool(charging.get("plugged")) and charging.get("status") != "InProgress"
        if key in ("preconditioning_start", "preconditioning_stop"):
            # The vehicle decides: there is no known battery threshold.
            return True
        return None

    def diagnostics(self) -> dict[str, Any]:
        return {key: self._vehicle.get(key) for key in ("brand_code", "family_code", "telemetry_sections")}

    async def after_async_update_data(self, new_data: dict[str, Any]) -> None:
        await super().after_async_update_data(new_data)
        await self._fetch_last_trip(new_data)

    async def _fetch_last_trip(self, new_data: dict[str, Any]) -> None:
        """ Read the last trip at the first update and each time the engine stops. """
        engine = (new_data.get("ignition") or {}).get("type")
        previous = self._sensors.get("engine")
        if self._last_trip is not None and not (engine == "Stop" and previous not in (None, "Stop")):
            return
        try:
            trip = await self._stellantis.get_last_trip(self._vehicle)
        except Exception as err:
            _LOGGER.warning("Failed to fetch last trip data: %s", err)
            return
        if trip:
            self._last_trip = trip

    async def _send_remote_command(self, service: str, message: Any) -> str | None:
        """ Send the command (``message`` is the library's RemoteCommand); its outcome is followed in the background. """
        try:
            action_id = await self._stellantis.send_remote_command(self._vehicle["vin"], message)
        except CommunicationError as err:
            raise HomeAssistantError(
                translation_domain = DOMAIN,
                translation_key = "command_refused",
                translation_placeholders = {"reason": str(err)}
            ) from err
        self._sent_commands[action_id] = message
        return action_id

    def _command_result_waiter(self, action_id: str):
        command = self._sent_commands.pop(action_id, None)
        if command is None:
            return None
        return self._stellantis.wait_remote_command(self._vehicle["vin"], action_id, command)

    async def _command(self, name: str, command) -> None:
        await self.send_command(name, str(command.action), command)

    async def send_doors_command(self, button_name, action):
        await self._command(button_name, remote.lock_doors() if action == "lock" else remote.unlock_doors())

    async def send_horn_command(self, button_name):
        await self._command(button_name, remote.horn())

    async def send_lights_command(self, button_name):
        await self._command(button_name, remote.lights())

    async def send_preconditioning_command(self, button_name, action):
        await self._command(button_name, remote.preconditioning(action == "activate"))

    @rate_limit(6, 1200) # 6 per 20 min, as for the PSA wakeup
    async def send_wakeup_command(self, button_name):
        """ The vehicle sends a fresh status to the cloud. """
        await self._command(button_name, remote.wakeup())

    async def send_charge_command(self, button_name, update_only_time = False, action = "immediate"):
        """ Start charging now: the deferred start time is not set yet. """
        if update_only_time or action != "immediate":
            raise NotImplementedError
        await self._command(button_name, remote.charge_now(True))
