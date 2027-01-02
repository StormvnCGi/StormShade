"""Main StormShade window assembling MaterialPanel, Multi-Tab GraphView, and QuickInspector."""

from __future__ import annotations

import os
import time

from .qt_compat import NodeMmbDragSession, QAction, QShortcut, QtCore, QtGui, QtWidgets, exec_dialog, get_maya_main_window, shiboken
from . import __version__, graph_items, icons, maya_bridge, theme, updater
from .group_bar import GroupBreadcrumbBar
from .group_items import CreateGroupSlotItem, GroupBoundaryItem, GroupNodeItem, GroupOutputPortProxy, ReferenceNodeItem, VirtualPassDotItem, VirtualWireItem
from .group_model import GroupNode, GroupStore
from .graph_items import DISPLAY_COMPACT, DISPLAY_CONNECTED, DISPLAY_FULL, NodeItem
from .graph_view import GraphScene, GraphView
from .history import NodeHistoryManager
from .inspector_panel import QuickInspectorPanel, evict_texture_cache
from .material_panel import MaterialPanel
from .node_catalog import NodeCatalog


class NovaShadeWindow(QtWidgets.QMainWindow):
    """Standalone, lightweight, multi-tab Hypershade replacement for Maya."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._cleaned_up = False
        self.setWindowTitle("StormShade")
        self.setMinimumSize(320, 260)
        self.resize(1340, 820)
        self.setStyleSheet(theme.APP_QSS)

        self.catalog = NodeCatalog()
        self.history = NodeHistoryManager()
        self._solo_mgr = maya_bridge.SoloManager()
        self.group_store = GroupStore()
        self._active_group_id: str = ""
        self._syncing_groups: bool = False
        self._group_undo_stack: list[tuple[dict[str, object], str]] = []
        self._group_redo_stack: list[tuple[dict[str, object], str]] = []
        self._last_undo_domain: str = "maya"
        self._tab_counter = 0
        self._session_ready = False
        self._update_dialog: updater.UpdateDialog | None = None
        self._bg_update_worker: updater.CheckUpdateWorker | None = None
        self._pending_update_info: updater.UpdateInfo | None = None

        self.material_panel = MaterialPanel(self.catalog, self)
        self.inspector_panel = QuickInspectorPanel(self.catalog, self)

        self.graph_tabs = QtWidgets.QTabWidget(self)
        self.graph_tabs.setTabsClosable(True)
        self.graph_tabs.setMovable(True)
        self.graph_tabs.setDocumentMode(True)
        self.graph_tabs.setElideMode(QtCore.Qt.ElideRight)
        self.graph_tabs.tabBar().hide()

        self.group_bar = GroupBreadcrumbBar(self)
        self._graph_container = QtWidgets.QWidget(self)
        _gc_lay = QtWidgets.QVBoxLayout(self._graph_container)
        _gc_lay.setContentsMargins(0, 0, 0, 0)
        _gc_lay.setSpacing(0)
        _gc_lay.addWidget(self.group_bar)
        _gc_lay.addWidget(self.graph_tabs, 1)

        self._add_tab_btn = QtWidgets.QToolButton(self)
        self._add_tab_btn.hide()

        self._build_toolbar()
        self._build_menu_bar()
        self._build_central_layout()
        self._build_status_bar()

        # Debounced material panel refresh so live slider/drop edits avoid re-querying all shaders mid-IPR
        self._mat_refresh_timer = QtCore.QTimer(self)
        self._mat_refresh_timer.setSingleShot(True)
        self._mat_refresh_timer.setInterval(180)
        self._mat_refresh_timer.timeout.connect(self.material_panel.refresh)

        # Debounced group layout save so dragging Group/SubGroup/Reference cards stays 60fps
        # instead of calling cmds.fileInfo() on every mouse-move pixel.
        self._save_groups_timer = QtCore.QTimer(self)
        self._save_groups_timer.setSingleShot(True)
        self._save_groups_timer.setInterval(200)
        self._save_groups_timer.timeout.connect(self._flush_save_groups)

        # Create initial Graph tab before connecting tab/scene signals
        self.add_new_tab("Untitled 1", switch_to=True)
        self._connect_signals()

        # Debounced OpenMaya SceneMonitor so Maya Undo/Redo/Delete stays synced without lag
        self._sync_timer = QtCore.QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(90)
        self._sync_timer.timeout.connect(self._on_maya_scene_synced)
        self._pending_reason = ""

        self._monitor = maya_bridge.SceneMonitor(self._schedule_scene_sync)
        self._monitor.install()

        # Restore previous StormShade Groups + tabs/nodes/edits/inspector, else start cleanly at Root
        self._load_groups_from_scene()
        if not self._restore_session_state():
            self._active_group_id = ""
            self._refresh_group_bar()
            self._render_group_overlays()
        else:
            self._refresh_group_bar()
            self._render_group_overlays()
        self._session_ready = True
        QtCore.QTimer.singleShot(2500, self._maybe_start_background_update_check)

    @property
    def graph_view(self) -> GraphView:
        w = self.graph_tabs.currentWidget()
        if isinstance(w, GraphView):
            return w
        return self.add_new_tab("Untitled 1", switch_to=True)

    @property
    def graph_scene(self) -> GraphScene:
        return self.graph_view.scene()  # type: ignore[return-value]

    def iter_graph_views(self) -> list[GraphView]:
        views: list[GraphView] = []
        for i in range(self.graph_tabs.count()):
            w = self.graph_tabs.widget(i)
            if isinstance(w, GraphView):
                views.append(w)
        return views

    def add_new_tab(self, title: str = "", switch_to: bool = True) -> GraphView:
        self._tab_counter += 1
        has_custom = bool(title and not title.startswith(("Tab ", "Untitled ")))
        tab_title = title or f"Untitled {self._tab_counter}"

        scene = GraphScene(self.catalog, self.history, self)
        scene.wire_routing_mode = "lanes" if self._act_toggle_lanes.isChecked() else "curved"
        scene.hide_place2d = not self._act_toggle_p2d.isChecked()
        scene.default_display_mode = self._current_toolbar_display_mode()
        scene.property_lod_threshold = float(self.history.get_ui_pref("property_lod_threshold", 0.45) or 0.45)

        view = GraphView(scene, self.graph_tabs)
        view._custom_tab_title = has_custom  # type: ignore[attr-defined]
        view.set_material_group_callbacks(
            get_groups=self.material_panel.get_groups_summary,
            create_group=self.material_panel.create_group_with_materials,
            move_to_group=self.material_panel.move_materials_to_group,
        )

        scene.status_message.connect(self.set_status)
        scene.node_selected.connect(lambda node_name, v=view: self._on_tab_node_selected(v, node_name))
        scene.plug_edited.connect(self._on_node_plug_edited)
        scene.graph_mutated.connect(self._schedule_material_refresh)
        scene.solo_requested.connect(self.toggle_solo_node)
        scene.undo_requested.connect(self._menu_undo)
        scene.redo_requested.connect(self._menu_redo)
        scene.blend_requested.connect(self.blend_selected_materials)
        scene.display_mode_changed.connect(
            lambda mode, v=view: self._on_scene_display_mode_changed(v, mode)
        )
        scene.group_create_requested.connect(self._create_group_from_nodes)
        scene.group_open_requested.connect(self._open_group)
        scene.group_ungroup_requested.connect(self._ungroup)
        scene.group_back_requested.connect(self._go_up_one_group)
        scene.group_action_requested.connect(self._on_group_context_action)
        scene.group_color_set_requested.connect(self._set_group_color)
        scene.group_expose_requested.connect(self._expose_port_dialog)
        scene.group_unexpose_requested.connect(self._unexpose_port)
        scene.group_port_dropped.connect(self._on_group_port_dropped)
        scene.virtual_wire_disconnected.connect(self._on_virtual_wire_disconnected)
        scene.virtual_pass_requested.connect(self._on_virtual_pass_requested)
        scene.virtual_pass_removed.connect(self._on_virtual_pass_removed)
        scene.root_node_create_requested.connect(self._on_root_node_create_requested)
        scene.ref_add_requested.connect(self._add_reference_dialog)
        scene.ref_remove_requested.connect(self._remove_reference_from_active_group)
        scene.ref_replace_requested.connect(self._replace_reference_dialog)
        scene.ref_add_port_requested.connect(self._add_reference_port_dialog)
        scene.ref_pull_into_group_requested.connect(self._pull_reference_into_active_group)
        scene.ref_goto_source_requested.connect(self._goto_reference_source)
        scene.selectionChanged.connect(lambda v=view: self._on_tab_selection_changed_for_groups(v))

        idx = self.graph_tabs.addTab(view, tab_title)
        self.graph_tabs.setTabToolTip(idx, tab_title)
        if switch_to:
            self.graph_tabs.setCurrentIndex(idx)
            view.setFocus()
        self._refresh_group_bar()
        return view

    def _set_tab_auto_title(self, index: int, title: str) -> None:
        if index < 0:
            return
        view = self.graph_tabs.widget(index)
        if isinstance(view, GraphView) and not getattr(view, "_custom_tab_title", False):
            self.graph_tabs.setTabText(index, title)
            self.graph_tabs.setTabToolTip(index, title)
            self._refresh_group_bar()

    def _on_tab_node_selected(self, view: GraphView, node_name: str) -> None:
        if view is self.graph_tabs.currentWidget():
            self.inspector_panel.inspect_node(node_name)
            if self.material_panel.isVisible():
                self.material_panel.focus_node(node_name, switch_tab=False)
            if node_name and maya_bridge._node_exists(node_name):
                try:
                    import maya.cmds as cmds

                    if cmds.nodeType(node_name) == "place3dTexture" or maya_bridge._is_light_node(node_name):
                        with self._monitor.suppress():
                            maya_bridge.select_node_in_maya(node_name)
                except Exception:
                    pass
            elif not node_name:
                sc = view.scene()
                if not getattr(sc, "_suppress_empty_sel", False):
                    with self._monitor.suppress():
                        maya_bridge.clear_maya_selection()

    def _on_current_tab_changed(self, index: int) -> None:
        if index < 0:
            self.inspector_panel.inspect_node("")
            return
        view = self.graph_tabs.widget(index)
        if not isinstance(view, GraphView):
            return
        scene = view.scene()
        sel_nodes = [it.node_name for it in scene.selectedItems() if hasattr(it, "node_name")]
        self.inspector_panel.inspect_node(sel_nodes[-1] if sel_nodes else "")
        self._sync_toolbar_display_mode(getattr(scene, "default_display_mode", DISPLAY_CONNECTED))
        self._refresh_group_bar()

    def _current_toolbar_display_mode(self) -> int:
        if hasattr(self, "_mode_actions"):
            for m, act in self._mode_actions.items():
                if act.isChecked():
                    return m
        return DISPLAY_CONNECTED

    def _sync_toolbar_display_mode(self, mode: int) -> None:
        if hasattr(self, "_mode_actions") and mode in self._mode_actions:
            self._mode_actions[mode].setChecked(True)

    def _on_scene_display_mode_changed(self, view: GraphView, mode: int) -> None:
        if view is self.graph_tabs.currentWidget():
            self._sync_toolbar_display_mode(mode)
            self.history.set_ui_pref("display_mode", int(mode))

    def _set_display_mode(self, mode: int) -> None:
        self.graph_scene.set_nodes_display_mode(mode)
        self._sync_toolbar_display_mode(self.graph_scene.default_display_mode)

    def _on_tab_close_requested(self, index: int) -> None:
        view = self.graph_tabs.widget(index)
        if isinstance(view, GraphView):
            scene = view.scene()
            if self._solo_mgr.solo_node and self._solo_mgr.solo_node in scene.nodes:
                self._clear_solo_safe()
            scene.persist_layout_to_maya()
            self.graph_tabs.removeTab(index)
            view.deleteLater()
        if self.graph_tabs.count() == 0:
            self._tab_counter = 0
            self.add_new_tab("Untitled 1", switch_to=True)
        self._refresh_group_bar()

    def _on_tab_double_clicked(self, index: int) -> None:
        if index < 0:
            self.add_new_tab()
            return
        cur = self.graph_tabs.tabText(index)
        new_name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename Tab", "Tab title:", QtWidgets.QLineEdit.Normal, cur
        )
        if ok and new_name.strip():
            view = self.graph_tabs.widget(index)
            if isinstance(view, GraphView):
                view._custom_tab_title = True  # type: ignore[attr-defined]
            self.graph_tabs.setTabText(index, new_name.strip())
            self.graph_tabs.setTabToolTip(index, new_name.strip())
            self._refresh_group_bar()

    def _build_toolbar(self) -> None:
        tb = QtWidgets.QToolBar("StormShade Actions", self)
        tb.setMovable(False)
        tb.setIconSize(QtCore.QSize(18, 18))
        tb.setToolButtonStyle(QtCore.Qt.ToolButtonIconOnly)
        self.addToolBar(QtCore.Qt.TopToolBarArea, tb)

        self._new_mat_btn = QtWidgets.QToolButton()
        self._new_mat_btn.setIcon(icons.get_icon("material_add"))
        self._new_mat_btn.setText("Material")
        self._new_mat_btn.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self._new_mat_btn.setPopupMode(QtWidgets.QToolButton.MenuButtonPopup)
        self._new_mat_btn.setStyleSheet(
            "QToolButton { background-color: #3A3D42; color: #F0F2F5; border: 1px solid #52565E; "
            "border-radius: 4px; padding: 3px 8px; font-weight: 600; }"
            "QToolButton:hover { background-color: #4A4E56; border-color: #6E737D; }"
            "QToolButton::menu-button { border-left: 1px solid #52565E; width: 16px; }"
        )
        self._new_mat_btn.setToolTip("Create default shader for active renderer (dropdown for Redshift / Arnold / V-Ray / Maya)")
        self._new_mat_btn.clicked.connect(lambda: self.create_new_material(None))

        mat_menu = QtWidgets.QMenu(self._new_mat_btn)
        for node_type, label in maya_bridge.get_available_material_presets():
            act = QAction(label, mat_menu)
            act.triggered.connect(lambda _=False, nt=node_type: self.create_new_material(nt))
            mat_menu.addAction(act)
        self._new_mat_btn.setMenu(mat_menu)
        tb.addWidget(self._new_mat_btn)

        tb.addSeparator()

        act_graph_sel = QAction(icons.get_icon("graph_sel"), "Graph Sel", self)
        act_graph_sel.setToolTip("Graph Selected (Inputs + SG): Show upstream network of selected materials/objects")
        act_graph_sel.triggered.connect(self.graph_from_selection)
        tb.addAction(act_graph_sel)

        act_graph_inout = QAction(icons.get_icon("graph_inout"), "Graph In+Out", self)
        act_graph_inout.setToolTip(
            "Graph All Connections (Upstream + Downstream): Include downstream shaders, RedshiftSprite, Blender, ShadingEngine, etc."
        )
        act_graph_inout.triggered.connect(self.graph_all_from_selection)
        tb.addAction(act_graph_inout)

        act_add_sel = QAction(icons.get_icon("add_sel"), "Add Sel", self)
        act_add_sel.setToolTip("Add selected sidebar materials/nodes or Maya selection to current graph")
        act_add_sel.triggered.connect(self.append_from_selection)
        tb.addAction(act_add_sel)

        tb.addSeparator()

        act_tab = QAction(icons.get_icon("tab_search"), "Tab Search", self)
        act_tab.setToolTip("Quick Node Search & History (Tab)")
        act_tab.triggered.connect(self._open_center_tab_search)
        tb.addAction(act_tab)

        act_layout = QAction(icons.get_icon("layout"), "Layout", self)
        act_layout.setToolTip("Auto Layout Graph (L)")
        act_layout.triggered.connect(self._auto_layout_and_frame)
        tb.addAction(act_layout)

        act_frame = QAction(icons.get_icon("frame"), "Frame", self)
        act_frame.setToolTip("Frame All / Selected (F / A)")
        act_frame.triggered.connect(lambda: self.graph_view.frame_all_or_selected())
        tb.addAction(act_frame)

        act_bd = QAction(icons.get_icon("backdrop"), "Backdrop", self)
        act_bd.setToolTip("Create Backdrop Around Selection (Shift+B)")
        act_bd.triggered.connect(lambda: self.graph_scene.create_backdrop_from_selection())
        tb.addAction(act_bd)

        act_remove_sel = QAction(icons.get_icon("remove_sel"), "Remove Sel", self)
        act_remove_sel.setToolTip("Remove Selected Nodes from Graph (keeps nodes in Maya scene)")
        act_remove_sel.triggered.connect(self._remove_selected_from_graph)
        tb.addAction(act_remove_sel)

        act_clear = QAction(icons.get_icon("clear"), "Clear", self)
        act_clear.setToolTip("Clear Current Graph")
        act_clear.triggered.connect(self._clear_canvas_and_solo)
        tb.addAction(act_clear)

        spacer = QtWidgets.QWidget()
        spacer.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Preferred)
        tb.addWidget(spacer)

        saved_mode = self.history.get_ui_pref("display_mode", DISPLAY_CONNECTED)
        if saved_mode not in (DISPLAY_COMPACT, DISPLAY_CONNECTED, DISPLAY_FULL):
            saved_mode = DISPLAY_CONNECTED
        saved_lanes = bool(self.history.get_ui_pref("lanes", True))
        saved_p2d = bool(self.history.get_ui_pref("show_place2d", True))
        saved_mats = bool(self.history.get_ui_pref("show_materials", True))
        saved_insp = bool(self.history.get_ui_pref("show_inspector", True))

        QActionGroup = QtGui.QActionGroup if hasattr(QtGui, "QActionGroup") else QtWidgets.QActionGroup
        self._mode_group = QActionGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_actions: dict[int, QAction] = {}
        for mode_id, icon_name, label, tip in (
            (DISPLAY_COMPACT, "mode_1", "Compact (1)", "Compact Mode (1): Header only"),
            (DISPLAY_CONNECTED, "mode_2", "Connected (2)", "Connected Mode (2): Connected ports only (Default)"),
            (DISPLAY_FULL, "mode_3", "Full (3)", "Full Mode (3): All smart ports"),
        ):
            act = QAction(icons.get_icon(icon_name), label, self)
            act.setCheckable(True)
            act.setChecked(mode_id == saved_mode)
            act.setToolTip(tip)
            act.triggered.connect(lambda _=False, m=mode_id: self._set_display_mode(m))
            self._mode_group.addAction(act)
            self._mode_actions[mode_id] = act
            tb.addAction(act)

        tb.addSeparator()

        self._act_solo = QAction(icons.get_icon("solo"), "Solo (S)", self)
        self._act_solo.setCheckable(True)
        self._act_solo.setChecked(False)
        self._act_solo.setToolTip("Solo / isolate selected texture or utility node on assigned geometry (S)")
        self._act_solo.triggered.connect(self._on_toolbar_solo_clicked)
        tb.addAction(self._act_solo)
        solo_btn = tb.widgetForAction(self._act_solo)
        if solo_btn is not None:
            solo_btn.setObjectName("SoloBtn")

        self._act_toggle_lanes = QAction(icons.get_icon("lanes"), "Lanes", self)
        self._act_toggle_lanes.setCheckable(True)
        self._act_toggle_lanes.setChecked(saved_lanes)
        self._act_toggle_lanes.setToolTip("Toggle organized lane-routed wires vs curved Bezier wires")
        self._act_toggle_lanes.toggled.connect(self._on_lanes_toggled)
        tb.addAction(self._act_toggle_lanes)

        self._act_toggle_p2d = QAction(icons.get_icon("place2d"), "Place2D", self)
        self._act_toggle_p2d.setCheckable(True)
        self._act_toggle_p2d.setChecked(saved_p2d)
        self._act_toggle_p2d.setToolTip("Show / hide place2dTexture nodes")
        self._act_toggle_p2d.toggled.connect(self._on_place2d_toggled)
        tb.addAction(self._act_toggle_p2d)

        tb.addSeparator()

        self._act_toggle_mats = QAction(icons.get_icon("panel_left"), "Materials", self)
        self._act_toggle_mats.setCheckable(True)
        self._act_toggle_mats.setChecked(saved_mats)
        self._act_toggle_mats.setToolTip("Show / hide Scene Materials panel")
        self._act_toggle_mats.toggled.connect(self._on_materials_toggled)
        tb.addAction(self._act_toggle_mats)

        self._act_toggle_insp = QAction(icons.get_icon("panel_right"), "Inspector", self)
        self._act_toggle_insp.setCheckable(True)
        self._act_toggle_insp.setChecked(saved_insp)
        self._act_toggle_insp.setToolTip("Show / hide Attribute Inspector panel")
        self._act_toggle_insp.toggled.connect(self._on_inspector_toggled)
        tb.addAction(self._act_toggle_insp)

    def _build_central_layout(self) -> None:
        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, self)
        splitter.setHandleWidth(3)
        splitter.setChildrenCollapsible(False)

        self.material_panel.setMinimumWidth(200)
        self.material_panel.setMaximumWidth(420)
        self.inspector_panel.setMinimumWidth(240)
        self.inspector_panel.setMaximumWidth(560)

        splitter.addWidget(self.material_panel)
        splitter.addWidget(self._graph_container)
        splitter.addWidget(self.inspector_panel)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setCollapsible(2, False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        saved_sizes = self.history.get_ui_pref("splitter_sizes")
        if (
            isinstance(saved_sizes, (list, tuple))
            and len(saved_sizes) == 3
            and all(isinstance(x, (int, float)) and x >= 0 for x in saved_sizes)
            and sum(saved_sizes) > 100
        ):
            s0, s1, s2 = (int(x) for x in saved_sizes)
            if 0 < s0 < 200:
                s0 = 220
            splitter.setSizes([s0, s1, s2])
        else:
            splitter.setSizes([220, 760, 360])
        self._splitter = splitter

        self.material_panel.setVisible(self._act_toggle_mats.isChecked())
        self.inspector_panel.setVisible(self._act_toggle_insp.isChecked())

        self.setCentralWidget(splitter)

    def _bind_toggle_pair(self, menu_act: QAction, toolbar_act: QAction) -> None:
        menu_act.setCheckable(True)
        menu_act.setChecked(toolbar_act.isChecked())
        menu_act.toggled.connect(toolbar_act.setChecked)

        def sync_to_menu(checked: bool) -> None:
            menu_act.blockSignals(True)
            menu_act.setChecked(checked)
            menu_act.blockSignals(False)

        toolbar_act.toggled.connect(sync_to_menu)

    def _build_menu_bar(self) -> None:
        mb = self.menuBar()

        # 1. File
        m_file = mb.addMenu("File")
        m_file.addAction("Import...").triggered.connect(self._menu_import)
        m_file.addAction("Export Selected Network...").triggered.connect(self._menu_export_selected)
        m_file.addSeparator()
        m_file.addAction("Save Graph Layout to Scene").triggered.connect(self._menu_save_layout)
        m_file.addAction("Refresh Scene && Materials").triggered.connect(self._menu_refresh_scene)
        m_file.addSeparator()
        m_file.addAction("Close StormShade").triggered.connect(self._close_workspace)

        # 2. Edit
        m_edit = mb.addMenu("Edit")
        m_edit.addAction("Undo\tCtrl+Z").triggered.connect(self._menu_undo)
        m_edit.addAction("Redo\tCtrl+Shift+Z").triggered.connect(self._menu_redo)
        m_edit.addSeparator()
        m_edit.addAction("Copy\tCtrl+C").triggered.connect(lambda: self.graph_scene.copy_selected())
        m_edit.addAction("Paste\tCtrl+V").triggered.connect(lambda: self.graph_scene.paste_clipboard())

        m_dup = m_edit.addMenu("Duplicate")
        m_dup.addAction("Shading Network (Upstream)").triggered.connect(self._menu_duplicate_network)
        m_dup.addAction("Selected Nodes Only\tCtrl+D").triggered.connect(lambda: self.graph_scene.duplicate_selected())

        m_edit.addSeparator()
        m_edit.addAction("Assign Material To Selection").triggered.connect(self._menu_assign_material)
        m_edit.addAction("Select Objects With Material").triggered.connect(self._menu_select_objects_with_material)
        m_edit.addSeparator()
        m_edit.addAction("Rename Selected Node...").triggered.connect(self._menu_rename_selected_node)
        m_edit.addAction("Delete Selected\tDel").triggered.connect(lambda: self.graph_scene.delete_selected())
        m_edit.addAction("Delete Unused Nodes").triggered.connect(self._menu_delete_unused)
        m_edit.addAction("Delete Duplicate Shading Networks").triggered.connect(self._menu_delete_duplicate_networks)

        # 3. View
        m_view = mb.addMenu("View")
        m_view.addAction("Find Node in Graph...\tCtrl+F").triggered.connect(lambda: self.graph_view.open_find_bar())
        m_view.addSeparator()
        m_view.addAction("Frame All\tA").triggered.connect(lambda: self.graph_view.frame_all())
        m_view.addAction("Frame Selected\tF").triggered.connect(lambda: self.graph_view.frame_all_or_selected())
        m_view.addAction("Reset Zoom (100%)").triggered.connect(lambda: self.graph_view.reset_zoom())
        m_view.addSeparator()
        m_view.addAction("Display Mode: 1 - Compact\t1").triggered.connect(
            lambda: self._set_display_mode(DISPLAY_COMPACT)
        )
        m_view.addAction("Display Mode: 2 - Connected Only\t2").triggered.connect(
            lambda: self._set_display_mode(DISPLAY_CONNECTED)
        )
        m_view.addAction("Display Mode: 3 - Full Ports\t3").triggered.connect(
            lambda: self._set_display_mode(DISPLAY_FULL)
        )
        m_view.addSeparator()
        act_v_lanes = QAction("Organized Lane Wires", m_view)
        self._bind_toggle_pair(act_v_lanes, self._act_toggle_lanes)
        m_view.addAction(act_v_lanes)
        act_v_p2d = QAction("Show place2dTexture Nodes", m_view)
        self._bind_toggle_pair(act_v_p2d, self._act_toggle_p2d)
        m_view.addAction(act_v_p2d)

        # 4. Create
        m_create = mb.addMenu("Create")
        m_create.addAction("Quick Tab Search...\tTab").triggered.connect(self._open_center_tab_search)
        m_create.addSeparator()

        m_mats = m_create.addMenu("Materials")
        for node_type, label in maya_bridge.get_available_material_presets():
            act = QAction(label, m_mats)
            act.triggered.connect(lambda _=False, nt=node_type: self.create_new_material(nt))
            m_mats.addAction(act)

        m_tex = m_create.addMenu("Textures")
        for ntype in (
            "file",
            "ramp",
            "checker",
            "noise",
            "fractal",
            "RedshiftNormalMap",
            "RedshiftMaxonNoise",
            "RedshiftTriPlanar",
            "RedshiftCurvature",
            "RedshiftAmbientOcclusion",
            "aiImage",
            "aiNoise",
        ):
            entry = self.catalog.get_entry(ntype)
            if entry is not None:
                act = QAction(f"{entry.label}  ({ntype})", m_tex)
                act.triggered.connect(lambda _=False, nt=ntype: self._create_node_at_center(nt))
                m_tex.addAction(act)

        m_util = m_create.addMenu("Utilities")
        for ntype in (
            "place2dTexture",
            "samplerInfo",
            "remapValue",
            "remapHsv",
            "reverse",
            "multiplyDivide",
            "clamp",
            "blendColors",
            "layeredTexture",
            "bump2d",
            "RedshiftBumpMap",
            "RedshiftBumpBlender",
            "RedshiftColorCorrection",
            "RedshiftColorLayer",
            "RedshiftMaterialBlender",
            "RedshiftRamp",
            "RedshiftUserDataColor",
            "aiBump2d",
            "aiColorCorrect",
            "aiLayerShader",
        ):
            entry = self.catalog.get_entry(ntype)
            if entry is not None:
                act = QAction(f"{entry.label}  ({ntype})", m_util)
                act.triggered.connect(lambda _=False, nt=ntype: self._create_node_at_center(nt))
                m_util.addAction(act)

        m_create.addSeparator()
        m_create.addAction("Backdrop\tShift+B").triggered.connect(lambda: self.graph_scene.create_backdrop_from_selection())

        # 5. Tabs
        m_tabs = mb.addMenu("Tabs")
        m_tabs.addAction("Create New Tab\tCtrl+T").triggered.connect(lambda: self.add_new_tab())
        m_tabs.addAction("Duplicate Current Tab").triggered.connect(self._menu_duplicate_tab)
        m_tabs.addAction("Rename Current Tab...").triggered.connect(
            lambda: self._on_tab_double_clicked(self.graph_tabs.currentIndex())
        )
        m_tabs.addAction("Close Current Tab\tCtrl+W").triggered.connect(
            lambda: self._on_tab_close_requested(self.graph_tabs.currentIndex())
        )
        m_tabs.addAction("Close Other Tabs").triggered.connect(self._menu_close_other_tabs)
        m_tabs.addSeparator()
        m_tabs.addAction("Move Tab Left").triggered.connect(lambda: self._menu_move_tab(-1))
        m_tabs.addAction("Move Tab Right").triggered.connect(lambda: self._menu_move_tab(1))

        # 6. Graph
        m_graph = mb.addMenu("Graph")
        m_graph.addAction("Input and Output Connections").triggered.connect(
            lambda: self._menu_graph_connections(True, True)
        )
        m_graph.addAction("Input Connections").triggered.connect(
            lambda: self._menu_graph_connections(True, False)
        )
        m_graph.addAction("Output Connections").triggered.connect(
            lambda: self._menu_graph_connections(False, True)
        )
        m_graph.addAction("Add Selected to Graph").triggered.connect(self.append_from_selection)
        m_graph.addSeparator()
        m_graph.addAction("Rearrange Graph\tL").triggered.connect(self._auto_layout_and_frame)
        m_graph.addAction("Remove Selected from Graph").triggered.connect(self._remove_selected_from_graph)
        m_graph.addAction("Clear Graph").triggered.connect(self._clear_canvas_and_solo)
        m_graph.addSeparator()
        m_graph.addAction("Solo / Isolate Selected Node\tS").triggered.connect(self._menu_solo_selected)
        m_graph.addAction("Clear Solo").triggered.connect(self._menu_clear_solo)

        # 7. Window
        m_win = mb.addMenu("Window")
        act_w_mats = QAction("Materials Panel", m_win)
        self._bind_toggle_pair(act_w_mats, self._act_toggle_mats)
        m_win.addAction(act_w_mats)
        act_w_insp = QAction("Inspector Panel", m_win)
        self._bind_toggle_pair(act_w_insp, self._act_toggle_insp)
        m_win.addAction(act_w_insp)
        m_win.addSeparator()
        m_win.addAction("Maya Attribute Editor").triggered.connect(self._menu_open_maya_ae)
        m_win.addAction("Maya Node Editor").triggered.connect(lambda: self._eval_maya_mel("NodeEditorWindow;"))
        m_win.addAction("Render View").triggered.connect(self._menu_open_render_view)
        m_win.addAction("Native Maya Hypershade").triggered.connect(lambda: self._eval_maya_mel("HypershadeWindow;"))
        m_win.addSeparator()
        m_dock = m_win.addMenu("Dock Position")
        m_dock.addAction("Dock Left Tabs (Outliner / Hypershade)").triggered.connect(lambda: dock_workspace("left"))
        m_dock.addAction("Dock Right Tabs (Attribute Editor)").triggered.connect(lambda: dock_workspace("right"))
        m_dock.addAction("Dock Bottom").triggered.connect(lambda: dock_workspace("bottom"))
        m_dock.addSeparator()
        m_dock.addAction("Float Window").triggered.connect(lambda: dock_workspace("float"))
        m_win.addAction("Reset Panel Layout").triggered.connect(self._menu_reset_panel_layout)

        # 8. Options
        m_opt = mb.addMenu("Options")
        act_o_lanes = QAction("Organized Lane Wires", m_opt)
        self._bind_toggle_pair(act_o_lanes, self._act_toggle_lanes)
        m_opt.addAction(act_o_lanes)
        act_o_p2d = QAction("Show place2dTexture Nodes", m_opt)
        self._bind_toggle_pair(act_o_p2d, self._act_toggle_p2d)
        m_opt.addAction(act_o_p2d)

        m_lod = m_opt.addMenu("Property Zoom Threshold")
        QActionGroup = QtGui.QActionGroup if hasattr(QtGui, "QActionGroup") else QtWidgets.QActionGroup
        self._lod_group = QActionGroup(self)
        self._lod_group.setExclusive(True)
        self._lod_actions: dict[float, QAction] = {}
        cur_lod = float(self.history.get_ui_pref("property_lod_threshold", 0.45) or 0.45)
        for val, lbl in (
            (0.15, "Always Show (0.15×)"),
            (0.30, "0.30×"),
            (0.45, "0.45× (Default)"),
            (0.65, "0.65×"),
            (0.85, "0.85×"),
        ):
            act = QAction(lbl, m_lod)
            act.setCheckable(True)
            act.setChecked(abs(cur_lod - val) < 0.01)
            act.triggered.connect(lambda _=False, t=val: self._set_property_lod_threshold(t))
            self._lod_group.addAction(act)
            self._lod_actions[val] = act
            m_lod.addAction(act)
        m_lod.addSeparator()
        self._act_lod_custom = QAction("Custom...", m_lod)
        self._act_lod_custom.setCheckable(True)
        self._act_lod_custom.setChecked(all(abs(cur_lod - k) >= 0.01 for k in self._lod_actions))
        self._act_lod_custom.triggered.connect(self._prompt_custom_property_lod_threshold)
        self._lod_group.addAction(self._act_lod_custom)
        m_lod.addAction(self._act_lod_custom)

        m_opt.addSeparator()
        m_opt.addAction("Clear Texture Thumbnail Cache").triggered.connect(self._menu_clear_tex_cache)
        m_opt.addAction("Clear Tab Search History").triggered.connect(self._menu_clear_history)
        m_opt.addSeparator()
        m_opt.addAction("Reload StormShade").triggered.connect(self._menu_reload_novashade)

        # 9. Help
        m_help = mb.addMenu("Help")
        self._help_menu_action = m_help.menuAction()
        m_help.addAction("Keyboard Shortcuts && Guide...").triggered.connect(self._menu_show_shortcuts)
        m_help.addSeparator()
        self._act_check_updates = m_help.addAction("Check for Updates...")
        self._act_check_updates.triggered.connect(self._menu_check_updates)
        m_help.addAction("Donate via PayPal...").triggered.connect(self._menu_show_donate)
        m_help.addSeparator()
        m_help.addAction("About StormShade...").triggered.connect(self._menu_show_about)

        # Unread-style red dot badge on the Help menu when a new update is available
        self._help_update_dot = QtWidgets.QLabel(mb)
        self._help_update_dot.setFixedSize(9, 9)
        self._help_update_dot.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)
        self._help_update_dot.setStyleSheet(
            "background-color: #FF4D4F; border: 1.5px solid #2B2B2B; border-radius: 4px;"
        )
        self._help_update_dot.hide()
        self._update_dot_icon = self._make_update_dot_icon()

    def _active_graph_seeds(self) -> list[str]:
        sel_graph = [it.node_name for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
        if sel_graph:
            return sel_graph
        sel_maya = maya_bridge.get_materials_from_selection()
        if sel_maya:
            return sel_maya
        return self.material_panel.selected_materials()

    def _create_node_at_center(self, node_type: str) -> None:
        view = self.graph_view
        center = view.viewport().rect().center()
        scene_pos = view.mapToScene(center)
        self.graph_scene.add_node_at(node_type, scene_pos)

    def _set_all_nodes_collapsed(self, collapsed: bool) -> None:
        mode = DISPLAY_COMPACT if collapsed else DISPLAY_FULL
        self.graph_scene.set_nodes_display_mode(mode, list(self.graph_scene.nodes.values()))
        self._sync_toolbar_display_mode(mode)

    def _menu_import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Import Shading Network",
            "",
            "Maya Files (*.ma *.mb);;3D Files (*.fbx *.obj);;All Files (*.*)",
        )
        if not path:
            return
        with self._monitor.suppress():
            created = maya_bridge.import_shader_file(path)
        self.material_panel.refresh()
        self.set_status(f"Imported {len(created)} node(s)" if created else "Import cancelled or empty")

    def _menu_export_selected(self) -> None:
        seeds = self._active_graph_seeds()
        if not seeds:
            self.set_status("Select a node or material to export")
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Export Selected Network",
            f"{seeds[0]}.ma",
            "Maya ASCII (*.ma);;Maya Binary (*.mb)",
        )
        if not path:
            return
        ok = maya_bridge.export_selected_network(seeds, path)
        self.set_status(f"Exported network to {path}" if ok else "Export failed")

    def _menu_save_layout(self) -> None:
        for view in self.iter_graph_views():
            view.scene().persist_layout_to_maya()  # type: ignore[union-attr]
        self.set_status("Saved StormShade graph layout to Maya scene")

    def _menu_refresh_scene(self) -> None:
        self.material_panel.refresh()
        self.graph_scene.refresh_from_scene()
        self.set_status("Refreshed materials and graph")

    def _sync_after_undo_redo(self) -> None:
        cur_node = self.inspector_panel._current_node
        self.material_panel.refresh()
        for view in self.iter_graph_views():
            sc = view.scene()
            if getattr(sc, "active_group_id", ""):
                sc.refresh_from_scene()  # type: ignore[union-attr]
        if cur_node and maya_bridge._node_exists(cur_node):
            self.inspector_panel.inspect_node(cur_node, force=True)
        elif cur_node:
            self.inspector_panel.inspect_node("", force=True)

    def _on_shortcut_undo(self) -> None:
        fw = QtWidgets.QApplication.focusWidget()
        if isinstance(fw, QtWidgets.QLineEdit) and fw.isUndoAvailable():
            fw.undo()
            return
        self._menu_undo()

    def _on_shortcut_redo(self) -> None:
        fw = QtWidgets.QApplication.focusWidget()
        if isinstance(fw, QtWidgets.QLineEdit) and fw.isRedoAvailable():
            fw.redo()
            return
        self._menu_redo()

    def _push_group_undo(self) -> None:
        self._group_undo_stack.append((self.group_store.to_dict(), str(self._active_group_id or "")))
        if len(self._group_undo_stack) > 30:
            self._group_undo_stack = self._group_undo_stack[-30:]
        self._group_redo_stack.clear()
        self._last_undo_domain = "group"

    def _restore_group_snapshot(self, snap: tuple[dict[str, object], str]) -> None:
        data, gid = snap
        self.group_store.load_dict(data)  # type: ignore[arg-type]
        self._save_groups_and_sync_panel()
        target_gid = gid if (gid and self.group_store.get(gid) is not None) else ""
        self._active_group_id = target_gid
        if target_gid:
            self._open_group(target_gid)
        else:
            self._go_root()

    def _menu_undo(self) -> None:
        if self._last_undo_domain == "group" and self._group_undo_stack:
            self._group_redo_stack.append((self.group_store.to_dict(), str(self._active_group_id or "")))
            snap = self._group_undo_stack.pop()
            self._restore_group_snapshot(snap)
            if not self._group_undo_stack and not self._group_redo_stack:
                self._last_undo_domain = "maya"
            self.set_status("Undo Group action")
            return

        import maya.cmds as cmds

        undo_name = ""
        try:
            undo_name = cmds.undoInfo(q=True, undoName=True) or ""
        except Exception:
            undo_name = ""
        if not undo_name:
            if self._group_undo_stack:
                self._group_redo_stack.append((self.group_store.to_dict(), str(self._active_group_id or "")))
                snap = self._group_undo_stack.pop()
                self._restore_group_snapshot(snap)
                self.set_status("Undo Group action")
                return
            self.set_status("Nothing to undo")
            return
        with self._monitor.suppress():
            try:
                cmds.undo()
            except Exception as exc:
                self.set_status(f"Undo failed: {exc}")
                return
        self._sync_after_undo_redo()
        self.set_status(f"Undo: {undo_name}")

    def _menu_redo(self) -> None:
        if self._group_redo_stack and self._last_undo_domain == "group":
            self._group_undo_stack.append((self.group_store.to_dict(), str(self._active_group_id or "")))
            snap = self._group_redo_stack.pop()
            self._restore_group_snapshot(snap)
            self.set_status("Redo Group action")
            return

        import maya.cmds as cmds

        redo_name = ""
        try:
            redo_name = cmds.undoInfo(q=True, redoName=True) or ""
        except Exception:
            redo_name = ""
        if not redo_name:
            self.set_status("Nothing to redo")
            return
        with self._monitor.suppress():
            try:
                cmds.redo()
            except Exception as exc:
                self.set_status(f"Redo failed: {exc}")
                return
        self._sync_after_undo_redo()
        self.set_status(f"Redo: {redo_name}")

    def _menu_duplicate_network(self) -> None:
        seeds = self._active_graph_seeds()
        if not seeds:
            self.set_status("Select a material to duplicate its network")
            return
        with self._monitor.suppress():
            new_mat = maya_bridge.duplicate_material(seeds[0])
        self.material_panel.refresh()
        if new_mat:
            self.append_network_to_current_graph(new_mat)
            self.set_status(f"Duplicated shading network -> {new_mat} (added to graph)")

    def _menu_assign_material(self) -> None:
        seeds = self._active_graph_seeds()
        if not seeds:
            self.set_status("Select a material in the graph or Materials panel first")
            return
        if maya_bridge.assign_material_to_selection(seeds[0]):
            self.set_status(f"Assigned {seeds[0]} to Maya selection")
        else:
            self.set_status("Select geometry in Maya viewport first")

    def _menu_select_objects_with_material(self) -> None:
        seeds = self._active_graph_seeds()
        if not seeds:
            self.set_status("Select a material first")
            return
        count = maya_bridge.select_objects_with_material(seeds[0])
        self.set_status(f"Selected {count} object(s) assigned to {seeds[0]}")

    def _menu_rename_selected_node(self) -> None:
        sel = [it for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
        if not sel:
            self.set_status("Select a node in the graph to rename")
            return
        self.graph_scene.request_rename_node(sel[0])

    def _menu_delete_unused(self) -> None:
        with self._monitor.suppress():
            count = maya_bridge.delete_unused_materials()
        self.material_panel.refresh()
        self.graph_scene.refresh_from_scene()
        self.set_status(f"Deleted {count} unused material(s)")

    def _menu_delete_duplicate_networks(self) -> None:
        with self._monitor.suppress():
            count = maya_bridge.delete_duplicate_shading_networks(selected_only=False)
        self.material_panel.refresh()
        for view in self.iter_graph_views():
            view.scene().refresh_from_scene()  # type: ignore[union-attr]
        self.set_status(f"Deleted {count} duplicate shading network(s)")

    def _menu_duplicate_tab(self) -> None:
        cur_idx = self.graph_tabs.currentIndex()
        cur_title = self.graph_tabs.tabText(cur_idx) if cur_idx >= 0 else "Tab"
        seeds = list(self.graph_scene.nodes.keys())
        self.add_new_tab(f"{cur_title} Copy", switch_to=True)
        if seeds:
            self.graph_scene.load_network(seeds, append=False)
            self.graph_view.frame_all()

    def _menu_close_other_tabs(self) -> None:
        cur_w = self.graph_tabs.currentWidget()
        for i in range(self.graph_tabs.count() - 1, -1, -1):
            if self.graph_tabs.widget(i) is not cur_w:
                self._on_tab_close_requested(i)

    def _menu_move_tab(self, delta: int) -> None:
        cur = self.graph_tabs.currentIndex()
        target = cur + delta
        if 0 <= cur < self.graph_tabs.count() and 0 <= target < self.graph_tabs.count():
            self.graph_tabs.tabBar().moveTab(cur, target)

    def _menu_graph_connections(self, include_upstream: bool, include_downstream: bool) -> None:
        seeds = self._active_graph_seeds()
        if not seeds:
            self.set_status("Select a node or material to graph")
            return
        self._clear_solo_safe()
        self.graph_scene.load_network(
            seeds,
            append=False,
            include_upstream=include_upstream,
            include_downstream=include_downstream,
            full_downstream=bool(include_downstream),
        )
        self.graph_view.frame_all()
        for s in seeds:
            if s in self.graph_scene.nodes:
                self.graph_scene.nodes[s].setSelected(True)

    def _menu_solo_selected(self) -> None:
        sel = [it.node_name for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
        if sel:
            self.toggle_solo_node(sel[0])
        else:
            self.set_status("Select a node in the graph to Solo (S)")

    def _menu_clear_solo(self) -> None:
        self._clear_solo_safe()
        self.set_status("Solo cleared")

    def _menu_open_maya_ae(self) -> None:
        target = self.inspector_panel._current_node
        if not target:
            seeds = self._active_graph_seeds()
            target = seeds[0] if seeds else ""
        if target:
            maya_bridge.open_in_maya_attribute_editor(target)
        else:
            self._eval_maya_mel("ShowAttributeEditorOrChannelBox;")

    def _menu_open_render_view(self) -> None:
        renderer = (maya_bridge.get_active_renderer() or "").lower()
        if "redshift" in renderer:
            if self._eval_maya_mel("redshiftRenderView;"):
                return
        self._eval_maya_mel("RenderViewWindow;")

    def _eval_maya_mel(self, cmd: str) -> bool:
        import maya.mel as mel

        try:
            mel.eval(cmd)
            return True
        except Exception:
            return False

    def _menu_reset_panel_layout(self) -> None:
        self._act_toggle_mats.setChecked(True)
        self._act_toggle_insp.setChecked(True)
        if hasattr(self, "_splitter"):
            self._splitter.setSizes([220, 760, 360])
        self.set_status("Reset panel layout")

    def _menu_clear_tex_cache(self) -> None:
        graph_items._PIXMAP_CACHE.clear()
        evict_texture_cache("")
        for view in self.iter_graph_views():
            for item in view.scene().nodes.values():  # type: ignore[union-attr]
                item.refresh_thumbnail(force_reload=True)
        if self.inspector_panel._current_node:
            self.inspector_panel.inspect_node(self.inspector_panel._current_node, force=True)
        self.set_status("Cleared texture thumbnail cache")

    def _menu_clear_history(self) -> None:
        self.history._recent.clear()
        self.history.save()
        self.set_status("Cleared Tab Search recent history")

    def _close_workspace(self) -> None:
        try:
            import maya.cmds as cmds

            if cmds.workspaceControl(WORKSPACE_CONTROL_NAME, q=True, exists=True):
                cmds.deleteUI(WORKSPACE_CONTROL_NAME, control=True)
                return
        except Exception:
            pass
        self.close()

    def _menu_reload_novashade(self) -> None:
        import novashade

        QtCore.QTimer.singleShot(0, lambda: novashade.launch(reload_modules=True))

    def _menu_show_shortcuts(self) -> None:
        QtWidgets.QMessageBox.information(
            self,
            "StormShade Shortcuts & Guide",
            "Canvas Navigation & Editing:\n"
            "• Click any Port — Sticky wire follows cursor, snaps to compatible ports\n"
            "• Click Empty Space / Esc / RMB — Cancel active wire\n"
            "• Header Side Dots (Other) — Browse & wire hidden attributes\n"
            "• [+] / [-] on Color/Vector Ports — Expand R/G/B/UV channels\n"
            "• MMB Drag Node / Material -> Inspector Row — Quick-connect to attribute\n"
            "• Tab — Quick Search & History (also auto-connects while wiring)\n"
            "• Ctrl+F — Find & Jump to Node in Graph\n"
            "• MMB Drag / Alt + LMB — Pan\n"
            "• Wheel / Alt + RMB — Zoom\n"
            "• A / F — Frame All / Frame Selected\n"
            "• L — Auto Layout Graph\n"
            "• S — Solo / Preview Selected Node\n"
            "• Ctrl+RMB Drag — Cut Wires\n"
            "• Ctrl+Z / Ctrl+Shift+Z (or Ctrl+Y) — Undo / Redo\n"
            "• Ctrl+C / Ctrl+V / Ctrl+D — Copy / Paste / Duplicate\n"
            "• Shift+B — Create Backdrop\n"
            "• Ctrl+T / Ctrl+W — New Tab / Close Tab\n"
            "• Drag & Drop Images — Auto-create File + Place2dTexture",
        )

    def _menu_show_donate(self) -> None:
        paypal_email = "stormvn.tqd@gmail.com"
        paypal_url = "https://www.paypal.com/myaccount/transfer/homepage/pay"
        msg = QtWidgets.QMessageBox(self)
        msg.setWindowTitle("Donate via PayPal — StormShade")
        msg.setIcon(QtWidgets.QMessageBox.Information)
        msg.setTextFormat(QtCore.Qt.RichText)
        msg.setText(
            f"<b>Support StormShade Development</b><br><br>"
            f"If StormShade helps speed up your workflow, you can buy me a coffee on <b>PayPal</b>:<br>"
            f"<b>PayPal Account:</b> <code>{paypal_email}</code><br><br>"
            f"<span style='color:#9AA5B1;'>Clicking <b>Open PayPal</b> copies the email automatically and opens Send Money in your browser — just paste with <b>Ctrl+V</b>.</span>"
        )
        open_btn = msg.addButton("Open PayPal", QtWidgets.QMessageBox.AcceptRole)
        copy_btn = msg.addButton("Copy Email", QtWidgets.QMessageBox.ActionRole)
        msg.addButton("Close", QtWidgets.QMessageBox.RejectRole)
        exec_dlg = getattr(msg, "exec", None) or getattr(msg, "exec_", None)
        if callable(exec_dlg):
            exec_dlg()
        clicked = msg.clickedButton()
        if clicked is open_btn:
            cb = QtWidgets.QApplication.clipboard()
            if cb is not None:
                cb.setText(paypal_email)
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(paypal_url))
            self.set_status(f"Opened PayPal and copied email: {paypal_email}")
        elif clicked is copy_btn:
            cb = QtWidgets.QApplication.clipboard()
            if cb is not None:
                cb.setText(paypal_email)
            self.set_status(f"Copied PayPal email: {paypal_email}")

    def _menu_show_about(self) -> None:
        QtWidgets.QMessageBox.about(
            self,
            "About StormShade",
            f"<b>StormShade</b><br>"
            f"Version {__version__}<br><br>"
            f"Created by <b>Stormvn</b> with AI assistance.<br>"
            f"<i>Được tạo bởi <b>Stormvn</b> với sự giúp sức của AI.</i><br><br>"
            f"Lightweight high-FPS shading editor for Autodesk Maya.<br><br>"
            f"<b>Donate (PayPal):</b> <code>stormvn.tqd@gmail.com</code>",
        )

    def _menu_check_updates(self) -> None:
        if self._update_dialog is not None and shiboken.isValid(self._update_dialog):
            if self._pending_update_info is not None and not self._update_dialog.isVisible():
                self._update_dialog._apply_info(self._pending_update_info)
            self._update_dialog.show()
            self._update_dialog.raise_()
            self._update_dialog.activateWindow()
            return

        dlg = updater.UpdateDialog(
            current_version=__version__,
            history=self.history,
            initial_info=self._pending_update_info,
            on_updated=self._menu_reload_novashade,
            parent=self,
        )
        self._update_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _maybe_start_background_update_check(self) -> None:
        if self._cleaned_up or not shiboken.isValid(self):
            return
        if not updater.is_update_source_configured():
            return
        if not self.history.get_ui_pref("auto_check_updates", True):
            return
        last_check = float(self.history.get_ui_pref("last_update_check", 0.0) or 0.0)
        now = time.time()
        if (now - last_check) < updater.AUTO_CHECK_INTERVAL_SEC:
            return
        if self._bg_update_worker is not None and self._bg_update_worker.isRunning():
            return

        self.history.set_ui_pref("last_update_check", now)
        worker = updater.CheckUpdateWorker(__version__, self)
        worker.checked.connect(self._on_background_update_checked)
        worker.failed.connect(lambda _err: setattr(self, "_bg_update_worker", None))
        worker.finished.connect(worker.deleteLater)
        self._bg_update_worker = worker
        worker.start()

    @staticmethod
    def _make_update_dot_icon() -> QtGui.QIcon:
        pix = QtGui.QPixmap(12, 12)
        pix.fill(QtCore.Qt.transparent)
        p = QtGui.QPainter(pix)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        p.setBrush(QtGui.QColor("#FF4D4F"))
        p.setPen(QtGui.QPen(QtGui.QColor("#2B2B2B"), 1.0))
        p.drawEllipse(QtCore.QRectF(2.0, 2.0, 8.0, 8.0))
        p.end()
        return QtGui.QIcon(pix)

    def _find_help_menu_and_action(self) -> tuple[QtWidgets.QMenu | None, QAction | None]:
        for act in self.menuBar().actions():
            if shiboken.isValid(act) and act.text() == "Help":
                return act.menu(), act
        return None, None

    def _find_check_updates_action(self) -> QAction | None:
        m_help, _ = self._find_help_menu_and_action()
        if m_help is None or not shiboken.isValid(m_help):
            return None
        for act in m_help.actions():
            if shiboken.isValid(act) and act.text().startswith("Check for Updates"):
                return act
        return None

    def _position_help_update_dot(self) -> None:
        dot = getattr(self, "_help_update_dot", None)
        if dot is None or not shiboken.isValid(dot):
            return
        _m_help, act = self._find_help_menu_and_action()
        if act is None or not shiboken.isValid(act):
            return
        mb = self.menuBar()
        rect = mb.actionGeometry(act)
        if rect.isValid() and not rect.isNull():
            x = rect.right() - 7
            y = rect.top() + 3
            dot.move(max(0, x), max(0, y))
            dot.raise_()

    def _set_update_badge_visible(self, visible: bool, latest_version: str = "") -> None:
        dot = getattr(self, "_help_update_dot", None)
        if dot is not None and shiboken.isValid(dot):
            if visible:
                self._position_help_update_dot()
                dot.show()
                dot.raise_()
                if latest_version:
                    dot.setToolTip(f"Update available: v{latest_version}")
            else:
                dot.hide()
        act_upd = self._find_check_updates_action()
        if act_upd is not None and shiboken.isValid(act_upd):
            if visible and latest_version:
                act_upd.setIcon(self._update_dot_icon)
                act_upd.setText(f"Check for Updates... (v{latest_version} available)")
            else:
                act_upd.setIcon(QtGui.QIcon())
                act_upd.setText("Check for Updates...")

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_help_update_dot") and self._help_update_dot.isVisible():
            self._position_help_update_dot()

    def _on_background_update_checked(self, info: updater.UpdateInfo) -> None:
        self._bg_update_worker = None
        if self._cleaned_up or not shiboken.isValid(self):
            return
        if info.has_update:
            self._pending_update_info = info
            self._set_update_badge_visible(True, info.latest_version)
            self._update_btn.setText(f"Update v{info.latest_version}")
            self._update_btn.setToolTip(
                f"StormShade v{info.latest_version} is available — click to view changelog and update"
            )
            self._update_btn.setVisible(True)
        else:
            self._set_update_badge_visible(False)

    def _build_status_bar(self) -> None:
        sb = self.statusBar()
        renderer = maya_bridge.get_active_renderer() or "maya"
        self._status_lbl = QtWidgets.QLabel(
            f"Renderer: {renderer}  •  Tab: Search  |  Ctrl+F: Find in Graph  |  Ctrl+T: New Tab  |  Drop Images  |  S: Solo  |  Ctrl+RMB: Cut"
        )
        sb.addWidget(self._status_lbl, 1)

        self._update_btn = QtWidgets.QPushButton("")
        self._update_btn.setVisible(False)
        self._update_btn.setCursor(QtCore.Qt.PointingHandCursor)
        self._update_btn.setStyleSheet(
            "QPushButton { background-color: #2A78B8; color: #FFFFFF; border: 1px solid #4EA3E8; "
            "border-radius: 3px; padding: 1px 8px; font-size: 11px; font-weight: 600; margin: 1px 4px; }"
            "QPushButton:hover { background-color: #3688CC; }"
        )
        self._update_btn.clicked.connect(self._menu_check_updates)
        sb.addPermanentWidget(self._update_btn)

    def _connect_signals(self) -> None:
        self._add_tab_btn.clicked.connect(lambda: self.add_new_tab())
        self.graph_tabs.currentChanged.connect(self._on_current_tab_changed)
        self.graph_tabs.tabCloseRequested.connect(self._on_tab_close_requested)
        self.graph_tabs.tabBarDoubleClicked.connect(self._on_tab_double_clicked)

        sc_new_tab = QShortcut(QtGui.QKeySequence("Ctrl+T"), self)
        sc_new_tab.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_new_tab.activated.connect(lambda: self.add_new_tab())
        sc_close_tab = QShortcut(QtGui.QKeySequence("Ctrl+W"), self)
        sc_close_tab.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_close_tab.activated.connect(lambda: self._on_tab_close_requested(self.graph_tabs.currentIndex()))
        sc_find_node = QShortcut(QtGui.QKeySequence("Ctrl+F"), self)
        sc_find_node.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_find_node.activated.connect(lambda: self.graph_view.open_find_bar())
        sc_undo = QShortcut(QtGui.QKeySequence("Ctrl+Z"), self)
        sc_undo.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_undo.activated.connect(self._on_shortcut_undo)
        sc_redo = QShortcut(QtGui.QKeySequence("Ctrl+Shift+Z"), self)
        sc_redo.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_redo.activated.connect(self._on_shortcut_redo)
        sc_redo_y = QShortcut(QtGui.QKeySequence("Ctrl+Y"), self)
        sc_redo_y.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        sc_redo_y.activated.connect(self._on_shortcut_redo)

        self.material_panel.material_graph_requested.connect(self.graph_material)
        self.material_panel.material_graph_new_tab_requested.connect(
            lambda mat: self.graph_material(mat, new_tab=True)
        )
        self.material_panel.material_append_node_requested.connect(self.add_node_to_current_graph)
        self.material_panel.material_append_network_requested.connect(self.append_network_to_current_graph)
        self.material_panel.materials_graph_requested.connect(self.graph_materials)
        self.material_panel.materials_graph_full_requested.connect(
            lambda mats: self.graph_materials(mats, full_downstream=True)
        )
        self.material_panel.materials_graph_new_tab_requested.connect(
            lambda mats: self.graph_materials(mats, new_tab=True)
        )
        self.material_panel.materials_blend_requested.connect(self.blend_selected_materials)
        self.material_panel.materials_append_nodes_requested.connect(self.add_nodes_to_current_graph)
        self.material_panel.materials_append_networks_requested.connect(self.append_networks_to_current_graph)
        self.material_panel.create_material_requested.connect(self.create_new_material)
        self.material_panel.graph_selection_requested.connect(self.graph_from_selection)
        self.material_panel.group_changed.connect(self._on_mat_panel_groups_changed)
        self.material_panel.group_open_requested.connect(self._open_group)
        self.material_panel.delete_empty_groups_requested.connect(self._delete_empty_groups)
        self.material_panel.subgroup_move_requested.connect(self._move_subgroup_to_group)
        self.material_panel.status_message.connect(self.set_status)

        self.group_bar.root_clicked.connect(self._go_root)
        self.group_bar.back_clicked.connect(self._go_up_one_group)
        self.group_bar.group_clicked.connect(self._open_group)
        self.group_bar.create_group_clicked.connect(self._create_root_group)
        self.group_bar.create_subgroup_clicked.connect(
            lambda: self._create_group_from_nodes(
                [it for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
            )
        )
        self.group_bar.rename_group_requested.connect(self._rename_group_dialog)
        self.group_bar.color_group_requested.connect(self._set_group_color)
        self.group_bar.delete_group_requested.connect(self._delete_group)
        self.group_bar.ungroup_requested.connect(self._ungroup)
        self.group_bar.shade_tab_clicked.connect(lambda idx: self.graph_tabs.setCurrentIndex(idx))
        self.group_bar.shade_tab_close_requested.connect(self._on_tab_close_requested)
        self.group_bar.shade_tab_rename_requested.connect(self._on_tab_double_clicked)
        self.group_bar.add_shade_tab_clicked.connect(lambda: self.add_new_tab())

        self.inspector_panel.plug_changed.connect(self._on_inspector_plug_changed)
        self.inspector_panel.connection_changed.connect(lambda: self.graph_scene.refresh_from_scene())
        self.inspector_panel.connection_made.connect(self._on_inspector_connection_made)
        self.inspector_panel.input_disconnected.connect(self._on_inspector_input_disconnected)
        self.inspector_panel.texture_mapped.connect(self._on_inspector_texture_mapped)
        self.inspector_panel.node_renamed.connect(self._on_inspector_renamed)
        self.inspector_panel.select_node_requested.connect(self._select_and_focus_node)
        self.inspector_panel.quick_map_requested.connect(self._on_quick_map_requested)
        self.inspector_panel.status_message.connect(self.set_status)

    def set_status(self, text: str) -> None:
        self._status_lbl.setText(text)

    def _on_lanes_toggled(self, checked: bool) -> None:
        self.history.set_ui_pref("lanes", bool(checked))
        mode = "lanes" if checked else "curved"
        for view in self.iter_graph_views():
            sc = view.scene()
            sc.set_wire_routing_mode(mode)  # type: ignore[union-attr]
            if sc is self.graph_scene:
                self._rebuild_virtual_wires(sc)  # type: ignore[arg-type]

    def _on_place2d_toggled(self, checked: bool) -> None:
        self.history.set_ui_pref("show_place2d", bool(checked))
        for view in self.iter_graph_views():
            view.scene().set_hide_place2d(not checked)  # type: ignore[union-attr]

    def _on_materials_toggled(self, checked: bool) -> None:
        self.material_panel.setVisible(checked)
        self.history.set_ui_pref("show_materials", bool(checked))
        if checked and hasattr(self, "_splitter"):
            sizes = self._splitter.sizes()
            if len(sizes) == 3 and sizes[0] < 100 and sizes[1] > 320:
                self._splitter.setSizes([220, sizes[1] - 220, sizes[2]])

    def _on_inspector_toggled(self, checked: bool) -> None:
        self.inspector_panel.setVisible(checked)
        self.history.set_ui_pref("show_inspector", bool(checked))
        if checked and hasattr(self, "_splitter"):
            sizes = self._splitter.sizes()
            if len(sizes) == 3 and sizes[2] < 120 and sizes[1] > 420:
                self._splitter.setSizes([sizes[0], sizes[1] - 320, 320])

    def _open_center_tab_search(self) -> None:
        view = self.graph_view
        center = view.viewport().rect().center()
        global_pos = view.viewport().mapToGlobal(center)
        scene_pos = view.mapToScene(center)
        view.open_tab_search(global_pos, scene_pos)

    def _auto_layout_and_frame(self) -> None:
        self.graph_scene.auto_layout()
        self._realign_group_items_after_layout()
        self.graph_view.frame_all_or_selected()

    def _realign_group_items_after_layout(self) -> None:
        scene = self.graph_scene
        nodes = list(scene.nodes.values())
        gitems = list(scene.group_items.values())

        if not self._active_group_id:
            # Root level: arrange top-level Groups in a clean horizontal row
            for i, gi in enumerate(gitems):
                gi.setPos(i * 316.0, 0.0)
                gi.group.pos = [i * 316.0, 0.0]
            maya_bridge.save_groups(self.group_store.to_dict())
            return

        if nodes:
            rects = [n.sceneBoundingRect() for n in nodes]
            min_x = min(r.left() for r in rects)
            max_x = max(r.right() for r in rects)
            min_y = min(r.top() for r in rects)
            max_y = max(r.bottom() for r in rects)
            mid_y = (min_y + max_y) * 0.5
        else:
            min_x, max_x, mid_y = 0.0, 260.0, 0.0

        # Arrange collapsed child Subgroup cards neatly to the left of Maya nodes
        if gitems:
            total_h = sum(gi._card_height() for gi in gitems) + max(0, len(gitems) - 1) * 24.0
            cur_y = mid_y - total_h * 0.5
            for gi in gitems:
                gx = min_x - 350.0
                gi.setPos(gx, cur_y)
                gi.group.pos = [gx, cur_y]
                cur_y += gi._card_height() + 24.0
            min_x -= 350.0

        in_b = scene.boundary_items.get("input")
        if in_b is not None:
            ix = min_x - 290.0
            iy = mid_y - in_b._card_height() * 0.5
            in_b.setPos(ix, iy)
            in_b.group.input_pos = [ix, iy]

        out_b = scene.boundary_items.get("output")
        if out_b is not None:
            ox = max_x + 90.0
            oy = mid_y - out_b._card_height() * 0.5
            out_b.setPos(ox, oy)
            out_b.group.output_pos = [ox, oy]

        maya_bridge.save_groups(self.group_store.to_dict())
        self._rebuild_virtual_wires(scene)

    def create_new_material(self, node_type: str | None = None) -> None:
        import maya.cmds as cmds

        with self._monitor.suppress():
            mat, _ = maya_bridge.create_material_and_assign(node_type=node_type, assign_to_selection=True)
        actual_type = cmds.nodeType(mat) if cmds.objExists(mat) else (node_type or "")
        if actual_type:
            self.history.record_use(actual_type)
        self.material_panel.refresh()

        if self._active_group_id and self.group_store.get(self._active_group_id) is not None:
            # Inside a Group: append the new material right into the CURRENT Group (never wipe existing nodes!)
            self.graph_scene.load_network([mat], append=True, include_upstream=True, include_downstream=True)
            self._sync_live_nodes_into_active_group()
            self._save_groups_and_sync_panel()
            self._render_group_overlays()
            item = self.graph_scene.nodes.get(mat)
            if item is not None:
                self.graph_scene.clearSelection()
                item.setSelected(True)
                self.graph_view.centerOn(item)
                self.inspector_panel.inspect_node(mat, force=True)
            grp_name = self.group_store.get(self._active_group_id).name  # type: ignore[union-attr]
            self.set_status(f"Created {mat} inside '{grp_name}'  (Select nodes + Ctrl+G or + Sub to subgroup)")
        else:
            # At Root level: Houdini-style — automatically wrap the new material in its own top-level Group!
            grp = self.group_store.create_group(name=mat, parent_id="", node_names=[mat])
            self._save_groups_and_sync_panel()
            self._active_group_id = grp.id
            self.graph_scene.load_network([mat], append=False, include_upstream=True, include_downstream=True)
            self._sync_live_nodes_into_active_group()
            self._save_groups_and_sync_panel()
            self._refresh_group_bar()
            self._render_group_overlays()
            self.graph_view.frame_all()
            item = self.graph_scene.nodes.get(mat)
            if item is not None:
                self.graph_scene.clearSelection()
                item.setSelected(True)
                self.graph_view.centerOn(item)
                self.inspector_panel.inspect_node(mat, force=True)
            self.set_status(f"Created Group '{grp.name}' for new material {mat}")

    def create_new_redshift_material(self) -> None:
        self.create_new_material("RedshiftStandardMaterial")

    def blend_selected_materials(self, mat_names: list[str]) -> None:
        names = list(dict.fromkeys(n for n in mat_names if n))
        if len(names) < 2:
            self.set_status("Select at least 2 materials to blend")
            return
        with self._monitor.suppress():
            blender, _ = maya_bridge.blend_materials(names)
        if not blender:
            self.set_status("Could not create blender node for selected materials")
            return
        self.material_panel.refresh()
        self.graph_scene.load_network(names + [blender], append=False, full_downstream=True)
        self.graph_scene.auto_layout()
        self.graph_view.frame_all()
        if blender in self.graph_scene.nodes:
            self.graph_scene.clearSelection()
            self.graph_scene.nodes[blender].setSelected(True)
        self._set_tab_auto_title(self.graph_tabs.currentIndex(), blender)
        self.set_status(f"Blended {len(names)} materials into {blender}")

    def _clear_solo_safe(self) -> None:
        if self._solo_mgr.solo_node:
            with self._monitor.suppress():
                self._solo_mgr.clear_solo()
        for view in self.iter_graph_views():
            for item in view.scene().nodes.values():  # type: ignore[union-attr]
                item.set_solo(False)
        self._act_solo.blockSignals(True)
        self._act_solo.setChecked(False)
        self._act_solo.setText("Solo (S)")
        self._act_solo.blockSignals(False)

    def _remove_selected_from_graph(self) -> None:
        sel_names = {it.node_name for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)}
        if self._solo_mgr.solo_node and self._solo_mgr.solo_node in sel_names:
            self._clear_solo_safe()
        self.graph_scene.remove_selected_from_graph()

    def _clear_canvas_and_solo(self) -> None:
        self._clear_solo_safe()
        self.graph_scene.clear_graph()

    def _on_toolbar_solo_clicked(self, checked: bool) -> None:
        if not checked:
            self._clear_solo_safe()
            self.set_status("Solo cleared")
            return
        sel = [it.node_name for it in self.graph_scene.selectedItems() if hasattr(it, "node_name")]
        if sel:
            self.toggle_solo_node(sel[0])
        else:
            self._clear_solo_safe()
            self.set_status("Select a node in the graph to Solo (S)")

    def toggle_solo_node(self, node_name: str) -> None:
        if not node_name:
            self._clear_solo_safe()
            self.set_status("Solo cleared")
            return
        with self._monitor.suppress():
            active = self._solo_mgr.toggle_solo(node_name, list(self.graph_scene.nodes.keys()))
        for view in self.iter_graph_views():
            for name, item in view.scene().nodes.items():  # type: ignore[union-attr]
                item.set_solo(name == active)
        self._act_solo.blockSignals(True)
        self._act_solo.setChecked(bool(active))
        self._act_solo.setText(f"SOLO: {active}" if active else "Solo (S)")
        self._act_solo.blockSignals(False)
        self.set_status(f"Soloing {active}" if active else "Solo cleared (no downstream ShadingGroup or unsoloed)")

    def _find_existing_tab_for_seeds(self, names: list[str]) -> int:
        """Return tab index if an existing tab was opened for the exact same material/seed set."""
        target_key = tuple(sorted(set(names)))
        if not target_key:
            return -1
        for i in range(self.graph_tabs.count()):
            w = self.graph_tabs.widget(i)
            if not isinstance(w, GraphView):
                continue
            tab_key = getattr(w, "_tab_source_key", None)
            if tab_key == target_key:
                return i
            # Fallback for tabs restored from saved session before _tab_source_key was set
            scene = w.scene()
            seeds = getattr(scene, "_current_seeds", None) or []
            if seeds and tuple(sorted(set(seeds))) == target_key:
                return i
        return -1

    def _ensure_group_for_graph_request(
        self,
        mat_names: list[str],
        preferred_name: str = "",
        full_downstream: bool = False,
    ) -> bool:
        """Route graphed materials cleanly into Groups so Root never accumulates loose Maya nodes.

        - If any material already lives inside an existing Group/Subgroup, jump straight to it (no duplicate)
          and expand newly connected upstream/downstream nodes for ALL requested names.
        - Otherwise, if currently at Root, create a new top-level Group and dive into it.
        """
        names = [n for n in mat_names if n]
        if not names:
            return False
        # 1. Existing material -> jump to the owning Group/Subgroup (prefer active group if owned there),
        #    and pull in newly connected upstream/downstream nodes (e.g. File/TextureSampler/SG) for ALL names!
        target_gid = ""
        focus_mat = names[0]
        if self._active_group_id:
            for mat in names:
                if self.group_store.find_group_for_node(mat) == self._active_group_id:
                    target_gid = self._active_group_id
                    focus_mat = mat
                    break
        if not target_gid:
            for mat in names:
                gid = self.group_store.find_group_for_node(mat)
                if gid:
                    target_gid = gid
                    focus_mat = mat
                    break
        if target_gid:
            if target_gid != self._active_group_id or focus_mat not in self.graph_scene.nodes:
                self._open_group(target_gid)
            hidden_in_subs: set[str] = set()
            for cg in self.group_store.child_groups(target_gid):
                hidden_in_subs.update(self.group_store.all_descendant_nodes(cg.id))
            req_nodes = [
                n for n in names
                if n in self.graph_scene.nodes
                or self.group_store.find_group_for_node(n) == target_gid
                or not self.group_store.find_group_for_node(n)
            ]
            if not req_nodes:
                req_nodes = [focus_mat]
            net = maya_bridge.get_network_for_nodes(
                req_nodes,
                hide_place2d=self.graph_scene.hide_place2d,
                include_upstream=True,
                include_downstream=True,
                full_downstream=full_downstream,
            )
            extra = [
                info["name"]
                for info in net.get("nodes", [])
                if info["name"] not in self.graph_scene.nodes
                and info["name"] not in hidden_in_subs
                and (
                    not self.group_store.find_group_for_node(info["name"])
                    or self.group_store.find_group_for_node(info["name"]) == target_gid
                )
            ]
            # Also explicitly include any requested material owned by this group (or ungrouped) that isn't visible yet
            for rn in req_nodes:
                if rn not in self.graph_scene.nodes and rn not in hidden_in_subs and rn not in extra:
                    extra.append(rn)
            if extra:
                self.graph_scene.load_network(
                    req_nodes,
                    append=True,
                    include_upstream=True,
                    include_downstream=True,
                    full_downstream=full_downstream,
                )
                self._sync_live_nodes_into_active_group()
                self._save_groups_and_sync_panel()
                self._render_group_overlays()
                self.graph_view.frame_all()
            if len(names) > 1:
                self.graph_scene.clearSelection()
                found_items = []
                for n in names:
                    it = self.graph_scene.nodes.get(n)
                    if it is not None:
                        it.setSelected(True)
                        found_items.append(it)
                if found_items:
                    if hasattr(self.graph_view, "frame_selected"):
                        self.graph_view.frame_selected()
                    else:
                        self.graph_view.centerOn(found_items[0])
            else:
                item = self.graph_scene.nodes.get(focus_mat)
                if item is not None:
                    self.graph_scene.clearSelection()
                    item.setSelected(True)
                    self.graph_view.centerOn(item)
                    self.inspector_panel.inspect_node(focus_mat, force=True)
            grp = self.group_store.get(target_gid)
            gname = grp.name if grp is not None else target_gid
            if extra:
                self.set_status(f"Switched to '{gname}' (+{len(extra)} connected node(s))")
            else:
                self.set_status(f"Switched to existing '{focus_mat}' inside '{gname}'")
            return True

        # 2. New material requested while at Root -> auto-create a clean top-level Group!
        if not self._active_group_id:
            g_label = preferred_name.strip() if preferred_name else ""
            if not g_label:
                try:
                    import maya.cmds as cmds

                    sel_dag = cmds.ls(sl=True, long=False, transforms=True) or []
                    if len(sel_dag) == 1:
                        g_label = sel_dag[0]
                except Exception:
                    g_label = ""
            if not g_label:
                g_label = names[0]
            # Avoid duplicate top-level Group names at Root so Auto-Links are never ambiguous
            existing_root_names = {g.name for g in self.group_store.child_groups("")}
            if g_label in existing_root_names:
                suffix = 2
                while f"{g_label}_{suffix}" in existing_root_names:
                    suffix += 1
                g_label = f"{g_label}_{suffix}"
            grp = self.group_store.create_group(name=g_label, parent_id="", node_names=list(names))
            self._save_groups_and_sync_panel()
            self._active_group_id = grp.id
            self.graph_scene.load_network(names, append=False, include_upstream=True, include_downstream=True)
            self._sync_live_nodes_into_active_group()
            self._save_groups_and_sync_panel()
            self._refresh_group_bar()
            self._render_group_overlays()
            self.graph_view.frame_all()
            target = names[0]
            if target in self.graph_scene.nodes:
                self.graph_scene.clearSelection()
                self.graph_scene.nodes[target].setSelected(True)
                self.inspector_panel.inspect_node(target, force=True)
            self.set_status(f"Created Group '{grp.name}' for {', '.join(names)}")
            return True
        return False

    def graph_material(self, mat_name: str, new_tab: bool = False, full_downstream: bool = False) -> None:
        self.graph_scene._multi_show_mode = False  # type: ignore[attr-defined]
        self.graph_scene._single_focus_node = mat_name  # type: ignore[attr-defined]
        if self._ensure_group_for_graph_request([mat_name], full_downstream=full_downstream):
            return
        if new_tab:
            existing_idx = self._find_existing_tab_for_seeds([mat_name])
            if existing_idx >= 0:
                self.graph_tabs.setCurrentIndex(existing_idx)
                view = self.graph_tabs.widget(existing_idx)
                if isinstance(view, GraphView):
                    scene = view.scene()
                    if mat_name in scene.nodes:
                        scene.clearSelection()
                        scene.nodes[mat_name].setSelected(True)
                    view.setFocus()
                self.set_status(f"Switched to existing tab '{self.graph_tabs.tabText(existing_idx)}'")
                return
        self._clear_solo_safe()
        if new_tab:
            self.add_new_tab(title="", switch_to=True)
        self.graph_view._tab_source_key = (mat_name,)  # type: ignore[attr-defined]
        self._set_tab_auto_title(self.graph_tabs.currentIndex(), mat_name)
        self.graph_scene.load_network([mat_name], append=False, full_downstream=full_downstream)
        self._sync_live_nodes_into_active_group()
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.graph_view.frame_all_or_selected()
        if mat_name in self.graph_scene.nodes:
            self.graph_scene.clearSelection()
            self.graph_scene.nodes[mat_name].setSelected(True)
        if full_downstream:
            self.set_status(
                f"Graphed full In+Out network for {mat_name} ({len(self.graph_scene.nodes)} nodes, {len(self.graph_scene.wires)} connections)"
            )

    def graph_materials(
        self,
        mat_names: list[str],
        new_tab: bool = False,
        full_downstream: bool = False,
    ) -> None:
        names = list(dict.fromkeys(n for n in mat_names if n))
        if not names:
            return
        if len(names) == 1:
            self.graph_material(names[0], new_tab=new_tab, full_downstream=full_downstream)
            return
        # Multi-Show mode: show ALL selected materials & shared nodes as REAL nodes (no Ref cards, no Group mutation)
        self.graph_scene._multi_show_mode = True  # type: ignore[attr-defined]
        self.graph_scene._single_focus_node = ""  # type: ignore[attr-defined]
        if self._active_group_id:
            # Render directly in active view without mutating any Group's ownership
            self._clear_solo_safe()
            self.graph_scene.load_network(names, append=False, include_upstream=True, include_downstream=True, full_downstream=full_downstream)
            self._render_group_overlays()
            self.graph_scene.clearSelection()
            for name in names:
                item = self.graph_scene.nodes.get(name)
                if item is not None:
                    item.setSelected(True)
            self.graph_view.frame_all()
            self.set_status(
                f"Multi-Show: {len(names)} material(s) as real nodes ({len(self.graph_scene.nodes)} nodes, no Refs — Group ownership unchanged)"
            )
            return
        if new_tab:
            existing_idx = self._find_existing_tab_for_seeds(names)
            if existing_idx >= 0:
                self.graph_tabs.setCurrentIndex(existing_idx)
                view = self.graph_tabs.widget(existing_idx)
                if isinstance(view, GraphView):
                    scene = view.scene()
                    scene.clearSelection()
                    for name in names:
                        item = scene.nodes.get(name)
                        if item is not None:
                            item.setSelected(True)
                    view.setFocus()
                self.set_status(f"Switched to existing tab '{self.graph_tabs.tabText(existing_idx)}'")
                return
        self._clear_solo_safe()
        if new_tab:
            self.add_new_tab(title="", switch_to=True)
        self.graph_view._tab_source_key = tuple(sorted(set(names)))  # type: ignore[attr-defined]
        self._set_tab_auto_title(self.graph_tabs.currentIndex(), f"{names[0]} (+{len(names) - 1})")
        self.graph_scene.load_network(names, append=False, full_downstream=full_downstream)
        self._sync_live_nodes_into_active_group()
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.graph_scene.clearSelection()
        for name in names:
            item = self.graph_scene.nodes.get(name)
            if item is not None:
                item.setSelected(True)
        self.graph_view.frame_all()
        if full_downstream:
            self.set_status(
                f"Graphed full In+Out network for {len(names)} node(s) ({len(self.graph_scene.nodes)} nodes, {len(self.graph_scene.wires)} connections)"
            )
        else:
            self.set_status(
                f"Graphed {len(names)} selected materials ({len(self.graph_scene.nodes)} nodes, {len(self.graph_scene.wires)} connections)"
            )

    def add_node_to_current_graph(self, node_name: str) -> None:
        if not node_name:
            return
        center = self.graph_view.mapToScene(self.graph_view.viewport().rect().center())
        self.graph_scene.add_existing_node_at(node_name, center, include_network=False)

    def add_nodes_to_current_graph(self, node_names: list[str]) -> None:
        names = list(dict.fromkeys(n for n in node_names if n))
        if not names:
            return
        center = self.graph_view.mapToScene(self.graph_view.viewport().rect().center())
        added_items = []
        for idx, name in enumerate(names):
            pos = QtCore.QPointF(center.x(), center.y() + idx * 140.0)
            item = self.graph_scene.add_existing_node_at(name, pos, include_network=False)
            if item is not None:
                added_items.append(item)
        if added_items:
            self.graph_scene.clearSelection()
            for item in added_items:
                item.setSelected(True)
            if len(added_items) > 1:
                self.graph_view.frame_all_or_selected()

    def append_network_to_current_graph(self, node_name: str) -> None:
        if not node_name:
            return
        if not self.graph_scene.nodes:
            self.graph_material(node_name)
            return
        self.graph_scene.load_network([node_name], append=True)
        if node_name in self.graph_scene.nodes:
            self.graph_scene.clearSelection()
            self.graph_scene.nodes[node_name].setSelected(True)
        self.graph_view.frame_all()

    def append_networks_to_current_graph(self, node_names: list[str]) -> None:
        names = list(dict.fromkeys(n for n in node_names if n))
        if not names:
            return
        if not self.graph_scene.nodes:
            self.graph_materials(names)
            return
        self.graph_scene.load_network(names, append=True)
        self.graph_scene.clearSelection()
        for name in names:
            item = self.graph_scene.nodes.get(name)
            if item is not None:
                item.setSelected(True)
        self.graph_view.frame_all()

    def graph_from_selection(self) -> None:
        panel_sel = self.material_panel.selected_materials()
        if (self.material_panel._list.hasFocus() and panel_sel) or len(panel_sel) >= 2:
            self.graph_materials(panel_sel)
            return
        mats = maya_bridge.get_materials_from_selection()
        if mats:
            self.graph_materials(mats)
            return
        graph_sel = [it.node_name for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
        if graph_sel:
            self.graph_materials(graph_sel)
            return
        if len(panel_sel) == 1:
            self.graph_material(panel_sel[0])
            return
        self.set_status("Select materials in the sidebar, nodes in the graph, or objects in Maya first")

    def graph_all_from_selection(self) -> None:
        panel_sel = self.material_panel.selected_materials()
        graph_sel = [it.node_name for it in self.graph_scene.selectedItems() if isinstance(it, NodeItem)]
        if self.material_panel._list.hasFocus() and panel_sel:
            seeds = panel_sel
        elif graph_sel:
            seeds = graph_sel
        elif len(panel_sel) >= 2:
            seeds = panel_sel
        else:
            maya_sel = maya_bridge.get_materials_from_selection()
            seeds = maya_sel if maya_sel else panel_sel
        if not seeds:
            if self._active_group_id and self.graph_scene.nodes:
                seeds = list(self.graph_scene.nodes.keys())
            else:
                self.set_status("Select nodes in the graph, materials in the sidebar, or objects in Maya first")
                return
        elif len(seeds) == 1 and self._active_group_id and self.graph_scene.nodes and seeds[0] in self.graph_scene.nodes:
            # Show All inside an active Group expands every visible node in that Group
            seeds = list(dict.fromkeys(list(self.graph_scene.nodes.keys())))
        self.graph_materials(seeds, full_downstream=True)

    def append_from_selection(self) -> None:
        panel_sel = self.material_panel.selected_materials()
        if len(panel_sel) >= 2:
            self.append_networks_to_current_graph(panel_sel)
            return
        mats = maya_bridge.get_materials_from_selection()
        if mats:
            self.append_networks_to_current_graph(mats)
            return
        if len(panel_sel) == 1:
            self.append_networks_to_current_graph(panel_sel)
            return
        self.set_status("Select materials in the sidebar or objects in Maya first")

    def _schedule_material_refresh(self) -> None:
        self._mat_refresh_timer.start()

    def _on_inspector_connection_made(self, src_node: str, src_attr: str, dst_node: str, dst_attr: str) -> None:
        self.graph_scene.sync_connection_wire(src_node, src_attr, dst_node, dst_attr)
        self._schedule_material_refresh()

    def _on_inspector_input_disconnected(self, dst_node: str, dst_attr: str) -> None:
        self.graph_scene.sync_input_disconnected(dst_node, dst_attr)
        self._schedule_material_refresh()

    def _on_inspector_texture_mapped(self, created: list, dst_node: str, dst_attr: str) -> None:
        self.graph_scene.sync_mapped_texture_nodes(created, dst_node, dst_attr)
        self._schedule_material_refresh()

    def _on_node_plug_edited(self, node_name: str) -> None:
        if self.inspector_panel._current_node == node_name:
            QtCore.QTimer.singleShot(
                0,
                lambda n=node_name: (
                    self.inspector_panel.inspect_node(n, force=True)
                    if shiboken.isValid(self.inspector_panel) and self.inspector_panel._current_node == n
                    else None
                ),
            )
        self._schedule_material_refresh()

    def _on_inspector_plug_changed(self, node_name: str) -> None:
        for view in self.iter_graph_views():
            scene = view.scene()
            item = scene.nodes.get(node_name)  # type: ignore[union-attr]
            if item is not None:
                item.refresh_thumbnail(force_reload=True)
                for p in item.all_ports():
                    p.refresh_inline_state()
            for gitem in getattr(scene, "group_items", {}).values():
                if any(ep.node_name == node_name for ep in gitem.group.inputs):
                    gitem.refresh_previews()
        self._schedule_material_refresh()

    def _select_and_focus_node(self, node_name: str) -> None:
        item = self.graph_scene.nodes.get(node_name)
        if item is None:
            return
        self.graph_scene.clearSelection()
        item.setSelected(True)
        self.graph_view.centerOn(item)

    def _on_quick_map_requested(self, node_name: str, attr_name: str, as_bump: bool) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            f"Map Texture to {node_name}.{attr_name}",
            "",
            "Images (*.png *.jpg *.jpeg *.tif *.tiff *.exr *.tx *.hdr *.tga);;All Files (*.*)",
        )
        if not path:
            return
        with self._monitor.suppress():
            created = maya_bridge.quick_map_texture_to_plug(node_name, attr_name, texture_path=path, as_bump=as_bump)
        if created:
            self.graph_scene.refresh_from_scene()
            self.graph_scene.auto_layout()
            self.graph_view.frame_all_or_selected()
            file_nodes = [n for n in created if n in self.graph_scene.nodes and self.graph_scene.nodes[n].node_type == "file"]
            if file_nodes:
                self._select_and_focus_node(file_nodes[0])
            self.material_panel.refresh()
            self.set_status(f"Mapped texture to {node_name}.{attr_name}")

    def _on_inspector_renamed(self, old_name: str, new_name: str) -> None:
        for view in self.iter_graph_views():
            scene = view.scene()
            item = scene.nodes.pop(old_name, None)  # type: ignore[union-attr]
            if item is not None:
                item.set_node_name(new_name)
                scene.nodes[new_name] = item  # type: ignore[union-attr]
        self.material_panel.refresh()
        self.set_status(f"Renamed {old_name} -> {new_name}")

    def _schedule_scene_sync(self, reason: str) -> None:
        if (
            self._sync_timer.isActive()
            and self._pending_reason in ("scene_new", "scene_open")
            and reason not in ("scene_new", "scene_open")
        ):
            self._sync_timer.start()
            return
        if (
            self._sync_timer.isActive()
            and self._pending_reason == "node_added"
            and reason == "connection"
        ):
            self._sync_timer.start()
            return
        self._pending_reason = reason
        self._sync_timer.start()

    def _reset_tabs_to_clean_state(self) -> None:
        self._clear_solo_safe()
        self._active_group_id = ""
        self.graph_tabs.blockSignals(True)
        try:
            while self.graph_tabs.count() > 0:
                w = self.graph_tabs.widget(0)
                if isinstance(w, GraphView):
                    scene = w.scene()
                    if isinstance(scene, GraphScene):
                        scene.clear_graph(persist=False, clear_saved=True)
                self.graph_tabs.removeTab(0)
                if w is not None:
                    w.deleteLater()
            self._tab_counter = 0
            self.add_new_tab("Untitled 1", switch_to=True)
        finally:
            self.graph_tabs.blockSignals(False)
        self.inspector_panel.inspect_node("", force=True)
        self._on_current_tab_changed(0)
        self._refresh_group_bar()
        self._render_group_overlays()

    # ------------------------------------------------------------------
    # Hierarchical Houdini / MaterialX Group Workflow (100% UI-only)
    # ------------------------------------------------------------------

    def _load_groups_from_scene(self) -> None:
        self.group_store.load_dict(maya_bridge.load_groups())
        # Sync any pre-existing MaterialPanel groups into top-level Root Groups
        mat_groups = self.material_panel.export_groups_raw()
        if mat_groups:
            self.group_store.sync_from_material_groups(mat_groups)
        self._active_group_id = ""

    def _save_groups_and_sync_panel(self) -> None:
        maya_bridge.save_groups(self.group_store.to_dict())
        if not self._syncing_groups:
            self._syncing_groups = True
            try:
                collapsed_map = self.material_panel.get_collapsed_map()
                exported = self.group_store.export_root_as_material_groups(collapsed_map)
                self.material_panel.sync_from_graph_groups(exported)
            finally:
                self._syncing_groups = False

    def _move_subgroup_to_group(self, sgid: str, target_gid: str) -> None:
        sg = self.group_store.get(sgid)
        target = self.group_store.get(target_gid)
        if sg is None or target is None or sg.id == target.id or sg.parent_id == target.id:
            return
        self._push_group_undo()
        sg.parent_id = target.id
        if sg.id in self.group_store.root_order:
            self.group_store.root_order.remove(sg.id)
        self._save_groups_and_sync_panel()
        self._refresh_group_bar()
        self._render_group_overlays()
        self.set_status(f"Moved SubGroup '{sg.name}' → '{target.name}'")

    @staticmethod
    def _collect_exclusive_upstream(seed_nodes: list[str]) -> tuple[list[str], list[str]]:
        """Walk upstream only and return (exclusive_nodes, shared_seed_names).

        Stops immediately before any node that feeds >1 distinct shader/blend/material downstream,
        so moving mat_A never drags a shared noise, mat_B, or blendMat into another Group.
        """
        try:
            import maya.cmds as cmds
        except Exception:
            return list(seed_nodes), []

        collected: set[str] = {n for n in seed_nodes if n and maya_bridge._node_exists(n)}
        shared_seeds: list[str] = []

        # Check if any seed itself is shared downstream (e.g. feeds a blendMat alongside other materials)
        for s in list(collected):
            outs = [
                d for d in (cmds.listConnections(s, source=False, destination=True) or [])
                if d and not maya_bridge._should_ignore_node(d) and cmds.nodeType(d) != "shadingEngine"
            ]
            if len(set(outs)) >= 1:
                shared_seeds.append(s)

        queue = list(collected)
        visited = set(collected)
        while queue:
            cur = queue.pop(0)
            ups = cmds.listConnections(cur, source=True, destination=False) or []
            for u in set(ups):
                if not u or u in visited or maya_bridge._should_ignore_node(u):
                    continue
                visited.add(u)
                # Do not drag another material node upstream across groups
                if maya_bridge.is_material_node(u):
                    continue
                # Stop at any node shared with another downstream consumer outside our moving set
                outs = [
                    d for d in (cmds.listConnections(u, source=False, destination=True) or [])
                    if d and not maya_bridge._should_ignore_node(d)
                ]
                if any(d not in collected for d in outs):
                    continue
                collected.add(u)
                queue.append(u)
        return sorted(collected), shared_seeds

    def _on_mat_panel_groups_changed(self) -> None:
        if self._syncing_groups:
            return
        self._syncing_groups = True
        try:
            raw_groups = self.material_panel.export_groups_raw()
            expanded_groups: list[dict[str, Any]] = []
            shared_moved: list[str] = []

            for mg in raw_groups:
                gid = str(mg.get("id") or "")
                items = [str(x) for x in (mg.get("items") or []) if x]
                moved_here = [
                    m for m in items
                    if maya_bridge._node_exists(m)
                    and (not self.group_store.find_group_for_node(m) or self.group_store.top_level_id(self.group_store.find_group_for_node(m)) != gid)
                ]
                if moved_here:
                    exclusive_ups, shared_seeds = self._collect_exclusive_upstream(moved_here)
                    shared_moved.extend(shared_seeds)
                    # Add ONLY exclusive upstream nodes — never drag blendMat, mat_B, or shared textures!
                    items = list(dict.fromkeys(items + exclusive_ups))
                mg_copy = dict(mg)
                mg_copy["items"] = items
                expanded_groups.append(mg_copy)

            self.group_store.sync_from_material_groups(expanded_groups)
            collapsed_map = self.material_panel.get_collapsed_map()
            self.material_panel.sync_from_graph_groups(
                self.group_store.export_root_as_material_groups(collapsed_map)
            )
            maya_bridge.save_groups(self.group_store.to_dict())
            self._refresh_group_bar()
            self._render_group_overlays()
            if shared_moved:
                names = ", ".join(dict.fromkeys(shared_moved))
                self.set_status(
                    f"Shared/linked node ({names}) moved alone — drag SubGroup row to move whole cluster"
                )
        finally:
            self._syncing_groups = False

    def _refresh_group_bar(self) -> None:
        if not hasattr(self, "group_bar"):
            return
        roots = self.group_store.child_groups("")
        breadcrumb = self.group_store.breadcrumb_path(self._active_group_id) if self._active_group_id else []
        titles = [self.graph_tabs.tabText(i) for i in range(self.graph_tabs.count())]
        self.group_bar.refresh(roots, breadcrumb, titles, self.graph_tabs.currentIndex())

    def _clear_group_overlays(self, scene: GraphScene) -> None:
        for it in list(scene.group_items.values()):
            if it.scene() is scene:
                scene.removeItem(it)
        scene.group_items.clear()
        for it in list(getattr(scene, "ref_items", {}).values()):
            if it.scene() is scene:
                scene.removeItem(it)
        if hasattr(scene, "ref_items"):
            scene.ref_items.clear()
        for it in list(scene.boundary_items.values()):
            if it.scene() is scene:
                scene.removeItem(it)
        scene.boundary_items.clear()
        for w in list(scene.virtual_wires):
            if w.scene() is scene:
                scene.removeItem(w)
        scene.virtual_wires.clear()
        if scene._root_slot_item is not None:
            if scene._root_slot_item.scene() is scene:
                scene.removeItem(scene._root_slot_item)
            scene._root_slot_item = None

    def _flush_save_groups(self) -> None:
        if hasattr(self, "_save_groups_timer"):
            self._save_groups_timer.stop()
        maya_bridge.save_groups(self.group_store.to_dict())

    def _schedule_save_groups(self) -> None:
        if hasattr(self, "_save_groups_timer"):
            self._save_groups_timer.start()

    def _on_group_item_moved(self, _gid: str, _x: float, _y: float) -> None:
        self._schedule_save_groups()
        if self.graph_scene.virtual_wires:
            self._update_virtual_wire_paths_in_place(self.graph_scene)

    def _on_boundary_item_moved(self, _gid: str, _kind: str, _x: float, _y: float) -> None:
        self._schedule_save_groups()
        if self.graph_scene.virtual_wires:
            self._update_virtual_wire_paths_in_place(self.graph_scene)

    def _on_tab_selection_changed_for_groups(self, view: GraphView) -> None:
        if view is not self.graph_tabs.currentWidget():
            return
        scene = view.scene()
        sel_nodes = [it for it in scene.selectedItems() if isinstance(it, NodeItem)]
        if sel_nodes:
            return
        sel_grps = [it for it in scene.selectedItems() if isinstance(it, GroupNodeItem)]
        if sel_grps:
            self.inspector_panel.inspect_group(sel_grps[-1].group, on_open=self._open_group)
            return
        sel_refs = [it for it in scene.selectedItems() if isinstance(it, ReferenceNodeItem)]
        if sel_refs:
            self.inspector_panel.inspect_node(sel_refs[-1].target_node)

    def _on_group_port_clicked(self, gid: str, port: Any) -> None:
        g = self.group_store.get(gid)
        if g is not None:
            self.inspector_panel.inspect_group(g, on_open=self._open_group)
            self.set_status(f"Group '{g.name}' — editing exposed input '{port.label}'")

    def _update_virtual_wire_paths_in_place(self, scene: GraphScene) -> None:
        """Crash-safe in-place path update for virtual wires (zero removeItem/addItem inside itemChange)."""
        if getattr(scene, "_in_vw_update", False) or not scene.virtual_wires:
            return
        scene._in_vw_update = True  # type: ignore[attr-defined]
        try:
            cur_grp = self.group_store.get(self._active_group_id) if self._active_group_id else None
            in_item = scene.boundary_items.get("input")
            out_item = scene.boundary_items.get("output")
            in_map = {p.id: p for p in cur_grp.inputs} if cur_grp is not None else {}
            out_map = {p.id: p for p in cur_grp.outputs} if cur_grp is not None else {}

            for vw in scene.virtual_wires:
                if not shiboken.isValid(vw):
                    continue
                meta = vw.meta or {}
                kind = str(meta.get("kind") or "")
                pid = str(meta.get("port_id") or "")
                if kind == "boundary_in" and in_item is not None and pid in in_map:
                    p = in_map[pid]
                    ni = scene.nodes.get(p.node_name)
                    if ni is None:
                        continue
                    if ni.collapsed:
                        dst_pt = ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                    else:
                        port_obj = ni.get_port(p.attr_name, "in")
                        if port_obj is None and ni.input_ports:
                            port_obj = ni.input_ports.get(next(iter(ni.input_ports)))
                        dst_pt = port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                    src_pt = in_item.port_scene_pos(p.id)
                    wps = [QtCore.QPointF(float(pt[0]), float(pt[1])) for pt in p.waypoints]
                    vw.update_endpoints(src_pt, dst_pt, wps, routing_mode=scene.wire_routing_mode)
                elif kind == "boundary_out" and out_item is not None and pid in out_map:
                    p = out_map[pid]
                    ni = scene.nodes.get(p.node_name)
                    if ni is None:
                        continue
                    if ni.collapsed:
                        src_pt = ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                    else:
                        port_obj = ni.get_port(p.attr_name, "out") or (ni.output_ports.get(next(iter(ni.output_ports))) if ni.output_ports else None)
                        src_pt = port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                    dst_pt = out_item.port_scene_pos(p.id)
                    wps = [QtCore.QPointF(float(pt[0]), float(pt[1])) for pt in p.waypoints]
                    vw.update_endpoints(src_pt, dst_pt, wps, routing_mode=scene.wire_routing_mode)
                elif kind == "group_out":
                    gid = str(meta.get("group_id") or "")
                    dst_n = str(meta.get("dst_node") or "")
                    dst_a = str(meta.get("dst_attr") or "")
                    gitem = scene.group_items.get(gid)
                    ni = scene.nodes.get(dst_n)
                    if gitem is None or ni is None:
                        continue
                    port_obj = ni.get_port(dst_a, "in")
                    dst_pt = (
                        ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                        if ni.collapsed
                        else (port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 23.0)))
                    )
                    vw.update_endpoints(gitem.output_port_scene_pos(pid), dst_pt, routing_mode=scene.wire_routing_mode)
                elif kind == "ref_out":
                    src_n = str(meta.get("src_node") or "")
                    src_a = str(meta.get("src_attr") or "")
                    dst_n = str(meta.get("dst_node") or "")
                    dst_a = str(meta.get("dst_attr") or "")
                    ritem = scene.ref_items.get(src_n)
                    ni = scene.nodes.get(dst_n)
                    if ritem is None or ni is None:
                        continue
                    port_obj = ni.get_port(dst_a, "in")
                    dst_pt = (
                        ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                        if ni.collapsed
                        else (port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 23.0)))
                    )
                    vw.update_endpoints(ritem.output_port_scene_pos(src_a), dst_pt, routing_mode=scene.wire_routing_mode)
                elif kind == "ref_in":
                    src_n = str(meta.get("src_node") or "")
                    src_a = str(meta.get("src_attr") or "")
                    dst_n = str(meta.get("dst_node") or "")
                    dst_a = str(meta.get("dst_attr") or "")
                    ni = scene.nodes.get(src_n)
                    ritem = scene.ref_items.get(dst_n)
                    if ni is None or ritem is None:
                        continue
                    port_obj = ni.get_port(src_a, "out")
                    src_pt = (
                        ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                        if ni.collapsed
                        else (port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(264.0, 23.0)))
                    )
                    vw.update_endpoints(src_pt, ritem.input_port_scene_pos(dst_a), routing_mode=scene.wire_routing_mode)
        finally:
            scene._in_vw_update = False  # type: ignore[attr-defined]

    def _rebuild_virtual_wires(self, scene: GraphScene) -> None:
        if getattr(scene, "_in_vw_update", False):
            return
        scene._in_vw_update = True  # type: ignore[attr-defined]
        try:
            self._rebuild_virtual_wires_inner(scene)
        finally:
            scene._in_vw_update = False  # type: ignore[attr-defined]

    def _rebuild_virtual_wires_inner(self, scene: GraphScene) -> None:
        for w in list(scene.virtual_wires):
            if w.scene() is scene:
                scene.removeItem(w)
        scene.virtual_wires.clear()
        for vp in list(getattr(scene, "virtual_pass_dots", [])):
            if vp.scene() is scene:
                scene.removeItem(vp)
        if hasattr(scene, "virtual_pass_dots"):
            scene.virtual_pass_dots.clear()

        def _update_vw_only(vw_item: VirtualWireItem, p_obj: Any, reverse: bool = False) -> None:
            pts = [QtCore.QPointF(float(pt[0]), float(pt[1])) for pt in p_obj.waypoints]
            if reverse:
                pts = list(reversed(pts))
            vw_item.update_endpoints(vw_item._p1, vw_item._p2, pts)

        # Inside a Subgroup: connect Group Input / Group Output boundary nodes to inner Maya nodes
        cur_grp = self.group_store.get(self._active_group_id) if self._active_group_id else None
        if cur_grp is not None:
            in_item = scene.boundary_items.get("input")
            if in_item is not None:
                for p in cur_grp.inputs:
                    ni = scene.nodes.get(p.node_name)
                    if ni is None:
                        continue
                    if ni.collapsed:
                        dst_pt = ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                    else:
                        port_obj = ni.get_port(p.attr_name, "in")
                        if port_obj is None:
                            try:
                                ni.pin_port(p.attr_name, "in")
                                port_obj = ni.get_port(p.attr_name, "in")
                            except Exception:
                                port_obj = None
                        if port_obj is None and ni.input_ports:
                            port_obj = ni.input_ports.get(next(iter(ni.input_ports)))
                        dst_pt = port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                    src_pt = in_item.port_scene_pos(p.id)
                    col = QtGui.QColor("#14B8A6")
                    wps = [QtCore.QPointF(float(pt[0]), float(pt[1])) for pt in p.waypoints]
                    vw = VirtualWireItem(
                        src_pt,
                        dst_pt,
                        col,
                        meta={
                            "kind": "boundary_in",
                            "group_id": cur_grp.id,
                            "port_id": p.id,
                            "label": p.label,
                            "dst_node": p.node_name,
                            "dst_attr": p.attr_name,
                        },
                        waypoints=wps,
                        on_insert_pass=self._on_virtual_pass_requested,
                        routing_mode=scene.wire_routing_mode,
                    )
                    scene.addItem(vw)
                    scene.virtual_wires.append(vw)
                    for wp_idx in range(len(p.waypoints)):
                        dot = VirtualPassDotItem(
                            p,
                            wp_idx,
                            col,
                            on_moved=lambda _vw=vw, _p=p: (
                                _update_vw_only(_vw, _p, reverse=False),
                                maya_bridge.save_groups(self.group_store.to_dict()),
                            ),
                        )
                        scene.addItem(dot)
                        scene.virtual_pass_dots.append(dot)
            out_item = scene.boundary_items.get("output")
            if out_item is not None:
                for p in cur_grp.outputs:
                    ni = scene.nodes.get(p.node_name)
                    if ni is None:
                        continue
                    if ni.collapsed:
                        src_pt = ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                    else:
                        port_obj = ni.get_port(p.attr_name, "out") or (ni.output_ports.get(next(iter(ni.output_ports))) if ni.output_ports else None)
                        src_pt = port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                    dst_pt = out_item.port_scene_pos(p.id)
                    col = QtGui.QColor("#F59E0B")
                    wps = [QtCore.QPointF(float(pt[0]), float(pt[1])) for pt in p.waypoints]
                    vw = VirtualWireItem(
                        src_pt,
                        dst_pt,
                        col,
                        meta={
                            "kind": "boundary_out",
                            "group_id": cur_grp.id,
                            "port_id": p.id,
                            "label": p.label,
                            "src_node": p.node_name,
                            "src_attr": p.attr_name,
                        },
                        waypoints=wps,
                        on_insert_pass=self._on_virtual_pass_requested,
                        routing_mode=scene.wire_routing_mode,
                    )
                    scene.addItem(vw)
                    scene.virtual_wires.append(vw)
                    for wp_idx in range(len(p.waypoints)):
                        dot = VirtualPassDotItem(
                            p,
                            wp_idx,
                            col,
                            on_moved=lambda _vw=vw, _p=p: (
                                _update_vw_only(_vw, _p, reverse=False),
                                maya_bridge.save_groups(self.group_store.to_dict()),
                            ),
                        )
                        scene.addItem(dot)
                        scene.virtual_pass_dots.append(dot)

        # Connect collapsed child GroupNodeItem outputs to visible sibling Maya nodes
        for gid, gitem in scene.group_items.items():
            g = self.group_store.get(gid)
            if g is None:
                continue
            for p in g.outputs:
                try:
                    import maya.cmds as cmds

                    conns = cmds.listConnections(
                        f"{p.node_name}.{p.attr_name}",
                        source=False,
                        destination=True,
                        plugs=True,
                    ) or []
                    for dst_plug in conns:
                        dst_n, dst_a = dst_plug.split(".", 1)
                        ni = scene.nodes.get(dst_n)
                        if ni is None:
                            continue
                        port_obj = ni.get_port(dst_a, "in")
                        dst_pt = port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 32.0))
                        vw = VirtualWireItem(
                            gitem.output_port_scene_pos(p.id),
                            dst_pt,
                            QtGui.QColor("#22D3EE"),
                            meta={
                                "kind": "group_out",
                                "group_id": gid,
                                "port_id": p.id,
                                "src_node": p.node_name,
                                "src_attr": p.attr_name,
                                "dst_node": dst_n,
                                "dst_attr": dst_a,
                            },
                            routing_mode=scene.wire_routing_mode,
                        )
                        scene.addItem(vw)
                        scene.virtual_wires.append(vw)
                except Exception:
                    pass

        # Connect ReferenceNodeItem outputs AND inputs to visible Maya nodes inside this Group
        for ref_node_name, ritem in scene.ref_items.items():
            ref_col = QtGui.QColor(ritem.source_color or "#22D3EE")
            if not ref_col.isValid():
                ref_col = QtGui.QColor("#22D3EE")
            for p in ritem.output_ports:
                try:
                    import maya.cmds as cmds

                    if not cmds.objExists(f"{ref_node_name}.{p.attr_name}"):
                        continue
                    conns = cmds.listConnections(
                        f"{ref_node_name}.{p.attr_name}",
                        source=False,
                        destination=True,
                        plugs=True,
                    ) or []
                    for dst_plug in conns:
                        dst_n, dst_a = dst_plug.split(".", 1)
                        ni = scene.nodes.get(dst_n)
                        if ni is None:
                            continue
                        port_obj = ni.get_port(dst_a, "in")
                        dst_pt = (
                            ni.mapToScene(QtCore.QPointF(0.0, 23.0))
                            if ni.collapsed
                            else (port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(0.0, 32.0)))
                        )
                        vw = VirtualWireItem(
                            ritem.output_port_scene_pos(p.attr_name),
                            dst_pt,
                            ref_col,
                            meta={
                                "kind": "ref_out",
                                "src_node": ref_node_name,
                                "src_attr": p.attr_name,
                                "dst_node": dst_n,
                                "dst_attr": dst_a,
                            },
                            routing_mode=scene.wire_routing_mode,
                        )
                        scene.addItem(vw)
                        scene.virtual_wires.append(vw)
                except Exception:
                    pass
            for p in ritem.input_ports:
                try:
                    import maya.cmds as cmds

                    if not cmds.objExists(f"{ref_node_name}.{p.attr_name}"):
                        continue
                    conns = cmds.listConnections(
                        f"{ref_node_name}.{p.attr_name}",
                        source=True,
                        destination=False,
                        plugs=True,
                    ) or []
                    for src_plug in conns:
                        src_n, src_a = src_plug.split(".", 1)
                        ni = scene.nodes.get(src_n)
                        if ni is None:
                            continue
                        port_obj = ni.get_port(src_a, "out")
                        src_pt = (
                            ni.mapToScene(QtCore.QPointF(264.0, 23.0))
                            if ni.collapsed
                            else (port_obj.socket_scene_pos() if port_obj is not None else ni.mapToScene(QtCore.QPointF(264.0, 32.0)))
                        )
                        vw = VirtualWireItem(
                            src_pt,
                            ritem.input_port_scene_pos(p.attr_name),
                            ref_col,
                            meta={
                                "kind": "ref_in",
                                "src_node": src_n,
                                "src_attr": src_a,
                                "dst_node": ref_node_name,
                                "dst_attr": p.attr_name,
                            },
                            routing_mode=scene.wire_routing_mode,
                        )
                        scene.addItem(vw)
                        scene.virtual_wires.append(vw)
                except Exception:
                    pass

        # Ensure Mode 2 (Connected Only) nodes keep ports that are wired via virtual wires
        if not getattr(scene, "_in_vw_sync_ports", False):
            scene._in_vw_sync_ports = True  # type: ignore[attr-defined]
            try:
                scene._sync_node_connected_ports()
            finally:
                scene._in_vw_sync_ports = False  # type: ignore[attr-defined]
            self._update_virtual_wire_paths_in_place(scene)

    def _on_root_node_create_requested(self, node_type: str, scene_pos: Any) -> None:
        """MaterialX rule: creating a node at Root auto-creates a Group, enters it, and creates the node inside."""
        self._push_group_undo()
        grp = self.group_store.create_group(name=self.group_store.next_group_name("Group ", ""), parent_id="")
        self._save_groups_and_sync_panel()
        self._active_group_id = grp.id
        self.graph_scene.clear_graph(persist=True)
        self._refresh_group_bar()
        self._render_group_overlays()
        item = self.graph_scene.add_node_at(node_type, QtCore.QPointF(0.0, 0.0))
        if item is not None:
            self.group_store.rename_group(grp.id, item.node_name)
            self._sync_live_nodes_into_active_group()
            self._save_groups_and_sync_panel()
            self._refresh_group_bar()
            self._render_group_overlays()
            self.graph_view.frame_all()
            self.set_status(f"Created Group '{grp.name}' and entered it for {item.node_name}")

    def _render_group_overlays(self) -> None:
        scene = self.graph_scene
        self._clear_group_overlays(scene)
        scene.active_group_id = self._active_group_id
        _cur_g_obj = self.group_store.get(self._active_group_id) if self._active_group_id else None
        scene.active_group_is_subgroup = bool(_cur_g_obj is not None and not _cur_g_obj.is_root_group)
        if not self._active_group_id and (scene.nodes or scene.wires or scene.reroutes):
            # Enforce pure MaterialX Root: never allow loose Maya nodes / shadingEngines on Root!
            scene._current_seeds.clear()
            scene.clear_graph(persist=False)
        scene._virtual_wire_updater = lambda s=scene: self._rebuild_virtual_wires(s)  # type: ignore[attr-defined]
        scene._virtual_wire_inplace_updater = lambda s=scene: self._update_virtual_wire_paths_in_place(s)  # type: ignore[attr-defined]
        scene._post_layout_callback = self._realign_group_items_after_layout  # type: ignore[attr-defined]
        def _hidden_in_child_subs() -> set[str]:
            if getattr(scene, "_multi_show_mode", False):
                return set()
            hid: set[str] = set()
            if self._active_group_id:
                for cg in self.group_store.child_groups(self._active_group_id):
                    hid.update(self.group_store.all_descendant_nodes(cg.id))
            return hid
        scene._group_hidden_nodes_fn = _hidden_in_child_subs  # type: ignore[attr-defined]

        def _external_ref_nodes() -> set[str]:
            if getattr(scene, "_multi_show_mode", False):
                return set()
            ext: set[str] = set()
            if self._active_group_id:
                cur_g = self.group_store.get(self._active_group_id)
                if cur_g is not None:
                    ext.update(r.target_node for r in cur_g.references if r.target_node)
                for gid, grp in self.group_store.groups.items():
                    if gid != self._active_group_id:
                        ext.update(grp.node_names)
            return ext
        scene._group_external_nodes_fn = _external_ref_nodes  # type: ignore[attr-defined]

        child_groups = self.group_store.child_groups(self._active_group_id)
        for cg in child_groups:
            desc_nodes = self.group_store.all_descendant_nodes(cg.id)
            sub_cnt = self.group_store.total_subgroup_count(cg.id)
            gitem = GroupNodeItem(
                cg,
                node_count=len(desc_nodes),
                subgroup_count=sub_cnt,
                on_open=self._open_group,
                on_moved=self._on_group_item_moved,
                on_port_clicked=self._on_group_port_clicked,
                on_output_port_drag=lambda gi, ep, sp, sc=scene: sc.start_wire_drag(
                    GroupOutputPortProxy(gi, ep), scene_pos=sp, sticky=True
                ),
            )
            scene.addItem(gitem)
            scene.group_items[cg.id] = gitem

        if not self._active_group_id:
            # Pure Root canvas — create groups via Hold RMB Marking Menu or Row 1 `+` button
            pass
        else:
            cur_grp = self.group_store.get(self._active_group_id)
            if cur_grp is not None and (not cur_grp.is_root_group or cur_grp.inputs or cur_grp.outputs):
                in_b = GroupBoundaryItem(
                    cur_grp,
                    "input",
                    on_moved=self._on_boundary_item_moved,
                    on_add_clicked=self._expose_port_dialog,
                )
                out_b = GroupBoundaryItem(
                    cur_grp,
                    "output",
                    on_moved=self._on_boundary_item_moved,
                    on_add_clicked=self._expose_port_dialog,
                )
                scene.addItem(in_b)
                scene.addItem(out_b)
                scene.boundary_items["input"] = in_b
                scene.boundary_items["output"] = out_b
            self._populate_reference_items(scene)
            self._rebuild_virtual_wires(scene)

    def _on_ref_item_moved(self, target_node: str, x: float, y: float) -> None:
        if self._active_group_id:
            ref = self.group_store.get_reference(self._active_group_id, target_node)
            if ref is not None:
                ref.pos = [float(x), float(y)]
                self._schedule_save_groups()
        if self.graph_scene.virtual_wires:
            self._update_virtual_wire_paths_in_place(self.graph_scene)

    def _populate_reference_items(self, scene: GraphScene) -> None:
        """Create Auto-Reference and manual Reference cards for nodes owned by other Groups."""
        if not self._active_group_id:
            return
        cur_grp = self.group_store.get(self._active_group_id)
        if cur_grp is None:
            return

        # Skip nodes belonging to child subgroups (already represented by GroupNodeItem)
        child_desc: set[str] = set()
        for cg in self.group_store.child_groups(self._active_group_id):
            child_desc.update(self.group_store.all_descendant_nodes(cg.id))

        # In Multi-Show mode, all requested materials & shared nodes are displayed as REAL nodes (no Ref cards)
        if getattr(scene, "_multi_show_mode", False):
            return

        # 1. Manual references explicitly added by user
        manual_map = {r.target_node: r for r in cur_grp.references if maya_bridge._node_exists(r.target_node)}

        # 1b. Single-Show 1-hop boundary Ref: when viewing a single focused material,
        #     show ONLY the immediate shared node it connects to (e.g. blendMaterial),
        #     never cascading into other layers or unrelated materials.
        one_hop_targets: set[str] = set()
        ref_out_attrs: dict[str, list[str]] = {}
        ref_in_attrs: dict[str, list[str]] = {}
        ref_consumer_pos: dict[str, tuple[float, float]] = {}
        focus_node = str(getattr(scene, "_single_focus_node", "") or "")
        if focus_node and focus_node in scene.nodes and maya_bridge._node_exists(focus_node):
            focus_item = scene.nodes[focus_node]
            try:
                import maya.cmds as cmds

                out_pairs = cmds.listConnections(focus_node, source=False, destination=True, plugs=True, connections=True) or []
                for i in range(0, len(out_pairs), 2):
                    dst_n, dst_a = out_pairs[i + 1].split(".", 1)
                    if dst_n in scene.nodes or dst_n in child_desc or maya_bridge._should_ignore_node(dst_n):
                        continue
                    owner_gid = self.group_store.find_group_for_node(dst_n)
                    if owner_gid and owner_gid != self._active_group_id:
                        one_hop_targets.add(dst_n)
                        attrs = ref_in_attrs.setdefault(dst_n, [])
                        if dst_a not in attrs:
                            attrs.append(dst_a)
                        ref_consumer_pos.setdefault(dst_n, (focus_item.pos().x() + 640.0, focus_item.pos().y()))

                in_pairs = cmds.listConnections(focus_node, source=True, destination=False, plugs=True, connections=True) or []
                for i in range(0, len(in_pairs), 2):
                    src_n, src_a = in_pairs[i + 1].split(".", 1)
                    if src_n in scene.nodes or src_n in child_desc or maya_bridge._should_ignore_node(src_n):
                        continue
                    owner_gid = self.group_store.find_group_for_node(src_n)
                    if owner_gid and owner_gid != self._active_group_id:
                        one_hop_targets.add(src_n)
                        attrs = ref_out_attrs.setdefault(src_n, [])
                        if src_a not in attrs:
                            attrs.append(src_a)
                        ref_consumer_pos.setdefault(src_n, (focus_item.pos().x(), focus_item.pos().y()))
            except Exception:
                pass

        if not manual_map and not one_hop_targets:
            return

        # 2. Discover live incoming & outgoing plugs between local nodes and active Reference cards
        allowed_refs = set(manual_map.keys()) | one_hop_targets
        auto_targets: set[str] = set(one_hop_targets)
        try:
            import maya.cmds as cmds

            for local_n, local_item in scene.nodes.items():
                if not maya_bridge._node_exists(local_n):
                    continue
                in_pairs = cmds.listConnections(local_n, source=True, destination=False, plugs=True, connections=True) or []
                for i in range(0, len(in_pairs), 2):
                    src_n, src_a = in_pairs[i + 1].split(".", 1)
                    if src_n not in allowed_refs or src_n in scene.nodes or src_n in child_desc:
                        continue
                    attrs = ref_out_attrs.setdefault(src_n, [])
                    if src_a not in attrs:
                        attrs.append(src_a)
                    ref_consumer_pos.setdefault(src_n, (local_item.pos().x(), local_item.pos().y()))

                out_pairs = cmds.listConnections(local_n, source=False, destination=True, plugs=True, connections=True) or []
                for i in range(0, len(out_pairs), 2):
                    dst_n, dst_a = out_pairs[i + 1].split(".", 1)
                    if dst_n not in allowed_refs or dst_n in scene.nodes or dst_n in child_desc:
                        continue
                    attrs = ref_in_attrs.setdefault(dst_n, [])
                    if dst_a not in attrs:
                        attrs.append(dst_a)
                    ref_consumer_pos.setdefault(dst_n, (local_item.pos().x() + 640.0, local_item.pos().y()))
        except Exception:
            pass

        all_targets = list(dict.fromkeys(list(manual_map.keys()) + sorted(one_hop_targets)))
        # Pre-compute vertical stacking slots so multiple Auto-Links feeding the same node never overlap
        auto_anchor_groups: dict[tuple[int, int], list[str]] = {}
        for t in all_targets:
            if t in scene.nodes or t in manual_map:
                continue
            cx, cy = ref_consumer_pos.get(t, (0.0, 0.0))
            key = (int(round(cx)), int(round(cy)))
            auto_anchor_groups.setdefault(key, []).append(t)
        auto_pos_map: dict[str, tuple[float, float]] = {}
        for (ax, ay), group_targets in auto_anchor_groups.items():
            step_y = 118.0
            total_h = (len(group_targets) - 1) * step_y
            for s_idx, t in enumerate(group_targets):
                auto_pos_map[t] = (float(ax) - 320.0, float(ay) - total_h * 0.5 + s_idx * step_y)
        for idx, target_n in enumerate(all_targets):
            if target_n in scene.nodes:
                continue
            owner_gid = self.group_store.find_group_for_node(target_n)
            owner_grp = self.group_store.get(owner_gid) if owner_gid else None
            src_name = owner_grp.name if owner_grp is not None else "External"
            src_col = owner_grp.color if owner_grp is not None else "#22D3EE"
            is_sg = False
            try:
                import maya.cmds as cmds

                is_sg = cmds.nodeType(target_n) == "shadingEngine"
            except Exception:
                is_sg = False

            ref_obj = manual_map.get(target_n)
            in_attrs: list[str] = []
            out_attrs: list[str] = []
            if is_sg:
                # shadingEngine only accepts inputs — never show fake outColor output!
                for cand in ("surfaceShader", "displacementShader", "volumeShader"):
                    try:
                        import maya.cmds as cmds

                        if cmds.objExists(f"{target_n}.{cand}"):
                            in_attrs.append(cand)
                    except Exception:
                        pass
                if not in_attrs:
                    in_attrs = ["surfaceShader"]
                for ea in (ref_obj.extra_inputs if ref_obj is not None else ()):
                    if ea not in in_attrs:
                        in_attrs.append(ea)
            else:
                in_attrs = list(ref_in_attrs.get(target_n) or [])
                for ea in (ref_obj.extra_inputs if ref_obj is not None else ()):
                    if ea not in in_attrs:
                        in_attrs.append(ea)
                out_attrs = list(ref_out_attrs.get(target_n) or [])
                for ea in (ref_obj.extra_outputs if ref_obj is not None else ()):
                    if ea not in out_attrs:
                        out_attrs.append(ea)
                if not out_attrs:
                    try:
                        import maya.cmds as cmds

                        for cand in ("outColor", "outAlpha", "outValue", "out"):
                            if cmds.objExists(f"{target_n}.{cand}"):
                                out_attrs.append(cand)
                                break
                    except Exception:
                        pass
                    if not out_attrs and not in_attrs:
                        out_attrs = ["outColor"]
            if ref_obj is not None:
                pos_xy = (float(ref_obj.pos[0]), float(ref_obj.pos[1]))
                is_auto = False
            else:
                pos_xy = auto_pos_map.get(target_n, (-320.0, idx * 118.0))
                is_auto = True

            ritem = ReferenceNodeItem(
                target_node=target_n,
                source_group_id=owner_gid,
                source_group_name=src_name,
                source_color=src_col,
                output_attrs=out_attrs,
                input_attrs=in_attrs,
                pos_xy=pos_xy,
                is_auto=is_auto,
                on_moved=self._on_ref_item_moved,
                on_goto_source=self._goto_reference_source,
                on_output_port_drag=lambda ri, ep, sp, sc=scene: sc.start_wire_drag(
                    GroupOutputPortProxy(ri, ep, direction="out"), scene_pos=sp, sticky=True
                ),
                on_input_port_drag=lambda ri, ep, sp, sc=scene: sc.start_wire_drag(
                    GroupOutputPortProxy(ri, ep, direction="in"), scene_pos=sp, sticky=True
                ),
            )
            scene.addItem(ritem)
            scene.ref_items[target_n] = ritem

    def _collect_reference_candidates(self, exclude_nodes: set[str] | None = None) -> list[tuple[str, str]]:
        excl = set(exclude_nodes or ())
        grouped: list[tuple[str, str]] = []
        ungrouped: list[tuple[str, str]] = []
        seen: set[str] = set()
        for gid, grp in self.group_store.groups.items():
            if gid == self._active_group_id:
                continue
            for n in grp.node_names:
                if n in seen or n in excl or n in self.graph_scene.nodes or not maya_bridge._node_exists(n):
                    continue
                seen.add(n)
                is_mat = maya_bridge.is_material_node(n)
                label = f"{n}  [{grp.name}]" + ("  ★" if is_mat else "")
                grouped.append((n, label))
        grouped.sort(key=lambda pair: (0 if "★" in pair[1] else 1, pair[1].lower()))

        # Also include ungrouped Maya materials & shadingEngines so Reference works even with 1 Group
        try:
            import maya.cmds as cmds

            scene_mats = cmds.ls(materials=True) or []
            scene_sgs = cmds.ls(type="shadingEngine") or []
            for n in list(scene_mats) + list(scene_sgs):
                if (
                    n in seen
                    or n in excl
                    or n in self.graph_scene.nodes
                    or n in maya_bridge.DEFAULT_BUILT_IN_MATERIALS
                    or n in maya_bridge.DEFAULT_BUILT_IN_SHADING_GROUPS
                    or not maya_bridge._node_exists(n)
                ):
                    continue
                if self.group_store.find_group_for_node(n):
                    continue
                seen.add(n)
                is_mat = maya_bridge.is_material_node(n)
                label = f"{n}  [Scene]" + ("  ★" if is_mat else "")
                ungrouped.append((n, label))
        except Exception:
            pass
        ungrouped.sort(key=lambda pair: (0 if "★" in pair[1] else 1, pair[1].lower()))
        return grouped + ungrouped

    def _pick_reference_candidate(
        self,
        title: str,
        prompt: str,
        candidates: list[tuple[str, str]],
    ) -> str | None:
        """Show a searchable dialog to pick a node for Add Reference / Replace Target."""
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(440, 380)
        lay = QtWidgets.QVBoxLayout(dlg)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        lbl = QtWidgets.QLabel(prompt, dlg)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)

        search = QtWidgets.QLineEdit(dlg)
        search.setPlaceholderText("Filter nodes or groups...")
        search.setClearButtonEnabled(True)
        lay.addWidget(search)

        list_w = QtWidgets.QListWidget(dlg)
        list_w.setUniformItemSizes(True)
        list_w.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        lay.addWidget(list_w, 1)

        count_lbl = QtWidgets.QLabel("", dlg)
        count_lbl.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
        lay.addWidget(count_lbl)

        btn_box = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel,
            dlg,
        )
        ok_btn = btn_box.button(QtWidgets.QDialogButtonBox.Ok)
        lay.addWidget(btn_box)

        def _refill(query: str) -> None:
            q = (query or "").strip().lower()
            list_w.clear()
            shown = 0
            for node_name, label in candidates:
                if q and q not in label.lower() and q not in node_name.lower():
                    continue
                item = QtWidgets.QListWidgetItem(label)
                item.setData(QtCore.Qt.UserRole, node_name)
                list_w.addItem(item)
                shown += 1
            if list_w.count() > 0:
                list_w.setCurrentRow(0)
            if ok_btn is not None:
                ok_btn.setEnabled(list_w.count() > 0)
            count_lbl.setText(f"{shown} / {len(candidates)} node(s)")

        search.textChanged.connect(_refill)
        list_w.itemDoubleClicked.connect(lambda _it: dlg.accept())
        btn_box.accepted.connect(dlg.accept)
        btn_box.rejected.connect(dlg.reject)

        # Allow Up/Down/Enter straight from the search box
        class _SearchNavFilter(QtCore.QObject):
            def eventFilter(self, obj, ev):
                if ev.type() == QtCore.QEvent.KeyPress:
                    k = ev.key()
                    if k in (QtCore.Qt.Key_Down, QtCore.Qt.Key_Up) and list_w.count() > 0:
                        row = list_w.currentRow()
                        if k == QtCore.Qt.Key_Down:
                            row = min(list_w.count() - 1, row + 1)
                        else:
                            row = max(0, row - 1)
                        list_w.setCurrentRow(row)
                        return True
                    if k in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and list_w.currentItem() is not None:
                        dlg.accept()
                        return True
                return False

        nav_filter = _SearchNavFilter(dlg)
        search.installEventFilter(nav_filter)
        _refill("")
        search.setFocus()

        if exec_dialog(dlg) != QtWidgets.QDialog.Accepted:
            return None
        cur_item = list_w.currentItem()
        if cur_item is None:
            return None
        return str(cur_item.data(QtCore.Qt.UserRole) or "")

    def _pull_reference_into_active_group(self, target_node: str) -> None:
        """Move a referenced/Auto-Linked Maya node from its old Group directly into the active Group."""
        if not self._active_group_id or not target_node or not maya_bridge._node_exists(target_node):
            return
        cur_grp = self.group_store.get(self._active_group_id)
        if cur_grp is None:
            return
        ritem = self.graph_scene.ref_items.get(target_node)
        ref_pos = ritem.pos() if ritem is not None else None

        self._push_group_undo()
        owner_gid = self.group_store.find_group_for_node(target_node)
        if owner_gid and owner_gid != self._active_group_id:
            old_grp = self.group_store.get(owner_gid)
            if old_grp is not None:
                old_grp.node_names = [n for n in old_grp.node_names if n != target_node]
                if not old_grp.node_names and not self.group_store.child_groups(old_grp.id):
                    self.group_store.delete_group(old_grp.id)
        if target_node not in cur_grp.node_names:
            cur_grp.node_names.append(target_node)
        self.group_store.remove_reference(self._active_group_id, target_node)
        self._save_groups_and_sync_panel()

        # Load the moved node directly into the active graph at the Reference card's position
        self.graph_scene.load_exact_nodes(list(cur_grp.node_names))
        if ref_pos is not None and target_node in self.graph_scene.nodes:
            self.graph_scene.nodes[target_node].setPos(ref_pos)
            self.graph_scene.persist_layout_to_maya()
        self._refresh_group_bar()
        self._render_group_overlays()
        self.set_status(f"Moved '{target_node}' into Group '{cur_grp.name}'")

    def _add_reference_port_dialog(self, target_node: str, direction: str) -> None:
        """Let the user expose any Maya input or output attribute on a ReferenceNodeItem."""
        if not self._active_group_id or not target_node or not maya_bridge._node_exists(target_node):
            return
        ritem = self.graph_scene.ref_items.get(target_node)
        if ritem is None:
            return
        is_in = direction == "in"
        existing = {p.attr_name for p in (ritem.input_ports if is_in else ritem.output_ports)}
        candidates: list[tuple[str, str]] = []
        try:
            import maya.cmds as cmds

            if is_in:
                attrs = cmds.listAttr(target_node, connectable=True, write=True) or []
            else:
                attrs = cmds.listAttr(target_node, connectable=True, read=True) or []
            seen: set[str] = set()
            for a in attrs:
                if a in seen or a in existing or "." in a:
                    continue
                seen.add(a)
                try:
                    atype = cmds.getAttr(f"{target_node}.{a}", type=True) or ""
                except Exception:
                    atype = ""
                label = f"{a}  ({atype})" if atype else a
                candidates.append((a, label))
            candidates.sort(key=lambda pair: pair[0].lower())
        except Exception:
            candidates = []

        if not candidates:
            QtWidgets.QMessageBox.information(
                self,
                "Add Reference Port",
                f"No additional {'input' if is_in else 'output'} attributes available on '{target_node}'.",
            )
            return

        chosen_attr = self._pick_reference_candidate(
            f"Add {'Input' if is_in else 'Output'} Port — {target_node}",
            f"Select an {'input' if is_in else 'output'} attribute on '{target_node}' to expose on this Reference card:",
            candidates,
        )
        if not chosen_attr:
            return

        self._push_group_undo()
        ref = self.group_store.get_reference(self._active_group_id, target_node)
        if ref is None:
            # Promote Auto-Link to persistent manual Reference so custom ports survive reload
            ref = self.group_store.add_reference(
                self._active_group_id,
                target_node,
                pos=(float(ritem.pos().x()), float(ritem.pos().y())),
            )
        target_list = ref.extra_inputs if is_in else ref.extra_outputs
        if chosen_attr not in target_list:
            target_list.append(chosen_attr)
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.set_status(f"Added {'input' if is_in else 'output'} port '{chosen_attr}' to Reference '{target_node}'")

    def _add_reference_dialog(self, scene_pos: Any = None) -> None:
        if not self._active_group_id:
            QtWidgets.QMessageBox.information(
                self,
                "Add Reference / Link",
                "Please open a Group or SubGroup first before adding a Reference / Link.",
            )
            self.set_status("Open a Group or SubGroup first to add a Reference")
            return
        candidates = self._collect_reference_candidates()
        if not candidates:
            QtWidgets.QMessageBox.information(
                self,
                "Add Reference / Link",
                "No other nodes are available to link into this Group.\n\n"
                "Create another Group or material in the scene first, then try Add Reference / Link again.",
            )
            self.set_status("No nodes found in other Groups or scene to reference")
            return
        target_node = self._pick_reference_candidate(
            "Add Reference / Link",
            "Select node from another Group or scene to link into this Group:",
            candidates,
        )
        if not target_node:
            return
        pos_xy: tuple[float, float] | None = None
        if scene_pos is not None and hasattr(scene_pos, "x"):
            pos_xy = (float(scene_pos.x()), float(scene_pos.y()))
        self._push_group_undo()
        self.group_store.add_reference(self._active_group_id, target_node, pos=pos_xy)
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.set_status(f"Added Reference '{target_node}' — drag its output/input port to connect")

    def _replace_reference_dialog(self, old_target: str) -> None:
        """Swap an existing Reference card's target node in place (preserving position & compatible wires)."""
        if not self._active_group_id or not old_target:
            return
        ritem = self.graph_scene.ref_items.get(old_target)
        if ritem is None:
            return
        candidates = self._collect_reference_candidates(exclude_nodes={old_target})
        if not candidates:
            self.set_status("No other nodes available in other Groups to replace with")
            return

        # Prioritize matching nodeType (e.g. shadingEngine -> shadingEngine) at the top
        old_type = ""
        try:
            import maya.cmds as cmds

            if cmds.objExists(old_target):
                old_type = cmds.nodeType(old_target)
        except Exception:
            old_type = ""
        if old_type:
            def _rank(pair: tuple[str, str]) -> tuple[int, str]:
                try:
                    import maya.cmds as cmds

                    same = 0 if (cmds.objExists(pair[0]) and cmds.nodeType(pair[0]) == old_type) else 1
                except Exception:
                    same = 1
                return (same, pair[1].lower())
            candidates.sort(key=_rank)

        new_target = self._pick_reference_candidate(
            f"Replace Reference '{old_target}'",
            "Select new node to replace with (keeps position & rewires matching plugs):",
            candidates,
        )
        if not new_target:
            return
        pos_xy = (float(ritem.pos().x()), float(ritem.pos().y()))

        # Capture existing wires connecting this Reference to nodes inside the active Group
        local_nodes = set(self.graph_scene.nodes.keys())
        rewire_in: list[tuple[str, str, str]] = []   # (src_n, src_a, dst_a)
        rewire_out: list[tuple[str, str, str]] = []  # (src_a, dst_n, dst_a)
        try:
            import maya.cmds as cmds

            if cmds.objExists(old_target) and cmds.objExists(new_target):
                in_pairs = cmds.listConnections(old_target, source=True, destination=False, plugs=True, connections=True) or []
                for i in range(0, len(in_pairs), 2):
                    dst_a = in_pairs[i].split(".", 1)[1]
                    src_n, src_a = in_pairs[i + 1].split(".", 1)
                    if src_n in local_nodes and cmds.objExists(f"{new_target}.{dst_a}"):
                        rewire_in.append((src_n, src_a, dst_a))
                out_pairs = cmds.listConnections(old_target, source=False, destination=True, plugs=True, connections=True) or []
                for i in range(0, len(out_pairs), 2):
                    src_a = out_pairs[i].split(".", 1)[1]
                    dst_n, dst_a = out_pairs[i + 1].split(".", 1)
                    if dst_n in local_nodes and cmds.objExists(f"{new_target}.{src_a}"):
                        rewire_out.append((src_a, dst_n, dst_a))
        except Exception:
            pass

        self._push_group_undo()
        if rewire_in or rewire_out:
            with self._monitor.suppress(), maya_bridge.undo_chunk(f"Replace Reference {old_target} -> {new_target}"):
                for src_n, src_a, dst_a in rewire_in:
                    maya_bridge.disconnect_plug(src_n, src_a, old_target, dst_a)
                    maya_bridge.connect_plugs(src_n, src_a, new_target, dst_a)
                for src_a, dst_n, dst_a in rewire_out:
                    maya_bridge.disconnect_plug(old_target, src_a, dst_n, dst_a)
                    maya_bridge.connect_plugs(new_target, src_a, dst_n, dst_a)

        self.group_store.remove_reference(self._active_group_id, old_target)
        self.group_store.add_reference(self._active_group_id, new_target, pos=pos_xy)
        self._save_groups_and_sync_panel()
        self._render_group_overlays()

        new_item = self.graph_scene.ref_items.get(new_target)
        if new_item is not None:
            self.graph_scene.clearSelection()
            new_item.setSelected(True)
            self.inspector_panel.inspect_node(new_target, force=True)
        moved_cnt = len(rewire_in) + len(rewire_out)
        self.set_status(
            f"Replaced '{old_target}' → '{new_target}'"
            + (f" ({moved_cnt} wire(s) reconnected)" if moved_cnt else "")
        )

    def _remove_reference_from_active_group(self, target_node: str) -> None:
        if not self._active_group_id or not target_node:
            return
        ritem = self.graph_scene.ref_items.get(target_node)
        if ritem is not None and ritem.is_auto:
            self.set_status(
                f"'{target_node}' is auto-linked by an active Maya wire — disconnect the wire to remove"
            )
            return
        self._push_group_undo()
        if self.group_store.remove_reference(self._active_group_id, target_node):
            self._save_groups_and_sync_panel()
            self._render_group_overlays()
            self.set_status(f"Removed Reference '{target_node}' (source node kept untouched)")

    def _goto_reference_source(self, target_node: str) -> None:
        owner_gid = self.group_store.find_group_for_node(target_node)
        if not owner_gid:
            self.set_status(f"Source node '{target_node}' is not inside any Group")
            return
        self._open_group(owner_gid)
        item = self.graph_scene.nodes.get(target_node)
        if item is not None:
            self.graph_scene.clearSelection()
            item.setSelected(True)
            self.graph_view.centerOn(item)
            self.inspector_panel.inspect_node(target_node, force=True)
        grp = self.group_store.get(owner_gid)
        self.set_status(f"Jumped to source '{target_node}' inside '{grp.name if grp else owner_gid}'")

    def _sync_live_nodes_into_active_group(self) -> None:
        """Keep the active Group's node_names in sync with live Maya nodes on the canvas."""
        if not self._active_group_id or getattr(self.graph_scene, "_multi_show_mode", False):
            return
        cur = self.group_store.get(self._active_group_id)
        if cur is None:
            return
        hidden_in_other_groups: set[str] = set()
        for gid, grp in self.group_store.groups.items():
            if gid != self._active_group_id:
                hidden_in_other_groups.update(grp.node_names)
        live = [
            n for n in self.graph_scene.nodes.keys()
            if n not in hidden_in_other_groups and maya_bridge._node_exists(n)
        ]
        # Preserve previously saved nodes only if they still exist and aren't owned by another group/subgroup
        merged = list(
            dict.fromkeys(
                [
                    n for n in cur.node_names
                    if maya_bridge._node_exists(n) and n not in hidden_in_other_groups
                ]
                + live
            )
        )
        cur.node_names = merged

    def _create_root_group(self) -> None:
        """Always create a new top-level Group at Root (called by the Row 1 `+` button)."""
        default_name = self.group_store.next_group_name(prefix="Group ", parent_id="")
        name, ok = QtWidgets.QInputDialog.getText(
            self, "Create Group", "Group name:", QtWidgets.QLineEdit.Normal, default_name
        )
        if not ok or not name.strip():
            return
        self._push_group_undo()
        self._sync_live_nodes_into_active_group()
        grp = self.group_store.create_group(name=name.strip(), parent_id="")
        self._save_groups_and_sync_panel()
        self._refresh_group_bar()
        self._render_group_overlays()
        self.set_status(f"Created top-level group '{grp.name}' — click it in the bar or double-click at Root")

    def _go_root(self) -> None:
        self._sync_live_nodes_into_active_group()
        self.graph_scene._multi_show_mode = False  # type: ignore[attr-defined]
        self.graph_scene._single_focus_node = ""  # type: ignore[attr-defined]
        self._save_groups_and_sync_panel()
        self._active_group_id = ""
        self.graph_scene._current_seeds.clear()
        self.graph_scene.clear_graph(persist=True)
        self._refresh_group_bar()
        self._render_group_overlays()
        self.graph_view.frame_all()
        self.set_status("Root Level — hold RMB or click + to Create Group  |  Double-click Group to open")

    def _go_up_one_group(self) -> None:
        if not self._active_group_id:
            return
        self._sync_live_nodes_into_active_group()
        self._save_groups_and_sync_panel()
        cur = self.group_store.get(self._active_group_id)
        if cur is None or not cur.parent_id:
            self._go_root()
        else:
            self._open_group(cur.parent_id)

    def _open_group(self, gid: str) -> None:
        g = self.group_store.get(gid)
        if g is None:
            return
        if self._active_group_id and self._active_group_id != gid:
            self._sync_live_nodes_into_active_group()
            self._save_groups_and_sync_panel()
        self.graph_scene._multi_show_mode = False  # type: ignore[attr-defined]
        self.graph_scene._single_focus_node = ""  # type: ignore[attr-defined]
        self._active_group_id = gid
        scene = self.graph_scene
        # Collect direct nodes + exclude nodes tucked inside nested child subgroups
        hidden_in_subs: set[str] = set()
        for cg in self.group_store.child_groups(gid):
            hidden_in_subs.update(self.group_store.all_descendant_nodes(cg.id))
        live_nodes = [n for n in g.node_names if maya_bridge._node_exists(n) and n not in hidden_in_subs]
        if live_nodes:
            scene.load_exact_nodes(live_nodes)
        else:
            scene.clear_graph(persist=True)
        self._refresh_group_bar()
        self._render_group_overlays()
        self.graph_view.frame_all()
        chain_names = " ▸ ".join(x.name for x in self.group_store.breadcrumb_path(gid))
        self.set_status(
            f"Root ▸ {chain_names}  |  Tab: Create Node  |  Select + Ctrl+G or + Sub: Group Selected  |  U / ←: Back"
        )

    def _auto_promote_boundary_wires(self, grp: GroupNode, member_set: set[str]) -> None:
        """Promote real Maya wires crossing the newly-created Group boundary to Group Input / Output ports."""
        try:
            import maya.cmds as cmds
        except Exception:
            return
        _IGNORED_BOUNDARY_ATTRS = {
            "message",
            "colorManagementEnabled",
            "colorManagementConfigFileEnabled",
            "colorManagementConfigFilePath",
            "workingSpace",
            "viewTransformName",
            "ignoreColorSpaceFileRules",
            "defaultColorMgtGlobals",
        }
        for node in sorted(member_set):
            if not maya_bridge._node_exists(node):
                continue
            # Incoming wires from OUTSIDE member_set -> Group Input
            in_pairs = cmds.listConnections(node, source=True, destination=False, plugs=True, connections=True) or []
            for i in range(0, len(in_pairs), 2):
                dst_plug, src_plug = in_pairs[i], in_pairs[i + 1]
                src_node = src_plug.split(".", 1)[0]
                if src_node not in member_set:
                    if maya_bridge._should_ignore_node(src_node):
                        continue
                    attr = dst_plug.split(".", 1)[1]
                    if attr in _IGNORED_BOUNDARY_ATTRS:
                        continue
                    dtype = "float"
                    try:
                        t = cmds.getAttr(dst_plug, type=True) or ""
                        if "float3" in t or "double3" in t or "color" in t.lower():
                            dtype = "color"
                    except Exception:
                        pass
                    self.group_store.expose_port(grp.id, node, attr, "input", label=attr, data_type=dtype)
            # Outgoing wires to OUTSIDE member_set -> Group Output
            out_pairs = cmds.listConnections(node, source=False, destination=True, plugs=True, connections=True) or []
            for i in range(0, len(out_pairs), 2):
                src_plug, dst_plug = out_pairs[i], out_pairs[i + 1]
                dst_node = dst_plug.split(".", 1)[0]
                if dst_node not in member_set:
                    if maya_bridge._should_ignore_node(dst_node):
                        continue
                    attr = src_plug.split(".", 1)[1]
                    if attr in _IGNORED_BOUNDARY_ATTRS:
                        continue
                    self.group_store.expose_port(grp.id, node, attr, "output", label=attr, data_type="shader")

    def _create_group_from_nodes(self, node_items: list[Any] | None = None) -> None:
        items = [it for it in (node_items or []) if isinstance(it, NodeItem)]
        default_name = self.group_store.next_group_name(
            prefix="SubGroup " if self._active_group_id else "Group ",
            parent_id=self._active_group_id,
        )
        name, ok = QtWidgets.QInputDialog.getText(
            self,
            "Create Group" if not self._active_group_id else "Create Subgroup",
            "Group name:",
            QtWidgets.QLineEdit.Normal,
            default_name,
        )
        if not ok or not name.strip():
            return

        self._push_group_undo()
        member_names = [it.node_name for it in items]
        pos: tuple[float, float] | None = None
        if items:
            cx = sum(it.pos().x() for it in items) / len(items)
            cy = sum(it.pos().y() for it in items) / len(items)
            pos = (cx, cy)

        # If wrapping selected nodes while at Root (rare), place inside Root directly
        parent_id = self._active_group_id
        grp = self.group_store.create_group(
            name=name.strip(),
            parent_id=parent_id,
            node_names=member_names,
            pos=pos,
        )
        if member_names:
            member_set = set(member_names)
            self._auto_promote_boundary_wires(grp, member_set)
            # Remove collapsed nodes from the visible parent scene
            scene = self.graph_scene
            for n in member_names:
                it = scene.nodes.get(n)
                if it is not None:
                    it.setSelected(True)
            scene.remove_selected_from_graph()
                # Clean up any orphan Pass/Reroute dots whose connected nodes were packed into the Subgroup
            orphan_rrs = [
                rr for rr in list(scene.reroutes)
                if (not rr.in_wires and not rr.out_wires)
                or (
                    rr.edge_key
                    and (rr.edge_key[0] in member_set or rr.edge_key[2] in member_set)
                )
            ]
            if orphan_rrs:
                scene.remove_reroutes(orphan_rrs)
            # Visually hide empty Backdrops from parent scene WITHOUT deleting them from saved scene fileInfo
            # (so they remain intact when opening the Subgroup!)
            for bd in list(scene.backdrops):
                if not bd.contained_nodes():
                    if bd in scene.backdrops:
                        scene.backdrops.remove(bd)
                    if bd.scene() is scene:
                        scene.removeItem(bd)

        self._save_groups_and_sync_panel()
        self._refresh_group_bar()
        self._render_group_overlays()
        self.set_status(
            f"Created group '{grp.name}'"
            + (f" ({len(member_names)} node(s) packed)" if member_names else " — double-click to open")
        )

    def _ungroup(self, gid: str) -> None:
        g = self.group_store.get(gid)
        if g is None:
            return
        self._push_group_undo()
        gname = g.name
        parent_id = g.parent_id
        self.group_store.ungroup(gid)
        self._save_groups_and_sync_panel()
        if self._active_group_id == gid:
            self._active_group_id = parent_id
        if self._active_group_id:
            self._open_group(self._active_group_id)
        else:
            self._go_root()
        self.set_status(f"Ungrouped '{gname}'")

    def _on_group_context_action(self, action: str, gid: str) -> None:
        if action == "rename":
            self._rename_group_dialog(gid)
        elif action == "color":
            g = self.group_store.get(gid)
            if g is None:
                return
            def _open_picker() -> None:
                cur_g = self.group_store.get(gid)
                if cur_g is None:
                    return
                col = QtWidgets.QColorDialog.getColor(
                    QtGui.QColor(cur_g.color or "#E5A93C"),
                    self,
                    "Group Accent Color",
                )
                if col.isValid():
                    self._set_group_color(gid, col.name())
            QtCore.QTimer.singleShot(0, _open_picker)
        elif action == "delete":
            self._delete_group(gid)

    def _rename_group_dialog(self, gid: str) -> None:
        g = self.group_store.get(gid)
        if g is None:
            return
        new_name, ok = QtWidgets.QInputDialog.getText(
            self, "Rename Group", "New group name:", QtWidgets.QLineEdit.Normal, g.name
        )
        if ok and new_name.strip():
            self.group_store.rename_group(gid, new_name.strip())
            self._save_groups_and_sync_panel()
            self._refresh_group_bar()
            self._render_group_overlays()

    def _set_group_color(self, gid: str, color_hex: str) -> None:
        if self.group_store.set_group_color(gid, color_hex):
            self._save_groups_and_sync_panel()
            self._refresh_group_bar()
            self._render_group_overlays()
            g = self.group_store.get(gid)
            if g is not None:
                self.set_status(f"Set color '{color_hex}' for '{g.name}'")

    def _delete_group(self, gid: str) -> None:
        if gid in ("", None):
            return
        g = self.group_store.get(gid)
        if g is None:
            return
        gname = g.name
        desc_nodes = sorted(n for n in self.group_store.all_descendant_nodes(gid) if maya_bridge._node_exists(n))
        delete_maya_nodes = False

        if desc_nodes:
            # Houdini / MaterialX style: Deleting a container deletes its contents (with quick Ungroup/Cancel option)
            msg = QtWidgets.QMessageBox(self)
            msg.setWindowTitle(f"Delete '{gname}'")
            msg.setIcon(QtWidgets.QMessageBox.Question)
            msg.setText(
                f"'{gname}' contains {len(desc_nodes)} Maya node(s).\n"
                "Delete the group AND its inner Maya nodes (Houdini / MaterialX style)?"
            )
            btn_del_all = msg.addButton("Delete All", QtWidgets.QMessageBox.DestructiveRole)
            btn_keep = msg.addButton("Ungroup (Keep Nodes)", QtWidgets.QMessageBox.ActionRole)
            msg.addButton("Cancel", QtWidgets.QMessageBox.RejectRole)
            msg.setDefaultButton(btn_del_all)
            exec_dlg = getattr(msg, "exec", None) or getattr(msg, "exec_", None)
            if callable(exec_dlg):
                exec_dlg()
            clicked = msg.clickedButton()
            if clicked is btn_del_all:
                delete_maya_nodes = True
            elif clicked is btn_keep:
                delete_maya_nodes = False
            else:
                return

        self._push_group_undo()
        if delete_maya_nodes:
            # Delete Maya nodes in a single Undo chunk, then remove the group + subgroups
            deletable = [
                n for n in desc_nodes
                if n not in maya_bridge.DEFAULT_BUILT_IN_MATERIALS
                and n not in maya_bridge.DEFAULT_BUILT_IN_SHADING_GROUPS
            ]
            if deletable:
                with self._monitor.suppress(), maya_bridge.undo_chunk(f"Delete Group {gname}"):
                    maya_bridge.delete_nodes(deletable)
            self.group_store.delete_group(gid, delete_subgroups=True)
            self.material_panel.refresh()
        else:
            self.group_store.delete_group(gid, delete_subgroups=False)

        self._save_groups_and_sync_panel()
        if self._active_group_id == gid:
            self._active_group_id = ""
            self._go_root()
        elif self._active_group_id:
            self._open_group(self._active_group_id)
        else:
            self._refresh_group_bar()
            self._render_group_overlays()
        if self.inspector_panel._name_edit.text().strip() == gname and not self.inspector_panel._current_node:
            self.inspector_panel.inspect_node("", force=True)
        self.set_status(
            f"Deleted '{gname}' and {len(desc_nodes)} Maya node(s)"
            if delete_maya_nodes
            else f"Ungrouped '{gname}' (nodes kept & moved up to parent)"
        )

    def _delete_empty_groups(self) -> None:
        empty_ids: list[str] = []
        # Iteratively prune leaf groups with no existing Maya nodes (handles nested empty subgroups too)
        removed_set: set[str] = set()
        while True:
            found_any = False
            for gid, g in list(self.group_store.groups.items()):
                if gid in removed_set:
                    continue
                live_children = [
                    c for c in self.group_store.child_groups(gid) if c.id not in removed_set
                ]
                if live_children:
                    continue
                has_live_node = any(maya_bridge._node_exists(n) for n in g.node_names)
                if not has_live_node:
                    removed_set.add(gid)
                    empty_ids.append(gid)
                    found_any = True
            if not found_any:
                break

        if not empty_ids:
            self.set_status("No empty groups to delete")
            return

        self._push_group_undo()
        for gid in empty_ids:
            self.group_store.delete_group(gid, delete_subgroups=False)

        self._save_groups_and_sync_panel()
        if self._active_group_id in removed_set:
            self._active_group_id = ""
            self._go_root()
        elif self._active_group_id:
            self._open_group(self._active_group_id)
        else:
            self._refresh_group_bar()
            self._render_group_overlays()
        self.set_status(f"Deleted {len(empty_ids)} empty group(s)")

    def _expose_port_dialog(self, gid: str, kind: str) -> None:
        g = self.group_store.get(gid)
        if g is None:
            return
        inner = sorted(self.group_store.all_descendant_nodes(gid))
        if not inner:
            self.set_status("Add at least one node inside this Group before exposing a port")
            return
        node_choice, ok = QtWidgets.QInputDialog.getItem(
            self,
            f"Expose to Group {'Output' if kind == 'output' else 'Input'}",
            "Select inner node:",
            inner,
            0,
            False,
        )
        if not ok or not node_choice:
            return
        suggested = ["outColor", "outAlpha", "outValue"] if kind == "output" else [
            "diffuse_color", "refl_roughness", "baseColor", "color", "bump_input", "hueShift", "saturation", "scale", "opacity_color"
        ]
        attr_list: list[str] = []
        try:
            import maya.cmds as cmds

            for a in suggested:
                if cmds.objExists(f"{node_choice}.{a}") and a not in attr_list:
                    attr_list.append(a)
            all_attrs = cmds.listAttr(node_choice, keyable=True) or []
            for a in all_attrs:
                if a not in attr_list:
                    attr_list.append(a)
        except Exception:
            attr_list = suggested
        if not attr_list:
            self.set_status(f"No attributes found on {node_choice}")
            return
        attr_choice, ok2 = QtWidgets.QInputDialog.getItem(
            self,
            f"Expose {node_choice} Attribute",
            "Select attribute to expose:",
            attr_list,
            0,
            True,
        )
        if not ok2 or not attr_choice.strip():
            return
        attr_name = attr_choice.strip()
        dtype = "shader" if kind == "output" else "float"
        try:
            import maya.cmds as cmds

            t = cmds.getAttr(f"{node_choice}.{attr_name}", type=True) or ""
            if "float3" in t or "double3" in t or "color" in t.lower():
                dtype = "color"
            elif t == "bool":
                dtype = "bool"
            elif t in ("long", "short", "int", "enum"):
                dtype = "int"
        except Exception:
            pass
        self.group_store.expose_port(gid, node_choice, attr_name, kind, label=attr_name, data_type=dtype)
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.set_status(f"Exposed {node_choice}.{attr_name} on Group {'Output' if kind == 'output' else 'Input'}")

    def _on_group_port_dropped(
        self,
        gid: str,
        kind: str,
        node_name: str,
        attr_name: str,
        data_type: str,
    ) -> None:
        g = self.group_store.get(gid)
        if g is None or not node_name or not attr_name:
            return
        norm_type = (data_type or "float").strip().lower()
        if norm_type in ("rgb", "rgba", "float3", "double3"):
            norm_type = "color"
        elif norm_type in ("double", "scalar"):
            norm_type = "float"
        self._push_group_undo()
        self.group_store.expose_port(
            gid,
            node_name,
            attr_name,
            kind,
            label=attr_name,
            data_type=norm_type,
        )
        self._save_groups_and_sync_panel()
        self._render_group_overlays()
        self.set_status(
            f"Exposed {node_name}.{attr_name} on Group {'Output' if kind == 'output' else 'Input'}"
        )

    def _on_virtual_pass_requested(self, meta: dict[str, Any], scene_pos: Any) -> None:
        gid = str(meta.get("group_id") or "")
        pid = str(meta.get("port_id") or "")
        g = self.group_store.get(gid)
        if g is None or not pid:
            return
        for p in g.inputs + g.outputs:
            if p.id == pid:
                p.waypoints.append([round(float(scene_pos.x()), 2), round(float(scene_pos.y()), 2)])
                maya_bridge.save_groups(self.group_store.to_dict())
                self._rebuild_virtual_wires(self.graph_scene)
                self.set_status(f"Added Pass dot on '{p.label}' (drag to route, Del to remove)")
                return

    def _on_virtual_pass_removed(self, port_obj: Any, wp_idx: int) -> None:
        if port_obj is not None and 0 <= wp_idx < len(port_obj.waypoints):
            port_obj.waypoints.pop(wp_idx)
            maya_bridge.save_groups(self.group_store.to_dict())
            self._rebuild_virtual_wires(self.graph_scene)
            self.set_status("Removed Pass dot from Group wire")

    def _on_virtual_wire_disconnected(self, meta: dict[str, Any]) -> None:
        kind = str(meta.get("kind") or "")
        gid = str(meta.get("group_id") or "")
        if kind in ("boundary_in", "boundary_out"):
            pid = str(meta.get("port_id") or "")
            if gid and pid:
                self._push_group_undo()
            if gid and pid and self.group_store.remove_exposed_port(gid, pid):
                self._save_groups_and_sync_panel()
                self._render_group_overlays()
                lbl = str(meta.get("label") or pid)
                self.set_status(f"Unexposed '{lbl}' from Group")
                g = self.group_store.get(gid)
                if g is not None:
                    self.inspector_panel.inspect_group(g, on_open=self._open_group)
        elif kind in ("group_out", "ref_out", "ref_in"):
            src_n = str(meta.get("src_node") or "")
            src_a = str(meta.get("src_attr") or "")
            dst_n = str(meta.get("dst_node") or "")
            dst_a = str(meta.get("dst_attr") or "")
            if src_n and src_a and dst_n and dst_a:
                with self._monitor.suppress(), maya_bridge.undo_chunk("Disconnect Wire"):
                    ok = maya_bridge.disconnect_plug(src_n, src_a, dst_n, dst_a)
                self._render_group_overlays()
                dst_item = self.graph_scene.nodes.get(dst_n)
                if dst_item is not None:
                    dp = dst_item.get_port(dst_a, "in")
                    if dp is not None:
                        dp.refresh_inline_state()
                self.set_status(
                    f"Disconnected {src_n}.{src_a} → {dst_n}.{dst_a}" if ok else "Could not disconnect wire"
                )

    def _unexpose_port(self, gid: str, port_id: str) -> None:
        if self.group_store.remove_exposed_port(gid, port_id):
            self._save_groups_and_sync_panel()
            self._render_group_overlays()
            self.set_status("Removed exposed port from Group")

    def _set_property_lod_threshold(self, threshold: float) -> None:
        val = max(0.10, min(1.50, round(float(threshold), 2)))
        self.history.set_ui_pref("property_lod_threshold", val)
        for view in self.iter_graph_views():
            scene = view.scene()
            if isinstance(scene, GraphScene):
                scene.set_property_lod_threshold(val)
        self._sync_lod_threshold_actions(val)
        self.set_status(f"Property Zoom Threshold set to {val:.2f}×")

    def _sync_lod_threshold_actions(self, threshold: float) -> None:
        if not hasattr(self, "_lod_actions"):
            return
        matched = False
        for k, act in self._lod_actions.items():
            is_match = abs(threshold - k) < 0.01
            act.setChecked(is_match)
            if is_match:
                matched = True
        if hasattr(self, "_act_lod_custom"):
            self._act_lod_custom.setChecked(not matched)

    def _prompt_custom_property_lod_threshold(self) -> None:
        cur = float(self.history.get_ui_pref("property_lod_threshold", 0.45) or 0.45)
        val, ok = QtWidgets.QInputDialog.getDouble(
            self,
            "Property Zoom Threshold",
            "Keep node properties visible down to zoom level (0.10 – 1.50):",
            cur,
            0.10,
            1.50,
            2,
        )
        if ok:
            self._set_property_lod_threshold(val)
        else:
            self._sync_lod_threshold_actions(cur)

    def _on_maya_scene_synced(self) -> None:
        reason = self._pending_reason
        self._pending_reason = ""
        if reason == "scene_new":
            self._monitor.take_pending_added_nodes()
            self.group_store.clear()
            self._reset_tabs_to_clean_state()
            self.material_panel.reload_groups()
            self.material_panel.refresh()
            self.set_status("New scene — Root level ready (click + Create Group)")
        elif reason == "scene_open":
            self._monitor.take_pending_added_nodes()
            self._load_groups_from_scene()
            self._reset_tabs_to_clean_state()
            restored = self._restore_session_state()
            self.material_panel.reload_groups()
            self.material_panel.refresh()
            self._refresh_group_bar()
            self._render_group_overlays()
            self.set_status("Restored scene session" if restored else "Scene opened")
        elif reason == "node_added":
            new_mats = self._monitor.take_pending_added_nodes()
            self.material_panel.refresh()
            if new_mats:
                # Houdini-style: each newly created shelf/Maya material gets its own top-level Group at Root!
                last_grp_id = ""
                last_mat = new_mats[-1]
                for mat in new_mats:
                    grp = self.group_store.create_group(name=mat, parent_id="", node_names=[mat])
                    last_grp_id = grp.id
                self._save_groups_and_sync_panel()
                if last_grp_id:
                    self._active_group_id = last_grp_id
                    self.graph_scene.load_network([last_mat], append=False, include_upstream=True, include_downstream=True)
                    grp_cur = self.group_store.get(last_grp_id)
                    if grp_cur is not None:
                        grp_cur.node_names = list(self.graph_scene.nodes.keys())
                    self._save_groups_and_sync_panel()
                    self._refresh_group_bar()
                    self._render_group_overlays()
                    self.graph_view.frame_all()
                    item = self.graph_scene.nodes.get(last_mat)
                    if item is not None:
                        self.graph_scene.clearSelection()
                        item.setSelected(True)
                        self.graph_view.centerOn(item)
                        self.inspector_panel.inspect_node(last_mat, force=True)
                self.set_status(f"Created Group for new Maya material: {', '.join(new_mats)}")
            else:
                cur_node = self.inspector_panel._current_node
                for view in self.iter_graph_views():
                    sc = view.scene()
                    if getattr(sc, "active_group_id", ""):
                        sc.refresh_from_scene()  # type: ignore[union-attr]
                if cur_node and maya_bridge._node_exists(cur_node):
                    self.inspector_panel.inspect_node(cur_node, force=True)
                elif cur_node:
                    self.inspector_panel.inspect_node("", force=True)
        else:
            self._monitor.take_pending_added_nodes()
            cur_node = self.inspector_panel._current_node
            self.material_panel.refresh()
            for view in self.iter_graph_views():
                sc = view.scene()
                if getattr(sc, "active_group_id", ""):
                    sc.refresh_from_scene()  # type: ignore[union-attr]
            if cur_node and maya_bridge._node_exists(cur_node):
                self.inspector_panel.inspect_node(cur_node, force=True)
            elif cur_node:
                self.inspector_panel.inspect_node("", force=True)

    def _save_session_state(self) -> None:
        tabs_payload: list[dict[str, object]] = []
        for idx in range(self.graph_tabs.count()):
            view = self.graph_tabs.widget(idx)
            if not isinstance(view, GraphView):
                continue
            scene = view.scene()
            if not isinstance(scene, GraphScene):
                continue
            scene.persist_layout_to_maya()
            zoom, cx, cy = view.get_view_state()
            node_modes = {n: int(it.display_mode) for n, it in scene.nodes.items()}
            pinned_ports = {
                n: [sorted(it._pinned_in_ports), sorted(it._pinned_out_ports)]
                for n, it in scene.nodes.items()
                if it._pinned_in_ports or it._pinned_out_ports
            }
            extra_ports = {
                n: [sorted(pair[0]), sorted(pair[1])]
                for n, pair in scene._extra_ports.items()
                if pair[0] or pair[1]
            }
            selected = [it.node_name for it in scene.selectedItems() if isinstance(it, NodeItem)]
            tabs_payload.append(
                {
                    "title": self.graph_tabs.tabText(idx),
                    "custom_title": bool(getattr(view, "_custom_tab_title", False)),
                    "nodes": list(scene.nodes.keys()),
                    "seeds": list(scene._current_seeds),
                    "selected": selected,
                    "default_display_mode": int(scene.default_display_mode),
                    "node_modes": node_modes,
                    "pinned_ports": pinned_ports,
                    "extra_ports": extra_ports,
                    "zoom": round(zoom, 4),
                    "center": [round(cx, 2), round(cy, 2)],
                }
            )

        session_payload = {
            "tabs": tabs_payload,
            "active_tab": int(self.graph_tabs.currentIndex()),
            "active_group_id": str(self._active_group_id or ""),
            "inspected_node": str(self.inspector_panel._current_node or ""),
        }
        maya_bridge.save_groups(self.group_store.to_dict())
        maya_bridge.save_session(session_payload)
        if hasattr(self, "_splitter"):
            sizes = [int(s) for s in self._splitter.sizes()]
            if sum(sizes) > 100:
                self.history.set_ui_pref("splitter_sizes", sizes)

    def _restore_session_state(self) -> bool:
        session = maya_bridge.load_session()
        tabs_data = session.get("tabs")
        if not isinstance(tabs_data, list) or not tabs_data:
            return False

        has_live_nodes = any(
            isinstance(t, dict)
            and any(maya_bridge._node_exists(n) for n in (t.get("nodes") or []))
            for t in tabs_data
        )
        if not has_live_nodes:
            return False

        self.graph_tabs.blockSignals(True)
        restored_views: list[tuple[GraphView, float, list[float]]] = []
        try:
            while self.graph_tabs.count() > 0:
                old_w = self.graph_tabs.widget(0)
                self.graph_tabs.removeTab(0)
                if old_w is not None:
                    old_w.deleteLater()
            self._tab_counter = 0

            for t in tabs_data:
                if not isinstance(t, dict):
                    continue
                node_names = t.get("nodes") or []
                if not any(maya_bridge._node_exists(n) for n in node_names):
                    continue
                title = str(t.get("title") or "")
                view = self.add_new_tab(title, switch_to=False)
                view._custom_tab_title = bool(t.get("custom_title", False))  # type: ignore[attr-defined]
                scene = view.scene()
                if not isinstance(scene, GraphScene):
                    continue
                ok = scene.load_exact_nodes(
                    node_names,
                    seeds=t.get("seeds"),
                    default_display_mode=t.get("default_display_mode"),
                    node_modes=t.get("node_modes"),
                    pinned_ports=t.get("pinned_ports"),
                    extra_ports=t.get("extra_ports"),
                )
                if not ok:
                    continue
                sel_list = [str(s) for s in (t.get("selected") or [])]
                if sel_list:
                    scene.set_selection_deferred(True)
                    for name in sel_list:
                        it = scene.nodes.get(name)
                        if it is not None:
                            it.setSelected(True)
                    scene.set_selection_deferred(False)
                zoom = float(t.get("zoom") or 1.0)
                center = t.get("center") or [0.0, 0.0]
                if isinstance(center, (list, tuple)) and len(center) >= 2:
                    view.restore_view_state(zoom, float(center[0]), float(center[1]))
                    restored_views.append((view, zoom, [float(center[0]), float(center[1])]))
        finally:
            self.graph_tabs.blockSignals(False)

        if self.graph_tabs.count() == 0:
            self.add_new_tab("Untitled 1", switch_to=True)
            return False

        active_idx = int(session.get("active_tab", 0) or 0)
        if not (0 <= active_idx < self.graph_tabs.count()):
            active_idx = 0
        self.graph_tabs.setCurrentIndex(active_idx)
        saved_gid = str(session.get("active_group_id") or "")
        self._active_group_id = saved_gid if self.group_store.get(saved_gid) else ""
        self._on_current_tab_changed(active_idx)

        inspected = str(session.get("inspected_node") or "")
        if inspected and maya_bridge._node_exists(inspected):
            self.inspector_panel.inspect_node(inspected, force=True)

        for view, zoom, center in restored_views:
            QtCore.QTimer.singleShot(
                0,
                lambda v=view, z=zoom, cx=center[0], cy=center[1]: (
                    v.restore_view_state(z, cx, cy) if shiboken.isValid(v) else None
                ),
            )
        return True

    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        if getattr(self, "_session_ready", False) and not self._cleaned_up:
            self._save_session_state()
        super().hideEvent(event)

    def cleanup(self) -> None:
        """Idempotently clean up timers, solo overrides, scene layout, and OpenMaya monitors."""
        if self._cleaned_up:
            return
        self._save_session_state()
        self._cleaned_up = True
        NodeMmbDragSession.cancel()
        self._mat_refresh_timer.stop()
        if hasattr(self, "_save_groups_timer"):
            if self._save_groups_timer.isActive():
                self._flush_save_groups()
            self._save_groups_timer.stop()
        self._sync_timer.stop()
        if self._bg_update_worker is not None and shiboken.isValid(self._bg_update_worker):
            if self._bg_update_worker.isRunning():
                try:
                    self._bg_update_worker.blockSignals(True)
                    self._bg_update_worker.quit()
                    self._bg_update_worker.wait(1500)
                except Exception:
                    pass
            self._bg_update_worker = None
        if self._update_dialog is not None and shiboken.isValid(self._update_dialog):
            try:
                self._update_dialog.close()
                self._update_dialog.deleteLater()
            except Exception:
                pass
            self._update_dialog = None
        self._clear_solo_safe()
        self._monitor.remove()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self.cleanup()
        super().closeEvent(event)


