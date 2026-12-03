from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

CANDIDATES = [
    Path(r"C:\lfs\LichtFeld-Studio\build-windows-release\LichtFeld-Studio.exe"),
    Path(__file__).resolve().parent.parent / "lichtfeld" / "LichtFeld-Studio.exe",
]
NO_WINDOW = 0x08000000
SENSOR_H = 24.0
FOCAL_RANGE = (10.0, 200.0)
FLIP = np.diag([1.0, -1.0, -1.0])
HOME_EYE = np.array([-5.657, 3.0, -5.657])
ANSI = re.compile(r"\x1b\[[0-9;]*m")


_PROBED: dict[str, tuple[int, int]] = {}
_VIEW_LOCK = threading.Lock()
_OPENED: dict[str, float] = {}


def find_exe() -> Path | None:
    for p in CANDIDATES:
        if p.exists() and (p.parent / "lfs_core.dll").exists():
            return p
    return None


def usable_exe() -> Path | None:
    p = find_exe()
    if p is None:
        return None
    try:
        st = p.stat()
        key = (st.st_mtime_ns, st.st_size)
        if _PROBED.get(str(p)) == key:
            return p
        r = subprocess.run([str(p), "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                           creationflags=NO_WINDOW, cwd=str(p.parent))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    _PROBED[str(p)] = key
    return p


def _rm(p: Path) -> None:
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


def focal_mm(vfov_deg: float) -> float:
    return SENSOR_H / (2 * math.tan(math.radians(vfov_deg) / 2))


def _quat_wxyz(R: np.ndarray) -> list[float]:
    m = R
    tr = m[0, 0] + m[1, 1] + m[2, 2]
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        w, x, y, z = 0.25 * s, (m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        w, x, y, z = (m[2, 1] - m[1, 2]) / s, 0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        w, x, y, z = (m[0, 2] - m[2, 0]) / s, (m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        w, x, y, z = (m[1, 0] - m[0, 1]) / s, (m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s
    q = np.array([w, x, y, z])
    q /= np.linalg.norm(q)
    return [float(v) for v in q]


def _quat_mul(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    aw, ax, ay, az = a
    bw, bx, by, bz = b.T
    return np.stack([aw * bw - ax * bx - ay * by - az * bz, aw * bx + ax * bw + ay * bz - az * by,
                     aw * by - ax * bz + ay * bw + az * bx, aw * bz + ax * by - ay * bx + az * bw], 1)


def _look_at(eye: np.ndarray, target: np.ndarray, up: np.ndarray) -> np.ndarray:
    f = target - eye
    f = f / np.linalg.norm(f)
    r = np.cross(f, up)
    r /= np.linalg.norm(r)
    return np.stack([r, np.cross(-f, r), -f], 1)


def keyframe(cam: dict, t: float) -> dict:
    p = FLIP @ np.array(cam["pos"], float)
    R = _look_at(p, FLIP @ np.array(cam["look"], float), FLIP @ np.array(cam["up"], float))
    return {"time": float(t), "position": [float(v) for v in p], "rotation": _quat_wxyz(R),
            "focal_length_mm": focal_mm(cam["vfov_deg"]), "easing": 0}


def camera_path(cams: list[dict], fps: float = 24.0) -> dict:
    return {"version": 4, "clip_duration": len(cams) / fps,
            "keyframes": [keyframe(c, i / fps) for i, c in enumerate(cams)]}


def _ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def _run(cmd: list[str], cwd: Path, timeout: float, on_start=None) -> tuple[bool, str]:
    try:
        p = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    except OSError as e:
        return False, f"cannot start {Path(cmd[0]).name}: {e}"
    if on_start:
        on_start(p)
    try:
        so, se = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        so, se = p.communicate()
        se = (se or b"") + b"\ntimeout"
    text = (se or b"").decode("utf-8", "replace")[:400] + "\n" + (so or b"").decode("utf-8", "replace")[-1100:]
    return p.returncode == 0, ANSI.sub("", text).replace("\r\n", "\n").strip()


def render_video(exe: Path, ply: Path, cams: list[dict], out: Path, W: int, H: int, fps: int = 24, ss: int = 2,
                 on_start=None) -> tuple[bool, str]:
    focals = [focal_mm(c["vfov_deg"]) for c in cams]
    if not all(FOCAL_RANGE[0] <= f <= FOCAL_RANGE[1] for f in focals):
        return False, f"focal {min(focals):.1f}-{max(focals):.1f} mm is outside LichtFeld's 10-200 mm"
    fps, W, H = int(fps), int(W), int(H)
    ffmpeg = _ffmpeg() if ss > 1 else None
    ss = ss if ffmpeg else 1
    path = out.with_suffix(".camera_path.json")
    path.write_text(json.dumps(camera_path(cams, fps)), encoding="utf-8")
    raw, part = out.with_name(out.stem + ".lfs-raw.mp4"), out.with_name(out.stem + ".lfs-part.mp4")
    _rm(raw)
    _rm(part)
    timeout = 120 + 2 * len(cams)
    ok, log = _run([str(exe), "--render-camera-path", str(path), "--render-load", str(ply), "--render-output", str(raw),
                    "--render-width", str(W * ss), "--render-height", str(H * ss), "--render-fps", str(fps),
                    "--render-crf", "12" if ss > 1 else "18"], exe.parent, timeout, on_start)
    ok = ok and raw.exists() and raw.stat().st_size > 0
    src = raw
    if ok and ss > 1:
        ok, log2 = _run([ffmpeg, "-v", "error", "-y", "-i", str(raw),
                         "-vf", f"scale={W}:{H}:flags=lanczos,format=yuv420p", "-colorspace", "smpte170m",
                         "-color_range", "tv", "-c:v", "libx264", "-crf", "18", "-movflags", "+faststart", str(part)],
                        out.parent, timeout, on_start)
        log = (log + "\n" + log2).strip()
        ok = ok and part.exists() and part.stat().st_size > 0
        src = part
    if ok:
        try:
            os.replace(src, out)
        except OSError as e:
            ok, log = False, f"{log}\ncannot move the video into place: {e}"
    _rm(raw)
    _rm(part)
    return ok, log


def viewer_ply(ply: Path) -> Path:
    out = ply.with_name("lichtfeld_view" + ply.stem[len("gaussians"):] + ".ply")
    if out.exists() and out.stat().st_mtime >= ply.stat().st_mtime:
        return out
    raw = ply.read_bytes()
    end = raw.index(b"end_header\n") + len(b"end_header\n")
    head = raw[:end].decode("ascii").splitlines()
    props = [ln.split() for ln in head if ln.startswith("property")]
    if any(p[1] not in ("float", "float32") for p in props):
        raise ValueError("not an all-float32 splat")
    names = [p[-1] for p in props]
    n = int(next(ln for ln in head if ln.startswith("element vertex")).split()[2])
    v = np.frombuffer(raw, "<f4", count=n * len(names), offset=end).reshape(n, len(names)).copy()
    M = FLIP @ _look_at(HOME_EYE, np.zeros(3), np.array([0.0, 1.0, 0.0])) @ FLIP
    xyz = [names.index(k) for k in ("x", "y", "z")]
    rot = [names.index(f"rot_{i}") for i in range(4)]
    v[:, xyz] = v[:, xyz].astype(np.float64) @ M.T + FLIP @ HOME_EYE
    v[:, rot] = _quat_mul(np.array(_quat_wxyz(M)), v[:, rot].astype(np.float64))
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_bytes(raw[:end] + v.tobytes() + raw[end + v.nbytes:])
    try:
        os.replace(tmp, out)
    except OSError:
        _rm(tmp)
        raise
    return out


def open_viewer(exe: Path, ply: Path) -> bool:
    with _VIEW_LOCK:
        if not ply.exists():
            return False
        now = time.monotonic()
        if now - _OPENED.get(str(ply), -1e9) < 8:
            return True
        try:
            target = viewer_ply(ply)
        except (OSError, ValueError, StopIteration):
            target = ply
        try:
            subprocess.Popen([str(exe), "-v", str(target)], cwd=str(exe.parent), creationflags=NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return False
        _OPENED[str(ply)] = now
        return True
