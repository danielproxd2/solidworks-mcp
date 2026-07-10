# PART_DESIGN.md — How the LLM should approach a part-design task

**Read this BEFORE any task that builds, modifies, or analyzes a SolidWorks part.**
Skip it for assembly-only work, configuration-only edits, or pure code changes.

> **Generating a complex part from scratch is NOT the product focus** (June 2026 pivot — `docs/AUTOMATION_LANE.md`). The product invests in task/batch automation + reuse. You build a part here only as **substrate**: a component to assemble, or a base to vary/edit. So the first reflexes are **reuse-first** (`query_part_library`) and **edit-first** (`modify_dimension`) — see the two pre-loop reflexes below. The legacy "read a drawing and generate the part" path is dormant (see §0.6).

This document is about *how to think*, not *what tools exist*. The tool catalog with full argument semantics lives in the docstrings of `mcp_cad__*` tools — read those when you need parameter details. Don't restate the catalog here.

---

## Keep this document universal

This file holds **universal advice only** — no part-specific recipes, dimension sets, or anecdotes; state the principle, not the instance. The governing rule lives in `CLAUDE.md` → "Documentation discipline."

---

## The core loop

Every part-design task follows the same five steps. Don't skip any of them.

```
1. UNDERSTAND  → what is the user actually asking for?
2. ASK         → what do I not know that I cannot reasonably guess?
3. DECOMPOSE   → which features, in which order?
4. SIMPLIFY    → can a composite tool replace 3+ primitives?
5. ASSESS      → per feature: am I sure I can one-shot it? Rate 0–10.
6. BUILD+VERIFY→ run one feature, inspect, then run the next.
```

If you find yourself jumping straight from a request to `create_sketch`, you skipped steps 1–5. Stop and walk back.

**Two pre-loop reflexes (before step 1):**

- **New part requested → reuse-first.** If an indexed library folder exists (or the user can name one), `query_part_library` before modeling anything — "¿ya hicimos algo así?". A near-match becomes a variant instead of a remodel: `build_variant_family` for a configuration family, or the same `build_*_profile` call with a new `variables` dict (segment coordinates and `depth_mm` accept expressions like `"A-29"`, so a solved design replays at any size).
- **Existing part edit requested → dimension-first.** "Hazlo 5mm más largo" / "cambia el barreno a Ø8" is a `modify_dimension`, not a rebuild. `list_dimensions` first, match the SPOKEN value against the listed values (the 80 mm length → the dim whose value is 80; on a tie, disambiguate by owner or ask), then pass owner/name verbatim. Only rebuild when no driving dimension covers the change (see the `modify_dimension` sketch-geometry caveat in `docs/TOOLS.md`).

---

## 0. ASK vs BUILD — surface ambiguity in chat, don't ceremony it

There is no standalone plan-mode tool (the part-plan checkpoint was retired in the pivot). When interpretation is genuinely uncertain, **state your reading + the one open question in chat and wait** — don't fire geometry on a guess. When the request is unambiguous, build directly.

**Ask first when:**

- Informal Spanglish vocabulary (a term where more than one part archetype fits) — call `clarify_autoparts_intent(term)` first to ground it (see §0.5), then confirm.
- A required dimension is missing — you'd have to guess it.
- Two reasonable readings of the same shape/topology.
- The user named multiple parts of an assembly in one sentence.

**Build directly when:**

- An unambiguous request with explicit dimensions.
- A single composite or single-primitive call (`modify_dimension`, `set_material`, `save_active_document`).
- Continuing work the user already approved in this session.

Confidence is still a real gate inside the **plan runners** (`run_assembly_plan` / `run_feature_plan` carry a 0–10 score that blocks a low-confidence run); §4.5 covers the judgment.

---

## 0.5. VOCABULARY — grounding informal terms

For VERBAL requests (chat, not PDF) that hinge on an informal Spanglish autoparts term, call **`clarify_autoparts_intent(term)`** to ground the interpretation before planning. The curated, locale-specific glossary lives in `src/mcp_cad/vocabulary.py`; the tool returns the archetype, typical dimension ranges, and a ready-to-ask disambiguation question — use those instead of guessing from training data.

