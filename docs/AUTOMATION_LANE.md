# Batch automation design and implementation status

> **Status:** Cross-file batch operations are implemented behind
> `record_batch_job` and `run_batch_job`. The supported operation tiers cover
> custom properties, exports, drawing-related property updates, health checks,
> interference checks, and BOM reporting. Their COM implementations are
> code-complete but have not all been verified on a Windows host running
> SOLIDWORKS. Treat an operation as production-ready only after a live host test.
>
> Arbitrary VBA execution is also implemented behind `record_macro_job` and
> `run_macro_job`. It is optional and inherently dangerous: source inspection,
> heuristic token scanning, an audit log, and temporary-file cleanup reduce some
> operational risks but do **not** make untrusted or generated VBA safe.
> Execution is disabled by default. Set `SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1` before
> starting the server only when you intentionally accept arbitrary-code risk.

## 1. Scope

Batch automation applies one deterministic operation to a fileset. This differs
from `execute_batch`, which applies several geometry operations to the active
document. The cross-file lane targets metadata, exports, drawings, health checks,
interference checks, and reports.

The implementation uses the same record-review-run shape as feature and assembly
plans:

```text
record_batch_job(operation, fileset, params)
  -> resolved files + preview + warnings + batch_job_id

run_batch_job(batch_job_id, ...approval flags)
  -> per-file results + summary + manifest path
```

`record_batch_job` does not mutate SOLIDWORKS documents. `run_batch_job` executes
the recorded plan. A caller should review the resolved scope, operation, preview,
and warnings before running it.

## 2. Driver behavior

- Filesets are resolved before execution and the resolved paths are recorded.
- Operations are selected from `_BATCH_JOB_TOOL_ALLOW`; batch jobs do not contain
  generated code.
- Each file produces an explicit result. With `continue_on_error=True`, failures
  are collected and execution continues; skipped or failed files must not be
  reported as successful.
- A manifest records the resolved scope and outcomes.
- Source-mutating operations can save after each successful operation. Export and
  report operations write separate output files.
- No batch operation deletes source files.

The main operational risk is SOLIDWORKS automation itself. Modal dialogs, missing
references, read-only files, rebuild errors, and PDM state can interrupt unattended
execution. Silent-open flags reduce prompts but cannot guarantee a headless run.
Large jobs should be exercised first on copied fixtures and monitored on the target
SOLIDWORKS version.

## 3. Operation tiers

### Tier 1: custom properties

Read, set, and find/replace document or configuration custom properties. The COM
path uses `ModelDocExtension.CustomPropertyManager(config)` and its `Get`, `Add3`,
and `Set` family of calls.

Typical uses include part numbers, revision fields, project fields, and values
linked into drawing title blocks.

### Tier 2: export and conversion

Export supported document types to formats such as STEP, IGES, Parasolid, STL,
PDF, DXF/DWG, eDrawings, or images. Format support depends on the source document,
installed SOLIDWORKS capabilities, and the selected COM path. `SaveAs3` and
format-specific APIs such as `ExportToDWG2` require live verification because
late-bound argument marshalling can differ by SOLIDWORKS release.

### Tier 3: drawing operations

Drawing workflows currently focus on property-backed title-block fields and
exports. Direct editing of arbitrary sheet-format notes is not established by the
current late-bound COM implementation and must not be described as supported.

### Tier 4: health and interference checks

These operations rebuild documents and report selected errors, external-reference
conditions, sketch state, or assembly interference results. They are diagnostics,
not a complete standards or compliance system.

### Tier 5: BOM and reporting

Read assembly and document data and write local reports such as BOM CSV output.
The exact result and output shape is documented in `docs/TOOLS.md` and the live
tool schema.

## 4. Implementation sequence and verification

The implementation is organized as:

1. `batch_ir.py` validates plans, filesets, operation parameters, and gates.
2. `SolidWorksClient` declares protocol operations.
3. `MockSolidWorksClient` provides deterministic tests without SOLIDWORKS.
4. `WinComSolidWorksClient` implements the Windows COM path.
5. `record_batch_job` and `run_batch_job` expose the workflow through MCP.

Mock tests prove validation, orchestration, and result aggregation. They do not
prove that a COM call has the correct dispatch identifier, argument shape, dialog
behavior, or document-type behavior on a particular SOLIDWORKS host. Each COM leg
needs a live test using synthetic documents before its host-verification status is
changed.

## 5. Operational limits

- Read-only and PDM-controlled files should be detected and reported, not forcibly
  overwritten.
- Drawing automation is more version- and template-sensitive than property edits.
- A full standards rules engine and manufacturing cost estimation are out of scope.
- External catalog search is a separate advisory workflow; see
  `docs/OPEN_RESOURCE_LANE.md`.
- Batch macros that self-iterate over arbitrary files are not equivalent to the
  deterministic batch-operation allow-list and carry substantially greater risk.

## 6. Arbitrary VBA lane

`record_macro_job` stores VBA source for review. `run_macro_job` writes a temporary
`.swb`, locates the entry point with `GetMacroMethods`, invokes `RunMacro2`, attempts
a rebuild, records the audit outcome, and removes the temporary file.

This lane can execute arbitrary SOLIDWORKS API calls and any other action available
to VBA under the current Windows user. It can modify or delete files, invoke other
applications, expose data, or leave SOLIDWORKS in an unexpected state. Therefore:

- Use it only when no deterministic tool or batch operation covers the task.
- Review the entire source and all literal paths before execution.
- Run against copied, non-production files first.
- Use least-privileged Windows accounts and filesystem permissions.
- Treat generated source as untrusted until reviewed.
- Keep `override_warnings=True` as an explicit acknowledgement, not as evidence of
  safety.
- Treat the network-token scanner as a narrow heuristic. It can detect selected
  obvious strings but cannot prove that a macro has no network behavior, data
  exposure, destructive behavior, dynamic code, or obfuscated calls.
- An audit record and temporary-file deletion document what the runner attempted;
  they do not sandbox the macro or undo its effects.

The `RunMacro2` COM leg remains host-unverified until its dispatch and BYREF
`RunError` behavior are exercised on a supported Windows + SOLIDWORKS host.

## 7. Completion criteria for a batch operation

An operation is complete only when all of the following are true:

- input and fileset validation are covered by unit tests;
- mock execution covers success, failure, and `continue_on_error` behavior;
- manifests contain an entry for every resolved file;
- save and output behavior is explicit;
- the COM call has been live-tested on a supported SOLIDWORKS version;
- documentation matches the live MCP schema and observed return values.
