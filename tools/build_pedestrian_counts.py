"""Pedestrian counting 2016 / 2025 / 2026 -> data for the "Pedestrian counting" layer of the Space Syntax window + export points by year.

Inputs
  data/raw/teacher_ss_model/Calculations/Pedestrian counting (3).csv   the teacher's 2016 table (original, unedited)
  data/processed/counting/weimar_counting_register.geojson             all gates under their common names (2016 A1..U6 at their
        2016 position + gates first counted in 2025, V1.. and 2026, Z2..) and the counts per hour c25_ped_h / c25_veh_h, c26_ped_h / c26_veh_h
        (tools/build_counting_register.py)
  web/layers/data/weimar_space_syntax_{car,pedestrian,park}.geojson    the network the heat is drawn on

Gap filling (2016). A count = day x time x measure, 15 minutes (counting sheet: "Stop the counting after 15 minutes"),
both directions, whole street width. All c16_* outputs are PER HOUR: the count x COUNT_TO_HOUR, after gap filling.
  1. empty cell -> same time + measure from the OTHER working day (WorkingDay <-> WorkingDay2). Never from the
     weekend (2-3x fewer people) and the weekend itself has no gaps.
  2. "Pedestrian All" = 0 while "Pedestrian Individual" is empty (P3, P4, P6 WorkingDay2 morning) = not counted,
     treated as empty, so rule 1 applies.
  3. still empty "Pedestrian Individual" -> = "Pedestrian All" of the same slot (groups are rare).
  Every filled value is listed in the gate's `filled` property ("<key>:<source>").
  Left empty (no source on either working day): P3, P4 working-day morning pedestrians -> shown as "no count".
  Average of the working days (day "WDA") is computed after filling. The table's own Min/Max/Average columns
  are not used (they skip the gaps).

Outputs
  web/layers/data/weimar_pedestrian_counts.geojson   one Point per gate, flat numeric keys
        c16_<day>_<time>_<measure>  per hour; day WE|WD1|WD2|WDA, time AM|MD|PM, measure all|ind|cyc
        c25_all / c25_veh           2025 peak hour, pedestrians / vehicles PER HOUR (absent = not counted / no 2025 gate)
        c26_all / c26_veh           2026, pedestrians / vehicles per hour
        years                       "2016" / "2016, 2025" / "2025" / "2016, 2025, 2026" / ...
  web/layers/data/weimar_pedestrian_counts_heat.geojson   short pieces (<= PIECE_M) of the car + pedestrian network
        near the gates; property `g` = "gateIndex:metres,..." = network distance to every gate within HEAT_RADIUS.
        The browser turns that into colour (distance-weighted mix of the gate values) and fade (nearest gate).
  web/layers/data/weimar_counting_points_<year>.geojson   the points of one year for the Rhino layer "Base counting points".
        name = object name in Rhino: the point number of that year (2016: 1..120 in table order); position = the gate's.
        Other keys go to the object's User Text. 2016 = WorkingDay2 · Afternoon · Pedestrian All, after gap filling ("2016 Source").
"""
import csv, heapq, json, math
from pathlib import Path
from pyproj import Transformer

ROOT = Path(__file__).resolve().parents[1]
CALC = ROOT / "data/raw/teacher_ss_model/Calculations"
SRC_2016 = CALC / "Pedestrian counting (3).csv"
GATES = ROOT / "data/processed/counting/weimar_counting_register.geojson"
NETS = [ROOT / f"web/layers/data/weimar_space_syntax_{k}.geojson" for k in ("car", "pedestrian", "park")]
OUT = ROOT / "web/layers/data/weimar_pedestrian_counts.geojson"
OUT_HEAT = ROOT / "web/layers/data/weimar_pedestrian_counts_heat.geojson"
OUT_POINTS = ROOT / "web/layers/data/weimar_counting_points_{}.geojson"

