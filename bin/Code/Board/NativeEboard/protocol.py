"""Pure-Python wire protocol codecs for Chessnut e-boards.

Zero Qt or OS dependencies so every codec can be unit-tested headlessly.
"""

from __future__ import annotations

from typing import Iterable, Mapping
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Chessnut Evo WebSocket protocol (Chessnut Socket app, default port 8888)
# ---------------------------------------------------------------------------

DEFAULT_EVO_WS_PORT = 8888

RgbColor = tuple[int, int, int]

# Color-coded RGB palette for Chessnut Evo's 64 per-square LEDs
EVO_LED_GUIDE_FROM: RgbColor = (0, 140, 255)   # Sky blue origin square
EVO_LED_GUIDE_TO: RgbColor = (0, 210, 70)      # Emerald green target square
EVO_LED_MISMATCH: RgbColor = (255, 75, 0)      # Warm amber/orange mismatch
EVO_LED_HINT: RgbColor = (235, 195, 0)         # Gold hint / takeback cue

_VALID_PIECES = frozenset("PNBRQKpnbrqk")


def is_loopback_host(hostname: str) -> bool:
    h = hostname.strip().lower().strip("[]")
    if h in ("localhost", "::1", "127.0.0.1") or h.endswith(".localhost"):
        return True
    parts = h.split(".")
    return len(parts) == 4 and parts[0] == "127" and all(p.isdigit() for p in parts)


def normalize_evo_ws_url(raw_input: str) -> str:
    """Normalize a user-supplied Evo address into a valid ws:// or wss:// URL.

    Accepts bare IPs/hosts ("192.168.1.50", "192.168.1.50:8888") or full URLs.
    """
    trimmed = raw_input.strip()
    if not trimmed:
        raise ValueError("Enter the Chessnut Evo IP address shown on the Chessnut Socket screen.")

    if "://" in trimmed:
        with_scheme = trimmed
    else:
        with_scheme = f"ws://{trimmed}"

    parsed = urlparse(with_scheme)
    if parsed.scheme not in ("ws", "wss"):
        raise ValueError(f"Unsupported protocol '{parsed.scheme}' for Chessnut Evo. Use ws:// or wss://.")
    if not parsed.hostname:
        raise ValueError(
            f"Invalid Chessnut Evo WebSocket address '{trimmed}'. Expected e.g. 192.168.1.50 or ws://192.168.1.50:8888."
        )

    # Preserve IPv6 brackets and explicit ports; default ws:// to port 8888
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    port = parsed.port
    if port is None and parsed.scheme == "ws":
        port = DEFAULT_EVO_WS_PORT

    netloc = f"{host}:{port}" if port is not None else host
    path = parsed.path or ""
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{netloc}{path}{query}"


def parse_evo_placement(raw: str, flipped: bool = False) -> str | None:
    """Parse an Evo FEN text frame into canonical 8-rank FEN piece placement.

    When `flipped` is True (physical board rotated 180° so Black is nearest),
    reverses the 64 squares so physical a8 maps to logical h1.
    """
    trimmed = raw.strip()
    if not trimmed:
        return None
    placement = trimmed.split()[0]
    ranks = placement.split("/")
    if len(ranks) != 8:
        return None

    squares: list[str] = []
    for rank in ranks:
        file_count = 0
        for ch in rank:
            if "1" <= ch <= "8":
                n = ord(ch) - 48
                file_count += n
                squares.extend([""] * n)
            elif ch in _VALID_PIECES:
                file_count += 1
                squares.append(ch)
            else:
                return None
        if file_count != 8:
            return None

    if len(squares) != 64:
        return None

    out_ranks: list[str] = []
    for r in range(8):
        rank_chars: list[str] = []
        empty = 0
        for f in range(8):
            idx = r * 8 + f
            piece = squares[63 - idx if flipped else idx]
            if not piece:
                empty += 1
            else:
                if empty:
                    rank_chars.append(str(empty))
                    empty = 0
                rank_chars.append(piece)
        if empty:
            rank_chars.append(str(empty))
        out_ranks.append("".join(rank_chars))
    return "/".join(out_ranks)


def encode_evo_led_index(square: str, flipped: bool = False) -> int | None:
    """Map algebraic square ('e2') to Chessnut Evo LED index (0..63, a8=0..h1=63)."""
    if len(square) != 2:
        return None
    file_idx = ord(square[0]) - 97  # 0 (a) .. 7 (h)
    rank_idx = ord(square[1]) - 49  # 0 (rank 1) .. 7 (rank 8)
    if not (0 <= file_idx <= 7 and 0 <= rank_idx <= 7):
        return None
    normal_idx = (7 - rank_idx) * 8 + file_idx
    return 63 - normal_idx if flipped else normal_idx


def _rgb_key(rgb: RgbColor) -> str:
    return f"{rgb[0]} {rgb[1]} {rgb[2]}"


