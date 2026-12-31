#!/usr/bin/env python3
"""Canonical live in-game invariant verifier for Travian dead-farm automation.

Fetches the actual live in-game farm lists from the Travian server (using a temporary
copy of cookies.sqlite* from the newest Playwright Firefox profile, deleted in finally),
cross-checks against data/dead_farms.sqlite3, bot_config.json, and /tmp/travian-bot.log,
and evaluates all 12 hard business invariants.

Exits 0 iff all 12 hard invariants pass; exits 1 otherwise.
Never prints cookies, tokens, Telegram chat IDs, emails, or IPs.
"""

from __future__ import annotations
from pathlib import Path

import argparse
import glob
import gzip
import http.cookiejar
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

TW = timezone(timedelta(hours=8))

DEFAULT_SERVER = "https://rog.x1.asia.travian.com"
DEFAULT_DB = "/home/box/travian-automation/data/dead_farms.sqlite3"
DEFAULT_CONFIG = "/home/box/travian-automation/bot_config.json"
DEFAULT_LOG = "/tmp/travian-bot.log"
DEFAULT_PROFILE_GLOB = "/tmp/playwright_firefoxdev_profile-*"

OWN_ALLIANCE_ID = 19  # ASI
FRIENDLY_ALLIANCE_ID = 29  # KOALA
DISABLED_VILLAGE_IDS = {11607}  # 00-1C must stay disabled
ENABLED_RAIDER_VILLAGE_IDS = {18268, 18059, 17314, 18818, 16572, 18256}

HOLDING_LIST_NAMES = {
    "auto-dead-waiting",
    "觀察",
    "山洞大於倉庫",
    "next target",
    "auto-dead-pending",
    "auto-dead-failed",
    "wait-scout",
    "wait scout",
    "scout",
}

KNOWN_OASIS_LIST_IDS = {1931, 898, 483, 707, 1398, 1397, 2210, 763, 14, 1442, 1786}


def _fmt_ts(ts: float | int | None) -> str:
    if not ts:
        return "None"
    return datetime.fromtimestamp(float(ts), TW).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def _is_oasis_list(fl: dict[str, Any]) -> bool:
    if int(fl.get("id") or 0) in KNOWN_OASIS_LIST_IDS:
        return True
    name = str(fl.get("name") or "").strip().lower()
    return any(tok in name for tok in ("oasis", "wood-crop", "iron-brick", "brick-iron", "brick-icon", "綠洲"))


def _is_holding_list(fl: dict[str, Any]) -> bool:
    try:
        from travian.modules.farm_rules import is_holding_list_name
        return is_holding_list_name(fl.get("name"))
    except Exception:
        return str(fl.get("name") or "").strip().lower() in {n.lower() for n in HOLDING_LIST_NAMES}


def _is_disabled_village(vid: int | None) -> bool:
    return vid is not None and int(vid) in DISABLED_VILLAGE_IDS


def fetch_live_farm_lists(
    server: str = DEFAULT_SERVER,
    profile_glob: str = DEFAULT_PROFILE_GLOB,
    retries: int = 3,
) -> dict[str, Any]:
    """Fetch live tt=99 GraphQL bootstrap payload using a temporary copy of Firefox cookies."""
    profiles = sorted(glob.glob(profile_glob), key=os.path.getmtime, reverse=True)
    if not profiles:
        raise RuntimeError(f"No Firefox profile matched {profile_glob}")

    tmpdir = tempfile.mkdtemp(prefix="travian_inv_")
    try:
        cookie_files = glob.glob(os.path.join(profiles[0], "cookies.sqlite*"))
        if not cookie_files:
            raise RuntimeError("No cookies.sqlite found in newest Firefox profile")
        for p in cookie_files:
            shutil.copy2(p, tmpdir)

        cdb = sqlite3.connect(os.path.join(tmpdir, "cookies.sqlite"))
        rows = cdb.execute(
            "SELECT host, path, isSecure, expiry, name, value FROM moz_cookies WHERE host LIKE '%travian.com'"
        ).fetchall()
        cdb.close()

        cj = http.cookiejar.CookieJar()
        for host, path, is_secure, expiry, name, value in rows:
            cj.set_cookie(
                http.cookiejar.Cookie(
                    version=0,
                    name=name,
                    value=value,
                    port=None,
                    port_specified=False,
                    domain=host,
                    domain_specified=True,
                    domain_initial_dot=host.startswith("."),
                    path=path,
                    path_specified=True,
                    secure=bool(is_secure),
                    expires=expiry,
                    discard=False,
                    comment=None,
                    comment_url=None,
                    rest={},
                )
            )

        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        url = f"{server.rstrip('/')}/building?id=16&tt=99"
        last_err: Exception | None = None
        html = ""
        for attempt in range(1, max(1, retries) + 1):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"},
                )
                resp = opener.open(req, timeout=30)
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                html = raw.decode("utf-8", errors="replace")
                if '"farmLists"' in html:
                    break
                last_err = RuntimeError("tt=99 HTML missing farmLists payload (possible session redirect)")
            except Exception as exc:
                last_err = exc
                time.sleep(1.5 * attempt)
        else:
            raise RuntimeError(f"Failed to fetch live tt=99 after {retries} attempts: {last_err}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    sidx = html.find('{"bootstrapData"')
    if sidx < 0:
        raise RuntimeError("Could not locate bootstrapData JSON in tt=99 HTML")
    data, _ = json.JSONDecoder().raw_decode(html[sidx:])
    return data


def _parse_resources(res_json: str | None) -> tuple[int, int, int]:
    """Return (max_resource, cranny, lootable) from resources_json."""
    if not res_json:
        return 0, 0, 0
    try:
        r = json.loads(res_json)
    except Exception:
        return 0, 0, 0
    if not isinstance(r, dict):
        return 0, 0, 0
    mx = max(int(r.get("wood") or 0), int(r.get("clay") or 0), int(r.get("iron") or 0), int(r.get("crop") or 0))
    cr = int(r.get("cranny") or 0)
    if r.get("lootable") is not None:
        loot = max(0, int(r.get("lootable") or 0))
    else:
        loot = sum(max(0, int(r.get(k) or 0) - cr) for k in ("wood", "clay", "iron", "crop"))
    return mx, cr, loot


def refused_writes_since(log_path: str, since_ts: float) -> dict[str, Any]:
    """Count farm-list writes the gateway refused after since_ts.

    Lines without their own stamp take the last scheduler stamp above them. A refusal with
    role=- means a legitimate write lost the manager role, which is always a bug. Finder
    refusals are counted separately (the finder must hand those requests to the manager).
    """
    import re as _re
    from datetime import datetime as _dt
    stamp_re = _re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})\]")
    out: dict[str, Any] = {"no_role": {}, "finder": {}, "samples": []}
    current = 0.0
    try:
        fh = open(log_path, "r", errors="replace")
    except OSError as exc:
        return {"error": type(exc).__name__, "no_role": {}, "finder": {}, "samples": []}
    with fh:
        for line in fh:
            m = stamp_re.match(line)
            if m:
                try:
                    current = _dt.fromisoformat(m.group(1)).timestamp()
                except ValueError:
                    pass
                continue
            if "farm manager refused write" not in line or current < since_ts:
                continue
            am = _re.search(r"action=(\S+) role=(\S+)", line)
            if not am:
                continue
            action, role_name = am.group(1), am.group(2)
            bucket = out["no_role"] if role_name == "-" else out["finder"]
            bucket[action] = bucket.get(action, 0) + 1
            if role_name == "-" and len(out["samples"]) < 5:
                out["samples"].append(line.strip()[:200])
    return out


