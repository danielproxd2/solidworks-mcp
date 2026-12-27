"""Drawing-spec and feature-plan helpers for PDF-driven part builds.

This module is deliberately local and dependency-free. The LLM still reads
rendered PDF pixels; this layer captures that reading in a structured,
auditable form before any SolidWorks mutation happens.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


from solidworks_harness.verification import (
    _as_axis_vector,
    _axes_parallel,
    _built_dia_depth,
    _feat_field,
    _looks_like_section_view,
    _pop_close,
    compare_scalar,
    cylindrical_face_diameters,
    through_from_faces,
)


DIMENSION_STATUSES = {"grounded", "derived", "assumed", "missing"}
SUPPORTED_ARCHETYPES = {
    "axisymmetric_revolved",
    "extruded_closed_profile",
    "plate_hole_pattern",
    "custom",
}
# Internal (typically dashed-line) features whose presence the verifier reconciles
# against the built feature tree. Geometry stays on-host; nothing here is sent anywhere.
INTERNAL_FEATURE_TYPES = {
    "through_hole",
    "blind_hole",
    "counterbore",
    "countersink",
    "groove",
    "thread",
    # A cut whose characteristic dimension is a RADIUS, not a bore diameter — e.g.
    # an arc swept along an axis (a scooped channel / fillet-radius cut). It exposes
    # no D1/D2 diameter+depth pair; it is verified by a matching cylindrical face of
    # that radius. Carries `radius_mm` instead of `diameter_mm`.
    "radius_cut",
}
# Types keyed off a radius callout rather than a bore diameter.
_RADIUS_FEATURE_TYPES = {"radius_cut"}
_INTERNAL_AXES = {"X", "Y", "Z"}


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_text(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None")
    return value.strip()


def _optional_string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings or None")
    out: list[str] = []
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name}[{i}] must be a non-empty string")
        out.append(item.strip())
    return out


def _confidence(value: Any, field_name: str = "confidence") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an int 0..10 or None")
    if not 0 <= value <= 10:
        raise ValueError(f"{field_name} must be in range 0..10")
    return value


def _number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    return float(value)


def _normalize_key(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


@dataclass
class SourceReference:
    pdf_path: str = ""
    page_number: int | None = None
    crop_pdf_pts: list[float] | None = None
    render_path: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SourceReference":
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("source must be a dict or None")

        page_number = data.get("page_number")
        if page_number is not None:
            if isinstance(page_number, bool) or not isinstance(page_number, int):
                raise ValueError("source.page_number must be an int or None")
            if page_number < 1:
                raise ValueError("source.page_number must be >= 1")

        crop = data.get("crop_pdf_pts")
        crop_out = None
        if crop is not None:
            if not isinstance(crop, list) or len(crop) != 4:
                raise ValueError("source.crop_pdf_pts must be [x0, y0, x1, y1]")
            crop_out = [_number(v, f"source.crop_pdf_pts[{i}]") for i, v in enumerate(crop)]

        return cls(
            pdf_path=_optional_text(data.get("pdf_path"), "source.pdf_path"),
            page_number=page_number,
            crop_pdf_pts=crop_out,
            render_path=_optional_text(data.get("render_path"), "source.render_path"),
            note=_optional_text(data.get("note"), "source.note"),
        )


@dataclass
class DimensionSpec:
    name: str
    value: float | None = None
    units: str = "mm"
    status: str = "grounded"
    source: str = ""
    tolerance: float | None = None
    confidence: int | None = None
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DimensionSpec":
        if not isinstance(data, dict):
            raise ValueError("each dimension must be a dict")
        name = _require_text(data.get("name"), "dimension.name")
        status = _require_text(data.get("status", "grounded"), f"dimension {name}.status").lower()
        if status not in DIMENSION_STATUSES:
            raise ValueError(
                f"dimension {name}.status must be one of {sorted(DIMENSION_STATUSES)}"
            )

        raw_value = data.get("value", data.get("value_mm"))
        value = None if raw_value is None else _number(raw_value, f"dimension {name}.value")
        if status != "missing" and value is None:
            raise ValueError(f"dimension {name} needs a numeric value unless status='missing'")

        raw_tol = data.get("tolerance", data.get("tolerance_mm"))
        tolerance = None if raw_tol is None else _number(raw_tol, f"dimension {name}.tolerance")

        return cls(
            name=name,
            value=value,
            units=_optional_text(data.get("units", "mm"), f"dimension {name}.units") or "mm",
            status=status,
            source=_optional_text(data.get("source"), f"dimension {name}.source"),
            tolerance=tolerance,
            confidence=_confidence(data.get("confidence"), f"dimension {name}.confidence"),
            note=_optional_text(data.get("note"), f"dimension {name}.note"),
        )


@dataclass
class FeatureSpec:
    kind: str
    label: str = ""
    tool: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    source_dimensions: list[str] = field(default_factory=list)
    confidence: int | None = None
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FeatureSpec":
        if not isinstance(data, dict):
            raise ValueError("each feature must be a dict")
        kind = _require_text(data.get("kind", data.get("type", "")), "feature.kind")
        params = data.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError(f"feature {kind}.params must be a dict")
        return cls(
            kind=kind,
            label=_optional_text(data.get("label"), f"feature {kind}.label"),
            tool=_optional_text(data.get("tool"), f"feature {kind}.tool"),
            params=dict(params),
            source_dimensions=_optional_string_list(
                data.get("source_dimensions"), f"feature {kind}.source_dimensions"
            ),
            confidence=_confidence(data.get("confidence"), f"feature {kind}.confidence"),
            note=_optional_text(data.get("note"), f"feature {kind}.note"),
        )


@dataclass
class InternalFeatureSpec:
    """One internal feature read from the drawing (usually a dashed-line bore,
    counterbore, groove or thread). The verifier reconciles each of these against
    the built feature tree to catch silent drops / wrong dimensions."""

    type: str
    diameter_mm: float | None = None
    radius_mm: float | None = None  # for radius_cut: the cut/arc radius
    depth_mm: float | None = None
    axis: str | None = None
    position_mm: list[float] | None = None
    status: str = "grounded"
    confidence: int | None = None
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InternalFeatureSpec":
        if not isinstance(data, dict):
            raise ValueError("each internal feature must be a dict")
        ftype = _require_text(data.get("type"), "internal_feature.type").lower()
        if ftype not in INTERNAL_FEATURE_TYPES:
            raise ValueError(
                f"internal_feature.type must be one of {sorted(INTERNAL_FEATURE_TYPES)}"
            )
        status = _require_text(
            data.get("status", "grounded"), f"internal_feature {ftype}.status"
        ).lower()
        if status not in DIMENSION_STATUSES:
            raise ValueError(
                f"internal_feature {ftype}.status must be one of {sorted(DIMENSION_STATUSES)}"
            )

        raw_dia = data.get("diameter_mm")
        diameter_mm = None if raw_dia is None else _number(raw_dia, f"internal_feature {ftype}.diameter_mm")
        if diameter_mm is not None and diameter_mm <= 0:
            raise ValueError(f"internal_feature {ftype}.diameter_mm must be > 0")

        raw_radius = data.get("radius_mm")
        radius_mm = None if raw_radius is None else _number(raw_radius, f"internal_feature {ftype}.radius_mm")
        if radius_mm is not None and radius_mm <= 0:
            raise ValueError(f"internal_feature {ftype}.radius_mm must be > 0")

        # radius_cut is keyed off radius_mm; every other type off diameter_mm.
        if status != "missing":
            if ftype in _RADIUS_FEATURE_TYPES and radius_mm is None:
                raise ValueError(
                    f"internal_feature {ftype} needs radius_mm unless status='missing'"
                )
            if ftype not in _RADIUS_FEATURE_TYPES and diameter_mm is None:
                raise ValueError(
                    f"internal_feature {ftype} needs diameter_mm unless status='missing'"
                )

        raw_depth = data.get("depth_mm")
        depth_mm = None if raw_depth is None else _number(raw_depth, f"internal_feature {ftype}.depth_mm")
        if depth_mm is not None and depth_mm <= 0:
            raise ValueError(f"internal_feature {ftype}.depth_mm must be > 0")

        axis = data.get("axis")
        if axis is not None:
            axis = _require_text(axis, f"internal_feature {ftype}.axis").upper()
            if axis not in _INTERNAL_AXES:
                raise ValueError(
                    f"internal_feature {ftype}.axis must be one of {sorted(_INTERNAL_AXES)} or None"
                )

        position = data.get("position_mm")
        position_mm = None
        if position is not None:
            if not isinstance(position, list) or len(position) != 3:
                raise ValueError(f"internal_feature {ftype}.position_mm must be [x, y, z] or None")
            position_mm = [
                _number(v, f"internal_feature {ftype}.position_mm[{i}]")
                for i, v in enumerate(position)
            ]

        return cls(
            type=ftype,
            diameter_mm=diameter_mm,
            radius_mm=radius_mm,
            depth_mm=depth_mm,
            axis=axis,
            position_mm=position_mm,
            status=status,
            confidence=_confidence(data.get("confidence"), f"internal_feature {ftype}.confidence"),
            note=_optional_text(data.get("note"), f"internal_feature {ftype}.note"),
        )


@dataclass
class DrawingSpec:
    drawing_spec_id: str
    interpretation: str
    archetype: str
    source: SourceReference = field(default_factory=SourceReference)
    dimensions: list[DimensionSpec] = field(default_factory=list)
    features: list[FeatureSpec] = field(default_factory=list)
    internal_features: list[InternalFeatureSpec] = field(default_factory=list)
    views: list[dict[str, Any]] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    missing_dimensions: list[str] = field(default_factory=list)
    confidence: int | None = None
    notes: str = ""

    @classmethod
    def from_payload(
        cls,
        *,
        drawing_spec_id: str,
        source: dict[str, Any] | None,
        interpretation: str,
        archetype: str,
        dimensions: list[dict[str, Any]] | None,
        features: list[dict[str, Any]] | None,
        internal_features: list[dict[str, Any]] | None = None,
        views: list[dict[str, Any]] | None = None,
        assumptions: list[str] | None = None,
        missing_dimensions: list[str] | None = None,
        confidence: int | None = None,
        notes: str | None = None,
    ) -> "DrawingSpec":
        archetype_clean = _require_text(archetype, "archetype").lower()
        if archetype_clean not in SUPPORTED_ARCHETYPES:
            raise ValueError(f"archetype must be one of {sorted(SUPPORTED_ARCHETYPES)}")
        if views is None:
            views = []
        if not isinstance(views, list):
            raise ValueError("views must be a list of dicts or None")
        for i, view in enumerate(views):
            if not isinstance(view, dict):
                raise ValueError(f"views[{i}] must be a dict")
        return cls(
            drawing_spec_id=_require_text(drawing_spec_id, "drawing_spec_id"),
            interpretation=_require_text(interpretation, "interpretation"),
            archetype=archetype_clean,
            source=SourceReference.from_dict(source),
            dimensions=[DimensionSpec.from_dict(d) for d in (dimensions or [])],
            features=[FeatureSpec.from_dict(f) for f in (features or [])],
            internal_features=[
                InternalFeatureSpec.from_dict(f) for f in (internal_features or [])
            ],
            views=[dict(v) for v in views],
            assumptions=_optional_string_list(assumptions, "assumptions"),
            missing_dimensions=_optional_string_list(
                missing_dimensions, "missing_dimensions"
            ),
            confidence=_confidence(confidence),
            notes=_optional_text(notes, "notes"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def dimension_lookup(self) -> dict[str, DimensionSpec]:
        out: dict[str, DimensionSpec] = {}
        for dim in self.dimensions:
            out[_normalize_key(dim.name)] = dim
        return out

    def warnings(self) -> list[str]:
        warnings: list[str] = []
        if not (self.source.pdf_path or self.source.render_path):
            warnings.append("No source PDF/render path recorded; report will be harder to audit.")
        if not self.dimensions:
            warnings.append("No dimensions recorded; feature plan cannot verify size.")
        if not self.features:
            warnings.append("No feature specs recorded; compiler will emit archetype defaults only.")
        if self.confidence is None:
            warnings.append("No global confidence recorded.")
        elif self.confidence < 6:
            warnings.append("Global confidence below 6; ask one focused question before full build.")

        assumed = [d.name for d in self.dimensions if d.status == "assumed"]
        if assumed:
            warnings.append(f"Assumed dimensions present: {', '.join(assumed)}.")
        missing = list(self.missing_dimensions)
        missing.extend(d.name for d in self.dimensions if d.status == "missing")
        if missing:
            warnings.append(f"Missing dimensions present: {', '.join(dict.fromkeys(missing))}.")
        if not any(d.status == "grounded" for d in self.dimensions):
            warnings.append("No grounded dimensions recorded from the drawing.")
        undiametered = [
            f.type
            for f in self.internal_features
            if f.diameter_mm is None and f.radius_mm is None
        ]
        if undiametered:
            warnings.append(
                "Internal features without a diameter (verifier will match by "
                f"presence only): {', '.join(undiametered)}."
            )
        # Section views are gospel for internal/bore dims (DESIGN_GUIDE.md). If
        # the spec carries internal features but no section view was recorded in
        # `views`, the dashed-line depths are unconfirmed — flag it before the build.
        buildable_internal = [f for f in self.internal_features if f.status != "missing"]
        if buildable_internal and not any(
            _looks_like_section_view(v) for v in self.views
        ):
            warnings.append(
                f"{len(buildable_internal)} internal feature(s) recorded but no "
                "section view captured in `views`. Section views are gospel for "
                "internal/bore dims (DESIGN_GUIDE.md) — record the SECTION A-A "
                "reading (or note its absence) before trusting dashed-line depths."
            )
        return warnings


@dataclass
class FeaturePlanStep:
    order: int
    action: str
    tool: str
    params: dict[str, Any] = field(default_factory=dict)
    source_feature: str = ""
    confidence: int | None = None
    mutates_model: bool = True
    note: str = ""


@dataclass
class FeaturePlan:
    feature_plan_id: str
    drawing_spec_id: str
    archetype: str
    steps: list[FeaturePlanStep]
    warnings: list[str] = field(default_factory=list)
    go_recommendation: str = "unrated"
    # Recorded internal features (dashed-line bores/grooves) the plan does NOT
    # appear to model. Non-empty means run_feature_plan should block: the dominant
    # silent-loss path is a recorded bore that compiles to zero build steps.
    unmodeled_internal_features: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def expected_size_from_spec(spec: DrawingSpec) -> list[float] | None:
    dims = spec.dimension_lookup()

    def first(*names: str) -> float | None:
        for name in names:
            dim = dims.get(_normalize_key(name))
            if dim and dim.value is not None and dim.status != "missing":
                return float(dim.value)
        return None

    x = first("bbox_x_mm", "overall_x_mm", "length_mm", "overall_length_mm")
    y = first("bbox_y_mm", "overall_y_mm", "width_mm", "overall_width_mm")
    z = first("bbox_z_mm", "overall_z_mm", "height_mm", "overall_height_mm")
    if x is not None and y is not None and z is not None:
        return [x, y, z]

    length = first("length_mm", "overall_length_mm")
    od = first("outer_diameter_mm", "diameter_mm", "max_diameter_mm")
    if spec.archetype == "axisymmetric_revolved" and length is not None and od is not None:
        return [length, od, od]

    return None


# --- Internal-feature reconciliation --------------------------------------------

# Which built feature-tree types can realize each recorded internal feature. Match
# on the locale-invariant Feature.type code (never the localized feature name).
_INTERNAL_TYPE_TO_BUILT: dict[str, set[str]] = {
    "through_hole": {"hole_wizard", "cut_extrude"},
    "blind_hole": {"hole_wizard", "cut_extrude"},
    "counterbore": {"hole_wizard"},
    "countersink": {"hole_wizard"},
    "groove": {"cut_revolve"},
    "thread": {"hole_wizard"},
    "radius_cut": {"cut_extrude", "cut_revolve"},
}
# Built types considered as match candidates from the feature tree.
_INTERNAL_CANDIDATE_BUILT = {"hole_wizard", "cut_extrude", "cut_revolve"}
# Built types that are unambiguously "a hole nobody asked for" when left unmatched.
_CLEARLY_INTERNAL_BUILT = {"hole_wizard"}


_CUT_PRODUCING_TOOLS = {
    "extrude_cut", "revolve_cut", "sweep_cut", "hole_wizard",
    "build_rectangular_pocket", "add_bolt_circle", "add_drill_pattern",
    "add_end_keyway", "build_plate_with_hole_pattern",
}


def _step_cut_coverage(step: Any) -> int:
    """How many recorded internal features a single plan step can realize. A plain
    cut counts 1; a multi-hole pattern composite counts the explicit hole count it
    carries, so the coverage gate doesn't over-block N dashed holes modeled by one
    composite step. Non-cut steps: 0.

    Each composite names that count differently — mirror the REAL signatures (server.py):
      build_plate_with_hole_pattern -> hole_positions_mm (list) | bolt_count (int)
      add_bolt_circle               -> hole_count (int)
      add_drill_pattern             -> positions_mm (list)
    A '<required>' sentinel or missing key falls back to 1 (safe over-block, never a
    silent under-count of distinct cuts)."""
    tool = getattr(step, "tool", None)
    if tool not in _CUT_PRODUCING_TOOLS:
        return 0
    params = getattr(step, "params", None) or {}
    if tool in ("add_bolt_circle", "add_drill_pattern", "build_plate_with_hole_pattern"):
        for count_key in ("hole_count", "bolt_count"):
            v = params.get(count_key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 1:
                return int(v)
        for pos_key in ("positions_mm", "hole_positions_mm"):
            pos = params.get(pos_key)
            if isinstance(pos, list) and pos:
                return len(pos)
        return 1
    return 1


def _match_spec_bore(
    bores: list[dict[str, Any]] | None,
    *,
    diameter_mm: float | None,
    axis: Any = None,
    position_mm: Any = None,
    dia_tol_mm: float = 0.2,
    dia_tol_pct: float = 2.0,
    consumed: set[int] | None = None,
    prefer_through: bool | None = None,
) -> tuple[dict[str, Any] | None, float | None]:
    """Pick the geometry bore (from enumerate_bores) that realises an expected hole
    spec, by Ø — then axis, then nearest PERPENDICULAR position. Returns
    (bore, perp_offset_mm) or (None, None).

    Position is matched perpendicular to the bore axis: where a hole sits ALONG its
    own axis is arbitrary (a through hole starts at either face), so only the
    cross-axis offset is meaningful. `consumed` (bore indices already claimed by
    earlier specs this reconcile) makes N same-Ø specs each claim one of N same-Ø
    bores instead of the 2nd..Nth reading as false MISSING; without positions the
    same-Ø bores are interchangeable, so the first unclaimed one is taken."""
    if not bores or diameter_mm is None:
        return None, None
    tol = max(dia_tol_mm, abs(float(diameter_mm)) * dia_tol_pct / 100.0)
    cands = [
        (i, b)
        for i, b in enumerate(bores)
        if b.get("diameter_mm") is not None
        and abs(float(b["diameter_mm"]) - float(diameter_mm)) <= tol
        and (consumed is None or i not in consumed)
    ]
    if axis is not None and _as_axis_vector(axis) is not None:
        cands = [(i, b) for i, b in cands if _axes_parallel(b.get("axis"), axis)]
    if not cands:
        return None, None
    pos = position_mm if (position_mm and len(position_mm) >= 3) else None
    if pos is None:
        # Without a position the same-Ø bores are interchangeable — prefer one
        # whose measured through-ness agrees with the spec so an arbitrary
        # pairing can't fabricate a through-vs-blind mismatch.
        pick = None
        if prefer_through is not None:
            pick = next(
                (
                    (i, b) for i, b in cands
                    if b.get("through") is not None
                    and bool(b["through"]) == prefer_through
                ),
                None,
            )
        i, b = pick if pick is not None else cands[0]
        if consumed is not None:
            consumed.add(i)
        return b, None
    best: tuple[int, dict[str, Any], float] | None = None
    for i, b in cands:
        c = b.get("center_mm")
        au = _as_axis_vector(b.get("axis")) or (0.0, 0.0, 1.0)
        if not c or len(c) < 3:
            continue
        d = (float(pos[0]) - c[0], float(pos[1]) - c[1], float(pos[2]) - c[2])
        along = d[0] * au[0] + d[1] * au[1] + d[2] * au[2]
        perp = (d[0] - along * au[0], d[1] - along * au[1], d[2] - along * au[2])
        dist = (perp[0] ** 2 + perp[1] ** 2 + perp[2] ** 2) ** 0.5
        if best is None or dist < best[2]:
            best = (i, b, dist)
    if best is None:
        return None, None
    if consumed is not None:
        consumed.add(best[0])
    return best[1], best[2]


def reconcile_internal_features(
    spec: DrawingSpec,
    built_features: list[Any],
    *,
    faces: list[Any] | None = None,
    body_box_mm: Any = None,
    bores: list[dict[str, Any]] | None = None,
    feature_details: dict[str, dict] | None = None,
    diameter_tolerance_pct: float = 2.0,
    diameter_tolerance_mm: float = 0.2,
    depth_tolerance_pct: float = 5.0,
    depth_tolerance_mm: float = 0.3,
    location_tolerance_mm: float = 0.5,
) -> dict[str, Any]:
    """Reconcile the spec's recorded internal features against the built model.

    Pure / dependency-free: `built_features` may be Feature dataclasses or plain
    {name, type, dimensions} dicts. Matches each recorded internal feature to a
    built feature by locale-invariant type code, then compares diameter/depth via
    `compare_scalar` where the built dims expose them. Returns a verdict dict that
    contributes to (but never blocks) the verify_build_report readout.

    `faces` (Phase B) is the list_faces output; when a built feature's dims lack a
    diameter (live hole-wizard dims come back empty), a matching cylindrical-face
    radius supplies the measured Ø ('source': 'geometry'). Each dia_check is tagged
    with its source ('feature' | 'geometry').

    `bores` (Phase E) is the enumerate_bores() geometry inventory. For hole specs it
    is the AUTHORITATIVE source: each through_hole/blind_hole is matched to a specific
    realised bore by Ø + axis + nearest perpendicular position, and through-vs-blind
    is read from THAT bore ('source': 'bore'). This is what feature-matching can't do
    — it resolves two same-Ø bores by position, sees a bore split across the feature
    tree, and finally lets `location` be CHECKED (perp offset vs the spec position)
    instead of the old hard-coded 'not verified'. A split (clevis/fork) bore is
    surfaced on the through_check. Falls back to through_from_faces -> describe ->
    honest None when no bore matches or `bores` is absent.

    Build fidelity only — proves the model realises the recorded spec, NOT that the
    spec matches the true drawing (a misread Ø is not catchable here)."""
    expected = list(spec.internal_features)
    # Consumable pool of cylindrical-face diameters (mm) for the geometry fallback.
    face_dias: list[float] = cylindrical_face_diameters(faces)
    # Normalise built features to (index, name, type, dims) of candidate types.
    pool: list[tuple[int, str, str, dict[str, Any]]] = []
    for i, f in enumerate(built_features or []):
        ftype = _feat_field(f, "type") or ""
        if ftype in _INTERNAL_CANDIDATE_BUILT:
            pool.append(
                (
                    i,
                    str(_feat_field(f, "name") or f"feature{i}"),
                    ftype,
                    _feat_field(f, "dimensions") or {},
                )
            )

    consumed: set[int] = set()
    consumed_bores: set[int] = set()   # geometry-fallback bores already claimed
    matched: list[dict[str, Any]] = []
    mismatched: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    caveats: list[str] = []

    for ef in expected:
        is_radius = ef.type in _RADIUS_FEATURE_TYPES
        # The cylindrical-face diameter this feature should match: a bore's own Ø,
        # or 2*R for a radius_cut (its cut surface is a cylindrical face of radius R).
        expect_dia = ef.diameter_mm
        if expect_dia is None and ef.radius_mm is not None:
            expect_dia = 2.0 * ef.radius_mm
        compatible = _INTERNAL_TYPE_TO_BUILT.get(ef.type, set())
        cands = [p for p in pool if p[0] not in consumed and p[2] in compatible]
        if not cands:
            # Geometry fallback BEFORE declaring missing: one sketch with N
            # circles cut in one shot is ONE cut feature realizing N holes —
            # the per-feature pool exhausts after the first spec and the rest
            # used to read as false MISSING (which the enforcement gate then
            # blocks on). If a realised bore matches this spec (Ø + axis +
            # position), the hole exists; verify against the bore itself.
            geo_bore, geo_perp = (None, None)
            if ef.type in ("through_hole", "blind_hole") and expect_dia is not None:
                geo_bore, geo_perp = _match_spec_bore(
                    bores,
                    diameter_mm=expect_dia,
                    axis=ef.axis,
                    position_mm=ef.position_mm,
                    dia_tol_mm=diameter_tolerance_mm,
                    dia_tol_pct=diameter_tolerance_pct,
                    consumed=consumed_bores,
                    prefer_through=(ef.type == "through_hole"),
                )
            if geo_bore is None:
                missing.append(
                    {
                        "type": ef.type,
                        "diameter_mm": ef.diameter_mm,
                        "radius_mm": ef.radius_mm,
                        "depth_mm": ef.depth_mm,
                        "reason": "no built feature of a compatible type",
                    }
                )
                continue
            dia_check = compare_scalar(
                measured=float(geo_bore["diameter_mm"]),
                expected=float(expect_dia),
                tolerance_pct=diameter_tolerance_pct,
                tolerance_abs=diameter_tolerance_mm,
            )
            dia_check["source"] = "bore"
            through_check = None
            if geo_bore.get("through") is not None:
                exp_through = ef.type == "through_hole"
                through_check = {
                    "expected_through": exp_through,
                    "measured_through": bool(geo_bore["through"]),
                    "pass": bool(geo_bore["through"]) == exp_through,
                    "source": "bore",
                }
                if geo_bore.get("split"):
                    through_check["split"] = True
                    through_check["segments_mm"] = geo_bore.get("segments_mm")
            location = None
            if ef.position_mm is not None and geo_perp is not None:
                location = {
                    "checked": True,
                    "expected_position_mm": ef.position_mm,
                    "measured_center_mm": geo_bore.get("center_mm"),
                    "perp_offset_mm": round(geo_perp, 4),
                    "tolerance_mm": location_tolerance_mm,
                    "pass": geo_perp <= location_tolerance_mm,
                    "source": "bore",
                }
            failed = [
                name
                for name, chk in (
                    ("diameter", dia_check),
                    ("through_vs_blind", through_check),
                    ("location", location),
                )
                if chk is not None and not chk.get("pass", True)
            ]
            entry = {
                "type": ef.type,
                "built_feature": None,
                "built_type": "geometry (shared cut feature)",
                "diameter": dia_check,
                "radius": None,
                "depth": None,
                "through": through_check,
                "location": location,
            }
            if failed:
                entry["failed"] = failed
                mismatched.append(entry)
            else:
                matched.append(entry)
            continue

        best = None  # ((score, neg_delta), idx, name, btype, dia_check, depth_check)
        for idx, name, btype, dims in cands:
            mdia, mdepth = _built_dia_depth(btype, dims)
            dia_check = None
            if ef.diameter_mm is not None and mdia is not None:
                dia_check = compare_scalar(
                    measured=float(mdia),
                    expected=float(ef.diameter_mm),
                    tolerance_pct=diameter_tolerance_pct,
                    tolerance_abs=diameter_tolerance_mm,
                )
            depth_check = None
            if ef.depth_mm is not None and mdepth not in (None, 0.0):
                depth_check = compare_scalar(
                    measured=float(mdepth),
                    expected=float(ef.depth_mm),
                    tolerance_pct=depth_tolerance_pct,
                    tolerance_abs=depth_tolerance_mm,
                )
            score = (2 if dia_check and dia_check["pass"] else 0) + (
                1 if depth_check and depth_check["pass"] else 0
            )
            neg_delta = -abs(dia_check["delta"]) if dia_check else -1.0e9
            key = (score, neg_delta)
            if best is None or key > best[0]:
                best = (key, idx, name, btype, dia_check, depth_check)

        _, idx, name, btype, dia_check, depth_check = best
        consumed.add(idx)
        dia_source = "feature" if dia_check is not None else None
        # Phase B geometry fallback: feature dims often lack a diameter (live
        # hole-wizard dims are empty). If a cylindrical face matches the expected
        # Ø within tolerance, verify against that instead. An unrelated face is
        # never consumed, so this confirms or stays silent — it won't fabricate
        # a mismatch.
        if dia_check is None and expect_dia is not None and face_dias:
            tol = max(diameter_tolerance_mm, expect_dia * diameter_tolerance_pct / 100.0)
            geo = _pop_close(face_dias, float(expect_dia), tol)
            if geo is not None:
                dia_check = compare_scalar(
                    measured=geo,
                    expected=float(expect_dia),
                    tolerance_pct=diameter_tolerance_pct,
                    tolerance_abs=diameter_tolerance_mm,
                )
                dia_source = "geometry"
        if dia_check is not None:
            dia_check["source"] = dia_source
        # Phase C: through-vs-blind. Prefer GEOMETRY (the realised solid, via the
        # list_faces bore boxes) over describe_feature's `through` — the binding's
        # feature-definition read misreports through_all_both as blind, which used to
        # FAIL a genuine through hole here. describe is the fallback; an honest None
        # (geometry undecidable AND describe absent) builds no check, so it never FAILs.
        det = feature_details.get(name) if feature_details else None
        # Geometry-first: match this hole spec to a SPECIFIC realised bore (Ø + axis +
        # nearest perpendicular position). The bore inventory resolves what
        # feature-matching can't — two same-Ø bores, a bore split across the tree — and
        # carries through/split/center for the through + location checks below.
        matched_bore, bore_perp_dist = (None, None)
        if ef.type in ("through_hole", "blind_hole"):
            matched_bore, bore_perp_dist = _match_spec_bore(
                bores,
                diameter_mm=expect_dia,
                axis=ef.axis,
                position_mm=ef.position_mm,
                dia_tol_mm=diameter_tolerance_mm,
                dia_tol_pct=diameter_tolerance_pct,
                consumed=consumed_bores,
                prefer_through=(ef.type == "through_hole"),
            )
        # Geometry-first gate: the bore inventory is AUTHORITATIVE for holes. When
        # geometry IS available (bores non-empty) and NO realised bore of this hole's
        # Ø exists — and the Ø wasn't confirmed from feature dims or a cylindrical face
        # either — the hole is NOT in the solid. A compatible-type cut feature (e.g. a
        # bolt-circle cut) is not a substitute: report MISSING rather than a false
        # type/presence PASS. Fires only on a genuine ABSENCE: any_dia_match scans ALL
        # bores (consumed included), so a Ø that exists but was claimed by an earlier
        # same-Ø spec is not declared missing here. With bores absent the degraded
        # type/presence match below is preserved unchanged.
        if (
            ef.type in ("through_hole", "blind_hole")
            and bores
            and expect_dia is not None
            and dia_check is None
            and matched_bore is None
        ):
            dia_tol = max(
                diameter_tolerance_mm,
                abs(float(expect_dia)) * diameter_tolerance_pct / 100.0,
            )
            any_dia_match = any(
                b.get("diameter_mm") is not None
                and abs(float(b["diameter_mm"]) - float(expect_dia)) <= dia_tol
                for b in bores
            )
            if not any_dia_match:
                consumed.discard(idx)
                missing.append(
                    {
                        "type": ef.type,
                        "diameter_mm": ef.diameter_mm,
                        "radius_mm": ef.radius_mm,
                        "depth_mm": ef.depth_mm,
                        "reason": (
                            "no realised bore of this Ø in the geometry inventory "
                            "(a compatible-type cut feature is not a substitute when "
                            "bores are available)"
                        ),
                    }
                )
                continue
        through_check = None
        if ef.type in ("through_hole", "blind_hole"):
            exp_through = ef.type == "through_hole"
            if matched_bore is not None and matched_bore.get("through") is not None:
                meas_through, through_source = bool(matched_bore["through"]), "bore"
            else:
                geo_through = through_from_faces(
                    faces,
                    axis=ef.axis,
                    diameter_mm=expect_dia,
                    body_box_mm=body_box_mm,
                )
                if geo_through is not None:
                    meas_through, through_source = geo_through, "geometry"
                elif det and det.get("through") is not None:
                    meas_through, through_source = bool(det["through"]), "definition"
                else:
                    meas_through, through_source = None, None
            if meas_through is not None:
                through_check = {
                    "expected_through": exp_through,
                    "measured_through": meas_through,
                    "pass": meas_through == exp_through,
                    "source": through_source,
                }
                # A split (clevis/fork) bore is through, but the topology is notable —
                # surface it so a pin-hole-through-a-fork can't pass silently.
                if matched_bore is not None and matched_bore.get("split"):
                    through_check["split"] = True
                    through_check["segments_mm"] = matched_bore.get("segments_mm")
        if (
            depth_check is None
            and ef.depth_mm is not None
            and det
            and det.get("depth_mm") is not None
        ):
            depth_check = compare_scalar(
                measured=float(det["depth_mm"]),
                expected=float(ef.depth_mm),
                tolerance_pct=depth_tolerance_pct,
                tolerance_abs=depth_tolerance_mm,
            )
            depth_check["source"] = "definition"
        failed: list[str] = []
        if dia_check and not dia_check["pass"]:
            failed.append("radius" if is_radius else "diameter")
        if depth_check and not depth_check["pass"]:
            failed.append("depth")
        if through_check and not through_check["pass"]:
            failed.append("through_vs_blind")
        # radius_cut is verified against a cylindrical face; the check is computed in
        # diameter space (2*R) for reuse — halve it back to a radius for the report.
        radius_check = None
        if is_radius and dia_check is not None:
            radius_check = {
                k: (v / 2.0 if k in ("measured", "expected", "delta", "tolerance") else v)
                for k, v in dia_check.items()
            }
        # Location: when a geometry bore matched this spec's recorded position, CHECK
        # it — the bore center gives a real face<->spec positional join (perp offset vs
        # the spec position), so a right-Ø bore in the WRONG place is finally caught.
        # Without a bore match, fall back to the honest 'not verified' (bbox can't see
        # it either; confirm via a section render / list_faces centroid).
        location = None
        if matched_bore is not None and ef.position_mm is not None and bore_perp_dist is not None:
            location = {
                "checked": True,
                "expected_position_mm": ef.position_mm,
                "measured_center_mm": matched_bore.get("center_mm"),
                "perp_offset_mm": round(bore_perp_dist, 4),
                "tolerance_mm": location_tolerance_mm,
                "pass": bore_perp_dist <= location_tolerance_mm,
                "source": "bore",
            }
            if not location["pass"]:
                failed.append("location")
        elif ef.position_mm is not None or ef.axis is not None:
            location = {
                "checked": False,
                "expected_axis": ef.axis,
                "expected_position_mm": ef.position_mm,
                "reason": (
                    "matched by type/Ø/depth only — no bore matched this spec's "
                    "position (give position_mm + ensure box_mm geometry). A right-Ø "
                    "bore in the wrong place is not caught here; confirm location via "
                    "a section render (capture_views section=) or a list_faces read."
                ),
            }
        entry = {
            "type": ef.type,
            "built_feature": name,
            "built_type": btype,
            "diameter": None if is_radius else dia_check,
            "radius": radius_check,
            "depth": depth_check,
            "through": through_check,
            "location": location,
        }
        if failed:
            entry["failed"] = failed
            mismatched.append(entry)
        else:
            matched.append(entry)
            if location is not None and not location.get("checked"):
                caveats.append(
                    f"{ef.type} -> '{name}': location UNVERIFIED (matched on "
                    "type/Ø/depth; position not checked)."
                )
            if expect_dia is not None and dia_check is None:
                char = f"R{ef.radius_mm}" if is_radius else f"Ø {ef.diameter_mm}"
                caveats.append(
                    f"{ef.type} -> '{name}': matched by type/presence; {char} "
                    "not confirmed from feature dims or geometry "
                    "(needs a cylindrical-face read / live add-in)."
                )

    extra = [
        {"built_feature": name, "built_type": btype}
        for idx, name, btype, _dims in pool
        if idx not in consumed and btype in _CLEARLY_INTERNAL_BUILT
    ]

    ok = not mismatched and not missing
    message = (
        f"Internal features: {len(matched)} matched, {len(mismatched)} mismatched, "
        f"{len(missing)} missing."
    )
    return {
        "ok": ok,
        "pass": ok,
        "verdict": "PASS" if ok else "FAIL",
        "expected_count": len(expected),
        "matched": matched,
        "mismatched": mismatched,
        "missing": missing,
        "extra": extra,
        "caveats": caveats,
        "message": message,
    }


def _go_recommendation(confidence: int | None, feature_scores: list[int]) -> str:
    if confidence is None:
        return "unrated"
    low = min(feature_scores) if feature_scores else confidence
    if confidence >= 8 and low >= 6:
        return "go"
    if confidence < 6 or low < 4:
        return "partial_or_handback"
    return "go_with_caution"


def _first_feature_with_segments(spec: DrawingSpec) -> FeatureSpec | None:
    for feature in spec.features:
        if isinstance(feature.params.get("segments"), list):
            return feature
    return None


def _dimension_value(spec: DrawingSpec, *names: str) -> float | None:
    dims = spec.dimension_lookup()
    for name in names:
        dim = dims.get(_normalize_key(name))
        if dim and dim.value is not None and dim.status != "missing":
            return float(dim.value)
    return None


def compile_feature_plan(spec: DrawingSpec, feature_plan_id: str) -> FeaturePlan:
    steps: list[FeaturePlanStep] = []
    warnings = spec.warnings()
    feature_scores = [f.confidence for f in spec.features if f.confidence is not None]

    explicit = [f for f in spec.features if f.tool]
    if explicit:
        for feature in explicit:
            steps.append(
                FeaturePlanStep(
                    order=len(steps) + 1,
                    action=feature.label or feature.kind,
                    tool=feature.tool,
                    params=dict(feature.params),
                    source_feature=feature.kind,
                    confidence=feature.confidence,
                    note=feature.note,
                )
            )
    elif spec.archetype == "axisymmetric_revolved":
        profile = _first_feature_with_segments(spec)
        if profile is None:
            warnings.append("Axisymmetric plan needs profile segments before it can execute.")
        steps.append(
            FeaturePlanStep(
                order=1,
                action="Build one closed half-profile and revolve it around world X.",
                tool="build_revolved_profile",
                params={
                    "plane": "front",
                    "axis_reference_1": "front",
                    "axis_reference_2": "top",
                    "segments": profile.params["segments"] if profile else "<required>",
                    "angle_deg": 360.0,
                    "exact": True,
                },
                source_feature=profile.kind if profile else "",
                confidence=profile.confidence if profile else None,
            )
        )
    elif spec.archetype == "extruded_closed_profile":
        profile = _first_feature_with_segments(spec)
        depth = _dimension_value(spec, "depth_mm", "thickness_mm", "extrude_depth_mm")
        if profile is None:
            warnings.append("Extruded plan needs closed-profile segments before it can execute.")
        if depth is None:
            warnings.append("Extruded plan needs depth_mm/thickness_mm before it can execute.")
        steps.append(
            FeaturePlanStep(
                order=1,
                action="Build exact closed profile and extrude it.",
                tool="build_extruded_closed_profile",
                params={
                    "plane": "front",
                    "segments": profile.params["segments"] if profile else "<required>",
                    "depth_mm": depth if depth is not None else "<required>",
                    "exact": True,
                },
                source_feature=profile.kind if profile else "",
                confidence=profile.confidence if profile else None,
            )
        )
    elif spec.archetype == "plate_hole_pattern":
        width = _dimension_value(spec, "width_mm", "overall_width_mm")
        height = _dimension_value(spec, "height_mm", "overall_height_mm")
        thickness = _dimension_value(spec, "thickness_mm", "depth_mm")
        hole_feature = next((f for f in spec.features if "hole" in f.kind), None)
        if None in (width, height, thickness):
            warnings.append("Plate plan needs width_mm, height_mm, and thickness_mm.")

        # build_plate_with_hole_pattern requires hole_diameter_mm AND either
        # hole_positions_mm or a bolt circle (bolt_circle_diameter_mm + bolt_count).
        # Validate at COMPILE time and emit <required> sentinels for anything
        # missing, so run_feature_plan's placeholder gate blocks the build instead
        # of failing only at execution.
        hole_params = dict(hole_feature.params) if hole_feature else {}
        if hole_feature is None:
            warnings.append(
                "Plate plan has no hole feature; add one with hole_diameter_mm and "
                "either hole_positions_mm or a bolt circle (bolt_circle_diameter_mm "
                "+ bolt_count)."
            )
        if "hole_diameter_mm" not in hole_params:
            warnings.append("Plate plan needs hole_diameter_mm.")
            hole_params["hole_diameter_mm"] = "<required>"
        has_positions = bool(hole_params.get("hole_positions_mm"))
        has_bolt_circle = (
            hole_params.get("bolt_circle_diameter_mm") is not None
            and hole_params.get("bolt_count") is not None
        )
        if not has_positions and not has_bolt_circle:
            warnings.append(
                "Plate plan needs hole_positions_mm OR a bolt circle "
                "(bolt_circle_diameter_mm + bolt_count)."
            )
            hole_params.setdefault("hole_positions_mm", "<required>")

        steps.append(
            FeaturePlanStep(
                order=1,
                action="Build rectangular plate and drill drawing-grounded holes.",
                tool="build_plate_with_hole_pattern",
                params={
                    "plane": "front",
                    "width_mm": width if width is not None else "<required>",
                    "height_mm": height if height is not None else "<required>",
                    "thickness_mm": thickness if thickness is not None else "<required>",
                    **hole_params,
                },
                source_feature=hole_feature.kind if hole_feature else "",
                confidence=hole_feature.confidence if hole_feature else None,
            )
        )
    else:
        warnings.append("Custom archetype requires explicit feature.tool entries.")

    # --- Internal-feature coverage gate ---------------------------------------
    # spec.internal_features (dashed-line bores/grooves/threads) are reconciled at
    # VERIFY time but were never compiled into BUILD steps — a recorded bore produced
    # zero steps and surfaced only post-build as 'missing'. Enforce 'dashed lines =
    # ALWAYS model them' (DESIGN_GUIDE.md) here: count material-removing steps and,
    # if they don't cover the recorded internal features, flag the shortfall so
    # run_feature_plan blocks instead of silently building a part with holes missing.
    # We do NOT auto-generate the cut geometry (world->sketch mapping + cut direction
    # are exactly what go wrong, and inventing them would violate 'never invent
    # geometry') — the model/executor adds explicit cut steps, then recompiles.
    buildable_internal = [f for f in spec.internal_features if f.status != "missing"]
    cut_coverage = sum(_step_cut_coverage(s) for s in steps)
    unmodeled: list[dict] = []
    if buildable_internal and cut_coverage < len(buildable_internal):
        shortfall = len(buildable_internal) - cut_coverage
        unmodeled = [
            {
                "type": f.type,
                "diameter_mm": f.diameter_mm,
                "radius_mm": f.radius_mm,
                "depth_mm": f.depth_mm,
                "axis": f.axis,
                "position_mm": f.position_mm,
            }
            for f in buildable_internal
        ]
        warnings.append(
            f"{len(buildable_internal)} internal feature(s) recorded (dashed-line "
            f"bores/grooves) but the plan's cut steps cover only {cut_coverage} "
            f"— {shortfall} appear UNMODELED. Add explicit feature steps "
            "(create_sketch[_on_face] + create_circle + extrude_cut, or hole_wizard) "
            "for every internal feature, then recompile — or they will be missing "
            "from the build. [ALWAYS model dashed lines — DESIGN_GUIDE.md]"
        )

    expected_size = expected_size_from_spec(spec)
    if expected_size is not None:
        steps.append(
            FeaturePlanStep(
                order=len(steps) + 1,
                action="Measure active part against drawing envelope and capture report.",
                tool="verify_build_report",
                params={
                    "drawing_spec_id": spec.drawing_spec_id,
                    "expected_size_mm": expected_size,
                },
                mutates_model=False,
            )
        )

    return FeaturePlan(
        feature_plan_id=feature_plan_id,
        drawing_spec_id=spec.drawing_spec_id,
        archetype=spec.archetype,
        steps=steps,
        warnings=warnings,
        go_recommendation=_go_recommendation(spec.confidence, feature_scores),
        unmodeled_internal_features=unmodeled,
    )


