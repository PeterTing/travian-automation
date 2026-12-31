"""Load read-only live JSON snapshots into typed v2 models."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from travian.v2.models import OasisMeta, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.rules import slot_target_is_oasis


def load_snapshot_dict(
    snap: dict[str, Any],
) -> tuple[
    dict[int, VillageState],
    list[SlotRecord],
    dict[str, TargetRecord],
    dict[str, OasisMeta],
    dict[str, RaidStat],
]:
    villages: dict[int, VillageState] = {}
    for k, v in (snap.get("villages") or {}).items():
        vid = int(k)
        villages[vid] = VillageState(
            village_id=vid,
            name=str(v.get("name") or vid),
            tribe=int(v.get("tribe") or 1),
            x=int(v.get("x") or 0),
            y=int(v.get("y") or 0),
            total_troops={u: int(n) for u, n in (v.get("total") or {}).items() if int(n or 0) > 0},
            home_troops={u: int(n) for u, n in (v.get("home") or {}).items() if int(n or 0) > 0},
        )

    slots: list[SlotRecord] = []
    for fl in snap.get("farm_lists") or []:
        vid = int(fl.get("village_id") or 0)
        lid = int(fl.get("list_id") or fl.get("id") or 0)
        lname = str(fl.get("name") or "")
        for sl in fl.get("slots") or []:
            x, y = sl.get("x"), sl.get("y")
            if x is None or y is None:
                continue
            slots.append(
                SlotRecord(
                    village_id=vid,
                    list_id=lid,
                    list_name=lname,
                    slot_id=sl.get("slot_id"),
                    x=int(x),
                    y=int(y),
                    xy=f"{int(x)}|{int(y)}",
                    target_name=str(sl.get("target_name") or ""),
                    distance=float(sl.get("distance") or 0.0),
                    troops={u: int(n) for u, n in (sl.get("troops") or {}).items() if int(n or 0) > 0},
                    haul=int(sl.get("haul") or 0),
                    booty_max=int(sl.get("booty_max") or 0),
                    icon=sl.get("icon"),
                    active=bool(sl.get("active")),
                    is_oasis=slot_target_is_oasis(sl),
                )
            )

    targets: dict[str, TargetRecord] = {}
    for xy, t in (snap.get("targets") or {}).items():
        parts = xy.split("|")
        tx, ty = (int(parts[0]), int(parts[1])) if len(parts) == 2 else (0, 0)
        targets[xy] = TargetRecord(
            xy=xy,
            x=tx,
            y=ty,
            village_id=t.get("village_id"),
            player_id=t.get("player_id"),
            is_natars=bool(t.get("is_natars")),
            alliance_id=t.get("alliance_id"),
            alliance_name=str(t.get("alliance_name") or ""),
            pop=int(t.get("pop") or 0),
            state=str(t.get("state") or ""),
            fail_reason=str(t.get("fail_reason") or ""),
            wall=t.get("wall"),
            res=t.get("res"),
            pal=t.get("pal"),
            has_def=t.get("has_def"),
            lootable=int(t.get("lootable") or 0),
            cranny=int(t.get("cranny") or 0),
            max_res=int(t.get("max_res") or 0),
        )

    oasis_meta: dict[str, OasisMeta] = {}
    for xy, om in (snap.get("oasis_meta") or {}).items():
        oasis_meta[xy] = OasisMeta(
            xy=xy,
            oasis_type=str(om.get("oasis_type") or ""),
            animals={str(k): int(v) for k, v in (om.get("animals") or {}).items() if int(v or 0) > 0},
        )

    raid_stats: dict[str, RaidStat] = {}
    for xy, rs in (snap.get("raid_stats") or {}).items():
        raid_stats[xy] = RaidStat(
            xy=xy,
            n=int(rs.get("n") or 0),
            avg_haul=float(rs.get("avg_haul") or 0.0),
            max_haul=float(rs.get("max_haul") or 0.0),
            avg_cap=float(rs.get("avg_cap") or 0.0),
        )

    return villages, slots, targets, oasis_meta, raid_stats


def load_snapshot_file(path: str | Path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return load_snapshot_dict(data)
