"""Pure deterministic Travian Legends T4.6 game mechanics.

Includes:
  - Torus wrap-around distance (401x401, [-200, 200])
  - Travel time & round-trip time (base speed, Tournament Square Lv0..20, artifact, server speed)
  - T4.6 Raid (Plunder) and Normal combat (kirilloid + oasis_combat.py immensity & adduced defense)
  - Resource & defense scouting
  - Raid loot calculation with cranny protection (Gaul 1.5x, Teuton 20% dip)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from travian.modules.oasis_combat import adduced_defense, immensity, smithy_upgrade_stat
from travian.sim.constants import (
    ANIMAL_KILL_REWARD_PER_RES,
    ANIMALS,
    BASE_DEFENSE,
    CRANNY_CAPACITY,
    GAUL_CRANNY_MULTIPLIER,
    MAP_SIZE,
    SERVER_TROOP_SPEED,
    TEUTON_RAID_CRANNY_DIP,
    TOURNAMENT_FREE_FIELDS,
    TOURNAMENT_STEP,
    UNIT_STATS_FULL,
    WALL_STATS,
)


def _round_half_up(v: float) -> int:
    if v <= 0.0:
        return 0
    return int(math.floor(v + 0.5))


def torus_distance(x1: int, y1: int, x2: int, y2: int, *, map_size: int = MAP_SIZE) -> float:
    """Euclidean distance on Travian's wrap-around torus map ([-200, 200] -> 401x401)."""
    dx = abs(int(x2) - int(x1))
    dy = abs(int(y2) - int(y1))
    dx = min(dx, map_size - dx)
    dy = min(dy, map_size - dy)
    return math.hypot(dx, dy)


def slowest_unit_speed(tribe: int, troops: dict[str, int]) -> float:
    specs = UNIT_STATS_FULL.get(int(tribe), UNIT_STATS_FULL[1])
    speeds = [specs[u].speed for u, n in troops.items() if int(n) > 0 and u in specs and specs[u].speed > 0]
    return min(speeds) if speeds else 6.0


def travel_time_seconds(
    distance: float,
    base_speed: float,
    *,
    tournament_level: int = 0,
    artifact_factor: float = 1.0,
    server_troop_speed: float = SERVER_TROOP_SPEED,
) -> float:
    """Exact Travian T4.6 one-way travel time in seconds.

    First 20 fields at base_speed * server_troop_speed * artifact_factor.
    Fields beyond 20 at base_speed * server_troop_speed * artifact_factor * (1 + 0.20 * TS_level).
    """
    d = max(0.0, float(distance))
    eff_speed = max(0.1, float(base_speed) * float(server_troop_speed) * float(artifact_factor))
    ts = max(0, min(20, int(tournament_level or 0)))
    ts_mult = 1.0 + TOURNAMENT_STEP * ts
    near = min(d, float(TOURNAMENT_FREE_FIELDS))
    far = max(0.0, d - float(TOURNAMENT_FREE_FIELDS))
    hours = near / eff_speed + far / (eff_speed * ts_mult)
    return hours * 3600.0


def round_trip_seconds(
    distance: float,
    tribe: int,
    troops: dict[str, int],
    *,
    tournament_level: int = 0,
    artifact_factor: float = 1.0,
    server_troop_speed: float = SERVER_TROOP_SPEED,
) -> float:
    spd = slowest_unit_speed(tribe, troops)
    return 2.0 * travel_time_seconds(
        distance,
        spd,
        tournament_level=tournament_level,
        artifact_factor=artifact_factor,
        server_troop_speed=server_troop_speed,
    )


def total_carry_capacity(tribe: int, troops: dict[str, int]) -> int:
    specs = UNIT_STATS_FULL.get(int(tribe), UNIT_STATS_FULL[1])
    return sum(int(n) * specs[u].carry for u, n in troops.items() if int(n) > 0 and u in specs)


def compute_raid_loot(
    carry_capacity: int,
    resources: dict[str, float],
    *,
    cranny_level: int = 0,
    defender_tribe: int = 1,
    attacker_tribe: int = 1,
) -> dict[str, int]:
    """Compute raid loot across wood/clay/iron/crop respecting cranny & carry capacity."""
    if carry_capacity <= 0:
        return {"wood": 0, "clay": 0, "iron": 0, "crop": 0}
    lvl = max(0, min(10, int(cranny_level or 0)))
    base_cranny = float(CRANNY_CAPACITY[lvl])
    if int(defender_tribe) == 3:
        base_cranny *= GAUL_CRANNY_MULTIPLIER
    if int(attacker_tribe) == 2:
        base_cranny *= (1.0 - TEUTON_RAID_CRANNY_DIP)

    avail = {
        r: max(0.0, float(resources.get(r, 0.0)) - base_cranny)
        for r in ("wood", "clay", "iron", "crop")
    }
    total_avail = sum(avail.values())
    if total_avail <= 0.0:
        return {"wood": 0, "clay": 0, "iron": 0, "crop": 0}
    if total_avail <= carry_capacity:
        return {r: int(math.floor(v)) for r, v in avail.items()}

    # Proportional distribution up to carry_capacity
    loot = {r: int(math.floor(carry_capacity * (avail[r] / total_avail))) for r in avail}
    rem = carry_capacity - sum(loot.values())
    for r in sorted(avail, key=lambda k: avail[k] - loot[k], reverse=True):
        if rem <= 0:
            break
        if avail[r] - loot[r] >= 1.0:
            loot[r] += 1
            rem -= 1
    return loot


