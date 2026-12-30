"""Dynamic oasis clearing: T4 combat simulator, oasis animal reader, and Smithy reader.

Ported from travian-tools frontend (combat.ts) + static oases/troops tables.
Pure math and HTML parsers have no browser dependency and are unit-tested directly.
"""

from __future__ import annotations

import math
import re
import time
from html.parser import HTMLParser

from travian.config import SERVER
from travian.modules.farm_rules import CLEAR_COUNT, CLEAR_UNIT, position_link
from travian.modules.patrol import SPRITE_TRIBE, _goto

BASE_OASIS_DEF = 10.0
LONE_ATTACKER_THRESHOLD = 84.5

CLEAR_MIN_COUNT = 5
CLEAR_MAX_COUNT = CLEAR_COUNT  # 200: fallback wave size when the oasis cannot be read, not a cap
CLEAR_SAFETY_MARGIN = 1.15
# Stage 2 (the row's own farm wave) must lose 0 troops AND stay well below the
# rounding cliff (loss rate 0.5 rounds to 1 lost troop for a 1/1/1 wave).
STAGE2_MAX_LOSS_RATE = 0.30

# Nature animals in sprite order u31..u40 (from travian-tools backend/data/static/oases.json).
ANIMALS: dict[str, dict] = {
    "rat":      {"sprite": 31, "zh": "鼠",   "def_inf": 25.0,  "def_cav": 20.0},
    "spider":   {"sprite": 32, "zh": "蜘蛛", "def_inf": 35.0,  "def_cav": 40.0},
    "snake":    {"sprite": 33, "zh": "蛇",   "def_inf": 40.0,  "def_cav": 60.0},
    "bat":      {"sprite": 34, "zh": "蝙蝠", "def_inf": 66.0,  "def_cav": 50.0},
    "boar":     {"sprite": 35, "zh": "野豬", "def_inf": 70.0,  "def_cav": 33.0},
    "wolf":     {"sprite": 36, "zh": "狼",   "def_inf": 80.0,  "def_cav": 70.0},
    "bear":     {"sprite": 37, "zh": "熊",   "def_inf": 140.0, "def_cav": 200.0},
    "croc":     {"sprite": 38, "zh": "鱷魚", "def_inf": 380.0, "def_cav": 240.0},
    "tiger":    {"sprite": 39, "zh": "老虎", "def_inf": 170.0, "def_cav": 250.0},
    "elephant": {"sprite": 40, "zh": "象",   "def_inf": 440.0, "def_cav": 520.0},
}

SPRITE_TO_ANIMAL: dict[int, str] = {info["sprite"]: name for name, info in ANIMALS.items()}
# Other spellings that callers or reports may use -> canonical key above.
ANIMAL_ALIASES: dict[str, str] = {
    "crocodile": "croc",
    "crocodiles": "croc",
    "wild_boar": "boar",
    "wildboar": "boar",
    "boars": "boar",
    "rats": "rat",
    "spiders": "spider",
    "snakes": "snake",
    "bats": "bat",
    "wolves": "wolf",
    "bears": "bear",
    "tigers": "tiger",
    "elephants": "elephant",
}
ANIMAL_ORDER: tuple[str, ...] = tuple(ANIMALS.keys())

# Warehouse resource reward per animal killed, PER RESOURCE (all 4 resources receive
# this amount, so total warehouse resources gained per animal = 4 * value).
# Confirmed by Peter 2026-12-30 (bat=40 provisional).
ANIMAL_KILL_RESOURCE_PER_TYPE: dict[str, int] = {
    "rat": 40,
    "spider": 40,
    "snake": 40,
    "bat": 40,
    "boar": 80,
    "wolf": 80,
    "bear": 120,
    "croc": 120,
    "tiger": 120,
    "elephant": 120,
}

# Typical animal pools per oasis type for fallback reward estimation when no recent
# kill history has been recorded yet.
OASIS_TYPE_ANIMAL_POOL: dict[str, tuple[str, ...]] = {
    "wood": ("rat", "boar", "wolf", "bear"),
    "wood_crop": ("rat", "boar", "wolf", "bear"),
    "clay": ("rat", "spider", "boar", "wolf"),
    "clay_crop": ("rat", "spider", "boar", "wolf", "bear"),
    "iron": ("rat", "spider", "bat", "boar", "wolf"),
    "iron_crop": ("rat", "spider", "bat", "boar", "wolf", "bear"),
    "crop": ("rat", "spider", "snake", "croc", "tiger", "elephant"),
    "crop50": ("rat", "spider", "snake", "croc", "tiger", "elephant"),
}


def animal_kill_reward(animals: dict | None) -> int:
    """Total warehouse resources (all 4 resources combined) gained from killing animals."""
    norm = normalize_animals(animals)
    total = 0
    for name, count in norm.items():
        per_res = ANIMAL_KILL_RESOURCE_PER_TYPE.get(name, 40)
        total += int(count) * 4 * int(per_res)
    return total


def expected_oasis_kill_reward(
    *,
    oasis_type: str | None = None,
    recent_kills: list[dict] | None = None,
    cached_animals: dict | None = None,
    avg_reward: float | None = None,
) -> float:
    """Expected warehouse resources gained per oasis raid cycle (~11 min).

    Prefers measured average from recent animal kills; otherwise estimates from
    cached animals or the oasis type's animal pool (~0.35 animals/cycle average).
    """
    if avg_reward is not None and float(avg_reward) > 0:
        return float(avg_reward)
    if recent_kills:
        vals = [float(animal_kill_reward(k)) for k in recent_kills if isinstance(k, dict)]
        if vals:
            return sum(vals) / len(vals)
    norm = normalize_animals(cached_animals)
    if norm:
        total_animals = sum(norm.values())
        mean_per_animal = float(animal_kill_reward(norm)) / max(1, total_animals)
        # On a steady 11-min farm cycle an oasis spawns ~0.35 animals/cycle on average.
        return mean_per_animal * 0.35
    key = str(oasis_type or "").strip().lower()
    pool = OASIS_TYPE_ANIMAL_POOL.get(key)
    if pool:
        mean_per_animal = sum(4.0 * ANIMAL_KILL_RESOURCE_PER_TYPE[a] for a in pool) / len(pool)
        return mean_per_animal * 0.35
    return 160.0 * 0.35  # 1 small animal (40*4) * 0.35/cycle


