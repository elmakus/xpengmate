"""One physically continuous interval on a verified one-second file seam only."""
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import psycopg
from export_import import import_exports
from test_delivery_receipts import guard


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "guarded synthetic PostgreSQL required")
class ChargeSeamTests(unittest.TestCase):
    def scenario(self, *, stop=False, moved=False, gap=1, reverse=False, incremental=False, manual=False, linked=False):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        vin = "SYNTH-" + uuid4().hex[:9].upper()
        with psycopg.connect(dsn) as c:
            guard(c)
        start = 1700000000
        if linked:
            from import_history import Store
            st=Store(dsn,vin,80)
            try:
                car=st.prepare()
                pos=st.conn.execute("""INSERT INTO positions(car_id,date,gps_as_of,latitude,longitude)
                    VALUES(%s,to_timestamp(%s) AT TIME ZONE 'UTC',to_timestamp(%s) AT TIME ZONE 'UTC',0,0)
                    RETURNING id""",(car,start+5,start+5)).fetchone()[0]
                st.conn.commit()
            finally:
                st.close()
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for i in range(2):
                p = Path(tmp) / (uuid4().hex + ".zip")
                lo = start + (90 + gap) * i
                odometer = 100 + (i if moved else 0)
                with ZipFile(p, "w") as z:
                    for name, fields, row in [
                        ("driving_operation_di", "esp_vehspd,cdcu_totalodometer", lambda t: f"0,{odometer}"),
                        ("driving_power_energy_di", "bms_battvolt,bms_battcurr,ldcu_chrgpwr,ldcu_bms_soc_disp,ldcu_dstbatdisp_dynamic",
                         lambda t: "400,-24," + ("0" if stop and i and t == lo else "10") + ",55,120"),
                        ("driving_status_di", "other", lambda t:"0")]:
                        z.writestr(name + ".csv", "timer,vin," + fields + "\n" +
                                  "".join(f"{t},{vin},{row(t)}\n" for t in range(lo, lo + 91)))
                parts.append(str(p))
            if reverse:
                parts.reverse()

            def rows():
                with psycopg.connect(dsn) as c:
                    return c.execute("""SELECT p.id,extract(epoch FROM p.start_date)::bigint,
                              extract(epoch FROM p.end_date)::bigint,p.cost FROM charging_processes p
                              JOIN cars c ON c.id=p.car_id WHERE c.vin=%s ORDER BY p.start_date,p.id""", (vin,)).fetchall()

            if incremental or manual:
                first = import_exports(dsn, vin, 80, parts[:1])
                self.assertTrue(first["ok"], first)
                pk=rows()[0][0]
                if linked:
                    with psycopg.connect(dsn) as c:
                        self.assertEqual(c.execute("SELECT position_id FROM charging_processes WHERE id=%s",(pk,)).fetchone(),(pos,))
                        proof=c.execute("SELECT verification FROM xpengmate_export_imports WHERE vin=%s",(vin,)).fetchone()[0]
                        self.assertIn("charge:"+str(pk),proof["targets"])
                if manual:
                    with psycopg.connect(dsn) as c:
                        c.execute("UPDATE charging_processes SET cost=0 WHERE id=%s",(pk,))
                        c.execute("""INSERT INTO charging_processes(car_id,start_date,end_date,cost)
                             SELECT id,to_timestamp(%s) AT TIME ZONE 'UTC',to_timestamp(%s) AT TIME ZONE 'UTC',2.25
                             FROM cars WHERE vin=%s""",(start+90+gap,start+180+gap,vin))
                    before=rows()
                    result=import_exports(dsn,vin,80,parts[1:],retained=parts)
                    self.assertFalse(result["ok"],result)
                    self.assertEqual(rows(),before)
                    return
                result=import_exports(dsn,vin,80,parts[1:],retained=parts)
            else:
                result=import_exports(dsn,vin,80,parts)
            self.assertTrue(result["ok"], result)
            found=rows()
            if stop or moved or gap>1:
                self.assertEqual(len(found),2)
            else:
                self.assertEqual([r[1:3] for r in found],[(start,start+181)])
                if incremental:self.assertEqual(found[0][0],pk)
                if linked:
                    with psycopg.connect(dsn) as c:
                        self.assertEqual(c.execute("SELECT position_id FROM charging_processes WHERE id=%s",(pk,)).fetchone(),(pos,))

    def test_joint_and_incremental_both_directions(self):
        for inc in (False, True):
            for rev in (False, True):
                with self.subTest(incremental=inc,reverse=rev):self.scenario(incremental=inc,reverse=rev)

    def test_disconnected_or_moved_or_no_signal_not_concatenated(self):
        for options in ({"stop":True},{"moved":True},{"gap":480}):
            with self.subTest(**options):self.scenario(**options)

    def test_manual_link_or_cost_never_collapsed(self):
        self.scenario(manual=True)


    def test_own_position_link_is_fingerprinted_and_survives_extension(self):
        self.scenario(incremental=True,linked=True)
