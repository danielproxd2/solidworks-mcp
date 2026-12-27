# Macro guide

How to write VBA for `record_macro_job` and `run_macro_job`. Use a macro only when no
deterministic tool or batch operation covers the task. See [TOOLS.md](TOOLS.md) for the
arguments and [AUTOMATION_LANE.md](AUTOMATION_LANE.md) for the risks.

> [!WARNING]
> A macro runs arbitrary VBA with the permissions of the current Windows user. Review the
> whole source and test it on disposable copies first. None of the checks below is a sandbox.

## What the runner checks

| Gate | Blocks when | Can be overridden |
|---|---|---|
| Network strings | The source, comments included, contains a UNC path, `//`, an HTTP or FTP address, or a known download object | No |
| Confidence | The recorded confidence is too low | `override_low_confidence=True` |
| Risk | Always, because the source is arbitrary VBA | `override_warnings=True` |
| Missing values | `<required>` is still anywhere in the source | No |

The network check matches text only. Passing it does not show that a macro is safe.

## Writing a macro

- **One run per job.** `run_macro_job` runs the macro once, in the active session. To process
  many files, loop over a local folder inside the macro. Collect the file names first, because
  other calls can disturb the `Dir()` cursor.
- **Declarations first.** Put every module-level `Dim` and `Const` before the first `Sub` or
  `Function`. Otherwise the macro does not compile and `RunMacro2` returns `ok=False` with
  `RunError=0`.
- **Mark missing values.** Keep the values that change in one block at the top, and leave
  `<required>` in any that are not known yet. Never invent one.
- **Isolate each file.** Handle errors per file, so one bad file is recorded and the rest continue.
- **Local paths only.** Use drive paths, not network paths.
- **Log with `Debug.Print`**, not VBA file output.
- **Plain ASCII where possible.** The source is written as UTF-8. Check that other characters
  survive before relying on them.

## Checking the result

The macro runs without a visible Immediate window, so its log cannot be used as proof. Read the
documents again after the run and compare the values. A file that could not be saved, such as a
read-only one, still shows its old values.

Test on a small folder with at least one normal file and one read-only file before using the
macro on real work.

## Late-binding limits

Some SOLIDWORKS calls work in recorded macros but fail with "Member not found" through late
binding. Test each new call with a small read-only macro before building on it. Known cases in
drawings:

- `GetCurrentSheet` fails. Get the sheet with `model.Sheet(name)`, using a name from
  `GetSheetNames`.
- Title-block text that is not linked to a property cannot be reached. Change the custom
  property the title block reads instead.
