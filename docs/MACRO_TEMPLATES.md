# MACRO_TEMPLATES.md — reusable VBA skeletons for the macro/codegen lane

Read-on-demand (NOT a tool docstring → no always-on context cost). Each template is
a **skeleton to fill** (the `EDIT BLOCK`) before `record_macro_job` → review →
`run_macro_job`. This doc holds the **reusable skeleton only** — never a specific
drawing's folder, values, or revision. Pair with `docs/TOOLS.md` for exact tool
arguments and `docs/AUTOMATION_LANE.md` for design status and risk guidance.

> **Danger:** These templates execute arbitrary VBA with the permissions of the
> current Windows user. They are optional examples, not a sandboxed extension
> mechanism. Review the entire filled source and test it only against copied,
> disposable fixtures before using it on working files.

## Macro-lane facts that shape EVERY template
- **No fileset fanout.** `run_macro_job` runs a macro **once** against the active
  session. "At scale" = the VBA **self-iterates a LOCAL folder** via `Dir()` (collect
  the filenames first, then loop — `Dir`'s internal cursor is fragile across other
  calls).
- **Gate 0 (selected network strings, hard and non-overridable):** no `\\`, `//`, `http://`, `https://`,
  `ftp://`, `xmlhttp`, `winhttp`, `adodb.stream`, `urlmon`, `urldownloadtofile`
  anywhere — including comments. Use local drive paths, not UNC paths. This is a
  narrow heuristic, not a security boundary: it cannot prove the absence of data
  exposure, network behavior, destructive operations, obfuscation, or dynamic calls.
- **Gate 2 (advisory `risky`):** the arbitrary-VBA warning is always present, so
  every run needs `override_warnings=True`. Log via `Debug.Print` (Immediate window),
  **not** VBA file I/O (`Open … As #`) — that only adds hazard-token noise.
- **Gate 3 (hard):** any leftover `<required>` blocks the run. Never invent a value;
  leave `<required>` so an incomplete template cannot run.
- **VBA structure rule:** ALL module-level `Dim`/`Const` MUST come **before** any
  `Sub`/`Function`. A declaration placed after a procedure is a compile error →
  `RunMacro2` returns `ok=False, RunError=0` (the macro never runs). Learned live.
- **Verify by read-back, not by the Immediate window.** `run_macro_job` runs headless,
  so you can't see `Debug.Print`. Confirm effects by re-reading state (e.g.
  `record_batch_job` preview shows each file's stamped `old` value; a read-only file
  whose `Save3` failed reads back unchanged → that's your per-file failure proof).

## Template index
| template_id | intent | tiers | host-verified | gates on a clean fill |
|---|---|---|---|---|
| `drawing_titleblock_stamp` | stamp title-block custom properties + set sheet scale across a `.slddrw` folder | A (props) + B (scale) **live**; C (free-text) deferred | SW 2026 rev 34.x: A ✅, B ✅ | Gate 2 only → `override_warnings=True` |

---

## `drawing_titleblock_stamp`

**What / when.** Open every `.slddrw` in a local folder,
stamp a bundle of title-block custom properties, optionally set the sheet scale, save,
close. Per-file isolation: one bad/locked/read-only drawing logs a failure and the
batch continues. This is the macro-lane answer to "title blocks at scale"; the stable
Tier-A property-stamp is a candidate to graduate into a native batch verb later.

**Tiers & host-probe findings (SW 2026 rev 34.x).**
- **Tier A — custom properties (LIVE, proven).** `model.Extension.CustomPropertyManager(cfg).Add3(name, 30, value, 1)`. Standard SW title blocks link their fields to custom
  properties, so stamping the property **is** how the title-block text updates. This is
  the high-value, low-risk core.
- **Tier B — sheet scale (LIVE, verified).** `model.Sheet(name).SetScale(num, den, True, False)` (verified 2:1 → 1:5). Get the sheet via `model.Sheet(model.GetSheetNames()(0))`
  — **`GetCurrentSheet` is "Member not found" under late binding; use `Sheet(name)`.**
  Sheet **rename** has no clean late-binding setter (omitted); a sheet **revision** is
  normally a custom property → Tier A.
- **Tier C — non-property-linked title-block free text (DEFERRED).** Probe-confirmed
  **not reachable** via late binding on this host: both `sheet.GetTitleBlock` and the
  view→note walk raise "Member not found". Such text lives in the **sheet format** and
  needs `EditTemplate` + note traversal (DISPID/InvokeTypes work). Until that's host-
  probed, edit title-block **fields** via their linked custom property (Tier A).

**EDIT BLOCK — the only per-request fills.**
| slot | type | example | if left blank |
|---|---|---|---|
| `FOLDER` | `Const String` | a LOCAL path, no trailing `\`, no UNC | `"<required>"` → Gate 3 block |
| `CONFIG` | `Const String` | `""` (document-level) | `""` (safe default) |
| `SET_SCALE` / `SCALE_NUM` / `SCALE_DEN` | `Const` | `True` / `1#` / `5#` | `False` → scale untouched |
| `PropNames()` / `PropValues()` | parallel `Array(...)` | the title-block fields + values | empty arrays → no-op; a `<required>` value → Gate 3 block |

> Encoding note: the materialized `.swb` is UTF-8. Non-ASCII property names are not
> yet host-verified through that path; verify the round-trip before relying on them.

