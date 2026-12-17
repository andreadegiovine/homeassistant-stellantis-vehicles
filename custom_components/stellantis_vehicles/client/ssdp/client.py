"""Client of the Stellantis "2.0" apps (SSDP cloud: MyPeugeot 2.0, MyOpel 2.0, Jeep 2.0, ...), built on py-stellantis-ssdp."""
import logging
from typing import Any

import aiohttp
from stellantis_ssdp import (
    BRANDS,
    AuthenticationError,
    Client,
    CommandError,
    CommandTimeoutError,
    RemoteAuthenticationError,
    SSDPError,
    State,
    password_login,
)

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession

from ...client_base import BaseVehiclesClient
from ...const import FIELD_MOBILE_APP, FIELD_REMOTE_COMMANDS
from ...exceptions import CommunicationError
from ...interfaces import VehiclesClient
from ...utils import SENSITIVE_DATA_FILTER, log_call
from .coordinator import SsdpVehicleCoordinator
from .status import normalize_status, normalize_trip, vehicle_type

from .const import (
    MOBILE_APPS,
    FIELD_PIN_CODE,
    FIELD_STATE,
    COMMAND_TIMEOUT,
    COMMAND_POLL_INTERVAL
)

_LOGGER = logging.getLogger(__name__)
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)


