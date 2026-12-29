"""Detect farm-list targets whose owner changed (e.g. a Natars village conquered by ASI).

The daily map.sql snapshot is the only ownership source the farm-list logic used, so a
village conquered by our own alliance between two snapshots kept being raided until the
next snapshot (live 12/23: dead list 708 target -54|86, Natars -> aaron [ASI], report
159287943 at 08:11 showed defender "[ ASI ] aaron" while the 12/22 snapshot said Natars).

Each farm-list slot carries its lastRaid reportObjectId. Reading that report shows the
defender (village owner) with alliance/profile links, which is current ownership.
Observations are stored per report id and merged with the snapshot: whichever evidence is
newer decides the owner.
"""

from __future__ import annotations

import html as _html
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

_BIDI = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_TAG = re.compile(r"<[^>]+>")

SCHEMA = """
CREATE TABLE IF NOT EXISTS farm_report_owners (
    server TEXT NOT NULL,
    report_id TEXT NOT NULL,
    village_id INTEGER,
    x INTEGER,
    y INTEGER,
    raid_at REAL NOT NULL,
    defender_kind TEXT NOT NULL DEFAULT '',
    player_id INTEGER,
    player_name TEXT NOT NULL DEFAULT '',
    alliance_id INTEGER,
    alliance_name TEXT NOT NULL DEFAULT '',
    observed_at REAL NOT NULL,
    PRIMARY KEY (server, report_id)
);
CREATE INDEX IF NOT EXISTS idx_farm_report_owners_vid
    ON farm_report_owners (server, village_id, raid_at);
"""


@contextmanager
def _conn(db_path: Path | str):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _clean(text: str) -> str:
    return _BIDI.sub("", _html.unescape(_TAG.sub("", text or ""))).strip()


def parse_report_defender(html: str) -> dict[str, Any] | None:
    """Owner of the defending village from a raid/attack report.

    Returns {"kind": "player"|"natars"|"nature"|"unknown", "player_id", "player_name",
    "alliance_id", "alliance_name"} or None when the report has no defender block.
    """
    text = html or ""
    start = text.find('role defender')
    if start < 0:
        start = text.find("role defender")
    if start < 0:
        return None
    seg = text[start:]
    # The defender header ends where the unit table starts.
    cut = seg.find("<table")
    header = seg[:cut] if cut > 0 else seg[:8000]
    header_txt = re.sub(r"\s+", " ", _clean(re.sub(r"<svg.*?</svg>", "", header, flags=re.S)))
    alliance_id = None
    alliance_name = ""
    am = re.search(r'href="[^"]*/(?:alliance|allianz\.php\?aid=)[/=]?(\d+)[^"]*"[^>]*>(.*?)</a>', header, re.S)
    if am:
        alliance_id = int(am.group(1))
        alliance_name = _clean(am.group(2))
    players = re.findall(r'href="[^"]*/(?:profile|spieler\.php\?uid=)[/=]?(\d+)[^"]*"[^>]*>(.*?)</a>', header, re.S)
    if players:
        pid = int(players[0][0])
        pname = _clean(players[0][1])
        if pid == 1 or pname.lower() == "natars":
            return {"kind": "natars", "player_id": pid, "player_name": pname,
                    "alliance_id": alliance_id, "alliance_name": alliance_name}
        return {"kind": "player", "player_id": pid, "player_name": pname,
                "alliance_id": alliance_id, "alliance_name": alliance_name}
    if re.search(r"自然界|自然界|nature|Natur", header_txt, re.I):
        return {"kind": "nature", "player_id": None, "player_name": "", "alliance_id": None, "alliance_name": ""}
    return {"kind": "unknown", "player_id": None, "player_name": header_txt[:60],
            "alliance_id": alliance_id, "alliance_name": alliance_name}


