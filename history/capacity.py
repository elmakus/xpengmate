"""A missing usable capacity is different from a measured zero."""
import math
import os

def capacity(value=None):
    if value is None or value=="": value=os.getenv("XPENG_USABLE_BATTERY_KWH") or None
    if value is None: return None
    try: result=float(value)
    except (ValueError,TypeError): result=math.nan
    if isinstance(value,bool) or not math.isfinite(result) or result<=0:
        raise ValueError("usable capacity must be finite positive kWh")
    common=os.getenv("XPENG_USABLE_BATTERY_KWH")
    if common and float(common) != result:
        raise ValueError("configured capacity differs from shared XPENG_USABLE_BATTERY_KWH")
    return result
