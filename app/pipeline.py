from __future__ import annotations

import gc
import math
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
from PIL import ExifTags, Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:
    pass

Image.MAX_IMAGE_PIXELS = 400_000_000

ROOT = Path(__file__).resolve().parent.parent
CKPT = ROOT / "models" / "sharp_2572gikvuh.pt"
CKPT16 = ROOT / "models" / "sharp_2572gikvuh_fp16.pt"
INTERNAL = (1536, 1536)

DIAG35 = math.hypot(36, 24)
WORK_LONG = 3072
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".webp", ".bmp"}

CROP_TABLE = [
    (r"olympus|om digital|om system", 2.0, "M4/3 系統"),
    (r"panasonic.*\b(dc|dmc)-g", 2.0, "M4/3 系統"),
    (r"hasselblad.*(x1d|x2d|907x)", 0.79, "中片幅 44×33"),
    (r"fujifilm.*gfx", 0.79, "中片幅 44×33"),
    (r"fujifilm.*\bx-", 1.53, "APS-C"),
    (r"ricoh.*\bgr", 1.53, "APS-C"),
]


def _num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def read_exif(img: Image.Image) -> dict:
    ex = img.getexif()
    out = {ExifTags.TAGS.get(k, str(k)): v for k, v in ex.items() if k != 0x8769}
    try:
        out.update({ExifTags.TAGS.get(k, str(k)): v for k, v in ex.get_ifd(0x8769).items()})
    except Exception:
        pass
    for k in ("Make", "Model", "LensModel"):
        if isinstance(out.get(k), str):
            out[k] = out[k].replace("\x00", "").strip()
    return out


def focal_35(ex: dict) -> dict:
    make_model = f"{ex.get('Make', '')} {ex.get('Model', '')}"
    f35 = _num(ex.get("FocalLengthIn35mmFilm"))
    if f35 and f35 >= 4:
        return {"f35": f35, "how": "照片裡寫的等效焦距", "guessed": False}
    fl = _num(ex.get("FocalLength"))
    if fl and fl > 0:
        xr, yr = _num(ex.get("FocalPlaneXResolution")), _num(ex.get("FocalPlaneYResolution"))
        ew, eh = _num(ex.get("ExifImageWidth")), _num(ex.get("ExifImageHeight"))
        unit = {2: 25.4, 3: 10.0, 4: 1.0, 5: 0.001}.get(int(_num(ex.get("FocalPlaneResolutionUnit")) or 2))
        if xr and yr and ew and eh and unit:
            sw, sh = ew / xr * unit, eh / yr * unit
            crop = DIAG35 / math.hypot(sw, sh)
            if 0.4 < crop < 12:
                return {"f35": fl * crop, "how": f"用感光元件尺寸換算（{sw:.1f}×{sh:.1f} mm，實際焦距 {fl:g} mm）", "guessed": False}
        for pat, crop, label in CROP_TABLE:
            if re.search(pat, make_model, re.I):
                return {"f35": fl * crop, "how": f"依相機型號估算（{label}，實際焦距 {fl:g} mm × {crop}）", "guessed": False}
        if fl >= 10:
            return {"f35": fl, "how": f"照片只寫了實際焦距 {fl:g} mm，先當成全片幅（可能不準）", "guessed": True}
        return {"f35": fl * 7.0, "how": f"照片只寫了實際焦距 {fl:g} mm，猜是手機（可能不準）", "guessed": True}
    return {"f35": 30.0, "how": "照片沒有寫焦距，先猜 30 mm", "guessed": True}


def load_photo(path: Path, long_side: int | None = WORK_LONG) -> tuple[np.ndarray, dict]:
    img = Image.open(path)
    ex = read_exif(img)
    w0, h0 = img.size
    if img.format == "JPEG" and long_side:
        img.draft("RGB", (long_side, long_side))
    img = ImageOps.exif_transpose(img)
    if img.mode != "RGB":
        if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
            bg = Image.new("RGB", img.size, (0, 0, 0))
            bg.paste(img.convert("RGBA"), mask=img.convert("RGBA").getchannel("A"))
            img = bg
        else:
            img = img.convert("RGB")
    if long_side and max(img.size) > long_side:
        s = long_side / max(img.size)
        img = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)
    rgb = np.asarray(img)
    rot = int(ex.get("Orientation", 1) or 1) in (5, 6, 7, 8)
    info = {
        "camera": " ".join(x for x in (ex.get("Make"), ex.get("Model")) if x) or None,
        "lens": ex.get("LensModel") or None,
        "orig_px": [h0, w0] if rot else [w0, h0],
        "work_px": [rgb.shape[1], rgb.shape[0]],
        **focal_35(ex),
    }
    info["f35"] = round(info["f35"], 1)
    return rgb, info


