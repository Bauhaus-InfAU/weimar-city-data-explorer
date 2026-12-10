"""Elevation grids for the 3DM export of the platform: Terrain layer + Place on terrain (web/terrain_export.js).

Block mean of the 1 m DGM (data/processed/dgm_weimar/weimar_dgm_25832.tif), same method as build_dgm_lightweight.py.
Output web/terrain/export/weimar_dgm_<step>m.bin: uint16 little endian, centimetres, row by row from the north, 65535 = no data.
Node n of a row = pixel centre: E = ulx + (col + 0.5) * step, N = uly - (row + 0.5) * step.
Prints the block for terrainDem.exportGrid in web/layers/layers.json.
"""
import json
from pathlib import Path
import numpy as np
import rasterio

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data/processed/dgm_weimar/weimar_dgm_25832.tif"
OUT = ROOT / "web/terrain/export"
STEPS = (10, 15)
NO_DATA = 65535


def build(a, step):
    H, W = a.shape
    nh, nw = -(-H // step), -(-W // step)
    pad = np.full((nh * step, nw * step), np.nan, np.float32)
    pad[:H, :W] = a
    blocks = pad.reshape(nh, step, nw, step)
    valid = ~np.isnan(blocks)
    cnt = valid.sum(axis=(1, 3))
    s = np.where(valid, blocks, 0).sum(axis=(1, 3), dtype=np.float64)
    out = np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)
    cm = np.where(np.isnan(out), NO_DATA, np.round(out * 100)).astype("<u2")
    path = OUT / f"weimar_dgm_{step}m.bin"
    path.write_bytes(cm.tobytes())
    print(f"{step} m: {nw}x{nh}, {path.stat().st_size / 1048576:.1f} MB, no data {np.isnan(out).sum():,}, z {np.nanmin(out):.2f}..{np.nanmax(out):.2f}")
    return {"url": f"terrain/export/{path.name}", "cols": nw, "rows": nh}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with rasterio.open(SRC) as r:
        a = r.read(1).astype(np.float32)
        nd = r.nodata
        ulx, uly = r.bounds.left, r.bounds.top
    a[(a == nd) | ~np.isfinite(a)] = np.nan
    grids = {str(s): build(a, s) for s in STEPS}
    print(json.dumps({"ulx": ulx, "uly": uly, "noData": NO_DATA, "defaultStep": 10, "grids": grids}))


if __name__ == "__main__":
    main()
