"""Open-resource standard-part lookup — abstracted intent -> ranked candidates.

Advisory / non-geometry helper for the open-resource reuse lane
(``docs/OPEN_RESOURCE_LANE.md``). PURE: no SolidWorks import, no network. v1 is
**deep-link** mode — it resolves an abstracted text intent into standard-part
candidates plus a per-resource pre-filled catalog SEARCH URL. The designer
downloads the file onto their OWN machine; the geometry-side tools (insert/mate,
``list_dimensions``/``modify_dimension``, and the macro lane) take it from there.

The default adapter uses deep links rather than claiming an official catalog API
integration. Availability, supported formats, and resource terms can change;
users must verify each resource before downloading or redistributing content.

Constraint #1: only ABSTRACTED text (type, standard, nominal size, material) is
ever turned into an outbound query — never the customer's geometry or a
proprietary profile. This module deals in part *identities* and *URLs*, never in
geometry files; nothing third-party is fetched, stored, or committed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import quote, quote_plus

# Resource hints used to construct advisory links. `native_vs_dumb` is a
# best-effort compatibility hint, not a guarantee about any particular file.
# Deep links
# (NOT API endpoints): `search_url` opens a search/landing page;
# `search_resolves_query` is True only where the query is VERIFIED to pre-fill the
# site search (else it's a best-effort landing the human searches from). `part_url`
# (if present) is a verified per-part-number product page — preferred when the
# caller knows the exact part number.
RESOURCES: dict[str, dict] = {
    "3dcontentcentral": {
        "label": "3D ContentCentral",
        # Verified: the site search is Search.aspx?arg=<keywords> ('+' for spaces).
        "search_url": "https://www.3dcontentcentral.com/Search.aspx?arg={q}",
        "search_resolves_query": True,
        "native_vs_dumb": "mixed",  # native for SW-authored supplier models; else dumb
        "formats": ["sldprt", "sldasm", "step", "iges", "parasolid"],
        "license_class": "verify the resource's current terms before use or redistribution",
    },
    "mcmaster": {
        "label": "McMaster-Carr",
        # No free-text search GET (JS app) — land on the home page; but a known
        # part number resolves to a real product page (CAD downloadable).
        "search_url": "https://www.mcmaster.com/",
        "search_resolves_query": False,
        "part_url": "https://www.mcmaster.com/{pn}/",
        "native_vs_dumb": "dumb",  # inserts as imported solid in practice
        "formats": ["step", "sldprt", "parasolid", "dwg"],
        "license_class": "verify the resource's current terms before use or redistribution",
    },
    "traceparts": {
        "label": "TraceParts",
        # SPA — the KeyWords param is best-effort (unverified); the human searches
        # on the page regardless.
        "search_url": "https://www.traceparts.com/en/search?KeyWords={q}",
        "search_resolves_query": False,
        "native_vs_dumb": "dumb",  # design tree deliberately stripped
        "formats": ["sldprt", "step", "iges", "parasolid", "dwg", "stl"],
        "license_class": "verify the resource's current terms before use or redistribution",
    },
}

_DEFAULT_RESOURCES = ["3dcontentcentral", "mcmaster", "traceparts"]

# Recommendations for the insert-vs-macro decision tree (docs/OPEN_RESOURCE_LANE.md §3d).
REC_INSERT = "insert"                                  # no edit needed → just place + mate
REC_INSERT_THEN_EDIT = "insert_then_edit_dims"         # native parametric → modify_dimension
REC_INSERT_ELSE_MACRO = "insert_then_edit_if_native_else_macro"  # mixed → try, fall back
REC_MACRO_FOR_EDITS = "insert_then_macro_for_edits"    # dumb solid + edits needed → macro lane


@dataclass
class PartCandidate:
    """One ranked standard-part candidate from one resource (a deep-link + verdict)."""

    resource: str
    title: str
    deep_link: str
    native_vs_dumb: str
    license_class: str
    formats: list[str]
    fit_verdict: str
    fit_score: int                       # 0-10, higher = better fit for this request
    recommendation: str
    standard: str | None = None
    part_number: str | None = None
    nominal: dict = field(default_factory=dict)
    deep_link_note: str = ""

    def to_dict(self) -> dict:
        return {
            "resource": self.resource,
            "title": self.title,
            "standard": self.standard,
            "part_number": self.part_number,
            "nominal": self.nominal,
            "formats": self.formats,
            "native_vs_dumb": self.native_vs_dumb,
            "license_class": self.license_class,
            "deep_link": self.deep_link,
            "deep_link_note": self.deep_link_note,
            "fit_verdict": self.fit_verdict,
            "fit_score": self.fit_score,
            "recommendation": self.recommendation,
        }


def build_query(spec: dict) -> str:
    """Compose an abstracted search string from a structured spec.

    Only generic engineering fields are used — type, standard, size, material —
    so the outbound query carries no customer-proprietary geometry (constraint #1).
    An explicit ``spec["query"]`` overrides the composition. All fields are
    coerced to str so a numeric value (e.g. ``query=6204``) can't raise.
    """
    explicit = str(spec.get("query") or "").strip()
    if explicit:
        return explicit
    parts = [str(spec.get(k) or "").strip() for k in ("type", "standard", "size", "material")]
    return " ".join(p for p in parts if p).strip()


def _deep_link(resource: str, query: str, part_number: str | None) -> tuple[str, str]:
    """Return ``(url, note)`` for a candidate.

    Prefer a verified per-part-number product page when the caller knows the part
    number; else the resource's search page — flagged as a real query-resolving
    search or a best-effort landing the human searches from.
    """
    info = RESOURCES[resource]
    if part_number and info.get("part_url"):
        url = info["part_url"].format(pn=quote(str(part_number), safe=""))
        return url, "Direct link to the part-number page; verify content and terms manually."
    tmpl = info["search_url"]
    url = tmpl.format(q=quote_plus(query or "")) if "{q}" in tmpl else tmpl
    if info.get("search_resolves_query"):
        note = "Site search URL; review and download manually."
    else:
        note = "Best-effort landing page; use the site's search and review manually."
    return url, note


def _recommendation(native_vs_dumb: str, needs_edit: bool) -> str:
    if not needs_edit:
        return REC_INSERT
    if native_vs_dumb == "native":
        return REC_INSERT_THEN_EDIT
    if native_vs_dumb == "mixed":
        return REC_INSERT_ELSE_MACRO
    return REC_MACRO_FOR_EDITS  # dumb


def _fit(resource: str, spec: dict, needs_edit: bool) -> tuple[int, str]:
    """Deterministic fit score (0-10) and a short advisory verdict.

    Rewards a named standard match and (when the designer needs to edit dims) a
    resource that can serve editable geometry; penalizes a dumb-only resource for
    an edit request (it will fall through to the macro lane)."""
    info = RESOURCES[resource]
    nvd = info["native_vs_dumb"]
    score = 5
    bits = []
    if spec.get("standard"):
        score += 2
        bits.append(f"standard specified: {spec['standard']}")
    else:
        bits.append("no standard specified")
    if needs_edit:
        if nvd == "native":
            score += 2
            bits.append("expected to be parametrically editable")
        elif nvd == "mixed":
            score += 1
            bits.append("editability varies; inspect the downloaded model")
        else:
            score -= 2
            bits.append("expected imported solid; inspect before editing")
    else:
        bits.append("insert only; no edits requested")
    score = max(0, min(10, score))
    return score, "; ".join(bits)


def search_candidates(
    spec: dict,
    resources: list[str] | None = None,
    top_n: int = 3,
    needs_edit: bool = False,
) -> dict:
    """Resolve an abstracted spec into ranked deep-link candidates across resources.

    Returns ``{"query", "needs_edit", "candidates": [..], "count", "note"}``.
    Pure + deterministic: same spec → same ranking. No network, no geometry.
    """
    if isinstance(resources, str):  # a bare string would iterate as characters
        resources = [resources]
    chosen = [r for r in (resources or _DEFAULT_RESOURCES) if r in RESOURCES]
    if not chosen:
        chosen = list(_DEFAULT_RESOURCES)
    query = build_query(spec)
    # Optional exact part number — echoed on every candidate, and (where the
    # resource has a part_url) turned into a precise product-page deep-link.
    part_number = str(spec.get("part_number") or "").strip() or None

    cands: list[PartCandidate] = []
    for r in chosen:
        info = RESOURCES[r]
        score, verdict = _fit(r, spec, needs_edit)
        deep_link, note = _deep_link(r, query, part_number)
        cands.append(
            PartCandidate(
                resource=r,
                title=f"{info['label']}: {query or '(no search term)'}",
                deep_link=deep_link,
                native_vs_dumb=info["native_vs_dumb"],
                license_class=info["license_class"],
                formats=list(info["formats"]),
                fit_verdict=verdict,
                fit_score=score,
                recommendation=_recommendation(info["native_vs_dumb"], needs_edit),
                standard=spec.get("standard") or None,
                part_number=part_number,  # echoed; enables the precise McMaster product-page link
                nominal=dict(spec.get("nominal", {})),  # echoed from the caller (model-supplied), not resolved here
                deep_link_note=note,
            )
        )

    # Stable rank: fit desc, then default-resource order (deterministic tie-break).
    order = {r: i for i, r in enumerate(_DEFAULT_RESOURCES)}
    cands.sort(key=lambda c: (-c.fit_score, order.get(c.resource, 99)))
    top = cands[: max(1, top_n)]

    return {
        "query": query,
        "needs_edit": needs_edit,
        "candidates": [c.to_dict() for c in top],
        "count": len(top),
        "note": (
            "Deep-link mode: review the external resource and download manually. "
            "Then insert and mate the model, inspect whether dimensions are "
            "editable, and verify the resource's current terms. This tool does "
            "not fetch files or perform a live catalog search."
        ),
    }
