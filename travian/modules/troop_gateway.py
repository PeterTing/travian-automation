"""The single write gateway for troops on every farm-list row."""
from __future__ import annotations

import functools
import inspect
import json
import math
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any, Callable

from travian.modules import troop_ledger as ledger

_local = threading.local()
SNAPSHOT_MAX_AGE = 30 * 60

_READ_JS = r"""(arg) => {
  const out = {village_id:null, list_name:"", found:false, slot_id:null, x:null, y:null,
               troops:null, active:null, running:0};
  const norm = raw => {
    const o = {};
    if (Array.isArray(raw)) raw.forEach((it,i) => {
      const v = Number(it && typeof it === 'object' ? (it.count ?? it.amount ?? 0) : it);
      if (v > 0) o['t'+(i+1)] = v;
    });
    else if (raw && typeof raw === 'object') for (const [k,v0] of Object.entries(raw)) {
      const v=Number(v0 && typeof v0 === 'object' ? v0.count : v0);
      const m=String(k).match(/(\d+)/);
      if(m && v>0) o['t'+m[1]]=v;
    }
    return o;
  };
  try {
    const script=[...document.scripts].map(n=>n.textContent||"").find(t=>t.includes('"farmLists"'));
    const marker="viewData: ", st=script ? script.indexOf(marker) : -1;
    if(st>=0){
      let depth=0,end=st+marker.length,quote=false,esc=false;
      for(let i=end;i<script.length;i++){
        const c=script[i];
        if(quote){ if(esc)esc=false; else if(c==='\\')esc=true; else if(c==='"')quote=false; continue; }
        if(c==='"')quote=true;
        else if(c==='{')depth++;
        else if(c==='}' && --depth===0){end=i+1;break;}
      }
      const d=JSON.parse(script.slice(st+marker.length,end));
      for(const f of ((d.ownPlayer||{}).farmLists||[])){
        if(String(f.id)!==String(arg.listId))continue;
        out.village_id=f.ownerVillage ? f.ownerVillage.id : null;
        out.list_name=f.name||"";
        for(const s of f.slots||f.targets||[]){
          const t=s.target||{};
          const match=arg.slotId!=null ? String(s.id)===String(arg.slotId)
            : (Number(t.x)===Number(arg.x) && Number(t.y)===Number(arg.y));
          if(match){
            out.found=true;out.slot_id=String(s.id);out.x=t.x;out.y=t.y;
            out.troops=norm(s.troop||s.troops||{});out.active=Boolean(s.isActive);
            out.running=Number(s.runningAttacks||0);
            break;
          }
        }
      }
    }
  }catch(e){}
  return out;
}"""


@contextmanager
def write_reason(reason: str):
    previous = getattr(_local, "reason", None)
    _local.reason = str(reason)
    try:
        yield
    finally:
        _local.reason = previous


def _nested() -> dict | None:
    return getattr(_local, "current", None)


def _caller_reason(default: str) -> str:
    if getattr(_local, "reason", None):
        return _local.reason
    try:
        frame = sys._getframe(2)
        while frame is not None:
            mod = frame.f_globals.get("__name__", "")
            name = frame.f_code.co_name
            if mod.startswith("travian.") and mod not in (__name__, "travian.browser_scheduler") \
                    and not mod.endswith("farm_list_ui") and name not in ("wrapper", "decorated"):
                for k in ("reason",):
                    v = frame.f_locals.get(k)
                    if isinstance(v, str) and v:
                        return f"{mod.rsplit('.', 1)[-1]}.{name}:{v}"
                act = frame.f_locals.get("act") or frame.f_locals.get("action")
                ar = getattr(act, "reason", None)
                if isinstance(ar, str) and ar:
                    return f"{mod.rsplit('.', 1)[-1]}.{name}:{ar}"
                return f"{mod.rsplit('.', 1)[-1]}.{name}"
            frame = frame.f_back
    except Exception:
        pass
    return default


