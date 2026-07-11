# Deployment guide

This guide covers installation and operation of the core MCP_CAD stdio server. It also explains the optional in-process add-in and bundled desktop copilot.

> [!IMPORTANT]
> SOLIDWORKS is proprietary software and is not distributed with MCP_CAD. Live operation requires a licensed local installation. MCP_CAD is an independent project and is not affiliated with, endorsed by, or sponsored by Dassault Systèmes or SOLIDWORKS.

## Choose a backend

MCP_CAD selects one backend when the server process starts:

| Backend | Environment | Use case |
|---|---|---|
| pywin32 COM | Default | Live operation on the Windows workstation running SOLIDWORKS. |
| Mock | `MCP_CAD_USE_MOCK=1` | Development and tests without SOLIDWORKS. State is in memory and no CAD document is changed. |
| C# add-in | `MCP_CAD_USE_ADDIN=1` | Opt-in local named-pipe bridge to an add-in loaded inside SOLIDWORKS. Unported methods fall back to pywin32 COM. |

Do not set both backend variables. The mock takes precedence in the current startup logic, which can hide an intended add-in configuration.

## Prerequisites

Core server:

- Python 3.10 or newer.
- [`uv`](https://docs.astral.sh/uv/).
- A local MCP client that supports stdio servers.
- For live use: Windows, a licensed SOLIDWORKS installation, and permission to run local Python processes.

The repository does not claim compatibility with a particular SOLIDWORKS release. The live backend depends on the COM API exposed by the installed release. Verify the operations you need on a non-production document.

Optional components:

- The C# add-in requires the .NET SDK to build, .NET Framework 4.8 at runtime, and access to the SOLIDWORKS interop assemblies installed on the workstation.
- The bundled desktop copilot requires the `copilot` dependencies and an Anthropic API key.

## Install the core server

From a terminal:

```bash
git clone <repository-url> MCP_CAD
cd MCP_CAD
uv sync --extra dev
```

`uv sync` creates a project environment and installs the package entry points. The `dev` extra adds pytest; omit `--extra dev` on a runtime-only installation.

## Configure an MCP client

The core server is MCP-client and model-provider agnostic. Configure the client to start this command in the repository directory:

```text
uv run mcp_cad
```

A common JSON representation is:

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

Consult the MCP client's documentation for its configuration file location and supported `cwd` or environment syntax. If the client cannot set a working directory, use absolute paths or a small launcher script.

No model-provider API key is required by the core MCP server. Configure any provider credential in the MCP client according to that provider's security guidance.

### Mock configuration

Add `MCP_CAD_USE_MOCK=1` to the MCP server process environment using the syntax supported by the client. From PowerShell, a direct smoke run is:

```powershell
$env:MCP_CAD_USE_MOCK = "1"
uv run mcp_cad
```

The server communicates over standard input/output, so it waits silently when no MCP client sends a request.

### Default live COM configuration

1. Remove `MCP_CAD_USE_MOCK` and `MCP_CAD_USE_ADDIN` from the server environment.
2. Start SOLIDWORKS.
3. Open a part or assembly.
4. Restart the MCP client so it starts a new server process.

The Windows-only `pywin32` dependency is installed automatically by the platform marker in `pyproject.toml`.

### Optional add-in configuration

Build and register the add-in as described in [../addin/README.md](../addin/README.md), then set:

```powershell
$env:MCP_CAD_USE_ADDIN = "1"
uv run mcp_cad
```

The add-in is additive: implemented operations use the local named pipe, while remaining operations fall back to the out-of-process COM backend.

## Verify the installation

After the MCP client discovers the server, invoke these tools through the client:

- `list_capabilities` confirms that the tool catalog loaded.
- `verify_setup` reports the Python process, selected backend, SOLIDWORKS connection, and active document.

An active-document warning is non-blocking when no document is open. A failed SOLIDWORKS connection is expected in live mode if SOLIDWORKS is closed or inaccessible.

For the add-in bridge, with SOLIDWORKS open and the add-in enabled, also run:

```powershell
uv run python tools\addin_ping.py
```

## Optional bundled copilot

The bundled copilot is separate from the provider-agnostic MCP server. It uses the Anthropic SDK and needs an Anthropic API key.

Install and start it from source:

```powershell
uv sync --extra copilot --extra dev
$env:ANTHROPIC_API_KEY = "<your-key>"
uv run mcp_cad_copilot
```

Never commit, print, or paste the key into issue reports. Confirm configuration by starting the application and checking its own missing-key error, not by displaying the secret. See [../packaging/README.md](../packaging/README.md) to build a distributable Windows application.

## Configuration reference

Core backend variables:

| Variable | Effect |
|---|---|
| `MCP_CAD_USE_MOCK=1` | Select the in-memory mock backend. |
| `MCP_CAD_USE_ADDIN=1` | Select the add-in bridge with COM fallback. |
| `MCP_CAD_RECEIPT=0` | Disable the default mutation receipt added by the server. |
| `MCP_CAD_VERBOSE_METRICS=1` | Include the complete add-in per-tool metrics table in setup diagnostics. |
| `MCP_CAD_VIEW_MAX_PX` | Override the maximum captured-view dimension. |
| `MCP_CAD_VIEW_SETTLE_SEC` | Override the delay before a view capture. |
| `MCP_CAD_MACRO_AUDIT_LOG` | Set the path for best-effort macro audit records. |
| `MCP_CAD_ENABLE_UNSAFE_MACROS=1` | Explicitly enable arbitrary VBA execution. Disabled by default. |

The optional copilot supports additional `MCP_CAD_COPILOT_*` variables in `src/mcp_cad_copilot/config.py`, including model, effort, host, port, token limit, approval timeout, and session lifetime. Keep the default host (`127.0.0.1`) unless you have assessed the network exposure and added appropriate access controls.

## Operational notes

- Save or back up important CAD documents before running mutating operations.
- Review requested tool calls and their arguments in the MCP client.
- Leave `MCP_CAD_ENABLE_UNSAFE_MACROS` unset unless arbitrary VBA execution is
  intentionally required and the source has been independently reviewed. The
  macro scanner and approval gates are not a sandbox.
- Localized default plane names are accepted for compatibility with different SOLIDWORKS UI languages.
- MCP_CAD runs locally, but the MCP client may send prompts, tool results, images, filenames, or metadata to its configured model provider. Apply the provider and client policies appropriate to your data.
- Close modal SOLIDWORKS dialogs before diagnosing COM failures.

## Troubleshooting

### The MCP client does not show MCP_CAD tools

- Run `uv run mcp_cad` from the repository to catch import or environment errors.
- Confirm the client's command, arguments, and working directory.
- Fully restart the MCP client after configuration changes.
- Confirm that the client supports local stdio MCP servers.

### `verify_setup` reports a live COM error

- Confirm the server is running on Windows.
- Start SOLIDWORKS and wait until its UI is responsive.
- Open a part or assembly.
- Close file, save, warning, and property dialogs that may block automation.
- Remove `MCP_CAD_USE_MOCK` if live operation was intended.
- Restart the MCP client after changing environment variables.

### `verify_setup` reports mock mode unexpectedly

`MCP_CAD_USE_MOCK=1` is still present in the inherited environment or MCP client configuration. Remove it and restart the client.

### The add-in does not appear or the bridge does not respond

- Build and register it from an elevated PowerShell as documented in [../addin/README.md](../addin/README.md).
- In SOLIDWORKS, check **Tools > Add-Ins** for **MCP CAD Bridge**.
- Inspect `%LOCALAPPDATA%\MCP_CAD\addin.log`.
- Run `uv run python tools\addin_ping.py`.
- Confirm that the MCP process has `MCP_CAD_USE_ADDIN=1`.

### The optional copilot reports a missing API key

Set `ANTHROPIC_API_KEY` in the environment that launches the copilot, then start a new process. Do not display the value while troubleshooting.

## Update

Review upstream changes before updating a workstation used for production CAD work:

```bash
git pull --ff-only
uv sync --extra dev
uv run pytest
```

Restart the MCP client and invoke `verify_setup` after the update. Rebuild the C# add-in or packaged copilot when their source or dependencies change.

## Uninstall

1. Remove the MCP server entry from the MCP client configuration.
2. If installed, close SOLIDWORKS and unregister the add-in from an elevated PowerShell:

   ```powershell
   powershell -ExecutionPolicy Bypass -File addin\unregister.ps1
   ```

3. Delete the cloned repository when no local work needs to be retained.
4. Remove any environment variables or secrets configured specifically for the optional copilot.

The project environment is stored under `.venv` in the repository, so removing the clone removes the Python environment created by `uv sync`.
