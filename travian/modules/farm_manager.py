"""Village farm-list manager (Peter 2026-12-30).

One manager per village is the only role that decides that village's farm lists.
It runs at the end of the farm check, after the older writers, and enforces:
- ownership-change banner: remove rows whose new owner is not Natars; Natars stay dead farms
- ASI / locked living players / conquered-by-active-player rows are deleted (in transit is fine)
- duplicates across villages keep the higher-efficiency row
- waiting rows with wall=0 and residence/palace=0 leave waiting
- low-efficiency rows are moved with the Edit dropdown
- whole lists are uniform: no list mixes active and inactive rows
- full-bag rows are upsized when the village has troops, capped by owned troops and the attack floor
"""
from __future__ import annotations

import contextlib
import threading
import time
from typing import Any

DISABLED_VILLAGES = {11607}
NATAR_NAMES = ("natars", "natar")

_local = threading.local()
_ENFORCE = True


def enable_guard(enabled: bool = True) -> None:
    global _ENFORCE
    _ENFORCE = bool(enabled)


def _role_slot():
    """Role lives on the scheduler slice when one is running.

    Browser tasks are greenlets on one thread, so threading.local leaks a role
    into whichever task resumes next. The slice context is per greenlet.
    """
    try:
        from travian import browser_scheduler
        ctx = browser_scheduler.current_context()
    except Exception:
        ctx = None
    return ctx if ctx is not None else _local


def current_role() -> str:
    return getattr(_role_slot(), "farm_role", "") or getattr(_role_slot(), "role", "") or ""


@contextlib.contextmanager
def role(name: str):
    slot = _role_slot()
    attr = "farm_role" if slot is not _local else "role"
    prev = getattr(slot, attr, "")
    setattr(slot, attr, name)
    try:
        yield
    finally:
        setattr(slot, attr, prev)


def writer_allowed(action: str = "", list_name: str | None = None) -> bool:
    """Farm-list writes belong to the village manager.

    The dead-farm finder may only add a row to that village's 待偵查 list
    (auto-dead-pending). Every other role is refused while the guard is on.
    """
    if not _ENFORCE:
        return True
    role_name = current_role()
    if role_name == "manager":
        return True
    if (
        role_name == "finder"
        and action == "add"
        and "pending" in str(list_name or "").lower()
    ):
        return True
    # Adding to 待偵查 creates an active row. The finder may switch off only
    # that newly added pending row, so Start all is not blocked.
    if (
        role_name == "finder"
        and action == "deactivate"
        and getattr(_role_slot(), "pending_add_disable", False)
    ):
        return True
    print(
        f"farm manager refused write action={action} role={role_name or '-'} list={list_name or '-'}",
        flush=True,
    )
    return False


def oasis_send_coverage(active_rows: list[dict], available: dict[str, int]) -> tuple[list[dict], list[dict]]:
    """Keep nearest active oasis rows whose troops fit; close the farthest rest.

    Every kept active oasis row must be sendable on the next Start all.
    """
    budget = {u: int(n or 0) for u, n in (available or {}).items()}
    ordered = sorted(
        active_rows,
        key=lambda sl: (float(sl.get("distance") or 0), str(sl.get("list_id")), str(sl.get("slot_id"))),
    )
    keep, close = [], []
    for sl in ordered:
        need = _troops(sl)
        if not need or all(budget.get(u, 0) >= n for u, n in need.items()):
            for u, n in need.items():
                budget[u] = budget.get(u, 0) - n
            keep.append(sl)
        else:
            close.append(sl)
    return keep, close


def returning_before(village_id: int, horizon: float, now: float) -> dict[str, int]:
    """Troops that come home after now and no later than horizon."""
    from travian.modules import troop_ledger
    out: dict[str, int] = {}
    try:
        with troop_ledger.connect() as c:
            rows = c.execute(
                "SELECT troops_json FROM dispatches WHERE village_id=? AND return_at>? AND return_at<=?",
                (int(village_id), float(now), float(horizon)),
            ).fetchall()
    except Exception:
        return out
    import json
    for r in rows:
        for u, n in json.loads(r["troops_json"]).items():
            out[u] = out.get(u, 0) + int(n or 0)
    return out


