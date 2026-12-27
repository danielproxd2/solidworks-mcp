#Requires -RunAsAdministrator
<#
.SYNOPSIS
  Unregister the solidworks-harness in-process SolidWorks add-in (elevated).

.DESCRIPTION
  Runs the 64-bit RegAsm /unregister against the built add-in DLL, which invokes
  the add-in's [ComUnregisterFunction] (removing the SolidWorks Addins /
  AddInsStartup keys) and removes the COM CLSID entries. Close SolidWorks first.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File addin\unregister.ps1
#>
[CmdletBinding()]
param(
    [string]$Configuration = "Release",
    [string]$LogPath = ""
)

$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
if ([string]::IsNullOrEmpty($LogPath)) { $LogPath = Join-Path $ScriptDir "register.log" }

$AddinGuid = "{B6B3B9F0-1E2D-4C7A-9A3E-7C1F2D4E8A60}"

function Log([string]$m) { Add-Content -Path $LogPath -Value $m -Encoding utf8; Write-Host $m }

"=== solidworks-harness add-in UNregistration $(Get-Date -Format s) ===" | Out-File $LogPath -Encoding utf8

try {
    # The second name is the DLL as it was built before the project was renamed.
    $dlls = @("SolidWorksHarness.Addin.dll", "MCP_CAD.Addin.dll") |
        ForEach-Object { Join-Path $ScriptDir "bin\$Configuration\$_" } |
        Where-Object { Test-Path $_ }
    $regasm = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe"
    if (-not (Test-Path $regasm)) { throw "64-bit RegAsm not found: $regasm" }

    foreach ($dll in $dlls) {
        $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
        $out = & $regasm /unregister $dll 2>&1 | Out-String
        $ErrorActionPreference = $prev
        Log ("RegAsm output: " + $out.Trim())
    }
    if (-not $dlls) {
        Log "DLL not present; removing registry keys directly."
    }

    # Belt-and-suspenders: remove the SolidWorks keys even if the DLL was deleted.
    Remove-Item -Path "HKLM:\SOFTWARE\SolidWorks\Addins\$AddinGuid" -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -Path "HKCU:\Software\SolidWorks\AddInsStartup\$AddinGuid" -Recurse -Force -ErrorAction SilentlyContinue
    Log "RESULT: unregistered."
    exit 0
}
catch {
    Log ("ERROR: " + $_.Exception.Message)
    exit 1
}
