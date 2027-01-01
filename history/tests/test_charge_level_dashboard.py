"""Exercise the actual Charge Level SQL with a separate bucket/window calculation."""
from datetime import datetime, timezone
from fractions import Fraction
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


def reference(rows, start, end, divisor, width, car_id=1):
    """Independent half-open UTC bucket loop, with clipped symmetric frames."""
    origin = Fraction(start) - Fraction(end-start, 2*divisor)
    grid = []
    while origin < end:
        grid.append(origin)
        origin += width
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
    half = (end-start)//(2*divisor*width)
    for i, boundary in enumerate(grid):
        if boundary < start or buckets[i] is None:
            continue
        vals = sorted(v for v in window_values[max(0,i-half):min(len(grid),i+half+1)] if v is not None)
        result.append((float(boundary),quantile(vals,.075),average(vals),quantile(vals,.5),quantile(vals,.925)))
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
        dashboard = json.loads(DASH.read_text())
        self.variable = next(v for v in dashboard["templating"]["list"]
                             if v["name"] == "days_moving_average_percentiles")
        self.assertEqual(self.variable["definition"], self.variable["query"])
        p = next(p for p in dashboard["panels"] if p["id"]==2)
        self.queries = {t["refId"]:t["rawSql"] for t in p["targets"]}

    def populate(self, rows):
        self.db.execute("DELETE FROM positions")
        with self.db.cursor() as c:
            c.executemany("INSERT INTO positions(car_id,date,battery_level,usable_battery_level,ideal_battery_range_km) VALUES (%s,timezone('UTC',to_timestamp(%s)),%s,%s,%s)", rows)

    def days(self, start, end, divisor):
        sql = self.variable["query"]
        for key, value in {"${__from:date:seconds}": start, "${__to:date:seconds}": end,
                           "$intervals_moving_average_percentiles": divisor}.items():
            sql = sql.replace(key, str(value))
        return self.db.execute(sql).fetchone()[0]

    def sql(self, ref, start, end, divisor, width, car=1, enabled=1):
        days = self.days(start, end, divisor)
        sql=self.queries[ref]
        for key,value in {"${__from:date:seconds}":start,"${__to:date:seconds}":end,
                          "$days_moving_average_percentiles":days,"$intervals_moving_average_percentiles":divisor,"${bucket_width:text}":"test",
                          "$bucket_width":width,"$car_id":car,"$include_average_percentiles":enabled}.items():
            sql=sql.replace(key,str(value))
        return sql

    def actual(self, ref, *args, **kwargs):
        records = self.db.execute(self.sql(ref,*args,**kwargs)).fetchall()
        return [(r[0].timestamp(),*r[1:]) for r in records] if ref!="B" else records

    def assert_rows(self, actual, expected):
        self.assertEqual(len(actual),len(expected),(actual,expected))
        for a,b in zip(actual,expected):
            self.assertAlmostEqual(a[0],b[0],delta=1e-6)
            for x,y in zip(a[1:],b[1:]):
                if y is None:self.assertIsNone(x)
                else:self.assertAlmostEqual(float(x),y,10)

    def test_real_windows_odd_even_and_zone_invariance(self):
        for span, divisor in ((0,6),(86400,12),(3*86400,6),(6*86400,6),(12*86400,6),(18*86400,6)):
            for width in (3600,7200,14400):
                start=START
                for clipped in (0,437):
                    end=start+span+clipped
                    origin=start-(end-start)//(2*divisor)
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
                        with self.subTest(span=span,divisor=divisor,width=width,clipped=clipped,zone=zone):
                            self.assert_rows(self.actual("C",start,end,divisor,width),reference(rows,start,end,divisor,width))
                            self.assert_rows(self.actual("C",start,end,divisor,width,car=2),reference(rows,start,end,divisor,width,2))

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
            self.assert_rows(self.actual("A",start,end,6,3600),want)
        self.assertEqual(self.actual("B",start,end,6,3600),[(20,80)])
        self.assertEqual(self.actual("B",start,end,6,3600,car=2),[(20,100)])
        self.assertEqual(self.actual("C",start,end,6,3600,enabled=0),[])
        self.db.execute("DELETE FROM positions WHERE car_id=1")
        self.assertEqual(self.actual("C",start,end,6,3600),[])
        self.assertEqual(self.actual("A",start,end,6,3600),[])
        self.assertEqual(self.db.execute("SELECT count(*) FROM positions").fetchone(),(1,))

    def test_half_window_clipping_and_true_zero(self):
        start=START;end=start+3*86400;width=3600
        rows=[(1,start,0,0,None),(1,start+4*width,100,100,None)]
        self.populate(rows)
        # Three-day selection / 6 is a 12-hour statistical window. A real
        # zero is carried into that window; no other buckets are displayed.
        want=reference(rows,start,end,6,width)
        self.assertEqual(self.days(start,end,6),0.5)
        self.assertAlmostEqual(want[0][2], 300/7)
        self.assertAlmostEqual(want[1][2], 700/11)
        # Display precision is independent of the exact window arithmetic.
        self.assertAlmostEqual(float(self.days(start,start+86400,12)),1/12,8)
        self.assert_rows(self.actual("C",start,end,6,width),want)
        # A half-day moving statistic really has a nonzero half-window;
        # no fictitious old SOC for an empty lookback, no output in holes.
        self.assert_rows(self.actual("C",start,end,6,width),reference(rows,start,end,6,width))
        self.assertEqual(len(self.actual("A",start,end,6,width)),2)


if __name__=="__main__":
    unittest.main()
