# Security Policy

solidworks-harness drives SolidWorks on a customer's own machine and handles credentials and
proprietary CAD geometry. We take security and privacy seriously.

## Reporting a vulnerability

**Do not open a public issue for security reports.** Instead, use GitHub's private
[Security Advisories](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" on the repository's Security tab), or contact the
maintainer privately.

Please include: affected component (Python MCP server or C# add-in), a
description, and reproduction steps. We aim to acknowledge reports within a few
business days.

## Threat model and design constraints

solidworks-harness is designed for **on-prem, single-operator** use. Its core product
constraints are security-relevant:

- **Geometry stays local.** `.sldprt` / `.sldasm` / `.slddrw` files never leave the
  host; only abstracted text intent and structured tool arguments are transmitted.
- **Constrained tool surface.** The AI orchestrates a fixed set of deterministic,
  reviewed operations rather than calling arbitrary SolidWorks APIs.
- **Human-in-the-loop.** Every model-mutating operation requires explicit approval.
- **Credentials are customer-controlled.** API keys live in local config/environment
  and are never logged, committed, or telemetered.
- **No design telemetry.** Model contents, file names, geometry patterns and anything
  derived from them are never collected.

## Deployment guidance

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