def oasis_unsent_violations(detail_lines: list[str], oasis_list_ids: set[str]) -> list[str]:
    """Active oasis rows missing from a Start all detail line."""
    bad = []
    for line in detail_lines:
        if "send start_all detail" not in line:
            continue
        parts = dict(
            bit.split("=", 1) for bit in line.split() if "=" in bit and bit.split("=", 1)[0] in ("list", "sent", "unsent_rows")
        )
        lid = str(parts.get("list") or "")
        if lid not in oasis_list_ids:
            continue
        sent = parts.get("sent") or ""
        if "/" not in sent:
            continue
        done, total = sent.split("/", 1)
        if done != total:
            bad.append(f"{lid} {sent} unsent={parts.get('unsent_rows') or ''}")
    return bad


def _is_natar_label(text: Any) -> bool:
    low = str(text or "").strip().lower()
    return low.startswith(NATAR_NAMES) or "納塔" in low or "纳塔" in low


def _troops(slot: dict) -> dict[str, int]:
    from travian.modules.troop_ledger import clean
    raw = slot.get("troops")
    if raw is None:
        raw = slot.get("troop")
    return clean(raw or {})


def _xy(slot: dict) -> tuple[int, int] | None:
    try:
        return int(slot["x"]), int(slot["y"])
    except (KeyError, TypeError, ValueError):
        return None


def plan_uniform_lists(lists_rows: dict[str, list[dict]], order: list[str], shortage_closed: set[str]) -> dict[str, str]:
    """Decide open/close per non-oasis raid list so no list mixes active and inactive rows.

    Kept for callers that only know recorded shortage closes. Prefer
    plan_lists_by_troops, which uses the village's owned troops.
    """
    decision = {}
    for lid in order:
        rows = lists_rows.get(lid) or []
        if not rows:
            continue
        if lid in shortage_closed:
            decision[lid] = "close"
        elif any(r.get("active") for r in rows):
            decision[lid] = "open"
        else:
            decision[lid] = "close"
    return decision


def _row_cost(rows: list[dict]) -> dict[str, int]:
    cost: dict[str, int] = {}
    for row in rows:
        for unit, count in _troops(row).items():
            cost[unit] = cost.get(unit, 0) + int(count or 0)
    return cost


def plan_lists_by_troops(
    lists_rows: dict[str, list[dict]],
    order: list[str],
    budget: dict[str, int],
) -> dict[str, str]:
    """Open lists from the front while owned troops cover them; close the rest as whole lists.

    ``order`` is oasis-first already removed, then higher efficiency first, low-efficiency last.
    Once a list does not fit, it and every later list are closed, so a village never keeps a
    low-efficiency list open while a higher one is closed, and no list mixes states.
    """
    remaining = {u: int(n or 0) for u, n in (budget or {}).items()}
    decision: dict[str, str] = {}
    blocked = False
    for lid in order:
        rows = lists_rows.get(lid) or []
        if not rows:
            continue
        cost = _row_cost(rows)
        fits = (not blocked) and all(remaining.get(u, 0) >= n for u, n in cost.items())
        if fits:
            decision[lid] = "open"
            for u, n in cost.items():
                remaining[u] = remaining.get(u, 0) - n
        else:
            blocked = True
            decision[lid] = "close"
    return decision


def choose_duplicate_keep(rows: list[dict], efficiency) -> dict:
    """Keep the duplicate with the highest efficiency."""
    return max(rows, key=lambda r: (float(efficiency(r) or 0), 1 if r.get("active") else 0))


def full_bag(slot: dict) -> bool:
    haul = slot.get("last_raid_haul")
    cap = slot.get("last_raid_booty_max")
    try:
        haul = float(haul) if haul is not None else None
        cap = float(cap) if cap is not None else 0
    except (TypeError, ValueError):
        return False
    return haul is not None and cap > 0 and haul >= cap * 0.98


def upsized_troops(troops: dict[str, int], owned: dict[str, int], tribe) -> dict[str, int] | None:
    """Double the row's troops, capped by owned troops, never below the attack floor."""
    from travian.modules.troop_gateway import unit_attack_floor
    if not troops:
        return None
    out = {}
    changed = False
    for u, n in troops.items():
        cap = int(owned.get(u, 0) or 0)
        want = min(max(n * 2, n + 1), cap) if cap > n else n
        floor = unit_attack_floor(tribe, u)
        if want < floor and cap >= floor:
            want = floor
        if want > n:
            changed = True
        out[u] = want
    return out if changed else None


