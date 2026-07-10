# AUTOMATION_LANE.md — batch/task automation as a product axis

> **Status:** Lane 1 (cross-file batch) SHIPPED — Tiers 1–5 (custom properties,
> export, drawings-via-properties, health/interference, BOM) live behind two MCP
> tools, `record_batch_job` / `run_batch_job` (per-tool args in `docs/TOOLS.md`).
> The COM legs are code-complete but **host-unverified** (built/tested on a
> Linux/mock box); live SolidWorks verification on a Windows+SW host is the
> remaining gate before relying on a COM leg. The **macro/codegen lane** (raw VBA
> via `RunMacro2`, tools `record_macro_job` / `run_macro_job`) is now **also
> built** — founder-approved, it **deliberately crosses constraint #2** for task
> breadth, with rails (record→review of the source, on-host audit log, temp
> `.swb` deleted after run); see §9. This lane IS the product direction:
> generating complex parts from
> scratch — from prompts AND from drawings/PDF — is deprioritized (no one has
> cleared the model-perception ceiling); we route around it. Authored 2026-06-12
> off the MecAgent competitive teardown (see memory `mecagent-competitor`).

---

## 1. Why this lane

The build loop keeps *simplifying* complex parts because from-scratch generation of
complex geometry has a hard ceiling — the same wall we hit on PDF intake and pivoted
away from (memory `pivot-prompt-to-cad`). The competitive evidence says nobody has
beaten that ceiling, including a funded competitor:

- **MecAgent** ($3M raised, ~10k users, Ford/Audi/Tesla interest) markets "text → 3D
  model," but its *traction* examples are **automation of repetitive / at-scale work**:
  renaming across 70,000 drawings (2 months → hours), batch multi-format exports
  (8–12 h/week saved), mass property/title-block edits. Its mechanism is an LLM
  authoring **VBA/COM macros against the full native API** — exactly what our
  constraint #2 forbids.

Two conclusions:

1. The ROI in this market is in **task automation + contextual reuse**, not in a
   better single-part generator. Routing *around* the geometry ceiling beats
   fighting it.
2. The lever that gives a macro-based competitor its breadth (arbitrary generated
   code) is the precise thing our constrained-surface / NDA-safe / on-prem
   positioning rules out. So our automation lane must deliver the same *value*
   through a **fixed, auditable set of deterministic operations** — which is a
   *stronger* enterprise story, not a weaker one (see §6).

This lane also compounds with work already shipped: the assembly orchestrator needs a
standard-part catalog to be useful, and the part index (`build_part_index`) is exactly
the fileset/metadata substrate a batch driver needs.

---

## 2. What exists today vs. the gap

The current surface is **single-active-document and geometry-centric.** Verified
present: `open_document`, `close_active_document`, `save_active_document`, `save_as`,
and `execute_batch` — but that batch is **intra-document** (a sequence of geometry ops
on the *one* open part, then a rebuild; see `WinComSolidWorksClient.execute_batch`).

Automation is a **different axis**: operate over *many files*, on the
*metadata / drawing / export* surfaces. Almost all of it is greenfield. Confirmed
absent today:

| Capability | Present? |
|---|---|
| Cross-file batch driver (op over N files) | ❌ (only intra-doc `execute_batch`) |
| Custom-property read/write | ❌ |
| Export / format conversion (STEP, PDF, DXF, STL, eDrawings…) | ❌ |
| `.slddrw` drawing-document editing (title block, rev, print) | ❌ (the "drawing" symbols in `server.py` are the legacy **PDF-intake** path) |
| BOM extraction / reporting | ❌ |
| Rebuild-health / interference / dangling-ref checks | ❌ |

---

## 3. Architecture — `BatchJobPlan` as the third plan type

We have already built the record→review→run orchestrator **twice**: `FeaturePlan`
(`drawing_ir.py` + `record_drawing_spec`/`compile_feature_plan_from_drawing_spec`/
`run_feature_plan`) and `AssemblyPlan` (`assembly_ir.py` + `record_assembly_plan`/
`run_assembly_plan`). The automation lane is the **third instance of the same spine**,
in a new `batch_ir.py`:

```
record_batch_job(operation, fileset, params)   # advisory; resolve scope, DRY-RUN preview, warnings, go-rec
        ↓  human reviews the preview  ←  THIS is the approval
run_batch_job(job_id, continue_on_error=True)   # per-file receipt + complete failure manifest + on-host log
```

Design decisions, each inherited from the two existing orchestrators:

