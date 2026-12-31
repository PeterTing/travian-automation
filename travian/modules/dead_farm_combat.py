"""T4.6 village raid combat simulator and zero-loss minimum troop solver.

Aligned with travian/modules/oasis_combat.py and travian-tools combat_sim.py.
Pure math module with no browser dependency.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from travian.modules.oasis_combat import (
    LONE_ATTACKER_THRESHOLD,
    STAGE2_MAX_LOSS_RATE,
    smithy_upgrade_stat,
)

BASE_VILLAGE_DEF = 10.0
DEFAULT_MAX_EXPECTED_LOSS = STAGE2_MAX_LOSS_RATE  # 0.30, well below the 0.5 rounding cliff
MAX_SOLVER_TROOPS = 50_000

# Tribe ID -> canonical name (matches map.sql tribe IDs & patrol.py).
TRIBE_ID_TO_NAME: dict[int, str] = {
    1: "romans",
    2: "teutons",
    3: "gauls",
    6: "egyptians",
    7: "huns",
    8: "spartans",
}

# T4.6 tribe wall multiplicative base (1 + bonus_per_level) and absolute defense per level.
WALL_BASE: dict[int, float] = {
    1: 1.03,   # Romans: City Wall
    2: 1.02,   # Teutons: Earth Wall
    3: 1.025,  # Gauls: Palisade
    6: 1.025,  # Egyptians: Stone Wall
    7: 1.015,  # Huns: Makeshift Wall
    8: 1.02,   # Spartans: Defensive Wall
}

WALL_ABS: dict[int, int] = {
    1: 10,  # Romans
    2: 6,   # Teutons
    3: 8,   # Gauls
    6: 8,   # Egyptians
    7: 4,   # Huns
    8: 8,   # Spartans
}

# Scout unit slot per tribe (t1..t6).
SCOUT_UNIT_BY_TRIBE: dict[int, str] = {
    1: "t4",  # Equites Legati
    2: "t4",  # Scout
    3: "t3",  # Pathfinder
    6: "t4",  # Sopdu Explorer
    7: "t3",  # Spotter
    8: "t2",  # Sentinel
}

# Full T4.6 combat, upkeep, speed (fields/hr at 1x), and carry stats for t1..t6.
TRIBE_UNITS: dict[int, dict[str, dict]] = {
    1: {  # Romans
        "t1": {"attack": 40.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 50,  "category": "infantry", "zh": "古羅馬步兵"},
        "t2": {"attack": 30.0,  "upkeep": 1.0, "speed": 5.0,  "carry": 20,  "category": "infantry", "zh": "禁衛兵"},
        "t3": {"attack": 70.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 50,  "category": "infantry", "zh": "帝國兵"},
        "t4": {"attack": 0.0,   "upkeep": 2.0, "speed": 16.0, "carry": 0,   "category": "scout",    "zh": "使節騎士"},
        "t5": {"attack": 120.0, "upkeep": 3.0, "speed": 14.0, "carry": 100, "category": "cavalry",  "zh": "帝國騎士"},
        "t6": {"attack": 180.0, "upkeep": 4.0, "speed": 10.0, "carry": 70,  "category": "cavalry",  "zh": "將軍騎士"},
    },
    2: {  # Teutons
        "t1": {"attack": 40.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 60,  "category": "infantry", "zh": "棍棒兵"},
        "t2": {"attack": 10.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 40,  "category": "infantry", "zh": "矛兵"},
        "t3": {"attack": 60.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 50,  "category": "infantry", "zh": "斧頭兵"},
        "t4": {"attack": 0.0,   "upkeep": 1.0, "speed": 9.0,  "carry": 0,   "category": "scout",    "zh": "偵察兵"},
        "t5": {"attack": 55.0,  "upkeep": 2.0, "speed": 10.0, "carry": 110, "category": "cavalry",  "zh": "聖騎士"},
        "t6": {"attack": 150.0, "upkeep": 3.0, "speed": 9.0,  "carry": 80,  "category": "cavalry",  "zh": "條頓騎士"},
    },
    3: {  # Gauls
        "t1": {"attack": 15.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 35,  "category": "infantry", "zh": "方陣兵"},
        "t2": {"attack": 65.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 45,  "category": "infantry", "zh": "劍士"},
        "t3": {"attack": 0.0,   "upkeep": 2.0, "speed": 17.0, "carry": 0,   "category": "scout",    "zh": "探路者"},
        "t4": {"attack": 100.0, "upkeep": 2.0, "speed": 19.0, "carry": 75,  "category": "cavalry",  "zh": "雷法"},
        "t5": {"attack": 45.0,  "upkeep": 2.0, "speed": 16.0, "carry": 35,  "category": "cavalry",  "zh": "德魯伊"},
        "t6": {"attack": 140.0, "upkeep": 3.0, "speed": 13.0, "carry": 65,  "category": "cavalry",  "zh": "海頓"},
    },
    6: {  # Egyptians
        "t1": {"attack": 10.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 15,  "category": "infantry", "zh": "奴隸民兵"},
        "t2": {"attack": 30.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 50,  "category": "infantry", "zh": "灰燼衛士"},
        "t3": {"attack": 65.0,  "upkeep": 1.0, "speed": 7.0,  "carry": 45,  "category": "infantry", "zh": "彎刀戰士"},
        "t4": {"attack": 0.0,   "upkeep": 2.0, "speed": 16.0, "carry": 0,   "category": "scout",    "zh": "索普杜探險者"},
        "t5": {"attack": 50.0,  "upkeep": 2.0, "speed": 15.0, "carry": 50,  "category": "cavalry",  "zh": "安胡爾"},
        "t6": {"attack": 110.0, "upkeep": 3.0, "speed": 10.0, "carry": 70,  "category": "cavalry",  "zh": "雷謝夫"},
    },
    7: {  # Huns
        "t1": {"attack": 35.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 50,  "category": "infantry", "zh": "僱傭兵"},
        "t2": {"attack": 50.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 30,  "category": "infantry", "zh": "弓箭手"},
        "t3": {"attack": 0.0,   "upkeep": 2.0, "speed": 19.0, "carry": 0,   "category": "scout",    "zh": "偵察騎兵"},
        "t4": {"attack": 120.0, "upkeep": 2.0, "speed": 16.0, "carry": 75,  "category": "cavalry",  "zh": "草原騎士"},
        "t5": {"attack": 110.0, "upkeep": 2.0, "speed": 15.0, "carry": 105, "category": "cavalry",  "zh": "馬弓手"},
        "t6": {"attack": 180.0, "upkeep": 3.0, "speed": 14.0, "carry": 80,  "category": "cavalry",  "zh": "掠奪者"},
    },
    8: {  # Spartans
        "t1": {"attack": 50.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 60,  "category": "infantry", "zh": "重裝步兵"},
        "t2": {"attack": 0.0,   "upkeep": 1.0, "speed": 9.0,  "carry": 0,   "category": "scout",    "zh": "哨兵"},
        "t3": {"attack": 40.0,  "upkeep": 1.0, "speed": 8.0,  "carry": 40,  "category": "infantry", "zh": "盾衛"},
        "t4": {"attack": 90.0,  "upkeep": 1.0, "speed": 6.0,  "carry": 50,  "category": "infantry", "zh": "雙鋼戰士"},
        "t5": {"attack": 55.0,  "upkeep": 2.0, "speed": 16.0, "carry": 110, "category": "cavalry",  "zh": "艾爾皮達"},
        "t6": {"attack": 195.0, "upkeep": 3.0, "speed": 9.0,  "carry": 80,  "category": "cavalry",  "zh": "科林斯"},
    },
}


# Units genuinely suitable for raiding per tribe (Travian T4.6 stats above).
# Excluded: scouts, siege/chiefs/settlers (not modelled here), and pure defensive or
# poor-raiding units: Roman Praetorian (t2), Teuton Spearman (t2), Gaul Phalanx (t1),
# Egyptian Slave Militia (t1) and Ash Warden (t2), Hun Bowman (t2), Spartan Shield (t3).
RAIDING_UNITS_BY_TRIBE: dict[int, frozenset[str]] = {
    1: frozenset({"t1", "t3", "t5", "t6"}),
    2: frozenset({"t1", "t3", "t5", "t6"}),
    3: frozenset({"t2", "t4", "t5", "t6"}),
    6: frozenset({"t3", "t5", "t6"}),
    7: frozenset({"t1", "t4", "t5", "t6"}),
    8: frozenset({"t1", "t4", "t5", "t6"}),
}


def is_raiding_unit(tribe: int, unit: str) -> bool:
    """True when this tribe's unit is suitable for dead-farm raiding."""
    stats = get_unit_stats(tribe, unit)
    if not stats or stats["category"] == "scout" or stats["attack"] <= 0 or stats["carry"] <= 0:
        return False
    allowed = RAIDING_UNITS_BY_TRIBE.get(int(tribe))
    return True if allowed is None else str(unit) in allowed


