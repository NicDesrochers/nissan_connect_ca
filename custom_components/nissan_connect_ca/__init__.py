# custom_components/nissan_connect_ca/__init__.py
import asyncio
import logging
import time
from dataclasses import dataclass, field
from functools import partial
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import NissanConnectAuthenticationError, NissanConnectCAAPI
from .const import (
    CONF_EXPIRES_AT,
    CONF_ID_TOKEN,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN,
    CONF_USERNAME,
    CONF_VEHICLE_ID,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_CHARGING_UPDATE_INTERVAL,
    DEFAULT_CHARGING_UPDATE_INTERVAL,
    CONF_CLIMATE_UPDATE_INTERVAL,
    DEFAULT_CLIMATE_UPDATE_INTERVAL,
    CONF_BATTERY_REFRESH_INTERVAL,
    DEFAULT_BATTERY_REFRESH_INTERVAL,
    MIN_BATTERY_REFRESH_INTERVAL,
    MAX_BATTERY_REFRESH_INTERVAL,
    DOMAIN,
)
from .crypto import KEY_FILE, _decrypt

_LOGGER = logging.getLogger(__name__)

AUTH_FAILURE_THRESHOLD = 3
AUTH_RETRY_MINUTES = 5

BATTERY_REFRESH_SETTLE_SECONDS = 20


@dataclass
class NissanRuntimeData:
    """Données d'exécution d'une entrée de configuration."""

    api: NissanConnectCAAPI
    coordinator: DataUpdateCoordinator
    options: dict = field(default_factory=dict)


