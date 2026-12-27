# Design guide

Part, assembly, and cross-cutting execution guidance for building with the
solidworks-harness tools. Tool docstrings and [TOOLS.md](TOOLS.md) remain authoritative
for arguments and failure modes.

## Part design workflow

Read this before creating, modifying, or analyzing a SOLIDWORKS part.

### Core workflow

1. **Orient.** Call `get_active_part_info`. Prefer the open document.
2. **Reuse or edit first.** Query an available part library for a close match. For an existing part, inspect driving dimensions before considering a rebuild.
3. **Understand.** Restate the requested geometry, function, known dimensions, material, and references.
4. **Resolve ambiguity.** Ask one focused question when a required dimension, topology, tolerance, fit, or datum is unclear. Never invent engineering values.
5. **Decompose.** Plan the feature tree in SOLIDWORKS order: base solid, additive/subtractive features, patterns, then cosmetic edge treatment.
6. **Simplify.** Prefer a validated composite tool when it accurately represents the requested operation.
7. **Assess.** For non-trivial work, identify any uncertain features before mutation. Do not silently substitute easier geometry.
8. **Build and verify.** Mutate serially, inspect receipts, re-query runtime entities, and complete an independent final verification.

### Building safely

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

### Mutation receipts and retries

SOLIDWORKS COM is synchronous and stateful. Run geometry mutations serially and normally issue one mutator per message. An explicit `execute_batch` or `run_feature_plan` counts as one controlled operation.

After each mutator, check `receipt.feature_count`. Read live state separately only when the receipt is missing, unexpected, or the response is ambiguous. If a mutating response is lost, do not blindly repeat it: inspect `get_feature_inventory` first. Treat mutations as at most once.

If an operation returns `None` or fails, consult its documented failure modes and re-plan. A single targeted correction is appropriate only when the state is known and the failure mode explicitly supports it.

### Drawing and specification interpretation

When working from a drawing or structured specification:

- Record which values are stated, derived, assumed, or missing.
- Model internal features shown by hidden lines or section views; do not omit them as simplifications.
- Prefer section views over hidden-line inference for internal diameter and depth.
- Distinguish successive outer diameters from nested bores by tracing the axial silhouette and section geometry.
- Treat a cone angle as ambiguous until it is clear whether it is included angle or surface-to-axis angle.
- Read dimension chains from their datum and check totals for omitted or symmetric features.
- Compare final proportions and topology to the source, not only the bounding box.

The structured workflow `record_drawing_spec` → `compile_feature_plan_from_drawing_spec` → `run_feature_plan` can preserve interpretation and execution as separate auditable stages. `verify_build_report(drawing_spec_id=...)` reconciles recorded internal features with the built result.

### Editing an existing part

For a part with multiple features, the inventory is a contract:

1. Call `get_feature_inventory` and account for every feature.
2. State which feature or dimensions will change.
3. Apply one controlled mutation.
4. Re-read the inventory and confirm all other features remain unchanged.

Use `list_dimensions` before `modify_dimension`. Match dimensions by value and owner, then pass returned names verbatim. If multiple candidates match, disambiguate rather than guessing.

### Verification

- Check expected feature and cut counts.
- Use `get_bounding_box` for envelope checks and `get_mass_properties` when volume or mass is meaningful.
- Validate material density before trusting mass; a locale-specific material database may return an invalid fallback density.
- Bundle final verification and rendering with `verify_build_report(..., capture_view_names=[...])` when possible.
- Verify occluded cuts using `list_faces` and section captures. Label anything a render cannot establish as `UNVERIFIED-by-render`.
- If a result differs from the request, report the exact difference and whether the model was saved.

### Completion criteria

- Every requested feature maps to a successful result.
- The live feature inventory matches the intended feature tree.
- No error or unverified requirement is hidden.
- Requested files are saved successfully.
- Final geometry is verified against the stated intent and any supplied source.

## Assembly design workflow

Read this before creating, modifying, or analyzing a SOLIDWORKS assembly.

### Core workflow

1. **Choose the skeleton.** Select the fixed component deliberately; normally use the base, housing, chassis, or largest static component.
2. **Define the parts list.** Confirm file paths and insertion order, with the skeleton first.
3. **Plan mates.** For every later component, identify the component-side and assembly-side entities, mate types, and required values.
4. **Insert and mate serially.** Insert one component, mate it, verify it, then continue.
5. **Verify.** Confirm the mate count and component poses, and check that no component is unintentionally floating.
6. **Save.** Save only after the verification gates pass, unless preserving partial work is explicitly required.

The structured `record_assembly_plan` → `run_assembly_plan` path is appropriate when the ordered component list and mates are known in advance. The runner keeps insertion and mating interleaved. A partial failure must be reported as partial state; do not claim rollback unless it actually occurred.

