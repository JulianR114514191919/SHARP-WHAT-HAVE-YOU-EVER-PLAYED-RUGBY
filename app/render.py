from __future__ import annotations

import math
import os
import subprocess
from pathlib import Path

import numpy as np
from matplotlib import colormaps
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage

FONT = "C:/Windows/Fonts/msjhbd.ttc"


def wobble_cams(center_depth: float, vfov_deg: float, n: int = 72, fps: float = 24.0) -> list[dict]:
    r = 0.03 * center_depth
    cams = []
    for i in range(n):
        a = 2 * math.pi * i / (3 * fps)
        pos = [r * math.sin(a), -0.6 * r * (1 - math.cos(a)) + 0.3 * r, 0.0]
        cams.append({"pos": pos, "look": [0.0, 0.0, center_depth], "up": [0.0, -1.0, 0.0], "vfov_deg": vfov_deg})
    return cams


def camera(c: dict, H: int):
    pos, look, up = (np.array(c[k], float) for k in ("pos", "look", "up"))
    f = (look - pos) / np.linalg.norm(look - pos)
    upo = up - (up @ f) * f
    y = -upo / np.linalg.norm(upo)
    x = np.cross(y, f)
    return np.stack([x, y, f]), pos, (H / 2) / math.tan(math.radians(c["vfov_deg"]) / 2)


def project(P, R, pos, fpx, W, H):
    Pc = (P - pos) @ R.T
    z = Pc[:, 2]
    ok = z > 1e-3
    zz = np.where(ok, z, 1.0)
    u = np.floor(fpx * Pc[:, 0] / zz + W / 2).astype(np.int64)
    v = np.floor(fpx * Pc[:, 1] / zz + H / 2).astype(np.int64)
    ok &= (u >= 0) & (u < W) & (v >= 0) & (v < H)
    return u, v, z, ok


def zbuffer(u, v, z, ok, W, H):
    pix, zz = v[ok] * W + u[ok], z[ok]
    order = np.lexsort((zz, pix))
    pix, zz = pix[order], zz[order]
    first = np.r_[True, pix[1:] != pix[:-1]] if len(pix) else np.zeros(0, bool)
    d = np.full(H * W, np.inf)
    d[pix[first]] = zz[first]
    return d.reshape(H, W)


def nice_edges(dmin: float, dmax: float, bands: int = 10) -> list[float]:
    dmin, dmax = max(dmin, 0.05), max(dmax, dmin * 1.5)
    raw = np.geomspace(dmin, dmax, bands)
    out = []
    for x in raw:
        p = 10 ** (math.floor(math.log10(x)) - 1)
        v = round(x / p) * p
        if not out or v > out[-1] * 1.04:
            out.append(float(v))
    return [0.0] + out + [1e9]


def band_colors(n: int) -> np.ndarray:
    cmap = colormaps["turbo_r"]
    return (np.array([cmap(0.04 + 0.92 * i / max(1, n - 1))[:3] for i in range(n)]) * 255).astype(np.uint8)


def _fmt(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".") if x < 1 else f"{x:.1f}".rstrip("0").rstrip(".")


