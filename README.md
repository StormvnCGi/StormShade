# StormShade — Modern Shader Graph for Maya (Redshift Edition)

A lightweight, high-FPS, standalone Hypershade replacement for **Autodesk Maya 2022–2026** (`PySide6` / `PySide2` + `OpenMaya 2.0`), built by **Stormvn** with **Redshift** as the default workflow — zero external dependencies, zero AEtemplate lag, and **1-click online auto-updates**.

> **Version:** `v2.0.2` · **Compatibility:** Maya 2022–2026 (Windows) · **Renderers:** Redshift (default), StormRender, Arnold, V-Ray, OpenPBR, StandardSurface, Lambert/Blinn/Phong · **Guide:** [Tiếng Việt / English INSTALL_GUIDE.md](INSTALL_GUIDE.md)

<img width="2214" height="1093" alt="StormShade Full Interface" src="https://github.com/user-attachments/assets/f76760ba-7ec7-458a-9dd1-d5c60ccbbbb5" />

---

## StormShade v2.0.2 — Patch Release

### What's Fixed
- **Hide `groupId` / `groupParts` on Show:** Added `"groupId"` and `"groupParts"` to `IGNORED_NODE_TYPES` in `maya_bridge.py` so clicking **Show** no longer pulls internal Maya face-assignment nodes attached to `shadingEngine.groupNodes`.
- **Delete Empty Groups Button:** Added a compact **Delete Empty Groups** button (`folder×` icon) next to Refresh in the **Scene Materials** panel (and in the right-click context menu of Groups / empty space). Recursively removes empty Groups/SubGroups with 0 existing scene nodes, syncs `GroupStore`, `MaterialPanel`, `GroupBreadcrumbBar`, and `Root` overlay, and supports Undo.

**Full Changelog**: https://github.com/StormvnCGi/StormShade/compare/v2.0.1...v2.0.2

---

## StormShade v2.0.1 — Bug Fix Release

### What's Fixed
- **`StormColorLayer` Inspector Layout:** Added MEL integer `for`-loop unrolling (`_unroll_mel_for_loop`) in `ae_template.py` so `Layer 1` – `Layer 7` render identically to Maya's Attribute Editor, plus `CONDITIONAL_VISIBILITY` rules tied to `Advanced Overlay Options`.
- **Clean Reference / Link Behavior:** Stopped auto-spawning cluttered `Auto-Link` cards across unrelated Groups — manual `Reference / Link` cards appear only when explicitly added (with vertical stacking so multiple cards never overlap).
- **`Move Source Node into This Group`:** Added right-click action on Reference cards to pull a stray node back into the active Group in 1 click (and auto-clean empty source Groups).
- **No Duplicate Root Group Names:** Auto-created Groups at `Root` now append `_2`, `_3`, ... if the name already exists.
- **`Multi-Show` & `Single-Show` 1-Hop Ref:**
  - Selecting **multiple materials** (`Ctrl+Click` / `Shift+Click`) → **Show** renders all selected materials & shared nodes as **real nodes** (no Ref cards, no Group ownership mutation).
  - Selecting a **single material** → **Show** displays only that material's network plus at most **1-hop** immediate cross-group `Ref` cards (e.g. `blendMaterial`), never cascading into other layers.

**Full Changelog**: https://github.com/StormvnCGi/StormShade/compare/v2.0.0...v2.0.1

---

## StormShade v2.0.0 — Major Release

### What's New (since `v1.066`)

#### Hierarchical Groups & SubGroups (Houdini / MaterialX Style)
- **100% UI-Only Group Hierarchy (`Root ▸ Group ▸ SubGroup`):** Stored in Maya scene `fileInfo` (`novashade_groups`) with **zero extra DG nodes** — completely clean for Redshift, StormRender, Arnold, and V-Ray.
- **Pure MaterialX `Root` Canvas:** Displays top-level Group container cards with amber `Root` accent, synced 1–1 with the left **`SCENE MATERIALS`** panel.
- **Directional Marking Menu & Navigation:** Hold RMB for quick actions (**`W`** = `Out Group` / `Out Sub`, **`E`** = `Go In Sub` / `Go In Group` / `Go to Source`), custom Group colors, Undo/Redo support, and strict ownership on drag.
- **Virtual Pass Dots & Live Wires:** Smooth in-place virtual wire updates across Group/SubGroup boundaries and Display Modes `1 / 2 / 3`.

<p align="center">
  <img src="docs/v2_root_groups.png" alt="StormShade v2.0 Root Level Groups" width="860" />
</p>

