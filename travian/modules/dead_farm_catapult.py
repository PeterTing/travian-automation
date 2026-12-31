"""Catapult demolition planner, Normal-Attack executor, and report parser for dead farms.

Demolishes Residence (25), Palace (26), and Command Center (44) on verified
defender-free dead farms so passive village defense drops to 0.

Hard safety invariants:
1. Strictly Normal Attack (eventType=3 / c=3), NEVER Raid (eventType=4 / c=4).
2. Own alliance ASI (alliance_id=19) must NEVER be raided or catapulted.
3. Friendly alliance KOALA (alliance_id=29) may be raided as dead farms, but must
   NEVER be catapulted/demolished (hardcoded guard, cannot be overridden by config).
4. Non-own alliances support per-alliance raid & catapult policy toggles.
5. Never starve oasis troops: escort troops come from post-oasis-reserve surplus only.
"""

from __future__ import annotations

import html
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from travian.modules.dead_farm_combat import (
    DEFAULT_MAX_EXPECTED_LOSS,
    get_unit_stats,
    solve_min_zero_loss_troops,
)
from travian.modules.dead_farm_map import DeadFarmStore, toroidal_distance
from travian.modules.dead_farm_planner import VillageSupply, parse_csv_tokens
from travian.modules.dead_farm_scout import (
    STATE_ACTIVE,
    STATE_SCOUTED_READY,
    STATE_SCOUT_RES_QUEUED,
)

# Hardcoded alliance safety guards (cannot be overridden by user config)
OWN_ALLIANCE_IDS: frozenset[int] = frozenset({19})
OWN_ALLIANCE_NAMES: frozenset[str] = frozenset({"ASI"})
NO_CATAPULT_ALLIANCE_IDS: frozenset[int] = frozenset({19, 29})
NO_CATAPULT_ALLIANCE_NAMES: frozenset[str] = frozenset({"ASI", "KOALA"})

# Travian T4.6 building GIDs & bilingual labels for catapult target selection
BUILDING_GIDS: dict[str, int] = {
    "residence": 25,
    "palace": 26,
    "command_center": 44,
    # Wall gid depends on tribe (31..33, 42, 43, ...); the dropdown is matched by label.
    "wall": 31,
}
BUILDING_COLUMN: dict[str, str] = {
    "residence": "residence_level",
    "palace": "palace_level",
    "command_center": "command_center_level",
    "wall": "wall_level",
}
BUILDING_LABELS: dict[str, tuple[str, ...]] = {
    "residence": ("行宮", "行宫", "Residence"),
    "palace": ("皇宮", "皇宫", "Palace"),
    "command_center": ("指揮中心", "指挥中心", "Command Center"),
    "wall": ("城牆", "城墙", "Wall", "Palisade", "Earth Wall", "Makeshift Wall", "Stone Wall"),
}

# Never launch catapults during STATE_SCOUT_RES_QUEUED: wait until the resource/cranny
# scout returns so cranny > warehouse targets remain untouched (Peter 2026-12-23).
ELIGIBLE_CATAPULT_STATES: frozenset[str] = frozenset({
    STATE_SCOUTED_READY,
    STATE_ACTIVE,
    # Stale-intel requeue parks the target here until a defense scout returns.
    # Once that intel is fresh again, demolition must be allowed even if the
    # state has not yet been rewritten to scouted_ready.
    "scout_def_queued",
})

DEFAULT_MAX_DEFENSE_INTEL_AGE_HOURS: float = 24.0


def defense_intel_block_reason(
    target: dict,
    *,
    now: float,
    max_intel_age_hours: float | None = DEFAULT_MAX_DEFENSE_INTEL_AGE_HOURS,
    require_fresh_intel: bool = False,
) -> str | None:
    """Return a short block reason if target's defense/building intel is stale or invalidated.

    Prevents launching catapults at buildings that were already demolished or upgraded since
    the last defense scout (e.g. live 2026-12-25 111|110 #130: 34.2h-old defense scout,
    pop dropped 192->177, residence gone -> random hit on lumber mill).
    """
    pop_drop = target.get("_pop_drop")
    if pop_drop:
        if isinstance(pop_drop, tuple) and len(pop_drop) >= 2:
            return f"population_drop:{pop_drop[0]}->{pop_drop[1]}"
        return "population_drop"
    if max_intel_age_hours is None or float(max_intel_age_hours) <= 0:
        return None
    if "_defense_scout_at" not in target and not require_fresh_intel:
        return None
    def_at = target.get("_defense_scout_at")
    if def_at is None:
        return "missing_defense_scout"
    try:
        def_ts = float(def_at)
    except (TypeError, ValueError):
        return "missing_defense_scout"
    age_h = (float(now) - def_ts) / 3600.0
    if age_h > float(max_intel_age_hours):
        return f"stale_defense_scout:{age_h:.1f}h>{float(max_intel_age_hours):.1f}h"
    return None


def cranny_intel_block_reason(
    target: dict,
    *,
    require_cranny_intel: bool = False,
) -> str | None:
    """Return a short block reason if cranny capacity rules forbid/defer demolition.

    Always blocks when scouted cranny capacity exceeds the warehouse lower bound with no
    prior wood/clay/iron haul. When require_cranny_intel=True (production launches), also
    defers demolition while resource/cranny intel is missing so we never demolish before
    learning whether cranny > warehouse.
    """
    import json
    from travian.modules.observation_scout import cranny_exceeds_warehouse

    raw = target.get("resources_json")
    res = None
    if raw:
        try:
            res = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (TypeError, ValueError):
            res = None
    if res and res.get("cranny") is not None:
        skip, _ = cranny_exceeds_warehouse(res, ever_hauled=bool(target.get("_ever_hauled")))
        return "cranny_gt_warehouse" if skip else None
    if require_cranny_intel:
        return "missing_cranny_intel"
    return None

# Prefer non-oasis-clearing units for catapult escort first; t4 last (often oasis-shared)
_ESCORT_PREFERENCE: tuple[str, ...] = ("t2", "t5", "t6", "t1", "t3", "t4")

