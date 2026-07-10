"""SolidWorks client interface and implementations.

The Protocol defines what every SolidWorks client (mock or real-COM) must support.
`MockSolidWorksClient` is the in-memory fake used for non-Windows dev and tests.
`WinComSolidWorksClient` (Windows-only) drives a running SolidWorks instance via
pywin32 COM. The Protocol gives us a clean swap point in `server.py`.
"""

import math
import os
import tempfile
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Protocol


class SolidWorksError(Exception):
    """Raised when a SolidWorks operation fails for a reason other than bad input."""


class SolidWorksConnectionError(SolidWorksError):
    """Raised when we cannot attach to a running SolidWorks instance."""


def _bilingual(es: str, en: str) -> str:
    """Format a bilingual error: ``"<Spanish>\\n[en: <English>]"``.

    The product is Spanish-language by mandate (CLAUDE.md), but pre-product
    debugging happens in English. Pattern: Spanish lead first, dynamic detail
    (`{e}`, `{title}`, `{path}`, …) appended to the Spanish lead with a `: `
    separator BEFORE calling this helper, and the English fallback on a new
    line that does NOT repeat the dynamic detail.

    Convention: never use raw COM verb names (Save3, FeatureCut4, AddMate3,
    AddComponent5, AddConfiguration2, CreateCornerRectangle, CreateLine,
    CreateCircleByRadius, CreateSketchSlot, InsertSketch) in the visible
    message — substitute SW-UI-equivalents (guardar/save, cortar/cut, crear
    mate/create mate, insertar componente/insert component, crear
    configuración/create configuration, iniciar croquis/start sketch).
    """
    return f"{es}\n[en: {en}]"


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
    "Undo deshace el ÚLTIMO paso de SolidWorks, que puede no ser tu "
    "última herramienta MCP (una herramienta = varios pasos SW, o "
    "ninguno). No recupera un documento cerrado. [en: undo reverses "
    "the LAST SolidWorks step — not necessarily your last MCP tool "
    "call; it cannot recover a closed document.]"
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

# swAddComponentConfigOptions_e — verified empirically against SW Spanish 2024:
# 0 = use the source document's currently-selected configuration. (1 silently
# fails for AddComponent5 in this binding.)
_SW_ADD_COMP_CURRENT_CONFIG = 0

# Unit conversion: SW COM length parameters are stored in meters; the Protocol
# is mm. Conversion is contained inside this module so every layer above the
# Protocol stays mm-native.
_M_PER_MM = 0.001

# swStandardViews_e — verified empirically against SW 2026 ES.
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
# repeated runs on SW 2026 ES). 4 views ≈ 4s — acceptable for a
# verification step that prevents unwinding ten wrong feature calls.
# MCP_CAD_VIEW_SETTLE_SEC overrides (slower machine still aliasing →
# raise it; fast machine → lower it ONLY if every requested view still
# comes out distinct — an aliased view corrupts the perception loop).
def _view_settle_sec() -> float:
    raw = os.environ.get("MCP_CAD_VIEW_SETTLE_SEC", "").strip()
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
                f"Vista desconocida: {v!r}. Válidas: "
                f"{sorted(_VIEW_ID_MAP)}.\n"
                f"[en: unknown view {v!r}; valid: "
                f"{sorted(_VIEW_ID_MAP)}.]"
            )
    return resolved


_SECTION_PLANES = {
    "front": "front", "alzado": "front",
    "top": "top", "planta": "top",
    "right": "right", "vista lateral": "right",
}


def _validate_section_spec(section: dict | None) -> tuple[str, float] | None:
    """Validate a capture_views `section` spec → (plane, offset_mm) or None.

    section = {"plane": front|top|right (or Spanish UI name), "offset_mm": float}.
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
            "section.plane must be front/top/right (or Alzado/Planta/Vista "
            f"lateral); got {plane_raw!r}"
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
    tempfile.gettempdir(), f"mcp_cad_views_{os.getpid()}"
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

# Cap on the long edge (px) of every capture_views PNG. SW's SaveAs writes
# the full viewport (often ~1900px wide ≈ ~2.5k vision tokens per view); the
# Claude API only auto-resizes past 1568px, so uncapped renders pay 2-4x the
# tokens that verification eyeballing actually needs. MCP_CAD_VIEW_MAX_PX
# overrides; <= 0 disables the cap entirely.
_VIEW_MAX_PX_DEFAULT = 1100


def _view_max_px() -> int:
    raw = os.environ.get("MCP_CAD_VIEW_MAX_PX", "").strip()
    try:
        return int(raw) if raw else _VIEW_MAX_PX_DEFAULT
    except ValueError:
        return _VIEW_MAX_PX_DEFAULT


def _downscale_png_inplace(path: str, max_px: int) -> None:
    """Cap ``path``'s long edge at ``max_px`` pixels, in place (best-effort).

    Uses Pillow (a permissive-licensed dependency for capture-view PNG
    downscaling). Best-effort by design: an oversized render is still a valid
    render, so any failure (Pillow missing, malformed PNG) silently keeps the
    original file.
    """
    if max_px <= 0:
        return
    try:
        from PIL import Image

        with Image.open(path) as im:
            long_edge = max(im.width, im.height)
            if long_edge <= max_px:
                return
            scale = max_px / long_edge
            new_size = (
                max(1, round(im.width * scale)),
                max(1, round(im.height * scale)),
            )
            im.resize(new_size).save(path)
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
    # type. Verified empirically against SW 2026 ES via diag_typenames.py.
    # PR #10 documented the missing "ICE" entry as a known follow-up;
    # this is the fix.
    "ICE": "cut_extrude",
    "Cut-Extrude": "cut_extrude",
    "Chamfer": "chamfer",
    "Revolution": "boss_revolve",
    "CutRevolve": "cut_revolve",
    "Shell": "shell",
    "HoleWzd": "hole_wizard",
    "Sweep": "boss_sweep",         # provisional — verify GetTypeName2 live
    "CutSweep": "cut_sweep",       # provisional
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
    "CutRevolve": ["D1"],           # angle
    "Shell": ["D1"],                # wall thickness
    "HoleWzd": ["D1", "D2"],        # diameter, depth (both length, not angle)
    "Sweep": [],                    # sweeps don't have parametric dims —
                                    # geometry is fully driven by the
                                    # profile + path sketches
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
                            # the user-facing "Hasta el siguiente" UI option
                            # maps to swEndCondUpToNext (=11), not this value.
_SW_END_COND_UPTO_VERTEX = 3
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
_SW_END_COND_UP_TO_NEXT = 11      # the user-facing "Hasta el siguiente" UI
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
# Verified empirically against SW Spanish 2024: Mark=8 is what FeatureCut4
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
# Constraint1 argument. Verified live against SW Spanish 2024 by sweeping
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
# live against SW Spanish 2024: InsertAxis2 lives on IModelDoc2, not
# IFeatureManager). Type=1 with one or two pre-selected references creates
# the axis. Empirically Type=1 with two planes selected creates the axis at
# their intersection (the "two-plane intersection" case in the SW UI).
# Returns Boolean (success), not IFeature — the new axis is appended to the
# feature tree and must be located by enumeration after the call.
_SW_REF_AXIS_TYPE_ONE_OBJECT = 1

# swFeatureNameID_e — used by IFeatureManager.CreateDefinition. Verified
# empirically on SW Spanish 2024 by enumerating valid input integers and
# probing the resulting feature-data object's properties.
_SW_FM_CIR_PATTERN = 5    # has Spacing/TotalInstances/EqualSpacing
_SW_FM_L_PATTERN = 6      # has D1Spacing/D1TotalInstances

# IEdge / ICurve / IVertex DISPIDs — verified empirically on SW Spanish 2024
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
# builds. Verified live on SW 2026 ES (dispid=2): a Ø30 edge returns R=0.015.
# Sentinel states: None = not yet probed, -1 = unreachable on this binding
# (degrade — circle center/radius stay None, callers fall back to edge_indices).
_DISPID_ICURVE_CIRCLE_PARAMS: int | None = None

# IFace2 / ISurface DISPIDs — same wall as the IEdge family. Late binding
# raises "Member not found" on every method-style call (e.g.
# `face.GetSurface`, `surf.IsPlane`); DISPID + InvokeTypes works. Probed
# empirically on SW Spanish 2024 via _oleobj_.GetIDsOfNames against a
# block face. Used by list_faces for the face-type / normal / area
# fallback that Lote 2b couldn't reach.
_DISPID_IFACE_GET_SURFACE = 3
_DISPID_IFACE_NORMAL = 1     # property-get (DISPATCH_PROPERTYGET = 2)
_DISPID_IFACE_GET_AREA = 54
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

# IComponent2.GetBody — DISPID 6 (verified live, SW 2026 ES via GetIDsOfNames).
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
# needed for autoparts v1 (45° distance-angle covers ~99% of cases).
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
# Temp\gen_py\3.14\4687F359-...x0x34x0.py. NOTE: autoparts-research had
# wrong values for Tap/PipeTap; the typelib is authoritative.
_SW_WZD_COUNTERBORE = 0
_SW_WZD_COUNTERSINK = 1
_SW_WZD_HOLE = 2          # plain drilled / clearance — DOES NOT WORK via API
                          # on SW 2026 ES install (verified empirically against
                          # all FTI 0..250). Use add_bolt_circle / extrude_cut
                          # instead for clearance through-holes.
_SW_WZD_PIPE_TAP = 3
_SW_WZD_TAP = 4           # tapped (threaded) hole — verified live with FTI=147
_SW_WZD_LEGACY = 5

# swWzdHoleStandards_e — verified from the typelib.
_SW_STANDARD_ANSI_INCH = 0
_SW_STANDARD_ANSI_METRIC = 1
_SW_STANDARD_DIN = 4
_SW_STANDARD_ISO = 8

# swWzdHoleStandardFastenerTypes_e — ISO Metric subset, from typelib.
# Empirically verified: TAP works with 147, COUNTERBORE works with 139.
# Other FTI values may work for other hole types; this is the v1 subset.
_SW_FTI_ISO_TAPPED_HOLE = 147
_SW_FTI_ISO_SOCKET_HEAD_CAP = 139  # for counterbore: socket-head cap screw

# Junior-friendly hole_type → (GenericHoleType, FastenerTypeIndex).
_HOLE_TYPE_TO_SW = {
    "tap":         (_SW_WZD_TAP,        _SW_FTI_ISO_TAPPED_HOLE),
    "counterbore": (_SW_WZD_COUNTERBORE, _SW_FTI_ISO_SOCKET_HEAD_CAP),
}
_VALID_HOLE_TYPES = tuple(_HOLE_TYPE_TO_SW.keys())

# ISO Metric fastener sizes supported by hole_wizard. SSize string passed
# verbatim to HoleWizard5; SW Toolbox database resolves dimensions.
_HOLE_WIZARD_SIZES_TAP = ("M5", "M6", "M8", "M10", "M12")
_HOLE_WIZARD_SIZES_COUNTERBORE = ("M5", "M6", "M8", "M10")

# ISO Metric bore-diameter lookup, indexed by (hole_type, size).
# Single source of truth for both the hole_wizard mock (which fills in
# synthetic dimensions when IWizardHoleFeatureData2 is unreachable in
# late binding) and the add_drill_pattern composite (which uses these
# to compute the circle radius before extrude_cut, since SW Toolbox
# lookups don't fire on raw cuts).
# Sources: ISO 2306 (tap drills, coarse pitch), ISO 273 (clearance
# medium fit). The "counterbore" entries duplicate clearance values
# because a counterbore's through-bore IS a clearance hole for the
# same screw size — kept as separate keys for explicit lookup.
_ISO_HOLE_BORE_MM = {
    # Tap drills (ISO 2306)
    ("tap", "M5"): 4.2, ("tap", "M6"): 5.0, ("tap", "M8"): 6.8,
    ("tap", "M10"): 8.5, ("tap", "M12"): 10.2,
    # Clearance (ISO 273 medium fit)
    ("clearance", "M5"): 5.5, ("clearance", "M6"): 6.6,
    ("clearance", "M8"): 9.0, ("clearance", "M10"): 11.0,
    ("clearance", "M12"): 13.5,
    # Counterbore through-bore = clearance for the same size
    ("counterbore", "M5"): 5.5, ("counterbore", "M6"): 6.6,
    ("counterbore", "M8"): 9.0, ("counterbore", "M10"): 11.0,
}
# Backward-compat alias — kept so existing hole_wizard mock code works
# without a same-PR rename. New code should use _ISO_HOLE_BORE_MM.
_MOCK_HOLE_DIAMETER_MM = _ISO_HOLE_BORE_MM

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

# Spanish-locale default reference plane names (Pieza1's locale).
# These map to standard SW UI names: Alzado=Front, Planta=Top, Vista lateral=Right.
_REFERENCE_PLANES_ES = {
    "front": "Alzado",
    "top":   "Planta",
    "right": "Vista lateral",
}
_VALID_PLANE_NAMES = tuple(_REFERENCE_PLANES_ES.keys()) + tuple(_REFERENCE_PLANES_ES.values())

# Cross-locale synonyms per canonical plane key. Plane names are stored in the
# DOCUMENT (not the install), so a Spanish SW routinely opens parts that carry
# "Front Plane"/"Top Plane"/"Right Plane" (imported files, English templates).
# Selection helpers walk these candidates in order; first selectable name wins.
_PLANE_SYNONYMS = {
    "front": ("Alzado", "Front Plane", "Front"),
    "top":   ("Planta", "Top Plane", "Top"),
    "right": ("Vista lateral", "Right Plane", "Right"),
}


def _plane_name_candidates(name: str) -> list[str]:
    """Ordered selection candidates for a plane name: locale synonyms when the
    name maps to a canonical front/top/right key, then the raw name itself
    (covers user-named planes like "Plano1" and per-document stored names)."""
    key = (name or "").strip().lower()
    if key in ("alzado", "front plane"):
        key = "front"
    elif key in ("planta", "top plane"):
        key = "top"
    elif key in ("vista lateral", "right plane"):
        key = "right"
    candidates = list(_PLANE_SYNONYMS.get(key, ()))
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
# restore), NOT IFeatureManager.EditRollback. Live probing on SW 2026 ES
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


def _call(maybe_method):
    """Invoke a no-arg COM method, or return its already-evaluated value.

    pywin32's late binding (which we have to use because SolidWorks' top-level
    Application object can't automate makepy) exposes no-arg COM methods as
    properties: `obj.GetTitle` returns the string directly. Under early
    binding, the same access returns a method. This helper accepts either form
    so call sites stay readable: `_call(model.GetTitle)`.
    """
    return maybe_method() if callable(maybe_method) else maybe_method


# HRESULTs that mean "the SolidWorks COM channel is dead" — the process was
# killed, crashed, or the RPC channel was torn down. When we see one of these
# the cached `self._sw` handle is stale and must be dropped + reacquired via a
# fresh GetActiveObject. Distinct from ordinary API failures (a feature call
# returning None, a bad selection): those are NOT retried, only a dead channel
# is. Kept permissive on purpose; narrow against live evidence (a kill-test
# logs the exact code SW 2026 ES emits) rather than guessing it away.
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


_VALID_COMPONENT_STATES = ("suppressed", "resolved", "lightweight")

# Maps a face-position string to (axis, sign) in the component's LOCAL frame.
# "top" = +Y normal (standard SW convention with Y up in the Front plane sketch),
# "front" = -Z normal (the original sketch face for an extrusion in +Z direction).
# These conventions assume Pieza-style box geometry; rotated components in the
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


def _validate_ref_plane_addressing(
    offset_from: str | None,
    face_centroid_mm: list[float] | None,
    offset_mm: float,
) -> None:
    """Shared validation for create_reference_plane inputs.

    A reference plane can be addressed two ways:
      1. offset_from: a default plane name ("front"/"top"/"right" or
         Spanish UI alias) — produces a plane parallel to that source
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

    SW convention (verified empirically against live SW 2024 ES):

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
    "create_sketch", "create_sketch_on_face", "edit_sketch", "set_sketch_exact_mode",
    "create_rectangle", "create_circle", "create_line", "create_arc", "create_slot",
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
    "create_reference_plane", "create_reference_axis",
    "extrude_sketch", "extrude_cut", "revolve_sketch", "revolve_cut",
    "sweep_sketch", "sweep_cut", "shell_part", "fillet", "chamfer", "hole_wizard",
    "linear_pattern", "circular_pattern", "mirror_feature",
})
_BATCH_READONLY_OPS = frozenset({
    "get_bounding_box", "get_mass_properties", "get_active_part_info",
    "list_edges", "list_faces",
})
_BATCH_ALLOWED_OPS = _BATCH_MUTATING_OPS | _BATCH_READONLY_OPS
_BATCH_FORBIDDEN = frozenset({"execute_batch", "begin_batch", "end_batch"})


