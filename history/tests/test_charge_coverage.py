import os
import unittest
from uuid import uuid4
import psycopg
from export_import import Importer
from export_parser import Charge, _clean_soc


class PercentTests(unittest.TestCase):
    def test_percent_domain_no_clamping(self):
        self.assertEqual([_clean_soc(v) for v in (-1,0,44,100,100.1,113,255)], [None,0,44,100,None,None,None])


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "guarded disposable PostgreSQL required")
class ChargeCoverageTests(unittest.TestCase):
    def test_observed_part_is_durable_but_not_a_full_session_measurement(self):
        dsn=os.environ["XPENGMATE_TEST_DSN"]
        with psycopg.connect(dsn) as c:
            self.assertEqual(c.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                             ("xpengmate_campaign_test","agent",None,""))
        imp=Importer(dsn,"SYNTH-"+uuid4().hex[:10].upper(),80)
        self.addCleanup(imp.store.close);imp.prepare()
        for i,(port,pack,qport,qpack,want_port,want_pack) in enumerate([
            (3,3,.01,.01,None,None),(3600,3,12,.01,12,None),(3,3600,.01,0,None,0),
            (3600,3600,12,0,12,0),(0,0,None,None,None,None)]):
            with self.subTest(i=i):
                t=1700000000+i*7200
                e=Charge(start=t,end=t+3600,range_end=60,soc_end=50,input_seconds=port,pack_seconds=pack,
                         energy_input_kwh=qport,energy_dc_kwh=qpack,power_sum=12,power_samples=1)
                imp._insert_charge(e);imp.conn.commit()
                with psycopg.connect(dsn) as reader:
                    s=reader.execute("SELECT charge_energy_used,charge_energy_added FROM charging_processes WHERE id=%s",(imp._last_charge_id,)).fetchone()
                    self.assertEqual(tuple(float(v) if v is not None else None for v in s),(want_port,want_pack))
                    q=reader.execute("""SELECT duration_s,input_s,pack_s,input_observed_kwh,pack_observed_kwh FROM xpengmate_export_charge_coverage
                                       WHERE charging_process_id=%s""",(imp._last_charge_id,)).fetchone()
                    self.assertEqual(tuple(float(v) if v is not None else None for v in q),(3600,port,pack,qport,qpack))
