"""Exercise the actual Charge Level SQL with a separate bucket/window calculation."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import unittest

import psycopg

DASH = Path(__file__).resolve().parents[2] / "grafana/dashboards/charge-level.json"
START = int(datetime(2026, 3, 29, 0, 17, tzinfo=timezone.utc).timestamp())


def valid(value):
    return value is not None and 0 <= value <= 100


def average(values):
    return sum(values)/len(values) if values else None


def quantile(sorted_values, percentile):
    index = percentile * (len(sorted_values) - 1)
    lower, upper = math.floor(index), math.ceil(index)
    return sorted_values[lower] + (index-lower)*(sorted_values[upper]-sorted_values[lower])


def reference(rows, start, end, days, width, car_id=1):
    """Independent half-open UTC bucket loop, with clipped symmetric frames."""
    origin = start - 43200*days
    grid = list(range(origin, end, width))
    buckets = []
    for boundary in grid:
        buckets.append(average([battery for car,t,battery,_usable,_range in rows
                               if car==car_id and boundary <= t < min(boundary+width,end)
                               and valid(battery)]))
    window_values = []
    last = None
    for observed in buckets:
        if observed is not None:
            last = observed
        window_values.append(last)
    result = []
    half = 43200*days//width
    for i, boundary in enumerate(grid):
        if boundary < start or buckets[i] is None:
            continue
        vals = sorted(v for v in window_values[max(0,i-half):min(len(grid),i+half+1)] if v is not None)
        result.append((boundary,quantile(vals,.075),average(vals),quantile(vals,.5),quantile(vals,.925)))
    return result


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class ChargeLevelDashboard(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(os.environ["XPENGMATE_TEST_DSN"])
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.execute("SELECT current_database(),inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                         ("xpengmate_campaign_test",None,""))
        self.db.execute("""
          CREATE TEMP TABLE positions(id serial PRIMARY KEY,car_id int,date timestamp,
            battery_level int,usable_battery_level int,ideal_battery_range_km numeric);
          CREATE INDEX ON positions(car_id,date);
          CREATE TEMP TABLE cars(id int,settings_id int);
          CREATE TEMP TABLE car_settings(id int,lfp_battery boolean);
          INSERT INTO cars VALUES (1,20),(2,10); INSERT INTO car_settings VALUES(10,true),(20,false);
        """)
        p = next(p for p in json.loads(DASH.read_text())["panels"] if p["id"]==2)
        self.queries = {t["refId"]:t["rawSql"] for t in p["targets"]}

    def populate(self, rows):
        self.db.execute("DELETE FROM positions")
        with self.db.cursor() as c:
            c.executemany("INSERT INTO positions(car_id,date,battery_level,usable_battery_level,ideal_battery_range_km) VALUES (%s,timezone('UTC',to_timestamp(%s)),%s,%s,%s)", rows)

    def sql(self, ref, start, end, days, width, car=1, enabled=1):
        sql=self.queries[ref]
        for key,value in {"${__from:date:seconds}":start,"${__to:date:seconds}":end,
                          "$days_moving_average_percentiles":days,"${bucket_width:text}":"test",
                          "$bucket_width":width,"$car_id":car,"$include_average_percentiles":enabled}.items():
            sql=sql.replace(key,str(value))
        return sql

    def actual(self, ref, *args, **kwargs):
        records = self.db.execute(self.sql(ref,*args,**kwargs)).fetchall()
        return [(int(r[0].timestamp()),*r[1:]) for r in records] if ref!="B" else records

    def assert_rows(self, actual, expected):
        self.assertEqual(len(actual),len(expected),(actual,expected))
        for a,b in zip(actual,expected):
            self.assertEqual(a[0],b[0])
            for x,y in zip(a[1:],b[1:]):
                if y is None:self.assertIsNone(x)
                else:self.assertAlmostEqual(float(x),y,10)

    def test_real_windows_odd_even_and_zone_invariance(self):
        for days in (0,1,2,3):
            for width in (3600,7200,14400):
                start=START
                origin=start-43200*days
                for clipped in (0,437):
                    end=start+width*4+clipped
                    rows=[
                        (1,origin-1,100,100,None), # clipped left
                        (1,origin+width+1,10,11,None),
                        (1,start-1,80,81,None),
                        (1,start,0,0,None), # real zero, dynamic-only car
                        (1,start,20,21,None), # exact-time duplicate sample
                        (1,start+13,40,41,None), # uneven sample inside bucket
                        (1,start+width,90,91,None),
                        (1,start+width*2,101,80,100), # invalid battery; usable only
                        (1,start+width*2+2,None,60,100),
                        (1,start+width*3,30,30,None),
                        (1,end-1,50,51,None),
                        (1,end,100,100,100), # right edge excluded
                        (1,end+1,100,100,100),
                        (2,start+width,100,100,None), # different car
                        (2,start+width*3,100,100,None),
                    ]
                    self.populate(rows)
                    for zone in ('UTC','Europe/Zurich','America/New_York'):
                        self.db.execute("SELECT set_config('TimeZone',%s,false)",(zone,))
                        with self.subTest(days=days,width=width,clipped=clipped,zone=zone):
                            self.assert_rows(self.actual("C",start,end,days,width),reference(rows,start,end,days,width))
                            self.assert_rows(self.actual("C",start,end,days,width,car=2),reference(rows,start,end,days,width,2))

    def test_ordinary_series_and_gap_not_materialized(self):
        start=START;end=start+1280
        rows=[(1,start-1,100,100,None),(1,start,0,0,None),
              (1,start+7,20,None,None),(1,start+120,30,40,None),
              (1,start+240,None,55,None),(1,start+360,-1,101,None),
              (1,start+480,80,None,None),(1,end-1,10,15,None),
              (1,end,100,100,None),(2,start,100,100,None)]
        self.populate(rows)
        want=[(start,10,0),(start+120,30,40),(start+240,None,55),
              (start+480,80,None),(start+1200,10,15)]
        for zone in ('UTC','Europe/Zurich'):
            self.db.execute("SELECT set_config('TimeZone',%s,false)",(zone,))
            self.assert_rows(self.actual("A",start,end,1,3600),want)
        self.assertEqual(self.actual("B",start,end,1,3600),[(20,80)])
        self.assertEqual(self.actual("B",start,end,1,3600,car=2),[(20,100)])
        self.assertEqual(self.actual("C",start,end,1,3600,enabled=0),[])
        self.db.execute("DELETE FROM positions WHERE car_id=1")
        self.assertEqual(self.actual("C",start,end,1,3600),[])
        self.assertEqual(self.actual("A",start,end,1,3600),[])
        self.assertEqual(self.db.execute("SELECT count(*) FROM positions").fetchone(),(1,))

    def test_half_window_clipping_and_true_zero(self):
        start=START;end=start+18000;width=3600
        rows=[(1,start,0,0,None),(1,start+4*width,100,100,None)]
        self.populate(rows)
        # Only two displayed buckets. Four hours of carried-forward zero are
        # statistical data, not new measured SOC; exact terminal excluded.
        want=[(start,0,20,0,70),(start+4*width,0,20,0,70)]
        self.assert_rows(self.actual("C",start,end,1,width),want)
        # A one-day moving statistic really has a nonzero half-window;
        # no fictitious old SOC for an empty lookback, no output in holes.
        self.assert_rows(self.actual("C",start,end,1,width),reference(rows,start,end,1,width))
        self.assertEqual(len(self.actual("A",start,end,1,width)),2)


if __name__=="__main__":
    unittest.main()