def login_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Session of the email and password logins: without a cookie jar, the
    library keeps the cookies of each login itself."""
    return async_create_clientsession(hass, cookie_jar=aiohttp.DummyCookieJar())


class SsdpVehicles(BaseVehiclesClient, VehiclesClient):
    coordinator_class = SsdpVehicleCoordinator

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self._client: Client | None = None
        # Kept out of the configuration, which is logged and exported.
        self._secrets: dict[str, Any] = {}
        self._telemetries: dict[str, dict[str, Any]] = {}

    def save_config(self, data: dict[str, Any]) -> None:
        data = dict(data)
        for key in (CONF_PASSWORD, FIELD_PIN_CODE, FIELD_STATE):
            if key in data:
                self._secrets[key] = data.pop(key)
                if key != FIELD_STATE:
                    self.logger_filter.add_custom_value(self._secrets[key])
        super().save_config(data)

    @property
    def brand(self):
        return BRANDS[MOBILE_APPS[self.get_config(FIELD_MOBILE_APP)]]

    @property
    def state(self) -> State | None:
        """Tokens and soft token, as stored in the entry or renewed since."""
        if self._client is not None:
            return self._client.state
        stored = self._secrets.get(FIELD_STATE)
        return State.from_dict(stored) if stored else None

    def _save_state(self, state: State) -> None:
        """Keep the renewed tokens: the soft token can only be set up again with an SMS."""
        self._secrets[FIELD_STATE] = state.to_dict()
        if self._entry is not None:
            self.update_stored_config(FIELD_STATE, state.to_dict())

    def _get_client(self) -> Client:
        if self._client is None:
            state = self.state
            if state is None:
                raise ConfigEntryAuthFailed("No Stellantis login stored, log in again")
            self._client = Client(
                self.brand,
                state,
                pin=self._secrets.get(FIELD_PIN_CODE) or None,
                session=async_get_clientsession(self._hass),
                on_state_change=self._save_state,
                email=self.get_config(CONF_EMAIL),
                password=self._secrets.get(CONF_PASSWORD),
                login_session=login_session(self._hass),
            )
        return self._client

    async def _call(self, call):
        """ Await a library call, translating its errors.

        Refused credentials start a reauthentication (the library already tried
        to log in again with the password); a refused PIN or any other cloud
        error is a communication error.
        """
        try:
            return await call
        except RemoteAuthenticationError as err:
            raise CommunicationError(f"Remote commands refused: {err}") from err
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SSDPError as err:
            raise CommunicationError(str(err)) from err

    async def async_login(self) -> str:
        """ Log in with the email and password; returns the account id. Raises the library's errors as they are. """
        token = await password_login(self.brand, self.get_config(CONF_EMAIL), self._secrets.get(CONF_PASSWORD), session=login_session(self._hass))
        previous = self.state
        # A new login keeps the soft token: it can only be set up again with an SMS.
        state = State(token=token, remote_token=previous.remote_token if previous else None, soft_token=previous.soft_token if previous else None)
        self._client = None
        self._secrets[FIELD_STATE] = state.to_dict()
        return token.user_id

    async def async_enroll_start(self) -> None:
        """ Send the SMS with the activation code of the remote commands. Raises the library's errors. """
        await self._get_client().enroll_start()

    async def async_enroll_finish(self, sms_code: str) -> None:
        """ Activate the soft token with the SMS code and the PIN. Raises the library's errors. """
        client = self._get_client()
        try:
            await client.enroll_finish(sms_code, self._secrets.get(FIELD_PIN_CODE))
        except Exception:
            # The soft token is activated first: if only the remote command
            # token could not be had after that, the first command asks for it.
            if not client.enrolled:
                raise
        finally:
            self._secrets[FIELD_STATE] = client.state.to_dict()

    @property
    def enrolled(self) -> bool:
        state = self.state
        return bool(state and state.enrolled)

    async def async_start(self) -> None:
        """ Nothing to keep alive: the library renews its tokens itself. """

    async def async_shutdown(self) -> None:
        self._shutting_down = True
        for task in list(self._pending_tasks):
            task.cancel()
        self._pending_tasks.clear()
        await self.close_session()
        if self._entry is not None:
            self.logger_filter.remove_entry_values(self._entry.entry_id)

    @property
    def remote_commands(self) -> bool:
        """ Remote commands need the vehicle PIN and the soft token set up with an SMS. """
        return self.get_config(FIELD_REMOTE_COMMANDS) is not False and bool(self._secrets.get(FIELD_PIN_CODE)) and self.enrolled

    @property
    def commands_available(self) -> bool:
        return self.remote_commands

    def diagnostics(self) -> dict[str, Any]:
        state = self.state
        return {
            "ssdp": {
                "app": self.get_config(FIELD_MOBILE_APP),
                "logged_in": bool(state),
                "remote_commands_set_up": self.enrolled,
                "remote_commands": self.remote_commands,
            },
        }

    @log_call
    async def get_user_vehicles(self, force=False):
        if force:
            self._vehicles = []
        if not self._vehicles:
            client = self._get_client()
            vehicles = []
            for item in await self._call(client.api.list_vehicles()):
                vin = item.get("vin") if isinstance(item, dict) else None
                if not vin:
                    continue
                try:
                    telemetry = await self._call(client.api.get_telemetry(vin))
                except CommunicationError as err:
                    _LOGGER.warning("Could not read the status of a vehicle to tell its engine type: %s", err)
                    telemetry = {}
                self._telemetries[vin] = telemetry
                brand = str(item.get("brandCode") or "")
                vehicles.append({
                    "vin": vin,
                    "vehicle_id": None,
                    "type": vehicle_type(telemetry),
                    "brand": brand.title() if brand else self.get_config(FIELD_MOBILE_APP),
                    "brand_code": item.get("brandCode"),
                    "family_code": item.get("familyCode"),
                    "telemetry_sections": sorted((telemetry.get("vehicle") or {}).keys()),
                })
            vins = {vehicle["vin"] for vehicle in vehicles}
            if self._entry is not None:
                self.logger_filter.set_entry_extra_values(self._entry.entry_id, vins)
            else:
                for vin in vins:
                    self.logger_filter.add_custom_value(vin)
            self._vehicles = vehicles
        return self._vehicles

    @log_call
    async def get_vehicle_status(self, vehicle):
        vin = vehicle["vin"]
        # The telemetry read to list the vehicle serves its first update.
        telemetry = self._telemetries.pop(vin, None)
        if not telemetry:
            telemetry = await self._call(self._get_client().api.get_telemetry(vin))
        return normalize_status(telemetry)

    async def get_last_trip(self, vehicle) -> dict[str, Any] | None:
        """ The newest finished trip, in the format of the PSA trips. """
        page = await self._call(self._get_client().api.get_trips_page(vehicle["vin"]))
        for trip in ((page or {}).get("_embedded") or {}).get("trips") or []:
            if (trip.get("state") or {}).get("done") is False:
                continue
            normalized = normalize_trip(trip)
            if normalized:
                return normalized
        return None

    async def send_remote_command(self, vin: str, command) -> str:
        """ Send a remote command (a library RemoteCommand); returns its remote action id. """
        return await self._call(self._get_client().command(vin, command))

    async def wait_remote_command(self, vin: str, action_id: str, command) -> bool:
        """ True when the vehicle carried the command out, False when it did not answer in time; raises when it refused. """
        client = self._get_client()
        try:
            await client.wait_for_command(vin, action_id, command.action, COMMAND_TIMEOUT, COMMAND_POLL_INTERVAL)
        except CommandTimeoutError:
            return False
        except CommandError as err:
            raise CommunicationError(str(err)) from err
        return True
