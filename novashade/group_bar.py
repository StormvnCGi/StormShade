"""Two-tier Houdini / MaterialX-style Group & Breadcrumb Tab Bar for StormShade."""

from __future__ import annotations

from typing import Callable

from .qt_compat import QAction, QtCore, QtGui, QtWidgets, exec_dialog
from .group_model import DEFAULT_GROUP_COLORS, GroupNode


class _GripHandle(QtWidgets.QWidget):
    """Subtle vertical dotted grip handle (`⋮⋮`) matching the approved StormShade mockup."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedWidth(16)
        self.setSizePolicy(QtWidgets.QSizePolicy.Fixed, QtWidgets.QSizePolicy.Expanding)

    def paintEvent(self, event) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor("#666666"))
        h = self.height()
        cy = h // 2
        for dy in (-6, -2, 2, 6):
            for dx in (5, 9):
                painter.drawEllipse(dx, cy + dy, 2, 2)
        painter.end()


class _RowTabButton(QtWidgets.QWidget):
    """Clean custom tab pill for Group or Shade sub-tab bars."""

    clicked = QtCore.Signal()
    double_clicked = QtCore.Signal()
    close_clicked = QtCore.Signal()
    context_requested = QtCore.Signal(QtCore.QPoint)

    def __init__(
        self,
        title: str,
        active: bool = False,
        accent_color: str = "#E5A93C",
        style_kind: str = "group",  # "group" or "shade"
        closable: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._title = title
        self._active = active
        self._accent = accent_color or "#E5A93C"
        self._style_kind = style_kind
        self._closable = closable
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setAttribute(QtCore.Qt.WA_StyledBackground, True)
        self.setFixedHeight(28 if style_kind == "group" else 26)

        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 8 if closable else 12, 0)
        lay.setSpacing(6)

        if style_kind == "shade":
            self._dot = QtWidgets.QLabel()
            self._dot.setFixedSize(6, 6)
            dot_col = "#CFCFCF" if active else "#666666"
            self._dot.setStyleSheet(
                f"background-color: {dot_col}; border-radius: 3px; border: none;"
            )
            lay.addWidget(self._dot)

        self._lbl = QtWidgets.QLabel(title)
        txt_col = "#EEEEEE" if active else "#B0B0B0"
        weight = "700" if active else "500"
        self._lbl.setStyleSheet(
            f"color: {txt_col}; font-size: 11.5px; font-weight: {weight}; "
            "background: transparent; border: none;"
        )
        lay.addWidget(self._lbl)

        if closable:
            self._close_btn = QtWidgets.QToolButton(self)
            self._close_btn.setText("×")
            self._close_btn.setFixedSize(16, 16)
            self._close_btn.setCursor(QtCore.Qt.PointingHandCursor)
            self._close_btn.setStyleSheet(
                "QToolButton { background: transparent; color: #B0B0B0; border: none; "
                "font-size: 13px; font-weight: 700; padding: 0px; }"
                "QToolButton:hover { color: #FFFFFF; background-color: #5C5C5C; border-radius: 3px; }"
            )
            self._close_btn.clicked.connect(self.close_clicked.emit)
            lay.addWidget(self._close_btn)

        self._apply_qss()

    def _apply_qss(self) -> None:
        if self._style_kind == "group":
            if self._active:
                self.setStyleSheet(
                    "background-color: #484848; border: 1px solid #5E5E5E; "
                    f"border-top: 2px solid {self._accent}; border-bottom: none; "
                    "border-top-left-radius: 3px; border-top-right-radius: 3px;"
                )
            else:
                self.setStyleSheet(
                    "background-color: #3A3A3A; border: 1px solid #4A4A4A; "
                    f"border-top: 2px solid {self._accent}; border-bottom: none; "
                    "border-top-left-radius: 3px; border-top-right-radius: 3px;"
                )
        else:
            if self._active:
                self.setStyleSheet(
                    "background-color: #4E4E4E; border: 1px solid #7A7A7A; border-radius: 3px;"
                )
            else:
                self.setStyleSheet(
                    "background-color: #3B3B3B; border: 1px solid #4A4A4A; border-radius: 3px;"
                )

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent) -> None:
        self.context_requested.emit(event.globalPos())
        event.accept()


class GroupBreadcrumbBar(QtWidgets.QWidget):
    """Sleek two-tier Group/Breadcrumb header bar placed directly above the GraphView stack."""

    root_clicked = QtCore.Signal()
    back_clicked = QtCore.Signal()
    group_clicked = QtCore.Signal(str)
    create_group_clicked = QtCore.Signal()
    create_subgroup_clicked = QtCore.Signal()
    rename_group_requested = QtCore.Signal(str)
    color_group_requested = QtCore.Signal(str, str)
    delete_group_requested = QtCore.Signal(str)
    ungroup_requested = QtCore.Signal(str)

    shade_tab_clicked = QtCore.Signal(int)
    shade_tab_close_requested = QtCore.Signal(int)
    shade_tab_rename_requested = QtCore.Signal(int)
    add_shade_tab_clicked = QtCore.Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WA_StyledBackground, True)
        self.setStyleSheet("background-color: #373737;")

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Row 1 — Group / Breadcrumb bar (pure Maya neutral gray, Saturation = 0)
        row1_wrap = QtWidgets.QWidget(self)
        row1_wrap.setFixedHeight(30)
        row1_wrap.setStyleSheet(
            "background-color: #373737; border-bottom: 1px solid #2B2B2B;"
        )
        self._row1_lay = QtWidgets.QHBoxLayout(row1_wrap)
        self._row1_lay.setContentsMargins(2, 2, 6, 0)
        self._row1_lay.setSpacing(4)
        self._row1_lay.addWidget(_GripHandle(row1_wrap))

        self._back_btn = QtWidgets.QToolButton(row1_wrap)
        self._back_btn.setText("←")
        self._back_btn.setFixedSize(24, 22)
        self._back_btn.setToolTip("Go up one level (U)")
        self._back_btn.setStyleSheet(
            "QToolButton { background-color: #444444; color: #E0E0E0; border: 1px solid #595959; "
            "border-radius: 3px; font-size: 13px; font-weight: 700; }"
            "QToolButton:hover { background-color: #545454; color: #FFFFFF; }"
        )
        self._back_btn.clicked.connect(self.back_clicked.emit)
        self._row1_lay.addWidget(self._back_btn)

        self._group_items_host = QtWidgets.QWidget(row1_wrap)
        self._group_items_lay = QtWidgets.QHBoxLayout(self._group_items_host)
        self._group_items_lay.setContentsMargins(0, 0, 0, 0)
        self._group_items_lay.setSpacing(4)
        self._row1_lay.addWidget(self._group_items_host)

        self._add_group_btn = QtWidgets.QToolButton(row1_wrap)
        self._add_group_btn.setText("+")
        self._add_group_btn.setFixedSize(24, 22)
        self._add_group_btn.setToolTip("Create New Top-Level Group")
        self._add_group_btn.setStyleSheet(
            "QToolButton { background-color: #444444; color: #E0E0E0; border: 1px solid #595959; "
            "border-radius: 3px; font-size: 14px; font-weight: 700; }"
            "QToolButton:hover { background-color: #545454; border-color: #787878; color: #FFFFFF; }"
        )
        self._add_group_btn.clicked.connect(self.create_group_clicked.emit)
        self._row1_lay.addWidget(self._add_group_btn)

        self._row1_lay.addStretch(1)

        outer.addWidget(row1_wrap)

        # Row 2 — Groups / Breadcrumb bar (pure Maya neutral gray, Saturation = 0)
        row2_wrap = QtWidgets.QWidget(self)
        row2_wrap.setFixedHeight(30)
        row2_wrap.setStyleSheet(
            "background-color: #323232; border-bottom: 1px solid #262626;"
        )
        self._row2_lay = QtWidgets.QHBoxLayout(row2_wrap)
        self._row2_lay.setContentsMargins(2, 2, 6, 2)
        self._row2_lay.setSpacing(5)
        self._row2_lay.addWidget(_GripHandle(row2_wrap))

        self._shade_items_host = QtWidgets.QWidget(row2_wrap)
        self._shade_items_lay = QtWidgets.QHBoxLayout(self._shade_items_host)
        self._shade_items_lay.setContentsMargins(0, 0, 0, 0)
        self._shade_items_lay.setSpacing(5)
        self._row2_lay.addWidget(self._shade_items_host)
        self._row2_lay.addStretch(1)

        outer.addWidget(row2_wrap)

    @staticmethod
    def _clear_layout(lay: QtWidgets.QHBoxLayout) -> None:
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _show_group_context_menu(self, group: GroupNode, global_pos: QtCore.QPoint) -> None:
        menu = QtWidgets.QMenu(self)
        act_ren = QAction("Rename Group...", menu)
        act_ren.triggered.connect(lambda: self.rename_group_requested.emit(group.id))
        menu.addAction(act_ren)

        m_col = menu.addMenu("Accent Color")
        for hx in DEFAULT_GROUP_COLORS:
            act_c = QAction(hx, m_col)
            pix = QtGui.QPixmap(12, 12)
            pix.fill(QtGui.QColor(hx))
            act_c.setIcon(QtGui.QIcon(pix))
            act_c.triggered.connect(lambda _=False, gid=group.id, c=hx: self.color_group_requested.emit(gid, c))
            m_col.addAction(act_c)
        act_custom = QAction("Custom Color...", m_col)

        def _pick() -> None:
            dlg = QtWidgets.QColorDialog(QtGui.QColor(group.color or "#E5A93C"), self)
            dlg.setWindowTitle("Group Accent Color")
            if exec_dialog(dlg) and dlg.currentColor().isValid():
                self.color_group_requested.emit(group.id, dlg.currentColor().name())

        act_custom.triggered.connect(_pick)
        m_col.addAction(act_custom)

        if not group.is_root_group:
            menu.addSeparator()
            act_ug = QAction("Ungroup (Ctrl+Shift+G)", menu)
            act_ug.triggered.connect(lambda: self.ungroup_requested.emit(group.id))
            menu.addAction(act_ug)

        menu.addSeparator()
        act_del = QAction("Delete Group (Keep Nodes)", menu)
        act_del.triggered.connect(lambda: self.delete_group_requested.emit(group.id))
        menu.addAction(act_del)

        if hasattr(menu, "exec"):
            menu.exec(global_pos)
        else:
            menu.exec_(global_pos)

    def refresh(
        self,
        root_groups: list[GroupNode],
        breadcrumb: list[GroupNode],
        tab_titles: list[str],
        active_tab_idx: int,
    ) -> None:
        self._clear_layout(self._group_items_lay)
        self._clear_layout(self._shade_items_lay)

        in_group = bool(breadcrumb)
        # Back button lives on Row 2 (hierarchy breadcrumb bar)
        self._back_btn.setVisible(False)

        # Row 1 — Top-most level: `Root` + `+`
        root_btn = _RowTabButton("Root", active=(not in_group), accent_color="#E5A93C", style_kind="group")
        root_btn.clicked.connect(self.root_clicked.emit)
        self._group_items_lay.addWidget(root_btn)

        # Row 2 — Groups underneath Root (or breadcrumb trail when drilled down)
        if in_group:
            back_btn = QtWidgets.QToolButton(self._shade_items_host)
            back_btn.setText("←")
            back_btn.setFixedSize(22, 22)
            back_btn.setToolTip("Go up one level (U)")
            back_btn.setStyleSheet(
                "QToolButton { background-color: #444444; color: #E0E0E0; border: 1px solid #595959; "
                "border-radius: 3px; font-size: 12px; font-weight: 700; }"
                "QToolButton:hover { background-color: #545454; color: #FFFFFF; }"
            )
            back_btn.clicked.connect(self.back_clicked.emit)
            self._shade_items_lay.addWidget(back_btn)

            for idx, g in enumerate(breadcrumb):
                if idx > 0:
                    sep = QtWidgets.QLabel("▸")
                    sep.setStyleSheet("color: #777777; font-size: 11px; padding: 0px 2px;")
                    self._shade_items_lay.addWidget(sep)
                is_cur = idx == (len(breadcrumb) - 1)
                btn = _RowTabButton(
                    g.name,
                    active=is_cur,
                    accent_color=g.color,
                    style_kind="shade",
                    closable=False,
                )
                btn.clicked.connect(lambda gid=g.id: self.group_clicked.emit(gid))
                btn.double_clicked.connect(lambda gid=g.id: self.rename_group_requested.emit(gid))
                btn.context_requested.connect(lambda gp, grp=g: self._show_group_context_menu(grp, gp))
                self._shade_items_lay.addWidget(btn)
        else:
            for g in root_groups:
                btn = _RowTabButton(
                    g.name,
                    active=False,
                    accent_color=g.color,
                    style_kind="shade",
                    closable=False,
                )
                btn.clicked.connect(lambda gid=g.id: self.group_clicked.emit(gid))
                btn.double_clicked.connect(lambda gid=g.id: self.rename_group_requested.emit(gid))
                btn.context_requested.connect(lambda gp, grp=g: self._show_group_context_menu(grp, gp))
                self._shade_items_lay.addWidget(btn)
