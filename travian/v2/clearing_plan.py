"""v2-owned oasis clearing schedule.

Sizing rule (Peter 2026-12-30 16:48 + 2026-12-31 22:40):
  - When fresh observed animals are available (from sampler or recent report), size the
    clearing wave for the ACTUAL observed animals + worst-case spawn during travel
    (ceil(one-way travel / strongest species spawn interval)).
  - Only when observation is missing or stale (> STALE_OBSERVATION_HOURS) fall back to
    the oasis type's observed standing maximum + travel-time spawn, and mark
    used_fallback=True so callers know a fresh observation/scout is preferred.
  - An oasis is never skipped just because its observed animals are empty: always add
    travel-time respawn of the strongest species so a clearing wave is still sent.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from travian.modules.farm_rules import CLEAR_UNIT
from travian.modules.oasis_combat import solve_oasis_clear, strongest_spawn_for_oasis
from travian.v2.models import OasisMeta, VillageState
from travian.v2.rules import round_trip_hours, unit_stat

STALE_OBSERVATION_HOURS = 2.0

EXACT_TIMERS_S = {
    "rat": 300, "spider": 360, "snake": 420, "bat": 480, "boar": 540,
    "wolf": 600, "bear": 660, "croc": 720, "tiger": 780, "elephant": 840,
}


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
    efficiency: float = 0.0
    used_fallback: bool = False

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
            "efficiency": round(self.efficiency, 2),
            "used_fallback": self.used_fallback,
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
    observed_age_hours: float | None = None,
    efficiency: float = 0.0,
) -> PlannedClearing:
    otype = str(oasis_type or "").strip().lower()
    animal, fallback_interval_s = strongest_spawn_for_oasis(otype)
    interval_s = float(EXACT_TIMERS_S.get(animal, fallback_interval_s))

    obs_fresh = (
        observed_here is not None
        and observed_age_hours is not None
        and float(observed_age_hours) <= STALE_OBSERVATION_HOURS
    )

    here = 0
    assumed: dict[str, int] = {}
    for name, n in (observed_here or {}).items():
        sp = str(name).lower()
        cnt = int(n or 0)
        if cnt > 0:
            assumed[sp] = max(assumed.get(sp, 0), cnt)
            if sp == animal:
                here = max(here, cnt)

    unit = CLEAR_UNIT.get(int(village.tribe or 0))
    clear_troops_probe = {unit: 1} if unit else {"t4": 1}
    one_way_h = _one_way_hours(village, distance, clear_troops_probe)
    travel_s = one_way_h * 3600.0
    spawn = math.ceil(travel_s / interval_s) if travel_s > 0 else 1
    spawn = max(1, spawn)

    if obs_fresh:
        standing = here
        assumed[animal] = assumed.get(animal, 0) + spawn
        used_fallback = False
        reason = "observed_animals_plus_travel_spawn"
    else:
        standing = max(int(capacity_by_type.get(otype, 0)), here)
        assumed_n = max(1, standing + spawn)
        assumed[animal] = max(assumed.get(animal, 0), assumed_n)
        used_fallback = True
        reason = "stale_observation_worst_case_fallback"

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
            efficiency=efficiency,
            used_fallback=used_fallback,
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
        reason=reason,
        row_troops=farm,
        efficiency=efficiency,
        used_fallback=used_fallback,
    )


def clearing_unit_speed_known(tribe: int, unit: str) -> bool:
    return unit_stat(tribe, unit)[2] > 0
