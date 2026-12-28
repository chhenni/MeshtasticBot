"""
Radio link supervision: detects a lost or silent Meshtastic connection.

A stalled radio can keep answering the library's heartbeats while forwarding no
packets at all, so the watchdog counts received packets, not serial traffic.
"""

import threading
import time

import structlog

log = structlog.get_logger()

DEFAULT_SILENCE_TIMEOUT_SECONDS = 900


class InterfaceProxy:
    """Forwards attribute access to the current interface.

    Lets long-lived background threads keep working after a reconnect.
    """

    def __init__(self, interface):
        self.current = interface

    def __getattr__(self, name):
        return getattr(self.current, name)


class PacketWatchdog:
    """Tracks the time since the last packet. A timeout of 0 disables it."""

    def __init__(self, timeout_seconds: float, clock=time.monotonic):
        self.timeout_seconds = timeout_seconds
        self._clock = clock
        self._last = clock()

    def reset(self) -> None:
        self._last = self._clock()

    def on_packet(self, packet, interface=None) -> None:
        """pypubsub listener for `meshtastic.receive` (all packet types)."""
        self.reset()

    def silent_for(self) -> float:
        return self._clock() - self._last

    def expired(self) -> bool:
        return self.timeout_seconds > 0 and self.silent_for() >= self.timeout_seconds


def is_connected(interface) -> bool:
    """Return the real link state; meshtastic's `isConnected` is a threading.Event."""
    return interface.isConnected.is_set()


def close_with_timeout(interface, timeout: float = 10.0) -> None:
    """Close *interface*, giving up after *timeout* seconds if the port hangs."""
    def _close():
        try:
            interface.close()
        except Exception as exc:
            log.warning("interface_close_failed", error=str(exc))

    t = threading.Thread(target=_close, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        log.warning("interface_close_timeout", timeout_s=timeout)
