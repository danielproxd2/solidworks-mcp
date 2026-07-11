# Third-party notices

This repository includes or depends on third-party software. This notice is a
practical inventory, not legal advice. Verify the dependency lockfile and each
upstream license before a public release.

## Python dependencies

Python dependency versions are pinned in `uv.lock`. Important direct runtime
dependencies include FastMCP/MCP, pywin32 on Windows, and Pillow. Their licenses
remain governed by their respective upstream projects.

## Proprietary SDK boundary

The C# add-in references SOLIDWORKS interop assemblies supplied by a licensed
SOLIDWORKS installation. Those assemblies, SOLIDWORKS itself, and vendor sample
assets are not part of this repository and are not licensed by this project.
