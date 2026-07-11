# Assembly design workflow

Read this before creating, modifying, or analyzing a SOLIDWORKS assembly.

## Core workflow

1. **Choose the skeleton.** Select the fixed component deliberately; normally use the base, housing, chassis, or largest static component.
2. **Define the parts list.** Confirm file paths and insertion order, with the skeleton first.
3. **Plan mates.** For every later component, identify the component-side and assembly-side entities, mate types, and required values.
4. **Insert and mate serially.** Insert one component, mate it, verify it, then continue.
5. **Verify.** Confirm the mate count and component poses, and check that no component is unintentionally floating.
6. **Save.** Save only after the verification gates pass, unless preserving partial work is explicitly required.

The structured `record_assembly_plan` → `run_assembly_plan` path is appropriate when the ordered component list and mates are known in advance. The runner keeps insertion and mating interleaved. A partial failure must be reported as partial state; do not claim rollback unless it actually occurred.

## Mate planning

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

## Serial COM and at-most-once behavior

SOLIDWORKS COM mutation is single-process and synchronous. Do not insert or mate components in parallel. Issue one mutator at a time, check its live receipt, and inspect state before retrying an ambiguous response. Never repeat a mate blindly after a lost response.

## Runtime names and poses

Entity names depend on SOLIDWORKS UI language and modeling history. Fetch them from the live assembly and pass them verbatim. Do not guess localized or English names.

`get_active_assembly_info` reports component pairs and distance/angle values for mates, but may not preserve the exact entity pair. Record entity selections when they will be needed later. Use `origin_mm` and `rotation_rows` to verify pose. Re-read the first component's actual origin before deriving world positions from local coordinates.

## Verification

At minimum, a valid assembly requires:

```text
mate_count >= component_count - 1
```

This count is necessary but not sufficient. Verify each component's intended degrees of freedom, pose, and mate branch. Capture an isometric view after the final mate and after configuration changes that may rebuild or flip a bistable mate.

## Common failures

- Inserting every component before creating mates.
- Allowing the first inserted component to become the skeleton accidentally.
- Guessing face, edge, plane, or axis names.
- Treating mate count alone as proof of correct alignment.
- Saving while a component is unintentionally floating.
- Creating a new assembly when the requested target is already open.
- Assuming configuration-scoped operations remain scoped after configuration activation or rebuild.

## Completion criteria

- Every requested component is inserted.
- Every component after the skeleton has its intended mates.
- Mate counts, poses, and solution branches have been verified.
- A final capture matches the intended arrangement.
- The assembly is saved successfully, or partial unsaved state is reported explicitly.
