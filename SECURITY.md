# Security Policy

MCP_CAD drives SolidWorks on a customer's own machine and handles credentials and
proprietary CAD geometry. We take security and privacy seriously.

## Reporting a vulnerability

**Do not open a public issue for security reports.** Instead, use GitHub's private
[Security Advisories](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" on the repository's Security tab), or contact the
maintainer privately.

Please include: affected component (Python MCP server, copilot runtime, C# add-in,
or frontend), a description, and reproduction steps. We aim to acknowledge reports
within a few business days.

## Threat model and design constraints

MCP_CAD is designed for **on-prem, single-operator** use. Its core product
constraints (see `CLAUDE.md`) are security-relevant:

- **Geometry stays local.** `.sldprt` / `.sldasm` / `.slddrw` files never leave the
  host; only abstracted text intent and structured tool arguments are transmitted.
- **Constrained tool surface.** The AI orchestrates a fixed set of deterministic,
  reviewed operations rather than calling arbitrary SolidWorks APIs.
- **Human-in-the-loop.** Every model-mutating operation requires explicit approval.
- **Credentials are customer-controlled.** API keys live in local config/environment
  and are never logged, committed, or telemetered.

`PreToolUse` hooks under `scripts/hooks/` provide a deterministic backstop against
git-staging or network-exfiltration of geometry, secrets, and PII.

## Deployment guidance

- **The copilot HTTP surface is loopback-first and token-gated.** `src/mcp_cad_copilot`
  binds `127.0.0.1:8765` by default. Its control routes (create session, post
  message, resolve approval, stream, delete) require a per-launch secret token
  (`X-MCP-CAD-Token` header, or `?token=` on the SSE stream); only `/health` is
  open. On the loopback default the token is auto-generated and injected into the
  served page so the local UI works with zero config — this blocks cross-origin
  browser CSRF/DNS-rebinding (a malicious page cannot read the same-origin token).
  - **Binding a non-loopback host is refused** unless you set
    `MCP_CAD_COPILOT_ALLOW_REMOTE=1` **and** provide your own
    `MCP_CAD_COPILOT_TOKEN` (distributed to clients out-of-band; it is then never
    served in an HTTP response). Even so, put it behind TLS / a reverse proxy —
    the token is a shared secret, not a substitute for transport security.
  - **Residual risk:** on the loopback default, another process running as the
    same OS user can request `/` and scrape the injected token. This matches the
    single-operator, on-prem trust model; a hardened deployment should set an
    explicit token and not rely on page injection.
- **The macro/codegen lane (`record_macro_job` / `run_macro_job`) executes
  AI-authored VBA** inside SolidWorks after an explicit human override. Its
  egress/hazard checks are best-effort text heuristics, not a sandbox. Treat an
  approved macro as arbitrary code running with the operator's privileges.
- **Path arguments are not sandboxed.** Tools such as `open_document`, `save_as`,
  `build_part_index`, and the batch fileset operate on paths you provide, with the
  operator's own filesystem permissions. Review tool-call arguments before approval.

## Supported versions

This is a pre-1.0 project. Security fixes target the `main` branch; there is no
long-term-support branch yet.

## Third-party components

SolidWorks is proprietary software by Dassault Systèmes and is **not** included with
or redistributed by this project. This project is not affiliated with or endorsed by
Dassault Systèmes. See `NOTICE` (when present) for bundled third-party components.
