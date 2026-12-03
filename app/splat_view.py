from __future__ import annotations

import math
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QWidget

import engine
import render
import splat_render

UP = np.array([0.0, -1.0, 0.0])
H1 = np.array([1.0, 0.0, 0.0])
H2 = np.array([0.0, 0.0, -1.0])


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n > 1e-12 else v


class _Bridge(QObject):
    frame = Signal(object, object)
    status = Signal(str)


class SplatView(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMouseTracking(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._bridge = _Bridge()
        self._bridge.frame.connect(self._on_frame)
        self._bridge.status.connect(self._on_status)
        self.status_changed = self._bridge.status
        self._img: QImage | None = None
        self._img_key = None
        self._job = None
        self._target = np.array([0.0, 0.0, 1.0])
        self._r = 1.0
        self._theta = 0.0
        self._phi = math.pi / 2
        self._zc = 1.0
        self._fly = None
        self._drag = None
        self._last_move = 0.0
        self._cond = threading.Condition()
        self._want = None
        self._seq = 0
        self._alive = True
        self._loaded_key = None
        self._splats = None
        self._fast = None
        self._busy_retry = QTimer(self)
        self._busy_retry.setInterval(600)
        self._busy_retry.timeout.connect(self.request)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(160)
        self._idle.timeout.connect(lambda: self.request(final=True))
        self._anim = QTimer(self)
        self._anim.setInterval(16)
        self._anim.timeout.connect(self._step_fly)
        threading.Thread(target=self._loop, daemon=True).start()

    def shutdown(self) -> None:
        with self._cond:
            self._alive = False
            self._cond.notify_all()

    def set_job(self, job: dict | None, name: str = "gaussians.ply") -> None:
        if job is None or not job.get("media") or name not in job.get("outputs", {}):
            self._job = None
            self._img = None
            self._fly = None
            self._anim.stop()
            with self._cond:
                self._want = {"unload": True, "seq": self._next_seq()}
                self._cond.notify_all()
            self.update()
            return
        key = (job["id"], name, job["outputs"][name]["v"])
        if self._job is not None and self._job["key"] == key:
            self._job["media"] = job["media"]
            return
        m = job["media"]
        same = self._job is not None and self._job["id"] == job["id"] and float(m["zc"]) == self._zc
        self._job = {"key": key, "id": job["id"], "media": m, "path": engine.jdir(job["id"]) / name}
        if not same:
            self._zc = float(m["zc"])
            self._target = np.array([0.0, 0.0, self._zc])
            self._r = self._zc
            self._theta = 0.0
            self._phi = math.pi / 2
            self._fly = None
            self._anim.stop()
        self._img = None
        self.request(final=True)
        self.update()

    def has_job(self) -> bool:
        return self._job is not None

    def go_to(self, pos: tuple[float, float, float]) -> None:
        if self._job is None:
            return
        tgt = np.array([0.0, 0.0, self._zc])
        self._fly = {"t0": time.perf_counter(), "p0": self._pos(), "t_from": self._target.copy(),
                     "p1": np.array(pos, float), "t_to": tgt}
        self._anim.start()

    def _step_fly(self) -> None:
        f = self._fly
        if f is None:
            self._anim.stop()
            return
        k = min(1.0, (time.perf_counter() - f["t0"]) / 0.85)
        e = 2 * k * k if k < 0.5 else 1 - (-2 * k + 2) ** 2 / 2
        p = f["p0"] + (f["p1"] - f["p0"]) * e
        t = f["t_from"] + (f["t_to"] - f["t_from"]) * e
        self._set_pose(p, t)
        if k >= 1:
            self._fly = None
            self._anim.stop()
            self.request(final=True)
        else:
            self.request(final=False)

    def _pos(self) -> np.ndarray:
        d = math.cos(self._phi) * UP + math.sin(self._phi) * (math.cos(self._theta) * H2 + math.sin(self._theta) * H1)
        return self._target + self._r * d

    def _set_pose(self, pos: np.ndarray, target: np.ndarray) -> None:
        off = pos - target
        r = float(np.linalg.norm(off))
        if r < 1e-6:
            off, r = H2 * 1e-3, 1e-3
        d = off / r
        self._r = r
        self._target = target
        self._phi = math.acos(max(-1.0, min(1.0, float(d @ UP))))
        self._theta = math.atan2(float(d @ H1), float(d @ H2))

    def _vfov(self, W: int, H: int) -> float:
        m = self._job["media"]
        w, h = m["photo_px"]
        a, pa, v = W / max(1, H), w / h, math.radians(m["vfov_deg"])
        if a >= pa:
            return m["vfov_deg"]
        return math.degrees(2 * math.atan(math.tan(v / 2) * pa / a))

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def request(self, final: bool = True) -> None:
        if self._job is None or not self.isVisible():
            return
        dpr = self.devicePixelRatioF()
        W, H = max(16, self.width()), max(16, self.height())
        q = min(dpr, math.sqrt(1.6e6 / (W * H)))
        if not final:
            q *= 0.55
        rw, rh = max(16, int(W * q)), max(16, int(H * q))
        cam = {"pos": self._pos().tolist(), "look": self._target.tolist(), "up": UP.tolist(), "vfov_deg": self._vfov(W, H)}
        with self._cond:
            self._want = {"job": dict(self._job), "cam": cam, "W": rw, "H": rh, "final": final, "seq": self._next_seq()}
            self._cond.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while self._alive and self._want is None:
                    self._cond.wait()
                if not self._alive:
                    return
                want, self._want = self._want, None
            try:
                self._render(want)
            except Exception as e:
                self._bridge.status.emit(f"error:{type(e).__name__}: {e}")

    def _render(self, want: dict) -> None:
        if want.get("unload"):
            self._drop()
            return
        job = want["job"]
        if any(s is not None and s.released for s in (self._splats, self._fast)):
            self._drop()
        if not splat_render.available():
            self._bridge.status.emit("unavailable:" + (splat_render.error() or ""))
            return
        gpu = engine.STATE["sharp_busy"]
        big = job["path"].name != "gaussians.ply"
        quick = big and self._loaded_key == job["key"] and self._fast is not None and not want["final"]
        if not big or quick:
            if gpu and gpu != "fit":
                self._bridge.status.emit("busy")
                return
            self._draw(job, want)
            return
        if gpu or not engine.GPU_LOCK.try_acquire():
            self._bridge.status.emit("busy")
            return
        try:
            self._draw(job, want)
        finally:
            engine.GPU_LOCK.release()

    def _draw(self, job: dict, want: dict) -> None:
        if self._loaded_key != job["key"]:
            self._drop()
            self._bridge.status.emit("loading")
            self._splats = splat_render.Splats(job["path"])
            fast = job["path"].with_name("gaussians.ply")
            if job["path"].name != fast.name and fast.exists():
                self._fast = splat_render.Splats(fast)
            self._loaded_key = job["key"]
        R, pos, f = render.camera(want["cam"], want["H"])
        s = self._fast if self._fast is not None and not want["final"] else self._splats
        try:
            img = splat_render.render(s, R, pos, f, want["W"], want["H"])
        except splat_render.Released:
            self._drop()
            self._bridge.status.emit("busy")
            return
        self._bridge.frame.emit(img, (job["key"], want["seq"], want["final"]))
        self._bridge.status.emit("ok")

    def _drop(self) -> None:
        if self._fast is not None:
            self._fast.release()
            self._fast = None
        if self._splats is not None:
            self._splats.release()
            self._splats = None
            self._loaded_key = None
            try:
                import torch

                torch.cuda.empty_cache()
            except Exception:
                pass

    def _on_frame(self, img: np.ndarray, meta) -> None:
        key, seq, final = meta
        if self._job is None or key != self._job["key"]:
            return
        h, w = img.shape[:2]
        self._img = QImage(img.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()
        self.update()

    def _on_status(self, s: str) -> None:
        if s == "busy":
            if not self._busy_retry.isActive():
                self._busy_retry.start()
        else:
            self._busy_retry.stop()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0))
        if self._img is not None:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawImage(self.rect(), self._img)
        p.end()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.request(final=True)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.request(final=True)

    def mousePressEvent(self, e) -> None:
        if self._job is None:
            return
        self._fly = None
        self._anim.stop()
        self._drag = (e.button(), e.position())
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, e) -> None:
        if self._drag is None or self._job is None:
            return
        btn, last = self._drag
        cur = e.position()
        dx, dy = cur.x() - last.x(), cur.y() - last.y()
        self._drag = (btn, QPointF(cur))
        if btn == Qt.MouseButton.LeftButton:
            k = 2 * math.pi / max(200, self.height())
            self._theta -= dx * k
            self._phi = min(math.pi - 0.05, max(0.05, self._phi - dy * k))
        else:
            R, _, _ = render.camera({"pos": self._pos().tolist(), "look": self._target.tolist(), "up": UP.tolist(),
                                     "vfov_deg": self._vfov(self.width(), self.height())}, self.height())
            s = 2 * self._r * math.tan(math.radians(self._vfov(self.width(), self.height())) / 2) / max(1, self.height())
            self._target = self._target - dx * s * R[0] - dy * s * R[1]
        self.request(final=False)
        self._idle.start()

    def mouseReleaseEvent(self, e) -> None:
        self._drag = None
        self.unsetCursor()
        self.request(final=True)

    def wheelEvent(self, e) -> None:
        if self._job is None:
            return
        steps = e.angleDelta().y() / 120.0
        self._fly = None
        self._anim.stop()
        self._r = max(0.02 * self._zc, self._r * (0.88 ** steps))
        self.request(final=False)
        self._idle.start()

    def grab_frame(self) -> QImage | None:
        return self._img
