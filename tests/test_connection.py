"""Tests for connection handling: setup errors, reconnect, watchdog, availability."""

import asyncio
import time
from unittest.mock import MagicMock, patch

from CasambiBt import Unit
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothError,
    NetworkNotFoundError,
    ProtocolError,
    UnsupportedProtocolVersion,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import (
    CasambiApi,
    describe_error,
    jittered,
    next_backoff,
)
from custom_components.casambi_bt.const import (
    DOMAIN,
    RECONNECT_BACKOFF_MAX,
    RECONNECT_BACKOFF_START,
    REPAIR_ISSUE_AFTER,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import issue_registry as ir

from .conftest import ADDRESS, STATE_HALF, disconnect_callback, unit_changed_handler

# Operations that change light state. The watchdog must never call them.
WRITE_METHODS = {
    "_send",
    "setUnitState",
    "setLevel",
    "turnOn",
    "turnOff",
    "switchToScene",
}


def _api(hass: HomeAssistant, entry: MockConfigEntry) -> CasambiApi:
    return CasambiApi(hass, entry, ADDRESS, "pw")


def test_backoff_schedule() -> None:
    """Backoff doubles from the start value and is capped."""
    schedule = [RECONNECT_BACKOFF_START]
    for _ in range(10):
        schedule.append(next_backoff(schedule[-1]))
    assert schedule[:6] == [5, 10, 20, 40, 80, 160]
    assert schedule[6:] == [RECONNECT_BACKOFF_MAX] * 5


def test_jitter_bounds() -> None:
    """Jitter stays within 20 % of the backoff."""
    for _ in range(200):
        assert 80 <= jittered(100) <= 120


def test_describe_error_keeps_cause() -> None:
    """The underlying error of a wrapped exception is part of the description."""
    try:
        try:
            raise OSError("GATT error=133")
        except OSError as inner:
            raise BluetoothError("exchangeKey failed") from inner
    except BluetoothError as err:
        text = describe_error(err)
    assert "exchangeKey failed" in text
    assert "GATT error=133" in text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (BluetoothError("gatt 133"), ConfigEntryNotReady),
        (ProtocolError("bad packet"), ConfigEntryNotReady),
        (TimeoutError(), ConfigEntryNotReady),
        (AuthenticationError("bad password"), ConfigEntryAuthFailed),
        (UnsupportedProtocolVersion("v1"), ConfigEntryError),
        (NetworkNotFoundError("gone"), ConfigEntryError),
        (RuntimeError("surprise"), ConfigEntryError),
    ],
)
async def test_connect_error_mapping(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    error: Exception,
    expected: type[Exception],
) -> None:
    """Transient errors are retried by HA, the rest are not."""
    mock_casa.connect.side_effect = error
    with pytest.raises(expected) as exc_info:
        await _api(hass, config_entry).connect()
    # ConfigEntryAuthFailed is a ConfigEntryError, make sure we got exactly what we want.
    assert type(exc_info.value) is expected
    assert exc_info.value.__cause__ is error
    if expected is not ConfigEntryAuthFailed:
        assert repr(error) in str(exc_info.value)


