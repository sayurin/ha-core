"""Tests for raw property actions."""

from unittest.mock import AsyncMock

import probatio
from pyhems import (
    CONTROLLER_INSTANCE,
    ESV,
    GetResponse,
    NodeState,
    Property,
    RequestPriority,
    SetRequestResult,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser

from homeassistant.components.echonet_lite.const import DOMAIN
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr


@pytest.fixture
def action_device(
    init_integration: MockConfigEntry,
    temporal_node: NodeState,
    device_registry: dr.DeviceRegistry,
) -> dr.DeviceEntry:
    """Provide a registered device with one supported property."""
    temporal_node.get_epcs = frozenset({0xF4})
    temporal_node.set_epcs = frozenset({0xF4})
    init_integration.runtime_data.coordinator.data[temporal_node.device_key] = (
        temporal_node
    )
    init_integration.runtime_data.coordinator.device_manager.data[
        temporal_node.device_key
    ] = temporal_node
    return device_registry.async_get_or_create(
        config_entry_id=init_integration.entry_id,
        identifiers={(DOMAIN, temporal_node.device_key)},
    )


async def test_get_property_reads_live(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    temporal_node: NodeState,
    mock_echonet_lite_client: AsyncMock,
) -> None:
    """Return the requested response, not the cached property."""
    temporal_node.properties[0xF4] = b"\xff"
    mock_echonet_lite_client.request_get.return_value = GetResponse(
        esv=ESV.GET_RES, properties=(Property(epc=0xF4, edt=b"\x00\x02"),), latency=0.1
    )
    result = await hass.services.async_call(
        DOMAIN,
        "get_property",
        {"device_id": action_device.id, "epc": 244},
        blocking=True,
        return_response=True,
    )
    assert result == {"edt": [0, 2]}
    mock_echonet_lite_client.request_get.assert_awaited_once_with(
        temporal_node.node_id,
        temporal_node.eoj,
        [0xF4],
        request_timeout=5.0,
        priority=RequestPriority.SETUP,
    )


@pytest.mark.parametrize("epc", [128, 255])
async def test_get_property_epc_boundaries(
    hass: HomeAssistant,
    action_device: dr.DeviceEntry,
    temporal_node: NodeState,
    mock_echonet_lite_client: AsyncMock,
    epc: int,
) -> None:
    """Accept both boundaries of the EPC range."""
    temporal_node.get_epcs = frozenset({epc})
    mock_echonet_lite_client.request_get.return_value = GetResponse(
        esv=ESV.GET_RES, properties=(Property(epc=epc, edt=b"\x00"),), latency=0.1
    )
    result = await hass.services.async_call(
        DOMAIN,
        "get_property",
        {"device_id": action_device.id, "epc": epc},
        blocking=True,
        return_response=True,
    )
    assert result == {"edt": [0]}


@pytest.mark.parametrize(
    "response",
    [
        None,
        GetResponse(esv=ESV.GET_SNA, properties=(), latency=0.1),
        GetResponse(esv=ESV.GET_RES, properties=(), latency=0.1),
    ],
)
async def test_get_property_failure(
    hass: HomeAssistant,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
    response: GetResponse | None,
) -> None:
    """Do not return stale cache when the live read fails."""
    mock_echonet_lite_client.request_get.return_value = response
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "get_property",
            {"device_id": action_device.id, "epc": 244},
            blocking=True,
            return_response=True,
        )


async def test_set_requires_allowlist(
    hass: HomeAssistant,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
) -> None:
    """No raw write is sent without an explicit device/EPC grant."""
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_property",
            {"device_id": action_device.id, "epc": 244, "edt": [0, 2]},
            blocking=True,
        )
    mock_echonet_lite_client.set_properties.assert_not_awaited()


async def test_set_rejects_non_writable_epc(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    temporal_node: NodeState,
    mock_echonet_lite_client: AsyncMock,
) -> None:
    """A previously allowed EPC must still be advertised as writable."""
    hass.config_entries.async_update_entry(
        init_integration,
        options={"raw_write_allowlist": [f"{action_device.id}:F4"]},
    )
    temporal_node.set_epcs = frozenset()
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_property",
            {"device_id": action_device.id, "epc": 244, "edt": [0]},
            blocking=True,
        )
    mock_echonet_lite_client.set_properties.assert_not_awaited()


async def test_get_rejects_non_readable_epc(
    hass: HomeAssistant,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
) -> None:
    """Do not request EPCs not advertised as readable."""
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "get_property",
            {"device_id": action_device.id, "epc": 245},
            blocking=True,
            return_response=True,
        )
    mock_echonet_lite_client.request_get.assert_not_awaited()


