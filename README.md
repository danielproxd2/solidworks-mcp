# MCP_CAD

A SolidWorks-resident AI copilot for Mexican autoparts manufacturing PYMEs.

The product gives a junior, Spanish-speaking CAD designer an AI assistant that drives SolidWorks through chat — assembly mating, configurations, sketching, extrusion, edge-break — using a constrained, deterministic toolset that runs on the customer's own machine.

**Positioning:** Spanish, on-prem, SolidWorks, PYME — the four-word frame that separates this from every other AI/CAD product.

---

## Status

Pre-product, in structured discovery and customer validation. Self-funded.

> **Direction (June 2026 pivot).** From-scratch generation of complex parts — from images (PDF→CAD, retired) *and* from prompts — hit a hard model-capability ceiling that no one, including a funded competitor, has cleared. So the product now invests in **task/batch automation + contextual reuse**, routing *around* that ceiling, delivered through a constrained, auditable, on-prem surface (a *stronger* enterprise story than a cloud + arbitrary-macro competitor). See [`docs/AUTOMATION_LANE.md`](docs/AUTOMATION_LANE.md). Single-part generation from prompts/images is a legacy path.

The codebase is **substantial and running** even though no paying customer exists yet:

- **Live MCP tool surface** exposed via [FastMCP](https://github.com/modelcontextprotocol/python-sdk) ([`src/mcp_cad/server.py`](src/mcp_cad/server.py)) — **assembly orchestration + configurations** (skeleton/insert/mate, `record_assembly_plan` → `run_assembly_plan`), **part-design composites** (`build_*`) as substrate, **variant families** (`build_variant_family` + expression-driven profile coords), **library reuse** (`build_part_index` / `query_part_library` — "¿ya hicimos algo así?"), a `verify_setup` diagnostic, a `clarify_autoparts_intent` Spanglish vocabulary, a `capture_views` + `get_bounding_box` + `verify_build_report` verification loop, and document-lifecycle tools (`new_part` / `new_assembly` / `undo`)
- **Batch/automation lane** ([`docs/AUTOMATION_LANE.md`](docs/AUTOMATION_LANE.md)) — the forward direction: a `BatchJobPlan` (`record_batch_job` → `run_batch_job`) that operates over *many files* on the metadata/export/drawing-doc/BOM/health surfaces. **Built and tested** (`src/mcp_cad/batch_ir.py`), mirroring the shipped `record→review→run` orchestrators; the operation catalog continues to grow
- **Macro/codegen lane** ([`src/mcp_cad/macro_ir.py`](src/mcp_cad/macro_ir.py)) — `record_macro_job` → `run_macro_job` runs designer-reviewed VBA under a three-tier approval gate; a deliberate, gated exception to the constrained surface (see [`docs/AUTOMATION_LANE.md`](docs/AUTOMATION_LANE.md) §9)
- **Spanglish-autoparts vocabulary** ([`src/mcp_cad/vocabulary.py`](src/mcp_cad/vocabulary.py)) — ~20 curated terms (`rin`, `buje`, `soporte`, `brida`, `cubo`, `flecha`, `polea`, …) with primary archetype, alternatives, typical dimension ranges, and disambiguation questions. Surfaced via `clarify_autoparts_intent`; pulled before plan-mode to ground informal terms
- **Three execution backends** behind one Protocol — an in-memory mock (non-Windows dev), the out-of-process `pywin32` COM driver ([`src/mcp_cad/solidworks.py`](src/mcp_cad/solidworks.py)), and an **in-process C# add-in** ([`addin/`](addin/)) that serves the same op surface over a local named pipe
- **Resident copilot app** ([`src/mcp_cad_copilot/`](src/mcp_cad_copilot/)) — a thin agent loop over the Anthropic API with a local FastAPI + SSE surface, designer-approval gating, and a bundled "Axon" web UI; [`packaging/`](packaging/) builds it into a single Windows executable
- **Customer deployment guide** at [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — install, daily workflow, troubleshooting

The architecture is settled (Python + MCP + SolidWorks via COM or the in-process add-in, plus the resident copilot runtime); the product surface continues to evolve.

---

## Why this exists

**The problem.** Mexican autoparts PYMEs (30–200 employees) supply tier 1's like Schaeffler, DENSO, Aisin, and Toyoda Gosei. Senior CAD talent leaks to the OEMs and tier 1's, where pay is 2–3× higher. The juniors who stay can't reliably handle complex assembly work — mating, configurations, tooling. PYMEs cope with overtime, expensive consultants on retainer, training spend, or by refusing OEM jobs they can't deliver.

**The thesis.** The AI orchestrates SolidWorks. It does not invent geometry. The MCP server exposes a fixed set of typed, deterministic operations; an LLM (Claude) chooses which to call and with what arguments; every model change requires a designer's explicit approval before commit.

---

## Critical product constraints (DO NOT VIOLATE)

These are the contract with PYME customers whose OEM supplier agreements (e.g. Schaeffler) impose strict NDA and IP terms. If a code change weakens any of these, surface the tradeoff before merging.

1. **Geometry stays on the customer's machine.** `.sldprt`, `.sldasm`, `.slddrw` files never leave the host. The MCP server runs locally and uses SolidWorks COM in-process. Only abstracted text intent + structured tool-call arguments are transmitted.
2. **Constrained tool surface.** The AI orchestrates pre-defined SolidWorks operations. It does NOT call arbitrary SolidWorks API methods. Each tool is deterministic and reviewed.
3. **Human-in-the-loop on every model change.** No autonomous design changes. Every AI suggestion requires designer approval.
4. **Customer credentials are sacred.** API keys (Anthropic, etc.) are stored in customer-controlled config and never logged, telemetered, or committed.
5. **No telemetry of customer work.** No analytics that capture model contents, file names, geometry patterns, or anything derived from customer designs.

Lifted nearly verbatim from [`CLAUDE.md`](CLAUDE.md). Read that file before contributing.

---

## Architecture

```
  Designer chat: Claude Code / Claude Desktop      OR     Axon desktop app
                       │                                   (src/mcp_cad_copilot)
                       │  MCP over stdio                      │  HTTP + SSE (localhost,
                       │                                      │  token-gated)
                       ▼                                      ▼
              ┌──────────────── FastMCP server (server.py) ────────────────┐
              │            (the copilot spawns its own server child)        │
              └─────────────────────────────┬──────────────────────────────┘
                                            ▼  Protocol calls (mm + degrees, Spanglish errors)
                                   SolidWorksClient (Protocol)
                        ┌──────────────────┼──────────────────────┐
                        ▼                  ▼                       ▼
              MockSolidWorksClient  WinComSolidWorksClient   PipeAddinSolidWorksClient
              (in-memory fake;      (out-of-process pywin32  (named pipe to the C#
               non-Windows dev)      late binding, default)   in-process add-in)
                                            │                       │
                                            ▼ COM (m + radians)     ▼ in-process
                                        Running SolidWorks  ◄───────┘
```

Backend selection: `MCP_CAD_USE_MOCK=1` → mock; `MCP_CAD_USE_ADDIN=1` → in-process add-in (falls back to COM for unported methods); otherwise the out-of-process COM driver (default).

**Source files** sharing a single Protocol seam:

- [`src/mcp_cad/server.py`](src/mcp_cad/server.py) — FastMCP server. Declares the `@mcp.tool()` functions and binds each to a method on a single `client` instance. The module catalog (and the [MCP `instructions`](https://spec.modelcontextprotocol.io/specification/server/) preamble) is **auto-generated at module load** by walking the FastMCP registry — see `catalog.py`.
- [`src/mcp_cad/solidworks.py`](src/mcp_cad/solidworks.py) — Defines the `SolidWorksClient` Protocol, `MockSolidWorksClient` (deterministic fake), and `WinComSolidWorksClient` (live COM via `pywin32`). All COM constants and DISPID/typelib metadata live here.
- [`src/mcp_cad/addin_client.py`](src/mcp_cad/addin_client.py) — `PipeAddinSolidWorksClient`, the Python side of the named-pipe bridge to the C# add-in in [`addin/`](addin/).
- [`src/mcp_cad_copilot/`](src/mcp_cad_copilot/) — the resident copilot: agent loop (`agent.py`), FastAPI/SSE app (`app.py`), MCP subprocess bridge (`mcp_bridge.py`), approval policy (`policy.py`), and the vendored `web/` Axon UI.
- [`src/mcp_cad/vocabulary.py`](src/mcp_cad/vocabulary.py) — Curated Mexican-Spanish autoparts glossary surfaced via `clarify_autoparts_intent`.

**Units convention.** Protocol surface uses **mm** for lengths and **degrees** for angles. Conversion to SolidWorks-native meters/radians happens inside `WinComSolidWorksClient` only. Stay mm + deg native everywhere above the COM layer.

**Spanish-language is a product requirement, not a translation.** Tool descriptions, error messages, and UI text use the Spanglish CAD vocabulary Mexican designers actually use (`croquis`, `vaciado`, `redondeo`, `chaflán`, `barreno`, `ensamble`). Tools that accept plane names take both English (`"front"`/`"top"`/`"right"`) and Spanish UI names (`"Alzado"`/`"Planta"`/`"Vista lateral"`). Error messages follow the format:

```
<Spanish lead>: {dynamic detail}
[en: <English fallback>]
```

---

## Supported platforms & versions

| Component | Requirement |
|---|---|
| **OS** | Windows 10/11 for live operation (SolidWorks + COM/add-in). Development against the mock works on macOS/Linux. |
| **Python** | ≥ 3.10 |
| **SolidWorks** | A licensed local install — **not included** with this project. Verified against SolidWorks **2026**; `docs/DEPLOYMENT.md` targets **2024 or later** (the add-in is compiled against the interop assemblies of your installed version). |
| **.NET** | .NET Framework **4.8** — only for building the optional C# in-process add-in (`addin/`). Matches SolidWorks' own CLR. |
| **Node.js** | **Not required** — the Axon frontend ships pre-vendored React/Babel and has no build step. |
| **AI provider** | Anthropic Claude (`ANTHROPIC_API_KEY`, customer-controlled). |

Key Python dependencies (see [`pyproject.toml`](pyproject.toml)): `mcp` ≥ 1.0.0 (the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)), `pillow` (PNG downscaling), `pywin32` ≥ 306 (Windows-only, live COM). Optional extras: `dev` (pytest), `copilot` (fastapi, uvicorn, sse-starlette, anthropic, pywebview), `package` (pyinstaller). Tooling: [`uv`](https://docs.astral.sh/uv/) for dependency management. No linter or type checker is wired into the runtime by design; CI runs an advisory `ruff` pass.

---

## Quick start (developer)

```bash
git clone https://github.com/danielproxd2/MCP_CAD.git
cd MCP_CAD
uv sync --extra dev
```

Create a local `.mcp.json` at the repo root (this file is gitignored — each developer creates their own):

```json
{
  "mcpServers": {
    "mcp_cad": {
      "command": "uv",
      "args": ["run", "mcp_cad"]
    }
  }
}
```

Reload Claude Code. The `mcp_cad__*` tools should appear in the session's tool list.

**Develop on macOS or Linux:**

```bash
MCP_CAD_USE_MOCK=1 uv run mcp_cad
```

The mock keeps in-process state across calls and exercises the full Protocol contract.

---

## Quick start (Claude Code user)

Once the MCP server is connected, an LLM session sees:

- **`list_capabilities()`** — the authoritative live tool inventory (count + alphabetical names). Names only by design: full tool descriptions already ship with every `tools/list`, so the catalog confirms the surface without duplicating them.
- **`verify_setup()`** — diagnostic tool. Returns a checklist (MCP server / SolidWorks connection / active document) so a non-technical customer can confirm the install is healthy. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for the full customer onboarding flow.
- **`query_part_library(...)` / `build_part_index(folder)`** — library reuse. Index a folder of `.sldprt` into a local PDM-lite catalog, then ask "¿ya hicimos algo así?" before modeling — a near-match becomes a variant, not a remodel.
- **`record_assembly_plan(...)` / `run_assembly_plan(...)`** — the assembly orchestrator: pin skeleton + ordered components-with-mates as data, review, then insert+mate under one approval with a mate-count gate.
- **`build_variant_family(...)`** — a configuration family from a base part + a variables table (profile coordinates accept expressions like `"A-29"`, so one solved design replays at any size).
- **`clarify_autoparts_intent(term)`** — Spanglish vocabulary lookup. Returns the curated archetype + typical dimension ranges + disambiguation question for ~20 informal Mexican-Spanish autoparts terms, to ground the interpretation before modeling. See [`PART_DESIGN.md`](PART_DESIGN.md) §0.5.
- **`verify_build_report(...)`** — closes a build with bbox/mass/feature-count + occluded/internal-feature evidence (advisory; human visual diff still required).
- **MCP `initialize` preamble** — sent once per session. Carries the Spanish header + the reuse-first / edit-first / automation-first directives so the LLM routes through the right discipline.

> Legacy (dormant): a structured generate-from-spec spine — `record_drawing_spec` → `compile_feature_plan_from_drawing_spec` → `run_feature_plan` — still builds a part from a recorded spec and enforces its internal features, but generating parts this way is no longer the product focus (PDF *perception* was retired).

For the live, authoritative tool list call `list_capabilities()` from any MCP session. For per-tool documentation — args, returns, gotchas, examples, and workflow recipes — see [`docs/TOOLS.md`](docs/TOOLS.md).

---

## The resident copilot app (Axon)

Instead of Claude Code, the product ships its own runtime: a local FastAPI + SSE
backend, a designer-approval loop, and a native desktop window. It spawns its own
MCP server child, so you don't configure `.mcp.json`.

```bash
uv sync --extra copilot
export ANTHROPIC_API_KEY=sk-ant-...        # customer-controlled; never committed
uv run python -m mcp_cad_copilot           # opens the Axon desktop window
# headless (no window, for embedding/CI):
MCP_CAD_COPILOT_HEADLESS=1 uv run python -m mcp_cad_copilot
```

The HTTP surface binds `127.0.0.1:8765` and is **token-gated**: a per-launch secret
is auto-generated and injected into the local page, so the desktop UI works with no
setup. Binding a non-loopback host is refused unless you opt in explicitly — see
[Security considerations](#security-considerations).

To package it as a single Windows executable, see [`packaging/README.md`](packaging/README.md)
(`uv sync --extra copilot --extra package`, then `packaging/build.ps1`).

---

## The C# SolidWorks add-in (optional, faster backend)

The in-process add-in runs SolidWorks operations inside `SLDWORKS.exe`, avoiding
cross-process COM marshalling. It is additive and opt-in; unimplemented methods fall
back to the COM driver. Full details in [`addin/README.md`](addin/README.md).

```powershell
# Build (requires the .NET SDK; references your local SolidWorks interop assemblies)
dotnet build addin\MCP_CAD.Addin.csproj -c Release

# Register (elevated PowerShell)
.\addin\register.ps1

# Run the MCP server against the add-in
$env:MCP_CAD_USE_ADDIN = "1"; uv run mcp_cad
```

Uninstall: `.\addin\unregister.ps1` (elevated) removes the COM registration and the
SolidWorks discovery keys.

---

## Configuration

All configuration is via environment variables (no config file). Copy
[`.env.example`](.env.example) for the full annotated list. The most common:

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Anthropic key (customer-controlled; never logged) |
| `MCP_CAD_USE_MOCK` | off | Use the in-memory mock (non-Windows dev) |
| `MCP_CAD_USE_ADDIN` | off | Route through the in-process C# add-in |
| `MCP_CAD_COPILOT_HOST` / `_PORT` | `127.0.0.1` / `8765` | Copilot bind address |
| `MCP_CAD_COPILOT_TOKEN` | auto | Copilot auth token (set only for remote use) |
| `MCP_CAD_COPILOT_ALLOW_REMOTE` | off | Permit a non-loopback bind (requires a token) |
| `MCP_CAD_MUTATOR_CAP` / `_STREAK_MINUTES` / `_CONSEC_FAIL_CAP` | 120 / 60 / 6 | Runaway-build safety caps per autonomous streak |

## Verifying the connection

- From any MCP session, call **`verify_setup()`** — it returns a checklist (MCP server
  reachable / SolidWorks connected / active document / active backend).
- For the add-in specifically: `uv run python tools\addin_ping.py` should return
  `{"ok": true, "result": {"pong": true, "sw": "2026", ...}}`.
- The copilot's `GET /health` returns `{"ok": true, ...}` (no token required).

## Testing

```bash
uv sync --extra dev --extra copilot
MCP_CAD_USE_MOCK=1 uv run pytest -q          # full unit suite (no SolidWorks)
uv run python tools/eval_scorecard.py         # deterministic eval scorecard
```

The suite runs on macOS/Linux/Windows against the mock; `pywin32`-only tests skip
automatically off-Windows. `validation/` and `tools/addin_*` scripts require a live
SolidWorks install and are not collected by pytest. CI (`.github/workflows/ci.yml`)
runs the suite, the eval scorecard, an advisory `ruff` pass, secret scanning, and a
docs link check — all without SolidWorks.

## Security considerations

- **Geometry stays local.** CAD files never leave the host; only abstracted text
  intent and structured tool arguments are sent to the model. See the product
  constraints above and [`SECURITY.md`](SECURITY.md).
- **Copilot auth.** The local HTTP surface is token-gated and loopback-first; a
  non-loopback bind is refused without an explicit opt-in and an out-of-band token.
- **Macro lane.** `run_macro_job` executes designer-approved VBA — treat an approved
  macro as arbitrary code running with the operator's privileges.
- Report vulnerabilities privately per [`SECURITY.md`](SECURITY.md), not as public issues.

## Known limitations

- Windows + a licensed SolidWorks are required for live operation; everything else
  runs against the mock only.
- The copilot API has no per-request timeout on model/tool calls; a wedged SolidWorks
  modal dialog can stall a turn.
- The add-in has been verified against SolidWorks 2026; earlier versions are
  documented as supported but not continuously tested here.
- There are no automated C# or JavaScript tests yet; coverage is Python-against-mock.
- From-scratch generation of complex parts is a legacy path (see the pivot note above).

---

## Project layout

```
MCP_CAD/
├── README.md                     # this file
├── CLAUDE.md                     # operating rules — read before contributing
├── CONTRIBUTING.md               # dev setup, test workflow, conventions
├── SECURITY.md                   # security policy + deployment guidance
├── LICENSE / NOTICE              # Apache-2.0 + third-party attributions
├── PART_DESIGN.md                # prompt-engineering guide for part-design tasks
├── ASSEMBLY_DESIGN.md            # prompt-engineering guide for assembly tasks
├── FIELD_NOTES.md                # compact operating cheat-sheet
├── pyproject.toml / uv.lock      # deps, console scripts, pinned tree
├── docs/
│   ├── AUTOMATION_LANE.md        # product direction — batch/macro lane scope
│   ├── TOOLS.md                  # per-tool reference doc
│   └── DEPLOYMENT.md             # customer deployment guide
├── src/mcp_cad/                  # the MCP tool server
│   ├── server.py                 # FastMCP entry (+ catalog.py auto-catalog)
│   ├── solidworks.py             # Protocol + Mock + WinCom COM driver
│   ├── addin_client.py           # named-pipe client for the C# add-in
│   ├── assembly_ir.py / batch_ir.py / macro_ir.py   # record→review→run orchestrators
│   ├── drawing_ir.py             # dormant DrawingSpec / FeaturePlan compiler (legacy)
│   ├── part_index.py / verification.py / dsl.py / vocabulary.py
├── src/mcp_cad_copilot/          # resident copilot runtime (FastAPI + SSE + Axon UI)
│   └── web/                      # vendored React/Babel frontend (no build step)
├── addin/                        # C# .NET 4.8 in-process SolidWorks add-in
├── packaging/                    # PyInstaller build for the Windows exe
├── tools/ / validation/          # live-SolidWorks parity checks & probes
├── tests/                        # pytest suite (mock-backed, SolidWorks-free)
└── .claude/ / .codex/            # agent & skill definitions, hook config
```

`prospects/`, `interviews/`, `customers/`, and any `*.sldprt` / `*.sldasm` / `*.slddrw` / `*.STEP` files are gitignored.

---

## Contributing

Contributions are welcome. See [`CONTRIBUTING.md`](CONTRIBUTING.md) for dev setup, the
test workflow, and conventions, and [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) for
community expectations. This is an early-stage project, so opening an issue to discuss
a change before a large PR is appreciated.

**Adding a new tool — the pipeline:**

1. Add the method to the `SolidWorksClient` Protocol.
2. Implement on `MockSolidWorksClient` with a deterministic fake.
3. Implement on `WinComSolidWorksClient`. Verify COM constants against the swconst typelib — many constants in `solidworks.py` carry "verified empirically" comments because pywin32 late binding misreports some values. Some methods (`AddMate3`, `SelectByID2`) cannot be marshalled by late-binding dispatch and must be invoked via DISPID + `_oleobj_.InvokeTypes`. Use the existing `_DISPID_*` / `_*_ARGS` blocks as prior art.
4. Expose as `@mcp.tool()` in `server.py`. The module catalog regenerates automatically — no manual catalog updates.

**Build discipline.** One tool, end-to-end, before the next. No premature abstraction; no batched half-implementations. The forward wedge is *task/batch automation* ([`docs/AUTOMATION_LANE.md`](docs/AUTOMATION_LANE.md)); assembly orchestration + library reuse are the shipped substrate it builds on.

**Behavioral guidelines** ("Karpathy guidelines" in `CLAUDE.md`):

- **Think before coding** — state assumptions explicitly, surface tradeoffs.
- **Simplicity first** — minimum code that solves the problem, nothing speculative.
- **Surgical changes** — every changed line should trace directly to the user's request.
- **Goal-driven execution** — define success criteria, loop until verified.

**Spanish-language is a product requirement, not a translation.** Tool docstrings and error messages should use the actual Spanglish CAD vocabulary Mexican designers use (`ensamble`, `croquis`, `redondeo`, `vaciado`, `chaflán`, etc.). Plane-name args take both English and Spanish UI names — preserve this dual-input pattern when adding new tools.

**Customer geometry must never enter the repo.** Synthetic fixtures only.

---

## Reference documents

| File | Purpose |
|---|---|
| [`CLAUDE.md`](CLAUDE.md) | Operating rules for any AI-coding session in this repo. |
| [`docs/AUTOMATION_LANE.md`](docs/AUTOMATION_LANE.md) | Product direction — batch/automation lane scope (proposal). |
| [`PART_DESIGN.md`](PART_DESIGN.md) | Prompt-engineering guide for part-design tasks (substrate). |
| [`ASSEMBLY_DESIGN.md`](ASSEMBLY_DESIGN.md) | Prompt-engineering guide for assembly tasks. |
| [`FIELD_NOTES.md`](FIELD_NOTES.md) | Compact operating cheat-sheet — environment gotchas, save discipline. |
| [`docs/TOOLS.md`](docs/TOOLS.md) | Per-tool reference — args, returns, gotchas, examples. |
| [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) | Customer deployment guide. |

---

## Trademarks & disclaimer

SOLIDWORKS is a registered trademark of Dassault Systèmes. This project is an
independent, third-party integration and is **not affiliated with, sponsored by, or
endorsed by Dassault Systèmes**. SOLIDWORKS is proprietary software and is **not
included with or redistributed by this project** — a separate, licensed SOLIDWORKS
installation is required for live operation. No SOLIDWORKS interop assemblies or
other proprietary binaries are distributed in this repository; contributors reference
them from their local SOLIDWORKS install (see [`addin/README.md`](addin/README.md)).

Other product names and trademarks are the property of their respective owners and
are used for identification only.

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE). Bundled third-party
components (React, ReactDOM, Babel — MIT; the vendored fonts — SIL OFL 1.1) retain
their own licenses — see [`NOTICE`](NOTICE).
