"""Append-only structured ActionLogger (JSONL + SQLite v2_actions), ActionVerifier, and CLI summary.

Hard requirement (Peter 2026-12-31 12:22):
  - Every action (write intent + readback outcome, Start all with per-list sent/refused,
    scout dispatch with arrival ETA, demolition waves, plan decisions) is logged with
    Asia/Taipei timestamp, cycle_id, role, action, list/slot/(x,y), intent/reason,
    before->after params, result (ok/failed/mismatch/refused), readback evidence, duration, error.
  - Readback mismatch ALWAYS counts as failure ("mismatch"), NEVER success.
  - ActionVerifier compares logged "ok" outcomes against the next game-state read and flags
    any action that claimed success but did not hold.
"""
from __future__ import annotations

import json
from contextlib import closing
import sqlite3
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

TAIPEI_TZ = timezone(timedelta(hours=8))

ActionResult = Literal["pending", "ok", "failed", "mismatch", "refused"]
ActionPhase = Literal["intent", "outcome", "decision"]


def format_taipei_ts(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else float(epoch)
    return datetime.fromtimestamp(ts, tz=TAIPEI_TZ).isoformat(timespec="milliseconds")


@dataclass
class ActionRecord:
    ts_taipei: str
    ts_epoch: float
    phase: ActionPhase
    cycle_id: str
    role: str
    action: str
    list_name: str = ""
    slot_id: Any = None
    xy: str = ""
    intent: str = ""
    reason: str = ""
    params_before: dict[str, Any] = field(default_factory=dict)
    params_after: dict[str, Any] = field(default_factory=dict)
    result: ActionResult = "pending"
    readback: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    error: str = ""


class ActionLogger:
    """Append-only structured action logger supporting JSONL and/or SQLite v2_actions."""

    def __init__(
        self,
        *,
        jsonl_path: str | Path | None = None,
        sqlite_path: str | Path | None = None,
        cycle_id: str = "cycle-0",
    ) -> None:
        self.jsonl_path = Path(jsonl_path) if jsonl_path else None
        self.sqlite_path = Path(sqlite_path) if sqlite_path else None
        self.cycle_id = cycle_id
        self.records: list[ActionRecord] = []
        if self.jsonl_path:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        if self.sqlite_path:
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._init_sqlite()

    def _init_sqlite(self) -> None:
        assert self.sqlite_path is not None
        with closing(sqlite3.connect(self.sqlite_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_taipei TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    phase TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    list_name TEXT,
                    slot_id TEXT,
                    xy TEXT,
                    intent TEXT,
                    reason TEXT,
                    params_before TEXT,
                    params_after TEXT,
                    result TEXT NOT NULL,
                    readback TEXT,
                    duration_ms REAL,
                    error TEXT
                )
                """
            )
            conn.commit()

    def log(
        self,
        *,
        phase: ActionPhase,
        role: str,
        action: str,
        result: ActionResult,
        list_name: str = "",
        slot_id: Any = None,
        xy: str = "",
        intent: str = "",
        reason: str = "",
        params_before: dict[str, Any] | None = None,
        params_after: dict[str, Any] | None = None,
        readback: dict[str, Any] | None = None,
        duration_ms: float = 0.0,
        error: str = "",
        cycle_id: str | None = None,
        epoch: float | None = None,
    ) -> ActionRecord:
        now = time.time() if epoch is None else float(epoch)
        rec = ActionRecord(
            ts_taipei=format_taipei_ts(now),
            ts_epoch=now,
            phase=phase,
            cycle_id=cycle_id or self.cycle_id,
            role=role,
            action=action,
            list_name=list_name,
            slot_id=slot_id,
            xy=xy,
            intent=intent,
            reason=reason,
            params_before=dict(params_before or {}),
            params_after=dict(params_after or {}),
            result=result,
            readback=dict(readback or {}),
            duration_ms=round(float(duration_ms), 2),
            error=error,
        )
        self.records.append(rec)
        if self.jsonl_path:
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
        if self.sqlite_path:
            with closing(sqlite3.connect(self.sqlite_path)) as conn:
                conn.execute(
                    """
                    INSERT INTO v2_actions (
                        ts_taipei, ts_epoch, phase, cycle_id, role, action, list_name,
                        slot_id, xy, intent, reason, params_before, params_after,
                        result, readback, duration_ms, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.ts_taipei,
                        rec.ts_epoch,
                        rec.phase,
                        rec.cycle_id,
                        rec.role,
                        rec.action,
                        rec.list_name,
                        "" if rec.slot_id is None else str(rec.slot_id),
                        rec.xy,
                        rec.intent,
                        rec.reason,
                        json.dumps(rec.params_before, ensure_ascii=False),
                        json.dumps(rec.params_after, ensure_ascii=False),
                        rec.result,
                        json.dumps(rec.readback, ensure_ascii=False),
                        rec.duration_ms,
                        rec.error,
                    ),
                )
                conn.commit()
        return rec


@dataclass
class VerificationDrift:
    cycle_id: str
    role: str
    action: str
    list_name: str
    xy: str
    expected: dict[str, Any]
    observed: dict[str, Any]
    reason: str


class ActionVerifier:
    """Compares logged 'ok' write outcomes against the next read of game state."""

    def verify_against_next_read(
        self,
        records: list[ActionRecord],
        next_state_by_list_xy: dict[tuple[str, str], dict[str, Any]],
        *,
        only_losses_by_list: dict[str, bool] | None = None,
    ) -> list[VerificationDrift]:
        drifts: list[VerificationDrift] = []
        # Keep only the latest 'ok' outcome per (list_name, xy, action), and track moved-away slots
        latest: dict[tuple[str, str, str], ActionRecord] = {}
        moved_away: set[tuple[str, str]] = set()
        for r in records:
            if r.phase == "outcome" and r.result == "ok":
                latest[(r.list_name, r.xy, r.action)] = r
                if r.action == "atomic_move_slot":
                    src = str(r.params_before.get("src_list") or "")
                    if src and r.xy:
                        moved_away.add((src, r.xy))

        for (_ln, _xy, action), r in latest.items():
            if action != "atomic_move_slot" and (r.list_name, r.xy) in moved_away:
                continue
            if action == "set_only_losses" and only_losses_by_list is not None:
                want = bool(r.params_after.get("only_losses"))
                got = only_losses_by_list.get(r.list_name)
                if got is not None and got != want:
                    drifts.append(
                        VerificationDrift(
                            r.cycle_id, r.role, action, r.list_name, r.xy,
                            {"only_losses": want}, {"only_losses": got}, "only_losses_did_not_hold"
                        )
                    )
                continue

            if action not in ("set_slot_active", "edit_slot_troops", "atomic_move_slot"):
                continue

            dst_list = str(r.params_after.get("dst_list") or r.list_name)
            cur = next_state_by_list_xy.get((dst_list, r.xy))
            if cur is None:
                drifts.append(
                    VerificationDrift(
                        r.cycle_id, r.role, action, dst_list, r.xy,
                        r.params_after, {}, "slot_missing_on_next_read"
                    )
                )
                continue

            if action == "set_slot_active":
                want_act = bool(r.params_after.get("active"))
                got_act = bool(cur.get("active"))
                if got_act != want_act:
                    drifts.append(
                        VerificationDrift(
                            r.cycle_id, r.role, action, dst_list, r.xy,
                            {"active": want_act}, {"active": got_act}, "active_state_did_not_hold"
                        )
                    )
            elif action == "edit_slot_troops":
                want_t = {u: int(n) for u, n in (r.params_after.get("troops") or {}).items() if int(n or 0) > 0}
                got_t = {u: int(n) for u, n in (cur.get("troops") or {}).items() if int(n or 0) > 0}
                if got_t != want_t:
                    drifts.append(
                        VerificationDrift(
                            r.cycle_id, r.role, action, dst_list, r.xy,
                            {"troops": want_t}, {"troops": got_t}, "troops_did_not_hold"
                        )
                    )
            elif action == "atomic_move_slot":
                if r.params_after.get("require_inactive", True) and bool(cur.get("active")):
                    drifts.append(
                        VerificationDrift(
                            r.cycle_id, r.role, action, dst_list, r.xy,
                            {"active": False}, {"active": True}, "moved_slot_became_active_on_next_read"
                        )
                    )
        return drifts


def load_jsonl_records(path: str | Path) -> list[ActionRecord]:
    out: list[ActionRecord] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        out.append(ActionRecord(**json.loads(line)))
    return out


def summarize_action_log(
    records: list[ActionRecord],
    *,
    cycle_id: str | None = None,
) -> dict[str, Any]:
    """Summarize outcomes per cycle and per action type (ok/failed/mismatch/refused)."""
    filtered = [r for r in records if (cycle_id is None or r.cycle_id == cycle_id)]
    by_cycle: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    totals_by_action: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    failures: list[dict[str, Any]] = []

    for r in filtered:
        if r.phase == "intent":
            continue
        by_cycle[r.cycle_id][r.action][r.result] += 1
        totals_by_action[r.action][r.result] += 1
        if r.result in ("failed", "mismatch", "refused"):
            failures.append(
                {
                    "ts_taipei": r.ts_taipei,
                    "cycle_id": r.cycle_id,
                    "role": r.role,
                    "action": r.action,
                    "list_name": r.list_name,
                    "xy": r.xy,
                    "result": r.result,
                    "error": r.error or r.reason,
                }
            )

    return {
        "total_records": len(filtered),
        "by_cycle": {c: {a: dict(cnts) for a, cnts in acts.items()} for c, acts in by_cycle.items()},
        "totals_by_action": {a: dict(cnts) for a, cnts in totals_by_action.items()},
        "failures": failures,
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("Usage: python -m travian.v2.action_log <actions.jsonl> [cycle_id]", file=sys.stderr)
        return 2
    recs = load_jsonl_records(args[0])
    cid = args[1] if len(args) > 1 else None
    summary = summarize_action_log(recs, cycle_id=cid)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
