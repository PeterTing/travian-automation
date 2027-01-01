"""Production live runtime wiring for travian-automation v2.

Enabled when TRAVIAN_V2_LIVE=1 (or true/yes/on):
  - Suppresses v1 farm_list, oasis_clear, farm_trim, and dead_farm schedulers.
  - Runs Sender on its own dedicated browser lane (v2_sender_loop).
  - Runs V2Orchestrator (same_unit mode, single WriteGateway) on the main browser lane
    after startup and after each Start all press.
  - Runs one-time oasis cutover normalization when TRAVIAN_V2_OASIS_CUTOVER_LEDGER is set.
  - Enforces onlyLosses=True across all active villages and cleans up any active holding rows.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from travian.v2.action_log import ActionLogger
from travian.v2.budget_loader import load_v1_budget_data_ro
from travian.v2.ceasefire import is_ceasefire_recovery_enabled, run_ceasefire_recovery
from travian.v2.game_port import GamePort
from travian.v2.list_organizer import ListOrganizer
from travian.v2.observation import ObservationTracker
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.quarantine import QuarantineHandler
from travian.v2.rules import (
    DISABLED_VILLAGES,
    configured_send_interval,
    is_holding_list_name,
)
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway

V1_SUPPRESSED_AUTOMATIONS: frozenset[str] = frozenset({
    "farm_list",
    "oasis_clear",
    "farm_trim",
    "dead_farm",
})


def is_v2_live_enabled() -> bool:
    raw = str(os.environ.get("TRAVIAN_V2_LIVE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _v2_log_paths(data_dir: str | Path = "data") -> tuple[Path, Path]:
    base = Path(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    return base / "v2_actions.jsonl", base / "v2_actions.db"


def _load_v1_intel_ro(data_dir: str | Path = "data") -> tuple[dict, dict, dict]:
    from scripts.v2_shadow import load_readonly_v1_intel

    return load_readonly_v1_intel(str(data_dir))


def v2_sender_loop(
    stopped: threading.Event,
    *,
    start_all_done: threading.Event,
    recovery_ready: threading.Event | None = None,
    data_dir: str | Path = "data",
    notify=print,
) -> None:
    """Dedicated browser lane for v2 Sender: ONLY presses Start all every ~10-11 min."""
    from travian.browser import browser_page
    from travian.modules.login import login
    from travian.schedule import schedule_start_all, start_all_due

    interval = configured_send_interval()
    jsonl_path, sqlite_path = _v2_log_paths(data_dir)
    logger = ActionLogger(jsonl_path=jsonl_path, sqlite_path=sqlite_path, cycle_id="sender-0")
    press_idx = 0

    while not stopped.is_set():
        try:
            with browser_page() as page:
                login(page)
                port = GamePort(page=page, shadow_mode=False, action_logger=logger)
                port.dismiss_consent_dialog()
                gw = WriteGateway(page=port, action_logger=logger)
                gw.enable_preflight(
                    max_writes=max(0, int(os.environ.get("TRAVIAN_V2_PREFLIGHT_MAX_WRITES") or 40)),
                    time_budget_s=max(0.0, float(os.environ.get("TRAVIAN_V2_PREFLIGHT_BUDGET_S") or 45.0)),
                )
                sender = Sender(gateway=gw, interval_seconds=interval)
                notify(f"[v2-sender] logged in, dedicated Start all lane ready (interval={interval:.0f}s)")

                while not stopped.is_set():
                    if recovery_ready is not None and not recovery_ready.is_set():
                        stopped.wait(1.0)
                        continue
                    due, next_at = start_all_due()
                    if not due:
                        wait_s = max(1.0, min(5.0, next_at - time.time()))
                        stopped.wait(wait_s)
                        continue

                    press_idx += 1
                    logger.cycle_id = f"sender-{press_idx}"
                    started_wall = time.time()
                    try:
                        ev = sender.press_once()
                    except Exception as exc:
                        msg = str(exc).lower()
                        if "closed" in msg:
                            raise
                        try:
                            if page.get_by_role("textbox", name="Enter your email address or").is_visible():
                                notify("[v2-sender] redirected to login, logging in again")
                                login(page)
                                ev = sender.press_once()
                            else:
                                raise
                        except Exception:
                            raise

                    last_res = gw.audit_log[-1] if gw.audit_log else None
                    per_list = last_res.per_list_counts if last_res is not None else {}
                    total_sent = 0
                    total_refused = 0
                    for v in (per_list or {}).values():
                        v = v or {}
                        sent = int(v.get("raids_sent", v.get("sent", 0)) or 0)
                        total = int(v.get("targets_total", sent + int(v.get("refused", 0) or 0)) or 0)
                        total_sent += sent
                        total_refused += max(0, total - sent)

                    nxt = schedule_start_all(
                        started_wall,
                        success=ev.ok or ev.reason == "preflight_deferred_next_cycle",
                        partial=total_refused > 0,
                        oasis_refused=False,
                    )
                    notify(
                        f"[v2-sender] start_all #{press_idx} ok={ev.ok} lists={len(per_list)} "
                        f"sent={total_sent} refused={total_refused} elapsed={ev.duration_s:.2f}s "
                        f"reason={ev.reason} next_in={max(0, int(nxt - time.time()))}s"
                    )
                    if ev.ok:
                        start_all_done.set()
                    stopped.wait(1.0)
        except Exception as exc:
            notify(f"[v2-sender] browser error: {exc}")
            if stopped.is_set():
                return
            stopped.wait(5.0)



def _koala_patrol_report(data_dir, slots=None, villages=None, targets=None):
    from pathlib import Path
    from travian.v2.patrol import V2Patrol

    try:
        return V2Patrol().check(
            send_history=[], slots=list(slots or []), villages=dict(villages or {}),
            targets=dict(targets or {}),
            discovery_state_path=str(Path(data_dir) / "v2_discovery.json"),
        )
    except Exception:
        return None


def _koala_patrol_findings(data_dir) -> list[str]:
    """List KOALA targets held because they still have a wall or residence."""
    rep = _koala_patrol_report(data_dir)
    if rep is None:
        return []
    return [f.message for f in rep.findings if f.code == "koala_held_not_demolished"]


def _koala_loss_findings(data_dir, slots, villages, targets) -> list[str]:
    rep = _koala_patrol_report(data_dir, slots=slots, villages=villages, targets=targets)
    if rep is None:
        return ["KOALA patrol failed"]
    return [
        f.message for f in rep.errors
        if f.code in ("koala_troop_loss", "koala_held_active", "koala_below_lossless_floor")
    ]


def run_v2_orchestrator_cycle(
    page: Any,
    *,
    state: dict[str, Any],
    data_dir: str | Path = "data",
    notify=print,
) -> dict[str, Any]:
    """Run one bounded v2 ListOrganizer + Clearing + Quarantine cycle on the main browser lane."""
    jsonl_path, sqlite_path = _v2_log_paths(data_dir)
    logger: ActionLogger | None = state.get("logger")
    if logger is None:
        logger = ActionLogger(jsonl_path=jsonl_path, sqlite_path=sqlite_path, cycle_id="orch-0")
        state["logger"] = logger

    port = GamePort(page=page, shadow_mode=False, action_logger=logger)
    port.dismiss_consent_dialog()
    gw = WriteGateway(page=port, action_logger=logger)

    orch: V2Orchestrator | None = state.get("orchestrator")
    if orch is None:
        budget_s = float(os.environ.get("TRAVIAN_V2_CYCLE_BUDGET_S") or 420.0)
        max_clear = int(os.environ.get("TRAVIAN_V2_MAX_CLEARING_PER_CYCLE") or 12)
        mode = str(os.environ.get("TRAVIAN_V2_MODE") or "same_unit")
        organizer = ListOrganizer(mode=mode)  # type: ignore[arg-type]
        orch = V2Orchestrator(
            organizer=organizer,
            gateway=gw,
            cycle_budget_s=budget_s,
            max_clearing_per_cycle=max_clear,
            shadow_mode=False,
            observation=ObservationTracker(store_path=Path(data_dir) / "v2_observation.json"),
            clearing_history_path=str(Path(data_dir) / "v2_clearing_history.sqlite3"),
        )
        state["orchestrator"] = orch
    else:
        orch.gateway = gw

    qh = QuarantineHandler(gateway=gw)

    slots = port.fetch_live_farm_lists(refresh=True)
    villages = port.fetch_live_villages()
    # v2 suppresses the v1 dead-farm scheduler; retain daily public map synchronization.
    map_db = Path(data_dir) / "dead_farms.sqlite3"
    if map_db.exists():
        try:
            from travian.config import SERVER
            from travian.modules.dead_farm_map import DeadFarmStore, normalize_server
            from travian.modules.map_schedule import MapSyncScheduler

            server = normalize_server(str(os.environ.get("TRAVIAN_SERVER") or SERVER))
            map_result = MapSyncScheduler(DeadFarmStore(map_db), server).sync(time.time())
            if map_result["status"] != "skipped":
                notify(f"[v2-orch] map.sql sync {map_result}")
        except Exception as exc:
            notify(f"[v2-orch] map.sql sync failed: {type(exc).__name__}: {exc}")

    targets, oasis_meta, raid_stats = _load_v1_intel_ro(data_dir)
    load_v1_budget_data_ro(v1_data_dir=str(data_dir), villages=villages, slots=slots)

    # Dead-farm discovery -> scouting -> demolition -> observation, on the production path.
    discovery_summary: dict[str, Any] = {}
    if map_db.exists() and not orch.shadow_mode:
        try:
            from travian.v2.discovery_pipeline import DiscoveryPipeline

            pipeline = state.get("discovery")
            if pipeline is None:
                pipeline = DiscoveryPipeline(
                    gateway=gw, observation=orch.observation, data_dir=data_dir,
                    server=str(os.environ.get("TRAVIAN_SERVER") or ""),
                    report_page=getattr(port, "page", None),
                )
                state["discovery"] = pipeline
            else:
                pipeline.gateway = gw
                pipeline.scouter.gateway = gw
                pipeline.demolisher.gateway = gw
                pipeline.quarantine.gateway = gw
                pipeline.observation = orch.observation
                pipeline.report_page = getattr(port, "page", None)
            discovery_summary = pipeline.run(
                villages=villages, slots=slots, targets=targets, oasis_meta=oasis_meta, now=time.time(),
            ).as_dict()
            orch.organizer.observation_pins = pipeline.observation_pins()
            pipeline.bind_koala_organizer(orch.organizer)
            slots = port.fetch_live_farm_lists(refresh=True)
            targets, oasis_meta, raid_stats = _load_v1_intel_ro(data_dir)
            notify(f"[v2-orch] discovery {discovery_summary}")
        except Exception as exc:
            notify(f"[v2-orch] discovery failed: {type(exc).__name__}: {exc}")

    # 1. Post-ceasefire recovery (when TRAVIAN_V2_CEASEFIRE_RECOVERY=1, before first Start all)
    if is_ceasefire_recovery_enabled() and not state.get("ceasefire_recovery_done"):
        max_rec_clear = int(os.environ.get("TRAVIAN_V2_CEASEFIRE_MAX_CLEARING") or 40)
        cf = run_ceasefire_recovery(
            gateway=gw,
            orchestrator=orch,
            villages=villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            max_clearing_waves=max_rec_clear,
        )
        state["ceasefire_recovery_done"] = True
        notify(f"[v2-orch] ceasefire_recovery cleared={cf.clearing_dispatched} deactivated={cf.oases_deactivated_for_queue}")
        slots = port.fetch_live_farm_lists(refresh=True)
        rec_ev = state.get("recovery_ready")
        if rec_ev is not None:
            rec_ev.set()

    # 2. Enforce onlyLosses=True on all active (non-disabled) village lists
    ol_fixed = 0
    for (vid, lname), ol in list(port._only_losses_cache_by_vid.items()):
        if vid in DISABLED_VILLAGES or ol:
            continue
        vstate = villages.get(vid)
        if vstate is None:
            continue
        res = gw.set_only_losses("ListOrganizer", lname, True, village=vstate, reason="v2_enforce_only_losses")
        if res.ok:
            ol_fixed += 1

    # 3. Run bounded V2Orchestrator cycle FIRST (never blocked by oasis cutover!)
    report = orch.run_cycle(
        villages=villages,
        slots=slots,
        targets=targets,
        oasis_meta=oasis_meta,
        raid_stats=raid_stats,
    )

    # 3b. Bounded, resumable oasis cutover batch (interleaved after run_cycle)
    cutover_report: dict[str, Any] = {}
    ledger_env = str(os.environ.get("TRAVIAN_V2_OASIS_CUTOVER_LEDGER") or "").strip()
    if ledger_env and not state.get("oasis_cutover_done"):
        batch_rows = int(os.environ.get("TRAVIAN_V2_OASIS_CUTOVER_BATCH") or 10)
        batch_budget_s = float(os.environ.get("TRAVIAN_V2_OASIS_CUTOVER_BUDGET_S") or 90.0)
        fresh_for_cutover = port.fetch_live_farm_lists(refresh=True)
        try:
            cutover_report = orch.run_oasis_cutover(
                villages=villages,
                slots=fresh_for_cutover,
                targets=targets,
                oasis_meta=oasis_meta,
                ledger_path=ledger_env,
                resume=True,
                max_rows=batch_rows,
                budget_s=batch_budget_s,
            )
            status = cutover_report.get("status")
            notify(
                f"[v2-orch] oasis_cutover status={status} "
                f"verified={len(cutover_report.get('verified') or [])} "
                f"remaining={cutover_report.get('remaining', 0)}"
            )
            if status in ("completed", "already_completed"):
                state["oasis_cutover_done"] = True
        except Exception as exc:
            if "already been performed" in str(exc):
                state["oasis_cutover_done"] = True
                cutover_report = {"status": "already_completed"}
            else:
                raise

    # 4. Same-cycle holding-list active cleanup (never leave any holding row active)
    holding_cleaned = 0
    fresh_slots = port.fetch_live_farm_lists(refresh=True)
    holding_active: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for sl in fresh_slots:
        if sl.village_id in DISABLED_VILLAGES:
            continue
        if sl.active and is_holding_list_name(sl.list_name):
            holding_active.setdefault((sl.village_id, sl.list_name), []).append(
                {"xy": sl.xy, "active": True}
            )
    for (vid, lname), rows in holding_active.items():
        vstate = villages.get(vid)
        for row in rows:
            res = gw.set_slot_active(
                "QuarantineHandler",
                list_name=lname,
                xy=row["xy"],
                active=False,
                village=vstate,
                reason="holding_cleanup",
            )
            if res.ok:
                holding_cleaned += 1

    summary = {
        "cycle": report.cycle_index,
        "elapsed_s": round(report.elapsed_s, 2),
        "budget_exceeded": report.budget_exceeded,
        "villages_planned": report.villages_planned,
        "total_diffs": report.total_diffs,
        "writes_attempted": report.writes_attempted,
        "writes_ok": report.writes_ok,
        "writes_failed": report.writes_failed,
        "clearing_dispatched": report.clearing_dispatched,
        "only_losses_fixed": ol_fixed,
        "holding_cleaned": holding_cleaned,
        "refusals": sum(1 for r in gw.action_logger.records if r.result == "refused"),
        "cutover": cutover_report.get("status") if cutover_report else None,
        "discovery": discovery_summary,
        "koala_held": sorted((discovery_summary.get("koala_held") or {}).keys()),
        "patrol_koala_held": _koala_patrol_findings(data_dir),
        "patrol_koala_errors": _koala_loss_findings(data_dir, slots, villages, targets),
    }
    notify(f"[v2-orch] cycle={summary}")
    return summary