def close_active_holding_rows(page) -> int:
    """Disable active rows on holding/pending lists so Start all is not blocked.

    Called when a farm-list slice resumes, because the manager pass at the start
    of a long sliced round does not see rows the finder adds later.
    """
    from travian.modules import farm_list as flmod
    from travian.modules.farm_rules import is_holding_list_name
    if page is None:
        return 0
    closed = 0
    with role("manager"):
        try:
            flmod.open_farm_lists(page, fresh=True)
            lists = flmod.list_farm_lists(page)
            slots = flmod.red_sword_slots(page)
            slots = flmod.fill_missing_rows(page, lists, slots)
        except Exception as exc:
            print(f"farm manager holding refresh failed: {type(exc).__name__}: {exc}", flush=True)
            return 0
        info = {str(fl.get("id")): fl for fl in lists or []}
        for sl in slots or []:
            if not sl.get("active"):
                continue
            lid = str(sl.get("list_id"))
            fl = info.get(lid) or {}
            if not is_holding_list_name(fl.get("name")):
                continue
            try:
                vid = int(fl.get("village_id"))
            except (TypeError, ValueError):
                vid = None
            if vid in DISABLED_VILLAGES:
                continue
            if sl.get("slot_id") is None:
                continue
            if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                sl["active"] = False
                closed += 1
                print(
                    f"farm manager closed holding row list={lid} {sl.get('x')}|{sl.get('y')} "
                    f"name={fl.get('name')} on_resume=1",
                    flush=True,
                )
        # Active red/yellow oasis rows that appeared after the manager pass.
        from travian.modules.farm_rules import is_oasis_list, outbound_clearing_wave, row_key, slot_color
        from travian.store import load as _load
        try:
            state = (((_load() or {}).get("automations") or {}).get("farm_list") or {}).get("rules") or {}
        except Exception:
            state = {}
        by_list = {}
        for sl in slots or []:
            by_list.setdefault(str(sl.get("list_id")), []).append(sl)
        for sl in slots or []:
            if not sl.get("active"):
                continue
            lid = str(sl.get("list_id"))
            fl = info.get(lid) or {}
            if not is_oasis_list(fl, by_list.get(lid)):
                continue
            if slot_color(sl) not in ("red", "yellow"):
                continue
            key = row_key(sl)
            wave = outbound_clearing_wave(state, key, time.time())
            if wave and time.time() < float(wave.get("lands_at") or 0):
                print(
                    f"farm manager kept oasis sword open list={lid} {sl.get('x')}|{sl.get('y')} "
                    f"clearing_in_flight on_resume=1",
                    flush=True,
                )
                continue
            if sl.get("slot_id") is None:
                continue
            if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                sl["active"] = False
                closed += 1
                def _queue(data, key=key, lid=lid):
                    rules = data.setdefault("automations", {}).setdefault("farm_list", {}).setdefault("rules", {})
                    queue = rules.setdefault("clear_queue", {})
                    oldq = queue.get(key) if isinstance(queue.get(key), dict) else {}
                    queue[key] = {
                        "list_id": lid,
                        "queued_at": float(oldq.get("queued_at") or time.time()),
                        "attempted_at": float(oldq.get("attempted_at") or 0),
                        "planned": bool(oldq.get("planned")),
                        "was_active": True,
                    }
                    rules.setdefault("closed", {})[key] = {"reason": "sword", "at": time.time()}
                try:
                    from travian.store import update as _update
                    _update(_queue)
                except Exception as exc:
                    print(f"farm manager queue clear failed {key}: {type(exc).__name__}", flush=True)
                print(
                    f"farm manager closed oasis sword list={lid} {sl.get('x')}|{sl.get('y')} "
                    f"color={slot_color(sl)} queued_clear=1 on_resume=1",
                    flush=True,
                )
    return closed


