"""Non-modal, live-IPR Maya-style HSV Color Wheel & History popup for StormShade."""

from __future__ import annotations

import math
from typing import Callable

from .qt_compat import QtCore, QtGui, QtWidgets, shiboken

# Shared session color history (persists while StormShade stays open in Maya)
_COLOR_HISTORY: list[tuple[float, float, float]] = [
    (1.0, 0.0, 0.0),
    (1.0, 1.0, 0.0),
    (0.0, 1.0, 0.0),
    (0.0, 1.0, 1.0),
    (0.0, 0.0, 1.0),
    (1.0, 0.0, 1.0),
    (1.0, 1.0, 1.0),
    (0.75, 0.75, 0.75),
    (0.5, 0.5, 0.5),
    (0.25, 0.25, 0.25),
    (0.0, 0.0, 0.0),
]
_MAX_HISTORY = 16
_ACTIVE_POPUP: "MayaLiveColorPopup | None" = None


def _push_history(rgb: tuple[float, float, float]) -> None:
    clamped = (
        max(0.0, min(1.0, float(rgb[0]))),
        max(0.0, min(1.0, float(rgb[1]))),
        max(0.0, min(1.0, float(rgb[2]))),
    )
    for existing in _COLOR_HISTORY:
        if (
            abs(existing[0] - clamped[0]) < 0.008
            and abs(existing[1] - clamped[1]) < 0.008
            and abs(existing[2] - clamped[2]) < 0.008
        ):
            return
    _COLOR_HISTORY.insert(0, clamped)
    if len(_COLOR_HISTORY) > _MAX_HISTORY:
        del _COLOR_HISTORY[_MAX_HISTORY:]


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[float, float, float]:
    c = QtGui.QColor.fromHsvF(h % 1.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, v)))
    return float(c.redF()), float(c.greenF()), float(c.blueF())


def _rgb_to_hsv(r: float, g: float, b: float) -> tuple[float, float, float]:
    c = QtGui.QColor.fromRgbF(
        max(0.0, min(1.0, r)),
        max(0.0, min(1.0, g)),
        max(0.0, min(1.0, b)),
    )
    h = c.hsvHueF()
    return (0.0 if h < 0.0 else float(h)), float(c.hsvSaturationF()), float(c.valueF())


