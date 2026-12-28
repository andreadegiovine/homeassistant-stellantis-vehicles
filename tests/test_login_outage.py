"""Token requests pause while the Stellantis login server is down (issue #767)."""
import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.stellantis_vehicles import async_remove_entry
from custom_components.stellantis_vehicles.const import DOMAIN
from custom_components.stellantis_vehicles.exceptions import CommunicationError
from custom_components.stellantis_vehicles.client.psa.client import StellantisVehicles
from custom_components.stellantis_vehicles.client.psa.const import CAR_API_HEADERS, DATA_LOGIN_STATES

from .psa_fakes import Stellantis

API_URL = "https://api.example/status"


@pytest.fixture
async def account(hass, freezer, monkeypatch):
    """A running client whose token is valid for another hour, and its Stellantis."""
    # Frozen naive datetimes shift by the machine's UTC offset; stay in UTC.
    monkeypatch.setattr("custom_components.stellantis_vehicles.client.psa.client.get_datetime", dt_util.utcnow)
    oauth = {"access_token": "a0", "refresh_token": "r0", "expires_in": (dt_util.utcnow() + timedelta(hours=1)).isoformat()}
    data = {"mobile_app": "MyCitroen", "country_code": "NL", "oauth": oauth}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="MyCitroen")
    entry.add_to_hass(hass)
    sv = StellantisVehicles(hass)
    sv.save_config(data)
    sv.set_entry(entry)
    server = Stellantis()
    sv.start_session = lambda: setattr(sv, "_session", server)
    await sv.scheduled_oauth_token_refresh()
    yield sv, server
    sv.reset_scheduled_tokens()


async def _poll(sv, url=API_URL):
    """One vehicle status poll."""
    return await sv.make_http_request(url, "GET", sv.apply_dict_params(CAR_API_HEADERS))


async def _pass(hass, freezer, **delta):
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_no_token_requests_while_the_login_server_is_down(hass, freezer, account):
    sv, server = account
    server.accepted, server.login = set(), 503

    for _ in range(4):
        with pytest.raises(CommunicationError, match="login service unavailable .*503"):
            await _poll(sv)
        await _pass(hass, freezer, minutes=1)

    assert server.token_requests == 1


async def _go_down(sv, server):
    """The API rejects a0 and the refresh this triggers finds the login server down."""
    server.accepted, server.login = set(), 503
    with pytest.raises(CommunicationError):
        await _poll(sv)


async def test_the_token_is_refreshed_once_when_the_health_check_succeeds(hass, freezer, account):
    sv, server = account
    await _go_down(sv, server)

    await _pass(hass, freezer, minutes=5)
    assert (server.health_checks, server.token_requests) == (1, 1)

    server.login = 200
    await _pass(hass, freezer, minutes=5)
    assert (server.health_checks, server.token_requests) == (2, 2)
    assert await _poll(sv) == {"ok": True}

    # Up again: no more health checks, and the next refresh waits for the expiry.
    await _pass(hass, freezer, minutes=30)
    assert (server.health_checks, server.token_requests) == (2, 2)


async def test_a_token_that_works_again_is_not_refreshed_on_recovery(hass, freezer, account):
    sv, server = account
    await _go_down(sv, server)

    server.accepted = {"a0"}
    assert await _poll(sv) == {"ok": True}
    server.login = 200
    await _pass(hass, freezer, minutes=5)

    assert (server.health_checks, server.token_requests) == (1, 1)


async def test_a_token_expiring_during_the_outage_waits_for_recovery(hass, freezer, account):
    sv, server = account
    server.login = 503
    await _pass(hass, freezer, minutes=56)
    assert server.token_requests == 1

    for _ in range(6):
        await _pass(hass, freezer, minutes=5, seconds=1)
    assert (server.health_checks, server.token_requests) == (6, 1)

    server.login = 200
    await _pass(hass, freezer, minutes=5, seconds=1)
    assert server.token_requests == 2
    assert await _poll(sv) == {"ok": True}


async def test_a_throttled_health_check_does_not_resume_token_requests(hass, freezer, account):
    sv, server = account
    await _go_down(sv, server)
    server.login, server.health = 200, 429
    await _pass(hass, freezer, minutes=5)
    assert server.token_requests == 1