def _report_id(slot: dict) -> str:
    rf = slot.get("raid_fields") or {}
    rid = rf.get("reportObjectId") if isinstance(rf, dict) else None
    if not rid and isinstance(slot.get("lastRaid"), dict):
        rid = slot["lastRaid"].get("reportObjectId")
    return str(rid or "").strip()


def _raid_at(slot: dict) -> float:
    for raw in (slot.get("raid_at"), (slot.get("raid_fields") or {}).get("time")):
        try:
            val = float(raw)
            if val > 1_000_000_000:
                return val
        except (TypeError, ValueError):
            continue
    return 0.0


def fetch_report_html(page, server: str, report_id: str) -> str:
    """Read-only fetch of a report page using the logged-in browser session cookies."""
    url = f"{server.rstrip('/')}/report?id={report_id}"
    try:
        resp = page.request.get(url, timeout=20_000)
        if resp.ok:
            return resp.text()
    except Exception:
        pass
    try:
        return page.evaluate(
            """async (u) => { const r = await fetch(u, {credentials: 'include'}); return r.ok ? await r.text() : ''; }""",
            url,
        ) or ""
    except Exception:
        return ""


def observe_slot_report_owners(
    page,
    db_path: Path | str,
    server: str,
    slots: list[dict],
    non_oasis_list_ids: set[int],
    *,
    now: float | None = None,
    max_fetches: int = 80,
) -> dict[str, Any]:
    """Read defender ownership from new lastRaid reports of non-oasis slots (active or not)."""
    ts = time.time() if now is None else float(now)
    summary = {"candidates": 0, "fetched": 0, "stored": 0, "failed": 0, "new_owners": []}
    if page is None:
        return summary
    todo: dict[str, dict] = {}
    for sl in slots or []:
        try:
            lid = int(sl.get("list_id"))
        except (TypeError, ValueError):
            continue
        if lid not in non_oasis_list_ids:
            continue
        rid = _report_id(sl)
        if not rid or sl.get("target_id") is None:
            continue
        todo.setdefault(rid, sl)
    summary["candidates"] = len(todo)
    if not todo:
        return summary
    with _conn(db_path) as conn:
        known = {
            str(r["report_id"])
            for r in conn.execute(
                "SELECT report_id FROM farm_report_owners WHERE server = ?", (server.rstrip("/"),)
            )
        }
    pending = [(rid, sl) for rid, sl in todo.items() if rid not in known]
    # Newest raids first so fresh ownership changes are seen immediately.
    pending.sort(key=lambda item: -_raid_at(item[1]))
    for rid, sl in pending[:max_fetches]:
        html = fetch_report_html(page, server, rid)
        summary["fetched"] += 1
        parsed = parse_report_defender(html) if html else None
        if not parsed or parsed["kind"] == "unknown":
            summary["failed"] += 1
            continue
        raid_at = _raid_at(sl) or ts
        with _conn(db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO farm_report_owners
                    (server, report_id, village_id, x, y, raid_at, defender_kind, player_id, player_name,
                     alliance_id, alliance_name, observed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    server.rstrip("/"), rid, int(sl["target_id"]),
                    int(sl["x"]) if sl.get("x") is not None else None,
                    int(sl["y"]) if sl.get("y") is not None else None,
                    float(raid_at), parsed["kind"], parsed.get("player_id"), parsed.get("player_name") or "",
                    parsed.get("alliance_id"), parsed.get("alliance_name") or "", ts,
                ),
            )
        summary["stored"] += 1
        if parsed.get("alliance_name"):
            summary["new_owners"].append(
                f"{sl.get('x')}|{sl.get('y')}:[{parsed.get('alliance_name')}] {parsed.get('player_name')}"
            )
    summary["pending_left"] = max(0, len(pending) - max_fetches)
    return summary


