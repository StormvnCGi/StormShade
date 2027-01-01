"""Pure-Python hierarchical Group / Subgroup data model for StormShade (Houdini / MaterialX style).

100% UI-only metadata stored in Maya scene fileInfo (`novashade_groups`).
Never creates extra Maya DG nodes, keeping Redshift / Arnold / V-Ray scenes completely clean.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


DEFAULT_GROUP_COLORS = (
    "#E5A93C",  # Warm amber (Houdini/MaterialX default)
    "#22B8CF",  # Cyan
    "#51CF66",  # Emerald
    "#845EF7",  # Violet
    "#FF6B6B",  # Coral red
    "#4DABF7",  # Sky blue
    "#F06595",  # Pink
    "#94D82D",  # Lime
)


@dataclass
class ExposedPort:
    """A boundary parameter exposed on a Group's `Group Input` or `Group Output` node."""

    id: str
    label: str
    node_name: str
    attr_name: str
    direction: str  # "input" or "output"
    data_type: str = "float"  # "color", "float", "int", "bool", "vector", "shader", "string"
    waypoints: list[list[float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "node_name": self.node_name,
            "attr_name": self.attr_name,
            "direction": self.direction,
            "data_type": self.data_type,
            "waypoints": [[round(float(pt[0]), 2), round(float(pt[1]), 2)] for pt in self.waypoints if len(pt) >= 2],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExposedPort | None:
        if not isinstance(data, dict):
            return None
        node_name = str(data.get("node_name") or "").strip()
        attr_name = str(data.get("attr_name") or "").strip()
        if not node_name or not attr_name:
            return None
        direction = "output" if data.get("direction") == "output" else "input"
        raw_wps = data.get("waypoints") or []
        wps: list[list[float]] = []
        if isinstance(raw_wps, list):
            for pt in raw_wps:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    try:
                        wps.append([float(pt[0]), float(pt[1])])
                    except Exception:
                        pass
        return cls(
            id=str(data.get("id") or _new_id()),
            label=str(data.get("label") or attr_name),
            node_name=node_name,
            attr_name=attr_name,
            direction=direction,
            data_type=str(data.get("data_type") or "float"),
            waypoints=wps,
        )


@dataclass
class GroupReference:
    """UI-only link pointing to a Maya node owned by another Group (Houdini Object Merge / USD Reference style)."""

    id: str
    target_node: str
    pos: list[float] = field(default_factory=lambda: [-340.0, 0.0])
    extra_inputs: list[str] = field(default_factory=list)
    extra_outputs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target_node": self.target_node,
            "pos": [round(float(self.pos[0]), 2), round(float(self.pos[1]), 2)],
            "extra_inputs": list(dict.fromkeys(str(a) for a in self.extra_inputs if a)),
            "extra_outputs": list(dict.fromkeys(str(a) for a in self.extra_outputs if a)),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GroupReference | None:
        if not isinstance(data, dict):
            return None
        target = str(data.get("target_node") or "").strip()
        if not target:
            return None
        raw_pos = data.get("pos") or [-340.0, 0.0]
        px, py = -340.0, 0.0
        if isinstance(raw_pos, (list, tuple)) and len(raw_pos) >= 2:
            try:
                px, py = float(raw_pos[0]), float(raw_pos[1])
            except Exception:
                pass
        extra_in = list(dict.fromkeys(str(a).strip() for a in (data.get("extra_inputs") or []) if str(a).strip()))
        extra_out = list(dict.fromkeys(str(a).strip() for a in (data.get("extra_outputs") or []) if str(a).strip()))
        return cls(
            id=str(data.get("id") or _new_id()),
            target_node=target,
            pos=[px, py],
            extra_inputs=extra_in,
            extra_outputs=extra_out,
        )


@dataclass
class GroupNode:
    """Virtual container node representing either a top-level Group (at Root) or a nested Subgroup."""

    id: str
    name: str
    parent_id: str = ""  # "" means top-level Group sitting directly in Root
    color: str = "#E5A93C"
    node_names: list[str] = field(default_factory=list)
    pos: list[float] = field(default_factory=lambda: [0.0, 0.0])
    input_pos: list[float] = field(default_factory=lambda: [-420.0, 0.0])
    output_pos: list[float] = field(default_factory=lambda: [460.0, 0.0])
    inputs: list[ExposedPort] = field(default_factory=list)
    outputs: list[ExposedPort] = field(default_factory=list)
    references: list[GroupReference] = field(default_factory=list)
    tabs: list[dict[str, Any]] = field(default_factory=list)
    active_tab_idx: int = 0

    @property
    def is_root_group(self) -> bool:
        return not self.parent_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "parent_id": self.parent_id,
            "color": self.color,
            "node_names": list(self.node_names),
            "pos": [round(float(self.pos[0]), 2), round(float(self.pos[1]), 2)],
            "input_pos": [round(float(self.input_pos[0]), 2), round(float(self.input_pos[1]), 2)],
            "output_pos": [round(float(self.output_pos[0]), 2), round(float(self.output_pos[1]), 2)],
            "inputs": [p.to_dict() for p in self.inputs],
            "outputs": [p.to_dict() for p in self.outputs],
            "references": [r.to_dict() for r in self.references],
            "tabs": list(self.tabs),
            "active_tab_idx": int(self.active_tab_idx),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GroupNode | None:
        if not isinstance(data, dict):
            return None
        name = str(data.get("name") or "").strip()
        if not name:
            return None
        gid = str(data.get("id") or _new_id())
        raw_pos = data.get("pos") or [0.0, 0.0]
        raw_in = data.get("input_pos") or [-420.0, 0.0]
        raw_out = data.get("output_pos") or [460.0, 0.0]

        def _xy(val: Any, default: list[float]) -> list[float]:
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                try:
                    return [float(val[0]), float(val[1])]
                except Exception:
                    pass
            return list(default)

        inputs = [
            p for p in (ExposedPort.from_dict(x) for x in (data.get("inputs") or [])) if p is not None
        ]
        outputs = [
            p for p in (ExposedPort.from_dict(x) for x in (data.get("outputs") or [])) if p is not None
        ]
        references = [
            r for r in (GroupReference.from_dict(x) for x in (data.get("references") or [])) if r is not None
        ]
        tabs = [dict(t) for t in (data.get("tabs") or []) if isinstance(t, dict)]
        nodes = list(dict.fromkeys(str(n) for n in (data.get("node_names") or []) if n))
        return cls(
            id=gid,
            name=name,
            parent_id=str(data.get("parent_id") or ""),
            color=str(data.get("color") or "#E5A93C"),
            node_names=nodes,
            pos=_xy(raw_pos, [0.0, 0.0]),
            input_pos=_xy(raw_in, [-420.0, 0.0]),
            output_pos=_xy(raw_out, [460.0, 0.0]),
            inputs=inputs,
            outputs=outputs,
            references=references,
            tabs=tabs,
            active_tab_idx=int(data.get("active_tab_idx", 0) or 0),
        )


class GroupStore:
    """Manages the tree of virtual Groups and Subgroups for the active Maya scene."""

    def __init__(self) -> None:
        self.groups: dict[str, GroupNode] = {}
        self.root_order: list[str] = []
        self._color_cursor: int = 0

    def clear(self) -> None:
        self.groups.clear()
        self.root_order.clear()
        self._color_cursor = 0

    def _next_color(self) -> str:
        used = len(self.groups)
        c = DEFAULT_GROUP_COLORS[(used + self._color_cursor) % len(DEFAULT_GROUP_COLORS)]
        self._color_cursor += 1
        return c

    def next_group_name(self, prefix: str = "Group ", parent_id: str = "") -> str:
        existing = {g.name for g in self.child_groups(parent_id)}
        idx = 1
        while f"{prefix}{idx:02d}" in existing:
            idx += 1
        return f"{prefix}{idx:02d}"

    def create_group(
        self,
        name: str = "",
        parent_id: str = "",
        color: str = "",
        node_names: list[str] | None = None,
        pos: tuple[float, float] | None = None,
        gid: str | None = None,
    ) -> GroupNode:
        pid = parent_id if (parent_id and parent_id in self.groups) else ""
        if gid and gid in self.groups:
            return self.groups[gid]
        new_gid = gid or _new_id()
        clean_name = (name or "").strip() or self.next_group_name(
            prefix="SubGroup " if pid else "Group ",
            parent_id=pid,
        )
        if pos is None:
            siblings = self.child_groups(pid)
            col_idx = len(siblings) % 4
            row_idx = len(siblings) // 4
            px = (col_idx - 0.5) * 300.0 if not pid else col_idx * 290.0
            py = row_idx * 170.0
        else:
            px, py = float(pos[0]), float(pos[1])

        nodes = list(dict.fromkeys(str(n) for n in (node_names or []) if n))
        if nodes and pid:
            parent_g = self.groups.get(pid)
            if parent_g is not None:
                nset = set(nodes)
                parent_g.node_names = [n for n in parent_g.node_names if n not in nset]

        grp = GroupNode(
            id=new_gid,
            name=clean_name,
            parent_id=pid,
            color=color or self._next_color(),
            node_names=nodes,
            pos=[px, py],
        )
        self.groups[new_gid] = grp
        if not pid and new_gid not in self.root_order:
            self.root_order.append(new_gid)
        return grp

    def get(self, gid: str) -> GroupNode | None:
        return self.groups.get(gid) if gid else None

    def rename_group(self, gid: str, new_name: str) -> bool:
        g = self.groups.get(gid)
        clean = (new_name or "").strip()
        if g is None or not clean:
            return False
        g.name = clean
        return True

    def set_group_color(self, gid: str, color_hex: str) -> bool:
        g = self.groups.get(gid)
        if g is None:
            return False
        g.color = (color_hex or "").strip() or "#E5A93C"
        return True

    def child_groups(self, parent_id: str = "") -> list[GroupNode]:
        if not parent_id:
            ordered = [self.groups[gid] for gid in self.root_order if gid in self.groups and self.groups[gid].is_root_group]
            seen = {g.id for g in ordered}
            for g in self.groups.values():
                if g.is_root_group and g.id not in seen:
                    ordered.append(g)
            return ordered
        return [g for g in self.groups.values() if g.parent_id == parent_id]

    def breadcrumb_path(self, gid: str) -> list[GroupNode]:
        """Return [top_group, ..., gid] from Root down to gid."""
        chain: list[GroupNode] = []
        visited: set[str] = set()
        curr = self.groups.get(gid) if gid else None
        while curr is not None and curr.id not in visited:
            visited.add(curr.id)
            chain.append(curr)
            curr = self.groups.get(curr.parent_id) if curr.parent_id else None
        chain.reverse()
        return chain

    def top_level_id(self, gid: str) -> str:
        chain = self.breadcrumb_path(gid)
        return chain[0].id if chain else ""

    def all_descendant_nodes(self, gid: str) -> set[str]:
        """Return all Maya DG node names living inside gid and any nested subgroups."""
        result: set[str] = set()
        stack = [gid]
        visited: set[str] = set()
        while stack:
            cid = stack.pop()
            if cid in visited or cid not in self.groups:
                continue
            visited.add(cid)
            g = self.groups[cid]
            result.update(g.node_names)
            for child in self.child_groups(cid):
                stack.append(child.id)
        return result

    def total_subgroup_count(self, gid: str) -> int:
        count = 0
        stack = [gid]
        visited: set[str] = set()
        while stack:
            cid = stack.pop()
            if cid in visited:
                continue
            visited.add(cid)
            for child in self.child_groups(cid):
                count += 1
                stack.append(child.id)
        return count

    def find_group_for_node(self, node_name: str) -> str:
        """Return the deepest Group ID that directly contains node_name, else ''."""
        if not node_name:
            return ""
        for gid, g in self.groups.items():
            if node_name in g.node_names:
                return gid
        return ""

    def remove_node_from_all(self, node_name: str) -> None:
        for g in self.groups.values():
            if node_name in g.node_names:
                g.node_names = [n for n in g.node_names if n != node_name]
            g.inputs = [p for p in g.inputs if p.node_name != node_name]
            g.outputs = [p for p in g.outputs if p.node_name != node_name]
            g.references = [r for r in g.references if r.target_node != node_name]

    def add_reference(
        self,
        gid: str,
        target_node: str,
        pos: tuple[float, float] | None = None,
    ) -> GroupReference | None:
        g = self.groups.get(gid)
        target = (target_node or "").strip()
        if g is None or not target:
            return None
        for r in g.references:
            if r.target_node == target:
                if pos is not None:
                    r.pos = [float(pos[0]), float(pos[1])]
                return r
        px, py = (float(pos[0]), float(pos[1])) if pos is not None else (-340.0, len(g.references) * 120.0)
        ref = GroupReference(id=_new_id(), target_node=target, pos=[px, py])
        g.references.append(ref)
        return ref

    def get_reference(self, gid: str, target_node: str) -> GroupReference | None:
        g = self.groups.get(gid)
        if g is None:
            return None
        for r in g.references:
            if r.target_node == target_node:
                return r
        return None

    def remove_reference(self, gid: str, target_node: str) -> bool:
        g = self.groups.get(gid)
        if g is None:
            return False
        before = len(g.references)
        g.references = [r for r in g.references if r.target_node != target_node]
        return len(g.references) < before

    def move_nodes_to_group(self, node_names: list[str], target_gid: str) -> None:
        target = self.groups.get(target_gid)
        if target is None:
            return
        nset = {str(n) for n in node_names if n}
        for gid, g in self.groups.items():
            if gid != target_gid:
                g.node_names = [n for n in g.node_names if n not in nset]
        existing = set(target.node_names)
        for n in node_names:
            if n and n not in existing:
                target.node_names.append(n)
                existing.add(n)

    def ungroup(self, gid: str) -> tuple[list[str], list[str]]:
        """Dissolve gid, lifting its direct nodes and child subgroups into its parent.

        Returns (lifted_node_names, lifted_child_group_ids).
        """
        g = self.groups.pop(gid, None)
        if g is None:
            return [], []
        if gid in self.root_order:
            self.root_order.remove(gid)
        pid = g.parent_id if (g.parent_id and g.parent_id in self.groups) else ""
        lifted_nodes = list(g.node_names)
        lifted_children: list[str] = []
        for child in list(self.groups.values()):
            if child.parent_id == gid:
                child.parent_id = pid
                lifted_children.append(child.id)
                if not pid and child.id not in self.root_order:
                    self.root_order.append(child.id)
        if pid:
            parent_g = self.groups[pid]
            existing = set(parent_g.node_names)
            for n in lifted_nodes:
                if n not in existing:
                    parent_g.node_names.append(n)
                    existing.add(n)
        return lifted_nodes, lifted_children

    def delete_group(self, gid: str, delete_subgroups: bool = False) -> None:
        if gid not in self.groups:
            return
        if delete_subgroups:
            stack = [gid]
            while stack:
                cid = stack.pop()
                for child in self.child_groups(cid):
                    stack.append(child.id)
                self.groups.pop(cid, None)
                if cid in self.root_order:
                    self.root_order.remove(cid)
        else:
            self.ungroup(gid)

    def expose_port(
        self,
        gid: str,
        node_name: str,
        attr_name: str,
        direction: str,
        label: str = "",
        data_type: str = "float",
    ) -> ExposedPort | None:
        g = self.groups.get(gid)
        if g is None or not node_name or not attr_name:
            return None
        d = "output" if direction == "output" else "input"
        bucket = g.outputs if d == "output" else g.inputs
        # Avoid duplicates for the exact same inner plug
        for existing in bucket:
            if existing.node_name == node_name and existing.attr_name == attr_name:
                return existing
        port = ExposedPort(
            id=_new_id(),
            label=(label or "").strip() or attr_name,
            node_name=node_name,
            attr_name=attr_name,
            direction=d,
            data_type=data_type or "float",
        )
        bucket.append(port)
        return port

    def remove_exposed_port(self, gid: str, port_id: str) -> bool:
        g = self.groups.get(gid)
        if g is None:
            return False
        before = len(g.inputs) + len(g.outputs)
        g.inputs = [p for p in g.inputs if p.id != port_id]
        g.outputs = [p for p in g.outputs if p.id != port_id]
        return (len(g.inputs) + len(g.outputs)) < before

    def rename_exposed_port(self, gid: str, port_id: str, new_label: str) -> bool:
        g = self.groups.get(gid)
        clean = (new_label or "").strip()
        if g is None or not clean:
            return False
        for p in g.inputs + g.outputs:
            if p.id == port_id:
                p.label = clean
                return True
        return False

    def reorder_root_group(self, from_idx: int, to_idx: int) -> None:
        roots = [gid for gid in self.root_order if gid in self.groups and self.groups[gid].is_root_group]
        if not (0 <= from_idx < len(roots) and 0 <= to_idx < len(roots)):
            return
        gid = roots.pop(from_idx)
        roots.insert(to_idx, gid)
        self.root_order = roots

    def sync_from_material_groups(self, mat_groups: list[dict[str, Any]]) -> None:
        """Keep top-level Graph Groups 1-to-1 synced with MaterialPanel groups (name, color, order)."""
        if not isinstance(mat_groups, list):
            return
        new_root_order: list[str] = []
        seen_ids: set[str] = set()
        for mg in mat_groups:
            if not isinstance(mg, dict):
                continue
            gid = str(mg.get("id") or "").strip()
            name = str(mg.get("name") or "").strip()
            if not gid or not name:
                continue
            color = str(mg.get("color") or "").strip()
            items = [str(x) for x in (mg.get("items") or []) if x]
            seen_ids.add(gid)
            existing = self.groups.get(gid)
            if existing is None:
                grp = self.create_group(
                    name=name,
                    parent_id="",
                    color=color or self._next_color(),
                    node_names=items,
                    gid=gid,
                )
                grp.node_names = list(dict.fromkeys(items))
            else:
                existing.name = name
                existing.parent_id = ""
                if color:
                    existing.color = color
                # Move items out of any OTHER top-level Group / Subgroup so a material never duplicates across groups
                for m in items:
                    cur_owner = self.find_group_for_node(m)
                    if cur_owner and self.top_level_id(cur_owner) != gid:
                        self.remove_node_from_all(m)
                # Ensure all direct MaterialGroup members are tracked unless already inside a subgroup
                desc = self.all_descendant_nodes(gid)
                for m in items:
                    if m not in desc:
                        existing.node_names.append(m)
            new_root_order.append(gid)

        # Keep existing root groups not yet in mat_groups? No: mirror deletions cleanly if mat_groups synced
        if new_root_order or not self.root_order:
            self.root_order = new_root_order + [
                gid for gid in self.root_order if gid in self.groups and gid not in seen_ids and self.groups[gid].is_root_group
            ]

        # If a material was explicitly removed to Ungrouped (not in any MaterialPanel group), prune it from Groups/SubGroups
        all_listed: set[str] = set()
        for mg in mat_groups:
            if isinstance(mg, dict):
                all_listed.update(str(x) for x in (mg.get("items") or []) if x)
        for gid in seen_ids:
            g = self.groups.get(gid)
            if g is None:
                continue
            g.node_names = [n for n in g.node_names if n in all_listed]
            for sg in self.child_groups(gid):
                sg.node_names = [n for n in sg.node_names if n in all_listed]

    def export_root_as_material_groups(self, existing_collapsed: dict[str, bool] | None = None) -> list[dict[str, Any]]:
        """Export top-level Graph Groups (and 1-level child Subgroups) into MaterialPanel's format."""
        collapsed_map = existing_collapsed or {}
        out: list[dict[str, Any]] = []
        for g in self.child_groups(""):
            all_nodes = sorted(self.all_descendant_nodes(g.id))
            subgroups_meta: list[dict[str, Any]] = []
            for sg in self.child_groups(g.id):
                subgroups_meta.append(
                    {
                        "id": sg.id,
                        "name": sg.name,
                        "color": sg.color,
                        "collapsed": bool(collapsed_map.get(sg.id, False)),
                        "items": sorted(self.all_descendant_nodes(sg.id)),
                    }
                )
            out.append(
                {
                    "id": g.id,
                    "name": g.name,
                    "collapsed": bool(collapsed_map.get(g.id, False)),
                    "color": g.color,
                    "items": all_nodes,
                    "subgroups": subgroups_meta,
                }
            )
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_order": list(self.root_order),
            "groups": [g.to_dict() for g in self.groups.values()],
        }

    def load_dict(self, data: dict[str, Any] | None) -> None:
        self.clear()
        if not isinstance(data, dict):
            return
        raw_groups = data.get("groups") or []
        if isinstance(raw_groups, list):
            for rg in raw_groups:
                g = GroupNode.from_dict(rg)
                if g is not None:
                    self.groups[g.id] = g
        raw_order = data.get("root_order") or []
        if isinstance(raw_order, list):
            self.root_order = [
                str(gid) for gid in raw_order if str(gid) in self.groups and self.groups[str(gid)].is_root_group
            ]
        for g in self.groups.values():
            if g.is_root_group and g.id not in self.root_order:
                self.root_order.append(g.id)
