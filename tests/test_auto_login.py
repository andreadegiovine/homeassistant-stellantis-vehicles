"""Automatic login through the login service when the OAuth refresh token is rejected."""
from datetime import timedelta

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stellantis_vehicles.const import (
    DOMAIN,
    FIELD_AUTO_LOGIN,
    FIELD_OAUTH_CODE_URL,
    FIELD_REMOTE_COMMANDS
)
from custom_components.stellantis_vehicles.client.psa.client import StellantisVehicles

CREDENTIALS = {FIELD_AUTO_LOGIN: True, "email": "user@example.com", "password": "secret", FIELD_OAUTH_CODE_URL: "http://login-service:3000"}


def _make(hass, credentials=None, remote_commands=False):
    # Let a real reauth flow load without standing up the manifest dependencies.
    hass.config.components.update({"frontend", "http", "webhook"})
    now = dt_util.utcnow()
    oauth = {"access_token": "a0", "refresh_token": "r0", "expires_in": (now + timedelta(minutes=1)).isoformat()}
    data = {"mobile_app": "MyPeugeot", "country_code": "FR", "oauth": oauth, FIELD_REMOTE_COMMANDS: remote_commands, **(credentials or {})}
    if remote_commands:
        data["mqtt"] = {"access_token": "m0", "refresh_token": "mr0", "expires_in": (now + timedelta(minutes=1)).isoformat(),
                        "refresh_token_expires_at": (now + timedelta(days=2)).isoformat()}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="MyPeugeot")
    entry.add_to_hass(hass)
    sv = StellantisVehicles(hass)
    sv.save_config(data)
    sv.set_entry(entry)

    # The refresh token is dead; the login service and the code exchange work.
    server = {"refresh": 0, "logins": [], "login_ok": True, "codes": 0, "exchanged": []}

    async def fake_refresh():
        server["refresh"] += 1
        raise ConfigEntryAuthFailed("invalid_grant - grant is invalid")

    async def fake_get_oauth_code(email, password, code_url=None):
        server["logins"].append((email, password, code_url))
        if not server["login_ok"]:
            raise Exception("Login refused: invalid password - 401")
        server["codes"] += 1
        return {"code": f"code{server['codes']}"}

    async def fake_get_access_token():
        server["exchanged"].append(sv.get_config("oauth_code"))
        return {"access_token": "a-new", "refresh_token": "r-new", "expires_in": 3600}

    sv._refresh_oauth_token_request = fake_refresh
    sv.get_oauth_code = fake_get_oauth_code
    sv.get_access_token = fake_get_access_token
    return sv, entry, server


def _reauth_flows(hass):
    return [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["context"]["source"] == "reauth"]


async def test_rejected_refresh_token_logs_in_again(hass):
    sv, entry, server = _make(hass, CREDENTIALS)

    await sv.refresh_oauth_token_request()

    assert server["logins"] == [("user@example.com", "secret", "http://login-service:3000")]
    assert server["exchanged"] == ["code1"]
    assert entry.data["oauth"]["access_token"] == "a-new"
    assert entry.data["oauth"]["refresh_token"] == "r-new"
    assert sv._oauth_rejected_refresh_token is None


async def test_scheduled_refresh_logs_in_again_without_reauth(hass):
    sv, entry, server = _make(hass, CREDENTIALS)

    await sv.scheduled_oauth_token_refresh()
    await hass.async_block_till_done()
    sv.reset_scheduled_oauth_token()

    assert entry.data["oauth"]["refresh_token"] == "r-new"
    assert not _reauth_flows(hass)


async def test_successful_login_closes_a_pending_reauth(hass):
    sv, entry, server = _make(hass, CREDENTIALS)
    await entry.start_reauth_flow(hass)
    assert len(_reauth_flows(hass)) == 1

    await sv.refresh_oauth_token_request()
    await hass.async_block_till_done()

    assert not _reauth_flows(hass)


async def test_successful_login_resumes_coordinators_stopped_by_the_auth_failure(hass):
    """A coordinator that raised ConfigEntryAuthFailed stops polling: the login must restart it."""
    sv, entry, server = _make(hass, CREDENTIALS)

    class FakeCoordinator:
        def __init__(self, ok):
            self.last_update_success = ok
            self.refreshes = 0

        async def async_request_refresh(self):
            self.refreshes += 1

    stopped, running = FakeCoordinator(False), FakeCoordinator(True)
    sv._coordinator_dict = {"VIN1": stopped, "VIN2": running}

    await sv.refresh_oauth_token_request()
    await hass.async_block_till_done()

    assert stopped.refreshes == 1
    assert running.refreshes == 0


async def test_without_stored_credentials_nothing_changes(hass):
    sv, entry, server = _make(hass)

    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_oauth_token_request()

    assert server["logins"] == []
    assert entry.data["oauth"]["refresh_token"] == "r0"


async def test_disabled_auto_login_does_not_use_leftover_credentials(hass):
    sv, entry, server = _make(hass, {**CREDENTIALS, FIELD_AUTO_LOGIN: False})

    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_oauth_token_request()

    assert server["logins"] == []


async def test_failed_login_falls_back_to_reauth_and_waits_before_retrying(hass):
    sv, entry, server = _make(hass, CREDENTIALS)
    server["login_ok"] = False

    await sv.scheduled_oauth_token_refresh()
    await hass.async_block_till_done()
    sv.reset_scheduled_oauth_token()
    assert len(server["logins"]) == 1
    assert len(_reauth_flows(hass)) == 1

    # Within the minimum interval: no second login, even on the scheduled path
    # that forgets the rejected refresh token.
    sv._auto_login_attempt -= timedelta(minutes=10)
    sv._oauth_rejected_refresh_token = None
    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_oauth_token_request()
    assert len(server["logins"]) == 1

    # After it, the login is tried again and succeeds.
    sv._auto_login_attempt -= timedelta(minutes=25)
    server["login_ok"] = True
    sv._oauth_rejected_refresh_token = None
    await sv.refresh_oauth_token_request()
    assert len(server["logins"]) == 2
    assert entry.data["oauth"]["refresh_token"] == "r-new"


async def test_login_service_without_a_code_is_a_failure(hass):
    sv, entry, server = _make(hass, CREDENTIALS)

    async def no_code(email, password, code_url=None):
        server["logins"].append(email)
        return {"message": "Code not found"}

    sv.get_oauth_code = no_code
    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_oauth_token_request()
    assert server["exchanged"] == []


async def test_mqtt_refresh_keeps_remote_commands_when_the_oauth_token_is_dead(hass):
    sv, entry, server = _make(hass, remote_commands=True)

    async def oauth_dead(*args, **kwargs):
        # What the 401 retry path leaves behind when the OAuth refresh token is dead.
        sv._oauth_rejected_refresh_token = sv.get_config("oauth")["refresh_token"]
        raise ConfigEntryAuthFailed("Stellantis already rejected this refresh token (invalid_grant)")

    sv.make_http_request = oauth_dead
    otp_codes = []

    async def fake_get_otp_code():
        otp_codes.append(1)
        return "otp"

    sv.get_otp_code = fake_get_otp_code

    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()

    assert entry.data[FIELD_REMOTE_COMMANDS] is True
    assert otp_codes == []
    # Retried later instead of being dropped.
    assert sv._mqtt_token_scheduled is not None
    sv.reset_scheduled_mqtt_token()
