#!/usr/bin/env python3
"""
Fetches East Haven Public Schools solar data from SolisCloud and writes one
JSON file per school into docs/, which GitHub Pages publishes.

Run by .github/workflows/update-solar.yml. The API key and secret come from the
repository secrets SOLIS_KEY_ID and SOLIS_KEY_SECRET, never from this file.
"""
import base64, hashlib, hmac, json, os, sys, urllib.error, urllib.request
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


def solis(path, payload):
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
        raise Exception(f"SolisCloud refused {path}: HTTP {e.code} - "
                        f"{e.read().decode(errors='replace')[:300]}") from None
    if not j.get("success"):
        raise Exception(f"SolisCloud error on {path}: {j.get('code')} {j.get('msg')}")
    return j["data"]


def to_kilo(value, unit):
    """Convert a value with a SolisCloud unit (W, kW, MWh, kWp...) to kW / kWh."""
    u = str(unit or "").strip().upper()
    if u.endswith(("H", "P")):
        u = u[:-1]
    return float(value or 0) * {"W": 0.001, "KW": 1, "MW": 1000, "GW": 1000000}.get(u, 1)


def hourly_energy(station_id, tz_offset):
    """Today's 5-minute power readings -> kWh produced in each hour (24 values)."""
    today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    pts = solis("/v1/api/stationDay", {"id": station_id, "money": "USD",
                                       "time": today, "timeZone": tz_offset})
    pts = sorted(pts or [], key=lambda p: int(p["dataTimestamp"]))
    hourly = [0.0] * 24
    for a, b in zip(pts, pts[1:]):
        t1, t2 = int(a["dataTimestamp"]) / 1000, int(b["dataTimestamp"]) / 1000
        dt = min((t2 - t1) / 3600, 0.5)          # ignore long reporting gaps
        if dt <= 0:
            continue
        p1 = to_kilo(a.get("power"), a.get("powerStr", "W"))
        p2 = to_kilo(b.get("power"), b.get("powerStr", "W"))
        hourly[datetime.fromtimestamp(t1, LOCAL_TZ).hour] += (p1 + p2) / 2 * dt
    return [round(v, 2) for v in hourly], len(pts)


def main():
    records = solis("/v1/api/userStationList", {"pageNo": 1, "pageSize": 50})["page"]["records"]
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
                  f"hourly chart OK ({n} readings)")
        except Exception as e:
            out["hourlyError"] = str(e)
            print(f"{name}: {out['currentPowerKw']:.1f} kW now, hourly chart FAILED: {e}")

        with open(os.path.join(OUT_DIR, f"{name}.json"), "w") as f:
            json.dump(out, f, separators=(",", ":"))

    sys.exit(1 if failures == len(STATIONS) else 0)


if __name__ == "__main__":
    main()
