"""1-hour recent raid report fast-track & loss-pause evaluator for dead farms.

Parses Travian T4.6 position_details.php report rows and shared/own raid reports:
- If any raid report within max_age_minutes (default 60) shows attacker losses
  (iReport2 / iReport3 or casualties > 0): pause/deactivate the target.
- Else if the latest raid report is within max_age_minutes AND has zero attacker
  losses (iReport1 and casualties == 0): fast-track the target with the same
  troop count (respecting attack < 60 -> min 2, global dedupe, and exclusions).
- If the latest raid report is older than max_age_minutes: do not fast-track.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser

from travian.modules.dead_farm_combat import TRIBE_UNITS, get_unit_stats, min_troops_for_unit
from travian.modules.dead_farm_combat import is_raiding_unit, raiding_unit_score

_IREPORT_RE = re.compile(r"\biReport(\d+)\b")
_CARRY_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
_TIME_HM_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")
_DATE_YMD_RE = re.compile(r"(\d{2,4})[./-](\d{1,2})[./-](\d{1,2})")
_BIG_TRIBE_RE = re.compile(r"bigTribe(\d+)")

_RAID_OUTCOMES = {
    1: "win_no_loss",
    2: "win_with_loss",
    3: "lost",
}
_SCOUT_CODES = {15, 16, 17, 18, 19}


@dataclass(frozen=True)
class PositionReportEntry:
    href: str
    report_code: int
    outcome: str  # "win_no_loss" | "win_with_loss" | "lost" | "scout" | "other"
    time_text: str
    age_minutes: float | None
    loot: int | None = None
    carry: int | None = None


@dataclass(frozen=True)
class RecentReportDecision:
    decision: str  # "fast_track" | "pause_loss" | "none"
    reason: str
    report_href: str | None = None
    age_minutes: float | None = None
    carry: int | None = None
    loot: int | None = None


@dataclass(frozen=True)
class SharedRaidIntel:
    attacker_tribe: int | None
    unit: str | None
    troops: int
    total_losses: int
    total_carry: int


def parse_report_age_minutes(time_text: str, *, now_dt: datetime | None = None) -> float | None:
    """Parse Travian report timestamp text into age in minutes relative to now_dt."""
    text = (time_text or "").strip()
    if not text:
        return None
    now = now_dt or datetime.now()
    hm = _TIME_HM_RE.search(text)
    if not hm:
        return None
    hour, minute = int(hm.group(1)), int(hm.group(2))
    second = int(hm.group(3)) if hm.group(3) else 0
    low = text.lower()

    if "today" in low or "今天" in text:
        rep_dt = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
        # If clock skew puts report slightly ahead by > 12h, treat as yesterday
        if (rep_dt - now).total_seconds() > 12 * 3600:
            rep_dt -= timedelta(days=1)
    elif "yesterday" in low or "昨天" in text:
        rep_dt = (now - timedelta(days=1)).replace(hour=hour, minute=minute, second=second, microsecond=0)
    else:
        dm = _DATE_YMD_RE.search(text)
        if not dm:
            return None
        a, b, c = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        if a > 31 or (a == now.year % 100 and b <= 12 and c <= 31 and "/" in text):
            year = a + 2000 if a < 100 else a
            month, day = b, c
        elif c > 31 or "." in text:
            day, month = a, b
            year = c + 2000 if c < 100 else c
        else:
            year = a + 2000 if a < 100 else a
            month, day = b, c
        try:
            rep_dt = datetime(year, month, day, hour, minute, second, tzinfo=now.tzinfo)
        except ValueError:
            return None

    age_min = (now - rep_dt).total_seconds() / 60.0
    if age_min < -5.0:
        return None
    return max(0.0, age_min)


class _PositionReportsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_tr = False
        self.cur_code: int | None = None
        self.cur_href: str | None = None
        self.cur_time: str = ""
        self.cur_carry: tuple[int, int] | None = None
        self.in_a = False
        self.a_buf: list[str] = []
        self.a_href: str = ""
        self.rows: list[tuple[str, int, str, tuple[int, int] | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag == "tr":
            self.in_tr = True
            self.cur_code = None
            self.cur_href = None
            self.cur_time = ""
            self.cur_carry = None
        elif self.in_tr and tag == "img":
            cls = amap.get("class", "")
            alt = amap.get("alt", "")
            m = _IREPORT_RE.search(cls)
            if m:
                self.cur_code = int(m.group(1))
            cm = _CARRY_RE.search(alt)
            if cm and ("carry" in cls.lower() or "reportinfo" in cls.lower()):
                self.cur_carry = (int(cm.group(1)), int(cm.group(2)))
        elif self.in_tr and tag == "a":
            href = amap.get("href", "")
            if "report" in href and "id=" in href:
                self.in_a = True
                self.a_href = href
                self.a_buf = []
                if self.cur_href is None:
                    self.cur_href = href

    def handle_data(self, data: str) -> None:
        if self.in_a:
            self.a_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.in_a:
            self.in_a = False
            txt = "".join(self.a_buf).strip()
            if txt and not self.cur_time:
                self.cur_time = txt
            self.a_buf = []
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            if self.cur_href and self.cur_code is not None:
                self.rows.append((self.cur_href, self.cur_code, self.cur_time, self.cur_carry))


def parse_position_reports_html(
    html: str,
    *,
    now_dt: datetime | None = None,
) -> list[PositionReportEntry]:
    """Extract report rows from position_details.php HTML."""
    p = _PositionReportsParser()
    p.feed(html or "")
    out: list[PositionReportEntry] = []
    for href, code, ttext, carry_pair in p.rows:
        if code in _RAID_OUTCOMES:
            outcome = _RAID_OUTCOMES[code]
        elif code in _SCOUT_CODES:
            outcome = "scout"
        else:
            outcome = "other"
        age = parse_report_age_minutes(ttext, now_dt=now_dt)
        out.append(
            PositionReportEntry(
                href=href,
                report_code=code,
                outcome=outcome,
                time_text=ttext,
                age_minutes=age,
                loot=carry_pair[0] if carry_pair else None,
                carry=carry_pair[1] if carry_pair else None,
            )
        )
    return out


def evaluate_recent_reports(
    entries: list[PositionReportEntry],
    *,
    max_age_minutes: float = 60.0,
) -> RecentReportDecision:
    """Decide whether a village's recent raid reports allow 1-hour fast-track or require pause.

    Rules:
    - Only raid reports within max_age_minutes (default 60) are eligible.
    - If ANY recent raid report shows attacker losses (win_with_loss / lost): pause_loss.
    - Else if the latest raid report is <= max_age_minutes and win_no_loss: fast_track.
    - Otherwise: none (fall back to standard scouting).
    """
    limit = max(1.0, float(max_age_minutes))
    recent_raids = [
        e
        for e in entries
        if e.outcome in {"win_no_loss", "win_with_loss", "lost"}
        and e.age_minutes is not None
        and e.age_minutes <= limit
    ]
    if not recent_raids:
        return RecentReportDecision(decision="none", reason="no_raid_report_within_window")

    # Sort newest first (smallest age_minutes)
    recent_raids.sort(key=lambda e: float(e.age_minutes or 0.0))

    for e in recent_raids:
        if e.outcome in {"win_with_loss", "lost"}:
            return RecentReportDecision(
                decision="pause_loss",
                reason=f"recent_raid_loss:{e.outcome}",
                report_href=e.href,
                age_minutes=e.age_minutes,
                carry=e.carry,
                loot=e.loot,
            )

    latest = recent_raids[0]
    return RecentReportDecision(
        decision="fast_track",
        reason="recent_zero_loss_raid",
        report_href=latest.href,
        age_minutes=latest.age_minutes,
        carry=latest.carry,
        loot=latest.loot,
    )


def parse_shared_raid_report_html(html: str) -> SharedRaidIntel | None:
    """Parse attacker tribe, sent troops (t1..t6), and losses from a T4.6 raid report."""
    text = html or ""
    atk_idx = text.find("role attacker")
    if atk_idx < 0:
        atk_idx = text.find("attacker")
    def_idx = text.find("role defender", max(0, atk_idx))
    atk_slice = text[atk_idx:def_idx] if (atk_idx >= 0 and def_idx > atk_idx) else text

    tribe_m = _BIG_TRIBE_RE.search(atk_slice)
    tribe = int(tribe_m.group(1)) if tribe_m else None

    # Extract numeric rows inside tbody.units
    tbody_m = re.search(r'<tbody[^>]*class="[^"]*units[^"]*"[^>]*>(.*?)</tbody>', atk_slice, re.S | re.I)
    if not tbody_m:
        return None
    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", tbody_m.group(1), re.S | re.I)
    num_rows: list[list[int]] = []
    for tr in trs:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        vals: list[int] = []
        for td in tds:
            clean = re.sub(r"<[^>]+>", "", td).strip().replace(",", "").replace(".", "")
            clean = re.sub(r"[‬‭\s]+", "", clean)
            if clean.isdigit():
                vals.append(int(clean))
        if len(vals) >= 6:
            num_rows.append(vals)

    if not num_rows:
        return None
    sent = num_rows[0]
    losses = num_rows[1] if len(num_rows) >= 2 else [0] * len(sent)
    total_losses = sum(losses)

    best_unit: str | None = None
    best_count = 0
    total_carry = 0
    for idx in range(min(6, len(sent))):
        cnt = sent[idx]
        if cnt <= 0:
            continue
        uname = f"t{idx + 1}"
        stats = get_unit_stats(tribe, uname) if tribe else None
        if stats and stats["category"] != "scout":
            total_carry += cnt * int(stats["carry"])
            if cnt > best_count:
                best_count = cnt
                best_unit = uname
        elif best_unit is None:
            best_unit = uname
            best_count = cnt

    if best_unit is None or best_count <= 0:
        return None
    return SharedRaidIntel(
        attacker_tribe=tribe,
        unit=best_unit,
        troops=best_count,
        total_losses=total_losses,
        total_carry=total_carry,
    )


def map_prior_raid_troops(
    intel: SharedRaidIntel,
    raider_tribe: int,
    available_troops: dict[str, int],
    *,
    max_wave_troops: int = 50,
    allow_under_surplus: bool = True,
) -> tuple[str, int] | None:
    """Map prior zero-loss raid troop count to our raiding village, obeying min_troops_for_unit.

    When allow_under_surplus=True, still returns a valid (unit, want) pair even when current
    available_troops is below want (or 0) so qualified fast-track targets can be added to the
    farm list first, preferring units the village actually has before falling back to the
    tribe's best standard raiding unit.
    """
    if intel.total_losses > 0 or intel.troops <= 0:
        return None
    cap = max(2, int(max_wave_troops))

    same_tribe_candidate: tuple[str, int, int] | None = None
    if intel.attacker_tribe == raider_tribe and intel.unit:
        stats = get_unit_stats(raider_tribe, intel.unit)
        if stats and is_raiding_unit(raider_tribe, intel.unit):
            avail = int(available_troops.get(intel.unit, 0) or 0)
            floor = min_troops_for_unit(raider_tribe, intel.unit)
            want = max(floor, min(int(intel.troops), cap))
            if avail >= want:
                return intel.unit, want
            same_tribe_candidate = (intel.unit, want, avail)

    tribe_units = TRIBE_UNITS.get(raider_tribe, {})
    target_carry = max(0, int(intel.total_carry))
    best_enough: tuple[float, str, int] | None = None
    best_roster: tuple[float, str, int] | None = None
    best_standard: tuple[float, str, int] | None = None
    owned_units = {
        u for u, c in (available_troops or {}).items()
        if int(c or 0) > 0 and is_raiding_unit(raider_tribe, u)
    }
    for unit, stats in tribe_units.items():
        if not is_raiding_unit(raider_tribe, unit):
            continue
        if owned_units and unit not in owned_units:
            continue
        avail = int(available_troops.get(unit, 0) or 0)
        floor = min_troops_for_unit(raider_tribe, unit)
        if target_carry > 0:
            want = max(floor, min(math.ceil(target_carry / int(stats["carry"])), cap))
        else:
            want = max(floor, min(int(intel.troops), cap))
        score = raiding_unit_score(raider_tribe, unit)
        if avail >= want:
            if best_enough is None or score > best_enough[0]:
                best_enough = (score, unit, want)
        if avail > 0:
            if best_roster is None or score > best_roster[0]:
                best_roster = (score, unit, want)
        if best_standard is None or score > best_standard[0]:
            best_standard = (score, unit, want)

    if best_enough is not None:
        return best_enough[1], best_enough[2]
    if not allow_under_surplus:
        return None
    if same_tribe_candidate is not None and same_tribe_candidate[2] > 0:
        return same_tribe_candidate[0], same_tribe_candidate[1]
    if best_roster is not None:
        return best_roster[1], best_roster[2]
    if same_tribe_candidate is not None:
        return same_tribe_candidate[0], same_tribe_candidate[1]
    if best_standard is not None:
        return best_standard[1], best_standard[2]
    return None
