"""TP-Link Kasa device driver: dimmer plugs and switches.

Each outlet is now its own Wi-Fi device on its own IP -- there is no shared
parent strip anymore, so each one connects, reconnects, and reports failure
independently. A dimmer dropping off Wi-Fi has no bearing on whether the
humidity switch is reachable.

Two device shapes are handled:

- **switch**: on/off only (a Kasa smart plug or wall switch). Driven by a
  boolean desired state.
- **dimmer**: on/off plus a 0-100 brightness level (HS220, KP405, and
  similar). Driven by an integer level; level 0 means fully off.

Brightness is read/set through whichever API the connected firmware exposes:
newer "smart"-protocol devices via the ``Light`` module, legacy IOT dimmers
(KP405, HS220) via their own ``set_brightness``/``brightness`` members. The
wrapper here hides that difference.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from kasa import Device, Discover, KasaException, Module

from .config import OutletConfig

log = logging.getLogger(__name__)


def _light_module(device: Device):
    """Return the device's Light module if it has one, else None."""
    try:
        return device.modules.get(Module.Light)
    except Exception:  # noqa: BLE001 - modules mapping shape varies by device
        return None


@dataclass
class OutletState:
    role: str
    kind: str
    desired_on: bool | None = None
    desired_level: int | None = None  # dimmers only
    actual_on: bool | None = None
    actual_level: int | None = None
    last_full_change: float = 0.0  # last on<->off transition, for anti-short-cycle
    blocked_reason: str = ""


class Outlet:
    """One Kasa device: connects, reconnects, and actuates on its own."""

    def __init__(self, cfg: OutletConfig) -> None:
        self.cfg = cfg
        self.state = OutletState(role=cfg.role, kind=cfg.kind)
        self._device: Device | None = None
        self._failures = 0
        self._backoff = cfg.reconnect_backoff_s
        self._next_connect_attempt = 0.0

    @property
    def available(self) -> bool:
        return self._device is not None and self._failures < self.cfg.max_consecutive_failures

    async def connect(self) -> bool:
        now = time.monotonic()
        if now < self._next_connect_attempt:
            return False

        kwargs: dict[str, object] = {"timeout": int(self.cfg.timeout)}
        if self.cfg.username:
            kwargs["username"] = self.cfg.username
            kwargs["password"] = self.cfg.password or ""

        try:
            device = await Discover.discover_single(self.cfg.host, **kwargs)
            await device.update()
        except (KasaException, OSError, asyncio.TimeoutError) as exc:
            self._schedule_retry()
            log.error(
                "Cannot reach %s (%s) at %s: %s (retrying in %.0fs)",
                self.cfg.role, self.cfg.kind, self.cfg.host, exc, self._backoff,
            )
            return False

        self._device = device
        self._failures = 0
        self._backoff = self.cfg.reconnect_backoff_s
        log.info("Connected to %s: %s (%s)", self.cfg.role, device.alias, device.model)
        return True

    def _schedule_retry(self) -> None:
        self._device = None
        self._next_connect_attempt = time.monotonic() + self._backoff
        self._backoff = min(self._backoff * 2, self.cfg.reconnect_backoff_max_s)

    async def refresh(self) -> bool:
        if self._device is None:
            return await self.connect()

        try:
            await self._device.update()
        except (KasaException, OSError, asyncio.TimeoutError) as exc:
            self._failures += 1
            log.warning("%s update failed (%d): %s", self.cfg.role, self._failures, exc)
            if self._failures >= self.cfg.max_consecutive_failures:
                self._schedule_retry()
            return False

        self._failures = 0
        self.state.actual_on = bool(self._device.is_on)
        if self.cfg.kind == "dimmer":
            self.state.actual_level = self._read_brightness()
        return True

    def _read_brightness(self) -> int | None:
        assert self._device is not None
        light = _light_module(self._device)
        if light is not None and hasattr(light, "brightness"):
            return int(light.brightness)
        if hasattr(self._device, "brightness"):
            return int(self._device.brightness)  # legacy IotDimmer
        return None

    async def _set_brightness(self, level: int) -> None:
        assert self._device is not None
        light = _light_module(self._device)
        if light is not None and hasattr(light, "set_brightness"):
            await light.set_brightness(level)
        elif hasattr(self._device, "set_brightness"):
            await self._device.set_brightness(level)  # legacy IotDimmer
        else:
            raise KasaException(f"{self.cfg.role}: device exposes no brightness control")

    def _short_cycle_block(self, want_on: bool) -> str:
        """Reason string if min_on_s/min_off_s forbids an on<->off transition."""
        state = self.state
        if state.actual_on is None or state.actual_on == want_on:
            return ""
        if state.last_full_change == 0.0:
            return ""  # first command since startup
        elapsed = time.monotonic() - state.last_full_change
        if state.actual_on and elapsed < self.cfg.min_on_s:
            return f"min_on {self.cfg.min_on_s - elapsed:.0f}s remaining"
        if not state.actual_on and elapsed < self.cfg.min_off_s:
            return f"min_off {self.cfg.min_off_s - elapsed:.0f}s remaining"
        return ""

    async def apply_switch(self, want: bool | None) -> None:
        """Drive an on/off outlet. None => fail-open policy decides."""
        state = self.state
        if want is None:
            want = False if self.cfg.off_on_fault else state.actual_on
            if want is None:
                return
        state.desired_on = want

        if not self.available:
            state.blocked_reason = "device offline"
            return
        if state.actual_on == want:
            state.blocked_reason = ""
            return

        blocked = self._short_cycle_block(want)
        if blocked:
            state.blocked_reason = blocked
            return

        await self._command(want)

    async def apply_dimmer(self, want_level: int | None) -> None:
        """Drive a dimmer outlet. None => fail-open policy decides.

        want_level of 0 turns the device fully off (not just dimmed to
        minimum) so it doesn't sit there drawing standby power on a lamp
        that's supposed to be out.
        """
        state = self.state
        cfg = self.cfg
        if want_level is None:
            want_level = 0 if cfg.off_on_fault else state.actual_level
            if want_level is None:
                return

        clamped = 0 if want_level <= 0 else max(cfg.min_level, min(cfg.max_level, want_level))
        state.desired_level = clamped
        want_on = clamped > 0
        state.desired_on = want_on

        if not self.available:
            state.blocked_reason = "device offline"
            return

        # A full on<->off transition still respects anti-short-cycle.
        if state.actual_on != want_on:
            blocked = self._short_cycle_block(want_on)
            if blocked:
                state.blocked_reason = blocked
                return
            await self._command(want_on)
            if want_on:
                await self._ramp_to(clamped, current=cfg.min_level)
            return

        if not want_on:
            state.blocked_reason = ""
            return

        current = state.actual_level if state.actual_level is not None else clamped
        await self._ramp_to(clamped, current=current)

    async def _ramp_to(self, target: int, *, current: int) -> None:
        """Move at most ramp_pct_per_cycle toward target, in one API call."""
        step = self.cfg.ramp_pct_per_cycle
        if target > current:
            level = min(target, current + step)
        elif target < current:
            level = max(target, current - step)
        else:
            self.state.blocked_reason = ""
            return
        try:
            await self._set_brightness(level)
        except (KasaException, OSError, asyncio.TimeoutError) as exc:
            self._on_command_failure(exc)
            return
        self.state.actual_level = level
        self.state.blocked_reason = ""
        log.debug("%s brightness -> %d%% (target %d%%)", self.cfg.role, level, target)

    async def _command(self, want_on: bool) -> None:
        assert self._device is not None
        try:
            if want_on:
                await self._device.turn_on()
            else:
                await self._device.turn_off()
        except (KasaException, OSError, asyncio.TimeoutError) as exc:
            self._on_command_failure(exc)
            return
        self.state.actual_on = want_on
        self.state.last_full_change = time.monotonic()
        self.state.blocked_reason = ""
        log.info("%s -> %s", self.cfg.role, "ON" if want_on else "OFF")

    def _on_command_failure(self, exc: Exception) -> None:
        self._failures += 1
        self.state.blocked_reason = f"command failed: {exc}"
        log.error("%s command failed: %s", self.cfg.role, exc)
        if self._failures >= self.cfg.max_consecutive_failures:
            self._schedule_retry()

    async def force_off(self) -> None:
        """Bypass anti-short-cycle. Used only on a safety shutdown."""
        self.state.last_full_change = 0.0
        if self.cfg.kind == "dimmer":
            await self.apply_dimmer(0)
        else:
            await self.apply_switch(False)

    async def close(self) -> None:
        if self._device is not None:
            try:
                await self._device.disconnect()
            except Exception:  # noqa: BLE001 - nothing useful to do on the way out
                pass
            self._device = None


