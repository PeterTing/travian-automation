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


def is_enforced() -> bool:
    return bool(_ENFORCE)


def is_finder_role() -> bool:
    return bool(_ENFORCE) and current_role() == "finder"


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
    caller = "-"
    try:
        import sys as _sys
        f = _sys._getframe(1)
        # Skip the gateway wrappers so the log names the code that wanted to write.
        while f is not None and f.f_code.co_name in ("wrapper", "wrapped", "writer_allowed"):
            f = f.f_back
        if f is not None and f.f_back is not None:
            caller = f"{f.f_back.f_code.co_name}>{f.f_code.co_name}"
    except Exception:
        pass
    print(
        f"farm manager refused write action={action} role={role_name or '-'} list={list_name or '-'} caller={caller}",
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


RETURN_HORIZON_BUFFER_SECONDS = 90.0
RETURN_SAFETY_FACTOR = 0.85


def compute_next_round_budget(
    home_budget: dict[str, int],
    returning: dict[str, int],
    total_budget: dict[str, int],
    *,
    safety_factor: float = RETURN_SAFETY_FACTOR,
) -> dict[str, int] | None:
    """Actual troops expected home at Start all: live home + conservative returning waves."""
    if not home_budget and not returning:
        return None
    out = {u: int(n or 0) for u, n in (home_budget or {}).items()}
    for u, n in (returning or {}).items():
        safe_ret = int(int(n or 0) * float(safety_factor))
        if safe_ret <= 0:
            continue
        cap = int((total_budget or {}).get(u, 0))
        val = out.get(u, 0) + safe_ret
        out[u] = min(cap, val) if cap > 0 else val
    return out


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


MAX_WHOLE_LIST_TOGGLES_PER_PASS = 2
COVERAGE_REOPEN_MIN_AGE = 30 * 60
MAX_UPSIZES_PER_PASS = 24
MAX_PLANNED_CLEARS_PER_VILLAGE = 6
MAX_UNIT_CONVERSIONS_PER_PASS = 16
MAX_ADMITS_PER_PASS = 10


def _safe_checkpoint(label: str) -> None:
    try:
        from travian import browser_scheduler
        browser_scheduler.checkpoint(label)
    except Exception:
        pass


def row_waves_in_flight(
    slot: dict,
    tribe: int | None = None,
    *,
    gap_seconds: float = 600.0,
    world_speed: float = 1.0,
    art_factor: float = 1.0,
    ts_level: int = 0,
) -> int:
    """How many waves of this row are simultaneously in flight at steady state."""
    import math
    from travian.modules.dead_farm_combat import get_unit_stats
    from travian.modules.farm_rules import one_way_seconds
    from travian.modules.troop_ledger import distance_of

    troops = _troops(slot)
    dist = float(distance_of(slot))
    if not math.isfinite(dist) or dist <= 0:
        return 1
    speeds = []
    for u in troops:
        st = None
        if tribe:
            try:
                st = get_unit_stats(int(tribe), str(u))
            except Exception:
                st = None
        spd = float((st or {}).get("speed") or 7.0)
        if spd > 0:
            speeds.append(spd)
    slowest = min(speeds) if speeds else 7.0
    try:
        one_way_s = float(one_way_seconds(dist, slowest, world_speed, art_factor, ts_level) or 0.0)
    except Exception:
        one_way_s = 0.0
    if one_way_s <= 0:
        one_way_s = (dist / max(1.0, slowest * max(0.5, float(world_speed)))) * 3600.0
    round_trip_s = 2.0 * one_way_s
    return max(1, int(math.ceil(round_trip_s / max(60.0, float(gap_seconds)))))


def row_steady_demand(
    slot: dict,
    tribe: int | None = None,
    *,
    gap_seconds: float = 600.0,
    world_speed: float = 1.0,
    art_factor: float = 1.0,
    ts_level: int = 0,
) -> dict[str, int]:
    """Steady-state troop demand for one row: per-round troops * waves simultaneously in flight."""
    troops = _troops(slot)
    if not troops:
        return {}
    waves = row_waves_in_flight(
        slot,
        tribe,
        gap_seconds=gap_seconds,
        world_speed=world_speed,
        art_factor=art_factor,
        ts_level=ts_level,
    )
    return {u: int(n) * waves for u, n in troops.items()}


def plan_unified_village_budget(
    farm_lists_rows: dict[str, list[dict]],
    active_oasis_rows: list[dict],
    *,
    eff_by_list: dict[str, float],
    eff_by_oasis: dict[str, float],
    steady_demand_fn,
    total_budget: dict[str, int],
    next_round_budget: dict[str, int] | None = None,
    low_list_ids: set[str] | None = None,
    reserve_oasis_first: bool = False,
) -> dict[str, Any]:
    """Rank non-oasis farm lists and active oasis rows on ONE unified efficiency scale.

    - High-efficiency dead-farm lists rank ahead of lower-efficiency oasis rows.
    - Troop shortages close from the lowest-efficiency end, which can be oasis rows
      or whole non-oasis farm lists (never mixing active/inactive rows in a non-oasis list).
    - Every kept active oasis row and open farm list fits BOTH steady-state owned troops
      (accounting for waves in flight) AND next_round_budget (home + returning before
      next Start all) when provided, so Start all sends every active oasis row with
      near-zero refusals.
    """
    from travian.modules.farm_rules import row_key
    low_ids = set(low_list_ids or set())
    items: list[dict[str, Any]] = []

    for lid, rows in (farm_lists_rows or {}).items():
        if not rows:
            continue
        steady_cost: dict[str, int] = {}
        round_cost: dict[str, int] = {}
        for r in rows:
            for u, n in (steady_demand_fn(r) or {}).items():
                steady_cost[u] = steady_cost.get(u, 0) + int(n or 0)
            for u, n in _troops(r).items():
                round_cost[u] = round_cost.get(u, 0) + int(n or 0)
        items.append({
            "kind": "farm_list",
            "id": str(lid),
            "eff": float(eff_by_list.get(str(lid), 0.0)),
            "is_low": 1 if str(lid) in low_ids else 0,
            "dist": 0.0,
            "steady": steady_cost,
            "round": round_cost,
            "was_closed": all(not r.get("active") for r in rows),
        })

    for sl in active_oasis_rows or []:
        k = row_key(sl)
        items.append({
            "kind": "oasis_row",
            "id": k,
            "slot": sl,
            "eff": float(eff_by_oasis.get(k, 0.0)),
            "is_low": 0,
            "dist": float(sl.get("distance") or 0.0),
            "steady": dict(steady_demand_fn(sl) or {}),
            "round": _troops(sl),
        })

    if reserve_oasis_first:
        items.sort(key=lambda it: (0 if it["kind"] == "oasis_row" else 1, -it["eff"], it["is_low"], it["dist"], it["id"]))
    else:
        items.sort(key=lambda it: (-it["eff"], it["is_low"], it["dist"], it["id"]))

    rem_steady = {u: int(n or 0) for u, n in (total_budget or {}).items()}
    rem_round = None if next_round_budget is None else {u: int(n or 0) for u, n in next_round_budget.items()}

    farm_decisions: dict[str, str] = {}
    oasis_keep: list[dict] = []
    oasis_close: list[dict] = []

    for it in items:
        steady_need = it["steady"]
        round_need = it["round"]
        if rem_round is not None:
            # Home + returning before next Start all already reflects all troops in flight.
            # Gate on real next-round capacity (and owned total >= 1 wave) so inflated
            # theoretical steady-state estimates never close lists while troops sit idle at home.
            fits = (
                all(rem_round.get(u, 0) >= n for u, n in round_need.items())
                and all(int((total_budget or {}).get(u, 0)) >= n for u, n in round_need.items())
            )
        else:
            fits = all(rem_steady.get(u, 0) >= n for u, n in steady_need.items())

        if it["kind"] == "farm_list":
            # Never block a unit type for later lists: skip only lists that don't fit,
            # and greedily open smaller later lists that do fit.
            if fits:
                farm_decisions[it["id"]] = "open"
                for u, n in steady_need.items():
                    rem_steady[u] = max(0, rem_steady.get(u, 0) - n)
                if rem_round is not None:
                    for u, n in round_need.items():
                        rem_round[u] = rem_round.get(u, 0) - n
            else:
                farm_decisions[it["id"]] = "close"
        else:
            if fits:
                oasis_keep.append(it["slot"])
                for u, n in steady_need.items():
                    rem_steady[u] = max(0, rem_steady.get(u, 0) - n)
                if rem_round is not None:
                    for u, n in round_need.items():
                        rem_round[u] = rem_round.get(u, 0) - n
            else:
                oasis_close.append(it["slot"])

    return {
        "farm_decisions": farm_decisions,
        "oasis_keep": oasis_keep,
        "oasis_close": oasis_close,
        "remaining_steady": rem_steady,
        "remaining_round": rem_round,
        "ranked_items": [(it["kind"], it["id"], round(it["eff"], 2)) for it in items],
    }


def choose_duplicate_keep(rows: list[dict], efficiency) -> dict:
    """Keep the duplicate with the highest efficiency."""
    return max(rows, key=lambda r: (float(efficiency(r) or 0), 1 if r.get("active") else 0))


def _is_natar_target(player_id: Any, player_name: Any) -> bool:
    """True only for actual Natars ownership (never conquered former-Natar villages)."""
    try:
        if player_id is not None and int(player_id) == 1:
            return True
    except (TypeError, ValueError):
        pass
    return _is_natar_label(player_name)


def full_bag(slot: dict) -> bool:
    haul = slot.get("last_raid_haul")
    cap = slot.get("last_raid_booty_max")
    try:
        haul = float(haul) if haul is not None else None
        cap = float(cap) if cap is not None else 0
    except (TypeError, ValueError):
        return False
    return haul is not None and cap > 0 and haul >= cap * 0.95


def select_upsize_candidates(
    slots: list[dict],
    kinds: dict[str, str],
    village_of,
    disabled_row,
    limit: int = MAX_UPSIZES_PER_PASS,
) -> list[dict]:
    """Round-robin active full-bag non-oasis rows across villages so no village starves."""
    by_vid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if disabled_row(sl) or not sl.get("active"):
            continue
        lid = str(sl.get("list_id"))
        if kinds.get(lid) != "farm":
            continue
        if not full_bag(sl):
            continue
        vid = village_of(lid)
        if vid is None:
            continue
        by_vid.setdefault(int(vid), []).append(sl)
    for rows in by_vid.values():
        rows.sort(
            key=lambda r: (
                -float(r.get("last_raid_booty_max") or 0),
                sum(_troops(r).values()),
                str(r.get("list_id") or ""),
                str(r.get("slot_id") or ""),
            )
        )
    out: list[dict] = []
    vids = sorted(by_vid)
    idx = 0
    while len(out) < limit and vids:
        next_vids = []
        for vid in vids:
            rows = by_vid[vid]
            if idx < len(rows):
                out.append(rows[idx])
                if len(out) >= limit:
                    break
                if idx + 1 < len(rows):
                    next_vids.append(vid)
        vids = next_vids
        idx += 1
    return out


def _read_back_slot_active(page, slot_id) -> bool | None:
    """Read a slot's live active/disabled state from the DOM when page supports locators."""
    if page is None or not hasattr(page, "locator") or slot_id is None:
        return None
    try:
        row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
        if row.count() == 0:
            return None
        cls = (row.first.get_attribute("class") or "").split()
        return "disabled" not in cls
    except Exception:
        return None


def _apply_whole_list_state(
    page,
    lid: str,
    rows: list[dict],
    action: str,
    summary: dict,
    flmod,
    *,
    state: dict | None = None,
) -> bool:
    """Converge every row of one farm list to open or close without mid-list pauses, then verify by read-back."""
    want_active = action == "open"
    if not rows:
        return True
    if page is not None and hasattr(flmod, "_ensure_farm_list_expanded"):
        try:
            flmod._ensure_farm_list_expanded(page, int(lid))
        except Exception:
            pass

    # Bypass per-row @_scheduled_ui_operation checkpointing inside a single whole-list
    # convergence so one list is never paused half-open / half-closed.
    _act_fn = getattr(flmod.activate_slot, "__wrapped__", flmod.activate_slot)
    _deact_fn = getattr(flmod.deactivate_slot, "__wrapped__", flmod.deactivate_slot)

    def _toggle_row(sl: dict) -> bool:
        sid = sl.get("slot_id")
        if sid is None:
            return False
        if want_active:
            return bool(_act_fn(page, int(lid), sid))
        return bool(_deact_fn(page, int(lid), sid))

    for sl in rows:
        if bool(sl.get("active")) == want_active:
            continue
        if _toggle_row(sl):
            sl["active"] = want_active
            key = "opened" if want_active else "closed"
            summary[key].append(f"{lid} {sl.get('x')}|{sl.get('y')}")

    # Read-back verification + single retry for any straggler so the list never stays mixed.
    converged = True
    for sl in rows:
        sid = sl.get("slot_id")
        live = _read_back_slot_active(page, sid)
        actual = live if live is not None else bool(sl.get("active"))
        if actual == want_active:
            sl["active"] = want_active
            continue
        # Scroll into DOM if virtualized and retry once.
        try:
            from travian.modules.farm_list_ui import scroll_slot_into_dom
            if page is not None and hasattr(page, "locator"):
                scroll_slot_into_dom(page, int(lid), sid)
        except Exception:
            pass
        if _toggle_row(sl):
            live2 = _read_back_slot_active(page, sid)
            actual2 = live2 if live2 is not None else want_active
            if actual2 == want_active:
                sl["active"] = want_active
                key = "opened" if want_active else "closed"
                summary[key].append(f"{lid} {sl.get('x')}|{sl.get('y')}")
                continue
        sl["active"] = actual
        converged = False
        summary["errors"].append(f"whole_list_{action}:{lid}:{sl.get('x')}|{sl.get('y')}")

    if isinstance(state, dict):
        closed_lists = state.setdefault("closed_lists", {})
        if action == "close":
            try:
                from travian.modules.farm_tier import SHORTAGE_CLOSE_REASON
                reason = SHORTAGE_CLOSE_REASON
            except Exception:
                reason = "shortage"
            closed_lists[str(lid)] = {"reason": reason, "at": time.time()}
        elif action == "open":
            closed_lists.pop(str(lid), None)
    return converged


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


def plan_unit_conversions_for_shortage(
    *,
    tribe: int | None,
    closed_list_ids: list[str],
    rows_by_list: dict[str, list[dict]],
    remaining_round: dict[str, int],
    remaining_steady: dict[str, int],
    steady_demand_fn,
    max_rows: int = MAX_UNIT_CONVERSIONS_PER_PASS,
) -> tuple[list[tuple[str, dict, dict[str, int]]], list[str]]:
    """Convert rows of shortage-closed non-oasis lists from a scarce unit to an abundant compatible raid unit.

    Example: 10-Roman-3C has t3=105 and t5=8818, so #1743 (all t3) and #2234 (5 t3 rows) stay closed.
    Converting those t3 rows to t5 (2x carry, 2x speed, attack 120 >= 70) lets both lists open within budget.
    Returns (row_edits, converted_list_ids) where row_edits is [(list_id, slot, new_troops), ...].
    """
    import math
    if not tribe or not closed_list_ids:
        return [], []
    try:
        from travian.modules.dead_farm_combat import TRIBE_UNITS
        from travian.modules.troop_gateway import unit_attack_floor
    except Exception:
        return [], []
    t_units = TRIBE_UNITS.get(int(tribe))
    if not t_units:
        return [], []

    rem_r = {u: max(0, int(v)) for u, v in (remaining_round or {}).items()}
    rem_s = {u: max(0, int(v)) for u, v in (remaining_steady or {}).items()}
    edits: list[tuple[str, dict, dict[str, int]]] = []
    converted_lists: list[str] = []
    budget_left = max(0, int(max_rows))

    for lid in closed_list_ids:
        if budget_left <= 0:
            break
        rows = rows_by_list.get(lid) or []
        if not rows:
            continue
        # Find units short for this list
        list_round: dict[str, int] = {}
        list_steady: dict[str, int] = {}
        for sl in rows:
            for u, n in _troops(sl).items():
                list_round[u] = list_round.get(u, 0) + n
            for u, n in (steady_demand_fn(sl) or {}).items():
                list_steady[u] = list_steady.get(u, 0) + n
        scarce = {
            u for u in set(list_round) | set(list_steady)
            if list_round.get(u, 0) > rem_r.get(u, 0) or list_steady.get(u, 0) > rem_s.get(u, 0)
        }
        if not scarce:
            continue
        rows_to_convert = [sl for sl in rows if any(u in scarce for u in _troops(sl))]
        if not rows_to_convert or len(rows_to_convert) > budget_left:
            continue

        # Candidate replacement raiding units: non-scout, carry > 0, prefer higher speed & attack >= 60
        candidates = [
            u for u, st in t_units.items()
            if u not in scarce
            and st.get("category") in ("cavalry", "infantry")
            and int(st.get("carry") or 0) > 0
            and float(st.get("attack") or 0) >= 60.0
            and rem_r.get(u, 0) > 0
            and rem_s.get(u, 0) > 0
        ]
        if not candidates:
            continue
        candidates.sort(
            key=lambda u: (
                float(t_units[u].get("speed") or 0) * int(t_units[u].get("carry") or 0),
                rem_r.get(u, 0),
            ),
            reverse=True,
        )

        chosen_edits = None
        chosen_round = None
        chosen_steady = None
        for u_alt in candidates:
            alt_st = t_units[u_alt]
            alt_carry = int(alt_st.get("carry") or 0)
            alt_atk = float(alt_st.get("attack") or 0)
            alt_spd = float(alt_st.get("speed") or 0)
            # Only convert scarce units when u_alt is at least as fast and as strong
            if any(
                alt_atk < float((t_units.get(u) or {}).get("attack") or 0)
                or alt_spd < float((t_units.get(u) or {}).get("speed") or 0)
                for u in scarce
            ):
                continue
            floor_alt = unit_attack_floor(tribe, u_alt)
            trial_edits: list[tuple[str, dict, dict[str, int]]] = []
            trial_round: dict[str, int] = {}
            trial_steady: dict[str, int] = {}
            for sl in rows:
                cur = _troops(sl)
                if any(u in scarce for u in cur):
                    new_t: dict[str, int] = {}
                    for u, n in cur.items():
                        if u in scarce:
                            old_carry = int((t_units.get(u) or {}).get("carry") or 0)
                            if old_carry <= 0:
                                new_n = max(floor_alt, n)
                            else:
                                new_n = max(floor_alt, int(math.ceil((n * old_carry) / float(alt_carry))))
                            new_t[u_alt] = new_t.get(u_alt, 0) + new_n
                        else:
                            new_t[u] = new_t.get(u, 0) + n
                    trial_edits.append((lid, sl, new_t))
                    sim_sl = dict(sl, troops=new_t)
                else:
                    new_t = cur
                    sim_sl = sl
                for u, n in new_t.items():
                    trial_round[u] = trial_round.get(u, 0) + n
                for u, n in (steady_demand_fn(sim_sl) or {}).items():
                    trial_steady[u] = trial_steady.get(u, 0) + n
            if all(trial_round.get(u, 0) <= rem_r.get(u, 0) for u in trial_round) and all(
                trial_steady.get(u, 0) <= rem_s.get(u, 0) for u in trial_steady
            ):
                chosen_edits = trial_edits
                chosen_round = trial_round
                chosen_steady = trial_steady
                break

        if chosen_edits is not None and chosen_round is not None and chosen_steady is not None:
            edits.extend(chosen_edits)
            converted_lists.append(lid)
            budget_left -= len(chosen_edits)
            for u, n in chosen_round.items():
                rem_r[u] = max(0, rem_r.get(u, 0) - n)
            for u, n in chosen_steady.items():
                rem_s[u] = max(0, rem_s.get(u, 0) - n)

    return edits, converted_lists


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
            _cov_live_home: dict[int, dict[str, int]] = {}
            if page is not None:
                try:
                    from travian.modules.troop_snapshot import read_viewdata_home_troops
                    _vh0 = read_viewdata_home_troops(page) or {}
                    if isinstance(_vh0, dict):
                        _cov_live_home = {int(k): troop_ledger.clean(v) for k, v in _vh0.items() if isinstance(v, dict)}
                except Exception:
                    _cov_live_home = {}
            for vid, rows in by_vid.items():
                supply = troop_ledger.village_supply(vid) or {}
                home = dict(_cov_live_home[vid]) if vid in _cov_live_home else troop_ledger.clean(supply.get("home") or {})
                if not home and not supply:
                    continue
                total_cov = troop_ledger.clean(supply.get("total") or {})
                ret_cov = returning_before(vid, max(now_cov, horizon - RETURN_HORIZON_BUFFER_SECONDS), now_cov)
                avail = compute_next_round_budget(home, ret_cov, total_cov) or dict(home)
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
                    _cov = (state.get("closed") or {}).get(key) or {}
                    if _cov.get("reason") != "oasis_coverage":
                        continue
                    # A row closed for coverage is not queued for reopen in the same half hour:
                    # the pass that just closed it for lack of troops re-queued it at once, and
                    # the clearing it needs was never affordable (clear_queue grew to 229).
                    if now_cov - float(_cov.get("at") or 0) < COVERAGE_REOPEN_MIN_AGE:
                        continue
                    closed_cov.append(sl)
                closed_cov.sort(key=lambda sl: float(sl.get("distance") or 0))
                queue = state.setdefault("clear_queue", {})
                cw_map = state.get("clearing_waves") or {}
                vid_lids = {str(sl.get("list_id")) for sl in rows}
                existing_planned = sum(
                    1
                    for k_q, v_q in queue.items()
                    if str((v_q or {}).get("list_id") or str(k_q).split(":", 1)[0]) in vid_lids
                    and not (v_q or {}).get("was_active")
                )
                planned_room = max(0, MAX_PLANNED_CLEARS_PER_VILLAGE - existing_planned)
                for sl in closed_cov:
                    if planned_room <= 0:
                        break
                    key = row_key(sl)
                    if key in queue or key in cw_map:
                        continue
                    need = _troops(sl)
                    if not need or not all(remain.get(u, 0) >= n for u, n in need.items()):
                        continue
                    for u, n in need.items():
                        remain[u] = remain.get(u, 0) - n
                    planned_room -= 1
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
                state.get("ownership", {}).pop(row_key(sl), None)
                if not sl.get("active"):
                    # Never reactivate a single row on a closed non-oasis list; Step 5
                    # opens/closes whole non-oasis lists atomically so lists never stay mixed.
                    _lid_s = str(lid)
                    _is_oasis_l = kinds.get(_lid_s) == "oasis"
                    _list_closed = _lid_s in (state.get("closed_lists") or {})
                    _siblings = [r for r in (slots or []) if str(r.get("list_id")) == _lid_s and r is not sl]
                    _has_inactive_sib = any(not r.get("active") for r in _siblings)
                    if _is_oasis_l or (not _list_closed and not _has_inactive_sib):
                        if flmod.activate_slot(page, int(lid), sid):
                            sl["active"] = True
                            summary["opened"].append(f"natar {lid} {xy[0]}|{xy[1]}")
                            print(f"farm manager reactivated Natar dead farm list={lid} {xy[0]}|{xy[1]}", flush=True)
                        else:
                            summary["errors"].append(f"natar_open:{lid}:{xy}")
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
        by_village: dict[int, list[str]] = {}
        oasis_by_village: dict[int, list[dict]] = {}
        for lid, fl in info.items():
            vid = village_of(lid)
            if vid is None or vid in DISABLED_VILLAGES or lid in disabled:
                continue
            if kinds.get(lid) == "oasis":
                for sl in rows_by_list.get(lid) or []:
                    if sl.get("active"):
                        oasis_by_village.setdefault(vid, []).append(sl)
                by_village.setdefault(vid, [])
                continue
            if kinds.get(lid) != "farm":
                continue
            if is_holding_list_name(fl.get("name")):
                continue
            by_village.setdefault(vid, []).append(lid)

        # Load oasis kill-reward / cache intel for unified efficiency ranking.
        oasis_kill_rewards, oasis_cache_meta = {}, {}
        try:
            from travian.modules.farm_tier import (
                list_efficiency as _list_eff,
                load_oasis_efficiency_intel as _load_oasis_intel,
                oasis_row_efficiency as _oasis_eff,
                row_efficiency as _row_eff,
            )
            from travian.modules import oasis_cache as _oc_mod
            from travian.config import SERVER as _SERVER2
            oasis_kill_rewards, oasis_cache_meta = _load_oasis_intel(
                _oc_mod.DB_PATH, str(_SERVER2).rstrip("/"), now=time.time(),
            )
        except Exception:
            _list_eff = _oasis_eff = _row_eff = None

        from travian.modules.farm_rules import PLAN_GAP_SECONDS as _PLAN_GAP, row_key as _rkey, speed_inputs as _speed_inputs
        try:
            _ws = float(flmod._world_speed())
        except Exception:
            _ws = 1.0

        now_ts = time.time()
        try:
            from travian import schedule as _sched
            _, _next_sa = _sched.start_all_due(now_ts)
            _horizon = max(now_ts + 60.0, float(_next_sa or (now_ts + 600.0)))
        except Exception:
            _horizon = now_ts + 600.0

        village_surplus_steady: dict[int, dict[str, int]] = {}
        village_surplus_home: dict[int, dict[str, int]] = {}
        village_speed_meta: dict[int, tuple[int | None, float, int]] = {}
        planned_list_toggles: list[tuple[int, int, int, int, str, str, int]] = []
        planned_oasis_closes: list[dict] = []
        planned_farm_decisions: dict[str, str] = {}

        # Read fresh per-village home troops directly from the loaded farm-list viewData
        # so Step 5 planning and Step 6 upsize never use stale troop_ledger home snapshots.
        live_home_by_vid: dict[int, dict[str, int]] = {}
        if page is not None:
            try:
                from travian.modules.troop_snapshot import read_viewdata_home_troops
                _vh = read_viewdata_home_troops(page)
                if not _vh:
                    try:
                        flmod.open_farm_lists(page, fresh=True)
                        _vh = read_viewdata_home_troops(page)
                    except Exception:
                        _vh = {}
                if isinstance(_vh, dict):
                    live_home_by_vid = {int(k): troop_ledger.clean(v) for k, v in _vh.items() if isinstance(v, dict)}
            except Exception:
                live_home_by_vid = {}
            print(
                "farm manager live home "
                + " ".join(f"{v}={live_home_by_vid[v]}" for v in sorted(live_home_by_vid)),
                flush=True,
            )

        for vid, lids in by_village.items():
            supply = troop_ledger.village_supply(vid) or {}
            total_budget = troop_ledger.clean(supply.get("total") or {})
            home_budget = dict(live_home_by_vid[vid]) if vid in live_home_by_vid else troop_ledger.clean(supply.get("home") or {})
            tribe = supply.get("tribe")
            try:
                art, ts_lv = _speed_inputs(state, str(vid), now_ts)
            except Exception:
                art, ts_lv = 1.0, 0
            village_speed_meta[vid] = (tribe, art, ts_lv)

            safe_horizon = max(now_ts, _horizon - RETURN_HORIZON_BUFFER_SECONDS)
            ret_next = returning_before(vid, safe_horizon, now_ts)
            # If snapshot has no home data (e.g. unit test with total only), don't choke on empty home.
            use_next_round = compute_next_round_budget(home_budget, ret_next, total_budget)

            eff_by_list: dict[str, float] = {}
            low_ids: set[str] = set()
            for lid in lids:
                if is_low_efficiency_list_name((info.get(lid) or {}).get("name")):
                    low_ids.add(lid)
                rows = rows_by_list.get(lid) or []
                if _list_eff and _row_eff:
                    eff_by_list[lid] = _list_eff(
                        rows,
                        lambda r, _tr=tribe, _a=art, _ts=ts_lv: _row_eff(
                            r, tribe=_tr, raid_hauls=hauls, target_lootable=lootable,
                            world_speed=_ws, art_factor=_a, ts_level=_ts,
                        ),
                    )
                else:
                    eff_by_list[lid] = 0.0 if lid in low_ids else 100.0

            active_oases = oasis_by_village.get(vid) or []
            eff_by_oasis: dict[str, float] = {}
            for sl in active_oases:
                k = _rkey(sl)
                if _oasis_eff:
                    eff_by_oasis[k] = _oasis_eff(
                        sl, tribe=tribe,
                        oasis_kill_rewards=oasis_kill_rewards,
                        oasis_cache_meta=oasis_cache_meta,
                        world_speed=_ws, art_factor=art, ts_level=ts_lv,
                    )
                else:
                    eff_by_oasis[k] = 50.0

            def _demand(sl, _tr=tribe, _a=art, _ts=ts_lv):
                return row_steady_demand(
                    sl, _tr, gap_seconds=float(_PLAN_GAP),
                    world_speed=_ws, art_factor=_a, ts_level=_ts,
                )

            plan_u = plan_unified_village_budget(
                {lid: (rows_by_list.get(lid) or []) for lid in lids},
                active_oases,
                eff_by_list=eff_by_list,
                eff_by_oasis=eff_by_oasis,
                steady_demand_fn=_demand,
                total_budget=total_budget,
                next_round_budget=use_next_round,
                low_list_ids=low_ids,
                reserve_oasis_first=True,
            )
            for _lid, _act in plan_u["farm_decisions"].items():
                planned_farm_decisions[str(_lid)] = _act
            village_surplus_steady[vid] = dict(plan_u["remaining_steady"])
            village_surplus_home[vid] = dict(plan_u["remaining_round"] if plan_u["remaining_round"] is not None else home_budget)

            # Opens follow this village's efficiency ranking, not list ids, so a
            # high-id list such as #2287 is never starved behind lower ids.
            # Rank among this village's farm lists only: counting oasis rows put #2287 behind
            # 57 oasis rows of 09-3C, so it sorted after every other village's lists.
            eff_rank = {
                str(_iid): _pos
                for _pos, _iid in enumerate(
                    _iid for (_kind, _iid, _eff) in (plan_u.get("ranked_items") or []) if _kind == "farm_list"
                )
            }
            for lid, action in plan_u["farm_decisions"].items():
                rows_l = rows_by_list.get(lid) or []
                need_change = any(bool(r.get("active")) != (action == "open") for r in rows_l)
                if not need_change:
                    if isinstance(state, dict) and action == "open":
                        (state.get("closed_lists") or {}).pop(str(lid), None)
                    continue
                is_mixed = (
                    any(r.get("active") for r in rows_l)
                    and any(not r.get("active") for r in rows_l)
                )
                act_cnt = sum(1 for r in rows_l if r.get("active"))
                planned_list_toggles.append((
                    0 if is_mixed else 1, 0 if action == "close" else 1,
                    eff_rank.get(str(lid), len(eff_rank)), -act_cnt, str(lid), action, int(vid),
                ))

            planned_oasis_closes.extend(plan_u["oasis_close"])
            print(
                f"farm manager plan village={vid} home={home_budget} next_round={use_next_round} "
                f"decisions={plan_u['farm_decisions']} oasis_close={len(plan_u['oasis_close'])} "
                f"ranked={plan_u['ranked_items'][:12]}",
                flush=True,
            )

        # Execute whole-list toggles with starvation protection:
        # 1) Always converge EVERY mixed non-oasis list first (uncapped) so mixed=0.
        # 2) Bound non-mixed whole-list open/close to MAX_WHOLE_LIST_TOGGLES_PER_PASS
        #    so Steps 6 (upsize) and 7 (admission) run every single pass without starvation.
        # 3) Never checkpoint inside a list — only at whole-list boundaries.
        def _run_toggle(lid: str, action: str) -> None:
            rows_l = rows_by_list.get(lid) or []
            _before_err = len(summary.get("errors") or [])
            _mem_active = sum(1 for r in rows_l if r.get("active"))
            # Farm-list rows of another village are not in the DOM until that village is open.
            try:
                _vid = next((r.get("village_id") for r in rows_l if r.get("village_id")), None)
                if page is not None and _vid and hasattr(flmod, "_farm_list_wrapper"):
                    if flmod._farm_list_wrapper(page, int(lid)).count() == 0 and hasattr(flmod, "open_village_lists"):
                        flmod.open_village_lists(page, int(_vid))
                        print(f"farm manager switched village={_vid} for list={lid}", flush=True)
            except Exception as exc:
                print(f"farm manager village switch failed list={lid} {type(exc).__name__}", flush=True)
            if action == "open":
                if not _park_unready_rows(page, str(lid), rows_l, lists, summary, move_slot_via_edit):
                    print(f"farm manager open deferred list={lid} reason=unready_rows_without_holding_list", flush=True)
                    return
                rows_l = rows_by_list[lid] = [r for r in rows_l if str(r.get("list_id")) == str(lid)]
            _ok = _apply_whole_list_state(page, str(lid), rows_l, action, summary, flmod, state=state)
            _after_active = sum(1 for r in rows_l if r.get("active"))
            print(
                f"farm manager toggle list={lid} action={action} ok={_ok} "
                f"mem_active_before={_mem_active}/{len(rows_l)} after={_after_active}/{len(rows_l)} "
                f"new_errors={(summary.get('errors') or [])[_before_err:]}",
                flush=True,
            )

        planned_list_toggles.sort()
        close_toggles = [t for t in planned_list_toggles if t[5] == "close"]
        open_toggles = [t for t in planned_list_toggles if t[5] == "open"]

        # 5a0. Immediately park any ALREADY-ACTIVE unsafe/unready NON-OASIS, NON-HOLDING rows (yellow/red sword, locked player, failed),
        #      deactivating BEFORE moving so holding lists never receive an active row that blocks Start all.
        _deact_pre = getattr(flmod.deactivate_slot, "__wrapped__", flmod.deactivate_slot)
        _list_by_id = {str(l.get("id")): l for l in lists}
        for lid_a, rows_a in list(rows_by_list.items()):
            _lobj = _list_by_id.get(str(lid_a)) or {}
            if kinds.get(str(lid_a)) == "oasis" or is_holding_list_name(_lobj.get("name")):
                continue
            if any(r.get("active") for r in rows_a):
                _park_unready_rows(
                    page, str(lid_a), rows_a, lists, summary, move_slot_via_edit,
                    active_only=True, deactivate_fn=_deact_pre,
                )
                rows_by_list[lid_a] = [r for r in rows_a if str(r.get("list_id")) == str(lid_a)]

        # 5a. Execute ALL shortage closes (farm lists + oasis rows) WITHOUT yielding mid-batch
        #     so unaffordable lists never stay open across the next Start all.
        for _mixed_rank, _act_rank, _eff_pos, _neg_act, lid, action, _vid in close_toggles:
            _run_toggle(lid, action)

        _deact_unwrapped = getattr(flmod.deactivate_slot, "__wrapped__", flmod.deactivate_slot)
        for sl in planned_oasis_closes:
            lid = str(sl.get("list_id"))
            if sl.get("active") and sl.get("slot_id") is not None:
                if _deact_unwrapped(page, int(lid), sl.get("slot_id")):
                    sl["active"] = False
                    summary["closed"].append(f"oasis_shortage {lid} {sl.get('x')}|{sl.get('y')}")
                    print(
                        f"farm manager closed low-eff oasis for troop coverage list={lid} "
                        f"{sl.get('x')}|{sl.get('y')}",
                        flush=True,
                    )

        if close_toggles or planned_oasis_closes:
            _safe_checkpoint("farm_manager:closes_done")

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
                _safe_checkpoint("farm_manager:floor")
            else:
                summary["errors"].append(f"floor:{sl.get('list_id')}:{why}")

        # 6. Bounded full-bag upsize (round-robin across villages) within remaining steady-state + home surplus.
        upsize_done = 0
        upsize_candidates = select_upsize_candidates(
            slots or [], kinds, village_of, disabled_row, limit=MAX_UPSIZES_PER_PASS * 2,
        )
        for sl in upsize_candidates:
            if upsize_done >= MAX_UPSIZES_PER_PASS:
                break
            lid = str(sl.get("list_id"))
            if lid in planned_farm_decisions and planned_farm_decisions[lid] != "open":
                continue
            vid = village_of(lid)
            supply = troop_ledger.village_supply(vid) if vid else None
            if not supply or vid is None:
                continue
            tribe, art, ts_lv = village_speed_meta.get(vid, (supply.get("tribe"), 1.0, 0))
            rem_st = village_surplus_steady.get(vid)
            rem_hm = village_surplus_home.get(vid)
            if rem_st is None:
                rem_st = troop_ledger.clean(supply.get("total") or {})
                village_surplus_steady[vid] = rem_st
            if rem_hm is None:
                rem_hm = troop_ledger.clean(supply.get("home") or {})
                village_surplus_home[vid] = rem_hm
            cur = _troops(sl)
            waves = row_waves_in_flight(
                sl, tribe, gap_seconds=float(_PLAN_GAP),
                world_speed=_ws, art_factor=art, ts_level=ts_lv,
            )
            affordable_cap = {}
            total_u = troop_ledger.clean(supply.get("total") or {})
            home_now_u = dict(live_home_by_vid[vid]) if vid in live_home_by_vid else troop_ledger.clean(supply.get("home") or {})
            import math as _math
            waves_i = max(1, int(_math.ceil(waves)))
            for u, n in cur.items():
                add_hm = max(0, int(rem_hm.get(u, 0)))
                add_st = max(0, int(rem_st.get(u, 0))) // waves_i
                cap_u = min(int(total_u.get(u, 0)), int(n) + min(add_hm, add_st))
                if home_now_u:
                    cap_u = min(cap_u, int(home_now_u.get(u, 0)))
                affordable_cap[u] = cap_u
            new = upsized_troops(cur, affordable_cap, tribe)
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
                for u, nv in new.items():
                    delta = max(0, int(nv) - int(cur.get(u, 0)))
                    if delta > 0:
                        rem_st[u] = max(0, int(rem_st.get(u, 0)) - delta * waves)
                        rem_hm[u] = max(0, int(rem_hm.get(u, 0)) - delta)
                sl["troops"] = new
                upsize_done += 1
                summary["upsized"].append(f"{lid} {sl.get('x')}|{sl.get('y')} {cur}->{new}")
                print(f"farm manager upsized full-bag list={lid} {sl.get('x')}|{sl.get('y')} {cur}->{new}", flush=True)
                _safe_checkpoint("farm_manager:upsize")
            else:
                summary["errors"].append(f"upsize:{lid}:{why}")

        # 7. Admit scouted_ready targets into villages with remaining steady-state surplus (open lists only).
        _admit_scouted_ready(
            page, lists, slots, info, kinds, summary, move_slot_via_edit, disabled_row,
            surplus_by_vid=village_surplus_steady,
            planned_decisions=planned_farm_decisions,
        )

        # 7b. Convert shortage-closed lists to an abundant compatible raid unit (e.g. Roman t3 -> t5).
        try:
            conv_budget = MAX_UNIT_CONVERSIONS_PER_PASS
            for vid, lids in by_village.items():
                if conv_budget <= 0:
                    break
                supply = troop_ledger.village_supply(vid) or {}
                tribe, art, ts_lv = village_speed_meta.get(vid, (supply.get("tribe"), 1.0, 0))
                closed_lids = [lid for lid in lids if planned_farm_decisions.get(str(lid)) == "close"]
                if not closed_lids:
                    continue
                def _conv_demand(sl, _tr=tribe, _a=art, _ts=ts_lv):
                    return row_steady_demand(
                        sl, _tr, gap_seconds=float(_PLAN_GAP),
                        world_speed=_ws, art_factor=_a, ts_level=_ts,
                    )
                rem_r = village_surplus_home.get(vid) or {}
                rem_s = village_surplus_steady.get(vid) or {}
                edits, conv_lids = plan_unit_conversions_for_shortage(
                    tribe=tribe,
                    closed_list_ids=closed_lids,
                    rows_by_list=rows_by_list,
                    remaining_round=rem_r,
                    remaining_steady=rem_s,
                    steady_demand_fn=_conv_demand,
                    max_rows=conv_budget,
                )
                if not edits:
                    continue
                from travian.modules.farm_list_ui import edit_slot_troops_ui
                from travian.modules import troop_gateway
                ok_by_lid: dict[str, bool] = {lid: True for lid in conv_lids}
                for lid_c, sl_c, new_t in edits:
                    if conv_budget <= 0:
                        ok_by_lid[lid_c] = False
                        continue
                    try:
                        with troop_gateway.write_reason("manager_unit_convert"):
                            ok_c, why_c = edit_slot_troops_ui(page, int(lid_c), sl_c.get("slot_id"), target_map=new_t)
                    except Exception as exc:
                        ok_c, why_c = False, type(exc).__name__
                    if ok_c:
                        sl_c["troops"] = new_t
                        conv_budget -= 1
                        summary["upsized"].append(f"convert:{lid_c} {sl_c.get('x')}|{sl_c.get('y')} -> {new_t}")
                        print(f"farm manager converted unit list={lid_c} {sl_c.get('x')}|{sl_c.get('y')} -> {new_t}", flush=True)
                        _safe_checkpoint("farm_manager:unit_convert")
                    else:
                        ok_by_lid[lid_c] = False
                        summary["errors"].append(f"convert:{lid_c}:{why_c}")
                for lid_c, all_ok in ok_by_lid.items():
                    if all_ok:
                        planned_farm_decisions[str(lid_c)] = "open"
                        open_toggles.append((1, 1, 0, 0, str(lid_c), "open", int(vid)))
        except Exception as exc:
            summary["errors"].append(f"unit_convert:{type(exc).__name__}")

        # 8. (was 5b) Whole-list OPENS run last, so floor, upsize and admission run every pass even
        #    when a pass is sliced; a 32-row open takes about four minutes of UI work.
        # Execute whole-list OPENS (mixed convergence uncapped; non-mixed capped at 2/pass).
        # The cap is per village: one village's opens never use up another village's turn.
        non_mixed_toggles: dict[int, int] = {}
        for mixed_rank, _act_rank, _eff_pos, _neg_act, lid, action, _vid in open_toggles:
            capped_open = mixed_rank != 0 and action == "open"
            if capped_open and non_mixed_toggles.get(_vid, 0) >= MAX_WHOLE_LIST_TOGGLES_PER_PASS:
                continue
            _run_toggle(lid, action)
            if capped_open:
                non_mixed_toggles[_vid] = non_mixed_toggles.get(_vid, 0) + 1
            _safe_checkpoint(f"farm_manager:{action}:{lid}")


    print(
        f"farm manager deleted={len(summary['deleted'])} moved={len(summary['moved'])} "
        f"opened={len(summary['opened'])} closed={len(summary['closed'])} upsized={len(summary['upsized'])} "
        f"errors={summary['errors'][:6]}",
        flush=True,
    )
    return summary


UNREADY_TARGET_STATES = ("candidate", "scout_def_queued", "scout_res_queued")
UNSAFE_TARGET_STATES = ("scout_failed_inactive", "excluded")
UNSAFE_FAIL_TOKENS = ("raid_yellow_sword", "raid_red_sword", "defenders_present", "scout_losses", "player_troop_lockout")


def _park_unready_rows(page, lid: str, rows: list[dict], lists: list[dict], summary: dict, move_fn, *, include_active: bool = False, active_only: bool = False, deactivate_fn=None) -> bool:
    """Before a whole-list open (or on active non-oasis lists), move rows that are unready
    (waiting for scout intel) OR unsafe (yellow/red sword, locked player, scout_failed_inactive,
    excluded) to the village's holding list so they are never raided and the list stays uniform.
    Returns False only if an unready/unsafe row could not be parked."""
    import sqlite3
    from travian.modules.patrol import sword_color as _pm_sword_color
    try:
        from travian.modules.dead_farm_map import DEFAULT_DB_PATH
        db = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True, timeout=10)
    except Exception:
        db = None
    unready: list[tuple[dict, str]] = []
    unsafe: list[tuple[dict, str]] = []
    try:
        locked_pids: set[int] = set()
        if db is not None:
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "player_troop_lockouts" in tables:
                    locked_pids = {
                        int(r[0]) for r in db.execute(
                            "SELECT player_id FROM player_troop_lockouts WHERE cleared_at IS NULL AND player_id IS NOT NULL"
                        )
                    }
            except Exception:
                locked_pids = set()
        for sl in rows:
            if active_only and not sl.get("active"):
                continue
            if not include_active and not active_only and sl.get("active"):
                continue
            sc = _pm_sword_color(sl.get("last_raid_icon"))
            if sc in ("red", "yellow"):
                unsafe.append((sl, f"sword_{sc}"))
                continue
            xy = _xy(sl)
            if xy is None or db is None:
                continue
            try:
                row = db.execute(
                    "SELECT state, fail_reason, player_id FROM dead_farm_targets WHERE x=? AND y=?",
                    xy,
                ).fetchone()
                st = str(row[0] or "") if row is not None else ""
                fr = str(row[1] or "") if row is not None else ""
                pid = row[2] if row is not None else None
            except Exception:
                try:
                    row = db.execute(
                        "SELECT state FROM dead_farm_targets WHERE x=? AND y=?",
                        xy,
                    ).fetchone()
                except Exception:
                    row = None
                st = str(row[0] or "") if row is not None else ""
                fr = ""
                pid = None
            if row is None:
                continue
            if pid is not None and int(pid) in locked_pids:
                unsafe.append((sl, "player_locked"))
            elif st in UNSAFE_TARGET_STATES or any(tok in fr for tok in UNSAFE_FAIL_TOKENS):
                unsafe.append((sl, fr or st))
            elif st in UNREADY_TARGET_STATES:
                unready.append((sl, st))
    finally:
        if db is not None:
            db.close()
    if not unready and not unsafe:
        return True

    vid = next((fl.get("village_id") for fl in lists or [] if str(fl.get("id")) == str(lid)), None)
    if vid is None:
        vid = next((r.get("village_id") for r in rows if r.get("village_id") is not None), None)

    def _find_holding(names: tuple[str, ...]):
        for wanted in names:
            w_low = wanted.lower()
            found = next(
                (
                    fl for fl in lists or []
                    if fl.get("village_id") is not None
                    and vid is not None
                    and int(fl.get("village_id")) == int(vid)
                    and str(fl.get("name") or "").strip().lower() == w_low
                ),
                None,
            )
            if found is not None:
                return found
        return None

    dest_unready = _find_holding(("auto-dead-pending", "auto-dead-waiting", "觀察", "auto-dead-failed"))
    dest_unsafe = _find_holding(("觀察", "auto-dead-failed", "auto-dead-waiting", "auto-dead-pending"))

    ok_all = True
    for items, dest, tag in ((unsafe, dest_unsafe, "unsafe"), (unready, dest_unready, "unready")):
        if not items:
            continue
        if dest is None:
            summary["errors"].append(f"park_{tag}:{lid}:no_holding_list:vid={vid}")
            ok_all = False
            continue
        for sl, why_tag in items:
            if sl.get("active") and deactivate_fn is not None and sl.get("slot_id") is not None:
                try:
                    deactivate_fn(page, int(lid), sl.get("slot_id"))
                    sl["active"] = False
                except Exception:
                    pass
            ok, why = move_fn(page, int(lid), sl.get("slot_id"), int(dest["id"]))
            if ok:
                sl["list_id"] = str(dest["id"])
                sl["active"] = False
                summary["moved"].append(f"{tag}({why_tag}) {sl.get('x')}|{sl.get('y')} -> {dest.get('name')}")
                print(
                    f"farm manager parked {tag} row list={lid} {sl.get('x')}|{sl.get('y')} ({why_tag}) -> {dest.get('name')}#{dest['id']}",
                    flush=True,
                )
            else:
                ok_all = False
                summary["errors"].append(f"park_{tag}:{lid}:{sl.get('x')}|{sl.get('y')}:{why}")
    return ok_all