async def test_an_unexpected_health_answer_below_500_counts_as_up(hass, freezer, account):
    """Should Stellantis ever remove the health endpoint, tokens must not stay blocked."""
    sv, server = account
    await _go_down(sv, server)
    server.login, server.health = 200, 404
    await _pass(hass, freezer, minutes=5)
    assert server.token_requests == 2


async def test_only_repeated_connection_failures_count_as_an_outage(hass, freezer, account):
    sv, server = account
    server.accepted, server.login = set(), aiohttp.ServerDisconnectedError()

    for expected in (1, 2, 3, 3, 3):
        with pytest.raises(CommunicationError):
            await _poll(sv)
        assert server.token_requests == expected

    await _pass(hass, freezer, minutes=5)
    assert server.health_checks == 1


async def test_an_answer_resets_the_connection_failures(hass, freezer, account):
    sv, server = account
    for _ in range(2):
        server.accepted, server.login = set(), aiohttp.ServerDisconnectedError()
        for _ in range(2):
            with pytest.raises(CommunicationError):
                await _poll(sv)
        server.login = 200
        assert await _poll(sv) == {"ok": True}
    assert server.token_requests == 6


async def test_the_outage_and_the_recovery_are_logged_once(hass, freezer, account, caplog):
    sv, server = account
    caplog.set_level("INFO")
    await _go_down(sv, server)
    for _ in range(12):
        await _pass(hass, freezer, minutes=1)
        with pytest.raises(CommunicationError):
            await _poll(sv)
    server.login = 200
    await _pass(hass, freezer, minutes=5)

    ours = _our_logs(caplog)
    assert [level for level, _ in ours] == ["WARNING", "INFO"]
    assert "HTTP 503" in ours[0][1]
    assert "available again" in ours[1][1]


async def test_rejected_new_tokens_are_replaced_at_an_increasing_delay(hass, freezer, account):
    """The login server works, but the API rejects even the tokens it just issued."""
    sv, server = account
    server.accepted, server.accept_new = set(), False

    refreshed_at = []
    for minute in range(20):
        before = server.token_requests
        with pytest.raises(CommunicationError):
            await _poll(sv)
        if server.token_requests > before:
            refreshed_at.append(minute)
        await _pass(hass, freezer, minutes=1)

    assert refreshed_at == [0, 1, 3, 8, 18]


async def test_an_accepted_token_ends_the_increasing_delay(hass, freezer, account):
    sv, server = account
    server.accepted, server.accept_new = set(), False
    for _ in range(3):
        with pytest.raises(CommunicationError):
            await _poll(sv)
        await _pass(hass, freezer, minutes=1)
    assert server.token_requests == 2

    # The API recovers and accepts the current token, then rejects it for another reason.
    server.accepted, server.accept_new = {"a2"}, True
    assert await _poll(sv) == {"ok": True}
    server.accepted = set()
    assert await _poll(sv) == {"ok": True}
    assert server.token_requests == 3


async def test_a_newer_accepted_token_ends_the_increasing_delay(hass, freezer, account):
    sv, server = account
    server.accepted, server.accept_new = set(), False
    with pytest.raises(CommunicationError):
        await _poll(sv)
    await _pass(hass, freezer, minutes=1)
    server.accept_new = True
    assert await _poll(sv) == {"ok": True}

    # A later spell of rejections starts again at the shortest delay.
    server.accepted, server.accept_new = set(), False
    for _ in range(2):
        with pytest.raises(CommunicationError):
            await _poll(sv)
        await _pass(hass, freezer, minutes=1)
    assert server.token_requests == 4


async def test_vehicles_polled_together_count_a_rejected_token_once(hass, freezer, account):
    sv, server = account
    server.accepted, server.accept_new = set(), False
    await asyncio.gather(*(_poll(sv) for _ in range(3)), return_exceptions=True)
    assert server.token_requests == 1

    await _pass(hass, freezer, minutes=1)
    await asyncio.gather(*(_poll(sv) for _ in range(3)), return_exceptions=True)
    assert server.token_requests == 2


async def test_a_401_from_the_token_endpoint_does_not_refresh_again(hass, freezer, account):
    sv, server = account
    server.accepted, server.login = set(), 401
    poll = asyncio.create_task(_poll(sv))
    # Not asyncio.timeout(): the frozen clock would never reach it.
    for _ in range(50):
        await asyncio.sleep(0)
    hangs = not poll.done()
    poll.cancel()
    assert not hangs
    with pytest.raises(CommunicationError):
        await poll
    assert server.token_requests == 1