def build_evo_led_target_map(
    squares: Iterable[str],
    flipped: bool = False,
    tone: str = "mismatch",
) -> dict[int, str]:
    """Map physical Evo LED indices to 'R G B' strings for semantic tone.

    For tone='guide' with 2 squares [from, to], origin lights sky-blue and
    destination lights emerald-green.
    """
    sq_list = list(squares)
    target: dict[int, str] = {}
    for i, sq in enumerate(sq_list):
        idx = encode_evo_led_index(sq, flipped)
        if idx is None:
            continue
        if tone == "guide":
            color = EVO_LED_GUIDE_FROM if (len(sq_list) == 2 and i == 0) else EVO_LED_GUIDE_TO
        elif tone == "hint":
            color = EVO_LED_HINT
        else:
            color = EVO_LED_MISMATCH
        target[idx] = _rgb_key(color)
    return target


def build_evo_led_commands(
    prev_colors: Mapping[int, str],
    next_colors: Mapping[int, str],
) -> list[str]:
    """Build minimal Chessnut Evo LED commands to transition prev_colors -> next_colors."""
    if not next_colors:
        return ["led off"]

    to_turn_off = sum(1 for idx in prev_colors if idx not in next_colors)
    cmds: list[str] = []
    if to_turn_off > len(next_colors) + 4:
        cmds.append("led off")
        for idx, color in next_colors.items():
            cmds.append(f"led {idx} true {color}")
        return cmds

    for idx in prev_colors:
        if idx not in next_colors:
            cmds.append(f"led {idx} false 0 0 0")
    for idx, color in next_colors.items():
        if prev_colors.get(idx) != color:
            cmds.append(f"led {idx} true {color}")
    return cmds


# ---------------------------------------------------------------------------
# Chessnut EasyLink protocol (Pro / Air / Air+ / Go over USB HID & BLE)
# ---------------------------------------------------------------------------

CHESSNUT_USB_VENDOR_ID = 0x2D80

# GATT UUIDs
CHESSNUT_FEN_SERVICE_UUID = "1b7e8261-2877-41c3-b46e-cf057c562023"
CHESSNUT_FEN_CHAR_UUID = "1b7e8262-2877-41c3-b46e-cf057c562023"
CHESSNUT_OP_SERVICE_UUID = "1b7e8271-2877-41c3-b46e-cf057c562023"
CHESSNUT_OP_WRITE_CHAR_UUID = "1b7e8272-2877-41c3-b46e-cf057c562023"
CHESSNUT_OP_NOTIFY_CHAR_UUID = "1b7e8273-2877-41c3-b46e-cf057c562023"

CMD_REALTIME_MODE = bytes([0x21, 0x01, 0x00])
CMD_BATTERY_QUERY = bytes([0x29, 0x01, 0x00])

# Piece nibble lookup (Chessnut EasyLink specification)
_PIECE_BY_NIBBLE = (
    "",   # 0x0 empty
    "q",  # 0x1 black queen
    "k",  # 0x2 black king
    "b",  # 0x3 black bishop
    "p",  # 0x4 black pawn
    "n",  # 0x5 black knight
    "R",  # 0x6 white rook
    "P",  # 0x7 white pawn
    "r",  # 0x8 black rook
    "B",  # 0x9 white bishop
    "N",  # 0xA white knight
    "Q",  # 0xB white queen
    "K",  # 0xC white king
)


def decode_chessnut_placement(board_bytes: bytes | bytearray | memoryview, flipped: bool = False) -> str | None:
    """Decode Chessnut's 32-byte packed piece state into canonical FEN placement.

    Wire order is h8, g8, ..., a8, h7, ..., a1 (low nibble first, high nibble second).
    """
    if len(board_bytes) < 32:
        return None

    wire_squares: list[str] = [""] * 64
    for i in range(32):
        b = board_bytes[i]
        lo = b & 0x0F
        hi = (b >> 4) & 0x0F
        wire_squares[i * 2] = _PIECE_BY_NIBBLE[lo] if lo < len(_PIECE_BY_NIBBLE) else ""
        wire_squares[i * 2 + 1] = _PIECE_BY_NIBBLE[hi] if hi < len(_PIECE_BY_NIBBLE) else ""

    ranks: list[str] = []
    for r in range(8):
        rank_chars: list[str] = []
        empty = 0
        for f in range(8):
            wire_idx = (7 - r) * 8 + f if flipped else r * 8 + (7 - f)
            piece = wire_squares[wire_idx]
            if not piece:
                empty += 1
            else:
                if empty:
                    rank_chars.append(str(empty))
                    empty = 0
                rank_chars.append(piece)
        if empty:
            rank_chars.append(str(empty))
        ranks.append("".join(rank_chars))
    return "/".join(ranks)


