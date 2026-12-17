"""Physical-to-logical chess position reconciler powered by FasterCode.

Detects legal moves (including captures, castling, en passant, and all four
promotions), physical takebacks, castling rook-first deferral, and exact
mismatched squares for LED guidance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import FasterCode

_CASTLING_ROOK_DESTS = {
    "h1": "f1",
    "a1": "d1",
    "h8": "f8",
    "a8": "d8",
}

_CASTLING_KING_BY_ROOK = {
    "h1": ("e1", "e1g1"),
    "a1": ("e1", "e1c1"),
    "h8": ("e8", "e8g8"),
    "a8": ("e8", "e8c8"),
}


@dataclass(frozen=True)
class ReconcileResult:
    kind: Literal["synced", "move", "takeback", "mismatch"]
    uci: str = ""
    side: Literal["white", "black", ""] = ""
    diff_squares: tuple[str, ...] = field(default_factory=tuple)


def extract_placement(fen: str) -> str:
    """Return just the 8-rank piece-placement field of a FEN string."""
    parts = fen.strip().split()
    return parts[0] if parts else ""


def extract_side_to_move(fen: str) -> Literal["white", "black"]:
    parts = fen.strip().split()
    if len(parts) >= 2 and parts[1] == "b":
        return "black"
    return "white"


def expand_placement(placement: str) -> list[str] | None:
    """Expand FEN placement into a 64-element list ordered a8..h8, ..., a1..h1."""
    ranks = placement.split("/")
    if len(ranks) != 8:
        return None
    cells: list[str] = []
    for rank in ranks:
        for ch in rank:
            if "1" <= ch <= "8":
                cells.extend([""] * (ord(ch) - 48))
            else:
                cells.append(ch)
    return cells if len(cells) == 64 else None


def diff_placements(board_placement: str, screen_placement: str) -> list[str]:
    """Return algebraic squares where board_placement differs from screen_placement."""
    a = expand_placement(board_placement)
    b = expand_placement(screen_placement)
    if a is None or b is None:
        return []
    diffs: list[str] = []
    for r in range(8):
        rank_num = 8 - r
        for f in range(8):
            idx = r * 8 + f
            if a[idx] != b[idx]:
                diffs.append(f"{chr(97 + f)}{rank_num}")
    return diffs


def _legal_move_transitions(fen: str) -> list[tuple[str, str]]:
    """Return [(uci, result_placement), ...] for all legal moves from `fen`.

    Preserves FasterCode's global state so concurrent desktop callers are unaffected.
    """
    saved_fen = FasterCode.get_fen()
    transitions: list[tuple[str, str]] = []
    try:
        if FasterCode.set_fen(fen) == 0:
            return []
        exmoves = FasterCode.get_exmoves()
        for mv in exmoves:
            uci = mv.move()
            FasterCode.set_fen(fen)
            if FasterCode.make_move(uci):
                transitions.append((uci, extract_placement(FasterCode.get_fen())))
    finally:
        if saved_fen:
            FasterCode.set_fen(saved_fen)
    return transitions


def find_connecting_move(from_fen: str, to_fen: str) -> str | None:
    """If `to_fen` is reachable by one legal move from `from_fen`, return its UCI."""
    target_placement = extract_placement(to_fen)
    if not target_placement or target_placement == extract_placement(from_fen):
        return None
    for uci, res_placement in _legal_move_transitions(from_fen):
        if res_placement == target_placement:
            return uci
    return None


def move_hint_squares(uci: str) -> list[str]:
    """Return [from_sq, to_sq] for a standard UCI move."""
    if not uci or len(uci) < 4 or uci == "0000":
        return []
    return [uci[:2], uci[2:4]]


def is_potential_castle_rook_move(current_fen: str, uci: str) -> bool:
    """True when `uci` moves a rook to its castling destination while castling
    with that rook is legal (prevents premature commit when player moves rook first).
    """
    if len(uci) < 4:
        return False
    orig, dest = uci[:2], uci[2:4]
    if _CASTLING_ROOK_DESTS.get(orig) != dest:
        return False
    _, castle_uci = _CASTLING_KING_BY_ROOK[orig]

    saved_fen = FasterCode.get_fen()
    try:
        if FasterCode.set_fen(current_fen) == 0:
            return False
        return any(mv.move() == castle_uci for mv in FasterCode.get_exmoves())
    finally:
        if saved_fen:
            FasterCode.set_fen(saved_fen)


def reconcile_board_placement(
    board_placement: str,
    current_fen: str,
    parent_fen: str | None = None,
) -> ReconcileResult:
    """Compare physical board placement against screen `current_fen` (and optional `parent_fen`)."""
    screen_placement = extract_placement(current_fen)
    if board_placement == screen_placement:
        return ReconcileResult(kind="synced")

    side = extract_side_to_move(current_fen)
    for uci, res_placement in _legal_move_transitions(current_fen):
        if res_placement == board_placement:
            return ReconcileResult(kind="move", uci=uci, side=side)

    if parent_fen and board_placement == extract_placement(parent_fen):
        parent_side = extract_side_to_move(parent_fen)
        return ReconcileResult(kind="takeback", side=parent_side)

    return ReconcileResult(
        kind="mismatch",
        diff_squares=tuple(diff_placements(board_placement, screen_placement)),
    )