# Combat stats (attack, upkeep, category) for tribe units t1..t6 (from travian-tools troops.json).
UNIT_STATS: dict[int, dict[str, dict]] = {
    1: {  # Romans
        "t1": {"attack": 40.0,  "upkeep": 1.0, "category": "infantry"},
        "t2": {"attack": 30.0,  "upkeep": 1.0, "category": "infantry"},
        "t3": {"attack": 70.0,  "upkeep": 1.0, "category": "infantry"},
        "t4": {"attack": 0.0,   "upkeep": 2.0, "category": "cavalry"},
        "t5": {"attack": 120.0, "upkeep": 3.0, "category": "cavalry"},  # Equites Imperatoris
        "t6": {"attack": 180.0, "upkeep": 4.0, "category": "cavalry"},  # Equites Caesaris
    },
    2: {  # Teutons
        "t1": {"attack": 40.0,  "upkeep": 1.0, "category": "infantry"},  # Clubswinger
        "t2": {"attack": 10.0,  "upkeep": 1.0, "category": "infantry"},
        "t3": {"attack": 60.0,  "upkeep": 1.0, "category": "infantry"},
        "t4": {"attack": 0.0,   "upkeep": 1.0, "category": "infantry"},
        "t5": {"attack": 55.0,  "upkeep": 2.0, "category": "cavalry"},   # Paladin
        "t6": {"attack": 150.0, "upkeep": 3.0, "category": "cavalry"},   # Teutonic Knight
    },
    3: {  # Gauls
        "t1": {"attack": 15.0,  "upkeep": 1.0, "category": "infantry"},
        "t2": {"attack": 65.0,  "upkeep": 1.0, "category": "infantry"},
        "t3": {"attack": 0.0,   "upkeep": 2.0, "category": "cavalry"},
        "t4": {"attack": 100.0, "upkeep": 2.0, "category": "cavalry"},   # Theutates Thunder
        "t5": {"attack": 45.0,  "upkeep": 2.0, "category": "cavalry"},   # Druidrider
        "t6": {"attack": 140.0, "upkeep": 3.0, "category": "cavalry"},   # Haeduan
    },
    6: {  # Egyptians
        "t5": {"attack": 50.0,  "upkeep": 2.0, "category": "cavalry"},
        "t6": {"attack": 110.0, "upkeep": 3.0, "category": "cavalry"},
    },
    7: {  # Huns
        "t1": {"attack": 35.0,  "upkeep": 1.0, "category": "infantry"},
        "t2": {"attack": 50.0,  "upkeep": 1.0, "category": "infantry"},
        "t3": {"attack": 0.0,   "upkeep": 2.0, "category": "cavalry"},
        "t4": {"attack": 120.0, "upkeep": 2.0, "category": "cavalry"},   # Steppe Rider
        "t5": {"attack": 110.0, "upkeep": 2.0, "category": "cavalry"},   # Marksman
        "t6": {"attack": 180.0, "upkeep": 3.0, "category": "cavalry"},   # Marauder
    },
    8: {  # Spartans
        "t5": {"attack": 55.0,  "upkeep": 2.0, "category": "cavalry"},
        "t6": {"attack": 195.0, "upkeep": 3.0, "category": "cavalry"},
    },
}


# ---------------------------------------------------------------- T4 simulator


def _round_half_up(value: float) -> int:
    """Match JS Math.round(x) = Math.floor(x + 0.5) for non-negative values."""
    if value <= 0.0:
        return 0
    return int(math.floor(value + 0.5))


def _round_to(step: float, value: float) -> float:
    return math.floor(value / step + 0.5) * step


def smithy_upgrade_stat(base_stat: float, upkeep: float, level: int) -> float:
    """T4 / Legends smithy upgrade formula. Level 0 returns base_stat unchanged."""
    lvl = max(0, min(20, int(level or 0)))
    if lvl <= 0:
        return float(base_stat)
    u = float(upkeep) / 1.007
    improved = float(base_stat) + (float(base_stat) + 300.0 * u / 7.0) * (1.007 ** lvl - 1.0) + 0.0021 * u
    return _round_to(1e-4, improved)


def immensity(total_troops: int) -> float:
    n = max(0, int(total_troops))
    raw = 3.7184 - 2.0 * (n ** 0.015)
    return _round_to(0.0002, max(1.2578, min(1.5, raw)))


def adduced_defense(off_inf: float, off_cav: float, def_inf: float, def_cav: float) -> tuple[float, float]:
    total_off = off_inf + off_cav
    if total_off <= 0.0:
        return 0.0, def_inf + def_cav
    inf_part = _round_to(1e-4, off_inf / total_off)
    cav_part = _round_to(1e-4, off_cav / total_off)
    return total_off, def_inf * inf_part + def_cav * cav_part


