# SOLIDWORKS field notes

Concise execution hazards that apply across parts and assemblies.

## State and persistence

- Save after the first successful solid feature and after final verification.
- After any interruption, call `verify_setup` or the relevant active-document inspector before mutation.
- Prefer the open document unless a new document was explicitly requested.

## Mutation and verification

- SOLIDWORKS COM mutation is serial. Do not mutate geometry concurrently.
- Treat mutators as at most once. After a lost or ambiguous response, inspect live state before retrying.
- Use `receipt.feature_count` between operations. Run separate reads when receipts are missing or unexpected.
- Render at checkpoints and at the end, not after every feature.
- Complete geometry work with `verify_build_report`, optionally bundling final capture views.
- Inventory every feature before and after modifying a multi-feature part.
- Verify occluded cuts using section captures and face geometry; an isometric render is insufficient.

## Geometry ordering

- Build cuts, holes, and shells before cosmetic fillets or chamfers.
- Keep closed loops exact; the final coordinate must equal the first.
- Prefer exact-mode composites for multi-segment profiles.
- Re-list faces immediately before face-dependent operations and use the returned `sketch_axis_mapping`.
- Sketch on a face or a valid offset plane, not a plane coincident with or embedded in material.
- Group equivalent fillet or chamfer edges into one operation where supported.
- When a fillet radius approaches a hole radius, exclude arc edges and keep the radius below half the thinnest section.

## References and selectors

- Prefer intent-based selectors over copied face centroids.
- Never cache entity names, face indices, or centroids across rebuilds.
- For `create_reference_axis`: `front` + `top` maps to world X, `front` + `right` to world Y, and `top` + `right` to world Z.
- Full circular edges may have no `midpoint_mm`; use edge indices or feature membership.
- Confirm arc direction explicitly; clockwise and counterclockwise may select the long or short path differently than expected.

## Assemblies

- Insert one component, mate it, and verify it before inserting the next.
- Every component after the fixed component requires its intended mates.
- Re-check component poses after configuration switches and rebuilds.

## Units, material, and scope

- Use millimeters and degrees above the COM boundary.
- Confirm `density_kg_per_m3` is physically plausible before trusting calculated mass.
- Never invent dimensions, standards, materials, fits, or tolerance classes.
- Report unsupported or partial results explicitly; never substitute a different design silently.