### Mate planning

Prepare a table before insertion:

| Component | Mate type | Component entity | Existing entity | Value |
|---|---|---|---|---|
| shaft | concentric | cylindrical face | hole face | — |
| shaft | coincident | shoulder face | mounting face | — |
| cover | distance | inner face | housing face | 5 mm |

If an entity pair cannot be identified, resolve it before insertion.

Prefer composites when they represent the intent:

- `stack_components` for supported stacked arrangements.
- `add_mate_by_face_position` when a face can be selected geometrically without a name string.
- `place_and_mate` for distance or angle mates with multiple valid solution branches. Check `pose_held`; do not continue when the selected branch does not hold the intended pose.

Use raw mate tools only when necessary. Axis-to-axis coaxial constraints may require a coincident mate rather than a face-based concentric mate. Design synthetic fixtures with useful reference axes when possible.

### Serial COM and at-most-once behavior

SOLIDWORKS COM mutation is single-process and synchronous. Do not insert or mate components in parallel. Issue one mutator at a time, check its live receipt, and inspect state before retrying an ambiguous response. Never repeat a mate blindly after a lost response.

### Runtime names and poses

Entity names depend on SOLIDWORKS UI language and modeling history. Fetch them from the live assembly and pass them verbatim. Do not guess localized or English names.

`get_active_assembly_info` reports component pairs and distance/angle values for mates, but may not preserve the exact entity pair. Record entity selections when they will be needed later. Use `origin_mm` and `rotation_rows` to verify pose. Re-read the first component's actual origin before deriving world positions from local coordinates.

### Verification

At minimum, a valid assembly requires:

```text
mate_count >= component_count - 1
```

This count is necessary but not sufficient. Verify each component's intended degrees of freedom, pose, and mate branch. Capture an isometric view after the final mate and after configuration changes that may rebuild or flip a bistable mate.

### Common failures

- Inserting every component before creating mates.
- Allowing the first inserted component to become the skeleton accidentally.
- Guessing face, edge, plane, or axis names.
- Treating mate count alone as proof of correct alignment.
- Saving while a component is unintentionally floating.
- Creating a new assembly when the requested target is already open.
- Assuming configuration-scoped operations remain scoped after configuration activation or rebuild.

### Completion criteria

- Every requested component is inserted.
- Every component after the skeleton has its intended mates.
- Mate counts, poses, and solution branches have been verified.
- A final capture matches the intended arrangement.
- The assembly is saved successfully, or partial unsaved state is reported explicitly.

## Field notes

Concise execution hazards that apply across parts and assemblies.

### State and persistence

- Save after the first successful solid feature and after final verification.
- After any interruption, call `verify_setup` or the relevant active-document inspector before mutation.
- Prefer the open document unless a new document was explicitly requested.

### Mutation and verification

- SOLIDWORKS COM mutation is serial. Do not mutate geometry concurrently.
- Treat mutators as at most once. After a lost or ambiguous response, inspect live state before retrying.
- Use `receipt.feature_count` between operations. Run separate reads when receipts are missing or unexpected.
- Render at checkpoints and at the end, not after every feature.
- Complete geometry work with `verify_build_report`, optionally bundling final capture views.
- Inventory every feature before and after modifying a multi-feature part.
- Verify occluded cuts using section captures and face geometry; an isometric render is insufficient.

### Geometry ordering

- Build cuts, holes, and shells before cosmetic fillets or chamfers.
- Keep closed loops exact; the final coordinate must equal the first.
- Prefer exact-mode composites for multi-segment profiles.
- Re-list faces immediately before face-dependent operations and use the returned `sketch_axis_mapping`.
- Sketch on a face or a valid offset plane, not a plane coincident with or embedded in material.
- Group equivalent fillet or chamfer edges into one operation where supported.
- When a fillet radius approaches a hole radius, exclude arc edges and keep the radius below half the thinnest section.

### References and selectors

- Prefer intent-based selectors over copied face centroids.
- Never cache entity names, face indices, or centroids across rebuilds.
- For `create_reference_axis`: `front` + `top` maps to world X, `front` + `right` to world Y, and `top` + `right` to world Z.
- Full circular edges may have no `midpoint_mm`; use edge indices or feature membership.
- Confirm arc direction explicitly; clockwise and counterclockwise may select the long or short path differently than expected.

### Assemblies

- Insert one component, mate it, and verify it before inserting the next.
- Every component after the fixed component requires its intended mates.
- Re-check component poses after configuration switches and rebuilds.

### Units, material, and scope

- Use millimeters and degrees above the COM boundary.
- Confirm `density_kg_per_m3` is physically plausible before trusting calculated mass.
- Never invent dimensions, standards, materials, fits, or tolerance classes.
- Report unsupported or partial results explicitly; never substitute a different design silently.
