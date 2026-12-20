import logging
import os
import voluptuous as vol
from datetime import timedelta
from uuid import uuid4

from homeassistant.config_entries import ( ConfigFlow, SOURCE_REAUTH, SOURCE_RECONFIGURE )
from homeassistant.helpers.selector import selector
from homeassistant.helpers import translation
from py_uconnect import BRANDS as UCONNECT_BRANDS, AuthenticationError as UconnectAuthError
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_EMAIL
)

from .utils import extract_oauth_code, get_datetime, log_call
from .client.psa.client import StellantisOauth
from .client.leapmotor.client import LeapmotorVehicles
from .client.leapmotor.api import LeapmotorAuthError, LeapmotorCertificateError
from .client.uconnect.client import UconnectVehicles
from .client.ssdp.client import SsdpVehicles
from stellantis_ssdp import AuthenticationError as SsdpAuthError, RemoteAuthenticationError as SsdpRemoteAuthError
from .const import (
    DOMAIN,
    INTEGRATION_VERSION,
    FIELD_MOBILE_APP,
    FIELD_COUNTRY_CODE,
    FIELD_OAUTH_MANUAL_MODE,
    FIELD_OAUTH_CODE,
    FIELD_OAUTH_CODE_URL,
    FIELD_AUTO_LOGIN,
    FIELD_REMOTE_COMMANDS,
    FIELD_SMS_CODE,
    FIELD_PIN_CODE,
    FIELD_NOTIFICATIONS,
    FIELD_ANONYMIZE_LOGS,
    FIELD_MQTT_LIVE_UPDATES,
    FIELD_RECONFIGURE,
    FIELD_CLIENT,
    TRANSLATION_PLACEHOLDERS
)

from .client.ssdp.const import (
    CLIENT_SSDP,
    MOBILE_APPS as SSDP_MOBILE_APPS,
    FIELD_STATE as FIELD_SSDP_STATE,
    FIELD_SMS_CODE as FIELD_SSDP_SMS_CODE
)

from .client.uconnect.const import (
    CLIENT_UCONNECT,
    MOBILE_APP as UCONNECT_MOBILE_APP,
    FIELD_BRAND as FIELD_UCONNECT_BRAND
)

from .client.leapmotor.const import (
    CLIENT_LEAPMOTOR,
    MOBILE_APP as LEAPMOTOR_MOBILE_APP,
    FIELD_DEVICE_ID
)

from .client.psa.const import (
    MOBILE_APPS,
    MQTT_REFRESH_TOKEN_TTL,
    OAUTH_CODE_URL,
    OTP_FILENAME
)

_LOGGER = logging.getLogger(__name__)

def _mobile_app_options():
    """ Every app, each "2.0" app of a brand right after its older one. """
    options = []
    for app in MOBILE_APPS:
        options.append(app)
        if f"{app} 2.0" in SSDP_MOBILE_APPS:
            options.append(f"{app} 2.0")
    options += [app for app in SSDP_MOBILE_APPS if app not in options]
    return options + [LEAPMOTOR_MOBILE_APP, UCONNECT_MOBILE_APP]

MOBILE_APP_OPTIONS = _mobile_app_options()

MOBILE_APP_SCHEMA = vol.Schema({
    vol.Required(FIELD_MOBILE_APP): selector({ "select": { "options": MOBILE_APP_OPTIONS, "mode": "dropdown", "translation_key": FIELD_MOBILE_APP } })
})

def COUNTRY_SCHEMA(mobile_app):
    return vol.Schema({
        vol.Required(FIELD_COUNTRY_CODE): selector({ "select": { "options": list(MOBILE_APPS[mobile_app]["configs"]), "mode": "dropdown", "translation_key": FIELD_COUNTRY_CODE } })
    })

OAUTH_MODE_SCHEMA = vol.Schema({
        vol.Required(FIELD_OAUTH_MANUAL_MODE, default=False): bool
})

