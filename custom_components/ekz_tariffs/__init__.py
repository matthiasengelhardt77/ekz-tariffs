from __future__ import annotations

import asyncio
import datetime as dt
import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .api import EkzTariffsApi, EkzTariffsOAuthApi
from .const import (
    AUTH_IMPL_PUBLIC_CLIENT,
    AUTH_TYPE_OAUTH,
    AUTH_TYPE_PUBLIC,
    CONF_AUTH_TYPE,
    CONF_CLIENT_ID,
    CONF_EMS_INSTANCE_ID,
    CONF_INCLUDE_VAT,
    CONF_REGIONAL_FEE,
    CONF_TARIFF_NAME,
    DEFAULT_TARIFF_NAME,
    DOMAIN,
    FETCH_HOUR,
    FETCH_MINUTE,
    OAUTH2_AUTHORIZE,
    OAUTH2_TOKEN,
    PLATFORMS,
    REGIONAL_FEE_NONE,
    RETRY_INTERVAL_MINUTES,
    SERVICE_CHECK_EMS_LINK_STATUS,
    SERVICE_REFRESH,
)
from .coordinator import (
    EkzTariffsCoordinator,
    EkzTariffsOAuthCoordinator,
    EmsLinkStatusCoordinator,
    tariffs_need_refresh,
)
from .oauth_impl import EKZOAuth2Implementation
from .storage import make_store, slots_from_json

_LOGGER = logging.getLogger(__name__)

ATTR_ENTRY_ID = "entry_id"
ENTRY_SERVICE_SCHEMA = vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string})


