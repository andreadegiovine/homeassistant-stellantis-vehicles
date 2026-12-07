"""MQTT token refresh: OTP fallback when Stellantis rejects the MQTT refresh token."""
from datetime import timedelta

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stellantis_vehicles.const import (
    DOMAIN,
    FIELD_REMOTE_COMMANDS
)
from custom_components.stellantis_vehicles.client.psa.client import StellantisVehicles


def _make(hass, refresh_token_expires_at):
    # Let a real reauth flow load without standing up the manifest dependencies.
    hass.config.components.update({"frontend", "http", "webhook"})
    now = dt_util.utcnow()
    oauth = {"access_token": "a0", "refresh_token": "r0", "expires_in": (now + timedelta(hours=1)).isoformat()}
    mqtt = {
        "access_token": "m0",
        "refresh_token": "mr0",
        # Already due: the scheduled refresh runs right away.
        "expires_in": (now + timedelta(minutes=1)).isoformat(),
        "refresh_token_expires_at": refresh_token_expires_at.isoformat()
    }
    data = {"mobile_app": "MyPeugeot", "country_code": "FR", "oauth": oauth, "mqtt": mqtt, FIELD_REMOTE_COMMANDS: True}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="MyPeugeot")
    entry.add_to_hass(hass)
    sv = StellantisVehicles(hass)
    sv._config = {"oauth": dict(oauth), "mqtt": dict(mqtt), FIELD_REMOTE_COMMANDS: True}
    sv.set_entry(entry)
    sv.apply_query_params = lambda url, params: url
    sv.apply_dict_params = lambda d: dict(d)

    # Stellantis MQTT token endpoint: what each grant gets back.
    server = {"refresh_token_valid": True, "otp_valid": True, "grants": [], "otp_codes": 0}

    async def fake_get_otp_code():
        server["otp_codes"] += 1
        return f"otp{server['otp_codes']}"

    async def fake_http(url, method, headers=None, params=None, json_data=None, *args, **kwargs):
        grant = json_data["grant_type"]
        server["grants"].append(grant)
        if grant == "refresh_token":
            if not server["refresh_token_valid"]:
                raise ConfigEntryAuthFailed("invalid_grant - grant is invalid")
            return {"access_token": "m1", "expires_in": 3600}
        if not server["otp_valid"]:
            raise ConfigEntryAuthFailed("invalid_grant - grant is invalid")
        return {"access_token": "m-otp", "refresh_token": "mr-otp", "expires_in": 3600}

    sv.get_otp_code = fake_get_otp_code
    sv.make_http_request = fake_http
    return sv, entry, server


def _reauth_flows(hass):
    return [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["context"]["source"] == "reauth"]


async def test_revoked_refresh_token_falls_back_to_otp(hass):
    # The refresh token still has days left on our side, but Stellantis revoked it.
    sv, entry, server = _make(hass, dt_util.utcnow() + timedelta(days=2))
    server["refresh_token_valid"] = False

    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()
    sv.reset_scheduled_mqtt_token()

    assert server["grants"] == ["refresh_token", "password"]
    assert entry.data["mqtt"]["access_token"] == "m-otp"
    assert entry.data["mqtt"]["refresh_token"] == "mr-otp"
    # A fresh refresh token: its expected expiry starts over.
    assert dt_util.parse_datetime(entry.data["mqtt"]["refresh_token_expires_at"]) > dt_util.utcnow() + timedelta(days=2)
    assert entry.data[FIELD_REMOTE_COMMANDS] is True
    assert not _reauth_flows(hass)


async def test_revoked_refresh_token_and_refused_otp_start_reauth(hass):
    sv, entry, server = _make(hass, dt_util.utcnow() + timedelta(days=2))
    server["refresh_token_valid"] = False
    server["otp_valid"] = False

    await sv.scheduled_mqtt_token_refresh()
    await hass.async_block_till_done()

    assert server["grants"] == ["refresh_token", "password"]
    assert entry.data[FIELD_REMOTE_COMMANDS] is False
    assert len(_reauth_flows(hass)) == 1


async def test_rejected_oauth_refresh_token_does_not_spend_an_otp(hass):
    sv, entry, server = _make(hass, dt_util.utcnow() + timedelta(days=2))

    async def oauth_dead(url, method, headers=None, params=None, json_data=None, *args, **kwargs):
        # What the 401 retry path leaves behind when the OAuth refresh token is dead.
        server["grants"].append(json_data["grant_type"])
        sv._oauth_rejected_refresh_token = sv.get_config("oauth")["refresh_token"]
        raise ConfigEntryAuthFailed("invalid_grant - grant is invalid")

    sv.make_http_request = oauth_dead

    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_mqtt_token_request()

    assert server["grants"] == ["refresh_token"]
    assert server["otp_codes"] == 0


async def test_expired_refresh_token_refused_otp_then_refused_refresh_uses_one_otp(hass):
    # Existing path: the refresh token reached its expected expiry, so the OTP
    # goes first and the refresh token is the fallback. Both refused: one OTP
    # only, no second OTP attempt from the new fallback.
    sv, entry, server = _make(hass, dt_util.utcnow() - timedelta(minutes=1))
    server["refresh_token_valid"] = False
    server["otp_valid"] = False

    with pytest.raises(ConfigEntryAuthFailed):
        await sv.refresh_mqtt_token_request()

    assert server["grants"] == ["password", "refresh_token"]
    assert server["otp_codes"] == 1


async def test_valid_refresh_token_does_not_use_otp(hass):
    sv, entry, server = _make(hass, dt_util.utcnow() + timedelta(days=2))

    await sv.refresh_mqtt_token_request()

    assert server["grants"] == ["refresh_token"]
    assert server["otp_codes"] == 0
    assert entry.data["mqtt"]["access_token"] == "m1"
    assert entry.data["mqtt"]["refresh_token"] == "mr0"
