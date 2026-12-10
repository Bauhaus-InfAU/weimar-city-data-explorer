"""Pedestrian counting gates of all years -> one register with common gate names + one Excel workbook.

Inputs
  web/layers/data/weimar_counting_gates.geojson                    2016 gates A1..U6 as on the map (build_counting_gates.py)
  data/raw/teacher_ss_model/Calculations/Pedestrian counting (3).csv   2016 counts (original table, values as they are)
  data/raw/teacher_ss_model/Final routes/UDE_SpaceSyntax.3dm       2025 points: Rhino layer "Counting Points WS25",
        object name = point number 1..52, local origin ORIGIN (same as the teacher's street model)
  data/raw/teacher_ss_model/Final routes/Counting Table - Streets of Weimar - Tabellenblatt1.csv
        2025 peak hour: Street ID (= point number), Vehicles / h, Pedestrians / h; -1 = not counted
  data/raw/teacher_ss_model/calc_2026/UDE_SpaceSyntax_Weimar.3dm   2026 points: Rhino layer "Counting Points WS26",
        object name = point number 1..19, same local origin
  data/raw/teacher_ss_model/calc_2026/Counting Table _ Streets of Weimar _ WS26 - Tabellenblatt1.csv
        2026: Street ID (= point number), Vehicles / h, Pedestrians / h + the students' other columns
  web/layers/data/weimar_atkis_{strassenachse,fahrwegachse,wegpfadsteig,platz}.geojson   street names

Matching (2025 point -> 2016 gate): the nearest ATKIS street of both points has the same name, the gate is within
MATCH_MAX, and no other named street crosses the straight line between them (= same block). One gate per point,
closest wins. Matches farther than FAR_NOTE and unmatched points with a same-street gate within NEAR_NOTE
(separated by a cross street) are flagged in `note`.
New gates: points without a match get NEW_LETTERS + 1..6, in the order of their number (2016 uses A..U without Q).
2026 points go through the same rule against all gates of 2016 + 2025; a matched point takes the position of the gate.

Outputs
  data/processed/counting/weimar_counting_register.geojson   one Point per gate (2016 position if it has one)
  output/counting/Weimar_pedestrian_counting.xlsx            sheets: Gates, Renaming 2025, Renaming 2026, Counts, Peak 16-18, Notes
  output/counting/renaming_2025.csv                          2025 number -> gate
  output/counting/counts_2025_by_gate.csv                    2025 counts under the common gate names (join with 2016 on Counting Gate)
  output/counting/renaming_2016.csv                          2016 number (1..120, order of the teacher's table) -> gate
  output/counting/renaming_2026.csv                          2026 number -> gate
  output/counting/counts_2026_by_gate.csv                    copy of the 2026 table + gate name + corrected position
  output/counting/gates_coordinates.csv                      every gate: EPSG:25832, WGS84, Rhino local (- ORIGIN)
  web/layers/data/weimar_counting_gates_2025.geojson         the 25 new gates only (the 2016 ones are on the map already)
"""
import csv, json, math, re
from pathlib import Path
import rhino3dm
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pyproj import Transformer
from shapely.geometry import LineString, Point, shape
from shapely.ops import transform
from shapely.strtree import STRtree

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data/raw/teacher_ss_model"
GATES_2016 = ROOT / "web/layers/data/weimar_counting_gates.geojson"
COUNTS_2016 = RAW / "Calculations/Pedestrian counting (3).csv"
POINTS_2025 = RAW / "Final routes/UDE_SpaceSyntax.3dm"
COUNTS_2025 = RAW / "Final routes/Counting Table - Streets of Weimar - Tabellenblatt1.csv"
STREETS = [ROOT / f"web/layers/data/weimar_atkis_{n}.geojson" for n in ("strassenachse", "fahrwegachse", "wegpfadsteig", "platz")]
OUT_GEOJSON = ROOT / "data/processed/counting/weimar_counting_register.geojson"
POINTS_2026 = RAW / "calc_2026/UDE_SpaceSyntax_Weimar.3dm"
COUNTS_2026 = RAW / "calc_2026/Counting Table _ Streets of Weimar _ WS26 - Tabellenblatt1.csv"
OUT_XLSX = ROOT / "output/counting/Weimar_pedestrian_counting.xlsx"
OUT_RENAME = ROOT / "output/counting/renaming_2025.csv"
OUT_COUNTS_2025 = ROOT / "output/counting/counts_2025_by_gate.csv"
OUT_RENAME_16 = ROOT / "output/counting/renaming_2016.csv"
OUT_RENAME_26 = ROOT / "output/counting/renaming_2026.csv"
OUT_COUNTS_2026 = ROOT / "output/counting/counts_2026_by_gate.csv"
OUT_COORDS = ROOT / "output/counting/gates_coordinates.csv"   # every gate: EPSG:25832, WGS84, Rhino local frame
OUT_NEW_GATES =ROOT / "web/layers/data/weimar_counting_gates_2025.geojson"   # gates first counted in 2025 (V1..), for the map

