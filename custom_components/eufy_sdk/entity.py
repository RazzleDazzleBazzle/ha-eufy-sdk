"""Base entity for eufy_sdk — one HA device per eufy device (keyed by serial)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_point_in_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DOMAIN
from .coordinator import EufySdkDataUpdateCoordinator
from .schedule import MODE_SCHEDULE, next_schedule_boundary

if TYPE_CHECKING:
    from collections.abc import Callable

# A device→cloud settings change (e.g. camera enable/disable) lags the P2P write
# by a few seconds. So on write we hold the just-written value optimistically and
# reconcile via a delayed cloud re-pull: the hold is released ACTIVELY after that
# pull (not on a timeout), so the entity always re-renders to the true state — if
# the write didn't take, it reverts to the real value then.
POST_WRITE_REFRESH_SECS = 20


class EufySdkDeviceEntity(CoordinatorEntity[EufySdkDataUpdateCoordinator]):
    """An entity attached to one eufy device (`sn`), from the bridge device list."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(self, coordinator: EufySdkDataUpdateCoordinator, sn: str) -> None:
        """Bind to a device serial and build its HA device_info."""
        super().__init__(coordinator)
        self._sn = sn
        dev = coordinator.data.get(sn, {})
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, sn)},
            name=dev.get("name") or sn,  # the user's device name (e.g. "Dining room")
            manufacturer="eufy",
            model=dev.get("model") or dev.get("codec"),  # the model code, not the codec
            serial_number=sn,
        )

    @property
    def device(self) -> dict:
        """Return the latest device record (sn/name/codec/capabilities/stream)."""
        return self.coordinator.data.get(self._sn, {})

    @property
    def available(self) -> bool:
        """Available while the bridge still reports this device."""
        return super().available and self._sn in self.coordinator.data


def label_for(prop: str) -> str:
    """Turn a camelCase name into a human label ('statusLed' -> 'Status Led')."""
    spaced = re.sub(r"(?<!^)(?=[A-Z])", " ", prop)
    return spaced[:1].upper() + spaced[1:]


def has_capability(record: dict | None, capability: str) -> bool:
    """Whether a device record (from the bridge device list) declares a capability."""
    return capability in (record or {}).get("capabilities", [])


# Properties that stay a PRIMARY control (no entity_category), so they sit in the
# device's main Controls area rather than under Configuration. Everything else writable
# is a setting — the old eufy integration kept only enable/disable up top.
PRIMARY_CONTROL_PROPS = frozenset({"enabled"})


def is_setting(prop: str) -> bool:
    """Return True when a writable property is a setting, not a primary control."""
    return prop not in PRIMARY_CONTROL_PROPS


def classify(spec: dict[str, Any]) -> str | None:
    """
    Route one property spec to exactly one platform, so no two platforms claim it.

    A `kind: "bitfield"` (e.g. `aiDetectType`) is never a scalar you'd nudge — it's a
    pack of bits — so it routes to "bitfield" for bespoke handling (see bespoke.py):
    known ones become per-bit switches, unknown ones a read-only sensor.

    A writable number is only a `number` when it has a real scale (`kind` other than
    bitfield, or a `unit`) — a bounded quantity you'd adjust (brightness %, a timer).
    Otherwise it's an opaque code and becomes a read-only sensor, as does a writable
    enum with no options to choose from.
    """
    t, writable, kind = spec.get("type"), spec.get("writable"), spec.get("kind")
    if kind == "bitfield":
        return "bitfield"
    # A fixed set of choices (enumValues) is a select when writable, a labelled sensor
    # otherwise — regardless of the wire `type`, since some enums ride a numeric param
    # (e.g. hubAlarmTone is type "number", kind "enum").
    if spec.get("enumValues"):
        return "select" if writable else "sensor"
    has_scale = bool(kind or spec.get("unit"))
    if t == "bool":
        return "switch" if writable else "binary_sensor"
    if t == "number":
        return "number" if (writable and has_scale) else "sensor"
    if t in ("string", "enum"):
        return "sensor"
    return None