@dataclass
class CombatResult:
    mode: str                                   # "raid" | "normal"
    attacker_won: bool
    attacker_losses: dict[str, int] = field(default_factory=dict)
    attacker_survivors: dict[str, int] = field(default_factory=dict)
    defender_losses: dict[str, int] = field(default_factory=dict)
    defender_survivors: dict[str, int] = field(default_factory=dict)
    animal_losses: dict[str, int] = field(default_factory=dict)
    animal_survivors: dict[str, int] = field(default_factory=dict)
    animal_kill_reward: int = 0
    sword_color: str = "green"                  # "green" | "yellow" | "red"
    off_points: float = 0.0
    def_points: float = 0.0
    attacker_loss_rate: float = 0.0
    defender_loss_rate: float = 0.0


def _combat_core(
    *,
    mode: str,
    attacker_tribe: int,
    attacker_troops: dict[str, int],
    defender_tribe: int = 1,
    defender_troops: dict[str, int] | None = None,
    animals: dict[str, int] | None = None,
    wall_level: int = 0,
    residence_level: int = 0,
    base_def: float = BASE_DEFENSE,
    attacker_smithy: dict[str, int] | None = None,
) -> CombatResult:
    att_specs = UNIT_STATS_FULL.get(int(attacker_tribe), UNIT_STATS_FULL[1])
    def_specs = UNIT_STATS_FULL.get(int(defender_tribe), UNIT_STATS_FULL[1])
    smithy = attacker_smithy or {}

    att_clean = {u: int(n) for u, n in attacker_troops.items() if int(n) > 0 and u in att_specs}
    def_clean = {u: int(n) for u, n in (defender_troops or {}).items() if int(n) > 0 and u in def_specs}
    ani_clean = {a: int(n) for a, n in (animals or {}).items() if int(n) > 0 and a in ANIMALS}

    off_inf = 0.0
    off_cav = 0.0
    total_att = 0
    for u, n in att_clean.items():
        sp = att_specs[u]
        atk = smithy_upgrade_stat(sp.attack, sp.upkeep, smithy.get(u, 0))
        pts = n * atk
        if sp.category == "cavalry":
            off_cav += pts
        else:
            off_inf += pts
        total_att += n

    def_inf = 0.0
    def_cav = 0.0
    total_def = 0
    for u, n in def_clean.items():
        sp = def_specs[u]
        def_inf += n * sp.def_inf
        def_cav += n * sp.def_cav
        total_def += n
    for a, n in ani_clean.items():
        def_inf += n * ANIMALS[a]["def_inf"]
        def_cav += n * ANIMALS[a]["def_cav"]
        total_def += n

    total_off, adduced_def = adduced_defense(off_inf, off_cav, def_inf, def_cav)
    # Wall & residence defense bonus (kirilloid T4.6 formula)
    wl = max(0, min(20, int(wall_level or 0)))
    rl = max(0, min(20, int(residence_level or 0)))
    wall_base, wall_flat = WALL_STATS.get(int(defender_tribe), (1.02, 6.0))
    res_def = 2.0 * (rl ** 2)
    wall_mult = (wall_base ** wl) if wl > 0 else 1.0
    total_def_pts = (adduced_def + base_def + res_def + wall_flat * wl) * wall_mult

    # Zero-defender edge case (only base defense): if attacker is strong enough, 0 losses
    if total_def == 0 and wl == 0 and rl == 0 and total_off > 0:
        # Lone weak attacker check (kirilloid/oasis_combat LONE_ATTACKER_THRESHOLD = 84.5)
        if total_att == 1 and total_off < 84.5:
            return CombatResult(
                mode=mode, attacker_won=False,
                attacker_losses=dict(att_clean), attacker_survivors={},
                sword_color="red", off_points=total_off, def_points=total_def_pts,
                attacker_loss_rate=1.0, defender_loss_rate=0.0,
            )
        return CombatResult(
            mode=mode, attacker_won=True,
            attacker_losses={}, attacker_survivors=dict(att_clean),
            sword_color="green", off_points=total_off, def_points=total_def_pts,
            attacker_loss_rate=0.0, defender_loss_rate=0.0,
        )

    exp = immensity(total_att + total_def)
    if total_off <= 0.0:
        att_lr, def_lr, att_won = 1.0, 0.0, False
    elif total_def_pts <= 0.0:
        att_lr, def_lr, att_won = 0.0, 1.0, True
    elif total_off > total_def_pts:
        att_won = True
        ratio = (total_def_pts / total_off) ** exp
        if mode == "raid":
            x = ratio / (1.0 + ratio)
            att_lr, def_lr = x, 1.0 - x
        else:
            att_lr, def_lr = ratio, 1.0
    else:
        att_won = False
        ratio = (total_off / total_def_pts) ** exp
        if mode == "raid":
            x = ratio / (1.0 + ratio)
            def_lr, att_lr = x, 1.0 - x
        else:
            def_lr, att_lr = ratio, 1.0

    att_losses = {u: min(n, _round_half_up(n * att_lr)) for u, n in att_clean.items()}
    att_surv = {u: n - att_losses[u] for u, n in att_clean.items() if n - att_losses[u] > 0}
    att_losses = {u: c for u, c in att_losses.items() if c > 0}

    def_losses = {u: min(n, _round_half_up(n * def_lr)) for u, n in def_clean.items()}
    def_surv = {u: n - def_losses[u] for u, n in def_clean.items() if n - def_losses[u] > 0}
    def_losses = {u: c for u, c in def_losses.items() if c > 0}

    ani_losses = {a: min(n, _round_half_up(n * def_lr)) for a, n in ani_clean.items()}
    ani_surv = {a: n - ani_losses[a] for a, n in ani_clean.items() if n - ani_losses[a] > 0}
    ani_losses = {a: c for a, c in ani_losses.items() if c > 0}

    kill_reward = sum(c * 4 * ANIMAL_KILL_REWARD_PER_RES.get(a, 40) for a, c in ani_losses.items())

    total_lost_att = sum(att_losses.values())
    if total_lost_att == 0:
        sword = "green"
    elif sum(att_surv.values()) == 0:
        sword = "red"
    else:
        sword = "yellow"

    return CombatResult(
        mode=mode,
        attacker_won=att_won,
        attacker_losses=att_losses,
        attacker_survivors=att_surv,
        defender_losses=def_losses,
        defender_survivors=def_surv,
        animal_losses=ani_losses,
        animal_survivors=ani_surv,
        animal_kill_reward=kill_reward,
        sword_color=sword,
        off_points=total_off,
        def_points=total_def_pts,
        attacker_loss_rate=att_lr,
        defender_loss_rate=def_lr,
    )