def _async_register_entry_service(
    hass: HomeAssistant, service: str, coordinator_key: str
) -> None:
    """Register a domain-wide service that refreshes one coordinator per entry.

    Services are global to the domain, so registering a per-entry closure would
    leave only the last-loaded entry reachable.
    """
    if hass.services.has_service(DOMAIN, service):
        return

    async def _handle(call: ServiceCall) -> None:
        # hass.data is populated before the first refresh, so entries stuck in
        # setup retry (or removed while retrying) can linger there.
        coordinators = {
            entry_id: data[coordinator_key]
            for entry_id, data in hass.data.get(DOMAIN, {}).items()
            if coordinator_key in data
            and (entry := hass.config_entries.async_get_entry(entry_id)) is not None
            and entry.state is ConfigEntryState.LOADED
        }
        entry_id = call.data.get(ATTR_ENTRY_ID)
        if entry_id is not None:
            if entry_id not in coordinators:
                raise ServiceValidationError(
                    f"No loaded EKZ Tariffs entry with id '{entry_id}' "
                    f"supports {DOMAIN}.{service}"
                )
            targets = [coordinators[entry_id]]
        else:
            targets = list(coordinators.values())

        await asyncio.gather(*(c.async_request_refresh() for c in targets))

    hass.services.async_register(DOMAIN, service, _handle, schema=ENTRY_SERVICE_SCHEMA)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up EKZ Tariffs from a config entry."""
    auth_type = entry.data.get(CONF_AUTH_TYPE, AUTH_TYPE_PUBLIC)
    store = make_store(hass, entry.entry_id)

    # Register device
    device_registry = dr.async_get(hass)

    # Setup based on authentication type
    if auth_type == AUTH_TYPE_OAUTH:
        # OAuth setup — public-client entries (PKCE, no client_secret) don't
        # go through Application Credentials, so their implementation must be
        # re-registered here on each startup from the stored client_id.
        public_client_id = entry.data.get(CONF_CLIENT_ID)
        if public_client_id:
            config_entry_oauth2_flow.async_register_implementation(
                hass,
                DOMAIN,
                EKZOAuth2Implementation(
                    hass,
                    AUTH_IMPL_PUBLIC_CLIENT,
                    public_client_id,
                    "",
                    OAUTH2_AUTHORIZE,
                    OAUTH2_TOKEN,
                ),
            )

        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(
                hass, entry
            )
        )
        oauth_session = config_entry_oauth2_flow.OAuth2Session(
            hass, entry, implementation
        )

        # Get the EMS instance ID from config entry
        ems_instance_id = entry.data.get(CONF_EMS_INSTANCE_ID)
        if not ems_instance_id:
            _LOGGER.error("No EMS instance ID found in config entry")
            return False

        session = async_get_clientsession(hass)
        api = EkzTariffsOAuthApi(oauth_session, session)
        include_vat = entry.data.get(CONF_INCLUDE_VAT, False)
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        coordinator = EkzTariffsOAuthCoordinator(
            hass,
            api,
            store,
            ems_instance_id,
            incl_vat=include_vat,
            regional_fee=regional_fee,
        )

        # Create EMS link status coordinator
        ems_coordinator = EmsLinkStatusCoordinator(hass, api, ems_instance_id)

        # Add listener to refresh tariff coordinator when EMS linking completes
        def _handle_ems_link_change() -> None:
            """Trigger tariff refresh when EMS link status changes."""
            if ems_coordinator.data:
                previous_status = getattr(
                    _handle_ems_link_change, "_previous_status", None
                )
                current_status = ems_coordinator.data.get("link_status")

                # If status changed from link_required to something else, refresh tariffs
                if (
                    previous_status == "link_required"
                    and current_status != "link_required"
                ):
                    _LOGGER.info("EMS linking completed, refreshing tariff data")
                    hass.async_create_task(coordinator.async_request_refresh())

                _handle_ems_link_change._previous_status = current_status

        ems_coordinator.async_add_listener(_handle_ems_link_change)

        device_name = "EKZ Customer Tariff"
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=device_name,
            manufacturer="EKZ",
            model="Dynamic Tariff (OAuth)",
            serial_number=ems_instance_id,
            configuration_url="https://www.ekz.ch/",
        )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "coordinator": coordinator,
            "auth_type": AUTH_TYPE_OAUTH,
            "oauth_session": oauth_session,
            "tariff_name": None,  # For OAuth, don't populate tariff_name
            "ems_instance_id": ems_instance_id,
            "device_id": device.id,
            "api": api,  # Pass API for EMS link status sensor
            "ems_coordinator": ems_coordinator,  # Share coordinator with sensors
        }
    else:
        # Public API setup
        tariff_name = entry.data.get(CONF_TARIFF_NAME, DEFAULT_TARIFF_NAME)
        include_vat = entry.data.get(CONF_INCLUDE_VAT, False)
        regional_fee = entry.data.get(CONF_REGIONAL_FEE, REGIONAL_FEE_NONE)
        session = async_get_clientsession(hass)
        api = EkzTariffsApi(session)
        coordinator = EkzTariffsCoordinator(
            hass,
            api,
            tariff_name,
            store,
            incl_vat=include_vat,
            regional_fee=regional_fee,
        )

        device_name = f"EKZ Tariff {tariff_name}"
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=device_name,
            manufacturer="EKZ",
            model=f"Dynamic Tariff ({tariff_name})",
            configuration_url="https://www.ekz.ch/",
        )

        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
            "coordinator": coordinator,
            "tariff_name": tariff_name,
            "auth_type": AUTH_TYPE_PUBLIC,
            "device_id": device.id,
        }

    # Load saved data
    saved = await store.async_load()
    if saved and "slots" in saved:
        # Restore the fetch time first so the initial state already carries a
        # correct publication_timestamp. Absent on caches written before 0.8.0.
        fetched_at = saved.get("fetched_at")
        if fetched_at:
            coordinator.last_fetched = dt_util.parse_datetime(fetched_at)
        coordinator.async_set_updated_data(slots_from_json(saved["slots"]))

    await coordinator.async_config_entry_first_refresh()

    # Besides the daily fetch, retry on every tick while data is missing, since EKZ
    # is otherwise only polled once a day and one failed fetch costs a full day.
    async def _scheduled_refresh(now: dt.datetime) -> None:
        if (now.hour, now.minute) == (FETCH_HOUR, FETCH_MINUTE):
            _LOGGER.debug("Scheduled refresh triggered")
        elif tariffs_need_refresh(coordinator, now):
            _LOGGER.debug("Tariff data incomplete or last fetch failed, retrying")
        else:
            return
        await coordinator.async_request_refresh()

    unsub = async_track_time_change(
        hass,
        _scheduled_refresh,
        minute=list(range(0, 60, RETRY_INTERVAL_MINUTES)),
        second=0,
    )
    entry.async_on_unload(unsub)

    _async_register_entry_service(hass, SERVICE_REFRESH, "coordinator")
    if auth_type == AUTH_TYPE_OAUTH:
        _async_register_entry_service(
            hass, SERVICE_CHECK_EMS_LINK_STATUS, "ems_coordinator"
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
