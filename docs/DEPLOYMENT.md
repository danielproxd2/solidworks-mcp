# DEPLOYMENT.md — Customer install + onboarding

Customer-facing install and configuration guide for MCP_CAD. Aimed at the technical contact at a Mexican autoparts PYME (typically a CAD admin or senior designer) who is bringing MCP_CAD into their shop.

For repository-internal development setup (cloning, running tests, contributing), see [`CLAUDE.md`](../CLAUDE.md). For per-tool reference, see [`docs/TOOLS.md`](TOOLS.md).

---

## Customer prerequisites

- **Windows 10 / 11.** The MCP server runs locally and uses SolidWorks COM in-process; this is Windows-only.
- **SolidWorks 2024 or later** installed and licensed on the same workstation.
- **An Anthropic API key issued by us.** We provision one key per customer with a fixed monthly usage cap. We send the key (and the cap value) to your technical contact when onboarding starts.
- **Permission from IT** to install Claude Code, a Python toolchain (`uv`), and to clone a Git repository.

---

## Pricing model (so you know what to expect)

Each customer key has a fixed monthly usage cap, set on the Anthropic Console by us.

- **Within the cap:** included in your subscription. Your designers use Claude Code freely against the cap.
- **At the cap:** Claude Code requests start failing with quota errors. Contact us — we either raise the cap (if you're growing) or settle the overage at per-token API rates, then unblock.
- **No surprise bills.** Anthropic enforces the cap; we don't auto-overage you.

We monitor cap utilization and reach out proactively when you cross 70% of your monthly allowance.

---

## Installation (one-time, per workstation)

### 1. Install Claude Code

Download from [claude.ai](https://claude.ai) and install.

Configure it with the API key we issued you. On Windows, the easiest path is an environment variable:

```cmd
setx ANTHROPIC_API_KEY "<the_key_we_sent_you>"
```

Open a new shell window after `setx` (the variable doesn't appear in the current shell). Verify with:

```cmd
echo %ANTHROPIC_API_KEY%
```

### 2. Install MCP_CAD

```cmd
git clone https://github.com/danielproxd2/MCP_CAD.git
cd MCP_CAD
uv sync --extra dev
```

`uv` is a fast Python package manager — install it from [docs.astral.sh/uv](https://docs.astral.sh/uv/) if you don't have it.

### 3. Wire MCP_CAD into Claude Code

Create `.mcp.json` at the repo root (this file is gitignored — each workstation creates its own):

```json
{
  "mcpServers": {
    "mcp_cad": {
      "command": "uv",
      "args": ["run", "mcp_cad"]
    }
  }
}
```

Restart Claude Code. The `mcp_cad__*` tools should appear in the available-tools list.

### 4. First-run verification

Open SolidWorks. Open Claude Code in the MCP_CAD repo directory. Ask Claude:

> "verify_setup"

You should see a green checklist:

- ✅ MCP server (running, Python version)
- ✅ SolidWorks connection (live COM responding)
- ✅ Active document (the part/assembly you have open)

If any check is red, see [Troubleshooting](#troubleshooting) below.

---

## Daily workflow

1. **Open SolidWorks.** Open or create the part / assembly you'll be working on.
2. **Open Claude Code** in the MCP_CAD repo directory.
3. **Talk to Claude in Spanish or English.** It picks the right tools and proposes actions.
4. **Approve every change** before it commits to your model. MCP_CAD never auto-commits.

Spanish-language vocabulary is supported throughout — `croquis`, `vaciado`, `redondeo`, `chaflán`, `barreno`, `ensamble`, plane names like `Alzado` / `Planta` / `Vista lateral` all work natively. Designers use the words they already know.

---

## Privacy and OEM-NDA compliance

MCP_CAD is designed for tier-1 OEM supplier-NDA compliance. The architectural commitments:

- **Geometry never leaves your machine.** SolidWorks COM operations stay in-process. `.sldprt` / `.sldasm` / `.slddrw` files are never transmitted to any external service — Anthropic, GitHub, telemetry, error-reporting, anything.
- **API keys are never logged or transmitted to anyone but Anthropic.** The key lives only in your Claude Code config; MCP_CAD itself doesn't see it.
- **No telemetry.** We collect zero analytics about your model contents, file names, geometry patterns, or usage. The only thing that leaves your machine is the abstracted text intent that Claude needs to choose tools.

For the full architectural commitment list, see [`CLAUDE.md`](../CLAUDE.md).

---

## Troubleshooting

### `verify_setup` says "SolidWorks connection — live COM error"

The MCP server can't talk to SolidWorks. Most common causes:
- SolidWorks isn't running yet. Start SW first, then restart Claude Code.
- SW is starting up (splash screen visible). Wait until you can interact with the UI.
- A modal dialog is open in SW (open document, save-as, etc.). Close it.
- Check Windows Event Viewer for COM errors if it persists.

### Tools missing from Claude Code's tool list

After installing or upgrading, you may need to fully **quit and relaunch Claude Code** (not just `/clear` the chat) so it spawns a fresh MCP subprocess that picks up the new tools.

### Anthropic returns "quota exceeded"

You've hit your monthly cap. Contact us to raise the cap or settle overage.

---

## Updates

We release updates periodically. To pull the latest version:

```cmd
cd MCP_CAD
git pull
uv sync --extra dev
```

Restart Claude Code after. Run `verify_setup` again to confirm everything still works.

We email release notes to your team's contact when a notable feature lands.

---

## Support

When something goes wrong:

1. Run `verify_setup` and copy the output.
2. Note the exact command Claude was running when it failed.
3. Send both to your account contact at our team.

We respond within one business day on Mexico Bajío hours. Critical issues (system down, contract-affecting bug) get same-day attention.
