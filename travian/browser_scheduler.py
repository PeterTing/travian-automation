"""Persistent, fair main-browser scheduler with cooperative, resumable time slices."""
from __future__ import annotations

import functools
import json
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "data" / "browser_scheduler.sqlite3"
CHUNK_SECONDS = {"farm_list": 120.0, "dead_farm": 180.0, "report_collector": 60.0,
                 "oasis_clear": 120.0, "farm_trim": 90.0}
# These jobs share the farm planning state, so only one may hold it, including while suspended.
FARM_STATE_JOBS = ("farm_list", "farm_trim")
TZ = ZoneInfo("Asia/Taipei")


def stamp(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, TZ).isoformat(timespec="seconds")


class CancelledTask(BaseException):
    pass


class PersistentFairQueue:
    def __init__(self, path: Path | str = DEFAULT_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._cond = threading.Condition(threading.RLock())
        with self._db() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS browser_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_json TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    dedupe_key TEXT,
                    status TEXT NOT NULL,
                    queued_at REAL NOT NULL,
                    checkpoint_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS browser_service (
                    group_name TEXT PRIMARY KEY,
                    served INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS browser_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    group_name TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                );
            """)
            n = c.execute("UPDATE browser_tasks SET status='queued' WHERE status='running'").rowcount
            c.execute(
                "UPDATE browser_runs SET status='interrupted', finished_at=? WHERE status='running'",
                (time.time(),),
            )
            pending = c.execute("SELECT COUNT(*) FROM browser_tasks").fetchone()[0]
            for r in c.execute("SELECT id,checkpoint_json FROM browser_tasks").fetchall():
                cp = json.loads(r["checkpoint_json"] or "{}")
                if cp.pop("_suspended", None) is not None:
                    c.execute("UPDATE browser_tasks SET checkpoint_json=? WHERE id=?",
                              (json.dumps(cp, ensure_ascii=False), r["id"]))
        if n or pending:
            print(f"[{stamp()}] browser scheduler restored pending={pending} interrupted={n}", flush=True)

    @contextmanager
    def _db(self):
        with self._cond:
            c = sqlite3.connect(str(self.path), timeout=15)
            c.row_factory = sqlite3.Row
            try:
                yield c
                c.commit()
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()

    def restore_inflight(self, inflight) -> None:
        with self._db() as c:
            for r in c.execute("SELECT dedupe_key FROM browser_tasks WHERE dedupe_key IS NOT NULL"):
                inflight.try_acquire(r[0])

    def put(self, task: dict) -> None:
        with self._db() as c:
            existing = task.get("_scheduler_id")
            if existing is not None and c.execute("SELECT 1 FROM browser_tasks WHERE id=?", (existing,)).fetchone():
                c.execute("UPDATE browser_tasks SET status='queued' WHERE id=?", (existing,))
            else:
                key = task.get("inflight")
                if key and c.execute("SELECT 1 FROM browser_tasks WHERE dedupe_key=?", (key,)).fetchone():
                    return
                cur = c.execute(
                    "INSERT INTO browser_tasks(task_json,group_name,dedupe_key,status,queued_at) VALUES (?,?,?,'queued',?)",
                    (json.dumps(task, ensure_ascii=False, default=str), str(task.get("function") or ""),
                     key, time.time()),
                )
                task["_scheduler_id"] = int(cur.lastrowid)
            self._cond.notify_all()

    def has_waiting(self, exclude_id: int | None = None) -> bool:
        with self._db() as c:
            if exclude_id is None:
                row = c.execute("SELECT 1 FROM browser_tasks WHERE status='queued' LIMIT 1").fetchone()
            else:
                current = c.execute("SELECT group_name FROM browser_tasks WHERE id=?", (exclude_id,)).fetchone()
                if current is not None and current["group_name"] in FARM_STATE_JOBS:
                    # Other farm-state jobs cannot run while this one holds the farm state.
                    ph = ",".join("?" for _ in FARM_STATE_JOBS)
                    row = c.execute(
                        f"""SELECT 1 FROM browser_tasks WHERE status='queued' AND id<>?
                           AND group_name NOT IN ({ph}) LIMIT 1""",
                        (exclude_id, *FARM_STATE_JOBS),
                    ).fetchone()
                else:
                    row = c.execute(
                        "SELECT 1 FROM browser_tasks WHERE status='queued' AND id<>? LIMIT 1", (exclude_id,)
                    ).fetchone()
            return row is not None

    def get(self, timeout: float | None = None) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                with self._db() as c:
                    # Round-robin between task kinds; FIFO within one kind.
                    candidates = c.execute(
                        """SELECT t.* FROM browser_tasks t
                           LEFT JOIN browser_service s ON s.group_name=t.group_name
                           WHERE t.status='queued' AND t.id IN (
                               SELECT MIN(id) FROM browser_tasks WHERE status='queued' GROUP BY group_name)
                           ORDER BY COALESCE(s.served, 0) ASC, t.id ASC"""
                    ).fetchall()
                    active_owners = set()
                    ph = ",".join("?" for _ in FARM_STATE_JOBS)
                    for t in c.execute(
                        f"SELECT id,group_name,status,checkpoint_json FROM browser_tasks WHERE group_name IN ({ph})",
                        FARM_STATE_JOBS,
                    ):
                        if t["status"] == "running" or (json.loads(t["checkpoint_json"] or "{}")).get("_suspended"):
                            active_owners.add(int(t["id"]))
                    row = None
                    for candidate in candidates:
                        if (candidate["group_name"] in FARM_STATE_JOBS and active_owners
                                and int(candidate["id"]) not in active_owners):
                            continue
                        row = candidate
                        break
                    if row is not None:
                        seq = c.execute("SELECT COALESCE(MAX(served),0)+1 FROM browser_service").fetchone()[0]
                        c.execute(
                            "INSERT INTO browser_service(group_name,served) VALUES (?,?) "
                            "ON CONFLICT(group_name) DO UPDATE SET served=excluded.served",
                            (row["group_name"], seq),
                        )
                        c.execute("UPDATE browser_tasks SET status='running' WHERE id=?", (row["id"],))
                        task = json.loads(row["task_json"])
                        task["_scheduler_id"] = int(row["id"])
                        task["_checkpoint"] = json.loads(row["checkpoint_json"] or "{}")
                        return task
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise queue.Empty
                self._cond.wait(remaining if remaining is not None else 1.0)

    def save_checkpoint(self, task_id: int, checkpoint: dict) -> None:
        with self._db() as c:
            c.execute("UPDATE browser_tasks SET checkpoint_json=? WHERE id=?",
                      (json.dumps(checkpoint, ensure_ascii=False, default=str), int(task_id)))

    def start_run(self, task: dict, started: float) -> int:
        with self._db() as c:
            tid = int(task["_scheduler_id"])
            r = c.execute("SELECT checkpoint_json FROM browser_tasks WHERE id=?", (tid,)).fetchone()
            if r is not None:
                cp = json.loads(r["checkpoint_json"] or "{}")
                if cp.pop("_suspended", None) is not None:
                    c.execute("UPDATE browser_tasks SET checkpoint_json=? WHERE id=?",
                              (json.dumps(cp, ensure_ascii=False), tid))
            cur = c.execute(
                "INSERT INTO browser_runs(task_id,group_name,started_at,status) VALUES (?,?,?,'running')",
                (int(task["_scheduler_id"]), str(task.get("function") or ""), started),
            )
            return int(cur.lastrowid)

    def end_run(self, task: dict, run_id: int, status: str, detail: str = "") -> None:
        with self._db() as c:
            c.execute("UPDATE browser_runs SET finished_at=?,status=?,detail=? WHERE id=?",
                      (time.time(), status, detail[:300], run_id))
            tid = int(task["_scheduler_id"])
            if status == "paused" and str(task.get("function") or "") in FARM_STATE_JOBS:
                r = c.execute("SELECT checkpoint_json FROM browser_tasks WHERE id=?", (tid,)).fetchone()
                if r is not None:
                    cp = json.loads(r["checkpoint_json"] or "{}")
                    cp["_suspended"] = True
                    c.execute("UPDATE browser_tasks SET checkpoint_json=? WHERE id=?",
                              (json.dumps(cp, ensure_ascii=False), tid))
            if status in ("paused", "interrupted"):
                c.execute("UPDATE browser_tasks SET status='queued' WHERE id=?", (tid,))
            else:
                c.execute("DELETE FROM browser_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM browser_runs WHERE id <= (SELECT COALESCE(MAX(id),0)-2000 FROM browser_runs)")


class SliceContext:
    def __init__(self, scheduler: "PersistentFairQueue", task: dict, page, parent):
        self.scheduler = scheduler
        self.task = task
        self.page = page
        self.parent = parent
        self.checkpoint = task.get("_checkpoint") or {}
        self.checkpoint.pop("_suspended", None)
        self.recovering = bool(self.checkpoint)
        self.started = time.monotonic()
        self.budget = CHUNK_SECONDS.get(str(task.get("function")), 180.0)
        self.suspended = False
        self.save_callback = None
        self.resume_callback = None
        self.ui_depth = 0
        self.switches = 0
        self.paused_total = 0.0

    def save(self) -> None:
        self.scheduler.save_checkpoint(int(self.task["_scheduler_id"]), self.checkpoint)

    def mark(self, bucket: str, key) -> None:
        done = self.checkpoint.setdefault(bucket, [])
        if str(key) not in done:
            done.append(str(key))

    def done(self, bucket: str, key) -> bool:
        return self.recovering and str(key) in (self.checkpoint.get(bucket) or [])

    def point(self, label: str) -> None:
        # A compound UI operation (for example adding a row and immediately switching it off) is atomic.
        if self.ui_depth:
            return
        if time.monotonic() - self.started < self.budget:
            return
        if not self.scheduler.has_waiting(int(self.task["_scheduler_id"])):
            return
        self.checkpoint["at"] = label
        if self.save_callback:
            self.save_callback()
        self.save()
        self.suspended = True
        self.switches += 1
        paused_at = time.monotonic()
        try:
            self.parent.switch()
        finally:
            self.suspended = False
            self.paused_total += time.monotonic() - paused_at
        self.started = time.monotonic()
        if self.resume_callback:
            self.resume_callback()


_contexts: dict[int, SliceContext] = {}


def current_context() -> SliceContext | None:
    if not _contexts:
        return None
    try:
        import greenlet
        g = greenlet.getcurrent()
        while g is not None:
            ctx = _contexts.get(id(g))
            if ctx is not None:
                return ctx
            g = g.parent
    except ImportError:
        pass
    return None


def checkpoint(label: str) -> None:
    ctx = current_context()
    if ctx is not None:
        ctx.point(label)


def ui_operation(fn):
    # Complete UI operations are atomic scheduling boundaries.
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ctx = current_context()
        if ctx is None:
            return fn(*args, **kwargs)
        before = ctx.switches
        ctx.point(f"{ctx.task.get('function')}:ui:{fn.__module__.rsplit('.', 1)[-1]}.{fn.__name__}")
        ctx.ui_depth += 1
        try:
            if ctx.switches != before and not ctx.resume_callback:
                page = args[0] if args else kwargs.get("page")
                if page is not None:
                    from travian.modules.farm_list import open_farm_lists
                    open_farm_lists(page, fresh=True)
            return fn(*args, **kwargs)
        finally:
            ctx.ui_depth -= 1
    return wrapper


def mark_done(bucket: str, key) -> None:
    ctx = current_context()
    if ctx is not None:
        ctx.mark(bucket, key)


def already_done(bucket: str, key) -> bool:
    ctx = current_context()
    return bool(ctx and ctx.done(bucket, key))


def consume_persistent(page, tasks: PersistentFairQueue, results, stopped: threading.Event, *, functions, login_retry, is_page_closed) -> None:
    import greenlet
    import sys
    bs = sys.modules[__name__]

    suspended: dict[int, tuple] = {}

    try:
        while not stopped.is_set():
            try:
                task = tasks.get(timeout=1)
            except queue.Empty:
                continue
            tid = int(task["_scheduler_id"])
            name = str(task.get("function") or "")
            resumed = tid in suspended
            if resumed:
                g, ctx = suspended.pop(tid)
            else:
                ctx = bs.SliceContext(tasks, task, page, greenlet.getcurrent())

                def body(task=task):
                    feature = functions[task["function"]]
                    return login_retry(page, lambda: feature.run(page, task.get("params") or {}))

                g = greenlet.greenlet(body)
                bs._contexts[id(g)] = ctx
            started = time.time()
            run_id = tasks.start_run(task, started)
            previous = " resume" if resumed else (" recover" if ctx.recovering else "")
            print(f"[{bs.stamp(started)}] browser task start {name} id={tid}{previous}", flush=True)
            error = None
            result = None
            try:
                result = g.switch()
            except Exception as exc:
                error = exc
            finished = time.time()
            elapsed = finished - started

            if error is None and not g.dead:
                suspended[tid] = (g, ctx)
                tasks.end_run(task, run_id, "paused", str(ctx.checkpoint.get("at") or ""))
                print(
                    f"[{bs.stamp(finished)}] browser task paused {name} id={tid} "
                    f"start={bs.stamp(started)} elapsed={elapsed:.1f}s at={ctx.checkpoint.get('at')}",
                    flush=True,
                )
                continue

            bs._contexts.pop(id(g), None)
            if error is not None and is_page_closed(page, error):
                tasks.save_checkpoint(tid, ctx.checkpoint)
                tasks.end_run(task, run_id, "interrupted", type(error).__name__)
                print(
                    f"[{bs.stamp(finished)}] browser task interrupted {name} id={tid} "
                    f"start={bs.stamp(started)} elapsed={elapsed:.1f}s",
                    flush=True,
                )
                raise error
            if error is not None:
                result = {"error": str(error)}
            failed = isinstance(result, dict) and bool(result.get("error"))
            status = "error" if failed else "finished"
            tasks.end_run(task, run_id, status, str(result.get("error") or "") if failed else "")
            print(
                f"[{bs.stamp(finished)}] browser task finish {name} id={tid} status={status} "
                f"start={bs.stamp(started)} elapsed={elapsed:.1f}s",
                flush=True,
            )
            clean = {k: v for k, v in task.items() if not k.startswith("_")}
            results.put({"task": clean, "result": result})
    finally:
        # The browser context is ending. Preserve suspended tasks and their checkpoints for recovery.
        for tid, (g, ctx) in list(suspended.items()):
            try:
                if not g.dead:
                    g.throw(bs.CancelledTask)
            except BaseException:
                pass
            bs._contexts.pop(id(g), None)
            try:
                tasks.save_checkpoint(tid, ctx.checkpoint)
            except Exception:
                pass
        suspended.clear()


