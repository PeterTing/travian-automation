"""Lossless raid planning for fortified KOALA dead farms (Peter 2027-01-01 13:04).

KOALA targets are never demolished. Fortified ones are raided only with a force that the
verified combat model predicts will lose no troops.
"""
from __future__ import annotations

import itertools
import json
from functools import lru_cache
from typing import Any

from travian.modules.dead_farm_combat import (
    DEFAULT_MAX_EXPECTED_LOSS,
    RAIDING_UNITS_BY_TRIBE,
    TRIBE_UNITS,
    WALL_ABS,
    get_unit_stats,
    simulate_village_raid,
)
from travian.sim.constants import ANIMALS, UNIT_STATS_FULL, WALL_STATS
from travian.sim.mechanics import simulate_raid_combat
from travian.v2.efficiency import (
    CYCLES_PER_HOUR,
    UNRAIDED_DRAIN_HOURS,
    compute_row_efficiency,
)
from travian.v2.models import VillageState
from travian.v2.rules import (
    DEFAULT_EFFICIENCY_BANDS,
    attack_floor,
    classify_band,
    round_trip_hours,
    troop_replacement_cost,
)

KOALA_HOLD_LIST = "KOALA保留-waiting"
KOALA_HELD = "KOALA不拆"
KOALA_ADMITTED = "KOALA不死兵"
# e0-5 is the low-efficiency band. Admit only targets reaching the first positive list threshold.
KOALA_MIN_EFFICIENCY = min(b.min_eff for b in DEFAULT_EFFICIENCY_BANDS if b.min_eff > 0)


class UnknownDefenders(ValueError):
    pass


def defender_defense(defense: dict[str, Any]) -> tuple[float, float, int]:
    tribe = int(defense.get("defender_tribe") or 1)
    defenders = {str(u): int(n or 0) for u, n in (defense.get("defenders") or {}).items() if int(n or 0) > 0}
    if defense.get("has_defenders") and not defenders:
        raise UnknownDefenders("scout reported defenders without troop details")
    inf = cav = 0.0
    count = 0
    specs = UNIT_STATS_FULL.get(tribe, {})
    for u, n in defenders.items():
        if u in specs:
            inf += n * specs[u].def_inf
            cav += n * specs[u].def_cav
        elif u in ANIMALS:
            inf += n * ANIMALS[u]["def_inf"]
            cav += n * ANIMALS[u]["def_cav"]
        else:
            raise UnknownDefenders(f"no verified defense value for defender {u}")
        count += n
    return inf, cav, count


def is_lossless(tribe: int, troops: dict[str, int], defense: dict[str, Any]) -> bool:
    troops = {u: int(n) for u, n in troops.items() if int(n or 0) > 0}
    if not troops:
        return False
    for u, n in troops.items():
        stats = get_unit_stats(tribe, u)
        if not stats or stats["attack"] <= 0:
            return False
        if n < attack_floor(tribe, u):
            return False
    try:
        inf, cav, count = defender_defense(defense)
    except UnknownDefenders:
        return False
    dt = int(defense.get("defender_tribe") or 1)
    wall = int(defense.get("wall") or 0)
    residence = max(
        int(defense.get("residence") or 0),
        int(defense.get("palace") or 0),
        int(defense.get("command_center") or 0),
    )
    # Use the larger of the two recorded wall values (they differ for Hun walls).
    verified_flat = float(WALL_STATS.get(dt, (1.03, 8.0))[1])
    extra = max(0.0, verified_flat - float(WALL_ABS.get(dt, 8))) * wall
    sim = simulate_village_raid(
        attacker_tribe=int(tribe),
        attacker_troops=troops,
        defender_tribe=dt,
        wall_level=wall,
        residence_level=residence,
        attacker_pop=float(defense.get("attacker_pop") or 100.0),
        defender_pop=float(defense.get("defender_pop") or 100.0),
        defender_inf_def=inf + extra,
        defender_cav_def=cav + extra,
        defender_troop_count=count,
    )
    if not (
        sim.expected_losses == 0
        and sim.expected_loss_float <= DEFAULT_MAX_EXPECTED_LOSS
        and sim.off_loss_rate <= DEFAULT_MAX_EXPECTED_LOSS
    ):
        return False
    defenders = {str(u): int(n or 0) for u, n in (defense.get("defenders") or {}).items() if int(n or 0) > 0}
    specs = UNIT_STATS_FULL.get(dt, {})
    check = simulate_raid_combat(
        attacker_tribe=int(tribe),
        attacker_troops=troops,
        defender_tribe=dt,
        defender_troops={u: n for u, n in defenders.items() if u in specs},
        animals={u: n for u, n in defenders.items() if u not in specs and u in ANIMALS},
        wall_level=wall,
        residence_level=residence,
    )
    return not any(int(n) > 0 for n in check.attacker_losses.values())


