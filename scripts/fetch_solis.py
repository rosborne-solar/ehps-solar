#!/usr/bin/env python3
"""
Fetches East Haven Public Schools solar data from SolisCloud and writes one
JSON file per school into docs/, which GitHub Pages publishes.

Run by .github/workflows/update-solar.yml. The API key and secret come from the
repository secrets SOLIS_KEY_ID and SOLIS_KEY_SECRET, never from this file.
"""
import base64, hashlib, hmac, json, os, socket, sys, time, urllib.error, urllib.request
from datetime import datetime
from email.utils import formatdate
from zoneinfo import ZoneInfo

KEY_ID = os.environ.get("SOLIS_KEY_ID", "").strip()
KEY_SECRET = os.environ.get("SOLIS_KEY_SECRET", "").strip()
if not KEY_ID or not KEY_SECRET:
    sys.exit("SOLIS_KEY_ID or SOLIS_KEY_SECRET is blank - check the names under "
             "Settings > Secrets and variables > Actions")
print(f"Using key ID ending ...{KEY_ID[-4:]} ({len(KEY_ID)} characters), "
      f"secret is {len(KEY_SECRET)} characters (should be 19 and 32)")
BASE_URL = "https://www.soliscloud.com:13333"
LOCAL_TZ = ZoneInfo("America/New_York")
OUT_DIR = os.path.join(os.path.dirname(__file__), "..", "docs")

# file name -> SolisCloud station ID
STATIONS = {
    "ehhs":      "1298491919450850202",  # East Haven High School
    "overbrook": "1298491919450345277",  # Overbrook Elementary School
    "deer-run":  "1298491919450270976",  # Deer Run Elementary
    "ferrara":   "1298491919450266893",  # Ferrara Elementary School
}


class TemporaryError(Exception):
    """SolisCloud did not answer properly; worth trying again later."""


class KeyRejected(Exception):
    """SolisCloud refused the API key or signature; needs a person to fix."""


RETRY_WAITS = [10, 30]          # seconds to wait before the 2nd and 3rd attempts
STALE_HOURS = 18                # fail the run if the saved data is older than this


def solis(path, payload):
    """Call SolisCloud, retrying temporary failures (timeouts, outages, busy server)."""
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            return solis_once(path, payload)
        except TemporaryError as e:
            if attempt == len(RETRY_WAITS):
                raise
            print(f"  {e} - trying again in {RETRY_WAITS[attempt]} s")
            time.sleep(RETRY_WAITS[attempt])


def solis_once(path, payload):
    body = json.dumps(payload)
    md5 = base64.b64encode(hashlib.md5(body.encode()).digest()).decode()
    ct, date = "application/json", formatdate(usegmt=True)
    sig = base64.b64encode(hmac.new(KEY_SECRET.encode(),
          f"POST\n{md5}\n{ct}\n{date}\n{path}".encode(), hashlib.sha1).digest()).decode()
    req = urllib.request.Request(BASE_URL + path, data=body.encode(), method="POST", headers={
        "Content-MD5": md5, "Content-Type": ct, "Date": date,
        "Authorization": f"API {KEY_ID}:{sig}"})
    try:
        j = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code} - {e.read().decode(errors='replace')[:300]}"
        if e.code in (401, 403):
            raise KeyRejected(f"SolisCloud refused {path}: {detail}") from None
        raise TemporaryError(f"SolisCloud error on {path}: {detail}") from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
            json.JSONDecodeError) as e:
        raise TemporaryError(f"SolisCloud did not answer {path}: {e}") from None
    if not j.get("success"):
        raise TemporaryError(f"SolisCloud error on {path}: {j.get('code')} {j.get('msg')}")
    return j["data"]


def previous_hourly(name):
    """Today's hourly chart from the last saved file, if it was saved today."""
    try:
        with open(os.path.join(OUT_DIR, f"{name}.json")) as f:
            old = json.load(f)
        saved_day = datetime.fromtimestamp(old["dataTime"] / 1000, LOCAL_TZ).date()
        if saved_day == datetime.now(LOCAL_TZ).date():
            return old.get("hourly")
    except Exception:
        pass
    return None


def saved_data_age_hours():
    """How old the last saved High School data is, or None if there is none."""
    try:
        with open(os.path.join(OUT_DIR, "ehhs.json")) as f:
            return (time.time() - json.load(f)["dataTime"] / 1000) / 3600
    except Exception:
        return None


def to_kilo(value, unit):
    """Convert a value with a SolisCloud unit (W, kW, MWh, kWp...) to kW / kWh."""
    u = str(unit or "").strip().upper()
    if u.endswith(("H", "P")):
        u = u[:-1]
    return float(value or 0) * {"W": 0.001, "KW": 1, "MW": 1000, "GW": 1000000}.get(u, 1)