# Post-attack catapult damage/destruction report regexes (mixed Trad/Simp ZH + EN)
# Handles live T4.6 text like "行宮等级 1被摧毁", "行宮等級 1 被摧毀", "行宮從等級 2 降到等級 1", etc.
_BLDG_RE: dict[str, str] = {
    "residence": r"(?:行[宮宫]|Residence)",
    "palace": r"(?:皇[宮宫]|Palace)",
    "command_center": r"(?:指[揮挥]中心|Command\s*Center)",
    "wall": r"(?:城[牆墙墻]|土[牆墙墻]|木[牆墙墻]|木[柵栅][欄栏]?|石[牆墙墻]|[臨临][時时](?:的|城)?[牆墙墻]|防[禦御][牆墙墻]|Palisade|Earth\s*Wall|Makeshift\s*Wall|Stone\s*Wall|Defensive\s*Wall|\bWall\b)",
}
# Building outcome lines are parsed per building from the report's "資訊" (info) lines, so every
# hit on the same building in one report is seen and collapsed to the final level.
_CATA_LEVEL = r"(?:[等][級级]|level|lv\.?)?"
_CATA_DAMAGED_RE = re.compile(
    rf"(?:遭(?:到|受)?[損损][壞坏]|[損损][毀毁]|[Dd]amaged)[^0-9]{{0,20}}?"
    rf"(?:[由從从]|from)\s*{_CATA_LEVEL}\s*(\d+)\s*[級级]?\s*"
    rf"(?:降\s*[到至為为]|[到至為为]|to|->|→)\s*{_CATA_LEVEL}\s*(\d+)",
    re.IGNORECASE,
)
_CATA_LEVEL_CHANGE_RE = re.compile(
    rf"(?:[從从]|from)\s*{_CATA_LEVEL}\s*(\d+)\s*[級级]?\s*"
    rf"(?:降\s*[到至為为]|[到至為为]|to|->|→)\s*{_CATA_LEVEL}\s*(\d+)"
    rf"|{_CATA_LEVEL}\s*(\d+)\s*[級级]?\s*(?:降\s*[到至為为]|->|→)\s*{_CATA_LEVEL}\s*(\d+)",
    re.IGNORECASE,
)
_CATA_DESTROYED_RE = re.compile(
    r"(?:摧[毀毁]|破[壞坏]|拆[除毀毁]|destroyed|demolished)", re.IGNORECASE
)
_CATA_NEGATED_RE = re.compile(
    r"(?:未[被受]?|沒有?被?|没有?被?|不(?:會|会)?被|not|no)\s*$", re.IGNORECASE
)
_CATA_LEVEL_BEFORE_RE = re.compile(
    rf"{_CATA_LEVEL}\s*(\d+)\s*[級级]?\s*(?:已(?:經|经)?)?\s*(?:被|was)?\s*(?:完全|completely)?\s*$",
    re.IGNORECASE,
)

@dataclass(frozen=True)
class CatapultPlan:
    target_village_id: int
    target_x: int
    target_y: int
    target_village_name: str
    target_alliance_id: int | None
    target_alliance_name: str | None
    source_village_id: int
    source_village_name: str
    source_tribe: int
    building_type: str  # "residence" | "palace" | "command_center"
    building_gid: int
    building_level: int
    catapults: int
    escort_unit: str
    escort_count: int
    distance: float
    attack_type: str = "normal"  # Always "normal" (c=3 / eventType=3)


@dataclass(frozen=True)
class CatapultReportOutcome:
    building_type: str
    old_level: int | None
    new_level: int
    destroyed: bool
    # The report says this building was the selected target but no longer existed, and the
    # same report has no hit line on it: it was already gone before this wave (not demolished by it).
    target_missing: bool = False
    # Buildings hit by the random shot(s) after the selected target was missing, e.g. "山洞 2被摧毁".
    random_hits: tuple[str, ...] = ()


def _norm_alliance_id(target: dict) -> int | None:
    raw = target.get("alliance_id")
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _norm_alliance_name(target: dict) -> str:
    return str(target.get("alliance_name") or target.get("alliance") or "").strip().upper()


def _lookup_alliance_policy(
    alliance_policies: dict[str, dict[str, Any]] | None,
    aid: int | None,
    aname: str,
) -> dict[str, Any] | None:
    if not isinstance(alliance_policies, dict):
        return None
    for k, v in alliance_policies.items():
        if not isinstance(v, dict):
            continue
        ku = str(k).strip().upper()
        if aname and ku == aname:
            return v
        if aid is not None and ku == str(aid):
            return v
    return None


