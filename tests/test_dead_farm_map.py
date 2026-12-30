"""Unit tests for dead_farm_map: map.sql fetcher, parser, SQLite store, seeder, and detector."""

from __future__ import annotations

import gzip
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import (
    DeadFarmStore,
    MapSqlFetchError,
    build_map_sql_url,
    decode_map_sql,
    parse_map_sql,
    toroidal_distance,
)


SAMPLE_SQL_DAY1 = """
# Travian map.sql export
INSERT INTO \x60x_world\x60 VALUES (1001,10,10,1,101,'Dead''s Village',501,'DeadPlayer',0,'',120,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1002,12,10,2,102,'Active Village',502,'ActivePlayer',0,'',150,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1003,15,10,3,103,'Ally Village',503,'AllyPlayer',77,'MYALLY',200,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1004,16,10,5,104,'Natar Village',1,'Natars',0,'',300,NULL,FALSE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1005,-199,0,1,105,'Wrap Village',505,'WrapPlayer',0,'',80,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1006,20,10,1,106,'Multi Main',506,'MultiActive',0,'',100,NULL,TRUE,FALSE,FALSE,0),(1007,21,10,1,107,'Multi Second',506,'MultiActive',0,'',50,NULL,FALSE,FALSE,FALSE,0);
"""

SAMPLE_SQL_DAY2 = """
INSERT INTO \x60x_world\x60 VALUES (1001,10,10,1,101,'Dead''s Village',501,'DeadPlayer',0,'',120,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1002,12,10,2,102,'Active Village',502,'ActivePlayer',0,'',155,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1003,15,10,3,103,'Ally Village',503,'AllyPlayer',77,'MYALLY',200,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1004,16,10,5,104,'Natar Village',1,'Natars',0,'',300,NULL,FALSE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1005,-199,0,1,105,'Wrap Village',505,'WrapPlayer',0,'',80,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1006,20,10,1,106,'Multi Main',506,'MultiActive',0,'',100,NULL,TRUE,FALSE,FALSE,0),(1007,21,10,1,107,'Multi Second',506,'MultiActive',0,'',60,NULL,FALSE,FALSE,FALSE,0);
"""

SAMPLE_SQL_DAY3 = """
INSERT INTO \x60x_world\x60 VALUES (1001,10,10,1,101,'Dead''s Village',501,'DeadPlayer',0,'',120,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1002,12,10,2,102,'Active Village',502,'ActivePlayer',0,'',160,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1003,15,10,3,103,'Ally Village',503,'AllyPlayer',77,'MYALLY',200,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1004,16,10,5,104,'Natar Village',1,'Natars',0,'',300,NULL,FALSE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1005,-199,0,1,105,'Wrap Village',505,'WrapPlayer',0,'',80,NULL,TRUE,FALSE,FALSE,0);
INSERT INTO \x60x_world\x60 VALUES (1006,20,10,1,106,'Multi Main',506,'MultiActive',0,'',100,NULL,TRUE,FALSE,FALSE,0),(1007,21,10,1,107,'Multi Second',506,'MultiActive',0,'',65,NULL,FALSE,FALSE,FALSE,0);
"""


class MapSqlUrlAndDecodeTests(unittest.TestCase):
    def test_build_map_sql_url_accepts_official_travian_hosts(self):
        self.assertEqual(
            build_map_sql_url("https://ts6.x1.international.travian.com/dorf1.php"),
            "https://ts6.x1.international.travian.com/map.sql",
        )
        self.assertEqual(
            build_map_sql_url("ts11.x1.asia.travian.com"),
            "https://ts11.x1.asia.travian.com/map.sql",
        )

    def test_build_map_sql_url_rejects_unsafe_urls(self):
        for bad in (
            "http://ts6.x1.international.travian.com",
            "https://evil.example.com",
            "https://user:pass@ts6.x1.international.travian.com",
            "https://ts6.x1.international.travian.com:8443",
        ):
            with self.assertRaises(MapSqlFetchError):
                build_map_sql_url(bad)

    def test_decode_plain_and_gzip(self):
        raw = "INSERT INTO x_world VALUES (1,0,0,1,1,'V',2,'P',0,'',10);"
        self.assertEqual(decode_map_sql(raw.encode("utf-8")), raw)
        gz = gzip.compress(raw.encode("utf-8"))
        self.assertEqual(decode_map_sql(gz), raw)
        with self.assertRaises(MapSqlFetchError):
            decode_map_sql(b"\x1f\x8bnot-valid-gzip")


