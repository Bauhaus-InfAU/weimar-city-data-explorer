"""Teacher's final Space Syntax proposal (Rhino) -> the single "Space Syntax" layers of the platform.

Input : data/raw/teacher_ss_model/Final routes/UDE_SpaceSyntax_update_3.3dm  (layers "Streets" / "Pedestrian only" /
        "Park Paths"). Third version of his model, same local origin as the previous one (updated_2.3dm, the edits are
        tagged against it). The Rhino LAYER decides the network - many objects were moved between layers and still carry
        the old `network` user string. Park Paths belong to the pedestrian network (one graph for the topology repair)
        but are written to their own file, so the platform shows them as a sub-layer of "Pedestrian network".
Rule  : his drawing is the truth - nothing is deleted, simplified or redrawn. Only junction topology is repaired:
        1. ends (and polyline vertices) closer than SNAP_TOL collapse into one exact point (a polyline's inner vertex,
           else the point most lines already share, else the car point - so the shortest move wins);
        2. a free end within SNAP_TOL of another line lands exactly on it: same network -> that line is split there
           (a real junction of that graph); other network -> only a vertex is inserted, the object is not split;
           an end that is already a junction but sits on a third line (<= ON_LINE_TOL) gives that line a vertex too;
        3. crossings in the middle of two segments without a shared vertex get one (same network -> both split; other
           network -> vertex only). All 4 found were at grade (tracks, a path, Theaterplatz / Schillerstrasse - checked
           against OSM); a real bridge would go into NO_NODE. Free ends 0.5-5 m from a line are only reported.
Writes: web/layers/data/weimar_space_syntax_{car,pedestrian,park}.geojson, web/layers/data/ss_teacher_review.geojson.
        Props: ssId (split pieces get -1, -2 ...; new lines t<n>), network, pathType (street / pedestrian / park), length,
        teacherEdit (same / edited / moved / new vs updated_2).
Check : the same counts are recomputed on the written files and the script fails if an end gap / unnoded T remains.
"""
import collections, json, math
from pathlib import Path
import numpy as np
import rhino3dm
from pyproj import Transformer
from scipy.spatial import cKDTree
from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data/raw/teacher_ss_model/Final routes/UDE_SpaceSyntax_update_3.3dm"
PREV = ROOT / "data/raw/teacher_ss_model/weimar_space_syntax_updated_2.3dm"   # his previous version, for teacherEdit
DATA = ROOT / "web/layers/data"
OUT = {k: DATA / f"weimar_space_syntax_{k}.geojson" for k in ("car", "pedestrian", "park")}   # by pathType file key
REVIEW = DATA / "ss_teacher_review.geojson"
ORIGIN = (662000.0, 5650000.0)
# Rhino layer -> (network, file key); network = graph the junctions are repaired in
LAYER_NET = {"Streets": ("car", "car"), "Pedestrian only": ("pedestrian", "pedestrian"), "Park Paths": ("pedestrian", "park"),
             "SS Car (city 2)": ("car", "car"), "SS Pedestrian (city 2)": ("pedestrian", "pedestrian")}
PATH_TYPE = {"car": "street", "pedestrian": "pedestrian", "park": "park"}
SNAP_TOL = 0.5          # m - largest end gap in the file is 0.47 m, the median 1.3 cm
REPORT_TOL = 5.0        # m - free ends this close to a line, but not snapped, are reported
VERTEX_EPS = 1e-6       # m - "is exactly this point"
ON_LINE_TOL = 0.02      # m - a junction this close to a passing line gets a vertex in it
NO_NODE = set()         # {frozenset((ssId, ssId))} - real bridges / tunnels that must stay unlinked (none so far)
TO = Transformer.from_crs(4326, 25832, always_xy=True).transform
FR = Transformer.from_crs(25832, 4326, always_xy=True).transform


def load_rhino(src=SRC):
    m = rhino3dm.File3dm.Read(str(src))
    names = {i: l.Name for i, l in enumerate(m.Layers)}
    out = []
    for o in m.Objects:
        g = o.Geometry
        if isinstance(g, rhino3dm.LineCurve):
            pts = [(g.Line.From.X, g.Line.From.Y), (g.Line.To.X, g.Line.To.Y)]
        elif isinstance(g, rhino3dm.NurbsCurve):
            assert g.Degree == 1, "only degree-1 NURBS (= polylines) expected"
            pts = [(g.Points[i].X, g.Points[i].Y) for i in range(len(g.Points))]
        else:
            pl = g.ToPolyline(); pts = [(pl[i].X, pl[i].Y) for i in range(pl.Count)]
        pts = [(x + ORIGIN[0], y + ORIGIN[1]) for x, y in pts]
        u = dict(o.Attributes.GetUserStrings())
        net, key = LAYER_NET[names[o.Attributes.LayerIndex]]
        out.append({"net": net, "key": key, "pts": pts, "ssId": u.get("ssId")})
    return out


