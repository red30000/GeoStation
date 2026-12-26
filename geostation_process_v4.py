#!/usr/bin/env python3
"""GeoStation V4 laptop-side survey processor. Run on Windows, not the Pi."""
import argparse
import csv
import html
import math
import webbrowser
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from uuid import uuid4

DEFAULT_ROOT = Path.home() / "GeoStationSurveys"
SURVEY_ID = re.compile(r"survey_[0-9]{8}T[0-9]{6}_[a-f0-9]{8}")
IMAGE_NAME = re.compile(r"IMG_[0-9]+_[a-f0-9]{5}\.jpg")
META = {"manifest.json", "observations.csv", "image_points.geojson", "geo.txt", "plan.json"}

def extract(archive, root):
    """Only accept GeoStation's expected files. Never overwrite an existing survey."""
    root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        items = []
        ids = set()
        for item in z.infolist():
            if item.is_dir():
                continue
            parts = PurePosixPath(item.filename).parts
            if len(parts) not in (2, 3) or not SURVEY_ID.fullmatch(parts[0]):
                raise ValueError("Unexpected ZIP entry: " + item.filename)
            if not (len(parts)==2 and parts[1] in META or
                    len(parts)==3 and parts[1]=="images" and IMAGE_NAME.fullmatch(parts[2])):
                raise ValueError("Unexpected ZIP entry: " + item.filename)
            ids.add(parts[0])
            items.append((item, parts[1:]))
        if len(ids) != 1:
            raise ValueError("ZIP must contain exactly one GeoStation survey")
        if len({tuple(p) for _,p in items}) != len(items):
            raise ValueError("Duplicate ZIP entries")
        if sum(i.file_size for i,_ in items) > min(20*2**30, shutil.disk_usage(root).free):
            raise ValueError("Survey archive is too large or disk space is insufficient")
        project = root / (ids.pop() + "_" + uuid4().hex[:6])
        project.mkdir()
        for item, parts in items:
            target = project.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
    return project

def fetch(root):
    root.mkdir(parents=True, exist_ok=True)
    print("Downloading current survey from the Pi...", flush=True)
    # Existing SSH tunnel is bound to 127.0.0.1:8080. No network exposure.
    with tempfile.TemporaryFile() as tmp:
        with urlopen("http://127.0.0.1:8080/survey/export", timeout=60) as response:
            if response.headers.get_content_type() != "application/zip":
                raise RuntimeError("GeoStation did not return a survey ZIP")
            shutil.copyfileobj(response, tmp, length=1024*1024)
        tmp.seek(0)
        return extract(tmp, root)