def run_managers(page, lists: list[dict], slots: list[dict], kinds: dict[str, str], state: dict) -> dict[str, Any]:
    """Run every village manager once. Called at the end of the farm check."""
    from travian.modules import farm_list as flmod
    from travian.modules.farm_disposition import _delete
    from travian.modules.farm_list_ui import move_slot_via_edit
    from travian.modules.farm_rules import (
        disabled_farm_list_ids,
        is_holding_list_name,
        parse_ownership_notice,
        row_key,
    )
    from travian.modules.farm_tier import is_low_efficiency_list_name, row_efficiency
    from travian.modules import troop_ledger
    from travian.modules.target_admission import load_policy

    summary: dict[str, Any] = {
        "deleted": [], "moved": [], "opened": [], "closed": [], "upsized": [], "errors": [],
    }
    if page is None:
        return summary
    info = {str(fl.get("id")): fl for fl in lists or [] if fl.get("id") is not None}
    disabled = disabled_farm_list_ids(lists)

    def village_of(lid) -> int | None:
        fl = info.get(str(lid)) or {}
        try:
            return int(fl.get("village_id"))
        except (TypeError, ValueError):
            return None

    def disabled_row(sl) -> bool:
        vid = village_of(sl.get("list_id"))
        return str(sl.get("list_id")) in disabled or vid in DISABLED_VILLAGES

    with role("manager"):
        # 0. Oasis red/yellow: close the active row now and queue a clearing wave.
        #    An active oasis whose last raid is red or yellow must not stay open for Start all.
        try:
            from travian.modules.farm_rules import row_key, slot_color
            queue = state.setdefault("clear_queue", {})
            for sl in slots or []:
                if disabled_row(sl) or not sl.get("active"):
                    continue
                lid = str(sl.get("list_id"))
                if kinds.get(lid) != "oasis":
                    continue
                if slot_color(sl) not in ("red", "yellow"):
                    continue
                from travian.modules.farm_rules import outbound_clearing_wave
                key = row_key(sl)
                wave = outbound_clearing_wave(state, key, time.time())
                in_flight = bool(wave) and time.time() < float(wave.get("lands_at") or 0)
                if in_flight:
                    # Clearing wave is still on the way: keep the row open and resend
                    # it as soon as that wave lands, so it stays in the cycle.
                    lands = float(wave["lands_at"])
                    state.setdefault("follow_after", {})[key] = {
                        "not_before": lands,
                        "list_id": lid,
                        "slot_id": str(sl.get("slot_id")),
                        "reactivate": False,
                    }
                    summary.setdefault("kept_open", []).append(f"{lid} {sl.get('x')}|{sl.get('y')}")
                    print(
                        f"farm manager kept oasis sword open list={lid} {sl.get('x')}|{sl.get('y')} "
                        f"clearing_in_flight lands_in={int(lands - time.time())}s",
                        flush=True,
                    )
                    continue
                if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                    sl["active"] = False
                    key = row_key(sl)
                    old = queue.get(key) if isinstance(queue.get(key), dict) else {}
                    queue[key] = {
                        "list_id": lid,
                        "queued_at": float(old.get("queued_at") or time.time()),
                        "attempted_at": float(old.get("attempted_at") or 0),
                        "planned": bool(old.get("planned")),
                        "was_active": True,
                    }
                    state.setdefault("closed", {})[key] = {
                        "reason": "sword",
                        "at": time.time(),
                        "color": slot_color(sl),
                    }
                    summary["closed"].append(f"oasis_sword {lid} {sl.get('x')}|{sl.get('y')}")
                    print(
                        f"farm manager closed oasis sword list={lid} {sl.get('x')}|{sl.get('y')} "
                        f"color={slot_color(sl)} queued_clear=1",
                        flush=True,
                    )
                else:
                    summary["errors"].append(f"oasis_sword:{lid}:{sl.get('x')}|{sl.get('y')}")
        except Exception as exc:
            summary["errors"].append(f"oasis_sword:{type(exc).__name__}")


        # Holding lists must have no active rows, or Start all is skipped entirely.
        for sl in slots or []:
            if not sl.get("active") or disabled_row(sl):
                continue
            lid = str(sl.get("list_id"))
            fl = info.get(lid) or {}
            if kinds.get(lid) != "holding" and not is_holding_list_name(fl.get("name")):
                continue
            if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                sl["active"] = False
                summary["closed"].append(f"holding {lid} {sl.get('x')}|{sl.get('y')}")
                print(
                    f"farm manager closed holding row list={lid} {sl.get('x')}|{sl.get('y')} "
                    f"name={fl.get('name')}",
                    flush=True,
                )
            else:
                summary["errors"].append(f"holding_close:{lid}:{sl.get('x')}|{sl.get('y')}")

        # Oasis send coverage: every active oasis row must fit in troops available
        # for the next Start all. Close the farthest rows that do not fit.
        try:
            now_cov = time.time()
            started = []
            for fl in lists or []:
                raw = fl.get("last_started")
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    continue
                if val > 1e12:
                    val /= 1000.0
                if val > 0:
                    started.append(val)
            if started:
                nxt = max(started) + 600.0
                horizon = now_cov if nxt <= now_cov else nxt
            else:
                horizon = now_cov + 600.0
            by_vid: dict[int, list[dict]] = {}
            for sl in slots or []:
                if disabled_row(sl):
                    continue
                lid = str(sl.get("list_id"))
                if kinds.get(lid) != "oasis":
                    continue
                vid = village_of(lid)
                if vid is None:
                    continue
                by_vid.setdefault(vid, []).append(sl)
            for vid, rows in by_vid.items():
                supply = troop_ledger.village_supply(vid) or {}
                home = troop_ledger.clean(supply.get("home") or {})
                if not home and not supply:
                    continue
                avail = dict(home)
                for u, n in returning_before(vid, horizon, now_cov).items():
                    avail[u] = avail.get(u, 0) + int(n or 0)
                active = [sl for sl in rows if sl.get("active")]
                _keep, close = oasis_send_coverage(active, avail)
                for sl in close:
                    lid = str(sl.get("list_id"))
                    if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                        sl["active"] = False
                        key = row_key(sl)
                        state.setdefault("closed", {})[key] = {"reason": "oasis_coverage", "at": now_cov}
                        summary["closed"].append(f"oasis_coverage {lid} {sl.get('x')}|{sl.get('y')}")
                        print(
                            f"farm manager closed oasis coverage list={lid} {sl.get('x')}|{sl.get('y')} "
                            f"distance={sl.get('distance')} home={home}",
                            flush=True,
                        )
                    else:
                        summary["errors"].append(f"oasis_coverage:{lid}")
                # Reopen coverage-closed rows only when they fit, and only by queueing a clearing wave.
                remain = dict(avail)
                for sl in _keep:
                    for u, n in _troops(sl).items():
                        remain[u] = remain.get(u, 0) - n
                closed_cov = []
                for sl in rows:
                    if sl.get("active"):
                        continue
                    key = row_key(sl)
                    if ((state.get("closed") or {}).get(key) or {}).get("reason") != "oasis_coverage":
                        continue
                    closed_cov.append(sl)
                closed_cov.sort(key=lambda sl: float(sl.get("distance") or 0))
                queue = state.setdefault("clear_queue", {})
                for sl in closed_cov:
                    need = _troops(sl)
                    if not need or not all(remain.get(u, 0) >= n for u, n in need.items()):
                        continue
                    for u, n in need.items():
                        remain[u] = remain.get(u, 0) - n
                    key = row_key(sl)
                    state.setdefault("closed", {})[key] = {"reason": "clear_pending", "at": now_cov}
                    queue[key] = {
                        "list_id": str(sl.get("list_id")),
                        "queued_at": now_cov,
                        "attempted_at": 0,
                        "planned": True,
                        "was_active": False,
                    }
                    print(
                        f"farm manager queued oasis coverage reopen list={sl.get('list_id')} "
                        f"{sl.get('x')}|{sl.get('y')}",
                        flush=True,
                    )
        except Exception as exc:
            summary["errors"].append(f"oasis_coverage:{type(exc).__name__}")

        # 1. Ownership-change banner.
        try:
            entries = parse_ownership_notice(flmod.read_ownership_notice(page))
        except Exception as exc:
            entries = []
            summary["errors"].append(f"notice:{type(exc).__name__}")
        notice_xy = {}
        for e in entries:
            if e.get("x") is None or e.get("y") is None:
                continue
            notice_xy[(int(e["x"]), int(e["y"]))] = e

        policy = None
        try:
            policy = load_policy()
        except Exception as exc:
            summary["errors"].append(f"policy:{type(exc).__name__}")

        def owner_is_natar(sl) -> bool:
            xy = _xy(sl)
            if xy in notice_xy and _is_natar_label(notice_xy[xy].get("name") or notice_xy[xy].get("label")):
                return True
            name = " ".join(str(sl.get(k) or "") for k in ("target_name", "player_name", "village_name"))
            if _is_natar_label(name) or "natars" in name.lower():
                return True
            if policy is not None and xy is not None:
                o = policy.owner(xy[0], xy[1], sl.get("target_id")) or {}
                pid = o.get("player_id")
                pname = str(o.get("player_name") or "").lower()
                if pid == 1 or pname in NATAR_NAMES:
                    return True
            return False

        for sl in list(slots or []):
            if disabled_row(sl):
                continue
            xy = _xy(sl)
            if xy is None or xy not in notice_xy:
                continue
            lid, sid = sl.get("list_id"), sl.get("slot_id")
            if owner_is_natar(sl):
                if not sl.get("active"):
                    if flmod.activate_slot(page, int(lid), sid):
                        sl["active"] = True
                        state.get("ownership", {}).pop(row_key(sl), None)
                        summary["opened"].append(f"natar {lid} {xy[0]}|{xy[1]}")
                        print(f"farm manager reactivated Natar dead farm list={lid} {xy[0]}|{xy[1]}", flush=True)
                    else:
                        summary["errors"].append(f"natar_open:{lid}:{xy}")
                else:
                    state.get("ownership", {}).pop(row_key(sl), None)
                continue
            if _delete(page, int(lid), sid):
                sl["manager_deleted"] = True
                summary["deleted"].append(f"ownership {lid} {xy[0]}|{xy[1]}")
                print(f"farm manager deleted ownership-change row list={lid} {xy[0]}|{xy[1]}", flush=True)
            else:
                summary["errors"].append(f"ownership_delete:{lid}:{xy}")
        slots[:] = [s for s in slots if not s.get("manager_deleted")]

        # 2. Admission removals that older passes left behind (locked players, ASI).
        if policy is not None:
            for sl in list(slots or []):
                if disabled_row(sl):
                    continue
                try:
                    dec = policy.slot(sl, "keep")
                except Exception:
                    continue
                if not dec.blocked or dec.reason in ("natars_excluded",):
                    continue
                if dec.disposition == "observation":
                    continue
                if dec.reason not in ("living_player_locked", "own_alliance_asi", "conquered_active_owner", "excluded_alliance", "excluded_player"):
                    continue
                lid, sid = sl.get("list_id"), sl.get("slot_id")
                if _delete(page, int(lid), sid):
                    sl["manager_deleted"] = True
                    summary["deleted"].append(f"{dec.reason} {lid} {sl.get('x')}|{sl.get('y')}")
                    print(f"farm manager deleted list={lid} {sl.get('x')}|{sl.get('y')} reason={dec.reason}", flush=True)
            slots[:] = [s for s in slots if not s.get("manager_deleted")]

        # 3. Duplicates across lists: keep higher efficiency.
        groups: dict[tuple[int, int], list[dict]] = {}
        for sl in slots or []:
            xy = _xy(sl)
            if xy is None or disabled_row(sl):
                continue
            groups.setdefault(xy, []).append(sl)

        def eff(sl) -> float:
            vid = village_of(sl.get("list_id"))
            supply = troop_ledger.village_supply(vid) if vid else None
            tribe = (supply or {}).get("tribe")
            try:
                return float(row_efficiency(sl, tribe=tribe))
            except Exception:
                return 0.0

        for xy, rows in groups.items():
            if len(rows) < 2:
                continue
            keep = choose_duplicate_keep(rows, eff)
            for sl in rows:
                if sl is keep:
                    continue
                lid, sid = sl.get("list_id"), sl.get("slot_id")
                if _delete(page, int(lid), sid):
                    sl["manager_deleted"] = True
                    summary["deleted"].append(f"duplicate {lid} {xy[0]}|{xy[1]}")
                    print(
                        f"farm manager deleted duplicate list={lid} {xy[0]}|{xy[1]} kept={keep.get('list_id')}",
                        flush=True,
                    )
        slots[:] = [s for s in slots if not s.get("manager_deleted")]

        # 4. Waiting rows whose wall and residence/palace are gone leave waiting.
        _release_waiting(page, lists, slots, info, summary, move_slot_via_edit, disabled_row)

        # 5. Low-efficiency rows move with the Edit dropdown, then whole lists are
        # opened or closed from the owned-troop budget. No per-row shortage closes.
        try:
            ledgers = troop_ledger.load_ledgers()
        except Exception as exc:
            ledgers = {}
            summary["errors"].append(f"ledgers:{type(exc).__name__}")
        try:
            from travian.modules.farm_tier import plan_village_tiers, atomic_move_slot
            from travian.config import SERVER as _SERVER
            from travian.modules import dead_farm_map as _df_map
            hauls, lootable = {}, {}
            try:
                from travian.modules.farm_tier import load_efficiency_intel
                hauls, lootable = load_efficiency_intel(_df_map.DEFAULT_DB_PATH, str(_SERVER).rstrip("/"), now=time.time())
            except Exception:
                pass
            low_lid = {}
            for lid, fl in info.items():
                if is_low_efficiency_list_name(fl.get("name")) and fl.get("village_id") is not None:
                    low_lid[int(fl["village_id"])] = int(lid)
            for vid, led in (ledgers or {}).items():
                if int(vid) in DISABLED_VILLAGES:
                    continue
                try:
                    plan = plan_village_tiers(
                        int(vid), led, lists, slots, kinds, state,
                        tribe=getattr(led, "tribe", None),
                        raid_hauls=hauls, target_lootable=lootable,
                        disabled_lids=disabled,
                    )
                except Exception as exc:
                    summary["errors"].append(f"tier_plan:{vid}:{type(exc).__name__}")
                    continue
                dest = low_lid.get(int(vid))
                if dest is None:
                    continue
                for mv in list(plan.moves or [])[:12]:
                    if str(mv.from_list_id) == str(dest):
                        continue
                    res = atomic_move_slot(
                        page,
                        from_list_id=mv.from_list_id,
                        from_list_name=mv.from_list_name,
                        to_list_id=dest,
                        to_list_name=mv.to_list_name,
                        slot=mv.slot,
                        target_active=mv.target_active,
                    )
                    if res.get("moved"):
                        mv.slot["list_id"] = str(dest)
                        summary["moved"].append(f"{mv.slot.get('x')}|{mv.slot.get('y')}")
                        print(
                            f"farm manager moved {mv.from_list_name}->auto-tier-low "
                            f"{mv.slot.get('x')}|{mv.slot.get('y')}",
                            flush=True,
                        )
        except Exception as exc:
            summary["errors"].append(f"tier_moves:{type(exc).__name__}")

        rows_by_list = {}
        for sl in slots or []:
            rows_by_list.setdefault(str(sl.get("list_id")), []).append(sl)
        by_village = {}
        for lid, fl in info.items():
            vid = village_of(lid)
            if vid is None or vid in DISABLED_VILLAGES or lid in disabled:
                continue
            if kinds.get(lid) != "farm":
                continue
            if is_holding_list_name(fl.get("name")):
                continue
            by_village.setdefault(vid, []).append(lid)

        for vid, lids in by_village.items():
            lids.sort(key=lambda lid: (
                1 if is_low_efficiency_list_name((info.get(lid) or {}).get("name")) else 0,
                int((info.get(lid) or {}).get("sortIndex") or 0),
            ))
            supply = troop_ledger.village_supply(vid) or {}
            budget = troop_ledger.clean(supply.get("total") or {})
            for sl in slots or []:
                if village_of(sl.get("list_id")) != vid:
                    continue
                if kinds.get(str(sl.get("list_id"))) != "oasis" or not sl.get("active"):
                    continue
                for unit, count in _troops(sl).items():
                    budget[unit] = max(0, int(budget.get(unit, 0)) - int(count or 0))
            decision = plan_lists_by_troops(rows_by_list, lids, budget)
            for lid, action in decision.items():
                for sl in rows_by_list.get(lid) or []:
                    if action == "open" and not sl.get("active"):
                        if flmod.activate_slot(page, int(lid), sl.get("slot_id")):
                            sl["active"] = True
                            summary["opened"].append(f"{lid} {sl.get('x')}|{sl.get('y')}")
                    elif action == "close" and sl.get("active"):
                        if flmod.deactivate_slot(page, int(lid), sl.get("slot_id")):
                            sl["active"] = False
                            summary["closed"].append(f"{lid} {sl.get('x')}|{sl.get('y')}")

        # Attack floor: a low-attack unit is never left at 1.
        from travian.modules.troop_gateway import unit_attack_floor
        for sl in slots or []:
            if disabled_row(sl) or not sl.get("active"):
                continue
            vid = village_of(sl.get("list_id"))
            supply = troop_ledger.village_supply(vid) if vid else None
            tribe = (supply or {}).get("tribe")
            cur = _troops(sl)
            fixed = dict(cur)
            changed = False
            for unit, count in cur.items():
                floor = unit_attack_floor(tribe, unit)
                if count < floor:
                    fixed[unit] = floor
                    changed = True
            if not changed:
                continue
            try:
                from travian.modules.farm_list_ui import edit_slot_troops_ui
                from travian.modules import troop_gateway
                with troop_gateway.write_reason("manager_attack_floor"):
                    ok, why = edit_slot_troops_ui(page, int(sl.get("list_id")), sl.get("slot_id"), target_map=fixed)
            except Exception as exc:
                ok, why = False, type(exc).__name__
            if ok:
                sl["troops"] = fixed
            else:
                summary["errors"].append(f"floor:{sl.get('list_id')}:{why}")

        # 6. Full-bag upsize within owned troops.
        for sl in slots or []:
            if disabled_row(sl) or not sl.get("active"):
                continue
            lid = str(sl.get("list_id"))
            if kinds.get(lid) != "farm":
                continue
            if not full_bag(sl):
                continue
            vid = village_of(lid)
            supply = troop_ledger.village_supply(vid) if vid else None
            if not supply:
                continue
            owned = troop_ledger.clean(supply.get("total") or {})
            home = troop_ledger.clean(supply.get("home") or {})
            if not any(int(v or 0) > 0 for v in home.values()):
                continue
            cur = _troops(sl)
            new = upsized_troops(cur, owned, supply.get("tribe"))
            if not new:
                continue
            try:
                from travian.modules.farm_list_ui import edit_slot_troops_ui
                from travian.modules import troop_gateway
                with troop_gateway.write_reason("manager_full_bag_upsize"):
                    ok, why = edit_slot_troops_ui(page, int(lid), sl.get("slot_id"), target_map=new)
            except Exception as exc:
                ok, why = False, type(exc).__name__
            if ok:
                sl["troops"] = new
                summary["upsized"].append(f"{lid} {sl.get('x')}|{sl.get('y')} {cur}->{new}")
                print(f"farm manager upsized full-bag list={lid} {sl.get('x')}|{sl.get('y')} {cur}->{new}", flush=True)
            else:
                summary["errors"].append(f"upsize:{lid}:{why}")

    print(
        f"farm manager deleted={len(summary['deleted'])} moved={len(summary['moved'])} "
        f"opened={len(summary['opened'])} closed={len(summary['closed'])} upsized={len(summary['upsized'])} "
        f"errors={summary['errors'][:6]}",
        flush=True,
    )
    return summary


