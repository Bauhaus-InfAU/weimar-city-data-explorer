"""TASK_45 — add nature and roads, draped on the terrain, to the whole-city LOD2 + terrain model.

Reads   output/weimar_lod2_terrain_city/weimar_lod2_terrain_city.3dm   (built by tools/export_lod2_terrain_city.py; NOT changed)
Writes  output/weimar_lod2_terrain_city/weimar_lod2_terrain_city_full.3dm   (+ section "fullModel" in manifest.json, ATTRIBUTION.txt)

Layers added (everything clipped to the city boundary, local origin + grid step taken from manifest.json of the base file):
  Trees                                     OSM points on the terrain
  Land cover::<category>::outline|surface   OSM polygons: closed polylines on the terrain + terrain mesh patch cut along the polygon
  Water::Areas::outline|surface             OSM water polygons, same as land cover
  Water::Waterways                          OSM lines on the terrain
  Roads::Car | Pedestrian paths | Field & service tracks   ATKIS axes on the terrain
  Roads::Squares                            ATKIS Platz, outline on the terrain
  Railway                                   ATKIS Bahnstrecke on the terrain

Terrain rule: heights come from the SAME grid the terrain mesh was built from (Grid in export_lod2_terrain_city.py), exactly
on its triangles (diagonal SW-NE). A line gets a vertex at every crossing with a mesh edge (grid lines + diagonals), so it lies
on the mesh surface. A surface patch = the terrain cells inside the polygon, cells on the outline cut and re-triangulated in
their own plane, lifted by PATCH_LIFT (no z-fighting with the terrain).
Bridges: ATKIS hatDirektUntenExistiert = 1 (something directly below) -> not draped: z linear along the line between the two
draped ends (User Text onBridge = yes).
No terrain (east of E ~667000, DGM tiles missing): the part of an object there lies at z = 0, User Text offTerrain = yes.

Run: python tools/add_layers_lod2_city.py
"""
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio.features
import rhino3dm as r3
import shapely
from affine import Affine
from pyproj import Transformer
from shapely.geometry import LineString, Polygon, shape
from shapely.ops import transform

sys.argv = sys.argv[:1]                      # export_lod2_terrain_city reads the grid step from argv on import
sys.path.insert(0, str(Path(__file__).resolve().parent))
import export_lod2_terrain_city as base     # noqa: E402

ROOT = base.ROOT
DATA = base.WEB / "layers" / "data"
OUT = base.OUT
SRC = OUT / "weimar_lod2_terrain_city.3dm"
DST = OUT / "weimar_lod2_terrain_city_full.3dm"

PATCH_LIFT = 0.05          # m, surface patches above the terrain mesh
EPS = 1e-6

LANDCOVER_ORDER = ["Park & garden", "Meadow & grass", "Forest", "Farmland", "Scrub & wetland", "Sport", "Allotments",
                   "Cemetery", "Orchard & vineyard"]
ROADS = [  # (sub-layer, file, colour)
    ("Car", "weimar_atkis_strassenachse", "#0D0D0D"),
    ("Pedestrian paths", "weimar_atkis_wegpfadsteig", "#E5487F"),
    ("Field & service tracks", "weimar_atkis_fahrwegachse", "#F7A81B"),
]
ATKIS_KEYS = ["ObjektartText", "Name", "name", "Zweitname", "BreiteDerFahrbahn", "BreiteDesVerkehrsweges", "AnzahlDerFahrstreifen",
              "Fahrtrichtung", "Funktion", "Widmung", "StrassenSchluessel", "hatDirektUntenExistiert", "Bahnkategorie",
              "Elektrifizierung", "AnzahlDerStreckengleise", "Spurweite"]
OSM_SKIP = {"geometry"}

TO_UTM = Transformer.from_crs(4326, 25832, always_xy=True).transform


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[k:k + 2], 16) for k in (0, 2, 4))


def load(name):
    gj = json.loads((DATA / f"{name}.geojson").read_text(encoding="utf-8"))
    out = []
    for f in gj["features"]:
        if not f.get("geometry"):
            continue
        g = shapely.make_valid(transform(TO_UTM, shape(f["geometry"])))
        out.append((g, f.get("properties") or {}))
    return out


def clean_value(v):
    if v is None:
        return None
    s = str(v).strip()
    if s in ("", "-9998.0", "-9998", "None", "nan"):
        return None
    return s


