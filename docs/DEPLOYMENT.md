# Deployment guide

This guide covers installation and operation of the core solidworks-harness stdio server. It also explains the optional in-process add-in.

> [!IMPORTANT]
> SOLIDWORKS is proprietary software and is not distributed with solidworks-harness. Live operation requires a licensed local installation. solidworks-harness is an independent project and is not affiliated with, endorsed by, or sponsored by Dassault Systèmes or SOLIDWORKS.

## Choose a backend

solidworks-harness selects one backend when the server process starts:

| Backend | Environment | Use case |
|---|---|---|
| pywin32 COM | Default | Live operation on the Windows workstation running SOLIDWORKS. |
| Mock | `SOLIDWORKS_HARNESS_USE_MOCK=1` | Development and tests without SOLIDWORKS. State is in memory and no CAD document is changed. |
| C# add-in | `SOLIDWORKS_HARNESS_USE_ADDIN=1` | Opt-in local named-pipe bridge to an add-in loaded inside SOLIDWORKS. Unported methods fall back to pywin32 COM. |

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

## Install the core server

From a terminal:

```bash
git clone <repository-url> solidworks-harness
cd solidworks-harness
uv sync
```

`uv sync` creates a project environment and installs the package entry points.

## Configure an MCP client

The core server is MCP-client and model-provider agnostic. Configure the client to start this command in the repository directory:

```text
uv run solidworks-harness
```

A common JSON representation is:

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

Consult the MCP client's documentation for its configuration file location and supported `cwd` or environment syntax. If the client cannot set a working directory, use absolute paths or a small launcher script.

No model-provider API key is required by the core MCP server. Configure any provider credential in the MCP client according to that provider's security guidance.

### Mock configuration

Add `SOLIDWORKS_HARNESS_USE_MOCK=1` to the MCP server process environment using the syntax supported by the client. From PowerShell, a direct smoke run is:

```powershell
$env:SOLIDWORKS_HARNESS_USE_MOCK = "1"
uv run solidworks-harness
```

The server communicates over standard input/output, so it waits silently when no MCP client sends a request.

### Default live COM configuration

1. Remove `SOLIDWORKS_HARNESS_USE_MOCK` and `SOLIDWORKS_HARNESS_USE_ADDIN` from the server environment.
2. Start SOLIDWORKS.
3. Open a part or assembly.
4. Restart the MCP client so it starts a new server process.

The Windows-only `pywin32` dependency is installed automatically by the platform marker in `pyproject.toml`.

### Optional add-in configuration

Build and register the add-in as described in [../addin/README.md](../addin/README.md), then set:

```powershell
$env:SOLIDWORKS_HARNESS_USE_ADDIN = "1"
uv run solidworks-harness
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

## Configuration reference

Core backend variables:

| Variable | Effect |
|---|---|
| `SOLIDWORKS_HARNESS_USE_MOCK=1` | Select the in-memory mock backend. |
| `SOLIDWORKS_HARNESS_USE_ADDIN=1` | Select the add-in bridge with COM fallback. |
| `SOLIDWORKS_HARNESS_RECEIPT=0` | Disable the default mutation receipt added by the server. |
| `SOLIDWORKS_HARNESS_MUTATOR_CAP` | Model changes allowed without a verification (default 120; `0` disables). |
| `SOLIDWORKS_HARNESS_STREAK_MINUTES` | Minutes of model changes allowed without a verification (default 60; `0` disables). |
| `SOLIDWORKS_HARNESS_CONSEC_FAIL_CAP` | Failed model changes in a row before the live model must be read (default 6; `0` disables). |
| `SOLIDWORKS_HARNESS_VERBOSE_METRICS=1` | Include the complete add-in per-tool metrics table in setup diagnostics. |
| `SOLIDWORKS_HARNESS_VIEW_MAX_PX` | Override the maximum captured-view dimension. |
| `SOLIDWORKS_HARNESS_VIEW_SETTLE_SEC` | Override the delay before a view capture. |
| `SOLIDWORKS_HARNESS_MACRO_AUDIT_LOG` | Set the path for best-effort macro audit records. |
| `SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1` | Explicitly enable arbitrary VBA execution. Disabled by default. |

## Upgrading from MCP_CAD

The project was renamed from MCP_CAD to solidworks-harness. The old names below still work, are deprecated, and will be removed in a later release:

| Old | New |
|---|---|
| `uv run mcp_cad` | `uv run solidworks-harness` |
| `MCP_CAD_*` variables | `SOLIDWORKS_HARNESS_*` (the new name wins if both are set) |
| `mcp_cad_index.sqlite` in an indexed folder | `solidworks_harness_index.sqlite` |
| `~/.mcp_cad/macro_audit.log` | `~/.solidworks_harness/macro_audit.log` |
| Add-in pipe `mcp_cad_bridge` | `solidworks_harness_bridge` |

An old index or audit log stays in use where it is; nothing is moved or deleted.

Python code that imports `mcp_cad` must import `solidworks_harness` instead.

Clients build tool permissions from the server's key in their configuration. If you change that key from `mcp_cad` to `solidworks-harness`, grant those permissions again.

An add-in built before the rename keeps working with the new server. To replace it, close SOLIDWORKS, run `addin\unregister.ps1` from an elevated PowerShell while the old DLL is still in `addin\bin`, then build and register as described in [addin/README.md](../addin/README.md). The add-in keeps the same COM GUID.

## Operational notes

- Save or back up important CAD documents before running mutating operations.
- Review requested tool calls and their arguments in the MCP client.
- Leave `SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS` unset unless arbitrary VBA execution is
  intentionally required and the source has been independently reviewed. The
  macro scanner and approval gates are not a sandbox.
- Localized default plane names are accepted for compatibility with different SOLIDWORKS UI languages.
- solidworks-harness runs locally, but the MCP client may send prompts, tool results, images, filenames, or metadata to its configured model provider. Apply the provider and client policies appropriate to your data.
- Close modal SOLIDWORKS dialogs before diagnosing COM failures.

## Troubleshooting

### The MCP client does not show solidworks-harness tools

- Run `uv run solidworks-harness` from the repository to catch import or environment errors.
- Confirm the client's command, arguments, and working directory.
- Fully restart the MCP client after configuration changes.
- Confirm that the client supports local stdio MCP servers.

### `verify_setup` reports a live COM error

- Confirm the server is running on Windows.
- Start SOLIDWORKS and wait until its UI is responsive.
- Open a part or assembly.
- Close file, save, warning, and property dialogs that may block automation.
- Remove `SOLIDWORKS_HARNESS_USE_MOCK` if live operation was intended.
- Restart the MCP client after changing environment variables.

### `verify_setup` reports mock mode unexpectedly

`SOLIDWORKS_HARNESS_USE_MOCK=1` is still present in the inherited environment or MCP client configuration. Remove it and restart the client.

### The add-in does not appear or the bridge does not respond

- Build and register it from an elevated PowerShell as documented in [../addin/README.md](../addin/README.md).
- In SOLIDWORKS, check **Tools > Add-Ins** for **solidworks-harness bridge**.
- Inspect `%LOCALAPPDATA%\SolidWorksHarness\addin.log`.
- Run `uv run python tools\addin_ping.py`.
- Confirm that the MCP process has `SOLIDWORKS_HARNESS_USE_ADDIN=1`.

## Update

Review upstream changes before updating a workstation used for production CAD work:

```bash
git pull --ff-only
uv sync
```

Restart the MCP client and invoke `verify_setup` after the update. Rebuild the C# add-in when its source or dependencies change.

## Uninstall

1. Remove the MCP server entry from the MCP client configuration.
2. If installed, close SOLIDWORKS and unregister the add-in from an elevated PowerShell:

   ```powershell
   powershell -ExecutionPolicy Bypass -File addin\unregister.ps1
   ```

3. Delete the cloned repository when no local work needs to be retained.

The project environment is stored under `.venv` in the repository, so removing the clone removes the Python environment created by `uv sync`.
