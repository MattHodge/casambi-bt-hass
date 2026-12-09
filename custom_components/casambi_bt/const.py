"""Constants for the Casambi Bluetooth integration."""

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "casambi_bt"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.LIGHT,
    Platform.SCENE,
    Platform.NUMBER,
    Platform.SENSOR,
]

CONF_IMPORT_GROUPS: Final = "import_groups"

# Options
CONF_STALE_TIMEOUT: Final = "stale_timeout"
CONF_CHANNEL_NAMES: Final = "channel_names"
DEFAULT_STALE_TIMEOUT: Final = 10  # minutes, 0 disables the watchdog

RECONNECT_BACKOFF_START: Final = 5
RECONNECT_BACKOFF_STEP: Final = 2
RECONNECT_BACKOFF_MAX: Final = 300
# Fraction of the backoff that is added or removed at random.
RECONNECT_BACKOFF_JITTER: Final = 0.2
# Retry at least this slowly while the BLE device isn't seen at all.
RECONNECT_BACKOFF_NOT_FOUND: Final = 60

# How often the staleness watchdog checks the link (seconds).
WATCHDOG_INTERVAL: Final = 60
# Raise a repair issue after reconnecting has failed for this long (seconds).
REPAIR_ISSUE_AFTER: Final = 15 * 60
# Write the last-data sensor at most this often (seconds).
DATA_NOTIFY_INTERVAL: Final = 60

# Minimum time between two raw state writes to the same unit (seconds).
# Writes arriving faster are coalesced (last write wins per channel).
WRITE_MIN_INTERVAL: Final = 0.5

ISSUE_CONNECTION_LOST: Final = "connection_lost"