class MapSqlParserAndDistanceTests(unittest.TestCase):
    def test_parse_map_sql_handles_multi_row_and_escaped_quotes(self):
        villages = parse_map_sql(SAMPLE_SQL_DAY1)
        self.assertEqual(len(villages), 7)
        first = villages[0]
        self.assertEqual(first.village_id, 101)
        self.assertEqual(first.village_name, "Dead's Village")
        self.assertTrue(first.is_capital)
        self.assertIsNone(first.alliance_id)
        self.assertEqual(villages[2].alliance_id, 77)
        self.assertEqual(villages[2].alliance_name, "MYALLY")

    def test_toroidal_distance_wraps_across_map_edge(self):
        # On [-200, 200] (size 401), x=200 and x=-199 are 2 tiles apart.
        self.assertAlmostEqual(toroidal_distance(200, 0, -199, 0, map_radius=200), 2.0, places=5)
        self.assertAlmostEqual(toroidal_distance(0, 0, 3, 4, map_radius=200), 5.0, places=5)


class DeadFarmStoreAndDetectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)
        self.server = "https://ts6.x1.international.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def test_sha256_deduplication(self):
        r1 = self.store.ingest_map_sql(self.server, "2026-12-17", SAMPLE_SQL_DAY1)
        r2 = self.store.ingest_map_sql(self.server, "2026-12-17", SAMPLE_SQL_DAY1)
        self.assertFalse(r1.deduplicated)
        self.assertEqual(r1.village_count, 7)
        self.assertTrue(r2.deduplicated)
        self.assertEqual(r1.sha256, r2.sha256)

    def test_detect_3_day_dead_farms_with_exclusions_and_toroidal_distance(self):
        self.store.ingest_map_sql(self.server, "2026-12-17", SAMPLE_SQL_DAY1)
        self.store.ingest_map_sql(self.server, "2026-12-18", SAMPLE_SQL_DAY2)
        # Only 2 days so far -> empty
        self.assertEqual(self.store.detect_dead_farms(self.server, inactive_days=3), [])

        self.store.ingest_map_sql(self.server, "2026-12-19", SAMPLE_SQL_DAY3)

        # From (10, 10), DeadPlayer (101) is 0 tiles away; AllyPlayer excluded; Natars excluded;
        # ActivePlayer grew; MultiActive's second village grew so MultiActive is excluded.
        found = self.store.detect_dead_farms(
            self.server,
            origin=(10, 10),
            inactive_days=3,
            max_distance=50.0,
            excluded_alliance_names=["myally"],
        )
        self.assertEqual([c.village_id for c in found], [101, 104])

        # From (200, 0), WrapPlayer at (-199, 0) is only 2 tiles away across the toroidal edge!
        wrap_found = self.store.detect_dead_farms(
            self.server,
            origin=(200, 0),
            inactive_days=3,
            max_distance=10.0,
            excluded_alliance_ids=[77],
        )
        self.assertEqual([c.village_id for c in wrap_found], [105])
        self.assertAlmostEqual(wrap_found[0].distance, 2.0, places=3)

        # Excluding by coord or player name filters out village 101.
        none_found = self.store.detect_dead_farms(
            self.server,
            origin=(10, 10),
            inactive_days=3,
            max_distance=50.0,
            excluded_alliance_names=["MYALLY"],
            excluded_coords=[(10, 10)],
        )
        self.assertEqual([c.village_id for c in none_found], [104])  # Natars are dead farms

    def test_seed_from_directory_json_and_sqlite(self):
        snap_dir = Path(self.tmp.name) / "snaps"
        snap_dir.mkdir()
        (snap_dir / "map_2026-12-17.sql").write_text(SAMPLE_SQL_DAY1, encoding="utf-8")
        (snap_dir / "map_2026-12-18.sql.gz").write_bytes(gzip.compress(SAMPLE_SQL_DAY2.encode("utf-8")))
        res = self.store.seed_from_directory(self.server, snap_dir)
        self.assertEqual(len(res), 2)
        self.assertEqual(self.store.snapshot_dates(self.server), ["2026-12-17", "2026-12-18"])

        # Seed day 3 via JSON
        json_path = Path(self.tmp.name) / "day3.json"
        json_path.write_text(
            json.dumps({
                "2026-12-19": [
                    {
                        "field_id": 1001,
                        "x": 10,
                        "y": 10,
                        "tribe_id": 1,
                        "village_id": 101,
                        "village_name": "Dead's Village",
                        "player_id": 501,
                        "player_name": "DeadPlayer",
                        "population": 120,
                    }
                ]
            }),
            encoding="utf-8",
        )
        self.store.seed_from_json(self.server, json_path)
        self.assertEqual(self.store.snapshot_dates(self.server), ["2026-12-17", "2026-12-18", "2026-12-19"])

        # Seed into a fresh DB from a travian-tools style SQLite export
        src_db = Path(self.tmp.name) / "tt_export.sqlite3"
        with sqlite3.connect(src_db) as conn:
            conn.execute(
                """
                CREATE TABLE map_sql_villages (
                    snapshot_date TEXT, village_id INTEGER, map_field_id INTEGER,
                    x INTEGER, y INTEGER, tribe_id INTEGER, village_name TEXT,
                    player_id INTEGER, player_name TEXT, alliance_id INTEGER,
                    alliance_name TEXT, population INTEGER, is_capital INTEGER
                )
                """
            )
            conn.execute(
                "INSERT INTO map_sql_villages VALUES ('2026-12-19', 999, 999, 5, 5, 1, 'Seeded', 800, 'P', NULL, NULL, 90, 1)"
            )
        fresh = DeadFarmStore(Path(self.tmp.name) / "fresh.sqlite3")
        seeded = fresh.seed_from_sqlite(self.server, src_db)
        self.assertEqual(len(seeded), 1)
        self.assertEqual(seeded[0].village_count, 1)

    def test_raid_history_rolling_24h_and_last_raid_metrics(self):
        now = 1_700_100_000.0
        # Old raid (30h ago) -> excluded from 24h window
        self.store.record_raid(
            self.server, 101, haul_total=5000, carry_capacity=5000, sword_color="green", raided_at=now - 30 * 3600
        )
        # Two raids within 24h
        self.store.record_raid(
            self.server, 101, haul_wood=100, haul_clay=100, haul_iron=100, haul_crop=100,
            carry_capacity=500, sword_color="green", raided_at=now - 6 * 3600,
        )
        self.store.record_raid(
            self.server, 101, haul_total=200, carry_capacity=500, sword_color="yellow", raided_at=now - 600,
        )
        metrics = self.store.get_raid_metrics(self.server, 101, window_hours=24.0, now=now)
        self.assertEqual(metrics.raid_count, 2)
        self.assertEqual(metrics.total_haul, 600)
        self.assertAlmostEqual(metrics.avg_haul, 300.0)
        self.assertAlmostEqual(metrics.avg_fill_ratio, 0.6)
        self.assertTrue(metrics.any_red_or_yellow)
        self.assertEqual(metrics.last_raid_sword, "yellow")
        self.assertEqual(metrics.last_raid_haul, 200)
        self.assertAlmostEqual(metrics.last_raid_fill_ratio, 0.4)


if __name__ == "__main__":
    unittest.main()

