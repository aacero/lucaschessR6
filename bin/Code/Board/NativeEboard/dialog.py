"""Native PySide6 control & status dialog for open-source Chessnut drivers."""

from __future__ import annotations

from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import Qt

from Code.Board.NativeEboard.driver import NativeChessnutDriver


class NativeEboardDialog(QtWidgets.QDialog):
    def __init__(self, driver: NativeChessnutDriver, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self._driver = driver
        self.setWindowTitle(driver.board_name)
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setMinimumWidth(380)

        root = QtWidgets.QVBoxLayout(self)
        root.setSpacing(10)

        # Status header
        self._status_label = QtWidgets.QLabel("Disconnected")
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("font-weight: bold; padding: 6px; border-radius: 4px;")
        root.addWidget(self._status_label)

        # Connection controls
        conn_box = QtWidgets.QGroupBox("Connection")
        conn_layout = QtWidgets.QVBoxLayout(conn_box)

        if driver.board_mode == "evo":
            row = QtWidgets.QHBoxLayout()
            self._url_edit = QtWidgets.QLineEdit(driver.evo_url)
            self._url_edit.setPlaceholderText("192.168.1.50 or ws://192.168.1.50:8888")
            self._url_edit.returnPressed.connect(self._on_connect_evo)
            row.addWidget(self._url_edit, 1)

            self._btn_connect = QtWidgets.QPushButton("Connect")
            self._btn_connect.clicked.connect(self._on_connect_evo)
            row.addWidget(self._btn_connect)

            self._btn_disconnect = QtWidgets.QPushButton("Disconnect")
            self._btn_disconnect.clicked.connect(driver.disconnect_hardware)
            row.addWidget(self._btn_disconnect)
            conn_layout.addLayout(row)

            hint = QtWidgets.QLabel(
                "Open the Chessnut Socket app on your Evo and enter its IP address above."
            )
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #666; font-size: 11px;")
            conn_layout.addWidget(hint)
        else:
            row = QtWidgets.QHBoxLayout()
            self._btn_usb = QtWidgets.QPushButton("Connect USB")
            self._btn_usb.clicked.connect(driver.connect_usb)
            row.addWidget(self._btn_usb)

            self._btn_ble = QtWidgets.QPushButton("Connect Bluetooth LE")
            self._btn_ble.clicked.connect(driver.connect_ble)
            row.addWidget(self._btn_ble)

            self._btn_disconnect = QtWidgets.QPushButton("Disconnect")
            self._btn_disconnect.clicked.connect(driver.disconnect_hardware)
            row.addWidget(self._btn_disconnect)
            conn_layout.addLayout(row)

            hint = QtWidgets.QLabel(
                "Supports Chessnut Pro, Air, Air+, and Go natively via USB HID or Bluetooth LE."
            )
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #666; font-size: 11px;")
            conn_layout.addWidget(hint)

        root.addWidget(conn_box)

        # Board options & sync indicator
        opt_box = QtWidgets.QGroupBox("Board & Sync")
        opt_layout = QtWidgets.QVBoxLayout(opt_box)

        self._sync_label = QtWidgets.QLabel("Waiting for connection...")
        self._sync_label.setWordWrap(True)
        opt_layout.addWidget(self._sync_label)

        self._cb_flipped = QtWidgets.QCheckBox("Board rotated 180° (Black nearest you)")
        self._cb_flipped.setChecked(driver.flipped)
        self._cb_flipped.toggled.connect(driver.set_flipped)
        opt_layout.addWidget(self._cb_flipped)

        self._cb_leds = QtWidgets.QCheckBox("Show move & mismatch LEDs on board")
        self._cb_leds.setChecked(driver.led_guidance)
        self._cb_leds.toggled.connect(driver.set_led_guidance)
        opt_layout.addWidget(self._cb_leds)

        self._cb_guided_replay = QtWidgets.QCheckBox("Guided OTB Replay (show & advance next move in game)")
        self._cb_guided_replay.setChecked(driver.guided_replay)
        self._cb_guided_replay.toggled.connect(driver.set_guided_replay)
        opt_layout.addWidget(self._cb_guided_replay)

        tools_row = QtWidgets.QHBoxLayout()
        btn_scan = QtWidgets.QPushButton("Copy Board FEN")
        btn_scan.clicked.connect(driver.scan_position)
        tools_row.addWidget(btn_scan)

        btn_setup_w = QtWidgets.QPushButton("Setup (WTM)")
        btn_setup_w.clicked.connect(lambda: driver.finish_setup(True))
        tools_row.addWidget(btn_setup_w)

        btn_setup_b = QtWidgets.QPushButton("Setup (BTM)")
        btn_setup_b.clicked.connect(lambda: driver.finish_setup(False))
        tools_row.addWidget(btn_setup_b)
        opt_layout.addLayout(tools_row)

        root.addWidget(opt_box)

        driver.status_updated.connect(self._on_status_updated)
        driver.sync_updated.connect(self._on_sync_updated)
        self._on_status_updated(driver.last_status())

    def _on_connect_evo(self) -> None:
        self._driver.connect_evo(self._url_edit.text())

    @QtCore.Slot(dict)
    def _on_status_updated(self, status: dict) -> None:
        state = status.get("state", "disconnected")
        err = status.get("error")
        dev = status.get("device_name") or self._driver.board_name
        bat = status.get("battery_pct")
        charging = status.get("charging")

        bat_suffix = ""
        if isinstance(bat, int):
            bat_suffix = f"  ({bat}%{' ⚡' if charging else ''})"

        if state == "connected":
            self._status_label.setText(f"Connected: {dev}{bat_suffix}")
            self._status_label.setStyleSheet(
                "font-weight: bold; padding: 6px; border-radius: 4px; background: #1e4620; color: #e8f5e9;"
            )
        elif state == "connecting":
            self._status_label.setText(f"Connecting ({dev})...")
            self._status_label.setStyleSheet(
                "font-weight: bold; padding: 6px; border-radius: 4px; background: #1e3a5f; color: #e3f2fd;"
            )
        elif state == "error":
            self._status_label.setText(f"Error: {err or 'Connection failed'}")
            self._status_label.setStyleSheet(
                "font-weight: bold; padding: 6px; border-radius: 4px; background: #5c1c1c; color: #ffebee;"
            )
        else:
            txt = f"Disconnected ({err})" if err else "Disconnected"
            self._status_label.setText(txt)
            self._status_label.setStyleSheet(
                "font-weight: bold; padding: 6px; border-radius: 4px; background: #333; color: #eee;"
            )

        self._btn_disconnect.setEnabled(state in ("connected", "connecting"))

    @QtCore.Slot(dict)
    def _on_sync_updated(self, info: dict) -> None:
        kind = info.get("kind", "")
        guided = info.get("guided_squares") or []
        diffs = info.get("diff_squares") or []
        msg = info.get("message") or ""

        if kind == "synced":
            self._sync_label.setText(msg or "Board synced with screen")
        elif kind == "mismatch":
            if len(guided) == 2:
                self._sync_label.setText(f"Play opponent move on board: {guided[0]} → {guided[1]}")
            elif diffs:
                preview = ", ".join(diffs[:8]) + ("..." if len(diffs) > 8 else "")
                self._sync_label.setText(f"Board mismatch ({len(diffs)} squares): {preview}")
            else:
                self._sync_label.setText("Board out of sync")
        elif msg:
            self._sync_label.setText(msg)

    def _refresh_main_toolbar(self) -> None:
        import Code

        mw = getattr(Code, "main_window", None)
        if mw is not None and hasattr(mw, "set_title_toolbar_eboard"):
            mw.set_title_toolbar_eboard()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_main_toolbar()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._refresh_main_toolbar()

    def closeEvent(self, event) -> None:
        # Hide dialog without tearing down an active hardware connection (click the
        # toolbar E-board button again to re-open the dialog).
        event.ignore()
        self.hide()
