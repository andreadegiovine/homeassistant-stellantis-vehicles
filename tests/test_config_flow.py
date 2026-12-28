"""Config flow of every client: new entries, reauthentication and reconfiguration."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stellantis_vehicles.client.psa.client import StellantisVehicles
from custom_components.stellantis_vehicles.const import DOMAIN, INTEGRATION_VERSION

from . import uconnect_fakes as uc
from .leapmotor_fakes import FakeCloud as LeapmotorCloud, make_certificate
from . import ssdp_fakes as sd
from .psa_fakes import Stellantis

PSA_OAUTH = "custom_components.stellantis_vehicles.config_flow.StellantisOauth"


@pytest.fixture(autouse=True)
def no_setup(hass):
    """Entries are only created here: their setup is tested elsewhere."""
    hass.config.components.update({"frontend", "http", "webhook"})
    with patch("custom_components.stellantis_vehicles.async_setup_entry", AsyncMock(return_value=True)), \
         patch("custom_components.stellantis_vehicles.async_unload_entry", AsyncMock(return_value=True)):
        yield


@pytest.fixture(autouse=True)
def psa(hass):
    server = Stellantis()

    def start_session(self):
        self._session = server

    with patch(f"{PSA_OAUTH}.start_session", start_session):
        yield server


@pytest.fixture
def uconnect(hass):
    cloud = uc.FakeCloud()
    with patch("custom_components.stellantis_vehicles.client.uconnect.client.Client", cloud.client_class):
        yield cloud


@pytest.fixture
def leapmotor(hass):
    from custom_components.stellantis_vehicles.client.leapmotor.client import LeapmotorVehicles
    cloud = LeapmotorCloud()

    def start_session(self):
        self._session = cloud

    with patch.object(LeapmotorVehicles, "start_session", start_session), \
         patch("custom_components.stellantis_vehicles.client.leapmotor.client.async_ensure_app_certificate", return_value=make_certificate()[:2]):
        yield cloud


async def _start(hass, mobile_app):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"mobile_app": mobile_app})


async def _configure(hass, result, data):
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


OPTIONS = {"notifications": True, "anonymize_logs": True}


async def test_every_app_is_offered(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    options = result["data_schema"].schema["mobile_app"].config["options"]
    assert options == ["MyPeugeot", "MyPeugeot 2.0", "MyCitroen", "MyCitroen 2.0", "MyDS", "MyOpel", "MyOpel 2.0",
                       "MyVauxhall", "MyVauxhall 2.0", "MyLancia", "Jeep 2.0", "Leapmotor", "Uconnect"]


# -- PSA (unchanged flow) -------------------------------------------------------

async def test_psa_flow_creates_an_entry_without_a_client_key(hass):
    with patch(f"{PSA_OAUTH}.get_oauth_code", AsyncMock(return_value={"code": "abc"})) as code, \
         patch(f"{PSA_OAUTH}.get_access_token", AsyncMock(return_value={"access_token": "at", "refresh_token": "rt", "expires_in": 3600})):
        result = await _start(hass, "MyPeugeot")
        assert result["step_id"] == "country"
        result = await _configure(hass, result, {"country_code": "IT"})
        assert result["step_id"] == "oauth_mode"
        result = await _configure(hass, result, {"oauth_manual_mode": False})
        assert result["step_id"] == "oauth_remote"
        result = await _configure(hass, result, {"email": "user@example.com", "password": "secret"})
        assert code.await_args.args[:2] == ("user@example.com", "secret")
        assert result["step_id"] == "get_access_token"
        result = await _configure(hass, result, {"remote_commands": False})
        assert result["step_id"] == "options"
        result = await _configure(hass, result, OPTIONS)
    assert result["type"] == "create_entry"
    data = result["data"]
    # PSA entries keep their layout: no client key, PSA is the default.
    assert "client" not in data
    assert (data["mobile_app"], data["country_code"], data["remote_commands"]) == ("MyPeugeot", "IT", False)
    assert data["oauth"]["access_token"] == "at" and data["customer_id"].startswith("MN-")


async def test_psa_reauth_asks_for_a_new_login(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id="AP-1_MyPeugeot_IT", data={
        "mobile_app": "MyPeugeot", "country_code": "IT", "customer_id": "AP-1", "remote_commands": True,
        "oauth": {"access_token": "a", "refresh_token": "r", "expires_in": (dt_util.utcnow() + timedelta(hours=1)).isoformat()}})
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await _configure(hass, result, {})
    assert result["step_id"] == "oauth_mode"


async def test_psa_reconfigure_offers_its_menu(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id="AP-1_MyPeugeot_IT", data={"mobile_app": "MyPeugeot", "country_code": "IT", "customer_id": "AP-1"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    assert "reconfigure" in result["data_schema"].schema


def _psa_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id="AP-1_MyCitroen_NL", data={
        "mobile_app": "MyCitroen", "country_code": "NL", "customer_id": "AP-1", "remote_commands": False,
        "oauth": {"access_token": "a0", "refresh_token": "r0", "expires_in": dt_util.utcnow().isoformat()}, **OPTIONS})
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("manual", [False, True])
async def test_psa_reauth_reports_an_outage_instead_of_asking_to_sign_in(hass, psa, manual):
    result = await _psa_entry(hass).start_reauth_flow(hass)
    result = await _configure(hass, result, {})
    psa.login = 503
    result = await _configure(hass, result, {"oauth_manual_mode": manual})
    assert result["step_id"] == "oauth_mode"
    assert "signing in again will not help" in result["errors"]["oauth_manual_mode"]
    assert "HTTP 503" in result["errors"]["oauth_manual_mode"]
    assert psa.token_requests == 0

    # Back up: the same form goes on to the sign-in.
    psa.login = 200
    result = await _configure(hass, result, {"oauth_manual_mode": manual})
    assert result["step_id"] == ("oauth_manual" if manual else "oauth_remote")


async def test_psa_reconfigure_stops_during_an_outage(hass, psa):
    entry = _psa_entry(hass)
    entry.runtime_data = SimpleNamespace(_entry=entry)
    psa.login = 503
    result = await entry.start_reconfigure_flow(hass)
    result = await _configure(hass, result, {"reconfigure": "oauth"})
    result = await _configure(hass, result, {"oauth_manual_mode": False})
    assert result["type"] == "abort"
    assert "HTTP 503" in result["reason"]


def _loaded_psa_entry(hass):
    entry = _psa_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "remote_commands": True})
    entry.runtime_data = StellantisVehicles(hass)
    entry.runtime_data.save_config(dict(entry.data))
    entry.runtime_data.set_entry(entry)
    return entry


async def test_psa_reconfigure_keeps_remote_commands_during_an_outage(hass, psa):
    entry = _loaded_psa_entry(hass)
    psa.login = 503
    result = await entry.start_reconfigure_flow(hass)
    result = await _configure(hass, result, {"reconfigure": "remote_commands"})
    assert result["type"] == "abort"
    assert "signing in again will not help" in result["reason"]
    assert entry.data["remote_commands"] is True
    assert psa.token_requests == 0


async def test_psa_reconfigure_reports_an_outage_while_the_setup_is_retried(hass, psa):
    entry = _loaded_psa_entry(hass)
    client = entry.runtime_data
    psa.login = 503
    await client.scheduled_oauth_token_refresh()
    await client.async_shutdown()
    del entry.runtime_data
    result = await entry.start_reconfigure_flow(hass)
    result = await _configure(hass, result, {"reconfigure": "oauth"})
    assert result["type"] == "abort"
    assert "HTTP 503" in result["reason"]


async def test_psa_reconfigure_resumes_token_requests_when_the_login_service_is_back(hass, psa):
    entry = _loaded_psa_entry(hass)
    client = entry.runtime_data
    psa.login = 503
    await client.scheduled_oauth_token_refresh()
    psa.login = 200
    result = await entry.start_reconfigure_flow(hass)
    with patch.object(client, "get_user_info", AsyncMock(return_value=[{"customer": "AP-1"}])), patch.object(client, "get_otp_sms", AsyncMock()):
        result = await _configure(hass, result, {"reconfigure": "remote_commands"})
    assert result["step_id"] == "otp"
    assert psa.token_requests == 2
    # The flow ends by saving its copy of the entry data.
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert flow.data["oauth"]["access_token"] == entry.data["oauth"]["access_token"] == "a1"
    client.reset_scheduled_tokens()


async def test_psa_reauth_reports_an_outage_of_closed_connections(hass, psa):
    entry = _loaded_psa_entry(hass)
    psa.login = aiohttp.ServerDisconnectedError()
    for _ in range(3):
        await entry.runtime_data.scheduled_oauth_token_refresh()
    entry.runtime_data.reset_scheduled_tokens()
    result = await entry.start_reauth_flow(hass)
    result = await _configure(hass, result, {})
    result = await _configure(hass, result, {"oauth_manual_mode": True})
    assert result["step_id"] == "oauth_mode"
    assert "3 connection failures in a row" in result["errors"]["oauth_manual_mode"]
    assert psa.token_requests == 3


async def test_psa_sign_in_goes_on_after_one_closed_connection(hass, psa):
    result = await _psa_entry(hass).start_reauth_flow(hass)
    result = await _configure(hass, result, {})
    psa.login = aiohttp.ServerDisconnectedError()
    result = await _configure(hass, result, {"oauth_manual_mode": False})
    assert result["step_id"] == "oauth_remote"


# -- Uconnect -------------------------------------------------------------------

async def test_uconnect_flow_creates_an_entry(hass, uconnect):
    result = await _start(hass, "Uconnect")
    assert result["step_id"] == "uconnect"
    assert len(result["data_schema"].schema["uconnect_brand"].config["options"]) == 20

    result = await _configure(hass, result, {"uconnect_brand": "jeep_eu", "email": uc.EMAIL, "password": "wrong", "pin_code": uc.PIN})
    assert result["errors"] == {"base": "uconnect_login"}

    result = await _configure(hass, result, {"uconnect_brand": "jeep_eu", "email": f" {uc.EMAIL} ", "password": uc.PASSWORD, "pin_code": f" {uc.PIN} "})
    assert uconnect.brand.name == "JEEP_EU"
    assert result["step_id"] == "options"
    assert "mqtt_live_updates" not in [str(key) for key in result["data_schema"].schema]
    result = await _configure(hass, result, OPTIONS)
    assert result["type"] == "create_entry"
    data = result["data"]
    assert (data["client"], data["mobile_app"], data["uconnect_brand"], data["email"], data["pin_code"], data["remote_commands"]) == ("uconnect", "Uconnect", "jeep_eu", uc.EMAIL, uc.PIN, True)
    assert data["customer_id"] == f"UC-{uc.UID}"
    assert result["result"].unique_id == f"UC-{uc.UID}_Uconnect_"

    # The same account cannot be added twice.
    result = await _start(hass, "Uconnect")
    result = await _configure(hass, result, {"uconnect_brand": "jeep_eu", "email": uc.EMAIL, "password": uc.PASSWORD})
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "already_configured")


async def test_uconnect_without_pin_and_with_the_cloud_down(hass, uconnect):
    uconnect.down = True
    result = await _start(hass, "Uconnect")
    result = await _configure(hass, result, {"uconnect_brand": "fiat_us", "email": uc.EMAIL, "password": uc.PASSWORD})
    assert result["errors"] == {"base": "uconnect_connection"}
    # The brand chosen is kept in the form shown again.
    assert result["data_schema"]({"email": uc.EMAIL, "password": "x"})["uconnect_brand"] == "fiat_us"

    uconnect.down = False
    result = await _configure(hass, result, {"uconnect_brand": "fiat_us", "email": uc.EMAIL, "password": uc.PASSWORD})
    result = await _configure(hass, result, OPTIONS)
    assert (result["data"]["pin_code"], result["data"]["remote_commands"]) == ("", False)


def _uconnect_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id=f"UC-{uc.UID}_Uconnect_", data={
        "client": "uconnect", "mobile_app": "Uconnect", "country_code": "", "customer_id": f"UC-{uc.UID}",
        "uconnect_brand": "fiat_eu", "email": uc.EMAIL, "password": uc.PASSWORD, "pin_code": "", "remote_commands": False, **OPTIONS})
    entry.add_to_hass(hass)
    return entry


async def test_uconnect_reconfigure_adds_the_pin(hass, uconnect):
    entry = _uconnect_entry(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "uconnect"
    defaults = result["data_schema"]({"password": uc.PASSWORD})
    assert (defaults["uconnect_brand"], defaults["email"]) == ("fiat_eu", uc.EMAIL)
    result = await _configure(hass, result, {"uconnect_brand": "fiat_eu", "email": uc.EMAIL, "password": uc.PASSWORD, "pin_code": uc.PIN})
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert (entry.data["pin_code"], entry.data["remote_commands"]) == (uc.PIN, True)


async def test_uconnect_reauth(hass, uconnect):
    entry = _uconnect_entry(hass)
    uconnect.password = "new-password"
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "uconnect"
    result = await _configure(hass, result, {"uconnect_brand": "fiat_eu", "email": uc.EMAIL, "password": "new-password"})
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "reauth_successful")
    assert entry.data["password"] == "new-password"


# -- Leapmotor ------------------------------------------------------------------

async def test_leapmotor_reconfigure_keeps_the_device_id(hass, leapmotor):
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id="LM-424242_Leapmotor_", data={
        "client": "leapmotor", "mobile_app": "Leapmotor", "country_code": "", "customer_id": "LM-424242",
        "email": "user@example.com", "password": "secret", "pin_code": "", "remote_commands": False, "device_id": "login-device", **OPTIONS})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "leapmotor"
    result = await _configure(hass, result, {"email": "user@example.com", "password": "secret", "pin_code": "1234"})
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert (entry.data["pin_code"], entry.data["remote_commands"], entry.data["device_id"]) == ("1234", True, "login-device")


# -- Stellantis "2.0" apps (SSDP) ------------------------------------------------

@pytest.fixture
def ssdp(hass):
    cloud = sd.FakeCloud()
    with patch("custom_components.stellantis_vehicles.client.ssdp.client.Client", cloud.client_class), \
         patch("custom_components.stellantis_vehicles.client.ssdp.client.password_login", cloud.password_login):
        yield cloud


async def test_ssdp_flow_sets_up_remote_commands_with_the_sms(hass, ssdp):
    result = await _start(hass, "MyOpel 2.0")
    assert (result["step_id"], result["description_placeholders"]) == ("ssdp", {"app": "MyOpel 2.0"})

    result = await _configure(hass, result, {"email": sd.EMAIL, "password": "wrong", "pin_code": sd.PIN})
    assert result["errors"] == {"base": "ssdp_login"}

    result = await _configure(hass, result, {"email": f" {sd.EMAIL} ", "password": sd.PASSWORD, "pin_code": f" {sd.PIN} "})
    assert ssdp.brand.name == "OPEL_EU"
    assert (result["step_id"], ssdp.sms_sent) == ("ssdp_sms", 1)

    result = await _configure(hass, result, {"sms_code": "000000"})
    assert result["errors"] == {"base": "ssdp_sms_code"}
    result = await _configure(hass, result, {"sms_code": sd.SMS_CODE})
    assert result["step_id"] == "options"
    assert "mqtt_live_updates" not in [str(key) for key in result["data_schema"].schema]
    result = await _configure(hass, result, OPTIONS)
    assert result["type"] == "create_entry"
    data = result["data"]
    assert (data["client"], data["mobile_app"], data["email"], data["pin_code"], data["remote_commands"]) == ("ssdp", "MyOpel 2.0", sd.EMAIL, sd.PIN, True)
    assert data["customer_id"] == f"SD-{sd.USER_ID}"
    assert data["ssdp_state"]["soft_token"]["id"] == "device-1"
    assert result["result"].unique_id == f"SD-{sd.USER_ID}_MyOpel 2.0_"


@pytest.mark.parametrize("pin", ["", sd.PIN])
async def test_ssdp_flow_read_only(hass, ssdp, pin):
    """Without a PIN, or with the SMS code left empty, the vehicle is read-only."""
    result = await _start(hass, "Jeep 2.0")
    result = await _configure(hass, result, {"email": sd.EMAIL, "password": sd.PASSWORD, "pin_code": pin})
    if pin:
        assert result["step_id"] == "ssdp_sms"
        result = await _configure(hass, result, {})
    assert result["step_id"] == "options"
    result = await _configure(hass, result, OPTIONS)
    assert (result["data"]["remote_commands"], result["data"]["ssdp_state"]["soft_token"]) == (False, None)
    assert ssdp.brand.name == "JEEP_EU"


async def test_ssdp_flow_with_the_cloud_down(hass, ssdp):
    ssdp.down = True
    result = await _start(hass, "MyPeugeot 2.0")
    result = await _configure(hass, result, {"email": sd.EMAIL, "password": sd.PASSWORD})
    assert result["errors"] == {"base": "ssdp_connection"}


def _ssdp_entry(hass, pin=sd.PIN):
    from stellantis_ssdp import State
    state = State(token=sd.make_token(serial=7), soft_token=sd.enrolled_soft_token())
    entry = MockConfigEntry(domain=DOMAIN, version=INTEGRATION_VERSION, unique_id=f"SD-{sd.USER_ID}_MyOpel 2.0_", data={
        "client": "ssdp", "mobile_app": "MyOpel 2.0", "country_code": "", "customer_id": f"SD-{sd.USER_ID}",
        "email": sd.EMAIL, "password": sd.PASSWORD, "pin_code": pin, "remote_commands": True, "ssdp_state": state.to_dict(), **OPTIONS})
    entry.add_to_hass(hass)
    return entry


async def test_ssdp_reauth_keeps_the_remote_commands(hass, ssdp):
    entry = _ssdp_entry(hass)
    ssdp.password = "new-password"
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "ssdp"
    result = await _configure(hass, result, {"email": sd.EMAIL, "password": "new-password", "pin_code": sd.PIN})
    # Same PIN, soft token kept: no new SMS.
    assert (result["step_id"], ssdp.sms_sent) == ("options", 0)
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "reauth_successful")
    assert entry.data["password"] == "new-password" and entry.data["remote_commands"] is True
    assert entry.data["ssdp_state"]["token"]["access_token"] == "access-1"
    assert entry.data["ssdp_state"]["soft_token"]["id"] == "device-1"


async def test_ssdp_reconfigure_with_a_new_pin_asks_for_a_new_sms(hass, ssdp):
    entry = _ssdp_entry(hass, pin="1111")
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "ssdp"
    assert result["data_schema"]({"password": sd.PASSWORD})["email"] == sd.EMAIL
    result = await _configure(hass, result, {"email": sd.EMAIL, "password": sd.PASSWORD, "pin_code": sd.PIN})
    assert (result["step_id"], ssdp.sms_sent) == ("ssdp_sms", 1)
    result = await _configure(hass, result, {"sms_code": sd.SMS_CODE})
    result = await _configure(hass, result, OPTIONS)
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    assert (entry.data["pin_code"], entry.data["remote_commands"]) == (sd.PIN, True)
