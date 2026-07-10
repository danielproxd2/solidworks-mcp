# ASSEMBLY_DESIGN.md — How the LLM should approach an assembly task

**Read this BEFORE any task that builds, modifies, or analyzes a SolidWorks assembly.** Skip for part-only or pure-code work.

**Why this matters (the pivot — `docs/AUTOMATION_LANE.md`).** Assembly orchestration is the shipped **substrate** the product builds on: it's a customer wedge (PYME juniors struggle most with mating/configurations) *and* the foundation the proposed batch/automation lane needs (a standard-part catalog, multi-file assembly ops). Single-part *generation* is deprioritized; combining and reusing parts is not.

Assembly-side companion to `PART_DESIGN.md`. Same philosophy (think before tool calls, prefer composites, verify before claiming done); different topology — assemblies are about *relationships* between parts, not features inside one part.

Like `PART_DESIGN.md`, keep this **universal** — process and judgment that transfer to any assembly, never recipes tied to one model. Governing rule: `CLAUDE.md` → "Documentation discipline."

---

## The core loop

```
1. SKELETON     → which component is FIXED (the reference frame)?
2. PARTS LIST   → what files, in what order (skeleton first)?
3. MATE PLAN    → for each non-fixed component: which entities mate to what?
4. INSERT+MATE  → insert one, mate it, then next. NEVER insert-all-then-mate.
5. VERIFY       → mate count ≥ (components − 1); no floating components.
6. SAVE         → save_as.
```

The single biggest assembly failure mode is **inserting all components first, then trying to mate at the end**. Don't. Insert-one + mate-it + verify, then next, is the only reliable path.

### The data-driven path: `record_assembly_plan` → `run_assembly_plan`

The loop above also exists as a structured workflow (the assembly analog of `record_drawing_spec` → `run_feature_plan`):

- **`record_assembly_plan`** pins steps 1–3 as data: skeleton + an ORDERED component list, each entry carrying its own `mates`. Advisory only — show the returned plan (and `warnings`) to the designer. Mate params use `'<this>'` / `'<skeleton>'` placeholders, substituted with live instance names at execution.
- **`run_assembly_plan`** executes steps 4–6 under ONE approval: insert+mate interleaved per component (the pairing is structural — insert-all-then-mate is unexpressible), a live component/mate-count receipt after each block, the final mate-count + floating-component gate, and the save only on verified success.

Gates mirror the part-plan gates: a component with no mates blocks (`override_unmated=True` to force), `partial_or_handback` confidence blocks (`override_low_confidence=True` — flags independent), `<required>` placeholders always block. **Failure semantics are honest:** deletion is deferred by design, so a mid-plan failure stops and reports partial state (`rolled_back: False`) with `set_component_suppression` as the suggested reversible mitigation — never a fake rollback.

Use the manual loop for exploratory work in an open assembly; use the plan path when the parts list and mate plan are known up front (the table in §2 IS the plan — record it instead of narrating it).

---

## 1. SKELETON — pick the fixed component deliberately

Every assembly needs one component the others reference. SW auto-fixes whichever you insert first; pick it on purpose.

- **The base / housing / chassis** — provides the canonical reference frame.
- **The largest static part** — saves later constraints.
- **NOT a fastener or small detail part.** Orbiting a housing around a fixed bolt is technically valid but unreadable.

State the choice in chat before inserting. *Example phrasing:* "I'll fix the base plate as skeleton; the shaft and the bearing cap mate to its top face."

---

## 2. MATE PLAN — entity pairs before insertion

For each non-fixed component, name the mate pair BEFORE you insert:

| Component | Mate type | Entity (this part) | Entity (already-placed part) |
|---|---|---|---|
| shaft | concentric | shaft Ø face | hole Ø face on plate |
| shaft | coincident | flange front face | plate top face |
| bearing | concentric | bore Ø face | shaft Ø face |
| bearing | distance 5mm | bearing back face | shaft shoulder face |

If you can't fill in this table for a component, ASK the user — don't insert blind.

**Composites first.** When a composite fits, prefer it:

- `stack_components(top, bottom)` — 3 mates in one call for stacked pairs. It corner-aligns (the two perpendicular mates make same-side faces flush); when the footprint position matters, plan it before stacking.
- `add_mate_by_face_position(component, face_index, target_position)` — mates by face centroid, no entity-name strings (avoids the locale-sensitive `Cara<3>@...` problem).
- `place_and_mate(component, pose, mates)` — **mandatory for any bistable mate (distance, angle)**. These mates have two solutions and the `align` flag, NOT the creation-time pose, can pick the branch — a raw `add_distance_mate` can flip a component to the mirror side even when its staged pose already satisfies the dimension exactly. `pose_held=False` is the tripwire; never proceed past it. If the component is already partially mated, the staging move may not move it (`pose_before.moved=False`) — then `align` alone decides, and `pose_held` is your only check.