class _HsvWheelWidget(QtWidgets.QWidget):
    """Crisp Maya-style hue ring + inner saturation/value square."""

    hsv_changed = QtCore.Signal(float, float, float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(166, 166)
        self._h = 0.0
        self._s = 0.0
        self._v = 0.5
        self._drag_mode: str = ""
        self._ring_outer = 78.0
        self._ring_inner = 60.0
        self._sv_half = 40.0
        self._wheel_pix: QtGui.QPixmap | None = None
        self._build_wheel_pixmap()

    def set_hsv(self, h: float, s: float, v: float) -> None:
        self._h = h % 1.0
        self._s = max(0.0, min(1.0, s))
        self._v = max(0.0, min(1.0, v))
        self.update()

    def _build_wheel_pixmap(self) -> None:
        sz = 166
        img = QtGui.QImage(sz, sz, QtGui.QImage.Format_ARGB32_Premultiplied)
        img.fill(QtCore.Qt.transparent)
        p = QtGui.QPainter(img)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        cx, cy = sz * 0.5, sz * 0.5
        # Conical hue gradient ring
        grad = QtGui.QConicalGradient(cx, cy, 0.0)
        for step in range(13):
            t = step / 12.0
            grad.setColorAt(t, QtGui.QColor.fromHsvF(t % 1.0, 1.0, 1.0))
        pen_w = self._ring_outer - self._ring_inner
        mid_r = (self._ring_outer + self._ring_inner) * 0.5
        p.setPen(QtGui.QPen(QtGui.QBrush(grad), pen_w))
        p.setBrush(QtCore.Qt.NoBrush)
        p.drawEllipse(QtCore.QPointF(cx, cy), mid_r, mid_r)
        # Subtle inner/outer dark rim
        p.setPen(QtGui.QPen(QtGui.QColor("#1E1E1E"), 1.0))
        p.drawEllipse(QtCore.QPointF(cx, cy), self._ring_outer, self._ring_outer)
        p.drawEllipse(QtCore.QPointF(cx, cy), self._ring_inner, self._ring_inner)
        p.end()
        self._wheel_pix = QtGui.QPixmap.fromImage(img)

    def _sv_rect(self) -> QtCore.QRectF:
        cx, cy = self.width() * 0.5, self.height() * 0.5
        hs = self._sv_half
        return QtCore.QRectF(cx - hs, cy - hs, hs * 2.0, hs * 2.0)

    def _update_from_pos(self, pos: QtCore.QPointF, mode: str) -> None:
        cx, cy = self.width() * 0.5, self.height() * 0.5
        if mode == "hue":
            ang = math.atan2(-(pos.y() - cy), pos.x() - cx)
            h = (ang / (2.0 * math.pi)) % 1.0
            self._h = h
            self.update()
            self.hsv_changed.emit(self._h, self._s, self._v)
        elif mode == "sv":
            r = self._sv_rect()
            s = max(0.0, min(1.0, (pos.x() - r.left()) / r.width()))
            v = max(0.0, min(1.0, 1.0 - (pos.y() - r.top()) / r.height()))
            self._s = s
            self._v = v
            self.update()
            self.hsv_changed.emit(self._h, self._s, self._v)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.LeftButton:
            return
        pos = event.position() if hasattr(event, "position") else QtCore.QPointF(event.pos())
        if self._sv_rect().contains(pos):
            self._drag_mode = "sv"
            self._update_from_pos(pos, "sv")
            event.accept()
            return
        cx, cy = self.width() * 0.5, self.height() * 0.5
        d = math.hypot(pos.x() - cx, pos.y() - cy)
        if self._ring_inner - 4.0 <= d <= self._ring_outer + 4.0:
            self._drag_mode = "hue"
            self._update_from_pos(pos, "hue")
            event.accept()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if not self._drag_mode:
            return
        pos = event.position() if hasattr(event, "position") else QtCore.QPointF(event.pos())
        self._update_from_pos(pos, self._drag_mode)
        event.accept()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        self._drag_mode = ""
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        if self._wheel_pix is not None:
            p.drawPixmap(0, 0, self._wheel_pix)

        # Draw SV square
        r = self._sv_rect()
        pure = QtGui.QColor.fromHsvF(self._h, 1.0, 1.0)
        h_grad = QtGui.QLinearGradient(r.left(), r.top(), r.right(), r.top())
        h_grad.setColorAt(0.0, QtGui.QColor(255, 255, 255))
        h_grad.setColorAt(1.0, pure)
        p.fillRect(r, h_grad)

        v_grad = QtGui.QLinearGradient(r.left(), r.top(), r.left(), r.bottom())
        v_grad.setColorAt(0.0, QtGui.QColor(0, 0, 0, 0))
        v_grad.setColorAt(1.0, QtGui.QColor(0, 0, 0, 255))
        p.fillRect(r, v_grad)

        p.setPen(QtGui.QPen(QtGui.QColor("#1A1A1A"), 1.0))
        p.setBrush(QtCore.Qt.NoBrush)
        p.drawRect(r)

        # Hue tick indicator on ring
        cx, cy = self.width() * 0.5, self.height() * 0.5
        ang = self._h * 2.0 * math.pi
        p.setPen(QtGui.QPen(QtGui.QColor("#111111"), 2.2))
        p.drawLine(
            QtCore.QPointF(cx + math.cos(ang) * self._ring_inner, cy - math.sin(ang) * self._ring_inner),
            QtCore.QPointF(cx + math.cos(ang) * self._ring_outer, cy - math.sin(ang) * self._ring_outer),
        )

        # SV crosshair box
        sx = r.left() + self._s * r.width()
        sy = r.top() + (1.0 - self._v) * r.height()
        p.setPen(QtGui.QPen(QtGui.QColor("#000000"), 2.0))
        p.drawRect(QtCore.QRectF(sx - 3.5, sy - 3.5, 7.0, 7.0))
        p.setPen(QtGui.QPen(QtGui.QColor("#FFFFFF"), 1.0))
        p.drawRect(QtCore.QRectF(sx - 2.5, sy - 2.5, 5.0, 5.0))
        p.end()


class _ColorGradientBar(QtWidgets.QWidget):
    """Smooth horizontal gradient slider bar for live H / S / V / R / G / B dragging."""

    value_changed = QtCore.Signal(float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedHeight(18)
        self.setMinimumWidth(140)
        self._val = 0.0
        self._stops: list[tuple[float, QtGui.QColor]] = [
            (0.0, QtGui.QColor(0, 0, 0)),
            (1.0, QtGui.QColor(255, 255, 255)),
        ]
        self._dragging = False

    def set_state(self, val: float, stops: list[tuple[float, QtGui.QColor]]) -> None:
        self._val = max(0.0, min(1.0, float(val)))
        self._stops = stops
        self.update()

    def _emit_from_x(self, x: float) -> None:
        w = max(1.0, float(self.width() - 4))
        v = max(0.0, min(1.0, (x - 2.0) / w))
        self._val = v
        self.update()
        self.value_changed.emit(v)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            self._dragging = True
            px = event.position().x() if hasattr(event, "position") else float(event.pos().x())
            self._emit_from_x(px)
            event.accept()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._dragging:
            px = event.position().x() if hasattr(event, "position") else float(event.pos().x())
            self._emit_from_x(px)
            event.accept()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        self._dragging = False
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        rect = QtCore.QRectF(1.0, 2.0, self.width() - 2.0, self.height() - 4.0)
        grad = QtGui.QLinearGradient(rect.left(), 0.0, rect.right(), 0.0)
        for pos, col in self._stops:
            grad.setColorAt(max(0.0, min(1.0, pos)), col)
        p.fillRect(rect, grad)
        p.setPen(QtGui.QPen(QtGui.QColor("#1D1D1D"), 1.0))
        p.drawRect(rect)

        hx = rect.left() + self._val * rect.width()
        p.setPen(QtGui.QPen(QtGui.QColor("#000000"), 3.0))
        p.drawLine(QtCore.QPointF(hx, 1.0), QtCore.QPointF(hx, self.height() - 1.0))
        p.setPen(QtGui.QPen(QtGui.QColor("#FFFFFF"), 1.2))
        p.drawLine(QtCore.QPointF(hx, 1.0), QtCore.QPointF(hx, self.height() - 1.0))
        p.end()


class _ColorPopupGuardFilter(QtCore.QObject):
    """Close MayaLiveColorPopup automatically when clicking anywhere outside it."""

    def __init__(self, popup: "MayaLiveColorPopup") -> None:
        super().__init__(popup)
        self._popup = popup

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:  # type: ignore[override]
        popup = self._popup
        if not popup.isVisible():
            return False
        etype = event.type()
        if etype == QtCore.QEvent.MouseButtonPress:
            gp = QtGui.QCursor.pos()
            if popup.frameGeometry().contains(gp):
                return False
            # Allow clicking inside the HSV/RGB dropdown popup list
            combo_view = popup._mode_cb.view()
            if combo_view is not None and combo_view.isVisible():
                cv_top = combo_view.window()
                if cv_top is not None and cv_top.frameGeometry().contains(gp):
                    return False
            popup.close()
        elif etype == QtCore.QEvent.KeyPress and getattr(event, "key", lambda: None)() == QtCore.Qt.Key_Escape:
            popup.close()
            return True
        return False


class MayaLiveColorPopup(QtWidgets.QFrame):
    """Modeless Maya-style floating color picker that updates shader plugs & IPR live while dragging."""

    def __init__(
        self,
        initial_rgb: tuple[float, float, float],
        on_change: Callable[[list[float]], None],
        title: str = "Color",
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_change = on_change
        self._orig_rgb = (
            max(0.0, float(initial_rgb[0])),
            max(0.0, float(initial_rgb[1])),
            max(0.0, float(initial_rgb[2])),
        )
        self._rgb = list(self._orig_rgb)
        self._h, self._s, self._v = _rgb_to_hsv(self._orig_rgb[0], self._orig_rgb[1], self._orig_rgb[2])
        self._mode = "HSV"
        self._syncing = False
        self._guard_filter: _ColorPopupGuardFilter | None = None

        self.setWindowFlags(QtCore.Qt.Tool | QtCore.Qt.FramelessWindowHint | QtCore.Qt.WindowStaysOnTopHint)
        self.setStyleSheet(
            "MayaLiveColorPopup { background-color: #3B3B3B; border: 1px solid #1E1E1E; }"
            "QLabel { color: #DCDCDC; font-size: 11px; background: transparent; }"
            "QDoubleSpinBox { background-color: #2B2B2B; color: #F0F0F0; border: 1px solid #525252; "
            "border-radius: 2px; padding: 1px 4px; font-size: 11px; min-width: 56px; }"
            "QComboBox { background-color: #2B2B2B; color: #F0F0F0; border: 1px solid #525252; "
            "border-radius: 2px; padding: 2px 6px; font-size: 11px; }"
            "QPushButton { background-color: #4A4A4A; color: #EAEAEA; border: 1px solid #242424; "
            "border-radius: 2px; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:hover { background-color: #5A5A5A; }"
        )
        self._drag_offset: QtCore.QPoint | None = None

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 8)
        outer.setSpacing(6)

        # Compact draggable title row
        hdr = QtWidgets.QHBoxLayout()
        hdr.setSpacing(4)
        self._title_lbl = QtWidgets.QLabel(title)
        self._title_lbl.setStyleSheet("color: #B8C4D0; font-size: 11px; font-weight: 600;")
        hdr.addWidget(self._title_lbl, 1)

        btn_rev = QtWidgets.QPushButton("Revert")
        btn_rev.setFixedHeight(20)
        btn_rev.setToolTip("Restore original color")
        btn_rev.clicked.connect(self._revert_color)
        hdr.addWidget(btn_rev)

        btn_close = QtWidgets.QPushButton("×")
        btn_close.setFixedSize(20, 20)
        btn_close.setStyleSheet("padding: 0px; font-weight: 700;")
        btn_close.clicked.connect(self.close)
        hdr.addWidget(btn_close)
        outer.addLayout(hdr)

        body = QtWidgets.QHBoxLayout()
        body.setSpacing(10)

        # Left column: Swatch + Color History + Live sliders
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(6)

        hist_top = QtWidgets.QHBoxLayout()
        hist_top.setSpacing(6)

        self._swatch_btn = QtWidgets.QFrame()
        self._swatch_btn.setFixedSize(56, 48)
        self._swatch_btn.setStyleSheet("border: 1px solid #1C1C1C;")
        hist_top.addWidget(self._swatch_btn)

        grid = QtWidgets.QGridLayout()
        grid.setSpacing(2)
        self._hist_btns: list[QtWidgets.QPushButton] = []
        for idx in range(_MAX_HISTORY):
            b = QtWidgets.QPushButton()
            b.setFixedSize(16, 16)
            b.setCursor(QtCore.Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=idx: self._pick_history(i))
            self._hist_btns.append(b)
            grid.addWidget(b, idx // 8, idx % 8)
        hist_top.addLayout(grid)
        hist_top.addStretch(1)
        left.addLayout(hist_top)

        # 3 live channel rows (H/S/V or R/G/B)
        self._ch_labels: list[QtWidgets.QLabel] = []
        self._ch_spins: list[QtWidgets.QDoubleSpinBox] = []
        self._ch_bars: list[_ColorGradientBar] = []
        for i in range(3):
            row = QtWidgets.QHBoxLayout()
            row.setSpacing(5)
            lbl = QtWidgets.QLabel(["H:", "S:", "V:"][i])
            lbl.setFixedWidth(14)
            spin = QtWidgets.QDoubleSpinBox()
            spin.setDecimals(3)
            spin.setSingleStep(0.01)
            spin.setRange(0.0, 360.0 if i == 0 else 10.0)
            spin.valueChanged.connect(lambda val, ch=i: self._on_spin_changed(ch, val))
            bar = _ColorGradientBar()
            bar.value_changed.connect(lambda val, ch=i: self._on_bar_changed(ch, val))
            self._ch_labels.append(lbl)
            self._ch_spins.append(spin)
            self._ch_bars.append(bar)
            row.addWidget(lbl)
            row.addWidget(spin)
            row.addWidget(bar, 1)
            left.addLayout(row)

        body.addLayout(left, 1)

        # Right column: HSV Color Wheel + HSV/RGB mode selector
        right = QtWidgets.QVBoxLayout()
        right.setSpacing(6)
        self._wheel = _HsvWheelWidget()
        self._wheel.hsv_changed.connect(self._on_wheel_changed)
        right.addWidget(self._wheel, 0, QtCore.Qt.AlignCenter)

        self._mode_cb = QtWidgets.QComboBox()
        self._mode_cb.addItems(["HSV", "RGB"])
        self._mode_cb.currentTextChanged.connect(self._on_mode_changed)
        right.addWidget(self._mode_cb)
        body.addLayout(right)

        outer.addLayout(body)
        self._refresh_history_swatches()
        self._sync_ui(emit=False)
        self.adjustSize()

    def _refresh_history_swatches(self) -> None:
        for i, btn in enumerate(self._hist_btns):
            if i < len(_COLOR_HISTORY):
                r, g, b = _COLOR_HISTORY[i]
                btn.setStyleSheet(
                    f"background-color: rgb({int(r*255)}, {int(g*255)}, {int(b*255)}); border: 1px solid #1C1C1C;"
                )
                btn.setEnabled(True)
            else:
                btn.setStyleSheet("background-color: #2E2E2E; border: 1px solid #4A4A4A;")
                btn.setEnabled(False)

    def _pick_history(self, idx: int) -> None:
        if idx < len(_COLOR_HISTORY):
            r, g, b = _COLOR_HISTORY[idx]
            self._rgb = [r, g, b]
            self._h, self._s, self._v = _rgb_to_hsv(r, g, b)
            self._sync_ui(emit=True)

    def _revert_color(self) -> None:
        self._rgb = list(self._orig_rgb)
        self._h, self._s, self._v = _rgb_to_hsv(self._orig_rgb[0], self._orig_rgb[1], self._orig_rgb[2])
        self._sync_ui(emit=True)

    def _on_mode_changed(self, mode: str) -> None:
        self._mode = mode
        self._sync_ui(emit=False)

    def _on_wheel_changed(self, h: float, s: float, v: float) -> None:
        self._h, self._s, self._v = h, s, v
        r, g, b = _hsv_to_rgb(h, s, v)
        self._rgb = [r, g, b]
        self._sync_ui(emit=True)

    def _on_spin_changed(self, ch: int, val: float) -> None:
        if self._syncing:
            return
        if self._mode == "HSV":
            if ch == 0:
                self._h = (val / 360.0) % 1.0
            elif ch == 1:
                self._s = max(0.0, min(1.0, val))
            else:
                self._v = max(0.0, min(1.0, val))
            r, g, b = _hsv_to_rgb(self._h, self._s, self._v)
            self._rgb = [r, g, b]
        else:
            self._rgb[ch] = max(0.0, float(val))
            self._h, self._s, self._v = _rgb_to_hsv(self._rgb[0], self._rgb[1], self._rgb[2])
        self._sync_ui(emit=True)

    def _on_bar_changed(self, ch: int, norm_val: float) -> None:
        if self._mode == "HSV":
            if ch == 0:
                self._h = norm_val % 1.0
            elif ch == 1:
                self._s = norm_val
            else:
                self._v = norm_val
            r, g, b = _hsv_to_rgb(self._h, self._s, self._v)
            self._rgb = [r, g, b]
        else:
            self._rgb[ch] = norm_val
            self._h, self._s, self._v = _rgb_to_hsv(self._rgb[0], self._rgb[1], self._rgb[2])
        self._sync_ui(emit=True)

    def _sync_ui(self, emit: bool = False) -> None:
        self._syncing = True
        try:
            r, g, b = (
                max(0.0, min(1.0, self._rgb[0])),
                max(0.0, min(1.0, self._rgb[1])),
                max(0.0, min(1.0, self._rgb[2])),
            )
            self._swatch_btn.setStyleSheet(
                f"background-color: rgb({int(r*255)}, {int(g*255)}, {int(b*255)}); border: 1px solid #1C1C1C;"
            )
            self._wheel.set_hsv(self._h, self._s, self._v)

            if self._mode == "HSV":
                labels = ("H:", "S:", "V:")
                ranges = ((0.0, 360.0), (0.0, 1.0), (0.0, 1.0))
                vals = (self._h * 360.0, self._s, self._v)
                h_stops = [(i / 6.0, QtGui.QColor.fromHsvF((i / 6.0) % 1.0, 1.0, 1.0)) for i in range(7)]
                s_stops = [
                    (0.0, QtGui.QColor.fromHsvF(self._h, 0.0, max(0.15, self._v))),
                    (1.0, QtGui.QColor.fromHsvF(self._h, 1.0, max(0.15, self._v))),
                ]
                v_stops = [
                    (0.0, QtGui.QColor(0, 0, 0)),
                    (1.0, QtGui.QColor.fromHsvF(self._h, self._s, 1.0)),
                ]
                bar_specs = ((self._h, h_stops), (self._s, s_stops), (self._v, v_stops))
            else:
                labels = ("R:", "G:", "B:")
                ranges = ((0.0, 10.0), (0.0, 10.0), (0.0, 10.0))
                vals = (self._rgb[0], self._rgb[1], self._rgb[2])
                bar_specs = (
                    (r, [(0.0, QtGui.QColor(0, int(g * 255), int(b * 255))), (1.0, QtGui.QColor(255, int(g * 255), int(b * 255)))]),
                    (g, [(0.0, QtGui.QColor(int(r * 255), 0, int(b * 255))), (1.0, QtGui.QColor(int(r * 255), 255, int(b * 255)))]),
                    (b, [(0.0, QtGui.QColor(int(r * 255), int(g * 255), 0)), (1.0, QtGui.QColor(int(r * 255), int(g * 255), 255))]),
                )

            for i in range(3):
                self._ch_labels[i].setText(labels[i])
                self._ch_spins[i].setRange(ranges[i][0], ranges[i][1])
                self._ch_spins[i].setSingleStep(1.0 if (self._mode == "HSV" and i == 0) else 0.01)
                self._ch_spins[i].setValue(vals[i])
                self._ch_bars[i].set_state(bar_specs[i][0], bar_specs[i][1])
        finally:
            self._syncing = False

        if emit and self._on_change is not None:
            self._on_change(list(self._rgb))

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._drag_offset = gp - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & QtCore.Qt.LeftButton):
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self.move(gp - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() == QtCore.Qt.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        app = QtWidgets.QApplication.instance()
        if app is not None and self._guard_filter is None:
            self._guard_filter = _ColorPopupGuardFilter(self)
            app.installEventFilter(self._guard_filter)

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        global _ACTIVE_POPUP
        if self._guard_filter is not None:
            app = QtWidgets.QApplication.instance()
            if app is not None:
                try:
                    app.removeEventFilter(self._guard_filter)
                except Exception:
                    pass
            self._guard_filter = None
        _push_history((self._rgb[0], self._rgb[1], self._rgb[2]))
        if _ACTIVE_POPUP is self:
            _ACTIVE_POPUP = None
        super().closeEvent(event)


def open_live_color_popup(
    initial_rgb: tuple[float, float, float],
    on_change: Callable[[list[float]], None],
    title: str = "Color",
    anchor_pos: QtCore.QPoint | None = None,
    parent: QtWidgets.QWidget | None = None,
) -> MayaLiveColorPopup:
    """Open (replacing any previous instance) a live non-modal Maya-style HSV color wheel popup."""
    global _ACTIVE_POPUP
    if _ACTIVE_POPUP is not None and shiboken.isValid(_ACTIVE_POPUP):
        try:
            _ACTIVE_POPUP.close()
        except Exception:
            pass
    popup = MayaLiveColorPopup(initial_rgb, on_change, title=title, parent=parent)
    _ACTIVE_POPUP = popup
    if anchor_pos is not None:
        screen = QtGui.QGuiApplication.screenAt(anchor_pos) or QtWidgets.QApplication.primaryScreen()
        x = anchor_pos.x() - popup.sizeHint().width() - 12
        y = anchor_pos.y() - 24
        if screen is not None:
            sg = screen.availableGeometry()
            if x < sg.left() + 6:
                x = anchor_pos.x() + 18
            x = max(sg.left() + 6, min(sg.right() - popup.sizeHint().width() - 6, x))
            y = max(sg.top() + 6, min(sg.bottom() - popup.sizeHint().height() - 6, y))
        popup.move(x, y)
    popup.show()
    popup.raise_()
    return popup