WORKSPACE_CONTROL_NAME = "StormvnHypershadeWorkspaceControl"
WORKSPACE_CONTROL_LABEL = "StormShade"
_WINDOW_INSTANCE: NovaShadeWindow | None = None


def _get_workspace_control_widget() -> QtWidgets.QWidget | None:
    try:
        from maya import OpenMayaUI as omui

        ptr = omui.MQtUtil.findControl(WORKSPACE_CONTROL_NAME)
        if ptr is not None:
            return shiboken.wrapInstance(int(ptr), QtWidgets.QWidget)
    except Exception:
        pass
    return None


def _clear_workspace_control_layout(wc_widget: QtWidgets.QWidget) -> None:
    if not shiboken.isValid(wc_widget):
        return
    lay = wc_widget.layout()
    if lay is not None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None and shiboken.isValid(w):
                if hasattr(w, "cleanup"):
                    try:
                        w.cleanup()
                    except Exception:
                        pass
                w.hide()
                w.setParent(None)
                w.deleteLater()
    else:
        for ch in list(wc_widget.findChildren(NovaShadeWindow)):
            if shiboken.isValid(ch):
                try:
                    ch.cleanup()
                except Exception:
                    pass
                ch.hide()
                ch.setParent(None)
                ch.deleteLater()


