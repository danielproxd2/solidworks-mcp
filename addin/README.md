# Optional in-process SOLIDWORKS add-in

This directory contains a C# (`net48`) SOLIDWORKS add-in that implements an optional solidworks-harness execution backend. The add-in loads into `SLDWORKS.exe`, keeps the live `ISldWorks` reference, and serves supported operations to the Python MCP server over the local named pipe `\\.\pipe\solidworks_harness_bridge`.

The add-in is not required for normal use. The default live backend is the out-of-process pywin32 COM driver. Set `SOLIDWORKS_HARNESS_USE_ADDIN=1` to opt in; methods not implemented by the add-in fall back to the pywin32 backend.

> [!IMPORTANT]
> SOLIDWORKS and its interop assemblies are proprietary and are not included with solidworks-harness. A licensed local installation is required. This project is independent and is not affiliated with, endorsed by, or sponsored by Dassault Systèmes or SOLIDWORKS.

## Architecture

```text
MCP client
    |
    | stdio
    v
Python MCP server
    |
    | local named pipe (newline-delimited JSON)
    v
solidworks-harness bridge add-in inside SLDWORKS.exe
    |
    v
SOLIDWORKS API
```

Important files:

```text
HarnessAddin.cs                Add-in lifecycle and COM registration
Log.cs                         Local diagnostic log
Ipc/Messages.cs                Request and response data objects
Ipc/NamedPipeServer.cs         Named-pipe listener
Ipc/Dispatcher.cs              SOLIDWORKS main-thread dispatch
Operations/SolidWorksOps.cs    Implemented operation surface
Operations/SwOpError.cs        Error mapping
register.ps1                   Elevated registration helper
unregister.ps1                 Elevated removal helper
```

The diagnostic log is stored at `%LOCALAPPDATA%\SolidWorksHarness\addin.log`. It rotates
at 5 MB, keeping one previous generation as `addin.log.1`.

The assembly is strong-named with the checked-in `solidworks_harness_addin.snk`. The key
provides assembly identity only; it is not a code-signing or security measure.

## Requirements

- Windows with a licensed local SOLIDWORKS installation.
- The .NET SDK for `dotnet build`.
- .NET Framework 4.8 at runtime because the add-in targets `net48`.
- SOLIDWORKS interop assemblies under the installed `api\redist` directory.
- An elevated PowerShell for COM registration and removal.

No particular SOLIDWORKS release is claimed as supported. Build against the interop assemblies installed on the target development workstation and validate required operations on a non-production document.

## Build

From the repository root:

```powershell
dotnet build addin\SolidWorksHarness.Addin.csproj -c Release
```

Default output:

```text
addin\bin\Release\SolidWorksHarness.Addin.dll
```

The project defaults to this interop directory:

```text
C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\api\redist
```

Override it when SOLIDWORKS is installed elsewhere:

```powershell
dotnet build addin\SolidWorksHarness.Addin.csproj -c Release -p:SolidWorksRedist="D:\path\to\api\redist"
```

The project builds AnyCPU managed code. Register it with the 64-bit .NET Framework `RegAsm` because the supported host process and registry view are 64-bit.

## Register

Close SOLIDWORKS, open PowerShell as Administrator, change to the repository root, and run:

```powershell
powershell -ExecutionPolicy Bypass -File addin\register.ps1
```

The script registers the built Release DLL by default and checks the SOLIDWORKS discovery and startup registry keys. To register another configuration:

```powershell
powershell -ExecutionPolicy Bypass -File addin\register.ps1 -Configuration Debug
```

Registration writes system and user registry entries. Review `register.ps1` before running it in a managed environment.

## Enable and verify

1. Start SOLIDWORKS.
2. Open **Tools > Add-Ins** and enable **solidworks-harness bridge** if it is not already enabled.
3. Check `%LOCALAPPDATA%\SolidWorksHarness\addin.log` for a successful connection entry.
4. From the repository root, run the bridge smoke test:

   ```powershell
   uv run python tools\addin_ping.py
   ```

   The script sends two rounds of `ping` and `capabilities`. It exits nonzero if either request fails.

5. Start the MCP server with the add-in selected:

   ```powershell
   $env:SOLIDWORKS_HARNESS_USE_ADDIN = "1"
   uv run solidworks-harness
   ```

6. Through an MCP client, invoke `verify_setup`. The backend check should identify the in-process add-in when its handshake succeeds. If the handshake fails, the client reports that it is using the out-of-process COM fallback.

## Troubleshooting

### Build cannot find interop assemblies

Confirm the actual SOLIDWORKS `api\redist` directory and pass it with `-p:SolidWorksRedist="..."`. The interop files are intentionally not stored in this repository.

### Add-in does not appear in SOLIDWORKS

- Confirm that registration ran from an elevated PowerShell.
- Confirm that `addin\bin\Release\SolidWorksHarness.Addin.dll` exists.
- Review `addin\register.log`.
- Close and reopen SOLIDWORKS after registration.

### Pipe test fails

- Confirm **solidworks-harness bridge** is enabled in **Tools > Add-Ins**.
- Inspect `%LOCALAPPDATA%\SolidWorksHarness\addin.log`.
- Close modal dialogs in SOLIDWORKS.
- Make sure another stale SOLIDWORKS process is not holding the expected add-in instance.

### Server uses COM instead of the add-in

Confirm `SOLIDWORKS_HARNESS_USE_ADDIN=1` is present in the environment inherited by the MCP server and `SOLIDWORKS_HARNESS_USE_MOCK` is not set. Restart the MCP client after changing its server environment.

## Unregister

Close SOLIDWORKS. From an elevated PowerShell at the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File addin\unregister.ps1
```

The script invokes 64-bit `RegAsm /unregister` when the DLL is present (including one built under the old MCP_CAD name) and removes the SOLIDWORKS registration keys. Review `addin\register.log` if removal fails.

After unregistering, remove `SOLIDWORKS_HARNESS_USE_ADDIN` from the MCP client configuration. The default live backend will then be pywin32 COM.
