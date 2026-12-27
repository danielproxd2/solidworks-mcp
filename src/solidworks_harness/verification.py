"""Built-geometry verification toolkit (locale-invariant, dependency-free).

Pure functions that introspect a BUILT SolidWorks model: bore inventory,
through/blind classification, per-feature characterization, cylindrical-face
diameters, section-view hints, and scalar comparison. Shared by
verify_build_report (every build), part_index (library reuse), and assembly_ir
(placeholder check). Operates on plain dicts / Feature dataclasses; knows nothing
about DrawingSpec. Split out of drawing_ir.py in the June-2026 automation pivot.
"""

from __future__ import annotations

import math
import re
from typing import Any


def has_unresolved_placeholder(value: Any) -> bool:
    """True if a compiled param still holds the '<required>' sentinel — i.e. a
    value the compiler/planner couldn't fill. Never invent it.
    Shared by the part FeaturePlan gate (server.run_feature_plan) and the
    AssemblyPlan gate (assembly_ir)."""
    if isinstance(value, str):
        return value.strip() == "<required>"
    if isinstance(value, dict):
        return any(has_unresolved_placeholder(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_unresolved_placeholder(v) for v in value)
    return False


def _feat_field(feat: Any, key: str) -> Any:
    """Read name/type/dimensions from either a Feature dataclass or a plain dict —
    keeps this module dependency-free (no import of the solidworks layer)."""
    if isinstance(feat, dict):
        return feat.get(key)
    return getattr(feat, key, None)


def _pop_close(pool: list[float], target: float, tol: float) -> float | None:
    """Pop and return the pool entry closest to `target` within `tol`, else None.
    Used to bind an expected bore Ø to a measured cylindrical-face Ø without a
    real face<->feature join — conservative: an unrelated face (outside tol) is
    never consumed, so we report 'unconfirmed' rather than a false mismatch."""
    best_i: int | None = None
    best_d: float | None = None
    for i, v in enumerate(pool):
        d = abs(v - target)
        if d <= tol and (best_d is None or d < best_d):
            best_i, best_d = i, d
    if best_i is None:
        return None
    return pool.pop(best_i)


def _built_dia_depth(
    built_type: str, dims: dict[str, Any] | None
) -> tuple[float | None, float | None]:
    """Extract (diameter_mm, depth_mm) from a built feature's canonical D1/D2 dims.
    hole_wizard: D1=diameter, D2=depth (0.0 == through). cut_extrude: D1=depth, no
    diameter on the feature (sketch profile lives elsewhere). cut_revolve: angle only."""
    dims = dims or {}
    if built_type == "hole_wizard":
        return dims.get("D1"), dims.get("D2")
    if built_type == "cut_extrude":
        return None, dims.get("D1")
    return None, None


# Built feature types whose defining geometry is a cut/bore. An iso render cannot
# fully verify their interior — the cut surfaces sit inside the body silhouette.
_CUT_BUILT_TYPES = {"hole_wizard", "cut_extrude", "cut_revolve", "cut_sweep"}

def section_view_for_axis(axis: Any, position_mm: Any = None) -> dict | None:
    """Map a bore axis to a capture_views(section=...) spec that reveals it
    LONGITUDINALLY — a section plane CONTAINING the axis, offset to pass through the
    bore center. SW planes: Front=XY (normal Z), Top=XZ (normal Y), Right=YZ
    (normal X). An X- or Y-axis bore is revealed by Front (it contains both X and Y)
    offset along Z; a Z-axis bore by Top (contains X and Z) offset along Y. Returns
    {plane, offset_mm} or None for an unknown axis."""
    a = str(axis or "").upper()
    pos = position_mm if isinstance(position_mm, (list, tuple)) and len(position_mm) == 3 else [0.0, 0.0, 0.0]
    if a == "Z":
        return {"plane": "top", "offset_mm": float(pos[1])}
    if a in ("X", "Y"):
        return {"plane": "front", "offset_mm": float(pos[2])}
    return None


def _looks_like_section_view(view: Any) -> bool:
    """True if a recorded `views` entry reads like a section view (SECTION A-A,
    or just A-A). Heuristic over the free-form view dict — section views are 'gospel'
    for internal dims (DESIGN_GUIDE.md), so the warner needs to know whether
    one was captured at all."""
    if not isinstance(view, dict):
        return False
    blob = " ".join(
        str(view.get(k, "")) for k in ("kind", "type", "label", "name", "note", "title")
    ).lower()
    # Or by its letters, A-A, which every language uses.
    return "section" in blob or re.search(r"\b([a-z])\s*-\s*\1\b", blob) is not None


def cylindrical_face_diameters(faces: list[Any] | None) -> list[float]:
    """Diameters (mm) of every cylindrical BORE face in a list_faces() result —
    the consumable pool for binding a bore Ø to measured geometry. 2*radius per
    face. Faces tagged convex (`concave` is False — an outer boss/step surface)
    are excluded: an outer Ø in the pool mislabels every diameter heuristic
    downstream. `concave` None (legacy reader) keeps the face — unknown is not
    evidence of convexity."""
    out: list[float] = []
    for fc in faces or []:
        if _feat_field(fc, "type") == "cylindrical":
            if _feat_field(fc, "concave") is False:
                continue  # outer surface, not a bore wall
            r = _feat_field(fc, "radius_mm")
            if r:
                out.append(2.0 * float(r))
    return out


def _as_axis_vector(axis: Any) -> tuple[float, float, float] | None:
    """Normalise an axis given as 'X'/'Y'/'Z' (any case, optional sign) or a 3-vector
    into a unit (x, y, z). Returns None if unparseable."""
    if axis is None:
        return None
    if isinstance(axis, str):
        s = axis.strip().upper()
        sign = -1.0 if s.startswith("-") else 1.0
        s = s.lstrip("+-")
        base = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}.get(s)
        return None if base is None else (sign * base[0], sign * base[1], sign * base[2])
    if isinstance(axis, (list, tuple)) and len(axis) >= 3:
        x, y, z = float(axis[0]), float(axis[1]), float(axis[2])
        n = (x * x + y * y + z * z) ** 0.5
        return None if n == 0 else (x / n, y / n, z / n)
    return None


