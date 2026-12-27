# solidworks-harness

solidworks-harness is a local agent harness for SOLIDWORKS. It gives an AI agent typed CAD tools and holds it to a process: plans are recorded and reviewed before they run, failed batches roll back, long or failing runs stop until the model is checked, and results are verified against the live model.

Agents connect over the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/). The harness does not include an agent or a model: you bring those.

> [!NOTE]
> This project was called MCP_CAD (`solidworks-mcp`). Existing setups keep working for now; see [Upgrading from MCP_CAD](docs/DEPLOYMENT.md#upgrading-from-mcp_cad).

The core server communicates over standard input/output and can be used by any MCP client that supports local stdio servers. It does not require a particular model provider.

> [!IMPORTANT]
> SOLIDWORKS is proprietary software and is not included with solidworks-harness. A licensed local installation is required for live CAD operation. This project is independent and is not affiliated with, endorsed by, or sponsored by Dassault Systèmes or SOLIDWORKS.

## What is included

- A Python MCP server built with FastMCP.
- A constrained `SolidWorksClient` protocol with three execution backends.
- Part, assembly, configuration, drawing, inspection, and verification tools.
- Direct editing of faces and bodies, lofts, splines, sheet metal, and STEP import.
- Run limits, rejected unknown arguments, and read-only or destructive marks on every tool.
- Record-review-run plans for repeatable assembly, batch, and macro workflows.
- A local part index for reuse-oriented searches.
- A deterministic in-memory mock for development without SOLIDWORKS.
- An optional C# in-process add-in backend.

Call the MCP tool `list_capabilities` for the authoritative runtime tool inventory. See [docs/TOOLS.md](docs/TOOLS.md) for detailed tool documentation.

## Measured performance

Total time and model cost to model one practice part from its 2D drawing with an AI agent:

| | July 2026 version | Current version |
|---|---|---|
| Total time | 42.2 min | **12.7 min** |
| Model cost | $3.97 | **$2.42** |

This is one part, built once with each version, using Claude Opus 5.6 and SOLIDWORKS 2026 in a Windows virtual machine. Results depend on the part and the model. See [CHANGELOG.md](CHANGELOG.md) for the details and limits of the test.

The current version building that part, captured in SOLIDWORKS from the files saved during the run (reference planes hidden):

| | | |
|:---:|:---:|:---:|
| <img src="docs/images/build-1-body.png" width="270" alt="Curved U-shaped body with two rounded arms"><br>1. Body and arm profile | <img src="docs/images/build-2-groove.png" width="270" alt="Body with a groove along the inside wall"><br>2. Inside groove | <img src="docs/images/build-3-edges.png" width="270" alt="Body with rounded edges"><br>3. Main edge fillets |
| <img src="docs/images/build-4-rings.png" width="270" alt="Raised round rings on both arms"><br>4. Rings on both arms | <img src="docs/images/build-5-bores.png" width="270" alt="Arms bored through and a slot-shaped pocket in the back wall"><br>5. Bores and pocket | <img src="docs/images/build-6-holes.png" width="270" alt="Finished part with drilled holes"><br>6. Holes and chamfers: finished |

The part comes from the [CADGenBench](https://huggingface.co/datasets/HuggingAI4Engineering/cadgenbench-data) dataset, licensed under [ODC-BY 1.0](https://opendatacommons.org/licenses/by/1-0/), with CAD geometry sourced from Mecado.

## Execution backends

| Backend | Selection | Platform and purpose |
|---|---|---|
| Mock | `SOLIDWORKS_HARNESS_USE_MOCK=1` | In-memory development and automated tests. Does not open or modify SOLIDWORKS files. |
| pywin32 COM | Default | Live Windows backend. Drives a running local SOLIDWORKS process out of process through COM. |
| C# add-in | `SOLIDWORKS_HARNESS_USE_ADDIN=1` | Opt-in Windows backend. Routes implemented operations to the in-process add-in through a local named pipe and falls back to pywin32 COM for operations not yet ported. |

The public tool surface uses millimetres for lengths and degrees for angles. Conversion to SOLIDWORKS-native units occurs at the backend boundary.

Some inputs accept localized SOLIDWORKS entity names, such as the default planes. This is a compatibility feature for installations using different UI languages; the project documentation and API guidance use neutral English.

## Requirements

For the core MCP server:

- Python 3.10 or newer.
- [`uv`](https://docs.astral.sh/uv/) for the documented environment and run commands.
- An MCP client that can start a local stdio server.
- Windows, a licensed local SOLIDWORKS installation, and `pywin32` for live operation.

macOS and Linux can run the mock backend for development, but cannot use the live COM backends.

## Install

Clone the repository, then install the core server:

```bash
git clone <repository-url> solidworks-harness
cd solidworks-harness
uv sync
```

Start the server directly in mock mode to confirm that the Python entry point loads:

```bash
SOLIDWORKS_HARNESS_USE_MOCK=1 uv run solidworks-harness
```

PowerShell equivalent:

```powershell
$env:SOLIDWORKS_HARNESS_USE_MOCK = "1"
uv run solidworks-harness
```

The process waits for MCP messages on standard input. It is normal for it to appear idle when launched without an MCP client.

## Configure an MCP client

Configure your client to run `uv run solidworks-harness` with this repository as its working directory. The exact configuration location and property names depend on the client. A common stdio-server shape is:

```json
{
  "mcpServers": {
    "solidworks-harness": {
      "command": "uv",
      "args": ["run", "solidworks-harness"],
      "cwd": "C:\\path\\to\\solidworks-harness"
    }
  }
}
```

For a development session without SOLIDWORKS, add `SOLIDWORKS_HARNESS_USE_MOCK=1` using the environment-variable syntax supported by your MCP client. Do not put model-provider API keys in the solidworks-harness server configuration; the core server does not need one.

Restart the MCP client after changing its server configuration. Then invoke:

1. `list_capabilities` to confirm tool discovery.
2. `verify_setup` to identify the active backend and check the SOLIDWORKS connection.

An inactive-document warning from `verify_setup` is expected when no part or assembly is open.

## Live SOLIDWORKS setup

1. Install the project on the Windows workstation that runs SOLIDWORKS.
2. Make sure `SOLIDWORKS_HARNESS_USE_MOCK` is not set.
3. Start SOLIDWORKS and open a part or assembly.
4. Start or restart the MCP client.
5. Invoke `verify_setup`.

The default live path is the out-of-process pywin32 COM backend. The C# add-in is optional; see [addin/README.md](addin/README.md) for build, registration, verification, and removal instructions.

## Privacy and safety boundary

solidworks-harness runs locally and exposes a bounded set of CAD operations; it does not itself provide a hosted model service. However, an MCP client or model provider may receive prompts, tool arguments, tool results, captured images, filenames, metadata, or other context that the client chooses to send. Review the client and provider configuration before using confidential designs.

The server does not make every operation read-only. Use source control or normal CAD backups, review tool calls, and test unfamiliar workflows on copies. Approval behavior is controlled by the MCP client or agent loop; do not assume every third-party MCP client will request confirmation before a mutating call. The server marks each tool as read-only or destructive so a client can decide.

Arbitrary VBA execution is disabled by default. Enabling it with
`SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1` accepts code-execution risk; source review and
token scanning are not a sandbox.

## Development

Lint, test, and confirm the mock backend loads:

```bash
uv sync
uvx ruff@0.12.0 check .
uv run pytest
SOLIDWORKS_HARNESS_USE_MOCK=1 uv run solidworks-harness
```

`tools/addin_ping.py` requires a live SOLIDWORKS session with the add-in enabled and must be run explicitly.

When adding a CAD operation, keep the protocol seam aligned:

1. Add the method to `SolidWorksClient`.
2. Implement deterministic mock behavior.
3. Implement the pywin32 COM behavior.
4. If appropriate, add or port the operation in the C# add-in.
5. Expose the operation as an MCP tool and classify it in `tool_policy.py`.
6. Add a test.

Useful references:

- [docs/TOOLS.md](docs/TOOLS.md) — tool arguments, results, and workflows.
- [docs/DESIGN_GUIDE.md](docs/DESIGN_GUIDE.md) — part and assembly build/verification workflow.
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — installation, configuration, troubleshooting, updates, and removal.
- [addin/README.md](addin/README.md) — optional in-process backend.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — component boundaries and runtime flow.
- [CHANGELOG.md](CHANGELOG.md) — changes and measured performance.
- [CONTRIBUTING.md](.github/CONTRIBUTING.md) — development and pull-request guidance.
- [SECURITY.md](.github/SECURITY.md) — private reporting and security boundaries.
- [NOTICE](NOTICE) — trademark and third-party dependency notices.

## License

Licensed under the [Apache License, Version 2.0](LICENSE). Third-party
components retain their own licenses — see [`NOTICE`](NOTICE).
