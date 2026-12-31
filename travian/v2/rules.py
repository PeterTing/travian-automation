"""Standing rules and Travian unit/game constants for v2."""
from __future__ import annotations

import math
from typing import Iterable

from travian.v2.models import BandSpec, OasisMeta, SlotRecord, TargetRecord

# Standing operational constants
DISABLED_VILLAGES: frozenset[int] = frozenset({11607})  # 00-1C disabled
ASI_ALLIANCE_ID = 19
ASI_ALLIANCE_NAME = "ASI"
KOALA_ALLIANCE_NAME = "KOALA"

CYCLE_SECONDS = 660.0  # 11-minute Start-all cycle
MAX_LIST_ROWS = 100    # Travian hard cap per farm list
OASIS_CLUSTER_TARGET = 35  # Spatial proximity grouping target (<= 100 hard cap)

OBSERVATION_HOURS = 24.0
RECHECK_DAYS = 4.0

HOLDING_LIST_MARKERS = (
    "waiting",
    "pending",
    "failed",
    "觀察",
    "待偵查",
    "待偵測",
    "偵查失敗",
    "待拆除",
    "死羊復活",
    "城內有兵力",
    "red-sword",
    "yellow-sword",
    "quarantine",
)

# Animal warehouse kill rewards (exact standing rule: 40 / 80 / 120)
ANIMAL_REWARDS: dict[str, int] = {
    "rat": 40,
    "spider": 40,
    "snake": 40,
    "bat": 40,
    "boar": 80,
    "wolf": 80,
    "bear": 120,
    "croc": 120,
    "crocodile": 120,
    "tiger": 120,
    "elephant": 120,
}

# Expected hourly animal respawn value per oasis type when no recent kill history exists
OASIS_TYPE_BASE_REWARD_PER_HR: dict[str, float] = {
    "clay": 140.0,
    "clay_crop": 180.0,
    "iron": 140.0,
    "iron_crop": 180.0,
    "brick_iron": 160.0,
    "wood": 120.0,
    "wood_crop": 160.0,
    "crop": 150.0,
    "crop50": 220.0,
}

# Unit stats by tribe: {tribe: {unit: (attack, carry, speed)}}
# 1=Roman, 2=Teuton, 3=Gaul, 6=Egyptian, 7=Hun, 8=Spartan
UNIT_STATS: dict[int, dict[str, tuple[int, int, float]]] = {
    1: {"t1": (40, 50, 6), "t2": (30, 20, 5), "t3": (70, 50, 7), "t4": (0, 0, 16), "t5": (120, 100, 14), "t6": (180, 70, 10)},
    2: {"t1": (40, 60, 7), "t2": (10, 40, 7), "t3": (60, 50, 6), "t4": (0, 0, 9), "t5": (55, 110, 10), "t6": (150, 80, 9)},
    3: {"t1": (15, 35, 7), "t2": (65, 45, 6), "t3": (0, 0, 17), "t4": (90, 75, 19), "t5": (45, 35, 16), "t6": (140, 65, 13)},
    6: {"t1": (10, 15, 7), "t2": (30, 50, 6), "t3": (65, 45, 7), "t4": (0, 0, 16), "t5": (50, 50, 15), "t6": (110, 70, 10)},
    7: {"t1": (35, 50, 6), "t2": (50, 30, 6), "t3": (0, 0, 19), "t4": (120, 75, 16), "t5": (115, 105, 16), "t6": (180, 80, 14)},
    8: {"t1": (40, 50, 6), "t2": (60, 45, 6), "t3": (0, 0, 16), "t4": (110, 75, 16), "t5": (55, 60, 12), "t6": (180, 70, 10)},
}

RAID_UNIT_KEYS = ("t1", "t2", "t3", "t4", "t5", "t6")

# Default dead-farm efficiency bands (Resources / Troop / Round-Trip Hour).
# Ordered highest -> lowest so list names directly carry the band.
DEFAULT_EFFICIENCY_BANDS: tuple[BandSpec, ...] = (
    BandSpec("e50+", min_eff=50.0, max_eff=None),
    BandSpec("e20-50", min_eff=20.0, max_eff=50.0),
    BandSpec("e5-20", min_eff=5.0, max_eff=20.0),
    BandSpec("e0-5", min_eff=0.0, max_eff=5.0),
)


def unit_stat(tribe: int | None, unit: str) -> tuple[int, int, float]:
    t = UNIT_STATS.get(int(tribe or 1), UNIT_STATS[1])
    return t.get(unit, (60, 50, 10.0))


def attack_floor(tribe: int | None, unit: str) -> int:
    """Standing rule: any raid unit with attack < 60 must send at least 2, never 1."""
    atk, _, _ = unit_stat(tribe, unit)
    return 2 if atk < 60 else 1


def enforce_attack_floor(tribe: int | None, troops: dict[str, int]) -> dict[str, int]:
    """Single-gateway invariant: never allow attack<60 unit count == 1."""
    out: dict[str, int] = {}
    for u, n in troops.items():
        cnt = int(n or 0)
        if cnt <= 0:
            continue
        out[u] = max(cnt, attack_floor(tribe, u))
    return out


def is_asi(tgt: TargetRecord | None) -> bool:
    if tgt is None:
        return False
    return tgt.alliance_id == ASI_ALLIANCE_ID or tgt.alliance_name.strip().upper() == ASI_ALLIANCE_NAME


def is_koala(tgt: TargetRecord | None) -> bool:
    if tgt is None:
        return False
    return tgt.alliance_name.strip().upper() == KOALA_ALLIANCE_NAME


def is_holding_list_name(name: str) -> bool:
    ln = (name or "").lower()
    return any(m in ln for m in HOLDING_LIST_MARKERS)


def is_brick_iron_oasis(oasis_type: str, list_name: str = "") -> bool:
    """Peter Decision #4: any oasis containing clay (brick) or iron counts as brick/iron."""
    ot = (oasis_type or "").lower()
    if any(k in ot for k in ("clay", "brick", "iron")):
        return True
    if any(k in ot for k in ("wood", "crop")):
        return False
    ln = (list_name or "").lower()
    return any(k in ln for k in ("brick", "iron", "clay"))


def classify_slot_is_oasis(slot: SlotRecord, oasis_meta: dict[str, OasisMeta]) -> bool:
    if slot.xy in oasis_meta:
        return True
    nm = (slot.list_name or "").lower()
    if "oasis" in nm or "brick-iron" in nm or "iron-brick" in nm:
        return True
    tn = (slot.target_name or "").lower()
    return "oasis" in tn or "綠洲" in tn


def round_trip_hours(dist: float, tribe: int | None, troops: dict[str, int]) -> float:
    d = max(1.0, float(dist or 10.0))
    speeds = [unit_stat(tribe, u)[2] for u, n in troops.items() if n > 0]
    spd = min(speeds) if speeds else 10.0
    if d > 20.0:
        one_way_h = 20.0 / spd + (d - 20.0) / (spd * 2.2)
    else:
        one_way_h = d / spd
    return max(0.08, 2.0 * one_way_h)


def waves_in_flight(rt_hours: float, cycle_seconds: float = CYCLE_SECONDS) -> int:
    return max(1, math.ceil((rt_hours * 3600.0) / cycle_seconds))


def classify_band(eff: float, bands: Iterable[BandSpec] = DEFAULT_EFFICIENCY_BANDS) -> str:
    for b in bands:
        if b.matches(eff):
            return b.name
    return "e0-5"