def _release_waiting(page, lists, slots, info, summary, move_fn, disabled_row) -> None:
    import sqlite3
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH
    from travian.modules.target_admission import load_policy

    waiting_lists = {
        str(fl.get("id")): fl for fl in lists or []
        if "waiting" in str(fl.get("name") or "").lower()
        or "pending" in str(fl.get("name") or "").lower()
    }
    if not waiting_lists:
        return
    try:
        db = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
    except Exception:
        return
    try:
        policy = load_policy()
    except Exception:
        policy = None
    try:
        for sl in list(slots or []):
            lid = str(sl.get("list_id"))
            if lid not in waiting_lists or disabled_row(sl):
                continue
            xy = _xy(sl)
            if xy is None:
                continue
            src_name = str((waiting_lists[lid] or {}).get("name") or "").lower()
            is_pending = "pending" in src_name
            row = db.execute(
                "SELECT village_id, wall_level, residence_level, palace_level, "
                "resources_json, has_defenders, player_id, player_name, alliance_id, state "
                "FROM dead_farm_targets WHERE x=? AND y=?",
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
            if is_pending:
                if row["has_defenders"] or row["alliance_id"] == 19:
                    continue
                import json as _json
                try:
                    rj = _json.loads(row["resources_json"] or "{}")
                except Exception:
                    rj = {}
                max_res = max(
                    int(rj.get("wood") or 0),
                    int(rj.get("clay") or 0),
                    int(rj.get("iron") or 0),
                    int(rj.get("crop") or 0),
                )
                cranny = int(rj.get("cranny") or 0)
                if max_res <= cranny:
                    continue
                if policy is not None:
                    try:
                        dec = policy.decide(
                            xy[0], xy[1], row["village_id"],
                            owner={
                                "player_id": row["player_id"],
                                "player_name": row["player_name"],
                                "alliance_id": row["alliance_id"],
                            },
                            operation="move",
                        )
                        if dec.blocked and dec.reason != "natars_excluded":
                            continue
                    except Exception:
                        pass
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


def _admit_scouted_ready(page, lists, slots, info, kinds, summary, move_fn, disabled_row, *, surplus_by_vid: dict[int, dict[str, int]] | None = None, planned_decisions: dict[str, str] | None = None) -> None:
    """Place eligible scouted_ready dead-farm targets into their nearest enabled raider village."""
    import json
    import math
    import sqlite3
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH
    from travian.modules import troop_ledger
    from travian.modules.troop_gateway import unit_attack_floor

    if page is None:
        return
    try:
        db = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
    except Exception:
        return

    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "dead_farm_targets" not in tables:
            return
        locked_pids = set()
        if "player_troop_lockouts" in tables:
            locked_pids = {
                int(r[0]) for r in db.execute(
                    "SELECT player_id FROM player_troop_lockouts WHERE cleared_at IS NULL AND player_id IS NOT NULL"
                )
            }
        # Map enabled raider villages -> an OPEN target farm list (never admit into a closed list,
        # because adding a slot leaves it active and creates a mixed non-oasis list).
        dest_list_by_vid: dict[int, dict] = {}
        for fl in lists or []:
            vid = fl.get("village_id")
            if vid is None or int(vid) in DISABLED_VILLAGES:
                continue
            lid_s = str(fl.get("id"))
            if planned_decisions is not None and planned_decisions.get(lid_s) != "open":
                continue
            name = str(fl.get("name") or "").strip().lower()
            if name == "auto-dead-1-10":
                dest_list_by_vid[int(vid)] = fl
            elif name == "auto-dead-probe" and int(vid) not in dest_list_by_vid:
                dest_list_by_vid[int(vid)] = fl
        if not dest_list_by_vid:
            return

        # Village coordinates from latest snapshot
        latest_snap = db.execute("SELECT MAX(snapshot_date) FROM map_snapshots").fetchone()[0] if "map_snapshots" in tables else None
        vid_coords: dict[int, tuple[int, int]] = {}
        if latest_snap and "village_snapshots" in tables:
            for r in db.execute(
                "SELECT village_id, x, y FROM village_snapshots WHERE snapshot_date=? AND village_id IN ("
                + ",".join("?" for _ in dest_list_by_vid) + ")",
                (latest_snap, *dest_list_by_vid.keys()),
            ):
                vid_coords[int(r["village_id"])] = (int(r["x"]), int(r["y"]))
        if not vid_coords:
            return

        # Existing non-holding coords and pending slots by (x, y)
        existing_raid_xys: set[tuple[int, int]] = set()
        pending_slot_by_xy: dict[tuple[int, int], dict] = {}
        from travian.modules.farm_rules import is_holding_list_name
        for sl in slots or []:
            xy = _xy(sl)
            if xy is None:
                continue
            lid = str(sl.get("list_id"))
            lname = str((info.get(lid) or {}).get("name") or "")
            if "pending" in lname.lower():
                pending_slot_by_xy[xy] = sl
            elif kinds.get(lid) == "farm" and not is_holding_list_name(lname):
                existing_raid_xys.add(xy)

        candidates = db.execute(
            """SELECT village_id, x, y, tribe_id, player_id, player_name, alliance_id,
                      population, inactive_days, wall_level, residence_level, palace_level,
                      command_center_level, has_defenders, resources_json, fail_reason, last_scout_at
               FROM dead_farm_targets
               WHERE state='scouted_ready'
               ORDER BY updated_at ASC"""
        ).fetchall()

        # Load admission policy (with exclude_natars=False because Natars always count as dead farms)
        # so conquered-active owners (e.g. 88|78 Solomon) are strictly excluded.
        try:
            from travian.modules import target_admission as _ta
            _admit_policy = _ta.load_policy(db_path=DEFAULT_DB_PATH)
            _admit_policy.exclude_natars = False
        except Exception:
            _admit_policy = None

        admitted = 0
        from travian.automations.dead_farm import _add_slot_to_managed_list_ui
        for r in candidates:
            if admitted >= MAX_ADMITS_PER_PASS:
                break
            if r["x"] is None or r["y"] is None or not r["last_scout_at"]:
                continue
            if r["has_defenders"]:
                continue
            if r["alliance_id"] == 19:  # ASI own alliance
                continue
            if r["player_id"] is not None and int(r["player_id"]) in locked_pids:
                continue
            is_natar = _is_natar_target(r["player_id"], r["player_name"])
            if not is_natar:
                if (r["inactive_days"] or 0) < 3 or (r["population"] or 0) < 10:
                    continue
                if _admit_policy is not None:
                    dec = _admit_policy.decide(
                        r["x"],
                        r["y"],
                        r["village_id"],
                        owner={
                            "player_id": r["player_id"],
                            "player_name": r["player_name"],
                            "alliance_id": r["alliance_id"],
                            "x": r["x"],
                            "y": r["y"],
                        },
                        name=r["player_name"] or "",
                        operation="add",
                    )
                    if dec.blocked:
                        continue
            if r["wall_level"] is None or int(r["wall_level"]) != 0 or (r["residence_level"] or 0) != 0 or (r["palace_level"] or 0) != 0 or (r["command_center_level"] or 0) != 0:
                continue
            fr = str(r["fail_reason"] or "")
            if any(tok in fr for tok in ("raid_red_sword", "raid_yellow_sword", "zero_haul_cranny", "player_troop_lockout")):
                continue
            # Check lootable > 0 and max_res > cranny
            try:
                rj = json.loads(r["resources_json"]) if r["resources_json"] else {}
            except Exception:
                rj = {}
            mx = max(int(rj.get(k) or 0) for k in ("wood", "clay", "iron", "crop"))
            cr = int(rj.get("cranny") or 0)
            loot = int(rj.get("lootable") if rj.get("lootable") is not None else sum(max(0, int(rj.get(k) or 0) - cr) for k in ("wood", "clay", "iron", "crop")))
            if mx <= cr or loot <= 0:
                continue

            xy = (int(r["x"]), int(r["y"]))
            if xy in existing_raid_xys:
                continue

            # Nearest enabled raider village within 100 tiles that has troops
            best_vid = None
            best_dist = 100.0001
            for vid, (vx, vy) in vid_coords.items():
                d = math.hypot(xy[0] - vx, xy[1] - vy)
                if d < best_dist:
                    sup = troop_ledger.village_supply(vid)
                    if sup and troop_ledger.clean(sup.get("total") or {}):
                        best_dist = d
                        best_vid = vid
            if best_vid is None:
                continue

            dest_fl = dest_list_by_vid[best_vid]
            dest_lid = int(dest_fl["id"])
            dest_name = str(dest_fl.get("name") or "")
            sup = troop_ledger.village_supply(best_vid) or {}
            tribe = sup.get("tribe")
            home = troop_ledger.clean(sup.get("home") or {})
            total = troop_ledger.clean(sup.get("total") or {})
            pick_map = troop_ledger.replacement_troops({}, total, home, tribe=tribe)
            if not pick_map:
                continue
            unit = next(iter(pick_map))
            floor = unit_attack_floor(tribe, unit)
            starter_cap = max(floor, 8)
            count = max(floor, min(starter_cap, int(math.ceil(loot / 60.0))))
            count = min(count, int(total.get(unit, 0)))
            if surplus_by_vid is not None:
                rem = (surplus_by_vid.get(best_vid) or {}).get(unit, 0)
                if rem < count * 2:
                    continue
            if count < floor or int(total.get(unit, 0)) < floor:
                continue

            # If already in auto-dead-pending of the same village, move via Edit dropdown; else add directly.
            pend = pending_slot_by_xy.get(xy)
            ok = False
            if pend is not None and int((info.get(str(pend.get("list_id"))) or {}).get("village_id") or -1) == best_vid:
                try:
                    ok, _ = move_fn(page, int(pend["list_id"]), pend.get("slot_id"), dest_lid)
                    if ok:
                        pend["list_id"] = str(dest_lid)
                        from travian.modules.farm_list_ui import edit_slot_troops_ui
                        from travian.modules import troop_gateway, farm_list as flmod
                        with troop_gateway.write_reason("manager_admit_scouted_ready"):
                            edit_slot_troops_ui(page, dest_lid, pend.get("slot_id"), target_map={unit: count})
                        flmod.activate_slot(page, dest_lid, pend.get("slot_id"))
                        pend["active"] = True
                except Exception:
                    ok = False
            if not ok:
                try:
                    ok = bool(_add_slot_to_managed_list_ui(
                        page, dest_lid, dest_name,
                        x=xy[0], y=xy[1], unit=unit, troops=count, active=True,
                    ))
                except Exception as exc:
                    summary["errors"].append(f"admit:{xy[0]}|{xy[1]}:{type(exc).__name__}")
                    ok = False
            if ok:
                admitted += 1
                existing_raid_xys.add(xy)
                summary["opened"].append(f"admit {dest_lid} {xy[0]}|{xy[1]}")
                print(
                    f"farm manager admitted scouted_ready list={dest_lid} ({dest_name}) "
                    f"{xy[0]}|{xy[1]} {unit}={count}",
                    flush=True,
                )
                _safe_checkpoint("farm_manager:admit")
    except Exception as exc:
        summary["errors"].append(f"admit:{type(exc).__name__}")
    finally:
        db.close()