def _release_waiting(page, lists, slots, info, summary, move_fn, disabled_row) -> None:
    import sqlite3
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH

    waiting_lists = {
        str(fl.get("id")): fl for fl in lists or []
        if "waiting" in str(fl.get("name") or "").lower()
    }
    if not waiting_lists:
        return
    try:
        db = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
    except Exception:
        return
    try:
        for sl in list(slots or []):
            lid = str(sl.get("list_id"))
            if lid not in waiting_lists or disabled_row(sl):
                continue
            xy = _xy(sl)
            if xy is None:
                continue
            row = db.execute(
                "SELECT wall_level, residence_level, palace_level FROM dead_farm_targets WHERE x=? AND y=?",
                xy,
            ).fetchone()
            if row is None:
                continue
            wall, res, pal = row["wall_level"], row["residence_level"], row["palace_level"]
            if wall is None or int(wall) != 0:
                continue
            if res is None and pal is None:
                continue
            if int(res or 0) != 0 or int(pal or 0) != 0:
                continue
            vid = (waiting_lists[lid] or {}).get("village_id")
            dest = None
            for fl in lists or []:
                if fl.get("village_id") == vid and str(fl.get("name") or "") in ("auto-dead-1-10", "dead"):
                    dest = fl
                    if str(fl.get("name")) == "auto-dead-1-10":
                        break
            if dest is None:
                continue
            ok, why = move_fn(page, int(lid), sl.get("slot_id"), int(dest["id"]))
            if ok:
                sl["list_id"] = str(dest["id"])
                summary["moved"].append(f"waiting {xy[0]}|{xy[1]} -> {dest.get('name')}")
                print(f"farm manager moved demolished waiting {xy[0]}|{xy[1]} -> {dest.get('name')}#{dest['id']}", flush=True)
            else:
                summary["errors"].append(f"waiting_move:{xy}:{why}")
    finally:
        db.close()