ORIGIN = (662000.0, 5650000.0)
LAYER_2025 = "Counting Points WS25"
LAYER_2026 = "Counting Points WS26"
MATCH_MAX = 120.0     # m - same street + same block, but not farther than this
FAR_NOTE = 50.0       # m - matches farther than this are flagged
NEAR_NOTE = 80.0      # m - unmatched point with a same-street gate this close (across a cross street) is flagged
CROSS_BUF = 8.0       # m - corridor around the straight line point-gate in which cross streets are looked for
END_SKIP = 15.0       # m - a street touching the corridor this close to either end is the point's own junction
COUNT_TO_HOUR = 4     # 2016 counts last 15 minutes (counting sheet), the workbook shows them per hour
NEW_LETTERS = ["V", "W", "X", "Y", "Z", "AA", "AB"]   # six names per letter; Z1 was the last of 2025
TO = Transformer.from_crs(4326, 25832, always_xy=True).transform
FR = Transformer.from_crs(25832, 4326, always_xy=True).transform


def load_streets():
    geoms, names = [], []
    for p in STREETS:
        for f in json.load(open(p, encoding="utf8"))["features"]:
            n = f["properties"].get("name") or f["properties"].get("Name")
            if n and n != "-9998":
                geoms.append(transform(TO, shape(f["geometry"]))); names.append(n)
    return geoms, names, STRtree(geoms)


def load_2016():
    gates = {f["properties"]["gate"]: TO(*f["geometry"]["coordinates"]) for f in json.load(open(GATES_2016, encoding="utf8"))["features"]}
    rows = {r["Counting Gate"].strip(): r for r in csv.DictReader(open(COUNTS_2016, encoding="utf8"))}
    cols = [c for c in next(iter(rows.values())) if c not in ("Counting Gate", "X", "Y")]
    return gates, rows, cols


def load_points(path, layer):
    m = rhino3dm.File3dm.Read(str(path))
    li = next(i for i, l in enumerate(m.Layers) if l.Name == layer)
    pts = {}
    for o in m.Objects:
        if o.Attributes.LayerIndex == li and isinstance(o.Geometry, rhino3dm.Point):
            n = int(o.Attributes.Name); assert n not in pts, f"point {n} twice"
            pts[n] = (o.Geometry.Location.X + ORIGIN[0], o.Geometry.Location.Y + ORIGIN[1])
    return pts


def load_2025():
    pts = load_points(POINTS_2025, LAYER_2025)
    counts = {}
    for r in csv.DictReader(open(COUNTS_2025, encoding="utf-8-sig")):
        v = lambda k: None if int(r[k]) < 0 else int(r[k])
        counts[int(r["Street ID"])] = {"student": int(r["Student ID"]), "veh": v("Vehicles / h"), "ped": v("Pedestrians / h")}
    assert set(counts) == set(pts), f"table and 3dm differ: {sorted(set(counts) ^ set(pts))}"
    return pts, counts


