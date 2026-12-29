import functools
from travian.store import load, update


def with_natars_allowed(fn):
    """Run a legacy observation/cranny test under the optional exclude_natars=False setting."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        params = (load().get("params") or {}).get("dead_farm") or {}
        existed = "exclude_natars" in params
        old = params.get("exclude_natars")

        def set_off(data):
            data.setdefault("params", {}).setdefault("dead_farm", {})["exclude_natars"] = False

        def restore(data):
            d = data.setdefault("params", {}).setdefault("dead_farm", {})
            if existed:
                d["exclude_natars"] = old
            else:
                d.pop("exclude_natars", None)

        update(set_off)
        try:
            from travian.modules import target_admission
            target_admission.invalidate()
            return fn(*args, **kwargs)
        finally:
            update(restore)
            from travian.modules import target_admission
            target_admission.invalidate()
    return wrapper