def raiding_unit_score(tribe: int, unit: str) -> float:
    """Haul-rate score of one raiding unit: carry * speed / upkeep (higher is better)."""
    stats = get_unit_stats(tribe, unit)
    if not stats:
        return 0.0
    return float(stats["carry"]) * float(stats["speed"]) / max(1.0, float(stats["upkeep"]))


def _round_to(step: float, n: float) -> float:
    return round(n / step) * step


def get_unit_stats(tribe: int, unit: str) -> dict | None:
    return TRIBE_UNITS.get(int(tribe), {}).get(str(unit))


def scout_unit_for_tribe(tribe: int) -> str | None:
    return SCOUT_UNIT_BY_TRIBE.get(int(tribe))


def residence_defense(level: int) -> float:
    """Residence / Palace / Command Center passive defense: 2 * L^2."""
    lvl = max(0, min(20, int(level or 0)))
    return float(2 * (lvl ** 2))


def wall_bonus_multiplier(defender_tribe: int, wall_level: int) -> float:
    """Multiplicative wall bonus for defender_tribe at wall_level."""
    lvl = max(0, min(20, int(wall_level or 0)))
    base = WALL_BASE.get(int(defender_tribe), 1.03)
    return _round_to(0.001, base ** lvl)


def wall_absolute_def(defender_tribe: int, wall_level: int) -> float:
    """Absolute wall defense points for defender_tribe at wall_level."""
    lvl = max(0, min(20, int(wall_level or 0)))
    return float(WALL_ABS.get(int(defender_tribe), 8) * lvl)


