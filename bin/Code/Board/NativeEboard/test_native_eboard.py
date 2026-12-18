"""Unit and loopback WebSocket integration tests for NativeEboard.

Run with:
    QT_QPA_PLATFORM=offscreen PYTHONPATH=bin:bin/OS/linux python -m unittest Code.Board.NativeEboard.test_native_eboard -v
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtNetwork, QtWebSockets, QtWidgets

import FasterCode

from Code.Board.NativeEboard import NATIVE_BOARD_EVO
from Code.Board.NativeEboard.driver import NativeChessnutDriver
from Code.Board.NativeEboard.protocol import (
    EVO_LED_GUIDE_FROM,
    EVO_LED_GUIDE_TO,
    build_evo_led_commands,
    build_evo_led_target_map,
    decode_chessnut_placement,
    encode_chessnut_leds,
    encode_evo_led_index,
    extract_chessnut_board_slice,
    format_hidraw_output_packet,
    normalize_evo_ws_url,
    parse_chessnut_battery,
    parse_evo_placement,
    parse_hid_report_ids,
)
from Code.Board.NativeEboard.reconciler import (
    diff_placements,
    find_connecting_move,
    is_potential_castle_rook_move,
    reconcile_board_placement,
)

START_PLACEMENT = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR"
START_FEN = f"{START_PLACEMENT} w KQkq - 0 1"
AFTER_E4_PLACEMENT = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR"
AFTER_E4_FEN = f"{AFTER_E4_PLACEMENT} b KQkq e3 0 1"
AFTER_E4_E5_PLACEMENT = "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR"
AFTER_E4_E5_FEN = f"{AFTER_E4_E5_PLACEMENT} w KQkq e6 0 2"


def _encode_chessnut_placement_bytes(placement: str) -> bytes:
    """Inverse of decode_chessnut_placement (normal orientation) for test fixtures."""
    nibble_by_piece = {
        "": 0x0,
        "q": 0x1,
        "k": 0x2,
        "b": 0x3,
        "p": 0x4,
        "n": 0x5,
        "R": 0x6,
        "P": 0x7,
        "r": 0x8,
        "B": 0x9,
        "N": 0xA,
        "Q": 0xB,
        "K": 0xC,
    }
    squares: list[str] = []
    for rank in placement.split("/"):
        for ch in rank:
            if ch.isdigit():
                squares.extend([""] * int(ch))
            else:
                squares.append(ch)
    wire = [""] * 64
    for r in range(8):
        for f in range(8):
            wire[r * 8 + (7 - f)] = squares[r * 8 + f]
    out = bytearray(32)
    for i in range(32):
        lo = nibble_by_piece[wire[i * 2]]
        hi = nibble_by_piece[wire[i * 2 + 1]]
        out[i] = lo | (hi << 4)
    return bytes(out)


class TestNativeEboardProtocol(unittest.TestCase):
    def test_normalize_evo_ws_url(self):
        self.assertEqual(normalize_evo_ws_url("192.168.1.50"), "ws://192.168.1.50:8888")
        self.assertEqual(normalize_evo_ws_url("192.168.1.50:9000"), "ws://192.168.1.50:9000")
        self.assertEqual(normalize_evo_ws_url("wss://evo.example.ts.net:8889"), "wss://evo.example.ts.net:8889")
        with self.assertRaises(ValueError):
            normalize_evo_ws_url("   ")
        with self.assertRaises(ValueError):
            normalize_evo_ws_url("http://192.168.1.50")

    def test_parse_evo_placement_normal_and_flipped(self):
        self.assertEqual(parse_evo_placement(START_FEN, flipped=False), START_PLACEMENT)
        # Collapses non-canonical empty digits
        self.assertEqual(
            parse_evo_placement("rnbqkbnr/pppppppp/44/8/22P3/8/PPPP1PPP/RNBQKBNR", flipped=False),
            AFTER_E4_PLACEMENT,
        )
        # Flipped 180° turns physical white e4 into logical d5
        flipped = parse_evo_placement("8/8/8/8/4P3/8/8/8", flipped=True)
        self.assertEqual(flipped, "8/8/8/3P4/8/8/8/8")
        self.assertIsNone(parse_evo_placement("invalid/fen"))

    def test_evo_led_encoding_and_diff_commands(self):
        self.assertEqual(encode_evo_led_index("a8", False), 0)
        self.assertEqual(encode_evo_led_index("h1", False), 63)
        self.assertEqual(encode_evo_led_index("e2", False), 52)
        self.assertEqual(encode_evo_led_index("e2", True), 11)

        target = build_evo_led_target_map(["e7", "e5"], flipped=False, tone="guide")
        self.assertEqual(target[12], f"{EVO_LED_GUIDE_FROM[0]} {EVO_LED_GUIDE_FROM[1]} {EVO_LED_GUIDE_FROM[2]}")
        self.assertEqual(target[28], f"{EVO_LED_GUIDE_TO[0]} {EVO_LED_GUIDE_TO[1]} {EVO_LED_GUIDE_TO[2]}")

        cmds = build_evo_led_commands({}, target)
        self.assertIn("led 12 true 0 140 255", cmds)
        self.assertIn("led 28 true 0 210 70", cmds)
        self.assertEqual(build_evo_led_commands(target, {}), ["led off"])

    def test_chessnut_easylink_decode_leds_battery_and_hid_ids(self):
        raw32 = _encode_chessnut_placement_bytes(AFTER_E4_PLACEMENT)
        self.assertEqual(decode_chessnut_placement(raw32, flipped=False), AFTER_E4_PLACEMENT)
        self.assertEqual(
            decode_chessnut_placement(_encode_chessnut_placement_bytes("8/8/8/8/4P3/8/8/8"), flipped=True),
            "8/8/8/3P4/8/8/8/8",
        )

        # Slice extraction (USB 0x01 0x3D and BLE 0x01 0x24)
        self.assertEqual(extract_chessnut_board_slice(bytes([0x01, 0x3D]) + raw32), raw32)
        self.assertEqual(extract_chessnut_board_slice(bytes([0x24]) + raw32, report_id=0x01), raw32)

        # LED 10-byte packet (e2 = rank 2 -> idx 8, file e -> bit 3 = 0x08)
        pkt = encode_chessnut_leds(["e2", "e4"], flipped=False)
        self.assertEqual(pkt[:2], bytes([0x0A, 0x08]))
        self.assertEqual(pkt[2 + 6], 0x08)  # e2
        self.assertEqual(pkt[2 + 4], 0x08)  # e4

        # Battery parsing (BLE bit-7 charging and USB extra-byte charging)
        self.assertEqual(parse_chessnut_battery(bytes([0x2A, 0x02, 0x80 | 75, 0x00])), (75, True))
        self.assertEqual(parse_chessnut_battery(bytes([0x2A, 0x02, 62, 0x01])), (62, True))
        self.assertEqual(parse_chessnut_battery(bytes([0x2A, 0x02, 62, 0x00])), (62, False))

        # HID report descriptor parsing
        desc = bytes([0x05, 0x01, 0x85, 0x21, 0x95, 0x02, 0x85, 0x0A, 0x95, 0x09])
        ids = parse_hid_report_ids(desc)
        self.assertEqual(ids, {0x21, 0x0A})
        self.assertEqual(format_hidraw_output_packet(bytes([0x21, 0x01, 0x00]), ids), bytes([0x21, 0x01, 0x00]))
        self.assertEqual(
            format_hidraw_output_packet(bytes([0x21, 0x01, 0x00]), set()),
            bytes([0x00, 0x21, 0x01, 0x00]),
        )


class TestNativeEboardReconciler(unittest.TestCase):
    def test_moves_castling_en_passant_promotion_takeback_and_preserved_state(self):
        sentinel_fen = "4k3/8/8/8/8/8/4P3/4K3 w - - 0 1"
        FasterCode.set_fen(sentinel_fen)

        # Synced
        self.assertEqual(reconcile_board_placement(START_PLACEMENT, START_FEN).kind, "synced")

        # Normal move
        r = reconcile_board_placement(AFTER_E4_PLACEMENT, START_FEN)
        self.assertEqual((r.kind, r.uci, r.side), ("move", "e2e4", "white"))

        # Castling + rook-first deferral
        castle_fen = "r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1"
        self.assertTrue(is_potential_castle_rook_move(castle_fen, "h1f1"))
        self.assertFalse(is_potential_castle_rook_move("r3k2r/8/8/8/8/8/8/R3K2R w - - 0 1", "h1f1"))
        rc = reconcile_board_placement("r3k2r/8/8/8/8/8/8/R4RK1", castle_fen)
        self.assertEqual((rc.kind, rc.uci), ("move", "e1g1"))

        # En passant
        ep_fen = "4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1"
        rep = reconcile_board_placement("4k3/8/3P4/8/8/8/8/4K3", ep_fen)
        self.assertEqual((rep.kind, rep.uci), ("move", "e5d6"))

        # Underpromotion to knight
        promo_fen = "4k3/4P3/8/8/8/8/8/4K3 w - - 0 1"
        rp = reconcile_board_placement("4k3/8/8/8/8/8/8/4K3", promo_fen)
        self.assertEqual(rp.kind, "mismatch")
        rpn = reconcile_board_placement("4k3/8/8/8/8/8/8/4K3".replace("4k3", "4k3"), promo_fen)
        self.assertEqual(rpn.kind, "mismatch")
        r_knight = reconcile_board_placement("4N3/8/8/8/8/8/8/4k2K", "8/4P3/8/8/8/8/8/4k2K w - - 0 1")
        self.assertEqual((r_knight.kind, r_knight.uci), ("move", "e7e8n"))

        # Takeback
        rtb = reconcile_board_placement(START_PLACEMENT, AFTER_E4_FEN, parent_fen=START_FEN)
        self.assertEqual((rtb.kind, rtb.side), ("takeback", "white"))

        # Guided connecting move & diff squares
        self.assertEqual(find_connecting_move(AFTER_E4_FEN, AFTER_E4_E5_FEN), "e7e5")
        self.assertEqual(diff_placements(START_PLACEMENT, AFTER_E4_PLACEMENT), ["e4", "e2"])

        # FasterCode global state untouched
        self.assertEqual(FasterCode.get_fen(), sentinel_fen)


class TestEvoWebSocketDriverIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _spin_until(self, predicate, timeout_ms: int = 2500) -> bool:
        loop = QtCore.QEventLoop()
        timer = QtCore.QTimer()
        timer.setInterval(15)

        def check():
            if predicate():
                loop.quit()

        timer.timeout.connect(check)
        timer.start()
        QtCore.QTimer.singleShot(timeout_ms, loop.quit)
        loop.exec()
        timer.stop()
        return bool(predicate())

    def test_evo_loopback_move_guided_leds_and_sync(self):
        server = QtWebSockets.QWebSocketServer(
            "FakeEvo", QtWebSockets.QWebSocketServer.SslMode.NonSecureMode
        )
        self.assertTrue(server.listen(QtNetwork.QHostAddress.SpecialAddress.LocalHost, 0))
        port = server.serverPort()

        received_cmds: list[str] = []
        client_socks: list[QtWebSockets.QWebSocket] = []

        def on_new_conn():
            sock = server.nextPendingConnection()
            client_socks.append(sock)

            def on_msg(txt: str):
                received_cmds.append(txt)
                if txt == "fen":
                    sock.sendTextMessage(START_PLACEMENT)

            sock.textMessageReceived.connect(on_msg)

        server.newConnection.connect(on_new_conn)

        dispatched: list[tuple[str, object]] = []

        def dispatch(quien: str, dato: object) -> int:
            dispatched.append((quien, dato))
            return 1

        driver = NativeChessnutDriver(NATIVE_BOARD_EVO)
        driver.evo_url = ""
        driver.flipped = False
        driver.led_guidance = True
        self.assertTrue(driver.activate(dispatch, show_ui=False))
        driver.write_position(START_FEN)
        driver.connect_evo(f"127.0.0.1:{port}")

        try:
            self.assertTrue(self._spin_until(lambda: driver.is_connected() and "fen" in received_cmds))
            self.assertIn("led off", received_cmds)
            self.assertTrue(self._spin_until(lambda: any(q == "stableBoard" for q, _ in dispatched)))

            # 1. User plays e2e4 on physical Evo
            client_socks[0].sendTextMessage(AFTER_E4_PLACEMENT)
            self.assertTrue(
                self._spin_until(lambda: ("whiteMove", "e2e4") in dispatched),
                f"Expected whiteMove e2e4, got {dispatched}",
            )

            # 2. Lucas Chess accepts e2e4, then engine plays e7e5 -> should light blue e7 (12) + green e5 (28)
            driver.write_position(AFTER_E4_FEN)
            received_cmds.clear()
            driver.write_position(AFTER_E4_E5_FEN)
            self.assertTrue(
                self._spin_until(
                    lambda: "led 12 true 0 140 255" in received_cmds
                    and "led 28 true 0 210 70" in received_cmds
                ),
                f"Expected guided LEDs for e7->e5, got {received_cmds}",
            )

            # 3. User executes engine's e7e5 on physical Evo -> LEDs turn off and board syncs
            received_cmds.clear()
            client_socks[0].sendTextMessage(AFTER_E4_E5_PLACEMENT)
            self.assertTrue(
                self._spin_until(lambda: "led off" in received_cmds),
                f"Expected led off after sync, got {received_cmds}",
            )

            # 4. 2-step physical takeback against engine: undo e7e5 (parent) -> blackTakeBack,
            #    then undo e2e4 (grandparent) -> whiteTakeBack
            dispatched.clear()
            client_socks[0].sendTextMessage(AFTER_E4_PLACEMENT)
            self.assertTrue(
                self._spin_until(lambda: ("blackTakeBack", True) in dispatched),
                f"Expected blackTakeBack, got {dispatched}",
            )
            client_socks[0].sendTextMessage(START_PLACEMENT)
            self.assertTrue(
                self._spin_until(lambda: ("whiteTakeBack", True) in dispatched),
                f"Expected whiteTakeBack, got {dispatched}",
            )
        finally:
            driver.deactivate()
            server.close()

    def test_guided_otb_replay_proactive_leds_and_auto_advance(self):
        from types import SimpleNamespace
        from Code.Base.Constantes import GO_BACK, GO_FORWARD

        server = QtWebSockets.QWebSocketServer(
            "FakeEvoGuided", QtWebSockets.QWebSocketServer.SslMode.NonSecureMode
        )
        self.assertTrue(server.listen(QtNetwork.QHostAddress.SpecialAddress.LocalHost, 0))
        port = server.serverPort()

        received_cmds: list[str] = []
        client_socks: list[QtWebSockets.QWebSocket] = []

        def on_new_conn():
            sock = server.nextPendingConnection()
            client_socks.append(sock)

            def on_msg(txt: str):
                received_cmds.append(txt)
                if txt == "fen":
                    sock.sendTextMessage(START_PLACEMENT)

            sock.textMessageReceived.connect(on_msg)

        server.newConnection.connect(on_new_conn)

        # Fake 2-move game (1. e4 e5) and Manager supporting move_according_key
        fens = [START_FEN, AFTER_E4_FEN, AFTER_E4_E5_FEN]
        cursor = {"idx": -1}  # -1 = before move 0

        fake_moves = [
            SimpleNamespace(
                position_before=SimpleNamespace(fen=lambda: START_FEN),
                position=SimpleNamespace(fen=lambda: AFTER_E4_FEN),
                movimiento=lambda: "e2e4",
                pgn_english=lambda: "e4",
            ),
            SimpleNamespace(
                position_before=SimpleNamespace(fen=lambda: AFTER_E4_FEN),
                position=SimpleNamespace(fen=lambda: AFTER_E4_E5_FEN),
                movimiento=lambda: "e7e5",
                pgn_english=lambda: "e5",
            ),
        ]

        class _FakeGame:
            def __len__(self):
                return len(fake_moves)

            def move(self, idx: int):
                return fake_moves[idx]

        nav_calls: list[int] = []
        driver = NativeChessnutDriver(NATIVE_BOARD_EVO)

        class _FakeManager:
            game = _FakeGame()

            def __init__(self):
                self.main_window = SimpleNamespace(
                    pgn_pos_actual=lambda: (
                        0 if cursor["idx"] < 0 else cursor["idx"] // 2,
                        SimpleNamespace(
                            key="NUMBER"
                            if cursor["idx"] < 0
                            else ("WHITE" if cursor["idx"] % 2 == 0 else "BLACK")
                        ),
                    )
                )

            def current_move_number(self):
                return (len(fake_moves), cursor["idx"], 0, True)

            def move_according_key(self, tipo: int):
                nav_calls.append(tipo)
                if tipo == GO_FORWARD and cursor["idx"] < len(fake_moves) - 1:
                    cursor["idx"] += 1
                    driver.write_position(fens[cursor["idx"] + 1])
                elif tipo == GO_BACK and cursor["idx"] >= 0:
                    cursor["idx"] -= 1
                    driver.write_position(fens[cursor["idx"] + 1])

        fake_mgr = _FakeManager()

        class _FakeBoard:
            def __init__(self):
                self.main_window = SimpleNamespace(manager=fake_mgr)

            def dispatch_eboard(self, _q, _d):
                return 0  # Read-only review mode (pieces not active)

        fake_board = _FakeBoard()
        driver.evo_url = ""
        driver.flipped = False
        driver.led_guidance = True
        driver.guided_replay = True

        self.assertTrue(
            driver.activate(fake_board.dispatch_eboard, show_ui=False, raw_dispatch=fake_board.dispatch_eboard)
        )
        driver.write_position(START_FEN)
        driver.connect_evo(f"127.0.0.1:{port}")

        try:
            # At start position (synced), Guided Replay proactively lights e2 (52) -> e4 (36)!
            self.assertTrue(
                self._spin_until(
                    lambda: "led 52 true 0 140 255" in received_cmds
                    and "led 36 true 0 210 70" in received_cmds
                ),
                f"Expected proactive e2->e4 LEDs, got {received_cmds}",
            )

            # User plays e2e4 on board -> auto-advances via GO_FORWARD and immediately lights e7 (12) -> e5 (28)!
            received_cmds.clear()
            client_socks[0].sendTextMessage(AFTER_E4_PLACEMENT)
            self.assertTrue(
                self._spin_until(
                    lambda: nav_calls == [GO_FORWARD]
                    and "led 12 true 0 140 255" in received_cmds
                    and "led 28 true 0 210 70" in received_cmds
                ),
                f"Expected GO_FORWARD + e7->e5 LEDs, got nav={nav_calls}, cmds={received_cmds}",
            )

            # User plays e7e5 on board -> reaches end of game and turns LEDs off!
            received_cmds.clear()
            client_socks[0].sendTextMessage(AFTER_E4_E5_PLACEMENT)
            self.assertTrue(
                self._spin_until(lambda: nav_calls == [GO_FORWARD, GO_FORWARD] and "led off" in received_cmds),
                f"Expected end-of-game led off, got nav={nav_calls}, cmds={received_cmds}",
            )

            # Physical takeback -> steps backward via GO_BACK and re-lights e7->e5!
            received_cmds.clear()
            client_socks[0].sendTextMessage(AFTER_E4_PLACEMENT)
            self.assertTrue(
                self._spin_until(
                    lambda: nav_calls == [GO_FORWARD, GO_FORWARD, GO_BACK]
                    and "led 12 true 0 140 255" in received_cmds
                ),
                f"Expected GO_BACK + re-lit e7->e5, got nav={nav_calls}, cmds={received_cmds}",
            )
        finally:
            driver.deactivate()
            server.close()


class TestNativeEboardApiParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_factory_and_public_api_parity_with_eboard(self):
        import builtins
        from types import SimpleNamespace
        import Code
        from Code.Board import Eboard
        from Code.Board.NativeEboard import NATIVE_BOARD_CHESSNUT, NATIVE_BOARD_EVO
        from Code.Board.NativeEboard.eboard import NativeEboard

        prev_tr = getattr(builtins, "_", None)
        builtins._ = lambda s: s
        prev_cfg = getattr(Code, "configuration", None)
        prev_mw = getattr(Code, "main_window", None)
        try:
            Code.main_window = None
            Code.configuration = SimpleNamespace(
                x_digital_board="Chessnut",
                x_digital_board_version=0,
                read_variables=lambda _k: {},
                write_variables=lambda _k, _v: None,
            )

            # Standard boards still get the untouched Eboard class
            std = Eboard.create_eboard()
            self.assertIsInstance(std, Eboard.Eboard)
            self.assertNotIsInstance(std, NativeEboard)

            # Opt-in native boards get standalone NativeEboard
            for native_name in (NATIVE_BOARD_EVO, NATIVE_BOARD_CHESSNUT):
                Code.configuration.x_digital_board = native_name
                nat = Eboard.create_eboard()
                self.assertIsInstance(nat, NativeEboard)

                for attr in (
                    "name",
                    "driver",
                    "setup",
                    "fen_eboard",
                    "dispatch",
                    "allowHumanTB",
                    "working_time",
                    "side_takeback",
                ):
                    self.assertTrue(hasattr(nat, attr), f"Missing attribute: {attr}")

                for method in (
                    "is_working",
                    "set_working",
                    "envia",
                    "set_position",
                    "activate",
                    "deactivate",
                    "show_dialog",
                    "write_debug",
                    "write_position",
                    "writeClocks",
                    "icon_eboard",
                    "combo",
                ):
                    self.assertTrue(callable(getattr(nat, method, None)), f"Missing method: {method}")

                events = []
                self.assertTrue(nat.activate(lambda q, d: events.append((q, d)) or 1))
                self.assertIsNotNone(nat.driver)
                nat.write_position(START_FEN)
                self.assertEqual(nat.fen_eboard, START_FEN)
                self.assertTrue(nat.deactivate())
                self.assertIsNone(nat.driver)
        finally:
            Code.configuration = prev_cfg
            Code.main_window = prev_mw
            if prev_tr is None:
                delattr(builtins, "_")
            else:
                builtins._ = prev_tr


if __name__ == "__main__":
    unittest.main()
