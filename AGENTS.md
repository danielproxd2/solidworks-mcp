# Repository guidance

Operating rules for automated contributors and maintainers working in this repository.

## Project scope

`solidworks-harness` is a local MCP server that lets AI agents build, edit and check SOLIDWORKS parts and assemblies. It works with any MCP client and any model.

## Safety constraints

1. **Design files remain local.** Do not upload or commit `.sldprt`, `.sldasm`, `.slddrw`, STEP files, captures derived from private designs, or other user geometry.
2. **Use the constrained tool surface.** Automation must call predefined, deterministic operations rather than arbitrary SOLIDWORKS API methods.
3. **Require explicit approval for model changes.** Do not mutate geometry without the user's approval.
4. **Protect credentials.** Keep API keys in user-controlled configuration; never log, transmit, or commit them.
5. **Do not collect design telemetry.** Avoid analytics containing model contents, file names, geometry patterns, or derived design data.

## Architecture

- `src/solidworks_harness/server.py` defines FastMCP tools and binds them to the module-level client.
- `src/solidworks_harness/solidworks.py` defines the `SolidWorksClient` Protocol, the Windows pywin32 COM implementation, and the in-memory client the tests run on.

New geometry behavior should be added end to end: Protocol, COM implementation, test client, then MCP tool, classified in `tool_policy.py` and covered by a test. Keep pywin32-specific code out of `server.py`. Advisory and composite operations may live only in `server.py` when they do not require a new Protocol method.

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

SOLIDWORKS feature and entity names vary with UI language and modeling history. Fetch names from the live document and pass them back verbatim; never hard-code them. Plane arguments may accept canonical English aliases and localized names for compatibility, but documentation and user-facing guidance should use neutral English unless explaining locale behavior.

## Agent and tool guidance

When delegating a build, provide parsed dimensions and an explicit ordered plan as text. Use one executor for all geometry mutations. Read-only investigation and verification may run separately when they do not contend for the SOLIDWORKS session.

Hard rules for automated contributors:

- Do NOT remove code based only on static references. Check dynamic imports, reflection, MCP registration, COM registration, SOLIDWORKS callbacks, configuration, installers, tests, and string-based protocol dispatch first.
- Do NOT make destructive, breaking, publishing, registry, or Git-history changes without explicit approval.
- Do NOT claim SOLIDWORKS integration was tested unless it was actually run with SOLIDWORKS.

## Documentation discipline

Keep public documentation general, technical, and verifiable. State the rule, not the part it came from. Do not add worked examples, sample dimensions, or part-specific anecdotes to the guides or the tool reference.

The only worked examples are the two in `README.md`: the CADGenBench part and the Boeing 747-400. Exclude unpublished organizational or market context.

## Reference documents

| File | Use |
|---|---|
| `docs/DESIGN_GUIDE.md` | Part and assembly creation, mating, verification workflow, and execution hazards |
| `docs/TOOLS.md` | Tool arguments and failure modes; consult the relevant section as needed |
| `docs/MACRO_GUIDE.md` | Rules for writing and checking a macro |

## Implementation notes

- pywin32 late binding has marshalling gaps. Some methods require DISPIDs and `_oleobj_.InvokeTypes`; follow existing patterns in `solidworks.py`.
- Entity order, face centroids, and names may change after rebuilds. Re-query immediately before dependent operations.
- User geometry must not enter fixtures or the repository. Build synthetic test fixtures from scratch.
- Report partial outcomes honestly. Never convert an unsupported request into a different design without approval.
