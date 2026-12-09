"""Tests for slider channel lights and the guarded raw state writer."""

import asyncio
import time
from unittest.mock import MagicMock, patch

from CasambiBt import Unit
from CasambiBt._operation import OpCode
from CasambiBt.errors import BluetoothError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt import CasambiApi, slider_channels
from custom_components.casambi_bt.const import (
    CONF_CHANNEL_NAMES,
    CONF_STALE_TIMEOUT,
    DOMAIN,
)
from custom_components.casambi_bt.light import channel_entity_names
from homeassistant.components.light import ATTR_BRIGHTNESS
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import (
    ADDRESS,
    STATE_ALL_OFF,
    STATE_ALL_ON,
    STATE_HALF,
    unit_changed_handler,
)


async def _api(hass: HomeAssistant, entry: MockConfigEntry) -> CasambiApi:
    api = CasambiApi(hass, entry, ADDRESS, "pw")
    await api.connect()
    return api


def _sent(casa: MagicMock) -> list[bytes]:
    """Return the state payloads sent so far."""
    result = []
    for call in casa._send.await_args_list:
        _unit, data, opcode = call.args
        assert opcode is OpCode.SetState
        result.append(data)
    return result


def test_slider_channels(slider_unit: Unit) -> None:
    """All eight byte aligned sliders are channels."""
    assert slider_channels(slider_unit) == list(range(8))


def test_channel_names() -> None:
    """Default names enable everything, configured names hide the rest."""
    assert channel_entity_names([0, 1, 2], None) == [
        (0, "Channel 1", True),
        (1, "Channel 2", True),
        (2, "Channel 3", True),
    ]
    assert channel_entity_names([0, 1, 2], ["Pendant", "", " Spot "]) == [
        (0, "Pendant", True),
        (1, "Channel 2", False),
        (2, "Spot", True),
    ]
    assert channel_entity_names([0, 1, 2], ["Pendant"])[2] == (2, "Channel 3", False)


@pytest.mark.parametrize("state", [STATE_ALL_ON, STATE_HALF, STATE_ALL_OFF])
async def test_raw_state_capture(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
    state: bytes,
) -> None:
    """Each channel entity shows its own byte of the last reported raw state."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("light.kitchen_channel_1").state == STATE_UNKNOWN

    slider_unit.setStateFromBytes(state)
    unit_changed_handler(mock_casa)(slider_unit)
    await hass.async_block_till_done()

    for index in range(8):
        entity = hass.states.get(f"light.kitchen_channel_{index + 1}")
        assert entity.state == (STATE_ON if state[index] else STATE_OFF)
        assert entity.attributes.get(ATTR_BRIGHTNESS) == (state[index] or None)


async def test_channel_write_changes_only_its_byte(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Turning on one channel keeps every other byte of the reported state."""
    slider_unit.setStateFromBytes(STATE_HALF)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.kitchen_channel_3", ATTR_BRIGHTNESS: 100},
        blocking=True,
    )
    assert _sent(mock_casa) == [bytes.fromhex("8181648181818181")]
    # Optimistic update after the successful send.
    await hass.async_block_till_done()
    assert hass.states.get("light.kitchen_channel_3").attributes[ATTR_BRIGHTNESS] == 100

    await hass.services.async_call(
        "light", "turn_off", {"entity_id": "light.kitchen_channel_1"}, blocking=True
    )
    assert _sent(mock_casa)[-1] == bytes.fromhex("0081648181818181")


