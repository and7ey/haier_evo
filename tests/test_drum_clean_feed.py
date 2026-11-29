"""The account inbox is independent of appliance telemetry and cloud push delivery."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from custom_components.haier_evo import const as C
from custom_components.haier_evo import maintenance
from custom_components.haier_evo.client import HaierConnectionError, HaierRateLimitError
from custom_components.haier_evo.laundry_events import EVENT_TYPE

from . import test_devices as base


@pytest.fixture
def events(hass):
    captured = []

    @callback
    def capture(event):
        captured.append(event.data)

    remove = hass.bus.async_listen(EVENT_TYPE, capture)
    yield captured
    remove()


def notification(identifier, date, mac, **changes):
    return {
        "id": identifier,
        "type": "IOT",
        "date": date.isoformat(),
        "title": "Напоминание об очистке",
        "description": "Перед следующим циклом рекомендуется выполнить очистку барабана.",
        "redirect": {"link": f"haierevo://device?type=WM&deviceId={mac}&uitype=Laundry"},
        **changes,
    }


def page(*items, last=1):
    return {"data": {"notifications": list(items), "lastPage": last}}


def feed_url(number):
    return f"{C.API_PATH}/v2/ru/notifications?page={number}"


async def test_fetches_account_inbox_and_announces_only_new_washer_reminders(
    hass, aioclient_mock, ws_factory, events,
):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    try:
        assert not any(call[1].path.endswith("/notifications") for call in aioclient_mock.mock_calls)
        washer = base.device_by_mac(entry, base.HW90["device_id"])
        old_state = washer.state
        now = dt_util.utcnow()
        enabled = now - timedelta(minutes=6)
        recent = now - timedelta(minutes=1)
        notice = notification("fresh-id", recent, washer.device_id)
        rejected = [
            notification("before-setup", enabled - timedelta(seconds=1), washer.device_id),
            notification("other-device", recent, "01:23:45:67:89:ab"),
            notification("dryer", recent, base.HD80["device_id"]),
            notification("offer", recent, washer.device_id, type="OFFERS"),
            notification("other-cleaning", recent, washer.device_id, description="Очистите фильтр."),
            notification("missing-device-id", recent, washer.device_id, redirect={"link": "haierevo://device"}),
            {**notice, "id": "bad-date", "date": 3},
        ]
        aioclient_mock.get(feed_url(1), json=page(notice, *rejected))
        feed = maintenance.DrumCleanFeed(entry.runtime_data, entry)
        seen = {}
        await feed.async_poll(enabled, enabled, seen, now)
        await hass.async_block_till_done()
        assert seen == {"fresh-id": recent.isoformat()}
        assert [e["type"] for e in events] == ["drum_clean_reminder"]
        assert events[0]["entity_id"].startswith("event.")
        assert events[0]["notification_id"] == "fresh-id"
        assert events[0]["message"] == notice["description"]
        assert events[0]["errors"] == [] and events[0]["program"] is None
        assert washer.state == old_state and ws_factory.current.sent == []

        restored = await maintenance.DrumCleanFeed(entry.runtime_data, entry).store.async_load()
        assert restored == {"enabled_at": enabled.isoformat(), "seen": seen}
        await feed.async_poll(enabled, now, restored["seen"], now + timedelta(minutes=1))
        await hass.async_block_till_done()
        assert len(events) == 1
    finally:
        await base.stop(hass, entry)


async def test_pagination_and_order_even_when_washer_has_no_current_snapshot(hass, aioclient_mock, ws_factory, events):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    try:
        washer = base.device_by_mac(entry, base.HW90["device_id"])
        washer.laundry_events._latest = None
        now = dt_util.utcnow()
        enabled = now - timedelta(minutes=10)
        newer = notification("newer", now - timedelta(minutes=1), washer.device_id)
        older = notification("older", now - timedelta(minutes=3), washer.device_id)
        aioclient_mock.get(feed_url(1), json=page(newer, last=2))
        aioclient_mock.get(feed_url(2), json=page(older, last=2))
        await maintenance.DrumCleanFeed(entry.runtime_data, entry).async_poll(enabled, enabled, {}, now)
        await hass.async_block_till_done()
        assert [event["notification_id"] for event in events] == ["older", "newer"]
    finally:
        await base.stop(hass, entry)


async def test_rate_limit_and_transient_failure_pause_the_feed(hass, monkeypatch):
    entry = base.make_entry(hass)
    feed = maintenance.DrumCleanFeed(SimpleNamespace(hass=hass), entry)
    feed.async_poll = AsyncMock(side_effect=[HaierRateLimitError(900), HaierConnectionError("temporary"), None])
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
    monkeypatch.setattr(maintenance, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await feed.async_run()
    assert [call.args[0] for call in sleep.await_args_list] == [900, 1800, maintenance.POLL_SECONDS]


async def test_option_wires_one_account_feed_when_two_washers_exist(hass, aioclient_mock, ws_factory, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(maintenance.DrumCleanFeed, "async_run", run)
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY, {C.CONF_DRUM_CLEAN_REMINDERS: True})
    try:
        run.assert_awaited_once()
    finally:
        await base.stop(hass, entry)
