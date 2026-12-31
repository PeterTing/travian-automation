#!/usr/bin/env python3
"""Stage 2 Shadow Mode entry point for travian-automation v2 (READ-ONLY, ZERO GAME WRITES).

Supports:
  - Plan B (zero extra browser): reads v1 SQLite caches (mode=ro) + bot_config.json + base
    snapshot overlaid with live troop_ledger village_snapshots & troop_writes. Adds ZERO
    extra network load when Tailscale exit node is on DERP relay.
  - Plan A (browser GamePort shadow): automatically enabled ONLY when Tailscale exit node
    is 'direct' AND v1 has completed >=2 consecutive Start alls with zero send-lane timeouts
    (30s login wait + 1 retry). Immediately falls back / stops if v1 is disturbed.

Hard safety guarantees:
  - GamePort is ALWAYS shadow_mode=True -> every write method raises ShadowModeWriteError.
  - V2Orchestrator is ALWAYS shadow_mode=True with gateway=None.
  - Never writes into /home/box/travian-automation.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from travian.v2.action_log import ActionLogger, ActionVerifier, format_taipei_ts, summarize_action_log
from travian.v2.game_port import GamePort
from travian.v2.budget_loader import load_v1_budget_data_ro
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.invariants import check_plan_invariants
from travian.v2.rules import is_asi, is_holding_list_name
from travian.v2.rules import slot_target_is_oasis
from travian.v2.snapshot_loader import load_snapshot_file

TZ_TAIPEI = timezone(timedelta(hours=8))


def check_tailscale_exit_node() -> dict[str, Any]:
    """Observe-only check of Tailscale exit node (direct vs relay). Makes zero network changes."""
    try:
        proc = subprocess.run(["tailscale", "status"], capture_output=True, text=True, timeout=10)
        for line in proc.stdout.splitlines():
            if "exit node" in line or "petertingmac-studio" in line:
                is_direct = "direct " in line and "relay " not in line
                return {"raw": line.strip(), "is_direct": is_direct, "mode": "direct" if is_direct else "relay"}
    except Exception as exc:
        return {"raw": str(exc), "is_direct": False, "mode": "unknown"}
    return {"raw": "not_found", "is_direct": False, "mode": "unknown"}


def check_v1_health(
    *,
    v1_data_dir: str | Path,
    v1_log_path: str | Path = "/tmp/travian-bot.log",
    since_epoch: float | None = None,
) -> dict[str, Any]:
    """Read-only v1 health check: Start all times, gaps, oasis counts, and send-lane timeouts."""
    now = time.time()
    since = since_epoch if since_epoch is not None else (now - 3600.0)
    rounds: list[dict[str, Any]] = []
    tl_db = Path(v1_data_dir) / "troop_ledger.sqlite3"
    if tl_db.exists():
        with closing(sqlite3.connect(f"file:{tl_db}?mode=ro", uri=True)) as conn:
            # Group Start-all dispatches (kind in ('oasis', 'non')) into 2-minute buckets
            raw = list(
                conn.execute(
                    """
                    SELECT CAST(sent_at / 120 AS INT) AS bucket,
                           MIN(sent_at) AS ts,
                           SUM(CASE WHEN kind='oasis' THEN 1 ELSE 0 END) AS oasis_rows,
                           SUM(CASE WHEN kind='non' THEN 1 ELSE 0 END) AS non_rows
                    FROM dispatches
                    WHERE sent_at >= ? AND kind IN ('oasis', 'non')
                    GROUP BY bucket
                    ORDER BY ts
                    """,
                    (since,),
                )
            )
            prev_ts: float | None = None
            for _b, ts, o_cnt, n_cnt in raw:
                gap = round(float(ts) - prev_ts, 1) if prev_ts is not None else None
                prev_ts = float(ts)
                rounds.append(
                    {
                        "ts_taipei": datetime.fromtimestamp(float(ts), TZ_TAIPEI).strftime("%H:%M:%S"),
                        "ts_epoch": float(ts),
                        "oasis_sent": int(o_cnt or 0),
                        "non_oasis_sent": int(n_cnt or 0),
                        "gap_s": gap,
                        "gap_over_11_5m": bool(gap is not None and gap > 690.0),
                    }
                )

    timeouts = 0
    login_redirects = 0
    log_p = Path(v1_log_path)
    if log_p.exists():
        lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines()[-2500:]
        for line in lines:
            if "send lane round failed" in line:
                timeouts += 1
            if "redirected to login" in line:
                login_redirects += 1

    # Two consecutive clean Start all rounds = last 2 rounds have gap <= 690s and no recent timeout
    clean_consecutive = 0
    if len(rounds) >= 2 and timeouts == 0 and login_redirects == 0:
        for r in reversed(rounds):
            if r["gap_s"] is None or r["gap_s"] <= 690.0:
                clean_consecutive += 1
            else:
                break

    return {
        "rounds": rounds,
        "max_gap_s": max((r["gap_s"] for r in rounds if r["gap_s"] is not None), default=0.0),
        "gaps_over_11_5m": [r for r in rounds if r["gap_over_11_5m"]],
        "send_lane_timeouts_recent": timeouts,
        "login_redirects_recent": login_redirects,
        "clean_consecutive_start_alls": clean_consecutive,
    }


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
                lootable, cranny, max_res = 0, 0, 0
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
            # Live raid reports: consecutive full bags (haul >= 95% carry) from the latest raids.
            recent: dict[int, list[sqlite3.Row]] = {}
            for row in conn.execute(
                """
                SELECT village_id, sent_troops_json, haul_total, carry_capacity, raided_at
                FROM raid_history
                WHERE raided_at >= ?
                ORDER BY village_id, raided_at DESC
                """,
                (time.time() - 24.0 * 3600.0,),
            ):
                lst = recent.setdefault(int(row["village_id"]), [])
                if len(lst) < 6:
                    lst.append(row)
            for tv, lst in recent.items():
                xy = vid_to_xy.get(tv)
                if not xy:
                    continue
                rs = raid_stats.setdefault(xy, RaidStat(xy=xy))
                streak = 0
                for rr in lst:
                    cap = float(rr["carry_capacity"] or 0.0)
                    haul = float(rr["haul_total"] or 0.0)
                    if cap > 0 and haul >= cap * 0.95:
                        streak += 1
                    else:
                        break
                rs.consecutive_full_bags = streak
                try:
                    rs.last_sent_troops = {
                        u: int(n) for u, n in json.loads(lst[0]["sent_troops_json"] or "{}").items() if int(n or 0) > 0
                    }
                except Exception:
                    rs.last_sent_troops = {}
                rs.last_capacity = float(lst[0]["carry_capacity"] or 0.0)
                rs.last_haul = float(lst[0]["haul_total"] or 0.0)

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


def load_clearing_evidence_ro(
    *,
    v1_data_dir: str | Path,
    oasis_meta: dict[str, OasisMeta],
    now: float | None = None,
) -> dict[str, Any]:
    """Mark oasis_meta[xy].clearing_verified from v1 persisted state (read-only).

    Verified only if a clearing wave for that oasis was sent AFTER the row was last closed
    (bot_config rules.closed) and has landed (return_at <= now). animals == {} is not evidence.
    Sources: v1 bot_config.json rules.clearing_waves (read-only) and troop_ledger dispatches kind='clear'.
    """
    now = time.time() if now is None else now
    base = Path(v1_data_dir)
    closed_at: dict[str, float] = {}
    waves: dict[str, list[tuple[float, float]]]= {}
    cfg_path = base.parent / "bot_config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            rules = (((cfg.get("automations") or {}).get("farm_list") or {}).get("rules") or {})
            for key, info in (rules.get("closed") or {}).items():
                parts = str(key).split(":")
                if len(parts) == 3 and isinstance(info, dict):
                    xy = f"{int(parts[1])}|{int(parts[2])}"
                    closed_at[xy] = max(closed_at.get(xy, 0.0), float(info.get("at") or 0.0))
            for _k, w in (rules.get("clearing_waves") or {}).items():
                parts = str((w or {}).get("row_key") or "").split(":")
                if len(parts) == 3:
                    xy = f"{int(parts[1])}|{int(parts[2])}"
                    waves.setdefault(xy, []).append((float(w.get("sent_at") or 0.0), float(w.get("return_at") or 0.0)))
        except Exception:
            pass
    tl_db = base / "troop_ledger.sqlite3"
    if tl_db.exists():
        with closing(sqlite3.connect(f"file:{tl_db}?mode=ro", uri=True)) as conn:
            for row_key, sent_at, return_at in conn.execute(
                "SELECT row_key, sent_at, return_at FROM dispatches WHERE kind='clear' AND sent_at >= ?",
                (now - 48 * 3600.0,),
            ):
                parts = str(row_key or "").split(":")
                if len(parts) == 3:
                    xy = f"{int(parts[1])}|{int(parts[2])}"
                    waves.setdefault(xy, []).append((float(sent_at or 0.0), float(return_at or 0.0)))
    verified = 0
    for xy, om in oasis_meta.items():
        c_at = closed_at.get(xy, 0.0)
        ok = False
        note = "no_clearing_after_last_close"
        for sent, ret in waves.get(xy, []):
            if sent > c_at:
                if ret and ret <= now:
                    ok = True
                    note = "clearing_landed_after_close"
                    break
                note = "clearing_in_flight"
        om.clearing_verified = ok
        om.clearing_note = note
        verified += int(ok)
    return {"oases": len(oasis_meta), "clearing_verified": verified, "closed_records": len(closed_at)}


def load_freshest_farm_list_structure(
    *,
    snapshot_json: str | Path,
    extra_globs: tuple[str, ...] = ("/tmp/patrol_farmlists*.json",),
) -> tuple[dict[int, VillageState], list[SlotRecord], dict[str, Any]]:
    """Pick the newest persisted full farm-list structure (read-only), no browser, no network.

    Candidates: the base snapshot JSON and any GraphQL bootstrap dumps v1 patrol saved
    (ownPlayer.farmLists). Returns villages, slots, and freshness metadata.
    """
    import glob as _glob

    candidates: list[tuple[float, str, str]] = []
    snap = json.loads(Path(snapshot_json).read_text(encoding="utf-8"))
    candidates.append((float(snap.get("fetched_at") or 0.0), "snapshot", str(snapshot_json)))
    for g in extra_globs:
        for f in _glob.glob(g):
            try:
                d = json.loads(Path(f).read_text(encoding="utf-8"))
                if isinstance(d, dict) and ((d.get("ownPlayer") or {}).get("farmLists")):
                    ts = float((d.get("bootstrapData") or {}).get("timestamp") or Path(f).stat().st_mtime)
                    candidates.append((ts, "graphql_dump", f))
            except Exception:
                continue
    candidates.sort(key=lambda c: -c[0])
    best_ts, kind, path = candidates[0]
    villages, slots, _t, _o, _r = load_snapshot_file(snapshot_json)
    if kind == "graphql_dump":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        new_slots: list[SlotRecord] = []
        for fl in d["ownPlayer"]["farmLists"]:
            vid = int(((fl.get("ownerVillage") or {}).get("id")) or 0)
            lid = int(fl.get("id") or 0)
            lname = str(fl.get("name") or "")
            for sl in fl.get("slots") or []:
                t = sl.get("target") or {}
                if t.get("x") is None or t.get("y") is None:
                    continue
                lr = sl.get("lastRaid") or {}
                haul = sum(int(x or 0) for x in (lr.get("raidedResources") or {}).values())
                new_slots.append(
                    SlotRecord(
                        village_id=vid,
                        list_id=lid,
                        list_name=lname,
                        slot_id=sl.get("id"),
                        x=int(t["x"]),
                        y=int(t["y"]),
                        xy=f"{int(t['x'])}|{int(t['y'])}",
                        target_name=str(t.get("name") or ""),
                        distance=float(sl.get("distance") or 0.0),
                        troops={u: int(n) for u, n in (sl.get("troop") or {}).items() if int(n or 0) > 0},
                        haul=haul,
                        booty_max=int(lr.get("bootyMax") or 0),
                        icon=lr.get("icon"),
                        active=bool(sl.get("isActive")),
                        is_oasis=slot_target_is_oasis(sl),
                    )
                )
        slots = new_slots
    meta = {
        "structure_source": path,
        "structure_kind": kind,
        "structure_ts_taipei": format_taipei_ts(best_ts),
        "structure_age_min": round((time.time() - best_ts) / 60.0, 1),
        "candidates": len(candidates),
        "slots": len(slots),
    }
    return villages, slots, meta


def overlay_live_troop_ledger(
    *,
    v1_data_dir: str | Path,
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
) -> tuple[dict[int, VillageState], list[SlotRecord], int]:
    """Overlay latest village_snapshots & recent troop_writes from troop_ledger.sqlite3 (mode=ro)."""
    tl_db = Path(v1_data_dir) / "troop_ledger.sqlite3"
    writes_applied = 0
    if not tl_db.exists():
        return villages, slots, 0
    with closing(sqlite3.connect(f"file:{tl_db}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT village_id, total_json, home_json, tribe FROM village_snapshots"):
            vid = int(row["village_id"])
            if vid in villages:
                try:
                    villages[vid].total_troops = {u: int(n) for u, n in json.loads(row["total_json"] or "{}").items() if int(n or 0) > 0}
                    villages[vid].home_troops = {u: int(n) for u, n in json.loads(row["home_json"] or "{}").items() if int(n or 0) > 0}
                    if row["tribe"]:
                        villages[vid].tribe = int(row["tribe"])
                except Exception:
                    pass
        # Apply latest verified troop_writes on matching (list_id, x, y)
        by_key = {(s.list_id, s.x, s.y): s for s in slots}
        for row in conn.execute(
            """
            SELECT list_id, x, y, after_json
            FROM troop_writes
            WHERE status IN ('ok', 'verified') AND after_json IS NOT NULL
            ORDER BY id ASC
            """
        ):
            sl = by_key.get((int(row["list_id"] or 0), int(row["x"] or 0), int(row["y"] or 0)))
            if sl is not None:
                try:
                    after = json.loads(row["after_json"])
                    if isinstance(after, dict) and after:
                        sl.troops = {u: int(n) for u, n in after.items() if int(n or 0) > 0}
                        writes_applied += 1
                except Exception:
                    pass
    return villages, slots, writes_applied


def _check_plan_invariants(plan, targets: dict[str, TargetRecord]) -> tuple[list[str], list[str]]:
    """Return (rule_violations, contradictions) for a single cycle."""
    violations: list[str] = []
    contradictions: list[str] = []
    for vid, vp in plan.villages.items():
        if vid == 11607:
            violations.append("disabled_village_00-1C_included")
        seen: dict[str, str] = {}
        seen_dead = False
        for pl in vp.lists:
            if pl.kind == "dead":
                seen_dead = True
            elif pl.kind.startswith("oasis") and seen_dead:
                violations.append(f"vid={vid} oasis_after_dead:{pl.name}")
            if len(pl.rows) > 100:
                violations.append(f"vid={vid} list_gt_100:{pl.name}={len(pl.rows)}")
            for r in pl.rows:
                st = f"{pl.name}:{'OPEN' if pl.active else 'CLOSED'}"
                if r.xy in seen:
                    contradictions.append(f"vid={vid} xy={r.xy} duplicated in {seen[r.xy]} and {st}")
                seen[r.xy] = st
                if r.active != pl.active:
                    contradictions.append(f"vid={vid} list={pl.name} mixed active/inactive on {r.xy}")
                if is_asi(targets.get(r.xy)):
                    violations.append(f"vid={vid} asi_target:{r.xy}")
        for qr in vp.quarantine_red + vp.quarantine_yellow:
            if qr.xy in seen:
                contradictions.append(f"vid={vid} xy={qr.xy} both in planned list and quarantine")
            if qr.active:
                violations.append(f"vid={vid} active_in_quarantine:{qr.xy}")
    return violations, contradictions


WATCH_TARGETS = ("82|-67", "164|-80", "-129|-160", "160|-73", "-136|-31", "116|142")
WATCH_LISTS = (2265, 2168, 2241, 2278, 1787, 2056, 708, 2236, 1398)


def _target_decisions(plan, slots: list[SlotRecord]) -> dict[str, Any]:
    out: dict[str, Any] = {"targets": {}, "lists": {}}
    live = {}
    for s in slots:
        live.setdefault(s.xy, []).append(s)
    for xy in WATCH_TARGETS:
        dec: dict[str, Any] = {
            "live": [
                {"village_id": s.village_id, "list_id": s.list_id, "list": s.list_name, "active": s.active, "troops": s.troops}
                for s in live.get(xy, [])
            ],
            "planned": [],
        }
        for vid, vp in plan.villages.items():
            for pl in vp.lists:
                for r in pl.rows:
                    if r.xy == xy:
                        dec["planned"].append({
                            "village": vp.village_name, "tribe": vp.tribe, "list": pl.name,
                            "list_active": pl.active, "troops": r.troops, "full_bag": r.full_bag,
                            "consecutive_full_bags": r.consecutive_full_bags,
                            "clearing_verified": r.clearing_verified, "needs_clearing": r.needs_clearing,
                            "close_reason": pl.close_reason,
                        })
            for qn, qrows in (("quarantine_red", vp.quarantine_red), ("quarantine_yellow", vp.quarantine_yellow)):
                for r in qrows:
                    if r.xy == xy:
                        dec["planned"].append({"village": vp.village_name, "list": qn, "list_active": False, "troops": r.troops})
        if not live.get(xy) and not dec["planned"]:
            dec["note"] = "not_in_farm_lists"
        out["targets"][xy] = dec
    for lid in WATCH_LISTS:
        rows = [s for s in slots if s.list_id == lid]
        if not rows:
            continue
        xys = {s.xy for s in rows}
        vid = rows[0].village_id
        vp = plan.villages.get(vid)
        opened = closed = quar = 0
        if vp:
            for pl in vp.lists:
                for r in pl.rows:
                    if r.xy in xys:
                        if pl.active:
                            opened += 1
                        else:
                            closed += 1
            quar = sum(1 for r in vp.quarantine_red + vp.quarantine_yellow if r.xy in xys)
        out["lists"][str(lid)] = {
            "village_id": vid, "name": rows[0].list_name, "live_rows": len(rows),
            "live_active": sum(1 for s in rows if s.active), "v2_open": opened, "v2_closed": closed, "v2_quarantine": quar,
        }
    return out


def _login_with_retry(page, *, timeout_ms: int = 30_000, retries: int = 1) -> None:
    """Plan A login helper: widened 30s wait + 1 retry (never touches v1's login.py)."""
    from travian.config import EMAIL, PASSWORD, SERVER
    from travian.modules.login import dismiss_cookies

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            page.goto(SERVER, wait_until="domcontentloaded", timeout=timeout_ms)
            email = page.get_by_role("textbox", name="Enter your email address or")
            stock = page.locator("#stockBar")
            email.or_(stock).wait_for(timeout=timeout_ms)
            if not stock.is_visible():
                email.fill(EMAIL)
                page.get_by_role("textbox", name="Enter your password:").fill(PASSWORD)
                page.get_by_role("button", name="Login").click()
                stock.wait_for(timeout=timeout_ms)
            dismiss_cookies(page)
            return
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2.0)
    assert last_err is not None
    raise last_err