def _axes_parallel(a: Any, b: Any, tol: float = 1e-3) -> bool:
    """True if two axes are (anti)parallel — |dot of unit vectors| ~ 1."""
    ua, ub = _as_axis_vector(a), _as_axis_vector(b)
    if ua is None or ub is None:
        return False
    return abs(abs(ua[0] * ub[0] + ua[1] * ub[1] + ua[2] * ub[2]) - 1.0) <= tol


def _project_box_extent(
    box_mm: Any, axis_unit: tuple[float, float, float]
) -> tuple[float, float] | None:
    """[min, max] of an axis-aligned box's 8 corners projected onto a unit axis.
    box_mm is [xmin, ymin, zmin, xmax, ymax, zmax]."""
    if not box_mm or len(box_mm) < 6:
        return None
    xs = (float(box_mm[0]), float(box_mm[3]))
    ys = (float(box_mm[1]), float(box_mm[4]))
    zs = (float(box_mm[2]), float(box_mm[5]))
    ax, ay, az = axis_unit
    projs = [x * ax + y * ay + z * az for x in xs for y in ys for z in zs]
    return min(projs), max(projs)


def _coaxial(p: Any, q: Any, axis: tuple[float, float, float], tol_mm: float = 0.5) -> bool:
    """Whether points `p` and `q` are on one line along `axis`. A distance, not a
    rounded key: a key splits one hole whose position falls on a rounding edge."""
    d = [float(b) - float(a) for a, b in zip(p, q)]
    along = sum(x * a for x, a in zip(d, axis))
    return math.sqrt(sum((x - along * a) ** 2 for x, a in zip(d, axis))) <= tol_mm


