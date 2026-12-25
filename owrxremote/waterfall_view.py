# SPDX-License-Identifier: GPL-3.0-or-later
"""PySide6 interactive waterfall widget fed by WaterfallModel."""

from __future__ import annotations

from PySide6.QtCore import QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .state import Bookmark, TuneState
from .waterfall import WaterfallModel


def _format_tick(freq_hz: float) -> str:
    return f"{freq_hz / 1_000_000.0:.3f} MHz"


class WaterfallWidget(QWidget):
    tuneRequested = Signal(int)
    bookmarkRequested = Signal(object)

    SCALE_HEIGHT = 20
    LABEL_WIDTH = 130

    def __init__(self, model: WaterfallModel, parent=None) -> None:
        super().__init__(parent)
        self.model = model
        self._tune = TuneState()
        self._bookmarks: list[Bookmark] = []
        self._presets: list[Bookmark] = []
        self._labels: list[tuple[QRect, Bookmark]] = []
        self._step_hz: int = 1000
        self._last_gen: int = -1
        self._cached_img: QImage | None = None
        self._drag_x: float | None = None
        self._dragged: bool = False

        self.setMinimumHeight(140)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    def set_tune(self, tune: TuneState) -> None:
        self._tune = tune
        self.update()

    def set_bookmarks(self, bookmarks: list[Bookmark]) -> None:
        self._bookmarks = list(bookmarks)
        self.update()

    def set_presets(self, presets: list[Bookmark]) -> None:
        self._presets = list(presets)
        self.update()

    def _place_labels(self, fm, w: int, lo: float, hi: float) -> list[tuple[QRect, Bookmark]]:
        """Names of bookmarks and presets in view, skipping any that would overlap."""
        labels: list[tuple[QRect, Bookmark]] = []
        right = -1
        marks = [bm for bm in self._bookmarks + self._presets if bm.name and lo <= bm.freq_hz <= hi]
        for bm in sorted(marks, key=lambda m: m.freq_hz):
            tw = min(fm.horizontalAdvance(bm.name), self.LABEL_WIDTH) + 8
            x = max(0, min(w - tw, int(self.model.freq_to_x(bm.freq_hz, w)) - tw // 2))
            if x > right:
                labels.append((QRect(x, self.SCALE_HEIGHT + 8, tw, fm.height() + 2), bm))
                right = x + tw + 2
        return labels

    def _label_at(self, pos) -> Bookmark | None:
        return next((bm for rect, bm in self._labels if rect.contains(pos.toPoint())), None)

    def set_step_hz(self, step_hz: int) -> None:
        self._step_hz = max(1, int(step_hz))

    def _poll(self) -> None:
        gen = self.model.generation
        if gen != self._last_gen:
            self._last_gen = gen
            self._cached_img = None
            self.update()

    def paintEvent(self, event) -> None:
        w = self.width()
        h = self.height()
        wf_h = max(1, h - self.SCALE_HEIGHT)

        p = QPainter(self)
        p.fillRect(0, 0, w, h, QColor(12, 16, 26))

        if self._cached_img is None or self._cached_img.width() != w or self._cached_img.height() != wf_h:
            rgb = self.model.render_rgb(w, wf_h)
            qimg = QImage(rgb.data, w, wf_h, w * 3, QImage.Format_RGB888)
            self._cached_img = qimg.copy()
        p.drawImage(0, self.SCALE_HEIGHT, self._cached_img)

        lo, hi = self.model.span
        if hi > lo:
            # Frequency scale ticks (spaced using actual text width so labels never overlap)
            p.setPen(QColor(180, 195, 220))
            fm = p.fontMetrics()
            sample_w = fm.horizontalAdvance(_format_tick(hi)) + 20
            n_ticks = max(2, min(6, w // max(90, sample_w)))
            last_right = -1000
            for i in range(n_ticks + 1):
                f = lo + (hi - lo) * (i / n_ticks)
                x = int(self.model.freq_to_x(f, w))
                p.drawLine(x, self.SCALE_HEIGHT - 4, x, self.SCALE_HEIGHT)
                label = _format_tick(f)
                tw = fm.horizontalAdvance(label)
                tx = max(2, min(w - tw - 2, x - tw // 2))
                if tx >= last_right + 8:
                    p.drawText(tx, self.SCALE_HEIGHT - 6, label)
                    last_right = tx + tw

            # Bookmark markers
            p.setPen(QColor(90, 220, 140))
            for bm in self._bookmarks + self._presets:
                if lo <= bm.freq_hz <= hi:
                    bx = int(self.model.freq_to_x(bm.freq_hz, w))
                    p.drawLine(bx, self.SCALE_HEIGHT, bx, self.SCALE_HEIGHT + 8)

            # Tuned passband shading & carrier line
            x_lo = self.model.freq_to_x(self._tune.freq_hz + self._tune.low_cut, w)
            x_hi = self.model.freq_to_x(self._tune.freq_hz + self._tune.high_cut, w)
            x_c = self.model.freq_to_x(self._tune.freq_hz, w)
            if 0 <= x_c <= w or (x_lo <= w and x_hi >= 0):
                left = int(max(0, min(x_lo, x_hi)))
                right = int(min(w, max(x_lo, x_hi)))
                p.fillRect(left, self.SCALE_HEIGHT, max(2, right - left), wf_h, QColor(255, 220, 60, 55))
                p.setPen(QPen(QColor(255, 225, 80), 1))
                p.drawLine(int(x_c), self.SCALE_HEIGHT, int(x_c), h)

            self._labels = self._place_labels(fm, w, lo, hi)
            for rect, bm in self._labels:
                p.fillRect(rect, QColor(12, 16, 26, 200))
                p.setPen(QColor(90, 220, 140))
                p.drawText(rect, Qt.AlignCenter, fm.elidedText(bm.name, Qt.ElideRight, rect.width() - 8))

        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_x = event.position().x()
            self._dragged = False

    def mouseMoveEvent(self, event) -> None:
        if self._drag_x is not None and (event.buttons() & Qt.LeftButton):
            dx = event.position().x() - self._drag_x
            if abs(dx) > 4:
                self._dragged = True
                lo, hi = self.model.span
                if hi > lo and self.width() > 0:
                    delta_hz = -(dx / self.width()) * (hi - lo)
                    self.model.pan_hz(delta_hz)
                    self._drag_x = event.position().x()
        elif not event.buttons():
            bm = self._label_at(event.position())
            self.setCursor(Qt.PointingHandCursor if bm else Qt.ArrowCursor)
            self.setToolTip(
                " · ".join(t for t in (bm.name, f"{bm.freq_hz / 1e6:.4f} MHz", bm.modulation.upper()) if t) if bm else ""
            )

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            if not self._dragged:
                bm = self._label_at(event.position())
                f = self.model.x_to_freq(event.position().x(), self.width())
                if bm is not None:
                    self.bookmarkRequested.emit(bm)
                elif f > 0:
                    snapped = int(round(f / self._step_hz) * self._step_hz)
                    self.tuneRequested.emit(snapped)
            self._drag_x = None
            self._dragged = False

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.25 if delta > 0 else 0.8
        anchor = self.model.x_to_freq(event.position().x(), self.width())
        self.model.zoom_by(factor, anchor_hz=anchor)
