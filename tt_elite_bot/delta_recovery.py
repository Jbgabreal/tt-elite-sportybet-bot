"""Model A full-loss-recovery staking for the ``delta`` strategy profile.

Formula on step ``k`` (1-indexed) with cumulative lost stakes ``L`` in the
current losing cycle and combined 2-fold ``odds``:

    raw_stake = (L + k * base_target_ngn) / (odds - 1.0)
    stake = ceil(raw_stake / 100) * 100   # nearest ₦100 up; min ₦100

State transitions on confirmed settlement (idempotent per ticket):
  - win  → step=1, cycle_lost=0
  - loss → cycle_lost += stake, step += 1
  - void / cancelled / push → unchanged
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_DELTA_BASE_TARGET_NGN = 2500.0
META_STEP = "delta_recovery_step"
META_CYCLE_LOST = "delta_cycle_lost_ngn"
META_BASE_TARGET = "delta_base_target_ngn"
META_PROCESSED = "delta_processed_ticket_ids"
META_OWNED = "delta_owned_ticket_ids"


@dataclass(frozen=True)
class DeltaRecoveryState:
    step: int = 1
    cycle_lost_ngn: float = 0.0
    base_target_ngn: float = DEFAULT_DELTA_BASE_TARGET_NGN

    def as_dict(self) -> dict[str, float | int]:
        return {
            "step": int(self.step),
            "cycle_lost_ngn": float(self.cycle_lost_ngn),
            "base_target_ngn": float(self.base_target_ngn),
        }


def ceil_stake_to_100(raw_ngn: float) -> float:
    """Round a stake UP to the nearest ₦100 (minimum ₦100 when raw > 0)."""
    if raw_ngn is None or raw_ngn <= 0:
        return 0.0
    quantized = round(float(raw_ngn), 2)
    if quantized <= 0:
        return 0.0
    return float(max(100.0, math.ceil(quantized / 100.0) * 100.0))


def compute_delta_stake_ngn(
    *,
    step: int,
    cycle_lost_ngn: float,
    base_target_ngn: float,
    odds: float,
) -> float:
    """Model A stake for a 2-fold with combined ``odds``."""
    k = max(1, int(step or 1))
    lost = max(0.0, float(cycle_lost_ngn or 0.0))
    base = float(base_target_ngn or DEFAULT_DELTA_BASE_TARGET_NGN)
    if base <= 0:
        base = DEFAULT_DELTA_BASE_TARGET_NGN
    o = float(odds or 0.0)
    if o <= 1.0:
        return 0.0
    raw = (lost + k * base) / (o - 1.0)
    return ceil_stake_to_100(raw)


def transition_delta_state(
    state: DeltaRecoveryState,
    *,
    result: str,
    stake_ngn: float,
) -> DeltaRecoveryState:
    """Apply a confirmed settlement to recovery state (not idempotent by itself)."""
    outcome = (result or "").strip().lower()
    if outcome in {"void", "cancelled", "canceled", "push", "cashout"}:
        return state
    if outcome == "win":
        return DeltaRecoveryState(
            step=1,
            cycle_lost_ngn=0.0,
            base_target_ngn=state.base_target_ngn,
        )
    if outcome == "loss":
        return DeltaRecoveryState(
            step=max(1, int(state.step)) + 1,
            cycle_lost_ngn=float(state.cycle_lost_ngn) + max(0.0, float(stake_ngn or 0.0)),
            base_target_ngn=state.base_target_ngn,
        )
    # Unknown / ambiguous — fail closed (no change).
    return state


def _parse_id_list(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        tid = str(item or "").strip()
        if tid and tid not in out:
            out.append(tid)
    return out


class DeltaRecoveryStore:
    """Per-customer SQLite meta helpers for delta recovery state."""

    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger

    def get_state(self) -> DeltaRecoveryState:
        try:
            step = int(self.ledger.get_meta(META_STEP, "1") or "1")
        except (TypeError, ValueError):
            step = 1
        try:
            lost = float(self.ledger.get_meta(META_CYCLE_LOST, "0") or "0")
        except (TypeError, ValueError):
            lost = 0.0
        try:
            base = float(
                self.ledger.get_meta(
                    META_BASE_TARGET, str(DEFAULT_DELTA_BASE_TARGET_NGN)
                )
                or DEFAULT_DELTA_BASE_TARGET_NGN
            )
        except (TypeError, ValueError):
            base = DEFAULT_DELTA_BASE_TARGET_NGN
        if base <= 0:
            base = DEFAULT_DELTA_BASE_TARGET_NGN
        return DeltaRecoveryState(
            step=max(1, step),
            cycle_lost_ngn=max(0.0, lost),
            base_target_ngn=base,
        )

    def set_state(self, state: DeltaRecoveryState) -> None:
        self.ledger.set_meta(META_STEP, str(max(1, int(state.step))))
        self.ledger.set_meta(
            META_CYCLE_LOST, f"{max(0.0, float(state.cycle_lost_ngn)):.4f}"
        )
        base = float(state.base_target_ngn or DEFAULT_DELTA_BASE_TARGET_NGN)
        if base <= 0:
            base = DEFAULT_DELTA_BASE_TARGET_NGN
        self.ledger.set_meta(META_BASE_TARGET, f"{base:.4f}")

    def reset(self, *, base_target_ngn: Optional[float] = None) -> DeltaRecoveryState:
        current = self.get_state()
        base = (
            float(base_target_ngn)
            if base_target_ngn is not None and float(base_target_ngn) > 0
            else current.base_target_ngn
        )
        state = DeltaRecoveryState(
            step=1, cycle_lost_ngn=0.0, base_target_ngn=base
        )
        self.set_state(state)
        return state

    def set_base_target(self, base_target_ngn: float) -> DeltaRecoveryState:
        state = self.get_state()
        base = float(base_target_ngn or DEFAULT_DELTA_BASE_TARGET_NGN)
        if base <= 0:
            base = DEFAULT_DELTA_BASE_TARGET_NGN
        updated = DeltaRecoveryState(
            step=state.step,
            cycle_lost_ngn=state.cycle_lost_ngn,
            base_target_ngn=base,
        )
        self.set_state(updated)
        return updated

    def _id_list(self, key: str) -> list[str]:
        return _parse_id_list(self.ledger.get_meta(key, "[]"))

    def _save_id_list(self, key: str, ids: list[str]) -> None:
        # Cap growth so meta stays small; keep most recent ids.
        trimmed = ids[-500:]
        self.ledger.set_meta(key, json.dumps(trimmed))

    def mark_owned_ticket(self, ticket_id: str) -> None:
        tid = str(ticket_id or "").strip()
        if not tid:
            return
        owned = self._id_list(META_OWNED)
        if tid not in owned:
            owned.append(tid)
            self._save_id_list(META_OWNED, owned)

    def get_owned_ticket_ids(self) -> list[str]:
        """Return Delta-owned ticket ids recorded in ``META_OWNED``."""
        return self._id_list(META_OWNED)

    def is_owned_ticket(self, ticket_id: str) -> bool:
        tid = str(ticket_id or "").strip()
        return bool(tid) and tid in self.get_owned_ticket_ids()

    def has_open_owned_tickets(
        self,
        *,
        modes: Optional[set[str] | frozenset[str] | list[str] | tuple[str, ...]] = None,
        limit: int = 500,
    ) -> bool:
        """
        True when at least one Delta-owned ticket for this customer is still
        ``status == "open"``.

        When ``modes`` is set, only tickets whose ``mode`` is in that set
        count (e.g. ``{"live"}`` for live sequential gating;
        ``{"dry_run", "paper"}`` for dry-run / paper ownership checks).
        Pre-Delta / non-Delta open rows are ignored because they are not in
        ``META_OWNED``.
        """
        owned = set(self.get_owned_ticket_ids())
        if not owned:
            return False
        mode_filter: Optional[set[str]] = None
        if modes is not None:
            mode_filter = {
                str(m).strip().lower() for m in modes if str(m or "").strip()
            }
            if not mode_filter:
                mode_filter = None
        for row in self.ledger.list_tickets(limit=limit):
            tid = str(row.get("ticket_id") or "").strip()
            if not tid or tid not in owned:
                continue
            if str(row.get("status") or "").lower() != "open":
                continue
            if mode_filter is not None:
                mode = str(row.get("mode") or "dry_run").strip().lower() or "dry_run"
                if mode not in mode_filter:
                    continue
            return True
        return False

    def is_processed(self, ticket_id: str) -> bool:
        tid = str(ticket_id or "").strip()
        return bool(tid) and tid in self._id_list(META_PROCESSED)

    def apply_settlement(
        self,
        *,
        ticket_id: str,
        result: str,
        stake_ngn: float,
        require_owned: bool = True,
    ) -> tuple[bool, DeltaRecoveryState]:
        """
        Idempotently apply a confirmed settlement to recovery state.

        Returns ``(applied, state)``. Ambiguous / unknown results are ignored
        (fail closed). When ``require_owned`` is True, only tickets previously
        marked as delta-owned are applied.
        """
        tid = str(ticket_id or "").strip()
        state = self.get_state()
        if not tid:
            return False, state
        if require_owned and not self.is_owned_ticket(tid):
            return False, state
        if self.is_processed(tid):
            return False, state
        outcome = (result or "").strip().lower()
        if outcome not in {"win", "loss", "void", "cancelled", "canceled", "push", "cashout"}:
            return False, state
        new_state = transition_delta_state(
            state, result=outcome, stake_ngn=stake_ngn
        )
        self.set_state(new_state)
        processed = self._id_list(META_PROCESSED)
        if tid not in processed:
            processed.append(tid)
            self._save_id_list(META_PROCESSED, processed)
        return True, new_state
