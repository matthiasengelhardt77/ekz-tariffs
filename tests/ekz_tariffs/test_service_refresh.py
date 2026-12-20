from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from custom_components.ekz_tariffs import _async_register_entry_service
from custom_components.ekz_tariffs.const import CONF_TARIFF_NAME, DOMAIN
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry


@pytest.mark.asyncio
async def test_refresh_service_calls_coordinator(
    hass,
    mock_config_entry,
):
    mock_config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]["coordinator"]

    # Spy on async_request_refresh
    with patch.object(coordinator, "async_request_refresh", new=AsyncMock()) as spy:
        await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
        assert spy.await_count == 1


async def _setup_two_entries(hass, mock_config_entry):
    second = MockConfigEntry(
        domain=DOMAIN,
        title="EKZ 400F",
        data={CONF_TARIFF_NAME: "400F"},
        unique_id="ekz_tariffs_400F",
    )
    entries = [mock_config_entry, second]
    with patch(
        "custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs",
        return_value=[],
    ):
        for entry in entries:
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return [hass.data[DOMAIN][e.entry_id]["coordinator"] for e in entries]


@pytest.mark.asyncio
async def test_refresh_service_without_entry_id_refreshes_all_entries(
    hass, mock_config_entry
):
    first, second = await _setup_two_entries(hass, mock_config_entry)

    with (
        patch.object(first, "async_request_refresh", new=AsyncMock()) as spy_1,
        patch.object(second, "async_request_refresh", new=AsyncMock()) as spy_2,
    ):
        await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)

    assert spy_1.await_count == 1
    assert spy_2.await_count == 1


@pytest.mark.asyncio
async def test_refresh_service_with_entry_id_refreshes_only_that_entry(
    hass, mock_config_entry
):
    first, second = await _setup_two_entries(hass, mock_config_entry)

    with (
        patch.object(first, "async_request_refresh", new=AsyncMock()) as spy_1,
        patch.object(second, "async_request_refresh", new=AsyncMock()) as spy_2,
    ):
        await hass.services.async_call(
            DOMAIN,
            "refresh",
            {"entry_id": mock_config_entry.entry_id},
            blocking=True,
        )

    assert spy_1.await_count == 1
    assert spy_2.await_count == 0


@pytest.mark.asyncio
async def test_refresh_service_rejects_unknown_entry_id(hass, mock_config_entry):
    await _setup_two_entries(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "refresh", {"entry_id": "does-not-exist"}, blocking=True
        )


@pytest.mark.asyncio
async def test_check_ems_link_status_targets_only_oauth_entries(hass):
    """Public entries have no EMS coordinator and must be skipped or rejected."""
    ems_1 = SimpleNamespace(async_request_refresh=AsyncMock())
    ems_2 = SimpleNamespace(async_request_refresh=AsyncMock())
    hass.data[DOMAIN] = {
        "oauth-1": {"ems_coordinator": ems_1},
        "oauth-2": {"ems_coordinator": ems_2},
        "public": {"coordinator": object()},
    }
    _async_register_entry_service(hass, "check_ems_link_status", "ems_coordinator")

    await hass.services.async_call(DOMAIN, "check_ems_link_status", {}, blocking=True)
    assert ems_1.async_request_refresh.await_count == 1
    assert ems_2.async_request_refresh.await_count == 1

    await hass.services.async_call(
        DOMAIN, "check_ems_link_status", {"entry_id": "oauth-2"}, blocking=True
    )
    assert ems_1.async_request_refresh.await_count == 1
    assert ems_2.async_request_refresh.await_count == 2

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "check_ems_link_status", {"entry_id": "public"}, blocking=True
        )
