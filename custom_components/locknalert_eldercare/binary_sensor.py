"""Binary sensors: one per kind of LocknAlert alert, plus 'any alert active'."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import HouseholdStatus
from .const import ALERT_KEYS, DOMAIN, VITALS_DETAIL_KEYS, entry_unique_id
from .coordinator import LocknAlertConfigEntry, LocknAlertCoordinator
from .entity import LocknAlertEntity

# Read-only polling through one coordinator: no parallel update limit needed
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class LocknAlertBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a LocknAlert alert binary sensor."""

    is_on_fn: Callable[[HouseholdStatus], bool]


def _alert_flag(key: str) -> Callable[[HouseholdStatus], bool]:
    """Return a reader for one alert flag.

    Args:
        key: The alert flag's name.

    Returns:
        A function reading that flag from a status.
    """

    def read(status: HouseholdStatus) -> bool:
        """Return whether the flag is set.

        Args:
            status: The household status.

        Returns:
            The flag's value.
        """
        return status.alerts[key]

    return read


# "Watch off" is a problem to fix, not a safety alarm; the rest are unsafe states
_PROBLEM_KEYS = frozenset({"watch_off"})

BINARY_SENSORS: tuple[LocknAlertBinarySensorDescription, ...] = (
    LocknAlertBinarySensorDescription(
        key="active_alert",
        translation_key="active_alert",
        device_class=BinarySensorDeviceClass.SAFETY,
        is_on_fn=lambda status: status.active_alert,
    ),
    *(
        LocknAlertBinarySensorDescription(
            key=key,
            translation_key=key,
            device_class=(
                BinarySensorDeviceClass.PROBLEM
                if key in _PROBLEM_KEYS
                else BinarySensorDeviceClass.SAFETY
            ),
            is_on_fn=_alert_flag(key),
        )
        for key in ALERT_KEYS
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LocknAlertConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the alert binary sensors for a household.

    The entities naming which reading raised a vitals alert are only created
    when the person chose to share that; otherwise any left from before are
    removed, so nothing clinical-sounding lingers.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry.
        async_add_entities: Adds the entities.
    """
    coordinator = entry.runtime_data
    detail = coordinator.data.vitals_detail
    if not detail:
        registry = er.async_get(hass)
        device_id = entry_unique_id(coordinator.serial, coordinator.person_ref)
        for key in VITALS_DETAIL_KEYS:
            entity_id = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{device_id}_{key}"
            )
            if entity_id is not None:
                registry.async_remove(entity_id)
    async_add_entities(
        LocknAlertBinarySensor(coordinator, description)
        for description in BINARY_SENSORS
        if detail or description.key not in VITALS_DETAIL_KEYS
    )


class LocknAlertBinarySensor(LocknAlertEntity, BinarySensorEntity):
    """Whether one kind of alert is active in the household."""

    entity_description: LocknAlertBinarySensorDescription

    def __init__(
        self,
        coordinator: LocknAlertCoordinator,
        description: LocknAlertBinarySensorDescription,
    ) -> None:
        """Initialise the sensor.

        Args:
            coordinator: The household's coordinator.
            description: Which alert it reports.
        """
        super().__init__(coordinator, description)

    @property
    def is_on(self) -> bool:
        """Return True while this kind of alert is active."""
        return self.entity_description.is_on_fn(self.coordinator.data)