def available_troops(village: VillageState, *, home_only: bool = True) -> dict[str, int]:
    steady = village.steady_budget()
    out: dict[str, int] = {}
    for u in sorted(RAIDING_UNITS_BY_TRIBE.get(int(village.tribe), ())):
        n = int(steady.get(u, 0) or 0)
        if home_only:
            n = min(n, int(village.home_troops.get(u, 0) or 0))
        out[u] = max(0, n)
    return out


def _cost(tribe: int, troops: dict[str, int]) -> tuple:
    return (
        troop_replacement_cost(tribe, troops),
        sum(troops.values()),
        len(troops),
        tuple(sorted(troops.items())),
    )


def _minimum_add(tribe: int, base: dict[str, int], unit: str, limit: int, defense: dict[str, Any]) -> dict[str, int] | None:
    floor = attack_floor(tribe, unit)
    if limit < floor:
        return None

    def comp(n: int) -> dict[str, int]:
        out = dict(base)
        out[unit] = n
        return out

    if is_lossless(tribe, comp(floor), defense):
        return comp(floor)
    lo = floor
    hi = min(limit, max(floor + 1, floor * 2))
    while not is_lossless(tribe, comp(hi), defense):
        if hi >= limit:
            return None
        lo = hi
        hi = min(limit, hi * 2)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if is_lossless(tribe, comp(mid), defense):
            hi = mid
        else:
            lo = mid
    return comp(hi)


def _reduce(tribe: int, troops: dict[str, int], defense: dict[str, Any]) -> dict[str, int]:
    cur = dict(troops)
    # Remove the most expensive redundant troops first.
    order = sorted(cur, key=lambda u: -troop_replacement_cost(tribe, {u: 1}))
    for u in order:
        rest = {k: v for k, v in cur.items() if k != u}
        if not rest:
            continue
        reduced = _minimum_add(tribe, rest, u, cur[u], defense)
        if reduced is not None:
            cur = reduced
    return cur