def tag_edits(lines):
    """same / edited / moved / new against his previous version (updated_2); moved = other file (street/pedestrian/park)."""
    ref = {l["ssId"]: (l["key"], l["pts"]) for l in load_rhino(PREV) if l["ssId"]}
    seen, n_new = collections.Counter(), 0
    for l in lines:
        r = ref.get(l["ssId"])
        if r is None:
            l["edit"] = "new"
        elif r[0] != l["key"]:
            l["edit"] = "moved"
        elif len(r[1]) == len(l["pts"]) and np.abs(np.array(r[1]) - l["pts"]).max() < 0.01:
            l["edit"] = "same"
        else:
            l["edit"] = "edited"
        if not l["ssId"] or seen[l["ssId"]]:
            n_new += 1; l["ssId"] = f"t{n_new}"
        seen[l["ssId"]] += 1


def dedupe(pts):
    out = [pts[0]]
    for p in pts[1:]:
        if math.dist(p, out[-1]) > VERTEX_EPS: out.append(p)
    return out


def snap_clusters(lines, rep):
    """Step 1: ends + inner vertices within SNAP_TOL -> one exact point."""
    items = []  # (line index, vertex index, is_end)
    for i, l in enumerate(lines):
        n = len(l["pts"])
        for k in range(n): items.append((i, k, k in (0, n - 1)))
    xy = np.array([lines[i]["pts"][k] for i, k, _ in items])
    parent = list(range(len(items)))
    def find(a):
        while parent[a] != a: parent[a] = parent[parent[a]]; a = parent[a]
        return a
    for a, b in cKDTree(xy).query_pairs(SNAP_TOL):
        ia, ib = items[a], items[b]
        if not (ia[2] or ib[2]): continue                       # two inner vertices: leave alone
        if ia[0] == ib[0]: continue                             # never fold a line onto itself
        parent[find(a)] = find(b)
    groups = collections.defaultdict(list)
    for a in range(len(items)): groups[find(a)].append(a)
    moved = 0
    for g in groups.values():
        if len(g) < 2: continue
        P = xy[g]
        if max(math.dist(p, q) for p in P for q in P) > 2 * SNAP_TOL:
            rep.append(("cluster_too_wide", tuple(P.mean(0)), {"members": len(g)})); continue
        inner = [a for a in g if not items[a][2]]
        if len(inner) > 1: continue
        if inner:
            target = tuple(xy[inner[0]])
        else:
            cnt = collections.Counter((round(x, 6), round(y, 6)) for x, y in P)
            best = max(cnt.values())
            cands = [a for a in g if cnt[(round(xy[a][0], 6), round(xy[a][1], 6))] == best]
            cands.sort(key=lambda a: lines[items[a][0]]["net"] != "car")
            target = tuple(xy[cands[0]])
        for a in g:
            i, k, _ = items[a]
            d = math.dist(lines[i]["pts"][k], target)
            if d > VERTEX_EPS:
                lines[i]["pts"][k] = target; moved += 1
                if d > 0.05: rep.append(("snapped_end", target, {"moved_m": round(d, 3), "ssId": lines[i]["ssId"]}))
    return moved


def node_degree(lines):
    deg = collections.Counter()
    for l in lines:
        for p in l["pts"]: deg[p] += 1 if p in (l["pts"][0], l["pts"][-1]) else 2
    return deg


