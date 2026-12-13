"""Data coordinators for Jätskiauto."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import CannotConnect, InvalidAuth, PaikannuspalveluClient, Stop
from .const import CONF_ROUTE_FILE, CONF_ROUTE_ID, CONF_STOP_INDEX, CONF_STOP_NAME, DOMAIN, OFF_SEASON_MONTHS, SCHEDULE_TZ
from .stops import resolve_stop_index

if TYPE_CHECKING:
    from .live import LiveCoordinator

_LOGGER = logging.getLogger(__name__)

# Schedules are published for the season and change rarely.
ROUTE_REFRESH = timedelta(hours=12)
# After a failed fetch, try again sooner; the last good schedule is used meanwhile.
ROUTE_RETRY = timedelta(minutes=30)
# During the winter break the API does not answer: ask rarely and do not raise a notice.
ROUTE_RETRY_OFF_SEASON = timedelta(hours=6)
# Only a long outage is worth a repair notice; short ones fix themselves.
API_DOWN_NOTICE_AFTER = timedelta(hours=24)


def in_off_season(now: datetime) -> bool:
    return now.astimezone(SCHEDULE_TZ).month in OFF_SEASON_MONTHS


def season_start(now: datetime) -> datetime:
    """The first moment after now that is not in the off season (Finnish time)."""
    day = now.astimezone(SCHEDULE_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    while day.month in OFF_SEASON_MONTHS or day <= now:
        day = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
    return day


def crosses_off_season(start: datetime, now: datetime) -> bool:
    """True if any off-season month lies between start and now."""
    month = start.astimezone(SCHEDULE_TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while month <= now:
        if month.month in OFF_SEASON_MONTHS:
            return True
        month = (month + timedelta(days=32)).replace(day=1)
    return False


def _aware(value: str) -> datetime:
    """Parse a cached timestamp; naive ones are rejected as invalid."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("naive timestamp")
    return parsed


def route_cache_key(entry_id: str) -> str:
    return f"{DOMAIN}.route.{entry_id}"

type JatskiautoConfigEntry = ConfigEntry[JatskiautoRuntimeData]


@dataclass
class JatskiautoRuntimeData:
    """Objects shared by the platforms of one config entry."""

    client: PaikannuspalveluClient
    route: RouteDataCoordinator
    live: LiveCoordinator


@dataclass
class RouteData:
    """Stops of the followed route; the target stop is stops[stop_index]."""

    stops: list[Stop]
    stop_index: int

    @property
    def target(self) -> Stop | None:
        return self.stops[self.stop_index] if 0 <= self.stop_index < len(self.stops) else None


class RouteDataCoordinator(DataUpdateCoordinator[RouteData]):
    """Keeps the stops and schedules of the followed route."""

    config_entry: JatskiautoConfigEntry

    def __init__(self, hass: HomeAssistant, entry: JatskiautoConfigEntry, client: PaikannuspalveluClient) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} route", update_interval=ROUTE_REFRESH)
        self.client = client
        self._cache: Store[dict[str, Any]] = Store(hass, 1, route_cache_key(entry.entry_id))
        self.fetched_at: datetime | None = None
        # Whether the last fetch worked; in the winter break a failure is not reported as one.
        self.fetch_ok = True
        self._failing_since: datetime | None = None

    async def async_restore_cache(self) -> None:
        """Start from the last good schedule, so a failing API does not block setup.

        A broken or foreign cache is treated as missing.
        """
        cached = await self._cache.async_load()
        if not isinstance(cached, dict):
            return
        try:
            if cached.get("failing_since"):
                self._failing_since = _aware(cached["failing_since"])
            if cached.get("stops"):
                stops = [Stop(**s) for s in cached["stops"]]
                data = RouteData(stops, int(cached["stop_index"]))
                fetched_at = _aware(cached["fetched_at"])
            else:
                return
        except (KeyError, TypeError, ValueError):
            self._failing_since = None
            return
        self.data, self.fetched_at = data, fetched_at

    def _save_cache(self) -> None:
        snapshot: dict[str, Any] = {"failing_since": self._failing_since.isoformat() if self._failing_since else None}
        if self.data is not None and self.fetched_at is not None:
            snapshot.update(
                fetched_at=self.fetched_at.isoformat(),
                stop_index=self.data.stop_index,
                stops=[asdict(s) for s in self.data.stops],
            )
        self._cache.async_delay_save(lambda: snapshot, 5)

    async def _async_update_data(self) -> RouteData | None:
        issue_id = f"api_unavailable_{self.config_entry.entry_id}"
        try:
            data = await self._fetch()
        except UpdateFailed as err:
            now = dt_util.utcnow()
            self.fetch_ok = False
            if in_off_season(now):
                # The winter break is not an outage: forget any outage clock and notice,
                # and do not report a failure (Home Assistant would log it as an error).
                # Keep the last good schedule, if there is one.
                _LOGGER.debug("Schedule not available in the winter break: %s", err)
                self._failing_since = None
                self.update_interval = ROUTE_RETRY_OFF_SEASON
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                self._save_cache()
                return self.data
            if self._failing_since is None or crosses_off_season(self._failing_since, now):
                # A clock from before the winter break (e.g. HA was off all winter) starts over.
                self._failing_since = now
                self._save_cache()  # the outage clock survives restarts
            self.update_interval = ROUTE_RETRY
            if now - self._failing_since >= API_DOWN_NOTICE_AFTER:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="api_unavailable",
                    translation_placeholders={"since": dt_util.as_local(self._failing_since).strftime("%Y-%m-%d %H:%M")},
                )
            raise
        self._failing_since = None
        self.fetch_ok = True
        self.update_interval = ROUTE_REFRESH
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self.fetched_at = dt_util.utcnow()
        self.data = data
        self._save_cache()
        return data

    async def _fetch(self) -> RouteData:
        entry = self.config_entry
        today = dt_util.now(SCHEDULE_TZ).date()
        try:
            stops = await self.client.stops(entry.data[CONF_ROUTE_FILE], today)
            if not stops:
                # The route may have been republished under a new file id.
                route = next((r for r in await self.client.routes() if r.route_id == entry.data[CONF_ROUTE_ID]), None)
                if route and route.file != entry.data[CONF_ROUTE_FILE]:
                    self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_ROUTE_FILE: route.file})
                    stops = await self.client.stops(route.file, today)
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed from err
        except CannotConnect as err:
            raise UpdateFailed(str(err)) from err
        if not stops:
            # An empty route is not a schedule: keep the last good one and retry.
            raise UpdateFailed("route returned no stops")

        index = resolve_stop_index(stops, entry.data[CONF_STOP_INDEX], entry.data[CONF_STOP_NAME])
        issue_id = f"stop_missing_{entry.entry_id}"
        if index is None:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="stop_missing",
                translation_placeholders={"stop": entry.data[CONF_STOP_NAME], "route": entry.data[CONF_ROUTE_ID]},
            )
            return RouteData(stops, -1)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        if index != entry.data[CONF_STOP_INDEX]:
            # The stop order changed; remember where the stop is now.
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_STOP_INDEX: index})
        return RouteData(stops, index)


def create_client(hass: HomeAssistant, entry: ConfigEntry) -> PaikannuspalveluClient:
    return PaikannuspalveluClient(async_get_clientsession(hass), entry.data[CONF_API_KEY])