- **Dry-run-preview *is* human-in-the-loop (constraint #3), adapted to scale.** You
  cannot approve 70,000 files individually, so the human approves
  **operation + scope + a before→after diff** (e.g. *"23 files match; here is each
  property's old→new value; 2 are read-only; 1 has a missing reference"*).
  `record_batch_job` produces this preview and mutates nothing; `run_batch_job`
  only writes after an explicit second call. Same two-call approval as the part/
  assembly plans.
- **Fileset resolver reuses `build_part_index`** — folder + glob + recursive, or an
  explicit path list. Resolving a fileset is path-metadata only; no geometry is read
  or transmitted at scope time.
- **Constrained allow-list** `_BATCH_JOB_TOOL_ALLOW`, separate from
  `_PLAN_TOOL_ALLOW` / `_ASSEMBLY_PLAN_TOOL_ALLOW` (the codebase already keeps these
  separate on purpose — each surface's rollback/safety story differs). The AI chooses
  *operation + args + scope*; it never authors code.
- **Per-file receipt** (`opened / op-result / saved / closed`) is the cheap live
  signal between files; a **complete manifest** logs every file touched with its
  before/after value. A big job runs `continue_on_error=True` but **every skip is
  reported** — silent truncation is the cardinal sin (a 70k job can't halt on file #4,
  but it also can't pretend file #4 succeeded).
- **Deletion stays deferred** (constraint in `CLAUDE.md`): no batch op deletes files.
  "Rename" is property-edit or copy; a destructive move requires an explicit,
  separately-gated flag.

---

## 4. Operation catalog (verbs), in ROI order

Each verb is one deterministic Protocol primitive (Protocol → mock → COM), added
behind the two `batch_job` tools. Build top-down by ROI.

### Tier 1 — Custom properties / rebrand  ← **BUILD FIRST**
MecAgent's #1 traction example, and **pure metadata, zero geometry risk.**
- `get_custom_properties(doc)`, `set_custom_property(doc, name, value)`, find/replace
  across a fileset.
- COM: `ModelDocExtension.CustomPropertyManager(config).Get/Add3/Set`.
- Drives title blocks, BOM columns, part numbers, supplier fields.
  *"Cambia la propiedad 'Proveedor' a 'X' en toda la carpeta."*
- Exercises the entire batch skeleton (resolve → silent-open → set → save → close →
  manifest) on the safest possible verb.

### Tier 2 — Export / convert
MecAgent's #2 example (8–12 h/week).
- `export_document(doc, format, out_path)` → STEP / IGES / Parasolid / DXF-DWG
  (sheet-metal flat pattern + drawings) / PDF (drawings) / eDrawings / STL / image.
- COM: `ModelDocExtension.SaveAs3` (format by extension) and format-specific paths
  (e.g. `ExportToDWG2` for flat-pattern DXF). **Likely needs DISPID + `InvokeTypes`**
  marshalling — verify against the swconst typelib like the existing `AddMate3` /
  `SelectByID2` prior art.
- Export writes geometry to a **local** file — fine under constraint #1; never route
  an exported file off-host.

### Tier 3 — Drawings (`.slddrw`)  ← biggest "wow", fiddliest
Where the 70k-drawing example actually lives.
- Open drawing, update title-block / revision fields (mostly custom properties under
  the hood), batch print-to-PDF, re-link drawings to renamed models.

### Tier 4 — Health / standards-lite
A grounded subset of MecAgent's "compliance check" without a heavy rules engine.
- Force rebuild + report rebuild errors; over-defined sketches; dangling external
  refs; assembly interference detection.
- COM: `ModelDoc.ForceRebuild3`, `AssemblyDoc.InterferenceDetectionManager`.

### Tier 5 — Reporting / BOM
Reads → local file.
- Assembly BOM → CSV/Excel; mass/material rollup (`get_mass_properties` already
  exists, just needs the batch rollup).

---

## 5. The hard part — the loop, not the verbs

Each verb is a handful of COM calls. The engineering risk is the **driver**.
SolidWorks COM is modal-dialog-sensitive (`CLAUDE.md` gotcha): a rebuild error, a
read-only file, or a missing reference throws a dialog that **hangs a headless loop.**
A robust batch driver requires:

- **Silent open** (`OpenDoc6` + `swOpenDocOptions_Silent`) and warning suppression
  (`SetUserPreferenceToggle` for the relevant warning dialogs).
- **Per-file timeout / watchdog** and **at-most-once** semantics — never blindly retry
  a file on a lost/odd response (mirror `addin_client.py`).
- **`continue_on_error=True`** for large jobs, paired with the **complete failure
  manifest** above.

Budget the effort here, not in the verbs.

---

## 6. Constraint compliance — a *stronger* story than the macro competitor

| Constraint | How the lane satisfies it |
|---|---|
| #1 Geometry stays on host | Every op runs locally against local files; AI transmits only `operation + args + file references`, never geometry. Exports land on-host. |
| #2 Constrained surface | Fixed, auditable `_BATCH_JOB_TOOL_ALLOW`; the AI selects op+args+scope, never writes code. We can tell an OEM-NDA customer *exactly* what the agent can touch — a macro-gen competitor cannot. |
| #3 Human-in-the-loop | Dry-run preview + explicit second `run` call = batch-scale approval (§3). |
| #4 Credentials sacred | No new credential path; runs in the customer's SW session. |
| #5 No telemetry | Manifest/log stay on-host; nothing derived from customer files is emitted. |

The constrained surface is the **wedge**, not the handicap: "auditable allow-list,
on-prem, Spanish" is precisely what a cloud + arbitrary-VBA competitor can't claim.

---

## 7. Build sequencing

Per build discipline (one tool end-to-end, Protocol → mock → COM → `@mcp.tool()`):

1. **`batch_ir.py`** — `BatchJobPlan` / fileset model / gates, mirroring `assembly_ir.py`.
   Dependency-free, `ValueError` validation, unit-tested against the mock with **no**
   SW import (mirror `tests/test_assembly_plan.py`).
2. **Tier-1 slice end-to-end:** Protocol `get_custom_properties` / `set_custom_property`
   + `resolve_fileset` → `MockSolidWorksClient` (in-memory fake files carrying property
   dicts) → `WinComSolidWorksClient` (CustomPropertyManager, silent open) →
   `record_batch_job` / `run_batch_job` tools.
3. **Live-verify** the Tier-1 slice on a synthetic folder of fixture parts (geometry
   never enters the repo — build fixtures from scratch).
4. Tiers 2–5 slot in as **additional allowed operations** behind the same two tools —
   no new tool per verb, so the always-on tool-description budget barely grows (guard
   with `tests/test_context_budget.py`).

---

## 8. Risks & open questions

- **COM loop robustness** (§5) is the dominant risk — prototype the silent-open +
  watchdog before committing to Tiers 3–5.
- **PDM / checked-out files** — read-only or checked-out files must be detected and
  reported, never force-written. Out of scope for v1 beyond detect-and-skip.
- **Drawing automation (Tier 3)** is materially harder than Tiers 1–2; treat as its
  own milestone.
- **Standards rules engine + cost estimation** (MecAgent features) are large, fuzzy,
  and domain-specific — **explicitly deferred** (see §9). Tier 4 is the lightweight
  health-check subset, not a compliance engine.
- **Licensing:** none required — every operation is local SW automation; no external
  catalog fetch in this lane (that's a separate "standard-part catalog" proposal).

---

## 9. Macro / codegen lane — BUILT (deliberately crosses constraint #2)

Originally listed here as out of scope; **founder-approved and now built** as the
*task-breadth* lever (the thing a macro-codegen competitor pulls — see memory
`mecagent-competitor`). The AI authors VBA source; `record_macro_job` is advisory
(reviewing `generated_source` IS the approval); `run_macro_job` materializes a
temp `.swb` on-host, runs it via `ISldWorks.RunMacro2` (`UserControl=False`,
`GetMacroMethods`, single-BYREF `RunError`), force-rebuilds, and deletes the temp.

This **knowingly crosses constraint #2** (the AI invokes arbitrary SW API) — the
deliberate trade for breadth. Crucially, **constraint #1 is NOT part of the trade**:
network-egress signals in the source (HTTP / stream / download / UNC) are a **hard,
never-overridable block** (`run_macro_job` Gate 0 — geometry can't leave the host,
no override). The other rails, because they cost ~nothing: record→review of the
source before run; an on-host audit log of the source that ran
(`MCP_CAD_MACRO_AUDIT_LOG`; the run flags `audit_recorded=false` + a warning if it
wasn't written); the `.swb` never leaves the host (VBA is text → constraint #1
holds) and is deleted after the run; the confidence + advisory gate severity of the
other lanes (a macro is always flagged `risky`, so every run requires an explicit
`override_warnings`). COM leg is **host-unverified** — probe the `RunMacro2` DISPID
on a Windows+SW host before relying on it.

### Still out of scope (v1)

- Raising the from-scratch geometry-**generation** ceiling (the lane exists to route
  around it).
- Any cloud / off-host execution (constraints #1, #5) — the macro `.swb` runs locally.
- A full standards-compliance rules engine and manufacturing cost estimation —
  revisit after Tiers 1–3 prove the driver.
- Macro fileset-fanout (run one macro over N files with copy-operate-inspect) —
  v1 runs a macro once against the active session; fanout is a later increment.

## 10. v1 "done" looks like

A junior says *"exporta toda la carpeta de bujes a STEP y PDF, y cambia el proveedor a
'X'"*, gets a dry-run preview of the 40 files and exact value changes, approves once,
and the job runs locally with a per-file manifest — including an honest list of the 2
files it had to skip and why. No geometry left the machine; the agent ran only
allow-listed ops.
