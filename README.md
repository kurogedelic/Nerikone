# Nerikone

Open-source 3D CAD for designers: direct modeling on an exact NURBS / B-rep kernel, with a parametric timeline
and an MCP server so AI agents can model too. **Beta (v0.1.0-beta): expect rough edges; saved documents may not open in later versions.**

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r nerikone/requirements.txt
.venv/bin/python nerikone/server.py      # http://localhost:8765
```

One request may take 180 seconds (60 on the web version; `--time-limit N` changes it, `0` turns it off). A request that runs
over, or a kernel crash, costs only that request: a small supervisor process replaces the server, which comes back with every
document as it was just before, and the viewer says what was stopped (the undo history starts again).

While changing the code, add `--reload`: the server restarts when the Python files change and keeps the open document
(for the viewer files, reloading the page is enough).

Tests (kernel commands, document, file I/O, API and server, the viewer's JavaScript; the browser build's kernel too
once `tools/build-web-local.py` has fetched its packages):

```bash
.venv/bin/pip install pytest && .venv/bin/python -m pytest      # NERIKONE_FUZZ=1 adds the slow fuzz values
```

Web version (one document per visitor, with upload and size limits):

```bash
docker build -t nerikone . && docker run -p 8080:8080 nerikone      # http://localhost:8080
```

On Render's free plan: sign in with GitHub, New > Blueprint, pick this repository (`render.yaml`). It sleeps when idle.


## Use

`examples/house.nrk` is a small house built on variables (open it, then change W, D, H ... in the inspector with
nothing selected: walls, openings and roof follow).

- `P` push/pull: click a flat face or a sketched shape, move, click (or type a distance); pulling adds, pushing cuts,
  double-click repeats the last distance. Tap Option to toggle `+`: the starting face stays as edges (stack a new segment). In move (`G`), `+` copies instead (right: fillet, left: chamfer) / a body directly.
- `A` add · `G` `R` `S` move / rotate / scale (`X` `Y` `Z` to lock an axis, type a number) · `Alt+R` `Alt+C` `Alt+P` sketch shapes
  · `M` ruler · `D` dimension (two points, then where the line goes; `X` `Y` `Z` measure along one axis; saved in the document) · `O` orbit tool (pan / zoom tools in the toolbar) · `F3` search · `F1` all shortcuts (remappable).
- `L` line: click points (`A` makes the next segment an arc); joining the start closes it into a face. A line from one
  side of a face to the other splits the face; select that line and press `G` (`Z`) to raise it into a roof ridge. The pointer snaps to
  edge ends, midpoints and edges. Offset (`Alt+O`), mirror, pattern, split, sweep, draft, section view (`Alt+X`),
  work planes, measuring and interference checks (`I`) are in the toolbar.
- Select a flat face for **Drill a hole** (plain, counterbore or countersink; through or to a depth) and, under More, **Place text**
  (Lato; the server also uses the system's Japanese font): push/pull the letters to raise or engrave them. The Add menu also has
  slots, regular polygons and ellipses as sketches.
- Under More for a selected body: **Deform** (twist, bend or taper along X / Y / Z), **Thicken** a surface into a solid, and
  **Separate** a body into its pieces. `Shift+H` hides everything but the selection (again: back); `Alt+Z` shows zebra
  stripes, to see where faces do not meet smoothly.
- Click a History item (or select a body) to change its dimensions in the inspector; the model rebuilds.
- The right column stacks three panels: Items (the bodies, `Shift+N`), Info (the inspector, `N`: parameters, size, material and
  measurements of the selection, or the document when nothing is selected) and History (the timeline). Click a title to fold a
  panel away; drag the edges to resize. The document name in the top bar opens file and unit commands; the desktop app also
  has them all in its menu bar.
- English or Japanese: the globe button in the top bar.
- Files: drop STEP / STL / WRL / `.nrk` on the window; export STEP, STL, 3MF, OBJ, GLB, USD, WRL, and 2D drawings (SVG / DXF). The work is autosaved in the browser.

## In the browser, without a server

`python3 tools/build-web-local.py` builds `dist-web/`: the viewer plus the kernel running in your browser (SMLib compiled
to WebAssembly, with Python through Pyodide). Serve it from any static host (`python3 -m http.server -d dist-web`); the
documents never leave the visitor's machine. The first load downloads about 30 MB. Every command and export works the
same as on the server. GitHub Pages builds it from this repository (`.github/workflows/pages.yml`).

## AI agents

With the app running, `.mcp.json` registers `nerikone/mcp_server.py` for MCP clients; their edits show up live.
In browsers that support WebMCP, the page offers the same commands as tools (this is also how an agent reaches the browser build). See [AGENTS.md](AGENTS.md).

## Licence and thanks

Apache-2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE)).

Built on the SMLib kernel that NVIDIA opened up as [USD BRep](https://github.com/NVIDIA-Omniverse/usd-brep), used
through [smlibpy](https://pypi.org/project/smlibpy/) by AWV Informatik. サンキュー革ジャン 🧥
Icons: the [Fukiai](https://github.com/hugelton/Fukiai) icon font and Tabler Icons (both MIT).
Nerikone is independent and not affiliated with or endorsed by either.

### `.scad` script import

Drop one or more `.scad` files into the viewer, or use **Import**. Files dropped together are imported as one bundle: the
main file (the one no other file includes) plus what it `include`s or `use`s. The server and the browser build use the same
bounded interpreter (no Python evaluation, no file access; everything else is refused with a reason). The source is stored in
the `.nrk` document; importing creates one rebuildable B-rep history step with one body per top-level solid. Units follow
the document's units (`.scad` coordinates have no declared units). A failed import leaves the document unchanged.

Supported: numbers, booleans, strings, vectors, ranges, list comprehensions (`for`, `if`, `let`, `each`), the usual operators,
`function` and `module` (default and named arguments, `children()`), `for` / `if` / `let`, `include` / `use`, math functions
(`sin cos tan asin acos atan atan2 sqrt abs min max floor ceil round pow exp ln log sign len concat str chr ord norm cross search lookup rands`),
function literals (`function (x) x * 2`, passed around and called),
`cube sphere cylinder` (frustums too) `polyhedron`, `text` (in the kernel's own font, Lato, with exact outlines; `size` `halign` `valign` `spacing` `direction`; the `font` name is not looked up,
except that a name containing "pixel" picks a small built-in pixel font, which also draws text the kernel's font has no letters for), `circle square polygon` (with holes), `translate rotate scale resize mirror multmatrix color`
(rotations and moves for `multmatrix`), `union difference intersection`, `hull` (2D; 3D by the convex hull of the tessellated shapes,
exact arcs for upright cylinders of one height), `minkowski` (with a sphere or a circle: an exact rounded offset of any shape;
an upright cylinder around a straight-sided prism: exact; other convex shapes: the hull of their corners), `projection`
(`cut = true`: the exact section at z = 0; otherwise the shadow, from the tessellation, so curved outlines become short lines), `offset`, `linear_extrude` (height, center, twist, scale: one number exactly, `[x, y]` by a ruled loft), `rotate_extrude`.

Modifiers: `*` disables, `%` (background) is left out of the result, `#` only highlights, `!` makes that part the whole result.
Not supported: `import` and `surface` (they read other files). `rands` without a seed uses a fixed one, so an import always
rebuilds the same shape. Limits: 100 KB per file, 50 files, a step budget and 120 seconds per import. Curved shapes are
built as exact curved faces rather than the coarse polygons the language's own previews use, so volumes can differ by about 1 %.
