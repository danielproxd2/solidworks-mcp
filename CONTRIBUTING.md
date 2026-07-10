# Contributing to MCP_CAD

Thanks for your interest. This is an early-stage, pre-product project; opening an
issue to discuss a change before a large PR is appreciated.

> **Note on scope.** SolidWorks is proprietary and is not included with this
> project. Much of the codebase can only be exercised end-to-end on Windows with a
> licensed SolidWorks install, but the entire Python test suite runs without it
> against an in-memory mock — see below.

## Repository components

Treat these as separate but connected components:

| Component | Path | Language | Runs without SolidWorks? |
|---|---|---|---|
| MCP tool server | `src/mcp_cad/` | Python ≥ 3.10 | Yes (mock backend) |
| Copilot runtime + Axon frontend | `src/mcp_cad_copilot/` | Python + vendored JS/JSX | Yes |
| In-process SolidWorks add-in | `addin/` | C# / .NET Framework 4.8 | No (needs Windows + SolidWorks) |
| Packaging (Windows exe) | `packaging/` | PyInstaller | Windows only |

## Development setup

```bash
git clone <your-fork-url>
cd MCP_CAD-internal
uv sync --extra dev --extra copilot   # dev = pytest; copilot = FastAPI/anthropic/pywebview
```

Develop against the mock on any OS:

```bash
MCP_CAD_USE_MOCK=1 uv run mcp_cad
```

Copy `.env.example` to `.env` for local configuration. `pywin32` (the live COM
backend) installs only on Windows via the `platform_system=='Windows'` marker.

## Running tests

```bash
MCP_CAD_USE_MOCK=1 uv run pytest -q          # full unit suite (no SolidWorks)
uv run python tools/eval_scorecard.py         # deterministic eval scorecard
```

The suite runs on macOS/Linux/Windows. A small number of `pywin32`-dependent tests
skip automatically on non-Windows hosts. `validation/` and `tools/addin_*` scripts
require a live SolidWorks install and are **not** collected by pytest.

**Do not claim SolidWorks integration is tested unless you actually ran it against a
compatible SolidWorks install.** The mock proves protocol/logic, not live COM behavior.

## Adding a new MCP tool (the pipeline)

Per `CLAUDE.md`:

1. Add the method to the `SolidWorksClient` Protocol in `solidworks.py`.
2. Implement it on `MockSolidWorksClient` (deterministic fake).
3. Implement it on `WinComSolidWorksClient` — verify COM constants against the
   swconst typelib; some methods need DISPID + `_oleobj_.InvokeTypes`.
4. Expose it as `@mcp.tool()` in `server.py`. The catalog regenerates automatically.

For the C# add-in, mirror the op name in `addin/Operations/SolidWorksOps.cs`'s
dispatch **and** its advertised `Implemented` capabilities list, and add a matching
adapter in `src/mcp_cad/addin_client.py`.

## Conventions

- **Spanish is a product requirement**, not a translation. Tool docstrings and error
  messages use the Spanglish CAD vocabulary; plane-name args accept both English and
  Spanish UI names. Preserve this.
- **Surgical changes.** Every changed line should trace to the stated goal. Prefer the
  minimum change that solves the problem.
- **No customer geometry in the repo.** Use synthetic fixtures only. `.sldprt` /
  `.sldasm` / `.slddrw` / `.STEP` are gitignored.
- **Don't commit proprietary SolidWorks binaries** (interop DLLs, etc.). Reference
  them from the local install per `addin/README.md`.
- Keep tool names, descriptions, and the pipe/MCP protocol stable — document any
  compatibility impact.

## Pull requests

- Keep PRs focused and reviewable.
- Include what changed, why, and how you validated it (commands + results).
- Ensure `uv run pytest -q` passes.

By contributing, you agree your contributions are licensed under the same license as
this project.
