"""Control logic: photoperiod scheduling and per-outlet control loops.

Two control modes now, chosen by outlet kind:

- **Switch outlets** (humidity, UVB) still use hysteresis: on below the low
  edge of the band, off above the high edge, hold in between. This is the
  right choice for anything that is genuinely on/off hardware.

- **Dimmer outlets** (heat, visible light) use proportional control: output
  ramps from ``max_level`` down to 0 as the reading closes in on target,
  over ``proportional_range`` degrees. There's still a hard cutoff at
  ``hard_max``, and the dimmer's own slew limiting (in outlets.py) keeps any
  single cycle's brightness change bounded.

Neither is a PID. With mains-switched hardware and an enclosure's worth of
thermal mass, proportional-only control gets most of the benefit of a
smoother curve without the tuning burden or windup hazards of adding an
integral term.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta

from .config import LightConfig, LoopConfig, OutletConfig, ScheduleConfig
from .sensors import Reading

log = logging.getLogger(__name__)


def _in_window(now: dtime, start: dtime, end: dtime) -> bool:
    """True if ``now`` falls in [start, end), handling windows over midnight."""
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _shift(base: dtime, minutes: int) -> dtime:
    anchor = datetime(2000, 1, 1, base.hour, base.minute, base.second)
    return (anchor + timedelta(minutes=minutes)).time()


def _minutes_between(a: dtime, b: dtime) -> float:
    """Minutes from clock time a to clock time b, forward only, wrapping midnight."""
    anchor = datetime(2000, 1, 1, a.hour, a.minute, a.second)
    target = datetime(2000, 1, 1, b.hour, b.minute, b.second)
    delta = (target - anchor).total_seconds() / 60.0
    return delta if delta >= 0 else delta + 24 * 60


class Photoperiod:
    def __init__(self, cfg: ScheduleConfig, outlets: dict[str, OutletConfig]) -> None:
        self.cfg = cfg
        self.outlets = outlets

    def is_day(self, now: datetime) -> bool:
        return _in_window(now.timetz().replace(tzinfo=None), self.cfg.lights_on, self.cfg.lights_off)

    def light_states(self, now: datetime) -> dict[str, bool | int]:
        """Desired on/off (switches) or brightness level (dimmers)."""
        clock = now.timetz().replace(tzinfo=None)
        states: dict[str, bool | int] = {}
        for light in self.cfg.lights:
            outlet_cfg = self.outlets[light.outlet]
            start = _shift(self.cfg.lights_on, light.on_offset_min)
            end = _shift(self.cfg.lights_off, light.off_offset_min)
            in_window = _in_window(clock, start, end)

            if outlet_cfg.kind != "dimmer" or light.ramp_minutes <= 0:
                states[light.outlet] = in_window if outlet_cfg.kind == "switch" else (
                    light.peak_level if in_window else 0
                )
                continue

            # Ramped sunrise/sunset: fade in over ramp_minutes after "start",
            # hold at peak, fade out over ramp_minutes before "end".
            since_start = _minutes_between(start, clock)
            until_end = _minutes_between(clock, end)
            if not in_window:
                states[light.outlet] = 0
            elif since_start < light.ramp_minutes:
                frac = since_start / light.ramp_minutes
                states[light.outlet] = round(light.peak_level * frac)
            elif until_end < light.ramp_minutes:
                frac = until_end / light.ramp_minutes
                states[light.outlet] = round(light.peak_level * frac)
            else:
                states[light.outlet] = light.peak_level
        return states


@dataclass
class LoopResult:
    name: str
    outlet: str
    value: float | None
    setpoint: float
    desired: bool | int | None
    reason: str
    alarm: str = ""


class SwitchLoop:
    """Plain hysteresis for on/off outlets (humidity, UVB, etc.)."""

    def __init__(self, cfg: LoopConfig) -> None:
        self.cfg = cfg
        self._state = False
        self._on_since: float | None = None
        self._cooldown_until = 0.0

    def _wants_on(self, value: float, turn_on_below: float, turn_off_above: float) -> bool:
        if self.cfg.action == "raise":
            if value < turn_on_below:
                return True
            if value > turn_off_above:
                return False
        else:
            if value > turn_off_above:
                return True
            if value < turn_on_below:
                return False
        return self._state

    def evaluate(self, reading: Reading, is_day: bool) -> LoopResult:
        band = self.cfg.band(is_day)
        now = time.monotonic()

        if not reading.ok or reading.value is None:
            self._state = False
            self._on_since = None
            return LoopResult(
                self.cfg.name, self.cfg.outlet, None, band.target, None, "sensor fault",
                alarm=f"{self.cfg.name}: sensor {self.cfg.sensor} unreadable ({reading.detail})",
            )

        value = reading.value
        alarm = ""

        if self.cfg.hard_max is not None and value >= self.cfg.hard_max:
            self._state = False
            self._on_since = None
            self._cooldown_until = max(self._cooldown_until, now + self.cfg.cooldown_s)
            return LoopResult(
                self.cfg.name, self.cfg.outlet, value, band.target, False, "hard max exceeded",
                alarm=f"{self.cfg.name}: {value:.1f} at or above hard limit {self.cfg.hard_max}",
            )
        if self.cfg.hard_min is not None and value <= self.cfg.hard_min:
            alarm = f"{self.cfg.name}: {value:.1f} at or below hard minimum {self.cfg.hard_min}"

        if now < self._cooldown_until:
            self._state = False
            self._on_since = None
            remaining = self._cooldown_until - now
            return LoopResult(
                self.cfg.name, self.cfg.outlet, value, band.target, False,
                f"cooldown {remaining:.0f}s", alarm,
            )

        want = self._wants_on(value, band.turn_on_below, band.turn_off_above)

        if want and self.cfg.max_on_s is not None:
            if self._on_since is not None and now - self._on_since >= self.cfg.max_on_s:
                self._state = False
                self._on_since = None
                self._cooldown_until = now + self.cfg.cooldown_s
                return LoopResult(
                    self.cfg.name, self.cfg.outlet, value, band.target, False,
                    "max run time reached", alarm,
                )

        if want and not self._state:
            self._on_since = now
        elif not want:
            self._on_since = None
        self._state = want

        reason = (
            f"{value:.1f} vs {band.target:.1f} "
            f"[{band.turn_on_below:.1f}, {band.turn_off_above:.1f}] {'day' if is_day else 'night'}"
        )
        return LoopResult(self.cfg.name, self.cfg.outlet, value, band.target, want, reason, alarm)


class DimmerLoop:
    """Proportional control for dimmer outlets (heat, visible light)."""

    def __init__(self, cfg: LoopConfig, outlet_cfg: OutletConfig) -> None:
        self.cfg = cfg
        self.outlet_cfg = outlet_cfg
        assert cfg.proportional_range is not None

    def _level_for(self, value: float, target: float) -> int:
        rng = self.cfg.proportional_range
        if self.cfg.action == "raise":
            error = target - value  # positive => too cold => more power
        else:
            error = value - target  # positive => too hot/humid => more power
        if error <= 0:
            return 0
        frac = min(1.0, error / rng)
        return round(frac * self.outlet_cfg.max_level)

    def evaluate(self, reading: Reading, is_day: bool) -> LoopResult:
        band = self.cfg.band(is_day)

        if not reading.ok or reading.value is None:
            return LoopResult(
                self.cfg.name, self.cfg.outlet, None, band.target, None, "sensor fault",
                alarm=f"{self.cfg.name}: sensor {self.cfg.sensor} unreadable ({reading.detail})",
            )

        value = reading.value
        alarm = ""

        if self.cfg.hard_max is not None and value >= self.cfg.hard_max:
            return LoopResult(
                self.cfg.name, self.cfg.outlet, value, band.target, 0, "hard max exceeded",
                alarm=f"{self.cfg.name}: {value:.1f} at or above hard limit {self.cfg.hard_max}",
            )
        if self.cfg.hard_min is not None and value <= self.cfg.hard_min:
            alarm = f"{self.cfg.name}: {value:.1f} at or below hard minimum {self.cfg.hard_min}"

        level = self._level_for(value, band.target)
        reason = (
            f"{value:.1f} vs {band.target:.1f} (range {self.cfg.proportional_range}) "
            f"-> {level}% {'day' if is_day else 'night'}"
        )
        return LoopResult(self.cfg.name, self.cfg.outlet, value, band.target, level, reason, alarm)


class Controller:
    def __init__(
        self, loops: list[LoopConfig], schedule: ScheduleConfig, outlets: dict[str, OutletConfig]
    ) -> None:
        self.loops: list[SwitchLoop | DimmerLoop] = []
        for cfg in loops:
            outlet_cfg = outlets[cfg.outlet]
            if outlet_cfg.kind == "dimmer":
                self.loops.append(DimmerLoop(cfg, outlet_cfg))
            else:
                self.loops.append(SwitchLoop(cfg))
        self.photoperiod = Photoperiod(schedule, outlets)

    def evaluate(
        self, readings: dict[str, Reading], now: datetime
    ) -> tuple[dict[str, bool | int | None], list[LoopResult], list[str]]:
        is_day = self.photoperiod.is_day(now)
        desired: dict[str, bool | int | None] = dict(self.photoperiod.light_states(now))
        results: list[LoopResult] = []
        alarms: list[str] = []

        for loop in self.loops:
            reading = readings.get(
                loop.cfg.sensor,
                Reading(loop.cfg.sensor, None, False, 1, "sensor not configured"),
            )
            result = loop.evaluate(reading, is_day)
            desired[result.outlet] = result.desired
            results.append(result)
            if result.alarm:
                alarms.append(result.alarm)

        return desired, results, alarms
