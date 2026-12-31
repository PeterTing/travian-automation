#!/usr/bin/env python3
"""Stage 2 Shadow Mode entry point for travian-automation v2 (READ-ONLY, ZERO GAME WRITES).

Safety guarantees enforced in code:
  - GamePort is constructed with shadow_mode=True -> every write method raises ShadowModeWriteError.
  - V2Orchestrator is constructed with shadow_mode=True -> skips all diff/clearing write loops.
  - Opens its own isolated headless Camoufox browser session (never shares v1's browser or lock,
    never disturbs v1's Start all timing).
  - Reads v1 SQLite caches ONLY via SQLite URI mode=ro (never writes into /home/box/travian-automation).
  - Writes structured JSONL + SQLite v2_actions + per-cycle decision log under data/v2/.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from travian.v2.action_log import ActionLogger, ActionVerifier, format_taipei_ts, summarize_action_log
from travian.v2.game_port import GamePort
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, RaidStat, TargetRecord
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.snapshot_loader import load_snapshot_file


def load_readonly_v1_intel(
    v1_data_dir: str | Path,
) -> tuple[dict[str, TargetRecord], dict[str, OasisMeta], dict[str, RaidStat]]:
    """Load targets, oasis_meta, and 48h raid_stats from v1 SQLite files in strict mode=ro."""
    base = Path(v1_data_dir)
    targets: dict[str, TargetRecord] = {}
    oasis_meta: dict[str, OasisMeta] = {}
    raid_stats: dict[str, RaidStat] = {}
    vid_to_xy: dict[int, str] = {}

    df_db = base / "dead_farms.sqlite3"
    if df_db.exists():
        with closing(sqlite3.connect(f"file:{df_db}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute(
                """
                SELECT village_id, x, y, tribe_id, player_id, alliance_id, alliance_name,
                       population, state, fail_reason, wall_level, residence_level,
                       palace_level, has_defenders, resources_json
                FROM dead_farm_targets
                """
            ):
                xy = f"{int(row['x'])}|{int(row['y'])}"
                vid_to_xy[int(row["village_id"])] = xy
                lootable = 0
                cranny = 0
                max_res = 0
                if row["resources_json"]:
                    try:
                        rj = json.loads(row["resources_json"])
                        lootable = int(rj.get("lootable") or rj.get("lootable_total") or 0)
                        cranny = int(rj.get("cranny") or 0)
                        max_res = int(
                            max(
                                int(rj.get("wood") or 0),
                                int(rj.get("clay") or 0),
                                int(rj.get("iron") or 0),
                                int(rj.get("crop") or 0),
                            )
                        )
                    except Exception:
                        pass
                targets[xy] = TargetRecord(
                    xy=xy,
                    x=int(row["x"]),
                    y=int(row["y"]),
                    village_id=int(row["village_id"]),
                    player_id=int(row["player_id"] or 0) or None,
                    is_natars=(int(row["tribe_id"] or 0) == 5 or int(row["player_id"] or 0) == 1),
                    alliance_id=row["alliance_id"],
                    alliance_name=str(row["alliance_name"] or ""),
                    pop=int(row["population"] or 0),
                    state=str(row["state"] or ""),
                    fail_reason=str(row["fail_reason"] or ""),
                    wall=row["wall_level"],
                    res=row["residence_level"],
                    pal=row["palace_level"],
                    has_def=row["has_defenders"],
                    lootable=lootable,
                    cranny=cranny,
                    max_res=max_res,
                )

            cutoff = time.time() - 48.0 * 3600.0
            for row in conn.execute(
                """
                SELECT village_id, COUNT(*) AS n, AVG(haul_total) AS avg_haul,
                       MAX(haul_total) AS max_haul, AVG(carry_capacity) AS avg_cap
                FROM raid_history
                WHERE raided_at >= ?
                GROUP BY village_id
                """,
                (cutoff,),
            ):
                xy = vid_to_xy.get(int(row["village_id"]))
                if xy:
                    raid_stats[xy] = RaidStat(
                        xy=xy,
                        n=int(row["n"] or 0),
                        avg_haul=float(row["avg_haul"] or 0.0),
                        max_haul=float(row["max_haul"] or 0.0),
                        avg_cap=float(row["avg_cap"] or 0.0),
                    )

    oc_db = base / "oasis_cache.sqlite3"
    if oc_db.exists():
        with closing(sqlite3.connect(f"file:{oc_db}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute("SELECT x, y, data_json FROM oasis_cache"):
                xy = f"{int(row['x'])}|{int(row['y'])}"
                otype = ""
                animals: dict[str, int] = {}
                if row["data_json"]:
                    try:
                        dj = json.loads(row["data_json"])
                        otype = str(dj.get("oasis_type") or "")
                        animals = {str(k): int(v) for k, v in (dj.get("animals") or {}).items() if int(v or 0) > 0}
                    except Exception:
                        pass
                oasis_meta[xy] = OasisMeta(xy=xy, oasis_type=otype, animals=animals)

    return targets, oasis_meta, raid_stats


def _check_plan_contradictions(plan) -> list[str]:
    """Verify zero contradictory decisions within a single cycle (e.g. same xy both open & closed/quarantined)."""
    issues: list[str] = []
    for vid, vp in plan.villages.items():
        seen: dict[str, str] = {}
        for pl in vp.lists:
            for r in pl.rows:
                st = f"{pl.name}:{'OPEN' if pl.active else 'CLOSED'}"
                if r.xy in seen:
                    issues.append(f"vid={vid} xy={r.xy} duplicated in {seen[r.xy]} and {st}")
                seen[r.xy] = st
                if r.active != pl.active:
                    issues.append(f"vid={vid} list={pl.name} mixed active/inactive on {r.xy}")
        for qr in vp.quarantine_red + vp.quarantine_yellow:
            if qr.xy in seen:
                issues.append(f"vid={vid} xy={qr.xy} both in active/planned list and quarantine")
            if qr.active:
                issues.append(f"vid={vid} xy={qr.xy} active inside quarantine")
    return issues


def run_shadow_cycles(
    *,
    cycles: int = 6,
    interval_s: float = 660.0,
    out_dir: str | Path = "data/v2",
    mode: str = "same_unit",
    snapshot_json: str | Path | None = None,
    v1_data_dir: str | Path | None = None,
    port: GamePort | None = None,
) -> dict[str, Any]:
    """Run N read-only shadow cycles (live via GamePort, or offline via snapshot_json)."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_path / "shadow_actions.jsonl"
    sqlite_path = out_path / "shadow_actions.db"
    decisions_path = out_path / "shadow_decisions.jsonl"

    logger = ActionLogger(jsonl_path=jsonl_path, sqlite_path=sqlite_path, cycle_id="shadow-0")
    verifier = ActionVerifier()
    organizer = ListOrganizer(mode=mode)  # type: ignore[arg-type]

    own_browser_cm = None
    live_port = port
    if snapshot_json is None and live_port is None:
        os.environ["TRAVIAN_HEADLESS"] = "1"
        from travian.browser import browser_page
        from travian.modules.login import login

        own_browser_cm = browser_page()
        page = own_browser_cm.__enter__()
        login(page)
        live_port = GamePort(page=page, shadow_mode=True, action_logger=logger)
    elif live_port is not None:
        if not live_port.shadow_mode:
            raise RuntimeError("v2_shadow refuses to run with shadow_mode=False!")
        live_port.action_logger = logger

    orch = V2Orchestrator(
        organizer=organizer,
        gateway=None,  # Hard double-guard: shadow orchestrator has no write gateway
        cycle_budget_s=120.0,
        shadow_mode=True,
    )

    cycle_summaries: list[dict[str, Any]] = []
    try:
        for i in range(1, cycles + 1):
            cid = f"shadow-{i}"
            logger.cycle_id = cid
            t0 = time.monotonic()

            if snapshot_json is not None:
                logger.log(
                    phase="intent", role="ShadowRunner", action="read_snapshot", result="pending",
                    intent="load_offline_snapshot", params_after={"path": str(snapshot_json)},
                )
                villages, slots, targets, oasis_meta, raid_stats = load_snapshot_file(snapshot_json)
                logger.log(
                    phase="outcome", role="ShadowRunner", action="read_snapshot", result="ok",
                    intent="load_offline_snapshot",
                    readback={"villages": len(villages), "slots": len(slots)},
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )
                ownership_notices: list[dict[str, Any]] = []
            else:
                assert live_port is not None
                slots = live_port.fetch_live_farm_lists(refresh=True)
                villages = live_port.fetch_live_villages()
                ownership_notices = live_port.read_ownership_changes()
                if v1_data_dir:
                    t_ro = time.monotonic()
                    logger.log(
                        phase="intent", role="ShadowRunner", action="read_v1_intel_ro", result="pending",
                        intent="load_readonly_v1_intel", params_after={"v1_data_dir": str(v1_data_dir)},
                    )
                    targets, oasis_meta, raid_stats = load_readonly_v1_intel(v1_data_dir)
                    logger.log(
                        phase="outcome", role="ShadowRunner", action="read_v1_intel_ro", result="ok",
                        intent="load_readonly_v1_intel",
                        readback={"targets": len(targets), "oases": len(oasis_meta), "raid_stats": len(raid_stats)},
                        duration_ms=(time.monotonic() - t_ro) * 1000.0,
                    )
                else:
                    targets, oasis_meta, raid_stats = {}, {}, {}

            state_map = {(s.list_name, s.xy): {"active": s.active, "troops": s.troops, "slot_id": s.slot_id} for s in slots}
            drifts = verifier.verify_against_next_read(logger.records, state_map)

            rep = orch.run_cycle(
                villages=villages,
                slots=slots,
                targets=targets,
                oasis_meta=oasis_meta,
                raid_stats=raid_stats,
            )
            total_cycle_s = time.monotonic() - t0
            contradictions = _check_plan_contradictions(rep.plan) if rep.plan else []

            # Compact per-village layout summary vs live
            live_active_by_vid: dict[int, int] = {}
            live_lists_by_vid: dict[int, set[str]] = {}
            for s in slots:
                live_lists_by_vid.setdefault(s.village_id, set()).add(s.list_name)
                if s.active:
                    live_active_by_vid[s.village_id] = live_active_by_vid.get(s.village_id, 0) + 1

            layout_cmp: dict[str, Any] = {}
            if rep.plan:
                for vid, vp in rep.plan.villages.items():
                    v2_open = sum(len(pl.rows) for pl in vp.lists if pl.active)
                    v2_closed = sum(len(pl.rows) for pl in vp.lists if not pl.active)
                    layout_cmp[str(vid)] = {
                        "name": vp.village_name,
                        "live_lists": len(live_lists_by_vid.get(vid, set())),
                        "live_active_rows": live_active_by_vid.get(vid, 0),
                        "v2_lists": len(vp.lists),
                        "v2_open_rows": v2_open,
                        "v2_closed_rows": v2_closed,
                        "v2_quarantine_red": len(vp.quarantine_red),
                        "v2_quarantine_yellow": len(vp.quarantine_yellow),
                        "v2_est_res_hr": round(vp.est_total_res_hr),
                        "v2_util_pct": vp.troop_util_pct,
                        "v2_diffs": len(vp.diffs),
                    }

            logger.log(
                phase="decision",
                role="ListOrganizer",
                action="shadow_plan_cycle",
                result="ok" if not contradictions else "failed",
                intent="shadow_organize_all_villages",
                reason=f"mode={mode}",
                params_after={
                    "villages_planned": rep.villages_planned,
                    "total_diffs": rep.total_diffs,
                    "est_total_res_hr": round(rep.plan.total_res_hr) if rep.plan else 0,
                    "ownership_notices": len(ownership_notices),
                    "verifier_drifts": len(drifts),
                    "contradictions": len(contradictions),
                },
                duration_ms=total_cycle_s * 1000.0,
                error="; ".join(contradictions),
            )

            action_summary = summarize_action_log(logger.records, cycle_id=cid)
            entry = {
                "ts_taipei": format_taipei_ts(),
                "cycle_id": cid,
                "mode": mode,
                "total_cycle_s": round(total_cycle_s, 3),
                "plan_elapsed_s": round(rep.elapsed_s, 3),
                "budget_s": rep.budget_s,
                "budget_exceeded": total_cycle_s > rep.budget_s or rep.budget_exceeded,
                "villages_planned": rep.villages_planned,
                "per_village_elapsed_s": {str(k): round(v, 4) for k, v in rep.per_village_elapsed_s.items()},
                "total_diffs": rep.total_diffs,
                "est_total_res_hr": round(rep.plan.total_res_hr) if rep.plan else 0,
                "cross_village_revived_players": sorted(rep.plan.cross_village_revived_players) if rep.plan else [],
                "cross_village_revived_xys": rep.plan.cross_village_revived_xys if rep.plan else {},
                "ownership_notices": ownership_notices,
                "verifier_drifts": len(drifts),
                "contradictions": contradictions,
                "layout_comparison": layout_cmp,
                "actions_by_type": action_summary["totals_by_action"],
                "failures": action_summary["failures"],
            }
            cycle_summaries.append(entry)
            with decisions_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            print(
                f"[{entry['ts_taipei']}] {cid} | total={entry['total_cycle_s']}s (plan={entry['plan_elapsed_s']}s) "
                f"| villages={entry['villages_planned']} | est={entry['est_total_res_hr']:,d} res/hr "
                f"| diffs={entry['total_diffs']} | contradictions={len(contradictions)} | failures={len(entry['failures'])}",
                flush=True,
            )

            if i < cycles and interval_s > 0:
                time.sleep(interval_s)
    finally:
        if own_browser_cm is not None:
            own_browser_cm.__exit__(None, None, None)

    return {
        "cycles_completed": len(cycle_summaries),
        "out_dir": str(out_path),
        "jsonl_path": str(jsonl_path),
        "sqlite_path": str(sqlite_path),
        "decisions_path": str(decisions_path),
        "summary": summarize_action_log(logger.records),
        "cycles": cycle_summaries,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run travian-automation v2 in strict read-only shadow mode.")
    ap.add_argument("--cycles", type=int, default=6)
    ap.add_argument("--interval-s", type=float, default=660.0)
    ap.add_argument("--out-dir", default="data/v2")
    ap.add_argument("--mode", choices=("same_unit", "unit_aware", "baseline"), default="same_unit")
    ap.add_argument("--v1-data-dir", default=None, help="Optional v1 data dir to read SQLite caches in strict mode=ro")
    ap.add_argument("--snapshot-json", default=None, help="Optional offline snapshot JSON for local dry run")
    args = ap.parse_args(argv)
    result = run_shadow_cycles(
        cycles=args.cycles,
        interval_s=args.interval_s,
        out_dir=args.out_dir,
        mode=args.mode,
        v1_data_dir=args.v1_data_dir,
        snapshot_json=args.snapshot_json,
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