Fall back to raw `add_concentric_mate` / `add_coincident_mate` / `add_distance_mate` only when no composite fits — raw mates work whenever the entities are *nameable* (reference planes/axes: `"Vista lateral@<comp>@<assy>"`); unnamed faces are out of reach. Axis↔axis coaxial = `add_coincident_mate` (concentric rejects axis pairs).

**Mate-axis design rule.** Cylindrical mating (pin-in-hole) needs a named axis in BOTH parts. Put holes/bosses at the part origin when you author fixture parts, so the axis comes from default planes (`create_reference_axis("front","right")`) — offset reference planes are fragile for this (negative offsets have a live binding bug; see the tool docs).

---

## 3. INSERT + MATE — one at a time, never batch

```python
# First (fixed) component:
insert_component(file_path=skeleton_path)

# Each subsequent component:
for component_path, mate_specs in remaining:
    insert_component(file_path=component_path)
    add_concentric_mate(...)        # or stack_components, etc.
    add_coincident_mate(...)
    info = get_active_assembly_info()   # verify mate count went up
```

Why never insert-all-then-mate-all:

- Floating components drift in SW's display, making mate-entity selection error-prone.
- A failed mate on component #2 is easier to recover when #3–N aren't inserted yet.
- The mate-or-incomplete invariant is enforced naturally per step.

---

## 4. VERIFY — mate count + iso capture

After the last component:

```python
info = get_active_assembly_info()
n_to_constrain = len(info["components"]) - 1
# Minimum: 1 mate per non-fixed component. Typical: 2–3 each.
assert len(info["mates"]) >= n_to_constrain
```

If `len(mates) < components - 1`, **at least one component is floating**. Stop and add the missing mates. Don't save and call done.

**Mate re-reads carry components + values; entities still don't.** `get_active_assembly_info` re-enumeration reports each mate's component pair and distance/angle value (a component slot reads `"(ensamble)"` when the mate references a top-level assembly plane/axis/origin). What it does NOT carry is *which entity* (face/plane/axis) each side used — record that at creation time if you'll need it. Component `origin_mm`/`rotation_rows` are reliable on re-read — verify placement by pose. (`rotation_rows` rows = images of the component's local axes in world.)

**The first inserted component is bbox-centered at the assembly origin**, regardless of the requested insert point. Read its `origin_mm` back before computing any world position from part-local coordinates.

`capture_views(["iso"])` and confirm placement matches intent. A mated-but-wrongly-aligned assembly is a different failure mode (ALIGNED vs ANTIALIGNED flip), not a missing mate.

---

## 5. SAVE

```python
save_as(r"C:\Users\<user>\OneDrive\Escritorio\assembly.SLDASM")
```

On Spanish-locale Windows + OneDrive (the typical PYME setup), the desktop path is `C:\Users\<user>\OneDrive\Escritorio\`, not `C:\Users\<user>\Desktop\`.

---

## Anti-patterns

- **Insert-all-then-mate-all.** Insert-one + mate-it + repeat.
- **No deliberate skeleton choice.** "Whichever I inserted first" leads to weird coordinate frames.
- **Mating to entity-name strings guessed from training.** Locale-sensitive (Cara vs Face), modeling-order-sensitive (`Cara<3>` shifts when the source part is re-modeled). Copy verbatim from `get_active_assembly_info`.
- **Claiming "done" on unmated components.** If `mate_count < components − 1`, you're not done.
- **`new_assembly` when the user wanted the open one.** Prefer the open document (see `CLAUDE.md` "Prefer the open document").
- **Trusting scope right after `create_configuration`.** Creating a configuration ACTIVATES it — a "scoped" suppression that follows may silently coincide with the active config. Read `active_config` back before relying on scope. Also: switching configurations rebuilds, and a rebuild can flip a bistable mate's branch — re-verify pose after config switches on parts where the branch matters.

---

## Spanish-language notes

- ensamble / ensamblaje = assembly
- mate concéntrico / coincidente / de distancia = concentric / coincident / distance mate
- componente = component; (sub)ensamble = (sub)assembly
- Spanish-locale SW returns Spanish feature/component names. Don't translate them; pass verbatim to the next tool.

---

## Final check before claiming "done"

- Every component the user listed is inserted AND mated.
- `mate_count ≥ components − 1`, and an iso capture matches intent.
- `save_as` (or `save_active_document`) succeeded.
- If a mate failed or you couldn't identify entities, say so explicitly. "Inserted 3/3, but the third component has no mates because I couldn't identify its seating face" beats shipping a floating component silently.
