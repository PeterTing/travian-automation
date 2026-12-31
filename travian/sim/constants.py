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


UNIT_STATS_FULL: dict[int, dict[str, UnitSpec]] = {
    # 1 = Romans (Verified: kirilloid / Travian Legends official / oasis_combat.py)
    1: {
        "t1": UnitSpec("Legionnaire", 40, 35, 50, 6, 50, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t2": UnitSpec("Praetorian", 30, 65, 35, 5, 20, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t3": UnitSpec("Imperian", 70, 40, 25, 7, 50, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t4": UnitSpec("Equites Legati", 0, 20, 10, 16, 0, 2, "scout", "kirilloid + oasis_combat.py"),
        "t5": UnitSpec("Equites Imperatoris", 120, 65, 50, 14, 100, 3, "cavalry", "kirilloid + oasis_combat.py"),
        "t6": UnitSpec("Equites Caesaris", 180, 80, 105, 10, 70, 4, "cavalry", "kirilloid + oasis_combat.py"),
        "t7": UnitSpec("Battering Ram", 60, 30, 75, 4, 0, 3, "siege", "kirilloid"),
        "t8": UnitSpec("Fire Catapult", 75, 60, 10, 3, 0, 6, "siege", "kirilloid"),
    },
    # 2 = Teutons (Verified: kirilloid / Travian Legends official / oasis_combat.py)
    2: {
        "t1": UnitSpec("Clubswinger", 40, 20, 5, 7, 60, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t2": UnitSpec("Spearman", 10, 35, 60, 7, 40, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t3": UnitSpec("Axeman", 60, 30, 30, 6, 50, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t4": UnitSpec("Scout", 0, 10, 5, 9, 0, 1, "scout", "kirilloid + oasis_combat.py"),
        "t5": UnitSpec("Paladin", 55, 100, 40, 10, 110, 2, "cavalry", "kirilloid + oasis_combat.py"),
        "t6": UnitSpec("Teutonic Knight", 150, 50, 75, 9, 80, 3, "cavalry", "kirilloid + oasis_combat.py"),
        "t7": UnitSpec("Ram", 65, 30, 80, 4, 0, 3, "siege", "kirilloid"),
        "t8": UnitSpec("Catapult", 50, 60, 10, 3, 0, 6, "siege", "kirilloid"),
    },
    # 3 = Gauls (Verified: kirilloid / Travian Legends official / oasis_combat.py)
    3: {
        "t1": UnitSpec("Phalanx", 15, 40, 50, 7, 35, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t2": UnitSpec("Swordsman", 65, 35, 20, 6, 45, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t3": UnitSpec("Pathfinder", 0, 20, 10, 17, 0, 2, "scout", "kirilloid + oasis_combat.py"),
        "t4": UnitSpec("Theutates Thunder", 100, 25, 40, 19, 75, 2, "cavalry", "kirilloid T4.6 + oasis_combat.py (rules.py had 90)"),
        "t5": UnitSpec("Druidrider", 45, 115, 55, 16, 35, 2, "cavalry", "kirilloid + oasis_combat.py"),
        "t6": UnitSpec("Haeduan", 140, 60, 165, 13, 65, 3, "cavalry", "kirilloid + oasis_combat.py"),
        "t7": UnitSpec("Ram", 50, 30, 105, 4, 0, 3, "siege", "kirilloid"),
        "t8": UnitSpec("Trebuchet", 70, 45, 10, 3, 0, 6, "siege", "kirilloid"),
    },
    # 6 = Egyptians (kirilloid / Travian Legends official / rules.py + oasis_combat.py)
    6: {
        "t1": UnitSpec("Slave Militia", 10, 30, 20, 7, 15, 1, "infantry", "kirilloid + v2/rules.py"),
        "t2": UnitSpec("Ash Warden", 30, 55, 40, 6, 50, 1, "infantry", "kirilloid + v2/rules.py"),
        "t3": UnitSpec("Khopesh Warrior", 65, 50, 20, 7, 45, 1, "infantry", "kirilloid + v2/rules.py"),
        "t4": UnitSpec("Sopdu Explorer", 0, 20, 10, 16, 0, 2, "scout", "kirilloid + v2/rules.py"),
        "t5": UnitSpec("Anhur Guard", 50, 110, 50, 15, 50, 2, "cavalry", "kirilloid + oasis_combat.py"),
        "t6": UnitSpec("Resheph Chariot", 110, 120, 150, 10, 70, 3, "cavalry", "kirilloid + oasis_combat.py"),
        "t7": UnitSpec("Ram", 55, 30, 95, 4, 0, 3, "siege", "kirilloid (不確定: def_inf/def_cav 待官方再複核)", verified=False),
        "t8": UnitSpec("Stone Catapult", 65, 55, 10, 3, 0, 6, "siege", "kirilloid (不確定: def_inf/def_cav 待官方再複核)", verified=False),
    },
    # 7 = Huns (kirilloid / Travian Legends official / oasis_combat.py)
    7: {
        "t1": UnitSpec("Mercenary", 35, 40, 30, 6, 50, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t2": UnitSpec("Bowman", 50, 30, 10, 6, 30, 1, "infantry", "kirilloid + oasis_combat.py"),
        "t3": UnitSpec("Spotter", 0, 20, 10, 19, 0, 2, "scout", "kirilloid + oasis_combat.py"),
        "t4": UnitSpec("Steppe Rider", 120, 30, 15, 16, 75, 2, "cavalry", "kirilloid + oasis_combat.py"),
        "t5": UnitSpec("Marksman", 110, 80, 70, 15, 105, 2, "cavalry", "kirilloid + oasis_combat.py (rules.py had 115)"),
        "t6": UnitSpec("Marauder", 180, 60, 40, 14, 80, 3, "cavalry", "kirilloid + oasis_combat.py"),
        "t7": UnitSpec("Ram", 65, 30, 90, 4, 0, 3, "siege", "kirilloid"),
        "t8": UnitSpec("Catapult", 45, 55, 10, 3, 0, 6, "siege", "kirilloid"),
    },
    # 8 = Spartans (Travian Legends Glory of Sparta / oasis_combat.py / v2/rules.py)
    8: {
        "t1": UnitSpec("Hoplite", 50, 35, 30, 6, 50, 1, "infantry", "Travian Legends Sparta (rules.py had atk=40; 不確定: 需以遊戲實測複核)", verified=False),
        "t2": UnitSpec("Sentinel", 0, 40, 22, 9, 0, 1, "scout", "Travian Legends Sparta (不確定: def 值待複核)", verified=False),
        "t3": UnitSpec("Shieldsman", 40, 85, 45, 8, 45, 1, "infantry", "Travian Legends Sparta (不確定: def 值待複核)", verified=False),
        "t4": UnitSpec("Twinsteel Therion", 110, 50, 40, 6, 50, 1, "infantry", "Verified carry=50 & speed=6 from rog.x1.asia 21-2C raid_history/dispatches (v2/rules.py had 75)"),
        "t5": UnitSpec("Elpida Rider", 55, 120, 90, 16, 60, 2, "cavalry", "oasis_combat.py + v2/rules.py"),
        "t6": UnitSpec("Corinthian Crusher", 195, 80, 75, 9, 80, 3, "cavalry", "Verified carry=80 & speed=9 from rog.x1.asia 21-2C raid_history/dispatches (v2/rules.py had 70)"),
        "t7": UnitSpec("Ram", 65, 30, 80, 4, 0, 3, "siege", "Travian Sparta (不確定: 待複核)", verified=False),
        "t8": UnitSpec("Ballista", 50, 60, 10, 3, 0, 6, "siege", "Travian Sparta (不確定: 待複核)", verified=False),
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

# Oasis animal pools by type (Verified: oasis_combat.py:80 / Travian Answers)
OASIS_ANIMAL_POOLS: dict[str, tuple[str, ...]] = {
    "wood":      ("rat", "boar", "wolf", "bear"),
    "wood_crop": ("rat", "boar", "wolf", "bear"),
    "clay":      ("rat", "spider", "boar", "wolf"),
    "clay_crop": ("rat", "spider", "boar", "wolf", "bear"),
    "iron":      ("rat", "spider", "bat", "boar", "wolf"),
    "iron_crop": ("rat", "spider", "bat", "boar", "wolf", "bear"),
    "crop":      ("rat", "spider", "snake", "croc", "tiger", "elephant"),
    "crop50":    ("rat", "spider", "snake", "croc", "tiger", "elephant"),
}

# UNCERTAIN ("不確定"): Travian Legends does not publish exact server-side T4.6
# animal respawn rates or exact per-species spawn caps. Values below are configurable
# simulation defaults calibrated against VM oasis_cache.sqlite3 snapshots.
OASIS_RESPAWN_PER_HOUR_UNCERTAIN = 1.6  # 不確定: average animals respawned/hr on x1
OASIS_MAX_ANIMALS_UNCERTAIN = 25        # 不確定: soft cap per unoccupied oasis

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
    "綠洲動物精確重生速率與各物種上限（官方未公開 T4.6 伺服器端公式，採可調參數並以 VM oasis_cache.sqlite3 校準）",
    "斯巴達 t1/t2/t3/t7/t8 與埃及 t7/t8 之防禦值（目前我方主力搶劫僅用 21-2C t4/t6 與 00-1C 停用，對主流程影響為零）",
    "斯巴達城牆每級加成（近似 1.02/級，待官方實測確認）",
    "死羊村莊個別產量與山洞等級（依真實 raid_history 與 scout_reports 統計分佈生成）",
    "競爭者實際派兵頻率（由 map.sql 鄰近玩家人口／距離／族別與 oasis_cache 空洲率推估）",
)
