"""Native Python Chessnut e-board driver bridging transports to Lucas Chess Eboard."""

from __future__ import annotations

import logging
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

import Code
from Code.Board.NativeEboard import NATIVE_BOARD_EVO
from Code.Board.NativeEboard.reconciler import (
    ReconcileResult,
    diff_placements,
    extract_placement,
    find_connecting_move,
    is_potential_castle_rook_move,
    move_hint_squares,
    reconcile_board_placement,
)
from Code.Board.NativeEboard.transports import (
    BaseEboardTransport,
    ChessnutBleTransport,
    ChessnutUsbHidTransport,
    EvoWebSocketTransport,
)

_LOG = logging.getLogger("lc.native_eboard")

CONFIG_KEY = "NATIVE_EBOARD"
MOVE_SETTLE_MS = 120
CASTLE_ROOK_DEFER_MS = 650
MISMATCH_DEBOUNCE_MS = 450


class NativeChessnutDriver(QObject):
    """Implements Lucas Chess's e-board driver lifecycle using pure-Python Qt6 transports."""

    status_updated = Signal(dict)
    sync_updated = Signal(dict)
    placement_changed = Signal(str)

    def __init__(self, board_name: str, parent: QObject | None = None):
        super().__init__(parent)
        self.board_name = board_name
        self.board_mode = "evo" if board_name == NATIVE_BOARD_EVO else "chessnut"
        self._dispatch: Callable[[str, object], int] | None = None
        self._raw_dispatch: Callable[..., object] | None = None
        self._transport: BaseEboardTransport | None = None
        self._dialog = None

        self._current_fen: str = ""
        self._parent_fen: str | None = None
        self._grandparent_fen: str | None = None
        self._last_board_placement: str | None = None
        self._guided_squares: list[str] = []
        self._setup_mode: bool = False
        self._debug: bool = False

        prefs = self._load_prefs()
        self.evo_url: str = str(prefs.get("evo_url", ""))
        self.preferred_transport: str = str(prefs.get("preferred_transport", "usb"))
        self.flipped: bool = bool(prefs.get("flipped", False))
        self.led_guidance: bool = bool(prefs.get("led_guidance", True))
        self.guided_replay: bool = bool(prefs.get("guided_replay", True))

        self._pending_reconcile: ReconcileResult | None = None
        self._pending_placement: str | None = None
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(self._commit_pending_reconcile)

        self._pending_mismatch_diffs: list[str] = []
        self._mismatch_timer = QTimer(self)
        self._mismatch_timer.setSingleShot(True)
        self._mismatch_timer.timeout.connect(self._flush_mismatch_leds)

    # ------------------------------------------------------------------
    # Preferences persistence via Lucas Chess's standard variable store
    # ------------------------------------------------------------------

    @staticmethod
    def _load_prefs() -> dict:
        cfg = getattr(Code, "configuration", None)
        if cfg is not None and hasattr(cfg, "read_variables"):
            try:
                data = cfg.read_variables(CONFIG_KEY)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_prefs(self) -> None:
        cfg = getattr(Code, "configuration", None)
        if cfg is not None and hasattr(cfg, "write_variables"):
            try:
                cfg.write_variables(
                    CONFIG_KEY,
                    {
                        "evo_url": self.evo_url,
                        "preferred_transport": self.preferred_transport,
                        "flipped": self.flipped,
                        "led_guidance": self.led_guidance,
                        "guided_replay": self.guided_replay,
                    },
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Lifecycle methods called by Code.Board.Eboard
    # ------------------------------------------------------------------

    def activate(
        self,
        dispatch: Callable[[str, object], int],
        show_ui: bool = True,
        raw_dispatch: Callable[..., object] | None = None,
    ) -> bool:
        self._dispatch = dispatch
        self._raw_dispatch = raw_dispatch
        self._setup_mode = False
        self._guided_squares = []
        self._last_board_placement = None

        if show_ui:
            self.show_dialog()

        # Auto-connect when enough info is already saved
        if self.board_mode == "evo" and self.evo_url.strip():
            self.connect_evo(self.evo_url)
        elif self.board_mode == "chessnut":
            if self.preferred_transport == "ble":
                self.connect_ble()
            else:
                self.connect_usb()
        return True

    def deactivate(self) -> bool:
        self._settle_timer.stop()
        self._mismatch_timer.stop()
        self._pending_reconcile = None
        self._pending_placement = None
        self._pending_mismatch_diffs = []
        self.disconnect_hardware()
        if self._dialog is not None:
            try:
                self._dialog.close()
                self._dialog.deleteLater()
            except Exception:
                pass
            self._dialog = None
        self._dispatch = None
        self._raw_dispatch = None
        return True

    def is_dialog_visible(self) -> bool:
        return self._dialog is not None and self._dialog.isVisible()

    def show_dialog(self) -> None:
        from Code.Board.NativeEboard.dialog import NativeEboardDialog

        if self._dialog is None:
            parent_win = getattr(Code, "main_window", None)
            self._dialog = NativeEboardDialog(self, parent=parent_win)
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def set_debug(self, enabled: bool) -> None:
        self._debug = bool(enabled)

    def write_position(self, fen: str) -> None:
        if not fen or fen == self._current_fen:
            return
        prev_fen = self._current_fen
        self._settle_timer.stop()
        self._pending_reconcile = None

        # Detect if the screen advanced by 1 legal move (e.g. engine reply) to light guided LEDs
        guided: list[str] = []
        if prev_fen:
            connecting = find_connecting_move(prev_fen, fen)
            if connecting:
                self._grandparent_fen = self._parent_fen
                self._parent_fen = prev_fen
                guided = move_hint_squares(connecting)
            elif self._parent_fen and extract_placement(fen) == extract_placement(self._parent_fen):
                # Screen stepped backward 1 ply (e.g. takeback)
                self._parent_fen = self._grandparent_fen
                self._grandparent_fen = None
            else:
                self._parent_fen = None
                self._grandparent_fen = None
        else:
            self._parent_fen = None
            self._grandparent_fen = None

        self._current_fen = fen
        self._guided_squares = guided
        self._refresh_sync_and_leds()

    # ------------------------------------------------------------------
    # Hardware transport connection controls
    # ------------------------------------------------------------------

    def _attach_transport(self, transport: BaseEboardTransport) -> None:
        self.disconnect_hardware()
        transport.set_flipped(self.flipped)
        transport.placement_received.connect(self._on_board_placement)
        transport.status_changed.connect(self._on_transport_status)
        self._transport = transport

    def connect_evo(self, url: str) -> None:
        self.evo_url = url.strip()
        self._save_prefs()
        transport = EvoWebSocketTransport(self)
        self._attach_transport(transport)
        try:
            transport.connect_board(self.evo_url)
        except ValueError as exc:
            self._on_transport_status({"state": "error", "transport": "ws", "error": str(exc)})

    def connect_usb(self) -> None:
        self.preferred_transport = "usb"
        self._save_prefs()
        transport = ChessnutUsbHidTransport(self)
        self._attach_transport(transport)
        transport.connect_board()

    def connect_ble(self) -> None:
        self.preferred_transport = "ble"
        self._save_prefs()
        transport = ChessnutBleTransport(self)
        self._attach_transport(transport)
        transport.connect_board()

    def disconnect_hardware(self) -> None:
        self._settle_timer.stop()
        t = self._transport
        self._transport = None
        self._last_board_placement = None
        if t is not None:
            try:
                t.placement_received.disconnect(self._on_board_placement)
                t.status_changed.disconnect(self._on_transport_status)
            except Exception:
                pass
            t.disconnect_board(emit_status=False)
            t.deleteLater()
        self._on_transport_status({"state": "disconnected"})

    def set_flipped(self, flipped: bool) -> None:
        self.flipped = bool(flipped)
        self._save_prefs()
        if self._transport is not None:
            self._transport.set_flipped(self.flipped)
            self._refresh_sync_and_leds()

    def set_led_guidance(self, enabled: bool) -> None:
        self.led_guidance = bool(enabled)
        self._save_prefs()
        if not self.led_guidance and self._transport is not None:
            self._transport.clear_leds()
        else:
            self._refresh_sync_and_leds()

    def set_guided_replay(self, enabled: bool) -> None:
        self.guided_replay = bool(enabled)
        self._save_prefs()
        self._refresh_sync_and_leds()

    # ------------------------------------------------------------------
    # Guided OTB Replay (proactive next-move LEDs + hands-free advance)
    # ------------------------------------------------------------------

    def _get_active_manager(self):
        board = getattr(self._raw_dispatch, "__self__", None)
        if board is not None:
            mw = getattr(board, "main_window", None)
            mgr = getattr(mw, "manager", None)
            if mgr is not None:
                return mgr
        mw = getattr(Code, "main_window", None)
        return getattr(mw, "manager", None)

    def _get_guided_replay_next_move(self) -> tuple[str, str] | None:
        """If Guided Replay is active and the current game has a recorded next move
        from `self._current_fen`, return (uci, label) for that next move.
        """
        if not self.guided_replay or not self._current_fen:
            return None
        mgr = self._get_active_manager()
        if mgr is None:
            return None
        game = getattr(mgr, "game", None)
        if game is None:
            return None
        try:
            num_moves = len(game)
        except Exception:
            return None
        if num_moves <= 0:
            return None

        cur_placement = extract_placement(self._current_fen)
        candidates: list[int] = []

        # Prefer the PGN table cursor position first (handles repeated positions accurately)
        try:
            mw = getattr(mgr, "main_window", None)
            if mw is not None and hasattr(mw, "pgn_pos_actual"):
                row, col = mw.pgn_pos_actual()
                col_key = getattr(col, "key", "")
                if col_key == "NUMBER" and row == 0:
                    candidates.append(0)
            if hasattr(mgr, "current_move_number"):
                _, nj, _, _ = mgr.current_move_number()
                for idx in (nj + 1, nj, 0):
                    if 0 <= idx < num_moves and idx not in candidates:
                        candidates.append(idx)
        except Exception:
            pass

        for idx in range(num_moves):
            if idx not in candidates:
                candidates.append(idx)

        for idx in candidates:
            try:
                mv = game.move(idx)
                pos_before = getattr(mv, "position_before", None)
                if pos_before is None:
                    continue
                if extract_placement(pos_before.fen()) == cur_placement:
                    uci = mv.movimiento() if hasattr(mv, "movimiento") else f"{mv.from_sq}{mv.to_sq}{mv.promotion or ''}"
                    if not uci or len(uci) < 4:
                        continue
                    label = ""
                    if hasattr(mv, "pgn_english"):
                        label = mv.pgn_english()
                    return (uci, label or uci)
            except Exception:
                continue
        return None

    def _step_manager_navigation(self, forward: bool) -> bool:
        mgr = self._get_active_manager()
        if mgr is None or not hasattr(mgr, "move_according_key"):
            return False
        try:
            from Code.Base.Constantes import GO_BACK, GO_FORWARD

            mgr.move_according_key(GO_FORWARD if forward else GO_BACK)
            return True
        except Exception:
            return False

    def scan_position(self) -> str | None:
        placement = self._last_board_placement
        if placement and self._dispatch:
            self._dispatch("scan", placement)
        return placement

    def start_setup(self) -> None:
        self._setup_mode = True
        self._settle_timer.stop()
        if self._transport is not None:
            self._transport.clear_leds()
        self._emit_sync(kind="setup", message="Setup mode active — arrange pieces on board")

    def finish_setup(self, white_to_move: bool = True) -> None:
        self._setup_mode = False
        placement = self._last_board_placement
        if placement and self._dispatch:
            key = "stopSetupWTM" if white_to_move else "stopSetupBTM"
            self._dispatch(key, placement)
        self._refresh_sync_and_leds()

    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected()

    def last_status(self) -> dict:
        if self._transport is None:
            return {"state": "disconnected"}
        return self._transport.last_status()

    # ------------------------------------------------------------------
    # Physical board event handling & reconciliation
    # ------------------------------------------------------------------

    def _on_transport_status(self, status: dict) -> None:
        if self._debug:
            _LOG.debug("NativeEboard status: %s", status)
        self.status_updated.emit(status)
        if self._dispatch:
            label = status.get("error") or status.get("device_name") or status.get("state", "")
            self._dispatch("status", str(label))
        if status.get("state") == "connected":
            self._refresh_sync_and_leds()

    def _on_board_placement(self, placement: str) -> None:
        self._last_board_placement = placement
        self.placement_changed.emit(placement)
        if self._debug:
            _LOG.debug("NativeEboard placement: %s", placement)

        if self._setup_mode:
            if self._dispatch:
                self._dispatch("stableBoard", placement)
            self._emit_sync(kind="setup", placement=placement, message="Setup mode active")
            return

        if not self._current_fen:
            self._emit_sync(kind="synced", placement=placement, message="Board connected")
            return

        result = reconcile_board_placement(placement, self._current_fen, self._parent_fen)
        if result.kind == "mismatch" and self._grandparent_fen:
            # Support Lucas Chess's 2-step against-engine takeback:
            # step 1 (parent_fen) undoes engine reply -> allowHumanTB=True;
            # step 2 (grandparent_fen) undoes player's move -> executes full pair takeback.
            gp_result = reconcile_board_placement(placement, self._current_fen, self._grandparent_fen)
            if gp_result.kind == "takeback":
                result = gp_result
        if result.kind == "synced":
            self._settle_timer.stop()
            self._mismatch_timer.stop()
            self._pending_reconcile = None
            self._pending_mismatch_diffs = []
            self._guided_squares = []
            if self._dispatch:
                self._dispatch("stableBoard", placement)
            self._show_synced_or_guided_next(placement)
            return

        if result.kind in ("move", "takeback"):
            self._mismatch_timer.stop()
            self._pending_reconcile = result
            self._pending_placement = placement
            delay = (
                CASTLE_ROOK_DEFER_MS
                if (result.kind == "move" and is_potential_castle_rook_move(self._current_fen, result.uci))
                else MOVE_SETTLE_MS
            )
            self._settle_timer.start(delay)
            return

        # Mismatch: cancel any pending move commit and debounce mismatch LEDs so
        # mid-move piece lifting or setup placement does not cause LED flicker.
        self._settle_timer.stop()
        self._pending_reconcile = None
        self._pending_mismatch_diffs = list(result.diff_squares)
        if not self._guided_squares:
            self._mismatch_timer.start(MISMATCH_DEBOUNCE_MS)
        self._emit_sync(
            kind="mismatch",
            placement=placement,
            diff_squares=list(result.diff_squares),
            guided_squares=list(self._guided_squares),
        )

    def _flush_mismatch_leds(self) -> None:
        if self._setup_mode or self._last_board_placement is None or not self._current_fen:
            return
        if self._last_board_placement == extract_placement(self._current_fen):
            return
        self._apply_mismatch_leds(list(self._pending_mismatch_diffs))

    def _commit_pending_reconcile(self) -> None:
        result = self._pending_reconcile
        placement = self._pending_placement
        self._pending_reconcile = None
        self._pending_placement = None
        if result is None or not self._dispatch:
            return

        if result.kind == "move":
            # In Guided OTB Replay, if the physical move matches the recorded next
            # mainline move of the game being reviewed, advance the game directly!
            next_guided = self._get_guided_replay_next_move()
            if next_guided is not None and result.uci == next_guided[0]:
                if self._step_manager_navigation(forward=True):
                    return

            key = "whiteMove" if result.side == "white" else "blackMove"
            accepted = self._dispatch(key, result.uci)
            if accepted:
                self._guided_squares = []
                if self._transport is not None:
                    self._transport.clear_leds()
                self._emit_sync(kind="synced", placement=placement or "", message=f"Move played: {result.uci}")
            else:
                # Move rejected by active screen/manager (e.g. wrong turn or illegal in training)
                self._refresh_sync_and_leds()
        elif result.kind == "takeback":
            key = "whiteTakeBack" if result.side == "white" else "blackTakeBack"
            accepted = self._dispatch(key, True)
            if not accepted and self.guided_replay:
                self._step_manager_navigation(forward=False)
            self._refresh_sync_and_leds()

    def _show_synced_or_guided_next(self, placement: str) -> None:
        next_guided = self._get_guided_replay_next_move()
        if next_guided is not None:
            next_uci, next_label = next_guided
            squares = move_hint_squares(next_uci)
            if self.led_guidance and self._transport and self._transport.is_connected():
                self._transport.set_leds(squares, tone="guide")
            self._emit_sync(
                kind="synced",
                placement=placement,
                guided_squares=squares,
                message=f"Guided Replay — play {next_label} ({squares[0]} → {squares[1]})",
            )
            return

        if self._transport and self._transport.is_connected():
            self._transport.clear_leds()
        self._emit_sync(kind="synced", placement=placement, message="Board synced")

    def _refresh_sync_and_leds(self) -> None:
        if not self._current_fen:
            return
        screen_placement = extract_placement(self._current_fen)
        if self._last_board_placement is None:
            if self._guided_squares and self.led_guidance and self._transport and self._transport.is_connected():
                self._transport.set_leds(self._guided_squares, tone="guide")
            self._emit_sync(
                kind="waiting",
                guided_squares=list(self._guided_squares),
                message=(
                    f"Move on board: {self._guided_squares[0]} -> {self._guided_squares[1]}"
                    if len(self._guided_squares) == 2
                    else "Waiting for board state..."
                ),
            )
            return

        if self._last_board_placement == screen_placement:
            self._guided_squares = []
            self._show_synced_or_guided_next(self._last_board_placement)
            return

        diffs = diff_placements(self._last_board_placement, screen_placement)
        self._apply_mismatch_leds(diffs)
        self._emit_sync(
            kind="mismatch",
            placement=self._last_board_placement,
            diff_squares=diffs,
            guided_squares=list(self._guided_squares),
        )

    def _apply_mismatch_leds(self, diff_squares: list[str]) -> None:
        if not self.led_guidance or self._transport is None or not self._transport.is_connected():
            return
        if self._guided_squares:
            self._transport.set_leds(self._guided_squares, tone="guide")
            return
        next_guided = self._get_guided_replay_next_move()
        if (
            next_guided is not None
            and len(diff_squares) == 1
            and diff_squares[0] == next_guided[0][:2]
        ):
            # User lifted the origin piece of the guided move — keep guide LEDs lit
            self._transport.set_leds(move_hint_squares(next_guided[0]), tone="guide")
        elif diff_squares:
            self._transport.set_leds(diff_squares, tone="mismatch")
        else:
            self._transport.clear_leds()

    def _emit_sync(
        self,
        *,
        kind: str,
        placement: str = "",
        diff_squares: list[str] | None = None,
        guided_squares: list[str] | None = None,
        message: str = "",
    ) -> None:
        self.sync_updated.emit(
            {
                "kind": kind,
                "placement": placement,
                "diff_squares": diff_squares or [],
                "guided_squares": guided_squares or [],
                "message": message,
            }
        )
