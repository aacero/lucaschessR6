"""Qt6-native hardware transports for Chessnut e-boards.

- EvoWebSocketTransport: PySide6.QtWebSockets (zero external deps)
- ChessnutBleTransport: PySide6.QtBluetooth (zero external deps)
- ChessnutUsbHidTransport: Native Linux /dev/hidraw* (zero external deps) with
  optional `hid` (hidapi) fallback for Windows/macOS.
"""

from __future__ import annotations

import os
import sys
import time
from collections import deque
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from PySide6 import QtCore
from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QAbstractSocket
from PySide6.QtWebSockets import QWebSocket

from Code.Board.NativeEboard.protocol import (
    CHESSNUT_FEN_CHAR_UUID,
    CHESSNUT_FEN_SERVICE_UUID,
    CHESSNUT_OP_NOTIFY_CHAR_UUID,
    CHESSNUT_OP_SERVICE_UUID,
    CHESSNUT_OP_WRITE_CHAR_UUID,
    CHESSNUT_USB_VENDOR_ID,
    CMD_BATTERY_QUERY,
    CMD_REALTIME_MODE,
    build_evo_led_commands,
    build_evo_led_target_map,
    decode_chessnut_placement,
    encode_chessnut_leds,
    extract_chessnut_board_slice,
    format_hidraw_output_packet,
    is_loopback_host,
    normalize_evo_ws_url,
    parse_chessnut_battery,
    parse_evo_placement,
    parse_hid_output_report_lengths,
    parse_hid_report_ids,
)


class BaseEboardTransport(QObject):
    placement_received = Signal(str)
    status_changed = Signal(dict)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._flipped = False
        self._last_status: dict = {"state": "disconnected"}

    def is_connected(self) -> bool:
        return self._last_status.get("state") == "connected"

    def last_status(self) -> dict:
        return dict(self._last_status)

    def _emit_status(self, **kwargs) -> None:
        self._last_status = dict(kwargs)
        self.status_changed.emit(self._last_status)

    def set_flipped(self, flipped: bool) -> None:
        self._flipped = bool(flipped)

    def set_leds(self, squares: Iterable[str], tone: str = "mismatch") -> None:
        raise NotImplementedError

    def clear_leds(self) -> None:
        self.set_leds([], tone="guide")

    def disconnect_board(self) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 1. Chessnut Evo WebSocket Transport (PySide6.QtWebSockets)
# ---------------------------------------------------------------------------