def _bore_is_through(
    faces: list[Any] | None,
    *,
    axis_unit: tuple[float, float, float],
    center_mm: Any,
    radius_mm: float | None,
    span_mm: tuple[float, float],
    body_box_mm: Any,
    axial_tol_mm: float = 0.6,
) -> bool | None:
    """Is a bore open at BOTH ends of the material it is cut in?

    Spanning the whole body is sufficient but NOT necessary: a hole through a
    flange under a taller boss, or a pilot below a counterbore, is through without
    reaching the envelope. So each end is judged by what the solid has there:

      closed - a planar floor (it fits inside the bore circle, or faces back into
               the bore) or a drill-tip cone no wider than the bore;
      open   - the body's end, or an outer face the bore breaks out of. An end that
               runs into a WIDER coaxial bore/chamfer is followed outward first.

    False if either end is closed, True if both are open, else None (e.g. a hole
    that ends in a crossing bore). A reader that supplies no usable planar face, or
    a bore whose centre/radius is unknown, only supports the envelope test."""
    body = _project_box_extent(body_box_mm, axis_unit)
    if body is None:
        return None
    reaches = (
        span_mm[0] <= body[0] + axial_tol_mm,
        span_mm[1] >= body[1] - axial_tol_mm,
    )
    boxed = [
        (f, [float(v) for v in b])
        for f in faces or []
        if (b := _feat_field(f, "box_mm")) is not None and len(b) >= 6
    ]
    if (
        radius_mm is None
        or not center_mm
        or len(center_mm) < 3
        or not any(_feat_field(f, "type") == "planar" for f, _ in boxed)
    ):
        return all(reaches)
    k = max(range(3), key=lambda i: abs(axis_unit[i]))
    if abs(axis_unit[k]) < 0.9999:
        # Axis-aligned boxes only bound a skewed bore loosely: they can confirm
        # it spans the body, never that it is blind.
        return True if all(reaches) else None
    perp = [i for i in range(3) if i != k]
    ctr = [float(center_mm[i]) for i in perp]
    fit = 0.2  # slack on box-vs-circle comparisons
    flat = 0.05  # how closely a face must sit at the bore's end

    def within(b: list[float], r: float) -> bool:
        """The face's box lies inside the bore circle's box."""
        return all(
            b[i] >= c - r - fit and b[i + 3] <= c + r + fit for i, c in zip(perp, ctr)
        )

    def covers(b: list[float], r: float) -> bool:
        """The face's box surrounds the bore circle's box."""
        return all(
            b[i] <= c - r + fit and b[i + 3] >= c + r - fit for i, c in zip(perp, ctr)
        )

    def coaxial(f: Any) -> bool:
        ua = _as_axis_vector(_feat_field(f, "axis"))
        c = _feat_field(f, "centroid_mm")
        return (
            ua is not None
            and _axes_parallel(ua, axis_unit)
            and c is not None
            and len(c) >= 3
            and all(abs(float(c[i]) - v) <= fit for i, v in zip(perp, ctr))
        )

    def end_open(u: float, sign: int) -> bool | None:
        r = float(radius_mm)
        lo, hi = (k, k + 3) if sign > 0 else (k + 3, k)  # box index: near, far side
        while True:
            planes = [
                (b, _feat_field(f, "normal"))
                for f, b in boxed
                if _feat_field(f, "type") == "planar"
                and abs(b[k] - u) <= flat
                and abs(b[k + 3] - u) <= flat
            ]
            if any(within(b, r) for b, _ in planes):
                return False  # floor / counterbore shoulder
            if sign * u >= sign * body[sign > 0] - axial_tol_mm:
                return True
            # Follow a wider coaxial bore or chamfer that starts at this end.
            wider = None
            for f, b in boxed:
                kind = _feat_field(f, "type")
                if kind not in ("cylindrical", "conical"):
                    continue
                if _feat_field(f, "concave") is False or not coaxial(f):
                    continue
                starts = sign * b[lo] <= sign * u + flat
                if not starts:
                    continue
                if kind == "conical" and abs(b[hi] - u) <= flat and within(b, r):
                    return False  # drill tip
                fr = _feat_field(f, "radius_mm") if kind == "cylindrical" else None
                if fr is None:
                    fr = max(b[i + 3] - b[i] for i in perp) / 2.0
                if sign * b[hi] > sign * u + flat and float(fr) > r + 0.01:
                    wider = (b[hi], float(fr))
                    break
            if wider is None:
                break
            u, r = wider
        mouth = blocked = False
        for b, n in planes:
            if n is None or len(n) < 3 or not covers(b, r):
                continue
            if sign * float(n[k]) > 0.9:
                mouth = True
            elif sign * float(n[k]) < -0.9:
                blocked = True
        for f, b in boxed:
            # Breaking out of the side of a round (a cross hole in a shaft step).
            if (
                _feat_field(f, "type") == "cylindrical"
                and _feat_field(f, "concave") is False
                and abs(b[hi] - u) <= flat
                and covers(b, r)
            ):
                mouth = True
        return mouth if mouth != blocked else None

    ends = (end_open(span_mm[0], -1), end_open(span_mm[1], +1))
    if False in ends:
        return False
    return True if ends == (True, True) else None