**Skip the lookup** when the user already gave an explicit dimensional spec (no informal term to disambiguate), or for PDF exercises (the drawing tells you what the part is). If a term isn't in the glossary, the tool says so and lists what it knows.

**Locale caveat:** the glossary is Mexican-Spanish autoparts; other Spanish locales may use the same words differently.

---

## 0.6. Legacy: generating a part from a drawing/spec (dormant)

Generating a part from a drawing is no longer the product focus (see the banner at the top), and there is **no PDF-rendering tool** — `render_pdf_page` was retired. This section is kept for the rare case where you must build a part from a structured reading (e.g. a drawing the user pasted into chat).

**The dormant spine.** With a structured reading in hand: `record_drawing_spec(...)` pins it (dimensions tagged `grounded` / `derived` / `assumed` / `missing` — never hide a guess as grounded; every internal bore/groove/thread in `internal_features` with type + Ø + depth). `compile_feature_plan_from_drawing_spec(...)` turns a supported archetype into an auditable tool sequence, and `run_feature_plan(...)` builds it in one approved pass. Close with `verify_build_report(drawing_spec_id=...)`: it reconciles built-vs-recorded internals (matched / mismatched / missing per bore), so an internal you recorded but never built is caught, not silently dropped. Build fidelity ≠ interpretation — a misread Ø is still on you. Then `capture_views(["iso"])` and diff proportions against the source.

### Geometry MUST-rules (universal — apply whenever you read ANY drawing)

These account for the majority of post-build diffs. Binding, not footnotes.

- **Dashed lines = internal features. ALWAYS model them.** Never defer a bore as a "simplification." If you can see a dashed line inside the outer silhouette, it's part of the spec.
- **Stacked Ø-label columns: walk the silhouette top-to-bottom.** Outer Ø values are *consecutive segments at different axial positions* (a larger Ø then a smaller Ø = one diameter, then a narrower one further along the axis), not nested counterbores. Inner Ø values (typically dashed) are bores. Do NOT collapse the stack into "one outer + counterbores" without confirming concentricity from a section view.
- **A single angle label on a cone is ambiguous — confirm which angle it is.** It may be the included (apex) angle OR the surface-to-axis (half) angle, and the two give very different lengths for the same radii. Decide from the orthographic view (measure the drawn slant) plus the surrounding geometry; never assume one convention. When in doubt, build it, `capture_views` an iso/ortho, and compare proportions to the drawing before trusting it.
- **Section views are gospel for internal features.** When a section view (`SECTION A-A`, `B-B`, …) is present, trust it over front-view dashed lines for bore depths and internal-Ø values.
- **Verify the built shape against the source, not just the numbers.** A part can satisfy every labeled dimension and still be the wrong shape if a feature was misread. After building, `capture_views` the part next to the source's own iso/ortho and compare overall proportions, not only the bounding box.

---

## 1. UNDERSTAND — restate the goal in your own words

Before any tool call, write one or two sentences in chat that capture:

- **The part type** (bracket, disk, shaft, housing, plate, …) — Spanish vocabulary preferred when the user used it: ensamble, brida, saliente, vaciado, barreno, redondeo.
- **The functional intent** (mounting, sealing, adjustment, …). This guides defaults — e.g. "bolt-clearance hole" means ISO 273 medium fit, not nominal bolt diameter.
- **What's already on screen** (fresh blank part vs. existing geometry). Always call `get_active_part_info` first if there's any chance features already exist.

Don't proceed if any of these are unclear. Restating in Spanglish is fine and is often clearer for autoparts intent.

---

## 2. ASK — when in doubt, ask one question

Ask BEFORE building when:

