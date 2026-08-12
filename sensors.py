"""Sensor backends plus the filtering and fault-detection layer around them.

Every hardware read is blocking (I2C or sysfs), so reads are pushed onto a
worker thread and the event loop stays responsive. A sensor that fails, or
that returns a physically implausible number, reports ``ok=False`` rather than
handing a bad value to the control loops.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import statistics
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .config import SensorConfig

log = logging.getLogger(__name__)


class SensorError(RuntimeError):
    """A single read attempt failed."""


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #


class SensorBackend(ABC):
    @abstractmethod
    def read(self) -> float:
        """Return one raw reading, or raise SensorError."""


def _shared_i2c(frequency: int = 100_000):
    """One I2C bus object shared by every I2C backend.

    The MLX90614 is only specified to 100kHz, so the whole bus runs at 100kHz.
    The SHT4x and SHT31 are perfectly happy there.
    """
    if not hasattr(_shared_i2c, "_bus"):
        import board  # noqa: PLC0415  (hardware-only import)
        import busio  # noqa: PLC0415

        _shared_i2c._bus = busio.I2C(board.SCL, board.SDA, frequency=frequency)
    return _shared_i2c._bus


class SHT4xBackend(SensorBackend):
    """Sensirion SHT40/41/45 combined temperature + humidity."""

    _devices: dict[int, object] = {}

    def __init__(self, channel: str, address: int | None) -> None:
        import adafruit_sht4x  # noqa: PLC0415

        addr = address or 0x44
        if addr not in SHT4xBackend._devices:
            SHT4xBackend._devices[addr] = adafruit_sht4x.SHT4x(_shared_i2c(), address=addr)
        self._dev = SHT4xBackend._devices[addr]
        self._channel = channel

    def read(self) -> float:
        try:
            temperature, humidity = self._dev.measurements
        except Exception as exc:  # noqa: BLE001 - surface any bus error uniformly
            raise SensorError(f"SHT4x read failed: {exc}") from exc
        return temperature if self._channel == "temperature" else humidity


class SHT31DBackend(SensorBackend):
    """Sensirion SHT31-D, the older sibling of the SHT4x."""

    _devices: dict[int, object] = {}

    def __init__(self, channel: str, address: int | None) -> None:
        import adafruit_sht31d  # noqa: PLC0415

        addr = address or 0x44
        if addr not in SHT31DBackend._devices:
            SHT31DBackend._devices[addr] = adafruit_sht31d.SHT31D(_shared_i2c(), address=addr)
        self._dev = SHT31DBackend._devices[addr]
        self._channel = channel

    def read(self) -> float:
        try:
            if self._channel == "temperature":
                return float(self._dev.temperature)
            return float(self._dev.relative_humidity)
        except Exception as exc:  # noqa: BLE001
            raise SensorError(f"SHT31D read failed: {exc}") from exc


class MLX90614Backend(SensorBackend):
    """Non-contact IR thermometer, for basking *surface* temperature.

    Air temperature at the basking site is not what the animal experiences.
    Surface temperature is, and this is the cheapest way to measure it.
    """

    def __init__(self, channel: str, address: int | None) -> None:
        import adafruit_mlx90614  # noqa: PLC0415

        self._dev = adafruit_mlx90614.MLX90614(_shared_i2c(), address=address or 0x5A)
        self._channel = channel

    def read(self) -> float:
        try:
            if self._channel == "ambient":
                return float(self._dev.ambient_temperature)
            return float(self._dev.object_temperature)
        except Exception as exc:  # noqa: BLE001
            raise SensorError(f"MLX90614 read failed: {exc}") from exc


class DS18B20Backend(SensorBackend):
    """1-Wire probe read straight from sysfs. No library needed.

    Requires ``dtoverlay=w1-gpio`` in /boot/firmware/config.txt.
    """

    def __init__(self, device_id: str | None) -> None:
        if not device_id:
            raise SensorError("ds18b20 requires 'device_id' (e.g. 28-0000079c0d1a)")
        matches = glob.glob(f"/sys/bus/w1/devices/{device_id}/w1_slave")
        if not matches:
            raise SensorError(f"1-Wire device {device_id} not present")
        self._path = matches[0]

    def read(self) -> float:
        try:
            with open(self._path) as handle:
                raw = handle.read()
        except OSError as exc:
            raise SensorError(f"1-Wire read failed: {exc}") from exc

        first_line, _, rest = raw.partition("\n")
        if not first_line.strip().endswith("YES"):
            raise SensorError("1-Wire CRC check failed")
        marker = rest.find("t=")
        if marker < 0:
            raise SensorError("1-Wire payload missing temperature field")
        millidegrees = int(rest[marker + 2 :].strip())
        value = millidegrees / 1000.0
        # 85.000 exactly is the DS18B20 power-on-reset register value, which
        # means the conversion never completed. It is never a real reading.
        if millidegrees == 85000:
            raise SensorError("DS18B20 returned its power-on default (85.0)")
        if millidegrees == -127000:
            raise SensorError("DS18B20 bus appears open (-127.0)")
        return value


class SimulatedBackend(SensorBackend):
    """Lets the whole controller run on a laptop with no hardware attached."""

    def __init__(self, value: float) -> None:
        self._value = value

    def read(self) -> float:
        import random  # noqa: PLC0415

        return self._value + random.uniform(-0.2, 0.2)


_BACKENDS = {
    "sht4x": lambda c: SHT4xBackend(c.channel, c.address),
    "sht31d": lambda c: SHT31DBackend(c.channel, c.address),
    "mlx90614": lambda c: MLX90614Backend(c.channel, c.address),
    "ds18b20": lambda c: DS18B20Backend(c.device_id),
    "simulated": lambda c: SimulatedBackend(c.sim_value),
}


def build_backend(cfg: SensorConfig) -> SensorBackend:
    try:
        factory = _BACKENDS[cfg.driver]
    except KeyError:
        raise SensorError(
            f"Unknown sensor driver {cfg.driver!r}; expected one of {sorted(_BACKENDS)}"
        ) from None
    return factory(cfg)


# --------------------------------------------------------------------------- #
# Filtering layer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Reading:
    name: str
    value: float | None
    ok: bool
    failures: int
    detail: str = ""


def _to_configured_unit(value_c: float, cfg: SensorConfig) -> float:
    """Backends always report Celsius; convert once, here, for temperature
    channels so every setpoint downstream (loops, hard limits, plausibility
    bounds) is expressed in whatever unit this sensor is configured for."""
    if cfg.channel == "humidity" or cfg.unit == "C":
        return value_c
    return value_c * 9.0 / 5.0 + 32.0


class Sensor:
    def __init__(self, cfg: SensorConfig) -> None:
        self.cfg = cfg
        self._backend: SensorBackend | None = None
        self._init_error: str = ""
        self._failures = 0
        try:
            self._backend = build_backend(cfg)
        except Exception as exc:  # noqa: BLE001
            # Don't let one missing probe stop the whole controller booting.
            self._init_error = str(exc)
            log.error("Sensor %s failed to initialise: %s", cfg.name, exc)

    @property
    def healthy(self) -> bool:
        return self._failures < self.cfg.max_consecutive_failures

    async def read(self) -> Reading:
        if self._backend is None:
            self._failures += 1
            return Reading(self.cfg.name, None, False, self._failures, self._init_error)

        samples: list[float] = []
        errors: list[str] = []
        for _ in range(max(1, self.cfg.samples)):
            try:
                samples.append(await asyncio.to_thread(self._backend.read))
            except SensorError as exc:
                errors.append(str(exc))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))
            if self.cfg.samples > 1:
                await asyncio.sleep(0.05)

        if not samples:
            self._failures += 1
            detail = errors[-1] if errors else "no samples"
            log.warning("Sensor %s read failed (%dx): %s", self.cfg.name, self._failures, detail)
            return Reading(self.cfg.name, None, False, self._failures, detail)

        value = statistics.median(samples)
        value = _to_configured_unit(value, self.cfg) + self.cfg.offset

        if not (self.cfg.plausible_min <= value <= self.cfg.plausible_max):
            self._failures += 1
            detail = (
                f"{value:.2f} outside plausible range "
                f"[{self.cfg.plausible_min}, {self.cfg.plausible_max}]"
            )
            log.warning("Sensor %s implausible: %s", self.cfg.name, detail)
            return Reading(self.cfg.name, None, False, self._failures, detail)

        self._failures = 0
        return Reading(self.cfg.name, value, True, 0)


class SensorHub:
    def __init__(self, configs: dict[str, SensorConfig]) -> None:
        self.sensors = {name: Sensor(cfg) for name, cfg in configs.items()}

    async def read_all(self) -> dict[str, Reading]:
        names = list(self.sensors)
        results = await asyncio.gather(*(self.sensors[n].read() for n in names))
        return dict(zip(names, results, strict=True))