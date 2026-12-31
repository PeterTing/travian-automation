"""Read-only loading of v1 persisted speed parameters and clearing-wave reserves."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from travian.v2.models import SlotRecord, VillageState

# Same freshness limits as v1 travian/modules/farm_rules.py.
ARTIFACT_MAX_AGE_SECONDS = 3 * 3600
TOURNAMENT_MAX_AGE_SECONDS = 6 * 3600
KNOWN_SPEED_FACTORS = (0.5, 1 / 1.5, 1.0, 1.5, 2.0)
SPEED_SNAP = 0.08
HISTORY_SECONDS = 48 * 3600


def _troops(v: Any) -> dict[str, int]:
    if isinstance(v, str):
        v = json.loads(v or "{}")
    if not isinstance(v, dict):
        return {}
    return {str(u): int(n) for u, n in v.items() if int(n or 0) > 0}


def _xy(row_key: Any) -> str:
    p = str(row_key or "").split(":")
    return f"{p[1]}|{p[2]}" if len(p) >= 3 else ""


def _snap(measured: float) -> float | None:
    if not math.isfinite(measured) or measured <= 0:
        return None
    best = min(KNOWN_SPEED_FACTORS, key=lambda k: abs(measured / k - 1))
    if abs(measured / best - 1) <= SPEED_SNAP:
        return best
    return measured if measured < 1 else None


# Recent window used to estimate how many clearing waves a village sends per cycle.
CLEAR_RATE_WINDOW_SECONDS = 4 * 3600


def _time(value: Any) -> float:
    try:
        result = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def _budget_interval() -> float:
    from travian.v2.rules import configured_send_interval
    return configured_send_interval()


def _covering_wave(
    waves: list[tuple[float, float, dict[str, int]]], now: float, queued_at: float
) -> tuple[float, float, dict[str, int]] | None:
    for sent, ret, troops in sorted(waves, key=lambda w: w[0], reverse=True):
        if queued_at > 0 and sent >= queued_at:
            return sent, ret, troops
        if not ret or now < sent + (ret - sent) / 2.0:
            return sent, ret, troops
    return None


def apply_v1_budget_data(
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    *,
    rules: dict[str, Any] | None,
    clear_dispatches: list[dict[str, Any]] | None,
    list_villages: dict[str, int] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Fill per-village speed and clearing reserves. Unknown data is flagged, never silently assumed."""
    now = time.time() if now is None else float(now)
    rules = rules or {}
    speed = rules.get("speed") or {}
    owners: dict[str, int] = dict(list_villages or {})
    slot_by: dict[tuple[int, str], SlotRecord] = {}
    for s in slots:
        owners[str(s.list_id)] = int(s.village_id)
        slot_by[(int(s.village_id), s.xy)] = s

    for vid, v in villages.items():
        v.budget_uncertainties = []
        info = speed.get(str(vid)) or {}

        v.tournament_level = None
        try:
            if info.get("ts") is None:
                raise KeyError("missing")
            level = int(info["ts"])
            if not 0 <= level <= 20:
                raise ValueError("out of range")
            age = now - float(info.get("ts_at") or 0)
            if age > TOURNAMENT_MAX_AGE_SECONDS:
                v.budget_uncertainties.append(
                    f"uncertain: tournament square stale (last level {level}, age {age / 3600:.1f}h); using level 0"
                )
            else:
                v.tournament_level = level
        except (KeyError, TypeError, ValueError):
            v.budget_uncertainties.append("uncertain: tournament square unavailable; using level 0")

        v.artifact_factor = 1.0
        factor = None
        try:
            if info.get("factor") is not None:
                factor = _snap(float(info["factor"]))
        except (TypeError, ValueError):
            factor = None
        fage = now - float(info.get("factor_at") or 0)
        if factor is None:
            v.budget_uncertainties.append("uncertain: artifact speed unavailable; using 1.0")
        elif fage > ARTIFACT_MAX_AGE_SECONDS:
            if factor < 1.0:
                v.artifact_factor = factor
            v.budget_uncertainties.append(
                f"uncertain: artifact speed stale (last {factor:.2f}, age {fage / 3600:.1f}h); using {v.artifact_factor:.2f}"
            )
        else:
            v.artifact_factor = factor

        v.clearing_inflight = {}
        v.clearing_planned = {}
        v.clearing_planned_limit = None
        v.clearing_covered = {}

    inflight: dict[int, Counter] = defaultdict(Counter)
    history: dict[int, list[tuple[float, str, dict[str, int]]]] = defaultdict(list)
    seen_in_flight: set[tuple[int, str]] = set()
    active_waves: dict[tuple[int, str], list[tuple[float, float, dict[str, int]]]] = defaultdict(list)

    records: list[dict[str, Any]] = list(clear_dispatches or [])
    ledger_keys: list[tuple[int, str, float]] = []
    for r in records:
        try:
            ledger_keys.append((int(r["village_id"]), str(r.get("row_key") or ""), float(r.get("sent_at") or 0)))
        except (KeyError, TypeError, ValueError):
            continue

    # v1 also persists clearing waves in bot_config; add only waves absent from the ledger.
    for w in (rules.get("clearing_waves") or {}).values():
        if not isinstance(w, dict):
            continue
        try:
            vid = int(w.get("village"))
            sent = float(w.get("sent_at") or 0)
        except (TypeError, ValueError):
            continue
        rk = str(w.get("row_key") or "")
        if any(a == vid and _xy(b) == _xy(rk) and abs(c - sent) <= 180 for a, b, c in ledger_keys):
            continue
        records.append({
            "village_id": vid, "row_key": rk, "troops_json": w.get("units") or {},
            "sent_at": sent, "return_at": w.get("return_at"),
        })

    for r in records:
        try:
            vid = int(r["village_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if vid not in villages:
            continue
        t = _troops(r.get("troops_json"))
        xy = _xy(r.get("row_key"))
        sent = float(r.get("sent_at") or 0)
        ret = float(r.get("return_at") or 0)
        history[vid].append((sent, xy, t))
        if ret > now or (not ret and now - sent <= HISTORY_SECONDS):
            active_waves[(vid, xy)].append((sent, ret, t))
            inflight[vid].update(t)
            seen_in_flight.add((vid, xy))
            if not ret:
                villages[vid].budget_uncertainties.append(
                    f"uncertain: clearing wave {xy} has no return time; reserved as in flight"
                )

    unknown_queue: list[str] = []
    queue_order: dict[tuple[int, str], tuple[int, float]] = {}
    queue = rules.get("clear_queue") or {}
    items = queue.items() if isinstance(queue, dict) else []
    for key, q in items:
        q = q if isinstance(q, dict) else {}
        lid = str(q.get("list_id") or str(key).split(":")[0])
        vid = owners.get(lid)
        xy = _xy(key)
        if vid is None:
            unknown_queue.append(str(key))
            continue
        if vid not in villages:
            continue
        v = villages[vid]
        t = _troops(q.get("units") or q.get("troops"))
        if not t:
            prev = sorted((h for h in history[vid] if h[1] == xy), key=lambda h: h[0])
            if prev:
                t = dict(prev[-1][2])
        if not t:
            prev_units = (rules.get("clear_unconfirmed") or {}).get(key) or {}
            t = _troops(prev_units.get("units")) if isinstance(prev_units, dict) else {}
            if t:
                v.budget_uncertainties.append(f"uncertain: planned clearing {xy} estimated from unconfirmed wave")
        if not t:
            recent = sorted(history[vid], key=lambda h: h[0])
            if recent:
                # 90th percentile of the village's recent clearing waves.
                idx = min(len(recent) - 1, max(0, math.ceil(0.9 * len(recent)) - 1))
                ordered = sorted(recent, key=lambda h: sum(h[2].values()))
                t = dict(ordered[idx][2])
            elif (vid, xy) in slot_by:
                t = dict(slot_by[(vid, xy)].troops)
            v.budget_uncertainties.append(f"uncertain: planned clearing {xy} has no known size; estimated {t}")
        # A queued row may still be recorded after its clearing wave was dispatched.
        # v1 also reuses a wave that has not landed yet instead of sending another one.
        covered = _covering_wave(active_waves.get((vid, xy), []), now, _time(q.get("queued_at")))
        if covered is not None:
            sent, ret, previous = covered
            dispatched_for_entry = _time(q.get("queued_at")) > 0 and sent >= _time(q.get("queued_at"))
            if dispatched_for_entry:
                t = {}
            else:
                t = {u: n - int(previous.get(u, 0)) for u, n in t.items()
                     if n > int(previous.get(u, 0))}
        if t:
            v.clearing_planned[xy] = t
            queue_order[(vid, xy)] = (
                0 if q.get("planned") is False else 1,
                _time(q.get("queued_at")) or now,
            )

    interval = _budget_interval()
    for vid, v in villages.items():
        v.clearing_inflight = dict(inflight.get(vid, {}))
        v.clearing_planned = dict(sorted(
            v.clearing_planned.items(),
            key=lambda item: queue_order.get((vid, item[0]), (1, now)),
        ))
        for (wave_vid, xy), waves in active_waves.items():
            if wave_vid == vid:
                covered = _covering_wave(waves, now, 0.0)
                if covered is not None:
                    v.clearing_covered[xy] = dict(covered[2])
        # The queue is a backlog processed over many cycles, not one simultaneous dispatch.
        # Reserve only the number of queued waves this village actually sends per cycle.
        sent_times = [h[0] for h in history[vid] if h[0] <= now]
        recent = [t0 for t0 in sent_times if t0 >= now - CLEAR_RATE_WINDOW_SECONDS]
        window = CLEAR_RATE_WINDOW_SECONDS
        if not recent:
            recent = [t0 for t0 in sent_times if t0 >= now - HISTORY_SECONDS]
            window = HISTORY_SECONDS
            if recent:
                window = max(CLEAR_RATE_WINDOW_SECONDS, now - min(recent))
        rate = len(recent) / (window / interval)
        v.clearing_planned_limit = max(1, int(math.ceil(rate)))
    if unknown_queue:
        for v in villages.values():
            v.budget_uncertainties.append(f"uncertain: {len(unknown_queue)} queued clearing waves have no known village")
    return {
        str(vid): {
            "artifact_factor": v.artifact_factor,
            "tournament_level": v.tournament_level,
            "clearing_inflight": dict(v.clearing_inflight),
            "clearing_planned_waves": len(v.clearing_planned),
            "clearing_planned_reserved_waves": len(v.reserved_planned_clearing()),
            "clearing_reserve": v.clearing_reserve(),
            "uncertainties": list(v.budget_uncertainties),
        }
        for vid, v in villages.items()
    }


def load_v1_budget_data_ro(
    *,
    v1_data_dir: str | Path,
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    now: float | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    base = Path(v1_data_dir)
    problems: list[str] = []
    rules: dict[str, Any] = {}
    try:
        cfg = json.loads((base.parent / "bot_config.json").read_text(encoding="utf-8"))
        rules = cfg["automations"]["farm_list"]["rules"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problems.append(f"uncertain: v1 bot_config unreadable ({type(exc).__name__})")

    clears: list[dict[str, Any]] = []
    list_villages: dict[str, int] = {}
    db = base / "troop_ledger.sqlite3"
    try:
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            clears = [dict(r) for r in conn.execute(
                "SELECT village_id,row_key,troops_json,sent_at,return_at FROM dispatches "
                "WHERE kind='clear' AND (sent_at>=? OR return_at>? OR return_at IS NULL) ORDER BY sent_at",
                (now - HISTORY_SECONDS, now),
            )]
            try:
                list_villages = {str(r["list_id"]): int(r["village_id"]) for r in conn.execute(
                    "SELECT list_id, village_id FROM farm_list_sources"
                )}
            except sqlite3.Error:
                pass
    except sqlite3.Error as exc:
        problems.append(f"uncertain: v1 troop ledger unreadable ({type(exc).__name__})")

    apply_v1_budget_data(
        villages, slots, rules=rules, clear_dispatches=clears, list_villages=list_villages, now=now
    )
    out: dict[str, Any] = {}
    for vid, v in villages.items():
        v.budget_uncertainties.extend(problems)
        out[str(vid)] = {
            "artifact_factor": v.artifact_factor,
            "tournament_level": v.tournament_level,
            "clearing_inflight": dict(v.clearing_inflight),
            "clearing_planned_waves": len(v.clearing_planned),
            "clearing_planned_reserved_waves": len(v.reserved_planned_clearing()),
            "clearing_reserve": v.clearing_reserve(),
            "uncertainties": list(v.budget_uncertainties),
        }
    return out
