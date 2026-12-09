"""The Casambi Bluetooth integration."""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import inspect
import logging
from pathlib import Path
import random
import time
from typing import Any, Final, cast

from CasambiBt import Casambi, Group, Scene, Unit, UnitControlType, UnitState
from CasambiBt._operation import OpCode
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothDeviceNotFoundError,
    BluetoothError,
    ConnectionStateError,
    NetworkNotFoundError,
    NetworkUpdateError,
    ProtocolError,
    UnsupportedProtocolVersion,
)
from httpx import RequestError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.util import dt as dt_util

from .const import (
    CONF_STALE_TIMEOUT,
    DATA_NOTIFY_INTERVAL,
    DEFAULT_STALE_TIMEOUT,
    DOMAIN,
    ISSUE_CONNECTION_LOST,
    PLATFORMS,
    RECONNECT_BACKOFF_JITTER,
    RECONNECT_BACKOFF_MAX,
    RECONNECT_BACKOFF_NOT_FOUND,
    RECONNECT_BACKOFF_START,
    RECONNECT_BACKOFF_STEP,
    REPAIR_ISSUE_AFTER,
    WATCHDOG_INTERVAL,
    WRITE_MIN_INTERVAL,
)

_LOGGER: Final = logging.getLogger(__name__)

# Errors during the initial connection that are worth retrying later.
# Auth problems and unsupported networks are not, so they stay ConfigEntryErrors.
_TRANSIENT_CONNECT_ERRORS: Final = (
    BluetoothError,
    BluetoothDeviceNotFoundError,
    ProtocolError,
    ConnectionStateError,
    NetworkUpdateError,
    RequestError,
    TimeoutError,
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Casambi Bluetooth from a config entry."""
    api = CasambiApi(hass, entry, entry.data[CONF_ADDRESS], entry.data[CONF_PASSWORD])
    await api.connect()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = api

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    api.start_watchdog()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry so that changed options take effect."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    casa_api: CasambiApi = hass.data[DOMAIN][entry.entry_id]
    await casa_api.disconnect()

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


def get_cache_dir(hass: HomeAssistant) -> Path:
    """Return the cache dir that should be used by CasambiBt."""
    conf_path = Path(hass.config.config_dir)
    return conf_path / ".storage" / DOMAIN


def describe_error(err: BaseException) -> str:
    """Return the error and its chain of causes, e.g. the GATT error behind a BluetoothError."""
    parts = [repr(err)]
    cause = err.__cause__ or err.__context__
    while cause is not None and len(parts) < 5:
        parts.append(repr(cause))
        cause = cause.__cause__ or cause.__context__
    return " <- ".join(parts)


def next_backoff(backoff: float) -> float:
    """Return the backoff to use after ``backoff`` failed."""
    return min(RECONNECT_BACKOFF_MAX, backoff * RECONNECT_BACKOFF_STEP)


def jittered(backoff: float) -> float:
    """Spread ``backoff`` randomly so that retries don't line up with other clients."""
    return backoff * (
        1 + random.uniform(-RECONNECT_BACKOFF_JITTER, RECONNECT_BACKOFF_JITTER)
    )


def slider_channels(unit: Unit) -> list[int]:
    """Return the state byte indexes of the unit's 8 bit SLIDER controls.

    Only byte aligned 8 bit sliders can be written as independent channels.
    Classic networks have no SetState operation, so they have no channels.
    """
    if unit._isClassic:  # noqa: SLF001
        return []
    return sorted(
        c.offset // 8
        for c in unit.unitType.controls
        if c.type == UnitControlType.SLIDER and c.length == 8 and c.offset % 8 == 0
    )


@dataclass
class _UnitWriter:
    """Serializes and coalesces raw state writes to one unit."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # State byte index -> value still to be written.
    pending: dict[int, int] = field(default_factory=dict)
    last_write: float = float("-inf")
    last_error: HomeAssistantError | None = None


class CasambiApi:
    """Defines a Casambi API."""

    def __init__(
        self,
        hass: HomeAssistant,
        conf_entry: ConfigEntry,
        address: str,
        password: str,
    ) -> None:
        """Initialize a Casambi API."""

        self.hass = hass
        self.conf_entry = conf_entry
        self.address = address
        self.password = password
        self._casa = Casambi(get_async_client(hass), get_cache_dir(hass))
        self.casa = cast(Casambi, CasambiProxy(self, self._casa))

        self._callback_map: dict[int, list[Callable[[Unit], None]]] = {}
        self._status_listeners: list[Callable[[], None]] = []
        self._cancel_bluetooth_callback: Callable[[], None] | None = None
        self._reconnect_task: asyncio.Task | None = None
        self._closing = False

        self.stale_timeout: float = (
            conf_entry.options.get(CONF_STALE_TIMEOUT, DEFAULT_STALE_TIMEOUT) * 60
        )
        self._stale = False
        self._connected_at = time.monotonic()
        self._last_data: float | None = None
        self._last_data_utc: datetime | None = None
        self._last_data_notified = float("-inf")
        self._disconnected_since: float | None = None
        self._issue_id = f"{ISSUE_CONNECTION_LOST}_{conf_entry.entry_id}"

        self._writers: dict[int, _UnitWriter] = {}

    def _register_bluetooth_callback(self) -> None:
        self._cancel_bluetooth_callback = bluetooth.async_register_callback(
            self.hass,
            self._bluetooth_callback,
            {"address": self.address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def connect(self) -> None:
        """Connect initially to the Casmabi network."""
        try:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if not device:
                raise BluetoothDeviceNotFoundError  # noqa: TRY301

            self._casa.registerDisconnectCallback(self._casa_disconnect)
            self._casa.registerUnitChangedHandler(self._unit_changed_handler)
            self._casa.registerSwitchEventHandler(self._switch_event_handler)

            await self._casa.connect(device, self.password)
        except BluetoothDeviceNotFoundError as err:
            raise ConfigEntryNotReady(
                f"Network with address {self.address} wasn't found"
            ) from err
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed(
                f"Failed to authenticate to network {self.address}"
            ) from err
        except (UnsupportedProtocolVersion, NetworkNotFoundError) as err:
            raise ConfigEntryError(
                f"Network {self.address} can't be used: {describe_error(err)}"
            ) from err
        except _TRANSIENT_CONNECT_ERRORS as err:
            raise ConfigEntryNotReady(
                f"Failed to connect to network {self.address}: {describe_error(err)}"
            ) from err
        except Exception as err:  # pylint: disable=broad-except
            raise ConfigEntryError(
                f"Unexpected error creating network {self.address}: {describe_error(err)}"
            ) from err

        self._on_connected()

        # Only register bluetooth callback after connection.
        # Otherwise we get an immediate callback and attempt two connections at once.
        if not self._cancel_bluetooth_callback:
            self._register_bluetooth_callback()

    async def reconnect(self) -> None:
        """Reconnect to the Casambi network until it works or the entry is unloaded.

        casambi-bt has no operation to request unit states. The network reports
        the state of all units after (re)authenticating, which repopulates them.
        """
        backoff: float = RECONNECT_BACKOFF_START
        attempt = 0
        while True:
            attempt += 1
            try:
                device = bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                )
                if not device:
                    raise BluetoothDeviceNotFoundError  # noqa: TRY301

                await self._casa.reconnect(device)
            except asyncio.CancelledError:
                _LOGGER.debug("Reconnect task cancelled.")
                raise
            except AuthenticationError:
                _LOGGER.exception(
                    "Authentication to %s failed while reconnecting.", self.address
                )
                self.conf_entry.async_start_reauth(self.hass)
                return
            except BluetoothDeviceNotFoundError:
                # Sometimes HA notifications seem not to work.
                # We are still registered for HA notifications but retrying very seldomly should be fine.
                backoff = max(backoff, RECONNECT_BACKOFF_NOT_FOUND)
                _LOGGER.info(
                    "Reconnect attempt %d: no connectable Bluetooth adapter or proxy sees %s.",
                    attempt,
                    self.address,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Reconnect attempt %d to %s failed: %s",
                    attempt,
                    self.address,
                    describe_error(err),
                )
            else:
                _LOGGER.info(
                    "Reconnected to %s after %d attempt(s).", self.address, attempt
                )
                self._on_connected()
                return

            self._check_repair_issue()
            delay = jittered(backoff)
            _LOGGER.debug("Next reconnect attempt in %.1f s.", delay)
            await asyncio.sleep(delay)
            backoff = next_backoff(backoff)

    @property
    def available(self) -> bool:
        """Return True if the controller is connected and data is flowing."""
        return self._casa.connected and not self._stale

    @property
    def last_data_received(self) -> datetime | None:
        """Return when data was last received from the network."""
        return self._last_data_utc

    def get_units(
        self, control_types: list[UnitControlType] | None = None
    ) -> Iterable[Unit]:
        """Return all units in the network optionally filtered by control type."""

        if not control_types:
            return self._casa.units

        return filter(
            lambda u: any(uc.type in control_types for uc in u.unitType.controls),  # type: ignore[arg-type]
            self._casa.units,
        )

    def get_groups(self) -> Iterable[Group]:
        """Return all groups in the network."""

        return self._casa.groups

    def get_scenes(self) -> Iterable[Scene]:
        """Return all scenes in the network."""

        return self._casa.scenes

    async def disconnect(self) -> None:
        """Disconnects from the controller and disables automatic reconnect."""
        self._closing = True
        if (
            self._reconnect_task is not None
            and not self._reconnect_task.cancelled()
            and not self._reconnect_task.done()
        ):
            self._reconnect_task.cancel()
            try:
                await asyncio.wait_for(self._reconnect_task, 5)
            except asyncio.CancelledError:
                pass
            except TimeoutError:
                _LOGGER.debug(
                    "Timeout while cancelling reconnect as part of disconnect."
                )
            except Exception:
                _LOGGER.debug(
                    "Got exception when cancelling reconnect. Ignoring.", exc_info=True
                )

        if self._cancel_bluetooth_callback is not None:
            self._cancel_bluetooth_callback()
            self._cancel_bluetooth_callback = None

        # This needs to happen before we disconnect.
        # We don't want to be informed about disconnects initiated by us.
        self._casa.unregisterDisconnectCallback(self._casa_disconnect)

        try:
            await self._casa.disconnect()
        except Exception:
            _LOGGER.exception("Error during disconnect.")
        self._casa.unregisterUnitChangedHandler(self._unit_changed_handler)
        self._casa.unregisterSwitchEventHandler(self._switch_event_handler)
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    @callback
    def _casa_disconnect(self) -> None:
        _LOGGER.info("Lost connection to %s.", self.address)
        if self._disconnected_since is None:
            self._disconnected_since = time.monotonic()
        self._notify_status()
        self._schedule_reconnect()

    @callback
    def _on_connected(self) -> None:
        self._stale = False
        self._disconnected_since = None
        self._connected_at = time.monotonic()
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        self._notify_status()

    def _check_repair_issue(self) -> None:
        if self._disconnected_since is None:
            self._disconnected_since = time.monotonic()
        down_for = time.monotonic() - self._disconnected_since
        if down_for < REPAIR_ISSUE_AFTER:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_CONNECTION_LOST,
            translation_placeholders={
                "name": self.conf_entry.title,
                "address": self.address,
                "minutes": str(int(down_for // 60)),
            },
        )

    def start_watchdog(self) -> None:
        """Start checking periodically that the connection still delivers data."""
        self.conf_entry.async_on_unload(
            async_track_time_interval(
                self.hass,
                self._watchdog,
                timedelta(seconds=WATCHDOG_INTERVAL),
                name="Casambi staleness watchdog",
            )
        )

    @callback
    def _watchdog(self, _now: datetime | None = None) -> None:
        """Probe the link if it claims to be connected but nothing arrives.

        casambi-bt has no read or ping operation, so the only probe that doesn't
        write a light state is a disconnect and reconnect.
        """
        if (
            self._closing
            or not self.stale_timeout
            or self._stale
            or not self._casa.connected
        ):
            return
        last = max(self._last_data or self._connected_at, self._connected_at)
        silent_for = time.monotonic() - last
        if silent_for < self.stale_timeout:
            return
        _LOGGER.warning(
            "No data from %s for %d s although the link reports connected. Reconnecting.",
            self.address,
            silent_for,
        )
        self._stale = True
        if self._disconnected_since is None:
            self._disconnected_since = time.monotonic()
        self._notify_status()
        self._schedule_reconnect()

    def register_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Register a callback for unit updates.

        :param unit: The unit for which changes should be reported.
        :param c: The callback.
        """
        self._callback_map.setdefault(unit.deviceId, []).append(c)

    def unregister_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Unregister a callback for unit updates.

        :param unit: The unit for which changes should no longer be reported.
        :param c: The callback.
        """
        self._callback_map[unit.deviceId].remove(c)

    def register_status_listener(self, c: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for connection status changes.

        :param c: The callback.
        :return: A function that unregisters the callback.
        """
        self._status_listeners.append(c)
        return lambda: self._status_listeners.remove(c)

    @callback
    def _notify_status(self) -> None:
        for c in list(self._status_listeners):
            c()

    @callback
    def _data_received(self) -> None:
        now = time.monotonic()
        self._last_data = now
        self._last_data_utc = dt_util.utcnow()
        if now - self._last_data_notified >= DATA_NOTIFY_INTERVAL:
            self._last_data_notified = now
            self._notify_status()

    @callback
    def _unit_changed_handler(self, unit: Unit) -> None:
        # casambi-bt also reports every unit as offline through this handler when
        # the connection drops, so only reports of online units count as data.
        if unit.online:
            self._data_received()
        self._dispatch_unit(unit)

    @callback
    def _switch_event_handler(self, _event: Any) -> None:
        self._data_received()

    @callback
    def _dispatch_unit(self, unit: Unit) -> None:
        if unit.deviceId not in self._callback_map:
            return
        for c in self._callback_map[unit.deviceId]:
            c(unit)

    @callback
    def _bluetooth_callback(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        if not self._casa.connected and service_info.connectable:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._closing:
            _LOGGER.debug("Not reconnecting because the entry is unloading.")
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = self.conf_entry.async_create_background_task(
                self.hass, self.reconnect(), "Reconnect"
            )

    async def async_write_slider_channels(
        self, unit: Unit, values: Mapping[int, int]
    ) -> None:
        """Set some 8 bit SLIDER channels of a unit and keep the others as they are.

        Writes to one unit are serialized and at least ``WRITE_MIN_INTERVAL``
        apart. Values that arrive while a write waits are merged into it, the
        last value per channel wins.

        :param unit: The unit to write to.
        :param values: State byte index -> value in range [0, 255].
        :raises ValueError: A channel or value is invalid.
        :raises HomeAssistantError: The state couldn't be written.
        """
        channels = slider_channels(unit)
        for index, value in values.items():
            if index not in channels:
                raise ValueError(f"Byte {index} is not a slider channel of {unit.name}")
            if not 0 <= value <= UnitState.SLIDER_MAX:
                raise ValueError(f"Value {value} for byte {index} is out of range")
        if not values:
            return

        writer = self._writers.setdefault(unit.deviceId, _UnitWriter())
        writer.pending.update(values)
        async with writer.lock:
            if not writer.pending:
                # A write that was waiting for the lock already sent our values.
                if writer.last_error is not None:
                    raise writer.last_error
                return

            delay = writer.last_write + WRITE_MIN_INTERVAL - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

            pending, writer.pending = writer.pending, {}
            writer.last_error = None
            try:
                await self._write_state(unit, pending, writer.last_write)
            except HomeAssistantError as err:
                writer.last_error = err
                raise
            finally:
                writer.last_write = time.monotonic()

    async def _write_state(
        self, unit: Unit, values: dict[int, int], last_write: float
    ) -> None:
        if not self.available:
            raise HomeAssistantError(f"Network {self.address} is not connected")

        raw = unit.state.raw_state if unit.state is not None else None
        if raw is None:
            if not set(slider_channels(unit)) <= values.keys():
                raise HomeAssistantError(
                    f"The state of {unit.name} is unknown until it reports it, "
                    "so a single channel can't be set without guessing the others"
                )
            # Every channel is overwritten, the rest keeps the control defaults.
            raw = unit.getStateAsBytes(UnitState())

        expected = unit.unitType.stateLength
        if len(raw) != expected:
            raise HomeAssistantError(
                f"Refusing to write {unit.name}: state has {len(raw)} bytes, expected {expected}"
            )

        state = bytearray(raw)
        for index, value in values.items():
            state[index] = value
        data = bytes(state)

        _LOGGER.debug(
            "Writing state %s to unit %s (%d), %.2f s after the previous write.",
            data.hex(),
            unit.name,
            unit.deviceId,
            time.monotonic() - last_write,
        )
        try:
            await self._casa._send(unit, data, OpCode.SetState)  # noqa: SLF001
        except (BluetoothError, ConnectionStateError) as err:
            _LOGGER.info("Triggering reconnect after write failed.")
            self._schedule_reconnect()
            raise HomeAssistantError(
                f"Failed to write state to {unit.name}: {describe_error(err)}"
            ) from err

        # Only reflect the new state once it was sent successfully.
        unit.setStateFromBytes(data)
        self._dispatch_unit(unit)


class CasambiProxy:
    """Proxy the write operations so that bluetooth errors automatically trigger a reconnect."""

    def __init__(self, api: CasambiApi, casa: Casambi) -> None:
        """Initialize a CasambiProxy."""
        self._api = api
        self._casa = casa

    def __getattr__(self, name: str) -> Any:
        """Wrap all async calls to turn a BluetoothError into a reconnect and a visible error."""
        attr = getattr(self._casa, name)

        if inspect.iscoroutinefunction(attr):

            async def async_wrapper(*args, **kwargs):
                try:
                    return await attr(*args, **kwargs)
                except BluetoothError as err:
                    _LOGGER.debug("Bluetooth error during write.", exc_info=True)
                    _LOGGER.info("Triggering reconnect after write failed.")
                    self._api._schedule_reconnect()  # noqa: SLF001
                    raise HomeAssistantError(
                        f"Failed to send command: {describe_error(err)}"
                    ) from err

            return async_wrapper

        return attr