class EufySdkPropertyEntity(EufySdkDeviceEntity):
    """An entity bound to one property, reading its live value from the `state` map."""

    # How long to hold the optimistic value before trusting a re-poll. Override on a
    # subclass whose writes are known to lag the default further (see
    # alarm_control_panel.py's EufySdkAlarmControlPanel).
    _post_write_refresh_secs: int = POST_WRITE_REFRESH_SECS

    def __init__(
        self,
        coordinator: EufySdkDataUpdateCoordinator,
        sn: str,
        spec: dict[str, Any],
    ) -> None:
        """Bind to a property spec ({name, type, unit, kind, writable, enumValues})."""
        super().__init__(coordinator, sn)
        self._spec = spec
        self._prop: str = spec["name"]
        self._attr_unique_id = f"{sn}_{self._prop}"
        self._attr_name = label_for(self._prop)
        self._post_write_unsub: Callable[[], None] | None = None
        self._assumed_value: Any = None

    @property
    def prop_value(self) -> Any:
        """The held optimistic value if set, else the device's live state."""
        if self._assumed_value is not None:
            return self._assumed_value
        return self.device.get("state", {}).get(self._prop)

    async def write(self, value: Any) -> None:
        """Write, hold the value optimistically, and reconcile via a delayed pull."""
        client = self.coordinator.config_entry.runtime_data.client
        await client.set_property(self._sn, self._prop, value)
        # Keep the intended value shown until the delayed pull reconciles it.
        self._assumed_value = value
        self.async_write_ha_state()
        # Schedule one delayed re-pull (replacing any pending) so a slow change
        # is reflected without waiting for the next scheduled poll.
        if self._post_write_unsub is not None:
            self._post_write_unsub()
        self._post_write_unsub = async_call_later(
            self.hass, self._post_write_refresh_secs, self._post_write_refresh
        )

    @callback
    def _post_write_refresh(self, _now: Any) -> None:
        """Fire the delayed post-write reconcile."""
        self._post_write_unsub = None
        self.hass.async_create_task(self._reconcile())

    async def _reconcile(self) -> None:
        """Pull fresh cloud state, drop the optimistic hold, re-render to truth."""
        await self.coordinator.async_request_refresh()
        self._assumed_value = None
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending delayed refresh when the entity goes away."""
        if self._post_write_unsub is not None:
            self._post_write_unsub()
            self._post_write_unsub = None
        self._assumed_value = None
        await super().async_will_remove_from_hass()


class ScheduleBoundaryMixin:
    """
    Re-write an entity's state at each slot boundary of its station's timetable.

    While a station is on the Schedule policy, the mode it's enforcing depends on
    the clock, not on anything that arrives over the wire — see `schedule.py`'s own
    doc for why Eufy's MODE_SWITCH push can't be relied on to announce a slot
    turning over. Left alone, an entity reading that resolution would only ever
    re-check it on the next regular poll, up to a full `poll_interval_minutes`
    late. This schedules one local HA wake-up for the exact next boundary instead
    (`next_schedule_boundary`, computed from data already on hand — no extra cloud
    traffic), re-arming itself after each wake and whenever a fresh poll lands.

    Mix into a `EufySdkDeviceEntity` whose station has the `arming` capability,
    ahead of it in the MRO (`class Foo(ScheduleBoundaryMixin, EufySdkDeviceEntity,
    ...)`) so this class's lifecycle hooks run and still call onward to the
    entity's own.
    """

    _boundary_unsub: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Start following the timetable's slot boundaries."""
        await super().async_added_to_hass()
        self._arm_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Stop the pending boundary timer."""
        self._cancel_boundary()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Re-arm the boundary timer against the fresh state, then write."""
        self._arm_boundary()
        super()._handle_coordinator_update()

    def _cancel_boundary(self) -> None:
        if self._boundary_unsub is not None:
            self._boundary_unsub()
            self._boundary_unsub = None

    @callback
    def _arm_boundary(self) -> None:
        """Wake at the next slot start or end while the station is on Schedule."""
        self._cancel_boundary()
        state = self.device.get("state", {})
        if state.get("armingMode") not in (MODE_SCHEDULE, str(MODE_SCHEDULE)):
            return
        # "schedule", not the raw param-dictionary name "jsonSchedule" — this is
        # eufy-sdk's own `arming.schedule` capability member (see schedule.py's own
        # doc), which `alarm_state` below reads under this same name.
        at = next_schedule_boundary(state.get("schedule"), dt_util.now())
        if at is not None:
            self._boundary_unsub = async_track_point_in_time(
                self.hass, self._on_boundary, at
            )

    @callback
    def _on_boundary(self, _now: Any) -> None:
        """Write the state the new slot brings, then wait for the next boundary."""
        self._boundary_unsub = None
        self.async_write_ha_state()
        self._arm_boundary()
