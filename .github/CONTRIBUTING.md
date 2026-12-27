# Contributing to solidworks-harness

Thanks for your interest. This is an early-stage, pre-product project; opening an
issue to discuss a change before a large PR is appreciated.

> **Note on scope.** SolidWorks is proprietary and is not included with this
> project. Much of the codebase can only be exercised end-to-end on Windows with a
> licensed SolidWorks install, but the server also runs without it against an
> in-memory mock — see below.

## Repository components

Treat these as separate but connected components:

| Component | Path | Language | Runs without SolidWorks? |
|---|---|---|---|
| MCP tool server | `src/solidworks_harness/` | Python ≥ 3.10 | Yes (mock backend) |
| In-process SolidWorks add-in | `addin/` | C# / .NET Framework 4.8 | No (needs Windows + SolidWorks) |

## Development setup

```bash
git clone <your-fork-url> solidworks-harness
cd solidworks-harness
uv sync
```

Develop against the mock on any OS:

```bash
SOLIDWORKS_HARNESS_USE_MOCK=1 uv run solidworks-harness
```

Copy `.env.example` to `.env` for local configuration. `pywin32` (the live COM
backend) installs only on Windows via the `platform_system=='Windows'` marker.

## Validating changes

```bash
uvx ruff@0.12.0 check src tools tests          # lint
uv run python -m compileall -q src tools       # compile check
uv run pytest                                  # tests, against the mock
SOLIDWORKS_HARNESS_USE_MOCK=1 uv run solidworks-harness   # server loads against the mock
```

`tools/addin_ping.py` requires a live SolidWorks install with the add-in enabled
and must be run explicitly.

**Do not claim SolidWorks integration is tested unless you actually ran it against a
compatible SolidWorks install.** The mock proves protocol/logic, not live COM behavior.

## Adding a new MCP tool (the pipeline)

Per `CLAUDE.md`:

1. Add the method to the `SolidWorksClient` Protocol in `solidworks.py`.
2. Implement it on `MockSolidWorksClient` (deterministic fake).
3. Implement it on `WinComSolidWorksClient` — verify COM constants against the
   swconst typelib; some methods need DISPID + `_oleobj_.InvokeTypes`.
4. Expose it as `@mcp.tool()` in `server.py`. The catalog regenerates automatically.
5. Add its name to one group in `tool_policy.py` (and to `DESTRUCTIVE` if it can lose
   work). The server does not start with an unclassified tool.
6. Add a test in `tests/`.

For the C# add-in, mirror the op name in `addin/Operations/SolidWorksOps.cs`'s
dispatch **and** its advertised `Implemented` capabilities list, and add a matching
adapter in `src/solidworks_harness/addin_client.py`.

## Conventions

- **English only, any UI language.** Docstrings, messages, documentation and names in
  the code are in English. SOLIDWORKS translates plane, material and entity names, so
  never match on a translated name: find default planes by their place in the feature
  tree, features by type, and pass the document's own names through.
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
- Ensure `uvx ruff@0.12.0 check src tools tests` and `uv run pytest` pass.

By contributing, you agree your contributions are licensed under the same license as
this project.
