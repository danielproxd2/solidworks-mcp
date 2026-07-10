# FIELD NOTES — read first, skim in 30s

Environment-level gotchas that caused real failures. NOT part recipes. (Drawing-reading rules are universal and live in `PART_DESIGN.md §0.6`; generating a part from a drawing is a legacy/dormant path — see the pivot, `docs/AUTOMATION_LANE.md`.)

## State (these caused actual data loss)
- **Save early.** Unsaved parts die if SW closes between turns. `save_as` right after the first solid feature; re-save at the end. Never leave verified work unpersisted.
- **State-check after any gap.** `verify_setup` / `get_active_part_info` before acting — don't assume the doc or SW survived. Fresh parts can default to "Steel" and may carry leftover features.

## Build discipline
- **Verify, but defer the render.** Render (`capture_views`) at the END of a build/batch or a checkpoint — NOT after every feature (4 views + heavy tokens each). Between features trust the cheap signals already in the returns: mutators stamp a live `receipt.feature_count` (default ON; `docs/TOOLS.md` "Mutation receipt") and `execute_batch`/`run_feature_plan` return a `summary` — do NOT add a `get_active_part_info` call per feature; reserve separate reads for anomalies. A tool's "success" string can be fabricated by the harness, so the END-of-build `verify_build_report` (independent re-read) is mandatory — bundle the final render into it via `capture_view_names=[...]` (one call instead of two); see CLAUDE.md "Phantom tool output." Per-feature renders are for debugging a flaky build.
- **Modifying a multi-feature part: the inventory is a contract.** Before editing a part with >1 feature, call `get_feature_inventory` (one read of every feature + per-cut through/depth/Ø, source-tagged, `occluded` flagged). Enumerate them, change ONE thing, then re-call and confirm `feature_count` + the *other* features survived. Fixating on one cut while a sibling silently breaks is the classic regression. Occluded cuts: inventory confirms presence/Ø only — verify the interior via `list_faces` / `verify_build_report` `occluded_features`, label render-invisible ones UNVERIFIED-by-render.
- **Order: cuts/holes/shell BEFORE cosmetic fillets.** `fillet_all_edges` eats small flats (a radius near the feature size can swallow a small pad/boss) and then blocks counterbores/shells. Cosmetic last.
- **Closed loops need exact coords.** A 0.005 mm gap silently kills extrude. Clean integers; last point must == first.
- **Multi-segment profiles: use the profile composites — exact mode is the default.** `build_closed_profile` / `build_revolved_profile` / `build_extruded_closed_profile` draw segments in exact mode (`AddToDB`) by default, so the loop lands at its exact coords and does NOT relax/drift 1-3 mm (mass several %) as SW infers relations. Don't hand-draw a profile via raw `create_line` ops — a single primitive barely drifts, but a chained loop does. `exact=False` only when you deliberately want inferred relations for later parametric editing.
- **Re-list faces before `create_sketch_on_face`.** Face order/centroids are NOT durable across rebuilds — never cache. Use the returned `sketch_axis_mapping` for world→sketch; don't guess the axis convention.
- **Sketch on a face or a free-space offset plane.** A plane coincident with / inside a solid silently makes a zombie sketch.
- **Fillet vs holes:** `include_arcs=False` when R ≥ hole radius (else it eats the hole). R < half the thinnest section.
- **Chamfer/fillet identical-class edges in ONE call.** Batching `(N now + N later)` mutates the body name (`Cortar-Extruir1` → `Chaflán1`); the second batch addresses the OLD name and fails with "no new feature." Group all matching edges from the start, or `undo` + redo as one batch.
- **`create_reference_axis(plane, reference_2)` — pick `reference_2` carefully.** `("front", "top")` → world X. `("front", "right")` → world Y (not X!). `("top", "right")` → world Z. For axisymmetric revolves around world X, use Front ∩ Top — picking the wrong second plane silently revolves around the wrong axis.
- **`list_edges` — `midpoint_mm` is null for full circles, populated for arcs/lines.** A full revolve edge (cylinder outer rim, full hole circle) has no canonical midpoint, so coordinate-filtering for circles needs `edge_indices` or feature-membership instead.
- **`create_arc` — `direction` is counterintuitive.** For start=180°, end=90°: `direction="cw"` produces the 90° quarter-arc; `direction="ccw"` produces the 270° long way around. Try `cw` first for arcs that should go "the short way."
- **Don't retry late-binding / `None` failures.** Read the failure mode and re-plan; more calls won't fix it.

## Assembly
- **Insert without mate = incomplete.** `insert_component` alone is never the goal — every component past the first (auto-fixed) one needs ≥1 mate (`stack_components`, `add_mate_by_face_position`, or `add_*_mate`) before the assembly is valid. If you can't name the mating entities at insert time, ASK; don't push floating components. Full loop in `ASSEMBLY_DESIGN.md`.

## Honesty / scope
- **Scope honestly, continuously** — on continuation work too, not just at the start. Can't one-shot a feature: build the confident parts, hand the hard one back. Never silently swap designs. (The plan runners still gate on a 0–10 confidence score.)
- **Never invent dimensions or OEM specs.** Ask, or label "representative, not OEM." Name files honestly (no implied OEM origin).

## Quote / mass
- Spanish-locale material DB: generic grades can fall back to ρ=1000 (water) → non-physical mass. **Check `density_kg_per_m3` is physical** before trusting mass; else use volume × known ρ. (ABS OK at 1020; some AISI grades aren't.)
- Units: mm everywhere above the COM layer.