COUNT_TO_HOUR = 4     # 2016 counts last 15 minutes
HEAT_RADIUS = 150.0   # m along the network: how far a gate's colour reaches
PIECE_M = 10.0        # m, max length of one heat piece (smoothness of the gradient)
SNAP_MAX = 40.0       # m, a gate further than this from the network gets no heat (reported)

DAYS = [("WE", "Weekend"), ("WD1", "WorkingDay"), ("WD2", "WorkingDay2")]
TIMES = [("AM", "Morning"), ("MD", "Lunch"), ("PM", "Afternoon")]
MEASURES = [("all", "Pedestrian All"), ("ind", "Pedestrian Individual"), ("cyc", "Cyclist")]
OTHER_WD = {"WD1": "WD2", "WD2": "WD1"}

TO_UTM = Transformer.from_crs(4326, 25832, always_xy=True).transform
TO_WGS = Transformer.from_crs(25832, 4326, always_xy=True).transform


def num(v):
    v = (v or "").strip()
    return None if v == "" else float(v)


def clean(v):
    return int(v) if float(v).is_integer() else round(v, 2)


def read_2016():
    out = {}
    for r in csv.DictReader(open(SRC_2016, encoding="utf8")):
        g = r["Counting Gate"].strip()
        out[g] = {f"{d}_{t}_{m}": num(r[f"{dn}_{tn}_{mn}"]) for d, dn in DAYS for t, tn in TIMES for m, mn in MEASURES}
    return out


def fill(c):
    """Rules 1-3 above; returns {key: value}, [ "key:source", ... ]."""
    filled = []
    for d in ("WD1", "WD2"):
        for t, _ in TIMES:
            if c[f"{d}_{t}_all"] == 0 and c[f"{d}_{t}_ind"] is None:
                c[f"{d}_{t}_all"] = None                                    # rule 2
    for d in ("WD1", "WD2"):
        for t, _ in TIMES:
            for m, _ in MEASURES:
                k, src = f"{d}_{t}_{m}", f"{OTHER_WD[d]}_{t}_{m}"
                if c[k] is None and c[src] is not None:                   # rule 1
                    c[k] = c[src]; filled.append(f"{k}:{OTHER_WD[d]}")
    for d, _ in DAYS:
        for t, _ in TIMES:
            k, a = f"{d}_{t}_ind", f"{d}_{t}_all"
            if c[k] is None and c[a] is not None:                         # rule 3
                c[k] = c[a]; filled.append(f"{k}:all")
    for t, _ in TIMES:
        for m, _ in MEASURES:
            a, b = c[f"WD1_{t}_{m}"], c[f"WD2_{t}_{m}"]
            c[f"WDA_{t}_{m}"] = None if a is None or b is None else (a + b) / 2
    return c, filled


