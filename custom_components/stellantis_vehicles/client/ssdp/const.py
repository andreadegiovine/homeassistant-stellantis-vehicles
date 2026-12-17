"""Constants of the client of the Stellantis "2.0" apps (SSDP cloud), served by py-stellantis-ssdp."""

CLIENT_SSDP = "ssdp"

# The "2.0" apps (Kotlin "SPACE" codebase) and their py-stellantis-ssdp brand.
# Shown in the config flow next to the PSA apps; the older app of a brand
# keeps serving its other models.
MOBILE_APPS = {
    "MyPeugeot 2.0": "PEUGEOT_EU",
    "MyCitroen 2.0": "CITROEN_EU",
    "MyOpel 2.0": "OPEL_EU",
    "MyVauxhall 2.0": "VAUXHALL_EU",
    "MyLancia": "LANCIA_EU",
    "Jeep 2.0": "JEEP_EU",
}

FIELD_PIN_CODE = "pin_code"
FIELD_SMS_CODE = "sms_code"
# Tokens and inWebo soft token (stellantis_ssdp.State), renewed by the library.
FIELD_STATE = "ssdp_state"

# The SSDP cloud only holds the last status the vehicle sent: polled every
# 5 minutes by default, as hass-uconnect does.
UPDATE_INTERVAL = 300
# How long to wait for the vehicle to report the outcome of a remote command,
# and how often to ask (the library's defaults).
COMMAND_TIMEOUT = 120
COMMAND_POLL_INTERVAL = 5

# Command entities and the energies of the vehicles they make sense for
# (None: every vehicle). Only created when remote commands are set up.
COMMAND_ENTITIES = {
    ("button", "doors_lock"): None,
    ("button", "doors_unlock"): None,
    ("button", "horn"): None,
    ("button", "lights"): None,
    ("button", "wakeup"): None,
    ("button", "preconditioning_start"): None,
    ("button", "preconditioning_stop"): None,
    ("button", "charge_start"): ("Electric", "Hybrid"),
}

# Entities of the shared platforms that do not read a value map of the status.
OTHER_ENTITIES = {
    "sensor": {"type", "command_status", "last_charge", "last_trip"},
    "binary_sensor": {"remote_commands", "command_pending"},
    "number": {"refresh_interval"},
    "switch": {"abrp_sync", "battery_values_correction"},
    "text": {"abrp_token"},
    "time": set(),
    "device_tracker": {"vehicle"},
}
