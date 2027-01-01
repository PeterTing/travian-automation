"""Persistent record of clearing-wave dispatch and estimated arrival times."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path


class ClearingHistoryStore:
    """SQLite store created by the running service; latest wave per source village and oasis."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_clearing_history (
                    village_id INTEGER NOT NULL,
                    xy TEXT NOT NULL,
                    troops_json TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    arrives_at REAL NOT NULL,
                    returns_at REAL NOT NULL,
                    PRIMARY KEY (village_id, xy)
                )
                """
            )

    def load(self) -> list[dict]:
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            rows = conn.execute(
                "SELECT village_id, xy, troops_json, sent_at, arrives_at, returns_at "
                "FROM v2_clearing_history ORDER BY sent_at, village_id, xy"
            ).fetchall()
        return [
            dict(village_id=int(r[0]), xy=str(r[1]), troops=json.loads(r[2]),
                 sent_at=float(r[3]), arrives_at=float(r[4]), returns_at=float(r[5]))
            for r in rows
        ]

    def record(self, village_id: int, xy: str, troops: dict[str, int],
               sent_at: float, arrives_at: float, returns_at: float) -> None:
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute(
                """
                INSERT INTO v2_clearing_history
                    (village_id, xy, troops_json, sent_at, arrives_at, returns_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(village_id, xy) DO UPDATE SET
                    troops_json=excluded.troops_json,
                    sent_at=excluded.sent_at,
                    arrives_at=excluded.arrives_at,
                    returns_at=excluded.returns_at
                WHERE excluded.sent_at >= v2_clearing_history.sent_at
                """,
                (int(village_id), str(xy), json.dumps({u: int(n) for u, n in troops.items()}),
                 float(sent_at), float(arrives_at), float(returns_at)),
            )


class PersistentClearingLandings(dict):
    """Mapping of latest landing times whose explicit records are written through to disk."""

    def __init__(self, store: ClearingHistoryStore) -> None:
        self.store = store
        rows = store.load()
        super().__init__({(r["village_id"], r["xy"]): r["arrives_at"] for r in rows})

    def record(self, village_id: int, xy: str, troops: dict[str, int], sent_at: float, arrives_at: float) -> None:
        super().__setitem__((int(village_id), str(xy)), float(arrives_at))
        self.store.record(
            village_id, xy, troops, sent_at, arrives_at,
            arrives_at + max(0.0, arrives_at - sent_at),
        )


def remember_clearing(landings, village_id: int, xy: str, troops: dict[str, int],
                      sent_at: float, arrives_at: float) -> None:
    if isinstance(landings, PersistentClearingLandings):
        landings.record(village_id, xy, troops, sent_at, arrives_at)
    else:
        landings[(village_id, xy)] = arrives_at
