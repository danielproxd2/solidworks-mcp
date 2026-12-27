# Changelog

## Unreleased

Compared with the July 2026 version (`da8830b`).

### Renamed

- MCP_CAD is now **solidworks-harness**. The command, environment variables, Python package, add-in and generated files changed name. The old command, variables, part index, audit log and add-in still work and are deprecated. See [Upgrading from MCP_CAD](docs/DEPLOYMENT.md#upgrading-from-mcp_cad).

### Performance

One practice part, modelled from its 2D drawing by an AI agent, once with each version:

| | July version | This version | Change |
|---|---|---|---|
| Total time | 42.2 min | 12.7 min | −70% |
| Model cost | $3.97 | $2.42 | −39% |
| Time in SOLIDWORKS | 23.8 min | 2.8 min | −88% |
| Failed SOLIDWORKS jobs | 8 of 16 | 0 of 5 | |

- The same build steps replayed on both versions took 441 s in SOLIDWORKS before and 62 s now, about 7 times faster.
- Most of that comes from fillets and chamfers picked by a selector: 54–66 s each before, 2–5 s now. A part with few of them will gain less.
- Four of the eight failed jobs came from test instructions that described options only this version has. Without them, the July version would be at about 39.6 min and $3.70, so the saving is about 68% of the time and 35% of the cost.
- This is one part and one run per version, not an average. Model: Claude Opus 5.6. SOLIDWORKS 2026 in a Windows virtual machine.

### Added

- Direct editing: `move_faces`, `delete_faces`, `move_body`, `combine_bodies`.
- `loft_sketches`, `create_spline`, `sheet_metal_base`, `sheet_metal_bend`, `list_materials`, `profile_properties`, `verify_assembly_report`.
- STEP import in `open_document`.
- Read-only and destructive annotations on every tool.
- A test suite that runs without SOLIDWORKS, in CI on Linux and Windows.

### Changed

- A call with an unknown or misspelled argument is now an error, and nothing runs. Before, the argument was ignored.
- `verify_build_report` with no expected value returns `ok: null` and `verdict: "NOT_CHECKED"` instead of `ok: true`. `verify_assembly_report` does the same for an empty assembly.
- The run limits documented in `.env.example` now exist: 120 model changes or 60 minutes without a verification, and 6 failed changes in a row.
- `verify_build_report` allows 0.5 mm or 0.1% of each size, whichever is larger, instead of 1%. Set `size_tolerance_mm` to change it. A failed report names the checks that failed.
- `verify_build_report` and `get_feature_inventory` list identical holes once, with `count` and `centers_mm`, and are much shorter on parts with many holes or fillets.
- `linear_pattern` takes "x", "y" or "z" as its direction.
- New warnings: `move_faces` when it leaves extra faces, a batch when a cut leaves separate bodies, `fillet` when the round runs on past the edges given, `open_document` when the file was already open.
- Fillets, chamfers, holes and bends of one kind are made in one operation.
- Default planes are found by their place in the feature tree, so they work in any SOLIDWORKS UI language.
- English material names are no longer translated. Use `list_materials` for the exact name.
- `mcp` is pinned below version 2.

### Fixed

- Exports and cuts that failed without reporting it.
- `hole_wizard` sizes and placement, `revolve_cut` angles, and sketch snapping.
- Reconnecting after a SOLIDWORKS restart.
- Batch rollback now keeps earlier work.
- Revolved cuts are included in the feature count.
- `verify_build_report` given only `expected_volume_mm3` ignored it and said no expected value was given. It now reports the comparison and explains why that is not a pass.
- The add-in's `save_as` returned the document's old name, and its bore list left out the feature that made each hole.
- The add-in's `fillet` and `chamfer` take any point on an edge, as documented, and `list_edges` gives arc midpoints that lie on the arc. Both were already so without the add-in.
- Patterns, mirrors and, in the add-in, lofts, sheet metal and direct edits are in the feature list and count.
- The hole list (`bores`) covers sheet metal, imported bodies and holes drawn in a base sketch, gives exact centers and depths, and no longer lists fillets and rounded corners as holes.
- A sketch on a sheet-metal face returned the name of a different sketch.
- Selector keys the add-in does not know no longer fail inside a batch.
- Patterns of a cut whose walls lie on another feature were refused, or worked only in one build order.
- The add-in measured some parts too large (12.64 mm for 12 mm), could stop on a SOLIDWORKS dialog when opening a file, did not name edges a fillet or chamfer skipped, and failed when a cut found no material on its side instead of cutting the other way.
- Identical holes could be listed apart, one without its chamfer, when a position fell on a rounding edge.
- The server reports its own version instead of the MCP library's.

### Documentation

- Worked examples and part-specific advice were removed from the guides and the tool reference. The README keeps two examples: a CADGenBench part and a Boeing 747-400.
- The README, security policy and setup guide were rewritten to say what the server does and does not do. In particular, approval of changes is up to the MCP client, and the client may send results and images to its model provider.
- The tool reference covers every tool.
- `docs/MACRO_TEMPLATES.md` is now `docs/MACRO_GUIDE.md`, with general rules instead of one ready-made macro.

### Removed

- `clarify_autoparts_intent`, which only looked up Spanish terms.

The C# add-in has matching source changes. It was run in SOLIDWORKS 2026 on benchmark parts, which came out the same as without it; assemblies were not tested.
