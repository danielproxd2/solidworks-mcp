# Third-party notices

This repository includes or depends on third-party software. This notice is a
practical inventory, not legal advice. Verify the dependency lockfile and each
upstream license before a public release.

## Vendored browser assets

| Component | Version | License | Upstream |
|---|---:|---|---|
| React | 18.3.1 | MIT | <https://github.com/facebook/react> |
| React DOM | 18.3.1 | MIT | <https://github.com/facebook/react> |
| Babel Standalone | 7.29.0 | MIT | <https://github.com/babel/babel> |

The minified files are under `src/mcp_cad_copilot/web/vendor/`. Preserve the
upstream copyright and license notices when redistributing them.

## Vendored fonts

Geist, Instrument Serif, and JetBrains Mono are redistributed under the SIL Open
Font License 1.1. File-level details and upstream locations are recorded in
`src/mcp_cad_copilot/web/vendor/fonts/LICENSES.md`.

## Python dependencies

Python dependency versions are pinned in `uv.lock`. Important direct runtime
dependencies include FastMCP/MCP, pywin32 on Windows, and Pillow. Optional
desktop-copilot and packaging dependencies are declared in `pyproject.toml`.
Their licenses remain governed by their respective upstream projects.

## Proprietary SDK boundary

The C# add-in references SOLIDWORKS interop assemblies supplied by a licensed
SOLIDWORKS installation. Those assemblies, SOLIDWORKS itself, and vendor sample
assets are not part of this repository and are not licensed by this project.
