# CLAUDE.md

Operating rules for any Claude Code session in this repo. Auto-loaded every turn — keep it tight.

---

## Project context

`MCP_CAD` is a **Spanish-language, OEM-NDA-safe, SolidWorks-resident AI copilot for Mexican autoparts PYMEs** (Bajío tier-1 suppliers to Schaeffler / DENSO / Aisin / Toyoda Gosei). Juniors drive SolidWorks via a local MCP server because senior CAD talent leaks to the OEMs. Pre-product, self-funded. Positioning: **Spanish, on-prem, SolidWorks, PYME.**

**Product direction (June 2026 pivot — `docs/AUTOMATION_LANE.md`, memory `mecagent-competitor`).** From-scratch generation of complex parts hit a hard ceiling — from images (PDF→CAD, retired) *and* from prompts (a funded competitor's CEO admits autonomous part creation "can only create simple parts"). So the ROI, and where investment goes, is **task/batch AUTOMATION + contextual reuse** — many-file custom-property / export / drawing-doc / BOM / health ops, delivered through the same constrained, auditable, on-prem surface (the batch lane; a *proposal*, see `docs/AUTOMATION_LANE.md`). **Shipped substrate it builds on:** assembly orchestration + part-index/library reuse + variant families. **Legacy (deprioritized):** single-part generation from prompts and images. Reuse/edit over generate.

---

## Critical product constraints (DO NOT VIOLATE)

1. **Geometry stays on the customer's machine.** `.sldprt`/`.sldasm`/`.slddrw` files never leave the host. Only abstracted text intent + structured tool args are transmitted.
2. **Constrained tool surface.** AI orchestrates pre-defined deterministic operations — does NOT invent geometry or call arbitrary SolidWorks API methods.
3. **Human-in-the-loop on every model change.** Every AI suggestion needs explicit designer approval.
4. **Customer credentials are sacred.** API keys live in customer-controlled config; never logged, telemetered, or committed.
5. **No telemetry of customer work.** Zero analytics that capture model contents, file names, geometry patterns, or anything derived from customer designs.

If a change would weaken any of these — surface the tradeoff before merging.

> **Runtime enforcement.** Constraints #1/#4/#5 are also enforced deterministically by `PreToolUse` hooks in `.claude/settings.json` (helpers under `scripts/hooks/`) that block git-staging or network-exfil of customer geometry, secrets, and PII. The hooks are a backstop, not a sandbox — this prose stays the source of truth.

---

## Code architecture

Two source files share a Protocol seam:

- **`src/mcp_cad/server.py`** — FastMCP server. Declares the `@mcp.tool()` functions and binds each to one module-level `client`. Module catalog + MCP `initialize` preamble auto-generate from the FastMCP registry.
- **`src/mcp_cad/solidworks.py`** — `SolidWorksClient` Protocol (the contract), `MockSolidWorksClient` (in-memory fake), `WinComSolidWorksClient` (pywin32 late-binding COM driver, Windows-only). All COM constants and DISPID/typelib metadata live here.

**The swap point.** Default is the live COM driver. `MCP_CAD_USE_MOCK=1` swaps in the mock (non-Windows boxes / fast iteration). Tool functions in `server.py` are stable across both — never reach into pywin32 from `server.py`; new behavior goes on the Protocol first.

**Tool surface.** The authoritative live list is `list_capabilities()` / the `server.py` docstrings — don't trust hard-coded counts in prose. The server cannot defer its own tool schemas — every tool description ships on each `tools/list`, so per-session docstring length **is** the always-on context budget (guarded by `tests/test_context_budget.py`); the tool deferral you see in Claude Code is a harness feature, not server-controlled.

**Adding a new tool.** (1) Add method to the `SolidWorksClient` Protocol. (2) Implement on `MockSolidWorksClient`. (3) Implement on `WinComSolidWorksClient` — verify COM constants against the swconst typelib; methods like `AddMate3` / `SelectByID2` cannot be marshalled by late-binding dispatch and need DISPID + `_oleobj_.InvokeTypes` (see `_DISPID_*` / `_*_ARGS` blocks in `solidworks.py`). (4) Expose as `@mcp.tool()` in `server.py`. Exception: advisory / non-geometry tools (`clarify_autoparts_intent`, `list_capabilities`, `list_recent_plans`) and composites (`build_*`) live only in `server.py` and skip the Protocol/COM legs.

---

## Repository map (read-through, July 2026)

The tree is broader than the two-file seam above — the full component inventory, as read:

**Execution backends (three, behind the one `SolidWorksClient` Protocol seam):**

1. `MockSolidWorksClient` — deterministic in-memory fake (`MCP_CAD_USE_MOCK=1`, non-Windows dev)
2. `WinComSolidWorksClient` — out-of-process pywin32 COM driver (in `solidworks.py`, ~13k lines; empirically-verified COM constants, DISPID + `InvokeTypes` workarounds). **Default.**
3. **C# in-process add-in** (`addin/`, .NET 4.8) — loads inside `SLDWORKS.exe`, serves the same constrained op surface over the named pipe `\\.\pipe\mcp_cad_bridge` (`src/mcp_cad/addin_client.py` is the Python side). Opt-in via `MCP_CAD_USE_ADDIN=1`; unported methods fall back to COM. Registered via 64-bit RegAsm (`addin/register.ps1`); parity/wave checkers live in `tools/addin_*`.

**`src/mcp_cad/` (the MCP tool server, ~21k lines):** `server.py` (~8k lines, FastMCP tools + auto-generated catalog via `catalog.py`), `solidworks.py`, plus the `record → review → run` orchestrators — `assembly_ir.py` (assembly plans, mate-count gate), `batch_ir.py` (batch jobs over many files — **built and tested**, even where docs still say "proposal"), `macro_ir.py` (macro/codegen lane), `drawing_ir.py` (legacy/dormant spec→build spine) — and `part_index.py` (PDM-lite reuse index), `verification.py` (bbox/mass/feature-count/render evidence), `dsl.py` (fluent build123d-style DSL → `execute_batch`), `vocabulary.py` (Spanglish glossary).

**`src/mcp_cad_copilot/` (the product runtime, JavaScript component included):** thin agent loop over the Anthropic API replacing the Claude Code dev harness. FastAPI + SSE bound to localhost, one session == one chat == one live MCP/SolidWorks connection, designer-approval gating (`policy.py`), spawns the MCP server over stdio (`mcp_bridge.py`). The **Axon** frontend lives in `web/` — `index.html`, `chat.jsx`, `tweaks-panel.jsx`, with a vendored React/Babel runtime and fonts (offline, no CDN, no Node build). `packaging/` bundles backend + frontend + tool server into one Windows exe via PyInstaller; `__main__.py` dispatches roles on env flags (`MCP_CAD_RUN_SERVER=1` = stdio tool server, default = WebView2 desktop app).

**Verification surfaces:** 32 unit-test files in `tests/` (run without SolidWorks), `validation/` live-SolidWorks probes + the assembly-campaign (require a running SW), `tools/addin_*` add-in parity checks, `tools/eval_scorecard.py` + `tests/eval_cases`.

**Known doc drift:** `README.md` lags the code — it does not mention the C# add-in, the copilot runtime, packaging, or that `batch_ir.py`/`macro_ir.py` exist as code (it still calls the batch lane "not yet built"). Trust the tree and `list_capabilities()` over prose counts.

---

## Build discipline

- **One tool, end-to-end, before the next.** Protocol → mock → COM pipeline. No premature abstraction; no batched half-implementations.
- **Deterministic tools, AI-orchestrated.** The AI chooses which tool to call and with what arguments — not what to generate.
- **Deletion is deferred.** Only `delete_configuration` is exposed (configurations are pure metadata). Use suppression for reversible "make this go away" needs.
- **Verify, don't trust — but defer the render.** Render (`capture_views`) at the END of a build/batch or a checkpoint, NOT after every feature (each render is heavy tokens). Between features trust cheap signals: mutators stamp a live `receipt.feature_count` on their result (server-side post-mutation read, default ON; see `docs/TOOLS.md` "Mutation receipt"), and `execute_batch`/`run_feature_plan` return a `summary` with feature count + bbox — a separate `get_active_part_info` per feature is redundant (reserve it for anomalies: missing receipt, unexpected count, lost response). The END-of-build `verify_build_report` is mandatory — bundle the final render into it (`capture_view_names=[...]` does verify + render in one call). Per-feature renders are a debugging tool for a flaky build, not the default cadence. Never trust a heuristic that it "looks right." **Harness backstop:** a `Stop` hook (`scripts/hooks/done_gate.py`) defers a premature stop ONCE when geometry changed with no `verify_build_report`/`capture_views` after the last mutation — verify (or report honestly), then stop again.
- **Prefer the open document.** Call `get_active_part_info` first; continue work in the already-open part/assembly. Only call `new_part`/`new_assembly` if the user explicitly asks or SW is closed. Save early.
- **Reuse-first, edit-first (the automation pivot — `docs/AUTOMATION_LANE.md`).** Generating a complex part from scratch (prompt OR drawing/PDF) is legacy and NOT the focus — reuse or edit instead. NEW-part request → "¿ya hicimos algo así?": `query_part_library` first when an indexed folder exists; a near-match becomes a variant (`build_variant_family`, or the same `build_*_profile` call with a new `variables` dict — coordinates accept expressions). EDIT request ("hazlo 5mm más largo") → `list_dimensions` → match the spoken value to a dim → `modify_dimension`; never rebuild what a dimension can move. Assembly + the part-index are the substrate the (proposed) batch lane builds on.
- **Spanish-language is a product requirement, not a translation.** Tool docstrings + error messages use Spanglish CAD vocabulary (`ensamble`, `croquis`, `redondeo`, `vaciado`, `chaflán`, `barreno`, etc.). Plane-name args accept both English (`"front"`/`"top"`/`"right"`) and Spanish UI names (`"Alzado"`/`"Planta"`/`"Vista lateral"`) — preserve this dual-input pattern.
- **Scope honestly, don't guess.** Can't one-shot a feature → ask ONE specific question, then build the confident parts or hand back. Never silently swap to a different design; never invent dimensions or OEM specs. (The plan runners `run_assembly_plan` / `run_feature_plan` still carry a 0–10 confidence gate; the standalone part-plan tool was retired in the pivot.)
- **Internal features can't be silently dropped (dormant spec→build spine).** The legacy generate-from-spec spine — `record_drawing_spec` → `compile_feature_plan_from_drawing_spec` → `run_feature_plan` — ENFORCES recorded `internal_features`: compile flags any unmodeled bore/groove, run blocks on it (override only after review). PDF *perception* (`render_pdf_page`) is retired; this whole path is legacy/dormant (the batch lane mirrors its record→review→run spine). See `docs/AUTOMATION_LANE.md`.

---

## Agent roles

Use **Fable Five** as the orchestrator and **Sonnet 5** as the executor.

**Fable Five (orchestrator) should:**

- Understand the repository architecture
- Break large tasks into focused workstreams
- Delegate implementation and investigation to Sonnet 5
- Review findings, diffs, risks, and validation results
- Prevent conflicting or out-of-scope changes
- Produce the final integrated result

**Sonnet 5 (executor) should:**

- Inspect the assigned code
- Gather evidence before making changes
- Implement focused changes in small batches
- Run relevant tests, builds, linters, and type checks
- Report what changed, why, risks, and validation results

For this repository, treat Python, C#, JavaScript, MCP, and the SOLIDWORKS add-in as **separate but connected components**.

**Hard rules:**

- Do NOT remove code based only on static references. Check dynamic imports, reflection, MCP registration, COM registration, SOLIDWORKS callbacks, configuration, installers, tests, and string-based protocol dispatch first.
- Do NOT make destructive, breaking, publishing, registry, or Git-history changes without explicit approval.
- Do NOT claim SOLIDWORKS integration was tested unless it was actually run with SOLIDWORKS.

---

## Agent deployment (sub-agents)

Delegation lives in the harness layer (`.claude/agents/*.md`, `.claude/skills/`), NOT in new MCP tools — every MCP tool docstring is permanent always-on context, so the geometry surface stays lean while agents/skills carry orchestration. Roster (operational detail lives in each agent's own `.md`):

- **`part-build-executor`** (Sonnet) — executes an approved plan/tool-list EXACTLY; has NO source-reading tools by construction. One mutator per message, `feature_count` readback as receipt, at-most-once on a lost response, stop-and-report on failure.
- **`build-verifier`** (Opus, read-only) — owns occluded-cut verification (section render + `list_faces`), not just the iso diff.
- **`autoparts-researcher`** — SolidWorks-API / autoparts-process / industry-standards research; use it (not general-purpose) for that work.

**Serial-geometry rule (hard).** SW COM is single-process/synchronous — geometry MUTATION is never parallel: route every build through ONE executor, serially. Only read-only agents may fan out. The planner→executor handoff is a TEXT artifact (parsed dims + a compiled plan / ordered tool list), never a re-readable source.

**Runaway-build caps (harness-enforced, agent-unaware).** A `PreToolUse` hook (`scripts/hooks/executor_caps.py`) caps each autonomous streak (calls since the last human message): 120 geometry mutators / 60 min wall-clock / 6 consecutive failed calls (`MCP_CAD_MUTATOR_CAP` / `MCP_CAD_STREAK_MINUTES` / `MCP_CAD_CONSEC_FAIL_CAP`; ≤0 disables). Hitting a cap means stop and report — reads stay allowed so the report can still be written; a new human message resets. Do NOT teach agents to reason about the caps; the block message itself instructs them.

---

## Documentation discipline

The guidance docs (`PART_DESIGN.md`, `ASSEMBLY_DESIGN.md`, `FIELD_NOTES.md`, and the per-tool `docs/TOOLS.md`) hold **universal advice only**. Do NOT bake in part-specific content — no recipes for one physical part, hard-coded dimension sets, worked examples tied to a single drawing/exercise, or dated "burned a build" anecdotes. State the principle, not the instance: **a rule you can't phrase without naming a specific part is an anecdote, not a rule.** Part specifics live in tool docstrings (illustrative tool usage is fine) or the live model — the drawing/model is ground truth, never a dimension written down in a doc. When a lesson comes from a failure, generalize it: keep the rule, drop the part.

---

## Reference documents (read on demand)

| File | When to read |
|---|---|
| `docs/AUTOMATION_LANE.md` | The product direction — batch/automation lane scope (a *proposal*). Read before any automation/batch-shaped task or when scoping new surface. |
| `ASSEMBLY_DESIGN.md` | Before any assembly task — SKELETON→PARTS LIST→MATE PLAN→INSERT+MATE→VERIFY→SAVE, mate-or-incomplete invariant. The shipped substrate the batch lane builds on. |
| `PART_DESIGN.md` | Before building/modifying a part (as substrate — a component to assemble, a base to vary). **When the `build-part` skill is loaded, skip the wholesale read** (the skill embeds the loop). |
| `FIELD_NOTES.md` | Once at session start, ONLY if the task touches SolidWorks geometry (skip for pure code/doc tasks, and when the build skill is loaded — it embeds these rules). |
| `docs/TOOLS.md` | The relevant tool's section **when a tool call fails or its args are unclear — not preemptively**. Per-tool args, gotchas, recipes. |

---

## Project-specific gotchas

- **SolidWorks COM is finicky.** Stateful, single-process, modal-dialog-sensitive. Synchronous orchestration only — no concurrent calls.
- **Units: Protocol is mm, COM is meters.** All MCP/Protocol surfaces use mm; conversion happens at the `WinComSolidWorksClient` boundary via `_M_PER_MM`. Stay mm-native above the COM layer.
- **pywin32 late binding has marshalling holes.** Use DISPID + `_oleobj_.InvokeTypes` with explicit argTypes (see prior art in `solidworks.py`); don't fight late binding.
- **SW entity name strings are locale- and modeling-order-sensitive.** Things like `"Cara<1>@bracket_L-1@assy"` change with SW UI language and modeling history. Never hard-code; copy verbatim from `get_active_assembly_info` at runtime. Prefer `add_mate_by_face_position` / `stack_components` over raw entity-name mating.
- **Customer geometry never enters the repo.** `.sldprt`/`.sldasm`/`.slddrw`/`.STEP` are gitignored. Build synthetic fixtures from scratch.
- **Phantom tool output (harness hazard).** The tool-runner can cancel batched calls and inject a fabricated "success," so a mutating tool's success *message* is never proof — the proof is a LIVE read, and **`receipt.feature_count` is the primary signal** (do not require bbox to change: the mock bbox is a constant, and cuts/fillets/`modify_dimension` legitimately leave the envelope unchanged). The END-of-build `verify_build_report` is the independent re-read that catches a wholly fabricated result, receipt included. Issue `mcp_cad` **mutators one-per-message**, never batched in parallel — the server is synchronous, so parallelism buys nothing and only widens the cancel-and-fabricate surface. Never blindly re-call a mutator on a lost/odd response (at-most-once, mirroring `addin_client.py`); use `execute_batch` / `run_feature_plan` for genuine multi-op work.

---

## When in doubt

Stop and ask in chat. Don't optimize past the product constraints without surfacing the tradeoff.