def load_2026():
    pts = load_points(POINTS_2026, LAYER_2026)
    counts = {}
    for r in csv.DictReader(open(COUNTS_2026, encoding="utf-8-sig")):
        r = {k: v for k, v in r.items() if k}    # the table starts with an empty column
        v = lambda k: None if int(r[k]) < 0 else int(r[k])
        counts[int(r["Street ID"])] = {"veh": v("Vehicles / h"), "ped": v("Pedestrians / h"), "row": r}
    assert set(counts) == set(pts), f"table and 3dm differ: {sorted(set(counts) ^ set(pts))}"
    return pts, counts


def gate_key(g):
    letters, num = re.fullmatch(r"([A-Z]+)(\d+)", g).groups()
    return (len(letters), letters, int(num))


def main():
    sg, sn, st = load_streets()
    def street(xy):
        return sn[st.nearest(Point(xy))]
    def cross_streets(a, b, name):
        corr = LineString([a, b]).buffer(CROSS_BUF); out = set()
        for j in st.query(corr):
            if sn[j] == name: continue
            it = sg[j].intersection(corr)
            if not it.is_empty and it.distance(Point(a)) > END_SKIP and it.distance(Point(b)) > END_SKIP: out.add(sn[j])
        return sorted(out)

    def match_points(points, gates):
        """Same street + same block, closest first, one gate per point. -> {point: (gate, m)}, {point: rejected same-street gate}, {point: street}"""
        s_pts = {n: street(xy) for n, xy in points.items()}
        s_gates = {g: street(xy) for g, xy in gates.items()}
        cands = []      # (distance, point, gate)
        near = {}       # point -> (gate, distance, cross streets): closest same-street gate rejected for a cross street
        for n, xy in points.items():
            for g, gxy in gates.items():
                d = math.dist(xy, gxy)
                if d > max(MATCH_MAX, NEAR_NOTE) or s_gates[g] != s_pts[n]: continue
                cr = cross_streets(xy, gxy, s_pts[n])
                if not cr and d <= MATCH_MAX: cands.append((d, n, g))
                elif cr and d <= NEAR_NOTE and (n not in near or d < near[n][1]): near[n] = (g, d, cr)
        match, used = {}, set()
        for d, n, g in sorted(cands):
            if n in match or g in used: continue
            match[n] = (g, d); used.add(g)
        return match, near, s_pts

    g16, rows16, cols16 = load_2016()
    p25, c25 = load_2025()
    p26, c26 = load_2026()
    s16 = {g: street(xy) for g, xy in g16.items()}
    match, near, s25 = match_points(p25, g16)

    new_names, k = {}, 0
    for n in sorted(p25):
        if n not in match:
            new_names[n] = f"{NEW_LETTERS[k // 6]}{k % 6 + 1}"; k += 1

    rename = []
    for n in sorted(p25):
        if n in match:
            g, d = match[n]
            note = f"far: {d:.0f} m along the same street, no cross street between - check" if d > FAR_NOTE else ""
            rename.append({"point2025": n, "gate": g, "status": "matched 2016", "gate2016": g, "distance_m": round(d, 1), "street": s25[n], "note": note})
        else:
            note = ""
            if n in near:
                g, d, cr = near[n]
                note = f"{g} is {d:.0f} m away on the same street, but {', '.join(cr)} crosses between - kept as new"
            rename.append({"point2025": n, "gate": new_names[n], "status": "new", "gate2016": "", "distance_m": None, "street": s25[n], "note": note})

    # register: every 2016 gate + every new 2025 gate
    by_gate = {r["gate"]: r for r in rename}
    reg = []
    for i, g in enumerate(g16, 1):      # 2016 has no numbers of its own: order of the table, A1 = 1 .. U6 = 120
        r = by_gate.get(g)
        reg.append({"gate": g, "years": "2016, 2025" if r else "2016", "point2016": i, "point2025": r["point2025"] if r else None,
                    "street": s16[g], "xy": g16[g], "distance_m": r["distance_m"] if r else None, "note": r["note"] if r else ""})
    for r in rename:
        if r["status"] == "new":
            reg.append({"gate": r["gate"], "years": "2025", "point2025": r["point2025"], "street": r["street"],
                        "xy": p25[r["point2025"]], "distance_m": None, "note": r["note"]})

    # 2026: the same rule against all gates known so far; a matched point takes the gate's position
    match26, near26, s26 = match_points(p26, {r["gate"]: r["xy"] for r in reg})
    by_gate = {r["gate"]: r for r in reg}
    rename26 = []
    for n in sorted(p26):
        if n in match26:
            g, d = match26[n]; r = by_gate[g]
            note = f"far: {d:.0f} m along the same street, no cross street between - check" if d > FAR_NOTE else ""
            rename26.append({"point2026": n, "gate": g, "status": f"matched {r['years']}", "distance_m": round(d, 1), "street": r["street"], "note": note})
            r.update(years=f"{r['years']}, 2026", point2026=n, distance26_m=round(d, 1), note26=note)
        else:
            note = ""
            if n in near26:
                g, d, cr = near26[n]
                note = f"{g} is {d:.0f} m away on the same street, but {', '.join(cr)} crosses between - kept as new"
            name = f"{NEW_LETTERS[k // 6]}{k % 6 + 1}"; k += 1
            rename26.append({"point2026": n, "gate": name, "status": "new", "distance_m": None, "street": s26[n], "note": note})
            reg.append({"gate": name, "years": "2026", "point2025": None, "street": s26[n], "xy": p26[n], "distance_m": None, "note": "",
                        "point2026": n, "distance26_m": None, "note26": note})

    write_geojson(reg, c25, c26)
    write_rename([{"point2016": r["point2016"], "gate": r["gate"], "street": r["street"]} for r in reg if r.get("point2016")], OUT_RENAME_16)
    write_rename(rename, OUT_RENAME)
    write_rename(rename26, OUT_RENAME_26)
    write_counts_2025(rename, c25)
    write_counts_2026(rename26, reg, c26, p26)
    write_coords(reg, p25, p26)
    write_xlsx(reg, rename, rename26, rows16, cols16, c25, c26)
    print(f"2025 points {len(p25)}: matched {len(match)}, new {len(new_names)}")
    print(f"2026 points {len(p26)}: matched {len(match26)}, new {len(p26) - len(match26)}; register {len(reg)} gates")


