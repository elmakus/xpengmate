from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from zipfile import ZipFile

import psycopg
from export_import import Importer
from export_parser import parse_for_import, validate_destinations

T = 1_700_000_000
def clock(t):
    return datetime.fromtimestamp(t, timezone.utc).replace(tzinfo=None)

def archive(path, vin, gap=False):
    op = ["timer,vin,esp_vehspd,cdcu_totalodometer"]
    for i in range(-1,1003):
        if gap and 200<i<290:
            continue
        km = 100+1.496*i/100 if i<=100 else 101.496+11.008*(i-100)/800 if i<=900 else 112.504+1.496*(i-900)/100
        op.append(f"{T+i},{vin},{50 if 0<=i<=1000 else 0},{km:.3f}")
    with ZipFile(path,"w") as z:
        z.writestr("driving_operation_di.csv","\n".join(op))
        z.writestr("driving_power_energy_di.csv",f"timer,vin,bms_battvolt\n{T},{vin},400\n")
        z.writestr("driving_status_di.csv",f"timer,vin,v\n{T},{vin},1\n")

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"),"disposable PostgreSQL required")
class MatchTest(unittest.TestCase):
    def setUp(self):
        self.dsn=os.environ["XPENGMATE_TEST_DSN"]
        self.vin="SYNTH-"+uuid4().hex[:8].upper()
        self.i=Importer(self.dsn,self.vin,80)
        self.addCleanup(self.i.store.close)
        self.assertEqual(self.i.conn.execute("select current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                         ("xpengmate_campaign_test","agent",None,""))
        self.i.prepare()
        self.car=self.i.store.car_id
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.file=str(Path(tmp.name)/"data.zip")
        archive(self.file,self.vin)

    def live(self, *, end=T+900):
        id=self.i.conn.execute("INSERT INTO drives(car_id,start_date,end_date,start_km,end_km,distance) VALUES (%s,%s,%s,101.496,112.504,11.008) RETURNING id",
                               (self.car,clock(T+100),clock(end) if end else None)).fetchone()[0]
        for t,km in [(T+100,101.496),(T+900,112.504)]:
            self.i.conn.execute("INSERT INTO positions(car_id,drive_id,date,latitude,longitude,odometer) VALUES (%s,%s,%s,12,23,%s)",
                                (self.car,id,clock(t),km))
        self.i.conn.commit();return id

    def runfile(self):
        validate_destinations(self.i.conn,[self.file],self.vin)
        with parse_for_import([self.file]) as (m, samples):
            self.i.import_drives(m.drives,samples)
        self.i.conn.commit()

    def read(self):
        with psycopg.connect(self.dsn) as r:
            drives=r.execute("SELECT id,start_date,end_date,start_km,end_km,distance FROM drives WHERE car_id=%s ORDER BY id",(self.car,)).fetchall()
            points=r.execute("SELECT id,date,drive_id,latitude,longitude,odometer FROM positions WHERE car_id=%s ORDER BY id",(self.car,)).fetchall()
            return drives,points

    def test_corrects_only_truncated_summary_in_place(self):
        id=self.live();before=self.read()[1]
        self.runfile()
        drives,points=self.read()
        self.assertEqual(drives,[(id,clock(T),clock(T+1000),Decimal("100"),Decimal("114"),Decimal("14"))])
        self.assertEqual(points,before)
        self.runfile();self.assertEqual(self.read(),(drives,points))
        self.assertFalse(self.i.conn.execute("SELECT 1 FROM xpengmate_import WHERE kind='export-drive' AND target_id=%s",(id,)).fetchone())
        self.assertTrue(self.i.conn.execute("SELECT 1 FROM xpengmate_import WHERE kind='export-drive-summary' AND target_id=%s",(id,)).fetchone())

    def test_interior_live_contradiction_and_impossible_outer_jump_hold(self):
        id=self.live()
        self.i.conn.execute("INSERT INTO positions(car_id,drive_id,date,odometer) VALUES (%s,%s,%s,999)",
                            (self.car,id,clock(T+400)))
        self.i.conn.commit()
        before=self.read();self.runfile();self.assertEqual(self.read(),before)
        self.i.conn.execute("DELETE FROM positions WHERE drive_id=%s AND date=%s",(id,clock(T+400)))
        self.i.conn.commit()
        with ZipFile(self.file) as src:
            parts={name:src.read(name) for name in src.namelist()}
        op="driving_operation_di.csv"
        parts[op]=parts[op].replace(f"{T+1000},{self.vin},50,114.000".encode(),
                                    f"{T+1000},{self.vin},50,214.000".encode())
        with ZipFile(self.file,"w") as dst:
            for name,data in parts.items():dst.writestr(name,data)
        before=self.read();self.runfile();self.assertEqual(self.read(),before)

    def test_derived_or_unverifiable_legacy_odometer_is_not_independent(self):
        id=self.live()
        pos=self.i.conn.execute("SELECT id FROM positions WHERE drive_id=%s ORDER BY date LIMIT 1",(id,)).fetchone()[0]
        self.i.conn.execute("INSERT INTO xpengmate_import(kind,source_key,target_id) VALUES ('export-derived-odometer',%s,%s)",
                            (f"{self.vin}:{pos}",pos))
        self.i.conn.commit();before=self.read();self.runfile();self.assertEqual(self.read(),before)
        self.i.conn.execute("DELETE FROM xpengmate_import WHERE kind='export-derived-odometer' AND target_id=%s",(pos,))
        self.i.conn.execute("INSERT INTO xpengmate_export_imports(filename,sha256,vin,timer_start,timer_end) VALUES (%s,%s,%s,%s,%s)",
                            (self.vin+".zip",self.vin,self.vin,T+50,T+200))
        self.i.conn.commit();self.runfile();self.assertEqual(self.read(),before)

    def test_equal_window_distance_contradiction_is_held(self):
        id=self.live()
        self.i.conn.execute("UPDATE drives SET start_date=%s,end_date=%s,start_km=100,end_km=114,distance=55 WHERE id=%s",
                            (clock(T),clock(T+1000),id))
        self.i.conn.commit();before=self.read();self.runfile();self.assertEqual(self.read(),before)
        self.assertEqual(self.i.held_overlaps,{"equal_window_conflicting_odometer":1})

    def test_gap_conflicting_odometer_or_competing_live_trip_never_merges(self):
        id=self.live();before=self.read();archive(self.file,self.vin,gap=True)
        self.runfile();self.assertEqual(self.read(),before)
        archive(self.file,self.vin)
        self.i.conn.execute("UPDATE positions SET odometer=105 WHERE drive_id=%s AND date=%s",(id,clock(T+100)))
        self.i.conn.commit();before=self.read();self.runfile();self.assertEqual(self.read(),before)
        self.i.conn.execute("UPDATE positions SET odometer=101.496 WHERE drive_id=%s AND date=%s",(id,clock(T+100)))
        self.i.conn.execute("INSERT INTO drives(car_id,start_date,end_date) VALUES (%s,%s,%s)",(self.car,clock(T+5),clock(T+12)))
        self.i.conn.commit();before=self.read();self.runfile();self.assertEqual(self.read(),before)

    def test_open_drive_held_adjacent_drive_not_merged(self):
        id=self.live(end=None);before=self.read();self.runfile();self.assertEqual(self.read(),before)
        self.i.conn.execute("UPDATE drives SET start_date=%s,end_date=%s WHERE id=%s",(clock(T-50),clock(T),id))
        self.i.conn.commit();self.runfile()
        self.assertEqual(len(self.read()[0]),2)

    def test_fuller_charge_keeps_billed_energy_manual_zero_and_sample_ids(self):
        levels={T+t:20+t//100 for t in range(0,1001)}
        with ZipFile(self.file,"w") as z:
            z.writestr("driving_operation_di.csv",f"timer,vin,esp_vehspd\n{T},{self.vin},0\n")
            z.writestr("driving_status_di.csv",f"timer,vin,v\n{T},{self.vin},0\n")
            z.writestr("driving_power_energy_di.csv","timer,vin,ldcu_chrgpwr,ldcu_bms_soc_disp\n"+
                       "".join(f"{t},{self.vin},{11 if t in levels else 0},{levels.get(t,30)}\n" for t in range(T-1,T+1002)))
        c=self.i.conn.execute("""INSERT INTO charging_processes(car_id,start_date,end_date,start_battery_level,
               end_battery_level,charge_energy_added,charge_energy_used,cost) VALUES (%s,%s,%s,21,29,9.123,10.222,0) RETURNING id""",
               (self.car,clock(T+100),clock(T+900))).fetchone()[0]
        for t in (T+100,T+900):
            self.i.conn.execute("""INSERT INTO charges(date,charging_process_id,charge_energy_added,charger_power,
                 ideal_battery_range_km,battery_level) VALUES (%s,%s,1,11,100,%s)""",(clock(t),c,levels[t]))
        self.i.conn.commit()
        before=self.i.conn.execute("SELECT * FROM charges WHERE charging_process_id=%s ORDER BY id",(c,)).fetchall()
        validate_destinations(self.i.conn,[self.file],self.vin)
        conflict=self.i.conn.execute("""INSERT INTO charges(date,charging_process_id,charge_energy_added,charger_power,
             ideal_battery_range_km,battery_level) VALUES (%s,%s,1,11,100,88) RETURNING id""",(clock(T+400),c)).fetchone()[0]
        self.i.conn.commit()
        with parse_for_import([self.file]) as (m,points):
            self.i.import_charges(m.charges,points)
        self.assertEqual(self.i.conn.execute("SELECT start_date,end_date,cost FROM charging_processes WHERE id=%s",(c,)).fetchone(),
                         (clock(T+100),clock(T+900),0))
        self.i.conn.execute("DELETE FROM charges WHERE id=%s",(conflict,));self.i.conn.commit()
        with parse_for_import([self.file]) as (m,points):
            self.i.import_charges(m.charges,points)
            self.i.import_charges(m.charges,points)
        self.i.conn.commit()
        with psycopg.connect(self.dsn) as r:
            after=r.execute("SELECT start_date,end_date,start_battery_level,end_battery_level,charge_energy_added,charge_energy_used,cost FROM charging_processes WHERE id=%s",(c,)).fetchone()
            self.assertEqual(after,(clock(T),clock(T+1000),20,30,Decimal("9.12"),Decimal("10.22"),0))
            self.assertEqual(r.execute("SELECT * FROM charges WHERE charging_process_id=%s ORDER BY id",(c,)).fetchall(),before)
