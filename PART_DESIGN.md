# Part design workflow

Read this before creating, modifying, or analyzing a SOLIDWORKS part. Tool docstrings and `docs/TOOLS.md` remain authoritative for arguments and failure modes.

## Core workflow

1. **Orient.** Call `get_active_part_info`. Prefer the open document.
2. **Reuse or edit first.** Query an available part library for a close match. For an existing part, inspect driving dimensions before considering a rebuild.
3. **Understand.** Restate the requested geometry, function, known dimensions, material, and references.
4. **Resolve ambiguity.** Ask one focused question when a required dimension, topology, tolerance, fit, or datum is unclear. Never invent engineering values.
5. **Decompose.** Plan the feature tree in SOLIDWORKS order: base solid, additive/subtractive features, patterns, then cosmetic edge treatment.
6. **Simplify.** Prefer a validated composite tool when it accurately represents the requested operation.
7. **Assess.** For non-trivial work, identify any uncertain features before mutation. Do not silently substitute easier geometry.
8. **Build and verify.** Mutate serially, inspect receipts, re-query runtime entities, and complete an independent final verification.

## Building safely

- Use millimeters and degrees for MCP inputs.
- Save after the first solid feature and again after final verification.
- Keep closed profile coordinates exact; the final point must equal the first.
- Use exact-mode profile composites for multi-segment profiles unless inferred sketch relations are intentionally required.
- Sketch on a current face or a valid offset plane. Re-list faces immediately before dependent operations.
- Use returned `sketch_axis_mapping` for world-to-sketch coordinates.
- Build holes, cuts, and shells before fillets and chamfers.
- Group equivalent fillet or chamfer edges into one operation where the tool supports it.
- Build a symmetric half and mirror it when that reduces complexity without losing design intent.
- Create one sound feature before patterning it.

SOLIDWORKS entity names are locale- and history-sensitive. Never hard-code them. Fetch the current name and pass it verbatim, whether SOLIDWORKS returned an English name or a localized one. Plane inputs may accept aliases such as `front`, `top`, and `right` as well as localized UI names; this is compatibility behavior, not a documentation-language requirement.

## Mutation receipts and retries

SOLIDWORKS COM is synchronous and stateful. Run geometry mutations serially and normally issue one mutator per message. An explicit `execute_batch` or `run_feature_plan` counts as one controlled operation.

After each mutator, check `receipt.feature_count`. Read live state separately only when the receipt is missing, unexpected, or the response is ambiguous. If a mutating response is lost, do not blindly repeat it: inspect `get_feature_inventory` first. Treat mutations as at most once.

If an operation returns `None` or fails, consult its documented failure modes and re-plan. A single targeted correction is appropriate only when the state is known and the failure mode explicitly supports it.

## Drawing and specification interpretation

When working from a drawing or structured specification:

- Record which values are stated, derived, assumed, or missing.
- Model internal features shown by hidden lines or section views; do not omit them as simplifications.
- Prefer section views over hidden-line inference for internal diameter and depth.
- Distinguish successive outer diameters from nested bores by tracing the axial silhouette and section geometry.
- Treat a cone angle as ambiguous until it is clear whether it is included angle or surface-to-axis angle.
- Read dimension chains from their datum and check totals for omitted or symmetric features.
- Compare final proportions and topology to the source, not only the bounding box.

The structured workflow `record_drawing_spec` → `compile_feature_plan_from_drawing_spec` → `run_feature_plan` can preserve interpretation and execution as separate auditable stages. `verify_build_report(drawing_spec_id=...)` reconciles recorded internal features with the built result.

## Editing an existing part

For a part with multiple features, the inventory is a contract:

1. Call `get_feature_inventory` and account for every feature.
2. State which feature or dimensions will change.
3. Apply one controlled mutation.
4. Re-read the inventory and confirm all other features remain unchanged.

Use `list_dimensions` before `modify_dimension`. Match dimensions by value and owner, then pass returned names verbatim. If multiple candidates match, disambiguate rather than guessing.

## Verification

- Check expected feature and cut counts.
- Use `get_bounding_box` for envelope checks and `get_mass_properties` when volume or mass is meaningful.
- Validate material density before trusting mass; a locale-specific material database may return an invalid fallback density.
- Bundle final verification and rendering with `verify_build_report(..., capture_view_names=[...])` when possible.
- Verify occluded cuts using `list_faces` and section captures. Label anything a render cannot establish as `UNVERIFIED-by-render`.
- If a result differs from the request, report the exact difference and whether the model was saved.

## Completion criteria

- Every requested feature maps to a successful result.
- The live feature inventory matches the intended feature tree.
- No error or unverified requirement is hidden.
- Requested files are saved successfully.
- Final geometry is verified against the stated intent and any supplied source.
