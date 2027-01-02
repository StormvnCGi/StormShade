"""Interactive QGraphicsScene & QGraphicsView shader graph canvas for NovaShade."""

from __future__ import annotations

import math
import os
import time
from collections import defaultdict, deque
from typing import Any

from .qt_compat import (
    NodeMmbDragSession,
    QAction,
    QtCore,
    QtGui,
    QtWidgets,
    event_pos,
    exec_dialog,
    shiboken,
)
from . import maya_bridge, theme
from .group_items import GroupBoundaryItem, GroupNodeItem, GroupOutputPortProxy, ReferenceNodeItem, VirtualPassDotItem, VirtualWireItem
from .group_model import DEFAULT_GROUP_COLORS
from .graph_items import (
    DISPLAY_COMPACT,
    DISPLAY_CONNECTED,
    DISPLAY_FULL,
    NODE_WIDTH,
    BackdropItem,
    CutLineItem,
    NodeItem,
    PortItem,
    RerouteItem,
    TempWireItem,
    WireItem,
)
from .history import NodeHistoryManager
from .marking_menu import MarkingMenuItem, MayaMarkingMenu
from .node_catalog import NodeCatalog, port_compatibility_tier
from .port_picker import OtherAttrPickerPopup, PortPickerPopup
from .tab_search import TabSearchPopup

MIN_ZOOM = 0.04
MAX_ZOOM = 2.5