def encode_chessnut_leds(squares: Iterable[str], flipped: bool = False) -> bytes:
    """Encode algebraic squares into Chessnut's 10-byte LED command:
    [0x0A, 0x08, R8, R7, R6, R5, R4, R3, R2, R1] (a=bit7 .. h=bit0).
    """
    pkt = bytearray(10)
    pkt[0] = 0x0A
    pkt[1] = 0x08
    for sq in squares:
        if len(sq) != 2:
            continue
        file_idx = ord(sq[0]) - 97  # 0 (a) .. 7 (h)
        rank_idx = ord(sq[1]) - 49  # 0 (rank 1) .. 7 (rank 8)
        if not (0 <= file_idx <= 7 and 0 <= rank_idx <= 7):
            continue
        phys_row = rank_idx if flipped else 7 - rank_idx
        phys_file = 7 - file_idx if flipped else file_idx
        pkt[2 + phys_row] |= 1 << (7 - phys_file)
    return bytes(pkt)


def extract_chessnut_board_slice(data: bytes | bytearray, report_id: int = 0) -> bytes | None:
    """Extract the 32-byte board state slice from a raw Chessnut BLE or USB HID packet."""
    if report_id == 0x01 and len(data) >= 33 and data[0] in (0x3D, 0x24):
        return bytes(data[1:33])
    if len(data) >= 34 and data[0] == 0x01 and data[1] in (0x3D, 0x24):
        return bytes(data[2:34])
    return None


def parse_chessnut_battery(data: bytes | bytearray, report_id: int = 0) -> tuple[int, bool] | None:
    """Parse a 0x2A battery packet -> (battery_pct, is_charging) or None."""
    if report_id == 0x2A and len(data) >= 3 and data[0] == 0x02:
        raw_level = data[1]
        extra = data[2]
    elif len(data) >= 4 and data[0] == 0x2A and data[1] == 0x02:
        raw_level = data[2]
        extra = data[3]
    else:
        return None
    charging = bool(raw_level & 0x80) or (extra != 0)
    pct = max(0, min(100, raw_level & 0x7F))
    return (pct, charging)


def parse_hid_report_ids(descriptor: bytes | bytearray) -> set[int]:
    """Scan a raw USB HID report descriptor and return all declared Report IDs (0x85)."""
    return set(parse_hid_output_report_lengths(descriptor).keys()) | _scan_all_report_ids(descriptor)


def _scan_all_report_ids(descriptor: bytes | bytearray) -> set[int]:
    ids: set[int] = set()
    i = 0
    n = len(descriptor)
    while i < n:
        prefix = descriptor[i]
        if prefix == 0xFE:
            if i + 1 >= n:
                break
            i += 3 + descriptor[i + 1]
            continue
        size_code = prefix & 0x03
        data_len = 4 if size_code == 3 else size_code
        if (prefix & 0xFC) == 0x84 and data_len >= 1 and i + 1 < n:
            ids.add(descriptor[i + 1])
        i += 1 + data_len
    return ids


def parse_hid_output_report_lengths(descriptor: bytes | bytearray) -> dict[int, int]:
    """Return {report_id: output_payload_bytes} from a raw USB HID report descriptor."""
    bits_by_id: dict[int, int] = {}
    report_size = 0
    report_count = 0
    report_id = 0
    i = 0
    n = len(descriptor)
    while i < n:
        prefix = descriptor[i]
        if prefix == 0xFE:
            if i + 1 >= n:
                break
            i += 3 + descriptor[i + 1]
            continue
        size_code = prefix & 0x03
        data_len = 4 if size_code == 3 else size_code
        val = 0
        if i + 1 + data_len <= n:
            for b_idx in range(data_len):
                val |= descriptor[i + 1 + b_idx] << (8 * b_idx)
        tag_type = prefix & 0xFC
        if tag_type == 0x74:  # Global: Report Size
            report_size = val
        elif tag_type == 0x94:  # Global: Report Count
            report_count = val
        elif tag_type == 0x84:  # Global: Report ID
            report_id = val
        elif tag_type == 0x90:  # Main: Output
            bits_by_id[report_id] = bits_by_id.get(report_id, 0) + report_size * report_count
        i += 1 + data_len
    return {rid: (bits + 7) // 8 for rid, bits in bits_by_id.items() if bits > 0}


def format_hidraw_output_packet(
    cmd: bytes,
    report_ids: set[int],
    output_lengths: Mapping[int, int] | None = None,
) -> bytes:
    """Format a Chessnut EasyLink command for Linux hidraw / hidapi write().

    If the HID descriptor declares a numbered report ID matching cmd[0], write
    cmd[0] as the report ID followed by its payload (zero-padded to the declared
    output report length if larger). Otherwise prepend report ID 0x00.
    """
    if not cmd:
        return b""
    lengths = output_lengths or {}
    if cmd[0] in report_ids or cmd[0] in lengths:
        expected = lengths.get(cmd[0], 0)
        body = cmd[1:]
        if expected > len(body):
            body = body + bytes(expected - len(body))
        return bytes([cmd[0]]) + body
    expected0 = lengths.get(0, 0)
    body0 = cmd
    if expected0 > len(body0):
        body0 = body0 + bytes(expected0 - len(body0))
    return bytes([0x00]) + body0