def oasis_sword_violations(farm_lists: list[dict], state: dict | None = None, now: float | None = None) -> list[dict]:
    """Active oasis rows with a red/yellow last raid and no clearing wave still in flight."""
    from travian.modules.farm_rules import outbound_clearing_wave, row_key
    now = time.time() if now is None else float(now)
    bad = []
    for fl in farm_lists or []:
        name = str(fl.get("name") or "")
        low = name.lower()
        oasis = "oasis" in low or "brick" in low or low == "wood-crop"
        if not oasis:
            continue
        for slot in fl.get("slots") or []:
            if not slot.get("isActive"):
                continue
            icon = (slot.get("lastRaid") or {}).get("icon")
            try:
                icon = int(icon)
            except (TypeError, ValueError):
                continue
            if icon in (2, 3):
                target = slot.get("target") or {}
                if state is not None and target.get("x") is not None:
                    probe = {"list_id": fl.get("id"), "x": target.get("x"), "y": target.get("y")}
                    wave = outbound_clearing_wave(state, row_key(probe), now)
                    if wave and now < float(wave.get("lands_at") or 0):
                        continue
                bad.append({
                    "list_id": fl.get("id"),
                    "list_name": name,
                    "x": target.get("x"),
                    "y": target.get("y"),
                    "icon": icon,
                })
    return bad
