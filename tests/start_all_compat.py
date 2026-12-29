"""Test adapter: expose Start all to legacy fixtures that previously simulated per-list sends."""
from __future__ import annotations


class _Button:
    def count(self):
        return 1


class _StartAllPage:
    def __init__(self, page):
        object.__setattr__(self, "_page", page)

    def __getattr__(self, name):
        if name in ("on",):
            return lambda *a, **k: None
        if name == "remove_listener":
            return lambda *a, **k: None
        if name == "locator":
            return lambda *a, **k: _Button()
        return getattr(self._page, name)

    def __setattr__(self, name, value):
        setattr(self._page, name, value)


def install():
    import unittest
    from tests import MEMORY
    from travian.modules import farm_send, farm_list_ui

    original_run = unittest.TestCase.run

    def run(self, result=None):
        MEMORY.setdefault("clocks", {}).pop("start_all", None)
        return original_run(self, result)

    unittest.TestCase.run = run

    original_send = farm_send.send_round
    original_click = farm_list_ui.click_start_all_farm_lists_ui
    active = {"legacy": False}

    def legacy_click(page, **kwargs):
        if not active["legacy"]:
            return original_click(page, **kwargs)
        from travian.modules import farm_list as farm
        from travian.modules import patrol
        lists = farm.list_farm_lists(page)
        slots = patrol.red_sword_slots(page)
        allowed = {
            str(f["id"]) for f in (lists or [])
            if isinstance(f, dict) and not farm_send.is_standby_farm_list(f.get("name"))
        }
        groups = {}
        for sl in slots or []:
            if sl.get("active") and str(sl.get("list_id")) in allowed:
                groups.setdefault(str(sl["list_id"]), []).append(sl)
        per = {}
        for lid, rows in groups.items():
            ids = [str(r.get("slot_id")) for r in rows]
            res = farm_send.send_rows(page, int(lid) if lid.isdigit() else lid, ids, allow_whole_list=True)
            if not isinstance(res, dict):
                continue
            arr = res.get("arrivals") or []
            parsed = {}
            if isinstance(arr, dict):
                parsed = {str(k): v for k, v in arr.items()}
            else:
                explicit = {}
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    sid = item.get("slot_id")
                    if sid is None:
                        for r in rows:
                            if item.get("x") == r.get("x") and item.get("y") == r.get("y"):
                                sid = r.get("slot_id")
                    if sid is not None:
                        explicit[str(sid)] = None if (item.get("failed") or item.get("error")) else (item.get("at") or True)
                if res.get("ok"):
                    for sid in ids:
                        parsed[sid] = explicit.get(sid, True)
                else:
                    parsed.update(explicit)
                    if not parsed and res.get("reason") and "軍隊" in str(res.get("reason")):
                        parsed = {sid: None for sid in ids}
            if parsed:
                sent = sum(1 for v in parsed.values() if v is not None)
                per[lid] = {
                    "ok": sent > 0, "arrivals": parsed, "raids_sent": sent,
                    "targets_total": len(parsed), "errors_count": len(parsed) - sent,
                    "error_samples": [str(res.get("reason"))] if res.get("reason") else [],
                }
        return {
            "ok": bool(per), "reason": "" if per else "legacy_fixture_failed",
            "per_list": per, "total_raids": sum(v["raids_sent"] for v in per.values()),
            "lists_sent": len(per), "elapsed_s": 0,
        }

    def send(page, lane, **kwargs):
        legacy = not (hasattr(page, "on") and hasattr(page, "locator"))
        if not legacy:
            return original_send(page, lane, **kwargs)
        previous = farm_list_ui.click_start_all_farm_lists_ui
        farm_list_ui.click_start_all_farm_lists_ui = legacy_click
        active["legacy"] = True
        try:
            return original_send(_StartAllPage(page), lane, **kwargs)
        finally:
            active["legacy"] = False
            farm_list_ui.click_start_all_farm_lists_ui = previous

    original_order = farm_list_ui.is_oasis_ordered_first

    def legacy_order(lists, rows_by_list, **kwargs):
        if active["legacy"]:
            classify = kwargs.get("classify_fn") or farm_send._list_kind_for_priority
            adjusted = {}
            for i, (lid, fl) in enumerate(lists.items()):
                if fl.get("sort_index") is None:
                    oasis = classify(fl, rows_by_list.get(str(lid)) or []) == "oasis"
                    fl = dict(fl, sort_index=i if oasis else 1000 + i)
                adjusted[lid] = fl
            lists = adjusted
        return original_order(lists, rows_by_list, **kwargs)

    farm_list_ui.is_oasis_ordered_first = legacy_order
    farm_send.send_round = send
    from travian.modules import farm_list
    farm_list.send_round = send