def normalize_animals(animals: dict | None) -> dict[str, int]:
    """Normalize animal keys ('rat'..'elephant' or 'u31'..'u40') and drop zeros."""
    out: dict[str, int] = {}
    for key, raw_count in (animals or {}).items():
        try:
            count = int(raw_count or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        name = str(key).strip().lower()
        if name.startswith("u") and name[1:].isdigit():
            name = SPRITE_TO_ANIMAL.get(int(name[1:]), "")
        name = ANIMAL_ALIASES.get(name, name)
        if name in ANIMALS:
            out[name] = out.get(name, 0) + count
    return out


def format_animals_zh(animals: dict | None) -> str:
    """Format animal pack for Telegram alerts, strongest first (e.g. '象×12、鱷魚×8')."""
    norm = normalize_animals(animals)
    parts = [
        f"{ANIMALS[name]['zh']}×{norm[name]}"
        for name in reversed(ANIMAL_ORDER)
        if name in norm
    ]
    return "、".join(parts) if parts else "無"


def animals_signature(animals: dict | None) -> str:
    """Stable signature for deduping over-cap alerts per oasis animal pack."""
    norm = normalize_animals(animals)
    return ",".join(f"{name}={norm[name]}" for name in ANIMAL_ORDER if name in norm)


def simulate_oasis_clear(
    tribe: int,
    attacker_units: dict[str, int],
    animals: dict[str, int],
    *,
    smithy_levels: dict[str, int] | None = None,
    kind: str = "normal",
) -> dict:
    """Simulate a single wave attacking an unoccupied oasis (wall=1, bonus=0, base_def=10, morale=1)."""
    tribe_units = UNIT_STATS.get(int(tribe or 0)) or {}
    levels = smithy_levels or {}
    norm_animals = normalize_animals(animals)

    off_inf = 0.0
    off_cav = 0.0
    off_total = 0
    atk_counts: dict[str, int] = {}
    for unit_key, raw_n in (attacker_units or {}).items():
        n = max(0, int(raw_n or 0))
        if n <= 0:
            continue
        stats = tribe_units.get(unit_key)
        if not stats:
            continue
        atk_counts[unit_key] = n
        off_total += n
        lvl = int(levels.get(unit_key, 0) or 0)
        atk = smithy_upgrade_stat(stats["attack"], stats["upkeep"], lvl)
        if stats["category"] == "cavalry":
            off_cav += atk * n
        else:
            off_inf += atk * n

    def_inf = 0.0
    def_cav = 0.0
    def_total = 0
    for name, n in norm_animals.items():
        info = ANIMALS[name]
        def_inf += info["def_inf"] * n
        def_cav += info["def_cav"] * n
        def_total += n

    base_off, base_def = adduced_defense(off_inf, off_cav, def_inf, def_cav)
    final_def = max(BASE_OASIS_DEF, base_def + BASE_OASIS_DEF)
    final_off = base_off

    imm = immensity(off_total + def_total)
    ratio = final_off / final_def if final_def > 0 else math.inf
    x = ratio ** imm if math.isfinite(ratio) else math.inf

    if kind == "raid":
        if not math.isfinite(x) or x <= 0:
            off_loss_rate, def_loss_rate = (1.0, 0.0) if x <= 0 else (0.0, 1.0)
        else:
            off_loss_rate = 1.0 / (1.0 + x)
            def_loss_rate = x / (1.0 + x)
    else:
        if not math.isfinite(x):
            off_loss_rate, def_loss_rate = 0.0, 1.0
        elif x <= 0:
            off_loss_rate, def_loss_rate = 1.0, 0.0
        else:
            off_loss_rate = min(1.0 / x, 1.0)
            def_loss_rate = min(x, 1.0)

    if off_total == 1 and base_off < LONE_ATTACKER_THRESHOLD:
        off_loss_rate = 1.0

    attacker_losses = {u: _round_half_up(n * off_loss_rate) for u, n in atk_counts.items()}
    defender_losses = {a: _round_half_up(n * def_loss_rate) for a, n in norm_animals.items()}
    wiped = all(defender_losses.get(a, 0) >= n for a, n in norm_animals.items())

    return {
        "wiped": wiped,
        "off_loss_rate": off_loss_rate,
        "def_loss_rate": def_loss_rate,
        "attacker_losses": attacker_losses,
        "defender_losses": defender_losses,
    }


# Minimal early-respawn packs used to identify fragile routine oasis waves (e.g. Egyptian 2-3 t5)
# whose travel time and low attack make them lose troops to a single small respawn.
FRAGILE_RESPAWN_PROBES: tuple[dict[str, int], ...] = (
    {"snake": 1},
    {"spider": 1},
    {"rat": 2},
    {"boar": 2},
)


def oasis_wave_is_unsafe(
    tribe: int | None,
    troops: dict | None,
    animals: dict | None,
    *,
    smithy_levels: dict | None = None,
) -> bool:
    """Return True if raiding animals with troops loses units or risks the rounding cliff."""
    norm_animals = normalize_animals(animals)
    if not norm_animals:
        return False
    wave = {str(u): int(v or 0) for u, v in (troops or {}).items() if int(v or 0) > 0}
    if tribe not in UNIT_STATS or not wave:
        return True
    sim = simulate_oasis_clear(
        tribe,
        wave,
        norm_animals,
        smithy_levels=smithy_levels or {},
        kind="raid",
    )
    return (
        sum(int(v) for v in (sim.get("attacker_losses") or {}).values()) > 0
        or float(sim.get("off_loss_rate") or 0.0) >= float(STAGE2_MAX_LOSS_RATE)
    )


def oasis_wave_is_fragile(
    tribe: int | None,
    troops: dict | None,
    *,
    smithy_levels: dict | None = None,
) -> bool:
    """Return True when a routine oasis wave cannot safely survive a tiny early respawn."""
    wave = {str(u): int(v or 0) for u, v in (troops or {}).items() if int(v or 0) > 0}
    if tribe not in UNIT_STATS or not wave:
        return False
    return any(
        oasis_wave_is_unsafe(tribe, wave, probe, smithy_levels=smithy_levels)
        for probe in FRAGILE_RESPAWN_PROBES
    )


def _clean_levels(levels: dict | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for unit, lvl in (levels or {}).items():
        try:
            out[str(unit)] = max(0, min(20, int(lvl or 0)))
        except (TypeError, ValueError):
            continue
    return out


SMALL_ANIMALS = frozenset({"rat", "spider", "snake"})
MEDIUM_ANIMALS = frozenset({"bat", "boar", "wolf"})
LARGE_ANIMALS = frozenset({"bear", "croc", "tiger", "elephant"})


# Strongest animal (by cavalry defence) each oasis resource type can spawn, and its
# spawn interval in seconds on a x1 server. Rare random elephants are not defended.
OASIS_STRONGEST_SPAWN: dict[str, tuple[str, int]] = {
    "wood": ("bear", 660),
    "wood_crop": ("bear", 660),
    "clay": ("spider", 360),
    "clay_crop": ("bear", 660),
    "iron": ("bat", 360),
    "iron_crop": ("bear", 660),
    "crop": ("tiger", 660),
    "crop50": ("tiger", 660),
}
# Unknown oasis type: assume the strongest regular spawner (tiger).
UNKNOWN_OASIS_STRONGEST_SPAWN: tuple[str, int] = ("tiger", 660)


def strongest_spawn_for_oasis(oasis_type: str | None) -> tuple[str, int]:
    """Return (animal, spawn_interval_s) of the strongest animal this oasis type can spawn."""
    key = str(oasis_type or "").strip().lower()
    return OASIS_STRONGEST_SPAWN.get(key, UNKNOWN_OASIS_STRONGEST_SPAWN)


def buffer_animals_for_travel(
    animals: dict[str, int] | None,
    travel_s: float | None,
    oasis_type: str | None = None,
) -> dict[str, int]:
    """Add travel-time respawn cushions to the oasis animals read at departure.

    Present species keep the per-species cushion (count + max(rel, flat)). On top of
    that, every trip with travel_s > 0 adds ceil(travel_s / interval) of the oasis
    type's strongest animal, so a species that was 0 at departure (e.g. bears) is
    still covered. Empty oases get this strongest-animal cushion too.
    """
    norm = normalize_animals(animals)
    has_travel = travel_s is not None and float(travel_s) > 0
    out: dict[str, int] = {}
    if norm and has_travel:
        hours = float(travel_s) / 3600.0
        for key, count in norm.items():
            if count <= 0:
                continue
            rel = _round_half_up(count * 0.35 * hours)
            if key in SMALL_ANIMALS:
                flat = _round_half_up(10.0 * hours)
            elif key in MEDIUM_ANIMALS:
                flat = _round_half_up(3.0 * hours)
            else:
                flat = _round_half_up(1.0 * hours)
            out[key] = count + max(rel, flat)
    else:
        out = dict(norm)
    if has_travel:
        animal, interval_s = strongest_spawn_for_oasis(oasis_type)
        extra = math.ceil(float(travel_s) / float(interval_s))
        if extra > 0:
            out[animal] = out.get(animal, 0) + extra
    return out


def solve_oasis_clear(
    tribe: int,
    animals: dict[str, int] | None,
    *,
    clear_unit: str | None = None,
    smithy_level: int = 0,
    extra_unit: str | None = None,
    extra_smithy_level: int = 0,
    cap: int | None = None,
    floor: int = CLEAR_MIN_COUNT,
    margin: float = CLEAR_SAFETY_MARGIN,
    farm_troops: dict[str, int] | None = None,
    smithy_levels: dict[str, int] | None = None,
    travel_s: float | None = None,
    oasis_type: str | None = None,
    stage2_max_loss_rate: float = STAGE2_MAX_LOSS_RATE,
) -> dict:
    """Raid two-stage clearing count.

    Unoccupied oases fight as raids. Stage 1: the clearing wave (clear_unit x n, plus
    +1 slowest cavalry when different) raids the animals. Stage 2: the row's own farm
    wave raids the survivors and must lose 0 troops. min_n is the smallest n that is
    safe; count = max(floor, ceil(min_n * margin)); over_cap when a positive cap is given
    and count > cap. cap=None (default) means no cap: the home-troop reserve checks decide.
    With no farm_troops, stage 1 must wipe every animal under raid rules.
    """
    unit = clear_unit or CLEAR_UNIT.get(tribe)
    norm_animals = normalize_animals(animals)
    sim_animals = (
        buffer_animals_for_travel(norm_animals, travel_s, oasis_type)
        if travel_s is not None and float(travel_s) > 0
        else norm_animals
    )
    total_animals = sum(norm_animals.values())
    cap = int(cap) if cap is not None and int(cap) > 0 else None
    floor = max(1, int(floor or CLEAR_MIN_COUNT))
    farm = {str(k): int(v or 0) for k, v in (farm_troops or {}).items() if int(v or 0) > 0}
    base = {
        "mode": "raid_2stage",
        "cap": cap,
        "total_animals": total_animals,
        "animals": norm_animals,
        "buffered_animals": sim_animals,
        "travel_s": None if travel_s is None else float(travel_s),
        "oasis_type": oasis_type,
        "unit": unit,
        "farm_troops": farm,
    }

    if not unit or int(tribe or 0) not in UNIT_STATS or unit not in UNIT_STATS[int(tribe)]:
        return {**base, "min_n": None, "count": cap or CLEAR_MAX_COUNT, "over_cap": False, "surv_at_min": {}}

    if not sim_animals:
        return {**base, "min_n": 0, "count": floor, "over_cap": cap is not None and floor > cap, "surv_at_min": {}}

    levels = _clean_levels(smithy_levels)
    levels.setdefault(unit, max(0, min(20, int(smithy_level or 0))))
    has_extra = bool(extra_unit and extra_unit != unit and extra_unit in UNIT_STATS[int(tribe)])
    if has_extra:
        levels.setdefault(extra_unit, max(0, min(20, int(extra_smithy_level or 0))))
    tribe_units = UNIT_STATS[int(tribe)]
    farm_known = {k: v for k, v in farm.items() if k in tribe_units}

    def stage(n: int) -> tuple[bool, dict[str, int]]:
        wave = {unit: n}
        if has_extra:
            wave[extra_unit] = 1
        r1 = simulate_oasis_clear(tribe, wave, sim_animals, smithy_levels=levels, kind="raid")
        surv = {
            k: v - int(r1["defender_losses"].get(k, 0))
            for k, v in sim_animals.items()
            if v - int(r1["defender_losses"].get(k, 0)) > 0
        }
        if not surv:
            return True, surv
        if not farm_known:
            return False, surv
        r2 = simulate_oasis_clear(tribe, farm_known, surv, smithy_levels=levels, kind="raid")
        safe2 = (
            sum(int(v) for v in r2["attacker_losses"].values()) == 0
            and float(r2["off_loss_rate"]) < float(stage2_max_loss_rate)
        )
        return safe2, surv

    hi = 1
    while hi < 100_000 and not stage(hi)[0]:
        hi *= 2
    lo = max(1, hi // 2)
    ans = hi
    while lo <= hi:
        mid = (lo + hi) // 2
        if stage(mid)[0]:
            ans = mid
            hi = mid - 1
        else:
            lo = mid + 1
    # Safety can be non-monotonic around rounding edges: make sure ans is safe and ans-1 is not.
    while ans > 1 and ans < 100_000 and not stage(ans)[0]:
        ans += 1
    while ans > 1 and stage(ans - 1)[0]:
        ans -= 1

    count = max(floor, math.ceil(ans * margin))
    return {
        **base,
        "min_n": ans,
        "count": count,
        "over_cap": cap is not None and count > cap,
        "surv_at_min": stage(ans)[1],
        "smithy_levels": levels,
    }


# ---------------------------------------------------------------- HTML parsers


_OCCUPIED_RE = re.compile(r"(?<![未被])已佔領|(?<![未被])已占领|(?<!un)occupied\s+oasis", re.IGNORECASE)
_UNOCCUPIED_RE = re.compile(r"未[被]?佔領|未[被]?占领|無人綠[洲州]|无人绿[洲州]|unoccupied\s+oasis", re.IGNORECASE)
_EMPTY_TROOPS_RE = re.compile(r"^\s*(?:無|无|none|沒有|没有|no\s+troops|kein(?:e)?)\s*$", re.IGNORECASE)
_UNIT_SPRITE_RE = re.compile(r"\bu(\d+)\b")
_FIRST_INT_RE = re.compile(r"\d+")
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})


class _OasisHTMLParser(HTMLParser):
    """Extract occupied status and nature animal counts from position_details.php HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.in_troop_info = False
        self.troop_info_depth = 0
        self.found_troop_info = False
        self.in_village_info = False
        self.village_info_depth = 0
        self.has_owner_link = False
        self.in_tr = False
        self.tr_sprite: int | None = None
        self.tr_any_unit = False
        self.tr_cells: list[str] = []
        self.in_td = False
        self.td_buf: list[str] = []
        self.troop_text: list[str] = []
        self.all_text: list[str] = []
        self.animals: dict[str, int] = {}
        self.non_nature_unit_in_troops = False
        self.troop_tables: list[dict] = []
        self.cur_table: dict | None = None
        self.tr_units: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        is_void = tag.lower() in _VOID_TAGS
        if not is_void:
            self.depth += 1
        attr_map = dict(attrs)
        el_id = str(attr_map.get("id") or "")
        cls = str(attr_map.get("class") or "")
        href = str(attr_map.get("href") or "")

        if not self.in_troop_info and (el_id == "troop_info" or "troop_info" in cls.split()):
            self.in_troop_info = True
            self.troop_info_depth = self.depth
            self.found_troop_info = True
            self.cur_table = {"cls": cls, "rows": []}
            self.troop_tables.append(self.cur_table)
        if not self.in_village_info and el_id == "village_info":
            self.in_village_info = True
            self.village_info_depth = self.depth

        if self.in_village_info and tag == "a" and ("spieler.php" in href or "/profile/" in href):
            self.has_owner_link = True

        if self.in_troop_info:
            if tag == "tr":
                self.in_tr = True
                self.tr_sprite = None
                self.tr_any_unit = False
                self.tr_cells = []
            elif tag in ("td", "th") and self.in_tr:
                self.in_td = True
                self.td_buf = []
            if cls:
                match = _UNIT_SPRITE_RE.search(cls)
                if match:
                    sprite_id = int(match.group(1))
                    if sprite_id in SPRITE_TO_ANIMAL:
                        self.tr_sprite = sprite_id
                    else:
                        self.non_nature_unit_in_troops = True
                    self.tr_any_unit = True
                    self.tr_units.append(sprite_id)

    def handle_endtag(self, tag: str) -> None:
        if self.in_troop_info:
            if tag in ("td", "th") and self.in_td:
                self.tr_cells.append("".join(self.td_buf).strip())
                self.in_td = False
                self.td_buf = []
            elif tag == "tr" and self.in_tr:
                if self.cur_table is not None:
                    self.cur_table["rows"].append({"units": list(self.tr_units), "cells": list(self.tr_cells)})
                if self.tr_sprite is not None:
                    animal = SPRITE_TO_ANIMAL[self.tr_sprite]
                    count = _extract_row_count(self.tr_cells)
                    if count > 0:
                        self.animals[animal] = self.animals.get(animal, 0) + count
                self.in_tr = False
                self.tr_units = []
                self.tr_sprite = None
                self.tr_cells = []
            if self.depth == self.troop_info_depth:
                self.in_troop_info = False
                self.cur_table = None
        if self.in_village_info and self.depth == self.village_info_depth:
            self.in_village_info = False
        if tag.lower() not in _VOID_TAGS:
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if data:
            self.all_text.append(data)
            if self.in_troop_info:
                self.troop_text.append(data)
                if self.in_td:
                    self.td_buf.append(data)


def _extract_row_count(cells: list[str]) -> int:
    for cell in cells:
        cleaned = re.sub(r"[\s,\u00a0\u200e\u200f\u202a-\u202e\u2066-\u2069]+", "", cell)
        if cleaned.isdigit():
            return int(cleaned)
    for cell in cells:
        match = _FIRST_INT_RE.search(cell.replace(",", ""))
        if match:
            return int(match.group(0))
    return 0


_EMPTY_CELL_RE = re.compile(r"^(?:無|无|none|沒有|没有|no\s*troops|kein(?:e)?)$", re.IGNORECASE)
_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _row_count(cells: list[str]) -> int:
    for cell in cells:
        cleaned = re.sub(r"[\s,\u00a0\u200e\u200f\u202a-\u202e\u2066-\u2069]+", "", cell)
        if cleaned.isdigit():
            return int(cleaned)
    return 0


def parse_oasis_details_html(html: str) -> dict:
    """Parse oasis details HTML into status ('ok' | 'occupied' | 'unreadable') and animals.

    Uses the animals table (table#troop_info, not the reports table which shares that id).
    This server writes an empty oasis as a row "無" plus a simulator link, and titles it
    "未被佔領的綠州".
    """
    if not html or not html.strip():
        return {"status": "unreadable", "reason": "empty html", "animals": {}, "oasis_type": None}
    oasis_type = parse_oasis_type(html)
    parser = _OasisHTMLParser()
    parser.feed(html)
    full_text = _BIDI_RE.sub("", " ".join(parser.all_text))
    is_unoccupied = bool(_UNOCCUPIED_RE.search(full_text))
    is_occupied = bool(_OCCUPIED_RE.search(full_text)) or parser.has_owner_link
    if is_occupied and not is_unoccupied:
        return {"status": "occupied", "animals": {}, "oasis_type": oasis_type}

    tables = [t for t in parser.troop_tables if "rep" not in str(t.get("cls") or "").split()]
    if not tables:
        return {"status": "unreadable", "reason": "troop_info missing", "animals": {}, "oasis_type": oasis_type}
    animals: dict[str, int] = {}
    saw_empty = False
    saw_other_units = False
    for table in tables:
        for row in table["rows"]:
            units = row["units"]
            nature = [u for u in units if u in SPRITE_TO_ANIMAL]
            if any(u not in SPRITE_TO_ANIMAL for u in units):
                saw_other_units = True
            if nature:
                count = _row_count(row["cells"])
                if count > 0:
                    name = SPRITE_TO_ANIMAL[nature[0]]
                    animals[name] = animals.get(name, 0) + count
            elif not units and any(_EMPTY_CELL_RE.match(_BIDI_RE.sub("", c).strip()) for c in row["cells"]):
                saw_empty = True
    if animals:
        return {"status": "ok", "animals": animals, "oasis_type": oasis_type}
    if saw_other_units:
        return {"status": "occupied", "animals": {}, "oasis_type": oasis_type}
    if saw_empty or is_unoccupied:
        return {"status": "ok", "animals": {}, "oasis_type": oasis_type}
    return {"status": "unreadable", "reason": "troop_info unrecognised", "animals": {}, "oasis_type": oasis_type}




_RESOURCE_ICON = {"r1": "wood", "r2": "clay", "r3": "iron", "r4": "crop"}
_RESOURCE_ICON_RE = re.compile(r"\br([1-4])\b")


class _DistributionParser(HTMLParser):
    """Collect oasis resource bonuses from table#distribution (icon r1..r4 + percentage)."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.in_dist = False
        self.dist_depth = 0
        self.in_tr = False
        self.tr_res: str | None = None
        self.in_val = False
        self.val_buf: list[str] = []
        self.tr_val: str | None = None
        self.rows: list[tuple[str, int | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        is_void = tag.lower() in _VOID_TAGS
        if not is_void:
            self.depth += 1
        attr_map = dict(attrs)
        el_id = str(attr_map.get("id") or "")
        cls = str(attr_map.get("class") or "")
        if not self.in_dist and el_id == "distribution":
            self.in_dist = True
            self.dist_depth = self.depth
            return
        if not self.in_dist:
            return
        if tag == "tr":
            self.in_tr = True
            self.tr_res = None
            self.tr_val = None
        elif self.in_tr:
            match = _RESOURCE_ICON_RE.search(cls)
            if match and self.tr_res is None:
                self.tr_res = _RESOURCE_ICON["r" + match.group(1)]
            if tag in ("td", "th") and "val" in cls.split():
                self.in_val = True
                self.val_buf = []

    def handle_endtag(self, tag: str) -> None:
        if self.in_dist:
            if tag in ("td", "th") and self.in_val:
                self.tr_val = "".join(self.val_buf)
                self.in_val = False
            elif tag == "tr" and self.in_tr:
                if self.tr_res is not None:
                    text = _BIDI_RE.sub("", self.tr_val or "")
                    m = _FIRST_INT_RE.search(text)
                    self.rows.append((self.tr_res, int(m.group(0)) if m else None))
                self.in_tr = False
            if self.depth == self.dist_depth and tag.lower() not in _VOID_TAGS:
                self.in_dist = False
        if tag.lower() not in _VOID_TAGS:
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.in_val and data:
            self.val_buf.append(data)


def parse_oasis_resource_bonuses(html: str) -> dict[str, int | None]:
    """Resource bonuses of an oasis from table#distribution, e.g. {'clay': 25, 'crop': 25}."""
    if not html:
        return {}
    parser = _DistributionParser()
    try:
        parser.feed(html)
    except Exception:
        return {}
    out: dict[str, int | None] = {}
    for res, pct in parser.rows:
        out[res] = pct
    return out


def oasis_type_from_bonuses(bonuses: dict | None) -> str | None:
    """Map resource bonuses to 'wood' | 'wood_crop' | 'clay' | ... | 'crop' | 'crop50' | None."""
    if not bonuses:
        return None
    present = {k for k in bonuses if k in ("wood", "clay", "iron", "crop")}
    base = [k for k in ("wood", "clay", "iron") if k in present]
    if len(base) > 1:
        return None
    if base:
        return f"{base[0]}_crop" if "crop" in present else base[0]
    if "crop" in present:
        pct = bonuses.get("crop")
        return "crop50" if pct is not None and int(pct) >= 50 else "crop"
    return None


def parse_oasis_type(html: str) -> str | None:
    """Oasis resource type from #distribution in position_details HTML, or None if unreadable."""
    return oasis_type_from_bonuses(parse_oasis_resource_bonuses(html))

def _sprite_to_tribe_unit(sprite_id: int) -> tuple[int, str] | None:
    for low, high, tribe in SPRITE_TRIBE:
        if low <= sprite_id <= high:
            return tribe, f"t{sprite_id - low + 1}"
    return None


class _SmithyHTMLParser(HTMLParser):
    """Extract per-unit upgrade levels from build.php?gid=13 HTML."""

    def __init__(self, tribe: int | None = None) -> None:
        super().__init__()
        self.wanted_tribe = tribe
        self.depth = 0
        self.has_smithy_marker = False
        self.in_research = False
        self.research_depth = 0
        self.research_unit: str | None = None
        self.in_level = False
        self.level_depth = 0
        self.level_buf: list[str] = []
        self.levels: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        is_void = tag.lower() in _VOID_TAGS
        if not is_void:
            self.depth += 1
        attr_map = dict(attrs)
        cls = str(attr_map.get("class") or "")
        tokens = set(cls.split())

        if "gid13" in tokens:
            self.has_smithy_marker = True

        if not self.in_research and "research" in tokens:
            self.in_research = True
            self.research_depth = self.depth
            self.research_unit = None
            self.has_smithy_marker = True

        if self.in_research:
            if cls and self.research_unit is None:
                match = _UNIT_SPRITE_RE.search(cls)
                if match:
                    mapped = _sprite_to_tribe_unit(int(match.group(1)))
                    if mapped is not None:
                        u_tribe, u_field = mapped
                        if self.wanted_tribe is None or u_tribe == self.wanted_tribe:
                            self.research_unit = u_field
            if not self.in_level and "level" in tokens:
                self.in_level = True
                self.level_depth = self.depth
                self.level_buf = []

    def handle_endtag(self, tag: str) -> None:
        if self.in_level and self.depth == self.level_depth:
            text = "".join(self.level_buf).strip()
            # "等級 15 + 1" -> current completed level is 15 (the first integer).
            match = _FIRST_INT_RE.search(text)
            if match and self.research_unit:
                lvl = max(0, min(20, int(match.group(0))))
                self.levels[self.research_unit] = lvl
            self.in_level = False
            self.level_buf = []
        if self.in_research and self.depth == self.research_depth:
            self.in_research = False
            self.research_unit = None
        if tag.lower() not in _VOID_TAGS:
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.in_level and data:
            self.level_buf.append(data)


def parse_smithy_html(html: str, tribe: int | None = None) -> dict:
    """Parse build.php?gid=13 HTML into {'status': 'ok' | 'missing', 'levels': {'t4': 15, ...}}."""
    if not html or not html.strip():
        return {"status": "missing", "levels": {}}
    parser = _SmithyHTMLParser(tribe=tribe)
    parser.feed(html)
    if not parser.has_smithy_marker:
        return {"status": "missing", "levels": {}}
    return {"status": "ok", "levels": dict(parser.levels)}


# ---------------------------------------------------------------- Playwright readers


OASIS_READ_GAP_SECONDS = 1.0
OASIS_RETRY_WAIT_MS = 1500
OASIS_FAIL_DUMP = "/private/tmp/oasis-parse-fail.html"
_last_oasis_read_at = 0.0

_OASIS_WAIT_SELECTOR = (
    "#troop_info, table.troop_info, #tileDetails #troop_info, .tileDetails #troop_info, "
    "#content.positionDetails table#troop_info, #village_info"
)
_OASIS_SNAPSHOT_JS = r'''() => {
    const roots = [];
    for (const sel of ['#tileDetails', '.tileDetails', '#content.positionDetails', '#content']) {
        for (const node of document.querySelectorAll(sel)) {
            if (!roots.some((r) => r.contains(node))) roots.push(node);
        }
    }
    const parts = roots.map((n) => n.outerHTML);
    parts.push(document.documentElement ? document.documentElement.outerHTML : '');
    const heads = [...document.querySelectorAll('h1, .titleInHeader, #dialogContent h1, .dialog h1')]
        .map((n) => (n.textContent || '').trim()).filter(Boolean).slice(0, 8);
    const cx = document.querySelector('.coordinateX');
    const cy = document.querySelector('.coordinateY');
    return {
        url: location.href,
        title: document.title || '',
        headings: heads,
        cx: cx ? (cx.textContent || '') : '',
        cy: cy ? (cy.textContent || '') : '',
        parts: parts,
        html: parts.join('\n'),
    };
}'''

_COORD_PAIR_RE = re.compile(
    r"[\(（]\s*([\-−–—]?\s*\d+)\s*[|｜]\s*([\-−–—]?\s*\d+)\s*[\)）]"
)


def _coord_int(text: str) -> int | None:
    cleaned = re.sub(r"[\s\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", str(text or ""))
    cleaned = cleaned.replace("−", "-").replace("–", "-").replace("—", "-")
    try:
        return int(cleaned)
    except ValueError:
        return None


def oasis_page_coords(snapshot: dict) -> tuple[int, int] | None:
    """Coordinates the oasis page shows, from .coordinateX/.coordinateY or a heading '(x|y)'."""
    cx = _coord_int(snapshot.get("cx"))
    cy = _coord_int(snapshot.get("cy"))
    if cx is not None and cy is not None and (snapshot.get("cx") or "").strip() and (snapshot.get("cy") or "").strip():
        return cx, cy
    for heading in snapshot.get("headings") or []:
        match = _COORD_PAIR_RE.search(str(heading))
        if match:
            hx, hy = _coord_int(match.group(1)), _coord_int(match.group(2))
            if hx is not None and hy is not None:
                return hx, hy
    return None


def _safe_url(url: str) -> str:
    """Drop the host and anything but the path and x/y query, so logs carry no host."""
    try:
        from urllib.parse import urlsplit, parse_qsl, urlencode
        parts = urlsplit(str(url or ""))
        query = [(k, v) for k, v in parse_qsl(parts.query) if k in ("x", "y", "d", "gid", "id")]
        return parts.path + ("?" + urlencode(query) if query else "")
    except Exception:
        return ""


def _save_oasis_fail(snapshot: dict, x: int, y: int, reason: str) -> None:
    try:
        html = str(snapshot.get("html") or "")
        html = re.sub(r"<script\b[^>]*>.*?<\/script>", "", html, flags=re.I | re.S)
        html = re.sub(r"<input\b[^>]*type=[\"']?hidden[^>]*>", "", html, flags=re.I)
        html = re.sub(r"(checksum|token|csrf|password|cookie)[^\"'\s>]*[\"']?\s*[:=]\s*[\"']?[^\"'\s>&]+", r"\1=<redacted>", html, flags=re.I)
        header = (
            f"<!-- oasis parse fail {time.strftime('%Y-%m-%d %H:%M:%S')} target={int(x)}|{int(y)} "
            f"reason={reason} url={_safe_url(snapshot.get('url'))} title={str(snapshot.get('title') or '')[:120]} "
            f"headings={[str(h)[:80] for h in (snapshot.get('headings') or [])]} -->\n"
        )
        budget = 20_000 - len(header.encode("utf-8"))
        body = html.encode("utf-8")[:max(0, budget)].decode("utf-8", errors="ignore")
        with open(OASIS_FAIL_DUMP, "w", encoding="utf-8") as handle:
            handle.write(header + body)
    except Exception as error:
        print(f"farm clear oasis dump failed: {type(error).__name__}", flush=True)


def _read_oasis_once(page, url: str, x: int, y: int, wait_until: str) -> tuple[dict, dict]:
    page.goto(url, wait_until=wait_until)
    try:
        page.wait_for_selector(_OASIS_WAIT_SELECTOR, timeout=8_000)
    except Exception:
        pass
    snapshot = page.evaluate(_OASIS_SNAPSHOT_JS) or {}
    parsed = {"status": "unreadable", "reason": "empty html", "animals": {}}
    candidates = snapshot.get("parts")
    if not isinstance(candidates, list):
        candidates = [str(snapshot.get("html") or "")]
    for candidate in candidates:
        attempt = parse_oasis_details_html(str(candidate or ""))
        if attempt.get("status") in ("ok", "occupied"):
            parsed = attempt
            break
        if parsed.get("reason") == "empty html":
            parsed = attempt
    if not parsed.get("oasis_type"):
        for candidate in candidates:
            found_type = parse_oasis_type(str(candidate or ""))
            if found_type:
                parsed["oasis_type"] = found_type
                break
    parsed.setdefault("oasis_type", None)
    shown = oasis_page_coords(snapshot)
    parsed["shown"] = shown
    if shown is not None and shown != (int(x), int(y)):
        return {"status": "unreadable", "reason": f"stale page shows {shown[0]}|{shown[1]}", "animals": {}, "shown": shown}, snapshot
    return parsed, snapshot


def read_oasis_animals(page, x: int, y: int) -> dict:
    """Open position_details.php?x=&y= and read unoccupied oasis animals.

    Waits for the troop table, checks the page shows the target coordinates, and
    retries once with a fresh load. A failure after the retry saves a scrubbed
    HTML snippet to OASIS_FAIL_DUMP.
    """
    global _last_oasis_read_at
    x, y = int(x), int(y)
    url = f"{SERVER.rstrip('/')}/position_details.php?x={x}&y={y}"
    gap = OASIS_READ_GAP_SECONDS - (time.monotonic() - _last_oasis_read_at)
    if _last_oasis_read_at and gap > 0:
        try:
            page.wait_for_timeout(int(gap * 1000))
        except Exception:
            time.sleep(gap)
    attempts = []
    snapshot: dict = {}
    parsed: dict = {"status": "unreadable", "reason": "not read", "animals": {}}
    try:
        for index, wait_until in enumerate(("domcontentloaded", "load")):
            if index:
                try:
                    page.wait_for_timeout(OASIS_RETRY_WAIT_MS)
                except Exception:
                    time.sleep(OASIS_RETRY_WAIT_MS / 1000)
            try:
                parsed, snapshot = _read_oasis_once(page, url, x, y, wait_until)
            except Exception as error:
                parsed, snapshot = {"status": "unreadable", "reason": f"{type(error).__name__}: {error}"[:120], "animals": {}}, snapshot
            attempts.append(str(parsed.get("reason") or parsed.get("status")))
            if parsed.get("status") in ("ok", "occupied"):
                if index:
                    print(f"farm clear oasis read retry ok {x}|{y} first={attempts[0]}", flush=True)
                return parsed
    finally:
        _last_oasis_read_at = time.monotonic()
    reason = str(parsed.get("reason") or "unreadable")
    print(
        f"farm clear oasis read failed {x}|{y} attempts={attempts} url={_safe_url(snapshot.get('url'))} "
        f"title={str(snapshot.get('title') or '')[:80]!r} headings={[str(h)[:60] for h in (snapshot.get('headings') or [])]}",
        flush=True,
    )
    _save_oasis_fail(snapshot, x, y, reason)
    return {"status": "unreadable", "reason": reason, "animals": {}, "oasis_type": None}


def read_smithy_levels(page, village_id, tribe: int | None = None) -> dict:
    """Open the village's Smithy (gid=13) and read all unit upgrade levels."""
    if not village_id:
        return {"status": "missing", "levels": {}}
    urls = [
        f"{SERVER}/build.php?gid=13&newdid={int(village_id)}",
        f"{SERVER}/building?id=13&newdid={int(village_id)}",
    ]
    for url in urls:
        try:
            _goto(page, url)
            try:
                page.locator("#build").first.wait_for(timeout=5_000)
            except Exception:
                continue
            html = page.evaluate(
                """() => {
                    const node = document.querySelector('#build') || document.body;
                    return node ? node.outerHTML : '';
                }"""
            ) or ""
            parsed = parse_smithy_html(str(html), tribe=tribe)
            if parsed.get("status") == "ok":
                return parsed
        except Exception:
            continue
    return {"status": "missing", "levels": {}}
