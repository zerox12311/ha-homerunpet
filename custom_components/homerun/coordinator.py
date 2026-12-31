"""Polling coordinator: one per account, state of every supported device in it."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AutoClean,
    Device,
    FeedEvent,
    FeederState,
    HomerunAuthError,
    HomerunClient,
    HomerunConnectionError,
    HomerunError,
    LitterBoxState,
    LitterMargin,
    NightMode,
    ToiletVisit,
)
from .api.models import parse_bool
from .const import DOMAIN, MANUAL_FEED_COOLDOWN, SCAN_INTERVAL, SETTINGS_EVERY

_LOGGER = logging.getLogger(__name__)

type HomerunConfigEntry = ConfigEntry[HomerunCoordinator]
type DeviceState = LitterBoxState | FeederState


def _opt_int(raw: Any) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _opt_bool(raw: Any) -> bool | None:
    if raw is None:
        return None
    try:
        return parse_bool(raw)
    except (TypeError, ValueError):
        return None


# (attribute of LitterBoxState, property name, parser)
SETTINGS: tuple[tuple[str, str, Callable[[Any], Any]], ...] = (
    ("auto_clean", "AutoShovel", AutoClean.from_api),
    ("child_lock", "ChildLock", parse_bool),
    ("kitten_protection", "KittenProtection", parse_bool),
    ("auto_refill", "AutomaticSandAddingSwitch", parse_bool),
    ("auto_burial", "AutomaticBurial", parse_bool),
    ("night_mode", "NightMode", NightMode.from_api),
)


class HomerunCoordinator(DataUpdateCoordinator[dict[str, DeviceState]]):
    """Fast part every minute, slow settings every 10 minutes."""

    config_entry: HomerunConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: HomerunConfigEntry, client: HomerunClient, devices: list[Device]
    ) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=SCAN_INTERVAL
        )
        self.client = client
        self.devices = {d.serial: d for d in devices}
        self._settings_at: dict[str, datetime] = {}
        self._day: date | None = None
        # Survive midnight, when the "today" lists become empty.
        self.last_visit: dict[str, ToiletVisit] = {}
        self.last_clean: dict[str, datetime] = {}
        self.last_feed: dict[str, FeedEvent] = {}
        self._last_manual_feed: dict[str, datetime] = {}

    async def _async_update_data(self) -> dict[str, DeviceState]:
        now = dt_util.now()
        # First refresh and the first one of a new day also read yesterday: fills the
        # "last" sensors after a restart and catches records made just before midnight.
        with_yesterday = self._day != now.date()
        result: dict[str, DeviceState] = {}
        try:
            for serial, dev in self.devices.items():
                prev = (self.data or {}).get(serial)
                if dev.is_feeder:
                    try:
                        result[serial] = await self._read_feeder(
                            serial, prev if isinstance(prev, FeederState) else None, now, with_yesterday
                        )
                    except HomerunAuthError:
                        raise
                    except HomerunError as err:
                        # A PF20/cloud hiccup must not take the working CS106 entities down.
                        _LOGGER.warning("%s: feeder refresh failed: %s", serial, err)
                        result[serial] = prev if isinstance(prev, FeederState) else FeederState()
                else:
                    result[serial] = await self._read_box(
                        serial, prev if isinstance(prev, LitterBoxState) else None, now, with_yesterday
                    )
        except HomerunAuthError as err:
            raise ConfigEntryAuthFailed("The homerun login is no longer valid") from err
        except HomerunError as err:
            raise UpdateFailed(str(err)) from err
        self._day = now.date()
        return result

    async def _read_box(
        self, serial: str, prev: LitterBoxState | None, now: datetime, with_yesterday: bool
    ) -> LitterBoxState:
        c = self.client
        state = LitterBoxState()
        if prev is not None:  # settings are kept between slow reads and on read errors
            for attr, _prop, _conv in SETTINGS:
                setattr(state, attr, getattr(prev, attr))
            state.firmware, state.firmware_latest = prev.firmware, prev.firmware_latest

        state.online = await c.device_status(serial) == 1
        today = now.date()
        state.visits_today = await c.toilet_visits(serial, today)
        state.cleans_today = await c.cleanings(serial, today)
        state.recent_visits = list(state.visits_today)
        if with_yesterday:
            yesterday = today - timedelta(days=1)
            old_visits = await c.toilet_visits(serial, yesterday)
            state.recent_visits = old_visits + state.recent_visits
            if old_visits:
                self._remember_visit(serial, old_visits[-1])
            old_cleans = await c.cleanings(serial, yesterday)
            if old_cleans:
                self._remember_clean(serial, old_cleans[-1])
        state.faults = await c.faults(serial)
        if state.visits_today:
            self._remember_visit(serial, state.visits_today[-1])
        if state.cleans_today:
            self._remember_clean(serial, state.cleans_today[-1])

        if not state.online:  # the EZVIZ proxy cannot reach an offline box
            return state

        state.task = await self._prop(serial, "MachineTask", int)
        state.margin = await self._prop(serial, "LitterMargin", LitterMargin.from_api)

        last = self._settings_at.get(serial)
        if last is None or now - last >= SETTINGS_EVERY:
            read_any = False
            for attr, prop, conv in SETTINGS:
                value = await self._prop(serial, prop, conv)
                if value is not None:
                    setattr(state, attr, value)
                    read_any = True
            try:
                version = await c.version_info(serial)
            except HomerunAuthError:
                raise
            except HomerunError as err:
                _LOGGER.debug("%s: firmware info unavailable: %s", serial, err)
            else:
                state.firmware = version.get("currentVersion") or state.firmware
                state.firmware_latest = version.get("latestVersion") or state.firmware_latest
            if read_any:  # otherwise try again on the next refresh
                self._settings_at[serial] = now
        return state

    async def _read_feeder(
        self, serial: str, prev: FeederState | None, now: datetime, with_yesterday: bool
    ) -> FeederState:
        c = self.client
        state = FeederState()
        if prev is not None:
            state.firmware, state.firmware_latest = prev.firmware, prev.firmware_latest

        props = await c.device_properties(serial)
        state.online = _opt_bool(props.get("online_status"))
        if state.online is None:
            state.online = await c.device_status(serial) == 1
        state.power_connected = _opt_bool(props.get("power_connected"))
        state.battery_present = _opt_bool(props.get("battery_present"))
        state.battery_percentage = _opt_int(props.get("battery_percentage"))
        state.food_low = _opt_bool(props.get("food_remain_status"))
        raw_outlet = props.get("feed_outlet_status")
        if raw_outlet is not None:
            outlet = _opt_int(raw_outlet)
            state.feed_outlet_blocked = outlet == 1 if outlet is not None else _opt_bool(raw_outlet)
        state.feed_detect_switch = _opt_bool(props.get("feed_detect_switch"))
        state.clog_detect_switch = _opt_bool(props.get("clog_detect_switch"))
        state.child_lock = _opt_bool(props.get("child_lock"))
        raw_night = props.get("night_mode")
        if isinstance(raw_night, dict):
            state.night_mode = _opt_bool(raw_night.get("switch", raw_night.get("Switch")))
        else:
            state.night_mode = _opt_bool(raw_night)
        state.feed_plan = [str(x) for x in (props.get("feed_plan") or [])]
        raw_next = props.get("next_feed_plan")
        state.next_feed_plan = str(raw_next) if raw_next else None
        state.next_feed_switch = _opt_bool(props.get("next_feed_switch"))

        raw_desiccant = props.get("desiccant_info")
        if isinstance(raw_desiccant, dict):
            state.desiccant_expire_ts = _opt_int(raw_desiccant.get("expire_timestamp"))
            state.desiccant_replace_ts = _opt_int(raw_desiccant.get("replace_timestamp"))
        state.device_timestamp = _opt_int(props.get("device_timestamp"))
        ref_ts = state.device_timestamp or int(now.timestamp())
        if state.desiccant_expire_ts is not None:
            state.desiccant_days_left = int((state.desiccant_expire_ts - ref_ts) / 86400)
            state.desiccant_expired = state.desiccant_expire_ts <= ref_ts

        state.faults = await c.faults(serial)
        today = now.date()
        state.feeds_today = await c.feed_events(serial, today)
        state.recent_feeds = list(state.feeds_today)
        if with_yesterday:
            yesterday = today - timedelta(days=1)
            old_feeds = await c.feed_events(serial, yesterday)
            state.recent_feeds = old_feeds + state.recent_feeds
            if old_feeds:
                self._remember_feed(serial, old_feeds[-1])
        if state.feeds_today:
            self._remember_feed(serial, state.feeds_today[-1])
        state.last_feed = self.last_feed.get(serial)

        last = self._settings_at.get(serial)
        if last is None or now - last >= SETTINGS_EVERY:
            try:
                version = await c.version_info(serial)
            except HomerunAuthError:
                raise
            except HomerunError as err:
                _LOGGER.debug("%s: firmware info unavailable: %s", serial, err)
            else:
                state.firmware = version.get("currentVersion") or state.firmware
                state.firmware_latest = version.get("latestVersion") or state.firmware_latest
                self._settings_at[serial] = now
        return state

    def _remember_visit(self, serial: str, visit: ToiletVisit) -> None:
        last = self.last_visit.get(serial)
        if last is None or visit.time >= last.time:
            self.last_visit[serial] = visit

    def _remember_clean(self, serial: str, when: datetime) -> None:
        last = self.last_clean.get(serial)
        if last is None or when >= last:
            self.last_clean[serial] = when

    def _remember_feed(self, serial: str, event: FeedEvent) -> None:
        last = self.last_feed.get(serial)
        if last is None or event.time > last.time or (
            event.time == last.time and (event.event_id or 0) >= (last.event_id or 0)
        ):
            self.last_feed[serial] = event

    async def _prop(self, serial: str, name: str, conv: Callable[[Any], Any]) -> Any:
        """One property; a failing property must not hide the rest. None = unknown."""
        try:
            raw = await self.client.get_prop(serial, name)
        except HomerunAuthError:
            raise
        except HomerunError as err:
            _LOGGER.debug("%s: %s unavailable: %s", serial, name, err)
            return None
        if raw is None:
            return None
        try:
            return conv(raw)
        except (TypeError, ValueError):
            _LOGGER.debug("%s: unexpected %s value", serial, name)
            return None

    async def async_command(
        self,
        serial: str,
        call: Awaitable[Any],
        *,
        apply: Callable[[LitterBoxState, Any], None] | None = None,
    ) -> None:
        """Run a write or a command.

        A setting write (`apply` given) is shown at once; the cloud may still return the
        old value for a few seconds, so the settings are re-read on the next regular
        refresh, not right away. A command refreshes now (the task changes).
        """
        try:
            result = await call
        except HomerunAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError("homerun token rejected, re-authentication needed") from err
        except (HomerunError, ValueError) as err:
            raise HomeAssistantError(f"homerun command failed: {err}") from err
        if apply is None:
            await self.async_request_refresh()
            return
        if self.data and serial in self.data:
            state = replace(self.data[serial])
            apply(state, result)
            self.async_set_updated_data({**self.data, serial: state})
        self._settings_at.pop(serial, None)

    async def async_manual_feed(self, serial: str, portions: int = 1) -> None:
        """Dispense food now (PF20), rate-limited so a double press cannot double-feed."""
        now = dt_util.now()
        last = self._last_manual_feed.get(serial)
        if last is not None and now - last < MANUAL_FEED_COOLDOWN:
            wait_s = int((MANUAL_FEED_COOLDOWN - (now - last)).total_seconds())
            raise HomeAssistantError(f"manual feed is rate limited: try again in {wait_s} s")
        _LOGGER.info("%s: manual feed %d portion(s) requested from Home Assistant", serial, portions)
        self._last_manual_feed[serial] = now
        try:
            await self.async_command(serial, self.client.manual_feed(serial, portions))
        except HomeAssistantError as err:
            # No answer: food may have been dispensed, keep the cooldown. Rejected: it was not.
            if not isinstance(err.__cause__, HomerunConnectionError):
                self._last_manual_feed.pop(serial, None)
            raise
