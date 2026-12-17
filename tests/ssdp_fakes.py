"""A fake Stellantis SSDP cloud for the tests: the integration only goes through
stellantis_ssdp.Client and stellantis_ssdp.password_login.

The telemetry and the trip are the ones of a real Opel Mokka-e (2022), with
the VIN and the position replaced."""
import base64
import copy
import json
from datetime import UTC, datetime, timedelta

from stellantis_ssdp import (
    AuthenticationError,
    CommandError,
    CommandTimeoutError,
    RemoteAuthenticationError,
    SoftTokenState,
    SSDPConnectionError,
    State,
    Token,
)

EMAIL, PASSWORD, PIN, SMS_CODE = "user@example.com", "secret", "1234", "987654"
VIN = "VXKUKZKXZNW000001"
USER_ID = "ssdp-user-1"

VEHICLES = [{"vin": VIN, "brandCode": "OPEL", "familyCode": "Mokka P2QO", "_links": {}}]

TELEMETRY = {
    "createdAt": "2026-12-17T07:52:00.000Z",
    "updatedAt": "2026-12-17T07:52:00.000Z",
    "vehicle": {
        "ignition": {"createdAt": "2026-12-17T07:52:00.000Z", "type": "Stop"},
        "location": {"type": "Feature", "geometry": {"type": "Point", "coordinates": [9.19, 45.46]},
                     "properties": {"heading": 99.0, "signalQuality": 9, "type": "Acquire", "fixStatus": "3D"}},
        "preconditioning": {"createdAt": "2026-12-17T07:52:00.000Z", "airConditioning": {"status": "Disabled"}},
        "energies": [{
            "createdAt": "2026-12-17T07:52:00.000Z", "type": "Electric", "subType": "ElectricEnergy", "level": 64.0, "autonomy": 184,
            "extension": {"electric": {
                "battery": {"load": {"createdAt": "2026-12-17T07:52:00.000Z", "capacity": 32064, "residual": 17344},
                            "health": {"createdAt": "2026-12-17T07:50:18.000Z", "resistance": 90},
                            "temperature": {"createdAt": "2026-12-17T07:52:00.000Z", "min": 11, "max": 12, "average": 11}},
                "charging": {"plugged": False, "status": "Disconnected", "chargingSpeed": 0, "chargingMode": "No",
                             "schedule": {"unitary": {"start": "PT8H", "enabled": True}},
                             "settings": {"chargingSpeed": 0, "chargingMode": "No"}}}},
        }],
        "battery": {"createdAt": "2026-12-17T07:52:00.000Z", "voltage": 81.0},
        "odometer": {"createdAt": "2026-12-17T07:52:00.000Z", "mileage": 48438.9},
        "kinetic": {"createdAt": "2026-06-01T07:03:20.000Z", "speed": 0.0, "moving": False},
        "wipingBlades": {"createdAt": "2026-12-17T07:52:00.000Z", "active": False},
        "maintenance": {"createdAt": "2026-12-17T07:50:18.000Z", "daysBeforeMaintenance": 80, "mileageBeforeMaintenance": 8420},
        "alarm": {"id": "4e6f6161-5b37-4e4b-a234-16fc291e0e6b", "status": {"createdAt": "2026-12-17T07:52:00.000Z", "activation": "Active"}},
    },
    "privacy": {"createdAt": "2026-12-17T07:52:00.000Z", "state": "None"},
    "environment": {"luminosity": {"createdAt": "2026-12-17T07:52:00.000Z", "day": False}, "air": {"createdAt": "2026-12-17T07:52:00.000Z", "temp": 12.0}},
}

TRIP = {
    "updatedAt": "2026-12-17T07:50:18.000Z", "createdAt": "2026-12-17T07:50:18.000Z", "id": "dd44e490-07c6-4a87-a7ab-36f980999677",
    "startedAt": "2026-12-17T07:42:02.000Z", "stoppedAt": "2026-12-17T07:50:18.000Z",
    "stats": {"duration": "PT8M16S", "distance": {"total": 2.9, "parts": [{"percent": 99.0, "type": "Electric"}]},
              "energyConsumptions": [{"consumption": 160.0, "type": "Electric", "avgConsumption": 5517.241, "subType": "ElectricEnergy"}],
              "kinetic": {"speed": {"averageSpeed": 21.05, "topSpeed": 0.0}, "acceleration": {"max": 0.0, "min": 0.0}}},
    "state": {"done": True},
    "startMileage": 48436.0,
}


def make_token(user_id=USER_ID, serial=0) -> Token:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": user_id}).encode()).decode().rstrip("=")
    return Token(access_token=f"access-{serial}", expires_at=datetime.now(UTC) + timedelta(hours=1), refresh_token=f"refresh-{serial}", id_token=f"h.{payload}.s")


def enrolled_soft_token() -> SoftTokenState:
    return SoftTokenState(id="device-1", k1="k1", secrets={"service": "secret"})


class FakeCloud:
    """Plays the SSDP cloud; ``client_class`` replaces stellantis_ssdp.Client, ``password_login`` the login."""

    def __init__(self):
        self.password = PASSWORD
        self.down = False
        self.logins = 0
        self.telemetry = copy.deepcopy(TELEMETRY)
        self.trips = [copy.deepcopy(TRIP)]
        self.telemetry_calls = 0
        self.sms_sent = 0
        self.commands = []
        self.outcome = "success"     # success, timeout or failed
        self.clients = []

    async def password_login(self, brand, email, password, *, session=None, timeout=None, locale=None):
        if self.down:
            raise SSDPConnectionError("down")
        if (email, password) != (EMAIL, self.password):
            raise AuthenticationError("ForgeRock rejected the login (401: Authentication Failed)")
        self.logins += 1
        self.brand = brand
        return make_token(serial=self.logins)

    @property
    def client_class(self):
        cloud = self

        class FakeApi:
            def __init__(self, client):
                self._client = client

            async def list_vehicles(self):
                return copy.deepcopy(VEHICLES)

            async def get_telemetry(self, vin):
                cloud.telemetry_calls += 1
                return copy.deepcopy(cloud.telemetry)

            async def get_trips_page(self, vin, url=None):
                return {"_embedded": {"trips": copy.deepcopy(cloud.trips)}}

        class FakeClient:
            def __init__(self, brand, state, *, pin=None, session=None, on_state_change=None, email=None, password=None, login_session=None, **kwargs):
                cloud.clients.append(self)
                self.brand, self.state, self.pin = brand, state, pin
                self._on_state_change = on_state_change
                self.api = FakeApi(self)

            @property
            def enrolled(self):
                return self.state.enrolled

            async def enroll_start(self):
                cloud.sms_sent += 1

            async def enroll_finish(self, sms_code, pin):
                if (sms_code, pin) != (SMS_CODE, PIN):
                    raise RemoteAuthenticationError("activation refused: NOK:ACCESS")
                self.state = State(token=self.state.token, soft_token=enrolled_soft_token())

            async def command(self, vin, cmd):
                if not self.enrolled or self.pin != PIN:
                    raise RemoteAuthenticationError("OTP refused")
                cloud.commands.append((vin, str(cmd.action), cmd.payload))
                return f"rid-{len(cloud.commands)}"

            async def wait_for_command(self, vin, remote_action_id, action=None, timeout=120, interval=5):
                if cloud.outcome == "timeout":
                    raise CommandTimeoutError(f"{action}: no result after {timeout}s")
                if cloud.outcome == "failed":
                    raise CommandError(f"{action} failed: DoorsOpen")

        return FakeClient