def through_from_faces(
    faces: list[Any] | None,
    *,
    axis: Any = None,
    diameter_mm: float | None = None,
    body_box_mm: Any = None,
    axial_tol_mm: float = 0.6,
    diameter_tol_mm: float = 0.2,
    diameter_tol_pct: float = 2.0,
) -> bool | None:
    """Geometry-derived through/blind verdict for ONE bore, from list_faces() boxes.

    Returns:
      True  - the bore (matching `axis`/`diameter_mm` when given) is open at both
              ends, whether or not it spans the whole body (see _bore_is_through).
              A through bore interrupted mid-length (e.g. a slot crossing it) still
              counts: its span is the union of its coaxial faces.
      False - an end of the bore is closed (blind).
      None  - insufficient or ambiguous geometry (no body box, no matching face that
              carries a box_mm, mixed axes, two distinct same-Ø bores, or an end
              that is neither clearly open nor clearly closed).

    NEVER guesses: None is the honest default, so an unknown can't manufacture a
    through_vs_blind verdict. Pure / dependency-free — `faces` are list_faces() dicts
    (each may carry type, radius_mm, axis, centroid_mm, box_mm); `body_box_mm` is the
    part's [xmin,ymin,zmin,xmax,ymax,zmax] in mm. Geometry is authoritative because it
    observes the REALISED solid, unlike the binding-flaky feature-definition read that
    misreports through_all_both as blind."""
    if not faces or not body_box_mm or len(body_box_mm) < 6:
        return None
    # Cylindrical faces that carry a box + axis, matching Ø/axis when those are given.
    cands: list[tuple] = []  # (axis_unit, box_mm, centroid_mm)
    radius: float | None = None
    for f in faces:
        if _feat_field(f, "type") != "cylindrical":
            continue
        if _feat_field(f, "concave") is False:
            continue  # convex outer face — can't be the bore wall in question
        box = _feat_field(f, "box_mm")
        ua = _as_axis_vector(_feat_field(f, "axis"))
        if box is None or len(box) < 6 or ua is None:
            continue
        if diameter_mm is not None:
            r = _feat_field(f, "radius_mm")
            if r is None:
                continue
            tol = max(diameter_tol_mm, abs(diameter_mm) * diameter_tol_pct / 100.0)
            if abs(2.0 * float(r) - diameter_mm) > tol:
                continue
        if axis is not None and not _axes_parallel(ua, axis):
            continue
        point = _feat_field(f, "axis_point_mm") or _feat_field(f, "centroid_mm")
        cands.append((ua, box, point))
        if radius is None:
            radius = _feat_field(f, "radius_mm")
    if not cands:
        return None
    ref_axis = cands[0][0]
    if any(not _axes_parallel(ua, ref_axis) for ua, _, _ in cands):
        return None  # mixed axes -> ambiguous
    points = [c for _, _, c in cands if c is not None]
    if any(not _coaxial(points[0], c, ref_axis) for c in points[1:]):
        return None  # two distinct same-Ø bores -> can't say which -> honest None
    spans = [s for s in (_project_box_extent(box, ref_axis) for _, box, _ in cands) if s]
    if not spans:
        return None
    umin = min(s[0] for s in spans)
    umax = max(s[1] for s in spans)
    # Chamfered rims: an entry/exit chamfer replaces the cylinder's last leg
    # with a CONICAL face, so the cylindrical span stops short of the body and
    # a genuinely-through hole would read blind. Union coaxial, ADJOINING
    # internal cone faces into the span (mirrors enumerate_bores' handling).
    for f in faces:
        if _feat_field(f, "type") != "conical":
            continue
        if _feat_field(f, "concave") is False:
            continue  # external cone (outer edge bevel) — not a bore rim
        c_ua = _as_axis_vector(_feat_field(f, "axis"))
        c_box = _feat_field(f, "box_mm")
        if c_ua is None or c_box is None or len(c_box) < 6:
            continue
        if not _axes_parallel(c_ua, ref_axis):
            continue
        c_point = _feat_field(f, "centroid_mm")
        if c_point is not None and points and not _coaxial(points[0], c_point, ref_axis):
            continue  # a different bore's chamfer — don't extend this one
        c_span = _project_box_extent(c_box, ref_axis)
        if c_span is None:
            continue
        if c_span[0] <= umax + axial_tol_mm and c_span[1] >= umin - axial_tol_mm:
            umin = min(umin, c_span[0])
            umax = max(umax, c_span[1])
    return _bore_is_through(
        faces,
        axis_unit=ref_axis,
        center_mm=next((c for _, _, c in cands if c is not None), None),
        radius_mm=radius,
        span_mm=(umin, umax),
        body_box_mm=body_box_mm,
        axial_tol_mm=axial_tol_mm,
    )