def read_row(page, list_id, *, slot_id=None, x=None, y=None) -> dict:
    try:
        raw = page.evaluate(_READ_JS, {
            "listId": int(list_id),
            "slotId": None if slot_id is None else str(slot_id),
            "x": None if x is None else int(x),
            "y": None if y is None else int(y),
        })
    except Exception:
        raw = None
    row = dict(raw) if isinstance(raw, dict) else {
        "village_id": None, "list_name": "", "found": False, "slot_id": None,
        "x": x, "y": y, "troops": None, "active": None, "running": 0,
    }
    if row.get("village_id") is None:
        try:
            from travian.modules.farm_list import list_farm_lists
            for fl in list_farm_lists(page) or []:
                if isinstance(fl, dict) and str(fl.get("id")) == str(list_id):
                    row["village_id"] = fl.get("village_id")
                    row["list_name"] = fl.get("name") or ""
                    break
        except Exception:
            pass
    sid = slot_id if slot_id is not None else row.get("slot_id")
    # Live DOM reflects edits made since the page loaded; embedded viewData does not.
    if sid is not None:
        try:
            from travian.modules.farm_list_ui import _SLOT_TROOPS_DOM_JS
            dom = page.evaluate(_SLOT_TROOPS_DOM_JS, str(sid))
            if isinstance(dom, dict) and dom:
                row["troops"] = ledger.clean(dom)
                row["found"] = True
                row["slot_id"] = str(sid)
        except Exception:
            pass
    remembered = ledger.remembered_row(list_id, sid, x, y)
    if remembered is not None and row.get("troops") is None:
        row.update({k: v for k, v in remembered.items() if row.get(k) in (None, "", False)})
    if row.get("village_id") is None:
        row["village_id"] = ledger.list_village(list_id)
    return row


def _fresh(page, list_id, *, slot_id=None, x=None, y=None) -> dict:
    try:
        from travian.modules.farm_list import open_farm_lists
        open_farm_lists(page, fresh=True)
    except Exception:
        pass
    return read_row(page, list_id, slot_id=slot_id, x=x, y=y)


def supply_for(page, village_id) -> dict | None:
    if village_id is None:
        return None
    supply = ledger.village_supply(int(village_id))
    if supply is None or time.time() - float(supply.get("fetched_at") or 0) > SNAPSHOT_MAX_AGE:
        try:
            from travian.modules import troop_snapshot
            snap = troop_snapshot.fetch_statistics_troops(page)
            totals, tribes = snap
            if totals:
                old_home = {}
                for vid in totals:
                    prev = ledger.village_supply(int(vid))
                    if prev:
                        old_home[int(vid)] = prev.get("home") or {}
                ledger.save_snapshot(troop_snapshot.TroopSnapshot(
                    total=totals, home=old_home, tribes=tribes, fetched_at=time.time()))
        except Exception as exc:
            print(f"troop gateway snapshot refresh failed: {type(exc).__name__}", flush=True)
        supply = ledger.village_supply(int(village_id))
    if supply is None or time.time() - float(supply.get("fetched_at") or 0) > SNAPSHOT_MAX_AGE:
        return None
    return supply


def _kind(list_name: str) -> str:
    from travian.modules.farm_rules import is_oasis_list
    try:
        return "oasis" if is_oasis_list({"name": list_name}, []) else "non"
    except Exception:
        return "oasis" if "oasis" in str(list_name or "").lower() else "non"


def limits(supply: dict, list_name: str = "") -> dict[str, int]:
    total = ledger.clean(supply.get("total") or {})
    alloc = supply.get("allocation") or {}
    from travian.modules.farm_rules import is_holding_list_name
    if not alloc or is_holding_list_name(list_name):
        return total
    budget = alloc.get("oasis_budget" if _kind(list_name) == "oasis" else "non_oasis_budget") or {}
    out = {}
    for u, n in total.items():
        cap = int(budget.get(u, n)) if u in budget else n
        out[u] = min(n, max(0, cap))
    return out



def unit_attack_floor(tribe, unit: str) -> int:
    """Minimum count for one unit: 2 when its base attack is below 60, otherwise 1."""
    if not tribe:
        return 1
    try:
        from travian.modules.dead_farm_combat import min_troops_for_unit
        return max(1, int(min_troops_for_unit(int(tribe), str(unit)) or 1))
    except Exception:
        return 1


def below_attack_floor(troops: dict, tribe) -> dict[str, int]:
    """Units whose positive count is under the attack floor, mapped to that floor."""
    bad = {}
    for u, n in ledger.clean(troops).items():
        floor = unit_attack_floor(tribe, u)
        if 0 < n < floor:
            bad[u] = floor
    return bad


def enforce_attack_floor(
    troops: dict,
    supply: dict | None,
    list_name: str = "",
    *,
    known_minimum: dict | None = None,
) -> tuple[dict[str, int] | None, str]:
    """Raise every low-attack unit to its floor, or refuse when the cap cannot afford it.

    Returns (troops, note). troops is None when the write must be refused.
    """
    out = ledger.clean(troops)
    if not out or not supply:
        return out, ""
    tribe = supply.get("tribe")
    caps = limits(supply, list_name)
    owned = ledger.clean(supply.get("total") or {})
    notes = []
    for u, n in list(out.items()):
        floor = unit_attack_floor(tribe, u)
        if known_minimum and u in known_minimum:
            try:
                floor = max(floor, int(known_minimum[u] or 0))
            except (TypeError, ValueError):
                pass
        if n >= floor:
            continue
        # The floor is a safety rule, so affordability is what the village owns,
        # not the smaller allocation budget that produced the trim.
        affordable = max(int(caps.get(u, 0)), int(owned.get(u, 0)))
        if affordable < floor:
            return None, f"below_attack_floor:{u}={n}<{floor} affordable={affordable}"
        notes.append(f"{u}:{n}->{floor}")
        out[u] = floor
    return out, ",".join(notes)



