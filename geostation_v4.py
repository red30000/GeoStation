#!/usr/bin/env python3
"""GeoStation V4: motorized surveys and GIS acquisition."""
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import zipfile
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs
from uuid import uuid4

ROOT = Path(os.environ.get("GEOSTATION_DATA", Path.home() / "geostation" / "data"))
MEDIA = ROOT / "media"
DB = ROOT / "observations.sqlite3"
SURVEYS = ROOT / "surveys"
PORT = int(os.environ.get("GEOSTATION_PORT", "8080"))
LOCK = threading.RLock()
STOP_SWEEP = threading.Event()
SERVO_BUS = 3
SERVO_ADDR = 0x40
PAN_TICKS = (287, 307, 328)
TILT_TICKS = (110, 130, 150)
STATE = {"environment": {}, "gps": {}, "camera": {"status": "Ready for capture", "busy": False, "latest": None}}
STATE["survey"] = {"id": None, "count": 0, "located": 0, "running": False, "status": "Create a survey", "latest": None, "plan": [], "finished": False, "mode": None}
FIELDS = ["timestamp_utc", "kind", "latitude", "longitude", "altitude_m", "satellites", "hdop", "gps_age_s", "temperature_c", "humidity_pct", "pressure_hpa", "gas_ohms", "media", "planned_pan_deg", "planned_tilt_deg", "view_index", "station_index", "pan_ticks", "tilt_ticks", "grid_row", "grid_col"]

def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def init():
    MEDIA.mkdir(parents=True, exist_ok=True)
    SURVEYS.mkdir(parents=True, exist_ok=True)
    existing = sorted(p for p in SURVEYS.iterdir() if p.is_dir() and (p / "images").is_dir())
    if existing:
        load_survey(existing[-1].name)
    with sqlite3.connect(DB) as c:
        c.execute("CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")

def update(section, data):
    with LOCK:
        STATE[section].update(data)

def snapshot():
    with LOCK:
        s = json.loads(json.dumps(STATE))
    now = time.monotonic()
    for section in ("environment", "gps"):
        a = s[section]
        age = round(now - a.pop("mono", -1e9), 1)
        if age > 10:
            for k in (("temperature_c","humidity_pct","pressure_hpa","gas_ohms") if section == "environment" else ("latitude","longitude","altitude_m","satellites","hdop")):
                a[k] = None
            if section == "gps":
                a["fix"] = False
            if a.get("status") == "Online" or a.get("status") == "Fix acquired":
                a["status"] = "Stale"
        a["age_s"] = age if age < 1e8 else None
    return s

def environmental():
    while True:
        try:
            import bme680
            sensor = bme680.BME680(0x77)
            sensor.set_humidity_oversample(bme680.OS_2X)
            sensor.set_pressure_oversample(bme680.OS_4X)
            sensor.set_temperature_oversample(bme680.OS_8X)
            sensor.set_gas_status(bme680.ENABLE_GAS_MEAS)
            sensor.set_gas_heater_temperature(320)
            sensor.set_gas_heater_duration(150)
            sensor.select_gas_heater_profile(0)
            while True:
                if sensor.get_sensor_data():
                    d = sensor.data
                    update("environment", {"status": "Online", "mono": time.monotonic(),
                        "temperature_c": round(d.temperature, 2), "humidity_pct": round(d.humidity, 2),
                        "pressure_hpa": round(d.pressure, 2),
                        "gas_ohms": round(d.gas_resistance) if d.heat_stable else None})
                time.sleep(2)
        except Exception as e:
            update("environment", {"status": "Unavailable: " + str(e), "mono": -1e9})
            time.sleep(5)

def positioning():
    while True:
        try:
            import serial, pynmea2
            with serial.Serial("/dev/serial0", 9600, timeout=1) as ser:
                update("gps", {"status": "Waiting for fix", "fix": False})
                while True:
                    line = ser.readline(512).decode("ascii", errors="ignore").strip()
                    start = line.find("$")
                    if start < 0:
                        continue
                    try:
                        msg = pynmea2.parse(line[start:], check=True)
                        if msg.sentence_type != "GGA":
                            continue
                        fix = int(msg.gps_qual or 0) > 0 and bool(msg.lat and msg.lon)
                        update("gps", {"status": "Fix acquired" if fix else "Waiting for fix",
                            "fix": fix, "mono": time.monotonic(),
                            "latitude": msg.latitude if fix else None,
                            "longitude": msg.longitude if fix else None,
                            "altitude_m": float(msg.altitude) if fix and msg.altitude is not None else None,
                            "satellites": int(msg.num_sats or 0),
                            "hdop": float(msg.horizontal_dil) if msg.horizontal_dil else None})
                    except (ValueError, TypeError, AttributeError, pynmea2.ParseError):
                        continue
        except Exception as e:
            update("gps", {"status": "Unavailable: " + str(e), "fix": False, "mono": -1e9})
            time.sleep(5)