#### Cross-Group Reference / Link System
- **Bi-Directional `Auto-Link` Cards:** Automatically discovers and renders both **incoming** (`local → external`) and **outgoing** (`external → local`) wires across Groups so intermediate nodes never appear disconnected.
- **Manual `Add Reference / Link...` with Live Search:** Filter nodes across other Groups and ungrouped **`[Scene]`** materials/`shadingEngine`s with keyboard navigation (`↑`/`↓`, `Enter`, double-click) — PySide2 & PySide6 compatible (`exec_dialog`).
- **Input-Only `shadingEngine` References:** Properly exposes `surfaceShader`, `displacementShader`, and `volumeShader` inputs (no fake `outColor`), supports wiring, full Inspector editing, and **`Replace Reference Target...`** in place.
- **Custom Input & Output Ports on References:** Right-click any Reference card → **`Add Input Port...`** / **`Add Output Port...`** to expose any connectable Maya attribute (persisted in scene `fileInfo`).
- **Mode 2 (`Connected Only`) Virtual Wire Preservation:** Ports wired via Group boundaries, `SubGroup`s, or `ReferenceNodeItem`s remain visible when collapsing nodes to Mode 2.

<p align="center">
  <img src="docs/v2_reference_links.png" alt="StormShade v2.0 Bi-Directional Auto-Link References" width="860" />
</p>

<p align="center">
  <img src="docs/v2_group_graph.png" alt="StormShade v2.0 Group Graph with Redshift & Auto-Links" width="860" />
</p>

#### Inspector, Renderer Parity & UX Polish
- **Auto-Detected Renderer Sections:** Automatically exposes Redshift, StormRender, Arnold, and V-Ray sections (including `Material ID`s) on `shadingEngine` nodes.
- **`StormMaterial` Presets & `StormNoise` Visual Picker:** Full Preset menu support and interactive noise thumbnail grid matching Maya AE.
- **Smart File Path Browse Icon:** Monochrome Maya-style folder button next to `vdbPath`, `fileTextureName`, HDRI, and other path attributes with smart file filters (`*.vdb`, `*.exr`/`*.hdr`, images).
- **Maya / USD UFE Selection Sync:** Seamless selection/clear synchronization between StormShade and Maya Viewport/Outliner including USD prim materials.
- **UI & Performance Polish:** Maya-native neutral gray chrome (`Saturation = 0`), non-collapsible Material Panel splitter (`200–420 px`), `DeviceCoordinateCache` on Group/Boundary/Reference cards, and debounced `fileInfo` saves for smooth 60fps panning & dragging.

### How to Install / Update
- **Already on `v1.02+` (including `v1.066`)?** Open **`Help → Check for Updates...`** inside StormShade and click **`Update Now`**.
- **New install:** Download **`StormShade_v2.0.0.zip`**, extract to any permanent writable folder, and drag-and-drop **`install_to_maya.py`** into the Maya Viewport.

**Full Changelog**: https://github.com/StormvnCGi/StormShade/compare/v1.066...v2.0.0

---
## StormShade v1.04

### What's New
- Fixed intermittent selection marquee flickering when dragging inside the graph
- Fixed Ctrl+RMB knife-cut (and Alt+RMB zoom) accidentally opening the context menu
- Added collapsible Cinema 4D-style Material Groups/Folders in the Scene Materials sidebar (saved per Maya scene)
- Added user-adjustable Options -> Property Zoom Threshold to keep node properties visible when zoomed out

### How to Install / Update
- **Already on v1.02+?** Open **`Help → Check for Updates...`** inside StormShade and click **`Update Now`**.
- **New install:** Download **`StormShade_v1.04.zip`**, extract to any permanent writable folder, and drag-and-drop **`install_to_maya.py`** into the Maya Viewport.


**Full Changelog**: https://github.com/StormvnCGi/StormShade/compare/v1.03...v1.04