def write_geojson(reg, c25, c26):
    feats = []
    for r in reg:
        c = c25.get(r["point2025"], {}) if r["point2025"] else {}
        d = c26.get(r.get("point2026"), {})
        props = {"gate": r["gate"], "years": r["years"], "point2016": r.get("point2016"), "point2025": r["point2025"], "point2026": r.get("point2026"), "street": r["street"],
                 "c25_veh_h": c.get("veh"), "c25_ped_h": c.get("ped"), "c26_veh_h": d.get("veh"), "c26_ped_h": d.get("ped"),
                 "matchDistance": r["distance_m"], "matchDistance26": r.get("distance26_m"), "note": r["note"] or None, "note26": r.get("note26") or None}
        lng, lat = FR(*r["xy"])
        feats.append({"type": "Feature", "properties": {k: v for k, v in props.items() if v is not None},
                      "geometry": {"type": "Point", "coordinates": [round(lng, 7), round(lat, 7)]}})
    OUT_GEOJSON.parent.mkdir(parents=True, exist_ok=True)
    json.dump({"type": "FeatureCollection", "features": feats}, open(OUT_GEOJSON, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))
    new = [f for f in feats if f["properties"]["years"].startswith("2025")]   # map: the 2016 gates are already in weimar_counting_gates
    json.dump({"type": "FeatureCollection", "features": new}, open(OUT_NEW_GATES, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))


def write_rename(rename, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rename[0])); w.writeheader(); w.writerows(rename)


