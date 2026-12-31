"""Typed views of homerun / EZVIZ otap responses for the CS106-type litter box."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any
from urllib.parse import urlsplit

from .const import CATEG_FEEDER, CATEG_LITTER_BOX, TRUSTED_DOMAINS

DATETIME_FMT = "%Y-%m-%d %H:%M:%S"


def is_trusted_url(url: Any) -> bool:
    """https on a homerun domain. The hosts come from the cloud and receive the token."""
    try:
        parts = urlsplit(str(url or ""))
        host = parts.hostname or ""
    except ValueError:
        return False
    return parts.scheme == "https" and any(
        host == d or host.endswith("." + d) for d in TRUSTED_DOMAINS
    )


class MachineTask(IntEnum):
    """`MachineTask` property (DeviceCatLitterBoxCameraActivity.updateWorkView)."""

    IDLE = 0
    CLEANING = 1
    REFILLING = 2
    LITTER_CLEANING = 3
    LEVELING = 4
    ENTRANCE_UP = 5
    RESETTING = 6
    CAT_INSIDE = 7


def parse_bool(raw: Any) -> bool:
    """Props come back as JSON booleans; tolerate "true"/"false" strings and 0/1."""
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1"):
            return True
        if low in ("false", "0"):
            return False
        raise ValueError(raw)
    if raw is None:
        raise ValueError("null")
    return bool(raw)


def _opt_int(raw: Any) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def parse_dt(value: str | None) -> datetime | None:
    """Naive local time as the cloud reports it ("2026-10-05 12:10:44")."""
    if not value:
        return None
    try:
        return datetime.strptime(value, DATETIME_FMT)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Device:
    serial: str
    name: str
    categ: str
    status: int
    room: str | None = None
    model: str | None = None
    device_category: str | None = None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> Device:
        return cls(
            serial=raw["deviceSerial"],
            name=raw.get("deviceName") or raw["deviceSerial"],
            categ=raw.get("categ") or "",
            status=int(raw.get("status") or 0),
            room=raw.get("roomName"),
            model=raw.get("model"),
            device_category=raw.get("deviceCategory"),
        )

    @property
    def is_feeder(self) -> bool:
        return self.categ == CATEG_FEEDER

    @property
    def is_litter_box(self) -> bool:
        return self.categ == CATEG_LITTER_BOX

    @property
    def display_model(self) -> str:
        if self.is_feeder:
            return self.device_category or self.model or "Feeder"
        return self.model or "Litter box"


@dataclass(frozen=True, slots=True)
class Country:
    """One row of the app's country list: where the account lives and how it logs in."""

    code: str  # countryCode sent on login ("USA", "CN", "DE", ...)
    name: str
    region: str  # region sent on login ("America", "Asia", "Europe", ...)
    run_env: str  # cloud: cn, us, eu, sgp, ...
    api_url: str  # legacy API host of this country
    area_code: str  # "+1"
    app_url: str | None = None  # newer app API host, used by the PF20

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> Country | None:
        code = raw.get("country_code")
        api_url = raw.get("api_domain")
        if not code or not is_trusted_url(api_url):
            return None
        app_url = raw.get("app_domain")
        return cls(
            code=str(code),
            name=str(raw.get("country_name") or raw.get("country") or code),
            region=str(raw.get("region") or ""),
            run_env=str(raw.get("run_env") or ""),
            api_url=str(api_url).rstrip("/"),
            area_code=str(raw.get("area_code") or ""),
            app_url=str(app_url).rstrip("/") if is_trusted_url(app_url) else None,
        )


@dataclass(frozen=True, slots=True)
class LoginAccount:
    """What a password login sends. Holds the app's password hash, never the password."""

    kind: str  # "email" or "phone"
    account: str
    password_hash: str
    country_code: str
    region: str
    area_code: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "account": self.account,
            "password_hash": self.password_hash,
            "country_code": self.country_code,
            "region": self.region,
            "area_code": self.area_code,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> LoginAccount | None:
        if not raw or not raw.get("account") or not raw.get("password_hash"):
            return None
        kind = raw.get("kind") or "email"
        if kind not in ("email", "phone"):
            return None
        return cls(
            kind=kind,
            account=str(raw["account"]),
            password_hash=str(raw["password_hash"]),
            country_code=str(raw.get("country_code") or ""),
            region=str(raw.get("region") or ""),
            area_code=str(raw.get("area_code") or ""),
        )


@dataclass(frozen=True, slots=True)
class ToiletVisit:
    """One cat visit: weight in grams, duration in seconds."""

    time: datetime
    weight_g: int | None
    duration_s: int | None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> ToiletVisit | None:
        time = parse_dt(raw.get("dateTime"))
        if time is None:
            return None
        return cls(time=time, weight_g=_opt_int(raw.get("weight")), duration_s=_opt_int(raw.get("duration")))