def parts(geom, kind):
    """Polygon / LineString parts of any geometry (collections from clipping included)."""
    if geom is None or geom.is_empty:
        return []
    if kind == "line":
        geom = shapely.line_merge(geom) if geom.geom_type in ("MultiLineString", "GeometryCollection") and \
            all(p.geom_type in ("LineString", "MultiLineString") for p in getattr(geom, "geoms", [geom])) else geom
    out = []
    for p in getattr(geom, "geoms", [geom]):
        if p.geom_type.startswith("Multi") or p.geom_type == "GeometryCollection":
            out += parts(p, kind)
        elif kind == "poly" and p.geom_type == "Polygon" and p.area > 0.01:
            out.append(p)
        elif kind == "line" and p.geom_type == "LineString" and p.length > 0.01:
            out.append(p)
    return out


# ---------------------------------------------------------------- terrain coverage
def coverage(g, city):
    """city area with terrain (cells with all four heights) and without it."""
    valid = ~np.isnan(g.z)
    cell_valid = valid[:-1, :-1] & valid[:-1, 1:] & valid[1:, :-1] & valid[1:, 1:]
    tr = Affine(g.step, 0, g.x0, 0, g.step, g.y0)
    polys = [shape(geom) for geom, v in rasterio.features.shapes(cell_valid.astype(np.uint8), mask=cell_valid, transform=tr) if v == 1]
    cov = shapely.intersection(shapely.union_all(polys), city).buffer(-0.001)   # 1 mm inside -> every point has a height
    gap = shapely.difference(city, cov)
    shapely.prepare(cov)
    shapely.prepare(gap)
    return cov, gap


class Drape:
    def __init__(self, g, ox, oy):
        self.g, self.ox, self.oy = g, ox, oy
        self.none_hits = 0

    def z(self, x, y):
        z = self.g.height_at(x, y)
        if z is None:        # should not happen inside the coverage; nearest node as a fallback, counted
            self.none_hits += 1
            s = self.g.step
            i = min(max(int(round((x - self.g.x0) / s)), 0), self.g.cols - 1)
            j = min(max(int(round((y - self.g.y0) / s)), 0), self.g.rows - 1)
            z = self.g.node(i, j) or 0.0
        return z

    def line(self, coords):
        """coords (E, N) -> list of (x, y, z) local, with a vertex on every mesh-edge crossing."""
        pts = []
        for a, b in zip(coords[:-1], coords[1:]):
            ts = self.g.crossings(a, b)
            for t in ts:
                if pts and t == 0.0:
                    continue
                x, y = a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])
                if pts and abs(pts[-1][0] - x) < EPS and abs(pts[-1][1] - y) < EPS:
                    continue
                pts.append((x, y, self.z(x, y)))
        return [(x - self.ox, y - self.oy, z) for x, y, z in pts]

    def bridge(self, coords):
        """straight in z between the draped ends, linear along the line length."""
        za, zb = self.z(*coords[0]), self.z(*coords[-1])
        d = np.concatenate([[0], np.cumsum(np.hypot(np.diff([c[0] for c in coords]), np.diff([c[1] for c in coords])))])
        L = d[-1] or 1.0
        return [(x - self.ox, y - self.oy, za + (zb - za) * di / L) for (x, y), di in zip(coords, d)]

    def flat(self, coords):
        return [(x - self.ox, y - self.oy, 0.0) for x, y in coords]

    # -------------------------------------------------------- terrain patch cut along a polygon
    def patch(self, P, lift):
        g, s = self.g, self.g.step
        minx, miny, maxx, maxy = P.bounds
        i0, j0 = max(math.floor((minx - g.x0) / s), 0), max(math.floor((miny - g.y0) / s), 0)
        i1, j1 = min(math.ceil((maxx - g.x0) / s), g.cols - 1), min(math.ceil((maxy - g.y0) / s), g.rows - 1)
        if i1 <= i0 or j1 <= j0:
            return None, 0
        I, J = np.meshgrid(np.arange(i0, i1), np.arange(j0, j1))
        I, J = I.ravel(), J.ravel()
        zc = g.z
        ok = ~(np.isnan(zc[J, I]) | np.isnan(zc[J, I + 1]) | np.isnan(zc[J + 1, I]) | np.isnan(zc[J + 1, I + 1]))
        I, J = I[ok], J[ok]
        boxes = shapely.box(g.x0 + I * s, g.y0 + J * s, g.x0 + (I + 1) * s, g.y0 + (J + 1) * s)
        shapely.prepare(P)
        inside = shapely.contains(P, boxes)
        touch = ~inside & shapely.intersects(P, boxes)

        mesh = r3.Mesh()
        V, F = mesh.Vertices, mesh.Faces
        V.UseDoublePrecisionVertices = True
        index = {}
        ox, oy = self.ox, self.oy

        def vid(x, y, z):
            key = (round(x, 4), round(y, 4))
            k = index.get(key)
            if k is None:
                k = len(index)
                index[key] = k
                V.Add(x - ox, y - oy, z + lift)
            return k

        def node(i, j):
            return vid(g.x0 + i * s, g.y0 + j * s, float(zc[j, i]))

        ntri = 0
        for i, j in zip(I[inside], J[inside]):
            sw, se, ne, nw = node(i, j), node(i + 1, j), node(i + 1, j + 1), node(i, j + 1)
            F.AddFace(sw, se, ne)
            F.AddFace(sw, ne, nw)
            ntri += 2
        for i, j in zip(I[touch], J[touch]):
            Pc = [(g.x0 + (i + a) * s, g.y0 + (j + b) * s, float(zc[j + b, i + a])) for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))]
            for tri in ((Pc[0], Pc[1], Pc[2]), (Pc[0], Pc[2], Pc[3])):
                poly = Polygon([(p[0], p[1]) for p in tri])
                part = shapely.intersection(poly, P)
                if part.is_empty or part.area < 1e-6:
                    continue
                (x1, y1, z1), (x2, y2, z2), (x3, y3, z3) = tri
                det = (x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)
                A = ((z2 - z1) * (y3 - y1) - (z3 - z1) * (y2 - y1)) / det
                B = ((x2 - x1) * (z3 - z1) - (x3 - x1) * (z2 - z1)) / det
                for q in parts(part, "poly"):
                    if poly.difference(q).area < 1e-6:
                        tris = [tri]
                    else:
                        tris = [[(x, y, z1 + A * (x - x1) + B * (y - y1)) for x, y in t.exterior.coords[:3]]
                                for t in shapely.constrained_delaunay_triangles(q).geoms if t.area > 1e-8]
                    for t in tris:
                        a, b, c = (vid(x, y, zz) for x, y, zz in t)
                        if a == b or b == c or a == c:
                            continue
                        F.AddFace(a, b, c)
                        ntri += 1
        if ntri == 0:
            return None, 0
        mesh.Normals.ComputeNormals()
        mesh.Compact()
        return mesh, ntri


