"""Standing rules and Travian unit/game constants for v2."""
from __future__ import annotations

import math
import os
from typing import Iterable

from travian.v2.models import BandSpec, OasisMeta, SlotRecord, TargetRecord

# Standing operational constants
DISABLED_VILLAGES: frozenset[int] = frozenset({11607})  # 00-1C disabled
ASI_ALLIANCE_ID = 19
ASI_ALLIANCE_NAME = "ASI"
KOALA_ALLIANCE_NAME = "KOALA"

CYCLE_SECONDS = 660.0  # nominal Sender schedule (11-minute Start-all cycle)
DEFAULT_SEND_INTERVAL_SECONDS = 613.0  # measured median actual dispatch interval (09-3C, 2026-12-31)


def configured_send_interval(value: float | None = None) -> float:
    """Budget planning interval: explicit value > TRAVIAN_V2_SEND_INTERVAL_SECONDS > 613 s."""
    raw = value if value is not None else os.environ.get("TRAVIAN_V2_SEND_INTERVAL_SECONDS")
    interval = DEFAULT_SEND_INTERVAL_SECONDS if raw is None or str(raw).strip() == "" else float(raw)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError(f"send interval must be a positive number of seconds, got {raw!r}")
    return interval
MAX_LIST_ROWS = 100    # Travian hard cap per farm list
OASIS_CLUSTER_TARGET = 35  # Spatial proximity grouping target (<= 100 hard cap)

OBSERVATION_HOURS = 24.0
# Peter 2027-01-01 12:34: default early graduation after 6h and 6 non-full raids.
OBSERVATION_EARLY_HOURS = 6.0
OBSERVATION_EARLY_MIN_NONFULL = 6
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
# Verified read-only against rog.x1.asia.travian.com/api/v1/manual/troop/{id} (2026-12-31 21:32 CST)
UNIT_STATS: dict[int, dict[str, tuple[int, int, float]]] = {
    1: {"t1": (40, 50, 6), "t2": (30, 20, 5), "t3": (70, 50, 7), "t4": (0, 0, 16), "t5": (120, 100, 14), "t6": (180, 70, 10)},
    2: {"t1": (40, 60, 7), "t2": (10, 40, 7), "t3": (60, 50, 6), "t4": (0, 0, 9), "t5": (55, 110, 10), "t6": (150, 80, 9)},
    3: {"t1": (15, 35, 7), "t2": (65, 45, 6), "t3": (0, 0, 17), "t4": (100, 75, 19), "t5": (45, 35, 16), "t6": (140, 65, 13)},
    6: {"t1": (10, 15, 7), "t2": (30, 50, 6), "t3": (65, 45, 7), "t4": (0, 0, 16), "t5": (50, 50, 15), "t6": (110, 70, 10)},
    7: {"t1": (35, 50, 6), "t2": (50, 30, 6), "t3": (0, 0, 19), "t4": (120, 75, 16), "t5": (110, 105, 15), "t6": (180, 80, 14)},
    8: {"t1": (50, 60, 6), "t2": (0, 0, 9), "t3": (40, 40, 8), "t4": (90, 50, 6), "t5": (55, 110, 16), "t6": (195, 80, 9)},
}

RAID_UNIT_KEYS = ("t1", "t2", "t3", "t4", "t5", "t6")

# Total training resource cost (wood+clay+iron+crop) per unit.
# Verified read-only against rog.x1.asia.travian.com/api/v1/manual/troop/{id} (2026-12-31 21:32 CST).
UNIT_TRAINING_COST: dict[int, dict[str, int]] = {
    1: {"t1": 400, "t2": 460, "t3": 600, "t4": 360, "t5": 1410, "t6": 2170, "t7": 1830, "t8": 2990},
    2: {"t1": 250, "t2": 340, "t3": 490, "t4": 360, "t5": 1005, "t6": 1525, "t7": 1720, "t8": 2760},
    3: {"t1": 315, "t2": 535, "t3": 380, "t4": 1090, "t5": 1090, "t6": 1965, "t7": 1910, "t8": 3130},
    6: {"t1": 150, "t2": 420, "t3": 650, "t4": 380, "t5": 1090, "t6": 1800, "t7": 1990, "t8": 3250},
    7: {"t1": 290, "t2": 370, "t3": 380, "t4": 895, "t5": 1050, "t6": 1760, "t7": 1820, "t8": 2910},
    8: {"t1": 440, "t2": 445, "t3": 530, "t4": 795, "t5": 1440, "t6": 2315, "t7": 1705, "t8": 2750},
}


def troop_replacement_cost(tribe: int | None, troops: dict[str, int] | None) -> int:
    """Return total warehouse resources required to replace lost troops."""
    if not troops:
        return 0
    tbl = UNIT_TRAINING_COST.get(int(tribe or 1), UNIT_TRAINING_COST[1])
    return sum(max(0, int(cnt or 0)) * tbl.get(str(u), 500) for u, cnt in troops.items())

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


# Peter 2027-01-01 00:01: any raid unit with attack below 84.5 must send at least 2.
# Replaces the previous 60 threshold.
MIN_SINGLE_UNIT_ATTACK = 84.5


def attack_floor(tribe: int | None, unit: str) -> int:
    """Standing rule: any raid unit with attack < 84.5 must send at least 2, never 1."""
    known = UNIT_STATS.get(int(tribe or 1), UNIT_STATS[1])
    atk, _, _ = unit_stat(tribe, unit)
    # Siege, chief and settler units are not in the raid-unit table; keep the old
    # handling for their fallback stats rather than treating the fallback as a real attack.
    if unit not in known and unit not in RAID_UNIT_KEYS:
        return 2 if atk < 60 else 1
    return 2 if atk < MIN_SINGLE_UNIT_ATTACK else 1