def write_counts_2025(rename, c25):
    """2025 counts under the common gate names, sorted by gate - to be joined with the 2016 table by `Counting Gate`."""
    rows = sorted(rename, key=lambda r: gate_key(r["gate"]))
    with open(OUT_COUNTS_2025, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Counting Gate", "Point no. 2025 (old name)", "Status", "2016 gate", "Distance to 2016 gate (m)", "Street",
                    "Student ID", "2025_Peak_Vehicles / h", "2025_Peak_Pedestrians / h", "Note"])
        for r in rows:
            c = c25[r["point2025"]]
            w.writerow([r["gate"], r["point2025"], r["status"], r["gate2016"], r["distance_m"] if r["distance_m"] is not None else "",
                        r["street"], c["student"], "" if c["veh"] is None else c["veh"], "" if c["ped"] is None else c["ped"],
                        "not counted" if c["veh"] is None and c["ped"] is None else r["note"]])


def write_counts_2026(rename, reg, c26, p26):
    """The students' 2026 table, every column as it is, in their point order + common gate name + corrected position."""
    xy = {r["gate"]: r["xy"] for r in reg}
    table = [k for k in next(iter(c26.values()))["row"] if k != "Street ID"]
    f3 = lambda v: f"{v:.3f}"
    with open(OUT_COUNTS_2026, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Counting Gate", "Street ID (point no. 2026)", *table, "Status", "Street", "Distance point to gate (m)",
                    "Easting EPSG:25832", "Northing EPSG:25832", "Longitude WGS84", "Latitude WGS84", "Rhino X (local)", "Rhino Y (local)",
                    "Point in the model: Rhino X", "Point in the model: Rhino Y", "Note"])
        for r in rename:
            n = r["point2026"]; (e, nn), (lng, lat) = xy[r["gate"]], FR(*xy[r["gate"]]); q = p26[n]
            w.writerow([r["gate"], n, *[c26[n]["row"][k] for k in table], r["status"], r["street"], "" if r["distance_m"] is None else r["distance_m"],
                        f3(e), f3(nn), f"{lng:.7f}", f"{lat:.7f}", f3(e - ORIGIN[0]), f3(nn - ORIGIN[1]),
                        f3(q[0] - ORIGIN[0]), f3(q[1] - ORIGIN[1]), r["note"]])


def write_coords(reg, p25, p26):
    """Every gate's position in EPSG:25832, WGS84 and the teacher's Rhino frame (EPSG:25832 minus ORIGIN), + the original
    2025 point where a 2025 point was matched to a 2016 gate (the gate keeps its 2016 position)."""
    rows = sorted(reg, key=lambda r: gate_key(r["gate"]))
    f6 = lambda v: f"{v:.3f}"
    with open(OUT_COORDS, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Counting Gate", "Years", "Point no. 2016", "Point no. 2025", "Point no. 2026", "Street", "Position source",
                    "Easting EPSG:25832", "Northing EPSG:25832", "Longitude WGS84", "Latitude WGS84", "Rhino X (local)", "Rhino Y (local)",
                    "2025 point Easting", "2025 point Northing", "2025 point Rhino X", "2025 point Rhino Y", "2016-2025 distance (m)",
                    "2026 point Easting", "2026 point Northing", "2026 point Rhino X", "2026 point Rhino Y", "Gate-2026 distance (m)"])
        for r in rows:
            (e, n), lng_lat = r["xy"], FR(*r["xy"])
            q = p25.get(r["point2025"]) if r["point2025"] else None
            q26 = p26.get(r.get("point2026"))
            w.writerow([r["gate"], r["years"], r.get("point2016") or "", r["point2025"] or "", r.get("point2026") or "", r["street"], "2016 gate" if "2016" in r["years"] else f"{r['years'][:4]} point",
                        f6(e), f6(n), f"{lng_lat[0]:.7f}", f"{lng_lat[1]:.7f}", f6(e - ORIGIN[0]), f6(n - ORIGIN[1]),
                        *([f6(q[0]), f6(q[1]), f6(q[0] - ORIGIN[0]), f6(q[1] - ORIGIN[1])] if q else [""] * 4),
                        "" if r["distance_m"] is None else r["distance_m"],
                        *([f6(q26[0]), f6(q26[1]), f6(q26[0] - ORIGIN[0]), f6(q26[1] - ORIGIN[1])] if q26 else [""] * 4),
                        "" if r.get("distance26_m") is None else r["distance26_m"]])