def observation(kind, media=None):
    s = snapshot()
    g, e = s["gps"], s["environment"]
    data = {"timestamp_utc": utc(), "kind": kind, "media": media,
            "gps_age_s": g.get("age_s")}
    for k in FIELDS:
        if k not in data:
            data[k] = g.get(k) if k in ("latitude","longitude","altitude_m","satellites","hdop") else e.get(k)
    return data

def save(row):
    with sqlite3.connect(DB, timeout=10) as c:
        c.execute("INSERT INTO observations(payload) VALUES (?)", (json.dumps(row, allow_nan=False),))

def rows(limit=None):
    with sqlite3.connect(DB, timeout=10) as c:
        sql = "SELECT payload FROM observations ORDER BY id DESC"
        if limit:
            return [json.loads(r[0]) for r in c.execute(sql+" LIMIT ?", (limit,))]
        return [json.loads(r[0]) for r in c.execute(sql)]

def logger():
    while True:
        try:
            s = snapshot()
            if s["gps"].get("fix") or s["environment"].get("temperature_c") is not None:
                save(observation("sensor"))
        except Exception as e:
            print("Logging error:", e, flush=True)
        time.sleep(30)

def capture(kind):
    ext = "jpg" if kind == "photo" else "mp4"
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8] + "." + ext
    path = MEDIA / name
    try:
        if shutil.disk_usage(ROOT).free < 200 * 1024 * 1024:
            raise RuntimeError("Less than 200 MB of free storage")
        cmd = (["rpicam-still", "-n", "-t", "2000", "--width", "1920", "--height", "1080", "-o", str(path)]
               if kind == "photo" else
               ["rpicam-vid", "-n", "-t", "10000", "--width", "1920", "--height", "1080", "--framerate", "30",
                "--bitrate", "10000000", "--codec", "libav", "-o", str(path)])
        row = observation(kind, name)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
        if r.returncode != 0 or not path.exists() or path.stat().st_size == 0:
            raise RuntimeError((r.stderr or "No media produced")[-700:])
        save(row)
        update("camera", {"status": "Saved " + name, "latest": name, "busy": False})
    except Exception as e:
        if path.exists():
            path.unlink()
        update("camera", {"status": "Capture failed: " + str(e), "busy": False})

def survey_path(sid):
    if not re.fullmatch(r"survey_[0-9]{8}T[0-9]{6}_[a-f0-9]{8}", sid or ""):
        raise ValueError("Invalid survey ID")
    return SURVEYS / sid

def survey_records(path):
    manifest = path / "manifest.json"
    return json.loads(manifest.read_text()) if manifest.exists() else []

def angle_plan(columns, rows, step, mode="angles"):
    # Angles are relative to the user's initial heading/level, not absolute bearings.
    if not (2 <= columns <= 9 and 1 <= rows <= 5 and 5 <= step <= 25):
        raise ValueError("Use 2–9 columns, 1–5 rows and a 5–25° step")
    if mode not in ("angles", "multiview"):
        raise ValueError("Invalid survey mode")
    if (columns-1)*step > 160 or (rows-1)*step > 100:
        raise ValueError("Reduce the angular span")
    return [{"pan_deg": round((c-(columns-1)/2)*step, 1),
             "tilt_deg": round(((rows-1)/2-r)*step, 1)}
            for r in range(rows) for c in (range(columns) if r%2==0 else reversed(range(columns)))]

def plan_data(path):
    f = path / "plan.json"
    return json.loads(f.read_text()) if f.exists() else {"angles": [], "finished": False, "mode": "legacy"}

def write_plan(path, data):
    f = path / "plan.tmp"
    f.write_text(json.dumps(data, indent=2))
    f.replace(path / "plan.json")

