# MCP_CAD in-process SolidWorks add-in

A C# (`net48`) SolidWorks add-in that loads inside `SLDWORKS.exe`, holds the live
`ISldWorks` pointer, and serves the constrained MCP_CAD operation surface to the
Python MCP server over a **local named pipe** (`\\.\pipe\mcp_cad_bridge`).

It is the **third execution backend** behind the Python `SolidWorksClient`
Protocol seam (alongside the mock and the out-of-process pywin32 COM driver).
Running operations in-process avoids cross-process COM marshalling and lets us
drop every late-binding DISPID workaround the out-of-process driver needs.

This add-in is **additive and opt-in**: the Python side selects it with
`MCP_CAD_USE_ADDIN=1`, and any method not yet implemented here falls back to the
out-of-process COM driver. The out-of-process path remains the default.

## Layout

```
McpCadAddin.cs            ISwAddin lifecycle (ConnectToSW/DisconnectFromSW) + COM registration
Log.cs                    local-only diagnostic log (%LOCALAPPDATA%\MCP_CAD\addin.log)
Ipc/Messages.cs           request/response wire DTOs
Ipc/NamedPipeServer.cs    background pipe listener (newline-delimited JSON)
Ipc/Dispatcher.cs         marshals calls onto SolidWorks' main thread via OnIdleNotify
Operations/SolidWorksOps.cs   the constrained op surface (ping, capabilities, + ported tools)
Operations/SwOpError.cs   bilingual error mapped to the Python exception classes
```

## Build

Requires the .NET SDK (`dotnet`). Targeting `net48` on a machine with only the
.NET 4.8 *runtime* works because the reference assemblies come from a NuGet
package (`Microsoft.NETFramework.ReferenceAssemblies`) — no Visual Studio or
targeting pack needed.

```powershell
dotnet build addin\MCP_CAD.Addin.csproj -c Release
```

Output: `addin\bin\Release\MCP_CAD.Addin.dll`.

The SolidWorks interop assemblies are referenced from the local install at
`C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\api\redist`. Override for a
different install path:

```powershell
dotnet build addin\MCP_CAD.Addin.csproj -c Release -p:SolidWorksRedist="D:\...\api\redist"
```

> Windows-on-ARM note: SOLIDWORKS runs as an emulated **x64** process. The
> add-in builds **AnyCPU** (architecture-neutral IL) and JITs to x64 inside the
> host, so it loads correctly. Register with the **64-bit** RegAsm (below).

## Register (one-time, elevated)

`RegAsm` writes the COM CLSID entries; the add-in's `[ComRegisterFunction]` then
adds the SolidWorks discovery/startup keys:

- `HKLM\SOFTWARE\SolidWorks\Addins\{B6B3B9F0-1E2D-4C7A-9A3E-7C1F2D4E8A60}`
- `HKCU\Software\SolidWorks\AddInsStartup\{B6B3B9F0-1E2D-4C7A-9A3E-7C1F2D4E8A60}`

Run in an **elevated** PowerShell (use the 64-bit RegAsm so the HKLM write lands
in the 64-bit view that 64-bit SOLIDWORKS reads):

```powershell
$regasm = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe"
& $regasm /codebase "<repo>\addin\bin\Release\MCP_CAD.Addin.dll"
```

Unregister:

```powershell
& $regasm /unregister "<repo>\addin\bin\Release\MCP_CAD.Addin.dll"
```

## Verify

1. Launch SolidWorks 2026 → **Tools ▸ Add-Ins** lists **MCP CAD Bridge**
   (and `%LOCALAPPDATA%\MCP_CAD\addin.log` shows a `ConnectToSW ok` line).
2. Ping the bridge from Python (SolidWorks open):
   ```powershell
   uv run python tools\addin_ping.py
   ```
   Expect `{"ok": true, "result": {"pong": true, "sw": "2026", ...}}`.
3. Run the MCP server against the add-in:
   ```powershell
   $env:MCP_CAD_USE_ADDIN = "1"; uv run mcp_cad
   ```
   `verify_setup` reports the active backend as the in-process add-in.
