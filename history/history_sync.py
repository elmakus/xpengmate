"""Single worker for manual/scheduled snapshot + ZIP stages, with optional weather isolated."""
from pathlib import Path
from types import SimpleNamespace
import os

import api_import
import import_history
import backfill_temperatures
from capacity import capacity as configured_capacity
from backfill_teslamate import Backfill
from export_import import import_exports
from export_inbox import committed_files
from history_writer import writer, WriterBusy

def sync(dsn, config, root):
    stages={}
    vin=str(config.get("vin") or "").strip().upper()
    mode=config.get("mode")
    if not vin or mode not in ("api","supabase"):
        return {"ok":False,"state":"invalid_configuration","stages":stages}
    try: capacity=configured_capacity(config.get("usable_battery_kwh"))
    except ValueError: return {"ok":False,"state":"invalid_configuration","stages":stages}
    env={**os.environ,"XPENGMATE_DATABASE_URL":dsn,"XPENG_VIN":vin,
         "XPENG_USABLE_BATTERY_KWH":str(capacity) if capacity is not None else "","EVCONDUIT_API_URL":config.get("api_url") or "",
         "EVCONDUIT_API_KEY":config.get("api_key") or ""}
    stage="snapshot"
    try:
        with writer(dsn) as conn:
            args=SimpleNamespace(database_url=dsn,vin=vin,usable_kwh=capacity,service_key=config.get("service_key"),
                                 supabase_url=config.get("supabase_url"),export_zip=config.get("export_zip"),enrich_only=False)
            code=api_import.run(conn=conn,env=env) if mode=="api" else import_history.run(args,conn=conn)
            if code:
                raise ValueError("snapshot did not commit")
            stages[stage]="committed"
            stage="exports"
            paths=list(map(str,committed_files(Path(root))))
            if paths:
                export=import_exports(dsn,vin,capacity,paths,conn=conn,retained=paths)
                if not export["ok"]:
                    return {"ok":False,"state":"incomplete","stages":{**stages,stage:"incomplete"},
                            "exports":export,"retry":True}
            stages[stage]="committed" if paths else "not_applicable"
            stage="backfill"
            with conn.transaction():
                Backfill(dsn,vin,capacity,geocode=False,conn=conn).run(None)
            stages[stage]="committed"
            weather="not_configured"
            if all(env.get(k) for k in ("XPENG_HA_URL","XPENG_HA_TOKEN","XPENG_OUTSIDE_TEMP_ENTITY")):
                try:
                    weather="complete" if backfill_temperatures.run(conn=conn,env=env)==0 else "unavailable"
                except Exception:
                    if conn.closed:
                        raise
                    weather="unavailable"
            return {"ok":True,"state":"complete","stages":stages,"optional_weather":weather}
    except WriterBusy:
        return {"ok":False,"state":"busy","retry":True,"stages":stages}
    except Exception:
        return {"ok":False,"state":"failed","retry":True,"stages":{**stages,stage:"failed"}}