**Full VBA skeleton** (declaration order matters — all `Dim`/`Const` first):
```vba
Dim swApp As Object

' ===================== EDIT BLOCK (AI fills before record_macro_job) =========
Const FOLDER As String = "<required>"   ' LOCAL drive path, no trailing slash, no UNC
Const CONFIG As String = ""             ' "" = document-level properties
Const SET_SCALE As Boolean = False      ' Tier B: set the sheet scale?
Const SCALE_NUM As Double = 1#
Const SCALE_DEN As Double = 1#
' Parallel arrays: PropNames(i) gets PropValues(i). Title-block-backing fields.
' (defined as functions below so they can hold an Array literal)
' =================== END EDIT BLOCK ==========================================

Const swDocDRAWING As Long = 3
Const swOpenSilent As Long = 1
Const swCustomInfoText As Long = 30
Const swReplaceValue As Long = 1
Const swSaveSilent As Long = 1

Private Function PropNames() As Variant
    PropNames = Array("<required>")     ' e.g. "Revision","Supplier","Project"
End Function
Private Function PropValues() As Variant
    PropValues = Array("<required>")    ' parallel to PropNames
End Function

Sub main()
    Set swApp = Application.SldWorks
    Dim base As String
    base = FOLDER
    If Right$(base, 1) <> "\" Then base = base & "\"

    ' Collect filenames FIRST (Dir cursor is fragile across other calls).
    Dim files(0 To 1023) As String, n As Long, fn As String
    n = 0
    fn = Dir(base & "*.slddrw", vbNormal)
    Do While Len(fn) > 0
        files(n) = base & fn
        n = n + 1
        fn = Dir
    Loop

    Dim names As Variant, vals As Variant
    names = PropNames()
    vals = PropValues()

    Dim i As Long, okC As Long, failC As Long
    Debug.Print "=== drawing_titleblock_stamp START " & base & " (" & n & " files) ==="
    For i = 0 To n - 1
        If StampOne(files(i), names, vals) Then
            okC = okC + 1 : Debug.Print "  OK   " & files(i)
        Else
            failC = failC + 1 : Debug.Print "  FAIL " & files(i)
        End If
    Next i
    Debug.Print "=== DONE " & n & " drawings, " & okC & " ok, " & failC & " failed ==="
End Sub

Private Function StampOne(ByVal pth As String, ByVal names As Variant, ByVal vals As Variant) As Boolean
    On Error GoTo CleanFail
    Dim model As Object, e As Long, w As Long
    Set model = swApp.OpenDoc6(pth, swDocDRAWING, swOpenSilent, "", e, w)
    If model Is Nothing Then StampOne = False : Exit Function

    ' Tier A: stamp custom properties (proven Add3, replace-in-place).
    Dim cpm As Object, k As Long
    Set cpm = model.Extension.CustomPropertyManager(CONFIG)
    For k = LBound(names) To UBound(names)
        If Len(CStr(names(k))) > 0 Then _
            cpm.Add3 CStr(names(k)), swCustomInfoText, CStr(vals(k)), swReplaceValue
    Next k

    ' Tier B: sheet scale (best-effort; per-op On Error so a bad arity degrades).
    If SET_SCALE Then
        On Error Resume Next
        Dim sn As Variant, sh As Object
        sn = model.GetSheetNames                 ' GetCurrentSheet is NOT reachable
        Set sh = model.Sheet(CStr(sn(LBound(sn))))
        sh.SetScale SCALE_NUM, SCALE_DEN, True, False
        On Error GoTo CleanFail
    End If

    model.EditRebuild3
    Dim okSave As Boolean
    okSave = model.Save3(swSaveSilent, e, w)      ' read-only file -> False -> FAIL
    swApp.CloseDoc model.GetTitle
    StampOne = okSave
    Exit Function
CleanFail:
    On Error Resume Next
    If Not model Is Nothing Then swApp.CloseDoc model.GetTitle
    StampOne = False
End Function
```

**Call sequence** (set `MCP_CAD_MACRO_AUDIT_LOG` on the host first for a durable record):
```
record_macro_job(
  intent="…",
  generated_source=<skeleton with EDIT BLOCK filled, no <required> left>,
  proc_name="main",
  provenance={"source_kind":"template","template_id":"drawing_titleblock_stamp",
              "generated_by":"operator"},
  confidence=8)                                   # >=8 -> go (Gate 1 clear)
# --- human reviews source_preview (this IS the approval) ---
run_macro_job(<id>, override_warnings=True)        # Gate 2 ack (always required)
```
Gate outcome on a clean fill: 0 no (local paths), 1 no (conf 8), 2 yes (override), 3 no.

---

## Adding a new template (the recipe)
1. Write the skeleton with a delimited `EDIT BLOCK`; every unfilled slot = literal
   `<required>` (Gate 3 then blocks a half-filled run).
2. **Self-iterate** a LOCAL folder via `Dir()` (collect names first, then loop);
   per-file `On Error` so one bad file logs a failure and the batch continues.
3. Put all module-level `Dim`/`Const` declarations **before** any procedure.
4. No `\\`, `//`, `http`/`ftp`/stream/download tokens anywhere (incl. comments) →
   Gate 0 clean. Remember that passing this heuristic does not make the macro safe.
   Summary via `Debug.Print`, not file I/O.
5. Mark every un-probed COM call `' HOST-PROBE BEFORE TRUSTING` and ship it commented;
   probe shapes with a read-only `validation/` script before trusting (this lane has
   no prior art for most drawing/sheet API, and late binding hides marshalling).
6. Live-verify on a small fixture folder (≥1 good + 1 read-only) and confirm effects
   by **read-back**, before marking a tier "live". Add a row to the index table.