def _our_logs(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name.startswith("custom_components.stellantis_vehicles") and r.levelno >= logging.INFO]


async def test_a_token_issued_on_recovery_and_rejected_is_not_replaced_at_once(hass, freezer, account):
    sv, server = account
    await _go_down(sv, server)
    server.login, server.accept_new = 200, False
    await _pass(hass, freezer, minutes=5)
    assert server.token_requests == 2

    refreshed_at = []
    for minute in range(12):
        before = server.token_requests
        with pytest.raises(CommunicationError):
            await _poll(sv)
        if server.token_requests > before:
            refreshed_at.append(minute)
        await _pass(hass, freezer, minutes=1)
    assert refreshed_at == [1, 3, 8]


async def _setup_retry(hass, sv, server):
    """Home Assistant builds a new client for every setup retry."""
    entry = sv._entry
    await sv.async_shutdown()
    sv = StellantisVehicles(hass)
    sv.save_config(dict(entry.data))
    sv.set_entry(entry)
    sv.start_session = lambda: setattr(sv, "_session", server)
    await sv.scheduled_oauth_token_refresh()
    return sv


async def _requests_during_setup_retries(hass, freezer, sv, server, minutes):
    """Retry the setup every minute; the minutes at which a token was requested."""
    requested_at = []
    for minute in range(minutes):
        before = server.token_requests
        sv = await _setup_retry(hass, sv, server)
        with pytest.raises(CommunicationError):
            await _poll(sv)
        if server.token_requests > before:
            requested_at.append(minute)
        # No timers: a client whose setup failed is shut down until the next retry.
        await sv.async_shutdown()
        freezer.tick(timedelta(minutes=1))
    return requested_at


async def test_setup_retries_keep_the_increasing_delay(hass, freezer, account):
    sv, server = account
    server.accepted, server.accept_new = set(), False
    assert await _requests_during_setup_retries(hass, freezer, sv, server, 20) == [0, 1, 3, 8, 18]


async def test_setup_retries_keep_the_health_check_interval(hass, freezer, account, caplog):
    sv, server = account
    caplog.set_level("INFO")
    server.health = 200
    await _go_down(sv, server)
    assert await _requests_during_setup_retries(hass, freezer, sv, server, 40) == [5, 15, 35]
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING"]


async def test_a_url_with_a_timestamp_ends_the_increasing_delay(hass, freezer, account):
    sv, server = account
    server.accepted, server.accept_new = set(), False
    with pytest.raises(CommunicationError):
        await _poll(sv, f"{API_URL}?timestamps=1")
    server.accepted, server.accept_new = {"a1"}, True
    assert await _poll(sv, f"{API_URL}?timestamps=2") == {"ok": True}

    server.accepted = set()
    assert await _poll(sv, f"{API_URL}?timestamps=3") == {"ok": True}


async def test_the_mqtt_refresh_does_not_warn_during_an_outage(hass, freezer, account, caplog):
    sv, server = account
    mqtt = {"access_token": "m0", "refresh_token": "mr0", "expires_in": dt_util.utcnow().isoformat(), "refresh_token_expires_at": (dt_util.utcnow() + timedelta(days=1)).isoformat()}
    sv.save_config({"customer_id": "AP-1", "mqtt": mqtt, "remote_commands": True})
    await _go_down(sv, server)
    await sv.scheduled_mqtt_token_refresh()
    assert sv._mqtt_token_retry == 1
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING"]


async def test_the_mqtt_refresh_spends_no_otp_during_an_outage(hass, freezer, account, monkeypatch):
    sv, server = account
    expired = dt_util.utcnow().isoformat()
    sv.save_config({"customer_id": "AP-1", "mqtt": {"access_token": "m0", "refresh_token": "mr0", "expires_in": expired, "refresh_token_expires_at": expired}, "remote_commands": True})
    get_otp_code = AsyncMock(return_value="otp")
    monkeypatch.setattr(sv, "get_otp_code", get_otp_code)
    freezer.tick(timedelta(seconds=1))
    await _go_down(sv, server)
    await sv.scheduled_mqtt_token_refresh()
    get_otp_code.assert_not_awaited()
    assert sv._mqtt_token_scheduled is not None


