"""Washing machines, washer-dryers and dryers in the cloud's current format.

1.6.4 (reading) and 1.7.0 (control, beta), on asyncio. The
description of such a machine nests its attributes, without names, in
smartDeviceControl; what a code means is read from the app's screens next to
it, so models and kinds with other codes work alike.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_call_later

from . import config as CFG  # noqa: N812
from . import const as C  # noqa: N812
from .client import HaierApiError, HaierError, HaierRateLimitError, HaierRequestNotSent
from .device import (
    HaierCommandLocked,
    HaierCommandNotSent,
    HaierCommandRejected,
    HaierDevice,
    _norm,
    device_part,
    format_number,
    parsefloat,
)
from .laundry_events import LaundryEvents
from .programs import (
    ProgramValidationError,
    active_program_details,
    build_catalogue,
    enrich_label,
    program_settings,
)

# washing machines, washer-dryers and dryers
LAUNDRY_TYPES = ("WM", "WD", "DRY", "TD")
# the state of a program as the cloud names it (control.currentProgram / program / events)
LAUNDRY_PROGRAM_STATES = {
    "IN_PROGRESS": "running", "STARTED": "running", "PAUSED": "paused",
    "FINISHED": "finished", "CANCELED": "cancelled", "CANCELLED": "cancelled",
}
LAUNDRY_STATES = ("off", "idle", "running", "paused", "finished", "cancelled")
# the states the app offers each action in
LAUNDRY_ACTION_STATES = {
    "start": ("idle", "finished", "cancelled", "off"),
    "pause": ("running",),
    "resume": ("paused",),
    "cancel": ("running", "paused"),
}
LAUNDRY_ACTIONS = ("start", "pause", "resume", "cancel")
START_PENDING_TIMEOUT = 120
EVO_START_READBACK_DELAY = 10
_MEANING = re.compile(r"[A-Za-z][A-Za-z0-9]{2,40}")


def _d(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def laundry_codes(data: Any) -> dict[str, str]:
    """{meaning: attribute code} from the app's screens in a description.

    The attributes of a washer or a dryer come without names, and the codes
    differ between models (remaining hours: 31 on HW60, 32 on HW90); the app's
    screens link to them as {"name": code, "description": "remainingTimeHH"}.
    The first link of a meaning wins.
    """
    known = {str(a.get("name")) for a in device_part(data).get("attributes") or [] if isinstance(a, dict)}
    found: dict[str, str] = {}

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(node, dict):
            code, meaning = node.get("name"), node.get("description")
            if (isinstance(code, str) and code in known and isinstance(meaning, str)
                    and _MEANING.fullmatch(meaning) and meaning != "not found"):
                found.setdefault(meaning, code)
            for key, value in node.items():
                if key not in ("smartDeviceControl", "attributes"):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)

    walk(_d(data))
    return found


def laundry_screen(data: Any) -> dict:
    """The monitoring screen: a washer has it in allProgram, a dryer in device."""
    data = _d(data)
    for parent in (data.get("device"), data.get("allProgram")):
        screen = parent.get("monitoringScreen") if isinstance(parent, dict) else None
        if isinstance(screen, dict):
            return screen
    return {}


def laundry_phase_titles(data: Any) -> dict[str, str]:
    """{value of the cycle phase: the app's title}."""
    screen = laundry_screen(data)
    phase = _d(screen.get("phase"))
    titles = phase.get("cyclePhaseValueToTitle")
    out = (
        {str(k): str(v) for k, v in titles.items() if isinstance(v, str) and v.strip()}
        if isinstance(titles, dict) else {}
    )
    for block, key in (("weighing", "weightAttrValue"), ("finishing", "finishingAttrValue"),
                       ("finishing", "cyclePhaseValue"), ("freshAirSystem", "freshAirSystemAttrValue")):
        for parent in (screen, phase):
            part = parent.get(block)
            if isinstance(part, dict) and part.get(key) not in (None, "") and isinstance(part.get("title"), str):
                out.setdefault(str(part[key]), part["title"])
    return out


def laundry_parameters(data: Any) -> dict[str, dict]:
    """The program's parameters as the app names them: {code: {"title",
    "metadata", "flag"}} from enrichAttributes (temperature, spin, rinses,
    steam, anti-crease...; upstream issue #114): a washer has it at the top of
    its description, a dryer in "device".

    metadata is the app's entry of the parameter, its values are named with
    programs.enrich_label, as the program's details of the "Программа для
    запуска" select name them. flag: the parameter is only on or off. A code
    the device has no attribute of is left out; models number them
    differently (temperature: 48 on HW60, 50 on HW90 and HW70).
    """
    data = _d(data)
    known = {str(a.get("name")) for a in device_part(data).get("attributes") or [] if isinstance(a, dict)}
    enrich = _d(data.get("enrichAttributes") or _d(data.get("device")).get("enrichAttributes"))
    out: dict[str, dict] = {}
    for code, item in _d(enrich.get("attrs")).items():
        item = _d(item)
        title = item.get("title")
        if str(code) not in known or not isinstance(title, str) or not title.strip():
            continue
        names = {_norm(value) for value, option in _d(_d(item.get("list")).get("valueToIcon")).items()
                 if isinstance(_d(option).get("name"), str) and _d(option)["name"].strip()}
        out[str(code)] = {"title": title.strip(), "metadata": item, "flag": bool(names) and names <= {"0", "1"}}
    return out


# Meters the cloud gives no names for, read from the diagnostics of HW70-BP12337U1
# (upstream issue #114: the start, the end of a wash and the door opened): the
# energy and the water of the wash and in all, the washes. HW90-B14367U1 has the
# same attributes. They are recognised by code and definition together (the
# type and the maximum of each), all of them or none: another model numbering
# its attributes otherwise (HW60, the dryers) gets none of these sensors.
LAUNDRY_METERS = {
    "energy_total": ("40", "Double", "42949672.95"),   # kWh, 36.69 -> 37.21
    "energy_cycle": ("39", "Double", "655.35"),        # kWh of the wash, 0 -> 0.52
    "water_total": ("38", "Integer", "4294967295"),    # l, 2768 -> 2813
    "water_cycle": ("37", "Integer", "65535"),         # l of the wash, 0 -> 45
    "washes_total": ("36", "Integer", "65535"),        # 82 -> 83
    "washes_since_drum_clean": ("35", "Integer", "65535"),  # 26 -> 27
}
# the door lock of the same machines: true while a wash runs, false at its end
# with the door still closed (opening it changes code 31, not this one)
LAUNDRY_DOOR_LOCK = "21"
# the door itself: 1 open, 0 closed. Seven diagnostics of #114 agree, with three
# changes: opened after the wash, closed and opened again with the machine idle.
LAUNDRY_DOOR_OPEN = "31"


def laundry_meters(data: Any) -> dict[str, str]:
    """{meter: code} of LAUNDRY_METERS (and "door_lock", "door_open") when the
    description defines all of them as on HW70/HW90, else {}."""
    attrs = {str(a.get("name")): a for a in device_part(data).get("attributes") or [] if isinstance(a, dict)}

    def defined(code: str, data_type: str, maximum: str) -> bool:
        attr = _d(attrs.get(code))
        bounds = _d(_d(attr.get("range")).get("data"))
        return (attr.get("writable") is False and bounds.get("dataType") == data_type
                and str(bounds.get("maxValue")) == maximum and parsefloat(bounds.get("minValue")) == 0)

    if not all(defined(*spec) for spec in LAUNDRY_METERS.values()):
        return {}
    meters = {name: spec[0] for name, spec in LAUNDRY_METERS.items()}
    for name, code in (("door_lock", LAUNDRY_DOOR_LOCK), ("door_open", LAUNDRY_DOOR_OPEN)):
        flag = _d(attrs.get(code))
        values = {_norm(_d(item).get("data")) for item in _d(flag.get("list")).get("data") or []}
        if flag.get("writable") is False and values == {"0", "1"}:
            meters[name] = code
    return meters


def _drying(title: str) -> bool:
    title = title.lower()
    return "суш" in title or "dry" in title


def _value_allowed(field: dict, value: Any) -> bool:
    """A selected value is one the program's definition allows (its list or range)."""
    value_range = _d(field.get("valueRange"))
    options = _d(value_range.get("list")).get("data")
    if isinstance(options, list):
        return str(value) in {str(o.get("data")) for o in options if isinstance(o, dict)}
    bounds = _d(value_range.get("range")).get("data")
    if isinstance(bounds, dict):
        number = parsefloat(value)
        low, high = parsefloat(bounds.get("minValue")), parsefloat(bounds.get("maxValue"))
        return number is not None and (low is None or number >= low) and (high is None or number <= high)
    return True


def laundry_programs(data: Any) -> list[dict]:
    """The programs a washer or dryer is started with, in the app's order:
    [{"title", "link", "group", "commands"}].

    The app's catalogue (allProgram of a washer, device.programDetails of a
    dryer) links every program to its definition in
    smartDeviceControl.businessAttributes: a group command with a value for
    each of its attributes, the program's selected values over the defaults.
    Sending it starts the program. An attribute without a value (the delayed
    start's status: the machine sets it) is not sent, as the fork
    JampireX/haier_evo does on HW60. A program without a definition is not
    offered; of two with one title, the first.
    """
    data = _d(data)
    definitions: dict[str, dict] = {}
    for item in device_part(data).get("businessAttributes") or []:
        params = _d(_d(item).get("commandParameters"))
        if (isinstance(_d(item).get("name"), str) and params.get("name") not in (None, "")
                and isinstance(params.get("attrNameList"), list)):
            definitions[item["name"]] = params
    catalogue = []
    for block in _d(data.get("allProgram")).get("blocks") or []:
        for program in _d(block).get("programs") or []:
            item = _d(program)
            preview = _d(item.get("preview"))
            template = item.get("templateId") if preview.get("evoProgram") is True else None
            catalogue.append((preview.get("name"), _d(item.get("programConfig")), template))
    details = _d(_d(data.get("device")).get("programDetails")).get("details")
    for program in details if isinstance(details, list) else []:
        catalogue.append((_d(_d(program).get("detail")).get("name"), _d(_d(program).get("programConfig")), None))
    out: list[dict] = []
    titles: set[str] = set()
    for title, config, template in catalogue:
        link = _d(_d(config).get("link")).get("name")
        definition = definitions.get(link) if isinstance(link, str) else None
        if definition is None or not isinstance(title, str) or not title.strip() or title.strip() in titles:
            continue
        selected = {}
        for item in _d(config).get("selectedValues") or []:
            if isinstance(item, dict) and item.get("attrName") is not None and item.get("attrValue") is not None:
                selected[str(item["attrName"])] = item["attrValue"]
        commands = []
        for field in definition["attrNameList"]:
            if not isinstance(field, dict) or field.get("name") is None:
                continue
            value = selected.get(str(field["name"]))
            if value is None or not _value_allowed(field, value):
                value = field.get("defaultValue")
            if value is None or isinstance(value, dict | list):
                continue  # the machine sets it
            text = str(value).lower() if isinstance(value, bool) else str(value)
            commands.append({"commandName": str(field["name"]), "value": text})
        if commands:
            titles.add(title.strip())
            entry = {"title": title.strip(), "link": link, "group": str(definition["name"]), "commands": commands}
            if isinstance(template, str) and template.strip():
                entry["evo_template_id"] = template
                entry["evo_write_fields"] = [
                    str(field["name"]) for field in definition["attrNameList"]
                    if isinstance(field, dict) and field.get("name") is not None and str(field.get("valueType")) == "3"
                ]
            out.append(entry)
    return out


def laundry_actions(data: Any) -> dict[str, dict]:
    """{"pause" | "resume" | "cancel": {"commandName", "value"}} from the app's
    control screens: controlBlock of a washer, device.mainControl of a dryer.
    An action whose attribute the machine does not have is left out."""
    data = _d(data)
    known = {str(a.get("name")) for a in device_part(data).get("attributes") or [] if isinstance(a, dict)}
    washer, dryer = _d(data.get("controlBlock")), _d(_d(data.get("device")).get("mainControl"))
    pause, resume, cancel = _d(washer.get("pause")), _d(washer.get("resumeProgram")), _d(washer.get("cancel"))
    candidates = {
        "pause": (_d(pause.get("link")).get("name"), pause.get("pauseValue")),
        "resume": (_d(resume.get("link")).get("name") or _d(pause.get("link")).get("name"), resume.get("resumeValue")),
        "cancel": (_d(cancel.get("link")).get("name"), cancel.get("cancelValue")),
    }
    if dryer:
        dryer_pause = _d(_d(dryer.get("resumePause")).get("pause"))
        button = _d(dryer_pause.get("mainBtn"))
        code = _d(button.get("link")).get("name") or _d(dryer_pause.get("link")).get("name")
        dryer_cancel = _d(dryer.get("cancel"))
        candidates.update({
            "pause": (code, _d(button.get("onButton")).get("commandValue")),
            "resume": (code, _d(button.get("offButton")).get("commandValue")),
            "cancel": (_d(dryer_cancel.get("link")).get("name"), dryer_cancel.get("cancelValue")),
        })
    out = {}
    for action, (code, value) in candidates.items():
        if (code is not None and str(code) in known and isinstance(value, str | int | float)
                and not isinstance(value, bool) and str(value) != ""):
            out[action] = {"commandName": str(code), "value": str(value)}
    return out


class HaierLaundry(HaierDevice):
    """A washer, washer-dryer or dryer: what runs, the phase, the time left,
    remote control, the child lock and the alarms.

    Control is a beta, only with the entry's option "laundry_control" on: a
    program is chosen (nothing is sent) and started, paused, resumed or
    cancelled with the commands the cloud's description gives, and only when
    the machine allows remote control and is in a state the app offers the
    action in.
    """

    # A newer action supersedes an older one; start is never replayed automatically.
    absolute_commands = False

    def __init__(self, backend_data: dict | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.codes: dict[str, str] = {}
        self.phase_titles: dict[str, str] = {}
        self.parameters: dict[str, dict] = {}  # the program's parameters the app names (laundry_parameters)
        self.meters: dict[str, str] = {}  # energy, water, washes, the door of HW70/HW90 (laundry_meters)
        self.program_title: str | None = None
        self.program_status: str | None = None  # IN_PROGRESS, PAUSED, FINISHED... as the cloud says
        self.is_dryer = False
        self.programs: list[dict] = []
        self._program_catalog: list = []
        self.actions: dict[str, dict] = {}
        self.selected_program: str | None = None  # what the start button runs
        self._control_lock = asyncio.Lock()  # one command at a time
        self._start_pending = False
        self._active_program_reports = 0
        self._active_while_off_at: float | None = None
        self._start_sent_at: float | None = None
        self._cancel_start_pending: Callable[[], None] | None = None
        self._program_parameters: dict = {}
        self._active_program_values: dict = {}
        self.laundry_updated_at = 0.0  # last useful cycle feedback, separate from link traffic
        self.refresh_requested: bool | None = None
        self._get_status(backend_data or {})
        self.laundry_events = LaundryEvents(self)

    @staticmethod
    def describes(data: Any) -> bool:
        return isinstance(data, dict) and isinstance(data.get("smartDeviceControl"), dict)

    def _load_config_from_attributes(self, data: dict) -> None:
        config = CFG.HaierDeviceConfig(self.device_model, self.hass.config.path(C.DOMAIN))
        config.attrs = [CFG.Attribute(a) for a in device_part(data).get("attributes") or [] if isinstance(a, dict)]
        self._config = config
        for attr in config.attrs:
            self._apply_value(attr.code, attr.current)
        self.codes = laundry_codes(data)
        self._observe_laundry_properties({str(attr.code): attr.current for attr in config.attrs})
        self.phase_titles = laundry_phase_titles(data)
        self.parameters = laundry_parameters(data)
        self.meters = laundry_meters(data)
        self.is_dryer = isinstance(data.get("device"), dict)
        self._apply_program(self._program_block(data))
        self.programs = laundry_programs(data)
        self._program_catalog = build_catalogue(data, self._settings_programs, plain_titles=True)
        self.actions = laundry_actions(data)
        if self.selected_program not in {p["title"] for p in self.programs}:
            # the last program of the machine, as the app suggests it
            link = _d(_d(self._program_block(data)).get("config")).get("link")
            self.selected_program = next(
                (p["title"] for p in self.programs if p["link"] == _d(link).get("name")), None
            )
            self._program_parameters = {}

    @staticmethod
    def _program_block(data: Any) -> dict | None:
        data = _d(data)
        if isinstance(data.get("program"), dict):
            return data["program"]
        current = _d(data.get("control")).get("currentProgram")
        return current if isinstance(current, dict) else None

    def _apply_program(self, program: dict | None) -> None:
        if program is None:
            self.program_title = self.program_status = None
            self._active_program_values = {}
            return
        title = program.get("title")
        title = title.strip() if isinstance(title, str) and title.strip() else None
        if title != self.program_title:
            self._active_program_values = {}
        self.program_title = title
        status = program.get("status")
        self.program_status = (
            str(status).upper().removeprefix("PROGRAM_") if isinstance(status, str) and status else None
        )
        selected = _d(program.get("config")).get("selectedValues")
        if not isinstance(selected, list):
            selected = program.get("selectedValues")
        if isinstance(selected, list):
            self._active_program_values = {
                str(value["attrName"]): value["attrValue"] for value in selected
                if isinstance(value, dict) and value.get("attrName") is not None and value.get("attrValue") is not None
            }

        if LAUNDRY_PROGRAM_STATES.get(self.program_status or "") in ("running", "paused"):
            self._active_program_reports += 1
        if self.program_status in LAUNDRY_PROGRAM_STATES:
            self.laundry_updated_at = self._haier._now()

    def _observe_laundry_properties(self, properties: dict) -> None:
        for meaning in ("cyclePhase", "remainingDryTime", "remainingTimeHH", "remainingTimeMM"):
            code = self.codes.get(meaning)
            value = properties.get(code) if code is not None else None
            number = parsefloat(value)
            if (not isinstance(value, bool) and number is not None
                    and number == number and abs(number) != float("inf")):
                self.laundry_updated_at = self._haier._now()
                return

    def update_from_backend(self, data: dict, *, requested_at: float | None = None) -> None:
        if isinstance(data, dict):
            self._apply_program(self._program_block(data))
        super().update_from_backend(data)
        properties = {
            str(attr.get("name")): attr.get("currentValue")
            for attr in device_part(data).get("attributes") or [] if isinstance(attr, dict)
        }
        self._observe_laundry_properties(properties)
        state = self.state
        reported_program = LAUNDRY_PROGRAM_STATES.get(self.program_status or "")
        power = _norm(properties.get(self.codes.get("onOffStatus", "")))
        phase = _norm(properties.get(self.codes.get("cyclePhase", "")))
        confirms_inactive = self.connected and state in LAUNDRY_ACTION_STATES["start"] and (
            reported_program in ("finished", "cancelled")
            or (reported_program is None and (power == "0" or (power == "1" and phase == "0")))
        )
        if requested_at is not None and (
            self._active_while_off_at is None or requested_at >= self._active_while_off_at
        ):
            if reported_program in ("running", "paused") and self.power is False:
                self._active_while_off_at = self._haier._now()
            elif confirms_inactive:
                self._active_while_off_at = None
        if not self._start_pending:
            return
        if state in ("running", "paused") and (
            reported_program in ("running", "paused") or (power == "1" and phase.isdecimal() and phase != "0")
        ):
            self.clear_start_pending()
        elif (
            requested_at is not None and self._start_sent_at is not None
            and requested_at >= self._start_sent_at and confirms_inactive
        ):
            self.clear_start_pending()

    def _handle_status_update(self, received_message: dict) -> None:
        statuses = _d(received_message.get("payload")).get("statuses")
        for status in statuses if isinstance(statuses, list) else []:
            self._observe_laundry_properties(_d(_d(status).get("properties")))
        super()._handle_status_update(received_message)

    def _value(self, meaning: str) -> str | None:
        code = self.codes.get(meaning)
        return None if code is None else self._raw.get(code)

    def _flag(self, meaning: str) -> bool | None:
        raw = self._value(meaning)
        return None if raw is None else _norm(raw) == "1"

    def _number(self, meaning: str) -> int | None:
        number = parsefloat(self._value(meaning))
        return int(number) if number is not None and number == number and abs(number) != float("inf") else None

    @property
    def power(self) -> bool | None:
        return self._flag("onOffStatus")

    def parameter_value(self, code: str) -> str | None:
        """A program parameter in the app's words ("Выкл", "800", "Включен"),
        as the program's details name it (programs.enrich_label); a value the
        app gives no word for as it is ("3" rinses, "1.5" h)."""
        raw = self._raw.get(code)
        parameter = self.parameters.get(code)
        if raw is None or parameter is None:
            return None
        try:
            label = enrich_label(parameter["metadata"], raw)
        except ProgramValidationError:
            label = ""
        if label:
            return label
        number = parsefloat(raw)
        if number is not None and number == number and abs(number) != float("inf"):
            return format_number(number)
        return raw

    def meter_value(self, meter: str) -> float | None:
        number = parsefloat(self._raw.get(self.meters.get(meter, "")))
        return number if number is not None and number == number and abs(number) != float("inf") and number >= 0 else None

    @property
    def door_locked(self) -> bool | None:
        raw = self._raw.get(self.meters.get("door_lock", ""))
        return None if raw is None else _norm(raw) == "1"

    @property
    def door_open(self) -> bool | None:
        raw = self._raw.get(self.meters.get("door_open", ""))
        return None if raw is None else _norm(raw) == "1"

    def shown_parameters(self) -> dict[str, dict]:
        """The parameters worth a sensor: the machine reports a value (a code
        it leaves empty, rinses 135 on HW70, would never show one), and a
        washer without a dryer (type WM) skips the drying ones the cloud
        describes to every washer."""
        return {
            code: p for code, p in self.parameters.items()
            if self._raw.get(code) is not None and not (self.device_type == "WM" and _drying(p["title"]))
        }

    @property
    def remote_control(self) -> bool | None:
        return self._flag("remoteCtrValid")

    @property
    def child_lock(self) -> bool | None:
        return self._flag("childLockStatus")

    @property
    def phase_value(self) -> str | None:
        return self._value("cyclePhase")

    @property
    def phase(self) -> str | None:
        value = self.phase_value
        if value is None:
            return None
        return self.phase_titles.get(value) or f"Этап {value}"

    @property
    def remaining_time(self) -> int | None:
        """Minutes left; 0 for a machine that is off (it keeps the last value)."""
        if self.power is False:
            return 0
        if "remainingDryTime" in self.codes:
            return self._number("remainingDryTime")
        hours, minutes = self._number("remainingTimeHH"), self._number("remainingTimeMM")
        if hours is None and minutes is None:
            return None
        return (hours or 0) * 60 + (minutes or 0)

    @property
    def state(self) -> str | None:
        if self.power is False:
            return "off"
        state = LAUNDRY_PROGRAM_STATES.get(self.program_status or "")
        if state is not None:
            return state
        if self.phase_value is None:
            return None if self.power is None else "idle"
        return "idle" if self.phase_value == "0" else "running"

    def to_dict(self) -> dict:
        data = super().to_dict()
        data.update({
            "state": self.state,
            "program": self.program_title,
            "program_status": self.program_status,
            "phase": self.phase,
            "remaining_time": self.remaining_time,
            "remote_control": self.remote_control,
            "child_lock": self.child_lock,
            "codes": dict(self.codes),
            "meters": {meter: self.meter_value(meter) for meter in LAUNDRY_METERS if meter in self.meters},
            "door_locked": self.door_locked,
            "door_open": self.door_open,
            "parameters": {
                code: {"title": p["title"], "value": self.parameter_value(code)} for code, p in self.parameters.items()
            },
            "control": {
                "enabled": self.control_enabled,
                "programs": [p["title"] for p in self.programs],
                "actions": {k: dict(v) for k, v in self.actions.items()},
                "selected_program": self.selected_program,
            },
        })
        return data

    def on_message(self, message_dict: dict) -> None:
        was_connected, previous_link, previous_power = self.connected, self.link_status, self.power
        self.refresh_requested = None
        active_without_power = False
        event = message_dict.get("event")
        if event in ("ProgramWasherBaseEvent", "ProgramDryerBaseEvent"):
            # the program changed: started, paused, finished, cancelled
            data = _d(message_dict.get("data"))
            program = data["program"] if isinstance(data.get("program"), dict) else data
            status = _norm(program.get("status") or data.get("status")).upper().removeprefix("PROGRAM_")
            program_state = LAUNDRY_PROGRAM_STATES.get(status)
            active_without_power = self.power is False and program_state in ("running", "paused")
            if active_without_power:
                self._active_while_off_at = self._haier._now()
            elif program_state in ("finished", "cancelled"):
                self._active_while_off_at = None
            if isinstance(data.get("program"), dict):
                self._apply_program(data["program"])
            elif data.get("status") in ("PROGRAM_STARTED", "PROGRAM_FINISHED"):
                self.program_status = str(data["status"]).removeprefix("PROGRAM_").replace("STARTED", "IN_PROGRESS")
                if self.program_status == "IN_PROGRESS":
                    self._active_program_reports += 1
                self.laundry_updated_at = self._haier._now()
            self.changed_at = time.monotonic()
            if data.get("status") == "PROGRAM_STARTED":
                self.laundry_events.observe(started=True)
            elif data.get("status") in ("PROGRAM_CANCELLED", "PROGRAM_CANCELED"):
                self.laundry_events.observe(cancelled=True)
            self.notify()
        elif event == "alarms":
            alarms = _d(message_dict.get("payload")).get("alarms")
            if isinstance(alarms, list):
                self._set_alarms(alarms)
                self.notify()
        else:
            super().on_message(message_dict)
        if self.state in ("running", "paused"):
            self.clear_start_pending()
        if event == "deviceStatusEvent" and _d(message_dict.get("payload")).get("status") is not None and not self.connected:
            self.refresh_requested = False
        elif (not was_connected and self.connected
              or event == "deviceConnectionStatusEvent" and self.link_status == "GOOD" and previous_link != "GOOD"
              or self.connected and previous_power is False and self.power is True
              or self.connected and active_without_power):
            self.refresh_requested = True

    def create_entities_sensor(self) -> list:
        from . import sensor
        entities = [sensor.HaierLaundryStateSensor(self), sensor.HaierLaundryProgramSensor(self)]
        if "cyclePhase" in self.codes:
            entities.append(sensor.HaierLaundryPhaseSensor(self))
        if {"remainingDryTime", "remainingTimeHH", "remainingTimeMM"} & set(self.codes):
            entities.append(sensor.HaierLaundryRemainingTimeSensor(self))
        entities.extend(
            sensor.HaierLaundryParameterSensor(self, code, p["title"], p["flag"])
            for code, p in self.shown_parameters().items()
        )
        entities.extend(sensor.HaierLaundryMeterSensor(self, meter) for meter in LAUNDRY_METERS if meter in self.meters)
        return entities

    def create_entities_binary_sensor(self) -> list:
        from . import binary_sensor
        entities = [binary_sensor.HaierProblemSensor(self), binary_sensor.HaierConnectivitySensor(self)]
        if "remoteCtrValid" in self.codes:
            entities.append(binary_sensor.HaierLaundryRemoteControlSensor(self))
        if "childLockStatus" in self.codes:
            entities.append(binary_sensor.HaierLaundryChildLockSensor(self))
        if "door_lock" in self.meters:
            entities.append(binary_sensor.HaierLaundryDoorLockSensor(self))
        if "door_open" in self.meters:
            entities.append(binary_sensor.HaierLaundryDoorSensor(self))
        return entities

    def retired_unique_ids(self, platform: str) -> list[str]:
        """With the control turned off, its entities leave the registry (no orphans)."""
        retired = super().retired_unique_ids(platform)
        if not self.control_enabled:
            prefix = f"{self.device_id}_{self.device_model}"
            if platform == "button":
                retired += [f"{prefix}_laundry_{action}" for action in LAUNDRY_ACTIONS]
            elif platform == "select":
                retired.append(f"{prefix}_laundry_program")
        return retired

    # ---- control (beta)

    @property
    def control_enabled(self) -> bool:
        return bool(getattr(self._haier, "laundry_control", False))

    def _control_error(self, translation_key: str, **extra: str) -> HaierCommandLocked:
        return HaierCommandLocked(
            translation_domain=C.DOMAIN,
            translation_key=translation_key,
            translation_placeholders={"device": str(self.device_name), **extra},
        )

    def set_selected_program(self, title: str) -> None:
        """Choose what the start button runs; nothing is sent."""
        if title not in {p["title"] for p in self.programs}:
            raise self._control_error("laundry_unknown_program", program=str(title))
        if self.selected_program != title:
            self._program_parameters = {}
        self.selected_program = title
        self.notify()

    def _check_control(self, action: str, translation_key: str) -> None:
        """translation_key: the error when the state does not allow the action."""
        if not self.control_enabled:
            raise self._control_error("laundry_control_off")
        if self.remote_control is not True:
            # off on the machine, or the description does not say: the app sends nothing either
            raise self._control_error("laundry_remote_off")
        state = self.state
        # A live program report can arrive before the machine's power status.
        if action == "start" and self._active_while_off_at is not None:
            state = "running"
        if state not in LAUNDRY_ACTION_STATES[action] or (action != "start" and action not in self.actions):
            raise self._control_error(translation_key, state=str(state))

    async def _send_control(self, message: dict) -> None:
        if self._control_lock.locked():
            raise self._control_error("laundry_busy")  # a second press while the first one is on its way
        async with self._control_lock:
            await self._send_message({**message, "trace": str(uuid.uuid4())})

    async def start(self) -> None:
        """Start the selected program using the same transport as the app."""
        if self._start_pending:
            raise self._control_error("laundry_start_pending")
        if self._control_lock.locked():
            raise self._control_error("laundry_busy")
        async with self._control_lock:
            self._check_control("start", "laundry_cannot_start")
            program = next((p for p in self.programs if p["title"] == self.selected_program), None)
            if program is None:
                raise self._control_error("laundry_no_program")
            operation = {
                "action": "operation",
                "macAddress": self.device_id,
                "commandName": program["group"],
                "commands": self._start_commands(program),
                "trace": str(uuid.uuid4()),
            }
            if "evo_template_id" in program:
                await self._start_evo_program(program, operation)
                return
            self._mark_start_pending()
            try:
                await self._send_message(operation)
            except (HaierCommandRejected, HaierCommandNotSent):
                self.clear_start_pending()
                raise
            if self._start_pending:
                self._start_sent_at = self._haier._now()

    def _mark_start_pending(self) -> None:
        self._start_pending = True
        self._start_sent_at = None
        self._cancel_start_pending = async_call_later(self.hass, START_PENDING_TIMEOUT, self.clear_start_pending)

    async def _start_evo_program(self, program: dict, operation: dict) -> None:
        activity = self._active_program_reports

        def check() -> None:
            entry = self._haier._entry
            if (
                self._haier._stopping or entry is None
                or entry.state is not ConfigEntryState.LOADED
                or entry.runtime_data is not self._haier
                or not entry.options.get(C.CONF_LAUNDRY_CONTROL)
            ):
                raise self._control_error("laundry_control_off")
            self._check_control("start", "laundry_cannot_start")
            # Program events can arrive before the machine's power status.
            if activity != self._active_program_reports:
                raise self._control_error("laundry_cannot_start", state="running")
            if self.selected_program != program["title"]:
                raise self._parameter_error("laundry_parameters_program_changed")

        def before_post() -> None:
            check()
            self._start_pending = True

        values = {command["commandName"]: command["value"] for command in operation["commands"]}
        config = {
            "link": {"name": program["link"]},
            "selectedValues": [
                {"attrName": name, "attrValue": values[name]}
                for name in program["evo_write_fields"] if name in values
            ],
        }
        try:
            program_id = await self._haier.client.async_prepare_washer_program(
                self.device_id, program["evo_template_id"], config,
            )
        except HaierError as err:
            raise self._control_error("laundry_evo_prepare_failed", reason=str(err)) from err
        check()
        try:
            await self._haier.client.async_start_washer_program(self.device_id, program_id, operation, check=before_post)
        except (HaierCommandLocked, ServiceValidationError):
            self.clear_start_pending()
            raise
        except HaierRequestNotSent as err:
            self.clear_start_pending()
            raise self._control_error("laundry_evo_start_not_sent", reason=str(err)) from err
        except (HaierApiError, HaierRateLimitError) as err:
            self.clear_start_pending()
            raise self._control_error("laundry_evo_start_rejected", reason=str(err)) from err
        except HaierError as err:
            raise self._control_error("laundry_evo_start_uncertain") from err
        finally:
            if self._start_pending:
                # The control lock covers delivery. Start the timeout after the HTTP outcome.
                self._mark_start_pending()
                started = self._start_sent_at = self._haier._now()
                self._haier._create_task(self._async_check_evo_start(started), "washer start readback")

    async def _async_check_evo_start(self, started: float) -> None:
        await asyncio.sleep(EVO_START_READBACK_DELAY)
        if self._start_sent_at == started:
            await self._haier._async_resync([self])

    @callback
    def clear_start_pending(self, _now: Any = None) -> None:
        if self._cancel_start_pending is not None:
            self._cancel_start_pending()
            self._cancel_start_pending = None
        if self._start_pending:
            self._start_pending = False
            self._start_sent_at = None
            self.notify()

    async def _act(self, action: str, translation_key: str) -> None:
        self._check_control(action, translation_key)
        await self._send_control({"action": "command", "macAddress": self.device_id, "command": dict(self.actions[action])})

    async def pause(self) -> None:
        await self._act("pause", "laundry_cannot_pause")

    async def resume(self) -> None:
        await self._act("resume", "laundry_cannot_resume")

    async def cancel(self) -> None:
        await self._act("cancel", "laundry_cannot_cancel")

    def create_entities_select(self) -> list:
        if not (self.control_enabled and self.programs):
            return []
        from . import select
        return [select.HaierLaundryProgramSelect(self)]

    def create_entities_button(self) -> list:
        if not self.control_enabled:
            return []
        from . import button
        actions = (["start"] if self.programs else []) + [a for a in ("pause", "resume", "cancel") if a in self.actions]
        return [button.HaierLaundryButton(self, action) for action in actions]

    @property
    def _settings_programs(self) -> dict:
        return {p["title"]: {"commandName": p["group"], "commands": p["commands"]} for p in self.programs}

    @property
    def program_catalog(self) -> list:
        return self._program_catalog

    @property
    def program_settings(self) -> dict:
        if self.selected_program not in self._settings_programs:
            return {}
        try:
            settings = program_settings(
                self.status_data, self.selected_program, self._settings_programs[self.selected_program],
                self._program_parameters, self._raw, self.alarms,
            )
        except ProgramValidationError as err:
            return {
                "program": self.selected_program, "fields": [],
                "error": {"translation_key": err.translation_key,
                          "translation_placeholders": {"device": str(self.device_name)}},
            }
        return {key: value for key, value in settings.items() if key != "commands"}

    @property
    def active_program_details(self) -> dict:
        if not self.available or not self.program_title:
            return {}
        result = active_program_details(
            self.status_data, self.program_title, self._settings_programs, self._raw, self._active_program_values,
        )
        result["remaining_minutes"] = self.remaining_time
        return result

    def _parameter_error(self, translation_key: str) -> ServiceValidationError:
        return ServiceValidationError(
            translation_domain=C.DOMAIN, translation_key=translation_key,
            translation_placeholders={"device": str(self.device_name)},
        )

    def configure_program(self, program: str, parameters: dict) -> None:
        """Stage validated preferences; sending is reserved for the native start button."""
        if not self.control_enabled:
            raise self._parameter_error("laundry_control_off")
        if program != self.selected_program or program not in self._settings_programs:
            raise self._parameter_error("laundry_parameters_program_changed")
        if self.state in ("running", "paused"):
            raise self._parameter_error("laundry_parameters_active")
        if self._start_pending or self._control_lock.locked():
            raise self._parameter_error("laundry_busy")
        settings = self.program_settings
        if error := settings.get("error"):
            raise self._parameter_error(error["translation_key"])
        editable = {field["key"] for field in settings.get("fields", []) if not field.get("disabled")}
        if not isinstance(parameters, dict) or not parameters or not set(parameters) <= editable:
            raise self._parameter_error("laundry_parameters_unavailable")
        updated = {**self._program_parameters, **parameters}
        try:
            program_settings(self.status_data, program, self._settings_programs[program], updated, self._raw, self.alarms)
        except ProgramValidationError as err:
            raise self._parameter_error(err.translation_key) from err
        self._program_parameters = updated
        self.notify()

    def _start_commands(self, program: dict) -> list:
        if not self._program_parameters:
            return [dict(command) for command in program["commands"]]
        try:
            return program_settings(
                self.status_data, self.selected_program, self._settings_programs[self.selected_program],
                self._program_parameters, self._raw, self.alarms,
            )["commands"]
        except ProgramValidationError as err:
            raise self._parameter_error(err.translation_key) from err
