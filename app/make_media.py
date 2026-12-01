from __future__ import annotations

import json
import math
import os
import shutil
import sys
from multiprocessing import Pool
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render

G: dict = {}


def _init(npz: str, edges: list[float]) -> None:
    d = np.load(npz)
    G["P"] = d["P"].astype(np.float64)
    G["opa"] = d["opa"]
    G["edges"] = edges
    G["cols"] = render.band_colors(len(edges) - 1)


def _frame(job: tuple) -> int:
    kind, i, cam, W, H, out = job
    if kind == "depth":
        img = render.render_depth(G["P"], G["opa"], cam, W, H, G["edges"], G["cols"])
    else:
        img = render.render_points(G["P"], G["opa"], cam, W, H)
    img.save(out, quality=92)
    return i


def main() -> None:
    job_dir = Path(sys.argv[1])
    what = sys.argv[2:] or ["depthimg", "depth", "points"]
    meta = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    m = meta["media"]
    npz = str(job_dir / "pts.npz")
    procs = max(1, min(5, (os.cpu_count() or 4) - 2))

    with Pool(procs, initializer=_init, initargs=(npz, m["edges"])) as pool:
        if "depthimg" in what:
            w, h = m["photo_px"]
            s = 1600 / max(w, h)
            W, H = round(w * s), round(h * s)
            cam = {"pos": [0, 0, 0], "look": [0, 0, m["zc"]], "up": [0, -1, 0], "vfov_deg": m["vfov_deg"]}
            pool.apply(_frame, (("depth", 0, cam, W, H, str(job_dir / "depth.png")),))
            print("P depthimg 1 1", flush=True)
        for kind in ("depth", "points"):
            if kind not in what:
                continue
            fr = job_dir / f"frames_{kind}"
            shutil.rmtree(fr, ignore_errors=True)
            fr.mkdir()
            cams = m["cams"]
            jobs = [(kind, i, c, m["W"], m["H"], str(fr / f"{i:03d}.jpg")) for i, c in enumerate(cams)]
            done = 0
            for _ in pool.imap_unordered(_frame, jobs):
                done += 1
                print(f"P {kind} {done} {len(jobs)}", flush=True)
            render.encode(fr, len(jobs), job_dir / f"video_{kind}.mp4")
            shutil.rmtree(fr, ignore_errors=True)
            print(f"D {kind}", flush=True)


if __name__ == "__main__":
    main()
