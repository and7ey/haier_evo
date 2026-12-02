"""Read maintenance reminders from the Evo inbox with the existing account."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from itertools import count
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .client import HaierConnectionError, HaierError, HaierRateLimitError
from .const import DOMAIN
from .device_laundry import HaierLaundry
from .logger import _LOGGER

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .api import Haier

POLL_SECONDS = 300
MAX_BACKOFF_SECONDS = 3600
MAX_AGE = timedelta(hours=24)
OVERLAP = timedelta(minutes=2)
_CLEAN_TITLE = {"напоминание об очистке", "напоминание об очистке барабана"}
_CLEAN_TEXT = re.compile(r"очист(?:к[аиуе]|ить)\s+барабан", re.IGNORECASE)
_DEVICE_ID = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.IGNORECASE)
_NOTIFICATION_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def drum_clean_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Keep the per-entry reminder checkpoint and deduplication history."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.drum_clean", private=True, atomic_writes=True)


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            return dt_util.parse_datetime(value, raise_on_error=False)
        except ValueError:
            pass
    return None


def _reminder(item: dict) -> tuple[str, str, str, str] | None:
    notification_id, title, message = (item.get(key) for key in ("id", "title", "description"))
    if (
        item.get("type") != "IOT"
        or not isinstance(notification_id, str) or not _NOTIFICATION_ID.fullmatch(notification_id)
        or not isinstance(title, str) or title.strip().casefold() not in _CLEAN_TITLE
        or not isinstance(message, str) or not _CLEAN_TEXT.search(message)
    ):
        return None
    redirect = item.get("redirect")
    link = redirect.get("link") if isinstance(redirect, dict) else None
    if not isinstance(link, str) or not link.startswith("haierevo://device?"):
        return None
    device_ids = parse_qs(urlsplit(link).query).get("deviceId", [])
    if len(device_ids) != 1 or not _DEVICE_ID.fullmatch(device_ids[0]):
        return None
    return notification_id, device_ids[0], title.strip(), message.strip()[:1000]


class DrumCleanFeed:
    """Poll the account once per interval, independently of appliance power."""

    def __init__(self, haier: Haier, entry: ConfigEntry) -> None:
        self.haier = haier
        self.store = drum_clean_store(haier.hass, entry.entry_id)

    async def async_run(self) -> None:
        saved = await self.store.async_load()
        if not isinstance(saved, dict):
            saved = {}
        enabled_at = _timestamp(saved.get("enabled_at"))
        seen = saved.get("seen")
        if not isinstance(seen, dict):
            seen = {}
        if enabled_at is None or enabled_at.tzinfo is None:
            enabled_at = dt_util.utcnow()
            seen = {}
            await self.store.async_save({"enabled_at": enabled_at.isoformat(), "seen": seen})
        delay: float = POLL_SECONDS
        previous_poll = enabled_at
        while True:
            started = dt_util.utcnow()
            try:
                await self.async_poll(enabled_at, previous_poll, seen, started)
            except HaierRateLimitError as err:
                delay = max(POLL_SECONDS, err.retry_after)
                _LOGGER.debug("Evo maintenance inbox rate limited; retry in %s seconds", delay)
            except HaierError:
                delay = min(max(POLL_SECONDS, delay * 2), MAX_BACKOFF_SECONDS)
                _LOGGER.debug("Evo maintenance inbox unavailable; retry in %s seconds", delay)
            else:
                previous_poll = started
                delay = POLL_SECONDS
            await asyncio.sleep(delay)

    async def async_poll(
        self, enabled_at: datetime, previous_poll: datetime, seen: dict[str, str], now: datetime,
    ) -> None:
        cutoff = max(enabled_at, previous_poll - OVERLAP, now - MAX_AGE)
        reminders: list[tuple[datetime, dict]] = []
        for page in count(1):
            result = await self.haier.client.async_get_notifications(page)
            rows = result["notifications"]
            dates = []
            for item in rows:
                date = _timestamp(item.get("date")) if isinstance(item, dict) else None
                if date is not None and date.tzinfo is not None:
                    dates.append(date)
                    if cutoff <= date <= now + OVERLAP:
                        reminders.append((date, item))
            last_page = result.get("lastPage")
            if not rows or (dates and min(dates) < cutoff):
                break
            if type(last_page) is not int or last_page < 1:
                raise HaierConnectionError("Notifications page has no valid page count")
            if page >= last_page:
                break

        previous = seen.copy()
        for date, item in sorted(reminders, key=lambda pair: pair[0]):
            parsed = _reminder(item)
            if parsed is None:
                continue
            notification_id, device_id, title, message = parsed
            if notification_id in seen:
                continue
            device = self.haier.get_device_by_id(device_id)
            if not isinstance(device, HaierLaundry) or device.is_dryer:
                continue
            device.laundry_events.remind_drum_clean(notification_id, title, message)
            seen[notification_id] = date.isoformat()
        for stored_id, stored_date in tuple(seen.items()):
            date = _timestamp(stored_date)
            if date is None or date.tzinfo is None or date < now - MAX_AGE:
                del seen[stored_id]
        if seen != previous:
            await self.store.async_save({"enabled_at": enabled_at.isoformat(), "seen": seen})
