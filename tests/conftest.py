"""Fixtures for the Casambi Bluetooth tests."""

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from CasambiBt import Casambi, Scene, Unit, UnitControl, UnitControlType, UnitType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.casambi_bt.const import CONF_IMPORT_GROUPS, DOMAIN
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant

ADDRESS = "AA:BB:CC:DD:EE:FF"

# State bytes stored in the scenes of the test network. They are known to be
# accepted by an EN1812, so they double as valid example states.
STATE_ALL_ON = bytes.fromhex("ffffffffffffffff")
STATE_HALF = bytes.fromhex("8181818181818181")
STATE_ALL_OFF = bytes.fromhex("0000000000000000")


def make_slider_unit(device_id: int = 1, uuid: str = "0011223344556677") -> Unit:
    """Return an EN1812 like unit with eight independent 8 bit sliders."""
    unit_type = UnitType(
        id=15603,
        model="EN1812",
        manufacturer="Entity Elettronica",
        mode="EXT/Elements",
        stateLength=8,
        controls=[
            UnitControl(UnitControlType.SLIDER, i * 8, 8, 0, False) for i in range(8)
        ],
    )
    unit = Unit(
        _typeId=15603,
        deviceId=device_id,
        uuid=uuid,
        address="aabbccddeeff",
        name="Kitchen",
        firmwareVersion="1.0",
        unitType=unit_type,
    )
    unit._online = True
    unit._on = True
    return unit


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> Generator[None]:
    """Enable loading the integration from custom_components."""
    return


@pytest.fixture
def slider_unit() -> Unit:
    """Return a slider-only unit without a known state."""
    return make_slider_unit()


@pytest.fixture
def mock_casa(slider_unit: Unit) -> Generator[MagicMock]:
    """Patch the Casambi client with a connected mock network."""
    casa = MagicMock(spec=Casambi)
    casa.connected = True
    casa.networkId = "net-1"
    casa.networkName = "Kitchen network"
    casa.units = [slider_unit]
    casa.groups = []
    casa.scenes = [Scene(1, "All on")]
    for name in (
        "connect",
        "reconnect",
        "disconnect",
        "_send",
        "setUnitState",
        "setLevel",
        "turnOn",
        "turnOff",
        "switchToScene",
    ):
        setattr(casa, name, AsyncMock())
    with patch("custom_components.casambi_bt.Casambi", return_value=casa):
        yield casa


@pytest.fixture
def mock_bluetooth() -> Generator[dict[str, Any]]:
    """Make the BLE device always visible without a real Bluetooth stack."""
    with (
        patch(
            "custom_components.casambi_bt.bluetooth.async_ble_device_from_address",
            return_value=MagicMock(address=ADDRESS),
        ) as from_address,
        patch(
            "custom_components.casambi_bt.bluetooth.async_register_callback",
            return_value=lambda: None,
        ),
    ):
        yield {"from_address": from_address}


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return a config entry added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen network",
        unique_id=ADDRESS,
        data={CONF_ADDRESS: ADDRESS, CONF_PASSWORD: "pw", CONF_IMPORT_GROUPS: False},
    )
    entry.add_to_hass(hass)
    # The real Bluetooth stack isn't needed, the client is mocked.
    hass.config.components.add("bluetooth_adapters")
    return entry


def disconnect_callback(casa: MagicMock):
    """Return the callback the integration registered for disconnects."""
    return casa.registerDisconnectCallback.call_args.args[0]


def unit_changed_handler(casa: MagicMock):
    """Return the handler the integration registered for unit changes."""
    return casa.registerUnitChangedHandler.call_args.args[0]