# ---------------------------------------------------------------- main
def main():
    t0 = time.time()
    manifest_path = OUT / "manifest.json"
    man = json.loads(manifest_path.read_text(encoding="utf-8"))
    step = int(man["terrain"]["stepM"])
    ox, oy = man["origin"]["originEasting"], man["origin"]["originNorthing"]
    g = base.Grid(step)
    city = base.load_boundary()
    shapely.prepare(city)
    cov, gap = coverage(g, city)
    dr = Drape(g, ox, oy)
    print(f"grid {step} m, origin {ox}/{oy}; city {city.area / 1e6:.2f} km2, with terrain {cov.area / 1e6:.2f} km2, "
          f"without {gap.area / 1e6:.2f} km2")

    doc = r3.File3dm.Read(str(SRC))
    if doc is None:
        raise SystemExit(f"cannot read {SRC}")
    n_base = len(doc.Objects)
    base_layers = [doc.Layers[k].FullPath for k in range(len(doc.Layers))]
    print(f"base file: {n_base} objects, layers {base_layers} ({time.time() - t0:.0f} s)")

    # check: the terrain mesh in the file = this grid (same heights at its vertices)
    ter = [o for o in doc.Objects if doc.Layers[o.Attributes.LayerIndex].Name == "Terrain"]
    tm = ter[0].Geometry
    rng = np.random.default_rng(45)
    diffs = []
    for k in rng.choice(len(tm.Vertices), size=min(20000, len(tm.Vertices)), replace=False):
        v = tm.Vertices[int(k)]
        z = g.height_at(v.X + ox, v.Y + oy)
        if z is not None:
            diffs.append(abs(z - v.Z))
    terrain_check = float(max(diffs))
    print(f"terrain mesh vs grid: max |dz| at {len(diffs)} sampled vertices = {terrain_check:.6f} m")
    if terrain_check > 0.01:
        raise SystemExit("the terrain mesh in the base file does not match the grid -> rebuild the base file first")

    def layer(name, rgb, parent=None):
        L = r3.Layer()
        L.Name = name
        L.Color = (*rgb, 255)
        if parent is not None:
            L.ParentLayerId = doc.Layers[parent].Id
        return doc.Layers.Add(L)

    def attrs(lay, name, props, extra=None):
        a = r3.ObjectAttributes()
        a.LayerIndex = lay
        if name:
            a.Name = str(name)
        for k, v in props.items():
            v = clean_value(v)
            if v is not None:
                a.SetUserString(k, v)
        for k, v in (extra or {}).items():
            a.SetUserString(k, str(v))
        return a

    def add_curve(pts, a, closed=False):
        if closed and (pts[0][0] != pts[-1][0] or pts[0][1] != pts[-1][1]):
            pts = pts + [pts[0]]
        if len(pts) < 2:
            return 0
        pl = r3.Polyline([r3.Point3d(*p) for p in pts])
        doc.Objects.AddCurve(pl.ToPolylineCurve(), a)
        return 1

    stats = {}
    mid_check = []          # (E, N, z) of draped segment midpoints, verified at the end
    total_patch_tri = 0

    def note(layer_name, key, n=1):
        stats.setdefault(layer_name, {}).setdefault(key, 0)
        stats[layer_name][key] += n

    def sample_mids(pts):
        if len(pts) > 1 and rng.random() < 0.05:
            for p, q in zip(pts[:-1], pts[1:]):
                mid_check.append(((p[0] + q[0]) / 2 + ox, (p[1] + q[1]) / 2 + oy, (p[2] + q[2]) / 2))

    def add_lines(geom, lay, lname, name, props, bridge=False):
        on = shapely.intersection(geom, cov)
        off = shapely.intersection(geom, gap)
        for ln in parts(on, "line"):
            c = list(ln.coords)
            if bridge:
                pts = dr.bridge(c)
                n = add_curve(pts, attrs(lay, name, props, {"onBridge": "yes"}))
                note(lname, "onBridge", n)
            else:
                pts = dr.line(c)
                sample_mids(pts)
                n = add_curve(pts, attrs(lay, name, props))
            note(lname, "curves", n)
        for ln in parts(off, "line"):
            n = add_curve(dr.flat(list(ln.coords)), attrs(lay, name, props, {"offTerrain": "yes"}))
            note(lname, "curves", n)
            note(lname, "offTerrain", n)

    def add_outline_poly(geom, lay, lname, name, props):
        for zone, off in ((cov, False), (gap, True)):
            for p in parts(shapely.intersection(geom, zone), "poly"):
                for ring in [p.exterior, *p.interiors]:
                    c = list(ring.coords)
                    pts = dr.flat(c) if off else dr.line(c)
                    if not off:
                        sample_mids(pts)
                    n = add_curve(pts, attrs(lay, name, props, {"offTerrain": "yes"} if off else None), closed=True)
                    note(lname, "curves", n)
                    if off:
                        note(lname, "offTerrain", n)

    def add_surface(geom, lay, lname, name, props):
        nonlocal total_patch_tri
        for p in parts(shapely.intersection(geom, cov), "poly"):
            mesh, ntri = dr.patch(p, PATCH_LIFT)
            if mesh is None:
                note(lname, "tooSmall")
                continue
            doc.Objects.AddMesh(mesh, attrs(lay, name, props, {"liftM": PATCH_LIFT, "areaM2": f"{p.area:.1f}"}))
            note(lname, "meshes")
            note(lname, "triangles", ntri)
            total_patch_tri += ntri
        for p in parts(shapely.intersection(geom, gap), "poly"):
            # no terrain: flat planar mesh at z = 0 (same look, marked)
            m = r3.Mesh()
            m.Vertices.UseDoublePrecisionVertices = True
            tris = [t for t in shapely.constrained_delaunay_triangles(p).geoms if t.area > 1e-8]
            idx = {}
            for t in tris:
                ids = []
                for x, y in t.exterior.coords[:3]:
                    k = (round(x, 4), round(y, 4))
                    if k not in idx:
                        idx[k] = len(idx)
                        m.Vertices.Add(x - ox, y - oy, 0.0)
                    ids.append(idx[k])
                m.Faces.AddFace(*ids)
            if tris:
                m.Normals.ComputeNormals()
                m.Compact()
                doc.Objects.AddMesh(m, attrs(lay, name, props, {"offTerrain": "yes", "areaM2": f"{p.area:.1f}"}))
                note(lname, "meshes")
                note(lname, "offTerrain")

    # ---- Trees
    pal = {c["name"]: hex_rgb(c["color"]) for c in json.loads((base.WEB / "layers/layers.json").read_text(encoding="utf-8"))["landcoverCategories"]}
    layTrees = layer("Trees", hex_rgb("#2B7F5B"))
    for geom, props in load("osm_trees"):
        if not shapely.contains_xy(city, geom.x, geom.y):
            continue
        if shapely.contains_xy(cov, geom.x, geom.y):
            z, extra = dr.z(geom.x, geom.y), None
        else:
            z, extra = 0.0, {"offTerrain": "yes"}
            note("Trees", "offTerrain")
        doc.Objects.AddPoint(r3.Point3d(geom.x - ox, geom.y - oy, z), attrs(layTrees, props.get("osmId"), props, extra))
        note("Trees", "points")
    print(f"trees {stats['Trees']} ({time.time() - t0:.0f} s)")

    # ---- Land cover
    layLC = layer("Land cover", (123, 194, 154))
    lc_layers = {}
    for cat in LANDCOVER_ORDER:
        p = layer(cat, pal[cat], layLC)
        lc_layers[cat] = (layer("outline", pal[cat], p), layer("surface", pal[cat], p))
    lc = load("osm_landcover")
    lc_in = []
    for geom, props in lc:
        cat = props.get("landcover")
        if cat not in lc_layers or not shapely.intersects(city, geom):
            if cat not in lc_layers:
                note("Land cover", "unknownCategory")
            continue
        geom = shapely.intersection(geom, city)
        if not parts(geom, "poly"):
            continue
        lc_in.append((geom, cat))
        lo, ls = lc_layers[cat]
        name = props.get("osmId")
        props = {**props, "category": cat}
        add_outline_poly(geom, lo, f"Land cover::{cat}::outline", name, props)
        add_surface(geom, ls, f"Land cover::{cat}::surface", name, props)
        note("Land cover", "features")
    print(f"land cover {len(lc_in)} features ({time.time() - t0:.0f} s)")

    # overlaps between land-cover polygons (reported, not cut)
    tree = shapely.STRtree([gm for gm, _ in lc_in])
    pairs = tree.query([gm for gm, _ in lc_in], predicate="intersects")
    overlap = {}
    for a, b in zip(*pairs):
        if a >= b:
            continue
        ar = shapely.intersection(lc_in[a][0], lc_in[b][0]).area
        if ar > 1.0:
            key = " / ".join(sorted([lc_in[a][1], lc_in[b][1]]))
            o = overlap.setdefault(key, {"pairs": 0, "areaM2": 0.0})
            o["pairs"] += 1
            o["areaM2"] += ar
    overlap = {k: {"pairs": v["pairs"], "areaM2": round(v["areaM2"])} for k, v in sorted(overlap.items(), key=lambda kv: -kv[1]["areaM2"])}

    # ---- Water
    layW = layer("Water", hex_rgb("#0F5FB5"))
    pA = layer("Areas", hex_rgb("#0F5FB5"), layW)
    layWo, layWs = layer("outline", hex_rgb("#0F5FB5"), pA), layer("surface", hex_rgb("#0F5FB5"), pA)
    layWw = layer("Waterways", hex_rgb("#0F5FB5"), layW)
    for geom, props in load("osm_water_areas"):
        if not shapely.intersects(city, geom):
            continue
        geom = shapely.intersection(geom, city)
        add_outline_poly(geom, layWo, "Water::Areas::outline", props.get("osmId"), props)
        add_surface(geom, layWs, "Water::Areas::surface", props.get("osmId"), props)
    for geom, props in load("osm_waterways"):
        if shapely.intersects(city, geom):
            add_lines(shapely.intersection(geom, city), layWw, "Water::Waterways", props.get("osmId"), props)
    print(f"water done ({time.time() - t0:.0f} s)")

    # ---- Roads + railway (ATKIS)
    layR = layer("Roads", (13, 13, 13))

    def atkis_props(p):
        return {k: p.get(k) for k in ATKIS_KEYS} | {"atkisId": p.get("eindeutigerObjektidentifikator")}

    for sub, fname, col in ROADS:
        lay = layer(sub, hex_rgb(col), layR)
        for geom, props in load(fname):
            if not shapely.intersects(city, geom):
                continue
            bridge = str(props.get("hatDirektUntenExistiert")) == "1"
            add_lines(shapely.intersection(geom, city), lay, f"Roads::{sub}", props.get("eindeutigerObjektidentifikator"),
                      atkis_props(props), bridge=bridge)
    layS = layer("Squares", hex_rgb("#FFD500"), layR)
    for geom, props in load("weimar_atkis_platz"):
        if shapely.intersects(city, geom):
            add_outline_poly(shapely.intersection(geom, city), layS, "Roads::Squares",
                             props.get("eindeutigerObjektidentifikator"), atkis_props(props))
    layRail = layer("Railway", (90, 90, 90))
    for geom, props in load("weimar_atkis_bahnstrecke"):
        if shapely.intersects(city, geom):
            add_lines(shapely.intersection(geom, city), layRail, "Railway", props.get("eindeutigerObjektidentifikator"),
                      atkis_props(props), bridge=str(props.get("hatDirektUntenExistiert")) == "1")
    print(f"roads + railway done ({time.time() - t0:.0f} s)")

    # ---- checks
    md = [abs(g.height_at(x, y) - z) for x, y, z in mid_check]
    drape_check = float(max(md)) if md else 0.0
    print(f"drape check: {len(md)} segment midpoints, max |dz| to the mesh = {drape_check:.2e} m; height fallbacks {dr.none_hits}")
    if drape_check > 1e-3:
        raise SystemExit("draped segments leave the terrain surface")

    count = len(doc.Objects)
    if not doc.Write(str(DST), 8):
        raise SystemExit("rhino3dm could not write the file")
    back = r3.File3dm.Read(str(DST))
    if back is None or len(back.Objects) != count:
        raise SystemExit(f"read-back failed: {None if back is None else len(back.Objects)} of {count} objects")
    size = DST.stat().st_size
    print(f"written {DST} — {size / 1048576:.1f} MB, {count} objects ({count - n_base} new), read back OK ({time.time() - t0:.0f} s)")

    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    man["fullModel"] = {
        "generated": generated, "script": "tools/add_layers_lod2_city.py", "file": DST.name, "bytes": size,
        "baseFile": SRC.name, "baseObjects": n_base, "objects": count,
        "rules": {
            "drape": "heights from the terrain grid exactly on the mesh triangles; a vertex on every mesh-edge crossing",
            "surface": f"terrain cells inside the polygon, cells on the outline cut in their own plane, lifted {PATCH_LIFT} m (liftM)",
            "bridges": "ATKIS hatDirektUntenExistiert = 1: z linear between the draped ends (onBridge = yes)",
            "noTerrain": "part of an object east of the DGM coverage: z = 0, offTerrain = yes",
            "clip": "city boundary",
        },
        "coverage": {"cityKm2": round(city.area / 1e6, 3), "withTerrainKm2": round(cov.area / 1e6, 3),
                     "withoutTerrainKm2": round(gap.area / 1e6, 3)},
        "checks": {"terrainMeshVsGridMaxDz": round(terrain_check, 6), "drapeMidpoints": len(md),
                   "drapeMaxDz": drape_check, "heightFallbacks": dr.none_hits, "readBack": "OK"},
        "surfaceTriangles": total_patch_tri,
        "layers": stats,
        "landcoverOverlaps": overlap,
        "sources": {
            "Trees": "web/layers/data/osm_trees.geojson", "Land cover": "web/layers/data/osm_landcover.geojson",
            "Water::Areas": "web/layers/data/osm_water_areas.geojson", "Water::Waterways": "web/layers/data/osm_waterways.geojson",
            **{f"Roads::{s}": f"web/layers/data/{f}.geojson" for s, f, _ in ROADS},
            "Roads::Squares": "web/layers/data/weimar_atkis_platz.geojson", "Railway": "web/layers/data/weimar_atkis_bahnstrecke.geojson",
        },
    }
    manifest_path.write_text(json.dumps(man, indent=2, ensure_ascii=False), encoding="utf-8")
    att = OUT / "ATTRIBUTION.txt"
    lines = att.read_text(encoding="utf-8").rstrip("\n").split("\n")
    lines = lines[:next((k for k, l in enumerate(lines) if l.startswith("--- full model")), len(lines))]
    lines += ["", f"--- full model ({DST.name}), added {generated}",
              "Trees, Land cover, Water: © OpenStreetMap contributors, ODbL 1.0",
              "Roads, Squares, Railway: © GDI-Th, ATKIS Basis-DLM, Datenlizenz Deutschland – Namensnennung 2.0"]
    att.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(stats, indent=1, ensure_ascii=False))
    print("land cover overlaps:", json.dumps(overlap, ensure_ascii=False))


if __name__ == "__main__":
    main()