async def test_connect_device_not_found(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """A BLE device that isn't visible is a transient problem."""
    mock_bluetooth["from_address"].return_value = None
    with pytest.raises(ConfigEntryNotReady):
        await _api(hass, config_entry).connect()


async def test_setup_retries_on_transient_error(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """The entry goes into setup retry instead of failing permanently."""
    mock_casa.connect.side_effect = BluetoothError("proxy rebooted")
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_reconnect_backoff_until_success(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """Failures of any kind are retried with growing delays until one works."""
    api = _api(hass, config_entry)
    await api.connect()
    mock_casa.reconnect.side_effect = [
        BluetoothError("gatt 133"),
        ProtocolError("bad key exchange"),
        RuntimeError("unexpected"),
        None,
    ]
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    with (
        patch("custom_components.casambi_bt.asyncio.sleep", fake_sleep),
        patch("custom_components.casambi_bt.random.uniform", return_value=0),
    ):
        await api.reconnect()

    assert delays == [5, 10, 20]
    assert mock_casa.reconnect.await_count == 4


async def test_reconnect_device_not_found_slows_down(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """While the device isn't seen at all retries are at least a minute apart."""
    api = _api(hass, config_entry)
    await api.connect()
    mock_bluetooth["from_address"].side_effect = [None, None, MagicMock()]
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    with (
        patch("custom_components.casambi_bt.asyncio.sleep", fake_sleep),
        patch("custom_components.casambi_bt.random.uniform", return_value=0),
    ):
        await api.reconnect()

    assert delays == [60, 120]
    assert mock_casa.reconnect.await_count == 1


async def test_reconnect_cancelled_on_unload(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """Disconnecting stops the retry loop and no new loop can start."""
    api = _api(hass, config_entry)
    await api.connect()
    mock_casa.connected = False
    mock_casa.reconnect.side_effect = BluetoothError("still down")

    with patch("custom_components.casambi_bt.jittered", return_value=0.01):
        disconnect_callback(mock_casa)()
        task = api._reconnect_task
        assert task is not None
        await asyncio.sleep(0.05)
        assert mock_casa.reconnect.await_count >= 2

        await api.disconnect()
        assert task.done()
        calls = mock_casa.reconnect.await_count
        await asyncio.sleep(0.05)
        assert mock_casa.reconnect.await_count == calls

        api._schedule_reconnect()
        assert api._reconnect_task is task


async def test_repair_issue_after_long_outage(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """A repair issue appears after a long outage and goes away on reconnect."""
    api = _api(hass, config_entry)
    await api.connect()
    issue_id = f"connection_lost_{config_entry.entry_id}"
    registry = ir.async_get(hass)

    api._disconnected_since = time.monotonic() - 60
    api._check_repair_issue()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    api._disconnected_since = time.monotonic() - REPAIR_ISSUE_AFTER - 1
    api._check_repair_issue()
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "connection_lost"

    api._on_connected()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_watchdog_probes_without_writing(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
) -> None:
    """A silent link is marked stale and reconnected, but no state is written."""
    api = _api(hass, config_entry)
    await api.connect()
    api.stale_timeout = 600
    api._connected_at = time.monotonic() - 601
    release = asyncio.Event()

    async def slow_reconnect(_device: object) -> None:
        await release.wait()

    mock_casa.reconnect.side_effect = slow_reconnect

    api._watchdog()
    assert not api.available
    assert api._reconnect_task is not None
    release.set()
    await api._reconnect_task

    mock_casa.reconnect.assert_awaited_once()
    called = {c[0].split(".")[0] for c in mock_casa.mock_calls}
    assert not called & WRITE_METHODS
    assert api.available


async def test_watchdog_quiet_when_data_flows(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Recent data or a disabled watchdog never trigger a probe."""
    api = _api(hass, config_entry)
    await api.connect()
    api.stale_timeout = 600
    api._connected_at = time.monotonic() - 601

    slider_unit.setStateFromBytes(STATE_HALF)
    unit_changed_handler(mock_casa)(slider_unit)
    assert api.last_data_received is not None
    api._watchdog()
    assert api._reconnect_task is None

    api._last_data = time.monotonic() - 601
    api.stale_timeout = 0
    api._watchdog()
    assert api._reconnect_task is None
    assert api.available


async def test_offline_report_is_not_data(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """casambi-bt reports units offline on disconnect, that isn't received data."""
    api = _api(hass, config_entry)
    await api.connect()
    slider_unit._online = False
    unit_changed_handler(mock_casa)(slider_unit)
    assert api.last_data_received is None


async def test_availability_follows_connection(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """All entities, scenes included, turn unavailable when the link drops."""
    slider_unit.setStateFromBytes(STATE_HALF)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    light = "light.kitchen"
    channel = "light.kitchen_channel_1"
    scene = "scene.kitchen_network_all_on"
    status = "binary_sensor.kitchen_network_status"
    last_data = "sensor.kitchen_network_last_data_received"

    assert hass.states.get(light).state == STATE_ON
    assert hass.states.get(channel).state == STATE_ON
    assert hass.states.get(scene).state != STATE_UNAVAILABLE
    assert hass.states.get(status).state == STATE_ON
    assert hass.states.get(last_data) is not None

    mock_casa.connected = False
    # Keep the reconnect loop from finishing so we can look at the outage.
    mock_casa.reconnect.side_effect = BluetoothError("down")
    with patch("custom_components.casambi_bt.jittered", return_value=3600):
        disconnect_callback(mock_casa)()
        await hass.async_block_till_done()

        assert hass.states.get(light).state == STATE_UNAVAILABLE
        assert hass.states.get(channel).state == STATE_UNAVAILABLE
        assert hass.states.get(scene).state == STATE_UNAVAILABLE
        assert hass.states.get(status).state == STATE_OFF

        api = hass.data[DOMAIN][config_entry.entry_id]
        mock_casa.connected = True
        api._on_connected()
        await hass.async_block_till_done()

    assert hass.states.get(light).state == STATE_ON
    assert hass.states.get(scene).state != STATE_UNAVAILABLE
    assert hass.states.get(status).state == STATE_ON

    assert await hass.config_entries.async_unload(config_entry.entry_id)
