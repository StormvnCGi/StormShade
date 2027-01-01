"""Custom QGraphicsItem components for Houdini / MaterialX-style hierarchical Groups in StormShade.

- GroupNodeItem: Collapsed container / subgroup card with exposed Input/Output ports & inline value badges.
- GroupBoundaryItem: Virtual `Group Input` (teal) and `Group Output` (amber) nodes inside a Subgroup.
- VirtualWireItem: Smooth cyan/teal Bezier wire connecting boundary ports to inner Maya plugs.
- CreateGroupSlotItem: Minimal dashed `+ Create Group` card shown on an empty Root canvas.
"""

from __future__ import annotations

from typing import Any, Callable

from .qt_compat import QtCore, QtGui, QtWidgets
from . import maya_bridge
from .group_model import ExposedPort, GroupNode


GROUP_CARD_WIDTH = 286.0
GROUP_HEADER_H = 48.0
GROUP_PORT_ROW_H = 26.0
GROUP_FOOTER_H = 26.0
GROUP_RADIUS = 8.0
BOUNDARY_WIDTH = 216.0
BOUNDARY_HEADER_H = 34.0
BOUNDARY_ADD_ROW_H = 28.0
PORT_DOT_R = 5.5

_DATA_TYPE_COLORS = {
    "color": "#F5B841",   # Warm gold
    "rgb": "#F5B841",
    "float3": "#F5B841",
    "double3": "#F5B841",
    "float": "#22D3EE",   # Cyan
    "double": "#22D3EE",
    "int": "#51CF66",     # Green
    "long": "#51CF66",
    "bool": "#FF8787",    # Coral
    "vector": "#A57EF5",  # Purple
    "shader": "#22D3EE",  # Cyan
    "string": "#CED4DA",  # Light gray
}


def port_color(data_type: str) -> QtGui.QColor:
    key = (data_type or "float").strip().lower()
    return QtGui.QColor(_DATA_TYPE_COLORS.get(key, "#22D3EE"))


def _make_font(px: int, bold: bool = False) -> QtGui.QFont:
    f = QtGui.QFont("Segoe UI")
    f.setPixelSize(px)
    f.setWeight(QtGui.QFont.Bold if bold else QtGui.QFont.Normal)
    f.setHintingPreference(QtGui.QFont.PreferFullHinting)
    return f