class EvoWebSocketTransport(BaseEboardTransport):
    CONNECT_TIMEOUT_MS = 5000
    MIN_WRITE_INTERVAL_MS = 25
    HEARTBEAT_INTERVAL_MS = 10_000
    HEARTBEAT_TIMEOUT_MS = 4_000

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._ws: QWebSocket | None = None
        self._ws_url: str = ""
        self._last_raw_placement: str | None = None
        self._active_led_colors: dict[int, str] = {}
        self._write_queue: deque[tuple[str, int | None]] = deque()
        self._led_batch_seq: int = 0
        self._last_write_at: float = 0.0
        self._last_message_at: float = 0.0
        self._heartbeat_in_flight: bool = False
        self._closing_intentionally: bool = False

        self._connect_timer = QTimer(self)
        self._connect_timer.setSingleShot(True)
        self._connect_timer.timeout.connect(self._on_connect_timeout)

        self._write_timer = QTimer(self)
        self._write_timer.setSingleShot(True)
        self._write_timer.timeout.connect(self._flush_write_queue)

        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.timeout.connect(self._on_heartbeat_tick)

        self._heartbeat_timeout_timer = QTimer(self)
        self._heartbeat_timeout_timer.setSingleShot(True)
        self._heartbeat_timeout_timer.timeout.connect(self._on_heartbeat_timeout)

    def connect_board(self, address: str) -> None:
        resolved = normalize_evo_ws_url(address)
        self.disconnect_board(emit_status=False)

        self._ws_url = resolved
        self._closing_intentionally = False
        self._last_raw_placement = None
        self._active_led_colors.clear()
        self._write_queue.clear()
        self._heartbeat_in_flight = False

        ws = QWebSocket()
        ws.setParent(self)
        ws.connected.connect(self._on_ws_connected)
        ws.disconnected.connect(self._on_ws_disconnected)
        ws.textMessageReceived.connect(self._on_ws_message)
        ws.errorOccurred.connect(self._on_ws_error)
        self._ws = ws

        self._emit_status(state="connecting", transport="ws", device_name=resolved)
        self._connect_timer.start(self.CONNECT_TIMEOUT_MS)
        ws.open(QUrl(resolved))

    def disconnect_board(self, emit_status: bool = True) -> None:
        self._closing_intentionally = True
        self._stop_timers()
        self._write_queue.clear()
        self._active_led_colors.clear()
        self._last_raw_placement = None
        self._led_batch_seq += 1

        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.connected.disconnect()
                ws.disconnected.disconnect()
                ws.textMessageReceived.disconnect()
                ws.errorOccurred.disconnect()
            except Exception:
                pass
            if ws.state() == QAbstractSocket.SocketState.ConnectedState:
                try:
                    ws.sendTextMessage("led off")
                except Exception:
                    pass
            ws.close()
            ws.deleteLater()

        if emit_status:
            self._emit_status(state="disconnected", transport="ws")

    def set_flipped(self, flipped: bool) -> None:
        super().set_flipped(flipped)
        if self._last_raw_placement:
            placement = parse_evo_placement(self._last_raw_placement, self._flipped)
            if placement:
                self.placement_received.emit(placement)

    def set_leds(self, squares: Iterable[str], tone: str = "mismatch") -> None:
        if not self._is_ws_open():
            return
        target = build_evo_led_target_map(squares, self._flipped, tone)
        self._led_batch_seq += 1
        seq = self._led_batch_seq

        # Drop any queued LED commands from superseded batches
        self._write_queue = deque(
            item for item in self._write_queue if item[1] is None or item[1] == seq
        )
        cmds = build_evo_led_commands(self._active_led_colors, target)
        for cmd in cmds:
            self._write_queue.append((cmd, seq))
        self._schedule_flush()

    def _is_ws_open(self) -> bool:
        return (
            self._ws is not None
            and self._ws.state() == QAbstractSocket.SocketState.ConnectedState
        )

    def _enqueue_command(self, cmd: str) -> None:
        self._write_queue.append((cmd, None))
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if not self._is_ws_open() or not self._write_queue or self._write_timer.isActive():
            return
        elapsed_ms = (time.monotonic() - self._last_write_at) * 1000.0
        remaining_ms = self.MIN_WRITE_INTERVAL_MS - elapsed_ms
        if remaining_ms > 0:
            self._write_timer.start(max(1, int(remaining_ms) + 1))
        else:
            self._flush_write_queue()

    def _flush_write_queue(self) -> None:
        if not self._is_ws_open() or not self._write_queue:
            return
        # Enforce minimum inter-write spacing even across separate batches
        elapsed_ms = (time.monotonic() - self._last_write_at) * 1000.0
        if self._last_write_at > 0 and elapsed_ms < self.MIN_WRITE_INTERVAL_MS:
            self._write_timer.start(max(1, int(self.MIN_WRITE_INTERVAL_MS - elapsed_ms) + 1))
            return

        cmd, seq = self._write_queue.popleft()
        if seq is not None and seq != self._led_batch_seq:
            self._flush_write_queue()
            return
        assert self._ws is not None
        self._ws.sendTextMessage(cmd)
        self._last_write_at = time.monotonic()

        if cmd == "led off":
            self._active_led_colors.clear()
        elif cmd.startswith("led "):
            parts = cmd.split()
            if len(parts) >= 3 and parts[1].isdigit():
                idx = int(parts[1])
                if parts[2] == "true" and len(parts) >= 6:
                    self._active_led_colors[idx] = " ".join(parts[3:6])
                elif parts[2] == "false":
                    self._active_led_colors.pop(idx, None)
        elif cmd == "fen" and self._heartbeat_in_flight:
            self._heartbeat_timeout_timer.start(self.HEARTBEAT_TIMEOUT_MS)

        if self._write_queue:
            self._write_timer.start(self.MIN_WRITE_INTERVAL_MS)

    def _on_connect_timeout(self) -> None:
        if self._ws is not None and not self._is_ws_open():
            url = self._ws_url
            self.disconnect_board(emit_status=False)
            self._emit_status(
                state="error",
                transport="ws",
                error=f"Timed out connecting to Chessnut Evo at {url}. Ensure Chessnut Socket is open on the Evo.",
            )

    def _on_ws_connected(self) -> None:
        self._connect_timer.stop()
        self._last_message_at = time.monotonic()
        parsed = urlparse(self._ws_url)
        host = parsed.hostname or self._ws_url
        label = "Chessnut Evo (local)" if is_loopback_host(host) else f"Chessnut Evo ({host})"
        self._enqueue_command("led off")
        self._emit_status(state="connected", transport="ws", device_name=label)
        self._heartbeat_timer.start(self.HEARTBEAT_INTERVAL_MS)
        self._enqueue_command("fen")

    def _on_ws_message(self, message: str) -> None:
        self._last_message_at = time.monotonic()
        self._heartbeat_in_flight = False
        self._heartbeat_timeout_timer.stop()

        canonical = parse_evo_placement(message, flipped=False)
        if not canonical or canonical == self._last_raw_placement:
            return
        self._last_raw_placement = canonical
        placement = parse_evo_placement(canonical, flipped=self._flipped) if self._flipped else canonical
        if placement:
            self.placement_received.emit(placement)

    def _on_ws_error(self, _error) -> None:
        if self._closing_intentionally:
            return
        err_text = self._ws.errorString() if self._ws else "WebSocket error"
        self._connect_timer.stop()
        self._emit_status(
            state="error",
            transport="ws",
            error=f"Chessnut Evo error: {err_text}",
        )

    def _on_ws_disconnected(self) -> None:
        self._stop_timers()
        self._active_led_colors.clear()
        self._last_raw_placement = None
        if self._closing_intentionally:
            return
        self._emit_status(
            state="disconnected",
            transport="ws",
            error="Chessnut Evo socket disconnected",
        )

    def _on_heartbeat_tick(self) -> None:
        if not self._is_ws_open():
            self._heartbeat_timer.stop()
            return
        idle_ms = (time.monotonic() - self._last_message_at) * 1000.0
        if idle_ms < self.HEARTBEAT_INTERVAL_MS - 1500:
            return
        if self._heartbeat_in_flight or self._heartbeat_timeout_timer.isActive():
            return
        self._heartbeat_in_flight = True
        self._enqueue_command("fen")

    def _on_heartbeat_timeout(self) -> None:
        if not self._is_ws_open():
            return
        self.disconnect_board(emit_status=False)
        self._emit_status(
            state="disconnected",
            transport="ws",
            error="Chessnut Evo stopped responding (asleep or network lost)",
        )

    def _stop_timers(self) -> None:
        self._connect_timer.stop()
        self._write_timer.stop()
        self._heartbeat_timer.stop()
        self._heartbeat_timeout_timer.stop()
        self._heartbeat_in_flight = False