def _canonical_axis(
    ua: tuple[float, float, float]
) -> tuple[float, float, float]:
    """Sign-canonicalise an axis direction so antiparallel faces of ONE bore key
    together: flip so the first significantly-nonzero component is positive."""
    for comp in ua:
        if abs(comp) > 1e-6:
            return (-ua[0], -ua[1], -ua[2]) if comp < 0 else ua
    return ua


def _exact_span(face: Any, axis: tuple[float, float, float]) -> tuple[float, float] | None:
    """[min, max] of a cylindrical face along `axis`, from the surface's own
    parameters. None when the reader does not give them (then use the box)."""
    point, ends, own = (_feat_field(face, k) for k in ("axis_point_mm", "axial_mm", "axis"))
    if point is None or ends is None or own is None:
        return None
    start = sum(p * a for p, a in zip(point, axis))
    sign = 1.0 if sum(o * a for o, a in zip(own, axis)) > 0 else -1.0
    lo, hi = sorted(start + sign * float(e) for e in ends)
    return lo, hi


def enumerate_bores(
    faces: list[Any] | None,
    body_box_mm: Any = None,
    *,
    axial_tol_mm: float = 0.6,
    radius_grid_mm: float = 0.1,
) -> list[dict[str, Any]]:
    """Geometry-first inventory of every cylindrical bore in the REALISED solid,
    derived purely from list_faces() boxes — independent of the feature tree.

    This is the readout the feature-anchored path (characterize_built_feature /
    reconcile_internal_features) structurally cannot produce. Those walk the feature
    tree and staple one bore onto each feature; that misbinds the moment a feature
    carries two bores, two features share a bore, or a single bore is interrupted
    mid-length (a slot crossing it, i.e. a clevis pin hole). enumerate_bores instead
    asks the only question that has a clean answer — "what bores are actually in this
    solid, and where?" — by grouping the cylindrical faces themselves.

    Cylindrical faces are grouped by (axis direction, perpendicular centerline,
    radius) so every face of ONE bore collapses to a single entry — even when the
    bore wall is split into two coaxial faces by a crossing slot. Each bore dict:

      - diameter_mm, radius_mm
      - axis: canonical unit (x, y, z)
      - center_mm: a point ON the bore axis, at the axial midpoint of its span
      - axial_span_mm: [min, max] of the bore along its axis (union of its faces)
      - segments_mm: sorted [[min, max], ...] of the contiguous face runs; more
        than one run means the bore is INTERRUPTED (split) — a slot crosses it
      - split: True when segments_mm has >1 run (clevis / interrupted bore) — the
        exact signal that a "pin hole" was modelled through a fork instead of a
        solid hub
      - through: True (open at both ends), False (an end is closed — blind; a
        counterbore recess is blind, its pilot is not), None (undecidable). See
        _bore_is_through — a through bore need not span the whole body
      - face_count: how many cylindrical faces formed this bore
      - features: names of the features that cut it (only when the reader knows)

    Returns [] when no cylindrical face carries a usable box_mm (e.g. the add-in
    before it emitted box_mm, or a pure-COM read) — an honest empty, never a guess.
    Pure / dependency-free; `faces` are list_faces() dicts, `body_box_mm` is the
    part's [xmin, ymin, zmin, xmax, ymax, zmax] in mm.

    Faces tagged convex (`concave` is False: outer boss/step surfaces) are
    EXCLUDED — a stepped shaft's outer steps are not bores. `concave` None
    (legacy reader without the flag) keeps the face.

    Rounded corners (less than half a cylinder) are EXCLUDED too. A wall that goes
    only part of the way round has `sweep_deg`: 180 is the end of a slot.

    Caveat: any remaining cylindrical face counts, and without `sweep_deg` from the
    reader a round can still appear as a 'bore' (pass faces through
    without_fillet_faces to drop the ones a fillet made). Distinguish real bores by Ø + through/split,
    not presence alone (same scope as cylindrical_face_diameters /
    through_from_faces)."""
    groups: list[dict[str, Any]] = []
    for f in faces or []:
        if _feat_field(f, "type") != "cylindrical":
            continue
        if _feat_field(f, "concave") is False:
            continue  # convex outer face (boss/step) — not a bore; keeps a
            # stepped shaft's outer steps out of the bore inventory entirely
        ua = _as_axis_vector(_feat_field(f, "axis"))
        box = _feat_field(f, "box_mm")
        r = _feat_field(f, "radius_mm")
        if ua is None or box is None or len(box) < 6 or r is None:
            continue
        cua = _canonical_axis(ua)
        span = _exact_span(f, cua) or _project_box_extent(box, cua)
        if span is None:
            continue
        # A point on the axis. The centroid of the face's box is one only for a full
        # cylinder; half of a split hole or a slot end has it off to the side.
        centroid = _feat_field(f, "axis_point_mm") or _feat_field(f, "centroid_mm")
        g = next((
            g for g in groups
            if _axes_parallel(g["axis"], cua) and abs(g["radius"] - float(r)) < radius_grid_mm
            and (centroid is None or g["point"] is None or _coaxial(g["point"], centroid, cua))
        ), None)
        if g is None:
            g = {
                "axis": cua, "radius": float(r), "point": centroid, "spans": [],
                "centroids": [], "features": [], "walls": [],
            }
            groups.append(g)
        known = _feat_field(f, "sweep_deg")
        g["walls"].append((span, 360.0 if known is None else float(known)))
        g["spans"].append(span)
        owner = _feat_field(f, "feature")
        if owner and owner not in g["features"]:
            g["features"].append(owner)
        if centroid is not None and len(centroid) >= 3:
            g["centroids"].append(
                (float(centroid[0]), float(centroid[1]), float(centroid[2]))
            )

    # Chamfered rims: a bore's entry/exit chamfer replaces the cylinder's last
    # leg with a CONICAL face, so the cylindrical span stops short of the body
    # and a genuinely-through hole reads blind. Union coaxial internal cone
    # faces into the bore's spans — but only when the cone span ADJOINS the
    # bore's cylindrical extent (within axial_tol), so an unrelated same-axis
    # cone can't extend a bore or fabricate a split segment.
    cone_spans: list[tuple[tuple, Any, tuple[float, float]]] = []
    for f in faces or []:
        if _feat_field(f, "type") != "conical":
            continue
        if _feat_field(f, "concave") is False:
            continue  # external cone (e.g. an outer edge bevel) — not a rim
        ua = _as_axis_vector(_feat_field(f, "axis"))
        box = _feat_field(f, "box_mm")
        if ua is None or box is None or len(box) < 6:
            continue
        cua = _canonical_axis(ua)
        span = _project_box_extent(box, cua)
        if span is None:
            continue
        cone_spans.append((cua, _feat_field(f, "centroid_mm"), span))
    if cone_spans:
        for g in groups:
            gmin = min(s[0] for s in g["spans"])
            gmax = max(s[1] for s in g["spans"])
            for c_axis, c_point, c_span in cone_spans:
                if not _axes_parallel(g["axis"], c_axis):
                    continue
                if None not in (c_point, g["point"]) and not _coaxial(g["point"], c_point, c_axis):
                    continue
                if c_span[0] <= gmax + axial_tol_mm and c_span[1] >= gmin - axial_tol_mm:
                    g["spans"].append(c_span)

    bores: list[dict[str, Any]] = []
    for g in groups:
        cua = g["axis"]
        # How far round the axis the walls go at the widest station (two bends in
        # line are not half a hole); unknown counts as all the way.
        sweep = min(360.0, max(
            sum(s for (a, b), s in g["walls"] if a <= (lo + hi) / 2 <= b)
            for (lo, hi), _ in g["walls"]
        ))
        if sweep < 170.0:
            continue  # the rounded corner of a pocket or an outline, not a hole
        spans = sorted(g["spans"])
        # Merge face spans into contiguous runs; a gap > axial_tol => a split bore.
        segments: list[list[float]] = []
        cur_min, cur_max = spans[0]
        for smin, smax in spans[1:]:
            if smin <= cur_max + axial_tol_mm:
                cur_max = max(cur_max, smax)
            else:
                segments.append([cur_min, cur_max])
                cur_min, cur_max = smin, smax
        segments.append([cur_min, cur_max])
        umin, umax = segments[0][0], segments[-1][1]

        center_mm: list[float] | None = None
        if g["centroids"]:
            mid = (umin + umax) / 2.0
            px = py = pz = 0.0
            for c in g["centroids"]:
                along = c[0] * cua[0] + c[1] * cua[1] + c[2] * cua[2]
                px += c[0] - along * cua[0]
                py += c[1] - along * cua[1]
                pz += c[2] - along * cua[2]
            n = len(g["centroids"])
            center_mm = [
                round(px / n + mid * cua[0], 4),
                round(py / n + mid * cua[1], 4),
                round(pz / n + mid * cua[2], 4),
            ]

        through = _bore_is_through(
            faces,
            axis_unit=cua,
            center_mm=center_mm,
            radius_mm=g["radius"],
            span_mm=(umin, umax),
            body_box_mm=body_box_mm,
            axial_tol_mm=axial_tol_mm,
        )

        bores.append(
            {
                "diameter_mm": round(2.0 * g["radius"], 4),
                "radius_mm": round(g["radius"], 4),
                "axis": [round(c, 6) + 0.0 for c in cua],  # + 0.0: no negative zero
                "center_mm": center_mm,
                "axial_span_mm": [round(umin, 4), round(umax, 4)],
                "segments_mm": [[round(a, 4), round(b, 4)] for a, b in segments],
                "split": len(segments) > 1,
                "through": through,
                "face_count": len(g["spans"]),
                **({"sweep_deg": round(sweep, 1)} if sweep < 350.0 else {}),
                **({"features": g["features"]} if g["features"] else {}),
            }
        )
    bores.sort(
        key=lambda b: (b["axis"], b["center_mm"] or [0.0, 0.0, 0.0], b["diameter_mm"])
    )
    return bores