class OutletBank:
    """All configured outlets, addressed by role name."""

    def __init__(self, outlets: dict[str, OutletConfig]) -> None:
        self.outlets = {role: Outlet(cfg) for role, cfg in outlets.items()}

    @property
    def states(self) -> dict[str, OutletState]:
        return {role: o.state for role, o in self.outlets.items()}

    @property
    def all_available(self) -> bool:
        return all(o.available for o in self.outlets.values())

    @property
    def unavailable_roles(self) -> list[str]:
        return [role for role, o in self.outlets.items() if not o.available]

    async def connect(self) -> None:
        await asyncio.gather(*(o.connect() for o in self.outlets.values()))

    async def refresh(self) -> None:
        await asyncio.gather(*(o.refresh() for o in self.outlets.values()))

    async def apply(self, desired: dict[str, bool | int | None]) -> None:
        """desired maps role -> bool (switches) or int level 0-100 (dimmers)."""
        tasks = []
        for role, want in desired.items():
            outlet = self.outlets.get(role)
            if outlet is None:
                log.error("Unknown outlet role %r", role)
                continue
            if outlet.cfg.kind == "dimmer":
                level = None if want is None else int(want)
                tasks.append(outlet.apply_dimmer(level))
            else:
                on = None if want is None else bool(want)
                tasks.append(outlet.apply_switch(on))
        await asyncio.gather(*tasks)

    async def all_fail_open_off(self) -> None:
        """Best-effort shutdown: drop everything that makes heat or water."""
        targets = [o for o in self.outlets.values() if o.cfg.off_on_fault]
        await asyncio.gather(*(o.force_off() for o in targets))

    async def close(self) -> None:
        await asyncio.gather(*(o.close() for o in self.outlets.values()))
