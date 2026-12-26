# MCP_CAD Tools Reference

Per-tool documentation for the MCP tools exposed by `MCP_CAD` (call `list_capabilities()` for the authoritative live count and list — prose counts drift). Use this as the canonical reference when:

- An LLM session needs to pick the right tool for a user intent.
- A user is debugging why an operation did not behave as expected.
- A developer is adding a new tool and wants to match the existing patterns.

The authoritative source for tool behavior is `src/mcp_cad/server.py` (the `@mcp.tool()` decorators) and `src/mcp_cad/solidworks.py` (the Protocol + implementations). This document mirrors what's there and adds workflow context that doesn't fit in a docstring.

**For programmatic access:** call `list_capabilities()` from any MCP session — it returns the live structured catalog.

---

## Tool lanes (where to look)

The tools are grouped by function:

1. **Automation / batch** — many-file custom-property, export, health, and BOM operations over a fileset via `record_batch_job` → `run_batch_job`. The optional **macro/codegen lane** (`record_macro_job` → `run_macro_job`) executes arbitrary VBA via `RunMacro2` and carries substantially greater risk. COM legs are host-unverified unless noted. See `docs/AUTOMATION_LANE.md`.
2. **Assembly orchestration + configurations** — skeleton/insert/mate, `record_assembly_plan` → `run_assembly_plan`, configurations. The shipped substrate (see `DESIGN_GUIDE.md`).
3. **Part design (substrate)** — sketch / extrude / cut / pattern primitives + `build_*` composites (see `DESIGN_GUIDE.md`).
4. **Variant families** — `build_variant_family` + expression-driven profile coordinates (one solved design replays at any size).
5. **Library reuse** — `build_part_index` → `query_part_library`.
6. **Verification** — `verify_build_report`, `get_feature_inventory`, `list_faces` / `list_edges`, `capture_views`.
7. **Legacy: generate-from-spec** — `record_drawing_spec` → `compile_feature_plan_from_drawing_spec` → `run_feature_plan`. Builds a part from a structured spec and enforces its `internal_features`. The retired `render_pdf_page` tool is not part of the current surface.

### Legacy generate-from-spec workflow

- `record_drawing_spec` stores a structured interpretation as local data: source, archetype, grounded/derived/assumed/missing dimensions, features, `internal_features` (typed bores/grooves/threads), assumptions, confidence.
- `compile_feature_plan_from_drawing_spec` converts supported archetypes (`axisymmetric_revolved`, `extruded_closed_profile`, `plate_hole_pattern`; else `custom` with explicit feature `tool` entries) into auditable MCP tool steps without mutating SolidWorks; `run_feature_plan` executes the compiled plan in one approved pass.
- `verify_build_report` combines bbox, optional mass/volume, optional feature count, optional renders (`capture_view_names=[...]` returns them INLINE — the report JSON plus one image block per view, in one result), and — when a spec carries `internal_features` — an `internal_features_check` reconciling each recorded bore/groove against the built feature tree (matched / mismatched / missing). It also returns `occluded_features`: every cut whose interior an iso render can't see, labeled `confirmed-by-geometry` (a through bore corroborated by a cylindrical face) or `UNVERIFIED-by-render` (a blind/occluded bottom — needs a section render). Advisory: never flips `ok`. Build fidelity, not interpretation. `get_feature_inventory` (§10) is the one-shot whole-tree version.
- `verify_build_report(compact=True)` (the default) omits null/empty fields and, on a clean part (no cuts, no recorded internals, every check passing), the constant `caveats` / `bores` / `occluded_features` / `recommended_section_views` blocks and a passing `bbox_check`'s caveats — an absent key means empty / not applicable. `compact=False` returns the full report; the report registry always keeps the full one.

---

## Batch speed-ups and part math

Tools that replace throwaway scripts while a part is being built:

- **`profile_properties(segments, variables=None, depth_mm=None, revolve_axis=None)`** — read-only, no SolidWorks. Exact area / centroid / perimeter / bbox of a closed profile in the `build_closed_profile` segment format (true arcs), extrude volume (`depth_mm`) or 360° revolve volume by Pappus (`revolve_axis={axis, at_mm}`, `at_mm` required). Two-segment loops (line + arc D-shape, two-arc circle) are valid here, unlike the `build_*` composites (≥3). A self-computed number is a consistency check, not proof — source-given numbers gate.
- **Expressions** (`variables` in profiles and batches) accept `sqrt, sin, cos, tan, asin, acos, atan, atan2, hypot, radians, degrees, abs, min, max` and `pi` (radians), on a strict whitelist. An expression is ≤500 chars; every literal, variable and intermediate result must be finite; overflow/recursion is a clean error (in a batch: an in-band `ok:false`, nothing applied).
- **`execute_batch(variables=…, ops_path=…, ops_sha256=…)`** — numeric op args may be expressions over `variables` (resolved before pre-flight, so every backend receives plain numbers); `ops_path` loads the op list from an ABSOLUTE, local `.json` file (no UNC / `\\?\` / `\\.\` / `\??\`; a list or `{"ops": [...]}`, ≤5 MB; exactly one of `ops`/`ops_path`). The approver sees only the path, so every result from an `ops_path` call (success or failure) carries `ops_loaded: {path, sha256, count, tools}`. `ops_sha256` (only together with `ops_path`) pins the approved bytes: if the file's sha256 differs, the call returns `{ok:false, error, applied:0, ops_loaded}` before the ops' expressions are resolved, before pre-flight and before any SolidWorks call — nothing runs; re-preview and re-approve. The summary includes `volume_mm3` (or `sketch_open` when a sketch is still open); `verify="none"` skips all the summary reads, the mass read included.
- **`create_circle(circles=[[cx, cy, r], …])`** — several circles in one call/sketch; validated before drawing (a non-finite center/radius or a non-positive radius is rejected before the backend — single-circle calls too); a partial failure says how many landed and why.
- **`new_part(material=…)`** — applies the material right after creation via the alias-aware path; on failure the part still exists and the result carries `material_error`.

## Conventions

### Units

- **Lengths**: millimeters (mm) at the Protocol surface. Conversion to meters happens *only* inside `WinComSolidWorksClient` via `_M_PER_MM = 0.001` (`solidworks.py:71`).
- **Angles**: degrees at the Protocol surface. Conversion to radians happens at the COM boundary. The set of dimension parameters that are stored as angles by SolidWorks is `_ANGLE_DIM_PARAMS` (`solidworks.py:106`): `(Revolution, D1)`, `(CutRevolve, D1)`, `(Chamfer, D2)`, `(Extrusion, D2)`, `(Cut-Extrude, D2)`.

### Plane names — SolidWorks UI-locale aliases

Tools that accept plane names (`create_sketch`, `create_reference_plane`, `mirror_feature`, `build_rectangular_pocket`, `build_flange_boss`, `add_bolt_circle`) accept **both** the English aliases and the localized SolidWorks UI names (e.g. a Spanish-language install):

| English alias (lowercase) | Localized UI name (Spanish-language install) |
|---|---|
| `front` | `Alzado` |
| `top` | `Planta` |
| `right` | `Vista lateral` |

User-created reference planes return as `Plane1`, `Plane2`, … (`Plano1`, `Plano2`, … on a Spanish-language install) and are accepted everywhere a default-plane name is.

### Sketch primitive center coords — dual input

`create_circle` and `create_arc` accept either the short form (`cx_mm`, `cy_mm` — historical) or the long form (`center_x_mm`, `center_y_mm` — matches the composites: `add_bolt_circle`, `build_rectangular_pocket`, `build_flange_boss`, `build_threaded_boss`). The long form is kwarg-only. Pass one name per axis; passing both raises `ValueError`. The Mock / WinCom layer still receives the canonical `cx_mm`/`cy_mm` — the alias is resolved in the server wrapper only.

| Short (positional or kwarg) | Long (kwarg-only alias) |
|---|---|
| `cx_mm` | `center_x_mm` |
| `cy_mm` | `center_y_mm` |

```python
create_circle(0, 0, 4.25)                                  # short, positional
create_circle(center_x_mm=0, center_y_mm=0, radius_mm=4.25)  # long
```

### View names for `capture_views` — aliases

`capture_views` accepts both short and long spellings of the standard SolidWorks views. The captured PNG basename echoes the user-passed key, so `views=["isometric"]` writes `isometric.png` (same camera as `iso.png`; the alias only affects the lookup).

| Short | Long |
|---|---|
| `iso` | `isometric` |
| `trimet` | `trimetric` |
| `front` | (no alias) |
| `top` | (no alias) |
| `right` | (no alias) |

The default-views tuple stays `("iso", "front", "top", "right")` — adding aliases doesn't change default behavior.

### Localized SOLIDWORKS identifiers

SOLIDWORKS-generated entity names depend on the installed UI language. Runtime
returns may therefore contain localized prefixes such as `Saliente-Extruir<n>`,
`Cortar-Extruir<n>` / `Cut-Extruir<n>`, `Chaflán<n>`, `Redondeo<n>`,
`Croquis<n>`, `Plano<n>`, `Eje<n>`, `LPattern<n>`, `CirPattern<n>`, or
`Simetría<n>` / `Mirror<n>`. Pass returned names back verbatim; do not translate
or synthesize them.

### Error message format

The current runtime emits a Spanish message followed by `\n[en: <English>]`,
produced by `_bilingual()` (`solidworks.py:21`). This is retained here as an exact
description of current behavior. User-visible errors describe the SOLIDWORKS UI
operation rather than exposing raw COM method names.

Example:

```
Could not save 'Part1' to 'C:\bogus\path.SLDPRT'. Check: the extension matches the doc type (.SLDPRT/.SLDASM/.SLDDRW), the folder is writable, and the file isn't open elsewhere.
```

An in-band batch runtime failure (`execute_batch`'s rolled-back `{ok: false, error: …}`) carries the error as `{"type": <exception type>, "message": <English text>}` — the same shape on every backend (mock, COM, add-in). A pre-flight or `ops_sha256` refusal (nothing applied) carries `error` as a plain English string.

### Mutation receipt (default ON) — `MCP_CAD_RECEIPT`

By default the core part-geometry mutators — `extrude_sketch`/`extrude_cut`, `revolve_sketch`/`revolve_cut`, `sweep_sketch`/`sweep_cut`, `fillet`, `chamfer`, `shell_part`, `hole_wizard`, `linear_pattern`, `circular_pattern`, `mirror_feature` — append a `"receipt": {"feature_count": <n>}` block to their result dict. Set `MCP_CAD_RECEIPT=0` to disable. The count is read from live state (`get_active_part_info`) **after** the mutation, server-side, providing an independent per-step readback.

- **The receipt IS the per-step readback.** A mid-build `get_active_part_info` call after each mutator is now redundant — check `receipt.feature_count` moved as expected and continue. Reserve separate reads for anomalies (missing receipt, unexpected count) and keep the mandatory END-of-build `verify_build_report`/render, which independently re-reads everything.
- **`feature_count` only.** The mock bbox is a constant and a value edit (`modify_dimension`) leaves the envelope unchanged, so size carries no signal — `modify_dimension` is deliberately NOT stamped.
- **Best-effort.** A read failure, or an active *assembly* (no part), simply yields no `receipt` and never breaks the mutation it reports — a missing receipt means read the state yourself, not that the mutation failed.

For genuine multi-op work, prefer `execute_batch` / `build_part_dsl` (one round-trip + all-or-nothing rollback) or `run_feature_plan` (one deferred-rebuild pass; a failed step stops the plan and leaves the earlier steps in place, no rollback) over N separate mutator calls — it is faster and removes the multi-call cancel-and-fabricate surface.

**`execute_batch` result shape.**
- **Pre-flight:** every op is validated (allow-list + args bound to its Protocol signature) before any SolidWorks call; a bad op returns `{ok:false, failed_index, failed_tool, failed_op, error, applied:0}` with nothing applied (`error` is a plain string here). An edge `selector` with `scope` `'new'`/`'last_feature'` passes only when the batch runs in the add-in; the mock/COM loops reject it here. A batch may not change a sketch that existed before it (the rollback deletes only what the batch created): `edit_sketch` is refused, and a drawing op (lines, circles, sketch dimensions/relations...) must come after a `create_sketch` / `create_sketch_on_face` in the same batch. Change an existing sketch with single calls.
- **`detail="summary"` (default):** `{ok, count, created:[feature names, in op order], rebuilt, summary?, reads?, selector_matched?, notes?}` — `summary` is the cheap post-build feature count + bbox (`verify="summary"`), `reads` the results of read ops in the batch, `notes` per-op signals such as `closed_prior_sketch` / `warning`. `detail="full"` adds `results:[{index, tool, result}]` per op.
- **On failure (both modes):** everything the batch did is rolled back and the tree re-read: `{ok:false, failed_index, failed_tool, failed_op, error, rolled_back, rollback_removed, rollback_leftover, features_remaining, sketch_state_after_rollback?, leftover_features?, missing_features?, rebuilt}`. `rolled_back` is true only when the re-read tree matches the pre-batch names; `missing_features` (every backend) lists pre-batch features absent after the rollback — pre-batch work was lost: re-read the part, name the lost features to the designer and wait for their go (no corrective attempt). `rolled_back: false` alone means the pre-batch state is unverified (e.g. the tree could not be re-read): re-read before anything else. `sketch_state_after_rollback: {active, name}` is the sketch state re-read AFTER the rollback (omitted, never guessed, when that read fails). `error` is `{type, message}` (see Error message format). A `sketch_state:` note inside `error.message` was read at the failure, BEFORE the rollback removed that sketch — the message says so — so act on `sketch_state_after_rollback`, not on the note. Summary mode reports `applied:N` (plus the applied ops' `notes` / `selector_matched`); full mode `applied_before_failure:[...]`.


---

## 1. Catalog

### `list_capabilities() -> dict`

> **EN** — Authoritative live tool inventory, names only.

**Args:** none.

**Returns:**
```
{"tool_count": int, "tools": [str, ...]}   # alphabetical names
```

**Common workflow:** Call to confirm the live tool surface or an exact tool name. Names only by design — full descriptions already ship with every `tools/list`, so echoing summaries here would duplicate context the agent has already paid for.

**Implementation note:** built on FastMCP's private `mcp._tool_manager.list_tools()` API, wrapped in `try/except` so a FastMCP refactor degrades to an empty catalog rather than crashing server import (`server.py:2200`).

### `verify_setup() -> dict`

> **EN** — Return an installation and connection diagnostic checklist.

**Args:** none.

**Returns:**
```
{
  "ok": bool,                  # overall pass/fail (Active document is a soft warning)
  "summary": str,              # one-line status (currently bilingual in some paths)
  "checks": [
    {"name": "MCP server",            "ok": bool, "detail": str},
    {"name": "SolidWorks connection", "ok": bool, "detail": str},
    {"name": "Active document",       "ok": bool, "detail": str},
  ],
}
```

**Common workflow:** First-run verification right after install. Documented in [`docs/DEPLOYMENT.md`](DEPLOYMENT.md) as the canonical "did the install work?" smoke test. Also useful when something feels off — fast triage that shows whether SW is reachable, etc.

**Soft vs. hard failures:** "Active document" failing (no part open) is a soft warning — overall `ok` stays `True`. The other checks are required; any of them red flips overall `ok` to `False`.

**Perf counters:** the result also carries in-memory per-tool round-trip/wall-clock counters (no geometry — tool names and timings only), for measuring batching gains. To keep tokens flat the table is trimmed to the top 5 tools by wall-clock plus a rollup of the rest; set `MCP_CAD_VERBOSE_METRICS=1` to emit the whole table.

### `list_recent_plans() -> dict`

> **EN** — Debug aid — assembly plans (and any compiled feature plans) recorded this session.

**Args:** none.

**Returns:** `{"assembly_plans": [...], "feature_plans": [...], "batch_jobs": [...], "macro_jobs": [...]}`. Returned dicts are deep copies; mutating them doesn't affect the registry.

**Common workflow:** when the LLM forgets an `assembly_plan_id`, or for end-of-session review.

> The standalone part-plan tool `propose_part_plan` is retired. Planning confidence now lives in the plan runners (`run_assembly_plan` / `run_feature_plan` gate on a 0–10 score); see [`DESIGN_GUIDE.md`](DESIGN_GUIDE.md).

### `clarify_autoparts_intent(term: str) -> dict`

> **EN** — Legacy compatibility tool for an optional locale-specific vocabulary
> lookup. The name is retained to avoid breaking existing clients; it is not a
> description of the project's general scope.

**Args:**
- `term: str` — case- and accent-insensitive lookup. `'Rin'`, `'rin'`, `'RIN'`, `'chaflan'` (no accent) all match.

**Returns on match:**
```
{
  "term": str,                       # canonical spelling (preserves accents)
  "primary_archetype": str,          # internal handle, e.g. "wheel_rim"
  "primary_description": str,        # one-sentence Spanish description
  "alternative_archetypes": [str, ...],
  "alternative_descriptions": [str, ...],
  "typical_dimensions": {key: [min_mm_or_count, max], ...},
  "disambiguation_question": str,    # bilingual; ask the user before plan
  "notes": str,
  "found": True,
}
```

**Returns on miss:**
```
{
  "term": str,
  "found": False,
  "fallback": str,                   # what to do instead
  "available_terms": [str, ...],     # what IS in the v1 glossary
}
```

**Common workflow:** Call only when an input term matches the locale-specific
glossary. Use the returned archetypes as interpretation hints and ask the returned
`disambiguation_question` before modeling. Dimension ranges are heuristics, not
design requirements.

**Current vocabulary** (~20 terms): `rin`, `buje`, `soporte`, `brida`, `cubo`, `flecha`, `polea`, `tapa`, `caja`, `barreno`, `ranura`, `gancho`, `balero`, `tornillo`, `chaflán`, `redondeo`, `vaciado`, `saliente`, `ensamble`, `rosca`. See `src/mcp_cad/vocabulary.py` for the exact entries, ranges, and notes.

**Locale limitation:** the glossary is fixed in code and reflects one regional
Spanish vocabulary set. Meanings may differ by region and industry. This tool is a
compatibility surface, not the general project identity.

**Important:** the glossary currently flags `balero` and `tornillo` with
`primary_archetype="needs_custom_modeling"`. Treat that as current return behavior,
not as proof that a particular SOLIDWORKS Toolbox component is installed.

---

## 2. Part & Assembly Info

### `get_active_part_info() -> dict`

> "Return metadata about the currently active SolidWorks part." (`server.py:105`)

**Returns:**
```
{
  "name": str,
  "is_modified": bool,
  "features": [{"name": str, "type": str, "dimensions": dict[str, float]}, ...],
  "bodies":   [str, ...],   # solid-body names — usually feature names that produced each body
}
```

`dimensions` is a `{"D1": 25.0, "D2": 10.0, ...}` map. For angle-bearing dims (e.g. `Revolution.D1`), values are in **degrees**.

**Common workflow:** Call before any modification to discover available feature names, dimension names, and body names. `extrude_cut`'s `target_bodies` and `reference_name` arguments come from this response.

**Gotcha:** Body names are locale- and modeling-order-sensitive. Re-read on every call rather than caching.

### `modify_dimension(feature_name: str, dimension_name: str, new_value_mm: float) -> dict`

> "Change a single dimension on a feature in the active part or assembly." (`server.py:130`)

**Args:**
- `feature_name`: exact name (e.g. `"Boss-Extrude1"`); with an assembly active, a MATE name (e.g. `"Distancia1"`) — distance/angle mate values are editable post-hoc (no more suppress + recreate).
- `dimension_name`: exact name (e.g. `"D1"`).
- `new_value_mm`: **mm** for length dims; **degrees** for angle dims (see `_ANGLE_DIM_PARAMS` in conventions above).

**Returns:** updated feature state — `{name, type, dimensions}`.

**Gotchas:**
- **Cannot resize sketch geometry post-hoc.** Sketch primitives don't add driving dimensions, so circle OD / rectangle width / slot length / line endpoints are NOT modifiable. Only feature-level parametric dims (extrude depth, fillet radius, chamfer distance/angle, revolve angle) work. This behavior is documented inline on every sketch primitive (`server.py:737` etc.).
- For "make it bigger to 150 mm" requests on a sketch primitive, rebuild the part from scratch.

**Related:** `build_variant_family` (one call replaces N `modify_dimension` calls when building a configuration family).

**Example:**
```python
client.modify_dimension("Boss-Extrude1", "D1", 30.0)
```

### `list_dimensions() -> dict`

> List all discoverable dimensions in the active document.

**Returns:** `{count, dimensions: [{path, owner, owner_type, name, value, units("mm"|"deg")}]}` — feature dims AND sketch dims, with `path` like `"D1@Saliente-Extruir1"`. With an ASSEMBLY active: the mates' D1 values (`owner_type` `"mate_distance"`/`"mate_angle"`); component-internal dims are not reachable from the assembly doc — open the part for those.

**Common workflow (conversational editing):** "make it 5 mm longer" → `list_dimensions` → match the SPOKEN value against listed values (the 80 mm length → the dim whose value is 80) → `modify_dimension(owner, name, new_value)` verbatim. On a value tie, disambiguate by `owner_type` or ask.

**Gotchas:**
- COM enumeration is a probe (`Parameter("Dn@owner")` — late binding can't iterate display dims): user-RENAMED dims outside `D1..Dn` don't appear, and a user-added ANGULAR sketch dim is reported as a length in mm (`_ANGLE_DIM_PARAMS` only covers known feature dims).
- Read-only; pairs with the `modify_dimension` gotcha above — a listed SKETCH dim is modifiable only if it was added via `add_sketch_dimension` (driving), not inferred geometry.

**Related:** `modify_dimension`, `get_feature_inventory` (per-feature detail), `build_variant_family`.

### `get_active_assembly_info() -> dict`

> "Return metadata about the currently active SolidWorks assembly." (`server.py:152`)

**Returns:**
```
{
  "name": str,
  "is_modified": bool,
  "active_config": str,
  "configurations": [str, ...],
  "components": [{"name": str, "path": str, "suppressed": bool, "state": str}, ...],
  "mates":      [{"name": str, "type": str, "components": [str, ...],
                  "distance_mm": float | None, "suppressed": bool}, ...],
}
```

**Common workflow:** Call before any mate / suppression / configuration operation. The component instance names returned here are what `add_concentric_mate`, `set_component_suppression`, etc. expect verbatim.

**Gotchas:** Mate `suppressed=True` may include orphans left behind when a parent component was suppressed and resumed (see `set_mate_suppression` workflow). Top-level only — no sub-assembly recursion.

---

### `list_materials(query=None, database_path=None, limit=200) -> dict`

> "List the EXACT material names available on this SolidWorks install."

Read-only; needs no open document. Material names depend on the UI language, so look a name up here and pass it verbatim to `set_material`. `query` is a case- and accent-insensitive substring of the material or class name. `truncated: true` means more matched than `limit`: narrow the query.

---

## 3. Components

### `insert_component(file_path: str, x_mm: float = 0.0, y_mm: float = 0.0, z_mm: float = 0.0, config_name: str = "") -> dict`

> "Insert a part or sub-assembly into the active assembly at the given XYZ." (`server.py:190`)

**Args:**
- `file_path`: absolute path to `.sldprt` or `.sldasm`.
- `x_mm`, `y_mm`, `z_mm`: insertion point in mm (assembly frame).
- `config_name`: source-document configuration. Empty string means use the source's currently-active configuration.

**Returns:** `{name, path, suppressed}` — `name` is the new instance name SW assigned (e.g., `"bracket_L-1"`).

**Common workflow:** Insert two parts → mate them with `add_concentric_mate` / `add_coincident_mate` / `stack_components`.

**Example:**
```python
c1 = client.insert_component("C:/parts/bracket_L.sldprt")
c2 = client.insert_component("C:/parts/bracket_L.sldprt")
# c1.name == "bracket_L-1", c2.name == "bracket_L-2"
```

### `move_component(component_name: str, origin_mm: list[float], rotation_rows: list[float] | None = None) -> dict`

> **EN** — Set a component's pose via `IComponent2.Transform2`; the API equivalent of dragging it before mating.

**Args:**
- `component_name`: instance name from `get_active_assembly_info`.
- `origin_mm`: `[x, y, z]` target position of the part origin, assembly frame.
- `rotation_rows`: optional 9 row-major 3×3 rotation entries; `None` keeps the current rotation.

**Returns:** `{name, requested_origin_mm, origin_mm, rotation_rows, moved}` — `origin_mm`/`rotation_rows` are the POST-rebuild readback; `moved=False` means the pose did not hold (component is fixed, or its pose is fully mate-driven). Report that, don't assume.

**Gotchas:**
- Mates re-solve on the rebuild this triggers — a pose that conflicts with active mates snaps back (that's what `moved` reports).
- Insertion (`insert_component`) only translates; this is the only way to ROTATE a component through the tool surface.

### `place_and_mate(component_name, origin_mm, rotation_rows=None, mates=None, pose_tolerance_mm=0.1) -> dict`

> **EN** — Pose the component exactly, THEN create its mates; the branch-safe mating recipe.

**Why it exists:** SW angle/distance mates are bistable (two solutions; a distance to a symmetric midplane is ALWAYS ambiguous) and rebuilds can flip a mate to its mirror branch. A mate created while the component already sits at the exact target pose captures the intended branch.

**Args:**
- `mates`: ordered list of `{"type": "coincident"|"concentric"|"distance"|"angle", "entity1_id", "component2_name", "entity2_id", "align"?, "distance_mm"?, "angle_deg"?}`.
- `pose_tolerance_mm`: per-axis tolerance for the final `pose_held` check.

**Returns:** `{component, pose_before, mates, pose_after, pose_held, note}` — **`pose_held=False` is a stop-and-fix signal**: a mate pulled the component off the target pose (wrong branch or conflict).

**Recipe notes (from the chain-link build):**
- Prefer coincident mates to a reference plane created ~on the flush face (offset 0.001 — offset 0 is rejected) over distance mates to a midplane (both sides measure the same).
- Axis↔axis coaxiality is a **coincident** mate (concentric is invalid for two axes); the axis mate's `align` flag owns the component's axial direction.
- A wrong-branch mate keeps its branch BAKED IN — suppress it and create a fresh mate at the correct pose; re-solving the old one snaps back to the wrong branch.

### `set_component_suppression(component_name: str, state: str = "resolved", config_scope: str = "this", config_names: list[str] | None = None) -> dict`

> **EN** — Set a component's load state in the active assembly.

**Args:**
- `component_name`: SW instance name from `get_active_assembly_info`.
- `state`: `"suppressed"` | `"resolved"` (default) | `"lightweight"`.
- `config_scope`: `"this"` (active config — fast), `"all"`, or `"specific"`.
- `config_names`: required when `config_scope="specific"`; e.g. `["Standard", "HeavyDuty"]`.

**Returns:** `{name, path, suppressed, state}` for the active configuration.

**Common workflow:** Configuration-variant BOM prep ("hide the bolts the Base configuration doesn't use"), or `"lightweight"` for big assemblies with hundreds of fasteners.

### `set_components_suppression(component_names: list[str], state: str = "suppressed", config_scope: str = "this", config_names: list[str] | None = None) -> dict`

> **EN** — Apply the same suppression state to multiple components in one call.

**Args:** same as `set_component_suppression`, plus a list of names. Empty list raises; missing names raise BEFORE any state change.

**Returns:** `{count, state, components: [...]}`.

**Common workflow:** Faster than looping `set_component_suppression` when scope is `"all"` or `"specific"` — switches the active config once per scope target instead of once per `(component × config)` pair.

---

## 4. Mates

All entity-name-based mates take **locale-sensitive** entity strings (e.g. `"Face<1>@bracket_L-1@assy"`; `"Cara<1>@…"` on a Spanish-language install). Copy verbatim from `get_active_assembly_info`. The `_mate_to_dict` helper (`server.py:2296`) is the shared response shape.

### `add_concentric_mate(component1_name, entity1_id, component2_name, entity2_id, align="ALIGNED") -> dict`

> **EN** — Add a concentric mate between two cylindrical / conical entities.

**Args:**
- `component1_name`, `component2_name`: SW instance names.
- `entity1_id`, `entity2_id`: SW entity name strings (locale-sensitive).
- `align`: `"ALIGNED"` (default) or `"ANTIALIGNED"`.

**Returns:** `{name, type: "concentric", components, distance_mm: None, suppressed: bool}`.

**Common workflow:** Bolt + sleeve, sleeve + shaft, two bearings in a housing.

**Related:** `add_mate_by_face_position` (no entity-name copy needed for box-style components), `stack_components` (3 mates in one call).

### `add_coincident_mate(component1_name, entity1_id, component2_name, entity2_id, align="ALIGNED") -> dict`

> **EN** — Add a coincident mate between two planar entities.

Same arg shape as `add_concentric_mate`. Returns mate dict with `type="coincident"`.

**Common workflow:** Flange-to-plate face contact, sub-assembly base plane against parent assembly's mounting plane.

**Related:** `add_mate_by_face_position`, `stack_components`.

### `add_distance_mate(component1_name, entity1_id, component2_name, entity2_id, distance_mm, align="ALIGNED") -> dict`

> **EN** — Add a distance mate (fixed offset) between two entities.

**Args:** same as `add_concentric_mate`, plus `distance_mm` (mm).

**Returns:** mate dict, `type="distance"`, `distance_mm` populated.

**Common workflow:** Parallel-plate separation, bearing-to-bearing distance on a shaft, controlled gap between components.

**Related:** `add_mate_by_face_position` (with `mate_type="distance"`), `stack_components`.

### `add_mate_by_face_position(component1_name, face1_position, component2_name, face2_position, mate_type="coincident", distance_mm=0.0, align="ANTIALIGNED") -> dict`

> **EN** — Mate two components by face position — convenience wrapper avoiding locale-sensitive entity-name handling.

**Args:**
- `face1_position`, `face2_position`: one of `"top"`, `"bottom"`, `"left"`, `"right"`, `"front"`, `"back"`. Resolved per the component's local frame: top=+Y, bottom=-Y, right=+X, left=-X, back=+Z, front=-Z (`solidworks.py:351`).
- `mate_type`: `"coincident"` or `"distance"`.
- `distance_mm`: required for `"distance"`, ignored otherwise.
- `align`: default `"ANTIALIGNED"` because that's the typical stacking intent (face normals opposite → parts touch).

**Returns:** mate dict.

**Gotchas:** Face position is interpreted in each component's LOCAL frame — assumes box-style geometry at default orientation. Rotated components in the assembly are not supported.

**Example** (`server.py:464`):
```python
add_mate_by_face_position(
    "Pieza1-5", "top",
    "Pieza1-6", "bottom",
    mate_type="coincident",
)
```

### `stack_components(component1_name, face1_position, component2_name, face2_position) -> dict`

> **EN** — Fully constrain two components in a stacked arrangement (3 mates in one call).

**Args:**
- `face1_position`, `face2_position`: must be on opposite ends of the same axis (e.g. `"top"` + `"bottom"`). Same-direction or different-axis pairs raise.

**Returns:** `{count: 3, mates: [touching_faces_mate, perp_axis_1_mate, perp_axis_2_mate]}`.

**Common workflow:** Apply after two `insert_component` calls. A single touching-faces mate alone leaves two free axes — `stack_components` produces full positioning in one call.

**Example** (`server.py:511`):
```python
stack_components("Pieza1-A", "bottom", "Pieza1-B", "top")
# A's bottom touches B's top, X & Z positions match.
```

### Assembly plan (structured workflow)

The data-driven form of the SKELETON → INSERT+MATE → VERIFY loop (the assembly analog of `record_drawing_spec` → `run_feature_plan`; see DESIGN_GUIDE.md):

```text
record_assembly_plan -> show plan to designer -> run_assembly_plan
```

#### `record_assembly_plan(intent, skeleton, components, save_path="", use_active_assembly=True, assumptions=None, confidence=None) -> dict`

> **EN** — Record a structured assembly plan; advisory only, mutates nothing.

**Args:**
- `skeleton`: `{file_path, insert_xyz_mm?, config_name?}` — the FIXED base (auto-fixed first insert). No mates allowed on it.
- `components`: ORDERED list of `{file_path, insert_xyz_mm?, config_name?, mates: [{tool, params, note?}], confidence?, note?}`. Mate `tool` must be one of: `add_coincident_mate`, `add_concentric_mate`, `add_distance_mate`, `add_angle_mate`, `add_mate_by_face_position`, `stack_components`, `place_and_mate`.
- `save_path`: optional `.SLDASM` saved at the end — only on verified success.
- `use_active_assembly`: `False` → `new_assembly` runs first.

**Placeholders:** instance names (`"plate-1"`) are unknowable at record time. Use `'<this>'` (the component being inserted by this entry) and `'<skeleton>'` in mate params — including inside entity-name strings (`"Cara<1>@<this>@assy"`); they are substituted with the live `insert_component` names at execution.

**Record-time gates** (returned, enforced by `run_assembly_plan`): components with empty `mates` → `unmated_components`; `<required>` sentinels or empty `file_path` always block. Advisory warnings: raw entity-name mates (locale-sensitive — prefer position/composite mates), bare `add_distance_mate`/`add_angle_mate` (bistable — wrap in `place_and_mate`), a mate whose params never reference `'<this>'`.

**Returns:** `{assembly_plan_id, plan, warnings, unmated_components, go_recommendation}`.

#### `run_assembly_plan(assembly_plan_id, override_low_confidence=False, override_unmated=False) -> dict`

> **EN** — Execute a recorded plan: sequential live insert+mate per component, per-step receipts.

- **Not a batch.** Steps run as live sequential calls — mates need real rebuilds (`place_and_mate`'s `pose_held` readback) and batch rollback cannot revert inserts. This call (approved in the MCP client) is the single human approval of the whole assembly.
- **Gates:** `partial_or_handback` blocks unless `override_low_confidence=True`; unmated components block unless `override_unmated=True` (independent flags); `<required>` always raises.
- **Receipts:** after each component block, a live `get_active_assembly_info` read stamps `{component_count, mate_count}`; a mate call that "succeeds" without the mate count rising raises (phantom-success tripwire). `place_and_mate` with `pose_held=False` is a step failure.
- **Failure = stop-and-report, no deletion.** Returns `{ok: False, failed_at, inserted_components, mates_created, rolled_back: False, mitigation}` — the suggested mitigation is `set_component_suppression` (reversible); the plan never auto-suppresses.
- **Final gate:** `mate_count ≥ component_count − 1` AND no inserted non-skeleton component absent from every mate. Save runs only if this passes and `save_path` was set.

**Example — one plate stacked on a base, saved:**
```python
rec = record_assembly_plan(
    intent="plate on base",
    skeleton={"file_path": "C:/lib/base.sldprt"},
    components=[{
        "file_path": "C:/lib/plate.sldprt",
        "mates": [{"tool": "stack_components", "params": {
            "component1_name": "<this>", "face1_position": "bottom",
            "component2_name": "<skeleton>", "face2_position": "top"}}],
    }],
    save_path="C:/lib/stack.sldasm",
)
run_assembly_plan(rec["assembly_plan_id"])
```

---

### `verify_assembly_report(expected_component_count=None, expected_size_mm=None, include_interference=True, capture_view_names=None) -> dict`

> "END-of-build verification report for the ACTIVE assembly. Read-only."

The assembly counterpart of `verify_build_report`. Every active component that is not fixed must sit in at least one active mate; floating ones are named. Also checks the component count, the overall size and interference when asked. A flipped mate is not a missing mate: only a render shows it, so add `capture_view_names=["iso"]`.

---

## Batch automation lane (cross-file)

The third instance of the record→review→run workflow (after FeaturePlan and AssemblyPlan): one deterministic verb runs over a fileset. Review the resolved verb, scope, and before/after preview before execution.

```text
record_batch_job (dry-run preview) -> review the diff -> run_batch_job (apply + manifest)
```

**Verbs** (`operation.verb`, ROI order; the AI picks verb + args + scope, never code):

| Verb | Tier | Targets | Effect |
|---|---|---|---|
| `set_custom_property` | 1 | part/asm/drw | add/replace a custom property (`params: {name, value, config?}`); saves each file |
| `export_document` | 2 | part/asm/drw | export `<stem>.<fmt>` (`params: {format?, out_dir?}`) to a SEPARATE on-host file; source not re-saved |
| `force_rebuild` | 4 | part/asm/drw | force-rebuild + report health |
| `check_interference` | 4 | assembly | interference detection (read-only) |
| `get_bom` | 5 | assembly | top-level BOM rollup → `<stem>_bom.csv` sidecar |

> COM legs for all verbs are **host-unverified** unless explicitly noted; mock tests do not prove live SOLIDWORKS behavior. Manifests (`mcp_cad_batch_manifest_*.json`) and BOM CSVs are written inside the target folder and are gitignored.

#### `record_batch_job(intent, fileset, operation, save_after=True, continue_on_error=True, out_dir="", confidence=None, preview_cap=200) -> dict`

> **EN** — Record a batch job; return a dry-run preview. Advisory only, mutates nothing.

**Args:**
- `fileset`: `{root, glob?, recurse?, paths?, exclude?, confidence?}` — a folder (+filter) or an explicit `paths` list. Scope resolution reads path-metadata only (no geometry transmitted). `glob` overrides the verb's default extension filter; otherwise the verb chooses (`get_bom`/`check_interference` → `.sldasm` only).
- `operation`: `{verb, params}` — e.g. `{"verb":"set_custom_property","params":{"name":"Supplier","value":"Example Co."}}`.
- `save_after`: save each file after a source-mutating verb (`set_custom_property`). Export/health/BOM never re-save the source.
- `continue_on_error`: when `True`, record failures and continue with the remaining files.
- `out_dir`: shared output directory for exports, BOM output, and the manifest; an empty string writes beside the source.
- `confidence`: optional 0–10 plan confidence used by `go_recommendation`.
- `preview_cap`: maximum preview rows returned by the record call.

**Returns:** `{batch_job_id, matched_files, preview:[{path, old, new, status}], preview_truncated, preview_note, warnings, go_recommendation}`. An empty fileset or a `<required>` sentinel blocks the run; `save_after=False` on a source-mutating verb and UNC/network roots are advisory warnings. A preview row with `open_in_sw:true` marks a file that is open in SW and will be skipped (see `run_batch_job`).

#### `run_batch_job(batch_job_id, override_low_confidence=False, override_warnings=False) -> dict`

> **EN** — Execute the batch file by file; complete manifest, every skip reported.

- **This call (approved in the MCP client) is the human approval of the whole batch.**
- **Three-tier gates** (mirroring `run_assembly_plan`): (1) `go_recommendation='partial_or_handback'` blocks unless `override_low_confidence=True`; (2) advisory `risky` warnings block unless `override_warnings=True` (independent flag — forcing one does not clear the other); (3) empty fileset, a fileset that resolves to **0 files at run time** (`blocked:"empty_match"`), or unresolved `<required>` always refuses.
- **Per-file isolation:** `continue_on_error=True` (default) means one bad file (read-only, missing ref) never aborts the batch — it gets a `status:"error"` row and the run continues. **Every skipped/failed file appears in the manifest** — silent truncation is the cardinal sin.
- **No deletion** (deferred by design). Returns `{ok, batch_job_id, verb, matched_files, changed, skipped, inspected, failed, manifest, failures, log_path, warnings}`; `ok` is True iff every file succeeded.

**Example — update a property across a folder, with review:**
```python
rec = record_batch_job(
    intent="Update the Supplier property across the parts folder",
    fileset={"root": "C:/parts/library", "recurse": True},
    operation={"verb": "set_custom_property",
               "params": {"name": "Supplier", "value": "Example Co."}},
)
# inspect rec["preview"]: each file's old -> new "Supplier" value
run_batch_job(rec["batch_job_id"])   # applies; returns the per-file manifest
```

---

## Macro / codegen lane (arbitrary VBA; dangerous and optional)

> ⚠️ VBA runs with the permissions of the current Windows user and can modify or
> delete files, invoke other applications, expose data, or damage documents. Use
> this optional lane only when no deterministic tool fits, and test reviewed source
> against copied fixtures first.

The fourth record→review→run workflow stores VBA source for explicit review before execution. Source review is required, but it is not a sandbox or a guarantee of safety.

```text
record_macro_job (advisory, returns source) -> review the .swb -> run_macro_job (RunMacro2)
```

#### `record_macro_job(intent, generated_source, proc_name="main", provenance=None, assumptions=None, confidence=None) -> dict`

> **EN** — Record VBA source for review without executing it.

- `generated_source`: the full VBA body (a `Sub main`, unless `proc_name`). **`.swb` plain-text VBA7 only** — the only format an AI can author by writing a string (`.swp` is binary, `.dll` needs a compiler).
- `provenance`: `{source_kind?: authored|template|recorded, template_id?, generated_by?, notes?}` — audit metadata.
- **Returns:** `{macro_job_id, source_preview, line_count, proc_name, warnings, risky, exfil_signals, go_recommendation}`. A `<required>` anywhere in the source blocks the run.

#### `run_macro_job(macro_job_id, override_low_confidence=False, override_warnings=False) -> dict`

> **EN** — Materialize the source to a temp `.swb` on-host, run via `RunMacro2`, rebuild, delete the temp.

- **Default posture:** disabled. Start the server with
  `MCP_CAD_ENABLE_UNSAFE_MACROS=1` to permit arbitrary VBA execution.
- **Four-tier gates:** (0) selected network-related string patterns (HTTP / stream / download / UNC) cause a hard, non-overridable block and are surfaced as `exfil_signals`; (1) `partial_or_handback` blocks unless `override_low_confidence=True`; (2) the standing `risky` warning blocks unless `override_warnings=True`; (3) unresolved `<required>` raises. The scanner is heuristic: it does not detect every network path, dynamic call, obfuscation technique, destructive action, or data exposure. Passing it does **not** make VBA safe.
- **Execution behavior:** the runner creates a temporary `.swb`, appends the source to the configured audit log (`MCP_CAD_MACRO_AUDIT_LOG`) when possible, discovers the entry point via `GetMacroMethods`, invokes `RunMacro2(...UnloadAfterRun)`, attempts a rebuild, and deletes the temporary file. These controls provide review and traceability; they do not restrict what the macro can do or undo its effects. **COM leg host-unverified** — probe the `RunMacro2` DISPID on a Windows + SOLIDWORKS host first.
- **Returns:** `{ok, macro_job_id, ran, run_error, rebuilt, audit_log, audit_recorded, warnings}`. A caught runner error also adds `message` and returns `ran=False`.

**Example — recording a macro that has already been reviewed:**
```python
rec = record_macro_job(
    intent="Append -HEAVY to a part number when mass exceeds 2 kg",
    generated_source='Dim swApp As Object\nSub main()\n    Set swApp = Application.SldWorks\n    ' ...VBA... '\nEnd Sub',
    provenance={"source_kind": "authored", "generated_by": "operator"},
)
# Review the full source, paths, and effects before running against copied fixtures.
run_macro_job(rec["macro_job_id"], override_warnings=True)
```

---

## 5. Mate Suppression

### `set_mate_suppression(mate_name: str, suppressed: bool) -> dict`

> **EN** — Suppress or resume a mate by name.

**Args:**
- `mate_name`: SW-assigned name from `get_active_assembly_info` (e.g., `"Coincidente7"`).
- `suppressed`: `True` to suppress, `False` to resume.

**Returns:** mate dict with new `suppressed` state.

**Common workflow — cascade-aware resume:** SolidWorks auto-suppresses mates that reference a suppressed component, but does NOT always auto-restore them when the component resumes. They linger as yellow-icon orphans the LLM can't see unless it queries. Pattern (from the inline workflow at `server.py:404`):

```python
# 1. snapshot mates BEFORE suppressing the component
before = {m["name"] for m in get_active_assembly_info()["mates"] if m["suppressed"]}

# 2. suppress component, do work, resume

# 3. snapshot AFTER
after = {m["name"] for m in get_active_assembly_info()["mates"] if m["suppressed"]}

# 4. orphans = after - before. Restore each:
for orphan in (after - before):
    set_mate_suppression(orphan, suppressed=False)
```

---

## 6. Configurations

### `create_configuration(name: str, parent: str = "", description: str = "") -> dict`

> **EN** — Create a new configuration on the active part or assembly.

A configuration is metadata: shares base geometry but lets you vary component/feature suppressions and dimension values — the v1 path to variants without duplicating files.

**Args:**
- `name`: unique configuration name (idempotent if it already exists).
- `parent`: optional parent configuration name (for derived configs).
- `description`: optional.

**Returns:** `{name: str}`.

**Related:** `build_variant_family` — one call replaces N `create_configuration` + `activate_configuration` + `modify_dimension` sequences.

### `activate_configuration(name: str) -> dict`

> **EN** — Switch the active document to a different configuration.

The switch triggers a rebuild — suppressions and dimension values defined for the target config take effect.

**Returns:** `{name, previous_active}`.

**Common workflow:** Verify a variant looks right after `build_variant_family` before saving.

### `delete_configuration(name: str) -> dict`

> **EN** — Delete a configuration from the active document.

**Component and feature deletion are deliberately not exposed** (`delete_faces` adds a healing feature, it deletes none) — suppression covers most reversible "make this go away" needs. Configurations are the carveout because they're pure metadata: deletion can't cascade into broken geometry or mates.

**Validates up-front:**
- The configuration exists.
- It is NOT the currently active configuration.
- It is NOT the only configuration in the document.

**Returns:** `{deleted: str}`.

**Common workflow:** Cleanup after `build_variant_family` partial failure, or removing test/scratch configurations.

### `build_variant_family(feature_name, dimension_name, variants: dict[str, float], parent_config="", activate_at_end: str | None = None) -> dict`

> Create a configuration family by varying one dimension.

**Args:**
- `feature_name`: feature carrying the dim (e.g., `"Saliente-Extruir1"`).
- `dimension_name`: dim on that feature (e.g., `"D1"`).
- `variants`: dict mapping config name → mm value. Non-empty, all values > 0.
- `parent_config`: optional parent.
- `activate_at_end`: optional config name (must be in `variants`) to leave active after the call.

**Returns:**
```
{
  "created":       [str, ...],
  "active_at_end": str | None,
  "save_status":   "saved" | "not_saved: <reason>"
}
```

**Composes:** pre-flight feature/dim check → loop over variants → `create_configuration` + `activate_configuration` + `modify_dimension` per variant → optional final `activate_configuration` → best-effort save.

**Gotchas:**
- Pre-flight verifies the feature + dimension exist before any config creation. If the loop fails partway, the raised error includes partial-state info: `"build_variant_family failed after creating: ['Short']"`. Auto-rollback is not attempted; cleanup is via `delete_configuration`.
- Save is best-effort: a never-saved part can't be saved silently — `save_status` surfaces the reason rather than failing the composite.

**Example** (`server.py:1903`):
```python
build_variant_family(
    "Saliente-Extruir1", "D1",
    {"Short": 80.0, "Medium": 120.0, "Long": 160.0},
    activate_at_end="Medium",
)
```

---

## 7. Sketches

All sketch primitives require active sketch mode (entered via `create_sketch` or `create_sketch_on_face`). Calling without one raises `SolidWorksError` with the "No active sketch" message.

### `create_sketch(plane_name: str) -> dict`

> "Start a new sketch on a named reference plane." (`server.py:700`)

**Args:**
- `plane_name`: English `"front"` / `"top"` / `"right"` (lowercase) OR the localized UI names `"Alzado"` / `"Planta"` / `"Vista lateral"` (Spanish-language install); matching is case-insensitive. Also accepts the `"Plane1"`/`"Plano1"`-style names `create_reference_plane` returns.

**Returns:** `{name: "Croquis<n>", plane: str}` — sketch is left in EDIT mode.

**Common workflow:** `create_sketch` → primitive(s) → `extrude_sketch` or `extrude_cut`.

**Gotchas:** Requires a part document (not assembly). Calling while a sketch is already active COMMITS that sketch (exited un-consumed) and enters the new one — the canonical path for the two standalone sketches sweep needs.

### `create_sketch_on_face(face_centroid_mm: list[float], selector=None) -> dict`

> **EN** — Anchors a sketch to a face on an existing body (unlike `create_sketch`, which only works on default planes).

**Args:**
- `face_centroid_mm`: `[x, y, z]` in mm — pass verbatim from `list_faces()` `centroid_mm`.

**Returns:** `{name: "Croquis<n>", face_centroid_mm, body_name, sketch_axis_mapping}`.

`sketch_axis_mapping` — dict (or `None` for cylindrical / non-planar faces) describing how sketch coords translate to world coords:
```
{
  "sketch_x_world_direction": [x, y, z],   # unit vector
  "sketch_y_world_direction": [x, y, z],   # unit vector
  "sketch_origin_world_mm":  [x, y, z],    # world coords of sketch (0,0)
}
```
Read this BEFORE drawing geometry whose world position matters. **Don't assume sketch +Y = world +Z** — on Y-normal faces it's the opposite. See gotcha below.

**Common workflow:** `list_faces` → pick the right face → `create_sketch_on_face` → **inspect `sketch_axis_mapping`** → translate desired world coords to sketch coords → primitive(s) → `extrude_sketch` (with `reverse_direction=True` for raised features) or `extrude_cut`.

**Important gotcha 1 — extrude direction:**
After this call, the next `extrude_sketch` defaults to extruding **INTO the body** (toward the inward normal — the cut/pocket case). For raised features (hubs, bosses, salientes), pass `reverse_direction=True`.

**LOAD-BEARING gotcha 2 — Y-normal sketch axis flips world Z**:
For a face with normal `+Y` or `-Y`, sketch +Y maps to world `∓Z` (opposite sign of the face normal's Y component) — a positive sketch-Y on a +Y face lands at *negative* world Z, the opposite of the naive assumption. **Read `sketch_axis_mapping` from the response and translate explicitly** rather than guessing the axis convention. Example for a +Y face at world (0, 5, 15.5):
```
sketch_x_world_direction = [1, 0, 0]
sketch_y_world_direction = [0, 0, -1]   ← NOTE: negative Z
sketch_origin_world_mm  = [0, 5, 0]
```
To draw geometry at world Z=+28 on this face, use sketch Y = **-28** (NOT +28).

**Failure modes:**
- Centroid doesn't match any face within 0.01 mm → raises with hint to re-run `list_faces`.
- Centroid matches multiple faces → raises listing candidates; tighten the coordinate.
- Face hidden / view occluded → reorient SW view and retry.

**Example** (`server.py:1407`):
```python
faces = list_faces()
top = max(
    (f for f in faces if f["normal"] and f["normal"][2] > 0.9),
    key=lambda f: f["centroid_mm"][2],
)
create_sketch_on_face(top["centroid_mm"])
create_circle(25, 25, 5)
extrude_cut(end_condition="through_all")
```

### `create_rectangle(x1_mm, y1_mm, x2_mm, y2_mm) -> dict`

> "Draw a corner-defined rectangle on the active sketch." (`server.py:722`)

**Args:** two opposite corners in mm (sketch-local frame).

**Returns:** `{x1, y1, x2, y2, width_mm, height_mm}`.

**Gotcha:** Sketch is NOT parametric. `modify_dimension` cannot resize the rectangle post-hoc.

**Related:** `build_rectangular_pocket` (sketch + cut in one call).

**Example:** `create_rectangle(0, 0, 50, 30)` — 50 × 30 mm rectangle from origin.

### `create_line(x1_mm, y1_mm, x2_mm, y2_mm) -> dict`

> "Draw a line on the active sketch." (`server.py:756`)

**Returns:** `{x1, y1, x2, y2, length_mm}`.

**Common workflow:** Building block for non-rectangular profiles before extrusion.

**Gotcha:** Sketch is not parametric.

### `create_circle(cx_mm, cy_mm, radius_mm) -> dict`

> "Draw a circle on the active sketch." (`server.py:780`)

**Args:** center + radius (mm). Radius must be positive. Center can be passed either as `cx_mm`/`cy_mm` (short, positional or kwarg) or as `center_x_mm`/`center_y_mm` (kwarg-only alias). See "Sketch primitive center coords — dual input" above.

**Returns:** `{cx, cy, radius_mm, diameter_mm}`.

**Common workflow:** Bolt holes, bearing bores, fillet circles. Followed by `extrude_cut` for holes, `extrude_sketch` for bosses.

**Gotcha:** Sketch is not parametric — diameter cannot be edited post-hoc.

**Related:** `add_bolt_circle` (one call for N holes on a bolt circle), `build_flange_boss` (cylindrical boss with optional through-bore).

**Example:** `create_circle(0, 0, 4.25)` — 8.5 mm M8 medium clearance hole at origin (per ISO 273).

### `create_slot(x1_mm, y1_mm, x2_mm, y2_mm, width_mm) -> dict`

> "Draw a straight slot on the active sketch." (`server.py:817`)

**Args:** center-line endpoints + slot width (round end-cap diameter). All in mm.

**Returns:** `{x1, y1, x2, y2, width_mm, length_mm}`.

**Common workflow:** Adjustable bolt slots in stamped brackets — typically 1× through 2× the bolt clearance diameter for ±tolerance.

**Gotcha:** Sketch is not parametric.

### `add_sketch_fillet(line1_x_mm, line1_y_mm, line2_x_mm, line2_y_mm, radius_mm, z_mm=0.0) -> dict`

> Round a sketch corner with a tangent arc between two adjacent lines (`ISketchManager.CreateFillet`).

**Args:** a point on each of the two adjacent lines, `radius_mm`, and `z_mm` (default 0). SW picks the closest segment to each point.

**Returns:** `{sketch_name, line1_*, line2_*, z_mm, radius_mm, type:"round"}`.

**Common workflow:** CSWA Tool Block rounded corners — cleaner/exacter than a manual `create_arc`. Pairs with `add_sketch_chamfer` (angled cut).

**Gotchas:** Sketch must be in EDIT mode; the two lines must be ADJACENT. No rebuild — locked in on the next sketch-exit op. If `CreateFillet` isn't reachable via late binding, raises (fall back to `create_arc`). **A FAILED CreateFillet can still mutate the sketch** (a profile line can end up displaced by ~the radius), and a later fillet on the corrupted corner then fails as "non-adjacent" — after any failure here, do NOT keep stacking sketch fillets: extrude and check the real extents with `list_edges`/bbox, and prefer the 3D `fillet` on the extruded corner edges (one call, all corners) as the robust route.

### `add_sketch_relation(relation: str, entity_points_mm: list[list[float]]) -> dict`

> Add a geometric constraint (`ModelDoc2.SketchAddConstraints`) to help fully define a sketch.

**Args:**
- `relation`: `"horizontal"` / `"vertical"` / `"fix"` (1 point) or `"coincident"` / `"tangent"` / `"equal"` (2 points).
- `entity_points_mm`: one `[x,y]` (or `[x,y,z]`) point per target segment; the closest `SKETCHSEGMENT` is selected.

**Returns:** `{relation, constraint (sg* string), sketch_name, points}`.

**Common workflow:** After drawing an outline, lock the flat edges with `horizontal`/`vertical` and add driving `add_sketch_dimension` dimensions until the sketch is fully defined — then A/B/C are parametric and a change is one `modify_dimension` call (no rebuild).

**Gotchas:** Sketch must be in EDIT mode. No rebuild — locked in on the next sketch-exit op. Coordinate-pick selects segments (bare endpoint-to-endpoint coincidence is not v1).

### `edit_sketch(sketch_name: str) -> dict`

> Re-enter an existing sketch's edit mode without rebuilding the part.

**Args:** `sketch_name` — exact name, e.g. `"Croquis1"`.

**Returns:** `{name, editing: True}` — the sketch is left OPEN.

**Common workflow:** Reopen → `add_sketch_dimension` / `add_sketch_relation` / `create_line` → exit via `extrude_sketch` (or another sketch-consuming op) to lock the changes in.

**Gotchas:** Not allowed inside `execute_batch` (a rollback can't undo edits to an existing sketch) — reopen and edit with single calls. A rebuild while open exits it (observed on SW 2026, Spanish-language install). If a *different* sketch is already active, it is exited first and the requested one opened. For a pure value tweak you often don't even need this — `modify_dimension` drives a named dimension directly.

---

### `create_spline(points_mm) -> dict`

> "Draw a smooth curve through [x, y] points on the active sketch."

For outlines that are not lines and arcs. To close a profile, end it with lines or arcs whose ends match the first and last point exactly.

---

## 8. Reference geometry

### `create_reference_plane(offset_from=None, offset_mm=0.0, face_centroid_mm=None, points_mm=None) -> dict`

> "Create a reference plane: parallel to a default plane or a face, or at any angle through three points."

**Args** (exactly one of the three anchors):
- `offset_from` + `offset_mm`: parallel to a default plane; the sign picks the side, zero is rejected.
- `face_centroid_mm` + `offset_mm`: parallel to a planar face, along its outward normal.
- `points_mm`: three `[x, y, z]` model points, not on one line.

**Returns:** `{name, parent_plane, offset_mm}`, or `{name, points_mm}` in points mode.

**Drawing on an angled plane:** `create_sketch(<plane>)` returns `sketch_axis_mapping` (sketch origin and x/y directions in the model). Convert model points with it; the axes are SolidWorks' choice.

**Common workflow:** Anchor a sketch at a non-default position before `create_sketch` on the new plane name.

### `create_reference_axis(reference_name: str, reference_2: str | None = None) -> dict`

> **EN-only** — "Create a reference axis at the intersection of two planes — or, where supported, from a single feature reference." (`server.py:876`)

**Args:**
- `reference_name`: first entity (typically a plane name).
- `reference_2`: second plane name for two-plane intersection (recommended path); `None` for single-reference mode.

**Returns:** `{name: "Eje<n>", type: "two_plane_intersection" | "from_one_object"}`.

**Common workflow:** Define a rotation axis for `circular_pattern` when there's no cylindrical-face name available.

**Gotchas:** Two-plane intersection is verified live for default-plane combos. Single-reference mode is limited — refplane / refaxis names work, but face/edge names like `"Cara<n>@Pieza1"` don't resolve in part-doc context.

**Example:**
```python
axis = create_reference_axis("front", reference_2="top")
circular_pattern(["Cortar-Extruir1"], axis["name"], count=6)
```

---

## 9. Features

### `extrude_sketch(depth_mm: float, end_condition: str = "blind", reverse_direction: bool = False, merge: bool = True, draft_deg: float = 0.0, start_offset_mm: float = 0.0) -> dict`

> "Exit the active sketch and extrude it as a boss (solid) feature." (`server.py:1078`)

**Args:**
- `depth_mm`: positive mm.
- `end_condition`: `"blind"` (fixed depth, default), `"mid_plane"` (`depth_mm` is the TOTAL), `"up_to_next"` (to the next covering face, e.g. a boss onto a curved wall) or `"through_all"`; the last two ignore the depth.
- `draft_deg`: taper; positive narrows away from the sketch, negative widens.
- `start_offset_mm`: start this far from the sketch plane along the extrude direction (negative: behind it).
- `reverse_direction`: flip extrude direction along the sketch plane normal.
- `merge`: `True` (default) merges with existing solid material; `False` keeps as separate body.

**Returns:** `{name: "Saliente-Extruir<n>", type: "boss_extrude", dimensions}`.

**LOAD-BEARING gotchas:**
- After `create_sketch_on_face`, default direction is INTO the body. For raised features pass `reverse_direction=True`.
- `merge=False` is required for back-to-back stacked extrudes that share a face — without it, SW fuses them into one body.
- Active sketch must contain a closed profile; empty/open/self-intersecting sketches fail.

**Related:** `build_flange_boss` (sketch + extrude in one call). `revolve_sketch`, `sweep_sketch`, and `shell_part` ship as primitives — use them directly instead of approximating with stacked extrudes.

**Example — back-to-back blocks:**
```python
create_sketch("front"); create_rectangle(0, 0, 30, 30)
extrude_sketch(20.0)                                       # body in +Z

create_sketch("front"); create_rectangle(0, 0, 30, 30)
extrude_sketch(20.0, reverse_direction=True, merge=False)  # body in -Z, separate
```

### `extrude_cut(depth_mm=0.0, end_condition="blind", reference_name=None, target_bodies=None, offset_reverse=False, reverse_direction=False, start_condition="sketch_plane", start_offset_mm=0.0, start_flip=False, draft_deg=0.0) -> dict`

> "Exit the active sketch and cut (subtract) material from the part." (`server.py:1148`)

**The most complex tool in the surface.** Mirrors the SolidWorks Cut-Extrude → Direction 1 UI panel.

**Args:**
- `depth_mm`: positive for `"blind"` / `"mid_plane"` / `"offset_from_surface"`; ignored for the others (pass `0.0`).
  - For `"mid_plane"`, `depth_mm` is the **TOTAL** depth, split equally per side. `depth_mm=20` cuts 10 mm on each side, NOT 20 mm on each side.
- `end_condition`: one of:
  - `"blind"` — fixed depth on ONE side of the sketch plane (default).
  - `"through_all"` — through everything on ONE side. Useful when you don't know the body thickness.
  - `"through_all_both"` — through everything on BOTH sides. Use when the sketch sits in the middle of a body.
  - `"mid_plane"` — symmetric about the sketch plane. Common for keyways, oil grooves, symmetric lightening pockets.
  - `"up_to_next"` — cut up to the next surface that intersects the cut profile. No depth/reference required.
  - `"up_to_surface"` — cut up to a named face. Requires `reference_name`.
  - `"offset_from_surface"` — cut up to an offset distance past a named face. Requires `reference_name` AND positive `depth_mm`.
  - `"up_to_body"` — cut up to a named solid body. Requires `reference_name`.
- `reference_name`: locale-sensitive entity name from `get_active_part_info` (face/plane/body name). Required for the conditions listed above; pass `None` otherwise.
- `target_bodies`: Feature Scope. `None` (default) = SW auto-selects all bodies the cut intersects. List of body names = restrict to those bodies. Empty list raises.
- `offset_reverse`: only meaningful for `"offset_from_surface"`.
- `reverse_direction`: flip the cut direction relative to the sketch plane. Default (`False`) is correct for "sketch on a body's front face, cut into the body". Pass `True` for sketches on the back face or interior reference plane.

**Returns:** `{name: "Cortar-Extruir<n>", type: "cut_extrude", dimensions}`.

**Live caveat — `"up_to_surface"`:** in this binding, accepts FACE references but rejects reference-plane references (returns None even with the plane correctly selected). Use a face name, or use `"offset_from_surface"` with a small offset for plane-targeted cuts.

**Wrong side:** a one-directional cut (`"blind"`, `"through_all"`, `"up_to_next"`) that finds no material on its side goes the other way, and the result carries a `note` saying so.

**`"through_all_both"` (implementation):** two through-all directions (`Sd=False`, `T1=T2=ThroughAll`). The single-call form `T1=ThroughAllBoth` with `Sd=True` cuts ONE side only and reports success: on a body lying on both sides of the sketch every hole came out half deep (observed on SW 2026).

**Related:** `build_rectangular_pocket` (one-call rectangular pocket), `add_bolt_circle` (one-call N holes on a circle), `linear_pattern` (parametric repeat of an existing seed cut).

**Examples:**
```python
# M8 clearance hole through 5 mm bracket:
create_sketch("front")
create_circle(25, 15, 4.25)
extrude_cut(5.0, "blind")

# Symmetric 10 mm groove (5 mm each side of the sketch plane):
create_sketch("right"); create_rectangle(0, -2, 50, 2)
extrude_cut(10.0, "mid_plane")

# In a 2-body part, cut a hole only through the upper boss:
extrude_cut(end_condition="through_all", target_bodies=["Saliente-Extruir2"])
```

### `loft_sketches(profile_sketch_names: list[str], guide_sketch_names=None, cut=False, merge=True) -> dict`

Loft (blend) through closed profile sketches, in order; each on its own plane, one closed contour each. Start every contour at the matching corner with the same number of segments, or the loft twists. `cut=True` removes the volume.

### Sheet metal: `sheet_metal_base(thickness_mm, bend_radius_mm, k_factor=0.5, reverse_direction=False)`, `sheet_metal_bend(angle_deg, radius_mm, fixed_point_mm, k_factor=0.5, reverse_direction=False)`

For parts drawn as a flat pattern: one sketch with the whole outline and its holes → `sheet_metal_base` → `create_sketch_on_face` + the bend centre line → `sheet_metal_bend`. Tabs round one base with the same angle, radius and direction fold together: all their lines in one sketch, one call. SolidWorks applies the bend allowance from the K-factor.

- `angle_deg` is how far the tab turns from flat (below 180). It folds towards the sketched face's outward normal; `reverse_direction=True` folds away.
- `fixed_point_mm` is a point on the sketched face on the side that stays, well inside the material. SolidWorks silently folds the other side for a point in a hole or on an edge; the tool detects that, removes the bend and raises.
- A bend too close to a corner or cut-out is refused: build that tab from its folded profile instead.

### Direct editing: `move_faces`, `delete_faces`, `combine_bodies`, `move_body`

For bodies without a feature history (an imported STEP). On a part with its own features use `modify_dimension`.

- `move_faces(selector | face_indices, offset_mm | translate_mm | rotate_axis + rotate_deg [+ rotate_point_mm])`: `offset_mm > 0` ADDS material along the outward normal, so a bore gets smaller. Translate a whole hole or boss by selecting all its faces.
- `delete_faces(selector | face_indices)`: removes a hole, boss, groove, fillet or chamfer and extends the neighbours to close the gap. Select ALL faces of the feature in one call.
- `combine_bodies("add" | "subtract" | "common", [main, *others])`; `move_body(name, translate_mm, rotate_axis, rotate_deg, rotate_point_mm, copies)`: `copies=N` keeps the original and adds N, each one more step along.
- Face `selector.filter`: `geom`, `normal_axis`, `axis` + `at_mm`/`tol_mm` or `min_mm`/`max_mm`, `radius_mm`/`radius_tol_mm`, `within_mm` (`[x0,y0,z0,x1,y1,z1]`, the whole face inside), `min_area_mm2`/`max_area_mm2`, `body`. Imported bores are often two half-cylinders: a filter by radius and region takes both; coaxial faces share a centroid, so prefer it to centroids.
- Each edit is verified on the geometry (SolidWorks can add a move that moves nothing and report success); an edit without effect is removed and raises.

### `chamfer(edge_midpoints_mm=None, distance_mm=0.0, angle_deg=45.0, flip=False, edge_indices=None, edge_circles=None, selector=None, skip_refused=False) -> dict`

> Bevel one or more edges using a distance and angle.

**Args:**
- `edge_midpoints_mm`: list of `[x, y, z]` for LINE edges with known midpoint. Get from `list_edges()` `e["midpoint_mm"]`.
- `edge_indices`: list of `{"body_name": str, "index": int}` — required for closed-loop circular edges (their `midpoint_mm` is `None`).
- `distance_mm`: chamfer leg length. Must be > 0. Typical 0.3–0.5 mm deburr, 1–2 mm bolt-hole lead-ins.
- `angle_deg`: must be in (0, 90). Default 45°.
- `flip`: measure angle from the OTHER adjacent face.

**Pass exactly one of `edge_midpoints_mm` or `edge_indices`** — both/neither raises.

**Returns:** `{name: "Chaflán<n>", type: "chamfer", dimensions: {D1, A1}}`. `D1` is in mm, `A1` in degrees.

**Gotchas:**
- Edges in this binding can't be selected by name string in part-doc context — coordinate matching is the only durable address.
- `index` is per-body and NOT durable across rebuilds. Re-run `list_edges` immediately before calling `chamfer`.
- 45° distance-angle only — distance-distance and vertex chamfers are deferred.

**Related:** `fillet`, `break_all_edges` (one call for every linear edge).

### `fillet(edge_midpoints_mm=None, radius_mm=0.0, tangent_propagation=True, edge_indices=None, edge_circles=None, selector=None, skip_refused=False) -> dict`

> Fillet (round) one or more edges, constant radius.

**Args:**
- `edge_midpoints_mm` / `edge_indices`: same dual-addressing as `chamfer`.
- `radius_mm`: must be > 0. Typical 0.5–1 mm machined-edge softening, 2–5 mm cast transitions, R = 0.5–1.5 × wall_thickness for plastic ribs.
- `tangent_propagation`: `True` (default) propagates fillet along tangent-continuous neighbors.
- `skip_refused` (also on `chamfer`): SolidWorks refuses a whole set over one bad edge. `True` does every edge it accepts and names the refused ones in `note`; `False` (default) is all or nothing.

**All edges of one radius go in ONE call.** Every feature rebuilds the part: 32 edges took 1.6 s together and 32 s one by one.

**Returns:** `{name: "Redondeo<n>", type: "fillet", dimensions: {R1}}`.

**Gotchas:** Constant-radius v1 only — variable-radius and full-round are deferred. NOT parametric — re-radiusing requires deletion. `modify_dimension` on `Redondeo1` → `R1` works for simple cases.

**Related:** `chamfer`, `fillet_all_edges`.

### `linear_pattern(feature_names: list[str], direction_reference: str, spacing_mm: float, count: int, reverse=False) -> dict`

> **EN-only** — "Pattern features in a single straight line." (`server.py:925`)

**Args:**
- `feature_names`: exact names from `get_active_part_info`. Validated up-front.
- `direction_reference`: entity defining direction — `Eje1`-style axis, linear edge, or sketch-line name. Locale-sensitive.
- `spacing_mm`: positive mm between consecutive instances.
- `count`: total instances **including** the original (≥ 2). 5 holes = `count=5`.
- `reverse`: flip pattern direction.

**Returns:** `{name: "LPattern<n>", type: "linear_pattern", dimensions: {D1: spacing, Num: count}}`.

**Common workflow:** Hole rows, fin arrays, bolt grids. Single-direction in v1; rectangular grid is deferred.

**Example:**
```python
axis = create_reference_axis("Arista<1>@Pieza1")
linear_pattern(["Cortar-Extruir1"], axis["name"], spacing_mm=15.0, count=5)
```

### `mirror_feature(feature_names: list[str], mirror_plane: str, geometry_pattern=True) -> dict`

> **EN-only** — "Mirror features about a plane or planar face." (`server.py:973`)

**Args:**
- `feature_names`: exact names from `get_active_part_info`.
- `mirror_plane`: default plane alias / localized UI name / user-created plane (`"Plano1"`) / planar face name (`"Cara<3>@Pieza1"`).
- `geometry_pattern`: `True` (default) is fast exact-geometry copy; `False` makes SW recompute each mirrored feature's dimensions.

**Returns:** `{name: "Simetría<n>" | "Mirror<n>", type: "mirror_feature"}`.

**Common workflow:** Mirror half-modeled symmetric brackets, mirrored mounting bosses.

### `circular_pattern(feature_names: list[str], axis_name: str, count: int, total_angle_deg=360.0, equal_spacing=True, reverse=False) -> dict`

> **EN-only** — "Circular pattern — repeat features around an axis." (`server.py:1023`)

**Args:**
- `axis_name`: `Eje<n>`-style name from `create_reference_axis`.
- `count`: total instances **including** the original (≥ 2). 6 holes = `count=6`.
- `total_angle_deg`: total angular span in degrees (default 360). Validated to (0, 360].
- `equal_spacing`: `True` (default) divides span equally; `False` = angle BETWEEN consecutive instances.

**Returns:** `{name: "CirPattern<n>", type: "circular_pattern", dimensions: {Num, Angle}}`.

**Common workflow:** Always preceded by `create_reference_axis`. Bolt circles, fan blades, gear-tooth blanks, dial markings.

**Example:**
```python
axis = create_reference_axis("Cara<3>@Cortar-Extruir1")
circular_pattern(["Cortar-Extruir2"], axis["name"], count=6)

# Partial arc — 3 ribs over the top half (180°):
circular_pattern(
    ["Saliente-Extruir1"], "Eje1",
    count=3, total_angle_deg=180.0,
)
```

---

## 10. Inspection

### `list_edges(body_name: str | None = None, selector=None) -> list[dict]`

> Enumerate edges of one or all solid bodies.

**Args:** `body_name` filters to one body; `None` returns edges of every solid body.

**Returns:** list of:
```
{
  "index": int,                    # 0-based per-body, NOT durable across rebuilds
  "body_name": str,
  "type": "line" | "circle" | "other",
  "midpoint_mm": [x, y, z] | None, # None for closed loops (full circles)
  "length_mm": float | None,
}
```

**Common workflow:** Pre-fillet/pre-chamfer enumeration. The LLM enumerates → reasons spatially ("the four top edges have z=10 mm") → passes midpoints to `fillet` / `chamfer`.

**Gotcha:** Edges can't be selected by name string in part-doc context — coordinate matching is the only durable address. Use returned midpoints verbatim.

### `list_faces(body_name: str | None = None, selector=None) -> list[dict]`

> Enumerate faces of one or all solid bodies.

**Args:** `body_name` filters to one body; `None` returns faces of every solid body.

**Returns:** list of:
```
{
  "index": int,                    # 0-based per-body, NOT durable
  "body_name": str,
  "type": "planar" | "cylindrical" | "conical" | "spherical" | "other",
  "centroid_mm": [x, y, z],
  "area_mm2": float | None,
  "normal":   [nx, ny, nz] | None, # planar faces only; OMITTED on non-planar
  "radius_mm": float, "axis": [x, y, z],  # cylindrical faces only; OMITTED otherwise
  "box_mm": [xmin, ymin, zmin, xmax, ymax, zmax] | None,
}
```

**Token economy (server-side):** keys that are structurally N/A for the face type (`normal` on non-planar, `radius_mm`/`axis` on non-cylindrical) are omitted — use `.get()`. On the applicable type an explicit `None` survives and means "SW didn't expose it". All mm floats in geometry reads are rounded to 6 decimals at the tool boundary.

**Common workflow:** Pre-`create_sketch_on_face` enumeration. The LLM enumerates → reasons spatially ("the top face has the largest +Z normal") → passes the centroid to `create_sketch_on_face`.

**Gotcha:** Per-body face ordering depends on SW's internal topology and is NOT durable across rebuilds. Re-run `list_faces` immediately before `create_sketch_on_face`.

**Example:**
```python
faces = list_faces()
top = max(
    (f for f in faces if f["normal"] and f["normal"][2] > 0.9),
    key=lambda f: f["centroid_mm"][2],
)
# top["centroid_mm"] = [25.0, 25.0, 20.0] for a 50×50×20 block
```

### `get_feature_inventory() -> dict`

> Read every feature in the tree, including per-cut detail. Read-only.

This is the whole-tree version of `describe_feature`: instead of asking about one feature at a time, you get every feature in a single call — so you can account for *all* of them before changing one. It is the entry point of the modify/rebuild **full-part accounting gate** (see `DESIGN_GUIDE.md`).

**Returns:**
```
{
  "part_name": str,
  "feature_count": int,        # primary done-signal / contract anchor
  "cut_count": int,            # cut/hole features (hole_wizard, cut_extrude, cut_revolve, cut_sweep)
  "features": [
    {
      "name": str, "type": str,          # locale-invariant type code
      "dimensions": {...},
      "kind": "cut" | "feature",
      "through": bool | None,            # None = unknown over COM (add-in fills it)
      "depth_mm": float | None,
      "internal": bool | None,
      "diameter_mm": float | None,
      "radius_mm": float | None,
      "occluded": bool,                  # true -> an iso render can't verify it
      "sources": {"dims", "through", "diameter"},  # 'feature' | 'geometry' | 'addin' | 'mock' | 'com_feature_dims' | None
      "unverified": [str, ...]           # data that's unknown, e.g. ["through"]
    }, ...
  ],
  "bodies": [str, ...],
  "caveats": [str, ...]
}
```

**Source legend.** Each datum is tagged so you know how much to trust it: `feature` = read from the feature's own dims; `geometry` = inferred from a matching cylindrical face (no exact face↔feature join — advisory); `addin` = the in-process add-in's real feature definition; `com_feature_dims`/`mock` = the degraded path. `through=None` over the COM driver is genuine unknown, not "blind" — never assume.

**`occluded` / UNVERIFIED-by-render.** A cut whose surfaces sit inside the body silhouette can't be confirmed by `capture_views` — every iso projection hides it. The inventory flags it `occluded:true`; verify it deterministically (`list_faces` radius + Z-band, or `verify_build_report`'s `occluded_features`) and label anything a render can't see **UNVERIFIED-by-render**. A true section render (`capture_views` `section`) is UNVERIFIED on the pywin32 binding — don't claim it succeeded.

**Modify-gate recipe (the inventory is a contract):**
```python
before = get_feature_inventory()        # 1. read EVERY feature
# 2. enumerate them in chat; name exactly which one(s) change
extrude_cut(...)                         # 3. change one thing, one mutator per message
after = get_feature_inventory()          # 4. re-read and reconcile
assert after["feature_count"] == before["feature_count"] + 1   # others survived
```

### `get_bounding_box() -> dict`

> Return the overall axis-aligned bounding box of the active part in millimeters. Read-only.

**Returns:**
```
{
  "min_mm":    [x, y, z],   # minimum corner
  "max_mm":    [x, y, z],   # maximum corner
  "size_mm":   [dx, dy, dz],# max − min (footprint / stock size)
  "center_mm": [x, y, z],   # (min + max) / 2
}
```

**Common workflow:** Cheap non-visual verification after a build — confirm overall dimensions match intent BEFORE trusting the feature tree. Also: stock/billet selection, nesting envelope. Unions every solid body (multi-body safe).

**Example:** `assert abs(get_bounding_box()["size_mm"][0] - 100) < 0.5` — sanity-check a 100 mm plate.

### `capture_views(views=None, with_dims=False, section=None) -> list`

> Render the active part to PNG screenshots and return them as inline image content. Read-only.

**Data-flow warning:** `capture_views` returns inline image content to the connected
MCP client. Whether that client or its configured model provider uploads, stores, or
processes the image depends on that deployment. A screenshot may contain proprietary
geometry, logos, annotations, paths, or part numbers. Review the client and provider
configuration before capturing sensitive documents.

**Args:**
- `views`: subset of `["iso","front","top","right","trimetric"]` (also accepted: `isometric` for `iso`, `trimet` for `trimetric` — see "View names for capture_views — aliases" in Conventions). Default = the first four. Unknown view → `ValueError` (fail fast).
- `with_dims`: accepted but a **v1 no-op** (dimension-overlay needs a larger annotation surface). `TODO(with_dims)`.
- `section`: optional `{"plane": "front"|"top"|"right" (or a supported localized UI name), "offset_mm": float}` graphics cut plane applied to every requested view.

**Returns:** a `list` — one inline image per view followed by a summary dict `{views, paths, with_dims, section, note, todo_with_dims}`. Declared `structured_output=False` so FastMCP emits the images as inline `ImageContent` rather than schema-validated structured output.

**Common workflow:** the perception loop — render at CHECKPOINTS and at the END of a build, not after every feature (between features trust `receipt.feature_count` / batch `summary`). When you do render, request only the views you need; per-feature renders are a debugging tool for a flaky build.

**Gotcha:** requires a part or assembly open in SOLIDWORKS. Temp PNGs are read lazily at result-serialization time and are not deleted by the tool; rely on OS temp reaping.

**Image sizing (server-side):** each PNG's long edge is capped at 1100 px before it is returned. Override with `MCP_CAD_VIEW_MAX_PX` (≤ 0 disables). Best-effort: if the downscale fails the original image is returned.

**Time economy (COM path):** each view sleeps a render-settle before SaveAs (default 1.0 s — below that, views come out aliased/duplicated on SW 2026, observed on a Spanish-language install). `MCP_CAD_VIEW_SETTLE_SEC` overrides; lower it ONLY if every requested view still renders distinct. (The in-process add-in path has its own compiled 450 ms settle.)

**Example:**
```python
extrude_sketch(25.0)
capture_views(views=["iso", "front"])   # eyeball it
get_bounding_box()                       # confirm extents numerically
```

---

## 11. Composites — one-call helpers

Composites live ONLY in `server.py` (no Protocol method, no Mock/WinCom impl). They call `client.<primitive>(...)` repeatedly. ALL inputs are validated UP FRONT before any state change. Args are user-intent (e.g. `center_x_mm` + `width_mm`), not SW-API form (corner-to-corner).

### `build_closed_profile(plane: str, segments: list[dict], close=True, name_hint=None, exact=True, variables=None) -> dict`

> Build a sketch from one ordered list of line and arc segments.

**Args:**
- `plane`: sketch plane (English aliases, localized UI names, or a reference-plane name).
- `segments`: ordered loop; each item is `{"type":"line","x1","y1","x2","y2"}` or `{"type":"arc","cx","cy","radius_mm","start_angle_deg","end_angle_deg","direction"}`. Each segment's end must meet the next segment's start.
- `close`: if True (default), auto-add a closing line from the last endpoint to the first start when there's a gap; if False and the loop is open, raises.
- `exact`: if True (**default**), draw the loop in SolidWorks' exact mode (`ISketchManager.AddToDB`) — segments land at their exact input coordinates with NO automatic-relation inference, so a complex profile does NOT drift 1–3 mm (and mass several %) as SW relaxes inferred relations. Pass False only to let SW infer H/V/tangent relations for later parametric editing (and accept the drift). Verified: a true-arc Tool Block builds at the exact bbox/mass instead of drifting by mm and grams.

**Returns:** `{sketch_name, plane, segment_count, closed, exact, vertices}` — the sketch is left OPEN (add relations/dimensions, then `extrude_sketch`).

**Common workflow:** closed outline in one call → `add_sketch_relation` / `add_sketch_dimension` / `add_sketch_fillet` → `extrude_sketch`.

**Gotchas:** Validates the whole loop UP-FRONT (chaining + closure) before any SW call — an open loop raises naming the offending segment, so the part is never half-drawn. Call-count atomic, NOT SW-transactional.

### `build_rectangular_pocket(plane: str, center_x_mm, center_y_mm, width_mm, height_mm, depth_mm=0.0, end_condition="blind", reverse_direction=False, target_bodies=None) -> dict`

> Build a rectangular pocket in one operation.

**Composes:** `create_sketch(plane)` → `create_rectangle(corners)` → `extrude_cut`.

**Args:**
- `plane`: same conventions as `create_sketch`.
- `center_x_mm`, `center_y_mm`: pocket center in sketch coords.
- `width_mm`, `height_mm`: must be > 0.
- `depth_mm`: required positive when `end_condition="blind"`; ignored for `"through_all"`.
- `end_condition`: `"blind"` or `"through_all"` only (composite-restricted).

**Returns:** cut feature dict.

**Gotcha:** No `mid_plane` / reference-geometry conditions — composite is intentionally narrow. Use `extrude_cut` directly for those.

**Example:** `build_rectangular_pocket("front", 0, 0, 30, 20, 5)` — 30 × 20 mm pocket, 5 mm deep.

### `build_flange_boss(plane, center_x_mm, center_y_mm, outer_diameter_mm, height_mm, bore_diameter_mm: float | None = None, reverse_extrude=False, bore_target_bodies=None) -> dict`

> Create a cylindrical boss with an optional through-bore.

**Composes:** `create_sketch` → `create_circle` → `extrude_sketch` → optional (`create_sketch` → `create_circle` → `extrude_cut(through_all)`).

**Args:**
- `outer_diameter_mm`: > 0.
- `bore_diameter_mm`: optional through-bore. Must be > 0 AND < `outer_diameter_mm`.
- `reverse_extrude`: boss grows opposite the SW-default direction.

**Returns:** `{boss: Feature, bore: Feature | None}`.

**Gotcha:** Bore is always `through_all`. For blind bores, call `extrude_cut` separately after this composite.

**Example:** `build_flange_boss("top", 0, 0, 40, 8, bore_diameter_mm=20)` — Ø40 boss, 8 mm tall, Ø20 through-bore.

### `add_bolt_circle(plane, center_x_mm, center_y_mm, circle_diameter_mm, hole_count, hole_diameter_mm, angle_offset_deg=0.0, end_condition="through_all", depth_mm=0.0, reverse_direction=False, target_bodies=None) -> dict`

> Add a circular arrangement of bolt holes in one operation.

**Composes:** ONE sketch with N circles placed at `(cx + r·cos θ, cy + r·sin θ)` + ONE `extrude_cut`. Single feature, not N features.

**Args:**
- `circle_diameter_mm`: diameter the BOLT CENTERS sit on. Must be > 0 and > `hole_diameter_mm`.
- `hole_count`: 3–24.
- `hole_diameter_mm`: individual hole diameter. Must be > 0 and < `circle_diameter_mm`.
- `angle_offset_deg`: rotation of first hole from +X axis.
- `end_condition`: `"through_all"` (default) or `"blind"`.
- `depth_mm`: required when `"blind"`.

**Returns:** cut feature dict + `hole_count`.

**Gotcha:** NOT parametric. Changing `hole_count` requires deleting the feature and re-running. For parametric counts, use `create_reference_axis` + `circular_pattern` instead.

**Example:** `add_bolt_circle("top", 0, 0, 60, 6, 8.5)` — 6× M8 medium clearance on Ø60 BC.

### `break_all_edges(distance_mm=0.5, angle_deg=45.0, min_edge_length_mm=1.0, body_name=None, include_arcs=True) -> dict`

> Chamfer every qualifying linear edge.

Chamfer all qualifying linear edges in one operation. This is a convenience
operation, not an interpretation of a drawing or a guarantee of compliance with a
particular drafting or manufacturing standard.

**Composes:** `list_edges(body_name)` → filter linear edges with valid midpoints + length ≥ `min_edge_length_mm` → ONE `chamfer(midpoints, ...)` call.

**Args:**
- `distance_mm`: chamfer leg length. Default 0.5 mm — typical machined-edge deburr. 0.3 mm for fine, 1.0 mm for noticeable lead-ins.
- `angle_deg`: 0 < angle < 90; default 45°.
- `min_edge_length_mm`: skip edges shorter than this. Default 1.0 mm — filters tiny sub-edges from prior fillet/chamfer features.
- `body_name`: optional restriction to one body.

**Returns:** `{feature: {name: "Chaflán<n>", type: "chamfer", dimensions}, edges_chamfered: int}`.

**Gotchas:**
- NOT parametric. Re-running with different `distance_mm` requires deleting the feature first.
- After `break_all_edges`, the part has many short sub-edges from the chamfer. `fillet_all_edges` next will re-process those unless `min_edge_length_mm` filters them out. Recommend ONE edge-break tool per part.

### `fillet_all_edges(radius_mm=1.0, tangent_propagation=True, min_edge_length_mm=1.0, body_name=None, include_arcs=True) -> dict`

> Fillet every qualifying linear edge.

**Composes:** Same as `break_all_edges` but calls `fillet`.

**Args:**
- `radius_mm`: default 1.0 mm — typical machined-edge softening.
- `tangent_propagation`: `True` (default) collapses adjacent edges into one filleted region.
- `min_edge_length_mm` / `body_name`: same as `break_all_edges`.

**Returns:** `{feature: {name: "Redondeo<n>", type: "fillet", dimensions}, edges_filleted: int}`.

**Gotcha:** NOT parametric. With `tangent_propagation=True`, SW collapses adjacent edges — the resulting feature may show fewer "branches" than `edges_filleted` in the SW UI tree.

### `add_end_keyway(end: str, diameter_at_end_mm, keyway_width_mm=5.0, keyway_length_mm=15.0, keyway_depth_mm=2.5, axial_offset_from_end_mm=5.0) -> dict`

> **EN** — Cut a DIN 6885-style axial keyway slot at one end of an existing shaft. Operates on the active part — assumes a shaft already exists along world X (typically from `build_stepped_shaft`).

**Composes:** `create_reference_plane("top", D/2)` (tangent to shaft top) → `create_sketch` → `create_slot` → `extrude_cut(blind, reverse_direction=True)`.

**LOAD-BEARING:** `reverse_direction=True` is built into the composite. The default extrude_cut direction goes AWAY from the body for offset-plane sketches (cuts empty space above the cylinder); True flips it DOWN into the shaft.

**Args:**
- `end`: `"start"` (X=0 end) or `"end"` (max-X end). Resolved best-effort via `get_bounding_box` on the active part.
- `diameter_at_end_mm`: used to compute the tangent-plane offset (= D/2) and validate `D > depth + 1` (need ≥1mm remaining material).
- `keyway_length_mm > keyway_width_mm` (slot is rectangle + 2 semicircles).
- DIN 6885 standard widths: Ø6-8 → 3mm, Ø10-12 → 4mm, Ø13-17 → 5mm, Ø18-22 → 6mm, Ø22-30 → 8mm, Ø30-38 → 10mm.

**Returns:** `{cut, plane, ...echo, keyway_start_x_mm, keyway_end_x_mm, shaft_bbox_mm, [warning]}`. The `warning` field appears only when the resolved keyway extends beyond the active part's bbox extent — non-fatal, surfaces the question without raising.

**Orientation contract:** shaft axis = world X, cross-section centered on Y=Z=0. For shafts in arbitrary orientation, use the primitive chain directly.

**Gotcha (best-effort end resolution):** multi-feature parts (shaft + flange + end cap) may have bbox X-extremes that don't correspond to the shaft tip. Audit via the returned `keyway_start_x_mm` / `keyway_end_x_mm`.

**Example — keyway on the start end of a Ø20 shaft (DIN 6885 6mm wide):**
```python
build_stepped_shaft(diameters_mm=[20, 30, 20], lengths_mm=[60, 80, 40])
add_end_keyway(end="start", diameter_at_end_mm=20,
               keyway_width_mm=6, keyway_length_mm=20, keyway_depth_mm=3)
```

---

## 12. Save

### `save_active_document() -> dict`

> **EN** — Save the currently active document silently (no UI dialogs). Equivalent to Ctrl+S.

**Args:** none.

**Returns:**
```
{
  "name":     str,
  "path":     str,
  "saved":    bool,
  "errors":   int,    # bitmask of swFileSaveError_e
  "warnings": int,    # bitmask of swFileSaveWarning_e
}
```

**Raises:**
- `SolidWorksError` if no document is active.
- `SolidWorksError` if the doc has never been saved (no filename) — must use `save_as` first.

### `save_as(path: str) -> dict`

> **EN** — Save the active document to an explicit file path. Unlike `save_active_document` — which only works on docs that already have a filename — `save_as` handles a fresh, never-saved document and sets its filename in one call.

**Args:**
- `path`: absolute file path INCLUDING extension. SolidWorks infers doc type from extension: `.SLDPRT` (parts), `.SLDASM` (assemblies), `.SLDDRW` (drawings); `.STEP` / `.IGS` / `.X_T` / `.STL` export a copy with every body (a part with no bodies is refused). STEP / IGS / SAT keep each full cylinder as one face: SolidWorks' "Split periodic faces" option is switched off for the export, then put back. Wrong extension → the save fails.

**Returns:** same shape as `save_active_document`, plus `created_dirs`: the folders this call created (empty when the parent already existed).

**Important gotchas:**
- A missing parent folder is created and listed in `created_dirs`; a failed save removes it again.
- Desktop and synchronized-folder paths vary by Windows locale, account, and sync
  provider. Do not guess a path; request or resolve an explicit absolute path.
- CAD documents are gitignored by this repository. Saving outside the repository
  also avoids accidentally mixing generated artifacts with source files.

**Example:**
```python
save_as(r"C:\CAD\output\bracket_v1.SLDPRT")
```

---

### `close_active_document(force: bool = False) -> dict`

> **EN** — Close the active document. Default refuses dirty docs; `force=True` discards unsaved changes silently.

**Args:**
- `force`: `False` (default) raises if the active document has unsaved changes — caller is expected to `save_active_document` first. `True` discards changes silently via `ISldWorks.QuitDoc` — use only when the doc is disposable: one this task created itself (rebuilding from scratch). Never force-close a document the designer had open or one holding the designer's unsaved work.

**Returns:** `{"closed": bool, "name": str, "was_modified": bool}`. `name` is the document title with trailing `*` stripped. `was_modified=True` indicates `force=True` was needed.

**Common workflow:** the iterative rebuild loop — `save_as` → `close_active_document` → `new_part` → rebuild. Without `close_active_document`, the second `save_as` collides on the still-open file and SW raises a save error.

**Implementation notes:**
- Dirty check: `IModelDoc2.GetSaveFlag` (a property under late binding).
- Clean close: `ISldWorks.CloseDoc(title)` — late binding works (no DISPID ceremony).
- Force close: `ISldWorks.QuitDoc(title)` — the SW API for silent discard. We tried `IModelDoc2.SetSaveFlag(False)` first; that method only SETS the dirty flag (no bool arg accepted). `QuitDoc` is the correct mechanism.

**Raises:**
- `SolidWorksError` if no document is active.
- `SolidWorksError` ("has unsaved changes") if the doc is dirty and `force=False`.

**Example — canonical iterative-rebuild flow:**
```python
save_as(r"C:\CAD\output\shaft.SLDPRT")
close_active_document()        # default: errors if unsaved
new_part()                      # fresh blank
# ... reconstruct geometry ...
```

---

### `new_part() -> dict`

> **EN** — Create + activate a new empty part. Use when no part is open or you want a fresh start — geometry tools require an active part.

**Args:** none. **Returns:** `{"name": str, "type": "part", "created": True}`

**Gotchas:**
- Requires SolidWorks already running — does NOT launch the process.
- Primary path is `NewDocument(default part template)`; falls back to the legacy parameterless `NewPart()` when no default template is configured (common on fresh installs).
- Directly unblocks the "SW closed / no active document" wall — call this instead of asking the user to open a part by hand.

---

### `new_assembly() -> dict`

> **EN** — Create + activate a new empty assembly — the starting point for inserting components and mates.

**Args:** none. **Returns:** `{"name": str, "type": "assembly", "created": True}`

**Gotchas:** same as `new_part` (SW must be running; `NewDocument` → legacy `NewAssembly()` fallback).

---

### `undo() -> dict`

> **EN** — Undo the last SolidWorks step.

**Args:** none. **Returns:** `{"undone": bool, "note": str}` — `undone=False` = the document did not change (nothing to undo, or a step SolidWorks can't undo).

**LOAD-BEARING caveat — undo is COARSE:**
- It reverses the **last SolidWorks step**, which is **NOT** necessarily your last MCP tool call. One MCP tool can be several SW steps (or none).
- It **cannot** recover a closed/lost document — prevent that by saving early, don't rely on undo.
- Verify with `capture_views` / `get_active_part_info` after undoing. Do **not** chain blind undos.

### `rollback_to_feature(feature_name: str) -> dict`

> Roll the feature tree back to just before the named feature (`IFeatureManager.EditRollback`), suspending it and everything after it.

**Args:** `feature_name` — exact name, e.g. `"Cortar-Extruir1"`.

**Returns:** `{rolled_back_to, rollback_index, suspended_count, ok}`.

**Common workflow:** The REVERSIBLE, no-deletion way to "undo" a wrong feature (honors the deletion-deferred policy — nothing is destroyed). Restore with `rollback_to_end`.

**Gotchas:** Unlike `undo`, this is reversible and name-targeted. The `swMoveRollbackBarTo_e` action enum is verified on first live run.

### `rollback_to_end() -> dict`

> Roll the feature tree forward to the end, reactivating everything `rollback_to_feature` suspended.

**Args:** none. **Returns:** `{rolled_back_to: None, ok}`.

---

## 13. PDM-lite — local part library

### `build_part_index(folder, rebuild=False, max_parts=500) -> dict`

> **EN** — Walk a folder, open each part serially (read-only snapshot: name, bbox, mass, bore inventory), close it, and persist to `mcp_cad_index.sqlite` INSIDE that folder.

**Args:** `folder` (recursive; `~$` temp files skipped), `rebuild` (re-read unchanged files too), `max_parts` (per-run cap; result carries `truncated_at_max_parts`).

**Returns:** `{indexed, skipped_unchanged, removed_stale, failed: [{file, error}], parts, bores, db_path, truncated_at_max_parts}`.

**LOAD-BEARING gotchas:**
- It OPENS AND CLOSES documents in SolidWorks — run with SW idle. It only closes what it opened itself: a part already open in SW (its own window, or loaded by an open assembly) is never opened or closed — it lands in `failed` ("<file> is open in SolidWorks — save/close it first") and is retried on the next run. Per-file failures are collected in `failed`, not fatal.
- Incremental by (mtime + size): a touched-but-identical file re-reads; an edited-in-place same-second file could be missed — use `rebuild=True` when in doubt.
- Bore detail is best-effort: it needs `list_faces` to emit `box_mm` (in-process add-in). Over bare COM the index still carries filename/bbox/mass/feature counts.
- The index is derived from the indexed CAD files and is stored in the parts folder. `*mcp_cad_index.sqlite` is gitignored. Any further copying, backup, or synchronization depends on the user's filesystem configuration.

### `query_part_library(folder, text=None, bore_diameter_mm=None, diameter_tol_mm=0.5, min_mass_g=None, max_mass_g=None, fits_envelope_mm=None, limit=10) -> dict`

> **EN** — Query the folder's index. All filters AND together; read-only (raises if the folder was never indexed).

**Args:**
- `text`: accent-insensitive token-AND search over filename, part name, and notes.
- `bore_diameter_mm` ± `diameter_tol_mm`: part must contain a bore of that Ø.
- `min_mass_g` / `max_mass_g`: mass window.
- `fits_envelope_mm`: `[x, y, z]` stock envelope — orientation-agnostic (both sorted descending, compared elementwise); parts with an unmeasured bbox are excluded (can't claim to fit).
- `limit`: max results.

**Returns:** `{count, results: [{filename, path, part_name, bbox_size_mm, mass_g, feature_count, cut_count, bore_count, bores, notes, indexed_at}]}`.

**Example:**
```python
build_part_index(r"D:\\Parts\\Library")
query_part_library(r"D:\\Parts\\Library", text="bearing housing", bore_diameter_mm=40)
```

---

## Workflow recipes

### Recipe 1 — Build a 50 × 30 × 5 mm bracket and save

```python
create_sketch("front")
create_rectangle(0, 0, 50, 30)
extrude_sketch(5.0)
save_as(r"C:\CAD\output\bracket_v1.SLDPRT")
```

### Recipe 2 — Drill 4 bolt holes through a flat plate

```python
# Single sketch + single cut feature, NOT parametric:
add_bolt_circle("top", 0, 0, circle_diameter_mm=60, hole_count=4, hole_diameter_mm=8.5)
```

For a flange WITH a center bore plus the bolt circle:

```python
build_flange_boss("top", 0, 0, outer_diameter_mm=80, height_mm=8, bore_diameter_mm=20)
add_bolt_circle("top", 0, 0, circle_diameter_mm=60, hole_count=4, hole_diameter_mm=8.5)
```

### Recipe 3 — Variant family with three sizes

```python
build_variant_family(
    feature_name="Boss-Extrude1",
    dimension_name="D1",
    variants={"Short": 80.0, "Medium": 120.0, "Long": 160.0},
    activate_at_end="Medium",
)
# {"created": ["Short", "Medium", "Long"], "active_at_end": "Medium", "save_status": "saved"}
```

### Recipe 4 — Stack two parts in an assembly (fully constrained)

```python
c1 = insert_component("C:/parts/Bracket.sldprt")          # → "Bracket-1"
c2 = insert_component("C:/parts/Bracket.sldprt")          # → "Bracket-2"
stack_components("Bracket-1", "top", "Bracket-2", "bottom")
# 3 mates: touching_faces + 2 perpendicular axis alignments.
```

### Recipe 5 — Drill a hole through the top face of an existing block (chained-feature workflow)

```python
# Block already exists from prior create_sketch("front") + rectangle + extrude_sketch(20).
faces = list_faces()
top = max(
    (f for f in faces if f["normal"] and f["normal"][2] > 0.9),
    key=lambda f: f["centroid_mm"][2],
)
create_sketch_on_face(top["centroid_mm"])
create_circle(25, 25, 5)                                   # Ø10 hole at face center
extrude_cut(end_condition="through_all")

# Note: extrude_sketch (boss) here would default to extruding INTO the body
# — for a raised hub on top, pass reverse_direction=True. The cut workflow
# above goes the right direction by default.
```

### Recipe 6 — Universal deburr on every linear edge

```python
break_all_edges()                          # default 0.5 mm × 45°
# or
break_all_edges(distance_mm=1.0, body_name="Boss-Extrude2")
```

---

## Common automation failure modes

Validation surfaced the following recurring failures. Each is addressed in the named tools' docstrings.

| Failure | Tool(s) documenting the behavior |
|---|---|
| A face-anchored boss extrudes into the body because direction was not reversed | `extrude_sketch`, `create_sketch_on_face` |
| `modify_dimension` cannot resize sketch primitives that have no driving dimensions | `create_circle`, `create_rectangle`, `create_line`, `create_slot` |
| `save_as` fails because a guessed Desktop or synchronized-folder path does not exist | `save_as` |
| A workflow approximates revolved geometry instead of checking the available revolve tools | `extrude_sketch`, `list_capabilities` |
