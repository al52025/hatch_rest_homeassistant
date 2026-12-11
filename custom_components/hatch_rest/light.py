"""Hatch Rest light."""

import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_RGB_COLOR,
    LightEntity,
)
from homeassistant.components.light.const import ColorMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import HatchBabyRestEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hatch Rest light."""
    coordinator = config_entry.runtime_data
    # only need to update_before_add on one entity -- switch is "master" entity
    async_add_entities([HatchBabyRestLight(coordinator)], update_before_add=False)


class HatchBabyRestLight(HatchBabyRestEntity, LightEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Hatch Rest light entity."""

    @property
    def brightness(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the brightness of the light."""
        _LOGGER.debug("light brightness = %s", self.coordinator.data.get("brightness"))
        return self.coordinator.data.get("brightness")

    @property
    def color_mode(self) -> ColorMode:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return color mode."""
        return ColorMode.RGB

    @property
    def is_on(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return if the light is on."""
        # if power is off, then it's off
        if self.coordinator.data.get("power") is False:
            return False
        brightness = self.coordinator.data.get("brightness")
        if brightness:
            _LOGGER.debug("light is_on = %s", brightness > 0)
            # if brightness is greater than 0, then it's on
            return brightness > 0
        return False

    @property
    def name(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the name of the entity."""
        if self._hatch_rest_device.name:
            return f"{self._hatch_rest_device.name.title()} Light"
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the RGB color of the light."""
        _LOGGER.debug("light rgb_color = %s", self.coordinator.data.get("color"))
        return self.coordinator.data.get("color")

    @property
    def supported_color_modes(self) -> set[ColorMode]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return supported color modes."""
        return {ColorMode.RGB}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on -- and only the light.

        Powering the Hatch on also restores its sound, so when the device is
        currently off we mute the sound again in the same connection. If it is
        already on (e.g. the sound is playing) the sound is left alone. A plain
        "on" with no brightness restores the last brightness instead of doing
        nothing when the stored brightness is 0.
        """
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        rgb = kwargs.get(ATTR_RGB_COLOR)
        device = self._hatch_rest_device

        _LOGGER.debug(
            "light turn_on brightness=%s rgb=%s (power=%s)", brightness, rgb, device.power
        )
        await device.turn_on(
            light=True,
            sound=False if not device.power else None,
            rgb=rgb,
            brightness=brightness,
        )

        # https://developers.home-assistant.io/docs/integration_fetching_data/
        # If this method is used on a coordinator that polls, it will reset the time until the next time it will poll for data.
        # each command reads the state back and updates API data states, so use that
        self.coordinator.async_set_updated_data(self.coordinator.get_current_data())

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off without stopping a playing sound."""
        await self._hatch_rest_device.light_off()

        # https://developers.home-assistant.io/docs/integration_fetching_data/
        # If this method is used on a coordinator that polls, it will reset the time until the next time it will poll for data.
        # each command reads the state back and updates API data states, so use that
        self.coordinator.async_set_updated_data(self.coordinator.get_current_data())
