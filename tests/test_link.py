"""Tests for radio link supervision: link state, silence watchdog and reconnect."""

import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from pubsub import pub

from db import init_db
from link import InterfaceProxy, PacketWatchdog, close_with_timeout, is_connected
from main import connect, supervise_link, validate_config
from web import create_app


class FakeInterface:
    def __init__(self, connected=True):
        self.isConnected = threading.Event()
        if connected:
            self.isConnected.set()
        self.close = MagicMock()
        self.nodes = {}


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def run_supervisor(live, watchdog, new_interface, state=None, polls=3):
    """Run supervise_link for a fixed number of polls; return (state, connect mock)."""
    state = {} if state is None else state
    event = MagicMock()
    event.wait.side_effect = [False] * polls + [True]
    with patch("main.connect_with_retry", return_value=new_interface) as mock_connect:
        supervise_link({}, live, state, watchdog, event)
    return state, mock_connect


class TestIsConnected:
    def test_reads_event_state(self):
        assert is_connected(FakeInterface(True)) is True
        assert is_connected(FakeInterface(False)) is False


class TestPacketWatchdog:
    def test_expires_after_timeout_and_packet_resets_it(self):
        clock = FakeClock()
        dog = PacketWatchdog(900, clock=clock)
        clock.now = 899
        assert not dog.expired()
        clock.now = 900
        assert dog.expired()
        dog.on_packet({})
        assert not dog.expired()

    def test_zero_disables(self):
        clock = FakeClock()
        dog = PacketWatchdog(0, clock=clock)
        clock.now = 1e9
        assert not dog.expired()

    @pytest.mark.parametrize("topic", ["text", "position", "data.PRIVATE_APP"])
    def test_real_pubsub_delivers_all_packet_types(self, topic):
        clock = FakeClock()
        dog = PacketWatchdog(10, clock=clock)
        received = []

        def text_handler(packet, interface=None):
            received.append(packet)

        pub.subscribe(text_handler, "meshtastic.receive.text")
        pub.subscribe(dog.on_packet, "meshtastic.receive")
        try:
            clock.now = 10
            assert dog.expired()
            pub.sendMessage(f"meshtastic.receive.{topic}", packet={"id": 1}, interface=None)
            assert not dog.expired()
            assert len(received) == (1 if topic == "text" else 0)
        finally:
            pub.unsubscribe(text_handler, "meshtastic.receive.text")
            pub.unsubscribe(dog.on_packet, "meshtastic.receive")


class TestSuperviseLink:
    def test_healthy_link_is_left_alone(self):
        iface = FakeInterface()
        state, mock_connect = run_supervisor(InterfaceProxy(iface), PacketWatchdog(900), FakeInterface())
        mock_connect.assert_not_called()
        iface.close.assert_not_called()
        assert state["connected"] is True

    def test_lost_link_reconnects_once(self):
        old, new = FakeInterface(False), FakeInterface()
        live = InterfaceProxy(old)
        state, mock_connect = run_supervisor(live, PacketWatchdog(900), new)
        assert mock_connect.call_count == 1
        old.close.assert_called_once()
        assert live.current is new
        assert state["interface"] is new
        assert state["connected"] is True

    def test_silent_link_reconnects_once_and_resets_watchdog(self):
        clock = FakeClock()
        dog = PacketWatchdog(900, clock=clock)
        clock.now = 1000
        old, new = FakeInterface(), FakeInterface()
        live = InterfaceProxy(old)
        _, mock_connect = run_supervisor(live, dog, new)
        assert mock_connect.call_count == 1
        old.close.assert_called_once()
        assert live.current is new

    def test_health_reports_disconnected_while_reconnecting(self):
        state = {"start_time": datetime.now(timezone.utc), "connected": True}
        client = create_app(init_db(":memory:"), state).test_client()
        seen = []

        def reconnect(cfg):
            seen.append(client.get("/health").get_json()["connected"])
            return FakeInterface()

        event = MagicMock()
        event.wait.side_effect = [False, True]
        with patch("main.connect_with_retry", side_effect=reconnect):
            supervise_link({}, InterfaceProxy(FakeInterface(False)), state, PacketWatchdog(900), event)
        assert seen == [False]
        assert client.get("/health").get_json()["connected"] is True


class TestInterfaces:
    def test_proxy_follows_replacement(self):
        live = InterfaceProxy(FakeInterface())
        new = FakeInterface()
        new.nodes = {"!new": {}}
        live.current = new
        assert live.nodes == {"!new": {}}

    def test_close_gives_up_on_hang(self):
        release = threading.Event()
        iface = MagicMock()
        iface.close.side_effect = release.wait
        try:
            close_with_timeout(iface, timeout=0.05)
        finally:
            release.set()

    def test_close_swallows_errors(self):
        iface = MagicMock()
        iface.close.side_effect = OSError("gone")
        close_with_timeout(iface)

    def test_failed_serial_connect_releases_port(self):
        iface = MagicMock()
        iface.connect.side_effect = RuntimeError("timed out")
        with patch("main.meshtastic.serial_interface.SerialInterface", return_value=iface):
            with pytest.raises(RuntimeError):
                connect({"connection": {"type": "serial", "port": "/dev/x"}})
        iface.close.assert_called_once()


def test_negative_silence_timeout_rejected():
    with pytest.raises(ValueError, match="silence_timeout_seconds"):
        validate_config({"connection": {"silence_timeout_seconds": -1}, "weather": {"enabled": False}})
