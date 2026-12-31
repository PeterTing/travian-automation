"""v2-owned oasis clearing schedule.

After cutover v1 is gone, so ListOrganizer sizes and schedules every clearing wave.

Worst case (Peter 2026-12-30 16:48): size for the strongest animal the oasis can hold,
plus the most that can spawn between send and arrival. The standing capacity is the
largest count of that strongest species observed on the same oasis type in the current
oasis cache. That observed maximum is an empirical stand-in for the game cap, not a
confirmed cap. Spawn during travel is ceil(one-way travel / that animal's spawn interval).
An oasis is never skipped just because its cached animals are empty.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from travian.modules.farm_rules import CLEAR_UNIT
from travian.modules.oasis_combat import solve_oasis_clear, strongest_spawn_for_oasis
from travian.v2.models import OasisMeta, VillageState
from travian.v2.rules import round_trip_hours, unit_stat


@dataclass
class PlannedClearing:
    village_id: int
    village_name: str
    xy: str
    oasis_type: str
    strongest_animal: str
    standing_capacity: int
    spawn_during_travel: int
    animals_assumed: dict[str, int]
    troops: dict[str, int]
    one_way_hours: float
    raid_one_way_hours: float
    clearing_arrives_before_raid: bool
    activate_immediately_after_send: bool
    first_send: str
    affordable: bool
    reserve_this_cycle: bool = False
    reason: str = ""
    row_troops: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "village_id": self.village_id,
            "village": self.village_name,
            "xy": self.xy,
            "oasis_type": self.oasis_type,
            "strongest_animal": self.strongest_animal,
            "standing_capacity": self.standing_capacity,
            "spawn_during_travel": self.spawn_during_travel,
            "animals_assumed": dict(self.animals_assumed),
            "troops": dict(self.troops),
            "row_troops": dict(self.row_troops),
            "one_way_hours": round(self.one_way_hours, 3),
            "raid_one_way_hours": round(self.raid_one_way_hours, 3),
            "clearing_arrives_before_raid": self.clearing_arrives_before_raid,
            "activate_immediately_after_send": self.activate_immediately_after_send,
            "first_send": self.first_send,
            "affordable": self.affordable,
            "reserve_this_cycle": self.reserve_this_cycle,
            "reason": self.reason,
        }


def observed_strongest_capacity(oasis_meta: dict[str, OasisMeta]) -> dict[str, int]:
    """Largest observed count of each oasis type's strongest species."""
    caps: dict[str, int] = {}
    for om in oasis_meta.values():
        otype = str(om.oasis_type or "").strip().lower()
        animal, _interval = strongest_spawn_for_oasis(otype)
        count = 0
        for name, n in (om.animals or {}).items():
            if str(name).lower() == animal:
                count = max(count, int(n or 0))
        caps[otype] = max(caps.get(otype, 0), count)
    return caps


def _one_way_hours(village: VillageState, distance: float, troops: dict[str, int]) -> float:
    return round_trip_hours(
        distance,
        village.tribe,
        troops,
        artifact=village.artifact_factor,
        ts_level=village.tournament_level,
        world_speed=village.world_speed,
    ) / 2.0


def size_worst_case_clearing(
    *,
    village: VillageState,
    xy: str,
    distance: float,
    oasis_type: str,
    row_troops: dict[str, int],
    capacity_by_type: dict[str, int],
    observed_here: dict[str, int] | None = None,
) -> PlannedClearing:
    # Exact per-animal timers from 'Oasis farming from a nerd' (seconds)
    EXACT_TIMERS_S = {
        "rat": 300, "spider": 360, "snake": 420, "bat": 480, "boar": 540,
        "wolf": 600, "bear": 660, "croc": 720, "tiger": 780, "elephant": 840,
    }
    otype = str(oasis_type or "").strip().lower()
    animal, fallback_interval_s = strongest_spawn_for_oasis(otype)
    interval_s = float(EXACT_TIMERS_S.get(animal, fallback_interval_s))
    here = 0
    assumed: dict[str, int] = {}
    for name, n in (observed_here or {}).items():
        sp = str(name).lower()
        cnt = int(n or 0)
        if cnt > 0:
            assumed[sp] = max(assumed.get(sp, 0), cnt)
            if sp == animal:
                here = max(here, cnt)
    standing = max(int(capacity_by_type.get(otype, 0)), here)
    unit = CLEAR_UNIT.get(int(village.tribe or 0))
    clear_troops_probe = {unit: 1} if unit else {"t4": 1}
    one_way_h = _one_way_hours(village, distance, clear_troops_probe)
    travel_s = one_way_h * 3600.0
    spawn = math.ceil(travel_s / interval_s) if travel_s > 0 else 0
    assumed_n = standing + spawn
    if assumed_n <= 0:
        assumed_n = 1
        spawn = max(spawn, 1)
    assumed[animal] = max(assumed.get(animal, 0), assumed_n)
    farm = {u: int(n) for u, n in row_troops.items() if int(n or 0) > 0}
    if not unit:
        return PlannedClearing(
            village_id=village.village_id,
            village_name=village.name,
            xy=xy,
            oasis_type=otype,
            strongest_animal=animal,
            standing_capacity=standing,
            spawn_during_travel=spawn,
            animals_assumed=assumed,
            troops={},
            one_way_hours=one_way_h,
            raid_one_way_hours=0.0,
            clearing_arrives_before_raid=False,
            activate_immediately_after_send=False,
            first_send="none",
            affordable=False,
            reason="tribe_has_no_clearing_unit",
            row_troops=farm,
        )
    sim = solve_oasis_clear(
        int(village.tribe),
        assumed,
        clear_unit=unit,
        farm_troops=farm,
        travel_s=None,
        oasis_type=otype,
    )
    count = max(1, int(sim.get("count") or 1))
    troops = {unit: count}
    clear_one_way = _one_way_hours(village, distance, troops)
    raid_one_way = _one_way_hours(village, distance, farm or troops)
    # A raid sent right after the clearing wave arrives first only if it is faster.
    arrives_first = clear_one_way <= raid_one_way + 1e-9
    return PlannedClearing(
        village_id=village.village_id,
        village_name=village.name,
        xy=xy,
        oasis_type=otype,
        strongest_animal=animal,
        standing_capacity=standing,
        spawn_during_travel=spawn,
        animals_assumed=assumed,
        troops=troops,
        one_way_hours=clear_one_way,
        raid_one_way_hours=raid_one_way,
        clearing_arrives_before_raid=arrives_first,
        activate_immediately_after_send=arrives_first,
        first_send=(
            "next_start_all_after_activate"
            if arrives_first
            else "next_start_all_after_clearing_lands"
        ),
        affordable=True,
        reason="worst_case_strongest_animal_plus_travel_spawn",
        row_troops=farm,
    )


def clearing_unit_speed_known(tribe: int, unit: str) -> bool:
    return unit_stat(tribe, unit)[2] > 0