def verify_invariants(
    *,
    server: str = DEFAULT_SERVER,
    db_path: str = DEFAULT_DB,
    config_path: str = DEFAULT_CONFIG,
    log_path: str = DEFAULT_LOG,
    profile_glob: str = DEFAULT_PROFILE_GLOB,
    max_distance: float = 100.0,
) -> dict[str, Any]:
    now = time.time()
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)

    data = fetch_live_farm_lists(server=server, profile_glob=profile_glob)
    fls = data.get("ownPlayer", {}).get("farmLists") or []
    server_ts = (data.get("bootstrapData") or {}).get("timestamp") or now

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row

    latest_snap = db.execute("SELECT MAX(snapshot_date) FROM map_snapshots").fetchone()[0]
    vsnap: dict[int, dict[str, Any]] = {}
    vsnap_by_xy: dict[tuple[int, int], dict[str, Any]] = {}
    for r in db.execute("SELECT * FROM village_snapshots WHERE snapshot_date=?", (latest_snap,)):
        d = dict(r)
        vsnap[int(d["village_id"])] = d
        vsnap_by_xy[(int(d["x"]), int(d["y"]))] = d

    dft: dict[int, dict[str, Any]] = {}
    dft_by_xy: dict[tuple[int, int], dict[str, Any]] = {}
    for r in db.execute("SELECT * FROM dead_farm_targets"):
        d = dict(r)
        dft[int(d["village_id"])] = d
        dft_by_xy[(int(d["x"]), int(d["y"]))] = d

    locked_players = {
        int(r["player_id"]): dict(r)
        for r in db.execute("SELECT * FROM player_troop_lockouts WHERE cleared_at IS NULL")
    }
    disp_by_slot = {
        int(r["slot_id"]): dict(r)
        for r in db.execute("SELECT * FROM farm_row_disposition WHERE slot_id IS NOT NULL")
    }

    own_coords = [
        (int(vsnap[vid]["x"]), int(vsnap[vid]["y"]))
        for vid in ENABLED_RAIDER_VILLAGE_IDS
        if vid in vsnap
    ]

    def min_dist(x: int, y: int) -> float:
        if not own_coords:
            return 999.0
        best = 999.0
        for ox, oy in own_coords:
            dx = abs(x - ox)
            dy = abs(y - oy)
            dx = min(dx, 401 - dx)
            dy = min(dy, 401 - dy)
            best = min(best, math.hypot(dx, dy))
        return best

    results: dict[str, dict[str, Any]] = {}

    # 1. onlyLosses=True on every farm list
    v1 = [{"list_id": fl["id"], "name": fl["name"]} for fl in fls if not fl.get("onlyLosses")]
    results["1_only_losses"] = {"passed": len(v1) == 0, "count": len(v1), "violations": v1[:20]}

    # 2. ASI=0 rows anywhere; KOALA=0 active/pending catapult orders
    asi_rows = []
    for fl in fls:
        for s in fl.get("slots") or []:
            t = s["target"]
            vs = vsnap_by_xy.get((t["x"], t["y"])) or dft_by_xy.get((t["x"], t["y"]))
            if vs and vs.get("alliance_id") == OWN_ALLIANCE_ID:
                asi_rows.append({"list_id": fl["id"], "name": fl["name"], "xy": f"{t['x']}|{t['y']}", "active": s["isActive"]})
    koala_cats = [
        dict(r)
        for r in db.execute(
            """
            SELECT cm.id, cm.target_x, cm.target_y, cm.building_type, cm.status
            FROM catapult_missions cm
            LEFT JOIN dead_farm_targets d ON d.village_id = cm.target_village_id
            WHERE d.alliance_id = ? AND cm.status NOT IN ('cancelled', 'failed')
            """,
            (FRIENDLY_ALLIANCE_ID,),
        )
    ]
    results["2_asi_and_koala"] = {
        "passed": len(asi_rows) == 0 and len(koala_cats) == 0,
        "asi_count": len(asi_rows),
        "koala_catapult_count": len(koala_cats),
        "violations": {"asi": asi_rows[:10], "koala_catapults": koala_cats[:10]},
    }

    # 3. 00-1C (11607) stays disabled; 6 raiding villages active
    disabled_active = [
        {"list_id": fl["id"], "name": fl["name"], "xy": f"{s['target']['x']}|{s['target']['y']}"}
        for fl in fls
        if _is_disabled_village(fl.get("ownerVillage", {}).get("id"))
        for s in (fl.get("slots") or [])
        if s.get("isActive")
    ]
    enabled_vids_with_active = {
        int(fl["ownerVillage"]["id"])
        for fl in fls
        if not _is_holding_list(fl)
        and any(s.get("isActive") for s in (fl.get("slots") or []))
    }
    missing_raiders = sorted(ENABLED_RAIDER_VILLAGE_IDS - enabled_vids_with_active)
    results["3_village_enablement"] = {
        "passed": len(disabled_active) == 0 and len(missing_raiders) == 0,
        "disabled_village_active_slots": len(disabled_active),
        "missing_active_raiders": missing_raiders,
        "violations": disabled_active[:10],
    }

    # 4. Duplicate target rows across non-oasis lists (broken duplicates vs normal draining promotions)
    xy_rows: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for fl in fls:
        if _is_oasis_list(fl) or _is_disabled_village(fl.get("ownerVillage", {}).get("id")):
            continue
        for s in fl.get("slots") or []:
            t = s["target"]
            xy_rows[(int(t["x"]), int(t["y"]))].append(
                {
                    "list_id": fl["id"],
                    "name": fl["name"],
                    "village_id": fl["ownerVillage"]["id"],
                    "slot_id": s["id"],
                    "active": bool(s.get("isActive")),
                    "running": int(s.get("runningAttacks") or 0),
                }
            )
    broken_dups = []
    draining_dups = []
    for (x, y), rows in xy_rows.items():
        if len(rows) <= 1:
            continue
        active_rows = [r for r in rows if r["active"]]
        inactive_draining = [r for r in rows if (not r["active"]) and r["running"] > 0]
        if len(active_rows) == 1 and len(inactive_draining) == len(rows) - 1:
            draining_dups.append({"xy": f"{x}|{y}", "rows": rows})
        else:
            broken_dups.append({"xy": f"{x}|{y}", "rows": rows})
    results["4_duplicates"] = {
        "passed": len(broken_dups) == 0,
        "broken_count": len(broken_dups),
        "draining_promotion_count": len(draining_dups),
        "violations": broken_dups[:20],
    }

    # 5. Lingering disabled rows inside active non-oasis lists (no_run must be 0; draining reported separately)
    lingering_no_run = []
    lingering_draining = []
    for fl in fls:
        if _is_oasis_list(fl) or _is_holding_list(fl) or _is_disabled_village(fl.get("ownerVillage", {}).get("id")):
            continue
        for s in fl.get("slots") or []:
            if s.get("isActive"):
                continue
            t = s["target"]
            run = int(s.get("runningAttacks") or 0)
            entry = {
                "list_id": fl["id"],
                "name": fl["name"],
                "village_id": fl["ownerVillage"]["id"],
                "xy": f"{t['x']}|{t['y']}",
                "slot_id": s["id"],
                "running": run,
                "disp_reason": (disp_by_slot.get(int(s["id"])) or {}).get("reason"),
                "db_state": (dft_by_xy.get((int(t["x"]), int(t["y"]))) or {}).get("state"),
            }
            if run > 0:
                lingering_draining.append(entry)
            else:
                lingering_no_run.append(entry)
    results["5_lingering_disabled"] = {
        "passed": len(lingering_no_run) == 0,
        "no_run_count": len(lingering_no_run),
        "draining_count": len(lingering_draining),
        "violations": lingering_no_run[:20],
    }

    # 6. Eligible scouted targets (lootable>0, d<=100, inactive>=3 except Natars, pop>=10, non-ASI, not locked) missing from active lists
    active_non_oasis_xys = {
        (int(s["target"]["x"]), int(s["target"]["y"]))
        for fl in fls
        if not _is_oasis_list(fl) and not _is_holding_list(fl) and not _is_disabled_village(fl.get("ownerVillage", {}).get("id"))
        for s in (fl.get("slots") or [])
        if s.get("isActive")
    }
    missing_eligible = []
    for vid, d in dft.items():
        if vid not in vsnap:
            continue
        if d.get("alliance_id") == OWN_ALLIANCE_ID:
            continue
        if d.get("player_id") in locked_players:
            continue
        # Natars always count as dead farms (identify by player_id==1 or player_name,
        # never tribe_id==5 alone so conquered former-Natar villages like Solomon 88|78 are excluded).
        pname = str(d.get("player_name") or "").strip().lower()
        is_natars = (d.get("player_id") == 1) or pname in ("natars", "natar")
        if not is_natars:
            if (d.get("inactive_days") or 0) < 3:
                continue
            if (d.get("population") or 0) < 10:
                continue
        # Only count targets whose wall & residence/palace are already 0 (fortified targets belong to demolisher first).
        if (
            d.get("wall_level") is None or int(d.get("wall_level")) != 0
            or (d.get("residence_level") or 0) != 0
            or (d.get("palace_level") or 0) != 0
            or (d.get("command_center_level") or 0) != 0
        ):
            continue
        dist = min_dist(int(d["x"]), int(d["y"]))
        if dist > max_distance:
            continue
        if not d.get("last_scout_at") or d.get("has_defenders"):
            continue
        fr = str(d.get("fail_reason") or "")
        if any(tok in fr for tok in ("raid_red_sword", "raid_yellow_sword", "zero_haul_cranny", "player_troop_lockout")):
            continue
        mx, cr, loot = _parse_resources(d.get("resources_json"))
        if mx <= cr or loot <= 0:
            continue
        xy = (int(d["x"]), int(d["y"]))
        if xy not in active_non_oasis_xys:
            missing_eligible.append(
                {
                    "xy": f"{xy[0]}|{xy[1]}",
                    "dist": round(dist, 1),
                    "state": d.get("state"),
                    "fail_reason": fr or None,
                    "max_res": mx,
                    "cranny": cr,
                    "lootable": loot,
                }
            )
    results["6_missing_eligible"] = {
        "passed": len(missing_eligible) == 0,
        "count": len(missing_eligible),
        "violations": missing_eligible[:25],
    }

    # 7 & 8. Demolished-residence lootable stuck in waiting/觀察 + 觀察 & 山洞大於倉庫 hygiene
    stuck_demolished = []
    obs_hygiene_bad = []
    cranny_list_bad = []
    for fl in fls:
        fname = str(fl.get("name") or "").strip()
        if fname in ("auto-dead-waiting", "觀察"):
            for s in fl.get("slots") or []:
                t = s["target"]
                xy = (int(t["x"]), int(t["y"]))
                d = dft_by_xy.get(xy) or {}
                mx, cr, loot = _parse_resources(d.get("resources_json"))
                fr = str(d.get("fail_reason") or "")
                res_lv = d.get("residence_level")
                pal_lv = d.get("palace_level")
                demolished = (res_lv == 0 and (pal_lv is None or pal_lv == 0))
                if not demolished:
                    cat = db.execute(
                        "SELECT status, result_level FROM catapult_missions WHERE target_x=? AND target_y=? AND building_type IN ('residence','palace') ORDER BY id DESC LIMIT 1",
                        xy,
                    ).fetchone()
                    if cat and cat["status"] in ("destroyed", "completed") and cat["result_level"] == 0:
                        demolished = True
                # Only count as violation if within raiding scope & not zero-haul locked & not queued for scout
                if (
                    demolished
                    and mx > cr
                    and loot > 0
                    and not d.get("has_defenders")
                    and d.get("player_id") not in locked_players
                    and not fr.startswith("zero_haul_cranny")
                    and str(d.get("state") or "") not in ("scout_def_queued", "scout_res_queued")
                    and min_dist(xy[0], xy[1]) <= max_distance
                ):
                    stuck_demolished.append(
                        {
                            "list_id": fl["id"],
                            "list_name": fname,
                            "xy": f"{xy[0]}|{xy[1]}",
                            "dist": round(min_dist(xy[0], xy[1]), 1),
                            "state": d.get("state"),
                            "lootable": loot,
                        }
                    )
                if fname == "觀察":
                    # Must not hold cranny>=warehouse or missing intel not queued
                    if cr > 0 and mx > 0 and cr >= mx and str(d.get("state") or "") not in ("scout_def_queued", "scout_res_queued"):
                        obs_hygiene_bad.append({"xy": f"{xy[0]}|{xy[1]}", "reason": "cranny_ge_max_in_observation", "max": mx, "cranny": cr})
                    if res_lv is None and str(d.get("state") or "") not in ("scout_def_queued", "scout_res_queued"):
                        obs_hygiene_bad.append({"xy": f"{xy[0]}|{xy[1]}", "reason": "missing_defense_intel_not_queued", "state": d.get("state")})
        elif fname == "山洞大於倉庫":
            for s in fl.get("slots") or []:
                t = s["target"]
                xy = (int(t["x"]), int(t["y"]))
                d = dft_by_xy.get(xy) or {}
                mx, cr, loot = _parse_resources(d.get("resources_json"))
                if mx > cr and loot > 0:
                    cranny_list_bad.append({"xy": f"{xy[0]}|{xy[1]}", "max_res": mx, "cranny": cr, "lootable": loot})

    results["7_demolished_stuck_waiting"] = {
        "passed": len(stuck_demolished) == 0,
        "count": len(stuck_demolished),
        "violations": stuck_demolished[:20],
    }
    results["8_observation_cranny_hygiene"] = {
        "passed": len(obs_hygiene_bad) == 0 and len(cranny_list_bad) == 0,
        "observation_bad_count": len(obs_hygiene_bad),
        "cranny_list_lootable_count": len(cranny_list_bad),
        "violations": {"observation": obs_hygiene_bad[:10], "cranny_list": cranny_list_bad[:10]},
    }

    # Load latest home troops snapshot from troop_ledger.sqlite3 for invariants 9 & 19.
    home_by_vid: dict[int, dict[str, int]] = {}
    try:
        ledger_path = Path(db_path).resolve().parent / "troop_ledger.sqlite3"
        if ledger_path.exists():
            ldb = sqlite3.connect(f"file:{ledger_path}?mode=ro", uri=True, timeout=5)
            for row in ldb.execute("SELECT village_id, home_json FROM village_snapshots"):
                try:
                    home_by_vid[int(row[0])] = {
                        str(k): int(v or 0)
                        for k, v in (json.loads(row[1] or "{}") or {}).items()
                        if int(v or 0) > 0
                    }
                except Exception:
                    pass
            ldb.close()
    except Exception:
        pass

    # 9. Repeated full-bag active non-oasis rows (>=3 consecutive full green raids AND live last raid >=95% full, troops < 300)
    full_bag_stuck = []
    for fl in fls:
        if _is_oasis_list(fl) or _is_holding_list(fl) or _is_disabled_village(fl.get("ownerVillage", {}).get("id")):
            continue
        svid = int(fl["ownerVillage"]["id"])
        for s in fl.get("slots") or []:
            if not s.get("isActive"):
                continue
            t = s["target"]
            troops = {k: int(v) for k, v in (s.get("troop") or {}).items() if int(v or 0) > 0}
            tot_t = sum(troops.values())
            if tot_t >= 300:
                continue
            lr = s.get("lastRaid") or {}
            bmax = int(lr.get("bootyMax") or 0)
            rr = lr.get("raidedResources") or {}
            haul = sum(int(v or 0) for v in rr.values()) if isinstance(rr, dict) else 0
            if bmax <= 0 or haul < bmax * 0.95 or lr.get("icon") != 1:
                continue
            # Estimate current configured carry capacity using tribe carry table; skip if already upsized above last wave's bootyMax.
            _own_tribe = int((vsnap.get(svid) or {}).get("tribe_id") or 0)
            _CARRY = {
                1: {"t1": 50, "t2": 20, "t3": 50, "t5": 100, "t6": 70},
                2: {"t1": 60, "t2": 40, "t3": 50, "t5": 110, "t6": 80},
                3: {"t1": 35, "t2": 45, "t4": 75, "t5": 35, "t6": 65},
                6: {"t1": 15, "t2": 50, "t3": 45, "t5": 50, "t6": 70},
                7: {"t1": 50, "t2": 30, "t4": 75, "t5": 105, "t6": 80},
                8: {"t1": 50, "t2": 20, "t4": 30, "t5": 60, "t6": 75},
            }.get(_own_tribe, {})
            if _CARRY:
                cur_carry = sum(cnt * _CARRY.get(u, 0) for u, cnt in troops.items())
                if cur_carry > bmax * 1.15:
                    continue
            rh = db.execute(
                """
                SELECT haul_total, carry_capacity, sword_color
                FROM raid_history
                WHERE village_id=? AND source_village_id=?
                ORDER BY raided_at DESC LIMIT 6
                """,
                (int(t["id"]), svid),
            ).fetchall()
            consec = 0
            for r in rh:
                if r["sword_color"] == "green" and r["carry_capacity"] and r["haul_total"] >= r["carry_capacity"] * 0.95:
                    consec += 1
                else:
                    break
            home_here = home_by_vid.get(svid) or {}
            has_home_for_unit = (not home_by_vid) or any(int(home_here.get(u, 0)) > 0 for u in troops)
            if consec >= 3 and has_home_for_unit:
                full_bag_stuck.append(
                    {
                        "list_id": fl["id"],
                        "list_name": fl["name"],
                        "village_id": svid,
                        "xy": f"{t['x']}|{t['y']}",
                        "troops": troops,
                        "consec_full": consec,
                        "live_last": f"{haul}/{bmax}",
                    }
                )
    results["9_full_bag_stuck"] = {
        "passed": len(full_bag_stuck) == 0,
        "count": len(full_bag_stuck),
        "violations": full_bag_stuck[:25],
    }

    # 10. Active non-oasis rows with red/yellow sword or troop-locked player
    bad_sword = []
    locked_active = []
    for fl in fls:
        if _is_oasis_list(fl) or _is_holding_list(fl) or _is_disabled_village(fl.get("ownerVillage", {}).get("id")):
            continue
        for s in fl.get("slots") or []:
            if not s.get("isActive"):
                continue
            t = s["target"]
            icon = (s.get("lastRaid") or {}).get("icon")
            if icon in (2, 3):
                bad_sword.append({"list_id": fl["id"], "name": fl["name"], "xy": f"{t['x']}|{t['y']}", "icon": icon})
            vs = vsnap_by_xy.get((int(t["x"]), int(t["y"]))) or dft_by_xy.get((int(t["x"]), int(t["y"])))
            if vs and vs.get("player_id") in locked_players:
                locked_active.append(
                    {
                        "list_id": fl["id"],
                        "name": fl["name"],
                        "xy": f"{t['x']}|{t['y']}",
                        "player": vs.get("player_name"),
                    }
                )
    results["10_sword_and_locked"] = {
        "passed": len(bad_sword) == 0 and len(locked_active) == 0,
        "bad_sword_count": len(bad_sword),
        "locked_active_count": len(locked_active),
        "violations": {"sword": bad_sword[:10], "locked": locked_active[:10]},
    }

    # 11. Oasis cadence <= 11 min (including 0-active oasis lists with rows — blind spot fix!), non-oasis <= 25 min
    oasis_late = []
    non_oasis_late = []
    for fl in fls:
        if _is_disabled_village(fl.get("ownerVillage", {}).get("id")) or _is_holding_list(fl):
            continue
        slots_here = fl.get("slots") or []
        act = sum(1 for s in slots_here if s.get("isActive"))
        ls = fl.get("lastStartedTime")
        age_min = (now - float(ls)) / 60.0 if ls else 9999.0
        if _is_oasis_list(fl):
            if not slots_here:
                continue
            if act == 0:
                oasis_late.append({
                    "list_id": fl["id"], "name": fl["name"], "active": 0,
                    "total": len(slots_here), "age_min": round(age_min, 2),
                    "reason": "fully_closed_oasis",
                })
            elif age_min > 11.0:
                oasis_late.append({
                    "list_id": fl["id"], "name": fl["name"], "active": act,
                    "total": len(slots_here), "age_min": round(age_min, 2),
                })
        else:
            if act == 0:
                continue
            if age_min > 25.0:
                non_oasis_late.append({"list_id": fl["id"], "name": fl["name"], "active": act, "age_min": round(age_min, 2)})
    results["11_send_cadence"] = {
        "passed": len(oasis_late) == 0 and len(non_oasis_late) == 0,
        "oasis_late_count": len(oasis_late),
        "non_oasis_late_count": len(non_oasis_late),
        "violations": {"oasis": oasis_late[:10], "non_oasis": non_oasis_late[:10]},
    }

    # 12. Repeat scouting waste in last 24h
    rep_scouts = [
        dict(r)
        for r in db.execute(
            """
            SELECT sr.village_id, d.x, d.y, sr.scout_type, COUNT(*) as cnt
            FROM scout_reports sr
            LEFT JOIN dead_farm_targets d ON d.village_id = sr.village_id
            WHERE sr.created_at >= ?
            GROUP BY sr.village_id, sr.scout_type
            HAVING cnt > 1
            ORDER BY cnt DESC
            """,
            (now - 86400.0,),
        )
    ]
    results["12_repeat_scouting"] = {
        "passed": len(rep_scouts) == 0,
        "count": len(rep_scouts),
        "violations": rep_scouts[:15],
    }

    # 13. Start All success rate over the current process log.
    sa_ok = sa_skip = sa_fail = 0
    sa_reasons: dict[str, int] = {}
    try:
        log_text = Path(log_path).read_text(errors="replace") if log_path else ""
    except Exception:
        log_text = ""
    # Count only the latest bot process so an old failure streak does not hide a fix.
    marker = log_text.rfind("logged in")
    window = log_text[marker:] if marker >= 0 else log_text
    for line in window.splitlines():
        if "send start_all lists=" in line:
            sa_ok += 1
        elif "send start_all skipped" in line:
            sa_skip += 1
            why = line.split("skipped (", 1)[-1].split(")", 1)[0].split("=", 1)[0].split(":", 1)[0]
            sa_reasons[why] = sa_reasons.get(why, 0) + 1
        elif "send start_all failed" in line:
            sa_fail += 1
            why = line.split("failed (", 1)[-1].split(")", 1)[0].split(":", 1)[0]
            sa_reasons[why] = sa_reasons.get(why, 0) + 1
    sa_attempts = sa_ok + sa_skip + sa_fail
    sa_rate = (sa_ok / sa_attempts) if sa_attempts else 0.0
    results["13_start_all_success_rate"] = {
        "passed": sa_ok > 0 and sa_rate >= 0.5,
        "success": sa_ok,
        "skipped": sa_skip,
        "failed": sa_fail,
        "attempts": sa_attempts,
        "success_rate": round(sa_rate, 3),
        "reasons": sa_reasons,
        "violations": [] if (sa_ok > 0 and sa_rate >= 0.5) else [sa_reasons or {"no_start_all_attempt": sa_attempts}],
    }

    # 14. Active rows must not carry a unit with attack < 60 at a count of 1.
    low_attack_single = []
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from travian.modules import troop_gateway as _gw
        from travian.modules import troop_ledger as _ledger
        tribes = {}
        for fl in fls:
            vid = (fl.get("ownerVillage") or {}).get("id")
            if vid is None or vid in tribes:
                continue
            supply = _ledger.village_supply(int(vid))
            tribes[vid] = (supply or {}).get("tribe")
            if tribes[vid] is None and int(vid) in vsnap:
                tribes[vid] = vsnap[int(vid)].get("tribe_id")
        low_attack_single = [
            row for row in _gw.low_attack_single_violations(fls, tribes)
            if row.get("active") is not False
        ]
    except Exception as exc:
        low_attack_single = [{"error": type(exc).__name__}]
    results["14_low_attack_single_active"] = {
        "passed": len(low_attack_single) == 0,
        "count": len(low_attack_single),
        "violations": low_attack_single[:20],
    }

    # 15. Zero active oasis rows with red/yellow sword and no clearing wave in flight.
    oasis_red_no_clear = []
    rules_state = ((cfg.get("automations") or {}).get("farm_list") or {}).get("rules") or {}
    clearing_waves = rules_state.get("clearing_waves") or {}
    for fl in fls:
        if not _is_oasis_list(fl) or _is_disabled_village((fl.get("ownerVillage") or {}).get("id")):
            continue
        lid = str(fl.get("id"))
        for s in fl.get("slots") or []:
            if not s.get("isActive"):
                continue
            lr = s.get("lastRaid") or {}
            img = str(lr.get("image") or "")
            if not ("iReport2" in img or "iReport3" in img or "attack_lost" in img or "withlosses" in img.lower()):
                continue
            t = s.get("target") or {}
            key = f"{lid}:{t.get('x')}:{t.get('y')}"
            cw = clearing_waves.get(key)
            in_flight = isinstance(cw, dict) and float(cw.get("arrive_at") or cw.get("arrives_at") or 0) > now
            if not in_flight:
                oasis_red_no_clear.append({"list_id": lid, "xy": f"{t.get('x')}|{t.get('y')}", "image": img})
    results["15_oasis_red_no_clearing"] = {
        "passed": len(oasis_red_no_clear) == 0,
        "count": len(oasis_red_no_clear),
        "violations": oasis_red_no_clear[:20],
    }

    # 16. Zero active oasis rows unsent in the latest Start all round.
    oasis_lids = {str(fl.get("id")) for fl in fls if _is_oasis_list(fl) and not _is_disabled_village((fl.get("ownerVillage") or {}).get("id"))}
    latest_details = []
    for line in reversed(window.splitlines()):
        if "send start_all lists=" in line and latest_details:
            break
        if "send start_all detail" in line:
            latest_details.append(line)
    oasis_unsent = []
    try:
        from travian.modules.farm_manager import oasis_unsent_violations
        oasis_unsent = oasis_unsent_violations(list(reversed(latest_details)), oasis_lids)
    except Exception as exc:
        oasis_unsent = [f"error:{type(exc).__name__}"]
    results["16_oasis_unsent_in_start_all"] = {
        "passed": len(oasis_unsent) == 0,
        "count": len(oasis_unsent),
        "violations": oasis_unsent[:20],
    }

    # 17. No non-oasis raidable list mixes active and inactive rows.
    mixed_lists = []
    for fl in fls:
        if _is_oasis_list(fl) or _is_holding_list(fl) or _is_disabled_village((fl.get("ownerVillage") or {}).get("id")):
            continue
        slots_l = fl.get("slots") or []
        act = sum(1 for s in slots_l if s.get("isActive"))
        inact = len(slots_l) - act
        if act > 0 and inact > 0:
            mixed_lists.append({"list_id": fl.get("id"), "name": fl.get("name"), "active": act, "inactive": inact})
    results["17_mixed_non_oasis_lists"] = {
        "passed": len(mixed_lists) == 0,
        "count": len(mixed_lists),
        "violations": mixed_lists[:20],
    }

    # 18. Zero active rows in holding/pending lists.
    active_holding = []
    for fl in fls:
        if not _is_holding_list(fl) or _is_disabled_village((fl.get("ownerVillage") or {}).get("id")):
            continue
        act = sum(1 for s in (fl.get("slots") or []) if s.get("isActive"))
        if act > 0:
            active_holding.append({"list_id": fl.get("id"), "name": fl.get("name"), "active": act})
    results["18_active_holding_rows"] = {
        "passed": len(active_holding) == 0,
        "count": len(active_holding),
        "violations": active_holding[:20],
    }

    # 19. No clear_queue entry unattempted > 15 min OR stalled > 60 min after attempt,
    #     and latest oasis_clear browser run must not have errored.
    clear_queue_stalled = []
    vid_by_lid = {
        str(fl.get("id")): (fl.get("ownerVillage") or {}).get("id")
        for fl in fls
        if fl.get("id") is not None
    }
    slot_active_by_key = {}
    for fl in fls:
        fl_id = str(fl.get("id"))
        for sl in (fl.get("slots") or []):
            t = sl.get("target") or {}
            if t.get("x") is not None and t.get("y") is not None:
                slot_active_by_key[f"{fl_id}:{t['x']}:{t['y']}"] = bool(sl.get("isActive"))
    clear_q = rules_state.get("clear_queue") or {}
    for key, entry in clear_q.items():
        if not isinstance(entry, dict):
            continue
        lid = str(entry.get("list_id") or str(key).split(":", 1)[0])
        vid = vid_by_lid.get(lid)
        if vid is None or _is_disabled_village(vid):
            continue
        queued_at = float(entry.get("queued_at") or 0)
        attempted_at = float(entry.get("attempted_at") or 0)
        if queued_at <= 0:
            continue
        is_unattempted_stalled = attempted_at <= 0 and (now - queued_at) > 900.0
        is_attempted_stalled = (
            attempted_at > 0
            and not slot_active_by_key.get(str(key), False)
            and (now - max(queued_at, attempted_at)) > 3600.0
        )
        if not (is_unattempted_stalled or is_attempted_stalled):
            continue
        home_here = home_by_vid.get(int(vid)) or {}
        if home_by_vid and sum(home_here.values()) <= 0:
            continue
        clear_queue_stalled.append({
            "key": str(key),
            "list_id": lid,
            "village_id": int(vid),
            "age_min": round((now - queued_at) / 60.0, 1),
            "was_active": bool(entry.get("was_active")),
            "attempted": attempted_at > 0,
        })
    clear_job_error = None
    try:
        _bs_path = Path("data/browser_scheduler.sqlite3")
        if _bs_path.exists():
            _bs_con = sqlite3.connect(f"file:{_bs_path}?mode=ro", uri=True, timeout=5)
            try:
                _last_cl = _bs_con.execute(
                    "SELECT status, detail, finished_at FROM browser_runs WHERE group_name='oasis_clear' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if _last_cl and str(_last_cl[0] or "") != "finished":
                    clear_job_error = {"status": _last_cl[0], "detail": _last_cl[1], "finished_at": _last_cl[2]}
            finally:
                _bs_con.close()
    except Exception:
        pass
    clear_queue_stalled.sort(key=lambda v: (-v["age_min"], v["key"]))
    results["19_clear_queue_stalled"] = {
        "passed": len(clear_queue_stalled) == 0 and clear_job_error is None,
        "count": len(clear_queue_stalled),
        "clear_job_error": clear_job_error,
        "violations": clear_queue_stalled[:20],
    }

    # 20. No closed non-oasis raidable list should remain closed when spare home troops easily cover its 1-round demand.
    fitting_closed = []
    used_by_vid: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    closed_non_oasis = []
    for fl in fls:
        vid = (fl.get("ownerVillage") or {}).get("id")
        if vid is None or _is_disabled_village(vid) or _is_holding_list(fl):
            continue
        slots_l = fl.get("slots") or []
        if not slots_l:
            continue
        is_oa = _is_oasis_list(fl)
        dem: dict[str, int] = {}
        act = 0
        for s in slots_l:
            if s.get("isActive"):
                act += 1
            for u, n in (s.get("troop") or {}).items():
                nv = int(n or 0)
                if nv > 0:
                    dem[u] = dem.get(u, 0) + nv
                    if s.get("isActive"):
                        used_by_vid[int(vid)][u] += nv
        if (not is_oa) and act == 0 and dem:
            closed_non_oasis.append((int(vid), fl, dem))
    for vid, fl, dem in closed_non_oasis:
        home_here = home_by_vid.get(vid) or {}
        used_here = used_by_vid.get(vid) or {}
        spare = {u: max(0, int(home_here.get(u, 0)) - int(used_here.get(u, 0))) for u in dem}
        if home_here and all(spare.get(u, 0) >= n for u, n in dem.items()):
            fitting_closed.append({
                "list_id": fl.get("id"),
                "name": fl.get("name"),
                "village_id": vid,
                "round_demand": dem,
                "spare_home": spare,
            })
    results["20_fitting_closed_lists"] = {
        "passed": len(fitting_closed) == 0,
        "count": len(fitting_closed),
        "violations": fitting_closed[:20],
    }

    # 21. The write gateway must not refuse writes that lost their role (role=-) in the last hour.
    refused = refused_writes_since(log_path, now - 3600)
    results["21_refused_writes"] = {
        "passed": not refused.get("error") and not refused["no_role"],
        "no_role": refused["no_role"],
        "finder": refused["finder"],
        "error": refused.get("error"),
        "violations": refused["samples"],
    }

    # 22. One stale-intel requeue must not produce repeat defense scouts: a village scouted
    # for defense twice within 4 hours means a second scout left before the first reported.
    dup_scouts = []
    try:
        rows_ds = db.execute(
            "SELECT village_id, created_at FROM scout_reports WHERE server = ? AND scout_type = 'defense' "
            "AND created_at > ? ORDER BY village_id, created_at",
            (str(server).rstrip("/"), now - 6 * 3600),
        ).fetchall()
        prev: dict[int, float] = {}
        for r in rows_ds:
            vid_ds, at_ds = int(r[0]), float(r[1])
            if vid_ds in prev and at_ds - prev[vid_ds] < 4 * 3600:
                dup_scouts.append({"village_id": vid_ds, "gap_min": round((at_ds - prev[vid_ds]) / 60.0, 1)})
            prev[vid_ds] = at_ds
    except Exception as exc:
        dup_scouts = [{"error": type(exc).__name__}]
    results["22_duplicate_defense_scouts"] = {
        "passed": len(dup_scouts) == 0,
        "count": len(dup_scouts),
        "violations": dup_scouts[:20],
    }

    db.close()

    passed_count = sum(1 for v in results.values() if v["passed"])
    return {
        "checked_at": _fmt_ts(now),
        "server_time": _fmt_ts(server_ts),
        "snapshot_date": latest_snap,
        "farm_lists_count": len(fls),
        "total_slots": sum(len(fl.get("slots") or []) for fl in fls),
        "all_passed": passed_count == len(results),
        "passed_count": passed_count,
        "total_invariants": len(results),
        "invariants": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify all 12 live Travian dead-farm invariants.")
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--log", default=DEFAULT_LOG)
    parser.add_argument("--profile-glob", default=DEFAULT_PROFILE_GLOB)
    parser.add_argument("--max-distance", type=float, default=100.0)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    report = verify_invariants(
        server=args.server,
        db_path=args.db,
        config_path=args.config,
        log_path=args.log,
        profile_glob=args.profile_glob,
        max_distance=args.max_distance,
    )

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["all_passed"] else "FAIL"
        print(
            f"[{status}] Live Invariant Verification ({report['passed_count']}/{report['total_invariants']} passed) "
            f"@ {report['checked_at']} | lists={report['farm_lists_count']} slots={report['total_slots']}"
        )
        for name, item in report["invariants"].items():
            mark = "PASS" if item["passed"] else "FAIL"
            extra = {k: v for k, v in item.items() if k not in ("passed", "violations")}
            print(f"  [{mark}] {name}: {extra}")
            if not item["passed"] and item.get("violations"):
                v = item["violations"]
                sample = v[:5] if isinstance(v, list) else {k: val[:5] for k, val in v.items() if val}
                print(f"         sample={sample}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