def run_shadow_cycles(
    *,
    cycles: int = 6,
    interval_s: float = 660.0,
    out_dir: str | Path = "data/v2",
    mode: str = "same_unit",
    snapshot_json: str | Path | None = None,
    v1_data_dir: str | Path | None = None,
    plan_b_zero_browser: bool = False,
    auto_upgrade_plan_a: bool = False,
    port: GamePort | None = None,
    send_interval_s: float | None = None,
) -> dict[str, Any]:
    """Run N read-only shadow cycles (Plan B zero-browser or Plan A live GamePort)."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_path / "shadow_actions.jsonl"
    sqlite_path = out_path / "shadow_actions.db"
    decisions_path = out_path / "shadow_decisions.jsonl"

    logger = ActionLogger(jsonl_path=jsonl_path, sqlite_path=sqlite_path, cycle_id="shadow-0")
    verifier = ActionVerifier()
    organizer = ListOrganizer(mode=mode, send_interval_seconds=send_interval_s)  # type: ignore[arg-type]

    own_browser_cm = None
    live_port = port
    if live_port is not None:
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

            # Check Tailscale exit node & v1 health before every cycle when v1_data_dir is provided
            ts_info = check_tailscale_exit_node() if v1_data_dir else {"mode": "offline", "is_direct": False}
            v1_health = check_v1_health(v1_data_dir=v1_data_dir) if v1_data_dir else {}

            # Decide Plan A vs Plan B for this cycle
            use_plan_a = (live_port is not None) or (not plan_b_zero_browser and snapshot_json is None)
            if plan_b_zero_browser and auto_upgrade_plan_a:
                if ts_info.get("is_direct") and int(v1_health.get("clean_consecutive_start_alls", 0)) >= 2:
                    use_plan_a = True

            active_plan_label = "PlanA_browser" if use_plan_a else "PlanB_ro_cache"

            if use_plan_a and live_port is None:
                os.environ["TRAVIAN_HEADLESS"] = "1"
                from travian.browser import browser_page

                try:
                    own_browser_cm = browser_page()
                    page = own_browser_cm.__enter__()
                    _login_with_retry(page, timeout_ms=30_000, retries=1)
                    live_port = GamePort(page=page, shadow_mode=True, action_logger=logger)
                except Exception as exc:
                    logger.log(
                        phase="outcome", role="ShadowRunner", action="plan_a_login", result="failed",
                        reason="fallback_to_plan_b", error=str(exc),
                    )
                    if own_browser_cm is not None:
                        own_browser_cm.__exit__(None, None, None)
                        own_browser_cm = None
                    use_plan_a = False
                    active_plan_label = "PlanB_ro_cache"

            ownership_notices: list[dict[str, Any]] = []
            if use_plan_a and live_port is not None:
                slots = live_port.fetch_live_farm_lists(refresh=True)
                villages = live_port.fetch_live_villages()
                ownership_notices = live_port.read_ownership_changes()
                if v1_data_dir:
                    targets, oasis_meta, raid_stats = load_readonly_v1_intel(v1_data_dir)
                else:
                    targets, oasis_meta, raid_stats = {}, {}, {}
            else:
                assert snapshot_json is not None, "Plan B requires --snapshot-json base snapshot"
                logger.log(
                    phase="intent", role="ShadowRunner", action="read_ro_state", result="pending",
                    intent="load_ro_snapshot_and_v1_sqlite",
                    params_after={"snapshot": str(snapshot_json), "v1_data_dir": str(v1_data_dir or "")},
                )
                _v0, _s0, targets, oasis_meta, raid_stats = load_snapshot_file(snapshot_json)
                villages, slots, structure_meta = load_freshest_farm_list_structure(snapshot_json=snapshot_json)
                writes_applied = 0
                if v1_data_dir:
                    targets_ro, oasis_ro, rs_ro = load_readonly_v1_intel(v1_data_dir)
                    if targets_ro:
                        targets = targets_ro
                    if oasis_ro:
                        oasis_meta = oasis_ro
                    if rs_ro:
                        raid_stats = rs_ro
                    structure_meta["clearing_evidence"] = load_clearing_evidence_ro(
                        v1_data_dir=v1_data_dir, oasis_meta=oasis_meta
                    )
                    villages, slots, writes_applied = overlay_live_troop_ledger(
                        v1_data_dir=v1_data_dir, villages=villages, slots=slots
                    )
                logger.log(
                    phase="outcome", role="ShadowRunner", action="read_ro_state", result="ok",
                    intent="load_ro_snapshot_and_v1_sqlite",
                    readback={
                        "villages": len(villages),
                        "slots": len(slots),
                        "targets": len(targets),
                        "oases": len(oasis_meta),
                        "raid_stats": len(raid_stats),
                        "ledger_writes_overlaid": writes_applied,
                        **structure_meta,
                    },
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )

            budget_meta: dict[str, Any] = {}
            if v1_data_dir:
                budget_meta = load_v1_budget_data_ro(
                    v1_data_dir=v1_data_dir, villages=villages, slots=slots
                )
                logger.log(
                    phase="outcome", role="ShadowRunner", action="read_ro_budget", result="ok",
                    intent="load_speed_and_clearing_reserves",
                    readback={"send_interval_seconds": organizer.send_interval_seconds, "villages": budget_meta},
                )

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
            if rep.plan:
                violations, contradictions, invariant_counts = check_plan_invariants(
                    rep.plan,
                    villages=villages,
                    slots=slots,
                    targets=targets,
                    raid_stats=raid_stats,
                    oasis_meta=oasis_meta,
                )
            else:
                violations, contradictions, invariant_counts = [], [], {}
            structure_meta_cycle = locals().get("structure_meta", {}) if not use_plan_a else {"structure_source": "plan_a_browser"}

            live_active_by_vid: dict[int, int] = {}
            live_lists_by_vid: dict[int, set[str]] = {}
            for s in slots:
                live_lists_by_vid.setdefault(s.village_id, set()).add(s.list_name)
                if s.active:
                    live_active_by_vid[s.village_id] = live_active_by_vid.get(s.village_id, 0) + 1

            layout_cmp: dict[str, Any] = {}
            if rep.plan:
                for vid, vp in rep.plan.villages.items():
                    layout_cmp[str(vid)] = {
                        "name": vp.village_name,
                        "live_lists": len(live_lists_by_vid.get(vid, set())),
                        "live_active_rows": live_active_by_vid.get(vid, 0),
                        "v2_lists": len(vp.lists),
                        "v2_open_rows": sum(len(pl.rows) for pl in vp.lists if pl.active),
                        "v2_closed_rows": sum(len(pl.rows) for pl in vp.lists if not pl.active),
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
                result="ok" if (not violations and not contradictions) else "failed",
                intent="shadow_organize_all_villages",
                reason=f"{active_plan_label}|mode={mode}",
                params_after={
                    "villages_planned": rep.villages_planned,
                    "total_diffs": rep.total_diffs,
                    "est_total_res_hr": round(rep.plan.total_res_hr) if rep.plan else 0,
                    "violations": len(violations),
                    "contradictions": len(contradictions),
                    "verifier_drifts": len(drifts),
                },
                duration_ms=total_cycle_s * 1000.0,
                error="; ".join(violations + contradictions),
            )

            action_summary = summarize_action_log(logger.records, cycle_id=cid)
            entry = {
                "ts_taipei": format_taipei_ts(),
                "cycle_id": cid,
                "plan_runner": active_plan_label,
                "mode": mode,
                "tailscale_exit_mode": ts_info.get("mode"),
                "v1_health": v1_health,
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
                "ownership_notices": len(ownership_notices),
                "verifier_drifts": len(drifts),
                "violations": violations,
                "contradictions": contradictions,
                "invariant_counts": invariant_counts,
                "planned_oasis_normalizations": (
                    [n.to_dict() for n in rep.plan.oasis_normalizations] if rep.plan else []
                ),
                "disabled_oasis_report": rep.plan.disabled_oasis_report if rep.plan else {},
                "excluded_settler_rows": rep.plan.excluded_settler_rows if rep.plan else [],
                "planned_clearing_waves": (
                    [w.to_dict() for vp in rep.plan.villages.values() for w in vp.planned_clearing]
                    if rep.plan else []
                ),
                "freshness": structure_meta_cycle,
                "target_decisions": _target_decisions(rep.plan, slots) if rep.plan else {},
                "layout_comparison": layout_cmp,
                "actions_by_type": action_summary["totals_by_action"],
                "failures": action_summary["failures"],
            }
            cycle_summaries.append(entry)
            with decisions_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            print(
                f"[{entry['ts_taipei']}] {cid} ({active_plan_label}, exit={ts_info.get('mode')}) "
                f"| cycle={entry['total_cycle_s']}s | villages={entry['villages_planned']} "
                f"| est={entry['est_total_res_hr']:,d} res/hr | diffs={entry['total_diffs']} "
                f"| violations={len(violations)} | contradictions={len(contradictions)} | failures={len(entry['failures'])}",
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
    ap.add_argument("--send-interval-s", type=float, default=None,
                    help="Send interval used for steady-state troop budget (default 613 s or TRAVIAN_V2_SEND_INTERVAL_SECONDS)")
    ap.add_argument("--mode", choices=("same_unit", "unit_aware", "baseline"), default="same_unit")
    ap.add_argument("--v1-data-dir", default=None, help="v1 data dir to read SQLite caches in strict mode=ro")
    ap.add_argument("--snapshot-json", default=None, help="Base snapshot JSON for Plan B zero-browser shadow")
    ap.add_argument("--plan-b", action="store_true", help="Zero-browser read-only Plan B mode")
    ap.add_argument("--auto-upgrade-plan-a", action="store_true", help="Auto-switch to Plan A when exit node is direct & v1 has 2 clean Start alls")
    args = ap.parse_args(argv)
    result = run_shadow_cycles(
        cycles=args.cycles,
        interval_s=args.interval_s,
        out_dir=args.out_dir,
        mode=args.mode,
        v1_data_dir=args.v1_data_dir,
        snapshot_json=args.snapshot_json,
        plan_b_zero_browser=args.plan_b,
        auto_upgrade_plan_a=args.auto_upgrade_plan_a,
        send_interval_s=args.send_interval_s,
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
