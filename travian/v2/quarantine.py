"""Step 4 QuarantineHandler: single owner of v2-red-sword, v2-yellow-sword, and 死羊復活.

Responsibilities:
  - Oasis red/yellow -> hand back to ListOrganizer for clearing + immediate activate + send.
  - Natars red/yellow -> hand to DiscoveryScouter (defense scout) + Demolisher.
  - Real player red/yellow -> atomic move to 死羊復活 (inactive), AND pull ALL other villages
    owned by that same player across ALL raiding villages into 死羊復活 (Decision #2; Natars excluded).
  - Same-cycle cleanup: if any row in its owned holding/quarantine lists is ever active,
    deactivate it immediately right after Start all (Peter 12:07).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from travian.v2.models import PlannedRow, TargetRecord
from travian.v2.write_gateway import WriteGateway, WriteResult


@dataclass
class QuarantineDecision:
    xy: str
    disposition: str  # "oasis_requeue_clear" | "natars_rescout_demolish" | "player_revived"
    moved_extra_xys: list[str] = field(default_factory=list)
    write_results: list[WriteResult] = field(default_factory=list)


class QuarantineHandler:
    """Single owner of Step 4 quarantine disposition and 死羊復活."""

    def __init__(self, gateway: WriteGateway) -> None:
        self.gateway = gateway

    def process_quarantine_row(
        self,
        *,
        row: PlannedRow,
        src_list: str,
        targets: dict[str, TargetRecord],
        all_active_slots_by_player: dict[int, list[tuple[str, str]]] | None = None,
        revived_list_name: str = "死羊復活",
    ) -> QuarantineDecision:
        """Process one red/yellow sword row from quarantine."""
        if row.is_oasis:
            # Oasis does NOT enter observation or 死羊復活; hand back to ListOrganizer for clearing
            return QuarantineDecision(xy=row.xy, disposition="oasis_requeue_clear")

        tgt = targets.get(row.xy)
        is_natars = row.is_natars or (tgt is not None and tgt.is_natars)
        if is_natars:
            # Natars always stay dead farms -> rescout + demolish
            return QuarantineDecision(xy=row.xy, disposition="natars_rescout_demolish")

        # Real player -> atomic move to 死羊復活 (inactive)
        results: list[WriteResult] = []
        r1 = self.gateway.atomic_move_slot(
            "QuarantineHandler",
            src_list=src_list,
            dst_list=revived_list_name,
            xy=row.xy,
            require_inactive=True,
        )
        results.append(r1)

        # Peter Decision #2: also move all other villages of this real player across all raiding villages
        extra_moved: list[str] = []
        pid = row.player_id if row.player_id is not None else (tgt.player_id if tgt else None)
        if pid is not None and all_active_slots_by_player:
            for other_list, other_xy in all_active_slots_by_player.get(pid, []):
                if other_xy == row.xy:
                    continue
                other_tgt = targets.get(other_xy)
                if other_tgt is not None and other_tgt.is_natars:
                    continue
                ro = self.gateway.atomic_move_slot(
                    "QuarantineHandler",
                    src_list=other_list,
                    dst_list=revived_list_name,
                    xy=other_xy,
                    require_inactive=True,
                )
                results.append(ro)
                if ro.ok:
                    extra_moved.append(other_xy)

        return QuarantineDecision(
            xy=row.xy,
            disposition="player_revived",
            moved_extra_xys=extra_moved,
            write_results=results,
        )

    def cleanup_unexpected_active_rows(self, holding_lists: dict[str, list[dict]]) -> list[WriteResult]:
        """Same-cycle cleanup right after Start all if any row in QuarantineHandler lists is active."""
        results: list[WriteResult] = []
        for lname, rows in holding_lists.items():
            for sl in rows:
                if sl.get("active"):
                    res = self.gateway.set_slot_active(
                        "QuarantineHandler",
                        list_name=lname,
                        xy=sl["xy"],
                        active=False,
                    )
                    results.append(res)
        return results