@lru_cache(maxsize=512)
def _solve_cached(tribe: int, avail_items: tuple[tuple[str, int], ...], defense_json: str) -> str:
    defense = json.loads(defense_json)
    avail = dict(avail_items)
    units = [u for u in sorted(avail) if avail[u] >= attack_floor(tribe, u) and u in TRIBE_UNITS.get(tribe, {})]
    candidates: list[dict[str, int]] = []

    for u in units:
        c = _minimum_add(tribe, {}, u, avail[u], defense)
        if c:
            candidates.append(c)

    # Mixed pairs: cover cases where no single unit has enough troops, and mixtures whose
    # cost is lower. Sample the first unit and solve the minimum of the second.
    for a, b in itertools.permutations(units, 2):
        best_cost = min((_cost(tribe, c)[0] for c in candidates), default=None)
        floor_a = attack_floor(tribe, a)
        cost_a = max(1, troop_replacement_cost(tribe, {a: 1}))
        max_a = avail[a]
        if best_cost is not None:
            max_a = min(max_a, best_cost // cost_a)
        if max_a < floor_a:
            continue
        samples = {floor_a, max_a}
        n = floor_a
        while n < max_a:
            samples.add(n)
            n = max(n + 1, int(math_ceil_growth(n)))
        # Also split a known single-unit solution.
        for c in list(candidates):
            if set(c) == {a}:
                for frac in (0.25, 0.5, 0.75):
                    k = int(c[a] * frac)
                    if floor_a <= k <= max_a:
                        samples.add(k)
        best_pair = None
        for k in sorted(samples):
            fixed = {a: k}
            if is_lossless(tribe, fixed, defense):
                break
            limit_b = avail[b]
            if best_cost is not None:
                cost_b = max(1, troop_replacement_cost(tribe, {b: 1}))
                remaining = best_cost - k * cost_a
                limit_b = min(limit_b, max(0, remaining // cost_b))
            c = _minimum_add(tribe, fixed, b, limit_b, defense)
            if c:
                c = _reduce(tribe, c, defense)
                if best_pair is None or _cost(tribe, c) < _cost(tribe, best_pair):
                    best_pair = c
        if best_pair is not None:
            candidates.append(best_pair)

    if not candidates and len(units) > 2:
        # Last resort: combine more than two unit types.
        order = sorted(units, key=lambda u: troop_replacement_cost(tribe, {u: 1}) / max(1.0, TRIBE_UNITS[tribe][u]["attack"]))
        cur: dict[str, int] = {}
        for u in order:
            c = _minimum_add(tribe, cur, u, avail[u], defense)
            if c:
                candidates.append(_reduce(tribe, c, defense))
                break
            if avail[u] >= attack_floor(tribe, u):
                cur[u] = avail[u]

    unique = []
    seen = set()
    for c in sorted(candidates, key=lambda c: _cost(tribe, c)):
        key = tuple(sorted(c.items()))
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return json.dumps(unique)


def math_ceil_growth(n: int) -> int:
    return int(n * 1.8) + 1


def solve_koala(tribe: int, available: dict[str, int], defense: dict[str, Any]) -> list[dict[str, int]]:
    """Return lossless affordable compositions, cheapest by training cost first."""
    defender_defense(defense)  # fail closed on unknown defenders
    allowed = RAIDING_UNITS_BY_TRIBE.get(int(tribe), frozenset())
    avail = tuple(sorted((u, int(n)) for u, n in available.items() if u in allowed and int(n) > 0))
    raw = _solve_cached(int(tribe), avail, json.dumps(defense, sort_keys=True))
    return [dict(c) for c in json.loads(raw)]


def scout_cycle_loot(resources: float | None, cranny: float, tribe: int) -> float:
    """Same unraided-target estimate as estimate_dead_farm_cycle_loot."""
    total = float(resources or 0)
    c = float(cranny or 0) * (0.80 if int(tribe) == 2 else 1.0)
    net = max(0.0, total - c)
    if net <= 0:
        return 0.0
    return max(60.0, net / (UNRAIDED_DRAIN_HOURS * CYCLES_PER_HOUR))


def evaluate_efficiency(village: VillageState, distance: float, troops: dict[str, int], loot: float) -> dict[str, Any]:
    rt = round_trip_hours(
        distance,
        village.tribe,
        troops,
        artifact=village.artifact_factor,
        ts_level=village.tournament_level,
        world_speed=village.world_speed,
    )
    effective, eff = compute_row_efficiency(
        tribe=village.tribe, troops=troops, rt_hours=rt, expected_cycle_res=loot, is_oasis=False
    )
    band = classify_band(eff)
    return {
        "round_trip_hours": rt,
        "effective_cycle_res": effective,
        "efficiency": eff,
        "band": band,
        "list_name": f"v2-dead-{band}",
    }
