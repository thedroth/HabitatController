"""Throttled push alerts via ntfy.

An alarm firing once is information. The same alarm re-firing every ten
seconds is noise that buries the one message you actually needed to see, so
every alert carries a *key* (``outlet-offline-heat``, ``warm_side_heat``) and
each key is rate-limited independently to ``min_interval_s``.

Delivery is best-effort by design. A failed push must never take down a
control cycle -- the Pi's job is to keep regulating the enclosure whether or
not your phone hears about it -- so every network error here is logged and
swallowed rather than raised.
"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

from .config import NotifyConfig

log = logging.getLogger(__name__)

# The only values ntfy accepts in the Priority header.
_PRIORITIES = frozenset({"min", "low", "default", "high", "urgent"})


class Notifier:
    """Sends per-key throttled alerts to an ntfy topic."""

    def __init__(self, cfg: NotifyConfig) -> None:
        self.cfg = cfg
        self._last_sent: dict[str, float] = {}
        if cfg.enabled and not cfg.ntfy_url:
            log.warning("notify.enabled is true but ntfy_url is empty; alerts are disabled")

    @property
    def active(self) -> bool:
        return self.cfg.enabled and bool(self.cfg.ntfy_url)

    def clear(self, key: str) -> None:
        """Forget a key's throttle so its next send goes out immediately.

        Called when a condition resolves, so the "it's back" message isn't
        swallowed by the throttle that the outage itself installed.
        """
        self._last_sent.pop(key, None)

    def _throttled(self, key: str) -> bool:
        last = self._last_sent.get(key)
        return last is not None and (time.monotonic() - last) < self.cfg.min_interval_s

    async def send(self, key: str, message: str, priority: str = "high") -> bool:
        """Push one alert. Returns True only if ntfy accepted it."""
        if not self.active or self._throttled(key):
            return False

        if priority not in _PRIORITIES:
            log.warning("Unknown ntfy priority %r for %r; using 'high'", priority, key)
            priority = "high"

        # Claim the throttle slot *before* the request, not after. A URL that
        # is timing out costs `timeout` seconds per attempt, and without this
        # every subsequent cycle would queue up another one.
        self._last_sent[key] = time.monotonic()

        headers = {"Title": f"Vivarium: {key}", "Priority": priority, "Tags": "lizard"}
        try:
            timeout = aiohttp.ClientTimeout(total=self.cfg.timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.cfg.ntfy_url, data=message.encode("utf-8"), headers=headers
                ) as resp:
                    if resp.status >= 400:
                        log.error("ntfy rejected alert %r: HTTP %d", key, resp.status)
                        return False
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            # Some of these (ConnectionRefusedError, TimeoutError) stringify to
            # "", so name the class too rather than logging a bare colon.
            log.error("Could not send alert %r: %s: %s", key, type(exc).__name__, exc)
            return False

        log.info("Alert sent: %s", key)
        return True
