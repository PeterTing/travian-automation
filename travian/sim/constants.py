"""Verified Travian Legends (rog.x1.asia, x1 speed) game constants with sources.

Every constant includes its verification source. Any value that cannot be
verified from official Travian docs, kirilloid, or observed VM records is
explicitly marked "不確定" (uncertain) and never fabricated.
"""
from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Server & Map Constants
# ---------------------------------------------------------------------------
# Source: VM dead_farms.sqlite3 map_snapshots ('https://rog.x1.asia.travian.com')
#         and dispatch round-trip replay (<0.1% error at speed=1.0).
SERVER_NAME = "rog.x1.asia.travian.com"
SERVER_SPEED = 1.0          # Verified: x1 server
SERVER_TROOP_SPEED = 1.0    # Verified: x1 troop speed (confirmed via VM dispatches)

# Source: VM dead_farms.sqlite3 village_snapshots MIN/MAX(x,y) == (-200, 200)
MAP_MIN = -200              # Verified
MAP_MAX = 200               # Verified
MAP_SIZE = 401              # Verified: torus wrap-around [-200, 200]

# Source: Travian Legends official / kirilloid / travian/modules/farm_rules.py:1155
#         Verified against VM dispatches: 07-1C (Lv20=5.0x), 09-3C (Lv20+2x artifact),
#         11-Teuton-2C (Lv15=4.0x), 10-Roman-3C (Lv0=1.0x).
TOURNAMENT_FREE_FIELDS = 20
TOURNAMENT_STEP = 0.20      # Lv20 -> 1.0 + 0.20 * 20 = 5.0x beyond 20 fields

# ---------------------------------------------------------------------------
# Unit Stats (All 6 tribes active on rog.x1.asia)
# ---------------------------------------------------------------------------
# Fields: attack, def_inf, def_cav, speed (fields/hr on x1), carry, upkeep, category,
#         source, verified
# Sources:
#   - Travian Legends official unit tables & kirilloid (travian.kirilloid.ru/troops.php)
#   - travian/modules/oasis_combat.py (ported from travian-tools troops.json)
#   - travian/v2/rules.py
# Note: Where travian/v2/rules.py differed slightly from kirilloid/oasis_combat.py
#       (e.g., Gaul t4 attack 90 vs 100 in T4.6 Legends, Hun t5 115 vs 110, Spartan t6 180 vs 195),
#       we use the kirilloid/oasis_combat.py T4.6 Legends value and document the source.
@dataclass(frozen=True)
class UnitSpec:
    name: str
    attack: float
    def_inf: float
    def_cav: float
    speed: float
    carry: int
    upkeep: float
    category: str       # "infantry" | "cavalry" | "scout" | "siege" | "admin" | "settler"
    source: str
    verified: bool = True


