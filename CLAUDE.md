# Repository guidance

Operating rules for automated contributors and maintainers working in this repository.

## Project scope

`MCP_CAD` exposes a constrained MCP interface for controlled SOLIDWORKS automation. The core server is client- and model-provider agnostic.

## Safety constraints

1. **Design files remain local.** Do not upload or commit `.sldprt`, `.sldasm`, `.slddrw`, STEP files, captures derived from private designs, or other user geometry.
2. **Use the constrained tool surface.** Automation must call predefined, deterministic operations rather than arbitrary SOLIDWORKS API methods.
3. **Require explicit approval for model changes.** Do not mutate geometry without the user's approval.
4. **Protect credentials.** Keep API keys in user-controlled configuration; never log, transmit, or commit them.
5. **Do not collect design telemetry.** Avoid analytics containing model contents, file names, geometry patterns, or derived design data.

The hooks in `.claude/settings.json` and `scripts/hooks/` provide additional checks, but they are not a security boundary.

## Architecture

- `src/mcp_cad/server.py` defines FastMCP tools and binds them to the module-level client.
- `src/mcp_cad/solidworks.py` defines the `SolidWorksClient` Protocol, the in-memory mock, and the Windows pywin32 COM implementation.
- `MCP_CAD_USE_MOCK=1` selects the mock for development on systems without SOLIDWORKS.

New geometry behavior should be added end to end: Protocol, mock implementation, COM implementation, then MCP tool. Keep pywin32-specific code out of `server.py`. Advisory and composite operations may live only in `server.py` when they do not require a new Protocol method.

The live tool catalog and tool docstrings are authoritative. Tool descriptions consume MCP context on every `tools/list`, so keep them concise and keep orchestration guidance in repository documentation.

## Build discipline

- Prefer the currently open document. Read its state first, and create a new document only when requested or necessary.
- Use millimeters and degrees above the COM boundary. Convert millimeters to meters only inside `WinComSolidWorksClient`.
- SOLIDWORKS COM mutation is serial. Never run geometry-mutating calls concurrently.
- Issue one mutator at a time unless using an explicit batch or plan runner.
- Treat each mutation as at most once. After a lost or ambiguous response, inspect live state before deciding whether anything should be retried.
- Use `receipt.feature_count` as the normal post-mutation signal. Perform separate reads when receipts are missing or unexpected.
- Save early and again after verification.
- Prefer reversible suppression or modification over deletion. Do not add destructive behavior casually.
- Reuse an indexed part or edit a driving dimension when either is appropriate; do not rebuild existing geometry unnecessarily.
- Never invent missing dimensions, tolerance classes, materials, or standards. Ask a focused question or report the unresolved requirement.

## Verification

- Check inexpensive live receipts between features. Render at meaningful checkpoints and at the end, rather than after every operation.
- Finish geometry work with `verify_build_report`, optionally including final capture views.
- Inventory multi-feature parts before and after an edit; unchanged sibling features are part of the contract.
- Verify occluded cuts with section views and/or face geometry. An isometric render cannot prove hidden geometry.
- Assembly work follows the mate-or-incomplete invariant: every component after the fixed component must be mated before completion is claimed.

## Locale compatibility

SOLIDWORKS feature and entity names vary with UI language and modeling history. Fetch names from the live document and pass them back verbatim; never hard-code examples such as `Face<3>` or their localized equivalents. Plane arguments may accept canonical English aliases and localized names for compatibility, but documentation and user-facing guidance should use neutral English unless explaining locale behavior.

## Agent and tool guidance

Repository agent definitions live under `.claude/agents/`, `.claude/skills/`, and `.codex/agents/`. Agent names and runtime model selection are environment concerns, not product claims.

When delegating a build, provide parsed dimensions and an explicit ordered plan as text. Use one executor for all geometry mutations. Read-only investigation and verification may run separately when they do not contend for the SOLIDWORKS session.

Hard rules for automated contributors:

- Do NOT remove code based only on static references. Check dynamic imports, reflection, MCP registration, COM registration, SOLIDWORKS callbacks, configuration, installers, tests, and string-based protocol dispatch first.
- Do NOT make destructive, breaking, publishing, registry, or Git-history changes without explicit approval.
- Do NOT claim SOLIDWORKS integration was tested unless it was actually run with SOLIDWORKS.

## Documentation discipline

Keep public documentation general, technical, and verifiable. Exclude unpublished organizational or market context and part-specific anecdotes. Examples should illustrate transferable behavior rather than encode a single design.

## Reference documents

| File | Use |
|---|---|
| `PART_DESIGN.md` | Part creation, modification, and verification workflow |
| `ASSEMBLY_DESIGN.md` | Assembly planning, mating, and verification workflow |
| `FIELD_NOTES.md` | Concise SOLIDWORKS execution hazards |
| `docs/TOOLS.md` | Tool arguments and failure modes; consult the relevant section as needed |

## Implementation notes

- pywin32 late binding has marshalling gaps. Some methods require DISPIDs and `_oleobj_.InvokeTypes`; follow existing patterns in `solidworks.py`.
- Entity order, face centroids, and names may change after rebuilds. Re-query immediately before dependent operations.
- User geometry must not enter fixtures or the repository. Build synthetic test fixtures from scratch.
- Report partial outcomes honestly. Never convert an unsupported request into a different design without approval.