# ---------------------------------------------------------------------------
# 2. Chessnut USB HID Transport (Linux native hidraw + optional hidapi fallback)
# ---------------------------------------------------------------------------


def discover_linux_chessnut_hidraw() -> list[tuple[str, str, set[int], dict[int, int]]]:
    """Return [(dev_path, product_name, report_ids, output_lengths), ...] for connected Chessnut USB HID boards."""
    results: list[tuple[str, str, set[int], dict[int, int]]] = []
    hidraw_root = Path("/sys/class/hidraw")
    if not hidraw_root.is_dir():
        return results

    target_vid = f"{CHESSNUT_USB_VENDOR_ID:08X}"
    for entry in sorted(hidraw_root.iterdir()):
        uevent_path = entry / "device" / "uevent"
        if not uevent_path.is_file():
            continue
        try:
            text = uevent_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        hid_id = ""
        hid_name = "Chessnut USB"
        for line in text.splitlines():
            if line.startswith("HID_ID="):
                hid_id = line.split("=", 1)[1].strip().upper()
            elif line.startswith("HID_NAME="):
                hid_name = line.split("=", 1)[1].strip() or hid_name
        # HID_ID format: BUS:VID:PID (e.g. 0003:00002D80:00000001)
        parts = hid_id.split(":")
        if len(parts) < 2 or parts[1] != target_vid:
            continue

        report_ids: set[int] = set()
        output_lengths: dict[int, int] = {}
        rdesc_path = entry / "device" / "report_descriptor"
        try:
            raw_desc = rdesc_path.read_bytes()
            report_ids = parse_hid_report_ids(raw_desc)
            output_lengths = parse_hid_output_report_lengths(raw_desc)
        except OSError:
            pass
        results.append((f"/dev/{entry.name}", hid_name, report_ids, output_lengths))

    # Prefer the vendor HID interface with declared output reports / Chessnut report IDs
    results.sort(
        key=lambda item: (
            0 if (item[3] and (0x21 in item[2] or 0x0A in item[2] or 0x01 in item[2])) else
            1 if item[3] else
            2 if (0x21 in item[2] or 0x0A in item[2] or 0x01 in item[2]) else 3,
            item[0],
        )
    )
    return results