def draw_legend(img: Image.Image, edges: list[float], cols: np.ndarray) -> None:
    W, H = img.size
    s = H / 720
    d = ImageDraw.Draw(img, "RGBA")
    f = ImageFont.truetype(FONT, max(12, int(20 * s)))
    ft = ImageFont.truetype(FONT, max(13, int(22 * s)))
    n = len(cols)
    bh = min(int(40 * s), int((H - 120 * s) / n))
    bw = int(34 * s)
    labels = []
    for i in range(n):
        lo, hi = edges[i], edges[i + 1]
        labels.append(f"< {_fmt(hi)}" if i == 0 else (f"> {_fmt(lo)}" if hi > 1e8 else f"{_fmt(lo)}～{_fmt(hi)}"))
    tw = max(d.textlength(t, font=f) for t in labels + ["距離（公尺）"])
    panel_w = int(bw + 26 * s + tw + 18 * s)
    bx, by = W - panel_w, int(70 * s)
    d.rounded_rectangle([bx - int(4 * s), by - int(52 * s), W - int(14 * s), by + n * bh + int(18 * s)], int(14 * s), fill=(0, 0, 0, 165))
    d.text((bx + int(8 * s), by - int(42 * s)), "距離（公尺）", font=ft, fill=(245, 240, 232, 255))
    for i in range(n):
        y0 = by + i * bh
        d.rectangle([bx + int(10 * s), y0, bx + int(10 * s) + bw, y0 + bh - 3], fill=tuple(int(c) for c in cols[i]) + (255,))
        d.text((bx + int(20 * s) + bw, y0 + (bh - f.size) // 2), labels[i], font=f, fill=(240, 236, 228, 255))


def render_depth(P, opa, c, W, H, edges, cols) -> Image.Image:
    R, pos, fpx = camera(c, H)
    keep = opa > 0.5
    u, v, z, ok = project(P[keep], R, pos, fpx, W, H)
    d = zbuffer(u, v, z, ok, W, H)
    holes = ~np.isfinite(d)
    if holes.all():
        return Image.new("RGB", (W, H))
    dist, idx = ndimage.distance_transform_edt(holes, return_distances=True, return_indices=True)
    d = ndimage.median_filter(d[tuple(idx)], size=3)
    band = np.clip(np.searchsorted(edges, d, side="right") - 1, 0, len(cols) - 1)
    rgb = cols[band]
    edge = (band != ndimage.maximum_filter(band, size=3)) | (band != ndimage.minimum_filter(band, size=3))
    rgb[edge] = (rgb[edge] * 0.35).astype(np.uint8)
    rgb[dist > max(3, W // 400)] = 0
    img = Image.fromarray(rgb)
    draw_legend(img, edges, cols)
    return img


def render_points(P, opa, c, W, H, step=4, size=2) -> Image.Image:
    R, pos, fpx = camera(c, H)
    keep = np.flatnonzero(opa > 0.3)[::step]
    u, v, z, ok = project(P[keep], R, pos, fpx, W, H)
    uu, vv, zz_, oo = [u], [v], [z], [ok]
    for dx, dy in ((1, 0), (0, 1), (1, 1))[: size * size - 1]:
        u2, v2 = u + dx, v + dy
        uu.append(u2); vv.append(v2); zz_.append(z); oo.append(ok & (u2 < W) & (v2 < H))
    d = zbuffer(np.concatenate(uu), np.concatenate(vv), np.concatenate(zz_), np.concatenate(oo), W, H)
    lit = np.isfinite(d)
    if not lit.any():
        return Image.new("RGB", (W, H))
    near, far = np.percentile(d[lit], [3, 97])
    far = max(far, near * 1.2)
    logd = np.log(np.where(lit, d, far * 10))
    shade = np.zeros_like(logd)
    for dx, dy in ((2, 0), (-2, 0), (0, 2), (0, -2), (2, 2), (-2, -2), (2, -2), (-2, 2)):
        shade += np.maximum(0, logd - np.roll(np.roll(logd, dy, 0), dx, 1))
    edl = np.exp(-2.5 * shade)
    t = (np.log(np.clip(np.where(lit, d, far), near, far)) - math.log(near)) / (math.log(far) - math.log(near))
    g = np.clip(1.0 - 0.75 * t, 0.25, 1.0)
    img = np.zeros((H, W, 3), np.uint8)
    val = (g * edl * 245).astype(np.uint8)
    img[lit] = val[lit, None]
    return Image.fromarray(img)


def encode(frames_dir: Path, n: int, dst: Path, fps: str = "24") -> None:
    import imageio_ffmpeg

    tmp = dst.with_name(dst.stem + ".enc.mp4")
    try:
        r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-framerate", fps,
                            "-i", str(frames_dir / "%03d.jpg"), "-frames:v", str(n),
                            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2:out_range=tv,format=yuv420p", "-color_range", "tv",
                            "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart", str(tmp)],
                           capture_output=True, creationflags=0x08000000)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg: " + r.stderr.decode("utf-8", "replace")[-400:])
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
