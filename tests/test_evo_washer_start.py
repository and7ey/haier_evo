"""Washer programs marked Evo are prepared before the start is sent."""

from __future__ import annotations

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.haier_evo import const as C  # noqa: N812

from . import test_devices as base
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