def morale_factor(
    attacker_pop: float,
    defender_pop: float,
    pts_ratio: float = 1.0,
) -> float:
    """T4.6 population morale penalty when attacking smaller players.

    Returns a multiplier in [0.667, 1.0] applied to attacker offense points.
    """
    att = max(0.0, float(attacker_pop or 0.0))
    dfn = max(0.0, float(defender_pop or 0.0))
    if att <= dfn or att <= 0.0:
        return 1.0
    pop_ratio = att / max(dfn, 3.0)
    exp = -0.2 * min(max(0.0, float(pts_ratio)), 1.0)
    return max(0.667, _round_to(1e-3, pop_ratio ** exp))


def immensity(total_troops: int) -> float:
    n = max(0, int(total_troops))
    raw = 3.7184 - 2.0 * (n ** 0.015)
    return _round_to(0.0002, max(1.2578, min(1.5, raw)))


def village_passive_defense(
    defender_tribe: int,
    wall_level: int = 0,
    residence_level: int = 0,
    *,
    defender_inf_def: float = 0.0,
    defender_cav_def: float = 0.0,
    off_inf: float = 0.0,
    off_cav: float = 0.0,
) -> float:
    """Effective village defense points for a raid against a village."""
    total_off = off_inf + off_cav
    if total_off > 0:
        inf_part = _round_to(1e-4, off_inf / total_off)
        cav_part = _round_to(1e-4, off_cav / total_off)
        troop_def = defender_inf_def * inf_part + defender_cav_def * cav_part
    else:
        troop_def = defender_inf_def + defender_cav_def

    abs_def = (
        BASE_VILLAGE_DEF
        + wall_absolute_def(defender_tribe, wall_level)
        + residence_defense(residence_level)
    )
    wall_mul = wall_bonus_multiplier(defender_tribe, wall_level)
    final_def = (troop_def + abs_def) * wall_mul
    return max(BASE_VILLAGE_DEF, final_def)


