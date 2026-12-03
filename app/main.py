from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import sys
import threading
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
ROOT = APP.parent
JOBS = ROOT / "app_jobs"
JOBS.mkdir(exist_ok=True)
SITE = ROOT / "site_publish.json"
if sys.stdout is None or sys.stderr is None:
    _log = open(JOBS / "app.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = _log
sys.path.insert(0, str(APP))

from PySide6.QtCore import QObject, QPoint, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QButtonGroup, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QProgressBar,
                               QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

APP_ID = "SHARP.Photo3D"
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".webp", ".bmp"}

QSS = """
* { font-family: "Microsoft JhengHei UI"; font-size: 10pt; color: #f3ece2; }
QMainWindow, #root, #stage, QScrollArea, #scrollBody { background: #0f0d0c; border: none; }
#side { background: #171412; border-right: 1px solid rgba(255,255,255,26); }
#brand { font-size: 12pt; font-weight: 600; }
#drop { border: 2px dashed rgba(255,255,255,46); border-radius: 14px; background: transparent; }
#drop:hover { border-color: #e08a5a; }
#dropBig { font-size: 11pt; }
#dropSmall, .muted, #tSub { color: #b2a693; font-size: 9pt; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { border: 1px solid transparent; border-radius: 12px; margin: 2px 0; }
QListWidget::item:hover { background: #1f1b18; }
QListWidget::item:selected { background: #1f1b18; border: 1px solid rgba(255,255,255,46); }
QScrollBar:vertical { background: transparent; width: 9px; margin: 2px; }
QScrollBar::handle:vertical { background: rgba(255,255,255,46); border-radius: 4px; min-height: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QPushButton { background: #1f1b18; border: 1px solid rgba(255,255,255,46); border-radius: 9px; padding: 7px 12px; }
QPushButton:hover { border-color: #e08a5a; }
QPushButton:disabled { color: rgba(243,236,226,110); border-color: rgba(255,255,255,20); }
QPushButton#primary { background: rgba(224,138,90,56); border-color: #e08a5a; }
#tabs { background: #171412; border: 1px solid rgba(255,255,255,26); border-radius: 11px; }
#tabs QPushButton { border: none; background: transparent; color: #b2a693; padding: 6px 14px; border-radius: 8px; }
#tabs QPushButton:checked { background: #1f1b18; color: #f3ece2; border: 1px solid rgba(255,255,255,46); }
#top { border-bottom: 1px solid rgba(255,255,255,26); }
#tName { font-size: 11.5pt; }
#card { background: #171412; border: 1px solid rgba(255,255,255,26); border-radius: 14px; }
#cardTitle { font-weight: 600; }
#cardSub { color: #b2a693; font-size: 9pt; }
#wait { background: #0b0a09; color: #b2a693; }
QProgressBar { background: rgba(255,255,255,26); border: none; border-radius: 2px; max-height: 4px; min-height: 4px; }
QProgressBar::chunk { background: #e08a5a; border-radius: 2px; }
#views QPushButton { background: rgba(23,20,18,215); border-radius: 15px; padding: 6px 14px; }
#views QPushButton:checked { border-color: #e08a5a; background: rgba(224,138,90,90); }
#hint, #note { background: rgba(15,13,12,190); border: 1px solid rgba(255,255,255,26); border-radius: 10px;
               padding: 6px 10px; font-size: 9pt; color: #b2a693; }
#note { color: #e6b45a; }
#empty { color: #b2a693; font-size: 10.5pt; }
#toast { background: #1f1b18; border: 1px solid rgba(255,255,255,46); border-radius: 12px; padding: 10px 16px; }
#overlay { background: rgba(15,13,12,200); border: 3px dashed #e08a5a; font-size: 16pt; }
#sec { color: #b2a693; font-weight: 600; }
#k { color: #b2a693; }
#small { color: #7d7365; font-size: 9pt; }
#err { color: #e2735f; }
#ok { color: #8fc48a; }
#tag { color: #e6b45a; border: 1px solid rgba(230,180,90,128); border-radius: 8px; padding: 0 6px; font-size: 8.5pt; }
QLineEdit { background: #0f0d0c; border: 1px solid rgba(255,255,255,46); border-radius: 8px; padding: 5px 8px; }
QMessageBox { background: #171412; }
"""


def mb(n: int) -> str:
    return f"{n / 2**30:.2f} GB" if n >= 2**30 else (f"{n / 2**20:.1f} MB" if n < 10 * 2**20 else f"{n / 2**20:.0f} MB")


def has(j: dict | None, name: str) -> bool:
    return bool(j and name in (j.get("outputs") or {}))


def dur(sec) -> str:
    m, s = divmod(int(round(sec or 0)), 60)
    return f"{m} 分 {s} 秒" if m else f"{s} 秒"


def site_cmd() -> list[str] | None:
    try:
        c = json.loads(SITE.read_text(encoding="utf-8"))
        return [c.get("node") or "node", c["script"]]
    except Exception:
        return None


def site_run(args: list[str], on_line=None) -> dict:
    import subprocess

    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    last: dict = {}
    for ln in p.stdout:
        try:
            m = json.loads(ln)
        except ValueError:
            continue
        last = m
        if on_line and m.get("type") == "progress":
            on_line(m)
    p.wait()
    if last.get("type") == "error":
        raise RuntimeError(last.get("message") or "失敗")
    if last.get("type") != "done":
        raise RuntimeError("沒有回應")
    return last


def state_text(j: dict) -> tuple[str, str]:
    if j.get("removing"):
        return "移除中…", ""
    if j["state"] == "error":
        return "出錯了：" + (j.get("error") or "").split("\n")[0], "err"
    if j["state"] == "done":
        h = j.get("hires") or {}
        if h.get("state") == "running":
            return "高精細：" + (h.get("text") or "做中"), "ok"
        if h.get("state") == "queued":
            return "高精細排隊中", "ok"
        c = j.get("color") or {}
        n = (j.get("media") or {}).get("n", 72)
        if c.get("state") == "rendering":
            return f"完成，彩色影片 {c.get('done', 0)}/{n}", "ok"
        if c.get("state") in ("pending", "encoding"):
            return "完成，彩色影片做到一半", "ok"
        return "完成", "ok"
    return j.get("text") or "排隊中", ""


class ElideLabel(QLabel):
    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self._full = text
        self.setMinimumWidth(10)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def setText(self, text: str) -> None:
        self._full = text
        self.setToolTip(text if len(text) > 30 else "")
        self._apply()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._apply()

    def _apply(self) -> None:
        super().setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, max(10, self.width())))