def f_px_of(f35: float, w: int, h: int) -> float:
    return f35 * math.hypot(w, h) / DIAG35


def save_views(rgb: np.ndarray, out_dir: Path) -> None:
    img = Image.fromarray(rgb)
    big = img.copy()
    big.thumbnail((2048, 2048), Image.LANCZOS)
    big.save(out_dir / "photo.jpg", quality=90)
    small = img.copy()
    small.thumbnail((360, 360), Image.LANCZOS)
    small.save(out_dir / "thumb.jpg", quality=85)


class Sharp:
    def __init__(self) -> None:
        self.model = None
        self.device = None
        self.dtype = None

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        if self.model is not None:
            return
        import torch
        from sharp.models import PredictorParams, create_predictor

        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.dtype = torch.float16 if self.device.type == "cuda" else torch.float32
        if self.device.type == "cuda":
            if not CKPT16.exists():
                self._build_fp16()
            try:
                state = torch.load(CKPT16, weights_only=True, map_location="cpu", mmap=True)
            except Exception:
                CKPT16.unlink(missing_ok=True)
                self._build_fp16()
                state = torch.load(CKPT16, weights_only=True, map_location="cpu", mmap=True)
            linspace = torch.linspace
            torch.linspace = lambda *a, **k: linspace(*a, **{**k, "device": "cpu"})
            try:
                with torch.device("meta"):
                    model = create_predictor(PredictorParams())
            finally:
                torch.linspace = linspace
            model.load_state_dict(state, assign=True)
            del state
            self.model = model.eval().to(self.device)
            torch.cuda.set_per_process_memory_fraction(0.8)
            self.enable_offload()
            return
        state = torch.load(CKPT, weights_only=True, map_location="cpu")
        model = create_predictor(PredictorParams())
        model.load_state_dict(state)
        del state
        self.model = model.eval().to(dtype=self.dtype).to(self.device)

    @staticmethod
    def _build_fp16() -> None:
        import torch
        from sharp.models import PredictorParams, create_predictor

        state = torch.load(CKPT, weights_only=True, map_location="cpu")
        model = create_predictor(PredictorParams())
        model.load_state_dict(state)
        del state
        tmp = CKPT16.with_name(CKPT16.name + ".tmp")
        torch.save({k: v.half() if v.is_floating_point() else v for k, v in model.state_dict().items()}, tmp)
        os.replace(tmp, CKPT16)

    def enable_offload(self) -> None:
        if self.model is None or self.device.type != "cuda" or getattr(self, "_parked", None):
            return
        enc = self.model.monodepth_model.monodepth_predictor.encoder
        tensors = list(enc.parameters()) + list(enc.buffers())
        self._parked = [(t, t.detach().to("cpu").pin_memory()) for t in tensors]
        self._hooks = [enc.register_forward_pre_hook(lambda m, i: self._unpark()),
                       enc.register_forward_hook(lambda m, i, o: self._park())]

    def _park(self) -> None:
        import torch

        for t, host in getattr(self, "_parked", None) or []:
            t.data = host
        torch.cuda.empty_cache()

    def _unpark(self) -> None:
        for t, host in getattr(self, "_parked", None) or []:
            if t.device.type != "cuda":
                t.data = host.to(self.device, non_blocking=True)

    def _drop_offload(self) -> None:
        for h in getattr(self, "_hooks", None) or []:
            h.remove()
        self._hooks, self._parked = [], None

    def release(self) -> None:
        if self.model is None:
            return
        import torch

        self._drop_offload()
        self.model = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def predict(self, rgb: np.ndarray, f_px: float, size: tuple[int, int] | None = None,
                center: tuple[float, float] | None = None):
        import torch

        w, h = size or (rgb.shape[1], rgb.shape[0])
        cx, cy = center or (w / 2, h / 2)
        resized = prepare(rgb)
        try:
            g = predict(self.model, resized, w, h, f_px, self.device, self.dtype, cx, cy)
            g = g.to(torch.device("cpu"))
            if self.device.type == "cuda":
                torch.cuda.empty_cache()
            return g, self.device.type
        except torch.OutOfMemoryError:
            if self.device.type != "cuda":
                raise
        gc.collect()
        torch.cuda.empty_cache()
        return self._predict_cpu(resized, w, h, f_px, cx, cy), "cpu"

    def _predict_cpu(self, resized, w: int, h: int, f_px: float, cx: float, cy: float):
        import torch

        cpu = torch.device("cpu")
        self._drop_offload()
        self.model = self.model.to(cpu, dtype=torch.float32)
        gc.collect()
        torch.cuda.empty_cache()
        try:
            return predict(self.model, resized, w, h, f_px, cpu, torch.float32, cx, cy)
        finally:
            try:
                self.model = self.model.to(self.device, dtype=self.dtype)
                self.enable_offload()
                self._park()
            except Exception:
                self.release()