def _mount_window_in_workspace_control(win: NovaShadeWindow, wc_widget: QtWidgets.QWidget) -> None:
    _clear_workspace_control_layout(wc_widget)
    win.setParent(wc_widget)
    win.setWindowFlags(QtCore.Qt.Widget)
    win.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
    lay = wc_widget.layout()
    if lay is None:
        lay = QtWidgets.QVBoxLayout(wc_widget)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(0)
    lay.addWidget(win)
    win.show()


def dock_workspace(position: str) -> None:
    """Dock or float StormShade's Maya workspaceControl ('left', 'right', 'bottom', 'float')."""
    try:
        import maya.cmds as cmds
    except Exception:
        return
    if not cmds.workspaceControl(WORKSPACE_CONTROL_NAME, q=True, exists=True):
        return

    pos = (position or "").strip().lower()
    if pos == "float":
        cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, floating=True, restore=True)
        return

    if pos == "left":
        for target in ("bifrostGraphEditorControl", "hyperShadePanel1Window", "Outliner"):
            if cmds.workspaceControl(target, q=True, exists=True) and not cmds.workspaceControl(target, q=True, floating=True):
                try:
                    cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, tabToControl=(target, -1), restore=True)
                    return
                except Exception:
                    pass
        cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, dockToMainWindow=("left", 1), restore=True)
        return

    if pos == "right":
        for target in ("AttributeEditor", "ChannelBoxLayerEditor"):
            if cmds.workspaceControl(target, q=True, exists=True) and not cmds.workspaceControl(target, q=True, floating=True):
                try:
                    cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, tabToControl=(target, -1), restore=True)
                    return
                except Exception:
                    pass
        cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, dockToMainWindow=("right", 1), restore=True)
        return

    if pos == "bottom":
        cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, dockToMainWindow=("bottom", 1), restore=True)