def panorama(project, files):
    try:
        import cv2
        import numpy as np
    except ImportError as e:
        raise RuntimeError("Install OpenCV first: python -m pip install opencv-python") from e
    images = []
    for file in files:
        image = cv2.imdecode(np.fromfile(str(file), dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError("Unreadable image: " + file.name)
        images.append(image)
    print(f"Stitching {len(images)} images; this can take several minutes.", flush=True)
    stitcher = cv2.Stitcher_create(cv2.Stitcher_PANORAMA)
    status, result = stitcher.stitch(images)
    if status != cv2.Stitcher_OK or result is None:
        raise RuntimeError(f"Panorama stitching failed (OpenCV status {status}). Retake overlapping, sharp, textured views with smaller angle steps.")
    okay, data = cv2.imencode(".jpg", result, [cv2.IMWRITE_JPEG_QUALITY, 95])
    if not okay:
        raise RuntimeError("Could not encode the panorama")
    out = project / "panorama.jpg"
    data.tofile(str(out))
    used = None
    if hasattr(stitcher, "component"):
        used = len(stitcher.component())
    if used is not None and used < len(files):
        print(f"WARNING: Stitcher retained {used} of {len(files)} images; inspect coverage.")
    elif used is None:
        print("Inspect panorama coverage; stitcher may omit unmatched images.")
    (project/"result.json").write_text(json.dumps({
        "kind":"panorama", "georeferenced":False, "input_images":len(files),
        "matched_images":used, "note":"Visual mosaic, not a terrain orthomosaic or a survey-grade measurement."
    },indent=2))
    print("Visual panorama:", out)
    print("GPS image points and sensor readings remain in the survey's GeoJSON and CSV.")

def orthomosaic(project, files, plan, local):
    if plan.get("motorized"):
        records = json.loads((project/"manifest.json").read_text())
        if len({r.get("station_index") for r in records if r.get("station_index") is not None}) < 3:
            raise RuntimeError("Capture from at least three relocated station positions (six recommended).")
    if plan.get("mode") == "angles":
        raise RuntimeError("This dataset was explicitly captured from one fixed position. A terrain orthomosaic needs separate camera positions. Use panorama mode or collect a multiview survey.")
    if len(files) < 10:
        raise RuntimeError("Collect at least 10 overlapping multiview photos (30–50 recommended).")
    geo = project / "geo.txt"
    if local and geo.exists():
        geo.rename(project/"gps_reference_only.txt")
    if not local:
        if not geo.exists():
            raise RuntimeError("No GPS geolocation file. Use --local for an ungeoreferenced reconstruction or capture with a valid GPS fix.")
        lines = [l.split() for l in geo.read_text().splitlines()[1:] if l.strip()]
        if len({tuple(l[1:3]) for l in lines if len(l)>=3}) < 3:
            raise RuntimeError("Too few distinct GPS positions. Use --local for experimental reconstruction, or collect separate georeferenced viewpoints.")
        print("GPS positions are approximate and not survey-grade; verify against known control points.")
    if not shutil.which("docker"):
        raise RuntimeError("Install Docker Desktop for Windows, start it, and rerun this command.")
    # Verify Docker daemon connectivity before starting work.
    subprocess.run(["docker","info","--format","{{.ServerVersion}}"], check=True)
    mount = "type=bind,source=" + str(project.parent.resolve()) + ",target=/datasets"
    cmd = ["docker","run","--rm","--mount",mount,"opendronemap/odm",
           "--project-path","/datasets",project.name,"--dsm"]
    print("Starting OpenDroneMap; the first run downloads the container. Processing can take a while.",flush=True)
    subprocess.run(cmd, check=True)
    candidates = [
        project/"odm_orthophoto"/"odm_orthophoto.tif",
        project/"odm_orthophoto"/"odm_orthphoto.tif",
        project/"odm_dem"/"dsm.tif",
        project/"odm_georeferencing"/"odm_georeferenced_model.laz",
        project/"odm_texturing"/"odm_textured_model.obj",
        project/"odm_texturing"/"odm_textured_model_geo.obj",
    ]
    outputs = [str(p.relative_to(project)) for p in candidates if p.is_file()]
    if not outputs:
        raise RuntimeError("ODM finished without recognized products; inspect its logs.")
    if not any("odm_orthophoto/" in p for p in outputs):
        print("WARNING: No orthophoto produced; inspect ODM logs and geometry.")
    (project/"result.json").write_text(json.dumps({
        "kind":"odm_reconstruction", "gps_reference_requested":not local,"products":outputs,
        "note":"Inspect CRS, coverage, scale and absolute accuracy in GIS; local mode is not globally positioned."
    }, indent=2))
    print("ODM products:")
    for path in outputs:
        print(" ",project/path)

def contact_grid(project):
    records = json.loads((project/"manifest.json").read_text())
    groups = {}
    for i,r in enumerate(records):
        station = r.get("station_index") or 1
        cell = (r.get("grid_row") or i//3+1, r.get("grid_col") or i%3+1)
        groups.setdefault(station,{})[cell] = r
    parts = ["<!doctype html><meta charset=utf-8><title>GeoStation capture grid</title><style>body{background:#14222e;color:#e0f4ef;font:16px system-ui;margin:24px}article{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;max-width:1200px}figure{margin:0;background:#223746;padding:8px}img{width:100%}a{color:#7ee8ba}</style><h1>GeoStation capture grid</h1><p>Actual captured photos arranged by commanded station, row and column; not a spatially rectified image.</p>"]
    for st, group in sorted(groups.items()):
        parts.append(f"<h2>Station {st}</h2><article>")
        for (r,c),rec in sorted(group.items()):
            file = html.escape(rec["media"])
            parts.append(f'<figure><a href="images/{file}"><img loading="lazy" src="images/{file}"></a><figcaption>Row {r} · column {c} · {file}</figcaption></figure>')
        parts.append("</article>")
    (project/"capture_grid.html").write_text("".join(parts),encoding="utf-8")

def dsm_grid(path, max_side=100):
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.transform import Affine
    with rasterio.open(path) as ds:
        factor = max(1, ds.width/max_side, ds.height/max_side)
        w,h = max(1,round(ds.width/factor)),max(1,round(ds.height/factor))
        a=ds.read(1,out_shape=(h,w),masked=True,resampling=Resampling.average)
        t=ds.transform*Affine.scale(ds.width/w,ds.height/h)
        crs=str(ds.crs) if ds.crs else "No verified CRS"
        cells=[]
        for r in range(h):
            for c in range(w):
                x,y = t*(c+0.5,r+0.5)
                v=a[r,c]
                if not bool(a.mask[r,c] if getattr(a.mask,"ndim",0) else a.mask) and math.isfinite(float(v)):
                    cells.append([r,c,float(x),float(y),float(v)])
        return cells,w,h,crs,"DSM raster: averaged valid surface heights"

def obj_grid(path, max_side=100):
    def vertices():
        with path.open(encoding="utf-8",errors="replace") as f:
            for line in f:
                if line.startswith("v "):
                    try:
                        v=tuple(map(float,line.split()[1:4]))
                        if len(v)==3 and all(map(math.isfinite,v)):
                            yield v
                    except ValueError:
                        pass
    lo=[float("inf")]*3; hi=[-float("inf")]*3
    for v in vertices():
        for i in range(3):
            lo[i]=min(lo[i],v[i]);hi[i]=max(hi[i],v[i])
    if not math.isfinite(lo[0]) or max(hi[0]-lo[0],hi[1]-lo[1])<=0:
        raise RuntimeError("No usable mesh vertices.")
    step=max(hi[0]-lo[0],hi[1]-lo[1])/max_side
    w=max(1,math.ceil((hi[0]-lo[0])/step));h=max(1,math.ceil((hi[1]-lo[1])/step))
    grid={}
    for x,y,z in vertices():
        c=min(w-1,int((x-lo[0])/step));r=min(h-1,int((hi[1]-y)/step))
        if (r,c) not in grid or z>grid[(r,c)]:
            grid[(r,c)]=z
    cells=[[r,c,lo[0]+(c+.5)*step,hi[1]-(r+.5)*step,z] for (r,c),z in sorted(grid.items())]
    return cells,w,h,"Local mesh coordinates; scale and vertical axis unverified","Uppermost observed mesh vertex in each XY cell (no invented missing heights)"

def terrain_grid(project, local):
    dsm=project/"odm_dem"/"dsm.tif"
    data=None
    if dsm.is_file():
        try:
            data=dsm_grid(dsm)
        except ImportError:
            print("Optional rasterio not installed: using mesh-based grid instead.")
        except Exception as e:
            print("DSM grid extraction failed:",e,"; trying mesh grid.")
    if data is None:
        objs=[project/"odm_texturing"/n for n in ("odm_textured_model.obj","odm_textured_model_geo.obj")]
        obj=next((p for p in objs if p.is_file()),None)
        if obj is None:
            raise RuntimeError("No readable DSM or textured OBJ for terrain grid. Install rasterio if a DSM was produced.")
        data=obj_grid(obj)
    cells,w,h,crs,method=data
    if not cells:
        raise RuntimeError("Reconstruction has no valid grid cells")
    if local:
        crs += " — local reconstruction, absolute scale and location unverified"
    with (project/"terrain_grid.csv").open("w",newline="") as f:
        writer=csv.writer(f);writer.writerow(["row","column","x","y","z"])
        writer.writerows(cells)
    meta={"width":w,"height":h,"valid_cells":len(cells),"coordinate_system":crs,"method":method,"cells":cells}
    (project/"terrain_grid.json").write_text(json.dumps(meta,allow_nan=False))
    viewer=VIEWER.replace("__GRID_DATA__",json.dumps(meta,allow_nan=False).replace("<","\u003c"))
    (project/"terrain_3d.html").write_text(viewer,encoding="utf-8")
    print("Interactive 3D map:",project/"terrain_3d.html")
    print("Terrain grid CSV:",project/"terrain_grid.csv")
    webbrowser.open((project/"terrain_3d.html").resolve().as_uri())

VIEWER = """<!doctype html><html><meta charset="utf-8"><title>GeoStation 3D terrain</title>
<style>body{margin:0;background:#101d28;color:#d8efea;font:15px system-ui}header{padding:16px 22px;background:#172d3a}h1{margin:0;color:#73e4b4}p{margin:8px 0}main{padding:16px}canvas{width:100%;height:65vh;display:block;background:#0b1823;border:1px solid #375464;touch-action:none}label{margin-right:16px}a{color:#73e4b4}input{vertical-align:middle}</style>
<header><h1>GEOSTATION · 3D surface grid</h1><p id="meta"></p><a href="capture_grid.html">Capture grid</a> · <a href="terrain_grid.csv">Grid CSV</a> · <a href="terrain_grid.json">Grid JSON</a></header><main>
<label>Rotate <input type=range id=rot min=-180 max=180 value=35></label><label>Elevation exaggeration <input type=range id=ex min=0.25 max=5 step=.25 value=1></label><label>Zoom <input type=range id=zoom min=.35 max=3 step=.05 value=1></label><canvas id=c></canvas><p>Drag to rotate and tilt. Colors show relative surface height. Blank cells are missing data, not flat terrain. This view is reconstructed from actual images, not a simulated terrain.</p></main>
<script>
const g=__GRID_DATA__,c=document.getElementById('c'),ctx=c.getContext('2d'),el=id=>document.getElementById(id);
el('meta').textContent=g.method+' | '+g.coordinate_system+' | '+g.valid_cells+' valid cells / '+g.width*g.height;
let xmin=Infinity,xmax=-Infinity,ymin=Infinity,ymax=-Infinity,zmin=Infinity,zmax=-Infinity;
for(const [r,k,x,y,z] of g.cells){xmin=Math.min(xmin,x);xmax=Math.max(xmax,x);ymin=Math.min(ymin,y);ymax=Math.max(ymax,y);zmin=Math.min(zmin,z);zmax=Math.max(zmax,z)}
const span=Math.max(xmax-xmin,ymax-ymin,1e-8), xmid=(xmin+xmax)/2,ymid=(ymin+ymax)/2,zmid=(zmin+zmax)/2,grid=new Map(g.cells.map(v=>[v[0]+','+v[1],v]));
let pitch=.65,drag=null;
function draw(){let w=c.clientWidth,h=c.clientHeight,d=devicePixelRatio||1;c.width=w*d;c.height=h*d;ctx.scale(d,d);ctx.clearRect(0,0,w,h);
let a=+el('rot').value*Math.PI/180,e=+el('ex').value,scale=Math.min(w,h)*.72/span*(+el('zoom').value);
function pos(v){let x=v[2]-xmid,y=v[3]-ymid,z=(v[4]-zmid)*e,A=x*Math.cos(a)-y*Math.sin(a),B=x*Math.sin(a)+y*Math.cos(a);return [w/2+A*scale,h/2+(B*Math.sin(pitch)-z*Math.cos(pitch))*scale,B*Math.cos(pitch)+z*Math.sin(pitch)]}
function color(z){let t=(z-zmin)/(zmax-zmin||1);return 'hsl('+ (218-175*t)+',72%,'+(40+22*t)+'%)'}
let quads=[];for(const v of g.cells){let [r,k]=v,vs=[v,grid.get(r+','+(k+1)),grid.get((r+1)+','+(k+1)),grid.get((r+1)+','+k)];if(vs.every(Boolean)){let pp=vs.map(pos);quads.push({p:pp,z:vs.reduce((a,b)=>a+b[4],0)/4,depth:pp.reduce((a,b)=>a+b[2],0)/4})}}
quads.sort((a,b)=>a.depth-b.depth);for(const q of quads){ctx.beginPath();q.p.forEach((p,i)=>i?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1]));ctx.closePath();ctx.fillStyle=color(q.z);ctx.fill();ctx.strokeStyle='rgba(10,20,30,.35)';ctx.stroke()}
if(!quads.length||g.valid_cells<g.width*g.height*.9){let pts=g.cells.map(v=>({p:pos(v),z:v[4]})).sort((a,b)=>a.p[2]-b.p[2]);for(const {p,z} of pts){ctx.fillStyle=color(z);ctx.fillRect(p[0]-1,p[1]-1,2.5,2.5)}}
ctx.fillStyle='#c3d8df';ctx.font='13px system-ui';ctx.fillText('Relative height: '+zmin.toPrecision(4)+' to '+zmax.toPrecision(4),12,22)}
['rot','zoom','ex'].forEach(x=>el(x).addEventListener('input',draw));c.onpointerdown=e=>{drag=[e.clientX,e.clientY];c.setPointerCapture(e.pointerId)};c.onpointermove=e=>{if(drag){let a=+el('rot').value+(e.clientX-drag[0])*.6;el('rot').value=((a+180)%360+360)%360-180;pitch=Math.max(.1,Math.min(1.5,pitch+(e.clientY-drag[1])*.008));drag=[e.clientX,e.clientY];draw()}};c.onpointerup=c.onpointercancel=()=>drag=null;window.addEventListener('resize',draw);draw();
</script></html>"""

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode",choices=["panorama","orthomosaic"],default="orthomosaic")
    parser.add_argument("--zip",type=Path,help="Process a previously downloaded survey instead of fetching the current one.")
    parser.add_argument("--output",type=Path,default=DEFAULT_ROOT)
    parser.add_argument("--local",action="store_true",help="For multiview orthomosaic only: omit approximate GPS control.")
    parser.add_argument("--project",type=Path,help="Reuse an already extracted project")
    parser.add_argument("--grid-only",action="store_true",help="Generate viewer from existing ODM results")
    args = parser.parse_args()
    project = args.project.resolve() if args.project else extract(args.zip,args.output) if args.zip else fetch(args.output)
    if args.grid_only:
        contact_grid(project)
        terrain_grid(project,args.local)
        return
    print("Survey saved:", project, flush=True)
    files = sorted((project/"images").glob("*.jpg"))
    if len(files) < 2:
        raise RuntimeError("At least two overlapping images are needed.")
    plan = json.loads((project/"plan.json").read_text()) if (project/"plan.json").exists() else {}
    contact_grid(project)
    if args.mode == "panorama":
        panorama(project,files)
    else:
        orthomosaic(project,files,plan,args.local)
        terrain_grid(project,args.local)

if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as e:
        print("Processing stopped:",e,file=sys.stderr)
        sys.exit(1)
