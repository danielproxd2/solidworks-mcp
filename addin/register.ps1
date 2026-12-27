<#
.SYNOPSIS
  Register the solidworks-harness in-process SolidWorks add-in (one-time, elevated).

.DESCRIPTION
  Runs the 64-bit RegAsm against the built add-in DLL with /codebase, which writes
  the COM CLSID entries; the add-in's [ComRegisterFunction] then adds the
  SolidWorks discovery (HKLM Addins) and startup (HKCU AddInsStartup) keys. Use
  the 64-bit RegAsm so the HKLM write lands in the 64-bit registry view that the
  (emulated-x64) SOLIDWORKS reads.

  Must be run from an ELEVATED PowerShell ("Run as administrator").

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File addin\register.ps1
#>
[CmdletBinding()]
param(
    [string]$Configuration = "Release",
    [string]$LogPath = ""
)

# $PSScriptRoot is unreliable in param() defaults under `powershell -File`, so
# resolve the script directory in the body and derive the log path from it.
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
if ([string]::IsNullOrEmpty($LogPath)) { $LogPath = Join-Path $ScriptDir "register.log" }

$AddinGuid = "{B6B3B9F0-1E2D-4C7A-9A3E-7C1F2D4E8A60}"

function Log([string]$m) { Add-Content -Path $LogPath -Value $m -Encoding utf8; Write-Host $m }

"=== solidworks-harness add-in registration $(Get-Date -Format s) ===" | Out-File $LogPath -Encoding utf8

try {
    $isAdmin = ([System.Security.Principal.WindowsPrincipal] `
        [System.Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [System.Security.Principal.WindowsBuiltInRole]::Administrator)
    Log ("Elevated: " + $isAdmin)
    if (-not $isAdmin) {
        Log "RESULT: NOT ELEVATED - re-run from an elevated PowerShell (Run as administrator)."
        exit 3
    }

    $dll = Join-Path $ScriptDir "bin\$Configuration\SolidWorksHarness.Addin.dll"
    if (-not (Test-Path $dll)) {
        throw "DLL not found: $dll`nBuild first: dotnet build addin\SolidWorksHarness.Addin.csproj -c $Configuration"
    }
    $regasm = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe"
    if (-not (Test-Path $regasm)) { throw "64-bit RegAsm not found: $regasm" }

    Log "DLL:    $dll"
    Log "RegAsm: $regasm"

    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    $out = & $regasm /codebase $dll 2>&1 | Out-String
    $ErrorActionPreference = $prev
    Log ("RegAsm output: " + $out.Trim())

    $hklm = "HKLM:\SOFTWARE\SolidWorks\Addins\$AddinGuid"
    $hkcu = "HKCU:\Software\SolidWorks\AddInsStartup\$AddinGuid"
    $hklmOk = Test-Path $hklm
    $hkcuOk = Test-Path $hkcu
    Log ("HKLM Addins key        : " + $hklmOk + "  ($hklm)")
    Log ("HKCU AddInsStartup key : " + $hkcuOk + "  ($hkcu)")

    if ($hklmOk -and $hkcuOk) {
        Log "RESULT: OK - launch SolidWorks 2026 and check Tools > Add-Ins for 'solidworks-harness bridge'."
        exit 0
    }
    Log "RESULT: FAILED - one or more registry keys missing."
    exit 2
}
catch {
    Log ("ERROR: " + $_.Exception.Message)
    exit 1
}