def snap_t_junctions(lines, rep):
    """Step 2: free ends on / near another line -> exact vertex there (split same network, insert vertex otherwise)."""
    geoms = [LineString(l["pts"]) for l in lines]
    tree = STRtree(geoms)
    deg = node_degree(lines)
    inserts = collections.defaultdict(list)   # target line -> [(distance along, point)]
    snapped = far = 0
    for i, l in enumerate(lines):
        for k in (0, -1):
            p = l["pts"][k]
            joined = deg[p] > 1        # already a junction: only a line passing through it (no vertex) is fixed
            P = Point(p)
            best = None
            for j in tree.query(P.buffer(REPORT_TOL)):
                if j == i or (joined and p in lines[j]["pts"]): continue
                d = geoms[j].distance(P)
                if best is None or d < best[0]: best = (d, j)
            if best is None: continue
            d, j = best
            if joined:
                if d > ON_LINE_TOL: continue
                inserts[j].append((geoms[j].project(P), p)); snapped += 1; continue
            if d > SNAP_TOL:
                far += 1; rep.append(("free_end_near_line", p, {"gap_m": round(d, 2), "ssId": l["ssId"], "net": l["net"]})); continue
            s = geoms[j].project(P); q = geoms[j].interpolate(s); q = (q.x, q.y)
            vs = lines[j]["pts"]
            hit = min(vs, key=lambda v: math.dist(v, q))
            if math.dist(hit, q) <= 0.02: q = hit
            else: inserts[j].append((s, q))
            l["pts"][k] = q; snapped += 1
            if d > 0.05: rep.append(("snapped_end", q, {"moved_m": round(d, 3), "ssId": l["ssId"]}))
            deg[q] += 1
    apply_inserts(lines, inserts)
    return snapped, far, len(inserts)


def apply_inserts(lines, inserts):
    """Put the new vertices into their lines, then cut a line where another line of the SAME network has that vertex."""
    new_pts = set()
    for j, ins in inserts.items():
        base = lines[j]
        cum = [0.0]
        for a, b in zip(base["pts"], base["pts"][1:]): cum.append(cum[-1] + math.dist(a, b))
        pts = list(base["pts"])
        for s, q in sorted(ins, reverse=True):
            seg = next((x for x in range(len(cum) - 1) if cum[x] <= s <= cum[x + 1]), len(cum) - 2)
            pts.insert(seg + 1, q)
            new_pts.add(q)
        base["pts"] = dedupe(pts)
    owners = collections.defaultdict(set)
    for n, l in enumerate(lines):
        for q in l["pts"]:
            if q in new_pts: owners[q].add(n)
    pieces = []
    for n, base in enumerate(lines):
        cut = [x for x, q in enumerate(base["pts"]) if 0 < x < len(base["pts"]) - 1 and q in new_pts
               and any(o != n and lines[o]["net"] == base["net"] for o in owners[q])]
        if cut:
            bounds = [0] + cut + [len(base["pts"]) - 1]
            for k, (a, b) in enumerate(zip(bounds, bounds[1:]), 1):
                pieces.append({**base, "pts": base["pts"][a:b + 1], "ssId": f"{base['ssId']}-{k}"})
            base["drop"] = True
    lines[:] = [l for l in lines if not l.get("drop")] + pieces


def node_crossings(lines, rep):
    """Step 3: at-grade crossings without a shared vertex get one in both lines (split within one network)."""
    geoms = [LineString(l["pts"]) for l in lines]
    tree = STRtree(geoms); inserts = collections.defaultdict(list); places = {}
    for i, g in enumerate(geoms):
        for j in tree.query(g):
            if j <= i or frozenset((lines[i]["ssId"], lines[j]["ssId"])) in NO_NODE: continue
            it = g.intersection(geoms[j])
            for q in ([it] if it.geom_type == "Point" else [x for x in getattr(it, "geoms", []) if x.geom_type == "Point"]):
                q = (q.x, q.y)
                for a in (i, j):
                    if min(math.dist(v, q) for v in lines[a]["pts"]) > 1e-3:
                        inserts[a].append((geoms[a].project(Point(q)), q))
                if any(a in inserts for a in (i, j)):
                    ids = places.setdefault((round(q[0], 2), round(q[1], 2)), (q, set()))[1]
                    ids |= {lines[i]["ssId"], lines[j]["ssId"]}
    for q, ids in places.values():
        rep.append(("crossing_noded", q, {"ssIds": " / ".join(sorted(ids))}))
    apply_inserts(lines, inserts)
    return len(places)


def crossings_without_node(lines):
    geoms = [LineString(l["pts"]) for l in lines]
    tree = STRtree(geoms); out = []
    for i, g in enumerate(geoms):
        for j in tree.query(g):
            if j <= i: continue
            it = g.intersection(geoms[j])
            if it.is_empty: continue
            pts = [it] if it.geom_type == "Point" else [x for x in getattr(it, "geoms", []) if x.geom_type == "Point"]
            for q in pts:
                a = min(math.dist(v, (q.x, q.y)) for v in lines[i]["pts"])
                b = min(math.dist(v, (q.x, q.y)) for v in lines[j]["pts"])
                if a > 1e-3 or b > 1e-3:
                    out.append(((q.x, q.y), {"nets": f"{lines[i]['net']} x {lines[j]['net']}",
                                             "ssIds": f"{lines[i]['ssId']} / {lines[j]['ssId']}",
                                             "at_end": min(a, b) < 1e-3}))
    return out