@dataclass(frozen=True)
class VillageRaidSimResult:
    off_points: float
    def_points: float
    morale: float
    immensity: float
    off_loss_rate: float
    total_attackers: int
    expected_loss_float: float
    expected_losses: int
    losses_by_unit: dict[str, int]


def simulate_village_raid(
    *,
    attacker_tribe: int,
    attacker_troops: dict[str, int],
    attacker_smithy: dict[str, int] | None = None,
    defender_tribe: int = 1,
    wall_level: int = 0,
    residence_level: int = 0,
    attacker_pop: float = 100.0,
    defender_pop: float = 100.0,
    defender_inf_def: float = 0.0,
    defender_cav_def: float = 0.0,
    defender_troop_count: int = 0,
) -> VillageRaidSimResult:
    """Simulate a T4.6 raid against a village with wall, residence/palace, and morale."""
    smithy = attacker_smithy or {}
    off_inf = 0.0
    off_cav = 0.0
    off_total = 0
    counts: dict[str, int] = {}

    for unit, raw_n in attacker_troops.items():
        n = max(0, int(raw_n))
        if n <= 0:
            continue
        stats = get_unit_stats(attacker_tribe, unit)
        if not stats:
            continue
        counts[unit] = n
        off_total += n
        lvl = int(smithy.get(unit, 0) or 0)
        atk = smithy_upgrade_stat(stats["attack"], stats["upkeep"], lvl)
        if stats["category"] == "cavalry":
            off_cav += atk * n
        else:
            off_inf += atk * n

    base_off = off_inf + off_cav
    final_def = village_passive_defense(
        defender_tribe,
        wall_level=wall_level,
        residence_level=residence_level,
        defender_inf_def=defender_inf_def,
        defender_cav_def=defender_cav_def,
        off_inf=off_inf,
        off_cav=off_cav,
    )

    if base_off <= 0.0 or off_total <= 0:
        return VillageRaidSimResult(
            off_points=0.0,
            def_points=final_def,
            morale=morale_factor(attacker_pop, defender_pop, 1.0),
            immensity=immensity(defender_troop_count),
            off_loss_rate=1.0,
            total_attackers=off_total,
            expected_loss_float=float(off_total),
            expected_losses=off_total,
            losses_by_unit=dict(counts),
        )

    morale = morale_factor(attacker_pop, defender_pop, base_off / final_def)
    final_off = base_off * morale
    imm = immensity(off_total + max(0, int(defender_troop_count)))
    ratio = final_off / final_def
    x = ratio ** imm
    off_loss_rate = 1.0 / (1.0 + x) if x > 0 else 1.0

    if (
        off_total == 1
        and base_off * morale_factor(attacker_pop, defender_pop, 1.0) < LONE_ATTACKER_THRESHOLD
    ):
        off_loss_rate = 1.0

    losses_by_unit = {u: int(round(n * off_loss_rate)) for u, n in counts.items()}
    expected_loss_float = off_total * off_loss_rate
    expected_losses = sum(losses_by_unit.values())

    return VillageRaidSimResult(
        off_points=final_off,
        def_points=final_def,
        morale=morale,
        immensity=imm,
        off_loss_rate=off_loss_rate,
        total_attackers=off_total,
        expected_loss_float=expected_loss_float,
        expected_losses=expected_losses,
        losses_by_unit=losses_by_unit,
    )


@dataclass(frozen=True)
class ZeroLossSolution:
    tribe: int
    unit: str
    n_min: int
    off_loss_rate: float
    expected_loss_float: float
    morale: float
    effective_defense: float
    carry_capacity: int
    upkeep_per_hr: float
    speed: float
    category: str


