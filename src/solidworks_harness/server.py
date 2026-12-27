"""MCP server entry point.

Exposes the `SolidWorksClient` Protocol surface as MCP tools. The active client is
either `WinComSolidWorksClient` (default — drives a running SolidWorks via COM) or
`MockSolidWorksClient` (set `SOLIDWORKS_HARNESS_USE_MOCK=1` for non-Windows dev).

The live tool catalog (grouped by capability) is generated at module
load from the FastMCP registry — see `_generate_catalog()` and the
`list_capabilities` MCP tool. Module `__doc__` and the MCP `instructions`
preamble are populated at import time so they never go stale.
"""

import contextlib
import functools
import inspect
import math
import sys
from pathlib import Path

from mcp.server.fastmcp import Image

from solidworks_harness.assembly_ir import (
    AssemblyPlan,
    MATE_STEP_TOOLS,
    substitute_placeholders,
)
from solidworks_harness.batch_inputs import (
    read_ops_file,
    resolve_batch_expressions,
    validate_variables,
)
from solidworks_harness.batch_ir import (
    SOURCE_MUTATING_VERBS,
    BatchJobPlan,
)
from solidworks_harness.macro_ir import MacroJobPlan
from solidworks_harness.drawing_ir import (
    DrawingSpec,
    compile_feature_plan,
    expected_size_from_spec,
    reconcile_internal_features,
)
from solidworks_harness.verification import (
    _CUT_BUILT_TYPES,
    _looks_like_section_view,
    characterize_built_feature,
    compare_scalar,
    cylindrical_face_diameters,
    enumerate_bores,
    group_bores,
    has_unresolved_placeholder,
    section_view_for_axis,
    without_fillet_faces,
)
from solidworks_harness.dsl import DslError, compile_dsl
from solidworks_harness.expr import eval_dim_expression
from solidworks_harness.guarded_mcp import GuardedMCP
from solidworks_harness.result_format import install_compact_json
from solidworks_harness.part_index import (
    DocumentOpenInSolidWorks,
    PartIndex,
    ensure_not_open,
    index_folder,
    index_path,
    iter_doc_files,
)
from solidworks_harness.profile_math import closed_profile_properties
from solidworks_harness import catalog
from solidworks_harness.settings import prefer_existing, setting
from solidworks_harness.solidworks import (
    MockSolidWorksClient,
    SolidWorksClient,
    SolidWorksConnectionError,
    SolidWorksError,
    WinComSolidWorksClient,
    _BATCH_ALLOWED_OPS,
    _BATCH_MUTATING_OPS,
    _BATCH_READONLY_OPS,
    _BATCH_SELECTOR_EXCLUSIVE,
    _BATCH_SELECTOR_TOOLS,
    _preflight_batch_ops,
    _selector_edge_indices,
    _selector_face_indices,
    resolve_edge_selector,
    resolve_face_selector,
    _selector_face_centroids,
    _single_face_centroid,
    apply_material_with_alias,
    _ISO_HOLE_BORE_MM,
    _downscale_png_inplace,
    _resolve_views,
    _view_max_px,
)


_CATALOG_HEADER = (
    "solidworks-harness: a local agent harness for SOLIDWORKS, served over MCP. Tools "
    "expose explicit, deterministic operations for parts, assemblies, and "
    "drawings. Model-changing operations should be reviewed and approved before "
    "they are applied."
)


mcp = GuardedMCP("solidworks-harness")


def _cleandoc_on_register(register):
    """Wrap ``mcp.tool`` so each tool's docstring is ``inspect.cleandoc``-ed
    right before FastMCP reads it. FastMCP (mcp 1.27) ships ``fn.__doc__``
    verbatim as the tools/list description; 3.13+ dedents docstrings at
    compile time, 3.10/3.12 keep the source indentation — so without this the
    always-on context (and the per-tool length tests) differ by interpreter.
    Idempotent: ``_append_doc`` output is already clean."""
    @functools.wraps(register)
    def tool(*args, **kwargs):
        decorator = register(*args, **kwargs)

        def register_clean(fn):
            if fn.__doc__:
                fn.__doc__ = inspect.cleandoc(fn.__doc__)
            return decorator(fn)
        return register_clean
    return tool


# Instance attribute shadows the bound method: every @mcp.tool(...) below goes
# through the wrapper.
mcp.tool = _cleandoc_on_register(mcp.tool)
# Token economy: dict/list tool results render to COMPACT JSON text (FastMCP
# pretty-prints with indent=2 — ~30% whitespace that stays in context for the
# rest of the session). One swap of FastMCP's result->text converter; tools/list,
# structuredContent and image results are untouched. Rationale + the mcp version
# it was verified on: solidworks_harness/result_format.py.
install_compact_json()
if setting("USE_MOCK") == "1":
    _real_client = MockSolidWorksClient()
elif setting("USE_ADDIN") == "1":
    # In-process C# add-in backend: routes ported Protocol methods over a local
    # named pipe to the add-in (in-process, early-bound), falling back to the
    # out-of-process COM driver for everything not yet ported. Imported lazily so
    # the dependency (and its pywin32 pipe use) only loads when selected.
    from solidworks_harness.addin_client import PipeAddinSolidWorksClient

    _real_client = PipeAddinSolidWorksClient()
else:
    _real_client = WinComSolidWorksClient()


client = _real_client


def _feature_to_dict(feature) -> dict:
    out = {
        "name": feature.name,
        "type": feature.type,
        "dimensions": feature.dimensions,
    }
    if getattr(feature, "note", None):
        out["note"] = feature.note
    return out


def _require_positive(name: str, value: float) -> None:
    """Guard: raise ValueError unless ``value`` > 0.

    Centralizes the ``<name> must be positive; got <x>`` check repeated across
    the geometry tools. ``name`` is the public-facing arg name for the message,
    passed explicitly so a call keeps its message even when the local variable
    is named differently (e.g. ``cbore_depth`` reported as ``counterbore_depth_mm``)."""
    if value <= 0:
        raise ValueError(f"{name} must be positive; got {value}")


def _require_plane(plane: str) -> None:
    """Guard: raise ValueError unless ``plane`` is a non-empty string.

    Deliberately shallow — accepts any non-empty string so locale-sensitive UI
    names and custom reference planes ("Plane1@Part1") pass
    through; the actual plane resolution happens in create_sketch at the COM
    boundary. The guard only catches the empty/None/non-string footgun before any
    state change."""
    if not isinstance(plane, str) or not plane.strip():
        raise ValueError(f"plane must be a non-empty string; got {plane!r}")


def _reject_unknown_keys(label: str, value: dict, allowed: tuple[str, ...]) -> None:
    """Guard: a misspelled key in a dict argument must fail, not fall back to a
    default the caller never asked for."""
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValueError(f"{label}: unknown key(s) {unknown}; allowed {list(allowed)}")


_MATE_SPEC_KEYS = (
    "type", "entity1_id", "entity2_id", "component2_name", "align",
    "distance_mm", "angle_deg",
)


_FLOAT_NDIGITS = 6


def _compact_floats(obj, ndigits: int = _FLOAT_NDIGITS):
    """Round every float in a JSON-ish payload to ``ndigits`` decimals.

    Token economy: the COM boundary's meters→mm division mints floats like
    ``12.699999999999998`` — ~18 chars of repr where ``12.7`` carries the same
    information, and face/edge enumerations ship a dozen-plus floats per
    entity on EVERY read. 6 decimals is a nanometre in mm — far below SW's
    modeling tolerance — so nothing real is lost. Applied at the SERVER
    serialization boundary only; internal consumers calling ``client.*``
    directly keep full precision.
    """
    if isinstance(obj, float):
        return round(obj, ndigits)
    if isinstance(obj, (list, tuple)):
        return [_compact_floats(v, ndigits) for v in obj]
    if isinstance(obj, dict):
        return {k: _compact_floats(v, ndigits) for k, v in obj.items()}
    return obj


def _mutation_receipt(result: dict) -> dict:
    """Stamp a tool result with a post-mutation receipt (default ON;
    SOLIDWORKS_HARNESS_RECEIPT=0 disables).

    The receipt is ``feature_count`` read from LIVE state AFTER the mutation —
    an independent read a fabricated "success" string cannot keep consistent
    across a sequence. It replaces the
    separate get_active_part_info round-trip per mutator: one in-process COM
    read (~ms) and ~40 chars instead of a full feature-list payload + an extra
    tool call. feature_count ONLY: the mock bbox is a constant and a value edit
    (e.g. modify_dimension) leaves the envelope unchanged, so size carries no
    signal here. Best-effort — a read failure never breaks the mutation it
    reports, and on an active assembly (no part) it simply yields no receipt.

    Also the shared serialization choke point for mutators: results are run
    through ``_compact_floats`` before the receipt is stamped.
    """
    if not isinstance(result, dict):
        return result
    result = _compact_floats(result)
    if setting("RECEIPT", "1") == "0":
        return result
    try:
        part = client.get_active_part_info()
        return {**result, "receipt": {"feature_count": len(part.features)}}
    except Exception:  # noqa: BLE001 — receipt is best-effort, never load-bearing
        return result


def _with_receipt(fn):
    """Wrap a part-geometry mutator so its dict result carries the post-state
    receipt (default ON; SOLIDWORKS_HARNESS_RECEIPT=0 disables). Placed UNDER @mcp.tool()
    so functools.wraps preserves the signature FastMCP introspects for the
    input schema."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _mutation_receipt(fn(*args, **kwargs))

    return wrapper


def _call_tool_function(fn, *args, **kwargs):
    """Call a FastMCP-decorated function in-process."""
    return getattr(fn, "fn", fn)(*args, **kwargs)


@contextlib.contextmanager
def _batch_scope(active_client=None, rebuild: bool = True):
    """Bracket a multi-op composite in the backend's batch-suppression scope so
    SolidWorks does ONE rebuild + redraw at the end instead of one per op (the
    in-process add-in also drops the per-op feature-tree updates). The graphics
    levers live in the add-in / COM driver (begin_batch / end_batch); this just
    opens and always-closes the scope around a `with` block.

    Best-effort by design: if the backend can't batch (mock, or an older add-in),
    begin/end are no-ops and the composite still builds correctly — suppression
    is a performance lever, never a correctness dependency. Errors from
    begin/end are swallowed so a flaky lever can never break a real build.
    """
    target = active_client if active_client is not None else client
    started = False
    begin = getattr(target, "begin_batch", None)
    if callable(begin):
        try:
            begin()
            started = True
        except Exception:  # noqa: BLE001 — suppression is best-effort
            started = False
    try:
        yield
    finally:
        if started:
            end = getattr(target, "end_batch", None)
            if callable(end):
                try:
                    end(rebuild=rebuild)
                except Exception:  # noqa: BLE001
                    pass


def _batched(rebuild: bool = True):
    """Decorator: run a build_* composite inside a batch-suppression scope so its
    internal client.* calls pay ONE rebuild + redraw at the end instead of one per
    op. Ref-counted, so a composite called inside another composite (or inside
    run_feature_plan's scope) nests safely — only the OUTERMOST scope rebuilds.

    rebuild=False for composites that leave a sketch OPEN (build_closed_profile):
    a rebuild would exit the sketch, breaking the "draw, then constrain/extrude"
    contract. When such a composite is nested under a rebuild=True parent, the
    parent's end-of-scope rebuild runs after the sketch is consumed — correct."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with _batch_scope(client, rebuild=rebuild):
                return fn(*args, **kwargs)
        return wrapper
    return deco


def _resolve_selector_edges(selector: dict) -> tuple[list[dict], dict]:
    """Turn a declarative edge selector into concrete (body_name, index) edge
    addresses by reading the live geometry via list_edges() and resolving it with
    the shared pure resolver. Just-in-time and locale-free (it reasons over edge
    geometry, never SW name strings). Returns (edge_indices, match_report). Raises
    if the selector is malformed or matches nothing — never silently fillets the
    wrong edge. (Works on every backend: it builds on list_edges + the existing
    edge_indices addressing, which all backends implement. Shared with the
    in-batch resolution of the Python batch loops.)"""
    return _selector_edge_indices(client, selector)


def _cheap_build_summary() -> dict | None:
    """Cheap post-build envelope — feature count + bbox size + volume, NO
    render. Trust this between
    features and render (capture_views) only at checkpoints / the end. The ONE
    mass-properties read here spares a get_mass_properties call per feature
    group. Best-effort: returns None if nothing's readable yet (e.g. a
    sketch-only batch, no solid body); a sketch left open reports
    sketch_open instead of an untrustworthy volume."""
    out: dict = {}
    try:
        part = client.get_active_part_info()
        out["feature_count"] = len(part.features)
        if len(part.bodies) > 1:
            out["solid_bodies"] = len(part.bodies)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["bbox_size_mm"] = client.get_bounding_box().get("size_mm")
    except Exception:  # noqa: BLE001
        pass
    try:
        mass = client.get_mass_properties()
        if mass.get("sketch_open"):
            out["sketch_open"] = True
        elif isinstance(mass.get("volume_mm3"), (int, float)):
            out["volume_mm3"] = round(float(mass["volume_mm3"]), 3)
    except Exception:  # noqa: BLE001
        pass
    return out or None


def _resolve_face_selector_centroids(selector: dict) -> tuple[list[dict], list, dict]:
    """Resolve a declarative FACE selector to concrete centroids by reading the
    live geometry via list_faces() + the shared pure resolver. Just-in-time and
    locale-free. Returns (matched_faces, centroids, match_report). Raises if the
    selector is malformed or matches nothing."""
    return _selector_face_centroids(client, selector)


# --- Stage 2: parts ---


@mcp.tool()
def get_active_part_info() -> dict:
    """Return metadata about the currently active SolidWorks part.

    Includes the part name, whether it has been modified since open, the list
    of features with their dimensions, and the list of solid bodies (typically
    one per part; multi-body parts have several). Use this to inspect what's
    in the current part before suggesting modifications, and to discover the
    body names you need for extrude_cut's `target_bodies` / `reference_name`
    arguments.
    """
    part = client.get_active_part_info()
    return _compact_floats({
        "name": part.name,
        "is_modified": part.is_modified,
        "features": [
            _feature_to_dict(f)
            for f in part.features
        ],
        "bodies": list(part.bodies),
    })


@mcp.tool()
def modify_dimension(
    feature_name: str, dimension_name: str, new_value_mm: float
) -> dict:
    """Change a single dimension on a feature in the active part or assembly.

    Args:
        feature_name: Exact name of the feature, e.g. "Boss-Extrude1", or a
            mate name ("Distance1") when an assembly is active.
        dimension_name: Exact name of the dimension within the feature, e.g. "D1".
        new_value_mm: New value in millimeters (degrees for angle dims,
            including angle mates).

    Returns the updated feature state.
    """
    feature = client.modify_dimension(feature_name, dimension_name, new_value_mm)
    return _feature_to_dict(feature)


@mcp.tool()
def list_dimensions() -> dict:
    """List ALL dimensions of the active document (find which one to change).

    The discovery step for conversational edits ("make it 5mm longer", "change
    the hole to Ø8"): enumerates every reachable dimension, from features AND
    sketches, with its exact path ("D1@Boss-Extrude1"), current value and
    units. To map the request to the right dimension, match the spoken VALUE
    against the listed values (the 80 length -> the dimension whose value is
    80); on a tie, disambiguate by owner_type or ask. Then pass owner/name
    verbatim to modify_dimension. Read-only.

    Returns: {count, dimensions: [{path, owner, owner_type, name, value,
    units("mm"|"deg")}]}. With an assembly active it lists mate dimensions
    (D1 of distance/angle; owner_type "mate_distance"/"mate_angle");
    component-internal dimensions require opening the part. Caveat (COM):
    dimensions renamed away from D1..Dn are not listed; an angular sketch
    dimension is reported as a length in mm.
    """
    dims = client.list_dimensions()
    return _compact_floats({"count": len(dims), "dimensions": dims})


# --- Lot 1: assemblies + configurations ---


@mcp.tool()
def get_active_assembly_info() -> dict:
    """Return metadata about the currently active SolidWorks assembly.

    Includes assembly name, modified flag, active configuration, all
    configurations, components (top-level only — no sub-assembly recursion),
    and existing mates. Call this before any mate / suppression / configuration
    operation so the LLM knows what entities exist.
    """
    asm = client.get_active_assembly_info()
    return _compact_floats({
        "name": asm.name,
        "is_modified": asm.is_modified,
        "active_config": asm.active_config,
        "configurations": asm.configurations,
        "components": [
            {
                "name": c.name,
                "path": c.path,
                "suppressed": c.suppressed,
                "state": c.state,
                "fixed": c.fixed,
                "origin_mm": c.origin_mm,
                "rotation_rows": c.rotation_rows,
            }
            for c in asm.components
        ],
        "mates": [_mate_to_dict(m) for m in asm.mates],
    })


@mcp.tool()
def insert_component(
    file_path: str,
    x_mm: float = 0.0,
    y_mm: float = 0.0,
    z_mm: float = 0.0,
    config_name: str = "",
) -> dict:
    """Insert a part or sub-assembly into the active assembly at the given XYZ.

    IMPORTANT (mate-or-incomplete): insert_component alone does NOT finish
    the job. The FIRST component in an assembly is auto-fixed, but every
    later component needs ≥1 mate (concentric / coincident / distance, or
    the composites stack_components / add_mate_by_face_position) before the
    assembly is valid. An assembly with floating components is wrong even
    if the iso view looks right. If you can't identify mating entities at
    insert time, call get_active_assembly_info first or ASK the user; don't
    push a floating component. See DESIGN_GUIDE.md for the full
    SKELETON → MATE PLAN → INSERT+MATE → VERIFY loop.

    Args:
        file_path: Absolute path to the .sldprt or .sldasm to insert.
        x_mm, y_mm, z_mm: Insertion point in mm (assembly frame).
        config_name: Source-document configuration to use; empty string uses
            the source's currently active configuration.

    Returns the inserted component's instance metadata.

    Related: add_concentric_mate, add_coincident_mate, add_distance_mate,
    stack_components (3 mates in one call for stacked pairs),
    add_mate_by_face_position (no-entity-name convenience).
    """
    component = client.insert_component(file_path, x_mm, y_mm, z_mm, config_name)
    return {"name": component.name, "path": component.path, "suppressed": component.suppressed}


@mcp.tool()
def move_component(
    component_name: str,
    origin_mm: list[float],
    rotation_rows: list[float] | None = None,
) -> dict:
    """Set a component's pose (drag-equivalent).

    Sets the component's assembly-frame position (and optionally its 3x3
    rotation, row-major) via IComponent2.Transform2, then rebuilds. Use it to
    stage a component at its EXACT pose before creating mates: angle and
    distance mates have two solutions each and capture the branch nearest the
    creation-time pose, so posing first and then mating (see place_and_mate)
    eliminates the mirror-flip failure mode.

    Args:
        component_name: Instance name from get_active_assembly_info.
        origin_mm: [x, y, z] target position of the part origin (mm).
        rotation_rows: Optional 9 row-major 3x3 rotation entries; None keeps
            the current rotation.

    Returns requested vs post-rebuild pose plus `moved` (False = the pose did
    NOT hold; a mate-driven component snaps back on rebuild: report it, don't
    assume) and `fixed` (a fixed component DOES move; it re-anchors at the new
    pose).
    """
    return client.move_component(component_name, origin_mm, rotation_rows)


@mcp.tool()
def place_and_mate(
    component_name: str,
    origin_mm: list[float],
    rotation_rows: list[float] | None = None,
    mates: list[dict] | None = None,
    pose_tolerance_mm: float = 0.1,
) -> dict:
    """Pose a component exactly, THEN create its mates.

    The branch-safe mating recipe: angle/distance mates are bistable (two
    solutions; rebuilds can flip to the mirror). Creating each mate while the
    component already sits at the exact target pose makes the solver capture
    the intended branch. After the mates, the pose is read back and compared
    against the request — `pose_held=False` means a mate pulled the component
    elsewhere (wrong branch / conflicting mate): fix it, don't trust it.

    Args:
        component_name: Instance name from get_active_assembly_info.
        origin_mm / rotation_rows: Exact target pose (see move_component).
        mates: Ordered mate specs, each
            {"type": "coincident"|"concentric"|"distance"|"angle",
             "entity1_id": ..., "entity2_id": ...,
             "component2_name": ...,                # the mate partner
             "align": "ALIGNED"|"ANTIALIGNED",      # optional
             "distance_mm": float, "angle_deg": float}  # per type
        pose_tolerance_mm: Max |Δorigin| per axis for pose_held (default 0.1).

    Returns {pose_before, mates, pose_after, pose_held}.
    """
    # Validate EVERY mate spec before touching the assembly — a malformed spec
    # discovered mid-loop would leave the component moved and earlier mates
    # created (partial mutation with no report of what applied).
    checked: list[tuple[str, str, str, str, str, float | None]] = []
    for i, spec in enumerate(mates or []):
        _reject_unknown_keys(f"mates[{i}]", spec, _MATE_SPEC_KEYS)
        mate_type = (spec.get("type") or "").lower()
        if mate_type not in ("coincident", "concentric", "distance", "angle"):
            raise ValueError(
                "mate type must be coincident/concentric/distance/angle; "
                f"got {spec.get('type')!r} (mates[{i}])"
            )
        e1 = spec.get("entity1_id")
        e2 = spec.get("entity2_id")
        if not e1 or not e2:
            raise ValueError(
                f"mates[{i}] needs entity1_id AND entity2_id"
            )
        comp2 = spec.get("component2_name")
        if not comp2 or comp2 == component_name:
            raise ValueError(
                f"mates[{i}] needs component2_name — the OTHER component of "
                f"the mate (a mate of {component_name!r} to itself is not a "
                "mate)"
            )
        value: float | None = None
        if mate_type == "distance":
            if "distance_mm" not in spec:
                raise ValueError(f"mates[{i}] (distance) needs distance_mm")
            value = float(spec["distance_mm"])
        elif mate_type == "angle":
            if "angle_deg" not in spec:
                raise ValueError(f"mates[{i}] (angle) needs angle_deg")
            value = float(spec["angle_deg"])
        checked.append(
            (mate_type, e1, e2, comp2, spec.get("align", "ALIGNED"), value)
        )

    moved = client.move_component(component_name, origin_mm, rotation_rows)
    created: list[dict] = []
    for mate_type, e1, e2, comp2, align, value in checked:
        if mate_type == "coincident":
            mate = client.add_coincident_mate(component_name, e1, comp2, e2, align)
        elif mate_type == "concentric":
            mate = client.add_concentric_mate(component_name, e1, comp2, e2, align)
        elif mate_type == "distance":
            mate = client.add_distance_mate(
                component_name, e1, comp2, e2, value, align
            )
        else:  # angle
            mate = client.add_angle_mate(
                component_name, e1, comp2, e2, value, align
            )
        created.append(_mate_to_dict(mate))
    # Receipt: the pose must have SURVIVED the mates' re-solve. The second
    # move is idempotent when the pose held; when a mate forces the component
    # elsewhere, the post-rebuild readback exposes it.
    after = client.move_component(component_name, origin_mm, rotation_rows)
    after_origin = after.get("origin_mm")
    pose_held = bool(after_origin) and all(
        abs(after_origin[i] - float(origin_mm[i])) <= pose_tolerance_mm
        for i in range(3)
    )
    return {
        "component": component_name,
        "pose_before": moved,
        "mates": created,
        "pose_after": after,
        "pose_held": pose_held,
        "note": (
            "pose_held=False: a mate pulled the component off the target "
            "pose (wrong branch or conflict); fix before continuing."
            if not pose_held else ""
        ),
    }


@mcp.tool()
def add_concentric_mate(
    component1_name: str,
    entity1_id: str,
    component2_name: str,
    entity2_id: str,
    align: str = "ALIGNED",
) -> dict:
    """Add a concentric mate: aligns the axes of two cylindrical/conical entities.

    Typical use: aligning hole axes (bolt + sleeve, sleeve + shaft, two
    bearings in a housing).

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info (e.g. "bracket_L-1").
        entity1_id, entity2_id: SW entity name strings, e.g. "Face@bracket_L-1@assy"
            (locale-sensitive; copy verbatim from the assembly info response).
        align: "ALIGNED" or "ANTIALIGNED".

    Returns the created mate's metadata.

    Related: add_mate_by_face_position (no-entity-name convenience for
    box-style components), stack_components (3 mates in one call for a
    fully-constrained stacked pair).
    """
    mate = client.add_concentric_mate(component1_name, entity1_id, component2_name, entity2_id, align)
    return _mate_to_dict(mate)


@mcp.tool()
def add_coincident_mate(
    component1_name: str,
    entity1_id: str,
    component2_name: str,
    entity2_id: str,
    align: str = "ALIGNED",
) -> dict:
    """Add a coincident mate between two planar entities (faces or planes).

    Typical use: flange-to-plate face contact, or a sub-assembly's base plane
    against the parent assembly's mounting plane. Same argument shape as
    add_concentric_mate.

    Related: add_mate_by_face_position (no-entity-name convenience),
    stack_components (3 mates in one call).
    """
    mate = client.add_coincident_mate(component1_name, entity1_id, component2_name, entity2_id, align)
    return _mate_to_dict(mate)


@mcp.tool()
def add_distance_mate(
    component1_name: str,
    entity1_id: str,
    component2_name: str,
    entity2_id: str,
    distance_mm: float,
    align: str = "ALIGNED",
) -> dict:
    """Add a distance mate: enforces a fixed offset between two entities.

    Typical use: parallel plate separation, bearing-to-bearing distance on a
    shaft, a controlled gap between components.

    Args:
        distance_mm: The fixed distance to enforce, in millimeters.
        Other args: same as add_concentric_mate.

    Returns the created mate's metadata.

    Related: add_mate_by_face_position (no-entity-name convenience),
    stack_components (3 mates in one call for a fully-constrained pair).
    """
    mate = client.add_distance_mate(
        component1_name, entity1_id, component2_name, entity2_id, distance_mm, align
    )
    return _mate_to_dict(mate)


@mcp.tool()
def add_sketch_chamfer(
    line1_x_mm: float,
    line1_y_mm: float,
    line2_x_mm: float,
    line2_y_mm: float,
    distance_mm: float,
    z_mm: float = 0.0,
) -> dict:
    """Sketch chamfer — cut a sketch corner with a 45° equal-distance chamfer.

    Replaces the vertex where two sketch lines meet with a third, inclined
    line; cleaner than drawing it by hand (a "5×45°" corner callout is
    distance_mm=5).

    Args:
        line1_x_mm, line1_y_mm: A point ON the first line, typically near the
            corner — SW picks the closest segment.
        line2_x_mm, line2_y_mm: A point ON the second line.
        distance_mm: Chamfer distance from the corner along EACH line
            (distance_mm=14 shortens each line by 14 mm and joins them with a
            new 45° line).
        z_mm: Z-coordinate of the points (default 0 — front-plane sketches).

    Returns the chamfer's metadata.

    Requires the sketch in EDIT mode (like add_sketch_dimension). The two
    lines must be ADJACENT (share an endpoint), else SW rejects the chamfer.

    Gotcha: `ISketchManager.CreateChamfer` is not universally reachable in
    this binding. If it fails, draw the chamfer manually with two
    `create_line` calls.

    Related: chamfer (3D edge chamfer, not a sketch corner).
    """
    return client.add_sketch_chamfer(
        line1_x_mm=line1_x_mm,
        line1_y_mm=line1_y_mm,
        line2_x_mm=line2_x_mm,
        line2_y_mm=line2_y_mm,
        distance_mm=distance_mm,
        z_mm=z_mm,
    )


@mcp.tool()
def add_sketch_fillet(
    line1_x_mm: float,
    line1_y_mm: float,
    line2_x_mm: float,
    line2_y_mm: float,
    radius_mm: float,
    z_mm: float = 0.0,
) -> dict:
    """Sketch fillet — round a sketch corner with a tangent arc between two lines.

    Replaces the vertex where two adjacent sketch lines meet with an arc of
    the given radius (an "R3" corner callout is radius_mm=3). Cleaner and more
    exact than drawing the arc with create_arc.

    Args:
        line1_x_mm, line1_y_mm: A point ON the first line (near the corner —
            SW picks the closest segment).
        line2_x_mm, line2_y_mm: A point ON the second line.
        radius_mm: Fillet radius, in mm.
        z_mm: Z-coordinate of the points (default 0 — front-plane sketches).

    Returns the fillet's metadata.

    Requires the sketch in EDIT mode. The two lines must be ADJACENT (share
    an endpoint), else SW rejects the fillet.

    Related: add_sketch_chamfer (45° corner cut); fillet (3D edge round).
    """
    return client.add_sketch_fillet(
        line1_x_mm=line1_x_mm,
        line1_y_mm=line1_y_mm,
        line2_x_mm=line2_x_mm,
        line2_y_mm=line2_y_mm,
        radius_mm=radius_mm,
        z_mm=z_mm,
    )


@mcp.tool()
def add_sketch_dimension(
    entity_x_mm: float,
    entity_y_mm: float,
    value_mm: float,
    text_offset_x_mm: float = 20.0,
    text_offset_y_mm: float = 10.0,
    entity_z_mm: float = 0.0,
) -> str:
    """Sketch dimension — add a driving dimension to the sketch entity at a point.

    Auto-named "D1@Sketch1", "D2@Sketch1", ... (sketch names are
    locale-dependent, e.g. "Sketch1"). Makes a sketch parametric: modify the
    dim in place (modify_dimension) or bind it to a global variable. Typical
    use: after drawing an outline with create_line/create_arc, dimension the
    key segments (A = overall length, B = overall height), then bind them to
    global variables.

    Args:
        entity_x_mm, entity_y_mm, entity_z_mm: A point in the part frame (mm)
            ON the sketch entity to dimension (e.g. a line's midpoint, or a
            point on a circle's perimeter). SW selects the closest sketch
            segment to it.
        value_mm: Desired value, in mm. SW creates the dim at the entity's
            current value; this tool then overrides it to value_mm (the
            geometry updates).
        text_offset_x_mm, text_offset_y_mm: Dim text placement, as an offset
            from the entity point in mm. Cosmetic; defaults (20, 10).

    Returns the dim's full name (e.g. "D1@Sketch1"), usable with
    `modify_dimension(sketch_name, "D1", new_value_mm)` or for binding to a
    global variable via an equation.

    Requires the sketch in EDIT mode — call right after create_sketch /
    create_sketch_on_face and BEFORE extrude_sketch / extrude_cut closes it.

    Gotcha: SW infers the dim TYPE from the selection (line → length,
    circle → diameter, two lines → angle). A point on a circle's perimeter
    gives a diameter dim; to force a type, pick a point clearly on one entity.
    """
    return client.add_sketch_dimension(
        entity_x_mm=entity_x_mm,
        entity_y_mm=entity_y_mm,
        value_mm=value_mm,
        text_offset_x_mm=text_offset_x_mm,
        text_offset_y_mm=text_offset_y_mm,
        entity_z_mm=entity_z_mm,
    )


@mcp.tool()
def add_sketch_relation(
    relation: str, entity_points_mm: list[list[float]]
) -> dict:
    """Sketch relation — constrain one or two segments of the active sketch.

    This is what makes a sketch FULLY DEFINED, so it stops drifting 1-2 mm
    when SolidWorks solves its automatic relations. Typical use: after drawing
    an outline with create_line/create_arc, lock flat edges with
    'horizontal'/'vertical' and add driving dims (add_sketch_dimension) until
    the sketch turns black (fully defined). The dims then stay parametric: a
    change is one modify_dimension call, no rebuild from scratch.

    Args:
        relation: one of "horizontal", "vertical", "coincident", "tangent",
            "equal", "fix". horizontal/vertical/fix take 1 point; coincident/
            tangent/equal take 2.
        entity_points_mm: list of [x, y] (or [x, y, z]) points in mm, each
            lying ON a target sketch segment (the closest segment is picked).

    Returns {relation, constraint, sketch_name, points}.

    Requires the sketch in EDIT mode (call after the geometry, before
    extrude_sketch closes it). No rebuild — locked in on the next exit.

    Related: add_sketch_dimension (driving dims); add_sketch_fillet /
    add_sketch_chamfer (corner geometry).
    """
    return client.add_sketch_relation(
        relation=relation,
        entity_points_mm=entity_points_mm,
    )


@mcp.tool()
def add_global_variable(
    name: str,
    value: float,
    units: str = "mm",
) -> dict:
    """Add a global variable (equation) — a named parameter such as "A", "B", "C".

    Sketch and feature dimensions can reference it through an equation; the
    usual requirement for parametric parts whose A, B, C must change between
    steps without a rebuild.

    Args:
        name: Variable name (LHS of the equation). Cannot contain quotes,
            =, comma, or @. SW convention: short uppercase, e.g. "A", "B".
        value: The numeric value in the specified units.
        units: "mm" (default, length), "deg" (angle), or "raw"
            (dimensionless). SW stores values internally as meters /
            radians; this argument controls the equation suffix and the
            internal conversion.

    Returns dict with: name, value, units, equation (raw SW string like
    '"A" = 81mm'), index (0-based position in the equation table).

    Binding a dim to this variable (equation "D1@Sketch1" = "A") is NOT
    exposed by this tool: `name` rejects dim-paths (@ is forbidden) and
    `value` is numeric by contract. Create dim-binding equations in the SW
    equation editor; the variables declared here (and updated via
    set_global_variable) drive them.

    To change the value later, use `set_global_variable`; do NOT call
    `add_global_variable` again with the same name.

    Related: set_global_variable (modify existing), modify_dimension
    (feature dims only, not global vars).
    """
    gv = client.add_global_variable(name=name, value=value, units=units)
    return _global_variable_to_dict(gv)


@mcp.tool()
def set_global_variable(
    name: str,
    new_value: float,
    units: str | None = None,
) -> dict:
    """Change the value of an existing global variable such as A, B or C.

    Every dimension bound to it via an equation rebuilds automatically. E.g.
    after building with A=10, B=20, C=30, change to A=12, B=22, C=32 before
    reading the new mass.

    Args:
        name: The existing variable name (must already exist).
        new_value: New numeric value in the specified units.
        units: Optional. If omitted, the previously-set units are
            preserved. Pass "mm" / "deg" / "raw" to change unit type.

    Returns the updated GlobalVariable dict.

    Raises ValueError if the variable doesn't exist (call
    add_global_variable first).
    """
    gv = client.set_global_variable(name=name, new_value=new_value, units=units)
    return _global_variable_to_dict(gv)


@mcp.tool()
def add_angle_mate(
    component1_name: str,
    entity1_id: str,
    component2_name: str,
    entity2_id: str,
    angle_deg: float,
    align: str = "ALIGNED",
) -> dict:
    """Add an angle mate: enforces a fixed angle between two entities.

    Typical use: chain-link or hinge articulation, lever/arm angular
    positions, rotated subassembly configurations. Both entities must be
    PLANAR (planar faces or reference planes) or AXES; an angle mate cannot
    be applied between two concentric cylindrical faces.

    Args:
        angle_deg: The fixed angle to enforce, in degrees. Positive rotates
            per SW's right-hand rule about the inferred axis.
        Other args: same as add_concentric_mate.

    Returns the created mate's metadata (including `angle_deg`).

    Gotcha: if both selected entities are coplanar, SW's solver may reject
    the mate (over-defined). Choose entities that share a rotation axis but
    aren't already parallel at angle 0°.

    Related: add_mate_by_face_position (no-entity-name convenience for
    coincident/distance only; angle mates still need entity strings).
    """
    mate = client.add_angle_mate(
        component1_name, entity1_id, component2_name, entity2_id, angle_deg, align
    )
    return _mate_to_dict(mate)


@mcp.tool()
def set_component_suppression(
    component_name: str,
    state: str = "resolved",
    config_scope: str = "this",
    config_names: list[str] | None = None,
) -> dict:
    """Set a component's load state in the active assembly.

    Typical use: suppress/resolve components to build configuration variants
    (with/without options), or use "lightweight" on large assemblies with
    hundreds of fasteners.

    Args:
        component_name: SW component instance name from get_active_assembly_info.
        state: "suppressed" (hidden, excluded from BOM, not loaded),
            "resolved" (fully loaded, default), or "lightweight" (graphics
            only; saves memory in large assemblies, e.g. sub-assemblies with
            100+ fasteners).
        config_scope: "this" (active config only, fast), "all" (every
            configuration in the document), or "specific" (the configs
            listed in config_names).
        config_names: Configuration names; required when config_scope="specific".
            Example: ["Standard", "Premium"] to suppress in those variants only.

    Returns the component's updated state for the active configuration.
    """
    component = client.set_component_suppression(
        component_name,
        config_scope=config_scope,
        config_names=config_names,
        state=state,
    )
    return {
        "name": component.name,
        "path": component.path,
        "suppressed": component.suppressed,
        "state": component.state,
    }


@mcp.tool()
def set_components_suppression(
    component_names: list[str],
    state: str = "suppressed",
    config_scope: str = "this",
    config_names: list[str] | None = None,
) -> dict:
    """Apply the same suppression state to several components in one call.

    Typical use: BOM variant prep ("suppress the 8 bolts the Base variant
    doesn't include"). Faster than looping set_component_suppression: with
    config_scope "all" or "specific" it switches configuration once per
    config and applies every component in that context.

    Args:
        component_names: SW component instance names from
            get_active_assembly_info. Must not be empty. All names are
            validated up front; if any are missing the call raises before
            any change is made.
        state: "suppressed" | "resolved" | "lightweight". Default "suppressed".
        config_scope: "this" | "all" | "specific".
        config_names: Required when config_scope="specific".

    Returns:
        Dict with `count` (number applied), `state` (the applied state),
        and `components` (list of {name, path, suppressed, state}).
    """
    components = client.set_components_suppression(
        component_names,
        state=state,
        config_scope=config_scope,
        config_names=config_names,
    )
    return {
        "count": len(components),
        "state": state,
        "components": [
            {
                "name": c.name,
                "path": c.path,
                "suppressed": c.suppressed,
                "state": c.state,
            }
            for c in components
        ],
    }


@mcp.tool()
def set_mate_suppression(mate_name: str, suppressed: bool) -> dict:
    """Suppress or resume a mate by name.

    Uses: park a wrong-branch mate before recreating it with place_and_mate
    (the pose-then-mate recipe), and clean up after component suppression.
    Note (live-verified 2026-06): on this SW version, suppressing a component
    did NOT mark its mates as suppressed in the enumeration; the snapshot-diff
    below is cheap and covers versions where the cascade does happen.

    Workflow for cascade-aware resume:
        1. Snapshot mates BEFORE suppressing the component:
           `before = {m["name"] for m in get_active_assembly_info()["mates"] if m["suppressed"]}`
        2. Suppress the component, do your work, then resume it.
        3. Snapshot mates AFTER:
           `after = {m["name"] for m in get_active_assembly_info()["mates"] if m["suppressed"]}`
        4. The orphans are `after - before`. For each, call
           `set_mate_suppression(mate_name, suppressed=False)` to restore.

    Args:
        mate_name: SW-assigned mate name from get_active_assembly_info,
            e.g. "Coincident7".
        suppressed: True to suppress, False to resume (resolve).

    Returns the mate's metadata with the new suppressed state.
    """
    mate = client.set_mate_suppression(mate_name, suppressed)
    return _mate_to_dict(mate)


@mcp.tool()
def add_mate_by_face_position(
    component1_name: str,
    face1_position: str,
    component2_name: str,
    face2_position: str,
    mate_type: str = "coincident",
    distance_mm: float = 0.0,
    align: str = "ANTIALIGNED",
) -> dict:
    """Mate two components by face position instead of entity names.

    Convenience: instead of copying locale-sensitive entity names
    ("Face<1>@bracket-1@assy"), name the face by its position on the
    component: "top"/"bottom"/"left"/"right"/"front"/"back". The tool
    resolves the face whose normal points along the requested axis.

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info, e.g. "Part1-5" / "Part1-6".
        face1_position, face2_position: One of "top", "bottom", "left",
            "right", "front", "back", in each component's local frame:
              - top    = +Y (highest Y face)
              - bottom = -Y (lowest Y face)
              - right  = +X       left  = -X
              - back   = +Z       front = -Z (the original sketch face for
                an extrusion in +Z direction).
            For box-style parts inserted at default orientation this matches
            viewport intuition.
        mate_type: "coincident" (parts touch face-to-face) or "distance"
            (parts keep a fixed offset).
        distance_mm: Required for "distance" mates; ignored for "coincident".
        align: "ALIGNED" (face normals same direction; parts overlap) or
            "ANTIALIGNED" (normals opposite; parts touch). Default
            "ANTIALIGNED", the typical stacking intent.

    Example: stack Part1-6 on top of Part1-5:
        add_mate_by_face_position("Part1-5", "top", "Part1-6", "bottom",
                                  mate_type="coincident")
    """
    mate = client.add_mate_by_face_position(
        component1_name, face1_position,
        component2_name, face2_position,
        mate_type=mate_type,
        distance_mm=distance_mm,
        align=align,
    )
    return _mate_to_dict(mate)


@mcp.tool()
def stack_components(
    component1_name: str,
    face1_position: str,
    component2_name: str,
    face2_position: str,
) -> dict:
    """Stack two components fully constrained (3 mates in one call).

    A single face-to-face mate locks only ONE axis; the components stay free
    on the other two. This tool creates three mates: the named faces touch
    AND the components share position on the other two axes. Typical use:
    stacking parts for an assembly fixture, mounting a bushing on a plate,
    aligning parallel plates.

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info.
        face1_position, face2_position: One of "top", "bottom", "left",
            "right", "front", "back". MUST be on opposite ends of the same
            axis (e.g., "top" + "bottom", "left" + "right", "front" + "back").
            Same-direction pairs or different-axis pairs raise ValueError.

    Example — stack block-1 on top of plate-1 (block's bottom touches the
    plate's top, same X and Z position):
        stack_components("block-1", "bottom", "plate-1", "top")

    Returns:
        {count, mates}: `mates` is three Mate dicts in creation order:
        [touching_faces_mate, perp_axis_1_mate, perp_axis_2_mate].
    """
    mates = client.stack_components(
        component1_name, face1_position,
        component2_name, face2_position,
    )
    return {
        "count": len(mates),
        "mates": [_mate_to_dict(m) for m in mates],
    }


@mcp.tool()
def create_configuration(
    name: str, parent: str = "", description: str = ""
) -> dict:
    """Create a new configuration on the active part or assembly.

    A configuration is metadata: it shares the base geometry but can vary
    component/feature suppression and dimension values. It is the v1 path
    for variants (size, options) without duplicating files.

    Args:
        name: New configuration name (must be unique; idempotent if it exists).
        parent: Optional parent configuration name (for derived configs).
        description: Optional description for the configuration.

    Returns the configuration name.

    Gotcha (live-verified): creating the configuration ACTIVATES it; the
    previous config is no longer active. Read active_config before trusting
    later scoped operations, and re-activate the original config if you
    didn't mean to switch.

    Related: build_variant_family (one call to create N configurations that
    vary suppressions and dimensions; use it when the user asks for
    "small/medium/large" or "M6/M8/M10" variants instead of N separate
    create_configuration calls).
    """
    created = client.create_configuration(name, parent, description)
    return {"name": created}


@mcp.tool()
def activate_configuration(name: str) -> dict:
    """Switch the active document to another configuration.

    The switch triggers a rebuild: the suppressions and dimension values
    defined for the target configuration take effect. Useful to check that a
    variant built with build_variant_family looks right before saving.

    Args:
        name: Name of the configuration to activate.

    Returns the previously active configuration name.
    """
    previous = client.activate_configuration(name)
    return {"name": name, "previous_active": previous}


@mcp.tool()
def delete_configuration(name: str) -> dict:
    """Delete a configuration from the active document.

    Component and feature deletion are intentionally not exposed (delete_faces
    adds a healing feature, it deletes none); suppression covers most
    reversible "make this go away" needs. Configurations are the exception
    because they are pure metadata, so deletion can't cascade into broken
    geometry.

    Validates up front that:
        - The configuration exists.
        - It is NOT the active configuration (SW would refuse; activate a
          different one first via activate_configuration).
        - It is NOT the only configuration in the document.

    Use case: clean up obsolete variants after an ECN deprecates them, or
    remove test/scratch configurations from an iteration cycle.

    Args:
        name: The configuration to delete.

    Returns the deleted configuration name on success.
    """
    deleted = client.delete_configuration(name)
    return {"deleted": deleted}


@mcp.tool()
def save_active_document() -> dict:
    """Save the active SolidWorks document (part, assembly or drawing).

    Saves silently (no UI dialogs), like Ctrl+S. Only works if the document
    already has a filename — for a fresh, never-saved document use save_as.

    Returns a dict with:
      - name: document title
      - path: filesystem path of the saved document
      - saved: True if save succeeded
      - errors: bitmask of swFileSaveError_e codes (0 if none)
      - warnings: bitmask of swFileSaveWarning_e codes (0 if none)

    Raises:
      - SolidWorksError if no document is active.
      - SolidWorksError if the active document has never been saved (no
        filename). No dialogs are popped from this tool: call save_as(path)
        to set the filename, or the user must File → Save As in SW first.
    """
    return client.save_active_document()


@mcp.tool()
def save_as(path: str) -> dict:
    """Save the active document to an explicit path (Save As).

    Unlike save_active_document, works on a fresh, never-saved document and
    sets its filename in one call; later save_active_document calls save back
    to this path. Typical use: scripted runs that build a part, save it to a
    user-controlled folder, and hand the path to a downstream step.

    Args:
        path: Absolute file path INCLUDING extension. SolidWorks infers
            the document type from the extension:
                .SLDPRT  parts
                .SLDASM  assemblies
                .SLDDRW  drawings
                .STEP / .IGS / .X_T / .STL  export a copy (a part with no
                         bodies is refused)
            The wrong extension for the active doc type makes SaveAs fail.

    Returns the same dict as save_active_document:
      - name: document title
      - path: filesystem path written to
      - saved: True if save succeeded
      - errors / warnings: swFileSaveError_e / swFileSaveWarning_e, 0 = clean

    Caveats:
      - A missing parent folder is created (mkdir -p) and listed in
        created_dirs; a failed save removes it again.
      - Resolve special folders through Windows or an explicit user-provided
        path. Desktop and Documents locations may be redirected by OneDrive or
        organization policy; do not guess a hard-coded location.

    Example — save a fresh part:
        save_as(r"C:\\CAD\\output\\bracket_v1.SLDPRT")
    """
    return client.save_as(path)


@mcp.tool()
def open_document(path: str) -> dict:
    """Open an existing SolidWorks document by absolute path.

    Loads a saved .SLDPRT / .SLDASM / .SLDDRW, or IMPORTS a neutral file
    (.step .stp .igs .iges .x_t .x_b .sat) as a new unsaved part whose bodies
    have no feature history: change those with move_faces / delete_faces /
    combine_bodies plus normal features. The type is inferred from the
    extension and SW auto-activates the opened doc, so get_active_part_info,
    list_faces, list_edges, etc. operate on it immediately. Use it for
    "modify this saved part": reopen and edit in place, never rebuild from
    scratch.

    Args:
        path: Absolute path INCLUDING the extension, which sets the type:
                .SLDPRT  parts        (swDocPART)
                .SLDASM  assemblies   (swDocASSEMBLY)
                .SLDDRW  drawings     (swDocDRAWING)
            A neutral file adds "imported": True and "bodies" to the result.
            Any other extension → SolidWorksError.

    Returns:
        {
          "name": str,              # doc title (no trailing '*')
          "path": str,              # the path as passed
          "type": "part" | "assembly" | "drawing",
          "opened": True,
          "errors": int,            # swFileLoadError_e bitmask (0 = clean)
          "warnings": int,          # swFileLoadWarning_e bitmask (0 = clean)
        }

    Raises:
        - ValueError if path is empty.
        - SolidWorksError if the file doesn't exist, the extension isn't
          .SLDPRT/.SLDASM/.SLDDRW, or SW returns None (corrupt file, newer SW
          version than the install, type/extension mismatch).

    Caveats:
      - If a document with the same name is already open, SW activates the
        existing one instead of reopening (SW default; not overridden).
      - Desktop and Documents locations may be redirected. Use an explicit
        absolute path instead of assuming a profile-folder layout.

    Example — open a saved part and verify:
        open_document(r"C:\\CAD\\input\\bracket.SLDPRT")
        get_active_part_info()   # name + saved feature tree
    (To refresh after an external edit:
     close_active_document(force=True) → open_document(...).)
    """
    out = client.open_document(path)
    if out.get("warnings", 0) & 128:  # swFileLoadWarning_AlreadyOpen
        out = {**out, "note": "It was already open: this is the copy in SolidWorks, with any "
                              "unsaved changes, not the file on disk."}
    return out


@mcp.tool()
def close_active_document(force: bool = False) -> dict:
    """Close the active document in SolidWorks.

    For iterative flows (build → save_as → close → new_part → rebuild) that
    otherwise pile up open windows and make save_as collide with the open
    file. By default refuses to close a document with unsaved changes;
    force=True discards them silently.

    Args:
        force: False (default) raises if the active document has unsaved
            changes. True silently discards them — use ONLY when the doc
            is disposable (e.g., rebuilding from scratch). Distinct verbs
            under the hood: ISldWorks.CloseDoc for clean docs,
            ISldWorks.QuitDoc for force-discards.

    Returns dict:
        closed: True if the close succeeded.
        name: The document title at the time of close (trailing '*'
            stripped if present).
        was_modified: Whether the document had unsaved changes at the
            moment of close (== True only when force=True was needed).

    Raises:
        - SolidWorksError if no active document.
        - SolidWorksError if the document was dirty and force=False.

    Example — canonical iterative-rebuild flow:
        save_as(r"C:\\CAD\\output\\shaft.SLDPRT")
        close_active_document()        # default: errors if unsaved
        new_part()                     # fresh blank
        # ... rebuild geometry ...

    Example — force-close a throwaway probe:
        close_active_document(force=True)
    """
    return client.close_active_document(force=force)


@mcp.tool()
def new_part(material: str | None = None) -> dict:
    """Create and activate a new, empty part (.SLDPRT) from the default template.

    Use when no part is open or you want a fresh start — geometry tools
    require an active part.

    Args:
        material: Optional — applied right after creation (same path as
            set_material, including its one retry); saves a separate call.

    Returns: {"name": str, "type": "part", "created": True} (+ `material`: the
    applied name; if it was not applied, `material_error` — the part WAS
    created, don't repeat new_part).

    Caveat: requires SolidWorks already running (does NOT launch it). With
    no default part template, falls back to legacy creation.
    """
    out = client.new_part()
    if material is None:
        return out
    out = dict(out)
    try:
        applied = apply_material_with_alias(client, material)
    except (SolidWorksError, ValueError) as e:
        # The part exists — report in-band so the caller doesn't re-create it.
        out["material"] = None
        out["material_error"] = str(e)
        return out
    out["material"] = applied.get("name", material) if isinstance(applied, dict) else material
    if isinstance(applied, dict) and applied.get("requested"):
        out["material_requested"] = applied["requested"]
    return out


@mcp.tool()
def new_assembly() -> dict:
    """Create and activate a new, empty assembly (.SLDASM) from the default template.

    The starting point for inserting components and mates.

    Returns: {"name": str, "type": "assembly", "created": True}

    Caveat: requires SolidWorks already running (does NOT launch it).
    """
    return client.new_assembly()


@mcp.tool()
def undo() -> dict:
    """Undo the LAST SolidWorks step (Ctrl+Z / EditUndo2).

    WARNING: undo is COARSE. It reverses the last SolidWorks step, NOT
    necessarily your last MCP tool call (one tool can be several SW steps, or
    none). It CANNOT recover a closed or lost document (save early instead).
    Verify with capture_views / get_active_part_info afterwards; do NOT chain
    blind undos.

    Returns: {"undone": bool, "note": str} — undone=False means
    SolidWorks showed no change (nothing to undo, or a step it can't undo).
    """
    return client.undo()


@mcp.tool()
def rollback_to_feature(feature_name: str) -> dict:
    """Roll back — move the rollback bar to just BEFORE the named feature.

    Suspends that feature and everything after it. REVERSIBLE: call
    rollback_to_end to restore. The no-deletion way to undo a wrong feature
    (feature deletion is deliberately not exposed, so nothing is destroyed).

    Args:
        feature_name: exact feature name, e.g. "Cut-Extrude1"
            (locale-dependent, e.g. "Cut-Extrude1").

    Returns {rolled_back_to, rollback_index, suspended_count, ok}.

    Related: rollback_to_end (restore); set_component_suppression (the
    assembly-level reversible equivalent); undo (coarse, NOT reversible).
    """
    return client.rollback_to_feature(feature_name)


@mcp.tool()
def rollback_to_end() -> dict:
    """Roll forward — move the rollback bar to the end of the feature tree.

    Restores every feature a prior rollback_to_feature suspended.

    Returns {rolled_back_to: None, ok}.
    """
    return client.rollback_to_end()


# --- Lot 2: sketch primitives & extrusion ---


# Standard planes -> sketch axes in world coordinates, read live from SW 2026
# (ISketch.ModelToSketchTransform): Top's sketch Y is world -Z and Right's
# sketch X is world -Z, the two conventions models most often guess wrong.
_STD_PLANE_SKETCH_AXES = {
    "front": ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0]),
    "top": ([1.0, 0.0, 0.0], [0.0, 0.0, -1.0]),
    "right": ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0]),
}

def _std_plane_axis_mapping(plane_name: str) -> dict | None:
    key = str(plane_name or "").strip().lower()
    axes = _STD_PLANE_SKETCH_AXES.get(key.removesuffix(" plane"))
    if axes is None:
        return None
    return {"sketch_x_world_direction": axes[0], "sketch_y_world_direction": axes[1],
            "sketch_origin_world_mm": [0.0, 0.0, 0.0]}


@mcp.tool()
def create_sketch(plane_name: str) -> dict:
    """Start a new sketch on a named reference plane.

    Args:
        plane_name: 'front' | 'top' | 'right' (the names in your SolidWorks
            UI language also accepted), or a
            user-created plane's exact name.

    Returns the new sketch's name (e.g. "Sketch5"; locale-dependent) and the
    resolved plane name, plus `sketch_axis_mapping` for the three standard
    planes (Top: sketch y = world -Z; Right: sketch x = world -Z). The sketch
    is left in EDIT mode — add geometry, then extrude_sketch to close it.

    Caveat: requires an active part (not an assembly) — see new_part.
    """
    out = client.create_sketch(plane_name)
    mapping = _std_plane_axis_mapping(plane_name)
    if mapping is not None and isinstance(out, dict):
        out = {**out, "sketch_axis_mapping": mapping}
    return out


@mcp.tool()
def edit_sketch(sketch_name: str) -> dict:
    """Reopen an existing sketch to add dimensions, relations or geometry.

    No part rebuild needed: after reopening, add_sketch_dimension /
    add_sketch_relation / create_line behave as on a fresh sketch. Typical
    use: a sketch already parametrized with dims A/B/C needs another edge
    adjusted — reopen it, add/edit, then exit with the next op (extrude etc.)
    to lock the change in.

    Args:
        sketch_name: exact sketch name, e.g. "Sketch1".

    Returns {name, editing: True}. The sketch stays OPEN — you MUST exit it
    (extrude_sketch or another sketch-consuming op) to lock the changes in;
    a rebuild while open exits it (observed on SW 2026).

    Related: create_sketch (new sketch); modify_dimension (drive a named
    dimension without reopening).
    """
    return client.edit_sketch(sketch_name)


@mcp.tool()
def create_rectangle(
    x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
) -> dict:
    """Draw a corner-defined rectangle on the active sketch.

    Args:
        x1_mm, y1_mm: One corner of the rectangle in mm (sketch-local).
        x2_mm, y2_mm: The opposite corner.

    Adds to the sketch started by the most recent create_sketch() call.
    Returns the rectangle's width and height in mm, for verification.

    Example — 50mm × 30mm rectangle starting at the origin:
        create_rectangle(0, 0, 50, 30)

    Caveat: requires an active sketch (create_sketch first). Sketch geometry
    has NO driving dimension — modify_dimension cannot resize the rectangle
    post-hoc; only extrude depth is parametric. To resize, rebuild from a
    fresh part.

    Related: build_rectangular_pocket (sketch + cut in one call for a
    rectangular pocket, the most common use of this primitive).
    """
    return client.create_rectangle(x1_mm, y1_mm, x2_mm, y2_mm)


@mcp.tool()
def create_line(
    x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float
) -> dict:
    """Draw a line on the active sketch.

    Args:
        x1_mm, y1_mm: Start point in mm (sketch-local frame).
        x2_mm, y2_mm: End point.

    Returns the line's geometry (endpoints + length). A building block for
    non-rectangular profiles before extrusion.

    Caveat: requires an active sketch (call create_sketch first). Sketch
    geometry has NO driving dimension — modify_dimension cannot move
    endpoints or resize length post-hoc; only extrude depth is parametric.
    To change the line, rebuild from a fresh part.
    """
    return client.create_line(x1_mm, y1_mm, x2_mm, y2_mm)


@mcp.tool()
def create_spline(points_mm: list[list[float]]) -> dict:
    """Draw a smooth curve through [x, y] points on the active sketch, for
    outlines that are not lines and arcs. Close a profile with lines/arcs whose
    ends match the first and last point exactly.
    """
    return client.create_spline(points_mm)


def _resolve_center_aliases(
    cx_mm: float | None,
    cy_mm: float | None,
    center_x_mm: float | None,
    center_y_mm: float | None,
) -> tuple[float, float]:
    """Accept either `cx_mm`/`cy_mm` (short) or `center_x_mm`/`center_y_mm`
    (long, parallels the composite tools' naming) for sketch-primitive
    centers. Raises ValueError if both names for one axis are passed, or
    if neither is. Returns the resolved `(cx, cy)` pair.

    The long-form names match `add_bolt_circle`, `build_rectangular_pocket`,
    `build_flange_boss`, `build_threaded_boss` — callers mixing primitives
    and composites in one script can use either spelling.
    """
    if cx_mm is not None and center_x_mm is not None:
        raise ValueError(
            "Pass cx_mm OR center_x_mm, not both (they are aliases for the X axis)."
        )
    if cy_mm is not None and center_y_mm is not None:
        raise ValueError(
            "Pass cy_mm OR center_y_mm, not both (they are aliases for the Y axis)."
        )
    cx = cx_mm if cx_mm is not None else center_x_mm
    cy = cy_mm if cy_mm is not None else center_y_mm
    if cx is None:
        raise ValueError("Missing center X: pass cx_mm or center_x_mm.")
    if cy is None:
        raise ValueError("Missing center Y: pass cy_mm or center_y_mm.")
    return cx, cy


@mcp.tool()
def create_circle(
    cx_mm: float | None = None,
    cy_mm: float | None = None,
    radius_mm: float = 0.0,
    *,
    center_x_mm: float | None = None,
    center_y_mm: float | None = None,
    circles: list[list[float]] | None = None,
) -> dict:
    """Draw a circle on the active sketch.

    Args:
        cx_mm, cy_mm: Center point in mm (sketch-local frame). Long-form
            aliases `center_x_mm` / `center_y_mm` accepted (kwarg-only) for
            parity with the composite tools (`add_bolt_circle`,
            `build_rectangular_pocket`, etc.). Pass one name per axis, not
            both.
        radius_mm: Circle radius in mm. Must be positive.
        circles: [[cx, cy, r], ...] — several circles in ONE call, same
            sketch (instead of N create_circle calls). Excludes the single-
            circle args; all validated before drawing. Returns {count,
            circles:[per-circle result]}.

    Returns the circle's center and radius/diameter. Typical uses: bolt
    holes, bearing bores, fillet circles before extruding/cutting.

    Example — 8.5 mm clearance hole at origin (M8 medium per ISO 273):
        create_circle(0, 0, 4.25)
        # or equivalently:
        create_circle(center_x_mm=0, center_y_mm=0, radius_mm=4.25)

    Caveat: requires an active sketch. Sketch geometry has NO driving
    dimension — modify_dimension cannot resize the diameter or move the
    center post-hoc; only extrude depth is parametric. For "make it bigger"
    or "change it to Ø10", rebuild from a fresh part.

    Related: add_bolt_circle (N holes on a bolt circle in one call — use it
    instead of N create_circle + extrude_cut sequences for typical flange /
    bracket bolt patterns).
    """
    if circles is not None:
        if radius_mm or any(
            v is not None for v in (cx_mm, cy_mm, center_x_mm, center_y_mm)
        ):
            raise ValueError("Pass `circles` OR cx/cy/radius_mm, not both.")
        return _create_circles(circles)
    cx, cy = _resolve_center_aliases(cx_mm, cy_mm, center_x_mm, center_y_mm)
    _check_circle_values("create_circle", cx, cy, radius_mm)
    return client.create_circle(cx, cy, radius_mm)


def _check_circle_values(label: str, cx, cy, r) -> None:
    """Reject a non-finite center/radius or a non-positive radius BEFORE the
    backend call — a NaN/inf must never reach the sketch (COM takes it
    silently and the failure surfaces later as an opaque extrude error)."""
    if not all(math.isfinite(v) for v in (cx, cy, r)):
        raise ValueError(f"{label}: center and radius must be finite; got ({cx}, {cy}, {r}).")
    if r <= 0:
        raise ValueError(f"{label}: radius must be positive; got {r}.")


def _create_circles(circles) -> dict:
    """create_circle(circles=...): a server-side loop over the Protocol's
    create_circle — every backend (mock / COM / add-in) stays correct with no
    new Protocol/COM/C# surface, and the MODEL pays one call instead of N.
    Validates the whole list first; the loop runs in one graphics-suppression
    scope (rebuild=False — a rebuild would exit the open sketch)."""
    if not isinstance(circles, list) or not circles:
        raise ValueError("circles must be a non-empty list of [cx, cy, r].")
    spec: list[tuple[float, float, float]] = []
    for i, c in enumerate(circles):
        if (not isinstance(c, (list, tuple)) or len(c) != 3
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in c)):
            raise ValueError(f"circles[{i}] must be a numeric [cx, cy, r]; got {c!r}.")
        try:
            vals = tuple(float(v) for v in c)
        except OverflowError:
            vals = (math.inf, math.inf, math.inf)
        _check_circle_values(f"circles[{i}]", *vals)
        spec.append(vals)
    results: list = []
    with _batch_scope(client, rebuild=False):
        for i, (cx, cy, r) in enumerate(spec):
            try:
                results.append(client.create_circle(cx, cy, r))
            except Exception as e:
                if i == 0:
                    raise
                raise SolidWorksError((f"circles[{i}] failed: {e} — the {i} earlier circle(s) "
                    "are already in the sketch.")) from e
    return {"count": len(results), "circles": results}


@mcp.tool()
def create_arc(
    cx_mm: float | None = None,
    cy_mm: float | None = None,
    radius_mm: float = 0.0,
    start_angle_deg: float = 0.0,
    end_angle_deg: float = 0.0,
    direction: str = "ccw",
    *,
    center_x_mm: float | None = None,
    center_y_mm: float | None = None,
) -> dict:
    """Draw a center-defined arc on the active sketch.

    Center + radius + start/end angles, standard math convention: 0° points
    along the +X sketch axis, angles grow CCW. `direction` picks which of the
    two possible arcs between the endpoints (short or long way around) is
    drawn.

    Args:
        cx_mm, cy_mm: Arc center in mm (sketch-local frame). Long-form
            aliases `center_x_mm` / `center_y_mm` accepted (kwarg-only)
            for parity with the composite tools. Pass one name per axis.
        radius_mm: Arc radius in mm. Must be positive.
        start_angle_deg: Start angle from the +X sketch axis (CCW-positive).
        end_angle_deg: End angle, same convention. Must differ from
            start_angle_deg (use create_circle for full circles).
        direction: "ccw" (default) sweeps counter-clockwise from start to
            end; "cw" sweeps the other way around; "minor" takes whichever is
            under 180° (use it for corner rounds: on the top and right planes one
            sketch axis is mirrored, so cw/ccw read off the model swap). For the
            SAME start/end angles, "ccw" and "cw" sweep opposite ways.
            Quarter-arc from start=180° to end=90°: "cw" → 90° sweep (natural
            quarter), "ccw" → 270° sweep (the long way around). If a
            revolve_sketch after the arc fails, the arc landed on the wrong
            side — flip `direction`.

    Returns dict with center, radius, angles, direction, computed start/end
    XY coords, signed sweep angle, and arc length.

    Typical uses:
        - Slot end-cap when create_slot doesn't fit (e.g. one-ended slot
          with custom radius)
        - 2D fillet between two sketch lines (radius = corner fillet,
          start/end angles set by the line directions)
        - Curved scraper / handle profiles a chevron+slant polygon would
          otherwise approximate

    Example — quarter circle, R=10, from +X axis to +Y axis, CCW:
        create_arc(0, 0, 10, 0, 90)
        # or equivalently:
        create_arc(center_x_mm=0, center_y_mm=0, radius_mm=10,
                   start_angle_deg=0, end_angle_deg=90)

    Example — rounded right end of a horizontal slot (180° arc spanning the
    6mm slot width at x=50):
        create_arc(50, 0, 3, -90, 90)

    Caveat: requires an active sketch (create_sketch or create_sketch_on_face
    first).
    """
    cx, cy = _resolve_center_aliases(cx_mm, cy_mm, center_x_mm, center_y_mm)
    return client.create_arc(
        cx, cy, radius_mm,
        start_angle_deg, end_angle_deg, direction,
    )


@mcp.tool()
def create_slot(
    x1_mm: float, y1_mm: float,
    x2_mm: float, y2_mm: float,
    width_mm: float,
) -> dict:
    """Draw a straight slot on the active sketch.

    A rounded rectangle: (length × width_mm) with semicircular end-caps. The
    center line runs from (x1, y1) to (x2, y2); width_mm is the slot's narrow
    dimension.

    Args:
        x1_mm, y1_mm: One endpoint of the center line.
        x2_mm, y2_mm: The other endpoint.
        width_mm: Slot width (diameter of the round end-caps).

    Typical use: adjustable bolt slots in stamped brackets, typically 1× to
    2× the bolt clearance diameter for ±tolerance.

    Caveat: requires an active sketch. Sketch geometry has NO driving
    dimension — modify_dimension cannot resize the slot width or move
    endpoints post-hoc; only extrude depth is parametric. To resize, rebuild
    from a fresh part.
    """
    return client.create_slot(x1_mm, y1_mm, x2_mm, y2_mm, width_mm)


@mcp.tool()
def create_reference_plane(
    offset_from: str | None = None,
    offset_mm: float = 0.0,
    face_centroid_mm: list[float] | None = None,
    points_mm: list[list[float]] | None = None,
) -> dict:
    """Create a reference plane: parallel to a default plane or a face, or at
    any angle through three points.

    Pass exactly ONE of `offset_from` / `face_centroid_mm` / `points_mm`:

    1. **Default-plane mode** — `offset_from` names a default plane; the new
       plane is parallel to it, offset by offset_mm.

    2. **Face mode** (chained features) — `face_centroid_mm` is an [x, y, z]
       from list_faces(); the new plane is parallel to that face, offset
       along its outward normal. Use case: anchor a sketch above an angled
       bracket flange, on a draft surface, or above a previously-extruded
       boss top.

    3. **Points mode** (angled planes) — `points_mm` = three [x, y, z] model
       points. create_sketch on it returns `sketch_axis_mapping`: where the
       sketch origin and x/y axes lie in the model. Read it before drawing.

    Args:
        offset_from: "front" / "top" / "right" (the names in your SolidWorks
            UI language also accepted).
        offset_mm: Signed distance in mm. Positive = along the source plane's
            normal (or the face's outward normal); negative = opposite. Zero
            is rejected (would produce a coincident plane). Negative offsets
            verified live (2026-06): ±30 from "top" gives mirror-image
            planes. For mate axes, a hole at the part origin +
            create_reference_axis("front","right") is still good practice
            (no custom planes).
        face_centroid_mm: [x, y, z] in mm — face centroid from list_faces().

    Returns the new plane's SW-assigned name (e.g. "Plane1"), parent
    reference, and the signed offset.

    Typical uses:
        - Default-plane: rib offsets, fixture-clearance planes, layer
          references for in-plane mate fixtures.
        - Face mode: counterbore on a flange top, hole pattern offset above
          an angled bracket flange, layer planes anchored to a
          previously-extruded surface.

    Example — sketch plane 25mm above the Front plane:
        create_reference_plane("front", 25.0)

    Example — sketch plane 10mm above the top of a 50×50×20 block (after
    list_faces returns the +Z face's centroid):
        faces = list_faces()
        top = max(
            (f for f in faces if f["normal"] and f["normal"][2] > 0.9),
            key=lambda f: f["centroid_mm"][2],
        )
        create_reference_plane(face_centroid_mm=top["centroid_mm"], offset_mm=10)
    """
    if points_mm is not None:
        return client.create_reference_plane(
            offset_from=offset_from, offset_mm=offset_mm,
            face_centroid_mm=face_centroid_mm, points_mm=points_mm,
        )
    return client.create_reference_plane(
        offset_from=offset_from,
        offset_mm=offset_mm,
        face_centroid_mm=face_centroid_mm,
    )


@mcp.tool()
def create_reference_axis(
    reference_name: str,
    reference_2: str | None = None,
) -> dict:
    """Create a reference axis where two planes intersect (or from one reference).

    Two ways to call:

    1. **Two planes (recommended for v1)** — pass `reference_name` and
       `reference_2` as plane names; the axis is their intersection.
       Verified live for default-plane pairs (front + top, front + right,
       etc.). The most reliable v1 axis source.

    2. **Single reference (limited)** — pass only `reference_name`. Works
       for refplane / refaxis feature names, but face/edge names
       ("Face<n>@Part1") don't resolve in part-document context in this
       binding. Until face introspection ships, prefer the two-plane path.

    **World-axis mapping** (two-plane mode): two default planes through the
    origin intersect along a world axis that depends on the pair:

    | reference_name | reference_2 | World axis returned |
    |----------------|-------------|---------------------|
    | "front"        | "top"       | X (left-right)      |
    | "front"        | "right"     | Y (up-down)         |
    | "top"          | "right"     | Z (in-out)          |

    (Localized plane names map identically.)

    For axisymmetric revolves around world X — the orientation
    `build_stepped_shaft` and `build_revolved_profile` assume, and the same
    call `build_stepped_shaft` makes internally — use **`("front", "top")`**.
    `("front", "right")` returns world Y instead: the revolve sweeps the
    wrong way around and has to be rebuilt.

    Args:
        reference_name: First entity. For two-plane mode, the first plane:
            "front"/"top"/"right" (the names in your SolidWorks
            UI language also accepted), or a custom
            "Plane1" from create_reference_plane.
        reference_2: Second plane for two-plane intersection mode; same
            naming rules as reference_name. None for single-reference mode.

    Returns: {"name": "Axis1", "type": "two_plane_intersection" | "from_one_object"}

    Use case: a rotation axis for circular_pattern when you have no
    cylindrical-face name. Two perpendicular default planes through the
    origin give a perfectly good axis for any feature centered there.

    Example — axis through the part origin (Front + Top intersection), then a
    6-instance circular pattern around it:
        axis = create_reference_axis("front", reference_2="top")
        circular_pattern(["Cut-Extrude1"], axis["name"], count=6)
    """
    return client.create_reference_axis(reference_name, reference_2)


@mcp.tool()
@_with_receipt
def linear_pattern(
    feature_names: list[str],
    direction_reference: str,
    spacing_mm: float,
    count: int,
    reverse: bool = False,
) -> dict:
    """Linear pattern — repeat features along one straight direction.

    Repeats one or more existing features at fixed spacing — the usual
    choice for hole rows, fin arrays, and bolt grids. Single-direction only
    in v1; the second-direction (rectangular grid) variant is deferred
    (rarely used).

    Args:
        feature_names: Names of features to pattern, exact from
            get_active_part_info — e.g. ["Cut-Extrude1"] for a single hole,
            ["Cut-Extrude1", "Boss-Extrude2"] for a hole + boss pair.
        direction_reference: "x" / "y" / "z", an "Axis1"-style name returned by
            create_reference_axis, or a plane (the pattern runs along its
            normal). Edges and sketch lines are not supported.
        spacing_mm: Distance between consecutive instances in mm. Must be
            positive.
        count: Total number of instances INCLUDING the original (must be
            ≥ 2). For 5 holes total, pass count=5 — the original counts as
            instance #1.
        reverse: Flip the pattern direction along the reference. Default
            (False) follows the SW-default direction; pass True if the
            pattern goes the wrong way.

    Returns the new pattern Feature with name (e.g. "LPattern1"), type
    ("linear_pattern"), and dimensions (D1=spacing, Num=count).

    Example — 5 holes spaced 15 mm apart along an existing axis:
        axis = create_reference_axis("Edge<1>@Part1")  # use a long edge
        linear_pattern(["Cut-Extrude1"], axis["name"], spacing_mm=15.0, count=5)
    """
    feature = client.linear_pattern(
        feature_names, direction_reference, spacing_mm, count, reverse,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def mirror_feature(
    feature_names: list[str],
    mirror_plane: str,
    geometry_pattern: bool = True,
) -> dict:
    """Mirror features about a plane or planar face.

    For symmetric brackets, mirrored mounting bosses, and any part where you
    model half and let SW mirror the rest.

    Args:
        feature_names: Names of features to mirror, exact from
            get_active_part_info — e.g. ["Cut-Extrude1"] for a single
            hole, ["Boss-Extrude2", "Cut-Extrude3"] to mirror a boss
            + a hole together.
        mirror_plane: Plane or planar face to mirror about. Accepts:
            - Default plane: "front" / "top" / "right" (the names in your SolidWorks UI language also accepted).
            - User-created reference plane: "Plane1" / "Plane2" etc.
              (returned by create_reference_plane).
            - Planar face name: e.g. "Face<3>@Part1" for a flat face.
        geometry_pattern: Accepted but has no effect yet: SolidWorks' own
            default is used either way.

    Returns the new mirror Feature with name (e.g. "Mirror1") and type
    ("mirror_feature").

    Example — mirror a hole pattern about the part's centerline (Front plane
    in this binding):
        mirror_feature(["Cut-Extrude1", "LPattern1"], "front")
    """
    feature = client.mirror_feature(
        feature_names, mirror_plane, geometry_pattern,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def circular_pattern(
    feature_names: list[str],
    axis_name: str,
    count: int,
    total_angle_deg: float = 360.0,
    equal_spacing: bool = True,
    reverse: bool = False,
) -> dict:
    """Circular pattern — repeat features around an axis.

    Typical uses: bolt circles on flanges, fan blades, gear-tooth blanks,
    dial markings.

    Args:
        feature_names: Names of features to pattern, exact from
            get_active_part_info — e.g. ["Cut-Extrude1"] for one hole.
        axis_name: "x" / "y" / "z" for an axis through the origin, or the
            "Axis1"-style name returned by create_reference_axis.
        count: Total number of instances INCLUDING the original (>= 2).
            For 6 holes around a bolt circle, pass count=6.
        total_angle_deg: Total angular span in degrees. Default 360 (full
            circle, evenly distributed). Smaller values give partial arcs
            (e.g. 180 for a semicircle pattern, 90 for a quarter, 120 for
            three instances spread over a third of a turn).
        equal_spacing: True (default): `total_angle_deg` is the total span,
            divided equally among instances. False: it is the angle BETWEEN
            consecutive instances — for "every 30 degrees, count=N".
        reverse: Flip rotation direction (clockwise vs counter-clockwise
            viewed along the axis).

    Returns the new pattern Feature with name (e.g. "CirPattern1").

    Example — bolt circle of 6 evenly spaced holes around an axis through a
    hole's center:
        axis = create_reference_axis("Face<3>@Cut-Extrude1")
        circular_pattern(["Cut-Extrude2"], axis["name"], count=6)

    Example — 3 ribs over the top half of a flange (180° arc, equal spacing):
        circular_pattern(
            ["Boss-Extrude1"], "Axis1",
            count=3, total_angle_deg=180.0,
        )
    """
    feature = client.circular_pattern(
        feature_names, axis_name, count, total_angle_deg,
        equal_spacing, reverse,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def extrude_sketch(
    depth_mm: float,
    end_condition: str = "blind",
    reverse_direction: bool = False,
    merge: bool = True,
    draft_deg: float = 0.0,
    start_offset_mm: float = 0.0,
) -> dict:
    """Exit the active sketch and extrude it as a boss (solid) feature.

    Args:
        depth_mm: Extrusion depth in mm (must be positive).
        end_condition: "blind" (fixed depth — default), "mid_plane"
            (depth_mm is the TOTAL, centred on the sketch), "up_to_next"
            (stops at the next face that covers the profile, e.g. a boss onto a
            curved wall) or "through_all"; the last two ignore depth_mm.
        draft_deg: Taper. > 0 narrows away from the sketch, < 0 widens.
        start_offset_mm: Start this far from the sketch plane, along the
            extrude direction (< 0: behind it).
        reverse_direction: Flip the extrude direction along the sketch plane
            normal. Default (False) extrudes the SW-default way — +Z for a
            Front-plane sketch in this binding. Pass True to extrude the
            opposite way (e.g. -Z from Front).

            Gotcha — face-anchored sketches: after `create_sketch_on_face`,
            the default extrudes INTO the body (toward the inward normal —
            the cut/pocket case). Pass `reverse_direction=True` for raised
            features (hubs, bosses) — the typical intent on top of a face.
        merge: If True (default), the new boss merges with any existing
            solid it touches. Pass False to keep the new extrusion a SEPARATE
            body — required for back-to-back stacks where two extrudes share
            a face (without merge=False on the second, SW fuses them into one
            body), and for any multi-body workflow where target_bodies must
            address the new body independently.

    Returns the new Feature with name (e.g. "Boss-Extrude1"), type
    ("boss_extrude"), and dimensions. Afterwards the sketch is closed and the
    part has a new solid feature.

    Caveat: the active sketch must contain at least one closed profile (e.g.
    a rectangle from create_rectangle). FeatureExtrusion3 fails if the
    sketch is empty, open, or self-intersecting.

    Failure recovery: the error carries "sketch_state: active=<bool>
    name=<n>"; active=false -> edit_sketch('<n>') before fixing the profile.

    Example — 50×30×5 mm box on the Front plane:
        create_sketch("front")
        create_rectangle(0, 0, 50, 30)
        extrude_sketch(5.0)

    Example — back-to-back blocks (one in +Z, one in -Z) from the same
    Front-plane sketch, kept as TWO separate bodies:
        create_sketch("front"); create_rectangle(0, 0, 30, 30)
        extrude_sketch(20.0)                                       # body in +Z
        create_sketch("front"); create_rectangle(0, 0, 30, 30)
        extrude_sketch(20.0, reverse_direction=True, merge=False)  # body in -Z, separate

    Related: build_flange_boss (sketch + extrude in one call). Use
    revolve_sketch / sweep_sketch / loft_sketches / shell_part for true
    revolve / sweep / loft / shell features — don't approximate with stacked
    extrudes.
    """
    extra = {k: v for k, v in (
        ("draft_deg", draft_deg), ("start_offset_mm", start_offset_mm)) if v}
    feature = client.extrude_sketch(
        depth_mm, end_condition, reverse_direction, merge, **extra,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def extrude_cut(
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
) -> dict:
    """Exit the active sketch and cut (subtract) material from the part.

    Mirrors the SolidWorks Cut-Extrude > Direction 1 panel. Typical uses:
    bolt holes through a bracket, adjustment slots, removing material around
    features.

    Args:
        depth_mm: Cut depth in mm. Required (positive) for end_conditions
            "blind", "mid_plane", and "offset_from_surface" (per-condition
            meaning below). Ignored for the others — pass 0.0 (the default).

        end_condition: One of:
            - "blind" (default): cut a fixed depth on ONE side of the sketch
              plane.
            - "through_all": cut through everything on ONE side of the
              sketch plane. Useful for bolt holes when you don't know the
              body thickness.
            - "through_all_both": cut through everything on BOTH sides of
              the sketch plane. Use when the sketch sits in the middle of a
              body.
            - "mid_plane": cut symmetrically about the sketch plane.
              depth_mm is total — split equally per side. Common for
              keyways, oil grooves, symmetric lightening pockets in cast
              housings and shafts.
            - "up_to_next": cut up to the next surface that intersects the
              cut profile — e.g. in multi-wall weldments / housings where
              the cut should stop at the next inner wall. No depth or
              reference required.
            - "up_to_surface": cut up to a named face or reference plane.
              Requires `reference_name`. Live caveat (SW 2024, this
              binding): FeatureCut4 with T1=UpToSurface accepts FACE
              references but rejects reference planes (returns None even
              with the plane correctly selected at Mark=32). Use a face name
              (e.g. "Face<2>@Part1"). To cut up to a reference plane, use
              "offset_from_surface" with a very small offset, which works
              for both faces and planes.
            - "offset_from_surface": cut up to an offset distance past a
              named face. Requires `reference_name` AND positive depth_mm.
              `offset_reverse` flips which side of the face the offset goes.
            - "up_to_body": cut up to a named solid body. Requires
              `reference_name` (the body name from get_active_part_info
              "bodies"). Common in multi-body weldments and fixture layouts.

        reference_name: Locale-sensitive entity name from
            get_active_part_info — face/plane name (e.g. "Face<2>@Part1",
            "Plane1@Part1") or solid-body name (e.g. "Boss-Extrude1").
            Required when end_condition needs a reference; pass None
            otherwise (conditions that don't accept one reject it — fail
            loud rather than silently ignored).

        target_bodies: Feature Scope. None (default) lets SolidWorks
            auto-select all bodies the cut geometrically intersects. A list
            of body names restricts the cut to exactly those bodies (the SW
            UI's "Selected bodies" mode). Body names come from
            get_active_part_info "bodies". An empty list raises — pass None
            to mean "all".

        offset_reverse: Only meaningful for "offset_from_surface" — flips
            which side of the reference face the offset goes. Ignored for
            all other end conditions.

        reverse_direction: Flip the default direction. Default for a sketch on a
            face: into the body. On a plane: the way extrude_sketch goes (front
            and its offsets +Z, top +Y, right +X); only if that side has no
            material does it cut the other way, and says so in a note. So on a
            plane INSIDE the part, choose the side yourself.

        start_condition: Where the cut BEGINS — "sketch_plane" (default) or
            "offset". "offset" starts the cut start_offset_mm off the sketch
            plane, so a sketch on a real outer face can carve a mid-body BAND
            (start_offset_mm = where it begins, depth_mm = its width with
            end_condition="blind") WITHOUT an interior reference plane (which
            silently makes a zombie sketch).
        start_offset_mm: Offset (mm, >0) from the sketch plane to the cut
            start; only for start_condition="offset". start_flip picks side.
        start_flip: Flip the offset to the other side of the sketch plane.
        draft_deg: Taper. > 0 narrows with depth, < 0 widens.

    Returns the new Feature with name (e.g. "Cut-Extrude1"),
    type ("cut_extrude"), and dimensions.

    Caveat: requires an active sketch whose geometry intersects existing
    solid material. If the sketch is empty/open or misses the body,
    FeatureCut4 fails.

    Failure recovery: the error carries "sketch_state: active=<bool>
    name=<n>"; active=false -> edit_sketch('<n>') before fixing the profile.

    Example — M8 clearance hole through a 5mm bracket:
        create_sketch("front"); create_circle(25, 15, 4.25)
        extrude_cut(5.0, "blind")
    Example — in a 2-body part, cut only through the upper boss:
        extrude_cut(end_condition="through_all",
                    target_bodies=["Boss-Extrude2"])

    Related composites: build_rectangular_pocket (sketch+cut in one call),
    add_bolt_circle (N holes on a bolt circle), linear_pattern (repeat an
    existing seed cut).
    """
    feature = client.extrude_cut(
        depth_mm=depth_mm,
        end_condition=end_condition,
        reference_name=reference_name,
        target_bodies=target_bodies,
        offset_reverse=offset_reverse,
        reverse_direction=reverse_direction,
        start_condition=start_condition,
        start_offset_mm=start_offset_mm,
        start_flip=start_flip,
        **({"draft_deg": draft_deg} if draft_deg else {}),
    )
    return _feature_to_dict(feature)


# =============================================================================
# Edge introspection + edge-break primitives.
#
# Edges in this binding can't be addressed by string name (SelectByID2 with
# type "EDGE" doesn't resolve "Edge<n>@Part1" in part-doc context). The
# LLM-friendly workflow is coordinate-based:
#
#   1. Call list_edges() to get [{index, body_name, type, midpoint_mm, ...}]
#   2. Pick edges by spatial reasoning (length, position, type)
#   3. Pass midpoints back to fillet() / chamfer() — they match midpoints
#      to IEdge handles via _find_edges_by_points.
# =============================================================================


@mcp.tool()
def list_edges(body_name: str | None = None, selector: dict | None = None) -> list[dict]:
    """Enumerate edges of one or all solid bodies; `selector` (fillet's schema)
    returns only the matching ones - use it on big parts.

    Returns one dict per edge with:
        - index: 0-based per body. NOT durable across rebuilds.
        - body_name: which body the edge belongs to.
        - type: "line" | "circle" | "other"
        - midpoint_mm: [x, y, z] in mm. DURABLE reference for fillet/chamfer.
            **None for closed-loop edges (full circles)**: a circle has no
            canonical midpoint. For those, use a `selector` or `edge_indices`.
            Every other edge has one, and it lies ON the edge.
        - length_mm: length along the edge in mm.

    Args:
        body_name: If given, return only edges of that body. Else return
            edges of every solid body in the active part.

    Use case: pre-fillet/pre-chamfer LLM workflow. The LLM enumerates edges,
    reasons spatially ("the four top edges have z=10mm"), then passes
    midpoints to fillet() / chamfer().

    Caveat: in this SolidWorks binding, edges can't be selected by name
    string in part-doc context; coordinate matching is the only durable
    address. Use the midpoint values returned here verbatim; don't
    recompute them in the LLM.

    Example: list every edge in the active part:
        edges = list_edges()
        # edges = [{"index": 0, "body_name": "Boss-Extrude1",
        #           "type": "line", "midpoint_mm": [0, 0, 5], ...}, ...]
    """
    edges = client.list_edges(body_name)
    if selector is not None:
        edges = resolve_edge_selector(edges, selector)
    edges = _compact_floats(edges)
    # Token economy, as in list_faces: these exist on circles and arcs only.
    for e in edges:
        for k in ("center_mm", "radius_mm", "axis"):
            if e.get("type") != "circle" and e.get(k) is None:
                e.pop(k, None)
    return edges


@mcp.tool()
def list_faces(body_name: str | None = None, selector: dict | None = None) -> list[dict]:
    """Enumerate faces of one or all solid bodies; `selector` (move_faces'
    schema) returns only the matching ones - use it on big parts.

    Mirror of list_edges for faces. Returns one dict per face with:
        - index: 0-based per body. NOT durable across rebuilds.
        - body_name: which body the face belongs to.
        - type: "planar" | "cylindrical" | "conical" | "spherical" |
            "other". Informational; addressing is by centroid.
        - centroid_mm: [x, y, z] in mm, the midpoint of the face's
            bounding box. DURABLE reference for create_sketch_on_face.
        - area_mm2: face area in mm² (None if SW didn't expose it).
        - normal: outward normal [nx, ny, nz] for planar faces; None if
            SW didn't expose it. OMITTED on non-planar faces (token
            economy; structurally N/A there).
        - radius_mm, axis, concave: cylindrical faces only; the
            geometry-side bore Ø used by verify_build_report. concave
            True = bore wall, False = outer boss/step face, None =
            unknown. OMITTED on non-cylindrical faces.
        - feature: bore walls only; the feature that cut it (when known).
        - axis_point_mm: a point on the axis, only where the wall goes part of the
            way round (slot ends, rounded corners).
        - box_mm: axis-aligned bounding box [xmin,ymin,zmin,xmax,ymax,
            zmax] in mm (None if SW didn't expose it). Lets
            verify_build_report derive through-vs-blind from geometry
            (is each end of the bore open or closed).

    Args:
        body_name: If given, return only faces of that body. Else
            return faces of every solid body in the active part.

    Use case: chained-feature LLM workflow. The LLM lists faces, reasons
    spatially ("the top face has the largest +Z normal"), passes the
    centroid to create_sketch_on_face, then sketches and extrudes/cuts on it.

    Caveat: per-body face ordering follows SW's internal topology and is
    NOT durable across rebuilds. Re-run list_faces immediately before
    create_sketch_on_face rather than caching centroids across model edits.

    Example: find the top face of a 50x50x20 block (sketched on Front,
    extruded +Z by 20):
        faces = list_faces()
        top = max(
            (f for f in faces if f.get("normal") and f["normal"][2] > 0.9),
            key=lambda f: f["centroid_mm"][2],
        )
        # top["centroid_mm"] = [25.0, 25.0, 20.0]
    """
    faces = client.list_faces(body_name)
    if selector is not None:
        faces = resolve_face_selector(faces, selector)
    faces = _compact_floats(faces)
    # Token economy: drop keys that are structurally N/A for the face type —
    # a null `normal` on a cylinder (or `radius_mm`/`axis` on a plane) is
    # noise, not signal. On the APPLICABLE type an explicit None stays: it
    # means "SW didn't expose it", which the caller must see. Elision happens
    # here at the tool boundary only — internal consumers (feature inventory,
    # verify_build_report) read client.list_faces directly and keep full dicts.
    for f in faces:
        if f.get("type") != "planar" and f.get("normal") is None:
            f.pop("normal", None)
        if f.get("type") != "cylindrical":
            for k in ("radius_mm", "axis", "concave"):
                if f.get(k) is None:
                    f.pop(k, None)
        if f.get("feature") is None:
            f.pop("feature", None)
        # Exact values for the bore inventory, which reports them for holes. Here only a
        # part-round wall needs its axis: its centroid is off to the side.
        sweep = f.pop("sweep_deg", None)
        f.pop("axial_mm", None)
        if sweep is None or sweep > 350:
            f.pop("axis_point_mm", None)
    return faces


@mcp.tool()
def describe_feature(feature_name: str) -> dict:
    """Read a built feature's definition.

    Returns {name, type, found, through, depth_mm, internal, source}. Used by
    verify_build_report to tell a through-hole from a blind one and read its
    depth. The rich path is the in-process add-in (SOLIDWORKS_HARNESS_USE_ADDIN, reads the
    real feature definition); the COM driver degrades to feature-tree dims
    (through/depth may be None — hole-wizard dims aren't exposed over COM).

    Args:
        feature_name: exact feature name from get_active_part_info (verbatim;
            locale-sensitive — never translate it).
    """
    return client.describe_feature(feature_name)


@mcp.tool()
def get_feature_inventory() -> dict:
    """Full feature inventory: one read of EVERY feature in the tree.

    Per feature: name, type, dimensions, plus per-cut detail (kind, through, depth,
    diameter, internal) and the source of each value ('feature' | 'geometry' |
    'addin'). On cuts, unknowns are explicit (through=None over COM, named in
    `unverified`); on non-cut features the N/A cut fields are omitted.
    `occluded:true` cuts cannot be verified by an iso render — check them with
    capture_views(section=...) / list_faces.

    Also returns `bores`: a GEOMETRY-FIRST inventory of every cylindrical bore in
    the solid (Ø, `count` of identical holes with `centers_mm`, axis, through/blind,
    and `split`=True when a slot crosses the bore — a clevis/fork, not a solid-hub
    hole), read from face geometry, not the feature tree; fillets are left out.
    This catches what per-feature detail can't: a split pin hole,
    a bore shared across features, two bores in one cut.

    USE BEFORE modifying any multi-feature part: enumerate every cut, change one,
    re-call, then confirm feature_count + the OTHER features are unchanged. The
    inventory is a contract. Read-only.
    """
    part = client.get_active_part_info()
    try:
        faces = without_fillet_faces(client.list_faces(), part.features)
    except Exception:
        faces = None  # geometry read is advisory; diameter just stays unconfirmed
    try:
        _bb = client.get_bounding_box()
        body_box_mm = list(_bb["min_mm"]) + list(_bb["max_mm"])
    except Exception:
        body_box_mm = None  # advisory; geometric through-detection stays undecided
    pool = cylindrical_face_diameters(faces)
    features_out: list[dict] = []
    cut_count = 0
    unknown_through = 0
    for f in part.features:
        detail = None
        if f.type in _CUT_BUILT_TYPES:
            try:
                detail = client.describe_feature(f.name)
            except Exception:
                detail = None  # describe is advisory; characterize degrades to dims
        char = characterize_built_feature(
            f, feature_detail=detail, face_dia_pool=pool,
            faces=faces, body_box_mm=body_box_mm,
        )
        if char["kind"] == "cut":
            cut_count += 1
            if char["through"] is None:
                unknown_through += 1
        entry = {"name": f.name, "type": f.type, "dimensions": dict(f.dimensions), **char}
        if char["kind"] != "cut":
            # Token economy: on NON-cut features the cut-specific fields are
            # structurally N/A — a null there is noise, not signal. (On cuts an
            # explicit None means UNKNOWN and stays, named in `unverified`.)
            for k in ("through", "depth_mm", "internal", "diameter_mm", "radius_mm"):
                if entry.get(k) is None:
                    entry.pop(k, None)
            if not entry.get("unverified"):
                entry.pop("unverified", None)
            src = entry.get("sources") or {}
            if not any(src.get(k) for k in ("through", "diameter")):
                entry.pop("sources", None)
        features_out.append(entry)
    # Geometry-first bore inventory: what bores actually exist in the solid,
    # derived from face geometry independent of the feature tree. This catches what
    # the per-feature characterization structurally can't — a bore split across the
    # tree, two bores in one feature, or a pin hole modelled through a fork (split).
    bores = enumerate_bores(faces, body_box_mm)
    caveats: list[str] = []
    if unknown_through:
        caveats.append(
            f"{unknown_through} cut(s): through-vs-blind unknown over COM (only the "
            "in-process add-in fills it). Occluded cuts can't be confirmed by an iso "
            "render — use capture_views(section=...) or list_faces."
        )
    split_bores = [b for b in bores if b.get("split")]
    if split_bores:
        caveats.append(_interrupted_bores_note(split_bores))
    if not bores and faces:
        # Only a DEGRADED read earns the caveat: cylindrical bore-candidate
        # faces exist but carry no box_mm. A part with simply no cylindrical
        # faces (plain plate) is healthy — no bores is the right answer.
        starved = [
            f for f in faces
            if isinstance(f, dict)
            and f.get("type") == "cylindrical"
            and f.get("concave") is not False
            and not f.get("box_mm")
        ]
        if starved:
            caveats.append(
                f"bore inventory empty: {len(starved)} cylindrical face(s) carry no "
                "box_mm, so bores can't be read from geometry (live add-in must emit "
                "box_mm in list_faces). through/diameter fall back to the "
                "binding-flaky feature-definition read."
            )
    return _compact_floats({
        "part_name": part.name,
        "feature_count": len(part.features),
        "cut_count": cut_count,
        "features": features_out,
        "bores": group_bores(bores),
        "bodies": list(part.bodies),
        "caveats": caveats,
    })


@mcp.tool()
def create_sketch_on_face(
    face_centroid_mm: list[float] | None = None,
    selector: dict | None = None,
) -> dict:
    """Start a new sketch on a body face.

    Unlike create_sketch (default planes only), this anchors the sketch to a
    face of an existing body. Then draw with create_circle / create_rectangle /
    create_line / create_slot and close with extrude_sketch / extrude_cut, same
    as a default-plane sketch. Typical uses: counterbore on top of a flange,
    hole pattern on a bracket's side face, pocket on a sub-face left by a cut.

    `selector` (recommended) — pick the face by INTENT instead of reading
    list_faces() and copying a centroid, e.g. the top planar face:
        create_sketch_on_face(selector={"filter": {"geom": "planar",
            "normal_axis": "+z"}, "sort": {"axis": "z", "dir": "desc"},
            "pick": "first"})
    Closed schema: filter{geom:planar|cylindrical|conical|spherical|other|any,
    body, normal_axis:+x/-x/+y/-y/+z/-z, axis:x|y|z + at_mm/tol_mm or
    min_mm/max_mm, min_area_mm2/max_area_mm2}, sort{axis:x|y|z|area, dir},
    pick:all|first|last|int|[int]. Must resolve to EXACTLY ONE face (add
    pick:'first' or refine if it matches several). Mutually exclusive with
    face_centroid_mm. The result echoes `selector_matched` {n, sample_points_mm}.

    Args:
        face_centroid_mm: [x, y, z] centroid of the target face in mm — the
            centroid_mm value from list_faces(), verbatim. (Omit when using
            `selector`.)

    Returns:
        - name: the new sketch's SW-assigned name (locale-dependent, e.g.
          "Sketch5").
        - face_centroid_mm: round-trip of the input centroid.
        - body_name: which body the face belongs to.
        - closed_prior_sketch: only if an open sketch was exited first.
        - sketch_axis_mapping: maps sketch (X, Y) to world coords (None for
          cylindrical / non-planar faces), so sketch-local positions convert
          to world without guessing the axis convention (a real failure mode:
          geometry built in the wrong place):
            {"sketch_x_world_direction": [x, y, z],  # unit vector
             "sketch_y_world_direction": [x, y, z],  # unit vector
             "sketch_origin_world_mm": [x, y, z]}    # world coords of sketch (0,0)

    Gotcha — extrude direction after this call: for raised features (hubs,
    bosses), the next `extrude_sketch` needs `reverse_direction=True`. The
    default extrudes INTO the body (toward the inward normal — the cut/pocket
    case).

    Gotcha — sketch axis mapping is NOT intuitive on Y-normal faces: for a
    face with normal +Y or -Y, sketch +Y maps to world ∓Z (opposite sign of
    the normal's Y component). Read `sketch_axis_mapping` BEFORE drawing
    geometry whose world position matters — don't assume sketch +Y = world +Z.

    Failure modes:
        - centroid matches no face within 0.01 mm → raises with a hint to
          re-run list_faces.
        - centroid matches multiple faces → raises listing candidates;
          tighten the coordinate.
        - face hidden / view occluded → IFace2.Select4 returns False;
          reorient the SW view and retry.

    Example — Ø10 hole through the top face of a block:
        sk = create_sketch_on_face(selector=<top planar face — see above>)
        # read sk["sketch_axis_mapping"] before placing geometry
        create_circle(25, 25, 5)
        extrude_cut(end_condition="through_all")
    """
    report = None
    if selector is not None:
        if face_centroid_mm is not None:
            raise SolidWorksError("Do not combine `selector` with face_centroid_mm; use one.")
        matched, centroids, report = _resolve_face_selector_centroids(selector)
        face_centroid_mm = _single_face_centroid(matched, centroids)
    elif face_centroid_mm is None:
        raise SolidWorksError("Pass either face_centroid_mm or a `selector`.")
    result = client.create_sketch_on_face(face_centroid_mm)
    if report is not None and isinstance(result, dict):
        result["selector_matched"] = report
    return result


@mcp.tool()
@_with_receipt
def chamfer(
    edge_midpoints_mm: list[list[float]] | None = None,
    distance_mm: float = 0.0,
    angle_deg: float = 45.0,
    flip: bool = False,
    edge_indices: list[dict] | None = None,
    edge_circles: list[dict] | None = None,
    selector: dict | None = None,
    skip_refused: bool = False,
) -> dict:
    """Chamfer (bevel) one or more edges by distance + angle.

    Edge addressing, the `selector` schema (recommended), `skip_refused`, failure
    modes, and the all-identical-edges-in-ONE-call rule are IDENTICAL to `fillet`
    — see its description. E.g. chamfer every hole rim at the top face (z≈10):
        chamfer(selector={"filter": {"geom": "circle", "axis": "z",
            "at_mm": 10, "tol_mm": 0.5}}, distance_mm=1.0)

    Typical uses: bolt-hole lead-in chamfers, deburred edges on machined
    parts, parting-line breaks on cast housings. Distance-angle only (45° is
    the standard); distance-distance and vertex chamfers are deferred.

    Args:
        edge_midpoints_mm: Optional. List of [x, y, z]: each a midpoint_mm from
            list_edges(), or any point ON the edge away from its ends.
        distance_mm: Chamfer leg length (the distance the chamfer extends
            along the edge's faces). Must be > 0. Typical: 0.3-0.5mm for
            deburr, 1-2mm for bolt-hole lead-ins.
        angle_deg: Angle from the reference face, in (0, 90). Default 45°.
        flip: If True, the angle is measured from the OTHER adjacent face.
            Use it when the default direction goes the wrong way.
        edge_indices: Optional. Edge addressing by (body, index) — required
            for closed-loop circular edges (midpoint_mm is None for those).

    Returns the resulting chamfer feature (name, type="chamfer", dims).
    """
    selector_report = None
    if selector is not None:
        if edge_midpoints_mm or edge_indices or edge_circles:
            raise SolidWorksError("Do not combine `selector` with edge_midpoints_mm/edge_indices/edge_circles; use one.")
        edge_indices, selector_report = _resolve_selector_edges(selector)
    feature = client.chamfer(
        edge_midpoints_mm=edge_midpoints_mm,
        distance_mm=distance_mm,
        angle_deg=angle_deg,
        flip=flip,
        edge_indices=edge_indices,
        edge_circles=edge_circles,
        skip_refused=skip_refused,
    )
    out = _feature_to_dict(feature)
    if selector_report is not None:
        out["selector_matched"] = selector_report
    return out


@mcp.tool()
@_with_receipt
def fillet(
    edge_midpoints_mm: list[list[float]] | None = None,
    radius_mm: float = 0.0,
    tangent_propagation: bool = True,
    edge_indices: list[dict] | None = None,
    edge_circles: list[dict] | None = None,
    selector: dict | None = None,
    skip_refused: bool = False,
) -> dict:
    """Fillet (round) one or more edges with a constant radius.

    Send ALL edges of one radius in ONE call: each extra call rebuilds the part
    (32 edges: 1.6 s together, 32 s one by one).

    `selector` (recommended) — pick edges by INTENT instead of reading
    list_edges() and guessing an index. A closed-schema dict resolved against
    the live geometry, e.g. round every circular edge:
        fillet(selector={"filter": {"geom": "circle"}}, radius_mm=2)
    or the single largest-radius edge:
        fillet(selector={"filter": {"geom": "circle"}, "sort":
            {"axis": "radius", "dir": "desc"}, "pick": "first"}, radius_mm=3)
    Schema: filter{geom:circle|line|arc|other|any, body, radius_mm/radius_tol_mm,
    closed:true (full circles, e.g. hole rims), within_mm:[x0,y0,z0,x1,y1,z1], axis:x|y|z + at_mm/tol_mm or min_mm/max_mm}, sort{axis:x|y|z|radius, dir},
    pick:all|first|last|int|[int]. Mutually exclusive with edge_* args. The
    result echoes `selector_matched` {n, sample_points_mm} so you can sanity-check.

    Typical uses: stress relief on cast/forged parts, deburred machined edges,
    transition radii on stamped reinforcements. Constant radius only in v1;
    variable-radius and full-round fillets are deferred.

    Edge addressing: pass exactly ONE of selector / edge_midpoints_mm /
    edge_indices.

    Args:
        edge_midpoints_mm: Optional. List of [x, y, z]: each a midpoint_mm from
            list_edges(), or any point ON the edge away from its ends.
        radius_mm: Fillet radius. Must be > 0. Typical: 0.5-1mm for machined
            edge softening, 2-5mm for cast-part transitions, R = 0.5-1.5 ×
            wall_thickness for plastic ribs.
        tangent_propagation: If True (default), SW propagates the fillet
            along tangent-continuous neighboring edges. False = strict
            per-edge (each edge gets a separate filleted region).
        edge_indices: Optional. List of {"body_name": str, "index": int}
            from list_edges(), verbatim. Works for ANY edge — required for
            closed-loop circles (disc rims, hole edges, cylinder tops)
            where midpoint_mm is None.
        skip_refused: SolidWorks refuses the whole set over one bad edge. True =
            do every edge it accepts, in as few features as it takes, and name
            the refused ones in `note`. False = all or nothing.

    Returns the resulting fillet feature (name, type="fillet", R1). READ `note`
    if present: SolidWorks can skip some of the edges and still succeed.

    Failure modes:
        - midpoint matches no edge → raises with a hint to re-run list_edges()
        - midpoint matches multiple edges within 0.01mm → raises listing
          candidates
        - edge_indices: unknown body or out-of-range index → raises with the
          available bodies / valid index range
        - radius exceeds adjacent edge lengths → SW silently rejects; we
          surface "no new feature" with a hint
        - the body name shifts after the first fillet ("Boss-Extrude1" →
          "Fillet1"). When filleting N identical-class edges (e.g. all 4
          vertical corner edges of a plate), pass ALL N in ONE call. Batching
          N/2 now + N/2 later addresses the OLD body name on the second call
          and fails with "no new feature"; recover with `undo` + redo as one
          batch.

    Caveat: NOT parametric. Re-radiusing requires deleting the feature and
    re-running; modify_dimension on the fillet feature's "R1" works for
    simple cases.
    """
    selector_report = None
    if selector is not None:
        if edge_midpoints_mm or edge_indices or edge_circles:
            raise SolidWorksError("Do not combine `selector` with edge_midpoints_mm/edge_indices/edge_circles; use one.")
        edge_indices, selector_report = _resolve_selector_edges(selector)
    feature = client.fillet(
        edge_midpoints_mm=edge_midpoints_mm,
        radius_mm=radius_mm,
        tangent_propagation=tangent_propagation,
        edge_indices=edge_indices,
        edge_circles=edge_circles,
        skip_refused=skip_refused,
    )
    out = _feature_to_dict(feature)
    if selector_report is not None:
        out["selector_matched"] = selector_report
    return out


# --- Lot 3, last batch: revolve / shell / material / mass ---


@mcp.tool()
@_with_receipt
def revolve_sketch(
    axis_name: str,
    angle_deg: float = 360.0,
    reverse_direction: bool = False,
    merge: bool = True,
) -> dict:
    """Revolve a closed sketch around an axis (boss revolve).

    The standard SolidWorks workflow for turned parts: shafts, bushings,
    flanges, finials, turned inserts — anything spun on a lathe.

    Args:
        axis_name: "x", "y" or "z" for an axis through the part origin, or the name returned by
            `create_reference_axis` (typically the intersection of two default
            planes through the part origin). The axis must lie in the same
            plane as — or beside — the sketch profile. Profiles that cross the
            axis raise a SW geometry error.
        angle_deg: Sweep angle in degrees, in (0, 360]. Default 360 (full
            revolution) covers the standard turned-part case. Partial angles
            (e.g. 180) suit sectors, half-housings, cams.
        reverse_direction: Flip rotation sense around the axis. Default
            follows SW's natural sense; flip if the body comes out on the
            wrong side of the sketch plane.
        merge: True (default) merges with existing solid material it
            touches. False keeps the revolve as a separate body (multi-body).

    Returns the new revolve feature (type=`boss_revolve`, `D1`=`angle_deg`).

    Caveat: D1 is the sweep ANGLE, not a distance. `modify_dimension` can
    update D1 to retune the angle, but the sketch profile dimensions (the
    turned silhouette itself) are NOT parametric in v1 — same as
    `extrude_sketch` (sketch primitives are draw-once; resizing requires a
    fresh rebuild).

    Example — Ø50mm × 10mm thick disc, full revolution around the Z axis:
        ax = create_reference_axis("front", reference_2="right")
        create_sketch("top")
        create_line(0, 0, 25, 0)         # radius along +X
        create_line(25, 0, 25, 10)       # thickness along +Y
        create_line(25, 10, 0, 10)       # back along the radius
        create_line(0, 10, 0, 0)         # close on the axis
        revolve_sketch(ax["name"])
    """
    feature = client.revolve_sketch(
        axis_name=axis_name,
        angle_deg=angle_deg,
        reverse_direction=reverse_direction,
        merge=merge,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def revolve_cut(
    axis_name: str,
    angle_deg: float = 360.0,
    reverse_direction: bool = False,
) -> dict:
    """Revolve cut: remove material by sweeping a closed profile around an axis.

    Mirror of revolve_sketch, but subtractive. Typical uses: O-ring grooves,
    retaining-ring grooves, bearing cone seats, inner steps on bushings.

    Args:
        axis_name: Axis name from `create_reference_axis`. Same constraints
            as `revolve_sketch.axis_name`.
        angle_deg: Angular sweep in (0, 360]. Default 360 — most revolve cuts
            are full-circle (annular grooves).
        reverse_direction: Flip rotation sense around the axis.

    Returns the new revolve-cut feature (type=`cut_revolve`, `D1`=`angle_deg`).

    Example — Ø3mm O-ring groove on a Ø20 shaft, 5mm from the end:
        # shaft already built via revolve_sketch
        ax = create_reference_axis("front", reference_2="right")
        create_sketch("front")
        create_circle(10, 5, 1.5)        # 1.5mm-radius cross-section
        revolve_cut(ax["name"])
    """
    feature = client.revolve_cut(
        axis_name=axis_name,
        angle_deg=angle_deg,
        reverse_direction=reverse_direction,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def shell_part(
    thickness_mm: float,
    face_centroids_mm: list[list[float]] | None = None,
    outward: bool = False,
    selector: dict | None = None,
) -> dict:
    """Shell the body to a wall thickness, optionally leaving faces open.

    SolidWorks hollows the entire body to the given wall thickness; each
    listed face becomes an opening. Common for cast housings, plastic
    enclosures, and any hollow case with an opening (e.g. "shell it 2 mm,
    leave the top face open").

    `selector` (recommended) — pick the open face(s) by INTENT, e.g. leave
    the top face open: selector={"filter": {"geom": "planar",
    "normal_axis": "+z"}}. Same face-selector schema as create_sketch_on_face
    (filter geom/body/normal_axis/axis/area, sort, pick). May match several
    faces (each becomes an opening). Mutually exclusive with face_centroids_mm.

    Args:
        thickness_mm: Wall thickness in mm. Must be positive and less than
            half the smallest body dimension — SW silently rejects
            thicknesses too large to fit.
        face_centroids_mm: Faces to leave open, as a list of [x, y, z]
            centroids from `list_faces()`. None or [] = closed shell (the
            whole body hollowed, no openings). Each centroid must match a
            real face within 0.01 mm.
        outward: False (default) puts the shell wall INSIDE the original
            surface — the standard hollow-housing intent. True keeps the
            shell outside (offset surface outward) — rare; special cases only.

    Returns the new shell feature (type=`shell`, `D1`=`thickness_mm`).

    Caveat: shell breaks subsequent face-anchored sketches — faces shift to
    the new offset surfaces. Run `shell_part` LATE in the feature tree,
    after all face-anchored bosses/cuts are placed.

    Example — 2mm-walled cup, 50×50×40 mm with the top open:
        create_sketch("front")
        create_rectangle(0, 0, 50, 50)
        extrude_sketch(40)
        faces = list_faces()
        top = max(
            (f for f in faces if f["normal"][2] > 0.9),
            key=lambda f: f["centroid_mm"][2],
        )
        shell_part(2.0, face_centroids_mm=[top["centroid_mm"]])
    """
    report = None
    if selector is not None:
        if face_centroids_mm:
            raise SolidWorksError("Do not combine `selector` with face_centroids_mm; use one.")
        _matched, face_centroids_mm, report = _resolve_face_selector_centroids(selector)
    feature = client.shell_part(
        thickness_mm=thickness_mm,
        face_centroids_mm=face_centroids_mm,
        outward=outward,
    )
    out = _feature_to_dict(feature)
    if report is not None:
        out["selector_matched"] = report
    return out


@mcp.tool()
def set_material(
    name: str,
    database_path: str | None = None,
) -> dict:
    """Set the material on the active part.

    Required before `get_mass_properties` returns a meaningful mass. Maps to
    the SolidWorks "Edit Material…" panel. Standard SW system materials work
    by name; `database_path` lets shop-specific custom .sldmat libraries
    override the system DB.

    Args:
        name: Material name as it appears in the chosen library. Common
            examples (SW system DB):
                - Steels: "AISI 1020", "AISI 1045 Steel", "AISI 4140",
                  "Plain Carbon Steel"
                - Aluminum: "6061-T6 Aluminum", "7075-T6 Aluminum",
                  "AlSi10Mg" (cast / die-cast)
                - Plastics: "Nylon 6/10", "ABS", "PC High Viscosity"
            Names are LOCALE-sensitive: SolidWorks translates them on an
            install in another language: look them up with `list_materials`.
            If a name is not applied, ONE retry uses the catalog's own
            spelling when only case or accents differ (result carries `requested`); no alias -> the error lists
            the closest catalog names.
        database_path: Optional absolute path to a .sldmat material
            database. None (default) uses the SW system database. Pass a
            path to load shop-custom alloys (e.g. specific casting recipes,
            supplier-graded steels not in the system DB). The file must
            exist and end in `.sldmat`.

    Returns: dict with `name`, `applied` (always True on success),
    `previous` (the prior material name or None), `database` (the
    resolved DB path; "" for system).

    Caveat: changing material changes the density, so mass / inertia from
    `get_mass_properties` change. It does NOT change geometry — fillets,
    dimensions, and bodies are unaffected.

    Example — quote a turned shaft:
        set_material("AISI 1045 Steel")
        props = get_mass_properties()
        cost_per_kg = 3.50
        quote = (props["mass_g"] / 1000) * cost_per_kg
    """
    return apply_material_with_alias(client, name, database_path)


@mcp.tool()
def list_materials(
    query: str | None = None,
    database_path: str | None = None,
    limit: int = 200,
) -> dict:
    """List the EXACT material names available on this SolidWorks install.

    Covers the system DBs and any shop-custom .sldmat libraries registered in
    Tools > Options > File Locations. Read-only; needs no open document.

    Material names are locale-sensitive (SolidWorks translates them on an
    install in another language), so guessing fails: call this first, then pass a returned name VERBATIM to `set_material`.

    Args:
        query: Optional substring filter, case- and accent-insensitive
            ("steel" matches "AISI 1045 Steel"). Matches material names
            AND classification names ("steel" returns the whole steel
            family). None returns everything (up to `limit`).
        database_path: Optional absolute path to one .sldmat file to list
            only that database. None (default) lists every DB that
            SolidWorks has registered.
        limit: Max material names returned (default 200). When more match,
            `truncated` is True — narrow with `query`.

    Returns: dict with `databases` (list of {path, classifications:
    {class: [names]}, material_count, matched} — `matched` counts that DB's
    hits BEFORE the cap; {path, error} for an unreadable file), plus
    top-level `matched`, `returned`, `truncated`, `query`.

    Example — find the exact name before assigning:
        list_materials(query="1045")   # → "AISI 1045 Steel, cold drawn", ...
        set_material("AISI 1045 Steel, cold drawn")
    """
    return client.list_materials(
        query=query, database_path=database_path, limit=limit
    )


@mcp.tool()
def get_mass_properties() -> dict:
    """Read the mass properties of the active part OR assembly. Read-only.

    Covers mass, volume, surface area, center of mass, density and principal
    moments of inertia; works on both document types.

    Returns a dict in mm-native units:
        - mass_g (float): total mass in grams.
        - volume_mm3 (float): total volume in mm³.
        - surface_area_mm2 (float): total surface area in mm².
        - center_of_mass_mm (list[float], 3): [x, y, z] of the center of
          mass in the part frame (mm).
        - density_kg_per_m3 (float): density in kg/m³, the SW canonical
          density unit, NOT mm-converted.
        - principal_moments_g_mm2 (list[float], 3): [Ixx, Iyy, Izz] in
          g·mm² about the centroid.

    Caveat: mass is only meaningful once a material is set. SW's "Default
    Material" returns mass_g=0 (no density assigned); call `set_material`
    first if the part has no material. `sketch_open: True` (+ warning) = a
    sketch was in edit mode; exit it and re-read before trusting the numbers.

    Common uses:
        - Quoting: mass_g × material price/kg.
        - Lightweighting: measure mass before/after a shell, targeting a
          mass reduction without dropping below the stiffness threshold.
        - Inertia for dynamic analysis: principal_moments_g_mm2.

    Example: quote a turned shaft:
        set_material("AISI 1045 Steel")
        props = get_mass_properties()
        cost = (props["mass_g"] / 1000) * 3.50  # USD/kg
    """
    return _compact_floats(client.get_mass_properties())


@mcp.tool()
def get_bounding_box() -> dict:
    """Overall axis-aligned bounding box of the active part OR assembly, in mm.

    Read-only; does not modify the document.

    Returns a dict in mm-native units (part frame):
        - min_mm (list[float], 3): [x, y, z] of the minimum corner.
        - max_mm (list[float], 3): [x, y, z] of the maximum corner.
        - size_mm (list[float], 3): [dx, dy, dz] overall extents
          (max − min), the part's bounding-box footprint.
        - center_mm (list[float], 3): [x, y, z] box center ((min + max) / 2).

    Unions the bounding boxes of every solid body, so multi-body parts
    report the combined envelope.

    Common uses:
        - Stock selection: size_mm gives the minimum bar / plate / billet
          the part fits in.
        - Post-build sanity check: confirm the overall dimensions match the
          intent BEFORE trusting the feature tree (cheap verification, no
          screenshot needed).
        - Nesting / fixturing envelope.

    Example: verify a plate's footprint:
        bbox = get_bounding_box()
        assert abs(bbox["size_mm"][0] - 100) < 0.5  # expected 100mm wide
    """
    return _compact_floats(client.get_bounding_box())


def _capture_report_views(view_names: list[str]) -> list[str]:
    """Bundled end-of-build render for the verify_* reports: capture the
    named views and apply the same long-edge cap as the capture_views tool
    (token economy). The ONE copy of the report-render policy."""
    paths = client.capture_views(views=view_names, with_dims=False)
    for _p in paths:
        _downscale_png_inplace(_p, _view_max_px())
    return paths


def _volume_evidence(measured_mm3: float | None, expected_mm3: float | None) -> dict | None:
    """Order-of-magnitude volume comparison. Evidence only: never a verdict."""
    if measured_mm3 is None or expected_mm3 is None or expected_mm3 <= 0:
        return None
    ratio = measured_mm3 / expected_mm3
    return {
        "measured_mm3": measured_mm3,
        "expected_mm3": expected_mm3,
        "ratio": round(ratio, 4),
        "within_order_of_magnitude": 0.1 <= ratio <= 10.0,
    }


def _compute_bbox_verdict(
    measured_size_mm: list[float],
    expected_size_mm: list[float],
    tolerance_mm: float = 0.5,
    tolerance_pct: float = 1.0,
    match_by: str = "sorted",
    measured_volume_mm3: float | None = None,
    expected_volume_mm3: float | None = None,
) -> dict:
    """Pure verdict math for verify_against_spec (no COM — unit-testable).

    Compares three measured extents against three expected extents within a
    per-axis band = max(tolerance_mm, expected * tolerance_pct/100).

    match_by:
      - "sorted" (default): compare extents sorted descending. Which size_mm
        axis maps to which physical dimension depends on the build orientation
        (sketch plane + revolve axis), so positional comparison false-FAILs a
        correctly-built but differently-oriented part. Sorted compares "the
        three sizes" regardless of axis assignment.
      - "positional": axis-for-axis (only when the caller knows orientation).

    Volume (if both measured + expected given) is an ORDER-OF-MAGNITUDE sanity
    check only and NEVER flips the verdict — a legitimate fillet/chamfer shifts
    volume a few percent, and failing on that trains users to ignore the gate
    (alarm fatigue). It only adds a warning caveat when off by >10x.
    """
    if len(measured_size_mm) != 3 or len(expected_size_mm) != 3:
        raise ValueError(
            "measured_size_mm and expected_size_mm must each have 3 values."
        )
    meas = [float(v) for v in measured_size_mm]
    exp = [float(v) for v in expected_size_mm]
    if match_by == "sorted":
        meas_cmp = sorted(meas, reverse=True)
        exp_cmp = sorted(exp, reverse=True)
    elif match_by == "positional":
        meas_cmp, exp_cmp = meas, exp
    else:
        raise ValueError(
            f"match_by must be 'sorted' or 'positional', got {match_by!r}."
        )

    per_axis = []
    all_pass = True
    for e, m in zip(exp_cmp, meas_cmp):
        tol = max(tolerance_mm, abs(e) * tolerance_pct / 100.0)
        delta = m - e
        ok = abs(delta) <= tol
        all_pass = all_pass and ok
        per_axis.append({
            "expected": e, "measured": m,
            "delta_mm": round(delta, 4), "tol_mm": round(tol, 4), "pass": ok,
        })

    result = {
        "ok": all_pass,
        "verdict": "PASS" if all_pass else "FAIL",
        "match_by": match_by,
        "measured_size_mm": meas,
        "expected_size_mm": exp,
        "per_axis": per_axis,
    }

    volume = _volume_evidence(measured_volume_mm3, expected_volume_mm3)
    if volume is not None:
        result["volume"] = volume

    caveats = [
        ("Bounding box does NOT catch: a feature at the wrong location with "
            "matching size, wrong topology (solid vs shell), or errors that "
            "preserve the envelope (e.g. a too-short cone offset by a longer "
            "body)."),
        ("ADVISORY check: confirms overall size, not full correctness. Always "
            "keep a human in the loop."),
    ]
    if "volume" in result and not result["volume"]["within_order_of_magnitude"]:
        caveats.insert(0, ("Volume outside order-of-magnitude band — possible unit error "
            "(mm vs in) or a missing/extra feature."))
    result["caveats"] = caveats

    fails = [a for a in per_axis if not a["pass"]]
    if all_pass:
        result["message"] = "Size within tolerance."
    else:
        worst = max(fails, key=lambda a: abs(a["delta_mm"]))
        result["message"] = (f"Size FAIL: expected {worst['expected']}mm, measured "
            f"{worst['measured']}mm (Δ{worst['delta_mm']}mm > "
            f"±{worst['tol_mm']}mm) on {len(fails)} axis(es).")
    return result


@mcp.tool()
def verify_against_spec(
    expected_size_mm: list[float],
    tolerance_mm: float = 0.5,
    tolerance_pct: float = 1.0,
    expected_volume_mm3: float | None = None,
    match_by: str = "sorted",
) -> dict:
    """Verify the built part's SIZE against the drawing spec.

    ADVISORY — the first independent ground-truth check in the loop: measures
    the built solid (get_bounding_box) and compares it numerically, within
    tolerance, against the dimensions you transcribed from the drawing. Turns
    a dimensionless visual "looks right" into a hard envelope assertion,
    catching the most common and most invisible error: right shape, wrong
    size.

    Args:
        expected_size_mm: three expected extents [a, b, c] in mm, in ANY
            order (with match_by="sorted").
        tolerance_mm: minimum band per axis (default 0.5mm).
        tolerance_pct: relative band per axis; max(mm, pct) is used. Default 1%.
        expected_volume_mm3: optional — order-of-magnitude volume check ONLY
            (never changes the verdict, so legitimate chamfers/fillets cause
            no false failures). Useful to catch unit errors.
        match_by: "sorted" (default, orientation-robust) or "positional".

    Returns dict: {ok, verdict PASS/FAIL, per_axis (deltas), measured_size_mm,
    volume?, caveats[], message, bbox}. READ the caveats: the box cannot see
    same-size features in the wrong location, wrong topology, or
    envelope-preserving errors. It is one oracle among several, not proof of
    correctness.
    """
    bbox = client.get_bounding_box()
    measured_volume = None
    if expected_volume_mm3 is not None:
        try:
            measured_volume = client.get_mass_properties().get("volume_mm3")
        except Exception:
            measured_volume = None  # volume is advisory; never block on it
    result = _compute_bbox_verdict(
        measured_size_mm=bbox["size_mm"],
        expected_size_mm=expected_size_mm,
        tolerance_mm=tolerance_mm,
        tolerance_pct=tolerance_pct,
        match_by=match_by,
        measured_volume_mm3=measured_volume,
        expected_volume_mm3=expected_volume_mm3,
    )
    result["bbox"] = bbox
    return result


@mcp.tool(structured_output=False)
def capture_views(
    views: list[str] | None = None,
    with_dims: bool = False,
    section: dict | None = None,
) -> list:
    """Render the active part OR assembly to PNG screenshots to verify geometry.

    Privacy warning: the connected MCP client decides where returned image
    content is sent. A hosted model provider may receive these screenshots.
    Pixels are not redacted and may contain confidential geometry, logos, file
    names, or part numbers. Review the client's data policy before using this
    tool with sensitive models.

    Cadence — render at CHECKPOINTS and at the END of a build, not after
    every feature: each call is one image per view (heavy tokens). Between
    features trust the cheap signals (mutator `receipt.feature_count`,
    batch `summary`); the end-of-build gate is verify_build_report (pass
    capture_view_names to bundle the final render). Per-feature renders
    are for debugging a flaky build.

    Args:
        views: subset of ["iso", "front", "top", "right", "trimetric"].
            Default (None) = ["iso", "front", "top", "right"]. Unknown
            view name → ValueError (fail fast, no silent default).
        with_dims: accepted but a v1 NO-OP (a dimension-annotation overlay
            needs a much larger surface); it exists so the signature is
            stable. TODO(with_dims).
        section: optional {"plane": "front"|"top"|"right" (the names in your SolidWorks UI language also accepted),
            "offset_mm": float} — render each view through a graphics CUT
            PLANE so INTERNAL cuts the outer silhouette hides (pockets,
            banded/saddle cuts, bores) become visible. offset_mm is signed
            from the standard plane (0 = through origin). Use it to diff
            against a drawing's SECTION view. Standard projections cannot
            show an occluded internal cut; for a purely internal feature an
            iso render proves nothing — also confirm it via list_faces.

    Returns a list: one inline image per requested view, followed by a summary
    dict with the resolved
    `views`, the local PNG `paths`, `with_dims`, and a privacy `note`.

    Caveat: requires a model open in SolidWorks. Image bytes are NOT
    name-redacted (see Privacy). Temp PNGs live in the OS temp dir and
    are read lazily when the result is serialized — this tool does not
    delete them.

    Example — verify a base plate before drilling:
        extrude_sketch(25.0)
        capture_views(views=["iso", "front"])   # eyeball it
        get_bounding_box()                       # confirm extents
    """
    if section is not None:
        _reject_unknown_keys("section", section, ("plane", "offset_mm"))
    paths = client.capture_views(views=views, with_dims=with_dims, section=section)
    # Keep image payloads compact before returning them to the MCP client —
    # both backends (COM SaveAs and the in-process add-in) save the full SW
    # viewport, far more pixels than the verification eyeball needs.
    for _p in paths:
        _downscale_png_inplace(_p, _view_max_px())
    # Derive the view names from the REQUEST (single source of truth,
    # shared with the client), never by parsing temp-file basenames —
    # capture_views is all-or-nothing, so paths align 1:1 with this.
    resolved = _resolve_views(views)
    summary = {
        "views": resolved,
        "paths": paths,
        "with_dims": bool(with_dims),
        "section": section,
        "note": (
            "The connected MCP client controls image data flow. A hosted model "
            "provider may receive these screenshots; pixels are not redacted."
        ),
        "todo_with_dims": "dimension overlay not implemented in v1",
    }
    return [Image(path=p) for p in paths] + [summary]


@mcp.tool()
@_with_receipt
def hole_wizard(
    hole_type: str,
    size: str,
    face_centroid_mm: list[float],
    end_condition: str = "blind",
    depth_mm: float = 0.0,
    thread_class: str = "6H",
    positions_mm: list[list[float]] | None = None,
) -> dict:
    """Hole Wizard: drill standard ISO metric holes on a planar face.

    Tapped (threaded), counterbored or countersunk. Replaces
    manual drill-size lookup (ISO 273 / ISO 2306): pass the fastener size
    (e.g. "add an M8 tapped hole on this face, 15mm deep") and SW reads the
    geometry from its Toolbox database.

    Args:
        hole_type: One of:
            - 'tap': tapped (threaded) hole. Sizes M2–M12.
            - 'counterbore': for socket-head cap screws. Sizes M2–M10.
            - 'counterbore_pan': for pan-head screws. Sizes M2–M10.
            - 'countersink': 90°, for flat-head screws. Sizes M2–M10.
        size: ISO fastener nominal — 'M2','M2.5','M3','M4','M5','M6','M8',
            'M10', plus 'M12' for tap.
        face_centroid_mm: Face to drill into. Pass a centroid from
            list_faces() (matched within 0.01mm tolerance). Outer faces
            and pocket floors both work.
        end_condition: 'blind' (depth-controlled, depth_mm required) or
            'through_all' (passes through the entire body, depth ignored).
        depth_mm: Hole depth for end_condition='blind'. Required if
            blind. This is the FULL hole depth, head recess included (a
            depth within the recess is refused). A thread is 2x nominal
            deep, capped at the hole depth.
        thread_class: ISO 965 thread tolerance class for tapped holes.
            Default '6H' (standard internal thread for steel/aluminum
            brackets). Ignored for the other types.
        positions_mm: Hole centers as [x, y, z] in PART coordinates (the same
            frame as list_faces), on that face. All become one feature.
            Default: one hole at face_centroid_mm.

    Returns dict with name (SW-assigned, in its UI language; the size comes
    before a running number), type 'hole_wizard', and dimensions
    {'D1': diameter_mm, 'D2': depth_mm}.

    Caveat (v1 limitations):
    1. Requires the SOLIDWORKS Toolbox add-in to be loaded. If not, raises
       a clean error pointing to Tools > Add-Ins.
    2. Leaves a hidden sketch with the hole centers in the tree; the holes
       depend on it.
    3. Clearance through-holes are NOT supported in v1 — SW's swWzdHole
       API path silently rejects all FTI/SSize combinations on this
       binding. Use add_bolt_circle (clearance, multi-position) or
       extrude_cut on a sketched circle for clearance holes.
    4. A post-call bbox-shrink check removes the hole + raises if it is
       wider than the shaft step it lands on.

    Example — single M8 tap on a 50×50 mounting face:
        faces = list_faces()
        top = max((f for f in faces if f['normal'][2] > 0.9),
                  key=lambda f: f['centroid_mm'][2])
        hole_wizard('tap', 'M8',
                    face_centroid_mm=top['centroid_mm'],
                    end_condition='blind', depth_mm=15.0)

    Example — two M3 countersinks through a plate whose top face is z=5:
        hole_wizard('countersink', 'M3', face_centroid_mm=top['centroid_mm'],
                    end_condition='through_all',
                    positions_mm=[[10, 10, 5], [40, 10, 5]])
    """
    feature = client.hole_wizard(
        hole_type=hole_type,
        size=size,
        face_centroid_mm=face_centroid_mm,
        end_condition=end_condition,
        depth_mm=depth_mm,
        thread_class=thread_class,
        positions_mm=positions_mm,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def sweep_sketch(
    profile_sketch_name: str,
    path_sketch_name: str,
    merge: bool = True,
) -> dict:
    """Sweep a closed profile sketch along a path sketch to make a boss feature.

    Typical uses: tubes/pipes along a curved path, gaskets (closed-loop path),
    cable routes, weld beads along an edge, curved extruded profiles.

    Args:
        profile_sketch_name: CLOSED profile sketch, as create_sketch named it
            (e.g. 'Sketch1' for a circle to make a tube). Drawn via
            create_sketch + create_circle / create_rectangle / etc.
        path_sketch_name: PATH sketch the profile follows (e.g. 'Sketch2').
            Open or closed paths both work. Drawn via create_sketch +
            create_line / create_arc / etc. on a plane perpendicular (or
            tangent) to the profile's plane at the path start.
        merge: True (default) merges with existing solid material it touches.
            False keeps the swept body separate (multi-body).

    Returns Feature (name e.g. 'Sweep1', locale-dependent; type='boss_sweep',
    dimensions={}). No parametric D1/D2 in v1 — the two sketches fully drive
    the geometry.

    Caveat (v1): both sketches must already exist as separate features in the
    tree; profile and path can't be the same sketch. Advanced options (twist,
    guide curves, thin feature, circular-profile shortcut) are NOT exposed;
    defaults: follow-path orientation, no twist, no guide curves.

    Example — Ø6mm tube along an L-shaped path:
        create_sketch('front')
        create_circle(0, 0, 3)            # profile -> 'Sketch1'
        create_sketch('top')
        create_line(0, 0, 0, 50)
        create_line(0, 50, 50, 50)        # path -> 'Sketch2'
        sweep_sketch('Sketch1', 'Sketch2')
    """
    feature = client.sweep_sketch(
        profile_sketch_name=profile_sketch_name,
        path_sketch_name=path_sketch_name,
        merge=merge,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def loft_sketches(
    profile_sketch_names: list[str],
    guide_sketch_names: list[str] | None = None,
    cut: bool = False,
    merge: bool = True,
) -> dict:
    """Loft (blend) through two or more closed profile sketches.

    For transitions no extrude/revolve/sweep makes: round-to-rectangular
    ducts, tapering ribs, blended necks.

    Args:
        profile_sketch_names: Sketches in loft order, each ONE closed contour on
            its own plane. Start each contour at the matching corner with the
            same segment count, or the loft twists.
        guide_sketch_names: Optional guide curves; each touches every profile.
        cut: True removes the lofted volume instead of adding it.
        merge: Boss only; False keeps a separate body.
    """
    return _feature_to_dict(client.loft_sketches(
        profile_sketch_names, guide_sketch_names=guide_sketch_names, cut=cut, merge=merge,
    ))


@mcp.tool()
@_with_receipt
def sheet_metal_base(
    thickness_mm: float,
    bend_radius_mm: float,
    k_factor: float = 0.5,
    reverse_direction: bool = False,
) -> dict:
    """Turn the active closed sketch into a sheet-metal plate (base flange).

    The way to build a part drawn as a FLAT PATTERN: draw the whole flat outline
    with every hole and slot in one sketch, make the base, then fold it with
    sheet_metal_bend. SolidWorks applies the bend allowance, so nothing has to be
    computed by hand and the holes land where the fold puts them.

    Args:
        thickness_mm: Sheet thickness, towards the sketch normal
            (reverse_direction=True: the other way).
        bend_radius_mm: Default inside radius (each bend sets its own).
        k_factor: Neutral factor from the drawing.
    """
    return _feature_to_dict(client.sheet_metal_base(
        thickness_mm, bend_radius_mm, k_factor=k_factor, reverse_direction=reverse_direction))


@mcp.tool()
@_with_receipt
def sheet_metal_bend(
    angle_deg: float,
    radius_mm: float,
    fixed_point_mm: list[float],
    k_factor: float = 0.5,
    reverse_direction: bool = False,
) -> dict:
    """Fold a sheet-metal part along the line(s) in the active sketch.

    First create_sketch_on_face on a flat face of the sheet and draw the bend
    CENTRE line of the flat pattern across the tab to fold. (Some drawings mark
    the EDGE of the bend zone instead: its centre is angle_in_radians *
    (radius + k_factor * thickness) / 2 further on.) Tabs round one base
    with the same angle, radius and direction: draw all their lines, ONE call.

    Args:
        angle_deg: How far the tab turns from flat (90 = square; below 180).
        radius_mm: Inside bend radius.
        fixed_point_mm: [x, y, z] on the sketched face, on the side that stays;
            inside the material, not in a hole or on an edge.
        k_factor: Neutral factor from the drawing.
        reverse_direction: False folds towards the sketched face's outward
            normal ("up" when sketching on top), True away from it.

    Fold outer tabs first, or keep the fixed point on the main plate: faces that
    already moved are no longer where the flat pattern shows them.
    """
    return _feature_to_dict(client.sheet_metal_bend(
        angle_deg, radius_mm, fixed_point_mm, k_factor=k_factor,
        reverse_direction=reverse_direction))


# --- Direct editing: bodies without a feature history (imported STEP) -------


def _face_addresses(face_indices, selector) -> tuple[list[dict], dict | None]:
    if (face_indices is None) == (selector is None):
        raise ValueError("pass exactly one of face_indices / selector")
    if selector is None:
        return face_indices, None
    return _selector_face_indices(client, selector)


@mcp.tool()
@_with_receipt
def move_faces(
    selector: dict | None = None,
    offset_mm: float = 0.0,
    translate_mm: list[float] | None = None,
    rotate_axis: str | None = None,
    rotate_deg: float = 0.0,
    rotate_point_mm: list[float] | None = None,
    face_indices: list[dict] | None = None,
) -> dict:
    """Move faces of an existing solid; the neighbours extend or trim to follow.

    The edit tool for bodies without a feature history (an imported STEP): resize
    a bore, thicken a wall, lengthen a boss, shift a hole. On a part with its own
    features use modify_dimension instead.

    Pass exactly ONE move:
        offset_mm: along each face's outward normal. > 0 ADDS material (a wall
            thickens, a bore gets SMALLER by offset_mm in radius), < 0 removes it.
        translate_mm: [dx, dy, dz]. Move a whole hole or boss: select all its
            faces (wall, bottom/end cap, fillets, chamfers).
        rotate_axis "x"|"y"|"z" + rotate_deg, about rotate_point_mm.

    Faces: selector or face_indices ([{"body_name", "index"}] from list_faces).
        selector = {filter: {geom: planar|cylindrical|conical|spherical|other,
        normal_axis: "+z".., axis + at_mm/tol_mm or min_mm/max_mm (centroid),
        radius_mm/radius_tol_mm, direction: x|y|z (a bore's axis),
        within_mm: [x0,y0,z0,x1,y1,z1] (whole face inside),
        min_area_mm2/max_area_mm2, body}, sort: {axis: x|y|z|area,
        dir}, pick: all|first|last|int|[int]}.

    Returns {name, faces, volume_before_mm3, volume_after_mm3, faces_before,
    faces_after, note?}. The geometry is re-read: an edit that changed nothing is
    removed again and raises. READ `note`: new faces can be slivers.
    """
    faces, report = _face_addresses(face_indices, selector)
    out = client.move_faces(
        faces, offset_mm=offset_mm, translate_mm=translate_mm,
        rotate_axis=rotate_axis, rotate_deg=rotate_deg, rotate_point_mm=rotate_point_mm,
    )
    return {**out, "selector_matched": report} if report else out


@mcp.tool()
@_with_receipt
def delete_faces(
    selector: dict | None = None,
    face_indices: list[dict] | None = None,
) -> dict:
    """Remove a feature from a solid by deleting its faces and healing the gap.

    Fills a hole, pocket or groove; removes a boss, fillet or chamfer from a body
    without a feature history. Select ALL faces of the feature in one call; the
    neighbours are extended to close the gap. It is a tree feature (undo works)
    and never touches files. Same `selector` / `face_indices` and same return as
    move_faces; raises, part unchanged, if the gap cannot be closed.
    """
    faces, report = _face_addresses(face_indices, selector)
    out = client.delete_faces(faces)
    return {**out, "selector_matched": report} if report else out


@mcp.tool()
@_with_receipt
def combine_bodies(operation: str, body_names: list[str]) -> dict:
    """Boolean of solid bodies: "add", "subtract" (first body minus the others)
    or "common" (the overlap). Bodies come from merge=False features, imports or
    move_body copies; names from get_active_part_info. Returns the bodies left.
    """
    return client.combine_bodies(operation, body_names)


@mcp.tool()
@_with_receipt
def move_body(
    body_name: str,
    translate_mm: list[float] | None = None,
    rotate_axis: str | None = None,
    rotate_deg: float = 0.0,
    rotate_point_mm: list[float] | None = None,
    copies: int = 0,
) -> dict:
    """Translate and/or rotate a solid body, or make copies of it.

    copies=0 moves it (rotation first, then translation); copies=N leaves it and
    adds N, each one more step along (a translation or a rotation, e.g.
    rotate_deg=72, copies=4 for five around an axis). rotate_axis "x"|"y"|
    "z" passes through rotate_point_mm (default the origin). Returns the bodies.
    """
    return client.move_body(
        body_name, translate_mm=translate_mm, rotate_axis=rotate_axis,
        rotate_deg=rotate_deg, rotate_point_mm=rotate_point_mm, copies=copies,
    )


@mcp.tool()
@_with_receipt
def sweep_cut(
    profile_sketch_name: str,
    path_sketch_name: str,
) -> dict:
    """Sweep cut: subtract a profile swept along a path from existing material.

    Typical uses: curved grooves, oil channels along a contour, simulated
    milling tool paths, ergonomic cutouts following a profile.

    Args:
        profile_sketch_name: Closed profile sketch name (the cut's
            cross-section, e.g. 'Sketch1').
        path_sketch_name: Path sketch name. Must differ from the profile.

    Returns Feature (name e.g. 'Cut-Sweep1', locale-dependent;
    type='cut_sweep', dimensions={}).

    Caveat (v1): same constraints as sweep_sketch.

    Example — 2mm-wide groove following a curved path on a plate:
        create_sketch('front')
        create_rectangle(-1, 0, 1, 4)     # 2x4mm profile -> 'Sketch1'
        create_sketch_on_face([...])
        create_arc(...)                   # path on the top face -> 'Sketch2'
        sweep_cut('Sketch1', 'Sketch2')
    """
    feature = client.sweep_cut(
        profile_sketch_name=profile_sketch_name,
        path_sketch_name=path_sketch_name,
    )
    return _feature_to_dict(feature)


# =============================================================================
# Composite tools — wrap multiple primitives into one user-intent operation.
#
# Architectural rules (per plan):
#   1. Composites live ONLY here. No new Protocol method, no new mock or WinCom
#      surface. They call client.<primitive>(...) repeatedly.
#   2. Validate ALL inputs UP FRONT before any state change. A half-modified
#      part is worse than no modification — match the all-or-nothing pattern
#      from extrude_cut.target_bodies / set_components_suppression.
#   3. Args are user-intent (e.g. center_x_mm + width_mm), not SW-API form
#      (corner-to-corner rectangle). Composites translate designer intent
#      into SW operations.
#   4. Docstrings use plain English CAD terms (shell, hole, boss,
#      configuration).
# =============================================================================


# Bore lookups for add_drill_pattern. Tap / clearance / CBORE-through-bore
# diameters live with the rest of the ISO hole data in solidworks.py
# (`_ISO_HOLE_BORE_MM`); here we only declare CBORE-specific recess
# geometry (ISO 4762 socket-head cap screw head dims) and the v1
# hole-type allowlist.
_DRILL_PATTERN_VALID_TYPES = ("tap", "clearance", "counterbore")

# Sizes add_drill_pattern and build_threaded_boss accept. Narrower than
# hole_wizard's: the recess tables below only cover these.
_DRILL_SIZES_COUNTERBORE = ("M5", "M6", "M8", "M10")
_DRILL_SIZES = (*_DRILL_SIZES_COUNTERBORE, "M12")

# CBORE recess diameter — clears the socket-head cap (ISO 4762) with the
# standard "M+1mm" toolbox convention.
_DRILL_PATTERN_CBORE_DIAMETER_MM = {
    "M5": 8.5, "M6": 10.0, "M8": 13.0, "M10": 16.0,
}

# CBORE default recess depth — equals cap-head height (ISO 4762) so the
# screw head sits flush with the part surface.
_DRILL_PATTERN_CBORE_DEPTH_MM = {
    "M5": 5.0, "M6": 6.0, "M8": 8.0, "M10": 10.0,
}


@mcp.tool()
@_batched()
def build_rectangular_pocket(
    plane: str,
    center_x_mm: float,
    center_y_mm: float,
    width_mm: float,
    height_mm: float,
    depth_mm: float = 0.0,
    end_condition: str = "blind",
    reverse_direction: bool = False,
    target_bodies: list[str] | None = None,
) -> dict:
    """Cut a rectangular pocket in one call.

    E.g. "add a 30x20mm pocket centered at (50, 30) on the front face, 5mm
    deep". Composes:
        create_sketch(plane) -> create_rectangle(corners) -> extrude_cut

    Args:
        plane: Sketch plane — 'front' | 'top' | 'right' (the names in your SolidWorks UI language also accepted), or a
            custom plane returned by create_reference_plane (e.g. 'Plane1').
        center_x_mm, center_y_mm: Pocket center in sketch coords.
        width_mm: Pocket extent along sketch X. Must be > 0.
        height_mm: Pocket extent along sketch Y. Must be > 0.
        depth_mm: Cut depth. Required positive when end_condition="blind";
            ignored when end_condition="through_all".
        end_condition: "blind" (fixed depth, default) or "through_all"
            (through the entire body).
        reverse_direction: Flip the cut direction. The default cuts toward the
            SW-default side of the sketch plane; if the parent body sits on the
            OTHER side the pocket cuts into air and extrude_cut returns None —
            pass True to fix it (same escape hatch as extrude_cut).
        target_bodies: Restrict the cut to these body names (from
            get_active_part_info "bodies"). None (default) cuts every body the
            pocket intersects — pass a list to keep a through cut from punching
            unintended bodies in a multi-body part.

    Returns the resulting Cut-Extrude feature info.

    Example — 30x20mm pocket 5mm deep, centered on the Front plane origin:
        build_rectangular_pocket("front", 0, 0, 30, 20, 5)
    """
    # Up-front validation — fail before any state change.
    _require_positive("width_mm", width_mm)
    _require_positive("height_mm", height_mm)
    if end_condition not in ("blind", "through_all"):
        raise ValueError(
            f"end_condition must be 'blind' or 'through_all'; got {end_condition!r}"
        )
    if end_condition == "blind" and depth_mm <= 0:
        raise ValueError(
            f"depth_mm must be positive when end_condition='blind'; got {depth_mm}"
        )
    _require_plane(plane)

    # Compose primitives. Center -> corner-to-corner conversion happens here.
    half_w = width_mm / 2.0
    half_h = height_mm / 2.0
    client.create_sketch(plane)
    client.create_rectangle(
        center_x_mm - half_w, center_y_mm - half_h,
        center_x_mm + half_w, center_y_mm + half_h,
    )
    feature = client.extrude_cut(
        depth_mm=depth_mm,
        end_condition=end_condition,
        reverse_direction=reverse_direction,
        target_bodies=target_bodies,
    )
    return _feature_to_dict(feature)


# --- expression-bound profile coordinates (proposal #14) ---
# Parametric at the TOOL-CALL layer: the planner's geometry derivation is
# captured once in string expressions, and a variant rebuild is the same call
# with a new `variables` dict. The SW sketch itself stays non-parametric.

_SEGMENT_EXPR_KEYS = {
    "line": ("x1", "y1", "x2", "y2"),
    "arc": ("cx", "cy", "radius_mm", "start_angle_deg", "end_angle_deg"),
}


# The evaluator lives in solidworks_harness/expr.py (shared with profile_properties and
# execute_batch `variables`); the private alias keeps the existing call sites.
_eval_dim_expression = eval_dim_expression


def _resolve_profile_segments(
    segments, variables: dict[str, float] | None
):
    """Resolve string expressions in profile segment coordinates to floats.

    Literal numbers pass through unchanged; non-list/malformed input passes
    through so the composite's own validation raises its established message.
    """
    if variables is not None and not isinstance(variables, dict):
        raise ValueError(
            f"variables must be a dict of name -> number; got "
            f"{type(variables).__name__}"
        )
    if not isinstance(segments, list):
        return segments
    resolved = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            resolved.append(seg)
            continue
        keys = _SEGMENT_EXPR_KEYS.get(str(seg.get("type", "")).lower())
        if not keys:
            resolved.append(seg)
            continue
        out = dict(seg)
        for k in keys:
            if k in out:
                out[k] = _eval_dim_expression(
                    out[k], variables, context=f"segment {i} key {k!r}"
                )
        resolved.append(out)
    return resolved


def _plan_closed_profile(
    segments: list[dict],
    close: bool,
    variables: dict[str, float] | None,
    min_segments: int = 3,
) -> dict:
    """Pure validation/planning half of build_closed_profile: resolve variable
    expressions, verify the loop closes, and compute the micro-gap-snapped
    line endpoints. NO SolidWorks calls — composites run this BEFORE mutating
    the part, so bad segments can't leave a stray axis/sketch behind.
    ``min_segments``: 3 for the build_* composites; profile_properties passes 2
    (a line+arc D-shape or a 2-arc circle is a valid closed loop there)."""
    segments = _resolve_profile_segments(segments, variables)
    if not isinstance(segments, list) or len(segments) < min_segments:
        raise ValueError(
            f"segments must be a list of at least {min_segments} entries; "
            f"got {segments!r}"
        )

    def _endpoints(i: int, seg: dict) -> tuple[tuple[float, float], tuple[float, float]]:
        if not isinstance(seg, dict) or "type" not in seg:
            raise ValueError(
                f"segment {i} must be a dict with a 'type' key; got {seg!r}"
            )
        t = str(seg["type"]).lower()
        if t == "line":
            for k in ("x1", "y1", "x2", "y2"):
                if k not in seg:
                    raise ValueError(f"segment {i} (line) is missing key {k!r}")
            return (
                (float(seg["x1"]), float(seg["y1"])),
                (float(seg["x2"]), float(seg["y2"])),
            )
        if t == "arc":
            for k in ("cx", "cy", "radius_mm", "start_angle_deg", "end_angle_deg"):
                if k not in seg:
                    raise ValueError(f"segment {i} (arc) is missing key {k!r}")
            cx, cy = float(seg["cx"]), float(seg["cy"])
            r = float(seg["radius_mm"])
            sa = math.radians(float(seg["start_angle_deg"]))
            ea = math.radians(float(seg["end_angle_deg"]))
            return (
                (cx + r * math.cos(sa), cy + r * math.sin(sa)),
                (cx + r * math.cos(ea), cy + r * math.sin(ea)),
            )
        raise ValueError(
            f"segment {i} 'type' must be 'line' or 'arc'; got {seg['type']!r}"
        )

    _TOL = 1e-3  # mm
    ends = [_endpoints(i, s) for i, s in enumerate(segments)]
    for i in range(len(ends) - 1):
        e = ends[i][1]
        n = ends[i + 1][0]
        if abs(e[0] - n[0]) > _TOL or abs(e[1] - n[1]) > _TOL:
            raise ValueError(
                f"open loop: segment {i} end ({e[0]:.3f}, {e[1]:.3f}) does "
                f"not meet segment {i + 1} start ({n[0]:.3f}, {n[1]:.3f})"
            )
    loop_start, loop_end = ends[0][0], ends[-1][1]
    needs_close = (
        abs(loop_end[0] - loop_start[0]) > _TOL
        or abs(loop_end[1] - loop_start[1]) > _TOL
    )
    if needs_close and not close:
        raise ValueError(
            f"open profile: last end ({loop_end[0]:.3f}, {loop_end[1]:.3f}) "
            f"!= first start ({loop_start[0]:.3f}, {loop_start[1]:.3f}); pass "
            f"close=True to auto-add a closing line, or fix the segments"
        )
    # Snap LINE endpoints onto the chain. The validator accepts micro-gaps
    # (<= _TOL) that SolidWorks' region knit rejects (~1e-5 mm): an arc whose
    # angles were given to 2 decimals leaves a ~1 µm junction gap, the profile
    # validates here, and the downstream extrude dies with an opaque
    # "FeatureExtrusion3 returned None". Lines are free geometry — pin each
    # line's start to the previous segment's computed end, and its end to the
    # next segment's computed start when that neighbor is a rigid arc. Arc→arc
    # junctions can't be snapped (both rigid): enforce SW-tolerance up front so
    # the failure is an actionable error, not a dead extrude.
    _SW_TOL = 1e-5  # mm — conservative knit tolerance
    seg_types = [str(s["type"]).lower() for s in segments]
    snapped: list[tuple | None] = []
    for i, seg in enumerate(segments):
        if seg_types[i] != "line":
            if i > 0 and seg_types[i - 1] != "line":
                e, ns = ends[i - 1][1], ends[i][0]
                if abs(e[0] - ns[0]) > _SW_TOL or abs(e[1] - ns[1]) > _SW_TOL:
                    raise ValueError(
                        f"arc-arc junction gap between segments {i - 1} and {i} "
                        f"({abs(e[0] - ns[0]):.6f}, {abs(e[1] - ns[1]):.6f}) mm "
                        f"exceeds SolidWorks knit tolerance (~{_SW_TOL} mm) — "
                        "give arc angles/centers precisely enough that the "
                        "computed endpoints coincide."
                    )
            snapped.append(None)
            continue
        sx, sy = ends[i][0]
        ex, ey = ends[i][1]
        if i > 0:
            sx, sy = ends[i - 1][1]
        if i + 1 < len(segments) and seg_types[i + 1] == "arc":
            ex, ey = ends[i + 1][0]
        snapped.append((sx, sy, ex, ey))

    if not needs_close:
        # Wrap-around junction (last end -> first start): the seam gets the
        # SAME micro-gap defense as the interior junctions — a sub-_TOL gap
        # here otherwise validates and then kills the extrude downstream.
        seam_e, seam_s = ends[-1][1], ends[0][0]
        if (abs(seam_e[0] - seam_s[0]) > _SW_TOL
                or abs(seam_e[1] - seam_s[1]) > _SW_TOL):
            if seg_types[0] == "line":
                _sx, _sy, _ex, _ey = snapped[0]
                snapped[0] = (seam_e[0], seam_e[1], _ex, _ey)
            elif seg_types[-1] == "line":
                _sx, _sy, _ex, _ey = snapped[-1]
                snapped[-1] = (_sx, _sy, seam_s[0], seam_s[1])
            else:
                raise ValueError(
                    f"arc-arc junction gap at the loop seam (last segment end "
                    f"({seam_e[0]:.6f}, {seam_e[1]:.6f}) vs first segment start "
                    f"({seam_s[0]:.6f}, {seam_s[1]:.6f})) exceeds SolidWorks "
                    f"knit tolerance (~{_SW_TOL} mm) — give arc angles/centers "
                    "precisely enough that the computed endpoints coincide."
                )

    return {
        "segments": segments,
        "ends": ends,
        "snapped": snapped,
        "needs_close": needs_close,
        "loop_start": loop_start,
        "loop_end": loop_end,
    }


@mcp.tool()
@_batched(rebuild=False)
def build_closed_profile(
    plane: str,
    segments: list[dict],
    close: bool = True,
    name_hint: str | None = None,
    exact: bool = True,
    variables: dict[str, float] | None = None,
) -> dict:
    """Build a closed-profile sketch from ONE ordered list of line/arc segments.

    One call instead of ~16 separate create_line/create_arc calls. Validates
    that the loop closes BEFORE any SolidWorks call (an open profile silently
    kills the extrude), then draws everything and leaves the sketch OPEN to
    constrain and extrude. Typical use (e.g. a CSWA Tool Block): pass the full
    outline (sides, straight chamfers, R10/R20 arcs) as `segments`, then
    add_sketch_relation / add_sketch_dimension / add_sketch_fillet, then
    extrude_sketch.

    Args:
        plane: Sketch plane ('front' | 'top' | 'right', the names in your
            SolidWorks UI language, or a reference-plane name).
        segments: Ordered loop. Each item is either
            {"type":"line", "x1","y1","x2","y2"} or
            {"type":"arc", "cx","cy","radius_mm","start_angle_deg",
             "end_angle_deg","direction"("ccw"|"cw", default "ccw")}.
            Each segment's end must meet the next segment's start.
        close: If True (default), auto-add a closing line from the last
            endpoint back to the first start when there's a gap. If False and
            the loop isn't closed, raises.
        name_hint: Optional; reserved for future naming. Currently unused.
        exact: If True (default), draw in SolidWorks' exact mode
            (ISketchManager.AddToDB): segments land at their exact coordinates
            with NO automatic-relation inference, so the profile doesn't drift
            1-3 mm (and mass several %) as SW relaxes inferred relations — a
            true-arc profile builds at the intended bbox and mass. Pass
            exact=False ONLY to have SW infer horizontal/vertical/tangent
            relations for later parametric editing (accepting the drift).
            Best-effort: if the driver can't toggle exact mode it falls back
            to inference-on.
        variables: Optional dict for parametric coordinates — any segment
            coordinate may be a STRING like "A-29" or "B/2", evaluated against
            this dict (numbers, variables, + - * / ( ), pi,
            sqrt/sin/cos/tan/asin/acos/atan/atan2/hypot/radians/degrees/abs/
            min/max; trig in radians). A new variant = the same call with a
            new `variables`.

    Returns {sketch_name, plane, segment_count, closed, vertices}. The sketch
    is left OPEN — add relations/dimensions, then extrude_sketch.

    NOTE: call-count atomic, not SW-transactional — the up-front loop
    validation is the guardrail against a half-drawn open profile.

    Related: create_sketch + create_line/create_arc (the primitives this
    composes); add_sketch_relation / add_sketch_dimension (constrain it after).
    """
    if not plane or not str(plane).strip():
        raise ValueError("plane must be a non-empty string")
    plan = _plan_closed_profile(segments, close, variables)
    segments = plan["segments"]
    ends = plan["ends"]
    snapped = plan["snapped"]
    needs_close = plan["needs_close"]
    loop_start, loop_end = plan["loop_start"], plan["loop_end"]

    sk = client.create_sketch(plane)
    # Exact mode (AddToDB): draw at exact coords with no auto-relation
    # inference, so the loop can't drift. Best-effort — fall back to
    # inference-on if the driver can't toggle it.
    exact_on = False
    if exact:
        try:
            client.set_sketch_exact_mode(True)
            exact_on = True
        except Exception:
            exact_on = False
    try:
        for i, seg in enumerate(segments):
            if str(seg["type"]).lower() == "line":
                sx, sy, ex, ey = snapped[i]
                client.create_line(sx, sy, ex, ey)
            else:
                client.create_arc(
                    float(seg["cx"]), float(seg["cy"]), float(seg["radius_mm"]),
                    float(seg["start_angle_deg"]), float(seg["end_angle_deg"]),
                    str(seg.get("direction", "ccw")),
                )
        if needs_close and close:
            client.create_line(loop_end[0], loop_end[1], loop_start[0], loop_start[1])
    finally:
        if exact_on:
            try:
                client.set_sketch_exact_mode(False)
            except Exception:
                pass

    return {
        "sketch_name": sk.get("name"),
        "plane": sk.get("plane", plane),
        "segment_count": len(segments) + (1 if (needs_close and close) else 0),
        "closed": True,
        "exact": exact_on,
        "vertices": [list(ep[0]) for ep in ends],
        "note": (
            "Sketch left OPEN — add add_sketch_relation / add_sketch_dimension "
            "/ add_sketch_fillet, then extrude_sketch."
        ),
    }


@mcp.tool()
@_batched()
def build_revolved_profile(
    segments: list[dict],
    plane: str = "front",
    axis_reference_1: str = "front",
    axis_reference_2: str = "top",
    angle_deg: float = 360.0,
    reverse_direction: bool = False,
    merge: bool = True,
    exact: bool = True,
    variables: dict[str, float] | None = None,
) -> dict:
    """Build an axisymmetric profile in one safe chain.

    Creates a reference axis, builds an exact closed profile, then revolves it.
    This is the preferred path for turned parts where the sketch profile is
    already known as ordered line/arc segments. Segment coordinates accept
    string expressions over `variables` (e.g. "D/2") — a size variant is the
    same call with a new `variables` dict.
    """
    if angle_deg <= 0 or angle_deg > 360:
        raise ValueError(f"angle_deg must be in (0, 360], got {angle_deg}")
    # Validate the whole profile BEFORE the axis: malformed segments must not
    # leave a stray reference-axis feature in the part (validate-up-front rule).
    _plan_closed_profile(segments, True, variables)
    axis = client.create_reference_axis(axis_reference_1, axis_reference_2)
    profile = _call_tool_function(
        build_closed_profile,
        plane=plane,
        segments=segments,
        close=True,
        exact=exact,
        variables=variables,
    )
    feature = client.revolve_sketch(
        axis_name=axis["name"],
        angle_deg=angle_deg,
        reverse_direction=reverse_direction,
        merge=merge,
    )
    return {
        "axis": axis,
        "profile": profile,
        "body": _feature_to_dict(feature),
        "archetype": "axisymmetric_revolved",
    }


@mcp.tool()
@_batched()
def build_extruded_closed_profile(
    segments: list[dict],
    depth_mm: float | str,
    plane: str = "front",
    end_condition: str = "blind",
    reverse_direction: bool = False,
    merge: bool = True,
    exact: bool = True,
    variables: dict[str, float] | None = None,
) -> dict:
    """Build an exact closed profile and extrude it as one composite.

    Segment coordinates and `depth_mm` accept string expressions over
    `variables` (e.g. depth_mm="C", x2="A-29") — a size variant is the same
    call with a new `variables` dict.
    """
    depth_mm = _eval_dim_expression(depth_mm, variables, context="depth_mm")
    _require_positive("depth_mm", depth_mm)
    profile = _call_tool_function(
        build_closed_profile,
        plane=plane,
        segments=segments,
        close=True,
        exact=exact,
        variables=variables,
    )
    feature = client.extrude_sketch(
        depth_mm=depth_mm,
        end_condition=end_condition,
        reverse_direction=reverse_direction,
        merge=merge,
    )
    return {
        "profile": profile,
        "body": _feature_to_dict(feature),
        "archetype": "extruded_closed_profile",
    }


@mcp.tool()
def profile_properties(
    segments: list[dict],
    variables: dict[str, float] | None = None,
    depth_mm: float | str | None = None,
    revolve_axis: dict | None = None,
) -> dict:
    """Exact closed-profile properties (area, centroid, perimeter) by pure math.

    True arcs, no tessellation; does NOT touch SolidWorks. Same `segments` +
    `variables`/expression format and loop-closure check as
    build_closed_profile, but the loop must close explicitly.

    Args:
        segments / variables: as in build_closed_profile.
        depth_mm: Optional (accepts an expression) -> extrude_volume_mm3 =
            area × depth.
        revolve_axis: Optional {"axis":"x"|"y","at_mm":a} ("x" = the line y=a;
            "y" = the line x=a; 360°) -> revolve_volume_mm3 via Pappus +
            centroid_to_axis_mm. The profile must not cross the axis.

    Returns {area_mm2, centroid_mm, perimeter_mm, orientation, bbox_mm, ...}.

    A self-computed number is a CONSISTENCY check of your own reading, not
    proof: a value stated by the source (mass/volume/answer options) governs.
    """
    try:
        plan = _plan_closed_profile(segments, False, variables, min_segments=2)
    except ValueError as e:
        msg = str(e)
        if msg.startswith("open profile"):
            raise ValueError(
                msg.split("; pass close=True")[0]
                + "; profile_properties needs an explicitly closed loop — "
                "add the closing segment."
            ) from None
        raise
    primitives: list[tuple] = []
    for i, seg in enumerate(plan["segments"]):
        if str(seg["type"]).lower() == "line":
            primitives.append(("line", *plan["snapped"][i]))
            continue
        r = float(seg["radius_mm"])
        direction = str(seg.get("direction", "ccw")).lower()
        if r <= 0:
            raise ValueError(f"segment {i} (arc): radius_mm must be positive; got {r}")
        if direction not in ("ccw", "cw"):
            raise ValueError(
                f"segment {i} (arc): direction must be 'ccw' or 'cw'; got {direction!r}"
            )
        start, end = float(seg["start_angle_deg"]), float(seg["end_angle_deg"])
        if start == end:
            raise ValueError(
                f"segment {i} (arc): start_angle_deg and end_angle_deg must differ"
            )
        primitives.append(
            ("arc", float(seg["cx"]), float(seg["cy"]), r, start, end, direction)
        )
    depth = None
    if depth_mm is not None:
        depth = _eval_dim_expression(depth_mm, variables, context="depth_mm")
        _require_positive("depth_mm", depth)
    axis = revolve_axis
    if isinstance(axis, dict) and isinstance(axis.get("at_mm"), str):
        axis = {**axis, "at_mm": _eval_dim_expression(
            axis["at_mm"], variables, context="revolve_axis.at_mm")}
    out = closed_profile_properties(primitives, depth_mm=depth, revolve_axis=axis)
    out["note"] = "Self-computed from YOUR profile: a consistency check, not proof."
    out = _compact_floats(out)
    out["centroid_mm"] = [v + 0.0 for v in out["centroid_mm"]]  # no "-0.0"
    return out


@mcp.tool()
@_batched()
def build_plate_with_hole_pattern(
    width_mm: float,
    height_mm: float,
    thickness_mm: float,
    hole_diameter_mm: float,
    hole_positions_mm: list[list[float]] | None = None,
    plane: str = "front",
    origin_x_mm: float = 0.0,
    origin_y_mm: float = 0.0,
    bolt_circle_diameter_mm: float | None = None,
    bolt_count: int | None = None,
    bolt_circle_center_x_mm: float | None = None,
    bolt_circle_center_y_mm: float | None = None,
    angle_offset_deg: float = 0.0,
    reverse_direction: bool = False,
) -> dict:
    """Build a rectangular plate and drill drawing-grounded through holes.

    Use either explicit `hole_positions_mm` or a bolt circle
    (`bolt_circle_diameter_mm` + `bolt_count`). The rectangle is drawn from
    `(origin_x_mm, origin_y_mm)` to `(origin_x_mm + width, origin_y_mm + height)`.
    """
    import math

    for name, value in (
        ("width_mm", width_mm),
        ("height_mm", height_mm),
        ("thickness_mm", thickness_mm),
        ("hole_diameter_mm", hole_diameter_mm),
    ):
        _require_positive(name, value)

    positions = list(hole_positions_mm or [])
    if bolt_circle_diameter_mm is not None or bolt_count is not None:
        if bolt_circle_diameter_mm is None or bolt_count is None:
            raise ValueError(
                "bolt_circle_diameter_mm and bolt_count must be provided together"
            )
        if bolt_circle_diameter_mm <= 0:
            raise ValueError("bolt_circle_diameter_mm must be positive")
        if bolt_count < 3:
            raise ValueError("bolt_count must be >= 3")
        cx = (
            float(bolt_circle_center_x_mm)
            if bolt_circle_center_x_mm is not None
            else origin_x_mm + width_mm / 2.0
        )
        cy = (
            float(bolt_circle_center_y_mm)
            if bolt_circle_center_y_mm is not None
            else origin_y_mm + height_mm / 2.0
        )
        radius = bolt_circle_diameter_mm / 2.0
        for i in range(bolt_count):
            theta = math.radians(angle_offset_deg + i * 360.0 / bolt_count)
            positions.append([
                cx + radius * math.cos(theta),
                cy + radius * math.sin(theta),
            ])

    if not positions:
        raise ValueError("provide hole_positions_mm or a bolt circle")
    for i, pos in enumerate(positions):
        if not isinstance(pos, list) or len(pos) != 2:
            raise ValueError(f"hole_positions_mm[{i}] must be [x_mm, y_mm]")
        float(pos[0])
        float(pos[1])

    client.create_sketch(plane)
    client.create_rectangle(
        origin_x_mm,
        origin_y_mm,
        origin_x_mm + width_mm,
        origin_y_mm + height_mm,
    )
    base = client.extrude_sketch(
        depth_mm=thickness_mm,
        end_condition="blind",
        reverse_direction=reverse_direction,
        merge=True,
    )

    client.create_sketch(plane)
    for x_mm, y_mm in positions:
        client.create_circle(float(x_mm), float(y_mm), hole_diameter_mm / 2.0)
    # The cut must chase the base body: a reversed plate lives on the other
    # side of the sketch plane, so the through-all cut reverses with it.
    holes = client.extrude_cut(
        end_condition="through_all", reverse_direction=reverse_direction
    )

    return {
        "base": _feature_to_dict(base),
        "holes": _feature_to_dict(holes),
        "hole_count": len(positions),
        "hole_positions_mm": positions,
        "hole_diameter_mm": float(hole_diameter_mm),
        "archetype": "plate_hole_pattern",
    }


@mcp.tool()
@_batched()
def build_flange_boss(
    plane: str,
    center_x_mm: float,
    center_y_mm: float,
    outer_diameter_mm: float,
    height_mm: float,
    bore_diameter_mm: float | None = None,
    reverse_extrude: bool = False,
    bore_target_bodies: list[str] | None = None,
) -> dict:
    """Create a cylindrical boss, with an optional through bore.

    E.g. "add a Ø40mm x 8mm boss at the center with a Ø20mm bore". Composes
    sketch + circle + extrude_sketch for the boss, plus an optional sketch +
    circle + extrude_cut for the through bore.

    Args:
        plane: Sketch plane the boss sits on. Same conventions as
            build_rectangular_pocket.
        center_x_mm, center_y_mm: Boss center in sketch coords.
        outer_diameter_mm: Boss cylinder outer diameter. > 0.
        height_mm: Boss extrusion height (positive).
        bore_diameter_mm: If set, drills a through bore on the boss
            centerline. Must be > 0 and < outer_diameter_mm. Coaxial with the
            boss by construction (same sketch plane, same center).
        reverse_extrude: If True, the boss grows opposite the SW-default
            direction along the sketch plane normal — useful when the boss
            should sit on the opposite side of the parent body.
        bore_target_bodies: Restrict the through bore to these body names
            (from get_active_part_info "bodies"). None (default) cuts every
            body the bore intersects — pass [the boss/parent body] to keep the
            through_all bore from punching unintended bodies in a multi-body /
            multi-wall part (see caveat).

    Returns: {"boss": Feature info, "bore": Feature info | None}.

    Caveat: the bore (when requested) goes "through_all", punching through
    everything in its path unless bore_target_bodies scopes it. For blind
    bores, call extrude_cut separately after this composite.

    Example — bearing seat Ø40mm x 8mm with a Ø20mm through bore on Top:
        build_flange_boss("top", 0, 0, 40, 8, bore_diameter_mm=20)
    """
    # Validation up-front — never half-modify the part.
    _require_positive("outer_diameter_mm", outer_diameter_mm)
    _require_positive("height_mm", height_mm)
    if bore_diameter_mm is not None:
        if bore_diameter_mm <= 0:
            raise ValueError(
                f"bore_diameter_mm must be positive when provided; "
                f"got {bore_diameter_mm}"
            )
        if bore_diameter_mm >= outer_diameter_mm:
            raise ValueError(
                f"bore_diameter_mm ({bore_diameter_mm}) must be smaller "
                f"than outer_diameter_mm ({outer_diameter_mm})"
            )
    _require_plane(plane)

    # Build the boss.
    client.create_sketch(plane)
    client.create_circle(center_x_mm, center_y_mm, outer_diameter_mm / 2.0)
    boss = client.extrude_sketch(
        depth_mm=height_mm,
        reverse_direction=reverse_extrude,
        merge=True,
    )

    # Optionally drill the bore.
    bore_dict: dict | None = None
    if bore_diameter_mm is not None:
        client.create_sketch(plane)
        client.create_circle(center_x_mm, center_y_mm, bore_diameter_mm / 2.0)
        # The bore chases the boss: a reversed boss lives on the other side of
        # the sketch plane, so its through-bore reverses with it.
        bore = client.extrude_cut(
            end_condition="through_all",
            target_bodies=bore_target_bodies,
            reverse_direction=reverse_extrude,
        )
        bore_dict = _feature_to_dict(bore)

    return {
        "boss": _feature_to_dict(boss),
        "bore": bore_dict,
    }


@mcp.tool()
def add_bolt_circle(
    plane: str,
    center_x_mm: float,
    center_y_mm: float,
    circle_diameter_mm: float,
    hole_count: int,
    hole_diameter_mm: float,
    angle_offset_deg: float = 0.0,
    end_condition: str = "through_all",
    depth_mm: float = 0.0,
    reverse_direction: bool = False,
    target_bodies: list[str] | None = None,
) -> dict:
    """Add a bolt circle — N holes on a circle, in one operation.

    Composes one sketch with N circles at (cx + r·cos θ, cy + r·sin θ) plus
    one extrude_cut. Sketch-based (not feature-pattern-based), so it works for
    any center position, not just origin-centered geometry.

    Args:
        plane: Sketch plane. Same conventions as the other composites.
        center_x_mm, center_y_mm: Bolt-circle center in sketch coords.
        circle_diameter_mm: Diameter of the bolt circle (the imaginary circle
            the HOLE CENTERS sit on — NOT the hole diameter). Must be > 0 and
            > hole_diameter_mm.
        hole_count: Total number of holes, 3..24.
        hole_diameter_mm: Individual hole diameter. Must be > 0 and
            < circle_diameter_mm.
        angle_offset_deg: Rotation of the first hole from the +X axis.
            Default 0 = first hole on the +X side. Useful for aligning the
            pattern to existing geometry.
        end_condition: "through_all" (default) or "blind" with depth_mm.
        depth_mm: Required when end_condition="blind".
        reverse_direction: Flip the cut direction (escape hatch when the
            parent body sits on the other side of the sketch plane and the
            holes would cut into air). Same semantics as extrude_cut.
        target_bodies: Restrict the cut to these body names (from
            get_active_part_info "bodies"); None cuts every body the holes
            intersect — pass a list to scope a through pattern in a
            multi-body part.

    Returns the resulting Cut-Extrude feature info (one feature for all N
    holes — they share one sketch).

    Caveat: NOT parametric. Changing hole_count means deleting the feature and
    re-running the composite. For parametric counts use create_reference_axis
    + circular_pattern (origin-only axes for now).

    Example — 6x M8 clearance (8.5mm) holes on a Ø60mm bolt circle, Top plane:
        add_bolt_circle("top", 0, 0, 60, 6, 8.5)
    """
    import math

    # Validation up-front.
    if hole_count < 3:
        raise ValueError(
            f"hole_count must be at least 3 (degenerate below); got {hole_count}"
        )
    if hole_count > 24:
        raise ValueError(
            f"hole_count must be at most 24 in v1; got {hole_count}"
        )
    _require_positive("circle_diameter_mm", circle_diameter_mm)
    _require_positive("hole_diameter_mm", hole_diameter_mm)
    if hole_diameter_mm >= circle_diameter_mm:
        raise ValueError(
            f"hole_diameter_mm ({hole_diameter_mm}) must be smaller than "
            f"circle_diameter_mm ({circle_diameter_mm}) — otherwise the "
            "holes overlap or extend past the bolt circle."
        )
    if end_condition not in ("blind", "through_all"):
        raise ValueError(
            f"end_condition must be 'blind' or 'through_all'; got {end_condition!r}"
        )
    if end_condition == "blind" and depth_mm <= 0:
        raise ValueError(
            f"depth_mm must be positive when end_condition='blind'; got {depth_mm}"
        )
    _require_plane(plane)

    # Compose: single sketch with N circles + one cut.
    bolt_radius_mm = circle_diameter_mm / 2.0
    hole_radius_mm = hole_diameter_mm / 2.0
    angle_offset_rad = math.radians(angle_offset_deg)
    client.create_sketch(plane)
    for i in range(hole_count):
        theta = (2.0 * math.pi * i / hole_count) + angle_offset_rad
        x = center_x_mm + bolt_radius_mm * math.cos(theta)
        y = center_y_mm + bolt_radius_mm * math.sin(theta)
        client.create_circle(x, y, hole_radius_mm)
    feature = client.extrude_cut(
        depth_mm=depth_mm,
        end_condition=end_condition,
        reverse_direction=reverse_direction,
        target_bodies=target_bodies,
    )
    return {
        "name": feature.name,
        "type": feature.type,
        "dimensions": feature.dimensions,
        "hole_count": hole_count,
    }


@mcp.tool()
@_batched()
def build_variant_family(
    feature_name: str,
    dimension_name: str,
    variants: dict[str, float],
    parent_config: str = "",
    activate_at_end: str | None = None,
) -> dict:
    """Create a family of configurations that vary a single dimension.

    E.g. "create configurations Short/Medium/Long with lengths 80/120/160mm".
    Composes (create_configuration + activate + modify_dimension) once per
    variant, plus a single save at the end.

    Args:
        feature_name: Feature carrying the dimension (e.g. "Boss-Extrude1";
            locale-dependent). Must exist in the active part.
        dimension_name: Dimension on that feature (e.g. "D1"). Must exist in
            the feature's dimensions dict.
        variants: Configuration name → new dimension value (mm). Non-empty,
            all values > 0.
        parent_config: Parent configuration for the new variants (empty =
            root), passed to create_configuration for each.
        activate_at_end: Optional variant to activate after creation. None =
            leave the active config wherever the loop left it. Must be a key
            of `variants` if given.

    Returns: {"created": [variant names in iteration order],
              "active_at_end": name | None}.

    Caveat: if the loop fails partway (e.g. modify_dimension raises on
    variant #2), the configurations created so far remain; the error lists
    them so the user can clean up with delete_configuration. No auto-rollback
    (deletion is deferred by design).

    Example — 3-variant length family:
        build_variant_family(
            "Boss-Extrude1", "D1",
            {"Short": 80.0, "Medium": 120.0, "Long": 160.0},
            activate_at_end="Medium",
        )
    """
    # Up-front validation.
    if not isinstance(variants, dict):
        raise ValueError(
            f"variants must be a dict; got {type(variants).__name__}"
        )
    if not variants:
        raise ValueError("variants must be a non-empty dict")
    for var_name, dim_value in variants.items():
        if not isinstance(var_name, str) or not var_name.strip():
            raise ValueError(
                f"variant names must be non-empty strings; got {var_name!r}"
            )
        if not isinstance(dim_value, (int, float)) or dim_value <= 0:
            raise ValueError(
                f"variant {var_name!r} value must be a positive number; "
                f"got {dim_value!r}"
            )
    if activate_at_end is not None and activate_at_end not in variants:
        raise ValueError(
            f"activate_at_end={activate_at_end!r} must be one of the "
            f"variant names: {sorted(variants.keys())!r}"
        )
    if not feature_name or not feature_name.strip():
        raise ValueError("feature_name must be a non-empty string")
    if not dimension_name or not dimension_name.strip():
        raise ValueError("dimension_name must be a non-empty string")

    # Pre-flight: confirm feature+dimension exist in the active part. Abort
    # before creating any configurations if not.
    part = client.get_active_part_info()
    feat = next((f for f in part.features if f.name == feature_name), None)
    if feat is None:
        available = [f.name for f in part.features]
        raise ValueError(
            f"Feature {feature_name!r} not found in active part. "
            f"Available features: {available!r}"
        )
    if dimension_name not in feat.dimensions:
        raise ValueError(
            f"Dimension {dimension_name!r} not found on feature "
            f"{feature_name!r}. Available dimensions: "
            f"{sorted(feat.dimensions.keys())!r}"
        )

    # Loop. If any step raises, propagate with partial-state info.
    created: list[str] = []
    try:
        for var_name, dim_value in variants.items():
            client.create_configuration(name=var_name, parent=parent_config)
            client.activate_configuration(var_name)
            client.modify_dimension(feature_name, dimension_name, float(dim_value))
            created.append(var_name)
    except Exception as e:
        # Re-raise with context so the user can clean up.
        raise type(e)(
            f"{e}\nbuild_variant_family failed after creating: {created!r}. "
            "Use delete_configuration to clean up if needed."
        ) from e

    # Optionally activate a specific variant.
    final_active: str | None = None
    if activate_at_end is not None:
        client.activate_configuration(activate_at_end)
        final_active = activate_at_end

    # Save once at the end (save flag rolls up across all configs).
    # Best-effort: a never-saved part can't be saved silently (no target
    # filename), but the configurations + dimensions ARE valid. Surface
    # the save status in the result rather than failing the whole composite.
    save_status: str
    try:
        client.save_active_document()
        save_status = "saved"
    except Exception as e:
        save_status = f"not_saved: {e}"

    return {
        "created": created,
        "active_at_end": final_active,
        "save_status": save_status,
    }


def _select_all_edges_or_raise(
    body_name: str | None, min_edge_length_mm: float, include_arcs: bool
) -> tuple[list[dict], dict, str | None]:
    """Shared edge-sweep front half of break_all_edges / fillet_all_edges:
    validate the filter args, enumerate, filter, content-address. Returns
    (selected_edges, chamfer/fillet kwargs, warning_or_None)."""
    if min_edge_length_mm < 0:
        raise ValueError(
            f"min_edge_length_mm must be >= 0; got {min_edge_length_mm}"
        )
    if body_name is not None and not body_name.strip():
        raise ValueError("body_name must be a non-empty string when provided")

    edges = client.list_edges(body_name)
    selected = _select_edges_for_break(edges, min_edge_length_mm, include_arcs)
    if not selected:
        raise SolidWorksError(
            f"No edges meet the filter (min_edge_length_mm="
            f"{min_edge_length_mm}, body_name={body_name!r}, "
            f"include_arcs={include_arcs}). The part may have no edges, "
            "only sub-threshold short edges, or only edge types this "
            "version doesn't recognize. Call list_edges() to inspect."
        )
    kwargs, warning = _content_edge_kwargs(selected)
    return selected, kwargs, warning


@mcp.tool()
def break_all_edges(
    distance_mm: float = 0.5,
    angle_deg: float = 45.0,
    min_edge_length_mm: float = 1.0,
    body_name: str | None = None,
    include_arcs: bool = True,
) -> dict:
    """Chamfer every edge (linear and circular by default).

    A one-call edge break/deburr: machined drawings call out edge breaks
    (ISO 13715) and parts are deburred before assembly. Replaces
    list_edges + filter + chamfer.

    Args:
        distance_mm: Chamfer leg length. Default 0.5mm — typical
            machined-edge deburr; 0.3mm for fine deburr, 1.0mm for noticeable
            lead-ins.
        angle_deg: Angle from the reference face. Default 45° (standard for
            ~99% of cases).
        min_edge_length_mm: Skip linear edges shorter than this. Default
            1.0mm — filters tiny sub-edges left by prior fillet/chamfer
            features. Circular edges (arc / circle) skip this filter — their
            `length_mm` is the chord length and isn't meaningful here.
        body_name: If given, only chamfer edges of that body. Else all solid
            bodies in the active part.
        include_arcs: If True (default), include arc and circle edges —
            required for round parts (shafts, flanges, discs) where every edge
            is circular. False = legacy linear-only behavior.

    Returns:
        {
          "feature": {"name": "Chamfer1", "type": "chamfer", "dimensions": {...}},
          "edges_chamfered": int,
        }

    Caveat: NOT parametric — a different distance_mm means deleting the
    feature first. The chamfer leaves many short sub-edges; a following
    fillet_all_edges re-processes them unless min_edge_length_mm filters them
    out. Use only one edge-break tool per part.

    Example — standard 0.5mm × 45° deburr on every edge:
        break_all_edges()

    Example — heavy 1mm × 45° on one body of a multi-body part:
        break_all_edges(distance_mm=1.0, body_name="Boss-Extrude2")

    Example — strict linear-only deburr (skip circular edges):
        break_all_edges(include_arcs=False)
    """
    _require_positive("distance_mm", distance_mm)
    if not (0 < angle_deg < 90):
        raise ValueError(f"angle_deg must be in (0, 90); got {angle_deg}")
    selected, kwargs, warning = _select_all_edges_or_raise(
        body_name, min_edge_length_mm, include_arcs
    )
    feature = client.chamfer(
        distance_mm=distance_mm,
        angle_deg=angle_deg,
        **kwargs,
    )
    result = {
        "feature": _feature_to_dict(feature),
        "edges_chamfered": len(selected),
    }
    if warning:
        result["warning"] = warning
    return result


@mcp.tool()
def fillet_all_edges(
    radius_mm: float = 1.0,
    tangent_propagation: bool = True,
    min_edge_length_mm: float = 1.0,
    body_name: str | None = None,
    include_arcs: bool = True,
) -> dict:
    """Fillet every edge (linear and circular by default).

    One-call edge softening: cast/forged parts get transition radii
    (ISO 8062), structural brackets get stress-relief fillets, injection-molded
    plastic parts need rounded edges.

    Args:
        radius_mm: Fillet radius. Default 1.0mm — typical machined-edge
            softening; 2-5mm for cast-part transitions, R = 0.5-1.5 ×
            wall_thickness for plastic ribs.
        tangent_propagation: If True (default), SW propagates the fillet along
            tangent-continuous neighboring edges, giving one smooth filleted
            region for rows of co-linear edges — what most "round everything"
            requests mean. False = strict per-edge fillets (each edge gets its
            own region).
        min_edge_length_mm: Skip linear edges shorter than this. Default
            1.0mm. Circular edges (arc / circle) skip this filter — their
            `length_mm` is the chord length and isn't meaningful here.
        body_name: If given, only fillet edges of that body.
        include_arcs: If True (default), include arc and circle edges —
            required for round parts (shafts, flanges, discs) where every edge
            is circular. False = legacy linear-only behavior.

    Returns:
        {
          "feature": {"name": "Fillet1", "type": "fillet", "dimensions": {...}},
          "edges_filleted": int,
        }

    Caveat: NOT parametric — changing the radius means deleting the feature.
    With tangent_propagation=True, SW merges adjacent edges into one filleted
    region, so the SW feature tree may show fewer "branches" than
    edges_filleted.

    Example — soften every edge of a bracket at R=1mm:
        fillet_all_edges()

    Example — large R=5mm transition on a cast housing, no tangent propagation:
        fillet_all_edges(radius_mm=5.0, tangent_propagation=False)

    Example — strict linear-only fillet (skip circular edges):
        fillet_all_edges(include_arcs=False)
    """
    _require_positive("radius_mm", radius_mm)
    selected, kwargs, warning = _select_all_edges_or_raise(
        body_name, min_edge_length_mm, include_arcs
    )
    feature = client.fillet(
        radius_mm=radius_mm,
        tangent_propagation=tangent_propagation,
        **kwargs,
    )
    result = {
        "feature": _feature_to_dict(feature),
        "edges_filleted": len(selected),
    }
    if warning:
        result["warning"] = warning
    return result


@mcp.tool()
def add_drill_pattern(
    hole_type: str,
    size: str,
    positions_mm: list[list[float]],
    plane: str | None = None,
    face_centroid_mm: list[float] | None = None,
    end_condition: str = "blind",
    depth_mm: float = 0.0,
    counterbore_depth_mm: float | None = None,
) -> dict:
    """Drill N holes at given positions using ISO metric standards.

    E.g. "drill 4 M8 tapped holes in the corners of this plate, 15mm deep".
    The equivalent of N hole_wizard calls in one go, with bore diameters from
    ISO 2306 (tap), ISO 273 (clearance), ISO 4762 (counterbore for socket-head
    cap screws).

    Args:
        hole_type: 'tap' (threaded), 'clearance' (bolt pass-through), or
            'counterbore' (recess for socket-head cap screws).
        size: ISO M5–M12 nominal. Tap + clearance accept M5/M6/M8/M10/M12;
            counterbore accepts M5/M6/M8/M10 (no M12 in v1).
        positions_mm: [x_mm, y_mm] points in the plane/face local frame. At
            least 1; no duplicates within 0.01mm.
        plane: 'front' | 'top' | 'right' (the names in your SolidWorks
            UI language also accepted), or a user-created
            plane (e.g. 'Plane1'). Mutually exclusive with face_centroid_mm.
        face_centroid_mm: Face centroid from list_faces() — mutually exclusive
            with plane. Use for face-anchored drilling (e.g. mounting holes on
            a body's top face).
        end_condition: 'blind' (depth-controlled, depth_mm required) or
            'through_all' (through the body, depth ignored).
        depth_mm: Hole depth for blind. Required if end_condition='blind'.
        counterbore_depth_mm: Counterbore recess depth (hole_type=
            'counterbore' only). Defaults to the ISO 4762 head height for the
            size (M5→5, M6→6, M8→8, M10→10).

    Returns dict:
        feature_names: 1 entry for tap/clearance, 2 for counterbore (the bore
            + the recess).
        hole_count: number of holes drilled.
        hole_diameter_mm: bore diameter (from the ISO lookup).
        counterbore_diameter_mm: counterbore only (else None).
        counterbore_depth_mm: actual depth used (else None).

    Caveat (v1): holes appear as Cut-Extrude features in the SW feature tree,
    NOT as Hole Wizard tapped-hole / counterbore features, with no cosmetic
    threads. For a single hole with proper Hole Wizard styling + cosmetic
    threads, use hole_wizard directly. This composite is for multi-position
    patterns where hole_wizard's one-hole-per-call limit is impractical.

    Example — 4x M8 tapped holes in a 50x50 plate's corners:
        add_drill_pattern(
            'tap', 'M8',
            positions_mm=[[10, 10], [40, 10], [10, 40], [40, 40]],
            plane='front',
            end_condition='blind',
            depth_mm=15,
        )

    Example — 2x M6 counterbores on the top face of an existing body:
        faces = list_faces()
        top = max((f for f in faces if f['normal'][2] > 0.9),
                  key=lambda f: f['centroid_mm'][2])
        add_drill_pattern(
            'counterbore', 'M6',
            positions_mm=[[20, 20], [60, 20]],
            face_centroid_mm=top['centroid_mm'],
            end_condition='blind', depth_mm=10,
        )
    """
    # Validation up front (rule §2 — no state change on error).
    if hole_type not in _DRILL_PATTERN_VALID_TYPES:
        raise ValueError(
            f"hole_type must be one of {list(_DRILL_PATTERN_VALID_TYPES)}; "
            f"got {hole_type!r}"
        )
    valid_sizes = (
        _DRILL_SIZES if hole_type in ("tap", "clearance")
        else _DRILL_SIZES_COUNTERBORE
    )
    if size not in valid_sizes:
        raise ValueError(
            f"size {size!r} not supported for hole_type={hole_type!r}; "
            f"allowed: {list(valid_sizes)}"
        )
    if (plane is None) == (face_centroid_mm is None):
        raise ValueError(
            "must provide exactly one of `plane` or `face_centroid_mm` "
            "(they are mutually exclusive — plane-anchored vs face-anchored)"
        )
    if not isinstance(positions_mm, list) or not positions_mm:
        raise ValueError(
            "positions_mm must be a non-empty list of [x_mm, y_mm] entries"
        )
    seen: list[tuple[float, float]] = []
    for i, pos in enumerate(positions_mm):
        if not isinstance(pos, (list, tuple)) or len(pos) != 2:
            raise ValueError(
                f"positions_mm[{i}] must be a 2-element [x_mm, y_mm]; "
                f"got {pos!r}"
            )
        x, y = float(pos[0]), float(pos[1])
        for sx, sy in seen:
            if abs(sx - x) < 0.01 and abs(sy - y) < 0.01:
                raise ValueError(
                    f"positions_mm[{i}]=[{x}, {y}] duplicates an earlier "
                    "position within 0.01mm tolerance"
                )
        seen.append((x, y))
    if end_condition not in ("blind", "through_all"):
        raise ValueError(
            f"end_condition must be 'blind' or 'through_all'; "
            f"got {end_condition!r}"
        )
    if end_condition == "blind" and depth_mm <= 0:
        raise ValueError(
            "depth_mm must be positive when end_condition='blind'"
        )
    if face_centroid_mm is not None and (
        not isinstance(face_centroid_mm, (list, tuple))
        or len(face_centroid_mm) != 3
    ):
        raise ValueError(
            "face_centroid_mm must be a 3-element [x, y, z] list/tuple"
        )

    cbore_depth: float | None = None
    cbore_dia: float | None = None
    if hole_type == "counterbore":
        cbore_depth = (
            float(counterbore_depth_mm)
            if counterbore_depth_mm is not None
            else _DRILL_PATTERN_CBORE_DEPTH_MM[size]
        )
        _require_positive("counterbore_depth_mm", cbore_depth)
        if end_condition == "blind" and cbore_depth >= depth_mm:
            raise ValueError(
                f"counterbore_depth_mm={cbore_depth} must be less than "
                f"depth_mm={depth_mm} (recess can't reach the bore bottom)"
            )
        cbore_dia = _DRILL_PATTERN_CBORE_DIAMETER_MM[size]

    bore_dia = _ISO_HOLE_BORE_MM[(hole_type, size)]

    # Sketch the bore + cut. CBORE adds a second pass (larger circles,
    # shallower blind cut) for the recess. Both passes share the same
    # plane / face anchor and position list — the only thing that
    # differs is the circle radius, depth, and end condition.
    feature_names: list[str] = []
    feature_names.append(_drill_circles_and_cut(
        plane, face_centroid_mm, seen, bore_dia / 2.0,
        depth_mm=depth_mm if end_condition == "blind" else 0.0,
        end_condition=end_condition,
    ).name)
    if hole_type == "counterbore":
        feature_names.append(_drill_circles_and_cut(
            plane, face_centroid_mm, seen, cbore_dia / 2.0,
            depth_mm=cbore_depth,
            end_condition="blind",
        ).name)

    return {
        "feature_names": feature_names,
        "hole_count": len(seen),
        "hole_diameter_mm": float(bore_dia),
        "counterbore_diameter_mm": cbore_dia,
        "counterbore_depth_mm": cbore_depth,
    }


def _select_edges_for_break(
    edges: list[dict],
    min_edge_length_mm: float,
    include_arcs: bool,
) -> list[dict]:
    """Filter `list_edges` output for break_all_edges / fillet_all_edges.

    Linear edges keep the length-threshold filter (sub-edges from prior
    chamfer/fillet features get skipped). Circular edges (`arc`,
    `circle`) bypass the length filter — their `length_mm` is the
    chord length and isn't meaningful for the break/round decision.
    Unknown types (`other`) always skip — passing them to chamfer/fillet
    would likely fail at COM time.
    """
    selected: list[dict] = []
    for e in edges:
        etype = e.get("type")
        if etype == "line":
            length = e.get("length_mm")
            if length is not None and length >= min_edge_length_mm:
                selected.append(e)
        elif include_arcs and etype in ("arc", "circle"):
            selected.append(e)
        # "other" / unknown: skip silently.
    return selected


def _content_edge_kwargs(selected: list[dict]) -> tuple[dict, str | None]:
    """Build DURABLE content-addressing kwargs for chamfer/fillet from a
    selected edge list. Lines -> edge_midpoints_mm, circles -> edge_circles,
    combined in one call (the validator allows the two content paths together,
    and one feature survives a rebuild that reorders edge indices).

    Falls back to the fragile edge_indices path for the WHOLE call only if a
    selected circle lacks center geometry (CircleParams unavailable on the
    binding), since index and content addresses can't be mixed. Returns
    (kwargs, warning_or_None).
    """
    lines = [e for e in selected if e.get("type") == "line"]
    circles = [
        e for e in selected
        if e.get("type") in ("arc", "circle")
        and e.get("center_mm") and e.get("radius_mm") is not None
    ]
    degraded = [
        e for e in selected
        if e.get("type") in ("arc", "circle")
        and not (e.get("center_mm") and e.get("radius_mm") is not None)
    ]
    if degraded:
        return (
            {"edge_indices": [
                {"body_name": e["body_name"], "index": e["index"]}
                for e in selected
            ]},
            f"{len(degraded)} circular edge(s) lacked center geometry "
            "(CircleParams unavailable); fell back to fragile edge_indices "
            "for the whole call.",
        )
    # A rim split by a slot yields 2+ arc edges on ONE circle — identical
    # content addresses that the COM resolver correctly rejects as ambiguous.
    # Fall back to edge_indices for the whole call (indices were read fresh
    # from the same list_edges snapshot, so the fragility window is one call).
    groups: dict[tuple, int] = {}
    for e in circles:
        key = (tuple(round(float(c), 3) for c in e["center_mm"]),
               round(float(e["radius_mm"]), 3))
        groups[key] = groups.get(key, 0) + 1
    shared = {k: n for k, n in groups.items() if n > 1}
    if shared:
        return (
            {"edge_indices": [
                {"body_name": e["body_name"], "index": e["index"]}
                for e in selected
            ]},
            f"{sum(shared.values())} circular edge(s) share "
            f"{len(shared)} circle address(es) (split/interrupted rim) — "
            "content addressing would be ambiguous; fell back to fragile "
            "edge_indices for the whole call.",
        )
    kwargs: dict = {}
    if lines:
        kwargs["edge_midpoints_mm"] = [e["midpoint_mm"] for e in lines]
    if circles:
        kwargs["edge_circles"] = [
            {"center_mm": e["center_mm"], "radius_mm": e["radius_mm"]}
            for e in circles
        ]
    return kwargs, None


def _drill_circles_and_cut(
    plane: str | None,
    face_centroid_mm: list[float] | None,
    positions_mm: list[tuple[float, float]],
    radius_mm: float,
    *,
    depth_mm: float,
    end_condition: str,
):
    """Open a sketch (plane- or face-anchored), draw N circles, extrude_cut.

    Returns the new Feature. Used by add_drill_pattern's bore + CBORE
    passes; same semantics as the equivalent inline block in
    add_bolt_circle (could be unified if a third call-site shows up).
    """
    if plane is not None:
        client.create_sketch(plane)
    else:
        client.create_sketch_on_face(face_centroid_mm)
    for x, y in positions_mm:
        client.create_circle(x, y, radius_mm)
    return client.extrude_cut(depth_mm=depth_mm, end_condition=end_condition)


# Step count cap for build_stepped_shaft. Real turned shafts rarely exceed
# 6-8 steps; 20 leaves headroom but rejects degenerate inputs like range(10000).
_STEPPED_SHAFT_MAX_STEPS = 20


@mcp.tool()
@_batched()
def build_stepped_shaft(
    diameters_mm: list[float],
    lengths_mm: list[float],
    angle_deg: float = 360.0,
    merge: bool = True,
) -> dict:
    """Build a stepped (multi-diameter) cylindrical shaft in one call.

    Standard turned-part workflow: drive shafts, stepped pins, pulleys, output
    shafts. E.g. "a shaft Ø10×20, then Ø20×30, then Ø15×15" is
        build_stepped_shaft(diameters_mm=[10, 20, 15], lengths_mm=[20, 30, 15])
    Composes:
        create_reference_axis(front, top)   -> X axis through origin
        create_sketch("front")              -> profile in XY plane
        create_line × N                     -> stepped half-silhouette
        revolve_sketch(axis_name)           -> boss-revolve

    Args:
        diameters_mm: Step diameters in mm, one per step. 1..20 entries, all
            > 0. No taper in v1 — each step is a constant-diameter cylinder.
        lengths_mm: Step lengths in mm, same length as diameters_mm. All > 0.
        angle_deg: Revolve angle in (0, 360]. Default 360 = full revolution.
            Partial angles produce a sector (useful for cams or half-housings).
        merge: True (default) merges with adjacent solid material. False keeps
            the shaft as a separate body (multi-body modeling).

    Returns dict:
        name, type, dimensions: standard Feature info from revolve_sketch
            (type='boss_revolve', D1=angle_deg).
        axis_name: the reference axis created (e.g. "Axis1"; locale-dependent),
            reusable in circular_pattern or further revolve calls.
        step_count, total_length_mm, max_diameter_mm: computed metadata to
            verify against intent.

    Caveat (v1 orientation): the shaft always grows along the +X world axis
    from the origin, sketched on the Front plane. To orient differently, use
    revolve_sketch directly with a custom axis + sketch plane.

    Caveat (transitions): each step is a square shoulder (no fillet/chamfer
    between steps). Post-process the resulting edges with fillet/chamfer if
    smoother transitions are needed.

    Caveat (no taper): each step is a pure cylinder. For tapered shafts
    (e.g. conical sections), use revolve_sketch with a triangular profile
    section.
    """
    # Validation up front (rule §2 — no state change on error).
    if not isinstance(diameters_mm, list) or not diameters_mm:
        raise ValueError(
            "diameters_mm must be a non-empty list of positive floats"
        )
    if not isinstance(lengths_mm, list):
        raise ValueError("lengths_mm must be a list of positive floats")
    if len(diameters_mm) != len(lengths_mm):
        raise ValueError(
            f"diameters_mm and lengths_mm must have the same length; "
            f"got {len(diameters_mm)} diameters and {len(lengths_mm)} lengths"
        )
    if len(diameters_mm) > _STEPPED_SHAFT_MAX_STEPS:
        raise ValueError(
            f"step count {len(diameters_mm)} exceeds the v1 cap of "
            f"{_STEPPED_SHAFT_MAX_STEPS}; consolidate same-diameter sections"
        )
    for i, d in enumerate(diameters_mm):
        if not isinstance(d, (int, float)) or d <= 0:
            raise ValueError(
                f"diameters_mm[{i}]={d!r} must be positive (cones / "
                "zero-diameter sections not supported in v1)"
            )
    for i, L in enumerate(lengths_mm):
        if not isinstance(L, (int, float)) or L <= 0:
            raise ValueError(
                f"lengths_mm[{i}]={L!r} must be positive"
            )
    if not (0 < angle_deg <= 360):
        raise ValueError(
            f"angle_deg must be in (0, 360]; got {angle_deg}"
        )

    # Compute the stepped half-profile. X = axial along shaft, Y = radial
    # half-diameter. Skip zero-length radial transitions (consecutive equal
    # diameters) — SW would reject zero-length sketch lines.
    x = 0.0
    prev_r = 0.0
    vertices: list[tuple[float, float]] = [(0.0, 0.0)]
    for d, L in zip(diameters_mm, lengths_mm):
        r = float(d) / 2.0
        if abs(r - prev_r) > 1e-9:
            vertices.append((x, r))
        vertices.append((x + float(L), r))
        x += float(L)
        prev_r = r
    vertices.append((x, 0.0))  # close down to axis at far end

    total_length_mm = float(x)
    max_diameter_mm = float(max(diameters_mm))

    # Build it: axis -> sketch -> profile lines -> revolve.
    axis = client.create_reference_axis("front", reference_2="top")
    client.create_sketch("front")
    # Draw profile segments. Closing segment from last vertex back to (0,0)
    # lies on the rotation axis itself — SW accepts axis-coincident edges.
    closed_path = vertices + [vertices[0]]
    for (x1, y1), (x2, y2) in zip(closed_path, closed_path[1:]):
        if abs(x2 - x1) < 1e-9 and abs(y2 - y1) < 1e-9:
            continue  # skip degenerate zero-length segments
        client.create_line(x1, y1, x2, y2)
    feature = client.revolve_sketch(
        axis_name=axis["name"],
        angle_deg=angle_deg,
        merge=merge,
    )
    return {
        "name": feature.name,
        "type": feature.type,
        "dimensions": feature.dimensions,
        "axis_name": axis["name"],
        "step_count": len(diameters_mm),
        "total_length_mm": total_length_mm,
        "max_diameter_mm": max_diameter_mm,
    }


@mcp.tool()
@_batched()
def build_threaded_boss(
    plane: str,
    center_x_mm: float,
    center_y_mm: float,
    outer_diameter_mm: float,
    height_mm: float,
    thread_size: str,
    thread_depth_mm: float | None = None,
    end_condition: str = "blind",
    reverse_extrude: bool = False,
    tap_target_bodies: list[str] | None = None,
) -> dict:
    """Threaded boss: a cylindrical boss with a centered tap hole, in one call.

    Common uses: threaded posts on housings, screw bosses, mounting bosses on
    stamped/cast brackets, sensor mounts. Example request: "add an M8 threaded
    boss at the center, Ø20mm × 12mm tall, 10mm thread". Composes:
        outer disk    -> extrude_sketch  (the boss body)
        tap hole      -> extrude_cut    (ISO 2306 tap-drill diameter)

    Args:
        plane: 'front' | 'top' | 'right' (the names in your SolidWorks
            UI language also accepted), or a custom plane
            name returned by create_reference_plane.
        center_x_mm, center_y_mm: Boss center in sketch coords.
        outer_diameter_mm: Boss OD. Must be > 0 and > the tap-drill diameter
            (the boss needs a wall around the tap).
        height_mm: Boss extrusion height. Must be > 0.
        thread_size: ISO metric — 'M5' | 'M6' | 'M8' | 'M10' | 'M12'. The
            tap-drill diameter comes from ISO 2306 coarse pitch (M5 → 4.2,
            M6 → 5.0, M8 → 6.8, M10 → 8.5, M12 → 10.2).
        thread_depth_mm: Tap depth in mm. Default = 0.8 × height_mm (leaves
            20% of the boss as a solid base, typical for cast/machined bosses).
            Must be ≤ height_mm if blind.
        end_condition: 'blind' (depth-controlled, default) or 'through_all'
            (passes through the boss + any material below).
        reverse_extrude: If True, the boss grows opposite the SW-default
            direction along the sketch-plane normal, to sit on the opposite
            side of the parent body.
        tap_target_bodies: Restrict the tap cut to these body names (from
            get_active_part_info "bodies"); None lets SW cut every body the tap
            intersects. Pass [the boss/parent body] to keep a through_all tap
            from punching unintended bodies below it.

    Returns dict:
        boss: Feature info for the cylinder (type=boss_extrude).
        tap_hole: Feature info for the tap (type=cut_extrude).
        thread_size, tap_drill_diameter_mm, thread_depth_mm: echo back the
            standard data for LLM verification.

    Caveat (v1): the tap hole is a Cut-Extrude feature, NOT a Hole Wizard
    Tapped Hole, and has no cosmetic threads. For a Hole Wizard tap with
    cosmetic threads, build the boss with build_flange_boss, then run
    hole_wizard on the boss face.

    Example — M8 threaded boss on top face, Ø20×12mm, 10mm tap:
        build_threaded_boss('top', 0, 0, 20, 12, 'M8', thread_depth_mm=10)

    Example — M6 through-tapped boss for a brass insert:
        build_threaded_boss('top', 25, 0, 16, 8, 'M6',
                            end_condition='through_all')
    """
    # Validation up front (rule §2 — no state change on error).
    _require_plane(plane)
    _require_positive("outer_diameter_mm", outer_diameter_mm)
    _require_positive("height_mm", height_mm)
    if thread_size not in _DRILL_SIZES:
        raise ValueError(
            f"thread_size {thread_size!r} not supported; "
            f"allowed: {list(_DRILL_SIZES)}"
        )
    if end_condition not in ("blind", "through_all"):
        raise ValueError(
            f"end_condition must be 'blind' or 'through_all'; "
            f"got {end_condition!r}"
        )

    tap_drill_dia = _ISO_HOLE_BORE_MM[("tap", thread_size)]
    if outer_diameter_mm <= tap_drill_dia:
        raise ValueError(
            f"outer_diameter_mm ({outer_diameter_mm}) must be larger than "
            f"the {thread_size} tap-drill diameter ({tap_drill_dia}mm) — "
            "otherwise the tap punches through the boss wall."
        )

    # Resolve tap depth: explicit > default (80% of height for blind).
    if end_condition == "blind":
        if thread_depth_mm is None:
            actual_depth_mm = 0.8 * height_mm
        else:
            actual_depth_mm = float(thread_depth_mm)
        if actual_depth_mm <= 0:
            raise ValueError(
                f"thread_depth_mm must be positive when blind; "
                f"got {actual_depth_mm}"
            )
        if actual_depth_mm > height_mm:
            raise ValueError(
                f"thread_depth_mm ({actual_depth_mm}) cannot exceed "
                f"height_mm ({height_mm}) for a blind tap."
            )
    else:
        # through_all: depth is ignored by extrude_cut; report 0.0.
        if thread_depth_mm is not None:
            raise ValueError(
                "thread_depth_mm is only meaningful when "
                "end_condition='blind'; omit it for through_all."
            )
        actual_depth_mm = 0.0

    # Build it: boss disk -> tap hole.
    client.create_sketch(plane)
    client.create_circle(center_x_mm, center_y_mm, outer_diameter_mm / 2.0)
    boss = client.extrude_sketch(
        depth_mm=height_mm,
        reverse_direction=reverse_extrude,
    )

    client.create_sketch(plane)
    client.create_circle(center_x_mm, center_y_mm, tap_drill_dia / 2.0)
    # The tap hole chases the boss: a reversed boss lives on the other side
    # of the sketch plane, so the cut reverses with it.
    if end_condition == "blind":
        tap_hole = client.extrude_cut(
            depth_mm=actual_depth_mm,
            end_condition="blind",
            target_bodies=tap_target_bodies,
            reverse_direction=reverse_extrude,
        )
    else:
        tap_hole = client.extrude_cut(
            end_condition="through_all",
            target_bodies=tap_target_bodies,
            reverse_direction=reverse_extrude,
        )

    return {
        "boss": _feature_to_dict(boss),
        "tap_hole": _feature_to_dict(tap_hole),
        "thread_size": thread_size,
        "tap_drill_diameter_mm": float(tap_drill_dia),
        "thread_depth_mm": float(actual_depth_mm),
    }


@mcp.tool()
@_batched()
def build_l_bracket(
    leg1_length_mm: float,
    leg2_length_mm: float,
    width_mm: float,
    thickness_mm: float = 5.0,
    leg1_bolt_count: int = 2,
    leg2_bolt_count: int = 2,
    bolt_hole_diameter_mm: float = 8.5,
    bolt_hole_inset_mm: float = 15.0,
) -> dict:
    """L-shaped bracket with bolt holes on each leg, in one call.

    Example request: "L bracket to mount the sensor to the housing, 50×80×40mm
    with 2 M8 holes on each face". Wraps the extrude-L-profile + bolt-cut flow.
    Composes:
        create_sketch("front") + 6×create_line  -> L-profile
        extrude_sketch(width)                   -> L body
        create_sketch("right"/"top") + create_circle×N + extrude_cut × 2
                                                -> bolt holes through each leg

    Args:
        leg1_length_mm: Length of the first leg (vertical leg in the standard
            orientation). Must be > 2×thickness_mm.
        leg2_length_mm: Length of the second leg (horizontal leg). Must be
            > 2×thickness_mm.
        width_mm: Bracket depth (out-of-page in side view). Must be > 0.
        thickness_mm: Wall thickness, same for both legs. Default 5mm
            (typical stamped steel).
        leg1_bolt_count: Number of bolt holes through leg 1, 0..6. 0 = no
            bolts on this leg (one-sided bracket). Default 2.
        leg2_bolt_count: Same for leg 2. Default 2.
        bolt_hole_diameter_mm: Through-hole diameter for each bolt. Default
            8.5mm = ISO 273 medium fit for M8.
        bolt_hole_inset_mm: Distance from leg edge to first/last bolt center
            (mm). Default 15. Constraint: 2×inset + bolt_hole_diameter must fit
            in each leg's length.

    Returns dict:
        body: Feature info for the L-shape extrude (boss_extrude).
        leg1_bolts: Feature info for the leg-1 cut, or None if
            leg1_bolt_count=0.
        leg2_bolts: Feature info for the leg-2 cut, or None if
            leg2_bolt_count=0.
        leg1_length_mm, leg2_length_mm, width_mm, thickness_mm,
            leg1_bolt_count, leg2_bolt_count: echo back the input
            dimensions for LLM verification.

    Geometry (orientation contract):
        - L-profile in Front plane (XY): leg1 along +Y, leg2 along +X
        - Inside corner of L at world (thickness, thickness, 0)
        - Body extruded +Z by width_mm
        - Outer face of leg 1 = -X face (X=0); bolts drilled in +X
        - Outer face of leg 2 = -Y face (Y=0); bolts drilled in +Y

    Caveat (no inside fillet): the inside corner of the L is sharp. For stress
    relief, post-process with `fillet` on the inside-corner edge (find it with
    list_edges); typical R = 1×thickness.

    Example — wall bracket 60×80mm × 40 wide × 4mm thick, M6 bolts, 2 per leg:
        build_l_bracket(
            leg1_length_mm=60,
            leg2_length_mm=80,
            width_mm=40,
            thickness_mm=4,
            bolt_hole_diameter_mm=6.6,    # M6 ISO 273
        )
    """
    # Validation up front (rule §2 — no state change on error).
    _require_positive("leg1_length_mm", leg1_length_mm)
    _require_positive("leg2_length_mm", leg2_length_mm)
    _require_positive("width_mm", width_mm)
    _require_positive("thickness_mm", thickness_mm)
    if leg1_length_mm <= 2 * thickness_mm:
        raise ValueError(
            f"leg1_length_mm ({leg1_length_mm}) must be larger than "
            f"2×thickness_mm ({2 * thickness_mm}) — otherwise the leg "
            "is entirely consumed by the corner."
        )
    if leg2_length_mm <= 2 * thickness_mm:
        raise ValueError(
            f"leg2_length_mm ({leg2_length_mm}) must be larger than "
            f"2×thickness_mm ({2 * thickness_mm})."
        )
    if leg1_bolt_count < 0 or leg1_bolt_count > 6:
        raise ValueError(
            f"leg1_bolt_count must be in [0, 6]; got {leg1_bolt_count}"
        )
    if leg2_bolt_count < 0 or leg2_bolt_count > 6:
        raise ValueError(
            f"leg2_bolt_count must be in [0, 6]; got {leg2_bolt_count}"
        )
    if bolt_hole_diameter_mm <= 0:
        raise ValueError(
            f"bolt_hole_diameter_mm must be positive; "
            f"got {bolt_hole_diameter_mm}"
        )
    if bolt_hole_inset_mm <= 0:
        raise ValueError(
            f"bolt_hole_inset_mm must be positive; "
            f"got {bolt_hole_inset_mm}"
        )
    # Bolts must fit in each leg if there are any.
    if leg1_bolt_count > 0:
        min_leg1 = 2 * bolt_hole_inset_mm + bolt_hole_diameter_mm
        if leg1_length_mm < min_leg1:
            raise ValueError(
                f"leg1_length_mm ({leg1_length_mm}) too short for "
                f"{leg1_bolt_count} bolt(s) at inset {bolt_hole_inset_mm}mm "
                f"with diameter {bolt_hole_diameter_mm}mm — needs at least "
                f"{min_leg1}mm."
            )
    if leg2_bolt_count > 0:
        min_leg2 = 2 * bolt_hole_inset_mm + bolt_hole_diameter_mm
        if leg2_length_mm < min_leg2:
            raise ValueError(
                f"leg2_length_mm ({leg2_length_mm}) too short for "
                f"{leg2_bolt_count} bolt(s) at inset {bolt_hole_inset_mm}mm "
                f"with diameter {bolt_hole_diameter_mm}mm — needs at least "
                f"{min_leg2}mm."
            )

    # Build the L-profile body.
    # Profile (CCW closed polygon, X right and Y up in the Front plane):
    #   1. (0, 0)              -> (leg2, 0)            bottom of leg 2
    #   2. (leg2, 0)           -> (leg2, thick)        right end of leg 2
    #   3. (leg2, thick)       -> (thick, thick)       top of leg 2 (inner)
    #   4. (thick, thick)      -> (thick, leg1)        right side of leg 1 (inner)
    #   5. (thick, leg1)       -> (0, leg1)            top of leg 1
    #   6. (0, leg1)           -> (0, 0)               left side of leg 1
    leg1 = leg1_length_mm
    leg2 = leg2_length_mm
    thick = thickness_mm
    client.create_sketch("front")
    client.create_line(0, 0, leg2, 0)
    client.create_line(leg2, 0, leg2, thick)
    client.create_line(leg2, thick, thick, thick)
    client.create_line(thick, thick, thick, leg1)
    client.create_line(thick, leg1, 0, leg1)
    client.create_line(0, leg1, 0, 0)
    body = client.extrude_sketch(depth_mm=width_mm)

    # Helper: linspace bolt centers between [inset, leg_length-inset].
    # For N=1, place at the midpoint of the leg. For N>=2, evenly
    # distribute starting at inset.
    def _bolt_positions(leg_length: float, count: int, inset: float) -> list[float]:
        if count <= 0:
            return []
        if count == 1:
            return [leg_length / 2.0]
        step = (leg_length - 2 * inset) / (count - 1)
        return [inset + i * step for i in range(count)]

    # Drill leg 1 bolts on the Right plane (X=0, normal +X — coincident
    # with leg1's outer -X face). Default cut direction is +X, drilling
    # through leg1's thickness. Sketch axis convention on Right plane:
    # sketch +X = world -Z, sketch +Y = world +Y, origin at part origin.
    # To place a bolt at world (0, y_pos, z_pos), use sketch (-z_pos, y_pos).
    leg1_bolts = None
    if leg1_bolt_count > 0:
        client.create_sketch("right")
        for y_pos in _bolt_positions(leg1, leg1_bolt_count, bolt_hole_inset_mm):
            client.create_circle(
                -width_mm / 2.0,  # sketch_X = -z_world (z=width/2)
                y_pos,            # sketch_Y = y_world
                bolt_hole_diameter_mm / 2.0,
            )
        leg1_bolts = client.extrude_cut(
            depth_mm=thickness_mm, end_condition="blind",
        )

    # Drill leg 2 bolts on the Top plane (Y=0, normal +Y — coincident
    # with leg2's outer -Y face). Sketch axis convention on Top plane:
    # sketch +X = world +X, sketch +Y = world -Z, origin at part origin.
    # To place a bolt at world (x_pos, 0, z_pos), use sketch (x_pos, -z_pos).
    leg2_bolts = None
    if leg2_bolt_count > 0:
        client.create_sketch("top")
        for x_pos in _bolt_positions(leg2, leg2_bolt_count, bolt_hole_inset_mm):
            client.create_circle(
                x_pos,             # sketch_X = x_world
                -width_mm / 2.0,   # sketch_Y = -z_world
                bolt_hole_diameter_mm / 2.0,
            )
        leg2_bolts = client.extrude_cut(
            depth_mm=thickness_mm, end_condition="blind",
        )

    return {
        "body": _feature_to_dict(body),
        "leg1_bolts": (
            _feature_to_dict(leg1_bolts)
            if leg1_bolts is not None else None
        ),
        "leg2_bolts": (
            _feature_to_dict(leg2_bolts)
            if leg2_bolts is not None else None
        ),
        "leg1_length_mm": float(leg1_length_mm),
        "leg2_length_mm": float(leg2_length_mm),
        "width_mm": float(width_mm),
        "thickness_mm": float(thickness_mm),
        "leg1_bolt_count": int(leg1_bolt_count),
        "leg2_bolt_count": int(leg2_bolt_count),
    }


@mcp.tool()
def add_end_keyway(
    end: str,
    diameter_at_end_mm: float,
    keyway_width_mm: float = 5.0,
    keyway_length_mm: float = 15.0,
    keyway_depth_mm: float = 2.5,
    axial_offset_from_end_mm: float = 5.0,
) -> dict:
    """Keyway: a DIN 6885-style axial keyway cut into a shaft end.

    Example request: "add a keyway at the left end of the shaft, 6mm wide, 20mm
    long, 3mm deep, 5mm in from the end". Operates on the active part and
    assumes a shaft along world X already exists (typically just built with
    `build_stepped_shaft`). Composes:
        create_reference_plane("top", offset = D/2)  -> tangent plane on
                                                        top of the shaft
        create_sketch(<new plane name>)               -> slot sketch
        create_slot(...)                              -> keyway profile
        extrude_cut(depth, reverse_direction=True)    -> cut INTO body

    CRITICAL — `reverse_direction=True` is non-obvious here. For offset-plane
    sketches the default extrude_cut direction goes AWAY from the body: the
    tangent plane's outward normal is +Y, but the shaft is below the plane at
    Y < D/2. reverse_direction=True cuts from the plane DOWN into the shaft.
    Without it the cut is a no-op (it cuts empty space above the cylinder).

    Args:
        end: "start" (the X=0 end; keyway sits at axial_offset from the min-X
            face) or "end" (the far +X end; keyway sits at axial_offset from
            the max-X face). End position resolved best-effort via
            get_bounding_box on the active part.
        diameter_at_end_mm: Shaft diameter at the end being cut; sets the
            tangent-plane offset (= D/2). Must be > `keyway_depth_mm + 1.0`
            (at least 1mm of material must remain below the cut).
        keyway_width_mm: Slot width perpendicular to the shaft axis. Standard
            DIN 6885 widths (Ø range → width): Ø6-8 → 3mm, Ø10-12 → 4mm,
            Ø13-17 → 5mm, Ø18-22 → 6mm, Ø22-30 → 8mm, Ø30-38 → 10mm.
            Default 5mm (covers Ø13-17).
        keyway_length_mm: Total axial slot length (including rounded ends).
            Must be > width (slot = rectangle + 2 semicircles; degenerate when
            length ≤ width). Default 15mm.
        keyway_depth_mm: Cut depth from the shaft surface inward. Standard
            ~D/8 for power transmission. Default 2.5mm.
        axial_offset_from_end_mm: Distance from the shaft end face to the
            nearest slot edge. Default 5mm (typical clearance for keystock
            insertion).

    Returns dict:
        cut: Feature info for the extrude_cut (cut_extrude).
        plane: Plane dict (name, parent_plane, offset_mm) for the tangent
            reference plane.
        input echoes (end, diameter_at_end_mm, keyway_*_mm,
            axial_offset_from_end_mm).
        keyway_start_x_mm, keyway_end_x_mm: DERIVED world-X positions of the
            slot edges; use them to verify the cut landed where intended.
        shaft_bbox_mm: {"min", "max", "size"}, the bbox the axial position was
            resolved from, so the caller can audit the best-effort end
            resolution (multi-feature parts, e.g. shaft plus flange disk or end
            cap, may have bbox X-extremes that aren't the shaft tip).
        warning: present (string) ONLY if the resolved keyway overlaps the
            bbox extent; non-fatal, surfaces the question without raising.

    Caveat (orientation): assumes shaft axis = world +X, cross-section centered
    on Y=Z=0 (build_stepped_shaft's contract). For shafts in any other
    orientation, use the primitive chain (create_reference_plane →
    create_sketch → create_slot → extrude_cut(reverse_direction=True)) directly.
    """
    # Validation up front (rule §2 — no state change on error).
    if end not in ("start", "end"):
        raise ValueError(
            f"end must be 'start' or 'end'; got {end!r}"
        )
    _require_positive("diameter_at_end_mm", diameter_at_end_mm)
    _require_positive("keyway_width_mm", keyway_width_mm)
    _require_positive("keyway_length_mm", keyway_length_mm)
    _require_positive("keyway_depth_mm", keyway_depth_mm)
    if axial_offset_from_end_mm < 0:
        raise ValueError(
            f"axial_offset_from_end_mm must be >= 0; "
            f"got {axial_offset_from_end_mm}"
        )
    if keyway_length_mm <= keyway_width_mm:
        raise ValueError(
            f"keyway_length_mm ({keyway_length_mm}) must be greater than "
            f"keyway_width_mm ({keyway_width_mm}) — slot is rectangle + "
            "2 semicircles; degenerate when length ≤ width."
        )
    if diameter_at_end_mm <= keyway_depth_mm + 1.0:
        raise ValueError(
            f"diameter_at_end_mm ({diameter_at_end_mm}) must be greater "
            f"than keyway_depth_mm + 1.0 ({keyway_depth_mm + 1.0}) — "
            "need at least 1mm of material below the cut for shaft "
            "integrity."
        )

    # Resolve the axial position of the slot via the bbox on the active
    # part. Best-effort: multi-feature parts (shaft + flange + etc.) may
    # have bbox X-extremes that don't correspond to the shaft tip.
    bbox = client.get_bounding_box()
    x_min = bbox["min_mm"][0]
    x_max = bbox["max_mm"][0]

    if end == "start":
        keyway_start_x = x_min + axial_offset_from_end_mm
        keyway_end_x = keyway_start_x + keyway_length_mm
    else:  # end == "end"
        keyway_end_x = x_max - axial_offset_from_end_mm
        keyway_start_x = keyway_end_x - keyway_length_mm

    warning: str | None = None
    if (
        keyway_start_x < x_min - 1e-6
        or keyway_end_x > x_max + 1e-6
    ):
        warning = (
            f"keyway window [{keyway_start_x:.2f}, {keyway_end_x:.2f}] "
            f"extends beyond the active part bbox X "
            f"[{x_min:.2f}, {x_max:.2f}] — the cut may miss the shaft "
            "or hit a feature you didn't intend. Verify the end "
            "resolution if the part has features beyond the shaft tip."
        )

    # 1. Tangent reference plane on top of the shaft (Y = D/2).
    plane = client.create_reference_plane(
        offset_from="top",
        offset_mm=diameter_at_end_mm / 2.0,
    )

    # 2. Sketch the slot on the new plane. Top-parallel plane sketch
    # convention: sketch X = world X (axial); sketch Y = world Z (slot
    # extends ±keyway_width/2 in world Z, centered on Z=0).
    # create_slot endpoints are the CENTERLINE endpoints (slot total
    # length = centerline length + width).
    half_w = keyway_width_mm / 2.0
    slot_x1 = keyway_start_x + half_w
    slot_x2 = keyway_end_x - half_w
    client.create_sketch(plane["name"])
    client.create_slot(slot_x1, 0.0, slot_x2, 0.0, keyway_width_mm)

    # 3. extrude_cut — reverse_direction=True is the load-bearing
    # decision. Default direction is +sketch-normal (=+Y world), which
    # pushes AWAY from the shaft body (no material to cut). True flips
    # to -Y, which removes material from the cylinder top inward.
    cut = client.extrude_cut(
        depth_mm=keyway_depth_mm,
        end_condition="blind",
        reverse_direction=True,
    )

    result = {
        "cut": _feature_to_dict(cut),
        "plane": plane,
        "end": end,
        "diameter_at_end_mm": float(diameter_at_end_mm),
        "keyway_width_mm": float(keyway_width_mm),
        "keyway_length_mm": float(keyway_length_mm),
        "keyway_depth_mm": float(keyway_depth_mm),
        "axial_offset_from_end_mm": float(axial_offset_from_end_mm),
        "keyway_start_x_mm": float(keyway_start_x),
        "keyway_end_x_mm": float(keyway_end_x),
        "shaft_bbox_mm": {
            "min": list(bbox["min_mm"]),
            "max": list(bbox["max_mm"]),
            "size": list(bbox["size_mm"]),
        },
    }
    if warning:
        result["warning"] = warning
    return result


# --- catalog generation ---


def _first_sentence(text: str | None) -> str:
    """Return the first sentence (or first non-empty line) of a description.

    Tool descriptions in this server are multi-paragraph docstrings. The catalog
    summary needs the headline only, typically the first sentence. Falls back to
    "(no description)" when the registry holds an empty description.
    """
    if not text:
        return "(no description)"
    head = text.strip().splitlines()[0].strip()
    for terminator in (". ", "."):
        idx = head.find(terminator)
        if idx > 0:
            return head[: idx + 1].strip()
    return head


def _generate_catalog() -> dict:
    """Build the live tool catalog from the FastMCP registry.

    Walks `mcp._tool_manager.list_tools()` (private API — wrapped in
    try/except so a FastMCP refactor cannot break server import) and returns a
    structured snapshot the LLM and human readers can rely on.

    The shape is stable:
        {
            "header": str,
            "tools": list[{"name": str, "summary": str}],  # alphabetical
        }
    """
    try:
        registered = mcp._tool_manager.list_tools()
    except AttributeError:
        # FastMCP private API moved. Degrade to empty catalog rather than
        # crashing import — the rest of the server still works; the LLM just
        # loses the inventory until the registry walk is fixed.
        registered = []

    tools_summary = sorted(
        (
            {
                "name": tool.name,
                "summary": _first_sentence(tool.description),
            }
            for tool in registered
        ),
        key=lambda t: t["name"],
    )

    return {
        "header": _CATALOG_HEADER,
        "tools": tools_summary,
    }


def _format_instructions(catalog: dict) -> str:
    """Format the MCP `initialize` preamble (sent once per session).

    The concise, provider-neutral preamble emphasizes reuse, targeted edits,
    approval, and final verification. The inventory is available on demand via
    `list_capabilities()`.
    """
    lines = [catalog["header"], ""]
    lines.append(
        "For a new part, check an available indexed library with "
        "`query_part_library` before modeling from scratch. Prefer a variant or "
        "configuration of a close match when that preserves the user's intent."
    )
    lines.append(
        "For an edit to an existing part, call `list_dimensions` first and use "
        "`modify_dimension` with the returned owner and dimension name when a "
        "driving dimension represents the requested change."
    )
    lines.append(
        "Treat every model-changing call as approval-gated. Explain the intended "
        "change briefly, preserve at-most-once behavior after a lost response, "
        "and never retry a mutation blindly."
    )
    lines.append(
        "Verify completed work using live readback and `verify_build_report`; do "
        "not treat a success string alone as proof that SOLIDWORKS changed."
    )
    return "\n".join(lines)


def _format_module_doc(catalog: dict) -> str:
    """Format the module `__doc__` — fuller than `instructions`, for `help()`.

    Includes the full tool inventory (alphabetical) so a developer running
    `help(solidworks_harness.server)` sees what is actually registered, not the stale
    hand-written stub that used to live at the top of this file.
    """
    lines = [
        "solidworks-harness server — live tool catalog",
        "=============================================",
        "",
        catalog["header"],
        "",
        "Tools registered (alphabetical):",
    ]
    for tool in catalog["tools"]:
        lines.append(f"- {tool['name']}: {tool['summary']}")
    return "\n".join(lines)


@mcp.tool()
def list_capabilities() -> dict:
    """Authoritative live solidworks-harness tool inventory, names only.

    Full descriptions already ship with every `tools/list`; call this to confirm
    the live surface (count + names) or an exact tool name without re-paying for
    the docstrings.

    Returns:
        {"tool_count": int, "tools": [str, ...]}  # alphabetical names
    """
    catalog = _generate_catalog()
    names = [t["name"] for t in catalog["tools"]]
    return {"tool_count": len(names), "tools": names}


@mcp.tool()
def search_part_catalog(
    spec: dict,
    resources: list[str] | None = None,
    top_n: int = 3,
    needs_edit: bool = False,
) -> dict:
    """Search open CAD catalogs for a STANDARD part and judge its fit (search + judge).

    Open-resource reuse lane (docs/OPEN_RESOURCE_LANE.md). When the designer needs
    a standard part (screw, nut, bearing, flange, profile, connector...) that need
    not be modeled from scratch, resolves the abstracted intent into ranked
    candidates from 3D ContentCentral / McMaster-Carr / TraceParts, each with its
    deep link, formats, license, native-vs-dumb verdict and insert-vs-macro
    recommendation.

    v1 = DEEP-LINK mode: downloads NO geometry. Returns one search URL per
    resource; the designer downloads the file ONTO THEIR OWN MACHINE. Then:
    insert + mate (place_and_mate / stack_components); if NATIVE parametric ->
    edit dimensions (list_dimensions / modify_dimension); if a dumb solid (usual
    for catalogs) that needs resizing -> regenerate a parametric equivalent via
    the macro lane (record_macro_job / run_macro_job).

    Only abstracted text (type, standard, nominal size, material)
    becomes an outbound query, never geometry. Nothing third-party enters
    the repo; downloaded geometry stays on the host.

    Args:
        spec: Structured ABSTRACTED part spec, generic fields only:
            type ("hex nut"), standard ("DIN 934"), size ("M8x1.25"),
            material ("stainless steel A2"), nominal ({dim: value}, echoed
            back), query (explicit override). Never put geometry here.
        resources: subset of ["3dcontentcentral","mcmaster","traceparts"]
            (default all; unknown names ignored).
        top_n: max candidates (default 3).
        needs_edit: True if the designer will change dimensions; drives the
            insert-vs-macro recommendation (a dumb catalog .sldprt -> macro lane).

    Returns:
        {"query": str, "needs_edit": bool, "count": int, "note": str,
         "candidates": [{"resource","title","standard","part_number","nominal",
            "formats","native_vs_dumb","license_class","deep_link","deep_link_note",
            "fit_verdict","fit_score","recommendation"}, ...]}  # ranked by fit_score

    Reuse first: if a locally indexed folder exists, call query_part_library
    FIRST; use this tool when nothing local fits and a standard catalog part is
    worth pulling in.
    """
    if not isinstance(spec, dict) or not spec:
        raise ValueError(
            "spec must be a non-empty dict of abstract fields "
            "(type/standard/size/material/query)."
        )
    return catalog.search_candidates(
        spec, resources=resources, top_n=top_n, needs_edit=needs_edit
    )


@mcp.tool()
def verify_setup() -> dict:
    """Diagnostic: check that the solidworks-harness installation works.

    Run after install or when something seems off. Returns a checklist a
    non-technical user can scan:
      - The MCP server responds, and its Python version.
      - SolidWorks responds (live mode), or mock mode is active.
      - An active document (part/assembly) is reachable.

    Returns:
        {
          "ok": bool,                   # overall pass/fail
          "summary": str,               # one-line status
          "checks": [
            {"name": str, "ok": bool, "detail": str}, ...
          ],
        }

    A red "Active document" check is normal if no part is open; the rest of the
    setup can still be confirmed. A red "SolidWorks connection" check in live
    mode means SolidWorks must be opened first.
    """
    import sys

    # 1. Server self-check (we got here, it's running).
    py = sys.version_info
    server_check = {
        "name": "MCP server",
        "ok": True,
        "detail": f"running, Python {py.major}.{py.minor}.{py.micro}",
    }

    # 2. SolidWorks connection.
    sw_mock = setting("USE_MOCK") == "1"
    if sw_mock:
        sw_check = {
            "name": "SolidWorks connection",
            "ok": True,
            "detail": (
                "mock mode (SOLIDWORKS_HARNESS_USE_MOCK=1) — no real SW required. "
                "For production, unset the env var."
            ),
        }
    else:
        try:
            _ = client.get_active_part_info()
            sw_check = {
                "name": "SolidWorks connection",
                "ok": True,
                "detail": "live COM connection responding",
            }
        except SolidWorksConnectionError as e:  # pragma: no cover — live-only
            sw_check = {
                "name": "SolidWorks connection",
                "ok": False,
                "detail": (
                    f"live COM error — is SolidWorks running? "
                    f"({type(e).__name__}: {e})"
                ),
            }
        except SolidWorksError:
            # SW answered ("no active document" / non-part doc active) — the
            # COM channel itself is up; doc state is the NEXT check's job.
            sw_check = {
                "name": "SolidWorks connection",
                "ok": True,
                "detail": (
                    "live COM connection responding (no active part "
                    "document; the document check reports that)"
                ),
            }
        except Exception as e:
            # Not an answer from SW — don't report a broken channel as healthy.
            sw_check = {
                "name": "SolidWorks connection",
                "ok": False,
                "detail": (
                    "SolidWorks did not respond as expected — restart the MCP "
                    f"server if this persists ({type(e).__name__}: {e})"
                ),
            }

    # 3. Active document (best-effort).
    try:
        info = client.get_active_part_info()
        active_name = info.name if hasattr(info, "name") else str(info)
        doc_check = {
            "name": "Active document",
            "ok": True,
            "detail": f"active part: {active_name}",
        }
    except Exception as e:
        doc_check = {
            "name": "Active document",
            "ok": False,
            "detail": (
                f"no active part / assembly — open one in SolidWorks "
                f"if you want to work on it ({type(e).__name__})"
            ),
        }

    # 2b. Active execution backend (mock / out-of-process COM / in-process add-in).
    if sw_mock:
        backend_check = {
            "name": "Backend",
            "ok": True,
            "detail": "mock (SOLIDWORKS_HARNESS_USE_MOCK=1)",
        }
    elif setting("USE_ADDIN") == "1":
        status_fn = getattr(client, "backend_status", None)
        if callable(status_fn):
            st = status_fn()
            if st.get("handshake_ok"):
                detail = (
                    f"in-process add-in active: pipe connected, SW {st.get('sw')}, "
                    f"{len(st.get('routed_tools', []))} tool(s) in the add-in; "
                    "out-of-process COM fallback for the rest"
                )
            else:
                detail = (
                    "add-in not responding; using out-of-process COM fallback "
                    f"({st.get('error')})"
                )
            backend_check = {"name": "Backend", "ok": True, "detail": detail}
            # Routing gap: tools this client can route but the LOADED add-in DLL
            # doesn't advertise (stale build) — they silently fall back to COM.
            unrouted = (st.get("unrouted_tools") or []) if st.get("handshake_ok") else []
            if unrouted:
                backend_check["unrouted_tools"] = unrouted
                batch_gap = [t for t in ("execute_batch", "begin_batch", "end_batch")
                             if t in unrouted]
                if batch_gap:
                    backend_check["warning"] = (
                        f"The loaded add-in does not advertise {batch_gap}: batches "
                        "run over out-of-process COM (slow); redeploy the add-in DLL "
                        "with SolidWorks closed."
                    )
            # Perf counters (Phase 0) — round-trips/wall-clock by tool, in-memory
            # only, no customer geometry. Lets you measure batching gains.
            # Token economy: the full table grows monotonically with every tool
            # ever called, so emit top-5 by wall-clock + a rollup of the rest;
            # SOLIDWORKS_HARNESS_VERBOSE_METRICS=1 emits the whole table.
            by_tool = st.get("by_tool") or {}
            if setting("VERBOSE_METRICS") == "1" or len(by_tool) <= 6:
                metrics_by_tool = by_tool
            else:
                ranked = sorted(
                    by_tool.items(),
                    key=lambda kv: kv[1].get("ms", 0.0),
                    reverse=True,
                )
                top, rest = ranked[:5], ranked[5:]
                metrics_by_tool = dict(top)
                metrics_by_tool[f"(other {len(rest)} tools)"] = {
                    "count": sum(int(v.get("count", 0)) for _, v in rest),
                    "ms": round(sum(float(v.get("ms", 0.0)) for _, v in rest), 1),
                }
            backend_check["metrics"] = {
                "round_trips": st.get("round_trips"),
                "pipe_wall_clock_ms": st.get("pipe_wall_clock_ms"),
                "by_tool": metrics_by_tool,
            }
        else:
            backend_check = {
                "name": "Backend",
                "ok": True,
                "detail": "SOLIDWORKS_HARNESS_USE_ADDIN=1 but the client does not expose backend_status",
            }
    else:
        backend_check = {
            "name": "Backend",
            "ok": True,
            "detail": "out-of-process COM (pywin32)",
        }

    checks: list[dict] = [
        server_check,
        backend_check,
        sw_check,
        doc_check,
    ]

    # Overall status. The "Active document" check failing is a soft
    # warning, not a blocker; treat all the others as required.
    blockers = [c for c in checks if not c["ok"] and c["name"] != "Active document"]
    overall_ok = not blockers
    if overall_ok:
        all_green = all(c["ok"] for c in checks)
        summary = (
            "All checks passed — ready to use."
            if all_green
            else "Setup OK — open a part/assembly in SolidWorks."
        )
    else:
        summary = f"{len(blockers)} blocking issue(s) found — see checks."

    return {
        "ok": overall_ok,
        "summary": summary,
        "checks": checks,
    }


# --- In-memory plan/spec registries (die with the MCP server process) ---
# Hold the most recent records for cross-tool reference and stable ids.
_DRAWING_SPEC_REGISTRY: list[dict] = []
_FEATURE_PLAN_REGISTRY: list[dict] = []
_BUILD_REPORT_REGISTRY: list[dict] = []
_ASSEMBLY_PLAN_REGISTRY: list[dict] = []
_BATCH_JOB_REGISTRY: list[dict] = []
_MACRO_JOB_REGISTRY: list[dict] = []


def _next_prefixed_id(prefix: str, registry: list[dict]) -> str:
    return f"{prefix}_{len(registry) + 1}"


def _get_drawing_spec(spec_id: str) -> DrawingSpec:
    for item in _DRAWING_SPEC_REGISTRY:
        if item["drawing_spec_id"] == spec_id:
            return DrawingSpec.from_payload(
                drawing_spec_id=item["drawing_spec_id"],
                source=item["source"],
                interpretation=item["interpretation"],
                archetype=item["archetype"],
                dimensions=item["dimensions"],
                features=item["features"],
                internal_features=item.get("internal_features"),
                views=item.get("views"),
                assumptions=item.get("assumptions"),
                missing_dimensions=item.get("missing_dimensions"),
                confidence=item.get("confidence"),
                notes=item.get("notes"),
            )
    raise ValueError(f"drawing_spec_id not found: {spec_id}")


@mcp.tool()
def list_recent_plans() -> dict:
    """Return the plans recorded this session (debug aid).

    Useful when the LLM loses a plan id: assembly plans, compiled feature plans,
    batch jobs and macro jobs. In-memory only; cleared on MCP server restart.

    Returns:
        {"assembly_plans": [<AssemblyPlan dict>, ...],
         "feature_plans": [<FeaturePlan dict>, ...],
         "batch_jobs": [<BatchJobPlan dict>, ...],
         "macro_jobs": [<MacroJobPlan dict>, ...]}
    """
    return {
        "assembly_plans": [dict(p) for p in _ASSEMBLY_PLAN_REGISTRY],
        "feature_plans": [dict(p) for p in _FEATURE_PLAN_REGISTRY],
        "batch_jobs": [dict(p) for p in _BATCH_JOB_REGISTRY],
        "macro_jobs": [dict(p) for p in _MACRO_JOB_REGISTRY],
    }


@mcp.tool()
def record_drawing_spec(
    source: dict | None,
    interpretation: str,
    archetype: str,
    dimensions: list[dict] | None = None,
    features: list[dict] | None = None,
    internal_features: list[dict] | None = None,
    views: list[dict] | None = None,
    assumptions: list[str] | None = None,
    missing_dimensions: list[str] | None = None,
    confidence: int | None = None,
    notes: str | None = None,
) -> dict:
    """Record a structured DrawingSpec (optional 3D-lane spine).

    Advisory only: does NOT mutate SolidWorks. Pins a structured part spec (the
    LLM's own reading, from any source) so `compile_feature_plan_from_drawing_spec`
    → `run_feature_plan` can build it deterministically. Optional: most useful
    when a build is delegated or resumed.

    Args:
        source: Dict with pdf_path, page_number, crop_pdf_pts, render_path, note.
        interpretation: One-sentence part interpretation.
        archetype: One of axisymmetric_revolved, extruded_closed_profile,
            plate_hole_pattern, custom.
        dimensions: List of {name, value, units, status, source, tolerance,
            confidence, note}. status is grounded/derived/assumed/missing.
        features: List of {kind, label, tool, params, source_dimensions,
            confidence, note}. If `tool` is set, compile_feature_plan will use
            it directly; otherwise it emits archetype defaults.
        internal_features: List of {type, diameter_mm, radius_mm, depth_mm, axis,
            position_mm, status, note} — the dashed-line bores/grooves/threads
            to model. type is through_hole/blind_hole/counterbore/countersink/
            groove/thread/radius_cut. radius_cut (a swept-arc / scooped cut) uses
            radius_mm instead of diameter_mm. verify_build_report reconciles each
            against the built tree to catch silently-dropped or wrong-sized features.
        views: Optional list of source-view notes/crops.
        assumptions: Assumptions explicitly chosen by the LLM/user.
        missing_dimensions: Required dimensions not visible in the source.
        confidence: Global confidence 0..10.
        notes: Free-form audit notes.

    Returns the stored spec, warnings, expected_size_mm when inferable, and a
    short build recommendation.
    """
    spec_id = _next_prefixed_id("drawing_spec", _DRAWING_SPEC_REGISTRY)
    spec = DrawingSpec.from_payload(
        drawing_spec_id=spec_id,
        source=source,
        interpretation=interpretation,
        archetype=archetype,
        dimensions=dimensions,
        features=features,
        internal_features=internal_features,
        views=views,
        assumptions=assumptions,
        missing_dimensions=missing_dimensions,
        confidence=confidence,
        notes=notes,
    )
    spec_dict = spec.to_dict()
    _DRAWING_SPEC_REGISTRY.append(spec_dict)
    expected_size = expected_size_from_spec(spec)
    warnings = spec.warnings()
    if expected_size is None:
        warnings.append(
            "No expected_size_mm could be inferred; pass it explicitly to "
            "verify_build_report after building."
        )
    has_missing = bool(spec.missing_dimensions) or any(
        d.status == "missing" for d in spec.dimensions
    )
    # Section views are gospel for internal dims (DESIGN_GUIDE.md): if the spec
    # carries internal features but no section view was captured, the dashed-line
    # depths are unconfirmed — review before building rather than auto-recommending.
    buildable_internal = [f for f in spec.internal_features if f.status != "missing"]
    internal_unconfirmed = bool(buildable_internal) and not any(
        _looks_like_section_view(v) for v in spec.views
    )
    recommendation = (
        "build"
        if confidence is not None
        and confidence >= 6
        and not has_missing
        and not internal_unconfirmed
        else "review_first"
    )
    return {
        "drawing_spec_id": spec_id,
        "spec": spec_dict,
        "warnings": warnings,
        "expected_size_mm": expected_size,
        "recommendation": recommendation,
        "note": (
            "PDF intake is render-first: this spec records the LLM's visual "
            "reading; it is not OCR/JSON extraction."
        ),
    }


@mcp.tool()
def compile_feature_plan_from_drawing_spec(drawing_spec_id: str) -> dict:
    """Compile a stored DrawingSpec into an ordered FeaturePlan.

    Advisory only: returns MCP tool names + params to execute, but does not
    mutate SolidWorks. It supports the first PDF archetypes explicitly:
    axisymmetric_revolved, extruded_closed_profile, and plate_hole_pattern.
    """
    spec = _get_drawing_spec(drawing_spec_id)
    feature_plan_id = _next_prefixed_id("feature_plan", _FEATURE_PLAN_REGISTRY)
    plan = compile_feature_plan(spec, feature_plan_id)
    out = plan.to_dict()
    _FEATURE_PLAN_REGISTRY.append(out)
    return out


# --- Batched execution (build123d-style "compile once, build once") ---------

# Tools a feature plan MAY auto-run — an explicit ALLOW-list, not a deny-list, so
# a newly-registered tool is never silently auto-executable. It's exactly the
# geometry-building surface (build_* composites + sketch/feature primitives +
# patterns) plus read-only verification. Excluded by omission: document lifecycle
# (new/open/save/close/undo), configuration create/delete, perception/IO
# (capture_views), advisory/meta (compile_feature_plan_from_drawing_spec,
# run_feature_plan, execute_batch, build_part_dsl), and assembly mutators —
# none belong in an auto-run build plan.
_PLAN_TOOL_ALLOW = frozenset({
    # geometry composites (what compile_feature_plan emits, + the rest)
    "build_closed_profile", "build_revolved_profile", "build_extruded_closed_profile",
    "build_plate_with_hole_pattern", "build_rectangular_pocket", "build_flange_boss",
    "build_stepped_shaft", "build_threaded_boss", "build_l_bracket",
    "build_variant_family", "add_bolt_circle",
    "add_drill_pattern", "add_end_keyway", "break_all_edges", "fillet_all_edges",
    # sketch / reference / feature primitives (for explicit feature.tool steps)
    "create_sketch", "create_sketch_on_face", "edit_sketch",
    "create_rectangle", "create_circle", "create_line", "create_arc", "create_slot",
    "create_spline",
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
    "create_reference_plane", "create_reference_axis",
    "extrude_sketch", "extrude_cut", "revolve_sketch", "revolve_cut",
    "sweep_sketch", "sweep_cut", "loft_sketches", "sheet_metal_base", "sheet_metal_bend",
    "shell_part", "fillet", "chamfer",
    "hole_wizard", "linear_pattern", "circular_pattern", "mirror_feature",
    "move_faces", "delete_faces", "combine_bodies", "move_body",
    "modify_dimension", "set_material",
    # read-only verification the compiler appends / a plan may check
    "verify_build_report", "verify_against_spec", "get_bounding_box",
    "get_mass_properties", "get_active_part_info",
})


def _resolve_plan_tool(name: str):
    """Resolve a plan step's tool name to its callable, enforcing the constrained
    surface: must be on the geometry/verify ALLOW-list AND a registered MCP tool."""
    if not name or name not in _PLAN_TOOL_ALLOW:
        raise SolidWorksError((f"A feature plan may not auto-run {name!r} — not on the allowed "
            "build/verify surface."))
    fn = globals().get(name)
    if fn is None or not callable(getattr(fn, "fn", fn)):
        raise SolidWorksError(f"Could not resolve plan tool: {name!r}.")
    return fn


# Shared with assembly_ir: the '<required>' sentinel scan lives in drawing_ir.
_has_unresolved_placeholder = has_unresolved_placeholder


# Args the Protocol defaults but an op cannot do without (a 0 mm fillet radius /
# chamfer distance always fails) — starred in the table like required ones.
_BATCH_EFFECTIVELY_REQUIRED = {"fillet": ("radius_mm",), "chamfer": ("distance_mm",)}


def _batch_args_doc() -> str:
    """Per-op accepted-args table appended to execute_batch's docstring.

    Generated from the SAME Protocol signatures the pre-flight binds against
    (plus the batch `selector` extension), so the table can never drift from
    what a batch accepts — the model learns arg names here instead of reading
    source. `*` = required (incl. _BATCH_EFFECTIVELY_REQUIRED); an address
    group renders as ONE token `a|b|selector*` (give one of them); ops with
    identical arg lists share an entry."""
    groups: dict[str, list[str]] = {}
    for tool in sorted(_BATCH_ALLOWED_OPS):
        params = inspect.signature(getattr(SolidWorksClient, tool)).parameters
        kind = _BATCH_SELECTOR_TOOLS.get(tool)
        exclusive = _BATCH_SELECTOR_EXCLUSIVE.get(kind, ()) if kind else ()
        must = _BATCH_EFFECTIVELY_REQUIRED.get(tool, ())
        args: list[str] = []
        selector_shown = False
        for name, p in params.items():
            if name == "self":
                continue
            if name in exclusive:
                if not selector_shown:  # the whole address group, once
                    args.append("|".join((*exclusive, "selector")) + "*")
                    selector_shown = True
                continue
            required = p.default is inspect.Parameter.empty or name in must
            args.append(name + ("*" if required else ""))
        if kind and not selector_shown:
            args.append("selector")
        groups.setdefault(",".join(args) or "-", []).append(tool)
    return "\n".join(f"    {'/'.join(tools)}: {args}" for args, tools in groups.items())


def _append_doc(extra: str):
    """Append generated text to a tool docstring BEFORE @mcp.tool() reads it
    (FastMCP takes the description from __doc__ at registration). cleandoc
    first — the raw indented body must lose its margin before unindented text
    is appended (a later cleandoc could not dedent it any more); the
    registration-time cleandoc (_cleandoc_on_register) then leaves it as is."""
    def deco(fn):
        fn.__doc__ = inspect.cleandoc(fn.__doc__ or "") + "\n\n" + extra + "\n"
        return fn
    return deco


# execute_batch detail="summary" shaping. A result "name" is a NEW tree feature
# only for sketch / reference-geometry / solid-feature ops; sketch-entity and
# edit ops return geometry (or an existing sketch), never a created feature.
_BATCH_ENTITY_OPS = frozenset({
    "set_sketch_exact_mode",
    "create_rectangle", "create_circle", "create_line", "create_arc", "create_slot",
    "create_spline",
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
})
_BATCH_CREATING_OPS = _BATCH_MUTATING_OPS - _BATCH_ENTITY_OPS
# Per-op signals that must survive the summary even though the op's full
# result is dropped (a toggle-closed sketch usually means a missing extrude).
_BATCH_NOTE_KEYS = ("warning", "note", "closed_prior_sketch")


_CUT_OPS = {"extrude_cut", "revolve_cut", "sweep_cut", "hole_wizard"}


def _batch_runs_in_addin(ops=None) -> bool:
    """True when client.execute_batch(ops) goes over the add-in pipe (it resolves an
    edge selector's scope 'new'/'last_feature'); the mock/COM loops cannot."""
    routes = getattr(type(client), "routes_to_addin", None)
    if not callable(routes):
        return False
    try:
        return bool(routes(client, "execute_batch", ops))
    except Exception:  # noqa: BLE001 — unknown routing => the stricter check
        return False


def _with_failed_op(result, ops):
    """Echo the failing op block ({tool, args}) next to failed_tool, so the model
    fixes op i without re-counting a long op-list. Both detail modes."""
    if not isinstance(result, dict) or result.get("ok") is not False:
        return result
    i = result.get("failed_index")
    if not isinstance(i, int) or not isinstance(ops, list) or not 0 <= i < len(ops):
        return result
    out: dict = {}
    for k, v in result.items():
        out[k] = v
        if k == "failed_tool":
            out["failed_op"] = ops[i]
    out.setdefault("failed_op", ops[i])
    return out


def _batch_op_digest(per_op: list) -> tuple[list, list, list, list]:
    """(created names, read-op results, selector_matched, notes) of a per-op
    result list — what the summary shape keeps of it."""
    created: list = []
    reads: list = []
    matched: list = []
    notes: list = []
    for r in per_op:
        if not isinstance(r, dict):
            continue
        tool, res = r.get("tool"), r.get("result")
        if tool in _BATCH_READONLY_OPS:
            reads.append(r)
            continue
        if not isinstance(res, dict):
            continue
        if tool in _BATCH_CREATING_OPS and res.get("name"):
            created.append(res["name"])
        sel = res.get("selector_matched")
        if isinstance(sel, dict):
            matched.append({"index": r.get("index"), "tool": tool, "n": sel.get("n")})
        note = {k: res[k] for k in _BATCH_NOTE_KEYS if res.get(k)}
        if note:
            notes.append({"index": r.get("index"), "tool": tool, **note})
    return created, reads, matched, notes


def _restore_batch_exact_mode(ops, result):
    """Leave SolidWorks' exact mode (AddToDB) as the batch found it.

    AddToDB is application-wide and outlives the document: a batch that turned
    exact mode on (`set_sketch_exact_mode` ops) and never off would silently
    change every later sketch — in this and the next session. The first such
    op reports the pre-batch value (`previous`); restore it once the batch
    ends, success or failure (a rollback does not undo a mode toggle).
    Returns the restored value, or None when nothing was toggled/readable."""
    if not any(isinstance(o, dict) and o.get("tool") == "set_sketch_exact_mode" for o in ops):
        return None
    rows = (result.get("results") or result.get("applied_before_failure") or []) \
        if isinstance(result, dict) else []
    before = next((
        (r.get("result") or {}).get("previous") for r in rows
        if isinstance(r, dict) and r.get("tool") == "set_sketch_exact_mode"
    ), None)
    if not isinstance(before, bool):
        return None
    try:
        client.set_sketch_exact_mode(before)
    except Exception:  # noqa: BLE001 — best effort; the batch result stands
        return None
    return before


def _slim_batch_result(result):
    """detail="summary" shape: per-op results collapse to the created feature
    names in op order; read-op results (the caller asked for them), selector
    match counts and per-op notes survive. Failure facts stay whole — only the
    applied-before-failure per-op dump becomes a count (`applied`, the same key
    the pre-flight failure uses) plus the applied ops' notes/selector_matched."""
    if not isinstance(result, dict):
        return result
    if result.get("ok") is False:
        applied = result.get("applied_before_failure")
        if not isinstance(applied, list):
            return result
        _, _, matched, notes = _batch_op_digest(applied)
        failed: dict = {}
        for k, v in result.items():
            if k == "applied_before_failure":
                failed["applied"] = len(v)
            else:
                failed[k] = v
        for key, val in (("selector_matched", matched), ("notes", notes)):
            if val:
                failed[key] = val
        return failed
    per_op = result.get("results")
    if not isinstance(per_op, list):
        return result
    created, reads, matched, notes = _batch_op_digest(per_op)
    out = {}
    for k, v in result.items():
        if k == "results":
            continue
        out[k] = v
        if k == "count":
            out["created"] = created
    out.setdefault("created", created)
    for key, val in (("selector_matched", matched), ("reads", reads), ("notes", notes)):
        if val:
            out[key] = val
    return out


@mcp.tool()
@_append_doc("Args per op (*=required):\n" + _batch_args_doc())
def execute_batch(
    ops: list[dict] | None = None, rebuild: bool = True, verify: str = "summary",
    detail: str = "summary", variables: dict[str, float] | None = None,
    ops_path: str | None = None, ops_sha256: str | None = None,
) -> dict:
    """Run an ORDERED list of low-level ops in ONE pass (compile once, build once).

    The add-in runs them in-process with redraw/tree/rebuild SUPPRESSED and ONE
    rebuild at the end. Every `tool` goes through the same allowed-op switch; it
    does NOT call arbitrary API.

    Args:
        ops: list of {"tool": <op>, "args": {<param>: value}}. `tool` is a
            PROTOCOL op (table below), NOT a build_* composite, perception/IO,
            or begin_batch/end_batch/execute_batch. `args` names must match
            EXACTLY. chamfer/fillet/create_sketch_on_face accept `selector` as
            the standalone tools do. EVERYTHING is validated before touching SW:
            invalid op/arg -> {ok:false, failed_index, failed_op, error, applied:0}.
        rebuild: if True (default), one rebuild when the batch closes.
        verify: "summary" (default) attaches a CHEAP post-build check
            (feature_count + bbox + volume_mm3, NO render); "none" skips those
            reads (incl. the mass read). Render yourself at the end, not per feature.
        detail: "summary" (default) -> {ok, count, created:[created features, in
            order], rebuilt, summary, reads?, selector_matched?, notes?};
            "full" adds per-op results:[{index,tool,result}].
        variables: optional dict; every NUMERIC arg of any op accepts an
            expression STRING ("W/2", "R*cos(radians(30))"; + - * / ( ), sqrt
            sin cos tan asin acos atan atan2 hypot radians degrees abs min max
            pi; trig in radians) evaluated BEFORE touching SW (failure -> op/arg).
        ops_path: ABSOLUTE path to a local .json with the op list (or
            {"ops":[...]}) instead of `ops`; generate it with a script, don't
            retype it. Its CONTENT is what gets approved and run; ops_sha256
            (from the approved preview) pins it (result: ops_loaded with sha256).
            Exactly one of ops/ops_path.
        ops_sha256: approved sha256; if the file changed -> ok:false, applied:0.

    NAMES: a string argument "$N" is the name op N (0-based, earlier in this
    batch) created, e.g. {"tool": "circular_pattern", "args":
    {"feature_names": ["$5"], "axis_name": "z", "count": 6}}.

    ALL-OR-NOTHING: if an op fails, the part reverts to its pre-batch state and
    returns {ok:false, failed_index, failed_tool, failed_op, error, rolled_back
    (re-read, not assumed), rollback_removed, rollback_leftover,
    features_remaining, sketch_state_after_rollback?, leftover_features?,
    missing_features? (pre-batch work lost: tell the designer, wait for a go)} +
    applied:N ("full": applied_before_failure). This call (approved by the
    designer in the MCP client) IS the human approval of the whole batch.
    """
    if verify not in ("summary", "none"):
        raise ValueError(f"verify={verify!r} is not valid — use 'summary' or 'none'.")
    if detail not in ("summary", "full"):
        raise ValueError(f"detail={detail!r} is not valid — use 'summary' or 'full'.")
    if (ops is None) == (ops_path is None):
        raise ValueError("Pass exactly one of `ops` or `ops_path`.")
    if ops_sha256 is not None and (ops_path is None or not isinstance(ops_sha256, str)):
        raise ValueError("ops_sha256 (a hex string) only applies together with `ops_path`.")
    variables = validate_variables(variables)
    ops_loaded = None
    if ops_path is not None:
        # The approver saw a PATH, not the ops: every result from here on
        # (success or failure) carries the file's manifest so what was
        # approved can be matched (sha256) to what ran.
        ops, ops_loaded = read_ops_file(ops_path)
        approved = ops_sha256.strip().lower() if ops_sha256 is not None else None
        if approved is not None and approved != ops_loaded["sha256"]:
            # The file was rewritten after its preview was approved. The ops
            # parsed above come from the very bytes hashed, so refusing here —
            # before expressions, pre-flight or any SolidWorks call — means
            # only approved bytes can ever run.
            return {
                "ok": False,
                "error": (
                    f"The ops file changed since it was approved (approved sha256 "
                    f"{approved[:12]}…, current {ops_loaded['sha256'][:12]}…): "
                    "nothing was applied. Preview and approve it again."),
                "applied": 0,
                "ops_loaded": ops_loaded,
            }

    def _done(res):
        if ops_loaded is not None and isinstance(res, dict):
            res["ops_loaded"] = ops_loaded
        return res

    # Expression args -> plain numbers BEFORE any SolidWorks call; every backend
    # (mock / COM / add-in pipe) only ever sees the resolved literals.
    run_ops, expr_failure = (
        resolve_batch_expressions(ops, variables) if isinstance(ops, list) else (ops, None)
    )
    # Pre-flight EVERY op (allow-list + args bound to its Protocol signature)
    # before any SolidWorks call — a typo'd arg must not cost a partial build +
    # rollback. Shared by all backends, incl. the add-in's single pipe call
    # (stricter when the mock/COM Python loop will run it: no scope new/last).
    preflight = _preflight_batch_ops(run_ops, addin_batch=_batch_runs_in_addin(run_ops))
    failures = [f for f in (preflight, expr_failure) if f is not None]
    if failures:
        first = min(failures, key=lambda f: f.get("failed_index", 0))
        return _done(_with_failed_op(first, ops))
    result = client.execute_batch(run_ops, rebuild=rebuild)
    exact_restored = _restore_batch_exact_mode(run_ops, result)
    # verify="none" skips these post-build reads entirely (incl. the mass read).
    if verify == "summary" and isinstance(result, dict) and result.get("ok"):
        summary = _cheap_build_summary()
        if summary is not None:
            result["summary"] = summary
            if "solid_bodies" in summary and any(
                op.get("tool") in _CUT_OPS for op in run_ops if isinstance(op, dict)
            ):
                result["warning"] = (
                    f"The part is {summary['solid_bodies']} separate solid bodies. If a cut here "
                    "split it, check that cut's direction and depth."
                )
    result = _with_failed_op(result, ops)
    if isinstance(result, dict) and "failed_op" in result:
        i = result.get("failed_index")
        # The op is echoed as WRITTEN; add the numbers SW actually got when
        # expressions were resolved.
        if run_ops[i] is not ops[i] and isinstance(run_ops[i], dict):
            result["failed_args_resolved"] = run_ops[i].get("args")
    # Token economy: per-op results are the bulk of a batch reply and stay in
    # context all session; the default keeps only what the next step needs.
    out = _slim_batch_result(result) if detail == "summary" else result
    if exact_restored is not None and isinstance(out, dict):
        out["exact_mode_restored"] = exact_restored
    return _done(out)


@mcp.tool()
def build_part_dsl(script: str, dry_run: bool = False, rebuild: bool = True) -> dict:
    """Build a part from a FLUENT build123d-style script in ONE call.

    "Compile once, build once": write the part as ONE chained expression; the
    server compiles it to an op list and runs it as a single batch (same
    guarantees as execute_batch: deferred redraw/rebuild, all-or-nothing
    rollback, one approval). Executes NO code: only a CLOSED grammar (Part() +
    allow-listed methods + edges() + literals); anything else is rejected.

    Examples:
        build_part_dsl("Part().sketch('front').circle(0,0,20).extrude(30)"
            ".chamfer(edges(geom='circle', sort='z', dir='desc', pick='first'), d=1)")
        build_part_dsl("Part().sketch('front').rectangle(-30,-20,30,20).extrude(15)"
            ".fillet(edges(geom='line'), r=2)")

    Methods: sketch(plane), rectangle(x1,y1,x2,y2), circle(cx,cy,r),
    line(x1,y1,x2,y2), arc(cx,cy,r,start,end,direction='ccw'),
    extrude(depth, reverse=False), cut(depth=0, through_all=False),
    fillet(edges(...), r=R), chamfer(edges(...), d=D, angle=45). Multi-feature:
    chain several sketch(plane) calls on default planes ('front'/'top'/'right').
    edges(...): geom/body/axis/at/tol/min/max/radius/sort/dir/pick/scope (scope
    'last_feature'/'new' = Select.LAST/NEW). v1: NO sketch-on-face / face
    selectors (use create_sketch_on_face with a selector separately).

    Args:
        script: the fluent expression.
        dry_run: if True, only compile and return the op list (SolidWorks untouched).
        rebuild: one rebuild when the batch closes (default True).

    Returns the execute_batch result + `compiled_ops` (what ran) + `summary`.
    Invalid DSL -> clear error; fall back to execute_batch or individual tools.
    """
    try:
        ops = compile_dsl(script)
    except DslError as e:
        raise SolidWorksError(f"Invalid DSL: {e}")
    if dry_run:
        return {"ok": True, "dry_run": True, "op_count": len(ops), "compiled_ops": ops}
    preflight = _preflight_batch_ops(ops, addin_batch=_batch_runs_in_addin(ops))  # before SW
    if preflight is not None:
        return {**preflight, "compiled_ops": ops}
    result = client.execute_batch(ops, rebuild=rebuild)
    if isinstance(result, dict):
        result["compiled_ops"] = ops
        if result.get("ok"):
            summary = _cheap_build_summary()
            if summary is not None:
                result["summary"] = summary
    return result


@mcp.tool()
def run_feature_plan(
    feature_plan_id: str,
    override_low_confidence: bool = False,
    override_unmodeled_internal: bool = False,
) -> dict:
    """Build a compiled FeaturePlan in ONE pass (compile once, build once).

    Recommended flow for drawings/PDFs:
      1) record_drawing_spec  →  pin the reading.
      2) compile_feature_plan_from_drawing_spec  →  get the plan and SHOW it to
         the designer (steps, dimensions, warnings).
      3) run_feature_plan(feature_plan_id)  →  THIS call (approved in the MCP
         client) is the human approval of the whole build; every model-mutating
         step runs inside ONE batch (redraw/rebuild deferred to a single rebuild
         at the end).
      4) review the returned verify_build_report + the final render.

    Confidence gate: a plan flagged "partial_or_handback" does NOT auto-build;
    pass override_low_confidence=True to force it after reviewing the warnings.
    A plan with unresolved dimensions (<required>) is always rejected: a
    dimension is never invented.

    Internal-feature gate: if the spec recorded dashed-line holes/grooves the plan
    does NOT model (unmodeled_internal_features), it blocks; pass
    override_unmodeled_internal=True to build without them (independent of
    override_low_confidence: forcing one does not disable the other).
    """
    plan = next(
        (p for p in _FEATURE_PLAN_REGISTRY if p.get("feature_plan_id") == feature_plan_id),
        None,
    )
    if plan is None:
        raise SolidWorksError((f"No FeaturePlan with id {feature_plan_id!r}. Compile one with "
            "compile_feature_plan_from_drawing_spec first."))
    steps = list(plan.get("steps", []))
    if not steps:
        raise SolidWorksError("The plan has no executable steps.")

    # Confidence gate: a plan flagged for handback does not auto-build.
    go = plan.get("go_recommendation", "unrated")
    if go == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": go,
            "warnings": plan.get("warnings", []),
            "message": ("Low confidence: this plan is flagged for handback. Review the "
                "warnings, then pass override_low_confidence=True to build anyway."),
        }

    # Internal-feature gate: recorded dashed-line bores/grooves the plan does not
    # model are the dominant silent-loss path — building now ships a part with holes
    # missing. Block until the model adds explicit cut steps (then recompiles), or
    # consciously overrides. 'ALWAYS model dashed lines' (DESIGN_GUIDE.md).
    # Gated on its OWN flag (not override_low_confidence): interpretation confidence
    # and recorded-but-unbuilt bores are unrelated concerns — forcing one must not
    # silently disable the other.
    unmodeled = plan.get("unmodeled_internal_features") or []
    if unmodeled and not override_unmodeled_internal:
        return {
            "ok": False,
            "blocked": "unmodeled_internal_features",
            "unmodeled_internal_features": unmodeled,
            "warnings": plan.get("warnings", []),
            "message": (f"{len(unmodeled)} internal feature(s) (dashed-line bores/grooves) are "
                "recorded but NOT modeled in the plan. Add explicit cut steps "
                "(create_sketch[_on_face] + create_circle + extrude_cut, or "
                "hole_wizard) and recompile — or pass override_unmodeled_internal=True "
                "to build without them."),
        }

    # Hard block: unresolved <required> placeholders mean a missing dimension.
    missing = [
        s.get("tool", "?") for s in steps
        if _has_unresolved_placeholder(s.get("params", {}))
    ]
    if missing:
        raise SolidWorksError(("The plan has unresolved dimensions (<required>) in: "
            f"{', '.join(missing)}. Record the missing values before building."))

    # Validate every tool up front — fail before touching SolidWorks.
    for s in steps:
        _resolve_plan_tool(s.get("tool", ""))

    mutating = [s for s in steps if s.get("mutates_model", True)]
    verify_steps = [s for s in steps if not s.get("mutates_model", True)]

    step_results: list[dict] = []
    # All mutating steps inside ONE batch scope: graphics + rebuild deferred so
    # the whole part pays a single rebuild/redraw at the end.
    with _batch_scope(client):
        for s in mutating:
            fn = _resolve_plan_tool(s["tool"])
            result = _call_tool_function(fn, **dict(s.get("params", {})))
            step_results.append({
                "order": s.get("order"),
                "tool": s["tool"],
                "action": s.get("action", ""),
                "result": result,
            })

    # Verification AFTER the batch (one render at the end — deferred cadence).
    verify_results: list[dict] = []
    for s in verify_steps:
        fn = _resolve_plan_tool(s["tool"])
        result = _call_tool_function(fn, **dict(s.get("params", {})))
        if isinstance(result, list):
            # verify_build_report with capture_view_names returns [report,
            # Image...]; a JSON plan result can't embed images — the report's
            # screenshot_paths still name the renders.
            kept = [r for r in result if not isinstance(r, Image)]
            result = kept[0] if len(kept) == 1 else kept
        verify_results.append({
            "order": s.get("order"),
            "tool": s["tool"],
            "result": result,
        })

    return {
        "ok": True,
        "feature_plan_id": feature_plan_id,
        "executed_steps": len(step_results),
        "steps": step_results,
        "verification": verify_results,
        "summary": _cheap_build_summary(),
        "go_recommendation": go,
        "warnings": plan.get("warnings", []),
        "note": ("Built in one pass with deferred redraw/rebuild. Review the "
            "verify_build_report and the final render."),
    }


# --- Assembly plan: data-driven SKELETON → INSERT+MATE → VERIFY --------------

# Surface run_assembly_plan may invoke internally. SEPARATE from
# _PLAN_TOOL_ALLOW on purpose: assembly mutators stay excluded from part
# plans/batches (batch rollback truncates the feature tree and cannot revert
# inserts/mates), and this set is the explicit-allow audit trail for the
# assembly path. Excluded by omission: set_component_suppression (failure
# mitigation is SUGGESTED in the report, never auto-applied — the human
# decides), capture_views (heavy — render at the end yourself), configuration
# and document-lifecycle tools (except the final save).
_ASSEMBLY_PLAN_TOOL_ALLOW = MATE_STEP_TOOLS | frozenset({
    "insert_component", "new_assembly", "move_component",
    "get_active_assembly_info", "save_as", "save_active_document",
})


def _resolve_assembly_plan_tool(name: str):
    """Resolve an assembly-plan step's tool to its callable, enforcing the
    constrained surface: must be on the assembly ALLOW-list AND registered."""
    if not name or name not in _ASSEMBLY_PLAN_TOOL_ALLOW:
        raise SolidWorksError((f"An AssemblyPlan may not auto-run {name!r} — not on the allowed "
            "insert/mate/verify surface."))
    fn = globals().get(name)
    if fn is None or not callable(getattr(fn, "fn", fn)):
        raise SolidWorksError(f"Could not resolve plan tool: {name!r}.")
    return fn


def _rehydrate_assembly_plan(stored: dict) -> AssemblyPlan:
    """Rebuild the typed AssemblyPlan from its registry dict (gates are
    deterministic, so re-derivation matches what record time reported)."""
    return AssemblyPlan.from_payload(
        assembly_plan_id=stored["assembly_plan_id"],
        intent=stored["intent"],
        skeleton=stored["skeleton"],
        components=stored["components"],
        save_path=stored.get("save_path", ""),
        use_active_assembly=stored.get("use_active_assembly", True),
        assumptions=stored.get("assumptions"),
        confidence=stored.get("confidence"),
    )


@mcp.tool()
def record_assembly_plan(
    intent: str,
    skeleton: dict,
    components: list[dict],
    save_path: str = "",
    use_active_assembly: bool = True,
    assumptions: list[str] | None = None,
    confidence: int | None = None,
) -> dict:
    """Record a structured AssemblyPlan (SKELETON → parts list → mate plan).

    Advisory only: record it BEFORE touching SolidWorks; mutates nothing. Show
    the plan to the designer, then run it with run_assembly_plan.

    Args:
        intent: One sentence: what assembly is this?
        skeleton: {file_path, insert_xyz_mm?, config_name?}: the FIXED component
            (first insert, auto-fixed). Choose it deliberately (base/housing,
            never a screw). NO mates.
        components: ORDERED list of {file_path, insert_xyz_mm?, config_name?,
            mates: [{tool, params, note?}], confidence?, note?}. Every component
            MUST carry ≥1 mate (mate-or-incomplete). tool ∈
            add_coincident_mate / add_concentric_mate / add_distance_mate /
            add_angle_mate / add_mate_by_face_position / stack_components /
            place_and_mate. In params use '<this>' (the just-inserted instance)
            and '<skeleton>'; both are replaced with live names at run time.
            Prefer position-based mates/composites (raw entity names are
            locale-sensitive); wrap bistable mates (distance/angle) in
            place_and_mate.
        save_path: .SLDASM to save at the end ("" = don't save).
        use_active_assembly: False → new_assembly first.
        confidence: global 0–10 (plan confidence scale: ≥6 runs).

    Returns {assembly_plan_id, plan, warnings, unmated_components,
    go_recommendation}. Components without mates or with '<required>' params
    BLOCK run_assembly_plan.
    """
    plan_id = _next_prefixed_id("assembly_plan", _ASSEMBLY_PLAN_REGISTRY)
    plan = AssemblyPlan.from_payload(
        assembly_plan_id=plan_id,
        intent=intent,
        skeleton=skeleton,
        components=components,
        save_path=save_path,
        use_active_assembly=use_active_assembly,
        assumptions=assumptions,
        confidence=confidence,
    )
    _ASSEMBLY_PLAN_REGISTRY.append(plan.to_dict())
    return {
        "assembly_plan_id": plan_id,
        "plan": plan.to_dict(),
        "warnings": plan.warnings,
        "unmated_components": plan.unmated_components,
        "go_recommendation": plan.go_recommendation,
    }


@mcp.tool()
def run_assembly_plan(
    assembly_plan_id: str,
    override_low_confidence: bool = False,
    override_unmated: bool = False,
) -> dict:
    """Execute a recorded AssemblyPlan: insert and mate one component at a time.

    Never insert-all-then-mate. Each step returns a receipt (component/mate
    counts via get_active_assembly_info).

    THIS call (approved in the MCP client) is the human approval of the whole
    assembly. Steps run sequentially LIVE, not inside execute_batch: mates need
    real rebuilds and batch rollback cannot delete components (deletion is
    deferred by design).

    Gates: go_recommendation='partial_or_handback' blocks unless
    override_low_confidence=True; unmated components block unless
    override_unmated=True (independent flags: forcing one does NOT disable the
    other); '<required>' is ALWAYS rejected. place_and_mate with
    pose_held=False counts as a step failure. A mid-plan failure STOPS and
    reports partial state (what was inserted, what was mated); nothing is
    deleted. Suggested mitigation: set_component_suppression.

    Final verification: mates ≥ components-1 and no floating components; saves
    only if it passes (and save_path is set). Returns {ok, steps, verification,
    saved, warnings}.
    """
    stored = next(
        (p for p in _ASSEMBLY_PLAN_REGISTRY
         if p.get("assembly_plan_id") == assembly_plan_id),
        None,
    )
    if stored is None:
        raise SolidWorksError((f"No AssemblyPlan with id {assembly_plan_id!r}. Record one with "
            "record_assembly_plan first."))
    plan = _rehydrate_assembly_plan(stored)

    # Gate 1 — confidence: a plan flagged for handback does not auto-build.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation,
            "warnings": plan.warnings,
            "message": ("Low confidence: this plan is flagged for handback. Review the "
                "warnings, then pass override_low_confidence=True to build "
                "anyway."),
        }

    # Gate 2 — mate-or-incomplete: an unmated component is the assembly analog
    # of an unmodeled internal feature. Own flag, independent of gate 1.
    if plan.unmated_components and not override_unmated:
        return {
            "ok": False,
            "blocked": "unmated_components",
            "unmated_components": plan.unmated_components,
            "warnings": plan.warnings,
            "message": (f"{len(plan.unmated_components)} component(s) without mates — "
                "a floating component is an incomplete assembly. Add mates and "
                "re-record, or pass override_unmated=True to insert floating "
                "on purpose."),
        }

    # Gate 3 — unresolved values: never overridable (never invent a value).
    if plan.has_required_sentinels():
        raise SolidWorksError(("The plan has unresolved values (<required> or empty file_path). "
            "Record the missing values before assembling."))

    # Gate 4 — resolve every mate tool up front; fail before touching SW.
    for entry in plan.components:
        for m in entry.mates:
            _resolve_assembly_plan_tool(m.tool)

    if not plan.use_active_assembly:
        _call_tool_function(new_assembly)
    else:
        # Fail fast (and honor "prefer the open document") before inserting.
        _call_tool_function(get_active_assembly_info)

    def _counts() -> tuple[int, int]:
        info = _call_tool_function(get_active_assembly_info)
        return len(info.get("components", [])), len(info.get("mates", []))

    step_results: list[dict] = []
    inserted: list[str] = []
    mates_created: list[dict] = []
    skeleton_name = ""
    entries = [("skeleton", plan.skeleton)] + [
        (f"components[{i}]", e) for i, e in enumerate(plan.components)
    ]
    for where, entry in entries:
        try:
            comp = _call_tool_function(
                insert_component,
                file_path=entry.file_path,
                x_mm=entry.insert_xyz_mm[0],
                y_mm=entry.insert_xyz_mm[1],
                z_mm=entry.insert_xyz_mm[2],
                config_name=entry.config_name,
            )
            this_name = comp.get("name", "") if isinstance(comp, dict) else ""
            inserted.append(this_name)
            if where == "skeleton":
                skeleton_name = this_name
            _, pre_mates = _counts()
            entry_mates: list[dict] = []
            for m in entry.mates:
                fn = _resolve_assembly_plan_tool(m.tool)
                params = substitute_placeholders(
                    m.params, this_name, skeleton_name)
                result = _call_tool_function(fn, **params)
                if (m.tool == "place_and_mate" and isinstance(result, dict)
                        and not result.get("pose_held", True)):
                    raise SolidWorksError((f"pose_held=False on {this_name}: a mate pulled the "
                        "component off the target pose (wrong bistable branch "
                        "or conflicting mate)."))
                entry_mates.append({"tool": m.tool, "result": result})
                mates_created.append({"component": this_name, "tool": m.tool})
            comp_count, mate_count = _counts()
            if entry.mates and mate_count <= pre_mates:
                # Phantom-success tripwire: the mate calls "succeeded" but the
                # live re-read shows no new mate —
                # stop before stacking more geometry on a lie.
                raise SolidWorksError((f"Mate count did not increase after mating {this_name} — "
                    "phantom success; verify the assembly before continuing."))
            step_results.append({
                "where": where,
                "component": this_name,
                "file_path": entry.file_path,
                "mates": entry_mates,
                "receipt": {
                    "component_count": comp_count,
                    "mate_count": mate_count,
                },
            })
        except Exception as e:  # noqa: BLE001 — report partial state honestly
            return {
                "ok": False,
                "failed_at": where,
                "failed_component": entry.file_path,
                "error": str(e),
                "inserted_components": inserted,
                "mates_created": mates_created,
                "steps": step_results,
                "rolled_back": False,
                "mitigation": ("Deletion is deferred by design: use "
                    "set_component_suppression to reversibly park the failed "
                    "component, or fix the mate and record a new plan."),
            }

    # Final verification gate: the mate-or-incomplete invariant on LIVE state.
    info = _call_tool_function(get_active_assembly_info)
    mated_names: set[str] = set()
    for m in info.get("mates", []):
        mated_names.update(m.get("components", []))
    floating = [name for name in inserted[1:] if name not in mated_names]
    component_count = len(info.get("components", []))
    mate_count = len(info.get("mates", []))
    required_min = max(component_count - 1, 0)
    verified = mate_count >= required_min and not floating

    saved = None
    if verified and plan.save_path:
        saved = _call_tool_function(save_as, plan.save_path)

    return {
        "ok": verified,
        "assembly_plan_id": assembly_plan_id,
        "steps": step_results,
        "verification": {
            "component_count": component_count,
            "mate_count": mate_count,
            "required_min_mates": required_min,
            "floating_components": floating,
        },
        "saved": saved,
        "warnings": plan.warnings,
        "note": ("Review with capture_views(['iso']) — a flipped ANTIALIGNED mate "
            "is not a missing mate."),
    }


@mcp.tool()
def verify_assembly_report(
    expected_component_count: int | None = None,
    expected_size_mm: list[float] | None = None,
    include_interference: bool = True,
    capture_view_names: list[str] | None = None,
) -> dict:
    """END-of-build verification report for the ACTIVE assembly. Read-only.

    Assembly analog of `verify_build_report`. Hard gate: mate coverage — every
    active non-fixed component must sit in ≥1 active mate (floating components
    are NAMED); optional `expected_component_count` / `expected_size_mm` (bbox
    envelope); interference (pass = 0 clashes; disable for intentional contact
    fits). Advisory: suppressed components/mates inventory. Bundle the final
    render via capture_view_names=["iso"] — a flipped ANTIALIGNED mate is NOT a
    missing mate; only the render shows it.

    Returns {ok, verdict, mate_coverage_check, component_count_check, bbox,
    bbox_check, interference_check, suppressed, screenshot_paths}. An empty
    assembly with no expectation: ok=null, verdict="NOT_CHECKED".
    """
    asm = client.get_active_assembly_info()
    active_comps = [c for c in asm.components if not c.suppressed]
    active_mates = [m for m in asm.mates if not m.suppressed]
    mated_names: set[str] = set()
    for m in active_mates:
        mated_names.update(m.components)
    floating = [
        c.name
        for c in active_comps
        if not c.fixed and c.name not in mated_names
    ]
    n_fixed = sum(1 for c in active_comps if c.fixed)
    required_min = max(len(active_comps) - max(n_fixed, 1), 0)
    # Fixed-blind backend fallback: a backend that can't read IsFixed (the
    # add-in pipe leg predating the `fixed` field) reports n_fixed=0, which
    # would name the auto-fixed skeleton as floating on a correct build.
    # When NO component reads fixed and exactly ONE is unmated while the
    # spanning-tree mate count holds, treat it as the presumed skeleton.
    presumed_fixed = None
    if (
        n_fixed == 0
        and len(floating) == 1
        and len(active_comps) > 1
        and len(active_mates) >= required_min
    ):
        presumed_fixed = floating.pop()
    mate_coverage_check = {
        "active_components": len(active_comps),
        "fixed_components": n_fixed,
        "presumed_fixed": presumed_fixed,
        "active_mates": len(active_mates),
        "required_min_mates": required_min,
        "floating_components": floating[:20],
        "floating_count": len(floating),
        "pass": len(active_mates) >= required_min and not floating,
    }

    component_count_check = None
    if expected_component_count is not None:
        actual = len(asm.components)
        component_count_check = {
            "actual": actual,
            "expected": int(expected_component_count),
            "pass": actual == int(expected_component_count),
        }

    bbox = None
    bbox_check = None
    try:
        bbox = client.get_bounding_box()
    except Exception as e:  # bbox is advisory unless an envelope was expected
        bbox = {"error": f"{type(e).__name__}: {e}"}
    if expected_size_mm is not None:
        if "error" in bbox:
            bbox_check = {"pass": False, "error": bbox["error"]}
        else:
            verdict = _compute_bbox_verdict(
                measured_size_mm=bbox["size_mm"],
                expected_size_mm=expected_size_mm,
                measured_volume_mm3=None,
                expected_volume_mm3=None,
            )
            # Normalize to this report's single verdict key ("pass") — the
            # shared bbox helper speaks "ok".
            bbox_check = {**verdict, "pass": verdict["ok"]}

    interference_check = None
    if include_interference:
        try:
            inter = client.check_interference()
            count = int(inter.get("count", 0))
            interference_check = {
                "count": count,
                "interferences": list(inter.get("interferences", []))[:10],
                "pass": count == 0,
            }
        except Exception as e:  # unreadable ≠ clashing: advisory, not a fail
            interference_check = {
                "error": f"{type(e).__name__}: {e}",
                "pass": None,
            }

    suppressed = {
        "components": [c.name for c in asm.components if c.suppressed][:20],
        "mates": [m.name for m in asm.mates if m.suppressed][:20],
        "component_count": sum(1 for c in asm.components if c.suppressed),
        "mate_count": sum(1 for m in asm.mates if m.suppressed),
    }

    screenshot_paths: list[str] = []
    if capture_view_names:
        screenshot_paths = _capture_report_views(capture_view_names)

    hard_checks = [
        c
        for c in (mate_coverage_check, component_count_check, bbox_check,
                  interference_check)
        if c is not None and c.get("pass") is not None
    ]
    # An assembly with nothing in it satisfies every relative check; only a
    # stated expectation can pass or fail it.
    if not active_comps and component_count_check is None and bbox_check is None:
        ok = None
    else:
        ok = all(c["pass"] for c in hard_checks)
    return _compact_floats({
        "ok": ok,
        "verdict": _report_verdict(ok),
        "assembly": asm.name,
        "active_config": asm.active_config,
        "mate_coverage_check": mate_coverage_check,
        "component_count_check": component_count_check,
        "bbox": bbox,
        "bbox_check": bbox_check,
        "interference_check": interference_check,
        "suppressed": suppressed,
        "screenshot_paths": screenshot_paths,
        "note": ("A flipped ANTIALIGNED mate is not a missing mate — confirm "
            "orientation in the render."),
    })


# --- Batch automation lane: record→review→run over a FILESET -----------------
# The THIRD instance of the orchestrator spine (after FeaturePlan / AssemblyPlan,
# see docs/AUTOMATION_LANE.md). SEPARATE from the part/assembly allow-lists by
# design: a cross-file batch touches many SAVED files and has no feature-tree
# rollback, so its safety net is the dry-run preview + the complete manifest, not
# undo. The AI picks verb + args + scope; the open/save/close lifecycle is driven
# here directly, never name-dispatched (more constrained, not less).


class _BatchOpHandler:
    """One batch verb: how to read 'old' and compute/apply 'new' per file, plus
    the flags the engine needs — `mutates_source` (drives save-before-close),
    `is_inspection` (read-only health/report → counted as 'inspected', not
    'skipped'), and `doc_suffixes` (which doc types the verb targets).
    `run(client, params, path, *, apply, out_dir) -> dict` returns the per-file
    row fields (`path` is the file currently open; `out_dir` is the plan's single
    output directory — export/BOM use it, metadata/health verbs ignore it)."""

    def __init__(self, verb, mutates_source, is_inspection, doc_suffixes, run):
        self.verb = verb
        self.mutates_source = mutates_source        # write the source doc → save-before-close
        self.is_inspection = is_inspection          # read-only health/report → 'inspected' bucket
        self.doc_suffixes = doc_suffixes
        self.run = run  # plain function (stored as attr → NOT bound; no self)


def _batch_set_custom_property(client, params, path, *, apply, out_dir="",
                               taken=None) -> dict:
    """Tier 1 — set/replace one custom property. Reads the old value (for the
    preview diff), writes only when apply=True. (out_dir n/a.)"""
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SolidWorksError("set_custom_property requires a non-empty 'name'.")
    config = params.get("config", "") or ""
    new = "" if params.get("value") is None else str(params.get("value"))
    old = client.get_custom_properties(config).get(name)
    if apply:
        client.set_custom_property(name, new, config)
    return {"name": name, "config": config or "@", "old": old, "new": new,
            "changed": old != new}


# SW's SaveAs infers the format from the FILE EXTENSION, and that extension is
# NOT always the lowercase of the format name — e.g. SW rejects `.iges` and wants
# `.igs` (verified live 2026-06-23). Normalise common format names/aliases to the
# extension SW actually accepts, so a caller can say "IGES" / "parasolid" / "STP".
_EXPORT_FORMAT_EXT = {
    "iges": "igs",
    "ige": "igs",
    "parasolid": "x_t",
    "xt": "x_t",
    "stp": "step",
}


def _dedupe_artifact_target(target: str, taken: set[str] | None) -> str:
    """Two sources with the same stem (different subfolders) exporting into one
    shared out_dir must not silently overwrite each other's artifact: suffix
    __2, __3... on collision within this run. Case-insensitive (Windows)."""
    if taken is None:
        return target
    from pathlib import Path

    p = Path(target)
    candidate = target
    n = 1
    while candidate.lower() in taken:
        n += 1
        candidate = str(p.with_name(f"{p.stem}__{n}{p.suffix}"))
    taken.add(candidate.lower())
    return candidate


def _batch_export_document(client, params, path, *, apply, out_dir="",
                           taken=None) -> dict:
    """Tier 2 — export each file to a neutral format (STEP default). Writes a
    SEPARATE on-host file named <stem>.<ext> in out_dir (or beside the source);
    the native doc is never re-saved. The requested format is normalised to the
    extension SW's SaveAs accepts (e.g. iges -> igs; see `_EXPORT_FORMAT_EXT`)."""
    from pathlib import Path

    fmt = str(params.get("format") or params.get("ext") or "step").lower().lstrip(".")
    ext = _EXPORT_FORMAT_EXT.get(fmt, fmt)
    src = Path(path)
    # The IR validates params['out_dir'] as a destination too — honor it as the
    # fallback when the plan-level out_dir is empty (never silently ignore it).
    dest = out_dir or str(params.get("out_dir") or "")
    target = _dedupe_artifact_target(
        str((Path(dest) if dest else src.parent) / f"{src.stem}.{ext}"),
        taken,
    )
    if apply:
        client.export_document(target)
    return {"old": str(src), "new": target, "format": ext, "changed": True}


def _batch_force_rebuild(client, params, path, *, apply, out_dir="",
                         taken=None) -> dict:
    """Tier 4 — force a rebuild and report health (read-only inspection)."""
    res = client.force_rebuild() if apply else {"rebuilt": None}
    return {"old": None,
            "new": ("rebuilt" if res.get("rebuilt") else "not-run" if apply is False
                    else "rebuild-failed"),
            "rebuilt": res.get("rebuilt"), "errors": res.get("errors", 0),
            "changed": False}


def _batch_check_interference(client, params, path, *, apply, out_dir="",
                              taken=None) -> dict:
    """Tier 4 — interference detection on each assembly (read-only inspection)."""
    res = client.check_interference() if apply else {"count": None}
    count = res.get("count")
    return {"old": None,
            "new": (f"{count} interferences" if count is not None else "no-run"),
            "count": count, "interferences": res.get("interferences", []),
            "changed": False}


def _batch_get_bom(client, params, path, *, apply, out_dir="",
                   taken=None) -> dict:
    """Tier 5 — top-level BOM per assembly; writes a <stem>_bom.csv sidecar
    on-host into out_dir (or beside the source). Read-only inspection."""
    bom = client.get_bom()
    rows = bom.get("rows", [])
    dest = out_dir or str(params.get("out_dir") or "")
    csv_path = _write_bom_csv(path, rows, dest, taken) if apply else None
    return {"old": None,
            "new": csv_path or f"{bom.get('count', 0)} comps / {bom.get('unique', 0)} unique",
            "rows": rows, "csv": csv_path, "changed": False}


# Run-time verb surface. A verb MUST be IR-allow-listed (BATCH_OP_VERBS) AND have
# a handler here; verbs in BATCH_OP_VERBS without a handler are tiers not yet
# shipped — run_batch_job raises on them (never a silent no-op). `mutates_source`
# derives from SOURCE_MUTATING_VERBS so the IR and engine never drift.
_BATCH_OP_HANDLERS: dict[str, _BatchOpHandler] = {
    "set_custom_property": _BatchOpHandler(
        verb="set_custom_property",
        mutates_source="set_custom_property" in SOURCE_MUTATING_VERBS,
        is_inspection=False,
        doc_suffixes=(".sldprt", ".sldasm", ".slddrw"),
        run=_batch_set_custom_property,
    ),
    "export_document": _BatchOpHandler(
        verb="export_document",
        mutates_source="export_document" in SOURCE_MUTATING_VERBS,  # False
        is_inspection=False,                                        # produces an artifact
        doc_suffixes=(".sldprt", ".sldasm", ".slddrw"),
        run=_batch_export_document,
    ),
    "force_rebuild": _BatchOpHandler(
        verb="force_rebuild",
        mutates_source="force_rebuild" in SOURCE_MUTATING_VERBS,    # False
        is_inspection=True,
        doc_suffixes=(".sldprt", ".sldasm", ".slddrw"),
        run=_batch_force_rebuild,
    ),
    "check_interference": _BatchOpHandler(
        verb="check_interference",
        mutates_source="check_interference" in SOURCE_MUTATING_VERBS,  # False
        is_inspection=True,
        doc_suffixes=(".sldasm",),                                  # assembly-only
        run=_batch_check_interference,
    ),
    "get_bom": _BatchOpHandler(
        verb="get_bom",
        mutates_source="get_bom" in SOURCE_MUTATING_VERBS,         # False
        is_inspection=True,
        doc_suffixes=(".sldasm",),                                  # assembly-only
        run=_batch_get_bom,
    ),
}


def _resolve_batch_handler(verb: str) -> _BatchOpHandler:
    handler = _BATCH_OP_HANDLERS.get(verb)
    if handler is None:
        raise SolidWorksError((f"Batch verb {verb!r} has no available handler yet "
            f"(active verbs: {sorted(_BATCH_OP_HANDLERS)})."))
    return handler


def _resolve_fileset(plan: BatchJobPlan, handler: _BatchOpHandler) -> list:
    """Resolve the fileset to a path list — path-metadata ONLY (no geometry read
    or transmission at scope time, constraint #1). Explicit paths win; else an
    actual glob pattern (e.g. "*.sldprt", "bracket_*.sldasm") if `glob` is given;
    else the folder filtered by the op's default doc_suffixes."""
    from pathlib import Path

    spec = plan.fileset
    if spec.paths:
        return [Path(p) for p in spec.paths]
    if spec.glob:
        # Honor `glob` as a REAL glob pattern (matches the field name + the tool
        # docs). Keep iter_doc_files' lock-file skip + exclude + deterministic
        # sort so a preview row maps 1:1 to its later apply row.
        root = Path(spec.root)
        walker = root.rglob(spec.glob) if spec.recurse else root.glob(spec.glob)
        excludes = tuple(spec.exclude)
        return sorted(
            p for p in walker
            if p.is_file()
            and not p.name.startswith("~$")
            and not any(x in str(p) for x in excludes)
        )
    return iter_doc_files(
        spec.root, handler.doc_suffixes, recurse=spec.recurse, exclude=spec.exclude
    )


def _walk_fileset(sw_client, files, handler, params, *, apply, save_after,
                  out_dir="", continue_on_error=True) -> list[dict]:
    """Open each file SERIALLY, run the handler, save iff it mutates the source
    (and save_after), ALWAYS close what the walk opened. A file already open in
    SW is never touched (preview included): it gets an 'error' row with
    open_in_sw=True — the force-close would otherwise QuitDoc the designer's
    unsaved work. Per-file isolation: a bad file gets an 'error' row and the
    batch continues (unless continue_on_error=False, which stops after the first
    error). Mirrors part_index.index_folder's open→op→finally-close→collect-and-
    continue loop. SW COM is single-process — never parallelize this (all
    geometry work is serial). The client is threaded in (not read from module
    scope) so handlers and the loop share one explicit dependency."""
    rows: list[dict] = []
    taken: set[str] = set()   # artifact targets claimed this run (collision guard)
    for path in files:
        p = str(path)
        row: dict = {"path": p}
        try:
            ensure_not_open(sw_client, p)         # only ever close what WE open
            sw_client.open_document(p)            # silent open (WinCom OpenDoc6)
            try:
                row.update(handler.run(sw_client, params, p, apply=apply,
                                       out_dir=out_dir, taken=taken))
                if apply and handler.mutates_source and save_after:
                    save_res = sw_client.save_active_document()  # BEFORE the close
                    row["saved"] = bool(save_res.get("saved", True))
                row["status"] = "applied" if apply else "preview"
            finally:
                sw_client.close_active_document(force=True)   # release what we opened
        except Exception as exc:                  # per-file: collect + continue
            row["status"] = "error"
            row["error"] = str(exc)
            if isinstance(exc, DocumentOpenInSolidWorks):
                row["open_in_sw"] = True          # untouched: designer's own doc
        rows.append(row)
        if row["status"] == "error" and not continue_on_error:
            break
    return rows


def _write_batch_manifest(plan: BatchJobPlan, rows: list[dict]) -> str:
    """Write the run manifest as a JSON sidecar INSIDE the target folder (like
    the part index) — derived from customer files, so on-host + gitignored,
    never the repo. Best-effort: a write failure never fails the batch."""
    import json
    from pathlib import Path

    folder = plan.out_dir or plan.fileset.root
    if not folder:
        return ""
    try:
        root = Path(folder)
        if not root.is_dir():
            return ""
        target = root / f"solidworks_harness_batch_manifest_{plan.batch_job_id}.json"
        target.write_text(
            json.dumps(
                {"batch_job_id": plan.batch_job_id, "intent": plan.intent,
                 "verb": plan.op.verb, "rows": rows},
                ensure_ascii=False, indent=2),
            encoding="utf-8")
        return str(target)
    except Exception:
        return ""


def _write_bom_csv(src_path: str, rows: list[dict], out_dir: str,
                   taken: set[str] | None = None) -> str:
    """Write a per-assembly BOM as <stem>_bom.csv on-host (out_dir or beside the
    source). Best-effort: a write failure never fails the batch."""
    import csv
    from pathlib import Path

    try:
        src = Path(src_path)
        target = Path(_dedupe_artifact_target(
            str((Path(out_dir) if out_dir else src.parent) / f"{src.stem}_bom.csv"),
            taken,
        ))
        with target.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["component", "qty"])
            for r in rows:
                writer.writerow([r.get("component", ""), r.get("qty", "")])
        return str(target)
    except Exception:
        return ""


def _rehydrate_batch_job(stored: dict) -> BatchJobPlan:
    """Rebuild the typed BatchJobPlan from its registry dict (gates are
    deterministic, so re-derivation matches what record time reported)."""
    return BatchJobPlan.from_payload(
        batch_job_id=stored["batch_job_id"],
        intent=stored["intent"],
        fileset=stored["fileset"],
        operation=stored["op"],
        continue_on_error=stored.get("continue_on_error", True),
        save_after=stored.get("save_after", True),
        out_dir=stored.get("out_dir", ""),
        assumptions=stored.get("assumptions"),
        confidence=stored.get("confidence"),
    )


@mcp.tool()
def record_batch_job(
    intent: str,
    fileset: dict,
    operation: dict,
    save_after: bool = True,
    continue_on_error: bool = True,
    out_dir: str = "",
    confidence: int | None = None,
    preview_cap: int = 200,
) -> dict:
    """Record a BatchJob (ONE deterministic verb over a fileset) and dry-run it.

    Returns a DRY-RUN preview (old→new per file) WITHOUT mutating anything. That
    preview IS the human approval at scale: you approve verb + scope + the diff,
    not 70k files one by one. Review it, then execute with run_batch_job.

    Args:
        intent: One sentence: what bulk change is this?
        fileset: {root, glob?, recurse?, paths?, exclude?, confidence?} — the
            folder (+filter) or an explicit list of paths. Resolving the scope
            reads ONLY path metadata.
        operation: {verb, params} — verb ∈ set_custom_property /
            export_document / force_rebuild / check_interference / get_bom. E.g.
            {"verb":"set_custom_property",
             "params":{"name":"Supplier","value":"ACME","config":""}}.
        save_after: save each file after a verb that modifies the document
            (e.g. set_custom_property). export/health/BOM never save the source.
        continue_on_error: True → one bad file does not abort the batch (each
            skip is reported in the manifest).
        out_dir: ONE folder for outputs (export/BOM) and the manifest ("" = next
            to the source). A network path here raises a warning.
        confidence: plan 0–10 (drives go_recommendation: <6 → handback).
        preview_cap: max rows in the preview.

    Returns {batch_job_id, matched_files, preview, preview_truncated,
    preview_note, warnings, go_recommendation}.
    """
    job_id = _next_prefixed_id("batch_job", _BATCH_JOB_REGISTRY)
    plan = BatchJobPlan.from_payload(
        batch_job_id=job_id,
        intent=intent,
        fileset=fileset,
        operation=operation,
        save_after=save_after,
        continue_on_error=continue_on_error,
        out_dir=out_dir,
        confidence=confidence,
    )
    _BATCH_JOB_REGISTRY.append(plan.to_dict())

    preview: list[dict] = []
    matched = 0
    truncated = False
    preview_note = ""
    if plan.has_required_sentinels():
        preview_note = "Blocked (empty fileset or '<required>') — nothing to preview."
    elif plan.op.verb not in _BATCH_OP_HANDLERS:
        preview_note = (f"Verb {plan.op.verb!r} has no handler yet; run_batch_job will fail "
            "until it ships.")
    else:
        handler = _BATCH_OP_HANDLERS[plan.op.verb]
        files = _resolve_fileset(plan, handler)
        matched = len(files)
        if matched == 0:
            preview_note = ("Fileset matched 0 files — check folder/filter; run_batch_job "
                "will refuse an empty batch.")
        capped = files[: int(preview_cap)]
        truncated = matched > len(capped)
        preview = _walk_fileset(
            client, capped, handler, plan.op.params,
            apply=False, save_after=False, out_dir=plan.out_dir,
            continue_on_error=True)

    return {
        "batch_job_id": job_id,
        "matched_files": matched,
        "preview": preview,
        "preview_truncated": truncated,
        "preview_note": preview_note,
        "warnings": plan.warnings,
        "go_recommendation": plan.go_recommendation,
    }


@mcp.tool()
def run_batch_job(
    batch_job_id: str,
    override_low_confidence: bool = False,
    override_warnings: bool = False,
) -> dict:
    """Execute a recorded BatchJob file by file, with a COMPLETE manifest.

    Each file gets a receipt (opened/op/saved/closed); every skipped file is
    reported (silent truncation is the cardinal sin). THIS call (approved in the
    MCP client) is the human approval of the batch.

    Gates (three levels, like run_assembly_plan):
      1) go_recommendation='partial_or_handback' blocks unless
         override_low_confidence=True;
      2) 'risky' warnings (irreversible-without-save / network path) block
         unless override_warnings=True (INDEPENDENT flag: forcing one does not
         disable the other);
      3) an empty fileset, 0 files resolved, or an unresolved '<required>' is
         ALWAYS rejected.
    Never deletes files (deletion deferred by design). Returns {ok, changed,
    skipped, inspected, failed, manifest, failures, log_path} (read-only verbs —
    rebuild/interference/BOM — count as 'inspected', not 'skipped').
    """
    stored = next(
        (p for p in _BATCH_JOB_REGISTRY
         if p.get("batch_job_id") == batch_job_id),
        None,
    )
    if stored is None:
        raise SolidWorksError((f"No BatchJob with id {batch_job_id!r}. Record one with "
            "record_batch_job first."))
    plan = _rehydrate_batch_job(stored)

    # Gate 1 — confidence.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation,
            "warnings": plan.warnings,
            "message": ("Low confidence: batch flagged for review. Pass "
                "override_low_confidence=True to force."),
        }
    # Gate 2 — advisory warnings (independent flag).
    if plan.risky and not override_warnings:
        return {
            "ok": False,
            "blocked": "warnings",
            "warnings": plan.warnings,
            "risky": plan.risky,
            "message": ("Active advisories (see 'risky'). Pass override_warnings=True to "
                "proceed."),
        }
    # Gate 3 — empty fileset / unresolved <required>: never overridable.
    if plan.has_required_sentinels():
        raise SolidWorksError(("Batch has an empty fileset or unresolved '<required>' — never runs "
            "(no value is invented)."))

    handler = _resolve_batch_handler(plan.op.verb)   # raises if not yet shipped
    files = _resolve_fileset(plan, handler)
    # Gate 4 — the fileset resolved to ZERO files at run time: wrong folder or
    # filter. Refuse (no manifest) instead of "applying" a no-op silently.
    if not files:
        return {
            "ok": False,
            "blocked": "empty_match",
            "matched_files": 0,
            "message": ("Fileset matched ZERO files at run time — wrong folder or "
                "filter. Fix the scope and re-record (a 0-file batch never "
                "'applies' silently)."),
        }
    rows = _walk_fileset(
        client, files, handler, plan.op.params,
        apply=True, save_after=plan.save_after, out_dir=plan.out_dir,
        continue_on_error=plan.continue_on_error)

    failed = [r for r in rows if r.get("status") == "error"]
    applied = [r for r in rows if r.get("status") == "applied"]
    if handler.is_inspection:
        # Read-only health/report verbs ran on every file — that's not 'skipped'.
        inspected = applied
        changed: list[dict] = []
        skipped: list[dict] = []
    else:
        inspected = []
        changed = [r for r in applied if r.get("changed", True)]
        skipped = [r for r in applied if not r.get("changed", True)]
    log_path = _write_batch_manifest(plan, rows)

    return {
        "ok": not failed,                 # success iff every file succeeded
        "batch_job_id": batch_job_id,
        "verb": plan.op.verb,
        "matched_files": len(rows),
        "changed": len(changed),
        "skipped": len(skipped),
        "inspected": len(inspected),
        "failed": len(failed),
        "manifest": rows,
        "failures": failed,
        "log_path": log_path,
        "warnings": plan.warnings,
    }


# --- Macro / codegen lane: record→review→run AI-authored VBA -----------------
# This optional lane executes arbitrary VBA via RunMacro2. Execution is disabled
# by default and requires SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1 in addition to the
# record/review flow and per-run warning override.


def _append_macro_audit(plan) -> str:
    """Append the source that ran to an on-host audit log. The path comes from
    SOLIDWORKS_HARNESS_MACRO_AUDIT_LOG; when that is unset it DEFAULTS to
    ``~/.solidworks_harness/macro_audit.log`` so this lane, which runs arbitrary code, ALWAYS
    leaves a durable on-host trail — the env var is an OVERRIDE for a
    user-specified location, not an on/off switch. Best-effort — never fails
    a run; returns "" only if even the default write fails (then run_macro_job
    flags audit_recorded=false). Stays on-host + gitignored (VBA is
    text/work-product, never the repo)."""
    from pathlib import Path

    log_path = setting("MACRO_AUDIT_LOG").strip()
    if not log_path:
        log_path = str(prefer_existing(
            Path.home() / ".solidworks_harness" / "macro_audit.log",
            Path.home() / ".mcp_cad" / "macro_audit.log",
        ))
    try:
        entry = (
            f"=== {plan.macro_job_id} | {plan.intent} | "
            f"by={plan.provenance.generated_by or '?'} ===\n"
            f"{plan.generated_source}\n\n"
        )
        target = Path(log_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        return log_path
    except Exception:
        return ""


def _rehydrate_macro_job(stored: dict) -> MacroJobPlan:
    return MacroJobPlan.from_payload(
        macro_job_id=stored["macro_job_id"],
        intent=stored["intent"],
        generated_source=stored["generated_source"],
        language=stored.get("language", "vba"),
        proc_name=stored.get("proc_name", "main"),
        provenance=stored.get("provenance"),
        assumptions=stored.get("assumptions"),
        confidence=stored.get("confidence"),
    )


@mcp.tool()
def record_macro_job(
    intent: str,
    generated_source: str,
    proc_name: str = "main",
    provenance: dict | None = None,
    assumptions: list[str] | None = None,
    confidence: int | None = None,
) -> dict:
    """Record a MacroJob: AI-authored VBA to be run via RunMacro2.

    Runs arbitrary SolidWorks API code, to cover tasks
    outside the verb catalog. Advisory only: runs NOTHING. HUMAN REVIEW of
    `generated_source` here is the approval; then execute with run_macro_job.

    Args:
        intent: One sentence: what does the macro do?
        generated_source: the full VBA body (a Sub `main`, unless proc_name).
            .swb format only (plain-text VBA7).
        proc_name: the entry Sub (default 'main').
        provenance: {source_kind?: authored|template|recorded, template_id?,
            generated_by?, notes?} — for auditing.
        confidence: 0–10 (drives go_recommendation).

    Returns {macro_job_id, source_preview, line_count, proc_name, warnings,
    risky, go_recommendation}. A '<required>' in the source BLOCKS
    run_macro_job.
    """
    job_id = _next_prefixed_id("macro_job", _MACRO_JOB_REGISTRY)
    plan = MacroJobPlan.from_payload(
        macro_job_id=job_id,
        intent=intent,
        generated_source=generated_source,
        proc_name=proc_name,
        provenance=provenance,
        assumptions=assumptions,
        confidence=confidence,
    )
    _MACRO_JOB_REGISTRY.append(plan.to_dict())
    return {
        "macro_job_id": job_id,
        "source_preview": plan.source_preview(),
        "line_count": plan.generated_source.count("\n") + 1,
        "proc_name": plan.proc_name,
        "warnings": plan.warnings,
        "risky": plan.risky,
        "exfil_signals": plan.exfil_signals,
        "go_recommendation": plan.go_recommendation,
    }


@mcp.tool()
def run_macro_job(
    macro_job_id: str,
    override_low_confidence: bool = False,
    override_warnings: bool = False,
) -> dict:
    """Execute a recorded MacroJob on the host via RunMacro2.

    Disabled by default. Set SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1 before starting the
    server to opt in. This is arbitrary code execution; heuristic token scans,
    source review, warning overrides, audit logging, and temporary-file cleanup
    do not sandbox the macro or prove that it is safe.

    Writes the source to a temp .swb ON THE HOST, runs it (UserControl=False),
    rebuilds, and deletes the temp file. THIS call (approved in the MCP client)
    is the human approval.

    Gates (four levels):
      0) network-egress signals (HTTP/stream/download/UNC) → a rejection that
         cannot be overridden;
      1) go_recommendation='partial_or_handback' blocks unless
         override_low_confidence=True;
      2) 'risky' warnings (always include the #2 note, plus filesystem/shell
         signals) block unless override_warnings=True (independent flag);
      3) an unresolved '<required>' in the source is ALWAYS rejected.
    The source that runs is appended to an on-host audit log
    (SOLIDWORKS_HARNESS_MACRO_AUDIT_LOG). The .swb lives and dies on the host (VBA is
    text). Returns {ok, ran, run_error, rebuilt, audit_log, audit_recorded}.
    """
    if setting("ENABLE_UNSAFE_MACROS").strip() != "1":
        raise SolidWorksError(
            "Arbitrary VBA execution is disabled by default. Set "
            "SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1 before starting the server only if "
            "you accept the risk and have reviewed the source."
        )

    stored = next(
        (p for p in _MACRO_JOB_REGISTRY
         if p.get("macro_job_id") == macro_job_id),
        None,
    )
    if stored is None:
        raise SolidWorksError((f"No MacroJob with id {macro_job_id!r}. Record one with "
            "record_macro_job first."))
    plan = _rehydrate_macro_job(stored)

    # Gate 0 — selected network-egress indicators. A macro that can send data
    # off-host (HTTP /
    # stream / download / UNC) NEVER runs, regardless of any override.
    if plan.exfil_signals:
        raise SolidWorksError((f"Macro has network-egress signals ({plan.exfil_signals}); "
            "this block cannot be overridden. Rewrite without network/HTTP/UNC access."))

    # Gate 1 — confidence.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False, "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation, "warnings": plan.warnings,
            "message": ("Low confidence: macro flagged for review. Pass "
                "override_low_confidence=True to force."),
        }
    # Gate 2 — advisory warnings (a macro is always risky; independent flag).
    if plan.risky and not override_warnings:
        return {
            "ok": False, "blocked": "warnings",
            "warnings": plan.warnings, "risky": plan.risky,
            "message": ("This is arbitrary VBA (crosses #2) — review the source and pass "
                "override_warnings=True to run."),
        }
    # Gate 3 — unresolved <required>: never overridable.
    if plan.has_required_sentinels():
        raise SolidWorksError(("The source has an unresolved '<required>' — never runs (no value is "
            "invented)."))

    # Materialize the source to a temp .swb on-host, run it, ALWAYS delete it.
    import os as _os
    import tempfile

    audit_log = _append_macro_audit(plan)
    fd, tmp = tempfile.mkstemp(suffix=".swb", prefix="solidworks_harness_macro_")
    result = None
    run_error_msg = ""
    try:
        with _os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(plan.generated_source)
        module = _os.path.splitext(_os.path.basename(tmp))[0] + "1"
        try:
            result = client.run_macro(tmp, module, plan.proc_name)
        except SolidWorksError as exc:
            # A failed macro REPORTS (matches run_batch_job's non-raising style),
            # rather than propagating as a tool exception.
            run_error_msg = str(exc)
    finally:
        try:
            _os.remove(tmp)
        except Exception:
            pass

    # The audit log is the macro lane's surviving rail for crossing #2. If it
    # wasn't written (env unset, or the append failed), say so loudly rather
    # than letting arbitrary VBA run with no durable record.
    run_warnings = list(plan.warnings)
    if not audit_log:
        run_warnings.append(("Macro ran WITHOUT a durable audit record (SOLIDWORKS_HARNESS_MACRO_AUDIT_LOG "
            "unset or the write failed)."))
    if result is None:                       # run_macro raised → honest failure dict
        return {
            "ok": False,
            "macro_job_id": macro_job_id,
            "ran": False,
            "run_error": None,
            "rebuilt": None,
            "audit_log": audit_log,
            "audit_recorded": bool(audit_log),
            "warnings": run_warnings,
            "message": run_error_msg,
        }
    return {
        "ok": bool(result.get("ran")) and result.get("run_error", 0) == 0,
        "macro_job_id": macro_job_id,
        "ran": result.get("ran"),
        "run_error": result.get("run_error"),
        "rebuilt": result.get("rebuilt"),
        "audit_log": audit_log,
        "audit_recorded": bool(audit_log),
        "warnings": run_warnings,
    }


_NOT_CHECKED_MESSAGE = (
    "Nothing was checked: no expected value was given, so this is a readback, not a "
    "pass. Give at least one of drawing_spec_id, expected_size_mm, expected_mass_g or "
    "expected_feature_count, taken from the source drawing or request."
)
_VOLUME_ONLY_MESSAGE = (
    "Not a pass: expected_volume_mm3 is only a rough check (see volume_check) and "
    "never decides the verdict. Also give at least one of drawing_spec_id, "
    "expected_size_mm, expected_mass_g or expected_feature_count, taken from the "
    "source drawing or request."
)


def _report_verdict(ok: bool | None) -> str:
    return "NOT_CHECKED" if ok is None else "PASS" if ok else "FAIL"


# Report keys a compact report always carries, even when null/empty.
_REPORT_CORE_KEYS = frozenset({"build_report_id", "ok", "bbox", "mass_properties"})
# Inventory/prose blocks that carry signal only when cuts exist or a check fails.
_REPORT_INVENTORY_KEYS = frozenset({
    "caveats", "occluded_features", "recommended_section_views",
})


_REPORT_CAVEATS = [
    "Report is advisory; human visual comparison against the source "
    "render is still required.",
    "BBox cannot detect wrong topology that preserves the envelope.",
    "internal_features_check proves build fidelity (model matches the "
    "recorded spec), not interpretation (a misread drawing is not caught).",
    "occluded_features marked UNVERIFIED-by-render need a section render "
    "(capture_views section) or list_faces read — an iso view can't see them.",
]


def _interrupted_bores_note(split: list[dict]) -> str:
    dias = ", ".join(f"Ø{d:g}" for d in sorted({round(b["diameter_mm"], 2) for b in split}))
    return (
        f"{len(split)} bore(s) ({dias}) are interrupted: walls in line with a gap between "
        "them, as in a clevis, a bore a slot crosses, or holes through separate flanges. "
        "`segments_mm` gives each wall. Confirm that is intended."
    )


def _compact_build_report(report: dict, keep_inventory: bool) -> dict:
    """verify_build_report compact=True view: null/empty optional fields are
    omitted, and — on a cut-free part where nothing failed — so are the
    constant caveats prose and the occluded inventory (empty or noise there), incl.
    a PASSING bbox_check's constant caveats (unless its volume is off by >10x). The
    prose that is the same on every report is left out, and so are the sizes that
    bbox_check repeats. The registry keeps the FULL report either way."""
    out = {
        k: v for k, v in report.items()
        if (keep_inventory or k not in _REPORT_INVENTORY_KEYS)
        and (k in _REPORT_CORE_KEYS or v not in (None, "", []))
    }
    if "bores" in out:
        out["bores"] = group_bores(out["bores"])
    bc = out.get("bbox_check")
    if (
        isinstance(bc, dict) and "caveats" in bc
        and bc.get("pass", bc.get("ok")) is True
        and (bc.get("volume") or {}).get("within_order_of_magnitude", True)
    ):
        repeated = {"caveats", "measured_size_mm", "expected_size_mm"}
        out["bbox_check"] = {k: v for k, v in bc.items() if k not in repeated}
    if "caveats" in out:
        out["caveats"] = [c for c in out["caveats"] if c not in _REPORT_CAVEATS]
        if not out["caveats"]:
            del out["caveats"]
    return out


@mcp.tool(structured_output=False)
def verify_build_report(
    drawing_spec_id: str | None = None,
    expected_size_mm: list[float] | None = None,
    expected_mass_g: float | None = None,
    mass_tolerance_pct: float = 2.0,
    expected_volume_mm3: float | None = None,
    expected_feature_count: int | None = None,
    size_tolerance_mm: float | None = None,
    capture_view_names: list[str] | None = None,
    notes: str | None = None,
    compact: bool = True,
) -> dict | list:
    """FINAL verification report for the active part (end-of-build gate).

    Each of these you give must match for a PASS: size (drawing_spec_id|
    expected_size_mm, ±size_tolerance_mm: default 0.5 mm or 0.1%, the larger),
    expected_mass_g (±mass_tolerance_pct), expected_feature_count.
    expected_volume_mm3 is a rough check that never decides. Sizes are compared in
    any order, so which way the part lies is not checked; nor is where a feature
    sits: compare `bores` and a render with the drawing.
    capture_view_names=["iso",..] → renders INLINE (privacy: see capture_views).
    compact=True omits nulls and, with no cuts or failures,
    caveats/occluded. notes: free text. Returns {ok, verdict, bbox, *_check,
    ...}. With no expected value, or only a volume: ok=null,
    verdict="NOT_CHECKED" — not a pass.
    """
    if drawing_spec_id:
        spec = _get_drawing_spec(drawing_spec_id)
        if expected_size_mm is None:
            expected_size_mm = expected_size_from_spec(spec)
    else:
        spec = None

    bbox = client.get_bounding_box()
    part = client.get_active_part_info()
    mass_props = None
    try:
        mass_props = client.get_mass_properties()
    except Exception as e:  # Mass is advisory; never block the report.
        mass_props = {"error": f"{type(e).__name__}: {e}"}
    # Locale-ρ trap, surfaced AT READ TIME: no material (or a grade from a
    # localized material DB, on an install in another language, that fell back)
    # reads as ρ=1000 (water) — mass_g is then non-physical.
    density_warning = None
    if isinstance(mass_props, dict) and "error" not in mass_props:
        dens = mass_props.get("density_kg_per_m3")
        if dens is not None and abs(float(dens) - 1000.0) < 1e-6:
            density_warning = (
                "density = 1000 kg/m3 (water): no material applied, so mass_g is "
                "NOT physical — use volume x a known density, or set_material first."
            )

    bbox_check = None
    measured_volume = (
        mass_props.get("volume_mm3")
        if isinstance(mass_props, dict) and "error" not in mass_props
        else None
    )
    # With a size, the comparison is reported inside bbox_check instead.
    volume_check = (
        _volume_evidence(measured_volume, expected_volume_mm3)
        if expected_size_mm is None else None
    )
    if expected_size_mm is not None:
        bbox_check = _compute_bbox_verdict(
            measured_size_mm=bbox["size_mm"],
            expected_size_mm=expected_size_mm,
            tolerance_mm=0.5 if size_tolerance_mm is None else size_tolerance_mm,
            tolerance_pct=0.1 if size_tolerance_mm is None else 0.0,
            measured_volume_mm3=measured_volume,
            expected_volume_mm3=expected_volume_mm3,
        )

    mass_check = None
    if expected_mass_g is not None:
        if not isinstance(mass_props, dict) or "mass_g" not in mass_props:
            mass_check = {
                "pass": False,
                "error": "mass properties unavailable",
                "expected": float(expected_mass_g),
            }
        else:
            mass_check = compare_scalar(
                measured=float(mass_props["mass_g"]),
                expected=float(expected_mass_g),
                tolerance_pct=float(mass_tolerance_pct),
            )

    feature_count_check = None
    if expected_feature_count is not None:
        actual = len(part.features)
        feature_count_check = {
            "actual": actual,
            "expected": int(expected_feature_count),
            "pass": actual == int(expected_feature_count),
        }

    # Geometry + per-cut definition reads, shared by the internal-features check and
    # the occluded-features readout below. Both are advisory and degrade gracefully.
    faces = None
    try:
        faces = without_fillet_faces(client.list_faces(), part.features)
    except Exception:
        faces = None  # geometry read is advisory; both readouts degrade gracefully
    # Body extent for geometric through-vs-blind: a bore face that reaches both ends
    # of the body along its axis is through, regardless of the binding's (flaky)
    # feature-definition read. Degrades to None — through then falls back to describe.
    body_box_mm = None
    try:
        body_box_mm = list(bbox["min_mm"]) + list(bbox["max_mm"])
    except Exception:
        body_box_mm = None
    feature_details: dict[str, dict] = {}
    for f in part.features:
        if f.type in _CUT_BUILT_TYPES:
            try:
                feature_details[f.name] = client.describe_feature(f.name)
            except Exception:
                pass  # describe is advisory; both readouts degrade without it

    # Geometry-first bore inventory: hole specs reconcile against these realised
    # bores (Ø + axis + position), not against the feature tree — resolves two
    # same-Ø bores, sees a split/clevis bore, and lets location be checked.
    bores = enumerate_bores(faces, body_box_mm)
    split_bores = [b for b in bores if b["split"]]
    internal_features_check = None
    if spec is not None and spec.internal_features:
        internal_features_check = reconcile_internal_features(
            spec, part.features, faces=faces, body_box_mm=body_box_mm,
            bores=bores, feature_details=feature_details,
        )

    # Occluded-feature readout: every cut whose interior an iso render can't verify,
    # labeled 'confirmed-by-geometry' (a through bore corroborated by a cylindrical
    # face) or 'UNVERIFIED-by-render' (a blind/occluded bottom needs a true section
    # render — UNVERIFIED on this binding; only feature-tree / face readback here).
    # Advisory only: never flips `ok`.
    occ_dias = cylindrical_face_diameters(faces)
    occluded_features: list[dict] = []
    for f in part.features:
        if f.type not in _CUT_BUILT_TYPES:
            continue
        char = characterize_built_feature(
            f, feature_detail=feature_details.get(f.name), face_dia_pool=occ_dias,
            faces=faces, body_box_mm=body_box_mm,
        )
        if not char["occluded"]:
            continue
        dia = char["diameter_mm"]
        corroborated = "geometry" in (
            char["sources"]["diameter"], char["sources"]["through"]
        ) or (
            dia is not None
            and any(abs(d - dia) <= max(0.2, dia * 0.02) for d in occ_dias)
        )
        confirmed = char["through"] is True and corroborated
        occluded_features.append(
            {
                "name": f.name,
                "type": f.type,
                "status": "confirmed-by-geometry" if confirmed else "UNVERIFIED-by-render",
                "through": char["through"],
                "depth_mm": char["depth_mm"],
                "diameter_mm": dia,
                "unverified": char["unverified"],
                **({"diameters_mm": char["diameters_mm"]} if "diameters_mm" in char else {}),
            }
        )

    # Section-render recommendations: link UNVERIFIED-by-render occluded cuts to the
    # capture_views(section=) call that would actually reveal them. WHERE to section
    # is known only from the spec's internal-feature axes/positions; deduped.
    # Advisory — suggested calls, not auto-run (occluded readout never flips `ok`).
    recommended_section_views: list[dict] = []
    n_unverified = sum(
        1 for o in occluded_features if o["status"] == "UNVERIFIED-by-render"
    )
    if n_unverified:
        seen_secs: set = set()
        if spec is not None:
            for ifeat in spec.internal_features:
                if ifeat.status == "missing":
                    continue
                sec = section_view_for_axis(ifeat.axis, ifeat.position_mm)
                if sec is None:
                    continue
                key = (sec["plane"], round(sec["offset_mm"], 3))
                if key in seen_secs:
                    continue
                seen_secs.add(key)
                recommended_section_views.append(
                    {"for_type": ifeat.type, "call": "capture_views", "section": sec}
                )
        recommended_section_views.append(
            {
                "note": (
                    f"{n_unverified} occluded cut(s) are UNVERIFIED-by-render. Run "
                    "capture_views(section={plane, offset_mm}) through each cut to see "
                    "its interior, or read list_faces (cylindrical radius + Z-band). "
                    "An iso/ortho view cannot confirm an internal cut."
                )
            }
        )

    screenshot_paths: list[str] = []
    if capture_view_names:
        screenshot_paths = _capture_report_views(capture_view_names)

    checks = {
        name: c
        for name, c in (
            ("size", bbox_check), ("mass", mass_check),
            ("feature count", feature_count_check), ("internal features", internal_features_check),
        )
        if c is not None
    }
    failed = [name for name, c in checks.items() if not c.get("pass", c.get("ok", False))]
    # No expectation given means nothing was compared: that is not a pass.
    ok = not failed if checks else None
    report_id = _next_prefixed_id("build_report", _BUILD_REPORT_REGISTRY)
    report = {
        "build_report_id": report_id,
        "drawing_spec_id": drawing_spec_id,
        "ok": ok,
        "verdict": _report_verdict(ok),
        "message": (
            None if ok
            else "Failed: " + ", ".join(failed) + "." if ok is False
            else _NOT_CHECKED_MESSAGE if expected_volume_mm3 is None
            else _VOLUME_ONLY_MESSAGE
        ),
        "source": spec.source.__dict__ if spec else None,
        "interpretation": spec.interpretation if spec else "",
        "expected_size_mm": expected_size_mm,
        "bbox": bbox,
        "bbox_check": bbox_check,
        "volume_check": volume_check,
        "mass_properties": mass_props,
        "mass_check": mass_check,
        "feature_count": len(part.features),
        "solid_bodies": len(part.bodies),
        "feature_count_check": feature_count_check,
        "internal_features_check": internal_features_check,
        # Not only on parts with a cut feature: holes also come from a base sketch,
        # a sheet-metal outline or an imported body.
        "bores": bores,
        "occluded_features": occluded_features,
        "recommended_section_views": recommended_section_views,
        "screenshot_paths": screenshot_paths,
        "notes": notes or "",
        "density_warning": density_warning,
        "caveats": _REPORT_CAVEATS
        + (
            [_interrupted_bores_note(split_bores)] if split_bores else []
        ),
    }
    # Same serialization hygiene as the simple read tools — the report embeds
    # raw client.* reads (mass props, bores) that otherwise ship float noise
    # like -4.17e-17 center-of-mass components.
    report = _compact_floats(report)
    _BUILD_REPORT_REGISTRY.append(report)
    if compact:
        # Keep the inventory/caveats whenever they can mean something: any cut
        # (occluded interiors), recorded internals, a failed check, or a mass
        # read that errored.
        keep_inventory = (
            any(f.type in _CUT_BUILT_TYPES for f in part.features)
            or (spec is not None and bool(spec.internal_features))
            or ok is False
            or (isinstance(mass_props, dict) and "error" in mass_props)
        )
        report = _compact_build_report(report, keep_inventory)
    # Renders ship INLINE (like capture_views) so the verdict + the pixels
    # arrive in ONE result — no follow-up Read of each screenshot path. Only
    # files that exist: a missing render must not crash the whole report.
    images = [Image(path=p) for p in screenshot_paths if Path(p).is_file()]
    if images:
        return [report] + images
    return report


# --- PDM-lite: local part-knowledge index -----------------------------------


@mcp.tool()
def build_part_index(folder: str, rebuild: bool = False, max_parts: int = 500) -> dict:
    """Index a folder of SolidWorks parts into a LOCAL catalog (PDM-lite).

    Opens each .SLDPRT SERIALLY (read-only), reads name/bbox/mass/bore
    inventory, closes it, and stores everything in `solidworks_harness_index.sqlite`
    INSIDE the folder — a 100% local catalog (no telemetry). Incremental: unchanged files (mtime+size) are
    skipped; rebuild=True rereads everything. Run with SolidWorks idle: it
    opens and closes documents.

    Args:
        folder: root folder (recursive search; ignores ~$ temp files).
        rebuild: True also rereads unmodified files.
        max_parts: max files per run.

    Returns: {indexed, skipped_unchanged, removed_stale, failed[], parts,
    bores, db_path, truncated_at_max_parts}.
    """
    return index_folder(client, folder, rebuild=rebuild, max_parts=max_parts)


@mcp.tool()
def query_part_library(
    folder: str,
    text: str | None = None,
    bore_diameter_mm: float | None = None,
    diameter_tol_mm: float = 0.5,
    min_mass_g: float | None = None,
    max_mass_g: float | None = None,
    fits_envelope_mm: list[float] | None = None,
    limit: int = 10,
) -> dict:
    """Search the local catalog for similar parts: 'have we made this before?'.

    Combinable filters (AND): free text (tokenized, accent-insensitive; matches
    file name, part name and notes), a required bore Ø ± tolerance, a mass
    window, and an [x,y,z] mm envelope the part must fit in (any orientation).
    Read-only over the index; run build_part_index on that folder first.

    Args:
        folder: an already-indexed folder.
        text: e.g. 'bearing housing'.
        bore_diameter_mm: the part must have a bore of this Ø.
        diameter_tol_mm: Ø tolerance.
        min_mass_g / max_mass_g: mass window.
        fits_envelope_mm: [x, y, z] of the available stock.
        limit: max results.

    Returns: {count, results: [{filename, path, part_name, bbox_size_mm,
    mass_g, feature_count, cut_count, bores, notes, indexed_at}]}.
    """
    db_path = index_path(Path(folder))
    if not db_path.is_file():
        raise SolidWorksError(
            f"No index found in {folder!r}. Run build_part_index first."
        )
    results = PartIndex(db_path).query(
        text=text,
        bore_diameter_mm=bore_diameter_mm,
        diameter_tol_mm=diameter_tol_mm,
        min_mass_g=min_mass_g,
        max_mass_g=max_mass_g,
        fits_envelope_mm=fits_envelope_mm,
        limit=limit,
    )
    return _compact_floats({"count": len(results), "results": results})


# --- response helpers ---


def _mate_to_dict(mate) -> dict:
    return {
        "name": mate.name,
        "type": mate.type,
        "components": list(mate.components),
        "distance_mm": mate.distance_mm,
        "angle_deg": mate.angle_deg,
        "suppressed": mate.suppressed,
    }


def _global_variable_to_dict(gv) -> dict:
    return {
        "name": gv.name,
        "value": gv.value,
        "units": gv.units,
        "equation": gv.equation,
        "index": gv.index,
    }


# --- module-load wiring: keep `__doc__` and MCP `instructions` in sync with
# the live registry. Runs once at import time, AFTER every `@mcp.tool()`
# decorator has registered.
_CATALOG = _generate_catalog()
try:
    mcp._mcp_server.instructions = _format_instructions(_CATALOG)
except AttributeError:
    # FastMCP refactored the private path. Skip — server still runs.
    pass
__doc__ = _format_module_doc(_CATALOG)


def main() -> None:
    mcp.run()


def main_legacy() -> None:
    """The ``mcp_cad`` command, kept so existing client configurations start."""
    print(
        "solidworks-harness: the `mcp_cad` command is deprecated; use `solidworks-harness`.",
        file=sys.stderr,
    )
    main()


if __name__ == "__main__":
    main()