OAUTH_MANUAL_SCHEMA = vol.Schema({
    vol.Required(FIELD_OAUTH_CODE): str
})

def OAUTH_REMOTE_SCHEMA(default_oauth_code_url=None, default_email=None, default_auto_login=False, default_password=None):
    return vol.Schema({
        vol.Required(CONF_EMAIL, default=default_email) if default_email else vol.Required(CONF_EMAIL): str,
        # Pre-filled only with a password the user already chose to store.
        vol.Required(CONF_PASSWORD, default=default_password) if default_password else vol.Required(CONF_PASSWORD): str,
        vol.Optional(FIELD_OAUTH_CODE_URL, default=default_oauth_code_url or OAUTH_CODE_URL): str,
        # Store the credentials so the integration logs in again on its own
        # when Stellantis rejects the refresh token.
        vol.Optional(FIELD_AUTO_LOGIN, default=default_auto_login): bool
    })

def OTP_CONFIGURE_SCHEMA(default_remote_commands=False):
    return vol.Schema({
        vol.Required(FIELD_REMOTE_COMMANDS, default=default_remote_commands): bool
    })

def SSDP_SCHEMA(default_email=None):
    return vol.Schema({
        vol.Required(CONF_EMAIL, default=default_email) if default_email else vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        # Without the vehicle PIN the vehicle is read-only.
        vol.Optional(FIELD_PIN_CODE): str
    })

SSDP_SMS_SCHEMA = vol.Schema({
    # Left empty, the vehicle stays read-only.
    vol.Optional(FIELD_SSDP_SMS_CODE): str
})

def UCONNECT_SCHEMA(defaults=None):
    defaults = defaults or {}
    def required(key):
        return vol.Required(key, default=defaults[key]) if defaults.get(key) else vol.Required(key)
    return vol.Schema({
        # Brand and region of the official app the account belongs to.
        required(FIELD_UCONNECT_BRAND): selector({ "select": { "options": sorted(brand.lower() for brand in UCONNECT_BRANDS), "mode": "dropdown", "translation_key": FIELD_UCONNECT_BRAND } }),
        required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        # Without the vehicle PIN the vehicle is read-only.
        vol.Optional(FIELD_PIN_CODE): str
    })

def LEAPMOTOR_SCHEMA(default_email=None):
    return vol.Schema({
        vol.Required(CONF_EMAIL, default=default_email) if default_email else vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        # Without the vehicle PIN the vehicle is read-only.
        vol.Optional(FIELD_PIN_CODE): str
    })

OTP_SCHEMA = vol.Schema({
    vol.Required(FIELD_SMS_CODE): str,
    vol.Required(FIELD_PIN_CODE): str
})

def OPTIONS_SCHEMA(reconfig=None):
    defaults = {
        FIELD_NOTIFICATIONS: True,
        FIELD_ANONYMIZE_LOGS: True,
        FIELD_MQTT_LIVE_UPDATES: True
    }
    if reconfig:
        defaults.update(reconfig)
    schema = {
        vol.Required(FIELD_NOTIFICATIONS, default=defaults[FIELD_NOTIFICATIONS]): bool,
        vol.Required(FIELD_ANONYMIZE_LOGS, default=defaults[FIELD_ANONYMIZE_LOGS]): bool
    }
    # MQTT events only arrive with remote commands; entries without the key
    # have them enabled (see StellantisVehicles.remote_commands). Leapmotor
    # has no live channel at all.
    if defaults.get(FIELD_REMOTE_COMMANDS) is not False and defaults.get(FIELD_CLIENT) not in (CLIENT_LEAPMOTOR, CLIENT_UCONNECT, CLIENT_SSDP):
        schema[vol.Required(FIELD_MQTT_LIVE_UPDATES, default=defaults[FIELD_MQTT_LIVE_UPDATES])] = bool
    return vol.Schema(schema)

