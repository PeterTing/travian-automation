"""Per-village canonical oasis compositions and the one-time cutover plan (Peter 17:29)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any

from travian.v2.models import OasisMeta, SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    classify_slot_is_oasis,
    clean_troops,
    is_asi,
)


@dataclass
class OasisNormalization:
    village_id: int
    list_id: int
    list_name: str
    slot_id: Any
    xy: str
    before: dict[str, int]
    after: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def row_key(village_id: int, list_id: Any, slot_id: Any, xy: str) -> str:
    return f"{village_id}:{list_id}:{slot_id}:{xy}"


def normalization_key(n: OasisNormalization) -> str:
    return row_key(n.village_id, n.list_id, n.slot_id, n.xy)


def slot_key(s: SlotRecord) -> str:
    return row_key(s.village_id, s.list_id, s.slot_id, s.xy)


def plan_oasis_normalizations(
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    targets: dict[str, TargetRecord],
    oasis_meta: dict[str, OasisMeta] | None = None,
    *,
    allow_resume: bool = False,
) -> list[OasisNormalization]:
    from travian.v2.rules import canonical_oasis_troops, oasis_cutover_started

    out: list[OasisNormalization] = []
    if not allow_resume and oasis_cutover_started():
        return out
    for s in slots:
        v = villages.get(s.village_id)
        if v is None or s.village_id in DISABLED_VILLAGES:
            continue
        if not classify_slot_is_oasis(s, oasis_meta or {}) or is_asi(targets.get(s.xy)):
            continue
        canonical = canonical_oasis_troops(v.village_id, v.name)
        before = clean_troops(s.troops)
        if canonical is not None and before != canonical:
            out.append(OasisNormalization(
                village_id=s.village_id, list_id=s.list_id, list_name=s.list_name,
                slot_id=s.slot_id, xy=s.xy, before=before, after=canonical,
            ))
    return out


def disabled_oasis_report(
    slots: list[SlotRecord], oasis_meta: dict[str, OasisMeta] | None = None
) -> dict[str, Any]:
    report: dict[str, Any] = {}
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for s in slots:
        if s.village_id in DISABLED_VILLAGES and classify_slot_is_oasis(s, oasis_meta or {}):
            t = clean_troops(s.troops)
            label = ",".join(f"{u}={n}" for u, n in sorted(t.items())) or "(empty)"
            counts[str(s.village_id)][label] += 1
    for vid, c in counts.items():
        report[vid] = {"status": "disabled_report_only", "compositions": dict(c), "total": sum(c.values())}
    return report