def load_survey(sid):
    path = survey_path(sid)
    records = survey_records(path)
    info = plan_data(path)
    plan = info["angles"]
    if plan and len(records) >= len(plan):
        info["finished"] = True
        write_plan(path, info)
    update("survey", {"id": sid, "count": len(records),
        "located": sum(r["latitude"] is not None for r in records),
        "running": False, "status": "Survey finished" if info["finished"] else "Ready to capture",
        "latest": records[-1]["media"] if records else None,
        "plan": plan, "finished": info["finished"], "mode": info.get("mode", "legacy")})

def motor_plan(stations, bottom):
    if not 1 <= stations <= 12 or bottom not in (TILT_TICKS[0], TILT_TICKS[-1]):
        raise ValueError("Choose 1–12 stations and a tested bottom position")
    tilts = TILT_TICKS if bottom == TILT_TICKS[0] else TILT_TICKS[::-1]
    return [{"station": st, "row": r+1, "col": c+1,
             "pan_ticks": PAN_TICKS[c], "tilt_ticks": t,
             "pan_deg": None, "tilt_deg": None}
            for st in range(1, stations+1)
            for r,t in enumerate(tilts)
            for c in (range(3) if r%2==0 else reversed(range(3)))]

def new_survey(columns, rows, step, mode, stations=6, bottom=110):
    if mode not in ("angles", "multiview"):
        raise ValueError("Invalid survey mode")
    if mode == "angles":
        stations = 1
    plan = motor_plan(stations, bottom)
    sid = "survey_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid4().hex[:8]
    path = survey_path(sid)
    (path / "images").mkdir(parents=True)
    write_plan(path, {"angles": plan, "finished": False, "mode": mode,
                      "motorized": True, "stations": stations, "created_utc": utc(),
                      "note": "Commanded PWM ticks; no encoder or measured orientation. Move between stations for 3D."})
    load_survey(sid)

def init_servo(bus):
    bus.write_byte_data(SERVO_ADDR, 0x00, 0x10)
    bus.write_byte_data(SERVO_ADDR, 0xFE, 121)
    bus.write_byte_data(SERVO_ADDR, 0x00, 0x20)
    time.sleep(0.1)

