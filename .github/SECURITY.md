# Security Policy

solidworks-harness controls SOLIDWORKS on your computer and works with your design files.

## Reporting a vulnerability

**Do not open a public issue for security reports.** Instead, use GitHub's private
[Security Advisories](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" on the repository's Security tab), or contact the
maintainer privately.

Please include: affected component (Python MCP server or C# add-in), a
description, and reproduction steps. We aim to acknowledge reports within a few
business days.

## What the server does and does not protect

solidworks-harness is meant for one person using their own computer.

- **Local by default.** The server runs next to SOLIDWORKS and does not upload design files or
  collect usage data.
- **Your MCP client can send data out.** Tool arguments, results, file names and images of the
  model go to the client, which may pass them to a model provider. The server cannot control that.
- **Fixed operations.** Agents call a set list of tools. Free-form VBA is off by default.
- **Approval is up to the client.** The server marks each tool as read-only or destructive, but it
  does not ask before a change. Set your client to confirm changes if you need that. Recorded
  assembly, batch and macro jobs run only when a separate call starts them.
- **No provider credentials.** The server needs no API key. Keep keys in the client's own settings.

## Known risks

- **Macros run arbitrary code.** `run_macro_job` runs VBA inside SOLIDWORKS once macros are
  turned on. Its checks look for known text and are not a sandbox. Treat a macro as code running
  with your account's permissions.
- **Paths are not restricted.** Tools such as `open_document`, `save_as`, `build_part_index` and
  the batch jobs can read or write anywhere your account can. Check the paths in a call before
  you allow it.

## Supported versions

This is a pre-1.0 project. Security fixes target the `main` branch; there is no
long-term-support branch yet.

## Third-party components

SOLIDWORKS is not included with this project. See [NOTICE](../NOTICE) for trademarks and
third-party components.