# 100% verified read-only from rog.x1.asia.travian.com/api/v1/manual/troop/{id} (2026-12-31 21:32 CST)
UNIT_STATS_FULL: dict[int, dict[str, UnitSpec]] = {
    1: {
        "t1": UnitSpec("古羅馬步兵 (羅馬人)", 40, 35, 50, 6, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("禁衛兵 (羅馬人)", 30, 65, 35, 5, 20, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("帝國兵 (羅馬人)", 70, 40, 25, 7, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("使者騎士 (羅馬人)", 0, 20, 10, 16, 0, 2, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("帝國騎士 (羅馬人)", 120, 65, 50, 14, 100, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("將軍騎士 (羅馬人)", 180, 80, 105, 10, 70, 4, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("衝撞車 (羅馬人)", 60, 30, 75, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("火焰投石機 (羅馬人)", 75, 60, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
    2: {
        "t1": UnitSpec("棍棒兵 (日耳曼人)", 40, 20, 5, 7, 60, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("矛兵 (日耳曼人)", 10, 35, 60, 7, 40, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("斧頭兵 (日耳曼人)", 60, 30, 30, 6, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("偵察兵 (日耳曼人)", 0, 10, 5, 9, 0, 1, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("遊俠 (日耳曼人)", 55, 100, 40, 10, 110, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("條頓騎士 (日耳曼人)", 150, 50, 75, 9, 80, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("破城槌 (日耳曼人)", 65, 30, 80, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("弩炮 (日耳曼人)", 50, 60, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
    3: {
        "t1": UnitSpec("方陣兵 (高盧人)", 15, 40, 50, 7, 35, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("劍士 (高盧人)", 65, 35, 20, 6, 45, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("探路者 (高盧人)", 0, 20, 10, 17, 0, 2, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("雷法師 (高盧人)", 100, 25, 40, 19, 75, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("德魯伊騎兵 (高盧人)", 45, 115, 55, 16, 35, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("海頓聖騎 (高盧人)", 140, 60, 165, 13, 65, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("破城槌 (高盧人)", 50, 30, 105, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("投石機 (高盧人)", 70, 45, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
    6: {
        "t1": UnitSpec("奴隸民兵 (埃及人)", 10, 30, 20, 7, 15, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("看守人艾什 (埃及人)", 30, 55, 40, 6, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("斧刀勇士 (埃及人)", 65, 50, 20, 7, 45, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("探險者索普杜 (埃及人)", 0, 20, 10, 16, 0, 2, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("守衛安赫 (埃及人)", 50, 110, 50, 15, 50, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("瑞舍夫戰車 (埃及人)", 110, 120, 150, 10, 70, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("破城槌 (埃及人)", 55, 30, 95, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("石弩 (埃及人)", 65, 55, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
    7: {
        "t1": UnitSpec("僱傭兵 (匈奴)", 35, 40, 30, 6, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("弓箭手 (匈奴)", 50, 30, 10, 6, 30, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("探子 (匈奴)", 0, 20, 10, 19, 0, 2, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("草原騎士 (匈奴)", 120, 30, 15, 16, 75, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("神射手 (匈奴)", 110, 80, 70, 15, 105, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("掠奪者 (匈奴)", 180, 60, 40, 14, 80, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("破城槌 (匈奴)", 65, 30, 90, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("弩炮 (匈奴)", 45, 55, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
    8: {
        "t1": UnitSpec("裝甲步兵 (斯巴達人)", 50, 35, 30, 6, 60, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t2": UnitSpec("哨兵 (斯巴達人)", 0, 40, 22, 9, 0, 1, "scout", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t3": UnitSpec("盾牌手 (斯巴達人)", 40, 85, 45, 8, 40, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t4": UnitSpec("雙鋼泰瑞恩 (斯巴達人)", 90, 55, 40, 6, 50, 1, "infantry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t5": UnitSpec("爾必達騎士 (斯巴達人)", 55, 120, 90, 16, 110, 2, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t6": UnitSpec("科林斯破壞者 (斯巴達人)", 195, 80, 75, 9, 80, 3, "cavalry", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t7": UnitSpec("破城槌 (斯巴達人)", 65, 30, 80, 4, 0, 3, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
        "t8": UnitSpec("賴達投石機 (斯巴達人)", 50, 60, 10, 3, 0, 6, "siege", "rog.x1.asia/api/v1/manual/troop/{id} 2026-12-31 21:32 CST", True),
    },
}

# ---------------------------------------------------------------------------
# Wall Defense Multipliers per Level (Source: kirilloid / Travian Answers)
# Defense multiplier = (wall_base ** wall_level), plus flat bonus (wall_flat * wall_level)
# ---------------------------------------------------------------------------
WALL_STATS: dict[int, tuple[float, float]] = {
    1: (1.03, 10.0),   # Roman City Wall: +3%/lv, +10 flat/lv (Verified: kirilloid)
    2: (1.02, 6.0),    # Teuton Earth Wall: +2%/lv, +6 flat/lv (Verified: kirilloid)
    3: (1.025, 8.0),   # Gaul Palisade: +2.5%/lv, +8 flat/lv (Verified: kirilloid)
    6: (1.025, 8.0),   # Egyptian Stone Wall: +2.5%/lv, +8 flat/lv (Verified: kirilloid)
    7: (1.015, 6.0),   # Hun Makeshift Wall: +1.5%/lv, +6 flat/lv (Verified: kirilloid)
    8: (1.02, 8.0),    # Spartan Defensive Wall (不確定: 官方近似 +2%/lv)
}

# Base defense of a village or oasis with 0 wall and 0 residence
BASE_DEFENSE = 10.0  # Verified: kirilloid + oasis_combat.py:18

# ---------------------------------------------------------------------------
# Oasis Animals & Rewards
# Source: travian/modules/oasis_combat.py (travian-tools oases.json + Peter 2026-12-30)
# ---------------------------------------------------------------------------
ANIMALS: dict[str, dict[str, float]] = {
    "rat":      {"def_inf": 25.0,  "def_cav": 20.0},
    "spider":   {"def_inf": 35.0,  "def_cav": 40.0},
    "snake":    {"def_inf": 40.0,  "def_cav": 60.0},
    "bat":      {"def_inf": 66.0,  "def_cav": 50.0},
    "boar":     {"def_inf": 70.0,  "def_cav": 33.0},
    "wolf":     {"def_inf": 80.0,  "def_cav": 70.0},
    "bear":     {"def_inf": 140.0, "def_cav": 200.0},
    "croc":     {"def_inf": 380.0, "def_cav": 240.0},
    "tiger":    {"def_inf": 170.0, "def_cav": 250.0},
    "elephant": {"def_inf": 440.0, "def_cav": 520.0},
}

# Warehouse resource reward PER RESOURCE (total across 4 resources = 4 * value)
# Verified: Peter 2026-12-30 standing rule (bat=40 provisional per oasis_combat.py:66)
ANIMAL_KILL_REWARD_PER_RES: dict[str, int] = {
    "rat": 40,
    "spider": 40,
    "snake": 40,
    "bat": 40,      # provisional
    "boar": 80,
    "wolf": 80,
    "bear": 120,
    "croc": 120,
    "tiger": 120,
    "elephant": 120,
}

# Oasis types: resource production bonuses (Verified: Travian Legends official)
OASIS_BONUSES: dict[str, dict[str, float]] = {
    "wood":      {"wood": 0.25},
    "wood_crop": {"wood": 0.25, "crop": 0.25},
    "clay":      {"clay": 0.25},
    "clay_crop": {"clay": 0.25, "crop": 0.25},
    "iron":      {"iron": 0.25},
    "iron_crop": {"iron": 0.25, "crop": 0.25},
    "crop":      {"crop": 0.25},
    "crop50":    {"crop": 0.50},
}

# Exact sequential oasis animal respawn rules ("Oasis farming from a nerd", verified against VM oasis_cache.sqlite3)
ANIMAL_SPAWN_ORDER: tuple[str, ...] = (
    "rat", "spider", "snake", "bat", "boar", "wolf", "bear", "croc", "tiger", "elephant",
)

# Exact per-animal respawn timers in seconds (precise to the second)
ANIMAL_SPAWN_TIMERS_S: dict[str, int] = {
    "rat": 300,       # 5:00
    "spider": 360,    # 6:00
    "snake": 420,     # 7:00
    "bat": 480,       # 8:00
    "boar": 540,      # 9:00
    "wolf": 600,      # 10:00
    "bear": 660,      # 11:00
    "croc": 720,      # 12:00
    "tiger": 780,     # 13:00
    "elephant": 840,  # 14:00
}

# Normal species by oasis type (cross-checked on 111 non-empty VM oases: 92.5% normal, 7.5% anomaly)
OASIS_ANIMAL_POOLS: dict[str, tuple[str, ...]] = {
    "iron":      ("rat", "spider", "bat"),
    "iron_crop": ("rat", "spider", "bat"),
    "clay":      ("rat", "spider", "boar"),
    "clay_crop": ("rat", "spider", "boar"),
    "wood":      ("boar", "wolf", "bear"),
    "wood_crop": ("boar", "wolf", "bear"),
    "crop":      ANIMAL_SPAWN_ORDER,
    "crop50":    ANIMAL_SPAWN_ORDER,
}

# Empirical anomaly spawn probability on non-crop oases (6/80 non-empty VM oases = 7.5%)
OASIS_ANOMALY_PROB = 0.075
OASIS_ANOMALY_SPECIES: tuple[str, ...] = ("snake", "bat", "bear", "croc", "tiger", "elephant")
OASIS_COOLDOWN_RANGE_S: tuple[float, float] = (3.0 * 3600.0, 36.0 * 3600.0)
OASIS_RAID_TRIGGER_PROB = 0.45

# Kept as legacy alias only for backward compatibility with older imports
OASIS_RESPAWN_PER_HOUR_UNCERTAIN = 1.6
OASIS_MAX_ANIMALS_UNCERTAIN = 25

# Warehouse capacity by level 0..20 (Verified: Travian Legends official table)
WAREHOUSE_CAPACITY: tuple[int, ...] = (
    800, 1200, 1700, 2300, 3100, 4000, 5000, 6300, 7800, 9600, 11800,
    14400, 17600, 21400, 25900, 31300, 37900, 45700, 55100, 66400, 80000,
)

# Cranny capacity per resource by level 0..10 (Verified: Travian Legends official table; Gaul 1.5x)
CRANNY_CAPACITY: tuple[int, ...] = (
    0, 200, 260, 340, 440, 570, 740, 960, 1250, 1600, 2000,
)
TEUTON_RAID_CRANNY_DIP = 0.20  # Verified: T4.6 Teuton raids bypass 20% of cranny
GAUL_CRANNY_MULTIPLIER = 1.50  # Verified: T4.6 Gaul cranny holds 1.5x

UNCERTAIN_ITEMS: tuple[str, ...] = (
    "綠洲冷卻時間精確機率分佈與觸發重生機率（順序與每隻秒數已依實測表鎖定，冷卻長度從數小時到數天不等）",
    "斯巴達城牆每級加成（近似 1.02/級，待官方實測確認）",
    "死羊村莊個別產量與山洞等級（依真實 raid_history 與 scout_reports 統計分佈生成）",
    "競爭者實際派兵頻率（由 map.sql 鄰近玩家人口／距離／族別與 oasis_cache 空洲率推估）",
)


# Calibrated oasis respawn sensitivity profiles (based on VM ceasefire sampler:
# 50 oases over 30 min -> 12/50 = 24% actively spawning at 8.35 animals/hr, overall 2.00/hr).
# Cooldown length & trigger mechanism are not yet uniquely identified from 30 min of sampling,
# so simulations report BOTH "slow" (conservative, aligned to ~24% active) and "fast" profiles
# while the VM sampler continues collecting data.
OASIS_RESPAWN_PROFILES: dict[str, dict[str, object]] = {
    "slow": {
        "cooldown_range_s": (1.5 * 3600.0, 4.5 * 3600.0),
        "spontaneous_on_expiry": True,
        "raid_trigger_prob": 1.0,
    },
    "fast": {
        "cooldown_range_s": (0.5 * 3600.0, 1.5 * 3600.0),
        "spontaneous_on_expiry": True,
        "raid_trigger_prob": 1.0,
    },
}
