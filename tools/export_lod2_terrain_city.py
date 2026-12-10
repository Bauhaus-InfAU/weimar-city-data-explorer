"""LOD2 buildings + terrain mesh of the whole city of Weimar, clipped to the city boundary -> one .3dm.

Same data and the same rules as the Export zone of "Detailled Buildings (LOD2)" on the platform (web/detailed.js +
web/terrain_export.js), but built offline in Python (no 2 GB WASM limit, no 100 MB parts):
  - buildings: web/layers/data/weimar_detailed_buildings.{json,bin} (WEGA LoD2 with roofs, the same meshes the site exports);
    a building is taken WHOLE when the centroid of its floor lies inside the city boundary (never cut);
  - terrain: web/terrain/export/weimar_dgm_<STEP>m.bin (manifest terrainDem.exportGrid), mesh in metres above sea level,
    diagonal SW-NE like the site, clipped EXACTLY along the boundary line (cells on the line are cut and re-triangulated);
  - place on terrain: the floor of a building (triangles with z <= LOD2_FLOOR_Z) goes onto the lowest point of the terrain
    mesh under it (User Text baseZ); buildings without terrain under them stay at z = 0 on a separate layer;
  - the DGM ends at E ~ 667000 (13 tiles of the east of the city are not downloaded): the city area without terrain is
    drawn as outlines on the layer "Terrain gap (no DGM)".

Output: output/weimar_lod2_terrain_city/  (weimar_lod2_terrain_city.3dm, manifest.json, ATTRIBUTION.txt)
Run   : python tools/export_lod2_terrain_city.py [step]      (step 10 or 15, default 10)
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
from shapely.geometry import Polygon, shape
from shapely.ops import transform

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
OUT = ROOT / "output" / "weimar_lod2_terrain_city"
STEP = int(sys.argv[1]) if len(sys.argv) > 1 else 10
LOD2_FLOOR_Z = 0.01          # as in web/detailed.js: a triangle with all corners below this is the floor
NUDGE = 1e-6


# ---------------------------------------------------------------- terrain grid (port of web/terrain_export.js)
class Grid:
    def __init__(self, step):
        cfg = json.loads((WEB / "layers/layers.json").read_text(encoding="utf-8"))["terrainDem"]
        ex = cfg["exportGrid"]
        g = ex["grids"][str(step)]
        self.attribution = cfg.get("attribution", "")
        self.step, self.cols, self.rows = step, g["cols"], g["rows"]
        raw = np.fromfile(WEB / g["url"], dtype="<u2").reshape(self.rows, self.cols)
        z = np.where(raw == ex["noData"], np.nan, raw / 100.0)
        self.z = z[::-1, :].copy()          # z[j, i], row j from the SOUTH
        self.x0 = ex["ulx"] + step / 2
        self.y0 = ex["uly"] - (self.rows - 0.5) * step

    def node(self, i, j):
        if i < 0 or j < 0 or i >= self.cols or j >= self.rows:
            return None
        v = self.z[j, i]
        return None if math.isnan(v) else float(v)

    def height_at(self, e, n):
        p, q = (e - self.x0) / self.step, (n - self.y0) / self.step
        if p < 0 or q < 0 or p > self.cols - 1 or q > self.rows - 1:
            return None
        i, j = min(int(math.floor(p)), self.cols - 2), min(int(math.floor(q)), self.rows - 2)
        sw, se, ne, nw = self.node(i, j), self.node(i + 1, j), self.node(i + 1, j + 1), self.node(i, j + 1)
        if sw is None or se is None or ne is None or nw is None:
            return None
        u, v = p - i, q - j
        return sw + u * (se - sw) + v * (ne - se) if v <= u else sw + v * (nw - sw) + u * (ne - nw)

    def crossings(self, a, b):
        s = self.step
        p0, q0, p1, q1 = (a[0] - self.x0) / s, (a[1] - self.y0) / s, (b[0] - self.x0) / s, (b[1] - self.y0) / s
        ts = [0.0, 1.0]
        for f0, f1 in ((p0, p1), (q0, q1), (p0 - q0, p1 - q1)):
            if f0 == f1:
                continue
            for k in range(math.ceil(min(f0, f1)), math.floor(max(f0, f1)) + 1):
                ts.append((k - f0) / (f1 - f0))
        return sorted(ts)

    def min_under_triangle(self, tri):
        """Lowest point of the mesh under one triangle (edges with every mesh-edge crossing + grid nodes inside). None = no terrain."""
        best = None
        for k in range(3):
            a, b = tri[k], tri[(k + 1) % 3]
            nudge = NUDGE / (math.hypot(b[0] - a[0], b[1] - a[1]) or 1)
            for t in self.crossings(a, b):
                for u in (t - nudge, t + nudge):
                    c = min(1.0, max(0.0, u))
                    z = self.height_at(a[0] + c * (b[0] - a[0]), a[1] + c * (b[1] - a[1]))
                    if z is not None and (best is None or z < best):
                        best = z
        xs, ys = [p[0] for p in tri], [p[1] for p in tri]
        s = self.step
        for i in range(math.ceil((min(xs) - self.x0) / s), math.floor((max(xs) - self.x0) / s) + 1):
            for j in range(math.ceil((min(ys) - self.y0) / s), math.floor((max(ys) - self.y0) / s) + 1):
                x, y = self.x0 + i * s, self.y0 + j * s
                if _pt_in_tri(x, y, tri):
                    z = self.node(i, j)
                    if z is not None and (best is None or z < best):
                        best = z
        return best


def _pt_in_tri(x, y, t):
    (ax, ay), (bx, by), (cx, cy) = t
    d1 = (x - bx) * (ay - by) - (ax - bx) * (y - by)
    d2 = (x - cx) * (by - cy) - (bx - cx) * (y - cy)
    d3 = (x - ax) * (cy - ay) - (cx - ax) * (y - ay)
    neg, pos = (d1 < 0) or (d2 < 0) or (d3 < 0), (d1 > 0) or (d2 > 0) or (d3 > 0)
    return not (neg and pos)


# ---------------------------------------------------------------- data
def load_boundary():
    gj = json.loads((WEB / "layers/data/weimar_boundary.geojson").read_text(encoding="utf-8"))
    geom = shape(gj["features"][0]["geometry"] if "features" in gj else gj)
    utm = transform(Transformer.from_crs(4326, 25832, always_xy=True).transform, geom)
    return shapely.make_valid(utm)


def load_lod2():
    meta = json.loads((WEB / "layers/data/weimar_detailed_buildings.json").read_text(encoding="utf-8"))
    buf = (WEB / "layers/data/weimar_detailed_buildings.bin").read_bytes()
    S = meta["sections"]
    view = lambda name, dt: np.frombuffer(buf, dtype=dt, count=S[name]["count"], offset=S[name]["offset"])
    pos = view("pos", "<f4").reshape(-1, 3).astype(np.float64)
    mx, my = pos[:, 0] + meta["anchor"]["mx"], pos[:, 1] + meta["anchor"]["my"]
    e, n = Transformer.from_crs(3857, 25832, always_xy=True).transform(mx, my)
    return {
        "meta": meta, "xy": np.column_stack([e, n]), "z": pos[:, 2],
        "idx": view("idx", "<u2"), "tab": view("tab", "<u4").reshape(-1, 8),
        "height": view("height", "<f4"), "basez": view("basez", "<f4"),
    }


# ---------------------------------------------------------------- terrain mesh clipped to the boundary
def terrain_mesh(g, city, ox, oy):
    s = g.step
    I, J = np.meshgrid(np.arange(g.cols), np.arange(g.rows))           # node arrays [j, i]
    NX, NY = g.x0 + I * s, g.y0 + J * s
    node_in = shapely.contains_xy(city, NX, NY)
    valid = ~np.isnan(g.z)
    cell_valid = valid[:-1, :-1] & valid[:-1, 1:] & valid[1:, :-1] & valid[1:, 1:]          # [j, i] cells
    corners_in = np.stack([node_in[:-1, :-1], node_in[:-1, 1:], node_in[1:, :-1], node_in[1:, 1:]])
    all_in, any_in = corners_in.all(0), corners_in.any(0)

    # cells touched by the boundary line: densified line + mixed-corner cells, confirmed with an exact box test
    line = shapely.segmentize(city.boundary, s / 4)
    pts = shapely.get_coordinates(line)
    touch = np.zeros_like(cell_valid)
    ci = np.floor((pts[:, 0] - g.x0) / s).astype(int)
    cj = np.floor((pts[:, 1] - g.y0) / s).astype(int)
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            ii, jj = ci + di, cj + dj
            ok = (ii >= 0) & (jj >= 0) & (ii < g.cols - 1) & (jj < g.rows - 1)
            touch[jj[ok], ii[ok]] = True
    touch |= any_in & ~all_in
    cj_c, ci_c = np.nonzero(touch & cell_valid)
    boxes = shapely.box(g.x0 + ci_c * s, g.y0 + cj_c * s, g.x0 + (ci_c + 1) * s, g.y0 + (cj_c + 1) * s)
    shapely.prepare(city)
    hit = shapely.intersects(boxes, city.boundary)
    edge = np.zeros_like(cell_valid)
    edge[cj_c[hit], ci_c[hit]] = True

    interior = all_in & ~edge & cell_valid
    mesh = r3.Mesh()
    verts, faces = mesh.Vertices, mesh.Faces
    verts.UseDoublePrecisionVertices = True
    index = {}

    def vid(x, y, z):
        key = (round(x, 4), round(y, 4))
        k = index.get(key)
        if k is None:
            k = len(index)
            index[key] = k
            verts.Add(x - ox, y - oy, z)
        return k

    def node_vid(i, j):
        return vid(g.x0 + i * s, g.y0 + j * s, float(g.z[j, i]))

    ntri = 0
    for j, i in zip(*np.nonzero(interior)):
        sw, se, ne, nw = node_vid(i, j), node_vid(i + 1, j), node_vid(i + 1, j + 1), node_vid(i, j + 1)
        faces.AddFace(sw, se, ne)
        faces.AddFace(sw, ne, nw)
        ntri += 2
    n_interior = int(interior.sum())

    # cells on the boundary line: each of the two triangles is intersected with the city and re-triangulated (constrained)
    n_edge_tri = 0
    for j, i in zip(*np.nonzero(edge & cell_valid)):
        P = [(g.x0 + (i + a) * s, g.y0 + (j + b) * s, float(g.z[j + b, i + a])) for a, b in ((0, 0), (1, 0), (1, 1), (0, 1))]
        for tri in ((P[0], P[1], P[2]), (P[0], P[2], P[3])):
            poly = Polygon([(p[0], p[1]) for p in tri])
            part = shapely.intersection(poly, city)
            if part.is_empty or part.area < 1e-6:
                continue
            (x1, y1, z1), (x2, y2, z2), (x3, y3, z3) = tri
            # plane of the source triangle: z = z1 + A*(x-x1) + B*(y-y1)
            det = (x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)
            A = ((z2 - z1) * (y3 - y1) - (z3 - z1) * (y2 - y1)) / det
            B = ((x2 - x1) * (z3 - z1) - (x3 - x1) * (z2 - z1)) / det
            zf = lambda x, y: z1 + A * (x - x1) + B * (y - y1)
            polys = [q for q in getattr(part, "geoms", [part]) if q.geom_type == "Polygon"]
            for q in polys:
                if poly.difference(q).area < 1e-6:          # whole triangle inside
                    tris = [tri]
                else:
                    tris = [[(x, y, zf(x, y)) for x, y in t.exterior.coords[:3]]
                            for t in shapely.constrained_delaunay_triangles(q).geoms if t.area > 1e-8]
                for t in tris:
                    a, b, c = (vid(x, y, zz) for x, y, zz in t)    # grid corners reuse the node vertex -> no seam
                    if a == b or b == c or a == c:
                        continue
                    faces.AddFace(a, b, c)
                    n_edge_tri += 1
    ntri += n_edge_tri
    mesh.Normals.ComputeNormals()
    mesh.Compact()

    # the city area without terrain (DGM gap) = city minus the cells with heights. The east of the city lies past the end
    # of the grid (E ~667000), so the mask is built on a raster padded to the whole city bbox (padding = no terrain).
    bx0, by0, bx1, by1 = city.bounds
    pi0, pj0 = math.floor((bx0 - g.x0) / s) - 1, math.floor((by0 - g.y0) / s) - 1
    pi1, pj1 = math.ceil((bx1 - g.x0) / s) + 1, math.ceil((by1 - g.y0) / s) + 1
    covered = np.zeros((pj1 - pj0, pi1 - pi0), dtype=bool)
    sj0, si0 = max(0, pj0), max(0, pi0)
    sj1, si1 = min(g.rows - 1, pj1), min(g.cols - 1, pi1)
    covered[sj0 - pj0:sj1 - pj0, si0 - pi0:si1 - pi0] = cell_valid[sj0:sj1, si0:si1]
    gap = ~covered
    tr = Affine(s, 0, g.x0 + pi0 * s, 0, s, g.y0 + pj0 * s)      # rows from the south
    gap_polys = [shape(geom) for geom, val in rasterio.features.shapes(gap.astype(np.uint8), mask=gap, transform=tr) if val == 1]
    gap_geom = shapely.intersection(shapely.union_all(gap_polys), city) if gap_polys else None
    if gap_geom is not None:      # drop slivers along the boundary line (cells half outside the city)
        gap_geom = shapely.union_all([p for p in getattr(gap_geom, "geoms", [gap_geom]) if p.geom_type == "Polygon" and p.area > 1000])
    return mesh, ntri, n_interior, n_edge_tri, gap_geom


# ---------------------------------------------------------------- buildings
def floor_triangles(d, b):
    vs, vc, is_, ic = (int(v) for v in d["tab"][b, :4])
    loc = d["idx"][is_:is_ + ic].astype(np.int64).reshape(-1, 3)
    zz = d["z"][vs + loc]
    fl = loc[(zz <= LOD2_FLOOR_Z).all(1)]
    return vs, vc, loc, fl


def centroid_of(xy, fl):
    if len(fl) == 0:
        return xy.mean(0)
    a, b, c = xy[fl[:, 0]], xy[fl[:, 1]], xy[fl[:, 2]]
    area = np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])) / 2
    cen = (a + b + c) / 3
    return (cen * area[:, None]).sum(0) / area.sum() if area.sum() > 0 else xy.mean(0)


def main():
    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    city = load_boundary()
    g = Grid(STEP)
    d = load_lod2()
    c = city.centroid
    ox, oy = round(c.x / 1000) * 1000, round(c.y / 1000) * 1000
    print(f"city {city.area / 1e6:.2f} km2, local origin {ox} / {oy}, grid {STEP} m")

    # buildings: whole, when the floor centroid is inside the city
    nb = d["meta"]["buildings"]
    chosen = []
    for b in range(nb):
        vs, vc, loc, fl = floor_triangles(d, b)
        xy = d["xy"][vs:vs + vc]
        cx, cy = centroid_of(xy, fl)
        if shapely.contains_xy(city, cx, cy):
            chosen.append(b)
    print(f"buildings: {len(chosen)} of {nb} inside the city ({time.time() - t0:.0f} s)")

    doc = r3.File3dm()
    doc.Settings.ModelUnitSystem = r3.UnitSystem.Meters
    # rhino3dm for Python cannot write document User Text: the origin goes onto the Terrain and City boundary objects
    origin_text = {"crs": "EPSG:25832", "originEasting": str(ox), "originNorthing": str(oy), "zUnit": "metres above sea level"}

    def layer(name, rgb):
        L = r3.Layer()
        L.Name = name
        L.Color = (rgb[0], rgb[1], rgb[2], 255)
        return doc.Layers.Add(L)

    layB = layer("Detailed Buildings", (40, 40, 40))
    layOff = layer("Detailed Buildings - no terrain (z = 0)", (227, 38, 42))
    layT = layer("Terrain", (150, 130, 100))
    layC = layer("City boundary", (0, 90, 200))
    layG = layer("Terrain gap (no DGM)", (227, 38, 42))

    n_on = n_off = n_tri_b = 0
    off_ids = []
    for n, b in enumerate(chosen):
        vs, vc, loc, fl = floor_triangles(d, b)
        xy = d["xy"][vs:vs + vc]
        base = None
        for t in fl:
            z = g.min_under_triangle([tuple(xy[t[0]]), tuple(xy[t[1]]), tuple(xy[t[2]])])
            if z is not None and (base is None or z < base):
                base = z
        bid = d["meta"]["ids"][b]
        mesh = r3.Mesh()
        V = mesh.Vertices
        V.UseDoublePrecisionVertices = True
        zs = d["z"][vs:vs + vc] + (base if base is not None else 0.0)
        for (x, y), z in zip(xy, zs):
            V.Add(float(x - ox), float(y - oy), float(z))
        for t in loc:
            mesh.Faces.AddFace(int(t[0]), int(t[1]), int(t[2]))
        mesh.Normals.ComputeNormals()
        mesh.Compact()
        a = r3.ObjectAttributes()
        a.LayerIndex = layB if base is not None else layOff
        a.Name = bid
        a.SetUserString("buildingId", bid)
        a.SetUserString("height", f"{float(d['height'][b]):.2f}")
        a.SetUserString("baseZ_ellipsoidal", f"{float(d['basez'][b]):.2f}")
        if base is not None:
            a.SetUserString("baseZ", f"{base:.2f}")
            n_on += 1
        else:
            n_off += 1
            off_ids.append(bid)
        doc.Objects.AddMesh(mesh, a)
        n_tri_b += len(loc)
        if n % 5000 == 0:
            print(f"  buildings {n} / {len(chosen)} ({time.time() - t0:.0f} s)")
    print(f"buildings placed {n_on}, without terrain {n_off}")

    mesh, ntri, n_int, n_edge, gap = terrain_mesh(g, city, ox, oy)
    a = r3.ObjectAttributes()
    a.LayerIndex = layT
    a.Name = f"Terrain {STEP} m"
    a.SetUserString("stepM", str(STEP))
    for k, v in origin_text.items():
        a.SetUserString(k, v)
    doc.Objects.AddMesh(mesh, a)
    print(f"terrain: {ntri:,} triangles ({n_int:,} whole cells, {n_edge:,} triangles on the boundary line) ({time.time() - t0:.0f} s)")

    def add_rings(geom, lay, name):
        cnt = 0
        for p in getattr(geom, "geoms", [geom]):
            if p.geom_type != "Polygon":
                continue
            for ring in [p.exterior, *p.interiors]:
                pl = r3.Polyline([r3.Point3d(x - ox, y - oy, 0) for x, y in ring.coords])
                at = r3.ObjectAttributes()
                at.LayerIndex = lay
                at.Name = name
                for k, v in origin_text.items():
                    at.SetUserString(k, v)
                doc.Objects.AddCurve(pl.ToPolylineCurve(), at)
                cnt += 1
        return cnt

    add_rings(city, layC, "Weimar city boundary")
    gap_km2 = 0.0
    if gap is not None and not gap.is_empty:
        gap = gap.buffer(0)
        gap_km2 = gap.area / 1e6
        add_rings(gap, layG, "No terrain data (DGM tiles missing)")

    path = OUT / "weimar_lod2_terrain_city.3dm"
    count = len(doc.Objects)
    if not doc.Write(str(path), 8):
        raise SystemExit("rhino3dm could not write the file")
    back = r3.File3dm.Read(str(path))
    if back is None or len(back.Objects) != count:
        raise SystemExit(f"read-back failed: {None if back is None else len(back.Objects)} of {count} objects")
    size = path.stat().st_size
    print(f"written {path} — {size / 1048576:.1f} MB, {count} objects, read back OK ({time.time() - t0:.0f} s)")

    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (OUT / "manifest.json").write_text(json.dumps({
        "generated": generated, "script": "tools/export_lod2_terrain_city.py", "file": path.name, "bytes": size,
        "format": f"3dm (rhino3dm {r3.__version__}, Rhino 8)", "crs": "EPSG:25832", "units": "Meters",
        "origin": {"originEasting": ox, "originNorthing": oy,
                   "note": "coordinates in the file = EPSG:25832 minus (E, N); z = metres above sea level"},
        "boundary": {"source": "web/layers/data/weimar_boundary.geojson", "areaKm2": round(city.area / 1e6, 3)},
        "selectionRule": "a building is exported whole when the centroid of its floor lies inside the city boundary",
        "terrain": {"stepM": STEP, "source": f"web/terrain/export/weimar_dgm_{STEP}m.bin (block mean of DGM1)",
                    "triangles": ntri, "clip": "exactly along the city boundary (cells on the line cut and re-triangulated, same plane)",
                    "rule": "floor of a building = lowest point of the terrain mesh under it (User Text baseZ)",
                    "coverage": f"the DGM ends at E ~667000 (13 tiles of the east of the city not downloaded): {gap_km2:.2f} km2 "
                                "of the city without terrain, outlined on layer 'Terrain gap (no DGM)'"},
        "layers": {
            "Detailed Buildings": {"objects": n_on, "geometry": "triangle mesh (WEGA LoD2 with roofs), on terrain"},
            "Detailed Buildings - no terrain (z = 0)": {"objects": n_off, "geometry": "triangle mesh, floor at z = 0"},
            "Terrain": {"objects": 1, "triangles": ntri},
            "City boundary": {"geometry": "closed polyline, z = 0"},
            "Terrain gap (no DGM)": {"areaKm2": round(gap_km2, 3), "geometry": "closed polylines, z = 0"},
        },
        "buildingTriangles": n_tri_b, "offTerrainIds": off_ids,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    (OUT / "ATTRIBUTION.txt").write_text("\n".join([
        "Data Twin City Weimar — Detailled Buildings (LOD2) + terrain, whole city of Weimar", f"Generated: {generated}",
        f"CRS: EPSG:25832, units metres; local origin applied: add E {ox}, N {oy}. z = metres above sea level.",
        "",
        "Detailed Buildings: © GDI-Th, WEGA 3D-Gebäudemodelle LoD2, Datenlizenz Deutschland – Namensnennung 2.0",
        f"Terrain, {STEP} m grid: {g.attribution}",
        "City boundary: © GDI-Th, Datenlizenz Deutschland – Namensnennung 2.0",
    ]) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
