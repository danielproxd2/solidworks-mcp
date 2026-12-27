# Architecture

MCP_CAD separates the model-facing MCP surface from SOLIDWORKS execution. The
core server can run with a deterministic mock, direct Windows COM, or an
in-process C# add-in bridge.

## Runtime flow

```text
MCP client
    |
    | stdio / MCP
    v
src/mcp_cad/server.py (FastMCP tools, plans, approvals, receipts)
    |
    +-- MockSolidWorksClient --------> in-memory test model
    |
    +-- WinComSolidWorksClient ------> pywin32 COM ------> SOLIDWORKS
    |
    +-- PipeAddinSolidWorksClient ---> named pipe -------> C# add-in
              | fallback for tools not yet ported              |
              +-------------------- COM -----------------------+
```

The add-in advertises capabilities during its handshake. Python routes an
operation through the pipe only when both sides implement it; otherwise the
hybrid backend falls back to direct COM. Mutating tools return receipts and the
higher-level feature, assembly, batch, and macro lanes use record-review-run
plans.

## Python packages

- `src/mcp_cad/server.py`: MCP entry point and public tool registration.
- `src/mcp_cad/guarded_mcp.py`: rejects unknown arguments and enforces run limits.
- `src/mcp_cad/tool_policy.py`: which tools read, plan, handle documents or change
  the model; source of the MCP annotations.
- `src/mcp_cad/solidworks.py`: backend protocol, mock implementation, direct COM
  implementation, image capture, and shared result types.
- `src/mcp_cad/addin_client.py`: named-pipe transport, capability handshake,
  result adapters, and COM fallback.
- `src/mcp_cad/*_ir.py`: validated intermediate representations for feature,
  drawing, assembly, batch, and macro plans.
- `src/mcp_cad/verification.py`: deterministic geometry-verification helpers.
- `src/mcp_cad/part_index.py`: local SQLite index for reusable parts.
- `src/mcp_cad/catalog.py`: offline advisory deep-link generation; it performs
  no live catalog search or download.

## C# add-in

`addin/` contains the SOLIDWORKS add-in, named-pipe server, dispatcher, and
in-process operation implementations. It references SOLIDWORKS interop
assemblies from a licensed local installation; those proprietary assemblies are
not included.

## Validation

The mock backend supports cross-platform development, and `tools/addin_ping.py`
is a live-host add-in probe. Mock behavior does not establish compatibility with
a particular SOLIDWORKS release; live Windows validation must be recorded
separately.