class GraphScene(QtWidgets.QGraphicsScene):
    """Manages shader nodes, wires, backdrops, Maya sync, and auto-layout."""

    status_message = QtCore.Signal(str)
    node_selected = QtCore.Signal(str)
    plug_edited = QtCore.Signal(str)
    graph_mutated = QtCore.Signal()
    solo_requested = QtCore.Signal(str)
    undo_requested = QtCore.Signal()
    redo_requested = QtCore.Signal()
    display_mode_changed = QtCore.Signal(int)
    blend_requested = QtCore.Signal(list)
    group_create_requested = QtCore.Signal(list)
    group_open_requested = QtCore.Signal(str)
    group_ungroup_requested = QtCore.Signal(str)
    group_back_requested = QtCore.Signal()
    group_action_requested = QtCore.Signal(str, str)  # (action, group_id)
    group_color_set_requested = QtCore.Signal(str, str)  # (group_id, hex_color)
    group_expose_requested = QtCore.Signal(str, str)  # (group_id, "input"|"output")
    group_unexpose_requested = QtCore.Signal(str, str)  # (group_id, port_id)
    group_port_dropped = QtCore.Signal(str, str, str, str, str)  # (gid, kind, node_name, attr_name, data_type)
    virtual_wire_disconnected = QtCore.Signal(dict)  # meta dict from VirtualWireItem
    virtual_pass_requested = QtCore.Signal(dict, object)  # (meta, scene_pos)
    virtual_pass_removed = QtCore.Signal(object, int)  # (exposed_port, wp_index)
    root_node_create_requested = QtCore.Signal(str, object)  # (node_type, scene_pos) when at Root
    ref_add_requested = QtCore.Signal(object)  # (scene_pos)
    ref_remove_requested = QtCore.Signal(str)  # (target_node)
    ref_replace_requested = QtCore.Signal(str)  # (old_target_node)
    ref_add_port_requested = QtCore.Signal(str, str)  # (target_node, "in" | "out")
    ref_pull_into_group_requested = QtCore.Signal(str)  # (target_node)
    ref_goto_source_requested = QtCore.Signal(str)  # (target_node)

    def __init__(self, catalog: NodeCatalog, history: NodeHistoryManager, parent=None) -> None:
        super().__init__(parent)
        self.catalog = catalog
        self.history = history
        self.nodes: dict[str, NodeItem] = {}
        self.wires: list[WireItem] = []
        self.backdrops: list[BackdropItem] = []
        self.reroutes: list[RerouteItem] = []
        self.group_items: dict[str, GroupNodeItem] = {}
        self.ref_items: dict[str, ReferenceNodeItem] = {}
        self.boundary_items: dict[str, GroupBoundaryItem] = {}
        self.virtual_wires: list[VirtualWireItem] = []
        self.virtual_pass_dots: list[VirtualPassDotItem] = []
        self._root_slot_item: Any = None
        self.active_group_id: str = ""  # "" = Root level, else active Group/Subgroup ID
        self.active_group_is_subgroup: bool = False
        self._extra_ports: dict[str, tuple[set[str], set[str]]] = {}
        self._saved_positions: dict[str, tuple[float, float]] = {}
        self._saved_backdrops: dict[str, dict[str, Any]] = {}
        self._deleted_backdrop_uids: set[str] = set()
        self._saved_reroutes: dict[str, dict[str, Any]] = {}
        self._deleted_reroute_uids: set[str] = set()
        self._current_seeds: list[str] = []
        self._undo_restore_candidates: list[str] = []
        self._clipboard_nodes: list[tuple[str, float, float]] = []
        self.hide_place2d: bool = False
        self.wire_routing_mode: str = "lanes"
        self.snap_to_grid: bool = True
        self._snap_guide_h: float | None = None
        self._snap_guide_v: float | None = None
        self.default_display_mode: int = DISPLAY_CONNECTED
        self.property_lod_threshold: float = 0.45
        self._selected_node_set: set[NodeItem] = set()
        self._selection_deferred: bool = False
        self._inspector_deferred: bool = False
        self._inspector_emit_pending: bool = False
        self._pending_selected_node: str = ""
        self._sel_emit_timer = QtCore.QTimer(self)
        self._sel_emit_timer.setSingleShot(True)
        self._sel_emit_timer.setInterval(45)
        self._sel_emit_timer.timeout.connect(self._emit_deferred_selection)

        # Interactive wire connect state (sticky click-to-connect + magnetic snap)
        self._drag_port: PortItem | None = None
        self._temp_wire: TempWireItem | None = None
        self._snap_port: PortItem | None = None
        self._hovered_boundary: GroupBoundaryItem | None = None
        self._wire_sticky: bool = False
        self._wire_start_scene_pos: QtCore.QPointF = QtCore.QPointF()
        self._interactive_zooming: bool = False

        self.setSceneRect(-8000, -8000, 16000, 16000)
        self.selectionChanged.connect(self._on_selection_changed)

    def ensure_scene_rect_for_items(self, margin: float = 2500.0) -> None:
        """Dynamically expand sceneRect so very large graphs can pan and frame freely."""
        items = list(self.nodes.values()) + list(self.backdrops)
        if not items:
            return
        bounds = items[0].sceneBoundingRect()
        for it in items[1:]:
            bounds = bounds.united(it.sceneBoundingRect())
        needed = bounds.adjusted(-margin, -margin, margin, margin)
        base = QtCore.QRectF(-8000, -8000, 16000, 16000)
        target = base.united(needed)
        cur = self.sceneRect()
        if not cur.contains(needed):
            self.setSceneRect(cur.united(target))

    def _emit_deferred_selection(self) -> None:
        if self._inspector_deferred:
            self._inspector_emit_pending = True
            return
        self._inspector_emit_pending = False
        self.node_selected.emit(self._pending_selected_node)

    def set_selection_deferred(self, deferred: bool) -> None:
        if self._selection_deferred == deferred:
            return
        self._selection_deferred = deferred
        if not deferred:
            self._sync_selection_state(emit_now=True)

    def set_inspector_deferred(self, deferred: bool) -> None:
        if self._inspector_deferred == deferred:
            return
        self._inspector_deferred = deferred
        if deferred:
            self._sel_emit_timer.stop()
        elif not self._selection_deferred and self._inspector_emit_pending:
            self._emit_deferred_selection()

    def _sync_selection_state(self, emit_now: bool = False) -> None:
        sel_nodes = [it for it in self.selectedItems() if isinstance(it, NodeItem)]
        new_set = set(sel_nodes)
        old_set = self._selected_node_set
        if new_set != old_set:
            had_any = bool(old_set)
            has_any = bool(new_set)
            changed = new_set ^ old_set
            self._selected_node_set = new_set
            if had_any != has_any:
                for w in self.wires:
                    w.update()
            else:
                for w in self.wires:
                    if w.src_port.node_item in changed or w.dst_port.node_item in changed:
                        w.update()
        sel_refs = [it for it in self.selectedItems() if isinstance(it, ReferenceNodeItem)]
        if sel_nodes:
            self._pending_selected_node = sel_nodes[-1].node_name
        elif sel_refs:
            self._pending_selected_node = sel_refs[-1].target_node
        else:
            self._pending_selected_node = ""
        if self._inspector_deferred:
            self._inspector_emit_pending = True
            self._sel_emit_timer.stop()
            return
        if emit_now:
            self._sel_emit_timer.stop()
            self._emit_deferred_selection()
        else:
            self._sel_emit_timer.start()

    def _on_selection_changed(self) -> None:
        if self._selection_deferred:
            return
        self._sync_selection_state(emit_now=False)

    def set_hide_place2d(self, hide: bool) -> None:
        if self.hide_place2d != hide:
            self.hide_place2d = hide
            self.refresh_from_scene()

    def _set_snap_guides(self, guide_y: float | None, guide_x: float | None) -> None:
        if self._snap_guide_h != guide_y or self._snap_guide_v != guide_x:
            self._snap_guide_h = guide_y
            self._snap_guide_v = guide_x
            for v in self.views():
                v.viewport().update()

    def toggle_grid_snap(self) -> bool:
        self.snap_to_grid = not self.snap_to_grid
        if not self.snap_to_grid:
            self._set_snap_guides(None, None)
        state = "ON" if self.snap_to_grid else "OFF"
        self.status_message.emit(f"Grid & Flat-Wire Snap: {state} (G to toggle · Hold Shift for free drag)")
        return self.snap_to_grid

    def set_wire_routing_mode(self, mode: str) -> None:
        if mode not in ("lanes", "curved") or self.wire_routing_mode == mode:
            return
        self.wire_routing_mode = mode
        for w in self.wires:
            w.routing_mode = mode
        self._assign_wire_lanes()

    def set_property_lod_threshold(self, threshold: float) -> None:
        val = max(0.15, min(1.0, float(threshold)))
        if abs(self.property_lod_threshold - val) < 1e-4:
            return
        self.property_lod_threshold = val
        for n in self.nodes.values():
            n._invalidate_bake()
        for v in self.views():
            v.viewport().update()

    def _realign_reroutes_after_layout(self) -> None:
        """Neatly reposition all virtual Pass/Reroute dots onto flat orthogonal routes after Auto Layout."""
        if not self.reroutes:
            return
        from .graph_items import GRID_SNAP_SIZE

        def _snap_grid(val: float) -> float:
            return round(val / GRID_SNAP_SIZE) * GRID_SNAP_SIZE

        by_edge: dict[tuple[str, str, str, str], list[RerouteItem]] = defaultdict(list)
        for rr in self.reroutes:
            by_edge[rr.edge_key()].append(rr)

        skip_threshold = float(NODE_WIDTH) + 260.0
        for ek, chain in by_edge.items():
            # Walk the wire chain in topological order (src -> ... -> dst)
            in_map = {r.uid: bool(r.in_wires and r.in_wires[0].src_reroute is not None) for r in chain}
            heads = [r for r in chain if not in_map.get(r.uid, False)]
            ordered: list[RerouteItem] = []
            visited: set[str] = set()
            curr = heads[0] if heads else chain[0]
            while curr is not None and curr.uid not in visited:
                visited.add(curr.uid)
                ordered.append(curr)
                nxt = None
                if curr.out_wires and curr.out_wires[0].dst_reroute is not None:
                    nxt = curr.out_wires[0].dst_reroute
                curr = nxt
            for r in chain:
                if r.uid not in visited:
                    ordered.append(r)

            first = ordered[0]
            last = ordered[-1]
            if not (first.in_wires and last.out_wires):
                continue
            p1 = first.in_wires[0].src_port.socket_scene_pos()
            p2 = last.out_wires[0].dst_port.socket_scene_pos()
            x1, y1 = float(p1.x()), float(p1.y())
            x2, y2 = float(p2.x()), float(p2.y())
            k = len(ordered)

            if k == 1:
                if x2 - x1 > skip_threshold:
                    rx = _snap_grid(x2 - 72.0)
                else:
                    rx = _snap_grid((x1 + x2) * 0.5)
                ordered[0].setPos(rx, y1)
                self._saved_reroutes[ordered[0].uid] = ordered[0].to_dict()
            else:
                left = x1 + 60.0
                right = x2 - 60.0
                if right <= left:
                    left, right = min(x1, x2), max(x1, x2)
                for idx, rr in enumerate(ordered):
                    t = idx / float(k - 1)
                    rx = _snap_grid(left + (right - left) * t)
                    ry = y1 if idx == 0 else y2
                    rr.setPos(rx, ry)
                    self._saved_reroutes[rr.uid] = rr.to_dict()

    def _assign_wire_lanes(self) -> None:
        """Assign parallel gutter offsets so wires run cleanly centered in vertical lanes between columns."""
        groups: dict[int, list[tuple[WireItem, float]]] = defaultdict(list)
        skip_threshold = float(NODE_WIDTH) + 260.0
        for w in self.wires:
            p1 = w.src_reroute.out_socket_scene_pos() if w.src_reroute is not None else w.src_port.socket_scene_pos()
            p2 = w.dst_reroute.in_socket_scene_pos() if w.dst_reroute is not None else w.dst_port.socket_scene_pos()
            dx = p2.x() - p1.x()
            # Multi-column skip wires drop down cleanly in the gutter right before dst
            if dx > skip_threshold:
                base_mid = p2.x() - 56.0
            else:
                base_mid = (p1.x() + p2.x()) * 0.5
            bucket = int(round(base_mid / 80.0))
            groups[bucket].append((w, base_mid))

        spacing = 8.0
        for bucket_items in groups.values():
            bucket_items.sort(
                key=lambda pair: (
                    (pair[0].dst_reroute.in_socket_scene_pos() if pair[0].dst_reroute is not None else pair[0].dst_port.socket_scene_pos()).y(),
                    (pair[0].src_reroute.out_socket_scene_pos() if pair[0].src_reroute is not None else pair[0].src_port.socket_scene_pos()).y(),
                )
            )
            n = len(bucket_items)
            for idx, (w, base_mid) in enumerate(bucket_items):
                p1 = w.src_reroute.out_socket_scene_pos() if w.src_reroute is not None else w.src_port.socket_scene_pos()
                p2 = w.dst_reroute.in_socket_scene_pos() if w.dst_reroute is not None else w.dst_port.socket_scene_pos()
                dx = p2.x() - p1.x()
                raw_mid = (p1.x() + p2.x()) * 0.5
                lane_shift = (idx - (n - 1) * 0.5) * spacing
                if dx > 0.0:
                    max_half = max(14.0, (dx - 44.0) * 0.42)
                    lane_shift = max(-max_half, min(max_half, lane_shift))
                w.lane_offset = (base_mid - raw_mid) + lane_shift
                w.update_path()

    def rebind_wires_for_node(self, node_item: NodeItem) -> None:
        """Re-attach wires after a node rebuilds its PortItems (e.g. on collapse/expand)."""
        for w in self.wires:
            if w.src_port.node_item is node_item:
                new_src = node_item.get_port(w.src_raw_attr, "out")
                if new_src is None:
                    src_top = maya_bridge._top_attr_name(node_item.node_name, w.src_raw_attr)
                    new_src = node_item.get_port(src_top, "out")
                if new_src is not None:
                    w.src_port = new_src
                    if w.src_reroute is None:
                        if w not in new_src.wires:
                            new_src.wires.append(w)
                    new_src._is_connected = True
                    new_src._rebuild_paint_cache()
            if w.dst_port.node_item is node_item:
                new_dst = node_item.get_port(w.dst_raw_attr, "in")
                if new_dst is None:
                    dst_top = maya_bridge._top_attr_name(node_item.node_name, w.dst_raw_attr)
                    new_dst = node_item.get_port(dst_top, "in")
                if new_dst is not None:
                    w.dst_port = new_dst
                    if w.dst_reroute is None:
                        if w not in new_dst.wires:
                            new_dst.wires.append(w)
                    new_dst._is_connected = True
                    new_dst._rebuild_paint_cache()
        node_item._invalidate_bake()
        self._assign_wire_lanes()

    def set_nodes_display_mode(
        self,
        mode: int,
        target_nodes: list[NodeItem] | None = None,
    ) -> None:
        """Switch display mode (1=Compact, 2=Connected Only, 3=Full) on selected nodes or all nodes."""
        if mode not in (DISPLAY_COMPACT, DISPLAY_CONNECTED, DISPLAY_FULL):
            return
        if target_nodes is None:
            sel = [it for it in self.selectedItems() if isinstance(it, NodeItem)]
            targets = sel if sel else list(self.nodes.values())
            apply_global = not sel
        else:
            targets = list(target_nodes)
            apply_global = len(targets) == len(self.nodes)

        if apply_global:
            self.default_display_mode = mode
            self.display_mode_changed.emit(mode)

        for item in targets:
            item.set_display_mode(mode, rebuild=True)

        upd = getattr(self, "_virtual_wire_updater", None)
        if upd is not None:
            upd()

        label = {
            DISPLAY_COMPACT: "1 - Compact",
            DISPLAY_CONNECTED: "2 - Connected Only",
            DISPLAY_FULL: "3 - Full Ports",
        }[mode]
        scope = "all nodes" if apply_global else f"{len(targets)} selected node(s)"
        self.status_message.emit(f"Display mode: {label} ({scope})")

    def _sync_connected_attrs_from_edges(
        self,
        edges: list[tuple[str, str, str, str]],
        target_items: list[NodeItem] | None = None,
    ) -> None:
        conn_in: dict[str, set[str]] = defaultdict(set)
        conn_out: dict[str, set[str]] = defaultdict(set)
        for src_node, src_attr, dst_node, dst_attr in edges:
            src_clean = src_attr.split("[", 1)[0]
            dst_clean = dst_attr.split("[", 1)[0]
            conn_out[src_node].add(src_clean)
            conn_out[src_node].add(maya_bridge._top_attr_name(src_node, src_attr))
            conn_in[dst_node].add(dst_clean)
            conn_in[dst_node].add(maya_bridge._top_attr_name(dst_node, dst_attr))

        # Include virtual wires (SubGroup / Group boundary / Reference) so Mode 2 keeps those ports visible
        for vw in self.virtual_wires:
            meta = getattr(vw, "meta", None) or {}
            src_n = str(meta.get("src_node") or "")
            src_a = str(meta.get("src_attr") or "")
            dst_n = str(meta.get("dst_node") or "")
            dst_a = str(meta.get("dst_attr") or "")
            if src_n and src_a and src_n in self.nodes:
                conn_out[src_n].add(src_a.split("[", 1)[0])
                conn_out[src_n].add(maya_bridge._top_attr_name(src_n, src_a))
            if dst_n and dst_a and dst_n in self.nodes:
                conn_in[dst_n].add(dst_a.split("[", 1)[0])
                conn_in[dst_n].add(maya_bridge._top_attr_name(dst_n, dst_a))

        items = list(target_items) if target_items is not None else list(self.nodes.values())
        for item in items:
            item.sync_connected_attrs(
                conn_in.get(item.node_name, set()),
                conn_out.get(item.node_name, set()),
            )

    def _sync_node_connected_ports(self, target_items: list[NodeItem] | None = None) -> None:
        edges = [
            (
                w.src_port.node_item.node_name,
                w.src_raw_attr,
                w.dst_port.node_item.node_name,
                w.dst_raw_attr,
            )
            for w in self.wires
        ]
        self._sync_connected_attrs_from_edges(edges, target_items=target_items)

    def notify_plug_edited(self, node_name: str) -> None:
        self.plug_edited.emit(node_name)

    def snapshot_positions(self) -> dict[str, list[float]]:
        for name, item in self.nodes.items():
            p = item.pos()
            self._saved_positions[name] = (p.x(), p.y())
        return {k: [round(v[0], 1), round(v[1], 1)] for k, v in self._saved_positions.items()}

    def snapshot_backdrops(self) -> None:
        for bd in self.backdrops:
            if not bd.owner_seed and self._current_seeds:
                bd.owner_seed = self._current_seeds[0]
            self._saved_backdrops[bd.uid] = bd.to_dict()
            self._deleted_backdrop_uids.discard(bd.uid)

    def sync_backdrop_state(self, bd: BackdropItem | None = None) -> None:
        if bd is not None:
            if not bd.owner_seed and self._current_seeds:
                bd.owner_seed = self._current_seeds[0]
            self._saved_backdrops[bd.uid] = bd.to_dict()
            self._deleted_backdrop_uids.discard(bd.uid)
        else:
            self.snapshot_backdrops()
        self.persist_layout_to_maya()

    def snapshot_reroutes(self) -> None:
        for rr in self.reroutes:
            self._saved_reroutes[rr.uid] = rr.to_dict()
            self._deleted_reroute_uids.discard(rr.uid)

    def persist_layout_to_maya(self) -> None:
        # Only persist LIVE items belonging to THIS tab so inactive tabs never overwrite
        # positions, backdrops, or reroutes that were updated in another tab.
        live_pos: dict[str, list[float]] = {}
        for name, item in self.nodes.items():
            p = item.pos()
            px, py = float(p.x()), float(p.y())
            self._saved_positions[name] = (px, py)
            live_pos[name] = [round(px, 1), round(py, 1)]

        self.snapshot_backdrops()
        self.snapshot_reroutes()
        live_bd_uids = {bd.uid for bd in self.backdrops}
        live_rr_uids = {rr.uid for rr in self.reroutes}

        existing_pos, existing_bds = maya_bridge.load_layout()
        existing_rrs = maya_bridge.load_reroutes()
        merged_pos: dict[str, list[float]] = {
            k: [round(v[0], 1), round(v[1], 1)] for k, v in existing_pos.items()
        }
        merged_pos.update(live_pos)

        merged_bds: dict[str, dict[str, Any]] = {}
        for idx, bd_data in enumerate(existing_bds):
            if not isinstance(bd_data, dict):
                continue
            uid = str(bd_data.get("uid") or f"legacy_{idx}")
            if uid in self._deleted_backdrop_uids:
                continue
            entry = dict(bd_data)
            entry["uid"] = uid
            merged_bds[uid] = entry

        for uid in live_bd_uids:
            if uid not in self._deleted_backdrop_uids and uid in self._saved_backdrops:
                merged_bds[uid] = dict(self._saved_backdrops[uid])

        merged_rrs: dict[str, dict[str, Any]] = {}
        for rr_data in existing_rrs:
            if not isinstance(rr_data, dict):
                continue
            uid = str(rr_data.get("uid") or "")
            if not uid or uid in self._deleted_reroute_uids:
                continue
            merged_rrs[uid] = dict(rr_data)

        for uid in live_rr_uids:
            if uid not in self._deleted_reroute_uids and uid in self._saved_reroutes:
                merged_rrs[uid] = dict(self._saved_reroutes[uid])

        maya_bridge.save_layout(merged_pos, list(merged_bds.values()), list(merged_rrs.values()))

    def restore_layout_from_maya(self) -> None:
        positions, backdrops = maya_bridge.load_layout()
        for k, v in positions.items():
            self._saved_positions.setdefault(k, v)
        for idx, bd_data in enumerate(backdrops):
            if not isinstance(bd_data, dict):
                continue
            uid = str(bd_data.get("uid") or f"legacy_{idx}")
            if uid in self._deleted_backdrop_uids:
                continue
            entry = dict(bd_data)
            entry["uid"] = uid
            self._saved_backdrops.setdefault(uid, entry)
        for rr_data in maya_bridge.load_reroutes():
            if not isinstance(rr_data, dict):
                continue
            uid = str(rr_data.get("uid") or "")
            if not uid or uid in self._deleted_reroute_uids:
                continue
            self._saved_reroutes.setdefault(uid, dict(rr_data))

    def _restore_matching_backdrops(self, seed_nodes: list[str]) -> None:
        loaded_names = set(self.nodes.keys())
        seed_set = set(seed_nodes)
        existing_uids = {bd.uid for bd in self.backdrops}

        for uid, bd_data in self._saved_backdrops.items():
            if uid in existing_uids or uid in self._deleted_backdrop_uids:
                continue
            members = [m for m in (bd_data.get("members") or []) if isinstance(m, str)]
            owner_seed = str(bd_data.get("owner_seed") or "")

            if members:
                matched = any(m in loaded_names for m in members)
            elif owner_seed:
                matched = (owner_seed in loaded_names) or (owner_seed in seed_set)
            else:
                box = QtCore.QRectF(
                    float(bd_data.get("x", 0.0)),
                    float(bd_data.get("y", 0.0)),
                    float(bd_data.get("w", 420.0)),
                    float(bd_data.get("h", 280.0)),
                )
                matched = any(
                    box.contains(
                        QtCore.QPointF(
                            n.pos().x() + NODE_WIDTH * 0.5,
                            n.pos().y() + n.total_height() * 0.5,
                        )
                    )
                    for n in self.nodes.values()
                )

            if not matched:
                continue

            bd = BackdropItem(
                title=str(bd_data.get("title", "Group")),
                color_hex=str(bd_data.get("color", theme.BACKDROP_PRESETS[0][1])),
                width=float(bd_data.get("w", 420.0)),
                height=float(bd_data.get("h", 280.0)),
                uid=uid,
                members=members,
                owner_seed=owner_seed,
            )
            bd.setPos(float(bd_data.get("x", 0.0)), float(bd_data.get("y", 0.0)))
            self.addItem(bd)
            self.backdrops.append(bd)

            # Guarantee member nodes always stay visually inside their Backdrop
            if members:
                live_members = [self.nodes[m] for m in members if m in self.nodes]
                if live_members:
                    box = bd.sceneBoundingRect()
                    if any(not box.contains(n.sceneBoundingRect().center()) for n in live_members):
                        bd.fit_to_nodes(live_members, notify=False)

    def clear_graph(self, clear_saved: bool = False, persist: bool = True) -> None:
        if persist and not clear_saved and (self.nodes or self.backdrops or self.reroutes):
            self.persist_layout_to_maya()
        else:
            self.snapshot_positions()
            self.snapshot_backdrops()
            self.snapshot_reroutes()
        self.cancel_wire_drag(notify=False)
        for w in list(self.wires):
            w.detach()
            self.removeItem(w)
        self.wires.clear()
        for rr in list(self.reroutes):
            self.removeItem(rr)
        self.reroutes.clear()
        for n in list(self.nodes.values()):
            self.removeItem(n)
        self.nodes.clear()
        for bd in list(self.backdrops):
            self.removeItem(bd)
        self.backdrops.clear()
        if clear_saved:
            self._saved_positions.clear()
            self._saved_backdrops.clear()
            self._deleted_backdrop_uids.clear()
            self._saved_reroutes.clear()
            self._deleted_reroute_uids.clear()
            self._current_seeds.clear()
            self._undo_restore_candidates.clear()
        if not getattr(self, "_suppress_empty_sel", False):
            self.node_selected.emit("")

    def _has_overlapping_nodes(self) -> bool:
        rects = [
            QtCore.QRectF(it.pos().x(), it.pos().y(), NODE_WIDTH, it.total_height())
            for it in self.nodes.values()
        ]
        n = len(rects)
        for i in range(n):
            r1 = rects[i]
            for j in range(i + 1, n):
                inter = r1.intersected(rects[j])
                if inter.width() > 24.0 and inter.height() > 24.0:
                    return True
        return False

    def load_network(
        self,
        seed_nodes: list[str],
        append: bool = False,
        include_upstream: bool = True,
        include_downstream: bool = True,
        persist_on_clear: bool = True,
        full_downstream: bool = False,
    ) -> None:
        """Populate the graph from Maya scene connectivity around seed_nodes."""
        if not append:
            self.clear_graph(persist=persist_on_clear)
            self._current_seeds = list(seed_nodes)
        else:
            for s in seed_nodes:
                if s not in self._current_seeds:
                    self._current_seeds.append(s)
        self.restore_layout_from_maya()

        network = maya_bridge.get_network_for_nodes(
            seed_nodes,
            hide_place2d=self.hide_place2d,
            include_upstream=include_upstream,
            include_downstream=include_downstream,
            full_downstream=full_downstream,
        )
        node_infos = network.get("nodes", [])
        edges = network.get("edges", [])

        # Collect ports needed for active edges so connected ports are always shown
        edge_in_attrs: dict[str, set[str]] = defaultdict(set)
        edge_out_attrs: dict[str, set[str]] = defaultdict(set)
        for src_node, src_attr, dst_node, dst_attr in edges:
            src_top = maya_bridge._top_attr_name(src_node, src_attr)
            dst_top = maya_bridge._top_attr_name(dst_node, dst_attr)
            edge_out_attrs[src_node].add(src_top)
            edge_in_attrs[dst_node].add(dst_top)

        ext_fn = getattr(self, "_group_external_nodes_fn", None)
        ext_nodes: set[str] = set(ext_fn() or ()) if (self.active_group_id and callable(ext_fn)) else set()
        seed_set = set(seed_nodes)

        created_new: list[NodeItem] = []
        for info in node_infos:
            name = info["name"]
            ntype = info["node_type"]
            if name in self.nodes:
                continue
            # Keep nodes owned by another Group (or explicit References) as Reference cards
            # instead of duplicating them as regular NodeItems inside this Group.
            if ext_nodes and name in ext_nodes and name not in seed_set:
                continue
            extra_in, extra_out = self._extra_ports.get(name, (set(), set()))
            merged_in = extra_in | edge_in_attrs.get(name, set())
            merged_out = extra_out | edge_out_attrs.get(name, set())
            in_specs, out_specs = self.catalog.get_smart_ports(ntype, merged_in, merged_out)
            entry = self.catalog.get_entry(ntype)
            category = entry.category if entry else "Utility"

            item = NodeItem(
                name,
                ntype,
                category,
                in_specs,
                out_specs,
                display_mode=self.default_display_mode,
                connected_in=edge_in_attrs.get(name),
                connected_out=edge_out_attrs.get(name),
            )
            self.addItem(item)
            self.nodes[name] = item
            if name in self._saved_positions:
                px, py = self._saved_positions[name]
                item.setPos(px, py)
            else:
                created_new.append(item)

        if append:
            all_edges = maya_bridge.get_edges_between_nodes(set(self.nodes.keys()))
            self._sync_connected_attrs_from_edges(all_edges)
            self._ensure_ports_for_edges(all_edges)
            self._rebuild_wires(all_edges)
        else:
            self._sync_connected_attrs_from_edges(edges)
            self._rebuild_wires(edges)

        self._restore_matching_backdrops(seed_nodes)
        if created_new:
            self.auto_layout(only_nodes=[n.node_name for n in created_new] if len(created_new) < len(self.nodes) else None)
        elif (len(seed_nodes) > 1 or append) and self._has_overlapping_nodes():
            self.auto_layout()
        self.status_message.emit(f"Graphed {len(self.nodes)} nodes, {len(self.wires)} connections")

    def load_exact_nodes(
        self,
        node_names: list[str],
        seeds: list[str] | None = None,
        default_display_mode: int | None = None,
        node_modes: dict[str, int] | None = None,
        pinned_ports: dict[str, list[list[str]]] | None = None,
        extra_ports: dict[str, list[list[str]]] | None = None,
    ) -> bool:
        """Restore exact graphed nodes, modes, pinned ports, layout, and wires from saved session."""
        import maya.cmds as cmds

        seen: set[str] = set()
        existing: list[str] = []
        for n in node_names:
            if n and n not in seen and maya_bridge._node_exists(n):
                seen.add(n)
                existing.append(n)
        if not existing:
            return False

        self.clear_graph(persist=False)
        self.restore_layout_from_maya()

        valid_seeds = [s for s in (seeds or []) if s and maya_bridge._node_exists(s)]
        self._current_seeds = valid_seeds if valid_seeds else list(existing)
        if default_display_mode in (DISPLAY_COMPACT, DISPLAY_CONNECTED, DISPLAY_FULL):
            self.default_display_mode = int(default_display_mode)

        if isinstance(extra_ports, dict):
            for k, pair in extra_ports.items():
                if k in seen and isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    self._extra_ports[k] = (set(pair[0]), set(pair[1]))

        edges = maya_bridge.get_edges_between_nodes(seen)
        edge_in_attrs: dict[str, set[str]] = defaultdict(set)
        edge_out_attrs: dict[str, set[str]] = defaultdict(set)
        for src_node, src_attr, dst_node, dst_attr in edges:
            edge_out_attrs[src_node].add(maya_bridge._top_attr_name(src_node, src_attr))
            edge_in_attrs[dst_node].add(maya_bridge._top_attr_name(dst_node, dst_attr))

        mode_map = node_modes if isinstance(node_modes, dict) else {}
        pin_map = pinned_ports if isinstance(pinned_ports, dict) else {}
        created_new: list[NodeItem] = []

        for name in existing:
            ntype = cmds.nodeType(name)
            ex_in, ex_out = self._extra_ports.get(name, (set(), set()))
            merged_in = ex_in | edge_in_attrs.get(name, set())
            merged_out = ex_out | edge_out_attrs.get(name, set())
            in_specs, out_specs = self.catalog.get_smart_ports(ntype, merged_in, merged_out)
            entry = self.catalog.get_entry(ntype)
            category = entry.category if entry else "Utility"

            node_mode = mode_map.get(name, self.default_display_mode)
            if node_mode not in (DISPLAY_COMPACT, DISPLAY_CONNECTED, DISPLAY_FULL):
                node_mode = self.default_display_mode

            item = NodeItem(
                name,
                ntype,
                category,
                in_specs,
                out_specs,
                display_mode=node_mode,
                connected_in=edge_in_attrs.get(name),
                connected_out=edge_out_attrs.get(name),
            )
            pins = pin_map.get(name)
            if isinstance(pins, (list, tuple)) and len(pins) >= 2:
                item._pinned_in_ports = set(pins[0])
                item._pinned_out_ports = set(pins[1])
                if item._pinned_in_ports or item._pinned_out_ports:
                    item.rebuild_ports()

            self.addItem(item)
            self.nodes[name] = item
            if name in self._saved_positions:
                px, py = self._saved_positions[name]
                item.setPos(px, py)
            else:
                created_new.append(item)

        self._ensure_ports_for_edges(edges)
        self._sync_connected_attrs_from_edges(edges)
        self._rebuild_wires(edges)

        self._restore_matching_backdrops(self._current_seeds or existing)
        if created_new:
            self.auto_layout(
                only_nodes=[n.node_name for n in created_new] if len(created_new) < len(self.nodes) else None
            )
        self.status_message.emit(f"Restored {len(self.nodes)} nodes, {len(self.wires)} connections")
        return True

    def _ensure_ports_for_edges(self, edges: list[tuple[str, str, str, str]]) -> None:
        for src_node, src_attr, dst_node, dst_attr in edges:
            src_item = self.nodes.get(src_node)
            if src_item is not None and (
                src_item.get_port(src_attr, "out") is None
                and src_item.get_port(maya_bridge._top_attr_name(src_node, src_attr), "out") is None
            ):
                self._ensure_port_exposed(src_item, src_attr, "out")
            dst_item = self.nodes.get(dst_node)
            if dst_item is not None and (
                dst_item.get_port(dst_attr, "in") is None
                and dst_item.get_port(maya_bridge._top_attr_name(dst_node, dst_attr), "in") is None
            ):
                self._ensure_port_exposed(dst_item, dst_attr, "in")

    def add_existing_node_at(
        self,
        node_name: str,
        scene_pos: QtCore.QPointF,
        include_network: bool = False,
    ) -> NodeItem | None:
        """Append an existing Maya node (or its full network) into the current graph without clearing."""
        if not node_name or not maya_bridge._node_exists(node_name):
            return None

        if include_network:
            self.load_network([node_name], append=True)
            item = self.nodes.get(node_name)
            if item is not None:
                self.clearSelection()
                item.setSelected(True)
            return item

        existing = self.nodes.get(node_name)
        if existing is not None:
            self.clearSelection()
            existing.setSelected(True)
            self.status_message.emit(f"{node_name} is already in this graph")
            return existing

        drop_pos = QtCore.QPointF(scene_pos.x() - NODE_WIDTH * 0.5, scene_pos.y() - 20.0)
        item = self._add_single_node_item(node_name, drop_pos)
        if item is None:
            return None
        if node_name not in self._current_seeds:
            self._current_seeds.append(node_name)

        all_edges = maya_bridge.get_edges_between_nodes(set(self.nodes.keys()))
        self._ensure_ports_for_edges(all_edges)
        self._rebuild_wires(all_edges)

        self.clearSelection()
        item.setSelected(True)
        self.status_message.emit(f"Added {node_name} to graph (Shift+Drop to include full network)")
        return item

    def refresh_from_scene(self) -> None:
        """Re-sync currently displayed nodes and their upstream/downstream connections."""
        if not self.nodes and not self._current_seeds and not self._undo_restore_candidates:
            return
        self.snapshot_positions()
        prev_sel = [it.node_name for it in self.selectedItems() if isinstance(it, NodeItem)]
        seen: set[str] = set()
        existing_seeds: list[str] = []
        for candidate in list(self.nodes.keys()) + list(self._current_seeds) + list(self._undo_restore_candidates):
            if candidate and candidate not in seen and maya_bridge._node_exists(candidate):
                seen.add(candidate)
                existing_seeds.append(candidate)
        if not existing_seeds:
            self.clear_graph(persist=False)
            return
        self._suppress_empty_sel = True
        try:
            hidden_fn = getattr(self, "_group_hidden_nodes_fn", None)
            if getattr(self, "active_group_id", "") and callable(hidden_fn):
                hidden_nodes: set[str] = set(hidden_fn() or ())
                filtered = [n for n in existing_seeds if n not in hidden_nodes]
                if not filtered:
                    self.clear_graph(persist=False)
                else:
                    self.load_exact_nodes(filtered, seeds=filtered)
                upd = getattr(self, "_virtual_wire_updater", None)
                if upd is not None:
                    upd()
            else:
                self.load_network(existing_seeds, append=False, persist_on_clear=False)
            if prev_sel:
                self.set_selection_deferred(True)
                for name in prev_sel:
                    item = self.nodes.get(name)
                    if item is not None:
                        item.setSelected(True)
                self.set_selection_deferred(False)
        finally:
            self._suppress_empty_sel = False

    def _rebuild_wires(self, edges: list[tuple[str, str, str, str]]) -> None:
        self.snapshot_reroutes()
        for w in list(self.wires):
            w.detach()
            self.removeItem(w)
        self.wires.clear()
        for rr in list(self.reroutes):
            self.removeItem(rr)
        self.reroutes.clear()

        rr_by_edge: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for uid, rr_data in self._saved_reroutes.items():
            if uid in self._deleted_reroute_uids:
                continue
            ek = (
                str(rr_data.get("src_node") or ""),
                str(rr_data.get("src_attr") or ""),
                str(rr_data.get("dst_node") or ""),
                str(rr_data.get("dst_attr") or ""),
            )
            if ek[0] and ek[2]:
                entry = dict(rr_data)
                entry["uid"] = uid
                rr_by_edge[ek].append(entry)

        seen_edges: set[tuple[str, str, str, str]] = set()
        for src_node, src_attr, dst_node, dst_attr in edges:
            ek = (src_node, src_attr, dst_node, dst_attr)
            if ek in seen_edges:
                continue
            seen_edges.add(ek)
            src_item = self.nodes.get(src_node)
            dst_item = self.nodes.get(dst_node)
            if not src_item or not dst_item:
                continue
            src_port = src_item.get_port(src_attr, "out")
            if src_port is None:
                src_port = src_item.get_port(maya_bridge._top_attr_name(src_node, src_attr), "out")
            dst_port = dst_item.get_port(dst_attr, "in")
            if dst_port is None:
                dst_port = dst_item.get_port(maya_bridge._top_attr_name(dst_node, dst_attr), "in")
            if not (src_port and dst_port):
                if src_port is None and src_item.display_mode == DISPLAY_CONNECTED:
                    src_item._connected_out_attrs.add(maya_bridge._top_attr_name(src_node, src_attr))
                    src_item.rebuild_ports()
                    src_port = src_item.get_port(src_attr, "out") or src_item.get_port(
                        maya_bridge._top_attr_name(src_node, src_attr), "out"
                    )
                if dst_port is None and dst_item.display_mode == DISPLAY_CONNECTED:
                    dst_item._connected_in_attrs.add(maya_bridge._top_attr_name(dst_node, dst_attr))
                    dst_item.rebuild_ports()
                    dst_port = dst_item.get_port(dst_attr, "in") or dst_item.get_port(
                        maya_bridge._top_attr_name(dst_node, dst_attr), "in"
                    )
            if not (src_port and dst_port):
                continue

            chain_data = rr_by_edge.get(ek, [])
            if chain_data:
                p1 = src_port.socket_scene_pos()
                p2 = dst_port.socket_scene_pos()
                vx, vy = p2.x() - p1.x(), p2.y() - p1.y()
                vlen2 = vx * vx + vy * vy

                def _proj(rd: dict[str, Any]) -> tuple[float, float, str]:
                    rx, ry = float(rd.get("x", 0.0)), float(rd.get("y", 0.0))
                    if vlen2 > 1.0:
                        t = ((rx - p1.x()) * vx + (ry - p1.y()) * vy) / vlen2
                        return (t, rx, str(rd.get("uid", "")))
                    return (rx, ry, str(rd.get("uid", "")))

                chain_data.sort(key=_proj)
                prev_rr: RerouteItem | None = None
                for rd in chain_data:
                    rr = RerouteItem(
                        src_node=src_node,
                        src_attr=src_attr,
                        dst_node=dst_node,
                        dst_attr=dst_attr,
                        data_type=src_port.data_type,
                        uid=str(rd["uid"]),
                    )
                    rr.setPos(float(rd.get("x", 0.0)), float(rd.get("y", 0.0)))
                    self.addItem(rr)
                    self.reroutes.append(rr)
                    seg = WireItem(
                        src_port,
                        dst_port,
                        src_raw_attr=src_attr,
                        dst_raw_attr=dst_attr,
                        routing_mode=self.wire_routing_mode,
                        src_reroute=prev_rr,
                        dst_reroute=rr,
                    )
                    self.addItem(seg)
                    self.wires.append(seg)
                    prev_rr = rr
                last_seg = WireItem(
                    src_port,
                    dst_port,
                    src_raw_attr=src_attr,
                    dst_raw_attr=dst_attr,
                    routing_mode=self.wire_routing_mode,
                    src_reroute=prev_rr,
                    dst_reroute=None,
                )
                self.addItem(last_seg)
                self.wires.append(last_seg)
            else:
                wire = WireItem(
                    src_port,
                    dst_port,
                    src_raw_attr=src_attr,
                    dst_raw_attr=dst_attr,
                    routing_mode=self.wire_routing_mode,
                )
                self.addItem(wire)
                self.wires.append(wire)

        for node_item in self.nodes.values():
            for p in node_item.all_ports():
                p.refresh_inline_state()
        self._assign_wire_lanes()

    def _create_projection_or_stencil_macro(
        self,
        macro_type: str,
        scene_pos: QtCore.QPointF,
        auto_connect_from: PortItem | None = None,
    ) -> NodeItem | None:
        """Create Maya Hypershade-style File/Ramp as Projection (with place3dTexture) or Stencil."""
        import maya.cmds as cmds

        is_proj = macro_type.startswith("projection_")
        tex_type = "file" if macro_type.endswith("_file") else "ramp"
        wrap_type = "projection" if is_proj else "stencil"
        label = f"{tex_type.title()} as {wrap_type.title()}"

        with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk(f"Create {label}"):
            tex_name, _ = maya_bridge.create_shading_node(tex_type, create_sg=False)
            p2d_name = maya_bridge.attach_place2d_to_texture(tex_name)
            wrap_name, _ = maya_bridge.create_shading_node(wrap_type, create_sg=False)
            cmds.connectAttr(f"{tex_name}.outColor", f"{wrap_name}.image", force=True)
            p3d_name = ""
            if is_proj:
                p3d_name = cmds.shadingNode("place3dTexture", asUtility=True)
                cmds.connectAttr(f"{p3d_name}.worldInverseMatrix[0]", f"{wrap_name}.placementMatrix", force=True)

        self.history.record_use(macro_type)

        # Build NodeItems cleanly left-to-right
        w_in, w_out = self.catalog.get_smart_ports(wrap_type, extra_inputs=("image", "placementMatrix") if is_proj else ("image",))
        w_entry = self.catalog.get_entry(wrap_type)
        w_item = NodeItem(
            wrap_name,
            wrap_type,
            w_entry.category if w_entry else "Utility",
            w_in,
            w_out,
            display_mode=self.default_display_mode,
            connected_in={"image", "placementMatrix"} if is_proj else {"image"},
        )
        w_item.setPos(scene_pos)
        self.addItem(w_item)
        self.nodes[wrap_name] = w_item

        t_in, t_out = self.catalog.get_smart_ports(tex_type, extra_inputs=("uvCoord",))
        t_entry = self.catalog.get_entry(tex_type)
        t_item = NodeItem(
            tex_name,
            tex_type,
            t_entry.category if t_entry else "Texture",
            t_in,
            t_out,
            display_mode=self.default_display_mode,
            connected_in={"uvCoord"} if p2d_name else None,
            connected_out={"outColor"},
        )
        t_item.setPos(scene_pos.x() - 310.0, scene_pos.y())
        self.addItem(t_item)
        self.nodes[tex_name] = t_item
        self._connect_items_wire_only(t_item, "outColor", w_item, "image")

        if p2d_name and not self.hide_place2d and p2d_name not in self.nodes:
            p_in, p_out = self.catalog.get_smart_ports("place2dTexture")
            p_entry = self.catalog.get_entry("place2dTexture")
            p_item = NodeItem(
                p2d_name,
                "place2dTexture",
                p_entry.category if p_entry else "Utility",
                p_in,
                p_out,
                display_mode=self.default_display_mode,
                connected_out={"outUV"},
            )
            p_item.setPos(scene_pos.x() - 620.0, scene_pos.y())
            self.addItem(p_item)
            self.nodes[p2d_name] = p_item
            self._connect_items_wire_only(p_item, "outUV", t_item, "uvCoord")

        if p3d_name and p3d_name not in self.nodes:
            p3_in, p3_out = self.catalog.get_smart_ports("place3dTexture", extra_outputs=("worldInverseMatrix",))
            p3_entry = self.catalog.get_entry("place3dTexture")
            p3_item = NodeItem(
                p3d_name,
                "place3dTexture",
                p3_entry.category if p3_entry else "Utility",
                p3_in,
                p3_out,
                display_mode=self.default_display_mode,
                connected_out={"worldInverseMatrix"},
            )
            p3_item.setPos(scene_pos.x() - 310.0, scene_pos.y() + 190.0)
            self.addItem(p3_item)
            self.nodes[p3d_name] = p3_item
            self._connect_items_wire_only(p3_item, "worldInverseMatrix", w_item, "placementMatrix")

        if auto_connect_from is not None:
            self._auto_connect_new_node(auto_connect_from, w_item)

        self.clearSelection()
        w_item.setSelected(True)
        self.status_message.emit(f"Created {label}: {wrap_name}")
        self.graph_mutated.emit()
        return w_item

    def add_node_at(self, node_type: str, scene_pos: QtCore.QPointF, auto_connect_from: PortItem | None = None) -> NodeItem | None:
        if not self.active_group_id and node_type:
            # MaterialX rule: never drop raw nodes onto Root — auto-create a Group and enter it!
            self.root_node_create_requested.emit(node_type, scene_pos)
            return None
        if node_type in ("projection_file", "projection_ramp", "stencil_file", "stencil_ramp"):
            return self._create_projection_or_stencil_macro(node_type, scene_pos, auto_connect_from=auto_connect_from)
        is_shader = (self.catalog.get_entry(node_type) and self.catalog.get_entry(node_type).maya_kind == "shader")
        needs_p2d = node_type in maya_bridge.TEXTURE_2D_WITH_PLACE2D

        with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk(f"Create {node_type}"):
            node_name, sg_name = maya_bridge.create_shading_node(node_type, create_sg=bool(is_shader))
            p2d_name = maya_bridge.attach_place2d_to_texture(node_name) if needs_p2d else ""

        self.history.record_use(node_type)

        extra_in = ("uvCoord",) if needs_p2d else ()
        in_specs, out_specs = self.catalog.get_smart_ports(node_type, extra_inputs=extra_in)
        entry = self.catalog.get_entry(node_type)
        category = entry.category if entry else "Utility"

        item = NodeItem(
            node_name,
            node_type,
            category,
            in_specs,
            out_specs,
            display_mode=self.default_display_mode,
        )
        item.setPos(scene_pos)
        self.addItem(item)
        self.nodes[node_name] = item

        # Show attached place2dTexture node when Place2D is enabled
        if p2d_name and not self.hide_place2d and p2d_name not in self.nodes:
            p_in, p_out = self.catalog.get_smart_ports("place2dTexture")
            p_entry = self.catalog.get_entry("place2dTexture")
            p_item = NodeItem(
                p2d_name,
                "place2dTexture",
                p_entry.category if p_entry else "Utility",
                p_in,
                p_out,
                display_mode=self.default_display_mode,
                connected_out={"outUV"},
            )
            p_item.setPos(scene_pos.x() - 270.0, scene_pos.y())
            self.addItem(p_item)
            self.nodes[p2d_name] = p_item
            self._connect_items_wire_only(p_item, "outUV", item, "uvCoord")

        # Also show newly created shadingEngine if shader was created
        if sg_name and sg_name not in self.nodes:
            sg_in, sg_out = self.catalog.get_smart_ports("shadingEngine")
            sg_item = NodeItem(
                sg_name,
                "shadingEngine",
                "Shading Group",
                sg_in,
                sg_out,
                display_mode=self.default_display_mode,
                connected_in={"surfaceShader"},
            )
            sg_item.setPos(scene_pos.x() + 300.0, scene_pos.y())
            self.addItem(sg_item)
            self.nodes[sg_name] = sg_item
            self._connect_items_wire_only(item, "outColor", sg_item, "surfaceShader")

        # Auto-connect if dropped from a wire drag
        if auto_connect_from is not None:
            self._auto_connect_new_node(auto_connect_from, item)

        self.clearSelection()
        item.setSelected(True)
        self.status_message.emit(f"Created {node_name} ({node_type})")
        self.graph_mutated.emit()
        return item

    def _connect_items_wire_only(self, src_item: NodeItem, src_attr: str, dst_item: NodeItem, dst_attr: str) -> None:
        if src_item.get_port(src_attr, "out") is None:
            src_item._connected_out_attrs.add(src_attr)
            src_item.rebuild_ports()
        if dst_item.get_port(dst_attr, "in") is None:
            dst_item._connected_in_attrs.add(dst_attr)
            dst_item.rebuild_ports()
        sp = src_item.get_port(src_attr, "out")
        dp = dst_item.get_port(dst_attr, "in")
        if sp and dp:
            w = WireItem(sp, dp, routing_mode=self.wire_routing_mode)
            self.addItem(w)
            self.wires.append(w)
            sp.refresh_inline_state()
            dp.refresh_inline_state()
            self._sync_node_connected_ports([src_item, dst_item])
            self._assign_wire_lanes()

    def _auto_connect_new_node(self, origin_port: PortItem, new_item: NodeItem) -> None:
        if origin_port.direction == "out":
            # Prefer matching data type, else first input port
            target_spec = next(
                (p for p in new_item.in_port_specs if p.data_type == origin_port.data_type),
                new_item.in_port_specs[0] if new_item.in_port_specs else None,
            )
            if target_spec is not None:
                target_port = new_item.input_ports.get(target_spec.name)
                if target_port is None:
                    new_item._connected_in_attrs.add(target_spec.name)
                    new_item.rebuild_ports()
                    target_port = new_item.input_ports.get(target_spec.name)
                if target_port is not None:
                    self.perform_connection(origin_port, target_port)
        else:
            target_spec = next(
                (p for p in new_item.out_port_specs if p.data_type == origin_port.data_type),
                new_item.out_port_specs[0] if new_item.out_port_specs else None,
            )
            if target_spec is not None:
                target_port = new_item.output_ports.get(target_spec.name)
                if target_port is None:
                    new_item._connected_out_attrs.add(target_spec.name)
                    new_item.rebuild_ports()
                    target_port = new_item.output_ports.get(target_spec.name)
                if target_port is not None:
                    self.perform_connection(target_port, origin_port)

    def is_wiring(self) -> bool:
        return self._drag_port is not None

    def clear_mouse_grabber(self) -> None:
        grabber = self.mouseGrabberItem()
        if grabber is not None:
            grabber.ungrabMouse()

    def _clear_snap_highlight(self) -> None:
        if self._snap_port is not None:
            old = self._snap_port
            self._snap_port = None
            old._snap_highlight = False
            old.node_item._invalidate_bake()
        if self._hovered_boundary is not None:
            self._hovered_boundary.set_drop_highlight(False)
            self._hovered_boundary = None

    def _find_boundary_target(self, scene_pos: QtCore.QPointF, origin: PortItem) -> GroupBoundaryItem | None:
        if origin.is_other_port or not self.boundary_items:
            return None
        want_kind = "output" if origin.direction == "out" else "input"
        b_item = self.boundary_items.get(want_kind)
        if b_item is None:
            return None
        local = b_item.mapFromScene(scene_pos)
        if b_item.boundingRect().adjusted(-18.0, -18.0, 18.0, 18.0).contains(local):
            return b_item
        return None

    def cancel_wire_drag(self, notify: bool = True) -> None:
        self.clear_mouse_grabber()
        self._clear_snap_highlight()
        was_active = self._drag_port is not None
        self._drag_port = None
        self._wire_sticky = False
        if self._temp_wire is not None:
            self.removeItem(self._temp_wire)
            self._temp_wire = None
        if notify and was_active:
            self.status_message.emit("Connection cancelled")

    def start_wire_drag(
        self,
        port: PortItem,
        scene_pos: QtCore.QPointF | None = None,
        sticky: bool = False,
    ) -> None:
        self.cancel_wire_drag(notify=False)
        self.clear_mouse_grabber()
        self._drag_port = port
        self._wire_sticky = sticky
        self._wire_start_scene_pos = scene_pos if scene_pos is not None else port.socket_scene_pos()
        self._temp_wire = TempWireItem(port.socket_scene_pos(), theme.get_port_color(port.data_type), port.direction)
        self.addItem(self._temp_wire)
        if scene_pos is not None:
            self.update_wire_drag(scene_pos)
        target_kind = "input" if port.direction == "out" else "output"
        self.status_message.emit(
            f"Connecting {port.node_item.node_name}.{port.name} — move near a compatible {target_kind} to snap, or click empty space to cancel"
        )

    def _find_snap_target(self, scene_pos: QtCore.QPointF, origin: PortItem) -> PortItem | None:
        want_dir = "in" if origin.direction == "out" else "out"
        best_port: PortItem | None = None
        best_score = float("inf")

        for node_item in self.nodes.values():
            if node_item is origin.node_item:
                continue

            candidates: list[PortItem] = []
            other_port = node_item.other_in_port if want_dir == "in" else node_item.other_out_port
            candidates.append(other_port)

            if not node_item.collapsed:
                ports = node_item.input_ports.values() if want_dir == "in" else node_item.output_ports.values()
                candidates.extend(ports)

            for p in candidates:
                tier = port_compatibility_tier(origin.data_type, p.data_type, is_other=p.is_other_port)
                if tier is None:
                    continue

                sp = p.socket_scene_pos()
                d = math.hypot(sp.x() - scene_pos.x(), sp.y() - scene_pos.y())

                # Allow snapping when cursor is over the port row itself or within magnetic radius
                in_row = False
                if not p.is_other_port:
                    local_pos = node_item.mapFromScene(scene_pos)
                    in_row = p._row_rect.contains(local_pos)

                if tier == 0:
                    max_r = 34.0
                    penalty = 0.0
                elif tier == 1:
                    max_r = 26.0
                    penalty = 10.0
                else:
                    max_r = 28.0
                    penalty = 6.0

                if d <= max_r or in_row:
                    score = min(d, max_r) + penalty
                    if score < best_score:
                        best_score = score
                        best_port = p

        # Also allow magnetic snapping directly onto ReferenceNodeItem input/output ports
        for ref_item in self.ref_items.values():
            if ref_item.target_node == origin.node_item.node_name:
                continue
            r_ports = ref_item.input_ports if want_dir == "in" else ref_item.output_ports
            for rp in r_ports:
                sp = (
                    ref_item.input_port_scene_pos(rp.id)
                    if want_dir == "in"
                    else ref_item.output_port_scene_pos(rp.id)
                )
                d = math.hypot(sp.x() - scene_pos.x(), sp.y() - scene_pos.y())
                if d <= 34.0 and d < best_score:
                    best_score = d
                    best_port = GroupOutputPortProxy(ref_item, rp, direction=want_dir)  # type: ignore[assignment]
        return best_port

    def update_wire_drag(self, scene_pos: QtCore.QPointF) -> None:
        if self._drag_port is None or self._temp_wire is None:
            return
        b_target = self._find_boundary_target(scene_pos, self._drag_port)
        snap_target = None if b_target is not None else self._find_snap_target(scene_pos, self._drag_port)
        if b_target is not self._hovered_boundary:
            if self._hovered_boundary is not None:
                self._hovered_boundary.set_drop_highlight(False)
            self._hovered_boundary = b_target
            if b_target is not None:
                b_target.set_drop_highlight(True)

        if snap_target is not self._snap_port:
            if self._snap_port is not None:
                old = self._snap_port
                self._snap_port = None
                old._snap_highlight = False
                old.node_item._invalidate_bake()
            self._snap_port = snap_target
            if snap_target is not None:
                snap_target._snap_highlight = True
                snap_target.node_item._invalidate_bake()

        if snap_target is not None:
            self._temp_wire.set_end_pos(snap_target.socket_scene_pos(), snapped=True)
        elif b_target is not None:
            self._temp_wire.set_end_pos(scene_pos, snapped=True)
        else:
            self._temp_wire.set_end_pos(scene_pos, snapped=False)

    def _complete_port_connection(
        self,
        origin: PortItem,
        target: PortItem,
        scene_pos: QtCore.QPointF,
        view: "GraphView",
    ) -> None:
        if target.is_other_port:
            gpos = view.mapToGlobal(view.mapFromScene(scene_pos))
            self.handle_other_port_click(
                target.node_item,
                target.direction,
                gpos,
                connect_from=origin,
                view=view,
            )
            return

        src_p, dst_p = (origin, target) if origin.direction == "out" else (target, origin)
        options = maya_bridge.get_channel_picker_options(
            src_p.node_item.node_name,
            src_p.name,
            dst_p.node_item.node_name,
            dst_p.name,
        )
        if options:
            menu = QtWidgets.QMenu(view)
            for actual_attr, label in options:
                act = QAction(label, menu)
                act.triggered.connect(
                    lambda _=False, a=actual_attr, sp=src_p, dp=dst_p: self.perform_connection(
                        sp, dp, src_attr_override=a
                    )
                )
                menu.addAction(act)
            gpos = view.mapToGlobal(view.mapFromScene(scene_pos))

            def _open_menu(m=menu, gp=gpos, v=view) -> None:
                if not shiboken.isValid(v):
                    return
                if hasattr(m, "exec"):
                    m.exec(gp)
                else:
                    m.exec_(gp)

            QtCore.QTimer.singleShot(0, _open_menu)
        else:
            self.perform_connection(src_p, dst_p)

    def handle_wire_release(self, scene_pos: QtCore.QPointF, view: "GraphView") -> None:
        if self._drag_port is None:
            return
        self.update_wire_drag(scene_pos)
        origin = self._drag_port
        target = self._snap_port

        drag_dist = math.hypot(
            scene_pos.x() - self._wire_start_scene_pos.x(),
            scene_pos.y() - self._wire_start_scene_pos.y(),
        )
        # If user deliberately dragged onto a Group Input / Group Output boundary card, expose immediately!
        b_target = self._hovered_boundary or self._find_boundary_target(scene_pos, origin)
        if b_target is not None and drag_dist >= 8.0:
            self.cancel_wire_drag(notify=False)
            self.group_port_dropped.emit(
                b_target.group_id,
                b_target.kind,
                origin.node_item.node_name,
                origin.name,
                origin.data_type,
            )
            return

        # If user deliberately dragged onto a snapped target, complete right away
        if not self._wire_sticky and target is not None and drag_dist >= 12.0:
            self.cancel_wire_drag(notify=False)
            self._complete_port_connection(origin, target, scene_pos, view)
            return

        # Otherwise switch into sticky mode: wire stays attached to mouse until next click
        self._wire_sticky = True

    def handle_sticky_wire_click(self, scene_pos: QtCore.QPointF, view: "GraphView") -> None:
        if self._drag_port is None:
            return
        self.update_wire_drag(scene_pos)
        origin = self._drag_port
        target = self._snap_port
        b_target = self._hovered_boundary or self._find_boundary_target(scene_pos, origin)

        if target is not None:
            self.cancel_wire_drag(notify=False)
            self._complete_port_connection(origin, target, scene_pos, view)
            return

        if b_target is not None:
            self.cancel_wire_drag(notify=False)
            self.group_port_dropped.emit(
                b_target.group_id,
                b_target.kind,
                origin.node_item.node_name,
                origin.name,
                origin.data_type,
            )
            return

        # Clicked in empty space or non-compatible area -> cancel wiring
        self.cancel_wire_drag(notify=True)

    def _ensure_port_exposed(self, node_item: NodeItem, attr_name: str, direction: str) -> PortItem | None:
        """Expose attr_name (or its parent compound + expanded child) on node_item and return its PortItem."""
        ports = node_item.input_ports if direction == "in" else node_item.output_ports
        if attr_name in ports:
            return ports[attr_name]

        # Check if attr_name is a child of an already-known or hidden compound attribute
        all_in, all_out = self.catalog.get_all_connectable_attrs(node_item.node_type)
        all_specs = all_in if direction == "in" else all_out
        top_attr = attr_name
        is_child = False
        for spec in all_specs:
            if spec.name == attr_name:
                break
            if any(ch.name == attr_name for ch in spec.children):
                top_attr = spec.name
                is_child = True
                break

        ex_in, ex_out = self._extra_ports.setdefault(node_item.node_name, (set(), set()))
        if direction == "in":
            ex_in.add(top_attr)
        else:
            ex_out.add(top_attr)

        if is_child:
            node_item._expanded_ports.add((direction, top_attr))

        current_edges = list(
            dict.fromkeys(
                (
                    w.src_port.node_item.node_name,
                    w.src_raw_attr,
                    w.dst_port.node_item.node_name,
                    w.dst_raw_attr,
                )
                for w in self.wires
            )
        )
        connected_in = {
            maya_bridge._top_attr_name(d, da)
            for _, _, d, da in current_edges
            if d == node_item.node_name
        }
        connected_out = {
            maya_bridge._top_attr_name(s, sa)
            for s, sa, _, _ in current_edges
            if s == node_item.node_name
        }
        in_specs, out_specs = self.catalog.get_smart_ports(
            node_item.node_type, ex_in | connected_in, ex_out | connected_out
        )
        node_item.in_port_specs = in_specs
        node_item.out_port_specs = out_specs
        node_item.pin_port(top_attr, direction)
        if node_item.display_mode == DISPLAY_COMPACT:
            node_item.display_mode = DISPLAY_CONNECTED
        node_item.rebuild_ports()
        self._rebuild_wires(current_edges)

        ports = node_item.input_ports if direction == "in" else node_item.output_ports
        return ports.get(attr_name) or ports.get(top_attr)

    def handle_other_port_click(
        self,
        node_item: NodeItem,
        direction: str,
        screen_pos: QtCore.QPoint,
        connect_from: PortItem | None = None,
        view: "GraphView | None" = None,
    ) -> None:
        exposed_attrs = set(node_item.input_ports.keys() if direction == "in" else node_item.output_ports.keys())
        source_dtype = connect_from.data_type if connect_from is not None else None

        def on_choose(attr_name: str) -> None:
            chosen_port = self._ensure_port_exposed(node_item, attr_name, direction)
            if chosen_port is None:
                return
            if connect_from is not None:
                src_p, dst_p = (connect_from, chosen_port) if connect_from.direction == "out" else (chosen_port, connect_from)
                options = maya_bridge.get_channel_picker_options(
                    src_p.node_item.node_name,
                    src_p.name,
                    dst_p.node_item.node_name,
                    dst_p.name,
                )
                if options and view is not None:
                    menu = QtWidgets.QMenu(view)
                    for actual_attr, label in options:
                        act = QAction(label, menu)
                        act.triggered.connect(
                            lambda _=False, a=actual_attr, sp=src_p, dp=dst_p: self.perform_connection(
                                sp, dp, src_attr_override=a
                            )
                        )
                        menu.addAction(act)

                    def _open_other_menu(m=menu, gp=screen_pos, v=view) -> None:
                        if not shiboken.isValid(v):
                            return
                        if hasattr(m, "exec"):
                            m.exec(gp)
                        else:
                            m.exec_(gp)

                    QtCore.QTimer.singleShot(0, _open_other_menu)
                else:
                    self.perform_connection(src_p, dst_p)
            else:
                self.start_wire_drag(chosen_port, sticky=True)

        parent_w = view or (self.views()[0] if self.views() else None)
        popup = OtherAttrPickerPopup(
            self.catalog,
            node_name=node_item.node_name,
            node_type=node_item.node_type,
            direction=direction,
            source_data_type=source_dtype,
            exposed_attrs=exposed_attrs,
            on_choose_attr=on_choose,
            parent=parent_w,
        )
        popup.move(screen_pos)
        popup.show()

    def _remove_wires_for_input(self, dst_port: PortItem) -> None:
        ports_to_clear = [dst_port]
        node_item = dst_port.node_item
        for ch in dst_port.spec.children:
            cp = node_item.input_ports.get(ch.name)
            if cp is not None:
                ports_to_clear.append(cp)
        if dst_port.spec.parent_name:
            pp = node_item.input_ports.get(dst_port.spec.parent_name)
            if pp is not None:
                for w in list(pp.wires):
                    if w.dst_raw_attr == dst_port.spec.parent_name:
                        w.detach()
                        if w in self.wires:
                            self.wires.remove(w)
                        self.removeItem(w)

        for p in ports_to_clear:
            for w in list(p.wires):
                w.detach()
                if w in self.wires:
                    self.wires.remove(w)
                self.removeItem(w)

    def perform_connection(
        self,
        src_port: PortItem,
        dst_port: PortItem,
        src_attr_override: str | None = None,
    ) -> bool:
        actual_src_attr = src_attr_override or src_port.name
        with maya_bridge.suppress_scene_monitor():
            ok, msg = maya_bridge.connect_plugs(
                src_port.node_item.node_name,
                actual_src_attr,
                dst_port.node_item.node_name,
                dst_port.name,
            )
            self.status_message.emit(msg)
            if not ok:
                return False

            src_is_v = getattr(src_port, "is_virtual_group_port", False)
            dst_is_v = getattr(dst_port, "is_virtual_group_port", False)
            if src_is_v or dst_is_v:
                if not src_is_v:
                    src_port.refresh_inline_state()
                    self._sync_node_connected_ports([src_port.node_item])
                if not dst_is_v:
                    self._remove_wires_for_input(dst_port)
                    dst_port.refresh_inline_state()
                    self._sync_node_connected_ports([dst_port.node_item])
            else:
                self._remove_wires_for_input(dst_port)
                wire = WireItem(
                    src_port,
                    dst_port,
                    src_raw_attr=actual_src_attr,
                    dst_raw_attr=dst_port.name,
                    routing_mode=self.wire_routing_mode,
                )
                self.addItem(wire)
                self.wires.append(wire)
                src_port.refresh_inline_state()
                dst_port.refresh_inline_state()
                self._sync_node_connected_ports([src_port.node_item, dst_port.node_item])
                self._assign_wire_lanes()
            upd = getattr(self, "_virtual_wire_updater", None)
            if upd is not None:
                upd()
        self.plug_edited.emit(dst_port.node_item.node_name)
        self.graph_mutated.emit()
        return True

    def _add_single_node_item(
        self,
        node_name: str,
        pos: QtCore.QPointF,
        extra_in: set[str] | None = None,
        extra_out: set[str] | None = None,
    ) -> NodeItem | None:
        import maya.cmds as cmds

        if node_name in self.nodes:
            return self.nodes[node_name]
        if not maya_bridge._node_exists(node_name):
            return None
        ntype = cmds.nodeType(node_name)
        ex_in, ex_out = self._extra_ports.get(node_name, (set(), set()))
        merged_in = set(ex_in) | set(extra_in or ())
        merged_out = set(ex_out) | set(extra_out or ())
        in_specs, out_specs = self.catalog.get_smart_ports(ntype, merged_in, merged_out)
        entry = self.catalog.get_entry(ntype)
        category = entry.category if entry else "Utility"
        item = NodeItem(
            node_name,
            ntype,
            category,
            in_specs,
            out_specs,
            display_mode=self.default_display_mode,
        )
        item.setPos(pos)
        self.addItem(item)
        self.nodes[node_name] = item
        self._saved_positions[node_name] = (pos.x(), pos.y())
        return item

    def sync_connection_wire(
        self,
        src_node: str,
        src_attr: str,
        dst_node: str,
        dst_attr: str,
    ) -> None:
        """Incrementally sync one connection in the graph without clearing or writing fileInfo."""
        dst_item = self.nodes.get(dst_node)
        if dst_item is None:
            return
        src_item = self.nodes.get(src_node)
        if src_item is None:
            src_top = maya_bridge._top_attr_name(src_node, src_attr)
            pos = QtCore.QPointF(dst_item.pos().x() - (NODE_WIDTH + 90.0), dst_item.pos().y())
            src_item = self._add_single_node_item(src_node, pos, extra_out={src_top})
            if src_item is None:
                return

        sp = self._ensure_port_exposed(src_item, src_attr, "out")
        if sp is None:
            sp = src_item.get_port(maya_bridge._top_attr_name(src_node, src_attr), "out")
        dp = self._ensure_port_exposed(dst_item, dst_attr, "in")
        if dp is None:
            dp = dst_item.get_port(maya_bridge._top_attr_name(dst_node, dst_attr), "in")
        if not sp or not dp:
            return

        # Re-fetch after potential rebuild_ports inside _ensure_port_exposed
        sp = src_item.get_port(src_attr, "out") or src_item.get_port(maya_bridge._top_attr_name(src_node, src_attr), "out")
        dp = dst_item.get_port(dst_attr, "in") or dst_item.get_port(maya_bridge._top_attr_name(dst_node, dst_attr), "in")
        if not sp or not dp:
            return

        self._remove_wires_for_input(dp)
        wire = WireItem(
            sp,
            dp,
            src_raw_attr=src_attr,
            dst_raw_attr=dst_attr,
            routing_mode=self.wire_routing_mode,
        )
        self.addItem(wire)
        self.wires.append(wire)
        sp.refresh_inline_state()
        dp.refresh_inline_state()
        self._sync_node_connected_ports([src_item, dst_item])
        self._assign_wire_lanes()
        upd = getattr(self, "_virtual_wire_updater", None)
        if upd is not None:
            upd()

    def sync_input_disconnected(self, dst_node: str, dst_attr: str) -> None:
        """Incrementally remove wire(s) feeding dst_node.dst_attr without rebuilding the graph."""
        dst_item = self.nodes.get(dst_node)
        if dst_item is None:
            return
        dp = dst_item.get_port(dst_attr, "in") or dst_item.get_port(
            maya_bridge._top_attr_name(dst_node, dst_attr), "in"
        )
        if dp is None:
            return
        self._remove_wires_for_input(dp)
        dp.refresh_inline_state()
        self._sync_node_connected_ports([dst_item])
        self._assign_wire_lanes()
        upd = getattr(self, "_virtual_wire_updater", None)
        if upd is not None:
            upd()

    def sync_mapped_texture_nodes(
        self,
        created_nodes: list[str],
        dst_node: str,
        dst_attr: str,
    ) -> None:
        """Incrementally add newly mapped texture chain nodes and their wires."""
        import maya.cmds as cmds

        dst_item = self.nodes.get(dst_node)
        if dst_item is None or not created_nodes:
            return

        base_pos = dst_item.pos()
        has_bump = any(
            maya_bridge._node_exists(n) and cmds.nodeType(n) != "file" and cmds.nodeType(n) != "place2dTexture"
            for n in created_nodes
        )
        for n in created_nodes:
            if not maya_bridge._node_exists(n) or n in self.nodes:
                continue
            ntype = cmds.nodeType(n)
            if self.hide_place2d and ntype == "place2dTexture":
                continue
            if ntype == "place2dTexture":
                x_off = -(NODE_WIDTH + 90.0) * (3 if has_bump else 2)
            elif ntype == "file":
                x_off = -(NODE_WIDTH + 90.0) * (2 if has_bump else 1)
            else:
                x_off = -(NODE_WIDTH + 90.0)
            self._add_single_node_item(n, QtCore.QPointF(base_pos.x() + x_off, base_pos.y()))

        # Wire all newly created connections cleanly
        check_targets = [n for n in created_nodes if n in self.nodes]
        if dst_node not in check_targets:
            check_targets.append(dst_node)
        for target in check_targets:
            pairs = cmds.listConnections(target, source=True, destination=False, plugs=True, connections=True) or []
            p2d_wired: set[str] = set()
            for i in range(0, len(pairs), 2):
                d_plug, s_plug = pairs[i], pairs[i + 1]
                s_node, s_attr = s_plug.split(".", 1)
                d_attr = d_plug.split(".", 1)[1]
                if s_node not in self.nodes:
                    continue
                if cmds.nodeType(s_node) == "place2dTexture":
                    s_top = maya_bridge._top_attr_name(s_node, s_attr)
                    d_top = maya_bridge._top_attr_name(target, d_attr)
                    if s_top in maya_bridge.PLACE2D_REDUNDANT_ATTRS or d_top in maya_bridge.PLACE2D_REDUNDANT_ATTRS:
                        continue
                    if s_node in p2d_wired:
                        continue
                    p2d_wired.add(s_node)
                self.sync_connection_wire(s_node, s_attr, target, d_attr)

    def duplicate_selected(self, offset: tuple[float, float] = (45.0, 45.0)) -> list[NodeItem]:
        """Duplicate selected nodes in Maya + graph, preserving internal connections."""
        sel_nodes = [it for it in self.selectedItems() if isinstance(it, NodeItem)]
        if not sel_nodes:
            return []
        return self._duplicate_node_list(
            [(n.node_name, n.pos().x(), n.pos().y()) for n in sel_nodes],
            offset=offset,
        )

    def copy_selected(self) -> None:
        sel_nodes = [it for it in self.selectedItems() if isinstance(it, NodeItem)]
        if not sel_nodes:
            return
        self._clipboard_nodes = [(n.node_name, n.pos().x(), n.pos().y()) for n in sel_nodes]
        self.status_message.emit(f"Copied {len(self._clipboard_nodes)} node(s)")

    def paste_clipboard(self, target_scene_pos: QtCore.QPointF | None = None) -> list[NodeItem]:
        if not self._clipboard_nodes:
            return []
        if target_scene_pos is not None:
            min_x = min(x for _, x, _ in self._clipboard_nodes)
            min_y = min(y for _, _, y in self._clipboard_nodes)
            offset = (target_scene_pos.x() - min_x, target_scene_pos.y() - min_y)
        else:
            offset = (50.0, 50.0)
        return self._duplicate_node_list(self._clipboard_nodes, offset=offset)

    def _duplicate_node_list(
        self,
        items_info: list[tuple[str, float, float]],
        offset: tuple[float, float],
    ) -> list[NodeItem]:
        import maya.cmds as cmds

        names = [n for n, _, _ in items_info]
        with maya_bridge.suppress_scene_monitor():
            new_names, old_to_new = maya_bridge.duplicate_graph_nodes(names)
        if not new_names:
            return []

        pos_map = {n: (x, y) for n, x, y in items_info}
        created_items: list[NodeItem] = []
        self.clearSelection()

        for old_name, new_name in old_to_new.items():
            ntype = cmds.nodeType(new_name)
            in_specs, out_specs = self.catalog.get_smart_ports(ntype)
            entry = self.catalog.get_entry(ntype)
            category = entry.category if entry else "Utility"
            item = NodeItem(
                new_name,
                ntype,
                category,
                in_specs,
                out_specs,
                display_mode=self.default_display_mode,
            )
            ox, oy = pos_map.get(old_name, (0.0, 0.0))
            item.setPos(ox + offset[0], oy + offset[1])
            self.addItem(item)
            self.nodes[new_name] = item
            item.setSelected(True)
            created_items.append(item)

        # Wire internal edges among newly created duplicates
        net = maya_bridge.get_network_for_nodes(new_names, max_depth=1, hide_place2d=self.hide_place2d)
        new_set = set(new_names)
        internal_edges = [e for e in net.get("edges", []) if e[0] in new_set and e[2] in new_set]
        self._sync_connected_attrs_from_edges(internal_edges, target_items=created_items)
        for src_n, s_attr, dst_n, d_attr in internal_edges:
            si = self.nodes.get(src_n)
            di = self.nodes.get(dst_n)
            if si and di:
                sp = si.get_port(s_attr, "out") or si.get_port(maya_bridge._top_attr_name(src_n, s_attr), "out")
                dp = di.get_port(d_attr, "in") or di.get_port(maya_bridge._top_attr_name(dst_n, d_attr), "in")
                if sp and dp:
                    w = WireItem(
                        sp,
                        dp,
                        src_raw_attr=s_attr,
                        dst_raw_attr=d_attr,
                        routing_mode=self.wire_routing_mode,
                    )
                    self.addItem(w)
                    self.wires.append(w)

        self._sync_node_connected_ports(created_items)
        self._assign_wire_lanes()
        self.status_message.emit(f"Duplicated {len(created_items)} node(s)")
        self.graph_mutated.emit()
        return created_items

    def import_dropped_images(self, paths: list[str], scene_pos: QtCore.QPointF) -> list[str]:
        """Create file + place2dTexture nodes for dropped image files at scene_pos."""
        created_files: list[str] = []
        self.clearSelection()
        y_off = 0.0
        with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk("Drop Textures"):
            for path in paths:
                fnode, p2d = maya_bridge.create_file_texture_node(path, auto_colorspace=True)
                created_files.append(fnode)

                f_in, f_out = self.catalog.get_smart_ports("file", extra_inputs=("uvCoord",))
                f_entry = self.catalog.get_entry("file")
                f_item = NodeItem(
                    fnode,
                    "file",
                    f_entry.category if f_entry else "Texture",
                    f_in,
                    f_out,
                    display_mode=self.default_display_mode,
                    connected_in={"uvCoord"} if not self.hide_place2d else None,
                )
                f_item.setPos(scene_pos.x(), scene_pos.y() + y_off)
                self.addItem(f_item)
                self.nodes[fnode] = f_item
                f_item.setSelected(True)

                if not self.hide_place2d:
                    p_in, p_out = self.catalog.get_smart_ports("place2dTexture")
                    p_entry = self.catalog.get_entry("place2dTexture")
                    p_item = NodeItem(
                        p2d,
                        "place2dTexture",
                        p_entry.category if p_entry else "Utility",
                        p_in,
                        p_out,
                        display_mode=self.default_display_mode,
                        connected_out={"outUV"},
                    )
                    p_item.setPos(scene_pos.x() - 270.0, scene_pos.y() + y_off)
                    self.addItem(p_item)
                    self.nodes[p2d] = p_item
                    self._connect_items_wire_only(p_item, "outUV", f_item, "uvCoord")

                y_off += max(150.0, f_item.total_height() + 26.0)

        self._assign_wire_lanes()
        self.history.record_use("file")
        self.status_message.emit(f"Imported {len(created_files)} texture(s)")
        self.graph_mutated.emit()
        return created_files

    def _remove_edge_chain(self, edge_key: tuple[str, str, str, str], delete_saved_reroutes: bool = True) -> None:
        """Remove every wire segment and reroute dot belonging to a given Maya edge key."""
        for w in list(self.wires):
            if w.edge_key() == edge_key:
                w.detach()
                self.wires.remove(w)
                self.removeItem(w)
        for rr in list(self.reroutes):
            if rr.edge_key() == edge_key:
                self.reroutes.remove(rr)
                self.removeItem(rr)
                if delete_saved_reroutes:
                    self._deleted_reroute_uids.add(rr.uid)
                    self._saved_reroutes.pop(rr.uid, None)

    def insert_reroute_on_wire(
        self,
        wire: WireItem,
        scene_pos: QtCore.QPointF,
    ) -> RerouteItem | None:
        """Insert a virtual Bifrost-style pass/reroute dot on wire without modifying Maya DG."""
        if wire not in self.wires:
            return None
        src_port = wire.src_port
        dst_port = wire.dst_port
        src_raw = wire.src_raw_attr
        dst_raw = wire.dst_raw_attr
        prev_rr = wire.src_reroute
        next_rr = wire.dst_reroute

        rr = RerouteItem(
            src_node=src_port.node_item.node_name,
            src_attr=src_raw,
            dst_node=dst_port.node_item.node_name,
            dst_attr=dst_raw,
            data_type=src_port.data_type,
        )
        rr.setPos(scene_pos)
        self.addItem(rr)
        self.reroutes.append(rr)
        self._saved_reroutes[rr.uid] = rr.to_dict()
        self._deleted_reroute_uids.discard(rr.uid)

        wire.detach()
        self.wires.remove(wire)
        self.removeItem(wire)

        seg1 = WireItem(
            src_port,
            dst_port,
            src_raw_attr=src_raw,
            dst_raw_attr=dst_raw,
            routing_mode=self.wire_routing_mode,
            src_reroute=prev_rr,
            dst_reroute=rr,
        )
        seg2 = WireItem(
            src_port,
            dst_port,
            src_raw_attr=src_raw,
            dst_raw_attr=dst_raw,
            routing_mode=self.wire_routing_mode,
            src_reroute=rr,
            dst_reroute=next_rr,
        )
        self.addItem(seg1)
        self.addItem(seg2)
        self.wires.extend([seg1, seg2])

        # Snap immediately after attaching segments so the new dot lands flat on the port/grid axis
        snapped_pos = rr._compute_snapped_pos(scene_pos, show_guides=False)
        if snapped_pos != scene_pos:
            rr.setPos(snapped_pos)
        self._saved_reroutes[rr.uid] = rr.to_dict()

        self._assign_wire_lanes()
        self.clearSelection()
        rr.setSelected(True)
        self.persist_layout_to_maya()
        self.status_message.emit(
            f"Inserted Pass / Reroute dot on {src_port.node_item.node_name}.{src_raw} → {dst_port.node_item.node_name}.{dst_raw} (Del removes dot)"
        )
        return rr

    def find_wire_near(self, scene_pos: QtCore.QPointF, radius: float = 36.0) -> WireItem | None:
        """Return the closest WireItem whose path passes within radius of scene_pos."""
        probe = QtCore.QRectF(
            scene_pos.x() - radius,
            scene_pos.y() - radius,
            radius * 2.0,
            radius * 2.0,
        )
        best_wire: WireItem | None = None
        best_dist = float("inf")
        for w in self.wires:
            path = w.path()
            if not path.intersects(probe):
                continue
            steps = 24
            for i in range(steps + 1):
                pt = path.pointAtPercent(i / float(steps))
                d = math.hypot(pt.x() - scene_pos.x(), pt.y() - scene_pos.y())
                if d < best_dist:
                    best_dist = d
                    best_wire = w
        return best_wire if best_dist <= radius else None

    def insert_reroute_at_cursor(self, scene_pos: QtCore.QPointF) -> RerouteItem | None:
        """Hotkey helper (R): insert a Pass/Reroute dot on wire under cursor or selected wire."""
        target = self.find_wire_near(scene_pos, radius=38.0)
        if target is not None:
            return self.insert_reroute_on_wire(target, scene_pos)
        sel_wires = [it for it in self.selectedItems() if isinstance(it, WireItem)]
        if sel_wires:
            w = sel_wires[0]
            mid = w.path().pointAtPercent(0.5)
            return self.insert_reroute_on_wire(w, mid)
        sel_vwires = [it for it in self.selectedItems() if isinstance(it, VirtualWireItem)]
        if sel_vwires:
            vw = sel_vwires[0]
            mid = vw.path().pointAtPercent(0.5)
            self.virtual_pass_requested.emit(dict(vw.meta), mid)
            return None
        self.status_message.emit("Hover over or select a wire, then press R (or double-click wire) to add a Pass / Reroute dot")
        return None

    def remove_reroutes(self, reroutes: list[RerouteItem]) -> int:
        """Remove virtual Pass/Reroute dots and reconnect their wire segments cleanly (Maya DG untouched)."""
        removed = 0
        for rr in list(reroutes):
            if rr not in self.reroutes:
                continue
            in_ws = list(rr.in_wires)
            out_ws = list(rr.out_wires)
            if in_ws and out_ws:
                in_w = in_ws[0]
                out_w = out_ws[0]
                src_port = in_w.src_port
                dst_port = out_w.dst_port
                src_raw = in_w.src_raw_attr
                dst_raw = out_w.dst_raw_attr
                prev_rr = in_w.src_reroute
                next_rr = out_w.dst_reroute

                for seg in in_ws + out_ws:
                    seg.detach()
                    if seg in self.wires:
                        self.wires.remove(seg)
                    self.removeItem(seg)

                merged = WireItem(
                    src_port,
                    dst_port,
                    src_raw_attr=src_raw,
                    dst_raw_attr=dst_raw,
                    routing_mode=self.wire_routing_mode,
                    src_reroute=prev_rr,
                    dst_reroute=next_rr,
                )
                self.addItem(merged)
                self.wires.append(merged)
            else:
                for seg in in_ws + out_ws:
                    seg.detach()
                    if seg in self.wires:
                        self.wires.remove(seg)
                    self.removeItem(seg)

            self.reroutes.remove(rr)
            self.removeItem(rr)
            self._deleted_reroute_uids.add(rr.uid)
            self._saved_reroutes.pop(rr.uid, None)
            removed += 1

        if removed:
            self._assign_wire_lanes()
            self.persist_layout_to_maya()
            self.status_message.emit(f"Removed {removed} Pass / Reroute dot(s) (Maya connections preserved)")
        return removed

    def cut_wires_along_line(self, p1: QtCore.QPointF, p2: QtCore.QPointF) -> int:
        cut_path = QtGui.QPainterPath(p1)
        cut_path.lineTo(p2)
        to_cut_v = [vw for vw in self.virtual_wires if vw.path().intersects(cut_path)]
        v_cut_count = 0
        for vw in to_cut_v:
            if vw.meta:
                self.virtual_wire_disconnected.emit(dict(vw.meta))
                v_cut_count += 1
        to_cut = [w for w in self.wires if w.path().intersects(cut_path)]
        if not to_cut:
            return v_cut_count
        affected: set[NodeItem] = set()
        seen_keys: set[tuple[str, str, str, str]] = set()
        cut_count = 0
        with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk("Cut Wires"):
            for w in to_cut:
                ek = w.edge_key()
                if ek in seen_keys:
                    continue
                seen_keys.add(ek)
                affected.add(w.src_port.node_item)
                affected.add(w.dst_port.node_item)
                maya_bridge.disconnect_plug(
                    w.src_port.node_item.node_name,
                    w.src_raw_attr,
                    w.dst_port.node_item.node_name,
                    w.dst_raw_attr,
                )
                self._remove_edge_chain(ek, delete_saved_reroutes=True)
                w.src_port.refresh_inline_state()
                w.dst_port.refresh_inline_state()
                cut_count += 1
        self._sync_node_connected_ports(list(affected))
        self._assign_wire_lanes()
        self.persist_layout_to_maya()
        self.status_message.emit(f"Cut {cut_count} wire(s)")
        self.graph_mutated.emit()
        return cut_count

    def delete_selected(self) -> None:
        sel = self.selectedItems()
        if not sel:
            return

        sel_reroutes = [it for it in sel if isinstance(it, RerouteItem)]
        sel_vpasses = [it for it in sel if isinstance(it, VirtualPassDotItem)]
        sel_vwires = [it for it in sel if isinstance(it, VirtualWireItem)]
        sel_groups = [it for it in sel if isinstance(it, GroupNodeItem)]
        sel_refs = [it for it in sel if isinstance(it, ReferenceNodeItem)]
        sel_wires = [it for it in sel if isinstance(it, WireItem)]
        sel_nodes = [it for it in sel if isinstance(it, NodeItem)]
        sel_bds = [it for it in sel if isinstance(it, BackdropItem)]
        affected: set[NodeItem] = set()

        if sel_refs:
            for ri in list(sel_refs):
                self.ref_remove_requested.emit(ri.target_node)
            if not sel_groups and not sel_vpasses and not sel_vwires and not sel_wires and not sel_nodes and not sel_reroutes and not sel_bds:
                return

        if sel_groups:
            for gi in list(sel_groups):
                self.group_action_requested.emit("delete", gi.group_id)
            if not sel_vpasses and not sel_vwires and not sel_wires and not sel_nodes and not sel_reroutes and not sel_bds:
                return

        if sel_vpasses:
            for vp in sorted(sel_vpasses, key=lambda d: d.wp_index, reverse=True):
                self.virtual_pass_removed.emit(vp.exposed_port, vp.wp_index)
            if not sel_vwires and not sel_wires and not sel_nodes and not sel_reroutes and not sel_bds:
                return

        if sel_vwires:
            for vw in list(sel_vwires):
                if vw.meta:
                    self.virtual_wire_disconnected.emit(dict(vw.meta))
            if not sel_wires and not sel_nodes and not sel_reroutes and not sel_bds:
                return

        # If ONLY reroutes (and maybe backdrops) are selected, remove dots safely without disconnecting Maya!
        if sel_reroutes and not sel_wires and not sel_nodes:
            self.remove_reroutes(sel_reroutes)
            for bd in sel_bds:
                self._deleted_backdrop_uids.add(bd.uid)
                self._saved_backdrops.pop(bd.uid, None)
                if bd in self.backdrops:
                    self.backdrops.remove(bd)
                self.removeItem(bd)
            if sel_bds:
                self.persist_layout_to_maya()
            return

        if sel_reroutes:
            self.remove_reroutes(sel_reroutes)

        if sel_wires:
            seen_keys: set[tuple[str, str, str, str]] = set()
            with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk("Disconnect Wires"):
                for w in sel_wires:
                    ek = w.edge_key()
                    if ek in seen_keys:
                        continue
                    seen_keys.add(ek)
                    affected.add(w.src_port.node_item)
                    affected.add(w.dst_port.node_item)
                    maya_bridge.disconnect_plug(
                        w.src_port.node_item.node_name,
                        w.src_raw_attr,
                        w.dst_port.node_item.node_name,
                        w.dst_raw_attr,
                    )
                    self._remove_edge_chain(ek, delete_saved_reroutes=True)
                    w.src_port.refresh_inline_state()
                    w.dst_port.refresh_inline_state()

        if sel_nodes:
            names = [n.node_name for n in sel_nodes]
            name_set = set(names)
            for n in sel_nodes:
                p = n.pos()
                self._saved_positions[n.node_name] = (p.x(), p.y())
                if n.node_name not in self._undo_restore_candidates:
                    self._undo_restore_candidates.append(n.node_name)
            if len(self._undo_restore_candidates) > 40:
                self._undo_restore_candidates = self._undo_restore_candidates[-40:]
            with maya_bridge.suppress_scene_monitor():
                deleted_count = maya_bridge.delete_nodes(names)
            for n in sel_nodes:
                if not maya_bridge._node_exists(n.node_name):
                    edge_keys = {
                        w.edge_key()
                        for w in list(self.wires)
                        if w.src_port.node_item is n or w.dst_port.node_item is n
                    }
                    for ek in edge_keys:
                        si = self.nodes.get(ek[0])
                        di = self.nodes.get(ek[2])
                        if si is not None:
                            affected.add(si)
                        if di is not None:
                            affected.add(di)
                        self._remove_edge_chain(ek, delete_saved_reroutes=True)
                    self.nodes.pop(n.node_name, None)
                    self.removeItem(n)
            for rr in list(self.reroutes):
                if (rr.src_node in name_set and not maya_bridge._node_exists(rr.src_node)) or (
                    rr.dst_node in name_set and not maya_bridge._node_exists(rr.dst_node)
                ):
                    self.reroutes.remove(rr)
                    self.removeItem(rr)
            self.status_message.emit(f"Deleted {deleted_count} node(s)")

        live_affected = [n for n in affected if n.node_name in self.nodes]
        if live_affected:
            self._sync_node_connected_ports(live_affected)
            self._assign_wire_lanes()

        if sel_nodes or sel_wires:
            upd = getattr(self, "_virtual_wire_updater", None)
            if upd is not None:
                upd()

        for bd in sel_bds:
            self._deleted_backdrop_uids.add(bd.uid)
            self._saved_backdrops.pop(bd.uid, None)
            if bd in self.backdrops:
                self.backdrops.remove(bd)
            self.removeItem(bd)
        if sel_bds or sel_wires:
            self.persist_layout_to_maya()

        self.graph_mutated.emit()

    def remove_selected_from_graph(self) -> int:
        """Remove selected NodeItems (and their visual wires) from the graph without deleting them in Maya."""
        sel_nodes = [it for it in self.selectedItems() if isinstance(it, NodeItem)]
        if not sel_nodes:
            self.status_message.emit("Select node(s) in the graph to remove from view")
            return 0

        sel_set = set(sel_nodes)
        if self._drag_port is not None and self._drag_port.node_item in sel_set:
            self.cancel_wire_drag(notify=False)

        affected: set[NodeItem] = set()
        for n in sel_nodes:
            p = n.pos()
            self._saved_positions[n.node_name] = (p.x(), p.y())
            for port in n.all_ports():
                for w in list(port.wires):
                    affected.add(w.src_port.node_item)
                    affected.add(w.dst_port.node_item)
                    w.detach()
                    if w in self.wires:
                        self.wires.remove(w)
                    self.removeItem(w)
            self.nodes.pop(n.node_name, None)
            if n.node_name in self._current_seeds:
                self._current_seeds = [s for s in self._current_seeds if s != n.node_name]
            if n.node_name in self._undo_restore_candidates:
                self._undo_restore_candidates = [c for c in self._undo_restore_candidates if c != n.node_name]
            self.removeItem(n)

        live_affected = [n for n in affected if n.node_name in self.nodes]
        if live_affected:
            self._sync_node_connected_ports(live_affected)
        self._assign_wire_lanes()
        upd = getattr(self, "_virtual_wire_updater", None)
        if upd is not None:
            upd()
        self._sync_selection_state(emit_now=True)
        self.status_message.emit(f"Removed {len(sel_nodes)} node(s) from graph (kept in Maya scene)")
        return len(sel_nodes)

    def find_wire_under_node(self, node_item: NodeItem) -> WireItem | None:
        """Return a WireItem intersecting node_item's card center when the node has no wires yet."""
        if not node_item.in_port_specs or not node_item.out_port_specs:
            return None
        if any(bool(p.wires) for p in node_item.all_ports()):
            return None
        card_rect = QtCore.QRectF(
            node_item.pos().x(),
            node_item.pos().y(),
            NODE_WIDTH,
            node_item.total_height(),
        )
        for w in self.wires:
            if w.src_port.node_item is node_item or w.dst_port.node_item is node_item:
                continue
            if w.path().intersects(card_rect):
                return w
        return None

    def insert_node_on_wire(self, node_item: NodeItem, wire: WireItem) -> bool:
        """Splice an unconnected node_item inline onto wire (src -> node -> dst)."""
        src_port = wire.src_port
        dst_port = wire.dst_port
        src_raw = wire.src_raw_attr
        dst_raw = wire.dst_raw_attr
        if src_port.node_item is node_item or dst_port.node_item is node_item:
            return False

        in_spec = next(
            (p for p in node_item.in_port_specs if p.data_type == src_port.data_type),
            node_item.in_port_specs[0] if node_item.in_port_specs else None,
        )
        out_spec = next(
            (p for p in node_item.out_port_specs if p.data_type == dst_port.data_type),
            node_item.out_port_specs[0] if node_item.out_port_specs else None,
        )
        if in_spec is None or out_spec is None:
            return False

        in_port = self._ensure_port_exposed(node_item, in_spec.name, "in")
        out_port = self._ensure_port_exposed(node_item, out_spec.name, "out")
        if in_port is None or out_port is None:
            return False

        with maya_bridge.suppress_scene_monitor(), maya_bridge.undo_chunk(f"Insert {node_item.node_name}"):
            maya_bridge.disconnect_plug(
                src_port.node_item.node_name,
                src_raw,
                dst_port.node_item.node_name,
                dst_raw,
            )
            ok1, _ = maya_bridge.connect_plugs(
                src_port.node_item.node_name,
                src_raw,
                node_item.node_name,
                in_port.name,
            )
            ok2, _ = maya_bridge.connect_plugs(
                node_item.node_name,
                out_port.name,
                dst_port.node_item.node_name,
                dst_raw,
            )
            if not (ok1 and ok2):
                # Restore original wire if splice failed
                maya_bridge.connect_plugs(
                    src_port.node_item.node_name,
                    src_raw,
                    dst_port.node_item.node_name,
                    dst_raw,
                )
                return False

            wire.detach()
            if wire in self.wires:
                self.wires.remove(wire)
            self.removeItem(wire)

            w1 = WireItem(
                src_port,
                in_port,
                src_raw_attr=src_raw,
                dst_raw_attr=in_port.name,
                routing_mode=self.wire_routing_mode,
            )
            w2 = WireItem(
                out_port,
                dst_port,
                src_raw_attr=out_port.name,
                dst_raw_attr=dst_raw,
                routing_mode=self.wire_routing_mode,
            )
            self.addItem(w1)
            self.addItem(w2)
            self.wires.extend([w1, w2])
            for p in (src_port, in_port, out_port, dst_port):
                p.refresh_inline_state()
            self._sync_node_connected_ports([src_port.node_item, node_item, dst_port.node_item])
            self._assign_wire_lanes()
            upd = getattr(self, "_virtual_wire_updater", None)
            if upd is not None:
                upd()

        self.status_message.emit(
            f"Inserted {node_item.node_name} between {src_port.node_item.node_name}.{src_raw} and {dst_port.node_item.node_name}.{dst_raw}"
        )
        self.graph_mutated.emit()
        return True

    def open_port_picker(self, node_item: NodeItem, screen_pos: QtCore.QPoint) -> None:
        exposed_in = set(node_item.input_ports.keys())
        exposed_out = set(node_item.output_ports.keys())

        def on_toggle(attr_name: str, direction: str, checked: bool) -> None:
            ex_in, ex_out = self._extra_ports.setdefault(node_item.node_name, (set(), set()))
            if direction == "in":
                ex_in.add(attr_name) if checked else ex_in.discard(attr_name)
            else:
                ex_out.add(attr_name) if checked else ex_out.discard(attr_name)

            # Rebuild node ports while preserving wires
            current_edges = list(
                dict.fromkeys(
                    (
                        w.src_port.node_item.node_name,
                        w.src_raw_attr,
                        w.dst_port.node_item.node_name,
                        w.dst_raw_attr,
                    )
                    for w in self.wires
                )
            )
            # Never hide currently connected ports
            connected_in = {
                maya_bridge._top_attr_name(d, da)
                for _, _, d, da in current_edges
                if d == node_item.node_name
            }
            connected_out = {
                maya_bridge._top_attr_name(s, sa)
                for s, sa, _, _ in current_edges
                if s == node_item.node_name
            }
            if checked:
                in_specs, out_specs = self.catalog.get_smart_ports(
                    node_item.node_type, ex_in | connected_in, ex_out | connected_out
                )
            else:
                # Filter out unchecked port if not connected
                all_in, all_out = self.catalog.get_all_connectable_attrs(node_item.node_type)
                in_map = {p.name: p for p in all_in}
                out_map = {p.name: p for p in all_out}
                in_specs = [
                    p
                    for p in node_item.in_port_specs
                    if p.name != attr_name or p.name in connected_in
                ]
                out_specs = [
                    p
                    for p in node_item.out_port_specs
                    if p.name != attr_name or p.name in connected_out
                ]
                # Ensure newly added extras are still kept
                for k in ex_in:
                    if k in in_map and all(s.name != k for s in in_specs):
                        in_specs.append(in_map[k])
                for k in ex_out:
                    if k in out_map and all(s.name != k for s in out_specs):
                        out_specs.append(out_map[k])

            node_item.in_port_specs = in_specs
            node_item.out_port_specs = out_specs
            if checked:
                node_item.pin_port(attr_name, direction)
                if node_item.display_mode == DISPLAY_COMPACT:
                    node_item.display_mode = DISPLAY_CONNECTED
            else:
                node_item.unpin_port(attr_name, direction)
            node_item.rebuild_ports()
            self._rebuild_wires(current_edges)

        parent_w = self.views()[0] if self.views() else None
        popup = PortPickerPopup(
            self.catalog,
            node_item.node_type,
            exposed_in=exposed_in,
            exposed_out=exposed_out,
            on_toggle_port=on_toggle,
            parent=parent_w,
        )
        popup.move(screen_pos)
        popup.show()

    def request_rename_node(self, node_item: NodeItem) -> None:
        new_name, ok = QtWidgets.QInputDialog.getText(
            None,
            "Rename Node",
            "New node name:",
            QtWidgets.QLineEdit.Normal,
            node_item.node_name,
        )
        if not ok or not new_name.strip() or new_name.strip() == node_item.node_name:
            return
        old_name = node_item.node_name
        actual = maya_bridge.rename_node(old_name, new_name.strip())
        if actual != old_name:
            self.nodes.pop(old_name, None)
            node_item.set_node_name(actual)
            self.nodes[actual] = node_item
            if old_name in self._saved_positions:
                self._saved_positions[actual] = self._saved_positions.pop(old_name)
            for bd in self.backdrops:
                if old_name in bd.members:
                    bd.members = [actual if m == old_name else m for m in bd.members]
                if bd.owner_seed == old_name:
                    bd.owner_seed = actual
            for bd_data in self._saved_backdrops.values():
                members = bd_data.get("members") or []
                if old_name in members:
                    bd_data["members"] = [actual if m == old_name else m for m in members]
                if bd_data.get("owner_seed") == old_name:
                    bd_data["owner_seed"] = actual
            for rr in self.reroutes:
                if rr.src_node == old_name:
                    rr.src_node = actual
                    rr.refresh_tooltip()
                if rr.dst_node == old_name:
                    rr.dst_node = actual
                    rr.refresh_tooltip()
            for rr_data in self._saved_reroutes.values():
                if rr_data.get("src_node") == old_name:
                    rr_data["src_node"] = actual
                if rr_data.get("dst_node") == old_name:
                    rr_data["dst_node"] = actual
            self._current_seeds = [actual if s == old_name else s for s in self._current_seeds]
            self.persist_layout_to_maya()
            self.node_selected.emit(actual)
            self.status_message.emit(f"Renamed {old_name} -> {actual}")
            self.graph_mutated.emit()

    def create_backdrop_from_selection(
        self,
        scene_pos: QtCore.QPointF | None = None,
        nodes: list[NodeItem] | None = None,
    ) -> BackdropItem:
        target_nodes = (
            list(nodes)
            if nodes is not None
            else [it for it in self.selectedItems() if isinstance(it, NodeItem)]
        )
        preset_idx = len(self.backdrops) % len(theme.BACKDROP_PRESETS)
        color_hex = theme.BACKDROP_PRESETS[preset_idx][1]
        owner_seed = (
            self._current_seeds[0]
            if self._current_seeds
            else (target_nodes[0].node_name if target_nodes else "")
        )
        members = [n.node_name for n in target_nodes]
        bd = BackdropItem(
            title=f"Group {len(self.backdrops) + 1}",
            color_hex=color_hex,
            members=members,
            owner_seed=owner_seed,
        )

        if target_nodes:
            bd.fit_to_nodes(target_nodes)
        else:
            if scene_pos is not None:
                bd.setPos(scene_pos.x() - 210.0, scene_pos.y() - 130.0)
            else:
                bd.setPos(-210.0, -130.0)

        self.addItem(bd)
        self.backdrops.append(bd)
        self.sync_backdrop_state(bd)
        self.clearSelection()
        bd.setSelected(True)
        if target_nodes:
            self.status_message.emit(
                f"Created Backdrop around {len(target_nodes)} node(s) — click header swatch to change color"
            )
        else:
            self.status_message.emit("Created Backdrop (double-click title to rename, click swatch for color)")
        return bd

    def delete_backdrop(self, bd: BackdropItem) -> None:
        self._deleted_backdrop_uids.add(bd.uid)
        self._saved_backdrops.pop(bd.uid, None)
        if bd in self.backdrops:
            self.backdrops.remove(bd)
        if bd.scene() is self:
            self.removeItem(bd)
        self.persist_layout_to_maya()
        self.status_message.emit(f"Removed Backdrop '{bd.title}' (nodes preserved)")

    def _layout_dag_subset(
        self,
        node_names: set[str],
        x_spacing: float,
        y_gap: float,
    ) -> dict[str, tuple[float, float]]:
        """Arrange a subset of nodes left-to-right as a clean port-aligned DAG normalized to (0, 0)."""
        if not node_names:
            return {}

        adj: dict[str, list[str]] = defaultdict(list)
        indeg: dict[str, int] = {n: 0 for n in node_names}
        seen_edges: set[tuple[str, str]] = set()
        for w in self.wires:
            s = w.src_port.node_item.node_name
            d = w.dst_port.node_item.node_name
            if s != d and s in node_names and d in node_names and (s, d) not in seen_edges:
                seen_edges.add((s, d))
                adj[s].append(d)
                indeg[d] += 1

        depth: dict[str, int] = {n: 0 for n in node_names}
        q = deque([n for n, deg in indeg.items() if deg == 0])
        topo_order: list[str] = []
        while q:
            u = q.popleft()
            topo_order.append(u)
            for v in adj[u]:
                depth[v] = max(depth[v], depth[u] + 1)
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)

        # Pull roots right-to-left so nodes sit directly adjacent to their consumers
        for u in reversed(topo_order):
            if adj[u]:
                depth[u] = min(depth[v] for v in adj[u]) - 1

        sorted_depths = sorted(set(depth.values()))
        col_remap = {d_val: idx for idx, d_val in enumerate(sorted_depths)}
        col_of = {n: col_remap[depth[n]] for n in node_names}

        columns: dict[int, list[str]] = defaultdict(list)
        for n in node_names:
            columns[col_of[n]].append(n)

        out_wires: dict[str, list[WireItem]] = defaultdict(list)
        for w in self.wires:
            s = w.src_port.node_item.node_name
            d = w.dst_port.node_item.node_name
            if s in node_names and d in node_names and col_of[s] < col_of[d]:
                out_wires[s].append(w)

        col_y: dict[str, float] = {}
        col_x: dict[str, float] = {}
        max_col = max(columns.keys())
        for c in range(max_col, -1, -1):
            names_in_col = columns.get(c, [])
            if not names_in_col:
                continue

            def _sort_key(n: str) -> tuple[float, float, str]:
                ws = [w for w in out_wires.get(n, ()) if w.dst_port.node_item.node_name in col_y]
                if ws:
                    avg_y = sum(
                        col_y[w.dst_port.node_item.node_name] + w.dst_port.y_offset for w in ws
                    ) / len(ws)
                    return (avg_y, self.nodes[n].pos().y(), n.lower())
                return (self.nodes[n].pos().y(), 0.0, n.lower())

            names_in_col.sort(key=_sort_key)
            total_h = (
                sum(self.nodes[n].total_height() for n in names_in_col)
                + y_gap * max(0, len(names_in_col) - 1)
            )
            y = -total_h / 2.0
            x = c * x_spacing
            for n in names_in_col:
                col_x[n] = x
                col_y[n] = y
                y += self.nodes[n].total_height() + y_gap

        min_x = min(col_x.values())
        min_y = min(col_y.values())
        return {n: (col_x[n] - min_x, col_y[n] - min_y) for n in node_names}

    def auto_layout(self, only_nodes: list[str] | None = None) -> None:
        """Backdrop-aware, branch- & component-separated left-to-right layered DAG layout."""
        target_names = set(only_nodes) if only_nodes else set(self.nodes.keys())
        if not target_names:
            return

        if only_nodes is not None:
            rel = self._layout_dag_subset(target_names, x_spacing=NODE_WIDTH + 150.0, y_gap=56.0)
            bottoms = [
                it.pos().y() + it.total_height()
                for n, it in self.nodes.items()
                if n not in target_names
            ]
            bottoms.extend(bd.pos().y() + bd._height for bd in self.backdrops)
            y_floor = (max(bottoms) + 130.0) if bottoms else 0.0
            for n, (lx, ly) in rel.items():
                it = self.nodes.get(n)
                if it is not None:
                    it.setPos(lx, y_floor + ly)
                    self._saved_positions[n] = (lx, y_floor + ly)
            self._assign_wire_lanes()
            self.persist_layout_to_maya()
            self.status_message.emit("Auto-arranged new nodes")
            return

        # 1) Determine disjoint Backdrop ownership (smallest backdrops claim first)
        all_stored_set = {
            m
            for bd in self.backdrops
            for m in bd.members
            if m in self.nodes
        }
        sorted_bds = sorted(self.backdrops, key=lambda b: (b._width * b._height, b.uid))
        claimed: set[str] = set()
        active_bd_blocks: list[tuple[BackdropItem, list[str]]] = []
        nested_bds: list[tuple[BackdropItem, list[str]]] = []
        empty_bds: list[BackdropItem] = []

        for bd in sorted_bds:
            stored = [m for m in bd.members if m in self.nodes]
            live = [n.node_name for n in bd.contained_nodes() if n.node_name in self.nodes]
            if stored:
                candidates = list(stored) + [
                    m for m in live if m not in stored and m not in all_stored_set
                ]
            else:
                candidates = [m for m in live if m not in all_stored_set]

            dedup_candidates: list[str] = []
            seen_c: set[str] = set()
            for m in candidates:
                if m not in seen_c:
                    seen_c.add(m)
                    dedup_candidates.append(m)

            owned = [m for m in dedup_candidates if m not in claimed]
            if owned:
                claimed.update(owned)
                active_bd_blocks.append((bd, owned))
            elif dedup_candidates:
                nested_bds.append((bd, dedup_candidates))
            else:
                empty_bds.append(bd)

        # 2) Build Super-Node Blocks (each active Backdrop becomes one rigid block; ungrouped nodes are 1-node blocks)
        blocks: list[dict[str, Any]] = []
        node_to_block: dict[str, int] = {}

        for bd, owned in active_bd_blocks:
            rel_inner = self._layout_dag_subset(set(owned), x_spacing=NODE_WIDTH + 120.0, y_gap=42.0)
            inner_w = max(lx + NODE_WIDTH for lx, _ in rel_inner.values())
            inner_h = max(ly + self.nodes[n].total_height() for n, (_, ly) in rel_inner.items())
            rel = {n: (28.0 + lx, 46.0 + ly) for n, (lx, ly) in rel_inner.items()}
            w = max(180.0, inner_w + 56.0)
            h = max(120.0, inner_h + 72.0)
            b_idx = len(blocks)
            blocks.append(
                {
                    "id": b_idx,
                    "bd": bd,
                    "members": owned,
                    "rel": rel,
                    "w": w,
                    "h": h,
                    "orig_y": bd.pos().y(),
                    "label": bd.title.lower(),
                    "branch_id": -1,
                }
            )
            for n in owned:
                node_to_block[n] = b_idx

        for n in sorted(self.nodes.keys(), key=lambda s: s.lower()):
            if n in claimed:
                continue
            item = self.nodes[n]
            b_idx = len(blocks)
            blocks.append(
                {
                    "id": b_idx,
                    "bd": None,
                    "members": [n],
                    "rel": {n: (0.0, 0.0)},
                    "w": float(NODE_WIDTH),
                    "h": float(item.total_height()),
                    "orig_y": item.pos().y(),
                    "label": n.lower(),
                    "branch_id": -1,
                }
            )
            node_to_block[n] = b_idx

        # 3) Split Blocks into connected components and lay out each component cleanly with layer/branch separation
        n_blocks = len(blocks)
        b_adj: dict[int, list[int]] = defaultdict(list)
        b_rev: dict[int, list[int]] = defaultdict(list)
        b_undirected: dict[int, set[int]] = defaultdict(set)
        seen_b_edges: set[tuple[int, int]] = set()
        b_wires_between: dict[tuple[int, int], list[WireItem]] = defaultdict(list)

        for w in self.wires:
            sb = node_to_block.get(w.src_port.node_item.node_name)
            db = node_to_block.get(w.dst_port.node_item.node_name)
            if sb is not None and db is not None and sb != db:
                b_wires_between[(sb, db)].append(w)
                if (sb, db) not in seen_b_edges:
                    seen_b_edges.add((sb, db))
                    b_adj[sb].append(db)
                    b_rev[db].append(sb)
                    b_undirected[sb].add(db)
                    b_undirected[db].add(sb)

        comp_visited: set[int] = set()
        components: list[list[int]] = []
        for start_bi in range(n_blocks):
            if start_bi in comp_visited:
                continue
            comp: list[int] = []
            cq = deque([start_bi])
            comp_visited.add(start_bi)
            while cq:
                u = cq.popleft()
                comp.append(u)
                for nb in b_undirected[u]:
                    if nb not in comp_visited:
                        comp_visited.add(nb)
                        cq.append(nb)
            components.append(comp)

        components.sort(
            key=lambda c: (
                min(blocks[i]["orig_y"] for i in c),
                -len(c),
                min(blocks[i]["label"] for i in c),
            )
        )

        def _is_layer_mixer_block(bi: int) -> bool:
            for m in blocks[bi]["members"]:
                item = self.nodes.get(m)
                if item is None:
                    continue
                nt = item.node_type
                if any(k in nt for k in ("Blend", "Mix", "Layer", "Switch")) or nt == "shadingEngine":
                    return True
            return False

        comp_layouts: list[dict[str, Any]] = []
        for comp in components:
            comp_set = set(comp)

            def _is_placement_block(bi: int) -> bool:
                if blocks[bi]["bd"] is not None:
                    return False
                for m in blocks[bi]["members"]:
                    it = self.nodes.get(m)
                    if it is not None and it.node_type in ("place2dTexture", "place3dTexture"):
                        return True
                return False

            def _port_rank_key(sb: int, db: int) -> tuple[float, str]:
                """Return (top-to-bottom port y on destination block db, label) for sorting children."""
                ws = b_wires_between.get((sb, db), [])
                if ws:
                    ys: list[float] = []
                    for w in ws:
                        dname = w.dst_port.node_item.node_name
                        d_ly = blocks[db]["rel"].get(dname, (0.0, 0.0))[1]
                        ys.append(d_ly + w.dst_port.y_offset)
                    return (min(ys), blocks[sb]["label"])
                return (blocks[sb]["orig_y"], blocks[sb]["label"])

            # 1) Identify component sinks (rightmost root nodes, e.g. shadingEngine / material)
            sinks = [i for i in comp if not [v for v in b_adj[i] if v in comp_set]]
            if not sinks:
                sinks = [max(comp, key=lambda i: (len(b_rev[i]), blocks[i]["orig_y"]))]
            sinks.sort(key=lambda i: (0 if _is_layer_mixer_block(i) else 1, blocks[i]["orig_y"], blocks[i]["label"]))

            # 2) Compute max distance from sinks (longest path upstream) for clean left-to-right DAG depth
            dist_from_sink: dict[int, int] = {i: 0 for i in comp}
            # Reverse topo order starting from sinks
            out_deg = {i: sum(1 for v in b_adj[i] if v in comp_set) for i in comp}
            rq = deque([i for i in comp if out_deg[i] == 0])
            while rq:
                v = rq.popleft()
                for u in b_rev[v]:
                    if u in comp_set:
                        dist_from_sink[u] = max(dist_from_sink[u], dist_from_sink[v] + 1)
                        out_deg[u] -= 1
                        if out_deg[u] == 0:
                            rq.append(u)

            # 3) Build a strict parent-child spanning tree (each node owned by 1 primary parent).
            #    For shared nodes (e.g. a base color file feeding both material & ColorCorrection),
            #    attach it to the deepest parent (highest dist_from_sink) so wires always flow left->right
            #    and never double-back; break ties by topmost destination port y_offset.
            primary_parent: dict[int, int] = {}
            primary_children: dict[int, list[int]] = defaultdict(list)
            for u in comp:
                outs = [v for v in b_adj[u] if v in comp_set]
                if not outs:
                    continue
                outs.sort(key=lambda v: (-dist_from_sink[v], _port_rank_key(u, v)[0], blocks[v]["label"]))
                p = outs[0]
                primary_parent[u] = p
                primary_children[p].append(u)

            # Sort every parent's children STRICTLY top-to-bottom by destination port y_offset
            for p, ch_list in primary_children.items():
                ch_list.sort(key=lambda sb: _port_rank_key(sb, p))

            # 4) Recursive Tidy Subtree Layout (disjoint vertical band per subtree, zero crossings/overlap)
            sibling_gap = 42.0
            subtree_h_cache: dict[int, float] = {}
            visiting_h: set[int] = set()

            def _subtree_height(u: int) -> float:
                if u in subtree_h_cache:
                    return subtree_h_cache[u]
                if u in visiting_h:
                    return float(blocks[u]["h"])
                visiting_h.add(u)
                chs = primary_children.get(u, [])
                if not chs:
                    h_val = float(blocks[u]["h"])
                else:
                    total_ch = sum(_subtree_height(c) for c in chs) + sibling_gap * (len(chs) - 1)
                    h_val = max(float(blocks[u]["h"]), total_ch)
                visiting_h.discard(u)
                subtree_h_cache[u] = h_val
                return h_val

            c_block_pos: dict[int, tuple[float, float]] = {}
            placed_y: set[int] = set()

            def _place_subtree(u: int, right_x: float, top_y: float) -> None:
                if u in placed_y:
                    return
                placed_y.add(u)
                u_w = float(blocks[u]["w"])
                u_h = float(blocks[u]["h"])
                u_x = right_x - u_w
                sub_h = _subtree_height(u)
                chs = primary_children.get(u, [])
                if not chs:
                    c_block_pos[u] = (u_x, top_y + (sub_h - u_h) * 0.5)
                    return

                total_ch = sum(_subtree_height(c) for c in chs) + sibling_gap * (len(chs) - 1)
                ch_top = top_y + (sub_h - total_ch) * 0.5
                ch_centers: list[float] = []
                for c in chs:
                    ch_h = _subtree_height(c)
                    h_gap = 86.0 if _is_placement_block(c) else 124.0
                    _place_subtree(c, u_x - h_gap, ch_top)
                    if c in c_block_pos:
                        ch_centers.append(c_block_pos[c][1] + blocks[c]["h"] * 0.5)
                    ch_top += ch_h + sibling_gap

                if ch_centers:
                    target_cy = (ch_centers[0] + ch_centers[-1]) * 0.5
                    u_y = target_cy - u_h * 0.5
                    # Clamp slightly within subtree band so parent stays cleanly anchored to its branch
                    u_y = max(top_y, min(top_y + sub_h - u_h, u_y))
                else:
                    u_y = top_y + (sub_h - u_h) * 0.5
                c_block_pos[u] = (u_x, u_y)

            sink_top = 0.0
            sink_gap = 90.0
            for s in sinks:
                _place_subtree(s, 0.0, sink_top)
                sink_top += _subtree_height(s) + sink_gap

            # Place any unreached cycle member safely below
            for i in comp:
                if i not in c_block_pos:
                    c_block_pos[i] = (-float(blocks[i]["w"]), sink_top)
                    sink_top += float(blocks[i]["h"]) + sibling_gap

            # 5) Enforce left-to-right DAG clearance for secondary/shared edges (push src left if needed)
            for _ in range(len(comp) + 1):
                changed = False
                for u in comp:
                    if u not in c_block_pos:
                        continue
                    ux, uy = c_block_pos[u]
                    uw = float(blocks[u]["w"])
                    for v in b_adj[u]:
                        if v not in comp_set or v not in c_block_pos:
                            continue
                        vx = c_block_pos[v][0]
                        h_gap = 86.0 if _is_placement_block(u) else 124.0
                        needed_x = vx - h_gap - uw
                        if ux > needed_x + 1.0:
                            c_block_pos[u] = (needed_x, uy)
                            ux = needed_x
                            changed = True
                if not changed:
                    break

            c_min_x = min(x for x, _ in c_block_pos.values())
            c_min_y = min(y for _, y in c_block_pos.values())
            c_max_x = max(x + blocks[bi]["w"] for bi, (x, _) in c_block_pos.items())
            c_max_y = max(y + blocks[bi]["h"] for bi, (_, y) in c_block_pos.items())
            norm_pos = {bi: (x - c_min_x, y - c_min_y) for bi, (x, y) in c_block_pos.items()}
            comp_layouts.append(
                {
                    "pos": norm_pos,
                    "w": c_max_x - c_min_x,
                    "h": c_max_y - c_min_y,
                }
            )

        # Stack independent connected components vertically with generous separation, right-aligned
        component_y_gap = 150.0
        max_comp_w = max((cl["w"] for cl in comp_layouts), default=0.0)
        total_stack_h = (
            sum(cl["h"] for cl in comp_layouts) + component_y_gap * max(0, len(comp_layouts) - 1)
        )
        block_pos: dict[int, tuple[float, float]] = {}
        cur_y = -total_stack_h / 2.0
        for cl in comp_layouts:
            x_shift = max_comp_w - cl["w"]
            for bi, (lx, ly) in cl["pos"].items():
                block_pos[bi] = (x_shift + lx, cur_y + ly)
            cur_y += cl["h"] + component_y_gap

        # 4) Apply final node positions & tightly re-fit Backdrops
        for bi, b in enumerate(blocks):
            bx, by = block_pos[bi]
            for n, (lx, ly) in b["rel"].items():
                it = self.nodes.get(n)
                if it is not None:
                    px, py = bx + lx, by + ly
                    it.setPos(px, py)
                    self._saved_positions[n] = (px, py)
            bd = b["bd"]
            if bd is not None:
                bd.fit_to_nodes([self.nodes[m] for m in b["members"]], notify=False)

        for bd, orig_members in nested_bds:
            bd.fit_to_nodes(
                [self.nodes[m] for m in orig_members],
                padding=(44.0, 66.0, 44.0, 38.0),
                notify=False,
            )

        if empty_bds:
            all_bottoms = [it.pos().y() + it.total_height() for it in self.nodes.values()]
            all_bottoms.extend(
                b["bd"].pos().y() + b["bd"]._height for b in blocks if b["bd"] is not None
            )
            all_bottoms.extend(bd.pos().y() + bd._height for bd, _ in nested_bds)
            ey = (max(all_bottoms) + 54.0) if all_bottoms else 0.0
            ex = 0.0
            for bd in empty_bds:
                bd.setPos(ex, ey)
                ex += bd._width + 36.0

        self._realign_reroutes_after_layout()
        post_cb = getattr(self, "_post_layout_callback", None)
        if post_cb is not None:
            post_cb()
        self._assign_wire_lanes()
        self.ensure_scene_rect_for_items()
        self.persist_layout_to_maya()
        self.status_message.emit("Auto-arranged graph")


