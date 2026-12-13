"""Washer programs marked Evo are prepared before the start is sent."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectorError, SocketTimeoutError
from aiohttp.client_reqrep import ConnectionKey
from homeassistant.exceptions import HomeAssistantError

from custom_components.haier_evo import const as C  # noqa: N812
from custom_components.haier_evo import device_laundry
from custom_components.haier_evo.device import device_part

from . import test_devices as base
from .conftest import REFRESH_URL, load_fixture
from .test_laundry_delivery import idle_account


async def washer_ready(hass, http, ws_factory):
    entry = await base.start(hass, http, ws_factory, idle_account(), {"laundry_control": True})
    washer = base.device_by_mac(entry, base.HW90["device_id"])
    washer.set_selected_program("Тёмные вещи")
    url = C.API_WASHER_PROGRAM.format(mac=washer.device_id)
    return entry, washer, url


def outbound(http):
    return [call for call in http.mock_calls if call[0] == "POST" and "/washer/" in str(call[1])]


async def test_dark_clothes_button_starts_the_prepared_instance(hass, aioclient_mock, ws_factory):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        aioclient_mock.post(url, json={"id": "prepared-wash"})
        aioclient_mock.post(url + "/start", status=204)
        key = next(x["key"] for x in washer.program_settings["fields"] if x.get("title") == "Температура")
        washer.configure_program("Тёмные вещи", {key: "40"})
        button = base.eid(hass, "button", f"{washer.device_id}_{washer.device_model}_laundry_start")
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        sent = outbound(aioclient_mock)
        assert [x[1].path.rsplit("/", 1)[-1] for x in sent] == ["program", "start"]
        prepare, start = [x[2] for x in sent]
        assert prepare["templateId"] == "330"
        assert prepare["config"]["link"] == {"name": "washTypeBlackClothing"}
        assert {"attrName": key, "attrValue": "40"} in prepare["config"]["selectedValues"]
        assert start["id"] == "prepared-wash"
        assert start["groupCommandRequest"]["action"] == "operation"
        assert {"commandName": key, "value": "40"} in start["groupCommandRequest"]["commands"]
        assert start["groupCommandRequest"]["trace"]
        assert ws_factory.current.sent == []
        with pytest.raises(HomeAssistantError) as err:
            await washer.start()
        assert err.value.translation_key == "laundry_start_pending"
        assert len(outbound(aioclient_mock)) == 2

        ws_factory.current.feed({
            "event": "ProgramWasherBaseEvent", "macAddress": washer.device_id,
            "data": {"program": {"title": "Тёмные вещи", "status": "IN_PROGRESS"}},
        })
        await hass.async_block_till_done()
        assert washer.state == "running"
        assert not washer._start_pending
    finally:
        await base.stop(hass, entry)


@pytest.mark.parametrize(("phase", "status", "reason"), [
    ("prepare", 400, "laundry_evo_prepare_failed"),
    ("start", 400, "laundry_evo_start_rejected"),
    ("start", 503, "laundry_evo_start_uncertain"),
])
async def test_evo_errors_do_not_repeat_start(hass, aioclient_mock, ws_factory, phase, status, reason):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        payload = {"error": {"message": "Потеряно соединение с устройством"}}
        if phase == "prepare":
            aioclient_mock.post(url, status=status, json=payload)
        else:
            aioclient_mock.post(url, json={"id": "prepared-wash"})
            aioclient_mock.post(url + "/start", status=status, json=payload)
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == reason
        if status == 400:
            assert error.value.translation_placeholders["reason"] == payload["error"]["message"]
        assert len(outbound(aioclient_mock)) == (1 if phase == "prepare" else 2)
        assert washer._start_pending is (status == 503)
        assert ws_factory.current.sent == []
    finally:
        await base.stop(hass, entry)


async def test_evo_preparation_requires_a_new_instance_id(hass, aioclient_mock, ws_factory):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        aioclient_mock.post(url, json={"id": "330"})
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == "laundry_evo_prepare_failed"
        assert len(outbound(aioclient_mock)) == 1
        assert not washer._start_pending
    finally:
        await base.stop(hass, entry)


@pytest.mark.parametrize("disable", [True, False], ids=["unload", "change-program"])
async def test_prepared_start_loses_ownership(hass, aioclient_mock, ws_factory, monkeypatch, disable):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def prepare(*_args):
        entered.set()
        await finish.wait()
        return "prepared-wash"

    monkeypatch.setattr(entry.runtime_data.client, "async_prepare_washer_program", prepare)
    aioclient_mock.post(url + "/start", status=204)
    task = asyncio.create_task(washer.start())
    try:
        async with asyncio.timeout(3):
            await entered.wait()
        if disable:
            hass.config_entries.async_update_entry(entry, options={C.CONF_LAUNDRY_CONTROL: False})
            await hass.async_block_till_done()
        else:
            regular = next(p["title"] for p in washer.programs if "evo_template_id" not in p)
            washer.set_selected_program(regular)
            with pytest.raises(HomeAssistantError) as error:
                await washer.start()
            assert error.value.translation_key == "laundry_busy"
        finish.set()
        with pytest.raises(HomeAssistantError) as error:
            await task
        assert error.value.translation_key == (
            "laundry_control_off" if disable else "laundry_parameters_program_changed"
        )
        assert outbound(aioclient_mock) == []
        assert ws_factory.current.sent == []
        assert not washer._start_pending
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await base.stop(hass, entry)


@pytest.mark.parametrize("link", ["OFFLINE", "ONLINE"])
async def test_uncertain_evo_start_requires_fresh_inactive_state(hass, aioclient_mock, ws_factory, monkeypatch, link):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        aioclient_mock.post(url, json={"id": "prepared-wash"})
        aioclient_mock.post(url + "/start", exc=SocketTimeoutError("read timed out"))
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == "laundry_evo_start_uncertain"

        complete = deepcopy(washer.status_data)
        partial = deepcopy(complete)
        partial["program"] = {}
        part = device_part(partial)
        part["status"] = link
        for attr in part["attributes"]:
            if str(attr.get("name")) in {washer.codes["onOffStatus"], washer.codes["cyclePhase"]}:
                attr["currentValue"] = None
        read = AsyncMock(side_effect=[partial, complete])
        monkeypatch.setattr(entry.runtime_data.client, "async_get_device_status", read)
        await entry.runtime_data._async_resync([washer])
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == "laundry_start_pending"
        assert len(outbound(aioclient_mock)) == 2

        await entry.runtime_data._async_resync([washer])
        assert not washer._start_pending
        assert len(outbound(aioclient_mock)) == 2
    finally:
        await base.stop(hass, entry)


async def test_exhausted_connect_attempts_leave_manual_retry_available(hass, aioclient_mock, ws_factory, monkeypatch):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        monkeypatch.setattr(C, "API_RETRY_BACKOFF", 0)
        aioclient_mock.post(url, json={"id": "prepared-wash"})
        connection = ConnectionKey("evo.haieronline.ru", 443, True, True, None, None, None)
        aioclient_mock.post(url + "/start", exc=ClientConnectorError(connection, OSError("no route")))
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == "laundry_evo_start_not_sent"
        assert not washer._start_pending
        assert len(outbound(aioclient_mock)) == 2 + C.API_CONNECT_RETRIES

        aioclient_mock.clear_requests()
        aioclient_mock.post(url, json={"id": "prepared-wash"})
        aioclient_mock.post(url + "/start", status=204)
        await washer.start()
        assert len(outbound(aioclient_mock)) == 2
    finally:
        await base.stop(hass, entry)


async def test_evo_401_renews_a_rejected_token_on_manual_retry(hass, aioclient_mock, ws_factory):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    try:
        client = entry.runtime_data.client
        client._token_issued -= C.TOKEN_FRESH + 1
        aioclient_mock.post(url, status=401)
        with pytest.raises(HomeAssistantError) as error:
            await washer.start()
        assert error.value.translation_key == "laundry_evo_prepare_failed"
        assert len(outbound(aioclient_mock)) == 1
        assert client._token_expire is None

        aioclient_mock.clear_requests()
        refreshed = load_fixture("login.json")
        refreshed["data"]["token"]["accessToken"] = "renewed-evo-test-token"
        aioclient_mock.post(REFRESH_URL, json=refreshed)
        aioclient_mock.post(url, json={"id": "prepared-wash"})
        aioclient_mock.post(url + "/start", status=204)
        await washer.start()
        assert any(str(call[1]) == REFRESH_URL for call in aioclient_mock.mock_calls)
        assert client._token == "renewed-evo-test-token"
        assert len(outbound(aioclient_mock)) == 2
    finally:
        await base.stop(hass, entry)


async def test_control_is_rechecked_after_token_wait(hass, aioclient_mock, ws_factory, monkeypatch):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    client = entry.runtime_data.client
    entered, finish = asyncio.Event(), asyncio.Event()
    real_get_token = client.async_get_token

    async def get_token():
        entered.set()
        await finish.wait()
        return await real_get_token()

    monkeypatch.setattr(client, "async_prepare_washer_program", AsyncMock(return_value="prepared-wash"))
    monkeypatch.setattr(client, "async_get_token", get_token)
    aioclient_mock.post(url + "/start", status=204)
    task = asyncio.create_task(washer.start())
    try:
        async with asyncio.timeout(3):
            await entered.wait()
        washer._apply_value(washer.codes["remoteCtrValid"], "0")
        finish.set()
        with pytest.raises(HomeAssistantError) as error:
            await task
        assert error.value.translation_key == "laundry_remote_off"
        assert not washer._start_pending
        assert outbound(aioclient_mock) == []
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await base.stop(hass, entry)


@pytest.mark.parametrize("data", [
    {"status": "PROGRAM_STARTED"},
    {"program": {"title": "Mixed", "status": "IN_PROGRESS"}},
])
@pytest.mark.parametrize("during_prepare", [False, True])
async def test_active_program_report_blocks_repeated_start(
    hass, aioclient_mock, ws_factory, monkeypatch, data, during_prepare,
):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    washer._apply_value(washer.codes["onOffStatus"], "0")
    assert washer.state == "off"
    button = base.eid(hass, "button", f"{washer.device_id}_{washer.device_model}_laundry_start")
    press = hass.services.async_call
    older_request = entry.runtime_data._now()
    active = {"event": "ProgramWasherBaseEvent", "data": data}
    reported = False

    async def prepare(*_args):
        nonlocal reported
        if during_prepare and not reported:
            washer.on_message(active)
            reported = True
        return "prepared-wash"

    prepare_mock = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(entry.runtime_data.client, "async_prepare_washer_program", prepare_mock)
    aioclient_mock.post(url + "/start", status=204)
    try:
        if not during_prepare:
            washer.on_message(active)
        for _ in range(2):
            with pytest.raises(HomeAssistantError) as error:
                await press("button", "press", {"entity_id": button}, blocking=True)
            assert error.value.translation_key == "laundry_cannot_start"
            assert washer.state == "off"
        assert prepare_mock.await_count == int(during_prepare)
        assert outbound(aioclient_mock) == []

        terminal = deepcopy(washer.status_data)
        terminal["program"] = {"status": "FINISHED"}
        washer.update_from_backend(terminal, requested_at=older_request)
        with pytest.raises(HomeAssistantError):
            await press("button", "press", {"entity_id": button}, blocking=True)

        incomplete = deepcopy(terminal)
        incomplete["program"] = {}
        device_part(incomplete)["attributes"] = []
        washer.update_from_backend(incomplete, requested_at=entry.runtime_data._now())
        with pytest.raises(HomeAssistantError):
            await press("button", "press", {"entity_id": button}, blocking=True)
        assert outbound(aioclient_mock) == []

        if during_prepare:
            washer.on_message({"event": "ProgramWasherBaseEvent", "data": {"status": "PROGRAM_FINISHED"}})
        else:
            washer.update_from_backend(terminal, requested_at=entry.runtime_data._now())
        await press("button", "press", {"entity_id": button}, blocking=True)
        assert [x[1].path.rsplit("/", 1)[-1] for x in outbound(aioclient_mock)] == ["start"]
    finally:
        await base.stop(hass, entry)


async def test_token_wait_does_not_spend_uncertain_start_protection(hass, aioclient_mock, ws_factory, monkeypatch):
    entry, washer, url = await washer_ready(hass, aioclient_mock, ws_factory)
    client = entry.runtime_data.client
    entered, finish = asyncio.Event(), asyncio.Event()
    real_get_token = client.async_get_token

    async def get_token():
        entered.set()
        await finish.wait()
        return await real_get_token()

    readback = AsyncMock()
    monkeypatch.setattr(device_laundry, "START_PENDING_TIMEOUT", 1)
    monkeypatch.setattr(device_laundry, "EVO_START_READBACK_DELAY", 0)
    monkeypatch.setattr(entry.runtime_data, "_async_resync", readback)
    monkeypatch.setattr(client, "async_prepare_washer_program", AsyncMock(return_value="prepared-wash"))
    monkeypatch.setattr(client, "async_get_token", get_token)
    aioclient_mock.post(url + "/start", exc=SocketTimeoutError("read timed out"))
    task = asyncio.create_task(washer.start())
    try:
        async with asyncio.timeout(3):
            await entered.wait()
        await asyncio.sleep(1.05)
        assert outbound(aioclient_mock) == []
        finish.set()
        with pytest.raises(HomeAssistantError) as error:
            await task
        assert error.value.translation_key == "laundry_evo_start_uncertain"
        with pytest.raises(HomeAssistantError) as retry:
            await washer.start()
        assert retry.value.translation_key == "laundry_start_pending"
        assert len(outbound(aioclient_mock)) == 1
        await hass.async_block_till_done()
        readback.assert_awaited_once_with([washer])
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await base.stop(hass, entry)
