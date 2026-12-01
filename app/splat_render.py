from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
EXT = ROOT / "build" / "torch_ext" / "gsplat_cuda" / "gsplat_cuda.pyd"
C0 = 0.28209479177387814
_lock = threading.Lock()
_state: dict = {"ok": None, "error": None, "when": 0.0}


def available() -> bool:
    import time

    with _lock:
        if _state["ok"] is None or (_state["ok"] is False and time.time() - _state["when"] > 30):
            try:
                _load()
                _state["ok"], _state["error"] = True, None
            except Exception as e:
                _state["ok"], _state["error"] = False, f"{type(e).__name__}: {e}"
            _state["when"] = time.time()
        return _state["ok"]


def error() -> str | None:
    return _state["error"]


def _load() -> None:
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("no CUDA device")
    if "gsplat.csrc" not in sys.modules:
        if not EXT.exists():
            raise FileNotFoundError(str(EXT))
        spec = importlib.util.spec_from_file_location("gsplat_cuda", EXT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules["gsplat.csrc"] = mod
    from gsplat.cuda._backend import _C

    if _C is None:
        raise RuntimeError("gsplat CUDA backend missing")


class Splats:
    def __init__(self, path: Path, min_alpha: float = 5 / 255) -> None:
        import torch

        raw = path.read_bytes()
        end = raw.index(b"end_header\n") + len(b"end_header\n")
        head = raw[:end].decode("ascii").splitlines()
        names = [ln.split()[-1] for ln in head if ln.startswith("property")]
        n = int(next(ln for ln in head if ln.startswith("element vertex")).split()[2])
        v = np.frombuffer(raw, "<f4", count=n * len(names), offset=end).reshape(n, len(names))

        def col(*keys: str) -> np.ndarray:
            return v[:, [names.index(k) for k in keys]]

        op = 1.0 / (1.0 + np.exp(-col("opacity")[:, 0]))
        keep = op > min_alpha
        dev = torch.device("cuda")

        def gpu(a: np.ndarray):
            return torch.from_numpy(np.ascontiguousarray(a[keep], np.float32)).to(dev)

        q = col("rot_0", "rot_1", "rot_2", "rot_3")
        self.means = gpu(col("x", "y", "z"))
        self.quats = gpu(q / np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-12))
        self.scales = gpu(np.exp(col("scale_0", "scale_1", "scale_2")))
        self.opacities = gpu(op)
        self.colors = gpu(np.clip(0.5 + C0 * col("f_dc_0", "f_dc_1", "f_dc_2"), 0.0, 1.0))
        self.count = int(keep.sum())
        self.path = path

    def release(self) -> None:
        self.means = self.quats = self.scales = self.opacities = self.colors = None


def render(s: Splats, R: np.ndarray, pos: np.ndarray, f: float, W: int, H: int, eps2d: float = 0.3) -> np.ndarray:
    import torch
    from gsplat import rasterization

    view = np.eye(4, dtype=np.float32)
    view[:3, :3] = R
    view[:3, 3] = -R @ np.asarray(pos, np.float64)
    dev = s.means.device
    K = torch.tensor([[f, 0.0, W / 2], [0.0, f, H / 2], [0.0, 0.0, 1.0]], dtype=torch.float32, device=dev)
    with torch.no_grad():
        img, _, _ = rasterization(s.means, s.quats, s.scales, s.opacities, s.colors,
                                  torch.from_numpy(view).to(dev)[None], K[None], int(W), int(H), eps2d=eps2d)
        out = (img[0].clamp(0, 1) * 255 + 0.5).to(torch.uint8).cpu().numpy()
    return out
