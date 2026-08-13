"""Entry point: sensors -> control -> outlets, once every interval_s."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import AppConfig, load_config
from .control import Controller
from .notify import Notifier
from .outlets import OutletBank
from .sensors import SensorHub
from .storage import Storage

log = logging.getLogger("vivarium")


def _systemd_notifier():
    """Optional systemd watchdog integration; a no-op if sdnotify is absent."""
    try:
        import sdnotify  # noqa: PLC0415
    except ImportError:
        return None
    return sdnotify.SystemdNotifier()


class Application:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.schedule.timezone)
        self.sensors = SensorHub(cfg.sensors)
        self.outlets = OutletBank(cfg.outlets)
        self.controller = Controller(cfg.loops, cfg.schedule, cfg.outlets)
        self.storage = Storage(cfg.database)
        self.notifier = Notifier(cfg.notify)
        self.stop_event = asyncio.Event()
        self._sd = _systemd_notifier()
        self._unavailable_roles: set[str] = set()
        self._cycles = 0

    async def run(self) -> None:
        await self.outlets.connect()
        if self._sd:
            self._sd.notify("READY=1")

        log.info("Controller running; interval %.1fs", self.cfg.interval_s)
        await self.storage.log_event(self._now(), "INFO", "controller started")

        while not self.stop_event.is_set():
            try:
                await self.cycle()
            except Exception:  # noqa: BLE001 - one bad cycle must not kill the loop
                log.exception("Unhandled error in control cycle")
                await self.notifier.send(
                    "cycle-error", "Controller hit an unhandled error; check the logs."
                )

            if self._sd:
                self._sd.notify("WATCHDOG=1")

            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=self.cfg.interval_s)
            except asyncio.TimeoutError:
                pass

        await self.shutdown()

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    async def cycle(self) -> None:
        now = self._now()
        readings = await self.sensors.read_all()
        desired, results, alarms = self.controller.evaluate(readings, now)

        await self.outlets.refresh()
        await self.outlets.apply(desired)
        await self.storage.log_cycle(now, readings, self.outlets.states)

        for result in results:
            value = "--" if result.value is None else f"{result.value:.1f}"
            if result.desired is None:
                state = "??"
            elif isinstance(result.desired, bool):
                state = "ON " if result.desired else "off"
            else:
                state = f"{result.desired:3d}%"
            log.debug("%-14s %6s -> %s  (%s)", result.name, value, state, result.reason)

        await self._handle_alarms(now, alarms)
        await self._handle_outlet_availability(now)

        self._cycles += 1
        # Roughly once a day at a 10s interval.
        if self._cycles % 8640 == 0:
            await self.storage.prune()

    async def _handle_alarms(self, now: datetime, alarms: list[str]) -> None:
        for alarm in alarms:
            key = alarm.split(":", 1)[0]
            log.warning("ALARM %s", alarm)
            await self.storage.log_event(now, "ALARM", alarm)
            await self.notifier.send(key, alarm)

    async def _handle_outlet_availability(self, now: datetime) -> None:
        """Each outlet is now an independent device, so track them separately:
        one dimmer dropping off Wi-Fi shouldn't be masked by, or mistaken
        for, a fault in an unrelated switch."""
        currently_unavailable = set(self.outlets.unavailable_roles)

        newly_down = currently_unavailable - self._unavailable_roles
        for role in newly_down:
            host = self.outlets.outlets[role].cfg.host
            message = (
                f"Lost contact with outlet '{role}' at {host}. "
                "It is frozen in its last state until it comes back."
            )
            log.error(message)
            await self.storage.log_event(now, "ALARM", message)
            await self.notifier.send(f"outlet-offline-{role}", message, priority="urgent")

        newly_up = self._unavailable_roles - currently_unavailable
        for role in newly_up:
            log.info("Outlet %s reachable again", role)
            await self.storage.log_event(now, "INFO", f"outlet '{role}' reachable again")
            self.notifier.clear(f"outlet-offline-{role}")
            await self.notifier.send(
                f"outlet-online-{role}", f"Outlet '{role}' is back online.", priority="default"
            )

        self._unavailable_roles = currently_unavailable

    async def shutdown(self) -> None:
        log.info("Shutting down (%s)", self.cfg.shutdown_action)
        if self.cfg.shutdown_action == "safe":
            await self.outlets.all_fail_open_off()
        await self.storage.log_event(self._now(), "INFO", "controller stopped")
        await self.outlets.close()
        self.storage.close()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, app: Application) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, app.stop_event.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass


async def _amain(config_path: str) -> int:
    cfg = load_config(config_path)
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    app = Application(cfg)
    _install_signal_handlers(asyncio.get_running_loop(), app)
    await app.run()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Reptile enclosure controller")
    parser.add_argument("-c", "--config", default="config.yaml", help="path to config.yaml")
    args = parser.parse_args()
    try:
        return asyncio.run(_amain(args.config))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
