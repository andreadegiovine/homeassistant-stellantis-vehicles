"""Translate an SSDP vehicle telemetry into the status layout the shared entities
read (the one of the PSA API).

The SSDP telemetry is the PSA status moved under ``vehicle`` with a few renamed
fields: only those differences are translated, every other section passes
through as it is.
"""
from datetime import timedelta
from typing import Any

from ...const import VEHICLE_TYPE_ELECTRIC, VEHICLE_TYPE_HYBRID, VEHICLE_TYPE_THERMIC
from ...utils import time_from_pt_string

KMH_TO_MS = 1 / 3.6


def vehicle_type(telemetry: dict[str, Any]) -> str:
    """Electric, hybrid (a battery and a tank) or thermic, from the energies reported."""
    types = {energy.get("type") for energy in (telemetry.get("vehicle") or {}).get("energies") or [] if isinstance(energy, dict)}
    if "Electric" in types:
        return VEHICLE_TYPE_HYBRID if "Fuel" in types else VEHICLE_TYPE_ELECTRIC
    return VEHICLE_TYPE_THERMIC


def normalize_status(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Build the shared status layout; {} when the vehicle reported nothing."""
    vehicle = telemetry.get("vehicle")
    if not isinstance(vehicle, dict) or not vehicle:
        return {}
    result: dict[str, Any] = {key: value for key, value in vehicle.items()}
    for key in ("createdAt", "updatedAt", "privacy", "environment"):
        if key in telemetry:
            result[key] = telemetry[key]
    updated_at = telemetry.get("updatedAt") or telemetry.get("createdAt")

    location = result.pop("location", None)
    if isinstance(location, dict) and (location.get("geometry") or {}).get("coordinates"):
        position = {**location, "properties": dict(location.get("properties") or {})}
        # The position has no date of its own: it is the one of the status.
        position["properties"].setdefault("createdAt", updated_at)
        result["lastPosition"] = position

    doors = result.get("doorsState")
    if isinstance(doors, dict) and "lockedStates" not in doors and "lockedState" in doors:
        result["doorsState"] = {**doors, "lockedStates": doors["lockedState"]}

    energies = []
    for energy in result.get("energies") or []:
        charging = (((energy.get("extension") or {}).get("electric") or {}).get("charging")) if isinstance(energy, dict) else None
        if isinstance(charging, dict):
            charging = dict(charging)
            if "chargingRate" not in charging and "chargingSpeed" in charging:
                charging["chargingRate"] = charging["chargingSpeed"]
            start = ((charging.get("schedule") or {}).get("unitary") or {}).get("start")
            if "nextDelayedTime" not in charging and start:
                charging["nextDelayedTime"] = start
            energy = {**energy, "extension": {**energy["extension"], "electric": {**energy["extension"]["electric"], "charging": charging}}}
        energies.append(energy)
    if energies:
        result["energies"] = energies
        # The PSA status repeats the energies' dates under "energy".
        result.setdefault("energy", [{"type": energy.get("type"), "updatedAt": energy.get("createdAt") or updated_at} for energy in energies if isinstance(energy, dict)])

    return result


def _seconds(duration: Any) -> float | None:
    """Seconds of an ISO 8601 duration (PT8M16S), as the PSA trips have them."""
    if isinstance(duration, (int, float)):
        return float(duration)
    moment = time_from_pt_string(duration) if isinstance(duration, str) else None
    if moment is None:
        return None
    return timedelta(hours=moment.hour, minutes=moment.minute, seconds=moment.second).total_seconds()


def normalize_trip(trip: dict[str, Any]) -> dict[str, Any] | None:
    """An SSDP trip in the format of the PSA trips the last trip sensor reads; None if not usable."""
    stats = trip.get("stats") if isinstance(trip, dict) else None
    if not isinstance(stats, dict):
        return None
    distance = (stats.get("distance") or {}).get("total")
    duration = _seconds(stats.get("duration"))
    if distance is None or not duration:
        return None
    result: dict[str, Any] = {"id": trip.get("id"), "distance": distance, "duration": duration}
    if trip.get("startMileage") is not None:
        result["startMileage"] = trip["startMileage"]
    speed = (stats.get("kinetic") or {}).get("speed") or {}
    # The sensor converts the average speed from m/s, as PSA reports it:
    # SSDP reports km/h.
    result["kinetic"] = {
        "avgSpeed": float(speed.get("averageSpeed") or 0) * KMH_TO_MS,
        "maxSpeed": float(speed.get("topSpeed") or 0),
    }
    # Electric consumptions are in Wh and Wh/100 km, as in the PSA trips;
    # the unit of the fuel ones is not known yet, so they are left out.
    consumptions = [
        {"type": "Electric", "consumption": item.get("consumption"), "avgConsumption": item.get("avgConsumption")}
        for item in stats.get("energyConsumptions") or []
        if isinstance(item, dict) and item.get("type") == "Electric" and item.get("consumption") is not None
    ]
    if consumptions:
        result["energyConsumptions"] = consumptions
    return result