def write_points(feats, register):
    """One file per year: only that year's points, named as in the model, with the year's counts as User Text."""
    def row(f, year):
        p, r = f["properties"], register[f["properties"]["gate"]]
        name = str(r[f"point{year}"])
        if year == "2016":
            vals = {"2016 Pedestrian": p.get("c16_WD2_PM_all")}
            if "WD2_PM_all:WD1" in p.get("filled", ""): vals["2016 Source"] = "WorkingDay (gap in WorkingDay2)"
        else:
            vals = {f"{year} Pedestrian": r.get(f"c{year[2:]}_ped_h"), f"{year} Vehicular": r.get(f"c{year[2:]}_veh_h")}
        props = {"name": name, "gate": p["gate"], "year": year, "Project No": name, "Database No": p["gate"], **vals}
        return {"type": "Feature", "properties": {k: v for k, v in props.items() if v is not None}, "geometry": f["geometry"]}
    for year in ("2016", "2025", "2026"):
        fc = [row(f, year) for f in feats if year in f["properties"]["years"]]
        json.dump({"type": "FeatureCollection", "features": fc}, open(str(OUT_POINTS).format(year), "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))
        print(f"{OUT_POINTS.name.format(year)}: {len(fc)} points")


# ---------------------------------------------------------------- network graph + heat pieces
def build_graph():
    """Nodes = exact shared vertices (rounded to 1 cm); the importer guarantees junctions are shared vertices."""
    key = lambda p: (round(p[0], 2), round(p[1], 2))
    nodes, edges = {}, []          # edges: (a, b, length, net)
    def nid(p):
        k = key(p)
        if k not in nodes: nodes[k] = len(nodes)
        return nodes[k]
    for path in NETS:
        for f in json.load(open(path, encoding="utf8"))["features"]:
            g = f["geometry"]
            lines = [g["coordinates"]] if g["type"] == "LineString" else g["coordinates"]
            for line in lines:
                pts = [TO_UTM(*c[:2]) for c in line]
                for p, q in zip(pts, pts[1:]):
                    L = math.dist(p, q)
                    if L > 1e-3: edges.append([nid(p), nid(q), L, f["properties"].get("network", path.stem)])
    xy = [None] * len(nodes)
    for k, i in nodes.items(): xy[i] = k
    return xy, edges


def snap(xy, edges, p):
    best = (1e18, None, 0.0)
    for ei, (a, b, L, _) in enumerate(edges):
        (ax, ay), (bx, by) = xy[a], xy[b]
        t = max(0.0, min(1.0, ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / (L * L)))
        d = math.hypot(ax + t * (bx - ax) - p[0], ay + t * (by - ay) - p[1])
        if d < best[0]: best = (d, ei, t)
    return best


def heat(gates_utm):
    xy, edges = build_graph()
    snaps = []
    for gi, p in enumerate(gates_utm):
        d, ei, t = snap(xy, edges, p)
        snaps.append((gi, d, ei, t))
    far = [(gi, d) for gi, d, _, _ in snaps if d > SNAP_MAX]
    # split every snapped edge at its gate(s): gate node inserted into the graph
    by_edge = {}
    for gi, d, ei, t in snaps:
        if d <= SNAP_MAX: by_edge.setdefault(ei, []).append((t, gi))
    gate_node = {}
    new_edges = []
    for ei, (a, b, L, net) in enumerate(edges):
        if ei not in by_edge:
            new_edges.append((a, b, L, net)); continue
        (ax, ay), (bx, by) = xy[a], xy[b]
        prev, prev_t = a, 0.0
        for t, gi in sorted(by_edge[ei]):
            n = len(xy); xy.append((ax + t * (bx - ax), ay + t * (by - ay))); gate_node[gi] = n
            new_edges.append((prev, n, (t - prev_t) * L, net)); prev, prev_t = n, t
        new_edges.append((prev, b, (1 - prev_t) * L, net))
    edges = [e for e in new_edges if e[2] > 1e-6] + [e for e in new_edges if e[2] <= 1e-6 and e[0] != e[1]]
    adj = [[] for _ in xy]
    for a, b, L, _ in edges:
        adj[a].append((b, L)); adj[b].append((a, L))
    # Dijkstra from every gate, cut at HEAT_RADIUS (+ one piece so pieces at the rim still see the gate)
    dist = {}   # gate -> {node: metres}
    for gi, n in gate_node.items():
        dd, pq = {n: 0.0}, [(0.0, n)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dd.get(u, 1e18): continue
            for v, L in adj[u]:
                nd = d + L
                if nd <= HEAT_RADIUS + PIECE_M and nd < dd.get(v, 1e18):
                    dd[v] = nd; heapq.heappush(pq, (nd, v))
        dist[gi] = dd
    node_gates = {}
    for gi, dd in dist.items():
        for n, d in dd.items(): node_gates.setdefault(n, []).append(gi)
    feats = []
    for a, b, L, net in edges:
        gs = set(node_gates.get(a, [])) | set(node_gates.get(b, []))
        if not gs: continue
        k = max(1, math.ceil(L / PIECE_M))
        (ax, ay), (bx, by) = xy[a], xy[b]
        for i in range(k):
            t0, t1 = i / k, (i + 1) / k
            tm = (t0 + t1) / 2
            g = []
            for gi in gs:
                dd = dist[gi]
                d = min(dd.get(a, 1e18) + tm * L, dd.get(b, 1e18) + (1 - tm) * L)
                if d <= HEAT_RADIUS: g.append((gi, d))
            if not g: continue
            p0 = TO_WGS(ax + t0 * (bx - ax), ay + t0 * (by - ay))
            p1 = TO_WGS(ax + t1 * (bx - ax), ay + t1 * (by - ay))
            feats.append({"type": "Feature", "id": len(feats),
                          "properties": {"g": ",".join(f"{gi}:{round(d)}" for gi, d in sorted(g)), "net": net},
                          "geometry": {"type": "LineString", "coordinates": [[round(c, 7) for c in p0], [round(c, 7) for c in p1]]}})
    return feats, snaps, far


def main():
    gates = json.load(open(GATES, encoding="utf8"))["features"]
    c16 = read_2016()
    feats, utm, nfill = [], [], 0
    for gi, f in enumerate(gates):
        name = f["properties"]["gate"]
        props = {"gate": name, "zone": name[0], "idx": gi, "years": f["properties"]["years"]}
        if name in c16:
            c, filled = fill(dict(c16[name]))
            nfill += len(filled)
            props.update({f"c16_{k}": clean(v * COUNT_TO_HOUR) for k, v in c.items() if v is not None})
        else:
            filled = []
        for k, src in (("c25_all", "c25_ped_h"), ("c25_veh", "c25_veh_h"), ("c26_all", "c26_ped_h"), ("c26_veh", "c26_veh_h"),
                       ("point2016", "point2016"), ("point2025", "point2025"), ("point2026", "point2026")):
            if f["properties"].get(src) is not None: props[k] = f["properties"][src]
        if filled: props["filled"] = ",".join(filled)
        lng, lat = f["geometry"]["coordinates"]
        utm.append(TO_UTM(lng, lat))
        feats.append({"type": "Feature", "id": gi, "properties": props, "geometry": f["geometry"]})
    missing = [(p["properties"]["gate"], k) for p in feats for k in
               (f"c16_{d}_{t}_{m}" for d in ("WE", "WD1", "WD2", "WDA") for t, _ in TIMES for m, _ in MEASURES)
               if k not in p["properties"] and p["properties"]["gate"] in c16]
    json.dump({"type": "FeatureCollection", "features": feats}, open(OUT, "w", encoding="utf8"), ensure_ascii=False, separators=(",", ":"))

    write_points(feats, {f["properties"]["gate"]: f["properties"] for f in gates})

    hf, snaps, far = heat(utm)
    json.dump({"type": "FeatureCollection", "heatRadius": HEAT_RADIUS, "features": hf}, open(OUT_HEAT, "w", encoding="utf8"), separators=(",", ":"))

    sd = sorted(d for _, d, _, _ in snaps)
    print(f"{OUT.name}: {len(feats)} gates, {nfill} filled values, still empty (no source): {sorted(set(g for g, _ in missing)) or 'none'} {sorted(set(k for _, k in missing))}")
    print(f"2025: {sum('c25_all' in f['properties'] for f in feats)} gates with a count, {sum('2025' in f['properties']['years'] for f in feats)} gates in 2025")
    print(f"2026: {sum('c26_all' in f['properties'] for f in feats)} gates with a count, {sum('2026' in f['properties']['years'] for f in feats)} gates in 2026")
    print(f"{OUT_HEAT.name}: {len(hf)} pieces; gate -> network snap median {sd[len(sd)//2]:.1f} m, max {sd[-1]:.1f} m"
          + (f"; NOT snapped (> {SNAP_MAX} m): {[(gates[g]['properties']['gate'], round(d, 1)) for g, d in far]}" if far else ""))


if __name__ == "__main__":
    main()