def is_alliance_raid_allowed(
    target: dict,
    *,
    alliance_policies: dict[str, dict[str, Any]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    own_player_ids: set[int] | None = None,
) -> bool:
    """Return True if raiding this target is permitted by hardcoded & per-alliance policy."""
    pid = target.get("player_id")
    if own_player_ids and pid is not None:
        try:
            if int(pid) in own_player_ids:
                return False
        except (TypeError, ValueError):
            pass

    aid = _norm_alliance_id(target)
    aname = _norm_alliance_name(target)
    # Hardcoded: own alliance ASI may NEVER be raided
    if (aid is not None and aid in OWN_ALLIANCE_IDS) or (aname and aname in OWN_ALLIANCE_NAMES):
        return False

    excl = {tok.upper() for tok in parse_csv_tokens(excluded_alliances)}
    if excl:
        if (aname and aname in excl) or (aid is not None and str(aid) in excl):
            return False

    pol = _lookup_alliance_policy(alliance_policies, aid, aname)
    if pol is not None and "raid" in pol and pol["raid"] is not None:
        return bool(pol["raid"])
    return True


def is_alliance_catapult_allowed(
    target: dict,
    *,
    alliance_policies: dict[str, dict[str, Any]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    allowed_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    own_player_ids: set[int] | None = None,
) -> bool:
    """Return True if catapult demolition on this target is permitted.

    Hardcoded safety guards:
    - ASI (aid=19) is NEVER allowed.
    - KOALA (aid=29) is NEVER allowed (friendly alliance: raid ok, catapult forbidden).
    - Own players are NEVER allowed.
    """
    pid = target.get("player_id")
    if own_player_ids and pid is not None:
        try:
            if int(pid) in own_player_ids:
                return False
        except (TypeError, ValueError):
            pass

    aid = _norm_alliance_id(target)
    aname = _norm_alliance_name(target)

    from travian.modules.target_admission import TargetAdmissionPolicy
    central = TargetAdmissionPolicy(exclude_natars=False)
    if central.decide(owner={"alliance_id": aid, "alliance_name": aname}, operation="catapult").blocked:
        return False
    if aid is not None and aid in NO_CATAPULT_ALLIANCE_IDS:
        return False

    excl = {tok.upper() for tok in parse_csv_tokens(excluded_alliances)}
    if excl:
        if (aname and aname in excl) or (aid is not None and str(aid) in excl):
            return False

    pol = _lookup_alliance_policy(alliance_policies, aid, aname)
    if pol is not None and "catapult" in pol and pol["catapult"] is not None:
        return bool(pol["catapult"])

    allow = {tok.upper() for tok in parse_csv_tokens(allowed_alliances)}
    if allow and (aid is not None or aname):
        # Unaffiliated dead farms (no alliance) are always eligible; affiliated ones require allowlist
        if not ((aname and aname in allow) or (aid is not None and str(aid) in allow)):
            return False

    return True


def select_target_building(target: dict) -> tuple[str, int, int] | None:
    """Pick the highest-level Residence / Palace / Command Center (> 0) to demolish."""
    candidates: list[tuple[int, str, int]] = []
    _capital = bool(target.get("_is_capital") or target.get("is_capital"))
    _allow_w = bool(target.get("_allow_wall")) or str(target.get("fail_reason") or "").strip() == "observation_wall_target"
    for btype in (("palace", "command_center", "residence", "wall") if _allow_w
                  else ("palace", "command_center", "residence")):
        if _capital and btype == "palace":
            continue
        col = BUILDING_COLUMN[btype]
        raw = target.get(col)
        if raw is None:
            continue
        try:
            lvl = int(raw)
        except (TypeError, ValueError):
            continue
        if lvl > 0:
            candidates.append((lvl, btype, BUILDING_GIDS[btype]))
    if not candidates:
        return None
    # Residence / palace / command center first; the wall only once those are gone.
    non_wall = [c for c in candidates if c[1] != "wall"]
    candidates = non_wall or candidates
    candidates.sort(key=lambda item: item[0], reverse=True)
    lvl, btype, gid = candidates[0]
    return btype, gid, lvl


def catapults_needed_for_level(level: int) -> int:
    """Return safe catapult count to demolish a level-L building to 0 in one wave.

    Includes ~25-35% safety headroom over base Travian T4 formula to absorb morale/pop
    penalties without sending excessive catapults.
    """
    lvl = max(1, int(level))
    return max(4, math.ceil((lvl * lvl + lvl + 1) / 5.5) + 2)


def rams_needed_for_wall(level: int) -> int:
    """Return safe ram (t7) count to demolish a level-L wall to 0 in one wave.

    Travian T4.6 catapult dropdowns do not include walls; only rams demolish walls.
    Uses conservative durability (5.0, Teuton/Egyptian) and morale headroom so Natars
    walls of unknown tribe drop to 0 in a single normal attack (lv1 -> 10 rams).
    """
    lvl = max(1, int(level))
    return max(10, math.ceil(lvl * 7.5 + 2.5))


def _select_escort(
    village: VillageSupply,
    target: dict,
    remaining_troops: dict[str, int],
    *,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
) -> tuple[str, int] | None:
    """Pick a zero-loss escort unit & count from post-oasis-reserve surplus."""
    def_tribe = int(target.get("tribe") or target.get("tribe_id") or 1)
    wall = int(target.get("wall_level") or 0)
    res_lvl = max(
        int(target.get("residence_level") or 0),
        int(target.get("palace_level") or 0),
        int(target.get("command_center_level") or 0),
    )
    for unit in _ESCORT_PREFERENCE:
        avail = int(remaining_troops.get(unit, 0) or 0)
        if avail < 10:
            continue
        stats = get_unit_stats(village.tribe, unit)
        if not stats or stats.get("category") == "scout" or int(stats.get("attack") or 0) <= 0:
            continue
        sol = solve_min_zero_loss_troops(
            attacker_tribe=village.tribe,
            unit=unit,
            smithy_level=int(village.smithy_levels.get(unit, 0) or 0),
            defender_tribe=def_tribe,
            wall_level=wall,
            residence_level=res_lvl,
            attacker_pop=float(village.population or 100.0),
            defender_pop=float(target.get("population") or 10.0),
            max_expected_loss=max_expected_loss,
        )
        if sol is None:
            continue
        need = max(10, int(sol.n_min) + 5)
        if avail >= need:
            return unit, need
    return None


def _matches_village_filter(village: VillageSupply, tokens: set[str]) -> bool:
    if not tokens:
        return True
    vid_s = str(village.village_id)
    vname = str(village.name or "").strip().lower()
    for tok in tokens:
        tl = tok.lower()
        if tl == vid_s or tl == vname or (tl and tl in vname):
            return True
    return False


def plan_catapult_demolitions(
    targets: list[dict],
    villages: list[VillageSupply],
    *,
    busy_target_ids: set[int] | None = None,
    busy_wall_target_ids: set[int] | None = None,
    own_player_ids: set[int] | None = None,
    locked_player_ids: set[int] | None = None,
    locked_coords: set[tuple[int, int]] | None = None,
    alliance_policies: dict[str, dict[str, Any]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    allowed_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    catapult_villages: str | list[str] | tuple[str, ...] | set[str] | None = None,
    max_distance: float = 100.0,
    max_per_cycle: int = 2,
    map_radius: int = 200,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    now: float | None = None,
    max_intel_age_hours: float | None = DEFAULT_MAX_DEFENSE_INTEL_AGE_HOURS,
    require_fresh_intel: bool = False,
    require_cranny_intel: bool = False,
) -> list[CatapultPlan]:
    """Select verified defender-free dead farms needing Residence/Palace/CC demolition."""
    limit = max(0, int(max_per_cycle))
    if limit == 0 or not villages:
        return []

    ts = time.time() if now is None else float(now)
    busy = {int(v) for v in (busy_target_ids or set())}
    busy_wall = {int(v) for v in busy_wall_target_ids} if busy_wall_target_ids is not None else busy
    locked_pids = {int(p) for p in (locked_player_ids or set())}
    locked_xy = {(int(a), int(b)) for a, b in (locked_coords or set())}
    vfilter = set(parse_csv_tokens(catapult_villages))
    eligible_villages = [
        v for v in villages
        if _matches_village_filter(v, vfilter)
        and (int((v.available_troops or {}).get("t8", 0) or 0) >= 4 or int((v.available_troops or {}).get("t7", 0) or 0) >= 10)
    ]
    if not eligible_villages:
        return []

    remaining: dict[int, dict[str, int]] = {
        v.village_id: {str(k): max(0, int(val or 0)) for k, val in (v.available_troops or {}).items()}
        for v in eligible_villages
    }

    # Filter & rank candidate targets: prefer active/ready targets and lower-level buildings
    # (faster wins) or higher efficiency dead farms.
    scored: list[tuple[tuple[int, int, float], dict, tuple[str, int, int]]] = []
    for t in targets:
        vid = int(t["village_id"])
        if vid in busy and vid in busy_wall:
            continue
        # Never catapult any village of a player under an active troop lockout.
        if locked_pids or locked_xy:
            try:
                _tpid = int(t.get("player_id") or 0)
            except (TypeError, ValueError):
                _tpid = 0
            if (_tpid and _tpid in locked_pids) or (int(t["x"]), int(t["y"])) in locked_xy:
                continue
        # Strictly require verified 0 defenders (never NULL/unknown or > 0)
        if t.get("has_defenders") != 0:
            continue
        if str(t.get("state") or "") not in ELIGIBLE_CATAPULT_STATES:
            continue
        _fr = str(t.get("fail_reason") or "").strip()
        if _fr and _fr != "observation_wall_target":
            continue
        if not is_alliance_catapult_allowed(
            t,
            alliance_policies=alliance_policies,
            excluded_alliances=excluded_alliances,
            allowed_alliances=allowed_alliances,
            own_player_ids=own_player_ids,
        ):
            continue
        binfo = select_target_building(t)
        if binfo is None:
            continue
        if vid in (busy_wall if binfo[0] == "wall" else busy):
            continue
        if cranny_intel_block_reason(t, require_cranny_intel=require_cranny_intel):
            continue
        if defense_intel_block_reason(
            t,
            now=ts,
            max_intel_age_hours=max_intel_age_hours,
            require_fresh_intel=require_fresh_intel,
        ):
            continue
        btype, gid, lvl = binfo
        tx, ty = int(t["x"]), int(t["y"])
        best_dist = min(
            toroidal_distance(v.x, v.y, tx, ty, map_radius=map_radius)
            for v in eligible_villages
        )
        if best_dist > float(max_distance):
            continue
        # Prioritize: waiting-list targets with standing buildings first so they never stall,
        # then already active/scouted_ready, then smaller building level, then closer.
        _fl_low = str(t.get("farm_list_name") or "").strip().lower()
        if "waiting" in _fl_low or "pending" in _fl_low:
            active_rank = 0
        elif t.get("slot_active") or str(t.get("state")) == STATE_SCOUTED_READY:
            active_rank = 1
        else:
            active_rank = 2
        scored.append(((active_rank, lvl, best_dist), t, binfo))

    scored.sort(key=lambda item: item[0])

    plans: list[CatapultPlan] = []
    for _, t, (btype, gid, lvl) in scored:
        if len(plans) >= limit:
            break
        siege_unit = "t7" if btype == "wall" else "t8"
        need_catas = rams_needed_for_wall(lvl) if btype == "wall" else catapults_needed_for_level(lvl)
        tx, ty = int(t["x"]), int(t["y"])
        # Pick closest eligible village that has enough siege (t8 for buildings, t7 rams for walls) + escort surplus
        by_dist = sorted(
            eligible_villages,
            key=lambda v: toroidal_distance(v.x, v.y, tx, ty, map_radius=map_radius),
        )
        for v in by_dist:
            dist = toroidal_distance(v.x, v.y, tx, ty, map_radius=map_radius)
            if dist > float(max_distance):
                continue
            rem = remaining[v.village_id]
            if int(rem.get(siege_unit, 0)) < need_catas:
                continue
            esc = _select_escort(v, t, rem, max_expected_loss=max_expected_loss)
            if esc is None:
                continue
            esc_unit, esc_cnt = esc
            rem[siege_unit] = rem.get(siege_unit, 0) - need_catas
            rem[esc_unit] = rem.get(esc_unit, 0) - esc_cnt
            plans.append(
                CatapultPlan(
                    target_village_id=int(t["village_id"]),
                    target_x=tx,
                    target_y=ty,
                    target_village_name=str(t.get("village_name") or ""),
                    target_alliance_id=_norm_alliance_id(t),
                    target_alliance_name=_norm_alliance_name(t) or None,
                    source_village_id=v.village_id,
                    source_village_name=v.name,
                    source_tribe=v.tribe,
                    building_type=btype,
                    building_gid=gid,
                    building_level=lvl,
                    catapults=need_catas,
                    escort_unit=esc_unit,
                    escort_count=esc_cnt,
                    distance=round(dist, 2),
                    attack_type="normal",
                )
            )
            break

    return plans


def _select_catapult_target_option(page, building_type: str, building_gid: int) -> bool:
    """Select target building in Travian T4.6 confirm-page catapult dropdown(s).

    Rally Point 20 shows two target dropdowns when >= 20 catapults are sent, and the
    catapult strength is split evenly between them. Live 2026-12-23: every dropdown was set
    to the Residence, so 23 catapults hit it as two half-strength shots; once the first shot
    destroyed the Residence (lv10), the second shot found "no such building" and hit a random
    building (65|116 山洞 lv2, 16|101 農場 lv7). Only the first dropdown gets the building;
    every further dropdown (catapultTarget2, default empty) is left empty so all catapults
    hit the one chosen building.
    """
    selects = page.locator(
        'select[name*="catapultTarget"], select[name="kata"], select[name$="[kata]"]'
    )
    count = selects.count()
    if count == 0:
        return False
    labels = BUILDING_LABELS.get(building_type, ())
    gid_str = str(int(building_gid))
    selected_any = False
    for idx in range(count):
        sel = selects.nth(idx)
        name = str(sel.get_attribute("name") or "")
        is_extra = idx > 0 or bool(re.search(r"catapultTarget(?:[2-9]|\d{2,})(?!\d)", name))
        if is_extra:
            sel.evaluate(
                """(el) => {
                    const opts = Array.from(el.options || []);
                    const empty = opts.find(o => String(o.value).trim() === "");
                    el.value = empty ? empty.value : "";
                    if (empty) el.selectedIndex = opts.indexOf(empty);
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }"""
            )
            continue
        chosen = sel.evaluate(
            """(el, args) => {
                const { gid, labels, byLabelFirst } = args;
                const opts = Array.from(el.options || []);
                const findByLabel = () => {
                    for (const lbl of labels) {
                        const low = lbl.toLowerCase();
                        const m = opts.find(o => (o.textContent || '').toLowerCase().includes(low));
                        if (m) return m;
                    }
                    return undefined;
                };
                // Wall gid differs per tribe, so a wall is matched by its label first.
                let match = byLabelFirst ? findByLabel() : opts.find(o => String(o.value).trim() === gid);
                if (!match && !byLabelFirst) {
                    for (const lbl of labels) {
                        const low = lbl.toLowerCase();
                        match = opts.find(o => (o.textContent || '').toLowerCase().includes(low));
                        if (match) break;
                    }
                }
                if (!match) return "";
                el.value = match.value;
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return match.value;
            }""",
            {"gid": gid_str, "labels": list(labels), "byLabelFirst": building_type == "wall"},
        )
        if chosen:
            selected_any = True
    return selected_any


def _map_tile_id(x: int, y: int, map_radius: int = 200) -> int:
    """Travian map tile id (the /map?d=<id> links) for coordinates on a (2R+1) wide map."""
    width = 2 * int(map_radius) + 1
    return (int(map_radius) - int(y)) * width + (int(x) + int(map_radius)) + 1


def outgoing_catapult_attack_to(
    page,
    village_id: int,
    x: int,
    y: int,
    *,
    server: str | None = None,
    map_radius: int = 200,
) -> bool | None:
    """True when this village has a normal attack still going out to (x|y).

    Reads the rally-point overview filtered to outgoing troops, newest sent first, so a
    wave launched seconds ago is on the first page. Only outAttack rows count (farm-list
    raids are outRaid); the destination is matched by its map tile id. None means the
    movements could not be read.
    """
    from travian.modules.patrol import SERVER as _PATROL_SERVER, _goto

    base = (server or _PATROL_SERVER).rstrip("/")
    want = str(_map_tile_id(x, y, map_radius))
    try:
        _goto(page, f"{base}/building?id=16&tt=1&newdid={int(village_id)}&filter=2&sortOrder=latestSentFirst")
        try:
            page.locator("table.troop_details").first.wait_for(timeout=8_000)
        except Exception:
            page.wait_for_timeout(1_000)
        rows = page.evaluate(
            r"""() => {
                const tables = [...document.querySelectorAll("table.troop_details")];
                if (!tables.length) return null;
                return tables
                    .filter((t) => /\boutAttack\b/.test(String(t.className || "")))
                    .map((t) => [...t.querySelectorAll('a[href*="/map?d="]')]
                        .map((a) => ((a.getAttribute("href") || "").match(/[?&]d=(\d+)/) || [])[1] || ""));
            }"""
        )
    except Exception:
        return None
    if rows is None:
        return None
    for ids in rows:
        ids = [str(i) for i in (ids or []) if i]
        # First map link is the source village, the headline link is the destination.
        if len(ids) >= 2 and ids[1] == want:
            return True
    return False


def send_catapult_attack(
    page,
    plan: CatapultPlan,
    *,
    store: DeadFarmStore | None = None,
    server: str | None = None,
    dry_run: bool = True,
    now: float | None = None,
    min_escort_reserve: int = 0,
    affordable_escort: dict[str, int] | None = None,
    alliance_policies: dict[str, dict[str, Any]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    allowed_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    own_player_ids: set[int] | None = None,
    max_intel_age_hours: float | None = None,
) -> dict[str, Any]:
    """Execute one catapult demolition wave as a strict Normal Attack (eventType=3 / c=3).

    NEVER sends a Raid (c=4). Re-verifies alliance safety guards before touching the browser.
    """
    ts = time.time() if now is None else float(now)
    result: dict[str, Any] = {
        "ok": False,
        "sent": False,
        "dry_run": bool(dry_run),
        "attack_type": "normal",
        "source_village_id": plan.source_village_id,
        "target_village_id": plan.target_village_id,
        "target_x": plan.target_x,
        "target_y": plan.target_y,
        "building_type": plan.building_type,
        "building_gid": plan.building_gid,
        "building_level": plan.building_level,
        "catapults": plan.catapults,
        "escort_unit": plan.escort_unit,
        "escort_count": plan.escort_count,
    }

    # Defense-in-depth alliance guard
    guard_target = {
        "alliance_id": plan.target_alliance_id,
        "alliance_name": plan.target_alliance_name,
    }
    if not is_alliance_catapult_allowed(
        guard_target,
        alliance_policies=alliance_policies,
        excluded_alliances=excluded_alliances,
        allowed_alliances=allowed_alliances,
        own_player_ids=own_player_ids,
    ):
        result["error"] = f"alliance_catapult_forbidden:{plan.target_alliance_name or plan.target_alliance_id}"
        return result

    from travian.modules import target_admission
    admission = (
        target_admission.load_policy(store.db_path, server)
        if store is not None and server and store.db_path != target_admission.default_db()
        else target_admission.current()
    )
    if admission is not None:
        verdict = admission.decide(plan.target_x, plan.target_y, plan.target_village_id, operation="catapult")
        if verdict.blocked:
            result["error"] = f"admission_catapult_forbidden:{verdict.reason}"
            return result

    if plan.attack_type != "normal":
        result["error"] = "catapult_must_be_normal_attack"
        return result

    # Defense-in-depth freshness & pop-drop guard before launching a siege wave.
    if store is not None and server and max_intel_age_hours is not None and float(max_intel_age_hours) > 0:
        _def_map = store.latest_defense_scout_times(server, {int(plan.target_village_id)})
        _drop_map = store.population_drops_since(server, _def_map) if _def_map else {}
        _intel_block = defense_intel_block_reason(
            {
                "_defense_scout_at": _def_map.get(int(plan.target_village_id)),
                "_pop_drop": _drop_map.get(int(plan.target_village_id)),
            },
            now=ts,
            max_intel_age_hours=float(max_intel_age_hours),
            require_fresh_intel=True,
        )
        if _intel_block:
            result["error"] = f"stale_defense_intel:{_intel_block}"
            return result

    if dry_run or page is None:
        result["ok"] = True
        return result

    from travian.modules.patrol import (
        _click_locator,
        _goto,
        _home_troops,
        _send_url,
        _set_input,
        confirm_duration,
        village_on_form,
    )

    siege_unit = "t7" if plan.building_type == "wall" else "t8"
    result["siege_unit"] = siege_unit
    _goto(page, _send_url(plan.source_village_id))
    try:
        page.locator(f'input[name="{siege_unit}"], input[name$="[{siege_unit}]"]').first.wait_for(timeout=8_000)
    except Exception:
        result["error"] = "rally_point_send_form_missing"
        return result

    vcheck = village_on_form(page, plan.source_village_id)
    if vcheck.get("mismatch"):
        result["error"] = f"wrong_village:{vcheck.get('active_id')}"
        return result

    home = _home_troops(page) or {}
    if int(home.get(siege_unit, 0) or 0) < plan.catapults:
        result["error"] = f"insufficient_{siege_unit}:have={home.get(siege_unit, 0)},need={plan.catapults}"
        return result
    esc_have = int(home.get(plan.escort_unit, 0) or 0)
    if affordable_escort is not None:
        esc_affordable = int(affordable_escort.get(plan.escort_unit, 0) or 0)
        if esc_affordable < plan.escort_count:
            result["error"] = (
                f"insufficient_escort:{plan.escort_unit}:affordable={esc_affordable},"
                f"home={esc_have},need={plan.escort_count}"
            )
            return result
        if esc_have < plan.escort_count:
            result["in_transit"] = True
            result["retry_after_s"] = 180
            result["error"] = (
                f"escort_in_transit:{plan.escort_unit}:home={esc_have},"
                f"affordable={esc_affordable},need={plan.escort_count}"
            )
            return result
    elif esc_have - int(min_escort_reserve) < plan.escort_count:
        result["error"] = (
            f"insufficient_escort:{plan.escort_unit}:have={esc_have},"
            f"reserve={min_escort_reserve},need={plan.escort_count}"
        )
        return result

    siege_field = page.locator(f'input[name="{siege_unit}"], input[name$="[{siege_unit}]"]')
    esc_field = page.locator(f'input[name="{plan.escort_unit}"], input[name$="[{plan.escort_unit}]"]')
    if siege_field.count() == 0 or esc_field.count() == 0:
        result["error"] = "unit_inputs_missing"
        return result
    _set_input(siege_field.first, str(plan.catapults))
    _set_input(esc_field.first, str(plan.escort_count))

    form = siege_field.first.locator("xpath=ancestor::form[1]")
    x_box = form.locator('input[name="x"], input[name="xCoord"]')
    y_box = form.locator('input[name="y"], input[name="yCoord"]')
    if x_box.count() == 0 or y_box.count() == 0:
        result["error"] = "coord_inputs_missing"
        return result
    _set_input(x_box.first, str(plan.target_x))
    _set_input(y_box.first, str(plan.target_y))

    # STRICT Normal Attack (eventType=3 / c=3) — NEVER Raid (value=4)
    normal_radio = form.locator('input[name="eventType"][value="3"], input[name="c"][value="3"]')
    if normal_radio.count() == 0:
        result["error"] = "normal_attack_radio_missing"
        return result
    normal_radio.first.check()

    submit = form.locator("button#btn_ok, button.green, button[type=submit]")
    if submit.count() == 0 or not _click_locator(submit.first):
        result["error"] = "send_submit_failed"
        return result
    page.wait_for_timeout(800)

    confirm = page.locator("button#confirmSendTroops, button.rallyPointConfirm")
    if confirm.count() == 0:
        result["error"] = "confirm_page_missing"
        return result

    # Verify target coordinates on confirm page
    shown = page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
    compact = (
        str(shown)
        .replace(" ", "")
        .replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    for mark in ("\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e"):
        compact = compact.replace(mark, "")
    wanted = f"{plan.target_x}|{plan.target_y}"
    if wanted not in compact:
        result["error"] = f"confirm_target_mismatch:{wanted}"
        return result

    # Walls cannot be targeted in Travian T4.6 catapult dropdowns; rams (t7) hit walls automatically.
    # For Residence/Palace/Command Center, explicitly select the building — never send Random.
    if plan.building_type != "wall":
        if not _select_catapult_target_option(page, plan.building_type, plan.building_gid):
            try:
                _opts = page.evaluate(
                    """() => {
                        const s = document.querySelector('select[name*="catapultTarget"], select[name="kata"], select[name$="[kata]"]');
                        return s ? Array.from(s.options || []).map(o => [String(o.value), String(o.textContent || '').trim()]).slice(0, 40) : [];
                    }"""
                )
            except Exception:
                _opts = []
            print(f"dead_farm: catapult dropdown missing {plan.building_type}({plan.building_gid}) opts={_opts}", flush=True)
            result["error"] = f"catapult_target_option_missing:{plan.building_type}({plan.building_gid})"
            return result

    duration = confirm_duration(page)
    result["duration"] = duration

    if not _click_locator(confirm.first):
        # The click can raise after the confirm went through. Live 2026-12-21: -107|-17 and
        # -6|-24 logged confirm_click_failed, the waves landed, and the next cycle re-sent
        # them; the duplicate arrived after the first wave had destroyed the Palace /
        # Residence and hit a random building. Trust the rally-point movements instead.
        return _resolve_unconfirmed_catapult_send(
            page, plan, result, "confirm_click_failed",
            store=store, server=server, ts=ts, duration=duration,
        )
    for _ in range(8):
        page.wait_for_timeout(500)
        try:
            if confirm.count() == 0 or not confirm.first.is_visible():
                break
        except Exception:
            break
    try:
        if confirm.count() and confirm.first.is_visible():
            return _resolve_unconfirmed_catapult_send(
                page, plan, result, "still_on_confirm",
                store=store, server=server, ts=ts, duration=duration,
            )
    except Exception:
        pass
    err_loc = page.locator(".error, .errorMessage")
    if err_loc.count() > 0:
        try:
            if err_loc.first.is_visible():
                msg = (err_loc.first.inner_text() or "").strip()
                if msg:
                    result["error"] = msg[:120]
                    return result
        except Exception:
            pass

    result["ok"] = True
    result["sent"] = True
    launch_ts = max(ts, time.time()) if not dry_run else ts
    eta_at = (launch_ts + float(duration)) if duration else (launch_ts + 3600.0)
    result["eta_at"] = eta_at
    if store is not None and server:
        store.record_catapult_mission(
            server,
            target_village_id=plan.target_village_id,
            source_village_id=plan.source_village_id,
            target_x=plan.target_x,
            target_y=plan.target_y,
            building_type=plan.building_type,
            building_gid=plan.building_gid,
            initial_level=plan.building_level,
            catapults_sent=plan.catapults,
            escort_unit=plan.escort_unit,
            escort_count=plan.escort_count,
            sent_at=ts,
            eta_at=eta_at,
            status="in_flight",
        )
    return result


def _record_catapult_mission_sent(store, server, plan: CatapultPlan, ts: float, duration) -> float:
    launch_ts = max(ts, time.time())
    eta_at = (launch_ts + float(duration)) if duration else (launch_ts + 3600.0)
    if store is not None and server:
        store.record_catapult_mission(
            server,
            target_village_id=plan.target_village_id,
            source_village_id=plan.source_village_id,
            target_x=plan.target_x,
            target_y=plan.target_y,
            building_type=plan.building_type,
            building_gid=plan.building_gid,
            initial_level=plan.building_level,
            catapults_sent=plan.catapults,
            escort_unit=plan.escort_unit,
            escort_count=plan.escort_count,
            sent_at=ts,
            eta_at=eta_at,
            status="in_flight",
        )
    return eta_at


def _resolve_unconfirmed_catapult_send(
    page,
    plan: CatapultPlan,
    result: dict[str, Any],
    reason: str,
    *,
    store,
    server: str | None,
    ts: float,
    duration,
) -> dict[str, Any]:
    """Decide an unconfirmed catapult confirm click from the rally-point movements.

    Sent -> record the mission so the target is busy and never re-sent. Not sent -> report
    the error so a later cycle may retry. Unreadable -> hold the target with an in-flight
    mission rather than risk a duplicate wave.
    """
    sent = outgoing_catapult_attack_to(
        page, plan.source_village_id, plan.target_x, plan.target_y, server=server
    )
    if sent is False:
        result["error"] = reason
        result["movements_read"] = True
        return result
    result["ok"] = True
    result["sent"] = True
    result["verified_movements"] = bool(sent)
    if sent is None:
        result["movement_check"] = "unreadable_hold"
    result["eta_at"] = _record_catapult_mission_sent(store, server, plan, ts, duration)
    print(
        f"dead_farm: catapult {reason} but "
        + (
            f"attack to {plan.target_x}|{plan.target_y} is on the way; counted as sent"
            if sent
            else f"movements unreadable for {plan.target_x}|{plan.target_y}; held as sent to avoid a duplicate"
        ),
        flush=True,
    )
    return result


def _catapult_report_info_lines(report_html: str) -> list[str]:
    """Return the report's info lines (one per building outcome); fall back to the whole text."""
    raw = report_html or ""
    cell = re.search(r"<th>\s*(?:資訊|资讯|Information|Info)\s*</th>\s*<td[^>]*>(.*?)</td>", raw, re.S | re.I)
    chunks: list[str] = []
    if cell:
        chunks = re.findall(r"<div[^>]*>(.*?)</div>", cell.group(1), re.S | re.I) or [cell.group(1)]
    if not chunks:
        # Plain text / snippet: split into one segment per building mention so that each
        # outcome ("... 由等級 5 至 3 行宮等级 3被摧毁") is classified on its own.
        chunks = [raw]
    lines: list[str] = []
    for c in chunks:
        t = html.unescape(re.sub(r"<[^>]+>", " ", c))
        t = re.sub(r"\s+", " ", t).strip()
        if not t:
            continue
        if cell:
            lines.append(t)
            continue
        starts = sorted(
            m.start()
            for bre in _BLDG_RE.values()
            for m in re.finditer(bre, t, re.IGNORECASE)
        )
        if len(starts) <= 1:
            lines.append(t)
            continue
        bounds = [0] + starts[1:] + [len(t)]
        lines.extend(seg.strip() for seg in (t[a:b] for a, b in zip(bounds, bounds[1:])) if seg.strip())
    return lines


def _catapult_line_building(line: str) -> str | None:
    for btype, bre in _BLDG_RE.items():
        if re.search(bre, line, re.IGNORECASE):
            return btype
    return None


def _catapult_line_destroyed(line: str) -> tuple[bool, int | None]:
    """(destroyed, level_before) for a line; negated phrases like "未被破壞" are not destruction."""
    for m in _CATA_DESTROYED_RE.finditer(line):
        before = line[: m.start()]
        if _CATA_NEGATED_RE.search(before):
            continue
        lvl = _CATA_LEVEL_BEFORE_RE.search(before)
        return True, (int(lvl.group(1)) if lvl else None)
    return False, None


def parse_catapult_report_html(html: str) -> list[CatapultReportOutcome]:
    """Parse catapult damage/destruction outcomes from a Travian battle report HTML/text.

    Every info line is classified per building, and all hits on the same building in one report
    are collapsed to the final result: old_level = highest level seen before a hit,
    new_level = lowest level after a hit (0 when the building was destroyed).
    """
    lines = _catapult_report_info_lines(html)
    text = " ".join(lines)
    absent: set[str] = set()
    # "Palace was the selected target, but there is no such building in the target village.
    # Random target selected." (ZH: "皇宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。")
    # means the chosen building is already gone: record it as level 0 so it is not re-targeted.
    for btype, bre in _BLDG_RE.items():
        if re.search(
            rf"{bre}\s*(?:為|为|爲|was)?\s*(?:選定目標|选定目标|the\s+selected\s+target)[^。.]{{0,12}}[，,]?\s*"
            rf"(?:但|but)[^。.]{{0,40}}(?:沒有這種建築|没有这种建筑|沒有這個建築|没有这个建筑|no\s+such\s+building)",
            text,
            re.IGNORECASE,
        ):
            absent.add(btype)

    olds: dict[str, list[int]] = {}
    news: dict[str, list[int]] = {}
    destroyed: set[str] = set()
    for line in lines:
        btype = _catapult_line_building(line)
        if not btype:
            continue
        dmg = _CATA_DAMAGED_RE.search(line) or _CATA_LEVEL_CHANGE_RE.search(line)
        if dmg:
            g = [x for x in dmg.groups() if x is not None]
            if len(g) >= 2:
                olds.setdefault(btype, []).append(int(g[0]))
                news.setdefault(btype, []).append(int(g[1]))
                if int(g[1]) == 0:
                    destroyed.add(btype)
        is_destroyed, lvl = _catapult_line_destroyed(line)
        if is_destroyed:
            destroyed.add(btype)
            if lvl is not None and not dmg:
                olds.setdefault(btype, []).append(lvl)

    # Random-shot results: info lines after a "selected target ... no such building" line that
    # are not themselves "no such building" lines (e.g. "山洞等级 2被摧毁", "農場等级 7被摧毁").
    _absent_line_re = re.compile(
        r"(?:沒有這種建築|没有这种建筑|沒有這個建築|没有这个建筑|no\s+such\s+building)", re.IGNORECASE
    )
    random_hits: list[str] = []
    absent_idx = [i for i, line in enumerate(lines) if _absent_line_re.search(line)]
    if absent_idx:
        for line in lines[absent_idx[0] + 1:]:
            if not _absent_line_re.search(line):
                random_hits.append(line)

    outcomes: list[CatapultReportOutcome] = []
    for btype in ("residence", "palace", "command_center", "wall"):
        if btype in absent or btype in destroyed:
            outcomes.append(
                CatapultReportOutcome(
                    building_type=btype,
                    old_level=max(olds[btype]) if olds.get(btype) else None,
                    new_level=0,
                    destroyed=True,
                    target_missing=btype in absent and btype not in destroyed,
                    random_hits=tuple(random_hits) if btype in absent else (),
                )
            )
        elif news.get(btype):
            outcomes.append(
                CatapultReportOutcome(
                    building_type=btype,
                    old_level=max(olds[btype]),
                    new_level=min(news[btype]),
                    destroyed=False,
                )
            )
    return outcomes


def apply_catapult_report(
    store: DeadFarmStore,
    server: str,
    target_village_id: int,
    outcomes: list[CatapultReportOutcome],
    *,
    report_id: str | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Update dead_farm_targets building levels & catapult_missions from parsed report outcomes."""
    ts = time.time() if now is None else float(now)
    updated: dict[str, int] = {}
    for oc in outcomes:
        col = BUILDING_COLUMN.get(oc.building_type)
        if not col:
            continue
        _upd = {col: int(oc.new_level)}
        if oc.building_type == "wall" and int(oc.new_level) == 0:
            _cur_t = store.get_target(server, target_village_id)
            if _cur_t and str(_cur_t.get("fail_reason") or "") == "observation_wall_target":
                _upd["fail_reason"] = ""
        store.update_target(server, target_village_id, **_upd)
        # Level 0 closes the mission as completed whether this wave demolished the building or it
        # was already gone (T-48 behaviour); the note records which, plus any random-shot hits.
        status = "completed" if oc.new_level == 0 else "partial"
        store.complete_catapult_mission(
            server,
            target_village_id=target_village_id,
            building_type=oc.building_type,
            result_level=int(oc.new_level),
            status=status,
            report_id=report_id,
            now=ts,
        )
        if oc.random_hits or oc.target_missing:
            note = (
                "target_missing_before_arrival" if oc.target_missing else "selected_target_destroyed_then_missing"
            )
            if oc.random_hits:
                note += "; random_hit: " + " | ".join(oc.random_hits)
            store.set_catapult_mission_note(
                server,
                target_village_id=target_village_id,
                building_type=oc.building_type,
                report_id=report_id,
                note=note,
            )
        updated[oc.building_type] = int(oc.new_level)
    return updated


@dataclass(frozen=True)
class CatapultBattleReport:
    outcomes: list[CatapultReportOutcome]
    attacker_troops: dict[str, int]
    attacker_losses: dict[str, int]
    attacker_sent_total: int
    attacker_lost_total: int
    has_catapults: bool
    has_defenders: bool
    defenders: dict[str, int]
    defender_unknown: bool
    sword_color: str  # "green" | "yellow" | "red"
    has_rams: bool = False


def parse_catapult_battle_report_html(html: str) -> CatapultBattleReport:
    """Parse building outcomes plus attacker/defender troop tables from a catapult battle report."""
    from travian.modules.dead_farm_scout import _ScoutReportHTMLParser, _extract_troop_row_numbers

    clean = re.sub(r"<script[^>]*>.*?<\/script>", " ", html or "", flags=re.S | re.I)
    outcomes = parse_catapult_report_html(clean)
    parser = _ScoutReportHTMLParser()
    parser.feed(clean)
    atk_troops, atk_losses, _ = _extract_troop_row_numbers(parser.attacker_rows)
    def_troops, _, def_unknown = _extract_troop_row_numbers(parser.defender_rows)

    attacker_troops = {f"t{i}": c for i, c in enumerate(atk_troops, start=1) if c > 0}
    attacker_losses = {f"t{i}": c for i, c in enumerate(atk_losses, start=1) if c > 0}
    defenders = {f"t{i}": c for i, c in enumerate(def_troops, start=1) if c > 0}
    atk_sent = sum(atk_troops)
    atk_lost = sum(atk_losses)
    if atk_sent > 0 and atk_lost >= atk_sent:
        sword = "red"
    elif atk_lost > 0:
        sword = "yellow"
    else:
        sword = "green"
    return CatapultBattleReport(
        outcomes=outcomes,
        attacker_troops=attacker_troops,
        attacker_losses=attacker_losses,
        attacker_sent_total=atk_sent,
        attacker_lost_total=atk_lost,
        has_catapults=attacker_troops.get("t8", 0) > 0,
        has_rams=attacker_troops.get("t7", 0) > 0,
        has_defenders=bool(defenders),
        defenders=defenders,
        defender_unknown=def_unknown,
        sword_color=sword,
    )


def apply_catapult_battle_report(
    store: DeadFarmStore,
    server: str,
    target_village_id: int,
    battle: CatapultBattleReport,
    *,
    report_id: str | None = None,
    own_player_ids: set[int] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Apply catapult building outcomes AND trigger player-wide lockout on defenders or attacker losses."""
    import json as _json
    from travian.modules.dead_farm_player_pause import (
        load_owner_index,
        record_trigger_incidents,
    )
    from travian.modules.dead_farm_scout import STATE_SCOUT_FAILED_INACTIVE

    ts = time.time() if now is None else float(now)
    updated = apply_catapult_report(
        store, server, target_village_id, battle.outcomes, report_id=report_id, now=ts
    )

    troop_lockout = False
    lockout_reason: str | None = None
    # Only lock the player when real defenders were present, defenders were hidden (total wipe),
    # or red sword (total wipe). Do NOT false-lock on a yellow sword with 0 defenders (e.g. 1
    # escort troop lost to passive wall/residence defense).
    if battle.has_defenders or battle.defender_unknown or battle.sword_color == "red":
        troop_lockout = True
        if battle.has_defenders:
            lockout_reason = "catapult_defenders"
        elif battle.sword_color == "red":
            lockout_reason = "catapult_red_sword"
        else:
            lockout_reason = "catapult_yellow_sword"

        store.update_target(
            server,
            target_village_id,
            has_defenders=1,
            defender_summary_json=_json.dumps(battle.defenders, sort_keys=True),
            state=STATE_SCOUT_FAILED_INACTIVE,
            slot_active=0,
            fail_reason=lockout_reason,
            updated_at=ts,
        )
        if not updated:
            store.complete_catapult_mission(
                server,
                target_village_id=target_village_id,
                status="failed_defenders",
                report_id=report_id,
                now=ts,
            )

        owners = load_owner_index(store, server)
        tgt = store.get_target(server, target_village_id)
        tx = int(tgt["x"]) if tgt and tgt.get("x") is not None else None
        ty = int(tgt["y"]) if tgt and tgt.get("y") is not None else None
        owner = owners.owner_for(tx, ty, target_village_id)
        pid = int((owner or {}).get("player_id") or (tgt or {}).get("player_id") or 0)
        pname = str((owner or {}).get("player_name") or (tgt or {}).get("player_name") or "")
        if pid > 0 and tx is not None and ty is not None:
            record_trigger_incidents(
                store,
                server,
                [{
                    "player_id": pid,
                    "player_name": pname,
                    "village_id": int(target_village_id),
                    "x": tx,
                    "y": ty,
                    "reason": lockout_reason,
                    "incident_key": f"catapult:{report_id or int(ts)}:{int(target_village_id)}",
                    "evidence_at": ts,
                }],
                own_player_ids=own_player_ids,
                now=ts,
            )

    return {
        "updated": updated,
        "troop_lockout": troop_lockout,
        "lockout_reason": lockout_reason,
        "sword_color": battle.sword_color,
        "defenders": battle.defenders,
        "attacker_lost_total": battle.attacker_lost_total,
    }


def _resolve_report_url(server: str, href: str, report_id: str | None = None) -> str:
    h = str(href or "").strip()
    base = server.rstrip("/")
    rid = str(report_id or "").strip()
    if rid and ("/building" in h or "reportId=" in h):
        return f"{base}/report?id={rid}"
    if h.startswith("http://") or h.startswith("https://"):
        return h
    if h.startswith("?"):
        return f"{base}/report{h}"
    if h.startswith("/"):
        return f"{base}{h}"
    return f"{base}/{h}"


def fetch_and_ingest_catapult_reports(
    page,
    store: DeadFarmStore,
    server: str,
    *,
    own_player_ids: set[int] | None = None,
    now: float | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Inspect target-village report overviews for landed/awaiting catapult missions.

    Queries /report/overview?villageId=<target_village_id> directly for each pending
    mission so global /report/offensive filters and raid-report flooding never hide
    catapult reports.
    """
    if page is None:
        return []
    ts = time.time() if now is None else float(now)
    missions = store.list_catapult_missions_needing_reports(server, now=ts, limit=50)
    if not missions:
        return []

    from travian.modules.patrol import _goto

    by_tvid: dict[int, dict] = {}
    for m in missions:
        tvid = int(m["target_village_id"])
        by_tvid.setdefault(tvid, m)

    def _is_non_attack_title(text: str, icon: str) -> bool:
        if re.search(r"\biReport1[5-9]\b", icon or ""):
            return True
        low = (text or "").lower()
        if any(tok in low for tok in ("搶奪", "抢夺", "偵察", "侦察", " raids ", " scouts ")):
            return True
        return False

    def _is_attack_title(text: str) -> bool:
        low = (text or "").lower()
        return any(tok in low for tok in ("攻擊", "攻击", " attacks "))

    ingested: list[dict[str, Any]] = []
    per_target_limit = max(1, int(limit))
    base = server.rstrip("/")
    for tvid, mission in by_tvid.items():
        candidate_rows: list[dict[str, Any]] = []
        seen_rids: set[str] = set()
        for page_num in range(1, 4):
            ov_url = (
                f"{base}/report/overview?villageId={tvid}"
                if page_num == 1
                else f"{base}/report/overview?villageId={tvid}&page={page_num}"
            )
            try:
                _goto(page, ov_url)
                page.wait_for_timeout(550)
                rows = page.evaluate(
                    """() => {
                        const out = [];
                        for (const tr of document.querySelectorAll("table#overview tbody tr")) {
                            const cb = tr.querySelector("input[type=checkbox]");
                            const a = tr.querySelector("a[href*='reportId='], a[href^='?id='], a[href*='report?id='], a[href*='berichte.php?id=']");
                            const img = tr.querySelector("img.iReport, i[class*='iReport']");
                            if (!a) continue;
                            const href = a.getAttribute("href") || "";
                            // The reportId= anchor is the (empty) icon/preview link; the visible
                            // title ("08 攻擊 5" / "08 搶奪 5") lives on the "?id=<rid>|<hash>" link.
                            // Reading a.innerText returned "" for every row, so raid rows were never
                            // filtered out and attack rows were never prioritised.
                            let title = (a.textContent || "").trim();
                            if (!title) {
                                for (const la of tr.querySelectorAll("a")) {
                                    const t = (la.textContent || "").trim();
                                    if (t) { title = t; break; }
                                }
                            }
                            if (!title) title = (tr.textContent || "").replace(/\\s+/g, " ").trim();
                            const mRep = href.match(/[?&]reportId=([^&%|]+)/);
                            let rid = mRep ? mRep[1] : (cb ? String(cb.value || "").trim() : "");
                            if (!rid && !href.includes("/building")) {
                                const m = href.match(/[?&]id=([^&%|]+)/);
                                rid = m ? m[1] : "";
                            }
                            out.push({
                                report_id: rid,
                                href: href,
                                icon: img ? String(img.className || "") : "",
                                text: title,
                            });
                        }
                        return out;
                    }"""
                ) or []
            except Exception:
                break
            if not rows:
                break
            for row in rows:
                rid = str(row.get("report_id") or "").strip()
                href = str(row.get("href") or "").strip()
                if not rid or not href or rid in seen_rids:
                    continue
                seen_rids.add(rid)
                if _is_non_attack_title(str(row.get("text") or ""), str(row.get("icon") or "")):
                    continue
                candidate_rows.append(row)
            if any(_is_attack_title(str(r.get("text") or "")) for r in candidate_rows) or len(rows) < 10:
                break

        # Prioritize explicit normal-attack rows ("攻擊" / "attacks") before applying per_target_limit
        candidate_rows.sort(key=lambda r: (0 if _is_attack_title(str(r.get("text") or "")) else 1))

        opened = 0
        for row in candidate_rows:
            if opened >= per_target_limit:
                break
            rid = str(row.get("report_id") or "").strip()
            href = str(row.get("href") or "").strip()
            opened += 1
            try:
                _goto(page, _resolve_report_url(base, href, report_id=rid))
                page.wait_for_timeout(500)
                html = page.evaluate(
                    """() => {
                        const root = document.querySelector("#reportWrapper, .reportWrapper, .paper, #content") || document.body;
                        return root ? root.innerHTML : "";
                    }"""
                ) or ""
                battle = parse_catapult_battle_report_html(html)
                is_wall_mission = str(mission.get("building_type") or "") == "wall"
                if not battle.outcomes and not battle.has_catapults and not (is_wall_mission and battle.has_rams):
                    continue
                res = apply_catapult_battle_report(
                    store,
                    server,
                    tvid,
                    battle,
                    report_id=rid,
                    own_player_ids=own_player_ids,
                    now=ts,
                )
                if res.get("updated") or res.get("troop_lockout"):
                    ingested.append({
                        "report_id": rid,
                        "target_village_id": tvid,
                        **res,
                    })
                    break
            except Exception:
                continue
    return ingested