def move_servo(bus, channel, ticks):
    if channel not in (0, 1) or ticks not in (PAN_TICKS if channel == 0 else TILT_TICKS):
        raise ValueError("Requested position outside tested limits")
    bus.write_i2c_block_data(SERVO_ADDR, 6 + 4*channel, [0,0,ticks%256,ticks//256])

def motor_sweep():
    from smbus2 import SMBus
    sid = STATE["survey"]["id"]
    path = survey_path(sid)
    plan = plan_data(path)["angles"]
    i = len(survey_records(path))
    station = plan[i]["station"]
    # Reject old survey plans before powering or moving the mount.
    if any(p.get("pan_ticks") not in PAN_TICKS or p.get("tilt_ticks") not in TILT_TICKS for p in plan[i:]):
        raise ValueError("Survey uses an older motor calibration; create a new survey.")
    with SMBus(SERVO_BUS) as bus:
        init_servo(bus)
        while i < len(plan) and plan[i]["station"] == station and not STOP_SWEEP.is_set():
            point = plan[i]
            update("survey", {"status": f"Station {station} — view {point['row']}/{point['col']}: moving"})
            move_servo(bus, 1, point["tilt_ticks"])
            move_servo(bus, 0, point["pan_ticks"])
            if STOP_SWEEP.wait(2):
                break
            if not survey_photo():
                return
            i += 1
        if STOP_SWEEP.is_set():
            update("survey", {"status": "Paused — resume from the same station"})
        else:
            move_servo(bus, 0, 307)
            move_servo(bus, 1, 130)
            if i < len(plan):
                update("survey", {"status": f"Station {station} complete. Reposition for station {plan[i]['station']}."})

def finish_survey(path):
    info = plan_data(path)
    info["finished"] = True
    write_plan(path, info)
    update("survey", {"finished": True, "status": "Survey finished — ready for processing"})

def write_survey_manifest(path, records):
    # Atomically replace each metadata file, so a partial write is not served.
    f = path / "manifest.tmp"
    f.write_text(json.dumps(records, indent=2, allow_nan=False))
    f.replace(path / "manifest.json")
    f = path / "observations.tmp"
    with f.open("w", newline="") as out:
        w = csv.DictWriter(out, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(records)
    f.replace(path / "observations.csv")
    # ODM accepts WGS84 X/Y with optional Z. Avoid sending MSL altitude
    # as ellipsoidal height; the raw MSL reading is retained in CSV.
    f = path / "geo.tmp"
    with f.open("w") as out:
        out.write("EPSG:4326\n")
        for row in records:
            if row["latitude"] is not None and row["longitude"] is not None:
                out.write(f'{row["media"]} {row["longitude"]:.8f} {row["latitude"]:.8f}\n')
    f.replace(path / "geo.txt")
    f = path / "image_points.tmp"
    f.write_text(json.dumps(geojson(records), allow_nan=False))
    f.replace(path / "image_points.geojson")

def survey_photo():
    sid = STATE["survey"]["id"]
    path = survey_path(sid)
    records = survey_records(path)
    name = f'IMG_{len(records)+1:05d}_{uuid4().hex[:5]}.jpg'
    image = path / "images" / name
    try:
        if shutil.disk_usage(ROOT).free < 200 * 1024 * 1024:
            raise RuntimeError("Less than 200 MB of free storage")
        cmd = ["rpicam-still", "-n", "-t", "1500", "--width", "1920", "--height",
               "1080", "--quality", "95", "-o", str(image)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if proc.returncode or not image.is_file() or not image.stat().st_size:
            raise RuntimeError((proc.stderr or "No image produced")[-500:])
        # Sample the latest GNSS at completion; this is approximate, not hardware-synchronized.
        row = observation("survey_photo", name)
        plan = plan_data(path)["angles"]
        if len(records) < len(plan):
            row.update(planned_pan_deg=plan[len(records)]["pan_deg"],
                       planned_tilt_deg=plan[len(records)]["tilt_deg"],
                       view_index=len(records)+1,
                       station_index=plan[len(records)].get("station"),
                       grid_row=plan[len(records)].get("row"), grid_col=plan[len(records)].get("col"),
                       pan_ticks=plan[len(records)].get("pan_ticks"), tilt_ticks=plan[len(records)].get("tilt_ticks"))
        if row["gps_age_s"] is None or row["gps_age_s"] > 3:
            for key in ("latitude", "longitude", "altitude_m", "satellites", "hdop"):
                row[key] = None
        records.append(row)
        write_survey_manifest(path, records)
        update("survey", {"count": len(records), "located": sum(r["latitude"] is not None for r in records),
                          "latest": name, "status": "Saved " + name})
        if plan and len(records) >= len(plan):
            finish_survey(path)
        return True
    except Exception as exc:
        # Preserve any image already referenced by a successfully saved manifest.
        if image.exists() and not any(r.get("media") == name for r in survey_records(path)):
            image.unlink()
        update("survey", {"status": "Capture failed: " + str(exc)})
        return False

def survey_worker():
    try:
        if plan_data(survey_path(STATE["survey"]["id"])).get("motorized"):
            motor_sweep()
        else:
            survey_photo()
    except Exception as e:
        update("survey", {"status": "Sweep failed: " + str(e)})
    finally:
        with LOCK:
            STATE["survey"]["running"] = False
            STATE["camera"].update(busy=False, status="Ready for capture")

def geojson(data):
    features = []
    for row in data:
        lat, lon = row.get("latitude"), row.get("longitude")
        if lat is not None and lon is not None:
            features.append({"type":"Feature", "geometry":{"type":"Point","coordinates":[lon,lat]},
                "properties": {k:v for k,v in row.items() if k not in ("latitude","longitude")}})
    return {"type":"FeatureCollection","features":features}

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GeoStation V4</title><style>
*{box-sizing:border-box}body{margin:0;background:#0e1821;color:#e3eef3;font:15px system-ui,sans-serif}main{max-width:1100px;margin:auto;padding:24px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}h1{font-size:28px;letter-spacing:.08em;margin:0;color:#6af1b4}small,.muted{color:#9db2bf}h2{font-size:17px;margin-top:0}section{background:#172733;border:1px solid #29404c;border-radius:12px;padding:18px;margin-bottom:14px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}.metric{background:#1c303d;border-radius:8px;padding:12px}.value{font-size:25px;font-weight:650;margin-top:6px;font-variant-numeric:tabular-nums}button,a.btn{font:inherit;display:inline-block;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;background:#285b4d;color:#d9fff0;text-decoration:none;margin:4px 4px 4px 0}button:disabled{opacity:.5;cursor:wait}a{color:#81dfba}#media img,#media video{max-width:100%;max-height:470px;border-radius:8px}#media{background:#101c25;border-radius:8px;min-height:80px;display:grid;place-items:center;padding:10px;margin:12px 0}.status{color:#7fe1b5;overflow-wrap:anywhere}table{width:100%;border-collapse:collapse;text-align:left;font-size:13px}td,th{padding:8px;border-bottom:1px solid #30424c} .scroll{overflow-x:auto}footer{color:#9db2bf;font-size:12px}
</style><main><header><div><h1>GEOSTATION</h1><small>V4 / AUTOMATED GRID SURVEY</small></div><div id="clock" class="muted"></div></header>
<section><h2>Automated grid survey</h2>
<p>Select a survey. The camera captures a 3 × 3 motorized grid from each station; relocate between stations for 3D.</p>
<div style="display:flex;gap:12px;flex-wrap:wrap">
<label>Station count <select id="stations"><option>4</option><option selected>6</option><option>8</option><option>12</option></select></label>
<label>Bottom tilt <select id="bottom"><option value="110">110 ticks</option><option value="150">150 ticks</option></select></label>
<label>Capture type <select id="mode"><option value="multiview">Separate stations (3D)</option><option value="angles">Fixed-position panorama</option></select></label>
</div>
<button id="surveynew" class="cam" onclick="surveyAction('new')">Start new survey</button>
<p id="surveystatus" class="status">Connecting…</p>
<div class="grid"><div class="metric">Photos / target<div class="value" id="surveycount">0</div></div><div class="metric">GNSS-tagged<div class="value" id="surveylocated">0</div></div><div class="metric">Next station / view<div class="value" id="nextangle">—</div></div></div>
<progress id="scanprogress" value="0" max="1" style="width:100%;margin:14px 0"></progress>
<div id="anglegrid" style="display:flex;flex-wrap:wrap;gap:5px"></div>
<p class="muted" id="surveyid"></p><p id="scaninstruction">Start a survey.</p><div id="surveymedia"></div>
<button id="surveyone" class="cam" onclick="surveyAction('photo')">Run station sweep / resume</button>
<button id="surveystop" onclick="surveyAction('stop')">Pause sweep</button>
<button id="surveyfinish" class="cam" onclick="surveyAction('finish')">Finish survey early</button>
<a class="btn" id="surveyexport" href="/survey/export">Download survey (.zip)</a>
<p class="muted">Pan: 287, 307, 328 ticks; tilt: 110, 130, 150 ticks; choose the bottom tick matching your mount. Check cable clearance, then keep the station still during each sweep. For a 3D map, move the station between sweeps while maintaining overlapping views of the same area. The PC reconstructs actual surface geometry. GPS is approximate; use surveyed control for absolute scale and coordinates.</p></section>
<section><h2>Environmental monitoring</h2><p class="status" id="envstatus">Connecting…</p><div class="grid">
<div class="metric">Temperature<div class="value" id="temp">—</div></div><div class="metric">Humidity<div class="value" id="humidity">—</div></div><div class="metric">Pressure<div class="value" id="pressure">—</div></div><div class="metric">Gas resistance<div class="value" id="gas">—</div></div></div><small>Raw gas resistance, not a calibrated AQI or CO₂ reading.</small></section>
<section><h2>GNSS / Geographic positioning</h2><p id="gpsstatus" class="status">Connecting…</p><div class="grid">
<div class="metric">Latitude<div class="value" id="lat">—</div></div><div class="metric">Longitude<div class="value" id="lon">—</div></div><div class="metric">Altitude (MSL)<div class="value" id="alt">—</div></div><div class="metric">Satellites used<div class="value" id="sats">—</div></div><div class="metric">HDOP<div class="value" id="hdop">—</div></div></div></section>
<section><h2>Camera / Sony IMX290</h2><div id="media"><span class="muted">Capture a photo or a clip to display it here.</span></div><button onclick="capture('photo')" class="cam">Capture 1080p photo</button><button onclick="capture('video')" class="cam">Record 10s video</button><p class="status" id="camstatus"></p><small>Latest saved capture, not a continuous live stream. Observation metadata is taken at capture start.</small></section>
<section><h2>GIS observation log</h2><button onclick="logNow()">Log observation now</button><a class="btn" href="/export.csv">Download CSV</a><a class="btn" href="/export.geojson">Download GeoJSON</a><p class="muted">Automatic sensor logging every 30 seconds; only valid coordinates are exported as GIS points.</p><div class="scroll"><table><thead><tr><th>UTC time</th><th>Type</th><th>Latitude</th><th>Longitude</th><th>Temp °C</th><th>Media</th></tr></thead><tbody id="records"></tbody></table></div></section><footer>Local microSD storage · PCA9685 · I²C bus 3 · pan CH0 / tilt CH1. <span id="disk"></span></footer></main>
<script>
const el=id=>document.getElementById(id);let lastMedia=null,lastSurvey=null,refreshing=false;
const fmt=(v,n=2,s='')=>v===null||v===undefined?'—':Number(v).toFixed(n)+s;
async function refresh(){if(refreshing)return;refreshing=true;try{
 const r=await fetch('/status',{cache:'no-store'});if(!r.ok)throw Error('Status unavailable');const s=await r.json(),e=s.environment,g=s.gps,c=s.camera;
 el('clock').textContent=s.time;el('envstatus').textContent=e.status||'Initializing';
 el('gpsstatus').textContent=g.status||'Initializing';
 for(const [id,v,n,u] of [['temp',e.temperature_c,2,' °C'],['humidity',e.humidity_pct,1,'%'],['pressure',e.pressure_hpa,2,' hPa'],['gas',e.gas_ohms==null?null:e.gas_ohms/1000,1,' kΩ'],['lat',g.latitude,6,''],['lon',g.longitude,6,''],['alt',g.altitude_m,1,' m'],['sats',g.satellites,0,''],['hdop',g.hdop,1,'']])el(id).textContent=fmt(v,n,u);
 el('camstatus').textContent=c.status;document.querySelectorAll('.cam').forEach(b=>b.disabled=c.busy);
 if(c.latest&&c.latest!==lastMedia){lastMedia=c.latest;let m=document.createElement(c.latest.endsWith('.mp4')?'video':'img');if(m.tagName==='VIDEO'){m.controls=true;m.preload='metadata'}m.src='/media/'+encodeURIComponent(c.latest);let l=document.createElement('a');l.href=m.src;l.download=c.latest;l.textContent='Download capture';el('media').replaceChildren(m,l)}
 const v=s.survey;
 const plan=v.plan||[],next=plan[v.count];el('surveystatus').textContent=v.status;
 el('surveycount').textContent=v.count+' / '+(plan.length||'—');el('surveylocated').textContent=v.located;
 el('surveyid').textContent=v.id||'No survey yet';el('surveyone').disabled=!v.id||c.busy||v.finished||!next;
 el('surveystop').disabled=!v.running;el('surveyfinish').disabled=!v.id||c.busy||v.finished||!v.count;el('surveyexport').hidden=!v.id||!v.count||c.busy||!v.finished;
 el('nextangle').textContent=next&&!v.finished?(next.station?'S'+next.station+' / '+next.row+','+next.col:next.pan_deg+'° / '+next.tilt_deg+'°'):'—';
 el('scanprogress').max=plan.length||1;el('scanprogress').value=v.count;
 el('scaninstruction').textContent=v.finished?'Survey complete. Download it and generate the result on your computer.':next?(v.running?'Keep the station still during capture.':next.station?'Place at station '+next.station+' (do not relocate during a partial sweep). Aim the center at the same survey area and press Run station sweep.':'Legacy survey: aim manually, then capture.'):'Start a survey.';
 let grid=el('anglegrid');grid.replaceChildren();for(let i=0;i<plan.length;i++){let t=document.createElement('span');t.style.cssText='padding:6px 8px;border-radius:4px;background:'+(i<v.count?'#285b4d':i===v.count&&!v.finished?'#356b90':'#1c303d');t.textContent=plan[i].station?'S'+plan[i].station+' '+plan[i].row+','+plan[i].col:(i+1)+': '+plan[i].pan_deg+'°/'+plan[i].tilt_deg+'°';grid.append(t)}
 const key=v.id+'/'+v.latest;if(key!==lastSurvey){lastSurvey=key;el('surveymedia').replaceChildren();if(v.latest){let im=document.createElement('img');im.style.maxWidth='320px';im.style.width='100%';im.src='/survey/image/'+encodeURIComponent(v.id)+'/'+encodeURIComponent(v.latest);el('surveymedia').append(im)}}
 el('disk').textContent='Free space: '+fmt(s.free_gib,1,' GiB');
 const q=await fetch('/observations',{cache:'no-store'});let rr=await q.json(),body=el('records');body.replaceChildren();
 for(const row of rr){let tr=document.createElement('tr');for(const k of ['timestamp_utc','kind','latitude','longitude','temperature_c','media']){let td=document.createElement('td');if(k==='media'&&row[k]){let a=document.createElement('a');a.href='/media/'+encodeURIComponent(row[k]);a.textContent='Open';a.target='_blank';td.append(a)}else td.textContent=row[k]??'—';tr.append(td)}body.append(tr)}
 }catch(x){el('envstatus').textContent='Connection interrupted: '+x.message}finally{refreshing=false}}
async function capture(k){document.querySelectorAll('.cam').forEach(b=>b.disabled=true);try{let r=await fetch('/capture/'+k,{method:'POST'});let j=await r.json();if(!r.ok)alert(j.error)}catch(e){alert(e.message)}refresh()}
async function surveyAction(k){try{let suffix=k==='new'?'?stations='+el('stations').value+'&bottom='+el('bottom').value+'&mode='+el('mode').value:'';if(k==='new'&&el('surveyid').textContent.startsWith('survey_')&&!confirm('Start a new survey? The old survey stays on the Pi.'))return;const r=await fetch('/survey/'+k+suffix,{method:'POST'});const j=await r.json();if(!r.ok)alert(j.error)}catch(e){alert(e.message)}refresh()}
async function logNow(){let r=await fetch('/log',{method:'POST'});if(!r.ok)alert('Log failed');refresh()}
refresh();setInterval(refresh,2500);
</script></html>"""

class Handler(BaseHTTPRequestHandler):
    def reply(self, body, mime="application/json", code=200, name=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        self.wfile.write(body)

    def media_response(self, path):
        size = path.stat().st_size
        start, end, code = 0, size-1, 200
        header = self.headers.get("Range")
        if header:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
            if not m or not (m[1] or m[2]):
                self.send_error(416)
                return
            if m[1]:
                start = int(m[1])
                end = min(int(m[2]), end) if m[2] else end
            else:
                start = max(0, size-int(m[2]))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "image/jpeg" if path.suffix==".jpg" else "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end-start+1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end-start+1
            while left:
                data = f.read(min(left, 65536))
                if not data:
                    break
                self.wfile.write(data)
                left -= len(data)

    def survey_zip(self):
        with LOCK:
            if STATE["camera"]["busy"]:
                return self.reply({"error":"Stop capture first"},code=409)
            sid = STATE["survey"]["id"]
            if not sid or not STATE["survey"]["count"]:
                return self.reply({"error":"No survey photos"},code=404)
            path = survey_path(sid)
            records = survey_records(path)
            metadata = {n:(path/n).read_bytes() for n in ("observations.csv","image_points.geojson","manifest.json")}
            if (path/"plan.json").exists():
                metadata["plan.json"] = (path/"plan.json").read_bytes()
            if any(r["latitude"] is not None for r in records):
                metadata["geo.txt"] = (path/"geo.txt").read_bytes()
        files = [(path / "images" / r["media"], "images/" + r["media"]) for r in records]
        # Hold no image bytes in RAM, and avoid creating a second ZIP on the microSD.
        # ZipFile accepts non-seekable output; HTTP/1.0 closes the connection at EOF.
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{sid}.zip"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with zipfile.ZipFile(self.wfile, "w", compression=zipfile.ZIP_STORED) as z:
            for f, name in files:
                z.write(f, sid + "/" + name)
            for name, content in metadata.items():
                z.writestr(sid + "/" + name, content)

    def do_GET(self):
        p = urlparse(self.path).path
        try:
            if p == "/":
                return self.reply(PAGE.encode(), "text/html; charset=utf-8")
            if p == "/status":
                s = snapshot()
                s.update(time=utc(), free_gib=shutil.disk_usage(ROOT).free / 2**30)
                return self.reply(s)
            if p == "/survey/export":
                return self.survey_zip()
            if p.startswith("/survey/image/"):
                parts = p.split("/")
                if len(parts) != 5 or not re.fullmatch(r"IMG_[0-9]+_[a-f0-9]{5}\.jpg", parts[4]):
                    return self.reply({"error":"Not found"},code=404)
                file = survey_path(parts[3]) / "images" / parts[4]
                if not file.is_file():
                    return self.reply({"error":"Not found"},code=404)
                return self.media_response(file)
            if p == "/observations":
                return self.reply(rows(20))
            if p == "/export.geojson":
                return self.reply(geojson(rows()), "application/geo+json", name="geostation.geojson")
            if p == "/export.csv":
                f=io.StringIO()
                w=csv.DictWriter(f, fieldnames=FIELDS)
                w.writeheader()
                w.writerows(rows())
                return self.reply(f.getvalue().encode(), "text/csv", name="geostation.csv")
            if p.startswith("/media/"):
                name=unquote(p[7:])
                if name != Path(name).name or Path(name).suffix not in (".jpg",".mp4"):
                    return self.reply({"error":"Not found"}, code=404)
                path=MEDIA/name
                if not path.is_file():
                    return self.reply({"error":"Not found"}, code=404)
                return self.media_response(path)
            return self.reply({"error":"Not found"}, code=404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            return self.reply({"error":str(e)}, code=500)

    def do_POST(self):
        p=urlparse(self.path).path
        origin=self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.reply({"error":"Cross-origin request rejected"},code=403)
        if p == "/survey/stop":
            STOP_SWEEP.set()
            return self.reply({"ok":True})
        if p in ("/survey/new", "/survey/photo", "/survey/finish"):
            with LOCK:
                if STATE["camera"]["busy"]:
                    return self.reply({"error":"Camera is busy"},code=409)
                if p == "/survey/new":
                    q = parse_qs(urlparse(self.path).query)
                    try:
                        new_survey(int(q.get("columns",["5"])[0]), int(q.get("rows",["3"])[0]),
                                   int(q.get("step",["10"])[0]), q.get("mode",["multiview"])[0],
                                   int(q.get("stations",["6"])[0]), int(q.get("bottom",["110"])[0]))
                    except (ValueError, TypeError) as e:
                        return self.reply({"error":str(e)},code=400)
                    return self.reply({"ok":True})
                v = STATE["survey"]
                if not v["id"]:
                    return self.reply({"error":"Create a survey first"},code=409)
                if p == "/survey/finish":
                    if not v["count"]:
                        return self.reply({"error":"Capture at least one photo first"},code=409)
                    finish_survey(survey_path(v["id"]))
                    return self.reply({"ok":True})
                if v["finished"] or not v["plan"] or v["count"] >= len(v["plan"]):
                    return self.reply({"error":"Survey is finished or does not have a plan. Start a new one."},code=409)
                STOP_SWEEP.clear()
                STATE["camera"].update(busy=True, status="Survey capture active")
                STATE["survey"].update(running=True, status="Capturing — hold still")
                threading.Thread(target=survey_worker,daemon=True).start()
            return self.reply({"ok":True},code=202)
        if p == "/log":
            save(observation("manual"))
            return self.reply({"ok":True})
        if p in ("/capture/photo","/capture/video"):
            with LOCK:
                if STATE["camera"]["busy"]:
                    return self.reply({"error":"Camera is busy"},code=409)
                STATE["camera"].update(busy=True,status="Capturing…")
            threading.Thread(target=capture,args=(p.split("/")[-1],),daemon=True).start()
            return self.reply({"ok":True},code=202)
        return self.reply({"error":"Not found"},code=404)

    def log_message(self, *args):
        pass

if __name__ == "__main__":
    init()
    previous = next((r["media"] for r in rows() if r.get("media") and (MEDIA/r["media"]).exists()), None)
    if previous:
        update("camera", {"latest":previous})
    for task in (environmental,positioning,logger):
        threading.Thread(target=task,daemon=True).start()
    print(f"GeoStation on http://127.0.0.1:{PORT}; data: {ROOT}",flush=True)
    print("Open via SSH port forwarding. Ctrl+C stops the application.",flush=True)
    try:
        ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()
    except KeyboardInterrupt:
        STOP_SWEEP.set()
        print("\nStopped.")