@dataclass(frozen=True, slots=True)
class AutoClean:
    """`AutoShovel`: clean automatically after the cat leaves, after `delay_min` minutes."""

    enabled: bool
    delay_min: int

    @classmethod
    def from_api(cls, raw: Any) -> AutoClean | None:
        if not isinstance(raw, dict) or "Switch" not in raw:
            return None
        delay = _opt_int(raw.get("time"))
        if delay is None:
            return None
        return cls(enabled=parse_bool(raw["Switch"]), delay_min=delay)

    def to_api(self) -> dict[str, Any]:
        return {"Switch": self.enabled, "time": self.delay_min}


@dataclass(frozen=True, slots=True)
class LitterMargin:
    """`LitterMargin`: True means "enough" / "not full" for each container."""

    refill_bucket_ok: bool | None
    drum_litter_ok: bool | None
    waste_bin_ok: bool | None

    @classmethod
    def from_api(cls, raw: Any) -> LitterMargin | None:
        if not isinstance(raw, dict):
            return None

        def opt(key: str) -> bool | None:
            try:
                return parse_bool(raw[key]) if key in raw else None
            except ValueError:
                return None

        return cls(opt("SandBucket"), opt("Drum"), opt("Dustbin"))


@dataclass(frozen=True, slots=True)
class NightMode:
    """`NightMode`: do-not-disturb window, seconds since midnight."""

    enabled: bool
    start_s: int
    end_s: int

    @classmethod
    def from_api(cls, raw: Any) -> NightMode | None:
        if not isinstance(raw, dict) or "Switch" not in raw:
            return None
        start, end = _opt_int(raw.get("StartTimeInt")), _opt_int(raw.get("EndTimeInt"))
        if start is None or end is None:
            return None
        return cls(enabled=parse_bool(raw["Switch"]), start_s=start, end_s=end)

    def to_api(self) -> dict[str, Any]:
        return {"Switch": self.enabled, "StartTimeInt": self.start_s, "EndTimeInt": self.end_s}


@dataclass(slots=True)
class LitterBoxState:
    """Everything the integration shows for one box. None = not read yet / not supported."""

    online: bool | None = None
    task: int | None = None
    margin: LitterMargin | None = None
    visits_today: list[ToiletVisit] = field(default_factory=list)
    # Visits of today plus, right after midnight, yesterday's: the event entity uses it
    # so a visit between the last poll of the day and 00:00 is not lost.
    recent_visits: list[ToiletVisit] = field(default_factory=list)
    cleans_today: list[datetime] = field(default_factory=list)
    faults: list[str] = field(default_factory=list)
    # Settings (read less often).
    auto_clean: AutoClean | None = None
    child_lock: bool | None = None
    kitten_protection: bool | None = None
    auto_refill: bool | None = None
    auto_burial: bool | None = None
    night_mode: NightMode | None = None
    firmware: str | None = None
    firmware_latest: str | None = None


@dataclass(frozen=True, slots=True)
class FeedEvent:
    """One feeding record from /app/v2/devicesDynamic/list."""

    time: datetime
    portions: int | None = None
    source: str | None = None
    title: str | None = None
    event_id: int | None = None

    @classmethod
    def from_dynamic(cls, raw: dict[str, Any]) -> FeedEvent | None:
        body = raw.get("body") or {}
        data = body.get("data") or {}
        title = str(body.get("title") or "")
        low = title.lower()
        if "successfullyproduced" not in low:
            return None
        when = parse_dt(str(data.get("dateTime") or raw.get("time") or ""))
        if when is None:
            return None
        portions = _opt_int(data.get("x"))
        if portions is None:
            portions = _opt_int(data.get("actual_portion"))
        if "timer" in low:
            source = "timer"
        elif "app" in low:
            source = "app"
        elif "manual" in low:
            source = "manual"
        else:
            source = None
        return cls(
            time=when,
            portions=portions,
            source=source,
            title=title or None,
            event_id=_opt_int(raw.get("id")),
        )


@dataclass(slots=True)
class FeederState:
    """Read-only state of a PF20 feeder. None = unknown / unsupported."""

    online: bool | None = None
    power_connected: bool | None = None
    battery_present: bool | None = None
    battery_percentage: int | None = None
    food_low: bool | None = None
    feed_outlet_blocked: bool | None = None
    feed_detect_switch: bool | None = None
    clog_detect_switch: bool | None = None
    child_lock: bool | None = None
    night_mode: bool | None = None
    feed_plan: list[str] = field(default_factory=list)
    next_feed_plan: str | None = None
    next_feed_switch: bool | None = None
    desiccant_expire_ts: int | None = None
    desiccant_replace_ts: int | None = None
    device_timestamp: int | None = None
    desiccant_days_left: int | None = None
    desiccant_expired: bool | None = None
    faults: list[str] = field(default_factory=list)
    feeds_today: list[FeedEvent] = field(default_factory=list)
    recent_feeds: list[FeedEvent] = field(default_factory=list)
    last_feed: FeedEvent | None = None
    firmware: str | None = None
    firmware_latest: str | None = None
