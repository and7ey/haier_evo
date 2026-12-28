"""The account inbox is independent of appliance telemetry and cloud push delivery."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.event.trigger import EventReceivedTrigger
from homeassistant.core import CoreState, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.trigger import TriggerConfig
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.haier_evo import const as C
from custom_components.haier_evo import maintenance
from custom_components.haier_evo.client import HaierClient, HaierConnectionError, HaierRateLimitError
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

async def test_catch_up_reads_the_fourth_page_once(hass, aioclient_mock, ws_factory, events):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    try:
        now = dt_util.utcnow()
        previous = now - timedelta(hours=1)
        washer = base.device_by_mac(entry, base.HW90["device_id"])
        for number in range(1, 4):
            aioclient_mock.get(feed_url(number), json=page(
                notification(f"other-{number}", now - timedelta(minutes=number), washer.device_id, type="OFFERS"),
                last=4,
            ))
        aioclient_mock.get(feed_url(4), json=page(
            notification("after-outage", now - timedelta(minutes=20), washer.device_id), last=4,
        ))
        feed = maintenance.DrumCleanFeed(entry.runtime_data, entry)
        seen = {}
        await feed.async_poll(previous, previous, seen, now)
        await feed.async_poll(previous, now, seen, now + timedelta(minutes=5))
        await hass.async_block_till_done()
        assert [event["notification_id"] for event in events] == ["after-outage"]
    finally:
        await base.stop(hass, entry)


async def test_invalid_calendar_date_does_not_stop_following_polls(hass, aioclient_mock, ws_factory, events):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    try:
        now = dt_util.utcnow()
        enabled = now - timedelta(minutes=5)
        washer = base.device_by_mac(entry, base.HW90["device_id"])
        malformed = {**notification("invalid", now, washer.device_id), "date": "2026-02-30T12:00:00Z"}
        first = notification("first", now - timedelta(minutes=1), washer.device_id)
        aioclient_mock.get(feed_url(1), json=page(malformed, first))
        feed = maintenance.DrumCleanFeed(entry.runtime_data, entry)
        seen = {}
        await feed.async_poll(enabled, enabled, seen, now)
        aioclient_mock.clear_requests()
        aioclient_mock.get(feed_url(1), json=page(
            notification("second", now + timedelta(minutes=1), washer.device_id), malformed, first,
        ))
        await feed.async_poll(enabled, now, seen, now + timedelta(minutes=5))
        await hass.async_block_till_done()
        assert [event["notification_id"] for event in events] == ["first", "second"]
    finally:
        await base.stop(hass, entry)


async def test_cached_washer_delivers_each_reminder_to_event_received(
    hass, aioclient_mock, ws_factory, events, monkeypatch,
):
    monkeypatch.setattr(maintenance.DrumCleanFeed, "async_run", AsyncMock())
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY, {C.CONF_DRUM_CLEAN_REMINDERS: True})
    try:
        block_status_read = asyncio.Event()

        async def waiting_for_cloud(*_args):
            await block_status_read.wait()

        monkeypatch.setattr(HaierClient, "async_get_device_status", waiting_for_cloud)
        assert await hass.config_entries.async_reload(entry.entry_id)
        washer = base.device_by_mac(entry, base.HW90["device_id"])
        assert entry.runtime_data.from_cache and not washer.synced
        entity_id = er.async_get(hass).async_get_entity_id("event", C.DOMAIN, washer.laundry_events.unique_id)
        initial_state = hass.states.get(entity_id).state
        dryer = base.device_by_mac(entry, base.HD80["device_id"])
        dryer_event = er.async_get(hass).async_get_entity_id("event", C.DOMAIN, dryer.laundry_events.unique_id)
        assert hass.states.get(dryer_event).state == "unavailable"
        changes = []
        calls = []

        @callback
        def run_action(payload, _description, _context):
            calls.append(payload["to_state"].attributes["notification_id"])
            return hass.async_create_task(asyncio.sleep(0))

        trigger = EventReceivedTrigger(hass, TriggerConfig(
            key="event.received",
            target={"entity_id": [entity_id]},
            options={"event_type": ["drum_clean_reminder"]},
        ))
        remove_trigger = await trigger.async_attach_runner(run_action)

        @callback
        def capture(event):
            state = event.data["new_state"]
            if state is not None and "notification_id" in state.attributes:
                changes.append((state.state, state.attributes["event_type"], state.attributes["notification_id"]))

        unsub = async_track_state_change_event(hass, entity_id, capture)
        try:
            now = dt_util.utcnow()
            enabled = now - timedelta(minutes=10)
            aioclient_mock.get(feed_url(1), json=page(
                notification("newer", now, washer.device_id),
                notification("older", now - timedelta(minutes=1), washer.device_id),
            ))
            await maintenance.DrumCleanFeed(entry.runtime_data, entry).async_poll(enabled, enabled, {}, now)
            await hass.async_block_till_done()
            assert not washer.synced
            assert [(event_type, identifier) for _, event_type, identifier in changes] == [
                ("drum_clean_reminder", "older"), ("drum_clean_reminder", "newer"),
            ]
            first, second = (dt_util.parse_datetime(state) for state, _, _ in changes)
            assert first < second
            assert [event["notification_id"] for event in events] == ["older", "newer"]
            assert calls == ["older", "newer"]
            assert initial_state == "unknown"
        finally:
            remove_trigger()
            unsub()
    finally:
        await base.stop(hass, entry)


async def test_only_washers_advertise_drum_clean_reminders(hass, aioclient_mock, ws_factory):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    try:
        for model, supported in [(base.HW90, True), (base.HD80, False)]:
            device = base.device_by_mac(entry, model["device_id"])
            entity_id = er.async_get(hass).async_get_entity_id("event", C.DOMAIN, device.laundry_events.unique_id)
            event_types = hass.states.get(entity_id).attributes["event_types"]
            assert ("drum_clean_reminder" in event_types) is supported
            assert "program_finished" in event_types and "error" in event_types
    finally:
        await base.stop(hass, entry)


async def test_reminder_store_survives_reload_and_is_removed_with_entry(
    hass, aioclient_mock, ws_factory, hass_storage, monkeypatch,
):
    monkeypatch.setattr(maintenance.DrumCleanFeed, "async_run", AsyncMock())
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY, {C.CONF_DRUM_CLEAN_REMINDERS: True})
    try:
        key = f"{C.DOMAIN}.{entry.entry_id}.drum_clean"
        date = dt_util.utcnow().isoformat()
        stored = {"enabled_at": date, "seen": {"reminder": date}}
        await maintenance.DrumCleanFeed(entry.runtime_data, entry).store.async_save(stored)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert hass_storage[key]["data"] == stored
        await hass.config_entries.async_remove(entry.entry_id)
        assert key not in hass_storage
    finally:
        if hass.config_entries.async_get_entry(entry.entry_id):
            await base.stop(hass, entry)


@pytest.mark.parametrize("unload_before_start", [False, True])
async def test_cold_start_waits_for_reminder_automations(
    hass, aioclient_mock, ws_factory, events, monkeypatch, unload_before_start,
):
    entry = await base.start(hass, aioclient_mock, ws_factory, base.LAUNDRY)
    washer = base.device_by_mac(entry, base.HW90["device_id"])
    entity_id = er.async_get(hass).async_get_entity_id("event", C.DOMAIN, washer.laundry_events.unique_id)
    store = maintenance.DrumCleanFeed(entry.runtime_data, entry).store
    enabled = dt_util.utcnow() - timedelta(hours=1)
    reminder = notification("while-offline", enabled + timedelta(minutes=5), washer.device_id)
    await store.async_save({"enabled_at": enabled.isoformat(), "seen": {}})
    await base.stop(hass, entry)
    hass.config_entries.async_update_entry(entry, options={C.CONF_DRUM_CLEAN_REMINDERS: True})
    hass.set_state(CoreState.not_running)
    blocked_status = asyncio.Event()

    async def waiting_for_cloud(*_args):
        await blocked_status.wait()

    monkeypatch.setattr(HaierClient, "async_get_device_status", waiting_for_cloud)
    triggers = [
        {"trigger": "event.received", "target": {"entity_id": [entity_id]},
         "options": {"event_type": ["drum_clean_reminder"]}},
        {"trigger": "event", "event_type": EVENT_TYPE, "event_data": {"type": "drum_clean_reminder"}},
    ]
    calls = []

    @callback
    def capture(event):
        calls.append(event.data["index"])

    remove = hass.bus.async_listen("drum_reminder_automation_test", capture)
    polled = asyncio.Event()
    real_poll = maintenance.DrumCleanFeed.async_poll

    async def poll(feed, *args):
        await real_poll(feed, *args)
        polled.set()

    monkeypatch.setattr(maintenance.DrumCleanFeed, "async_poll", poll)
    aioclient_mock.get(feed_url(1), json=page(reminder))
    try:
        assert await async_setup_component(hass, "automation", {"automation": [
            {"alias": f"Test reminder {index}", "triggers": [trigger],
             "actions": [{"event": "drum_reminder_automation_test", "event_data": {"index": index}}]}
            for index, trigger in enumerate(triggers)
        ]})
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert entry.runtime_data.from_cache
        await hass.async_block_till_done()
        assert not polled.is_set()
        assert not events

        if unload_before_start:
            await base.stop(hass, entry)
            await hass.async_start()
            await hass.async_block_till_done()
            assert not polled.is_set()
            assert calls == []
        else:
            await hass.async_start()
            async with asyncio.timeout(3):
                await polled.wait()
            await hass.async_block_till_done()
            assert sorted(calls) == [0, 1]
            assert [event["notification_id"] for event in events] == ["while-offline"]
            saved = await store.async_load()
            assert set(saved["seen"]) == {"while-offline"}
            polled.clear()
            assert await hass.config_entries.async_reload(entry.entry_id)
            async with asyncio.timeout(3):
                await polled.wait()
            await hass.async_block_till_done()
            assert sorted(calls) == [0, 1]
            assert [event["notification_id"] for event in events] == ["while-offline"]
    finally:
        remove()
        if entry.state.name == "LOADED":
            await base.stop(hass, entry)
