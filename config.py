"""Typed configuration loaded from config.yaml.

Everything tunable lives in YAML so you can adjust setpoints without touching
code (and so a bad edit fails loudly at startup instead of silently at 3am).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """Raised when config.yaml is malformed."""


def _parse_time(value: Any) -> time:
    parts = str(value).split(":")
    if len(parts) not in (2, 3):
        raise ConfigError(f"Bad time value {value!r}; expected HH:MM")
    return time(*(int(p) for p in parts))


def _require(mapping: dict, key: str, where: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"Missing required key {key!r} in {where}")
    return mapping[key]


# --------------------------------------------------------------------------- #
# Devices
#
# Each outlet is now its own Wi-Fi device (a Kasa dimmer plug or a Kasa
# switch/plug), plugged into a plain, non-smart power strip for physical
# distribution only. There is no shared parent device anymore, so each one
# connects, reconnects, and fails independently -- one dimmer dropping off
# Wi-Fi no longer has anything to do with whether the others are reachable.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AuthConfig:
    """Default credentials for KLAP-protocol devices (newer firmware, Tapo).

    Legacy IOT-protocol devices (HS220, KP405, HS200/KS200) need no
    credentials at all; leave this unset and it's simply never used.
    """

    username: str | None = None
    password: str | None = None


@dataclass(frozen=True)
class OutletConfig:
    """One Kasa device, addressed by its own IP."""

    role: str
    kind: str  # "dimmer" | "switch"
    host: str
    username: str | None = None
    password: str | None = None
    timeout: float = 5.0
    max_consecutive_failures: int = 3
    reconnect_backoff_s: float = 5.0
    reconnect_backoff_max_s: float = 120.0
    # Anti-short-cycle protection, applied to full on<->off transitions.
    # Mechanical dimmer relays, heat lamp filaments, and mercury-vapour UVB
    # ballasts all hate rapid switching.
    min_on_s: int = 180
    min_off_s: int = 180
    # If we lose the sensor that governs this outlet, should it fail open?
    # True for anything that makes heat or water. False for plain lighting.
    off_on_fault: bool = True

    # -- dimmer-only fields ------------------------------------------------ #
    # Cheap dimmer plugs and resistive heat elements often buzz, flicker, or
    # simply don't turn on reliably below roughly 8-10%. min_level treats
    # "any nonzero output" as this floor rather than whatever a raw
    # proportional calculation asks for.
    min_level: int = 8
    max_level: int = 100
    # Slew limit: the most the brightness is allowed to change in one control
    # cycle. Keeps a heat lamp filament and a dimmer's internal relay from
    # being slammed between 0 and 100 every cycle when a reading is noisy.
    ramp_pct_per_cycle: int = 15

    def __post_init__(self) -> None:
        if self.kind not in ("dimmer", "switch"):
            raise ConfigError(f"Outlet {self.role!r}: kind must be 'dimmer' or 'switch'")
        if not self.host:
            raise ConfigError(f"Outlet {self.role!r} needs a 'host'")
        if not 0 <= self.min_level <= self.max_level <= 100:
            raise ConfigError(f"Outlet {self.role!r}: need 0 <= min_level <= max_level <= 100")


# --------------------------------------------------------------------------- #
# Sensors
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SensorConfig:
    name: str
    driver: str  # sht4x | sht31d | ds18b20 | mlx90614 | simulated
    channel: str = "temperature"  # temperature | humidity | object | ambient
    address: int | None = None  # I2C address
    device_id: str | None = None  # 1-Wire ID, e.g. "28-0000079c0d1a"
    offset: float = 0.0  # calibration trim, applied after the median
    samples: int = 3  # median-of-N rejects single-sample garbage
    max_consecutive_failures: int = 3
    # Readings outside this window are treated as faults, not data. The
    # DS18B20 in particular reports exactly 85.0 when a conversion is
    # interrupted, and -127.0 when the bus is open.
    plausible_min: float = -20.0
    plausible_max: float = 70.0
    # Simulator-only
    sim_value: float = 25.0


# --------------------------------------------------------------------------- #
# Control loops
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Band:
    target: float
    hysteresis: float

    @property
    def turn_on_below(self) -> float:
        return self.target - self.hysteresis / 2

    @property
    def turn_off_above(self) -> float:
        return self.target + self.hysteresis / 2


@dataclass(frozen=True)
class LoopConfig:
    """A single closed loop: one sensor drives one outlet.

    Switch outlets are driven by plain hysteresis (on/off around the band).
    Dimmer outlets are driven proportionally: set ``proportional_range`` and
    the outlet ramps smoothly from ``max_level`` down to 0 as the reading
    approaches (or, for "lower", recedes from) the target, instead of
    snapping fully on and off. This is what actually gets a flatter
    temperature curve out of switched hardware.
    """

    name: str
    sensor: str
    outlet: str
    day: Band
    night: Band
    # "raise" = the appliance increases the measured value (heater, fogger).
    # "lower" = the appliance decreases it (exhaust fan, cooling).
    action: str = "raise"
    # Degrees (or %RH) of error over which a dimmer ramps from max_level to
    # 0. Required for loops driving a dimmer outlet; ignored for switches.
    proportional_range: float | None = None
    # Absolute limits. Crossing hard_max force-stops the appliance regardless
    # of setpoint and raises an alarm. hard_min only alarms.
    hard_max: float | None = None
    hard_min: float | None = None
    # Burst limiting, mainly for foggers/misters: never run longer than
    # max_on_s, then stay off for at least cooldown_s.
    max_on_s: int | None = None
    cooldown_s: int = 0

    def band(self, is_day: bool) -> Band:
        return self.day if is_day else self.night


# --------------------------------------------------------------------------- #
# Photoperiod
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LightConfig:
    """An outlet driven purely by the clock, not by a sensor.

    For a switch outlet (e.g. UVB) this is a plain on/off window. For a
    dimmer outlet, setting ``ramp_minutes`` fades brightness up/down over
    that many minutes at each transition instead of switching abruptly --
    a soft sunrise/sunset rather than a lamp snapping to full brightness.
    """

    outlet: str
    # Minutes relative to lights_on / lights_off. Staggering UVB a little
    # after the visible daylight is closer to a natural dawn and is easier on
    # mercury-vapour ballasts.
    on_offset_min: int = 0
    off_offset_min: int = 0
    # Dimmer only. 0 = hard on/off at full brightness.
    ramp_minutes: int = 0
    peak_level: int = 100


@dataclass(frozen=True)
class ScheduleConfig:
    timezone: str
    lights_on: time
    lights_off: time
    lights: list[LightConfig] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class NotifyConfig:
    enabled: bool = False
    ntfy_url: str = ""  # e.g. https://ntfy.sh/my-private-vivarium-topic
    min_interval_s: int = 900  # per-alert throttle so you don't get spammed
    timeout: float = 5.0


@dataclass(frozen=True)
class AppConfig:
    interval_s: float
    database: Path
    outlets: dict[str, OutletConfig]
    sensors: dict[str, SensorConfig]
    loops: list[LoopConfig]
    schedule: ScheduleConfig
    notify: NotifyConfig
    log_level: str = "INFO"
    # "leave" keeps the last relay states on a clean shutdown (systemd will
    # restart us in seconds). "safe" drops every fail-open outlet on the way
    # out. See README for why "leave" is the default.
    shutdown_action: str = "leave"


def load_config(path: str | Path) -> AppConfig:
    raw = yaml.safe_load(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml must contain a mapping at the top level")

    auth_raw = raw.get("auth") or {}
    auth = AuthConfig(username=auth_raw.get("username"), password=auth_raw.get("password"))

    outlets: dict[str, OutletConfig] = {}
    for role, spec in _require(raw, "outlets", "config").items():
        where = f"outlets.{role}"
        spec = spec or {}
        outlets[role] = OutletConfig(
            role=role,
            kind=_require(spec, "kind", where),
            host=_require(spec, "host", where),
            username=spec.get("username", auth.username),
            password=spec.get("password", auth.password),
            timeout=float(spec.get("timeout", 5.0)),
            max_consecutive_failures=int(spec.get("max_consecutive_failures", 3)),
            reconnect_backoff_s=float(spec.get("reconnect_backoff_s", 5.0)),
            reconnect_backoff_max_s=float(spec.get("reconnect_backoff_max_s", 120.0)),
            min_on_s=int(spec.get("min_on_s", 180)),
            min_off_s=int(spec.get("min_off_s", 180)),
            off_on_fault=bool(spec.get("off_on_fault", True)),
            min_level=int(spec.get("min_level", 8)),
            max_level=int(spec.get("max_level", 100)),
            ramp_pct_per_cycle=int(spec.get("ramp_pct_per_cycle", 15)),
        )

    sensors: dict[str, SensorConfig] = {}
    for name, spec in _require(raw, "sensors", "config").items():
        spec = spec or {}
        sensors[name] = SensorConfig(
            name=name,
            driver=_require(spec, "driver", f"sensors.{name}"),
            channel=spec.get("channel", "temperature"),
            address=spec.get("address"),
            device_id=spec.get("device_id"),
            offset=float(spec.get("offset", 0.0)),
            samples=int(spec.get("samples", 3)),
            max_consecutive_failures=int(spec.get("max_consecutive_failures", 3)),
            plausible_min=float(spec.get("plausible_min", -20.0)),
            plausible_max=float(spec.get("plausible_max", 70.0)),
            sim_value=float(spec.get("sim_value", 25.0)),
        )

    loops: list[LoopConfig] = []
    for name, spec in (raw.get("loops") or {}).items():
        where = f"loops.{name}"
        day_raw = _require(spec, "day", where)
        night_raw = _require(spec, "night", where)
        loop = LoopConfig(
            name=name,
            sensor=_require(spec, "sensor", where),
            outlet=_require(spec, "outlet", where),
            day=Band(float(day_raw["target"]), float(day_raw.get("hysteresis", 0.0))),
            night=Band(float(night_raw["target"]), float(night_raw.get("hysteresis", 0.0))),
            action=spec.get("action", "raise"),
            proportional_range=(
                None if spec.get("proportional_range") is None
                else float(spec["proportional_range"])
            ),
            hard_max=(None if spec.get("hard_max") is None else float(spec["hard_max"])),
            hard_min=(None if spec.get("hard_min") is None else float(spec["hard_min"])),
            max_on_s=(None if spec.get("max_on_s") is None else int(spec["max_on_s"])),
            cooldown_s=int(spec.get("cooldown_s", 0)),
        )
        if loop.action not in ("raise", "lower"):
            raise ConfigError(f"{where}: action must be 'raise' or 'lower'")
        if loop.sensor not in sensors:
            raise ConfigError(f"{where}: unknown sensor {loop.sensor!r}")
        if loop.outlet not in outlets:
            raise ConfigError(f"{where}: unknown outlet {loop.outlet!r}")
        outlet_cfg = outlets[loop.outlet]
        if outlet_cfg.kind == "dimmer" and loop.proportional_range is None:
            raise ConfigError(
                f"{where}: outlet {loop.outlet!r} is a dimmer; set 'proportional_range'"
            )
        if outlet_cfg.kind == "switch" and (
            day_raw.get("hysteresis") is None or night_raw.get("hysteresis") is None
        ):
            raise ConfigError(
                f"{where}: outlet {loop.outlet!r} is a switch; day/night need 'hysteresis'"
            )
        loops.append(loop)

    sched_raw = _require(raw, "schedule", "config")
    lights = []
    for spec in sched_raw.get("lights", []) or []:
        outlet = _require(spec, "outlet", "schedule.lights")
        if outlet not in outlets:
            raise ConfigError(f"schedule.lights: unknown outlet {outlet!r}")
        ramp_minutes = int(spec.get("ramp_minutes", 0))
        if ramp_minutes and outlets[outlet].kind != "dimmer":
            raise ConfigError(
                f"schedule.lights: outlet {outlet!r} is a switch; 'ramp_minutes' needs a dimmer"
            )
        lights.append(
            LightConfig(
                outlet=outlet,
                on_offset_min=int(spec.get("on_offset_min", 0)),
                off_offset_min=int(spec.get("off_offset_min", 0)),
                ramp_minutes=ramp_minutes,
                peak_level=int(spec.get("peak_level", 100)),
            )
        )
    schedule = ScheduleConfig(
        timezone=sched_raw.get("timezone", "UTC"),
        lights_on=_parse_time(_require(sched_raw, "lights_on", "schedule")),
        lights_off=_parse_time(_require(sched_raw, "lights_off", "schedule")),
        lights=lights,
    )

    notify_raw = raw.get("notify") or {}
    notify = NotifyConfig(
        enabled=bool(notify_raw.get("enabled", False)),
        ntfy_url=notify_raw.get("ntfy_url", ""),
        min_interval_s=int(notify_raw.get("min_interval_s", 900)),
        timeout=float(notify_raw.get("timeout", 5.0)),
    )

    # An outlet may be driven by a loop or by the schedule, never both.
    loop_outlets = {loop.outlet for loop in loops}
    light_outlets = {light.outlet for light in lights}
    clash = loop_outlets & light_outlets
    if clash:
        raise ConfigError(f"Outlets driven by both a loop and the schedule: {sorted(clash)}")

    shutdown_action = raw.get("shutdown_action", "leave")
    if shutdown_action not in ("leave", "safe"):
        raise ConfigError("shutdown_action must be 'leave' or 'safe'")

    return AppConfig(
        interval_s=float(raw.get("interval_s", 10.0)),
        database=Path(raw.get("database", "vivarium.sqlite3")).expanduser(),
        outlets=outlets,
        sensors=sensors,
        loops=loops,
        schedule=schedule,
        notify=notify,
        log_level=raw.get("log_level", "INFO"),
        shutdown_action=shutdown_action,
    )
