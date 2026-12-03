from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np

G = 768
N = 1536
DS = 8
GRIDS = ((3, 0.4), (2, 0.6))
SIGMA_S = 64.0
SIGMA_R = 0.1
EDGE = 0.08
IRLS = 3
IRLS_SCALE = 0.1
SLACK = 3.0
MIN_SHRINK = 0.3
FRONT_WIN = 15
FRONT_RATIO = 1.25
FIT_ITERS = 1500
FIT_PATCH = 1536
FIT_LR = 0.005
FIT_SSIM = 0.2
FIT_MAX_DEV = 0.7
NAMES = ["x", "y", "z", "f_dc_0", "f_dc_1", "f_dc_2", "opacity", "scale_0", "scale_1", "scale_2",
         "rot_0", "rot_1", "rot_2", "rot_3"]


def plan(w: int, h: int) -> tuple[int, float] | None:
    for n, frac in GRIDS:
        tw, th = w * frac, h * frac
        if max(tw, th) >= N and min(tw, th) >= N * 2 / 3:
            return n, frac
    return None


def boxes(w: int, h: int, n: int, frac: float) -> list[tuple[int, int, int, int]]:
    tw, th = round(w * frac), round(h * frac)
    xs = [round(i * (w - tw) / (n - 1)) for i in range(n)]
    ys = [round(j * (h - th) / (n - 1)) for j in range(n)]
    return [(x, y, x + tw, y + th) for y in ys for x in xs]


