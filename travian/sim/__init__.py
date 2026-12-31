"""High-fidelity pluggable offline Travian Legends simulator (rog.x1.asia)."""
from travian.sim.constants import (
    ANIMAL_KILL_REWARD_PER_RES,
    ANIMALS,
    MAP_MAX,
    MAP_MIN,
    MAP_SIZE,
    SERVER_SPEED,
    TOURNAMENT_FREE_FIELDS,
    TOURNAMENT_STEP,
    UNIT_STATS_FULL,
)
from travian.sim.mechanics import (
    CombatResult,
    ScoutResult,
    compute_raid_loot,
    round_trip_seconds,
    simulate_normal_combat,
    simulate_raid_combat,
    simulate_scout,
    torus_distance,
    travel_time_seconds,
)

__all__ = [
    "ANIMALS",
    "ANIMAL_KILL_REWARD_PER_RES",
    "CombatResult",
    "MAP_MAX",
    "MAP_MIN",
    "MAP_SIZE",
    "SERVER_SPEED",
    "ScoutResult",
    "TOURNAMENT_FREE_FIELDS",
    "TOURNAMENT_STEP",
    "UNIT_STATS_FULL",
    "compute_raid_loot",
    "round_trip_seconds",
    "simulate_normal_combat",
    "simulate_raid_combat",
    "simulate_scout",
    "torus_distance",
    "travel_time_seconds",
]