def _coerce_batch_ops(ops) -> list[tuple[str, dict]]:
    """Validate an execute_batch op-list and normalise to [(tool, args)].

    Enforces the constrained-surface invariant up front, in Python, BEFORE any
    SolidWorks call: every entry must be a {tool, args} dict, `tool` a non-empty
    string, and never a batch-control tool. The add-in re-checks each tool name
    against its whitelist switch, so this is fail-fast, not the only gate.
    """
    if not isinstance(ops, list):
        raise ValueError("execute_batch: 'ops' must be a list of {tool, args} dicts")
    out: list[tuple[str, dict]] = []
    for i, op in enumerate(ops):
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
        out.append((tool, args))
    return out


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
# stays inside the constrained tool surface (CLAUDE.md #2). It resolves as a pure
# transform over the list_edges descriptors, so the same logic serves the mock,
# the COM driver, and the add-in path.
_SELECTOR_GEOMS = frozenset({"any", "circle", "line", "arc", "other"})
_SELECTOR_AXIS_INDEX = {"x": 0, "y": 1, "z": 2}
_SELECTOR_TOP_KEYS = frozenset({"type", "filter", "sort", "pick", "scope"})
_SELECTOR_FILTER_KEYS = frozenset({
    "geom", "axis", "min_mm", "max_mm", "at_mm", "tol_mm",
    "radius_mm", "radius_tol_mm", "body",
})
_SELECTOR_SORT_KEYS = frozenset({"axis", "dir"})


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
        "axis": "x"|"y"|"z",                          # position axis for the next 3
        "at_mm": float, "tol_mm": float,              # position == at_mm ± tol (default 0.5)
        "min_mm": float, "max_mm": float,             # OR position within [min,max]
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

    def _passes(edge: dict) -> bool:
        etype = str(edge.get("type", "other")).lower()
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
    (selects among existing faces, never creates geometry — CLAUDE.md #2).

    selector = {
      "type": "face",
      "filter": {
        "geom": "planar"|"cylindrical"|"conical"|"spherical"|"other"|"any",
        "body": "<name>",
        "normal_axis": "+x"|"-x"|"+y"|"-y"|"+z"|"-z",   # planar: normal points along
        "axis": "x"|"y"|"z", "at_mm"/"tol_mm" or "min_mm"/"max_mm",  # centroid pos
        "min_area_mm2": float, "max_area_mm2": float,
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
    na_idx = na_sign = None
    if flt.get("normal_axis") is not None:
        na = _NORMAL_AXES.get(str(flt["normal_axis"]).lower())
        if na is None:
            raise ValueError("selector.filter.normal_axis must be +x/-x/+y/-y/+z/-z")
        na_idx, na_sign = na

    def _passes(face: dict) -> bool:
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


class SolidWorksClient(Protocol):
    """What every SolidWorks client (mock or real-COM) must implement."""

    # --- Stage 2: parts ---

    def get_active_part_info(self) -> PartInfo: ...

    def modify_dimension(
        self, feature_name: str, dimension_name: str, new_value_mm: float
    ) -> Feature: ...

    def list_dimensions(self) -> list[dict]: ...

    # --- Lote 1: assemblies + configurations ---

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

    # --- Lote 2: sketch primitives & extrusion (create new geometry) ---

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
    ) -> dict: ...

    def extrude_sketch(
        self,
        depth_mm: float,
        end_condition: str = "blind",
        reverse_direction: bool = False,
        merge: bool = True,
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
    ) -> Feature: ...

    def fillet(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        radius_mm: float = 0.0,
        tangent_propagation: bool = True,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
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
        hole_type: str,                          # "tap" | "counterbore"
        size: str,                               # "M5" | "M6" | "M8" | "M10" | "M12"
        face_centroid_mm: list[float],           # face from list_faces()
        *,
        end_condition: str = "blind",            # "blind" | "through_all"
        depth_mm: float = 0.0,                   # required for blind
        thread_class: str = "6H",                # ISO 965 — only for tap
    ) -> Feature: ...

    def sweep_sketch(
        self,
        profile_sketch_name: str,                # closed sketch (e.g. "Croquis1")
        path_sketch_name: str,                   # open or closed path (e.g. "Croquis2")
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
        # Lote 2 sketch-mode state. Mock tracks an in-sketch flag and the
        # rectangles drawn in the active sketch so extrude_sketch can
        # materialize them as a Feature on the mock part.
        self._mock_in_sketch_mode = False
        self._mock_active_sketch: str | None = None
        # Sketch-origin tracking (Lote 3 commit 4): "plane" or "face",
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
        # PR #4: opt-in non-extreme face for hole_wizard validation testing.
        # When set to a face-dict (matching list_faces' return shape), the
        # mock appends it to list_faces and hole_wizard's pre-call check
        # will reject any centroid matching this face. Default None = no
        # step face (cube faces only).
        self._mock_step_face: dict | None = None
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
        # Sketch dimensions, keyed by full path "Dn@Croquis1". Each entry is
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
        # (e.g., "Croquis1") and the dim's full path "Dn@Croquis1" lives in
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

    # --- Lote 1: assemblies + configurations ---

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
        # Use the filename stem as the instance basename. Parse with ntpath so
        # Windows-style paths (the live product's native form) split correctly
        # even when the mock runs on POSIX for non-Windows dev/tests.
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
        sketch_name = self._mock_active_sketch or "Croquis1"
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
        sketch_name = self._mock_active_sketch or "Croquis1"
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
        sketch_name = self._mock_active_sketch or "Croquis1"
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
        sketch_name = self._mock_active_sketch or "Croquis1"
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
        pre = len(self._part.features) if getattr(self, "_part", None) is not None else 0
        results: list[dict] = []
        for i, (tool, args) in enumerate(parsed):
            fn = getattr(self, tool, None)
            if not callable(fn):
                return self._batch_failure(
                    i, tool, pre, results, "ValueError",
                    f"herramienta desconocida en el batch: {tool}",
                    f"unknown tool in batch: {tool}")
            try:
                r = fn(**args)
            except (ValueError, SolidWorksError) as e:
                return self._batch_failure(
                    i, tool, pre, results, type(e).__name__, str(e), str(e))
            results.append({"index": i, "tool": tool, "result": _batch_jsonify(r)})
        return {"ok": True, "count": len(results), "results": results, "rebuilt": False}

    def _batch_failure(self, idx, tool, pre, results, etype, es, en) -> dict:
        rolled = False
        part = getattr(self, "_part", None)
        if part is not None:
            try:
                del part.features[pre:]
                rolled = True
            except Exception:  # noqa: BLE001
                rolled = False
        return {
            "ok": False,
            "failed_index": idx,
            "failed_tool": tool,
            "error": {"type": etype, "es": es, "en": en},
            "rolled_back": rolled,
            "applied_before_failure": results,
            "rebuilt": False,
        }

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
        self._mock_saved_path = path
        self._part.is_modified = False
        self._assembly.is_modified = False
        return {
            "name": self._part.name,
            "path": path,
            "saved": True,
            "errors": 0,
            "warnings": 0,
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
        else:
            raise SolidWorksError(
                _bilingual(
                    f"Extensión no soportada en {path!r}. Usa "
                    ".SLDPRT, .SLDASM o .SLDDRW.",
                    "Unsupported extension. Use .SLDPRT, .SLDASM, "
                    "or .SLDDRW.",
                )
            )
        # Derive a display title from the path's stem.
        leaf = path.replace("\\", "/").rsplit("/", 1)[-1]
        stem = leaf.rsplit(".", 1)[0] or "Pieza1"
        # Reset state to a "doc-just-opened" snapshot. The Mock tracks
        # one part at a time, so opening a doc replaces what's there —
        # parallel to SW activating the newly opened doc.
        self._part = PartInfo(
            name=stem, is_modified=False, features=[], bodies=[]
        )
        self._mock_in_sketch_mode = False
        self._mock_active_sketch = None
        self._mock_sketch_origin = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        self._mock_material = None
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

    def close_active_document(self, force: bool = False) -> dict:
        # Close the active part (mirrors WinCom semantics). Mock has both
        # a part and an assembly; we close the part as the "active" doc
        # since that's what every other mock method primarily operates on.
        name = self._part.name
        was_modified = bool(self._part.is_modified)
        if was_modified and not force:
            raise SolidWorksError(
                _bilingual(
                    f"El documento {name!r} tiene cambios sin guardar. "
                    "Llama save_active_document primero o pasa force=True "
                    "para descartar.",
                    f"Active document {name!r} has unsaved changes. Call "
                    "save_active_document first or pass force=True to discard.",
                )
            )
        # Reset to a "no active doc" representation — mirrors SW state
        # after CloseDoc: no active document until new_part / open. The
        # reset block mirrors new_part's exactly so the post-close state
        # is identical to a fresh-no-doc Mock.
        self._part = PartInfo(
            name="", is_modified=False, features=[], bodies=[]
        )
        self._mock_in_sketch_mode = False
        self._mock_active_sketch = None
        self._mock_sketch_origin = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        self._mock_material = None
        self._mock_saved_path = ""
        return {"closed": True, "name": name, "was_modified": was_modified}

    # --- Document lifecycle: create new docs, undo ---

    def new_part(self) -> dict:
        # Reset to a fresh, empty part — mirrors SW NewDocument(part
        # template): no features, no bodies, never saved. Sketch-mode
        # and material state are cleared so a stale sketch can't bleed
        # into the new document.
        self._part = PartInfo(
            name="Pieza1", is_modified=False, features=[], bodies=[]
        )
        self._mock_in_sketch_mode = False
        self._mock_active_sketch = None
        self._mock_sketch_origin = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        self._mock_material = None
        self._mock_saved_path = ""
        # Document-scoped registries: sketch dims/chamfers/fillets/relations
        # and the equation table belong to the document, not the session —
        # without this reset, list_dimensions on a fresh part reports the
        # previous document's sketch dimensions.
        self._mock_sketch_dimensions = {}
        self._mock_sketch_dim_counters = {}
        self._mock_sketch_chamfers = []
        self._mock_sketch_fillets = []
        self._mock_sketch_relations = []
        self._mock_global_variables = {}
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
            self._part.features.pop()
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

    # --- Lote 2: sketch primitives & extrusion ---

    def create_sketch(self, plane_name: str) -> dict:
        # Accept the 3 default planes (English or Spanish aliases) AND any
        # user-created reference plane name produced by create_reference_plane
        # in this mock session. The strict default-only check used to live
        # here, but it locked out the reference-plane-then-sketch workflow.
        is_default = (
            plane_name.lower() in _VALID_PLANE_NAMES
            or plane_name in _VALID_PLANE_NAMES
        )
        is_known_ref = plane_name in self._mock_reference_planes
        if not is_default and not is_known_ref:
            raise ValueError(
                f"plane_name must be one of {_VALID_PLANE_NAMES} or a name "
                f"returned by a prior create_reference_plane call; "
                f"got {plane_name!r}"
            )
        if self._mock_in_sketch_mode:
            raise SolidWorksError(
                "A sketch is already active. Finish it via extrude_sketch "
                "(or call create_sketch only after the previous one is consumed)."
            )
        self._mock_in_sketch_mode = True
        self._mock_sketch_origin = "plane"
        self._mock_sketch_counter += 1
        sketch_name = f"Croquis{self._mock_sketch_counter}"
        self._mock_active_sketch = sketch_name
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        return {"name": sketch_name, "plane": plane_name}

    def edit_sketch(self, sketch_name: str) -> dict:
        # Accept any Croquis{n} produced this session (1 <= n <= counter).
        valid = False
        if sketch_name.startswith("Croquis"):
            try:
                idx = int(sketch_name[len("Croquis"):])
                valid = 1 <= idx <= self._mock_sketch_counter
            except ValueError:
                valid = False
        if not valid:
            raise ValueError(
                f"Unknown sketch {sketch_name!r}; no such sketch was created "
                f"this session."
            )
        if (
            self._mock_in_sketch_mode
            and self._mock_active_sketch != sketch_name
        ):
            raise SolidWorksError(
                "A different sketch is already active. Finish it first "
                "(extrude_sketch) before editing another."
            )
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
        if direction not in ("ccw", "cw"):
            raise ValueError(
                f"direction must be 'ccw' or 'cw'; got {direction!r}"
            )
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
    ) -> dict:
        _validate_ref_plane_addressing(
            offset_from, face_centroid_mm, offset_mm
        )
        if offset_from is not None:
            # Mirror the live behavior: locale keywords resolve through the
            # synonym table; any other non-empty string is accepted verbatim
            # (plane names are per-document — e.g. "Top Plane", "Plano1").
            candidates = _plane_name_candidates(offset_from)
            if not candidates:
                raise ValueError(
                    f"offset_from must be a plane name (e.g. "
                    f"{sorted(_VALID_PLANE_NAMES)} or a document plane name); "
                    f"got {offset_from!r}"
                )
            parent = candidates[0]
        else:
            # Validate centroid against synthesized faces. Mock tolerates
            # any centroid that matches one returned by list_faces (within
            # 0.01 mm).
            target = (
                float(face_centroid_mm[0]),
                float(face_centroid_mm[1]),
                float(face_centroid_mm[2]),
            )
            matches = []
            for f in self.list_faces():
                c = f["centroid_mm"]
                if (
                    (c[0] - target[0]) ** 2
                    + (c[1] - target[1]) ** 2
                    + (c[2] - target[2]) ** 2
                ) ** 0.5 <= 0.01:
                    matches.append(f)
            if not matches:
                raise SolidWorksError(
                    f"No face found within 0.01 mm of centroid "
                    f"{face_centroid_mm!r}. Re-run list_faces() to "
                    "discover the current face centroids."
                )
            parent = f"Cara@{matches[0]['body_name']}"

        if not hasattr(self, "_mock_ref_plane_counter"):
            self._mock_ref_plane_counter = 0
        self._mock_ref_plane_counter += 1
        plane_name = f"Plano{self._mock_ref_plane_counter}"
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
        axis_name = f"Eje{self._mock_ref_axis_counter}"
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
    ) -> Feature:
        if depth_mm <= 0:
            raise ValueError(f"depth_mm must be positive; got {depth_mm}")
        if end_condition not in ("blind", "through_all"):
            raise ValueError(
                f"end_condition must be 'blind' or 'through_all'; got {end_condition!r}"
            )
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to extrude. Call create_sketch + a "
                "primitive (rectangle/circle/line) first."
            )
        if not (
            self._mock_sketch_rectangles
            or self._mock_sketch_circles
            or self._mock_sketch_lines
            or self._mock_sketch_arcs
        ):
            raise SolidWorksError(
                "Active sketch has no closed profile. Call "
                "create_rectangle, create_circle, create_line, or "
                "create_arc first."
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
        feature_name = f"Saliente-Extruir{1 + sum(1 for f in self._part.features if f.type == 'boss_extrude')}"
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
        }
        self._part.is_modified = True
        # Exit sketch mode
        self._mock_in_sketch_mode = False
        self._mock_sketch_origin = None
        self._mock_active_sketch = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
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
        if not self._mock_in_sketch_mode:
            raise SolidWorksError(
                "No active sketch to cut. Call create_sketch + a primitive first."
            )
        # Mock doesn't model 3D geometry, so we don't validate that the sketch
        # actually intersects existing solid material — just record the cut.
        feature_name = f"Cut-Extruir{1 + sum(1 for f in self._part.features if f.type == 'cut_extrude')}"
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
        }
        self._part.is_modified = True
        # Exit sketch mode
        self._mock_in_sketch_mode = False
        self._mock_sketch_origin = None
        self._mock_active_sketch = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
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
        feature_name = f"Chaflán{1 + sum(1 for f in self._part.features if f.type == 'chamfer')}"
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
    ) -> Feature:
        _validate_edge_addressing(
            edge_midpoints_mm, edge_indices, edge_circles
        )
        self._resolve_mock_circles(edge_circles)
        if radius_mm <= 0:
            raise ValueError(f"radius_mm must be positive; got {radius_mm}")
        feature_name = f"Redondeo{1 + sum(1 for f in self._part.features if f.type == 'fillet')}"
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
                    # box_mm None on the mock: through-vs-blind stays describe-driven
                    # (D2 signal) here; the geometric path is exercised on live SW and
                    # in the through_from_faces unit tests with explicit boxes.
                    "box_mm": None,
                })
                cyl_index += 1
        # PR #4 testing hook: opt-in non-extreme face for hole_wizard
        # validation. When set (via the `_mock_step_face` attribute), it
        # appears alongside the 6 synthesized cube faces so a test can
        # feed its centroid to hole_wizard and exercise the rejection.
        if self._mock_step_face is not None:
            step = dict(self._mock_step_face)
            if body_name is None or step.get("body_name") == body_name:
                faces.append(step)
        return faces

    def describe_feature(self, feature_name: str) -> dict:
        return _describe_feature_from_features(
            feature_name, self._part.features, "mock"
        )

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
        if self._mock_in_sketch_mode:
            raise SolidWorksError(
                "A sketch is already active. Finish it via extrude_sketch "
                "(or call create_sketch_on_face only after the previous "
                "sketch is consumed)."
            )
        # Find a matching face from list_faces.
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
                f"{face_centroid_mm!r}. Re-run list_faces() to discover "
                "the current face centroids (geometry may have changed)."
            )
        if len(matches) > 1:
            raise SolidWorksError(
                f"Centroid {face_centroid_mm!r} matched multiple faces. "
                "Tighten the coordinate."
            )
        # Enter sketch mode (mirrors create_sketch).
        self._mock_in_sketch_mode = True
        self._mock_sketch_origin = "face"
        self._mock_sketch_counter += 1
        sketch_name = f"Croquis{self._mock_sketch_counter}"
        self._mock_active_sketch = sketch_name
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
        # Compute sketch-axis mapping so the LLM can translate sketch
        # coords to world coords without guessing — closes the
        # face-anchored-sketch convention failure mode.
        axis_mapping = _make_sketch_axis_mapping(
            matches[0].get("normal"), list(target)
        )
        return {
            "name": sketch_name,
            "face_centroid_mm": list(target),
            "body_name": matches[0]["body_name"],
            "sketch_axis_mapping": axis_mapping,
        }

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
        feature_name = f"Revolución{1 + sum(1 for f in self._part.features if f.type == 'boss_revolve')}"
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
        self._mock_in_sketch_mode = False
        self._mock_sketch_origin = None
        self._mock_active_sketch = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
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
        feature_name = f"CortarRevolución{1 + sum(1 for f in self._part.features if f.type == 'cut_revolve')}"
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
        self._mock_in_sketch_mode = False
        self._mock_sketch_origin = None
        self._mock_active_sketch = None
        self._mock_sketch_rectangles = []
        self._mock_sketch_circles = []
        self._mock_sketch_arcs = []
        self._mock_sketch_lines = []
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
            faces = self.list_faces()
            for centroid in face_centroids_mm:
                if (
                    not isinstance(centroid, (list, tuple))
                    or len(centroid) != 3
                ):
                    raise ValueError(
                        "Each entry in face_centroids_mm must be a "
                        f"3-element [x, y, z] list; got {centroid!r}"
                    )
                target = (
                    float(centroid[0]),
                    float(centroid[1]),
                    float(centroid[2]),
                )
                matches: list[dict] = []
                for f in faces:
                    c = f["centroid_mm"]
                    dx = c[0] - target[0]
                    dy = c[1] - target[1]
                    dz = c[2] - target[2]
                    if (dx * dx + dy * dy + dz * dz) ** 0.5 <= 0.01:
                        matches.append(f)
                if not matches:
                    raise SolidWorksError(
                        f"No face found within 0.01 mm of centroid "
                        f"{list(target)!r}. Re-run list_faces() to "
                        "discover the current face centroids "
                        "(geometry may have changed)."
                    )
                if len(matches) > 1:
                    raise SolidWorksError(
                        f"Centroid {list(target)!r} matched multiple "
                        "faces. Tighten the coordinate."
                    )
                resolved_centroids.append(list(target))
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
        self._mock_material = (name, resolved_db)
        self._part.is_modified = True
        return {
            "name": name,
            "applied": True,
            "previous": previous_name,
            "database": resolved_db,
        }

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
                _bilingual(
                    f"No existe el archivo de macro {macro_path!r}.",
                    f"Macro file not found: {macro_path!r}.",
                )
            )
        try:
            with open(macro_path, "r", encoding="utf-8") as fh:
                fh.read()
        except Exception as exc:  # noqa: BLE001
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo leer la macro {macro_path!r}: {exc}",
                    f"Could not read macro {macro_path!r}: {exc}",
                )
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
        return {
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
    ) -> Feature:
        # Validate hole_type.
        if hole_type not in _VALID_HOLE_TYPES:
            raise ValueError(
                f"hole_type must be one of {list(_VALID_HOLE_TYPES)}; "
                f"got {hole_type!r}. Use add_bolt_circle for clearance "
                "through-holes (clearance is not supported in v1)."
            )
        # Validate size against the hole_type-specific allowed list.
        valid_sizes = (
            _HOLE_WIZARD_SIZES_TAP if hole_type == "tap"
            else _HOLE_WIZARD_SIZES_COUNTERBORE
        )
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
        if end_condition == "blind" and depth_mm <= 0:
            raise ValueError(
                "depth_mm must be positive when end_condition='blind'"
            )
        # Validate face_centroid_mm shape.
        if (
            not isinstance(face_centroid_mm, (list, tuple))
            or len(face_centroid_mm) != 3
        ):
            raise ValueError(
                "face_centroid_mm must be a 3-element [x, y, z] list/tuple; "
                f"got {face_centroid_mm!r}"
            )
        # Look up the centroid against list_faces (same 0.01mm tolerance
        # as create_sketch_on_face / shell_part).
        target = (
            float(face_centroid_mm[0]),
            float(face_centroid_mm[1]),
            float(face_centroid_mm[2]),
        )
        matches: list[dict] = []
        for f in self.list_faces():
            c = f["centroid_mm"]
            d2 = (c[0] - target[0]) ** 2 + (c[1] - target[1]) ** 2 + (c[2] - target[2]) ** 2
            if d2 ** 0.5 <= 0.01:
                matches.append(f)
        if not matches:
            raise SolidWorksError(
                f"No face found within 0.01 mm of centroid "
                f"{list(target)!r}. Re-run list_faces() to discover the "
                "current face centroids."
            )

        # PR #4 pre-call validation (mock side): face must be at the
        # body's cube extreme along its dominant normal axis. Mock cube
        # convention: each body is centered at (body_idx * 1000, 0, 0)
        # with extent ±50 per axis. WinCom uses face.GetBox vs
        # body.GetBodyBox for the same semantic check.
        matched_face = matches[0]
        normal = matched_face.get("normal") or []
        centroid = matched_face.get("centroid_mm") or []
        if (
            len(normal) == 3
            and len(centroid) == 3
            and max(abs(n) for n in normal) > 0
        ):
            abs_n = [abs(n) for n in normal]
            dom_axis = abs_n.index(max(abs_n))
            body_idx = next(
                (
                    i
                    for i, n in enumerate(self._part.bodies)
                    if n == matched_face.get("body_name")
                ),
                0,
            )
            cube_center = [body_idx * 1000.0, 0.0, 0.0]
            expected_extreme = cube_center[dom_axis] + (
                50.0 if normal[dom_axis] > 0 else -50.0
            )
            if abs(centroid[dom_axis] - expected_extreme) > 0.01:
                axis_name = ["X", "Y", "Z"][dom_axis]
                body_min = cube_center[dom_axis] - 50.0
                body_max = cube_center[dom_axis] + 50.0
                raise SolidWorksError(
                    _bilingual(
                        f"face_centroid_mm={face_centroid_mm!r} parece "
                        "ser una cara intermedia (transición de "
                        "escalón / cuñero, no cara final del cuerpo). "
                        f"La cara está en {axis_name}={centroid[dom_axis]:.3f}mm "
                        f"pero el cuerpo extremo en {axis_name} es "
                        f"[{body_min:.3f}, {body_max:.3f}]mm. Re-ejecuta "
                        "list_faces() después del cambio topológico "
                        "más reciente — los centroides cambian cuando "
                        "se agregan cortes intermedios.",
                        f"face_centroid_mm={face_centroid_mm!r} appears "
                        "to be an intermediate step face "
                        "(step-transition or keyway face), not a "
                        f"primary end face. The face sits at "
                        f"{axis_name}={centroid[dom_axis]:.3f}mm "
                        f"but the body extends in {axis_name} from "
                        f"{body_min:.3f} to {body_max:.3f}mm. Re-fetch "
                        "list_faces() after the most recent topology "
                        "change — centroids shift when intermediate "
                        "cuts are added.",
                    )
                )

        # Synthetic dimensions from the mock lookup table.
        diameter_mm = _MOCK_HOLE_DIAMETER_MM[(hole_type, size)]
        d2_mm = float(depth_mm) if end_condition == "blind" else 0.0

        # Feature naming mirrors the live SW Spanish names so docstring
        # examples line up.
        if hole_type == "tap":
            name = f"Taladro roscado {size}{1 + sum(1 for f in self._part.features if f.type == 'hole_wizard' and 'tap' in f.dimensions.get('_kind', ''))}"
        else:  # counterbore
            n_existing = sum(
                1 for f in self._part.features
                if f.type == 'hole_wizard'
                and f.dimensions.get('_kind', '') == 'counterbore'
            )
            name = f"Refrentado {size}{n_existing + 1}"

        feat = Feature(
            name=name,
            type="hole_wizard",
            dimensions={
                "D1": float(diameter_mm),
                "D2": d2_mm,
                "_kind": hole_type,  # internal: lets multi-feature counter
            },
        )
        self._part.features.append(feat)
        self._last_hole_wizard = {
            "hole_type": hole_type,
            "size": size,
            "face_centroid_mm": list(target),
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


class WinComSolidWorksClient:
    """Drives a running SolidWorks instance via pywin32 COM. Windows-only.

    Attaches to an already-running SolidWorks process via GetActiveObject; never
    spawns a new SW instance. The COM handle is cached lazily on `self._sw` and
    reused across calls within one server session (SW COM is single-process and
    modal-dialog-sensitive — one connection is the right shape).
    """

    def __init__(self) -> None:
        self._sw = None  # IDispatch handle, set by _connect()
        # Sketch-origin tracking (Lote 3 commit 4): set by create_sketch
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
        """
        if self._sw is not None:
            return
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
                _bilingual(
                    f"No se pudo modificar la dimensión {path_short!r} "
                    f"(código={result}). Puede ser de solo lectura o estar "
                    "controlada por una ecuación.",
                    "Could not modify the dimension. It may be read-only or "
                    "driven by an equation.",
                )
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
        ("sepáralos 30mm") needs. Component-internal dims are NOT reachable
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
                    # Normalize via _TYPE_MAP so mock and live agree
                    # ("boss_extrude", "mate_distance", ...); unmapped SW
                    # type names pass through verbatim.
                    "owner_type": (
                        "sketch" if is_sketch
                        else _TYPE_MAP.get(type_str, type_str)
                    ),
                    "name": cand,
                    "value": _dimension_value_to_protocol_units(
                        value_native, type_str, cand
                    ),
                    "units": "deg" if is_angle else "mm",
                })
        return out

    # --- Lote 1: assemblies + configurations ---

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
        if new_comp is None:
            _sw_doc_part = 1
            try:
                self._sw.OpenDoc(file_path, _sw_doc_part)
            except Exception:
                try:
                    self._sw.OpenDoc(file_path, 2)  # try assembly type too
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
                _bilingual(
                    f"No se pudo insertar el componente {file_path!r} — "
                    "puede que el archivo no exista o el documento activo no "
                    "sea un ensamble.",
                    "Could not insert component — file may be missing or the "
                    "active document is not an assembly.",
                )
            )
        # The returned IComponent2 has Name2 (full path-style) and Name (short).
        try:
            name = _call(new_comp.Name2)
        except Exception:
            try:
                name = new_comp.Name
            except Exception:
                name = file_path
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
                self._sw.ActivateDoc2(asm_title, False, 0)
        except Exception:
            pass
        return Component(name=str(name), path=file_path, suppressed=False)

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
                _bilingual(
                    f"No se pudo agregar la variable global {name!r} "
                    f"(ecuación {equation!r}): {e}",
                    f"Could not add global variable {name!r} (equation {equation!r}).",
                )
            ) from e
        if new_index is None or new_index < 0:
            raise SolidWorksError(
                _bilingual(
                    f"IEquationMgr.Add2 returned {new_index} para {equation!r}. "
                    f"Verifica que el nombre no exista ya y que la ecuación "
                    f"esté bien formada.",
                    f"IEquationMgr.Add2 returned {new_index} for {equation!r}. "
                    f"Check that the name is not already used and the equation "
                    f"string is well-formed.",
                )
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

        # Delete the old equation, then Add2 a new one at the SAME index so
        # solve order is preserved. Add2(index, eq, solve) — index=-1 means
        # append; passing the old index inserts before that position.
        try:
            eq_mgr.Delete(index)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo eliminar la ecuación previa para {name!r}: {e}",
                    f"Could not delete previous equation for {name!r}: {e}",
                )
            ) from e
        try:
            new_index = eq_mgr.Add2(index, new_equation, True)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo reinsertar la variable global {name!r} "
                    f"con ecuación {new_equation!r}: {e}",
                    f"Could not re-insert global variable {name!r}: {e}",
                )
            ) from e
        if new_index is None or new_index < 0:
            raise SolidWorksError(
                _bilingual(
                    f"IEquationMgr.Add2 returned {new_index} para la ecuación "
                    f"actualizada {new_equation!r}.",
                    f"IEquationMgr.Add2 returned {new_index} for {new_equation!r}.",
                )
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

        entity_x_m = entity_x_mm * _M_PER_MM
        entity_y_m = entity_y_mm * _M_PER_MM
        entity_z_m = entity_z_mm * _M_PER_MM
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
                    _bilingual(
                        f"No se pudo seleccionar el segmento de croquis en "
                        f"({entity_x_mm}, {entity_y_mm}, {entity_z_mm}) mm. "
                        f"Verifica que el punto cae sobre la entidad y que el "
                        f"croquis está abierto.",
                        f"Could not select sketch segment at ({entity_x_mm}, "
                        f"{entity_y_mm}, {entity_z_mm}) mm. Verify the point "
                        f"lies on the entity and the sketch is open.",
                    )
                )

            try:
                disp_dim = model.AddDimension2(text_x_m, text_y_m, 0.0)
            except Exception as e:
                raise SolidWorksError(
                    _bilingual(
                        f"AddDimension2 falló: {e}",
                        f"AddDimension2 failed: {e}",
                    )
                ) from e
            if disp_dim is None:
                raise SolidWorksError(
                    _bilingual(
                        "AddDimension2 devolvió None — el croquis puede no "
                        "estar en modo edición o el punto no cayó sobre una "
                        "entidad.",
                        "AddDimension2 returned None — sketch may not be in "
                        "edit mode or the point did not land on an entity.",
                    )
                )
        finally:
            try:
                self._sw.SetUserPreferenceToggle(
                    _SW_TOGGLE_INPUT_DIM_VAL_ON_CREATE, prior_toggle
                )
            except Exception:
                pass

        # Find the newly-added dim name by diffing the enumeration.
        after_dims = self._enumerate_sketch_dim_names(model, sketch_name)
        new_dims = [d for d in after_dims if d not in before_dims]
        if not new_dims:
            # Fallback: pick the highest-index Dn@sketch as the new one.
            new_dims = sorted(after_dims, key=lambda n: int(n.split("@")[0][1:]))
        if not new_dims:
            raise SolidWorksError(
                _bilingual(
                    "No se pudo recuperar el nombre de la nueva dimensión "
                    f"del croquis {sketch_name!r}.",
                    f"Could not recover new sketch dimension name on {sketch_name!r}.",
                )
            )
        dim_name = new_dims[-1]

        # Override the auto-computed value with the caller's value_mm so the
        # geometry matches the desired dimension exactly. SetSystemValue3
        # updates the sketch in place without exiting it — we deliberately
        # do NOT call EditRebuild3 here because rebuild EXITS the sketch on
        # SW 2026 ES, blocking subsequent add_sketch_dimension calls on the
        # same sketch. The next sketch-exit op (extrude_sketch, extrude_cut,
        # etc.) will trigger the rebuild that locks in the new dim value.
        param = model.Parameter(dim_name)
        if param is not None:
            value_m = value_mm * _M_PER_MM
            result = param.SetSystemValue3(value_m, _SW_THIS_CONFIGURATION, None)
            if result != _SW_SET_VALUE_SUCCESSFUL:
                raise SolidWorksError(
                    _bilingual(
                        f"No se pudo ajustar el valor de la dimensión "
                        f"{dim_name!r} a {value_mm} mm (código={result}).",
                        f"Could not set new sketch dimension {dim_name!r} to "
                        f"{value_mm} mm (code={result}).",
                    )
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
                _bilingual(
                    f"No se pudo seleccionar las dos líneas de croquis en "
                    f"({line1_x_mm}, {line1_y_mm}) y ({line2_x_mm}, "
                    f"{line2_y_mm}) mm. Verifica que ambos puntos caen sobre "
                    f"segmentos del croquis activo.",
                    "Could not select both sketch lines. Verify both points "
                    "lie on segments of the active sketch.",
                )
            )

        # swSketchChamferType_EqualDistance = 1
        chamfer_type = 1
        try:
            sm = model.SketchManager
            result = sm.CreateChamfer(chamfer_type, distance_m, distance_m)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"ISketchManager.CreateChamfer falló: {e}. Tu instalación "
                    f"puede no exponer este método vía late binding; "
                    f"considera dibujar el chamfer manualmente como dos "
                    f"líneas acortadas más una línea conectora.",
                    f"ISketchManager.CreateChamfer failed. Your install may "
                    f"not expose this via late binding; consider drawing the "
                    f"chamfer manually.",
                )
            ) from e

        if result is None or (isinstance(result, int) and result == 0):
            raise SolidWorksError(
                _bilingual(
                    "CreateChamfer devolvió None/0 — los segmentos seleccionados "
                    "pueden no ser adyacentes o el chamfer pasa fuera de los "
                    "puntos finales de las líneas.",
                    "CreateChamfer returned None — selected segments may not "
                    "be adjacent, or chamfer would extend beyond endpoints.",
                )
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
                _bilingual(
                    f"No se pudo seleccionar las dos líneas de croquis en "
                    f"({line1_x_mm}, {line1_y_mm}) y ({line2_x_mm}, "
                    f"{line2_y_mm}) mm. Verifica que ambos puntos caen sobre "
                    f"segmentos del croquis activo.",
                    "Could not select both sketch lines. Verify both points "
                    "lie on segments of the active sketch.",
                )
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
                _bilingual(
                    f"ISketchManager.CreateFillet falló: {e}. Tu instalación "
                    f"puede no exponer este método vía late binding; "
                    f"considera dibujar el redondeo a mano con create_arc.",
                    f"ISketchManager.CreateFillet failed. Your install may not "
                    f"expose this via late binding; consider drawing the "
                    f"fillet manually with create_arc.",
                )
            ) from e

        if result is None or (isinstance(result, int) and result == 0):
            raise SolidWorksError(
                _bilingual(
                    "CreateFillet devolvió None/0 — los segmentos seleccionados "
                    "pueden no ser adyacentes o el radio excede la longitud de "
                    "las líneas.",
                    "CreateFillet returned None — selected segments may not be "
                    "adjacent, or the radius exceeds the line lengths.",
                )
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
        No rebuild (rebuild exits the sketch on SW 2026 ES); the next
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
                _bilingual(
                    f"No se pudo seleccionar los segmentos de croquis en "
                    f"{pts} mm para la relación {rel!r}. Verifica que cada "
                    f"punto cae sobre una entidad y el croquis está abierto.",
                    f"Could not select sketch segments at {pts} mm for "
                    f"relation {rel!r}. Verify each point lies on an entity "
                    f"and the sketch is open.",
                )
            )

        constraint = _SKETCH_RELATION_MAP[rel]
        try:
            model.SketchAddConstraints(constraint)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"SketchAddConstraints({constraint}) falló: {e}.",
                    f"SketchAddConstraints({constraint}) failed: {e}.",
                )
            ) from e

        return {
            "relation": rel,
            "constraint": constraint,
            "sketch_name": sketch_name,
            "points": [[float(c) for c in p] for p in pts],
        }

    @staticmethod
    def _active_sketch_name(model) -> str:
        """Get the name of the currently open sketch (e.g., "Croquis1")."""
        try:
            sm = model.SketchManager
            sk = sm.ActiveSketch
            if sk is None:
                raise SolidWorksError(
                    _bilingual(
                        "No hay croquis abierto. Llama a create_sketch o "
                        "create_sketch_on_face antes de agregar dimensiones.",
                        "No sketch is open. Call create_sketch or "
                        "create_sketch_on_face before adding dimensions.",
                    )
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
            _bilingual(
                "No se pudo obtener el nombre del croquis activo.",
                "Could not read the active sketch's name.",
            )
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
        empirically against SW 2026 ES.

        Note: do NOT pass through `_call()` here — pywin32's CDispatch
        objects are callable (they have __call__ for COM dispatching),
        and `_call` would invoke them as methods, which is exactly the
        failing path.
        """
        try:
            eq_mgr = model.GetEquationMgr
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo obtener IEquationMgr del documento activo: {e}",
                    f"Could not access IEquationMgr on the active document.",
                )
            ) from e
        if eq_mgr is None:
            raise SolidWorksError(
                _bilingual(
                    "model.GetEquationMgr devolvió None.",
                    "model.GetEquationMgr returned None.",
                )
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
                        _bilingual(
                            f"No se pudo cambiar la supresión del componente "
                            f"{component_name!r} en la configuración "
                            f"{cfg_name!r}: {e}",
                            "Could not change component suppression in the "
                            "named configuration.",
                        )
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
                            _bilingual(
                                f"No se pudo cambiar la supresión del "
                                f"componente {name!r} en la configuración "
                                f"{cfg_name!r}: {e}",
                                "Could not change component suppression in "
                                "the named configuration.",
                            )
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
                _bilingual(
                    f"No se pudo cambiar la supresión del mate "
                    f"{mate_name!r}: {e}",
                    "Could not change the mate's suppression state.",
                )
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
        Pieza-style box parts inserted at default orientation this matches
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

        face1 = self._face_at_position(comp1, face1_position)
        face2 = self._face_at_position(comp2, face2_position)
        if face1 is None:
            raise SolidWorksError(
                f"Could not find {face1_position!r} face on {component1_name!r}. "
                "Component geometry may not be axis-aligned or have 6 box-style faces."
            )
        if face2 is None:
            raise SolidWorksError(
                f"Could not find {face2_position!r} face on {component2_name!r}."
            )

        # Select both faces via Select4 InvokeTypes (same path used for the
        # face-level mate work in Lote 1).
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
                _bilingual(
                    f"No se pudo crear el mate (errorStatus={err_status}). "
                    f"El par de caras {face1_position}-{face2_position} "
                    "puede no ser geométricamente válido para este tipo de mate.",
                    "Could not create mate. The face pair may not be "
                    "geometrically valid for this mate type.",
                )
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
                _bilingual(
                    f"No se pudo crear la configuración {name!r}; "
                    "causa desconocida.",
                    "Could not create configuration; cause unknown.",
                )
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
                _bilingual(
                    f"No se pudo guardar el documento {title!r}: {e}",
                    "Could not save the document.",
                )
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
                _bilingual(
                    f"No se pudo guardar el documento {title!r} "
                    f"(errors_bitmask={errors}). Causas comunes: "
                    "1=referencias externas inválidas, 8=requiere rebuild "
                    "antes de guardar, 32=archivo de solo lectura.",
                    f"Could not save the document (errors_bitmask={errors}). "
                    "Common causes: 1=invalid external references, "
                    "8=needs rebuild, 32=read-only.",
                )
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

        Calls IModelDoc2.SaveAs(Name) — the simplest SaveAs variant.
        Single BSTR arg, returns bool, no BYREF outs, so late-binding
        dispatch works without the InvokeTypes ceremony Save3 needs.

        Args:
            path: Absolute file path including extension. SW infers doc
                type from the extension (.SLDPRT for parts, .SLDASM for
                assemblies, .SLDDRW for drawings).

        Returns the same dict shape as save_active_document.

        Raises:
            ValueError if path is empty.
            SolidWorksError if no active doc, or if SaveAs returns False
            (typically: wrong extension, missing directory, file in use).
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

        try:
            result = model.SaveAs(path)
            if callable(result):
                result = result()
            ok = bool(result)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo guardar {title!r} en {path!r}: {e}",
                    "Could not save to the requested path.",
                )
            ) from e

        if not ok:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo guardar {title!r} en {path!r}. "
                    "Verifica: la extensión es correcta "
                    "(.SLDPRT/.SLDASM/.SLDDRW), el directorio padre existe, "
                    "y el archivo no está abierto en otro lugar.",
                    "Could not save to the requested path. Check: extension "
                    "matches the doc type (.SLDPRT/.SLDASM/.SLDDRW), parent "
                    "directory exists, file isn't open elsewhere.",
                )
            )

        return {
            "name": title,
            "path": path,
            "saved": True,
            "errors": 0,
            "warnings": 0,
        }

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
              insert_component's fallback at line 3274 uses the same
              call inside a try/except so the silent failure was
              never surfaced before; v1.1 should migrate that path to
              OpenDoc6 too.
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
        else:
            raise SolidWorksError(
                _bilingual(
                    f"Extensión no soportada en {path!r}. Usa "
                    ".SLDPRT, .SLDASM o .SLDDRW.",
                    "Unsupported extension. Use .SLDPRT, .SLDASM, "
                    "or .SLDDRW.",
                )
            )
        # Pre-flight: SW's own error if the file is missing is a generic
        # COM HRESULT — a clean Python-level FileNotFoundError is much
        # easier for the agent to act on.
        if not os.path.isfile(path):
            raise SolidWorksError(
                _bilingual(
                    f"No existe el archivo {path!r}. Verifica la ruta "
                    "absoluta (en Spanish-Windows + OneDrive, el "
                    "Escritorio está en C:\\Users\\<user>\\OneDrive\\"
                    "Escritorio).",
                    f"File not found: {path!r}. Check the absolute "
                    "path (on Spanish-Windows + OneDrive, Desktop is "
                    "C:\\Users\\<user>\\OneDrive\\Escritorio).",
                )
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
                0,           # Options — 0 = swOpenDocOptions_Silent off,
                             #   no read-only, no view-only. SW default.
                "",          # Configuration — empty = active config.
                0,           # Errors placeholder (BYREF OUT)
                0,           # Warnings placeholder (BYREF OUT)
            )
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo abrir {path!r}: {e}",
                    f"Could not open {path!r}: {e}",
                )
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
                _bilingual(
                    f"SW devolvió None al abrir {path!r} "
                    f"(errors={errors_val}, warnings={warnings_val}). "
                    "Causas comunes: archivo corrupto, versión más "
                    "nueva que la instalación, o el tipo de doc no "
                    "coincide con la extensión.",
                    f"SW returned null when opening {path!r} "
                    f"(errors={errors_val}, warnings={warnings_val}). "
                    "Common causes: corrupt file, file from a newer "
                    "SW version, or doc type doesn't match the extension.",
                )
            )

        # InvokeTypes returns a raw PyIDispatch — no high-level attribute
        # access (`doc.GetTitle` fails with "no attribute"). SW auto-
        # activates the just-opened doc, so ActiveDoc returns the same
        # IModelDoc2 already wrapped for late-binding attribute access.
        active = self._sw.ActiveDoc
        if active is None:
            raise SolidWorksError(
                _bilingual(
                    f"OpenDoc6 succeeded en {path!r} pero SW no reporta "
                    "documento activo. Anomalía del estado de SW.",
                    f"OpenDoc6 succeeded on {path!r} but SW reports no "
                    "active document. SW state anomaly.",
                )
            )

        def _clean_title(model) -> str:
            t = (_call(model.GetTitle) or "").rstrip()
            return t[:-1].rstrip() if t.endswith("*") else t

        # OpenDoc6 on an ALREADY-open file returns the existing doc without
        # activating its window — every later "active doc" call then hits
        # whatever was in front. Activate by the opened file's title so
        # open == active, always. (ActivateDoc2 takes the window title,
        # which for an open doc is the filename without directory.)
        opened_title = os.path.basename(path)
        active_title = _clean_title(active)
        if active_title.lower() not in (
            opened_title.lower(),
            os.path.splitext(opened_title)[0].lower(),
        ):
            for candidate in (opened_title, os.path.splitext(opened_title)[0]):
                try:
                    self._sw.ActivateDoc2(candidate, False, 0)
                except Exception:
                    continue
                refreshed = self._sw.ActiveDoc
                if refreshed is not None and _clean_title(refreshed).lower() in (
                    opened_title.lower(),
                    os.path.splitext(opened_title)[0].lower(),
                ):
                    active = refreshed
                    break

        title = _clean_title(active)
        return {
            "name": title,
            "path": path,
            "type": type_str,
            "opened": True,
            "errors": errors_val,
            "warnings": warnings_val,
        }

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
                    _bilingual(
                        "No se pudo crear el documento nuevo. Configura "
                        "una plantilla por defecto en SW (Herramientas › "
                        "Opciones › Ubicaciones de archivos).",
                        "Could not create the new document — configure a "
                        "default template in SW Options.",
                    )
                ) from e
        if model is None:
            raise SolidWorksError(
                _bilingual(
                    "SW no devolvió el documento nuevo.",
                    "SW returned no document for the new file.",
                )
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
                _bilingual(
                    "No hay documento activo para cerrar.",
                    "No active document to close.",
                )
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
                _bilingual(
                    f"El documento {title!r} tiene cambios sin guardar. "
                    "Llama save_active_document primero o pasa force=True "
                    "para descartar.",
                    f"Active document {title!r} has unsaved changes. Call "
                    "save_active_document first or pass force=True to discard.",
                )
            )
        try:
            if was_modified:
                # force=True path — silent discard.
                self._sw.QuitDoc(title)
            else:
                self._sw.CloseDoc(title)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo cerrar {title!r}: {e}",
                    f"Could not close {title!r}: {e}",
                )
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

        Coarse by nature — see _UNDO_NOTE. Single int arg, bool return:
        late binding handles it without InvokeTypes ceremony.
        """
        model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
        try:
            res = model.EditUndo2(1)
            if callable(res):
                res = res()
            ok = bool(res)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo deshacer (EditUndo2): {e}",
                    "Undo failed (EditUndo2).",
                )
            ) from e
        return {"undone": ok, "note": _UNDO_NOTE}

    def rollback_to_feature(self, feature_name: str) -> dict:
        """Suspend the named feature (and everything after it) from compute,
        REVERSIBLY. The 'deletion is deferred' way to undo a wrong feature —
        rollback_to_end restores it.

        Implemented with IFeature.SetSuppression2, NOT IFeatureManager.
        EditRollback: on this binding (SW 2026 ES — verified live with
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
                _bilingual(
                    f"No se encontró la operación {feature_name!r}. "
                    f"Operaciones: {names}",
                    f"Feature {feature_name!r} not found. Features: {names}",
                )
            )
        index = names.index(feature_name)
        target = feats[index]
        # Suspend the feature and everything after it (the rollback semantic).
        for f in feats[index:]:
            self._set_feature_suppression(f, suppress=True)
        if not self._feature_is_suppressed(target):
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo suspender la operación {feature_name!r}: "
                    f"SetSuppression2 no la marcó como suprimida.",
                    f"Could not suspend feature {feature_name!r}: "
                    f"SetSuppression2 did not mark it suppressed.",
                )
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
                _bilingual(
                    f"No se pudieron restaurar {remaining} operación(es) "
                    f"suprimida(s) (SetSuppression2 unsuppress falló).",
                    f"Could not restore {remaining} suppressed feature(s) "
                    f"(SetSuppression2 unsuppress failed).",
                )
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

    # --- Lote 2: sketch primitives & extrusion ---

    def create_sketch(self, plane_name: str) -> dict:
        """Start a new sketch on a named reference plane.

        Args:
            plane_name: One of "front" | "top" | "right" (lowercase English),
                or the Spanish UI names "Alzado" | "Planta" | "Vista lateral".
                Case-sensitive when using the Spanish UI names.

        Returns the new sketch's name (e.g., "Croquis5") and the resolved
        plane name. The sketch is left in EDIT mode until `extrude_sketch`
        (or another sketch-closing operation) is called.

        Caveat: assumes a part document is active. Assemblies use a
        different sketch context (assembly sketch) which is not supported
        in this batch.
        """
        # Resolve plane name — translate English aliases to Spanish UI names
        # for the 3 defaults; pass any other string through verbatim so
        # user-created reference planes (e.g. "Plano1" from
        # create_reference_plane) are accepted. SW's SelectByID2 below is
        # the actual existence check.
        resolved = _REFERENCE_PLANES_ES.get(plane_name.lower(), plane_name)
        model = self._active_part()
        self._ensure_sw_typelib()
        sketch_mgr = model.SketchManager

        # If a sketch is currently active (e.g. user called create_sketch
        # twice in a row without an intermediate sketch-consuming feature
        # like extrude_sketch), the InsertSketch toggle below would EXIT
        # the existing sketch instead of entering a new one — yielding the
        # same Croquis name twice and silently swallowing the user's
        # intent. Detect that state and exit the prior sketch FIRST so
        # the toggle below cleanly enters a new one. This is the canonical
        # path for sweep_sketch / sweep_cut workflows where the user
        # creates two standalone sketches back-to-back.
        try:
            already_active = sketch_mgr.ActiveSketch is not None
        except Exception:
            already_active = False
        if already_active:
            try:
                sketch_mgr.InsertSketch(True)  # commit + exit prior sketch
            except Exception as e:
                raise SolidWorksError(
                    _bilingual(
                        "No se pudo cerrar el croquis activo previo: "
                        f"{e}. Si el croquis tiene geometría inválida "
                        "(abierta o auto-intersectada), corrígelo antes "
                        "de iniciar uno nuevo.",
                        "Could not exit the previously active sketch.",
                    )
                ) from e

        # Select the plane via SelectByID2 (InvokeTypes path)
        ext = model.Extension
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        ok = False
        for candidate in _plane_name_candidates(plane_name):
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
                f"(tried ES/EN synonyms and the raw name). "
                f"For default planes use 'front'/'top'/'right' or "
                f"'Alzado'/'Planta'/'Vista lateral'; for a user-created "
                f"plane (e.g. from create_reference_plane), pass its exact "
                f"name verbatim."
            )

        # Enter sketch mode. SketchManager.InsertSketch is a toggle.
        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo iniciar el croquis: {e}",
                    "Could not start the sketch.",
                )
            ) from e

        # Read back the new sketch's name from the FeatureManager tree —
        # most-recently-added ProfileFeature is the new sketch.
        sketch_name = "Croquis?"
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
        self._sketch_origin = "plane"
        return {"name": sketch_name, "plane": resolved}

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
                _bilingual(
                    f"No se encontró el croquis {sketch_name!r} para editar. "
                    f"Usa el nombre exacto (p.ej. 'Croquis1').",
                    f"Could not find sketch {sketch_name!r} to edit. Use the "
                    f"exact name (e.g. 'Croquis1').",
                )
            )

        # Re-enter edit mode (toggle). model.EditSketch() is the documented
        # fallback if InsertSketch does not enter on a selected closed sketch.
        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo reabrir el croquis {sketch_name!r}: {e}",
                    f"Could not reopen sketch {sketch_name!r}.",
                )
            ) from e

        try:
            active = self._active_sketch_name(model)
        except Exception:
            active = None
        if active != sketch_name:
            raise SolidWorksError(
                _bilingual(
                    f"Se solicitó editar {sketch_name!r} pero el croquis "
                    f"activo es {active!r}.",
                    f"Requested edit of {sketch_name!r} but the active sketch "
                    f"is {active!r}.",
                )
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
        try:
            sketch_mgr.CreateCornerRectangle(x1m, y1m, 0.0, x2m, y2m, 0.0)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo crear el rectángulo: {e}. "
                    "Confirma que haya un croquis activo (llama create_sketch primero).",
                    "Could not create rectangle. Confirm a sketch is active "
                    "(call create_sketch first).",
                )
            ) from e
        self._verify_sketch_grew(model, before, "create_rectangle")
        width_mm = abs(x2_mm - x1_mm)
        height_mm = abs(y2_mm - y1_mm)
        return {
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
        try:
            sketch_mgr.CreateLine(
                x1_mm * _M_PER_MM, y1_mm * _M_PER_MM, 0.0,
                x2_mm * _M_PER_MM, y2_mm * _M_PER_MM, 0.0,
            )
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo crear la línea: {e}. "
                    "Confirma que haya un croquis activo (llama create_sketch primero).",
                    "Could not create line. Confirm a sketch is active "
                    "(call create_sketch first).",
                )
            ) from e
        self._verify_sketch_grew(model, before, "create_line")
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        return {
            "x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
            "length_mm": length_mm,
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
        try:
            sketch_mgr.CreateCircleByRadius(
                cx_mm * _M_PER_MM, cy_mm * _M_PER_MM, 0.0,
                radius_mm * _M_PER_MM,
            )
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo crear el círculo: {e}. "
                    "Confirma que haya un croquis activo.",
                    "Could not create circle. Confirm a sketch is active.",
                )
            ) from e
        self._verify_sketch_grew(model, before, "create_circle")
        return {
            "cx": cx_mm, "cy": cy_mm,
            "radius_mm": radius_mm,
            "diameter_mm": radius_mm * 2.0,
        }

    def set_sketch_exact_mode(self, enabled: bool) -> dict:
        """Modo exacto de croquis — alterna ISketchManager.AddToDB.

        Cuando enabled=True, las entidades de croquis dibujadas después se
        agregan en sus coordenadas EXACTAS, sin inferencia de relaciones
        automáticas. Así un perfil cerrado complejo NO se desvía 1-3 mm
        cuando SolidWorks relaja relaciones inferidas (la causa raíz del
        drift que arruinó builds del Tool Block CSWA). Envuelve el dibujado:
        set True, dibuja todos los segmentos, set False.

        [en: Exact sketch mode — toggle ISketchManager.AddToDB. When True,
        subsequently-drawn sketch entities are added at their exact
        coordinates with NO automatic-relation inference, so a complex
        closed profile does not drift as SW relaxes inferred relations.
        Wrap a draw loop: set True, draw all segments, set False.]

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
                _bilingual(
                    f"No se pudo fijar el modo exacto (AddToDB={enabled}): {e}.",
                    f"Could not set exact sketch mode (AddToDB={enabled}): {e}.",
                )
            ) from e
        return {"exact": bool(enabled), "previous": previous}

    # --- Performance / batching (out-of-process COM subset) ---

    def begin_batch(self) -> dict:
        """Suppress UI command processing + viewport redraws while a composite
        runs many COM ops out-of-process. The in-process add-in does more
        (feature-tree + one deferred rebuild); this is the marshallable subset.
        Best-effort — a lever that won't set is skipped. ALWAYS pair with
        end_batch (call it in a finally). ISldWorks.Visible is left alone: the
        resident copilot must stay visible to the designer (human-in-the-loop).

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
        by begin_batch/end_batch. All-or-nothing: on failure, undo back to the
        pre-batch feature count and report in-band (same dict shape as the add-in).
        The single-pipe-call speedup is the add-in's; the COM win here is the
        suppressed redraw + ONE final rebuild instead of one per op."""
        parsed = _coerce_batch_ops(ops)
        self.begin_batch()
        pre = self._safe_feature_count()
        results: list[dict] = []
        failed = None
        try:
            for i, (tool, args) in enumerate(parsed):
                fn = getattr(self, tool, None)
                if not callable(fn):
                    failed = (i, tool, "ValueError",
                              f"herramienta desconocida en el batch: {tool}",
                              f"unknown tool in batch: {tool}")
                    break
                try:
                    r = fn(**args)
                    results.append({"index": i, "tool": tool, "result": _batch_jsonify(r)})
                except (ValueError, SolidWorksError) as e:
                    failed = (i, tool, type(e).__name__, str(e), str(e))
                    break
                except Exception as e:  # noqa: BLE001
                    failed = (i, tool, "SolidWorksError", str(e), str(e))
                    break
        finally:
            # Close the suppression scope BEFORE rolling back: restoring graphics +
            # one rebuild makes the feature count live, so the count-based rollback
            # that follows is reliable (mirrors the add-in's close-then-rollback
            # order). Force a rebuild on failure even if the caller passed
            # rebuild=False, so the rollback reads an accurate tree.
            end = self.end_batch(rebuild=True if failed is not None else rebuild)
        rebuilt = bool(end.get("rebuilt")) if isinstance(end, dict) else False
        # Rollback now runs with the scope CLOSED (CommandInProgress restored).
        rolled = self._rollback_to_feature_count(pre) if failed is not None else False
        if failed is not None:
            idx, tool, etype, es, en = failed
            return {
                "ok": False, "failed_index": idx, "failed_tool": tool,
                "error": {"type": etype, "es": es, "en": en},
                "rolled_back": rolled, "applied_before_failure": results,
                "rebuilt": rebuilt,
            }
        return {"ok": True, "count": len(results), "results": results, "rebuilt": rebuilt}

    def _safe_feature_count(self) -> int:
        try:
            model = self._sw.ActiveDoc
            if model is None:
                return -1
            return sum(1 for _ in self._iter_features(model))
        except Exception:  # noqa: BLE001
            return -1

    def _rollback_to_feature_count(self, target: int) -> bool:
        if target is None or target < 0:
            return False
        try:
            model = self._active_doc((_SW_DOC_PART, _SW_DOC_ASSEMBLY))
            for _ in range(256):
                if self._safe_feature_count() <= target:
                    break
                try:
                    model.EditUndo2(1)
                except Exception:  # noqa: BLE001
                    break
            return self._safe_feature_count() == target
        except Exception:  # noqa: BLE001
            return False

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
        if direction not in ("ccw", "cw"):
            raise ValueError(
                f"direction must be 'ccw' or 'cw'; got {direction!r}"
            )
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
        try:
            sketch_mgr.CreateArc(
                cx_mm * _M_PER_MM, cy_mm * _M_PER_MM, 0.0,
                sx * _M_PER_MM, sy * _M_PER_MM, 0.0,
                ex * _M_PER_MM, ey * _M_PER_MM, 0.0,
                sw_direction,
            )
        except Exception as e:
            raise SolidWorksError(
                f"CreateArc failed: {e}. "
                "Confirm a sketch is active."
            ) from e
        self._verify_sketch_grew(model, before, "create_arc")

        delta = _arc_sweep_deg(start_angle_deg, end_angle_deg, direction)
        arc_length_mm = radius_mm * math.radians(abs(delta))

        return {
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

        Common autoparts use: bolt-pattern slot for adjustment, allowing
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
        try:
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
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo crear la ranura: {e}. "
                    "Confirma que haya un croquis activo.",
                    "Could not create slot. Confirm a sketch is active.",
                )
            ) from e
        self._verify_sketch_grew(model, before, "create_slot")
        length_mm = ((x2_mm - x1_mm) ** 2 + (y2_mm - y1_mm) ** 2) ** 0.5
        return {
            "x1": x1_mm, "y1": y1_mm, "x2": x2_mm, "y2": y2_mm,
            "width_mm": width_mm, "length_mm": length_mm,
        }

    def create_reference_plane(
        self,
        offset_from: str | None = None,
        offset_mm: float = 0.0,
        *,
        face_centroid_mm: list[float] | None = None,
    ) -> dict:
        """Create a reference plane parallel to a default plane or face.

        Two anchoring modes (pass exactly ONE of `offset_from` /
        `face_centroid_mm`):

        1. **Default-plane mode** — pass `offset_from` as a default plane
           name (English: "front"/"top"/"right" or Spanish UI:
           "Alzado"/"Planta"/"Vista lateral"). The new plane is parallel
           to that source plane at the given offset.

        2. **Face mode (Lote 3)** — pass `face_centroid_mm` as a 3-element
           [x, y, z] from `list_faces()`. The new plane is parallel to
           the face whose centroid matches (within 0.01 mm), offset along
           the face's outward normal direction.

        Common autoparts use:
            - Default-plane mode: rib offsets, fixture-clearance planes,
              parametric layer references for in-plane mate fixtures.
            - Face mode: counterbore-on-flange-top, hole pattern offset
              above an angled bracket flange, layer planes anchored to a
              previously-extruded surface.

        Args:
            offset_from: Default plane name (English or Spanish alias).
            offset_mm: Signed distance in mm. Positive = along the source
                plane's normal (or the face's outward normal); negative =
                opposite. Zero is rejected (would produce a coincident
                plane).
            face_centroid_mm: [x, y, z] in mm. Use list_faces() to get.

        Returns the new plane's name (e.g., "Plano1"), parent reference,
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
              caveat from before Lote 3), surface the failure with a clear
              error rather than silently producing wrong geometry.
        """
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
            # Plane names are per-document (an English-template/imported part
            # carries "Top Plane" even on Spanish SW) — walk the cross-locale
            # candidates plus the raw name; first selectable one wins.
            parent_label = None
            for candidate in _plane_name_candidates(offset_from):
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
                    "(tried ES/EN synonyms and the raw name)."
                )
        else:
            # Face mode: locate the face dispatch by centroid match,
            # select it at Mark=0 (the SW-default mark for the next
            # InsertRefPlane reference).
            body_name, face_index, face, _ = self._find_face_by_centroid(
                model, list(face_centroid_mm)
            )
            parent_label = f"Cara<{face_index}>@{body_name}"
            sel_data = self._make_select_data(model, 0)
            try:
                ok = (
                    face.Select4(False, sel_data)
                    if sel_data is not None else False
                )
                if callable(ok):
                    ok = ok()
            except Exception as e:
                raise SolidWorksError(
                    f"IFace2.Select4 failed for face at "
                    f"{face_centroid_mm!r}: {e}"
                ) from e
            if not bool(ok):
                raise SolidWorksError(
                    f"IFace2.Select4 returned False for face at "
                    f"{face_centroid_mm!r}. Reorient the SW view and "
                    "retry, or pick a different face."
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
                f"InsertRefPlane returned None. Common causes: "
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
            plane_name = "Plano?"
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
           against SW Spanish 2024 with the default-plane pair Alzado +
           Planta. Useful starting point for circular_pattern axes when
           you don't have a cylindrical face name to work with.

        2. **From one object** (limited in v1) — pass only `reference_name`
           as a face/edge/sketch-line name. WORKS for refplane and refaxis
           feature-tree names; FAILS for face/edge names because this SW
           binding doesn't resolve `Cara<n>@<part>` strings via SelectByID2
           in part-document context (only works inside assembly docs). Use
           the 2-plane path until face introspection ships.

        Returns: {"name": "Eje1", "type": "two_plane_intersection" | "from_one_object"}
        """
        if not reference_name or not reference_name.strip():
            raise ValueError("reference_name must be a non-empty string")
        if reference_2 is not None and not reference_2.strip():
            raise ValueError(
                "reference_2 must be a non-empty string when provided"
            )
        model = self._active_part()
        self._ensure_sw_typelib()
        ext = model.Extension
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Capture pre-call feature names so we can locate the new axis by
        # diffing — InsertAxis2 returns Boolean (success), not the IFeature.
        before_names = set(self._list_feature_names(model))

        # Select reference_1.
        # Default planes (Alzado/Planta/Vista lateral) and their English
        # aliases work via _select_refplane_with_mark with Mark=0 (the
        # IRefPlane.Select4 path handles SelectByID2 internally).
        # Refaxis features (Eje*) and refplane features both register as
        # IFeature in the tree.
        # We deliberately don't try FACE/EDGE/SKETCHSEGMENT for v1 — those
        # name resolutions don't work in part-doc context (see docstring).
        sel_ok = self._select_refplane_with_mark(model, reference_name, 0)
        if not sel_ok:
            sel_ok = self._select_feature_with_mark(model, reference_name, 0)
        if not sel_ok:
            raise SolidWorksError(
                f"Could not select {reference_name!r}. Pass a default-plane "
                "name (front/top/right or Alzado/Planta/Vista lateral) or a "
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
                f"InsertAxis2 returned False. Likely causes: "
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
                "Pass either a reference-axis name (e.g. 'Eje1' from "
                "create_reference_axis) or a default plane name "
                "(front/top/right or Alzado/Planta/Vista lateral). Edge / "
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
                    setattr(feat_data, prop_name, True)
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
            raise SolidWorksError(
                "CreateFeature for linear pattern returned None and no new "
                "feature appeared in the tree. Likely causes: "
                f"(1) direction reference {direction_reference!r} wasn't "
                "selected at Mark=1; (2) features-to-pattern selection was "
                "lost; (3) feat-data property names differ on this SW build "
                "— check the macro recorder."
            )

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "LPattern?"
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

        Implementation notes (verified against a SW 2024 Spanish recorded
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
        # recorded macro from SW Spanish 2024.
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
                "'Alzado'/'Planta'/'Vista lateral'), a user-created "
                "reference plane (e.g. 'Plano1'), or a planar face name."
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

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Simetría?"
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
    ) -> Feature:
        """Pattern features around an axis using CreateDefinition + CreateFeature.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes (verified against a SW 2024 Spanish recorded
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
                "Use the name returned by create_reference_axis (e.g. 'Eje1')."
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
            feat_data.GeometryPattern = True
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
            raise SolidWorksError(
                "CreateFeature for circular pattern returned None and no "
                "new feature appeared in the tree. Likely causes: "
                f"(1) axis {axis_name!r} isn't valid or wasn't selected at "
                "Mark=1; (2) features-to-pattern were dropped from selection "
                "between pre-select and CreateFeature; (3) the source "
                "feature(s) intersect the axis and would overlap themselves."
            )

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "CirPattern?"
        return Feature(
            name=feat_name,
            type="circular_pattern",
            dimensions={"Num": float(count), "Angle": float(total_angle_deg)},
        )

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
              probed empirically on SW Spanish 2024:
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

                # 2. Midpoint via start/end vertex GetPoint
                midpoint_mm: list[float] | None = None
                length_mm: float | None = None
                try:
                    sv_raw = ole.InvokeTypes(
                        _DISPID_IEDGE_GET_START_VERTEX, 0, 1, (9, 0), (),
                    )
                    ev_raw = ole.InvokeTypes(
                        _DISPID_IEDGE_GET_END_VERTEX, 0, 1, (9, 0), (),
                    )
                    if sv_raw is not None and ev_raw is not None:
                        sv = win32com.client.Dispatch(sv_raw)
                        ev = win32com.client.Dispatch(ev_raw)
                        sp = sv.GetPoint() if callable(sv.GetPoint) else sv.GetPoint
                        ep = ev.GetPoint() if callable(ev.GetPoint) else ev.GetPoint
                        # Coords are in meters per IVertex.GetPoint —
                        # convert to mm at the boundary.
                        midpoint_mm = [
                            ((sp[0] + ep[0]) / 2.0) / _M_PER_MM,
                            ((sp[1] + ep[1]) / 2.0) / _M_PER_MM,
                            ((sp[2] + ep[2]) / 2.0) / _M_PER_MM,
                        ]
                        dx = (ep[0] - sp[0]) / _M_PER_MM
                        dy = (ep[1] - sp[1]) / _M_PER_MM
                        dz = (ep[2] - sp[2]) / _M_PER_MM
                        length_mm = (dx * dx + dy * dy + dz * dz) ** 0.5
                except Exception:
                    pass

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
                concave: bool | None = None
                if face_type == "cylindrical" and surf is not None:
                    cyl = self._read_cylinder_params_mm(surf)
                    if cyl is not None:
                        _origin_mm, radius_mm, axis = cyl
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

                result.append({
                    "index": i,
                    "body_name": b_name,
                    "type": face_type,
                    "centroid_mm": centroid_mm,
                    "area_mm2": area_mm2,
                    "normal": normal,
                    "radius_mm": radius_mm,
                    "axis": axis,
                    "concave": concave,
                    "box_mm": box_mm,
                })
        return result

    def _find_face_by_centroid(
        self, model, centroid_mm: list[float], tolerance: float = 0.01,
    ):
        """Find the IFace2 dispatch whose centroid matches the given coords.

        Companion to _find_edge_by_midpoint. Iterates body.GetFaces(),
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

        body_name, face_index, face, _ = self._find_face_by_centroid(
            model, list(face_centroid_mm)
        )

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        # Select the face at Mark=0 (the SW-default mark for "sketch
        # this entity"). IFace2.Select4 + ISelectData mirrors the
        # _select_face_with_mark mechanic but with mark=0 and
        # append=False.
        sel_data = self._make_select_data(model, 0)
        try:
            ok = face.Select4(False, sel_data) if sel_data is not None else False
            if callable(ok):
                ok = ok()
        except Exception as e:
            raise SolidWorksError(
                f"IFace2.Select4 failed for face at "
                f"{face_centroid_mm!r}: {e}"
            ) from e
        if not bool(ok):
            raise SolidWorksError(
                f"IFace2.Select4 returned False for face at "
                f"{face_centroid_mm!r} (body={body_name!r}, "
                f"index={face_index}). The face may be hidden or the "
                "view may need reorienting before sketching."
            )

        sketch_mgr = model.SketchManager
        try:
            sketch_mgr.InsertSketch(True)
        except Exception as e:
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo iniciar el croquis sobre la cara "
                    f"seleccionada: {e}",
                    "Could not start the sketch after selecting the face.",
                )
            ) from e

        # Read back the new sketch's name — most-recently-added
        # ProfileFeature is the new sketch (mirrors create_sketch).
        sketch_name = "Croquis?"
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
        axis_mapping = _make_sketch_axis_mapping(face_normal, target_centroid)
        return {
            "name": sketch_name,
            "face_centroid_mm": target_centroid,
            "body_name": body_name,
            "sketch_axis_mapping": axis_mapping,
        }

    def extrude_sketch(
        self,
        depth_mm: float,
        end_condition: str = "blind",
        reverse_direction: bool = False,
        merge: bool = True,
    ) -> Feature:
        """Exit the active sketch and extrude it as a boss feature.

        Args:
            depth_mm: Extrusion depth in mm. Must be positive.
            end_condition: "blind" (fixed depth, default) or "through_all"
                (depth ignored, extrudes to the next surface).
            reverse_direction: Flip the extrude direction relative to
                the default. **The default depends on the sketch's
                origin** (Lote 3 commit 4):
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
        if end_condition not in ("blind", "through_all"):
            raise ValueError(
                f"end_condition must be 'blind' or 'through_all'; got {end_condition!r}"
            )
        end_cond_int = (
            _SW_END_COND_BLIND if end_condition == "blind" else _SW_END_COND_THROUGH_ALL
        )
        # Compute effective Dir flag. Face-anchored sketches default to
        # Dir=True (into body, opposite of face normal). reverse_direction
        # XORs the default.
        face_anchored = self._sketch_origin == "face"
        effective_dir = face_anchored != bool(reverse_direction)

        model = self._active_part()
        sketch_mgr = model.SketchManager
        # Capture the sketch's name BEFORE exit so we can name it in any
        # failure message — helps the caller find / fix it in SW UI.
        sketch_name_before: str | None = None
        try:
            active = sketch_mgr.ActiveSketch
            if active is not None:
                n = active.Name
                sketch_name_before = str(n() if callable(n) else n)
        except Exception:
            pass

        # Exit sketch mode (InsertSketch is a toggle).
        sketch_was_exited = False
        try:
            sketch_mgr.InsertSketch(True)
            sketch_was_exited = True
        except Exception:
            pass  # already out of sketch mode is fine

        def _try_re_enter_sketch() -> None:
            """If we just exited the sketch and the extrude failed, toggle
            back into the sketch so the caller can edit the profile and
            retry. Without this, the failed-extrude path leaves the
            sketch closed and any subsequent create_line / create_arc
            calls would silently drop onto the floor."""
            if sketch_was_exited:
                try:
                    sketch_mgr.InsertSketch(True)
                except Exception:
                    pass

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
                False, False,     # Dchk1, Dchk2: no draft
                False, False,     # Ddir1, Ddir2
                0.0, 0.0,         # Dang1, Dang2
                False, False,     # OffsetReverse1, OffsetReverse2
                False, False,     # TranslateSurface1, TranslateSurface2
                bool(merge),      # Merge: True merges with existing solid;
                                  # False keeps as a separate body
                True,             # UseFeatScope
                True,             # UseAutoSelect
                _SW_START_SKETCH_PLANE,  # T0
                0.0,              # StartOffset
                False,            # FlipStartOffset
            )
        except Exception as e:
            _try_re_enter_sketch()
            raise SolidWorksError(
                f"FeatureExtrusion3 failed: {e}. Sketch "
                f"{sketch_name_before!r} re-opened for further edits."
            ) from e
        if new_feat is None:
            _try_re_enter_sketch()
            raise SolidWorksError(
                "FeatureExtrusion3 returned None. The active sketch may "
                "be empty, open, or self-intersecting. Sketch "
                f"{sketch_name_before!r} re-opened for further edits — "
                "fix the profile (close gaps, remove duplicates) and "
                "retry extrude_sketch."
            )

        # Sketch consumed — clear origin tracking.
        self._sketch_origin = None

        # Read back the feature name from the freshly-created IFeature.
        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Saliente-Extruir?"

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
              for a sketch on the body's front face — the common autoparts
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
        sketch_name: str | None = None
        try:
            active = sketch_mgr.ActiveSketch
            if active is not None:
                n = active.Name
                if callable(n):
                    n = n()
                sketch_name = str(n)
        except Exception:
            pass

        # Exit sketch mode (InsertSketch is a toggle). The just-exited sketch
        # is normally left in the selection at Mark=0 (FeatureCut4 reads it
        # as the cut profile). Do NOT call ClearSelection2 here — it would
        # wipe that profile selection.
        sketch_was_exited = False
        try:
            sketch_mgr.InsertSketch(True)
            sketch_was_exited = True
        except Exception:
            pass

        def _try_re_enter_sketch() -> None:
            """If we exited the sketch and the cut failed, toggle back so
            the caller can edit the profile and retry. Mirrors the
            recovery in extrude_sketch — without this, a failed
            FeatureCut4 leaves the sketch closed and any subsequent
            create_line / create_arc calls would silently no-op.
            (The visor-hook live test on 2026-05-10 hit this failure
            mode in extrude_sketch.)"""
            if sketch_was_exited:
                try:
                    sketch_mgr.InsertSketch(True)
                except Exception:
                    pass

        ext = model.Extension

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
                raise SolidWorksError(
                    f"Could not select reference {reference_name!r} for "
                    f"end_condition={end_condition!r}. Names are locale- "
                    f"and modeling-order-sensitive; copy verbatim from "
                    f"get_active_part_info."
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
                    raise SolidWorksError(
                        f"Could not select solid body {body_name!r} for "
                        f"Feature Scope (target_bodies)."
                    )
            use_auto_select = False

        fm = model.FeatureManager
        try:
            # Dir argument: the default depends on the sketch's origin
            # (Lote 3 commit 4). Both defaults produce "cut INTO the body"
            # — the typical autoparts intent — but the underlying Dir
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
            new_feat = fm.FeatureCut4(
                True,             # Sd: single FeatureCut4 call (T1 carries semantics)
                False,            # Flip: keep DEFAULT side (cut INSIDE the
                                  # closed profile — i.e. drill the hole).
                                  # True would cut OUTSIDE the profile and
                                  # destroy the body's material around the
                                  # cylinder.
                dir_arg,          # Dir: see comment above re reverse_direction
                t1,               # T1: end condition for side 1
                _SW_END_COND_BLIND,  # T2: ignored (Sd=True)
                d1_m,             # D1
                d1_m,             # D2 (ignored when Sd=True)
                False, False,     # Dchk1, Dchk2 (draft — not exposed)
                False, False,     # Ddir1, Ddir2
                0.0, 0.0,         # Dang1, Dang2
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
        except Exception as e:
            _try_re_enter_sketch()
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo realizar el corte por extrusión: {e}. "
                    f"Croquis {sketch_name!r} re-abierto para edición.",
                    "Could not perform the cut-extrude operation. "
                    f"Sketch {sketch_name!r} re-opened for editing.",
                )
            ) from e
        if new_feat is None:
            _try_re_enter_sketch()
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
                _bilingual(
                    "El corte por extrusión no produjo geometría. "
                    "Causas probables (en orden de prioridad): "
                    + "; ".join(f"({i+1}) {h}" for i, h in enumerate(hints))
                    + f". Croquis {sketch_name!r} re-abierto para edición.",
                    "The cut-extrude produced no geometry. See the Spanish "
                    "lead for the priority-ordered hypothesis list. "
                    f"Sketch {sketch_name!r} re-opened for editing.",
                )
            )

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Cortar-Extruir?"

        # Sketch consumed — clear origin tracking.
        self._sketch_origin = None

        return Feature(
            name=feat_name,
            type="cut_extrude",
            dimensions={"D1": float(depth_mm)},
        )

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
              to take 20 args on SW 2024 ES via brute-force arg count probe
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
        # Exit sketch mode (toggle).
        try:
            sketch_mgr.InsertSketch(True)
        except Exception:
            pass

        # Sketch is at Mark=0 from the InsertSketch exit. Append the axis
        # at Mark=4 via SelectByID2(AXIS) — verified live.
        ext = model.Extension
        axis_ok = self._select_by_id2(
            ext, axis_name, "AXIS", mark=4, append=True,
        )
        if not axis_ok:
            raise SolidWorksError(
                f"Could not select axis {axis_name!r} via SelectByID2(AXIS). "
                "Use the name returned by create_reference_axis (e.g. 'Eje1')."
            )

        fm = model.FeatureManager
        angle_rad = math.radians(angle_deg)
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

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Revolución?"

        return Feature(
            name=feat_name,
            type="boss_revolve",
            dimensions={"D1": float(angle_deg)},
        )

    def revolve_cut(
        self,
        axis_name: str,
        angle_deg: float = 360.0,
        reverse_direction: bool = False,
    ) -> Feature:
        """Revolve-cut the active sketch around an axis (subtract material).

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.FeatureRevolveCut2. Verified
              empirically to take 10 args on SW 2024 ES (scripts/
              diag_revolvecut.py): SingleDir, IsThin, IsCutThin, ReverseDir,
              BothDirectionUpToSameEntity, RevType1, RevType2, RevAngle1,
              RevAngle2, OffsetReverse1. Much shorter than Revolve2 (which
              takes 20). No IsSolid (cuts are subtractive by definition).
              No Merge / UseFeatScope / UseAutoSelect / ThinType / Thin
              thicknesses / Offset distances — those are baked in.
            - Pre-selection identical to revolve_sketch (sketch Mark=0
              from InsertSketch exit, axis Mark=4 via SelectByID2(AXIS)).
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
        try:
            sketch_mgr.InsertSketch(True)
        except Exception:
            pass

        ext = model.Extension
        axis_ok = self._select_by_id2(
            ext, axis_name, "AXIS", mark=4, append=True,
        )
        if not axis_ok:
            raise SolidWorksError(
                f"Could not select axis {axis_name!r} via SelectByID2(AXIS). "
                "Use the name returned by create_reference_axis (e.g. 'Eje1')."
            )

        fm = model.FeatureManager
        angle_rad = math.radians(angle_deg)
        try:
            new_feat = fm.FeatureRevolveCut2(
                True,                         # 1  SingleDir
                False,                        # 2  IsThin
                False,                        # 3  IsCutThin
                bool(reverse_direction),      # 4  ReverseDir
                False,                        # 5  BothDirectionUpToSameEntity
                0,                            # 6  RevType1 (BLIND)
                0,                            # 7  RevType2 (ignored)
                angle_rad,                    # 8  RevAngle1
                0.0,                          # 9  RevAngle2
                False,                        # 10 OffsetReverse1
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

        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "CortarRevolución?"

        return Feature(
            name=feat_name,
            type="cut_revolve",
            dimensions={"D1": float(angle_deg)},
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
        """
        try:
            sk = model.SketchManager.ActiveSketch
            if sk is None:
                return -1
            segs = sk.GetSketchSegments
            if callable(segs):
                segs = segs()
            return len(segs) if segs else 0
        except Exception:
            return -1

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
                _bilingual(
                    f"{op_name} llamado sin un croquis activo. Llama "
                    "create_sketch o create_sketch_on_face primero. "
                    "(Si acabas de llamar extrude_sketch o extrude_cut "
                    "y falló, el croquis fue re-abierto para que lo "
                    "puedas editar — verifica con otro primitivo de "
                    "croquis.)",
                    f"{op_name} called without an active sketch. Call "
                    "create_sketch or create_sketch_on_face first. (If "
                    "you just called extrude_sketch / extrude_cut and "
                    "it failed, the sketch was re-opened for editing — "
                    "verify with another sketch primitive.)",
                )
            )
        after = self._active_sketch_segment_count(model)
        if after <= before:
            raise SolidWorksError(
                _bilingual(
                    f"{op_name} no produjo geometría en el croquis "
                    f"(segmentos antes={before}, después={after}). La llamada "
                    "regresó sin error pero el croquis quedó igual. Causa más "
                    "probable: el plano del croquis coincide con (o está "
                    "interior a) un cuerpo sólido existente, y SW rechaza "
                    "silenciosamente la geometría. Solución: reposicionar el "
                    "modelo para que el plano del croquis quede claramente "
                    "fuera del cuerpo, o elegir otro plano.",
                    f"{op_name} silently produced no sketch geometry. The "
                    "sketch plane is likely coincident with or interior to a "
                    "solid body — reposition or pick a different plane.",
                )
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

    def _select_refplane_with_mark(
        self, model, plane_name: str, mark: int
    ) -> bool:
        """Select a reference plane (default or user-created) at a Mark.

        Resolves `plane_name` against the IFeature tree, accepting both the
        English aliases ("front"/"top"/"right") and the Spanish UI names
        ("Alzado"/"Planta"/"Vista lateral") for the 3 default planes, plus
        any user-created plane name (e.g. "Plano1"). Casts the IFeature to
        IRefPlane via GetSpecificFeature2 (DISPID 76 — InvokeTypes path,
        same as we use for sketches), then calls `IRefPlane.Select(append,
        ISelectData)` with the Mark in the data object.
        """
        # Resolve aliases to ALL per-document candidates (Spanish UI names,
        # English stored names, then the raw string) — plane names live in
        # the document, not the install.
        candidates = set(_plane_name_candidates(plane_name))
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
        Spanish 2024). Without the sketch in selection, FeatureCut4 has no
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

        Verified live on SW 2026 ES: dispid=2, a Ø30 edge returns R=0.015 m.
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
        except Exception:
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
        except Exception:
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
        except Exception:
            _DISPID_ISURFACE_CONE_PARAMS = -1
            return None

    def _compute_edge_midpoint_mm(self, edge) -> list[float] | None:
        """Compute a line edge's midpoint in mm via start+end vertex.

        Returns None for closed-loop edges (no start/end vertex), e.g.
        full circles on cylindrical-face boundaries.
        """
        import win32com.client
        ole = edge._oleobj_
        try:
            sv_raw = ole.InvokeTypes(
                _DISPID_IEDGE_GET_START_VERTEX, 0, 1, (9, 0), (),
            )
            ev_raw = ole.InvokeTypes(
                _DISPID_IEDGE_GET_END_VERTEX, 0, 1, (9, 0), (),
            )
            if sv_raw is None or ev_raw is None:
                return None
            sv = win32com.client.Dispatch(sv_raw)
            ev = win32com.client.Dispatch(ev_raw)
            sp = sv.GetPoint() if callable(sv.GetPoint) else sv.GetPoint
            ep = ev.GetPoint() if callable(ev.GetPoint) else ev.GetPoint
            return [
                ((sp[0] + ep[0]) / 2.0) / _M_PER_MM,
                ((sp[1] + ep[1]) / 2.0) / _M_PER_MM,
                ((sp[2] + ep[2]) / 2.0) / _M_PER_MM,
            ]
        except Exception:
            return None

    def _find_edge_by_midpoint(
        self, model, midpoint_mm: list[float], tolerance: float = 0.01,
    ):
        """Find the IEdge dispatch whose midpoint matches the given coords.

        Tolerance default is 0.01 mm — very tight for autoparts precision
        but loose enough to absorb 1e-15-level float roundoff in SW's
        coordinate exposure (we observed exact values for cube edges,
        but real geometry has tiny float drift).

        Returns the wrapped IEdge dispatch on success.
        Raises SolidWorksError on:
            - zero matches: the passed midpoint doesn't correspond to any edge
            - multiple matches: the midpoint is ambiguous within tolerance
        """
        import win32com.client
        target = (
            float(midpoint_mm[0]),
            float(midpoint_mm[1]),
            float(midpoint_mm[2]),
        )
        matches = []  # list of (body_name, edge_index, edge_dispatch, dist_mm)
        for body_name, body in self._iter_bodies(model):
            try:
                edges_raw = body.GetEdges()
            except Exception:
                continue
            if edges_raw is None:
                continue
            for i, raw in enumerate(edges_raw):
                edge = win32com.client.Dispatch(raw)
                m = self._compute_edge_midpoint_mm(edge)
                if m is None:
                    continue
                dx = m[0] - target[0]
                dy = m[1] - target[1]
                dz = m[2] - target[2]
                dist = (dx * dx + dy * dy + dz * dz) ** 0.5
                if dist <= tolerance:
                    matches.append((body_name, i, edge, dist))
        if not matches:
            raise SolidWorksError(
                f"No edge found within {tolerance} mm of midpoint "
                f"{midpoint_mm!r}. Re-run list_edges() to discover the "
                "current edge midpoints (geometry may have changed)."
            )
        if len(matches) > 1:
            details = ", ".join(
                f"{bn}.edge[{i}] (dist={d:.4f}mm)"
                for bn, i, _, d in matches
            )
            raise SolidWorksError(
                f"Midpoint {midpoint_mm!r} matched multiple edges within "
                f"{tolerance} mm: {details}. Tighten the coordinate or "
                "increase precision in your call."
            )
        return matches[0][2]  # the edge dispatch

    def _find_edge_by_index(self, model, body_name: str, index: int):
        """Find the IEdge dispatch at body_name's edge[index].

        Companion to `_find_edge_by_midpoint` for closed-loop edges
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

    def _find_edge_by_circle(
        self, model, center_mm: list[float], radius_mm: float,
        tolerance_mm: float = 0.01,
    ):
        """Find the IEdge dispatch of a circular edge by center + radius.

        The DURABLE address for full-circle edges (turned-part rims) that
        `_find_edge_by_midpoint` can't reach (circles have no midpoint) and
        that replaces the fragile `edge_indices` path. Reads each circle's
        ICurve.CircleParams (via `_read_circle_params_mm`) and matches BOTH
        center and radius within `tolerance_mm`.

        Returns the wrapped IEdge dispatch on a single match — same shape as
        `_find_edge_by_midpoint`, so the chamfer/fillet call sites stay uniform.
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
    ) -> list:
        """Resolve all three edge-addressing modes to IEdge dispatches.

        Additive (not if/elif): the two CONTENT paths — line midpoints and
        circle center+radius — may be supplied together so lines and rims
        break in one feature. edge_indices is mutually exclusive (the
        validator enforces it), so it only contributes when alone. Resolving
        up-front means a bad address raises before any selection state is
        touched. Single chokepoint shared by chamfer and fillet.
        """
        edges = []
        if edge_midpoints_mm:
            for mp in edge_midpoints_mm:
                edges.append(self._find_edge_by_midpoint(model, mp))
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
        return edges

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
        edges = self._resolve_feature_edges(
            model, edge_midpoints_mm, edge_indices, edge_circles
        )

        # Clear + select all edges at Mark=1.
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        for edge in edges:
            ok = self._select_edge_with_mark(model, edge, 1)
            if not ok:
                raise SolidWorksError(
                    "Failed to select an edge at Mark=1 for chamfer. "
                    "IEdge.Select4 returned False."
                )

        # Capture pre-call feature names — chamfer returns void, we'll
        # detect success by the new feature appearing in the tree.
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

        # Detect new feature.
        after_names = self._list_feature_names(model)
        new_names = [n for n in after_names if n not in before_names]
        if not new_names:
            raise SolidWorksError(
                "FeatureChamfer produced no new feature. Likely causes: "
                "(1) the selected edges weren't recognized at Mark=1; "
                "(2) the chamfer dimensions exceed adjacent edge lengths "
                "(SW silently rejects)."
            )
        feat_name = new_names[-1]
        return Feature(
            name=feat_name,
            type="chamfer",
            dimensions={"D1": float(distance_mm), "A1": float(angle_deg)},
        )

    def fillet(
        self,
        edge_midpoints_mm: list[list[float]] | None = None,
        radius_mm: float = 0.0,
        tangent_propagation: bool = True,
        *,
        edge_indices: list[dict] | None = None,
        edge_circles: list[dict] | None = None,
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
        edges = self._resolve_feature_edges(
            model, edge_midpoints_mm, edge_indices, edge_circles
        )

        # Clear + select all edges at Mark=1.
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        for edge in edges:
            ok = self._select_edge_with_mark(model, edge, 1)
            if not ok:
                raise SolidWorksError(
                    "Failed to select an edge at Mark=1 for fillet. "
                    "IEdge.Select4 returned False."
                )

        # Call FeatureFillet3 via DISPID + InvokeTypes.
        radius_m = radius_mm * _M_PER_MM
        options = (
            _SW_FILLET_OPTIONS_DEFAULT if tangent_propagation
            else _SW_FILLET_OPTIONS_NO_TANGENT_PROP
        )
        fm = model.FeatureManager
        try:
            new_feat_raw = fm._oleobj_.InvokeTypes(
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
            raise SolidWorksError(
                "FeatureFillet3 returned None. Likely causes: "
                "(1) the selected edges weren't recognized at Mark=1; "
                "(2) the fillet radius exceeds adjacent edge lengths "
                "(SW silently rejects); "
                "(3) two of the selected edges are tangent-discontinuous "
                "and tangent_propagation=True can't bridge them."
            )

        # Parse the returned IFeature.
        import win32com.client
        new_feat = win32com.client.Dispatch(new_feat_raw)
        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Redondeo?"
        return Feature(
            name=feat_name,
            type="fillet",
            dimensions={"R1": float(radius_mm)},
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
              the docs site lists but which doesn't exist on SW 2024 ES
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
        # characters in the name (e.g. "Cortar-Revolución1").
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
            sel_data = self._make_select_data(model, 1)
            if sel_data is None:
                raise SolidWorksError(
                    f"Could not create ISelectData for face at {centroid_repr}."
                )
            try:
                ok = face.Select4(True, sel_data)
                if callable(ok):
                    ok = ok()
            except Exception as e:
                raise SolidWorksError(
                    f"IFace2.Select4 failed for face at {centroid_repr}: {e}"
                ) from e
            if not bool(ok):
                raise SolidWorksError(
                    f"IFace2.Select4 returned False for face at "
                    f"{centroid_repr}. The face may be hidden or invalid."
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
            - On Spanish-locale installs, SW translates material names —
              e.g. "AISI 1045 Steel" becomes "Acero AISI 1045" (or
              entirely different names like "Acero al carbono fundido"
              for "Plain Carbon Steel"). The error message lists this.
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
            raise SolidWorksError(
                f"SolidWorks did not apply material {name!r} from database "
                f"{resolved_db!r} — currently {applied_name!r}. Locale-"
                "translated installs may use a different name (e.g. "
                "'Acero AISI 1045' instead of 'AISI 1045 Steel', or "
                "'Acero al carbono fundido' instead of 'Plain Carbon Steel')."
            )

        return {
            "name": name,
            "applied": True,
            "previous": previous_name,
            "database": resolved_db,
        }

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
            raise SolidWorksError(_bilingual(
                f"No se pudo escribir la propiedad {name!r}: {e}",
                f"Could not write custom property {name!r}: {e}")) from e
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
        try:
            result = model.SaveAs(path)
            if callable(result):
                result = result()
            ok = bool(result)
        except Exception as e:  # noqa: BLE001
            raise SolidWorksError(_bilingual(
                f"No se pudo exportar a {path!r}: {e}",
                f"Could not export to {path!r}: {e}")) from e
        if not ok:
            raise SolidWorksError(_bilingual(
                f"La exportación a {path!r} falló — revisa extensión, directorio "
                "padre y permisos.",
                f"Export to {path!r} failed — check extension, parent dir, "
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
            raise SolidWorksError(_bilingual(
                f"Falló la reconstrucción: {e}",
                f"Rebuild failed: {e}")) from e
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
            raise SolidWorksError(_bilingual(
                f"Falló la detección de interferencias: {e}",
                f"Interference detection failed: {e}")) from e

    def get_bom(self) -> dict:
        """Tier 5 — top-level BOM rollup of the active assembly (qty by source
        path; read-only, retry-on-dead-COM). The batch handler writes the CSV
        sidecar — this only reads. HOST-UNVERIFIED."""
        return self._retry_read(self._get_bom_once)

    def _get_bom_once(self) -> dict:
        from collections import Counter

        model = self._active_assembly()
        comps = model.GetComponents(False) or []  # top-level only (takes an arg → call directly, not via _call)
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
            raise SolidWorksError(_bilingual(
                f"No existe el archivo de macro {macro_path!r}.",
                f"Macro file not found: {macro_path!r}."))

        self._connect()
        # Suppress blocking dialogs for the headless run.
        try:
            self._sw.UserControl = False
        except Exception:
            pass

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
            raise SolidWorksError(_bilingual(
                f"RunMacro2 falló para {macro_path!r}: {exc}",
                f"RunMacro2 failed for {macro_path!r}: {exc}")) from exc

        if not ok or code != 0:
            raise SolidWorksError(_bilingual(
                f"La macro {macro_path!r} no se ejecutó limpiamente "
                f"(ok={bool(ok)}, RunError={code}).",
                f"Macro {macro_path!r} did not run cleanly "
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

        return {
            "mass_g": mass_kg * 1000.0,
            "volume_mm3": volume_m3 * 1.0e9,
            "surface_area_mm2": area_m2 * 1.0e6,
            "center_of_mass_mm": [c / _M_PER_MM for c in cog_m[:3]],
            "density_kg_per_m3": density,
            "principal_moments_g_mm2": [
                m * 1.0e9 for m in moments_kgm2[:3]
            ],
        }

    def get_bounding_box(self) -> dict:
        """Overall axis-aligned bounding box (retry-on-dead-COM).

        Wrapped in `_retry_read`: a pure read, safe to replay once if the COM
        channel died mid-call. Real work lives in `_get_bounding_box_once`.
        """
        return self._retry_read(self._get_bounding_box_once)

    def _get_bounding_box_once(self) -> dict:
        """Overall axis-aligned bounding box of the active part, in mm.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Unions IBody2.GetBodyBox (a 6-tuple xMin,yMin,zMin,
              xMax,yMax,zMax in METERS) over every solid body via the
              existing _iter_bodies helper. NOTE: it's GetBodyBox on
              IBody2 — GetBox is the IFace2 method (different
              interface; conflating them raises AttributeError).
              Verified live against SW 2026 ES. Handles multi-body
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
                x_min = min(x_min, box[0]); y_min = min(y_min, box[1]); z_min = min(z_min, box[2])
                x_max = max(x_max, box[3]); y_max = max(y_max, box[4]); z_max = max(z_max, box[5])
            if body_count == 0:
                raise SolidWorksError(
                    _bilingual(
                        "El ensamble activo no tiene componentes resueltos; "
                        "no hay caja envolvente que medir.",
                        "Active assembly has no resolved components; "
                        "nothing to bound.",
                    )
                )
            if boxed == 0:
                raise SolidWorksError(
                    _bilingual(
                        f"El ensamble tiene {body_count} componente(s) pero "
                        "GetBox no devolvió una caja válida para ninguno.",
                        f"Assembly has {body_count} component(s) but GetBox "
                        "returned no valid box for any of them.",
                    )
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
                    _bilingual(
                        f"GetBodyBox falló para el cuerpo {name!r}: "
                        f"{e!r}.",
                        f"GetBodyBox failed for body {name!r}: {e!r}.",
                    )
                ) from e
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
                _bilingual(
                    "La pieza activa no tiene cuerpos sólidos; no hay "
                    "caja envolvente que medir.",
                    "Active part has no solid bodies; nothing to bound.",
                )
            )
        if boxed == 0:
            raise SolidWorksError(
                _bilingual(
                    f"La pieza tiene {body_count} cuerpo(s) pero "
                    "GetBodyBox no devolvió una caja válida para "
                    "ninguno.",
                    f"Part has {body_count} body(ies) but GetBodyBox "
                    "returned no valid box for any of them.",
                )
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
        and the visual-leak ADVERTENCIA.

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
              a stable 4/4-distinct on SW 2026 ES.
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
        model = self._active_part()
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
                    _bilingual(
                        f"No se pudo capturar la vista {v!r} "
                        f"(SaveAs PNG falló: {reason}). Causa probable: "
                        "SW abrió el diálogo de opciones de imagen, o la "
                        "pieza no está visible. Si persiste, se necesita "
                        "el fallback SaveBMP + _encode_png.",
                        f"Could not capture view {v!r} (SaveAs PNG "
                        f"failed: {reason}). Likely: SW popped the image-"
                        "export options dialog, or the part isn't "
                        "visible. If persistent, the SaveBMP + "
                        "_encode_png fallback is needed.",
                    )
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
    _STANDARD_PLANE_NAMES = {
        "front": ("Alzado", "Front Plane", "Front"),
        "top": ("Planta", "Top Plane", "Top"),
        "right": ("Vista lateral", "Right Plane", "Right"),
    }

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
            selected = any(
                self._select_refplane_with_mark(model, nm, 0)
                for nm in self._STANDARD_PLANE_NAMES[plane]
            )
        if not selected:
            if temp_plane:
                self._delete_temp_plane(model, temp_plane)
            raise SolidWorksError(
                _bilingual(
                    f"No se pudo seleccionar el plano de sección {plane!r}.",
                    f"Could not select the section plane {plane!r}.",
                )
            )
        try:
            mvm = _call(model.ModelViewManager)
            svd = _call(mvm.CreateSectionViewData)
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
                _bilingual(
                    "La vista de sección no está disponible en este binding COM; "
                    "usa list_faces (radio + centroide) para verificar cortes internos.",
                    "Section view is unreachable on this COM binding; use list_faces "
                    "(radius + centroid) to verify internal cuts instead.",
                )
            ) from e
        if not ok:
            if temp_plane:
                self._delete_temp_plane(model, temp_plane)
            raise SolidWorksError(
                _bilingual(
                    "CreateSectionView no activó la sección; usa list_faces.",
                    "CreateSectionView did not enable a section; use list_faces.",
                )
            )
        return temp_plane

    def _disable_section_view(self, model, token) -> None:
        """Remove the active section view + any temporary cut plane. Best-effort."""
        try:
            mvm = _call(model.ModelViewManager)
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

    def hole_wizard(
        self,
        hole_type: str,
        size: str,
        face_centroid_mm: list[float],
        *,
        end_condition: str = "blind",
        depth_mm: float = 0.0,
        thread_class: str = "6H",
    ) -> Feature:
        """Drill a standard ISO Metric tap or counterbore on a face.

        See server.py's @mcp.tool docstring for user-facing semantics.

        Implementation notes:
            - Method: IFeatureManager.HoleWizard5 via DISPID 222 +
              _oleobj_.InvokeTypes. The typelib spec (verified empirically
              against scripts/diag_holewizard4.py) has 27 args with
              EndType as VT_I2 (short int) — late binding silently
              mismarshals; DISPID + InvokeTypes with explicit types is
              the only reliable path.
            - Pre-selection: face at Mark=0 via IFace2.Select4 (NOT
              SelectByID2 — accent-name trap).
            - Multi-position is NOT supported in v1: SW Hole Wizard
              absorbs sketch points but late binding can't reliably
              pre-select them. Each call drops ONE hole at the face's
              centroid. Use add_bolt_circle for multi-hole patterns.
            - Clearance hole_type (swWzdHole=2) is NOT supported in v1:
              all FTI 0..250 silently return None on SW 2026 ES.
              Use add_bolt_circle / extrude_cut for clearance holes.
            - Returns IFeature directly (DISPATCH return). The new
              feature's Spanish name is "Taladro roscado M{size}{n}" for
              tap or "Refrentado para tornillo con cabeza hueca de
              M{size}{n}" for counterbore. _TYPE_MAP maps "HoleWzd" to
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
        valid_sizes = (
            _HOLE_WIZARD_SIZES_TAP if hole_type == "tap"
            else _HOLE_WIZARD_SIZES_COUNTERBORE
        )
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
        if end_condition == "blind" and depth_mm <= 0:
            raise ValueError(
                "depth_mm must be positive when end_condition='blind'"
            )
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

        # --- Pre-call validation: face must be at a body bbox extreme ---
        # along its dominant normal axis. Defensive guard for the
        # "stale list_faces centroid lands on a mid-shaft step face"
        # pattern surfaced by the MCP validation loop (PROPOSED_TOOLS.md
        # entry for flecha_escalonada v3). Cheap, catches a class of
        # user errors with a clear message.
        #
        # NB: this check does NOT catch the SECONDARY truncation surprise
        # in scripts/diag_holewizard_after_cut.py — there the end-face
        # centroid IS at the bbox extreme, yet HoleWizard5 still
        # consumes the entire last step of the shaft. That case is
        # caught by the POST-call bbox-shrink check below.
        try:
            face_box = face.GetBox
            if callable(face_box):
                face_box = face_box()
        except Exception:
            face_box = None
        if face_box is not None and len(face_box) >= 6:
            extents = [
                face_box[3] - face_box[0],
                face_box[4] - face_box[1],
                face_box[5] - face_box[2],
            ]
            dom_axis = extents.index(min(extents))
            face_extreme_m = (face_box[dom_axis] + face_box[dom_axis + 3]) / 2.0
            body_dispatch = None
            for bn, bd in self._iter_bodies(model):
                if bn == body_name:
                    body_dispatch = bd
                    break
            body_box = None
            if body_dispatch is not None:
                try:
                    body_box = body_dispatch.GetBodyBox
                    if callable(body_box):
                        body_box = body_box()
                except Exception:
                    body_box = None
            if body_box is not None and len(body_box) >= 6:
                body_min_m = body_box[dom_axis]
                body_max_m = body_box[dom_axis + 3]
                TOL_M = 0.01 * _M_PER_MM
                is_at_min = abs(face_extreme_m - body_min_m) < TOL_M
                is_at_max = abs(face_extreme_m - body_max_m) < TOL_M
                if not (is_at_min or is_at_max):
                    axis_name = ["X", "Y", "Z"][dom_axis]
                    raise SolidWorksError(
                        _bilingual(
                            f"face_centroid_mm={face_centroid_mm!r} parece "
                            "ser una cara intermedia (transición de "
                            "escalón / cuñero, no cara final del cuerpo). "
                            f"La cara está en {axis_name}="
                            f"{face_extreme_m / _M_PER_MM:.3f}mm pero el "
                            f"cuerpo extremo en {axis_name} es "
                            f"[{body_min_m / _M_PER_MM:.3f}, "
                            f"{body_max_m / _M_PER_MM:.3f}]mm. Re-ejecuta "
                            "list_faces() después del cambio topológico "
                            "más reciente — los centroides cambian cuando "
                            "se agregan cortes intermedios.",
                            f"face_centroid_mm={face_centroid_mm!r} appears "
                            "to be an intermediate step face "
                            "(step-transition or keyway face), not a "
                            f"primary end face. The face sits at "
                            f"{axis_name}={face_extreme_m / _M_PER_MM:.3f}mm "
                            f"but the body extends in {axis_name} from "
                            f"{body_min_m / _M_PER_MM:.3f} to "
                            f"{body_max_m / _M_PER_MM:.3f}mm. Re-fetch "
                            "list_faces() after the most recent topology "
                            "change — centroids shift when intermediate "
                            "cuts are added.",
                        )
                    )

        # Capture the part bbox for the post-call shrink check (see
        # below). Stored in protocol-mm units; whole-part scope so we
        # catch corruption that touches other bodies too.
        bbox_before = self.get_bounding_box()
        bbox_dom_axis = None
        if face_box is not None and len(face_box) >= 6:
            extents = [
                face_box[3] - face_box[0],
                face_box[4] - face_box[1],
                face_box[5] - face_box[2],
            ]
            bbox_dom_axis = extents.index(min(extents))

        # Clear and select the face at Mark=0 — same mechanic as
        # create_sketch_on_face. SW Hole Wizard uses the active selection
        # plus its own UseAutoSelect logic.
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        sel_data = self._make_select_data(model, 0)
        if sel_data is None:
            raise SolidWorksError(
                "Could not create ISelectData for hole_wizard face selection."
            )
        try:
            ok = face.Select4(False, sel_data)
            if callable(ok):
                ok = ok()
        except Exception as e:
            raise SolidWorksError(
                f"IFace2.Select4 failed for face at "
                f"{face_centroid_mm!r}: {e}"
            ) from e
        if not bool(ok):
            raise SolidWorksError(
                f"Could not select face at {face_centroid_mm!r}. "
                "The face may be hidden or outside the current view."
            )

        # Resolve hole-type → SW enum + FTI.
        generic_hole_type, fastener_type_index = _HOLE_TYPE_TO_SW[hole_type]

        # End-condition int (VT_I2 — see _HOLE_WIZARD5_ARGS).
        end_type_int = (
            _SW_END_COND_BLIND if end_condition == "blind"
            else _SW_END_COND_THROUGH_ALL
        )

        # Thread class only applies to tap. Pass empty string for CBORE.
        thread_class_str = thread_class if hole_type == "tap" else ""

        # Depth in meters; 0.0 for through_all.
        depth_m = float(depth_mm) * _M_PER_MM if end_condition == "blind" else 0.0

        fm = model.FeatureManager
        try:
            ret = fm._oleobj_.InvokeTypes(
                _DISPID_HOLE_WIZARD5, 0, 1,
                _HOLE_WIZARD5_RET,
                _HOLE_WIZARD5_ARGS,
                int(generic_hole_type),         # 1  GenericHoleType
                int(_SW_STANDARD_ISO),          # 2  StandardIndex (ISO)
                int(fastener_type_index),       # 3  FTI
                str(size),                       # 4  SSize ("M8" etc.)
                int(end_type_int),              # 5  EndType (VT_I2)
                0.0,                             # 6  Diameter (Toolbox-driven)
                depth_m,                         # 7  Depth (m)
                0.0,                             # 8  Length (slot only)
                0.0, 0.0, 0.0, 0.0,             # 9-12  Value1-4
                0.0, 0.0, 0.0, 0.0,             # 13-16 Value5-8
                0.0, 0.0, 0.0, 0.0,             # 17-20 Value9-12
                str(thread_class_str),           # 21 ThreadClass
                False,                           # 22 RevDir
                True,                            # 23 FeatureScope
                True,                            # 24 AutoSelect
                False,                           # 25 AssemblyFeatureScope
                False,                           # 26 AutoSelectComponents
                False,                           # 27 PropagateFeatureToParts
            )
        except Exception as e:
            raise SolidWorksError(f"HoleWizard5 failed: {e}") from e
        if ret is None:
            raise SolidWorksError(
                f"HoleWizard5 returned None for {hole_type!r} "
                f"size={size!r}. Likely causes: "
                "(1) SOLIDWORKS Toolbox add-in not loaded — enable via "
                "Herramientas > Complementos > SOLIDWORKS Toolbox + "
                "Toolbox Library; "
                "(2) the Toolbox database does not have an ISO entry "
                f"for {size!r} of this type — check the .mdb config; "
                "(3) the face selection didn't propagate to HoleWizard5."
            )

        # --- Post-call bbox-shrink check (rollback on corruption) ---
        # The reproducible failure mode from
        # scripts/diag_holewizard_after_cut.py: HoleWizard5 on the end
        # face of a multi-step shaft consumes the entire last step
        # (e.g., a 10mm tap on a Ø20×40mm tip removes the full 40mm
        # step), regardless of M-size or end_condition. Root cause not
        # isolated — likely a HoleWizard5 + step-boundary interaction in
        # the COM layer. Defense: snapshot the part bbox before the
        # call, compare after, and if the part shrank along the face
        # normal axis by more than (2 * depth_mm + 2)mm OR by more than
        # 1mm along any other axis, undo the feature and raise with
        # diagnostic details. The "2x + 2mm" envelope accommodates the
        # standard tap-pilot extension; legitimate taps stay inside it.
        bbox_after = self.get_bounding_box()
        size_before = bbox_before["size_mm"]
        size_after = bbox_after["size_mm"]
        deltas = [size_after[i] - size_before[i] for i in range(3)]
        depth_for_check = float(depth_mm) if end_condition == "blind" else 0.0
        normal_axis_budget = 2.0 * depth_for_check + 2.0
        offending: list[str] = []
        for i in range(3):
            axis_name = ["X", "Y", "Z"][i]
            budget = normal_axis_budget if i == bbox_dom_axis else 1.0
            if deltas[i] < -budget:
                offending.append(
                    f"{axis_name}: {size_before[i]:.2f} -> {size_after[i]:.2f} "
                    f"(delta {deltas[i]:+.2f}mm, budget {-budget:+.2f}mm)"
                )
        if offending:
            try:
                self.undo()
            except Exception:
                pass  # best-effort rollback; surface the raise either way
            raise SolidWorksError(
                _bilingual(
                    "HoleWizard5 dejó la pieza corrupta — el bbox se "
                    f"redujo más de lo esperado en: {'; '.join(offending)}. "
                    "Causa típica: el llamado en una cara final de una "
                    "flecha multi-escalón consume el último escalón "
                    "entero, independiente de depth_mm. La función "
                    "ejecutó undo para revertir; la pieza vuelve al "
                    "estado anterior. Workaround: para taladros sobre "
                    "escalones finales, usa add_drill_pattern o "
                    "extrude_cut sobre una cara intermedia.",
                    f"HoleWizard5 left the part corrupted — bbox shrank "
                    f"more than expected on: {'; '.join(offending)}. "
                    "Typical cause: calling on the end face of a "
                    "multi-step shaft consumes the entire last step "
                    "regardless of depth_mm. The function ran undo to "
                    "roll back; the part is restored. Workaround: for "
                    "drilled holes on end steps, prefer add_drill_pattern "
                    "or extrude_cut on an intermediate face.",
                )
            )

        import win32com.client
        new_feat = win32com.client.Dispatch(ret)
        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Taladro?" if hole_type == "tap" else "Refrentado?"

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
        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "Barrido?"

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
            raise SolidWorksError(
                "InsertCutSwept5 returned None. Likely causes: "
                "(1) profile sketch isn't closed; (2) path sketch is "
                "invalid; (3) the swept volume doesn't intersect any "
                "existing solid material."
            )

        import win32com.client
        new_feat = win32com.client.Dispatch(ret)
        try:
            feat_name = new_feat.Name
            if callable(feat_name):
                feat_name = feat_name()
            feat_name = str(feat_name)
        except Exception:
            feat_name = "CortarBarrido?"

        return Feature(
            name=feat_name,
            type="cut_sweep",
            dimensions={},
        )

    def _infer_reference_type(
        self, end_condition: str, reference_name: str
    ) -> str:
        """Pick the SelectByID2 Type string for a cut reference entity.

        - up_to_body: always SOLIDBODY.
        - up_to_surface / offset_from_surface: FACE by default; PLANE when the
          name looks like a reference plane (Plano1, Alzado, etc.). The caller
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

    def _feature_from_com(self, model, com_feature) -> Feature | None:
        """Build a Feature dataclass from an IFeature COM handle."""
        try:
            type_str = _call(com_feature.GetTypeName2)
            name = com_feature.Name  # property in any binding
        except Exception:
            return None
        norm_type = _TYPE_MAP.get(type_str, str(type_str).lower())
        if type_str == "ICE":
            # SW 2026 returns "ICE" from GetTypeName2 for BOTH boss- and
            # cut-extrudes built via FeatureExtrusion3 (only the base extrude
            # says "Extrusion"); the v1 GetTypeName still discriminates
            # ("Boss" / "Cut"). Without this, every API-built boss reads as a
            # cut and poisons the verifier heuristics. Verified live SW2026 ES.
            try:
                v1 = _call(com_feature.GetTypeName)
                if v1 in ("Boss", "Extrusion"):
                    norm_type = "boss_extrude"
                elif v1 == "Cut":
                    norm_type = "cut_extrude"
            except Exception:
                pass  # keep the legacy cut_extrude mapping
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
        SW 2026 ES (validation/live_assembly_face_probe.py): returns the body,
        whose faces + normals then read normally. GetBody2 is not a member here
        and GetModelDoc2 hits the same name-invoke wall, so this is the route.
        """
        try:
            ole = com_component._oleobj_
        except Exception:
            return None
        dispid = _DISPID_ICOMPONENT2_GET_BODY
        try:
            dispid = ole.GetIDsOfNames(0, "GetBody")
        except Exception:
            pass
        for did in (dispid, _DISPID_ICOMPONENT2_GET_BODY):
            try:
                # DISPATCH_METHOD (1), VT_DISPATCH return (9, 0), no args.
                raw = ole.InvokeTypes(did, 0, 1, (9, 0), ())
            except Exception:
                continue
            if raw is not None:
                try:
                    import win32com.client.dynamic
                    return win32com.client.dynamic.Dispatch(raw)
                except Exception:
                    return raw
        return None

    def _face_at_position(self, com_component, position: str):
        """Return the IFace whose OUTWARD normal points along the named axis.

        Primary path reads each face's outward unit normal directly via
        IFace2.Normal — host-verified on SW 2026 ES (returns the sense-correct
        outward normal, e.g. [0, -1, 0] for a -Y "bottom" face). This replaces a
        bounding-box-extent heuristic that inferred the normal from the face's
        thinnest box axis; the direct read is robust on featured faces and any
        body whose face boxes aren't cleanly axis-aligned. The old heuristic is
        kept as a fallback for any face whose normal can't be read.

        The component body is fetched via _component_body (DISPID + InvokeTypes —
        late binding can't invoke IComponent2.GetBody by name; this was the root
        cause of the app-test 2026-06-22 assembly-mate failures). Returns None
        when the body can't be reached. Verified live via
        validation/live_assembly_face_probe.py.
        """
        body = self._component_body(com_component)
        if body is None:
            return None
        try:
            faces = body.GetFaces()
        except Exception:
            return None
        if not faces:
            return None

        target_axis, target_sign = _FACE_POSITIONS[position]
        axis_idx = {"X": 0, "Y": 1, "Z": 2}[target_axis]

        # One pass: read each face's outward normal (primary) plus its box (for the
        # extreme-face tie-break and the heuristic fallback).
        face_boxes: list = []
        x_min = y_min = z_min = float("inf")
        x_max = y_max = z_max = float("-inf")
        normal_best = None
        normal_best_score = float("-inf")
        for f in faces:
            try:
                box = f.GetBox
                if callable(box):
                    box = box()
            except Exception:
                box = None
            if box is not None:
                face_boxes.append((f, box))
                x_min = min(x_min, box[0]); y_min = min(y_min, box[1]); z_min = min(z_min, box[2])
                x_max = max(x_max, box[3]); y_max = max(y_max, box[4]); z_max = max(z_max, box[5])
            try:
                n = f.Normal
                if callable(n):
                    n = n()
            except Exception:
                n = None
            if not n or len(n) < 3:
                continue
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
            return normal_best

        # Fallback: original bounding-box-extent heuristic (normals unavailable) —
        # the face's thinnest box axis is its normal; sign from the body centroid.
        if not face_boxes:
            return None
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
        return best_face

    def _component_path(self, com_component) -> str:
        try:
            return str(_call(com_component.GetPathName) or "")
        except Exception:
            return ""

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

        Implementation notes (verified live, SW 2026 ES, chain-link build):
            - IMathUtility.CreateTransform is unreachable on this late
              binding ("Member not found" / write-only property walls), but
              MUTATING an existing IMathTransform works: read Transform2,
              assign its ArrayData (VT_ARRAY|VT_R8 via pywin32 VARIANT
              marshalling of a plain list works), assign the transform back.
            - EditRebuild3 afterwards lets active mates re-solve; the
              post-rebuild pose is the receipt (`moved`) — a FIXED component
              or a fully mate-driven one snaps back, and that is REPORTED,
              never assumed away.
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
            xf.ArrayData = new_data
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
        return {
            "name": component_name,
            "requested_origin_mm": [float(v) for v in origin_mm],
            "origin_mm": after_origin,
            "rotation_rows": after_rotation,
            "moved": moved,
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
        (top-level planes/axes/origin) — reported as "(ensamble)".
        """
        components: tuple[str, str] = ("?", "?")
        distance_mm = None
        angle_deg = None
        try:
            mate2 = _call(com_feat.GetSpecificFeature2)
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
                    comp = _call(ent.ReferenceComponent)
                    if comp is None:
                        cn = "(ensamble)"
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
        ok1 = self._select_by_id2(ext, entity1, _entity_type_hint(entity1), mark=1)
        ok2 = self._select_by_id2(
            ext, entity2, _entity_type_hint(entity2), mark=1, append=True
        )
        if not ok1 or not ok2:
            raise SolidWorksError(
                f"SelectByID2 failed for {entity1!r} or {entity2!r}. "
                "Names are locale-sensitive. Try 'Alzado@Pieza-N@Assembly' for "
                "Front plane, 'Planta@...' for Top, 'Vista lateral@...' for Right "
                "in Spanish-locale SW."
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
                _bilingual(
                    f"No se pudo crear el mate {mate_type_label}: {e}",
                    "Could not create the mate.",
                )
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
                _bilingual(
                    f"No se pudo crear el mate (errorStatus={err_status}). "
                    f"Las dos entidades seleccionadas ({entity1!r}, {entity2!r}) "
                    f"pueden no ser geométricamente válidas para un mate "
                    f"{mate_type_label}.",
                    "Could not create mate. The two selected entities may not "
                    "be geometrically valid for the requested mate type.",
                )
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

        Two earlier approaches failed on this binding (SW 2026 ES, dynamic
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
    token before '@' tells us what kind of entity it is. Default to FACE.
    """
    head = entity_name.split("@", 1)[0].lower()
    if head.startswith("face") or head.startswith("cara"):
        return "FACE"
    if head.startswith("edge") or head.startswith("arista"):
        return "EDGE"
    if head.startswith("vertex") or head.startswith("vertice") or head.startswith("vértice"):
        return "VERTEX"
    # PLANE: matches Spanish ("alzado", "planta", "vista lateral"), English
    # default-plane names ("front plane", "top plane", "right plane"), or any
    # user-named ref-plane via the "plane"/"plano" prefix.
    if (head.startswith("plane") or head.startswith("plano")
            or head in ("alzado", "planta", "vista lateral")
            or head in ("front plane", "top plane", "right plane")):
        return "PLANE"
    if head.startswith("axis") or head.startswith("eje"):
        return "AXIS"
    return "FACE"