def enforce_attack_floor(tribe: int | None, troops: dict[str, int]) -> dict[str, int]:
    """Single-gateway invariant: never allow attack<84.5 unit count == 1."""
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


def is_observation_list_name(name: str) -> bool:
    """觀察效率羊單 is an active dead-farm observation list, not a parked holding list."""
    return "觀察效率" in (name or "")


def is_holding_list_name(name: str) -> bool:
    if is_observation_list_name(name):
        return False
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


def clean_troops(troops: dict[str, int] | None) -> dict[str, int]:
    return {str(u): int(n) for u, n in (troops or {}).items() if int(n or 0) > 0}


# Peter 2026-12-31 17:29: "07和11照原配置，要馬是111、要馬是11".
# 11-Teuton-2C sends 2 t1 because the attack<60 floor raises t1 from 1 to 2.
CANONICAL_OASIS_TROOPS: dict[int, dict[str, int]] = {
    17314: {"t4": 1, "t5": 1, "t6": 1},  # 08
    18818: {"t4": 1, "t5": 1, "t6": 1},  # 09-3C
    18059: {"t4": 1, "t6": 1},           # 07-1C
    18256: {"t1": 2, "t6": 1},           # 11-Teuton-2C
}
CANONICAL_OASIS_VILLAGE_NAMES: dict[str, int] = {
    "08": 17314, "09-3C": 18818, "07-1C": 18059, "11-Teuton-2C": 18256,
}


def canonical_oasis_troops(village_id: int, village_name: str = "") -> dict[str, int] | None:
    vid = int(village_id)
    if vid in DISABLED_VILLAGES:
        return None
    if vid in CANONICAL_OASIS_TROOPS:
        return dict(CANONICAL_OASIS_TROOPS[vid])
    named = CANONICAL_OASIS_VILLAGE_NAMES.get(village_name or "")
    if named is not None:
        return dict(CANONICAL_OASIS_TROOPS[named])
    return None


def is_canonical_oasis(troops: dict[str, int] | None, village_id: int, village_name: str = "",
                       tribe: int | None = None) -> bool:
    t = clean_troops(troops)
    canonical = canonical_oasis_troops(village_id, village_name)
    if canonical is not None:
        return t == canonical
    # A village without a configured composition still must use 111 or 11 (with attack floor).
    return len(t) in (2, 3) and all(n == attack_floor(tribe, u) for u, n in t.items())


def oasis_cutover_started() -> bool:
    path = os.environ.get("TRAVIAN_V2_OASIS_CUTOVER_LEDGER", "")
    return bool(path) and os.path.exists(path)


def planned_oasis_troops(troops: dict[str, int] | None, village_id: int, village_name: str = "") -> dict[str, int]:
    canonical = canonical_oasis_troops(village_id, village_name)
    # After cutover, never plan another normalization; preserve and report deviations.
    if canonical is not None and not oasis_cutover_started():
        return canonical
    return clean_troops(troops)


def oasis_list_name(name: str) -> bool:
    ln = (name or "").lower()
    return any(k in ln for k in ("oasis", "brick-iron", "iron-brick", "綠洲"))


def slot_target_is_oasis(slot_data: dict) -> bool:
    # Read explicit oasis metadata from v1 slot data or a GraphQL dump slot.
    if slot_data.get("is_oasis") is True:
        return True
    target = slot_data.get("target")
    tt = slot_data.get("target_type")
    if tt is None and isinstance(target, dict):
        tt = target.get("type")
    value = str(tt if tt is not None else "").strip().lower()
    return value == "3" or "oasis" in value


def classify_slot_is_oasis(slot: SlotRecord, oasis_meta: dict[str, OasisMeta]) -> bool:
    if getattr(slot, "is_oasis", False) or slot.xy in oasis_meta:
        return True
    nm = (slot.list_name or "").lower()
    if "oasis" in nm or "brick-iron" in nm or "iron-brick" in nm:
        return True
    tn = (slot.target_name or "").lower()
    return "oasis" in tn or "綠洲" in tn


def tournament_bonus(level: int | None) -> float:
    """Tournament Square: +20% speed per level beyond 20 fields. Unknown level -> no bonus."""
    if level is None:
        return 1.0
    return 1.0 + 0.20 * max(0, min(20, int(level)))


def round_trip_hours(
    dist: float,
    tribe: int | None,
    troops: dict[str, int],
    *,
    artifact: float = 1.0,
    ts_level: int | None = None,
    world_speed: float = 1.0,
) -> float:
    d = max(1.0, float(dist or 10.0))
    speeds = [unit_stat(tribe, u)[2] for u, n in troops.items() if n > 0]
    spd = min(speeds) if speeds else 10.0
    if d > 20.0:
        one_way_h = 20.0 / spd + (d - 20.0) / (spd * tournament_bonus(ts_level))
    else:
        one_way_h = d / spd
    factor = float(artifact) * float(world_speed)
    if factor <= 0:
        raise ValueError("artifact and world speed must be positive")
    return max(0.08, 2.0 * one_way_h / factor)


def waves_in_flight(rt_hours: float, cycle_seconds: float | None = None) -> int:
    interval = configured_send_interval(cycle_seconds)
    return max(1, math.ceil((rt_hours * 3600.0) / interval))


def classify_band(eff: float, bands: Iterable[BandSpec] = DEFAULT_EFFICIENCY_BANDS) -> str:
    for b in bands:
        if b.matches(eff):
            return b.name
    return "e0-5"