@pytest.mark.parametrize(
    ("action", "extra_data", "return_response"),
    [
        ("get_property", {}, True),
        ("set_property", {"edt": [0]}, False),
    ],
)
async def test_actions_require_admin(
    hass: HomeAssistant,
    action_device: dr.DeviceEntry,
    hass_read_only_user: MockUser,
    mock_echonet_lite_client: AsyncMock,
    action: str,
    extra_data: dict[str, list[int]],
    return_response: bool,
) -> None:
    """Non-admin users cannot invoke raw property actions."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            action,
            {"device_id": action_device.id, "epc": 244, **extra_data},
            blocking=True,
            return_response=return_response,
            context=Context(user_id=hass_read_only_user.id),
        )
    mock_echonet_lite_client.request_get.assert_not_awaited()
    mock_echonet_lite_client.set_properties.assert_not_awaited()


@pytest.mark.parametrize("edt", [[0], [0, 2, 255], [255] * 255])
async def test_set_property_preserves_bytes(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    temporal_node: NodeState,
    mock_echonet_lite_client: AsyncMock,
    edt: list[int],
) -> None:
    """Send exactly the approved EDT once."""
    hass.config_entries.async_update_entry(
        init_integration,
        options={"raw_write_allowlist": [f"{action_device.id}:F4"]},
    )
    await hass.services.async_call(
        DOMAIN,
        "set_property",
        {"device_id": action_device.id, "epc": 244, "edt": edt},
        blocking=True,
    )
    mock_echonet_lite_client.set_properties.assert_awaited_once_with(
        node_id=temporal_node.node_id,
        deoj=temporal_node.eoj,
        properties=[Property(epc=0xF4, edt=bytes(edt))],
        seoj=CONTROLLER_INSTANCE,
        request_timeout=10.0,
    )


@pytest.mark.parametrize(
    "result",
    [
        SetRequestResult(False, None, frozenset(), frozenset(), frozenset({0xF4})),
        SetRequestResult(
            True, ESV.SETC_SNA, frozenset(), frozenset({0xF4}), frozenset()
        ),
        SetRequestResult(True, None, frozenset(), frozenset(), frozenset({0xF4})),
    ],
)
async def test_set_property_failure(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
    result: SetRequestResult,
) -> None:
    """Report each SET failure without retrying."""
    hass.config_entries.async_update_entry(
        init_integration,
        options={"raw_write_allowlist": [f"{action_device.id}:F4"]},
    )
    mock_echonet_lite_client.set_properties.side_effect = None
    mock_echonet_lite_client.set_properties.return_value = result
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_property",
            {"device_id": action_device.id, "epc": 244, "edt": [0, 2]},
            blocking=True,
        )
    assert mock_echonet_lite_client.set_properties.await_count == 1


async def test_options_grant_and_revoke(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
) -> None:
    """Grant and revoke one device/EPC without reloading the entry."""
    permission = f"{action_device.id}:F4"
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"raw_write_allowlist": [permission]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.services.async_call(
        DOMAIN,
        "set_property",
        {"device_id": action_device.id, "epc": 244, "edt": [0]},
        blocking=True,
    )
    assert mock_echonet_lite_client.set_properties.await_count == 1

    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"raw_write_allowlist": []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "set_property",
            {"device_id": action_device.id, "epc": 244, "edt": [0]},
            blocking=True,
        )
    assert mock_echonet_lite_client.set_properties.await_count == 1


@pytest.mark.parametrize(
    ("epc", "edt"),
    [
        (127, [0]),
        (256, [0]),
        ("0xF4", [0]),
        (244.5, [0]),
        (244, []),
        (244, [0] * 256),
        (244, [-1]),
        (244, [256]),
        (244, [1.5]),
        (244, [True]),
        (244, ["1"]),
        (244, "00 02"),
        (244, 2),
    ],
)
async def test_reject_invalid_write(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    action_device: dr.DeviceEntry,
    mock_echonet_lite_client: AsyncMock,
    epc: float | str,
    edt: object,
) -> None:
    """Malformed inputs cannot result in a device request."""
    hass.config_entries.async_update_entry(
        init_integration,
        options={"raw_write_allowlist": [f"{action_device.id}:F4"]},
    )
    with pytest.raises((HomeAssistantError, probatio.Invalid)):
        await hass.services.async_call(
            DOMAIN,
            "set_property",
            {"device_id": action_device.id, "epc": epc, "edt": edt},
            blocking=True,
        )
    mock_echonet_lite_client.set_properties.assert_not_awaited()
