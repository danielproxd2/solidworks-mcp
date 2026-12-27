"""SolidWorks client interface and implementations.

The Protocol defines what every SolidWorks client (mock or real-COM) must support.
`MockSolidWorksClient` is the in-memory fake used for non-Windows dev and tests.
`WinComSolidWorksClient` (Windows-only) drives a running SolidWorks instance via
pywin32 COM. The Protocol gives us a clean swap point in `server.py`.
"""

import difflib
import functools
import inspect
import math
import os
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Protocol

from solidworks_harness.settings import setting


class SolidWorksError(Exception):
    """Raised when a SolidWorks operation fails for a reason other than bad input."""


class SolidWorksConnectionError(SolidWorksError):
    """Raised when we cannot attach to a running SolidWorks instance."""



# SolidWorks COM constants. Verified against the swconst typelib.
_SW_DOC_PART = 1
_SW_DOC_ASSEMBLY = 2
_SW_DOC_DRAWING = 3

# swUserPreferenceToggle_e.swInputDimValOnCreate — when ON, SW pops a modal
# dialog asking the user to type the new dimension value every time a dim is
# created. We MUST suppress this before AddDimension2 or the COM thread hangs.
# Value 10 per community sources; verified empirically against a 2025 SW
# install. Restored to the prior toggle state after every add_sketch_dimension
# call so we never leave the user's preferences globally muted.
_SW_TOGGLE_INPUT_DIM_VAL_ON_CREATE = 10
# swUserPreferenceStringValue_e — default-template paths for NewDocument.
# Standard swconst values; marked verify-empirically per the repo's
# late-binding caveat. The WinCom new_* methods fall back to the
# parameterless legacy NewPart/NewAssembly if these resolve empty.
_SW_PREF_DEFAULT_TEMPLATE_PART = 8  # swDefaultTemplatePart — verify empirically
_SW_PREF_DEFAULT_TEMPLATE_ASSEMBLY = 9  # swDefaultTemplateAssembly — verify empirically
# Honest, reused caveat for undo(): SW undo is coarse — it reverses the
# last SolidWorks step, which is NOT guaranteed to equal the last MCP
# tool call (one tool can be several SW steps, or none). It also cannot
# bring back a closed/lost document.
_UNDO_NOTE = (
    "Undo reverses the LAST SolidWorks step, which may not be your last "
    "MCP tool call (one tool = several SW steps, or none). It cannot "
    "recover a closed document."
)
_SW_THIS_CONFIGURATION = 1  # swInConfigurationOpts_e.swThisConfiguration
_SW_SET_VALUE_SUCCESSFUL = 0

# swMateType_e
_SW_MATE_COINCIDENT = 0
_SW_MATE_CONCENTRIC = 1
_SW_MATE_DISTANCE = 5
_SW_MATE_ANGLE = 6

# swMateAlign_e
_SW_MATE_ALIGN_ALIGNED = 0
_SW_MATE_ALIGN_ANTIALIGNED = 1

# swComponentSuppressionState_e — verified empirically: 0=suppressed, 2=resolved.
# (1 is swComponentLightweight; 3 is fully-resolved variant, not used in v1.)
_SW_COMP_STATE_SUPPRESSED = 0
_SW_COMP_STATE_LIGHTWEIGHT = 1
_SW_COMP_STATE_RESOLVED = 2

# swAddComponentConfigOptions_e — verified empirically against SW 2024:
# 0 = use the source document's currently-selected configuration. (1 silently
# fails for AddComponent5 in this binding.)
_SW_ADD_COMP_CURRENT_CONFIG = 0

# Unit conversion: SW COM length parameters are stored in meters; the Protocol
# is mm. Conversion is contained inside this module so every layer above the
# Protocol stays mm-native.
_M_PER_MM = 0.001

# swStandardViews_e — verified empirically against SW 2026.
# CRITICAL: passed to ShowNamedView2("", id). The NAME form
# ShowNamedView2("*Front", -1) silently NO-OPS under this late binding
# (every "view" came out as the current orientation); the numeric ID
# form DOES reorient the camera (verified live: the front capture
# became a true head-on rectangle, top a distinct footprint).
_SW_VIEW_FRONT = 1
_SW_VIEW_RIGHT = 4
_SW_VIEW_TOP = 5
_SW_VIEW_ISOMETRIC = 7
_SW_VIEW_TRIMETRIC = 8

# capture_views: friendly view name → swStandardViews_e id.
# `isometric` / `trimet` aliases coexist with the canonical short / long
# names so callers can use whichever spelling they reach for first. The
# captured PNG basename echoes the user-passed key, so isometric → isometric.png
# (same camera as iso.png; the alias only affects the lookup, not the image).
_VIEW_ID_MAP = {
    "iso": _SW_VIEW_ISOMETRIC,
    "isometric": _SW_VIEW_ISOMETRIC,
    "front": _SW_VIEW_FRONT,
    "top": _SW_VIEW_TOP,
    "right": _SW_VIEW_RIGHT,
    "trimet": _SW_VIEW_TRIMETRIC,
    "trimetric": _SW_VIEW_TRIMETRIC,
}
_DEFAULT_VIEWS = ("iso", "front", "top", "right")

# capture_views render-settle (seconds). ShowNamedView2 queues an
# orientation change that SW repaints on its own UI thread; SaveAs
# grabs the graphics buffer SYNCHRONOUSLY, so without a settle it
# captures the PRIOR view's frame (the pipeline lags ~one capture —
# verified live: <1.0s gives non-deterministic 1–3/4 distinct views;
# 1.0s with a message pump before and after gives a stable 4/4 across
# repeated runs on SW 2026). 4 views ≈ 4s — acceptable for a
# verification step that prevents unwinding ten wrong feature calls.
# SOLIDWORKS_HARNESS_VIEW_SETTLE_SEC overrides (slower machine still aliasing →
# raise it; fast machine → lower it ONLY if every requested view still
# comes out distinct — an aliased view corrupts the perception loop).
def _view_settle_sec() -> float:
    raw = setting("VIEW_SETTLE_SEC").strip()
    try:
        return float(raw) if raw else 1.0
    except ValueError:
        return 1.0


_VIEW_SETTLE_SEC = _view_settle_sec()


def _resolve_views(views: list[str] | None) -> list[str]:
    """Resolve + validate a capture_views request to friendly names.

    Single source of truth shared by the Mock, the WinCom backend, and
    the server.py tool wrapper (so the returned `views` summary is
    derived from the request, never reverse-engineered from temp-file
    basenames). None => the default 4 views. Unknown name => ValueError
    (fail fast, no silent default — matches the input-validation
    convention of save_as / the composite validators).
    """
    resolved = list(views) if views else list(_DEFAULT_VIEWS)
    for v in resolved:
        if v not in _VIEW_ID_MAP:
            raise ValueError(
                f"Unknown view {v!r}. Valid: {sorted(_VIEW_ID_MAP)}."
            )
    return resolved


_SECTION_PLANES = {"front": "front", "top": "top", "right": "right"}


def _validate_section_spec(section: dict | None) -> tuple[str, float] | None:
    """Validate a capture_views `section` spec → (plane, offset_mm) or None.

    section = {"plane": front|top|right, "offset_mm": float}.
    A section renders each view through a graphics cut plane so internal cuts
    (pockets, banded/saddle cuts, bores) that the outer silhouette OCCLUDES become
    visible — the comparison a standard projection cannot show. offset_mm is the
    signed distance of the cut plane from the standard plane (0 = through origin).
    """
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError("section must be a dict {plane, offset_mm} or None")
    plane_raw = section.get("plane")
    if not isinstance(plane_raw, str) or plane_raw.strip().lower() not in _SECTION_PLANES:
        raise ValueError(
            f"section.plane must be front/top/right; got {plane_raw!r}"
        )
    offset_raw = section.get("offset_mm", 0.0)
    if isinstance(offset_raw, bool) or not isinstance(offset_raw, (int, float)):
        raise ValueError(f"section.offset_mm must be a number; got {offset_raw!r}")
    return _SECTION_PLANES[plane_raw.strip().lower()], float(offset_raw)


# One stable per-process screenshot dir instead of a fresh mkdtemp per
# call. capture_views writes deterministic `{view}.png` names into it,
# so a later call OVERWRITES the prior PNG for that view rather than
# leaking a new dir every invocation (a long perception-loop session
# is dozens of calls). Disk stays bounded to <=5 files for the process
# lifetime. The lazy-read contract is preserved: the most-recent PNG
# for each just-returned view is still on disk when FastMCP serializes
# the result; only superseded older captures are overwritten.
_VIEWS_DIR = os.path.join(
    tempfile.gettempdir(), f"solidworks_harness_views_{os.getpid()}"
)


def _views_dir() -> str:
    os.makedirs(_VIEWS_DIR, exist_ok=True)
    return _VIEWS_DIR


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    """One PNG chunk: length(4 BE) + tag + data + CRC32(tag+data)(4 BE)."""
    import binascii
    import struct

    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", binascii.crc32(tag + data) & 0xFFFFFFFF)
    )


def _encode_png(width: int, height: int, rgb_rows: list[bytes]) -> bytes:
    """Encode a truecolor (RGB, 8-bit) PNG from raw scanlines, stdlib only.

    `rgb_rows` is a list of `height` byte strings, each `width*3` bytes
    (R,G,B per pixel). No Pillow — PNG = signature + IHDR + IDAT
    (zlib-deflated, filter byte 0 per row) + IEND. This is the same
    encoder the WinCom BMP->PNG fallback reuses if SaveAs3 can't emit
    PNG directly.
    """
    import struct
    import zlib

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rgb_rows)  # filter 0 (none)
    idat = zlib.compress(raw, 9)
    return (
        sig
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


# A small valid solid-grey PNG the mock writes for every requested view so
# headless tests exercise the real capture_views contract (valid PNG on
# disk, correct count) without SolidWorks or Pillow.
_MINIMAL_PNG_BYTES = _encode_png(16, 16, [b"\x3c\x3c\x3c" * 16 for _ in range(16)])

# Cap the long edge of each capture_views PNG. SOLIDWORKS SaveAs writes the full
# viewport, which is larger than most visual-verification workflows require.
# SOLIDWORKS_HARNESS_VIEW_MAX_PX overrides this value; <= 0 disables the cap entirely.
_VIEW_MAX_PX_DEFAULT = 1100


def _view_max_px() -> int:
    raw = setting("VIEW_MAX_PX").strip()
    try:
        return int(raw) if raw else _VIEW_MAX_PX_DEFAULT
    except ValueError:
        return _VIEW_MAX_PX_DEFAULT


def _downscale_png_inplace(path: str, max_px: int) -> None:
    """Cap ``path``'s long edge at ``max_px`` pixels, in place (best-effort).

    Uses Pillow (a permissive-licensed dependency for capture-view PNG
    downscaling) with a high-quality, aspect-preserving resize. Best-effort by
    design: an oversized render is still a valid render, so any failure
    (Pillow missing, malformed PNG) silently keeps the original file.
    """
    if max_px <= 0:
        return
    try:
        from PIL import Image

        with Image.open(path) as image:
            image.load()
            long_edge = max(image.width, image.height)
            if long_edge <= max_px:
                return
            scale = max_px / long_edge
            size = (
                max(1, round(image.width * scale)),
                max(1, round(image.height * scale)),
            )
            resized = image.resize(size, Image.Resampling.LANCZOS)
            resized.save(path, format="PNG", optimize=True)
    except Exception:  # noqa: BLE001 — never fail a capture over image size
        return

# Map SolidWorks' GetTypeName2() output to the snake_case strings the mock uses.
# Unknown types pass through lowercased so we never lose information.
_TYPE_MAP = {
    "Extrusion": "boss_extrude",
    "Fillet": "fillet",
    # Cut-Extrude features: SW returns "ICE" (Insert Cut Extrude) on the
    # live binding; "Cut-Extrude" is kept for older SW versions that may
    # have used the human-readable name. Both map to the same logical
    # type. Verified empirically against SW 2026 via diag_typenames.py.
    # PR #10 documented the missing "ICE" entry as a known follow-up;
    # this is the fix.
    "ICE": "cut_extrude",
    "Cut-Extrude": "cut_extrude",
    "Chamfer": "chamfer",
    "Revolution": "boss_revolve",
    "RevCut": "cut_revolve",       # what SW returns (live, SW 2026)
    "CutRevolve": "cut_revolve",
    "Shell": "shell",
    "HoleWzd": "hole_wizard",
    "Sweep": "boss_sweep",
    "SweepCut": "cut_sweep",       # what SW returns (live, SW 2026)
    "CutSweep": "cut_sweep",
    "Blend": "boss_loft",
    "BlendCut": "cut_loft",
    "MoveFace": "move_face",
    "DelFace": "delete_face",
    "CombineBodies": "combine_bodies",
    "MoveCopyBody": "move_body",
    "SMBaseFlange": "sheet_metal_base",
    "SM3dBend": "sheet_metal_bend",
    "LPattern": "linear_pattern",
    "CirPattern": "circular_pattern",   # live, SW 2026
    "MirrorPattern": "mirror_feature",  # live, SW 2026
    "MBimport": "imported_body",   # a STEP/IGES/Parasolid import (live, SW 2026)
    # Dimensioned mates (assembly context). Distance/angle mates carry a D1
    # the conversational-edit loop must reach; coincident/concentric mates
    # have no dims and stay out of the dimension surface.
    "MateDistance": "mate_distance",
    "MateDistanceDim": "mate_distance",
    "MatePlanarAngleDim": "mate_angle",
    "MateAngular": "mate_angle",
}

# Canonical dimension names per feature type. SolidWorks names dimensions
# automatically when a feature is created (D1, D2, ...). Late-binding pywin32
# can't enumerate `IFeature.GetFirstDisplayDimension` (it's not exposed via
# IDispatch on modern SW), but `IModelDoc2.Parameter("D1@Feature")` works
# reliably. We probe the canonical names for each known feature type.
#
# This misses dimensions a user has manually renamed and sketch dimensions
# (which are accessed via the sketch, not the parent feature). That's fine
# for v1 — see 03-product-and-scope.md.
_DIM_CANDIDATES = {
    "Extrusion": ["D1", "D2"],     # depth, draft angle
    "Cut-Extrude": ["D1", "D2"],   # SW < 2024 (deprecated GetTypeName2 form)
    "ICE": ["D1", "D2"],           # SW 2024+ Cut-Extrude (Insert Cut Extrude)
    "Fillet": ["D1"],               # radius
    "Chamfer": ["D1", "D2"],        # distance, angle
    "Revolution": ["D1"],           # angle
    "RevCut": ["D1"],               # angle
    "CutRevolve": ["D1"],           # angle
    "Shell": ["D1"],                # wall thickness
    "HoleWzd": ["D1", "D2"],        # diameter, depth (both length, not angle)
    "Sweep": [],                    # sweeps don't have parametric dims —
                                    # geometry is fully driven by the
                                    # profile + path sketches
    "SweepCut": [],
    "CutSweep": [],
    "MateDistance": ["D1"],         # distance mate offset
    "MateDistanceDim": ["D1"],
    "MatePlanarAngleDim": ["D1"],   # angle mate angle
    "MateAngular": ["D1"],
}

# Dimensions in _DIM_CANDIDATES that SolidWorks stores as angles (radians) rather
# than lengths (meters). The dimension reader converts these to degrees instead
# of applying the meter→mm scaling. Anything not listed here is treated as a
# length. See _dimension_value_to_protocol_units.
_ANGLE_DIM_PARAMS = {
    ("Revolution", "D1"),    # revolve sweep angle
    ("RevCut", "D1"),        # cut-revolve sweep angle
    ("CutRevolve", "D1"),    # cut-revolve sweep angle
    ("Chamfer", "D2"),       # chamfer angle
    ("Extrusion", "D2"),     # extrusion draft angle
    ("Cut-Extrude", "D2"),   # cut-extrude draft angle
    ("ICE", "D2"),           # cut-extrude draft angle (SW 2024+ "ICE" type name)
    ("MatePlanarAngleDim", "D1"),  # angle mate
    ("MateAngular", "D1"),         # angle mate (older/variant type name)
}

# Same idea, keyed by the NORMALIZED Protocol-level Feature.type names the mock
# stores (the mock keeps values in Protocol units already — this set only
# labels them for list_dimensions). The live COM path labels via
# _ANGLE_DIM_PARAMS above, keyed by SW-native GetTypeName2 strings.
_ANGLE_DIMS_NORMALIZED = {
    ("boss_revolve", "D1"),
    ("cut_revolve", "D1"),
    ("chamfer", "A1"),
    ("mate_angle", "D1"),
}


_SKETCH_TOL_MM = 0.001
_SW_SKETCH_ARC = 1  # swSketchSegments_e.swSketchARC (circles too)


def _gap_mm(segment, getter: str, asked_mm: tuple[float, float]) -> float:
    """Distance from one of a sketch segment's points to where it was asked."""
    p = _com_get(segment, getter)
    return math.hypot(p.X / _M_PER_MM - asked_mm[0], p.Y / _M_PER_MM - asked_mm[1])


def _revolve_cut_args(angle_deg: float, reverse_direction: bool) -> tuple:
    """Arguments for IFeatureManager.FeatureRevolveCut2, in typelib order.

    The angle comes FIRST. Sending FeatureRevolve2's order here put True in the
    angle slot, which SW read as -1 rad: every cut came out at 302.7 degrees."""
    import math

    return (
        math.radians(angle_deg),      # 1  Angle
        bool(reverse_direction),      # 2  ReverseDir
        0.0,                          # 3  Angle2
        0,                            # 4  RevType (0 = one direction)
        0,                            # 5  Options
        True,                         # 6  UseFeatScope
        True,                         # 7  UseAutoSelect
        False,                        # 8  AssemblyFeatureScope
        False,                        # 9  AutoSelectComponents
        False,                        # 10 PropagateFeatureToParts
    )


def _dimension_value_to_protocol_units(
    value_native: float, type_str: str, dim_name: str
) -> float:
    """Convert a SolidWorks-native dimension value to Protocol units.

    SolidWorks stores lengths in meters and angles in radians. The Protocol
    surfaces lengths in millimeters and angles in degrees, so the conversion
    branches on whether (type_str, dim_name) is in _ANGLE_DIM_PARAMS.
    """
    import math

    if (type_str, dim_name) in _ANGLE_DIM_PARAMS:
        return math.degrees(value_native)
    return value_native / _M_PER_MM

# SolidWorks typelib metadata for the methods that pywin32 late binding can't
# marshall (because the typelib has BYREF or DISPATCH parameters that the
# dynamic dispatch path mishandles). We invoke these via _oleobj_.InvokeTypes
# directly using the DISPID + argTypes from the gen_py module. See solidworks
# typelib GUID below.
_SW_TYPELIB_GUID = "{83A33D31-27C5-11CE-BFD4-00400513BB57}"
_SW_TYPELIB_VERSION = (0, 34, 0)  # (lcid, major, minor)

# IModelDocExtension.SelectByID2 — DISPID 68 in the typelib.
_DISPID_SELECT_BY_ID2 = 68

# ISelectionMgr.CreateSelectData — DISPID 30 in the typelib. Returns ISelectData
# (VT_DISPATCH). Reachable only via InvokeTypes — late-binding dynamic dispatch
# raises "Member not found" on this method.
_DISPID_CREATE_SELECT_DATA = 30
_SELECT_BY_ID2_RET = (11, 0)  # VT_BOOL
_SELECT_BY_ID2_ARGS = (
    (8, 1),   # Name (BSTR)
    (8, 1),   # Type (BSTR)
    (5, 1),   # X (R8)
    (5, 1),   # Y (R8)
    (5, 1),   # Z (R8)
    (11, 1),  # Append (BOOL)
    (3, 1),   # Mark (I4)
    (9, 1),   # Callout (DISPATCH; null OK)
    (3, 1),   # SelectOption (I4)
)

# swEndConditions_e — used by FeatureExtrusion3.T1/T2 and FeatureCut4.T1/T2.
# Values verified against the swconst typelib (GUID 4687F359-...x0x34x0.py)
# and corroborated against api.solidworks.com / community sources.
_SW_END_COND_BLIND = 0
_SW_END_COND_THROUGH_ALL = 1
_SW_END_COND_UPTO_NEXT = 2  # legacy swEndCondThroughNext alias; NOT exposed —
                            # the user-facing "Up To Next" UI option
                            # maps to swEndCondUpToNext (=11), not this value.
_SW_END_COND_UPTO_SURFACE = 4
_SW_END_COND_OFFSET_FROM_SURFACE = 5
_SW_END_COND_MID_PLANE = 6        # symmetric: D1 is TOTAL depth, split equally
                                  # across both sides of the sketch plane.
                                  # Single FeatureCut4 call, Sd=True, T1=6.
_SW_END_COND_UPTO_BODY = 7
_SW_END_COND_THROUGH_ALL_BOTH = 9  # cut through everything in BOTH directions
                                   # from the sketch plane (single FeatureCut4
                                   # call, Sd=True, T1=9). DO NOT use Sd=False
                                   # with T1=T2=ThroughAll — that produces an
                                   # inverted/wrong cut volume in this binding
                                   # (the cut keeps the cylinder and removes
                                   # everything else).
_SW_END_COND_UP_TO_NEXT = 11      # the user-facing "Up To Next" UI
                                   # option (distinct from the legacy =2 alias
                                   # `_SW_END_COND_UPTO_NEXT`).

# Public end_condition strings accepted by extrude_cut. Conditions in
# _CUT_REFERENCE_END_CONDITIONS additionally require a `reference_name`
# (a face/plane/body entity name, pre-selected with Mark=32 before FeatureCut4):
#   "blind"               → cut a fixed depth on ONE side of the sketch plane
#   "through_all"         → cut through everything on ONE side of the sketch plane
#   "through_all_both"    → cut through everything on BOTH sides of the sketch plane
#   "mid_plane"           → cut symmetrically about the sketch plane (depth split equally)
#   "up_to_next"          → cut up to the next surface that intersects the cut profile
#   "up_to_surface"       → cut up to a named face/plane (requires reference_name)
#   "offset_from_surface" → cut up to an offset distance past a face (reference_name + depth)
#   "up_to_body"          → cut up to a named solid body (requires reference_name)
_CUT_REFERENCE_END_CONDITIONS = (
    "up_to_surface",
    "offset_from_surface",
    "up_to_body",
)
_VALID_CUT_END_CONDITIONS = (
    "blind",
    "through_all",
    "through_all_both",
    "mid_plane",
    "up_to_next",
) + _CUT_REFERENCE_END_CONDITIONS

# Maps the public end_condition strings to their FeatureCut4 T1 enum values.
_CUT_END_CONDITION_TO_T1 = {
    "blind":               _SW_END_COND_BLIND,
    "through_all":         _SW_END_COND_THROUGH_ALL,
    "through_all_both":    _SW_END_COND_THROUGH_ALL_BOTH,
    "mid_plane":           _SW_END_COND_MID_PLANE,
    "up_to_next":          _SW_END_COND_UP_TO_NEXT,
    "up_to_surface":       _SW_END_COND_UPTO_SURFACE,
    "offset_from_surface": _SW_END_COND_OFFSET_FROM_SURFACE,
    "up_to_body":          _SW_END_COND_UPTO_BODY,
}

# swBodyType_e — used by IPartDoc.GetBodies2(BodyType, OnlyVisible).
_SW_BODY_TYPE_SOLID = 0

# Mark value for end-condition reference geometry on FeatureCut4 — face, plane,
# vertex, or body that the cut terminates against.
_SW_MARK_REF_GEOMETRY = 32

# Mark value for Feature Scope body pre-selection (UseAutoSelect=False path).
# Verified empirically against SW 2024: Mark=8 is what FeatureCut4
# actually honors. Community docs (cadbooster.com, "Selections in the SW API
# part 8") claim Mark=1 — that fails in this binding/version. Marks 1, 2, 4,
# and 16 all produce FeatureCut4 returning None; only Mark=8 succeeds.
_SW_MARK_FEATURE_SCOPE_BODY = 8

# swStartConditions_e — used by FeatureExtrusion3 / FeatureCut4 T0.
_SW_START_SKETCH_PLANE = 0
_SW_START_OFFSET = 3  # swStartOffset: begin the cut a distance off the sketch plane
# Public start-condition vocabulary (kept small: sketch-plane default + offset, the
# one needed to carve a mid-body band without an interior reference plane).
_VALID_START_CONDITIONS = ("sketch_plane", "offset")
_START_CONDITION_TO_T0 = {
    "sketch_plane": _SW_START_SKETCH_PLANE,
    "offset": _SW_START_OFFSET,
}

# swRefPlaneReferenceConstraint_e — flag values for InsertRefPlane's
# Constraint1 argument. Verified live against SW 2024 by sweeping
# values 1..64 and observing where the resulting plane actually lands when
# called as InsertRefPlane(constraint, distance_m, 0, 0.0, 0, 0.0):
#   - 1, 2, 3, 16, 32, 64 → InsertRefPlane returns None (rejected)
#   - 4 → plane created BUT at distance=0 from source (coincident; the
#         offset arg is silently ignored). This is what the prior
#         "verified empirically" comment claimed was offset, and was the
#         bug behind every reference-plane cut landing on the source-plane
#         face instead of the offset face.
#   - 8 → plane created AT the requested offset distance. THIS is the
#         correct flag for parallel-offset reference planes.
_SW_REF_PLANE_OFFSET = 8     # offset/distance constraint (verified live)

# swRefPlaneReferenceConstraint_OptionFlip = 0x100 (256) — OR into the
# constraint to place the plane on the NEGATIVE-normal side. The 2026-06
# assembly campaign proved the previous value (64) wrong: 64 is
# ..._Project (0x40), which SW silently ignores in a plane-offset context,
# so ±offset produced identical planes on the positive side. 256 comes from
# the swRefPlaneReferenceConstraints_e typelib enum (Parallel=1,
# Perpendicular=2, Coincident=4, Distance=8, Angle=16, Tangent=32,
# Project=64, MidPlane=128, OptionFlip=256, OptionOriginOnCurve=512).
_SW_REF_PLANE_FLIP = 256

# swAxisType_e — used by IModelDoc2.InsertAxis2 (NOT FeatureManager — verified
# live against SW 2024: InsertAxis2 lives on IModelDoc2, not
# IFeatureManager). Type=1 with one or two pre-selected references creates
# the axis. Empirically Type=1 with two planes selected creates the axis at
# their intersection (the "two-plane intersection" case in the SW UI).
# Returns Boolean (success), not IFeature — the new axis is appended to the
# feature tree and must be located by enumeration after the call.
_SW_REF_AXIS_TYPE_ONE_OBJECT = 1

# swFeatureNameID_e — used by IFeatureManager.CreateDefinition. Verified
# empirically on SW 2024 by enumerating valid input integers and
# probing the resulting feature-data object's properties.
_SW_FM_CIR_PATTERN = 5    # has Spacing/TotalInstances/EqualSpacing
_SW_FM_L_PATTERN = 6      # has D1Spacing/D1TotalInstances

# IEdge / ICurve / IVertex DISPIDs — verified empirically on SW 2024
# via _oleobj_.GetIDsOfNames probing. Late binding can't expose any of these
# directly ("Member not found"), but DISPID + InvokeTypes works.
_DISPID_IEDGE_GET_CURVE = 1
_DISPID_IEDGE_GET_START_VERTEX = 11
_DISPID_IEDGE_GET_END_VERTEX = 13
_DISPID_ICURVE_IS_LINE = 5
_DISPID_ICURVE_IS_CIRCLE = 4
# ICurve.CircleParams — property-get returning [Cx,Cy,Cz, Ax,Ay,Az, R] (meters,
# axis unit). DISPID is probed lazily via GetIDsOfNames the first time a circle
# edge is read, then cached here, because the value can differ across SW
# builds. Verified live on SW 2026 (dispid=2): a Ø30 edge returns R=0.015.
# Sentinel states: None = not yet probed, -1 = unreachable on this binding
# (degrade — circle center/radius stay None, callers fall back to edge_indices).
_DISPID_ICURVE_CIRCLE_PARAMS: int | None = None

# IFace2 / ISurface DISPIDs — same wall as the IEdge family. Late binding
# raises "Member not found" on every method-style call (e.g.
# `face.GetSurface`, `surf.IsPlane`); DISPID + InvokeTypes works. Probed
# empirically on SW 2024 via _oleobj_.GetIDsOfNames against a
# block face. Used by list_faces for the face-type / normal / area
# fallback that Milestone 2b couldn't reach.
_DISPID_IFACE_GET_SURFACE = 3
_DISPID_IFACE_NORMAL = 1     # property-get (DISPATCH_PROPERTYGET = 2)
_DISPID_IFACE_GET_AREA = 54
_DISPID_IFACE_GET_UV_BOUNDS = 9
_DISPID_IFACE_GET_FEATURE = 6  # the feature that made the face; live on SW 2026
_DISPID_ISURFACE_IS_PLANE = 6
_DISPID_ISURFACE_IS_CYLINDER = 7
_DISPID_ISURFACE_IS_CONE = 8
_DISPID_ISURFACE_IS_SPHERE = 10
# ISurface.CylinderParams — property-get returning [Ox,Oy,Oz, Ax,Ay,Az, R]
# (meters, axis unit) for a cylindrical face, mirroring ICurve.CircleParams.
# Lazy-probed via GetIDsOfNames the first time a cylindrical face is read, then
# cached (value can differ across SW builds). Sentinels: None = not yet probed,
# -1 = unreachable on this binding (degrade — radius_mm/axis stay None; Phase A
# feature-tree presence still works). NOT verified live yet — see PR smoke note.
_DISPID_ISURFACE_CYLINDER_PARAMS: int | None = None
# ISurface.ConeParams — same probe/sentinel scheme. Cone AXES feed the
# chamfered-rim fix: a bore's entry chamfer is a CONICAL face, and without its
# axis the bore's cylindrical span reads "stops short of the body" -> a through
# hole is misreported blind.
_DISPID_ISURFACE_CONE_PARAMS: int | None = None

# IComponent2.GetBody — DISPID 6 (verified live, SW 2026 via GetIDsOfNames).
# Same wall as the IEdge/IFace family: late binding raises "Member not found" when
# GetBody is invoked BY NAME (comp.GetBody()), even though GetIDsOfNames resolves
# the DISPID — so the component BODY (needed for face-position mate resolution) must
# go through DISPID + InvokeTypes. The body comes back in the component's LOCAL
# frame, which is exactly what _face_at_position classifies. (GetBody2 isn't a member
# of IComponent2 here — "Unknown name"; GetModelDoc2 hits the same name-invoke wall.)
_DISPID_ICOMPONENT2_GET_BODY = 6

# IModelDoc2.FeatureChamfer — DISPID 65583 in this binding (verified live
# via GetIDsOfNames). Late-binding `model.FeatureChamfer(...)` rejects
# arg-count variants ("Parameter not optional"), so we go through DISPID +
# InvokeTypes. Signature: (Width R8, Angle R8, Flip BOOL) → void.
# This is the legacy 3-arg distance-angle chamfer; the newer
# FeatureChamferType (DISPID 65888) adds a swChamferType_e arg but isn't
# needed for v1 (45° distance-angle covers ~99% of cases).
_DISPID_FEATURE_CHAMFER = 65583

# IFeatureManager.FeatureFillet3 — DISPID 234 in this binding (verified live
# via GetIDsOfNames). Late-binding `fm.FeatureFillet3(...)` rejects the
# trailing None args ("Parameter not optional"), so we go through DISPID +
# InvokeTypes with explicit (VT_VARIANT, 1) slots for the 7 array args.
# Signature: (Options I4, R1 R8, R2 R8, Rho R8, Ftyp I4, OverflowType I4,
# ConicRhoType I4, Radii V, Dist2Arr V, RhoArr V, SetBackDistances V,
# PointRadiusArray V, PointDist2Array V, PointRhoArray V) → IFeature.
_DISPID_FEATURE_FILLET3 = 234

# swFeatureFilletOptions_e bitfield — argument to IFeatureManager.FeatureFillet3
# Options. 195 = (1: tangent propagation) + (2: uniform radius) + (64?: other) +
# (128: keep features). Verified live: produces a clean constant-radius fillet
# matching the SW UI default.
_SW_FILLET_OPTIONS_DEFAULT = 195
_SW_FILLET_OPTIONS_NO_TANGENT_PROP = 194  # same as default minus tangent prop bit
_SW_FILLET_TYPE_SIMPLE = 0   # swFeatureFilletType_e: simple constant-radius

# swSketchSlotCreationType_e — used by ISketchManager.CreateSketchSlot.
# 0 = straight slot defined by two endpoints + width.
_SW_SLOT_TYPE_STRAIGHT = 0
_SW_SLOT_LENGTH_TYPE_LENGTH = 0  # vs CenterToCenter

# IFeatureManager.HoleWizard5 — DISPID 222 in this binding (verified live
# via GetIDsOfNames). 27 args; the typelib sig has EndType as VT_I2 (short
# int), all 12 Value* args + Diameter/Depth/Length as VT_R8 (R8), and
# trailing 6 BOOL args. Empirical via gen_py at
# Temp\gen_py\3.14\83A33D31-...x0x34x0.py:23343 — DO NOT change the
# arg-types tuple without re-running scripts/diag_holewizard*.py first.
# Late binding via fm.HoleWizard5(...) silently mismarshals EndType; we
# always go via DISPID + InvokeTypes.
_DISPID_HOLE_WIZARD5 = 222
_HOLE_WIZARD5_RET = (9, 0)  # VT_DISPATCH (IFeature)
_HOLE_WIZARD5_ARGS = (
    (3, 1), (3, 1), (3, 1), (8, 1),  # GenericHoleType, StandardIndex, FTI, SSize
    (2, 1),                           # EndType (VT_I2!)
    (5, 1), (5, 1), (5, 1),           # Diameter, Depth, Length
    (5, 1), (5, 1), (5, 1), (5, 1),   # Value1-4
    (5, 1), (5, 1), (5, 1), (5, 1),   # Value5-8
    (5, 1), (5, 1), (5, 1), (5, 1),   # Value9-12
    (8, 1),                           # ThreadClass
    (11, 1), (11, 1), (11, 1),        # RevDir, FeatureScope, AutoSelect
    (11, 1), (11, 1), (11, 1),        # AssemblyFeatureScope, AutoSelectComponents, PropagateFeatureToParts
)

# swWzdGeneralHoleTypes_e — verified against the swconst typelib at
# Temp\gen_py\3.14\4687F359-...x0x34x0.py. NOTE: earlier web research had
# wrong values for Tap/PipeTap; the typelib is authoritative. Only the
# values the tool surface uses are mirrored here. Do NOT add swWzdHole (=2,
# plain drilled / clearance): it DOES NOT WORK via API on the SW 2026
# install (verified empirically against all FTI 0..250) — use
# add_bolt_circle / extrude_cut instead for clearance through-holes.
_SW_WZD_COUNTERBORE = 0
_SW_WZD_COUNTERSINK = 1
_SW_WZD_TAP = 4           # tapped (threaded) hole — verified live with FTI=147

# swWzdHoleStandards_e — verified from the typelib.
_SW_STANDARD_ISO = 8

# swWzdHoleStandardFastenerTypes_e — ISO Metric subset, from typelib. Every
# (type, size) pair in _HOLE_WIZARD_SIZES was made and measured on SW 2026.
_SW_FTI_ISO_TAPPED_HOLE = 147
_SW_FTI_ISO_SOCKET_HEAD_CAP = 139  # socket-head cap screw, ISO 4762
_SW_FTI_ISO_PAN_HEAD = 138         # swStandardISOPan
_SW_FTI_ISO_CTSK_FLAT_HEAD = 141   # swStandardISOCTSKFlatHead

# Friendly hole_type → (GenericHoleType, FastenerTypeIndex).
_HOLE_TYPE_TO_SW = {
    "tap":             (_SW_WZD_TAP,         _SW_FTI_ISO_TAPPED_HOLE),
    "counterbore":     (_SW_WZD_COUNTERBORE, _SW_FTI_ISO_SOCKET_HEAD_CAP),
    "counterbore_pan": (_SW_WZD_COUNTERBORE, _SW_FTI_ISO_PAN_HEAD),
    "countersink":     (_SW_WZD_COUNTERSINK, _SW_FTI_ISO_CTSK_FLAT_HEAD),
}
_VALID_HOLE_TYPES = tuple(_HOLE_TYPE_TO_SW.keys())

# ISO Metric fastener sizes hole_wizard supports per type. The string goes to
# HoleWizard5 verbatim; the SW Toolbox database resolves the head recess.
_HEAD_SIZES = ("M2", "M2.5", "M3", "M4", "M5", "M6", "M8", "M10")
_HOLE_WIZARD_SIZES = {
    "tap": (*_HEAD_SIZES, "M12"),
    "counterbore": _HEAD_SIZES,
    "counterbore_pan": _HEAD_SIZES,
    "countersink": _HEAD_SIZES,
}

# ISO Metric bore-diameter lookup, indexed by (hole_type, size).
# Single source of truth for both the hole_wizard mock (which fills in
# synthetic dimensions when IWizardHoleFeatureData2 is unreachable in
# late binding) and the add_drill_pattern composite (which uses these
# to compute the circle radius before extrude_cut, since SW Toolbox
# lookups don't fire on raw cuts).
# Sources: ISO 2306 (tap drills, coarse pitch), ISO 273 (clearance, medium
# fit). A counterbore's or countersink's through-bore IS the clearance hole
# for that screw size.
_ISO_TAP_DRILL_MM = {
    "M2": 1.6, "M2.5": 2.05, "M3": 2.5, "M4": 3.3, "M5": 4.2, "M6": 5.0,
    "M8": 6.8, "M10": 8.5, "M12": 10.2,
}
_ISO_CLEARANCE_MM = {
    "M2": 2.4, "M2.5": 2.9, "M3": 3.4, "M4": 4.5, "M5": 5.5, "M6": 6.6,
    "M8": 9.0, "M10": 11.0, "M12": 13.5,
}
_ISO_HOLE_BORE_MM = {
    **{("tap", size): d for size, d in _ISO_TAP_DRILL_MM.items()},
    **{("clearance", size): d for size, d in _ISO_CLEARANCE_MM.items()},
    **{
        (kind, size): _ISO_CLEARANCE_MM[size]
        for kind in ("counterbore", "counterbore_pan", "countersink")
        for size in _HOLE_WIZARD_SIZES[kind]
    },
}
# Depth of the screw-head recess SW cuts for each size (mm), measured on SW 2026.
# Only for refusing a blind hole that is shallower: SW cuts the full recess
# anyway and leaves a pillar standing in it, without an error.
_HEAD_RECESS_DEPTH_MM = {
    kind: dict(zip(_HEAD_SIZES, depths))
    for kind, depths in {
        "counterbore": (2.4, 2.9, 3.4, 4.4, 5.4, 6.4, 8.6, 10.6),
        "counterbore_pan": (1.6, 2.1, 2.4, 3.1, 3.7, 4.6, 6.0, 7.5),
        "countersink": (1.0, 1.3, 1.45, 2.45, 2.45, 3.0, 4.15, 4.5),
    }.items()
}


def _require_hole_depth(hole_type: str, size: str, end_condition: str, depth_mm: float) -> None:
    """Blind holes need a depth, and one that clears the screw-head recess."""
    if end_condition != "blind":
        return
    if depth_mm <= 0:
        raise ValueError("depth_mm must be positive when end_condition='blind'")
    recess = _HEAD_RECESS_DEPTH_MM.get(hole_type, {}).get(size, 0.0)
    if depth_mm <= recess:
        raise ValueError(
            f"depth_mm={depth_mm} is not deeper than the {size} {hole_type} recess "
            f"({recess} mm). depth_mm is the TOTAL depth, recess included: go "
            "deeper, or use end_condition='through_all'."
        )


def _hole_positions_on_face(
    positions_mm: list | None,
    centroid_mm: list[float],
    normal: list[float] | None,
    box_mm: list[float] | None,
) -> list[list[float]]:
    """The hole centers, in part coordinates. Default: the face's centroid.

    Refuses a point off the face's plane or outside its bounding box, and repeated
    points, so a wrong coordinate is an error and never a hole somewhere else."""
    if positions_mm is None:
        return [[float(v) for v in centroid_mm]]
    if not isinstance(positions_mm, (list, tuple)) or not positions_mm:
        raise ValueError("positions_mm must be a non-empty list of [x, y, z] points")
    out: list[list[float]] = []
    for i, p in enumerate(positions_mm):
        if not isinstance(p, (list, tuple)) or len(p) != 3:
            raise ValueError(
                f"positions_mm[{i}] must be [x, y, z] in part coordinates; got {p!r}"
            )
        q = [float(v) for v in p]
        if normal is not None:
            off = sum((q[k] - float(centroid_mm[k])) * normal[k] for k in range(3))
            if abs(off) > 0.01:
                raise ValueError(
                    f"positions_mm[{i}]={q} is {abs(off):.3f} mm off the plane of "
                    f"the face at {list(centroid_mm)}"
                )
        if box_mm is not None and any(
            not box_mm[k] - 0.01 <= q[k] <= box_mm[k + 3] + 0.01 for k in range(3)
        ):
            raise ValueError(
                f"positions_mm[{i}]={q} is outside the face at {list(centroid_mm)}"
            )
        if any(max(abs(a - b) for a, b in zip(q, r)) < 0.01 for r in out):
            raise ValueError(f"positions_mm[{i}]={q} repeats an earlier position")
        out.append(q)
    return out


# Backward-compat alias — kept so existing hole_wizard mock code works
# without a same-PR rename. New code should use _ISO_HOLE_BORE_MM.
_MOCK_HOLE_DIAMETER_MM = _ISO_HOLE_BORE_MM

# HoleWizard5: "not specified, use the standard's value". 0.0 is NOT a default —
# SW takes it literally: a tap with Diameter 0.0 is cut at 25.4 mm whatever the
# size, and a counterbore with ScrewFit 0.0 gets a close-fit bore. Live, SW 2026.
_HOLE_WIZARD_UNSET = -1.0
# swWzdHoleCosmeticThreadTypes_e. SW's own default (None = 0) bores the threaded
# length out to the NOMINAL size; with a cosmetic thread the hole stays at tap drill.
_SW_COSMETIC_THREAD_WITH_CALLOUT = 1


def _hole_wizard5_args(
    hole_type: str, size: str, end_condition: str, depth_mm: float, thread_class: str
) -> tuple:
    """The 27 HoleWizard5 arguments, in order. The bore diameter is always sent,
    so the hole cut is the one reported; the rest is left to the standard, except
    a blind tap's thread depth: the standard 2 x nominal, capped at the hole depth."""
    generic_hole_type, fastener_type_index = _HOLE_TYPE_TO_SW[hole_type]
    blind = end_condition == "blind"
    values = [_HOLE_WIZARD_UNSET] * 12  # Value1-12; meaning depends on hole type
    if hole_type == "tap":
        if blind:
            values[0] = min(2.0 * float(size[1:]), float(depth_mm)) * _M_PER_MM
        values[6] = float(_SW_COSMETIC_THREAD_WITH_CALLOUT)
    return (
        generic_hole_type,                       # 1  GenericHoleType
        _SW_STANDARD_ISO,                        # 2  StandardIndex (ISO)
        fastener_type_index,                     # 3  FTI
        size,                                    # 4  SSize ("M8" etc.)
        _SW_END_COND_BLIND if blind else _SW_END_COND_THROUGH_ALL,  # 5 (VT_I2)
        _ISO_HOLE_BORE_MM[(hole_type, size)] * _M_PER_MM,           # 6 Diameter (m)
        float(depth_mm) * _M_PER_MM if blind else _HOLE_WIZARD_UNSET,  # 7 Depth (m)
        _HOLE_WIZARD_UNSET,                      # 8  Length (slot only)
        *values,                                 # 9-20 Value1-12
        thread_class if hole_type == "tap" else "",  # 21 ThreadClass
        False,                                   # 22 RevDir
        True,                                    # 23 FeatureScope
        True,                                    # 24 AutoSelect
        False,                                   # 25 AssemblyFeatureScope
        False,                                   # 26 AutoSelectComponents
        False,                                   # 27 PropagateFeatureToParts
    )

# IFeatureManager.InsertProtrusionSwept4 — DISPID 256, 20 args. Verified
# from gen_py at Temp\gen_py\3.14\83A33D31-...x0x34x0.py:24342. Late
# binding may work for 20 scalar args, but we go through DISPID +
# InvokeTypes for consistency with other multi-arg patterns.
# Pre-selection: profile sketch at Mark=1, path sketch at Mark=4 (per
# SW recorded-macro convention). Both sketches must be created before
# the call.
_DISPID_INSERT_PROTRUSION_SWEPT4 = 256
_INSERT_PROTRUSION_SWEPT4_RET = (9, 0)
_INSERT_PROTRUSION_SWEPT4_ARGS = (
    (11, 1), (11, 1), (3, 1), (11, 1),  # Propagate, Alignment, TwistCtrlOption, KeepTangency
    (11, 1), (3, 1), (3, 1),             # BAdvancedSmoothing, StartMatchingType, EndMatchingType
    (11, 1), (5, 1), (5, 1), (3, 1),     # IsThinBody, Thickness1, Thickness2, ThinType
    (3, 1), (11, 1), (11, 1), (11, 1),   # PathAlign, Merge, UseFeatScope, UseAutoSelect
    (5, 1), (11, 1), (11, 1), (5, 1),    # TwistAngle, BMergeSmoothFaces, CircularProfile, CircularProfileDiameter
    (3, 1),                              # Direction
)

# IFeatureManager.InsertCutSwept5 — DISPID 257, 22 args. Same shape as
# InsertProtrusionSwept4 minus Merge, plus AssemblyFeatureScope /
# AutoSelectComponents / PropagateFeatureToParts.
_DISPID_INSERT_CUT_SWEPT5 = 257
_INSERT_CUT_SWEPT5_RET = (9, 0)
_INSERT_CUT_SWEPT5_ARGS = (
    (11, 1), (11, 1), (3, 1), (11, 1),  # Propagate, Alignment, TwistCtrlOption, KeepTangency
    (11, 1), (3, 1), (3, 1),             # BAdvancedSmoothing, StartMatchingType, EndMatchingType
    (11, 1), (5, 1), (5, 1), (3, 1),     # IsThinBody, Thickness1, Thickness2, ThinType
    (3, 1), (11, 1), (11, 1),            # PathAlign, UseFeatScope, UseAutoSelect
    (5, 1), (11, 1),                     # TwistAngle, BMergeSmoothFaces
    (11, 1), (11, 1), (11, 1),           # AssemblyFeatureScope, AutoSelectComponents, PropagateFeatureToParts
    (11, 1), (5, 1),                     # CircularProfile, CircularProfileDiameter
    (3, 1),                              # Direction
)

# The 3 default planes. A document names them in the language it was made in, so
# the live driver finds them by their place in the feature tree (see
# WinComSolidWorksClient._plane_candidates); these are the English names.
_DEFAULT_PLANES = ("front", "top", "right")  # their order in every feature tree
_PLANE_SYNONYMS = {
    "front": ("Front Plane", "Front"),
    "top":   ("Top Plane", "Top"),
    "right": ("Right Plane", "Right"),
}

# Every spelling of the 3 default planes, lowercased; the mock validates against it.
_PLANE_NAME_ALIASES = frozenset(
    set(_PLANE_SYNONYMS)
    | {c.lower() for cands in _PLANE_SYNONYMS.values() for c in cands}
)


def _default_plane_key(name: str) -> str | None:
    """"front" / "top" / "right" when the name means a default plane, else None."""
    key = (name or "").strip().lower().removesuffix(" plane")
    return key if key in _PLANE_SYNONYMS else None


def _plane_name_candidates(name: str) -> list[str]:
    """Ordered selection candidates for a plane name: the English names when it means
    a default plane, then the raw name itself (covers user-named planes like "Plane1"
    and a document's own names)."""
    candidates = list(_PLANE_SYNONYMS.get(_default_plane_key(name), ()))
    if name and name.lower() not in (c.lower() for c in candidates):
        candidates.append(name)
    return candidates

# Sketch geometric-relation map: public name -> the SW SketchAddConstraints
# constant string. SketchAddConstraints applies the named relation to the
# current selection. _ARITY is how many sketch entities each relation needs
# (1 for self-relations like horizontal/vertical/fix, 2 for between-entity).
_SKETCH_RELATION_MAP = {
    "horizontal": "sgHORIZONTAL2D",
    "vertical": "sgVERTICAL2D",
    "coincident": "sgCOINCIDENT",
    "tangent": "sgTANGENT",
    "equal": "sgEQUAL",
    "fix": "sgFIX",
}
_SKETCH_RELATION_ARITY = {
    "horizontal": 1,
    "vertical": 1,
    "fix": 1,
    "coincident": 2,
    "tangent": 2,
    "equal": 2,
}

# Feature-tree "rollback" is implemented via IFeature.SetSuppression2 (suspend /
# restore), NOT IFeatureManager.EditRollback. Live probing on SW 2026
# (tools/com_probe*.py) showed EditRollback(action, name) returns True but
# leaves the rollback bar in place (no-op) for every action code, and
# GetRollbackBarPosition isn't exposed to detect the no-op. SetSuppression2
# suspends the feature the same visible way and verifies via IsSuppressed.
# swFeatureSuppressionAction_e: swSuppressFeature=0 / swUnSuppressFeature=1.
# swInConfigurationOpts_e: swThisConfiguration=1.


# IAssemblyDoc.AddMate3 — DISPID 111 in the typelib. 13 args, last BYREF OUT.
_DISPID_ADD_MATE3 = 111
_ADD_MATE3_RET = (9, 0)  # VT_DISPATCH (IMate2)
_ADD_MATE3_ARGS = (
    (3, 1),    # MateType (I4)
    (3, 1),    # AlignType (I4)
    (11, 1),   # Flip (BOOL)
    (5, 1), (5, 1), (5, 1),  # Distance, upper, lower (R8)
    (5, 1), (5, 1),          # GearRatioNum, Denom (R8)
    (5, 1), (5, 1), (5, 1),  # Angle, upper, lower (R8)
    (11, 1),                  # ForPositioningOnly (BOOL)
    (16387, 2),               # ErrorStatus (BYREF I4 OUT)
)


def _com_get(obj, name: str):
    """A no-arg COM getter that may return an OBJECT.

    Late binding hands back the object already, and `_call` would then call it
    again (its default member) and raise "Member not found"."""
    value = getattr(obj, name)
    if hasattr(value, "_oleobj_") or not callable(value):
        return value
    return value()


def _wrap_com(obj):
    """A usable object from a bare COM pointer (anything else is returned)."""
    if not hasattr(obj, "Invoke"):
        return obj
    from win32com.client import Dispatch

    return Dispatch(obj)


def _call(maybe_method):
    """Invoke a no-arg COM method, or return its already-evaluated value.

    pywin32's late binding (which we have to use because SolidWorks' top-level
    Application object can't automate makepy) exposes no-arg COM methods as
    properties: `obj.GetTitle` returns the string directly. Under early
    binding, the same access returns a method. This helper accepts either form
    so call sites stay readable: `_call(model.GetTitle)`.
    """
    return maybe_method() if callable(maybe_method) else maybe_method


def _same_doc_path(a: str, b: str) -> bool:
    """True when two document paths name the same file the way SolidWorks sees
    it: Windows semantics (case-insensitive, `/` == `\\`, `..` collapsed) even
    on a non-Windows dev box, since SW paths are always Windows paths."""
    import ntpath

    def _norm(p: str) -> str:
        return ntpath.normcase(ntpath.normpath(str(p).strip()))

    return bool(a) and bool(b) and _norm(a) == _norm(b)


def _feature_name_or(com_feature, fallback: str) -> str:
    """Read IFeature.Name defensively, falling back to a placeholder.

    Used right after a feature is successfully created: a failed name read
    must not turn that success into an exception.
    """
    try:
        return str(_call(com_feature.Name))
    except Exception:
        return fallback


def _invoke_dispid(obj, member: str, default_dispid: int, flags: int = 1):
    """Invoke a COM member pywin32 late binding can't reach by name.

    Several SW interfaces hit the "Member not found" name-invoke wall
    (IComponent2.GetBody, IFeature.GetSpecificFeature2 on newer mate types,
    IMateEntity2.ReferenceComponent, ...) even though GetIDsOfNames resolves
    their DISPID. This is the ONE copy of the DISPID+InvokeTypes+Dispatch
    ceremony: resolve the DISPID by name (falling back to the verified-live
    `default_dispid`), invoke with `flags` (1 = DISPATCH_METHOD,
    2 = DISPATCH_PROPERTYGET) expecting a VT_DISPATCH return, and wrap the
    result in a dynamic dispatch. Returns None when every route fails.
    """
    try:
        ole = obj._oleobj_
    except Exception:
        return None
    dispid = default_dispid
    try:
        dispid = ole.GetIDsOfNames(0, member)
    except Exception:
        pass
    for did in dict.fromkeys((dispid, default_dispid)):
        try:
            raw = ole.InvokeTypes(did, 0, flags, (9, 0), ())
        except Exception:
            continue
        if raw is not None:
            try:
                import win32com.client.dynamic
                return win32com.client.dynamic.Dispatch(raw)
            except Exception:
                return raw
    return None


# HRESULTs that mean "the SolidWorks COM channel is dead" — the process was
# killed, crashed, or the RPC channel was torn down. When we see one of these
# the cached `self._sw` handle is stale and must be dropped + reacquired via a
# fresh GetActiveObject. Distinct from ordinary API failures (a feature call
# returning None, a bad selection): those are NOT retried, only a dead channel
# is. Kept permissive on purpose; narrow against live evidence (a kill-test
# logs the exact code SW 2026 emits) rather than guessing it away.
#   0x800706BA RPC_S_SERVER_UNAVAILABLE  — server process gone
#   0x80010108 RPC_E_DISCONNECTED        — object disconnected from clients
#   0x800706BE RPC_S_CALL_FAILED         — the remote call failed mid-flight
_DEAD_COM_HRESULTS = frozenset({0x800706BA, 0x80010108, 0x800706BE})


def _is_dead_com(exc: Exception) -> bool:
    """True if `exc` is a pywin32 COM error signalling a dead SW channel.

    pythoncom.com_error carries the HRESULT either as `.hresult` (newer
    pywin32) or as the first element of `.args` (older). We check both and
    compare against `_DEAD_COM_HRESULTS`. Any non-COM exception, or a COM
    error with a different HRESULT, returns False so the caller re-raises
    instead of masking a real bug as a reconnect.
    """
    try:
        import pythoncom

        if not isinstance(exc, pythoncom.com_error):
            return False
    except Exception:
        return False
    hr = getattr(exc, "hresult", None)
    if hr is None and exc.args:
        hr = exc.args[0]
    if not isinstance(hr, int):
        return False
    # HRESULTs are signed 32-bit in some pywin32 paths; normalise to unsigned.
    return (hr & 0xFFFFFFFF) in _DEAD_COM_HRESULTS


# "SW is alive but can't take this call right now" (modal dialog, long rebuild).
#   0x80010001 RPC_E_CALL_REJECTED, 0x8001010A RPC_E_SERVERCALL_RETRYLATER
_BUSY_COM_HRESULTS = frozenset({0x80010001, 0x8001010A})


def _handle_is_dead(sw: object) -> bool:
    """True if a cached Application handle no longer reaches SolidWorks.

    Asks the raw IDispatch for a name the Application always has. This can't be
    done through the pywin32 wrapper: `CDispatch.__getattr__` swallows the COM
    error of a failed name lookup and raises a bare AttributeError, so a dead
    channel looks like a missing member and `_is_dead_com` never sees it. Any
    failure other than "busy" means the handle is unusable. No side effects.
    """
    ole = getattr(sw, "_oleobj_", None)
    if ole is None:
        return False
    try:
        ole.GetIDsOfNames("ActiveDoc")
    except Exception as exc:  # noqa: BLE001
        hr = getattr(exc, "hresult", None)
        return not (isinstance(hr, int) and (hr & 0xFFFFFFFF) in _BUSY_COM_HRESULTS)
    return False


_VALID_COMPONENT_STATES = ("suppressed", "resolved", "lightweight")

# Maps a face-position string to (axis, sign) in the component's LOCAL frame.
# "top" = +Y normal (standard SW convention with Y up in the Front plane sketch),
# "front" = -Z normal (the original sketch face for an extrusion in +Z direction).
# These conventions assume simple box-part geometry; rotated components in the
# assembly may need the LLM to specify the "world" frame instead — currently
# unsupported.
_FACE_POSITIONS = {
    "top":    ("Y", +1),
    "bottom": ("Y", -1),
    "right":  ("X", +1),
    "left":   ("X", -1),
    "front":  ("Z", -1),
    "back":   ("Z", +1),
}
_VALID_FACE_POSITIONS = tuple(_FACE_POSITIONS.keys())
# Reverse map for failure diagnosis: (axis, sign) -> position name.
_POSITION_BY_AXIS_SIGN = {v: k for k, v in _FACE_POSITIONS.items()}

# For each face position, the opposite-direction face on the same axis.
_OPPOSITE_FACE = {
    "top": "bottom", "bottom": "top",
    "right": "left", "left": "right",
    "back": "front", "front": "back",
}

# For each axis, the (-direction, +direction) face names.
_AXIS_FACES = {
    "X": ("left", "right"),
    "Y": ("bottom", "top"),
    "Z": ("front", "back"),
}


def _validate_stack_face_pair(face1: str, face2: str) -> None:
    """For stacking, the two faces must be on opposite ends of the same axis.

    Raises ValueError with a clear message if not.
    """
    for fp in (face1, face2):
        if fp not in _VALID_FACE_POSITIONS:
            raise ValueError(
                f"face_position must be one of {_VALID_FACE_POSITIONS}; got {fp!r}"
            )
    if _OPPOSITE_FACE[face1] != face2:
        raise ValueError(
            f"For stacking, faces must be opposite ends of the same axis "
            f"(e.g., 'top' + 'bottom'). Got {face1!r} + {face2!r}."
        )


def _resolve_component_state(
    suppressed: bool | None, state: str | None
) -> str:
    """Resolve the desired component state from `state` (string) and `suppressed`
    (legacy bool). Exactly one must be specified.

    Returns one of "suppressed" | "resolved" | "lightweight".
    """
    if state is not None and suppressed is not None:
        raise ValueError(
            "Pass either `state` or `suppressed`, not both. "
            f"Got state={state!r}, suppressed={suppressed!r}."
        )
    if state is not None:
        if state not in _VALID_COMPONENT_STATES:
            raise ValueError(
                f"state must be one of {_VALID_COMPONENT_STATES}; got {state!r}"
            )
        return state
    if suppressed is None:
        raise ValueError(
            "Must specify either `state` or `suppressed`."
        )
    return "suppressed" if suppressed else "resolved"


# End conditions for which depth_mm is required and must be positive.
# - blind: total cut depth on one side of the sketch plane.
# - mid_plane: total depth, split equally across both sides of the sketch plane.
# - offset_from_surface: the offset distance past the reference face.
_CUT_END_CONDITIONS_REQUIRING_DEPTH = ("blind", "mid_plane", "offset_from_surface")


# Global-variable / equation helpers. SW models equations as text strings with
# the LHS variable name in double quotes and an optional unit suffix on the RHS:
#   '"A" = 81mm'       (length, mm)
#   '"A" = 25deg'      (angle, degrees)
#   '"Factor" = 0.75'  (dimensionless)
_VALID_GLOBAL_VARIABLE_UNITS = ("mm", "deg", "raw")


def _validate_global_variable_name(name: str) -> None:
    """SW disallows quotes, =, commas, and @ in equation variable names."""
    if not isinstance(name, str) or not name:
        raise ValueError("Global variable `name` must be a non-empty string")
    forbidden = '"\'=,@'
    bad = [c for c in name if c in forbidden]
    if bad:
        raise ValueError(
            f"Global variable name {name!r} contains forbidden characters "
            f"({sorted(set(bad))!r}); SW equation names cannot include "
            f"quotes, =, comma, or @."
        )


def _format_equation_string(name: str, value: float, units: str) -> str:
    """Format the SW equation-manager string for one global variable.

    Integer values are written without a trailing ``.0`` so the output
    matches what a designer would type into the equation editor by hand
    ('"A" = 81mm' instead of '"A" = 81.0mm'). SW parses both, but the
    integer-clean form makes diffs and screenshots readable.
    """
    if units not in _VALID_GLOBAL_VARIABLE_UNITS:
        raise ValueError(
            f"units must be one of {_VALID_GLOBAL_VARIABLE_UNITS}; got {units!r}"
        )
    if isinstance(value, (int, float)) and float(value) == int(value):
        v_str = str(int(value))
    else:
        v_str = repr(float(value))
    if units == "raw":
        return f'"{name}" = {v_str}'
    return f'"{name}" = {v_str}{units}'


def _internal_value(value: float, units: str) -> float:
    """Convert user-facing value to SW's internal SI unit (m for length,
    rad for angle, raw for dimensionless)."""
    if units == "mm":
        return value * _M_PER_MM
    if units == "deg":
        return math.radians(value)
    return value  # "raw"


def _validate_extrude_cut_args(
    *,
    depth_mm: float,
    end_condition: str,
    reference_name: str | None,
    target_bodies: list[str] | None,
    available_bodies: list[str],
    start_condition: str = "sketch_plane",
    start_offset_mm: float = 0.0,
) -> None:
    """Validate extrude_cut arguments before any state change.

    Catches:
        - Unknown end_condition.
        - Missing/non-positive depth for end conditions that need one.
        - Missing reference_name for reference-geometry end conditions.
        - reference_name passed for an end condition that doesn't accept one
          (prevents silent misuse — the LLM should know which condition uses it).
        - target_bodies referencing bodies that don't exist on the active part
          (raises BEFORE any pre-selection, mirroring the all-or-nothing
          contract used by set_components_suppression).
        - Empty target_bodies list (unambiguously a caller bug — pass None to
          accept the auto-select default).
    """
    if end_condition not in _VALID_CUT_END_CONDITIONS:
        raise ValueError(
            f"end_condition must be one of {_VALID_CUT_END_CONDITIONS}; "
            f"got {end_condition!r}"
        )
    if end_condition in _CUT_END_CONDITIONS_REQUIRING_DEPTH and depth_mm <= 0:
        raise ValueError(
            f"depth_mm must be positive for end_condition={end_condition!r}; "
            f"got {depth_mm}"
        )
    if end_condition in _CUT_REFERENCE_END_CONDITIONS:
        if not reference_name:
            raise ValueError(
                f"reference_name is required for end_condition={end_condition!r}"
            )
    elif reference_name is not None:
        raise ValueError(
            f"reference_name is not used by end_condition={end_condition!r}; "
            f"pass None"
        )
    if target_bodies is not None:
        if len(target_bodies) == 0:
            raise ValueError(
                "target_bodies must be a non-empty list, or None to use "
                "SolidWorks' default auto-select-all-bodies behavior."
            )
        missing = [b for b in target_bodies if b not in available_bodies]
        if missing:
            raise ValueError(
                f"target_bodies references unknown bodies: {missing!r}. "
                f"Available: {available_bodies!r}"
            )
    if start_condition not in _VALID_START_CONDITIONS:
        raise ValueError(
            f"start_condition must be one of {_VALID_START_CONDITIONS}; "
            f"got {start_condition!r}"
        )
    if start_condition == "offset" and start_offset_mm <= 0:
        raise ValueError(
            "start_offset_mm must be positive for start_condition='offset' "
            f"(use start_flip to pick the side); got {start_offset_mm}"
        )


def _validate_pattern_feature_names(
    feature_names: list[str],
    available_features: list[str],
) -> None:
    """Shared validation for linear/circular/mirror feature inputs.

    Raises ValueError if `feature_names` is not a non-empty list, or if any
    name doesn't match a feature in the active part. Same fail-fast contract
    as `_validate_extrude_cut_args`'s `target_bodies` check.
    """
    if not isinstance(feature_names, list):
        raise ValueError(
            f"feature_names must be a list; got {type(feature_names).__name__}"
        )
    if not feature_names:
        raise ValueError("feature_names must be a non-empty list")
    missing = [n for n in feature_names if n not in available_features]
    if missing:
        raise ValueError(
            f"feature_names references unknown features: {missing!r}. "
            f"Available: {available_features!r}"
        )


# Neutral formats open_document imports (ISldWorks.LoadFile4) as a new part.
_IMPORT_EXTENSIONS = (".step", ".stp", ".igs", ".iges", ".x_t", ".x_b", ".sat")

_BOSS_END_CONDITIONS = {"blind": 0, "through_all": 1, "up_to_next": 2, "mid_plane": 6}


def _validate_draft_deg(draft_deg: float) -> None:
    if not -89.0 < draft_deg < 89.0:
        raise ValueError(f"draft_deg must be between -89 and 89; got {draft_deg}")


def _vector3(name: str, value) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{name} must be [x, y, z]; got {value!r}")
    return [float(v) for v in value]


def _validate_plane_points(points_mm) -> list[list[float]]:
    """Three points that are not on one line."""
    if not isinstance(points_mm, (list, tuple)) or len(points_mm) != 3:
        raise ValueError("points_mm must be exactly three [x, y, z] points")
    a, b, c = (_vector3("points_mm entry", p) for p in points_mm)
    u, v = [b[i] - a[i] for i in range(3)], [c[i] - a[i] for i in range(3)]
    n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
    if math.hypot(*n) <= 1e-6 * max(math.hypot(*u) * math.hypot(*v), 1e-9):
        raise ValueError("points_mm are on one line; they do not define a plane")
    return [a, b, c]


def _validate_rigid_move(
    translate_mm, rotate_axis, rotate_deg: float, rotate_point_mm,
) -> tuple[list[float], list[float], list[float]]:
    """(translation, rotation point, rotation in degrees per axis) of a move."""
    t = _vector3("translate_mm", translate_mm) if translate_mm is not None else [0.0] * 3
    r = [0.0] * 3
    if rotate_deg:
        if rotate_axis not in ("x", "y", "z"):
            raise ValueError("rotate_axis must be 'x', 'y' or 'z' when rotate_deg is given")
        r["xyz".index(rotate_axis)] = float(rotate_deg)
    elif rotate_axis is not None:
        raise ValueError("rotate_axis was given without rotate_deg")
    return t, _vector3("rotate_point_mm", rotate_point_mm or [0, 0, 0]), r


def _validate_face_indices(face_indices) -> None:
    if not isinstance(face_indices, (list, tuple)) or not face_indices:
        raise ValueError("no faces given: pass face_indices or a selector")
    for f in face_indices:
        if not isinstance(f, dict) or "index" not in f:
            raise ValueError(
                f"face_indices entries must be {{'body_name', 'index'}} from list_faces; got {f!r}"
            )


def _validate_move_faces(offset_mm, translate_mm, rotate_axis, rotate_deg, rotate_point_mm):
    """Exactly one of offset / translate / rotate; returns _validate_rigid_move's tuple."""
    modes = [bool(offset_mm), translate_mm is not None, bool(rotate_deg)]
    if sum(modes) != 1:
        raise ValueError("pass exactly one of offset_mm (non-zero), translate_mm or rotate_deg")
    move = _validate_rigid_move(translate_mm, rotate_axis, rotate_deg, rotate_point_mm)
    if translate_mm is not None and not any(move[0]):
        raise ValueError("translate_mm must not be all zeros")
    return move


_COMBINE_OPERATIONS = {"add": 15903, "subtract": 15902, "common": 15901}  # swBodyOperationType_e


def _validate_combine(operation: str, body_names) -> None:
    if operation not in _COMBINE_OPERATIONS:
        raise ValueError(f"operation must be one of {sorted(_COMBINE_OPERATIONS)}; got {operation!r}")
    if not isinstance(body_names, (list, tuple)) or len(set(body_names)) < 2:
        raise ValueError("body_names needs at least two different bodies (the first is the main body)")


def _validate_move_body(translate_mm, rotate_axis, rotate_deg, rotate_point_mm, copies: int):
    if copies < 0:
        raise ValueError(f"copies must be 0 (move) or more; got {copies}")
    move = _validate_rigid_move(translate_mm, rotate_axis, rotate_deg, rotate_point_mm)
    if not any(move[0]) and not any(move[2]):
        raise ValueError("pass translate_mm and/or rotate_axis + rotate_deg")
    return move


def _validate_spline_points(points_mm) -> list[list[float]]:
    if not isinstance(points_mm, (list, tuple)) or len(points_mm) < 2:
        raise ValueError("points_mm needs at least two [x, y] points")
    points = []
    for p in points_mm:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ValueError(f"spline points are [x, y] in the sketch; got {p!r}")
        points.append([float(p[0]), float(p[1])])
    if any(a == b for a, b in zip(points, points[1:])):
        raise ValueError("two consecutive spline points are the same")
    return points


def _validate_sheet_metal(k_factor: float, **positive: float) -> None:
    for name, value in positive.items():
        if value <= 0:
            raise ValueError(f"{name} must be positive; got {value}")
    if not 0.0 < k_factor <= 1.0:
        raise ValueError(f"k_factor must be in (0, 1]; got {k_factor}")


def _validate_loft(profile_sketch_names, guide_sketch_names) -> None:
    if not isinstance(profile_sketch_names, (list, tuple)) or len(profile_sketch_names) < 2:
        raise ValueError("profile_sketch_names needs at least two sketches, in loft order")
    names = [*profile_sketch_names, *(guide_sketch_names or [])]
    if len(set(names)) != len(names):
        raise ValueError("every profile and guide must be a different sketch")


def _validate_ref_plane_addressing(
    offset_from: str | None,
    face_centroid_mm: list[float] | None,
    offset_mm: float,
) -> None:
    """Shared validation for create_reference_plane inputs.

    A reference plane can be addressed two ways:
      1. offset_from: a default plane name ("front"/"top"/"right" or a
         UI-locale alias) — produces a plane parallel to that source
         plane at the given offset.
      2. face_centroid_mm: a 3-element [x, y, z] in mm — produces a
         plane parallel to the face whose centroid matches, offset by
         offset_mm along the face's outward normal direction.

    Exactly one of the two must be provided, and offset_mm must be
    nonzero (zero offset is the source plane itself; redundant). The
    sign of offset_mm chooses direction.
    """
    has_plane = offset_from is not None
    has_face = bool(face_centroid_mm)
    if has_plane and has_face:
        raise ValueError(
            "Pass either offset_from OR face_centroid_mm, not both. "
            "offset_from anchors to a default plane; face_centroid_mm "
            "anchors to a face on the active body."
        )
    if not has_plane and not has_face:
        raise ValueError(
            "Must pass offset_from (default plane name) or "
            "face_centroid_mm (3-element [x, y, z] from list_faces)."
        )
    if offset_mm == 0:
        raise ValueError(
            "offset_mm must be nonzero (zero offset produces a plane "
            "coincident with the parent — redundant)."
        )
    if has_face:
        if not isinstance(face_centroid_mm, (list, tuple)) or len(face_centroid_mm) != 3:
            raise ValueError(
                f"face_centroid_mm must be a 3-element [x, y, z] "
                f"list/tuple; got {face_centroid_mm!r}"
            )


def _arc_direction(start_angle_deg: float, end_angle_deg: float, direction: str) -> str:
    """'ccw' / 'cw'; "minor" becomes whichever of the two sweeps less than 180."""
    if direction in ("ccw", "cw"):
        return direction
    if direction != "minor":
        raise ValueError(f"direction must be 'ccw', 'cw' or 'minor'; got {direction!r}")
    sweep = (end_angle_deg - start_angle_deg) % 360.0
    if abs(sweep - 180.0) < 1e-6:
        raise ValueError("a half circle has no shorter side: pass direction 'ccw' or 'cw'")
    return "ccw" if sweep < 180.0 else "cw"


def _arc_sweep_deg(
    start_angle_deg: float,
    end_angle_deg: float,
    direction: str,
) -> float:
    """Signed sweep angle for an arc, in degrees.

    Convention:
      - CCW arcs return a positive sweep in (0, 360].
      - CW arcs return a negative sweep in [-360, 0).
    A coterminal start/end (e.g. 0 → 360) is treated as a full
    revolution. The caller must reject zero-degree arcs (start == end)
    upstream — those are degenerate (use create_circle for full circles).
    """
    ccw_sweep = (end_angle_deg - start_angle_deg) % 360.0
    if ccw_sweep == 0:
        ccw_sweep = 360.0
    if direction == "ccw":
        return ccw_sweep
    # cw: complement around the full circle, always negative.
    if ccw_sweep == 360.0:
        return -360.0
    return ccw_sweep - 360.0


def _validate_edge_addressing(
    edge_midpoints_mm: list[list[float]] | None,
    edge_indices: list[dict] | None,
    edge_circles: list[dict] | None = None,
) -> None:
    """Shared validation for fillet/chamfer edge inputs.

    Edges can be addressed three ways:
      1. edge_midpoints_mm — [x, y, z] for LINE edges (the durable address;
         list_edges() returns midpoint_mm for these).
      2. edge_circles — {"center_mm": [x,y,z], "radius_mm": r} for CIRCULAR
         edges (the durable address for full circles, which have no midpoint;
         list_edges() returns center_mm/radius_mm for these).
      3. edge_indices — {"body_name", "index"} for ANY edge. FRAGILE: the
         index is NOT durable across rebuilds. Legacy fallback only — used
         when circle geometry is unavailable on the binding.

    The two CONTENT-based paths (midpoints + circles) MAY be combined in one
    call — a flange whose lines AND rims are all broken in a single feature is
    common, and one feature is more robust than two (avoids the body-name
    shift between sequential chamfer/fillet calls). The FRAGILE index path is
    mutually exclusive with everything (mixing a durable address with a
    positional one in the same call is a footgun). At least one path required.

    Raises ValueError on missing/conflicting/malformed input.
    """
    has_midpoints = bool(edge_midpoints_mm)
    has_circles = bool(edge_circles)
    has_indices = bool(edge_indices)

    if has_indices and (has_midpoints or has_circles):
        raise ValueError(
            "edge_indices (the fragile, non-durable index path) cannot be "
            "combined with edge_midpoints_mm or edge_circles. Use the "
            "content-based paths together, or edge_indices alone."
        )
    if not (has_midpoints or has_circles or has_indices):
        raise ValueError(
            "Must pass at least one of edge_midpoints_mm (line edges), "
            "edge_circles (circular edges), or edge_indices (any edge, "
            "fragile fallback). For full circles prefer edge_circles "
            "(center_mm + radius_mm from list_edges)."
        )

    if has_midpoints:
        if not isinstance(edge_midpoints_mm, list):
            raise ValueError(
                "edge_midpoints_mm must be a list of [x, y, z] coords"
            )
        for i, mp in enumerate(edge_midpoints_mm):
            if not isinstance(mp, (list, tuple)) or len(mp) != 3:
                raise ValueError(
                    f"edge_midpoints_mm[{i}] must be a 3-element [x,y,z] "
                    f"list/tuple; got {mp!r}"
                )

    if has_circles:
        if not isinstance(edge_circles, list):
            raise ValueError(
                "edge_circles must be a list of "
                "{'center_mm': [x,y,z], 'radius_mm': float} dicts"
            )
        for i, ec in enumerate(edge_circles):
            if not isinstance(ec, dict):
                raise ValueError(
                    f"edge_circles[{i}] must be a dict with keys "
                    f"'center_mm' and 'radius_mm'; got {ec!r}"
                )
            if "center_mm" not in ec or "radius_mm" not in ec:
                raise ValueError(
                    f"edge_circles[{i}] missing required keys; need "
                    f"'center_mm' and 'radius_mm'. Got: {sorted(ec)!r}"
                )
            ctr = ec["center_mm"]
            if not isinstance(ctr, (list, tuple)) or len(ctr) != 3:
                raise ValueError(
                    f"edge_circles[{i}]['center_mm'] must be a 3-element "
                    f"[x,y,z] list/tuple; got {ctr!r}"
                )
            r = ec["radius_mm"]
            if not isinstance(r, (int, float)) or r <= 0:
                raise ValueError(
                    f"edge_circles[{i}]['radius_mm'] must be a positive "
                    f"number; got {r!r}"
                )

    if has_indices:
        if not isinstance(edge_indices, list):
            raise ValueError(
                "edge_indices must be a list of "
                "{'body_name': str, 'index': int} dicts"
            )
        for i, ix in enumerate(edge_indices):
            if not isinstance(ix, dict):
                raise ValueError(
                    f"edge_indices[{i}] must be a dict with keys "
                    f"'body_name' and 'index'; got {ix!r}"
                )
            if "body_name" not in ix or "index" not in ix:
                raise ValueError(
                    f"edge_indices[{i}] missing required keys; "
                    f"need 'body_name' and 'index'. Got: {sorted(ix)!r}"
                )
            if not isinstance(ix["body_name"], str) or not ix["body_name"]:
                raise ValueError(
                    f"edge_indices[{i}]['body_name'] must be a non-empty "
                    f"string; got {ix['body_name']!r}"
                )
            if not isinstance(ix["index"], int) or ix["index"] < 0:
                raise ValueError(
                    f"edge_indices[{i}]['index'] must be a non-negative "
                    f"int; got {ix['index']!r}"
                )


def _compute_sketch_axes_from_normal(
    face_normal: list[float],
) -> tuple[list[float], list[float]]:
    """Given a face normal in world coords (unit vector), return the
    sketch X and Y axes as world-coord unit vectors using SolidWorks'
    right-hand-rule convention.

    SW convention (verified empirically against live SW 2024):

      - sketch X is `world_Y × n` normalized — i.e. the projection of
        a vector "rightward" in the natural face view.
      - If `n` is parallel to `world_Y` (cross product degenerate),
        fall back to sketch X = world X.
      - sketch Y = `n × sketch_X` (right-handed completion). For the
        +Y-face case (n = (0,1,0)) this produces sketch Y = (0, 0, -1)
        — which is why sketching at sketch_Y=12.5 on the +Y face of a
        pedestal at world_Y=5 lands at world Z=-12.5 (the gotcha that
        bit the visor-hook live test).

    Returns (sketch_x_world, sketch_y_world) — each a 3-element
    unit-vector list in world coords. Used by `create_sketch_on_face`
    to surface the axis mapping in the response so the LLM doesn't
    have to guess.
    """
    nx = float(face_normal[0])
    ny = float(face_normal[1])
    nz = float(face_normal[2])
    # cross(world_Y, n) where world_Y = (0, 1, 0):
    #   (Y_y * n_z - Y_z * n_y, Y_z * n_x - Y_x * n_z, Y_x * n_y - Y_y * n_x)
    # = (1 * n_z - 0,           0 - 0,                 0 - 1 * n_x)
    # = (n_z, 0, -n_x)
    cross_x = nz
    cross_y = 0.0
    cross_z = -nx
    cross_mag = (cross_x * cross_x + cross_y * cross_y + cross_z * cross_z) ** 0.5
    if cross_mag > 0.01:
        sketch_x = [
            cross_x / cross_mag,
            cross_y / cross_mag,
            cross_z / cross_mag,
        ]
    else:
        # n parallel to ±Y — fall back to world X.
        sketch_x = [1.0, 0.0, 0.0]
    # sketch_y = n × sketch_x.
    sxx, sxy, sxz = sketch_x
    sketch_y = [
        ny * sxz - nz * sxy,
        nz * sxx - nx * sxz,
        nx * sxy - ny * sxx,
    ]
    sy_mag = (
        sketch_y[0] * sketch_y[0]
        + sketch_y[1] * sketch_y[1]
        + sketch_y[2] * sketch_y[2]
    ) ** 0.5
    if sy_mag > 0.0:
        sketch_y = [
            sketch_y[0] / sy_mag,
            sketch_y[1] / sy_mag,
            sketch_y[2] / sy_mag,
        ]
    return sketch_x, sketch_y


def _compute_sketch_origin_world(
    face_normal: list[float],
    face_centroid: list[float],
) -> list[float]:
    """Project the part origin (0, 0, 0) onto the face plane.

    SW places the sketch local (0, 0) at this projection — verified
    empirically: on a +Y face at world (0, 5, 15.5), sketch (0, 0)
    lands at world (0, 5, 0), which is the part-origin projection
    onto the plane y=5.

    Plane defined by normal `n` and any point `p0` on it: every point
    P in the plane satisfies `n · (P - p0) = 0`. Projection of point
    Q onto plane is `Q - (n · (Q - p0)) * n` for unit `n`.
    """
    nx = float(face_normal[0])
    ny = float(face_normal[1])
    nz = float(face_normal[2])
    cx = float(face_centroid[0])
    cy = float(face_centroid[1])
    cz = float(face_centroid[2])
    # n · (origin - centroid) = -(n · centroid)
    dot = -(nx * cx + ny * cy + nz * cz)
    return [
        0.0 - dot * nx,
        0.0 - dot * ny,
        0.0 - dot * nz,
    ]


def _make_sketch_axis_mapping(
    face_normal: list[float] | None,
    face_centroid: list[float],
) -> dict | None:
    """Build the `sketch_axis_mapping` dict for `create_sketch_on_face`
    responses. Returns None for faces without a known normal (e.g.
    cylindrical faces — sketches there don't get a meaningful
    rectangular axis system from the convention)."""
    if face_normal is None:
        return None
    sketch_x, sketch_y = _compute_sketch_axes_from_normal(face_normal)
    origin = _compute_sketch_origin_world(face_normal, face_centroid)
    return {
        "sketch_x_world_direction": sketch_x,
        "sketch_y_world_direction": sketch_y,
        "sketch_origin_world_mm": origin,
    }


@dataclass
class Feature:
    name: str
    type: str
    dimensions: dict[str, float]
    note: str | None = None  # something the caller should know about the result


@dataclass
class PartInfo:
    name: str
    is_modified: bool
    features: list[Feature]
    # Solid body names in the active part. Single-body parts will have a single
    # entry. Names match the SW feature-tree "Solid Bodies" folder (typically
    # the name of the feature that produced each body — locale- and
    # modeling-order-sensitive). Used by extrude_cut's `target_bodies` /
    # `reference_name` arguments.
    bodies: list[str] = field(default_factory=list)


@dataclass
class Component:
    name: str  # SW instance name, e.g. "bracket_L-1"
    path: str  # absolute file path to the source .sldprt / .sldasm
    suppressed: bool
    state: str = "resolved"  # "suppressed" | "resolved" | "lightweight"
    # Pose readback (assembly frame): the receipt move_component /
    # place_and_mate verify against. None when the transform isn't readable.
    origin_mm: list[float] | None = None       # [x, y, z] of the part origin
    rotation_rows: list[float] | None = None   # 9 row-major 3x3 entries
    # SW auto-fixes the first inserted component; a fixed component with no
    # mates is the skeleton, not a floating part (verify_assembly_report).
    fixed: bool = False


@dataclass
class Mate:
    name: str  # SW-assigned mate name, e.g. "Concentric1"
    type: str  # "concentric" | "coincident" | "distance" | "angle"
    components: tuple[str, str]  # the two component names
    distance_mm: float | None = None  # populated for distance mates only
    angle_deg: float | None = None  # populated for angle mates only
    suppressed: bool = False  # True if the mate-feature is currently suppressed
                               # (set when SW auto-suppresses mates referencing
                               # a suppressed component; persists after the
                               # component is resumed unless manually fixed)


@dataclass
class GlobalVariable:
    name: str  # The variable name (LHS of the equation), e.g. "A"
    value: float  # The numeric value in the specified units
    units: str  # "mm" | "deg" | "raw" (dimensionless)
    equation: str  # The SW equation string, e.g. '"A" = 81mm'
    index: int  # 0-based position in IEquationMgr's solve order


@dataclass
class AssemblyInfo:
    name: str
    is_modified: bool
    active_config: str
    configurations: list[str]
    components: list[Component]
    mates: list[Mate]


# --------------------------------------------------------------------------- #
# Batch execution helpers (shared across backends)
# --------------------------------------------------------------------------- #
# Operations execute_batch may run — an ALLOW-list, not a deny-list. The
# all-or-nothing rollback reverts a failed batch by DELETING the features it
# created, so a batch may contain ONLY ops whose effect that deletion undoes
# (sketch / reference-geometry / solid-feature creation) plus read-only ops.
# Document lifecycle (new/open/save/close/undo), configuration, material,
# equations, modify_dimension, and assembly ops are deliberately EXCLUDED: their
# effects are NOT reverted by feature deletion, so they must not ride in a batch
# whose failure mode is "delete what was created." Shared so the mock, COM, and
# add-in paths agree on the vocabulary.
_BATCH_MUTATING_OPS = frozenset({
    "create_sketch", "create_sketch_on_face", "set_sketch_exact_mode",
    "create_rectangle", "create_circle", "create_line", "create_arc", "create_slot",
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
    "create_reference_plane", "create_reference_axis",
    "extrude_sketch", "extrude_cut", "revolve_sketch", "revolve_cut",
    "sweep_sketch", "sweep_cut", "shell_part", "fillet", "chamfer", "hole_wizard",
    "linear_pattern", "circular_pattern", "mirror_feature",
    "create_spline", "loft_sketches", "sheet_metal_base", "sheet_metal_bend",
    "move_faces", "delete_faces", "combine_bodies", "move_body",
})
_BATCH_READONLY_OPS = frozenset({
    "get_bounding_box", "get_mass_properties", "get_active_part_info",
    "list_edges", "list_faces",
})
_BATCH_ALLOWED_OPS = _BATCH_MUTATING_OPS | _BATCH_READONLY_OPS
# swDeleteSelectionOptions_e, read from swconst.tlb: Children=1, Absorbed=2,
# Advanced=4. Absorbed also deletes the sketch a feature consumed, even one that
# predates the batch (seen live), so the rollback must never pass it.
_SW_DELETE_CHILDREN = 1
_BATCH_FORBIDDEN = frozenset({"execute_batch", "begin_batch", "end_batch"})
# A batch may not change a sketch that existed before it: the rollback deletes
# only what the batch created, so edits to an existing sketch would survive a
# failure under rolled_back=true. edit_sketch is refused outright, and drawing
# ops must follow a sketch the batch opened itself (see _preflight_batch_ops).
_PREBATCH_SKETCH_HINT = (
    "A rollback can't undo changes to a sketch that existed before the batch: "
    "run edit_sketch and the edits to that sketch as single calls, then batch the rest."
)
_BATCH_SKETCH_OPENING_OPS = frozenset({"create_sketch", "create_sketch_on_face"})
_BATCH_SKETCH_CONTENT_OPS = frozenset({
    "create_rectangle", "create_circle", "create_line", "create_arc", "create_slot",
    "create_spline",
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
})


def _exact_batch_ops(parsed: list[tuple[str, dict]]) -> set[int]:
    """Indices of the drawing ops a batch draws in exact mode (AddToDB).

    A batch gives every coordinate, so they are drawn as given. Left on,
    automatic relations move earlier segments while later ones are added and a
    closed outline of lines and arcs comes out open (live: a rounded L of 12
    segments would not extrude). Not for a sketch that asks for relations,
    dimensions or sketch fillets (they need merged endpoints), nor when the batch
    sets the mode itself."""
    if any(tool == "set_sketch_exact_mode" for tool, _ in parsed):
        return set()
    exact: set[int] = set()
    group: list[int] = []
    solver = False
    for i, (tool, _args) in enumerate([*parsed, ("", {})]):
        if tool in _BATCH_SKETCH_CONTENT_OPS:
            solver = solver or tool.startswith("add_sketch_")
            group.append(i)
        else:
            if not solver:
                exact.update(group)
            group, solver = [], False
    return exact


def _coerce_batch_op(i: int, op) -> tuple[str, dict]:
    """Validate ONE execute_batch entry (see _coerce_batch_ops); raises ValueError."""
    if not isinstance(op, dict) or "tool" not in op:
        raise ValueError(f"execute_batch: ops[{i}] must be a dict with a 'tool' key")
    tool = op["tool"]
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError(f"execute_batch: ops[{i}].tool must be a non-empty string")
    if tool.startswith("_") or tool in _BATCH_FORBIDDEN:
        # Underscore-prefixed names would reach private client helpers
        # (_connect, _route, ...); batch-control tools would recurse.
        raise ValueError(
            f"execute_batch: ops[{i}].tool {tool!r} is not allowed inside a batch"
        )
    if tool == "edit_sketch":
        raise ValueError(
            f"execute_batch: ops[{i}].tool 'edit_sketch' is not allowed inside a batch. "
            + _PREBATCH_SKETCH_HINT
        )
    if tool not in _BATCH_ALLOWED_OPS:
        # Allow-list, not deny-list: only ops the delete-created-features
        # rollback can fully revert (geometry/sketch/feature + reads) may ride
        # in a batch. Document/config/material/dimension/assembly ops would
        # escape rollback, so they must run outside a batch.
        raise ValueError(
            f"execute_batch: ops[{i}].tool {tool!r} is not a batch-safe op. "
            "Batches accept only sketch/reference/feature creation + read-only "
            "ops (so an all-or-nothing rollback can revert a failure). Run "
            "document/config/material/dimension/assembly ops outside a batch."
        )
    args = op.get("args") or {}
    if not isinstance(args, dict):
        raise ValueError(f"execute_batch: ops[{i}].args must be a dict")
    return tool, args


def _coerce_batch_ops(ops) -> list[tuple[str, dict]]:
    """Validate an execute_batch op-list and normalise to [(tool, args)].

    Enforces the constrained-surface invariant up front, in Python, BEFORE any
    SolidWorks call: every entry must be a {tool, args} dict, `tool` a non-empty
    string, and never a batch-control tool. The add-in re-checks each tool name
    against its whitelist switch, so this is fail-fast, not the only gate.
    """
    if not isinstance(ops, list):
        raise ValueError("execute_batch: 'ops' must be a list of {tool, args} dicts")
    return [_coerce_batch_op(i, op) for i, op in enumerate(ops)]


# Ops that accept the single-call `selector` vocabulary inside a batch too
# (tool -> selector kind). The Protocol methods take concrete addresses, so the
# Python batch loops resolve the selector at dispatch time (the add-in resolves
# in-process); the args it replaces are mutually exclusive with it.
_BATCH_SELECTOR_TOOLS = {
    "chamfer": "edge", "fillet": "edge", "create_sketch_on_face": "face",
    "move_faces": "faces", "delete_faces": "faces",
}
_BATCH_SELECTOR_EXCLUSIVE = {
    "faces": ("face_indices",),
    "edge": ("edge_midpoints_mm", "edge_indices", "edge_circles"),
    "face": ("face_centroid_mm",),
}
_PROTOCOL_SIG_CACHE: dict[str, inspect.Signature] = {}


def _check_batch_op_args(tool: str, args: dict, addin_batch: bool = False) -> str | None:
    """Bind one op's args against the target Protocol method signature (plus the
    batch `selector` extension). Returns a problem description, or None if OK.
    `addin_batch`: the batch runs in the add-in, the only path that resolves an
    edge selector's scope 'new'/'last_feature'; the Python loops reject it here."""
    sig = _PROTOCOL_SIG_CACHE.get(tool)
    if sig is None:
        sig = inspect.signature(getattr(SolidWorksClient, tool))
        _PROTOCOL_SIG_CACHE[tool] = sig
    accepted = [n for n in sig.parameters if n != "self"]
    kind = _BATCH_SELECTOR_TOOLS.get(tool)
    if kind:
        accepted.append("selector")
    a = dict(args)
    if kind and "selector" in a:
        sel = a.pop("selector")
        both = [k for k in _BATCH_SELECTOR_EXCLUSIVE[kind] if a.get(k)]
        if both:
            return f"'selector' is mutually exclusive with {both}"
        try:
            if kind == "edge":
                # scope new/last_feature is valid in-batch on the add-in path
                # only (schema-check everything else with it stripped); the
                # mock/COM loops would fail it mid-batch, so refuse it up front.
                if isinstance(sel, dict) and sel.get("scope") in ("new", "last_feature"):
                    if not addin_batch:
                        return (
                            f"selector scope {sel['scope']!r}: scope 'new'/'last_feature' "
                            "requires the add-in batch path (this backend resolves "
                            "selectors in Python) — use a filter, scope 'body:<name>' "
                            "or edge_indices"
                        )
                    sel = {k: v for k, v in sel.items() if k != "scope"}
                resolve_edge_selector([], sel)
            else:
                resolve_face_selector([], sel)
        except ValueError as e:
            return f"bad selector: {e}"
        if kind == "face":
            a["face_centroid_mm"] = [0.0, 0.0, 0.0]  # stands in for the resolved face
        elif kind == "faces":
            a["face_indices"] = [{"index": 0}]  # stands in for the resolved faces
    unexpected = [k for k in a if k not in sig.parameters or k == "self"]
    if unexpected:
        return f"unexpected arg(s) {unexpected}; accepted: {accepted}"
    try:
        sig.bind(None, **a)
    except TypeError:
        missing = [
            n for n, p in sig.parameters.items()
            if n != "self" and p.default is inspect.Parameter.empty and n not in a
        ]
        return f"missing arg(s) {missing}; accepted: {accepted}"
    return None


def _preflight_batch_ops(ops, addin_batch: bool = False) -> dict | None:
    """Validate a WHOLE op-list before any SolidWorks call: tool allow-list +
    each op's args bound against its Protocol signature + no drawing before the
    batch opened a sketch of its own (else it would draw into a sketch that
    predates the batch, which the rollback can't undo). Returns the in-band
    failure dict for the first bad op (nothing executed, applied=0), or None.
    Raises ValueError only when `ops` itself is not a list. `addin_batch`: see
    _check_batch_op_args (False = the stricter mock/COM-loop check)."""
    if not isinstance(ops, list):
        raise ValueError("execute_batch: 'ops' must be a list of {tool, args} dicts")
    opened_sketch = False
    for i, op in enumerate(ops):
        tool = op.get("tool") if isinstance(op, dict) else None
        try:
            tool, args = _coerce_batch_op(i, op)
        except ValueError as e:
            problem = str(e).replace("execute_batch: ", "")
        else:
            problem = _check_batch_op_args(tool, args, addin_batch)
            if problem is None and tool in _BATCH_SKETCH_CONTENT_OPS and not opened_sketch:
                problem = ("it draws into a sketch, but no earlier op in this batch opened "
                           "one (create_sketch / create_sketch_on_face). " + _PREBATCH_SKETCH_HINT)
            late = sorted(n for n in _batch_references(args) if n >= i) if problem is None else []
            if late:
                problem = f"${late[0]} must refer to an EARLIER op of this batch"
            if problem is None:
                opened_sketch = opened_sketch or tool in _BATCH_SKETCH_OPENING_OPS
                continue
        return {
            "ok": False,
            "failed_index": i,
            "failed_tool": tool,
            "error": f"op {i} {tool}: {problem}",
            "applied": 0,
        }
    return None


def _selector_edge_indices(client, selector: dict) -> tuple[list[dict], dict]:
    """Resolve a declarative edge selector against `client.list_edges()` into
    concrete (body_name, index) addresses + a {n, sample_points_mm} report.
    Raises if malformed or nothing matches — never fillets the wrong edge."""
    matched = resolve_edge_selector(client.list_edges(), selector)
    if not matched:
        raise SolidWorksError(("The selector matched no edges. Check geom/axis/radius, or use "
            "list_edges to inspect the available edges."))
    edge_indices = [
        {"body_name": m.get("body_name"), "index": m.get("index")} for m in matched
    ]
    report = {
        "n": len(matched),
        "sample_points_mm": [_selector_rep_point(m) for m in matched[:5]],
    }
    return edge_indices, report


def _selector_face_centroids(client, selector: dict) -> tuple[list[dict], list, dict]:
    """Face twin of _selector_edge_indices over `client.list_faces()`: returns
    (matched_faces, centroids, report). Raises if malformed or nothing matches."""
    matched = resolve_face_selector(client.list_faces(), selector)
    if not matched:
        raise SolidWorksError(("The face selector matched no faces. Check geom/normal_axis/axis/area, or use "
            "list_faces to inspect."))
    centroids = [m.get("centroid_mm") for m in matched]
    report = {"n": len(matched), "sample_points_mm": centroids[:5]}
    return matched, centroids, report


def _selector_face_indices(client, selector: dict) -> tuple[list[dict], dict]:
    """Like _selector_edge_indices, for tools that take face_indices. Indices tell
    coaxial faces apart; their centroids (box midpoints) can be the same point."""
    matched, _centroids, report = _selector_face_centroids(client, selector)
    return [{"body_name": m.get("body_name"), "index": m.get("index")} for m in matched], report


def _single_face_centroid(matched: list, centroids: list):
    """A sketch needs EXACTLY one face; raise the shared ambiguity error else."""
    if len(matched) != 1:
        raise SolidWorksError((f"The selector matched {len(matched)} faces; a sketch needs EXACTLY one. "
            "Add pick:'first' or refine the filter (normal_axis/axis/area)."))
    return centroids[0]


def _batch_references(args: dict) -> set[int]:
    """Op indices referred to as "$N" anywhere in the top level of `args`."""
    found = set()
    for v in args.values():
        for x in v if isinstance(v, list) else [v]:
            if isinstance(x, str) and x[:1] == "$" and x[1:].isdigit():
                found.add(int(x[1:]))
    return found


def _resolve_batch_references(args: dict, results: list[dict]) -> dict:
    """Replace "$N" by the name of what op N of this batch created (a feature,
    sketch, plane or axis). Those names depend on the SolidWorks language and on
    the features already there, so they cannot be written in advance."""
    if not _batch_references(args):
        return args

    def swap(x):
        if not (isinstance(x, str) and x[:1] == "$" and x[1:].isdigit()):
            return x
        out = results[int(x[1:])]["result"]
        name = out.get("name") if isinstance(out, dict) else None
        if not name:
            raise ValueError(f"{x} refers to an op that did not create anything with a name")
        return name

    return {k: [swap(x) for x in v] if isinstance(v, list) else swap(v) for k, v in args.items()}


def _resolve_batch_selector(client, tool: str, args: dict) -> tuple[dict, dict | None]:
    """Dispatch-time selector resolution for the Python batch loops (mock/COM):
    reads the LIVE edges/faces (earlier ops may have just created them) and
    swaps `selector` for the concrete address the Protocol method takes, exactly
    as the single-call server tools do. Returns (args, selector_report|None)."""
    kind = _BATCH_SELECTOR_TOOLS.get(tool)
    if not kind or "selector" not in args:
        return args, None
    args = dict(args)
    selector = args.pop("selector")
    if kind == "edge":
        args["edge_indices"], report = _selector_edge_indices(client, selector)
    elif kind == "faces":
        args["face_indices"], report = _selector_face_indices(client, selector)
    else:
        matched, centroids, report = _selector_face_centroids(client, selector)
        args["face_centroid_mm"] = _single_face_centroid(matched, centroids)
    return args, report


def _batch_rollback_report(
    pre_names: list[str] | None,
    post_names: list[str] | None,
    removed: int,
    features_remaining: int,
) -> dict:
    """Truthful post-rollback fields shared by every backend's failure dict:
    rolled_back only when the tree is back to its pre-batch names; the names the
    batch left behind otherwise, plus missing_features (pre-batch names gone
    after the rollback — an over-eager undo) when any. features_remaining uses
    the receipt measure."""
    missing: list[str] = []
    if pre_names is None or post_names is None:
        leftover: list[str] = []
        rolled = False
    else:
        pre_set, post_set = set(pre_names), set(post_names)
        leftover = [n for n in post_names if n not in pre_set]
        missing = [n for n in pre_names if n not in post_set]
        rolled = not leftover and not missing and len(post_names) == len(pre_names)
    out = {
        "rolled_back": rolled,
        "rollback_removed": max(0, int(removed)),
        "rollback_leftover": leftover,
        "features_remaining": features_remaining,
    }
    if not rolled:
        out["leftover_features"] = leftover
    if missing:
        out["missing_features"] = missing
    return out


def _sketch_state_note(active: bool, name: str | None, expected: str | None) -> str:
    """Tail for a failed sketch-consuming feature, built from a LIVE read
    AFTER the failure — never an assumed re-open. The C# add-in emits the
    same shape: 'sketch_state: active=<true|false> name=<name|none>'."""
    state = f"sketch_state: active={'true' if active else 'false'} name={name or 'none'}"
    # "Sketch?" = open but its name is unreadable: can't prove it differs.
    if active and (expected is None or name in (expected, "Sketch?")):
        return f"{state}. Sketch '{name}' is open for editing."
    if active:
        return f"{state}. A different sketch is open (not '{expected}')."
    target = f"edit_sketch('{expected}')" if expected else "edit_sketch"
    return f"{state}. The sketch is NOT open: reopen it with {target} before fixing the profile."


def _stamp_sketch_after_rollback(failure: dict, state: tuple[bool, str | None] | None) -> dict:
    """Stamp the LIVE post-rollback sketch state on a batch failure dict.

    A failed extrude/cut's error carries a 'sketch_state:' tail read at the
    failure — BEFORE the batch rollback, which then removes that very sketch,
    so acting on the tail (edit_sketch, fix the profile) loops. ``state`` is
    (active, name) re-read AFTER the rollback, or None when that read failed:
    the key is then omitted, never guessed. Adds sketch_state_after_rollback
    {active, name} and replaces the tail with what is true now. The C# add-in's
    ExecuteBatch emits the same."""
    if state is None:
        return failure
    active = bool(state[0])
    name = state[1] if active else None
    failure["sketch_state_after_rollback"] = {"active": active, "name": name}
    err = failure.get("error")
    if isinstance(err, dict):
        after = f"active={'true' if active else 'false'} name={name or 'none'}"
        text = err.get("message")
        if isinstance(text, str) and "sketch_state:" in text:
            err["message"] = (
                text[:text.index("sketch_state:")]
                + "The batch was rolled back, with any sketch it drew: correct it and send it "
                f"again. sketch_state now: {after}."
            )
    return failure


def _batch_jsonify(value):
    """Coerce a Protocol return (dataclass / dict / scalar) into a JSON-shaped
    value so the mock/COM batch result matches the add-in's JSON output."""
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value


# --------------------------------------------------------------------------- #
# Declarative edge selectors (build123d-style; resolve over list_edges output)
# --------------------------------------------------------------------------- #
# A selector picks edges by INTENT — "the circular edges", "the edge at z=15",
# "the largest-radius edge" — instead of an index the LLM has to read out of a
# list_edges dump and guess at. It is a CLOSED, fixed schema (no expressions, no
# code): it only SELECTS AMONG existing edges, never creates geometry, so it
# stays inside the constrained tool surface. It resolves as a pure
# transform over the list_edges descriptors, so the same logic serves the mock,
# the COM driver, and the add-in path.
_SELECTOR_GEOMS = frozenset({"any", "circle", "line", "arc", "other"})
_SELECTOR_AXIS_INDEX = {"x": 0, "y": 1, "z": 2}
_SELECTOR_TOP_KEYS = frozenset({"type", "filter", "sort", "pick", "scope"})
_SELECTOR_FILTER_KEYS = frozenset({
    "geom", "axis", "min_mm", "max_mm", "at_mm", "tol_mm",
    "radius_mm", "radius_tol_mm", "body", "within_mm", "closed",
})
_SELECTOR_SORT_KEYS = frozenset({"axis", "dir"})


def _selector_region(flt: dict) -> list[float] | None:
    """The filter's within_mm box [x0, y0, z0, x1, y1, z1], or None."""
    box = flt.get("within_mm")
    if box is None:
        return None
    if not isinstance(box, (list, tuple)) or len(box) != 6 or any(
        float(box[i]) > float(box[i + 3]) for i in range(3)
    ):
        raise ValueError("selector.filter.within_mm must be [x0,y0,z0,x1,y1,z1] with min <= max")
    return [float(v) for v in box]


def _in_region(point, box: list[float]) -> bool:
    return point is not None and all(
        box[i] - 1e-3 <= float(point[i]) <= box[i + 3] + 1e-3 for i in range(3))


def _selector_rep_point(edge: dict) -> list | None:
    """The point a selector reasons about for an edge: a line's chord midpoint,
    or a circle's center (closed circles have no midpoint)."""
    return edge.get("midpoint_mm") or edge.get("center_mm")


def resolve_edge_selector(edges: list[dict], selector: dict) -> list[dict]:
    """Resolve a declarative edge selector against `list_edges()` output.

    Returns the matching edge descriptors (a subset of `edges`), in selection
    order. Pure function — no SolidWorks, no I/O — so it is unit-testable and
    backend-agnostic. Raises ValueError on a malformed selector (closed schema).

    selector = {
      "type": "edge",                                 # only "edge" for now
      "filter": {                                     # all optional, ANDed
        "geom": "circle"|"line"|"arc"|"other"|"any",  # match edge["type"]
        "body": "<body_name>",                        # restrict to one body
        "radius_mm": float, "radius_tol_mm": float,   # circle radius (default tol 0.1)
        "closed": bool,                               # full circles only / open edges only
        "axis": "x"|"y"|"z",                          # position axis for the next 3
        "at_mm": float, "tol_mm": float,              # position == at_mm ± tol (default 0.5)
        "min_mm": float, "max_mm": float,             # OR position within [min,max]
        "within_mm": [x0, y0, z0, x1, y1, z1],        # its position inside this box
      },
      "sort": {"axis": "x"|"y"|"z"|"radius", "dir": "asc"|"desc"},
      "pick": "all"|"first"|"last"|<int>|[<int>, ...] # into the filtered+sorted list
    }
    """
    if not isinstance(selector, dict):
        raise ValueError("selector must be a dict")
    extra = set(selector) - _SELECTOR_TOP_KEYS
    if extra:
        raise ValueError(
            f"selector: unknown key(s) {sorted(extra)}; allowed {sorted(_SELECTOR_TOP_KEYS)}"
        )
    if selector.get("type", "edge") != "edge":
        raise ValueError("selector.type must be 'edge' (face selectors not yet supported)")

    # scope: "all" (default) | "body:<name>" here. "new"/"last_feature" (Select.
    # LAST/NEW) only mean something INSIDE execute_batch — there's no "previous op"
    # for a standalone call — so the add-in resolves those; reject them here.
    scope = selector.get("scope")
    if scope is not None:
        if scope in ("new", "last_feature"):
            raise ValueError(
                "selector.scope 'new'/'last_feature' only works inside execute_batch "
                "(resolved in-process by the add-in); omit scope for a standalone fillet/chamfer"
            )
        if isinstance(scope, str) and scope.startswith("body:"):
            bn = scope[len("body:"):]
            edges = [e for e in edges if e.get("body_name") == bn]
        elif scope != "all":
            raise ValueError("selector.scope must be 'all', 'body:<name>', 'new', or 'last_feature'")

    flt = selector.get("filter") or {}
    if not isinstance(flt, dict):
        raise ValueError("selector.filter must be a dict")
    extra_f = set(flt) - _SELECTOR_FILTER_KEYS
    if extra_f:
        raise ValueError(
            f"selector.filter: unknown key(s) {sorted(extra_f)}; allowed {sorted(_SELECTOR_FILTER_KEYS)}"
        )
    geom = str(flt.get("geom", "any")).lower()
    if geom not in _SELECTOR_GEOMS:
        raise ValueError(f"selector.filter.geom must be one of {sorted(_SELECTOR_GEOMS)}")

    axis_key = flt.get("axis")
    axis_idx = None
    if axis_key is not None:
        axis_idx = _SELECTOR_AXIS_INDEX.get(str(axis_key).lower())
        if axis_idx is None:
            raise ValueError("selector.filter.axis must be 'x', 'y' or 'z'")
    _positional = [k for k in ("at_mm", "min_mm", "max_mm") if k in flt]
    if _positional and axis_idx is None:
        raise ValueError(
            f"selector.filter has position key(s) {_positional} but no 'axis' "
            "— pass axis 'x'|'y'|'z', otherwise the position filter would "
            "silently match every edge"
        )

    region = _selector_region(flt)

    def _passes(edge: dict) -> bool:
        etype = str(edge.get("type", "other")).lower()
        if region is not None and not _in_region(_selector_rep_point(edge), region):
            return False
        if "closed" in flt and bool(flt["closed"]) != (
                edge.get("center_mm") is not None and edge.get("midpoint_mm") is None):
            return False
        # list_edges calls every circular edge "circle"; an arc is one that is not closed.
        if geom == "arc" and etype == "circle" and edge.get("midpoint_mm") is not None:
            etype = "arc"
        if geom != "any" and etype != geom:
            return False
        if "body" in flt and edge.get("body_name") != flt["body"]:
            return False
        if "radius_mm" in flt:
            r = edge.get("radius_mm")
            if r is None:
                return False
            tol = float(flt.get("radius_tol_mm", 0.1))
            if abs(float(r) - float(flt["radius_mm"])) > tol:
                return False
        if axis_idx is not None and any(k in flt for k in ("at_mm", "min_mm", "max_mm")):
            pt = _selector_rep_point(edge)
            if pt is None or len(pt) <= axis_idx:
                return False
            v = float(pt[axis_idx])
            if "at_mm" in flt and abs(v - float(flt["at_mm"])) > float(flt.get("tol_mm", 0.5)):
                return False
            if "min_mm" in flt and v < float(flt["min_mm"]):
                return False
            if "max_mm" in flt and v > float(flt["max_mm"]):
                return False
        return True

    matched = [e for e in edges if _passes(e)]

    sort = selector.get("sort")
    if sort is not None:
        if not isinstance(sort, dict):
            raise ValueError("selector.sort must be a dict")
        extra_s = set(sort) - _SELECTOR_SORT_KEYS
        if extra_s:
            raise ValueError(f"selector.sort: unknown key(s) {sorted(extra_s)}")
        saxis = str(sort.get("axis", "z")).lower()
        sdir = str(sort.get("dir", "asc")).lower()
        if sdir not in ("asc", "desc"):
            raise ValueError("selector.sort.dir must be 'asc' or 'desc'")
        if saxis == "radius":
            def _key(e):
                r = e.get("radius_mm")
                return float(r) if r is not None else float("-inf")
        else:
            si = _SELECTOR_AXIS_INDEX.get(saxis)
            if si is None:
                raise ValueError("selector.sort.axis must be 'x', 'y', 'z' or 'radius'")

            def _key(e, si=si):
                pt = _selector_rep_point(e)
                return float(pt[si]) if (pt and len(pt) > si) else float("-inf")

        matched = sorted(matched, key=_key, reverse=(sdir == "desc"))

    pick = selector.get("pick", "all")
    if pick == "all":
        return matched
    if pick == "first":
        return matched[:1]
    if pick == "last":
        return matched[-1:]
    if isinstance(pick, bool):
        raise ValueError("selector.pick must be 'all'|'first'|'last'|int|[int,...]")
    if isinstance(pick, int):
        return [matched[pick]] if -len(matched) <= pick < len(matched) else []
    if isinstance(pick, list):
        out = []
        for idx in pick:
            if isinstance(idx, bool) or not isinstance(idx, int):
                raise ValueError("selector.pick list must contain integers")
            if -len(matched) <= idx < len(matched):
                out.append(matched[idx])
        return out
    raise ValueError("selector.pick must be 'all'|'first'|'last'|int|[int,...]")


_FACE_GEOMS = frozenset({"any", "planar", "cylindrical", "conical", "spherical", "other"})
_FACE_TOP_KEYS = frozenset({"type", "filter", "sort", "pick", "scope"})
_FACE_FILTER_KEYS = frozenset({
    "geom", "axis", "min_mm", "max_mm", "at_mm", "tol_mm",
    "normal_axis", "min_area_mm2", "max_area_mm2", "body",
    "radius_mm", "radius_tol_mm", "within_mm", "direction",
})
# face normal pointing "along" one of the signed world axes (planar faces)
_NORMAL_AXES = {
    "+x": (0, 1.0), "-x": (0, -1.0),
    "+y": (1, 1.0), "-y": (1, -1.0),
    "+z": (2, 1.0), "-z": (2, -1.0),
}


def resolve_face_selector(faces: list[dict], selector: dict) -> list[dict]:
    """Resolve a declarative FACE selector against `list_faces()` output — the
    face twin of `resolve_edge_selector`. Faces are reasoned about by centroid,
    type, normal direction, and area. Pure / backend-agnostic; closed schema
    (selects among existing faces, never creates geometry).

    selector = {
      "type": "face",
      "filter": {
        "geom": "planar"|"cylindrical"|"conical"|"spherical"|"other"|"any",
        "body": "<name>",
        "normal_axis": "+x"|"-x"|"+y"|"-y"|"+z"|"-z",   # planar: normal points along
        "axis": "x"|"y"|"z", "at_mm"/"tol_mm" or "min_mm"/"max_mm",  # centroid pos
        "min_area_mm2": float, "max_area_mm2": float,
        "radius_mm": float, "radius_tol_mm": float,     # cylindrical (default tol 0.1)
        "direction": "x"|"y"|"z",                       # cylinder/cone axis runs along
        "within_mm": [x0, y0, z0, x1, y1, z1],          # the WHOLE face inside this box
      },
      "sort": {"axis": "x"|"y"|"z"|"area", "dir": "asc"|"desc"},
      "pick": "all"|"first"|"last"|<int>|[<int>, ...],
    }
    """
    if not isinstance(selector, dict):
        raise ValueError("selector must be a dict")
    extra = set(selector) - _FACE_TOP_KEYS
    if extra:
        raise ValueError(f"selector: unknown key(s) {sorted(extra)}; allowed {sorted(_FACE_TOP_KEYS)}")
    if selector.get("type", "face") != "face":
        raise ValueError("selector.type must be 'face' for face selection")

    scope = selector.get("scope")
    if scope is not None:
        if scope in ("new", "last_feature"):
            raise ValueError(
                "selector.scope 'new'/'last_feature' only works inside execute_batch "
                "(resolved in-process by the add-in); omit scope for a standalone call"
            )
        if isinstance(scope, str) and scope.startswith("body:"):
            faces = [f for f in faces if f.get("body_name") == scope[len("body:"):]]
        elif scope != "all":
            raise ValueError("selector.scope must be 'all', 'body:<name>', 'new', or 'last_feature'")

    flt = selector.get("filter") or {}
    if not isinstance(flt, dict):
        raise ValueError("selector.filter must be a dict")
    extra_f = set(flt) - _FACE_FILTER_KEYS
    if extra_f:
        raise ValueError(f"selector.filter: unknown key(s) {sorted(extra_f)}; allowed {sorted(_FACE_FILTER_KEYS)}")
    geom = str(flt.get("geom", "any")).lower()
    if geom not in _FACE_GEOMS:
        raise ValueError(f"selector.filter.geom must be one of {sorted(_FACE_GEOMS)}")

    axis_idx = None
    if flt.get("axis") is not None:
        axis_idx = _SELECTOR_AXIS_INDEX.get(str(flt["axis"]).lower())
        if axis_idx is None:
            raise ValueError("selector.filter.axis must be 'x', 'y' or 'z'")
    _positional = [k for k in ("at_mm", "min_mm", "max_mm") if k in flt]
    if _positional and axis_idx is None:
        raise ValueError(
            f"selector.filter has position key(s) {_positional} but no 'axis' "
            "— pass axis 'x'|'y'|'z', otherwise the position filter would "
            "silently match every face"
        )
    na_idx = na_sign = None
    if flt.get("normal_axis") is not None:
        na = _NORMAL_AXES.get(str(flt["normal_axis"]).lower())
        if na is None:
            raise ValueError("selector.filter.normal_axis must be +x/-x/+y/-y/+z/-z")
        na_idx, na_sign = na

    region = _selector_region(flt)
    direction = None
    if flt.get("direction") is not None:
        direction = _SELECTOR_AXIS_INDEX.get(str(flt["direction"]).lower())
        if direction is None:
            raise ValueError("selector.filter.direction must be 'x', 'y' or 'z'")

    def _passes(face: dict) -> bool:
        if region is not None:
            fb = face.get("box_mm") or [*(face.get("centroid_mm") or [math.inf] * 3)] * 2
            if not (_in_region(fb[:3], region) and _in_region(fb[3:], region)):
                return False
        if direction is not None:
            a = face.get("axis")
            if a is None or abs(float(a[direction])) < 0.999:
                return False
        if "radius_mm" in flt:
            r = face.get("radius_mm")
            if r is None or abs(float(r) - float(flt["radius_mm"])) > float(
                flt.get("radius_tol_mm", 0.1)):
                return False
        if geom != "any" and str(face.get("type", "other")).lower() != geom:
            return False
        if "body" in flt and face.get("body_name") != flt["body"]:
            return False
        if axis_idx is not None and any(k in flt for k in ("at_mm", "min_mm", "max_mm")):
            c = face.get("centroid_mm")
            if c is None or len(c) <= axis_idx:
                return False
            v = float(c[axis_idx])
            if "at_mm" in flt and abs(v - float(flt["at_mm"])) > float(flt.get("tol_mm", 0.5)):
                return False
            if "min_mm" in flt and v < float(flt["min_mm"]):
                return False
            if "max_mm" in flt and v > float(flt["max_mm"]):
                return False
        if na_idx is not None:
            n = face.get("normal")
            if n is None or len(n) <= na_idx:
                return False
            if float(n[na_idx]) * na_sign < 0.9:  # unit normal pointing along the signed axis
                return False
        if "min_area_mm2" in flt or "max_area_mm2" in flt:
            a = face.get("area_mm2")
            if a is None:
                return False
            if "min_area_mm2" in flt and float(a) < float(flt["min_area_mm2"]):
                return False
            if "max_area_mm2" in flt and float(a) > float(flt["max_area_mm2"]):
                return False
        return True

    matched = [f for f in faces if _passes(f)]

    sort = selector.get("sort")
    if sort is not None:
        if not isinstance(sort, dict):
            raise ValueError("selector.sort must be a dict")
        extra_s = set(sort) - _SELECTOR_SORT_KEYS
        if extra_s:
            raise ValueError(f"selector.sort: unknown key(s) {sorted(extra_s)}")
        sdir = str(sort.get("dir", "asc")).lower()
        if sdir not in ("asc", "desc"):
            raise ValueError("selector.sort.dir must be 'asc' or 'desc'")
        saxis = str(sort.get("axis", "z")).lower()
        if saxis == "area":
            def _key(f):
                a = f.get("area_mm2")
                return float(a) if a is not None else float("-inf")
        else:
            si = _SELECTOR_AXIS_INDEX.get(saxis)
            if si is None:
                raise ValueError("selector.sort.axis must be 'x', 'y', 'z' or 'area'")

            def _key(f, si=si):
                c = f.get("centroid_mm")
                return float(c[si]) if (c and len(c) > si) else float("-inf")

        matched = sorted(matched, key=_key, reverse=(sdir == "desc"))

    pick = selector.get("pick", "all")
    if pick == "all":
        return matched
    if pick == "first":
        return matched[:1]
    if pick == "last":
        return matched[-1:]
    if isinstance(pick, bool):
        raise ValueError("selector.pick must be 'all'|'first'|'last'|int|[int,...]")
    if isinstance(pick, int):
        return [matched[pick]] if -len(matched) <= pick < len(matched) else []
    if isinstance(pick, list):
        out = []
        for idx in pick:
            if isinstance(idx, bool) or not isinstance(idx, int):
                raise ValueError("selector.pick list must contain integers")
            if -len(matched) <= idx < len(matched):
                out.append(matched[idx])
        return out
    raise ValueError("selector.pick must be 'all'|'first'|'last'|int|[int,...]")


def _describe_from_feature_dims(ftype: str, dims: dict | None) -> dict:
    """Derive {through, depth_mm, internal} from a built feature's canonical dims.

    The graceful-degrade path shared by the mock and the COM driver (no deep
    feature-definition read). hole_wizard encodes depth in D2 (0.0 == through);
    cut_extrude's D1 is a depth but its through-vs-blind is NOT in plain dims, so
    it stays unknown (None) until the add-in's GetDefinition path fills it.
    Returns None fields when the signal isn't present (e.g. live COM hole-wizard
    dims come back empty)."""
    dims = dims or {}
    through: bool | None = None
    depth_mm: float | None = None
    internal: bool | None = None
    if ftype == "hole_wizard":
        d2 = dims.get("D2")
        if d2 is None:
            through, depth_mm = None, None
        elif float(d2) == 0.0:
            through, depth_mm = True, None
        else:
            through, depth_mm = False, float(d2)
        internal = True
    elif ftype == "cut_extrude":
        d1 = dims.get("D1")
        depth_mm = float(d1) if d1 is not None else None
    return {"through": through, "depth_mm": depth_mm, "internal": internal}


def _describe_feature_from_features(feature_name: str, features, source: str) -> dict:
    """Shared describe_feature body: find a Feature by name in a feature list and
    derive its definition from dims. Used by the mock and the COM degrade path."""
    for f in features or []:
        if f.name == feature_name:
            base = _describe_from_feature_dims(f.type, f.dimensions)
            return {"name": feature_name, "type": f.type, "found": True, "source": source, **base}
    return {
        "name": feature_name, "type": None, "found": False,
        "through": None, "depth_mm": None, "internal": None, "source": source,
    }


def _norm_material_text(text: str) -> str:
    """Casefold + strip diacritics so accents never decide a match (UI-locale names)."""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _parse_sldmat(path: str) -> dict[str, list[str]]:
    """Parse a .sldmat XML database into {classification: [material names]}.

    The .sldmat schema: root <mstns:materials> (namespaced) containing
    UN-namespaced <classification name="..."> elements, each holding
    <material name="..."> children. Files ship UTF-16 with an XML
    declaration, which ElementTree honors. Raises on unreadable/invalid
    files — callers decide whether that is fatal.
    """
    import xml.etree.ElementTree as ET

    root = ET.parse(path).getroot()
    catalog: dict[str, list[str]] = {}
    for cls in root.iter("classification"):
        cls_name = cls.get("name") or "(unclassified)"
        names = [m.get("name") for m in cls.iter("material") if m.get("name")]
        if names:
            catalog.setdefault(cls_name, []).extend(names)
    return catalog


def _build_materials_result(
    databases: list[tuple[str, dict[str, list[str]] | None, str | None]],
    query: str | None,
    limit: int,
) -> dict:
    """Shared list_materials body (mock + COM): filter, cap, and shape.

    `databases` is a list of (path, catalog, error) — catalog is
    {classification: [names]} for a parsed DB, error a message for an
    unreadable one. A query matches a material when its normalized text
    appears in the material name OR its classification name.
    """
    if query is not None and not isinstance(query, str):
        raise ValueError(f"query must be a string or None; got {type(query).__name__}")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit must be a positive int; got {limit!r}")

    norm_query = _norm_material_text(query) if query and query.strip() else ""
    out_dbs: list[dict] = []
    matched = 0
    returned = 0
    for path, catalog, error in databases:
        if error is not None:
            out_dbs.append({"path": path, "error": error})
            continue
        kept: dict[str, list[str]] = {}
        count = 0
        db_matched = 0
        for cls_name, names in (catalog or {}).items():
            cls_hit = norm_query and norm_query in _norm_material_text(cls_name)
            for name in names:
                if norm_query and not cls_hit and norm_query not in _norm_material_text(name):
                    continue
                matched += 1
                db_matched += 1
                if returned < limit:
                    kept.setdefault(cls_name, []).append(name)
                    returned += 1
                    count += 1
        if kept or db_matched or not norm_query:
            # Per-DB `matched` keeps a limit-truncated DB honest: without it,
            # a DB whose hits fell past the cap reads as having 0 materials
            # (or, with a query, would vanish from the output entirely).
            out_dbs.append(
                {
                    "path": path,
                    "classifications": kept,
                    "material_count": count,
                    "matched": db_matched,
                }
            )
    return {
        "databases": out_dbs,
        "matched": matched,
        "returned": returned,
        "truncated": matched > returned,
        "query": query or "",
    }


def _material_catalog_names(listing: dict) -> list[str]:
    """Flatten a list_materials result into its material names (dedup, ordered)."""
    names: list[str] = []
    for db in (listing or {}).get("databases", []):
        for cls_names in (db.get("classifications") or {}).values():
            for n in cls_names:
                if n not in names:
                    names.append(n)
    return names


def _material_alias_for(name: str, catalog: list[str]) -> str | None:
    """The catalog's own spelling of `name` when only case or accents differ, else
    None. Never returns a name absent from the catalog."""
    by_norm = {_norm_material_text(c): c for c in catalog}
    hit = by_norm.get(_norm_material_text(name.strip()))
    return hit if hit != name else None


def _closest_material_names(name: str, catalog: list[str], n: int = 5) -> list[str]:
    """Up to `n` catalog names closest to `name` (accent/case-insensitive)."""
    by_norm = {_norm_material_text(c): c for c in catalog}
    close = difflib.get_close_matches(
        _norm_material_text(name), list(by_norm), n=n, cutoff=0.4
    )
    return [by_norm[c] for c in close]


# Substring every backend's "name not applied" error carries (mock, COM, and
# the C# add-in) — the ONLY failure the alias retry reacts to; a missing
# document / bad database path is re-raised untouched.
_MATERIAL_NOT_APPLIED_EN = "did not apply material"


def apply_material_with_alias(client, name: str, database_path: str | None = None) -> dict:
    """set_material with one deterministic retry, shared by every backend: try
    `name`; if SolidWorks does not apply it, retry ONCE with the catalog's own
    spelling when only case or accents differ.
    On a miss, raise listing the closest catalog names — never an invented one.
    Every raise carries the backend's own error text (incl. the material that
    is currently applied), flattened to one line."""
    try:
        return client.set_material(name=name, database_path=database_path)
    except SolidWorksError as first:
        if _MATERIAL_NOT_APPLIED_EN not in str(first):
            raise
        try:
            catalog = _material_catalog_names(
                client.list_materials(database_path=database_path, limit=100000)
            )
        except Exception:  # noqa: BLE001 — no readable catalog: report the original
            raise first
        # Detail = the backend's own message, flattened to one line. (A legacy
        # add-in DLL's {type, es, en} error already arrives English-only: see
        # addin_client._normalize_error.)
        first_detail = " ".join(str(first).split())
        if name in catalog:
            # Exact catalog name, still not applied: no alias can help — the
            # database (path) is the suspect, not the spelling.
            raise SolidWorksError(
                f"Material {name!r} exists in the catalog but SolidWorks did "
                f"not apply it — check database_path. Detail: {first_detail}"
            ) from first
        alias = _material_alias_for(name, catalog)
        if alias is None:
            closest = _closest_material_names(name, catalog)
            raise SolidWorksError(
                f"SolidWorks did not apply material {name!r} and the catalog "
                f"does not have it. Closest: {closest}. Pass a "
                f"list_materials name verbatim. Detail: {first_detail}"
            ) from first
        try:
            result = client.set_material(name=alias, database_path=database_path)
        except SolidWorksError as retry:
            retry_detail = " ".join(str(retry).split())
            raise SolidWorksError(
                f"Requested {name!r} → alias {alias!r}: "
                + (retry_detail or "the alias was not applied either.")
            ) from retry
        if isinstance(result, dict):
            result = {**result, "requested": name}
        return result


# Stamped on get_mass_properties when a sketch is in edit mode at read time —
# the numbers are unreliable until it is exited (the C# add-in emits the same).
_MASS_SKETCH_OPEN = {
    "sketch_open": True,
    "warning": "A sketch is open for editing: mass may be unreliable; exit "
               "it and re-read.",
}


def _ensure_parent_dir(path: str) -> list[str]:
    """save_as creates a missing parent folder (exist_ok) so a fresh output path
    doesn't cost a failed save + a retry. Shared by the mock and COM drivers.
    Returns the folders THIS call created, outermost first (the result's
    created_dirs; _remove_created_dirs undoes them if the save then fails)."""
    parent = os.path.dirname(path)
    if not parent:
        return []
    missing: list[str] = []
    d = os.path.abspath(parent)
    while d and not os.path.isdir(d):
        missing.insert(0, d)
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as e:
        _remove_created_dirs([m for m in missing if os.path.isdir(m)])
        raise SolidWorksError(
            f"Could not create the destination folder {parent!r}: {e}"
        ) from e
    return missing


def _remove_created_dirs(created: list[str]) -> None:
    """Undo _ensure_parent_dir after a failed save: rmdir deepest-first, empty
    folders only (never touches anything the failed save may have left)."""
    for d in reversed(created):
        try:
            os.rmdir(d)
        except OSError:
            pass


class SolidWorksClient(Protocol):
    """What every SolidWorks client (mock or real-COM) must implement."""

    # --- Stage 2: parts ---

    def get_active_part_info(self) -> PartInfo: ...

    def modify_dimension(
        self, feature_name: str, dimension_name: str, new_value_mm: float
    ) -> Feature: ...

    def list_dimensions(self) -> list[dict]: ...

    # --- Milestone 1: assemblies + configurations ---

    def get_active_assembly_info(self) -> AssemblyInfo: ...

    def insert_component(
        self,
        file_path: str,
        x_mm: float = 0.0,
        y_mm: float = 0.0,
        z_mm: float = 0.0,
        config_name: str = "",
    ) -> Component: ...

    def move_component(
        self,
        component_name: str,
        origin_mm: list[float],
        rotation_rows: list[float] | None = None,
    ) -> dict: ...

    def add_concentric_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate: ...

    def add_coincident_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate: ...

    def add_distance_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        distance_mm: float,
        align: str = "ALIGNED",
    ) -> Mate: ...

    def add_angle_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        angle_deg: float,
        align: str = "ALIGNED",
    ) -> Mate: ...

    def add_global_variable(
        self,
        name: str,
        value: float,
        units: str = "mm",
    ) -> GlobalVariable: ...

    def set_global_variable(
        self,
        name: str,
        new_value: float,
        units: str | None = None,
    ) -> GlobalVariable: ...

    def add_sketch_dimension(
        self,
        entity_x_mm: float,
        entity_y_mm: float,
        value_mm: float,
        text_offset_x_mm: float = 20.0,
        text_offset_y_mm: float = 10.0,
        entity_z_mm: float = 0.0,
    ) -> str: ...

    def add_sketch_chamfer(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        distance_mm: float,
        z_mm: float = 0.0,
    ) -> dict: ...

    def add_sketch_fillet(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        radius_mm: float,
        z_mm: float = 0.0,
    ) -> dict: ...

    def add_sketch_relation(
        self,
        relation: str,
        entity_points_mm: list[list[float]],
    ) -> dict: ...

    def set_sketch_exact_mode(self, enabled: bool) -> dict: ...

    # --- Performance / batching ---

    def begin_batch(self) -> dict: ...

    def end_batch(self, rebuild: bool = True) -> dict: ...

    def execute_batch(self, ops: list[dict], rebuild: bool = True) -> dict: ...

    def edit_sketch(self, sketch_name: str) -> dict: ...

    def rollback_to_feature(self, feature_name: str) -> dict: ...

    def rollback_to_end(self) -> dict: ...

    def set_component_suppression(
        self,
        component_name: str,
        suppressed: bool | None = None,
        config_scope: str = "this",
        config_names: list[str] | None = None,
        state: str | None = None,
    ) -> Component: ...

    def set_components_suppression(
        self,
        component_names: list[str],
        state: str = "suppressed",
        config_scope: str = "this",
        config_names: list[str] | None = None,
    ) -> list[Component]: ...

    def set_mate_suppression(
        self, mate_name: str, suppressed: bool
    ) -> Mate: ...

    def add_mate_by_face_position(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
        mate_type: str = "coincident",
        distance_mm: float = 0.0,
        align: str = "ANTIALIGNED",
    ) -> Mate: ...

    def stack_components(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
    ) -> list[Mate]: ...

    def create_configuration(
        self, name: str, parent: str = "", description: str = ""
    ) -> str: ...

    def activate_configuration(self, name: str) -> str: ...

    def delete_configuration(self, name: str) -> str: ...

    def save_active_document(self) -> dict: ...

    def save_as(self, path: str) -> dict: ...

    def open_document(self, path: str) -> dict: ...

    def is_document_open(self, path: str) -> bool: ...

    def close_active_document(self, force: bool = False) -> dict: ...

    # --- Custom properties (batch automation lane, Tier 1) ---

    def get_custom_properties(self, config: str = "") -> dict: ...

    def set_custom_property(self, name: str, value: str, config: str = "") -> dict: ...

    def export_document(self, path: str) -> dict: ...

    def force_rebuild(self) -> dict: ...

    def check_interference(self) -> dict: ...

    def get_bom(self) -> dict: ...

    # --- Macro execution (AI-authored-macro lane; crosses constraint #2) ---

    def run_macro(self, macro_path: str, module_name: str = "", proc_name: str = "main") -> dict: ...

    # --- Document lifecycle: create new docs, undo ---

    def new_part(self) -> dict: ...

    def new_assembly(self) -> dict: ...

    def undo(self) -> dict: ...

    # --- Milestone 2: sketch primitives & extrusion (create new geometry) ---

    def create_sketch(self, plane_name: str) -> dict: ...

    def create_rectangle(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict: ...

    def create_line(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict: ...

    def create_circle(
        self, cx_mm: float, cy_mm: float, radius_mm: float
    ) -> dict: ...

    def create_arc(
        self,
        cx_mm: float, cy_mm: float,
        radius_mm: float,
        start_angle_deg: float,
        end_angle_deg: float,
        direction: str = "ccw",
    ) -> dict: ...

    def create_slot(
        self,
        x1_mm: float, y1_mm: float,
        x2_mm: float, y2_mm: float,
        width_mm: float,
    ) -> dict: ...

    def create_reference_plane(
        self,
        offset_from: str | None = None,
        offset_mm: float = 0.0,
        *,
        face_centroid_mm: list[float] | None = None,
        points_mm: list[list[float]] | None = None,
    ) -> dict: ...

    def create_spline(self, points_mm: list[list[float]]) -> dict: ...

    def loft_sketches(
        self,
        profile_sketch_names: list[str],
        *,
        guide_sketch_names: list[str] | None = None,
        cut: bool = False,
        merge: bool = True,
    ) -> Feature: ...

    def sheet_metal_base(
        self,
        thickness_mm: float,
        bend_radius_mm: float,
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature: ...

    def sheet_metal_bend(
        self,
        angle_deg: float,
        radius_mm: float,
        fixed_point_mm: list[float],
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature: ...

    # Direct editing: the only way to change a body that has no feature history
    # (an imported STEP). Faces are {"body_name", "index"} from list_faces.
    def move_faces(
        self,
        face_indices: list[dict],
        *,
        offset_mm: float = 0.0,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
    ) -> dict: ...

    def delete_faces(self, face_indices: list[dict]) -> dict: ...

    def combine_bodies(self, operation: str, body_names: list[str]) -> dict: ...

    def move_body(
        self,
        body_name: str,
        *,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
        copies: int = 0,
    ) -> dict: ...

    def extrude_sketch(
        self,
        depth_mm: float,
        end_condition: str = "blind",
        reverse_direction: bool = False,
        merge: bool = True,
        draft_deg: float = 0.0,
        start_offset_mm: float = 0.0,
    ) -> Feature: ...

    def extrude_cut(
        self,
        depth_mm: float = 0.0,
        end_condition: str = "blind",
        reference_name: str | None = None,
        target_bodies: list[str] | None = None,
        offset_reverse: bool = False,
        reverse_direction: bool = False,
        start_condition: str = "sketch_plane",
        start_offset_mm: float = 0.0,
        start_flip: bool = False,
        draft_deg: float = 0.0,
    ) -> Feature: ...

    def create_reference_axis(
        self,
        reference_name: str,
        reference_2: str | None = None,
    ) -> dict: ...

    def linear_pattern(
        self,
        feature_names: list[str],
        direction_reference: str,
        spacing_mm: float,
        count: int,
        reverse: bool = False,
    ) -> Feature: ...

    def circular_pattern(
        self,
        feature_names: list[str],
        axis_name: str,
        count: int,
        total_angle_deg: float = 360.0,
        equal_spacing: bool = True,
        reverse: bool = False,
    ) -> Feature: ...

    def mirror_feature(
        self,
        feature_names: list[str],
        mirror_plane: str,
        geometry_pattern: bool = True,
    ) -> Feature: ...

    def list_edges(
        self,
        body_name: str | None = None,
    ) -> list[dict]: ...

    def chamfer(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        distance_mm: float = 0.0,
        angle_deg: float = 45.0,
        flip: bool = False,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature: ...

    def fillet(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        radius_mm: float = 0.0,
        tangent_propagation: bool = True,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature: ...

    def list_faces(
        self,
        body_name: str | None = None,
    ) -> list[dict]: ...

    def describe_feature(self, feature_name: str) -> dict: ...

    def create_sketch_on_face(
        self,
        face_centroid_mm: list[float],
    ) -> dict: ...

    def revolve_sketch(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
        merge: bool = True,
    ) -> Feature: ...

    def revolve_cut(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
    ) -> Feature: ...

    def shell_part(
        self,
        thickness_mm: float,
        *,
        face_centroids_mm: list[list[float]] | None = None,
        outward: bool = False,
    ) -> Feature: ...

    def set_material(
        self,
        name: str,
        database_path: str | None = None,
    ) -> dict: ...

    def list_materials(
        self,
        query: str | None = None,
        database_path: str | None = None,
        limit: int = 200,
    ) -> dict: ...

    def get_mass_properties(self) -> dict: ...

    def get_bounding_box(self) -> dict: ...

    def capture_views(
        self,
        views: list[str] | None = None,
        with_dims: bool = False,
        section: dict | None = None,
    ) -> list[str]: ...

    def hole_wizard(
        self,
        hole_type: str,                          # key of _HOLE_WIZARD_SIZES
        size: str,                               # "M2" ... "M12", per hole_type
        face_centroid_mm: list[float],           # face from list_faces()
        *,
        end_condition: str = "blind",            # "blind" | "through_all"
        depth_mm: float = 0.0,                   # required for blind
        thread_class: str = "6H",                # ISO 965 — only for tap
        positions_mm: list[list[float]] | None = None,  # [x, y, z] on the face
    ) -> Feature: ...

    def sweep_sketch(
        self,
        profile_sketch_name: str,                # closed sketch (e.g. "Sketch1")
        path_sketch_name: str,                   # open or closed path (e.g. "Sketch2")
        *,
        merge: bool = True,
    ) -> Feature: ...

    def sweep_cut(
        self,
        profile_sketch_name: str,
        path_sketch_name: str,
    ) -> Feature: ...


class MockSolidWorksClient:
    """In-memory mock for development without a SolidWorks install (e.g., on macOS).

    Holds a single fake part with a few features. State persists for the lifetime
    of the process, so successive tool calls within one server session see each
    other's changes.
    """

    def __init__(self) -> None:
        self._part = PartInfo(
            name="bracket_v3",
            is_modified=False,
            features=[
                Feature(
                    name="Boss-Extrude1",
                    type="boss_extrude",
                    dimensions={"D1": 25.0, "D2": 10.0},
                ),
                Feature(
                    name="Fillet1",
                    type="fillet",
                    dimensions={"R1": 2.0},
                ),
                Feature(
                    name="Cut-Extrude1",
                    type="cut_extrude",
                    dimensions={"D1": 5.0},
                ),
            ],
            # Single-body mock part. Multi-body extrude_cut tests append.
            bodies=["Boss-Extrude1"],
        )
        # Empty assembly state — mate/component/config operations populate it.
        # `get_active_assembly_info` returns this; the v0 mock world is a single
        # part *and* a single assembly, both initialised here.
        self._assembly = AssemblyInfo(
            name="bracket_assembly",
            is_modified=False,
            active_config="Default",
            configurations=["Default"],
            components=[],
            mates=[],
        )
        self._mate_counter = 0
        # Milestone 2 sketch-mode state. Mock tracks an in-sketch flag and the
        # rectangles drawn in the active sketch so extrude_sketch can
        # materialize them as a Feature on the mock part.
        self._mock_in_sketch_mode = False
        self._mock_active_sketch: str | None = None
        # Sketch-origin tracking (Milestone 3 commit 4): "plane" or "face",
        # set when entering sketch mode; reset on extrude. Used to flip
        # the default extrude direction for face-anchored cuts.
        self._mock_sketch_origin: str | None = None
        self._mock_sketch_counter = 0
        self._mock_sketch_rectangles: list[dict] = []
        # Records the args of the most recent extrude_cut call so tests can
        # assert that end_condition / target_bodies / reference_name etc. were
        # threaded correctly. None until the first call.
        self._last_extrude_cut: dict | None = None
        # Same idea for extrude_sketch — exposed so tests can assert
        # reverse_direction round-trips.
        self._last_extrude_sketch: dict | None = None
        # Circles drawn in the active sketch (composite tools like
        # build_flange_boss extrude circle profiles).
        self._mock_sketch_circles: list[dict] = []
        # Arcs drawn in the active sketch — for verification only; the mock
        # doesn't materialize them into 3D features. Tests poke this list
        # directly via _last_create_arc.
        self._mock_sketch_arcs: list[dict] = []
        # Lines drawn in the active sketch. Used by revolve_sketch /
        # revolve_cut to detect a non-empty profile (e.g. a polyline
        # silhouette for a turned part).
        self._mock_sketch_lines: list[dict] = []
        # Names of reference planes created via create_reference_plane in this
        # session. create_sketch accepts any name in this set in addition to
        # the 3 default planes.
        self._mock_reference_planes: set[str] = set()
        # Names of reference axes created via create_reference_axis in this
        # session. circular_pattern + revolve_* (future) accept any name here.
        self._mock_reference_axes: set[str] = set()
        # Records args of the most recent pattern/mirror calls so tests can
        # assert that feature_names / axis / spacing etc. round-trip correctly.
        self._last_create_reference_axis: dict | None = None
        self._last_linear_pattern: dict | None = None
        self._last_circular_pattern: dict | None = None
        self._last_mirror_feature: dict | None = None
        # Records the args of the most recent capture_views call so tests
        # can assert views / with_dims round-trip. None until first call.
        self._last_capture_views: dict | None = None
        # Phase 2 introspection + edge-break primitives.
        self._last_chamfer: dict | None = None
        self._last_fillet: dict | None = None
        # Last batch (revolve / shell / material / mass) round-trip state.
        self._last_revolve_sketch: dict | None = None
        self._last_revolve_cut: dict | None = None
        self._last_shell_part: dict | None = None
        self._last_hole_wizard: dict | None = None
        self._last_sweep_sketch: dict | None = None
        self._last_sweep_cut: dict | None = None
        # Material is stored as (name, database_path) — None until set_material
        # is called. set_material returns the previous value to allow callers
        # to detect undo cases without re-reading.
        self._mock_material: tuple[str, str] | None = None
        # Filesystem path for the active part — empty until save_as is called.
        # save_active_document returns this; save_as overwrites it.
        self._mock_saved_path: str = ""
        # Equation-manager state: ordered insertion of GlobalVariable entries.
        # SW models a single equation table per document — the mock preserves
        # that single-table semantics. Keys are names ("A", "B", "C"); values
        # are GlobalVariable instances with their current value+units+index.
        self._mock_global_variables: dict[str, GlobalVariable] = {}
        # Sketch dimensions, keyed by full path "Dn@Sketch1". Each entry is
        # {"value_mm": float, "entity_x_mm": float, "entity_y_mm": float,
        #  "entity_z_mm": float}. Counter per sketch tracks D-index assignment.
        self._mock_sketch_dimensions: dict[str, dict] = {}
        self._mock_sketch_dim_counters: dict[str, int] = {}
        # Sketch chamfers, keyed by an ID. Each entry records the two corner
        # endpoints and the chamfer distance for mock verification.
        self._mock_sketch_chamfers: list[dict] = []
        # Sketch fillets — same shape as chamfers, with radius_mm.
        self._mock_sketch_fillets: list[dict] = []
        # Sketch relations (geometric constraints) added in the active sketch.
        # Each entry: {"relation": str, "points": list, "sketch_name": str}.
        self._mock_sketch_relations: list[dict] = []
        # Rollback view-flag: the index into _part.features the model is rolled
        # back to (features BEFORE this index stay active). None = rolled to
        # end / live. Reversible — features are NOT popped, unlike undo().
        self._mock_rollback_index: int | None = None
        # Which doc kind list_dimensions/modify_dimension operate on. The mock
        # holds a part AND an assembly simultaneously; the live COM client only
        # sees ONE active doc, so the dimension surface must scope the same way
        # (assembly active -> mate dims; part active -> feature/sketch dims).
        self._mock_active_doc_kind: str = "part"
        # Custom properties for the batch automation lane (Tier 1), keyed by
        # path -> config -> name -> value. PERSISTENT across open/close/new
        # (unlike _mock_material) — it models the on-disk metadata of a whole
        # FOLDER of docs, so a set→save→close→re-open→verify round-trip in the
        # cross-file batch driver actually persists. The active doc's props are
        # those at _mock_saved_path (set by open_document/save_as).
        self._mock_doc_props: dict[str, dict[str, dict[str, str]]] = {}
        # Paths exported via export_document (batch Tier 2) — tests assert the
        # batch wrote the neutral-format file. Persistent like _mock_doc_props.
        self._mock_exports: list[str] = []

    # --- Stage 2: parts ---

    def get_active_part_info(self) -> PartInfo:
        return self._part

    def modify_dimension(
        self, feature_name: str, dimension_name: str, new_value_mm: float
    ) -> Feature:
        # Assembly context: the editable dims are the mates' D1 (distance
        # offset in mm / angle in deg). Mirrors the live path, where the
        # active doc decides which Parameter() namespace resolves.
        if self._mock_active_doc_kind == "assembly":
            return self._mock_modify_mate_dimension(
                feature_name, dimension_name, new_value_mm
            )
        # Sketch-dimension routing: feature_name might be a sketch name
        # (e.g., "Sketch1") and the dim's full path "Dn@Sketch1" lives in
        # _mock_sketch_dimensions. Check there first so callers of
        # add_sketch_dimension can roundtrip via modify_dimension uniformly.
        full_path = f"{dimension_name}@{feature_name}"
        if full_path in self._mock_sketch_dimensions:
            self._mock_sketch_dimensions[full_path]["value_mm"] = new_value_mm
            self._part.is_modified = True
            return Feature(
                name=feature_name,
                type="sketch",
                dimensions={dimension_name: new_value_mm},
            )
        feature = next(
            (f for f in self._part.features if f.name == feature_name), None
        )
        if feature is None:
            raise ValueError(f"Feature {feature_name!r} not found")
        if dimension_name not in feature.dimensions:
            raise ValueError(
                f"Dimension {dimension_name!r} not found in feature {feature_name!r}"
            )
        feature.dimensions[dimension_name] = new_value_mm
        self._part.is_modified = True
        return feature

    def _mock_modify_mate_dimension(
        self, feature_name: str, dimension_name: str, new_value: float
    ) -> Feature:
        mate = next(
            (m for m in self._assembly.mates if m.name == feature_name), None
        )
        if mate is None:
            raise ValueError(f"Feature {feature_name!r} not found")
        if dimension_name != "D1" or mate.type not in ("distance", "angle"):
            # Coincident/concentric mates carry no editable dimension.
            raise ValueError(
                f"Dimension {dimension_name!r} not found in feature "
                f"{feature_name!r}"
            )
        if mate.type == "distance":
            mate.distance_mm = float(new_value)
            feat_type = "mate_distance"
        else:
            mate.angle_deg = float(new_value)
            feat_type = "mate_angle"
        self._assembly.is_modified = True
        return Feature(
            name=mate.name, type=feat_type,
            dimensions={"D1": float(new_value)},
        )

    def list_dimensions(self) -> list[dict]:
        # Assembly context: the dimension surface is the mates' D1 values
        # (part feature dims aren't reachable via short paths in an assembly,
        # matching the live Parameter() behavior).
        if self._mock_active_doc_kind == "assembly":
            out: list[dict] = []
            for m in self._assembly.mates:
                if m.type == "distance" and m.distance_mm is not None:
                    value, units, owner_type = (
                        float(m.distance_mm), "mm", "mate_distance"
                    )
                elif m.type == "angle" and m.angle_deg is not None:
                    value, units, owner_type = (
                        float(m.angle_deg), "deg", "mate_angle"
                    )
                else:
                    continue
                out.append({
                    "path": f"D1@{m.name}",
                    "owner": m.name,
                    "owner_type": owner_type,
                    "name": "D1",
                    "value": value,
                    "units": units,
                })
            return out
        out = []
        for f in self._part.features:
            for name, value in f.dimensions.items():
                units = (
                    "deg" if (f.type, name) in _ANGLE_DIMS_NORMALIZED else "mm"
                )
                out.append({
                    "path": f"{name}@{f.name}",
                    "owner": f.name,
                    "owner_type": f.type,
                    "name": name,
                    "value": float(value),
                    "units": units,
                })
        # Sketch dimensions live in their own registry, keyed "Dn@Sketch".
        for path, rec in self._mock_sketch_dimensions.items():
            name, owner = path.split("@", 1)
            out.append({
                "path": path,
                "owner": owner,
                "owner_type": "sketch",
                "name": name,
                "value": float(rec["value_mm"]),
                "units": "mm",
            })
        return out

    # --- Milestone 1: assemblies + configurations ---

    def get_active_assembly_info(self) -> AssemblyInfo:
        return self._assembly

    def insert_component(
        self,
        file_path: str,
        x_mm: float = 0.0,
        y_mm: float = 0.0,
        z_mm: float = 0.0,
        config_name: str = "",
    ) -> Component:
        # Mock doesn't actually load files — derive an instance name from the
        # filename and an instance counter, matching SW's "<basename>-<n>" form.
        del config_name  # unused in mock
        if not file_path:
            raise ValueError("file_path must not be empty")
        # Use the filename stem as the instance basename.
        # Use ntpath so Windows paths keep working when the mock runs on macOS
        # or Linux. ntpath also accepts forward slashes, so POSIX-style fixture
        # paths remain supported.
        from ntpath import basename, splitext

        stem = splitext(basename(file_path))[0]
        existing_count = sum(
            1 for c in self._assembly.components if c.name.startswith(f"{stem}-")
        )
        instance_name = f"{stem}-{existing_count + 1}"
        component = Component(
            name=instance_name, path=file_path, suppressed=False,
            origin_mm=[float(x_mm), float(y_mm), float(z_mm)],
            rotation_rows=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
            # SW auto-fixes the first inserted component; mirror it.
            fixed=not self._assembly.components,
        )
        self._assembly.components.append(component)
        self._assembly.is_modified = True
        return component

    def move_component(
        self,
        component_name: str,
        origin_mm: list[float],
        rotation_rows: list[float] | None = None,
    ) -> dict:
        if not component_name:
            raise ValueError("component_name must not be empty")
        if not isinstance(origin_mm, (list, tuple)) or len(origin_mm) != 3:
            raise ValueError("origin_mm must be [x, y, z] in mm")
        if rotation_rows is not None and len(rotation_rows) != 9:
            raise ValueError(
                "rotation_rows must have 9 row-major values (3x3) or be None"
            )
        component = next(
            (c for c in self._assembly.components if c.name == component_name),
            None,
        )
        if component is None:
            raise ValueError(
                f"Component {component_name!r} not found in active assembly"
            )
        component.origin_mm = [float(v) for v in origin_mm]
        if rotation_rows is not None:
            component.rotation_rows = [float(v) for v in rotation_rows]
        self._assembly.is_modified = True
        return {
            "name": component_name,
            "requested_origin_mm": [float(v) for v in origin_mm],
            "origin_mm": list(component.origin_mm),
            "rotation_rows": list(component.rotation_rows or []),
            "moved": True,
            "fixed": component.fixed,
        }

    def add_concentric_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            "concentric", component1_name, entity1_id, component2_name, entity2_id, align
        )

    def add_coincident_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            "coincident", component1_name, entity1_id, component2_name, entity2_id, align
        )

    def add_distance_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        distance_mm: float,
        align: str = "ALIGNED",
    ) -> Mate:
        mate = self._add_mate(
            "distance",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
        )
        mate.distance_mm = distance_mm
        return mate

    def add_angle_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        angle_deg: float,
        align: str = "ALIGNED",
    ) -> Mate:
        mate = self._add_mate(
            "angle",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
        )
        mate.angle_deg = angle_deg
        return mate

    def add_global_variable(
        self,
        name: str,
        value: float,
        units: str = "mm",
    ) -> GlobalVariable:
        _validate_global_variable_name(name)
        if name in self._mock_global_variables:
            raise ValueError(
                f"Global variable {name!r} already exists. Use set_global_variable "
                f"to change its value."
            )
        equation = _format_equation_string(name, value, units)
        gv = GlobalVariable(
            name=name,
            value=float(value),
            units=units,
            equation=equation,
            index=len(self._mock_global_variables),
        )
        self._mock_global_variables[name] = gv
        self._part.is_modified = True
        return gv

    def set_global_variable(
        self,
        name: str,
        new_value: float,
        units: str | None = None,
    ) -> GlobalVariable:
        existing = self._mock_global_variables.get(name)
        if existing is None:
            raise ValueError(
                f"Global variable {name!r} not found. Call add_global_variable first."
            )
        effective_units = units if units is not None else existing.units
        if effective_units not in _VALID_GLOBAL_VARIABLE_UNITS:
            raise ValueError(
                f"units must be one of {_VALID_GLOBAL_VARIABLE_UNITS}; got {effective_units!r}"
            )
        existing.value = float(new_value)
        existing.units = effective_units
        existing.equation = _format_equation_string(name, new_value, effective_units)
        self._part.is_modified = True
        return existing

    def add_sketch_dimension(
        self,
        entity_x_mm: float,
        entity_y_mm: float,
        value_mm: float,
        text_offset_x_mm: float = 20.0,
        text_offset_y_mm: float = 10.0,
        entity_z_mm: float = 0.0,
    ) -> str:
        if value_mm < 0:
            raise ValueError(f"value_mm must be non-negative, got {value_mm}")
        if not self._mock_in_sketch_mode:
            raise ValueError(
                "Cannot add sketch dimension: no sketch is open. "
                "Call create_sketch or create_sketch_on_face first."
            )
        sketch_name = self._mock_active_sketch or "Sketch1"
        counter = self._mock_sketch_dim_counters.get(sketch_name, 0) + 1
        self._mock_sketch_dim_counters[sketch_name] = counter
        dim_name = f"D{counter}@{sketch_name}"
        self._mock_sketch_dimensions[dim_name] = {
            "value_mm": float(value_mm),
            "entity_x_mm": float(entity_x_mm),
            "entity_y_mm": float(entity_y_mm),
            "entity_z_mm": float(entity_z_mm),
            "text_offset_x_mm": float(text_offset_x_mm),
            "text_offset_y_mm": float(text_offset_y_mm),
        }
        self._part.is_modified = True
        return dim_name

    def add_sketch_chamfer(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        distance_mm: float,
        z_mm: float = 0.0,
    ) -> dict:
        if distance_mm <= 0:
            raise ValueError(f"distance_mm must be positive, got {distance_mm}")
        if not self._mock_in_sketch_mode:
            raise ValueError(
                "Cannot add sketch chamfer: no sketch is open. "
                "Call create_sketch or create_sketch_on_face first."
            )
        sketch_name = self._mock_active_sketch or "Sketch1"
        entry = {
            "sketch_name": sketch_name,
            "line1_x_mm": float(line1_x_mm),
            "line1_y_mm": float(line1_y_mm),
            "line2_x_mm": float(line2_x_mm),
            "line2_y_mm": float(line2_y_mm),
            "z_mm": float(z_mm),
            "distance_mm": float(distance_mm),
            "type": "equal_distance",
        }
        self._mock_sketch_chamfers.append(entry)
        self._part.is_modified = True
        return entry

    def add_sketch_fillet(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        radius_mm: float,
        z_mm: float = 0.0,
    ) -> dict:
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive, got {radius_mm}")
        if not self._mock_in_sketch_mode:
            raise ValueError(
                "Cannot add sketch fillet: no sketch is open. "
                "Call create_sketch or create_sketch_on_face first."
            )
        sketch_name = self._mock_active_sketch or "Sketch1"
        entry = {
            "sketch_name": sketch_name,
            "line1_x_mm": float(line1_x_mm),
            "line1_y_mm": float(line1_y_mm),
            "line2_x_mm": float(line2_x_mm),
            "line2_y_mm": float(line2_y_mm),
            "z_mm": float(z_mm),
            "radius_mm": float(radius_mm),
            "type": "round",
        }
        self._mock_sketch_fillets.append(entry)
        self._part.is_modified = True
        return entry

    def add_sketch_relation(
        self,
        relation: str,
        entity_points_mm: list[list[float]],
    ) -> dict:
        rel = str(relation).strip().lower()
        if rel not in _SKETCH_RELATION_ARITY:
            raise ValueError(
                f"relation must be one of {sorted(_SKETCH_RELATION_ARITY)}; "
                f"got {relation!r}"
            )
        if not self._mock_in_sketch_mode:
            raise ValueError(
                "Cannot add sketch relation: no sketch is open. "
                "Call create_sketch or create_sketch_on_face first."
            )
        expected = _SKETCH_RELATION_ARITY[rel]
        pts = list(entity_points_mm or [])
        if len(pts) != expected:
            raise ValueError(
                f"relation {rel!r} needs {expected} entity point(s); "
                f"got {len(pts)}"
            )
        sketch_name = self._mock_active_sketch or "Sketch1"
        entry = {
            "relation": rel,
            "constraint": _SKETCH_RELATION_MAP[rel],
            "points": [[float(c) for c in p] for p in pts],
            "sketch_name": sketch_name,
        }
        self._mock_sketch_relations.append(entry)
        self._part.is_modified = True
        return entry

    def set_sketch_exact_mode(self, enabled: bool) -> dict:
        # Mock has no inference engine to disable; just record the toggle so
        # call-flow parity with the live driver is preserved.
        previous = getattr(self, "_mock_exact_mode", False)
        self._mock_exact_mode = bool(enabled)
        return {"exact": bool(enabled), "previous": previous}

    # --- Performance / batching (mock: graphics levers are no-ops) ---

    def begin_batch(self) -> dict:
        # No graphics/rebuild to suppress in the in-memory fake; ref-count so
        # nested begin/end parity with the live drivers holds. batched=False tells
        # the caller no real suppression happened.
        self._mock_batch_depth = getattr(self, "_mock_batch_depth", 0) + 1
        return {"batched": False, "levers": [], "depth": self._mock_batch_depth}

    def end_batch(self, rebuild: bool = True) -> dict:
        depth = getattr(self, "_mock_batch_depth", 0)
        if depth == 0:
            return {"batched": False, "rebuilt": False, "was_open": False}
        self._mock_batch_depth = depth - 1
        return {"batched": False, "rebuilt": False, "depth": self._mock_batch_depth, "was_open": True}

    def execute_batch(self, ops: list[dict], rebuild: bool = True) -> dict:
        """Run an op-list against the in-memory model so the batched build flow is
        CI-testable off-Windows. All-or-nothing: on the first failing op, truncate
        the mock feature list back to its pre-batch length and report the failure
        in-band (mirrors the add-in's dict shape)."""
        parsed = _coerce_batch_ops(ops)
        preflight = _preflight_batch_ops(ops)
        if preflight is not None:
            return preflight  # bad args: nothing executed
        part = getattr(self, "_part", None)
        pre = len(part.features) if part is not None else 0
        pre_names = [f.name for f in part.features] if part is not None else None
        # Snapshot ALL the state a partial batch can mutate — bodies and
        # sketch-mode flags too, or a failed batch wedges the mock in sketch
        # mode and the retry's create_sketch fails.
        pre_state = (
            len(part.bodies) if part is not None else 0,
            self._mock_in_sketch_mode,
            self._mock_active_sketch,
        )
        results: list[dict] = []
        for i, (tool, args) in enumerate(parsed):
            fn = getattr(self, tool, None)
            if not callable(fn):
                return self._batch_failure(
                    i, tool, pre, pre_state, results, "ValueError",
                    f"unknown tool in batch: {tool}", pre_names)
            try:
                # Selector ops resolve against the LIVE edges/faces at dispatch
                # time (a prior op may have just created them) — same vocabulary
                # as the single-call tools; the add-in does this in-process.
                args = _resolve_batch_references(args, results)
                args, report = _resolve_batch_selector(self, tool, args)
                r = fn(**args)
            except (TypeError, ValueError, SolidWorksError) as e:
                # TypeError included: a bad/unknown kwarg must roll back like
                # any other validation failure, never escape mid-batch.
                return self._batch_failure(
                    i, tool, pre, pre_state, results, type(e).__name__, str(e),
                    pre_names)
            out = _batch_jsonify(r)
            if report is not None and isinstance(out, dict):
                out["selector_matched"] = report
            results.append({"index": i, "tool": tool, "result": out})
        return {"ok": True, "count": len(results), "results": results, "rebuilt": False}

    def _batch_failure(self, idx, tool, pre, pre_state, results, etype, message,
                       pre_names=None) -> dict:
        removed = 0
        part = getattr(self, "_part", None)
        if part is not None:
            removed = max(0, len(part.features) - pre)
            try:
                del part.features[pre:]
                del part.bodies[pre_state[0]:]
                self._mock_in_sketch_mode = pre_state[1]
                self._mock_active_sketch = pre_state[2]
            except Exception:  # noqa: BLE001
                removed = 0
        post_names = [f.name for f in part.features] if part is not None else None
        # Re-read AFTER the restore: an extrude/cut error's sketch_state tail
        # describes the pre-rollback state (see _stamp_sketch_after_rollback).
        return _stamp_sketch_after_rollback({
            "ok": False,
            "failed_index": idx,
            "failed_tool": tool,
            "error": {"type": etype, "message": message},
            **_batch_rollback_report(
                pre_names, post_names, removed,
                len(post_names) if post_names is not None else -1),
            "applied_before_failure": results,
            "rebuilt": False,
        }, self._mock_sketch_state())

    def set_component_suppression(
        self,
        component_name: str,
        suppressed: bool | None = None,
        config_scope: str = "this",
        config_names: list[str] | None = None,
        state: str | None = None,
    ) -> Component:
        del config_scope, config_names  # mock is single-config; honored as "this" only
        target_state = _resolve_component_state(suppressed, state)
        component = next(
            (c for c in self._assembly.components if c.name == component_name), None
        )
        if component is None:
            raise ValueError(f"Component {component_name!r} not found")
        component.state = target_state
        component.suppressed = (target_state == "suppressed")
        self._assembly.is_modified = True
        return component

    def set_components_suppression(
        self,
        component_names: list[str],
        state: str = "suppressed",
        config_scope: str = "this",
        config_names: list[str] | None = None,
    ) -> list[Component]:
        del config_scope, config_names  # mock is single-config
        if not component_names:
            raise ValueError("component_names must not be empty")
        if state not in _VALID_COMPONENT_STATES:
            raise ValueError(
                f"state must be one of {_VALID_COMPONENT_STATES}; got {state!r}"
            )
        # Validate all names up-front so we don't half-apply.
        existing = {c.name: c for c in self._assembly.components}
        missing = [n for n in component_names if n not in existing]
        if missing:
            raise ValueError(f"Components not found: {missing}")
        results: list[Component] = []
        for name in component_names:
            comp = existing[name]
            comp.state = state
            comp.suppressed = (state == "suppressed")
            results.append(comp)
        self._assembly.is_modified = True
        return results

    def set_mate_suppression(self, mate_name: str, suppressed: bool) -> Mate:
        mate = next(
            (m for m in self._assembly.mates if m.name == mate_name), None
        )
        if mate is None:
            raise ValueError(f"Mate {mate_name!r} not found")
        mate.suppressed = bool(suppressed)
        self._assembly.is_modified = True
        return mate

    def add_mate_by_face_position(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
        mate_type: str = "coincident",
        distance_mm: float = 0.0,
        align: str = "ANTIALIGNED",
    ) -> Mate:
        # Mock doesn't model real face geometry; treat face_positions as opaque
        # entity hints and dispatch to the existing add_*_mate methods.
        for fp in (face1_position, face2_position):
            if fp not in _VALID_FACE_POSITIONS:
                raise ValueError(
                    f"face_position must be one of {_VALID_FACE_POSITIONS}; got {fp!r}"
                )
        if mate_type not in ("coincident", "distance"):
            raise ValueError(
                f"mate_type must be 'coincident' or 'distance'; got {mate_type!r}"
            )
        # Synthesize entity strings so existing _add_mate logic accepts them.
        e1 = f"face[{face1_position}]@{component1_name}"
        e2 = f"face[{face2_position}]@{component2_name}"
        if mate_type == "coincident":
            return self.add_coincident_mate(
                component1_name, e1, component2_name, e2, align=align
            )
        return self.add_distance_mate(
            component1_name, e1, component2_name, e2, distance_mm, align=align
        )

    def stack_components(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
    ) -> list[Mate]:
        _validate_stack_face_pair(face1_position, face2_position)
        stack_axis = _FACE_POSITIONS[face1_position][0]
        perpendicular_axes = [a for a in ("X", "Y", "Z") if a != stack_axis]
        mates: list[Mate] = []
        # Mate 1: the touching faces
        mates.append(
            self.add_mate_by_face_position(
                component1_name, face1_position,
                component2_name, face2_position,
                mate_type="coincident", align="ANTIALIGNED",
            )
        )
        # Mates 2 & 3: align same-named faces on each perpendicular axis.
        for axis in perpendicular_axes:
            face_name = _AXIS_FACES[axis][0]  # use the negative-direction face
            mates.append(
                self.add_mate_by_face_position(
                    component1_name, face_name,
                    component2_name, face_name,
                    mate_type="coincident", align="ALIGNED",
                )
            )
        return mates

    def create_configuration(
        self, name: str, parent: str = "", description: str = ""
    ) -> str:
        del parent, description  # mock keeps a flat list
        if not name:
            raise ValueError("Configuration name must not be empty")
        if name in self._assembly.configurations:
            # Idempotent — return the existing name.
            return name
        self._assembly.configurations.append(name)
        self._assembly.is_modified = True
        return name

    def activate_configuration(self, name: str) -> str:
        if name not in self._assembly.configurations:
            raise ValueError(f"Configuration {name!r} does not exist")
        previous = self._assembly.active_config
        self._assembly.active_config = name
        return previous

    def delete_configuration(self, name: str) -> str:
        if name not in self._assembly.configurations:
            raise ValueError(f"Configuration {name!r} does not exist")
        if name == self._assembly.active_config:
            raise SolidWorksError(
                f"Cannot delete the active configuration {name!r}. "
                "Activate a different configuration first."
            )
        if len(self._assembly.configurations) <= 1:
            raise SolidWorksError(
                "Cannot delete the only configuration in the document."
            )
        self._assembly.configurations.remove(name)
        self._assembly.is_modified = True
        return name

    def save_active_document(self) -> dict:
        # Mock has both a part and an assembly; flip both to "not modified".
        # Real WinCom impl saves whichever document is active in SW.
        self._part.is_modified = False
        self._assembly.is_modified = False
        return {
            "name": self._part.name,
            "path": self._mock_saved_path,
            "saved": True,
            "errors": 0,
            "warnings": 0,
        }

    def save_as(self, path: str) -> dict:
        # Mirrors save_active_document but takes an explicit target path.
        # Stores the path so subsequent save_active_document calls return it.
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        created = _ensure_parent_dir(path)  # mirrors the live drivers' makedirs
        # Props recorded under the old key travel with the doc to its new path
        # (SW SaveAs keeps them); the never-saved "" bucket is a MOVE so props
        # can't leak into the next unsaved doc.
        if path != self._mock_saved_path:
            current = self._mock_doc_props.get(self._mock_saved_path)
            if current is not None:
                self._mock_doc_props[path] = {
                    cfg: dict(props) for cfg, props in current.items()
                }
                if self._mock_saved_path == "":
                    del self._mock_doc_props[""]
        self._mock_saved_path = path
        self._part.is_modified = False
        self._assembly.is_modified = False
        return {
            "name": self._part.name,
            "path": path,
            "saved": True,
            "errors": 0,
            "warnings": 0,
            "created_dirs": created,
        }

    def open_document(self, path: str) -> dict:
        # Open an existing SLDPRT/SLDASM/SLDDRW by path. The Mock does no
        # file I/O — it resolves the doc type from the extension, sets the
        # active part to a freshly-named part with the stem of the path,
        # and reports the result. Matches the WinCom return shape so the
        # tool surface is stable across mock and live modes.
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        lower = path.lower()
        if lower.endswith(".sldprt"):
            doc_type = "part"
        elif lower.endswith(".sldasm"):
            doc_type = "assembly"
        elif lower.endswith(".slddrw"):
            doc_type = "drawing"
        elif lower.endswith(_IMPORT_EXTENSIONS):
            doc_type = "part"
        else:
            raise SolidWorksError(
                f"Unsupported extension in {path!r}. Use .SLDPRT, .SLDASM, .SLDDRW, "
                f"or a neutral file ({', '.join(_IMPORT_EXTENSIONS)})."
            )
        # Derive a display title from the path's stem.
        leaf = path.replace("\\", "/").rsplit("/", 1)[-1]
        stem = leaf.rsplit(".", 1)[0] or "Part1"
        # Reset state to a "doc-just-opened" snapshot. The Mock tracks
        # one part at a time, so opening a doc replaces what's there —
        # parallel to SW activating the newly opened doc.
        self._part = PartInfo(
            name=stem, is_modified=False, features=[], bodies=[]
        )
        self._reset_mock_document_state()
        self._mock_saved_path = path
        self._mock_active_doc_kind = doc_type
        return {
            "name": stem,
            "path": path,
            "type": doc_type,
            "opened": True,
            "errors": 0,
            "warnings": 0,
        }

    def is_document_open(self, path: str) -> bool:
        # The Mock tracks ONE document: `path` is "open" iff it is the active
        # doc's file (set by open_document / save_as, cleared by close / new).
        # Mirrors WinCom's GetOpenDocumentByName read, same path semantics.
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        return _same_doc_path(self._mock_saved_path, path)

    def close_active_document(self, force: bool = False) -> dict:
        # Close the active part (mirrors WinCom semantics). Mock has both
        # a part and an assembly; we close the part as the "active" doc
        # since that's what every other mock method primarily operates on.
        name = self._part.name
        was_modified = bool(self._part.is_modified)
        if was_modified and not force:
            raise SolidWorksError(
                (f"Active document {name!r} has unsaved changes. Call "
                    "save_active_document first or pass force=True to discard.")
            )
        # Reset to a "no active doc" representation — mirrors SW state
        # after CloseDoc: no active document until new_part / open. The
        # reset block mirrors new_part's exactly so the post-close state
        # is identical to a fresh-no-doc Mock.
        self._part = PartInfo(
            name="", is_modified=False, features=[], bodies=[]
        )
        self._reset_mock_document_state()
        self._mock_saved_path = ""
        # Un-saved-doc custom props ("" key) die with the doc that owned them.
        self._mock_doc_props.pop("", None)
        return {"closed": True, "name": name, "was_modified": was_modified}

    def _reset_mock_sketch_state(self) -> None:
        """Leave sketch mode and drop staged sketch entities — used on new
        document and after a sketch-consuming feature materializes."""
        self._mock_in_sketch_mode = False
        self._mock_active_sketch = None
        self._mock_sketch_origin = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []

    def _reset_mock_document_state(self) -> None:
        """Document-scoped state dies with the document: sketch mode,
        material, sketch dims/chamfers/fillets/relations, and the equation
        table. Without this reset, list_dimensions on a fresh doc would
        report the previous document's sketch dimensions."""
        self._reset_mock_sketch_state()
        self._mock_material = None
        self._mock_sketch_dimensions = {}
        self._mock_sketch_dim_counters = {}
        self._mock_sketch_chamfers = []
        self._mock_sketch_fillets = []
        self._mock_sketch_relations = []
        self._mock_global_variables = {}

    # --- Document lifecycle: create new docs, undo ---

    def new_part(self) -> dict:
        # Reset to a fresh, empty part — mirrors SW NewDocument(part
        # template): no features, no bodies, never saved. Sketch-mode
        # and material state are cleared so a stale sketch can't bleed
        # into the new document.
        self._part = PartInfo(
            name="Part1", is_modified=False, features=[], bodies=[]
        )
        self._reset_mock_document_state()
        self._mock_saved_path = ""
        # Un-saved-doc custom props ("" key) belong to the doc being replaced.
        self._mock_doc_props.pop("", None)
        self._mock_active_doc_kind = "part"
        return {"name": self._part.name, "type": "part", "created": True}

    def new_assembly(self) -> dict:
        # Fresh, empty assembly — no components, no mates, one default
        # config. Mirrors SW NewDocument(assembly template).
        self._assembly = AssemblyInfo(
            name="Ensamblaje1",
            is_modified=False,
            active_config="Default",
            configurations=["Default"],
            components=[],
            mates=[],
        )
        self._mock_saved_path = ""
        self._mock_active_doc_kind = "assembly"
        # Mate names restart per document in SW ("Distance1" in a fresh
        # assembly), so the counter is doc-scoped, not session-scoped.
        self._mate_counter = 0
        return {
            "name": self._assembly.name,
            "type": "assembly",
            "created": True,
        }

    def undo(self) -> dict:
        # Coarse undo: pop the most recent part feature, mirroring SW's
        # "undo the last step". If there's nothing to undo, report it
        # honestly rather than pretending — the real EditUndo2 is just
        # as coarse and can no-op.
        if self._part.features:
            popped = self._part.features.pop()
            # A body materialized by the popped feature goes with it.
            if popped.name in self._part.bodies:
                self._part.bodies.remove(popped.name)
            self._part.is_modified = True
            return {"undone": True, "note": _UNDO_NOTE}
        return {"undone": False, "note": _UNDO_NOTE}

    def rollback_to_feature(self, feature_name: str) -> dict:
        # Reversible view-flag: record the index BEFORE which the tree is
        # rolled (the target feature + everything after are suspended).
        # Features are NOT popped (contrast undo), so rollback_to_end restores.
        names = [f.name for f in self._part.features]
        if feature_name not in names:
            raise ValueError(
                f"Feature {feature_name!r} not found. Features: {names}"
            )
        index = names.index(feature_name)
        self._mock_rollback_index = index
        self._part.is_modified = True
        return {
            "rolled_back_to": feature_name,
            "rollback_index": index,
            "suspended_count": len(names) - index,
            "ok": True,
        }

    def rollback_to_end(self) -> dict:
        self._mock_rollback_index = None
        self._part.is_modified = True
        return {"rolled_back_to": None, "ok": True}

    # --- Milestone 2: sketch primitives & extrusion ---

    def create_sketch(self, plane_name: str) -> dict:
        # Accept the 3 default planes (English or UI-locale aliases) AND any
        # user-created reference plane name produced by create_reference_plane
        # in this mock session. The strict default-only check used to live
        # here, but it locked out the reference-plane-then-sketch workflow.
        is_default = (plane_name or "").strip().lower() in _PLANE_NAME_ALIASES
        is_known_ref = plane_name in self._mock_reference_planes
        if not is_default and not is_known_ref:
            raise ValueError(
                f"plane_name must be one of {_DEFAULT_PLANES} or a name "
                f"returned by a prior create_reference_plane call; "
                f"got {plane_name!r}"
            )
        # An already-active sketch is COMMITTED (exited un-consumed) and a new
        # one entered — mirrors the WinCom driver, whose auto-commit is the
        # canonical two-standalone-sketches path sweep_sketch/sweep_cut need.
        # The prior sketch's name stays valid for later edit_sketch/sweep use.
        sketch_name, closed = self._mock_enter_new_sketch("plane")
        out = {"name": sketch_name, "plane": plane_name, "sketch_active": True}
        if closed:
            out["closed_prior_sketch"] = closed
        return out

    def _mock_enter_new_sketch(self, origin: str) -> tuple[str, str | None]:
        """Exit any open sketch (reported as closed_prior_sketch) and enter a new
        one — the shared create_sketch / create_sketch_on_face path, mirroring
        the WinCom/add-in exit-then-enter guard."""
        closed = self._mock_active_sketch if self._mock_in_sketch_mode else None
        self._mock_in_sketch_mode = True
        self._mock_sketch_origin = origin
        self._mock_sketch_counter += 1
        sketch_name = f"Sketch{self._mock_sketch_counter}"
        self._mock_active_sketch = sketch_name
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        return sketch_name, closed

    def _mock_sketch_has_profile(self) -> bool:
        return bool(
            self._mock_sketch_rectangles
            or self._mock_sketch_circles
            or self._mock_sketch_lines
            or self._mock_sketch_arcs
        )

    def _mock_sketch_state(self) -> tuple[bool, str | None]:
        """(active, name) of the mock's sketch edit mode — WinCom._sketch_state's twin."""
        name = self._mock_active_sketch if self._mock_in_sketch_mode else None
        return bool(name), name

    def _mock_sketch_state_note(self) -> str:
        """Live sketch_state tail for a failed extrude (see _sketch_state_note)."""
        return _sketch_state_note(*self._mock_sketch_state(), self._mock_active_sketch)

    def edit_sketch(self, sketch_name: str) -> dict:
        # Accept any Sketch{n} produced this session (1 <= n <= counter).
        valid = False
        if sketch_name.startswith("Sketch"):
            try:
                idx = int(sketch_name[len("Sketch"):])
                valid = 1 <= idx <= self._mock_sketch_counter
            except ValueError:
                valid = False
        if not valid:
            raise ValueError(
                f"Unknown sketch {sketch_name!r}; no such sketch was created "
                f"this session."
            )
        # A different active sketch is exited first and the requested one
        # opened — mirrors the WinCom driver (same rationale as create_sketch).
        self._mock_in_sketch_mode = True
        self._mock_active_sketch = sketch_name
        self._mock_sketch_origin = "plane"
        return {"name": sketch_name, "editing": True}

    def create_rectangle(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict:
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch. Call create_sketch(plane_name) first."
            )
        width_mm = abs(x2_mm - x1_mm)
        height_mm = abs(y2_mm - y1_mm)
        rect = {"x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
                "width_mm": width_mm, "height_mm": height_mm}
        self._mock_sketch_rectangles.append(rect)
        return rect

    def create_line(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict:
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch. Call create_sketch(plane_name) first."
            )
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        line = {"x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
                "length_mm": length_mm}
        self._mock_sketch_lines.append(line)
        return line

    def create_circle(
        self, cx_mm: float, cy_mm: float, radius_mm: float
    ) -> dict:
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch. Call create_sketch(plane_name) first."
            )
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        circle = {"cx": cx_mm, "cy": cy_mm, "radius_mm": radius_mm,
                  "diameter_mm": radius_mm * 2.0}
        self._mock_sketch_circles.append(circle)
        return circle

    def create_arc(
        self,
        cx_mm: float, cy_mm: float,
        radius_mm: float,
        start_angle_deg: float,
        end_angle_deg: float,
        direction: str = "ccw",
    ) -> dict:
        import math

        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch. Call create_sketch(plane_name) first."
            )
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        direction = _arc_direction(start_angle_deg, end_angle_deg, direction)
        if start_angle_deg == end_angle_deg:
            raise ValueError(
                "start_angle_deg and end_angle_deg must differ "
                "(arc length 0 is degenerate; use create_circle for a "
                "full circle)"
            )

        # Compute start/end XY for the LLM to verify alignment.
        sa = math.radians(start_angle_deg)
        ea = math.radians(end_angle_deg)
        sx = cx_mm + radius_mm * math.cos(sa)
        sy = cy_mm + radius_mm * math.sin(sa)
        ex = cx_mm + radius_mm * math.cos(ea)
        ey = cy_mm + radius_mm * math.sin(ea)

        delta = _arc_sweep_deg(start_angle_deg, end_angle_deg, direction)
        arc_length_mm = radius_mm * math.radians(abs(delta))

        arc = {
            "cx": cx_mm, "cy": cy_mm,
            "radius_mm": radius_mm,
            "start_angle_deg": float(start_angle_deg),
            "end_angle_deg": float(end_angle_deg),
            "direction": direction,
            "start_xy_mm": [sx, sy],
            "end_xy_mm": [ex, ey],
            "sweep_deg": float(delta),
            "length_mm": arc_length_mm,
        }
        self._mock_sketch_arcs.append(arc)
        return arc

    def create_slot(
        self,
        x1_mm: float, y1_mm: float,
        x2_mm: float, y2_mm: float,
        width_mm: float,
    ) -> dict:
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch. Call create_sketch(plane_name) first."
            )
        if width_mm <= 0:
            raise ValueError(f"width_mm must be positive; got {width_mm}")
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        slot = {"x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
                "width_mm": width_mm, "length_mm": length_mm}
        # Register the centerline as a "line" so extrude_sketch's
        # closed-profile check sees content. A slot is fundamentally a
        # centerline + width — the mock doesn't model the rounded end
        # caps as separate geometry, but the line entry is enough to
        # round-trip through extrude_sketch (it falls back to the line's
        # length_mm for the D2 placeholder dimension).
        self._mock_sketch_lines.append({
            "x1_mm": x1_mm, "y1_mm": y1_mm,
            "x2_mm": x2_mm, "y2_mm": y2_mm,
            "length_mm": length_mm,
        })
        return slot

    def create_reference_plane(
        self,
        offset_from: str | None = None,
        offset_mm: float = 0.0,
        *,
        face_centroid_mm: list[float] | None = None,
        points_mm: list[list[float]] | None = None,
    ) -> dict:
        if points_mm is not None:
            if offset_from is not None or face_centroid_mm or offset_mm:
                raise ValueError("points_mm defines the plane alone; drop the other arguments")
            _validate_plane_points(points_mm)
            parent = "3 points"
        else:
            _validate_ref_plane_addressing(offset_from, face_centroid_mm, offset_mm)
        if points_mm is not None:
            pass
        elif offset_from is not None:
            # Mirror the live behavior: locale keywords resolve through the
            # synonym table; any other non-empty string is accepted verbatim
            # (plane names are per-document — e.g. "Top Plane", "Plane1").
            candidates = _plane_name_candidates(offset_from)
            if not candidates:
                raise ValueError(
                    f"offset_from must be a plane name (e.g. "
                    f"{sorted(_DEFAULT_PLANES)} or a document plane name); "
                    f"got {offset_from!r}"
                )
            parent = candidates[0]
        else:
            # Validate centroid against synthesized faces (shared 0.01 mm
            # matcher; first match wins — no uniqueness requirement here).
            match = self._find_mock_face_by_centroid(
                face_centroid_mm, unique=False
            )
            parent = f"Face@{match['body_name']}"

        if not hasattr(self, "_mock_ref_plane_counter"):
            self._mock_ref_plane_counter = 0
        self._mock_ref_plane_counter += 1
        plane_name = f"Plane{self._mock_ref_plane_counter}"
        self._mock_reference_planes.add(plane_name)
        return {
            "name": plane_name,
            "parent_plane": parent,
            "offset_mm": float(offset_mm),
        }

    def create_reference_axis(
        self,
        reference_name: str,
        reference_2: str | None = None,
    ) -> dict:
        if not reference_name or not reference_name.strip():
            raise ValueError("reference_name must be a non-empty string")
        if reference_2 is not None and not reference_2.strip():
            raise ValueError(
                "reference_2 must be a non-empty string when provided"
            )
        # Mock doesn't validate the references actually point to anything —
        # that's a live-COM concern. Just synthesize an axis name and record
        # the request so tests can assert round-trip.
        if not hasattr(self, "_mock_ref_axis_counter"):
            self._mock_ref_axis_counter = 0
        self._mock_ref_axis_counter += 1
        axis_name = f"Axis{self._mock_ref_axis_counter}"
        self._mock_reference_axes.add(axis_name)
        self._last_create_reference_axis = {
            "reference_name": reference_name,
            "reference_2": reference_2,
        }
        axis_type = (
            "two_plane_intersection" if reference_2 is not None
            else "from_one_object"
        )
        return {"name": axis_name, "type": axis_type}

    def linear_pattern(
        self,
        feature_names: list[str],
        direction_reference: str,
        spacing_mm: float,
        count: int,
        reverse: bool = False,
    ) -> Feature:
        _validate_pattern_feature_names(
            feature_names, [f.name for f in self._part.features]
        )
        if not direction_reference or not direction_reference.strip():
            raise ValueError("direction_reference must be a non-empty string")
        if spacing_mm <= 0:
            raise ValueError(f"spacing_mm must be positive; got {spacing_mm}")
        if count < 2:
            raise ValueError(f"count must be at least 2; got {count}")
        feature_name = f"LPattern{1 + sum(1 for f in self._part.features if f.type == 'linear_pattern')}"
        feat = Feature(
            name=feature_name,
            type="linear_pattern",
            dimensions={"D1": float(spacing_mm), "Num": float(count)},
        )
        self._part.features.append(feat)
        self._last_linear_pattern = {
            "feature_names": list(feature_names),
            "direction_reference": direction_reference,
            "spacing_mm": float(spacing_mm),
            "count": int(count),
            "reverse": bool(reverse),
        }
        self._part.is_modified = True
        return feat

    def mirror_feature(
        self,
        feature_names: list[str],
        mirror_plane: str,
        geometry_pattern: bool = True,
    ) -> Feature:
        _validate_pattern_feature_names(
            feature_names, [f.name for f in self._part.features]
        )
        if not mirror_plane or not mirror_plane.strip():
            raise ValueError("mirror_plane must be a non-empty string")
        feature_name = f"Mirror{1 + sum(1 for f in self._part.features if f.type == 'mirror_feature')}"
        feat = Feature(
            name=feature_name,
            type="mirror_feature",
            dimensions={},
        )
        self._part.features.append(feat)
        self._last_mirror_feature = {
            "feature_names": list(feature_names),
            "mirror_plane": mirror_plane,
            "geometry_pattern": bool(geometry_pattern),
        }
        self._part.is_modified = True
        return feat

    def circular_pattern(
        self,
        feature_names: list[str],
        axis_name: str,
        count: int,
        total_angle_deg: float = 360.0,
        equal_spacing: bool = True,
        reverse: bool = False,
    ) -> Feature:
        _validate_pattern_feature_names(
            feature_names, [f.name for f in self._part.features]
        )
        if not axis_name or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if count < 2:
            raise ValueError(f"count must be at least 2; got {count}")
        if total_angle_deg <= 0 or total_angle_deg > 360:
            raise ValueError(
                f"total_angle_deg must be > 0 and <= 360; got {total_angle_deg}"
            )
        feature_name = f"CirPattern{1 + sum(1 for f in self._part.features if f.type == 'circular_pattern')}"
        feat = Feature(
            name=feature_name,
            type="circular_pattern",
            dimensions={"Num": float(count), "Angle": float(total_angle_deg)},
        )
        self._part.features.append(feat)
        self._last_circular_pattern = {
            "feature_names": list(feature_names),
            "axis_name": axis_name,
            "count": int(count),
            "total_angle_deg": float(total_angle_deg),
            "equal_spacing": bool(equal_spacing),
            "reverse": bool(reverse),
        }
        self._part.is_modified = True
        return feat

    def extrude_sketch(
        self,
        depth_mm: float,
        end_condition: str = "blind",
        reverse_direction: bool = False,
        merge: bool = True,
        draft_deg: float = 0.0,
        start_offset_mm: float = 0.0,
    ) -> Feature:
        if depth_mm <= 0:
            raise ValueError(f"depth_mm must be positive; got {depth_mm}")
        if end_condition not in _BOSS_END_CONDITIONS:
            raise ValueError(
                f"end_condition must be one of {list(_BOSS_END_CONDITIONS)}; got {end_condition!r}"
            )
        _validate_draft_deg(draft_deg)
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to extrude. Call create_sketch + a "
                "primitive (rectangle/circle/line) first."
            )
        if not self._mock_sketch_has_profile():
            note = self._mock_sketch_state_note()
            raise SolidWorksError(
                "Active sketch has no closed profile (add a "
                f"rectangle/circle/line/arc). {note}"
            )
        # Materialize as a Feature in the part. Use the first rectangle's
        # width as D2 if present; otherwise fall back to the first circle's
        # diameter. The mock doesn't model 3D geometry — D2 is just metadata
        # so tests can round-trip the dimensions dict.
        if self._mock_sketch_rectangles:
            d2 = self._mock_sketch_rectangles[0]["width_mm"]
        elif self._mock_sketch_circles:
            d2 = self._mock_sketch_circles[0]["diameter_mm"]
        elif self._mock_sketch_lines:
            # Line-only sketch (e.g. L-bracket profile, revolve C-section).
            # Use the first line's length as a placeholder.
            d2 = self._mock_sketch_lines[0]["length_mm"]
        else:
            # Arc-only sketch — should be rare; use the chord length.
            d2 = self._mock_sketch_arcs[0].get("length_mm", 0.0)
        feature_name = f"Boss-Extrude{1 + sum(1 for f in self._part.features if f.type == 'boss_extrude')}"
        feat = Feature(
            name=feature_name,
            type="boss_extrude",
            dimensions={"D1": float(depth_mm), "D2": float(d2)},
        )
        self._part.features.append(feat)
        # A boss extrude materializes a solid body. The mock tracks body
        # NAMES (list_edges / get_bounding_box iterate them); without this a
        # freshly-built mock part has no bodies and list_edges returns []. A
        # merge into existing material keeps one body; merge=False (or the
        # first boss) adds one. Mirrors the live contract closely enough for
        # edge-addressing tests.
        if not self._part.bodies or not merge:
            self._part.bodies.append(feature_name)
        # Stash the args so tests can assert they round-trip.
        self._last_extrude_sketch = {
            "depth_mm": float(depth_mm),
            "end_condition": end_condition,
            "reverse_direction": bool(reverse_direction),
            "merge": bool(merge),
            "draft_deg": float(draft_deg),
            "start_offset_mm": float(start_offset_mm),
        }
        self._part.is_modified = True
        # Exit sketch mode
        self._reset_mock_sketch_state()
        return feat

    def extrude_cut(
        self,
        depth_mm: float = 0.0,
        end_condition: str = "blind",
        reference_name: str | None = None,
        target_bodies: list[str] | None = None,
        offset_reverse: bool = False,
        reverse_direction: bool = False,
        start_condition: str = "sketch_plane",
        start_offset_mm: float = 0.0,
        start_flip: bool = False,
        draft_deg: float = 0.0,
    ) -> Feature:
        _validate_extrude_cut_args(
            depth_mm=depth_mm,
            end_condition=end_condition,
            reference_name=reference_name,
            target_bodies=target_bodies,
            available_bodies=list(self._part.bodies),
            start_condition=start_condition,
            start_offset_mm=start_offset_mm,
        )
        _validate_draft_deg(draft_deg)
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to cut. Call create_sketch + a primitive first."
            )
        if not self._mock_sketch_has_profile():
            # Live SW's cut returns no feature for an empty sketch; the failed
            # op leaves the sketch open — report that from the live state.
            note = self._mock_sketch_state_note()
            raise SolidWorksError(
                f"The cut-extrude produced no geometry: the sketch is empty. {note}"
            )
        # Mock doesn't model 3D geometry, so we don't validate that the sketch
        # actually intersects existing solid material — just record the cut.
        feature_name = f"Cut-Extrude{1 + sum(1 for f in self._part.features if f.type == 'cut_extrude')}"
        # The Feature dimensions dict carries D1 the way SW exposes it (depth
        # for blind/mid_plane/offset_from_surface; 0.0 otherwise). end_condition,
        # reference_name, target_bodies, offset_reverse, and reverse_direction
        # round-trip on the Feature too so tests can assert on them.
        dims: dict[str, float] = {"D1": float(depth_mm)}
        feat = Feature(
            name=feature_name,
            type="cut_extrude",
            dimensions=dims,
        )
        self._part.features.append(feat)
        # Stash the args on the mock so tests can introspect what was requested.
        self._last_extrude_cut = {
            "end_condition": end_condition,
            "depth_mm": float(depth_mm),
            "reference_name": reference_name,
            "target_bodies": list(target_bodies) if target_bodies else None,
            "offset_reverse": bool(offset_reverse),
            "reverse_direction": bool(reverse_direction),
            "start_condition": start_condition,
            "start_offset_mm": float(start_offset_mm),
            "start_flip": bool(start_flip),
            "draft_deg": float(draft_deg),
        }
        self._part.is_modified = True
        # Exit sketch mode
        self._reset_mock_sketch_state()
        return feat

    def list_edges(self, body_name: str | None = None) -> list[dict]:
        # Mock synthesizes a deterministic edge set per body — enough to test
        # that callers can pass round-trippable midpoint coords back into
        # fillet/chamfer. Real geometry-aware edge enumeration lives in
        # the WinCom impl. For each body, we emit 12 placeholder edges (the
        # cube's edge count) using the body's index in self._part.bodies as
        # a deterministic offset so two bodies don't produce identical
        # midpoints.
        if body_name is not None:
            if body_name not in self._part.bodies:
                raise ValueError(
                    f"Unknown body {body_name!r}. Available: "
                    f"{self._part.bodies!r}"
                )
            target_bodies = [body_name]
        else:
            target_bodies = list(self._part.bodies)

        edges: list[dict] = []
        for body_idx, b_name in enumerate(target_bodies):
            offset = body_idx * 100.0  # so bodies don't collide on midpoint
            # Synthesize 12 line edges of a unit-cube-like shape. Every dict
            # carries the full schema (center_mm/radius_mm/axis), non-None only
            # for the circle below — mirroring the live WinCom contract.
            for i in range(12):
                edges.append({
                    "index": i,
                    "body_name": b_name,
                    "type": "line",
                    "midpoint_mm": [
                        float(i * 5 + offset),
                        float((i % 4) * 7),
                        float((i % 3) * 11),
                    ],
                    "length_mm": 10.0,
                    "center_mm": None,
                    "radius_mm": None,
                    "axis": None,
                })
            # One synthetic full-circle edge per body (a cap rim): no midpoint,
            # addressable only by center+radius — the content path under test.
            edges.append({
                "index": 12,
                "body_name": b_name,
                "type": "circle",
                "midpoint_mm": None,
                "length_mm": None,
                "center_mm": [offset, 0.0, 50.0],
                "radius_mm": 20.0,
                "axis": [0.0, 0.0, 1.0],
            })
        return edges

    def _resolve_mock_circles(self, edge_circles: list[dict] | None) -> None:
        """Mock parity for the WinCom circle resolver: each requested circle
        must match a synthetic circle edge within tolerance, else raise — so
        tests exercise the no-match error path without real geometry.
        """
        if not edge_circles:
            return
        circles = [e for e in self.list_edges() if e["type"] == "circle"]
        tol = 0.01
        for ec in edge_circles:
            ctr = [float(v) for v in ec["center_mm"]]
            r = float(ec["radius_mm"])
            hit = any(
                all(abs(ctr[k] - e["center_mm"][k]) <= tol for k in range(3))
                and abs(r - e["radius_mm"]) <= tol
                for e in circles
            )
            if not hit:
                raise SolidWorksError(
                    f"No circular edge within {tol} mm of center "
                    f"{ec['center_mm']!r} / radius {r}. Re-run list_edges()."
                )

    def chamfer(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        distance_mm: float = 0.0,
        angle_deg: float = 45.0,
        flip: bool = False,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature:
        _validate_edge_addressing(
            edge_midpoints_mm, edge_indices, edge_circles
        )
        self._resolve_mock_circles(edge_circles)
        if distance_mm <= 0:
            raise ValueError(f"distance_mm must be positive; got {distance_mm}")
        if not (0 < angle_deg < 90):
            raise ValueError(
                f"angle_deg must be in (0, 90); got {angle_deg}"
            )
        feature_name = f"Chamfer{1 + sum(1 for f in self._part.features if f.type == 'chamfer')}"
        feat = Feature(
            name=feature_name,
            type="chamfer",
            dimensions={"D1": float(distance_mm), "A1": float(angle_deg)},
        )
        self._part.features.append(feat)
        self._last_chamfer = {
            "edge_midpoints_mm": (
                [list(mp) for mp in edge_midpoints_mm]
                if edge_midpoints_mm else None
            ),
            "edge_indices": (
                [dict(ix) for ix in edge_indices]
                if edge_indices else None
            ),
            "edge_circles": (
                [dict(ec) for ec in edge_circles]
                if edge_circles else None
            ),
            "distance_mm": float(distance_mm),
            "angle_deg": float(angle_deg),
            "flip": bool(flip),
        }
        self._part.is_modified = True
        return feat

    def fillet(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        radius_mm: float = 0.0,
        tangent_propagation: bool = True,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature:
        _validate_edge_addressing(
            edge_midpoints_mm, edge_indices, edge_circles
        )
        self._resolve_mock_circles(edge_circles)
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        feature_name = f"Fillet{1 + sum(1 for f in self._part.features if f.type == 'fillet')}"
        feat = Feature(
            name=feature_name,
            type="fillet",
            dimensions={"R1": float(radius_mm)},
        )
        self._part.features.append(feat)
        self._last_fillet = {
            "edge_midpoints_mm": (
                [list(mp) for mp in edge_midpoints_mm]
                if edge_midpoints_mm else None
            ),
            "edge_indices": (
                [dict(ix) for ix in edge_indices]
                if edge_indices else None
            ),
            "edge_circles": (
                [dict(ec) for ec in edge_circles]
                if edge_circles else None
            ),
            "radius_mm": float(radius_mm),
            "tangent_propagation": bool(tangent_propagation),
        }
        self._part.is_modified = True
        return feat

    def list_faces(self, body_name: str | None = None) -> list[dict]:
        # Mock synthesizes 6 deterministic faces per body (cube faces:
        # +X, -X, +Y, -Y, +Z, -Z) with centroids placed on a 100mm
        # bounding cube per body, offset by body index so two bodies
        # don't share centroids. Centroids are durable round-trippable
        # addresses for create_sketch_on_face.
        if body_name is not None:
            if body_name not in self._part.bodies:
                raise ValueError(
                    f"Unknown body {body_name!r}. Available: "
                    f"{self._part.bodies!r}"
                )
            target_bodies = [body_name]
        else:
            target_bodies = list(self._part.bodies)

        # 6 cube-face templates: (type, centroid_mm offset, normal).
        face_templates = [
            ("planar", [50.0, 0.0, 0.0], [1.0, 0.0, 0.0]),    # +X
            ("planar", [-50.0, 0.0, 0.0], [-1.0, 0.0, 0.0]),  # -X
            ("planar", [0.0, 50.0, 0.0], [0.0, 1.0, 0.0]),    # +Y
            ("planar", [0.0, -50.0, 0.0], [0.0, -1.0, 0.0]),  # -Y
            ("planar", [0.0, 0.0, 50.0], [0.0, 0.0, 1.0]),    # +Z
            ("planar", [0.0, 0.0, -50.0], [0.0, 0.0, -1.0]),  # -Z
        ]
        faces: list[dict] = []
        for body_idx, b_name in enumerate(target_bodies):
            x_offset = body_idx * 1000.0  # bodies stay disjoint
            for i, (face_type, centroid, normal) in enumerate(face_templates):
                faces.append({
                    "index": i,
                    "body_name": b_name,
                    "type": face_type,
                    "centroid_mm": [
                        centroid[0] + x_offset,
                        centroid[1],
                        centroid[2],
                    ],
                    "area_mm2": 100.0 * 100.0,  # 100mm cube face
                    "normal": list(normal),
                    "radius_mm": None,
                    "axis": None,
                    "concave": None,  # convexity is a cylindrical-face signal
                    # box_mm stays None: the mock doesn't model real face extents, so
                    # geometric through-detection degrades to the describe read here
                    # (live SW supplies a real box_mm from IFace2.GetBox).
                    "box_mm": None,
                })
        # Phase B: synthesize one cylindrical face per hole_wizard bore so the
        # geometry-diameter path has mock parity with live SW (radius from the
        # feature's recorded D1 diameter). Centroids sit far from the planar set
        # so they never collide with sketch-on-face / hole_wizard validation.
        # Only emitted when holes exist — hole-free parts keep the 6-planar shape.
        primary_body = target_bodies[0] if target_bodies else None
        if primary_body is not None:
            cyl_index = len(face_templates)
            for feat in self._part.features:
                if feat.type != "hole_wizard":
                    continue
                dia = feat.dimensions.get("D1")
                if not dia:
                    continue
                faces.append({
                    "index": cyl_index,
                    "body_name": primary_body,
                    "type": "cylindrical",
                    "centroid_mm": [500.0 + cyl_index * 10.0, 0.0, 0.0],
                    "area_mm2": None,
                    "normal": None,
                    "radius_mm": float(dia) / 2.0,
                    "axis": [0.0, 0.0, 1.0],
                    "concave": True,  # a hole_wizard bore wall is concave by definition
                    "feature": feat.name,
                    # box_mm None on the mock: through-vs-blind stays describe-driven
                    # (D2 signal) here; the geometric path is exercised on live SW and
                    # in the through_from_faces unit tests with explicit boxes.
                    "box_mm": None,
                })
                cyl_index += 1
        return faces

    def describe_feature(self, feature_name: str) -> dict:
        return _describe_feature_from_features(
            feature_name, self._part.features, "mock"
        )

    def _find_mock_face_by_centroid(
        self, face_centroid_mm, unique: bool = True
    ) -> dict:
        """Match a centroid against the synthesized list_faces() set within
        the shared 0.01 mm tolerance — the one durable face address. Raises
        the standard no-match (and, when unique=True, ambiguous) errors."""
        target = (
            float(face_centroid_mm[0]),
            float(face_centroid_mm[1]),
            float(face_centroid_mm[2]),
        )
        matches: list[dict] = []
        for f in self.list_faces():
            c = f["centroid_mm"]
            dx = c[0] - target[0]
            dy = c[1] - target[1]
            dz = c[2] - target[2]
            if (dx * dx + dy * dy + dz * dz) ** 0.5 <= 0.01:
                matches.append(f)
        if not matches:
            raise SolidWorksError(
                f"No face found within 0.01 mm of centroid "
                f"{list(target)!r}. Re-run list_faces() to discover the "
                "current face centroids (geometry may have changed)."
            )
        if unique and len(matches) > 1:
            raise SolidWorksError(
                f"Centroid {list(target)!r} matched multiple faces. "
                "Tighten the coordinate."
            )
        return matches[0]

    def create_sketch_on_face(
        self, face_centroid_mm: list[float]
    ) -> dict:
        # Validate centroid is a 3-element list/tuple.
        if (
            not isinstance(face_centroid_mm, (list, tuple))
            or len(face_centroid_mm) != 3
        ):
            raise ValueError(
                f"face_centroid_mm must be a 3-element [x, y, z] "
                f"list/tuple; got {face_centroid_mm!r}"
            )
        # An already-active sketch is committed and the new one entered —
        # mirrors the WinCom driver (see create_sketch).
        target = (
            float(face_centroid_mm[0]),
            float(face_centroid_mm[1]),
            float(face_centroid_mm[2]),
        )
        match = self._find_mock_face_by_centroid(face_centroid_mm)
        # Enter sketch mode (mirrors create_sketch: exit any open one first).
        sketch_name, closed = self._mock_enter_new_sketch("face")
        # Compute sketch-axis mapping so the LLM can translate sketch
        # coords to world coords without guessing — closes the
        # face-anchored-sketch convention failure mode.
        axis_mapping = _make_sketch_axis_mapping(
            match.get("normal"), list(target)
        )
        out = {
            "name": sketch_name,
            "face_centroid_mm": list(target),
            "body_name": match["body_name"],
            "sketch_axis_mapping": axis_mapping,
            "sketch_active": True,
        }
        if closed:
            out["closed_prior_sketch"] = closed
        return out

    def revolve_sketch(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
        merge: bool = True,
    ) -> Feature:
        if not isinstance(axis_name, str) or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if not (0 < angle_deg <= 360):
            raise ValueError(
                f"angle_deg must be in (0, 360]; got {angle_deg}"
            )
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to revolve. Call create_sketch + a "
                "primitive (line/rectangle/circle) first."
            )
        if not (
            self._mock_sketch_rectangles
            or self._mock_sketch_circles
            or self._mock_sketch_arcs
            or self._mock_sketch_lines
        ):
            raise SolidWorksError(
                "Active sketch has no profile. Add lines / arcs / a "
                "rectangle / a circle before calling revolve_sketch."
            )
        feature_name = f"Revolve{1 + sum(1 for f in self._part.features if f.type == 'boss_revolve')}"
        feat = Feature(
            name=feature_name,
            type="boss_revolve",
            dimensions={"D1": float(angle_deg)},
        )
        self._part.features.append(feat)
        self._last_revolve_sketch = {
            "axis_name": axis_name,
            "angle_deg": float(angle_deg),
            "reverse_direction": bool(reverse_direction),
            "merge": bool(merge),
        }
        self._part.is_modified = True
        # Exit sketch mode.
        self._reset_mock_sketch_state()
        return feat

    def revolve_cut(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
    ) -> Feature:
        if not isinstance(axis_name, str) or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if not (0 < angle_deg <= 360):
            raise ValueError(
                f"angle_deg must be in (0, 360]; got {angle_deg}"
            )
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to revolve-cut. Call create_sketch + a "
                "primitive first."
            )
        if not (
            self._mock_sketch_rectangles
            or self._mock_sketch_circles
            or self._mock_sketch_arcs
            or self._mock_sketch_lines
        ):
            raise SolidWorksError(
                "Active sketch has no profile. Add a closed contour before "
                "calling revolve_cut."
            )
        feature_name = f"Cut-Revolve{1 + sum(1 for f in self._part.features if f.type == 'cut_revolve')}"
        feat = Feature(
            name=feature_name,
            type="cut_revolve",
            dimensions={"D1": float(angle_deg)},
        )
        self._part.features.append(feat)
        self._last_revolve_cut = {
            "axis_name": axis_name,
            "angle_deg": float(angle_deg),
            "reverse_direction": bool(reverse_direction),
        }
        self._part.is_modified = True
        # Exit sketch mode.
        self._reset_mock_sketch_state()
        return feat

    def shell_part(
        self,
        thickness_mm: float,
        *,
        face_centroids_mm: list[list[float]] | None = None,
        outward: bool = False,
    ) -> Feature:
        if thickness_mm <= 0:
            raise ValueError(
                f"thickness_mm must be positive; got {thickness_mm}"
            )
        # Validate centroid shape AND look-up against list_faces with the same
        # 0.01 mm tolerance create_sketch_on_face uses. Empty / None → closed
        # shell (whole body hollowed, no openings).
        resolved_centroids: list[list[float]] = []
        if face_centroids_mm:
            for centroid in face_centroids_mm:
                if (
                    not isinstance(centroid, (list, tuple))
                    or len(centroid) != 3
                ):
                    raise ValueError(
                        "Each entry in face_centroids_mm must be a "
                        f"3-element [x, y, z] list; got {centroid!r}"
                    )
                self._find_mock_face_by_centroid(centroid)
                resolved_centroids.append(
                    [float(centroid[0]), float(centroid[1]), float(centroid[2])]
                )
        feature_name = f"Vaciado{1 + sum(1 for f in self._part.features if f.type == 'shell')}"
        feat = Feature(
            name=feature_name,
            type="shell",
            dimensions={"D1": float(thickness_mm)},
        )
        self._part.features.append(feat)
        self._last_shell_part = {
            "thickness_mm": float(thickness_mm),
            "face_centroids_mm": resolved_centroids if resolved_centroids else None,
            "outward": bool(outward),
        }
        self._part.is_modified = True
        return feat

    def set_material(
        self,
        name: str,
        database_path: str | None = None,
    ) -> dict:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if database_path is not None and not isinstance(database_path, str):
            raise ValueError(
                "database_path must be a string or None; "
                f"got {type(database_path).__name__}"
            )
        previous_name = self._mock_material[0] if self._mock_material else None
        resolved_db = database_path or ""
        # Behave like a real install: only a name present in the
        # (mock) catalog applies; anything else is SW's "not applied" failure,
        # which apply_material_with_alias turns into a catalog alias retry.
        catalog = _material_catalog_names(
            self.list_materials(database_path=database_path, limit=100000)
        )
        if name not in catalog:
            raise SolidWorksError(
                f"SolidWorks {_MATERIAL_NOT_APPLIED_EN} {name!r} (not in the catalog).")
        self._mock_material = (name, resolved_db)
        self._part.is_modified = True
        return {
            "name": name,
            "applied": True,
            "previous": previous_name,
            "database": resolved_db,
        }

    # Fixed fake catalog in the shape of an install's system DB plus a custom one.
    _MOCK_MATERIAL_DBS: list[tuple[str, dict[str, list[str]]]] = [
        (
            r"C:\mock\sldmaterials\solidworks materials.sldmat",
            {
                "Steel": [
                    "AISI 1020",
                    "AISI 1045 Steel",
                    "Alloy Steel",
                    "Cast Carbon Steel",
                ],
                "Aluminum Alloys": [
                    "6061-T6 Aluminum",
                    "7075-T6 (SS)",
                ],
                "Plastics": ["Nylon 6/10", "ABS"],
            },
        ),
        (
            r"C:\mock\sldmaterials\custom materials.sldmat",
            {"Shop Steels": ["4140 Steel, hardened"]},
        ),
    ]

    def list_materials(
        self,
        query: str | None = None,
        database_path: str | None = None,
        limit: int = 200,
    ) -> dict:
        if database_path is not None and not isinstance(database_path, str):
            raise ValueError(
                "database_path must be a string or None; "
                f"got {type(database_path).__name__}"
            )
        dbs = self._MOCK_MATERIAL_DBS
        if database_path is not None:
            # The mock has no disk: honor the arg by scoping to the fake DB
            # whose basename matches, else report it as unreadable. ntpath:
            # SW paths are Windows paths even when the mock runs on Linux CI.
            import ntpath

            wanted = ntpath.basename(database_path).lower()
            scoped = [
                (p, c) for p, c in dbs if ntpath.basename(p).lower() == wanted
            ]
            if not scoped:
                return _build_materials_result(
                    [(database_path, None, "mock: material database not found")],
                    query,
                    limit,
                )
            dbs = scoped
        return _build_materials_result(
            [(path, catalog, None) for path, catalog in dbs], query, limit
        )

    def get_custom_properties(self, config: str = "") -> dict:
        # Read the active doc's custom properties for `config` ("" = doc-level),
        # keyed in the persistent per-path store. Mirrors WinCom's return shape.
        return dict(
            self._mock_doc_props.get(self._mock_saved_path, {}).get(config or "", {})
        )

    def set_custom_property(self, name: str, value: str, config: str = "") -> dict:
        # Write a string custom property to the active doc's persistent store.
        # The store is keyed by _mock_saved_path so close→re-open keeps it.
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        text = "" if value is None else str(value)
        props = self._mock_doc_props.setdefault(
            self._mock_saved_path, {}
        ).setdefault(config or "", {})
        previous = props.get(name)
        props[name] = text
        self._part.is_modified = True
        self._assembly.is_modified = True
        return {
            "name": name,
            "value": text,
            "applied": True,
            "previous": previous,
            "config": config or "@",
        }

    def export_document(self, path: str) -> dict:
        # Record the export target; the mock does no real file I/O. Mirrors the
        # WinCom return shape so the batch handler is backend-stable.
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        self._mock_exports.append(path)
        return {"path": path, "exported": True, "errors": 0, "warnings": 0}

    def force_rebuild(self) -> dict:
        # A health verb: report a clean rebuild of the active doc.
        self._part.is_modified = True
        return {"rebuilt": True, "errors": 0}

    def check_interference(self) -> dict:
        # Read-only health check on the active assembly. The default mock
        # assembly is conflict-free; tests that need hits seed _assembly first.
        return {"interferences": [], "count": 0}

    def get_bom(self) -> dict:
        # Top-level BOM rollup of the mock assembly (qty by source path/name).
        from collections import Counter

        counts: Counter = Counter()
        for c in self._assembly.components:
            counts[c.path or c.name] += 1
        rows = [{"component": k, "qty": v} for k, v in sorted(counts.items())]
        return {"rows": rows, "count": sum(counts.values()), "unique": len(rows)}

    def run_macro(self, macro_path: str, module_name: str = "",
                  proc_name: str = "main") -> dict:
        # No SolidWorks: validate the .swb exists and is readable text, then
        # report a clean run. Mirrors the WinCom return shape so the macro lane
        # is testable end-to-end on the mock.
        import os

        if not isinstance(macro_path, str) or not macro_path.strip():
            raise ValueError("macro_path must be a non-empty string")
        if not os.path.isfile(macro_path):
            raise SolidWorksError(
                f"Macro file not found: {macro_path!r}."
            )
        try:
            with open(macro_path, "r", encoding="utf-8") as fh:
                fh.read()
        except Exception as exc:  # noqa: BLE001
            raise SolidWorksError(
                f"Could not read macro {macro_path!r}: {exc}"
            ) from exc
        self._part.is_modified = True
        return {
            "ran": True,
            "run_error": 0,
            "rebuilt": True,
            "module": module_name or "",
            "proc": proc_name,
            "path": macro_path,
        }

    def get_mass_properties(self) -> dict:
        # Synthesize deterministic mass properties from the mock body count.
        # Treat each body as a 100mm steel cube (density 7850 kg/m³). Tests
        # depend on the cross-body scaling, so do not zero this out.
        body_count = max(1, len(self._part.bodies))
        density = 7850.0  # kg/m³
        volume_mm3 = 1.0e6 * body_count                     # 100³ per body
        mass_g = volume_mm3 * (density * 1.0e-9) * 1000.0   # = 7850 g per body
        surface_area_mm2 = 6.0e4 * body_count               # 6 × 100² per body
        # Cube principal moments about the centroid: I = (1/6) * m * a²,
        # with a = 100 mm.
        principal_moment = (1.0 / 6.0) * mass_g * (100.0 ** 2)
        out = {
            "mass_g": float(mass_g),
            "volume_mm3": float(volume_mm3),
            "surface_area_mm2": float(surface_area_mm2),
            "center_of_mass_mm": [50.0, 0.0, 0.0],
            "density_kg_per_m3": float(density),
            "principal_moments_g_mm2": [
                float(principal_moment),
                float(principal_moment),
                float(principal_moment),
            ],
        }
        if self._mock_in_sketch_mode:
            out.update(_MASS_SKETCH_OPEN)
        return out

    def get_bounding_box(self) -> dict:
        # Deterministic fixture box with distinct dx/dy/dz so tests catch
        # size-vs-max and center-math mistakes. Not a physics sim — the
        # mock has no real geometry; this is a stable contract stand-in.
        min_mm = [0.0, 0.0, 0.0]
        max_mm = [100.0, 50.0, 25.0]
        size_mm = [max_mm[i] - min_mm[i] for i in range(3)]
        center_mm = [(min_mm[i] + max_mm[i]) / 2.0 for i in range(3)]
        return {
            "min_mm": min_mm,
            "max_mm": max_mm,
            "size_mm": size_mm,
            "center_mm": center_mm,
        }

    def capture_views(
        self,
        views: list[str] | None = None,
        with_dims: bool = False,
        section: dict | None = None,
    ) -> list[str]:
        resolved = _resolve_views(views)
        section_spec = _validate_section_spec(section)
        self._last_capture_views = {
            "views": resolved,
            "with_dims": bool(with_dims),
            "section": section_spec,  # (plane, offset_mm) or None
        }
        out_dir = _views_dir()
        paths: list[str] = []
        for v in resolved:
            p = os.path.join(out_dir, f"{v}.png")
            with open(p, "wb") as fh:
                fh.write(_MINIMAL_PNG_BYTES)
            paths.append(p)
        return paths

    def hole_wizard(
        self,
        hole_type: str,
        size: str,
        face_centroid_mm: list[float],
        *,
        end_condition: str = "blind",
        depth_mm: float = 0.0,
        thread_class: str = "6H",
        positions_mm: list[list[float]] | None = None,
    ) -> Feature:
        # Validate hole_type.
        if hole_type not in _VALID_HOLE_TYPES:
            raise ValueError(
                f"hole_type must be one of {list(_VALID_HOLE_TYPES)}; "
                f"got {hole_type!r}. Use add_bolt_circle for clearance "
                "through-holes (clearance is not supported in v1)."
            )
        # Validate size against the hole_type-specific allowed list.
        valid_sizes = _HOLE_WIZARD_SIZES[hole_type]
        if size not in valid_sizes:
            raise ValueError(
                f"size {size!r} not supported for hole_type={hole_type!r}; "
                f"allowed: {list(valid_sizes)}"
            )
        # Validate end_condition.
        if end_condition not in ("blind", "through_all"):
            raise ValueError(
                f"end_condition must be 'blind' or 'through_all'; "
                f"got {end_condition!r}"
            )
        # Validate depth requirement.
        _require_hole_depth(hole_type, size, end_condition, depth_mm)
        # Validate face_centroid_mm shape.
        if (
            not isinstance(face_centroid_mm, (list, tuple))
            or len(face_centroid_mm) != 3
        ):
            raise ValueError(
                "face_centroid_mm must be a 3-element [x, y, z] list/tuple; "
                f"got {face_centroid_mm!r}"
            )
        # Look up the centroid against list_faces (shared 0.01 mm matcher;
        # first match wins — same as create_sketch_on_face / shell_part).
        target = (
            float(face_centroid_mm[0]),
            float(face_centroid_mm[1]),
            float(face_centroid_mm[2]),
        )
        matched_face = self._find_mock_face_by_centroid(
            face_centroid_mm, unique=False
        )

        positions = _hole_positions_on_face(
            positions_mm, list(target), matched_face.get("normal"),
            matched_face.get("box_mm"),
        )

        # Synthetic dimensions from the mock lookup table.
        diameter_mm = _MOCK_HOLE_DIAMETER_MM[(hole_type, size)]
        d2_mm = float(depth_mm) if end_condition == "blind" else 0.0

        # Feature naming follows an English SW install, as the docstrings do.
        # Count by name prefix — dimensions must stay float-only (list_dimensions
        # calls float() on every value).
        prefix = {"tap": "Tapped Hole", "countersink": "Countersink"}.get(
            hole_type, "Counterbore"
        )
        n_existing = sum(
            1 for f in self._part.features
            if f.type == "hole_wizard" and f.name.startswith(prefix)
        )
        name = f"{prefix} {size}{n_existing + 1}"

        feat = Feature(
            name=name,
            type="hole_wizard",
            dimensions={
                "D1": float(diameter_mm),
                "D2": d2_mm,
            },
        )
        self._part.features.append(feat)
        self._last_hole_wizard = {
            "hole_type": hole_type,
            "size": size,
            "face_centroid_mm": list(target),
            "positions_mm": positions,
            "end_condition": end_condition,
            "depth_mm": float(depth_mm),
            "thread_class": str(thread_class) if hole_type == "tap" else None,
        }
        self._part.is_modified = True
        return feat

    def sweep_sketch(
        self,
        profile_sketch_name: str,
        path_sketch_name: str,
        *,
        merge: bool = True,
    ) -> Feature:
        if not isinstance(profile_sketch_name, str) or not profile_sketch_name.strip():
            raise ValueError("profile_sketch_name must be a non-empty string")
        if not isinstance(path_sketch_name, str) or not path_sketch_name.strip():
            raise ValueError("path_sketch_name must be a non-empty string")
        if profile_sketch_name == path_sketch_name:
            raise ValueError(
                "profile_sketch_name and path_sketch_name must differ "
                "(sweep needs two distinct sketches)"
            )
        # Sweep doesn't require an active sketch in mode (both sketches
        # are pre-existing named features in the tree). The mock doesn't
        # validate sketch existence — just records the call.
        feature_name = f"Barrer{1 + sum(1 for f in self._part.features if f.type == 'boss_sweep')}"
        feat = Feature(
            name=feature_name,
            type="boss_sweep",
            dimensions={},  # sweeps have no parametric dims
        )
        self._part.features.append(feat)
        self._last_sweep_sketch = {
            "profile_sketch_name": profile_sketch_name,
            "path_sketch_name": path_sketch_name,
            "merge": bool(merge),
        }
        self._part.is_modified = True
        return feat

    def sweep_cut(
        self,
        profile_sketch_name: str,
        path_sketch_name: str,
    ) -> Feature:
        if not isinstance(profile_sketch_name, str) or not profile_sketch_name.strip():
            raise ValueError("profile_sketch_name must be a non-empty string")
        if not isinstance(path_sketch_name, str) or not path_sketch_name.strip():
            raise ValueError("path_sketch_name must be a non-empty string")
        if profile_sketch_name == path_sketch_name:
            raise ValueError(
                "profile_sketch_name and path_sketch_name must differ"
            )
        feature_name = f"CortarBarrer{1 + sum(1 for f in self._part.features if f.type == 'cut_sweep')}"
        feat = Feature(
            name=feature_name,
            type="cut_sweep",
            dimensions={},
        )
        self._part.features.append(feat)
        self._last_sweep_cut = {
            "profile_sketch_name": profile_sketch_name,
            "path_sketch_name": path_sketch_name,
        }
        self._part.is_modified = True
        return feat

    # --- sheet metal ---

    def sheet_metal_base(
        self,
        thickness_mm: float,
        bend_radius_mm: float,
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature:
        _validate_sheet_metal(k_factor, thickness_mm=thickness_mm, bend_radius_mm=bend_radius_mm)
        if not self._mock_in_sketch_mode or not self._mock_sketch_has_profile():
            raise SolidWorksError("No active sketch with a closed outline. Draw the flat pattern first.")
        feat = self._mock_feature("Brida base", "sheet_metal_base", {"thickness": float(thickness_mm)})
        self._part.bodies.append(feat.name)
        self._reset_mock_sketch_state()
        return feat

    def sheet_metal_bend(
        self,
        angle_deg: float,
        radius_mm: float,
        fixed_point_mm: list[float],
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature:
        _validate_sheet_metal(k_factor, radius_mm=radius_mm, angle_deg=angle_deg)
        if angle_deg >= 180:
            raise ValueError(f"angle_deg must be below 180; got {angle_deg}")
        _vector3("fixed_point_mm", fixed_point_mm)
        if not any(f.type == "sheet_metal_base" for f in self._part.features):
            raise SolidWorksError("The part is not sheet metal: start it with sheet_metal_base.")
        if not self._mock_in_sketch_mode or not self._mock_sketch_lines:
            raise SolidWorksError("No active sketch with a bend line.")
        feat = self._mock_feature("Pliegue", "sheet_metal_bend", {"angle": float(angle_deg)})
        self._reset_mock_sketch_state()
        return feat

    # --- loft / direct editing ---

    def create_spline(self, points_mm: list[list[float]]) -> dict:
        points = _validate_spline_points(points_mm)
        if not self._mock_in_sketch_mode:
            raise SolidWorksError("No active sketch. Call create_sketch(plane_name) first.")
        spline = {"points_mm": points, "length_mm": sum(
            math.dist(a, b) for a, b in zip(points, points[1:]))}
        self._mock_sketch_lines.append(spline)
        return spline

    def _mock_feature(self, prefix: str, ftype: str, dimensions: dict | None = None) -> Feature:
        n = 1 + sum(1 for f in self._part.features if f.type == ftype)
        feat = Feature(name=f"{prefix}{n}", type=ftype, dimensions=dimensions or {})
        self._part.features.append(feat)
        self._part.is_modified = True
        return feat

    def loft_sketches(
        self,
        profile_sketch_names: list[str],
        *,
        guide_sketch_names: list[str] | None = None,
        cut: bool = False,
        merge: bool = True,
    ) -> Feature:
        _validate_loft(profile_sketch_names, guide_sketch_names)
        feat = self._mock_feature("Loft", "cut_loft" if cut else "boss_loft")
        if not cut and (not self._part.bodies or not merge):
            self._part.bodies.append(feat.name)
        self._last_loft = {
            "profile_sketch_names": list(profile_sketch_names),
            "guide_sketch_names": list(guide_sketch_names or []),
            "cut": bool(cut), "merge": bool(merge),
        }
        self._reset_mock_sketch_state()
        return feat

    def _check_mock_faces(self, face_indices: list[dict]) -> None:
        _validate_face_indices(face_indices)
        known = {(f["body_name"], f["index"]) for f in self.list_faces()}
        for f in face_indices:
            if (f.get("body_name"), f["index"]) not in known:
                raise SolidWorksError(f"Face {f!r} does not exist. Re-run list_faces().")

    def move_faces(
        self,
        face_indices: list[dict],
        *,
        offset_mm: float = 0.0,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
    ) -> dict:
        _validate_move_faces(offset_mm, translate_mm, rotate_axis, rotate_deg, rotate_point_mm)
        self._check_mock_faces(face_indices)
        feat = self._mock_feature("MoverCara", "move_face")
        self._last_move_faces = {
            "face_indices": [dict(f) for f in face_indices], "offset_mm": float(offset_mm),
            "translate_mm": translate_mm, "rotate_axis": rotate_axis, "rotate_deg": float(rotate_deg),
        }
        return {"name": feat.name, "type": feat.type, "faces": len(face_indices)}

    def delete_faces(self, face_indices: list[dict]) -> dict:
        self._check_mock_faces(face_indices)
        feat = self._mock_feature("EliminarCara", "delete_face")
        self._last_delete_faces = [dict(f) for f in face_indices]
        return {"name": feat.name, "type": feat.type, "faces": len(face_indices)}

    def combine_bodies(self, operation: str, body_names: list[str]) -> dict:
        _validate_combine(operation, body_names)
        missing = [b for b in body_names if b not in self._part.bodies]
        if missing:
            raise SolidWorksError(f"Unknown bodies {missing!r}. Available: {self._part.bodies!r}")
        feat = self._mock_feature("Combinar", "combine_bodies")
        self._part.bodies = [b for b in self._part.bodies if b not in body_names] + [feat.name]
        return {"name": feat.name, "type": feat.type, "bodies": list(self._part.bodies)}

    def move_body(
        self,
        body_name: str,
        *,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
        copies: int = 0,
    ) -> dict:
        _validate_move_body(translate_mm, rotate_axis, rotate_deg, rotate_point_mm, copies)
        if body_name not in self._part.bodies:
            raise SolidWorksError(f"Unknown body {body_name!r}. Available: {self._part.bodies!r}")
        feat = self._mock_feature("MoverSolido", "move_body")
        self._part.bodies += [f"{feat.name}[{i + 1}]" for i in range(copies)]
        return {"name": feat.name, "type": feat.type, "bodies": list(self._part.bodies)}

    # --- mock helpers ---

    def _add_mate(
        self,
        mate_type: str,
        comp1: str,
        entity1: str,
        comp2: str,
        entity2: str,
        align: str,
    ) -> Mate:
        # Validate that both components exist in the mock assembly.
        names = {c.name for c in self._assembly.components}
        for n in (comp1, comp2):
            if n not in names:
                raise ValueError(f"Component {n!r} not found in active assembly")
        if align not in ("ALIGNED", "ANTIALIGNED"):
            raise ValueError(f"align must be 'ALIGNED' or 'ANTIALIGNED', got {align!r}")
        del entity1, entity2  # mock doesn't model entity-level state
        self._mate_counter += 1
        mate_name = f"{mate_type.capitalize()}{self._mate_counter}"
        mate = Mate(name=mate_name, type=mate_type, components=(comp1, comp2))
        self._assembly.mates.append(mate)
        self._assembly.is_modified = True
        return mate


_DISPID_INSERT_COMBINE = 36  # IFeatureManager.InsertCombineFeature
_DISPID_IEDGE_GET_CLOSEST_POINT_ON = 18
_DISPID_IEDGE_GET_CURVE_PARAMS2 = 24
_DISPID_IEDGE_EVALUATE = 3
_DISPID_ICURVE_GET_LENGTH3 = 63
_DISPID_IFACE2_GET_BOX = 55
_DISPID_IBODY2_GET_EXTREME_POINT = 101
_DISPID_EXTENSION_SAVE_AS = 93
_SW_SAVE_AS_SILENT = 1  # swSaveAsOptions_Silent
# swStepExportSplitPeriodic, swIGESExportSplitPeriodic, swSATExportSplitPeriodic
_SW_TOGGLE_SPLIT_PERIODIC = {".step": 396, ".stp": 396, ".igs": 568, ".iges": 568, ".sat": 398}


_RAN_ON = (
    "{made} faces were rounded for {edges} edge(s): the round ran on along smoothly joined "
    "edges, or made corner patches. If an edge must stay sharp, undo and pass "
    "tangent_propagation=false."
)
_PATTERN_REFUSED = (
    "SolidWorks also refuses some cuts whose walls touch or lie on other features: pattern "
    "the cut before making those, or draw every copy in one sketch and cut once."
)


def _skipped_note(left: list, total: int) -> str | None:
    """The `note` for edges a fillet or chamfer did not take."""
    if not left:
        return None
    return (f"SolidWorks skipped {len(left)} of {total} requested edges; still sharp, "
            f"by midpoint: {_some_points(left)}. One feature works on one "
            "body: do the others in their own call, or try a smaller size.")


def _some_points(points: list) -> str:
    shown = ", ".join(str([round(float(v), 3) for v in p]) for p in points[:5])
    return shown + (" ..." if len(points) > 5 else "")


def _null_and_r8():
    """(null dispatch VARIANT, factory for VT_R8 arrays) for late-bound calls."""
    import pythoncom
    from win32com.client import VARIANT
    return VARIANT(pythoncom.VT_DISPATCH, None), (
        lambda values: VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])
    )


def _in_one_command(fn):
    """Run a many-read method with ISldWorks.CommandInProgress on.

    Without it SolidWorks answers each out-of-process call only when it is idle,
    about 5 ms apiece: list_edges on a 215-edge body took 25 s, and 0.9 s with it.
    An outer scope (begin_batch) that already set the flag is left alone."""
    @functools.wraps(fn)
    def run(self, *args, **kwargs):
        try:
            self._connect()
            sw = self._sw
            if sw.CommandInProgress:
                return fn(self, *args, **kwargs)
            sw.CommandInProgress = True
        except Exception:  # noqa: BLE001 - only a speed-up; fn reports real errors
            return fn(self, *args, **kwargs)
        try:
            return fn(self, *args, **kwargs)
        finally:
            try:
                sw.CommandInProgress = False
            except Exception:  # noqa: BLE001
                pass

    return run


class WinComSolidWorksClient:
    """Drives a running SolidWorks instance via pywin32 COM. Windows-only.

    Attaches to an already-running SolidWorks process via GetActiveObject; never
    spawns a new SW instance. The COM handle is cached lazily on `self._sw` and
    reused across calls within one server session (SW COM is single-process and
    modal-dialog-sensitive — one connection is the right shape).
    """

    def __init__(self) -> None:
        self._sw = None  # IDispatch handle, set by _connect()
        # Sketch-origin tracking (Milestone 3 commit 4): set by create_sketch
        # ("plane") and create_sketch_on_face ("face"); read by
        # extrude_sketch / extrude_cut to flip the default direction
        # for face-anchored cuts (which almost always want to cut INTO
        # the body, opposite of the face's outward normal). Reset to
        # None after the sketch is consumed.
        self._sketch_origin: str | None = None
        # Batch-suppression state (Phase 1): prior lever values + the IModelView
        # whose graphics we suppressed, recorded by begin_batch and restored by
        # end_batch. Empty/None when no batch is open. _batch_depth ref-counts so
        # nested begin/end (a composite inside run_feature_plan's batch) only
        # suppresses/rebuilds at the outermost level.
        self._batch_prev: dict = {}
        self._batch_view = None
        self._batch_depth = 0

    def _connect(self) -> None:
        """Attach to the running SolidWorks process. Idempotent.

        Uses late-binding `GetActiveObject` rather than `EnsureDispatch` because
        the SolidWorks Application object does not expose `ITypeInfo` at the
        top level — `EnsureDispatch` fails with "This COM object can not
        automate the makepy process". Late binding works fine; we just have
        to handle pywin32's quirk where no-arg COM methods are exposed as
        properties (see `_call`).

        A cached handle is probed first, so a SolidWorks restart is picked up
        by whichever call comes next. Safe ahead of a mutation: this runs before
        the operation starts, so nothing is replayed.
        """
        if self._sw is not None:
            if not _handle_is_dead(self._sw):
                return
            self._sw = None
            self._sketch_origin = None  # belonged to the SW session that ended
        try:
            from win32com.client import GetActiveObject
            import win32com.client.dynamic
            import pythoncom  # noqa: F401  (initialises COM on this thread)
        except ImportError as e:
            raise SolidWorksConnectionError(
                "pywin32 is not installed. Install on Windows, then retry."
            ) from e
        try:
            raw = GetActiveObject("SldWorks.Application")
        except Exception as e:
            raise SolidWorksConnectionError(
                "SolidWorks is not running. Start SolidWorks with a part open "
                "and retry."
            ) from e
        # Force LATE binding regardless of any makepy/gen_py cache on the host.
        # GetActiveObject returns an EARLY-bound proxy whenever a gen_py cache
        # exists (makepy/EnsureDispatch from ANY tool can create one). This whole
        # driver is written + verified for late binding — the `_call`
        # no-arg-method-as-property quirk and the VARIANT(VT_BYREF|...) out-params
        # (RunMacro2, Get5, AddMate3). An early-bound proxy breaks those: e.g.
        # RunMacro2's BYREF VARIANT raises "int() argument must be ... not
        # 'VARIANT'". Pinning late binding via dynamic.Dispatch on the raw
        # IDispatch makes the connection deterministic across hosts. Verified
        # live on SW 2026 (rev 34.x).
        try:
            self._sw = win32com.client.dynamic.Dispatch(raw._oleobj_)
        except Exception:
            self._sw = raw  # fall back to whatever GetActiveObject returned

    def _active_doc(self, allowed_types: tuple[int, ...]):
        """Return the active IModelDoc2 if its type is in allowed_types, else raise.

        Reconnect-on-dead-COM: if the cached `self._sw` handle is stale (the SW
        process was killed/crashed and the RPC channel was torn down), reading
        `ActiveDoc` raises a dead-channel `com_error`. We drop the handle and
        reconnect ONCE, then re-fetch. Safe because acquiring the connection +
        reading ActiveDoc has no side effects — unlike a mutation, which is
        never auto-replayed (see `_retry_read` and the class docstring).
        """
        self._connect()
        try:
            model = self._sw.ActiveDoc
        except Exception as exc:  # noqa: BLE001
            if not _is_dead_com(exc):
                raise
            self._sw = None        # drop the dead handle
            self._connect()        # reacquire once
            model = self._sw.ActiveDoc
        if model is None:
            raise SolidWorksError("No active document in SolidWorks.")
        doc_type = _call(model.GetType)
        if doc_type not in allowed_types:
            type_label = {1: "part", 2: "assembly", 3: "drawing"}.get(
                doc_type, f"type {doc_type}"
            )
            allowed_labels = " or ".join(
                {1: "part", 2: "assembly", 3: "drawing"}.get(t, str(t))
                for t in allowed_types
            )
            raise SolidWorksError(
                f"Active document is a {type_label}; expected {allowed_labels}."
            )
        return model

    def _active_part(self):
        """Return the active IModelDoc2 if it is a part, else raise."""
        return self._active_doc((_SW_DOC_PART,))

    def _active_assembly(self):
        """Return the active IModelDoc2 (cast to IAssemblyDoc role) if it is an assembly."""
        return self._active_doc((_SW_DOC_ASSEMBLY,))

    def _retry_read(self, fn):
        """Run a READ-ONLY COM op, retrying once if the channel was dead.

        Use ONLY for idempotent reads (bounding box, mass properties) — never
        for mutations. A dead-COM error drops the stale handle, reconnects, and
        replays `fn`; a pure read replayed against a live handle is safe. A
        mutation replayed would double-apply geometry, so mutating tools let the
        dead-COM error raise (the caller aborts; the human re-issues).
        """
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if not _is_dead_com(exc):
                raise
            self._sw = None
            self._connect()
            return fn()

    @_in_one_command
    def get_active_part_info(self) -> PartInfo:
        model = self._active_part()
        title = self._part_title(model)
        is_modified = bool(_call(model.GetSaveFlag))
        features: list[Feature] = []
        # Include features that EITHER have readable dimensions OR have
        # a type recognized by _TYPE_MAP. Hole-wizard features fall in
        # the second bucket: their D1/D2 dims live on a sub-feature
        # accessible only via IWizardHoleFeatureData2 (broken in this
        # late-binding path), so the dim-probe returns empty — but the
        # feature itself is real and meaningful to the user.
        known_types = set(_TYPE_MAP.values())
        for com_feat in self._iter_features(model):
            feat = self._feature_from_com(model, com_feat)
            if feat is None:
                continue
            if feat.dimensions or feat.type in known_types:
                features.append(feat)
        bodies = self._list_body_names(model)
        return PartInfo(
            name=title,
            is_modified=is_modified,
            features=features,
            bodies=bodies,
        )

    def modify_dimension(
        self, feature_name: str, dimension_name: str, new_value_mm: float
    ) -> Feature:
        # Part OR assembly: in an assembly the editable dims are mate values
        # ("D1@Distance1") — same Parameter()/SetSystemValue3 path, and the
        # mate types are in _ANGLE_DIM_PARAMS/_DIM_CANDIDATES so an angle
        # mate round-trips in degrees like any other angle dim.
        model = self._active_part_or_assembly_doc()
        # SW accepts both "D1@Boss-Extrude1" and "D1@Boss-Extrude1@<part>".
        # Try the short form first; fall back to fully-qualified.
        path_short = f"{dimension_name}@{feature_name}"
        dim = model.Parameter(path_short)
        if dim is None:
            title = self._part_title(model)
            # Strip a trailing extension if present — Parameter wants the bare name.
            if "." in title:
                title = title.rsplit(".", 1)[0]
            path_full = f"{dimension_name}@{feature_name}@{title}"
            dim = model.Parameter(path_full)
        if dim is None:
            # Match the mock's message shape so existing tests' contract still
            # matches the real client's behavior.
            raise ValueError(
                f"Dimension {dimension_name!r} not found in feature {feature_name!r}"
            )
        value_native = new_value_mm * _M_PER_MM
        # Angle dims are stored in radians, not meters — mirror the read path's
        # _ANGLE_DIM_PARAMS branch so a degrees value round-trips instead of
        # being silently written as radians = degrees * 0.001.
        type_str = None
        for com_feat in self._iter_features(model):
            try:
                if com_feat.Name == feature_name:
                    type_str = _call(com_feat.GetTypeName2)
                    break
            except Exception:
                continue
        if (type_str, dimension_name) in _ANGLE_DIM_PARAMS:
            import math

            value_native = math.radians(new_value_mm)
        # SetSystemValue3(value, configOption, configNames) returns an int code.
        result = dim.SetSystemValue3(value_native, _SW_THIS_CONFIGURATION, None)
        if result != _SW_SET_VALUE_SUCCESSFUL:
            raise SolidWorksError(
                f"Could not modify dimension {path_short!r} (code={result}). "
                "It may be read-only or driven by an equation."
            )
        if not _call(model.EditRebuild3):
            raise SolidWorksError(
                f"Rebuild failed after modifying {path_short!r}."
            )
        # Re-read so the returned Feature reflects post-rebuild state.
        return self._read_feature_by_name(model, feature_name)

    def list_dimensions(self) -> list[dict]:
        """Enumerate every reachable dimension in the active part.

        Late binding can't iterate display dimensions (see _read_dimensions),
        so this probes `Parameter("Dn@owner")` per feature: the type's
        canonical candidates (_DIM_CANDIDATES) plus a generic D1..Dn sweep —
        D1..D30 on sketches (ProfileFeature, where user dims accumulate),
        D1..D8 elsewhere. Renamed dimensions outside both sets are missed;
        that limitation is inherited from the probe approach.

        Units: lengths → mm. Angle dims known via _ANGLE_DIM_PARAMS → deg.
        A user-added angular dimension on a sketch cannot be distinguished
        over late binding and is reported as if it were a length, in mm.

        Assembly context: the same feature walk surfaces the mates' D1
        (distance offset / angle) — the dims a conversational mate edit
        ("move them 30mm apart") needs. Component-internal dims are NOT reachable
        from the assembly doc (they'd need part-qualified paths); open the
        part to edit those.
        """
        model = self._active_part_or_assembly_doc()
        out: list[dict] = []
        seen: set[str] = set()
        for com_feat in self._iter_features(model):
            try:
                name = str(com_feat.Name)
                type_str = str(_call(com_feat.GetTypeName2))
            except Exception:
                continue
            is_sketch = type_str == "ProfileFeature"
            # Same names as the mock ("boss_extrude", "mate_distance", ...);
            # unmapped SW type names pass through verbatim.
            owner_type = (
                "sketch" if is_sketch
                else self._normalized_type(com_feat, type_str)
                if type_str in _TYPE_MAP else type_str
            )
            candidates = list(_DIM_CANDIDATES.get(type_str, ()))
            sweep = 30 if is_sketch else 8
            for n in range(1, sweep + 1):
                cand = f"D{n}"
                if cand not in candidates:
                    candidates.append(cand)
            for cand in candidates:
                path = f"{cand}@{name}"
                if path in seen:
                    continue
                try:
                    param = model.Parameter(path)
                except Exception:
                    continue
                if param is None:
                    continue
                try:
                    value_native = float(param.GetSystemValue2(""))
                except Exception:
                    continue
                seen.add(path)
                is_angle = (type_str, cand) in _ANGLE_DIM_PARAMS
                out.append({
                    "path": path,
                    "owner": name,
                    "owner_type": owner_type,
                    "name": cand,
                    "value": _dimension_value_to_protocol_units(
                        value_native, type_str, cand
                    ),
                    "units": "deg" if is_angle else "mm",
                })
        return out

    # --- Milestone 1: assemblies + configurations ---

    def get_active_assembly_info(self) -> AssemblyInfo:
        model = self._active_assembly()
        title = self._part_title(model)
        is_modified = bool(_call(model.GetSaveFlag))
        active_config_name = self._active_config_name(model)
        configurations = self._configuration_names(model)
        components = list(self._iter_components(model))
        mates = list(self._iter_mates(model))
        return AssemblyInfo(
            name=title,
            is_modified=is_modified,
            active_config=active_config_name,
            configurations=configurations,
            components=components,
            mates=mates,
        )

    def insert_component(
        self,
        file_path: str,
        x_mm: float = 0.0,
        y_mm: float = 0.0,
        z_mm: float = 0.0,
        config_name: str = "",
    ) -> Component:
        if not file_path:
            raise ValueError("file_path must not be empty")
        model = self._active_assembly()
        # AddComponent5 returns None when the source file is not already open in
        # SolidWorks. Pre-open the file first (OpenDoc), then retry.
        # (ClosePM + ClearSelection guard against the "Begin Assembly" PM that
        # SW opens automatically on NewAssembly — does not hurt on opened assemblies.)
        try:
            model.ClosePM(-1)
        except Exception:
            pass
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        x_m = x_mm * _M_PER_MM
        y_m = y_mm * _M_PER_MM
        z_m = z_mm * _M_PER_MM
        # Signature: AddComponent5(componentName, configOption, newConfigName,
        #                          useConfigForPartReferences, existingConfigName, x, y, z)
        new_comp = model.AddComponent5(
            file_path,
            _SW_ADD_COMP_CURRENT_CONFIG,
            "",
            False,
            config_name,
            x_m,
            y_m,
            z_m,
        )
        # Fallback: pre-open the source file so SW has it in memory, then retry.
        # Verified on SW 2026 (34.2.1): AddComponent5 returns None for files not
        # already loaded; opening them first makes the call succeed.
        preopened_title = ""
        if new_comp is None:
            try:
                # The 2-arg OpenDoc raises "Member not found" on SW 2026 even
                # though its DISPID resolves (see open_document's caveat) — the
                # old fallback silently did nothing. Use the verified OpenDoc6
                # path; a pre-open failure surfaces via the retry below.
                preopened_title = str(self.open_document(file_path).get("name") or "")
            except Exception:
                pass
            new_comp = model.AddComponent5(
                file_path,
                _SW_ADD_COMP_CURRENT_CONFIG,
                "",
                False,
                config_name,
                x_m,
                y_m,
                z_m,
            )
        if new_comp is None:
            raise SolidWorksError(
                f"Could not insert component {file_path!r} — the file may be "
                "missing or the active document is not an assembly."
            )
        # The returned IComponent2 has Name2 (full path-style) and Name (short).
        try:
            name = _call(new_comp.Name2)
        except Exception:
            try:
                name = new_comp.Name
            except Exception:
                name = file_path
        # Close the window WE pre-opened: OpenDoc6's window creation completes
        # async and steals focus back from the assembly even after ActivateDoc2
        # (verified live on SW 2026). CloseDoc destroys only the window — the
        # doc stays loaded in memory as an assembly reference, so the inserted
        # component is unaffected. Skipped when the part was already open
        # before this call (preopened_title empty).
        if preopened_title:
            try:
                self._sw.CloseDoc(preopened_title)
            except Exception:
                pass
        # OpenDoc-fallback path can leave the just-opened part as the active
        # doc instead of the assembly. Re-activate the assembly so subsequent
        # mate / inspection calls operate on the right document.
        try:
            asm_title = _call(model.GetTitle) or ""
            asm_title = asm_title.rstrip("*").rstrip()
            current = self._sw.ActiveDoc
            current_title = _call(current.GetTitle) if current else ""
            current_title = (current_title or "").rstrip("*").rstrip()
            if asm_title and current_title != asm_title:
                self._activate_doc(asm_title)
        except Exception:
            pass
        return Component(
            name=str(name), path=file_path, suppressed=False,
            fixed=self._component_is_fixed(new_comp),
        )

    def add_concentric_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            _SW_MATE_CONCENTRIC,
            "concentric",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
            distance_mm=None,
        )

    def add_coincident_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            _SW_MATE_COINCIDENT,
            "coincident",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
            distance_mm=None,
        )

    def add_distance_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        distance_mm: float,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            _SW_MATE_DISTANCE,
            "distance",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
            distance_mm=distance_mm,
        )

    def add_angle_mate(
        self,
        component1_name: str,
        entity1_id: str,
        component2_name: str,
        entity2_id: str,
        angle_deg: float,
        align: str = "ALIGNED",
    ) -> Mate:
        return self._add_mate(
            _SW_MATE_ANGLE,
            "angle",
            component1_name,
            entity1_id,
            component2_name,
            entity2_id,
            align,
            distance_mm=None,
            angle_rad=math.radians(angle_deg),
        )

    def add_global_variable(
        self,
        name: str,
        value: float,
        units: str = "mm",
    ) -> GlobalVariable:
        """Add a new global variable to the active document's equation table.

        Uses IEquationMgr.Add2(-1, equation_string, True) — appends at end and
        solves immediately. Fall back to Add3 (SW 2018+) is not needed because
        Add2 works on single- and multi-config models alike. (Add3 requires
        multi-config support and returns -1 silently on single-config parts.)
        """
        _validate_global_variable_name(name)
        if units not in _VALID_GLOBAL_VARIABLE_UNITS:
            raise ValueError(
                f"units must be one of {_VALID_GLOBAL_VARIABLE_UNITS}; got {units!r}"
            )
        equation = _format_equation_string(name, value, units)

        model = self._active_part_or_assembly_doc()
        eq_mgr = self._get_equation_manager(model)

        try:
            new_index = eq_mgr.Add2(-1, equation, True)
        except Exception as e:
            raise SolidWorksError(
                f"Could not add global variable {name!r} (equation "
                f"{equation!r}): {e}"
            ) from e
        if new_index is None or new_index < 0:
            raise SolidWorksError(
                (f"IEquationMgr.Add2 returned {new_index} for {equation!r}. "
                    f"Check that the name is not already used and the equation "
                    f"string is well-formed.")
            )

        # Trigger a rebuild so dimensions referencing this variable update.
        try:
            _call(model.EditRebuild3)
        except Exception:
            pass

        return GlobalVariable(
            name=name,
            value=float(value),
            units=units,
            equation=equation,
            index=int(new_index),
        )

    def set_global_variable(
        self,
        name: str,
        new_value: float,
        units: str | None = None,
    ) -> GlobalVariable:
        """Update the value of an existing global variable.

        Implementation: locate the equation by parsing LHS names from the
        equation table, then DELETE the old entry and ADD a new one in its
        place. We don't use the IEquationMgr.Equation indexed property
        setter because in this binding it raises "Property can not be set"
        (pywin32 late binding doesn't expose the propput for indexed
        properties). We don't use Parameter("name@Equations") because it
        returns None in this binding for equation-driven globals.

        Delete + Add2 is verified to work for our use case (Tool Block
        parametric steps: change A to a new value to recompute mass).
        """
        _validate_global_variable_name(name)
        model = self._active_part_or_assembly_doc()
        eq_mgr = self._get_equation_manager(model)

        # Locate existing equation by LHS name parse.
        index, prior_units = self._find_global_variable(eq_mgr, name)
        if index is None:
            raise ValueError(
                f"Global variable {name!r} not found. Call add_global_variable first."
            )
        effective_units = units if units is not None else (prior_units or "mm")
        if effective_units not in _VALID_GLOBAL_VARIABLE_UNITS:
            raise ValueError(
                f"units must be one of {_VALID_GLOBAL_VARIABLE_UNITS}; got {effective_units!r}"
            )

        new_equation = _format_equation_string(name, new_value, effective_units)

        # Capture the ORIGINAL equation before deleting: if Add2 then fails,
        # delete-then-add must not destroy the variable (every dimension driven
        # by it would dangle) — restore it best-effort before raising.
        try:
            original_eq = eq_mgr.Equation(index)
            if not isinstance(original_eq, str):
                original_eq = None
        except Exception:
            original_eq = None

        def _restore_original() -> None:
            if not original_eq:
                return
            try:
                eq_mgr.Add2(index, original_eq, True)
            except Exception:  # noqa: BLE001 — the caller raises the real error
                pass

        # Delete the old equation, then Add2 a new one at the SAME index so
        # solve order is preserved. Add2(index, eq, solve) — index=-1 means
        # append; passing the old index inserts before that position.
        try:
            eq_mgr.Delete(index)
        except Exception as e:
            raise SolidWorksError(
                f"Could not delete previous equation for {name!r}: {e}"
            ) from e
        try:
            new_index = eq_mgr.Add2(index, new_equation, True)
        except Exception as e:
            _restore_original()
            raise SolidWorksError(
                f"Could not re-insert global variable {name!r} with equation "
                f"{new_equation!r} (previous equation restore attempted): {e}"
            ) from e
        if new_index is None or new_index < 0:
            _restore_original()
            raise SolidWorksError(
                (f"IEquationMgr.Add2 returned {new_index} for {new_equation!r} "
                    "(previous equation restore attempted).")
            )

        try:
            _call(model.EditRebuild3)
        except Exception:
            pass

        return GlobalVariable(
            name=name,
            value=float(new_value),
            units=effective_units,
            equation=new_equation,
            index=int(new_index),
        )

    def add_sketch_dimension(
        self,
        entity_x_mm: float,
        entity_y_mm: float,
        value_mm: float,
        text_offset_x_mm: float = 20.0,
        text_offset_y_mm: float = 10.0,
        entity_z_mm: float = 0.0,
    ) -> str:
        """Add a driving dimension to the sketch entity that lies at the
        given point.

        Workflow:
          1. Suppress the swInputDimValOnCreate modal dialog (would otherwise
             block the COM thread waiting for user input).
          2. Clear selection.
          3. Select the sketch segment nearest the entity point via
             Select4 + ISelectData on the nearest segment object (coordinate
             SelectByID2 is unreliable for sketch segments on this binding —
             see _select_sketch_segments_nearest).
          4. AddDimension2(text_x_m, text_y_m, 0) — SW infers dim type from
             the selection (line→length, circle→diameter).
          5. Restore the suppressed toggle (always — try/finally).
          6. Probe Parameter("Dn@{active_sketch_name}") to recover the
             auto-assigned dim name. Override its value via SetSystemValue3
             so the dim equals the caller-requested value_mm.
          7. Rebuild.

        Requires the sketch to be currently OPEN (in edit mode). If the
        caller exited the sketch (via InsertSketch(True)), AddDimension2
        will silently no-op.
        """
        if value_mm < 0:
            raise ValueError(f"value_mm must be non-negative, got {value_mm}")

        model = self._active_part()
        self._ensure_sw_typelib()

        text_x_m = (entity_x_mm + text_offset_x_mm) * _M_PER_MM
        text_y_m = (entity_y_mm + text_offset_y_mm) * _M_PER_MM

        sketch_name = self._active_sketch_name(model)

        # Snapshot existing sketch-dim names BEFORE adding so we can identify
        # which one is new (the Parameter probe alone can't tell us the index
        # without enumerating, and an enumeration that hits the just-created
        # dim depends on the COM order).
        before_dims = self._enumerate_sketch_dim_names(model, sketch_name)

        # Suppress the modal "Input Dimension Value" dialog.
        prior_toggle = True
        try:
            prior_toggle = bool(
                self._sw.GetUserPreferenceToggle(_SW_TOGGLE_INPUT_DIM_VAL_ON_CREATE)
            )
        except Exception:
            pass
        try:
            try:
                self._sw.SetUserPreferenceToggle(
                    _SW_TOGGLE_INPUT_DIM_VAL_ON_CREATE, False
                )
            except Exception:
                pass

            try:
                model.ClearSelection2(True)
            except Exception:
                pass

            ok = self._select_sketch_segments_nearest(
                model,
                [[entity_x_mm, entity_y_mm, entity_z_mm]],
                mark=0,
            )
            if not ok:
                raise SolidWorksError(
                    (f"Could not select sketch segment at ({entity_x_mm}, "
                        f"{entity_y_mm}, {entity_z_mm}) mm. Verify the point "
                        f"lies on the entity and the sketch is open.")
                )

            try:
                disp_dim = model.AddDimension2(text_x_m, text_y_m, 0.0)
            except Exception as e:
                raise SolidWorksError(
                    f"AddDimension2 failed: {e}"
                ) from e
            if disp_dim is None:
                raise SolidWorksError(
                    ("AddDimension2 returned None — sketch may not be in "
                        "edit mode or the point did not land on an entity.")
                )
        finally:
            try:
                self._sw.SetUserPreferenceToggle(
                    _SW_TOGGLE_INPUT_DIM_VAL_ON_CREATE, prior_toggle
                )
            except Exception:
                pass

        # Find the newly-added dim name by diffing the enumeration. If the diff
        # is empty the new dim is NOT visible (stale enumeration) — raise
        # rather than guess: the old highest-existing-Dn fallback silently
        # overwrote the WRONG dimension's value below.
        after_dims = self._enumerate_sketch_dim_names(model, sketch_name)
        new_dims = [d for d in after_dims if d not in before_dims]
        if not new_dims:
            raise SolidWorksError(
                ("AddDimension2 responded but the new dimension is not "
                    f"visible in {sketch_name!r}'s enumeration — not guessing "
                    "(picking the highest Dn would modify the wrong dim). "
                    "Retry the call.")
            )
        dim_name = new_dims[-1]

        # Override the auto-computed value with the caller's value_mm so the
        # geometry matches the desired dimension exactly. SetSystemValue3
        # updates the sketch in place without exiting it — we deliberately
        # do NOT call EditRebuild3 here because rebuild EXITS the sketch on
        # SW 2026, blocking subsequent add_sketch_dimension calls on the
        # same sketch. The next sketch-exit op (extrude_sketch, extrude_cut,
        # etc.) will trigger the rebuild that locks in the new dim value.
        param = model.Parameter(dim_name)
        if param is not None:
            value_m = value_mm * _M_PER_MM
            result = param.SetSystemValue3(value_m, _SW_THIS_CONFIGURATION, None)
            if result != _SW_SET_VALUE_SUCCESSFUL:
                raise SolidWorksError(
                    (f"Could not set new sketch dimension {dim_name!r} to "
                        f"{value_mm} mm (code={result}).")
                )
        return dim_name

    def add_sketch_chamfer(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        distance_mm: float,
        z_mm: float = 0.0,
    ) -> dict:
        """Add an equal-distance (45°) chamfer between two sketch lines.

        Workflow:
          1. Verify a sketch is open via SketchManager.ActiveSketch.
          2. ClearSelection.
          3. Select both lines (nearest-segment via Select4 + ISelectData,
             Mark=1) — see _select_sketch_segments_nearest.
          4. Call SketchManager.CreateChamfer(type=1, distance_m, distance_m)
             where type=1 = swSketchChamferType_EqualDistance.
          5. Return chamfer metadata.

        If `CreateChamfer` is not exposed by the COM binding (older SW or
        marshalling issue), raises SolidWorksError. The caller can then
        fall back to drawing the chamfer manually as two shortened lines
        plus a connecting line — but at v1 we expose only the native path.
        """
        if distance_mm <= 0:
            raise ValueError(f"distance_mm must be positive, got {distance_mm}")

        model = self._active_part()
        self._ensure_sw_typelib()

        sketch_name = self._active_sketch_name(model)

        distance_m = distance_mm * _M_PER_MM

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        ok = self._select_sketch_segments_nearest(
            model,
            [[line1_x_mm, line1_y_mm, z_mm], [line2_x_mm, line2_y_mm, z_mm]],
            mark=1,
        )
        if not ok:
            raise SolidWorksError(
                f"Could not select both sketch lines at ({line1_x_mm}, "
                f"{line1_y_mm}) and ({line2_x_mm}, {line2_y_mm}) mm. Verify "
                "both points lie on segments of the active sketch."
            )

        # swSketchChamferType_EqualDistance = 1
        chamfer_type = 1
        try:
            sm = model.SketchManager
            result = sm.CreateChamfer(chamfer_type, distance_m, distance_m)
        except Exception as e:
            raise SolidWorksError(
                f"ISketchManager.CreateChamfer failed: {e}. Your install may "
                "not expose this via late binding; consider drawing the "
                "chamfer manually as two shortened lines plus a connecting line."
            ) from e

        if result is None or (isinstance(result, int) and result == 0):
            raise SolidWorksError(
                ("CreateChamfer returned None — selected segments may not "
                    "be adjacent, or chamfer would extend beyond endpoints.")
            )

        return {
            "sketch_name": sketch_name,
            "line1_x_mm": float(line1_x_mm),
            "line1_y_mm": float(line1_y_mm),
            "line2_x_mm": float(line2_x_mm),
            "line2_y_mm": float(line2_y_mm),
            "z_mm": float(z_mm),
            "distance_mm": float(distance_mm),
            "type": "equal_distance",
        }

    def add_sketch_fillet(
        self,
        line1_x_mm: float,
        line1_y_mm: float,
        line2_x_mm: float,
        line2_y_mm: float,
        radius_mm: float,
        z_mm: float = 0.0,
    ) -> dict:
        """Add a tangent round (fillet) between two adjacent sketch lines.

        Mirror of add_sketch_chamfer: select the two segments by a point on
        each, then ISketchManager.CreateFillet(radius_m, constrainedCorners).
        Deliberately does NOT rebuild — rebuild exits the sketch on SW 2026
        ES (see add_sketch_dimension). The next sketch-exit op locks it in.

        If `CreateFillet` is not exposed via late binding, raises
        SolidWorksError; the caller can fall back to a manual create_arc.
        """
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive, got {radius_mm}")

        model = self._active_part()
        self._ensure_sw_typelib()

        sketch_name = self._active_sketch_name(model)

        radius_m = radius_mm * _M_PER_MM

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        ok = self._select_sketch_segments_nearest(
            model,
            [[line1_x_mm, line1_y_mm, z_mm], [line2_x_mm, line2_y_mm, z_mm]],
            mark=1,
        )
        if not ok:
            raise SolidWorksError(
                f"Could not select both sketch lines at ({line1_x_mm}, "
                f"{line1_y_mm}) and ({line2_x_mm}, {line2_y_mm}) mm. Verify "
                "both points lie on segments of the active sketch."
            )

        # swConstrainedCornersAction_e — 0 keeps/removes corner constraints as
        # needed. Local constant like the chamfer-type above; confirm on the
        # first live run (sweep 0/1/2 if the corner rejects the fillet).
        constrained_corners = 0
        try:
            sm = model.SketchManager
            result = sm.CreateFillet(radius_m, constrained_corners)
        except Exception as e:
            raise SolidWorksError(
                f"ISketchManager.CreateFillet failed: {e}. Your install may not "
                "expose this via late binding; consider drawing the fillet "
                "manually with create_arc."
            ) from e

        if result is None or (isinstance(result, int) and result == 0):
            raise SolidWorksError(
                ("CreateFillet returned None — selected segments may not be "
                    "adjacent, or the radius exceeds the line lengths.")
            )

        return {
            "sketch_name": sketch_name,
            "line1_x_mm": float(line1_x_mm),
            "line1_y_mm": float(line1_y_mm),
            "line2_x_mm": float(line2_x_mm),
            "line2_y_mm": float(line2_y_mm),
            "z_mm": float(z_mm),
            "radius_mm": float(radius_mm),
            "type": "round",
        }

    def add_sketch_relation(
        self,
        relation: str,
        entity_points_mm: list[list[float]],
    ) -> dict:
        """Add a geometric relation (constraint) to the active sketch.

        Mirrors add_sketch_chamfer's selection prologue: select each target
        segment by a point on it, then ModelDoc2.SketchAddConstraints with
        the mapped sg* constant. This is the piece that lets a sketch become
        FULLY DEFINED so it stops drifting 1-2 mm under SW's auto-relations.
        No rebuild (rebuild exits the sketch on SW 2026); the next
        sketch-exit op locks it in.

        Each point in entity_points_mm must lie ON (or nearest) the target
        sketch segment — the nearest-segment pick (Select4 + ISelectData) is
        the same contract as add_sketch_dimension / add_sketch_chamfer.
        """
        rel = str(relation).strip().lower()
        if rel not in _SKETCH_RELATION_MAP:
            raise ValueError(
                f"relation must be one of {sorted(_SKETCH_RELATION_MAP)}; "
                f"got {relation!r}"
            )
        expected = _SKETCH_RELATION_ARITY[rel]
        pts = list(entity_points_mm or [])
        if len(pts) != expected:
            raise ValueError(
                f"relation {rel!r} needs {expected} entity point(s); "
                f"got {len(pts)}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_name = self._active_sketch_name(model)

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        ok = self._select_sketch_segments_nearest(model, pts, mark=0)
        if not ok:
            raise SolidWorksError(
                (f"Could not select sketch segments at {pts} mm for "
                    f"relation {rel!r}. Verify each point lies on an entity "
                    f"and the sketch is open.")
            )

        constraint = _SKETCH_RELATION_MAP[rel]
        try:
            model.SketchAddConstraints(constraint)
        except Exception as e:
            raise SolidWorksError(
                f"SketchAddConstraints({constraint}) failed: {e}."
            ) from e

        return {
            "relation": rel,
            "constraint": constraint,
            "sketch_name": sketch_name,
            "points": [[float(c) for c in p] for p in pts],
        }

    @staticmethod
    def _active_sketch_name(model) -> str:
        """Get the name of the currently open sketch (e.g., "Sketch1")."""
        try:
            sm = model.SketchManager
            sk = sm.ActiveSketch
            if sk is None:
                raise SolidWorksError(
                    ("No sketch is open. Call create_sketch or "
                        "create_sketch_on_face before adding dimensions.")
                )
            # ISketch inherits from IFeature, so .Name works.
            name = sk.Name
            if isinstance(name, str) and name:
                return name
        except SolidWorksError:
            raise
        except Exception:
            pass
        raise SolidWorksError(
            "Could not read the active sketch's name."
        )

    @staticmethod
    def _enumerate_sketch_dim_names(model, sketch_name: str) -> list[str]:
        """Probe Parameter("D{n}@{sketch_name}") for n=1..50 and return the
        names that resolve. SW does not expose a clean dim-enumeration via
        late binding on ISketch — this probe approach matches the existing
        feature-dimension probe pattern."""
        found: list[str] = []
        for n in range(1, 51):
            candidate = f"D{n}@{sketch_name}"
            try:
                param = model.Parameter(candidate)
            except Exception:
                param = None
            if param is not None:
                found.append(candidate)
        return found

    def _active_part_or_assembly_doc(self):
        """Return the active model document (IModelDoc2) — part or assembly.

        IEquationMgr is exposed on both IPartDoc and IAssemblyDoc via
        IModelDoc2.GetEquationMgr. Some callers (e.g. CSWA Tool Block) need
        the part path; others (e.g. Chain Link assembly) need the assembly.
        """
        return self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))

    @staticmethod
    def _get_equation_manager(model):
        """Get IEquationMgr from the active document.

        In this binding `IModelDoc2.GetEquationMgr` is exposed as a
        property — attribute access (no parens) returns the dispatch
        pointer directly. The method-call form `model.GetEquationMgr()`
        raises "Member not found" because COM IDispatch reads
        zero-arg properties as properties, not methods. Verified
        empirically against SW 2026.

        Note: do NOT pass through `_call()` here — pywin32's CDispatch
        objects are callable (they have __call__ for COM dispatching),
        and `_call` would invoke them as methods, which is exactly the
        failing path.
        """
        try:
            eq_mgr = model.GetEquationMgr
        except Exception as e:
            raise SolidWorksError(
                f"Could not access IEquationMgr on the active document: {e}"
            ) from e
        if eq_mgr is None:
            raise SolidWorksError(
                "model.GetEquationMgr returned None."
            )
        return eq_mgr

    @staticmethod
    def _find_global_variable(eq_mgr, name: str):
        """Scan the equation table for one whose LHS matches `name`.
        Returns (index, units) where units is one of "mm"/"deg"/"raw" inferred
        from the RHS suffix; or (None, None) if not found.

        Note: in this binding GetCount is a property (attribute access,
        no parens) — same as GetEquationMgr. Calling it as a method
        raises "Member not found".
        """
        try:
            count = int(eq_mgr.GetCount)
        except Exception:
            count = 0
        for i in range(count):
            try:
                eq_str = eq_mgr.Equation(i)
            except Exception:
                continue
            if not isinstance(eq_str, str):
                continue
            # Equation strings look like '"A" = 81mm'. Strip the LHS quotes.
            try:
                lhs, rhs = eq_str.split("=", 1)
            except ValueError:
                continue
            lhs_name = lhs.strip().strip('"').strip()
            if lhs_name != name:
                continue
            rhs = rhs.strip()
            if rhs.endswith("mm"):
                units = "mm"
            elif rhs.endswith("deg"):
                units = "deg"
            else:
                units = "raw"
            return i, units
        return None, None

    def set_component_suppression(
        self,
        component_name: str,
        suppressed: bool | None = None,
        config_scope: str = "this",
        config_names: list[str] | None = None,
        state: str | None = None,
    ) -> Component:
        """Set a component's state (suppressed / resolved / lightweight) across
        one or more configurations.

        Args:
            component_name: SW instance name from get_active_assembly_info.
            state: "suppressed" | "resolved" | "lightweight" (preferred).
            suppressed: Legacy bool alias for state. Pass `True` (=suppressed)
                or `False` (=resolved). Cannot be combined with `state`.
            config_scope: "this" (active config only — fast),
                          "all" (all configs — switches to each, applies, restores),
                          "specific" (use config_names list).
            config_names: List of configuration names; required when scope="specific".

        Implementation note: per-config and lightweight cannot be applied via
        SW's typed `SetSuppression2`/`SetComponentState` calls in this binding
        (both return success but no actual state change). The reliable path is
        to switch active config via `ShowConfiguration2`, apply
        `IComponent2.SetSuppression(state_int)`, and restore the original
        config. Trade-off: a rebuild per touched config. Acceptable for the
        2-5-config trim-variant workflow that's the v1 wedge.
        """
        target_state = _resolve_component_state(suppressed, state)
        if config_scope not in ("this", "all", "specific"):
            raise ValueError(
                f"config_scope must be 'this', 'all', or 'specific' — got {config_scope!r}"
            )
        if config_scope == "specific" and not config_names:
            raise ValueError(
                "config_scope='specific' requires a non-empty config_names list."
            )

        state_int = {
            "suppressed": _SW_COMP_STATE_SUPPRESSED,
            "lightweight": _SW_COMP_STATE_LIGHTWEIGHT,
            "resolved": _SW_COMP_STATE_RESOLVED,
        }[target_state]

        model = self._active_assembly()

        # Resolve which configurations to touch.
        if config_scope == "this":
            configs_to_set: list[str] = [self._active_config_name(model)]
        elif config_scope == "all":
            configs_to_set = self._configuration_names(model)
        else:  # "specific"
            available = set(self._configuration_names(model))
            missing = [n for n in config_names if n not in available]
            if missing:
                raise ValueError(
                    f"Unknown configuration(s): {missing}. "
                    f"Available: {sorted(available)}"
                )
            configs_to_set = list(config_names)

        original_active = self._active_config_name(model)

        try:
            for cfg_name in configs_to_set:
                if cfg_name and cfg_name != self._active_config_name(model):
                    model.ShowConfiguration2(cfg_name)
                # Re-find component AFTER the config switch — the IComponent2
                # handle is config-bound and stale handles silently no-op.
                component = self._find_component(model, component_name)
                if component is None:
                    raise ValueError(
                        f"Component {component_name!r} not found in "
                        f"configuration {cfg_name!r}"
                    )
                try:
                    component.SetSuppression(state_int)
                except Exception as e:
                    raise SolidWorksError(
                        f"Could not change suppression of component "
                        f"{component_name!r} in configuration "
                        f"{cfg_name!r}: {e}"
                    ) from e
        finally:
            # Restore the originally-active config so the user doesn't see an
            # unexpected switch in the viewport.
            if original_active and original_active != self._active_config_name(model):
                try:
                    model.ShowConfiguration2(original_active)
                except Exception:
                    pass

        # Derive `suppressed` from the canonical `state` for consistency.
        # SW's IsSuppressed is binary (returns True for both lightweight and
        # truly-suppressed in some versions), so the dataclass reflects intent.
        component = self._find_component(model, component_name)
        return Component(
            name=component_name,
            path=self._component_path(component) if component else "",
            suppressed=(target_state == "suppressed"),
            state=target_state,
            fixed=self._component_is_fixed(component),
        )

    def set_components_suppression(
        self,
        component_names: list[str],
        state: str = "suppressed",
        config_scope: str = "this",
        config_names: list[str] | None = None,
    ) -> list[Component]:
        """Apply the same suppression state to multiple components in one pass.

        Optimization over calling `set_component_suppression` N times: the
        config-switch loop runs once per affected configuration, not once per
        (component × config) pair. For 10 components × 3 configs that's
        3 rebuilds instead of 30.

        Args, behavior, and binding caveats match `set_component_suppression`.
        Validates all component names up-front so a mid-list failure doesn't
        leave the assembly in a partially-applied state.
        """
        if not component_names:
            raise ValueError("component_names must not be empty")
        if state not in _VALID_COMPONENT_STATES:
            raise ValueError(
                f"state must be one of {_VALID_COMPONENT_STATES}; got {state!r}"
            )
        if config_scope not in ("this", "all", "specific"):
            raise ValueError(
                f"config_scope must be 'this', 'all', or 'specific' — got {config_scope!r}"
            )
        if config_scope == "specific" and not config_names:
            raise ValueError(
                "config_scope='specific' requires a non-empty config_names list."
            )

        state_int = {
            "suppressed": _SW_COMP_STATE_SUPPRESSED,
            "lightweight": _SW_COMP_STATE_LIGHTWEIGHT,
            "resolved": _SW_COMP_STATE_RESOLVED,
        }[state]

        model = self._active_assembly()

        # Validate all components exist (in any one config) up-front.
        existing = {
            comp.name: comp for comp in self._iter_components(model)
        }
        missing = [n for n in component_names if n not in existing]
        if missing:
            raise ValueError(
                f"Components not found in active assembly: {missing}"
            )

        # Resolve which configs to touch.
        if config_scope == "this":
            configs_to_set: list[str] = [self._active_config_name(model)]
        elif config_scope == "all":
            configs_to_set = self._configuration_names(model)
        else:  # "specific"
            available = set(self._configuration_names(model))
            unknown = [n for n in config_names if n not in available]
            if unknown:
                raise ValueError(
                    f"Unknown configuration(s): {unknown}. "
                    f"Available: {sorted(available)}"
                )
            configs_to_set = list(config_names)

        original_active = self._active_config_name(model)

        try:
            for cfg_name in configs_to_set:
                if cfg_name and cfg_name != self._active_config_name(model):
                    model.ShowConfiguration2(cfg_name)
                # Re-find each component AFTER the config switch — handles are
                # config-bound and stale references silently no-op.
                for name in component_names:
                    comp = self._find_component(model, name)
                    if comp is None:
                        # Could legitimately not exist in this config if the
                        # component was suppressed in this config previously —
                        # tolerate and continue.
                        continue
                    try:
                        comp.SetSuppression(state_int)
                    except Exception as e:
                        raise SolidWorksError(
                            f"Could not change suppression of component "
                            f"{name!r} in configuration {cfg_name!r}: {e}"
                        ) from e
        finally:
            if original_active and original_active != self._active_config_name(model):
                try:
                    model.ShowConfiguration2(original_active)
                except Exception:
                    pass

        # Build the result list reading back the final state.
        results: list[Component] = []
        for name in component_names:
            comp = self._find_component(model, name)
            results.append(Component(
                name=name,
                path=self._component_path(comp) if comp else "",
                suppressed=(state == "suppressed"),
                state=state,
                fixed=self._component_is_fixed(comp),
            ))
        return results

    def set_mate_suppression(self, mate_name: str, suppressed: bool) -> Mate:
        """Suppress or resume a single mate by name.

        Primary use case: restoring mates that SW auto-suppressed when their
        target component was suppressed, but failed to auto-restore when the
        component was resumed. Get the orphaned-mate names from
        `get_active_assembly_info().mates` (look for `suppressed=True`).

        Implementation: finds the mate-typed feature in the FeatureManager
        tree by name and calls `IFeature.SetSuppression(action)` where
        action is from swFeatureSuppressionAction_e — 0 to suppress,
        1 to unsuppress.
        """
        model = self._active_assembly()
        # Find the feature with this name and a Mate-prefixed type.
        target_feat = None
        target_type = None
        for com_feat in self._iter_features(model):
            try:
                feat_type = _call(com_feat.GetTypeName2)
                feat_name = com_feat.Name
                if callable(feat_name):
                    feat_name = feat_name()
            except Exception:
                continue
            if (
                isinstance(feat_type, str)
                and feat_type.startswith("Mate")
                and feat_type != "MateGroup"
                and str(feat_name) == mate_name
            ):
                target_feat = com_feat
                target_type = feat_type
                break
        if target_feat is None:
            raise ValueError(
                f"Mate {mate_name!r} not found in the active assembly"
            )

        # swFeatureSuppressionAction_e: 0 = swSuppressFeature, 1 = swUnSuppressFeature.
        action = 0 if suppressed else 1
        try:
            target_feat.SetSuppression(action)
        except Exception as e:
            raise SolidWorksError(
                f"Could not change suppression of mate {mate_name!r}: {e}"
            ) from e

        # Read back the actual state after the call.
        try:
            actual_suppressed = bool(_call(target_feat.IsSuppressed))
        except Exception:
            actual_suppressed = bool(suppressed)
        return Mate(
            name=mate_name,
            type=_normalize_mate_type(target_type or ""),
            components=("?", "?"),
            distance_mm=None,
            suppressed=actual_suppressed,
        )

    def add_mate_by_face_position(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
        mate_type: str = "coincident",
        distance_mm: float = 0.0,
        align: str = "ANTIALIGNED",
    ) -> Mate:
        """Convenience wrapper: mate two components by named face positions.

        Resolves "top"/"bottom"/"left"/"right"/"front"/"back" to actual IFace
        handles by walking each component's body and finding the face with
        matching outward normal direction (in the component's LOCAL frame).
        Then selects both faces via Select4 InvokeTypes and calls AddMate3.

        Args:
            component1_name, component2_name: SW instance names from
                get_active_assembly_info.
            face1_position, face2_position: One of "top", "bottom", "left",
                "right", "front", "back" — interpreted in each component's
                local coordinate frame (not world). For un-rotated components
                this matches viewport intuition.
            mate_type: "coincident" or "distance".
            distance_mm: Required for "distance" mates; ignored otherwise.
            align: "ALIGNED" or "ANTIALIGNED". Default "ANTIALIGNED" because
                that's the typical intent for face-to-face stacking
                (parts touch, normals oppose).

        Caveat: face-position resolution uses the component's part-local
        coordinate frame. If the component is rotated in the assembly, "top"
        means "+Y in the part frame" — which may not be world-up. For
        simple box parts inserted at default orientation this matches
        viewport intuition.
        """
        # Validate inputs
        for fp in (face1_position, face2_position):
            if fp not in _VALID_FACE_POSITIONS:
                raise ValueError(
                    f"face_position must be one of {_VALID_FACE_POSITIONS}; got {fp!r}"
                )
        if mate_type not in ("coincident", "distance"):
            raise ValueError(
                f"mate_type must be 'coincident' or 'distance'; got {mate_type!r}"
            )
        if align not in ("ALIGNED", "ANTIALIGNED"):
            raise ValueError(
                f"align must be 'ALIGNED' or 'ANTIALIGNED'; got {align!r}"
            )

        model = self._active_assembly()
        self._ensure_sw_typelib()

        # Find each component, resolve face by position
        comp1 = self._find_component(model, component1_name)
        if comp1 is None:
            raise ValueError(f"Component {component1_name!r} not found")
        comp2 = self._find_component(model, component2_name)
        if comp2 is None:
            raise ValueError(f"Component {component2_name!r} not found")

        face1, diag1 = self._face_at_position(comp1, face1_position)
        face2, diag2 = self._face_at_position(comp2, face2_position)
        if face1 is None:
            raise SolidWorksError(
                f"Could not find {face1_position!r} face on "
                f"{component1_name!r}: {diag1}"
            )
        if face2 is None:
            raise SolidWorksError(
                f"Could not find {face2_position!r} face on "
                f"{component2_name!r}: {diag2}"
            )

        # Select both faces via Select4 InvokeTypes (same path used for the
        # face-level mate work in Milestone 1).
        SELECT4_DISPID = 65556
        SELECT4_RET = (11, 0)
        SELECT4_ARGS = ((11, 1), (9, 1))

        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        ok1 = bool(face1._oleobj_.InvokeTypes(
            SELECT4_DISPID, 0, 1, SELECT4_RET, SELECT4_ARGS, False, None
        ))
        ok2 = bool(face2._oleobj_.InvokeTypes(
            SELECT4_DISPID, 0, 1, SELECT4_RET, SELECT4_ARGS, True, None
        ))
        if not ok1 or not ok2:
            raise SolidWorksError(
                f"Face selection failed for "
                f"{component1_name}/{face1_position} or {component2_name}/{face2_position}."
            )

        # Build mate type / align ints
        mate_type_int = (
            _SW_MATE_COINCIDENT if mate_type == "coincident" else _SW_MATE_DISTANCE
        )
        align_int = (
            _SW_MATE_ALIGN_ALIGNED if align == "ALIGNED" else _SW_MATE_ALIGN_ANTIALIGNED
        )
        distance_m = (
            distance_mm * _M_PER_MM if mate_type == "distance" else 0.0
        )

        # Call AddMate3 via InvokeTypes (same as _add_mate)
        result = model._oleobj_.InvokeTypes(
            _DISPID_ADD_MATE3, 1, 1, _ADD_MATE3_RET, _ADD_MATE3_ARGS,
            mate_type_int, align_int, False,
            distance_m, distance_m, distance_m,
            1.0, 1.0,
            0.0, 0.0, 0.0,
            False, 0,
        )
        if isinstance(result, tuple):
            mate_obj, err_status = result[0], (result[1] if len(result) > 1 else 0)
        else:
            mate_obj, err_status = result, 0
        if mate_obj is None:
            raise SolidWorksError(
                f"Could not create mate (errorStatus={err_status}). The face "
                f"pair {face1_position}-{face2_position} may not be "
                "geometrically valid for this mate type."
            )

        # Read the new mate's name from the FeatureManager tree (last mate)
        mate_label = mate_type
        try:
            mates_after = list(self._iter_mates(model))
            if mates_after:
                mate_name = mates_after[-1].name
            else:
                mate_name = mate_label
        except Exception:
            mate_name = mate_label

        return Mate(
            name=mate_name,
            type=mate_label,
            components=(component1_name, component2_name),
            distance_mm=distance_mm if mate_type == "distance" else None,
            suppressed=False,
        )

    def stack_components(
        self,
        component1_name: str,
        face1_position: str,
        component2_name: str,
        face2_position: str,
    ) -> list[Mate]:
        """Fully constrain two components in a stacked arrangement.

        A single face-pair mate locks one axis. To get the natural
        "stack A on B" intent (touching faces AND aligned in the other
        two axes), three mates are needed. This method does that:

        1. Touching: face1_position ↔ face2_position, coincident antialigned.
        2. Align perpendicular axis A: same-named face on each component,
           coincident aligned.
        3. Align perpendicular axis B: same-named face on each component,
           coincident aligned.

        Args:
            component1_name, face1_position, component2_name, face2_position:
                Same as add_mate_by_face_position. The two face_positions
                MUST be on opposite ends of the same axis (e.g., "top" +
                "bottom"); same-axis-same-direction or different-axis pairs
                raise ValueError.

        Returns the list of three Mates in creation order: [touching,
        perp_axis_A, perp_axis_B].
        """
        _validate_stack_face_pair(face1_position, face2_position)
        stack_axis = _FACE_POSITIONS[face1_position][0]
        perpendicular_axes = [a for a in ("X", "Y", "Z") if a != stack_axis]
        mates: list[Mate] = []
        # Mate 1: the touching faces, antialigned so the parts physically touch.
        mates.append(
            self.add_mate_by_face_position(
                component1_name, face1_position,
                component2_name, face2_position,
                mate_type="coincident", align="ANTIALIGNED",
            )
        )
        # Mates 2 & 3: align same-named perpendicular faces. Using the
        # negative-direction face on each axis is arbitrary but consistent;
        # alignment is what matters, the side picked doesn't affect the result.
        for axis in perpendicular_axes:
            face_name = _AXIS_FACES[axis][0]  # negative-direction face
            mates.append(
                self.add_mate_by_face_position(
                    component1_name, face_name,
                    component2_name, face_name,
                    mate_type="coincident", align="ALIGNED",
                )
            )
        return mates

    def create_configuration(
        self, name: str, parent: str = "", description: str = ""
    ) -> str:
        if not name:
            raise ValueError("Configuration name must not be empty")
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        cfg_mgr = model.ConfigurationManager
        # AddConfiguration2(name, comment, alternateName, options, parentName,
        #                   description, colorRef). The 7th arg (colorRef) is
        # required by this binding even though some SW API docs omit it. 0 = no
        # configuration color override.
        new_cfg = cfg_mgr.AddConfiguration2(name, "", "", 0, parent, description, 0)
        if new_cfg is None:
            # Could be that the config already exists — check.
            existing = self._configuration_names(model)
            if name in existing:
                return name
            raise SolidWorksError(
                f"Could not create configuration {name!r}; cause unknown."
            )
        return name

    def delete_configuration(self, name: str) -> str:
        """Delete a configuration by name.

        Calls `IModelDoc2.DeleteConfiguration2(name)`. Validates up-front that:
        - The configuration exists.
        - It is NOT the active configuration (SW would refuse; we raise a
          clear error before the call).
        - It is NOT the last remaining configuration in the document.

        Args:
            name: The configuration to delete.

        Returns the deleted configuration's name on success.
        """
        if not name:
            raise ValueError("Configuration name must not be empty")
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        existing = self._configuration_names(model)
        if name not in existing:
            raise ValueError(
                f"Configuration {name!r} does not exist. Available: {sorted(existing)}"
            )
        active = self._active_config_name(model)
        if name == active:
            raise SolidWorksError(
                f"Cannot delete the active configuration {name!r}. "
                "Activate a different configuration first via activate_configuration()."
            )
        if len(existing) <= 1:
            raise SolidWorksError(
                "Cannot delete the only configuration in the document."
            )
        try:
            ok = bool(model.DeleteConfiguration2(name))
        except Exception as e:
            raise SolidWorksError(
                f"DeleteConfiguration2 failed for {name!r}: {e}"
            ) from e
        # Verify deletion happened by re-reading the configurations list,
        # since the bool return is sometimes unreliable in this binding (we
        # observed this pattern on ShowConfiguration2 in earlier work).
        after = self._configuration_names(model)
        if name in after:
            raise SolidWorksError(
                f"Configuration {name!r} was not deleted (DeleteConfiguration2 "
                f"returned {ok}, but the config is still present)."
            )
        return name

    def save_active_document(self) -> dict:
        """Save the currently active document (part, assembly, or drawing).

        Calls IModelDoc2.Save3(Options=swSaveAsOptions_Silent, Errors, Warnings)
        with silent option (no UI dialogs). Returns a result dict including
        the document title, file path, error/warning counts.

        Caveat: if the active document has never been saved (no path on
        disk), Save3 fails because there's no target filename. The caller
        must use SW's File → Save As manually first to set a filename.
        We detect that case and raise a clear error.
        """
        self._connect()
        model = self._sw.ActiveDoc
        if model is None:
            raise SolidWorksError("No active document to save.")
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        path = ""
        try:
            path = str(_call(model.GetPathName) or "")
        except Exception:
            pass
        if not path:
            raise SolidWorksError(
                f"Active document {title!r} has never been saved. "
                "In SolidWorks, use File -> Save As to set a filename, "
                "then call save_active_document again."
            )

        # Save3(Options, Errors, Warnings): Options is IN int, Errors and
        # Warnings are BYREF OUT ints. Late binding's `model.Save3(1, 0, 0)`
        # fails with "Type mismatch at param 2" because pywin32 can't
        # marshal the BYREF outs from a positional 0. Use the
        # _oleobj_.InvokeTypes bypass with explicit argTypes (same pattern
        # used for AddMate3's BYREF errorStatus param).
        self._ensure_sw_typelib()
        SAVE3_DISPID = 66297
        SAVE3_RET = (11, 0)  # VT_BOOL
        # argTypes from typelib: (3,1)=I4 IN, (16387,3)=BYREF I4 OUT × 2.
        SAVE3_ARGS = ((3, 1), (16387, 3), (16387, 3))
        try:
            result = model._oleobj_.InvokeTypes(
                SAVE3_DISPID, 1, 1, SAVE3_RET, SAVE3_ARGS,
                1,    # Options = swSaveAsOptions_Silent
                0,    # Errors placeholder (BYREF OUT)
                0,    # Warnings placeholder (BYREF OUT)
            )
        except Exception as e:
            raise SolidWorksError(
                f"Could not save document {title!r}: {e}"
            ) from e

        # InvokeTypes returns (retval, *out_params) for BYREF outs.
        if isinstance(result, tuple):
            ok = bool(result[0])
            errors = int(result[1]) if len(result) > 1 else 0
            warnings_n = int(result[2]) if len(result) > 2 else 0
        else:
            ok = bool(result)
            errors = 0
            warnings_n = 0

        if not ok and errors:
            raise SolidWorksError(
                f"Could not save document {title!r} (errors_bitmask={errors}). "
                "Common causes: 1=invalid external references, "
                "8=needs rebuild before saving, 32=read-only file."
            )

        return {
            "name": title,
            "path": path,
            "saved": ok,
            "errors": errors,
            "warnings": warnings_n,
        }

    def save_as(self, path: str) -> dict:
        """Save the active document to an explicit file path.

        Unlike save_active_document (which only works on docs that already
        have a filename), save_as accepts a fresh, never-saved doc and
        sets its filename in one call. Subsequent save_active_document
        calls then save back to this same path.

        Calls IModelDocExtension.SaveAs with swSaveAsOptions_Silent, through
        InvokeTypes for its BYREF Errors/Warnings (as Save3).

        Args:
            path: Absolute file path including extension. SW infers doc
                type from the extension (.SLDPRT for parts, .SLDASM for
                assemblies, .SLDDRW for drawings).

        Returns the same dict shape as save_active_document.

        Raises:
            ValueError if path is empty.
            SolidWorksError if no active doc, or if SaveAs returns False
            (typically: wrong extension, unwritable folder, file in use).
        """
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        self._connect()
        model = self._sw.ActiveDoc
        if model is None:
            raise SolidWorksError("No active document to save as.")
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        if path.lower().endswith((*_IMPORT_EXTENSIONS, ".stl", ".3mf")):
            # SolidWorks writes a valid-looking file with no geometry in it.
            try:
                empty = int(_call(model.GetType)) == _SW_DOC_PART and not model.GetBodies2(-1, False)
            except Exception:  # noqa: BLE001 - can't tell: let the save run
                empty = False
            if empty:
                raise SolidWorksError(f"{title!r} has no bodies; {path!r} would be empty. Not saved.")
            self._select_nothing(model)
        # A missing output folder is created, not an error — and removed again
        # if the save then fails (a failed save must not leave empty folders).
        created = _ensure_parent_dir(path)

        # Silent: IModelDoc2.SaveAs(Name) opens SolidWorks' own Save As window for
        # an imported part and waits for a click that never comes (live).
        errors = warnings = 0
        try:
            with self._whole_periodic_faces(path):
                result = model.Extension._oleobj_.InvokeTypes(
                    _DISPID_EXTENSION_SAVE_AS, 0, 1, (11, 0),
                    ((8, 1), (3, 1), (3, 1), (9, 1), (16387, 3), (16387, 3)),
                    path, 0, _SW_SAVE_AS_SILENT, None, 0, 0)
            ok = bool(result[0])
            errors, warnings = int(result[1] or 0), int(result[2] or 0)
        except Exception as e:
            _remove_created_dirs(created)
            raise SolidWorksError(
                f"Could not save {title!r} to {path!r}: {e}"
            ) from e

        if not ok:
            _remove_created_dirs(created)
            raise SolidWorksError(
                f"Could not save {title!r} to {path!r} (error {errors}). Check: the extension "
                "matches the doc type (.SLDPRT/.SLDASM/.SLDDRW), the "
                "folder is writable, and the file isn't open elsewhere."
            )

        return {
            "name": (_call(model.GetTitle) or title).rstrip("* "),
            "path": path,
            "saved": True,
            "errors": errors,
            "warnings": warnings,
            "created_dirs": created,
        }

    def _activate_doc(self, title: str) -> None:
        """Bring an open document to the front. The caller re-reads ActiveDoc.

        ActivateDoc3 has a BYREF Errors argument: a plain late-bound call raises
        "Type mismatch", so it needs InvokeTypes."""
        try:
            self._sw._oleobj_.InvokeTypes(
                306, 0, 1, (9, 0),
                ((8, 1), (11, 1), (3, 1), (16387, 3)),
                title,
                False,   # UseUserPreferences
                1,       # Option: swDontRebuildActiveDoc
                0,       # Errors placeholder (BYREF OUT)
            )
        except Exception:  # noqa: BLE001 — not open under this title
            pass

    def open_document(self, path: str) -> dict:
        """Open an existing SolidWorks document by absolute path.

        Calls ISldWorks.OpenDoc6(FileName, Type, Options, Configuration,
        ByRef Errors, ByRef Warnings) — the modern Open variant. SW 2026
        verified the OpenDoc (2-arg) typelib slot is still listed but
        invokes return DISP_E_MEMBERNOTFOUND; OpenDoc6 (DISPID 167) is
        the supported path. The BYREF outs require InvokeTypes ceremony,
        same pattern as Save3 (which has BYREF Errors/Warnings too).

        Doc type is inferred from the file extension:
            .SLDPRT → part      (swDocPART = 1)
            .SLDASM → assembly  (swDocASSEMBLY = 2)
            .SLDDRW → drawing   (swDocDRAWING = 3)

        SW auto-activates the newly opened document; the returned
        IModelDoc2 should be the same one ActiveDoc reports immediately
        after this call. We trust SW on that — no extra activation.

        Args:
            path: Absolute file path including extension.

        Returns:
            {"name": str (document title with trailing '*' stripped),
             "path": str (the input path),
             "type": "part" | "assembly" | "drawing",
             "opened": bool (True if SW returned a non-null doc),
             "errors": int (swFileLoadError_e bitmask, 0 == clean),
             "warnings": int (swFileLoadWarning_e bitmask, 0 == clean)}

        Raises:
            ValueError if path is empty.
            SolidWorksError if the file doesn't exist, the extension is
            unsupported, or OpenDoc6 fails / returns null.

        Caveats:
            - SW 2026: OpenDoc (the 2-arg variant) returns
              "Member not found" via late-binding even though
              GetIDsOfNames("OpenDoc") resolves to DISPID 2.
              insert_component's pre-open fallback now routes through
              this OpenDoc6 path for exactly that reason.
            - If a doc with the same filename is already open in SW,
              SW activates the existing one rather than re-opening.
              That's the SW default behavior — we don't override it.
        """
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        lower = path.lower()
        if lower.endswith(".sldprt"):
            sw_doc_type = _SW_DOC_PART
            type_str = "part"
        elif lower.endswith(".sldasm"):
            sw_doc_type = _SW_DOC_ASSEMBLY
            type_str = "assembly"
        elif lower.endswith(".slddrw"):
            sw_doc_type = _SW_DOC_DRAWING
            type_str = "drawing"
        elif lower.endswith(_IMPORT_EXTENSIONS):
            return self._import_document(path)
        else:
            raise SolidWorksError(
                f"Unsupported extension in {path!r}. Use .SLDPRT, .SLDASM, .SLDDRW, "
                f"or a neutral file ({', '.join(_IMPORT_EXTENSIONS)})."
            )
        # Pre-flight: SW's own error if the file is missing is a generic
        # COM HRESULT — a clean Python-level FileNotFoundError is much
        # easier for the agent to act on.
        if not os.path.isfile(path):
            raise SolidWorksError(
                (f"File not found: {path!r}. Check the absolute path; known "
                 "folders may be redirected.")
            )
        self._connect()

        # OpenDoc6 — DISPID 167 in the SW 2026 typelib (confirmed via
        # GetIDsOfNames on a live connection). argTypes from the
        # typelib: BSTR IN, I4 IN, I4 IN, BSTR IN, BYREF I4 OUT × 2.
        # Return: VT_DISPATCH (IModelDoc2).
        OPENDOC6_DISPID = 167
        OPENDOC6_RET = (9, 0)  # VT_DISPATCH
        OPENDOC6_ARGS = (
            (8, 1),       # FileName (BSTR IN)
            (3, 1),       # Type (I4 IN)
            (3, 1),       # Options (I4 IN)
            (8, 1),       # Configuration (BSTR IN)
            (16387, 3),   # Errors (BYREF I4 OUT)
            (16387, 3),   # Warnings (BYREF I4 OUT)
        )
        try:
            result = self._sw._oleobj_.InvokeTypes(
                OPENDOC6_DISPID, 0, 1, OPENDOC6_RET, OPENDOC6_ARGS,
                path,
                sw_doc_type,
                1,           # Options: swOpenDocOptions_Silent. Without it a
                             #   warning (low memory, rebuild) opens a window
                             #   and the call never returns (live).
                "",          # Configuration — empty = active config.
                0,           # Errors placeholder (BYREF OUT)
                0,           # Warnings placeholder (BYREF OUT)
            )
        except Exception as e:
            raise SolidWorksError(
                f"Could not open {path!r}: {e}"
            ) from e

        # InvokeTypes returns (retval, *out_params) for BYREF outs.
        if isinstance(result, tuple):
            doc = result[0]
            errors_val = int(result[1]) if len(result) > 1 and result[1] is not None else 0
            warnings_val = int(result[2]) if len(result) > 2 and result[2] is not None else 0
        else:
            doc = result
            errors_val = 0
            warnings_val = 0

        if doc is None:
            raise SolidWorksError(
                (f"SW returned null when opening {path!r} "
                    f"(errors={errors_val}, warnings={warnings_val}). "
                    "Common causes: corrupt file, file from a newer "
                    "SW version, or doc type doesn't match the extension.")
            )

        # InvokeTypes returns a raw PyIDispatch — no high-level attribute
        # access (`doc.GetTitle` fails with "no attribute"). SW auto-
        # activates the just-opened doc, so ActiveDoc returns the same
        # IModelDoc2 already wrapped for late-binding attribute access.
        active = self._sw.ActiveDoc
        if active is None:
            raise SolidWorksError(
                (f"OpenDoc6 succeeded on {path!r} but SW reports no "
                    "active document. SW state anomaly.")
            )

        def _clean_title(model) -> str:
            t = (_call(model.GetTitle) or "").rstrip()
            return t[:-1].rstrip() if t.endswith("*") else t

        # OpenDoc6 on an ALREADY-open file returns the existing doc without
        # activating its window — every later "active doc" call then hits
        # whatever was in front. Activate by the opened file's title so
        # open == active, always. (ActivateDoc3 takes the window title,
        # which for an open doc is the filename without directory.)
        opened_title = os.path.basename(path)
        active_title = _clean_title(active)
        if active_title.lower() not in (
            opened_title.lower(),
            os.path.splitext(opened_title)[0].lower(),
        ):
            stem = os.path.splitext(opened_title)[0]
            for candidate in (opened_title, stem):
                self._activate_doc(candidate)
                active = self._sw.ActiveDoc
                if active is not None and _clean_title(active).lower() in (
                    opened_title.lower(), stem.lower(),
                ):
                    break
            else:
                raise SolidWorksError(
                    f"{opened_title!r} is open, but SolidWorks kept "
                    f"{active_title!r} in front. Click its window in SolidWorks "
                    "before changing anything."
                )

        title = _clean_title(active)
        return {
            "name": title,
            "path": path,
            "type": type_str,
            "opened": True,
            "errors": errors_val,
            "warnings": warnings_val,
        }

    def is_document_open(self, path: str) -> bool:
        """True when SW already holds `path` in memory — its own window OR
        loaded as a component of an open assembly (in-context edits live
        there too).

        The folder walkers (batch lane, part index) call this BEFORE
        open_document: OpenDoc6 on an open file re-activates the designer's
        doc (maybe dirty), and their force-close would then QuitDoc it —
        silent loss of unsaved work. They only close what they opened.

        Primary: ISldWorks.GetOpenDocumentByName(full path) → IModelDoc2 or
        None (one BSTR arg — same late-binding shape as CloseDoc(title)).
        Backstop: walk ISldWorks.GetDocuments and compare each GetPathName
        with Windows path semantics (catches a path spelled differently from
        SW's own). Raises when the primary read failed AND the backstop could
        not see every open doc (it failed, or some GetPathName did) — the
        state is unknown, so the caller reports the file and never opens it
        (fail closed).

        Live-verified on SW 2026 (late-bound, 2026-09-24): primary finds an
        open part by exact and variant spelling, None for other/closed paths.
        Not yet host-checked: a part loaded only as an assembly component.
        """
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        self._connect()
        failures: list[str] = []
        primary_failed = False
        try:
            if self._sw.GetOpenDocumentByName(path) is not None:
                return True
        except Exception as e:
            primary_failed = True
            failures.append(str(e))
        try:
            docs = _call(self._sw.GetDocuments)
        except Exception as e:
            failures.append(str(e))
            docs = None
            backstop_blind = True
        else:
            backstop_blind = False
        if docs is not None and not isinstance(docs, (list, tuple)):
            docs = (docs,)
        for doc in docs or ():
            try:
                open_path = str(_call(doc.GetPathName) or "")
            except Exception as e:
                # An open doc we can't name might BE `path` — only a clean
                # primary "not open" makes that harmless.
                backstop_blind = True
                failures.append(str(e))
                continue
            if _same_doc_path(open_path, path):
                return True
        if primary_failed and backstop_blind:
            raise SolidWorksError(
                f"Could not check whether {path!r} is already open in "
                "SolidWorks — not opened (reported): "
                + "; ".join(failures)
            )
        return False

    # --- Document lifecycle: create new docs, undo ---

    def _new_document(self, template_pref: int, legacy_attr: str) -> object:
        """Open+activate a new doc. Primary: NewDocument(default
        template). Fallback: the parameterless legacy NewPart/
        NewAssembly when no default template is configured (common on
        fresh installs). Returns the new IModelDoc2 or raises."""
        self._connect()
        try:
            tmpl = self._sw.GetUserPreferenceStringValue(template_pref)
        except Exception:
            tmpl = ""
        model = None
        if tmpl:
            try:
                model = self._sw.NewDocument(tmpl, 0, 0, 0)
            except Exception:
                model = None
        if model is None:
            try:
                model = _call(getattr(self._sw, legacy_attr))
            except Exception as e:
                raise SolidWorksError(
                    ("Could not create the new document — configure a "
                        "default template in SW (Tools > Options > File "
                        "Locations).")
                ) from e
        if model is None:
            raise SolidWorksError(
                "SW returned no document for the new file."
            )
        return model

    def close_active_document(self, force: bool = False) -> dict:
        """Close the active document.

        Default (`force=False`) raises if the document has unsaved
        changes — caller is expected to save first. `force=True`
        discards changes silently via ISldWorks.QuitDoc (the canonical
        SW method for "close without saving" — it's how SW closes docs
        on Quit when the user clicks "Don't save").

        Implementation notes:
            - Dirty check: IModelDoc2.GetSaveFlag (a PROPERTY, not a
              method — accessed without parens via pywin32 late binding).
            - Clean close: ISldWorks.CloseDoc(title) — single BSTR arg,
              void return, works under late binding (no DISPID ceremony
              needed; verified by scripts/diag_close_doc.py).
            - Force close: ISldWorks.QuitDoc(title) — silent discard.
              We tried IModelDoc2.SetSaveFlag(False) first as the "clear
              dirty bit then CloseDoc" path; that method only SETS the
              flag (no bool arg accepted) so QuitDoc is the right call.
            - Title handling: strips trailing '*' that SW appends to
              dirty docs (matches the Save3 impl above).
        """
        self._connect()
        model = self._sw.ActiveDoc
        if model is None:
            raise SolidWorksError(
                "No active document to close."
            )
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        # GetSaveFlag exposed as a property under late binding.
        save_flag_attr = model.GetSaveFlag
        if callable(save_flag_attr):
            save_flag_attr = save_flag_attr()
        was_modified = bool(save_flag_attr)
        if was_modified and not force:
            raise SolidWorksError(
                (f"Active document {title!r} has unsaved changes. Call "
                    "save_active_document first or pass force=True to discard.")
            )
        try:
            if was_modified:
                # force=True path — silent discard.
                self._sw.QuitDoc(title)
            else:
                self._sw.CloseDoc(title)
        except Exception as e:
            raise SolidWorksError(
                f"Could not close {title!r}: {e}"
            ) from e
        return {"closed": True, "name": title, "was_modified": was_modified}

    def new_part(self) -> dict:
        """Create + activate a new, empty part (SW NewDocument, part
        template; legacy NewPart fallback)."""
        model = self._new_document(
            _SW_PREF_DEFAULT_TEMPLATE_PART, "NewPart"
        )
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        return {"name": title, "type": "part", "created": True}

    def new_assembly(self) -> dict:
        """Create + activate a new, empty assembly (SW NewDocument,
        assembly template; legacy NewAssembly fallback)."""
        model = self._new_document(
            _SW_PREF_DEFAULT_TEMPLATE_ASSEMBLY, "NewAssembly"
        )
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        return {"name": title, "type": "assembly", "created": True}

    def undo(self) -> dict:
        """Undo the last SolidWorks step via IModelDoc2.EditUndo2(1).

        Coarse by nature — see _UNDO_NOTE. EditUndo2 returns nothing (void in
        the typelib), so `undone` compares the document before and after.
        """
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        before = self._change_marks(model)
        try:
            model.EditUndo2(1)
        except Exception as e:
            raise SolidWorksError(
                f"Undo failed (EditUndo2): {e}"
            ) from e
        return {"undone": self._change_marks(model) != before, "note": _UNDO_NOTE}

    def _change_marks(self, model) -> tuple:
        """What moves when the document changes: SW's own change counter, the
        feature names, and the entities in an open sketch (all kinds: the user
        may have drawn a spline)."""
        try:
            stamp = _call(model.GetUpdateStamp)
        except Exception:
            stamp = None
        try:
            segments = len(self._raw_sketch_segments(model) or ())
        except Exception:
            segments = None
        return stamp, self._safe_feature_names(), segments

    def rollback_to_feature(self, feature_name: str) -> dict:
        """Suspend the named feature (and everything after it) from compute,
        REVERSIBLY. The 'deletion is deferred' way to undo a wrong feature —
        rollback_to_end restores it.

        Implemented with IFeature.SetSuppression2, NOT IFeatureManager.
        EditRollback: on this binding (SW 2026 — verified live with
        tools/com_probe*.py) EditRollback returns True yet leaves the rollback
        bar in place, and GetRollbackBarPosition isn't exposed to catch the
        no-op. Suppression suspends the feature the same visible way (its solid
        disappears) and is verifiable via IFeature.IsSuppressed.
        """
        model = self._active_part()
        feats = list(self._iter_features(model))
        names = [str(_call(f.Name)) for f in feats]
        if feature_name not in names:
            raise SolidWorksError(
                f"Feature {feature_name!r} not found. Features: {names}"
            )
        index = names.index(feature_name)
        target = feats[index]
        # Suspend the feature and everything after it (the rollback semantic).
        for f in feats[index:]:
            self._set_feature_suppression(f, suppress=True)
        if not self._feature_is_suppressed(target):
            raise SolidWorksError(
                (f"Could not suspend feature {feature_name!r}: "
                    f"SetSuppression2 did not mark it suppressed.")
            )
        suspended = sum(1 for f in feats[index:] if self._feature_is_suppressed(f))
        return {
            "rolled_back_to": feature_name,
            "rollback_index": index,
            "suspended_count": suspended,
            "method": "suppression",
            "ok": True,
        }

    def rollback_to_end(self) -> dict:
        """Restore every feature a prior rollback_to_feature suspended
        (IFeature.SetSuppression2 unsuppress, walked in tree order so
        dependencies resolve). Verifies none remain suppressed."""
        model = self._active_part()
        restored = 0
        for f in self._iter_features(model):
            if self._feature_is_suppressed(f):
                if self._set_feature_suppression(f, suppress=False):
                    restored += 1
        remaining = sum(
            1 for f in self._iter_features(model)
            if self._feature_is_suppressed(f)
        )
        if remaining:
            raise SolidWorksError(
                (f"Could not restore {remaining} suppressed feature(s) "
                    f"(SetSuppression2 unsuppress failed).")
            )
        return {"rolled_back_to": None, "restored_count": restored, "ok": True}

    @staticmethod
    def _feature_is_suppressed(feat) -> bool:
        """IFeature.IsSuppressed — a no-arg method, auto-invoked via _call on
        this binding (parens would fail under dynamic late binding)."""
        try:
            return bool(_call(feat.IsSuppressed))
        except Exception:
            return False

    @staticmethod
    def _set_feature_suppression(feat, suppress: bool) -> bool:
        """Suspend (suppress) or restore (unsuppress) a feature in the active
        config via IFeature.SetSuppression2(action, swThisConfiguration=1, None).

        action: swSuppressFeature=0 / swUnSuppressFeature=1. This is the
        reliable, IsSuppressed-verifiable replacement for EditRollback on this
        binding. Falls back to the deprecated 1-arg SetSuppression if
        SetSuppression2 isn't marshalled.
        """
        action = 0 if suppress else 1
        try:
            r = feat.SetSuppression2(action, 1, None)
            if callable(r):
                r = r()
            return bool(r)
        except Exception:
            try:
                r = feat.SetSuppression(action)
                if callable(r):
                    r = r()
                return bool(r)
            except Exception:
                return False

    # --- Milestone 2: sketch primitives & extrusion ---

    def create_sketch(self, plane_name: str) -> dict:
        """Start a new sketch on a named reference plane.

        Args:
            plane_name: One of "front" | "top" | "right" (lowercase English),
                or the plane's own name in the document.

        Returns the new sketch's name (e.g., "Sketch5") and the resolved
        plane name. The sketch is left in EDIT mode until `extrude_sketch`
        (or another sketch-closing operation) is called.

        Caveat: assumes a part document is active. Assemblies use a
        different sketch context (assembly sketch) which is not supported
        in this batch.
        """
        # Any name goes through: SW's SelectByID2 below is the existence check.
        resolved = plane_name
        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_mgr = model.SketchManager

        # If a sketch is currently active (e.g. user called create_sketch
        # twice in a row without an intermediate sketch-consuming feature
        # like extrude_sketch), the InsertSketch toggle below would EXIT
        # the existing sketch instead of entering a new one — yielding the
        # same Sketch name twice and silently swallowing the user's
        # intent. Detect that state and exit the prior sketch FIRST so
        # the toggle below cleanly enters a new one. This is the canonical
        # path for sweep_sketch / sweep_cut workflows where the user
        # creates two standalone sketches back-to-back.
        closed_prior = self._exit_active_sketch(sketch_mgr)

        # Select the plane via SelectByID2 (InvokeTypes path)
        ext = model.Extension
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        ok = False
        for candidate in self._plane_candidates(model, plane_name):
            ok = bool(ext._oleobj_.InvokeTypes(
                _DISPID_SELECT_BY_ID2, 0, 1,
                _SELECT_BY_ID2_RET, _SELECT_BY_ID2_ARGS,
                candidate, "PLANE",
                0.0, 0.0, 0.0, False, 0, None, 0,
            ))
            if ok:
                resolved = candidate
                break
            try:
                model.ClearSelection2(True)
            except Exception:
                pass
        if not ok:
            raise SolidWorksError(
                f"Could not select reference plane {plane_name!r} "
                f"(tried locale synonyms and the raw name). "
                f"For default planes use 'front'/'top'/'right' or "
                f"the plane's name in your SolidWorks UI language; for a user-created "
                f"plane (e.g. from create_reference_plane), pass its exact "
                f"name verbatim."
            )

        # Enter sketch mode. SketchManager.InsertSketch is a toggle.
        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                f"Could not start the sketch: {e}"
            ) from e
        self._require_sketch_opened(sketch_mgr)

        # Read back the new sketch's name from the FeatureManager tree —
        # most-recently-added ProfileFeature is the new sketch.
        sketch_name = self._last_sketch_name(model)
        self._sketch_origin = "plane"
        out = {"name": sketch_name, "plane": resolved, "sketch_active": True}
        if _default_plane_key(plane_name) is None:
            mapping = self._live_sketch_axis_mapping(sketch_mgr)
            if mapping:
                out["sketch_axis_mapping"] = mapping
        if closed_prior:
            out["closed_prior_sketch"] = closed_prior
        return out

    def _live_sketch_name(self, sketch_mgr) -> str | None:
        """Name of the sketch currently in edit mode, None when none is open
        (a live, read-only check). "Sketch?" if open but its name is unreadable."""
        try:
            active = sketch_mgr.ActiveSketch
        except Exception:
            return None
        if active is None:
            return None
        try:
            n = active.Name
            return str(n() if callable(n) else n)
        except Exception:
            return "Sketch?"

    def _sketch_state(self, sketch_mgr) -> tuple[bool, str | None]:
        """(active, name) of the sketch edit mode, read live (see _sketch_state_note)."""
        name = self._live_sketch_name(sketch_mgr)
        return name is not None, name

    def _sketch_state_or_none(self) -> tuple[bool, str | None] | None:
        """_sketch_state of the active doc, or None when it can't be read (no
        doc, no connection, COM error) — _live_sketch_name maps an unreadable
        ActiveSketch to "closed", so probe it first: an unknown state is
        omitted by the caller, never reported as closed."""
        try:
            model = self._sw.ActiveDoc
            if model is None:
                return None
            sketch_mgr = model.SketchManager
            sketch_mgr.ActiveSketch  # noqa: B018 — the probe itself
        except Exception:  # noqa: BLE001
            return None
        return self._sketch_state(sketch_mgr)

    def _exit_active_sketch(self, sketch_mgr) -> str | None:
        """Commit + exit an already-open sketch so the next InsertSketch toggle
        ENTERS a new one (instead of toggling the open one CLOSED). Returns the
        exited sketch's name (the tools report it as closed_prior_sketch)."""
        prior = self._live_sketch_name(sketch_mgr)
        if prior is None:
            return None
        try:
            sketch_mgr.InsertSketch(True)  # commit + exit prior sketch
        except Exception as e:
            raise SolidWorksError(
                f"Could not exit the previously active sketch: {e}. If "
                "the sketch has invalid geometry (open or "
                "self-intersecting), fix it before starting a new one."
            ) from e
        return prior

    def _live_sketch_axis_mapping(self, sketch_mgr) -> dict | None:
        """sketch_axis_mapping of the open sketch as SolidWorks has it, or None."""
        try:
            a = [float(v) for v in sketch_mgr.ActiveSketch.ModelToSketchTransform.ArrayData]
            # sketch = model . R + T, R row-major: column k is sketch axis k in model space
            axes = [[round(a[r + k], 9) + 0.0 for r in (0, 3, 6)] for k in range(3)]
            origin = [
                round(-sum(a[9 + k] * axes[k][i] for k in range(3)) / _M_PER_MM, 6) + 0.0
                for i in range(3)
            ]
        except Exception:
            return None
        return {
            "sketch_x_world_direction": axes[0],
            "sketch_y_world_direction": axes[1],
            "sketch_origin_world_mm": origin,
        }

    def _close_profile_sketch(self, model, sketch_mgr) -> tuple[str | None, bool]:
        """Exit the open sketch so a feature can consume it; (name, exited).

        The feature calls take their profile from the SELECTION. Closing a
        freshly drawn sketch leaves it selected, but closing one that was
        REOPENED (edit_sketch, or a retry after a failed feature) leaves nothing
        selected and the feature returns None — so select it by name then."""
        name = self._live_sketch_name(sketch_mgr)
        try:
            sketch_mgr.InsertSketch(True)
        except Exception:
            return name, False  # already out of sketch mode is fine
        if name is not None:
            try:
                count = model.SelectionManager.GetSelectedObjectCount2(-1)
                if int(count) == 0:
                    self._reselect_sketch_at_mark0(model, name)
            except Exception:
                pass
        return name, True

    def _reopen_profile_sketch(self, model, sketch_mgr, name: str | None) -> None:
        """Back into the sketch after the feature that consumed it failed, so the
        caller can fix the profile or retry. With nothing selected the toggle
        would instead wait for the user to pick a plane, and the next
        create_sketch would only cancel that — so select the sketch first."""
        if name is not None:
            try:
                model.ClearSelection2(True)
                self._reselect_sketch_at_mark0(model, name)
            except Exception:
                pass  # still try the toggle; the caller re-reads the state
        try:
            sketch_mgr.InsertSketch(True)
        except Exception:
            pass

    def _require_sketch_opened(self, sketch_mgr) -> None:
        """After the entering toggle a sketch MUST be in edit mode — otherwise
        the toggle closed one instead and a 'success' would be a lie."""
        if self._live_sketch_name(sketch_mgr) is None:
            raise SolidWorksError(
                ("Asked to start a sketch but none is in edit mode "
                    "afterwards (the toggle may have closed one instead).")
            )

    def _last_sketch_name(self, model) -> str:
        """The sketch open for editing, else the last ProfileFeature in the tree. The
        tree alone is wrong on sheet metal, where the flat pattern keeps a
        'Bounding-Box' sketch of its own at the end."""
        live = self._live_sketch_name(model.SketchManager)
        if live not in (None, "Sketch?"):
            return live
        sketch_name = "Sketch?"
        try:
            for f in self._iter_features(model):
                try:
                    type_str = _call(f.GetTypeName2)
                    if str(type_str) == "ProfileFeature":
                        nm = f.Name
                        if callable(nm):
                            nm = nm()
                        sketch_name = str(nm)
                except Exception:
                    continue
        except Exception:
            pass
        return sketch_name

    def edit_sketch(self, sketch_name: str) -> dict:
        """Reopen an existing sketch for editing without rebuilding the part.

        Select the named sketch, then InsertSketch(True) to re-enter edit
        mode — after which add_sketch_dimension / add_sketch_relation /
        create_line etc. work as if it were freshly created. Exit later via
        extrude_sketch (or another sketch-consuming op) to lock changes in.
        """
        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_mgr = model.SketchManager

        # If a different sketch is already open, exit it first so the
        # InsertSketch toggle below ENTERS the requested one (same guard
        # create_sketch uses).
        try:
            already_active = sketch_mgr.ActiveSketch is not None
        except Exception:
            already_active = False
        if already_active:
            try:
                sketch_mgr.InsertSketch(True)  # commit + exit prior sketch
            except Exception:
                pass

        ext = model.Extension
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        ok = self._select_by_id2(
            ext, sketch_name, "SKETCH", x=0.0, y=0.0, z=0.0, mark=0,
        )
        if not ok:
            raise SolidWorksError(
                (f"Could not find sketch {sketch_name!r} to edit. Use the "
                    f"exact name (e.g. 'Sketch1').")
            )

        # Re-enter edit mode (toggle). model.EditSketch() is the documented
        # fallback if InsertSketch does not enter on a selected closed sketch.
        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                f"Could not reopen sketch {sketch_name!r}: {e}"
            ) from e

        try:
            active = self._active_sketch_name(model)
        except Exception:
            active = None
        if active != sketch_name:
            raise SolidWorksError(
                (f"Requested edit of {sketch_name!r} but the active sketch "
                    f"is {active!r}.")
            )
        self._sketch_origin = "plane"
        return {"name": sketch_name, "editing": True}

    def create_rectangle(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict:
        """Draw a corner-defined rectangle on the active sketch.

        Args:
            x1_mm, y1_mm: One corner in mm (sketch-local frame).
            x2_mm, y2_mm: The opposite corner in mm.

        Returns dimensions of the rectangle for the LLM to read back.
        Caveat: requires an active sketch from a prior create_sketch() call.
        """
        model = self._active_part()
        sketch_mgr = model.SketchManager
        before = self._active_sketch_segment_count(model)
        # CreateCornerRectangle takes 6 doubles (x1,y1,z1, x2,y2,z2) in METERS.
        x1m = x1_mm * _M_PER_MM
        y1m = y1_mm * _M_PER_MM
        x2m = x2_mm * _M_PER_MM
        y2m = y2_mm * _M_PER_MM
        def draw():
            return sketch_mgr.CreateCornerRectangle(x1m, y1m, 0.0, x2m, y2m, 0.0)

        try:
            drawn = draw()
        except Exception as e:
            raise SolidWorksError(
                f"Could not create rectangle: {e}. Confirm a sketch is "
                "active (call create_sketch first)."
            ) from e
        exact_retry = self._exact_retry_if_empty(
            model, before, draw
        ) or self._redraw_if_moved(model, "rectangle", draw, drawn, lambda segs: max(
            min(_gap_mm(seg, end, (x, y)) for x in (x1_mm, x2_mm) for y in (y1_mm, y2_mm))
            for seg in segs for end in ("GetStartPoint2", "GetEndPoint2")
        ))
        self._verify_sketch_grew(model, before, "create_rectangle")
        width_mm = abs(x2_mm - x1_mm)
        height_mm = abs(y2_mm - y1_mm)
        return {**({"exact_retry": True} if exact_retry else {}),
            "x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
            "width_mm": width_mm, "height_mm": height_mm,
        }

    def create_line(
        self, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
    ) -> dict:
        """Draw a line on the active sketch (corner-to-corner).

        Args:
            x1_mm, y1_mm: Start point in mm (sketch-local frame).
            x2_mm, y2_mm: End point.

        Returns the line's geometry. Caveat: requires an active sketch.
        """
        model = self._active_part()
        sketch_mgr = model.SketchManager
        before = self._active_sketch_segment_count(model)
        def draw():
            return sketch_mgr.CreateLine(
                x1_mm * _M_PER_MM, y1_mm * _M_PER_MM, 0.0,
                x2_mm * _M_PER_MM, y2_mm * _M_PER_MM, 0.0,
            )

        try:
            drawn = draw()
        except Exception as e:
            raise SolidWorksError(
                f"Could not create line: {e}. Confirm a sketch is active "
                "(call create_sketch first)."
            ) from e
        exact_retry = self._exact_retry_if_empty(
            model, before, draw
        ) or self._redraw_if_moved(model, "line", draw, drawn, lambda segs: max(
            _gap_mm(segs[0], "GetStartPoint2", (x1_mm, y1_mm)),
            _gap_mm(segs[0], "GetEndPoint2", (x2_mm, y2_mm)),
        ))
        self._verify_sketch_grew(model, before, "create_line")
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        return {
            "x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
            "length_mm": length_mm,
            **({"exact_retry": True} if exact_retry else {}),
        }

    def create_circle(
        self, cx_mm: float, cy_mm: float, radius_mm: float
    ) -> dict:
        """Draw a circle on the active sketch.

        Args:
            cx_mm, cy_mm: Center in mm (sketch-local frame).
            radius_mm: Circle radius in mm. Must be positive.

        Returns the circle's center and radius/diameter.
        Uses ISketchManager.CreateCircleByRadius (cleaner LLM-friendly form
        than CreateCircle which takes a center + a point on the rim).
        """
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        model = self._active_part()
        sketch_mgr = model.SketchManager
        before = self._active_sketch_segment_count(model)
        def draw():
            return sketch_mgr.CreateCircleByRadius(
                cx_mm * _M_PER_MM, cy_mm * _M_PER_MM, 0.0,
                radius_mm * _M_PER_MM,
            )

        try:
            drawn = draw()
        except Exception as e:
            raise SolidWorksError(
                f"Could not create circle: {e}. Confirm a sketch is active."
            ) from e
        exact_retry = self._exact_retry_if_empty(
            model, before, draw
        ) or self._redraw_if_moved(model, "circle", draw, drawn, lambda segs: max(
            _gap_mm(segs[0], "GetCenterPoint2", (cx_mm, cy_mm)),
            abs(_call(segs[0].GetRadius) / _M_PER_MM - radius_mm),
        ))
        self._verify_sketch_grew(model, before, "create_circle")
        return {
            "cx": cx_mm, "cy": cy_mm,
            "radius_mm": radius_mm,
            "diameter_mm": radius_mm * 2.0,
            **({"exact_retry": True} if exact_retry else {}),
        }

    def set_sketch_exact_mode(self, enabled: bool) -> dict:
        """Exact sketch mode — toggle ISketchManager.AddToDB.

        When enabled=True, subsequently drawn sketch entities are added at
        their EXACT coordinates with NO automatic-relation inference, so a
        complex closed profile does NOT drift 1-3 mm as SolidWorks relaxes
        inferred relations (the root cause of the drift that broke CSWA
        Tool Block builds). Wrap a draw loop: set True, draw all segments,
        set False.

        Verified: drawing the CSWA Tool Block (true arcs) in exact mode
        yields the exact bbox and mass — zero drift
        — vs. the gram/mm blow-ups seen with inference on + `fix`.

        Returns {"exact": bool, "previous": prior AddToDB state or None}.
        Caveat: requires an active part with an open sketch.
        """
        model = self._active_part()
        sketch_mgr = model.SketchManager
        previous = None
        try:
            previous = bool(sketch_mgr.AddToDB)
        except Exception:
            previous = None
        try:
            sketch_mgr.AddToDB = bool(enabled)
        except Exception as e:
            raise SolidWorksError(
                f"Could not set exact sketch mode (AddToDB={enabled}): {e}."
            ) from e
        return {"exact": bool(enabled), "previous": previous}

    # --- Performance / batching (out-of-process COM subset) ---

    def begin_batch(self) -> dict:
        """Suppress UI command processing + viewport redraws while a composite
        runs many COM ops out-of-process. The in-process add-in does more
        (feature-tree + one deferred rebuild); this is the marshallable subset.
        Best-effort — a lever that won't set is skipped. ALWAYS pair with
        end_batch (call it in a finally). ISldWorks.Visible is left alone: the
        operator must stay in the loop (human-in-the-loop).

        Ref-counted: a nested begin_batch (a composite inside run_feature_plan's
        batch) just bumps the count; only the outermost open actually suppresses
        and the outermost close rebuilds."""
        self._connect()
        self._batch_depth += 1
        if self._batch_depth > 1:
            return {"batched": bool(self._batch_prev), "levers": [], "depth": self._batch_depth}
        levers: list[str] = []
        self._batch_prev = {}
        try:
            self._batch_prev["command_in_progress"] = bool(self._sw.CommandInProgress)
        except Exception:  # noqa: BLE001
            self._batch_prev["command_in_progress"] = None
        try:
            self._sw.CommandInProgress = True
            levers.append("CommandInProgress")
        except Exception:  # noqa: BLE001
            pass
        view = None
        try:
            model = self._sw.ActiveDoc
            view = model.ActiveView if model is not None else None
        except Exception:  # noqa: BLE001
            view = None
        self._batch_view = view
        if view is not None:
            try:
                self._batch_prev["graphics_update"] = bool(view.EnableGraphicsUpdate)
            except Exception:  # noqa: BLE001
                self._batch_prev["graphics_update"] = None
            try:
                view.EnableGraphicsUpdate = False
                levers.append("EnableGraphicsUpdate")
            except Exception:  # noqa: BLE001
                pass
        return {"batched": bool(levers), "levers": levers, "depth": self._batch_depth}

    def end_batch(self, rebuild: bool = True) -> dict:
        """On the OUTERMOST close, restore graphics, run ONE rebuild (so everything
        computes + repaints), then restore the command flag. A nested close just
        decrements the ref-count. Safe to call with no batch open."""
        if self._batch_depth == 0:
            return {"batched": False, "rebuilt": False, "was_open": False}
        self._batch_depth -= 1
        if self._batch_depth > 0:
            return {"batched": True, "rebuilt": False, "depth": self._batch_depth, "was_open": True}
        prev = getattr(self, "_batch_prev", {}) or {}
        view = getattr(self, "_batch_view", None)
        restored: list[str] = []
        if view is not None:
            target = prev.get("graphics_update")
            try:
                view.EnableGraphicsUpdate = True if target is None else target
                restored.append("EnableGraphicsUpdate")
            except Exception:  # noqa: BLE001
                pass
        rebuilt = False
        if rebuild:
            try:
                model = self._sw.ActiveDoc
                if model is not None:
                    rebuilt = bool(_call(model.EditRebuild3))
            except Exception:  # noqa: BLE001
                rebuilt = False
        try:
            target = prev.get("command_in_progress")
            self._sw.CommandInProgress = False if target is None else target
            restored.append("CommandInProgress")
        except Exception:  # noqa: BLE001
            pass
        self._batch_prev = {}
        self._batch_view = None
        return {"batched": True, "rebuilt": rebuilt, "restored": restored}

    def execute_batch(self, ops: list[dict], rebuild: bool = True) -> dict:
        """Out-of-process op-list executor: each op is a real COM call, bracketed
        by begin_batch/end_batch. All-or-nothing: on failure, delete what the
        batch created and report in-band (same dict shape as the add-in).
        The single-pipe-call speedup is the add-in's; the COM win here is the
        suppressed redraw + ONE final rebuild instead of one per op."""
        parsed = _coerce_batch_ops(ops)
        preflight = _preflight_batch_ops(ops)
        if preflight is not None:
            return preflight  # bad args: nothing sent to SolidWorks
        exact_ops = _exact_batch_ops(parsed)
        exact_before: bool | None = None  # AddToDB as found, once it was changed
        self.begin_batch()
        pre_names = self._safe_feature_names()
        results: list[dict] = []
        failed = None
        try:
            for i, (tool, args) in enumerate(parsed):
                if (i in exact_ops) != (exact_before is not None):
                    exact_before = self._switch_exact(exact_before)
                fn = getattr(self, tool, None)
                if not callable(fn):
                    failed = (i, tool, "ValueError",
                              f"unknown tool in batch: {tool}")
                    break
                try:
                    # Selector ops resolve against the LIVE edges/faces at
                    # dispatch time — same vocabulary as the single-call tools.
                    args = _resolve_batch_references(args, results)
                    args, report = _resolve_batch_selector(self, tool, args)
                    out = _batch_jsonify(fn(**args))
                    if report is not None and isinstance(out, dict):
                        out["selector_matched"] = report
                    results.append({"index": i, "tool": tool, "result": out})
                except (ValueError, SolidWorksError) as e:
                    failed = (i, tool, type(e).__name__, str(e))
                    break
                except Exception as e:  # noqa: BLE001
                    failed = (i, tool, "SolidWorksError", str(e))
                    break
        finally:
            if exact_before is not None:
                self._switch_exact(exact_before)
            # Close the suppression scope BEFORE rolling back: restoring graphics +
            # one rebuild makes the feature count live, so the count-based rollback
            # that follows is reliable (mirrors the add-in's close-then-rollback
            # order). Force a rebuild on failure even if the caller passed
            # rebuild=False, so the rollback reads an accurate tree.
            end = self.end_batch(rebuild=True if failed is not None else rebuild)
        rebuilt = bool(end.get("rebuilt")) if isinstance(end, dict) else False
        if failed is not None:
            # Rollback runs with the scope CLOSED (CommandInProgress restored),
            # then the tree is RE-READ: rolled_back is reported only when the
            # names are back to the pre-batch set, never from the rollback's say-so.
            at_failure = self._safe_feature_count()
            self._rollback_new_features(pre_names)
            post_names = self._safe_feature_names()
            post = len(post_names) if post_names is not None else -1
            removed = at_failure - post if at_failure >= 0 and post >= 0 else 0
            try:
                remaining = len(self.get_active_part_info().features)
            except Exception:  # noqa: BLE001 — receipt measure is best-effort
                remaining = -1
            idx, tool, etype, message = failed
            # Sketch state re-read AFTER the rollback: a failed extrude/cut's
            # sketch_state tail predates it (see _stamp_sketch_after_rollback).
            return _stamp_sketch_after_rollback({
                "ok": False, "failed_index": idx, "failed_tool": tool,
                "error": {"type": etype, "message": message},
                **_batch_rollback_report(pre_names, post_names, removed, remaining),
                "applied_before_failure": results,
                "rebuilt": rebuilt,
            }, self._sketch_state_or_none())
        return {"ok": True, "count": len(results), "results": results, "rebuilt": rebuilt}

    def _switch_exact(self, before: bool | None) -> bool | None:
        """Turn exact mode on (before=None; returns the mode found) or back to
        `before` (returns None). Best effort: drawing works either way."""
        try:
            if before is None:
                return bool(self.set_sketch_exact_mode(True)["previous"])
            self.set_sketch_exact_mode(before)
        except Exception:  # noqa: BLE001
            pass
        return None

    def _safe_feature_count(self) -> int:
        try:
            model = self._sw.ActiveDoc
            if model is None:
                return -1
            return sum(1 for _ in self._iter_features(model))
        except Exception:  # noqa: BLE001
            return -1

    @_in_one_command
    def _safe_feature_names(self) -> list[str] | None:
        """Every feature name in the active doc's tree (GetFeatures(False),
        incl. nested sketches — the same set the add-in snapshots), or None."""
        try:
            model = self._sw.ActiveDoc
            if model is None:
                return None
            names: list[str] = []
            for f in self._iter_features(model):
                try:
                    n = f.Name
                    names.append(str(n() if callable(n) else n))
                except Exception:  # noqa: BLE001 — keep the count honest
                    names.append("?")
            # A part/assembly always lists Origin and the default planes, so an
            # empty walk (GetFeatures returned None) is a failed read, never clean.
            return names or None
        except Exception:  # noqa: BLE001
            return None

    def _rollback_new_features(self, pre_names: list[str] | None) -> None:
        """Revert a failed batch by deleting the features it created: every name
        absent from the pre-batch snapshot, never an older one.

        Not EditUndo2: after lines/arcs are drawn in exact mode (AddToDB) undo
        does nothing, without an error (live, SW 2026). Same approach as the
        add-in, including NOT using swDelete_Absorbed, which would take a
        pre-batch sketch that a batch feature consumed. The caller re-reads the
        tree for the verdict."""
        if pre_names is None:
            return
        keep = set(pre_names)
        try:
            model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
            for i in range(12):  # deleting a feature re-surfaces its sketch
                new = [n for n in self._safe_feature_names() or [] if n not in keep]
                if not new:
                    break
                if i == 0:
                    # An open sketch can't be deleted. It is the batch's own: a
                    # batch may not draw in an older one, and there is a new one.
                    self._exit_active_sketch(model.SketchManager)
                model.ClearSelection2(True)
                picked = [n for n in new if self._select_feature_with_mark(model, n, 0)]
                if not picked or not model.Extension.DeleteSelection2(_SW_DELETE_CHILDREN):
                    break
            _call(model.EditRebuild3)
        except Exception:  # noqa: BLE001 — the re-read reports what is left
            pass

    def create_arc(
        self,
        cx_mm: float, cy_mm: float,
        radius_mm: float,
        start_angle_deg: float,
        end_angle_deg: float,
        direction: str = "ccw",
    ) -> dict:
        """Draw a center-defined arc on the active sketch.

        Wraps ISketchManager.CreateCenterArc with explicit angle inputs —
        cleaner LLM contract than the 9-coordinate API form. The center,
        radius, and start/end angles fully parameterize the arc; the
        direction flag picks which of the two possible arcs (the "short"
        or "long" way around) gets drawn.

        Args:
            cx_mm, cy_mm: Arc center in mm (sketch-local frame).
            radius_mm: Arc radius in mm. Must be positive.
            start_angle_deg: Start angle from the +X sketch axis,
                CCW-positive. Standard math convention.
            end_angle_deg: End angle, same convention.
            direction: "ccw" (default) sweeps counter-clockwise from
                start to end; "cw" sweeps clockwise. The two angles
                pin the endpoints; direction picks the path between
                them.

        Returns dict with center, radius, angles, computed start/end
        XY coords, sweep angle (signed by direction), and arc length.

        Caveat: requires an active sketch (call create_sketch or
        create_sketch_on_face first). For a full circle, use
        create_circle — `start_angle_deg == end_angle_deg` is rejected.

        Implementation notes:
            - ISketchManager.CreateCenterArc takes 10 args:
                (Xc, Yc, Zc, Xs, Ys, Zs, Xe, Ye, Ze, Direction)
              where Direction = 1 for clockwise, -1 for counter-clockwise
              per the SW API docs (verified by the create_circle/
              create_line precedent: late binding handles these primitive
              calls without InvokeTypes ceremony).
            - Same _verify_sketch_grew validation as create_line/circle.
        """
        import math

        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        direction = _arc_direction(start_angle_deg, end_angle_deg, direction)
        if start_angle_deg == end_angle_deg:
            raise ValueError(
                "start_angle_deg and end_angle_deg must differ "
                "(arc length 0 is degenerate; use create_circle for a "
                "full circle)"
            )

        # Compute endpoints in mm. cos/sin near multiples of π/2 leak
        # ~1e-16 rad of FP noise; snap to zero so the arc endpoints exactly
        # match an axis-aligned closing line. SW geometric tolerance is
        # ~1e-8 m, so the snap threshold is generous but safe.
        def _snap(v: float) -> float:
            return 0.0 if abs(v) < 1e-9 else v

        sa = math.radians(start_angle_deg)
        ea = math.radians(end_angle_deg)
        sx = _snap(cx_mm + radius_mm * math.cos(sa))
        sy = _snap(cy_mm + radius_mm * math.sin(sa))
        ex = _snap(cx_mm + radius_mm * math.cos(ea))
        ey = _snap(cy_mm + radius_mm * math.sin(ea))

        # SW direction flag: 1 = CCW, -1 = CW (per ISketchManager.CreateArc
        # docs — confirmed empirically by the smoke test landing a closed
        # half-disc profile only with this mapping).
        sw_direction = 1 if direction == "ccw" else -1

        model = self._active_part()
        sketch_mgr = model.SketchManager
        before = self._active_sketch_segment_count(model)
        def draw():
            return sketch_mgr.CreateArc(
                cx_mm * _M_PER_MM, cy_mm * _M_PER_MM, 0.0,
                sx * _M_PER_MM, sy * _M_PER_MM, 0.0,
                ex * _M_PER_MM, ey * _M_PER_MM, 0.0,
                sw_direction,
            )

        try:
            drawn = draw()
        except Exception as e:
            raise SolidWorksError(
                f"CreateArc failed: {e}. "
                "Confirm a sketch is active."
            ) from e
        exact_retry = self._exact_retry_if_empty(
            model, before, draw
        ) or self._redraw_if_moved(model, "arc", draw, drawn, lambda segs: max(
            _gap_mm(segs[0], "GetCenterPoint2", (cx_mm, cy_mm)),
            _gap_mm(segs[0], "GetStartPoint2", (sx, sy)),
            _gap_mm(segs[0], "GetEndPoint2", (ex, ey)),
        ))
        self._verify_sketch_grew(model, before, "create_arc")

        delta = _arc_sweep_deg(start_angle_deg, end_angle_deg, direction)
        arc_length_mm = radius_mm * math.radians(abs(delta))

        return {
            **({"exact_retry": True} if exact_retry else {}),
            "cx": cx_mm, "cy": cy_mm,
            "radius_mm": radius_mm,
            "start_angle_deg": float(start_angle_deg),
            "end_angle_deg": float(end_angle_deg),
            "direction": direction,
            "start_xy_mm": [sx, sy],
            "end_xy_mm": [ex, ey],
            "sweep_deg": float(delta),
            "length_mm": arc_length_mm,
        }

    def create_slot(
        self,
        x1_mm: float, y1_mm: float,
        x2_mm: float, y2_mm: float,
        width_mm: float,
    ) -> dict:
        """Draw a straight slot on the active sketch.

        Args:
            (x1, y1) and (x2, y2): Endpoints of the slot's center line in mm.
                The slot is drawn as a rounded-rectangle around this line.
            width_mm: Slot width (the diameter of the round end-caps), in mm.
                Must be positive.

        Common use: bolt-pattern slot for adjustment, allowing
        ±X mm of fastener position tolerance.

        Implementation: ISketchManager.CreateSketchSlot with type=straight
        (StraightSlot=0), length-type=length (LengthType=0), width and
        center-line endpoints. Auto-dimension off; SW will create geometric
        constraints automatically.
        """
        if width_mm <= 0:
            raise ValueError(f"width_mm must be positive; got {width_mm}")
        model = self._active_part()
        sketch_mgr = model.SketchManager
        before = self._active_sketch_segment_count(model)
        # Not in a try: an unread sketch would make every segment look new, and
        # new ones can get deleted below.
        old = self._sketch_segments_by_key(model).keys()
        def draw():
            sketch_mgr.CreateSketchSlot(
                _SW_SLOT_TYPE_STRAIGHT,           # SlotCreationType: straight
                _SW_SLOT_LENGTH_TYPE_LENGTH,      # SlotLengthType: total length
                width_mm * _M_PER_MM,             # Width
                x1_mm * _M_PER_MM, y1_mm * _M_PER_MM, 0.0,
                x2_mm * _M_PER_MM, y2_mm * _M_PER_MM, 0.0,
                0.0, 0.0, 0.0,                    # X3,Y3,Z3 — ignored for straight
                0,                                # CenterArcDirection — ignored
                False,                            # AddDimension
            )

        try:
            draw()
        except Exception as e:
            raise SolidWorksError(
                f"Could not create slot: {e}. Confirm a sketch is active."
            ) from e
        exact_retry = self._exact_retry_if_empty(model, before, draw)

        def new_segments():
            try:
                now = self._sketch_segments_by_key(model)
            except Exception:  # noqa: BLE001 — not measurable
                return []
            return [_wrap_com(g) for key, g in now.items() if key not in old]

        def ends_off(segs):
            arcs = [g for g in segs if _call(g.GetType) == _SW_SKETCH_ARC]
            return max(
                min(_gap_mm(g, "GetCenterPoint2", end) for g in arcs)
                for end in ((x1_mm, y1_mm), (x2_mm, y2_mm))
            )

        def draw_by_hand():
            # SW levels a nearly horizontal slot even in exact mode, so the
            # second try is its outline: two lines and two half circles.
            length = math.hypot(x2_mm - x1_mm, y2_mm - y1_mm)
            nx = -(y2_mm - y1_mm) / length * width_mm / 2
            ny = (x2_mm - x1_mm) / length * width_mm / 2
            k = _M_PER_MM
            a, b = (x1_mm, y1_mm), (x2_mm, y2_mm)
            for p, q, sign in ((a, b, 1), (b, a, -1)):
                dx, dy = sign * nx, sign * ny
                sketch_mgr.CreateLine(
                    (p[0] + dx) * k, (p[1] + dy) * k, 0.0,
                    (q[0] + dx) * k, (q[1] + dy) * k, 0.0,
                )
                sketch_mgr.CreateArc(
                    q[0] * k, q[1] * k, 0.0,
                    (q[0] + dx) * k, (q[1] + dy) * k, 0.0,
                    (q[0] - dx) * k, (q[1] - dy) * k, 0.0,
                    -1,
                )
            return new_segments()

        exact_retry = self._redraw_if_moved(
            model, "slot", draw_by_hand, new_segments(), ends_off, even_if_exact=True
        ) or exact_retry
        self._verify_sketch_grew(model, before, "create_slot")
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        return {
            "x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
            "width_mm": width_mm, "length_mm": length_mm,
            **({"exact_retry": True} if exact_retry else {}),
        }

    def create_reference_plane(
        self,
        offset_from: str | None = None,
        offset_mm: float = 0.0,
        *,
        face_centroid_mm: list[float] | None = None,
        points_mm: list[list[float]] | None = None,
    ) -> dict:
        """Create a reference plane parallel to a default plane or face, or
        (points_mm) through three points at any angle.

        Two anchoring modes (pass exactly ONE of `offset_from` /
        `face_centroid_mm`):

        1. **Default-plane mode** — pass `offset_from` as a default plane
           name (English: "front"/"top"/"right" or its
           name in the SolidWorks UI language). The new plane is parallel
           to that source plane at the given offset.

        2. **Face mode (Milestone 3)** — pass `face_centroid_mm` as a 3-element
           [x, y, z] from `list_faces()`. The new plane is parallel to
           the face whose centroid matches (within 0.01 mm), offset along
           the face's outward normal direction.

        Common uses:
            - Default-plane mode: rib offsets, fixture-clearance planes,
              parametric layer references for in-plane mate fixtures.
            - Face mode: counterbore-on-flange-top, hole pattern offset
              above an angled bracket flange, layer planes anchored to a
              previously-extruded surface.

        Args:
            offset_from: Default plane name (English or UI-locale alias).
            offset_mm: Signed distance in mm. Positive = along the source
                plane's normal (or the face's outward normal); negative =
                opposite. Zero is rejected (would produce a coincident
                plane).
            face_centroid_mm: [x, y, z] in mm. Use list_faces() to get.

        Returns the new plane's name (e.g., "Plane1"), parent reference,
        and the signed offset.

        Implementation notes:
            - Default-plane mode: SelectByID2 with type "PLANE", then
              IFeatureManager.InsertRefPlane(swRefPlaneOffset, offset_m).
            - Face mode: _find_face_by_centroid → IFace2.Select4 at
              mark=0, then the same InsertRefPlane call (it operates on
              whatever is currently selected — same InsertRefPlane signature
              works for both reference types).
            - Negative offsets pass through directly as signed meters. If
              the live binding produces a coincident plane (the historic
              caveat from before Milestone 3), surface the failure with a clear
              error rather than silently producing wrong geometry.
        """
        if points_mm is not None:
            if offset_from is not None or face_centroid_mm or offset_mm:
                raise ValueError("points_mm defines the plane alone; drop the other arguments")
            return self._create_plane_through_points(_validate_plane_points(points_mm))
        _validate_ref_plane_addressing(
            offset_from, face_centroid_mm, offset_mm
        )

        model = self._active_part()
        self._ensure_sw_typelib()

        ext = model.Extension
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        if offset_from is not None:
            # Plane names are per-document; the first selectable one wins.
            parent_label = None
            for candidate in self._plane_candidates(model, offset_from):
                ok = bool(ext._oleobj_.InvokeTypes(
                    _DISPID_SELECT_BY_ID2, 0, 1,
                    _SELECT_BY_ID2_RET, _SELECT_BY_ID2_ARGS,
                    candidate, "PLANE",
                    0.0, 0.0, 0.0, False, 0, None, 0,
                ))
                if ok:
                    parent_label = candidate
                    break
                try:
                    model.ClearSelection2(True)
                except Exception:
                    pass
            if parent_label is None:
                raise SolidWorksError(
                    f"Could not select reference plane {offset_from!r} "
                    "(tried locale synonyms and the raw name)."
                )
        else:
            # Face mode: locate the face dispatch by centroid match,
            # select it at Mark=0 (the SW-default mark for the next
            # InsertRefPlane reference).
            body_name, face_index, face, _ = self._find_face_by_centroid(
                model, list(face_centroid_mm)
            )
            parent_label = f"Face<{face_index}>@{body_name}"
            self._select4_face(
                model, face, mark=0, append=False,
                face_desc=f"{face_centroid_mm!r}",
                false_msg=(
                    f"IFace2.Select4 returned False for face at "
                    f"{face_centroid_mm!r}. Reorient the SW view and "
                    "retry, or pick a different face."
                ),
            )

        # InsertRefPlane takes the distance as a MAGNITUDE; the side is the
        # OptionFlip constraint bit (0x100) ORed with Distance (8). A negative
        # signed distance is undefined (live SW abs()'d it: "top, -10" landed
        # on the positive side and a cylinder built 20 mm off). NOTE: the
        # previous flip value here (64) was actually ..._Project — SW accepted
        # and ignored it, so negative offsets landed on the positive side
        # (caught by the 2026-06 assembly campaign).
        offset_m = abs(offset_mm) * _M_PER_MM
        constraint = _SW_REF_PLANE_OFFSET | (
            _SW_REF_PLANE_FLIP if offset_mm < 0 else 0
        )
        fm = model.FeatureManager
        try:
            new_plane = fm.InsertRefPlane(
                constraint, offset_m,
                0, 0.0,
                0, 0.0,
            )
        except Exception as e:
            raise SolidWorksError(f"InsertRefPlane failed: {e}") from e
        if new_plane is None:
            raise SolidWorksError(
                "InsertRefPlane returned None. Common causes: "
                "(1) the source reference wasn't successfully selected; "
                "(2) the offset value got mangled in marshaling — try "
                "a positive offset and reposition the model if you hit "
                "the historic negative-offset binding caveat; "
                "(3) the face-mode reference has issues SW can't anchor "
                "to (e.g. a non-planar face — addressing curved faces "
                "via this path is unsupported)."
            )
        try:
            plane_name = new_plane.Name
            if callable(plane_name):
                plane_name = plane_name()
            plane_name = str(plane_name)
        except Exception:
            plane_name = "Plane?"
        return {
            "name": plane_name,
            "parent_plane": parent_label,
            "offset_mm": float(offset_mm),
        }

    def create_reference_axis(
        self,
        reference_name: str,
        reference_2: str | None = None,
    ) -> dict:
        """Create a reference axis from one or two pre-selected references.

        Two modes (recommended in priority order for v1):

        1. **Two-plane intersection** (recommended for v1) — pass both
           `reference_name` and `reference_2` as plane names. The axis is
           created at the intersection of the two planes. Verified live
           against SW 2024 with the default-plane pair Front +
           Top. Useful starting point for circular_pattern axes when
           you don't have a cylindrical face name to work with.

        2. **From one object** (limited in v1) — pass only `reference_name`
           as a face/edge/sketch-line name. WORKS for refplane and refaxis
           feature-tree names; FAILS for face/edge names because this SW
           binding doesn't resolve `Face<n>@<part>` strings via SelectByID2
           in part-document context (only works inside assembly docs). Use
           the 2-plane path until face introspection ships.

        Returns: {"name": "Axis1", "type": "two_plane_intersection" | "from_one_object"}
        """
        if not reference_name or not reference_name.strip():
            raise ValueError("reference_name must be a non-empty string")
        if reference_2 is not None and not reference_2.strip():
            raise ValueError(
                "reference_2 must be a non-empty string when provided"
            )
        model = self._active_part()
        self._ensure_sw_typelib()
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Capture pre-call feature names so we can locate the new axis by
        # diffing — InsertAxis2 returns Boolean (success), not the IFeature.
        before_names = set(self._list_feature_names(model))

        # Select reference_1.
        # Default planes under their UI-language names and their English
        # aliases work via _select_refplane_with_mark with Mark=0 (the
        # IRefPlane.Select4 path handles SelectByID2 internally).
        # Refaxis features (Axis*) and refplane features both register as
        # IFeature in the tree.
        # We deliberately don't try FACE/EDGE/SKETCHSEGMENT for v1 — those
        # name resolutions don't work in part-doc context (see docstring).
        sel_ok = self._select_refplane_with_mark(model, reference_name, 0)
        if not sel_ok:
            sel_ok = self._select_feature_with_mark(model, reference_name, 0)
        if not sel_ok:
            raise SolidWorksError(
                f"Could not select {reference_name!r}. Pass a default-plane "
                "name (front/top/right, or as your SolidWorks UI shows it) or a "
                "refplane/refaxis feature name from the SW tree."
            )

        # Optionally append reference_2 (typically the second plane for
        # two-plane intersection).
        if reference_2 is not None:
            sel2_ok = self._select_refplane_with_mark(model, reference_2, 0)
            if not sel2_ok:
                sel2_ok = self._select_feature_with_mark(model, reference_2, 0)
            if not sel2_ok:
                raise SolidWorksError(
                    f"Could not select reference_2={reference_2!r}. Same "
                    "naming rules as reference_name."
                )

        # IModelDoc2.InsertAxis2 (NOT IFeatureManager.InsertAxis2 — verified
        # live: late binding doesn't expose InsertAxis* on FeatureManager,
        # only on the model document).
        try:
            ok = model.InsertAxis2(_SW_REF_AXIS_TYPE_ONE_OBJECT)
        except Exception as e:
            raise SolidWorksError(f"InsertAxis2 failed: {e}") from e
        if not ok:
            raise SolidWorksError(
                "InsertAxis2 returned False. Likely causes: "
                "(1) the selected references aren't a valid axis-defining "
                "combination — for the 2-plane path, the planes must not be "
                "parallel; (2) the single-object path is blocked by face/"
                "edge name resolution failing (use the 2-plane path instead)."
            )

        # Locate the new axis by diffing the feature tree.
        after_names = self._list_feature_names(model)
        new_axes = [n for n in after_names if n not in before_names]
        if not new_axes:
            raise SolidWorksError(
                "InsertAxis2 returned True but no new feature appeared in "
                "the tree. Unexpected — please re-run."
            )
        axis_name = new_axes[-1]
        axis_type = (
            "two_plane_intersection" if reference_2 is not None
            else "from_one_object"
        )
        return {"name": axis_name, "type": axis_type}

    def linear_pattern(
        self,
        feature_names: list[str],
        direction_reference: str,
        spacing_mm: float,
        count: int,
        reverse: bool = False,
        _geometry_pattern: bool = True,
    ) -> Feature:
        """Pattern features in a single straight line via CreateDefinition.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes (extrapolated from the circular_pattern macro
        evidence — same modern API path):
            - Modern SW API uses CreateDefinition(swFmLPattern=6) +
              property assignment + CreateFeature, like circular_pattern.
              FeatureLinearPattern2 fails in this binding with "Invalid
              number of parameters" across all arg counts tried.
            - Pre-selection: features Mark=4, direction Mark=1.
            - Feature-data properties (extrapolated; will be verified
              empirically on first live run):
                  D1Spacing = spacing in meters
                  D1TotalInstances = count
                  D1ReverseDirection
                  D1FlipDirection (some versions)
                  GeometryPattern
                  Single direction by leaving D2 properties unset / False.
        """
        model = self._active_part()
        self._ensure_sw_typelib()
        available_features = self._list_feature_names(model)
        _validate_pattern_feature_names(feature_names, available_features)
        if not direction_reference or not direction_reference.strip():
            raise ValueError("direction_reference must be a non-empty string")
        if spacing_mm <= 0:
            raise ValueError(f"spacing_mm must be positive; got {spacing_mm}")
        if count < 2:
            raise ValueError(f"count must be at least 2; got {count}")

        direction_reference = self._origin_axis(model, direction_reference)
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Pre-selection: features Mark=4 first, direction Mark=1 appended.
        for feat_name in feature_names:
            ok = self._select_feature_with_mark(model, feat_name, 4)
            if not ok:
                raise SolidWorksError(
                    f"Could not select feature {feat_name!r} for pattern "
                    "(IFeature.Select2 returned False)."
                )
        # Direction: try as a tree-feature (axis/refplane) first.
        direction_ok = self._select_feature_with_mark(
            model, direction_reference, 1,
        )
        if not direction_ok:
            direction_ok = self._select_refplane_with_mark(
                model, direction_reference, 1,
            )
        if not direction_ok:
            raise SolidWorksError(
                f"Could not select direction reference {direction_reference!r}. "
                "Pass either a reference-axis name (e.g. 'Axis1' from "
                "create_reference_axis) or a default plane name "
                "(front/top/right, or as your SolidWorks UI shows it). Edge / "
                "sketch-line direction selection isn't supported in this "
                "binding for part docs (face/edge name resolution failure)."
            )

        # Build feat data + create.
        spacing_m = spacing_mm * _M_PER_MM
        fm = model.FeatureManager
        before_names = set(self._list_feature_names(model))
        try:
            feat_data = fm.CreateDefinition(_SW_FM_L_PATTERN)
            if feat_data is None:
                raise SolidWorksError(
                    "CreateDefinition(swFmLPattern) returned None"
                )
            import win32com.client
            feat_data = win32com.client.Dispatch(feat_data)
            feat_data.D1Spacing = spacing_m
            feat_data.D1TotalInstances = int(count)
            # Reverse direction: try the most likely property names; tolerate
            # those that don't exist on this SW version.
            for prop_name in ("D1ReverseDirection", "ReverseDirection"):
                try:
                    setattr(feat_data, prop_name, bool(reverse))
                    break
                except Exception:
                    continue
            for prop_name in ("GeometryPattern",):
                try:
                    setattr(feat_data, prop_name, _geometry_pattern)
                except Exception:
                    pass
            new_feat = fm.CreateFeature(feat_data)
        except Exception as e:
            raise SolidWorksError(f"LinearPattern create failed: {e}") from e
        if new_feat is None:
            # Fall back to tree-diff (some CreateFeature paths return None
            # even on success).
            after_names = self._list_feature_names(model)
            new_names = [n for n in after_names if n not in before_names]
            if new_names:
                feat_name = new_names[-1]
                return Feature(
                    name=feat_name,
                    type="linear_pattern",
                    dimensions={"D1": float(spacing_mm), "Num": float(count)},
                )
            if _geometry_pattern:
                # That mode copies the seed's own faces, which a seed sharing its
                # walls with other features does not fully have. Recompute instead.
                return self.linear_pattern(
                    feature_names, direction_reference, spacing_mm, count, reverse,
                    _geometry_pattern=False)
            raise SolidWorksError(
                "CreateFeature for linear pattern returned None and no new "
                "feature appeared in the tree. Likely causes: "
                f"(1) direction reference {direction_reference!r} wasn't "
                "selected at Mark=1; (2) features-to-pattern selection was "
                "lost. " + _PATTERN_REFUSED
            )

        feat_name = _feature_name_or(new_feat, "LPattern?")
        return Feature(
            name=feat_name,
            type="linear_pattern",
            dimensions={"D1": float(spacing_mm), "Num": float(count)},
        )

    def mirror_feature(
        self,
        feature_names: list[str],
        mirror_plane: str,
        geometry_pattern: bool = True,
    ) -> Feature:
        """Mirror one or more features about a plane.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes (verified against a SW 2024 recorded
        macro):
            - API name is `InsertMirrorFeature` — NOT `InsertMirrorFeature2`.
              The 2-suffix version exists in the typelib but rejects calls
              in this binding (returns (None, 0) tuple via DISPID InvokeTypes).
            - Signature is FOUR BOOLEANS: (MirrorBodies, MergeBodies, Knit,
              <unknown>). Macro emitted (False, False, False, False). The
              fourth arg is NOT KnitTolerance (Double) as some SW API docs
              suggest — that signature errors with "Parameter not optional".
            - Selection order matches the recorded macro: feature(s)
              selected FIRST at Mark=1 (append=False), then plane appended
              at Mark=2.
            - Returns IFeature directly (not a tuple).
        """
        model = self._active_part()
        self._ensure_sw_typelib()
        available_features = self._list_feature_names(model)
        _validate_pattern_feature_names(feature_names, available_features)
        if not mirror_plane or not mirror_plane.strip():
            raise ValueError("mirror_plane must be a non-empty string")

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # 1. Select features-to-mirror at Mark=1 FIRST. Order matches the
        # recorded macro from SW 2024.
        for feat_name in feature_names:
            ok = self._select_feature_with_mark(model, feat_name, 1)
            if not ok:
                raise SolidWorksError(
                    f"Could not select feature {feat_name!r} for mirror "
                    "(IFeature.Select2 returned False)."
                )

        # 2. Append mirror plane at Mark=2.
        plane_ok = self._select_refplane_with_mark(model, mirror_plane, 2)
        if not plane_ok:
            plane_ok = self._select_face_with_mark(model, mirror_plane, 2)
        if not plane_ok:
            raise SolidWorksError(
                f"Could not select mirror plane {mirror_plane!r}. Pass a "
                "default plane name ('front'/'top'/'right' or "
                "its name in your SolidWorks UI language), a user-created "
                "reference plane (e.g. 'Plane1'), or a planar face name."
            )

        # 3. Call InsertMirrorFeature with 4 booleans (verified via macro).
        fm = model.FeatureManager
        try:
            new_feat = fm.InsertMirrorFeature(
                False,   # MirrorBodies
                False,   # MergeBodies (macro recorded False; SW figures it out)
                False,   # Knit
                False,   # 4th arg — recorded as False; SW API name unclear
            )
        except Exception as e:
            raise SolidWorksError(f"InsertMirrorFeature failed: {e}") from e
        if new_feat is None:
            raise SolidWorksError(
                "InsertMirrorFeature returned None. Likely causes: "
                "(1) feature(s) and mirror plane didn't both end up in the "
                "selection set with their expected marks (features Mark=1, "
                "plane Mark=2) — most often a name lookup failure; "
                "(2) the mirror plane is coincident with the source feature, "
                "so the mirrored copy would overlap itself."
            )

        # geometry_pattern recorded for round-trip but not threaded — the
        # macro-recorded sig doesn't expose it as an arg.
        del geometry_pattern

        feat_name = _feature_name_or(new_feat, "Mirror?")
        return Feature(
            name=feat_name,
            type="mirror_feature",
            dimensions={},
        )

    def circular_pattern(
        self,
        feature_names: list[str],
        axis_name: str,
        count: int,
        total_angle_deg: float = 360.0,
        equal_spacing: bool = True,
        reverse: bool = False,
        _geometry_pattern: bool = True,
    ) -> Feature:
        """Pattern features around an axis using CreateDefinition + CreateFeature.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes (verified against a SW 2024 recorded
        macro):
            - The modern SW API for circular pattern is *not*
              FeatureCircularPattern2 (which fails in this binding with
              "Invalid number of parameters"). Instead the macro emits:
                  swFeatData = swFeatMgr.CreateDefinition(swFmCirPattern)
                  # set props on swFeatData
                  swFeat = swFeatMgr.CreateFeature(swFeatData)
              where swFmCirPattern = 5 (verified empirically).
            - Pre-selection: feature Mark=4, axis Mark=1 (matches macro).
            - Feature-data properties:
                  Spacing = total angle in radians (when EqualSpacing=True)
                  TotalInstances = count
                  EqualSpacing
                  ReverseDirection
                  Direction2 = False (single-direction circular)
                  GeometryPattern = recorded as False; True works too
                  VarySketch = False
        """
        import math

        model = self._active_part()
        self._ensure_sw_typelib()
        available_features = self._list_feature_names(model)
        _validate_pattern_feature_names(feature_names, available_features)
        if not axis_name or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if count < 2:
            raise ValueError(f"count must be at least 2; got {count}")
        if total_angle_deg <= 0 or total_angle_deg > 360:
            raise ValueError(
                f"total_angle_deg must be > 0 and <= 360; got {total_angle_deg}"
            )

        axis_name = self._origin_axis(model, axis_name)
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Pre-selection (matches macro order: feature(s) Mark=4 first,
        # axis Mark=1 appended). Macro uses SelectByID2 with explicit
        # type="BODYFEATURE" for the feature and type="AXIS" for the axis —
        # SelectionManager registers the selection-TYPE which the pattern
        # API reads. IFeature.Select2 registers everything as type=FEATURE
        # which the pattern API doesn't recognize as an axis.
        ext = model.Extension
        for feat_name in feature_names:
            ok = self._select_by_id2(
                ext, feat_name, "BODYFEATURE", mark=4, append=True,
            )
            if not ok:
                raise SolidWorksError(
                    f"Could not select feature {feat_name!r} for circular "
                    "pattern via SelectByID2(BODYFEATURE)."
                )
        # Axis must be selected via SelectByID2 with type="AXIS" — verified
        # against the macro emit. _select_feature_with_mark (which uses
        # IFeature.Select2) selects the axis but registers it as FEATURE
        # type, so the pattern API doesn't see it as an axis.
        axis_ok = self._select_by_id2(
            ext, axis_name, "AXIS", mark=1, append=True,
        )
        if not axis_ok:
            raise SolidWorksError(
                f"Could not select axis {axis_name!r} via SelectByID2(AXIS). "
                "Use 'x', 'y' or 'z' for an axis through the origin, or the name "
                "returned by create_reference_axis."
            )

        # Build feat data + create.
        fm = model.FeatureManager
        before_names = set(self._list_feature_names(model))
        try:
            feat_data = fm.CreateDefinition(_SW_FM_CIR_PATTERN)
            if feat_data is None:
                raise SolidWorksError(
                    "CreateDefinition(swFmCirPattern) returned None"
                )
            # Wrap so property assignments dispatch correctly under late binding.
            import win32com.client
            feat_data = win32com.client.Dispatch(feat_data)
            feat_data.Direction2 = False
            feat_data.EqualSpacing = bool(equal_spacing)
            feat_data.GeometryPattern = _geometry_pattern
            feat_data.ReverseDirection = bool(reverse)
            feat_data.Spacing = math.radians(total_angle_deg)
            feat_data.TotalInstances = int(count)
            feat_data.VarySketch = False
            new_feat = fm.CreateFeature(feat_data)
        except Exception as e:
            raise SolidWorksError(f"CircularPattern create failed: {e}") from e
        if new_feat is None:
            # Try diffing the tree — sometimes CreateFeature returns None
            # but the feature still appears.
            after_names = self._list_feature_names(model)
            new_names = [n for n in after_names if n not in before_names]
            if new_names:
                feat_name = new_names[-1]
                return Feature(
                    name=feat_name,
                    type="circular_pattern",
                    dimensions={"Num": float(count), "Angle": float(total_angle_deg)},
                )
            if _geometry_pattern:
                # That mode copies the seed's own faces, which a seed sharing its
                # walls with other features does not fully have. Recompute instead.
                return self.circular_pattern(
                    feature_names, axis_name, count, total_angle_deg, equal_spacing, reverse,
                    _geometry_pattern=False)
            raise SolidWorksError(
                "CreateFeature for circular pattern returned None and no "
                "new feature appeared in the tree. Likely causes: "
                f"(1) axis {axis_name!r} isn't valid or wasn't selected at "
                "Mark=1; (2) features-to-pattern were dropped from selection "
                "between pre-select and CreateFeature; (3) the source "
                "feature(s) intersect the axis and would overlap themselves. "
                + _PATTERN_REFUSED
            )

        feat_name = _feature_name_or(new_feat, "CirPattern?")
        return Feature(
            name=feat_name,
            type="circular_pattern",
            dimensions={"Num": float(count), "Angle": float(total_angle_deg)},
        )

    @_in_one_command
    def list_edges(self, body_name: str | None = None) -> list[dict]:
        """Enumerate edges of one or all solid bodies in the active part.

        Returns a list of dicts with index, body name, type, midpoint
        (in mm), and length (in mm). Used by `fillet` / `chamfer` to
        let the LLM pick edges by spatial reasoning rather than by
        SW-internal name strings (which don't resolve in this binding
        for part docs).

        Implementation notes:
            - `IBody2.GetEdges()` works under late binding (returns tuple
              of opaque dispatches) but EVERY method on the resulting
              IEdge dispatch fails with "Member not found" — same wall
              we hit for IFace2.
            - Workaround: DISPID + InvokeTypes via _oleobj_. DISPIDs
              probed empirically on SW 2024:
                IEdge.GetCurve         = 1
                IEdge.GetStartVertex   = 11
                IEdge.GetEndVertex     = 13
                ICurve.IsCircle        = 4
                ICurve.IsLine          = 5
                ICurve.CircleParams    = probed via GetIDsOfNames (dispid 2 live)
                IVertex.GetPoint       = (returns 3-tuple in meters)
            - For closed-loop edges (full circles, no start/end vertex),
              GetStartVertex returns None so midpoint_mm/length_mm stay None.
              Instead we read ICurve.CircleParams to populate center_mm,
              radius_mm, and axis — the DURABLE address for circular edges
              (chamfer/fillet on turned parts) that survives a rebuild even
              when the edge index shifts. If CircleParams is unreachable on
              the binding, those three fields degrade to None and callers
              fall back to edge_indices.
            - Every returned dict carries center_mm/radius_mm/axis keys;
              they are non-None only for circle-type edges.
        """
        import win32com.client

        model = self._active_part()
        self._ensure_sw_typelib()
        all_bodies = list(self._iter_bodies(model))
        if body_name is not None:
            available = [n for n, _ in all_bodies]
            if body_name not in available:
                raise ValueError(
                    f"Unknown body {body_name!r}. Available: {available!r}"
                )
            target_bodies = [(n, b) for n, b in all_bodies if n == body_name]
        else:
            target_bodies = all_bodies

        result: list[dict] = []
        for b_name, body in target_bodies:
            try:
                edges_raw = body.GetEdges()
            except Exception:
                continue
            if edges_raw is None:
                continue
            for i, raw in enumerate(edges_raw):
                edge = win32com.client.Dispatch(raw)
                ole = edge._oleobj_

                # 1. Type via ICurve.IsLine / IsCircle; for circles, also read
                #    center/radius/axis (the durable address — circles have no
                #    midpoint, so without this the only address is the fragile
                #    edge index).
                edge_type = "other"
                center_mm: list[float] | None = None
                radius_mm: float | None = None
                axis: list[float] | None = None
                try:
                    curve_raw = ole.InvokeTypes(
                        _DISPID_IEDGE_GET_CURVE, 0, 1, (9, 0), (),
                    )
                    if curve_raw is not None:
                        curve = win32com.client.Dispatch(curve_raw)
                        c_ole = curve._oleobj_
                        try:
                            is_line = c_ole.InvokeTypes(
                                _DISPID_ICURVE_IS_LINE, 0, 1, (11, 0), (),
                            )
                            if bool(is_line):
                                edge_type = "line"
                        except Exception:
                            pass
                        if edge_type == "other":
                            try:
                                is_circle = c_ole.InvokeTypes(
                                    _DISPID_ICURVE_IS_CIRCLE, 0, 1, (11, 0), (),
                                )
                                if bool(is_circle):
                                    edge_type = "circle"
                            except Exception:
                                pass
                        if edge_type == "circle":
                            cp = self._read_circle_params_mm(curve)
                            if cp is not None:
                                center_mm, radius_mm, axis = cp
                except Exception:
                    pass

                # 2. Midpoint + length via the shared vertex-read helper — the
                #    same computation _find_edges_by_points matches against.
                midpoint_mm: list[float] | None = None
                length_mm: float | None = None
                mid_len = self._edge_midpoint_and_length_mm(edge)
                if mid_len is not None:
                    midpoint_mm, length_mm, closed = mid_len
                    if closed and center_mm is not None:
                        midpoint_mm = None  # a full circle is addressed by its centre

                result.append({
                    "index": i,
                    "body_name": b_name,
                    "type": edge_type,
                    "midpoint_mm": midpoint_mm,
                    "length_mm": length_mm,
                    # Circle-only durable address (None for line/other edges).
                    "center_mm": center_mm,
                    "radius_mm": radius_mm,
                    "axis": axis,
                })
        return result

    @_in_one_command
    def list_faces(self, body_name: str | None = None) -> list[dict]:
        """Enumerate faces of one or all solid bodies in the active part.

        Mirror of list_edges for faces. Returns one dict per face with
        index, body name, type (planar/cylindrical/conical/spherical/
        other), centroid (in mm), area (in mm²), normal (for planar
        faces only), radius_mm + axis (for cylindrical faces only;
        None otherwise — the geometry-side bore Ø used by internal-
        feature verification), and box_mm (the face's 6-tuple AABB in
        mm — its axial span feeds geometric through-vs-blind detection).
        The CENTROID is the durable address used by create_sketch_on_face
        — same pattern as edge midpoints addressing fillet/chamfer.

        Implementation notes:
            - body.GetFaces() returns a tuple of IFace2 dispatches —
              works under late binding (verified at line 4487 in
              _resolve_face_by_position).
            - IFace2.GetBox returns a 6-tuple bounding box; centroid is
              its midpoint. Exact for regular shapes; approximate for
              L-shapes / non-convex faces. Sufficient as a unique
              addressable point per face for v1.
            - Type detection (planar/cylindrical/etc.) requires
              IFace2.GetSurface + ISurface.IsPlane/IsCylinder/IsCone/
              IsSphere. Late binding is unreliable on some IFace2
              method calls (per the edge-listing notes), so we wrap
              each in try/except and fall through to "other" — type
              is informational; addressing is by centroid.
            - Area via IFace2.GetArea — try late binding, fall back
              to None.
            - Normal — only attempted for planar faces. The IFace2
              normal API has the same late-binding issues; fall back
              to None on failure.
        """
        import win32com.client

        model = self._active_part()
        all_bodies = list(self._iter_bodies(model))
        if body_name is not None:
            available = [n for n, _ in all_bodies]
            if body_name not in available:
                raise ValueError(
                    f"Unknown body {body_name!r}. Available: {available!r}"
                )
            target_bodies = [(n, b) for n, b in all_bodies if n == body_name]
        else:
            target_bodies = all_bodies

        result: list[dict] = []
        for b_name, body in target_bodies:
            try:
                faces_raw = body.GetFaces()
            except Exception:
                continue
            if faces_raw is None:
                continue
            for i, raw in enumerate(faces_raw):
                face = win32com.client.Dispatch(raw)

                # 1. Centroid + box: GetBox is the face's 6-tuple bounding box
                #    [xMin,yMin,zMin,xMax,yMax,zMax] (meters). The centroid is its
                #    midpoint; box_mm is surfaced so internal-feature verification can
                #    derive through-vs-blind geometrically (a bore face's axial span vs
                #    the body extent) instead of trusting the flaky feature-definition
                #    read. Both degrade to None if GetBox is unreachable.
                centroid_mm: list[float] | None = None
                box_mm: list[float] | None = None
                try:
                    box = face.GetBox
                    if callable(box):
                        box = box()
                    box_mm = [float(box[k]) / _M_PER_MM for k in range(6)]
                    centroid_mm = [
                        (box_mm[0] + box_mm[3]) / 2.0,
                        (box_mm[1] + box_mm[4]) / 2.0,
                        (box_mm[2] + box_mm[5]) / 2.0,
                    ]
                except Exception:
                    pass

                # 2. Type classification via IFace2.GetSurface →
                #    ISurface.IsPlane / IsCylinder / IsCone / IsSphere.
                # Late binding raises "Member not found" on these (same
                # wall as IEdge.GetCurve / ICurve.IsLine — see DISPID
                # block at the top of the file). Use DISPID + InvokeTypes.
                face_ole = face._oleobj_
                face_type = "other"
                surf = None
                try:
                    surf_raw = face_ole.InvokeTypes(
                        _DISPID_IFACE_GET_SURFACE, 0, 1, (9, 0), (),
                    )
                    if surf_raw is not None:
                        surf = win32com.client.Dispatch(surf_raw)
                        s_ole = surf._oleobj_
                        for label, dispid in (
                            ("planar", _DISPID_ISURFACE_IS_PLANE),
                            ("cylindrical", _DISPID_ISURFACE_IS_CYLINDER),
                            ("conical", _DISPID_ISURFACE_IS_CONE),
                            ("spherical", _DISPID_ISURFACE_IS_SPHERE),
                        ):
                            try:
                                if bool(s_ole.InvokeTypes(
                                    dispid, 0, 1, (11, 0), (),
                                )):
                                    face_type = label
                                    break
                            except Exception:
                                continue
                except Exception:
                    pass

                # 3. Area via IFace2.GetArea — VT_R8 m², convert to mm².
                area_mm2: float | None = None
                try:
                    a = face_ole.InvokeTypes(
                        _DISPID_IFACE_GET_AREA, 0, 1, (5, 0), (),
                    )
                    if a is not None:
                        area_mm2 = float(a) / (_M_PER_MM * _M_PER_MM)
                except Exception:
                    pass

                # 4. Normal — IFace2.Normal is a property-get returning
                # a 3-tuple of doubles (no unit conversion needed —
                # normals are unitless). Only meaningful for planar
                # faces; surface tangents on curved faces vary by
                # position, and the LLM should sketch on a planar
                # subset rather than try to address curvature here.
                normal: list[float] | None = None
                if face_type == "planar":
                    try:
                        n = face_ole.InvokeTypes(
                            _DISPID_IFACE_NORMAL, 0, 2, (12, 0), (),
                        )
                        if n is not None and len(n) >= 3:
                            normal = [
                                float(n[0]), float(n[1]), float(n[2]),
                            ]
                    except Exception:
                        pass

                # 5. Cylinder radius + axis (Phase B) — the geometry-side bore
                # diameter used by internal-feature verification. Live hole-wizard
                # feature dims come back empty, so this is the only path to a bore
                # Ø on COM. Only meaningful for cylindrical faces; None otherwise.
                radius_mm: float | None = None
                axis: list[float] | None = None
                axis_point_mm: list[float] | None = None
                sweep_deg: float | None = None
                axial_mm: list[float] | None = None
                concave: bool | None = None
                if face_type == "cylindrical" and surf is not None:
                    cyl = self._read_cylinder_params_mm(surf)
                    if cyl is not None:
                        axis_point_mm, radius_mm, axis = cyl
                    # How far round the axis the face goes, and where it starts and
                    # ends along it from axis_point_mm. Exact: GetBox is a loose box.
                    try:
                        uv = face_ole.InvokeTypes(
                            _DISPID_IFACE_GET_UV_BOUNDS, 0, 1, (12, 0), ())
                        sweep_deg = math.degrees(uv[1] - uv[0])
                        axial_mm = [uv[2] / _M_PER_MM, uv[3] / _M_PER_MM]
                    except Exception:  # noqa: BLE001 - the box still gives a rough answer
                        pass
                elif face_type == "conical" and surf is not None:
                    # Cone AXIS only (no single radius): enumerate_bores unions
                    # coaxial chamfer cones into a bore's span so a chamfered
                    # through hole doesn't misreport blind.
                    axis = self._read_cone_axis(surf)
                if face_type in ("cylindrical", "conical") and surf is not None:
                    # Convexity: FaceInSurfaceSense=True -> face normal reversed
                    # vs the outward surface normal -> material OUTSIDE the
                    # surface -> a BORE wall / internal chamfer (concave).
                    # False -> outer boss/step face. Bore heuristics skip
                    # concave=False faces. Plain late binding (bool, no args —
                    # same class of call as GetBox); degrade to None (unknown).
                    try:
                        sense = face.FaceInSurfaceSense
                        if callable(sense):
                            sense = sense()
                        concave = bool(sense)
                    except Exception:
                        concave = None

                # 6. Owning feature, bore walls only (a COM round trip per face):
                # ties each hole to the cut that made it. None = not readable.
                feature: str | None = None
                if face_type == "cylindrical" and concave is not False:
                    try:
                        owner = face_ole.InvokeTypes(
                            _DISPID_IFACE_GET_FEATURE, 0, 1, (9, 0), (),
                        )
                        if owner is not None:
                            feature = str(win32com.client.Dispatch(owner).Name)
                    except Exception:
                        pass

                result.append({
                    "index": i,
                    "body_name": b_name,
                    "type": face_type,
                    "centroid_mm": centroid_mm,
                    "area_mm2": area_mm2,
                    "normal": normal,
                    "radius_mm": radius_mm,
                    "axis": axis,
                    "axis_point_mm": axis_point_mm,
                    "sweep_deg": sweep_deg,
                    "axial_mm": axial_mm,
                    "concave": concave,
                    "box_mm": box_mm,
                    "feature": feature,
                })
        return result

    @_in_one_command
    def _find_face_by_centroid(
        self, model, centroid_mm: list[float], tolerance: float = 0.01,
    ):
        """Find the IFace2 dispatch whose centroid matches the given coords.

        Companion to _find_edges_by_points. Iterates body.GetFaces(),
        computes each face's GetBox-midpoint centroid, returns the
        wrapped IFace2 dispatch on a single match. Raises on no-match
        or ambiguous-match.
        """
        import win32com.client
        target = (
            float(centroid_mm[0]),
            float(centroid_mm[1]),
            float(centroid_mm[2]),
        )
        matches = []  # (body_name, face_index, face_dispatch, dist_mm)
        for body_name, body in self._iter_bodies(model):
            try:
                faces_raw = body.GetFaces()
            except Exception:
                continue
            if faces_raw is None:
                continue
            for i, raw in enumerate(faces_raw):
                face = win32com.client.Dispatch(raw)
                try:
                    box = face.GetBox
                    if callable(box):
                        box = box()
                except Exception:
                    continue
                cx = ((box[0] + box[3]) / 2.0) / _M_PER_MM
                cy = ((box[1] + box[4]) / 2.0) / _M_PER_MM
                cz = ((box[2] + box[5]) / 2.0) / _M_PER_MM
                dx = cx - target[0]
                dy = cy - target[1]
                dz = cz - target[2]
                dist = (dx * dx + dy * dy + dz * dz) ** 0.5
                if dist <= tolerance:
                    matches.append((body_name, i, face, dist))
        if not matches:
            raise SolidWorksError(
                f"No face found within {tolerance} mm of centroid "
                f"{centroid_mm!r}. Re-run list_faces() to discover the "
                "current face centroids (geometry may have changed)."
            )
        if len(matches) > 1:
            details = ", ".join(
                f"{bn}.face[{i}] (dist={d:.4f}mm)"
                for bn, i, _, d in matches
            )
            raise SolidWorksError(
                f"Centroid {centroid_mm!r} matched multiple faces within "
                f"{tolerance} mm: {details}. Tighten the coordinate or "
                "increase precision in your call."
            )
        return matches[0]  # (body_name, face_index, face_dispatch, dist)

    # --- sheet metal -------------------------------------------------------

    @staticmethod
    def _bend_allowance(fm, k_factor: float):
        """ICustomBendAllowance with a K-factor. Property-like under late binding;
        the object is itself callable, so _call() would invoke it and fail."""
        allowance = fm.CreateCustomBendAllowance
        allowance.Type = 2  # swBendAllowanceKFactor
        allowance.KFactor = float(k_factor)
        return allowance

    def sheet_metal_base(
        self,
        thickness_mm: float,
        bend_radius_mm: float,
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature:
        """IFeatureManager.InsertSheetMetalBaseFlange, the 16-argument form.
        InsertSheetMetalBaseFlange2 returns None for the same closed sketch (live)."""
        _validate_sheet_metal(k_factor, thickness_mm=thickness_mm, bend_radius_mm=bend_radius_mm)
        model = self._active_part()
        sketch_mgr = model.SketchManager
        name, exited = self._close_profile_sketch(model, sketch_mgr)
        fm = model.FeatureManager
        try:
            feat = fm.InsertSheetMetalBaseFlange(
                thickness_mm * _M_PER_MM, False, bend_radius_mm * _M_PER_MM,
                0.01, 0.01,  # extrude distances: open profiles only
                # FlipExtruDir, not ThickenDir, sets the side of a closed outline;
                # False grows against the sketch normal (live).
                not reverse_direction, 0, 0, 1,
                self._bend_allowance(fm, k_factor), True, 2, 1e-4, 1e-4, 0.5, True)
        except Exception as e:
            raise SolidWorksError(f"Could not create the sheet-metal base: {e}") from e
        if feat is None:
            if exited:
                self._reopen_profile_sketch(model, sketch_mgr, name)
            raise SolidWorksError(
                "SolidWorks made no sheet-metal base. The sketch must be ONE closed outline "
                "(holes inside it are fine). "
                + _sketch_state_note(*self._sketch_state(sketch_mgr), name))
        self._sketch_origin = None
        return Feature(
            name=_feature_name_or(feat, "Base-Flange?"), type="sheet_metal_base",
            dimensions={"thickness": float(thickness_mm)})

    def _sheet_face_at(self, model, point_mm: list[float]):
        """The planar face whose plane and box contain the point (fixed side of a bend)."""
        hits = []
        for f in self.list_faces():
            n, b = f.get("normal"), f.get("box_mm")
            if n is None or b is None or not _in_region(point_mm, [v - 0.01 for v in b[:3]] + [v + 0.01 for v in b[3:]]):
                continue
            if abs(sum(n[i] * (point_mm[i] - f["centroid_mm"][i]) for i in range(3))) < 0.01:
                hits.append(f)
        if not hits:
            raise SolidWorksError(f"fixed_point_mm {point_mm} is not on a flat face of the sheet.")
        return self._faces_by_index(model, [min(hits, key=lambda f: f["area_mm2"] or 0)])[0]

    def sheet_metal_bend(
        self,
        angle_deg: float,
        radius_mm: float,
        fixed_point_mm: list[float],
        k_factor: float = 0.5,
        reverse_direction: bool = False,
    ) -> Feature:
        """IFeatureManager.InsertSheetMetal3dBend (Sketched Bend), verified live.

        The bend-line sketch stays OPEN and is selected at mark 0 together with the
        fixed face, whose pick point tells SolidWorks which side stays. BendPos 0
        centres the bend on the line."""
        _validate_sheet_metal(k_factor, radius_mm=radius_mm, angle_deg=angle_deg)
        if angle_deg >= 180:
            raise ValueError(f"angle_deg must be below 180; got {angle_deg}")
        point = _vector3("fixed_point_mm", fixed_point_mm)
        model = self._active_part()
        sketch_mgr = model.SketchManager
        name = self._live_sketch_name(sketch_mgr)
        if name is None:
            raise SolidWorksError("No active sketch. Draw the bend line on a flat face of the sheet first.")
        face = self._sheet_face_at(model, point)
        model.ClearSelection2(True)
        self._select_by_id2(model.Extension, name, "SKETCH", mark=0, append=False)
        data = self._make_select_data(model, 0)
        data.X, data.Y, data.Z = (v * _M_PER_MM for v in point)
        if not face.Select4(True, data):
            raise SolidWorksError("SolidWorks did not select the fixed face.")
        before = self._geometry_signature(model)
        names = [n for n in self._safe_feature_names() or [] if n != name]
        fm = model.FeatureManager
        try:
            feat = fm.InsertSheetMetal3dBend(
                math.radians(angle_deg), False, radius_mm * _M_PER_MM,
                bool(reverse_direction), 0, self._bend_allowance(fm, k_factor))
        except Exception as e:
            raise SolidWorksError(f"Could not bend the sheet: {e}") from e
        if feat is None or self._geometry_signature(model) == before:
            raise SolidWorksError(
                "SolidWorks did not bend the sheet. The part must come from sheet_metal_base; "
                "the bend line must lie on a flat face and cross the tab; the bend must fit "
                "beside its neighbours and cut-outs. The bend zone is angle_in_radians * "
                "(radius + k_factor * thickness) wide, centred on the line: where it runs past "
                "an inner corner, cut a 0.02 mm slit from the corner to the edge of the zone. "
                + _sketch_state_note(*self._sketch_state(sketch_mgr), name))
        try:
            self._sheet_face_at(model, point)
        except SolidWorksError as e:
            # A point in a hole or on an edge selects the face but not a side.
            self._rollback_new_features(list(names))
            raise SolidWorksError(
                f"SolidWorks folded the side of fixed_point_mm {point} instead of keeping it; the "
                "bend was removed. Pick a point well inside the material, away from holes and "
                "edges, and draw the bend line again.") from e
        self._sketch_origin = None
        return Feature(
            name=_feature_name_or(feat, "Sketched Bend?"), type="sheet_metal_bend",
            dimensions={"angle": float(angle_deg)})

    # --- direct editing (bodies without a feature history) ----------------

    def _faces_by_index(self, model, face_indices: list[dict]) -> list:
        """IFace2 dispatches for {"body_name", "index"} addresses from list_faces."""
        import win32com.client
        _validate_face_indices(face_indices)
        bodies = dict(self._iter_bodies(model))
        faces: dict[str, tuple] = {}
        out = []
        for f in face_indices:
            name = f.get("body_name") or next(iter(bodies), None)
            if name not in bodies:
                raise SolidWorksError(f"Unknown body {name!r}. Available: {list(bodies)!r}")
            if name not in faces:
                faces[name] = tuple(bodies[name].GetFaces() or ())
            if not 0 <= int(f["index"]) < len(faces[name]):
                raise SolidWorksError(
                    f"Face index {f['index']} is out of range for {name!r} "
                    f"(0..{len(faces[name]) - 1}). Re-run list_faces()."
                )
            out.append(win32com.client.Dispatch(faces[name][int(f["index"])]))
        return out

    @_in_one_command
    def _geometry_signature(self, model) -> tuple:
        """Every face's bounding box (0.1 um) - to prove an edit changed something."""
        boxes = []
        for _name, body in self._iter_bodies(model):
            for face in body.GetFaces() or ():
                # The bare pointer: wrapping each face costs five more calls.
                box = getattr(face, "_oleobj_", face).InvokeTypes(
                    _DISPID_IFACE2_GET_BOX, 0, 1, (12, 0), ())
                boxes.append(tuple(round(float(v) * 1e7) for v in box))
        return tuple(sorted(boxes))

    def _volume_mm3(self) -> float | None:
        try:
            return float(self.get_mass_properties()["volume_mm3"])
        except Exception:  # noqa: BLE001 - informational
            return None

    def _direct_edit(self, model, what: str, run, hint: str) -> dict:
        """Run one direct-edit feature and verify it on the geometry.

        SolidWorks can add such a feature that changes nothing and still report
        success, so the faces are compared before and after; a feature that did
        nothing is removed again and reported as an error."""
        before = self._geometry_signature(model)
        volume = self._volume_mm3()
        names = set(self._safe_feature_names() or [])
        try:
            result = run(model.FeatureManager)
        except Exception as e:
            raise SolidWorksError(f"Could not {what}: {e}") from e
        new = [n for n in self._safe_feature_names() or [] if n not in names]
        after = self._geometry_signature(model)
        if not result or after == before or not after:
            self._rollback_new_features(list(names))
            why = "SolidWorks refused it" if not result else (
                "it left no solid" if not after else "the geometry did not change")
            raise SolidWorksError(f"Could not {what}: {why}; the part is unchanged. {hint}")
        return {
            "name": new[-1] if new else what,
            "volume_before_mm3": volume,
            "volume_after_mm3": self._volume_mm3(),
            "faces_before": len(before),
            "faces_after": len(after),
        }

    def _select_faces(self, model, faces: list, mark: int = 1) -> None:
        model.ClearSelection2(True)
        for k, face in enumerate(faces):
            self._select4_face(
                model, face, mark=mark, append=k > 0, face_desc=f"face {k}",
                false_msg=f"SolidWorks did not select face {k} of {len(faces)}.",
            )

    @_in_one_command
    def move_faces(
        self,
        face_indices: list[dict],
        *,
        offset_mm: float = 0.0,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
    ) -> dict:
        """IFeatureManager.InsertMoveFace3 (faces at mark 1), verified live on SW 2026.

        TranslationParams / RotationParams must be VT_R8 arrays, and the one not
        in use a null VARIANT: six zeros as RotationParams makes a translate
        "succeed" without moving anything."""
        t, point, r = _validate_move_faces(
            offset_mm, translate_mm, rotate_axis, rotate_deg, rotate_point_mm)
        model = self._active_part()
        self._ensure_sw_typelib()
        self._select_faces(model, self._faces_by_index(model, face_indices))
        null, r8 = _null_and_r8()
        if offset_mm:
            args = (0, offset_mm < 0, 0.0, abs(offset_mm) * _M_PER_MM, null, null, 0, 0.0)
        elif rotate_deg:
            args = (2, False, 0.0, 0.0, r8([0.0] * 3),
                    r8([v * _M_PER_MM for v in point] + [math.radians(v) for v in r]), 0, 0.0)
        else:
            args = (1, False, 0.0, 0.0, r8([v * _M_PER_MM for v in t]), null, 0, 0.0)
        out = self._direct_edit(
            model, "move the faces", lambda fm: fm.InsertMoveFace3(*args),
            "An imported bore or boss is often two half-cylinders: select both. "
            "The neighbouring faces must be able to extend or trim to the new position: "
            "include tangent fillet faces in the selection or delete_faces them first, "
            "or try a smaller move.",
        )
        if out["faces_after"] > out["faces_before"]:
            out["note"] = (
                f"The part went from {out['faces_before']} to {out['faces_after']} faces. A moved "
                "face that runs into a neighbouring round can leave a thin sliver: look at the "
                "new faces (list_faces within_mm). If one is there, undo, remove that round with "
                "delete_faces, move the faces, then fillet again."
            )
        return {"type": "move_face", "faces": len(face_indices), **out}

    @_in_one_command
    def delete_faces(self, face_indices: list[dict]) -> dict:
        """IModelDocExtension.InsertDeleteFace(1 = delete and patch)."""
        model = self._active_part()
        self._ensure_sw_typelib()
        self._select_faces(model, self._faces_by_index(model, face_indices))
        out = self._direct_edit(
            model, "delete the faces", lambda _fm: model.Extension.InsertDeleteFace(1),
            "The neighbouring faces must close the gap when extended: select ALL faces "
            "of the feature (walls, bottom, fillets, chamfers) in one call.",
        )
        return {"type": "delete_face", "faces": len(face_indices), **out}

    @_in_one_command
    def combine_bodies(self, operation: str, body_names: list[str]) -> dict:
        """IFeatureManager.InsertCombineFeature; first body = main body of a subtract."""
        import pythoncom
        from win32com.client import VARIANT
        _validate_combine(operation, body_names)
        model = self._active_part()
        self._ensure_sw_typelib()
        bodies = dict(self._iter_bodies(model))
        missing = [b for b in body_names if b not in bodies]
        if missing:
            raise SolidWorksError(f"Unknown bodies {missing!r}. Available: {list(bodies)!r}")
        model.ClearSelection2(True)
        chosen = [bodies[b]._oleobj_ for b in body_names]
        main, tools = (chosen[0], chosen[1:]) if operation == "subtract" else (None, chosen)
        out = self._direct_edit(
            model, f"combine the bodies ({operation})",
            lambda fm: fm._oleobj_.InvokeTypes(
                _DISPID_INSERT_COMBINE, 0, 1, (9, 0), ((3, 1), (9, 1), (12, 1)),
                _COMBINE_OPERATIONS[operation], main,
                VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, tools)),
            "The bodies must touch or overlap.",
        )
        return {"type": "combine_bodies", **out, "bodies": self._list_body_names(model)}

    @_in_one_command
    def move_body(
        self,
        body_name: str,
        *,
        translate_mm: list[float] | None = None,
        rotate_axis: str | None = None,
        rotate_deg: float = 0.0,
        rotate_point_mm: list[float] | None = None,
        copies: int = 0,
    ) -> dict:
        """IFeatureManager.InsertMoveCopyBody2 (body at mark 1). The three angles
        go in Z, Y, X order, whatever the typelib's names say (read live)."""
        t, point, r = _validate_move_body(
            translate_mm, rotate_axis, rotate_deg, rotate_point_mm, copies)
        model = self._active_part()
        self._ensure_sw_typelib()
        model.ClearSelection2(True)
        if any(t) and any(r):
            # One feature given both does only the rotation, without an error (live).
            if copies:
                raise ValueError("copies take a translation or a rotation, not both")
            bodies = self._list_body_names(model)
            turned = self.move_body(
                body_name, rotate_axis=rotate_axis, rotate_deg=rotate_deg,
                rotate_point_mm=rotate_point_mm)
            name = next((b for b in turned["bodies"] if b not in bodies), body_name)
            return self.move_body(name, translate_mm=translate_mm)
        if not self._select_body_with_mark(model, body_name, 1):
            raise SolidWorksError(
                f"Unknown body {body_name!r}. Available: {self._list_body_names(model)!r}")
        move = [v * _M_PER_MM for v in t]
        about = [v * _M_PER_MM for v in point]
        rx, ry, rz = (math.radians(v) for v in r)
        out = self._direct_edit(
            model, "move the body", lambda fm: fm.InsertMoveCopyBody2(
                *move, 0.0, *about, rz, ry, rx, copies > 0, max(copies, 1)),
            "Check the body name and the move.",
        )
        return {"type": "move_body", **out, "bodies": self._list_body_names(model)}

    def loft_sketches(
        self,
        profile_sketch_names: list[str],
        *,
        guide_sketch_names: list[str] | None = None,
        cut: bool = False,
        merge: bool = True,
    ) -> Feature:
        """IFeatureManager.InsertProtrusionBlend2 / InsertCutBlend.
        Profiles are selected at mark 1 in loft order, guide curves at mark 2."""
        _validate_loft(profile_sketch_names, guide_sketch_names)
        model = self._active_part()
        self._ensure_sw_typelib()
        self._exit_active_sketch(model.SketchManager)
        model.ClearSelection2(True)
        marked = [(n, 1) for n in profile_sketch_names] + [(n, 2) for n in guide_sketch_names or []]
        for k, (name, mark) in enumerate(marked):
            if not self._select_by_id2(model.Extension, name, "SKETCH", mark=mark, append=k > 0):
                raise SolidWorksError(f"Could not select sketch {name!r} for the loft.")
        fm = model.FeatureManager
        try:
            if cut:
                feat = fm.InsertCutBlend(
                    False, True, False, 1.0, 0, 0, False, 0.0, 0.0, 0, True, True)
            else:
                feat = fm.InsertProtrusionBlend2(
                    False, True, False, 1.0, 0, 0, 1.0, 1.0, True, True,
                    False, 0.0, 0.0, 0, bool(merge), True, True, 0)
        except Exception as e:
            raise SolidWorksError(f"Could not loft the sketches: {e}") from e
        if feat is None:
            raise SolidWorksError(
                "The loft produced no geometry. Each profile must be ONE closed contour on "
                "its own plane, listed in order; guide curves must touch every profile."
            )
        self._sketch_origin = None
        return Feature(
            name=_feature_name_or(feat, "Loft?"),
            type="cut_loft" if cut else "boss_loft", dimensions={},
        )

    def create_spline(self, points_mm: list[list[float]]) -> dict:
        """ISketchManager.CreateSpline2 through the points, on the active sketch."""
        points = _validate_spline_points(points_mm)
        model = self._active_part()
        before = len(self._raw_sketch_segments(model) or ())
        _null, r8 = _null_and_r8()
        flat = [v * _M_PER_MM for x, y in points for v in (x, y, 0.0)]

        def draw():
            return model.SketchManager.CreateSpline2(r8(flat), True)

        try:
            draw()
        except Exception as e:
            raise SolidWorksError(f"Could not create the spline: {e}. Confirm a sketch is active.") from e
        # Counted here: _active_sketch_segment_count sees only lines and arcs.
        if len(self._raw_sketch_segments(model) or ()) <= before:
            raise SolidWorksError("The spline was not drawn. Confirm a sketch is active.")
        return {"points_mm": points}

    def _create_plane_through_points(self, points: list[list[float]]) -> dict:
        """A plane at any angle: three points in a 3D sketch, coincident with each."""
        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_mgr = model.SketchManager
        self._exit_active_sketch(sketch_mgr)
        model.ClearSelection2(True)
        sketch_mgr.Insert3DSketch(True)
        try:
            was = bool(sketch_mgr.AddToDB)
            sketch_mgr.AddToDB = True  # else a point snaps to nearby geometry
        except Exception:  # noqa: BLE001
            was = None
        try:
            made = [sketch_mgr.CreatePoint(*(v * _M_PER_MM for v in p)) for p in points]
        finally:
            if was is not None:
                sketch_mgr.AddToDB = was
            sketch_mgr.Insert3DSketch(True)
        model.ClearSelection2(True)
        for k, p in enumerate(made):
            if p is None or not _wrap_com(p).Select4(k > 0, self._make_select_data(model, k)):
                raise SolidWorksError(f"Could not place point {points[k]} for the plane.")
        plane = model.FeatureManager.InsertRefPlane(4, 0.0, 4, 0.0, 4, 0.0)  # 4 = coincident
        if plane is None:
            raise SolidWorksError(f"SolidWorks made no plane through {points}.")
        return {"name": _feature_name_or(_wrap_com(plane), "Plane?"), "points_mm": points}

    def _import_document(self, path: str) -> dict:
        """Import a neutral file as a new, unsaved part (ISldWorks.LoadFile4)."""
        import pythoncom
        from win32com.client import VARIANT
        if not os.path.isfile(path):
            raise SolidWorksError(f"File not found: {path!r}. Check the absolute path.")
        self._connect()
        null, _r8 = _null_and_r8()
        err = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        try:
            doc = self._sw.LoadFile4(path, "r", null, err)
        except Exception as e:
            raise SolidWorksError(f"Could not import {path!r}: {e}") from e
        if doc is None:
            raise SolidWorksError(f"SolidWorks could not import {path!r} (error {err.value}).")
        model = self._sw.ActiveDoc
        kind = {_SW_DOC_PART: "part", _SW_DOC_ASSEMBLY: "assembly"}.get(int(_call(model.GetType)))
        out = {
            "name": (_call(model.GetTitle) or "").rstrip("* "),
            "path": path, "type": kind or "drawing", "opened": True, "imported": True,
            "errors": int(err.value or 0), "warnings": 0,
        }
        if kind == "part":
            out["bodies"] = self._list_body_names(model)
            if not out["bodies"]:
                out["warning"] = "The import has no solid body (surfaces only)."
        return out

    @_in_one_command
    def create_sketch_on_face(
        self, face_centroid_mm: list[float]
    ) -> dict:
        """Start a new sketch on a face (addressed by its centroid).

        Mirror of create_sketch but for face-anchored sketches. Use
        list_faces() to discover face centroids, then pass one here to
        sketch on it. Subsequent create_circle / create_rectangle /
        create_line / create_slot calls add geometry to the sketch
        exactly the same as a default-plane sketch; extrude_sketch /
        extrude_cut close it.

        Implementation notes:
            - Validates the centroid argument shape up-front.
            - Uses _find_face_by_centroid to locate the IFace2 dispatch
              within tolerance.
            - Selection: face.Select4(append=False, ISelectData(mark=0))
              — Mark=0 is the SW-default mark for "sketch on this".
            - InsertSketch toggles the SW SketchManager into edit mode.
            - Reads back the new sketch's name from FeatureManager —
              same mechanic as create_sketch.
        """
        if (
            not isinstance(face_centroid_mm, (list, tuple))
            or len(face_centroid_mm) != 3
        ):
            raise ValueError(
                f"face_centroid_mm must be a 3-element [x, y, z] "
                f"list/tuple; got {face_centroid_mm!r}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_mgr = model.SketchManager

        # Validate the face BEFORE touching sketch state (a bad centroid must
        # not close the user's open sketch as a side effect).
        body_name, face_index, face, _ = self._find_face_by_centroid(
            model, list(face_centroid_mm)
        )
        # An already-open sketch would make the InsertSketch toggle below
        # CLOSE it and report success — exit it first (mirrors create_sketch),
        # then re-find the face: exiting can rebuild and stale the pointer.
        closed_prior = self._exit_active_sketch(sketch_mgr)
        if closed_prior is not None:
            body_name, face_index, face, _ = self._find_face_by_centroid(
                model, list(face_centroid_mm)
            )

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Select the face at Mark=0 (the SW-default mark for "sketch
        # this entity").
        self._select4_face(
            model, face, mark=0, append=False,
            face_desc=f"{face_centroid_mm!r}",
            false_msg=(
                f"IFace2.Select4 returned False for face at "
                f"{face_centroid_mm!r} (body={body_name!r}, "
                f"index={face_index}). The face may be hidden or the "
                "view may need reorienting before sketching."
            ),
        )

        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                f"Could not start the sketch on the selected face: {e}"
            ) from e
        self._require_sketch_opened(sketch_mgr)

        # Read back the new sketch's name — most-recently-added
        # ProfileFeature is the new sketch (mirrors create_sketch).
        sketch_name = self._last_sketch_name(model)
        self._sketch_origin = "face"
        # Look up the face's normal from list_faces so we can return
        # the sketch-axis mapping. list_faces is cheap relative to the
        # InsertSketch we just performed; the per-face normal is
        # already computed there.
        face_normal: list[float] | None = None
        try:
            for f in self.list_faces(body_name):
                if f.get("index") == face_index and f.get("normal") is not None:
                    face_normal = f["normal"]
                    break
        except Exception:
            face_normal = None
        target_centroid = [
            float(face_centroid_mm[0]),
            float(face_centroid_mm[1]),
            float(face_centroid_mm[2]),
        ]
        # The convention is only a fallback: it is wrong on some tilted faces.
        axis_mapping = _make_sketch_axis_mapping(face_normal, target_centroid)
        if axis_mapping is not None:
            axis_mapping = self._live_sketch_axis_mapping(sketch_mgr) or axis_mapping
        out = {
            "name": sketch_name,
            "face_centroid_mm": target_centroid,
            "body_name": body_name,
            "sketch_axis_mapping": axis_mapping,
            "sketch_active": True,
        }
        if closed_prior:
            out["closed_prior_sketch"] = closed_prior
        return out

    def extrude_sketch(
        self,
        depth_mm: float,
        end_condition: str = "blind",
        reverse_direction: bool = False,
        merge: bool = True,
        draft_deg: float = 0.0,
        start_offset_mm: float = 0.0,
    ) -> Feature:
        """Exit the active sketch and extrude it as a boss feature.

        Args:
            depth_mm: Extrusion depth in mm. Must be positive.
            end_condition: "blind" (fixed depth, default) or "through_all"
                (depth ignored, extrudes to the next surface).
            reverse_direction: Flip the extrude direction relative to
                the default. **The default depends on the sketch's
                origin** (Milestone 3 commit 4):
                - **Plane-anchored sketches** (default planes, ref planes):
                  default = SW's default direction (e.g. +Z from Front).
                - **Face-anchored sketches** (create_sketch_on_face):
                  default = INTO the body, opposite of the face's
                  outward normal — the typical chained-feature intent.
                `reverse_direction=True` flips whichever default applies.
            merge: If True (default), the new boss merges with any existing
                solid material it touches.
        """
        if depth_mm <= 0:
            raise ValueError(f"depth_mm must be positive; got {depth_mm}")
        if end_condition not in _BOSS_END_CONDITIONS:
            raise ValueError(
                f"end_condition must be one of {list(_BOSS_END_CONDITIONS)}; got {end_condition!r}"
            )
        _validate_draft_deg(draft_deg)
        end_cond_int = _BOSS_END_CONDITIONS[end_condition]
        # Compute effective Dir flag. Face-anchored sketches default to
        # Dir=True (into body, opposite of face normal). reverse_direction
        # XORs the default.
        face_anchored = self._sketch_origin == "face"
        effective_dir = face_anchored != bool(reverse_direction)

        model = self._active_part()
        sketch_mgr = model.SketchManager
        # Capture the sketch's name BEFORE exit so we can name it in any
        # failure message — helps the caller find / fix it in SW UI.
        sketch_name_before, sketch_was_exited = self._close_profile_sketch(
            model, sketch_mgr
        )

        def _try_re_enter_sketch() -> str:
            """If we just exited the sketch and the extrude failed, toggle
            back into the sketch so the caller can edit the profile and
            retry. Without this, the failed-extrude path leaves the
            sketch closed and any subsequent create_line / create_arc
            calls would silently drop onto the floor. Returns the
            sketch_state tail read LIVE afterwards — the re-open is never
            claimed unless it verifiably happened."""
            if sketch_was_exited:
                self._reopen_profile_sketch(model, sketch_mgr, sketch_name_before)
            return _sketch_state_note(
                *self._sketch_state(sketch_mgr), sketch_name_before
            )

        depth_m = depth_mm * _M_PER_MM
        fm = model.FeatureManager
        try:
            new_feat = fm.FeatureExtrusion3(
                True,             # Sd: single direction
                False,            # Flip: don't flip
                bool(effective_dir),  # Dir: see effective_dir comment
                end_cond_int,     # T1: end condition direction 1
                _SW_END_COND_BLIND,  # T2: ignored (single direction)
                depth_m,          # D1
                0.0,              # D2 (ignored)
                bool(draft_deg), False,     # Dchk1, Dchk2: draft on/off
                draft_deg < 0, False,       # Ddir1: True widens away from the sketch
                math.radians(abs(draft_deg)), 0.0,  # Dang1, Dang2
                False, False,     # OffsetReverse1, OffsetReverse2
                False, False,     # TranslateSurface1, TranslateSurface2
                bool(merge),      # Merge: True merges with existing solid;
                                  # False keeps as a separate body
                True,             # UseFeatScope
                True,             # UseAutoSelect
                _START_CONDITION_TO_T0["offset"] if start_offset_mm else _SW_START_SKETCH_PLANE,
                abs(start_offset_mm) * _M_PER_MM,  # StartOffset
                # SolidWorks measures the offset along the sketch normal whatever
                # Dir says; ours is along the extrude direction (Dir=True: reversed).
                (start_offset_mm < 0) != bool(effective_dir),  # FlipStartOffset
            )
        except Exception as e:
            note = _try_re_enter_sketch()
            raise SolidWorksError(
                f"Could not extrude the sketch: {e}. {note}"
            ) from e
        if new_feat is None:
            note = _try_re_enter_sketch()
            raise SolidWorksError(
                "The extrude produced no geometry: the sketch may be empty, "
                "open, or self-intersecting — fix the profile (close gaps, "
                f"remove duplicates) and retry. {note}"
            )

        # Sketch consumed — clear origin tracking.
        self._sketch_origin = None

        # Read back the feature name from the freshly-created IFeature.
        feat_name = _feature_name_or(new_feat, "Boss-Extrude?")

        return Feature(
            name=feat_name,
            type="boss_extrude",
            dimensions={"D1": float(depth_mm)},
        )

    def extrude_cut(
        self,
        depth_mm: float = 0.0,
        end_condition: str = "blind",
        reference_name: str | None = None,
        target_bodies: list[str] | None = None,
        offset_reverse: bool = False,
        reverse_direction: bool = False,
        start_condition: str = "sketch_plane",
        start_offset_mm: float = 0.0,
        start_flip: bool = False,
        draft_deg: float = 0.0,
    ) -> Feature:
        """Exit the active sketch and cut material from the part using it.

        See server.py's @mcp.tool docstring for the user-facing semantics of
        each end_condition + the `target_bodies` Feature Scope behavior.

        Implementation notes:
            - All conditions use Sd=True (single FeatureCut4 call). The
              symmetric (mid_plane) and both-directions (through_all_both)
              behaviors are encoded in T1, NOT in Sd=False.
            - Reference end conditions (up_to_surface, offset_from_surface,
              up_to_body) require the reference entity to be selected with
              Mark=32 BEFORE FeatureCut4 — pywin32 late binding cannot pass
              the reference through the call args.
            - target_bodies switches feature scope from auto (UseAutoSelect=True)
              to the Mark=8 pre-selection set (UseAutoSelect=False).
            - `reverse_direction` flips the FeatureCut4 `Dir` argument. The
              tool's working default is `Dir=True` (which goes INTO the body
              for a sketch on the body's front face — the common
              case). Pass `reverse_direction=True` to flip back to the SW
              "default" cut direction — needed when the sketch is on the
              back face of a body, on a reference plane interior to the
              body, or in any orientation where the body lies opposite the
              normal direction.
        """
        model = self._active_part()
        available_bodies = self._list_body_names(model)
        _validate_extrude_cut_args(
            depth_mm=depth_mm,
            end_condition=end_condition,
            reference_name=reference_name,
            target_bodies=target_bodies,
            available_bodies=available_bodies,
            start_condition=start_condition,
            start_offset_mm=start_offset_mm,
        )
        _validate_draft_deg(draft_deg)
        # Start condition (FeatureCut4 T0): default begins at the sketch plane;
        # 'offset' begins start_offset_mm off it, so a sketch on a real outer face
        # can carve a mid-body band without an interior (zombie-prone) plane.
        t0 = _START_CONDITION_TO_T0[start_condition]
        start_offset_m = start_offset_mm * _M_PER_MM if start_condition == "offset" else 0.0

        t1 = _CUT_END_CONDITION_TO_T1[end_condition]
        # D1 is consumed for blind (total depth), mid_plane (TOTAL depth — SW
        # splits internally; do NOT pre-divide), and offset_from_surface
        # (offset distance past the reference face). Ignored for everything
        # else; pass 0.0 to make that explicit at the call site.
        if end_condition in _CUT_END_CONDITIONS_REQUIRING_DEPTH:
            d1_m = depth_mm * _M_PER_MM
        else:
            d1_m = 0.0

        sketch_mgr = model.SketchManager
        # Capture the active sketch's name BEFORE exit — we may need to
        # re-select it explicitly later because IFace2.Select4 / IRefPlane.Select4
        # for reference end conditions wipes the implicit Mark=0 sketch from
        # the selection set despite append=True.
        #
        # The exited sketch stays in the selection at Mark=0 (FeatureCut4 reads
        # it as the cut profile). Do NOT call ClearSelection2 here — it would
        # wipe that profile selection.
        sketch_name, sketch_was_exited = self._close_profile_sketch(model, sketch_mgr)

        def _try_re_enter_sketch() -> str:
            """If we exited the sketch and the cut failed, toggle back so
            the caller can edit the profile and retry. Mirrors the
            recovery in extrude_sketch — without this, a failed
            FeatureCut4 leaves the sketch closed and any subsequent
            create_line / create_arc calls would silently no-op.
            (The visor-hook live test on 2026-05-10 hit this failure
            mode in extrude_sketch.) Returns the LIVE
            sketch_state tail — the re-open is verified, never assumed."""
            if sketch_was_exited:
                self._reopen_profile_sketch(model, sketch_mgr, sketch_name)
            return _sketch_state_note(*self._sketch_state(sketch_mgr), sketch_name)

        # Pre-select reference geometry (Mark=32) for reference end conditions.
        # All three reference types (SOLIDBODY / refplane / FACE) go through
        # ISelectData-based select calls because SelectByID2's Mark argument
        # silently slips under InvokeTypes (the SelectionManager records
        # garbage Mark values, and FeatureCut4 then can't find the reference).
        #
        # Order matters for FACE/PLANE references: IRefPlane.Select4 /
        # IFace2.Select4 wipe the implicit Mark=0 sketch from the selection
        # despite append=True. So for those reference types we explicitly
        # clear, select the sketch at Mark=0, *then* append the reference at
        # Mark=32. SOLIDBODY references via IBody2.Select2 don't wipe the
        # sketch, so they keep the simpler "append onto whatever's there" flow.
        if end_condition in _CUT_REFERENCE_END_CONDITIONS:
            ref_type = self._infer_reference_type(end_condition, reference_name)
            if ref_type in ("PLANE", "FACE") and sketch_name is not None:
                # Clear, then re-select the sketch at Mark=0 so we have a
                # clean baseline before appending the reference.
                try:
                    model.ClearSelection2(True)
                except Exception:
                    pass
                self._reselect_sketch_at_mark0(model, sketch_name)
            if ref_type == "SOLIDBODY":
                ok = self._select_body_with_mark(
                    model, reference_name, _SW_MARK_REF_GEOMETRY,
                )
            elif ref_type == "PLANE":
                ok = self._select_refplane_with_mark(
                    model, reference_name, _SW_MARK_REF_GEOMETRY,
                )
            else:  # FACE
                ok = self._select_face_with_mark(
                    model, reference_name, _SW_MARK_REF_GEOMETRY,
                )
                # The SW UI treats reference planes interchangeably with
                # faces for "up to surface" / "offset from surface". If the
                # FACE lookup failed, retry as a refplane in case the user
                # passed a plane name that didn't match our PLANE heuristic.
                if not ok and end_condition in ("up_to_surface", "offset_from_surface"):
                    ok = self._select_refplane_with_mark(
                        model, reference_name, _SW_MARK_REF_GEOMETRY,
                    )
            if not ok:
                note = _sketch_state_note(*self._sketch_state(sketch_mgr), sketch_name)
                raise SolidWorksError(
                    f"Could not select reference {reference_name!r} for "
                    f"end_condition={end_condition!r}. Names are locale- "
                    "and modeling-order-sensitive; copy them verbatim from "
                    f"get_active_part_info. {note}"
                )

        # Pre-select target bodies (Mark=1) when restricted Feature Scope is
        # requested. UseAutoSelect=False tells SW to use exactly these bodies.
        # Bodies go through IBody2.Select2 + ISelectData (see comment above).
        use_auto_select = True
        if target_bodies:
            for body_name in target_bodies:
                ok = self._select_body_with_mark(
                    model, body_name, _SW_MARK_FEATURE_SCOPE_BODY,
                )
                if not ok:
                    note = _sketch_state_note(*self._sketch_state(sketch_mgr), sketch_name)
                    raise SolidWorksError(
                        f"Could not select solid body {body_name!r} for "
                        f"Feature Scope (target_bodies). {note}"
                    )
            use_auto_select = False

        fm = model.FeatureManager
        both = end_condition == "through_all_both"
        note_flipped = None
        try:
            # Dir argument: the default depends on the sketch's origin
            # (Milestone 3 commit 4). Both defaults produce "cut INTO the body"
            # — the typical intent — but the underlying Dir
            # flag flips between sketch contexts:
            #   - plane-anchored (Front/Top/Right/refplane): Dir=True
            #     (cut into body; the historic default for default-plane
            #     sketches like the disc-bore case).
            #   - face-anchored (create_sketch_on_face): Dir=False
            #     (cut INTO body, opposite the face's outward normal).
            # `reverse_direction=True` flips whichever default applies,
            # for sketches whose orientation breaks this heuristic
            # (sketch on back face of a body, sketch on a reference
            # plane interior to the body, etc.).
            face_anchored = self._sketch_origin == "face"
            default_dir = not face_anchored
            dir_arg = default_dir != bool(reverse_direction)
            def cut(direction: bool):
                return fm.FeatureCut4(
                    not both,         # Sd. T1 = ThroughAllBoth with Sd=True cuts ONE
                                      # side only (live), so both sides are two
                                      # through-all directions.
                    False,            # Flip: keep DEFAULT side (cut INSIDE the
                                      # closed profile — i.e. drill the hole).
                                      # True would cut OUTSIDE the profile and
                                      # destroy the body's material around the
                                      # cylinder.
                    direction,        # Dir: see comment above re reverse_direction
                    _SW_END_COND_THROUGH_ALL if both else t1,  # T1: end condition, side 1
                    _SW_END_COND_THROUGH_ALL if both else _SW_END_COND_BLIND,  # T2: side 2
                    d1_m,             # D1
                    d1_m,             # D2 (ignored when Sd=True)
                    bool(draft_deg), False,     # Dchk1, Dchk2: draft on/off
                    draft_deg < 0, False,       # Ddir1: True widens away from the sketch
                    math.radians(abs(draft_deg)), 0.0,  # Dang1, Dang2
                    offset_reverse, False,  # OffsetReverse1, OffsetReverse2
                    False, False,     # TranslateSurface1, TranslateSurface2
                    False,            # NormalCut: sheet metal only
                    True,             # UseFeatScope
                    use_auto_select,  # UseAutoSelect: False when target_bodies pre-selected
                    False,            # AssemblyFeatureScope (cutting in a part)
                    False,            # AutoSelectComponents
                    False,            # PropagateFeatureToParts
                    t0,               # T0: start condition (sketch plane / offset)
                    start_offset_m,   # StartOffset (m)
                    bool(start_flip), # FlipStartOffset
                    True,             # OptimizeGeometry
                )

            new_feat = cut(dir_arg)
            if (new_feat is None and end_condition in ("blind", "through_all", "up_to_next")
                    and self._reselect_after_refusal(model, sketch_name, target_bodies)):
                # No material on that side. A cut that removes nothing is never
                # meant, so the other side is tried, and the result says so.
                new_feat = cut(not dir_arg)
                if new_feat is not None:
                    note_flipped = (
                        "There was no material on the requested side of the sketch, so the "
                        f"cut goes the other way (as reverse_direction={not reverse_direction}).")
        except Exception as e:
            note = _try_re_enter_sketch()
            raise SolidWorksError(
                f"Could not perform the cut-extrude operation: {e}. {note}"
            ) from e
        if new_feat is None:
            note = _try_re_enter_sketch()
            # Priority-ordered hypothesis list — most-common-cause first based
            # on the live regressions we've actually hit:
            hints = [
                "the cut direction is wrong (the body lies opposite the side "
                "the cut is going) — try calling again with "
                "`reverse_direction=True`; default Dir works for the common "
                "'sketch on a body's front face, cut into the body' case "
                "but flips wrong for sketches on the back face or on a "
                "reference plane interior to the body",
                "the active sketch is empty, open, self-intersecting, or has "
                "more than one closed contour SW can't unambiguously pick",
                "the sketch profile doesn't geometrically intersect any solid "
                "material in the cut path",
            ]
            if end_condition in _CUT_REFERENCE_END_CONDITIONS:
                hints.append(
                    f"the reference {reference_name!r} doesn't geometrically "
                    f"constrain the cut volume (e.g. lies entirely outside "
                    f"the cut path) — verify the name matches a face/plane/"
                    f"body that actually bounds the cut"
                )
            if target_bodies:
                hints.append(
                    f"target_bodies {target_bodies!r} doesn't include any "
                    f"body the cut profile geometrically intersects"
                )
            raise SolidWorksError(
                "The cut-extrude produced no geometry. Likely causes (in "
                "priority order): "
                + "; ".join(f"({i+1}) {h}" for i, h in enumerate(hints))
                + f". {note}"
            )

        feat_name = _feature_name_or(new_feat, "Cut-Extrude?")

        # Sketch consumed — clear origin tracking.
        self._sketch_origin = None

        return Feature(
            name=feat_name,
            type="cut_extrude",
            dimensions={"D1": float(depth_mm)},
            note=note_flipped,
        )

    def _reselect_after_refusal(self, model, sketch_name, target_bodies) -> bool:
        """Select a refused cut's inputs again; False if that is not possible."""
        if sketch_name is None:
            return False
        try:
            model.ClearSelection2(True)
            self._reselect_sketch_at_mark0(model, sketch_name)
            return all(self._select_body_with_mark(model, b, _SW_MARK_FEATURE_SCOPE_BODY)
                       for b in target_bodies or ())
        except Exception:  # noqa: BLE001 - the original refusal is reported
            return False

    # Origin axes by name: which two default planes meet in them.
    _ORIGIN_AXES = {"x": ("front", "top"), "y": ("front", "right"), "z": ("top", "right")}

    def _origin_axis(self, model, axis_name: str) -> str:
        """'x' / 'y' / 'z' -> the name of a reference axis through the origin,
        created on first use. Any other name is returned as it is. The axis
        names SolidWorks gives depend on its language, so a batch cannot know
        them in advance."""
        planes = self._ORIGIN_AXES.get(axis_name.strip().lower())
        if planes is None:
            return axis_name
        wanted = f"Axis_{axis_name.strip().upper()}"
        if wanted in self._list_feature_names(model):
            return wanted
        made = self.create_reference_axis(*planes)["name"]
        for f in self._iter_features(model):
            if _call(f.Name) == made:
                try:
                    f.Name = wanted
                    return wanted
                except Exception:  # noqa: BLE001 - the given name works too
                    break
        return made

    def revolve_sketch(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
        merge: bool = True,
    ) -> Feature:
        """Revolve the active sketch around an axis (boss-revolve).

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.FeatureRevolve2. Verified empirically
              to take 20 args on SW 2024 via brute-force arg count probe
              (scripts/diag_revolve8.py); other arg counts raise
              "Parameter not optional" or "Invalid number of parameters".
              The signature in this binding is:
                SingleDir, IsSolid, IsThin, IsCutThin, ReverseDir,
                BothDirectionUpToSameEntity, RevType1, RevType2, RevAngle1,
                RevAngle2, OffsetReverse1, OffsetReverse2, OffsetDistance1,
                OffsetDistance2, ThinType, ThinThickness1, ThinThickness2,
                Merge, UseFeatScope, UseAutoSelect.
              Note: NO T0 parameter (the docs site has it; this build does
              not). RevType2 IS present (the docs site sometimes omits it).
            - Pre-selection: sketch at Mark=0 from InsertSketch toggle exit;
              axis appended via SelectByID2(AXIS) at Mark=4. Selecting via
              IFeature.Select2 registers the axis as type=FEATURE which
              FeatureRevolve2 doesn't recognize as an axis (same SW quirk
              circular_pattern works around).
            - RevType1=RevType2=0 (BLIND, swRevolveType_e.swRevolveTypeOneDirection).
            - Returns IFeature directly. On None, raises with a hint list.
        """
        import math

        if not isinstance(axis_name, str) or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if not (0 < angle_deg <= 360):
            raise ValueError(
                f"angle_deg must be in (0, 360]; got {angle_deg}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()

        sketch_mgr = model.SketchManager
        closed = self._close_profile_sketch(model, sketch_mgr)
        if axis_name.strip().lower() in self._ORIGIN_AXES:
            axis_name = self._origin_axis(model, axis_name)
            model.ClearSelection2(True)
            self._reselect_sketch_at_mark0(model, closed[0])

        # Sketch is at Mark=0 from the exit. Append the axis
        # at Mark=4 via SelectByID2(AXIS) — verified live.
        ext = model.Extension
        axis_ok = self._select_by_id2(
            ext, axis_name, "AXIS", mark=4, append=True,
        )
        if not axis_ok:
            raise SolidWorksError(
                f"Could not select axis {axis_name!r} via SelectByID2(AXIS). "
                "Use 'x', 'y' or 'z' for an axis through the origin, or the name "
                "returned by create_reference_axis."
            )

        fm = model.FeatureManager
        angle_rad = math.radians(angle_deg)
        pre_names = self._safe_feature_names()
        try:
            new_feat = fm.FeatureRevolve2(
                True,                         # 1  SingleDir
                True,                         # 2  IsSolid
                False,                        # 3  IsThin
                False,                        # 4  IsCutThin
                bool(reverse_direction),      # 5  ReverseDir
                False,                        # 6  BothDirectionUpToSameEntity
                0,                            # 7  RevType1 (0 = BLIND)
                0,                            # 8  RevType2 (ignored; SingleDir=True)
                angle_rad,                    # 9  RevAngle1
                0.0,                          # 10 RevAngle2
                False, False,                 # 11,12 OffsetReverse1, OffsetReverse2
                0.0, 0.0,                     # 13,14 OffsetDistance1, OffsetDistance2
                0,                            # 15 ThinType
                0.0, 0.0,                     # 16,17 ThinThickness1, ThinThickness2
                bool(merge),                  # 18 Merge
                True,                         # 19 UseFeatScope
                True,                         # 20 UseAutoSelect
            )
        except Exception as e:
            raise SolidWorksError(f"FeatureRevolve2 failed: {e}") from e
        if new_feat is None:
            raise SolidWorksError(
                "FeatureRevolve2 returned None. Likely causes: "
                "(1) the sketch profile crosses the axis (revolve profiles "
                "must lie entirely on one side of the axis); "
                "(2) the sketch is open or self-intersecting; "
                f"(3) the axis {axis_name!r} is non-coplanar with the "
                "sketch plane."
            )

        self._sketch_origin = None

        feat_name = _feature_name_or(new_feat, "Revolve?")

        return Feature(
            name=feat_name,
            type="boss_revolve",
            dimensions=self._checked_revolve_angle(
                model, feat_name, angle_deg, pre_names
            ),
        )

    def _checked_revolve_angle(
        self, model, feat_name: str, asked_deg: float, pre_names: list[str] | None
    ) -> dict:
        """The revolve's D1 as SolidWorks built it, in degrees.

        Reports what was measured, not what was asked. A different angle removes
        the feature and raises; an unreadable one returns {} (no claim)."""
        import math

        try:
            built = math.degrees(
                float(_call(model.Parameter(f"D1@{feat_name}").SystemValue))
            )
        except Exception:  # noqa: BLE001 - not readable is not a wrong angle
            return {}
        if abs(built - asked_deg) > 0.01:
            self._rollback_new_features(pre_names)
            raise SolidWorksError(
                f"SolidWorks revolved {built:.2f} degrees instead of "
                f"{asked_deg:g}. The feature {feat_name!r} was removed; its "
                "sketch is still there."
            )
        return {"D1": round(built, 6)}

    def revolve_cut(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
    ) -> Feature:
        """Revolve-cut the active sketch around an axis (subtract material).

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.FeatureRevolveCut2; argument order in
              _revolve_cut_args. It is NOT FeatureRevolve2's order, and SW
              accepts the wrong one without an error.
            - Pre-selection identical to revolve_sketch (sketch Mark=0
              from InsertSketch exit, axis Mark=4 via SelectByID2(AXIS)).
        """
        if not isinstance(axis_name, str) or not axis_name.strip():
            raise ValueError("axis_name must be a non-empty string")
        if not (0 < angle_deg <= 360):
            raise ValueError(
                f"angle_deg must be in (0, 360]; got {angle_deg}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()

        sketch_mgr = model.SketchManager
        closed = self._close_profile_sketch(model, sketch_mgr)
        if axis_name.strip().lower() in self._ORIGIN_AXES:
            axis_name = self._origin_axis(model, axis_name)
            model.ClearSelection2(True)
            self._reselect_sketch_at_mark0(model, closed[0])

        ext = model.Extension
        axis_ok = self._select_by_id2(
            ext, axis_name, "AXIS", mark=4, append=True,
        )
        if not axis_ok:
            raise SolidWorksError(
                f"Could not select axis {axis_name!r} via SelectByID2(AXIS). "
                "Use 'x', 'y' or 'z' for an axis through the origin, or the name "
                "returned by create_reference_axis."
            )

        fm = model.FeatureManager
        pre_names = self._safe_feature_names()
        try:
            new_feat = fm.FeatureRevolveCut2(
                *_revolve_cut_args(angle_deg, reverse_direction)
            )
        except Exception as e:
            raise SolidWorksError(f"FeatureRevolveCut2 failed: {e}") from e
        if new_feat is None:
            raise SolidWorksError(
                "FeatureRevolveCut2 returned None. Likely causes: "
                "(1) the sketch profile crosses the axis; "
                "(2) the cut profile doesn't intersect existing material; "
                f"(3) the axis {axis_name!r} is non-coplanar with the "
                "sketch plane."
            )

        self._sketch_origin = None

        feat_name = _feature_name_or(new_feat, "Cut-Revolve?")

        return Feature(
            name=feat_name,
            type="cut_revolve",
            dimensions=self._checked_revolve_angle(
                model, feat_name, angle_deg, pre_names
            ),
        )

    def _list_body_names(self, model) -> list[str]:
        """Enumerate solid-body names in a part.

        Used by extrude_cut for `target_bodies` validation and for the
        `bodies` field on PartInfo. Single-body parts return a single name.

        Falls back to an empty list when GetBodies2 isn't reachable —
        downstream validation will then reject any non-None target_bodies as
        "unknown body" rather than crashing the whole call.
        """
        return [name for name, _ in self._iter_bodies(model)]

    def _iter_bodies(self, model):
        """Yield (name, IBody2) pairs for every solid body in the active part.

        IBody2 pointers are needed by `_select_body_with_mark` — `SelectByID2`
        with Mark via InvokeTypes loses the Mark integer (pywin32 BYREF frame
        slip), so body-by-mark selection has to go through `IBody2.Select2`
        with an ISelectData carrying the mark instead.
        """
        try:
            bodies = model.GetBodies2(_SW_BODY_TYPE_SOLID, False)
        except Exception:
            return
        if bodies is None:
            return
        for b in bodies:
            if b is None:
                continue
            try:
                n = b.Name
                if callable(n):
                    n = n()
                yield str(n), b
            except Exception:
                continue

    def _active_sketch_segment_count(self, model) -> int:
        """Number of segments in the currently active sketch, or -1 if none.

        Used as a before/after baseline by `_verify_sketch_grew` so the
        sketch primitives can detect SW silently rejecting their COM call —
        e.g. CreateCircleByRadius on a sketch plane that's coincident with
        existing solid material returns success-shaped output but never
        actually adds a segment.

        Counts lines + arcs, which is all the primitives draw (a circle is an
        arc). Two integers take the same time in any sketch; the segment array
        costs 5 ms or more per segment, so every line cost more than the last.
        """
        try:
            sketch = model.SketchManager.ActiveSketch
            if sketch is None:
                return -1
            return int(_call(sketch.GetLineCount)) + int(_call(sketch.GetArcCount))
        except Exception:
            return -1

    @staticmethod
    def _raw_sketch_segments(model) -> tuple | None:
        """The open sketch's segments as bare COM pointers; None = no sketch.

        Reading `sketch.GetSketchSegments` the normal way makes pywin32 wrap
        every segment, 10-20 ms each. The bare array is several times faster,
        but still grows with the sketch: do not use it just to count."""
        sketch = model.SketchManager.ActiveSketch
        if sketch is None:
            return None
        ole = getattr(sketch, "_oleobj_", None)
        if ole is None:
            return tuple(_com_get(sketch, "GetSketchSegments") or ())
        return tuple(
            ole.Invoke(ole.GetIDsOfNames("GetSketchSegments"), 0, 1, True) or ()
        )

    def _sketch_segments_by_key(self, model) -> dict:
        """{(type, id): bare segment}. Ids are only unique within a type: the
        first line and the first arc of a sketch have the same one."""
        segments = self._raw_sketch_segments(model) or ()
        if not segments:
            return {}
        if not hasattr(segments[0], "Invoke"):
            return {(_call(g.GetType), _call(g.GetID)): g for g in segments}
        # Every kind of segment comes as ISketchSegment: same ids for all.
        ids = [segments[0].GetIDsOfNames(n) for n in ("GetType", "GetID")]
        return {
            tuple(g.Invoke(i, 0, 1, True) for i in ids): g for g in segments
        }

    def _exact_retry_if_empty(self, model, before: int, draw) -> bool:
        """Retry a sketch primitive ONCE in exact mode (AddToDB) if it added no
        segment. With inference on, SW can silently drop a small entity near
        the sketch origin (reproduced live: a leftover sketch holding far
        geometry on the same face). Exact mode skips inference; the previous
        mode is restored.
        Returns True when the retry ran (the caller's growth check still
        decides success). Mirrors the add-in's DrawSketchPrimitive."""
        if before < 0 or self._active_sketch_segment_count(model) > before:
            return False
        sketch_mgr = model.SketchManager
        try:
            previous = bool(sketch_mgr.AddToDB)
        except Exception:
            return False
        if previous:
            return False
        try:
            sketch_mgr.AddToDB = True
            draw()
        except Exception:
            pass
        finally:
            try:
                sketch_mgr.AddToDB = previous
            except Exception:
                pass
        return True

    def _redraw_if_moved(
        self, model, what: str, redraw, drawn, off_by, even_if_exact: bool = False
    ) -> bool:
        """Put a primitive where it was asked, if SolidWorks moved it.

        With inference on, SW snaps new geometry to what is near (a circle's
        centre or radius to an edge, a line to horizontal) without saying so.
        `off_by(segments)` measures the distance in mm. Geometry that landed
        where asked keeps its automatic relations; moved geometry is deleted and
        redrawn in exact mode. Returns True when it was redrawn."""
        sketch_mgr = model.SketchManager
        previous = None

        def moved(segments) -> bool:
            try:
                return off_by(segments) > _SKETCH_TOL_MM
            except Exception:  # noqa: BLE001 — not measurable: nothing to claim
                return False

        def as_list(result) -> list:
            return list(result) if isinstance(result, (tuple, list)) else [result]

        try:
            previous = bool(sketch_mgr.AddToDB)
        except Exception:
            return False
        segments = as_list(drawn)
        if (previous and not even_if_exact) or not moved(segments):
            return False
        self._delete_sketch_segments(model, segments)
        try:
            sketch_mgr.AddToDB = True
            segments = as_list(redraw())
        finally:
            sketch_mgr.AddToDB = previous
        if moved(segments):
            self._delete_sketch_segments(model, segments)
            raise SolidWorksError(
                f"SolidWorks would not put the {what} where it was asked, even in "
                "exact mode, so it was removed. Nothing else changed."
            )
        return True

    @staticmethod
    def _delete_sketch_segments(model, segments) -> None:
        import pythoncom
        from win32com.client import VARIANT

        model.ClearSelection2(True)
        for segment in segments:
            segment.Select4(True, VARIANT(pythoncom.VT_DISPATCH, None))
        model.Extension.DeleteSelection2(0)

    def _verify_sketch_grew(self, model, before: int, op_name: str) -> None:
        """Raise SolidWorksError if the segment count didn't increase.

        Catches the silent-failure case where a sketch primitive (line,
        rectangle, circle, slot, arc) returns success-shaped output but
        the underlying COM call didn't actually add geometry to the
        sketch.

        Two failure modes covered:

        1. Sketch plane lies inside or coincident with existing solid
           material — empirically reproducible in this binding;
           CreateLine etc. return success but the segment list is
           unchanged.

        2. NO active sketch at all — `before == -1` from
           `_active_sketch_segment_count`. This previously was
           silently allowed under the assumption that "the COM call
           would have already raised". Empirically that's wrong: SW
           late binding sometimes accepts CreateLine / CreateArc
           calls without an active sketch and silently no-ops. This
           failure mode bit a real live test on 2026-05-10 (the
           visor-hook build): a failed `extrude_sketch` exited the
           sketch, then subsequent CreateLine / CreateArc calls
           silently dropped onto the floor, then the next
           `extrude_sketch` complained the profile was open. Strict
           mode catches the no-active-sketch case at the call site
           with a clear actionable message.
        """
        if before < 0:
            raise SolidWorksError(
                (f"{op_name} called without an active sketch. Call "
                    "create_sketch or create_sketch_on_face first. (If an "
                    "extrude_sketch / extrude_cut just failed, its error "
                    "carries sketch_state: with active=false reopen the "
                    "sketch via edit_sketch.)")
            )
        after = self._active_sketch_segment_count(model)
        if after <= before:
            raise SolidWorksError(
                f"{op_name} produced no sketch geometry (segments "
                f"before={before}, after={after}). The call returned without "
                "error but the sketch is unchanged. Most likely cause: the "
                "sketch plane is coincident with (or interior to) an existing "
                "solid body, and SW silently rejects the geometry. Fix: "
                "reposition the model so the sketch plane is clearly outside "
                "the body, or pick a different plane."
            )

    def _make_select_data(self, model, mark: int):
        """Create an ISelectData with the given Mark, or None on failure.

        Shared workaround for the pywin32 `SelectByID2`-Mark slip: any
        geometry-select call that needs a non-default Mark uses ISelectData
        (Mark embedded in the data object) instead of passing Mark as a
        positional arg to SelectByID2.

        `ISelectionMgr.CreateSelectData` is in the typelib at DISPID 30 but
        unreachable via late-binding dynamic dispatch ("Member not found").
        We call it via InvokeTypes to get a raw PyIDispatch, then wrap with
        `win32com.client.Dispatch` so `sel_data.Mark = mark` works.
        """
        try:
            raw = model.SelectionManager._oleobj_.InvokeTypes(
                _DISPID_CREATE_SELECT_DATA, 0, 1, (9, 0), (),
            )
        except Exception:
            return None
        if raw is None:
            return None
        import win32com.client
        sel_data = win32com.client.Dispatch(raw)
        sel_data.Mark = mark
        return sel_data

    def _select4_face(
        self, model, face, *, mark: int, append: bool,
        face_desc: str, false_msg: str,
    ) -> None:
        """Select an IFace2 dispatch via Select4 + ISelectData, normalizing
        the late-binding quirks (callable-wrapped return, unavailable
        ISelectData) into SolidWorksError.

        `face_desc` labels the face in the ISelectData/exception messages;
        `false_msg` is the FULL message raised when Select4 returns False,
        so each caller keeps its operation-specific guidance.
        """
        sel_data = self._make_select_data(model, mark)
        if sel_data is None:
            raise SolidWorksError(
                f"Could not create ISelectData for face at {face_desc}."
            )
        try:
            ok = face.Select4(append, sel_data)
            if callable(ok):
                ok = ok()
        except Exception as e:
            raise SolidWorksError(
                f"IFace2.Select4 failed for face at {face_desc}: {e}"
            ) from e
        if not bool(ok):
            raise SolidWorksError(false_msg)

    def _select_body_with_mark(
        self, model, body_name: str, mark: int
    ) -> bool:
        """Select a solid body by name with a specific Mark via IBody2.Select2.

        Used for:
            - target_bodies (Mark=1, Feature Scope restriction)
            - up_to_body (Mark=32, end-condition reference)
        """
        target = next(
            (b for n, b in self._iter_bodies(model) if n == body_name),
            None,
        )
        if target is None:
            return False
        sel_data = self._make_select_data(model, mark)
        if sel_data is None:
            return False
        ok = target.Select2(True, sel_data)
        if callable(ok):
            ok = ok()
        return bool(ok)

    def _plane_candidates(self, model, name: str) -> list[str]:
        """Names to try for a plane, best first. A default plane is found by its
        place: the first three planes of every feature tree are front, top and
        right, whatever language the document names them in."""
        candidates = _plane_name_candidates(name)
        key = _default_plane_key(name)
        if key is None:
            return candidates
        planes: list[str] = []
        for f in self._iter_features(model):
            try:
                if _call(f.GetTypeName2) == "RefPlane":
                    planes.append(str(_call(f.Name)))
            except Exception:
                continue
            if len(planes) == len(_DEFAULT_PLANES):
                own = planes[_DEFAULT_PLANES.index(key)]
                return [own] + [c for c in candidates if c != own]
        return candidates

    def _select_refplane_with_mark(
        self, model, plane_name: str, mark: int
    ) -> bool:
        """Select a reference plane (default or user-created) at a Mark.

        Resolves `plane_name` against the IFeature tree, accepting
        "front"/"top"/"right" for the 3 default planes in any language, plus
        any user-created plane name (e.g. "Plane1"). Casts the IFeature to
        IRefPlane via GetSpecificFeature2 (DISPID 76 — InvokeTypes path,
        same as we use for sketches), then calls `IRefPlane.Select(append,
        ISelectData)` with the Mark in the data object.
        """
        # Plane names live in the document, not the install.
        candidates = set(self._plane_candidates(model, plane_name))
        target = None
        for f in self._iter_features(model):
            try:
                n = f.Name
                if callable(n):
                    n = n()
                if str(n) in candidates:
                    target = f
                    break
            except Exception:
                continue
        if target is None:
            return False
        try:
            raw = target._oleobj_.InvokeTypes(76, 0, 1, (9, 0), ())
        except Exception:
            return False
        if raw is None:
            return False
        import win32com.client
        ref_plane = win32com.client.Dispatch(raw)
        sel_data = self._make_select_data(model, mark)
        if sel_data is None:
            return False
        # IRefPlane.Select4(append, ISelectData) — verified live. Note: the
        # 1-arg `Select(append)` exists too but doesn't take a Mark; Select2
        # and Select3 raise "Invalid number of parameters" on this binding.
        try:
            ok = ref_plane.Select4(True, sel_data)
        except Exception:
            return False
        if callable(ok):
            ok = ok()
        return bool(ok)

    def _reselect_sketch_at_mark0(self, model, sketch_name: str) -> bool:
        """Append the named sketch to the current selection at Mark=0.

        IRefPlane.Select4 / IFace2.Select4 wipe the implicit Mark=0 sketch
        from the selection despite append=True (verified empirically on SW
        2024). Without the sketch in selection, FeatureCut4 has no
        cut profile and returns None. This helper looks up the sketch by
        name in the FeatureManager tree and selects its IFeature with
        IFeature.Select2(append=True, mark=0).
        """
        for f in self._iter_features(model):
            try:
                n = f.Name
                if callable(n):
                    n = n()
                if str(n) == sketch_name:
                    ok = f.Select2(True, 0)
                    if callable(ok):
                        ok = ok()
                    return bool(ok)
            except Exception:
                continue
        return False

    def _select_feature_with_mark(
        self, model, feature_name: str, mark: int
    ) -> bool:
        """Select a feature in the FeatureManager tree by name at a Mark.

        Used for:
            - Pattern features-to-pattern (Mark=4 for FeatureLinearPattern2 /
              FeatureCircularPattern2)
            - Mirror features-to-mirror (Mark=1 for InsertMirrorFeature2)
            - Reference-axis-as-direction in linear_pattern (Mark=1)

        IFeature.Select2(append, mark) takes the mark as a literal integer
        argument, not ISelectData — direct dispatch on IFeature avoids the
        SelectByID2-via-InvokeTypes Mark slip we hit for bodies/faces/planes.
        Verified empirically by `_reselect_sketch_at_mark0`'s use of
        `f.Select2(True, 0)`.
        """
        for f in self._iter_features(model):
            try:
                n = f.Name
                if callable(n):
                    n = n()
                if str(n) == feature_name:
                    ok = f.Select2(True, mark)
                    if callable(ok):
                        ok = ok()
                    return bool(ok)
            except Exception:
                continue
        return False

    def _select_face_with_mark(
        self, model, face_name: str, mark: int
    ) -> bool:
        """Select a face by name at a Mark via IFace2.Select4 + ISelectData.

        Faces don't have an IFeature wrapper — they're geometry on a body.
        Two-step pattern:
            1. SelectByID2 with Mark=0 to look up the face by name (Mark=0 is
               unaffected by the Mark-slip bug since 0 is the default).
            2. Grab the IFace2 dispatch via SelectionMgr.GetSelectedObject6,
               then call IFace2.Select4(append=True, ISelectData) with the
               real Mark embedded in the data object.

        Preserves any prior selections (the implicit Mark=0 sketch from the
        InsertSketch toggle) by appending rather than clearing. The lookup
        Select adds the face at Mark=0; the Select4 call adds it again at
        the target Mark. SW's selection manager keeps both entries — only
        the Mark=32 entry matters for FeatureCut4's reference resolution.
        """
        ext = model.Extension
        sel_mgr = model.SelectionManager
        # Step 1: find face via SelectByID2 (Mark=0, append).
        ok = self._select_by_id2(
            ext, face_name, "FACE", mark=0, append=True,
        )
        if not ok:
            return False
        # Step 2: pull the IFace2 dispatch from the selection list — it's
        # the most recently selected object (highest 1-based index).
        try:
            count = sel_mgr.GetSelectedObjectCount2(-1)
            if callable(count):
                count = count()
            face_raw = sel_mgr.GetSelectedObject6(int(count), -1)
        except Exception:
            return False
        if face_raw is None:
            return False
        import win32com.client
        face = win32com.client.Dispatch(face_raw)
        sel_data = self._make_select_data(model, mark)
        if sel_data is None:
            return False
        try:
            ok = face.Select4(True, sel_data)
        except Exception:
            return False
        if callable(ok):
            ok = ok()
        return bool(ok)

    def _read_circle_params_mm(self, curve):
        """Return (center_mm[3], radius_mm, axis[3]) for a circle ICurve, or None.

        Reads ICurve.CircleParams — a property-get returning a 7-element variant
        [Cx,Cy,Cz, Ax,Ay,Az, R] in meters with a unit axis. The DISPID is
        resolved once via GetIDsOfNames and cached module-level (it can differ
        across SW builds). Center + radius are converted to mm at the boundary;
        the axis stays a unit vector. Degrades to None on any failure (and marks
        the binding unreachable so we don't retry every edge) — callers then
        leave center/radius None and fall back to edge_indices. This is the
        durable address for full-circle edges, which have no midpoint.

        Verified live on SW 2026: dispid=2, a Ø30 edge returns R=0.015 m.
        """
        global _DISPID_ICURVE_CIRCLE_PARAMS
        if _DISPID_ICURVE_CIRCLE_PARAMS == -1:
            return None
        try:
            c_ole = curve._oleobj_
            if _DISPID_ICURVE_CIRCLE_PARAMS is None:
                _DISPID_ICURVE_CIRCLE_PARAMS = c_ole.GetIDsOfNames("CircleParams")
            # method=2 => DISPATCH_PROPERTYGET; (12,0) => VT_VARIANT array.
            cp = c_ole.InvokeTypes(
                _DISPID_ICURVE_CIRCLE_PARAMS, 0, 2, (12, 0), (),
            )
            if cp is None or len(cp) < 7:
                return None
            center_mm = [cp[0] / _M_PER_MM, cp[1] / _M_PER_MM, cp[2] / _M_PER_MM]
            axis = [float(cp[3]), float(cp[4]), float(cp[5])]
            radius_mm = cp[6] / _M_PER_MM
            return center_mm, radius_mm, axis
        except Exception as exc:  # noqa: BLE001
            if _is_dead_com(exc):
                return None  # transient dead channel — retry after reconnect
            # Unreachable on this binding — stop retrying; degrade everywhere.
            _DISPID_ICURVE_CIRCLE_PARAMS = -1
            return None

    def describe_feature(self, feature_name: str) -> dict:
        """Degrade path: derive through/depth from the live feature tree's dims.

        Does NOT call IFeature.GetDefinition (unverified over pywin32 late binding
        — gated on tools/spike_getdefinition.py). Live hole-wizard dims come back
        empty, so through/depth are often None here; the in-process C# add-in is
        the rich path that reads the real feature definition."""
        part = self.get_active_part_info()
        return _describe_feature_from_features(
            feature_name, part.features, "com_feature_dims"
        )

    def _read_cylinder_params_mm(self, surf):
        """Return (origin_mm[3], radius_mm, axis[3]) for a cylindrical ISurface, or None.

        Copies the `_read_circle_params_mm` pattern: ISurface.CylinderParams is a
        property-get returning a 7-element variant [Ox,Oy,Oz, Ax,Ay,Az, R] in meters
        with a unit axis. DISPID resolved once via GetIDsOfNames and cached; origin +
        radius convert to mm at the boundary, axis stays a unit vector. Degrades to
        None on any failure and marks the binding unreachable so we don't retry every
        face. This is the geometry-side bore diameter the Phase A feature-tree read
        can't get on live SW (hole-wizard feature dims come back empty).

        NOT yet verified live — confirm the DISPID/shape on real SW before trusting.
        """
        global _DISPID_ISURFACE_CYLINDER_PARAMS
        if _DISPID_ISURFACE_CYLINDER_PARAMS == -1:
            return None
        try:
            s_ole = surf._oleobj_
            if _DISPID_ISURFACE_CYLINDER_PARAMS is None:
                _DISPID_ISURFACE_CYLINDER_PARAMS = s_ole.GetIDsOfNames("CylinderParams")
            cp = s_ole.InvokeTypes(
                _DISPID_ISURFACE_CYLINDER_PARAMS, 0, 2, (12, 0), (),
            )
            if cp is None or len(cp) < 7:
                return None
            origin_mm = [cp[0] / _M_PER_MM, cp[1] / _M_PER_MM, cp[2] / _M_PER_MM]
            axis = [float(cp[3]), float(cp[4]), float(cp[5])]
            radius_mm = cp[6] / _M_PER_MM
            return origin_mm, radius_mm, axis
        except Exception as exc:  # noqa: BLE001
            if _is_dead_com(exc):
                return None  # transient dead channel — retry after reconnect
            _DISPID_ISURFACE_CYLINDER_PARAMS = -1
            return None

    def _read_cone_axis(self, surf) -> list[float] | None:
        """Unit axis of a conical ISurface, or None. ConeParams is a property-get
        returning [Ox,Oy,Oz, Ax,Ay,Az, R, half_angle] in meters/radians — only
        the axis is consumed (enumerate_bores unions coaxial chamfer cones into
        the bore span so a chamfered through hole doesn't read blind). Same
        DISPID probe/sentinel discipline as _read_cylinder_params_mm."""
        global _DISPID_ISURFACE_CONE_PARAMS
        if _DISPID_ISURFACE_CONE_PARAMS == -1:
            return None
        try:
            s_ole = surf._oleobj_
            if _DISPID_ISURFACE_CONE_PARAMS is None:
                _DISPID_ISURFACE_CONE_PARAMS = s_ole.GetIDsOfNames("ConeParams")
            cp = s_ole.InvokeTypes(
                _DISPID_ISURFACE_CONE_PARAMS, 0, 2, (12, 0), (),
            )
            if cp is None or len(cp) < 6:
                return None
            return [float(cp[3]), float(cp[4]), float(cp[5])]
        except Exception as exc:  # noqa: BLE001
            if _is_dead_com(exc):
                return None  # transient dead channel — retry after reconnect
            _DISPID_ISURFACE_CONE_PARAMS = -1
            return None

    def _edge_midpoint_and_length_mm(
        self, edge
    ) -> tuple[list[float], float, bool] | None:
        """(midpoint_mm, length_mm, closed) of an edge, or None if unreadable.

        The midpoint is ON the edge, half way along its curve parameter, and the
        length is measured along the curve (both used to come from the chord
        between the ends: for an arc, a point off the edge).

        The SINGLE source of truth: list_edges' published midpoints and
        _find_edges_by_points's matcher must stay numerically identical for
        midpoint addressing to round-trip.
        """
        ole = edge._oleobj_
        try:
            # [start xyz, end xyz, start parameter, end parameter, ...] in meters
            p = ole.InvokeTypes(_DISPID_IEDGE_GET_CURVE_PARAMS2, 0, 1, (12, 0), ())
            u0, u1 = float(p[6]), float(p[7])
            mid = ole.InvokeTypes(
                _DISPID_IEDGE_EVALUATE, 0, 1, (12, 0), ((5, 1),), (u0 + u1) / 2)
            curve = ole.InvokeTypes(_DISPID_IEDGE_GET_CURVE, 0, 1, (9, 0), ())
            length = curve.InvokeTypes(
                _DISPID_ICURVE_GET_LENGTH3, 0, 1, (5, 0), ((5, 1), (5, 1)), u0, u1)
            return (
                [float(v) / _M_PER_MM for v in mid[:3]],
                abs(float(length)) / _M_PER_MM,
                math.dist(p[:3], p[3:6]) < 1e-9,
            )
        except Exception:  # noqa: BLE001
            return None

    def _compute_edge_midpoint_mm(self, edge) -> list[float] | None:
        """An edge's midpoint in mm (see _edge_midpoint_and_length_mm)."""
        r = self._edge_midpoint_and_length_mm(edge)
        return None if r is None else r[0]

    @_in_one_command
    def _find_edges_by_points(
        self, model, points_mm: list[list[float]], tolerance: float = 0.01,
        missing_ok: bool = False,
    ) -> list:
        """The IEdge dispatch for each [x, y, z]: the edge whose midpoint_mm (as
        list_edges gives it) is there, else the ONE edge that passes through it.
        missing_ok gives None for a point that is on no edge.

        Callers often compute a point themselves, or have one from before a
        neighbouring fillet trimmed the edge and moved its midpoint."""
        import win32com.client
        edges = []  # (body_name, index, edge, midpoint, length)
        for body_name, body in self._iter_bodies(model):
            try:
                raw_edges = body.GetEdges() or ()
            except Exception:  # noqa: BLE001
                continue
            for i, raw in enumerate(raw_edges):
                edge = win32com.client.Dispatch(raw)
                mid, length, _closed = self._edge_midpoint_and_length_mm(edge) or (None, 0.0, False)
                edges.append((body_name, i, edge, mid, length))

        def passes(edge, mid, length, p) -> bool:
            if mid is not None and math.dist(mid, p) > length + tolerance:
                return False  # out of reach: saves a call per edge of the part
            try:
                q = edge._oleobj_.InvokeTypes(
                    _DISPID_IEDGE_GET_CLOSEST_POINT_ON, 0, 1, (12, 0),
                    ((5, 1), (5, 1), (5, 1)), *(v * _M_PER_MM for v in p))
                return math.dist([float(v) / _M_PER_MM for v in q[:3]], p) <= tolerance
            except Exception:  # noqa: BLE001 - not readable: not a match
                return False

        found = []
        for point in points_mm:
            p = [float(v) for v in point]
            hits = [e for e in edges if e[3] is not None and math.dist(e[3], p) <= tolerance]
            how = "midpoint"
            if not hits:
                hits, how = [e for e in edges if passes(*e[2:], p)], "point"
            if not hits and missing_ok:
                found.append(None)
                continue
            if not hits:
                raise SolidWorksError(
                    f"No edge found within {tolerance} mm of {point!r}: no edge has its midpoint "
                    "there or passes through it. Re-run list_edges() to see the current edges "
                    "(geometry may have changed)."
                )
            if len(hits) > 1 and not missing_ok:
                raise SolidWorksError(
                    f"{len(hits)} edges match {how} {point!r}: "
                    + ", ".join(f"{b}.edge[{i}]" for b, i, *_ in hits)
                    + ". Give a point on the edge away from its ends, or use edge_indices."
                )
            found.append(hits[0][2])
        return found

    @_in_one_command
    def _find_edge_by_index(self, model, body_name: str, index: int):
        """Find the IEdge dispatch at body_name's edge[index].

        Companion to `_find_edges_by_points` for closed-loop edges
        (full circles) where midpoint addressing isn't possible. The
        index matches the value list_edges() reports.

        Raises SolidWorksError on:
            - unknown body_name
            - index out of range for that body's edge count

        Caveat: per-body edge ordering is determined by SW's internal
        topology and is NOT durable across rebuilds. Callers must
        re-run list_edges() right before calling fillet/chamfer rather
        than caching indices across model edits.
        """
        import win32com.client
        for b_name, body in self._iter_bodies(model):
            if b_name != body_name:
                continue
            try:
                edges_raw = body.GetEdges()
            except Exception as e:
                raise SolidWorksError(
                    f"GetEdges failed on body {body_name!r}: {e}"
                ) from e
            if edges_raw is None:
                raise SolidWorksError(
                    f"Body {body_name!r} returned no edges from GetEdges."
                )
            edge_count = len(edges_raw)
            if index < 0 or index >= edge_count:
                raise SolidWorksError(
                    f"edge_indices: body {body_name!r} has {edge_count} "
                    f"edges (valid indices 0..{edge_count - 1}); got "
                    f"index={index}. Re-run list_edges() — geometry may "
                    "have changed."
                )
            return win32com.client.Dispatch(edges_raw[index])
        # Body not found — collect available names for the error.
        available = [n for n, _ in self._iter_bodies(model)]
        raise SolidWorksError(
            f"edge_indices references unknown body {body_name!r}. "
            f"Available bodies: {available!r}. Re-run list_edges() to "
            "discover the current body names."
        )

    @_in_one_command
    def _find_edge_by_circle(
        self, model, center_mm: list[float], radius_mm: float,
        tolerance_mm: float = 0.01,
    ):
        """Find the IEdge dispatch of a circular edge by center + radius.

        The DURABLE address for full-circle edges (turned-part rims) that
        `_find_edges_by_points` can't reach (circles have no midpoint) and
        that replaces the fragile `edge_indices` path. Reads each circle's
        ICurve.CircleParams (via `_read_circle_params_mm`) and matches BOTH
        center and radius within `tolerance_mm`.

        Returns the wrapped IEdge dispatch on a single match — same shape as
        `_find_edges_by_points`, so the chamfer/fillet call sites stay uniform.
        Raises SolidWorksError on:
            - zero matches: no circular edge near that center+radius
            - multiple matches: ambiguous within tolerance (lists candidates)

        Discriminating power: a circle's center carries its AXIAL position, so
        coaxial circles at different stations (e.g. a shaft's two end rims) have
        different centers and never collide. Only genuinely coincident,
        same-radius circles are ambiguous — which is correctly an error.
        """
        import win32com.client
        target = (float(center_mm[0]), float(center_mm[1]), float(center_mm[2]))
        tr = float(radius_mm)
        # (body_name, edge_index, edge_dispatch, center_dist_mm, radius_err_mm)
        matches = []
        for b_name, body in self._iter_bodies(model):
            try:
                edges_raw = body.GetEdges()
            except Exception:
                continue
            if edges_raw is None:
                continue
            for i, raw in enumerate(edges_raw):
                edge = win32com.client.Dispatch(raw)
                ole = edge._oleobj_
                try:
                    curve_raw = ole.InvokeTypes(
                        _DISPID_IEDGE_GET_CURVE, 0, 1, (9, 0), (),
                    )
                except Exception:
                    continue
                if curve_raw is None:
                    continue
                curve = win32com.client.Dispatch(curve_raw)
                try:
                    is_circle = curve._oleobj_.InvokeTypes(
                        _DISPID_ICURVE_IS_CIRCLE, 0, 1, (11, 0), (),
                    )
                except Exception:
                    is_circle = False
                if not bool(is_circle):
                    continue
                cp = self._read_circle_params_mm(curve)
                if cp is None:
                    continue
                center, radius, _axis = cp
                dx = center[0] - target[0]
                dy = center[1] - target[1]
                dz = center[2] - target[2]
                cdist = (dx * dx + dy * dy + dz * dz) ** 0.5
                rerr = abs(radius - tr)
                if cdist <= tolerance_mm and rerr <= tolerance_mm:
                    matches.append((b_name, i, edge, cdist, rerr))
        if not matches:
            raise SolidWorksError(
                f"No circular edge within {tolerance_mm} mm of center "
                f"{center_mm!r} / radius {radius_mm}. Re-run list_edges() to "
                "discover the current circle centers/radii (geometry may have "
                "changed). If circle geometry is unavailable on this binding, "
                "use edge_indices."
            )
        if len(matches) > 1:
            details = ", ".join(
                f"{bn}.edge[{i}] (Δc={cd:.4f}mm, Δr={re:.4f}mm)"
                for bn, i, _, cd, re in matches
            )
            raise SolidWorksError(
                f"Center {center_mm!r} / radius {radius_mm} matched multiple "
                f"circular edges within {tolerance_mm} mm: {details}. Tighten "
                "the coordinate/radius or increase precision."
            )
        return matches[0][2]  # the edge dispatch

    def _resolve_feature_edges(
        self,
        model,
        edge_midpoints_mm: list[list[float]] | None,
        edge_indices: list[dict] | None,
        edge_circles: list[dict] | None,
        missing_ok: bool = False,
    ) -> tuple[list, list]:
        """Resolve all three edge-addressing modes to IEdge dispatches. Returns
        (edges, points on no edge); the second is only filled with missing_ok.

        Additive (not if/elif): the two CONTENT paths — line midpoints and
        circle center+radius — may be supplied together so lines and rims
        break in one feature. edge_indices is mutually exclusive (the
        validator enforces it), so it only contributes when alone. Resolving
        up-front means a bad address raises before any selection state is
        touched. Single chokepoint shared by chamfer and fillet.
        """
        edges = []
        missing = []
        if edge_midpoints_mm:
            found = self._find_edges_by_points(model, edge_midpoints_mm, missing_ok=missing_ok)
            edges += [e for e in found if e is not None]
            missing = [p for p, e in zip(edge_midpoints_mm, found) if e is None]
        if edge_circles:
            for ec in edge_circles:
                edges.append(
                    self._find_edge_by_circle(
                        model, ec["center_mm"], ec["radius_mm"]
                    )
                )
        if edge_indices:
            for ix in edge_indices:
                edges.append(
                    self._find_edge_by_index(
                        model, ix["body_name"], ix["index"]
                    )
                )
        if not edges:
            raise SolidWorksError(
                f"None of the {len(missing)} points is on an edge. Re-run list_edges().")
        return edges, missing

    def _select_edge_with_mark(self, model, edge, mark: int) -> bool:
        """Select an IEdge dispatch at a specific Mark via Select4 + ISelectData.

        IEdge inherits IEntity, which exposes Select4(append, ISelectData).
        Same DISPID (65556) and pattern as IFace2.Select4 — see
        _select_face_with_mark for the parallel.

        The edge dispatch must already be wrapped via win32com.client.Dispatch
        (the raw return from body.GetEdges() is opaque).
        """
        sel_data = self._make_select_data(model, mark)
        if sel_data is None:
            return False
        try:
            ok = edge.Select4(True, sel_data)
        except Exception:
            return False
        if callable(ok):
            ok = ok()
        return bool(ok)

    def chamfer(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        distance_mm: float = 0.0,
        angle_deg: float = 45.0,
        flip: bool = False,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature:
        """Chamfer one or more edges (distance-angle, default 45°).

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Uses IModelDoc2.FeatureChamferType(Width, Angle, Flip,
              ChamferType=swChamferAngleDistance=0). The API is on
              IModelDoc2, NOT FeatureManager — researcher-confirmed.
            - Pre-selection: each edge selected at Mark=1 via
              IEdge.Select4(append=True, ISelectData(mark=1)). Same
              mechanic as IFace2.Select4.
            - Returns void — success detected by feature-tree-diff
              (matches the InsertAxis2 pattern).
            - Edges can be addressed by midpoint coords (line edges) or
              by (body_name, index) dicts (any edge, including closed
              circles). See `_validate_edge_addressing`.
        """
        import math

        # Validation up-front.
        _validate_edge_addressing(
            edge_midpoints_mm, edge_indices, edge_circles
        )
        if distance_mm <= 0:
            raise ValueError(f"distance_mm must be positive; got {distance_mm}")
        if not (0 < angle_deg < 90):
            raise ValueError(
                f"angle_deg must be in (0, 90); got {angle_deg}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()

        # Resolve to edge dispatches BEFORE clearing selection. If any fails,
        # raise without modifying state. Additive: content paths (midpoints +
        # circles) combine; edge_indices is mutually exclusive (validator).
        edges, missing = self._resolve_feature_edges(
            model, edge_midpoints_mm, edge_indices, edge_circles, skip_refused
        )

        def make(edges: list) -> str | None:
            self._select_edges(model, edges, "chamfer")
            # Chamfer returns void: success is a new feature in the tree.
            before_names = set(self._list_feature_names(model))
            try:
                # IModelDoc2.FeatureChamfer via DISPID 65583 + InvokeTypes —
                # late binding rejects this ("Parameter not optional"), same
                # wall as patterns/mirror APIs. 3 inputs, void return.
                model._oleobj_.InvokeTypes(
                    _DISPID_FEATURE_CHAMFER, 0, 1,
                    (24, 0),  # VT_VOID
                    ((5, 1), (5, 1), (11, 1)),  # Width R8, Angle R8, Flip BOOL
                    distance_mm * _M_PER_MM,
                    math.radians(angle_deg),
                    bool(flip),
                )
            except Exception as e:
                raise SolidWorksError(f"FeatureChamfer failed: {e}") from e
            new = [n for n in self._list_feature_names(model) if n not in before_names]
            return new[-1] if new else None

        name, note = self._edge_features(
            model, edges, missing, make, skip_refused,
            "FeatureChamfer produced no new feature. Likely causes: "
            "(1) the selected edges weren't recognized at Mark=1; "
            "(2) the chamfer dimensions exceed adjacent edge lengths "
            "(SW silently rejects).")
        return Feature(
            name=name,
            type="chamfer",
            dimensions={"D1": float(distance_mm), "A1": float(angle_deg)},
            note=note,
        )

    def _select_edges(self, model, edges: list, what: str) -> None:
        """Clear the selection and select all the edges at Mark=1."""
        try:
            model.ClearSelection2(True)
        except Exception:  # noqa: BLE001
            pass
        for edge in edges:
            if not self._select_edge_with_mark(model, edge, 1):
                raise SolidWorksError(
                    f"Failed to select an edge at Mark=1 for {what}. "
                    "IEdge.Select4 returned False."
                )

    def _ran_on_note(self, model, name: str, edges: int) -> str | None:
        """Say so when a fillet has more faces than the edges it was given."""
        try:
            made = next(
                int(_call(f.GetFaceCount)) for f in self._iter_features(model)
                if _call(f.Name) == name)
        except Exception:  # noqa: BLE001 - informational
            return None
        return _RAN_ON.format(made=made, edges=edges) if made > edges else None

    def _edge_features(
        self, model, edges: list, missing: list, make, skip_refused: bool, refused_text: str,
    ) -> tuple[str, str | None]:
        """Run `make` (one fillet or chamfer feature; None when SolidWorks refuses
        it) on ALL the edges. One bad edge makes SolidWorks refuse the whole set
        without naming it: with skip_refused the set is halved until the bad edges
        are alone, so the others are still done. Returns (name, note)."""
        # An edge's address has to outlive the features made here: a point on it.
        points = [self._compute_edge_midpoint_mm(e) for e in edges]
        name = make(edges)
        if name:
            left = self._edges_left(model, points)
            if not missing and not (skip_refused and 0 < len(left) < len(edges)):
                return name, _skipped_note(left, len(points))
            # e.g. the edges of a second body
            names, todo = [name], left if len(left) < len(edges) else []
        elif skip_refused and len(edges) > 1 and None not in points:
            names, todo = [], points
        else:
            raise SolidWorksError(refused_text + (
                " One refused edge loses the whole set: pass skip_refused=true to do the "
                "others and get the refused ones named." if len(edges) > 1 and not skip_refused else ""))

        refused: list = []
        wanted = todo + missing
        seen: dict = {}  # point -> edge, read once per state of the part

        def go(some: list, tried: bool) -> None:
            if not seen:
                seen.update(zip(map(tuple, wanted), self._find_edges_by_points(model, wanted, missing_ok=True)))
            live = [seen[tuple(p)] for p in some if seen[tuple(p)] is not None]
            if not live:
                return  # an earlier part of this call has already taken them
            try:
                made = None if tried else make(live)
            except SolidWorksError:  # what is done so far stays; name the rest
                made = None
            if made:
                names.append(made)
                seen.clear()
                rest = self._edges_left(model, some)
                if len(rest) == len(some):
                    refused.extend(rest)
                elif rest:
                    go(rest, False)
            elif len(some) == 1:
                refused.append(some[0])
            else:
                half = len(some) // 2
                go(some[:half], False)
                go(some[half:], False)

        if todo:
            go(todo, tried=not names)
        if names and refused:  # some edges go only after their neighbours
            again, refused = refused, []
            for p in again:
                go([p], False)
        lost = []
        for p in missing:  # maybe an edge that only a neighbouring round creates
            before = len(names), len(refused)
            go([p], False)
            if (len(names), len(refused)) == before:
                lost.append(p)
        if not names:
            raise SolidWorksError(f"{refused_text} None of the {len(edges)} edges works on its own either.")
        notes = [f"Made as {len(names)} features: {', '.join(names)}."] if len(names) > 1 else []
        if refused:
            notes.append(_skipped_note(refused, len(points)))
        if lost:
            notes.append(f"{len(lost)} points are on no edge (wrong, or already rounded): {_some_points(lost)}.")
        return names[0], " ".join(notes) or None

    @_in_one_command
    def _edges_left(self, model, points: list) -> list:
        """Which of these edge midpoints are still in the part after a fillet or
        chamfer. SolidWorks drops edges it cannot round, and every edge that is not
        on the first body, and still reports success (live)."""
        wanted = [m for m in points if m is not None]
        if not wanted:
            return []
        try:
            now = [self._compute_edge_midpoint_mm(e) for _n, body in self._iter_bodies(model)
                   for e in map(_wrap_com, body.GetEdges() or ())]
        except Exception:  # noqa: BLE001 - only a check
            return []
        return [w for w in wanted if any(m is not None and math.dist(m, w) < 0.01 for m in now)]

    def fillet(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        radius_mm: float = 0.0,
        tangent_propagation: bool = True,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
        skip_refused: bool = False,
    ) -> Feature:
        """Fillet (round) one or more edges — constant radius.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Uses IFeatureManager.FeatureFillet3 via DISPID 234 +
              InvokeTypes. Late binding rejects the 14-arg call
              ("Parameter not optional") because the typelib expects
              VT_VARIANT for the trailing 7 array args, but Python None
              doesn't auto-coerce. The InvokeTypes path with explicit
              (VT_VARIANT, 1) slots accepts None and produces the
              constant-radius fillet correctly.
            - 14-arg signature: (Options I4, R1 R8, R2 R8, Rho R8,
              Ftyp I4, OverflowType I4, ConicRhoType I4, Radii V,
              Dist2Arr V, RhoArr V, SetBackDistances V,
              PointRadiusArray V, PointDist2Array V, PointRhoArray V)
              → IFeature. Constant radius: pass None for all 7 arrays.
            - Options=195 verified live to produce a clean constant-
              radius fillet matching SW UI default (uniform radius +
              tangent propagation + keep features).
            - Pre-selection: edges at Mark=1 via IEdge.Select4 +
              ISelectData(1).
            - Returns IFeature directly (DISPATCH return type) — no
              tree-diff fallback needed unlike chamfer.
            - Edges can be addressed by midpoint coords (line edges) or
              by (body_name, index) dicts (any edge, including closed
              circles). See `_validate_edge_addressing`.
        """
        # Validation up-front.
        _validate_edge_addressing(
            edge_midpoints_mm, edge_indices, edge_circles
        )
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")

        model = self._active_part()
        self._ensure_sw_typelib()

        # Resolve to edge dispatches BEFORE clearing selection (additive).
        edges, missing = self._resolve_feature_edges(
            model, edge_midpoints_mm, edge_indices, edge_circles, skip_refused
        )
        radius_m = radius_mm * _M_PER_MM
        options = (
            _SW_FILLET_OPTIONS_DEFAULT if tangent_propagation
            else _SW_FILLET_OPTIONS_NO_TANGENT_PROP
        )

        def make(edges: list) -> str | None:
            self._select_edges(model, edges, "fillet")
            # FeatureFillet3 via DISPID + InvokeTypes.
            try:
                new_feat_raw = model.FeatureManager._oleobj_.InvokeTypes(
                    _DISPID_FEATURE_FILLET3, 0, 1,
                    (9, 0),  # VT_DISPATCH return (IFeature)
                    (
                        (3, 1),  # Options
                        (5, 1),  # R1
                        (5, 1),  # R2
                        (5, 1),  # Rho
                        (3, 1),  # Ftyp
                        (3, 1),  # OverflowType
                        (3, 1),  # ConicRhoType
                        (12, 1),  # Radii (Variant array — None for constant)
                        (12, 1),  # Dist2Arr
                        (12, 1),  # RhoArr
                        (12, 1),  # SetBackDistances
                        (12, 1),  # PointRadiusArray
                        (12, 1),  # PointDist2Array
                        (12, 1),  # PointRhoArray
                    ),
                    options,
                    radius_m, radius_m,
                    0.0,                          # Rho (conic; 0 = not used)
                    _SW_FILLET_TYPE_SIMPLE,       # Ftyp = 0 (Simple)
                    0,                            # OverflowType
                    0,                            # ConicRhoType
                    None, None, None, None,       # Variant array slots
                    None, None, None,
                )
            except Exception as e:
                raise SolidWorksError(f"FeatureFillet3 failed: {e}") from e
            if new_feat_raw is None:
                return None
            import win32com.client
            return _feature_name_or(win32com.client.Dispatch(new_feat_raw), "Fillet?")

        name, note = self._edge_features(
            model, edges, missing, make, skip_refused,
            "FeatureFillet3 returned None. Likely causes: "
            "(1) the selected edges weren't recognized at Mark=1; "
            "(2) the fillet radius exceeds adjacent edge lengths "
            "(SW silently rejects); "
            "(3) two of the selected edges are tangent-discontinuous "
            "and tangent_propagation=True can't bridge them.")
        if tangent_propagation:
            note = " ".join(filter(None, (note, self._ran_on_note(model, name, len(edges))))) or None
        return Feature(
            name=name,
            type="fillet",
            dimensions={"R1": float(radius_mm)},
            note=note,
        )

    def shell_part(
        self,
        thickness_mm: float,
        *,
        face_centroids_mm: list[list[float]] | None = None,
        outward: bool = False,
    ) -> Feature:
        """Hollow out the body, optionally removing the listed faces.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IModelDoc2.InsertFeatureShell (DISPID 65581 in this
              binding) — NOT IFeatureManager.InsertFeatureShell3 (which
              the docs site lists but which doesn't exist on SW 2024
              via late binding). Verified empirically via
              scripts/diag_shell.py.
            - Direct late-binding call returns None even on a successful
              call. We invoke via DISPID + InvokeTypes and detect success
              by feature-tree diff (same pattern as FeatureChamfer).
            - 2-arg signature: (Thickness R8, Outward BOOL). Return type
              is void (no IFeature back).
            - Pre-selection: each face_centroid is resolved via
              _find_face_by_centroid then selected with Mark=1 via
              _select_face_with_mark. Mark=1 is the SW-default
              "faces to remove" selection mark for shell.
            - Closed-shell case (no faces): skip pre-selection but still
              call the API.
        """
        if thickness_mm <= 0:
            raise ValueError(
                f"thickness_mm must be positive; got {thickness_mm}"
            )
        if face_centroids_mm is not None:
            for centroid in face_centroids_mm:
                if (
                    not isinstance(centroid, (list, tuple))
                    or len(centroid) != 3
                ):
                    raise ValueError(
                        "Each entry in face_centroids_mm must be a "
                        f"3-element [x, y, z] list; got {centroid!r}"
                    )

        model = self._active_part()
        self._ensure_sw_typelib()

        # Resolve all face dispatches BEFORE clearing selection so a bad
        # centroid raises without partially modifying state. We use the
        # IFace2 dispatch directly (via Select4) — SelectByID2(FACE)
        # can't resolve newly-created face names whose body has accented
        # characters in the name (e.g. "Cut-Revolve1").
        resolved: list[tuple[object, str]] = []  # (IFace2, centroid_repr)
        if face_centroids_mm:
            for centroid in face_centroids_mm:
                _, _, face, _ = self._find_face_by_centroid(
                    model, list(centroid)
                )
                resolved.append((face, repr(list(centroid))))

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Select each face at Mark=1 via IFace2.Select4 + ISelectData
        # (the same mechanic create_sketch_on_face uses, but with mark=1
        # and append=True so multiple faces can be marked together).
        for face, centroid_repr in resolved:
            self._select4_face(
                model, face, mark=1, append=True,
                face_desc=centroid_repr,
                false_msg=(
                    f"IFace2.Select4 returned False for face at "
                    f"{centroid_repr}. The face may be hidden or invalid."
                ),
            )

        # Capture the feature-name list before so we can detect success.
        before_names = set(self._list_feature_names(model))

        thickness_m = thickness_mm * _M_PER_MM
        try:
            dispid = model._oleobj_.GetIDsOfNames("InsertFeatureShell")
            model._oleobj_.InvokeTypes(
                dispid, 0, 1,
                (24, 0),  # VT_VOID return
                ((5, 1), (11, 1)),  # Thickness R8, Outward BOOL
                thickness_m,
                bool(outward),
            )
        except Exception as e:
            raise SolidWorksError(f"InsertFeatureShell failed: {e}") from e

        after_names = self._list_feature_names(model)
        new_names = [n for n in after_names if n not in before_names]
        if not new_names:
            raise SolidWorksError(
                "InsertFeatureShell produced no new feature. Likely "
                f"causes: (1) thickness {thickness_mm} mm exceeds the "
                "body's minimum wall capacity (the shell wall would "
                "intersect itself); (2) the body has no closed volume "
                "to shell; (3) the listed faces aren't planar / valid "
                "for face removal in this geometry."
            )

        return Feature(
            name=new_names[-1],
            type="shell",
            dimensions={"D1": float(thickness_mm)},
        )

    def set_material(
        self,
        name: str,
        database_path: str | None = None,
    ) -> dict:
        """Assign a material to the active part.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IPartDoc.SetMaterialPropertyName2(ConfigOpt, Database,
              Name). ConfigOpt="" means "this configuration"; Database=""
              defaults to the SW system DB. Late binding handles this call
              cleanly (no DISPID workaround needed).
            - Read-back: via the IPartDoc.MaterialIdName property (DISPID 2),
              NOT via GetMaterialPropertyName2 (which has BYREF Database
              arg that pywin32 late binding can't marshal — raises
              "Type mismatch"). MaterialIdName returns
              "<database>|<MaterialName>|<ID>"; we parse the middle pipe-
              delimited segment.
            - On installs in another language, SW translates material names. This method stays a
              single literal attempt; the catalog-alias retry lives in
              apply_material_with_alias (shared by every backend).
        """
        import os

        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        if database_path is not None:
            if not isinstance(database_path, str):
                raise ValueError(
                    "database_path must be a string or None; got "
                    f"{type(database_path).__name__}"
                )
            if not os.path.isfile(database_path):
                raise SolidWorksError(
                    f"Material database file not found: {database_path!r}. "
                    "Pass an absolute path to a .sldmat file, or omit the "
                    "argument to use SolidWorks' system materials database."
                )
            if not database_path.lower().endswith(".sldmat"):
                raise SolidWorksError(
                    f"Material database must be a .sldmat file; got "
                    f"{database_path!r}."
                )

        model = self._active_part()
        resolved_db = database_path or ""

        previous_name = self._read_material_name(model)

        try:
            model.SetMaterialPropertyName2("", resolved_db, name)
        except Exception as e:
            raise SolidWorksError(
                f"SetMaterialPropertyName2 failed: {e}"
            ) from e

        applied_name = self._read_material_name(model)
        if applied_name != name:
            # The _MATERIAL_NOT_APPLIED_EN phrase is what triggers the
            # catalog-alias retry in apply_material_with_alias.
            raise SolidWorksError(
                f"SolidWorks {_MATERIAL_NOT_APPLIED_EN} {name!r} from database "
                f"{resolved_db!r} — currently {applied_name!r}. Locale-"
                "translated installs may use a different name: "
                "call list_materials for the exact one."
            )

        return {
            "name": name,
            "applied": True,
            "previous": previous_name,
            "database": resolved_db,
        }

    def list_materials(
        self,
        query: str | None = None,
        database_path: str | None = None,
        limit: int = 200,
    ) -> dict:
        """List material names from the registered .sldmat databases.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - DB discovery: ISldWorks.GetMaterialDatabases() — returns the
              full paths SW has registered (system DBs under the install's
              lang/<locale>/sldmaterials/ plus any custom DBs from Tools >
              Options > File Locations). Late binding handles it cleanly.
            - Names come from parsing the .sldmat XML on disk
              (_parse_sldmat) — deterministic, no per-material COM calls.
              An unreadable DB becomes a per-entry "error" instead of
              failing the whole listing.
            - Pure read: no document required, nothing mutated.
        """
        import os

        if database_path is not None:
            if not isinstance(database_path, str):
                raise ValueError(
                    "database_path must be a string or None; "
                    f"got {type(database_path).__name__}"
                )
            if not database_path.lower().endswith(".sldmat"):
                raise SolidWorksError(
                    (f"Material database must be a .sldmat file; got "
                        f"{database_path!r}.")
                )
            paths = [database_path]
        else:
            self._connect()
            raw = _call(self._sw.GetMaterialDatabases)
            paths = [str(p) for p in (raw or []) if p]
            if not paths:
                raise SolidWorksError(
                    ("SolidWorks reported no registered material "
                        "databases (GetMaterialDatabases returned empty). "
                        "Check Tools > Options > File Locations > Material "
                        "Databases, or pass "
                        "database_path explicitly.")
                )

        databases: list[tuple[str, dict[str, list[str]] | None, str | None]] = []
        for path in paths:
            if not os.path.isfile(path):
                databases.append((path, None, "file not found"))
                continue
            try:
                databases.append((path, _parse_sldmat(path), None))
            except Exception as e:  # noqa: BLE001 — per-DB, keep listing
                databases.append((path, None, f"could not read: {e}"))
        return _build_materials_result(databases, query, limit)

    def _read_material_name(self, model) -> str | None:
        """Read the active part's material name, or None if unassigned.

        Reads IPartDoc.MaterialIdName (a property) and parses the
        "<database>|<MaterialName>|<ID>" format. Returns None when no
        material is set. Avoids GetMaterialPropertyName2's BYREF Database
        arg that pywin32 late binding can't marshal.
        """
        try:
            raw = model.MaterialIdName
            if callable(raw):
                raw = raw()
            if not raw:
                return None
            text = str(raw)
            parts = text.split("|")
            if len(parts) >= 2 and parts[1]:
                return parts[1]
            # Some configurations expose just the bare name without
            # delimiters — pass through if it's non-empty.
            return text or None
        except Exception:
            return None

    # --- Custom properties (batch automation lane, Tier 1) ------------------
    # HOST-UNVERIFIED COM (this box has no SolidWorks): code-complete per the
    # set_material write-then-readback prior art; gated here only by the mock.
    # Verify Add3/Get5 dispatch against the swconst typelib on a Windows+SW host.

    def get_custom_properties(self, config: str = "") -> dict:
        """Read the active document's custom properties (document-level when
        config="", else configuration-specific). Pure read — retry-on-dead-COM.

        IModelDocExtension.CustomPropertyManager(config) → GetNames() + a per-
        name read. Get5 carries BYREF [out] params; pywin32 late binding returns
        them as a tuple, so _read_custom_property decodes defensively."""
        return self._retry_read(lambda: self._get_custom_properties_once(config))

    def _get_custom_properties_once(self, config: str) -> dict:
        model = self._active_doc(
            (_SW_DOC_PART, _SW_DOC_ASSEMBLY, _SW_DOC_DRAWING)
        )
        mgr = model.Extension.CustomPropertyManager(config or "")
        names = _call(mgr.GetNames)
        out: dict[str, str] = {}
        for name in (names or []):
            out[str(name)] = self._read_custom_property(mgr, str(name))
        return out

    def _read_custom_property(self, mgr, name: str) -> str:
        """Read one property's resolved value.

        Get5 carries BYREF [out] params (ValOut, ResolvedValOut, WasResolved)
        that late-binding IDispatch will NOT auto-allocate: a bare
        ``mgr.Get5(name, False)`` raises "Parameter not optional" and a 2-arg
        Get2/Get4 the same — the marshalling hole this repo hits elsewhere
        (AddMate3/RunMacro2). We must pass ``VARIANT(VT_BYREF|...)`` out-args and
        read ``.value`` back; the resolved value evaluates linked/expression
        properties. Falls back to the single-arg ``Get(name)`` (raw value,
        late-binding-clean) if Get5 is unavailable. Verified live on SW 2026
        (rev 34.x) — the earlier tuple-decode never ran (Get5 raised first)."""
        try:
            import pythoncom
            import win32com.client
            val_out = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_BSTR, "")
            resolved_out = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_BSTR, "")
            was_resolved = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_BOOL, False)
            mgr.Get5(name, False, val_out, resolved_out, was_resolved)
            return str(resolved_out.value or val_out.value or "")
        except Exception:
            try:
                return str(mgr.Get(name) or "")  # oldest variant: no out-params
            except Exception:
                return ""

    def set_custom_property(self, name: str, value: str, config: str = "") -> dict:
        """Add/replace a custom property on the active document (write-then-
        readback, mirroring set_material). config="" = document-level.

        IModelDocExtension.CustomPropertyManager(config).Add3(name,
        swCustomInfoText=30, value, swCustomPropertyReplaceValue=1). All
        in-params + int return → late binding handles it. A mutation: never
        auto-replayed on dead COM (the caller aborts; the human re-issues)."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string")
        text = "" if value is None else str(value)
        model = self._active_doc(
            (_SW_DOC_PART, _SW_DOC_ASSEMBLY, _SW_DOC_DRAWING)
        )
        mgr = model.Extension.CustomPropertyManager(config or "")
        previous = self._read_custom_property(mgr, name) or None
        _SW_CUSTOM_INFO_TEXT = 30
        _SW_CUSTOM_PROPERTY_REPLACE_VALUE = 1
        try:
            mgr.Add3(name, _SW_CUSTOM_INFO_TEXT, text,
                     _SW_CUSTOM_PROPERTY_REPLACE_VALUE)
        except Exception as e:  # noqa: BLE001
            raise SolidWorksError(f"Could not write custom property {name!r}: {e}") from e
        return {
            "name": name,
            "value": text,
            "applied": True,
            "previous": previous,
            "config": config or "@",
        }

    # --- Export / health / BOM (batch automation lane, Tiers 2/4/5) ---------
    # HOST-UNVERIFIED COM (no SolidWorks on this box): code-complete per prior
    # art; gated here only by the mock. Verify each against the swconst typelib
    # on a Windows+SW host before relying on a leg.

    @staticmethod
    def _select_nothing(model) -> None:
        """SolidWorks exports ONLY the selected bodies when anything is selected,
        and a new feature stays selected: a two-body part went out as one body."""
        try:
            model.ClearSelection2(True)
        except Exception:  # noqa: BLE001
            pass

    @contextmanager
    def _whole_periodic_faces(self, path: str):
        """SolidWorks' "Split periodic faces" export option writes every full
        cylinder (a hole, a pin) as two half faces. Off for this export only."""
        toggle = _SW_TOGGLE_SPLIT_PERIODIC.get(os.path.splitext(path)[1].lower())
        was_on = False
        if toggle:
            try:
                was_on = bool(self._sw.GetUserPreferenceToggle(toggle))
                if was_on:
                    self._sw.SetUserPreferenceToggle(toggle, False)
            except Exception:  # noqa: BLE001 - split faces are still a valid export
                pass
        try:
            yield
        finally:
            if was_on:
                try:
                    self._sw.SetUserPreferenceToggle(toggle, True)
                except Exception:  # noqa: BLE001
                    pass

    def export_document(self, path: str) -> dict:
        """Tier 2 — export the active document to `path`; SW infers the format
        from the extension (.STEP/.IGES/.X_T/.STL/.DXF/.PDF/...). Writes a
        SEPARATE on-host file (constraint #1); the native source is never
        re-saved (the batch driver closes it force=True). A mutation of the
        filesystem → not auto-replayed on dead COM.

        Clones save_as (IModelDoc2.SaveAs, late-binding-clean). If a foreign
        extension renames the working doc on your SW build, switch to
        IModelDocExtension.SaveAs3 (BYREF Errors/Warnings → InvokeTypes, see
        save_active_document's Save3 prior art)."""
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        self._connect()
        model = self._sw.ActiveDoc
        if model is None:
            raise SolidWorksError("No active document to export.")
        self._select_nothing(model)
        try:
            with self._whole_periodic_faces(path):
                result = model.SaveAs(path)
                if callable(result):
                    result = result()
            ok = bool(result)
        except Exception as e:  # noqa: BLE001
            raise SolidWorksError(f"Could not export to {path!r}: {e}") from e
        if not ok:
            raise SolidWorksError((f"Export to {path!r} failed — check extension, parent dir, "
                "permissions."))
        return {"path": path, "exported": True, "errors": 0, "warnings": 0}

    def force_rebuild(self) -> dict:
        """Tier 4 — force a rebuild of the active doc and report success.
        EditRebuild3 is a property under late binding (wrap with _call)."""
        model = self._active_doc(
            (_SW_DOC_PART, _SW_DOC_ASSEMBLY, _SW_DOC_DRAWING)
        )
        try:
            ok = bool(_call(model.EditRebuild3))
        except Exception as e:  # noqa: BLE001
            raise SolidWorksError(f"Rebuild failed: {e}") from e
        return {"rebuilt": ok, "errors": 0 if ok else 1}

    def check_interference(self) -> dict:
        """Tier 4 — interference detection on the active assembly (read-only;
        retry-on-dead-COM). Verified live on SW 2026 (rev 34.x): a real 25mm
        volumetric overlap reports count=1 + volume_mm3; two fully-coincident
        solids report 0 because TreatCoincidenceAsInterference=False (mating
        faces are not interference — the correct default)."""
        return self._retry_read(self._check_interference_once)

    def _check_interference_once(self) -> dict:
        model = self._active_assembly()
        # InterferenceDetectionManager is a PROPERTY returning an object — do
        # NOT wrap it in _call. A late-bound COM object is itself callable (it
        # has a default-member __call__), so _call would invoke a non-existent
        # default member, raise "Member not found", and mask the manager as
        # unavailable (returned count=0 on a real interference — verified live).
        try:
            mgr = model.InterferenceDetectionManager
        except Exception:
            mgr = None
        if mgr is None:
            return {"interferences": [], "count": 0,
                    "note": "interference manager unavailable"}
        try:
            try:
                mgr.TreatCoincidenceAsInterference = False
            except Exception:
                pass
            # GetInterferenceCount RUNS detection; GetInterferences only
            # retrieves the last result. Trigger detection explicitly — relying
            # on a GetInterferences property-access side effect is state-
            # dependent (the long-running server returned 0 where a fresh
            # process did not). _call collapses the no-arg-method-as-property.
            count = int(_call(mgr.GetInterferenceCount) or 0)
            results = _call(mgr.GetInterferences) or []
            pairs = []
            for it in results:
                try:
                    vol = _call(it.Volume)  # native m^3 (COM is meters)
                except Exception:
                    vol = None
                # Convert at the COM boundary like get_mass_properties (m^3→mm^3).
                vol_mm3 = None if vol is None else float(vol) / (_M_PER_MM ** 3)
                pairs.append({"volume_mm3": vol_mm3})
            # count (from GetInterferenceCount) is authoritative; pairs may be
            # shorter if a single item's Volume read failed.
            return {"interferences": pairs, "count": count or len(pairs)}
        except Exception as e:  # noqa: BLE001
            raise SolidWorksError(f"Interference detection failed: {e}") from e

    def get_bom(self) -> dict:
        """Tier 5 — top-level BOM rollup of the active assembly (qty by source
        path; read-only, retry-on-dead-COM). The batch handler writes the CSV
        sidecar — this only reads. HOST-UNVERIFIED."""
        return self._retry_read(self._get_bom_once)

    def _get_bom_once(self) -> dict:
        from collections import Counter

        model = self._active_assembly()
        # ToplevelOnly=True — False returns EVERY component at every level and
        # silently inflates quantities when subassemblies are present.
        comps = model.GetComponents(True) or []  # takes an arg → call directly, not via _call
        counts: Counter = Counter()
        for c in comps:
            try:
                key = _call(c.GetPathName) or _call(c.Name2) or ""
            except Exception:
                key = ""
            counts[str(key)] += 1
        rows = [{"component": k, "qty": v} for k, v in sorted(counts.items())]
        return {"rows": rows, "count": sum(counts.values()), "unique": len(rows)}

    # --- Macro execution (AI-authored-macro lane; crosses constraint #2) -----
    # HOST-UNVERIFIED COM (no SolidWorks on this box). Per the recon: RunMacro2
    # lives on the APPLICATION object (self._sw), not the model. It has ONE BYREF
    # OUT (RunError) → single-BYREF is safe under late binding (pywin32 #1303)
    # via a VARIANT wrapper. PROBE the DISPID once in a live REPL
    # (self._sw._oleobj_.GetIDsOfNames("RunMacro2")) before any InvokeTypes
    # fallback: RET=(11,0) ARGS=((8,1),(8,1),(8,1),(3,1),(16387,3)).

    def run_macro(self, macro_path: str, module_name: str = "",
                  proc_name: str = "main") -> dict:
        """Execute an on-host SolidWorks macro file (.swb) via ISldWorks.
        RunMacro2, then force a rebuild and report. A mutation that runs
        arbitrary code → NEVER auto-replayed on dead COM (the caller aborts).

        Sets UserControl=False first (suppresses modal dialogs that would hang a
        headless run), discovers the real module via GetMacroMethods (the SW
        naming convention is fragile — <basename>1), runs UnloadAfterRun=1, and
        treats any non-zero RunError OR a False return as failure."""
        import os

        if not isinstance(macro_path, str) or not macro_path.strip():
            raise ValueError("macro_path must be a non-empty string")
        if not os.path.isfile(macro_path):
            raise SolidWorksError(f"Macro file not found: {macro_path!r}.")

        self._connect()
        # Suppress blocking dialogs for the headless run — and ALWAYS restore:
        # this is the user's interactive session (GetActiveObject), not a
        # process we own. Left at False, their SW keeps swallowing dialogs and
        # may terminate when the last COM client disconnects.
        prev_user_control = None
        try:
            prev_user_control = bool(self._sw.UserControl)
            self._sw.UserControl = False
        except Exception:
            pass

        try:
            module = module_name or ""
            proc = proc_name or "main"
            # Discover the real module.proc; the filename-derived guess is fragile.
            try:
                methods = self._sw.GetMacroMethods(macro_path, 0)  # takes args → call directly
                if methods:
                    first = str(methods[0])
                    if "." in first:
                        module, proc = first.split(".", 1)
            except Exception:
                pass  # fall back to the passed module/proc

            try:
                import pythoncom
                import win32com.client
                run_error = win32com.client.VARIANT(
                    pythoncom.VT_BYREF | pythoncom.VT_I4, 0
                )
                ok = self._sw.RunMacro2(
                    macro_path, module, proc, 1, run_error  # 1 = UnloadAfterRun
                )
                code = int(run_error.value)
            except Exception as exc:  # noqa: BLE001
                raise SolidWorksError(f"RunMacro2 failed for {macro_path!r}: {exc}") from exc

            if not ok or code != 0:
                raise SolidWorksError((f"Macro {macro_path!r} did not run cleanly "
                    f"(ok={bool(ok)}, RunError={code})."))

            # Post-run rebuild check (the macro may have suppressed rebuild).
            rebuilt = None
            try:
                model = self._sw.ActiveDoc
                if model is not None:
                    rebuilt = bool(_call(model.EditRebuild3))
            except Exception:
                rebuilt = None
            return {"ran": True, "run_error": code, "rebuilt": rebuilt,
                    "module": module, "proc": proc, "path": macro_path}
        finally:
            if prev_user_control is not None:
                try:
                    self._sw.UserControl = prev_user_control
                except Exception:
                    pass

    def get_mass_properties(self) -> dict:
        """Read mass / volume / surface area / COG (retry-on-dead-COM).

        Wrapped in `_retry_read`: a pure read, safe to replay once if the COM
        channel died mid-call. Real work lives in `_get_mass_properties_once`.
        """
        return self._retry_read(self._get_mass_properties_once)

    def _get_mass_properties_once(self) -> dict:
        """Read mass / volume / surface area / COG of the active part.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IModelDocExtension.CreateMassProperty2 invoked via
              DISPID 313 + _oleobj_.InvokeTypes — direct late-binding
              `ext.CreateMassProperty2()` raises "Member not found" on
              this binding (the typelib advertises the method but
              dispatch can't reach it). Same wall as FeatureChamfer /
              FeatureFillet3.
            - Returns IMassProperty2 (DISPATCH). Late-binding access to
              its scalar properties (.Mass, .Volume, etc.) works fine.
            - Older CreateMassProperty (DISPID 13) is functionally
              equivalent except .PrincipalMomentsOfInertia is missing —
              we skip it and require the v2 path.
            - All values converted to mm-native units at the COM boundary
              (mass kg → g, volume m³ → mm³, etc.). Density echoed in
              the SW canonical kg/m³ — not mm-converted, since density
              is dimensionally incompatible with the mm-native pattern.
            - No mutation: the part is not flagged modified.
        """
        import win32com.client

        # Parts AND assemblies: CreateMassProperty2 is an IModelDocExtension
        # call, identical for both doc types (verified live on SW 2026 for the
        # chain-link assembly).
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        ext = model.Extension

        try:
            dispid = ext._oleobj_.GetIDsOfNames("CreateMassProperty2")
            raw = ext._oleobj_.InvokeTypes(
                dispid, 0, 1,
                (9, 0),  # VT_DISPATCH return (IMassProperty2)
                (),
            )
        except Exception as e:
            raise SolidWorksError(
                f"CreateMassProperty2 failed: {e}"
            ) from e
        if raw is None:
            raise SolidWorksError(
                "CreateMassProperty2 returned None — the active part may "
                "have no solid bodies, or SW couldn't compute properties."
            )

        mp = win32com.client.Dispatch(raw)

        def _read_scalar(prop_name: str, default: float = 0.0) -> float:
            try:
                value = getattr(mp, prop_name)
                if callable(value):
                    value = value()
                return float(value)
            except Exception:
                return default

        def _read_seq(prop_name: str) -> list[float]:
            try:
                value = getattr(mp, prop_name)
                if callable(value):
                    value = value()
                return [float(v) for v in value]
            except Exception:
                return []

        mass_kg = _read_scalar("Mass")
        volume_m3 = _read_scalar("Volume")
        area_m2 = _read_scalar("SurfaceArea")
        density = _read_scalar("Density")
        cog_m = _read_seq("CenterOfMass")
        moments_kgm2 = _read_seq("PrincipalMomentsOfInertia")

        if len(cog_m) < 3:
            cog_m = (cog_m + [0.0, 0.0, 0.0])[:3]
        if len(moments_kgm2) < 3:
            moments_kgm2 = (moments_kgm2 + [0.0, 0.0, 0.0])[:3]

        out = {
            "mass_g": mass_kg * 1000.0,
            "volume_mm3": volume_m3 * 1.0e9,
            "surface_area_mm2": area_m2 * 1.0e6,
            "center_of_mass_mm": [c / _M_PER_MM for c in cog_m[:3]],
            "density_kg_per_m3": density,
            "principal_moments_g_mm2": [
                m * 1.0e9 for m in moments_kgm2[:3]
            ],
        }
        # Cheap read-only check: a sketch in edit mode makes the read unreliable.
        try:
            if model.SketchManager.ActiveSketch is not None:
                out.update(_MASS_SKETCH_OPEN)
        except Exception:  # noqa: BLE001 — the flag is advisory
            pass
        return out

    def get_bounding_box(self) -> dict:
        """Overall axis-aligned bounding box (retry-on-dead-COM).

        Wrapped in `_retry_read`: a pure read, safe to replay once if the COM
        channel died mid-call. Real work lives in `_get_bounding_box_once`.
        """
        return self._retry_read(self._get_bounding_box_once)

    @staticmethod
    def _exact_body_box(body) -> list[float] | None:
        """[x0, y0, z0, x1, y1, z1] in meters from the body's extreme points, or
        None. GetBodyBox may include the control points of trimmed free-form
        faces: it gave 402 x 314 x 161 mm for a 251 x 240 x 160 mm import."""
        lo, hi = [], []
        try:
            for i in range(3):
                for sign, side in ((-1.0, lo), (1.0, hi)):
                    d = [0.0, 0.0, 0.0]
                    d[i] = sign
                    out = body._oleobj_.InvokeTypes(
                        _DISPID_IBODY2_GET_EXTREME_POINT, 0, 1, (11, 0),
                        ((5, 1), (5, 1), (5, 1), (16389, 3), (16389, 3), (16389, 3)),
                        *d, 0.0, 0.0, 0.0)
                    if not out[0]:
                        return None
                    side.append(float(out[1 + i]))
        except Exception:  # noqa: BLE001 - the approximate box is still there
            return None
        return lo + hi

    def _get_bounding_box_once(self) -> dict:
        """Overall axis-aligned bounding box of the active part, in mm.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Unions IBody2.GetBodyBox (a 6-tuple xMin,yMin,zMin,
              xMax,yMax,zMax in METERS) over every solid body via the
              existing _iter_bodies helper. NOTE: it's GetBodyBox on
              IBody2 — GetBox is the IFace2 method (different
              interface; conflating them raises AttributeError).
              Verified live against SW 2026. Handles multi-body
              parts correctly.
            - Converted to mm-native at the COM boundary (/ _M_PER_MM),
              matching get_mass_properties' COG convention.
            - A body whose GetBodyBox fails surfaces a DIAGNOSTIC
              SolidWorksError (named body + reason) rather than being
              silently skipped — "errors are diagnostic". The
              "no bodies at all" case is reported distinctly from a
              "bodies exist but GetBodyBox failed" case so a future
              binding regression isn't misdiagnosed as an empty part.
            - No mutation: the part is not flagged modified.
        """
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        x_min = y_min = z_min = float("inf")
        x_max = y_max = z_max = float("-inf")
        body_count = 0
        boxed = 0

        # Assembly path: _iter_bodies is part-only (IPartDoc.GetBodies2) —
        # union each resolved component's assembly-space box instead
        # (IComponent2.GetBox applies the component transform itself).
        if _call(model.GetType) == _SW_DOC_ASSEMBLY:
            for comp in self._iter_com_components(model):
                try:
                    if _call(comp.GetSuppression) == 0:  # suppressed
                        continue
                except Exception:
                    pass
                body_count += 1
                try:
                    box = comp.GetBox(False, False)
                except Exception:
                    continue
                if box is None or len(box) < 6:
                    continue
                boxed += 1
                x_min = min(x_min, box[0])
                y_min = min(y_min, box[1])
                z_min = min(z_min, box[2])
                x_max = max(x_max, box[3])
                y_max = max(y_max, box[4])
                z_max = max(z_max, box[5])
            if body_count == 0:
                raise SolidWorksError(
                    ("Active assembly has no resolved components; "
                        "nothing to bound.")
                )
            if boxed == 0:
                raise SolidWorksError(
                    (f"Assembly has {body_count} component(s) but GetBox "
                        "returned no valid box for any of them.")
                )
            min_mm = [x_min / _M_PER_MM, y_min / _M_PER_MM, z_min / _M_PER_MM]
            max_mm = [x_max / _M_PER_MM, y_max / _M_PER_MM, z_max / _M_PER_MM]
            return {
                "min_mm": min_mm,
                "max_mm": max_mm,
                "size_mm": [max_mm[i] - min_mm[i] for i in range(3)],
                "center_mm": [(min_mm[i] + max_mm[i]) / 2.0 for i in range(3)],
            }

        for name, body in self._iter_bodies(model):
            body_count += 1
            try:
                box = body.GetBodyBox
                if callable(box):
                    box = box()
            except Exception as e:
                raise SolidWorksError(
                    f"GetBodyBox failed for body {name!r}: {e!r}."
                ) from e
            if box is None or len(box) < 6:
                continue
            box = self._exact_body_box(body) or box
            boxed += 1
            x_min = min(x_min, box[0])
            y_min = min(y_min, box[1])
            z_min = min(z_min, box[2])
            x_max = max(x_max, box[3])
            y_max = max(y_max, box[4])
            z_max = max(z_max, box[5])
        if body_count == 0:
            raise SolidWorksError(
                "Active part has no solid bodies; nothing to bound."
            )
        if boxed == 0:
            raise SolidWorksError(
                (f"Part has {body_count} body(ies) but GetBodyBox "
                    "returned no valid box for any of them.")
            )
        min_mm = [x_min / _M_PER_MM, y_min / _M_PER_MM, z_min / _M_PER_MM]
        max_mm = [x_max / _M_PER_MM, y_max / _M_PER_MM, z_max / _M_PER_MM]
        size_mm = [max_mm[i] - min_mm[i] for i in range(3)]
        center_mm = [(min_mm[i] + max_mm[i]) / 2.0 for i in range(3)]
        return {
            "min_mm": min_mm,
            "max_mm": max_mm,
            "size_mm": size_mm,
            "center_mm": center_mm,
        }

    def capture_views(
        self,
        views: list[str] | None = None,
        with_dims: bool = False,
        section: dict | None = None,
    ) -> list[str]:
        """Render the active part to one PNG per requested view.

        See server.py's @mcp.tool docstring for user-facing semantics
        and the Privacy note (the MCP client decides where screenshots go).

        `section` ({plane, offset_mm}) renders each view through a graphics
        cut plane so internal cuts the silhouette occludes become visible.
        UNVERIFIED on this pywin32 binding (IModelViewManager.CreateSectionView
        takes a typed arg late binding may not marshal — DISPID fallback wired,
        needs a live probe); on failure it raises pointing to the deterministic
        list_faces check rather than silently returning a non-section view.

        Implementation notes:
            - Per view: IModelDoc2.ShowNamedView2("", id) sets the
              orientation via swStandardViews_e id (see _VIEW_ID_MAP).
              The name form ("*Front", -1) silently no-ops in this
              binding — MUST use the ID form. ViewZoomtofit2() frames
              the model, then IModelDoc2.SaveAs with a '.png' path —
              SW infers PNG from the extension. SaveAs(path) is the
              SAME single-BSTR late-bound call save_as() already uses
              reliably for .SLDPRT (no BYREF outs, no InvokeTypes).
            - ShowNamedView2 / ViewZoomtofit2 are BEST-EFFORT: a
              "Member not found" wall (same as CreateMassProperty2)
              only means the capture happens at the current
              orientation — still a valid image — so these are
              swallowed. (DISPID fallback can be added here if a live
              smoke run shows it's needed; verify the DISPID live.)
            - RENDER RACE: SaveAs reads the graphics buffer
              synchronously but ShowNamedView2 repaints async on SW's
              UI thread. Without a settle, every SaveAs captures the
              PRIOR view (verified live: views came out aliased /
              duplicated). Fix: pump waiting messages, sleep
              _VIEW_SETTLE_SEC, pump again, THEN SaveAs — empirically
              a stable 4/4-distinct on SW 2026.
            - SaveAs is the HARD step and is NOT swallowed: the whole
              point of the perception loop is sight, so a view that
              can't be written raises a diagnostic SolidWorksError
              naming the view + the underlying reason (e.g. the SW
              image-export dialog appeared) rather than silently
              returning fewer images. All-or-nothing keeps the
              returned paths aligned 1:1 with the requested views.
            - with_dims is accepted but a v1 no-op (model-dim overlay
              needs a much larger annotation-display surface). The
              param exists so the signature is stable. TODO(with_dims).
            - No mutation: orientation/zoom are view-only; SaveAs to an
              image path does NOT change the doc's own save target
              (unlike SaveAs to .SLDPRT).
        """
        # Part OR assembly — the tool contract says "render the active part or
        # assembly" and the mock renders both; every call below is IModelDoc2-
        # level, so assembly visual verification must not be gated out.
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        resolved = _resolve_views(views)
        section_spec = _validate_section_spec(section)
        out_dir = _views_dir()
        section_token = None
        if section_spec is not None:
            section_token = self._enable_section_view(model, *section_spec)
        try:
            return self._render_views(model, resolved, out_dir)
        finally:
            if section_spec is not None:
                # ALWAYS restore the model — never leave it visually sectioned.
                self._disable_section_view(model, section_token)

    def _render_views(self, model, resolved, out_dir) -> list[str]:
        """Orientation + SaveAs loop shared by full-body and sectioned captures."""
        import time

        import pythoncom

        paths: list[str] = []
        for v in resolved:
            view_id = _VIEW_ID_MAP[v]
            png_path = os.path.join(out_dir, f"{v}.png")
            # Orientation is best-effort. MUST use the ID form
            # ShowNamedView2("", swStandardViews_e) — the name form
            # ("*Front", -1) silently no-ops in this binding (verified
            # live). ViewZoomtofit2 is no-arg so it may surface as a
            # property under late binding — _call handles both. A
            # failure here only means we capture at the current
            # orientation.
            try:
                model.ShowNamedView2("", view_id)
            except Exception:
                pass
            try:
                _call(model.ViewZoomtofit2)
            except Exception:
                pass
            # Let SW's UI thread actually repaint the new orientation
            # before the synchronous SaveAs grabs the buffer (see the
            # RENDER RACE note above). Pump-sleep-pump is what tested
            # stable 4/4-distinct live.
            pythoncom.PumpWaitingMessages()
            time.sleep(max(0.0, _view_settle_sec()))
            pythoncom.PumpWaitingMessages()
            # SaveAs is the hard step — surface why this specific view
            # failed instead of silently returning fewer images.
            try:
                result = model.SaveAs(png_path)
                if callable(result):
                    result = result()
                ok = bool(result) and os.path.isfile(png_path)
                reason = "" if ok else "SaveAs returned False / no file"
            except Exception as e:
                ok = False
                reason = repr(e)
            if not ok:
                raise SolidWorksError(
                    (f"Could not capture view {v!r} (SaveAs PNG "
                        f"failed: {reason}). Likely: SW popped the image-"
                        "export options dialog, or the part isn't "
                        "visible. If persistent, the SaveBMP + "
                        "_encode_png fallback is needed.")
                )
            paths.append(png_path)
        return paths

    # --- Section-view helpers (Fix: verify internal cuts) --------------------
    # UNVERIFIED on this pywin32 binding. Documented chain (help.solidworks.com,
    # IModelViewManager 2013/2019): IModelDoc2.ModelViewManager ->
    # CreateSectionViewData() -> CreateSectionView(svData:ISectionViewData) ->
    # ... -> RemoveSectionView(). CreateSectionView takes a typed COM arg late
    # binding may not marshal (same class as AddMate3) — DISPID fallback wired,
    # its DISPID must be confirmed against a live SW. On any failure we raise
    # pointing to the deterministic list_faces check, never silently return a
    # non-section image.
    def _enable_section_view(self, model, plane: str, offset_mm: float):
        """Turn on a graphics section at `plane` + `offset_mm`. Returns a teardown
        token (a temporary reference-plane name to delete, or None)."""
        temp_plane = None
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        # A nonzero offset needs its own reference plane (ISectionViewData has no
        # scalar-offset arg); offset 0 sections on the standard plane.
        if abs(offset_mm) > 1e-9:
            temp_plane = self.create_reference_plane(
                offset_from=plane, offset_mm=offset_mm
            ).get("name")
            selected = self._select_refplane_with_mark(model, temp_plane, 0)
        else:
            selected = self._select_refplane_with_mark(model, plane, 0)
        if not selected:
            if temp_plane:
                self._delete_temp_plane(model, temp_plane)
            raise SolidWorksError(
                f"Could not select the section plane {plane!r}."
            )
        try:
            # ModelViewManager is a PROPERTY returning an object — do NOT wrap
            # in _call (the default-member trap documented on
            # InterferenceDetectionManager above, verified live).
            mvm = model.ModelViewManager
            svd_attr = mvm.CreateSectionViewData
            # No-arg method vs pre-evaluated object: invoke only a true bound
            # method — a CDispatch carries _oleobj_ and is itself callable.
            svd = (svd_attr() if callable(svd_attr)
                   and not hasattr(svd_attr, "_oleobj_") else svd_attr)
            try:
                svd.Redraw = False  # render-only; skip section-body validation
            except Exception:
                pass
            try:
                ok = bool(mvm.CreateSectionView(svd))
            except Exception:
                # late binding can't marshal the typed ISectionViewData arg
                dispid = mvm._oleobj_.GetIDsOfNames("CreateSectionView")
                raw = getattr(svd, "_oleobj_", svd)
                ok = bool(mvm._oleobj_.InvokeTypes(dispid, 0, 1, (11, 0), ((9, 0),), raw))
        except Exception as e:
            if temp_plane:
                self._delete_temp_plane(model, temp_plane)
            raise SolidWorksError(
                ("Section view is unreachable on this COM binding; use list_faces "
                    "(radius + centroid) to verify internal cuts instead.")
            ) from e
        if not ok:
            if temp_plane:
                self._delete_temp_plane(model, temp_plane)
            raise SolidWorksError(
                "CreateSectionView did not enable a section; use list_faces."
            )
        return temp_plane

    def _disable_section_view(self, model, token) -> None:
        """Remove the active section view + any temporary cut plane. Best-effort."""
        try:
            mvm = model.ModelViewManager  # an object: `_call` would raise here
            try:
                _call(mvm.RemoveSectionView)
            except Exception:
                try:
                    dispid = mvm._oleobj_.GetIDsOfNames("RemoveSectionView")
                    mvm._oleobj_.InvokeTypes(dispid, 0, 1, (11, 0), ())
                except Exception:
                    pass
        except Exception:
            pass
        if token:
            self._delete_temp_plane(model, token)

    def _delete_temp_plane(self, model, name) -> None:
        """Select a named reference plane and delete it. Best-effort cleanup."""
        try:
            model.ClearSelection2(True)
            if self._select_refplane_with_mark(model, name, 0):
                model.Extension.DeleteSelection2(0)
        except Exception:
            pass

    def _select_hole_points(
        self, model, centroid: list[float], positions_mm: list | None,
        face_box: list[float] | None,
    ) -> str:
        """Leave a sketch on the face with one point per hole center, and those
        points selected for HoleWizard5. Returns the sketch's name."""
        opened = self.create_sketch_on_face(centroid)
        axes = opened["sketch_axis_mapping"]
        if axes is None:
            raise SolidWorksError("hole_wizard needs a planar face.")
        x_dir, y_dir = axes["sketch_x_world_direction"], axes["sketch_y_world_direction"]
        origin = axes["sketch_origin_world_mm"]
        normal = [
            x_dir[(k + 1) % 3] * y_dir[(k + 2) % 3] - x_dir[(k + 2) % 3] * y_dir[(k + 1) % 3]
            for k in range(3)
        ]
        points = _hole_positions_on_face(positions_mm, centroid, normal, face_box)
        sketch_mgr = model.SketchManager
        sketch_mgr.AddToDB = True  # exact: no snapping to nearby geometry
        try:
            for p in points:
                d = [p[k] - origin[k] for k in range(3)]
                sketch_mgr.CreatePoint(
                    sum(d[k] * x_dir[k] for k in range(3)) * _M_PER_MM,
                    sum(d[k] * y_dir[k] for k in range(3)) * _M_PER_MM,
                    0.0,
                )
        finally:
            sketch_mgr.AddToDB = False
        self._exit_active_sketch(sketch_mgr)
        model.ClearSelection2(True)
        for i, p in enumerate(points):
            if not self._select_by_id2(
                model.Extension, "", "EXTSKETCHPOINT",
                x=p[0] * _M_PER_MM, y=p[1] * _M_PER_MM, z=p[2] * _M_PER_MM,
                mark=0, append=i > 0,
            ):
                raise SolidWorksError(f"Could not place a hole at {p}.")
        return opened["name"]

    def _hide_sketch(self, model, name: str) -> None:
        """Best effort: a visible helper sketch is only clutter."""
        try:
            model.ClearSelection2(True)
            self._reselect_sketch_at_mark0(model, name)
            _call(model.BlankSketch)
            model.ClearSelection2(True)
        except Exception:
            pass

    def hole_wizard(
        self,
        hole_type: str,
        size: str,
        face_centroid_mm: list[float],
        *,
        end_condition: str = "blind",
        depth_mm: float = 0.0,
        thread_class: str = "6H",
        positions_mm: list[list[float]] | None = None,
    ) -> Feature:
        """Drill a standard ISO Metric tap, counterbore or countersink on a face.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.HoleWizard5 via DISPID 222 +
              _oleobj_.InvokeTypes. The typelib spec (verified empirically
              against scripts/diag_holewizard4.py) has 27 args with
              EndType as VT_I2 (short int) — late binding silently
              mismarshals; DISPID + InvokeTypes with explicit types is
              the only reliable path.
            - Pre-selection: the sketch points marking the hole centers
              (see _select_hole_points), one feature for all of them.
            - Clearance hole_type (swWzdHole=2) is NOT supported in v1:
              all FTI 0..250 silently return None on SW 2026.
              Use add_bolt_circle / extrude_cut for clearance holes.
            - Returns IFeature directly (DISPATCH return). The new
              feature's name comes in the SolidWorks UI language. _TYPE_MAP maps "HoleWzd" to
              "hole_wizard" regardless of the localized display name.
            - Macro-recording trap: SW VBA recorder inserts a phantom
              `-1` before ThreadClass for tap holes. DO NOT add it
              here — the typelib's 27-arg sig is canonical.
        """
        # --- Validation (mirrors mock) ---
        if hole_type not in _VALID_HOLE_TYPES:
            raise ValueError(
                f"hole_type must be one of {list(_VALID_HOLE_TYPES)}; "
                f"got {hole_type!r}. Use add_bolt_circle for clearance "
                "through-holes (clearance is not supported in v1)."
            )
        valid_sizes = _HOLE_WIZARD_SIZES[hole_type]
        if size not in valid_sizes:
            raise ValueError(
                f"size {size!r} not supported for hole_type={hole_type!r}; "
                f"allowed: {list(valid_sizes)}"
            )
        if end_condition not in ("blind", "through_all"):
            raise ValueError(
                f"end_condition must be 'blind' or 'through_all'; "
                f"got {end_condition!r}"
            )
        _require_hole_depth(hole_type, size, end_condition, depth_mm)
        if (
            not isinstance(face_centroid_mm, (list, tuple))
            or len(face_centroid_mm) != 3
        ):
            raise ValueError(
                "face_centroid_mm must be a 3-element [x, y, z] list/tuple; "
                f"got {face_centroid_mm!r}"
            )

        model = self._active_part()
        self._ensure_sw_typelib()

        # Resolve face dispatch.
        body_name, face_index, face, _ = self._find_face_by_centroid(
            model, list(face_centroid_mm)
        )

        try:
            face_box = [float(v) / _M_PER_MM for v in _call(face.GetBox)][:6]
        except Exception:
            face_box = None

        # Capture the part bbox for the post-call shrink check (see
        # below). Stored in protocol-mm units; whole-part scope so we
        # catch corruption that touches other bodies too.
        bbox_before = self.get_bounding_box()
        bbox_dom_axis = None
        if face_box is not None and len(face_box) == 6:
            extents = [face_box[i + 3] - face_box[i] for i in range(3)]
            bbox_dom_axis = extents.index(min(extents))

        # Holes go where preselected sketch points are. With only the face
        # selected SW drops ONE hole where the part origin projects onto it.
        # The holes stay tied to this sketch, so it ends up hidden, not deleted.
        pre_names = self._safe_feature_names()
        try:
            points_sketch = self._select_hole_points(
                model, list(face_centroid_mm), positions_mm, face_box
            )
        except Exception:
            self._rollback_new_features(pre_names)
            raise

        fm = model.FeatureManager
        try:
            ret = fm._oleobj_.InvokeTypes(
                _DISPID_HOLE_WIZARD5, 0, 1,
                _HOLE_WIZARD5_RET,
                _HOLE_WIZARD5_ARGS,
                *_hole_wizard5_args(
                    hole_type, size, end_condition, depth_mm, str(thread_class)
                ),
            )
        except Exception as e:
            self._rollback_new_features(pre_names)
            raise SolidWorksError(f"HoleWizard5 failed: {e}") from e
        if ret is None:
            self._rollback_new_features(pre_names)
            raise SolidWorksError(
                f"SolidWorks made no hole for {hole_type!r} size={size!r}. "
                "Likely causes: "
                "(1) a position is not on solid material (e.g. inside an "
                "existing hole in that face); "
                "(2) SOLIDWORKS Toolbox add-in not loaded — enable via "
                "Tools > Add-Ins > SOLIDWORKS Toolbox + "
                "Toolbox Library; "
                "(3) the Toolbox database does not have an ISO entry "
                f"for {size!r} of this type — check the .mdb config."
            )

        # --- Post-call bbox-shrink check (removes the hole again) ---
        # A hole inside a face never shortens the part. When the hole or its
        # screw head is wider than the face (the end step of a shaft), SW eats
        # the whole end instead, without an error. Sideways, up to 1 mm may go
        # where a hole breaks out through an edge.
        bbox_after = self.get_bounding_box()
        size_before = bbox_before["size_mm"]
        size_after = bbox_after["size_mm"]
        deltas = [size_after[i] - size_before[i] for i in range(3)]
        offending: list[str] = []
        for i in range(3):
            axis_name = ["X", "Y", "Z"][i]
            budget = 0.01 if i == bbox_dom_axis else 1.0
            if deltas[i] < -budget:
                offending.append(
                    f"{axis_name}: {size_before[i]:.2f} -> {size_after[i]:.2f} "
                    f"(delta {deltas[i]:+.2f}mm, budget {-budget:+.2f}mm)"
                )
        if offending:
            self._rollback_new_features(pre_names)
            raise SolidWorksError(
                (f"HoleWizard5 left the part corrupted — bbox shrank "
                    f"more than expected on: {'; '.join(offending)}. "
                    "Typical cause: the hole (or its counterbore) is "
                    "wider than the shaft step it lands on. The hole was "
                    "removed again. Use a smaller size or a larger face.")
            )

        self._sketch_origin = None  # the helper sketch is closed
        self._hide_sketch(model, points_sketch)  # only now: hidden points can't be picked
        import win32com.client
        new_feat = win32com.client.Dispatch(ret)
        feat_name = _feature_name_or(
            new_feat, "Tapped Hole?" if hole_type == "tap" else "Counterbore?"
        )

        # Return values mirror the mock's synthetic dimensions, but
        # the live feature's actual D1/D2 round-trip via
        # get_active_part_info (which probes Parameter("D1@feat") etc.)
        return Feature(
            name=feat_name,
            type="hole_wizard",
            dimensions={
                "D1": _MOCK_HOLE_DIAMETER_MM[(hole_type, size)],
                "D2": float(depth_mm) if end_condition == "blind" else 0.0,
            },
        )

    def sweep_sketch(
        self,
        profile_sketch_name: str,
        path_sketch_name: str,
        *,
        merge: bool = True,
    ) -> Feature:
        """Sweep a closed profile sketch along a path sketch (boss).

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.InsertProtrusionSwept4 via
              DISPID 256 + InvokeTypes. 20-arg signature verified
              against gen_py at Temp\\gen_py\\3.14\\83A33D31-...x0x34x0.py
              line 24342.
            - Pre-selection: profile sketch at Mark=1 + path sketch at
              Mark=4 (per SW recorded-macro convention). Both are
              selected via SelectByID2 with type='SKETCH'.
            - All advanced options use safe defaults: no twist,
              follow-path orientation, no thin-feature, no guide curves,
              no circular profile shortcut. Customers who need those
              can call extrude_cut + manual chamfer/fillet workarounds
              for v1.
            - Returns IFeature directly (DISPATCH return).
        """
        if not isinstance(profile_sketch_name, str) or not profile_sketch_name.strip():
            raise ValueError("profile_sketch_name must be a non-empty string")
        if not isinstance(path_sketch_name, str) or not path_sketch_name.strip():
            raise ValueError("path_sketch_name must be a non-empty string")
        if profile_sketch_name == path_sketch_name:
            raise ValueError(
                "profile_sketch_name and path_sketch_name must differ"
            )

        model = self._active_part()
        self._ensure_sw_typelib()
        ext = model.Extension

        # Clear and pre-select profile + path with their respective marks.
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        profile_ok = self._select_by_id2(
            ext, profile_sketch_name, "SKETCH", mark=1, append=False,
        )
        if not profile_ok:
            raise SolidWorksError(
                f"Could not select profile sketch {profile_sketch_name!r} "
                "via SelectByID2(SKETCH). Verify the sketch exists in the "
                "feature tree (case-sensitive name match)."
            )
        path_ok = self._select_by_id2(
            ext, path_sketch_name, "SKETCH", mark=4, append=True,
        )
        if not path_ok:
            raise SolidWorksError(
                f"Could not select path sketch {path_sketch_name!r} "
                "via SelectByID2(SKETCH). Verify the sketch exists."
            )

        fm = model.FeatureManager
        try:
            ret = fm._oleobj_.InvokeTypes(
                _DISPID_INSERT_PROTRUSION_SWEPT4, 0, 1,
                _INSERT_PROTRUSION_SWEPT4_RET,
                _INSERT_PROTRUSION_SWEPT4_ARGS,
                False,                          # 1  Propagate
                False,                          # 2  Alignment (False = follow path)
                0,                              # 3  TwistCtrlOption (0 = no twist)
                False,                          # 4  KeepTangency
                False,                          # 5  BAdvancedSmoothing
                0,                              # 6  StartMatchingType
                0,                              # 7  EndMatchingType
                False,                          # 8  IsThinBody
                0.0,                            # 9  Thickness1
                0.0,                            # 10 Thickness2
                0,                              # 11 ThinType
                0,                              # 12 PathAlign
                bool(merge),                    # 13 Merge
                True,                           # 14 UseFeatScope
                True,                           # 15 UseAutoSelect
                0.0,                            # 16 TwistAngle
                False,                          # 17 BMergeSmoothFaces
                False,                          # 18 CircularProfile
                0.0,                            # 19 CircularProfileDiameter
                0,                              # 20 Direction
            )
        except Exception as e:
            raise SolidWorksError(f"InsertProtrusionSwept4 failed: {e}") from e
        if ret is None:
            raise SolidWorksError(
                f"InsertProtrusionSwept4 returned None for profile="
                f"{profile_sketch_name!r}, path={path_sketch_name!r}. "
                "Likely causes: (1) the profile sketch isn't a closed "
                "contour; (2) the path sketch crosses itself; (3) the "
                "profile plane isn't tangent (or near-tangent) to the "
                "path's start; (4) the SW geometry kernel can't sweep "
                "the profile through the path's curvature."
            )

        import win32com.client
        new_feat = win32com.client.Dispatch(ret)
        feat_name = _feature_name_or(new_feat, "Sweep?")

        return Feature(
            name=feat_name,
            type="boss_sweep",
            dimensions={},
        )

    def sweep_cut(
        self,
        profile_sketch_name: str,
        path_sketch_name: str,
    ) -> Feature:
        """Sweep-cut: subtract a swept-profile-along-path volume.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.InsertCutSwept5 via DISPID 257 +
              InvokeTypes. 22-arg signature verified against gen_py at
              line 23671. Same shape as InsertProtrusionSwept4 minus
              Merge, plus AssemblyFeatureScope / AutoSelectComponents /
              PropagateFeatureToParts.
            - Pre-selection identical to sweep_sketch.
        """
        if not isinstance(profile_sketch_name, str) or not profile_sketch_name.strip():
            raise ValueError("profile_sketch_name must be a non-empty string")
        if not isinstance(path_sketch_name, str) or not path_sketch_name.strip():
            raise ValueError("path_sketch_name must be a non-empty string")
        if profile_sketch_name == path_sketch_name:
            raise ValueError(
                "profile_sketch_name and path_sketch_name must differ"
            )

        model = self._active_part()
        self._ensure_sw_typelib()
        ext = model.Extension

        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        if not self._select_by_id2(
            ext, profile_sketch_name, "SKETCH", mark=1, append=False,
        ):
            raise SolidWorksError(
                f"Could not select profile sketch {profile_sketch_name!r}."
            )
        if not self._select_by_id2(
            ext, path_sketch_name, "SKETCH", mark=4, append=True,
        ):
            raise SolidWorksError(
                f"Could not select path sketch {path_sketch_name!r}."
            )

        fm = model.FeatureManager
        try:
            ret = fm._oleobj_.InvokeTypes(
                _DISPID_INSERT_CUT_SWEPT5, 0, 1,
                _INSERT_CUT_SWEPT5_RET,
                _INSERT_CUT_SWEPT5_ARGS,
                False,                          # 1  Propagate
                False,                          # 2  Alignment
                0,                              # 3  TwistCtrlOption
                False,                          # 4  KeepTangency
                False,                          # 5  BAdvancedSmoothing
                0,                              # 6  StartMatchingType
                0,                              # 7  EndMatchingType
                False,                          # 8  IsThinBody
                0.0,                            # 9  Thickness1
                0.0,                            # 10 Thickness2
                0,                              # 11 ThinType
                0,                              # 12 PathAlign
                True,                           # 13 UseFeatScope
                True,                           # 14 UseAutoSelect
                0.0,                            # 15 TwistAngle
                False,                          # 16 BMergeSmoothFaces
                False,                          # 17 AssemblyFeatureScope
                False,                          # 18 AutoSelectComponents
                False,                          # 19 PropagateFeatureToParts
                False,                          # 20 CircularProfile
                0.0,                            # 21 CircularProfileDiameter
                0,                              # 22 Direction
            )
        except Exception as e:
            raise SolidWorksError(f"InsertCutSwept5 failed: {e}") from e
        if ret is None:
            fallback = self._sweep_cut_by_subtraction(
                model, profile_sketch_name, path_sketch_name)
            if fallback is not None:
                return fallback
            raise SolidWorksError(
                "InsertCutSwept5 returned None. Likely causes: "
                "(1) profile sketch isn't closed; (2) path sketch is "
                "invalid; (3) the swept volume doesn't intersect any "
                "existing solid material."
            )

        import win32com.client
        new_feat = win32com.client.Dispatch(ret)
        feat_name = _feature_name_or(new_feat, "Cut-Sweep?")

        return Feature(
            name=feat_name,
            type="cut_sweep",
            dimensions={},
        )

    def _sweep_cut_by_subtraction(self, model, profile: str, path: str) -> Feature | None:
        """The same volume as a swept body subtracted from the part, or None.

        SolidWorks refuses some swept cuts whose profile and path it sweeps as a
        boss without complaint (live: grooves that follow a bend). Only for a
        part with one body: with several, which one to cut is the caller's call."""
        names = self._safe_feature_names()
        bodies = self._list_body_names(model)
        if len(bodies) != 1 or names is None:
            return None
        try:
            self.sweep_sketch(profile, path, merge=False)
            now = dict(self._iter_bodies(model))
            tool = [b for b in now if b not in bodies]
            if len(now) != 2 or len(tool) != 1:
                raise SolidWorksError("the sweep did not make one separate body")
            main = next(b for b in now if b != tool[0])
            out = self.combine_bodies("subtract", [main, tool[0]])
        except (SolidWorksError, ValueError):
            self._rollback_new_features(names)
            return None
        return Feature(
            name=out["name"], type="cut_sweep", dimensions={},
            note="SolidWorks refused a swept cut here, so the same volume was swept as a "
                 "separate body and subtracted (two features in the tree).")

    def _infer_reference_type(
        self, end_condition: str, reference_name: str
    ) -> str:
        """Pick the SelectByID2 Type string for a cut reference entity.

        - up_to_body: always SOLIDBODY.
        - up_to_surface / offset_from_surface: FACE by default; PLANE when the
          name looks like a reference plane (Plane1, Front Plane, etc.). The caller
          falls back to PLANE on FACE-selection failure if the heuristic was
          wrong.
        """
        if end_condition == "up_to_body":
            return "SOLIDBODY"
        # surface conditions: FACE vs PLANE
        if _entity_type_hint(reference_name) == "PLANE":
            return "PLANE"
        return "FACE"

    def activate_configuration(self, name: str) -> str:
        """Switch to a named configuration.

        Verifies success by reading back `ConfigurationManager.ActiveConfiguration.Name`
        rather than trusting `ShowConfiguration2`'s return value — empirically
        in this binding it returns False even when the activation succeeds.
        """
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        previous = self._active_config_name(model)
        if name not in self._configuration_names(model):
            raise ValueError(f"Configuration {name!r} does not exist")
        try:
            model.ShowConfiguration2(name)
        except Exception:
            pass  # return value is unreliable; fall through to read-back check
        actual = self._active_config_name(model)
        if actual != name:
            raise SolidWorksError(
                f"Configuration {name!r} did not become active (still {actual!r})."
            )
        return previous

    # --- helpers ---

    def _part_title(self, model) -> str:
        """Best-effort 'name of the part' string. Strips modified marker."""
        title = (_call(model.GetTitle) or "").rstrip()
        if title.endswith("*"):
            title = title[:-1].rstrip()
        return title

    @staticmethod
    def _normalized_type(com_feature, type_str: str) -> str:
        """The Protocol's name for a feature type; unknown ones in lower case."""
        if type_str == "ICE":
            # SW 2026 returns "ICE" from GetTypeName2 for BOTH boss- and
            # cut-extrudes built via FeatureExtrusion3 (only the base extrude
            # says "Extrusion"); the v1 GetTypeName still discriminates
            # ("Boss" / "Cut"). Without this, every API-built boss reads as a
            # cut and poisons the verifier heuristics. Verified live SW2026 ES.
            try:
                if _call(com_feature.GetTypeName) in ("Boss", "Extrusion"):
                    return "boss_extrude"
            except Exception:
                pass  # keep the cut_extrude mapping
        return _TYPE_MAP.get(type_str, str(type_str).lower())

    def _feature_from_com(self, model, com_feature) -> Feature | None:
        """Build a Feature dataclass from an IFeature COM handle."""
        try:
            type_str = _call(com_feature.GetTypeName2)
            name = com_feature.Name  # property in any binding
        except Exception:
            return None
        norm_type = self._normalized_type(com_feature, type_str)
        dims = self._read_dimensions(model, name, type_str)
        return Feature(name=name, type=norm_type, dimensions=dims)

    def _read_dimensions(
        self, model, feature_name: str, type_str: str
    ) -> dict[str, float]:
        """Read the canonical dimensions for a feature, in Protocol units.

        Lengths are returned in millimeters; angles in degrees. See
        _dimension_value_to_protocol_units for the conversion rule.

        Probes `IModelDoc2.Parameter("Dn@feature")` for the dimension names
        SolidWorks assigns by default to each feature type (see _DIM_CANDIDATES).
        Returns only dimensions that exist on this feature.

        Why probe instead of enumerate: `IFeature.GetFirstDisplayDimension`
        and `GetDefinition` are not exposed via IDispatch on modern SolidWorks,
        so late-binding pywin32 can't iterate them. `Parameter()` is reliable.
        """
        dims: dict[str, float] = {}
        candidates = _DIM_CANDIDATES.get(type_str)
        if not candidates:
            return dims
        for cand in candidates:
            try:
                param = model.Parameter(f"{cand}@{feature_name}")
            except Exception:
                continue
            if param is None:
                continue
            try:
                value_native = param.GetSystemValue2("")
                dims[cand] = _dimension_value_to_protocol_units(
                    float(value_native), type_str, cand
                )
            except Exception:
                continue
        return dims

    def _iter_features(self, model):
        """Yield every IFeature in the active part.

        Uses `IFeatureManager.GetFeatures(False)` rather than the older
        `IModelDoc2.FirstFeature()` / `GetNextFeature()` chain — the latter is
        not exposed via IDispatch on modern SolidWorks versions and fails late
        binding with 'Member not found'.
        """
        fm = model.FeatureManager
        feats = fm.GetFeatures(False)
        if feats is None:
            return
        for f in feats:
            if f is not None:
                yield f

    @_in_one_command
    def _list_feature_names(self, model) -> list[str]:
        """Enumerate every feature name in the active part.

        Used by linear_pattern / circular_pattern / mirror_feature for the
        same fail-fast `feature_names` validation pattern that
        extrude_cut.target_bodies uses for body names. Falls back to an
        empty list when iteration fails — downstream validation then
        surfaces "unknown feature" rather than crashing the whole call.
        """
        names: list[str] = []
        for f in self._iter_features(model):
            try:
                n = f.Name
                if callable(n):
                    n = n()
                names.append(str(n))
            except Exception:
                continue
        return names

    def _read_feature_by_name(self, model, feature_name: str) -> Feature:
        """Walk the feature tree and return the named feature as a Feature."""
        for com_feat in self._iter_features(model):
            try:
                if com_feat.Name == feature_name:
                    feat = self._feature_from_com(model, com_feat)
                    if feat is not None:
                        return feat
            except Exception:
                continue
        # Should be unreachable if modify_dimension just succeeded against this
        # feature, but raise rather than return junk.
        raise SolidWorksError(
            f"Feature {feature_name!r} disappeared after rebuild."
        )

    # --- assembly helpers ---

    def _active_config_name(self, model) -> str:
        """Return the active configuration's name.

        In late binding, `model.GetActiveConfiguration` exposes a callable wrapper
        that fails with 'Member not found' when invoked. The reliable path is
        `model.ConfigurationManager.ActiveConfiguration.Name`, all attribute access.
        """
        try:
            cfg = model.ConfigurationManager.ActiveConfiguration
            if cfg is None:
                return ""
            return str(cfg.Name)
        except Exception:
            return ""

    def _configuration_names(self, model) -> list[str]:
        """List all configuration names on the active document.

        `model.GetConfigurationNames` is exposed as a property (no-arg method
        evaluated at attribute access), so calling it with `()` fails. Access
        it as an attribute and we get the tuple directly.
        """
        try:
            names = model.GetConfigurationNames
        except Exception:
            return []
        if names is None:
            return []
        return [str(n) for n in names]

    def _iter_components(self, model):
        """Yield Component dataclasses for every component in the active assembly.

        Uses `IAssemblyDoc.GetComponents(False)` — top-level only, no recursion into
        sub-assemblies. Sub-assembly traversal is deferred to a later batch.
        """
        try:
            comps = model.GetComponents(False)
        except Exception:
            return
        if comps is None:
            return
        for comp in comps:
            if comp is None:
                continue
            try:
                name = _call(comp.Name2) if hasattr(comp, "Name2") else _call(comp.Name)
            except Exception:
                continue
            path = self._component_path(comp)
            # `IComponent2.GetSuppression` returns the explicit state int
            # (swComponentSuppressionState_e: 0=suppressed, 1=lightweight,
            # 2=resolved). Prefer this over `IsSuppressed` because the latter
            # returns True for both suppressed AND lightweight components and
            # `IsLightWeight` is not a member in this binding.
            #
            # SW caveat: setting any component lightweight tends to flip the
            # whole assembly into lightweight load mode, so subsequent reads
            # for OTHER components may return 1 (lightweight) too. That's
            # SW's assembly-level state leaking, not a bug here.
            try:
                state_int = int(_call(comp.GetSuppression))
            except Exception:
                state_int = 2  # default to resolved if unreadable
            state_map = {0: "suppressed", 1: "lightweight", 2: "resolved"}
            comp_state = state_map.get(state_int, "resolved")
            suppressed = state_int == _SW_COMP_STATE_SUPPRESSED
            origin_mm, rotation_rows = self._read_component_pose(comp)
            yield Component(
                name=str(name), path=path, suppressed=suppressed,
                state=comp_state, origin_mm=origin_mm,
                rotation_rows=rotation_rows,
                fixed=self._component_is_fixed(comp),
            )

    def _iter_com_components(self, model):
        """Yield raw IComponent2 dispatches (top-level, no sub-asm recursion)."""
        try:
            comps = model.GetComponents(False)
        except Exception:
            return
        for comp in comps or []:
            if comp is not None:
                yield comp

    @staticmethod
    def _read_component_pose(comp):
        """(origin_mm, rotation_rows) from IComponent2.Transform2, or (None, None).

        ArrayData layout (verified live, SW 2026): 9 row-major rotation
        entries, then translation x/y/z in METERS, then scale + 3 zeros.
        """
        try:
            xf = comp.Transform2
            data = xf.ArrayData
            if callable(data):
                data = data()
        except Exception:
            return None, None
        if data is None or len(data) < 13:
            return None, None
        rotation_rows = [float(v) for v in data[0:9]]
        origin_mm = [float(v) / _M_PER_MM for v in data[9:12]]
        return origin_mm, rotation_rows

    def _component_body(self, com_component):
        """Return a component's IBody2 (LOCAL frame) or None.

        IComponent2.GetBody is a METHOD that pywin32 late binding cannot invoke
        by name — `comp.GetBody()` raises "Member not found" even though
        GetIDsOfNames resolves its DISPID (the same wall as the IEdge/IFace
        family). We go through DISPID + InvokeTypes, resolving the DISPID
        dynamically with the verified-live value as a fallback. Verified live on
        SW 2026: returns the body,
        whose faces + normals then read normally. GetBody2 is not a member here
        and GetModelDoc2 hits the same name-invoke wall, so this is the route.
        """
        return _invoke_dispid(
            com_component, "GetBody", _DISPID_ICOMPONENT2_GET_BODY
        )

    def _face_at_position(self, com_component, position: str):
        """Return (face, diagnosis) — the IFace whose OUTWARD normal points
        along the named axis, or (None, why-not).

        Primary path reads each face's outward unit normal directly via
        IFace2.Normal — host-verified on SW 2026 (returns the sense-correct
        outward normal, e.g. [0, -1, 0] for a -Y "bottom" face; a CURVED face
        reads [0, 0, 0]). This replaces a bounding-box-extent heuristic that
        inferred the normal from the face's thinnest box axis; the direct read
        is robust on featured faces and any body whose face boxes aren't
        cleanly axis-aligned. The old heuristic is kept as a fallback for any
        face whose normal can't be read.

        The diagnosis (second element, None on success) distinguishes an
        unreachable body from a curved/cylindrical body with NO planar face in
        that direction (e.g. a disc flange only has top/bottom — the fix is
        concentric/axis mating, not a different position name) and lists the
        planar positions that DO exist.

        The component body is fetched via _component_body (DISPID + InvokeTypes —
        late binding can't invoke IComponent2.GetBody by name; this was the root
        cause of assembly-mate failures).
        """
        body = self._component_body(com_component)
        if body is None:
            return None, "component body could not be read"
        try:
            faces = body.GetFaces()
        except Exception:
            faces = None
        if not faces:
            return None, "body reports no faces"

        target_axis, target_sign = _FACE_POSITIONS[position]
        axis_idx = {"X": 0, "Y": 1, "Z": 2}[target_axis]

        # One pass: read each face's outward normal (primary) plus its box (for the
        # extreme-face tie-break and the heuristic fallback).
        face_boxes: list = []
        x_min = y_min = z_min = float("inf")
        x_max = y_max = z_max = float("-inf")
        normal_best = None
        normal_best_score = float("-inf")
        curved_count = 0
        available: set = set()  # planar positions that DO exist (diagnosis)
        for f in faces:
            try:
                box = f.GetBox
                if callable(box):
                    box = box()
            except Exception:
                box = None
            if box is not None:
                face_boxes.append((f, box))
                x_min = min(x_min, box[0])
                y_min = min(y_min, box[1])
                z_min = min(z_min, box[2])
                x_max = max(x_max, box[3])
                y_max = max(y_max, box[4])
                z_max = max(z_max, box[5])
            try:
                n = f.Normal
                if callable(n):
                    n = n()
            except Exception:
                n = None
            if not n or len(n) < 3:
                continue
            # Classify for the failure diagnosis: a curved face reads
            # Normal = [0,0,0]; a planar face's dominant axis names the
            # position it WOULD satisfy.
            mags = [abs(float(v)) for v in n[:3]]
            peak = max(mags)
            if peak < 0.9:
                curved_count += 1
            else:
                dom = mags.index(peak)
                available.add(
                    _POSITION_BY_AXIS_SIGN.get(
                        ("XYZ"[dom], 1 if float(n[dom]) > 0 else -1)
                    )
                )
            comp = float(n[axis_idx])
            # Dominant along the target axis AND the correct outward sign.
            if abs(comp) < 0.9 or (comp > 0) != (target_sign > 0):
                continue
            center_along = (box[axis_idx] + box[axis_idx + 3]) / 2.0 if box is not None else 0.0
            score = center_along * target_sign  # extreme face along the +/-axis wins
            if score > normal_best_score:
                normal_best_score = score
                normal_best = f
        if normal_best is not None:
            return normal_best, None

        # Fallback: original bounding-box-extent heuristic (normals unavailable) —
        # the face's thinnest box axis is its normal; sign from the body centroid.
        if not face_boxes:
            return None, self._face_search_diagnosis(available, curved_count)
        cx = (x_min + x_max) / 2
        cy = (y_min + y_max) / 2
        cz = (z_min + z_max) / 2
        best_face = None
        best_score = float("-inf")
        for f, box in face_boxes:
            xmin, ymin, zmin, xmax, ymax, zmax = box
            dx, dy, dz = xmax - xmin, ymax - ymin, zmax - zmin
            if dx <= dy and dx <= dz:
                axis, pos_along = "X", (xmin + xmax) / 2 - cx
            elif dy <= dx and dy <= dz:
                axis, pos_along = "Y", (ymin + ymax) / 2 - cy
            else:
                axis, pos_along = "Z", (zmin + zmax) / 2 - cz
            sign = +1 if pos_along > 0 else -1
            if axis == target_axis and sign == target_sign:
                score = abs(pos_along)
                if score > best_score:
                    best_score = score
                    best_face = f
        if best_face is not None:
            return best_face, None
        return None, self._face_search_diagnosis(available, curved_count)

    @staticmethod
    def _face_search_diagnosis(available: set, curved_count: int) -> str:
        """Explain WHY no face matched: name the planar positions that DO
        exist, and point curved bodies at concentric/axis mating instead of
        leaving the caller guessing position names."""
        avail = sorted(p for p in available if p)
        parts: list[str] = []
        if avail:
            parts.append(f"planar faces available: {', '.join(avail)}")
        else:
            parts.append("the body has no axis-aligned planar faces")
        if curved_count:
            parts.append(
                f"{curved_count} curved face(s) — for cylindrical bodies "
                "use add_concentric_mate or axis/plane mates, not a face "
                "position"
            )
        return "; ".join(parts)

    def _component_path(self, com_component) -> str:
        try:
            return str(_call(com_component.GetPathName) or "")
        except Exception:
            return ""

    @staticmethod
    def _component_is_fixed(com_component) -> bool:
        """Read IComponent2.IsFixed, defaulting to False (None handle,
        unreadable). The ONE copy — verify_assembly_report's floating gate
        keys on this, so every Component construction site must agree."""
        if com_component is None:
            return False
        try:
            return bool(_call(com_component.IsFixed))
        except Exception:
            return False

    def _find_component(self, model, component_name: str):
        """Return the IComponent2 dispatch for a component matching `component_name`,
        or None if no match. Tolerates short / Name2 / Name variants."""
        try:
            comps = model.GetComponents(False)
        except Exception:
            return None
        if comps is None:
            return None
        for comp in comps:
            if comp is None:
                continue
            for accessor in ("Name2", "Name"):
                try:
                    val = _call(getattr(comp, accessor))
                    if str(val) == component_name:
                        return comp
                except Exception:
                    continue
        return None

    def move_component(
        self,
        component_name: str,
        origin_mm: list[float],
        rotation_rows: list[float] | None = None,
    ) -> dict:
        """Set a component's pose via IComponent2.Transform2 (drag-equivalent).

        Implementation notes (verified live, SW 2026, out-of-process COM):
            - IMathUtility.CreateTransform is unreachable on this late
              binding ("Member not found" / write-only property walls), but
              MUTATING an existing IMathTransform works: read Transform2,
              assign its ArrayData, apply. The ArrayData put MUST be an
              explicit VARIANT(VT_ARRAY|VT_R8) — a plain Python list
              "succeeds" but ZEROES the whole transform out-of-process
              (the apptest's silent moved:false).
            - Apply via IComponent2.SetTransformAndSolve2 (callable by
              name; returns True and moves even a FIXED component — it is
              the API-level forced reposition), falling back to the
              Transform2 property put.
            - EditRebuild3 afterwards lets active mates re-solve; the
              post-rebuild pose is the receipt (`moved`) — a fully
              mate-driven component snaps back, and that is REPORTED,
              never assumed away. `fixed` reports IsFixed so the caller
              knows the pose is anchored, not floating.
        """
        if not component_name:
            raise ValueError("component_name must not be empty")
        if not isinstance(origin_mm, (list, tuple)) or len(origin_mm) != 3:
            raise ValueError("origin_mm must be [x, y, z] in mm")
        if rotation_rows is not None and len(rotation_rows) != 9:
            raise ValueError(
                "rotation_rows must have 9 row-major values (3x3) or be None"
            )
        model = self._active_assembly()
        comp = self._find_component(model, component_name)
        if comp is None:
            raise ValueError(
                f"Component {component_name!r} not found in active assembly"
            )
        try:
            xf = comp.Transform2
            data = xf.ArrayData
            if callable(data):
                data = data()
        except Exception as e:
            raise SolidWorksError(
                f"Could not read Transform2 of {component_name!r}: {e}"
            ) from e
        if data is None or len(data) < 16:
            raise SolidWorksError(
                f"Unreadable Transform2.ArrayData for {component_name!r}."
            )
        new_data = list(data)
        if rotation_rows is not None:
            new_data[0:9] = [float(v) for v in rotation_rows]
        new_data[9:12] = [float(v) * _M_PER_MM for v in origin_mm]
        new_data[12] = 1.0  # scale
        try:
            import pythoncom
            from win32com.client import VARIANT

            xf.ArrayData = VARIANT(
                pythoncom.VT_ARRAY | pythoncom.VT_R8,
                [float(v) for v in new_data],
            )
        except Exception as e:
            raise SolidWorksError(
                f"Could not write Transform2.ArrayData of "
                f"{component_name!r}: {e}"
            ) from e
        # The put reports success even when the data did not land (the
        # plain-list form zeroed everything) — verify on the live object.
        check = xf.ArrayData
        if callable(check):
            check = check()
        if check is None or any(
            abs(float(check[9 + i]) - new_data[9 + i]) > 1e-9 for i in range(3)
        ):
            raise SolidWorksError(
                f"Transform2.ArrayData write did not land for "
                f"{component_name!r} (marshalling)."
            )
        try:
            applied = comp.SetTransformAndSolve2(xf)
            if callable(applied):
                applied = applied()
        except Exception:
            applied = None
        if not applied:
            try:
                comp.Transform2 = xf
            except Exception as e:
                raise SolidWorksError(
                    f"Could not set Transform2 of {component_name!r}: {e}"
                ) from e
        try:
            _call(model.EditRebuild3)
        except Exception:
            pass
        after_origin, after_rotation = self._read_component_pose(comp)
        moved = after_origin is not None and all(
            abs(after_origin[i] - float(origin_mm[i])) < 0.01 for i in range(3)
        )
        fixed = self._component_is_fixed(comp)
        return {
            "name": component_name,
            "requested_origin_mm": [float(v) for v in origin_mm],
            "origin_mm": after_origin,
            "rotation_rows": after_rotation,
            "moved": moved,
            "fixed": fixed,
        }

    def _iter_mates(self, model):
        """Yield Mate dataclasses for every mate in the active assembly.

        Empirically: in this SolidWorks build, mate features appear at the
        TOP LEVEL of `FeatureManager.GetFeatures(False)` alongside the
        `MateGroup` parent — not as sub-features of `MateGroup`. The type
        strings are `MateCoincident`, `MateConcentric`, `MateDistance`,
        `MateAngular`, etc. We filter by prefix.
        """
        for com_feat in self._iter_features(model):
            try:
                type_str = _call(com_feat.GetTypeName2)
            except Exception:
                continue
            if not isinstance(type_str, str) or not type_str.startswith("Mate"):
                continue
            if type_str == "MateGroup":
                continue  # the parent folder, not an individual mate
            try:
                name = com_feat.Name
                if callable(name):
                    name = name()
            except Exception:
                continue
            norm = _normalize_mate_type(type_str)
            try:
                is_suppressed = bool(_call(com_feat.IsSuppressed))
            except Exception:
                is_suppressed = False
            components, distance_mm, angle_deg = self._mate_details(
                com_feat, norm
            )
            yield Mate(
                name=str(name),
                type=norm,
                components=components,
                distance_mm=distance_mm,
                angle_deg=angle_deg,
                suppressed=is_suppressed,
            )

    @staticmethod
    def _mate_details(com_feat, norm_type):
        """Best-effort IMate2 introspection for one mate feature.

        Returns (components, distance_mm, angle_deg). The chain
        (GetSpecificFeature2 → IMate2.GetMateEntityCount/MateEntity(i) →
        IMateEntity2.ReferenceComponent → IComponent2.Name2, plus
        DisplayDimension → GetDimension2(0) → SystemValue for distance/angle
        values) is documented early-bound API; under pywin32 late binding any
        leg can fail to marshal, so every read degrades independently to
        ("?", "?") / None rather than breaking mate enumeration.
        ReferenceComponent is legitimately None for assembly-level references
        (top-level planes/axes/origin) — reported as "(assembly)".
        """
        components: tuple[str, str] = ("?", "?")
        distance_mm = None
        angle_deg = None
        try:
            # Newer mate feature types (e.g. MateDistanceDim on SW 2026)
            # hit the pywin32 name-invoke wall on GetSpecificFeature2
            # ("Member not found") — fall back to DISPID 76 (verified live,
            # same as _select_refplane_with_mark).
            try:
                mate2 = _call(com_feat.GetSpecificFeature2)
            except Exception:
                mate2 = _invoke_dispid(com_feat, "GetSpecificFeature2", 76)
            if mate2 is None:
                return components, distance_mm, angle_deg
            names: list[str] = []
            try:
                count = int(_call(mate2.GetMateEntityCount))
            except Exception:
                count = 0
            for i in range(count):
                try:
                    ent = mate2.MateEntity(i)
                    try:
                        comp = _call(ent.ReferenceComponent)
                    except Exception:
                        # IMateEntity2.ReferenceComponent hits the pywin32
                        # name-invoke wall on face-based mates (SW 2026,
                        # MateDistanceDim et al.) — DISPID 6 PROPERTYGET
                        # works (verified live).
                        comp = _invoke_dispid(
                            ent, "ReferenceComponent", 6, flags=2
                        )
                    if comp is None:
                        cn = "(assembly)"
                    else:
                        cn = _call(comp.Name2)
                    if isinstance(cn, str) and cn not in names:
                        names.append(cn)
                except Exception:
                    continue
            if names:
                components = (
                    names[0],
                    names[1] if len(names) > 1 else names[0],
                )
            if norm_type in ("distance", "angle"):
                try:
                    disp_dim = _call(mate2.DisplayDimension)
                    dim = disp_dim.GetDimension2(0) if disp_dim else None
                    if dim is not None:
                        si = float(_call(dim.SystemValue))  # m / rad
                        if norm_type == "distance":
                            distance_mm = si / _M_PER_MM
                        else:
                            angle_deg = math.degrees(si)
                except Exception:
                    pass
        except Exception:
            pass
        return components, distance_mm, angle_deg

    # --- mate creation ---

    def _add_mate(
        self,
        mate_type_int: int,
        mate_type_label: str,
        comp1: str,
        entity1: str,
        comp2: str,
        entity2: str,
        align: str,
        distance_mm: float | None,
        angle_rad: float | None = None,
    ) -> Mate:
        """Select two entities and add a mate of the given type.

        Implementation note: pywin32 late binding cannot marshall
        `IModelDocExtension.SelectByID2`'s `Callout` parameter (VT_DISPATCH) —
        every form of null causes "Type mismatch" or "Parameter not optional".
        We bypass that by calling `_oleobj_.InvokeTypes` directly with the
        typelib-supplied DISPID and argTypes, which makes pywin32 marshall
        each parameter to its declared VARIANT type. Same pattern works for
        `IAssemblyDoc.AddMate3`'s BYREF errorStatus param.

        The typelib is generated lazily on first call via `gencache.EnsureModule`.
        """
        if align not in ("ALIGNED", "ANTIALIGNED"):
            raise ValueError(
                f"align must be 'ALIGNED' or 'ANTIALIGNED', got {align!r}"
            )
        align_int = (
            _SW_MATE_ALIGN_ALIGNED
            if align == "ALIGNED"
            else _SW_MATE_ALIGN_ANTIALIGNED
        )
        del comp1, comp2  # entity strings already encode component names

        model = self._active_assembly()
        self._ensure_sw_typelib()

        # Step 1: select the two entities via InvokeTypes-bypass.
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        ext = model.Extension
        ok1 = self._select_entity(ext, entity1)
        ok2 = self._select_entity(ext, entity2, append=True)
        if not ok1 or not ok2:
            raise SolidWorksError(
                f"SelectByID2 failed for {entity1!r} or {entity2!r}. "
                "Names follow the SolidWorks UI language: copy them from "
                "get_active_assembly_info, e.g. 'Front Plane@Part-1@Assembly'."
            )

        # Step 2: AddMate3 via InvokeTypes-bypass for the BYREF errorStatus param.
        distance_m = (distance_mm * _M_PER_MM) if distance_mm is not None else 0.0
        angle_r = angle_rad if angle_rad is not None else 0.0
        try:
            result = model._oleobj_.InvokeTypes(
                _DISPID_ADD_MATE3, 1, 1, _ADD_MATE3_RET, _ADD_MATE3_ARGS,
                mate_type_int,
                align_int,
                False,                      # Flip
                distance_m, distance_m, distance_m,
                1.0, 1.0,                   # GearRatio numerator/denominator
                angle_r, angle_r, angle_r,  # Angle, upper, lower
                False,                      # ForPositioningOnly
                0,                          # ErrorStatus byref placeholder
            )
        except Exception as e:
            raise SolidWorksError(
                f"Could not create the {mate_type_label} mate: {e}"
            ) from e

        # AddMate3 returns (IMate2, errorStatus) when the BYREF OUT param fires.
        if isinstance(result, tuple):
            mate_obj = result[0]
            err_status = result[1] if len(result) > 1 else 0
        else:
            mate_obj = result
            err_status = 0
        if mate_obj is None:
            raise SolidWorksError(
                f"Could not create mate (errorStatus={err_status}). The two "
                f"selected entities ({entity1!r}, {entity2!r}) may not be "
                f"geometrically valid for a {mate_type_label} mate."
            )

        # AddMate3 returns IMate2, but its Name property doesn't expose the
        # mate-feature name in this binding. The reliable read is the last
        # Mate-typed feature in the FeatureManager tree (which is the one we
        # just created since AddMate3 is synchronous).
        mate_name = mate_type_label
        try:
            mates_after = list(self._iter_mates(model))
            if mates_after:
                mate_name = mates_after[-1].name
        except Exception:
            pass

        angle_deg_out = (
            math.degrees(angle_rad) if angle_rad is not None else None
        )
        return Mate(
            name=mate_name,
            type=mate_type_label,
            components=(entity1, entity2),
            distance_mm=distance_mm,
            angle_deg=angle_deg_out,
        )

    # --- typelib + InvokeTypes helpers ---

    @classmethod
    def _ensure_sw_typelib(cls) -> None:
        """Generate the SolidWorks typelib once per process (gencache caches to disk).

        Only needed by the InvokeTypes-bypass path. No-op if already generated.
        """
        if getattr(cls, "_sw_typelib_loaded", False):
            return
        try:
            from win32com.client import gencache
            lcid, major, minor = _SW_TYPELIB_VERSION
            gencache.EnsureModule(_SW_TYPELIB_GUID, lcid, major, minor)
        except Exception as e:
            raise SolidWorksError(
                f"Failed to generate SolidWorks typelib (GUID {_SW_TYPELIB_GUID}, "
                f"version {_SW_TYPELIB_VERSION}): {e}. The InvokeTypes bypass "
                "needs the typelib for DISPID/argTypes lookup."
            ) from e
        cls._sw_typelib_loaded = True

    def _select_entity(self, ext, name: str, append: bool = False) -> bool:
        """Select a mate entity by name: the type its name suggests first, then the
        others, as the name may be in any language."""
        hint = _entity_type_hint(name)
        types = [hint] + [t for t in ("FACE", "EDGE", "PLANE", "AXIS", "VERTEX") if t != hint]
        return any(self._select_by_id2(ext, name, t, mark=1, append=append) for t in types)

    def _select_by_id2(
        self,
        ext,
        name: str,
        sw_type: str,
        mark: int = 1,
        append: bool = False,
        x: float = 0.0,
        y: float = 0.0,
        z: float = 0.0,
    ) -> bool:
        """SelectByID2 via InvokeTypes-bypass (late binding can't marshall Callout).

        Two selection modes:
          - **Name-based** (the default for face/edge/plane picks): pass a
            non-empty `name` like ``"Face<1>@bracket-1@assy"``. SW resolves
            by name and IGNORES x/y/z.
          - **Coordinate-based** (required for sketch segments before they
            have a stable name): pass ``name=""`` and supply x/y/z in meters
            for a point that lies ON the entity. SW picks the closest match.
        """
        try:
            return bool(ext._oleobj_.InvokeTypes(
                _DISPID_SELECT_BY_ID2, 0, 1, _SELECT_BY_ID2_RET, _SELECT_BY_ID2_ARGS,
                name, sw_type,
                float(x), float(y), float(z),
                append, mark, None, 0,
            ))
        except Exception as e:
            raise SolidWorksError(
                f"SelectByID2 InvokeTypes failed for {name!r}: {e}"
            ) from e

    def _select_sketch_segments_nearest(self, model, points_mm, mark=0) -> bool:
        """Select the active sketch's segment NEAREST each (x_mm, y_mm[, z_mm])
        point, via ISketchSegment.Select4 + an ISelectData carrying the Mark.

        Two earlier approaches failed on this binding (SW 2026, dynamic
        late-binding CDispatch — verified live with tools/com_probe*.py):
          - coordinate ``SelectByID2(name="", "SKETCHSEGMENT", x, y, z)`` is
            unreliable (works on lines only when the point is EXACTLY on the
            segment; fails on arcs);
          - ``ISketchSegment.GetClosestPointOn`` does not exist, and no-arg COM
            methods auto-invoke only WITHOUT parens here.
        So: read the segment list with ``_call`` (no parens), compute the
        nearest BOUNDED segment to each point in Python from the segment's own
        geometry, then select that segment OBJECT directly with
        ``Select4(append, sel_data)``. Select4 needs a REAL ISelectData (passing
        ``None`` type-mismatches), so we always hand it ``_make_select_data``.

        - ``points_mm``: list of ``[x_mm, y_mm]`` or ``[x_mm, y_mm, z_mm]``.
        - ``mark``: applied to every pick (0 for relations/dimensions, 1 for the
          two lines of a chamfer/fillet). Append accumulates across points so
          multi-entity selections (chamfer, coincident relation) co-exist.

        Returns True iff every point resolved to a segment AND selected.
        """
        try:
            sketch = model.SketchManager.ActiveSketch
        except Exception:
            return False
        if sketch is None:
            return False
        try:
            raw_segs = _call(sketch.GetSketchSegments)
        except Exception:
            return False
        segs = [s for s in (raw_segs or []) if s is not None]
        if not segs:
            return False

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        for i, p in enumerate(points_mm):
            px = float(p[0]) * _M_PER_MM
            py = float(p[1]) * _M_PER_MM
            pz = (float(p[2]) if len(p) > 2 else 0.0) * _M_PER_MM
            best_seg = None
            best_d2 = None
            for seg in segs:
                d2 = self._sketch_segment_distance2(seg, px, py, pz)
                if d2 is None:
                    continue
                if best_d2 is None or d2 < best_d2:
                    best_d2 = d2
                    best_seg = seg
            if best_seg is None:
                return False
            # Select4 REQUIRES a real ISelectData here (None → "Type mismatch").
            sel_data = self._make_select_data(model, mark)
            if sel_data is None:
                return False
            try:
                ok = best_seg.Select4(i > 0, sel_data)
                if callable(ok):
                    ok = ok()
            except Exception:
                return False
            if not ok:
                return False
        return True

    @staticmethod
    def _sketch_segment_distance2(seg, px, py, pz):
        """Squared distance (m^2) from (px,py,pz) to the BOUNDED sketch segment,
        or None if its geometry can't be read. Lines: exact endpoint-clamped
        projection. Arcs/circles: min of the circle-projection distance and the
        endpoint distances (good enough to pick the nearest segment for a
        point-on-segment pick; selection itself is segment-object based, so the
        ranking only has to be right, not exact). All coords in meters — for a
        front-plane sketch the segment-point coords match the model frame."""
        def _xyz(pt):
            # `pt` is already `seg.GetStartPoint2`/etc.: under dynamic late
            # binding the no-arg method auto-invoked on attribute access and
            # `pt` IS the ISketchPoint. _call must NOT be used here — a COM
            # object is itself callable, so _call would wrongly re-invoke it.
            # Only resolve the early-binding case (a bound method has no `.X`).
            if not hasattr(pt, "X") and callable(pt):
                pt = pt()
            return (float(pt.X), float(pt.Y), float(pt.Z))

        # Arc/circle? — only arcs expose GetCenterPoint2/GetRadius; on a line
        # the attribute access raises and we fall through to the line branch.
        try:
            cx, cy, cz = _xyz(seg.GetCenterPoint2)
            r = float(_call(seg.GetRadius))
            cand = []
            rho = math.hypot(px - cx, py - cy)
            if rho > 1e-12:
                cand.append((rho - r) ** 2 + (pz - cz) ** 2)
            for g in (seg.GetStartPoint2, seg.GetEndPoint2):
                try:
                    ex, ey, ez = _xyz(g)
                    cand.append((px - ex) ** 2 + (py - ey) ** 2 + (pz - ez) ** 2)
                except Exception:
                    pass
            return min(cand) if cand else None
        except Exception:
            pass

        # Line: clamp the projection of P onto segment [A, B].
        try:
            ax, ay, az = _xyz(seg.GetStartPoint2)
            bx, by, bz = _xyz(seg.GetEndPoint2)
        except Exception:
            return None
        vx, vy, vz = bx - ax, by - ay, bz - az
        vv = vx * vx + vy * vy + vz * vz
        if vv == 0.0:
            return (px - ax) ** 2 + (py - ay) ** 2 + (pz - az) ** 2
        t = ((px - ax) * vx + (py - ay) * vy + (pz - az) * vz) / vv
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        qx, qy, qz = ax + t * vx, ay + t * vy, az + t * vz
        return (px - qx) ** 2 + (py - qy) ** 2 + (pz - qz) ** 2


# Maps SW's mate-feature type strings to the snake_case strings the Mock uses.
_MATE_TYPE_MAP = {
    "MateConcentric": "concentric",
    "MateCoincident": "coincident",
    "MateDistance": "distance",
    "MateDistanceDim": "distance",      # SW reports distance mates with this name
    "MatePlanarAngleDim": "angle",      # SW's feature name for an angle mate
    "MateAngular": "angle",             # older/variant angle-mate feature name
}


def _normalize_mate_type(type_str: str) -> str:
    return _MATE_TYPE_MAP.get(type_str, type_str.lower().replace("mate", ""))


def _entity_type_hint(entity_name: str) -> str:
    """Infer the SelectByID2 'Type' string from the entity name.

    SolidWorks names typically look like 'Face@component@assembly'. The first
    token before '@' tells us what kind of entity it is. Default to FACE: the
    names of a SolidWorks in another language fall there too, so callers try the
    other types when the hint does not select (see _select_entity).
    """
    head = entity_name.split("@", 1)[0].lower()
    if head.startswith("face"):
        return "FACE"
    if head.startswith("edge"):
        return "EDGE"
    if head.startswith("vertex"):
        return "VERTEX"
    # PLANE: the default planes, or a ref-plane by its "plane" prefix.
    if (head.startswith("plane")
            or head in ("front plane", "top plane", "right plane")):
        return "PLANE"
    if head.startswith("axis"):
        return "AXIS"
    return "FACE"
