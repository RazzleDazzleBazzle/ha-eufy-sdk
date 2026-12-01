"""
Unit tests for the alarm panel's `alarm_state` resolution.

Home Assistant isn't required: as in test_schedule.py, the module is loaded by file
path, here with the few HA names it imports stubbed out. schedule.py is the real one.
Run with: python3 -m pytest tests
"""

from __future__ import annotations

import enum
import importlib.util
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

_PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "eufy_sdk"
_PKG = "eufy_sdk_alarm_under_test"


class _State(enum.Enum):
    ARMED_AWAY = "armed_away"
    ARMED_HOME = "armed_home"
    ARMED_NIGHT = "armed_night"
    DISARMED = "disarmed"


class _Base:
    pass


def _stub(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


def _load(name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"{_PKG}.{name}", _PKG_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# Saturday 2026-11-07 09:36, the moment the bug was seen live.
_NOW = datetime(2026, 11, 7, 9, 36)  # noqa: DTZ001

_saved = dict(sys.modules)
sys.modules.update(
    {
        "homeassistant": _stub("homeassistant"),
        "homeassistant.components": _stub("homeassistant.components"),
        "homeassistant.components.alarm_control_panel": _stub(
            "homeassistant.components.alarm_control_panel",
            AlarmControlPanelEntity=_Base,
            AlarmControlPanelEntityFeature=SimpleNamespace(
                ARM_HOME=1, ARM_AWAY=2, ARM_NIGHT=4
            ),
            AlarmControlPanelState=_State,
        ),
        "homeassistant.util": _stub(
            "homeassistant.util", dt=SimpleNamespace(now=lambda: _NOW)
        ),
        _PKG: _stub(_PKG),
        f"{_PKG}.entity": _stub(
            f"{_PKG}.entity",
            EufySdkPropertyEntity=type("EufySdkPropertyEntity", (), {}),
            ScheduleBoundaryMixin=type("ScheduleBoundaryMixin", (), {}),
            has_capability=lambda *_: False,
        ),
    }
)
_load("schedule")
_panel = _load("alarm_control_panel")
for _name in set(sys.modules) - set(_saved):
    del sys.modules[_name]

# Home all day Saturday (week 6), as the timetable said when the bug was seen.
_SCHEDULE = {
    "schedules": [
        {"week": 6, "start_h": 6, "start_m": 0, "end_h": 21, "end_m": 0, "mode_id": 1},
    ]
}
_LABELS = {"0": "away", "1": "home", "2": "schedule", "3": "custom1", "63": "disarmed"}


def _alarm_state(value: object) -> _State | None:
    entity = SimpleNamespace(
        prop_value=value,
        _label_by_raw=_LABELS,
        _sn="station",
        device={"state": {"schedule": _SCHEDULE}},
        coordinator=SimpleNamespace(current_arming_modes={}),
    )
    return _panel.EufySdkAlarmControlPanel.alarm_state.fget(entity)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, _State.ARMED_AWAY),
        (1, _State.ARMED_HOME),
        (3, _State.ARMED_NIGHT),
        (63, _State.DISARMED),
    ],
)
def test_wire_integer_from_a_poll(value: int, expected: _State) -> None:
    """A polled wire integer maps straight to its mode."""
    assert _alarm_state(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("away", _State.ARMED_AWAY),
        ("home", _State.ARMED_HOME),
        ("custom1", _State.ARMED_NIGHT),
        ("disarmed", _State.DISARMED),
    ],
)
def test_label_held_after_a_write_is_not_replaced_by_the_timetable(
    value: str, expected: _State
) -> None:
    """write() holds a label; the panel showing the slot instead faked a Home arm."""
    assert _alarm_state(value) is expected


@pytest.mark.parametrize("value", [2, "2", "schedule"])
def test_schedule_policy_still_resolves_through_the_timetable(value: object) -> None:
    """The Schedule policy, in any form, still shows the current slot's mode."""
    assert _alarm_state(value) is _State.ARMED_HOME


def test_post_write_refresh_is_lengthened_for_the_alarm_panel() -> None:
    """armingMode writes lag the base 20s reconcile; see entity.py's default."""
    assert _panel.EufySdkAlarmControlPanel._post_write_refresh_secs == 45