def low_attack_single_violations(farm_lists: list, tribes: dict) -> list[dict]:
    """Rows (active or not) that carry a unit with attack < 60 at a count below its floor."""
    bad = []
    for fl in farm_lists or []:
        vid = (fl.get("ownerVillage") or {}).get("id", fl.get("village_id"))
        tribe = tribes.get(vid) if vid is not None else None
        if tribe is None and vid is not None:
            tribe = tribes.get(str(vid))
        for slot in fl.get("slots") or fl.get("targets") or []:
            troops = ledger.clean(_slot_troops(slot))
            low = below_attack_floor(troops, tribe)
            if not low:
                continue
            target = slot.get("target") or {}
            bad.append({
                "list_id": fl.get("id"),
                "list": fl.get("name"),
                "village_id": vid,
                "tribe": tribe,
                "x": target.get("x", slot.get("x")),
                "y": target.get("y", slot.get("y")),
                "troops": troops,
                "active": slot.get("isActive", slot.get("active")),
                "below": low,
            })
    return bad


def _slot_troops(slot: dict) -> dict:
    raw = slot.get("troop", slot.get("troops", {}))
    if isinstance(raw, list):
        out = {}
        for i, item in enumerate(raw):
            value = item.get("count", item.get("amount", 0)) if isinstance(item, dict) else item
            try:
                if int(value or 0) > 0:
                    out[f"t{i + 1}"] = int(value)
            except (TypeError, ValueError):
                pass
        return out
    if isinstance(raw, dict):
        out = {}
        for key, value in raw.items():
            if isinstance(value, dict):
                value = value.get("count", 0)
            match = re.search(r"(\d+)", str(key))
            try:
                if match and int(value or 0) > 0:
                    out["t" + match.group(1)] = int(value)
            except (TypeError, ValueError):
                pass
        return out
    return {}


def validate(troops: dict, supply: dict | None, list_name: str = "") -> tuple[bool, str]:
    if not supply or not ledger.clean(supply.get("total") or {}):
        return False, "troop_snapshot_missing"
    raw = troops if isinstance(troops, dict) else {}
    want = {}
    for u, v in raw.items():
        try:
            n = int(v or 0)
        except (TypeError, ValueError):
            return False, f"invalid_count:{u}"
        if n < 0:
            return False, f"invalid_count:{u}"
        if n > 0:
            want[str(u)] = n
    if not want:
        return False, "empty_troops"
    total = ledger.clean(supply.get("total") or {})
    caps = limits(supply, list_name)
    for u, n in want.items():
        if total.get(u, 0) <= 0:
            return False, f"unit_absent:{u}"
        if n > caps.get(u, 0):
            return False, f"over_affordable:{u}={n}>{caps.get(u, 0)}"
    return True, "ok"


def normalize(troops: dict, supply: dict | None, list_name: str = "", *, single: bool = False) -> dict[str, int]:
    """Recompute invalid units and excessive counts from the source village's actual troops."""
    if not supply or not ledger.clean(supply.get("total") or {}):
        return {}
    # Allocation budgets decide how many rows may be open; they must not change a row's unit.
    # A unit the village owns stays on the row (Peter 2026-12-30: repair switched 08 rows to t1).
    owned_caps = ledger.clean(supply.get("total") or {})
    caps = {u: n for u, n in limits(supply, list_name).items() if n > 0}
    for u, n in owned_caps.items():
        if n > 0:
            caps[u] = max(int(caps.get(u, 0)), int(n))
    tribe = supply.get("tribe")
    want = ledger.clean(troops)
    candidates = [u for u in caps if ledger.raiding_unit(tribe, u)]

    def carry(u):
        try:
            from travian.modules.dead_farm_combat import get_unit_stats
            return float(((get_unit_stats(int(tribe), u) if tribe else None) or {}).get("carry") or 0)
        except Exception:
            return 0.0

    out: dict[str, int] = {}
    replaced_carry = 0.0
    replaced_count = 0
    for u, n in want.items():
        if caps.get(u, 0) > 0:
            out[u] = min(n, caps[u])
        else:
            replaced_count += n
            replaced_carry += n * carry(u)

    if replaced_count or not want:
        if not candidates:
            return {}
        home = supply.get("home") or {}
        pick = max(candidates, key=lambda u: (
            1 if int(home.get(u, 0) or 0) > 0 else 0,
            (carry(u) or 1) * caps[u],
            caps[u],
        ))
        c = carry(pick)
        size = math.ceil(replaced_carry / c) if c > 0 and replaced_carry > 0 else (replaced_count or 1)
        out[pick] = min(caps[pick], out.get(pick, 0) + max(1, int(size)))
    if single and len(out) > 1:
        pick = max(out, key=lambda u: out[u] * (carry(u) or 1))
        out = {pick: out[pick]}
    return ledger.clean(out)