def simulate_raid_combat(**kwargs) -> CombatResult:
    return _combat_core(mode="raid", **kwargs)


def simulate_normal_combat(**kwargs) -> CombatResult:
    return _combat_core(mode="normal", **kwargs)


@dataclass
class ScoutResult:
    ok: bool
    scouts_sent: int
    scouts_lost: int
    has_defenders: bool
    defenders: dict[str, int] = field(default_factory=dict)
    resources: dict[str, int] = field(default_factory=dict)
    wall_level: int = 0
    residence_level: int = 0


def simulate_scout(
    *,
    attacker_tribe: int,
    scouts_sent: int,
    defender_tribe: int,
    defender_troops: dict[str, int],
    resources: dict[str, float],
    wall_level: int = 0,
    residence_level: int = 0,
    mode: str = "resources",
) -> ScoutResult:
    """Simplified T4.6 scout vs defender-scout check (kirilloid: scout off=35, def=20)."""
    def_specs = UNIT_STATS_FULL.get(int(defender_tribe), UNIT_STATS_FULL[1])
    def_scouts = sum(int(n) for u, n in defender_troops.items() if u in def_specs and def_specs[u].category == "scout")
    off_pts = max(0, int(scouts_sent)) * 35.0
    def_pts = def_scouts * 20.0
    if def_pts <= 0.0:
        lost = 0
    elif off_pts > def_pts:
        lost = min(scouts_sent, _round_half_up(scouts_sent * ((def_pts / off_pts) ** 1.5)))
    else:
        lost = scouts_sent
    ok = (scouts_sent - lost) > 0
    non_zero_def = {u: int(n) for u, n in defender_troops.items() if int(n) > 0}
    return ScoutResult(
        ok=ok,
        scouts_sent=scouts_sent,
        scouts_lost=lost,
        has_defenders=bool(non_zero_def) if ok else False,
        defenders=non_zero_def if ok else {},
        resources={k: int(v) for k, v in resources.items()} if (ok and mode == "resources") else {},
        wall_level=wall_level if (ok and mode == "defenses") else 0,
        residence_level=residence_level if (ok and mode == "defenses") else 0,
    )
