"""Persistent batched read cache for oasis and map tile details."""
from __future__ import annotations

import copy
import html as html_lib
import json
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from travian.config import SERVER

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "oasis_cache.sqlite3"
REPORT_DB_PATH: Path | None = None
CACHE_TTL_SECONDS = 20 * 60
BATCH_SIZE = 12
CONCURRENCY = 4

_FETCH_JS = r"""async (arg) => {
  const out = new Array(arg.coords.length);
  let next = 0;
  async function worker() {
    while (next < arg.coords.length) {
      const i = next++;
      const [x,y] = arg.coords[i];
      const ctl = new AbortController();
      const timer = setTimeout(() => ctl.abort(), 10000);
      try {
        const r = await fetch('/api/v1/map/tile-details', {
          method:'POST', credentials:'include', cache:'no-store',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({x,y}), signal:ctl.signal
        });
        if (!r.ok) { out[i] = {x,y,error:'HTTP '+r.status}; continue; }
        const d = await r.json();
        out[i] = {x,y,html:typeof d.html === 'string' ? d.html : ''};
      } catch(e) {
        out[i] = {x,y,error:String(e && e.name || e)};
      } finally { clearTimeout(timer); }
    }
  }
  await Promise.all(Array.from({length:Math.min(arg.concurrency,arg.coords.length)},worker));
  return out;
}"""


def parse_tile(html: str, x: int, y: int) -> dict:
    from travian.modules import oasis_combat as oc

    def coord(cls: str) -> str:
        m = re.search(
            r'<span[^>]*class="[^"]*\b' + cls + r'\b[^"]*"[^>]*>(.*?)</span>',
            html or "", re.S,
        )
        if not m:
            return ""
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(1)))
        return re.sub(r"[()]", "", text).strip()

    shown = oc.oasis_page_coords({"cx": coord("coordinateX"), "cy": coord("coordinateY")})
    if shown != (int(x), int(y)):
        return {
            "status": "unreadable",
            "reason": "tile coordinates missing" if shown is None else f"stale tile shows {shown[0]}|{shown[1]}",
            "animals": {},
        }
    parsed = oc.parse_oasis_details_html(html or "")
    parsed.setdefault("oasis_type", None)
    parsed["shown"] = shown
    return parsed


