"""Standalone drop-in NativeEboard class exposing the exact public API of Code.Board.Eboard.Eboard."""

from __future__ import annotations

import time

import Code
from Code.Board.NativeEboard import NATIVE_BOARD_CHESSNUT, NATIVE_BOARD_EVO
from Code.QT import Iconos


class NativeEboard:
    """Opt-in open-source Python Chessnut e-board backend.

    Exposes the same public attributes and methods as ``Code.Board.Eboard.Eboard``
    so Lucas Chess managers and windows can use it transparently without modifying
    the existing Graham O'Neill ctypes driver path.
    """

    def __init__(self):
        self.name = Code.configuration.x_digital_board
        self.driver = None
        self.setup = False
        self.fen_eboard = None
        self.dispatch = None
        self.allowHumanTB = False
        self.working_time = None
        self.side_takeback = None

    def is_working(self) -> bool:
        return self.working_time is not None and 1.0 > (time.monotonic() - self.working_time)

    def set_working(self) -> None:
        self.working_time = time.monotonic()

    def envia(self, quien, dato):
        if self.dispatch is not None:
            return self.dispatch(quien, dato)
        return 1

    def set_position(self, position) -> None:
        if self.driver is not None:
            self.write_position(position.fen())

    def _on_native_placement(self, placement: str) -> None:
        self.fen_eboard = placement

    def activate(self, dispatch) -> bool:
        from Code.Board.NativeEboard.driver import NativeChessnutDriver

        self.fen_eboard = None
        self.driver = None
        self.setup = False
        self.side_takeback = None
        self.dispatch = dispatch

        native = NativeChessnutDriver(self.name)
        native.placement_changed.connect(self._on_native_placement)
        if native.activate(self.envia, raw_dispatch=dispatch):
            self.driver = native
            Code.configuration.x_digital_board_version = 1
            return True
        return False

    def deactivate(self) -> bool:
        if self.driver is not None:
            self.driver.deactivate()
            self.driver = None
            self.setup = False
            return True
        return False

    def is_dialog_hidden(self) -> bool:
        if self.driver is not None:
            return not self.driver.is_dialog_visible()
        return False

    def show_dialog(self) -> None:
        if self.driver is not None:
            self.driver.show_dialog()

    def write_debug(self, activar) -> None:
        if self.driver is not None:
            self.driver.set_debug(bool(activar))

    def write_position(self, cposicion: str) -> None:
        if self.driver is not None and cposicion != self.fen_eboard:
            self.driver.write_position(cposicion)
            self.fen_eboard = cposicion
            self.envia("stableBoard", cposicion)
            self.allowHumanTB = False

    def writeClocks(self, wclock, bclock) -> None:
        # Chessnut boards do not expose external DGT-style clock writes.
        pass

    def icon_eboard(self):
        return Iconos.Chessnut()

    def combo(self):
        from Code.Board import Eboard

        return Eboard.Eboard().combo()
