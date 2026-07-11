# MCP_CAD

MCP_CAD is a local [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for controlled SOLIDWORKS automation. It exposes typed operations for parts, assemblies, configurations, drawings, inspection, verification, and reusable automation plans.

The core server communicates over standard input/output and can be used by any MCP client that supports local stdio servers. It does not require a particular model provider. An optional bundled desktop copilot is also included; that component uses the Anthropic API and is documented separately below.

> [!IMPORTANT]
> SOLIDWORKS is proprietary software and is not included with MCP_CAD. A licensed local installation is required for live CAD operation. This project is independent and is not affiliated with, endorsed by, or sponsored by Dassault Systèmes or SOLIDWORKS.

## What is included

- A Python MCP server built with FastMCP.
- A constrained `SolidWorksClient` protocol with three execution backends.
- Part, assembly, configuration, drawing, inspection, and verification tools.
- Record-review-run plans for repeatable assembly, batch, and macro workflows.
- A local part index for reuse-oriented searches.
- A deterministic in-memory mock for development without SOLIDWORKS.
- An optional C# in-process add-in backend.
- An optional Anthropic-powered desktop copilot and Windows packaging workflow.

Call the MCP tool `list_capabilities` for the authoritative runtime tool inventory. See [docs/TOOLS.md](docs/TOOLS.md) for detailed tool documentation.

## Execution backends

| Backend | Selection | Platform and purpose |
|---|---|---|
| Mock | `MCP_CAD_USE_MOCK=1` | In-memory development and automated tests. Does not open or modify SOLIDWORKS files. |
| pywin32 COM | Default | Live Windows backend. Drives a running local SOLIDWORKS process out of process through COM. |
| C# add-in | `MCP_CAD_USE_ADDIN=1` | Opt-in Windows backend. Routes implemented operations to the in-process add-in through a local named pipe and falls back to pywin32 COM for operations not yet ported. |

The public tool surface uses millimetres for lengths and degrees for angles. Conversion to SOLIDWORKS-native units occurs at the backend boundary.

Some inputs accept localized SOLIDWORKS entity names, including English and Spanish default plane names. This is a compatibility feature for installations using different UI languages; the project documentation and API guidance use neutral English.

## Requirements

For the core MCP server:

- Python 3.10 or newer.
- [`uv`](https://docs.astral.sh/uv/) for the documented environment and run commands.
- An MCP client that can start a local stdio server.
- Windows, a licensed local SOLIDWORKS installation, and `pywin32` for live operation.

macOS and Linux can run the mock backend for development, but cannot use the live COM backends.

## Install

Clone the repository, then install the core server and development dependencies:

```bash
git clone <repository-url> MCP_CAD
cd MCP_CAD
uv sync --extra dev
```

Start the server directly in mock mode to confirm that the Python entry point loads:

```bash
MCP_CAD_USE_MOCK=1 uv run mcp_cad
```

PowerShell equivalent:

```powershell
$env:MCP_CAD_USE_MOCK = "1"
uv run mcp_cad
```

The process waits for MCP messages on standard input. It is normal for it to appear idle when launched without an MCP client.

## Configure an MCP client

Configure your client to run `uv run mcp_cad` with this repository as its working directory. The exact configuration location and property names depend on the client. A common stdio-server shape is:

```json
{
  "mcpServers": {
    "mcp_cad": {
      "command": "uv",
      "args": ["run", "mcp_cad"],
      "cwd": "C:\\path\\to\\MCP_CAD"
    }
  }
}
```

For a development session without SOLIDWORKS, add `MCP_CAD_USE_MOCK=1` using the environment-variable syntax supported by your MCP client. Do not put model-provider API keys in the MCP_CAD server configuration; the core server does not need one.

Restart the MCP client after changing its server configuration. Then invoke:

1. `list_capabilities` to confirm tool discovery.
2. `verify_setup` to identify the active backend and check the SOLIDWORKS connection.

An inactive-document warning from `verify_setup` is expected when no part or assembly is open.

## Live SOLIDWORKS setup

1. Install the project on the Windows workstation that runs SOLIDWORKS.
2. Make sure `MCP_CAD_USE_MOCK` is not set.
3. Start SOLIDWORKS and open a part or assembly.
4. Start or restart the MCP client.
5. Invoke `verify_setup`.

The default live path is the out-of-process pywin32 COM backend. The C# add-in is optional; see [addin/README.md](addin/README.md) for build, registration, verification, and removal instructions.

## Optional bundled copilot

The `mcp_cad_copilot` package supplies a local desktop chat interface and an agent loop that starts the MCP server as a subprocess. Unlike the core MCP server, this optional component uses the Anthropic API.

Install and run it from source:

```powershell
uv sync --extra copilot --extra dev
$env:ANTHROPIC_API_KEY = "<your-key>"
uv run mcp_cad_copilot
```

Set the key only in a user-controlled secret store or environment. Do not commit it, include it in screenshots or logs, or print it for verification. Packaging instructions for a Windows executable are in [packaging/README.md](packaging/README.md).

## Privacy and safety boundary

MCP_CAD runs locally and exposes a bounded set of CAD operations; it does not itself provide a hosted model service. However, an MCP client or model provider may receive prompts, tool arguments, tool results, captured images, filenames, metadata, or other context that the client chooses to send. Review the client and provider configuration before using confidential designs.

The server does not make every operation read-only. Use source control or normal CAD backups, review tool calls, and test unfamiliar workflows on copies. Approval behavior is controlled by the MCP client or agent loop; do not assume every third-party MCP client will request confirmation before a mutating call.

Arbitrary VBA execution is disabled by default. Enabling it with
`MCP_CAD_ENABLE_UNSAFE_MACROS=1` accepts code-execution risk; source review and
token scanning are not a sandbox.

## Development

Run the SOLIDWORKS-free test suite (the copilot extra is required because the
suite collects the copilot FastAPI tests):

```bash
uv sync --extra dev --extra copilot
uv run pytest
```

The default pytest configuration collects `tests/`. Scripts under `validation/` and several tools under `tools/` require a live SOLIDWORKS session and must be run explicitly.

When adding a CAD operation, keep the protocol seam aligned:

1. Add the method to `SolidWorksClient`.
2. Implement deterministic mock behavior.
3. Implement the pywin32 COM behavior.
4. If appropriate, add or port the operation in the C# add-in.
5. Expose the operation as an MCP tool and add tests.

Useful references:

- [docs/TOOLS.md](docs/TOOLS.md) — tool arguments, results, and workflows.
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — installation, configuration, troubleshooting, updates, and removal.
- [addin/README.md](addin/README.md) — optional in-process backend.
- [packaging/README.md](packaging/README.md) — optional desktop copilot packaging.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — component boundaries and runtime flow.
- [docs/PUBLIC_RELEASE_CHECKLIST.md](docs/PUBLIC_RELEASE_CHECKLIST.md) — pre-publication release gates.
- [CONTRIBUTING.md](CONTRIBUTING.md) — development and pull-request guidance.
- [SECURITY.md](SECURITY.md) — private reporting and security boundaries.
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) — vendored assets and dependency notices.

## License

Licensed under the [Apache License, Version 2.0](LICENSE). Bundled third-party
components retain their own licenses — see [`NOTICE`](NOTICE) and
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