class OasisCache:
    """One round's view of the persistent oasis cache."""

    def __init__(self, page, slots, state, fallback, *, enabled: bool | None = None,
                 db_path=None, report_db=None, clock=time.time):
        self.page = page
        self.slots = slots
        self.state = state
        self.fallback = fallback
        self.clock = clock
        self.db_path = Path(db_path or DB_PATH)
        self.report_db = report_db
        self.by_xy: dict[tuple[int, int], list[dict]] = {}
        for s in slots or []:
            try:
                self.by_xy.setdefault((int(s["x"]), int(s["y"])), []).append(s)
            except (KeyError, TypeError, ValueError):
                continue
        if enabled is None:
            enabled = self._supports_batch(page)
        self.enabled = bool(enabled)
        self.entries: dict[tuple[int, int], dict] = {}
        self.stats = {"hit": 0, "fetched": 0, "batches": 0, "fallback": 0,
                      "new_report": 0, "clearing_arrived": 0, "expired": 0, "missing": 0}
        self._report_ids: dict[tuple[int, int], list[int]] = {}
        self._reports_at = 0.0
        self._failed_batches = 0
        if self.enabled:
            self._load()

    @staticmethod
    def _supports_batch(page) -> bool:
        try:
            url = getattr(page, "url", None)
            if not isinstance(url, str) or not url:
                return False
            a, b = urlsplit(url), urlsplit(str(SERVER))
            return bool(a.netloc and a.netloc == b.netloc and hasattr(page, "evaluate"))
        except Exception:
            return False

    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(self.db_path), timeout=15)
        c.execute("""CREATE TABLE IF NOT EXISTS oasis_cache (
            server TEXT NOT NULL, x INTEGER NOT NULL, y INTEGER NOT NULL,
            fetched_at REAL NOT NULL, signature TEXT NOT NULL, data_json TEXT NOT NULL,
            PRIMARY KEY(server,x,y))""")
        return c

    def _load(self) -> None:
        c = None
        try:
            c = self._connect()
            cutoff = self.clock() - 86400
            for x, y, at, sig, data in c.execute(
                "SELECT x,y,fetched_at,signature,data_json FROM oasis_cache WHERE server=? AND fetched_at>=?",
                (str(SERVER), cutoff),
            ):
                self.entries[(int(x), int(y))] = {
                    "at": float(at), "signature": json.loads(sig), "data": json.loads(data)
                }
            c.execute("DELETE FROM oasis_cache WHERE fetched_at<?", (cutoff,))
            c.commit()
        except Exception as e:
            print(f"farm oasis cache load failed: {type(e).__name__}", flush=True)
        finally:
            if c is not None:
                c.close()

    def _save(self, keys) -> None:
        if not keys:
            return
        c = None
        try:
            c = self._connect()
            for xy in keys:
                e = self.entries[xy]
                c.execute(
                    """INSERT INTO oasis_cache(server,x,y,fetched_at,signature,data_json)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(server,x,y) DO UPDATE SET
                       fetched_at=excluded.fetched_at,signature=excluded.signature,data_json=excluded.data_json""",
                    (str(SERVER), xy[0], xy[1], e["at"], json.dumps(e["signature"]),
                     json.dumps(e["data"], ensure_ascii=False)),
                )
            c.commit()
        except Exception as e:
            print(f"farm oasis cache save failed: {type(e).__name__}", flush=True)
        finally:
            if c is not None:
                c.close()

    def _refresh_reports(self) -> None:
        now = self.clock()
        if self._reports_at and now - self._reports_at < 5:
            return
        self._reports_at = now
        path = self.report_db or REPORT_DB_PATH
        if path is None:
            from travian.modules.dead_farm_map import DEFAULT_DB_PATH
            path = DEFAULT_DB_PATH
        path = Path(path)
        if not path.exists():
            return
        c = None
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            # Only recent reports can invalidate an entry; cache TTL bounds the window.
            since = now - CACHE_TTL_SECONDS - 300
            targets: dict[int, list[tuple[int, int]]] = {}
            for xy, rows in self.by_xy.items():
                for s in rows:
                    if s.get("target_id") is not None:
                        try:
                            targets.setdefault(int(s["target_id"]), []).append(xy)
                        except (TypeError, ValueError):
                            pass
            if not targets:
                return
            latest: dict[tuple[int, int], list[int]] = {}
            server = str(SERVER).rstrip("/")
            for tag, sql in (
                (0, "SELECT id,village_id FROM raid_history WHERE id > (SELECT COALESCE(MAX(id),0)-20000 FROM raid_history) AND server=? AND raided_at>=?"),
                (1, "SELECT id,village_id FROM scout_reports WHERE id > (SELECT COALESCE(MAX(id),0)-5000 FROM scout_reports) AND server=? AND created_at>=?"),
            ):
                for rid, vid in c.execute(sql, (server, since)):
                    for xy in set(targets.get(int(vid), [])) if vid is not None else []:
                        v = latest.setdefault(xy, [0, 0])
                        v[tag] = max(v[tag], int(rid))
            self._report_ids = latest
        except Exception as e:
            print(f"farm oasis cache report check failed: {type(e).__name__}", flush=True)
        finally:
            if c is not None:
                c.close()

    def _signature(self, xy: tuple[int, int]) -> dict:
        from travian.modules.farm_rules import slot_color
        self._refresh_reports()
        rows = []
        for s in self.by_xy.get(xy, []):
            rows.append([str(s.get("list_id")), str(s.get("raid_at") or ""), str(slot_color(s) or "")])
        rows.sort()
        return {"rows": rows, "reports": list(self._report_ids.get(xy) or [0, 0])}

    def _clearing_arrived(self, xy: tuple[int, int], since: float, now: float) -> bool:
        from travian.modules.farm_rules import _clearing_wave_row_key
        keys = {f"{s.get('list_id')}:{xy[0]}:{xy[1]}" for s in self.by_xy.get(xy, [])}
        for wk, wave in (self.state.get("clearing_waves") or {}).items():
            if not isinstance(wave, dict):
                continue
            rk = _clearing_wave_row_key(wk, wave)
            if rk not in keys:
                # The same oasis may be present only through another row key.
                parts = str(rk or "").split(":")
                if len(parts) != 3 or parts[1:] != [str(xy[0]), str(xy[1])]:
                    continue
            sent = float(wave.get("sent_at") or 0)
            ret = float(wave.get("return_at") or 0)
            if ret > sent:
                landed = sent + (ret - sent) / 2.0
                if since <= landed and now >= landed:
                    return True
        return False

    def _invalid_reason(self, xy: tuple[int, int]) -> str | None:
        e = self.entries.get(xy)
        if e is None:
            return "missing"
        now = self.clock()
        if now < e["at"] or now - e["at"] >= CACHE_TTL_SECONDS:
            return "expired"
        if self._clearing_arrived(xy, e["at"], now):
            return "clearing_arrived"
        sig = self._signature(xy)
        old = e.get("signature") or {}
        if sig["rows"] != old.get("rows"):
            return "new_report"
        old_reports = old.get("reports") or [0, 0]
        if any(int(a) > int(b) for a, b in zip(sig["reports"], old_reports)):
            return "new_report"
        return None

    def prefetch(self, coords) -> None:
        if not self.enabled:
            return
        missing = []
        seen = set()
        for item in coords:
            try:
                if isinstance(item, dict):
                    xy = (int(item["x"]), int(item["y"]))
                else:
                    xy = (int(item[0]), int(item[1]))
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            if xy in seen:
                continue
            seen.add(xy)
            if self._invalid_reason(xy):
                missing.append(xy)
        for start in range(0, len(missing), BATCH_SIZE):
            if self._failed_batches >= 2:
                break
            chunk = missing[start:start + BATCH_SIZE]
            if not self._supports_batch(self.page):
                break
            from travian import browser_scheduler
            browser_scheduler.checkpoint("farm_list:oasis_cache:batch")
            # Capture signatures before fetching: a report arriving during the fetch
            # must invalidate this entry on the next read.
            signatures = {xy: self._signature(xy) for xy in chunk}
            started = self.clock()
            try:
                raw = self.page.evaluate(_FETCH_JS, {
                    "coords": [list(xy) for xy in chunk], "concurrency": CONCURRENCY,
                })
            except Exception as e:
                print(f"farm oasis cache batch failed: {type(e).__name__}", flush=True)
                self._failed_batches += 1
                continue
            self.stats["batches"] += 1
            saved = []
            if isinstance(raw, list):
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    try:
                        xy = (int(item["x"]), int(item["y"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if xy not in signatures or item.get("error"):
                        continue
                    parsed = parse_tile(str(item.get("html") or ""), *xy)
                    if parsed.get("status") not in ("ok", "occupied"):
                        continue
                    self.entries[xy] = {"at": started, "signature": signatures[xy], "data": parsed}
                    saved.append(xy)
            self.stats["fetched"] += len(saved)
            self._failed_batches = 0 if saved else self._failed_batches + 1
            self._save(saved)

    def peek(self, x: int, y: int) -> dict | None:
        if not self.enabled:
            return None
        xy = (int(x), int(y))
        if self._invalid_reason(xy) is not None:
            return None
        return copy.deepcopy(self.entries[xy]["data"])

    def read(self, page, x: int, y: int) -> dict:
        if not self.enabled:
            return self.fallback(page, x, y)
        xy = (int(x), int(y))
        reason = self._invalid_reason(xy)
        if reason is None:
            self.stats["hit"] += 1
            return copy.deepcopy(self.entries[xy]["data"])
        self.stats[reason] = self.stats.get(reason, 0) + 1
        self.prefetch([xy])
        if self._invalid_reason(xy) is None:
            return copy.deepcopy(self.entries[xy]["data"])
        # Unreadable batch result: use the rendered page once, preserving fail-safe parsing.
        self.stats["fallback"] += 1
        sig = self._signature(xy)
        started = self.clock()
        self.navigated = True
        result = self.fallback(page, *xy) or {}
        if result.get("status") in ("ok", "occupied"):
            self.entries[xy] = {"at": started, "signature": sig, "data": copy.deepcopy(result)}
            self._save([xy])
        return result

    navigated = False

    def summary(self) -> str:
        return " ".join(f"{k}={v}" for k, v in self.stats.items())