def _insert(**kw) -> int:
    with ledger.connect() as c:
        cur = c.execute(
            """INSERT INTO troop_writes(village_id,list_id,slot_id,x,y,operation,before_json,
               requested_json,after_json,reason,status,detail,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                None if kw.get("village_id") is None else int(kw["village_id"]),
                int(kw["list_id"]),
                None if kw.get("slot_id") is None else str(kw["slot_id"]),
                None if kw.get("x") is None else int(kw["x"]),
                None if kw.get("y") is None else int(kw["y"]),
                kw["operation"],
                None if kw.get("before") is None else json.dumps(kw["before"], sort_keys=True),
                json.dumps(kw.get("requested") or {}, sort_keys=True),
                None, str(kw["reason"]), "pending", str(kw.get("detail") or ""), time.time(),
            ),
        )
        return int(cur.lastrowid)


def _finish(write_id: int, status: str, after: dict | None, detail: str = "", slot_id=None) -> None:
    with ledger.connect() as c:
        c.execute(
            """UPDATE troop_writes SET status=?,after_json=?,
               detail=CASE WHEN detail='' THEN ? ELSE detail || '; ' || ? END,
               slot_id=COALESCE(?,slot_id) WHERE id=?""",
            (status, None if after is None else json.dumps(after, sort_keys=True),
             str(detail), str(detail), None if slot_id is None else str(slot_id), int(write_id)),
        )


def _retry_edit_with_playwright(page, list_id, slot_id, final: dict) -> tuple[bool, str]:
    """Retry a mismatched edit with Playwright input events, as a user would fill the dialog."""
    from travian.modules import farm_list_ui as ui
    from travian.modules.farm_list_ui import (
        dom_click as _dom_click,
        edit_entry_dom_click as _edit_entry_dom_click,
        scroll_slot_into_dom as _scroll_slot_into_dom,
        slot_menu_dom_click as _slot_menu_dom_click,
    )
    ui.dismiss_open_dialogs(page)
    ok, why = ui.open_slot_context_menu_and_click(
        page, int(list_id), slot_id, ".contextMenuWrapper button.entry.edit",
        allow_reload=True, scroll_fn=_scroll_slot_into_dom,
        dom_click_fn=_dom_click, menu_dom_click_fn=_slot_menu_dom_click,
        entry_dom_click_fn=_edit_entry_dom_click,
    )
    if not ok:
        return False, why
    try:
        primary = next(iter(final))
        dlg = None
        for _ in range(40):
            handle = page.evaluate_handle(ui._FIND_DIALOG_JS, primary)
            dlg = handle.as_element()
            if dlg is not None:
                break
            page.wait_for_timeout(100)
        if dlg is None:
            return False, "no_dialog_with_unit_input"
        inputs = dlg.query_selector_all("input.unitAmount, input[name^='t']")
        seen = set()
        for inp in inputs:
            name = inp.get_attribute("name") or ""
            if not re.fullmatch(r"t\d+", name):
                continue
            seen.add(name)
            if inp.is_visible():
                inp.fill(str(int(final.get(name, 0))), timeout=3000)
                inp.dispatch_event("change")
                inp.dispatch_event("blur")
            elif name in final:
                return False, f"unit_input_hidden:{name}"
        if not set(final).issubset(seen):
            return False, "unit_input_missing"
        save = dlg.query_selector('button.save, button[type="submit"].save, button[type="submit"]:not(.delete)')
        if save is None:
            return False, "no_save_btn"
        save.click(timeout=3000)
        ui.wait_dialogs_closed(page, max_polls=30, step_ms=100)
        return True, ""
    finally:
        ui.dismiss_open_dialogs(page)


def _recreate_unsendable_row(page, list_id, current: dict, final: dict) -> tuple[bool, str]:
    """Replace an unsendable non-oasis row that the game refuses to edit, only when nothing is in flight."""
    from travian.modules import farm_disposition as disp
    from travian.modules.farm_list import activate_slot, deactivate_slot
    from travian.modules.target_admission import write_decision

    x, y = current.get("x"), current.get("y")
    if x is None or y is None:
        return False, "replacement_unknown_coordinates"
    current = _fresh(page, list_id, x=x, y=y)
    if not current.get("found") or current.get("slot_id") is None:
        return False, "replacement_row_missing"
    if int(current.get("running") or 0) > 0:
        return False, "replacement_waits_for_inflight"
    if _kind(str(current.get("list_name") or "")) == "oasis":
        return False, "replacement_oasis_unsupported"
    decision = write_decision(page, x, y, operation="add", list_id=int(list_id))
    if decision.blocked:
        return False, "replacement_admission_blocked"
    sid = current["slot_id"]
    sid = int(sid) if str(sid).isdigit() else sid
    was_active = bool(current.get("active"))
    original_active = was_active or bool(getattr(_local, "original_active", False))
    if was_active and not deactivate_slot(page, int(list_id), sid):
        return False, "replacement_deactivate_failed"
    if not disp._delete(page, int(list_id), sid):
        return False, "replacement_delete_failed"
    add = inspect.unwrap(disp._add_row)
    _local.current = {"target": dict(final), "list_id": int(list_id)}
    try:
        added = False
        for _ in range(2):
            existing = _fresh(page, list_id, x=x, y=y)
            if existing.get("found"):
                added = ledger.clean(existing.get("troops")) == final
                break
            if add(page, int(list_id), int(x), int(y), dict(final)):
                added = True
                break
    finally:
        _local.current = None
    if not added:
        existing = _fresh(page, list_id, x=x, y=y)
        added = bool(existing.get("found") and ledger.clean(existing.get("troops")) == final)
    if not added:
        print(f"troop gateway replacement lost row list={list_id} {x}|{y} troops={final}", flush=True)
        return False, "replacement_add_failed"
    new = _fresh(page, list_id, x=x, y=y)
    new_id = new.get("slot_id")
    if new_id is None:
        return False, "replacement_readback_missing"
    _local.replacement = (str(list_id), str(sid), int(new_id) if str(new_id).isdigit() else new_id)
    print(
        f"troop gateway replaced unsendable row list={list_id} {x}|{y} old_slot={sid} "
        f"new_slot={new_id} deleted=1 added=1 troops={final}",
        flush=True,
    )
    if original_active and not new.get("active"):
        mapping = _local.replacement
        opened = activate_slot(page, int(list_id), int(new_id) if str(new_id).isdigit() else new_id)
        _local.replacement = mapping
        if not opened:
            return True, "replacement_added_inactive"
    return True, "replaced"


def _recover_edit(page, list_id, row, current, final, supply, list_name):
    """Recover an edit whose saved value did not match, using verified UI operations."""
    rx, ry = row.get("x"), row.get("y")
    sid = current.get("slot_id") or row.get("slot_id")
    notes = []
    if not current.get("found") or sid is None:
        return current, notes
    try:
        ok, why = _retry_edit_with_playwright(page, list_id, int(sid) if str(sid).isdigit() else sid, final)
        notes.append(f"playwright_retry={ok}:{why}")
    except Exception as exc:
        notes.append(f"playwright_retry={type(exc).__name__}")
    current = _fresh(page, list_id, x=rx, y=ry) if rx is not None else read_row(page, list_id, slot_id=sid)
    if current.get("found") and ledger.clean(current.get("troops")) == final:
        return current, notes
    valid, _ = validate(ledger.clean(current.get("troops")), supply, list_name)
    if current.get("found") and not valid:
        try:
            _local.original_active = bool(row.get("active"))
            ok, why = _recreate_unsendable_row(page, list_id, current, final)
            notes.append(f"recreate={ok}:{why}")
        except Exception as exc:
            notes.append(f"recreate={type(exc).__name__}")
        finally:
            _local.original_active = False
        current = _fresh(page, list_id, x=rx, y=ry) if rx is not None else current
    return current, notes


def execute(
    page,
    list_id: int,
    *,
    operation: str,
    target: dict,
    write: Callable[[dict], Any],
    failure: Any,
    succeeded: Callable[[Any], bool],
    slot_id=None,
    x=None,
    y=None,
    single: bool = False,
    allow_adjust: bool = True,
    active: bool = True,
) -> Any:
    """Validate, write, read back and persist one farm-list troop write."""
    nested = _nested()
    if nested is not None:
        # Replacement delete/add is part of the outer edit; the outer gateway verifies it.
        check = ledger.clean(target)
        if check != nested["target"]:
            return failure("nested_write_outside_gateway") if callable(failure) else failure
        return write(dict(check))

    row = read_row(page, list_id, slot_id=slot_id, x=x, y=y)
    vid = row.get("village_id")
    before = ledger.clean(row.get("troops")) if row.get("found") and row.get("troops") is not None else None
    rx = row.get("x") if row.get("x") is not None else x
    ry = row.get("y") if row.get("y") is not None else y
    requested = ledger.clean(target)
    supply = supply_for(page, vid)
    list_name = str(row.get("list_name") or "")
    reason = _caller_reason(operation)
    final = dict(requested)
    detail = ""

    ok, why = validate(final, supply, list_name)

    # Protect trimmed non-oasis rows from being raised again by another optimizer.
    cap_key = f"{list_id}:{rx}:{ry}"
    row_caps = ((supply or {}).get("allocation") or {}).get("row_caps") or {}
    capped = row_caps.get(cap_key)
    requested_for_cap = final
    if capped and operation == "edit" and _kind(list_name) == "non":
        limited = dict(final)
        for u, n in final.items():
            if u in capped and n > int(capped[u]):
                limited[u] = int(capped[u])
        if limited != final:
            final = ledger.clean(limited)
            detail = f"ledger_row_cap requested={requested}"
            ok, why = validate(final, supply, list_name)

    if not ok and allow_adjust and supply:
        corrected = normalize(final, supply, list_name, single=single)
        if corrected:
            detail = (detail + "; " if detail else "") + f"corrected {why}; requested={requested}"
            final = corrected
            ok, why = validate(final, supply, list_name)

    floor_refused = ""
    if ok and supply and final:
        floored, floor_note = enforce_attack_floor(final, supply, list_name)
        if floored is None:
            floor_refused = floor_note
            ok, why = False, floor_note
        elif floored != final:
            detail = (detail + "; " if detail else "") + f"attack_floor {floor_note}"
            final = floored
            ok, why = validate(final, supply, list_name)
            if not ok and str(why).startswith("over_affordable"):
                # The floor may exceed an allocation budget while staying within owned troops.
                owned = ledger.clean(supply.get("total") or {})
                if all(n <= int(owned.get(u, 0)) for u, n in final.items()) and not below_attack_floor(final, supply.get("tribe")):
                    ok, why = True, "ok"

    wid = _insert(
        village_id=vid, list_id=list_id, slot_id=slot_id if slot_id is not None else row.get("slot_id"),
        x=rx, y=ry, operation=operation, before=before, requested=requested,
        reason=reason, detail=detail,
    )

    def fail(message: str):
        return failure(message) if callable(failure) else failure

    def deactivate_if_needed(current: dict):
        sid = current.get("slot_id") if current.get("slot_id") is not None else slot_id
        if sid is None:
            return
        current_troops = ledger.clean(current.get("troops"))
        valid_now, _ = validate(current_troops, supply, list_name)
        if current.get("found") and current.get("active") is not False and not valid_now:
            try:
                from travian.modules.farm_list import deactivate_slot
                closed = deactivate_slot(page, int(list_id), sid if not str(sid).isdigit() else int(sid))
                print(f"troop gateway closed unsendable list={list_id} {rx}|{ry} -> {closed or 'failed'}", flush=True)
            except Exception as exc:
                print(f"troop gateway close failed list={list_id} {rx}|{ry}: {type(exc).__name__}", flush=True)

    if not ok:
        _finish(wid, "rejected", before, why)
        print(f"troop gateway rejected list={list_id} {rx}|{ry} village={vid} requested={requested} reason={why}", flush=True)
        deactivate_if_needed(row)
        return fail(f"troop_gateway:{why}")

    _local.current = {"target": dict(final), "list_id": int(list_id)}
    try:
        try:
            result = write(dict(final))
        except BaseException as exc:
            _finish(wid, "error", None, f"{type(exc).__name__}: {exc}")
            raise
    finally:
        _local.current = None

    wrote = bool(succeeded(result))
    lookup = dict(slot_id=slot_id, x=rx, y=ry) if operation == "edit" and slot_id is not None else dict(x=rx, y=ry)
    after = {}
    actual = None
    for attempt in range(6 if wrote else 1):
        after = read_row(page, list_id, **lookup)
        actual = ledger.clean(after.get("troops")) if after.get("found") and after.get("troops") is not None else None
        if actual == final:
            break
        if wrote and attempt < 5:
            try:
                page.wait_for_timeout(200)
            except Exception:
                break
    if actual != final and operation == "edit" and rx is not None:
        # A replacement after a missing edit dialog creates a new slot id.
        other = read_row(page, list_id, x=rx, y=ry)
        if other.get("found") and ledger.clean(other.get("troops")) == final:
            after, actual = other, ledger.clean(other.get("troops"))
    if actual != final and (wrote or after.get("found")):
        fresh = _fresh(page, list_id, x=rx, y=ry) if rx is not None else _fresh(page, list_id, **lookup)
        after = fresh
        actual = ledger.clean(fresh.get("troops")) if fresh.get("found") and fresh.get("troops") is not None else None

    recovery_notes = []
    if actual != final and operation == "edit" and after.get("found") and hasattr(page, "evaluate_handle"):
        after, recovery_notes = _recover_edit(page, list_id, row, after, final, supply, list_name)
        actual = ledger.clean(after.get("troops")) if after.get("found") and after.get("troops") is not None else None

    sid = after.get("slot_id") if after.get("slot_id") is not None else slot_id
    if actual == final and recovery_notes:
        new_sid = sid
        extra = "; ".join(recovery_notes)
        replaced_inactive = "replacement_added_inactive" in extra
        _finish(wid, "verified", actual, extra, slot_id=new_sid)
        if replaced_inactive:
            return fail("troop_gateway:replacement_added_inactive")
        return (True, "") if isinstance(result, tuple) else (True if isinstance(result, bool) else result)
    if actual == final and wrote:
        _finish(wid, "verified", actual, f"written={final}" if detail else "", slot_id=sid)
        return result

    # If the underlying UI said it failed but the game actually stores the requested value,
    # the read-back is authoritative only for edits; additions also require their deactivation step.
    if actual == final and operation == "edit":
        _finish(wid, "verified", actual, f"ui_reported={result}", slot_id=sid)
        return (True, "") if isinstance(result, tuple) else (True if isinstance(result, bool) else result)

    status = "readback_mismatch" if wrote else "write_failed"
    _finish(wid, status, actual, f"result={result}; expected={final}" + ("; " + "; ".join(recovery_notes) if recovery_notes else ""), slot_id=sid)
    print(
        f"troop gateway {status} list={list_id} {rx}|{ry} before={before} expected={final} after={actual}",
        flush=True,
    )
    if after:
        deactivate_if_needed(after)
    return fail(f"troop_gateway:{status}")


def reconcile_pending(page) -> dict:
    """Resolve writes interrupted before their read-back was saved, using a fresh game view."""
    with ledger.connect() as c:
        pending = [dict(r) for r in c.execute(
            "SELECT * FROM troop_writes WHERE status='pending' ORDER BY id"
        ).fetchall()]
    if not pending:
        return {"verified": 0, "unresolved": 0}

    from travian.modules.farm_list import open_farm_lists
    open_farm_lists(page, fresh=True)
    verified = unresolved = 0
    for w in pending:
        if w["x"] is not None and w["y"] is not None:
            row = read_row(page, w["list_id"], x=w["x"], y=w["y"])
        else:
            row = read_row(page, w["list_id"], slot_id=w["slot_id"])
        found = bool(row.get("found")) and row.get("troops") is not None
        actual = ledger.clean(row.get("troops")) if found else None
        requested = ledger.clean(json.loads(w["requested_json"] or "{}"))

        with ledger.connect() as c:
            later = c.execute(
                """SELECT id,status,after_json FROM troop_writes
                   WHERE id>? AND list_id=? AND x IS ? AND y IS ? AND status='verified'
                   ORDER BY id LIMIT 1""",
                (w["id"], w["list_id"], w["x"], w["y"]),
            ).fetchone()

        when = datetime.fromtimestamp(time.time(), ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds")
        if found and actual == requested:
            status = "verified"
            detail = f"reconciled interrupted write at {when}: live={actual}"
        elif later is not None:
            status = "superseded"
            detail = f"reconciled interrupted write at {when}: later verified write={later['id']}; live={actual}"
        elif found:
            status = "readback_mismatch"
            detail = f"reconciled interrupted write at {when}: expected={requested}; live={actual}"
        else:
            # Only mark a row missing when the containing list itself was read successfully.
            try:
                from travian.modules.farm_list import list_farm_lists
                known = {str(f.get("id")) for f in (list_farm_lists(page) or []) if isinstance(f, dict)}
            except Exception:
                known = set()
            if str(w["list_id"]) not in known:
                unresolved += 1
                continue
            # A list can exist while part of its UI is not rendered; don't invent a result
            # unless this was an addition that never appeared.
            if w["operation"] == "add":
                status = "write_failed"
                detail = f"reconciled interrupted addition at {when}: row not found"
            else:
                status = "interrupted"
                detail = f"reconciled interrupted write at {when}: row no longer present"
        _finish(int(w["id"]), status, actual, detail, slot_id=row.get("slot_id") if found else None)
        if status == "verified":
            verified += 1
        print(
            f"troop gateway reconciled id={w['id']} list={w['list_id']} {w['x']}|{w['y']} "
            f"status={status} live={actual}",
            flush=True,
        )
    return {"verified": verified, "unresolved": unresolved}


def last_replacement(list_id, slot_id):
    value = getattr(_local, "replacement", None)
    _local.replacement = None
    if value and value[0] == str(list_id) and value[1] == str(slot_id):
        return value[2]
    return None


def activation_allowed(page, list_id, slot_id) -> bool:
    """A row may be opened only with troops its source village can send."""
    row = read_row(page, list_id, slot_id=slot_id)
    if not row.get("found") or row.get("troops") is None:
        return True
    supply = supply_for(page, row.get("village_id"))
    if supply is None:
        return False
    current = ledger.clean(row.get("troops"))
    ok, why = validate(current, supply, str(row.get("list_name") or ""))
    if ok and below_attack_floor(current, supply.get("tribe")):
        ok, why = False, "below_attack_floor"
    if ok:
        return True
    fixed = normalize(ledger.clean(row.get("troops")), supply, str(row.get("list_name") or ""))
    if fixed:
        lifted, _note = enforce_attack_floor(fixed, supply, str(row.get("list_name") or ""))
        fixed = lifted or {}
    if not fixed:
        print(f"troop gateway denied activation list={list_id} slot={slot_id}: {why}", flush=True)
        return False
    from travian.modules.manual_farm_optimizer import _edit_manual_slot_troops_ui
    _local.replacement = None
    unit = next(iter(fixed))
    with write_reason(f"repair_before_activation:{why}"):
        changed, detail = _edit_manual_slot_troops_ui(
            page, int(list_id), slot_id, unit=unit, troops=int(fixed[unit]), troops_map=fixed)
    if not changed:
        print(f"troop gateway denied activation list={list_id} slot={slot_id}: {why}; repair={detail}", flush=True)
    return bool(changed)


def single_unit_gateway(operation: str):
    """Decorate legacy single-unit add/edit functions with the same write gateway."""
    def decorate(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            a = bound.arguments
            page = a["page"]
            list_id = a["list_id"]
            from travian.modules.target_admission import write_decision
            op = "add" if operation == "add" else ("keep" if a.get("active", True) else "update")
            if operation == "add" and a.get("list_name") is not None:
                from travian.automations.dead_farm import is_managed_dead_farm_list
                if not is_managed_dead_farm_list(a["list_name"], prefix=a.get("list_prefix", "auto-dead")):
                    raise ValueError(f"Refusing to add slot to non-managed farm list: {a['list_name']!r}")
            if a.get("x") is not None and a.get("y") is not None:
                if write_decision(page, a["x"], a["y"], operation=op, list_id=list_id,
                                  list_name=a.get("list_name")).blocked:
                    return False
            unit = a.get("unit")
            count = a.get("troops")
            target = {}
            if unit and count is not None:
                try:
                    if int(count) > 0:
                        target = {str(unit): int(count)}
                except (TypeError, ValueError):
                    target = {}
            elif not unit and count is not None:
                # Missing unit: let normalize choose an owned unit, preserving the requested size.
                target = {}

            def run(final):
                u = next(iter(final))
                a["unit"] = u
                a["troops"] = int(final[u])
                return fn(*bound.args, **bound.kwargs)

            # Preserve size when the caller omitted the unit by selecting from supply first.
            if not target and count is not None:
                try:
                    requested_count = int(count)
                except (TypeError, ValueError):
                    requested_count = 0
                if requested_count > 0:
                    row = read_row(page, list_id, slot_id=a.get("slot_id"), x=a.get("x"), y=a.get("y"))
                    supply = supply_for(page, row.get("village_id"))
                    chosen = normalize({}, supply, str(row.get("list_name") or a.get("list_name") or ""), single=True)
                    if chosen:
                        u = next(iter(chosen))
                        target = {u: requested_count}

            nested = _nested()
            if nested is not None and not target:
                return False
            return execute(
                page, int(list_id), operation=operation, target=target, write=run,
                failure=False, succeeded=bool,
                slot_id=a.get("slot_id"), x=a.get("x"), y=a.get("y"),
                single=True, active=bool(a.get("active", True)),
            )
        return wrapped
    return decorate


def multi_add_gateway(fn):
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        a = bound.arguments
        from travian.modules.target_admission import write_decision
        if write_decision(a["page"], a["x"], a["y"], operation="add", list_id=a["list_id"]).blocked:
            return False

        def run(final):
            a["troops"] = dict(final)
            return fn(*bound.args, **bound.kwargs)

        return execute(
            a["page"], int(a["list_id"]), operation="add", target=ledger.clean(a.get("troops") or {}),
            write=run, failure=False, succeeded=bool, x=a["x"], y=a["y"], active=False,
        )
    return wrapped