def without_fillet_faces(faces: list[Any] | None, features: Any) -> list[Any] | None:
    """`faces` minus the cylindrical ones a fillet made: an internal round is a
    quarter of a cylinder, not a hole. Readers that do not say which feature made a
    face (and imported bodies, which have none) are returned unchanged."""
    fillets = {_feat_field(f, "name") for f in features if _feat_field(f, "type") == "fillet"}
    if not faces or not fillets:
        return faces
    return [
        f for f in faces
        if _feat_field(f, "type") != "cylindrical" or _feat_field(f, "feature") not in fillets
    ]


def group_bores(bores: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """enumerate_bores() output with identical holes as one entry: `count`, one
    center per hole and every feature that made some of them (a cut, its pattern). `segments_mm` / `split` appear only on interrupted bores."""
    groups: dict[str, dict[str, Any]] = {}
    for b in bores:
        entry = {
            "diameter_mm": b["diameter_mm"], "count": 0, "through": b["through"],
            "axis": b["axis"], "axial_span_mm": [round(v, 3) + 0.0 for v in b["axial_span_mm"]],
            **({"sweep_deg": b["sweep_deg"]} if "sweep_deg" in b else {}),
            **({"split": True, "segments_mm": b["segments_mm"]} if b["split"] else {}),
        }
        g = groups.setdefault(repr(entry), {**entry, "centers_mm": []})
        g["count"] += 1
        g["centers_mm"].append(b["center_mm"])
        for name in b.get("features", ()):
            if name not in g.setdefault("features", []):
                g["features"].append(name)
    return list(groups.values())


def _bores_cut_by(
    name: str, faces: list[Any], body_box_mm: Any
) -> tuple[list[float], bool | None]:
    """(distinct diameters, through) of the holes feature `name` itself cut.

    A coaxial stack (pilot + counterbore) is ONE hole: it is through when any of
    its bores is. The verdict covers the whole cut, so it is given only when every
    hole agrees; a mix of through and blind (or any undecided hole) is None."""
    dias = sorted(
        {
            round(d, 2)
            for d in cylindrical_face_diameters(
                [f for f in faces if _feat_field(f, "feature") == name]
            )
        }
    )
    holes: list[tuple[dict[str, Any], list[bool | None]]] = []
    for b in enumerate_bores(faces, body_box_mm):
        if name not in b.get("features", ()):
            continue
        for first, seen in holes:
            if _axes_parallel(first["axis"], b["axis"]) and _coaxial(
                first["center_mm"], b["center_mm"], b["axis"]
            ):
                seen.append(b["through"])
                break
        else:
            holes.append((b, [b["through"]]))
    verdicts = {True if True in v else (None if None in v else False) for _, v in holes}
    return dias, verdicts.pop() if len(verdicts) == 1 else None


def characterize_built_feature(
    feature: Any,
    *,
    feature_detail: dict | None = None,
    face_dia_pool: list[float] | None = None,
    faces: list[Any] | None = None,
    body_box_mm: Any = None,
) -> dict:
    """Per-feature inventory block: the best-available defining geometry for ONE
    built feature, each datum tagged by source. Pure / dependency-free — `feature`
    may be a Feature dataclass or a {name, type, dimensions} dict, `feature_detail`
    is describe_feature's result (or None), and `face_dia_pool` is a MUTABLE list of
    cylindrical-face diameters (from cylindrical_face_diameters) that is consumed
    when a cut's own dims carry no diameter (the live-COM hole-wizard case).

    When `faces` say which feature made them, a cut is judged by its OWN holes and
    the pool (a guess by face order) is not used: a cut that made no round hole
    gets no diameter instead of a neighbour's.

    Returns {kind, through, depth_mm, internal, diameter_mm, radius_mm, occluded,
    sources, unverified}. `kind` is 'cut' for hole/cut features, else 'feature'.
    `occluded` marks cuts whose interior an iso render cannot verify. Unknowns stay
    None and are named in `unverified`; `sources` tags each value 'feature' |
    'geometry' | the describe source ('addin' | 'mock' | 'com_feature_dims').
    `diameters_mm` is added when the cut made holes of more than one size."""
    ftype = _feat_field(feature, "type") or ""
    dims = _feat_field(feature, "dimensions") or {}
    is_cut = ftype in _CUT_BUILT_TYPES
    detail = feature_detail or {}

    through = detail.get("through")
    internal = detail.get("internal")
    detail_source = detail.get("source")

    dia, feat_depth = _built_dia_depth(ftype, dims)
    dia_source = "feature" if dia is not None else None
    # Geometry fallback: a cut whose feature dims carry no diameter (live hole-wizard
    # dims come back empty) takes the next available cylindrical-face Ø. Advisory and
    # tagged 'geometry'; consuming the pool keeps distinct cuts on distinct faces.
    owners_known = is_cut and any(_feat_field(f, "feature") for f in faces or [])
    own_dias: list[float] = []
    own_through: bool | None = None
    if owners_known:
        own_dias, own_through = _bores_cut_by(
            _feat_field(feature, "name"), faces, body_box_mm
        )
        if dia is None and own_dias:
            dia = own_dias[0] if len(own_dias) == 1 else None
            dia_source = "geometry"
    elif dia is None and is_cut and face_dia_pool:
        dia = face_dia_pool.pop(0)
        dia_source = "geometry"

    # Geometry-authoritative through: observe the REALISED solid. When list_faces
    # boxes can decide it (a bore face reaching both body ends), geometry overrides
    # the binding-flaky feature-definition `through` (which misreads through_all_both
    # as blind). Honest None when geometry can't tell -> keep the describe value.
    through_source = detail_source if through is not None else None
    if is_cut and faces and body_box_mm is not None:
        geo_through = (
            own_through
            if owners_known
            else through_from_faces(faces, diameter_mm=dia, body_box_mm=body_box_mm)
        )
        if geo_through is not None:
            through = geo_through
            through_source = "geometry"

    depth_mm = detail.get("depth_mm")
    if depth_mm is None:
        depth_mm = feat_depth

    unverified: list[str] = []
    if is_cut:
        if through is None:
            unverified.append("through")
        # depth is N/A for a confirmed through cut; only unknown when not-through.
        if depth_mm is None and through is not True:
            unverified.append("depth")
        if dia is None and len(own_dias) < 2:
            unverified.append("diameter")

    return {
        "kind": "cut" if is_cut else "feature",
        "through": through,
        "depth_mm": depth_mm,
        "internal": internal,
        "diameter_mm": dia,
        "radius_mm": (dia / 2.0) if dia is not None else None,
        "occluded": is_cut,
        "sources": {
            "dims": "feature" if dims else None,
            "through": through_source,
            "diameter": dia_source,
        },
        "unverified": unverified,
        **({"diameters_mm": own_dias} if len(own_dias) > 1 else {}),
    }


def compare_scalar(
    *,
    measured: float,
    expected: float,
    tolerance_pct: float,
    tolerance_abs: float = 0.0,
) -> dict[str, Any]:
    tol = max(float(tolerance_abs), abs(float(expected)) * float(tolerance_pct) / 100.0)
    delta = float(measured) - float(expected)
    return {
        "measured": float(measured),
        "expected": float(expected),
        "delta": delta,
        "tolerance": tol,
        "pass": abs(delta) <= tol,
    }
