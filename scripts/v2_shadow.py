#!/usr/bin/env python3
"""Stage 2 Shadow Mode entry point for travian-automation v2 (READ-ONLY, ZERO GAME WRITES).

Safety guarantees enforced in code:
  - GamePort is constructed with shadow_mode=True -> every write method raises ShadowModeWriteError.
  - V2Orchestrator is constructed with shadow_mode=True -> skips all diff/clearing write loops.
  - Opens its own isolated headless Camoufox browser session (never shares v1's browser or lock,
    never disturbs v1's Start all timing).
  - Writes structured JSONL + SQLite v2_actions + per-cycle decision log under data/v2/.
  - Runs ActionVerifier on cycle N+1 against the next live read and summarizes per-action-type
    ok / failed / mismatch / refused counts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from travian.v2.action_log import ActionLogger, ActionVerifier, format_taipei_ts, summarize_action_log
from travian.v2.game_port import GamePort
from travian.v2.list_organizer import ListOrganizer
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.snapshot_loader import load_snapshot_file


def run_shadow_cycles(
    *,
    cycles: int = 6,
    interval_s: float = 660.0,
    out_dir: str | Path = "data/v2",
    mode: str = "same_unit",
    snapshot_json: str | Path | None = None,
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
                targets, oasis_meta, raid_stats = {}, {}, {}

            # Verify previous cycle outcomes against this fresh read
            state_map = {(s.list_name, s.xy): {"active": s.active, "troops": s.troops, "slot_id": s.slot_id} for s in slots}
            drifts = verifier.verify_against_next_read(logger.records, state_map)

            rep = orch.run_cycle(
                villages=villages,
                slots=slots,
                targets=targets,
                oasis_meta=oasis_meta,
                raid_stats=raid_stats,
            )

            logger.log(
                phase="decision",
                role="ListOrganizer",
                action="shadow_plan_cycle",
                result="ok",
                intent="shadow_organize_all_villages",
                reason=f"mode={mode}",
                params_after={
                    "villages_planned": rep.villages_planned,
                    "total_diffs": rep.total_diffs,
                    "est_total_res_hr": round(rep.plan.total_res_hr) if rep.plan else 0,
                    "ownership_notices": len(ownership_notices),
                    "verifier_drifts": len(drifts),
                },
                duration_ms=rep.elapsed_s * 1000.0,
            )

            action_summary = summarize_action_log(logger.records, cycle_id=cid)
            entry = {
                "ts_taipei": format_taipei_ts(),
                "cycle_id": cid,
                "mode": mode,
                "elapsed_s": round(rep.elapsed_s, 3),
                "budget_s": rep.budget_s,
                "budget_exceeded": rep.budget_exceeded,
                "villages_planned": rep.villages_planned,
                "per_village_elapsed_s": {str(k): round(v, 4) for k, v in rep.per_village_elapsed_s.items()},
                "total_diffs": rep.total_diffs,
                "est_total_res_hr": round(rep.plan.total_res_hr) if rep.plan else 0,
                "cross_village_revived_players": sorted(rep.plan.cross_village_revived_players) if rep.plan else [],
                "ownership_notices": len(ownership_notices),
                "verifier_drifts": len(drifts),
                "actions_by_type": action_summary["totals_by_action"],
                "failures": action_summary["failures"],
            }
            cycle_summaries.append(entry)
            with decisions_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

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
    ap.add_argument("--snapshot-json", default=None, help="Optional offline snapshot JSON for local dry run")
    args = ap.parse_args(argv)
    result = run_shadow_cycles(
        cycles=args.cycles,
        interval_s=args.interval_s,
        out_dir=args.out_dir,
        mode=args.mode,
        snapshot_json=args.snapshot_json,
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