def min_troops_for_unit(tribe: int, unit: str) -> int:
    """Enforce minimum 2 troops for any unit whose base attack is strictly below 84.5."""
    stats = get_unit_stats(tribe, unit)
    if not stats:
        return 1
    from travian.v2.rules import MIN_SINGLE_UNIT_ATTACK
    return 2 if float(stats.get("attack") or 0.0) < MIN_SINGLE_UNIT_ATTACK else 1


def solve_min_zero_loss_troops(
    *,
    attacker_tribe: int,
    unit: str,
    smithy_level: int = 0,
    defender_tribe: int = 1,
    wall_level: int = 0,
    residence_level: int = 0,
    attacker_pop: float = 100.0,
    defender_pop: float = 100.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    max_troops: int = MAX_SOLVER_TROOPS,
) -> ZeroLossSolution | None:
    """Find minimum troop count n_min achieving zero raid losses with safety margin.

    Requires BOTH:
      1. sim.expected_losses == 0
      2. sim.expected_loss_float <= max_expected_loss (default 0.30, well below the 0.5 rounding cliff)
         AND sim.off_loss_rate <= max_expected_loss
    """
    stats = get_unit_stats(attacker_tribe, unit)
    if not stats or stats["attack"] <= 0 or stats["category"] == "scout":
        return None

    threshold = max(0.01, min(0.49, float(max_expected_loss)))
    smithy = {unit: max(0, min(20, int(smithy_level or 0)))}

    def _is_safe(n: int) -> tuple[bool, VillageRaidSimResult]:
        sim = simulate_village_raid(
            attacker_tribe=attacker_tribe,
            attacker_troops={unit: n},
            attacker_smithy=smithy,
            defender_tribe=defender_tribe,
            wall_level=wall_level,
            residence_level=residence_level,
            attacker_pop=attacker_pop,
            defender_pop=defender_pop,
        )
        ok = (
            sim.expected_losses == 0
            and sim.expected_loss_float <= threshold
            and sim.off_loss_rate <= threshold
        )
        return ok, sim

    n_floor = min_troops_for_unit(attacker_tribe, unit)
    # Quick check for n=n_floor..8 (most zero-wall dead farms are solved here).
    for n in range(n_floor, min(9, max_troops + 1)):
        ok, sim = _is_safe(n)
        if ok:
            return ZeroLossSolution(
                tribe=attacker_tribe,
                unit=unit,
                n_min=n,
                off_loss_rate=sim.off_loss_rate,
                expected_loss_float=sim.expected_loss_float,
                morale=sim.morale,
                effective_defense=sim.def_points,
                carry_capacity=int(stats["carry"]) * n,
                upkeep_per_hr=float(stats["upkeep"]) * n,
                speed=float(stats["speed"]),
                category=str(stats["category"]),
            )

    # Exponential bracket then binary search for higher wall/residence levels.
    lo = 8
    hi = 16
    hi_sim: VillageRaidSimResult | None = None
    while hi <= max_troops:
        ok, sim = _is_safe(hi)
        if ok:
            hi_sim = sim
            break
        lo = hi
        hi = min(max_troops, hi * 2) if hi < max_troops else max_troops + 1

    if hi_sim is None:
        return None

    best_n = hi
    best_sim = hi_sim
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        ok, sim = _is_safe(mid)
        if ok:
            best_n = mid
            best_sim = sim
            hi = mid
        else:
            lo = mid

    return ZeroLossSolution(
        tribe=attacker_tribe,
        unit=unit,
        n_min=best_n,
        off_loss_rate=best_sim.off_loss_rate,
        expected_loss_float=best_sim.expected_loss_float,
        morale=best_sim.morale,
        effective_defense=best_sim.def_points,
        carry_capacity=int(stats["carry"]) * best_n,
        upkeep_per_hr=float(stats["upkeep"]) * best_n,
        speed=float(stats["speed"]),
        category=str(stats["category"]),
    )