def _draw_folder_icon(painter: QtGui.QPainter, rect: QtCore.QRectF, color: QtGui.QColor) -> None:
    """Draw a crisp vector folder/subnet icon matching the approved mockup."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    path = QtGui.QPainterPath()
    path.moveTo(x, y + h * 0.25)
    path.lineTo(x + w * 0.42, y + h * 0.25)
    path.lineTo(x + w * 0.56, y + h * 0.08)
    path.lineTo(x + w, y + h * 0.08)
    path.lineTo(x + w, y + h * 0.92)
    path.lineTo(x, y + h * 0.92)
    path.closeSubpath()
    painter.setPen(QtCore.Qt.NoPen)
    painter.setBrush(color)
    painter.drawPath(path)


def _query_plug_preview(node_name: str, attr_name: str, data_type: str) -> tuple[str, QtGui.QColor | None]:
    """Return (short_text_badge, optional_color_swatch) for an exposed Group Input plug."""
    if not node_name or not attr_name or not maya_bridge._node_exists(node_name):
        return "", None
    try:
        info = maya_bridge.get_plug_info(node_name, attr_name)
    except Exception:
        return "", None
    if not info:
        return "", None
    val = info.get("value")
    t = str(info.get("type") or data_type or "").lower()
    if isinstance(val, (list, tuple)) and len(val) >= 3 and ("color" in t or "rgb" in t or t in ("float3", "double3")):
        r = max(0, min(255, int(float(val[0]) * 255)))
        g = max(0, min(255, int(float(val[1]) * 255)))
        b = max(0, min(255, int(float(val[2]) * 255)))
        return "", QtGui.QColor(r, g, b)
    if isinstance(val, bool):
        return ("ON" if val else "OFF"), None
    if isinstance(val, float):
        return f"{val:.2f}", None
    if isinstance(val, int):
        return str(val), None
    if isinstance(val, str):
        return (val[:12] + "…" if len(val) > 13 else val), None
    return "", None


class GroupOutputPortProxy:
    """Lightweight port proxy so dragging/snapping on a collapsed GroupNodeItem or ReferenceNodeItem reuses GraphScene wiring."""

    is_virtual_group_port = True
    is_other_port = False

    def __init__(self, group_item: Any, port: ExposedPort, direction: str = "out") -> None:
        self.group_item = group_item
        self.exposed_port = port
        self.direction = "in" if direction == "in" else "out"
        self.name = port.attr_name
        self.data_type = port.data_type or "shader"
        self.node_item = type(
            "_VirtualNodeRef",
            (),
            {"node_name": port.node_name, "_invalidate_bake": lambda _self: None},
        )()

    def socket_scene_pos(self) -> QtCore.QPointF:
        if self.direction == "in":
            return self.group_item.input_port_scene_pos(self.exposed_port.id)
        return self.group_item.output_port_scene_pos(self.exposed_port.id)

    def refresh_inline_state(self) -> None:
        pass


class GroupNodeItem(QtWidgets.QGraphicsItem):
    """Sleek Houdini / MaterialX-style container node card shown at Root or inside a parent Group."""

    def __init__(
        self,
        group: GroupNode,
        node_count: int = 0,
        subgroup_count: int = 0,
        on_open: Callable[[str], None] | None = None,
        on_moved: Callable[[str, float, float], None] | None = None,
        on_port_clicked: Callable[[str, ExposedPort], None] | None = None,
        on_output_port_drag: Callable[["GroupNodeItem", ExposedPort, QtCore.QPointF], None] | None = None,
    ) -> None:
        super().__init__()
        self.group = group
        self.group_id = group.id
        self.node_count = int(node_count)
        self.subgroup_count = int(subgroup_count)
        self._on_open = on_open
        self._on_moved = on_moved
        self._on_port_clicked = on_port_clicked
        self._on_output_port_drag = on_output_port_drag
        self._hovered = False
        self._preview_cache: dict[str, tuple[str, QtGui.QColor | None]] = {}

        self.setFlags(
            QtWidgets.QGraphicsItem.ItemIsMovable
            | QtWidgets.QGraphicsItem.ItemIsSelectable
            | QtWidgets.QGraphicsItem.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setCacheMode(QtWidgets.QGraphicsItem.DeviceCoordinateCache)
        self.setZValue(10.0)
        self.setPos(float(group.pos[0]), float(group.pos[1]))
        self.refresh_previews()

    def refresh_previews(self) -> None:
        self._preview_cache.clear()
        for p in self.group.inputs:
            self._preview_cache[p.id] = _query_plug_preview(p.node_name, p.attr_name, p.data_type)
        self.prepareGeometryChange()
        self.update()

    def _port_rows(self) -> int:
        return max(len(self.group.inputs), len(self.group.outputs))

    def _card_height(self) -> float:
        rows = self._port_rows()
        body_h = (rows * GROUP_PORT_ROW_H + 8.0) if rows > 0 else 18.0
        return GROUP_HEADER_H + body_h + GROUP_FOOTER_H

    def input_port_scene_pos(self, port_id: str) -> QtCore.QPointF:
        for i, p in enumerate(self.group.inputs):
            if p.id == port_id:
                y = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
                return self.mapToScene(QtCore.QPointF(0.0, y))
        return self.mapToScene(QtCore.QPointF(0.0, GROUP_HEADER_H * 0.5))

    def output_port_scene_pos(self, port_id: str) -> QtCore.QPointF:
        for i, p in enumerate(self.group.outputs):
            if p.id == port_id:
                y = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
                return self.mapToScene(QtCore.QPointF(GROUP_CARD_WIDTH, y))
        return self.mapToScene(QtCore.QPointF(GROUP_CARD_WIDTH, GROUP_HEADER_H * 0.5))

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-10.0, -4.0, GROUP_CARD_WIDTH + 20.0, self._card_height() + 10.0)

    def _subtitle_text(self) -> str:
        parts: list[str] = []
        kind = "Container" if self.group.is_root_group else "Subgroup"
        parts.append(kind)
        if self.node_count > 0:
            parts.append(f"{self.node_count} Node{'s' if self.node_count != 1 else ''}")
        if self.subgroup_count > 0:
            parts.append(f"{self.subgroup_count} Sub")
        if self.node_count == 0 and self.subgroup_count == 0:
            parts.append("Empty")
        return " • ".join(parts)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        h = self._card_height()
        rect = QtCore.QRectF(0.0, 0.0, GROUP_CARD_WIDTH, h)
        accent = QtGui.QColor(self.group.color or "#E5A93C")
        if not accent.isValid():
            accent = QtGui.QColor("#E5A93C")

        # Soft drop shadow
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(0, 0, 0, 95))
        painter.drawRoundedRect(rect.translated(0.0, 3.0), GROUP_RADIUS, GROUP_RADIUS)

        # Card body
        painter.setBrush(QtGui.QColor("#24262A"))
        border_col = QtGui.QColor("#22D3EE") if self.isSelected() else (accent if self._hovered else QtGui.QColor("#3E4249"))
        painter.setPen(QtGui.QPen(border_col, 2.0 if self.isSelected() else 1.2))
        painter.drawRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)

        # Tinted header band
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)
        painter.save()
        painter.setClipPath(clip)
        hdr_bg = QtGui.QColor(accent.red(), accent.green(), accent.blue(), 46)
        painter.fillRect(QtCore.QRectF(0.0, 0.0, GROUP_CARD_WIDTH, GROUP_HEADER_H), hdr_bg)
        painter.fillRect(QtCore.QRectF(0.0, 0.0, GROUP_CARD_WIDTH, 3.0), accent)
        painter.restore()

        # Header divider
        painter.setPen(QtGui.QPen(QtGui.QColor("#3A3E45"), 1.0))
        painter.drawLine(QtCore.QPointF(0.0, GROUP_HEADER_H), QtCore.QPointF(GROUP_CARD_WIDTH, GROUP_HEADER_H))

        # Folder icon + Title + Subtitle
        _draw_folder_icon(painter, QtCore.QRectF(12.0, 12.0, 16.0, 13.0), accent)
        painter.setFont(_make_font(13, bold=True))
        painter.setPen(QtGui.QColor("#F3F4F6"))
        painter.drawText(
            QtCore.QRectF(34.0, 7.0, GROUP_CARD_WIDTH - 46.0, 20.0),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            self.group.name,
        )
        painter.setFont(_make_font(10, bold=False))
        painter.setPen(QtGui.QColor("#9CA3AF"))
        painter.drawText(
            QtCore.QRectF(34.0, 26.0, GROUP_CARD_WIDTH - 46.0, 16.0),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            self._subtitle_text(),
        )

        # Exposed Input ports (left edge + inline swatch/value pill)
        painter.setFont(_make_font(11, bold=False))
        for i, p in enumerate(self.group.inputs):
            cy = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
            dc = port_color(p.data_type)
            painter.setPen(QtGui.QPen(QtGui.QColor("#141518"), 1.2))
            painter.setBrush(dc)
            painter.drawEllipse(QtCore.QPointF(0.0, cy), PORT_DOT_R, PORT_DOT_R)

            painter.setPen(QtGui.QColor("#D1D5DB"))
            painter.drawText(
                QtCore.QRectF(12.0, cy - 10.0, 128.0, 20.0),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                p.label,
            )

            txt, swatch = self._preview_cache.get(p.id, ("", None))
            if swatch is not None:
                sw_rect = QtCore.QRectF(142.0, cy - 6.0, 14.0, 12.0)
                painter.setPen(QtGui.QPen(QtGui.QColor("#6B7280"), 1.0))
                painter.setBrush(swatch)
                painter.drawRoundedRect(sw_rect, 2.5, 2.5)
            elif txt:
                pill_rect = QtCore.QRectF(134.0, cy - 8.5, 44.0, 17.0)
                painter.setPen(QtGui.QPen(QtGui.QColor("#3F444C"), 1.0))
                painter.setBrush(QtGui.QColor("#1A1C20"))
                painter.drawRoundedRect(pill_rect, 3.0, 3.0)
                painter.setPen(QtGui.QColor("#E5E7EB"))
                painter.setFont(_make_font(10, bold=False))
                painter.drawText(pill_rect, QtCore.Qt.AlignCenter, txt)
                painter.setFont(_make_font(11, bold=False))

        # Exposed Output ports (right edge)
        for i, p in enumerate(self.group.outputs):
            cy = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
            dc = port_color(p.data_type)
            painter.setPen(QtGui.QPen(QtGui.QColor("#141518"), 1.2))
            painter.setBrush(dc)
            painter.drawEllipse(QtCore.QPointF(GROUP_CARD_WIDTH, cy), PORT_DOT_R, PORT_DOT_R)

            painter.setPen(QtGui.QColor("#E5E7EB"))
            painter.drawText(
                QtCore.QRectF(GROUP_CARD_WIDTH - 102.0, cy - 10.0, 90.0, 20.0),
                QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
                p.label,
            )

        # Subtle footer hint
        fy = h - GROUP_FOOTER_H
        painter.setPen(QtGui.QPen(QtGui.QColor("#32363C"), 1.0))
        painter.drawLine(QtCore.QPointF(10.0, fy), QtCore.QPointF(GROUP_CARD_WIDTH - 10.0, fy))
        painter.setFont(_make_font(9, bold=False))
        painter.setPen(QtGui.QColor("#7C8594"))
        painter.drawText(
            QtCore.QRectF(0.0, fy + 1.0, GROUP_CARD_WIDTH, GROUP_FOOTER_H - 2.0),
            QtCore.Qt.AlignCenter,
            "Double-click to open",
        )

    def hoverEnterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            pos = event.pos()
            # Drag/click exposed output port on right edge to wire directly to any Maya node!
            if self._on_output_port_drag is not None:
                for i, p in enumerate(self.group.outputs):
                    cy = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
                    if (pos - QtCore.QPointF(GROUP_CARD_WIDTH, cy)).manhattanLength() <= 18.0 or (
                        GROUP_CARD_WIDTH - 96.0 <= pos.x() <= GROUP_CARD_WIDTH + 10.0 and abs(pos.y() - cy) <= 10.0
                    ):
                        self._on_output_port_drag(self, p, self.mapToScene(pos))
                        event.accept()
                        return
            if self._on_port_clicked is not None:
                for i, p in enumerate(self.group.inputs):
                    cy = GROUP_HEADER_H + 4.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
                    if (pos - QtCore.QPointF(0.0, cy)).manhattanLength() <= 16.0 or (
                        10.0 <= pos.x() <= 150.0 and abs(pos.y() - cy) <= 10.0
                    ):
                        self._on_port_clicked(self.group_id, p)
                        break
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton and self._on_open is not None:
            self._on_open(self.group_id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def itemChange(self, change, value):
        if change == QtWidgets.QGraphicsItem.ItemPositionHasChanged and self._on_moved is not None:
            pos = value
            self.group.pos = [float(pos.x()), float(pos.y())]
            self._on_moved(self.group_id, float(pos.x()), float(pos.y()))
        return super().itemChange(change, value)


class GroupBoundaryItem(QtWidgets.QGraphicsItem):
    """Virtual `Group Input` (teal) or `Group Output` (amber) boundary node inside a Subgroup."""

    def __init__(
        self,
        group: GroupNode,
        kind: str,  # "input" or "output"
        on_moved: Callable[[str, str, float, float], None] | None = None,
        on_add_clicked: Callable[[str, str], None] | None = None,
        on_remove_port: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.group = group
        self.group_id = group.id
        self.kind = "output" if kind == "output" else "input"
        self._on_moved = on_moved
        self._on_add_clicked = on_add_clicked
        self._on_remove_port = on_remove_port
        self._hovered_add = False
        self._drop_highlight = False

        self.setFlags(
            QtWidgets.QGraphicsItem.ItemIsMovable
            | QtWidgets.QGraphicsItem.ItemIsSelectable
            | QtWidgets.QGraphicsItem.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setCacheMode(QtWidgets.QGraphicsItem.DeviceCoordinateCache)
        self.setZValue(9.0)
        init_pos = group.output_pos if self.kind == "output" else group.input_pos
        self.setPos(float(init_pos[0]), float(init_pos[1]))

    @property
    def ports(self) -> list[ExposedPort]:
        return self.group.outputs if self.kind == "output" else self.group.inputs

    def set_drop_highlight(self, active: bool) -> None:
        if self._drop_highlight != active:
            self._drop_highlight = active
            self.update()

    def _card_height(self) -> float:
        return BOUNDARY_HEADER_H + 6.0 + len(self.ports) * GROUP_PORT_ROW_H + BOUNDARY_ADD_ROW_H + 8.0

    def _add_rect(self) -> QtCore.QRectF:
        y = BOUNDARY_HEADER_H + 6.0 + len(self.ports) * GROUP_PORT_ROW_H + 2.0
        return QtCore.QRectF(10.0, y, BOUNDARY_WIDTH - 20.0, BOUNDARY_ADD_ROW_H - 4.0)

    def port_scene_pos(self, port_id: str) -> QtCore.QPointF:
        x = 0.0 if self.kind == "output" else BOUNDARY_WIDTH
        for i, p in enumerate(self.ports):
            if p.id == port_id:
                y = BOUNDARY_HEADER_H + 6.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
                return self.mapToScene(QtCore.QPointF(x, y))
        return self.mapToScene(QtCore.QPointF(x, BOUNDARY_HEADER_H + 16.0))

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-10.0, -4.0, BOUNDARY_WIDTH + 20.0, self._card_height() + 10.0)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        h = self._card_height()
        rect = QtCore.QRectF(0.0, 0.0, BOUNDARY_WIDTH, h)
        accent = QtGui.QColor("#F59E0B" if self.kind == "output" else "#14B8A6")
        title = "Group Output" if self.kind == "output" else "Group Input"

        # Shadow
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(0, 0, 0, 90))
        painter.drawRoundedRect(rect.translated(0.0, 3.0), GROUP_RADIUS, GROUP_RADIUS)

        # Body
        border_col = QtGui.QColor("#22D3EE") if (self.isSelected() or self._drop_highlight) else QtGui.QColor("#3E4249")
        painter.setBrush(QtGui.QColor("#22252A"))
        painter.setPen(QtGui.QPen(border_col, 2.0 if (self.isSelected() or self._drop_highlight) else 1.2))
        painter.drawRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)

        # Solid colored header
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(QtCore.QRectF(0.0, 0.0, BOUNDARY_WIDTH, BOUNDARY_HEADER_H), accent)
        painter.restore()

        painter.setFont(_make_font(12, bold=True))
        painter.setPen(QtGui.QColor("#FFFFFF"))
        painter.drawText(
            QtCore.QRectF(12.0, 0.0, BOUNDARY_WIDTH - 24.0, BOUNDARY_HEADER_H),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            title,
        )

        # Exposed port rows
        painter.setFont(_make_font(11, bold=False))
        for i, p in enumerate(self.ports):
            cy = BOUNDARY_HEADER_H + 6.0 + i * GROUP_PORT_ROW_H + GROUP_PORT_ROW_H * 0.5
            dc = port_color(p.data_type)
            px = 0.0 if self.kind == "output" else BOUNDARY_WIDTH
            painter.setPen(QtGui.QPen(QtGui.QColor("#141518"), 1.2))
            painter.setBrush(dc)
            painter.drawEllipse(QtCore.QPointF(px, cy), PORT_DOT_R, PORT_DOT_R)

            painter.setPen(QtGui.QColor("#E5E7EB"))
            if self.kind == "output":
                painter.drawText(
                    QtCore.QRectF(12.0, cy - 10.0, BOUNDARY_WIDTH - 24.0, 20.0),
                    QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                    p.label,
                )
            else:
                painter.drawText(
                    QtCore.QRectF(12.0, cy - 10.0, BOUNDARY_WIDTH - 24.0, 20.0),
                    QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
                    p.label,
                )

        # Dashed "+ Expose port" drop zone
        add_r = self._add_rect()
        dash_pen = QtGui.QPen(
            QtGui.QColor("#22D3EE") if (self._hovered_add or self._drop_highlight) else QtGui.QColor("#4B5563"),
            1.2,
            QtCore.Qt.DashLine,
        )
        painter.setPen(dash_pen)
        painter.setBrush(QtGui.QColor(34, 211, 238, 22) if (self._hovered_add or self._drop_highlight) else QtGui.QColor("#1A1D21"))
        painter.drawRoundedRect(add_r, 4.0, 4.0)
        painter.setFont(_make_font(10, bold=False))
        painter.setPen(QtGui.QColor("#67E8F9") if (self._hovered_add or self._drop_highlight) else QtGui.QColor("#9CA3AF"))
        painter.drawText(add_r, QtCore.Qt.AlignCenter, "+ Drag port to expose")

    def hoverMoveEvent(self, event) -> None:
        hit = self._add_rect().contains(event.pos())
        if hit != self._hovered_add:
            self._hovered_add = hit
            self.setCursor(QtCore.Qt.PointingHandCursor if hit else QtCore.Qt.ArrowCursor)
            self.update()
        super().hoverMoveEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        if self._hovered_add:
            self._hovered_add = False
            self.unsetCursor()
            self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton and self._add_rect().contains(event.pos()):
            if self._on_add_clicked is not None:
                self._on_add_clicked(self.group_id, self.kind)
                event.accept()
                return
        super().mousePressEvent(event)

    def itemChange(self, change, value):
        if change == QtWidgets.QGraphicsItem.ItemPositionHasChanged and self._on_moved is not None:
            pos = value
            if self.kind == "output":
                self.group.output_pos = [float(pos.x()), float(pos.y())]
            else:
                self.group.input_pos = [float(pos.x()), float(pos.y())]
            self._on_moved(self.group_id, self.kind, float(pos.x()), float(pos.y()))
        return super().itemChange(change, value)


class VirtualPassDotItem(QtWidgets.QGraphicsItem):
    """Draggable capsule Pass / Reroute dot riding on a VirtualWireItem."""

    WIDTH = 20.0
    HEIGHT = 14.0

    def __init__(
        self,
        port: ExposedPort,
        idx: int,
        color: QtGui.QColor,
        on_moved: Callable[[], None] | None = None,
        on_remove: Callable[[ExposedPort, int], None] | None = None,
    ) -> None:
        super().__init__()
        self.exposed_port = port
        self.wp_index = int(idx)
        self._color = color
        self._on_moved = on_moved
        self._on_remove = on_remove
        self.setFlags(
            QtWidgets.QGraphicsItem.ItemIsMovable
            | QtWidgets.QGraphicsItem.ItemIsSelectable
            | QtWidgets.QGraphicsItem.ItemSendsGeometryChanges
        )
        self.setCursor(QtCore.Qt.SizeAllCursor)
        self.setZValue(3.0)
        if 0 <= idx < len(port.waypoints):
            self.setPos(float(port.waypoints[idx][0]), float(port.waypoints[idx][1]))

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-self.WIDTH * 0.5 - 3.0, -self.HEIGHT * 0.5 - 3.0, self.WIDTH + 6.0, self.HEIGHT + 6.0)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        rect = QtCore.QRectF(-self.WIDTH * 0.5, -self.HEIGHT * 0.5, self.WIDTH, self.HEIGHT)
        border = QtGui.QColor("#FFFFFF") if self.isSelected() else self._color
        painter.setPen(QtGui.QPen(border, 1.8 if self.isSelected() else 1.4))
        painter.setBrush(QtGui.QColor("#23262C"))
        painter.drawRoundedRect(rect, 5.0, 5.0)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(QtCore.QPointF(0.0, 0.0), 2.5, 2.5)

    def itemChange(self, change, value):
        if change == QtWidgets.QGraphicsItem.ItemPositionHasChanged:
            pos = value
            if 0 <= self.wp_index < len(self.exposed_port.waypoints):
                self.exposed_port.waypoints[self.wp_index] = [float(pos.x()), float(pos.y())]
            if self._on_moved is not None:
                self._on_moved()
        return super().itemChange(change, value)


class VirtualWireItem(QtWidgets.QGraphicsPathItem):
    """Interactive Bezier wire connecting virtual Group/Boundary ports to Maya node plugs."""

    def __init__(
        self,
        p1: QtCore.QPointF,
        p2: QtCore.QPointF,
        color: QtGui.QColor | None = None,
        meta: dict[str, Any] | None = None,
        waypoints: list[QtCore.QPointF] | None = None,
        on_insert_pass: Callable[[dict[str, Any], QtCore.QPointF], None] | None = None,
        routing_mode: str = "lanes",
    ) -> None:
        super().__init__()
        self._p1 = p1
        self._p2 = p2
        self._color = color or QtGui.QColor("#22D3EE")
        self._waypoints: list[QtCore.QPointF] = list(waypoints or [])
        self._on_insert_pass = on_insert_pass
        self.routing_mode: str = routing_mode or "lanes"
        self.meta: dict[str, Any] = dict(meta or {})
        self.setZValue(0.8)
        self.setFlags(QtWidgets.QGraphicsItem.ItemIsSelectable)
        self.setAcceptedMouseButtons(QtCore.Qt.LeftButton | QtCore.Qt.RightButton)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.update_endpoints(p1, p2, self._waypoints)

    def shape(self) -> QtGui.QPainterPath:
        stroker = QtGui.QPainterPathStroker()
        stroker.setWidth(10.0)
        return stroker.createStroke(self.path())

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        if self.isSelected():
            pen = QtGui.QPen(QtGui.QColor("#FFFFFF"), 3.0, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap)
        else:
            pen = QtGui.QPen(self._color, 2.0, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap)
        painter.setPen(pen)
        painter.setBrush(QtCore.Qt.NoBrush)
        painter.drawPath(self.path())

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton and self._on_insert_pass is not None and self.meta:
            self._on_insert_pass(dict(self.meta), event.scenePos())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    @staticmethod
    def _append_lane_segment(path: QtGui.QPainterPath, a: QtCore.QPointF, b: QtCore.QPointF) -> None:
        dx = b.x() - a.x()
        dy = b.y() - a.y()
        if abs(dy) < 2.0 or abs(dx) < 8.0:
            path.lineTo(b)
            return
        mid_x = a.x() + dx * 0.5
        r = min(10.0, abs(dx) * 0.25, abs(dy) * 0.5)
        sy = 1.0 if dy > 0.0 else -1.0
        sx = 1.0 if dx > 0.0 else -1.0
        p1 = QtCore.QPointF(mid_x - sx * r, a.y())
        c1 = QtCore.QPointF(mid_x, a.y())
        p2 = QtCore.QPointF(mid_x, a.y() + sy * r)
        p3 = QtCore.QPointF(mid_x, b.y() - sy * r)
        c2 = QtCore.QPointF(mid_x, b.y())
        p4 = QtCore.QPointF(mid_x + sx * r, b.y())
        path.lineTo(p1)
        path.quadTo(c1, p2)
        path.lineTo(p3)
        path.quadTo(c2, p4)
        path.lineTo(b)

    def update_endpoints(
        self,
        p1: QtCore.QPointF,
        p2: QtCore.QPointF,
        waypoints: list[QtCore.QPointF] | None = None,
        routing_mode: str | None = None,
    ) -> None:
        self._p1 = p1
        self._p2 = p2
        if waypoints is not None:
            self._waypoints = list(waypoints)
        if routing_mode is not None:
            self.routing_mode = routing_mode
        pts = [p1] + list(self._waypoints) + [p2]
        path = QtGui.QPainterPath(pts[0])
        use_lanes = self.routing_mode == "lanes"
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            if use_lanes:
                self._append_lane_segment(path, a, b)
            else:
                dx = max(36.0, abs(b.x() - a.x()) * 0.5)
                path.cubicTo(
                    QtCore.QPointF(a.x() + dx, a.y()),
                    QtCore.QPointF(b.x() - dx, b.y()),
                    b,
                )
        self.setPath(path)
        pen = QtGui.QPen(self._color, 2.0, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap)
        self.setPen(pen)


class CreateGroupSlotItem(QtWidgets.QGraphicsItem):
    """Clean dashed `+ Create Group` card shown on an empty Root canvas (like the mockup)."""

    WIDTH = 220.0
    HEIGHT = 102.0

    def __init__(self, on_click: Callable[[], None] | None = None) -> None:
        super().__init__()
        self._on_click = on_click
        self._hovered = False
        self.setAcceptHoverEvents(True)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setZValue(5.0)

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-2.0, -2.0, self.WIDTH + 4.0, self.HEIGHT + 4.0)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        rect = QtCore.QRectF(0.0, 0.0, self.WIDTH, self.HEIGHT)
        border = QtGui.QColor("#22D3EE") if self._hovered else QtGui.QColor("#4B5563")
        bg = QtGui.QColor(34, 211, 238, 22) if self._hovered else QtGui.QColor(255, 255, 255, 6)
        painter.setPen(QtGui.QPen(border, 1.5, QtCore.Qt.DashLine))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 10.0, 10.0)

        pill = QtCore.QRectF(42.0, 34.0, self.WIDTH - 84.0, 34.0)
        painter.setPen(QtGui.QPen(QtGui.QColor("#22D3EE") if self._hovered else QtGui.QColor("#525864"), 1.0))
        painter.setBrush(QtGui.QColor("#2A2E35") if not self._hovered else QtGui.QColor("#1F3740"))
        painter.drawRoundedRect(pill, 6.0, 6.0)

        painter.setFont(_make_font(12, bold=True))
        painter.setPen(QtGui.QColor("#E5E7EB") if not self._hovered else QtGui.QColor("#67E8F9"))
        painter.drawText(pill, QtCore.Qt.AlignCenter, "+ Create Group")

    def hoverEnterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton and self._on_click is not None:
            self._on_click()
            event.accept()
            return
        super().mousePressEvent(event)


REF_CARD_WIDTH = 248.0
REF_HEADER_H = 44.0
REF_PORT_ROW_H = 24.0
REF_FOOTER_H = 22.0


def _draw_link_icon(painter: QtGui.QPainter, rect: QtCore.QRectF, color: QtGui.QColor) -> None:
    """Draw a crisp diagonal link/reference arrow icon."""
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
    pen = QtGui.QPen(color, 1.8, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap, QtCore.Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(QtCore.Qt.NoBrush)
    painter.drawLine(QtCore.QPointF(x + w * 0.15, y + h * 0.85), QtCore.QPointF(x + w * 0.85, y + h * 0.15))
    painter.drawLine(QtCore.QPointF(x + w * 0.35, y + h * 0.15), QtCore.QPointF(x + w * 0.85, y + h * 0.15))
    painter.drawLine(QtCore.QPointF(x + w * 0.85, y + h * 0.15), QtCore.QPointF(x + w * 0.85, y + h * 0.65))


class ReferenceNodeItem(QtWidgets.QGraphicsItem):
    """Cross-group Reference / Link card pointing to a Maya node owned by another Group."""

    def __init__(
        self,
        target_node: str,
        source_group_id: str,
        source_group_name: str,
        source_color: str,
        output_attrs: list[str] | None = None,
        input_attrs: list[str] | None = None,
        pos_xy: tuple[float, float] = (-340.0, 0.0),
        is_auto: bool = False,
        on_moved: Callable[[str, float, float], None] | None = None,
        on_goto_source: Callable[[str], None] | None = None,
        on_output_port_drag: Callable[["ReferenceNodeItem", ExposedPort, QtCore.QPointF], None] | None = None,
        on_input_port_drag: Callable[["ReferenceNodeItem", ExposedPort, QtCore.QPointF], None] | None = None,
    ) -> None:
        super().__init__()
        self.target_node = target_node
        self.node_name = target_node
        self.source_group_id = source_group_id
        self.source_group_name = source_group_name or "External"
        self.source_color = source_color or "#22D3EE"
        self.is_auto = bool(is_auto)
        self._on_moved = on_moved
        self._on_goto_source = on_goto_source
        self._on_output_port_drag = on_output_port_drag
        self._on_input_port_drag = on_input_port_drag
        self._hovered = False

        clean_in = list(dict.fromkeys(a for a in (input_attrs or []) if a))
        clean_out = list(dict.fromkeys(a for a in (output_attrs or []) if a))
        if not clean_in and not clean_out:
            clean_out = ["outColor"]

        self.input_ports: list[ExposedPort] = [
            ExposedPort(
                id=f"ref_in:{target_node}:{a}",
                label=a,
                node_name=target_node,
                attr_name=a,
                direction="input",
                data_type="shader",
            )
            for a in clean_in
        ]
        self.output_ports: list[ExposedPort] = [
            ExposedPort(
                id=f"ref:{target_node}:{a}",
                label=a,
                node_name=target_node,
                attr_name=a,
                direction="output",
                data_type="shader",
            )
            for a in clean_out
        ]

        self.setFlags(
            QtWidgets.QGraphicsItem.ItemIsMovable
            | QtWidgets.QGraphicsItem.ItemIsSelectable
            | QtWidgets.QGraphicsItem.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setCacheMode(QtWidgets.QGraphicsItem.DeviceCoordinateCache)
        self.setZValue(9.5)
        self.setPos(float(pos_xy[0]), float(pos_xy[1]))

    def _card_height(self) -> float:
        rows = max(1, len(self.input_ports), len(self.output_ports))
        return REF_HEADER_H + rows * REF_PORT_ROW_H + 8.0 + REF_FOOTER_H

    def input_port_scene_pos(self, port_id_or_attr: str) -> QtCore.QPointF:
        for i, p in enumerate(self.input_ports):
            if p.id == port_id_or_attr or p.attr_name == port_id_or_attr:
                y = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
                return self.mapToScene(QtCore.QPointF(0.0, y))
        y = REF_HEADER_H + 4.0 + REF_PORT_ROW_H * 0.5
        return self.mapToScene(QtCore.QPointF(0.0, y))

    def output_port_scene_pos(self, port_id_or_attr: str) -> QtCore.QPointF:
        for i, p in enumerate(self.output_ports):
            if p.id == port_id_or_attr or p.attr_name == port_id_or_attr:
                y = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
                return self.mapToScene(QtCore.QPointF(REF_CARD_WIDTH, y))
        y = REF_HEADER_H + 4.0 + REF_PORT_ROW_H * 0.5
        return self.mapToScene(QtCore.QPointF(REF_CARD_WIDTH, y))

    def boundingRect(self) -> QtCore.QRectF:
        return QtCore.QRectF(-8.0, -4.0, REF_CARD_WIDTH + 18.0, self._card_height() + 10.0)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        h = self._card_height()
        rect = QtCore.QRectF(0.0, 0.0, REF_CARD_WIDTH, h)
        accent = QtGui.QColor(self.source_color)
        if not accent.isValid():
            accent = QtGui.QColor("#22D3EE")

        # Shadow
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(0, 0, 0, 90))
        painter.drawRoundedRect(rect.translated(0.0, 3.0), GROUP_RADIUS, GROUP_RADIUS)

        # Card body with dashed accent outline so references read distinctly from owned nodes
        painter.setBrush(QtGui.QColor("#202328"))
        if self.isSelected():
            pen = QtGui.QPen(QtGui.QColor("#22D3EE"), 2.0, QtCore.Qt.SolidLine)
        elif self._hovered:
            pen = QtGui.QPen(accent, 1.5, QtCore.Qt.DashLine)
        else:
            pen = QtGui.QPen(QtGui.QColor(accent.red(), accent.green(), accent.blue(), 175), 1.3, QtCore.Qt.DashLine)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)

        # Tinted header band
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(rect, GROUP_RADIUS, GROUP_RADIUS)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(
            QtCore.QRectF(0.0, 0.0, REF_CARD_WIDTH, REF_HEADER_H),
            QtGui.QColor(accent.red(), accent.green(), accent.blue(), 38),
        )
        painter.restore()

        painter.setPen(QtGui.QPen(QtGui.QColor("#343942"), 1.0))
        painter.drawLine(QtCore.QPointF(0.0, REF_HEADER_H), QtCore.QPointF(REF_CARD_WIDTH, REF_HEADER_H))

        # Link icon + node name + source group badge
        _draw_link_icon(painter, QtCore.QRectF(11.0, 10.0, 12.0, 12.0), accent)
        painter.setFont(_make_font(12, bold=True))
        painter.setPen(QtGui.QColor("#F3F4F6"))
        painter.drawText(
            QtCore.QRectF(28.0, 6.0, REF_CARD_WIDTH - 38.0, 19.0),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            self.target_node,
        )
        tag = "Link" if not self.is_auto else "Auto-Link"
        painter.setFont(_make_font(9, bold=False))
        painter.setPen(QtGui.QColor("#A3ADBC"))
        painter.drawText(
            QtCore.QRectF(28.0, 24.0, REF_CARD_WIDTH - 38.0, 15.0),
            QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
            f"{tag} • from {self.source_group_name}",
        )

        # Input ports on left edge (e.g. shadingEngine: surfaceShader, displacementShader, volumeShader)
        painter.setFont(_make_font(11, bold=False))
        for i, p in enumerate(self.input_ports):
            cy = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
            dc = QtGui.QColor("#51CF66")
            painter.setPen(QtGui.QPen(QtGui.QColor("#141518"), 1.2))
            painter.setBrush(dc)
            painter.drawEllipse(QtCore.QPointF(0.0, cy), PORT_DOT_R, PORT_DOT_R)

            painter.setPen(QtGui.QColor("#E5E7EB"))
            painter.drawText(
                QtCore.QRectF(12.0, cy - 10.0, REF_CARD_WIDTH - 24.0, 20.0),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter,
                p.label,
            )

        # Output ports on right edge (materials / utilities / textures)
        for i, p in enumerate(self.output_ports):
            cy = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
            dc = port_color(p.data_type)
            painter.setPen(QtGui.QPen(QtGui.QColor("#141518"), 1.2))
            painter.setBrush(dc)
            painter.drawEllipse(QtCore.QPointF(REF_CARD_WIDTH, cy), PORT_DOT_R, PORT_DOT_R)

            painter.setPen(QtGui.QColor("#E5E7EB"))
            painter.drawText(
                QtCore.QRectF(12.0, cy - 10.0, REF_CARD_WIDTH - 24.0, 20.0),
                QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter,
                p.label,
            )

        # Footer hint
        fy = h - REF_FOOTER_H
        painter.setPen(QtGui.QPen(QtGui.QColor("#2E323A"), 1.0))
        painter.drawLine(QtCore.QPointF(10.0, fy), QtCore.QPointF(REF_CARD_WIDTH - 10.0, fy))
        painter.setFont(_make_font(9, bold=False))
        painter.setPen(QtGui.QColor("#7C8594"))
        painter.drawText(
            QtCore.QRectF(0.0, fy, REF_CARD_WIDTH, REF_FOOTER_H),
            QtCore.Qt.AlignCenter,
            "Double-click to go to source",
        )

    def hoverEnterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().hoverLeaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton:
            pos = event.pos()
            if self._on_input_port_drag is not None:
                for i, p in enumerate(self.input_ports):
                    cy = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
                    if (pos - QtCore.QPointF(0.0, cy)).manhattanLength() <= 18.0 or (
                        -10.0 <= pos.x() <= 120.0 and abs(pos.y() - cy) <= 10.0
                    ):
                        self._on_input_port_drag(self, p, self.mapToScene(pos))
                        event.accept()
                        return
            if self._on_output_port_drag is not None:
                for i, p in enumerate(self.output_ports):
                    cy = REF_HEADER_H + 4.0 + i * REF_PORT_ROW_H + REF_PORT_ROW_H * 0.5
                    if (pos - QtCore.QPointF(REF_CARD_WIDTH, cy)).manhattanLength() <= 18.0 or (
                        REF_CARD_WIDTH - 96.0 <= pos.x() <= REF_CARD_WIDTH + 10.0 and abs(pos.y() - cy) <= 10.0
                    ):
                        self._on_output_port_drag(self, p, self.mapToScene(pos))
                        event.accept()
                        return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == QtCore.Qt.LeftButton and self._on_goto_source is not None:
            self._on_goto_source(self.target_node)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def itemChange(self, change, value):
        if change == QtWidgets.QGraphicsItem.ItemPositionHasChanged and self._on_moved is not None:
            pos = value
            self._on_moved(self.target_node, float(pos.x()), float(pos.y()))
        return super().itemChange(change, value)