def latest_report_owners(db_path: Path | str, server: str) -> dict[int, dict[str, Any]]:
    """village_id -> newest report defender observation."""
    out: dict[int, dict[str, Any]] = {}
    try:
        with _conn(db_path) as conn:
            s = server.rstrip("/")
            # Loose index scan: one indexed lookup per village instead of sorting every report.
            for r in conn.execute(
                """
                WITH RECURSIVE v(vid) AS (
                    SELECT MIN(village_id) FROM farm_report_owners WHERE server = :s AND village_id IS NOT NULL
                    UNION ALL
                    SELECT (SELECT MIN(village_id) FROM farm_report_owners
                            WHERE server = :s AND village_id > v.vid)
                    FROM v WHERE v.vid IS NOT NULL
                )
                SELECT f.* FROM farm_report_owners f WHERE f.rowid IN (
                    SELECT (SELECT r.rowid FROM farm_report_owners r
                            WHERE r.server = :s AND r.village_id = v.vid
                              AND r.defender_kind IN ('player', 'natars')
                            ORDER BY r.raid_at DESC, r.rowid DESC LIMIT 1)
                    FROM v WHERE v.vid IS NOT NULL
                ) ORDER BY f.raid_at ASC
                """,
                {"s": s},
            ):
                out[int(r["village_id"])] = dict(r)
    except Exception:
        return {}
    return out


def snapshot_fetched_at(db_path: Path | str, server: str) -> tuple[str | None, float]:
    try:
        with _conn(db_path) as conn:
            row = conn.execute(
                "SELECT snapshot_date, fetched_at FROM village_snapshots vs JOIN map_snapshots ms "
                "USING (server, snapshot_date) WHERE server = ? ORDER BY snapshot_date DESC LIMIT 1",
                (server.rstrip("/"),),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT snapshot_date, NULL FROM village_snapshots WHERE server = ? ORDER BY snapshot_date DESC LIMIT 1",
                    (server.rstrip("/"),),
                ).fetchone()
            if row is None:
                return None, 0.0
            return str(row[0]), float(row[1] or 0.0)
    except Exception:
        return None, 0.0


def latest_snapshot_owners(db_path: Path | str, server: str) -> dict[int, dict[str, Any]]:
    date, _ = snapshot_fetched_at(db_path, server)
    out: dict[int, dict[str, Any]] = {}
    if not date:
        return out
    with _conn(db_path) as conn:
        for r in conn.execute(
            "SELECT village_id, x, y, player_id, player_name, alliance_id, alliance_name, tribe_id "
            "FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
            (server.rstrip("/"), date),
        ):
            out[int(r["village_id"])] = dict(r)
    return out


def effective_owners(db_path: Path | str, server: str) -> dict[int, dict[str, Any]]:
    """village_id -> owner fields, report observation overriding the snapshot when newer."""
    snaps = latest_snapshot_owners(db_path, server)
    _, fetched = snapshot_fetched_at(db_path, server)
    reports = latest_report_owners(db_path, server)
    out: dict[int, dict[str, Any]] = {}
    for vid, s in snaps.items():
        out[vid] = dict(s, owner_source="snapshot")
    for vid, r in reports.items():
        if vid in snaps and float(r["raid_at"] or 0) < fetched:
            continue
        base = dict(out.get(vid) or {"village_id": vid, "x": r.get("x"), "y": r.get("y")})
        base.update(
            player_id=r.get("player_id"),
            player_name=r.get("player_name") or "",
            alliance_id=r.get("alliance_id"),
            alliance_name=r.get("alliance_name") or "",
            owner_source="report",
            owner_report_id=r.get("report_id"),
            owner_raid_at=r.get("raid_at"),
        )
        out[vid] = base
    return out