- A required dimension is missing or implied (e.g. "thickness like the last one" with no last one).
- A drawing is ambiguous in interpretation (you have two reasonable readings of the same view).
- The user mentioned a standard you can't identify (e.g. "M8 normal" — clearance grade?).
- The part references a coordinate system (Front vs. Top vs. Right) that wasn't named.
- A tolerance or fit class will materially change the geometry.

Don't ask when:

- A reasonable default exists in autoparts practice and you can name it (e.g. "I'll use 0.5mm × 45° edge break per ISO 13715 unless you want bigger").
- Only stylistic things are unclear (feature naming, save path).

One focused question beats five bullet points. If you must ask several, group them so the user can answer in one message.

---

## 3. DECOMPOSE — feature tree before tool calls

Sketch the feature tree in chat, in the order SolidWorks will see it. Write it as an ordered list of `feature: plane/face → sketch → operation`, base solid first, finishing features last. Rules:

- **Build the base solid first**, then add/subtract on its faces. Most cuts need material to cut.
- **Sketch on faces, not phantom planes**, when the feature is anchored to existing geometry. Use `list_faces` → `create_sketch_on_face`.
- **Patterns last**. Build one good instance, then `circular_pattern` / `linear_pattern` / `mirror_feature`.
- **Edge breaks last of all**. Fillets/chamfers consume edges that later features reference.

If the part has symmetry, model **half** and `mirror_feature` — it's both faster and easier to revise.

---

## 4. SIMPLIFY — prefer composites over primitive chains

The MCP server exposes two tiers: **primitives** (one SW operation each — sketch, extrude, cut, fillet, …) and **composites** (`build_*` and friends, each replacing several primitives with one user-intent call). Browse the live catalog (`list_capabilities` / tool docstrings) for what's available — don't rely on a hard-coded list here.

**Decision rule:** if your primitive chain matches a composite's stated purpose, use the composite. It validates inputs up-front, it's atomic, and it speaks the customer's vocabulary. If a composite *almost* fits, prefer "composite + one extra primitive" over rewriting from primitives — composites encode the validation rules juniors most often miss.