type NissanConfigEntry = ConfigEntry[NissanRuntimeData]

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SWITCH,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the integration domain."""
    hass.data.setdefault(DOMAIN, {"accounts": {}})
    return True


async def async_setup_entry(hass: HomeAssistant, entry: NissanConfigEntry) -> bool:
    """Set up a Nissan Connect account and vehicle telemetry."""
    domain_data = hass.data.setdefault(DOMAIN, {"accounts": {}})
    accounts = domain_data.setdefault("accounts", {})

    username = (entry.data.get(CONF_USERNAME) or "").strip()
    vehicle_id = entry.data.get(CONF_VEHICLE_ID)
    vin = entry.data.get("vin")

    if not entry.unique_id and vehicle_id:
        hass.config_entries.async_update_entry(entry, unique_id=str(vehicle_id))

    # Reuse existing API session for the same account to avoid duplicate logins
    if username and username in accounts:
        _LOGGER.debug("[%s] Reusing existing Nissan API session", entry.title)
        shared_account = accounts[username]
        parent_api = shared_account["api"]
        api = parent_api.clone_for_vehicle(
            vehicle_id=vehicle_id, vin=vin, vehicle_name=entry.title
        )
        shared_account["entries"].add(entry.entry_id)
        shared_account.setdefault("clients", set()).add(api)
    else:
        _LOGGER.debug("[%s] Initializing Nissan API session", entry.title)
        api = NissanConnectCAAPI(
            username="",
            password="",
            tokens=entry.data,
            vehicle_id=vehicle_id,
            vin=vin,
            vehicle_name=entry.title,
        )
        if username:
            accounts[username] = {
                "api": api,
                "clients": {api},
                "entries": {entry.entry_id},
            }

    key_path = hass.config.path(KEY_FILE)

    def relogin() -> None:
        """Renew tokens (executor thread) using encrypted stored credentials."""
        user = (entry.data.get(CONF_USERNAME) or "").strip()
        encrypted = entry.data.get(CONF_PASSWORD)
        if not user or not encrypted:
            raise ValueError("No stored credentials")
        password = _decrypt(key_path, encrypted)

        # Authenticate using the shared parent API if available
        target_api = accounts.get(user, {}).get("api", api)
        new_tokens = target_api.reauthenticate(user, password)

        # Synchronize tokens across all active vehicle API clients for this user
        for client in list(accounts.get(user, {}).get("clients", {api})):
            client.set_tokens(new_tokens)

        associated_entries = accounts.get(user, {}).get("entries", {entry.entry_id})
        for entry_id in list(associated_entries):
            # Persist fresh tokens into Home Assistant config entries
            config_entry = hass.config_entries.async_get_entry(entry_id)
            if config_entry:
                hass.loop.call_soon_threadsafe(
                    partial(
                        hass.config_entries.async_update_entry,
                        config_entry,
                        data={**config_entry.data, **new_tokens},
                    )
                )

    api.set_relogin_handler(relogin)
    if username in accounts:
        accounts[username]["api"].set_relogin_handler(relogin)

    # Read update intervals from entry options (with defaults)
    normal_interval_hours = entry.options.get(
        CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
    )
    charging_interval_minutes = entry.options.get(
        CONF_CHARGING_UPDATE_INTERVAL, DEFAULT_CHARGING_UPDATE_INTERVAL
    )
    climate_interval_minutes = entry.options.get(
        CONF_CLIMATE_UPDATE_INTERVAL, DEFAULT_CLIMATE_UPDATE_INTERVAL
    )

    battery_refresh_hours = min(
        max(
            entry.options.get(
                CONF_BATTERY_REFRESH_INTERVAL, DEFAULT_BATTERY_REFRESH_INTERVAL
            ),
            MIN_BATTERY_REFRESH_INTERVAL,
        ),
        MAX_BATTERY_REFRESH_INTERVAL,
    )
    last_battery_refresh = [None]

    coordinator_ref = [None]
    auth_failures = [0]

    async def async_force_battery_refresh_if_due() -> None:
        """Ask the car to push its battery state while plugged in or charging.

        Nissan's cloud does not always receive battery updates during a charge,
        so the refreshBatteryStatus mutation is sent at most once per interval.
        """
        coordinator = coordinator_ref[0]
        battery = ((coordinator.data if coordinator else None) or {}).get("battery") or {}
        if not (battery.get("isCharging") or battery.get("isPluggedIn")):
            last_battery_refresh[0] = None
            return
        now = time.monotonic()
        last = last_battery_refresh[0]
        if last is not None and now - last < battery_refresh_hours * 3600:
            return
        last_battery_refresh[0] = now
        try:
            success = await hass.async_add_executor_job(api.refresh_battery_status)
            _LOGGER.debug("[%s] Forced battery refresh requested: %s", entry.title, success)
            await asyncio.sleep(BATTERY_REFRESH_SETTLE_SECONDS)
        except NissanConnectAuthenticationError:
            raise
        except Exception as err:
            _LOGGER.warning("[%s] Forced battery refresh failed: %s", entry.title, err)

    async def async_update_vehicle() -> dict:
        try:
            await async_force_battery_refresh_if_due()
            snapshot = await hass.async_add_executor_job(api.get_vehicle_snapshot)
            auth_failures[0] = 0
            # Persist discovered VIN if it was missing in entry data
            if api.vin and not entry.data.get("vin"):
                hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, "vin": api.vin},
                )

            # Adjust polling interval dynamically based on climate and charging state
            coordinator = coordinator_ref[0]
            if coordinator is not None:
                climate = snapshot.get("climate", {})
                climate_state = str(climate.get("state", "")).upper()
                is_climate_active = climate_state in ("ON", "RUNNING", "HEATING", "COOLING")

                battery = snapshot.get("battery", {})
                is_charging = battery.get("isCharging") is True

                if is_climate_active:
                    new_interval = timedelta(minutes=climate_interval_minutes)
                    if coordinator.update_interval != new_interval:
                        coordinator.update_interval = new_interval
                        _LOGGER.info(
                            "Vehicle %s climate is active (%s); polling set to %s minutes",
                            entry.title,
                            climate_state,
                            climate_interval_minutes,
                        )
                elif is_charging:
                    new_interval = timedelta(minutes=charging_interval_minutes)
                    if coordinator.update_interval != new_interval:
                        coordinator.update_interval = new_interval
                        _LOGGER.info(
                            "Vehicle %s is charging; polling set to %s minutes",
                            entry.title,
                            charging_interval_minutes,
                        )
                else:
                    new_interval = timedelta(hours=normal_interval_hours)
                    if coordinator.update_interval != new_interval:
                        coordinator.update_interval = new_interval
                        _LOGGER.debug(
                            "Vehicle %s is idle; polling set to %s hours",
                            entry.title,
                            normal_interval_hours,
                        )

            return snapshot
        except NissanConnectAuthenticationError as err:
            # Un refus de connexion automatique est souvent transitoire (limite de
            # requêtes Nissan, deux véhicules qui se reconnectent en même temps).
            # On ne demande de nouveaux identifiants qu'après plusieurs échecs
            # consécutifs, en réessayant rapidement entre-temps.
            auth_failures[0] += 1
            coordinator = coordinator_ref[0]
            has_credentials = bool(entry.data.get(CONF_USERNAME) and entry.data.get(CONF_PASSWORD))
            if has_credentials and auth_failures[0] < AUTH_FAILURE_THRESHOLD:
                _LOGGER.warning(
                    "[%s] Authentification Nissan refusée (%s/%s), nouvel essai dans %s minutes",
                    entry.title, auth_failures[0], AUTH_FAILURE_THRESHOLD, AUTH_RETRY_MINUTES,
                )
                if coordinator is not None:
                    coordinator.update_interval = timedelta(minutes=AUTH_RETRY_MINUTES)
                    if coordinator.data:
                        return coordinator.data
                raise UpdateFailed("Nissan authentication temporarily rejected") from err
            raise ConfigEntryAuthFailed("Nissan access token expired or rejected") from err
        except Exception as err:
            coordinator = coordinator_ref[0]
            if coordinator is not None and coordinator.data:
                _LOGGER.warning(
                    "[%s] Échec de communication avec les serveurs Nissan (%s). Conservation des dernières données valides.",
                    entry.title,
                    err,
                )
                return coordinator.data
            raise UpdateFailed(f"Unable to retrieve the Nissan vehicle: {err}") from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"{DOMAIN}_{entry.title}",
        update_method=async_update_vehicle,
        update_interval=timedelta(hours=normal_interval_hours),
    )
    coordinator_ref[0] = coordinator
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = NissanRuntimeData(
        api=api,
        coordinator=coordinator,
        options=dict(entry.options),
    )

    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry when options are changed."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None and runtime.options == dict(entry.options):
        _LOGGER.debug(
            "[%s] Config entry data updated in background; skipping reload",
            entry.title,
        )
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: NissanConfigEntry) -> bool:
    """Unload the integration platforms."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        username = (entry.data.get(CONF_USERNAME) or "").strip()
        domain_data = hass.data.get(DOMAIN, {})
        accounts = domain_data.get("accounts", {})
        if username and username in accounts:
            accounts[username]["entries"].discard(entry.entry_id)
            runtime = getattr(entry, "runtime_data", None)
            if runtime and runtime.api in accounts[username].get("clients", set()):
                accounts[username]["clients"].discard(runtime.api)
            if not accounts[username]["entries"]:
                try:
                    accounts[username]["api"].close()
                except Exception:
                    pass
                accounts.pop(username, None)
    return unload_ok
