"""Exact section properties of a closed line + true-arc profile — pure math.

Implementation behind the advisory ``profile_properties`` tool (thin wrapper
in server.py, which reuses build_closed_profile's segment resolver / closure
validator and hands this module the validated loop). No SolidWorks, no I/O.

Green's theorem with ONE potential for lines and arcs alike, so true arcs are
integrated exactly (no tessellation):
    A  = ∮ x dy        Qy = ∫∫ x dA = ∮ x²/2 dy        Qx = ∫∫ y dA = -∮ y²/2 dx
Revolve volume (full 360°) is Pappus: V = 2π · d · A, d = centroid-to-axis
distance, valid only when the profile does not cross the axis (checked).
"""

import math

from solidworks_harness.solidworks import _arc_sweep_deg

_AXIS_TOL = 1e-6  # mm — touching the axis is fine, crossing it is not


def _line_terms(x1: float, y1: float, x2: float, y2: float) -> tuple[float, float, float, float]:
    """(A, Qx, Qy, length) contributions of the directed line p1 -> p2."""
    dx, dy = x2 - x1, y2 - y1
    area = dy * (x1 + x2) / 2.0
    qy = dy * (x1 * x1 + x1 * x2 + x2 * x2) / 6.0
    qx = -dx * (y1 * y1 + y1 * y2 + y2 * y2) / 6.0
    return area, qx, qy, math.hypot(dx, dy)


def _arc_terms(cx: float, cy: float, r: float, t0: float, sweep: float) -> tuple[float, float, float, float]:
    """(A, Qx, Qy, length) contributions of the directed arc from angle t0
    (radians) through the signed ``sweep`` (radians; + = CCW)."""
    t1 = t0 + sweep

    def f_area(t: float) -> float:
        return cx * r * math.sin(t) + r * r * (t / 2.0 + math.sin(2.0 * t) / 4.0)

    def f_qy(t: float) -> float:
        s = math.sin(t)
        return (r / 2.0) * (
            cx * cx * s
            + 2.0 * cx * r * (t / 2.0 + math.sin(2.0 * t) / 4.0)
            + r * r * (s - s ** 3 / 3.0)
        )

    def f_qx(t: float) -> float:
        c = math.cos(t)
        return (r / 2.0) * (
            -cy * cy * c
            + 2.0 * cy * r * (t / 2.0 - math.sin(2.0 * t) / 4.0)
            + r * r * (-c + c ** 3 / 3.0)
        )

    return (
        f_area(t1) - f_area(t0),
        f_qx(t1) - f_qx(t0),
        f_qy(t1) - f_qy(t0),
        r * abs(sweep),
    )


def _arc_extreme_points(cx: float, cy: float, r: float, t0: float, sweep: float) -> list[tuple[float, float]]:
    """Endpoints plus every axis-extreme (0/90/180/270°) the arc passes."""
    pts = [(cx + r * math.cos(t0), cy + r * math.sin(t0)),
           (cx + r * math.cos(t0 + sweep), cy + r * math.sin(t0 + sweep))]
    two_pi = 2.0 * math.pi
    for k in range(4):
        theta = k * math.pi / 2.0
        travel = (theta - t0) % two_pi if sweep > 0 else (t0 - theta) % two_pi
        if travel <= abs(sweep) + 1e-12:
            pts.append((cx + r * math.cos(theta), cy + r * math.sin(theta)))
    return pts


def closed_profile_properties(
    primitives: list[tuple],
    depth_mm: float | None = None,
    revolve_axis: dict | None = None,
) -> dict:
    """Properties of ONE closed loop given as ordered primitives:
    ("line", x1, y1, x2, y2) or ("arc", cx, cy, r, start_deg, end_deg, direction).
    Raises ValueError on a degenerate (zero-area) loop or a revolve axis the
    profile crosses."""
    area = qx = qy = perimeter = 0.0
    pts: list[tuple[float, float]] = []
    for prim in primitives:
        if prim[0] == "line":
            _, x1, y1, x2, y2 = prim
            terms = _line_terms(x1, y1, x2, y2)
            pts += [(x1, y1), (x2, y2)]
        else:
            _, cx, cy, r, start_deg, end_deg, direction = prim
            t0 = math.radians(start_deg)
            sweep = math.radians(_arc_sweep_deg(start_deg, end_deg, direction))
            terms = _arc_terms(cx, cy, r, t0, sweep)
            pts += _arc_extreme_points(cx, cy, r, t0, sweep)
        area += terms[0]
        qx += terms[1]
        qy += terms[2]
        perimeter += terms[3]
    if abs(area) < 1e-12:
        raise ValueError(
            "profile encloses zero area — check the segment order/directions "
            "(a self-cancelling loop has no section)"
        )
    centroid = (qy / area, qx / area)  # ratios are orientation-independent
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    out: dict = {
        "area_mm2": abs(area),
        "centroid_mm": [centroid[0], centroid[1]],
        "perimeter_mm": perimeter,
        "orientation": "ccw" if area > 0 else "cw",
        "bbox_mm": {"min": [min(xs), min(ys)], "max": [max(xs), max(ys)]},
    }
    if depth_mm is not None:
        out["extrude_volume_mm3"] = abs(area) * depth_mm
    if revolve_axis is not None:
        axis, at = _parse_axis(revolve_axis)
        # "x" axis = the line y = at (parallel to sketch X); "y" = x = at.
        lo, hi, c = (min(ys), max(ys), centroid[1]) if axis == "x" else (min(xs), max(xs), centroid[0])
        if lo < at - _AXIS_TOL and hi > at + _AXIS_TOL:
            raise ValueError(
                f"the profile crosses the revolve axis ({axis} at {at} mm; "
                f"profile spans {lo:.4f}..{hi:.4f}) — Pappus needs the whole "
                "section on one side of the axis"
            )
        d = abs(c - at)
        out["centroid_to_axis_mm"] = d
        out["revolve_volume_mm3"] = 2.0 * math.pi * d * abs(area)
    return out


def _parse_axis(revolve_axis) -> tuple[str, float]:
    if not isinstance(revolve_axis, dict):
        raise ValueError(
            f'revolve_axis must be {{"axis": "x"|"y", "at_mm": number}}; got {revolve_axis!r}'
        )
    axis = str(revolve_axis.get("axis", "")).strip().lower()
    if axis not in ("x", "y"):
        raise ValueError(f'revolve_axis.axis must be "x" or "y"; got {revolve_axis.get("axis")!r}')
    if revolve_axis.get("at_mm") is None:
        # No silent 0: a forgotten axis offset yields a plausible, wrong volume.
        raise ValueError(
            'revolve_axis.at_mm is required ({"axis": "x"|"y", "at_mm": number}) '
            "— the axis position, e.g. 0 for the line through the sketch origin"
        )
    at = revolve_axis["at_mm"]
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError(f"revolve_axis.at_mm must be a finite number; got {at!r}")
    return axis, float(at)
