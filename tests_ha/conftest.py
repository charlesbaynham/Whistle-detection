from pathlib import Path

import pytest
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

OURS = str(Path(__file__).parents[1] / "custom_components")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(hass, enable_custom_integrations):
    # The hass fixture's config dir brings its own custom_components package; add ours to it.
    import custom_components

    if OURS not in custom_components.__path__:
        custom_components.__path__.append(OURS)
    yield


def mqtt_device(hass, node="f00001"):
    """The device MQTT discovery would have made for the node."""
    if not (owner := next(iter(hass.config_entries.async_entries("mqtt")), None)):
        owner = MockConfigEntry(domain="mqtt")
        owner.add_to_hass(hass)
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("mqtt", f"whistle_{node}")}, name="whistle-echo")