def rounded(pix: QPixmap, w: int, h: int, r: int) -> QPixmap:
    out = QPixmap(w, h)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w, h), r, r)
    p.setClipPath(path)
    p.fillPath(path, QColor("#2a2420"))
    if not pix.isNull():
        s = pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        p.drawPixmap((w - s.width()) // 2, (h - s.height()) // 2, s)
    p.end()
    return out


class JobItem(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(10)
        self.thumb = QLabel()
        self.thumb.setFixedSize(64, 48)
        lay.addWidget(self.thumb)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.name = ElideLabel()
        self.st = ElideLabel()
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        col.addWidget(self.name)
        col.addWidget(self.st)
        col.addWidget(self.bar)
        col.addStretch(1)
        lay.addLayout(col, 1)
        self._thumb_key = None

    def set_job(self, j: dict) -> None:
        self.name.setText(j["name"])
        t, cls = state_text(j)
        self.st.setText(t)
        self.st.setStyleSheet({"err": "color:#e2735f;", "ok": "color:#8fc48a;"}.get(cls, "color:#b2a693;") + "font-size:9pt;")
        h = j.get("hires") or {}
        hbusy = j["state"] == "done" and h.get("state") in ("queued", "running")
        busy = j["state"] in ("running", "queued") or hbusy
        self.bar.setVisible(busy)
        if busy:
            p = h.get("prog") if hbusy else j.get("prog")
            running = h.get("state") == "running" if hbusy else j["state"] == "running"
            if p is None and running:
                self.bar.setRange(0, 0)
            else:
                self.bar.setRange(0, 1000)
                self.bar.setValue(int((p or 0) * 1000))
        key = (j["outputs"].get("thumb.jpg") or {}).get("v")
        if key != self._thumb_key:
            self._thumb_key = key
            pix = QPixmap(str(ROOT / "app_jobs" / j["id"] / "thumb.jpg")) if key else QPixmap()
            self.thumb.setPixmap(rounded(pix, 64, 48, 8))


class AspectBox(QWidget):
    def __init__(self, child: QWidget, aspect: float = 4 / 3) -> None:
        super().__init__()
        self.child = child
        self.aspect = aspect
        child.setParent(self)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_aspect(self, a: float) -> None:
        if abs(a - self.aspect) > 1e-3:
            self.aspect = a
            self.setFixedHeight(int(self.width() / self.aspect))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        h = int(self.width() / self.aspect)
        if self.height() != h:
            self.setFixedHeight(h)
        self.child.setGeometry(0, 0, self.width(), h)


class ImageView(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.pix = QPixmap()

    def set_file(self, path: Path | None) -> None:
        self.pix = QPixmap(str(path)) if path else QPixmap()
        self.update()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000"))
        if not self.pix.isNull():
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            s = self.pix.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            p.drawPixmap((self.width() - s.width()) // 2, (self.height() - s.height()) // 2, s)
        p.end()


class VideoView(QWidget):
    clicked = Signal()
    double = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._frame)
        self.img = None
        self.frames = 0
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("點一下暫停／繼續，點兩下用系統播放器打開")
        self._click = QTimer(self)
        self._click.setSingleShot(True)
        self._click.timeout.connect(self.clicked.emit)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._click.start(QApplication.doubleClickInterval())

    def mouseDoubleClickEvent(self, e) -> None:
        self._click.stop()
        self.double.emit()

    def _frame(self, f) -> None:
        if f.isValid():
            self.img = f.toImage()
            self.frames += 1
            self.update()

    def clear(self) -> None:
        self.img = None
        self.update()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000"))
        if self.img is not None and not self.img.isNull():
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            s = self.img.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            p.drawImage(QRectF((self.width() - s.width()) / 2, (self.height() - s.height()) / 2, s.width(), s.height()),
                        self.img)
        p.end()


class WaitView(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("wait")
        lay = QVBoxLayout(self)
        lay.addStretch(1)
        self.text = QLabel()
        self.text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text.setWordWrap(True)
        self.text.setStyleSheet("color:#b2a693;")
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(220)
        lay.addWidget(self.text)
        lay.addWidget(self.bar, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)

    def set(self, text: str, prog) -> None:
        self.text.setText(text)
        self.bar.setVisible(prog is not False)
        if prog is None:
            self.bar.setRange(0, 0)
        elif prog is not False:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(prog * 1000))


class Card(QFrame):
    def __init__(self, title: str, video: bool = False) -> None:
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        cap = QHBoxLayout()
        cap.setContentsMargins(12, 10, 12, 10)
        self.title = QLabel(title)
        self.title.setObjectName("cardTitle")
        self.sub = ElideLabel()
        self.sub.setObjectName("cardSub")
        self.sub.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        cap.addWidget(self.title)
        cap.addWidget(self.sub, 1)
        lay.addLayout(cap)
        self.stack = QStackedWidget()
        self.wait = WaitView()
        self.video = video
        if video:
            self.vw = VideoView()
            self.player = QMediaPlayer(self)
            self.audio = QAudioOutput(self)
            self.audio.setMuted(True)
            self.player.setAudioOutput(self.audio)
            self.player.setVideoSink(self.vw.sink)
            self.player.setLoops(QMediaPlayer.Loops.Infinite)
            self.vw.clicked.connect(self._toggle)
            self.vw.double.connect(self._external)
            media = self.vw
        else:
            self.img = ImageView()
            media = self.img
        self.stack.addWidget(self.wait)
        self.stack.addWidget(media)
        self.box = AspectBox(self.stack)
        lay.addWidget(self.box)
        self.src = None
        self.path = None
        self.active = False

    def _toggle(self) -> None:
        if self.src is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _external(self) -> None:
        if self.src is not None and self.path is not None:
            self.player.pause()
            try:
                os.startfile(str(self.path))
            except OSError:
                pass

    def show_file(self, path: Path, key, aspect: float) -> None:
        self.box.set_aspect(aspect)
        self.path = path
        if self.src != key:
            self.src = key
            if self.video:
                self.player.stop()
                self.player.setSource(QUrl.fromLocalFile(str(path)))
                if self.active:
                    self.player.play()
            else:
                self.img.set_file(path)
        self.stack.setCurrentIndex(1)

    def show_wait(self, text: str, prog, aspect: float) -> None:
        self.box.set_aspect(aspect)
        if self.src is not None:
            self.release()
        self.wait.set(text, prog)
        self.stack.setCurrentIndex(0)

    def release(self) -> None:
        self.src = None
        if self.video:
            self.player.stop()
            self.player.setSource(QUrl())
            self.vw.clear()
        else:
            self.img.set_file(None)

    def set_active(self, on: bool) -> None:
        self.active = on
        if self.video and self.src is not None:
            if on:
                self.player.play()
            else:
                self.player.pause()


class CardGrid(QWidget):
    def __init__(self, cards: list[Card]) -> None:
        super().__init__()
        self.setObjectName("scrollBody")
        self.cards = cards
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(18, 18, 18, 18)
        self.grid.setSpacing(16)
        self.cols = 0
        self._layout(2)

    def _layout(self, cols: int) -> None:
        if cols == self.cols:
            return
        self.cols = cols
        for c in self.cards:
            self.grid.removeWidget(c)
        for i, c in enumerate(self.cards):
            self.grid.addWidget(c, i // cols, i % cols, Qt.AlignmentFlag.AlignTop)
        for k in range(3):
            self.grid.setColumnStretch(k, 1 if k < cols else 0)
        self.grid.setRowStretch(len(self.cards), 1)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._layout(max(1, min(3, (self.width() - 36 + 16) // 356)))


def scroll(w: QWidget) -> QScrollArea:
    s = QScrollArea()
    s.setWidgetResizable(True)
    s.setWidget(w)
    s.setFrameShape(QFrame.Shape.NoFrame)
    return s


class Bridge(QObject):
    changed = Signal(str)
    added = Signal(object)
    msg = Signal(str)
    removed = Signal(str, object)
    undetach = Signal(str, object)
    site = Signal(str, object)
    thumb = Signal(object, object)


class Drop(QFrame):
    clicked = Signal()

    def mousePressEvent(self, e) -> None:
        self.clicked.emit()


class Main(QMainWindow):
    def __init__(self, engine) -> None:
        super().__init__()
        self.engine = engine
        self.setWindowTitle("照片轉 3D")
        self.setWindowIcon(QIcon(str(APP / "icon.ico")))
        self.setAcceptDrops(True)
        self.jobs: list[dict] = []
        self.info: dict = {}
        self.sel: str | None = None
        self.tab = 0
        self.items: dict[str, QListWidgetItem] = {}
        self.adding = 0
        self.bridge = Bridge()
        self.bridge.changed.connect(self._schedule)
        self.bridge.added.connect(self._on_added)
        self.bridge.msg.connect(lambda m: self.toast(m))
        self.bridge.removed.connect(self._on_removed)
        self.bridge.undetach.connect(self._on_undetach)
        self.bridge.site.connect(self._on_site_list)
        self.bridge.thumb.connect(self._on_thumb)
        self.detached: set[str] = set()
        self.pending_remove: set[str] = set()
        engine.listen(lambda jid: self.bridge.changed.emit(jid))
        self._pending = False
        self._build()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1500)
        self.refresh()

    def _build(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        h = QHBoxLayout(root)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        side = QFrame()
        side.setObjectName("side")
        side.setFixedWidth(300)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(14, 14, 10, 10)
        sv.setSpacing(8)
        brand = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(QIcon(str(APP / "icon.ico")).pixmap(30, 30))
        bt = QLabel("照片轉 3D")
        bt.setObjectName("brand")
        brand.addWidget(ic)
        brand.addWidget(bt)
        brand.addStretch(1)
        sv.addLayout(brand)
        drop = Drop()
        drop.setObjectName("drop")
        drop.setCursor(Qt.CursorShape.PointingHandCursor)
        dv = QVBoxLayout(drop)
        dv.setContentsMargins(12, 18, 12, 18)
        a = QLabel("把照片拖進來")
        a.setObjectName("dropBig")
        b = QLabel("或按這裡選照片（可以一次很多張）\nJPG、PNG、HEIC、TIFF、WebP")
        b.setObjectName("dropSmall")
        for w in (a, b):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
            dv.addWidget(w)
        drop.clicked.connect(self.pick)
        sv.addWidget(drop)
        self.list = QListWidget()
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.currentItemChanged.connect(self._on_pick)
        sv.addWidget(self.list, 1)
        h.addWidget(side)

        main = QWidget()
        mv = QVBoxLayout(main)
        mv.setContentsMargins(0, 0, 0, 0)
        mv.setSpacing(0)
        top = QFrame()
        top.setObjectName("top")
        top.setMinimumHeight(58)
        tv = QHBoxLayout(top)
        tv.setContentsMargins(16, 8, 16, 8)
        tt = QVBoxLayout()
        tt.setSpacing(2)
        self.tName = ElideLabel("還沒有照片")
        self.tName.setObjectName("tName")
        self.tSub = ElideLabel("把照片拖進視窗任何地方都可以")
        self.tSub.setObjectName("tSub")
        tt.addWidget(self.tName)
        tt.addWidget(self.tSub)
        tv.addLayout(tt, 1)
        tabs = QFrame()
        tabs.setObjectName("tabs")
        tl = QHBoxLayout(tabs)
        tl.setContentsMargins(3, 3, 3, 3)
        tl.setSpacing(4)
        self.tabgroup = QButtonGroup(self)
        for i, name in enumerate(("3D 預覽", "圖片", "影片", "檔案")):
            btn = QPushButton(name)
            btn.setCheckable(True)
            btn.setChecked(i == 0)
            self.tabgroup.addButton(btn, i)
            tl.addWidget(btn)
        self.tabgroup.idClicked.connect(self.set_tab)
        tv.addWidget(tabs)
        mv.addWidget(top)

        self.pages = QStackedWidget()
        self.pages.setObjectName("stage")
        from splat_view import SplatView

        p3 = QWidget()
        g3 = QGridLayout(p3)
        g3.setContentsMargins(0, 0, 0, 0)
        self.view = SplatView()
        self.view.status_changed.connect(self._view_status)
        self.view_state = "ok"
        g3.addWidget(self.view, 0, 0)
        self.empty3 = QLabel()
        self.empty3.setObjectName("empty")
        self.empty3.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty3.setWordWrap(True)
        self.empty3.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        g3.addWidget(self.empty3, 0, 0)
        self.hint = QLabel("左鍵拖曳＝轉　滾輪＝前後　右鍵拖曳＝平移")
        self.hint.setObjectName("hint")
        hintbox = QWidget()
        hintbox.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        hl3 = QVBoxLayout(hintbox)
        hl3.setContentsMargins(12, 10, 0, 0)
        hl3.addWidget(self.hint)
        g3.addWidget(hintbox, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.note = QLabel()
        self.note.setObjectName("note")
        self.note.hide()
        self.qual = QWidget()
        self.qual.setObjectName("views")
        ql = QHBoxLayout(self.qual)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.setSpacing(6)
        self.qualgroup = QButtonGroup(self)
        for i, name in enumerate(("一般", "高精細")):
            qb = QPushButton(name)
            qb.setCheckable(True)
            qb.setChecked(i == 1)
            self.qualgroup.addButton(qb, i)
            ql.addWidget(qb)
        self.qualgroup.idClicked.connect(self._set_quality)
        self.qual.hide()
        self.show_hires = True
        self.busy3 = QLabel()
        self.busy3.setObjectName("note")
        self.busy3.hide()
        corner = QWidget()
        corner.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        cl3 = QVBoxLayout(corner)
        cl3.setContentsMargins(0, 10, 12, 0)
        cl3.setSpacing(8)
        cl3.addWidget(self.qual, 0, Qt.AlignmentFlag.AlignRight)
        cl3.addWidget(self.note, 0, Qt.AlignmentFlag.AlignRight)
        cl3.addWidget(self.busy3, 0, Qt.AlignmentFlag.AlignRight)
        g3.addWidget(corner, 0, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self._view_key = None
        for w in (self.hint, self.note, self.busy3):
            w.setContentsMargins(0, 0, 0, 0)
        g3.setContentsMargins(0, 0, 0, 0)
        views = QWidget()
        views.setObjectName("views")
        vl = QHBoxLayout(views)
        vl.setContentsMargins(0, 0, 0, 16)
        vl.setSpacing(6)
        self.viewgroup = QButtonGroup(self)
        self.presets = ["原本的角度", "往左一點", "往右一點", "往上一點", "靠近一點", "繞到側面 30°", "繞到側面 60°"]
        for i, name in enumerate(self.presets):
            btn = QPushButton(name)
            btn.setCheckable(True)
            btn.setChecked(i == 0)
            self.viewgroup.addButton(btn, i)
            vl.addWidget(btn)
        self.viewgroup.idClicked.connect(self.preset)
        g3.addWidget(views, 0, 0, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self.views = views
        self.pages.addWidget(p3)

        self.cPhoto, self.cDepth, self.cBlend = Card("原照片"), Card("距離測繪"), Card("Blender 算出來的樣子")
        self.pages.addWidget(scroll(CardGrid([self.cPhoto, self.cDepth, self.cBlend])))
        self.cColor, self.cDepthV, self.cPoints = Card("彩色 3D", True), Card("距離測繪", True), Card("點雲", True)
        self.pages.addWidget(scroll(CardGrid([self.cColor, self.cDepthV, self.cPoints])))
        self.files = QWidget()
        self.files.setObjectName("scrollBody")
        self.fl = QVBoxLayout(self.files)
        self.fl.setContentsMargins(18, 18, 18, 18)
        self.fl.setSpacing(10)
        self.pages.addWidget(scroll(self.files))
        mv.addWidget(self.pages, 1)
        h.addWidget(main, 1)
        self.setCentralWidget(root)

        self.toastw = QLabel(self)
        self.toastw.setObjectName("toast")
        self.toastw.setWordWrap(True)
        self.toastw.hide()
        self.toast_timer = QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self.toastw.hide)
        self.overlay = QLabel("放開就開始算", self)
        self.overlay.setObjectName("overlay")
        self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.overlay.hide()
        self._files_key = None

    def toast(self, msg: str, ms: int = 4200) -> None:
        self.toastw.setText(msg)
        self.toastw.setMaximumWidth(int(self.width() * 0.8))
        self.toastw.adjustSize()
        self.toastw.move((self.width() - self.toastw.width()) // 2, self.height() - self.toastw.height() - 22)
        self.toastw.show()
        self.toastw.raise_()
        self.toast_timer.start(ms)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.overlay.setGeometry(self.rect())
        if self.toastw.isVisible():
            self.toastw.move((self.width() - self.toastw.width()) // 2, self.height() - self.toastw.height() - 22)

    def _schedule(self, jid: str = "") -> None:
        if not self._pending:
            self._pending = True
            QTimer.singleShot(80, self.refresh)

    def cur(self) -> dict | None:
        return next((j for j in self.jobs if j["id"] == self.sel), None)

    def refresh(self) -> None:
        self._pending = False
        self.jobs = self.engine.snapshot()
        self.info = self.engine.info()
        ids = [j["id"] for j in self.jobs]
        for jid in list(self.pending_remove):
            j = next((x for x in self.jobs if x["id"] == jid), None)
            if j is None or not j.get("removing"):
                self.pending_remove.discard(jid)
                self.detached.discard(jid)
                if j is not None:
                    self.toast("移除不了：這張的檔案正被別的程式開著（例如 Blender 或 LichtFeld），關掉後再移除一次", 7000)
        for jid in list(self.items):
            if jid not in ids:
                self.list.takeItem(self.list.row(self.items.pop(jid)))
        for i, j in enumerate(self.jobs):
            it = self.items.get(j["id"])
            if it is None:
                it = QListWidgetItem()
                it.setData(Qt.ItemDataRole.UserRole, j["id"])
                it.setSizeHint(QSize(260, 80))
                self.list.insertItem(i, it)
                self.list.setItemWidget(it, JobItem())
                self.items[j["id"]] = it
            elif self.list.row(it) != i:
                w = self.list.itemWidget(it)
                self.list.takeItem(self.list.row(it))
                self.list.insertItem(i, it)
                nw = JobItem()
                self.list.setItemWidget(it, nw)
                del w
            self.list.itemWidget(it).set_job(j)
        if self.sel not in ids:
            self.sel = ids[0] if ids else None
        if self.sel and self.list.currentItem() is not self.items.get(self.sel):
            self.list.blockSignals(True)
            self.list.setCurrentItem(self.items[self.sel])
            self.list.blockSignals(False)
        self.render_selected()

    def _on_pick(self, cur, prev) -> None:
        if cur is not None:
            self.sel = cur.data(Qt.ItemDataRole.UserRole)
            self.render_selected()

    def set_tab(self, i: int) -> None:
        self.tab = i
        self.pages.setCurrentIndex(i)
        for c in (self.cColor, self.cDepthV, self.cPoints):
            c.set_active(i == 2)
        self.render_selected()

    def render_selected(self) -> None:
        j = self.cur()
        self.render_header(j)
        self.render_3d(j)
        self.render_imgs(j)
        self.render_vids(j)
        if self.tab == 3:
            self.render_files(j)

    def render_header(self, j: dict | None) -> None:
        if j is None:
            self.tName.setText("還沒有照片")
            if not self.adding:
                self.tSub.setText("把照片拖進視窗任何地方都可以")
            return
        self.tName.setText(j["name"])
        bits = []
        p = j.get("photo") or {}
        if p.get("camera"):
            bits.append(p["camera"])
        if p:
            how = "（自己設的）" if j.get("f35_override") else ("（猜的）" if p.get("guessed") else "")
            bits.append(f"等效焦距 {j.get('f35_override') or p.get('f35')} mm{how}")
        if j.get("media"):
            bits.append(f"主體約 {j['media']['zc']:.2f} 公尺遠")
        if j["state"] != "done":
            bits.insert(0, state_text(j)[0])
        if not self.adding:
            self.tSub.setText("　·　".join(bits))

    def _set_quality(self, i: int) -> None:
        self.show_hires = i == 1
        self.render_3d(self.cur())

    def render_3d(self, j: dict | None) -> None:
        hi = has(j, "gaussians_hires.ply")
        name = "gaussians_hires.ply" if hi and self.show_hires else "gaussians.ply"
        ready = bool(j and has(j, "gaussians.ply") and j.get("media") and j["id"] not in self.detached)
        key = (j["id"], name, j["outputs"][name]["v"]) if ready else None
        zc = float(j["media"]["zc"]) if ready else None
        if key != self._view_key:
            same = (key is not None and self._view_key is not None and key[0] == self._view_key[0]
                    and zc == getattr(self, "_view_zc", None))
            self._view_key = key
            if not same:
                self.viewgroup.button(0).setChecked(True)
                self.note.hide()
        self._view_zc = zc
        if ready and key != getattr(self, "_status_key", None):
            self._status_key = key
            self.view_state = "loading"
        self.view.set_job(j if ready else None, name)
        unusable = self.view_state.startswith("unavailable")
        self.hint.setVisible(ready and not unusable)
        self.views.setVisible(ready and not unusable)
        self.qual.setVisible(ready and hi and not unusable)
        self.qualgroup.button(1 if self.show_hires else 0).setChecked(True)
        if not ready:
            self.note.hide()
            self.busy3.hide()
            self.empty3.setText((f"{state_text(j)[0]}\n3D 算好就會出現在這裡" if j else
                                 "把照片拖進來\n算好之後這裡可以直接轉來轉去看 3D"))
            self.empty3.show()
            return
        has_frame = self.view.grab_frame() is not None
        gpu = ("顯示卡正在做高精細版" if any((x.get("hires") or {}).get("state") == "running" for x in self.jobs)
               else "顯示卡正在算別張照片")
        text = ""
        if unusable:
            text = "這台電腦畫不了 3D 預覽\n" + self.view_state.split(":", 1)[-1][:160]
        elif self.view_state.startswith("error"):
            text = "3D 預覽出錯了\n" + self.view_state.split(":", 1)[-1][:160]
        elif not has_frame and self.view_state == "busy":
            text = gpu + "\n算完就會出現"
        elif not has_frame:
            text = "載入高精細 3D 中…\n點很多，要等十幾秒" if name == "gaussians_hires.ply" else "載入 3D 中…"
        self.empty3.setText(text)
        self.empty3.setVisible(bool(text))
        self.busy3.setText(gpu + "，3D 先不能轉，算完就好")
        self.busy3.setVisible(has_frame and self.view_state == "busy" and not unusable)

    def _view_status(self, s: str) -> None:
        self.view_state = s
        self.render_3d(self.cur())

    def preset(self, i: int) -> None:
        j = self.cur()
        if not j or not j.get("media"):
            return
        d = float(j["media"]["zc"])
        import math

        P = [(0, 0, 0), (-0.15 * d, 0, 0), (0.15 * d, 0, 0), (0, -0.15 * d, 0), (0, 0, 0.4 * d),
             (d * math.sin(math.pi / 6), 0, d - d * math.cos(math.pi / 6)),
             (d * math.sin(math.pi / 3), 0, d - d * math.cos(math.pi / 3))]
        self.view.go_to(P[i])
        self.note.setText("照片沒拍到的那一面是猜的，越側面越會破" if i >= 5 else "")
        self.note.setVisible(i >= 5)

    def _aspect(self, j: dict) -> float:
        m = j.get("media") or {}
        p = j.get("photo") or {}
        if m:
            return m["W"] / m["H"]
        if p.get("orig_px"):
            return p["orig_px"][0] / p["orig_px"][1]
        return 4 / 3

    def slot(self, card: Card, j: dict, name: str, sub: str, wait: str, prog) -> None:
        card.sub.setText(sub)
        a = self._aspect(j)
        if j["id"] in self.detached:
            card.show_wait("移除中…" if j.get("removing") else "處理中…", None, a)
        elif has(j, name):
            card.show_file(ROOT / "app_jobs" / j["id"] / name, (j["id"], j["outputs"][name]["v"]), a)
        else:
            card.show_wait(wait, prog, a)

    def render_imgs(self, j: dict | None) -> None:
        if j is None:
            for c in (self.cPhoto, self.cDepth, self.cBlend):
                c.show_wait("", False, 4 / 3)
            return
        busy = j["state"] not in ("done", "error")
        bad = "沒有做出來" if j["state"] == "error" else None
        prog = None if busy else False
        p = j.get("photo") or {}
        self.slot(self.cPhoto, j, "photo.jpg", f"{p['orig_px'][0]}×{p['orig_px'][1]}" if p.get("orig_px") else "",
                  "讀照片中", prog)
        self.slot(self.cDepth, j, "depth.png", "每個顏色＝一段距離（公尺）", bad or "算完 3D 才會有", prog)
        self.slot(self.cBlend, j, "blender_preview.jpg", "打開 .blend 按 F12 會長這樣",
                  bad or ("這台電腦找不到 Blender" if not self.info.get("blender") else "最後一步才會有"), prog)

    def render_vids(self, j: dict | None) -> None:
        if j is None:
            for c in (self.cColor, self.cDepthV, self.cPoints):
                c.show_wait("", False, 4 / 3)
            return
        busy = j["state"] not in ("done", "error")
        n = (j.get("media") or {}).get("n", 72)
        c = j.get("color") or {}
        prog = None if busy else False
        if j["state"] == "error":
            cw = "沒有做出來"
        elif not has(j, "gaussians.ply"):
            cw = "算完 3D 才會有"
        else:
            cw = "影片和 Blender 檔做完就會接著算"
        cs = c.get("state")
        if cs == "rendering" and c.get("client") == "lichtfeld" and j["state"] != "error":
            cw, prog = "LichtFeld 在背景算彩色影片", None
        elif cs == "rendering":
            cw, prog = f"用顯示卡算：{c.get('done', 0)}/{n}", c.get("done", 0) / max(1, n)
        elif cs == "encoding":
            cw, prog = "接成影片中", None
        elif cs == "failed":
            cw, prog = "彩色影片沒做出來", False
        elif cs == "pending":
            cw, prog = "等一下會補上", None
        media = j["state"] == "running" and j.get("stage") == "media"

        def mt(k: str):
            return j.get("prog") if media and (j.get("text") or "").startswith(k) else (None if busy else False)

        def mw(k: str) -> str:
            if j["state"] == "error":
                return "沒有做出來"
            return j.get("text") if media and (j.get("text") or "").startswith(k) else "做影片的時候會出現"

        if has(j, "video_color_hires.mp4"):
            self.slot(self.cColor, j, "video_color_hires.mp4", f"高精細版，在原本拍照的位置附近晃一圈（{n / 24:.0f} 秒）", cw, prog)
        else:
            self.slot(self.cColor, j, "video_color.mp4", f"在原本拍照的位置附近晃一圈（{n / 24:.0f} 秒）", cw, prog)
        self.slot(self.cDepthV, j, "video_depth.mp4", "同一個晃動，改用距離上色", mw("距離測繪影片"), mt("距離測繪影片"))
        self.slot(self.cPoints, j, "video_points.mp4", "沒上色的點，越近越亮", mw("點雲影片"), mt("點雲影片"))

    def render_files(self, j: dict | None) -> None:
        h = (j or {}).get("hires") or {}
        key = None if j is None else json.dumps([j["id"], j["state"], j.get("outputs"), j.get("photo"), j.get("f35_override"),
                                                 j.get("error"), j.get("times"), j.get("sharp"), bool(self.info.get("lichtfeld")),
                                                 {k: v for k, v in h.items() if k not in ("text", "prog")},
                                                 j.get("hires_ok"), (j.get("color") or {}).get("state"),
                                                 self.info.get("cpu_job") == j["id"]],
                                                sort_keys=True, default=str)
        if key == self._files_key:
            self._hires_progress(h)
            return
        self._files_key = key
        while self.fl.count():
            it = self.fl.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                self._clear(it.layout())
        if j is None:
            e = QLabel("還沒有照片")
            e.setObjectName("empty")
            self.fl.addWidget(e)
            self.fl.addStretch(1)
            return
        acts = QHBoxLayout()
        acts.setSpacing(8)

        def btn(text: str, fn, enabled: bool = True, primary: bool = False) -> QPushButton:
            b = QPushButton(text)
            if primary:
                b.setObjectName("primary")
            b.setEnabled(enabled)
            b.clicked.connect(fn)
            acts.addWidget(b)
            return b

        jid = j["id"]
        btn("用 Blender 打開", lambda: self.open_with(jid, "blender", "Blender 開啟中（第一次要等幾秒）"),
            has(j, "scene.blend"), True)
        if self.info.get("lichtfeld"):
            btn("用 LichtFeld 打開", lambda: self.open_with(jid, "lichtfeld", "LichtFeld 開啟中"), has(j, "gaussians.ply"))
            if has(j, "gaussians_hires.ply"):
                btn("用 LichtFeld 打開高精細版",
                    lambda: self.open_with(jid, "lichtfeld_hires", "LichtFeld 開啟中（點很多，要等一下）"))
        if site_cmd():
            btn("放上網站", lambda: self.publish_site(jid), has(j, "gaussians.ply"))
        btn("打開資料夾", lambda: self.open_with(jid, "folder", None))
        btn("看原始照片", lambda: self.open_with(jid, "photo", None))
        btn("移除這張（丟到資源回收筒）", lambda: self.remove(jid))
        acts.addStretch(1)
        self.fl.addLayout(acts)
        if j["state"] == "error":
            self.fl.addWidget(self._rows([("出錯了", QLabel(j.get("error") or ""), "err")]))
        p, s = j.get("photo") or {}, j.get("sharp") or {}
        f35now = j.get("f35_override") or p.get("f35")
        how = "自己設的" if j.get("f35_override") else (p.get("how") or "")
        self.fl.addWidget(self._sec("焦距（影響 3D 的形狀和距離）"))
        cur = QWidget()
        cl = QVBoxLayout(cur)
        cl.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        top.addWidget(QLabel(f"等效 {f35now if f35now is not None else '—'} mm"))
        if p.get("guessed") and not j.get("f35_override"):
            t = QLabel("猜的")
            t.setObjectName("tag")
            top.addWidget(t)
        top.addStretch(1)
        cl.addLayout(top)
        hw = QLabel(how)
        hw.setObjectName("small")
        hw.setWordWrap(True)
        cl.addWidget(hw)
        cam = QWidget()
        cml = QVBoxLayout(cam)
        cml.setContentsMargins(0, 0, 0, 0)
        cml.addWidget(QLabel(p.get("camera") or "照片沒寫"))
        ln = QLabel(p.get("lens") or "")
        ln.setObjectName("small")
        cml.addWidget(ln)
        busy = (j["state"] in ("queued", "running", "adding") or self.info.get("cpu_job") == j["id"]
                or (j.get("color") or {}).get("state") in ("rendering", "encoding", "pending")
                or (j.get("hires") or {}).get("state") in ("queued", "running"))
        chg = QWidget()
        chl = QHBoxLayout(chg)
        chl.setContentsMargins(0, 0, 0, 0)
        inp = QLineEdit()
        inp.setFixedWidth(90)
        inp.setPlaceholderText(str(f35now or ""))
        chl.addWidget(inp)
        chl.addWidget(QLabel("mm（全片幅等效）"))
        rb = QPushButton("用這個焦距重算")
        rb.setEnabled(not busy)
        chl.addWidget(rb)

        def do_rerun() -> None:
            try:
                v = float(inp.text())
            except ValueError:
                v = -1
            if not (4 <= v <= 2000):
                self.toast("請填 4～2000 之間的數字（mm）")
                return
            self.rerun(jid, v)

        rb.clicked.connect(do_rerun)
        if j.get("f35_override"):
            rs = QPushButton("改回照片的")
            rs.setEnabled(not busy)
            rs.clicked.connect(lambda: self.rerun(jid, None))
            chl.addWidget(rs)
        chl.addStretch(1)
        self.fl.addWidget(self._rows([("現在用的", cur, ""), ("相機／鏡頭", cam, ""), ("改成", chg, "")]))
        self.fl.addWidget(self._sec("高精細（照片切成好幾塊各算一次，再拼回來）"))
        self.fl.addWidget(self._rows([("高精細版", self._hires_box(j, busy), "")]))
        self.fl.addWidget(self._sec("做出來的檔案"))
        files = [("gaussians.ply", "3D 高斯點（通用格式）", "可以丟進 LichtFeld、SuperSplat 之類的高斯檢視器"),
                 ("scene.blend", "Blender 檔", "每顆點畫成一顆小球、照片原本的顏色；相機在原本拍照的位置"),
                 ("depth.png", "距離測繪圖", ""), ("video_color.mp4", "彩色 3D 影片", ""),
                 ("video_depth.mp4", "距離測繪影片", ""), ("video_points.mp4", "點雲影片", "")]
        if has(j, "gaussians_hires.ply"):
            files.insert(1, ("gaussians_hires.ply", "高精細 3D 高斯點", "點很多，用檢視器開會比較慢"))
        if has(j, "video_color_hires.mp4"):
            files.insert(5, ("video_color_hires.mp4", "高精細彩色 3D 影片", ""))
        rows = []
        for n, t, dsc in files:
            v = QWidget()
            vl = QVBoxLayout(v)
            vl.setContentsMargins(0, 0, 0, 0)
            if has(j, n):
                vl.addWidget(QLabel(f"{n}　<span style='color:#7d7365'>{mb(j['outputs'][n]['size'])}</span>"))
                if dsc:
                    d = QLabel(dsc)
                    d.setObjectName("small")
                    d.setWordWrap(True)
                    vl.addWidget(d)
            else:
                d = QLabel("還沒有")
                d.setObjectName("small")
                vl.addWidget(d)
            rows.append((t, v, ""))
        self.fl.addWidget(self._rows(rows))
        self.fl.addWidget(self._sec("這次的數字"))
        q = s.get("depth_p2_p10_p50_p90_p98")
        tm = j.get("times") or {}
        parts = []
        if tm.get("sharp_s"):
            parts.append(f"算 3D {tm['sharp_s']} 秒（{'顯示卡' if s.get('device') == 'cuda' else '處理器'}）")
        if tm.get("media_s"):
            parts.append(f"距離圖與影片 {tm['media_s']} 秒")
        if tm.get("blender_s"):
            parts.append(f"Blender {tm['blender_s']} 秒")
        by = (j.get("color") or {}).get("by")
        if by == "lichtfeld" and tm.get("lichtfeld_s"):
            parts.append(f"彩色影片 {tm['lichtfeld_s']} 秒（LichtFeld）")
        elif by == "gsplat" and tm.get("color_s"):
            parts.append(f"彩色影片 {tm['color_s']} 秒（顯示卡）")
        self.fl.addWidget(self._rows([
            ("3D 點數", QLabel(f"{s['gaussians']:,} 顆" if s.get("gaussians") else "—"), ""),
            ("距離範圍", QLabel(f"大部分在 {q[1]}～{q[3]} 公尺，中間值 {q[2]} 公尺" if q else "—"), ""),
            ("花的時間", QLabel("、".join(parts) or "—"), ""),
        ]))
        self.fl.addStretch(1)

    def _hires_box(self, j: dict, busy: bool) -> QWidget:
        jid = j["id"]
        h = j.get("hires") or {}
        st = h.get("state")
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        if st in ("queued", "running"):
            self._hb_text = QLabel()
            v.addWidget(self._hb_text)
            self._hb_bar = QProgressBar()
            self._hb_bar.setTextVisible(False)
            v.addWidget(self._hb_bar)
            self._hires_progress(h)
            cb = QPushButton("取消")
            cb.setEnabled(not h.get("cancel"))
            cb.clicked.connect(lambda: self.hires_cancel(jid))
            row.addWidget(cb)
        elif st == "done":
            n = h.get("gaussians") or 0
            base_n = (j.get("sharp") or {}).get("gaussians") or 0
            size = (j["outputs"].get("gaussians_hires.ply") or {}).get("size") or 0
            total = (h.get("times") or {}).get("total_s")
            parts = [f"{n / 1e4:.0f} 萬顆點" + (f"（一般版 {base_n / 1e4:.0f} 萬顆）" if base_n else "")]
            if size:
                parts.append(mb(size))
            if total:
                parts.append(f"花了 {dur(total)}")
            v.addWidget(QLabel("完成：" + "、".join(parts)))
            if h.get("note"):
                nl = QLabel(h["note"])
                nl.setObjectName("small")
                nl.setWordWrap(True)
                v.addWidget(nl)
            rb = QPushButton("重做")
            rb.setEnabled(not busy)
            rb.clicked.connect(lambda: self.hires_request(jid, True))
            row.addWidget(rb)
            db = QPushButton("刪掉高精細版（丟到資源回收筒）")
            db.setEnabled(not busy)
            db.clicked.connect(lambda: self.hires_drop(jid))
            row.addWidget(db)
        else:
            if st == "failed":
                el = QLabel("上次沒做出來：" + (h.get("error") or "").split("\n")[0])
                el.setObjectName("err")
                el.setWordWrap(True)
                v.addWidget(el)
            if j.get("hires_ok"):
                gb = QPushButton("做高精細版（約 6 分鐘）")
                gb.setObjectName("primary")
                gb.setEnabled(j["state"] == "done" and not busy)
                gb.clicked.connect(lambda: self.hires_request(jid))
                row.addWidget(gb)
            elif (j.get("photo") or {}).get("orig_px"):
                v.addWidget(QLabel("這張照片不夠大（長邊要 2560、短邊要 1707 像素以上），分塊也不會更清楚"))
        row.addStretch(1)
        v.addLayout(row)
        dl = QLabel("從原本的角度看，細節會接近原照片；側面、背面一樣是猜的。檔案大約是一般版的 6 倍，"
                    "Blender 檔和「放上網站」仍然用一般版。")
        dl.setObjectName("small")
        dl.setWordWrap(True)
        v.addWidget(dl)
        return w

    def _hires_progress(self, h: dict) -> None:
        lbl, bar = getattr(self, "_hb_text", None), getattr(self, "_hb_bar", None)
        if lbl is None or bar is None or h.get("state") not in ("queued", "running"):
            return
        try:
            lbl.setText(h.get("text") or "排隊中")
            if h.get("prog") is None and h.get("state") == "running":
                bar.setRange(0, 0)
            else:
                bar.setRange(0, 1000)
                bar.setValue(int((h.get("prog") or 0) * 1000))
        except RuntimeError:
            self._hb_text = self._hb_bar = None

    def hires_request(self, jid: str, redo: bool = False) -> None:
        if redo:
            box = QMessageBox(self)
            box.setWindowTitle("高精細")
            box.setText("重做會先把現在的高精細版刪掉，再重新算一次（約 6 分鐘）。要重做嗎？")
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.button(QMessageBox.StandardButton.Yes).setText("重做")
            box.button(QMessageBox.StandardButton.No).setText("取消")
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
        self._release_media(jid)
        err = self.engine.request_hires(jid)
        self.toast(err or "高精細版排隊了，做好會自動換上")
        self.refresh()

    def hires_cancel(self, jid: str) -> None:
        self.engine.cancel_hires(jid)
        self.toast("取消高精細版")
        self.refresh()

    def hires_drop(self, jid: str) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("高精細")
        box.setText("把高精細版（3D 檔和影片）丟到資源回收筒？\n一般版不受影響，要的話還能從資源回收筒拿回來。")
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText("丟掉")
        box.button(QMessageBox.StandardButton.No).setText("取消")
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self.detached.add(jid)
        self._release_media(jid)

        def work() -> None:
            try:
                err = self.engine.drop_hires(jid)
            except Exception as e:
                err = f"刪不掉：{e}"
            self.bridge.undetach.emit(jid, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_undetach(self, jid: str, err) -> None:
        if jid not in self.pending_remove:
            self.detached.discard(jid)
        if err:
            self.toast(err, 7000)
        self.refresh()

    def _clear(self, lay) -> None:
        while lay.count():
            it = lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                self._clear(it.layout())

    def _sec(self, text: str) -> QLabel:
        l = QLabel(text)
        l.setObjectName("sec")
        l.setContentsMargins(0, 10, 0, 0)
        return l

    def _rows(self, rows) -> QFrame:
        f = QFrame()
        f.setObjectName("card")
        f.setMaximumWidth(860)
        g = QGridLayout(f)
        g.setContentsMargins(14, 6, 14, 6)
        g.setHorizontalSpacing(12)
        g.setVerticalSpacing(10)
        for r, (k, w, cls) in enumerate(rows):
            kl = QLabel(k)
            kl.setObjectName("k")
            kl.setFixedWidth(150)
            kl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            g.addWidget(kl, r, 0)
            if isinstance(w, QLabel):
                w.setWordWrap(True)
                w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                if cls:
                    w.setObjectName(cls)
            g.addWidget(w, r, 1)
        g.setColumnStretch(1, 1)
        return f

    def open_with(self, jid: str, what: str, ok_msg: str | None) -> None:
        if ok_msg:
            self.toast(ok_msg)

        def work() -> None:
            try:
                err = self.engine.open_with(jid, what)
            except Exception as e:
                err = f"打不開：{e}"
            if err:
                self.bridge.msg.emit(err)

        threading.Thread(target=work, daemon=True).start()

    def publish_site(self, jid: str) -> None:
        cmd = site_cmd()
        if not cmd:
            return
        self.toast("讀取照片牆…")

        def work() -> None:
            try:
                self.bridge.site.emit(jid, site_run(cmd + ["list"]).get("photos") or [])
            except Exception as e:
                self.bridge.msg.emit(f"讀不到照片牆：{e}")

        threading.Thread(target=work, daemon=True).start()

    def _on_thumb(self, it, data) -> None:
        try:
            pm = QPixmap()
            if pm.loadFromData(data):
                it.setIcon(QIcon(pm.scaled(300, 300, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation)))
        except RuntimeError:
            pass

    def _on_site_list(self, jid: str, photos: list) -> None:
        self.toastw.hide()
        j = next((x for x in self.jobs if x["id"] == jid), None)
        photos = [p for p in photos if not p.get("pano")]
        if j is None or not photos:
            self.toast("照片牆上沒有可以放的照片")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("放上網站")
        dlg.resize(780, 580)
        lay = QVBoxLayout(dlg)
        lst = QListWidget()
        lst.setViewMode(QListWidget.ViewMode.IconMode)
        lst.setIconSize(QSize(150, 150))
        lst.setResizeMode(QListWidget.ResizeMode.Adjust)
        lst.setMovement(QListWidget.Movement.Static)
        lst.setWordWrap(True)
        lst.setSpacing(6)
        lay.addWidget(lst, 1)
        stem = Path(j.get("name") or "").stem.lower()
        pick = None
        items = []
        for p in photos:
            label = p.get("caption") or Path(p.get("name") or "").stem or p["id"]
            if p.get("album"):
                label += "\n" + p["album"]
            if p.get("has3d"):
                label += "\n已有 3D"
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.UserRole, p)
            it.setSizeHint(QSize(170, 214))
            lst.addItem(it)
            items.append((it, p.get("thumb")))
            if pick is None and stem and Path(p.get("name") or "").stem.lower() == stem:
                pick = it
        if pick is not None:
            lst.setCurrentItem(pick)
            lst.scrollToItem(pick)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("取消")
        ok = QPushButton("放上去")
        ok.setObjectName("primary")
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)
        cancel.clicked.connect(dlg.reject)
        ok.clicked.connect(dlg.accept)
        lst.itemDoubleClicked.connect(lambda _: dlg.accept())
        alive = [True]

        def thumbs() -> None:
            import urllib.request

            for it, url in items:
                if not alive[0]:
                    return
                if not url:
                    continue
                try:
                    data = urllib.request.urlopen(url, timeout=20).read()
                except Exception:
                    continue
                self.bridge.thumb.emit(it, data)

        threading.Thread(target=thumbs, daemon=True).start()
        res = dlg.exec()
        alive[0] = False
        cur = lst.currentItem()
        if res != QDialog.DialogCode.Accepted or cur is None:
            return
        p = cur.data(Qt.ItemDataRole.UserRole)
        if p.get("has3d"):
            box = QMessageBox(self)
            box.setWindowTitle("放上網站")
            box.setText("這張已經有 3D 了，要換成這一份嗎？")
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.button(QMessageBox.StandardButton.Yes).setText("換掉")
            box.button(QMessageBox.StandardButton.No).setText("取消")
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
        d = JOBS / jid
        cmd = site_cmd()
        self.toast("放上網站中…", 120000)

        def work() -> None:
            try:
                r = site_run(cmd + ["publish", "--ply", str(d / "gaussians.ply"), "--job", str(d / "job.json"),
                                    "--photo", p["id"]], lambda m: self.bridge.msg.emit(m.get("text") or "…"))
                self.bridge.msg.emit(f"已放上網站（{r.get('bytes', 0) / 1e6:.1f} MB）")
            except Exception as e:
                self.bridge.msg.emit(f"放不上去：{e}")

        threading.Thread(target=work, daemon=True).start()

    def _release_media(self, jid: str) -> None:
        if self.sel == jid:
            for c in (self.cPhoto, self.cDepth, self.cBlend, self.cColor, self.cDepthV, self.cPoints):
                c.release()
            self.view.set_job(None)
            self._view_key = None

    def remove(self, jid: str) -> None:
        j = next((x for x in self.jobs if x["id"] == jid), None)
        if j is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle("移除")
        box.setText(f"把「{j['name']}」移除？\n整個資料夾（3D、影片、Blender 檔）會丟到資源回收筒，要的話還能從那裡拿回來。")
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText("移除")
        box.button(QMessageBox.StandardButton.No).setText("取消")
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self.detached.add(jid)
        self._release_media(jid)

        def work() -> None:
            try:
                err = self.engine.remove(jid)
            except Exception as e:
                err = f"移除不了：{e}"
            self.bridge.removed.emit(jid, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_removed(self, jid: str, err) -> None:
        j = self.engine.JOBLIST.get(jid)
        if not err and j is not None and j.get("removing"):
            self.pending_remove.add(jid)
        else:
            self.detached.discard(jid)
        if err:
            self.toast(err, 7000)
        self.refresh()

    def rerun(self, jid: str, f35: float | None) -> None:
        j = next((x for x in self.jobs if x["id"] == jid), None)
        if j and (j.get("hires") or {}).get("state") == "done":
            box = QMessageBox(self)
            box.setWindowTitle("重算")
            box.setText("換焦距會重算 3D，做好的高精細版也會一起刪掉（它是照現在的焦距做的），之後要再按一次「做高精細版」。要繼續嗎？")
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.button(QMessageBox.StandardButton.Yes).setText("重算")
            box.button(QMessageBox.StandardButton.No).setText("取消")
            if box.exec() != QMessageBox.StandardButton.Yes:
                return
        self._release_media(jid)
        err = self.engine.rerun(jid, f35)
        self.toast(err or "重新排隊了")
        self.refresh()

    def pick(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "選照片", str(Path.home() / "Desktop"),
                                                "照片 (*.jpg *.jpeg *.png *.tif *.tiff *.heic *.heif *.webp *.bmp)")
        if files:
            self.add_paths([Path(f) for f in files])

    def add_paths(self, paths: list[Path]) -> None:
        if not paths:
            return
        self.adding += 1
        self.tSub.setText("加入照片…")

        def work() -> None:
            first, errs, bad = None, [], []
            try:
                files: list[Path] = []
                for p in paths:
                    if p.is_dir():
                        files += sorted(x for x in p.rglob("*") if x.is_file())
                    elif p.is_file():
                        files.append(p)
                bad = [f.name for f in files if f.suffix.lower() not in PHOTO_EXTS]
                for f in (f for f in files if f.suffix.lower() in PHOTO_EXTS):
                    try:
                        job, err = self.engine.add_photo(f)
                    except Exception as e:
                        job, err = None, str(e)
                    if err:
                        errs.append(f"{f.name}：{err}")
                    elif first is None:
                        first = job["id"]
            except Exception as e:
                errs.append(str(e))
            finally:
                self.bridge.added.emit((first, errs, bad))

        threading.Thread(target=work, daemon=True).start()

    def _on_added(self, res) -> None:
        first, errs, bad = res
        self.adding = max(0, self.adding - 1)
        msgs = []
        if bad:
            names = "、".join(bad[:4]) + ("…" if len(bad) > 4 else "")
            msgs.append(f"這些不是支援的照片格式，跳過：{names}（RAW 檔請先轉成 JPEG）")
        if errs:
            msgs.append("；".join(errs[:3]))
        if msgs:
            self.toast("\n".join(msgs), 7000)
        cur = self.cur()
        if first and (cur is None or cur["state"] == "done" or cur["state"] == "error"):
            self.sel = first
        self.refresh()

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self.overlay.setGeometry(self.rect())
            self.overlay.show()
            self.overlay.raise_()

    def dragLeaveEvent(self, e) -> None:
        self.overlay.hide()

    def dropEvent(self, e) -> None:
        self.overlay.hide()
        paths = [Path(u.toLocalFile()) for u in e.mimeData().urls() if u.isLocalFile()]
        if paths:
            e.acceptProposedAction()
            self.add_paths(paths)

    def closeEvent(self, e) -> None:
        n = self.engine.busy_count() + self.adding
        if n:
            box = QMessageBox(self)
            box.setWindowTitle("照片轉 3D")
            box.setText(f"還有 {n} 張在算。\n現在關掉會中斷，下次打開會接著算。")
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.button(QMessageBox.StandardButton.Yes).setText("關掉")
            box.button(QMessageBox.StandardButton.No).setText("繼續算")
            if box.exec() != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
        save_geometry(self)
        self.view.shutdown()
        for c in (self.cColor, self.cDepthV, self.cPoints):
            c.release()
        self.engine.stop_all()
        e.accept()


def save_geometry(w: QMainWindow) -> None:
    try:
        g = w.normalGeometry()
        (JOBS / "window.json").write_text(json.dumps({"x": g.x(), "y": g.y(), "w": g.width(), "h": g.height(),
                                                      "max": w.isMaximized()}), encoding="utf-8")
    except OSError:
        pass


def restore_geometry(w: QMainWindow, app: QApplication) -> None:
    scr = app.primaryScreen().availableGeometry()
    try:
        g = json.loads((JOBS / "window.json").read_text(encoding="utf-8"))
        r = (g["x"], g["y"], g["w"], g["h"])
        if any(s.availableGeometry().intersects(w.geometry().__class__(*r)) for s in app.screens()):
            w.setGeometry(*r)
            if g.get("max"):
                w.showMaximized()
                return
            w.show()
            return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    ww, hh = min(1400, int(scr.width() * 0.92)), min(900, int(scr.height() * 0.9))
    w.setGeometry(scr.x() + (scr.width() - ww) // 2, scr.y() + (scr.height() - hh) // 2, ww, hh)
    w.show()


_LOCK_FILE = None


def take_lock() -> bool:
    global _LOCK_FILE
    f = open(JOBS / "server.lock", "a+b")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        return False
    _LOCK_FILE = f
    return True


def main() -> int:
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass
    app = QApplication(sys.argv)
    app.setApplicationName("照片轉 3D")
    app.setWindowIcon(QIcon(str(APP / "icon.ico")))
    args = [str(Path(a).resolve()) for a in sys.argv[1:] if not a.startswith("--")]
    deadline = time.time() + 15
    while True:
        sock = QLocalSocket()
        sock.connectToServer(APP_ID)
        if sock.waitForConnected(500):
            try:
                ctypes.windll.user32.AllowSetForegroundWindow(-1)
            except Exception:
                pass
            sock.write(json.dumps(args).encode("utf-8"))
            while sock.bytesToWrite() > 0 and time.time() < deadline:
                sock.waitForBytesWritten(500)
            sent = sock.bytesToWrite() == 0
            sock.disconnectFromServer()
            if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                sock.waitForDisconnected(2000)
            if not sent:
                QMessageBox.information(None, "照片轉 3D", "照片轉 3D 正在忙，這幾張沒交過去，等一下再拖一次。")
            return 0
        if take_lock():
            break
        if time.time() > deadline:
            QMessageBox.information(None, "照片轉 3D", "舊版的照片轉 3D 還在背景跑，等它跑完（約一分鐘）再打開。")
            return 0
        time.sleep(0.3)
    app.setStyleSheet(QSS)
    import engine

    engine.start()
    win = Main(engine)
    restore_geometry(win, app)
    QLocalServer.removeServer(APP_ID)
    server = QLocalServer()

    def on_conn() -> None:
        c = server.nextPendingConnection()
        buf = bytearray()

        def read() -> None:
            buf.extend(bytes(c.readAll()))

        def done() -> None:
            read()
            try:
                paths = json.loads(bytes(buf).decode("utf-8") or "[]")
            except ValueError:
                paths = []
            if win.isMinimized():
                win.setWindowState(win.windowState() & ~Qt.WindowState.WindowMinimized)
            win.show()
            win.raise_()
            win.activateWindow()
            if paths:
                win.add_paths([Path(p) for p in paths])
            c.deleteLater()

        c.readyRead.connect(read)
        c.disconnected.connect(done)

    server.newConnection.connect(on_conn)
    server.listen(APP_ID)
    if args:
        win.add_paths([Path(a) for a in args])
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