def tile_input(rgb: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    from PIL import Image

    x0, y0, x1, y1 = box
    return np.asarray(Image.fromarray(rgb[y0:y1, x0:x1]).resize((N, N), Image.LANCZOS))


def gaussians(g) -> dict:
    return {"mean": g.mean_vectors[0].float(), "scale": g.singular_values[0].float(),
            "quat": g.quaternions[0].float(), "color": g.colors[0].float(), "opacity": g.opacities[0].float()}


def read_columns(path: Path) -> tuple[list[str], np.ndarray]:
    raw = Path(path).read_bytes()
    end = raw.index(b"end_header\n") + len(b"end_header\n")
    head = raw[:end].decode("ascii").splitlines()
    names = [ln.split()[-1] for ln in head if ln.startswith("property")]
    n = int(next(ln for ln in head if ln.startswith("element vertex")).split()[2])
    return names, np.frombuffer(raw, "<f4", count=n * len(names), offset=end).reshape(n, len(names))


def base_grid(path: Path):
    names, v = read_columns(path)
    if v.shape[0] != 2 * G * G:
        raise ValueError("一般版的 3D 檔不是 SHARP 原本的排列，請先重算這張")
    op = 1 / (1 + np.exp(-v[:, names.index("opacity")].astype(np.float64)))
    return base_arrays(v[:, names.index("z")], op)


def base_arrays(z: np.ndarray, op: np.ndarray):
    import torch

    z = np.clip(np.asarray(z, np.float64), 1e-3, None)
    op = np.asarray(op, np.float64)
    z0, z1 = z[: G * G], z[G * G: 2 * G * G]
    o0, o1 = op[: G * G], op[G * G: 2 * G * G]
    front = np.where((o1 > 0.5) & ((z1 < z0) | (o0 <= 0.5)), z1, z0).reshape(G, G)
    lz = np.log(front)
    gx = np.zeros_like(lz)
    gy = np.zeros_like(lz)
    gx[:, 1:-1] = (lz[:, 2:] - lz[:, :-2]) / 2
    gy[1:-1, :] = (lz[2:, :] - lz[:-2, :]) / 2
    return torch.from_numpy(lz).float(), torch.from_numpy(np.sqrt(gx ** 2 + gy ** 2)).float()


def photo_uv(mean, cam: dict):
    z = mean[:, 2].clamp_min(1e-6)
    return cam["f"] * mean[:, 0] / z + cam["cx"], cam["f"] * mean[:, 1] / z + cam["cy"]


def sample(grid, u, v, cam: dict):
    import torch
    import torch.nn.functional as F

    pts = torch.stack([2 * u / cam["w"] - 1, 2 * v / cam["h"] - 1], -1).reshape(1, 1, -1, 2).float()
    return F.grid_sample(grid[None, None], pts, mode="bilinear", padding_mode="border", align_corners=False).reshape(-1)


def _sweep(a: np.ndarray, V: np.ndarray) -> None:
    n = a.shape[0]
    for i in range(1, n):
        a[i] += V[i - 1] * (a[i - 1] - a[i])
    for i in range(n - 2, -1, -1):
        a[i] += V[i] * (a[i + 1] - a[i])


def dt_filter(x: np.ndarray, w: np.ndarray, guide: np.ndarray, sigma_s: float, sigma_r: float, iters: int = 3):
    num = w * x
    den = w.copy()
    dx = 1 + sigma_s / sigma_r * np.abs(np.diff(guide, axis=1))
    dy = 1 + sigma_s / sigma_r * np.abs(np.diff(guide, axis=0))
    for i in range(iters):
        sh = sigma_s * math.sqrt(3) * 2 ** (iters - i - 1) / math.sqrt(4 ** iters - 1)
        a = math.exp(-math.sqrt(2) / sh)
        vx = np.ascontiguousarray((a ** dx).T)
        vy = a ** dy
        for arr in (num, den):
            t = np.ascontiguousarray(arr.T)
            _sweep(t, vx)
            arr[:] = t.T
            _sweep(arr, vy)
    return num, den


def _index(x):
    import torch

    return torch.nan_to_num(x, nan=0.0, posinf=float(G - 1), neginf=0.0).floor().clamp(0, G - 1).long()


def _fill(a: np.ndarray, have: np.ndarray) -> np.ndarray:
    from scipy import ndimage

    if have.all():
        return a
    if not have.any():
        return np.zeros_like(a)
    idx = ndimage.distance_transform_edt(~have, return_distances=False, return_indices=True)
    return a[tuple(idx)]


def _matched(corr: np.ndarray, guide: np.ndarray, bi, bj, lz, k: int = 6, chunk: int = 50_000):
    import torch
    import torch.nn.functional as F

    pI = F.pad(torch.from_numpy(guide).float()[None, None], (k, k, k, k), mode="replicate")[0, 0]
    pC = F.pad(torch.from_numpy(corr).float()[None, None], (k, k, k, k), mode="replicate")[0, 0]
    r = torch.arange(-k, k + 1)
    dy = r.repeat_interleave(2 * k + 1)
    dx = r.repeat(2 * k + 1)
    out = torch.empty(bi.shape[0])
    for s in range(0, bi.shape[0], chunk):
        e = min(bi.shape[0], s + chunk)
        ci = bi[s:e, None] + k + dy[None]
        cj = bj[s:e, None] + k + dx[None]
        pick = (pI[ci, cj] - lz[s:e, None]).abs().argmin(1)
        ar = torch.arange(e - s)
        out[s:e] = pC[ci[ar, pick], cj[ar, pick]]
    return out


def align(rec: dict, base, cam: dict) -> dict:
    import torch
    import torch.nn.functional as F

    base_lz, base_grad = base
    x0, y0, x1, y1 = rec["box"]
    n = G * G
    mean = rec["mean"]
    op = rec["opacity"]
    z = mean[:, 2].clamp_min(1e-3)
    lz = torch.log(z)
    u, v = photo_uv(mean, cam)
    bj = _index((u - x0) * G / (x1 - x0))
    bi = _index((v - y0) * G / (y1 - y0))
    flat = bi * G + bj
    opaque = op > 0.5
    front = torch.full((n,), float("inf"))
    front.scatter_reduce_(0, flat[opaque], z[opaque], reduce="amin")
    fnp = front.numpy().astype(np.float64).reshape(G, G)
    have = np.isfinite(fnp)
    lfp = torch.from_numpy(_fill(np.log(np.where(have, fnp, 1.0)), have)).float()
    cell = torch.arange(n)
    sel = torch.where(opaque[n:] & ((z[n:] < z[:n]) | ~opaque[:n]), cell + n, cell)
    visible = opaque[sel] & (lz[sel] <= lfp.reshape(-1)[flat[sel]] + math.log(1.05))
    inside = (u[sel] >= 0) & (u[sel] < cam["w"]) & (v[sel] >= 0) & (v[sel] < cam["h"])
    lzb = sample(base_lz, u[sel], v[sel], cam)
    gb = sample(base_grad, u[sel], v[sel], cam)
    guide = lz[sel].reshape(G, G).numpy().astype(np.float64)
    p0 = guide - lzb.reshape(G, G).numpy().astype(np.float64)
    w0 = (op[sel] * torch.exp(-(gb / EDGE) ** 2) * (visible & inside)).reshape(G, G).numpy().astype(np.float64)
    good = w0 > 0.5
    glob = float(np.median(p0[good])) if good.sum() > 100 else float(np.median(p0))
    w0 = w0 * (np.abs(p0 - glob) < 1.2)
    w = w0
    for _ in range(IRLS):
        num, den = dt_filter(p0, w, guide, SIGMA_S, SIGMA_R)
        est = np.where(den > 1e-9, num / np.maximum(den, 1e-12), glob)
        w = w0 / (1 + ((p0 - est) / IRLS_SCALE) ** 2)
    num, den = dt_filter(p0, w, guide, SIGMA_S, SIGMA_R)
    num_g, den_g = dt_filter(p0, w, np.zeros_like(guide), SIGMA_S * 4, 1.0)
    smooth = np.where(den_g > 1e-6, num_g / np.maximum(den_g, 1e-12), glob)
    conf = den / max(float(den.max()), 1e-12)
    corr = np.where((den > 1e-6) & (conf >= 1e-5), num / np.maximum(den, 1e-12), smooth)
    c = torch.from_numpy(corr.reshape(-1)).float()
    s = torch.exp(-torch.cat([c, c]))[:, None]
    near = -F.max_pool2d(-lfp[None, None], FRONT_WIN, stride=1, padding=FRONT_WIN // 2)
    out = {k: rec[k] for k in ("quat", "color", "opacity")}
    out["mean"] = mean * s
    out["scale"] = rec["scale"] * s
    out["fit"] = lz <= math.log(FRONT_RATIO) + near.reshape(-1)[flat]
    out["cell"] = max((x1 - x0) / G, (y1 - y0) / G)
    return out


def owner_map(bxs: list, cam: dict) -> np.ndarray:
    W, H = int(cam["w"]) // DS + 1, int(cam["h"]) // DS + 1
    jj, ii = np.meshgrid(np.arange(W), np.arange(H))
    u, v = (jj + 0.5) * DS, (ii + 0.5) * DS
    best = np.full((H, W), -np.inf)
    own = np.zeros((H, W), np.int32)
    for k, (x0, y0, x1, y1) in enumerate(bxs):
        score = 1 - np.maximum(np.abs(u - (x0 + x1) / 2) / ((x1 - x0) / 2), np.abs(v - (y0 + y1) / 2) / ((y1 - y0) / 2))
        upd = score > best
        best[upd] = score[upd]
        own[upd] = k
    return own


def merge(recs: list[dict], base, cam: dict, on_tile=None) -> dict:
    import torch
    from scipy import ndimage

    own = owner_map([r["box"] for r in recs], cam)
    Hs, Ws = own.shape
    parts = []
    for k, rec in enumerate(recs):
        if on_tile:
            on_tile(k)
        gs = align(rec, base, cam)
        cell = gs.pop("cell")
        u, v = photo_uv(gs["mean"], cam)
        jj = np.clip(np.nan_to_num(u.numpy() / DS, nan=-1).astype(np.int64), 0, Ws - 1)
        ii = np.clip(np.nan_to_num(v.numpy() / DS, nan=-1).astype(np.int64), 0, Hs - 1)
        keep = torch.from_numpy(own[ii, jj] == k)
        margin = torch.from_numpy(ndimage.distance_transform_edt(own == k)[ii, jj] * DS).float()
        z = gs["mean"][:, 2].clamp_min(1e-6)
        rad = 3 * gs["scale"].max(1).values * cam["f"] / z
        allowed = margin + SLACK + 2 * cell
        f = (allowed / rad.clamp_min(1e-6)).clamp(MIN_SHRINK, 1.0)
        gs["scale"] = gs["scale"] * torch.where(keep & (rad > allowed), f, torch.ones_like(f))[:, None]
        parts.append({key: val[keep] for key, val in gs.items()})
        del gs
    return {key: torch.cat([p[key] for p in parts]) for key in parts[0]}


def _ssim(x, y, win):
    import torch.nn.functional as F

    mx = F.conv2d(x, win, groups=3)
    my = F.conv2d(y, win, groups=3)
    sxx = F.conv2d(x * x, win, groups=3) - mx ** 2
    syy = F.conv2d(y * y, win, groups=3) - my ** 2
    sxy = F.conv2d(x * y, win, groups=3) - mx * my
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    return (((2 * mx * my + c1) * (2 * sxy + c2)) / ((mx ** 2 + my ** 2 + c1) * (sxx + syy + c2))).mean()


class Fitter:
    def __init__(self, gs: dict, rgb: np.ndarray, cam: dict, iters: int = FIT_ITERS, patch: int = FIT_PATCH) -> None:
        import torch
        from sharp.utils import color_space as cs

        keep = gs["opacity"] > 1 / 255
        self.gs = {k: v[keep] for k, v in gs.items()}
        g = self.gs
        self.cam, self.iters, self.patch = cam, iters, patch
        self.H, self.W = rgb.shape[:2]
        self.ref = torch.from_numpy(np.ascontiguousarray(rgb))
        self.done = 0
        self.dev = torch.device("cpu")
        means = g["mean"].contiguous()
        scales = g["scale"].contiguous()
        col0 = torch.logit(cs.linearRGB2sRGB(g["color"].clamp(0, 1)).clamp(1e-4, 1 - 1e-4))
        z = means[:, 2].clamp_min(1e-6)
        g1 = torch.exp(-(torch.arange(11, dtype=torch.float32) - 5) ** 2 / (2 * 1.5 ** 2))
        g1 = g1 / g1.sum()
        self.t = {"fit": g["fit"] if "fit" in g else torch.ones(means.shape[0], dtype=torch.bool),
                  "means": means, "quats": (g["quat"] / g["quat"].norm(dim=1, keepdim=True).clamp_min(1e-12)).contiguous(),
                  "scales": scales, "opac": g["opacity"].contiguous(), "col0": col0, "col": col0.clone(),
                  "m1": torch.zeros_like(col0), "m2": torch.zeros_like(col0), "steps": torch.zeros(col0.shape[0]),
                  "z": z, "u": cam["f"] * means[:, 0] / z + cam["cx"], "v": cam["f"] * means[:, 1] / z + cam["cy"],
                  "rad": 3 * scales.max(1).values * cam["f"] / z,
                  "win": (g1[:, None] @ g1[None, :])[None, None].repeat(3, 1, 1, 1), "eye": torch.eye(4)[None]}
        self.rng = np.random.default_rng(0)
        self.cells: list = []

    def to(self, device: str) -> None:
        import torch

        self.dev = torch.device(device)
        self.t = {k: v.to(self.dev) for k, v in self.t.items()}
        if self.dev.type == "cpu":
            torch.cuda.empty_cache()

    def step(self) -> None:
        import torch
        from gsplat import rasterization

        t, cam, patch, W, H = self.t, self.cam, self.patch, self.W, self.H
        if not self.cells:
            ox, oy = int(self.rng.integers(0, patch)), int(self.rng.integers(0, patch))
            xs = sorted({int(np.clip(j * patch - ox, 0, max(0, W - patch))) for j in range(math.ceil(W / patch) + 1)})
            ys = sorted({int(np.clip(j * patch - oy, 0, max(0, H - patch))) for j in range(math.ceil(H / patch) + 1)})
            cells = [(x, y) for y in ys for x in xs]
            self.cells = [cells[i] for i in self.rng.permutation(len(cells))]
        x0, y0 = self.cells.pop()
        self.done += 1
        pw, ph = min(patch, W - x0), min(patch, H - y0)
        u, v, rad = t["u"], t["v"], t["rad"]
        idx = torch.nonzero((u + rad > x0) & (u - rad < x0 + pw) & (v + rad > y0) & (v - rad < y0 + ph)
                            & (t["z"] > 1e-3)).squeeze(1)
        if not idx.numel():
            return
        K = torch.tensor([[cam["f"], 0, cam["cx"] - x0], [0, cam["f"], cam["cy"] - y0], [0, 0, 1]],
                         device=self.dev, dtype=torch.float32)[None]
        col, col0 = t["col"], t["col0"]
        x = col[idx].detach().requires_grad_(True)
        img, _, _ = rasterization(t["means"][idx], t["quats"][idx], t["scales"][idx], t["opac"][idx], torch.sigmoid(x),
                                  t["eye"], K, pw, ph, eps2d=0.3)
        ref = self.ref[y0:y0 + ph, x0:x0 + pw].to(self.dev).float() / 255
        pred = img[0]
        loss = (1 - FIT_SSIM) * (pred - ref).abs().mean() + FIT_SSIM * (
            1 - _ssim(pred.permute(2, 0, 1)[None], ref.permute(2, 0, 1)[None], t["win"]))
        loss.backward()
        with torch.no_grad():
            g = x.grad
            seen = (g.abs().sum(1) > 0) & t["fit"][idx]
            ii = idx[seen]
            g = g[seen]
            t["steps"][ii] += 1
            t["m1"][ii] = 0.9 * t["m1"][ii] + 0.1 * g
            t["m2"][ii] = 0.999 * t["m2"][ii] + 0.001 * g * g
            n = t["steps"][ii][:, None]
            upd = col[ii] - FIT_LR * (t["m1"][ii] / (1 - 0.9 ** n)) / ((t["m2"][ii] / (1 - 0.999 ** n)).sqrt() + 1e-15)
            col[ii] = torch.maximum(torch.minimum(upd, col0[ii] + FIT_MAX_DEV), col0[ii] - FIT_MAX_DEV)

    def result(self) -> dict:
        import torch
        from sharp.utils import color_space as cs

        with torch.no_grad():
            lin = cs.sRGB2linearRGB(torch.sigmoid(self.t["col"]).cpu()).clamp(0, 1)
            lin = torch.where(self.t["fit"].cpu()[:, None], lin, self.gs["color"].clamp(0, 1))
        g = self.gs
        self.t = {}
        torch.cuda.empty_cache()
        return {"mean": g["mean"], "scale": g["scale"], "quat": g["quat"], "color": lin, "opacity": g["opacity"]}


def refine(gs: dict, rgb: np.ndarray, cam: dict, on_step=None, iters: int = FIT_ITERS, patch: int = FIT_PATCH) -> dict:
    f = Fitter(gs, rgb, cam, iters, patch)
    f.to("cuda")
    for it in range(iters):
        f.step()
        if on_step:
            on_step(it + 1, iters)
    return f.result()


def write_ply(path: Path, gs: dict) -> int:
    import torch
    from plyfile import PlyData, PlyElement
    from sharp.utils import color_space as cs
    from sharp.utils.gaussians import convert_rgb_to_spherical_harmonics

    lin = gs["color"].float().clamp(0, 1)
    opa = gs["opacity"].float().clamp(1e-6, 1 - 1e-6)
    scl = gs["scale"].float().clamp_min(1e-9)
    sh = convert_rgb_to_spherical_harmonics(cs.linearRGB2sRGB(lin))
    cols = torch.cat((gs["mean"].float(), sh, torch.log(opa / (1 - opa))[:, None], torch.log(scl), gs["quat"].float()), 1)
    arr = np.ascontiguousarray(cols.numpy().astype("<f4"))
    del cols
    el = arr.view(np.dtype([(n, "<f4") for n in NAMES])).reshape(-1)
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    PlyData([PlyElement.describe(el, "vertex")], text=False).write(str(tmp))
    os.replace(tmp, path)
    return int(arr.shape[0])
