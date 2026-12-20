import logging
import aiohttp
import base64
import os
from copy import deepcopy
import paho.mqtt.client as mqtt
import json
from uuid import uuid4
from urllib.parse import quote
import asyncio
from datetime import ( datetime, timedelta, UTC )
import socket
import random
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import ( CONF_EMAIL, CONF_PASSWORD )
from homeassistant.core import ( HomeAssistant, HassJob)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util.ssl import client_context
# If the Stellantis MQTT broker ever presents a certificate that fails
# validation, import client_context_no_verify here as well and use it in
# connect_mqtt() (see the commented line there).
# from homeassistant.util.ssl import client_context, client_context_no_verify

from .coordinator import PsaVehicleCoordinator
from ...interfaces import VehiclesClient
from ...client_base import BaseVehiclesClient
from .otp.otp import Otp, save_otp, load_otp, ConfigException
from ...utils import ( format_utc_z, get_datetime, rate_limit, SENSITIVE_DATA_FILTER, log_call, resolve_mqtt_resp_data_error )
from ...exceptions import ( CommunicationError, RateLimitException )
from .mqtt_event import parse_mqtt_event

from ...const import (
    DOMAIN,
    FIELD_MOBILE_APP,
    FIELD_COUNTRY_CODE,
    FIELD_MQTT_LIVE_UPDATES,
    FIELD_OAUTH_CODE_URL,
    FIELD_AUTO_LOGIN,
    COMMAND_STATUS_SUCCESS,
    ABRP_URL,
    ABRP_API_KEY
)

from .const import (
    MOBILE_APPS,
    OAUTH_AUTHORIZE_URL,
    OAUTH_TOKEN_URL,
    OAUTH_CODE_URL,
    OAUTH_AUTHORIZE_QUERY_PARAMS,
    OAUTH_GET_TOKEN_QUERY_PARAMS,
    OAUTH_REFRESH_TOKEN_QUERY_PARAMS,
    OAUTH_TOKEN_HEADERS,
    CAR_API_VEHICLES_URL,
    CLIENT_ID_QUERY_PARAMS,
    CAR_API_HEADERS,
    CAR_API_GET_VEHICLE_STATUS_URL,
    GET_OTP_URL,
    GET_OTP_HEADERS,
    GET_MQTT_TOKEN_URL,
    MQTT_SERVER,
    MQTT_PORT,
    MQTT_KEEP_ALIVE_S,
    MQTT_QOS,
    MQTT_USERNAME,
    MQTT_RESP_TOPIC,
    MQTT_EVENT_TOPIC,
    MQTT_REQ_TOPIC,
    GET_USER_INFO_URL,
    CAR_API_GET_VEHICLE_TRIPS_URL,
    GET_VEHICLE_RIGHTS_URL,
    MQTT_REFRESH_TOKEN_JSON_DATA,
    MQTT_REFRESH_TOKEN_TTL,
    OTP_FILENAME,
    MQTT_TOKEN_RETRY_BACKOFF,
    OAUTH_TOKEN_RETRY_BACKOFF,
    AUTO_LOGIN_MIN_INTERVAL,
    OAUTH_401_MIN_TOKEN_AGE,
    OAUTH_401_PAUSE_AFTER_FAILED_REFRESH
)

_LOGGER = logging.getLogger(__name__)
# Attached once, at import: StellantisBase.__init__ used to build and
# addFilter() a fresh instance on every instantiation (every config-flow
# attempt, every reload), and nothing ever removed the old one, so filters
# stacked on this logger (issue #414, PR #593).
_LOGGER.addFilter(SENSITIVE_DATA_FILTER)


# Request body fields that are never logged, whatever the anonymize option:
# Account credentials, the OTP sent as "password", and the authorization code.
_UNLOGGED_BODY_KEYS = ("email", "password", "code")


def _redact_body(body):
    """Return a request body with its credential fields replaced by '###', for logging."""
    if not isinstance(body, dict):
        return body
    return {key: "###" if key in _UNLOGGED_BODY_KEYS and value else value for key, value in body.items()}


