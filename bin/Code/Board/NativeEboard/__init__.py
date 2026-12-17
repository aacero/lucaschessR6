"""Native open-source Python Chessnut e-board support for Lucas Chess R6.

Supports:
- Chessnut Evo over WebSocket (built-in PySide6.QtWebSockets, zero extra deps)
- Chessnut Pro / Air / Air+ / Go over Bluetooth LE (built-in PySide6.QtBluetooth)
  and USB HID (native Linux hidraw or optional hidapi on Windows/macOS).
"""

NATIVE_BOARD_EVO = "Chessnut Evo Native"
NATIVE_BOARD_CHESSNUT = "Chessnut Native"
NATIVE_BOARD_NAMES = (NATIVE_BOARD_EVO, NATIVE_BOARD_CHESSNUT)
