"""Pedestrian counting gates (teacher's table) -> web/layers/data/weimar_counting_gates.geojson.

Input : data/raw/teacher_ss_model/Calculations/Pedestrian counting (3).csv  (gate, X, Y in a local frame + counts)
Frame : the table is EPSG:25832 rotated by ROT_DEG (counter-clockwise) about the local origin, then translated by SHIFT;
        scale 1.000. Fitted on the 120 gates against the teacher's Untitled.3dm (layer "Points", same order A1..U6,
        each point stored twice): residual < 1e-8 m. The 3dm streets match our network (~0.7 m), so the file is a
        trustworthy georeference. (The earlier version assumed a pure shift and was off by ~27 m median, 68 m max.)
Check : if rhino3dm is installed, every gate is compared with its 3dm point and the script fails above CHECK_TOL.
Output: Point per gate, properties = every CSV column (empty cells omitted) + `zone` (letter of the gate name).
"""
import csv, json, math
from pathlib import Path
from pyproj import Transformer

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data/raw/teacher_ss_model/Calculations/Pedestrian counting (3).csv"
REF_3DM = ROOT / "data/raw/teacher_ss_model/Untitled.3dm"
OUT = ROOT / "web/layers/data/weimar_counting_gates.geojson"
ROT_DEG = 1.9
SHIFT = (655383.3535052543, 5644588.1677195355)
CHECK_TOL = 0.01
FR = Transformer.from_crs(25832, 4326, always_xy=True).transform
_C, _S = math.cos(math.radians(ROT_DEG)), math.sin(math.radians(ROT_DEG))

def to_utm(x, y):
    return x * _C - y * _S + SHIFT[0], x * _S + y * _C + SHIFT[1]

def num(v):
    f = float(v); return int(f) if f.is_integer() else round(f, 3)

def check(utm):
    try:
        import rhino3dm
    except ImportError:
        print("rhino3dm not installed - 3dm check skipped"); return
    m = rhino3dm.File3dm.Read(str(REF_3DM))
    li = next(i for i, l in enumerate(m.Layers) if l.Name == "Points")
    ref = [(o.Geometry.Location.X, o.Geometry.Location.Y) for o in m.Objects if o.Attributes.LayerIndex == li][:len(utm)]
    worst = max((math.hypot(a[0] - b[0], a[1] - b[1]), n) for (n, a), b in zip(utm, ref))
    print(f"3dm check: max deviation {worst[0]:.6f} m ({worst[1]})")
    assert len(ref) == len(utm) and worst[0] < CHECK_TOL, "gates do not match Untitled.3dm points"

feats, utm = [], []
for r in csv.DictReader(open(SRC, encoding="utf8")):
    name = r.pop("Counting Gate").strip()
    e, n = to_utm(float(r.pop("X")), float(r.pop("Y")))
    utm.append((name, (e, n)))
    props = {"gate": name, "zone": name[0]}
    props.update({k: num(v) for k, v in r.items() if v not in ("", None)})
    lng, lat = FR(e, n)
    feats.append({"type": "Feature", "properties": props, "geometry": {"type": "Point", "coordinates": [round(lng, 7), round(lat, 7)]}})
check(utm)
json.dump({"type": "FeatureCollection", "features": feats}, open(OUT, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))
print(OUT, len(feats))