class _GraphSearchBar(QtWidgets.QFrame):
    """Floating top-right overlay bar for searching and jumping to nodes/backdrops in GraphView."""

    query_changed = QtCore.Signal(str)
    next_requested = QtCore.Signal()
    prev_requested = QtCore.Signal()
    close_requested = QtCore.Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(320, 34)
        self.setStyleSheet(
            "QFrame { background-color: #3A3A3A; border: 1px solid #66A8DC; border-radius: 5px; }"
            "QLineEdit { background-color: #2E2E2E; color: #F2F2F2; border: 1px solid #525252; "
            "border-radius: 3px; padding: 2px 6px; font-size: 11.5px; }"
            "QLineEdit:focus { border-color: #66A8DC; }"
            "QToolButton { background-color: #4A4A4A; color: #EAEAEA; border: 1px solid #5E5E5E; "
            "border-radius: 3px; padding: 0px; font-size: 10px; font-weight: 700; }"
            "QToolButton:hover { background-color: #5C5C5C; }"
            "QLabel { background: transparent; border: none; color: #CCCCCC; font-size: 10.5px; }"
        )

        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(6, 4, 6, 4)
        row.setSpacing(4)

        self.search_edit = QtWidgets.QLineEdit()
        self.search_edit.setPlaceholderText("Find node in graph...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedHeight(24)
        self.search_edit.textChanged.connect(self.query_changed.emit)
        self.search_edit.installEventFilter(self)
        row.addWidget(self.search_edit, 1)

        self._count_lbl = QtWidgets.QLabel("0/0")
        self._count_lbl.setMinimumWidth(36)
        self._count_lbl.setAlignment(QtCore.Qt.AlignCenter)
        row.addWidget(self._count_lbl)

        btn_prev = QtWidgets.QToolButton()
        btn_prev.setText("▲")
        btn_prev.setFixedSize(22, 22)
        btn_prev.setToolTip("Previous Match (Shift+Enter)")
        btn_prev.clicked.connect(self.prev_requested.emit)
        row.addWidget(btn_prev)

        btn_next = QtWidgets.QToolButton()
        btn_next.setText("▼")
        btn_next.setFixedSize(22, 22)
        btn_next.setToolTip("Next Match (Enter)")
        btn_next.clicked.connect(self.next_requested.emit)
        row.addWidget(btn_next)

        btn_close = QtWidgets.QToolButton()
        btn_close.setText("×")
        btn_close.setFixedSize(22, 22)
        btn_close.setToolTip("Close (Esc)")
        btn_close.clicked.connect(self.close_requested.emit)
        row.addWidget(btn_close)

    def set_match_status(self, current: int, total: int, has_query: bool) -> None:
        if total > 0:
            self._count_lbl.setText(f"{current + 1}/{total}")
            self._count_lbl.setStyleSheet("background: transparent; border: none; color: #CCCCCC; font-size: 10.5px;")
        elif has_query:
            self._count_lbl.setText("0/0")
            self._count_lbl.setStyleSheet("background: transparent; border: none; color: #E86872; font-size: 10.5px; font-weight: 700;")
        else:
            self._count_lbl.setText("0/0")
            self._count_lbl.setStyleSheet("background: transparent; border: none; color: #9A9A9A; font-size: 10.5px;")

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if obj is self.search_edit and event.type() == QtCore.QEvent.KeyPress:
            key = event.key()  # type: ignore[attr-defined]
            mods = event.modifiers()  # type: ignore[attr-defined]
            if key in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
                if mods & QtCore.Qt.ShiftModifier:
                    self.prev_requested.emit()
                else:
                    self.next_requested.emit()
                return True
            if key == QtCore.Qt.Key_Escape:
                self.close_requested.emit()
                return True
        return super().eventFilter(obj, event)


class GraphView(QtWidgets.QGraphicsView):
    """Smooth 60fps shader graph viewport with Tab Search, panning, zooming, and wire cutting."""

    def __init__(self, scene: GraphScene, parent=None) -> None:
        super().__init__(scene, parent)
        self._scene = scene
        self._zoom = 1.0
        self._panning = False
        self._pan_button: Any = None
        self._zooming = False
        self._cutting = False
        self._last_mouse_pos = QtCore.QPoint()
        self._cut_start = QtCore.QPointF()
        self._cut_line: CutLineItem | None = None
        self._active_search_popup: TabSearchPopup | None = None
        self._rubber_banding = False
        self._lmb_item_deferred = False
        self._suppress_next_release = False
        self._suppress_context_menu = False
        self._mmb_drag_node: NodeItem | None = None
        self._mmb_press_pos = QtCore.QPoint()
        self._lmb_drag_node: NodeItem | None = None
        self._lmb_drag_start_pos = QtCore.QPointF()
        self._find_matches: list[Any] = []
        self._find_index: int = -1
        self._mat_groups_getter: Any = None
        self._mat_group_creator: Any = None
        self._mat_group_mover: Any = None
        self._rmb_menu: MayaMarkingMenu | None = None

        if QtGui.QPixmapCache.cacheLimit() < 131072:
            QtGui.QPixmapCache.setCacheLimit(131072)  # 128 MB for cached node cards

        # Pre-built 240x240 tiled dot-grid brush (10x fewer tile wraps on 2K viewports)
        tile = QtGui.QPixmap(240, 240)
        tile.fill(QtGui.QColor(theme.CANVAS_BG))
        tp = QtGui.QPainter(tile)
        tp.setPen(QtGui.QPen(QtGui.QColor(theme.CANVAS_GRID_DOT), 1.5))
        for gx in range(12, 240, 24):
            for gy in range(12, 240, 24):
                tp.drawPoint(gx, gy)
        tp.end()
        self._grid_brush = QtGui.QBrush(tile)
        self._solid_bg_brush = QtGui.QBrush(QtGui.QColor(theme.CANVAS_BG))

        self.setRenderHints(
            QtGui.QPainter.Antialiasing
            | QtGui.QPainter.TextAntialiasing
            | QtGui.QPainter.SmoothPixmapTransform
        )
        self.setOptimizationFlags(
            QtWidgets.QGraphicsView.DontSavePainterState
            | QtWidgets.QGraphicsView.DontAdjustForAntialiasing
        )
        self.setViewportUpdateMode(QtWidgets.QGraphicsView.SmartViewportUpdate)
        self.setTransformationAnchor(QtWidgets.QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QtWidgets.QGraphicsView.AnchorViewCenter)
        self.setDragMode(QtWidgets.QGraphicsView.RubberBandDrag)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.rubberBandChanged.connect(self._on_rubber_band_changed)

        self._find_bar = _GraphSearchBar(self.viewport())
        self._find_bar.hide()
        self._find_bar.query_changed.connect(self._update_find_matches)
        self._find_bar.next_requested.connect(self.find_next)
        self._find_bar.prev_requested.connect(self.find_prev)
        self._find_bar.close_requested.connect(self.close_find_bar)

        self._zoom_settle_timer = QtCore.QTimer(self)
        self._zoom_settle_timer.setSingleShot(True)
        self._zoom_settle_timer.setInterval(110)
        self._zoom_settle_timer.timeout.connect(self._on_zoom_settled)

    def set_material_group_callbacks(self, get_groups=None, create_group=None, move_to_group=None) -> None:
        self._mat_groups_getter = get_groups
        self._mat_group_creator = create_group
        self._mat_group_mover = move_to_group

    def _on_zoom_settled(self) -> None:
        if not shiboken.isValid(self):
            return
        if not self._zooming:
            self._scene._interactive_zooming = False
            self.viewport().update()

    def set_drop_hover(self, active: bool) -> None:
        if active:
            self.setStyleSheet("QGraphicsView { border: 2px solid #66C2FF; }")
        else:
            self.setStyleSheet("")

    def handle_mmb_canvas_drop(
        self,
        src_node: str,
        global_pos: QtCore.QPoint,
        modifiers: Any = None,
    ) -> None:
        view_pos = self.viewport().mapFromGlobal(global_pos)
        scene_pos = self.mapToScene(view_pos)
        include_net = bool(modifiers & QtCore.Qt.ShiftModifier) if modifiers is not None else False
        item = self._scene.add_existing_node_at(src_node, scene_pos, include_network=include_net)
        if item is not None and include_net:
            self.frame_all()

    def _position_find_bar(self) -> None:
        vw = self.viewport().width()
        x = max(10, vw - self._find_bar.width() - 10)
        self._find_bar.move(x, 10)

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._find_bar.isVisible():
            self._position_find_bar()

    def open_find_bar(self) -> None:
        self._position_find_bar()
        self._find_bar.show()
        self._find_bar.raise_()
        self._find_bar.search_edit.setFocus()
        self._find_bar.search_edit.selectAll()
        if self._find_bar.search_edit.text().strip():
            self._update_find_matches(self._find_bar.search_edit.text())

    def close_find_bar(self) -> None:
        self._find_bar.hide()
        self.setFocus()

    def _update_find_matches(self, query: str) -> None:
        q = query.strip().lower()
        self._find_matches = []
        self._find_index = -1
        if not q:
            self._find_bar.set_match_status(0, 0, False)
            return

        ranked: list[tuple[int, str, Any]] = []
        for item in self._scene.nodes.values():
            name_l = item.node_name.lower()
            type_l = item.node_type.lower()
            entry = self._scene.catalog.get_entry(item.node_type)
            lbl_l = entry.label.lower() if entry else ""
            if name_l == q:
                ranked.append((0, name_l, item))
            elif name_l.startswith(q):
                ranked.append((1, name_l, item))
            elif q in name_l:
                ranked.append((2, name_l, item))
            elif q in type_l or q in lbl_l:
                ranked.append((3, name_l, item))

        for bd in self._scene.backdrops:
            title_l = bd.title.lower()
            if q in title_l:
                ranked.append((4, title_l, bd))

        ranked.sort(key=lambda t: (t[0], t[1]))
        self._find_matches = [it for _, _, it in ranked]
        if self._find_matches:
            self._focus_find_match(0)
        else:
            self._find_bar.set_match_status(0, 0, True)

    def _focus_find_match(self, index: int) -> None:
        # Prune items that may have been removed from the scene since the last query
        self._find_matches = [it for it in self._find_matches if it.scene() is self._scene]
        if not self._find_matches:
            self._find_index = -1
            self._find_bar.set_match_status(0, 0, bool(self._find_bar.search_edit.text().strip()))
            return
        self._find_index = index % len(self._find_matches)
        target = self._find_matches[self._find_index]
        self._scene.clearSelection()
        target.setSelected(True)
        if self._zoom < 0.65:
            self.resetTransform()
            self.scale(0.85, 0.85)
            self._zoom = 0.85
        self.centerOn(target)
        self._find_bar.set_match_status(self._find_index, len(self._find_matches), True)

    def find_next(self) -> None:
        if not self._find_matches:
            self._update_find_matches(self._find_bar.search_edit.text())
            return
        self._focus_find_match(self._find_index + 1)

    def find_prev(self) -> None:
        if not self._find_matches:
            self._update_find_matches(self._find_bar.search_edit.text())
            return
        self._focus_find_match(self._find_index - 1)

    def _on_rubber_band_changed(self, rect: QtCore.QRect, _from: QtCore.QPointF, _to: QtCore.QPointF) -> None:
        if not shiboken.isValid(self):
            return
        active = not rect.isNull()
        self._rubber_banding = active
        self.setViewportUpdateMode(
            QtWidgets.QGraphicsView.FullViewportUpdate if active else QtWidgets.QGraphicsView.SmartViewportUpdate
        )
        self._scene.set_selection_deferred(active)

    def drawBackground(self, painter: QtGui.QPainter, rect: QtCore.QRectF) -> None:
        painter.fillRect(rect, self._grid_brush if self._zoom > 0.45 else self._solid_bg_brush)

    def drawForeground(self, painter: QtGui.QPainter, rect: QtCore.QRectF) -> None:
        gh = self._scene._snap_guide_h
        gv = self._scene._snap_guide_v
        if gh is None and gv is None:
            return
        pen = QtGui.QPen(QtGui.QColor(theme.ACCENT_BLUE), 1.0, QtCore.Qt.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        if gh is not None:
            painter.drawLine(QtCore.QPointF(rect.left(), gh), QtCore.QPointF(rect.right(), gh))
        if gv is not None:
            painter.drawLine(QtCore.QPointF(gv, rect.top()), QtCore.QPointF(gv, rect.bottom()))

    def event(self, ev: QtCore.QEvent) -> bool:
        # Intercept Tab before Qt focus navigation consumes it!
        if ev.type() == QtCore.QEvent.KeyPress and ev.key() == QtCore.Qt.Key_Tab:
            cursor_global = QtGui.QCursor.pos()
            view_pos = self.viewport().mapFromGlobal(cursor_global)
            if not self.viewport().rect().contains(view_pos):
                view_pos = self.viewport().rect().center()
                cursor_global = self.viewport().mapToGlobal(view_pos)
            scene_pos = self.mapToScene(view_pos)
            connect_from = None
            if self._scene.is_wiring():
                connect_from = self._scene._drag_port
                self._scene.cancel_wire_drag(notify=False)
            self.open_tab_search(cursor_global, scene_pos, connect_from_port=connect_from)
            return True
        return super().event(ev)

    def close_search_popup(self) -> None:
        if self._active_search_popup is not None:
            try:
                self._active_search_popup.close()
            except Exception:
                pass
            self._active_search_popup = None

    def open_tab_search(
        self,
        global_pos: QtCore.QPoint,
        scene_pos: QtCore.QPointF,
        connect_from_port: PortItem | None = None,
    ) -> TabSearchPopup:
        self.close_search_popup()
        hint = ""
        if connect_from_port is not None:
            arrow = "->" if connect_from_port.direction == "out" else "<-"
            hint = f"Connect {connect_from_port.node_item.node_name}.{connect_from_port.name} {arrow}"

        popup = TabSearchPopup(
            self._scene.catalog,
            self._scene.history,
            context_hint=hint,
            parent=self,
        )
        popup.node_chosen.connect(
            lambda node_type: self._scene.add_node_at(node_type, scene_pos, auto_connect_from=connect_from_port)
        )
        popup.destroyed.connect(lambda *_: setattr(self, "_active_search_popup", None))
        self._active_search_popup = popup
        popup.move(global_pos)
        popup.show()
        popup.search_edit.setFocus()
        return popup

    def _frame_items(self, items: list[Any]) -> None:
        if not items:
            self.resetTransform()
            self._zoom = 1.0
            self.centerOn(0, 0)
            return

        self._scene.ensure_scene_rect_for_items()
        rect = items[0].sceneBoundingRect()
        for it in items[1:]:
            rect = rect.united(it.sceneBoundingRect())
        rect.adjust(-90, -70, 90, 70)
        self.setTransformationAnchor(QtWidgets.QGraphicsView.AnchorViewCenter)
        self.fitInView(rect, QtCore.Qt.KeepAspectRatio)
        t = self.transform()
        raw_zoom = t.m11()
        clamped_zoom = max(MIN_ZOOM, min(1.0, raw_zoom))
        if abs(clamped_zoom - raw_zoom) > 1e-5 and raw_zoom > 0:
            factor = clamped_zoom / raw_zoom
            self.scale(factor, factor)
        self._zoom = clamped_zoom
        self.centerOn(rect.center())
        self.setTransformationAnchor(QtWidgets.QGraphicsView.AnchorUnderMouse)

    def frame_all(self) -> None:
        items = list(self._scene.nodes.values()) + list(self._scene.backdrops)
        self._frame_items(items)

    def frame_all_or_selected(self) -> None:
        sel = [it for it in self._scene.selectedItems() if isinstance(it, (NodeItem, BackdropItem))]
        items = sel if sel else (list(self._scene.nodes.values()) + list(self._scene.backdrops))
        self._frame_items(items)

    def reset_zoom(self) -> None:
        sel = [it for it in self._scene.selectedItems() if isinstance(it, (NodeItem, BackdropItem))]
        items = sel if sel else list(self._scene.nodes.values())
        self.resetTransform()
        self._zoom = 1.0
        if items:
            rect = items[0].sceneBoundingRect()
            for it in items[1:]:
                rect = rect.united(it.sceneBoundingRect())
            self.centerOn(rect.center())
        else:
            self.centerOn(0, 0)

    def get_view_state(self) -> tuple[float, float, float]:
        """Return (zoom, center_x, center_y) in scene coordinates."""
        center = self.mapToScene(self.viewport().rect().center())
        return float(self._zoom), float(center.x()), float(center.y())

    def restore_view_state(self, zoom: float, cx: float, cy: float) -> None:
        """Restore exact zoom scale and centered scene position."""
        z = max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))
        self._zoom = z
        self.setTransform(QtGui.QTransform.fromScale(z, z))
        self.centerOn(float(cx), float(cy))

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        if key == QtCore.Qt.Key_Escape and self._rmb_menu is not None:
            self._close_rmb_menu()
            event.accept()
            return
        if key == QtCore.Qt.Key_Escape and NodeMmbDragSession.is_active():
            NodeMmbDragSession.cancel()
            self._mmb_drag_node = None
            event.accept()
            return
        if key == QtCore.Qt.Key_Escape and self._find_bar.isVisible():
            self.close_find_bar()
            event.accept()
            return
        if key == QtCore.Qt.Key_Escape and self._scene.is_wiring():
            self._scene.cancel_wire_drag(notify=True)
            event.accept()
            return
        if key == QtCore.Qt.Key_Z and (mods & QtCore.Qt.ControlModifier):
            if mods & QtCore.Qt.ShiftModifier:
                self._scene.redo_requested.emit()
            else:
                self._scene.undo_requested.emit()
            event.accept()
            return
        if key == QtCore.Qt.Key_Y and (mods & QtCore.Qt.ControlModifier):
            self._scene.redo_requested.emit()
            event.accept()
            return
        if key == QtCore.Qt.Key_F and (mods & QtCore.Qt.ControlModifier):
            self.open_find_bar()
            event.accept()
            return
        if key == QtCore.Qt.Key_D and (mods & QtCore.Qt.ControlModifier):
            self._scene.duplicate_selected()
            event.accept()
            return
        if key == QtCore.Qt.Key_C and (mods & QtCore.Qt.ControlModifier):
            self._scene.copy_selected()
            event.accept()
            return
        if key == QtCore.Qt.Key_V and (mods & QtCore.Qt.ControlModifier):
            cursor_global = QtGui.QCursor.pos()
            view_pos = self.viewport().mapFromGlobal(cursor_global)
            target_pos = self.mapToScene(view_pos) if self.viewport().rect().contains(view_pos) else None
            self._scene.paste_clipboard(target_pos)
            event.accept()
            return
        if key == QtCore.Qt.Key_S and not (mods & QtCore.Qt.ControlModifier):
            sel_nodes = [it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]
            self._scene.solo_requested.emit(sel_nodes[0].node_name if sel_nodes else "")
            event.accept()
            return
        if key == QtCore.Qt.Key_R and not (mods & (QtCore.Qt.ControlModifier | QtCore.Qt.AltModifier)):
            cursor_global = QtGui.QCursor.pos()
            view_pos = self.viewport().mapFromGlobal(cursor_global)
            scene_pos = self.mapToScene(view_pos)
            self._scene.insert_reroute_at_cursor(scene_pos)
            event.accept()
            return
        if key == QtCore.Qt.Key_G and (mods & QtCore.Qt.ControlModifier):
            if mods & QtCore.Qt.ShiftModifier:
                sel_grps = [it for it in self._scene.selectedItems() if isinstance(it, GroupNodeItem)]
                if sel_grps:
                    self._scene.group_ungroup_requested.emit(sel_grps[0].group_id)
            else:
                sel_nodes = [it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]
                self._scene.group_create_requested.emit(sel_nodes)
            event.accept()
            return
        if key == QtCore.Qt.Key_U and not (mods & (QtCore.Qt.ControlModifier | QtCore.Qt.AltModifier)):
            self._scene.group_back_requested.emit()
            event.accept()
            return
        if key == QtCore.Qt.Key_G and not (mods & (QtCore.Qt.ControlModifier | QtCore.Qt.AltModifier)):
            self._scene.toggle_grid_snap()
            event.accept()
            return
        if not (mods & (QtCore.Qt.ControlModifier | QtCore.Qt.AltModifier)):
            if key == QtCore.Qt.Key_1:
                self._scene.set_nodes_display_mode(DISPLAY_COMPACT)
                event.accept()
                return
            if key == QtCore.Qt.Key_2:
                self._scene.set_nodes_display_mode(DISPLAY_CONNECTED)
                event.accept()
                return
            if key == QtCore.Qt.Key_3:
                self._scene.set_nodes_display_mode(DISPLAY_FULL)
                event.accept()
                return
        if key == QtCore.Qt.Key_A:
            self.frame_all()
            event.accept()
            return
        if key == QtCore.Qt.Key_F:
            self.frame_all_or_selected()
            event.accept()
            return
        if key == QtCore.Qt.Key_L:
            self._scene.auto_layout()
            self.frame_all_or_selected()
            event.accept()
            return
        if key in (QtCore.Qt.Key_Delete, QtCore.Qt.Key_Backspace):
            self._scene.delete_selected()
            event.accept()
            return
        if key == QtCore.Qt.Key_B and (mods & QtCore.Qt.ShiftModifier):
            self._scene.create_backdrop_from_selection()
            event.accept()
            return
        super().keyPressEvent(event)

    @staticmethod
    def _extract_image_urls(mime: QtCore.QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        paths: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                p = url.toLocalFile()
                if os.path.splitext(p)[1].lower() in maya_bridge.IMAGE_EXTENSIONS and os.path.isfile(p):
                    paths.append(p)
        return paths

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if self._extract_image_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
        if self._extract_image_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        paths = self._extract_image_urls(event.mimeData())
        if paths:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            scene_pos = QtCore.QPointF(self.mapToScene(pos))
            event.acceptProposedAction()
            QtCore.QTimer.singleShot(
                0,
                lambda ps=list(paths), sp=scene_pos, s=self._scene, v=self: (
                    s.import_dropped_images(ps, sp) if shiboken.isValid(v) else None
                ),
            )
            return
        super().dropEvent(event)

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.15 if delta > 0 else 1.0 / 1.15
        if self._zoom <= 0.0:
            self._zoom = MIN_ZOOM
        target_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self._zoom * factor))
        scale_factor = target_zoom / self._zoom
        if abs(scale_factor - 1.0) < 1e-5:
            return
        self._scene._interactive_zooming = True
        self._zoom_settle_timer.start()
        self._zoom = target_zoom
        self.scale(scale_factor, scale_factor)
        if self._scene.is_wiring():
            self._scene.update_wire_drag(self.mapToScene(event_pos(event)))

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        self.close_search_popup()
        if self._rmb_menu is not None and event.button() == QtCore.Qt.LeftButton:
            self._close_rmb_menu()
            event.accept()
            return
        pos = event_pos(event)
        mods = event.modifiers()

        # MMB on a NodeItem (without Alt, and when not wiring) initiates Maya-style MMB Drag-and-Drop onto Inspector;
        # MMB on empty canvas/backdrop/wire, MMB while wiring, or Alt+LMB/Alt+MMB pans the graph.
        if event.button() == QtCore.Qt.MiddleButton and not (mods & QtCore.Qt.AltModifier):
            item = self.itemAt(pos)
            if isinstance(item, NodeItem) and not self._scene.is_wiring():
                self._mmb_drag_node = item
                self._mmb_press_pos = pos
                event.accept()
                return
            self._scene.clear_mouse_grabber()
            self._panning = True
            self._pan_button = QtCore.Qt.MiddleButton
            self._last_mouse_pos = pos
            self.setCursor(QtCore.Qt.ClosedHandCursor)
            event.accept()
            return

        if (event.button() == QtCore.Qt.MiddleButton or event.button() == QtCore.Qt.LeftButton) and (
            mods & QtCore.Qt.AltModifier
        ):
            self._scene.clear_mouse_grabber()
            self._panning = True
            self._pan_button = event.button()
            self._last_mouse_pos = pos
            self.setCursor(QtCore.Qt.ClosedHandCursor)
            event.accept()
            return

        # Zoom: Alt + Right
        if event.button() == QtCore.Qt.RightButton and (mods & QtCore.Qt.AltModifier):
            self._zooming = True
            self._suppress_context_menu = True
            self._scene._interactive_zooming = True
            self._zoom_settle_timer.stop()
            self._last_mouse_pos = pos
            self.setCursor(QtCore.Qt.SizeVerCursor)
            event.accept()
            return

        # Knife cut: Ctrl + Right
        if event.button() == QtCore.Qt.RightButton and (mods & QtCore.Qt.ControlModifier):
            self._cutting = True
            self._suppress_context_menu = True
            self._cut_start = self.mapToScene(pos)
            self._cut_line = CutLineItem(self._cut_start)
            self._scene.addItem(self._cut_line)
            event.accept()
            return

        # Sticky wire mode: click target to connect or click empty space / RMB to cancel
        if self._scene.is_wiring() and self._scene._wire_sticky:
            if event.button() == QtCore.Qt.RightButton and not (mods & (QtCore.Qt.AltModifier | QtCore.Qt.ControlModifier)):
                self._scene.cancel_wire_drag(notify=True)
                self._suppress_context_menu = True
                event.accept()
                return
            if event.button() == QtCore.Qt.LeftButton and not (mods & QtCore.Qt.AltModifier):
                self._scene.handle_sticky_wire_click(self.mapToScene(pos), self)
                self._suppress_next_release = True
                event.accept()
                return

        # Preserve marquee selection when right-clicking canvas or selected items,
        # and open Maya Hypershade-style radial Marking Menu.
        if event.button() == QtCore.Qt.RightButton and not (mods & (QtCore.Qt.AltModifier | QtCore.Qt.ControlModifier)):
            item = self.itemAt(pos)
            has_selected_nodes = any(isinstance(it, NodeItem) for it in self._scene.selectedItems())
            if not (item is None or item.isSelected() or (isinstance(item, BackdropItem) and has_selected_nodes)):
                if isinstance(item, (NodeItem, BackdropItem, RerouteItem, WireItem, ReferenceNodeItem)):
                    self._scene.clearSelection()
                    item.setSelected(True)
            self._close_rmb_menu()
            global_pos = (
                event.globalPosition().toPoint()
                if hasattr(event, "globalPosition")
                else event.globalPos()
            )
            radial, list_items = self._build_marking_menu_spec(pos, global_pos)
            mm = MayaMarkingMenu(radial, list_items, global_pos, parent=self)
            mm.closed.connect(lambda m=mm: self._on_rmb_menu_hidden(m))
            self._rmb_menu = mm
            self._suppress_context_menu = True
            mm.show_menu()
            event.accept()
            return

        # Start wire drag directly from view before super() so NodeItem never grabs the mouse,
        # and defer heavy Inspector rebuilds during box marquee drag or node/backdrop drag.
        if event.button() == QtCore.Qt.LeftButton and not (mods & QtCore.Qt.AltModifier):
            hit = self.itemAt(pos)
            if isinstance(hit, NodeItem):
                scene_pos = self.mapToScene(pos)
                wire_port = hit.port_for_wire_drag(hit.mapFromScene(scene_pos))
                if wire_port is not None:
                    self._scene.start_wire_drag(wire_port, scene_pos)
                    event.accept()
                    return
            if hit is None:
                # Immediately claim keyboard focus & clear Maya selection so typing hotkeys
                # never leaks into Outliner inline rename or external Maya commands.
                fw = QtWidgets.QApplication.focusWidget()
                if fw is not None and fw is not self and isinstance(fw, QtWidgets.QLineEdit):
                    fw.clearFocus()
                self.setFocus(QtCore.Qt.MouseFocusReason)
                maya_bridge.clear_maya_selection()
                self._rubber_banding = True
                self._scene.set_selection_deferred(True)
            elif isinstance(hit, (NodeItem, BackdropItem)):
                self._lmb_item_deferred = True
                self._scene.set_inspector_deferred(True)
                if isinstance(hit, NodeItem):
                    self._lmb_drag_node = hit
                    self._lmb_drag_start_pos = QtCore.QPointF(hit.pos())

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event_pos(event)
        if self._rmb_menu is not None and self._rmb_menu.isVisible():
            gp = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._rmb_menu.update_cursor(gp)
            event.accept()
            return
        if NodeMmbDragSession.is_active():
            if not (event.buttons() & QtCore.Qt.MiddleButton):
                NodeMmbDragSession.finish(QtGui.QCursor.pos())
                self._mmb_drag_node = None
            else:
                NodeMmbDragSession.update(QtGui.QCursor.pos())
            event.accept()
            return

        if self._mmb_drag_node is not None:
            if not (event.buttons() & QtCore.Qt.MiddleButton):
                self._mmb_drag_node = None
                event.accept()
                return
            if (pos - self._mmb_press_pos).manhattanLength() >= QtWidgets.QApplication.startDragDistance():
                node_item = self._mmb_drag_node
                self._mmb_drag_node = None
                NodeMmbDragSession.begin(
                    node_item.node_name,
                    node_item.node_type,
                    theme.get_category_color(node_item.category),
                    QtGui.QCursor.pos(),
                    host_widget=self,
                )
            event.accept()
            return

        if self._panning:
            if self._pan_button is not None and not (event.buttons() & self._pan_button):
                self._panning = False
                self._pan_button = None
                self.setCursor(QtCore.Qt.ArrowCursor)
                if self._scene.is_wiring():
                    self._scene.update_wire_drag(self.mapToScene(pos))
                    event.accept()
                    return
            else:
                delta = pos - self._last_mouse_pos
                self._last_mouse_pos = pos
                was_interactive = self.isInteractive()
                self.setInteractive(False)
                try:
                    self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
                    self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
                finally:
                    self.setInteractive(was_interactive)
                if self._scene.is_wiring():
                    self._scene.update_wire_drag(self.mapToScene(pos))
                event.accept()
                return

        if self._zooming:
            delta = pos.y() - self._last_mouse_pos.y()
            self._last_mouse_pos = pos
            factor = max(0.2, 1.0 - delta * 0.006)
            if self._zoom <= 0.0:
                self._zoom = MIN_ZOOM
            target_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self._zoom * factor))
            scale_factor = target_zoom / self._zoom
            if abs(scale_factor - 1.0) > 1e-5:
                self._zoom = target_zoom
                self.scale(scale_factor, scale_factor)
            if self._scene.is_wiring():
                self._scene.update_wire_drag(self.mapToScene(pos))
            event.accept()
            return

        if self._cutting and self._cut_line is not None:
            self._cut_line.set_end_pos(self.mapToScene(pos))
            event.accept()
            return

        if self._scene.is_wiring():
            self._scene.update_wire_drag(self.mapToScene(pos))
            event.accept()
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event_pos(event)
        if self._rmb_menu is not None and event.button() == QtCore.Qt.RightButton:
            gpos = (
                event.globalPosition().toPoint()
                if hasattr(event, "globalPosition")
                else event.globalPos()
            )
            self._rmb_menu.handle_rmb_release(gpos)
            event.accept()
            return
        if NodeMmbDragSession.is_active():
            NodeMmbDragSession.finish(QtGui.QCursor.pos())
            self._mmb_drag_node = None
            event.accept()
            return

        if self._mmb_drag_node is not None:
            self._mmb_drag_node = None
            event.accept()
            return

        if self._panning:
            if (
                self._pan_button is None
                or event.button() == self._pan_button
                or not (event.buttons() & self._pan_button)
            ):
                self._panning = False
                self._pan_button = None
                self.setCursor(QtCore.Qt.ArrowCursor)
                if self._scene.is_wiring():
                    self._scene.update_wire_drag(self.mapToScene(pos))
            event.accept()
            return

        if self._zooming:
            self._zooming = False
            self._suppress_context_menu = True
            self._scene._interactive_zooming = False
            self._zoom_settle_timer.stop()
            self.setCursor(QtCore.Qt.ArrowCursor)
            self.viewport().update()
            event.accept()
            return

        if self._cutting:
            self._cutting = False
            self._suppress_context_menu = True
            if self._cut_line is not None:
                self._scene.removeItem(self._cut_line)
                self._cut_line = None
            self._scene.cut_wires_along_line(self._cut_start, self.mapToScene(pos))
            event.accept()
            return

        if self._suppress_next_release and event.button() == QtCore.Qt.LeftButton:
            self._suppress_next_release = False
            self._release_lmb_inspector_defer()
            event.accept()
            return

        if self._scene.is_wiring():
            if event.button() == QtCore.Qt.LeftButton:
                self._scene.handle_wire_release(self.mapToScene(pos), self)
                self._release_lmb_inspector_defer()
            event.accept()
            return

        super().mouseReleaseEvent(event)
        dragged_node = self._lmb_drag_node
        drag_start = self._lmb_drag_start_pos
        self._lmb_drag_node = None
        if (
            dragged_node is not None
            and dragged_node.node_name in self._scene.nodes
            and (dragged_node.pos() - drag_start).manhattanLength() >= 10.0
            and len([it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]) <= 1
        ):
            target_wire = self._scene.find_wire_under_node(dragged_node)
            if target_wire is not None:
                self._scene.insert_node_on_wire(dragged_node, target_wire)
        if self._rubber_banding:
            self._rubber_banding = False
            self.setViewportUpdateMode(QtWidgets.QGraphicsView.SmartViewportUpdate)
            self._scene.set_selection_deferred(False)
        self._release_lmb_inspector_defer()

    def _release_lmb_inspector_defer(self) -> None:
        if self._lmb_item_deferred:
            self._lmb_item_deferred = False
            self._scene.set_inspector_deferred(False)

    def _on_rmb_menu_hidden(self, menu: Any) -> None:
        if self._rmb_menu is menu:
            self._rmb_menu = None

    def _close_rmb_menu(self) -> None:
        if self._rmb_menu is not None:
            m = self._rmb_menu
            self._rmb_menu = None
            try:
                if shiboken.isValid(m):
                    m.close_menu()
            except Exception:
                pass

    def _select_all_nodes(self) -> None:
        self._scene.set_selection_deferred(True)
        for n in self._scene.nodes.values():
            n.setSelected(True)
        self._scene.set_selection_deferred(False)

    def _build_marking_menu_spec(
        self,
        view_pos: QtCore.QPoint,
        global_pos: QtCore.QPoint,
    ) -> tuple[dict[str, MarkingMenuItem], list[MarkingMenuItem]]:
        scene_pos = self.mapToScene(view_pos)
        item = self.itemAt(view_pos)
        sel_nodes = [it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]
        node_item = item if isinstance(item, NodeItem) else None
        backdrop_item = item if isinstance(item, BackdropItem) else None
        wire_item = item if isinstance(item, WireItem) else None
        reroute_item = item if isinstance(item, RerouteItem) else None
        group_item = item if isinstance(item, GroupNodeItem) else None
        ref_item = item if isinstance(item, ReferenceNodeItem) else None

        radial: dict[str, MarkingMenuItem] = {}
        list_items: list[MarkingMenuItem] = []

        if isinstance(ref_item, ReferenceNodeItem):
            tn = ref_item.target_node
            radial["E"] = MarkingMenuItem(
                "Go to Source Group",
                lambda _n=tn: self._scene.ref_goto_source_requested.emit(_n),
            )
            radial["W"] = MarkingMenuItem(
                "Replace Target...",
                lambda _n=tn: self._scene.ref_replace_requested.emit(_n),
            )
            radial["S"] = MarkingMenuItem(
                "Remove Reference (Keep Source)",
                lambda _n=tn: self._scene.ref_remove_requested.emit(_n),
            )
            list_items.append(
                MarkingMenuItem(
                    f"Go to '{ref_item.source_group_name}' (Double-Click)",
                    lambda _n=tn: self._scene.ref_goto_source_requested.emit(_n),
                )
            )
            list_items.append(
                MarkingMenuItem(
                    "Replace Reference Target...",
                    lambda _n=tn: self._scene.ref_replace_requested.emit(_n),
                )
            )
            list_items.append(
                MarkingMenuItem(
                    "Open in Maya Attribute Editor",
                    lambda _n=tn: maya_bridge.open_in_maya_attribute_editor(_n),
                )
            )
            list_items.append(MarkingMenuItem("", is_separator=True))
            list_items.append(
                MarkingMenuItem(
                    "Remove Reference (Keep Source)",
                    lambda _n=tn: self._scene.ref_remove_requested.emit(_n),
                )
            )
            return radial, list_items

        if isinstance(group_item, GroupNodeItem):
            gid = group_item.group_id
            in_word = "Go In Sub" if not group_item.group.is_root_group else "Go In Group"
            radial["E"] = MarkingMenuItem(
                in_word,
                lambda _gid=gid: self._scene.group_open_requested.emit(_gid),
            )
            radial["N"] = MarkingMenuItem(
                f"Open '{group_item.group.name}'",
                lambda _gid=gid: self._scene.group_open_requested.emit(_gid),
            )
            list_items.append(
                MarkingMenuItem(
                    "Rename Group...",
                    lambda _gid=gid: self._scene.group_action_requested.emit("rename", _gid),
                )
            )
            if not group_item.group.is_root_group:
                radial["S"] = MarkingMenuItem(
                    "Ungroup (Ctrl+Shift+G)",
                    lambda _gid=gid: self._scene.group_ungroup_requested.emit(_gid),
                )
                list_items.append(
                    MarkingMenuItem(
                        "Delete Subgroup (Del)",
                        lambda _gid=gid: self._scene.group_action_requested.emit("delete", _gid),
                    )
                )
            else:
                radial["S"] = MarkingMenuItem(
                    "Delete Group (Keep Nodes)",
                    lambda _gid=gid: self._scene.group_action_requested.emit("delete", _gid),
                )
            color_sub = [
                MarkingMenuItem(
                    "",
                    lambda _gid=gid, hx=chex: self._scene.group_color_set_requested.emit(_gid, hx),
                    color_hex=chex,
                )
                for _cname, chex in theme.BACKDROP_PRESETS
            ]
            color_sub.append(MarkingMenuItem("", is_separator=True))
            color_sub.append(
                MarkingMenuItem(
                    "...",
                    lambda _gid=gid: QtCore.QTimer.singleShot(
                        0, lambda _g=_gid: self._scene.group_action_requested.emit("color", _g)
                    ),
                )
            )
            list_items.append(MarkingMenuItem("Change Color", submenu=color_sub))
            return radial, list_items

        if isinstance(reroute_item, RerouteItem):
            sel_rrs = [it for it in self._scene.selectedItems() if isinstance(it, RerouteItem)]
            targets_rr = sel_rrs if (reroute_item in sel_rrs and sel_rrs) else [reroute_item]
            radial["S"] = MarkingMenuItem(
                "Remove Pass Dot (Del)",
                lambda rrs=list(targets_rr): self._scene.remove_reroutes(rrs),
            )
            list_items.append(
                MarkingMenuItem(
                    f"Remove Pass Dot ({len(targets_rr)})" if len(targets_rr) > 1 else "Remove Pass Dot (Del)",
                    lambda rrs=list(targets_rr): self._scene.remove_reroutes(rrs),
                )
            )
            return radial, list_items

        if isinstance(wire_item, WireItem):
            radial["N"] = MarkingMenuItem(
                "Insert Pass / Reroute Dot (R)",
                lambda w=wire_item, sp=scene_pos: self._scene.insert_reroute_on_wire(w, sp),
            )
            radial["S"] = MarkingMenuItem(
                "Disconnect Wire (Del)",
                lambda w=wire_item: (self._scene.clearSelection(), w.setSelected(True), self._scene.delete_selected()),
            )
            list_items.append(
                MarkingMenuItem(
                    "Insert Pass / Reroute Dot (R / Double-Click)",
                    lambda w=wire_item, sp=scene_pos: self._scene.insert_reroute_on_wire(w, sp),
                )
            )
            return radial, list_items

        if isinstance(node_item, NodeItem):
            target_for_bd = sel_nodes if (node_item in sel_nodes and len(sel_nodes) > 0) else [node_item]
            solo_label = "Unsolo Node (S)" if node_item.is_solo else "Solo / Preview Node (S)"
            radial["N"] = MarkingMenuItem(
                "Assign Material to Selection",
                lambda n=node_item.node_name: maya_bridge.assign_material_to_selection(n),
            )
            radial["E"] = MarkingMenuItem(
                "Select Objects with Material",
                lambda n=node_item.node_name: maya_bridge.select_objects_with_material(n),
            )
            radial["W"] = MarkingMenuItem(
                "Refresh Swatch",
                lambda ni=node_item: ni.refresh_thumbnail(force_reload=True),
            )
            radial["SW"] = MarkingMenuItem(
                solo_label,
                lambda n=node_item.node_name: self._scene.solo_requested.emit(n),
            )
            radial["SE"] = MarkingMenuItem(
                "Remove from Graph",
                self._scene.remove_selected_from_graph,
            )

            # Vertical list below radial buttons
            if (
                self._mat_groups_getter is not None
                and self._mat_group_creator is not None
                and self._mat_group_mover is not None
            ):
                mat_targets: list[str] = []
                seen_mats: set[str] = set()
                for n_it in target_for_bd:
                    resolved = maya_bridge.resolve_material_for_node(n_it.node_name)
                    if resolved and resolved not in seen_mats:
                        seen_mats.add(resolved)
                        mat_targets.append(resolved)
                if mat_targets:
                    grp_sub: list[MarkingMenuItem] = [
                        MarkingMenuItem(
                            "New Material Group...",
                            lambda names=list(mat_targets): self._mat_group_creator(names),
                        )
                    ]
                    groups = self._mat_groups_getter() or []
                    if groups:
                        grp_sub.append(MarkingMenuItem("", is_separator=True))
                        for gid, gname, _gitems in groups:
                            grp_sub.append(
                                MarkingMenuItem(
                                    f"Move to '{gname}'",
                                    lambda names=list(mat_targets), _gid=gid: self._mat_group_mover(names, _gid),
                                )
                            )
                        target_set = set(mat_targets)
                        if any(target_set.intersection(gitems) for _, _, gitems in groups):
                            grp_sub.append(MarkingMenuItem("", is_separator=True))
                            grp_sub.append(
                                MarkingMenuItem(
                                    "Remove from Group",
                                    lambda names=list(mat_targets): self._mat_group_mover(names, None),
                                )
                            )
                    grp_label = (
                        f"Material Group ({len(mat_targets)})" if len(mat_targets) > 1 else "Material Group"
                    )
                    list_items.append(MarkingMenuItem(grp_label, submenu=grp_sub))

            bd_lbl = (
                f"Create Backdrop Around Selected ({len(target_for_bd)})"
                if len(target_for_bd) > 1
                else "Create Backdrop Around Node"
            )
            list_items.append(
                MarkingMenuItem(
                    bd_lbl,
                    lambda ns=list(target_for_bd): self._scene.create_backdrop_from_selection(nodes=ns),
                )
            )
            list_items.append(MarkingMenuItem("Duplicate Selected (Ctrl+D)", self._scene.duplicate_selected))
            if len(sel_nodes) >= 2:
                list_items.append(
                    MarkingMenuItem(
                        f"Blend Selected Materials ({len(sel_nodes)})",
                        lambda ns=[n.node_name for n in sel_nodes]: self._scene.blend_requested.emit(ns),
                    )
                )

            if node_item.node_type in ("file", "aiImage"):
                list_items.append(MarkingMenuItem("", is_separator=True))

                def _relink(nitem=node_item) -> None:
                    path, _ = QtWidgets.QFileDialog.getOpenFileName(
                        self,
                        f"Relink Texture for {nitem.node_name}",
                        os.path.dirname(nitem._file_meta.get("path", "") or "") or "",
                        "Images (*.png *.jpg *.jpeg *.tif *.tiff *.exr *.tx *.hdr *.tga *.bmp *.psd);;All Files (*.*)",
                    )
                    if path and maya_bridge.set_texture_path(nitem.node_name, path):
                        nitem.refresh_thumbnail(force_reload=True)
                        self._scene.notify_plug_edited(nitem.node_name)
                        self._scene.status_message.emit(f"Relinked {nitem.node_name} -> {os.path.basename(path)}")

                tex_path = str(node_item._file_meta.get("path") or "")

                def _reveal(tp=tex_path) -> None:
                    import subprocess

                    norm = os.path.normpath(tp)
                    if os.path.isfile(norm):
                        subprocess.Popen(["explorer", "/select,", norm])
                    elif os.path.isdir(os.path.dirname(norm)):
                        subprocess.Popen(["explorer", os.path.dirname(norm)])

                list_items.append(MarkingMenuItem("Relink Texture...", _relink))
                list_items.append(MarkingMenuItem("Reveal in Explorer", _reveal, enabled=bool(tex_path)))

            list_items.append(MarkingMenuItem("", is_separator=True))
            list_items.append(
                MarkingMenuItem(
                    "Open in Maya Attribute Editor",
                    lambda n=node_item.node_name: maya_bridge.open_in_maya_attribute_editor(n),
                )
            )
            list_items.append(
                MarkingMenuItem("Rename Node...", lambda ni=node_item: self._scene.request_rename_node(ni))
            )
            list_items.append(MarkingMenuItem("Delete Selected (Del)", self._scene.delete_selected))
            return radial, list_items

        if isinstance(backdrop_item, BackdropItem):
            radial["N"] = MarkingMenuItem("Rename Backdrop...", backdrop_item.rename_dialog)
            radial["E"] = MarkingMenuItem(
                "Fit to Contained Nodes",
                lambda bd=backdrop_item: bd.fit_to_nodes(bd.contained_nodes()),
            )
            radial["S"] = MarkingMenuItem(
                "Delete Backdrop (Keep Nodes)",
                lambda bd=backdrop_item: self._scene.delete_backdrop(bd),
            )
            if sel_nodes:
                list_items.append(
                    MarkingMenuItem(
                        f"Create Backdrop Around Selected ({len(sel_nodes)})",
                        lambda ns=list(sel_nodes): self._scene.create_backdrop_from_selection(nodes=ns),
                    )
                )
            color_sub: list[MarkingMenuItem] = []
            for cname, chex in theme.BACKDROP_PRESETS:
                color_sub.append(
                    MarkingMenuItem(
                        cname,
                        lambda bd=backdrop_item, hx=chex: bd.set_color(hx),
                    )
                )

            def _pick_custom(bd=backdrop_item) -> None:
                dlg = QtWidgets.QColorDialog(QtGui.QColor(bd.color_hex), self)
                dlg.setWindowTitle("Backdrop Color")
                if exec_dialog(dlg) and dlg.currentColor().isValid():
                    bd.set_color(dlg.currentColor().name())

            color_sub.append(MarkingMenuItem("", is_separator=True))
            color_sub.append(MarkingMenuItem("Custom Color...", _pick_custom))
            list_items.append(MarkingMenuItem("Change Color", submenu=color_sub))
            return radial, list_items

        # Empty canvas
        def_nt, def_lbl = maya_bridge.get_default_material_type()
        radial["N"] = MarkingMenuItem(
            "Create Node...",
            lambda gp=global_pos, sp=scene_pos: self.open_tab_search(gp, sp),
        )
        in_grp = bool(self._scene.active_group_id)
        grp_word = "Subgroup" if in_grp else "Group"
        if not in_grp:
            radial["N"] = MarkingMenuItem(
                "Create Group",
                lambda: self._scene.group_create_requested.emit([]),
            )
            radial["E"] = MarkingMenuItem("Auto Layout", self._scene.auto_layout)
            radial["SE"] = MarkingMenuItem("Frame All", self.frame_all)
            list_items.append(
                MarkingMenuItem("Create Group...", lambda: self._scene.group_create_requested.emit([]))
            )
            list_items.append(MarkingMenuItem("Auto Layout (L)", self._scene.auto_layout))
            list_items.append(MarkingMenuItem("Frame All (A)", self.frame_all))
            return radial, list_items
        radial["E"] = MarkingMenuItem("Select All in Graph", self._select_all_nodes)
        back_lbl = "Out Sub" if getattr(self._scene, "active_group_is_subgroup", False) else "Out Group"
        radial["W"] = MarkingMenuItem(back_lbl, self._scene.group_back_requested.emit)
        radial["NW"] = MarkingMenuItem(
            f"Create {grp_word} ({len(sel_nodes)})" if sel_nodes else f"Create {grp_word}",
            lambda ns=list(sel_nodes): self._scene.group_create_requested.emit(ns),
        )
        radial["SW"] = MarkingMenuItem(
            f"New {def_lbl}",
            lambda nt=def_nt, sp=scene_pos: self._scene.add_node_at(nt, sp),
        )
        radial["SE"] = MarkingMenuItem("Frame All / Selected", self.frame_all_or_selected)
        radial["S"] = MarkingMenuItem(
            "Create Backdrop",
            lambda sp=scene_pos: self._scene.create_backdrop_from_selection(scene_pos=sp),
        )

        if sel_nodes:
            list_items.append(
                MarkingMenuItem(
                    f"Create {grp_word} from Selected ({len(sel_nodes)})  (Ctrl+G)",
                    lambda ns=list(sel_nodes): self._scene.group_create_requested.emit(ns),
                )
            )
            list_items.append(
                MarkingMenuItem(
                    f"Create Backdrop Around Selected ({len(sel_nodes)})",
                    lambda sp=scene_pos: self._scene.create_backdrop_from_selection(scene_pos=sp),
                )
            )
            list_items.append(
                MarkingMenuItem("Remove Selected from Graph", self._scene.remove_selected_from_graph)
            )
            list_items.append(MarkingMenuItem("", is_separator=True))
        list_items.append(
            MarkingMenuItem(
                "Add Reference / Link...",
                lambda sp=scene_pos: self._scene.ref_add_requested.emit(sp),
            )
        )
        list_items.append(MarkingMenuItem("Frame All (A)", self.frame_all))
        list_items.append(MarkingMenuItem("Reset Zoom (100%)", self.reset_zoom))
        list_items.append(MarkingMenuItem("Auto Layout (L)", self._scene.auto_layout))
        return radial, list_items

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent) -> None:
        if self._suppress_context_menu:
            self._suppress_context_menu = False
            event.accept()
            return
        menu = self._build_context_menu(event.pos(), event.globalPos())
        if hasattr(menu, "exec"):
            menu.exec(event.globalPos())
        else:
            menu.exec_(event.globalPos())

    def _build_context_menu(self, view_pos: QtCore.QPoint, global_pos: QtCore.QPoint) -> QtWidgets.QMenu:
        scene_pos = self.mapToScene(view_pos)
        item = self.itemAt(view_pos)
        sel_nodes = [it for it in self._scene.selectedItems() if isinstance(it, NodeItem)]

        node_item = item if isinstance(item, NodeItem) else None
        backdrop_item = item if isinstance(item, BackdropItem) else None
        wire_item = item if isinstance(item, WireItem) else None
        vwire_item = item if isinstance(item, VirtualWireItem) else None
        reroute_item = item if isinstance(item, RerouteItem) else None
        group_item = item if isinstance(item, GroupNodeItem) else None
        ref_item = item if isinstance(item, ReferenceNodeItem) else None
        boundary_item = item if isinstance(item, GroupBoundaryItem) else None

        menu = QtWidgets.QMenu(self)
        if isinstance(ref_item, ReferenceNodeItem):
            tn = ref_item.target_node
            act_go = QAction(f"Go to '{ref_item.source_group_name}' (Double-Click)", menu)
            act_go.triggered.connect(lambda _=False, _n=tn: self._scene.ref_goto_source_requested.emit(_n))
            menu.addAction(act_go)
            act_rep = QAction("Replace Reference Target...", menu)
            act_rep.triggered.connect(lambda _=False, _n=tn: self._scene.ref_replace_requested.emit(_n))
            menu.addAction(act_rep)
            act_pull = QAction("Move Source Node into This Group", menu)
            act_pull.triggered.connect(lambda _=False, _n=tn: self._scene.ref_pull_into_group_requested.emit(_n))
            menu.addAction(act_pull)
            menu.addSeparator()
            act_add_in = QAction("Add Input Port...", menu)
            act_add_in.triggered.connect(lambda _=False, _n=tn: self._scene.ref_add_port_requested.emit(_n, "in"))
            menu.addAction(act_add_in)
            is_sg_ref = False
            try:
                import maya.cmds as cmds

                is_sg_ref = cmds.objExists(tn) and cmds.nodeType(tn) == "shadingEngine"
            except Exception:
                is_sg_ref = False
            if not is_sg_ref:
                act_add_out = QAction("Add Output Port...", menu)
                act_add_out.triggered.connect(lambda _=False, _n=tn: self._scene.ref_add_port_requested.emit(_n, "out"))
                menu.addAction(act_add_out)
            menu.addSeparator()
            act_ae = QAction("Open in Maya Attribute Editor", menu)
            act_ae.triggered.connect(lambda _=False, _n=tn: maya_bridge.open_in_maya_attribute_editor(_n))
            menu.addAction(act_ae)
            menu.addSeparator()
            act_rm_r = QAction("Remove Reference (Keep Source)", menu)
            act_rm_r.triggered.connect(lambda _=False, _n=tn: self._scene.ref_remove_requested.emit(_n))
            menu.addAction(act_rm_r)
            return menu
        if isinstance(vwire_item, VirtualWireItem):
            kind = str(vwire_item.meta.get("kind") or "")
            if kind in ("boundary_in", "boundary_out"):
                act_ins_vp = QAction("Insert Pass / Reroute Dot (R / Double-Click)", menu)
                act_ins_vp.triggered.connect(
                    lambda _=False, m=dict(vwire_item.meta), sp=scene_pos: self._scene.virtual_pass_requested.emit(m, sp)
                )
                menu.addAction(act_ins_vp)
                menu.addSeparator()
            label = (
                "Disconnect & Unexpose Port (Del)"
                if kind in ("boundary_in", "boundary_out")
                else "Disconnect Wire (Del)"
            )
            act_disc_v = QAction(label, menu)
            act_disc_v.triggered.connect(
                lambda _=False, m=dict(vwire_item.meta): self._scene.virtual_wire_disconnected.emit(m)
            )
            menu.addAction(act_disc_v)
            return menu
        elif isinstance(group_item, GroupNodeItem):
            act_open = QAction(f"Open '{group_item.group.name}' (Double-Click)", menu)
            act_open.triggered.connect(lambda _=False, gid=group_item.group_id: self._scene.group_open_requested.emit(gid))
            menu.addAction(act_open)
            act_ren = QAction("Rename Group...", menu)
            act_ren.triggered.connect(
                lambda _=False, gid=group_item.group_id: self._scene.group_action_requested.emit("rename", gid)
            )
            menu.addAction(act_ren)

            m_col = menu.addMenu("Change Color")
            swatch_host = QtWidgets.QWidget(m_col)
            sw_lay = QtWidgets.QHBoxLayout(swatch_host)
            sw_lay.setContentsMargins(6, 5, 6, 5)
            sw_lay.setSpacing(4)
            cur_hx = (group_item.group.color or "#E5A93C").upper()
            for cname, chex in theme.BACKDROP_PRESETS:
                btn = QtWidgets.QPushButton(swatch_host)
                btn.setFixedSize(20, 20)
                btn.setToolTip(cname)
                btn.setCursor(QtCore.Qt.PointingHandCursor)
                bcol = "#FFFFFF" if chex.upper() == cur_hx else "#26282E"
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {chex}; border: 1.5px solid {bcol}; border-radius: 3px; }}"
                    "QPushButton:hover { border: 1.5px solid #FFFFFF; }"
                )
                btn.clicked.connect(
                    lambda _=False, gid=group_item.group_id, hx=chex, _m=menu: (
                        _m.close(),
                        self._scene.group_color_set_requested.emit(gid, hx),
                    )
                )
                sw_lay.addWidget(btn)
            btn_more = QtWidgets.QPushButton("...", swatch_host)
            btn_more.setFixedSize(22, 20)
            btn_more.setToolTip("Custom Color...")
            btn_more.setCursor(QtCore.Qt.PointingHandCursor)
            btn_more.setStyleSheet(
                "QPushButton { background-color: #363A42; color: #F3F4F6; border: 1px solid #585E6A; "
                "border-radius: 3px; font-weight: 700; padding: 0px; }"
                "QPushButton:hover { background-color: #4A505C; border-color: #FFFFFF; }"
            )
            btn_more.clicked.connect(
                lambda _=False, gid=group_item.group_id, _m=menu: (
                    _m.close(),
                    QtCore.QTimer.singleShot(
                        0, lambda _g=gid: self._scene.group_action_requested.emit("color", _g)
                    ),
                )
            )
            sw_lay.addWidget(btn_more)
            wa = QtWidgets.QWidgetAction(m_col)
            wa.setDefaultWidget(swatch_host)
            m_col.addAction(wa)
            menu.addSeparator()
            act_ug = QAction("Ungroup (Ctrl+Shift+G)", menu)
            act_ug.triggered.connect(
                lambda _=False, gid=group_item.group_id: self._scene.group_ungroup_requested.emit(gid)
            )
            menu.addAction(act_ug)
            act_del = QAction("Delete Group (Keep Nodes)", menu)
            act_del.triggered.connect(
                lambda _=False, gid=group_item.group_id: self._scene.group_action_requested.emit("delete", gid)
            )
            menu.addAction(act_del)
            return menu
        elif isinstance(boundary_item, GroupBoundaryItem):
            kind_lbl = "Output" if boundary_item.kind == "output" else "Input"
            act_exp = QAction(f"Expose Attribute to Group {kind_lbl}...", menu)
            act_exp.triggered.connect(
                lambda _=False, gid=boundary_item.group_id, k=boundary_item.kind: self._scene.group_expose_requested.emit(gid, k)
            )
            menu.addAction(act_exp)
            if boundary_item.ports:
                m_rm = menu.addMenu("Remove Exposed Port")
                for ep in boundary_item.ports:
                    act_rm = QAction(f"{ep.label} ({ep.node_name}.{ep.attr_name})", m_rm)
                    act_rm.triggered.connect(
                        lambda _=False, gid=boundary_item.group_id, pid=ep.id: self._scene.group_unexpose_requested.emit(gid, pid)
                    )
                    m_rm.addAction(act_rm)
            return menu
        elif isinstance(reroute_item, RerouteItem):
            sel_rrs = [it for it in self._scene.selectedItems() if isinstance(it, RerouteItem)]
            targets_rr = sel_rrs if (reroute_item in sel_rrs and sel_rrs) else [reroute_item]
            act_rm_rr = QAction(
                f"Remove Pass Dot ({len(targets_rr)})" if len(targets_rr) > 1 else "Remove Pass Dot (Del)",
                menu,
            )
            act_rm_rr.triggered.connect(lambda _=False, rrs=list(targets_rr): self._scene.remove_reroutes(rrs))
            menu.addAction(act_rm_rr)
            return menu
        elif isinstance(wire_item, WireItem):
            act_ins_rr = QAction("Insert Pass / Reroute Dot (R / Double-Click)", menu)
            act_ins_rr.triggered.connect(
                lambda _=False, w=wire_item, sp=scene_pos: self._scene.insert_reroute_on_wire(w, sp)
            )
            menu.addAction(act_ins_rr)
            menu.addSeparator()
            act_disc = QAction("Disconnect Wire (Del)", menu)
            act_disc.triggered.connect(
                lambda _=False, w=wire_item: (self._scene.clearSelection(), w.setSelected(True), self._scene.delete_selected())
            )
            menu.addAction(act_disc)
            return menu
        elif isinstance(node_item, NodeItem):
            target_for_bd = sel_nodes if (node_item in sel_nodes and len(sel_nodes) > 0) else [node_item]
            grp_word = "Subgroup" if self._scene.active_group_id else "Group"
            act_mk_grp = QAction(
                f"Create {grp_word} from Selected ({len(target_for_bd)})  (Ctrl+G)"
                if len(target_for_bd) > 1
                else f"Create {grp_word} from Node  (Ctrl+G)",
                menu,
            )
            act_mk_grp.triggered.connect(
                lambda _=False, ns=list(target_for_bd): self._scene.group_create_requested.emit(ns)
            )
            menu.addAction(act_mk_grp)

            act_bd_sel = QAction(
                f"Create Backdrop Around Selected ({len(target_for_bd)})" if len(target_for_bd) > 1 else "Create Backdrop Around Node (Shift+B)",
                menu,
            )
            act_bd_sel.triggered.connect(
                lambda _=False, ns=target_for_bd: self._scene.create_backdrop_from_selection(nodes=ns)
            )
            menu.addAction(act_bd_sel)
            menu.addSeparator()

            act_solo = QAction("Unsolo Node (S)" if node_item.is_solo else "Solo / Preview Node (S)", menu)
            act_solo.triggered.connect(lambda: self._scene.solo_requested.emit(node_item.node_name))
            menu.addAction(act_solo)

            act_dup = QAction("Duplicate Selected (Ctrl+D)", menu)
            act_dup.triggered.connect(self._scene.duplicate_selected)
            menu.addAction(act_dup)

            if len(sel_nodes) >= 2:
                act_blend = QAction(f"Blend Selected Materials ({len(sel_nodes)})", menu)
                act_blend.triggered.connect(
                    lambda _=False, ns=[n.node_name for n in sel_nodes]: self._scene.blend_requested.emit(ns)
                )
                menu.addAction(act_blend)

            if self._mat_groups_getter is not None and self._mat_group_creator is not None and self._mat_group_mover is not None:
                mat_targets: list[str] = []
                seen_mats: set[str] = set()
                for n_it in target_for_bd:
                    resolved = maya_bridge.resolve_material_for_node(n_it.node_name)
                    if resolved and resolved not in seen_mats:
                        seen_mats.add(resolved)
                        mat_targets.append(resolved)
                if mat_targets:
                    grp_label = (
                        f"Material Group ({len(mat_targets)})"
                        if len(mat_targets) > 1
                        else "Material Group"
                    )
                    m_grp = menu.addMenu(grp_label)
                    act_new_g = QAction("New Material Group...", m_grp)
                    act_new_g.triggered.connect(
                        lambda _=False, names=list(mat_targets): self._mat_group_creator(names)
                    )
                    m_grp.addAction(act_new_g)
                    groups = self._mat_groups_getter() or []
                    if groups:
                        m_grp.addSeparator()
                        for gid, gname, gitems in groups:
                            act_g = QAction(f"Move to '{gname}'", m_grp)
                            act_g.triggered.connect(
                                lambda _=False, names=list(mat_targets), _gid=gid: self._mat_group_mover(names, _gid)
                            )
                            m_grp.addAction(act_g)
                        target_set = set(mat_targets)
                        if any(target_set.intersection(gitems) for _, _, gitems in groups):
                            m_grp.addSeparator()
                            act_rm_g = QAction("Remove from Group", m_grp)
                            act_rm_g.triggered.connect(
                                lambda _=False, names=list(mat_targets): self._mat_group_mover(names, None)
                            )
                            m_grp.addAction(act_rm_g)

            if node_item.node_type in ("file", "aiImage"):
                menu.addSeparator()
                act_relink = QAction("Relink Texture...", menu)

                def _relink(nitem=node_item) -> None:
                    path, _ = QtWidgets.QFileDialog.getOpenFileName(
                        self,
                        f"Relink Texture for {nitem.node_name}",
                        os.path.dirname(nitem._file_meta.get("path", "") or "") or "",
                        "Images (*.png *.jpg *.jpeg *.tif *.tiff *.exr *.tx *.hdr *.tga *.bmp *.psd);;All Files (*.*)",
                    )
                    if path and maya_bridge.set_texture_path(nitem.node_name, path):
                        nitem.refresh_thumbnail(force_reload=True)
                        self._scene.notify_plug_edited(nitem.node_name)
                        self._scene.status_message.emit(f"Relinked {nitem.node_name} -> {os.path.basename(path)}")

                act_relink.triggered.connect(_relink)
                menu.addAction(act_relink)

                tex_path = str(node_item._file_meta.get("path") or "")
                act_reveal = QAction("Reveal in Explorer", menu)
                act_reveal.setEnabled(bool(tex_path))

                def _reveal(tp=tex_path) -> None:
                    import subprocess

                    norm = os.path.normpath(tp)
                    if os.path.isfile(norm):
                        subprocess.Popen(["explorer", "/select,", norm])
                    elif os.path.isdir(os.path.dirname(norm)):
                        subprocess.Popen(["explorer", os.path.dirname(norm)])

                act_reveal.triggered.connect(_reveal)
                menu.addAction(act_reveal)

            menu.addSeparator()

            act_assign = QAction("Assign Material to Selection", menu)
            act_assign.triggered.connect(lambda: maya_bridge.assign_material_to_selection(node_item.node_name))
            menu.addAction(act_assign)

            act_sel_obj = QAction("Select Objects Using Material", menu)
            act_sel_obj.triggered.connect(lambda: maya_bridge.select_objects_with_material(node_item.node_name))
            menu.addAction(act_sel_obj)

            act_ae = QAction("Open in Maya Attribute Editor", menu)
            act_ae.triggered.connect(lambda: maya_bridge.open_in_maya_attribute_editor(node_item.node_name))
            menu.addAction(act_ae)

            menu.addSeparator()
            act_rename = QAction("Rename Node...", menu)
            act_rename.triggered.connect(lambda: self._scene.request_rename_node(node_item))
            menu.addAction(act_rename)

            act_remove_view = QAction("Remove Selected from Graph (Keep in Maya)", menu)
            act_remove_view.triggered.connect(self._scene.remove_selected_from_graph)
            menu.addAction(act_remove_view)

            act_del = QAction("Delete Selected (Del)", menu)
            act_del.triggered.connect(self._scene.delete_selected)
            menu.addAction(act_del)
        elif isinstance(backdrop_item, BackdropItem):
            if sel_nodes:
                act_bd_sel = QAction(f"Create Backdrop Around Selected ({len(sel_nodes)})", menu)
                act_bd_sel.triggered.connect(
                    lambda _=False, ns=list(sel_nodes): self._scene.create_backdrop_from_selection(nodes=ns)
                )
                menu.addAction(act_bd_sel)
                menu.addSeparator()

            color_menu = menu.addMenu("Change Color")
            for cname, chex in theme.BACKDROP_PRESETS:
                pix = QtGui.QPixmap(14, 14)
                pix.fill(QtGui.QColor(chex))
                act_c = QAction(QtGui.QIcon(pix), cname, color_menu)
                act_c.triggered.connect(lambda _=False, bd=backdrop_item, hx=chex: bd.set_color(hx))
                color_menu.addAction(act_c)
            color_menu.addSeparator()
            act_custom = QAction("Custom Color...", color_menu)

            def _pick_custom(bd=backdrop_item) -> None:
                dlg = QtWidgets.QColorDialog(QtGui.QColor(bd.color_hex), self)
                dlg.setWindowTitle("Backdrop Color")
                if exec_dialog(dlg) and dlg.currentColor().isValid():
                    bd.set_color(dlg.currentColor().name())

            act_custom.triggered.connect(_pick_custom)
            color_menu.addAction(act_custom)

            act_ren = QAction("Rename Backdrop...", menu)
            act_ren.triggered.connect(backdrop_item.rename_dialog)
            menu.addAction(act_ren)

            act_fit = QAction("Fit to Contained Nodes", menu)
            act_fit.triggered.connect(
                lambda _=False, bd=backdrop_item: bd.fit_to_nodes(bd.contained_nodes())
            )
            menu.addAction(act_fit)

            menu.addSeparator()
            act_del_bd = QAction("Delete Backdrop (Keep Nodes)", menu)
            act_del_bd.triggered.connect(
                lambda _=False, bd=backdrop_item: self._scene.delete_backdrop(bd)
            )
            menu.addAction(act_del_bd)
        else:
            grp_word = "Subgroup" if self._scene.active_group_id else "Group"
            if not self._scene.active_group_id:
                act_create_grp = QAction("Create Group...", menu)
                act_create_grp.triggered.connect(lambda: self._scene.group_create_requested.emit([]))
                menu.addAction(act_create_grp)
                menu.addSeparator()
                act_layout = QAction("Auto Layout (L)", menu)
                act_layout.triggered.connect(self._scene.auto_layout)
                menu.addAction(act_layout)
                act_frame = QAction("Frame All (A)", menu)
                act_frame.triggered.connect(self.frame_all)
                menu.addAction(act_frame)
                return menu
            if sel_nodes:
                act_mk_grp = QAction(f"Create {grp_word} from Selected ({len(sel_nodes)})  (Ctrl+G)", menu)
                act_mk_grp.triggered.connect(
                    lambda _=False, ns=list(sel_nodes): self._scene.group_create_requested.emit(ns)
                )
                menu.addAction(act_mk_grp)
                act_bd_sel = QAction(f"Create Backdrop Around Selected ({len(sel_nodes)})  (Shift+B)", menu)
                act_bd_sel.triggered.connect(
                    lambda _=False, pos=scene_pos: self._scene.create_backdrop_from_selection(scene_pos=pos)
                )
                menu.addAction(act_bd_sel)
                menu.addSeparator()

            act_create_grp = QAction(f"Create Empty {grp_word}...", menu)
            act_create_grp.triggered.connect(lambda: self._scene.group_create_requested.emit([]))
            menu.addAction(act_create_grp)

            act_add_ref = QAction("Add Reference / Link...", menu)
            act_add_ref.triggered.connect(lambda _=False, sp=scene_pos: self._scene.ref_add_requested.emit(sp))
            menu.addAction(act_add_ref)

            act_create = QAction("Create Node... (Tab)", menu)
            act_create.triggered.connect(lambda: self.open_tab_search(global_pos, scene_pos))
            menu.addAction(act_create)

            def_nt, def_lbl = maya_bridge.get_default_material_type()
            act_new_mat = QAction(f"New {def_lbl} Material", menu)
            act_new_mat.triggered.connect(lambda _=False, nt=def_nt: self._scene.add_node_at(nt, scene_pos))
            menu.addAction(act_new_mat)

            menu.addSeparator()
            act_layout = QAction("Auto Layout (L)", menu)
            act_layout.triggered.connect(self._scene.auto_layout)
            menu.addAction(act_layout)

            act_frame = QAction("Frame All / Selected (F)", menu)
            act_frame.triggered.connect(self.frame_all_or_selected)
            menu.addAction(act_frame)

            if not sel_nodes:
                act_bd = QAction("Create Backdrop (Shift+B)", menu)
                act_bd.triggered.connect(
                    lambda _=False, pos=scene_pos: self._scene.create_backdrop_from_selection(scene_pos=pos)
                )
                menu.addAction(act_bd)

        return menu

    def focusOutEvent(self, event: QtGui.QFocusEvent) -> None:
        # Do NOT close the RMB menu when QMenu itself steals focus as a popup!
        if event.reason() != QtCore.Qt.PopupFocusReason:
            self._close_rmb_menu()
        if NodeMmbDragSession.is_active():
            trig = NodeMmbDragSession._trigger_button
            if not (QtWidgets.QApplication.mouseButtons() & trig):
                NodeMmbDragSession.cancel()
        self._mmb_drag_node = None
        self._panning = False
        self._pan_button = None
        if self._zooming or self._scene._interactive_zooming:
            self._zooming = False
            self._zoom_settle_timer.stop()
            self._scene._interactive_zooming = False
            self.viewport().update()
        self._suppress_next_release = False
        if self._cutting:
            self._cutting = False
            if self._cut_line is not None:
                self._scene.removeItem(self._cut_line)
                self._cut_line = None
        self.setCursor(QtCore.Qt.ArrowCursor)
        if self._rubber_banding:
            self._rubber_banding = False
            self.setViewportUpdateMode(QtWidgets.QGraphicsView.SmartViewportUpdate)
            self._scene.set_selection_deferred(False)
        self._release_lmb_inspector_defer()
        self._scene._set_snap_guides(None, None)
        super().focusOutEvent(event)
