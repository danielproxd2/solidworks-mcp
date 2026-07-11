# External CAD catalog integration design

> **Status:** The deep-link advisory slice is implemented through
> `search_part_catalog` and the dependency-free `catalog.py` adapter. The tool
> returns candidate metadata and catalog search URLs; it does not download files
> or call a catalog API. Integration, inspection, editing, and assembly placement
> reuse existing MCP tools.

## 1. Scope

This workflow helps a user locate a standard part in an external CAD catalog, then
work with a file the user has downloaded locally. It separates four concerns:

1. resolve a structured part specification into one generated resource entry per
   configured catalog;
2. present a deep link and metadata for human review;
3. inspect the locally downloaded file;
4. insert, mate, index, or modify it using existing tools.

The default implementation is advisory. `search_part_catalog` produces URLs and
heuristic fields from structured generic parameters and does not access SOLIDWORKS
geometry, query a live catalog, or perform a network request itself. Its entries are
not live search results and do not prove that a matching part exists.

## 2. Implemented and reused capabilities

| Capability | Implementation |
|---|---|
| Candidate search and fit hints | `search_part_catalog` + `catalog.py` |
| Catalog download | User follows the returned deep link; not automated |
| Local inspection | Existing document, feature, and dimension reads |
| Assembly integration | `insert_component`, `place_and_mate`, `stack_components` |
| Native feature editing | `list_dimensions`, `modify_dimension` |
| Local reuse index | `build_part_index`, `query_part_library` |
| Parametric recreation | Optional `record_macro_job` / `run_macro_job`; arbitrary VBA risks apply |

`search_part_catalog` is an advisory server tool rather than a
`SolidWorksClient` protocol method because it does not operate on a SOLIDWORKS
document.

## 3. Deep-link workflow

```text
structured standard-part request
  -> search_part_catalog
  -> ranked metadata + catalog deep links
  -> user reviews third-party source and downloads a file
  -> inspect local file
  -> index, insert, mate, or edit with existing tools
```

Downloaded CAD files vary. A native `.sldprt` may contain editable dimensions and
features, while an imported or translated file may expose only a solid body. The
format alone does not prove editability. Open the file and inspect its feature tree
and dimensions before choosing an editing workflow.

Suggested decision path:

```text
local downloaded file
├─ editable native features and dimensions available
│  └─ insert and mate; use list_dimensions -> modify_dimension when needed
├─ imported or non-parametric solid
│  ├─ placement/reference use only -> insert and mate as-is
│  └─ dimensional change required -> remodel with deterministic tools, or consider
│     reviewed VBA only when its risk is acceptable
└─ unsupported or unsuitable file
   └─ choose another candidate or create a new local model
```

## 4. Third-party terms and data handling

Catalog availability, authentication requirements, permitted uses, download terms,
and data collection can change independently of this project. This repository does
not make a legal conclusion about any catalog or downloaded model.

Before adding automated API access or distributing third-party geometry:

- review the current terms and developer documentation for the specific catalog;
- confirm that the intended search, download, storage, modification, and
  redistribution behavior is permitted;
- identify credentials and account requirements;
- identify data sent to the provider, including any required user or organization
  fields;
- document consent and configuration behavior;
- keep third-party CAD fixtures out of the repository unless their license clearly
  permits redistribution.

The currently implemented deep-link mode avoids storing catalog credentials in this
project and leaves the download interaction to the user. It does **not** by itself
establish that a download, modification, or later redistribution is permitted.

No provider-specific API mode should be described as supported until it has current
terms review, documented credential handling, implementation tests, and an explicit
data-flow description.

## 5. Local file organization

A practical local workflow uses three stages:

- **Inbox:** user-selected location for newly downloaded files.
- **Library:** a curated local folder indexed with `build_part_index`.
- **Assembly:** insertion into the active assembly after the file is inspected.

The index database is local to the indexed folder. See `docs/TOOLS.md` for its
current fields, limits, and document-opening behavior.

## 6. Extension sequence

1. Keep `catalog.py` dependency-free and cover URL generation and ranking with
   offline unit tests.
2. Keep `search_part_catalog` schemas synchronized with the live MCP tool.
3. Add local-file assessment by composing existing reads rather than inferring
   editability from extension alone.
4. Reuse assembly, dimension, and library tools rather than duplicating them.
5. If a provider API is added, isolate it behind an adapter and test it separately
   from SOLIDWORKS automation.

## 7. Known limits

- Generated metadata and fit scores are advisory and require user verification;
  they are not based on live catalog inventory.
- A deep link may change or require authentication.
- Catalog models may lack editable feature history even when delivered as
  `.sldprt`.
- The current advisory tool does not verify availability, live pricing, licensing,
  or the contents of a downloaded file. Its current `license_class` strings are
  hard-coded implementation hints and must not be treated as legal conclusions.
- Arbitrary VBA is not a safety fallback. Use deterministic modeling tools when
  possible, and apply the warnings in `docs/AUTOMATION_LANE.md` if VBA is used.