def on_workspace_closed() -> None:
    """Clean up the active NovaShadeWindow instance when workspaceControl closes or reloads."""
    global _WINDOW_INSTANCE
    if _WINDOW_INSTANCE is not None:
        if shiboken.isValid(_WINDOW_INSTANCE):
            try:
                _WINDOW_INSTANCE.cleanup()
            except Exception:
                pass
            try:
                _WINDOW_INSTANCE.hide()
                _WINDOW_INSTANCE.setParent(None)
                _WINDOW_INSTANCE.deleteLater()
            except Exception:
                pass
        _WINDOW_INSTANCE = None


def restore_workspace_control() -> NovaShadeWindow | None:
    """Maya workspaceControl uiScript callback recreating StormShade inside an existing dock slot."""
    global _WINDOW_INSTANCE
    on_workspace_closed()
    wc_widget = _get_workspace_control_widget()
    if wc_widget is None:
        return None
    win = NovaShadeWindow(parent=wc_widget)
    _mount_window_in_workspace_control(win, wc_widget)
    _WINDOW_INSTANCE = win
    return win


def show_window(dock: str | None = None) -> NovaShadeWindow:
    """Create, restore, or raise StormShade as a dockable Maya workspaceControl."""
    global _WINDOW_INSTANCE
    maya_win = get_maya_main_window()
    in_maya = maya_win is not None
    if in_maya:
        try:
            import maya.cmds as cmds
        except Exception:
            in_maya = False

    if not in_maya:
        on_workspace_closed()
        win = NovaShadeWindow(parent=maya_win)
        win.show()
        win.raise_()
        win.activateWindow()
        _WINDOW_INSTANCE = win
        return win

    on_workspace_closed()
    _pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__))).replace("\\", "/")
    _safe_root = _pkg_root.replace("'", "\\'")
    _path_setup = (
        f"import os, sys; p = '{_safe_root}'; "
        "os.path.isdir(p) and p not in sys.path and sys.path.insert(0, p)"
    )
    ui_script = f"{_path_setup}; import novashade; novashade.restore_workspace_control()"
    close_cmd = f"{_path_setup}; import novashade; novashade.on_workspace_closed()"

    if cmds.workspaceControl(WORKSPACE_CONTROL_NAME, q=True, exists=True):
        cmds.workspaceControl(
            WORKSPACE_CONTROL_NAME,
            e=True,
            label=WORKSPACE_CONTROL_LABEL,
            uiScript=ui_script,
            closeCommand=close_cmd,
        )
    else:
        cmds.workspaceControl(
            WORKSPACE_CONTROL_NAME,
            label=WORKSPACE_CONTROL_LABEL,
            retain=False,
            floating=True,
            initialWidth=1240,
            initialHeight=780,
            minimumWidth=320,
            uiScript=ui_script,
            closeCommand=close_cmd,
        )

    wc_widget = _get_workspace_control_widget()
    if wc_widget is not None:
        win = NovaShadeWindow(parent=wc_widget)
        _mount_window_in_workspace_control(win, wc_widget)
    else:
        win = NovaShadeWindow(parent=maya_win)
        win.show()

    _WINDOW_INSTANCE = win
    if dock:
        dock_workspace(dock)
    elif cmds.workspaceControl(WORKSPACE_CONTROL_NAME, q=True, exists=True):
        cmds.workspaceControl(WORKSPACE_CONTROL_NAME, e=True, restore=True, visible=True)
    return win
