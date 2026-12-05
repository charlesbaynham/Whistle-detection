"""Learning a pattern from a node: a server session collects the takes, the node is told over MQTT."""

from __future__ import annotations

import json

from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant

from .api import NotFound, WhistleApiError
from .const import LEARN_TAKES, LEARN_TIMEOUT_S
from .coordinator import ServerCoordinator


async def _command(hass: HomeAssistant, node: str, **cmd: object) -> None:
    await mqtt.async_publish(hass, f"whistle/{node}/cmd", json.dumps(cmd, separators=(",", ":")), qos=1)


async def start(hass: HomeAssistant, server: ServerCoordinator, label: str, node: str) -> str:
    session = await server.api.learn_start(label, node, LEARN_TAKES, LEARN_TIMEOUT_S)
    await _command(hass, node, cmd="learn_start", session=session, takes=LEARN_TAKES, timeout_s=LEARN_TIMEOUT_S)
    return session


async def stop(hass: HomeAssistant, server: ServerCoordinator, session: str, node: str) -> None:
    """Discard the session (best effort: it may be over or gone already) and tell the node to stop prompting."""
    try:
        await server.api.learn_cancel(session)
    except (NotFound, WhistleApiError):
        pass
    await _command(hass, node, cmd="learn_stop")