HEAD = Font(bold=True, color="FFFFFF")
FILL = {"gate": PatternFill("solid", fgColor="1F1F1F"), "2016": PatternFill("solid", fgColor="0F5FB5"),
        "2025": PatternFill("solid", fgColor="C0392B"), "2026": PatternFill("solid", fgColor="1F7A4D")}
FLAG = PatternFill("solid", fgColor="FFF2B3")


def sheet(wb, title, header, rows, fills=None, widths=None, flag_col=None):
    ws = wb.create_sheet(title)
    ws.append(header)
    for i, h in enumerate(header, 1):
        c = ws.cell(1, i); c.font = HEAD; c.fill = (fills or {}).get(i, FILL["gate"])
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append(r)
        if flag_col is not None and r[flag_col]:
            for c in ws[ws.max_row]: c.fill = FLAG
    for i, h in enumerate(header, 1):
        ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, max(10, min(28, len(str(h)) + 2)))
    ws.freeze_panes = "B2"; ws.auto_filter.ref = ws.dimensions
    ws.row_dimensions[1].height = 45
    return ws


def num(v):
    v = (v or "").strip()
    if v == "": return None
    f = float(v); return int(f) if f.is_integer() else f


def write_xlsx(reg, rename, rename26, rows16, cols16, c25, c26):
    wb = Workbook(); wb.remove(wb.active)
    order = sorted(reg, key=lambda r: gate_key(r["gate"]))
    sheet(wb, "Gates", ["Gate", "Years", "Street", "Point no. 2016", "Point no. 2025", "Point no. 2026", "Easting (EPSG:25832)", "Northing (EPSG:25832)",
                        "Longitude", "Latitude", "2016-2025 distance (m)", "Gate-2026 distance (m)", "Note"],
          [[r["gate"], r["years"], r["street"], r.get("point2016"), r["point2025"], r.get("point2026"), round(r["xy"][0], 2), round(r["xy"][1], 2),
            *[round(c, 7) for c in FR(*r["xy"])], r["distance_m"], r.get("distance26_m"),
            "; ".join(x for x in (r["note"], r.get("note26")) if x)] for r in order],
          widths={3: 26, 13: 70}, flag_col=12)
    sheet(wb, "Renaming 2025", ["Point no. 2025 (Rhino name)", "Gate (common name)", "Status", "2016 gate", "Distance (m)", "Street", "Note"],
          [[r["point2025"], r["gate"], r["status"], r["gate2016"], r["distance_m"], r["street"], r["note"]] for r in rename],
          widths={1: 14, 2: 12, 3: 14, 6: 26, 7: 70}, flag_col=6)
    sheet(wb, "Renaming 2026", ["Point no. 2026 (Rhino name)", "Gate (common name)", "Status", "Distance (m)", "Street", "Note"],
          [[r["point2026"], r["gate"], r["status"], r["distance_m"], r["street"], r["note"]] for r in rename26],
          widths={1: 14, 2: 12, 3: 24, 5: 26, 6: 70}, flag_col=5)
    # Counts: one row per gate, 2016 columns as in the teacher's table, then 2025, then 2026
    per_hour = lambda v: None if v is None else v * COUNT_TO_HOUR
    h16 = [f"2016 · {c.replace('_', ' · ').replace('  ', ' ')} / h" for c in cols16]
    h25 = ["2025 · Student ID", "2025 · Vehicles / h (peak)", "2025 · Pedestrians / h (peak)"]
    h26 = ["2026 · Group", "2026 · Vehicles / h", "2026 · Pedestrians / h"]
    fills = {i: FILL["2016"] for i in range(4, 4 + len(h16))} | {i: FILL["2025"] for i in range(4 + len(h16), 7 + len(h16))} \
        | {i: FILL["2026"] for i in range(7 + len(h16), 10 + len(h16))}
    rows = []
    for r in order:
        r16 = rows16.get(r["gate"]); c = c25.get(r["point2025"]) if r["point2025"] else None; d = c26.get(r.get("point2026"))
        rows.append([r["gate"], r["years"], r["street"], *[per_hour(num(r16[k])) if r16 else None for k in cols16],
                     *([c["student"], c["veh"], c["ped"]] if c else [None] * 3),
                     *([int(d["row"]["Group"]), d["veh"], d["ped"]] if d else [None] * 3)])
    sheet(wb, "Counts", ["Gate", "Years", "Street", *h16, *h25, *h26], rows, fills=fills, widths={3: 26})
    # peak: 2016 working days 16-18 next to 2025 peak hour, each in its own units
    pk = []
    for r in order:
        r16 = rows16.get(r["gate"]); c = c25.get(r["point2025"]) if r["point2025"] else None; d = c26.get(r.get("point2026"))
        a = per_hour(num(r16["WorkingDay_Afternoon_Pedestrian All"])) if r16 else None
        b = per_hour(num(r16["WorkingDay2_Afternoon_Pedestrian All"])) if r16 else None
        vals = [v for v in (a, b) if v is not None]
        pk.append([r["gate"], r["years"], r["street"], a, b, sum(vals) / len(vals) if vals else None,
                   c["ped"] if c else None, c["veh"] if c else None, d["ped"] if d else None, d["veh"] if d else None])
    sheet(wb, "Peak 16-18", ["Gate", "Years", "Street", "2016 · Working day 1 · 16-18 · Pedestrian All / h",
                             "2016 · Working day 2 · 16-18 · Pedestrian All / h", "2016 · Mean of the working days / h (one if the other is empty)",
                             "2025 · Pedestrians / h (peak)", "2025 · Vehicles / h (peak)", "2026 · Pedestrians / h", "2026 · Vehicles / h"], pk,
          fills={4: FILL["2016"], 5: FILL["2016"], 6: FILL["2016"], 7: FILL["2025"], 8: FILL["2025"], 9: FILL["2026"], 10: FILL["2026"]}, widths={3: 26})
    ws = wb.create_sheet("Notes"); ws.column_dimensions["A"].width = 140
    for line in [
        "Weimar pedestrian counting - gates of all years under one common name (tools/build_counting_register.py).",
        "",
        "Gate names: 2016 gates keep their names A1..U6 (as on the platform map). A 2025 point gets the name of a 2016 gate when both lie on",
        f"the same street (nearest ATKIS street axis), no other named street crosses between them (same block) and they are <= {MATCH_MAX:.0f} m apart;",
        f"one gate per point, closest first. 2025 points without such a gate are new: {NEW_LETTERS[0]}1..{NEW_LETTERS[0]}6, {NEW_LETTERS[1]}1.. in the order of their 2025 number.",
        "2026 points follow the same rule against all gates of 2016 + 2025 (a matched point takes the gate's position); new ones continue after Z1: Z2..Z6, AA1..",
        f"Yellow rows: match farther than {FAR_NOTE:.0f} m, or a same-street 2016 gate within {NEAR_NOTE:.0f} m rejected because a cross street lies between.",
        "Position in 'Gates': the 2016 position if the gate existed in 2016, else the 2025 position.",
        "",
        "2016: 'Pedestrian counting (3).csv' (teacher), gaps left empty (the platform fills some gaps from the other working day - not here).",
        f"One 2016 count lasts 15 minutes (counting sheet: 'Stop the counting after 15 minutes'), all 2016 values here are per hour = table value x {COUNT_TO_HOUR}.",
        "2025: Rhino 'UDE_SpaceSyntax.3dm', layer 'Counting Points WS25' (object name = point no.) + 'Counting Table - Streets of Weimar'",
        "(peak hour, per hour). -1 in the table = not counted -> empty here.",
        "2026: Rhino 'UDE_SpaceSyntax_Weimar.3dm', layer 'Counting Points WS26' (object name = point no.) + 'Counting Table _ Streets of Weimar _ WS26'.",
        "Missing years stay empty: a gate exists once, whether or not it was counted in a given year.",
    ]:
        ws.append([line])
    OUT_XLSX.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT_XLSX)


if __name__ == "__main__":
    main()
