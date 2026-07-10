# OPEN_RESOURCE_LANE.md — open-resource part search & reuse (proposal)

> **Status:** v1 deep-link slice SHIPPED. This is the "standard-part catalog" lane
> that `AUTOMATION_LANE.md` §8 explicitly deferred ("no external catalog fetch in
> this lane — that's a separate proposal"). Scoped 2026-06-17 off a web-research
> pass over the three named catalogs (3D ContentCentral, McMaster-Carr,
> TraceParts), then built: the new advisory tool **`search_part_catalog`** (folds
> search + judge) + the pure `catalog.py` adapter, deep-link mode, 11 tests green.
> Integrate / edit / replicate are **reuse recipes** over tools that already ship
> (no new surface). API mode (customer-keyed) is deferred behind the §4 founder
> decisions. Read before extending the lane.

The copilot finds an existing standard part from an online CAD resource, judges
its fit, brings it onto the customer's machine, inserts + mates it into the
active ensamble, edits its dimensions when the part is native-parametric, and —
when it can't be edited or inserted cleanly — regenerates a parametric
equivalent via the (founder-approved) macro lane. Reuse-first, edit-first: this
is the "¿ya hicimos / ya existe algo así?" instinct extended past the local
library to the open catalogs.

---

## 1. The hard scoping finding (why the obvious design is wrong)

The naive design — "call a catalog search API, download the best hit headlessly,
insert it" — **is not buildable cleanly against any of the three resources.**
Research verdicts (full sources in the run journal):

| Resource | Programmatic search+download? | License / blockers | Native `.sldprt`? |
|---|---|---|---|
| **3D ContentCentral** (Dassault) | ❌ No consumer API. Only a *supplier-publishing* API. Web UI is login-walled. | ToU text unreadable; redistribution almost certainly prohibited. | Mixed — native only for SW-authored supplier models; otherwise dumb. |
| **McMaster-Carr** | ⚠️ API is **part-number lookup only** (no free-text search), behind an **approved-customer TLS cert** (no self-serve). | ToU text unreadable → legal review mandatory; community treats downloads as own-use-only. | Practically **dumb solid** (features lost on insert). |
| **TraceParts** | ⚠️ Real v2 REST API, but **partner-keyed** (days to provision, commercial), **redistribution prohibited** without written consent, and **mandatory per-download PII** (name/email/company/country → TraceParts). No confirmed free-text search endpoint. | Partner agreement + PII disclosure required. | **Dumb solid** — design tree deliberately stripped. |

Three conclusions that reshape the build:

1. **No headless catalog download as a default.** Scraping the authenticated UIs
   violates ToS/robots and the on-prem trust model — a hard no. The only
   constraint-clean, zero-negotiation path is **deep-link "launch & guide":** the
   copilot resolves the intent to a standard-part identity + a pre-filled catalog
   search URL, the **human** downloads onto their own machine, and the copilot
   integrates the *local* file. The customer fetches their own geometry for their
   own design — we never relay or redistribute it (sidesteps every redistribution
   clause and keeps constraint #1 intact).
2. **Catalog `.sldprt` is dumb in practice.** McMaster/TraceParts SLDPRTs insert as
   imported solids with no editable feature tree. So "edit dimensions if native"
   is the *lucky* case; the **macro-replicate lane is the workhorse** for any
   dimensional customization — not a rare fallback.
3. **Search & judge are advisory, non-geometry tools.** They touch no SolidWorks
   geometry — they resolve text intent, build URLs, and (optionally) HTTP-call a
   customer-keyed catalog. Per `CLAUDE.md`, advisory/non-geometry tools
   (`clarify_autoparts_intent`, `list_capabilities`…) **live only in `server.py`
   and skip the Protocol/mock/COM legs.** So search/judge do **not** go on the
   `SolidWorksClient` Protocol.

---

## 2. The five capabilities → what's actually new

The goal lists five capabilities "each one tool (Protocol → mock → COM)." Mapped
against the repo, **three already exist** and only the first is genuinely new
surface:

| # | Capability | Build status |
|---|---|---|
| 1 | **Search** open resources from abstracted text intent → ranked candidates + metadata | **NEW** — advisory tool + a `catalog.py` adapter (no Protocol/COM). |
| 2 | **Judge fit** (spec match? standard? parametric vs dumb? license?) | **NEW**, but folds into the search output (one verdict per candidate). |
| 3 | **Integrate** (insert + mate into the active ensamble) | **REUSE** `open_document`/`insert_component` + `place_and_mate`/`stack_components`. |
| 4 | **Edit feature map** (native → `list_dimensions` → `modify_dimension`) | **REUSE** `list_dimensions`/`modify_dimension`. |
| 5 | **Replicate via macro** when not insertable/editable | **REUSE** `record_macro_job`/`run_macro_job`. |

Net new always-on tool surface: **one advisory tool** (`search_part_catalog`,
folding search + judge) plus, if needed, one thin classifier (`assess_sourced_part`,
reusing existing reads). That keeps the always-on tool-description budget
(`tests/test_context_budget.py`) essentially flat — the same discipline
`AUTOMATION_LANE.md` used to fold five tiers behind one record/run pair.

---

## 3. The four scope questions, answered

**(a) Which resource + API vs scrape.**
Primary = **deep-link / "launch & guide", resource-agnostic** (works for all
three, needs no key, no legal negotiation, no PII). Optional **API mode** is
**per-resource and customer-keyed**: a customer who already holds a TraceParts
partner key or a McMaster approved-customer cert may opt in via customer-controlled
config; we ship the adapter, the customer supplies the credential and accepts that
resource's obligations. **Never scrape.**

**(b) Shippable licenses.**
The frame is **"we never redistribute; the customer fetches for their own design."**
End-user download for own use is permitted by all three; redistribution by us is
prohibited by all three — so we don't redistribute. **No third-party geometry is
committed to the repo or bundled in the exe** (`.sldprt`/`.step`/… already
gitignored; tests use synthetic fixtures). API mode for McMaster/3DCC is gated on
a **human legal review of the actual ToU** (their terms text was unreadable in
research) and, for TraceParts, a written partner agreement + a per-download PII
disclosure.

**(c) Where downloads land.**
Three-stage **inbox → library → assembly.** The human's download lands in a
customer-configured **inbox** folder; the copilot indexes it into the **part
library** via `build_part_index` (so the *next* request for the same part is a
`query_part_library` reuse hit, closing the reuse-first loop); insertion into the
active **assembly** happens only on approval.

**(d) Insert-vs-macro policy (decision tree).**
```
downloaded part on host
├─ native parametric .sldprt? (feature tree + editable dims present)
│    └─ YES → insert + mate; edits via list_dimensions → modify_dimension
├─ dumb solid (imported .sldprt / STEP / Parasolid)?
│    ├─ needs only placement / interference / reference → insert + mate as-is
│    └─ needs dimensional change → OFFER macro-replicate (regenerate parametric eq.)
└─ not insertable (format/license blocked, or no acceptable candidate)
     └─ macro-replicate from the abstracted spec (record_macro_job → run_macro_job)
```
Classification (native vs dumb) reuses existing reads: open the file, check for an
editable feature tree / non-empty `list_dimensions`.

---

## 4. Constraint compliance & tradeoffs to surface

| Constraint | How the lane holds it |
|---|---|
| **#1 Geometry on host** | Search transmits **only abstracted text** — standard name, nominal size, thread spec, type — **never** the customer's geometry or the active file's proprietary dims. Downloaded geometry is inbound, customer-fetched, stays local. Nothing third-party committed/bundled. **Guardrail:** the search tool takes *structured generic params*, not a geometry dump. |
| **#2 Constrained surface** | Search/judge are deterministic intent-resolution; no arbitrary API. Macro-replicate uses the existing founder-approved macro lane (which already, deliberately, crosses #2). |
| **#3 Human-in-the-loop** | Candidate selection + deep-link download is a human act; insertion and macro runs keep their existing approval gates. |
| **#4 Credentials sacred** | Any resource API key lives in customer-controlled config, never logged/telemetered/committed. |
| **#5 No telemetry** | Default deep-link mode sends no PII from us. **Tradeoff to surface:** TraceParts API mode *forces* per-download PII to TraceParts — opt-in only, with a customer-visible disclosure. |

**Decisions for the founder (don't guess these):**
- API mode for McMaster/3DCC needs a **human legal review** of their ToU before we
  ship it — deep-link mode does not. OK to ship deep-link-only first?
- TraceParts API mode requires a **partner agreement + PII disclosure**. Pursue, or
  leave TraceParts as deep-link-only?
- Confirm the **folded shape** (1 advisory tool + reuse) over "5 new tools" — it's
  the budget-correct shape but differs from the goal's literal framing.

---

## 5. Build sequence (one tool end-to-end)

1. **`catalog.py`** — dependency-free adapter: intent → standard-part identity +
   ranked candidates (offline knowledge: DIN/ISO/SAE part identities + nominal
   dims) + per-resource deep-link URL builder + a pluggable API-client seam
   (customer-keyed, off by default). Unit-tested with **no** network, no SW import
   (mirror `batch_ir.py` discipline).
2. **`search_part_catalog`** advisory tool in `server.py` (folds search + judge):
   `(spec, resources, top_n, needs_edit)` → ranked candidates, each
   `{resource, title, standard, part_number, nominal, formats, native_vs_dumb,
   license_class, deep_link, deep_link_note, fit_verdict, fit_score,
   recommendation}`. Outbound = abstracted text only (the tool itself makes no
   network call — it returns URL strings; egress happens only when the human
   clicks the deep-link).
3. **`assess_sourced_part(path)`** (advisory) — classify a downloaded file
   native-vs-dumb by reusing open + `list_dimensions`/feature reads; emit the
   insert-vs-macro recommendation. (Or fold into the integrate recipe.)
4. **Integrate / edit / replicate are recipes, not new tools** — document the
   reuse of `insert_component`+`place_and_mate`/`stack_components`,
   `list_dimensions`+`modify_dimension`, and `record_macro_job`+`run_macro_job`.
5. **Library landing** reuses `build_part_index` on the inbox folder so the second
   fetch is a `query_part_library` hit.

## 6. v1 "done" looks like

A junior says *"necesito una tuerca M8 DIN 934 en acero inoxidable para este
ensamble."* The copilot returns 2–3 ranked candidates with the standard, nominal
dims, format, license note, and a deep link; flags that the catalog `.sldprt` will
be a dumb solid. The designer downloads it; the copilot indexes it into the
library, inserts and mates it into the active ensamble, and — because the designer
then asks to bump it to M10 — offers to regenerate a parametric equivalent via the
macro lane. No customer geometry left the machine; no third-party file entered the
repo; every catalog query carried only abstracted text.