## What's New in v1.03
- **Multi-Select Material Browser & Independent Graph Editor:** Select multiple materials (`Ctrl+Click` / `Shift+Click`) without overwriting your active graph. Single-click selects only; **double-click** opens any material directly in a **new tab**.
- **`Graph In+Out` Toolbar Button:** Full bi-directional network traversal including intermediate downstream nodes (`RedshiftSprite`, `RedshiftMaterialBlender`, `RedshiftRaySwitch`, `shadingEngine`) with automatic overlap protection and zero leakage through shared `place2dTexture` nodes.
- **`Remove Sel` Toolbar Button:** Remove selected nodes from the current graph view while keeping them safely inside the Maya scene (`Clear` remains intact).
- **1-Click `Blend Selected Materials`:** Right-click 2+ selected materials (in sidebar or graph) to automatically create and wire a `RedshiftMaterialBlender` / `aiMixShader` / `VRayBlendMtl`.
- **Drag-and-Drop Insert Node on Wire:** Drag an unconnected node onto any wire to splice it inline (`src → node → dst`) in a single Maya Undo chunk.
- **Missing Texture Alerts & Tools:** `file` and `aiImage` nodes highlight missing textures with a red border and **`MISSING TEXTURE`** badge, plus right-click **`Relink Texture...`** and **`Reveal in Explorer`**.
- **Arnold & V-Ray Parity:** Direct thumbnail preview on Arnold `aiImage`, `VRayBumpMtl` quick-map bump support, renderer-aware empty-canvas context menu, and clean `About StormShade` dialog.

---

## Key Features (v1.03)

### Crisp 1:1 Node Rendering & Ultra-Smooth Viewport
- **Exact-LOD Native Hinted Text:** Nodes bake dynamically at your exact zoom & screen DPR with `PreferFullHinting` and integer pixel-snapped blitting — razor-sharp titles, subtitles, port labels, and texture previews at every zoom level (`0.15×` – `2.50×`).
- **Sub-Millisecond Pan & Drag:** `< 1 ms/frame` cached viewport rendering with interactive zoom settling (`110 ms`) and deferred Inspector updates so clicking and dragging nodes never stutters.
- **Zero OpenGL Conflicts:** Pure Qt raster `QGraphicsView` — fully safe alongside Viewport 2.0 and Redshift IPR.

<p align="center">
  <img src="docs/stormshade_nodes.png" alt="StormShade Crisp 1:1 Redshift Nodes" width="760" />
</p>

### Houdini-Style Node Display Modes (`1 / 2 / 3`)
- **`1` — Compact:** Header bar only (`46 px`) with consolidated side In/Out dots for massive networks.
- **`2` — Connected Only *(Default)*:** Shows only connected or `+`-pinned ports (plus live `file` thumbnails & `ramp` gradients). Shrinks a `RedshiftStandardMaterial` from `659 px` down to `131 px` (~80% cleaner at `100%` zoom).
- **`3` — Full Ports:** Expands all common ports with inline color swatches and numeric badges.

### Fast Shader Authoring Workflow
- **Sticky Click-to-Wire & Magnetic Snap:** Click any port socket once — the wire follows your cursor and snaps magnetically to compatible ports (color-to-scalar opens an `R/G/B/A` channel picker). Pan smoothly with **MMB** even mid-wire without moving nodes; click empty space / `Esc` / `RMB` to cancel.
- **Expandable Channels & Hidden Ports:** Click `[+]` / `[-]` next to color/vector/UV ports to expand `R/G/B` or `U/V`. Click the header **`Other`** edge dots to browse and wire any hidden Maya attribute, or click **`+`** on the header to pin/unpin ports.
- **`Tab` Quick Search + History & ★ Favorites:** CamelCase/acronym fuzzy matching (`rsm` → `RedshiftStandardMaterial`, `rsb` → `RedshiftBumpMap`, `rscc` → `RedshiftColorCorrection`), persistent history (`prefs/novashade_history.json`), and automatic wiring when pressed mid-connection.
- **5-Tab Scene Browser (`Mat | Tex | Util | SG | Light`):** LMB/MMB drag nodes straight into the graph (`Shift + Drop` brings the full upstream network).
- **Maya AE-Matched Quick Inspector:** Native Qt Curve & Ramp editors, MMB drag-and-drop node connections onto attribute rows, right-click menu (`Set/Delete Key`, `Expression`, `Copy/Paste Value`, `Reset to Default`, `Lock/Unlock`), and **`Presets ▾`** (Replace / Blend / Save).
- **Multi-Tab Graph & Full Session Persistence:** Open multiple shader tabs (`Ctrl+T` / `Ctrl+W`). Tabs, node positions, Backdrops, `1/2/3` display modes, pinned ports, camera zoom/center, and active Inspector node auto-save to Maya scene `fileInfo` without dirtying Maya's Undo queue.
- **Smart Graph Utilities:** `Ctrl+F` Graph Search, `L` Backdrop-aware Auto Layout, `Shift+B` color-coded Backdrops, `S` Solo/Preview node, `Ctrl+RMB` Knife Cut, `Ctrl+Z` / `Ctrl+Shift+Z` Undo/Redo synced with Maya, and Explorer image drag-and-drop (auto-creates `file` + `place2dTexture` with `sRGB` / `Raw` detection).