def prepare(image: np.ndarray):
    import torch
    import torch.nn.functional as F

    t = torch.from_numpy(image.copy()).float().permute(2, 0, 1) / 255.0
    return F.interpolate(t[None], size=(INTERNAL[1], INTERNAL[0]), mode="bilinear", align_corners=True)


def predict(model, resized, width: int, height: int, f_px: float, device, dtype, cx: float | None = None,
            cy: float | None = None):
    import torch
    from sharp.utils.gaussians import Gaussians3D, unproject_gaussians

    cx = width / 2 if cx is None else cx
    cy = height / 2 if cy is None else cy
    with torch.no_grad():
        disparity = torch.tensor([f_px / width], device=device, dtype=torch.float32)
        g = model(resized.to(device=device, dtype=dtype), disparity.to(dtype))
        g = Gaussians3D(*[t.float() for t in g])
        K = torch.tensor([[f_px, 0, cx, 0], [0, f_px, cy, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
                         device=device, dtype=torch.float32)
        K[0] *= INTERNAL[0] / width
        K[1] *= INTERNAL[1] / height
        return unproject_gaussians(g, torch.eye(4, device=device), K, INTERNAL)


def save_outputs(g, out_dir: Path, f_px: float, w: int, h: int) -> dict:
    import torch
    from plyfile import PlyData, PlyElement
    from sharp.utils import color_space as cs_utils
    from sharp.utils.gaussians import convert_rgb_to_spherical_harmonics

    xyz = g.mean_vectors.flatten(0, 1).float()
    lin = g.colors.flatten(0, 1).float().clamp(0, 1)
    opa = g.opacities.flatten(0, 1).float().clamp(1e-6, 1 - 1e-6)
    scl = g.singular_values.flatten(0, 1).float().clamp_min(1e-9)
    quat = g.quaternions.flatten(0, 1).float()

    sh = convert_rgb_to_spherical_harmonics(cs_utils.linearRGB2sRGB(lin))
    cols = torch.cat((xyz, sh, torch.log(opa / (1 - opa))[:, None], torch.log(scl), quat), 1)
    arr = np.ascontiguousarray(cols.numpy().astype("<f4"))
    names = ["x", "y", "z", "f_dc_0", "f_dc_1", "f_dc_2", "opacity",
             "scale_0", "scale_1", "scale_2", "rot_0", "rot_1", "rot_2", "rot_3"]
    el = arr.view(np.dtype([(n, "<f4") for n in names])).reshape(-1)
    PlyData([PlyElement.describe(el, "vertex")], text=False).write(str(out_dir / "gaussians.ply"))

    P = xyz.numpy().astype(np.float32)
    z = P[:, 2]
    smid = np.sort(scl.numpy(), 1)[:, 1].astype(np.float32)
    np.savez(out_dir / "pts.npz", P=P, opa=opa.numpy().astype(np.float32),
             lin=lin.numpy().astype(np.float32), smid=smid)

    ok = opa.numpy() > 0.5
    zz = z[ok] if ok.sum() > 1000 else z
    q = np.percentile(zz, [2, 10, 50, 90, 98])
    return {"gaussians": int(len(P)), "depth_p2_p10_p50_p90_p98": [round(float(v), 3) for v in q]}


def subject_depth(out_dir: Path, f_px: float, w: int, h: int) -> float:
    d = np.load(out_dir / "pts.npz")
    P, opa = d["P"], d["opa"]
    m = (opa > 0.5) & (P[:, 2] > 1e-3)
    u = f_px * P[m, 0] / P[m, 2] + w / 2
    v = f_px * P[m, 1] / P[m, 2] + h / 2
    c = (np.abs(u - w / 2) < 0.15 * w) & (np.abs(v - h / 2) < 0.15 * h)
    z = P[m, 2][c] if c.sum() > 200 else P[m, 2]
    return float(np.median(z))


if __name__ == "__main__":
    for p in sys.argv[1:]:
        t = time.perf_counter()
        rgb, info = load_photo(Path(p))
        print(p, rgb.shape, f"{time.perf_counter() - t:.1f}s", info)
