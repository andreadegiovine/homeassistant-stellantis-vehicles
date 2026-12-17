"""Maps a config entry to the cloud client that serves it."""
from homeassistant.core import HomeAssistant

from ..const import FIELD_CLIENT, CLIENT_PSA
from ..interfaces import VehiclesClient
from .psa.client import StellantisVehicles
from .leapmotor.client import LeapmotorVehicles
from .leapmotor.const import CLIENT_LEAPMOTOR
from .uconnect.client import UconnectVehicles
from .uconnect.const import CLIENT_UCONNECT
from .ssdp.client import SsdpVehicles
from .ssdp.const import CLIENT_SSDP

CLIENTS: dict[str, type[VehiclesClient]] = {
    CLIENT_PSA: StellantisVehicles,
    CLIENT_LEAPMOTOR: LeapmotorVehicles,
    CLIENT_UCONNECT: UconnectVehicles,
    CLIENT_SSDP: SsdpVehicles,
}


def create_client(hass: HomeAssistant, data: dict) -> VehiclesClient:
    """Build the client for a config entry's data.

    Entries created before clients existed carry no client key and are PSA.
    """
    return CLIENTS[data.get(FIELD_CLIENT, CLIENT_PSA)](hass)
