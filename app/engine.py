from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

APP = Path(__file__).resolve().parent
ROOT = APP.parent
JOBS = ROOT / "app_jobs"
JOBS.mkdir(exist_ok=True)
PY = ROOT / "venv" / "Scripts" / "python.exe"
NO_WINDOW = 0x08000000
IDLE_RELEASE_S = 300

sys.path.insert(0, str(APP))
import hires
import lichtfeld
import pipeline
import render
import splat_render


def log(*a) -> None:
    try:
        print(time.strftime("%H:%M:%S"), *a, flush=True)
    except Exception:
        pass


def find_blender() -> Path | None:
    base = Path(r"C:\Program Files\Blender Foundation")
    if not base.exists():
        return None
    found = sorted(base.glob("Blender */blender.exe"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.name)])
    return found[-1] if found else None


BLENDER = find_blender()


def to_recycle_bin(path: Path) -> bool:
    from ctypes import wintypes

    class OP(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", ctypes.c_uint), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    op = OP(None, 3, str(path) + "\0", None, 0x40 | 0x10 | 0x4 | 0x400, False, None, None)
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not path.exists()


class GpuLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mu = threading.Lock()
        self.waiting = 0

    def __enter__(self):
        with self._mu:
            self.waiting += 1
        try:
            self._lock.acquire()
        finally:
            with self._mu:
                self.waiting -= 1
        splat_render.release_all(splat_render.BIG)
        return self

    def __exit__(self, *exc) -> None:
        self._lock.release()

    def try_acquire(self) -> bool:
        return self._lock.acquire(blocking=False)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


LOCK = threading.RLock()
ADD_LOCK = threading.Lock()
JOBLIST: dict[str, dict] = {}
GPU_Q: queue.Queue = queue.Queue()
CPU_Q: queue.Queue = queue.Queue()
HIRES_Q: queue.Queue = queue.Queue()
STATE = {"sharp_busy": False, "blender_busy": False, "gpu_job": None, "cpu_job": None, "hires_job": None,
         "last_sharp": 0.0}
PROCS: dict[str, subprocess.Popen] = {}
STOPPING = threading.Event()
SHARP = pipeline.Sharp()
GPU_LOCK = GpuLock()
OUTPUTS = ["photo.jpg", "thumb.jpg", "gaussians.ply", "depth.png", "video_color.mp4", "video_depth.mp4",
           "video_points.mp4", "scene.blend", "blender_preview.jpg", "gaussians_hires.ply", "video_color_hires.mp4"]
HIRES_OUT = ("gaussians_hires.ply", "video_color_hires.mp4")
HIRES_PROC = ":hires"
HIRES_FILES = ["gaussians_hires.ply", "video_color_hires.mp4", "lichtfeld_view_hires.ply"]
HIRES_TEMP = ["gaussians_hires.ply.tmp", "video_color_hires.lfs-raw.mp4", "video_color_hires.lfs-part.mp4",
              "video_color_hires.enc.mp4", "video_color_hires.camera_path.json", "lichtfeld_view_hires.ply.tmp"]
_listeners: list = []


def listen(fn) -> None:
    _listeners.append(fn)


def _notify(jid: str) -> None:
    for fn in list(_listeners):
        try:
            fn(jid)
        except Exception:
            pass


def jdir(jid: str) -> Path:
    return JOBS / jid


def rm(p: Path) -> None:
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


def wait_text(text: str) -> str:
    return "等顯示卡空出來（在算別張）" if GPU_LOCK.locked() else text


def gpu_busy() -> bool:
    return STATE["sharp_busy"] or STATE["blender_busy"]


def save_job(job: dict) -> None:
    d = jdir(job["id"])
    if not d.exists():
        return
    tmp = d / "job.json.tmp"
    tmp.write_text(json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    for i in range(10):
        try:
            os.replace(tmp, d / "job.json")
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    log("job.json 一直被鎖住，這次沒存到", job["id"])


def update(job: dict, **kw) -> None:
    with LOCK:
        job.update(kw)
        save_job(job)
    _notify(job["id"])


class Cancelled(Exception):
    pass


def check(job: dict) -> None:
    if job.get("_cancel"):
        raise Cancelled()


def summary(job: dict) -> dict:
    d = jdir(job["id"])
    outs = {}
    hdone = (job.get("hires") or {}).get("state") == "done"
    for name in OUTPUTS:
        p = d / name
        if (hdone or name not in HIRES_OUT) and p.exists():
            st = p.stat()
            outs[name] = {"size": st.st_size, "v": st.st_mtime_ns}
    s = {k: job.get(k) for k in ("id", "name", "created", "state", "stage", "text", "prog", "error", "photo",
                                 "f35_override", "sharp", "color", "times", "removing", "blender_note", "input", "hires")}
    s["outputs"] = outs
    s["hires_ok"] = hires_plan(job) is not None
    if job.get("media"):
        s["media"] = {**{k: job["media"][k] for k in ("W", "H", "zc", "vfov_deg", "photo_px")},
                      "n": len(job["media"]["cams"])}
    return s


def snapshot() -> list[dict]:
    with LOCK:
        return sorted((summary(j) for j in JOBLIST.values()), key=lambda j: j["created"], reverse=True)


def info() -> dict:
    return {"gpu_busy": gpu_busy(), "sharp_busy": STATE["sharp_busy"], "model_loaded": SHARP.loaded,
            "cpu_job": STATE["cpu_job"],
            "blender": BLENDER is not None, "lichtfeld": lichtfeld.find_exe() is not None, "queue": GPU_Q.qsize()}


def load_jobs() -> None:
    for t in JOBS.glob("upload-*"):
        rm(t)
    for d in sorted(JOBS.iterdir()):
        f = d / "job.json"
        if not (d.is_dir() and f.exists()):
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if job.get("removing"):
            if to_recycle_bin(d):
                log("上次沒移除完，這次移除了", d.name)
                continue
            job.pop("removing", None)
            if job.get("state") in ("queued", "running"):
                job.update(state="error", stage="error", text="出錯了", prog=None,
                           error="上次沒移除完：這張的檔案正被別的程式開著，關掉後再移除一次")
            save_job(job)
        JOBLIST[job["id"]] = job
        for name in ("video_color.lfs-raw.mp4", "video_color.lfs-part.mp4", "video_color.enc.mp4",
                     "video_depth.enc.mp4", "video_points.enc.mp4"):
            rm(d / name)
        if job.get("state") == "adding":
            for p in d.glob("input.part*"):
                rm(p)
            job.update(state="error", stage="error", text="出錯了", error="加入照片時被中斷了，請重新把照片拖進來", prog=None)
            save_job(job)
            continue
        if job.get("state") in ("done", "error"):
            rm(d / "pts.npz")
        if job.get("state") in ("queued", "running"):
            if job.get("media") and (d / "pts.npz").exists() and (d / "gaussians.ply").exists():
                job.update(state="running", stage="wait_cpu", text="等著做影片和 Blender 檔", prog=None, error=None)
                CPU_Q.put(job["id"])
            else:
                job.update(state="queued", stage="queued", text="排隊中", prog=None, error=None)
                GPU_Q.put(job["id"])
            save_job(job)
        for name in HIRES_TEMP:
            rm(d / name)
        for p in d.glob("*.del"):
            rm(p)
        shutil.rmtree(d / "frames_video_color_hires", ignore_errors=True)
        h = job.get("hires") or {}
        if h.get("state") in ("queued", "running"):
            if not h.get("cancel") and job.get("state") == "done" and (d / "gaussians.ply").exists():
                job["hires"] = {"state": "queued", "text": "排隊中（上次沒做完，重新開始）", "prog": None}
                HIRES_Q.put(job["id"])
            else:
                job["hires"] = None
            save_job(job)
        if (job.get("hires") or {}).get("state") != "done":
            for name in HIRES_FILES:
                rm(d / name)
        if job.get("state") == "done":
            if (d / "video_color.mp4").exists():
                if (job.get("color") or {}).get("state") != "done":
                    job["color"] = {"state": "done", "done": len((job.get("media") or {}).get("cams") or [])}
                    save_job(job)
            elif job.get("media") and (d / "gaussians.ply").exists():
                job["color"] = {"state": "pending", "done": 0}
                save_job(job)
                CPU_Q.put(("color", job["id"]))


def add_photo(src: Path) -> tuple[dict | None, str | None]:
    src = Path(src)
    ext = src.suffix.lower()
    if ext not in pipeline.PHOTO_EXTS:
        return None, f"不支援這種檔案（{ext or '沒有副檔名'}）"
    if not src.is_file():
        return None, "找不到這個檔案"
    with ADD_LOCK:
        jid = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        while (JOBS / jid).exists():
            jid += "x"
        d = jdir(jid)
        d.mkdir()
    job = {"id": jid, "name": src.name, "input": f"input{ext}", "created": time.time(), "state": "adding",
           "stage": "adding", "text": "加入中", "prog": None, "error": None, "photo": None,
           "f35_override": None, "sharp": None, "media": None, "color": {"state": "waiting", "done": 0}, "times": {}}
    try:
        save_job(job)
        part = d / f"input.part{ext}"
        shutil.copy2(src, part)
        os.replace(part, d / f"input{ext}")
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        return None, f"複製不了這個檔案：{e}"
    job.update(state="queued", stage="queued", text="排隊中")
    with LOCK:
        JOBLIST[jid] = job
        save_job(job)
    GPU_Q.put(jid)
    log("新照片", jid, src.name)
    _notify(jid)
    return job, None


def clear_outputs(job: dict) -> list[str]:
    d = jdir(job["id"])
    moved = []
    for name in ["gaussians.ply", "pts.npz", "depth.png", "video_color.mp4", "video_depth.mp4", "video_points.mp4",
                 "scene.blend", "scene.blend1", "blender_preview.jpg", "lichtfeld_view.ply",
                 "video_color.camera_path.json", "video_color.lfs-raw.mp4", "video_color.lfs-part.mp4",
                 *HIRES_FILES, *HIRES_TEMP]:
        p = d / name
        if not p.exists():
            continue
        try:
            os.replace(p, p.with_name(name + ".del"))
            moved.append(p)
        except OSError:
            for q in reversed(moved):
                try:
                    os.replace(q.with_name(q.name + ".del"), q)
                except OSError:
                    pass
            return [name]
    for p in moved:
        rm(p.with_name(p.name + ".del"))
    for fr in d.glob("frames_*"):
        shutil.rmtree(fr, ignore_errors=True)
    return []


def run_proc(job: dict, cmd: list, on_line, env=None) -> list[str]:
    p = subprocess.Popen([str(c) for c in cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         creationflags=NO_WINDOW, env=env, cwd=str(ROOT))
    PROCS[job["id"]] = p
    if job.get("_cancel"):
        p.kill()
    tail: list[str] = []
    try:
        for raw in p.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            tail = (tail + [line])[-40:]
            try:
                on_line(line)
            except Exception:
                pass
        p.wait()
    finally:
        PROCS.pop(job["id"], None)
    check(job)
    if p.returncode != 0:
        raise RuntimeError("\n".join(tail[-12:]) or f"結束代碼 {p.returncode}")
    return tail


def gpu_stage(job: dict) -> None:
    import torch

    d = jdir(job["id"])
    t0 = time.perf_counter()
    update(job, state="running", stage="photo", text="讀照片", prog=None, error=None)
    try:
        rgb, photo = pipeline.load_photo(d / job["input"])
    except Exception as e:
        raise RuntimeError(f"讀不了這個檔案（不是照片，或格式不支援）：{e}") from e
    pipeline.save_views(rgb, d)
    h, w = rgb.shape[:2]
    f35 = float(job.get("f35_override") or photo["f35"])
    f_px = pipeline.f_px_of(f35, w, h)
    update(job, photo=photo, text=wait_text("讀照片"))
    check(job)
    with GPU_LOCK:
        check(job)
        STATE["sharp_busy"] = True
        try:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            if not SHARP.loaded:
                update(job, stage="model", text="第一次要先載入 SHARP 模型（約 15 秒）")
                t = time.perf_counter()
                SHARP.load()
                log(f"模型讀好了 {time.perf_counter() - t:.0f}s")
            check(job)
            update(job, stage="sharp", text="算 3D（約 10 秒）", prog=None)
            t = time.perf_counter()
            g, dev = SHARP.predict(rgb, f_px)
            sharp_s = time.perf_counter() - t
        finally:
            STATE["sharp_busy"] = False
    STATE["last_sharp"] = time.time()
    check(job)
    update(job, stage="save", text="存 3D 檔")
    stats = pipeline.save_outputs(g, d, f_px, w, h)
    del g
    zc = pipeline.subject_depth(d, f_px, w, h)
    vfov = 2 * math.degrees(math.atan(h / 2 / f_px))
    s = min(720 / min(w, h), 1280 / max(w, h))
    W, H = 2 * round(w * s / 2), 2 * round(h * s / 2)
    p2, p98 = stats["depth_p2_p10_p50_p90_p98"][0], stats["depth_p2_p10_p50_p90_p98"][-1]
    media = {"W": W, "H": H, "photo_px": [w, h], "vfov_deg": round(vfov, 3), "zc": round(zc, 3),
             "edges": render.nice_edges(p2, p98), "cams": render.wobble_cams(zc, vfov)}
    times = dict(job.get("times") or {})
    times.update(sharp_s=round(sharp_s, 1), gpu_total_s=round(time.perf_counter() - t0, 1))
    update(job, sharp={"device": dev, "f35": f35, "f_px": round(f_px, 2), **stats}, media=media, times=times,
           stage="wait_cpu", text="等著做影片和 Blender 檔")
    log(f"3D 好了 {job['id']} {sharp_s:.0f}s {dev}")


def color_video(job: dict, ss: int = 2, ply: str = "gaussians.ply", out: str = "video_color.mp4",
                report: bool = True, chk=None) -> tuple[bool, str]:
    from PIL import Image

    if not splat_render.available():
        return False, splat_render.error() or "gsplat unavailable"
    d = jdir(job["id"])
    m = job["media"]
    W, H = m["W"], m["H"]
    fr = d / ("frames_color" if out == "video_color.mp4" else "frames_" + Path(out).stem)
    shutil.rmtree(fr, ignore_errors=True)
    fr.mkdir()
    s = splat_render.Splats(d / ply)
    try:
        n = len(m["cams"])
        for i, c in enumerate(m["cams"]):
            (chk or check)(job)
            R, pos, f = render.camera(c, H * ss)
            img = splat_render.render(s, R, pos, f, W * ss, H * ss)
            Image.fromarray(img).resize((W, H), Image.LANCZOS).save(fr / f"{i:03d}.jpg", quality=94)
            if report and i % 6 == 0:
                update(job, color={"state": "rendering", "done": i + 1, "by": "gsplat", "updated": time.time()})
        if report:
            update(job, color={"state": "encoding", "done": n, "by": "gsplat"})
        render.encode(fr, n, d / out)
    finally:
        s.release()
        shutil.rmtree(fr, ignore_errors=True)
        import torch

        torch.cuda.empty_cache()
    return True, ""


def make_color(job: dict, times: dict) -> dict:
    d = jdir(job["id"])
    m = job["media"]
    exe = lichtfeld.usable_exe()
    if exe:
        update(job, stage="lichtfeld", text=wait_text("LichtFeld 在算彩色影片"),
               color={"state": "rendering", "done": 0, "client": "lichtfeld", "updated": time.time()})

        def started(p: subprocess.Popen) -> None:
            PROCS[job["id"]] = p
            if job.get("_cancel"):
                p.kill()

        with GPU_LOCK:
            check(job)
            update(job, text="LichtFeld 在算彩色影片")
            t = time.perf_counter()
            STATE["blender_busy"] = True
            try:
                ok, tail = lichtfeld.render_video(exe, d / "gaussians.ply", m["cams"], d / "video_color.mp4",
                                                  m["W"], m["H"], on_start=started)
            finally:
                PROCS.pop(job["id"], None)
                STATE["blender_busy"] = False
        check(job)
        times["lichtfeld_s"] = round(time.perf_counter() - t, 1)
        if ok:
            return {"state": "done", "done": len(m["cams"]), "by": "lichtfeld"}
        log("LichtFeld 算影片失敗", job["id"], tail[-600:])
    update(job, stage="color", text=wait_text("用顯示卡算彩色影片"),
           color={"state": "rendering", "done": 0, "by": "gsplat", "updated": time.time()})
    with GPU_LOCK:
        check(job)
        update(job, text="用顯示卡算彩色影片")
        t = time.perf_counter()
        STATE["blender_busy"] = True
        try:
            ok, err = color_video(job)
        except Cancelled:
            raise
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {e}"
        finally:
            STATE["blender_busy"] = False
    times["color_s"] = round(time.perf_counter() - t, 1)
    if ok:
        return {"state": "done", "done": len(m["cams"]), "by": "gsplat"}
    log("彩色影片做不出來", job["id"], err)
    return {"state": "failed", "done": 0, "error": err[:300]}


def cpu_stage(job: dict) -> None:
    d = jdir(job["id"])
    t0 = time.perf_counter()
    labels = {"depthimg": "畫距離測繪圖", "depth": "距離測繪影片", "points": "點雲影片"}

    def on_media(line: str) -> None:
        parts = line.split()
        if len(parts) == 4 and parts[0] == "P":
            k, a, b = parts[1], int(parts[2]), int(parts[3])
            update(job, stage="media", text=f"{labels.get(k, k)} {a}/{b}" if b > 1 else labels.get(k, k), prog=a / b)

    update(job, state="running", stage="media", text="畫距離測繪圖", prog=0)
    run_proc(job, [PY, APP / "make_media.py", d, "depthimg", "depth", "points"], on_media)
    times = dict(job.get("times") or {})
    times["media_s"] = round(time.perf_counter() - t0, 1)
    update(job, times=times)

    if BLENDER is None:
        update(job, blender_note="這台電腦找不到 Blender，跳過 .blend")
    else:
        update(job, stage="blender", text=wait_text("轉成 Blender 檔"), prog=None)
        (ROOT / "blender" / "user").mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, BLENDER_USER_RESOURCES=str(ROOT / "blender" / "user"))

        def on_blend(line: str) -> None:
            if line.startswith("P saved"):
                STATE["blender_busy"] = True
                update(job, text="Blender 檔存好了，算一張預覽圖")

        try:
            with GPU_LOCK:
                check(job)
                update(job, text="轉成 Blender 檔")
                t = time.perf_counter()
                run_proc(job, [BLENDER, "--background", "--factory-startup", "--python-exit-code", 1,
                               "--python", APP / "blender_import.py",
                               "--", d, 1280, 16], on_blend, env=env)
        finally:
            STATE["blender_busy"] = False
        times["blender_s"] = round(time.perf_counter() - t, 1)
    color = dict(job.get("color") or {})
    vc = d / "video_color.mp4"
    if not (vc.exists() and vc.stat().st_mtime >= (d / "gaussians.ply").stat().st_mtime):
        rm(vc)
        color = make_color(job, times)
    rm(d / "pts.npz")
    update(job, state="done", stage="done", text="完成", prog=None, times=times, color=color)
    log(f"完成 {job['id']}")


def color_only(job: dict) -> None:
    times = dict(job.get("times") or {})
    color = make_color(job, times)
    update(job, stage="done", text="完成", times=times, color=color)


def hires_plan(job: dict) -> tuple[int, float] | None:
    px = (job.get("photo") or {}).get("orig_px")
    return hires.plan(*px) if px else None


def _hires_set(job: dict, **kw) -> None:
    with LOCK:
        h = dict(job.get("hires") or {})
        h.update(kw)
        update(job, hires=h)


def _hires_check(job: dict) -> None:
    if job.get("_cancel") or job.get("_hires_cancel") or STOPPING.is_set():
        raise Cancelled()


def _hires_video(job: dict) -> tuple[str | None, str]:
    d = jdir(job["id"])
    m = job["media"]
    err = ""
    if splat_render.available():
        with GPU_LOCK:
            _hires_check(job)
            STATE["blender_busy"] = True
            STATE["sharp_busy"] = True
            splat_render.release_all()
            try:
                ok, err = color_video(job, ply="gaussians_hires.ply", out="video_color_hires.mp4", report=False,
                                      chk=_hires_check)
            except Cancelled:
                raise
            except Exception as e:
                ok, err = False, f"{type(e).__name__}: {e}"
            finally:
                STATE["sharp_busy"] = False
                STATE["blender_busy"] = False
        _hires_check(job)
        if ok:
            return "gsplat", ""
        log("顯示卡算高精細影片失敗", job["id"], err[-600:])
    exe = lichtfeld.usable_exe()
    if exe is None:
        return None, err or "沒有可以算影片的工具"
    key = job["id"] + HIRES_PROC

    def started(p: subprocess.Popen) -> None:
        PROCS[key] = p
        if job.get("_cancel") or job.get("_hires_cancel"):
            p.kill()

    with GPU_LOCK:
        _hires_check(job)
        STATE["blender_busy"] = True
        STATE["sharp_busy"] = True
        splat_render.release_all()
        try:
            ok, tail = lichtfeld.render_video(exe, d / "gaussians_hires.ply", m["cams"], d / "video_color_hires.mp4",
                                              m["W"], m["H"], on_start=started)
        finally:
            PROCS.pop(key, None)
            STATE["sharp_busy"] = False
            STATE["blender_busy"] = False
    _hires_check(job)
    return ("lichtfeld", "") if ok else (None, (err + "\n" + tail).strip())


def _hires_yield(job: dict) -> None:
    if not (GPU_LOCK.waiting or not GPU_Q.empty()):
        return
    STATE["sharp_busy"] = False
    t = time.time()
    while GPU_LOCK.waiting and time.time() - t < 3:
        time.sleep(0.02)
    while True:
        try:
            nid = GPU_Q.get_nowait()
        except queue.Empty:
            break
        _run_gpu_job(nid)
    STATE["gpu_job"] = job["id"]
    _hires_check(job)


def hires_stage(job: dict) -> None:
    import torch

    d = jdir(job["id"])
    t0 = time.perf_counter()
    _hires_check(job)
    _hires_set(job, state="running", text="讀原始照片", prog=0.01, error=None, note=None, cancel=None)
    rgb, photo = pipeline.load_photo(d / job["input"], long_side=None)
    H, W = rgb.shape[:2]
    pl = hires.plan(W, H)
    if pl is None:
        raise RuntimeError("這張照片太小，高精細沒有幫助")
    f35 = float((job.get("sharp") or {}).get("f35") or job.get("f35_override") or photo["f35"])
    cam = {"f": pipeline.f_px_of(f35, W, H), "cx": W / 2, "cy": H / 2, "w": W, "h": H}
    bxs = hires.boxes(W, H, *pl)
    times = {}
    recs = []
    t = time.perf_counter()
    try:
        for k, box in enumerate(bxs):
            _hires_check(job)
            text = f"分塊算 3D：第 {k + 1}/{len(bxs)} 塊"
            _hires_set(job, text=wait_text(text), prog=0.03 + 0.32 * k / len(bxs), grid=pl[0])
            tin = hires.tile_input(rgb, box)
            with GPU_LOCK:
                _hires_check(job)
                STATE["sharp_busy"] = True
                splat_render.release_all()
                torch.cuda.empty_cache()
                if not SHARP.loaded:
                    _hires_set(job, text="載入 SHARP 模型")
                    SHARP.load()
                _hires_set(job, text=text)
                x0, y0, x1, y1 = box
                g, _ = SHARP.predict(tin, cam["f"], size=(x1 - x0, y1 - y0), center=(cam["cx"] - x0, cam["cy"] - y0))
                STATE["last_sharp"] = time.time()
            recs.append({"box": box, **hires.gaussians(g)})
            del g, tin
            _hires_yield(job)
    finally:
        STATE["sharp_busy"] = False
    times["tiles_s"] = round(time.perf_counter() - t, 1)
    _hires_check(job)
    t = time.perf_counter()
    base = hires.base_grid(d / "gaussians.ply")

    def on_tile(k: int) -> None:
        _hires_check(job)
        _hires_set(job, text=f"對齊、拼接：第 {k + 1}/{len(recs)} 塊", prog=0.35 + 0.15 * k / len(recs))

    merged = hires.merge(recs, base, cam, on_tile)
    del recs, base
    times["merge_s"] = round(time.perf_counter() - t, 1)
    _hires_yield(job)
    note = None
    t = time.perf_counter()
    fitter = None
    try:
        if not splat_render.available():
            raise RuntimeError(splat_render.error() or "gsplat unavailable")
        fitter = hires.Fitter(merged, rgb, cam)
        n = fitter.iters

        def fit_text() -> str:
            return f"照原照片調顏色 {round(100 * fitter.done / n)}%"

        while fitter.done < n:
            _hires_set(job, text=wait_text(fit_text()), prog=0.5 + 0.43 * fitter.done / n)
            with GPU_LOCK:
                _hires_check(job)
                STATE["sharp_busy"] = "fit"
                splat_render.release_all(splat_render.BIG)
                fitter.to("cuda")
                _hires_set(job, text=fit_text())
                while fitter.done < n:
                    fitter.step()
                    i = fitter.done
                    if i % 75 == 0:
                        _hires_set(job, text=fit_text(), prog=0.5 + 0.43 * i / n)
                    if i % 25 == 0:
                        _hires_check(job)
                        if GPU_LOCK.waiting or not GPU_Q.empty():
                            break
                if fitter.done < n:
                    fitter.to("cpu")
                else:
                    final = fitter.result()
                STATE["sharp_busy"] = False
            if fitter.done < n:
                _hires_yield(job)
    except Cancelled:
        raise
    except Exception as e:
        log("高精細調顏色失敗，改用沒調的版本", job["id"], f"{type(e).__name__}: {e}")
        note = "這次沒有照原照片調顏色（顯示卡記憶體不夠或出錯）"
        final = {k: v for k, v in merged.items() if k != "fit"}
    finally:
        STATE["sharp_busy"] = False
        fitter = None
        torch.cuda.empty_cache()
    times["fit_s"] = round(time.perf_counter() - t, 1)
    del merged, rgb
    _hires_check(job)
    _hires_set(job, text="存高精細 3D 檔", prog=0.94)
    n = hires.write_ply(d / "gaussians_hires.ply", final)
    del final
    _hires_yield(job)
    _hires_set(job, text=wait_text("算高精細彩色影片"), prog=0.96)
    t = time.perf_counter()
    by, err = _hires_video(job)
    times["video_s"] = round(time.perf_counter() - t, 1)
    _hires_check(job)
    if by is None:
        note = (note + "；" if note else "") + "高精細彩色影片沒做出來"
        log("高精細彩色影片沒做出來", job["id"], err[:300])
    times["total_s"] = round(time.perf_counter() - t0, 1)
    _hires_set(job, state="done", text="完成", prog=None, gaussians=n, grid=pl[0], times=times, video_by=by,
               note=note, at=time.time())
    log(f"高精細完成 {job['id']} {n} 顆 {times['total_s']}s")


def run_hires(jid: str) -> None:
    job = JOBLIST.get(jid)
    if job is None or (job.get("hires") or {}).get("state") != "queued" or job.get("_cancel"):
        return
    STATE["gpu_job"] = jid
    STATE["hires_job"] = jid
    try:
        hires_stage(job)
    except Cancelled:
        if STOPPING.is_set() and not (job.get("_cancel") or job.get("_hires_cancel")):
            return
        if job.get("_cancel"):
            update(job, hires=None)
            if finish_cancel(job):
                clear_hires_files(job)
        else:
            clear_hires_files(job)
            update(job, hires=None)
    except Exception as e:
        clear_hires_files(job)
        log("高精細出錯", jid, traceback.format_exc())
        update(job, hires={"state": "failed", "text": "沒做出來", "error": str(e)[:400], "prog": None})
    finally:
        job.pop("_hires_cancel", None)
        STATE["gpu_job"] = None
        STATE["hires_job"] = None
        STATE["sharp_busy"] = False
        STATE["last_sharp"] = time.time()
        if job.get("_remove") and not STOPPING.is_set():
            finish_cancel(job)
        import gc

        gc.collect()
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:
            pass


def _stage_files(d: Path, names: list[str]) -> tuple[list[tuple[Path, Path]], str | None]:
    moved = []
    for name in names:
        p = d / name
        if not p.exists():
            continue
        q = p.with_name(name + ".del")
        for i in range(5):
            try:
                os.replace(p, q)
                moved.append((p, q))
                break
            except OSError:
                if i < 4:
                    time.sleep(0.1)
                    continue
                for a, b in reversed(moved):
                    try:
                        os.replace(b, a)
                    except OSError:
                        pass
                return [], name
    return moved, None


def clear_hires_files(job: dict) -> str | None:
    d = jdir(job["id"])
    moved, stuck = _stage_files(d, HIRES_FILES + HIRES_TEMP)
    if stuck:
        return stuck
    for p, q in moved:
        rm(q)
    shutil.rmtree(d / "frames_video_color_hires", ignore_errors=True)
    return None


def request_hires(jid: str) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return "沒有這張"
    if job.get("state") != "done" or not (jdir(jid) / "gaussians.ply").exists():
        return "要等這張算完才能做高精細版"
    if (job.get("hires") or {}).get("state") in ("queued", "running"):
        return "高精細版已經在排了"
    if busy(job):
        return "還在做影片，等它做完再按"
    if hires_plan(job) is None:
        return "這張照片太小，高精細沒有幫助"
    stuck = clear_hires_files(job)
    if stuck:
        return f"有檔案正被別的程式開著（{stuck}），關掉後再按"
    job.pop("_hires_cancel", None)
    update(job, hires={"state": "queued", "text": "排隊中", "prog": None})
    HIRES_Q.put(jid)
    return None


def cancel_hires(jid: str) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return None
    h = job.get("hires") or {}
    if h.get("state") not in ("queued", "running"):
        return None
    with LOCK:
        job["_hires_cancel"] = True
        if h.get("state") == "queued" and STATE["hires_job"] != jid:
            update(job, hires=None)
            return None
    p = PROCS.get(jid + HIRES_PROC)
    if p:
        try:
            p.kill()
        except OSError:
            pass
    _hires_set(job, text="取消中…", cancel=True)
    return None


def drop_hires(jid: str) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return "沒有這張"
    if (job.get("hires") or {}).get("state") in ("queued", "running"):
        return "高精細版還在做，先取消"
    d = jdir(jid)
    with lichtfeld._VIEW_LOCK:
        moved, stuck = _stage_files(d, HIRES_FILES)
        if stuck:
            return f"{stuck} 正被別的程式開著，關掉後再刪"
        for p, q in moved:
            try:
                os.replace(q, p)
            except OSError:
                pass
        failed = [p.name for p, q in moved if not to_recycle_bin(p)]
        if (d / "gaussians_hires.ply").exists():
            return f"{failed[0]} 刪不掉，關掉開著它的程式後再刪一次" if failed else None
        for name in HIRES_FILES:
            rm(d / name)
            rm(d / (name + ".del"))
        update(job, hires=None)
    return None


def finish_cancel(job: dict) -> str | None:
    with LOCK:
        if not job.get("_remove") or job.get("_finishing"):
            return None
        job["_finishing"] = True
    try:
        return _finish_remove(job)
    finally:
        job.pop("_finishing", None)


def _finish_remove(job: dict) -> str | None:
    jid = job["id"]
    if not jdir(jid).exists() or to_recycle_bin(jdir(jid)):
        with LOCK:
            JOBLIST.pop(jid, None)
        log("已移除", jid)
        _notify(jid)
        return None
    msg = "移除不了：這張的檔案正被別的程式開著（例如 Blender 或 LichtFeld），關掉後再移除一次"
    with LOCK:
        for k in ("_cancel", "_remove", "removing"):
            job.pop(k, None)
        back = job.pop("_hires_back", None)
        if job.get("state") in ("queued", "running"):
            job.update(state="error", text="出錯了", error=msg, prog=None)
        elif back and job.get("hires") is None:
            job["hires"] = {**back, "state": "queued", "text": "排隊中", "prog": None}
            HIRES_Q.put(jid)
        save_job(job)
    log("移除失敗", jid)
    _notify(jid)
    return msg


def _run_gpu_job(jid: str) -> None:
    job = JOBLIST.get(jid)
    if job is None or job.get("_cancel") or job.get("state") != "queued":
        if job is not None and job.get("_cancel"):
            finish_cancel(job)
        return
    STATE["gpu_job"] = jid
    try:
        gpu_stage(job)
        CPU_Q.put(jid)
    except Cancelled:
        finish_cancel(job)
    except Exception as e:
        log("出錯", jid, traceback.format_exc())
        update(job, state="error", text="出錯了", error=str(e)[:600], prog=None)
        if job.get("_remove"):
            finish_cancel(job)
    finally:
        STATE["gpu_job"] = None
        STATE["last_sharp"] = time.time()


def _gpu_once() -> None:
    try:
        jid = GPU_Q.get(timeout=2)
    except queue.Empty:
        try:
            hid = HIRES_Q.get_nowait()
        except queue.Empty:
            if (SHARP.loaded and time.time() - STATE["last_sharp"] > IDLE_RELEASE_S and GPU_Q.empty()
                    and HIRES_Q.empty()):
                SHARP.release()
                log("模型閒置太久，先放掉")
            return
        run_hires(hid)
        return
    _run_gpu_job(jid)


def gpu_worker() -> None:
    while True:
        try:
            _gpu_once()
        except Exception:
            log("出錯", traceback.format_exc())
            time.sleep(1)


def _cpu_once() -> None:
    item = CPU_Q.get()
    only_color = isinstance(item, tuple)
    jid = item[1] if only_color else item
    job = JOBLIST.get(jid)
    if job is None:
        return
    if job.get("_cancel"):
        finish_cancel(job)
        return
    STATE["cpu_job"] = jid
    try:
        if only_color:
            color_only(job)
        else:
            cpu_stage(job)
    except Cancelled:
        finish_cancel(job)
    except Exception as e:
        log("出錯", jid, traceback.format_exc())
        if only_color:
            update(job, color={"state": "failed", "done": 0, "error": str(e)[:300]})
        else:
            update(job, state="error", text="出錯了", error=str(e)[:600], prog=None)
    finally:
        STATE["cpu_job"] = None
    if job.get("_remove") and not STOPPING.is_set():
        finish_cancel(job)


def cpu_worker() -> None:
    while True:
        try:
            _cpu_once()
        except Exception:
            log("出錯", traceback.format_exc())
            time.sleep(1)


def rerun(jid: str, f35: float | None) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return "沒有這張"
    if (job.get("hires") or {}).get("state") in ("queued", "running"):
        return "高精細版還在做，等它做完（或先取消）再重算"
    if busy(job):
        return "還在算，等它算完再重算"
    if f35 is not None and not (4 <= f35 <= 2000):
        return "等效焦距要在 4～2000 mm 之間"
    stuck = clear_outputs(job)
    if stuck:
        return f"有檔案正被別的程式開著（{stuck[0]}），關掉後再重算"
    update(job, f35_override=f35, state="queued", stage="queued", text="排隊中", error=None, prog=None,
           sharp=None, media=None, color={"state": "waiting", "done": 0}, hires=None)
    GPU_Q.put(jid)
    return None


def busy(job: dict) -> bool:
    return (job.get("state") in ("queued", "running", "adding") or STATE["cpu_job"] == job["id"]
            or STATE["gpu_job"] == job["id"] or STATE["hires_job"] == job["id"]
            or (job.get("color") or {}).get("state") in ("rendering", "encoding", "pending")
            or (job.get("hires") or {}).get("state") in ("queued", "running"))


def remove(jid: str) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return None
    with LOCK:
        job.update(_cancel=True, _remove=True, removing=True)
        h = job.get("hires") or {}
        if h.get("state") in ("queued", "running"):
            if STATE["hires_job"] != jid:
                job["_hires_back"] = h
                job["hires"] = None
            else:
                job["hires"] = {**h, "cancel": True}
        later = (job.get("state") in ("queued", "running") or STATE["cpu_job"] == jid or STATE["gpu_job"] == jid
                 or STATE["hires_job"] == jid)
        if later:
            save_job(job)
    _notify(jid)
    if later:
        for key in (jid, jid + HIRES_PROC):
            p = PROCS.get(key)
            if p:
                try:
                    p.kill()
                except OSError:
                    pass
        return None
    return finish_cancel(job)


def open_with(jid: str, what: str) -> str | None:
    job = JOBLIST.get(jid)
    if job is None:
        return "沒有這張"
    d = jdir(jid)
    if what == "blender":
        if not (BLENDER and (d / "scene.blend").exists()):
            return "還沒有 Blender 檔"
        subprocess.Popen([str(BLENDER), str(d / "scene.blend")], cwd=str(BLENDER.parent))
    elif what in ("lichtfeld", "lichtfeld_hires"):
        ply = d / ("gaussians_hires.ply" if what == "lichtfeld_hires" else "gaussians.ply")
        if what == "lichtfeld_hires" and (job.get("hires") or {}).get("state") != "done":
            return "高精細版還沒做好"
        if not ply.exists():
            return "還沒有 3D 檔"
        exe = lichtfeld.usable_exe()
        if exe is None:
            return "LichtFeld 開不起來"
        if gpu_busy():
            return "顯示卡正在算別張，等它算完再開"
        if not lichtfeld.open_viewer(exe, ply):
            return "LichtFeld 開不起來"
    elif what == "folder":
        os.startfile(str(d))
    elif what == "photo":
        os.startfile(str(d / job["input"]))
    else:
        return "打不開"
    return None


def busy_count() -> int:
    with LOCK:
        return sum(1 for j in JOBLIST.values() if j.get("state") in ("queued", "running")
                   or (j.get("hires") or {}).get("state") in ("queued", "running"))


def stop_all() -> None:
    STOPPING.set()
    for p in list(PROCS.values()):
        try:
            p.kill()
        except OSError:
            pass


_started = False


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    k32 = ctypes.windll.kernel32
    k32.SetErrorMode(k32.GetErrorMode() | 0x0001 | 0x0002 | 0x8000)
    load_jobs()
    for target in (gpu_worker, cpu_worker):
        threading.Thread(target=target, daemon=True).start()