class ChessnutUsbHidTransport(BaseEboardTransport):
    BATTERY_POLL_MS = 60_000

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._fd: int | None = None
        self._hid_dev = None  # optional hidapi device handle
        self._hid_poll_timer = QTimer(self)
        self._hid_poll_timer.timeout.connect(self._poll_usb)
        self._battery_timer = QTimer(self)
        self._battery_timer.timeout.connect(self._query_battery)
        self._report_ids: set[int] = set()
        self._output_lengths: dict[int, int] = {}
        self._last_board_bytes: bytes | None = None
        self._last_led_pkt: bytes | None = None
        self._pending_led_pkt: bytes | None = None
        self._led_timer = QTimer(self)
        self._led_timer.setSingleShot(True)
        self._led_timer.timeout.connect(self._flush_pending_led)
        self._device_name: str = "Chessnut USB"

    def connect_board(self) -> None:
        self.disconnect_board(emit_status=False)
        self._emit_status(state="connecting", transport="usb")

        if sys.platform.startswith("linux"):
            if self._connect_linux_hidraw():
                return
        self._connect_hidapi()

    def _connect_linux_hidraw(self) -> bool:
        candidates = discover_linux_chessnut_hidraw()
        if not candidates:
            # Let hidapi try if installed, otherwise report cleanly
            return False

        last_err: str | None = None
        for dev_path, name, report_ids, output_lengths in candidates:
            try:
                fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
            except PermissionError:
                last_err = (
                    f"Permission denied opening {dev_path}. Add a udev rule:\n"
                    f'SUBSYSTEM=="hidraw", ATTRS{{idVendor}}=="2d80", MODE="0666"'
                )
                continue
            except OSError as exc:
                last_err = str(exc)
                continue

            self._fd = fd
            self._report_ids = report_ids
            self._output_lengths = output_lengths
            self._device_name = name
            self._last_board_bytes = None

            self._emit_status(state="connected", transport="usb", device_name=name)
            self._write_raw(CMD_REALTIME_MODE)
            self._write_raw(CMD_BATTERY_QUERY)
            self._hid_poll_timer.start(20)
            self._battery_timer.start(self.BATTERY_POLL_MS)
            return True

        self._emit_status(
            state="error",
            transport="usb",
            error=last_err or "Could not open Chessnut USB HID device.",
        )
        return True

    def _connect_hidapi(self) -> None:
        try:
            import hid  # type: ignore[import-not-found]
        except Exception:
            self._emit_status(
                state="error",
                transport="usb",
                error=(
                    "No Chessnut USB HID board found. Plug in your board via USB "
                    "(on Windows/macOS install 'hidapi', or switch transport to Bluetooth LE)."
                ),
            )
            return

        devices = hid.enumerate(CHESSNUT_USB_VENDOR_ID)
        if not devices:
            self._emit_status(
                state="error",
                transport="usb",
                error="No Chessnut USB board detected (VID 0x2D80).",
            )
            return

        # Prefer vendor usage page (>= 0xFF00) if multiple HID interfaces exist
        devices.sort(key=lambda d: (0 if d.get("usage_page", 0) >= 0xFF00 else 1, d.get("interface_number", 0)))
        chosen = devices[0]
        try:
            dev = hid.device()
            dev.open_path(chosen["path"])
            dev.set_nonblocking(1)
        except Exception as exc:
            self._emit_status(state="error", transport="usb", error=f"Failed to open Chessnut USB: {exc}")
            return

        self._hid_dev = dev
        self._report_ids = {0x21, 0x29, 0x0A, 0x01, 0x2A}
        self._device_name = chosen.get("product_string") or "Chessnut USB"
        self._last_board_bytes = None
        self._emit_status(state="connected", transport="usb", device_name=self._device_name)
        self._write_raw(CMD_REALTIME_MODE)
        self._write_raw(CMD_BATTERY_QUERY)
        self._hid_poll_timer.start(25)
        self._battery_timer.start(self.BATTERY_POLL_MS)

    def disconnect_board(self, emit_status: bool = True) -> None:
        self._battery_timer.stop()
        self._hid_poll_timer.stop()
        self._led_timer.stop()
        self._pending_led_pkt = None
        if self.is_connected():
            try:
                self._write_raw(encode_chessnut_leds([], False))
            except Exception:
                pass
        self._last_led_pkt = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._hid_dev is not None:
            try:
                self._hid_dev.close()
            except Exception:
                pass
            self._hid_dev = None
        self._last_board_bytes = None
        if emit_status:
            self._emit_status(state="disconnected", transport="usb")

    def set_flipped(self, flipped: bool) -> None:
        super().set_flipped(flipped)
        if self._last_board_bytes is not None:
            placement = decode_chessnut_placement(self._last_board_bytes, self._flipped)
            if placement:
                self.placement_received.emit(placement)

    def set_leds(self, squares: Iterable[str], tone: str = "mismatch") -> None:
        if not self.is_connected():
            return
        pkt = encode_chessnut_leds(squares, self._flipped)
        if pkt == self._last_led_pkt and self._pending_led_pkt is None:
            return
        self._pending_led_pkt = pkt
        if not self._led_timer.isActive():
            self._led_timer.start(10)

    def _flush_pending_led(self) -> None:
        pkt = self._pending_led_pkt
        self._pending_led_pkt = None
        if pkt is None or not self.is_connected() or pkt == self._last_led_pkt:
            return
        self._last_led_pkt = pkt
        self._write_raw(pkt)

    def _query_battery(self) -> None:
        if self.is_connected():
            self._write_raw(CMD_BATTERY_QUERY)

    def _write_raw(self, cmd: bytes) -> None:
        pkt = format_hidraw_output_packet(cmd, self._report_ids, self._output_lengths)
        if self._fd is not None:
            try:
                os.write(self._fd, pkt)
            except OSError as exc:
                self.disconnect_board(emit_status=False)
                self._emit_status(state="disconnected", transport="usb", error=f"USB write failed: {exc}")
        elif self._hid_dev is not None:
            try:
                self._hid_dev.write(list(pkt))
            except Exception as exc:
                self.disconnect_board(emit_status=False)
                self._emit_status(state="disconnected", transport="usb", error=f"USB write failed: {exc}")

    def _poll_usb(self) -> None:
        if self._fd is not None:
            self._on_hidraw_readable()
        elif self._hid_dev is not None:
            self._poll_hidapi()

    def _on_hidraw_readable(self) -> None:
        if self._fd is None:
            return
        # Drain queued HID reports at 50 Hz without letting 500 Hz USB interrupts
        # wake the Qt event loop continuously; emit only the latest board state.
        latest_slice: bytes | None = None
        latest_battery: tuple[int, bool] | None = None
        try:
            for _ in range(128):
                data = os.read(self._fd, 128)
                if not data:
                    break
                bat = parse_chessnut_battery(data)
                if bat is not None:
                    latest_battery = bat
                    continue
                board_slice = extract_chessnut_board_slice(data)
                if board_slice is not None:
                    latest_slice = board_slice
        except BlockingIOError:
            pass
        except OSError:
            self.disconnect_board(emit_status=False)
            self._emit_status(state="disconnected", transport="usb", error="Chessnut USB disconnected")
            return

        if latest_battery is not None:
            pct, charging = latest_battery
            st = dict(self._last_status)
            st["battery_pct"] = pct
            st["charging"] = charging
            self._emit_status(**st)

        if latest_slice is not None and latest_slice != self._last_board_bytes:
            self._last_board_bytes = latest_slice
            placement = decode_chessnut_placement(latest_slice, self._flipped)
            if placement:
                self.placement_received.emit(placement)

    def _poll_hidapi(self) -> None:
        if self._hid_dev is None:
            return
        latest_slice: bytes | None = None
        latest_battery: tuple[int, bool] | None = None
        try:
            for _ in range(64):
                data = self._hid_dev.read(64)
                if not data:
                    break
                raw = bytes(data)
                bat = parse_chessnut_battery(raw)
                if bat is not None:
                    latest_battery = bat
                    continue
                board_slice = extract_chessnut_board_slice(raw)
                if board_slice is not None:
                    latest_slice = board_slice
        except Exception:
            self.disconnect_board(emit_status=False)
            self._emit_status(state="disconnected", transport="usb", error="Chessnut USB disconnected")
            return

        if latest_battery is not None:
            pct, charging = latest_battery
            st = dict(self._last_status)
            st["battery_pct"] = pct
            st["charging"] = charging
            self._emit_status(**st)

        if latest_slice is not None and latest_slice != self._last_board_bytes:
            self._last_board_bytes = latest_slice
            placement = decode_chessnut_placement(latest_slice, self._flipped)
            if placement:
                self.placement_received.emit(placement)