def hourly_energy(station_id, tz_offset):
    """Today's 5-minute power readings -> kWh produced in each hour (24 values)."""
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    pts = solis_once("/v1/api/stationDay", {"id": station_id, "money": "USD",
                                       "time": today, "timeZone": tz_offset})
    if isinstance(pts, dict):                    # some accounts wrap the list
        pts = pts.get("records") or pts.get("list") or pts.get("data") or []
    pts = pts or []
    try:
        readings = sorted((point_time(p, today), point_power(p)) for p in pts)
    except Exception as e:
        sample = pts[0] if pts else {}
        raise Exception(f"{e} - reading fields are: "
                        + ", ".join(f"{k}={str(v)[:25]}" for k, v in sample.items()))
    if pts and station_id == STATIONS["ehhs"]:   # show one reading so units can be checked
        mid = pts[len(pts) // 2]
        print("  sample reading: " + ", ".join(f"{k}={str(v)[:25]}" for k, v in mid.items()))
    hourly = [0.0] * 24
    for (t1, p1), (t2, p2) in zip(readings, readings[1:]):
        dt = min((t2 - t1) / 3600, 0.5)          # ignore long reporting gaps
        if dt <= 0:
            continue
        hourly[datetime.fromtimestamp(t1, LOCAL_TZ).hour] += (p1 + p2) / 2 * dt
    return [round(v, 2) for v in hourly], len(readings)


def point_time(p, today):
    """Seconds since epoch for one reading.

    timeStr (e.g. "10:00:00") is the station's local time and is used first;
    Solis stamps the numeric 'time' field in China time (UTC+8), so it is only a fallback.
    """
    for key in ("timeStr", "dataTimeStr"):
        v = str(p.get(key) or "").strip().split(" (")[0]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
            try:
                t = datetime.strptime(v, fmt)
            except ValueError:
                continue
            if t.year == 1900:                    # time of day only
                t = datetime.strptime(f"{today} {t:%H:%M:%S}", "%Y-%m-%d %H:%M:%S")
            return t.replace(tzinfo=LOCAL_TZ).timestamp()
    for key in ("dataTimestamp", "timestamp", "time"):
        v = p.get(key)
        if v not in (None, "") and str(v).replace(".", "").isdigit() and float(v) > 1e9:
            v = float(v)
            return v / 1000 if v > 1e11 else v    # milliseconds or seconds
    raise Exception("no time field found")


def point_power(p):
    """Power of one reading in kW.

    Solis sends e.g. power=107150, powerStr=kW, powerPec=0.001: the raw number
    times powerPec is the value in powerStr units (107.15 kW).
    """
    for key in ("power", "pac", "acPower"):
        if p.get(key) not in (None, ""):
            value = float(p[key]) * float(p.get(key + "Pec") or 1)
            return to_kilo(value, p.get(key + "Str") or "W")
    raise Exception("no power field found")


def main():
    try:
        records = solis("/v1/api/userStationList", {"pageNo": 1, "pageSize": 50})["page"]["records"]
    except TemporaryError as e:
        age = saved_data_age_hours()
        if age is not None and age < STALE_HOURS:
            # A short SolisCloud outage: keep the last good data, don't fail the run.
            print(f"::warning::{e}. Keeping the last saved data ({age:.1f} hours old).")
            sys.exit(0)
        sys.exit(f"{e}. Saved data is {'missing' if age is None else f'{age:.0f} hours old'}"
                 f" - SolisCloud has not answered for a long time.")
    except KeyRejected as e:
        sys.exit(f"{e}\nThe API key or secret was refused. Check the repository secrets.")
    by_id = {str(r["id"]): r for r in records}
    failures = 0
    os.makedirs(OUT_DIR, exist_ok=True)

    for name, sid in STATIONS.items():
        s = by_id.get(sid)
        if not s:
            print(f"{name}: station {sid} not found on this API key")
            failures += 1
            continue
        out = {
            "ok": True,
            "stationName": s["stationName"],
            "capacityKw": to_kilo(s.get("capacity"), s.get("capacityStr")),
            "currentPowerKw": to_kilo(s.get("power"), s.get("powerStr")),
            "todayKwh": to_kilo(s.get("dayEnergy"), s.get("dayEnergyStr")),
            "monthKwh": to_kilo(s.get("monthEnergy"), s.get("monthEnergyStr")),
            "yearKwh": to_kilo(s.get("yearEnergy"), s.get("yearEnergyStr")),
            "lifetimeMwh": to_kilo(s.get("allEnergy"), s.get("allEnergyStr")) / 1000,
            "inverterCount": int(s.get("inverterCount") or 0),
            "inverterOnline": int(s.get("inverterOnlineCount") or 0),
            "dataTime": int(s["dataTimestamp"]),
            "hourly": None,
        }
        try:
            out["hourly"], n = hourly_energy(sid, float(s.get("timeZone", -5)))
            print(f"{name}: {out['currentPowerKw']:.1f} kW now, {out['todayKwh']:.0f} kWh today, "
                  f"hourly chart OK ({n} readings, chart adds up to {sum(out['hourly']):.0f} kWh)")
        except Exception as e:
            out["hourlyError"] = str(e)
            out["hourly"] = previous_hourly(name)
            kept = " (kept the chart from the last run)" if out["hourly"] else ""
            print(f"{name}: {out['currentPowerKw']:.1f} kW now, hourly chart FAILED{kept}: {e}")

        with open(os.path.join(OUT_DIR, f"{name}.json"), "w") as f:
            json.dump(out, f, separators=(",", ":"))

    sys.exit(1 if failures == len(STATIONS) else 0)


if __name__ == "__main__":
    main()
