# ChromaBudget

**A 3MF color-fragmentation auditor + micro-island cleaner for multi-toolhead printing.**

Built for the Snapmaker U1 Innovation Fund (Phase 2). Python 3 standard library
only — no dependencies, no network, runs anywhere Python 3.10+ does.

![Color islands before/after](screenshots/island-map-before-after.png)
*Render of the bundled demo data (see `samples/`), drawn cell-by-cell from the
parsed 3MF top face.*

## The problem

The Snapmaker U1's four toolheads make multi-color printing fast — but every
toolchange still costs time, a purge/wipe, and a chance of a visible seam.
Slicers decide toolchanges from the geometry you hand them, and real-world
multi-color models are often *fragmented*: dozens of tiny isolated color
islands (a few triangles of stray color from a mesh boolean, a decimated
scan, an over-eager paint bucket) scattered across the surface. Each island
forces at least one extra tool visit to deposit a few square millimetres of
plastic.

Existing tools estimate purge cost, check palette fit, or preflight the file.
ChromaBudget attacks the geometry itself: it **finds** the micro-islands,
**quantifies** the fragmentation, and **merges** the islands into the
neighbouring color they share the longest border with — before the file ever
reaches Snapmaker Orca.

## Quick start

```sh
# 1. Generate the bundled demo plate (64×64 mm, 4 colors, deliberate speckles)
python3 chromabudget.py demo samples/demo.3mf

# 2. Audit any 3MF
python3 chromabudget.py audit model.3mf
python3 chromabudget.py audit model.3mf --json
python3 chromabudget.py audit model.3mf --html report.html

# 3. Clean micro-islands into a NEW file (input is never overwritten)
python3 chromabudget.py clean model.3mf model-cleaned.3mf \
    --max-triangles 8 --max-area 6 --html clean-report.html
```

On the demo plate, cleaning at the default thresholds
(≤8 triangles **and** ≤6 mm²) gives:

```
merged 37 micro-island(s) (80 triangles) in 2 round(s)
islands 44 → 7   micro-islands 37 → 0   boundary edges 399 → 260
fragmentation 79.8 → 11.3/100
```

All four colors survive; the three deliberate 2×2-cell blocks (10.2 mm²)
also survive because they exceed the area limit — thresholds are yours to
tune. Real audit JSON/HTML from these runs is in `samples/`.

![Fragmentation dashboard](screenshots/stats-dashboard.png)

## What the audit reports

- Per color: triangle count, surface area (mm², unit-aware), island count,
  largest island, micro-island count. Colors are identified by hex, so the
  same color defined in two resource groups counts as one tool.
- **Connected components per color** — same-color triangles joined over
  shared mesh edges (union-find over the edge-adjacency graph).
- **Color-boundary edges** and total shared-border length (mm).
- **Fragmentation score** (0–100): a saturating function of *excess islands*
  (components beyond the ideal of one per color),
  `100 · (1 − e^(−excess/25))`. It is a heuristic index for comparing
  revisions of a model, not a slicer toolchange count — actual toolchanges
  also depend on layer structure and slicer path planning.
- The micro-island list (smallest first) with neighbour colors.
- Warnings: `paint_color` triangles, uncolored triangles, undefined color
  references, open/non-manifold edges, unexpanded component objects.

## How cleaning works

1. Parse `3D/3dmodel.model` from the 3MF zip: `basematerials` and
   `colorgroup` resources, mesh vertices/triangles, triangle-level
   `pid`/`pindex` with object-level fallback.
2. Build triangle adjacency from shared edges; compute same-color connected
   components.
3. A component is a micro-island only if **both** limits hold
   (`--max-triangles` and `--max-area`), so a few huge facets or a
   dense-but-large patch are never merged away.
4. Each round, merge a set of mutually non-adjacent micro-islands
   (smallest first) into the neighbour color with the **longest shared
   boundary** — the least visually disruptive choice — then recompute
   components, because merging one island can grow or connect its
   neighbours. Repeat until nothing qualifies or `--max-rounds` is hit.
5. Write the new 3MF by surgically rewriting only the `pid`/`pindex`
   attributes of changed `<triangle>` tags in the original model XML text.
   Every other zip entry (thumbnails, slicer config, metadata) is copied
   byte-for-byte, in order, with compression and timestamps preserved.

Safety rails:

- `clean` **refuses to overwrite its input** and writes via a temp file +
  atomic rename. It always works on a copy.
- Each color's largest island is protected by default, so cleaning cannot
  silently delete a color (e.g. a small logo). `--allow-eliminate-color`
  opts in to removing a stray color entirely.
- Uncolored components are never assigned a color.
- Files using Orca/Bambu `paint_color` are refused by `clean` (see Limits)
  unless you pass `--allow-painted`.

## Limits (honest ones)

- **`paint_color` (Orca/Bambu painted segmentation):** when a model is
  painted in the slicer, segmentation is stored in per-triangle
  `paint_color` attributes (a subdivided-triangle encoding), not in
  `pid`/`pindex`. ChromaBudget detects and counts these triangles and warns
  that the audit may undercount islands; `clean` refuses by default because
  rewriting `pid`/`pindex` would not change what the slicer paints.
  Decoding `paint_color` subdivision is the top roadmap item. For now,
  export with per-face material assignment to use the cleaner.
- **Component objects** (`<components>` referencing other objects) are
  reported but not expanded; the audit covers mesh objects directly.
- Adjacency is topological (shared vertex indices within an object).
  Geometrically coincident but unwelded vertices will look like separate
  islands — which, to a slicer, they often are.
- The fragmentation score and "estimated extra tool visits" are proxies.
  They rank models and revisions; they do not replace slicing.
- Thresholds are a design decision: a 5 mm² island might be an eye, a
  letter dot, or noise. Always audit first, clean a copy, and eyeball the
  result in your slicer before printing.

## Repository layout

```
chromabudget.py                 the tool (CLI: audit / clean / demo)
samples/                        demo 3MF + cleaned 3MF + real audit JSON/HTML
screenshots/                    renders of the demo data (+ generator script)
tests/test_chromabudget.py      13 stdlib unittest tests
```

Run the tests:

```sh
python3 -m unittest discover -s tests -v
```

They cover parsing (colorgroup, basematerials, object-level fallback,
`paint_color` detection), area/unit scaling, components and boundary edges,
cleaning reducing island count, byte-identical preservation of untouched zip
entries, input immutability, and the color-protection rail.

## Roadmap

- Decode Orca/Bambu `paint_color` subdivision so painted models can be
  audited and cleaned in place.
- Per-layer island analysis (toolchanges happen per layer; a surface island
  spanning many layers costs more than its area suggests).
- Snapmaker Orca integration: run as a pre-slice check and surface the
  fragmentation score next to the toolchange estimate.
- "Budget mode": given a target island/toolchange budget, pick thresholds
  automatically and show the visual cost of each merge.

## License

MIT — see [LICENSE](LICENSE).