def _log_http_exchange(url, headers, response, **extra):
    """Debug-log an HTTP request and its decoded response as a single record."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    details = "".join(f" {key}={value!r}" for key, value in extra.items())
    _LOGGER.debug(
        "HTTP exchange | url=%s headers=%s%s | response=%s",
        url, headers, details, response,
    )


# Some Stellantis MQTT servers drop packets with a TCP payload greater than 1456 bytes
# which causes the TLS handshake to fail and later a "Connnection reset by peer" error.
# As a workaround, we modify the MQTT client to reduce the MSS before connecting the TCP socket
class MqttClientMod(mqtt.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def _create_socket_connection(self) -> socket.socket:
        if self._get_proxy():
            return super()._create_socket_connection()  # SOCKS will reduce MSS by itself

        addr_infos = socket.getaddrinfo(self._host, self._port, 0, socket.SOCK_STREAM)
        addr_cnt = len(addr_infos)
        if addr_cnt == 0:
            raise socket.error(f"getaddrinfo returned an empty list")

        # DNS returns multiple redundant MQTT IPs, but they are not rotated until the DNS cache expires
        # we randomize the order to reconnect more quickly in case oneof them has issues and
        # the connection fails after TCP socket open (SSL handshake, broker overloaded)
        random.shuffle(addr_infos)

        # attempt to connect, raise only if none of them are connectable
        for af, socktype, proto, canonname, sa in addr_infos:
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 1460 - 4)
                sock.settimeout(self._connect_timeout)
                sock.bind((self._bind_address, self._bind_port))
                _LOGGER.debug("Connecting to MQTT socket: %s", sa)
                sock.connect(sa)
                return sock

            except socket.error:
                if sock is not None:
                    sock.close()
                addr_cnt -= 1
                if addr_cnt == 0:
                    raise


class StellantisBase(BaseVehiclesClient):
    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self.otp = None
        # Serialises OAuth refreshes of this account: the scheduled refresh and
        # the refresh-on-401 in make_http_request could run at the same time
        # with the same refresh token; Stellantis rotates it on use, so the
        # second one got invalid_grant and started a needless reauth.
        self._oauth_refresh_lock = asyncio.Lock()
        # The access token this client sends and when it first sent it, and
        # when the last OAuth refresh failed on the network or with a 5xx:
        # both decide whether a 401 may rotate the token (see const.py).
        self._oauth_token_in_use: tuple[str | None, datetime | None] = (None, None)
        self._oauth_refresh_failed_at: datetime | None = None

    def _note_oauth_token_use(self, headers) -> None:
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ") or None
        # Only the current token: a late request still carrying the previous
        # one must not make the new token look older or younger than it is.
        if token and token != self._oauth_token_in_use[0] and token == (self.get_config("oauth") or {}).get("access_token"):
            self._oauth_token_in_use = (token, get_datetime())

    def _reason_not_to_rotate_on_401(self, token) -> str | None:
        """ Why a 401 on this access token must not rotate it, or None. """
        now = get_datetime()
        expires_in = (self.get_config("oauth") or {}).get("expires_in")
        try:
            if expires_in and datetime.fromisoformat(expires_in) <= now:
                return None  # past its known expiry: the 401 is genuine
        except (TypeError, ValueError):
            pass
        in_use, since = self._oauth_token_in_use
        if token and token == in_use and since is not None and now - since < OAUTH_401_MIN_TOKEN_AGE:
            return f"the access token is only {int((now - since).total_seconds())} s old"
        if self._oauth_refresh_failed_at is not None and now - self._oauth_refresh_failed_at < OAUTH_401_PAUSE_AFTER_FAILED_REFRESH:
            return "the last token refresh failed a few minutes ago"
        return None

    def set_mobile_app(self, mobile_app, country_code):
        if mobile_app in MOBILE_APPS:
            app_data = deepcopy(MOBILE_APPS[mobile_app])
            del app_data["configs"]
            app_data.update(MOBILE_APPS[mobile_app]["configs"][country_code])
            self.save_config(app_data)
            self.save_config({
                "basic_token": base64.b64encode(bytes(self._config["client_id"] + ":" + self._config["client_secret"], 'utf-8')).decode('utf-8'),
                "culture": country_code.lower()
            })

    def _on_config_key_saved(self, key:str, value:Any) -> None:
        if key == FIELD_MOBILE_APP and FIELD_COUNTRY_CODE in self._config:
            self.set_mobile_app(value, self._config[FIELD_COUNTRY_CODE])
        elif key == FIELD_COUNTRY_CODE and FIELD_MOBILE_APP in self._config:
            self.set_mobile_app(self._config[FIELD_MOBILE_APP], value)

    def replace_placeholders(self, string, vehicle=None):
        if vehicle is None:
            vehicle = []
        for key in vehicle:
            string = string.replace("{#" + key + "#}", str(vehicle[key]))
        for key, value in self._config.items():
            # Per-vehicle stored config is never a placeholder source and its
            # nested dict-of-dicts shape would not stringify usefully here.
            if key == "vehicles":
                continue
            if isinstance(value, dict):
                for subkey, subvalue in value.items():
                    string = string.replace("{#" + key + "|" + subkey + "#}", str(subvalue))
            else:
                string = string.replace("{#" + key + "#}", str(value))
        return string

    def apply_dict_params(self, headers):
        new_headers = {}
        for key in headers:
            new_headers[key] = self.replace_placeholders(headers[key])
        return new_headers

    def apply_query_params(self, url, params, vehicle=None):
        if vehicle is None:
            vehicle = []
        query_params = []
        for key in params:
            value = params[key]
            query_params.append(f"{key}={value}")
        query_params = '&'.join(query_params)
        return self.replace_placeholders(f"{url}?{query_params}", vehicle)

    @log_call
    async def make_http_request(self, url, method='GET', headers=None, params=None, json_data=None, data=None, timeout=60, _retried=False):
        """Perform an HTTP request and return the decoded JSON response."""
        self.start_session()
        self._note_oauth_token_use(headers)
        try:
            _timeout = aiohttp.ClientTimeout(total=timeout)
            async with self._session.request(method, url, params=params, json=json_data, data=data, headers=headers, timeout=_timeout) as resp:
                result = {}
                if method != "DELETE" and (await resp.text()):
                    result = await resp.json()

                if not str(resp.status).startswith("20"):
                    error = None
                    if "httpMessage" in result and "moreInformation" in result:
                        error = result["httpMessage"] + " - " + result["moreInformation"]
                    elif "error" in result and "error_description" in result:
                        error = result["error"] + " - " + result["error_description"]
                    elif "message" in result and "code" in result:
                        error = result["message"] + " - " + str(result["code"])

                    _LOGGER.debug(
                        "HTTP %s %s failed with status %s | headers=%s params=%s json=%s data=%s | response=%s",
                        method, url, resp.status, headers, params, _redact_body(json_data), _redact_body(data), result,
                    )

                    if str(resp.status) == "404" and str(result.get("code")) == "40400":
                        # Not Found: We didn't find the status for this vehicle. - 40400
                        _LOGGER.warning(error or "Vehicle status not found (HTTP 404)")
                        return {}
                    if str(resp.status).startswith("500") and str(result.get("code")) == "50038":
                        # CVS error/user-vins - 50038: a transient Stellantis backend
                        # failure while resolving the account's VIN list. Treat it like
                        # an empty status so the coordinator keeps the last known data
                        # for a few cycles instead of dropping every entity.
                        _LOGGER.warning(error or "Transient CVS user-vins error (HTTP 500)")
                        return {}
                    if str(resp.status) == "500" and str(result.get("code")) == "50000":
                        # Connection module replaced (https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/issues/388)
                        # https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/pull/475
                        raise CommunicationError(error or "Stellantis connection module error (HTTP 500)")
                    if str(resp.status) == "400" and result.get("error") == "invalid_grant":
                        # Token expiration
                        raise ConfigEntryAuthFailed(error or "Stellantis rejected the request (invalid_grant)")
                    if str(resp.status) == "401":
                        # The OAuth access token was rejected. This is usually a
                        # short-lived blip right after a token rotation, so
                        # refresh the token once and retry the same request
                        # before surfacing an error.
                        if not _retried and OAUTH_TOKEN_URL not in url:
                            rejected_token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
                            reason = self._reason_not_to_rotate_on_401(rejected_token)
                            if reason is not None:
                                # Most likely a backend blip: rotating now risks
                                # losing the refresh token (see const.py).
                                _LOGGER.warning("HTTP 401 from the Stellantis API, not rotating the OAuth token: %s", reason)
                                raise CommunicationError("Stellantis rejected the access token (HTTP 401)")
                            _LOGGER.debug("401 received, refreshing the OAuth token and retrying once")
                            try:
                                await self.refresh_oauth_token_request(rejected_token)
                            except (CommunicationError, RateLimitException) as refresh_err:
                                # ConfigEntryAuthFailed (dead refresh token) is left
                                # to propagate so Home Assistant starts reauth.
                                _LOGGER.debug("Token refresh before retry failed: %s", refresh_err)
                            else:
                                new_token = (self.get_config("oauth") or {}).get("access_token")
                                if headers and "Authorization" in headers and new_token:
                                    headers = {**headers, "Authorization": f"Bearer {new_token}"}
                                return await self.make_http_request(url, method, headers, params, json_data, data, timeout, _retried=True)
                        raise CommunicationError("Stellantis rejected the access token (HTTP 401)")
                    if str(resp.status).startswith("50"):
                        # Internal error
                        raise CommunicationError(error or f"Stellantis internal server error (HTTP {resp.status})")
                    # Any other non-2xx response we don't have a specific case for
                    raise CommunicationError(error or f"Unexpected HTTP status {resp.status}")

                return result
        except asyncio.TimeoutError as e:
            await self.close_session()
            _LOGGER.warning("Request to %s timed out: %s", url, e)
            # Connection error
            raise CommunicationError("Request timeout") from e
        except aiohttp.client_exceptions.ClientError as e:
            await self.close_session()
            _LOGGER.warning("Request to %s failed: %s", url, e)
            # Connection error
            raise CommunicationError(e) from e
        except (ConfigEntryAuthFailed, CommunicationError):
            await self.close_session()
            raise
        except Exception:
            await self.close_session()
            _LOGGER.exception("Unexpected error during request to %s", url)
            raise

class StellantisOauth(StellantisBase):
    def get_oauth_url(self):
        return self.apply_query_params(OAUTH_AUTHORIZE_URL, OAUTH_AUTHORIZE_QUERY_PARAMS)

    @log_call
    async def get_oauth_code(self, email, password, code_url=None):
        self.logger_filter.add_custom_value(email)
        self.logger_filter.add_custom_value(password)
        oauth_code_request = await self.make_http_request(code_url or OAUTH_CODE_URL, 'POST', None, None, {"url": self.get_oauth_url(), "email": email, "password": password}, None, 300)
        if "code" in oauth_code_request:
            self.logger_filter.add_custom_value(oauth_code_request["code"])
        # The code is a credential: log the rest of the response, not the code.
        _LOGGER.debug("OAuth code response: %s", {k: ("###" if k == "code" else v) for k, v in oauth_code_request.items()} if isinstance(oauth_code_request, dict) else oauth_code_request)
        return oauth_code_request

    @log_call
    async def get_access_token(self):
        url = self.replace_placeholders(OAUTH_TOKEN_URL)
        headers = self.apply_dict_params(OAUTH_TOKEN_HEADERS)
        form = self.apply_dict_params(OAUTH_GET_TOKEN_QUERY_PARAMS)
        token_request = await self.make_http_request(url, "POST", headers, data=form)
        if "access_token" in token_request:
            self.logger_filter.add_custom_value(token_request["access_token"])
        if "refresh_token" in token_request:
            self.logger_filter.add_custom_value(token_request["refresh_token"])
        if "id_token" in token_request:
            self.logger_filter.add_custom_value(token_request["id_token"])
        _log_http_exchange(url, headers, token_request)
        return token_request

    @log_call
    async def get_user_info(self):
        url = self.apply_query_params(GET_USER_INFO_URL, CLIENT_ID_QUERY_PARAMS)
        headers = self.apply_dict_params(GET_OTP_HEADERS)
        headers["x-transaction-id"] = "1234"
        user_request = await self.make_http_request(url, 'GET', headers)
        # A non-list body (error object, changed shape) becomes an empty list,
        # which the config flow reports as missing user info.
        associations = user_request if isinstance(user_request, list) else []
        for association in associations:
            for key in ("customer", "vehicle", "car_association_id"):
                if key in association:
                    self.logger_filter.add_custom_value(association[key])
        _log_http_exchange(url, headers, user_request)
        return associations

    def new_otp(self, sms_code, pin_code):
        try:
            self.otp = Otp("bb8e981582b0f31353108fb020bead1c", device_id=str(self.get_config("oauth")["access_token"][:16]))
            self.otp.smsCode = sms_code
            self.otp.codepin = pin_code
            if self.otp.activation_start():
                finalyze = self.otp.activation_finalyze()
                if finalyze != 0:
                    raise ConfigException(finalyze)
        except ConfigException as e:
            _LOGGER.error(str(e))
            raise
        except Exception as e:
            _LOGGER.error(str(e))
            raise ConfigException(str(e)) from e

    @log_call
    async def get_otp_sms(self):
        url = self.apply_query_params(GET_OTP_URL, CLIENT_ID_QUERY_PARAMS)
        headers = self.apply_dict_params(GET_OTP_HEADERS)
        sms_request = await self.make_http_request(url, 'POST', headers)
        _log_http_exchange(url, headers, sms_request)
        return sms_request

    @log_call
    async def get_mqtt_access_token(self):
        url = self.apply_query_params(GET_MQTT_TOKEN_URL, CLIENT_ID_QUERY_PARAMS)
        headers = self.apply_dict_params(GET_OTP_HEADERS)
        try:
            otp_code = await self.get_otp_code()
            token_request = await self.make_http_request(url, 'POST', headers, None, {"grant_type": "password", "password": otp_code})
            if "access_token" in token_request:
                self.logger_filter.add_custom_value(token_request["access_token"])
            if "refresh_token" in token_request:
                self.logger_filter.add_custom_value(token_request["refresh_token"])
            _log_http_exchange(url, headers, token_request)
        except ConfigException as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        return token_request

    @log_call
    @rate_limit(6, 86400) # 6 per 1 day
    async def get_otp_code(self):
        # Check if storage path exists, if not create it
        hass_config_path = self._hass.config.path()
        storage_path = os.path.join(hass_config_path, ".storage", DOMAIN)
        if not os.path.isdir(storage_path):
            os.mkdir(storage_path)
        # Generate OTP file path from customer_id
        otp_file_path = os.path.join(storage_path, OTP_FILENAME)
        otp_file_path = otp_file_path.replace("{#customer_id#}", self.get_config("customer_id"))
        # Check if OTP object is already loaded, if not load it
        if self.otp is None:
            if not os.path.isfile(otp_file_path):
                _LOGGER.error("OTP file '%s' not found, please reauthenticate", otp_file_path)
                raise ConfigEntryAuthFailed("OTP file not found, please reauthenticate")
            self.otp = await self._hass.async_add_executor_job(load_otp, otp_file_path)
        # Get the OTP code using OTP object. It seems there is a rate limit of 6 requests per 24h
        otp_code = await self._hass.async_add_executor_job(self.otp.get_otp_code)
        if otp_code is None:
            _LOGGER.error("OTP code is empty, please reauthenticate")
            raise ConfigEntryAuthFailed("OTP code is empty, please reauthenticate")
        self.logger_filter.add_custom_value(otp_code)
        # Save updated OTP object to file
        await self._hass.async_add_executor_job(save_otp, self.otp, otp_file_path)
        return otp_code


class StellantisVehicles(StellantisOauth, VehiclesClient):
    coordinator_class = PsaVehicleCoordinator

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)

        self._mqtt = None
        self._mqtt_subscriptions:dict[int, str] = {}
        # paho still reports is_connected() while on_disconnect runs
        self._mqtt_connected = False
        self._mqtt_lock = asyncio.Lock()
        # Refresh token rejected with invalid_grant; queued callers fail fast.
        self._oauth_rejected_refresh_token = None
        # When the last automatic login through the login service was tried.
        self._auto_login_attempt = None

        self._oauth_token_scheduled = None
        self._mqtt_token_scheduled = None
        self._mqtt_token_retry = 0
        self._oauth_token_retry = 0

    def async_get_coordinator_by_action_id(self, action_id):
        for vin in self._coordinator_dict:
            if action_id in self._coordinator_dict[vin]._commands_history:
                return self._coordinator_dict[vin]
        return None

    def reset_scheduled_tokens(self):
        self.reset_scheduled_oauth_token()
        self.reset_scheduled_mqtt_token()

    def reset_scheduled_oauth_token(self):
        if self._oauth_token_scheduled is not None:
            self._oauth_token_scheduled()
            self._oauth_token_scheduled = None

    def reset_scheduled_mqtt_token(self):
        if self._mqtt_token_scheduled is not None:
            self._mqtt_token_scheduled()
            self._mqtt_token_scheduled = None

    async def async_shutdown(self) -> None:
        """Tear down everything created for this config entry.

        Called from async_unload_entry on a normal unload or reload, and from
        the setup-failure paths in async_setup_entry (Home Assistant does not
        call async_unload_entry when async_setup_entry raises).
        """
        self._shutting_down = True

        # Stop the scheduled oauth/mqtt token-refresh callbacks.
        self.reset_scheduled_tokens()

        # Cancel any pending (possibly still sleeping) do_async coroutines,
        # e.g. the 300s MQTT reconnect scheduled from _on_mqtt_subscribe.
        for task in list(self._pending_tasks):
            task.cancel()
        self._pending_tasks.clear()

        # Tear down the MQTT client and join its network thread. Guarded by the
        # same lock as connect_mqtt() so we never race a connect in flight.
        async with self._mqtt_lock:
            await self._disconnect_mqtt_locked()

        # Close the shared aiohttp session.
        await self.close_session()

        # Now that the paho thread is joined and nothing can still log for this
        # entry, drop its values from the shared log filter so the compiled mask
        # pattern shrinks back. No-op if set_entry() never ran.
        if self._entry is not None:
            self.logger_filter.remove_entry_values(self._entry.entry_id)

    @property
    def commands_available(self) -> bool:
        """ Whether the MQTT channel remote commands go through is connected. """
        return bool(self._mqtt and self._mqtt.is_connected() and self._mqtt_connected)

    def diagnostics(self) -> dict[str, Any]:
        oauth_config = self.get_config("oauth") or {}
        mqtt_config = self.get_config("mqtt") or {}
        return {
            "oauth": {
                # "expires_in" holds the ISO timestamp of the expiry moment.
                "token_expires_at": oauth_config.get("expires_in"),
                "refresh_scheduled": self._oauth_token_scheduled is not None,
            },
            "mqtt": {
                "enabled": self.remote_commands,
                "connected": bool(self._mqtt is not None and self._mqtt.is_connected()),
                "token_expires_at": mqtt_config.get("expires_in"),
                "refresh_token_expires_at": mqtt_config.get("refresh_token_expires_at"),
                "refresh_scheduled": self._mqtt_token_scheduled is not None,
            },
        }

    async def async_start(self) -> None:
        await self.scheduled_tokens_refresh()

    async def scheduled_tokens_refresh(self):
        self.reset_scheduled_tokens()
        await self.scheduled_oauth_token_refresh()
        await self.scheduled_mqtt_token_refresh()

    @log_call
    async def scheduled_oauth_token_refresh(self, now:datetime | None = None) -> None:
        def get_next_run():
            expires_in = self.get_config("oauth")["expires_in"]
            return datetime.fromisoformat(expires_in) - timedelta(minutes=5)
        # The scheduled run is the slow retry for a rejected refresh token:
        # let it reach the server again in case the rejection was transient.
        self._oauth_rejected_refresh_token = None
        try:
            if self._oauth_token_scheduled is not None:
                self.reset_scheduled_oauth_token()
                await self.refresh_oauth_token_request()
            elif get_datetime() > get_next_run():
                await self.refresh_oauth_token_request()
            self._oauth_token_retry = 0
            next_run = get_next_run()
        except CommunicationError as err:
            self._oauth_token_retry += 1
            idx = min(self._oauth_token_retry - 1, len(OAUTH_TOKEN_RETRY_BACKOFF) - 1)
            delay = OAUTH_TOKEN_RETRY_BACKOFF[idx]
            delay += random.uniform(0, delay * 0.1)
            next_run = get_datetime() + timedelta(seconds=delay)
            _LOGGER.warning(
                "OAuth token refresh failed (attempt %s), next retry at %s: %s",
                self._oauth_token_retry, next_run, err,
            )
        except RateLimitException:
            _LOGGER.warning("Rate limit exceeded, retry after 30 mins or check logs and restart integration")
            next_run = get_datetime() + timedelta(minutes=30)
        except ConfigEntryAuthFailed as err:
            # The refresh token was rejected by the server: start the reauth
            # flow now instead of waiting for a later poll to trip over it, and
            # keep the timer alive with a slow retry in case it was transient.
            _LOGGER.error("OAuth refresh token rejected, starting the reauth flow: %s", err)
            try:
                if self._entry is not None:
                    self._entry.async_start_reauth(self._hass)
            except Exception:
                _LOGGER.exception("Could not start the reauth flow")
            next_run = get_datetime() + timedelta(minutes=30)
        except Exception:
            # reset_scheduled_oauth_token() already cleared the timer above and
            # it is only re-armed below: any exception escaping here would end
            # the refresh chain until a restart. Retries stay bounded by
            # @rate_limit(6, 1800) on _refresh_oauth_token_request.
            _LOGGER.exception("Unexpected error during the OAuth token refresh, retrying in 5 minutes")
            next_run = get_datetime() + timedelta(minutes=5)
        if self._shutting_down:
            # Unloaded while the refresh was in flight: don't re-arm the timer.
            return
        _LOGGER.debug("Next oauth token refresh scheduled for %s", next_run)
        next_job = HassJob(self.scheduled_oauth_token_refresh, f"{DOMAIN} refresh oauth token: {next_run}", cancel_on_shutdown=True)
        self._oauth_token_scheduled = async_track_point_in_time(self._hass, next_job, next_run)

    @log_call
    async def refresh_oauth_token_request(self, stale_access_token: str | None = None) -> None:
        """Refresh the OAuth tokens unless stale_access_token (default: the current one) was already replaced."""
        stale_access_token = stale_access_token or (self.get_config("oauth") or {}).get("access_token")
        async with self._oauth_refresh_lock:
            oauth = self.get_config("oauth") or {}
            if oauth.get("access_token") != stale_access_token:
                _LOGGER.debug("OAuth token already refreshed by a concurrent call, skipping")
                return
            if self._shutting_down:
                raise CommunicationError("Integration is unloading")
            refresh_token = oauth.get("refresh_token")
            if refresh_token is not None and refresh_token == self._oauth_rejected_refresh_token:
                raise ConfigEntryAuthFailed("Stellantis already rejected this refresh token (invalid_grant)")
            try:
                await self._refresh_oauth_token_request()
            except CommunicationError:
                # Network error or 5xx: the answer may be lost after Stellantis
                # already rotated the token. Hold off 401-triggered rotations.
                self._oauth_refresh_failed_at = get_datetime()
                raise
            except ConfigEntryAuthFailed:
                if await self._async_auto_login():
                    return
                self._oauth_rejected_refresh_token = refresh_token
                raise
            else:
                self._oauth_refresh_failed_at = None

    @property
    def auto_login_enabled(self) -> bool:
        """ Whether the account kept its credentials to log in again on its own. """
        return bool(self.get_config(FIELD_AUTO_LOGIN) and self.get_config(CONF_EMAIL) and self.get_config(CONF_PASSWORD))

    async def _async_auto_login(self) -> bool:
        """Log in again through the login service after the refresh token was rejected.

        Called with _oauth_refresh_lock held. Returns True once new OAuth
        tokens are saved; False when the account has no stored credentials, an
        attempt was made less than AUTO_LOGIN_MIN_INTERVAL ago, or the login
        failed - the caller then falls back to the manual reauthentication.
        """
        if not self.auto_login_enabled:
            return False
        now = get_datetime()
        if self._auto_login_attempt is not None and now - self._auto_login_attempt < AUTO_LOGIN_MIN_INTERVAL:
            _LOGGER.debug("Automatic login already tried at %s, waiting before the next attempt", self._auto_login_attempt)
            return False
        self._auto_login_attempt = now
        _LOGGER.info("OAuth refresh token rejected, logging in again through the login service")
        try:
            code_request = await self.get_oauth_code(self.get_config(CONF_EMAIL), self.get_config(CONF_PASSWORD), self.get_config(FIELD_OAUTH_CODE_URL) or OAUTH_CODE_URL)
            code = code_request.get("code") if isinstance(code_request, dict) else None
            if not code or not isinstance(code, str):
                raise CommunicationError("the login service returned no code")
            self.save_config({"oauth_code": code})
            token_request = await self.get_access_token()
            new_config = {
                "access_token": token_request["access_token"],
                "refresh_token": token_request["refresh_token"],
                "expires_in": (get_datetime() + timedelta(seconds=int(token_request["expires_in"]))).isoformat()
            }
        except Exception as err:
            _LOGGER.warning("Automatic login failed, a manual reauthentication is needed: %s", err)
            return False
        self.save_config({"oauth": new_config})
        self.update_stored_config("oauth", new_config)
        self._oauth_rejected_refresh_token = None
        self._auto_login_attempt = None
        _LOGGER.info("Logged in again automatically")
        self._abort_reauth_flows()
        self._resume_coordinators()
        return True

    def _resume_coordinators(self) -> None:
        """ Restart the polling stopped by the earlier authentication failure.

        DataUpdateCoordinator stops scheduling refreshes after it raised
        ConfigEntryAuthFailed and only resumes on a reload: without this the
        entities would stay unavailable although the new tokens are valid.
        """
        for coordinator in self._coordinator_dict.values():
            if not coordinator.last_update_success:
                self._hass.async_create_task(coordinator.async_request_refresh())

    def _abort_reauth_flows(self) -> None:
        """ A reauthentication started before the automatic login is no longer needed. """
        if self._entry is None:
            return
        for flow in self._entry.async_get_active_flows(self._hass, {SOURCE_REAUTH}):
            self._hass.config_entries.flow.async_abort(flow["flow_id"])

    @rate_limit(6, 1800) # 6 per 30 min
    async def _refresh_oauth_token_request(self) -> None:
        # save_config() below rotates this out of the masked set before it
        # appears in the exchange log's request URL - register it separately.
        self.logger_filter.add_custom_value((self.get_config("oauth") or {}).get("refresh_token"))
        url = self.apply_query_params(OAUTH_TOKEN_URL, OAUTH_REFRESH_TOKEN_QUERY_PARAMS)
        headers = self.apply_dict_params(OAUTH_TOKEN_HEADERS)
        token_request = await self.make_http_request(url, 'POST', headers)
        previous_refresh_token = (self.get_config("oauth") or {}).get("refresh_token")
        new_config = {
            "access_token": token_request["access_token"],
            "refresh_token": token_request["refresh_token"],
            "expires_in": (get_datetime() + timedelta(seconds=int(token_request["expires_in"]))).isoformat()
        }
        # One line per refresh, without any token: when Stellantis later
        # rejects the refresh token, it shows what the last rotation was.
        _LOGGER.info(
            "OAuth token refreshed, valid until %s, refresh token %s",
            new_config["expires_in"],
            "rotated" if new_config["refresh_token"] != previous_refresh_token else "unchanged",
        )
        # Persist first (save_config refreshes the log filter's masked values),
        # then log the raw response - so the freshly issued tokens are masked in
        # the line below instead of being registered by hand every rotation.
        self.save_config({"oauth": new_config})
        self.update_stored_config("oauth", new_config)
        if "id_token" in token_request:
            self.logger_filter.add_custom_value(token_request["id_token"])
        _log_http_exchange(url, headers, token_request)

    @log_call
    async def get_user_vehicles(self, force=False):
        if force:
            # Drop the cache so the account vehicle list is fetched again, e.g. to
            # confirm a vehicle was unpaired without restarting Home Assistant.
            self._vehicles = []
        if not self._vehicles:
            url = self.apply_query_params(CAR_API_VEHICLES_URL, CLIENT_ID_QUERY_PARAMS)
            headers = self.apply_dict_params(CAR_API_HEADERS)
            vehicles_request = await self.make_http_request(url, 'GET', headers)
            if not isinstance(vehicles_request, dict) or not vehicles_request:
                # An empty or non-object body on a 2xx response is not a valid
                # vehicle list. Treat it as a transient API problem instead of
                # reporting the account as having no vehicles.
                raise CommunicationError("Empty or invalid response from the vehicles endpoint")
            if "_embedded" in vehicles_request:
                if "vehicles" in vehicles_request["_embedded"]:
                    account_ids = set()
                    for vehicle in vehicles_request["_embedded"]["vehicles"]:
                        account_ids.add(vehicle["vin"])
                        account_ids.add(vehicle["id"])
                    # Register the account's VINs / ids for the entry's lifetime
                    # so they stay masked even for a vehicle with no stored
                    # per-vehicle config. During the config flow there is no
                    # entry yet, so fall back to the bounded FIFO.
                    entry = getattr(self, "_entry", None)
                    if entry is not None:
                        self.logger_filter.set_entry_extra_values(entry.entry_id, account_ids)
                    else:
                        for value in account_ids:
                            self.logger_filter.add_custom_value(value)
            _log_http_exchange(url, headers, vehicles_request)
            if "_embedded" in vehicles_request:
                if "vehicles" in vehicles_request["_embedded"]:
                    for vehicle in vehicles_request["_embedded"]["vehicles"]:
                        vehicle_data = {
                            "vehicle_id": vehicle["id"],
                            "vin": vehicle["vin"],
                            "type": vehicle["motorization"],
                            "brand": vehicle.get("brand"),
                            "links": vehicle.get("_links", {})
                        }
                        try:
                            picture = await self.resize_and_save_picture(vehicle["pictures"][0], vehicle["vin"])
                            vehicle_data["picture"] = picture
                        except Exception as e:
                            pictures = vehicle.get("pictures") or []
                            _LOGGER.warning(
                                "Unable to download and save the vehicle picture for VIN %s from %s: %s",
                                vehicle["vin"],
                                pictures[0] if pictures else "<no picture URL>",
                                e,
                            )
                        self._vehicles.append(vehicle_data)
                else:
                    _LOGGER.warning("No vehicles found in vehicles_request['_embedded']")
            else:
                _LOGGER.warning("No _embedded found in vehicles_request")
        return self._vehicles

    @log_call
    async def get_vehicle_status(self, vehicle):
        # Ensure that the MQTT client is connected
        if self.remote_commands and (self._mqtt is None or self._mqtt.is_connected() is False):
            _LOGGER.debug("MQTT client is not connected, try to connect it")
            await self.connect_mqtt()
        # Fetch the vehicle status using the API
        url = self.apply_query_params(CAR_API_GET_VEHICLE_STATUS_URL, CLIENT_ID_QUERY_PARAMS, vehicle)
        headers = self.apply_dict_params(CAR_API_HEADERS)
        vehicle_status_request = await self.make_http_request(url, 'GET', headers)
        _log_http_exchange(url, headers, vehicle_status_request)
        return vehicle_status_request

    @log_call
    async def get_vehicle_rights(self, vehicle:dict[str, Any]) -> dict[str, Any]:
        """ Remote services the vehicle's subscription covers, grouped per telematics unit. """
        url = self.apply_query_params(GET_VEHICLE_RIGHTS_URL, CLIENT_ID_QUERY_PARAMS, vehicle)
        # The vendor app sends this explicitly for this endpoint.
        headers = {**self.apply_dict_params(CAR_API_HEADERS), "accept": "application/json"}
        rights_request = await self.make_http_request(url, 'GET', headers)
        _log_http_exchange(url, headers, rights_request)
        return rights_request

    @log_call
    async def get_vehicle_last_trip(self, vehicle, page_token=None):
        url = self.apply_query_params(CAR_API_GET_VEHICLE_TRIPS_URL, CLIENT_ID_QUERY_PARAMS, vehicle)
        headers = self.apply_dict_params(CAR_API_HEADERS)
        limit_date = format_utc_z(get_datetime() - timedelta(days=1))
        url += "&timestamps=" + limit_date + "/" + "&distance=0.1-" #+ "&pageSize=60"
        if page_token is not None:
            url += "&pageToken=" + page_token
        vehicle_trips_request = await self.make_http_request(url, 'GET', headers)
        _log_http_exchange(url, headers, vehicle_trips_request)
        links = vehicle_trips_request.get("_links", {})
        last_href = links.get("last", {}).get("href")
        self_href = links.get("self", {}).get("href")
        if last_href and last_href != self_href:
            next_page_token = last_href.split("pageToken=")[-1]
            if next_page_token != page_token:
                return await self.get_vehicle_last_trip(vehicle, next_page_token)
        return vehicle_trips_request

    @log_call
    async def get_vehicle_trips(self, vehicle, since=None, page_token=None):
        """Get one page of historical trips from Stellantis."""
        url = self.apply_query_params(
            CAR_API_GET_VEHICLE_TRIPS_URL,
            CLIENT_ID_QUERY_PARAMS,
            vehicle,
        )
        headers = self.apply_dict_params(CAR_API_HEADERS)
        url += "&distance=0.1-"
        if since is not None:
            if isinstance(since, datetime):
                since = format_utc_z(since)
            url += "&timestamps=" + quote(str(since), safe=":/") + "/"
        if page_token is not None:
            url += "&pageToken=" + str(page_token)
        vehicle_trips_request = await self.make_http_request(url, "GET", headers)
        _log_http_exchange(url, headers, vehicle_trips_request)
        return vehicle_trips_request

    @log_call
    async def get_vehicle_maintenance(self, vehicle):
        """ Fetch upcoming maintenance data (mileage/days remaining) for the vehicle. """
        maintenance_href = vehicle.get("links", {}).get("maintenance", {}).get("href") if vehicle else None
        if maintenance_href is None:
            _LOGGER.debug("Vehicle maintenance link not found")
            return {}
        url = self.apply_query_params(maintenance_href, CLIENT_ID_QUERY_PARAMS, vehicle)
        headers = self.apply_dict_params(CAR_API_HEADERS)
        vehicle_maintenance_request = await self.make_http_request(url, 'GET', headers)
        _log_http_exchange(url, headers, vehicle_maintenance_request)
        return vehicle_maintenance_request

    @log_call
    async def scheduled_mqtt_token_refresh(self, now:datetime | None = None, force:bool = False) -> None:
        if not self.remote_commands:
            return
        def get_next_run():
            mqtt_config = self.get_config("mqtt")
            expires_in = mqtt_config["expires_in"]
            return datetime.fromisoformat(expires_in) - timedelta(minutes=3)
        try:
            self.reset_scheduled_mqtt_token()
            if force or get_datetime() > get_next_run():
                await self.refresh_mqtt_token_request()
            self._mqtt_token_retry = 0
            next_run = get_next_run()
        except CommunicationError as err:
            self._mqtt_token_retry += 1
            idx = min(self._mqtt_token_retry - 1, len(MQTT_TOKEN_RETRY_BACKOFF) - 1)
            delay = MQTT_TOKEN_RETRY_BACKOFF[idx]
            delay += random.uniform(0, delay * 0.1)
            next_run = get_datetime() + timedelta(seconds=delay)
            _LOGGER.warning(
                "MQTT token refresh failed (attempt %s), next retry at %s: %s",
                self._mqtt_token_retry, next_run, err,
            )
        except RateLimitException:
            self._mqtt_token_retry = 0
            _LOGGER.warning("Rate limit exceeded, retry after 1 day or check logs and restart integration")
            next_run = get_datetime() + timedelta(days=1)
        except ConfigException:
            self._mqtt_token_retry = 0
            self.disable_remote_commands()
            await self.hass_notify("reconfigure_otp")
            _LOGGER.error("MQTT authentication error. To enable remote commands again please reconfigure the integration")
            return
        except ConfigEntryAuthFailed as err:
            oauth_refresh_token = (self.get_config("oauth") or {}).get("refresh_token")
            if oauth_refresh_token is not None and oauth_refresh_token == self._oauth_rejected_refresh_token:
                # The OAuth refresh token is dead, not the OTP: the OAuth side
                # already starts the reauthentication (or logs in again). Keep
                # remote commands, which would otherwise need a new SMS, and
                # retry once the OAuth tokens are back.
                self._mqtt_token_retry = 0
                _LOGGER.warning("MQTT token refresh needs new OAuth tokens, retrying in 30 minutes: %s", err)
                next_run = get_datetime() + timedelta(minutes=30)
                if self._shutting_down:
                    return
                next_job = HassJob(self.scheduled_mqtt_token_refresh, f"{DOMAIN} refresh mqtt token: {next_run}", cancel_on_shutdown=True)
                self._mqtt_token_scheduled = async_track_point_in_time(self._hass, next_job, next_run)
                return
            # OTP material missing or rejected (get_otp_code, the OTP token
            # request): nothing to retry, the entry has to be reconfigured.
            self._mqtt_token_retry = 0
            self.disable_remote_commands()
            await self.hass_notify("reconfigure_otp")
            _LOGGER.error("MQTT authentication failed, starting the reauth flow: %s", err)
            try:
                if self._entry is not None:
                    self._entry.async_start_reauth(self._hass)
            except Exception:
                _LOGGER.exception("Could not start the reauth flow")
            return
        except Exception:
            # Same shape as scheduled_oauth_token_refresh: the timer was cleared
            # inside the try and is only re-armed below.
            _LOGGER.exception("Unexpected error during the MQTT token refresh, retrying in 5 minutes")
            next_run = get_datetime() + timedelta(minutes=5)
        if self._shutting_down:
            # Unloaded while the refresh was in flight: don't re-arm the timer.
            return
        _LOGGER.debug("Next mqtt token refresh scheduled for %s", next_run)
        next_job = HassJob(self.scheduled_mqtt_token_refresh, f"{DOMAIN} refresh mqtt token: {next_run}", cancel_on_shutdown=True)
        self._mqtt_token_scheduled = async_track_point_in_time(self._hass, next_job, next_run)

    @log_call
    async def refresh_mqtt_token_request(self, access_token_only:bool = False) -> None:
        url = self.apply_query_params(GET_MQTT_TOKEN_URL, CLIENT_ID_QUERY_PARAMS)
        headers = self.apply_dict_params(GET_OTP_HEADERS)
        mqtt_config = self.get_config("mqtt")
        refresh_token_almost_expired = "refresh_token_expires_at" not in mqtt_config or datetime.fromisoformat(mqtt_config["refresh_token_expires_at"]) < get_datetime()
        if refresh_token_almost_expired and not access_token_only:
            otp_code = await self.get_otp_code()
            try:
                token_request = await self.make_http_request(url, 'POST', headers, None, {"grant_type": "password", "password": otp_code})
            except ConfigEntryAuthFailed:
                _LOGGER.warning("Attempt to refresh MQTT access_token/refresh_token failed. This is NOT an error as long as the following attempt to refresh only the access_token (using current refresh_token) succeeds")
                return await self.refresh_mqtt_token_request(access_token_only=True)
        else:
            json_data = self.apply_dict_params(MQTT_REFRESH_TOKEN_JSON_DATA)
            try:
                token_request = await self.make_http_request(url, 'POST', headers, None, json_data)
            except ConfigEntryAuthFailed:
                # access_token_only: the OTP was already refused just before.
                # A rejected OAuth refresh token (401 retry path) is not an MQTT
                # problem either, and an OTP request would only fail the same way.
                oauth_refresh_token = (self.get_config("oauth") or {}).get("refresh_token")
                if access_token_only or (oauth_refresh_token is not None and oauth_refresh_token == self._oauth_rejected_refresh_token):
                    raise
                # Stellantis can revoke the MQTT refresh token well before
                # MQTT_REFRESH_TOKEN_TTL (seen after ~35 h): the OTP, generated
                # locally without any SMS, can still get a new token pair, so
                # try it before disabling remote commands and starting a reauth.
                _LOGGER.warning("MQTT refresh token rejected before its expected expiry, requesting new MQTT tokens with an OTP code")
                otp_code = await self.get_otp_code()
                token_request = await self.make_http_request(url, 'POST', headers, None, {"grant_type": "password", "password": otp_code})
        if "access_token" not in token_request:
            _LOGGER.warning("Refreshing mqtt access_token failed (no access_token in response)")
            # An error body should not carry a valid rotating secret, but mask a
            # refresh_token if one is present before logging the exchange.
            if isinstance(token_request, dict) and token_request.get("refresh_token"):
                self.logger_filter.add_custom_value(token_request["refresh_token"])
            _log_http_exchange(url, headers, token_request)
            return None
        mqtt_config["access_token"] = token_request["access_token"]
        mqtt_config["expires_in"] = (get_datetime() + timedelta(seconds=int(token_request["expires_in"]))).isoformat()
        if "refresh_token" in token_request:
            mqtt_config["refresh_token"] = token_request["refresh_token"]
            mqtt_config["refresh_token_expires_at"] = (get_datetime() + timedelta(minutes=int(MQTT_REFRESH_TOKEN_TTL))).isoformat()
        # Persist first (save_config refreshes the log filter's masked values),
        # then log the raw response - see _refresh_oauth_token_request().
        self.save_config({"mqtt": mqtt_config})
        self.update_stored_config("mqtt", mqtt_config)
        _log_http_exchange(url, headers, token_request)
        # paho sends the credentials it was given again on its own reconnects,
        # so a client created with the previous token would keep using it.
        if self._mqtt is not None:
            self._mqtt.username_pw_set(MQTT_USERNAME, mqtt_config["access_token"])

    @log_call
    async def connect_mqtt(self):
        """Connect the MQTT client, reusing an already-connected one if possible."""
        return await self._connect_mqtt(force=False)

    @log_call
    async def reconnect_mqtt(self):
        """Force a full MQTT reconnect, even if the client currently looks connected."""
        return await self._connect_mqtt(force=True)

    async def _connect_mqtt(self, force:bool) -> bool:
        # Serialize against concurrent connect_mqtt()/reconnect_mqtt() calls
        # (e.g. several vehicle coordinators noticing a dropped connection at
        # once) and against async_shutdown(), so nobody operates on a client
        # another task just tore down or replaced.
        async with self._mqtt_lock:
            if self._shutting_down:
                # A coordinator refresh still in flight during unload must not
                # recreate the MQTT client async_shutdown just tore down.
                return False

            if not force and self._mqtt is not None and self._mqtt.is_connected():
                # A concurrent caller (e.g. another vehicle coordinator) already
                # reconnected while we were waiting for the lock; tearing this
                # client down again would kill a connection that never got a
                # chance to settle and receive anything.
                return True

            await self._disconnect_mqtt_locked()

            self._mqtt = MqttClientMod(clean_session=True, protocol=mqtt.MQTTv311)
            # self._mqtt.enable_logger(logger=_LOGGER)
            # Reuse Home Assistant's shared, pre-built client SSL context instead
            # of building one here (which did blocking cert loading at import).
            self._mqtt.tls_set_context(client_context())
            # If the broker's certificate fails validation, swap the line above
            # for the unverified context (and adjust the import at the top):
            # self._mqtt.tls_set_context(client_context_no_verify())
            self._mqtt.on_connect = self._on_mqtt_connect
            self._mqtt.on_disconnect = self._on_mqtt_disconnect
            self._mqtt.on_message = self._on_mqtt_message
            self._mqtt.on_subscribe = self._on_mqtt_subscribe

            self._mqtt.username_pw_set(MQTT_USERNAME, self.get_config("mqtt")["access_token"])
            try:
                # paho's connect() does blocking DNS + TCP + TLS handshake, so run it in the executor to keep the event loop responsive.
                await self._hass.async_add_executor_job(
                    self._mqtt.connect, MQTT_SERVER, MQTT_PORT, MQTT_KEEP_ALIVE_S
                )
                self._mqtt.loop_start() # Under the hood, this will call loop_forever in a thread, which means that the thread will terminate if we call disconnect()
            except Exception as e:
                _LOGGER.warning("Failed to connect to the MQTT broker: %s", e)
            return self._mqtt.is_connected()

    async def _disconnect_mqtt_locked(self) -> None:
        """Tear down the current MQTT client and join its network thread.

        Caller must hold self._mqtt_lock. No-op if there is no client.
        """
        if self._mqtt is None:
            return
        mqtt_client, self._mqtt = self._mqtt, None
        # Drop the callback so this deliberate disconnect does not trigger a
        # fresh reconnect / token-refresh attempt.
        mqtt_client.on_disconnect = None
        mqtt_client.disconnect()
        await self._hass.async_add_executor_job(mqtt_client.loop_stop)

    def _update_all_listeners(self):
        for coordinator in self._coordinator_dict.values():
            coordinator.async_update_listeners()

    @log_call
    def _on_mqtt_connect(self, client:mqtt.Client, userdata:Any, flags:Any, result_code:int) -> None:
        if result_code != 0:
            # paho also calls on_connect for a refused connection; stay
            # disconnected so commands aren't offered and nothing is subscribed.
            _LOGGER.debug("MQTT connection refused (code %s: %s)", result_code, mqtt.connack_string(result_code))
            return
        _LOGGER.debug("MQTT connected (flags %s)", flags)
        self._mqtt_connected = True
        self._hass.loop.call_soon_threadsafe(self._update_all_listeners)
        try:
            topics = [MQTT_RESP_TOPIC + self.get_config("customer_id") + "/#"]
            # Vehicle events only feed the MQTT live updates, so without
            # those the event topic isn't subscribed at all.
            if self.get_config(FIELD_MQTT_LIVE_UPDATES) is not False:
                for vehicle in self._vehicles:
                    topics.append(MQTT_EVENT_TOPIC + vehicle["vin"])
            # paho's SUBACK callback only carries the mid, so remember which topic it belongs to.
            self._mqtt_subscriptions.clear()
            for topic in topics:
                result, mid = client.subscribe(topic, qos=MQTT_QOS)
                if result == mqtt.MQTT_ERR_SUCCESS:
                    self._mqtt_subscriptions[mid] = topic
                _LOGGER.debug("Subscribed to MQTT topic %s", topic)
        except Exception:
            _LOGGER.exception("Error while subscribing to MQTT topics")

    @log_call
    def _on_mqtt_disconnect(self, client, userdata, result_code):
        _LOGGER.debug("MQTT disconnected (code %s: %s)", result_code, mqtt.error_string(result_code))
        self._mqtt_connected = False
        self._hass.loop.call_soon_threadsafe(self._update_all_listeners)
        if result_code == 11: # MQTT_ERR_AUTH
            # Runs on the paho network thread; wait=False keeps the reconnect loop
            # from blocking on the token refresh (network I/O, no timeout).
            # do_async already guards shutdown and the coroutine logs its own errors.
            self.do_async(self.scheduled_mqtt_token_refresh(force=True), wait=False)

    @log_call
    def _on_mqtt_subscribe(self, client:mqtt.Client, userdata:Any, mid:int, granted_qos:Any) -> None:
        topic = self._mqtt_subscriptions.pop(mid, None)
        try:
            if any(qos == 0x80 for qos in granted_qos):
                _LOGGER.warning("Subscription to %s failed, will try to reconnect MQTT in 300 seconds", topic)
                # wait=False: this callback runs on the paho-mqtt network thread, so
                # blocking it for 300s here would stall the loop (pings, reconnects,
                # other callbacks). reconnect_mqtt(): the transport can still look
                # connected even though the broker refused this subscription, so
                # connect_mqtt()'s "already connected, nothing to do" shortcut
                # must not apply here.
                self.do_async(self.reconnect_mqtt(), 300, wait=False)
            else:
                _LOGGER.debug("MQTT subscription to %s completed (QoS: %s)", topic, granted_qos)
        except Exception:
            _LOGGER.exception("Error in MQTT subscribe callback")

    @log_call
    def _on_mqtt_message(self, client:mqtt.Client, userdata:Any, msg:mqtt.MQTTMessage) -> None:
        try:
            _LOGGER.debug("MQTT message on %s (qos %s): %s", msg.topic, msg.qos, msg.payload)
            data = json.loads(msg.payload)
            if msg.topic.startswith(MQTT_RESP_TOPIC):
                if "vin" in data:
                    coordinator = self.async_get_coordinator_by_vin(data["vin"])
                else:
                    coordinator = self.async_get_coordinator_by_action_id(data["correlation_id"])

                if not coordinator:
                    _LOGGER.error("No coordinator found by vin or correlation_id")
                    return

                result_code = None
                if "return_code" in data:
                    result_code = data["return_code"]
                elif "process_code" in data:
                    result_code = data["process_code"]

                if result_code:
                    if result_code == "400":
                        if "reason" in data and data["reason"] == "[authorization.denied.cvs.response.no.matching.service.key]":
                            result_code = "not_compatible"
                        else:
                            # Look up this specific command's own service/message from
                            # coordinator._commands_history instead of an account-wide
                            # "last request sent" - with several vehicles, that could
                            # otherwise resend a different vehicle's command here.
                            pending_command = coordinator._commands_history.get(data["correlation_id"])
                            service = pending_command.get("service") if pending_command else None
                            message = pending_command.get("message") if pending_command else None
                            if service and message and not pending_command.get("retried"):
                                _LOGGER.debug("The mqtt token seems invalid, refresh the token and try sending the request again")
                                pending_command["retried"] = True
                                # wait=False: don't block the paho network thread while the
                                # retry forces a token refresh; the result comes back as a
                                # fresh MQTT response and send_mqtt_message logs its own errors
                                self.do_async(self.send_mqtt_message(service, message, coordinator._vehicle, force_token_refresh=True, action_id=data["correlation_id"]), wait=False)
                                return
                            _LOGGER.warning("Last request was sent twice without success")
                            result_code = "failed"
                    if result_code == "113":  # Error: vin (https://github.com/andreadegiovine/homeassistant-stellantis-vehicles/issues/388)
                        result_code = "failed"
                    # wait=False: fire-and-forget so the paho network thread isn't
                    # blocked (the results aren't used here anyway)
                    if result_code in ["300", "500", "not_compatible", "failed"]:
                        self.do_async(self.hass_notify("command_error"), wait=False)
                    if result_code == "0":
                        _LOGGER.debug("Fetching updates after result code %s", result_code)
                        self.do_async(coordinator.async_refresh(), 10, wait=False)
                    if result_code == "901":
                        # Recorded like the other in-progress steps, so the
                        # command keeps blocking further ones while the
                        # vehicle is being woken up (see pending_action).
                        _LOGGER.debug("Vehicle is asleep, waiting for it to wake up")

                    history_code = result_code
                    resp_data = data.get("resp_data") or {}
                    # As in the vendor app, only for failed commands: on success
                    # /Doors' lock_resp_state is just the new door state.
                    if resp_data and result_code not in COMMAND_STATUS_SUCCESS:
                        pending_command = coordinator._commands_history.get(data["correlation_id"])
                        service = pending_command.get("service") if pending_command else None
                        history_code = resolve_mqtt_resp_data_error(service, resp_data, result_code)
                    self.do_async(coordinator.update_command_history(data["correlation_id"], history_code), wait=False)
                else:
                    _LOGGER.error("No result code")

            elif msg.topic.startswith(MQTT_EVENT_TOPIC):
                event = parse_mqtt_event(data)
                _LOGGER.debug("Parsed vehicle event: %s", event)
                coordinator = self.async_get_coordinator_by_vin(event.get("vin"))
                if coordinator:
                    # Runs on the paho thread: hand the event to the event loop
                    # without blocking; the loop logs any error it raises.
                    if not self._shutting_down:
                        self._hass.loop.call_soon_threadsafe(coordinator.apply_mqtt_event, event)
                else:
                    _LOGGER.debug("No coordinator found for vehicle event (vin %s)", event.get("vin"))
        except Exception:
            _LOGGER.exception("Error while handling MQTT message")

    @log_call
    async def send_mqtt_message(self, service, message, vehicle, force_token_refresh=False, action_id=None):
        # we need to refresh the token if it is expired, either here upfront or in the mqtt callback '_on_mqtt_message' in case of result_code 400
        try:
            await self.scheduled_mqtt_token_refresh(force=force_token_refresh)

            # Ensure that the MQTT client is connected
            if self._mqtt is None or not self._mqtt.is_connected():
                _LOGGER.debug("MQTT client is not connected, try to connect it")
                await self.connect_mqtt()
            if self._mqtt is None or not self._mqtt.is_connected():
                raise CommunicationError("MQTT client is not connected, cannot send command")

            customer_id = self.get_config("customer_id")
            topic = MQTT_REQ_TOPIC + customer_id + service
            # req_date carries a "Z" suffix, so it must be UTC: local time
            # here sent every command 1-2 hours in the future.
            date = datetime.now(UTC)
            if action_id is None:
                action_id = str(uuid4()).replace("-", "") + date.strftime("%Y%m%d%H%M%S%f")[:-3]
            data = json.dumps({
                "access_token": self.get_config("mqtt")["access_token"],
                "customer_id": customer_id,
                "correlation_id": action_id,
                "req_date": date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "vin": vehicle["vin"],
                "req_parameters": message
            })
            _LOGGER.debug("Publishing MQTT message to %s: %s", topic, data)
            message_info = self._mqtt.publish(topic, data, qos=MQTT_QOS, retain=False)
            if message_info.rc != mqtt.MQTT_ERR_SUCCESS:
                _LOGGER.warning("Failed to send MQTT message: %s", mqtt.error_string(message_info.rc))
                action_id = None
            return action_id
        except ConfigEntryAuthFailed:
            self.disable_remote_commands()
            await self.hass_notify("reconfigure_otp")
            _LOGGER.error("MQTT authentication error. To enable remote commands again please reconfigure the integration")
            # Re-raise so the caller can trigger Home Assistant's reauth flow.
            raise
        except CommunicationError:
            _LOGGER.warning("Could not send MQTT message for %s: MQTT client is not connected", service)
            raise
        except Exception:
            _LOGGER.exception("Unexpected error during MQTT message sending")
            raise

    @log_call
    async def send_abrp_data(self, params):
        params["api_key"] = ABRP_API_KEY
        _LOGGER.debug("ABRP request params: %s", params)
        try:
            abrp_request = await self.make_http_request(ABRP_URL, "POST", None, params)
            _LOGGER.debug("ABRP response: %s", abrp_request)
            if "status" not in abrp_request or abrp_request["status"] != "ok":
                _LOGGER.warning("Unexpected ABRP response: %s", abrp_request)
        except Exception as e:
            _LOGGER.warning("Failed to send ABRP data: %s", e)
