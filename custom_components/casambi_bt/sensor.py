"""Sensor implementation for Casambi."""

from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, CasambiApi
from .entities import CasambiNetworkEntity

LAST_DATA_SENSOR = SensorEntityDescription(
    key="last_data",
    name="Last data received",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the diagnostic sensors."""
    api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities([CasambiLastDataSensor(api, LAST_DATA_SENSOR)])


class CasambiLastDataSensor(SensorEntity, CasambiNetworkEntity):
    """When the network last sent data (a unit state or switch event).

    If this stops moving while the status sensor says connected, the link is
    stale. The value is updated at most once a minute.
    """

    def __init__(self, api: CasambiApi, description: SensorEntityDescription):
        """Initialize the sensor."""
        super().__init__(api=api, description=description)

    @property
    def native_value(self) -> datetime | None:
        """Return the time data was last received."""
        return self._api.last_data_received

    @property
    def available(self) -> bool:
        """Stay available so that the last value is visible during an outage."""
        return True
