"""Steps 4/5/6 Demolisher: single owner of automatic wall + residence/palace demolition.

Rules:
  - Only demolishes targets confirmed has_def == 0, non-ASI, non-KOALA.
  - Skips Natars capital palaces (cannot be demolished in Travian).
  - Demolishes BOTH wall (rams) and residence/palace (catapults) when present.
  - Once wall == 0 and residence/palace == 0, hands target to ListOrganizer -> 觀察效率羊單.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from travian.v2.models import TargetRecord, VillageState
from travian.v2.rules import is_asi, is_koala
from travian.v2.write_gateway import WriteGateway, WriteResult


@dataclass
class DemolishPlan:
    xy: str
    action: str  # "send_demolish" | "skip_koala" | "skip_asi" | "skip_has_defenders" | "skip_capital_palace" | "ready_for_observation"
    rams: int = 0
    catas: int = 0
    target_building: str = ""
    write_result: WriteResult | None = None


class Demolisher:
    """Single owner of dead-farm & Natars demolition."""

    def __init__(self, gateway: WriteGateway) -> None:
        self.gateway = gateway

    def plan_and_dispatch(
        self,
        *,
        source_village: VillageState,
        target: TargetRecord,
        is_capital_palace: bool = False,
    ) -> DemolishPlan:
        if is_asi(target):
            return DemolishPlan(xy=target.xy, action="skip_asi")
        if is_koala(target):
            return DemolishPlan(xy=target.xy, action="skip_koala")
        if target.has_def is None or target.has_def > 0:
            return DemolishPlan(xy=target.xy, action="skip_has_defenders")

        wall = int(target.wall or 0)
        res = int(target.res or 0)
        pal = int(target.pal or 0)

        if pal > 0 and is_capital_palace and wall == 0 and res == 0:
            return DemolishPlan(xy=target.xy, action="skip_capital_palace")

        demolishable_pal = 0 if is_capital_palace else pal
        if wall == 0 and res == 0 and demolishable_pal == 0:
            return DemolishPlan(xy=target.xy, action="ready_for_observation")

        rams = max(0, wall * 5) if wall > 0 else 0
        rp_lvl = max(res, demolishable_pal)
        catas = max(0, rp_lvl * 6) if rp_lvl > 0 else 0
        bldg = "residence" if res > 0 else ("palace" if demolishable_pal > 0 else "wall")

        wr = self.gateway.send_demolish(
            "Demolisher",
            source_village=source_village,
            target=target,
            target_building=bldg,
            rams=rams,
            catas=catas,
        )
        return DemolishPlan(
            xy=target.xy,
            action="send_demolish",
            rams=rams,
            catas=catas,
            target_building=bldg,
            write_result=wr,
        )

    def plan_batch(
        self,
        *,
        source_village: VillageState,
        targets: list[TargetRecord],
        capital_palace_xys: set[str] | None = None,
        max_parallel: int = 3,
    ) -> list[DemolishPlan]:
        """Prioritize demolition candidates by expected value / distance and dispatch up to max_parallel."""
        caps = capital_palace_xys or set()

        def _priority(t: TargetRecord) -> float:
            dx = abs(t.x - source_village.x); dx = min(dx, 401 - dx)
            dy = abs(t.y - source_village.y); dy = min(dy, 401 - dy)
            dist = max(5.0, math.hypot(dx, dy))
            val = float(t.lootable or 0) if (t.lootable or 0) > 0 else float(t.pop or 10) * 25.0
            return -(val / dist)

        plans: list[DemolishPlan] = []
        dispatched = 0
        for tgt in sorted(targets, key=_priority):
            if dispatched >= max(1, int(max_parallel)):
                break
            p = self.plan_and_dispatch(
                source_village=source_village,
                target=tgt,
                is_capital_palace=(tgt.xy in caps),
            )
            plans.append(p)
            if p.action == "send_demolish":
                dispatched += 1
        return plans