def owner_is_blocked(
    owner: dict[str, Any] | None,
    *,
    own_alliance_ids: Iterable[int] = (),
    own_player_ids: Iterable[int] = (),
    excluded_alliances: Iterable[str] = (),
    excluded_players: Iterable[str] = (),
) -> bool:
    """Own alliance (ASI) / own player / configured excluded alliance or player."""
    if not owner:
        return False
    from travian.modules.target_admission import TargetAdmissionPolicy
    policy = TargetAdmissionPolicy(
        own_alliances={int(a) for a in own_alliance_ids if a is not None},
        own_players={int(p) for p in own_player_ids if p is not None},
        excluded_alliances={str(a).strip().upper() for a in excluded_alliances or () if str(a).strip()},
        excluded_players={str(p).strip().upper() for p in excluded_players or () if str(p).strip()},
        exclude_natars=False,
    )
    return policy.decide(owner=owner).blocked


def _slot_running(slot: dict) -> bool:
    if slot.get("running_known") is False:
        return True
    try:
        return int(slot.get("running") or 0) > 0
    except (TypeError, ValueError):
        return True


def enforce_blocked_owner_rows(
    page,
    slots: list[dict],
    non_oasis_list_ids: set[int],
    list_names: dict[int, str],
    owners: dict[int, dict[str, Any]],
    *,
    own_alliance_ids: Iterable[int] = (),
    own_player_ids: Iterable[int] = (),
    excluded_alliances: Iterable[str] = (),
    excluded_players: Iterable[str] = (),
    max_actions: int = 20,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deactivate (in-flight) or delete (running == 0) non-oasis rows whose current owner is blocked.

    Applies to every non-oasis list (auto-dead-* and manual), active or disabled rows.
    Oasis lists are never touched.
    """
    summary: dict[str, Any] = {"blocked": [], "deactivated": 0, "deleted": 0, "waiting_inflight": 0, "errors": []}
    from travian.modules.target_admission import TargetAdmissionPolicy, current
    live = current() if not dry_run else None
    # Use the central policy when this guard runs against the bot's live database.
    policy = TargetAdmissionPolicy(
        owners=dict(owners or {}),
        locked=set(live.locked) if live is not None else set(),
        own_alliances={int(a) for a in own_alliance_ids if a is not None},
        own_players={int(p) for p in own_player_ids if p is not None},
        excluded_alliances={str(a).strip().upper() for a in excluded_alliances or () if str(a).strip()},
        excluded_players={str(p).strip().upper() for p in excluded_players or () if str(p).strip()},
        exclude_natars=live.exclude_natars if live is not None else False,
        observe_players=set(live.observe_players) if live is not None else set(),
    )
    todo = []
    for sl in slots or []:
        try:
            lid = int(sl.get("list_id"))
        except (TypeError, ValueError):
            continue
        if lid not in non_oasis_list_ids or sl.get("target_id") is None or sl.get("slot_id") is None:
            continue
        owner = owners.get(int(sl["target_id"]))
        if not owner:
            continue
        decision = policy.decide(owner=owner, operation="keep")
        if not decision.blocked or decision.disposition != "delete":
            continue
        todo.append((sl, owner))
    if not todo:
        return summary
    from travian.modules.farm_list import deactivate_slot, open_farm_lists

    if not dry_run:
        open_farm_lists(page, fresh=True)
    actions = 0
    for sl, owner in todo:
        lid = int(sl["list_id"])
        lname = list_names.get(lid, str(lid))
        label = f"{lname}:{sl.get('x')}|{sl.get('y')}"
        who = f"[{owner.get('alliance_name') or '-'}] {owner.get('player_name') or ''} ({owner.get('owner_source')})"
        running = _slot_running(sl)
        summary["blocked"].append(f"{label} {'on' if sl.get('active') else 'off'} running={sl.get('running')} {who}")
        if actions >= max_actions or dry_run:
            continue
        try:
            if running:
                if sl.get("active"):
                    res = deactivate_slot(page, lid, sl["slot_id"])
                    if not res:
                        open_farm_lists(page, fresh=True)
                        res = deactivate_slot(page, lid, sl["slot_id"])
                    if res:
                        summary["deactivated"] += 1
                        actions += 1
                        print(f"farm owner-block deactivated {label} {who} running={sl.get('running')}", flush=True)
                    else:
                        summary["errors"].append(f"deactivate:{label}")
                else:
                    summary["waiting_inflight"] += 1
                continue
            from travian.automations.dead_farm import _delete_slot_ui

            ok = _delete_slot_ui(page, lid, sl["slot_id"])
            if not ok:
                open_farm_lists(page, fresh=True)
                ok = _delete_slot_ui(page, lid, sl["slot_id"])
            if ok:
                summary["deleted"] += 1
                actions += 1
                print(f"farm owner-block deleted {label} {who}", flush=True)
            else:
                summary["errors"].append(f"delete:{label}")
        except Exception as exc:
            summary["errors"].append(f"{label}:{type(exc).__name__}")
    return summary


def run_owner_guard(page, slots: list[dict], lists: list[dict], kinds: dict[str, str], *, now: float | None = None) -> dict[str, Any]:
    """One pass: read new lastRaid defenders, merge with snapshot, enforce blocked owners."""
    from travian.config import SERVER
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH, DeadFarmStore
    from travian.store import load as _store_load

    server = str(SERVER).rstrip("/")
    non_oasis = {int(lid) for lid, kind in (kinds or {}).items() if kind != "oasis" and str(lid).lstrip("-").isdigit()}
    names = {int(item["id"]): str(item.get("name") or "") for item in lists or [] if item.get("id") is not None}
    from travian.modules.farm_rules import disabled_farm_list_ids
    _disabled_lists = disabled_farm_list_ids(lists)
    if _disabled_lists:
        # farm.disabled_villages: leave those villages' rows untouched (no delete).
        non_oasis = {lid for lid in non_oasis if str(lid) not in _disabled_lists}
    obs = observe_slot_report_owners(page, DEFAULT_DB_PATH, server, slots, non_oasis, now=now)
    owners = effective_owners(DEFAULT_DB_PATH, server)
    own_aids: set[int] = set()
    own_pids: set[int] = set()
    excl_a: list[str] = []
    excl_p: list[str] = []
    try:
        cfg = _store_load() or {}
        params = ((cfg.get("params") or {}).get("dead_farm") or {})
        raw = params
        for tok in str(params.get("excluded_alliances") or "").split(","):
            if tok.strip():
                excl_a.append(tok.strip())
        for tok in str(params.get("excluded_players") or "").split(","):
            if tok.strip():
                excl_p.append(tok.strip())
        for k, v in (raw.get("alliance_policies") or {}).items():
            if isinstance(v, dict) and v.get("raid") is False and str(k).strip():
                excl_a.append(str(k).strip())
        patrol = (((cfg.get("automations") or {}).get("farm_list") or {}).get("patrol") or {})
        own_vids = {int(k) for k in (patrol.get("villages") or {}) if str(k).isdigit()}
        store = DeadFarmStore(DEFAULT_DB_PATH)
        info = store.own_alliance(server, own_village_ids=own_vids)
        own_aids = {int(a) for a in info.get("alliance_ids") or set()}
        own_pids = {int(p) for p in info.get("player_ids") or set()}
    except Exception as exc:
        print(f"farm owner guard config lookup failed: {type(exc).__name__}", flush=True)
    res = enforce_blocked_owner_rows(
        page, slots, non_oasis, names, owners,
        own_alliance_ids=own_aids, own_player_ids=own_pids,
        excluded_alliances=excl_a, excluded_players=excl_p,
    )
    res["observed"] = obs
    if obs.get("stored") or res["blocked"] or obs.get("failed"):
        print(
            f"farm owner guard reports stored={obs.get('stored')} failed={obs.get('failed')} "
            f"pending={obs.get('pending_left', 0)} blocked={res['blocked']} deactivated={res['deactivated']} "
            f"deleted={res['deleted']} waiting_inflight={res['waiting_inflight']} errors={res['errors'][:3]}",
            flush=True,
        )
    return res
