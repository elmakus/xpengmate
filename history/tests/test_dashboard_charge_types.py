"""Run the dashboard's actual classifier on synthetic observations (no database writes)."""
import json
import os
from pathlib import Path
import re
import unittest

import psycopg


@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "requires disposable PostgreSQL")
class ChargeTypePanels(unittest.TestCase):
    def test_unknown_and_conflicting_are_not_dc(self):
        dashboard = Path(__file__).resolve().parents[2] / "grafana" / "dashboards"
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as c:
            self.assertEqual(c.execute("SELECT current_database(),inet_server_addr()").fetchone(), ("xpengmate_campaign_test",None))
            count=0
            for name in ("trip","charging-stats","charges","battery-health"):
                for panel in json.loads((dashboard/f"{name}.json").read_text())["panels"]:
                    for t in panel.get("targets",[]):
                        sql=t.get("rawSql","")
                        expr=re.search(r"CASE WHEN (?:NULLIF\(mode\(\) within group \(order by charger_phases\)|bool_or\(fast_charger_present\)).*?END AS (?:charge_type|current|metric)",sql,re.I|re.S)
                        if not expr:
                            continue
                        count+=1
                        expression=expr.group().rsplit(" AS ",1)[0]
                        rows=c.execute("WITH s(id,charger_phases,fast_charger_present,power) AS (VALUES (1,3,false,11),(2,3,false,22),(3,NULL,true,5),(4,NULL,NULL::boolean,5),(5,3,true,22),(6,NULL,false,5)) SELECT "+expression+" FROM s GROUP BY id ORDER BY id").fetchall()
                        def token(v):
                            return next((x for x in ("Unknown","AC","DC") if x in v),v)
                        self.assertEqual([token(v) for v, in rows],["AC","AC","DC","Unknown","Unknown","Unknown"],(name,panel["id"],rows))
            self.assertEqual(count,9)
