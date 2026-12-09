"""Support for Casambi compatible lights."""

from abc import ABCMeta
from copy import copy
import logging
from typing import Any, Final, cast

from CasambiBt import ColorSource, Group, Unit, UnitControlType, UnitState

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_XY_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CasambiApi, slider_channels
from .const import CONF_CHANNEL_NAMES, CONF_IMPORT_GROUPS, DOMAIN
from .entities import (
    CasambiEntity,
    CasambiNetworkGroup,
    CasambiUnitEntity,
    TypedEntityDescription,
)

CASA_LIGHT_CTRL_TYPES: Final[list[UnitControlType]] = [
    UnitControlType.DIMMER,
    UnitControlType.RGB,
    UnitControlType.WHITE,
    UnitControlType.ONOFF,
    UnitControlType.TEMPERATURE,
    UnitControlType.SLIDER,
]

_LOGGER = logging.getLogger(__name__)


def _is_slider_only(unit: Unit) -> bool:
    """Return True if the brightness of a unit is only reachable via SLIDER.

    Some fixtures expose their channels as ``slider`` controls and have no
    ``dimmer`` control at all, e.g. the Entity Elettronica EN1812 in
    ``EXT/Elements`` mode which reports eight ``slider`` controls.
    """
    return (
        unit.unitType.get_control(UnitControlType.DIMMER) is None
        and unit.unitType.get_control(UnitControlType.SLIDER) is not None
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the Casambi light entities."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]

    units = list(casa_api.get_units(CASA_LIGHT_CTRL_TYPES))
    light_entities: list[LightEntity] = [CasambiLightUnit(casa_api, u) for u in units]

    configured_names: dict[str, list[str]] = config_entry.options.get(
        CONF_CHANNEL_NAMES, {}
    )
    for unit in units:
        if not _is_slider_only(unit):
            continue
        light_entities.extend(
            CasambiSliderChannelLight(casa_api, unit, index, name, enabled)
            for index, name, enabled in channel_entity_names(
                slider_channels(unit), configured_names.get(unit.uuid)
            )
        )

    group_entities: list[CasambiLight] = []
    if config_entry.data[CONF_IMPORT_GROUPS]:
        group_entities = [CasambiLightGroup(casa_api, g) for g in casa_api.get_groups()]

    async_add_entities(light_entities + group_entities)


def channel_entity_names(
    channels: list[int], configured: list[str] | None
) -> list[tuple[int, str, bool]]:
    """Return (byte index, name, enabled by default) for each channel.

    Without configured names every channel is enabled as "Channel N". With
    names, channels without a (non empty) name are created disabled.
    """
    result = []
    for position, index in enumerate(channels):
        name = ""
        if configured is not None and position < len(configured):
            name = configured[position].strip()
        result.append(
            (index, name or f"Channel {position + 1}", configured is None or bool(name))
        )
    return result


def _raw_channels(unit: Unit) -> bytes | None:
    """Return the unit's last raw state if it is known and well formed."""
    if unit.state is None or unit.state.raw_state is None:
        return None
    raw = unit.state.raw_state
    if len(raw) != unit.unitType.stateLength:
        return None
    return raw


class CasambiLight(CasambiEntity, LightEntity, metaclass=ABCMeta):
    """Defines a Casambi light entity base class.

    This class contains common functionality for units and groups.
    """

    def __init__(
        self, api: CasambiApi, description: TypedEntityDescription, obj: Group | Unit
    ) -> None:
        """Initialize a Casambi light entity base class."""

        # Effects and transitions aren't supported
        self._attr_supported_features = LightEntityFeature(0)

        self._attr_color_mode = self._mode_helper(self.supported_color_modes)

        self._obj: Group | Unit
        super().__init__(api, description, obj)

    def _capabilities_helper(self, unit: Unit) -> set[ColorMode]:
        supported: set[ColorMode] = set()
        unit_modes = [uc.type for uc in unit.unitType.controls]

        if UnitControlType.RGB in unit_modes and UnitControlType.WHITE in unit_modes:
            supported.add(ColorMode.RGBW)
        elif UnitControlType.RGB in unit_modes:
            supported.add(ColorMode.RGB)
        if UnitControlType.TEMPERATURE in unit_modes:
            supported.add(ColorMode.COLOR_TEMP)
        if UnitControlType.XY in unit_modes:
            supported.add(ColorMode.XY)

        if len(supported) == 0:
            if (
                UnitControlType.DIMMER in unit_modes
                or UnitControlType.SLIDER in unit_modes
            ):
                supported.add(ColorMode.BRIGHTNESS)
            elif UnitControlType.ONOFF in unit_modes:
                supported.add(ColorMode.ONOFF)
            else:
                supported.add(ColorMode.UNKNOWN)

        return supported

    def _mode_helper(self, modes: set[ColorMode] | set[str] | None) -> ColorMode:
        if modes:
            if ColorMode.RGBW in modes:
                return ColorMode.RGBW
            if ColorMode.RGB in modes:
                return ColorMode.RGB
            if ColorMode.XY in modes:
                return ColorMode.XY
            if ColorMode.COLOR_TEMP in modes:
                return ColorMode.COLOR_TEMP
            if ColorMode.BRIGHTNESS in modes:
                return ColorMode.BRIGHTNESS
            if ColorMode.ONOFF in modes:
                return ColorMode.ONOFF
        return ColorMode.UNKNOWN

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the entity of."""
        await self._api.casa.turnOff(self._obj)


class CasambiLightUnit(CasambiLight, CasambiUnitEntity):
    """Defines a Casambi light entity."""

    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize a Casambi light entity."""
        self._attr_supported_color_modes = self._capabilities_helper(unit)

        temp_control = unit.unitType.get_control(UnitControlType.TEMPERATURE)
        if temp_control is not None:
            self._attr_min_color_temp_kelvin = temp_control.min  # type: ignore[assignment]
            self._attr_max_color_temp_kelvin = temp_control.max  # type: ignore[assignment]

        desc = TypedEntityDescription(key=unit.uuid, name=None, entity_type="light")

        self._obj: Unit
        super().__init__(api, desc, unit)

    @property
    def is_on(self) -> bool:
        """Return True if the unit is on."""
        unit = cast("Unit", self._obj)
        if _is_slider_only(unit) and (level := self._slider_level(unit)) is not None:
            return level > 0
        # Unit.is_on has branches for ONOFF and DIMMER but none for SLIDER, so a
        # slider-only unit falls through to the raw protocol flag, which stays
        # True while the slider sits at 0. Mirror the DIMMER branch here.
        if _is_slider_only(unit) and unit.state is not None:
            return unit.is_on and bool(unit.state.slider)
        return unit.is_on

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the unit."""
        unit = cast("Unit", self._obj)
        if unit.state is None:
            return None
        if _is_slider_only(unit):
            level = self._slider_level(unit)
            return level if level is not None else unit.state.slider
        return unit.state.dimmer

    @staticmethod
    def _slider_level(unit: Unit) -> int | None:
        """Return the brightest channel of a slider-only unit.

        UnitState.slider only holds the last SLIDER control of the state, which
        may be an unused channel, so read the channels from the raw state.
        """
        channels = slider_channels(unit)
        raw = _raw_channels(unit)
        if not channels or raw is None:
            return None
        return max(raw[i] for i in channels)

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the unit."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgbw color of the unit."""
        unit = cast("Unit", self._obj)
        if (
            unit.state is not None
            and unit.state.rgb is not None
            and unit.state.white is not None
        ):
            return (*unit.state.rgb, unit.state.white)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the unit."""
        unit = cast("Unit", self._obj)
        if _is_slider_only(unit) and (channels := slider_channels(unit)):
            # All channels at once, through the same guarded writer as the
            # per-channel entities.
            level = kwargs.get(ATTR_BRIGHTNESS, UnitState.SLIDER_MAX)
            await self._api.async_write_slider_channels(
                unit, dict.fromkeys(channels, level)
            )
            return

        state = copy(unit.state)
        if not state:
            state = UnitState()

        # According to docs (https://developers.home-assistant.io/docs/core/entity/light#turn-on-light-device)
        # we only ever get a single color attribute but there may be other non-color ones.
        set_state = False
        if ATTR_BRIGHTNESS in kwargs:
            if _is_slider_only(unit):
                state.slider = kwargs[ATTR_BRIGHTNESS]
            else:
                state.dimmer = kwargs[ATTR_BRIGHTNESS]
            set_state = True
        if ATTR_RGBW_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGBW_COLOR][:3]
            state.white = kwargs[ATTR_RGBW_COLOR][3]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_RGB_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGB_COLOR]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            state.temperature = kwargs[ATTR_COLOR_TEMP_KELVIN]
            state.colorsource = ColorSource.TEMPERATURE
            set_state = True
        if ATTR_XY_COLOR in kwargs:
            state.xy = kwargs[ATTR_XY_COLOR]
            state.colorsource = ColorSource.XY
            set_state = True

        # Casambi.turnOn() asks the unit to restore its last level, which a unit
        # without a DIMMER control doesn't track. Drive the slider instead.
        if not set_state and _is_slider_only(unit):
            state.slider = UnitState.SLIDER_MAX
            set_state = True

        if set_state:
            await self._api.casa.setUnitState(unit, state)
        else:
            await self._api.casa.turnOn(self._obj)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the unit."""
        unit = cast("Unit", self._obj)
        if _is_slider_only(unit) and (channels := slider_channels(unit)):
            await self._api.async_write_slider_channels(
                unit, dict.fromkeys(channels, 0)
            )
            return
        # Casambi.turnOff() falls back to setLevel() for units without an ONOFF
        # control, which has nothing to act on without a DIMMER control either.
        if _is_slider_only(unit):
            state = copy(unit.state)
            if not state:
                state = UnitState()
            state.slider = 0
            await self._api.casa.setUnitState(unit, state)
            return

        await super().async_turn_off(**kwargs)


class CasambiSliderChannelLight(CasambiUnitEntity, LightEntity):
    """One 8 bit SLIDER channel (state byte) of a slider-only unit.

    Units like the Entity Elettronica EN1812 drive an independent output per
    slider. The state stays unknown until the unit reports its raw state, so a
    write never has to guess the other channels.
    """

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature(0)

    def __init__(
        self, api: CasambiApi, unit: Unit, index: int, name: str, enabled: bool
    ) -> None:
        """Initialize a channel light for state byte ``index`` of ``unit``."""
        desc = TypedEntityDescription(
            key=f"{unit.uuid}-channel-{index}",
            name=name,
            entity_type=f"channel-{index}",
            entity_registry_enabled_default=enabled,
        )
        self._index = index
        self._obj: Unit
        super().__init__(api, desc, unit)

    @property
    def brightness(self) -> int | None:
        """Return the channel level or None while it is unknown."""
        raw = _raw_channels(cast("Unit", self._obj))
        if raw is None:
            return None
        return raw[self._index]

    @property
    def is_on(self) -> bool | None:
        """Return True if the channel is above 0, None while it is unknown."""
        brightness = self.brightness
        if brightness is None:
            return None
        return brightness > 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Set the channel, to full brightness if no brightness is given."""
        level = kwargs.get(ATTR_BRIGHTNESS, UnitState.SLIDER_MAX)
        await self._api.async_write_slider_channels(
            cast("Unit", self._obj), {self._index: level}
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Set the channel to 0."""
        await self._api.async_write_slider_channels(
            cast("Unit", self._obj), {self._index: 0}
        )


class CasambiLightGroup(CasambiLight, CasambiNetworkGroup):
    """Defines a Casambi group entity."""

    def __init__(self, api: CasambiApi, group: Group) -> None:
        """Initialize a Casambi group entity."""

        # Find union of supported color modes.
        supported_modes: set[ColorMode] = set()
        for unit in group.units:
            supported_modes = supported_modes.union(self._capabilities_helper(unit))

        if len(supported_modes) == 0:
            supported_modes.add(ColorMode.UNKNOWN)
        self._attr_supported_color_modes = supported_modes

        desc = TypedEntityDescription(
            key=str(group.groudId), name=group.name, entity_type="light"
        )

        super().__init__(api, desc, group)

    @property
    def is_on(self) -> bool:
        """Return True if any unit in the group is on."""
        return any(u.is_on for u in self._unit_map.values())

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.DIMMER)
                and unit.state is not None
            ):
                return unit.state.dimmer
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.state is not None
            ):
                return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgw color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.unitType.get_control(UnitControlType.WHITE)
                and unit.state is not None
            ):
                return (*unit.state.rgb, unit.state.white)  # type: ignore[misc]
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.TEMPERATURE)
                and unit.state is not None
            ):
                return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if unit.unitType.get_control(UnitControlType.XY) and unit.state is not None:
                return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on all units in the group."""
        was_set = False
        if ATTR_BRIGHTNESS in kwargs:
            await self._api.casa.setLevel(self._obj, kwargs[ATTR_BRIGHTNESS])
            was_set = True
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            await self._api.casa.setTemperature(
                self._obj, kwargs[ATTR_COLOR_TEMP_KELVIN]
            )
            was_set = True
        if ATTR_RGB_COLOR in kwargs:
            await self._api.casa.setColor(self._obj, kwargs[ATTR_RGB_COLOR])
            was_set = True
        elif ATTR_RGBW_COLOR in kwargs:
            rgb, w = kwargs[ATTR_RGBW_COLOR][:3], kwargs[ATTR_RGBW_COLOR][3]
            await self._api.casa.setColor(self._obj, rgb)
            await self._api.casa.setWhite(self._obj, w)
            was_set = True

        if not was_set:
            await self._api.casa.turnOn(self._obj)
        elif ATTR_BRIGHTNESS not in kwargs:
            # Sync brightness for group so that everything turns on.
            # This might be a bit confusing because the rest isn't synced.
            if self.brightness is not None:
                await self._api.casa.setLevel(self._obj, self.brightness)