RECONFIGURE_SCHEMA = vol.Schema({
    vol.Required(FIELD_RECONFIGURE): selector({ "select": { "options": ['options', 'oauth', FIELD_REMOTE_COMMANDS], "translation_key": FIELD_RECONFIGURE } })
})

class StellantisVehiclesConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = INTEGRATION_VERSION

    def __init__(self) -> None:
        self.data = dict()
        self.stellantis = None
        self.stellantis_oauth_panel_exist = False
        self.vehicles = {}
        self.errors = {}
        self._translations = None
        self._enable_remote_commands = False
        # Client of a "2.0" app account between the login and the SMS steps.
        self._ssdp = None


    async def init_translations(self):
        if not self._translations:
            self._translations = await translation.async_get_translations(self.hass, self.hass.config.language, "config", {DOMAIN})


    def get_translation(self, path, default = None):
        return self._translations.get(path, default)


    def get_error_message(self, error, message = None):
        result = str(self.get_translation(f"component.stellantis_vehicles.config.error.{error}", error))
        if message:
            result = result + ": " + str(message)
        return result


    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=MOBILE_APP_SCHEMA)

        self.data.update(user_input)
        if user_input[FIELD_MOBILE_APP] == LEAPMOTOR_MOBILE_APP:
            return await self.async_step_leapmotor()
        if user_input[FIELD_MOBILE_APP] == UCONNECT_MOBILE_APP:
            return await self.async_step_uconnect()
        if user_input[FIELD_MOBILE_APP] in SSDP_MOBILE_APPS:
            return await self.async_step_ssdp()
        return await self.async_step_country()


    async def async_step_ssdp(self, user_input=None):
        """ Account of a Stellantis "2.0" app: credentials and, for remote commands, the vehicle PIN. """
        if user_input is None:
            return self.async_show_form(step_id="ssdp", data_schema=SSDP_SCHEMA(self.data.get(CONF_EMAIL)), description_placeholders={"app": self.data[FIELD_MOBILE_APP]})

        pin_code = (user_input.get(FIELD_PIN_CODE) or "").strip()
        account = {
            FIELD_CLIENT: CLIENT_SSDP,
            FIELD_MOBILE_APP: self.data[FIELD_MOBILE_APP],
            FIELD_COUNTRY_CODE: "",
            CONF_EMAIL: user_input[CONF_EMAIL].strip(),
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            FIELD_PIN_CODE: pin_code,
            FIELD_REMOTE_COMMANDS: False
        }
        ssdp = SsdpVehicles(self.hass)
        # A new login keeps the remote commands already set up (reauth, reconfigure).
        ssdp.save_config({**account, FIELD_SSDP_STATE: self.data.get(FIELD_SSDP_STATE)} if self.data.get(FIELD_SSDP_STATE) else account)
        error = None
        try:
            user_id = await ssdp.async_login()
        except SsdpAuthError as e:
            _LOGGER.debug("Stellantis login refused: %s", e)
            error = "ssdp_login"
        except Exception as e:
            _LOGGER.error("Stellantis login error: %s", e)
            error = "ssdp_connection"
        if error:
            return self.async_show_form(step_id="ssdp", data_schema=SSDP_SCHEMA(account[CONF_EMAIL]), errors={"base": error}, description_placeholders={"app": account[FIELD_MOBILE_APP]})

        # The soft token is activated with the PIN: a new PIN needs a new SMS.
        same_pin = pin_code == (self.data.get(FIELD_PIN_CODE) or "")
        self.data.update(account)
        self.data.update({"customer_id": f"SD-{user_id}", FIELD_SSDP_STATE: ssdp.state.to_dict()})
        self._ssdp = ssdp
        if pin_code and ssdp.enrolled and same_pin:
            self.data[FIELD_REMOTE_COMMANDS] = True
        elif pin_code:
            return await self.async_step_ssdp_sms()
        return await self.async_step_options()


    async def async_step_ssdp_sms(self, user_input=None):
        """ Remote commands of a "2.0" app: an SMS code activates them with the PIN. """
        if user_input is None:
            try:
                await self._ssdp.async_enroll_start()
            except Exception as e:
                _LOGGER.error("Stellantis SMS error: %s", e)
                return self.async_show_form(step_id="ssdp_sms", data_schema=SSDP_SMS_SCHEMA, errors={"base": "ssdp_sms_not_sent"})
            return self.async_show_form(step_id="ssdp_sms", data_schema=SSDP_SMS_SCHEMA)

        sms_code = (user_input.get(FIELD_SSDP_SMS_CODE) or "").strip()
        if sms_code:
            error = None
            try:
                await self._ssdp.async_enroll_finish(sms_code)
            except SsdpRemoteAuthError as e:
                _LOGGER.debug("Stellantis remote commands refused: %s", e)
                error = "ssdp_sms_code"
            except Exception as e:
                _LOGGER.error("Stellantis remote commands error: %s", e)
                error = "ssdp_connection"
            if error:
                return self.async_show_form(step_id="ssdp_sms", data_schema=SSDP_SMS_SCHEMA, errors={"base": error})
            self.data[FIELD_REMOTE_COMMANDS] = self._ssdp.enrolled
        self.data[FIELD_SSDP_STATE] = self._ssdp.state.to_dict()
        return await self.async_step_options()


    async def async_step_uconnect(self, user_input=None):
        """ Uconnect account (Fiat, Jeep, Alfa Romeo, ...): brand and region, credentials and, for remote commands, the vehicle PIN. """
        if user_input is None:
            return self.async_show_form(step_id="uconnect", data_schema=UCONNECT_SCHEMA(self.data))

        pin_code = (user_input.get(FIELD_PIN_CODE) or "").strip()
        account = {
            FIELD_CLIENT: CLIENT_UCONNECT,
            FIELD_MOBILE_APP: UCONNECT_MOBILE_APP,
            FIELD_COUNTRY_CODE: "",
            FIELD_UCONNECT_BRAND: user_input[FIELD_UCONNECT_BRAND],
            CONF_EMAIL: user_input[CONF_EMAIL].strip(),
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            FIELD_PIN_CODE: pin_code,
            FIELD_REMOTE_COMMANDS: bool(pin_code)
        }
        uconnect = UconnectVehicles(self.hass)
        uconnect.save_config(account)
        error = None
        try:
            user_id = await uconnect.async_login()
        except UconnectAuthError as e:
            _LOGGER.debug("Uconnect login refused: %s", e)
            error = "uconnect_login"
        except Exception as e:
            _LOGGER.error("Uconnect login error: %s", e)
            error = "uconnect_connection"
        if error:
            return self.async_show_form(step_id="uconnect", data_schema=UCONNECT_SCHEMA(account), errors={"base": error})

        self.data.update(account)
        self.data.update({"customer_id": f"UC-{user_id}"})
        return await self.async_step_options()


    async def async_step_leapmotor(self, user_input=None):
        """ Leapmotor account: credentials and, for remote commands, the vehicle PIN. """
        if user_input is None:
            return self.async_show_form(step_id="leapmotor", data_schema=LEAPMOTOR_SCHEMA(self.data.get(CONF_EMAIL)))

        pin_code = (user_input.get(FIELD_PIN_CODE) or "").strip()
        account = {
            FIELD_CLIENT: CLIENT_LEAPMOTOR,
            FIELD_MOBILE_APP: LEAPMOTOR_MOBILE_APP,
            FIELD_COUNTRY_CODE: "",
            CONF_EMAIL: user_input[CONF_EMAIL].strip(),
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            FIELD_PIN_CODE: pin_code,
            FIELD_REMOTE_COMMANDS: bool(pin_code),
            # The session is bound to a device id: keep the same one for good.
            FIELD_DEVICE_ID: self.data.get(FIELD_DEVICE_ID) or uuid4().hex
        }
        # The login needs the mobile app certificate: the client downloads it
        # into the Home Assistant storage folder the first time.
        leapmotor = LeapmotorVehicles(self.hass)
        leapmotor.save_config(account)
        error = None
        try:
            user_id = await leapmotor.async_login()
        except LeapmotorAuthError:
            error = "leapmotor_login"
        except LeapmotorCertificateError as e:
            _LOGGER.error("Leapmotor app certificate error: %s", e)
            error = "leapmotor_certificate"
        except Exception as e:
            _LOGGER.error("Leapmotor login error: %s", e)
            error = "leapmotor_connection"
        finally:
            await leapmotor.close_session()
        if error:
            return self.async_show_form(step_id="leapmotor", data_schema=LEAPMOTOR_SCHEMA(account[CONF_EMAIL]), errors={"base": error})

        self.data.update(account)
        self.data.update({"customer_id": f"LM-{user_id}"})
        return await self.async_step_options()


    async def async_step_country(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="country", data_schema=COUNTRY_SCHEMA(self.data[FIELD_MOBILE_APP]))

        self.data.update(user_input)
        return await self.async_step_oauth_mode()


    async def async_step_oauth_mode(self, user_input=None):
        if user_input is None:
            errors = self.errors
            self.errors = {}
            return self.async_show_form(step_id="oauth_mode", data_schema=OAUTH_MODE_SCHEMA, errors=errors)

        await self.init_translations()
        self.stellantis = StellantisOauth(self.hass)
        self.stellantis.set_mobile_app(self.data[FIELD_MOBILE_APP], self.data[FIELD_COUNTRY_CODE])

        if user_input[FIELD_OAUTH_MANUAL_MODE]:
            return await self.async_step_oauth_manual()

        return await self.async_step_oauth_remote()


    async def async_step_oauth_remote(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="oauth_remote", data_schema=OAUTH_REMOTE_SCHEMA(self.data.get(FIELD_OAUTH_CODE_URL), self.data.get(CONF_EMAIL), bool(self.data.get(FIELD_AUTO_LOGIN)), self.data.get(CONF_PASSWORD) if self.data.get(FIELD_AUTO_LOGIN) else None), description_placeholders=TRANSLATION_PLACEHOLDERS)

        try:
            code_request = await self.stellantis.get_oauth_code(user_input[CONF_EMAIL], user_input[CONF_PASSWORD], user_input.get(FIELD_OAUTH_CODE_URL, OAUTH_CODE_URL))
        except Exception as e:
            message = self.get_error_message("get_oauth_code", e)
            if self.source == SOURCE_RECONFIGURE:
                return self.async_abort(reason=message)
            self.errors[FIELD_OAUTH_MANUAL_MODE] = message
            await self.stellantis.hass_notify("get_oauth_code")
            return await self.async_step_oauth_mode()

        self.data.update({FIELD_OAUTH_CODE_URL: user_input.get(FIELD_OAUTH_CODE_URL, OAUTH_CODE_URL)})
        if user_input.get(FIELD_AUTO_LOGIN):
            self.data.update({FIELD_AUTO_LOGIN: True, CONF_EMAIL: user_input[CONF_EMAIL], CONF_PASSWORD: user_input[CONF_PASSWORD]})
        elif FIELD_AUTO_LOGIN in self.data:
            # Turned off: forget the stored credentials (data_updates merges,
            # so the keys are overwritten rather than removed).
            self.data.update({FIELD_AUTO_LOGIN: False, CONF_EMAIL: None, CONF_PASSWORD: None})
        self.stellantis.save_config({"oauth_code": code_request["code"]})
        return await self.async_step_get_access_token()


    async def async_step_oauth_manual(self, user_input=None):
        if user_input is None:
            errors = self.errors
            self.errors = {}
            oauth_link = f"[{self.data[FIELD_MOBILE_APP]}]({self.stellantis.get_oauth_url()})"
            oauth_label = self.get_translation("component.stellantis_vehicles.config.step.oauth_manual.data.oauth_code").replace(" ", "_").upper()
            oauth_devtools = f"\n\n>***://oauth2redirect...?code=`{oauth_label}`&scope=openid..."
            return self.async_show_form(step_id="oauth_manual", data_schema=OAUTH_MANUAL_SCHEMA, description_placeholders={"oauth_link": oauth_link, "oauth_label": oauth_label, "oauth_devtools": oauth_devtools}, errors=errors)

        self.stellantis.save_config({"oauth_code": extract_oauth_code(user_input[FIELD_OAUTH_CODE])})
        return await self.async_step_get_access_token()


    async def async_step_get_access_token(self, user_input=None):
        if user_input is None:
            try:
                token_request = await self.stellantis.get_access_token()
            except Exception as e:
                message = self.get_error_message("get_access_token", e)
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_abort(reason=message)
                self.errors[FIELD_OAUTH_MANUAL_MODE] = message
                await self.stellantis.hass_notify("access_token_error")
                return await self.async_step_oauth_mode()

            oauth = {"oauth": {
                "access_token": token_request["access_token"],
                "refresh_token": token_request["refresh_token"],
                "expires_in": (get_datetime() + timedelta(0, int(token_request["expires_in"]))).isoformat()
            }}
            self.data.update(oauth)
            self.stellantis.save_config(oauth)
            # Default to the account's current setting (e.g. on reauth/reconfigure)
            # instead of always showing the box unchecked, which would otherwise
            # silently turn remote commands off for an account that already has
            # them enabled if the form is submitted as-is.
            default_remote_commands = self.data.get(FIELD_REMOTE_COMMANDS, False)
            return self.async_show_form(step_id="get_access_token", data_schema=OTP_CONFIGURE_SCHEMA(default_remote_commands))

        self.data.update({FIELD_REMOTE_COMMANDS: user_input[FIELD_REMOTE_COMMANDS]})
        self.stellantis.save_config({FIELD_REMOTE_COMMANDS: self.data[FIELD_REMOTE_COMMANDS]})

        if self.source == SOURCE_RECONFIGURE:
            return await self.async_step_final()
        elif self.data[FIELD_REMOTE_COMMANDS]:
            return await self.async_step_otp()
        else:
            # Only fabricate a synthetic id on first setup - reauth already
            # carried the account's existing one (real or synthetic) into
            # self.data, and generating a new one here would needlessly orphan
            # the vehicle image cache on every reauth.
            if "customer_id" not in self.data:
                self.data.update({"customer_id": "MN-" + str(uuid4()).replace("-", "")[:16]})
            return await self.async_step_options()


    async def async_step_otp(self, user_input=None):
        if user_input is None:
            try:
                user_info_request = await self.stellantis.get_user_info()
            except Exception as e:
                message = self.get_error_message("get_user_info", e)
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_abort(reason=message)
                self.errors[FIELD_OAUTH_MANUAL_MODE] = message
                return await self.async_step_oauth_mode()

            if not user_info_request or "customer" not in user_info_request[0]:
                message = self.get_error_message("missing_user_info")
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_abort(reason=message)
                self.errors[FIELD_OAUTH_MANUAL_MODE] = message
                return await self.async_step_oauth_mode()

            self.data.update({"customer_id": user_info_request[0]["customer"]})
            self.stellantis.save_config({"customer_id": self.data["customer_id"]})

            # The account already activated an OTP here: try it before asking
            # Stellantis for a new SMS, which registers one more device on the
            # account (they are limited, see NOKMAXNBTOOLS).
            otp_token_request = await self._mqtt_token_from_existing_otp()
            if otp_token_request is not None:
                return await self._async_otp_done(otp_token_request)

            try:
                await self.stellantis.get_otp_sms()
            except Exception as e:
                message = self.get_error_message("get_otp_sms", e)
                await self.stellantis.hass_notify("otp_error")
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_abort(reason=message)
                self.errors[FIELD_OAUTH_MANUAL_MODE] = message
                return await self.async_step_oauth_mode()

            return self.async_show_form(step_id="otp", data_schema=OTP_SCHEMA)

        try:
            await self.hass.async_add_executor_job(self.stellantis.new_otp, user_input[FIELD_SMS_CODE], user_input[FIELD_PIN_CODE])
            otp_token_request = await self.stellantis.get_mqtt_access_token()
        except Exception as e:
            message = self.get_error_message("get_mqtt_access_token_" + str(e).lower().replace(":", "_"), e)
            await self.stellantis.hass_notify("otp_error")
            if not message:
                message = self.get_error_message("get_mqtt_access_token", e)
            if self.source == SOURCE_RECONFIGURE:
                return self.async_abort(reason=message)
            self.errors[FIELD_OAUTH_MANUAL_MODE] = message
            return await self.async_step_oauth_mode()

        return await self._async_otp_done(otp_token_request)


    async def _mqtt_token_from_existing_otp(self):
        """ MQTT tokens from the OTP file already on disk, or None to go through the SMS. """
        otp_file_path = self.hass.config.path(".storage", DOMAIN, OTP_FILENAME.replace("{#customer_id#}", str(self.data["customer_id"])))
        if not await self.hass.async_add_executor_job(os.path.isfile, otp_file_path):
            return None
        try:
            otp_token_request = await self.stellantis.get_mqtt_access_token()
        except Exception as e:
            _LOGGER.info("The existing OTP could not be used, asking for a new SMS: %s", e)
            otp_token_request = None
        if not isinstance(otp_token_request, dict) or "access_token" not in otp_token_request or "refresh_token" not in otp_token_request:
            # Do not keep an OTP object that did not work: the SMS step builds a new one.
            self.stellantis.otp = None
            return None
        _LOGGER.info("Remote commands enabled with the existing OTP, no SMS needed")
        return otp_token_request


    async def _async_otp_done(self, otp_token_request):
        self.data.update({"mqtt": {
            "access_token": otp_token_request["access_token"],
            "refresh_token": otp_token_request["refresh_token"],
            "expires_in": (get_datetime() + timedelta(0, int(otp_token_request["expires_in"]))).isoformat(),
            # The refresh token seems to be valid for 7 days, so we need to get a new one from time to time.
            "refresh_token_expires_at": (get_datetime() + timedelta(minutes=int(MQTT_REFRESH_TOKEN_TTL))).isoformat()
        }})

        if self.source == SOURCE_RECONFIGURE:
            self._enable_remote_commands = True
            return await self.async_step_final()
        else:
            return await self.async_step_options()


    async def async_step_options(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="options", data_schema=OPTIONS_SCHEMA(self.data))

        self.data.update(user_input)
        return await self.async_step_final()


    async def async_step_final(self, user_input=None):
        unique_id = f"{str(self.data["customer_id"])}_{str(self.data["mobile_app"])}_{str(self.data["country_code"])}"

        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data_updates=self.data, reload_even_if_entry_is_unchanged=False)
        if self.source == SOURCE_RECONFIGURE:
            if self._get_reconfigure_entry().unique_id != unique_id:
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
            if self._enable_remote_commands:
                self.data.update({FIELD_REMOTE_COMMANDS: True})
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data_updates=self.data, reload_even_if_entry_is_unchanged=False, unique_id=unique_id)

        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=self.data[FIELD_MOBILE_APP], data=self.data)


    async def async_step_reconfigure(self, user_input=None):
        if self._get_reconfigure_entry().data.get(FIELD_CLIENT) == CLIENT_LEAPMOTOR:
            # One form covers it all: credentials, vehicle PIN, then the options.
            self.data = dict(self._get_reconfigure_entry().data)
            return await self.async_step_leapmotor()
        if self._get_reconfigure_entry().data.get(FIELD_CLIENT) == CLIENT_UCONNECT:
            self.data = dict(self._get_reconfigure_entry().data)
            return await self.async_step_uconnect()
        if self._get_reconfigure_entry().data.get(FIELD_CLIENT) == CLIENT_SSDP:
            self.data = dict(self._get_reconfigure_entry().data)
            return await self.async_step_ssdp()

        if user_input is None:
            return self.async_show_form(step_id="reconfigure", data_schema=RECONFIGURE_SCHEMA)

        await self.init_translations()
        # ConfigEntry.runtime_data is only a type annotation, not a real
        # attribute with a default: HA deletes it on unload and never sets it
        # before the first successful setup, so a plain `.runtime_data` here
        # can raise AttributeError instead of just being None.
        self.stellantis = getattr(self._get_reconfigure_entry(), "runtime_data", None)
        if self.stellantis is None:
            # Setup failed and is being retried (e.g. a Stellantis backend
            # outage), so there is nothing to reconfigure yet.
            return self.async_abort(reason=self.get_error_message("not_loaded"))
        self.data = dict(self.stellantis._entry.data)

        if user_input[FIELD_RECONFIGURE] == FIELD_REMOTE_COMMANDS:
            self.stellantis.disable_remote_commands()
            return await self.async_step_otp()
        elif user_input[FIELD_RECONFIGURE] == "oauth":
            return await self.async_step_oauth_mode()
        else:
            return await self.async_step_options()


    @log_call
    async def async_step_reauth(self, entry_data):
        if entry_data.get(FIELD_CLIENT) == CLIENT_LEAPMOTOR:
            self.data = dict(entry_data)
            return await self.async_step_leapmotor()
        if entry_data.get(FIELD_CLIENT) == CLIENT_UCONNECT:
            self.data = dict(entry_data)
            return await self.async_step_uconnect()
        if entry_data.get(FIELD_CLIENT) == CLIENT_SSDP:
            self.data = dict(entry_data)
            return await self.async_step_ssdp()

        self.data.update({FIELD_MOBILE_APP: entry_data[FIELD_MOBILE_APP], FIELD_COUNTRY_CODE: entry_data[FIELD_COUNTRY_CODE]})
        if FIELD_OAUTH_CODE_URL in entry_data:
            self.data.update({FIELD_OAUTH_CODE_URL: entry_data[FIELD_OAUTH_CODE_URL]})
        # Pre-fill the login form; the password only when it was stored for
        # the automatic login (the user opted in to keeping it).
        if FIELD_AUTO_LOGIN in entry_data:
            self.data.update({FIELD_AUTO_LOGIN: entry_data[FIELD_AUTO_LOGIN], CONF_EMAIL: entry_data.get(CONF_EMAIL)})
            if entry_data[FIELD_AUTO_LOGIN] and entry_data.get(CONF_PASSWORD):
                self.data[CONF_PASSWORD] = entry_data[CONF_PASSWORD]
        # Carried over so a plain reauth (just refreshing the OAuth token) can't
        # silently disable remote commands or replace the account's real
        # customer_id with a freshly generated one - both get merged back onto
        # the entry in async_step_final via data_updates.
        if FIELD_REMOTE_COMMANDS in entry_data:
            self.data.update({FIELD_REMOTE_COMMANDS: entry_data[FIELD_REMOTE_COMMANDS]})
        if "customer_id" in entry_data:
            self.data.update({"customer_id": entry_data["customer_id"]})
        # Reauth also passes through the options form, which would otherwise
        # show (and on submit save) the defaults instead of the current choices.
        for key in (FIELD_NOTIFICATIONS, FIELD_ANONYMIZE_LOGS, FIELD_MQTT_LIVE_UPDATES):
            if key in entry_data:
                self.data[key] = entry_data[key]
        return await self.async_step_reauth_confirm()


    async def async_step_reauth_confirm(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")

        return await self.async_step_oauth_mode()