def gap_stats(lines):
    """End pairs closer than SNAP_TOL but not identical, and free ends lying on a line without its vertex."""
    ep = np.array([p for l in lines for p in (l["pts"][0], l["pts"][-1])])
    gaps = sum(1 for a, b in cKDTree(ep).query_pairs(SNAP_TOL) if math.dist(ep[a], ep[b]) > VERTEX_EPS)
    geoms = [LineString(l["pts"]) for l in lines]; tree = STRtree(geoms); deg = node_degree(lines)
    t_open = 0
    for i, l in enumerate(lines):
        for p in (l["pts"][0], l["pts"][-1]):
            tol = ON_LINE_TOL if deg[p] > 1 else SNAP_TOL
            if any(j != i and p not in lines[j]["pts"] and geoms[j].distance(Point(p)) <= tol
                   for j in tree.query(Point(p).buffer(tol))): t_open += 1
    return gaps, t_open


def write(lines):
    for key, path in OUT.items():
        feats = [{"type": "Feature",
                  "properties": {"ssId": l["ssId"], "network": l["net"], "pathType": PATH_TYPE[key],
                                 "length": round(LineString(l["pts"]).length, 1), "teacherEdit": l["edit"]},
                  "geometry": {"type": "LineString", "coordinates": [[round(c, 8) for c in FR(*p)] for p in l["pts"]]}}
                 for l in lines if l["key"] == key]
        json.dump({"type": "FeatureCollection", "features": feats}, open(path, "w", encoding="utf8"), separators=(",", ":"))
        print(path.name, len(feats))


def reread():
    lines = []
    for key, path in OUT.items():
        for f in json.load(open(path, encoding="utf8"))["features"]:
            lines.append({"net": f["properties"]["network"], "key": key, "ssId": f["properties"]["ssId"], "pts": [TO(*c) for c in f["geometry"]["coordinates"]]})
    return lines


def main():
    lines = load_rhino()
    tag_edits(lines)
    print("objects", len(lines), collections.Counter(l["key"] for l in lines), collections.Counter(l["edit"] for l in lines))
    print("before: end gaps < %.1f m %d, free ends on/near a line without vertex %d" % ((SNAP_TOL,) + gap_stats(lines)))
    rep = []
    moved = snap_clusters(lines, rep)
    for l in lines: l["pts"] = dedupe(l["pts"])
    short = [l for l in lines if len(l["pts"]) < 2]
    for l in short: rep.append(("collapsed_line_removed", l["pts"][0], {"ssId": l["ssId"]}))
    lines = [l for l in lines if len(l["pts"]) >= 2]
    snapped, far, targets = snap_t_junctions(lines, rep)
    crossed = node_crossings(lines, rep)
    print(f"step 1: {moved} ends moved onto a shared point, {len(short)} sub-tolerance lines collapsed")
    print(f"step 2: {snapped} free ends put on a line ({targets} lines got a vertex), {far} free ends 0.5-{REPORT_TOL:g} m from a line -> review")
    print(f"step 3: {crossed} crossing places without a shared vertex noded")
    write(lines)
    after = reread()
    gaps, t_open = gap_stats(after)
    X = crossings_without_node(after)
    print(f"after (re-read from GeoJSON): end gaps {gaps}, open T-ends {t_open}, crossings without shared vertex {len(X)} "
          f"{dict(collections.Counter(x[1]['nets'] + (' (at end)' if x[1]['at_end'] else '') for x in X))}")
    for p, props in X: rep.append(("crossing_without_node", p, props))
    feats = [{"type": "Feature", "properties": {"issue": k, **props},
              "geometry": {"type": "Point", "coordinates": [round(c, 7) for c in FR(*p)]}} for k, p, props in rep]
    json.dump({"type": "FeatureCollection", "features": feats}, open(REVIEW, "w", encoding="utf8"), separators=(",", ":"))
    print(REVIEW.name, dict(collections.Counter(f["properties"]["issue"] for f in feats)))
    assert gaps == 0 and t_open == 0 and not X, "junctions still open"


if __name__ == "__main__":
    main()