async def test_the_mqtt_refresh_spends_no_otp_while_new_tokens_are_rejected(hass, freezer, account, monkeypatch):
    sv, server = account
    expired = dt_util.utcnow().isoformat()
    sv.save_config({"customer_id": "AP-1", "mqtt": {"access_token": "m0", "refresh_token": "mr0", "expires_in": expired, "refresh_token_expires_at": expired}, "remote_commands": True})
    get_otp_code = AsyncMock(return_value="otp")
    monkeypatch.setattr(sv, "get_otp_code", get_otp_code)
    freezer.tick(timedelta(seconds=1))
    server.accepted, server.accept_new = set(), False
    with pytest.raises(CommunicationError):
        await _poll(sv)
    await sv.scheduled_mqtt_token_refresh()
    get_otp_code.assert_not_awaited()

    # The delay has passed: the request may refresh the token again.
    server.accept_new = True
    sv.reset_scheduled_mqtt_token()
    freezer.tick(timedelta(minutes=2))
    await sv.refresh_mqtt_token_request()
    get_otp_code.assert_awaited_once()
    assert server.token_requests == 2


async def test_a_401_from_abrp_leaves_the_stellantis_token_alone(hass, account):
    sv, server = account
    await sv.send_abrp_data({"tlm": "{}", "token": "abrp"})
    assert server.token_requests == 0
    assert sv._login_state.refresh_paused_until is None


async def test_removing_the_entry_drops_its_login_state(hass, account):
    sv, _ = account
    await sv.async_shutdown()
    # With another entry left, the removal keeps the frontend card.
    MockConfigEntry(domain=DOMAIN).add_to_hass(hass)
    await async_remove_entry(hass, sv._entry)
    assert hass.data[DATA_LOGIN_STATES] == {}


async def test_a_reloaded_entry_remembers_the_outage(hass, freezer, account, caplog):
    """Home Assistant builds a new client for every setup retry."""
    sv, server = account
    await _go_down(sv, server)
    for _ in range(5):
        sv = await _setup_retry(hass, sv, server)
        with pytest.raises(CommunicationError):
            await _poll(sv)
    assert server.token_requests == 1
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING"]

    server.login = 200
    await _pass(hass, freezer, minutes=5)
    assert await _poll(sv) == {"ok": True}
    assert server.token_requests == 2
    sv.reset_scheduled_tokens()


async def test_a_healthy_endpoint_with_failing_token_requests_is_one_outage(hass, freezer, account, caplog):
    sv, server = account
    caplog.set_level("INFO")
    server.health = 200
    await _go_down(sv, server)

    for _ in range(60):
        await _pass(hass, freezer, minutes=1)
    # One request started the outage; the health check let one through after 5, 15 and 35 minutes.
    assert server.token_requests == 4
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING"]

    server.login = 200
    for _ in range(30):
        await _pass(hass, freezer, minutes=1)
    assert await _poll(sv) == {"ok": True}
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING", "INFO"]


@pytest.mark.parametrize("failure", [TimeoutError(), aiohttp.ServerDisconnectedError()])
async def test_token_requests_without_an_answer_continue_the_outage(hass, freezer, account, caplog, failure):
    sv, server = account
    await _go_down(sv, server)
    server.login, server.health = failure, 200

    for _ in range(60):
        await _pass(hass, freezer, minutes=1)
    # Same schedule as for a 5xx: after 5, 15 and 35 minutes.
    assert server.token_requests == 4
    assert [level for level, _ in _our_logs(caplog)] == ["WARNING"]


async def test_another_vehicle_that_works_does_not_end_the_increasing_delay(hass, freezer, account):
    sv, server = account
    server.rejected_urls = {"https://api.example/other"}

    refreshed_at = []
    for minute in range(12):
        before = server.token_requests
        with pytest.raises(CommunicationError):
            await _poll(sv, "https://api.example/other")
        assert await _poll(sv) == {"ok": True}
        if server.token_requests > before:
            refreshed_at.append(minute)
        await _pass(hass, freezer, minutes=1)
    assert refreshed_at == [0, 1, 3, 8]


async def test_a_refresh_waiting_for_a_failing_one_sends_nothing(hass, freezer, account):
    sv, server = account
    server.accepted, server.login = set(), 503
    freezer.tick(timedelta(minutes=56))
    poll = asyncio.create_task(_poll(sv))
    while not server.token_requests:
        await asyncio.sleep(0)
    await sv.scheduled_oauth_token_refresh()
    with pytest.raises(CommunicationError):
        await poll
    assert server.token_requests == 1
