#!/usr/bin/env python3
"""Standalone low-frequency READ-ONLY oasis animal respawn sampler for ceasefire periods.

Strictly read-only:
  - NEVER starts travian-automation.service or any bot writer.
  - NEVER clicks Start all, dispatches troops, or edits farm lists.
  - Opens a headless read-only session once per 30-min round, queries /api/v1/map/tile-details
    sequentially for a stratified sample of 50 oases with polite pacing + automatic rate-limit
    backoff, writes to data/oasis_cache.sqlite3 table `oasis_animal_history`, and closes the
    browser while sleeping.

Usage:
  .venv/bin/python scripts/oasis_respawn_sampler.py --once --limit 50
  nohup .venv/bin/python scripts/oasis_respawn_sampler.py --interval 1800 --limit 50 >> /tmp/oasis_respawn_sampler.log 2>&1 &
  .venv/bin/python scripts/oasis_respawn_sampler.py --fit
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CST = timezone(timedelta(hours=8))
DEFAULT_DB = ROOT / "data" / "oasis_cache.sqlite3"
DEFAULT_PID = Path("/tmp/oasis_respawn_sampler.pid")

_STOP = False


def _now_cst() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S+08:00")


def _handle_signal(signum, _frame):
    global _STOP
    _STOP = True
    print(f"[{_now_cst()}] received signal {signum}, stopping cleanly...", flush=True)


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for ln in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def ensure_history_schema(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS oasis_animal_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                x INTEGER NOT NULL,
                y INTEGER NOT NULL,
                observed_at REAL NOT NULL,
                observed_at_cst TEXT NOT NULL,
                oasis_type TEXT,
                animals_json TEXT NOT NULL,
                total_animals INTEGER NOT NULL,
                source TEXT NOT NULL
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_oah_xy_time ON oasis_animal_history(x, y, observed_at)"
        )
        con.commit()
    finally:
        con.close()


def select_representative_oases(db_path: Path, limit: int = 50) -> list[tuple[int, int, str]]:
    """Select a stratified sample across all oasis types from oasis_cache."""
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute("SELECT x, y, data_json FROM oasis_cache ORDER BY x, y").fetchall()
    finally:
        con.close()

    by_type: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for x, y, raw in rows:
        try:
            d = json.loads(raw or "{}")
        except Exception:
            continue
        if d.get("status") != "ok":
            continue
        ot = str(d.get("oasis_type") or "unknown")
        by_type[ot].append((int(x), int(y), ot))

    if limit <= 0 or sum(len(v) for v in by_type.values()) <= limit:
        out: list[tuple[int, int, str]] = []
        for ot in sorted(by_type):
            out.extend(by_type[ot])
        return out

    selected: list[tuple[int, int, str]] = []
    types = sorted(by_type)
    idx = {t: 0 for t in types}
    while len(selected) < limit:
        progressed = False
        for t in types:
            if idx[t] < len(by_type[t]) and len(selected) < limit:
                selected.append(by_type[t][idx[t]])
                idx[t] += 1
                progressed = True
        if not progressed:
            break
    return selected


_SINGLE_TILE_JS = r"""async ([x, y]) => {
  const t0 = performance.now();
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 12000);
  try {
    const r = await fetch('/api/v1/map/tile-details', {
      method: 'POST', credentials: 'include', cache: 'no-store',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({x, y}), signal: ctl.signal
    });
    const elapsed = (performance.now() - t0) / 1000.0;
    if (!r.ok) return {status: r.status, html: '', elapsed};
    const d = await r.json();
    return {status: r.status, html: typeof d.html === 'string' ? d.html : '', elapsed};
  } catch (e) {
    return {status: 0, html: '', error: String(e), elapsed: (performance.now() - t0) / 1000.0};
  } finally {
    clearTimeout(timer);
  }
}"""


def run_one_round(db_path: Path, oases: list[tuple[int, int, str]], *, base_delay_s: float = 1.6) -> dict:
    os.environ.setdefault("TRAVIAN_HEADLESS", "1")
    from travian.browser import browser_page
    from travian.modules.login import login
    from travian.modules.oasis_cache import parse_tile

    ensure_history_schema(db_path)
    delay = max(1.0, float(base_delay_s))
    ok = 0
    errors = 0
    rate_limited = 0
    total_animals_sum = 0
    non_empty = 0

    with browser_page() as page:
        login(page)
        con = sqlite3.connect(str(db_path))
        try:
            for i, (x, y, expected_type) in enumerate(oases):
                if _STOP:
                    break
                res = page.evaluate(_SINGLE_TILE_JS, [int(x), int(y)])
                status = int(res.get("status") or 0)
                elapsed = float(res.get("elapsed") or 0.0)
                if status in (429, 503, 502) or status >= 500:
                    rate_limited += 1
                    delay = min(30.0, delay * 2.0)
                    print(f"[{_now_cst()}] backoff HTTP {status} at ({x}|{y}), delay -> {delay:.1f}s", flush=True)
                    time.sleep(delay)
                    continue
                if elapsed > 3.0:
                    delay = min(15.0, delay * 1.5)
                if status == 200 and res.get("html"):
                    parsed = parse_tile(res["html"], x, y)
                    if parsed.get("status") == "ok":
                        animals = {str(k): int(v) for k, v in (parsed.get("animals") or {}).items() if int(v or 0) > 0}
                        tot = sum(animals.values())
                        ot = str(parsed.get("oasis_type") or expected_type or "unknown")
                        ts = time.time()
                        con.execute(
                            """
                            INSERT INTO oasis_animal_history
                            (x, y, observed_at, observed_at_cst, oasis_type, animals_json, total_animals, source)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (x, y, ts, _now_cst(), ot, json.dumps(animals, sort_keys=True), tot, "ceasefire_ro_sampler"),
                        )
                        con.commit()
                        ok += 1
                        total_animals_sum += tot
                        if tot > 0:
                            non_empty += 1
                    else:
                        errors += 1
                else:
                    errors += 1
                if i + 1 < len(oases) and not _STOP:
                    time.sleep(delay + random.uniform(0.0, 0.6))
        finally:
            con.close()

    summary = {
        "ts_cst": _now_cst(),
        "sampled": len(oases),
        "ok": ok,
        "errors": errors,
        "rate_limited": rate_limited,
        "non_empty": non_empty,
        "avg_animals": round(total_animals_sum / max(1, ok), 2),
        "final_delay_s": round(delay, 2),
    }
    print(f"[{summary['ts_cst']}] round done: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def fit_respawn_rates(db_path: Path) -> dict:
    """Fit empirical oasis animal respawn rates from oasis_animal_history (>=2 observations per oasis)."""
    ensure_history_schema(db_path)
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute(
            "SELECT x, y, observed_at, oasis_type, total_animals FROM oasis_animal_history ORDER BY x, y, observed_at"
        ).fetchall()
    finally:
        con.close()

    by_xy: dict[tuple[int, int], list[tuple[float, str, int]]] = defaultdict(list)
    for x, y, ts, ot, tot in rows:
        by_xy[(int(x), int(y))].append((float(ts), str(ot or "unknown"), int(tot)))

    intervals: list[tuple[str, str, float, int, float]] = []
    by_type: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for (x, y), obs in by_xy.items():
        if len(obs) < 2:
            continue
        for i in range(len(obs) - 1):
            t0, ot0, n0 = obs[i]
            t1, ot1, n1 = obs[i + 1]
            dt_h = (t1 - t0) / 3600.0
            if dt_h < 0.1:
                continue
            dn = n1 - n0
            if dn >= 0:
                intervals.append((f"{x}|{y}", ot1, dt_h, dn, dn / dt_h))
                by_type[ot1].append((dt_h, dn))

    if not intervals:
        return {
            "status": "insufficient_samples",
            "total_rows": len(rows),
            "unique_oases": len(by_xy),
            "oases_with_2plus": sum(1 for v in by_xy.values() if len(v) >= 2),
            "valid_intervals": 0,
        }

    sum_dt_dn = sum(x[2] * x[3] for x in intervals)
    sum_dt2 = sum(x[2] ** 2 for x in intervals)
    slope = sum_dt_dn / max(1e-9, sum_dt2)
    mae = sum(abs(x[3] - slope * x[2]) for x in intervals) / len(intervals)
    rmse = (sum((x[3] - slope * x[2]) ** 2 for x in intervals) / len(intervals)) ** 0.5
    per_type = {}
    for ot, vals in sorted(by_type.items()):
        s_ot = sum(d * dn for d, dn in vals) / max(1e-9, sum(d * d for d, _ in vals))
        mae_ot = sum(abs(dn - s_ot * d) for d, dn in vals) / len(vals)
        per_type[ot] = {"intervals": len(vals), "slope_animals_per_hr": round(s_ot, 3), "mae_animals": round(mae_ot, 3)}

    return {
        "status": "ok",
        "total_rows": len(rows),
        "unique_oases": len(by_xy),
        "oases_with_2plus": sum(1 for v in by_xy.values() if len(v) >= 2),
        "valid_intervals": len(intervals),
        "global_slope_animals_per_hr": round(slope, 3),
        "mae_animals": round(mae, 3),
        "rmse_animals": round(rmse, 3),
        "by_oasis_type": per_type,
    }


def main() -> int:
    _load_dotenv(ROOT / ".env")
    _load_dotenv(Path.cwd() / ".env")

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--interval", type=int, default=1800)
    ap.add_argument("--delay", type=float, default=1.6)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--fit", action="store_true")
    args = ap.parse_args()

    db_path = Path(args.db)
    if args.fit:
        print(json.dumps(fit_respawn_rates(db_path), ensure_ascii=False, indent=2))
        return 0

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    DEFAULT_PID.write_text(str(os.getpid()), encoding="utf-8")

    oases = select_representative_oases(db_path, limit=args.limit)
    print(f"[{_now_cst()}] sampler started pid={os.getpid()} oases={len(oases)} interval={args.interval}s db={db_path}", flush=True)
    while not _STOP:
        t0 = time.monotonic()
        run_one_round(db_path, oases, base_delay_s=args.delay)
        if args.once or _STOP:
            break
        sleep_s = max(60.0, args.interval - (time.monotonic() - t0))
        end_t = time.monotonic() + sleep_s
        while not _STOP and time.monotonic() < end_t:
            time.sleep(min(5.0, max(0.5, end_t - time.monotonic())))
    print(f"[{_now_cst()}] sampler exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
