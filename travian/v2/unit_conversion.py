"""Controlled single-row unit conversion test and rollback.

Preview is the default. Game writes require --execute and always use WriteGateway.
This tool never presses Start all; verification observes the normal Sender schedule.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from travian.v2.models import SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES, RAID_UNIT_KEYS, attack_floor, classify_slot_is_oasis,
    clean_troops, is_asi, is_holding_list_name, unit_stat,
)
from travian.v2.write_gateway import WriteGateway


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def save_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".unit-conversion-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_target(data_dir: Path, xy: str, server: str) -> TargetRecord:
    from travian.modules.dead_farm_map import normalize_server

    server = normalize_server(server)
    x, y = map(int, xy.split("|"))
    path = data_dir / "dead_farms.sqlite3"
    if not path.exists():
        raise ValueError("dead_farms.sqlite3 missing; cannot verify target")
    with closing(_ro(path)) as c:
        t = c.execute(
            "SELECT * FROM dead_farm_targets WHERE server=? AND x=? AND y=?", (server, x, y)
        ).fetchone()
        if t is None:
            raise ValueError(f"Unknown target {xy}; refusing conversion")
        latest = c.execute(
            "SELECT snapshot_date FROM map_snapshots WHERE server=? ORDER BY snapshot_date DESC LIMIT 1",
            (server,),
        ).fetchone()
        if latest is None:
            raise ValueError("No map snapshot; cannot verify target ownership")
        m = c.execute(
            "SELECT * FROM village_snapshots WHERE server=? AND snapshot_date=? AND x=? AND y=?",
            (server, latest["snapshot_date"], x, y),
        ).fetchone()
    if m is None:
        raise ValueError(f"Target {xy} is absent from the latest map")
    natars = int(m["tribe_id"] or 0) == 5 or int(m["player_id"] or 0) == 1 or str(m["player_name"]).lower() == "natars"
    target = TargetRecord(
        xy=xy, x=x, y=y, village_id=int(m["village_id"]), player_id=int(m["player_id"] or 0),
        is_natars=natars, alliance_id=m["alliance_id"], alliance_name=str(m["alliance_name"] or ""),
    )
    if is_asi(target) or int(t["alliance_id"] or 0) == 19 or str(t["alliance_name"] or "").strip().upper() == "ASI":
        raise ValueError(f"ASI target {xy} is forbidden")
    if str(t["state"]) in ("excluded", "paused_unprofitable"):
        raise ValueError(f"Target {xy} is {t['state']}")
    if int(t["player_id"] or 0) != int(m["player_id"] or 0) and not natars:
        raise ValueError(f"Target {xy} changed owner; refusing conversion")
    return target


def find_row(slots: list[SlotRecord], village_id: int, xy: str, list_name: str | None = None) -> SlotRecord:
    matches = [
        s for s in slots
        if int(s.village_id) == int(village_id) and s.xy == xy
        and (list_name is None or s.list_name == list_name)
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one row for village={village_id} xy={xy}, found {len(matches)}")
    return matches[0]


def check_row(
    port: Any, village: VillageState, slot: SlotRecord, slots: list[SlotRecord],
    target: TargetRecord, troops: dict[str, int], oasis_meta: dict,
) -> None:
    if village.village_id in DISABLED_VILLAGES:
        raise ValueError("Disabled village")
    if is_asi(target):
        raise ValueError("ASI target is forbidden")
    if classify_slot_is_oasis(slot, oasis_meta):
        raise ValueError("Oasis troops are fixed")
    if is_holding_list_name(slot.list_name):
        raise ValueError("Cannot use a holding or observation list")
    if not slot.active:
        raise ValueError("Select an active row")
    if slot.icon in (2, 3):
        raise ValueError("Row has a red or yellow sword")
    peers = [s for s in slots if s.village_id == village.village_id and s.list_id == slot.list_id]
    if any(bool(s.active) != bool(slot.active) for s in peers):
        raise ValueError("List has mixed active/inactive rows")
    if any(classify_slot_is_oasis(s, oasis_meta) for s in peers):
        raise ValueError("Cannot mix oasis and dead-farm rows")
    for entry in port.read_ownership_changes():
        if entry.get("x") is not None and entry.get("y") is not None:
            if f'{entry["x"]}|{entry["y"]}' == slot.xy and not target.is_natars:
                raise ValueError(f"Ownership-change notice includes {slot.xy}")
    with _scope(port, village.village_id):
        if port.read_only_losses(slot.list_name) is not True:
            raise ValueError("List must have onlyLosses enabled")

    if not troops:
        raise ValueError("Troops cannot be empty")
    for u, n in troops.items():
        if u not in RAID_UNIT_KEYS or unit_stat(village.tribe, u)[1] <= 0:
            raise ValueError(f"{u} is not a carrying raid unit for this tribe")
        if int(n) < attack_floor(village.tribe, u):
            raise ValueError(f"{u} requires at least {attack_floor(village.tribe, u)} troops")
        others = sum(
            int(clean_troops(s.troops).get(u, 0))
            for s in slots
            if s.village_id == village.village_id and s.active
            and not (s.list_id == slot.list_id and s.xy == slot.xy)
        )
        reserve = int(village.clearing_reserve().get(u, 0))
        available = min(
            max(0, int(village.home_troops.get(u, 0) or 0)),
            int(village.total_troops.get(u, 0) or 0),
        ) - others - reserve
        if int(n) > available:
            raise ValueError(f"Insufficient available {u}: requested={n}, available after other rows={available}")


def _scope(port: Any, village_id: int):
    from contextlib import contextmanager

    @contextmanager
    def scope():
        has = hasattr(port, "_active_village_id")
        prev = getattr(port, "_active_village_id", None)
        if has:
            port._active_village_id = int(village_id)
        try:
            yield
        finally:
            if has:
                port._active_village_id = prev
    return scope()


def convert(
    port: Any, gateway: WriteGateway, *,
    village_id: int, list_name: str, xy: str, unit: str, count: int,
    target: TargetRecord, oasis_meta: dict, record_path: Path,
    execute: bool = False, slots: list[SlotRecord] | None = None,
    villages: dict[int, VillageState] | None = None,
) -> dict[str, Any]:
    slots = port.fetch_live_farm_lists(refresh=True) if slots is None else slots
    villages = port.fetch_live_villages() if villages is None else villages
    village = villages.get(village_id)
    if village is None:
        raise ValueError(f"Unknown village {village_id}")
    slot = find_row(slots, village_id, xy, list_name)
    original = clean_troops(slot.troops)
    if not original:
        raise ValueError("Selected row has no original troops")
    if unit in original:
        raise ValueError("New unit must differ from every original unit")
    desired = {unit: int(count)}
    check_row(port, village, slot, slots, target, desired, oasis_meta)
    record = {
        "kind": "single", "village_id": village_id, "list_name": list_name,
        "list_id": slot.list_id, "slot_id": slot.slot_id, "xy": xy,
        "original": original, "desired": desired, "target_village_id": target.village_id,
        "status": "preview",
    }
    if not execute:
        return record
    if record_path.exists():
        raise ValueError(f"Record already exists: {record_path}; use a new --record path")

    record.update({"status": "writing", "changed_at": time.time()})
    save_record(record_path, record)
    try:
        result = gateway.edit_slot_troops(
            "ListOrganizer", list_name=list_name, xy=xy, troops=desired,
            village=village, target=target, reason="single_row_unit_conversion_test",
        )
        after = find_row(port.fetch_live_farm_lists(refresh=True), village_id, xy, list_name)
        got = clean_troops(after.troops)
        ok = bool(result.ok and got == desired and all(got.get(u, 0) == 0 for u in original) and after.active)
        record.update({
            "status": "converted" if ok else "readback_failed",
            "readback": got, "list_id": after.list_id, "slot_id": after.slot_id,
            "changed_at": time.time(), "gateway_reason": result.reason,
        })
    except Exception as exc:
        record.update({"status": "write_failed", "error": str(exc)})
        save_record(record_path, record)
        raise
    save_record(record_path, record)
    return record


def dispatch_evidence(data_dir: Path, record: dict, slot: SlotRecord) -> dict[str, Any]:
    since = float(record["changed_at"])
    desired = clean_troops(record["desired"])
    starts: list[dict[str, Any]] = []
    log = data_dir / "v2_actions.jsonl"
    if log.exists():
        with log.open(encoding="utf-8") as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    float(ev.get("ts_epoch") or 0) > since
                    and ev.get("phase") == "outcome"
                    and ev.get("role") == "Sender"
                    and ev.get("action") == "press_start_all"
                    and ev.get("result") == "ok"
                ):
                    per = (ev.get("readback") or {}).get("per_list") or {}
                    info = per.get(str(slot.list_id)) or {}
                    arrivals = info.get("arrivals") or {}
                    at = arrivals.get(str(slot.slot_id)) if isinstance(arrivals, dict) else None
                    sent = at is not None and at is not False
                    if isinstance(at, dict):
                        sent = not (at.get("failed") or at.get("error"))
                    starts.append({"at": float(ev["ts_epoch"]), "row_sent": bool(sent)})

    troops_evidence: list[dict[str, Any]] = []
    ledger = data_dir / "troop_ledger.sqlite3"
    if ledger.exists():
        with closing(_ro(ledger)) as c:
            rows = c.execute(
                "SELECT row_key, troops_json, sent_at FROM dispatches "
                "WHERE village_id=? AND sent_at>? AND kind!='clear' ORDER BY sent_at",
                (record["village_id"], since),
            ).fetchall()
        for row in rows:
            parts = str(row["row_key"] or "").split(":")
            if len(parts) >= 3 and f"{parts[1]}|{parts[2]}" == record["xy"]:
                troops_evidence.append({
                    "source": "troop_ledger", "at": float(row["sent_at"]),
                    "troops": clean_troops(json.loads(row["troops_json"] or "{}")),
                })

    df = data_dir / "dead_farms.sqlite3"
    if df.exists():
        with closing(_ro(df)) as c:
            rows = c.execute(
                "SELECT sent_troops_json, raided_at FROM raid_history "
                "WHERE village_id=? AND source_village_id=? AND raided_at>? ORDER BY raided_at",
                (record.get("target_village_id"), record["village_id"], since),
            ).fetchall()
        for row in rows:
            troops_evidence.append({
                "source": "raid_history", "at": float(row["raided_at"]),
                "troops": clean_troops(json.loads(row["sent_troops_json"] or "{}")),
            })

    expected_evidence = [e for e in troops_evidence if e["troops"] == desired]
    wrong_evidence = [e for e in troops_evidence if set(e["troops"]) != set(desired)]
    sent_starts = [s for s in starts if s["row_sent"]]
    return {
        "start_all": starts,
        "troop_evidence": troops_evidence,
        "sent": bool(sent_starts),
        "sent_with_new_unit": bool(sent_starts and expected_evidence),
        "wrong_unit_sent": bool(wrong_evidence),
    }


def verify(port: Any, *, data_dir: Path, record_path: Path) -> dict[str, Any]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    slot = find_row(port.fetch_live_farm_lists(refresh=True), record["village_id"], record["xy"])
    got = clean_troops(slot.troops)
    desired = clean_troops(record["desired"])
    # The organizer may resize the row, but must retain only the converted unit.
    same_type = set(got) == set(desired) and all(got.get(u, 0) == 0 for u in record["original"])
    evidence = dispatch_evidence(data_dir, record, slot)
    ok = (
        record.get("status") in ("converted", "verified")
        and same_type and slot.active
        and evidence["sent_with_new_unit"] and not evidence["wrong_unit_sent"]
    )
    result = {
        "ok": bool(ok), "readback": got,
        "old_units_cleared": all(got.get(u, 0) == 0 for u in record["original"]),
        "new_unit_correct": same_type, "active": bool(slot.active),
        "evidence": evidence,
    }
    if ok:
        record["status"] = "verified"
        save_record(record_path, record)
    return result


def rollback_rows(
    port: Any, gateway: WriteGateway, *, record_path: Path,
    target_loader, oasis_meta: dict, execute: bool = False,
    villages: dict[int, VillageState] | None = None,
    slots: list[SlotRecord] | None = None,
) -> dict[str, Any]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    slots = port.fetch_live_farm_lists(refresh=True) if slots is None else slots
    villages = port.fetch_live_villages() if villages is None else villages
    rows = record["rows"] if record.get("kind") == "snapshot" else [record]
    results = []
    for item in rows:
        vid, xy = int(item["village_id"]), str(item["xy"])
        try:
            slot = find_row(slots, vid, xy)
            original = clean_troops(item["original"])
            current = clean_troops(slot.troops)
            if record.get("kind") == "snapshot":
                if set(current) == set(original):
                    continue
            village = villages.get(vid)
            if village is None:
                raise ValueError("Unknown village")
            target = target_loader(xy)
            if target.village_id != item.get("target_village_id"):
                raise ValueError("Target identity changed")
            check_row(port, village, slot, slots, target, original, oasis_meta)
            if not execute:
                results.append({"village_id": vid, "xy": xy, "status": "preview", "current": current, "restore": original})
                continue
            wr = gateway.edit_slot_troops(
                "ListOrganizer", list_name=slot.list_name, xy=xy, troops=original,
                village=village, target=target, reason="unit_conversion_rollback",
            )
            slots = port.fetch_live_farm_lists(refresh=True)
            after = find_row(slots, vid, xy)
            ok = bool(wr.ok and clean_troops(after.troops) == original and after.active == slot.active)
            results.append({
                "village_id": vid, "xy": xy, "status": "rolled_back" if ok else "failed",
                "readback": clean_troops(after.troops), "reason": wr.reason,
            })
        except Exception as exc:
            results.append({"village_id": vid, "xy": xy, "status": "failed", "error": str(exc)})
    ok = all(r["status"] != "failed" for r in results)
    if execute:
        record["rollback_results"] = results
        if ok:
            record["status"] = "rolled_back"
        save_record(record_path, record)
    return {"ok": ok, "rows": results}


def snapshot(
    slots: list[SlotRecord], *, record_path: Path, target_loader, oasis_meta: dict,
    single_record: Path | None = None,
) -> dict[str, Any]:
    if record_path.exists():
        raise ValueError(f"Record already exists: {record_path}")
    rows = []
    for s in slots:
        if s.village_id in DISABLED_VILLAGES or is_holding_list_name(s.list_name):
            continue
        if classify_slot_is_oasis(s, oasis_meta) or not clean_troops(s.troops):
            continue
        try:
            target = target_loader(s.xy)
        except ValueError:
            continue
        rows.append({
            "village_id": s.village_id, "xy": s.xy, "list_name": s.list_name,
            "original": clean_troops(s.troops), "target_village_id": target.village_id,
        })
    if single_record is not None and single_record.exists():
        single = json.loads(single_record.read_text(encoding="utf-8"))
        if single.get("status") != "rolled_back":
            for row in rows:
                if row["village_id"] == single["village_id"] and row["xy"] == single["xy"]:
                    row["original"] = dict(single["original"])
    data = {"kind": "snapshot", "created_at": time.time(), "rows": rows, "status": "saved"}
    save_record(record_path, data)
    return {"status": "saved", "record": str(record_path), "rows": len(rows)}


def ensure_service_stopped() -> None:
    try:
        p = subprocess.run(
            ["systemctl", "is-active", "travian-automation.service"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Cannot verify service state; refusing browser operation") from exc
    state = p.stdout.strip()
    if state not in ("inactive", "failed"):
        raise RuntimeError(
            f"travian-automation.service is {state or 'unknown'}; stop it before running this tool"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=["convert", "verify", "rollback", "snapshot"])
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--record", required=True)
    ap.add_argument("--village-id", type=int)
    ap.add_argument("--list-name")
    ap.add_argument("--xy")
    ap.add_argument("--unit", choices=RAID_UNIT_KEYS)
    ap.add_argument("--count", type=int)
    ap.add_argument("--single-record", help="Preserve pre-test troops when taking a full snapshot")
    ap.add_argument("--execute", action="store_true", help="Actually write through WriteGateway")
    args = ap.parse_args(argv)
    if args.command == "convert" and any(
        v is None for v in (args.village_id, args.list_name, args.xy, args.unit, args.count)
    ):
        ap.error("convert requires --village-id, --list-name, --xy, --unit and --count")

    ensure_service_stopped()
    from travian.browser import browser_page
    from travian.config import SERVER
    from travian.modules.login import login
    from travian.v2.action_log import ActionLogger
    from travian.v2.budget_loader import load_v1_budget_data_ro
    from travian.v2.game_port import GamePort
    from travian.v2.live_runner import _load_v1_intel_ro, _v2_log_paths

    data = Path(args.data_dir)
    record_path = Path(args.record)
    server = str(os.environ.get("TRAVIAN_SERVER") or SERVER)
    target_loader = lambda xy: load_target(data, xy, server)
    with browser_page() as page:
        login(page)
        jsonl, db = _v2_log_paths(data)
        logger = ActionLogger(jsonl_path=jsonl, sqlite_path=db, cycle_id="unit-conversion")
        port = GamePort(page=page, shadow_mode=not args.execute, action_logger=logger)
        port.dismiss_consent_dialog()
        gw = WriteGateway(page=port, action_logger=logger)
        _, oasis_meta, _ = _load_v1_intel_ro(data)
        if args.command == "verify":
            result = verify(port, data_dir=data, record_path=record_path)
            ok = result["ok"]
        else:
            slots = port.fetch_live_farm_lists(refresh=True)
            villages = port.fetch_live_villages()
            load_v1_budget_data_ro(v1_data_dir=data, villages=villages, slots=slots)
            if args.command == "convert":
                if str(os.environ.get("TRAVIAN_V2_MODE") or "same_unit") != "same_unit":
                    raise ValueError("Single-row conversion test requires TRAVIAN_V2_MODE=same_unit")
                result = convert(
                    port, gw, village_id=args.village_id, list_name=args.list_name,
                    xy=args.xy, unit=args.unit, count=args.count,
                    target=target_loader(args.xy), oasis_meta=oasis_meta,
                    record_path=record_path, execute=args.execute, slots=slots, villages=villages,
                )
                ok = result["status"] in ("preview", "converted")
            elif args.command == "rollback":
                result = rollback_rows(
                    port, gw, record_path=record_path, target_loader=target_loader,
                    oasis_meta=oasis_meta, execute=args.execute, villages=villages, slots=slots,
                )
                ok = result["ok"]
            else:
                result = snapshot(
                    slots, record_path=record_path, target_loader=target_loader, oasis_meta=oasis_meta,
                    single_record=Path(args.single_record) if args.single_record else None,
                )
                ok = True
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
