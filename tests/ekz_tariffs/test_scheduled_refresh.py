from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientResponseError
from custom_components.ekz_tariffs.coordinator import (
    EkzTariffsOAuthCoordinator,
    tariffs_need_refresh,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.conftest import make_slots


def _at(fixed_now: dt.datetime, hour: int, minute: int) -> dt.datetime:
    return fixed_now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _today_slots(fixed_now: dt.datetime, days: int = 1):
    midnight = dt_util.start_of_local_day(fixed_now)
    return make_slots(midnight, [0.2] * 96 * days)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("success", "days", "offset_days", "hour", "minute", "expected"),
    [
        # Last fetch failed: retry regardless of the cached data.
        (False, 2, 0, 12, 0, True),
        # Today and tomorrow fully published: nothing to do.
        (True, 2, 0, 19, 0, False),
        # Tomorrow missing before EKZ publishes is expected.
        (True, 1, 0, 18, 15, False),
        # Tomorrow still missing after the daily fetch: retry.
        (True, 1, 0, 18, 30, True),
        (True, 1, 0, 23, 45, True),
        # Only yesterday's data cached (e.g. after midnight or a restart).
        (True, 1, -1, 0, 0, True),
    ],
)
async def test_tariffs_need_refresh(
    hass_time_zone, fixed_now, success, days, offset_days, hour, minute, expected
):
    slots = _today_slots(fixed_now + dt.timedelta(days=offset_days), days)
    coordinator = SimpleNamespace(last_update_success=success, data=slots)

    assert tariffs_need_refresh(coordinator, _at(fixed_now, hour, minute)) is expected


@pytest.mark.asyncio
async def test_tariffs_need_refresh_ignores_empty_response(hass_time_zone, fixed_now):
    """An empty successful response (e.g. EMS not linked) must not cause polling."""
    coordinator = SimpleNamespace(last_update_success=True, data=[])

    assert tariffs_need_refresh(coordinator, _at(fixed_now, 19, 0)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503])
async def test_oauth_http_failure_keeps_prices_until_retry(
    hass_time_zone, fixed_now, status
):
    slots = _today_slots(fixed_now, days=2)
    error = ClientResponseError(Mock(), (), status=status)
    api = AsyncMock()
    api.fetch_customer_tariffs.side_effect = [slots, error, slots]
    coordinator = EkzTariffsOAuthCoordinator(hass_time_zone, api, AsyncMock(), "ems")
    await coordinator.async_refresh()

    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.data == slots
    assert tariffs_need_refresh(coordinator, _at(fixed_now, 18, 45))

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert not tariffs_need_refresh(coordinator, _at(fixed_now, 19, 0))


@pytest.mark.asyncio
async def test_oauth_not_linked_is_empty_success_without_retry(
    hass_time_zone, fixed_now
):
    """EKZ answers 400 until the EMS is linked; polling would not help."""
    api = AsyncMock()
    api.fetch_customer_tariffs.side_effect = ClientResponseError(Mock(), (), status=400)
    coordinator = EkzTariffsOAuthCoordinator(hass_time_zone, api, AsyncMock(), "ems")

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data == []
    assert not tariffs_need_refresh(coordinator, _at(fixed_now, 19, 0))


async def _setup_and_fire(
    hass, freezer, entry, slots, fire_at: dt.datetime
) -> AsyncMock:
    freezer.move_to(fire_at - dt.timedelta(minutes=1))
    entry.add_to_hass(hass)
    fetch = AsyncMock(return_value=slots)
    with patch("custom_components.ekz_tariffs.api.EkzTariffsApi.fetch_tariffs", fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        fetch.reset_mock()

        freezer.move_to(fire_at)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    return fetch


@pytest.mark.asyncio
async def test_retry_tick_refetches_when_tomorrow_missing(
    hass_time_zone, freezer, mock_config_entry, fixed_now
):
    fetch = await _setup_and_fire(
        hass_time_zone,
        freezer,
        mock_config_entry,
        _today_slots(fixed_now),
        _at(fixed_now, 18, 45),
    )

    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_retry_tick_skips_when_data_complete(
    hass_time_zone, freezer, mock_config_entry, fixed_now
):
    fetch = await _setup_and_fire(
        hass_time_zone,
        freezer,
        mock_config_entry,
        _today_slots(fixed_now, days=2),
        _at(fixed_now, 18, 45),
    )

    assert fetch.await_count == 0


@pytest.mark.asyncio
async def test_daily_fetch_runs_even_when_data_complete(
    hass_time_zone, freezer, mock_config_entry, fixed_now
):
    fetch = await _setup_and_fire(
        hass_time_zone,
        freezer,
        mock_config_entry,
        _today_slots(fixed_now, days=2),
        _at(fixed_now, 18, 30),
    )

    assert fetch.await_count == 1
