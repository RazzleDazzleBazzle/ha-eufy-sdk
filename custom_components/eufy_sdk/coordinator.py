"""DataUpdateCoordinator for eufy_sdk — owns the bridge connection + the device list."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    EufySdkApiClientAuthenticationError,
    EufySdkApiClientCommunicationError,
    EufySdkApiClientError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .data import EufySdkConfigEntry


# One failed poll marks every entity unavailable until the next one, a full poll
# interval away. Retry once this soon after a failure instead.
FAST_RETRY_SECS = 45


class EufySdkDataUpdateCoordinator(DataUpdateCoordinator[dict[str, dict]]):
    """Keep the bridge connected and expose the device list as `{sn: device}`."""

    config_entry: EufySdkConfigEntry

    # Anker Solix devices (separate account/backend), kept apart from the eufy `data`
    # so the eufy platforms never iterate them: `{sn: {productCode, name, category,
    # capabilities, values, ...}}`. Empty unless the bridge has SOLIX_* configured;
    # reassigned per-update, so the class-level {} is only an initial fallback. Live
    # values arrive via `solixReading` events.
    solix_devices: ClassVar[dict[str, dict]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Init the coordinator, plus the event-only state a poll never carries."""
        super().__init__(*args, **kwargs)
        # station sn -> the last armingModeChanged push's own resolved `currentMode`
        # label. NOT part of the polled device list (armingMode reads back the
        # POLICY, e.g. literally "schedule" forever) — this is the schedule/geo
        # resolution that only ever arrives on this one event, so it has to be
        # cached here rather than re-derived from a fresh read. See
        # alarm_control_panel.py.
        self.current_arming_modes: dict[str, str] = {}
        self._fast_retry_unsub: Callable[[], None] | None = None

    @callback
    def _schedule_fast_retry(self) -> None:
        """Arm one early retry, unless one is already pending."""
        if self._fast_retry_unsub is None:
            self._fast_retry_unsub = async_call_later(
                self.hass, FAST_RETRY_SECS, self._fast_retry
            )

    @callback
    def _fast_retry(self, _now: Any) -> None:
        """Run the pending early retry."""
        self._fast_retry_unsub = None
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _cancel_fast_retry(self) -> None:
        """Drop a pending early retry: a poll succeeded, or the entry is unloading."""
        if self._fast_retry_unsub is not None:
            self._fast_retry_unsub()
            self._fast_retry_unsub = None

    async def async_shutdown(self) -> None:
        """Cancel a pending early retry along with the coordinator."""
        self._cancel_fast_retry()
        await super().async_shutdown()

    @callback
    def apply_contact_event(self, evt: dict[str, Any]) -> None:
        """Show a door/window sensor's pushed open/closed state now, not next poll."""
        # `data` is None until the first refresh; the event can arrive before it.
        device = (self.data or {}).get(evt.get("deviceSn") or evt.get("sn"))
        if device is None or not isinstance(evt.get("open"), bool):
            return
        device.setdefault("state", {})["contact"] = evt["open"]
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, dict]:
        """Ensure the connection is up, confirm we're authed, and return the devices."""
        client = self.config_entry.runtime_data.client
        try:
            if not client.connected:
                await client.connect()
            auth = await client.auth_status()
            state = auth.get("state")
            if state in ("require_2fa", "require_captcha"):
                # Genuinely needs the user — start the reauth flow.
                msg = f"bridge needs re-authentication (state: {state})"
                raise ConfigEntryAuthFailed(msg)
            if state != "ok":
                # Transient: the bridge is still booting/logging in ("pending" after a
                # restart). Retry soon instead of freezing the entry in reauth; one
                # boot-window poll must not stop updates indefinitely.
                self._schedule_fast_retry()
                msg = f"bridge not ready yet (state: {state})"
                raise UpdateFailed(msg)
            devices = await client.list_devices()
        except EufySdkApiClientAuthenticationError as err:
            raise ConfigEntryAuthFailed(err) from err
        except EufySdkApiClientError as err:
            self._schedule_fast_retry()
            # A timed-out socket still looks connected, so drop it or the retry hangs on
            # it too. An error the bridge *answered* with came over a healthy one.
            if isinstance(err, EufySdkApiClientCommunicationError):
                await client.reset_connection()
            raise UpdateFailed(err) from err
        # Solix is optional + independent: a hiccup must not fail the eufy update.
        try:
            solix = await client.list_solix_devices()
            self.solix_devices = {d["sn"]: d for d in solix if d.get("sn")}
        except EufySdkApiClientError:
            self.solix_devices = getattr(self, "solix_devices", {})
        self._cancel_fast_retry()
        return {d["sn"]: d for d in devices if d.get("sn")}