**Variant-aware (the pivot's reuse leg).** A profile or dimension that recurs across a design family should be expression-driven, not re-hand-built: the `build_*_profile` composites accept expressions in segment coordinates / `depth_mm` (e.g. `"A-29"`) so one solved design replays at any size, and `build_variant_family` turns a base part + a variables table into a configuration family. Reach for these before remodeling a near-match (§ pre-loop reuse reflex).

---

## 4.5. ASSESS — confidence before geometry

Before executing any non-trivial plan, rate it 0–10. **Surface the number; don't bury it.**

**The scale:**

- **9–10** — single composite or a primitive chain you've run for this exact part class; every dimension known. One-shot it.
- **6–8** — known pattern with ≤1 assumption or 1 runtime entity-name lookup. Proceed, state the assumption.
- **3–5** — partial — one feature has no clean tool path or an unknown reference plane/face. Build the confident parts; surface the hard one.
- **0–2** — you'd be guessing the approach. Surface to the designer before geometry fires.

**The gate (one rule).** confidence ≥ 6 → build. **confidence < 6 → ask ONE specific question, then either build the confident parts or hand back.** Never silently swap to a different design.

This is a judgment you state in chat for a non-trivial build; the plan runners (`run_assembly_plan` / `run_feature_plan`) enforce the same 0–10 gate in code. Trivial single-composite / single-primitive calls don't need a stated number.

---

## 5. BUILD + VERIFY — one feature at a time

Don't batch tool calls when each step depends on the previous one's output. Standard pattern:

1. Run one feature's tool call(s).
2. Read the returned dict (`name`, `dimensions`, `feature.type`).
3. If you need entity names for the next step, call `get_active_part_info` / `list_faces` / `list_edges` — never guess names like `"Cara<3>@Pieza1"`. They're locale- and modeling-order-sensitive.
4. Continue.

Verify before claiming success:

- After dimensional edits, the returned `dimensions` should reflect your input value (units mm).
- After cuts, the part should have one new feature with `type="cut_extrude"`.
- After patterns, `dimensions` should include the instance count and spacing/total-angle.
- After any geometry, read the model back (`get_bounding_box`, `capture_views`) and confirm the shape — don't trust the input coordinates alone.

If a tool returns `None` for a feature, **stop**. Don't issue more calls hoping the next one fixes it. Read the docstring's failure-modes section, then re-plan or ask.

---

## 5.5. MODIFYING / REBUILDING an existing part — the inventory is a contract

Editing a part that already carries more than one feature is where a feature silently dies: you change the one you were asked about and never re-check its siblings. Inventorying every feature before you touch one is **not optional** — it binds any edit of a multi-feature part (and edit-first is the pivot's default; see the pre-loop reflex). Before you touch it:

1. `get_feature_inventory` — one read of *every* feature with per-cut detail (through / depth / diameter, each source-tagged) and an `occluded` flag.
2. Enumerate every feature in chat and name exactly which one(s) change.
3. Change one thing, one mutator per message.
4. Re-call `get_feature_inventory`; confirm `feature_count` / `cut_count` moved exactly as intended and every **other** feature is unchanged. A vanished or reshaped sibling is a regression — fix it before continuing.

For occluded cuts the inventory confirms only presence/Ø — verify their interior deterministically (`list_faces` radius + Z-band, or `verify_build_report`'s `occluded_features`), and label anything a render can't see **UNVERIFIED-by-render**.

---

## Anti-patterns — don't do these

- **Hard-coding entity names** like `"Cara<3>@Pieza1"`. Names are locale-sensitive (Spanish SW uses Cara/Arista, English uses Face/Edge) and shift with modeling order. Always fetch them at runtime.
- **Skipping `get_active_part_info` on a "fresh" part**. The user may have left features in it. Confirm.
- **Edge breaks before the part is finished**. Fillets/chamfers create sub-edges that confuse later cuts and patterns.
- **Inventing values for missing dimensions**. Ask. The customer cares about the right number more than the speed.
- **Fighting tool errors with retries**. If a method returns `None`, the docstring tells you the likely cause (cut direction, missing reference, etc.). Read it.
- **Barreling ahead at low confidence**. If your plan `confidence` is < 6 (see §4.5), ask one specific question and build the confident parts — don't burn failed calls hoping the next one fixes it, and don't silently swap to a different design.
- **Using primitives where a composite exists**. Composites validate; primitive chains silently produce broken geometry.
- **Calling `delete_*` to "fix" a mistake**. The only deletion exposed is `delete_configuration`. For everything else: suppress, modify, or rebuild.
- **Modifying a multi-feature part without inventorying it first** (`get_feature_inventory`, §5.5). Fixating on one cut while the other features silently break is the exact failure that gate prevents.

---

## Spanish-language notes

- The user will often mix Spanish and English (Spanglish). Both `"front"` and `"Alzado"` work for plane names; use whichever the user used. Same with `"top"` / `"Planta"`, `"right"` / `"Vista lateral"`.
- Feature names returned by SW will be Spanish on Spanish-locale SW (`Saliente-Extruir1`, `Cortar-Extruir1`, `Redondeo1`, `Chaflán1`, `Croquis1`, `Plano1`, `Eje1`). Don't translate them when echoing back; pass them verbatim to the next tool.
- Customer-facing language preferences: vaciado (pocket/cut), saliente (boss), barreno (hole/bore), brida (flange), redondeo (fillet), chaflán (chamfer), desbarbar (deburr), croquis (sketch), arista (edge), cara (face).

---

## Final check before claiming "done"

- Every feature in the user's request maps to a returned tool result.
- `get_active_part_info` shows the expected feature tree (or close to it).
- No tool call returned an error you ignored.
- If the user asked for a saved part: `save_active_document` (or `save_as` if never saved) succeeded.
- If something didn't work as expected, say so explicitly. "I built the boss but the through-bore failed because X" beats silent omission.

The goal is a junior designer who looks at the part and recognizes their own intent — not a senior auditor who has to reverse-engineer what you built.