### 1-Click Online Auto-Updates
- Check and install new releases directly inside Maya via **`Help → Check for Updates...`** — powered by GitHub Releases with **`SHA-256` verification**, Zip Slip protection, automatic rollback backup, and live hot-reload (no Maya restart needed).

---

## Installation

> **You can extract StormShade to ANY permanent writable folder** (e.g. `D:\Tools\StormShade` or `C:\MayaTools\StormShade`). You do **not** have to match any fixed path! Just avoid read-only folders like `C:\Program Files` so automatic updates can write cleanly.

### Method 1: Drag & Drop into Maya *(Recommended — Zero Code)*
1. Download **`StormShade_v1.03.zip`** (or the latest release) from **[Releases → Latest](https://github.com/StormvnCGi/StormShade/releases/latest)**.
2. Extract the `.zip` into any permanent folder you like (for example: `D:\Tools\StormShade`).
3. Open **Autodesk Maya** and switch to the **Shelf tab** where you want the button.
4. Drag and drop **`install_to_maya.py`** directly into the **Maya Viewport**.
5. Maya automatically detects your folder path, adds the **`SHADE`** button to your Shelf, saves your Shelves, and launches **StormShade**.

> **Note:** Do not move or delete the extracted folder after installing. If you ever move it, simply drag and drop `install_to_maya.py` from the new location into Maya's viewport to update the `SHADE` button.

### Method 2: Copy into Maya's `scripts` Folder
1. Copy the **`novashade`** subfolder into `Documents\maya\scripts\novashade` *(or `Documents\maya\<version>\scripts\novashade`)*.
2. In Maya's **Script Editor** (**Python** tab), run:
   ```python
   import novashade
   novashade.launch()
   ```

### Method 3: Launch from Any Custom Folder (Script Editor)
Run this in Maya's **Script Editor** (**Python** tab), replacing the path with the folder where you extracted StormShade:
```python
import sys
p = r"C:\path\to\StormShade"  # Replace with your extracted folder
if p not in sys.path:
    sys.path.insert(0, p)

import novashade
novashade.launch()
```

---

## Automatic Updates

1. Inside StormShade, open **`Help → Check for Updates...`**.
2. If a newer version is available on GitHub Releases, click **`Update Now`**.
3. StormShade downloads, verifies `SHA-256`, backs up the current install, updates the files, and hot-reloads right inside Maya.

*(Optional: keep **"Check automatically on startup (once per day)"** checked to get a non-intrusive `Update vX.XX` pill in the bottom-right status bar whenever a new release ships.)*

---

## Essential Shortcuts

| Shortcut / Action | Description |
| :--- | :--- |
| **`1` / `2` / `3`** | Switch node display mode (**Compact** / **Connected Only** / **Full**) on selected nodes or whole graph |
| **`Tab`** | Quick Search + History & Favorites (auto-connects when pressed mid-wire) |
| **`Ctrl + F`** | Find & jump to any node or Backdrop inside the current graph |
| **`LMB Click` Port → Port** | Sticky click-to-wire with magnetic snap (`Esc` / `RMB` / click empty space to cancel) |
| **`MMB Drag` / `Alt + LMB`** | Pan graph (also works smoothly while wiring) |
| **`Wheel` / `Alt + RMB`** | Zoom graph |
| **`MMB Drag` Node → Inspector** | Inspect node or drop directly onto an attribute row to connect |
| **`A` / `F`** | Frame All / Frame Selected |
| **`L`** | Backdrop-aware Auto Layout |
| **`S`** | Solo / Preview selected node in Viewport |
| **`Ctrl + RMB Drag`** | Knife-cut wires |
| **`Ctrl + Z` / `Ctrl + Shift + Z`** | Undo / Redo synced with Maya |
| **`Ctrl + C` / `Ctrl + V` / `Ctrl + D`** | Copy / Paste / Duplicate nodes |
| **`Shift + B`** | Create color-coded Backdrop around selection |
| **`Ctrl + T` / `Ctrl + W`** | New Tab / Close Tab |
| **Drag & Drop Image Files** | Auto-create `file` + `place2dTexture` with `sRGB` / `Raw` color space |

---

## Full Bilingual Guide
See **[INSTALL_GUIDE.md](INSTALL_GUIDE.md)** for complete **Tiếng Việt** and **English** instructions.

---

## Donate via PayPal
If you find **StormShade** helpful in your Maya workflow, you can support ongoing development via **PayPal**:
- **PayPal:** `stormvn.tqd@gmail.com`
