"""Shadow invariants for every Peter standing rule in the v2 spec.

Each invariant returns violation strings; an empty list means the plan satisfies it.
"""
from __future__ import annotations

from typing import Any

from travian.v2.models import OrganizePlan, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    is_asi,
    is_brick_iron_oasis,
    is_holding_list_name,
    is_koala,
)

INVARIANT_NAMES = (
    "disabled_village",
    "asi_never_raided",
    "koala_conquered_removed",
    "min_troop_floor",
    "clearing_before_oasis_open",
    "full_bag_never_downsized",
    "no_mixed_active_inactive_lists",
    "no_active_holding_rows",
    "affordable_within_home_troops",
    "oasis_dead_never_mixed",
    "clay_iron_oasis_split",
    "oasis_lists_before_dead_lists",
    "list_row_cap_100",
    "no_duplicate_rows",
    "quarantine_rows_inactive",
)


def _planned_rows(vp):
    for pl in vp.lists:
        for r in pl.rows:
            yield pl, r


def check_plan_invariants(
    plan: OrganizePlan,
    *,
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    targets: dict[str, TargetRecord],
    raid_stats: dict[str, RaidStat],
    oasis_meta: dict[str, Any] | None = None,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return (violations, contradictions, per-invariant violation counts)."""
    v: dict[str, list[str]] = {k: [] for k in INVARIANT_NAMES}
    contradictions: list[str] = []
    oasis_meta = oasis_meta or {}

    live_by_vid_xy: dict[tuple[int, str], SlotRecord] = {}
    for s in slots:
        key = (s.village_id, s.xy)
        prev = live_by_vid_xy.get(key)
        if prev is None or (s.active and not prev.active):
            live_by_vid_xy[key] = s

    # Live holding-list rows that are active in the game and that the plan leaves active.
    planned_active: dict[tuple[int, str], bool] = {}

    for vid, vp in plan.villages.items():
        if vid in DISABLED_VILLAGES:
            v["disabled_village"].append(f"vid={vid} disabled_village_included")
        village = villages.get(vid)
        tribe = village.tribe if village else vp.tribe
        seen: dict[str, str] = {}
        seen_dead = False
        used: dict[str, int] = {}
        for pl in vp.lists:
            if pl.kind == "dead":
                seen_dead = True
            elif pl.kind.startswith("oasis") and seen_dead:
                v["oasis_lists_before_dead_lists"].append(f"vid={vid} oasis_after_dead:{pl.name}")
            if len(pl.rows) > 100:
                v["list_row_cap_100"].append(f"vid={vid} list_gt_100:{pl.name}={len(pl.rows)}")
            if is_holding_list_name(pl.name) and pl.active:
                v["no_active_holding_rows"].append(f"vid={vid} planned_holding_list_active:{pl.name}")
            states = set()
            kinds = set()
            oasis_kinds = set()
            for r in pl.rows:
                states.add(bool(r.active))
                kinds.add("oasis" if r.is_oasis else "dead")
                if r.is_oasis:
                    oasis_kinds.add(r.oasis_kind)
                st = f"{pl.name}:{'OPEN' if pl.active else 'CLOSED'}"
                if r.xy in seen:
                    contradictions.append(f"vid={vid} xy={r.xy} duplicated in {seen[r.xy]} and {st}")
                    v["no_duplicate_rows"].append(f"vid={vid} xy={r.xy} duplicated")
                seen[r.xy] = st
                planned_active[(vid, r.xy)] = bool(pl.active and r.active)
                if r.active != pl.active:
                    contradictions.append(f"vid={vid} list={pl.name} mixed active/inactive on {r.xy}")
                tgt = targets.get(r.xy)
                if is_asi(tgt):
                    v["asi_never_raided"].append(f"vid={vid} asi_target:{r.xy}")
                if (
                    tgt is not None
                    and is_koala(tgt)
                    and not r.is_oasis
                    and not r.is_natars
                    and pl.active
                    and not r.source_was_active
                ):
                    v["koala_conquered_removed"].append(f"vid={vid} koala_target_opened:{r.xy}")
                if pl.active and r.active:
                    for u, n in r.troops.items():
                        n = int(n or 0)
                        if n <= 0:
                            continue
                        fl = attack_floor(tribe, u)
                        if n < fl:
                            v["min_troop_floor"].append(
                                f"vid={vid} tribe={tribe} xy={r.xy} {u}={n}<floor{fl}"
                            )
                        used[u] = used.get(u, 0) + n  # one Start-all round: sum of row counts
                        home_u = int(village.home_troops.get(u, 0) or 0) if village is not None else 0
                        if village is not None and village.home_troops and n > max(home_u, int((live_by_vid_xy.get((vid, r.xy)).troops.get(u, 0) if live_by_vid_xy.get((vid, r.xy)) else 0) or 0)):
                            v["affordable_within_home_troops"].append(
                                f"vid={vid} row {r.xy} {u}={n} > home {home_u}"
                            )
                    if r.is_oasis and not r.source_was_active and not r.clearing_verified:
                        v["clearing_before_oasis_open"].append(
                            f"vid={vid} oasis_opened_without_verified_clearing:{r.xy}"
                        )
                if not r.is_oasis and pl.active:
                    rs = raid_stats.get(r.xy)
                    live = live_by_vid_xy.get((vid, r.xy))
                    full = bool(r.full_bag or (rs and rs.consecutive_full_bags >= 1))
                    if full:
                        cur = {u: int(n) for u, n in (live.troops if live else r.orig_troops).items() if int(n or 0) > 0}
                        if rs and rs.last_sent_troops:
                            for u, n in rs.last_sent_troops.items():
                                cur[u] = max(cur.get(u, 0), int(n or 0))
                        if sum(int(n or 0) for n in r.troops.values()) < sum(cur.values()):
                            v["full_bag_never_downsized"].append(
                                f"vid={vid} full_bag_downsized:{r.xy} planned={r.troops} current={cur}"
                            )
            if len(states) > 1 or (states and (True in states) != bool(pl.active) and len(states) == 1):
                v["no_mixed_active_inactive_lists"].append(f"vid={vid} list={pl.name} mixed_or_state_mismatch")
            if len(kinds) > 1:
                v["oasis_dead_never_mixed"].append(f"vid={vid} list={pl.name} mixes_oasis_and_dead")
            if pl.kind == "dead" and "oasis" in kinds:
                v["oasis_dead_never_mixed"].append(f"vid={vid} dead_list={pl.name} contains_oasis")
            if pl.kind.startswith("oasis") and "dead" in kinds:
                v["oasis_dead_never_mixed"].append(f"vid={vid} oasis_list={pl.name} contains_dead")
            if len(oasis_kinds) > 1:
                v["clay_iron_oasis_split"].append(f"vid={vid} list={pl.name} mixes_brick_iron_and_other")
            if pl.kind == "oasis_brick_iron" and "other" in oasis_kinds:
                v["clay_iron_oasis_split"].append(f"vid={vid} brick_iron_list={pl.name} contains_other_oasis")
            if pl.kind == "oasis_other" and "brick_iron" in oasis_kinds:
                v["clay_iron_oasis_split"].append(f"vid={vid} other_list={pl.name} contains_brick_iron_oasis")
        for qr in vp.quarantine_red + vp.quarantine_yellow:
            if qr.xy in seen:
                contradictions.append(f"vid={vid} xy={qr.xy} both in planned list and quarantine")
            if qr.active:
                v["quarantine_rows_inactive"].append(f"vid={vid} active_in_quarantine:{qr.xy}")
        if village is not None:
            for u, n in used.items():
                total_u = int(village.total_troops.get(u, 0) or 0)
                if n > total_u:
                    v["affordable_within_home_troops"].append(
                        f"vid={vid} per_round_need {u}={n} > owned_total {total_u}"
                    )

    # Live game state: an active row sitting in a holding list is a violation the plan must clear.
    for s in slots:
        if s.active and is_holding_list_name(s.list_name):
            if planned_active.get((s.village_id, s.xy), False) or (s.village_id, s.xy) not in planned_active:
                v["no_active_holding_rows"].append(
                    f"vid={s.village_id} live_active_holding_row:{s.list_name}:{s.xy}"
                )

    violations: list[str] = []
    counts: dict[str, int] = {}
    for name in INVARIANT_NAMES:
        counts[name] = len(v[name])
        violations.extend(f"[{name}] {msg}" for msg in v[name])
    return violations, contradictions, counts
