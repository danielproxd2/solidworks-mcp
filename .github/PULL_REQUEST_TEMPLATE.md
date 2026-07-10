<!-- Keep PRs focused and reviewable. -->

## What changed

<!-- A concise description of the change. -->

## Why

<!-- Link an issue if one exists. What problem does this solve? -->

## Component(s) touched

- [ ] Python MCP server (`src/mcp_cad/`)
- [ ] Copilot runtime / Axon frontend (`src/mcp_cad_copilot/`)
- [ ] C# SolidWorks add-in (`addin/`)
- [ ] Packaging (`packaging/`)
- [ ] Docs / tooling

## Validation

<!-- Exact commands and results. Do NOT claim SolidWorks integration was tested
     unless you ran it against a real SolidWorks install. -->

- [ ] `MCP_CAD_USE_MOCK=1 uv run pytest -q` passes
- [ ] Change is surgical (every changed line traces to the stated goal)
- [ ] No customer geometry or proprietary binaries added
- [ ] MCP/pipe protocol and public tool names unchanged (or compatibility impact documented)

## Notes / risks

<!-- Anything a reviewer should watch for. Behavior changes? Live-SolidWorks follow-up needed? -->