# ---------------------------------------------------------------------------
# 3. Chessnut Bluetooth LE Transport (PySide6.QtBluetooth)
# ---------------------------------------------------------------------------


def _bt_uuid(uuid_str: str):
    from PySide6.QtBluetooth import QBluetoothUuid

    return QBluetoothUuid(QtCore.QUuid(uuid_str))


class ChessnutBleTransport(BaseEboardTransport):
    SCAN_TIMEOUT_MS = 10_000
    BATTERY_POLL_MS = 60_000
    MIN_WRITE_INTERVAL_MS = 40

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._discovery = None
        self._controller = None
        self._fen_service = None
        self._op_service = None
        self._write_char = None
        self._device_name = "Chessnut BLE"
        self._last_board_bytes: bytes | None = None
        self._ready_services: set[str] = set()
        self._write_queue: deque[bytes] = deque()
        self._write_timer = QTimer(self)
        self._write_timer.setSingleShot(True)
        self._write_timer.timeout.connect(self._flush_ble_writes)
        self._battery_timer = QTimer(self)
        self._battery_timer.timeout.connect(self._query_battery)

    def connect_board(self) -> None:
        self.disconnect_board(emit_status=False)
        try:
            from PySide6.QtBluetooth import QBluetoothDeviceDiscoveryAgent
        except Exception as exc:
            self._emit_status(state="error", transport="ble", error=f"QtBluetooth unavailable: {exc}")
            return

        self._emit_status(state="connecting", transport="ble", device_name="Scanning BLE...")
        agent = QBluetoothDeviceDiscoveryAgent(self)
        agent.setLowEnergyDiscoveryTimeout(self.SCAN_TIMEOUT_MS)
        agent.deviceDiscovered.connect(self._on_device_discovered)
        agent.finished.connect(self._on_scan_finished)
        agent.errorOccurred.connect(self._on_scan_error)
        self._discovery = agent
        self._fen_uuid = _bt_uuid(CHESSNUT_FEN_SERVICE_UUID)
        agent.start(QBluetoothDeviceDiscoveryAgent.DiscoveryMethod.LowEnergyMethod)

    def _on_device_discovered(self, device_info) -> None:
        name = (device_info.name() or "").strip()
        service_uuids = device_info.serviceUuids()
        is_chessnut = (
            "chessnut" in name.lower()
            or any(u == self._fen_uuid for u in service_uuids)
        )
        if not is_chessnut:
            return
        if self._discovery is not None:
            self._discovery.stop()
        self._device_name = name or "Chessnut BLE"
        self._connect_controller(device_info)

    def _on_scan_finished(self) -> None:
        if self._controller is None and self._last_status.get("state") == "connecting":
            self._emit_status(
                state="error",
                transport="ble",
                error="No Chessnut Bluetooth LE board found. Ensure the board is powered on and Bluetooth is enabled.",
            )

    def _on_scan_error(self, _err) -> None:
        msg = self._discovery.errorString() if self._discovery else "BLE scan error"
        self._emit_status(state="error", transport="ble", error=f"Bluetooth scan failed: {msg}")

    def _connect_controller(self, device_info) -> None:
        from PySide6.QtBluetooth import QLowEnergyController

        ctrl = QLowEnergyController.createCentral(device_info, self)
        ctrl.connected.connect(ctrl.discoverServices)
        ctrl.discoveryFinished.connect(self._on_services_discovered)
        ctrl.disconnected.connect(self._on_ble_disconnected)
        ctrl.errorOccurred.connect(self._on_ble_error)
        self._controller = ctrl
        self._ready_services.clear()
        ctrl.connectToDevice()

    def _on_services_discovered(self) -> None:
        if self._controller is None:
            return
        fen_uuid = _bt_uuid(CHESSNUT_FEN_SERVICE_UUID)
        op_uuid = _bt_uuid(CHESSNUT_OP_SERVICE_UUID)

        self._fen_service = self._controller.createServiceObject(fen_uuid, self)
        self._op_service = self._controller.createServiceObject(op_uuid, self)
        if self._fen_service is None or self._op_service is None:
            self.disconnect_board(emit_status=False)
            self._emit_status(
                state="error",
                transport="ble",
                error="Chessnut GATT services not found on BLE device.",
            )
            return

        self._fen_service.stateChanged.connect(self._on_fen_service_state)
        self._fen_service.characteristicChanged.connect(self._on_char_changed)
        self._op_service.stateChanged.connect(self._on_op_service_state)
        self._op_service.characteristicChanged.connect(self._on_char_changed)

        self._fen_service.discoverDetails()
        self._op_service.discoverDetails()

    def _enable_cccd(self, service, char) -> None:
        from PySide6.QtBluetooth import QBluetoothUuid

        cccd_uuid = QBluetoothUuid(QBluetoothUuid.DescriptorType.ClientCharacteristicConfiguration)
        cccd = char.descriptor(cccd_uuid)
        if cccd.isValid():
            service.writeDescriptor(cccd, QtCore.QByteArray(b"\x01\x00"))

    def _on_fen_service_state(self, state) -> None:
        from PySide6.QtBluetooth import QLowEnergyService

        if state != QLowEnergyService.ServiceState.RemoteServiceDiscovered or self._fen_service is None:
            return
        fen_char = self._fen_service.characteristic(_bt_uuid(CHESSNUT_FEN_CHAR_UUID))
        if fen_char.isValid():
            self._enable_cccd(self._fen_service, fen_char)
        self._ready_services.add("fen")
        self._check_ble_ready()

    def _on_op_service_state(self, state) -> None:
        from PySide6.QtBluetooth import QLowEnergyService

        if state != QLowEnergyService.ServiceState.RemoteServiceDiscovered or self._op_service is None:
            return
        self._write_char = self._op_service.characteristic(_bt_uuid(CHESSNUT_OP_WRITE_CHAR_UUID))
        notify_char = self._op_service.characteristic(_bt_uuid(CHESSNUT_OP_NOTIFY_CHAR_UUID))
        if notify_char.isValid():
            self._enable_cccd(self._op_service, notify_char)
        self._ready_services.add("op")
        self._check_ble_ready()

    def _check_ble_ready(self) -> None:
        if self._ready_services == {"fen", "op"}:
            self._emit_status(state="connected", transport="ble", device_name=self._device_name)
            # Small initial delay so CCCD descriptor writes finish before sending commands
            self._write_queue.append(CMD_REALTIME_MODE)
            self._write_queue.append(CMD_BATTERY_QUERY)
            self._write_timer.start(150)
            self._battery_timer.start(self.BATTERY_POLL_MS)

    def _write_op(self, data: bytes) -> None:
        if self._op_service is None or self._write_char is None or not self._write_char.isValid():
            return
        self._write_queue.append(data)
        if not self._write_timer.isActive():
            self._flush_ble_writes()

    def _flush_ble_writes(self) -> None:
        from PySide6.QtBluetooth import QLowEnergyCharacteristic, QLowEnergyService

        if (
            not self._write_queue
            or self._op_service is None
            or self._write_char is None
            or not self._write_char.isValid()
        ):
            return
        data = self._write_queue.popleft()
        props = self._write_char.properties()
        mode = (
            QLowEnergyService.WriteMode.WriteWithResponse
            if (props & QLowEnergyCharacteristic.PropertyType.Write)
            else QLowEnergyService.WriteMode.WriteWithoutResponse
        )
        self._op_service.writeCharacteristic(self._write_char, QtCore.QByteArray(data), mode)
        if self._write_queue:
            self._write_timer.start(self.MIN_WRITE_INTERVAL_MS)

    def _on_char_changed(self, _char, qbytes) -> None:
        data = bytes(qbytes.data())
        bat = parse_chessnut_battery(data)
        if bat is not None:
            pct, charging = bat
            st = dict(self._last_status)
            st["battery_pct"] = pct
            st["charging"] = charging
            self._emit_status(**st)
            return
        board_slice = extract_chessnut_board_slice(data)
        if board_slice is None or board_slice == self._last_board_bytes:
            return
        self._last_board_bytes = board_slice
        placement = decode_chessnut_placement(board_slice, self._flipped)
        if placement:
            self.placement_received.emit(placement)

    def _on_ble_error(self, _err) -> None:
        msg = self._controller.errorString() if self._controller else "BLE error"
        self._emit_status(state="error", transport="ble", error=f"Bluetooth error: {msg}")

    def _on_ble_disconnected(self) -> None:
        self._battery_timer.stop()
        self._last_board_bytes = None
        self._emit_status(
            state="disconnected",
            transport="ble",
            error="Chessnut Bluetooth disconnected",
        )

    def _query_battery(self) -> None:
        if self.is_connected():
            self._write_op(CMD_BATTERY_QUERY)

    def set_flipped(self, flipped: bool) -> None:
        super().set_flipped(flipped)
        if self._last_board_bytes is not None:
            placement = decode_chessnut_placement(self._last_board_bytes, self._flipped)
            if placement:
                self.placement_received.emit(placement)

    def set_leds(self, squares: Iterable[str], tone: str = "mismatch") -> None:
        if not self.is_connected():
            return
        self._write_op(encode_chessnut_leds(squares, self._flipped))

    def disconnect_board(self, emit_status: bool = True) -> None:
        self._battery_timer.stop()
        self._write_timer.stop()
        self._write_queue.clear()
        if self.is_connected():
            try:
                self.clear_leds()
            except Exception:
                pass
        if self._discovery is not None:
            try:
                self._discovery.stop()
            except Exception:
                pass
            self._discovery.deleteLater()
            self._discovery = None
        if self._fen_service is not None:
            self._fen_service.deleteLater()
            self._fen_service = None
        if self._op_service is not None:
            self._op_service.deleteLater()
            self._op_service = None
        self._write_char = None
        if self._controller is not None:
            try:
                self._controller.disconnectFromDevice()
            except Exception:
                pass
            self._controller.deleteLater()
            self._controller = None
        self._ready_services.clear()
        self._last_board_bytes = None
        if emit_status:
            self._emit_status(state="disconnected", transport="ble")