async def test_combined_light_sets_all_channels(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """The unit light still drives all channels at once, even while unknown."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": "light.kitchen"}, blocking=True
    )
    assert _sent(mock_casa) == [STATE_ALL_ON]
    mock_casa.setUnitState.assert_not_awaited()

    with patch("custom_components.casambi_bt.WRITE_MIN_INTERVAL", 0):
        await hass.services.async_call(
            "light", "turn_off", {"entity_id": "light.kitchen"}, blocking=True
        )
    assert _sent(mock_casa)[-1] == STATE_ALL_OFF
    await hass.async_block_till_done()
    assert hass.states.get("light.kitchen").state == STATE_OFF


async def test_channel_write_refused_while_state_unknown(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Without a reported state the other channels would be guessed, so refuse."""
    api = await _api(hass, config_entry)
    with pytest.raises(HomeAssistantError, match="unknown"):
        await api.async_write_slider_channels(slider_unit, {0: 255})
    mock_casa._send.assert_not_awaited()


@pytest.mark.parametrize(
    "values",
    [{0: 256}, {0: -1}, {8: 10}],
)
async def test_write_validation(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
    values: dict[int, int],
) -> None:
    """Out of range values and unknown channels are rejected before sending."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(STATE_HALF)
    with pytest.raises(ValueError):
        await api.async_write_slider_channels(slider_unit, values)
    mock_casa._send.assert_not_awaited()


async def test_write_refuses_wrong_state_length(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """A state that doesn't match stateLength is never written."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(bytes(5))
    with pytest.raises(HomeAssistantError, match="expected 8"):
        await api.async_write_slider_channels(slider_unit, {0: 1})
    mock_casa._send.assert_not_awaited()


async def test_write_refused_while_disconnected(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Nothing is sent while the link is down."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(STATE_HALF)
    mock_casa.connected = False
    with pytest.raises(HomeAssistantError, match="not connected"):
        await api.async_write_slider_channels(slider_unit, {0: 1})
    mock_casa._send.assert_not_awaited()


async def test_failed_write_keeps_state_and_reconnects(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """A failed send raises, leaves the state alone and triggers a reconnect."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(STATE_HALF)
    mock_casa._send.side_effect = BluetoothError("gatt 133")
    with (
        patch.object(api, "_schedule_reconnect") as reconnect,
        pytest.raises(HomeAssistantError, match="gatt 133"),
    ):
        await api.async_write_slider_channels(slider_unit, {0: 1})
    reconnect.assert_called_once()
    assert slider_unit.state.raw_state == STATE_HALF


async def test_writes_are_rate_limited_and_coalesced(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Rapid writes are spaced out and merged, last value per channel wins."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(STATE_ALL_OFF)
    send_times: list[float] = []

    async def record(*_args: object) -> None:
        send_times.append(time.monotonic())

    mock_casa._send.side_effect = record

    with patch("custom_components.casambi_bt.WRITE_MIN_INTERVAL", 0.1):
        await api.async_write_slider_channels(slider_unit, {0: 1})
        # A slider drag on channel 1 plus a change on channel 2, all at once.
        await asyncio.gather(
            api.async_write_slider_channels(slider_unit, {1: 10}),
            api.async_write_slider_channels(slider_unit, {1: 20}),
            api.async_write_slider_channels(slider_unit, {2: 5}),
            api.async_write_slider_channels(slider_unit, {1: 30}),
        )

    assert _sent(mock_casa) == [
        bytes.fromhex("0100000000000000"),
        bytes.fromhex("011e050000000000"),
    ]
    assert send_times[1] - send_times[0] >= 0.1


async def test_writes_are_serialized(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """A second write never overlaps a send that is still in flight."""
    api = await _api(hass, config_entry)
    slider_unit.setStateFromBytes(STATE_ALL_OFF)
    in_flight = 0
    max_in_flight = 0

    async def slow_send(*_args: object) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1

    mock_casa._send.side_effect = slow_send
    with patch("custom_components.casambi_bt.WRITE_MIN_INTERVAL", 0):
        first = asyncio.create_task(
            api.async_write_slider_channels(slider_unit, {0: 1})
        )
        await asyncio.sleep(0)
        await asyncio.gather(
            first, api.async_write_slider_channels(slider_unit, {1: 2})
        )

    assert max_in_flight == 1
    assert _sent(mock_casa)[-1] == bytes.fromhex("0102000000000000")


async def test_options_flow_names_channels(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Names set in the options rename channels, unnamed ones are disabled."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_STALE_TIMEOUT: 5, "Kitchen": "2 Pendant right, 6 Spot 4,,4 Spot 2"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {
        CONF_STALE_TIMEOUT: 5,
        CONF_CHANNEL_NAMES: {
            slider_unit.uuid: ["2 Pendant right", "6 Spot 4", "", "4 Spot 2"]
        },
    }
    await hass.async_block_till_done()

    # The entry reloaded with the new options.
    api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    assert api.stale_timeout == 300
    registry = er.async_get(hass)
    entries = {
        e.unique_id: e
        for e in er.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    prefix = f"net-1-unit-{slider_unit.uuid}-channel-"
    # Unique ids are stable: uuid and byte index.
    assert {f"{prefix}{i}" for i in range(8)} <= entries.keys()
    # The name follows the options, the entity_id stays the same.
    assert (
        hass.states.get("light.kitchen_channel_1").attributes["friendly_name"]
        == "Kitchen 2 Pendant right"
    )


async def test_unnamed_channels_disabled_on_first_setup(
    hass: HomeAssistant,
    mock_casa: MagicMock,
    mock_bluetooth: dict,
    slider_unit: Unit,
) -> None:
    """Channels beyond the configured names start out disabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen network",
        unique_id=ADDRESS,
        data={"address": ADDRESS, "password": "pw", "import_groups": False},
        options={CONF_CHANNEL_NAMES: {slider_unit.uuid: ["Pendant left", "Spot"]}},
    )
    entry.add_to_hass(hass)
    hass.config.components.add("bluetooth_adapters")
    slider_unit.setStateFromBytes(STATE_HALF)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    prefix = f"net-1-unit-{slider_unit.uuid}-channel-"
    states = {
        e.unique_id: e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert states[prefix + "0"].disabled_by is None
    assert states[prefix + "1"].disabled_by is None
    for index in range(2, 8):
        assert (
            states[prefix + str(index)].disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
    assert hass.states.get("light.kitchen_pendant_left").state == STATE_ON
