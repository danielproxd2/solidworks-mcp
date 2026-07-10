"""MCP server entry point.

Exposes the `SolidWorksClient` Protocol surface as MCP tools. The active client is
either `WinComSolidWorksClient` (default — drives a running SolidWorks via COM) or
`MockSolidWorksClient` (set `MCP_CAD_USE_MOCK=1` for non-Windows dev).

The live tool catalog (40+ tools, grouped by capability) is generated at module
load from the FastMCP registry — see `_generate_catalog()` and the
`list_capabilities` MCP tool. Module `__doc__` and the MCP `instructions`
preamble are populated at import time so they never go stale.
"""

import contextlib
import functools
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP, Image

from mcp_cad.assembly_ir import (
    AssemblyPlan,
    MATE_STEP_TOOLS,
    substitute_placeholders,
)
from mcp_cad.batch_ir import (
    SOURCE_MUTATING_VERBS,
    BatchJobPlan,
)
from mcp_cad.macro_ir import MacroJobPlan
from mcp_cad.drawing_ir import (
    DrawingSpec,
    compile_feature_plan,
    expected_size_from_spec,
    reconcile_internal_features,
)
from mcp_cad.verification import (
    _CUT_BUILT_TYPES,
    _looks_like_section_view,
    characterize_built_feature,
    compare_scalar,
    cylindrical_face_diameters,
    enumerate_bores,
    has_unresolved_placeholder,
    section_view_for_axis,
)
from mcp_cad.dsl import DslError, compile_dsl
from mcp_cad.part_index import INDEX_FILENAME, PartIndex, index_folder, iter_doc_files
from mcp_cad import catalog
from mcp_cad.solidworks import (
    MockSolidWorksClient,
    SolidWorksError,
    WinComSolidWorksClient,
    _bilingual,
    _coerce_batch_ops,
    resolve_edge_selector,
    resolve_face_selector,
    _HOLE_WIZARD_SIZES_COUNTERBORE,
    _HOLE_WIZARD_SIZES_TAP,
    _ISO_HOLE_BORE_MM,
    _downscale_png_inplace,
    _resolve_views,
    _view_max_px,
)


_CATALOG_HEADER_ES = (
    "MCP_CAD: copiloto AI residente en SolidWorks para PYMEs autopartistas "
    "mexicanas. Las herramientas exponen operaciones determinísticas — "
    "extrudir, mate, configurar, croquizar — y el agente decide cuál llamar. "
    "La superficie es intencionalmente acotada: NO inventa geometría "
    "arbitraria; solo orquesta las herramientas listadas. Cada cambio del "
    "modelo requiere aprobación humana antes de aplicarse."
)

_CATALOG_HEADER_EN = (
    "MCP_CAD: SolidWorks-resident AI copilot for Mexican autoparts PYMEs. "
    "Tools expose deterministic operations — extrude, mate, configure, sketch "
    "— and the agent decides which to call. The surface is deliberately "
    "constrained: it does NOT invent arbitrary geometry, only orchestrates "
    "the listed tools. Every model change requires human approval before "
    "being applied."
)


mcp = FastMCP("MCP_CAD")
if os.environ.get("MCP_CAD_USE_MOCK") == "1":
    _real_client = MockSolidWorksClient()
elif os.environ.get("MCP_CAD_USE_ADDIN") == "1":
    # In-process C# add-in backend: routes ported Protocol methods over a local
    # named pipe to the add-in (in-process, early-bound), falling back to the
    # out-of-process COM driver for everything not yet ported. Imported lazily so
    # the dependency (and its pywin32 pipe use) only loads when selected.
    from mcp_cad.addin_client import PipeAddinSolidWorksClient

    _real_client = PipeAddinSolidWorksClient()
else:
    _real_client = WinComSolidWorksClient()


client = _real_client


def _feature_to_dict(feature) -> dict:
    return {
        "name": feature.name,
        "type": feature.type,
        "dimensions": feature.dimensions,
    }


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
    names ("Alzado"/"Planta") and custom reference planes ("Plano1@Pieza1") pass
    through; the actual plane resolution happens in create_sketch at the COM
    boundary. The guard only catches the empty/None/non-string footgun before any
    state change."""
    if not isinstance(plane, str) or not plane.strip():
        raise ValueError(f"plane must be a non-empty string; got {plane!r}")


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
    MCP_CAD_RECEIPT=0 disables).

    The receipt is ``feature_count`` read from LIVE state AFTER the mutation —
    an independent read a fabricated "success" string cannot keep consistent
    across a sequence (see CLAUDE.md "Phantom tool output"). It replaces the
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
    if os.environ.get("MCP_CAD_RECEIPT", "1") == "0":
        return result
    try:
        part = client.get_active_part_info()
        return {**result, "receipt": {"feature_count": len(part.features)}}
    except Exception:  # noqa: BLE001 — receipt is best-effort, never load-bearing
        return result


def _with_receipt(fn):
    """Wrap a part-geometry mutator so its dict result carries the post-state
    receipt (default ON; MCP_CAD_RECEIPT=0 disables). Placed UNDER @mcp.tool()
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
    edge_indices addressing, which all backends implement.)"""
    edges = client.list_edges()
    matched = resolve_edge_selector(edges, selector)
    if not matched:
        raise SolidWorksError(_bilingual(
            "El selector no coincidió con ninguna arista. Revisa geom/eje/radio o "
            "usa list_edges para inspeccionar las aristas disponibles.",
            "The selector matched no edges. Check geom/axis/radius, or use "
            "list_edges to inspect the available edges."))
    edge_indices = [
        {"body_name": m.get("body_name"), "index": m.get("index")} for m in matched
    ]
    report = {
        "n": len(matched),
        "sample_points_mm": [_selector_rep_point(m) for m in matched[:5]],
    }
    return edge_indices, report


def _selector_rep_point(edge: dict):
    return edge.get("midpoint_mm") or edge.get("center_mm")


def _cheap_build_summary() -> dict | None:
    """Cheap post-build envelope — feature count + bbox size, NO render. The
    deferred-verification cadence (CLAUDE.md): trust this between features and
    render (capture_views) only at checkpoints / the end. Best-effort: returns
    None if nothing's readable yet (e.g. a sketch-only batch, no solid body)."""
    out: dict = {}
    try:
        out["feature_count"] = len(client.get_active_part_info().features)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["bbox_size_mm"] = client.get_bounding_box().get("size_mm")
    except Exception:  # noqa: BLE001
        pass
    return out or None


def _resolve_face_selector_centroids(selector: dict) -> tuple[list[dict], list, dict]:
    """Resolve a declarative FACE selector to concrete centroids by reading the
    live geometry via list_faces() + the shared pure resolver. Just-in-time and
    locale-free. Returns (matched_faces, centroids, match_report). Raises if the
    selector is malformed or matches nothing."""
    faces = client.list_faces()
    matched = resolve_face_selector(faces, selector)
    if not matched:
        raise SolidWorksError(_bilingual(
            "El selector de cara no coincidió con ninguna cara. Revisa geom/normal_axis/eje/área, "
            "o usa list_faces para inspeccionar.",
            "The face selector matched no faces. Check geom/normal_axis/axis/area, or use "
            "list_faces to inspect."))
    centroids = [m.get("centroid_mm") for m in matched]
    report = {"n": len(matched), "sample_points_mm": centroids[:5]}
    return matched, centroids, report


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
        feature_name: Exact name of the feature, e.g. "Boss-Extrude1" — or a
            mate name ("Distance1") when an ensamble is active.
        dimension_name: Exact name of the dimension within the feature, e.g. "D1".
        new_value_mm: New value in millimeters (degrees for angle dims,
            including angle mates).

    Returns the updated feature state.
    """
    feature = client.modify_dimension(feature_name, dimension_name, new_value_mm)
    return _feature_to_dict(feature)


@mcp.tool()
def list_dimensions() -> dict:
    """Descubre qué dimensión mover — lista TODAS las cotas del documento activo.

    El paso de descubrimiento para edición conversacional ("hazlo 5mm más
    largo", "cambia el barreno a Ø8"): enumera cada dimensión alcanzable —
    de operaciones Y de croquis — con su path exacto ("D1@Saliente-Extruir1"),
    valor actual y unidades. Para mapear lenguaje a la cota correcta, cruza el
    VALOR hablado con los valores listados (el largo de 80 → la cota que vale
    80); en empate, desambigua por owner_type o pregunta. Luego pasa
    owner/name verbatim a modify_dimension. Read-only.

    Returns: {count, dimensions: [{path, owner, owner_type, name, value,
    units("mm"|"deg")}]}. Con un ensamble activo lista las cotas de mates
    (D1 de distance/angle; owner_type "mate_distance"/"mate_angle") — las
    cotas internas de componentes requieren abrir la pieza. Caveat (COM):
    cotas renombradas fuera de D1..Dn no aparecen; una cota angular de
    croquis se reporta como longitud en mm.
    """
    dims = client.list_dimensions()
    return _compact_floats({"count": len(dims), "dimensions": dims})


# --- Lote 1: assemblies + configurations ---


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

    IMPORTANT (mate-or-incomplete): insert_component alone does NOT
    finish the job. The FIRST component in an assembly is auto-fixed,
    but every subsequent component needs ≥1 mate (concentric /
    coincident / distance, or the composites stack_components /
    add_mate_by_face_position) before the assembly is valid. An
    assembly with floating components is wrong even if the iso view
    looks placed correctly. If you can't identify mating entities at
    insert time, call get_active_assembly_info first or ASK the user
    — don't push a floating component. See ASSEMBLY_DESIGN.md for the
    full SKELETON → MATE PLAN → INSERT+MATE → VERIFY loop.

    Args:
        file_path: Absolute path to the .sldprt or .sldasm to insert.
        x_mm, y_mm, z_mm: Insertion point in mm (assembly frame).
        config_name: Specific source-document configuration to use; empty string
            uses the source's currently-active configuration.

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
    """Mover componente — set a component's pose (drag-equivalent).

    Sets the component's assembly-frame position (and optionally its 3x3
    rotation, row-major) via IComponent2.Transform2, then rebuilds. Use it to
    stage a component at its EXACT pose before creating mates — angle and
    distance mates have two solutions each and capture the branch nearest the
    creation-time pose, so posing first then mating (see place_and_mate)
    eliminates the mirror-flip failure mode.

    Args:
        component_name: Instance name from get_active_assembly_info.
        origin_mm: [x, y, z] target position of the part origin (mm).
        rotation_rows: Optional 9 row-major 3x3 rotation entries; None keeps
            the current rotation.

    Returns requested vs post-rebuild pose plus `moved` (False = the pose
    did NOT hold: the component is fixed or fully mate-driven — report it,
    don't assume).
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
    """Posicionar y matear — pose a component exactly, THEN create its mates.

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
    moved = client.move_component(component_name, origin_mm, rotation_rows)
    created: list[dict] = []
    for spec in mates or []:
        mate_type = (spec.get("type") or "").lower()
        e1 = spec.get("entity1_id")
        e2 = spec.get("entity2_id")
        comp2 = spec.get("component2_name") or component_name
        align = spec.get("align", "ALIGNED")
        if mate_type == "coincident":
            mate = client.add_coincident_mate(component_name, e1, comp2, e2, align)
        elif mate_type == "concentric":
            mate = client.add_concentric_mate(component_name, e1, comp2, e2, align)
        elif mate_type == "distance":
            mate = client.add_distance_mate(
                component_name, e1, comp2, e2, float(spec["distance_mm"]), align
            )
        elif mate_type == "angle":
            mate = client.add_angle_mate(
                component_name, e1, comp2, e2, float(spec["angle_deg"]), align
            )
        else:
            raise ValueError(
                "mate type must be coincident/concentric/distance/angle; "
                f"got {spec.get('type')!r}"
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
            "pose_held=False: un mate movió el componente fuera de la pose "
            "objetivo (rama incorrecta o conflicto) — revisa antes de seguir. "
            "[en: a mate pulled the component off the target pose — "
            "wrong branch or conflict; fix before continuing.]"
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
    """Mate concéntrico — alinea ejes de dos entidades cilíndricas/cónicas.

    Uso típico autopartes: alineación de ejes de barrenos (perno + bocina,
    bocina + flecha, dos cojinetes en una caja). [en: Add a concentric mate
    between two cylindrical / conical entities — typical autoparts use is
    aligning bolt+sleeve, sleeve+shaft, or two bearings in a housing.]

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info (e.g. "bracket_L-1").
        entity1_id, entity2_id: SW entity name strings, e.g. "Face@bracket_L-1@assy"
            (locale-sensitive — copy verbatim from the assembly info response).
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
    """Mate coincidente — empareja dos entidades planas (caras o planos).

    Uso típico autopartes: cara-contra-cara entre brida y placa, plano base
    de un sub-ensamble contra el plano de montaje del ensamble principal.
    Mismo formato de argumentos que add_concentric_mate.
    [en: Add a coincident mate between two planar entities. Typical use:
    flange-to-plate face contact, sub-assembly base plane against the
    parent assembly's mounting plane. Same argument shape as
    add_concentric_mate.]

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
    """Mate de distancia — fuerza un offset fijo entre dos entidades.

    Uso típico autopartes: separación entre placas paralelas, espacio
    entre dos cojinetes en una flecha, gap controlado entre componentes.
    [en: Add a distance mate (fixed offset) between two entities. Typical
    use: parallel plate separation, bearing-to-bearing distance on a
    shaft, controlled gap between components.]

    Args:
        distance_mm: The fixed distance to enforce, in millimeters.
        Other args: same as add_concentric_mate.

    Returns the created mate's metadata.

    Related: add_mate_by_face_position (no-entity-name convenience),
    stack_components (3 mates in one call for fully-constrained pair).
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
    """Chaflán de croquis — corta una esquina del croquis con un chamfer
    a 45° (distancia igual en ambos lados). Reemplaza el vértice donde
    dos líneas se encuentran con una tercera línea inclinada.

    Uso típico CSWA Tool Block: las esquinas del outline llevan chamfers
    como "5×45°" (= distance_mm=5). Es más limpio que dibujar la línea
    inclinada a mano.

    [en: Sketch chamfer — cuts a sketch corner with a 45° equal-distance
    chamfer. Replaces the vertex where two sketch lines meet with a third
    inclined line. Typical for the CSWA Tool Block outline.]

    Args:
        line1_x_mm, line1_y_mm: A point that lies ON the first line.
            Typically near the corner — SW picks the closest segment.
        line2_x_mm, line2_y_mm: A point that lies ON the second line.
        distance_mm: The chamfer distance from the corner along EACH
            line. A 45° chamfer with distance_mm=14 means each adjacent
            line is shortened by 14 mm and the corner is connected by a
            new line at 45°.
        z_mm: Z-coordinate of the points (default 0 — front-plane sketches).

    Returns the chamfer's metadata.

    Requires the sketch to be in EDIT mode (just like add_sketch_dimension).
    The two selected lines must be ADJACENT (share an endpoint), else SW
    rejects the chamfer.

    Gotcha: in this binding `ISketchManager.CreateChamfer` is not
    universally reachable. If it fails, the recommended workaround is to
    draw the chamfer manually using two `create_line` calls.

    Related: chamfer (3D edge chamfer, not sketch corner).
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
    """Redondeo de croquis — redondea una esquina del croquis con un arco
    tangente de radio dado entre dos líneas adyacentes. Reemplaza el vértice
    donde dos líneas se encuentran con un arco.

    Uso típico CSWA Tool Block: las esquinas internas llevan redondeos "R3"
    (= radius_mm=3). Más limpio y exacto que dibujar el arco a mano con
    create_arc.

    [en: Sketch fillet — rounds a sketch corner with a tangent arc of the
    given radius between two adjacent sketch lines. Typical for the CSWA
    Tool Block rounded corners.]

    Args:
        line1_x_mm, line1_y_mm: A point that lies ON the first line
            (near the corner — SW picks the closest segment).
        line2_x_mm, line2_y_mm: A point that lies ON the second line.
        radius_mm: The fillet radius, in mm.
        z_mm: Z-coordinate of the points (default 0 — front-plane sketches).

    Returns the fillet's metadata.

    Requires the sketch to be in EDIT mode. The two selected lines must be
    ADJACENT (share an endpoint), else SW rejects the fillet.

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
    """Cota de croquis — agrega una dimensión gobernante (driving dimension)
    a la entidad de croquis que pasa por el punto (x, y, z) dado. La cota
    queda nombrada automáticamente "D1@Croquis1", "D2@Croquis1", etc.

    Uso típico CSWA: tras dibujar el outline del Tool Block con
    create_line/create_arc, agregar cotas a los segmentos clave (A=largo
    total, B=alto total) para luego ligarlas a variables globales y
    parametrizar el diseño.

    [en: Sketch dimension — add a driving dimension to the sketch entity
    that lies at the given point. Auto-named "D1@<sketchname>", "D2@...",
    etc. Used to make a sketch parametric so its dimensions can be modified
    in-place (vía modify_dimension) or linked to a global variable.]

    Args:
        entity_x_mm, entity_y_mm, entity_z_mm: A point in the part frame
            (mm) that lies ON the sketch entity to dimension (e.g., the
            midpoint of a sketch line, or a point on a sketch circle's
            perimeter). SW selects the closest sketch segment to this
            point.
        value_mm: The desired dimension value, in millimeters. SW first
            creates the dim with the entity's current geometric value,
            then this tool overrides it to value_mm (forcing the geometry
            to update).
        text_offset_x_mm, text_offset_y_mm: Where to place the dim text,
            as an offset from the entity point in mm. Cosmetic only;
            defaults to (20, 10) for legible callouts.

    Returns: the dim's full name (e.g., "D1@Croquis1"), suitable for use
    with `modify_dimension(sketch_name, "D1", new_value_mm)` or for
    binding to a global variable via an equation.

    Requires the sketch to be in EDIT MODE — call right after
    create_sketch / create_sketch_on_face and BEFORE the sketch is
    closed by extrude_sketch / extrude_cut.

    Gotcha: SW infers the dim TYPE from what was selected (line→length,
    circle→diameter, two lines→angle). If you pass a point that lies on
    a circle's perimeter, you get a diameter dim. To force a specific
    type, ensure your entity_point is clearly inside one entity.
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
    """Relación de croquis — agrega una restricción geométrica (horizontal,
    vertical, coincident, tangent, equal, fix) a uno o dos segmentos del
    croquis activo. ESTA es la pieza que faltaba para que un croquis quede
    TOTALMENTE DEFINIDO y no "nade" 1-2 mm cuando SolidWorks resuelve sus
    relaciones automáticas.

    Uso típico CSWA: tras dibujar el outline con create_line/create_arc, fija
    las aristas planas con 'horizontal'/'vertical' y combínalas con
    add_sketch_dimension (cotas gobernantes) hasta que el croquis se vuelva
    negro (totalmente definido). Así A/B/C quedan paramétricas y un cambio es
    una sola llamada a modify_dimension — sin reconstruir desde cero.

    [en: Sketch relation — add a geometric constraint (horizontal/vertical/
    coincident/tangent/equal/fix) to one or two segments of the active
    sketch. This is what makes a sketch FULLY DEFINED so it stops drifting
    1-2 mm under SW's auto-relations.]

    Args:
        relation: one of "horizontal", "vertical", "coincident", "tangent",
            "equal", "fix". horizontal/vertical/fix take 1 point; coincident/
            tangent/equal take 2.
        entity_points_mm: list of [x, y] (or [x, y, z]) points in mm, each
            lying ON a target sketch segment (the closest segment is picked).

    Returns {relation, constraint, sketch_name, points}.

    Requires the sketch in EDIT mode (call after the geometry, before
    extrude_sketch closes it). No rebuild — locked in on the next exit.

    Related: add_sketch_dimension (driving cotas); add_sketch_fillet /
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
    """Agregar variable global (ecuación) — declara un parámetro nombrado
    como "A", "B", "C" que las dimensiones de croquis y de feature pueden
    referenciar mediante una ecuación. Requisito habitual para piezas
    paramétricas como el CSWA Tool Block donde A, B, C deben modificarse
    entre pasos sin reconstruir.

    [en: Add a global variable (equation) — declare a named parameter
    like "A", "B", "C" that sketch and feature dimensions can reference
    via an equation. Standard requirement for parametric parts like the
    CSWA Tool Block where A, B, C must change across steps without
    rebuilding.]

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

    Binding a dim to this variable: after creating the global, ADD ANOTHER
    EQUATION whose LHS is the dim name and whose RHS is the variable:
        add_global_variable("D1@Croquis1", '"A"', units="raw")
    (Pass an expression string; the equation manager accepts dim-paths on
    the LHS in addition to variable names.)

    To change the value later, use `set_global_variable`. Do NOT call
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
    """Modificar una variable global existente — actualiza el valor de A,
    B, C después de haberla creado. Todas las dimensiones ligadas (vía
    ecuación) se reconstruyen automáticamente.

    Uso típico CSWA: tras construir el Tool Block con A=10, B=20, C=30,
    cambia a A=12, B=22, C=32 antes de leer la masa nueva.

    [en: Modify an existing global variable — updates the value of A,
    B, C after creation. All dimensions bound to it (via equation)
    rebuild automatically.]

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
    """Mate de ángulo — fuerza un ángulo fijo entre dos entidades.

    Uso típico autopartes: articulaciones de eslabón (cadena, bisagra),
    posiciones angulares de palancas y brazos, configuraciones rotadas
    de subconjuntos. Las dos entidades deben ser PLANARES (caras planas
    o planos de referencia) o EJES — no se puede aplicar un mate de
    ángulo entre dos caras cilíndricas concéntricas.
    [en: Add an angle mate (fixed angular offset) between two entities.
    Typical use: chain-link articulation, hinge angles, lever/arm
    rotational positions, rotated subassembly configs. Both entities
    must be PLANAR (planar faces or reference planes) or AXES — angle
    mates cannot be applied between two concentric cylindrical faces.]

    Args:
        angle_deg: The fixed angle to enforce, in degrees. Positive
            rotates per SW's right-hand-rule about the inferred axis.
        Other args: same as add_concentric_mate.

    Returns the created mate's metadata (including `angle_deg`).

    Gotcha: if both selected entities are coplanar, SW's solver may
    reject the mate (over-defined). Choose entities that share a
    rotation axis but aren't already parallel at angle 0°.

    Related: add_mate_by_face_position (no-entity-name convenience for
    coincident/distance only — angle mates still need entity strings).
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
    """Cambiar el estado de carga de un componente en el ensamble activo.

    Uso típico autopartes: suprimir/resolver componentes para crear
    variantes de configuración (con/sin opcionales), o aligerar grandes
    ensambles con cientos de tornillería usando estado "lightweight".
    [en: Set a component's load state in the active assembly. Typical use:
    suppress/resolve to build configuration variants, or use 'lightweight'
    on big assemblies with hundreds of fasteners.]

    Args:
        component_name: SW component instance name from get_active_assembly_info.
        state: One of "suppressed" (hidden, excluded from BOM, not loaded),
               "resolved" (fully loaded, default), or "lightweight" (graphics
               only — saves memory in large assemblies, common in autoparts
               sub-assemblies with 100+ fasteners).
        config_scope: "this" (active config only — fast),
                      "all" (apply to every configuration in the document),
                      "specific" (apply to configs listed in config_names).
        config_names: List of configuration names; required when config_scope="specific".
            Example: ["Sport", "Premium"] to suppress in those trim variants only.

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
    """Cambiar el estado de varios componentes en una sola llamada.

    Uso típico autopartes: preparación de variantes BOM ("suprime los 8
    tornillos que el Base trim no incluye"). Más eficiente que un bucle
    sobre `set_component_suppression` — cuando config_scope es "all" o
    "specific", la implementación cambia de configuración una sola vez
    por config y aplica todos los componentes en ese contexto.
    [en: Apply the same suppression state to multiple components in one
    call. Typical use: trim-variant BOM prep — suppress N fasteners
    a Base trim doesn't include. Faster than looping
    set_component_suppression: switches config once per config_scope
    target instead of once per (component × config) pair.]

    Args:
        component_names: List of SW component instance names from
            get_active_assembly_info. Must not be empty. All names are
            validated up-front; if any are missing the call raises before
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
    """Suprimir o resolver un mate por nombre.

    Casos de uso: desactivar un mate de rama incorrecta antes de recrearlo
    con place_and_mate (la receta pose→mate), y limpiar tras supresión de
    componentes. Nota (verificado en vivo 2026-06): en esta versión de SW,
    suprimir un componente NO marcó sus mates como suprimidos en la
    enumeración — el snapshot-diff de abajo es barato y cubre versiones
    donde sí cascada.
    [en: Suppress or resume a mate by name. Uses: park a wrong-branch mate
    before recreating it via place_and_mate, and post-component-suppression
    cleanup. Live note: on this SW version component suppression did NOT
    flip its mates' suppressed flags; the snapshot-diff below is cheap and
    covers versions where the cascade does happen.]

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
            e.g. "Coincidente7".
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
    """Crea un mate entre dos componentes usando posiciones de cara.

    Conveniencia: en lugar de copiar nombres de entidades sensibles a
    locale ("Cara<1>@bracket-1@assy"), nombras la cara por su posición
    relativa en el componente — "top"/"bottom"/"left"/"right"/"front"/
    "back". El tool resuelve la cara cuyo normal apunta en el eje pedido.
    [en: Mate two components by face position — convenience wrapper
    avoiding locale-sensitive face-index or entity-name handling.
    Resolves position keywords to the matching face on each component.]

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info, e.g. "Pieza1-5" / "Pieza1-6".
        face1_position, face2_position: One of "top", "bottom", "left",
            "right", "front", "back". Interpreted in each component's local
            coordinate frame:
              - top    = +Y (highest Y face)
              - bottom = -Y (lowest Y face)
              - right  = +X       left  = -X
              - back   = +Z       front = -Z (the original sketch face for
                an extrusion in +Z direction).
            For Pieza-style box parts inserted at default orientation this
            matches viewport intuition.
        mate_type: "coincident" (parts touch face-to-face) or "distance"
            (parts maintain a fixed offset).
        distance_mm: Required for "distance" mates; ignored for "coincident".
        align: "ALIGNED" (face normals same direction — parts overlap) or
            "ANTIALIGNED" (face normals opposite — parts touch). Default
            "ANTIALIGNED" because that's the typical stacking intent.

    Example — stack Pieza1-6 on top of Pieza1-5:
        add_mate_by_face_position(
            "Pieza1-5", "top",
            "Pieza1-6", "bottom",
            mate_type="coincident",
        )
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
    """Apila dos componentes con restricción completa (3 mates en una llamada).

    Un solo mate cara-contra-cara solo bloquea UN eje — los componentes
    quedan libres en los otros dos. Esta herramienta hace tres mates en
    una sola llamada: las dos caras nombradas se tocan Y los componentes
    comparten posición en los otros dos ejes. Uso típico: apilar piezas
    para fixture de ensamble, montar bocina sobre placa, alinear placas
    paralelas.
    [en: Fully constrain two components in a stacked arrangement (3 mates
    in one call). A single face mate locks only ONE axis — this tool
    creates three so the components are fully positioned: the named
    faces touch AND positions match on the other two axes.]

    Args:
        component1_name, component2_name: SW component instance names from
            get_active_assembly_info.
        face1_position, face2_position: One of "top", "bottom", "left",
            "right", "front", "back". MUST be on opposite ends of the same
            axis (e.g., "top" + "bottom", "left" + "right", "front" + "back").
            Same-direction pairs or different-axis pairs raise ValueError.

    Example — stack Pieza1-A on top of Pieza1-B (A's bottom touches B's top,
    same X and Z position):
        stack_components("Pieza1-A", "bottom", "Pieza1-B", "top")

    Returns:
        Dict with `mates` list of three Mate dicts in creation order:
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
    """Crear una configuración nueva en la pieza o ensamble activo.

    Una configuración es metadata: comparte la geometría base pero permite
    variar supresiones de componentes/features y valores de dimensiones.
    Es la vía v1 para variantes (trim, tamaño, opcionales) sin duplicar
    archivos.
    [en: Create a new configuration on the active part or assembly. A
    configuration is metadata: shares base geometry but lets you vary
    component/feature suppressions and dimension values — the v1 path
    for variants without duplicating files.]

    Args:
        name: New configuration name (must be unique; idempotent if it exists).
        parent: Optional parent configuration name (for derived configs).
        description: Optional description for the configuration.

    Returns the configuration name.

    Gotcha (verificado en vivo): crear la configuración la ACTIVA — la
    config activa ya no es la anterior. Lee active_config antes de confiar
    en operaciones "scoped" subsecuentes, y reactiva la config original si
    no querías cambiarte.

    Related: build_variant_family (one call to create N configurations
    that vary suppressions and dimensions — use this when the user asks
    for "small/medium/large" or "M6/M8/M10" trim variants instead of N
    separate create_configuration calls).
    """
    created = client.create_configuration(name, parent, description)
    return {"name": created}


@mcp.tool()
def activate_configuration(name: str) -> dict:
    """Activar otra configuración del documento activo.

    El cambio dispara un rebuild: las supresiones y dimensiones definidas
    para la configuración objetivo se aplican. Útil para verificar que
    una variante construida con build_variant_family se ve correcta antes
    de guardar.
    [en: Switch the active document to a different configuration. The
    switch triggers a rebuild — suppressions and dimension values defined
    for the target config take effect. Useful to verify a variant built
    with build_variant_family looks right before saving.]

    Args:
        name: Name of the configuration to activate.

    Returns the previously-active configuration name.
    """
    previous = client.activate_configuration(name)
    return {"name": name, "previous_active": previous}


@mcp.tool()
def delete_configuration(name: str) -> dict:
    """Eliminar una configuración del documento activo.

    Es la ÚNICA herramienta de eliminación en el v1 MCP — borrar componentes
    o features no está expuesto. La supresión cubre la mayoría de los
    casos legítimos de "haz que esto desaparezca" reversiblemente.
    Configuration deletion es la excepción porque las configuraciones son
    pura metadata: borrar no cascada a geometría rota.
    [en: Delete a configuration from the active document. This is the
    ONLY deletion tool in the v1 MCP — component and feature deletion
    are intentionally not exposed; suppression covers most reversible
    "make this go away" needs. Configurations are the carveout because
    they're pure metadata — deletion can't cascade into broken geometry.]

    Validates up-front that:
        - The configuration exists.
        - It is NOT the active configuration (SW would refuse; activate a
          different one first via activate_configuration).
        - It is NOT the only configuration in the document.

    Use case: cleanup of obsolete trim variants after an ECN deprecates them,
    or removing test/scratch configurations from an iteration cycle.

    Args:
        name: The configuration to delete.

    Returns the deleted configuration name on success.
    """
    deleted = client.delete_configuration(name)
    return {"deleted": deleted}


@mcp.tool()
def save_active_document() -> dict:
    """Guardar el documento activo de SolidWorks (pieza, ensamble o dibujo).

    Guarda en silencio (sin abrir cuadros de diálogo). Equivalente a
    Ctrl+S en SW. Solo funciona si el documento ya tiene un nombre de
    archivo asignado — para guardar una pieza recién creada usa save_as.
    [en: Save the currently active document silently (no UI dialogs).
    Equivalent to Ctrl+S. Only works if the document already has a
    filename — for a fresh, never-saved document use save_as.]

    Returns a dict with:
      - name: document title
      - path: filesystem path of the saved document
      - saved: True if save succeeded
      - errors: bitmask of swFileSaveError_e codes (0 if none)
      - warnings: bitmask of swFileSaveWarning_e codes (0 if none)

    Raises:
      - SolidWorksError if no document is active.
      - SolidWorksError if the active document has never been saved (no
        filename). The user must File → Save As in SW first to set a
        target filename — we don't pop dialogs from this tool. Or call
        save_as(path) below to set the filename programmatically.
    """
    return client.save_active_document()


@mcp.tool()
def save_as(path: str) -> dict:
    """Guardar el documento activo a una ruta explícita (Save As).

    A diferencia de save_active_document, esta sí funciona con piezas
    recién creadas que aún no tienen nombre de archivo. Una vez guardadas,
    los siguientes save_active_document escriben a la misma ruta.
    [en: Save the active document to an explicit file path. Unlike
    save_active_document — which only works on docs that already have a
    filename — save_as handles a fresh, never-saved document and sets
    its filename in one call. Subsequent save_active_document calls then
    save back to this same path.]

    Args:
        path: Absolute file path INCLUDING extension. SolidWorks infers
            the document type from the extension:
                .SLDPRT  parts
                .SLDASM  assemblies
                .SLDDRW  drawings
            Passing the wrong extension for the active doc type causes
            SaveAs to fail.

    Returns the same dict as save_active_document:
      - name: document title
      - path: filesystem path written to
      - saved: True if save succeeded
      - errors / warnings: 0 (the simpler SaveAs variant doesn't expose
        these — use save_active_document on a subsequent save if you
        need the bitmasks).

    Common autoparts use: scripted runs that build a part from scratch,
    save it to a customer-controlled directory, and hand off the path
    to a downstream step.

    Caveats:
      - The parent directory must exist; save_as does NOT mkdir.
      - En Windows en español con OneDrive (la configuración típica del
        cliente PYME), el escritorio del usuario es
        ``C:\\Users\\<user>\\OneDrive\\Escritorio``, NO
        ``C:\\Users\\<user>\\Desktop`` (esa ruta no existe). Si el
        usuario dice "guárdalo en el escritorio" sin path explícito,
        prueba primero la ruta de OneDrive\\Escritorio.
        [en: On Spanish-Windows + OneDrive — the typical PYME setup —
        the user's Desktop is ``C:\\Users\\<user>\\OneDrive\\Escritorio``,
        not ``C:\\Users\\<user>\\Desktop`` (which doesn't exist). When
        the user says "save it to the Desktop" without an explicit path,
        try the OneDrive\\Escritorio path first.]

    Example — save a fresh part:
        save_as(r"C:\\Users\\<user>\\OneDrive\\Escritorio\\bracket_v1.SLDPRT")
    """
    return client.save_as(path)


@mcp.tool()
def open_document(path: str) -> dict:
    """Abrir un documento de SolidWorks existente por ruta absoluta.

    Carga un .SLDPRT / .SLDASM / .SLDDRW ya guardado. El tipo se infiere
    de la extensión y SW lo activa automáticamente — el documento abierto
    pasa a ser el documento activo que reportan get_active_part_info,
    list_faces, list_edges, etc.
    [en: Open an existing SolidWorks document by absolute path. Doc type
    is inferred from the extension; SW auto-activates the opened doc so
    the standard "active document" tools (get_active_part_info, etc.)
    operate on it immediately.]

    Úsalo para "modifica esta pieza guardada" — se reabre y se modifica
    en su lugar, nunca se rehace desde cero.

    Args:
        path: Ruta absoluta al archivo INCLUYENDO la extensión.
            La extensión determina el tipo:
                .SLDPRT  parts        (swDocPART)
                .SLDASM  assemblies   (swDocASSEMBLY)
                .SLDDRW  drawings     (swDocDRAWING)
            Cualquier otra extensión → SolidWorksError.

    Returns:
        {
          "name": str,              # title del doc (sin trailing '*')
          "path": str,              # path tal cual lo pasaste
          "type": "part" | "assembly" | "drawing",
          "opened": True,
          "errors": 0,              # bitmask placeholder (OpenDoc6 path
          "warnings": 0,            #   for these is v1.1)
        }

    Raises:
        - ValueError si path está vacío.
        - SolidWorksError si el archivo no existe en disco (mensaje
          incluye la pista del Escritorio de Spanish-Windows + OneDrive).
        - SolidWorksError si la extensión no es .SLDPRT/.SLDASM/.SLDDRW.
        - SolidWorksError si SW devuelve None (archivo corrupto, versión
          más nueva que la instalación, mismatch tipo↔extensión).

    Caveat:
      - Usa ISldWorks.OpenDoc (la variante simple de 2 args), no OpenDoc6.
        Por eso errors/warnings vienen siempre en 0 — el bitmask completo
        requiere VARIANT BYREF bajo pywin32 late-binding y está deferido
        a v1.1. Para "abrió bien o no", basta con "opened": True.
      - Si ya hay un documento con el mismo nombre abierto en SW, SW
        activa el existente en vez de re-abrir. Comportamiento default
        de SW — no lo sobreescribimos.
      - En Windows en español con OneDrive, el escritorio del cliente es
        ``C:\\Users\\<user>\\OneDrive\\Escritorio``, NO ``C:\\Users\\<user>\\Desktop``.
        Si el usuario dice "abre la pieza del escritorio" sin path,
        usa la ruta de OneDrive\\Escritorio.

    Example — abrir una pieza guardada y verificar:
        open_document(r"C:\\Users\\<user>\\OneDrive\\Escritorio\\bracket.SLDPRT")
        get_active_part_info()   # name + saved feature tree
    (Para refrescar tras una edición externa:
     close_active_document(force=True) → open_document(...).)
    """
    return client.open_document(path)


@mcp.tool()
def close_active_document(force: bool = False) -> dict:
    """Cerrar el documento activo en SolidWorks.

    Útil para flujos iterativos (build → save_as → close → new_part →
    rebuild) que de otra manera dejan ventanas viejas abiertas y hacen
    que save_as falle por colisión de archivo. Por defecto exige que el
    documento esté guardado; pasa force=True para descartar cambios sin
    aviso.
    [en: Close the active document in SolidWorks. Used in iterative
    build/save/rebuild flows that otherwise pile up open windows and
    make save_as collide on the open file. Default refuses to close a
    dirty doc; force=True discards unsaved changes silently.]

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
        save_as(r"C:\\Users\\<user>\\OneDrive\\Escritorio\\flecha.SLDPRT")
        close_active_document()        # default: errors if unsaved
        new_part()                      # fresh blank
        # ... rebuild geometry ...

    Example — force-close a throwaway probe:
        close_active_document(force=True)
    """
    return client.close_active_document(force=force)


@mcp.tool()
def new_part() -> dict:
    """Crear una pieza nueva y vacía en SolidWorks (documento .SLDPRT).

    Abre y activa una pieza en blanco desde la plantilla por defecto.
    Úsalo cuando no haya pieza abierta o quieras empezar desde cero —
    las demás herramientas de geometría requieren una pieza activa.
    [en: Create + activate a new empty part. Use when no part is open
    or you want a fresh start — geometry tools require an active part.]

    Returns: {"name": str, "type": "part", "created": True}

    Caveat: requiere SolidWorks abierto (NO lanza el proceso). Si no
    hay plantilla de pieza por defecto, usa la creación legacy.
    [en: requires SW already running; does not launch it.]
    """
    return client.new_part()


@mcp.tool()
def new_assembly() -> dict:
    """Crear un ensamble nuevo y vacío (documento .SLDASM).

    Abre y activa un ensamble en blanco desde la plantilla por
    defecto. Punto de partida para insertar componentes y mates.
    [en: Create + activate a new empty assembly — the starting point
    for inserting components and mates.]

    Returns: {"name": str, "type": "assembly", "created": True}

    Caveat: requiere SolidWorks abierto (NO lanza el proceso).
    [en: requires SW already running; does not launch it.]
    """
    return client.new_assembly()


@mcp.tool()
def undo() -> dict:
    """Deshacer el ÚLTIMO paso de SolidWorks (Ctrl+Z / EditUndo2).

    ADVERTENCIA: undo es GRUESO. Deshace el último paso de SolidWorks,
    que NO necesariamente es tu última llamada de herramienta MCP —
    una herramienta puede ser varios pasos SW (o ninguno). NO recupera
    un documento cerrado o perdido (eso se previene guardando pronto).
    Verifica con capture_views / get_active_part_info después de
    deshacer; NO encadenes undos a ciegas.
    [en: WARNING — undo is COARSE. It reverses the LAST SolidWorks
    step, NOT necessarily your last MCP tool call (one tool can be
    several SW steps, or none). It CANNOT recover a closed/lost
    document (save early instead). Verify with capture_views after;
    do NOT chain blind undos.]

    Returns: {"undone": bool, "note": str}  — undone=False means there
    was nothing to undo (reported honestly, not faked).
    """
    return client.undo()


@mcp.tool()
def rollback_to_feature(feature_name: str) -> dict:
    """Retroceder — mueve la barra de retroceso a JUSTO ANTES de la operación
    indicada, suspendiéndola (y todo lo posterior) del cálculo. REVERSIBLE:
    llama rollback_to_end para restaurar. Es la alternativa SIN-BORRADO a
    eliminar una operación equivocada — la política del repo difiere el
    borrado, así que aquí nada se destruye.

    [en: Roll the feature tree back to just BEFORE the named feature
    (suspends it + everything after, reversibly). The no-deletion way to
    'undo' a wrong feature — call rollback_to_end to restore.]

    Args:
        feature_name: exact feature name, e.g. "Cortar-Extruir1".

    Returns {rolled_back_to, rollback_index, suspended_count, ok}.

    Related: rollback_to_end (restore); set_component_suppression (the
    assembly-level reversible equivalent); undo (coarse, NOT reversible).
    """
    return client.rollback_to_feature(feature_name)


@mcp.tool()
def rollback_to_end() -> dict:
    """Restaurar — mueve la barra de retroceso al final, reactivando todas las
    operaciones que rollback_to_feature haya suspendido.

    [en: Roll the feature tree forward to the end, restoring everything a
    prior rollback_to_feature suspended.]

    Returns {rolled_back_to: None, ok}.
    """
    return client.rollback_to_end()


# --- Lote 2: sketch primitives & extrusion ---


@mcp.tool()
def create_sketch(plane_name: str) -> dict:
    """Start a new sketch on a named reference plane.

    Args:
        plane_name: One of "front", "top", "right" (lowercase English),
            OR the Spanish UI names "Alzado" (Front), "Planta" (Top),
            "Vista lateral" (Right). Spanish UI names are case-sensitive.

    Returns the new sketch's name (e.g., "Croquis5") and the resolved
    plane name. The sketch is left in EDIT mode — call create_rectangle
    (and other future primitives) to add geometry, then extrude_sketch
    to close and turn it into a 3D feature.

    Caveat: requires a part document (not assembly). Open a fresh part
    via SW UI before calling.
    """
    return client.create_sketch(plane_name)


@mcp.tool()
def edit_sketch(sketch_name: str) -> dict:
    """Reabrir un croquis existente para editarlo (agregar cotas, relaciones,
    o geometría) SIN reconstruir la pieza desde cero. Tras reabrir, las
    herramientas add_sketch_dimension / add_sketch_relation / create_line
    funcionan igual que en un croquis recién creado.

    Uso típico CSWA: parametrizaste el Tool Block con cotas A/B/C; para
    ajustar otra arista, reabre el croquis con edit_sketch, agrega/edita, y
    sal con la siguiente operación (extrude/etc.) para fijar el cambio.

    [en: Reopen an existing sketch for editing (dims, relations, geometry)
    without rebuilding the part. After reopening, add_sketch_dimension /
    add_sketch_relation / create_line behave as on a fresh sketch.]

    Args:
        sketch_name: exact sketch name, e.g. "Croquis1".

    Returns {name, editing: True}. The sketch stays OPEN — you MUST exit it
    (extrude_sketch or another sketch-consuming op) to lock the changes in;
    a rebuild while open will exit it on SW 2026 ES.

    Related: create_sketch (new sketch); modify_dimension (drive a named cota
    without even reopening).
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

    The rectangle is added to whatever sketch was started by the most
    recent create_sketch() call. Returns the rectangle's geometric
    properties (width and height in mm) for the LLM to verify.

    Example — 50mm × 30mm rectangle starting at the origin:
        create_rectangle(0, 0, 50, 30)

    Caveat: requires an active sketch (create_sketch first).

    Caveat (paramétrico): el croquis NO es paramétrico. modify_dimension
    NO puede redimensionar el ancho/alto post-hoc — solo la profundidad
    de extrusión es paramétrica. Para cambiar el tamaño del rectángulo,
    reconstruye desde una pieza nueva.
    [en: Sketch geometry has NO driving dimension — modify_dimension
    cannot resize the rectangle post-hoc; only extrude depth is
    parametric. To resize, rebuild from a fresh part.]

    Related: build_rectangular_pocket (sketch + cut in one call when the
    intent is a rectangular pocket — most common autoparts use of this
    primitive).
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

    Returns the line's geometry (endpoints + length). Used as a building
    block for non-rectangular profiles before extrusion.

    Caveat: requires an active sketch (call create_sketch first).

    Caveat (paramétrico): el croquis NO es paramétrico. modify_dimension
    NO puede mover los endpoints ni cambiar la longitud post-hoc — solo
    la profundidad de extrusión es paramétrica. Para cambiar la línea,
    reconstruye desde una pieza nueva.
    [en: Sketch geometry has NO driving dimension — modify_dimension
    cannot move endpoints or resize length post-hoc; only extrude depth
    is parametric. To resize, rebuild from a fresh part.]
    """
    return client.create_line(x1_mm, y1_mm, x2_mm, y2_mm)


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
            "Pasa cx_mm O center_x_mm, no ambos (son alias del mismo eje X).\n"
            "[en: pass cx_mm OR center_x_mm, not both — they're aliases.]"
        )
    if cy_mm is not None and center_y_mm is not None:
        raise ValueError(
            "Pasa cy_mm O center_y_mm, no ambos (son alias del mismo eje Y).\n"
            "[en: pass cy_mm OR center_y_mm, not both — they're aliases.]"
        )
    cx = cx_mm if cx_mm is not None else center_x_mm
    cy = cy_mm if cy_mm is not None else center_y_mm
    if cx is None:
        raise ValueError(
            "Falta el centro X — pasa cx_mm o center_x_mm.\n"
            "[en: missing center X — pass cx_mm or center_x_mm.]"
        )
    if cy is None:
        raise ValueError(
            "Falta el centro Y — pasa cy_mm o center_y_mm.\n"
            "[en: missing center Y — pass cy_mm or center_y_mm.]"
        )
    return cx, cy


@mcp.tool()
def create_circle(
    cx_mm: float | None = None,
    cy_mm: float | None = None,
    radius_mm: float = 0.0,
    *,
    center_x_mm: float | None = None,
    center_y_mm: float | None = None,
) -> dict:
    """Draw a circle on the active sketch.

    Args:
        cx_mm, cy_mm: Center point in mm (sketch-local frame). Long-form
            aliases `center_x_mm` / `center_y_mm` accepted (kwarg-only) for
            parity with the composite tools (`add_bolt_circle`,
            `build_rectangular_pocket`, etc.). Pass one name per axis, not
            both.
        radius_mm: Circle radius in mm. Must be positive.

    Returns the circle's center and radius/diameter. Common autoparts use:
    bolt holes, bearing bores, fillet circles before extruding/cutting.

    Example — 8.5 mm clearance hole at origin (M8 medium per ISO 273):
        create_circle(0, 0, 4.25)
        # or equivalently:
        create_circle(center_x_mm=0, center_y_mm=0, radius_mm=4.25)

    Caveat: requires an active sketch.

    Caveat (paramétrico): el croquis NO es paramétrico. modify_dimension
    NO puede redimensionar el diámetro ni mover el centro post-hoc —
    solo la profundidad de extrusión es paramétrica. Si el usuario pide
    "hazlo más grande" o "cámbialo a Ø10", reconstruye desde una pieza
    nueva.
    [en: Sketch geometry has NO driving dimension — modify_dimension
    cannot resize the OD or move the center post-hoc; only extrude depth
    is parametric. To resize ("make it bigger"), rebuild from a fresh
    part.]

    Related: add_bolt_circle (one call for N holes on a bolt circle —
    use instead of N create_circle + extrude_cut sequences for typical
    flange / bracket bolt patterns).
    """
    cx, cy = _resolve_center_aliases(cx_mm, cy_mm, center_x_mm, center_y_mm)
    return client.create_circle(cx, cy, radius_mm)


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
    """Arco — draw a center-defined arc on the active sketch.

    Center + radius + start/end angles. The angle convention is standard
    math: 0° points along the +X sketch axis, angles grow CCW. The
    `direction` flag picks which of the two possible arcs (the short
    or long way around) gets drawn between the two endpoints.

    Args:
        cx_mm, cy_mm: Arc center in mm (sketch-local frame). Long-form
            aliases `center_x_mm` / `center_y_mm` accepted (kwarg-only)
            for parity with the composite tools. Pass one name per axis.
        radius_mm: Arc radius in mm. Must be positive.
        start_angle_deg: Start angle from the +X sketch axis.
            Standard math convention (CCW-positive).
        end_angle_deg: End angle, same convention. Must differ from
            start_angle_deg (use create_circle for full circles).
        direction: "ccw" (default) sweeps counter-clockwise from
            start to end; "cw" sweeps the other way around. Counter-
            intuitive: for the SAME start/end angles, "ccw" and "cw"
            produce arcs that sweep opposite ways. Quarter-arc from
            start=180° to end=90°: "cw" → 90° sweep (natural quarter),
            "ccw" → 270° sweep (the long way around). If a revolve_sketch
            after the arc fails, the arc landed on the wrong side —
            flip `direction`.

    Returns dict with center, radius, angles, direction, computed
    start/end XY coords, signed sweep angle, and arc length.

    Common autoparts use:
        - Slot end-cap when create_slot doesn't fit (e.g. one-ended
          slot with custom radius)
        - 2D fillet between two lines in a sketch (radius = corner
          fillet, start/end angles set by the line directions)
        - Curved scraper / handle profiles where the chevron+slant
          polygon would otherwise approximate

    Example — quarter circle, R=10, from +X axis to +Y axis, CCW:
        create_arc(0, 0, 10, 0, 90)
        # or equivalently:
        create_arc(center_x_mm=0, center_y_mm=0, radius_mm=10,
                   start_angle_deg=0, end_angle_deg=90)

    Example — rounded slot end at the right side of a horizontal slot
    (180° arc spanning the slot width = 6mm at x=50):
        create_arc(50, 0, 3, -90, 90)

    Caveat: requires an active sketch (call create_sketch or
    create_sketch_on_face first).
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

    The slot is a rounded-rectangle: a rectangle of (length × width_mm)
    with semicircular end-caps. The center line runs from (x1, y1) to
    (x2, y2); width_mm is the slot's narrow dimension.

    Args:
        x1_mm, y1_mm: One endpoint of the center line.
        x2_mm, y2_mm: The other endpoint.
        width_mm: Slot width (diameter of the round end-caps).

    Common autoparts use: adjustable bolt slots in stamped brackets,
    typically 1× thru 2× the bolt clearance diameter for ±tolerance.

    Caveat: requires an active sketch.

    Caveat (paramétrico): el croquis NO es paramétrico. modify_dimension
    NO puede redimensionar el ancho ni mover los endpoints post-hoc —
    solo la profundidad de extrusión es paramétrica. Para cambiar la
    ranura, reconstruye desde una pieza nueva.
    [en: Sketch geometry has NO driving dimension — modify_dimension
    cannot resize the slot width or move endpoints post-hoc; only
    extrude depth is parametric. To resize, rebuild from a fresh part.]
    """
    return client.create_slot(x1_mm, y1_mm, x2_mm, y2_mm, width_mm)


@mcp.tool()
def create_reference_plane(
    offset_from: str | None = None,
    offset_mm: float = 0.0,
    face_centroid_mm: list[float] | None = None,
) -> dict:
    """Create a reference plane parallel to a default plane or a face.

    Two anchoring modes (pass exactly ONE of `offset_from` /
    `face_centroid_mm`):

    1. **Default-plane mode** — pass `offset_from` as a default plane
        name. The new plane is parallel to that source plane, offset by
        offset_mm.

    2. **Face mode** (Lote 3 — chained features) — pass
        `face_centroid_mm` as a 3-element [x, y, z] from list_faces().
        The new plane is parallel to that face, offset along the face's
        outward normal direction. Use case: anchor a sketch above an
        angled bracket flange, on a draft surface, or above a previously-
        extruded boss top.

    Args:
        offset_from: Default plane name — "front" / "top" / "right"
            (English) or Spanish UI: "Alzado" / "Planta" / "Vista lateral".
        offset_mm: Signed distance in mm. Positive = along the source
            plane's normal (or the face's outward normal); negative =
            opposite. Zero is rejected (would produce a coincident plane).
            Offsets negativos verificados en vivo (2026-06): ±30 desde
            "top" producen planos espejo. Para ejes de mate sigue siendo
            buena práctica el barreno en el origen de la pieza +
            create_reference_axis("front","right") (cero planos custom).
        face_centroid_mm: [x, y, z] in mm — face centroid from list_faces().

    Returns the new plane's SW-assigned name (e.g., "Plano1"), parent
    reference, and the signed offset.

    Common autoparts use:
        - Default-plane: rib offsets, fixture-clearance planes, layer
          references for in-plane mate fixtures.
        - Face mode: counterbore-on-flange-top, hole pattern offset
          above an angled bracket flange, layer planes anchored to a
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

    Caveat: angled and through-3-points reference planes are still
    deferred — face + signed offset covers most v1 needs.
    """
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
    """Create a reference axis (eje de referencia) at the intersection of
    two planes — or, where supported, from a single feature reference.

    Two ways to call:

    1. **Two planes (recommended for v1)** — pass both `reference_name` and
       `reference_2` as plane names. The axis is created at their
       intersection. Verified live for default-plane combinations
       (Alzado + Planta, Alzado + Vista lateral, etc.). The most reliable
       v1 axis source.

    2. **Single reference (limited)** — pass only `reference_name`.
       Currently works for refplane / refaxis feature names, but face/edge
       names ("Cara<n>@Pieza1") don't resolve in part-document context in
       this SolidWorks binding. Until face introspection ships, prefer
       the two-plane path.

    **World-axis mapping** for the two-plane intersection mode. The
    intersection of two default planes through the origin lies along
    one of the world axes — which one depends on the pair you pick:

    | reference_name | reference_2 | World axis returned |
    |----------------|-------------|---------------------|
    | "front"        | "top"       | X (left-right)      |
    | "front"        | "right"     | Y (up-down)         |
    | "top"          | "right"     | Z (in-out)          |

    (Spanish UI names map identically: "Alzado"+"Planta" → X, etc.)

    For axisymmetric revolves around world X — the standard orientation
    that `build_stepped_shaft` and `build_revolved_profile` assume — use
    **`("front", "top")`**. This is the same call `build_stepped_shaft`
    makes internally (see the construction site at `build_stepped_shaft`
    in this file). Picking
    `("front", "right")` instead returns world Y and your revolve will
    sweep the wrong way around — surface gets rebuilt.

    Args:
        reference_name: Name of the first entity. For two-plane mode, the
            first plane: "front"/"top"/"right" (English) or
            "Alzado"/"Planta"/"Vista lateral" (Spanish UI), or a custom
            "Plano1" from create_reference_plane.
        reference_2: Name of the second plane for two-plane intersection
            mode. Same naming rules as reference_name. Pass None for the
            single-reference mode.

    Returns: {"name": "Eje1", "type": "two_plane_intersection" | "from_one_object"}

    Use case: define a rotation axis for circular_pattern when you don't
    have a cylindrical-face name. The intersection of two perpendicular
    default planes through the origin is a perfectly good axis for any
    feature centered there.

    Example — axis through the part origin (intersection of Front + Top),
    then 6-instance circular pattern around it:
        eje = create_reference_axis("front", reference_2="top")
        circular_pattern(["Cortar-Extruir1"], eje["name"], count=6)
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
    """Pattern (patrón lineal) features in a single straight line.

    Repeats one or more existing features along a direction at fixed
    spacing — the autoparts default for hole rows, fin arrays, and bolt
    grids. Single-direction only in v1; the second-direction (rectangular
    grid) variant is deferred since junior designers rarely use it.

    Args:
        feature_names: Names of features to pattern. Pass exact names from
            get_active_part_info — e.g. ["Cortar-Extruir1"] for a single hole,
            ["Cortar-Extruir1", "Saliente-Extruir2"] for a hole + boss pair.
        direction_reference: Name of the entity defining the pattern
            direction. Easiest source: an "Eje1" name returned by a prior
            create_reference_axis call. Also accepted: a linear edge name
            (e.g. "Arista<1>@Pieza1") or a sketch-line name. Names are
            locale-sensitive.
        spacing_mm: Distance between consecutive instances in mm. Must be
            positive.
        count: Total number of instances INCLUDING the original (must be
            ≥ 2). For 5 holes total, pass count=5 — the original feature
            counts as instance #1.
        reverse: Flip the pattern direction along the reference. Default
            (False) follows the SW-default direction; pass True if the
            pattern goes the wrong way.

    Returns the new pattern Feature with name (e.g. "LPattern1"), type
    ("linear_pattern"), and dimensions (D1=spacing, Num=count).

    Example — 5 holes spaced 15 mm apart along an existing axis:
        eje = create_reference_axis("Arista<1>@Pieza1")  # use a long edge
        linear_pattern(["Cortar-Extruir1"], eje["name"], spacing_mm=15.0, count=5)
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
    """Mirror (simetría) features about a plane or planar face.

    Useful for symmetric brackets, mirrored mounting bosses, and any part
    where you've modeled half and want SW to mirror the rest. ≈50% of
    autoparts geometry has at least one mirror plane.

    Args:
        feature_names: Names of features to mirror. Pass exact names from
            get_active_part_info — e.g. ["Cortar-Extruir1"] for a single
            hole, ["Saliente-Extruir2", "Cortar-Extruir3"] to mirror a
            boss + a hole together.
        mirror_plane: Name of the plane or planar face to mirror about.
            Accepts:
            - Default plane aliases: "front" / "top" / "right" (English)
              or "Alzado" / "Planta" / "Vista lateral" (Spanish UI).
            - User-created reference plane: "Plano1" / "Plano2" etc.
              (returned by create_reference_plane).
            - Planar face name: e.g. "Cara<3>@Pieza1" for a flat face.
        geometry_pattern: When True (default), the mirror is a fast
            exact-geometry copy. Pass False to make SW recompute each
            mirrored feature's dimensions from scratch — useful when the
            source feature uses sketch dimensions that should re-evaluate
            on the mirrored side.

    Returns the new mirror Feature with name (e.g. "Simetría1") and type
    ("mirror_feature").

    Example — mirror a hole pattern about the part's centerline (Front
    plane in this binding):
        mirror_feature(["Cortar-Extruir1", "LPattern1"], "front")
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
    """Circular pattern (patrón circular) — repeat features around an axis.

    Standard autoparts use: bolt circles on flanges, fan blades, gear
    teeth blanks, dial markings. Always preceded by a create_reference_axis
    call to define the rotation axis.

    Args:
        feature_names: Names of features to pattern. Pass exact names from
            get_active_part_info — e.g. ["Cortar-Extruir1"] for one hole.
        axis_name: Name of the axis to rotate around. Use the "Eje1"-style
            name returned by create_reference_axis.
        count: Total number of instances INCLUDING the original (>= 2).
            For 6 holes around a bolt circle, pass count=6.
        total_angle_deg: Total angular span in degrees. Default 360
            (full circle, evenly distributed). Pass smaller values for
            partial arcs (e.g. 180 for a semicircle pattern, 90 for a
            quarter, 120 for three instances spread over a third turn).
        equal_spacing: When True (default), `total_angle_deg` is the
            total span and instances divide it equally. When False, it's
            interpreted as the angle BETWEEN consecutive instances —
            useful for "every 30 degrees, count=N" use cases.
        reverse: Flip rotation direction (clockwise vs counter-clockwise
            when viewing along the axis).

    Returns the new pattern Feature with name (e.g. "CirPattern1").

    Example — bolt circle of 6 evenly-spaced holes around an axis through
    a hole's center:
        eje = create_reference_axis("Cara<3>@Cortar-Extruir1")
        circular_pattern(["Cortar-Extruir2"], eje["name"], count=6)

    Example — 3 ribs over the top half of a flange (180° arc, equal spacing):
        circular_pattern(
            ["Saliente-Extruir1"], "Eje1",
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
) -> dict:
    """Exit the active sketch and extrude it as a boss (solid) feature.

    Args:
        depth_mm: Extrusion depth in mm (must be positive).
        end_condition: "blind" (fixed depth — default) or "through_all"
            (extrudes to the next surface; depth_mm is ignored).
        reverse_direction: Flip the extrude direction along the sketch
            plane normal. Default (False) extrudes the SW-default way —
            for a Front-plane sketch in this binding, that's +Z. Pass
            True to extrude the opposite way (e.g. -Z from Front).

            Gotcha — face-anchored sketches: after `create_sketch_on_face`,
            the default extrudes INTO the body (toward the inward normal —
            the cut/pocket case). Pass `reverse_direction=True` for raised
            features (hubs, bosses) — the typical intent on top of a face.
        merge: If True (default), the new boss merges with any existing
            solid material it touches. Pass False to keep the new
            extrusion as a SEPARATE body — required for back-to-back
            stacks where two extrudes share a face (without merge=False
            on the second one, SW fuses them into one body), and for any
            multi-body workflow where target_bodies needs to address the
            new body independently.

    Returns the new Feature with name (e.g., "Saliente-Extruir1"), type
    ("boss_extrude"), and dimensions. After this call the sketch is
    closed and the part has a new solid feature.

    Caveat: the active sketch must contain at least one closed profile
    (e.g., a rectangle from create_rectangle). FeatureExtrusion3 fails
    if the sketch is empty, open, or self-intersecting.

    Failure recovery: when extrude_sketch fails (e.g., open profile),
    the sketch is RE-OPENED automatically — fix the profile with more
    sketch primitives and retry (otherwise later geometry calls would
    silently no-op against a closed sketch).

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
    revolve_sketch / sweep_sketch / shell_part for true Revolución /
    Barrer / Vaciar features — don't approximate with stacked extrudes.
    loft is NOT in v1 (see list_capabilities() for the gap list).
    """
    feature = client.extrude_sketch(
        depth_mm, end_condition, reverse_direction, merge,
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
) -> dict:
    """Exit the active sketch and cut (subtract) material from the part.

    Mirrors the SolidWorks "Cortar-Extruir → Direccion 1" UI panel. Most
    common autoparts use: drilling bolt holes through a bracket, cutting
    slots for adjustment, removing material around features.

    Args:
        depth_mm: Cut depth in mm. Required (positive) for end_conditions
            "blind", "mid_plane", and "offset_from_surface" (per-condition
            meaning below). Ignored for the others — pass 0.0 (the default).

        end_condition: One of:
            - "blind" (default, "Hasta profundidad especificada"): cut a
              fixed depth on ONE side of the sketch plane.
            - "through_all" ("Por todo"): cut through everything on ONE
              side of the sketch plane. Useful for bolt holes when you
              don't know the body thickness.
            - "through_all_both" ("Por todo - Ambos lados"): cut through
              everything on BOTH sides of the sketch plane. Use when the
              sketch sits in the middle of a body.
            - "mid_plane" ("Plano medio"): cut symmetrically about the
              sketch plane. depth_mm is total — split equally per side.
              Common for keyways, oil grooves, symmetric lightening
              pockets in cast housings and shafts.
            - "up_to_next" ("Hasta el siguiente"): cut up to the next
              surface that intersects the cut profile. Useful for cuts in
              multi-wall weldments / housings where the cut should stop
              at the next inner wall. No depth or reference required.
            - "up_to_surface" ("Hasta la superficie"): cut up to a named
              face or reference plane. Requires `reference_name`.
              Live caveat: in SW Spanish 2024 via this binding, FeatureCut4
              with T1=UpToSurface accepts FACE references but rejects
              reference-plane references (returns None even with the plane
              correctly selected at Mark=32). Use a face name (e.g.
              "Cara<2>@Pieza1") for "up_to_surface". For "cut up to a
              reference plane", use "offset_from_surface" with a very
              small offset, which works for both faces and planes.
            - "offset_from_surface" ("Equidistante de la superficie"):
              cut up to an offset distance past a named face. Requires
              `reference_name` AND positive depth_mm. Use `offset_reverse`
              to flip which side of the face the offset goes.
            - "up_to_body" ("Hasta el sólido"): cut up to a named solid
              body. Requires `reference_name` (the body name from
              get_active_part_info "bodies"). Common in multi-body
              weldments and fixture layouts.

        reference_name: Locale-sensitive entity name from
            get_active_part_info — face/plane name (e.g. "Cara<2>@Pieza1",
            "Plano1@Pieza1") or solid-body name (e.g. "Saliente-Extruir1").
            Required when end_condition needs a reference; pass None
            otherwise (the tool will reject reference_name on conditions
            that don't accept one — fail loud rather than silently
            ignored).

        target_bodies: Feature Scope (alcance de la operación). Pass None
            (default) to let SolidWorks auto-select all bodies the cut
            geometrically intersects. Pass a list of body names to
            restrict the cut to exactly those bodies (the SW UI's
            "Cuerpos seleccionados" mode). Body names come from
            get_active_part_info "bodies". Empty list raises — pass None
            to mean "all".

        offset_reverse: Only meaningful for "offset_from_surface" — flips
            which side of the reference face the offset goes. Ignored for
            all other end conditions.

        reverse_direction: Flip the cut direction relative to the
            sketch's natural default. The default (False) cuts INTO the
            body for both plane-anchored and face-anchored sketches. Pass
            True when the sketch's orientation breaks that heuristic —
            sketch on a back face, ref plane interior to the body, etc.
            If the result is "FeatureCut4 returned None" with cut
            direction listed as a likely cause, retry with True.

        start_condition: Where the cut BEGINS — "sketch_plane" (default) or
            "offset". "offset" starts the cut start_offset_mm off the sketch
            plane, so a sketch on a real outer face can carve a mid-body BAND
            (start_offset_mm = where it begins, depth_mm = its width with
            end_condition="blind") WITHOUT an interior reference plane (which
            silently makes a zombie sketch).
        start_offset_mm: Offset (mm, >0) from the sketch plane to the cut
            start; only for start_condition="offset". start_flip picks side.
        start_flip: Flip the offset to the other side of the sketch plane.

    Returns the new Feature with name (e.g., "Cortar-Extruir1"),
    type ("cut_extrude"), and dimensions.

    Caveat: requires an active sketch AND the sketch geometry must
    intersect existing solid material. If the sketch is empty/open or
    misses the body, FeatureCut4 fails.

    Failure recovery: same contract as extrude_sketch — on failure the
    sketch is RE-OPENED so you can fix the profile with more sketch
    primitives and retry (otherwise later geometry calls would silently
    no-op against a closed sketch).

    Example — M8 clearance hole through a 5mm bracket:
        create_sketch("front"); create_circle(25, 15, 4.25)
        extrude_cut(5.0, "blind")
    Example — in a 2-body part, cut only through the upper boss:
        extrude_cut(end_condition="through_all",
                    target_bodies=["Saliente-Extruir2"])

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
    )
    return _feature_to_dict(feature)


# =============================================================================
# Edge introspection + edge-break primitives.
#
# Edges in this binding can't be addressed by string name (SelectByID2 with
# type "EDGE" doesn't resolve "Arista<n>@Pieza1" in part-doc context). The
# LLM-friendly workflow is coordinate-based:
#
#   1. Call list_edges() to get [{index, body_name, type, midpoint_mm, ...}]
#   2. Pick edges by spatial reasoning (length, position, type)
#   3. Pass midpoints back to fillet() / chamfer() — they match midpoints
#      to IEdge handles via _find_edge_by_midpoint.
# =============================================================================


@mcp.tool()
def list_edges(body_name: str | None = None) -> list[dict]:
    """Listar aristas — enumerate edges of one or all solid bodies.

    Returns one dict per edge with:
        - index: 0-based per-body. NOT durable across rebuilds.
        - body_name: which body the edge belongs to.
        - type: "line" | "circle" | "other"
        - midpoint_mm: [x, y, z] in mm. DURABLE reference for fillet/chamfer.
            **None for closed-loop edges (full circles)** — a circle has no
            canonical midpoint. For those, pass `edge_indices` to
            fillet/chamfer instead of `edge_midpoints_mm`. Partial arcs
            (post-fillet corner arcs) and line edges DO have midpoints.
        - length_mm: edge length in mm (None for closed loops).

    Args:
        body_name: If given, return only edges of that body. Else return
            edges of every solid body in the active part.

    Use case: pre-fillet/pre-chamfer LLM workflow. The LLM enumerates edges,
    reasons spatially ("the four top edges have z=10mm"), then passes
    midpoints to fillet() / chamfer().

    Caveat: in this SolidWorks binding, edges can't be selected by name
    string in part-doc context — coordinate matching is the only durable
    address. Use the midpoint values returned here verbatim; don't
    recompute them in the LLM.

    Example — list every edge in the active part:
        edges = list_edges()
        # edges = [{"index": 0, "body_name": "Saliente-Extruir1",
        #           "type": "line", "midpoint_mm": [0, 0, 5], ...}, ...]
    """
    return _compact_floats(client.list_edges(body_name))


@mcp.tool()
def list_faces(body_name: str | None = None) -> list[dict]:
    """Listar caras — enumerate faces of one or all solid bodies.

    Mirror of list_edges for faces. Returns one dict per face with:
        - index: 0-based per-body. NOT durable across rebuilds.
        - body_name: which body the face belongs to.
        - type: "planar" | "cylindrical" | "conical" | "spherical" |
            "other". Informational; addressing is by centroid.
        - centroid_mm: [x, y, z] in mm — midpoint of the face's
            bounding box. DURABLE reference for create_sketch_on_face.
        - area_mm2: face area in mm² (None if SW didn't expose it).
        - normal: outward normal [nx, ny, nz] for planar faces; None if
            SW didn't expose it. OMITTED on non-planar faces (token
            economy — structurally N/A there).
        - radius_mm, axis, concave: for cylindrical faces only — the
            geometry-side bore Ø used by verify_build_report; concave
            True = bore wall, False = outer boss/step face, None =
            unknown. OMITTED on non-cylindrical faces.
        - box_mm: axis-aligned bounding box [xmin,ymin,zmin,xmax,ymax,
            zmax] in mm (None if SW didn't expose it) — lets
            verify_build_report derive through-vs-blind from geometry (a
            bore face spanning both ends of the body is a through cut,
            regardless of the feature-definition read).

    Args:
        body_name: If given, return only faces of that body. Else
            return faces of every solid body in the active part.

    Use case: chained-feature LLM workflow. The LLM lists faces,
    reasons spatially ("the top face has the largest +Z normal"),
    passes the centroid to create_sketch_on_face, then sketches and
    extrudes/cuts on it.

    Caveat: per-body face ordering is determined by SW's internal
    topology and is NOT durable across rebuilds. Re-run list_faces
    immediately before create_sketch_on_face rather than caching
    centroids across model edits.

    Example — find the top face of a 50x50x20 block (sketched on Front,
    extruded +Z by 20):
        faces = list_faces()
        top = max(
            (f for f in faces if f["normal"] and f["normal"][2] > 0.9),
            key=lambda f: f["centroid_mm"][2],
        )
        # top["centroid_mm"] = [25.0, 25.0, 20.0]
    """
    faces = _compact_floats(client.list_faces(body_name))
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
    return faces


@mcp.tool()
def describe_feature(feature_name: str) -> dict:
    """Describir una operación — read a built feature's definition.

    Returns {name, type, found, through, depth_mm, internal, source}. Used by
    verify_build_report to tell a through-hole from a blind one and read its
    depth. The rich path is the in-process add-in (MCP_CAD_USE_ADDIN, reads the
    real feature definition); the COM driver degrades to feature-tree dims
    (through/depth may be None — hole-wizard dims aren't exposed over COM).

    Args:
        feature_name: exact feature name from get_active_part_info (verbatim;
            locale-sensitive — never translate it).
    """
    return client.describe_feature(feature_name)


@mcp.tool()
def get_feature_inventory() -> dict:
    """Inventario completo de operaciones — one read of EVERY feature in the tree.

    Per feature: name, type, dimensions, plus per-cut detail (kind, through, depth,
    diameter, internal) and the source of each value ('feature' | 'geometry' |
    'addin'). On cuts, unknowns are explicit (through=None over COM, named in
    `unverified`); on non-cut features the N/A cut fields are omitted.
    `occluded:true` cuts cannot be verified by an iso render — check them with
    capture_views(section=...) / list_faces.

    Also returns `bores`: a GEOMETRY-FIRST inventory of every cylindrical bore in
    the solid (Ø, axis, center, through/blind, and `split`=True when a slot crosses
    the bore — a clevis/fork, not a solid-hub hole), read from face geometry, not
    the feature tree. This catches what per-feature detail can't: a split pin hole,
    a bore shared across features, two bores in one cut.

    USE BEFORE modifying any multi-feature part: enumerate every cut, change one,
    re-call, then confirm feature_count + the OTHER features are unchanged. The
    inventory is a contract. Read-only.
    """
    part = client.get_active_part_info()
    try:
        faces = client.list_faces()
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
        locs = ", ".join(
            f"Ø{b['diameter_mm']:.1f}@{b['center_mm']}" for b in split_bores
        )
        caveats.append(
            f"{len(split_bores)} bore(s) are SPLIT/interrupted (a slot crosses the "
            f"bore — i.e. a clevis/fork, not a solid-hub hole): {locs}. Confirm this "
            "is intended; a pin hole through a fork reads 'through' but is the wrong "
            "topology for a solid-hub hole."
        )
    if not bores and faces:
        caveats.append(
            "bore inventory empty: cylindrical faces carry no box_mm, so bores can't "
            "be read from geometry (live add-in must emit box_mm in list_faces). "
            "through/diameter fall back to the binding-flaky feature-definition read."
        )
    return _compact_floats({
        "part_name": part.name,
        "feature_count": len(part.features),
        "cut_count": cut_count,
        "features": features_out,
        "bores": bores,
        "bodies": list(part.bodies),
        "caveats": caveats,
    })


@mcp.tool()
def create_sketch_on_face(
    face_centroid_mm: list[float] | None = None,
    selector: dict | None = None,
) -> dict:
    """Croquis sobre cara — start a new sketch on a body face.

    Unlike create_sketch (default planes only), this anchors a sketch
    to a face on an existing body. After this, draw geometry with
    create_circle / create_rectangle / create_line / create_slot, then
    close with extrude_sketch / extrude_cut — same as a default-plane
    sketch.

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
        face_centroid_mm: [x, y, z] coords in mm — the centroid of the
            target face. Get this from list_faces() — pass the
            centroid_mm value verbatim. (Omit when using `selector`.)

    Returns:
        - name: the new sketch's SW-assigned name (e.g., "Croquis5").
        - face_centroid_mm: round-trip of the input centroid.
        - body_name: which body the face belongs to.
        - sketch_axis_mapping: dict mapping sketch (X, Y) coords to
          world coords (or None for cylindrical / non-planar faces).
          Use this to translate sketch-local positions to world
          coordinates without guessing — closes a real failure mode
          where the LLM assumed the wrong axis convention and
          built geometry in the wrong place.

          Schema:
            {
              "sketch_x_world_direction": [x, y, z],  # unit vector
              "sketch_y_world_direction": [x, y, z],  # unit vector
              "sketch_origin_world_mm":  [x, y, z],   # world coords
                                                       # of sketch (0,0)
            }

    Common autoparts use: counterbore on top of a flange, hole pattern on
    a bracket's side face, pocket on a sub-face from a previous cut.

    Gotcha — extrude direction default after this call:
        For raised features (hubs, bosses, sello salientes), the next
        `extrude_sketch` call needs `reverse_direction=True`. The default
        extrudes INTO the body (toward the inward normal — the cut/pocket
        case). See `extrude_sketch`'s `reverse_direction` arg.

    Gotcha — sketch axis mapping is NOT intuitive on Y-normal faces:
        For a face with normal +Y or -Y, sketch +Y maps to world ∓Z
        (opposite sign of the face normal's Y component). Always read
        `sketch_axis_mapping` from the response BEFORE drawing geometry
        whose world position matters — don't assume sketch +Y = world +Z.

    Failure modes:
        - centroid doesn't match any face within 0.01 mm → raises
          with hint to re-run list_faces.
        - centroid matches multiple faces → raises listing
          candidates; tighten the coordinate.
        - face is hidden / view occluded → IFace2.Select4 returns
          False; reorient the SW view and retry.

    Example — Ø10 hole through the top face of a block:
        sk = create_sketch_on_face(selector=<top planar face — see above>)
        # read sk["sketch_axis_mapping"] before placing geometry
        create_circle(25, 25, 5)
        extrude_cut(end_condition="through_all")
    """
    report = None
    if selector is not None:
        if face_centroid_mm is not None:
            raise SolidWorksError(_bilingual(
                "No combines `selector` con face_centroid_mm; usa uno.",
                "Do not combine `selector` with face_centroid_mm; use one."))
        matched, centroids, report = _resolve_face_selector_centroids(selector)
        if len(matched) != 1:
            raise SolidWorksError(_bilingual(
                f"El selector coincidió con {len(matched)} caras; un croquis necesita EXACTAMENTE una. "
                "Añade pick:'first' o afina el filtro (normal_axis/eje/área).",
                f"The selector matched {len(matched)} faces; a sketch needs EXACTLY one. "
                "Add pick:'first' or refine the filter (normal_axis/axis/area)."))
        face_centroid_mm = centroids[0]
    elif face_centroid_mm is None:
        raise SolidWorksError(_bilingual(
            "Pasa face_centroid_mm o un `selector`.",
            "Pass either face_centroid_mm or a `selector`."))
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
) -> dict:
    """Chaflán — bevel one or more edges (distance + angle).

    Edge addressing, the `selector` schema (recommended), failure modes, and
    the batch-all-identical-edges-in-ONE-call rule are IDENTICAL to `fillet`
    — see its description. E.g. chamfer every hole rim at the top face (z≈10):
        chamfer(selector={"filter": {"geom": "circle", "axis": "z",
            "at_mm": 10, "tol_mm": 0.5}}, distance_mm=1.0)

    Standard autoparts use: bolt-hole entry chamfers (lead-in for
    assembly), deburred edges on machined parts, parting-line breaks on
    cast housings. 45° distance-angle is the autoparts default;
    distance-distance and vertex chamfers are deferred.

    Args:
        edge_midpoints_mm: Optional. Edge addressing by midpoint (line
            edges; from list_edges() e["midpoint_mm"]).
        distance_mm: Chamfer leg length (the distance the chamfer
            extends along the edge's faces). Must be > 0. Typical
            autoparts values: 0.3-0.5mm for deburr, 1-2mm for bolt-hole
            lead-ins.
        angle_deg: Angle from the reference face. Must be in (0, 90).
            Default 45° (standard for almost all autoparts chamfers).
        flip: If True, the angle is measured from the OTHER adjacent
            face. Useful when the default direction goes the wrong way.
        edge_indices: Optional. Edge addressing by (body, index) — required
            for closed-loop circular edges (midpoint_mm is None for those).

    Returns the resulting Chaflán feature (name, type="chamfer", dims).
    """
    selector_report = None
    if selector is not None:
        if edge_midpoints_mm or edge_indices or edge_circles:
            raise SolidWorksError(_bilingual(
                "No combines `selector` con edge_midpoints_mm/edge_indices/edge_circles; usa uno.",
                "Do not combine `selector` with edge_midpoints_mm/edge_indices/edge_circles; use one."))
        edge_indices, selector_report = _resolve_selector_edges(selector)
    feature = client.chamfer(
        edge_midpoints_mm=edge_midpoints_mm,
        distance_mm=distance_mm,
        angle_deg=angle_deg,
        flip=flip,
        edge_indices=edge_indices,
        edge_circles=edge_circles,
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
) -> dict:
    """Redondeo — fillet (round) one or more edges, constant radius.

    `selector` (recommended) — pick edges by INTENT instead of reading
    list_edges() and guessing an index. A closed-schema dict resolved against
    the live geometry, e.g. round every circular edge:
        fillet(selector={"filter": {"geom": "circle"}}, radius_mm=2)
    or the single largest-radius edge:
        fillet(selector={"filter": {"geom": "circle"}, "sort":
            {"axis": "radius", "dir": "desc"}, "pick": "first"}, radius_mm=3)
    Schema: filter{geom:circle|line|arc|other|any, body, radius_mm/radius_tol_mm,
    axis:x|y|z + at_mm/tol_mm or min_mm/max_mm}, sort{axis:x|y|z|radius, dir},
    pick:all|first|last|int|[int]. Mutually exclusive with edge_* args. The
    result echoes `selector_matched` {n, sample_points_mm} so you can sanity-check.

    Standard autoparts use: stress relief on cast/forged parts, deburred
    machined edges, transition radii on stamped reinforcements (ISO 8062
    on Schaeffler-style brackets). Constant-radius is the v1 variant —
    variable-radius and full-round fillets are deferred (rare in
    autoparts juniors' workflows).

    Args (edge addressing — pass exactly ONE of selector / edge_midpoints_mm /
    edge_indices):
        edge_midpoints_mm: Optional. List of [x, y, z] midpoints from
            list_edges() → e["midpoint_mm"] (line / partial-arc edges only).
        radius_mm: Fillet radius. Must be > 0. Typical autoparts values:
            0.5-1mm for machined edge softening, 2-5mm for cast-part
            transitions, R = 0.5-1.5 × wall_thickness for plastic ribs.
        tangent_propagation: If True (default), SW propagates the fillet
            along tangent-continuous neighboring edges. False = strict
            per-edge (each edge gets a separate filleted region).
        edge_indices: Optional. List of {"body_name": str, "index": int}
            from list_edges(), verbatim. Works for ANY edge — required for
            closed-loop circles (disc rims, hole edges, cylinder tops)
            where midpoint_mm is None.

    Returns the resulting Redondeo feature (name, type="fillet", R1).

    Failure modes:
        - midpoint doesn't match any edge → raises with hint to re-run
          list_edges()
        - midpoint matches multiple edges within 0.01mm → raises listing
          candidates
        - edge_indices: unknown body or out-of-range index → raises
          with the available bodies / valid index range
        - radius exceeds adjacent edge lengths → SW silently rejects;
          we surface "no new feature" with a hint
        - body name shifts after first fillet ("Saliente-Extruir1" →
          "Redondeo1"). When filleting N identical-class edges (e.g.
          all 4 vertical corner edges of a plate), pass ALL N indices
          in ONE call. Batching N/2 now + N/2 later addresses the OLD
          body name on the second call and fails with "no new
          feature"; recovery is `undo` + redo as one batch.

    Caveat: NOT parametric. Re-radiusing requires deleting the feature
    and re-running. Parametric edits via modify_dimension on
    "Redondeo1" → "R1" work for simple cases.
    """
    selector_report = None
    if selector is not None:
        if edge_midpoints_mm or edge_indices or edge_circles:
            raise SolidWorksError(_bilingual(
                "No combines `selector` con edge_midpoints_mm/edge_indices/edge_circles; usa uno.",
                "Do not combine `selector` with edge_midpoints_mm/edge_indices/edge_circles; use one."))
        edge_indices, selector_report = _resolve_selector_edges(selector)
    feature = client.fillet(
        edge_midpoints_mm=edge_midpoints_mm,
        radius_mm=radius_mm,
        tangent_propagation=tangent_propagation,
        edge_indices=edge_indices,
        edge_circles=edge_circles,
    )
    out = _feature_to_dict(feature)
    if selector_report is not None:
        out["selector_matched"] = selector_report
    return out


# --- Lote 3 last batch: revolve / shell / material / mass ---


@mcp.tool()
@_with_receipt
def revolve_sketch(
    axis_name: str,
    angle_deg: float = 360.0,
    reverse_direction: bool = False,
    merge: bool = True,
) -> dict:
    """Revolución (saliente por revolución) — revolve a closed sketch
    around an axis. The standard SolidWorks workflow for turned parts:
    flechas (shafts), bujes (bushings), bridas (flanges), finiales,
    insertos torneados — anything spun on a lathe.

    Args:
        axis_name: Name of the axis to revolve around. Pass the "Eje1"
            name returned by `create_reference_axis` (typically the
            intersection of two default planes through the part origin).
            The axis must lie in the same plane as — or beside — the
            sketch profile. Profiles that cross the axis raise a SW
            geometry error.
        angle_deg: Sweep angle in degrees, in the open interval (0, 360].
            Default 360 (revolución completa) covers the standard turned-
            part case. Partial angles (e.g. 180) are useful for sectores,
            half-housings, leva-cams.
        reverse_direction: Flip rotation sense around the axis. Default
            follows SW's natural sense; flip if the resulting body comes
            out on the wrong side of the sketch plane.
        merge: True (default) merges with existing solid material it
            touches. False keeps the revolve as a separate body
            (multi-body modeling).

    Returns the new Revolución feature (type=`boss_revolve`,
    `D1`=`angle_deg`).

    Caveat: D1 is the sweep ANGLE, not a distance. `modify_dimension`
    can update D1 to retune the angle, but the sketch profile dimensions
    (the turned silhouette itself) are NOT parametric in v1 — same caveat
    as `extrude_sketch` (sketch primitives are draw-once-only; resize
    requires a fresh rebuild).

    Example — Ø50mm × 10mm thick disc, full revolution around the Z axis:
        eje = create_reference_axis("front", reference_2="right")
        create_sketch("top")
        create_line(0, 0, 25, 0)         # half-radius along +X
        create_line(25, 0, 25, 10)       # thickness along +Y
        create_line(25, 10, 0, 10)       # back-radius
        create_line(0, 10, 0, 0)         # close on the axis
        revolve_sketch(eje["name"])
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
    """Cortar por revolución — revolve cut: remove material by sweeping
    a closed sketch profile around an axis.

    Standard autoparts use: ranuras O-ring (O-ring grooves), ranuras de
    anillo de retención (retaining-ring grooves), asientos de cono
    (bearing cone seats), inner steps on bujes. Mirror of revolve_sketch
    but subtractive.

    Args:
        axis_name: Eje name from `create_reference_axis`. Same constraints
            as `revolve_sketch.axis_name`.
        angle_deg: Angular sweep in (0, 360]. Default 360 — most autoparts
            revolve cuts are full-circle (annular grooves).
        reverse_direction: Flip rotation sense around the axis.

    Returns the new CortarRevolución feature (type=`cut_revolve`,
    `D1`=`angle_deg`).

    Example — Ø3mm O-ring groove on a Ø20 shaft, 5mm from the end:
        # shaft already built via revolve_sketch
        eje = create_reference_axis("front", reference_2="right")
        create_sketch("front")
        create_circle(10, 5, 1.5)        # 1.5mm-radius cross-section
        revolve_cut(eje["name"])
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
    """Vaciado de pared (shell) — hollow out the body, optionally
    removing the listed faces to leave openings.

    `selector` (recommended) — pick the open face(s) by INTENT, e.g. leave
    the top face open: selector={"filter": {"geom": "planar",
    "normal_axis": "+z"}}. Same face-selector schema as create_sketch_on_face
    (filter geom/body/normal_axis/axis/area, sort, pick). May match several
    faces (each becomes an opening). Mutually exclusive with face_centroids_mm.

    Junior workflow: "haz un vaciado de 2mm dejando la cara superior
    abierta" — common for cast housings (carcasas), plastic enclosures
    (gabinetes), and any hollow case with an opening. SolidWorks shells
    the entire body to the given wall thickness; faces listed in
    `face_centroids_mm` become open holes.

    Args:
        thickness_mm: Espesor de pared (wall thickness) in mm. Must be
            positive and less than half the smallest body dimension —
            SW silently rejects thicknesses too large to fit.
        face_centroids_mm: Faces to leave open. Pass a list of [x, y, z]
            centroids from `list_faces()`. None or [] = closed shell
            (the whole body hollowed, no openings). Each centroid must
            match a real face within 0.01 mm.
        outward: False (default) puts the shell wall INSIDE the original
            surface — the standard "hollow housing" intent. True keeps
            the shell outside (offset surface outward) — rare; only for
            special cases.

    Returns the new Vaciado feature (type=`shell`, `D1`=`thickness_mm`).

    Caveat: shell is destructive of subsequent face-anchored sketches —
    faces shift to the new offset surfaces. Run `shell_part` LATE in the
    feature tree, after all face-anchored boses/cuts are placed.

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
            raise SolidWorksError(_bilingual(
                "No combines `selector` con face_centroids_mm; usa uno.",
                "Do not combine `selector` with face_centroids_mm; use one."))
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
    """Asignar material — set the material on the active part. Required
    before `get_mass_properties` returns a meaningful mass.

    Maps to the SolidWorks UI's "Edit Material…" panel. Standard SW
    system materials work by name; `database_path` lets shop-specific
    custom .sldmat libraries override the system DB.

    Args:
        name: Material name as it appears in the chosen library. Common
            autoparts examples (in the SW system DB):
                - Aceros: "AISI 1020", "AISI 1045 Steel", "AISI 4140",
                  "Plain Carbon Steel"
                - Aluminios: "6061-T6 Aluminum", "7075-T6 Aluminum",
                  "AlSi10Mg" (cast / fundición a presión)
                - Plásticos: "Nylon 6/10", "ABS", "PC High Viscosity"
            Names are LOCALE-sensitive — Spanish SW installs may use
            translated names (e.g. "Acero AISI 1045"). If the call
            raises with "did not apply material", check the SW material
            list in the current install.
        database_path: Optional absolute path to a .sldmat material
            database. None (default) uses the SW system database. Pass
            a path to load shop-custom alloys (e.g. specific casting
            recipes, supplier-graded steels not in the system DB). The
            file must exist and end in `.sldmat`.

    Returns: dict with `name`, `applied` (always True on success),
    `previous` (the prior material name or None), `database` (the
    resolved DB path; "" for system).

    Caveat: changing material affects mass / volume / inertia from
    `get_mass_properties` (la densidad cambia). It does NOT change
    geometry — fillets, dimensions, and bodies are unaffected.

    Example — quote a turned shaft:
        set_material("AISI 1045 Steel")
        props = get_mass_properties()
        cost_per_kg_mxn = 65.0
        quote_mxn = (props["mass_g"] / 1000) * cost_per_kg_mxn
    """
    return client.set_material(name=name, database_path=database_path)


@mcp.tool()
def get_mass_properties() -> dict:
    """Propiedades de masa — read mass, volume, surface area, center of
    mass, density, and principal moments of inertia for the active part
    OR assembly (works on both doc types). Read-only.

    Returns a dict in mm-native units:
        - mass_g (float, gramos): total mass in grams.
        - volume_mm3 (float): total volume in mm³.
        - surface_area_mm2 (float): total surface area (área superficial)
          in mm².
        - center_of_mass_mm (list[float], 3): [x, y, z] of the centro de
          gravedad in the part frame (mm).
        - density_kg_per_m3 (float): density (densidad) in kg/m³ — the
          SW canonical density unit, NOT mm-converted.
        - principal_moments_g_mm2 (list[float], 3): [Ixx, Iyy, Izz] in
          g·mm² about the centroid.

    Caveat: requires a material to be set on the part for mass to be
    meaningful. SW's "Default Material" returns mass_g=0 (no density
    assigned). Call `set_material` first if the part has no material.

    Common autoparts uses:
        - Cotización (quoting): mass_g × material price/kg.
        - Lightening pass: measure mass before / after a vaciado, target
          a mass reduction without dropping below stiffness threshold.
        - Inertia for dynamic analysis: principal_moments_g_mm2.

    Example — quote a turned shaft:
        set_material("AISI 1045 Steel")
        props = get_mass_properties()
        cost = (props["mass_g"] / 1000) * 65.0  # MXN/kg
    """
    return _compact_floats(client.get_mass_properties())


@mcp.tool()
def get_bounding_box() -> dict:
    """Caja envolvente — overall axis-aligned bounding box of the active
    part OR assembly, in mm. Read-only — does not modify the document.

    Returns a dict in mm-native units (part frame):
        - min_mm (list[float], 3): [x, y, z] of the minimum corner.
        - max_mm (list[float], 3): [x, y, z] of the maximum corner.
        - size_mm (list[float], 3): [dx, dy, dz] overall extents
          (max − min). This is the part's bounding-box footprint.
        - center_mm (list[float], 3): [x, y, z] box center
          ((min + max) / 2).

    Unions the bounding boxes of every solid body, so multi-body parts
    report the combined envelope.

    Common autoparts uses:
        - Stock selection: size_mm tells you the minimum bar / plate
          / billet the part fits in.
        - Sanity check after a build: confirm the part's overall
          dimensions match what was intended BEFORE trusting the
          feature tree (cheap verification, no screenshot needed).
        - Nesting / fixturing envelope.

    Example — verify a plate's footprint:
        bbox = get_bounding_box()
        assert abs(bbox["size_mm"][0] - 100) < 0.5  # expected 100mm wide
    """
    return _compact_floats(client.get_bounding_box())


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

    if (measured_volume_mm3 is not None and expected_volume_mm3 is not None
            and expected_volume_mm3 > 0):
        ratio = measured_volume_mm3 / expected_volume_mm3
        result["volume"] = {
            "measured_mm3": measured_volume_mm3,
            "expected_mm3": expected_volume_mm3,
            "ratio": round(ratio, 4),
            "within_order_of_magnitude": 0.1 <= ratio <= 10.0,
        }

    caveats = [
        _bilingual(
            "La caja envolvente NO detecta: feature en ubicación incorrecta del "
            "mismo tamaño, topología incorrecta (sólido vs cascarón), ni errores "
            "que conservan el envolvente (p.ej. un cono corto compensado por un "
            "cuerpo más largo).",
            "Bounding box does NOT catch: a feature at the wrong location with "
            "matching size, wrong topology (solid vs shell), or errors that "
            "preserve the envelope (e.g. a too-short cone offset by a longer "
            "body).",
        ),
        _bilingual(
            "Chequeo ADVISORY: confirma tamaño general, no corrección completa. "
            "Mantén siempre revisión humana.",
            "ADVISORY check: confirms overall size, not full correctness. Always "
            "keep a human in the loop.",
        ),
    ]
    if "volume" in result and not result["volume"]["within_order_of_magnitude"]:
        caveats.insert(0, _bilingual(
            "Volumen fuera del rango de orden de magnitud — posible error de "
            "unidades (mm vs in) o feature faltante/sobrante.",
            "Volume outside order-of-magnitude band — possible unit error "
            "(mm vs in) or a missing/extra feature.",
        ))
    result["caveats"] = caveats

    fails = [a for a in per_axis if not a["pass"]]
    if all_pass:
        result["message"] = _bilingual(
            "Tamaño OK dentro de tolerancia.", "Size within tolerance.")
    else:
        worst = max(fails, key=lambda a: abs(a["delta_mm"]))
        result["message"] = _bilingual(
            f"FALLA de tamaño: esperado {worst['expected']}mm, medido "
            f"{worst['measured']}mm (Δ{worst['delta_mm']}mm > "
            f"±{worst['tol_mm']}mm) en {len(fails)} eje(s).",
            f"Size FAIL: expected {worst['expected']}mm, measured "
            f"{worst['measured']}mm (Δ{worst['delta_mm']}mm > "
            f"±{worst['tol_mm']}mm) on {len(fails)} axis(es).",
        )
    return result


@mcp.tool()
def verify_against_spec(
    expected_size_mm: list[float],
    tolerance_mm: float = 0.5,
    tolerance_pct: float = 1.0,
    expected_volume_mm3: float | None = None,
    match_by: str = "sorted",
) -> dict:
    """Verifica el TAMAÑO de la pieza construida contra el spec del dibujo.

    ADVISORY — el ÚNICO chequeo independiente de verdad-de-tierra en el loop:
    mide el sólido construido (get_bounding_box) y lo compara numéricamente,
    con tolerancia, contra las dimensiones que transcribiste del dibujo.
    Convierte el "se ve bien" visual sin dimensiones en una aserción dura de
    envolvente — atrapa la clase de error más común e invisible: forma
    correcta, tamaño equivocado.

    Args:
      expected_size_mm: tres extensiones esperadas [a, b, c] en mm, en
        CUALQUIER orden (con match_by="sorted").
      tolerance_mm: banda mínima por eje (default 0.5mm).
      tolerance_pct: banda relativa por eje; se usa max(mm, pct). Default 1%.
      expected_volume_mm3: opcional — chequeo de volumen SOLO de orden de
        magnitud (nunca cambia el veredicto; evita falsos positivos por
        chaflanes/redondeos legítimos). Útil para detectar errores de unidades.
      match_by: "sorted" (default, robusto a orientación) o "positional".

    Returns dict: {ok, verdict PASS/FAIL, per_axis (deltas), measured_size_mm,
    volume?, caveats[], message, bbox}. LEE los caveats: la caja NO ve features
    en ubicación incorrecta del mismo tamaño, topología incorrecta, ni errores
    que conservan el envolvente. Es un oráculo entre varios, no la corrección
    total.

    [en: Verify built-part SIZE against the drawing spec. Advisory — the first
    independent ground-truth check in the loop: measures the solid via
    get_bounding_box and asserts it against transcribed dims within tolerance,
    turning a dimensionless visual "match" into a hard envelope assertion.
    Catches the most common, most invisible failure: right shape, wrong size.
    Optional volume check is order-of-magnitude only (never flips the verdict).
    Read the caveats — bbox cannot see wrong-location, wrong-topology, or
    envelope-preserving errors.]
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
    """Capturar vistas — render the active part OR assembly to PNG
    screenshots so you can SEE the model and verify geometry. Read-only.

    ADVERTENCIA (privacidad): las capturas se ENVÍAN a la API de Claude.
    Un screenshot puede mostrar logos, números de parte OEM o
    geometría confidencial. Decisión de piloto: el cliente usa su
    propia API key y firma el flujo de datos. Usa esta herramienta
    consciente de eso. [en: screenshots are SENT to the Claude API;
    pixels are NOT redacted.]

    Cadence — render at CHECKPOINTS and at the END of a build, not after
    every feature: each call is one image per view (heavy tokens). Between
    features trust the cheap signals (mutator `receipt.feature_count`,
    batch `summary`); a final render before declaring a part done is
    mandatory (or bundle it via verify_build_report capture_view_names).
    Per-feature renders are for debugging a flaky build.

    Args:
        views: subset of ["iso", "front", "top", "right", "trimetric"].
            Default (None) = ["iso", "front", "top", "right"]. Unknown
            view name → ValueError (fail fast, no silent default).
        with_dims: accepted but a v1 NO-OP (dimension-annotation
            overlay needs a much larger surface). The param exists so
            the signature is stable. TODO(with_dims).
        section: optional {"plane": "front"|"top"|"right" (or Spanish UI
            name), "offset_mm": float} — render each view through a graphics
            CUT PLANE so INTERNAL cuts the outer silhouette hides (pockets,
            banded/saddle cuts, bores) become visible. offset_mm is signed
            from the standard plane (0 = through origin). Use this to diff
            against a drawing's SECTION view. Standard projections cannot
            show an occluded internal cut; for a purely internal feature an
            iso render proves nothing — also confirm it via list_faces.

    Returns a list: one inline image per requested view (Claude sees
    them directly), followed by a summary dict with the resolved
    `views`, the local PNG `paths`, `with_dims`, and a privacy `note`.

    Caveat: requires a part open in SolidWorks. Image bytes are NOT
    name-redacted (see ADVERTENCIA). Temp PNGs live in the OS temp dir
    and are read lazily when the result is serialized — they are not
    deleted by this tool.

    Example — verify a base plate before drilling:
        extrude_sketch(25.0)
        capture_views(views=["iso", "front"])   # eyeball it
        get_bounding_box()                       # confirm extents
    """
    paths = client.capture_views(views=views, with_dims=with_dims, section=section)
    # Token economy: cap each PNG's long edge before it ships to the API —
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
            "ADVERTENCIA: las capturas se envían a la API de Claude; "
            "los píxeles NO se redactan. [en: screenshots are sent to "
            "the Claude API; pixels are NOT redacted.]"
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
) -> dict:
    """Asistente de barrenos (Hole Wizard) — drill ONE standard ISO
    Metric hole on a face: tapped (con rosca) or counterbore (refrentado
    para tornillo socket).

    Junior workflow: "agrega un barreno M8 con rosca en esta cara,
    profundidad 15mm". Tool replaces manual drill-diameter lookup
    (ISO 273 / ISO 2306) — pass the fastener size and SW reads geometry
    from its Toolbox database.

    Args:
        hole_type: One of:
            - 'tap' (rosca): tapped (threaded) hole. Sizes M5–M12.
            - 'counterbore' (cilindro avellanado / refrentado): for
              socket-head cap screws (tornillo de cabeza cilíndrica con
              hueco hexagonal). Sizes M5–M10.
        size: ISO fastener nominal — 'M5','M6','M8','M10','M12' for tap;
            'M5','M6','M8','M10' for counterbore.
        face_centroid_mm: Face to drill into. Pass a centroid from
            list_faces() (matched within 0.01mm tolerance). The hole is
            placed at the face's local origin (where SW positions it by
            default).
        end_condition: 'blind' (depth-controlled, depth_mm required) or
            'through_all' (passes through the entire body, depth ignored).
        depth_mm: Hole depth for end_condition='blind'. Required if
            blind. For tapped holes, this is the FULL hole depth; SW
            computes thread depth from the toolbox.
        thread_class: ISO 965 thread tolerance class for tapped holes.
            Default '6H' (standard internal thread for steel/aluminum
            brackets). Ignored for counterbore.

    Returns dict with name (e.g. 'Taladro roscado M81' or 'Refrentado
    para tornillo con cabeza hueca de M81' on Spanish-locale SW), type
    'hole_wizard', and dimensions {'D1': diameter_mm, 'D2': depth_mm}.

    Caveat (v1 limitations):
    1. Requires SOLIDWORKS Toolbox add-in to be loaded. If not, raises
       a clean error pointing to Herramientas > Complementos.
    2. Single hole per call at the face's centroid. For multi-hole
       patterns (e.g. 4 corner mounting holes), use add_bolt_circle
       (clearance) or call hole_wizard once per distinct face. Multi-
       position via sketch points is deferred to a later batch.
    3. Clearance through-holes are NOT supported in v1 — SW's swWzdHole
       API path silently rejects all FTI/SSize combinations on this
       binding. Use add_bolt_circle (clearance, multi-position) or
       extrude_cut on a sketched circle for clearance holes.
    4. End-face guard: rejects a centroid that isn't on the bbox extreme
       along the face normal (a stale `list_faces` centroid), and a
       post-call bbox-shrink check auto-`undo`s + raises if the hole
       consumed more than the requested depth — a known HoleWizard5
       surprise on the end face of a multi-step shaft. Workaround there:
       `add_drill_pattern` or `extrude_cut` on the end face.

    Example — single M8 tap on a 50×50 mounting face:
        faces = list_faces()
        top = max((f for f in faces if f['normal'][2] > 0.9),
                  key=lambda f: f['centroid_mm'][2])
        hole_wizard('tap', 'M8',
                    face_centroid_mm=top['centroid_mm'],
                    end_condition='blind', depth_mm=15.0)

    Example — M6 counterbore for a socket-head cap screw:
        hole_wizard('counterbore', 'M6',
                    face_centroid_mm=top['centroid_mm'],
                    end_condition='blind', depth_mm=8.0)
    """
    feature = client.hole_wizard(
        hole_type=hole_type,
        size=size,
        face_centroid_mm=face_centroid_mm,
        end_condition=end_condition,
        depth_mm=depth_mm,
        thread_class=thread_class,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def sweep_sketch(
    profile_sketch_name: str,
    path_sketch_name: str,
    merge: bool = True,
) -> dict:
    """Barrido (sweep) — sweep a closed profile sketch along a path
    sketch to make a boss feature.

    Standard autoparts use: tubos (tubes / pipes following a curved
    path), juntas / empaques (gaskets — closed-loop path), guías de
    cable (cable routes), cordones de soldadura (weld beads along an
    edge), perfiles extruidos curvos.

    Args:
        profile_sketch_name: Name of the CLOSED profile sketch (e.g.
            'Croquis1' for a circle to make a tube). Created via
            create_sketch + create_circle / create_rectangle / etc.
            Must be a closed contour.
        path_sketch_name: Name of the PATH sketch (e.g. 'Croquis2'
            for the route the profile follows). Open or closed paths
            both work. Created via create_sketch + create_line /
            create_arc / etc. on a plane perpendicular (or tangent)
            to the profile's plane at the path start.
        merge: True (default) merges with existing solid material it
            touches. False keeps the swept body separate (multi-body).

    Returns Feature (name='Barrido{n}', type='boss_sweep',
    dimensions={}). Sweeps don't have parametric D1/D2 in v1 — the
    geometry is fully driven by the two sketches.

    Caveat (v1): the two sketches must already exist as separate
    features in the tree. Profile and path can't be the same sketch.
    Advanced options (twist, guide curves, thin-feature, circular-
    profile shortcut) are NOT exposed in v1; defaults are: follow-
    path orientation, no twist, no guide curves.

    Example — Ø6mm tube along an L-shaped path:
        # Profile: 6mm-radius circle on Front plane at origin
        create_sketch('front')
        create_circle(0, 0, 3)            # Croquis1
        # Path: L-shape on Top plane
        create_sketch('top')
        create_line(0, 0, 0, 50)
        create_line(0, 50, 50, 50)        # Croquis2
        sweep_sketch('Croquis1', 'Croquis2')
    """
    feature = client.sweep_sketch(
        profile_sketch_name=profile_sketch_name,
        path_sketch_name=path_sketch_name,
        merge=merge,
    )
    return _feature_to_dict(feature)


@mcp.tool()
@_with_receipt
def sweep_cut(
    profile_sketch_name: str,
    path_sketch_name: str,
) -> dict:
    """Cortar por barrido — sweep cut: subtract a swept-profile-along-
    path volume from existing material.

    Standard autoparts use: ranuras curvas (curved grooves), canales
    de aceite (oil channels along a contour), perfiles de fresado
    (milling tool paths simulated as cuts), recortes ergonómicos
    siguiendo un perfil.

    Args:
        profile_sketch_name: Closed profile sketch name (e.g.
            'Croquis1' for the cross-section of the cut).
        path_sketch_name: Path sketch name. Must be a different sketch
            than the profile.

    Returns Feature (name='CortarBarrido{n}', type='cut_sweep',
    dimensions={}).

    Caveat (v1): same constraints as sweep_sketch.

    Example — 2mm-wide groove following a curved path on a plate:
        # Profile: 2x4mm rectangle on Front
        create_sketch('front')
        create_rectangle(-1, 0, 1, 4)     # Croquis1
        # Path: arc on the plate's top face, then sweep_cut
        create_sketch_on_face([...])
        create_arc(...)                    # Croquis2
        sweep_cut('Croquis1', 'Croquis2')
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
#      (corner-to-corner rectangle). Composites translate junior-designer
#      vocabulary into SW operations.
#   4. Docstrings use Spanglish CAD terminology (vaciado, barreno, saliente,
#      configuración) consistent with how Mexican autoparts juniors actually
#      describe their work.
# =============================================================================


# Bore lookups for add_drill_pattern. Tap / clearance / CBORE-through-bore
# diameters live with the rest of the ISO hole data in solidworks.py
# (`_ISO_HOLE_BORE_MM`); here we only declare CBORE-specific recess
# geometry (ISO 4762 socket-head cap screw head dims) and the v1
# hole-type allowlist.
_DRILL_PATTERN_VALID_TYPES = ("tap", "clearance", "counterbore")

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
    """Hacer un vaciado rectangular en una sola operación.

    Junior workflow: "agrégame un vaciado de 30x20mm centrado en (50, 30)
    de la cara frontal, 5mm de profundidad". Composes:
        create_sketch(plane) -> create_rectangle(corners) -> extrude_cut

    Args:
        plane: Sketch plane — "front"/"top"/"right" (English) or
            "Alzado"/"Planta"/"Vista lateral" (Spanish), or a custom
            "Plano1" returned by create_reference_plane.
        center_x_mm, center_y_mm: Center of the pocket in sketch coords.
        width_mm: Pocket extent in the sketch's X direction. Must be > 0.
        height_mm: Pocket extent in the sketch's Y direction. Must be > 0.
        depth_mm: Cut depth. Required positive when end_condition="blind";
            ignored when end_condition="through_all".
        end_condition: "blind" (fixed depth) or "through_all" (through
            the entire body). Default "blind".
        reverse_direction: Flip the cut direction. The plane-anchored
            default cuts toward the SW-default side of the sketch plane; if
            the parent body sits on the OTHER side the pocket cuts into air
            and extrude_cut returns None — pass True to correct it (same
            escape hatch as extrude_cut's reverse_direction).
        target_bodies: Restrict the cut to these body names (from
            get_active_part_info "bodies"). None (default) lets SW cut every
            body the pocket intersects — pass a list to keep a through cut
            from punching unintended bodies in a multi-body part.

    Returns the resulting Cut-Extruir Feature info.

    Example — 30x20mm pocket 5mm deep, centered on origin of Front plane:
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


def _eval_dim_expression(
    expr: float | int | str,
    variables: dict[str, float] | None,
    *,
    context: str = "value",
) -> float:
    """Evaluate a dimension value: a literal number, or a string arithmetic
    expression over `variables` (e.g. "A-29", "B/2").

    The grammar is deliberately tiny — NOT a general eval: numbers, variable
    names, + - * /, unary +/-, and parentheses. Anything else (calls,
    attributes, comparisons, strings...) raises ValueError naming the
    offending construct. Division by zero and non-finite results raise too.
    """
    import ast
    import math

    if isinstance(expr, bool):
        raise ValueError(f"{context}: expected a number or expression; got {expr!r}")
    if isinstance(expr, (int, float)):
        return float(expr)
    if not isinstance(expr, str):
        raise ValueError(
            f"{context}: expected a number or expression string; got {expr!r}"
        )
    text = expr.strip()
    if not text:
        raise ValueError(f"{context}: empty expression string")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"{context}: invalid expression {expr!r}: {e}") from None

    def _ev(node) -> float:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(
                    f"{context}: non-numeric constant {node.value!r} in {expr!r}"
                )
            return float(node.value)
        if isinstance(node, ast.Name):
            if not variables or node.id not in variables:
                known = sorted(variables) if variables else []
                raise ValueError(
                    f"{context}: unknown variable {node.id!r} in {expr!r}; "
                    f"variables provided: {known!r}"
                )
            v = variables[node.id]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(
                    f"{context}: variable {node.id!r} must be a number; got {v!r}"
                )
            return float(v)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = _ev(node.operand)
            return -val if isinstance(node.op, ast.USub) else val
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
        ):
            left, right = _ev(node.left), _ev(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if right == 0.0:
                raise ValueError(f"{context}: division by zero in {expr!r}")
            return left / right
        raise ValueError(
            f"{context}: expression {expr!r} uses an unsupported construct "
            f"({type(node).__name__}); only numbers, variable names, "
            "+ - * / and parentheses are allowed"
        )

    value = _ev(tree.body)
    if not math.isfinite(value):
        raise ValueError(
            f"{context}: expression {expr!r} evaluated to non-finite {value!r}"
        )
    return value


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
    """Perfil cerrado — construye un croquis a partir de UNA lista ordenada de
    segmentos (líneas y arcos) en UNA sola llamada, en vez de ~16 create_line/
    create_arc sueltas. Valida que el lazo cierre ANTES de tocar SolidWorks
    (un perfil abierto mata la extrusión silenciosamente), luego dibuja todo y
    deja el croquis ABIERTO para que añadas cotas/relaciones y extruyas.

    Uso típico CSWA Tool Block: pasa el outline completo (lados + chamfers
    rectos + arcos R10/R20) como `segments`; el croquis queda listo para
    add_sketch_relation / add_sketch_dimension / add_sketch_fillet y luego
    extrude_sketch.

    [en: Closed profile — build a sketch from ONE ordered list of segments
    (lines + arcs) in a single call instead of ~16 separate primitives.
    Validates the loop closes BEFORE any SW call (an open loop silently kills
    the extrude), then draws it and leaves the sketch OPEN to constrain.]

    Args:
        plane: sketch plane ("front"/"top"/"right", Spanish aliases, or a
            reference-plane name).
        segments: ordered loop. Each item is either
            {"type":"line", "x1","y1","x2","y2"} or
            {"type":"arc", "cx","cy","radius_mm","start_angle_deg",
             "end_angle_deg","direction"("ccw"|"cw", default "ccw")}.
            Each segment's end must meet the next segment's start.
        close: if True (default), auto-add a closing line from the last
            endpoint back to the first start when there's a gap. If False and
            the loop isn't closed, raises.
        name_hint: optional; reserved for future naming. Currently unused.
        exact: if True (default), draw the loop in SolidWorks' exact mode
            (ISketchManager.AddToDB) — segments land at their exact input
            coordinates with NO automatic-relation inference, so the profile
            does NOT drift 1-3 mm (and mass several %) as SW relaxes inferred
            relations. This is the fix for the CSWA Tool Block drift: a true-arc
            profile builds at the exact intended bbox and mass instead of
            drifting by mm and grams. Pass exact=False ONLY if you deliberately
            want SW to infer horizontal/vertical/tangent relations for later
            parametric editing (and accept the drift). Best-effort: if the
            driver can't toggle exact mode it falls back to inference-on.
        variables: optional dict para coordenadas paramétricas — cualquier
            coordenada de segmento puede ser un STRING como "A-29" o "B/2"
            evaluado contra este dict (solo números, variables, + - * / y
            paréntesis). Variante nueva = misma llamada con otro `variables`.

    Returns {sketch_name, plane, segment_count, closed, vertices}. The sketch
    is left OPEN — add relations/dimensions, then extrude_sketch.

    NOTE: call-count atomic, not SW-transactional — the up-front loop
    validation is the guardrail against a half-drawn open profile.

    Related: create_sketch + create_line/create_arc (the primitives this
    composes); add_sketch_relation / add_sketch_dimension (constrain it after).
    """
    import math

    if not plane or not str(plane).strip():
        raise ValueError("plane must be a non-empty string")
    segments = _resolve_profile_segments(segments, variables)
    if not isinstance(segments, list) or len(segments) < 3:
        raise ValueError(
            f"segments must be a list of at least 3 entries; got {segments!r}"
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
    holes = client.extrude_cut(end_condition="through_all")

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
    """Crear un saliente cilíndrico (con barreno opcional pasante).

    Junior workflow: "agrega un saliente de O40mm x 8mm en el centro,
    con barreno O20mm". Composes a sketch+circle+extrude_sketch for the
    boss, plus an optional sketch+circle+extrude_cut for the through bore.

    Args:
        plane: Sketch plane the boss sits on. Same name conventions as
            build_rectangular_pocket.
        center_x_mm, center_y_mm: Boss center in sketch coords.
        outer_diameter_mm: Outer diameter of the boss cylinder. > 0.
        height_mm: Boss extrusion height (positive).
        bore_diameter_mm: If set, drills a through-bore at the boss
            centerline. Must be > 0 and < outer_diameter_mm. The bore is
            colinear with the boss by construction (same sketch plane,
            same center coords).
        reverse_extrude: If True, the boss grows opposite the SW-default
            direction along the sketch plane normal. Useful when the
            boss should sit on the opposite side of the parent body.
        bore_target_bodies: Restrict the through-bore to these body names
            (from get_active_part_info "bodies"). None (default) lets SW cut
            every body the bore intersects — pass [the boss/parent body] to
            stop the through_all bore from punching unintended bodies in a
            multi-body / multi-wall part (the caveat below).

    Returns: {"boss": Feature info, "bore": Feature info | None}.

    Caveat: the bore (when requested) goes "through_all" so it punches
    through everything in its path unless bore_target_bodies scopes it.
    For blind bores, call extrude_cut separately after this composite.

    Example — bearing seat O40mm x 8mm with O20mm through-bore on Top plane:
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
        bore = client.extrude_cut(
            end_condition="through_all", target_bodies=bore_target_bodies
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
    """Agregar un círculo de pernos — N barrenos en círculo, en una operación.

    Composes a single sketch with N circles placed at (cx + r·cos θ,
    cy + r·sin θ) plus one extrude_cut. Sketch-based (not feature-pattern-
    based) so it works for any center position — not restricted to
    origin-centered geometry.

    Args:
        plane: Sketch plane. Same name conventions as other composites.
        center_x_mm, center_y_mm: Center of the bolt circle in sketch coords.
        circle_diameter_mm: Diameter of the bolt circle (the imaginary
            circle the BOLT CENTERS sit on — NOT the individual hole
            diameter). Must be > 0 and > hole_diameter_mm.
        hole_count: Total number of holes (3..24 typical). Must be >= 3.
        hole_diameter_mm: Individual through-hole diameter. Must be > 0
            and < circle_diameter_mm.
        angle_offset_deg: Rotation of the first hole from the +X axis.
            Default 0 = first hole on the +X side. Useful for aligning
            bolt patterns to existing geometry.
        end_condition: "through_all" (default) or "blind" with depth_mm.
        depth_mm: Required when end_condition="blind".
        reverse_direction: Flip the cut direction (escape hatch for when the
            parent body sits on the opposite side of the sketch plane and the
            holes would cut into air). Same semantics as extrude_cut.
        target_bodies: Restrict the cut to these body names (from
            get_active_part_info "bodies"); None lets SW cut every body the
            holes intersect — pass a list to scope a through pattern in a
            multi-body part.

    Returns the resulting Cut-Extruir Feature info (single feature for
    all N holes — they share one sketch).

    Caveat: NOT parametric. Changing hole_count requires deleting the
    feature and re-running the composite. For parametric counts use
    create_reference_axis + circular_pattern (origin-only axes for now).

    Example — 6-bolt M8 clearance (8.5mm) on a O60mm bolt circle, Top plane:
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
    """Crear una familia de configuraciones cambiando una sola dimensión.

    Junior workflow: "crea las configuraciones Corto/Mediano/Largo con
    longitudes 80/120/160mm". Composes (create_config + activate +
    modify_dimension) once per variant + a single save at the end.

    Args:
        feature_name: Name of the feature carrying the dimension (e.g.
            "Saliente-Extruir1"). Must exist in the active part.
        dimension_name: Name of the dimension on that feature (e.g. "D1").
            Must exist in the feature's dimensions dict.
        variants: Mapping from configuration name → new dimension value
            (mm). Non-empty, all values > 0.
        parent_config: Parent configuration for the new variants (empty =
            root). Same value passed to create_configuration for each.
        activate_at_end: Optional name of the variant to activate after
            creation. None = leave the active config wherever it landed
            after the loop. Must be a key of `variants` if provided.

    Returns: {"created": [variant names in iteration order],
              "active_at_end": name | None}.

    Caveat: If the loop fails partway through (e.g. modify_dimension
    raises on variant #2), the part is left with the configurations that
    were created up to that point. v1 surfaces the error with partial-
    state info so the user can manually delete_configuration to clean
    up. Auto-rollback isn't attempted (deletion is deferred by design
    per CLAUDE.md).

    Example — 3-variant length family:
        build_variant_family(
            "Saliente-Extruir1", "D1",
            {"Corto": 80.0, "Mediano": 120.0, "Largo": 160.0},
            activate_at_end="Mediano",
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


@mcp.tool()
def break_all_edges(
    distance_mm: float = 0.5,
    angle_deg: float = 45.0,
    min_edge_length_mm: float = 1.0,
    body_name: str | None = None,
    include_arcs: bool = True,
) -> dict:
    """Desbarbar todas las aristas — chamfer every edge (linear and
    circular by default).

    Universal edge-break for autoparts: every machined drawing calls out
    edge breaks per ISO 13715, every Tier 1 customer requires deburred
    edges before assembly. This composite implements "achaflana todo" /
    "desbarbar todo" in one call instead of three (list_edges + filter
    + chamfer).

    Args:
        distance_mm: Chamfer leg length. Default 0.5mm — typical
            machined-edge deburr. Use 0.3mm for fine deburr or 1.0mm
            for noticeable lead-ins.
        angle_deg: Angle from reference face. Default 45° (autoparts
            standard for ~99% of cases).
        min_edge_length_mm: Skip linear edges shorter than this. Default
            1.0mm — filters tiny sub-edges left over from prior
            fillet/chamfer features. Circular edges (arc / circle) skip
            this filter — their `length_mm` is the chord length and
            isn't meaningful for the deburr decision.
        body_name: If given, only chamfer edges of that body. Else
            enumerate all solid bodies in the active part.
        include_arcs: If True (default), include arc and circle edges
            in the chamfer set. Required for round autoparts (rines,
            cubos, discos de freno, engranes) where every edge is
            circular. Set False for the legacy linear-only behavior.

    Returns:
        {
          "feature": {"name": "Chaflán1", "type": "chamfer", "dimensions": {...}},
          "edges_chamfered": int,
        }

    Caveat: NOT parametric — re-running with different distance_mm
    requires deleting the feature first. After break_all_edges runs,
    the part has many short sub-edges from the chamfer; calling
    fillet_all_edges next will re-process those unless min_edge_length_mm
    filters them out. Recommend using only one edge-break tool per part.

    Example — standard 0.5mm × 45° deburr on every edge:
        break_all_edges()

    Example — heavy 1mm × 45° on a single body in a multi-body part:
        break_all_edges(distance_mm=1.0, body_name="Saliente-Extruir2")

    Example — strict linear-only deburr (skip circular edges):
        break_all_edges(include_arcs=False)
    """
    _require_positive("distance_mm", distance_mm)
    if not (0 < angle_deg < 90):
        raise ValueError(f"angle_deg must be in (0, 90); got {angle_deg}")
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
    """Redondear todas las aristas — fillet every edge (linear and
    circular by default).

    Universal edge softening for autoparts: cast/forged parts get
    transition radii (ISO 8062), structural brackets get stress-relief
    fillets, plastic injection-molded parts need rounded edges. This
    composite implements "redondea todo" in one call.

    Args:
        radius_mm: Fillet radius. Default 1.0mm — typical machined-edge
            softening. Use 2-5mm for cast-part transitions, R = 0.5-1.5
            × wall_thickness for plastic ribs.
        tangent_propagation: If True (default), SW propagates the
            fillet along tangent-continuous neighboring edges, producing
            one smooth filleted region for rows of co-linear edges.
            Pass False for strict per-edge fillets (each edge gets its
            own region). True is what most "redondea todo" intents mean.
        min_edge_length_mm: Skip linear edges shorter than this.
            Default 1.0mm. Circular edges (arc / circle) skip this
            filter — their `length_mm` is the chord length and isn't
            meaningful for the softening decision.
        body_name: If given, only fillet edges of that body.
        include_arcs: If True (default), include arc and circle edges
            in the fillet set. Required for round autoparts (rines,
            cubos, discos de freno, engranes) where every edge is
            circular. Set False for the legacy linear-only behavior.

    Returns:
        {
          "feature": {"name": "Redondeo1", "type": "fillet", "dimensions": {...}},
          "edges_filleted": int,
        }

    Caveat: NOT parametric — re-radiusing requires deleting the feature.
    With tangent_propagation=True, SW collapses adjacent edges into one
    filleted region; the resulting feature may show fewer "branches"
    than edges_filleted in the SW UI tree.

    Example — soften every edge of a bracket at R=1mm:
        fillet_all_edges()

    Example — large R=5mm transition on cast housing, no tangent prop:
        fillet_all_edges(radius_mm=5.0, tangent_propagation=False)

    Example — strict linear-only fillet (skip circular edges):
        fillet_all_edges(include_arcs=False)
    """
    _require_positive("radius_mm", radius_mm)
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
    """Patrón de barrenos (drill pattern) — drill N holes at specified
    positions using ISO Metric standards.

    Junior workflow: "drill 4 M8 tapped holes in the corners of this
    plate, 15mm deep". Builds the equivalent of N hole_wizard calls in
    one go, with bore diameters from ISO 2306 (tap), ISO 273 (clearance),
    ISO 4762 (counterbore for socket-head cap screws).

    Args:
        hole_type: 'tap' (rosca / threaded), 'clearance' (paso para
            perno / pass-through), 'counterbore' (refrentado / recess
            for socket-head cap screws).
        size: ISO M5–M12 nominal. Tap + clearance accept M5/M6/M8/M10/M12;
            counterbore accepts M5/M6/M8/M10 (M12 not in v1).
        positions_mm: List of [x_mm, y_mm] points in the plane/face local
            frame. Minimum 1 point. No duplicates within 0.01mm.
        plane: Plane name — 'front'/'top'/'right' (lowercase English),
            Spanish UI ('Alzado'/'Planta'/'Vista lateral'), or a
            user-created plane ('Plano1'). Mutually exclusive with
            face_centroid_mm.
        face_centroid_mm: Face centroid from list_faces() — mutually
            exclusive with plane. Use this for face-anchored drilling
            (e.g. mounting holes on a body's top face).
        end_condition: 'blind' (depth-controlled, depth_mm required) or
            'through_all' (passes through the body, depth ignored).
        depth_mm: Hole depth for blind. Required if end_condition='blind'.
        counterbore_depth_mm: CBORE recess depth (only for hole_type=
            'counterbore'). Defaults to ISO 4762 head height for the
            size (M5→5, M6→6, M8→8, M10→10).

    Returns dict:
        feature_names: 1 entry for tap/clearance, 2 for counterbore
            (the bore + the recess).
        hole_count: number of holes drilled.
        hole_diameter_mm: bore diameter (from ISO lookup).
        counterbore_diameter_mm: only for counterbore (else None).
        counterbore_depth_mm: actual depth used (else None).

    Caveat (v1): holes show as 'Cortar-Extruir' features in the SW
    feature tree, NOT as 'Taladro roscado' / 'Refrentado' Hole Wizard
    features. No cosmetic threads (rosca visualization). For a single
    hole with proper Hole Wizard styling + cosmetic threads, use
    hole_wizard directly. This composite is for multi-position patterns
    where hole_wizard's single-hole-per-call limit makes it impractical.

    Example — 4× M8 tap holes in a 50x50 plate's corners:
        add_drill_pattern(
            'tap', 'M8',
            positions_mm=[[10, 10], [40, 10], [10, 40], [40, 40]],
            plane='front',
            end_condition='blind',
            depth_mm=15,
        )

    Example — 2× M6 counterbore on the top face of an existing body:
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
        _HOLE_WIZARD_SIZES_TAP if hole_type in ("tap", "clearance")
        else _HOLE_WIZARD_SIZES_COUNTERBORE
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


# Step count cap for build_stepped_shaft. Real autoparts shafts rarely exceed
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
    """Flecha escalonada — build a stepped (multi-diameter) cylindrical
    shaft in one call. Standard turned-part workflow for autoparts:
    flechas de transmisión, bujes con escalones, poleas, ejes de salida.

    Junior workflow: "una flecha de Ø10×20, luego Ø20×30, luego Ø15×15".
    Composes:
        create_reference_axis(front, top)   -> X axis through origin
        create_sketch("front")              -> profile in XY plane
        create_line × N                     -> stepped half-silhouette
        revolve_sketch(axis_name)           -> boss-revolve

    Args:
        diameters_mm: List of step diameters in mm. One per step.
            Must be 1..20 entries, all > 0. v1 has no taper — each step
            is a pure cylinder of constant diameter.
        lengths_mm: List of step lengths in mm. Same length as
            diameters_mm. All > 0.
        angle_deg: Sweep angle in (0, 360]. Default 360 = full
            revolution. Partial angles produce a sector (useful for
            cams or half-housings).
        merge: True (default) merges with adjacent solid material.
            False keeps the shaft as a separate body (multi-body
            modeling).

    Returns dict:
        name, type, dimensions: Standard Feature info from
            revolve_sketch (type='boss_revolve', D1=angle_deg).
        axis_name: The "Eje{N}" reference axis created. Reusable in
            circular_pattern or further revolve calls.
        step_count, total_length_mm, max_diameter_mm: Computed
            metadata for the LLM to verify against intent.

    Caveat (v1 orientation): the shaft always grows along the +X
    world axis from the origin, sketched on the Front plane. To
    orient differently, use revolve_sketch directly with a custom
    axis + sketch plane.

    Caveat (transitions): each step is a square shoulder (no
    fillet/chamfer between steps). Post-process with fillet/chamfer
    on the resulting edges if smoother transitions are needed.

    Caveat (no taper): each step is a pure cylinder. For tapered
    shafts (e.g. transmission shafts with conical sections), use
    revolve_sketch with a triangular profile section.

    Example — 3-step pulley shaft:
        build_stepped_shaft(
            diameters_mm=[10, 20, 15],
            lengths_mm=[20, 30, 15],
        )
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
    eje = client.create_reference_axis("front", reference_2="top")
    client.create_sketch("front")
    # Draw profile segments. Closing segment from last vertex back to (0,0)
    # lies on the rotation axis itself — SW accepts axis-coincident edges.
    closed_path = vertices + [vertices[0]]
    for (x1, y1), (x2, y2) in zip(closed_path, closed_path[1:]):
        if abs(x2 - x1) < 1e-9 and abs(y2 - y1) < 1e-9:
            continue  # skip degenerate zero-length segments
        client.create_line(x1, y1, x2, y2)
    feature = client.revolve_sketch(
        axis_name=eje["name"],
        angle_deg=angle_deg,
        merge=merge,
    )
    return {
        "name": feature.name,
        "type": feature.type,
        "dimensions": feature.dimensions,
        "axis_name": eje["name"],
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
    """Saliente roscado — cylindrical boss with a centered tap hole, in
    one call. Standard autoparts pattern: torres roscadas en carcasas
    (threaded posts on housings), salientes para tornillos, mounting
    bosses on stamped/cast brackets, sensor mounts.

    Junior workflow: "agrega un saliente roscado M8 en el centro,
    Ø20mm × 12mm de altura, rosca 10mm". Composes:
        outer disk    -> extrude_sketch  (the boss body)
        tap hole      -> extrude_cut    (ISO 2306 tap-drill diameter)

    Args:
        plane: Sketch plane — "front"/"top"/"right" (English) or
            "Alzado"/"Planta"/"Vista lateral" (Spanish), or a custom
            "Plano1" returned by create_reference_plane.
        center_x_mm, center_y_mm: Boss center in sketch coords.
        outer_diameter_mm: Boss OD. Must be > 0 and > tap-drill
            diameter (the boss must have a wall around the tap).
        height_mm: Boss extrusion height. Must be > 0.
        thread_size: ISO Metric — 'M5' | 'M6' | 'M8' | 'M10' | 'M12'.
            The tap-drill diameter is looked up from ISO 2306 coarse-
            pitch (M5 → 4.2, M6 → 5.0, M8 → 6.8, M10 → 8.5, M12 → 10.2).
        thread_depth_mm: Tap depth in mm. Default = 0.8 × height_mm
            (leaves 20% of the boss as solid base — typical for cast/
            machined bosses). Must be ≤ height_mm if blind.
        end_condition: 'blind' (depth-controlled, default) or
            'through_all' (passes through the boss + any material below).
        reverse_extrude: If True, the boss grows opposite the SW-default
            direction along the sketch plane normal. Useful when the boss
            should sit on the opposite side of the parent body.
        tap_target_bodies: Restrict the tap cut to these body names (from
            get_active_part_info "bodies"); None lets SW cut every body the
            tap intersects. Pass [the boss/parent body] to keep a
            through_all tap from punching unintended bodies below it.

    Returns dict:
        boss: Feature info for the cylinder (type=boss_extrude).
        tap_hole: Feature info for the tap (type=cut_extrude).
        thread_size, tap_drill_diameter_mm, thread_depth_mm: echo
            back the standard data for LLM verification.

    Caveat (v1): the tap hole shows as a 'Cortar-Extruir' feature, NOT
    a 'Taladro roscado' Hole-Wizard feature. No cosmetic threads
    (rosca visualization). For a Hole-Wizard tap with cosmetic
    threads, use hole_wizard directly on the boss face after building
    the boss with build_flange_boss.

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
    if thread_size not in _HOLE_WIZARD_SIZES_TAP:
        raise ValueError(
            f"thread_size {thread_size!r} not supported; "
            f"allowed: {list(_HOLE_WIZARD_SIZES_TAP)}"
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
    if end_condition == "blind":
        tap_hole = client.extrude_cut(
            depth_mm=actual_depth_mm,
            end_condition="blind",
            target_bodies=tap_target_bodies,
        )
    else:
        tap_hole = client.extrude_cut(
            end_condition="through_all", target_bodies=tap_target_bodies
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
    """Soporte / bracket en L — L-shaped autoparts bracket with bolt
    holes on each leg, in one call.

    Junior workflow: "soporte L para fijar el sensor a la carcasa,
    50×80×40mm con 2 barrenos M8 en cada cara". Wraps the
    extrude-L-profile + face-anchored-cut flow into one call. The
    most-common stamped autopart in the Mexican PYME shop floor.

    Composes:
        create_sketch("front") + 6×create_line  -> L-profile
        extrude_sketch(width)                   -> L body
        create_sketch_on_face × 2 + create_circle×N + extrude_cut × 2
                                                -> bolt holes through each leg

    Args:
        leg1_length_mm: Length of the first leg (vertical leg in the
            standard orientation). Must be > 2×thickness_mm.
        leg2_length_mm: Length of the second leg (horizontal leg).
            Must be > 2×thickness_mm.
        width_mm: Bracket depth (out-of-page in side view). Must be > 0.
        thickness_mm: Wall thickness — same for both legs. Default 5mm
            (typical stamped-steel autopart).
        leg1_bolt_count: Number of bolt holes through leg 1. 0..6.
            0 = no bolts on this leg (one-sided bracket). Default 2.
        leg2_bolt_count: Same for leg 2. Default 2.
        bolt_hole_diameter_mm: Through-hole diameter for each bolt.
            Default 8.5mm = ISO 273 medium fit for M8.
        bolt_hole_inset_mm: Distance from leg edge to first/last bolt
            center (mm). Default 15. Constraint: 2×inset +
            bolt_hole_diameter must fit in each leg's length.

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

    Caveat (no inside fillet): the inside corner of the L is sharp.
    For stress relief, post-process with `fillet` on the inside-corner
    edge (use list_edges to find it) — typical R = 1×thickness.

    Example — autoparts wall-bracket 60×80mm × 40 wide × 4mm thick,
    M6 bolts, 2 per leg:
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
    """Cuñero — DIN 6885-style axial keyway cut into a shaft end.

    Junior workflow: "agrega un cuñero al extremo izquierdo de la flecha,
    ancho 6mm, largo 20mm, profundidad 3mm, 5mm adentro del extremo".
    Operates on the active part — assumes a shaft along world X already
    exists (typically just built with `build_stepped_shaft`). Composes:
        create_reference_plane("top", offset = D/2)  -> tangent plane on
                                                        top of the shaft
        create_sketch(<new plane name>)               -> slot sketch
        create_slot(...)                              -> keyway profile
        extrude_cut(depth, reverse_direction=True)    -> cut INTO body

    CRITICAL — `reverse_direction=True` is non-obvious here. The default
    extrude_cut direction goes AWAY from the body for offset-plane
    sketches: the tangent plane's outward normal is +Y, but the shaft
    body is below the plane at Y < D/2. reverse_direction=True flips the
    cut so it removes material going from the plane DOWN into the shaft.
    Without it the cut is a no-op (cuts empty space above the cylinder).

    Args:
        end: "start" (the X=0 end — keyway sits at axial_offset from the
            min-X face) or "end" (the far +X end — keyway sits at
            axial_offset from the max-X face). End position resolved
            best-effort via get_bounding_box on the active part.
        diameter_at_end_mm: Diameter of the shaft at the end being cut.
            Used to compute the tangent-plane offset (= D/2). Must be
            greater than `keyway_depth_mm + 1.0` (need at least 1mm of
            remaining material below the cut).
        keyway_width_mm: Slot width perpendicular to the shaft axis.
            Standard DIN 6885 widths (Ø range → width): Ø6-8 → 3mm,
            Ø10-12 → 4mm, Ø13-17 → 5mm, Ø18-22 → 6mm, Ø22-30 → 8mm,
            Ø30-38 → 10mm. Default 5mm (covers Ø13-17).
        keyway_length_mm: Slot total axial length (including rounded
            ends). Must be greater than width (slot is rectangle + 2
            semicircles; degenerate when length ≤ width). Default 15mm.
        keyway_depth_mm: Cut depth from the shaft surface inward.
            Standard ~D/8 for power transmission. Default 2.5mm.
        axial_offset_from_end_mm: Distance from the shaft end face to
            the nearest slot edge. Default 5mm (typical clearance for
            keystock insertion).

    Returns dict:
        cut: Feature info for the extrude_cut (cut_extrude).
        plane: Plane dict (name, parent_plane, offset_mm) for the
            tangent reference plane.
        input echoes (end, diameter_at_end_mm, keyway_*_mm,
            axial_offset_from_end_mm).
        keyway_start_x_mm, keyway_end_x_mm: DERIVED — world-X positions
            of the slot edges. Use these to verify the cut landed where
            you intended.
        shaft_bbox_mm: {"min", "max", "size"} — the bbox we resolved
            the axial position from. Reported so the caller can audit
            the best-effort end resolution (multi-feature parts — shaft
            plus flange disk, end cap, etc. — may have bbox X-extremes
            that aren't the shaft tip).
        warning: present (string) ONLY if the resolved keyway overlaps
            the bbox extent — non-fatal, surfaces the question to the
            caller without raising.

    Caveat (orientation): assumes shaft axis = world +X, shaft cross-
    section centered on Y=Z=0. This matches build_stepped_shaft's
    contract. For shafts in arbitrary orientation, use the primitive
    chain (create_reference_plane → create_sketch → create_slot →
    extrude_cut(reverse_direction=True)) directly.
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
    shaft_length = x_max - x_min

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
    summary needs the headline only — typically the first sentence in Spanish or
    English. Falls back to "(sin descripción)" when the registry holds an empty
    description.
    """
    if not text:
        return "(sin descripción) [en: (no description)]"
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
            "header_es": str,
            "header_en": str,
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
        "header_es": _CATALOG_HEADER_ES,
        "header_en": _CATALOG_HEADER_EN,
        "tools": tools_summary,
    }


def _format_instructions(catalog: dict) -> str:
    """Format the MCP `initialize` preamble (sent once per session).

    Spanish header + sharp directives (reuse-first, edit-first, vocabulary,
    automation-first focus). Tool inventory is fetched on demand via
    `list_capabilities()`.
    """
    lines = [catalog["header_es"], ""]
    lines.append(
        "Pieza NUEVA solicitada -> primero '¿ya hicimos algo así?': si hay "
        "carpeta indexada (o el usuario puede nombrarla), `query_part_library` "
        "antes de modelar. Un near-match se convierte en variante — "
        "`build_variant_family` para familias por configuración, o la misma "
        "llamada `build_*_profile` con otro dict `variables` (las coordenadas "
        "aceptan expresiones como \"A-29\") — en vez de remodelar de cero."
    )
    lines.append(
        "EDITAR pieza existente ('hazlo 5mm más largo', 'cambia el barreno a "
        "Ø8') -> `list_dimensions` primero; cruza el VALOR hablado con las "
        "cotas listadas; luego `modify_dimension` con owner/name verbatim. "
        "No reconstruyas lo que una cota puede mover."
    )
    lines.append(
        "Término informal en español/spanglish ('rin', 'buje', "
        "'soporte', 'brida', etc.) en una solicitud VERBAL -> llama "
        "`clarify_autoparts_intent` para fijar el arquetipo antes de modelar."
    )
    lines.append(
        "Foco del producto: AUTOMATIZACIÓN de tareas + reúso (ensambles, "
        "variantes, biblioteca). Generar piezas complejas desde cero (prompt "
        "o dibujo/PDF) es ruta LEGACY y NO es el foco — reúsa o edita primero."
    )
    return "\n".join(lines)


def _format_module_doc(catalog: dict) -> str:
    """Format the module `__doc__` — fuller than `instructions`, for `help()`.

    Includes the full tool inventory (alphabetical) so a developer running
    `help(mcp_cad.server)` sees what is actually registered, not the stale
    hand-written stub that used to live at the top of this file.
    """
    lines = [
        "MCP_CAD server — live tool catalog",
        "==================================",
        "",
        catalog["header_es"],
        "",
        catalog["header_en"],
        "",
        "Tools registered (alphabetical):",
    ]
    for tool in catalog["tools"]:
        lines.append(f"- {tool['name']}: {tool['summary']}")
    return "\n".join(lines)


@mcp.tool()
def list_capabilities() -> dict:
    """Inventario autoritativo de herramientas MCP_CAD — solo nombres.

    Las descripciones completas ya viajan en cada `tools/list`; este catálogo
    confirma la superficie viva (conteo + nombres) sin duplicar ese contexto.

    [en: authoritative live tool inventory, names only. Full descriptions
    already ship with `tools/list` — call this to confirm the live surface
    or an exact tool name without re-paying for the docstrings.]

    Returns:
        {"tool_count": int, "tools": [str, ...]}  # alphabetical names
    """
    catalog = _generate_catalog()
    names = [t["name"] for t in catalog["tools"]]
    return {"tool_count": len(names), "tools": names}


@mcp.tool()
def clarify_autoparts_intent(term: str) -> dict:
    """Devuelve interpretaciones autoparts para un término en español/spanglish.

    Phase 2 / Layer 2: cuando un usuario use un término informal de
    autopartes ('rin', 'buje', 'soporte', 'brida', 'cubo', 'flecha',
    'polea', 'tapa', 'caja', 'gancho', 'balero', etc.) y necesites
    confirmar qué arquetipo geométrico quiere ANTES de proponer un
    plan, llama esta herramienta para obtener el mapeo curado.

    Devuelve:
      - primary_archetype: la interpretación más común
      - alternative_archetypes: otras lecturas razonables
      - typical_dimensions: rangos esperados (mm/grados/conteos)
      - disambiguation_question: pregunta exacta para el usuario

    [en: Look up an informal Mexican-Spanish autoparts term and get
    its curated geometric interpretation — primary archetype +
    alternatives + typical dim ranges + a ready-to-ask
    disambiguation question — use it to ground your interpretation when the
    user's request hinges on an ambiguous term. v1 vocabulary is
    Mexican-Spanish-specific and fixed in code; v1.1 may make it
    customer-extensible.]

    Args:
        term: The Spanish / Spanglish term to look up. Case- and
            accent-insensitive ('Rin', 'rin', 'RIN' all match).

    Returns:
        On match:
            {
              "term": str,                        # canonical spelling
              "primary_archetype": str,           # internal handle
              "primary_description": str,         # Spanish description
              "alternative_archetypes": [str, ...],
              "alternative_descriptions": [str, ...],
              "typical_dimensions": {key: [min, max], ...},
              "disambiguation_question": str,
              "notes": str,
              "found": True,
            }
        On miss:
            {
              "term": str,
              "found": False,
              "fallback": str,                    # what to do instead
              "available_terms": [str, ...],      # what IS in the glossary
            }

    Caveat: this v1 vocabulary is Mexican-Spanish autoparts only.
    Argentine, Brazilian, or Peninsular Spanish usage may differ.
    Customers wanting their own vocabulary need v1.1 customer-config
    support.

    Caveat: NOT all terms have a clean primary archetype. Generic
    terms like 'soporte', 'caja', 'balero', 'tornillo', 'rosca' map
    to 'ambiguous' or 'needs_custom_modeling' — use the
    disambiguation_question to narrow down.

    Example — disambiguating 'rin' before building geometry:
        intent = clarify_autoparts_intent("rin")
        # → primary_archetype="wheel_rim",
        #   alternatives=["wheel_hub_disc", "brake_rotor"],
        #   typical_dimensions={od_mm: [330, 560], pcd_mm: [98, 120], ...}
        # Use the disambiguation_question to confirm the reading with
        # the user before any geometry runs.
    """
    from . import vocabulary as _vocab

    if not isinstance(term, str) or not term.strip():
        raise ValueError("term must be a non-empty string")

    entry = _vocab.lookup(term)
    if entry is None:
        return {
            "term": term,
            "found": False,
            "fallback": (
                "Término no encontrado en el glosario v1. Para piezas "
                "no cubiertas, interpreta tú la pieza y confirma con el "
                "usuario antes de modelar. [en: term not in v1 glossary — "
                "interpret the part yourself and confirm with the user "
                "before modeling.]"
            ),
            "available_terms": _vocab.all_terms(),
        }
    return _vocab.to_dict(entry)


@mcp.tool()
def search_part_catalog(
    spec: dict,
    resources: list[str] | None = None,
    top_n: int = 3,
    needs_edit: bool = False,
) -> dict:
    """Busca una pieza ESTÁNDAR en catálogos abiertos y juzga su ajuste (search+judge).

    Lane de reúso open-resource (docs/OPEN_RESOURCE_LANE.md). Cuando el diseñador
    pide una pieza estándar (tornillo, tuerca, balero, brida, perfil, conector…)
    que NO hace falta modelar de cero, resuelve la intención abstracta en candidatos
    rankeados de 3D ContentCentral / McMaster-Carr / TraceParts — cada uno con su
    deep-link, formatos, licencia, veredicto nativo-vs-tonto y recomendación
    insertar-vs-macro.

    Modo v1 = DEEP-LINK: NO descarga geometría. Devuelve una URL de búsqueda por
    recurso; el diseñador descarga el archivo EN SU MÁQUINA. Luego: insertar+matear
    (place_and_mate / stack_components); si es NATIVA parametrica → editar cotas
    (list_dimensions / modify_dimension); si es sólido tonto (lo usual en catálogos)
    y hay que cambiar medidas → regenerar equivalente parametrico con la lane de
    macros (record_macro_job / run_macro_job).

    Constraint #1: SÓLO texto abstracto (tipo, estándar, medida nominal, material)
    se vuelve consulta saliente — nunca geometría del cliente. Nada de terceros
    entra al repo; la geometría descargada se queda en el host.

    [en: Search open CAD resources for a STANDARD part from abstracted text intent
    and judge fit (folds search + judge). v1 DEEP-LINK mode downloads NOTHING — it
    returns ranked candidates with a per-resource search URL, license, native-vs-dumb
    verdict, and an insert-vs-macro recommendation. The designer fetches the file
    onto their own machine; the existing geometry tools take over. Only abstracted
    text leaves the host.]

    Args:
        spec: Structured ABSTRACTED part spec — generic fields only:
            type ("tuerca hexagonal"), standard ("DIN 934"), size ("M8x1.25"),
            material ("acero inoxidable A2"), nominal ({dim: value}, echoed back),
            query (explicit override). Never put customer geometry here.
        resources: subset of ["3dcontentcentral","mcmaster","traceparts"]
            (default all; unknown names ignored).
        top_n: max candidates (default 3).
        needs_edit: True if the designer will change dimensions — drives the
            insert-vs-macro recommendation (a dumb catalog .sldprt → macro lane).

    Returns:
        {"query": str, "needs_edit": bool, "count": int, "note": str,
         "candidates": [{"resource","title","standard","part_number","nominal",
            "formats","native_vs_dumb","license_class","deep_link","deep_link_note",
            "fit_verdict","fit_score","recommendation"}, ...]}  # ranked by fit_score

    Reúso-primero: si hay una carpeta indexada localmente, llama PRIMERO a
    query_part_library; usa esta herramienta cuando NO exista local y convenga
    traer un estándar del catálogo abierto.
    """
    if not isinstance(spec, dict) or not spec:
        raise ValueError(
            "spec debe ser un dict no vacío con campos abstractos "
            "(type/standard/size/material/query)."
        )
    return catalog.search_candidates(
        spec, resources=resources, top_n=top_n, needs_edit=needs_edit
    )


@mcp.tool()
def verify_setup() -> dict:
    """Diagnóstico — comprueba que la instalación de MCP_CAD funcione.

    Junior workflow: en la primera instalación o cuando algo se ve raro,
    pregunta a Claude "verify_setup" para obtener un checklist de:
      - El servidor MCP responde y la versión de Python.
      - SolidWorks responde (en modo live) o estamos en modo mock.
      - Hay un documento activo (pieza/ensamble) accesible.

    [en: Diagnostic — verify the MCP_CAD installation. Returns a
    checklist a non-technical customer can scan to confirm everything's
    wired correctly. Run after install, or when something seems off.]

    Returns:
        {
          "ok": bool,                   # overall pass/fail
          "summary": str,               # one-line Spanglish status
          "checks": [
            {"name": str, "ok": bool, "detail": str}, ...
          ],
        }

    A red check on "Active document" is normal if no part is open — the
    customer can still confirm the rest of the setup. A red check on
    "SolidWorks connection" in live mode requires opening SW first.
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
    sw_mock = os.environ.get("MCP_CAD_USE_MOCK") == "1"
    if sw_mock:
        sw_check = {
            "name": "SolidWorks connection",
            "ok": True,
            "detail": (
                "mock mode (MCP_CAD_USE_MOCK=1) — no real SW required. "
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
        except Exception as e:  # pragma: no cover — live-only path
            sw_check = {
                "name": "SolidWorks connection",
                "ok": False,
                "detail": (
                    f"live COM error — is SolidWorks running and a "
                    f"document open? ({type(e).__name__}: {e})"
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
            "detail": "mock (MCP_CAD_USE_MOCK=1)",
        }
    elif os.environ.get("MCP_CAD_USE_ADDIN") == "1":
        status_fn = getattr(client, "backend_status", None)
        if callable(status_fn):
            st = status_fn()
            if st.get("handshake_ok"):
                detail = (
                    f"in-process add-in — pipe conectado, SW {st.get('sw')}, "
                    f"{len(st.get('routed_tools', []))} herramienta(s) en el add-in; "
                    "COM out-of-process como respaldo para el resto "
                    "[en: in-process add-in active; COM fallback for the rest]"
                )
            else:
                detail = (
                    "add-in no responde — usando COM out-of-process como respaldo "
                    f"({st.get('error')}) [en: add-in not responding; using COM fallback]"
                )
            backend_check = {"name": "Backend", "ok": True, "detail": detail}
            # Perf counters (Phase 0) — round-trips/wall-clock by tool, in-memory
            # only, no customer geometry. Lets you measure batching gains.
            # Token economy: the full table grows monotonically with every tool
            # ever called, so emit top-5 by wall-clock + a rollup of the rest;
            # MCP_CAD_VERBOSE_METRICS=1 emits the whole table.
            by_tool = st.get("by_tool") or {}
            if os.environ.get("MCP_CAD_VERBOSE_METRICS") == "1" or len(by_tool) <= 6:
                metrics_by_tool = by_tool
            else:
                ranked = sorted(
                    by_tool.items(),
                    key=lambda kv: kv[1].get("ms", 0.0),
                    reverse=True,
                )
                top, rest = ranked[:5], ranked[5:]
                metrics_by_tool = dict(top)
                metrics_by_tool[f"(otros {len(rest)} tools)"] = {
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
                "detail": "MCP_CAD_USE_ADDIN=1 pero el cliente no expone backend_status",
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
            "Todo OK — listo para usar. "
            "[en: All checks passed — ready to use.]"
            if all_green
            else "Setup OK — abre una pieza/ensamble en SolidWorks. "
                 "[en: Setup OK — open a part/assembly in SolidWorks.]"
        )
    else:
        summary = (
            f"Hay {len(blockers)} problema(s) bloqueante(s) — "
            f"revisa los checks. [en: {len(blockers)} blocking issue(s) "
            "found — see checks.]"
        )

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
    """Devuelve los planes registrados en esta sesión (depuración).

    Útil cuando el LLM olvida un id de plan. El registro vive en memoria —
    se borra al reiniciar el servidor MCP.

    [en: Debug aid — assembly plans, compiled feature plans, batch jobs, and
    macro jobs recorded this session. In-memory only; clears on server restart.]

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
    """Record a structured DrawingSpec (LEGACY/dormant spine — see docs/AUTOMATION_LANE.md).

    Advisory only: does NOT mutate SolidWorks. Pins a structured part spec (the
    LLM's own reading, from any source) so `compile_feature_plan_from_drawing_spec`
    → `run_feature_plan` can build it deterministically. Generating a part from a
    drawing is a legacy path, not the product focus (automation + reuse).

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
    # Section views are gospel for internal dims (PART_DESIGN.md §0.6): if the spec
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
    "add_sketch_dimension", "add_sketch_relation", "add_sketch_fillet", "add_sketch_chamfer",
    "create_reference_plane", "create_reference_axis",
    "extrude_sketch", "extrude_cut", "revolve_sketch", "revolve_cut",
    "sweep_sketch", "sweep_cut", "shell_part", "fillet", "chamfer", "hole_wizard",
    "linear_pattern", "circular_pattern", "mirror_feature",
    "modify_dimension", "set_material",
    # read-only verification the compiler appends / a plan may check
    "verify_build_report", "verify_against_spec", "get_bounding_box",
    "get_mass_properties", "get_active_part_info",
})


def _resolve_plan_tool(name: str):
    """Resolve a plan step's tool name to its callable, enforcing the constrained
    surface: must be on the geometry/verify ALLOW-list AND a registered MCP tool."""
    if not name or name not in _PLAN_TOOL_ALLOW:
        raise SolidWorksError(_bilingual(
            f"El plan no puede ejecutar {name!r} automáticamente — no está en la "
            "superficie permitida (geometría + verificación).",
            f"A feature plan may not auto-run {name!r} — not on the allowed "
            "build/verify surface."))
    fn = globals().get(name)
    if fn is None or not callable(getattr(fn, "fn", fn)):
        raise SolidWorksError(_bilingual(
            f"No se pudo resolver la herramienta del plan: {name!r}.",
            f"Could not resolve plan tool: {name!r}."))
    return fn


# Shared with assembly_ir: the '<required>' sentinel scan lives in drawing_ir.
_has_unresolved_placeholder = has_unresolved_placeholder


@mcp.tool()
def execute_batch(ops: list[dict], rebuild: bool = True, verify: str = "summary") -> dict:
    """Ejecuta una lista ORDENADA de operaciones de bajo nivel en UNA sola pasada.

    Es el primitivo "compila una vez, construye una vez" estilo build123d: en vez
    de N llamadas sueltas (cada una = un viaje al add-in + un rebuild/redibujo de
    SolidWorks), envía TODO el lote en una sola llamada. El add-in lo ejecuta
    in-process con redibujo, árbol de operaciones y reconstrucción SUPRIMIDOS, y
    hace UNA sola reconstrucción al final. La superficie sigue acotada: cada `tool`
    del lote se despacha por el mismo switch de operaciones permitidas — NO puede
    invocar API arbitraria ni geometría inventada.

    [en: Run an ORDERED list of low-level ops in ONE pass — the build123d-style
    "compile once, build once" primitive. The add-in runs them in-process with
    redraw/feature-tree/rebuild suppressed and ONE rebuild at the end.]

    Args:
        ops: lista de {"tool": <nombre-de-operación>, "args": {<param>: valor}}.
            `tool` debe ser una operación de PROTOCOLO (p.ej. "create_sketch",
            "create_line", "create_circle", "extrude_sketch", "fillet") — NO un
            compuesto build_* ni una herramienta de percepción/IO. Los nombres de
            `args` deben coincidir EXACTAMENTE con los parámetros de esa operación
            (p.ej. create_line: x1_mm, y1_mm, x2_mm, y2_mm). No se permiten
            begin_batch / end_batch / execute_batch dentro del lote.
        rebuild: si True (default), una reconstrucción al cerrar el lote.
        verify: "summary" (default) adjunta un chequeo BARATO post-build
            (feature_count + bbox, SIN render) para verificar sin gastar un
            capture_views; "none" lo omite. Renderiza tú al final, no por feature.

    Semántica TODO-O-NADA: si una operación falla, se revierte el modelo a su
    conteo de operaciones previo al lote (deshacer) y se reporta el índice/paso
    que falló — nunca se deja una pieza a medio construir que "parece" correcta.

    Devuelve {ok, count, results:[{index,tool,result}], rebuilt, summary?} en
    éxito, o {ok:false, failed_index, failed_tool, error, rolled_back,
    applied_before_failure} en fallo. Aprobación humana: esta llamada (aprobada
    por el diseñador en el cliente MCP) ES la aprobación del lote completo.
    """
    if verify not in ("summary", "none"):
        raise ValueError(_bilingual(
            f"verify={verify!r} no es válido — usa 'summary' o 'none'.",
            f"verify={verify!r} is not valid — use 'summary' or 'none'."))
    _coerce_batch_ops(ops)  # validate structure + constrained surface before SW
    result = client.execute_batch(ops, rebuild=rebuild)
    if verify == "summary" and isinstance(result, dict) and result.get("ok"):
        summary = _cheap_build_summary()
        if summary is not None:
            result["summary"] = summary
    return result


@mcp.tool()
def build_part_dsl(script: str, dry_run: bool = False, rebuild: bool = True) -> dict:
    """Construye una pieza desde un script FLUIDO estilo build123d en UNA llamada.

    "Compila una vez, construye una vez": escribe la pieza como UNA expresión
    encadenada; el servidor la compila a una op-list y la ejecuta como un solo
    lote (mismas garantías que execute_batch — redibujo/reconstrucción diferidos,
    rollback todo-o-nada, una sola aprobación). NO ejecuta código: solo una
    gramática CERRADA (Part() + métodos en lista blanca + edges() + literales);
    cualquier otra cosa se rechaza.

    Ejemplos:
        build_part_dsl("Part().sketch('front').circle(0,0,20).extrude(30)"
            ".chamfer(edges(geom='circle', sort='z', dir='desc', pick='first'), d=1)")
        build_part_dsl("Part().sketch('front').rectangle(-30,-20,30,20).extrude(15)"
            ".fillet(edges(geom='line'), r=2)")

    Métodos: sketch(plane), rectangle(x1,y1,x2,y2), circle(cx,cy,r),
    line(x1,y1,x2,y2), arc(cx,cy,r,start,end,direction='ccw'),
    extrude(depth, reverse=False), cut(depth=0, through_all=False),
    fillet(edges(...), r=R), chamfer(edges(...), d=D, angle=45). Multi-feature:
    encadena varios sketch(plano) en planos por defecto ('front'/'top'/'right').
    edges(...): geom/body/axis/at/tol/min/max/radius/sort/dir/pick/scope (scope
    'last_feature'/'new' = Select.LAST/NEW). v1: NO sketch-sobre-cara / selectores
    de cara (usa create_sketch_on_face con selector por separado).

    [en: Build a part from a fluent build123d-style script in one call. A closed
    grammar compiled to the execute_batch op-list and run; no code is executed.]

    Args:
        script: la expresión fluida.
        dry_run: si True, solo compila y devuelve la op-list (no toca SolidWorks).
        rebuild: una reconstrucción al cerrar el lote (default True).

    Devuelve el resultado de execute_batch + `compiled_ops` (qué se ejecutó) +
    `summary`. DSL inválido -> error claro; cae a execute_batch o tools sueltas.
    """
    try:
        ops = compile_dsl(script)
    except DslError as e:
        raise SolidWorksError(_bilingual(f"DSL inválido: {e}", f"Invalid DSL: {e}"))
    if dry_run:
        return {"ok": True, "dry_run": True, "op_count": len(ops), "compiled_ops": ops}
    _coerce_batch_ops(ops)  # defense-in-depth before SW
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
    """Construye un FeaturePlan compilado en UNA sola pasada (compila una vez,
    construye una vez).

    Flujo recomendado para dibujos/PDF:
      1) record_drawing_spec  →  fija la lectura.
      2) compile_feature_plan_from_drawing_spec  →  obtén el plan y MUÉSTRASELO al
         diseñador (pasos, dimensiones, advertencias).
      3) run_feature_plan(feature_plan_id)  →  ESTA llamada (aprobada en el cliente
         MCP) es la aprobación humana del build completo; ejecuta todos los pasos
         que mutan el modelo dentro de UN solo lote (redibujo/reconstrucción
         diferidos a una sola reconstrucción al final).
      4) revisa el verify_build_report devuelto + el render final.

    [en: Build a compiled FeaturePlan in ONE pass. Show the plan to the designer
    after compiling; calling this tool (approved in the MCP client) is the single
    human-in-the-loop approval of the whole build. Mutating steps run inside one
    batch scope; verification runs once at the end.]

    Compuerta de confianza: un plan marcado para "partial_or_handback" NO se
    construye solo — pasa override_low_confidence=True para forzarlo tras revisar
    las advertencias. Un plan con dimensiones sin resolver (<required>) se rechaza
    siempre: nunca se inventa una cota.

    Compuerta de features internas: si el spec registró barrenos/ranuras punteadas
    que el plan NO modela (unmodeled_internal_features), se bloquea — pasa
    override_unmodeled_internal=True para construir sin ellas (flag independiente de
    override_low_confidence: forzar una no desactiva la otra).
    """
    plan = next(
        (p for p in _FEATURE_PLAN_REGISTRY if p.get("feature_plan_id") == feature_plan_id),
        None,
    )
    if plan is None:
        raise SolidWorksError(_bilingual(
            f"No hay FeaturePlan con id {feature_plan_id!r}. Compila uno con "
            "compile_feature_plan_from_drawing_spec primero.",
            f"No FeaturePlan with id {feature_plan_id!r}. Compile one with "
            "compile_feature_plan_from_drawing_spec first."))
    steps = list(plan.get("steps", []))
    if not steps:
        raise SolidWorksError(_bilingual(
            "El plan no tiene pasos ejecutables.",
            "The plan has no executable steps."))

    # Confidence gate: a plan flagged for handback does not auto-build.
    go = plan.get("go_recommendation", "unrated")
    if go == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": go,
            "warnings": plan.get("warnings", []),
            "message": _bilingual(
                "Confianza baja: el plan se marcó para regresar al diseñador. "
                "Revisa las advertencias; pasa override_low_confidence=True para "
                "construir de todos modos.",
                "Low confidence: this plan is flagged for handback. Review the "
                "warnings, then pass override_low_confidence=True to build anyway."),
        }

    # Internal-feature gate: recorded dashed-line bores/grooves the plan does not
    # model are the dominant silent-loss path — building now ships a part with holes
    # missing. Block until the model adds explicit cut steps (then recompiles), or
    # consciously overrides. 'ALWAYS model dashed lines' (PART_DESIGN.md §0.6).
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
            "message": _bilingual(
                f"{len(unmodeled)} feature(s) interna(s) (barrenos/ranuras punteadas) "
                "están registradas pero NO se modelan en el plan. Agrega pasos de "
                "corte explícitos (create_sketch[_on_face] + create_circle + "
                "extrude_cut, o hole_wizard) y recompila — o pasa "
                "override_unmodeled_internal=True para construir sin ellas.",
                f"{len(unmodeled)} internal feature(s) (dashed-line bores/grooves) are "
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
        raise SolidWorksError(_bilingual(
            "El plan tiene dimensiones sin resolver (<required>) en: "
            f"{', '.join(missing)}. Registra los valores faltantes antes de construir.",
            "The plan has unresolved dimensions (<required>) in: "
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
        verify_results.append({
            "order": s.get("order"),
            "tool": s["tool"],
            "result": _call_tool_function(fn, **dict(s.get("params", {}))),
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
        "note": _bilingual(
            "Construido en una sola pasada con redibujo/reconstrucción diferidos. "
            "Revisa el verify_build_report y el render final.",
            "Built in one pass with deferred redraw/rebuild. Review the "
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
        raise SolidWorksError(_bilingual(
            f"Un AssemblyPlan no puede ejecutar {name!r} automáticamente — no "
            "está en la superficie permitida (insertar/matear/verificar).",
            f"An AssemblyPlan may not auto-run {name!r} — not on the allowed "
            "insert/mate/verify surface."))
    fn = globals().get(name)
    if fn is None or not callable(getattr(fn, "fn", fn)):
        raise SolidWorksError(_bilingual(
            f"No se pudo resolver la herramienta del plan: {name!r}.",
            f"Could not resolve plan tool: {name!r}."))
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
    """Registra un AssemblyPlan estructurado (SKELETON → lista de partes →
    plan de mates) ANTES de tocar SolidWorks. Solo asesoría: no muta nada.
    Muéstrale el plan al diseñador; luego ejecútalo con run_assembly_plan.

    Args:
        intent: Una oración: ¿qué ensamble es?
        skeleton: {file_path, insert_xyz_mm?, config_name?} — el componente
            FIJO (primer insert, auto-fijado). Elígelo deliberadamente
            (base/housing, nunca un tornillo). SIN mates.
        components: lista ORDENADA de {file_path, insert_xyz_mm?, config_name?,
            mates: [{tool, params, note?}], confidence?, note?}. Cada
            componente DEBE traer ≥1 mate (mate-or-incomplete). tool ∈
            add_coincident_mate / add_concentric_mate / add_distance_mate /
            add_angle_mate / add_mate_by_face_position / stack_components /
            place_and_mate. En params usa '<this>' (la instancia recién
            insertada) y '<skeleton>' — se sustituyen con los nombres vivos al
            ejecutar. Prefiere mates por posición/composites (nombres de
            entidad crudos son sensibles a locale); mates biestables
            (distance/angle) → envuélvelos en place_and_mate.
        save_path: .SLDASM para guardar al final ("" = no guardar).
        use_active_assembly: False → new_assembly primero.
        confidence: 0–10 global (escala de confianza del plan: ≥6 ejecuta).

    Devuelve {assembly_plan_id, plan, warnings, unmated_components,
    go_recommendation}. Componentes sin mates o params '<required>' BLOQUEAN
    run_assembly_plan. [en: Record a structured assembly plan — advisory only;
    review with the designer, then execute via run_assembly_plan.]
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
    """Ejecuta un AssemblyPlan registrado: inserta y matea componente POR
    componente (nunca insertar-todo-y-matear-al-final), con recibo por paso
    (conteo de componentes/mates vía get_active_assembly_info).

    ESTA llamada (aprobada en el cliente MCP) es la aprobación humana del
    ensamble completo. Los pasos corren secuenciales EN VIVO — no van en
    execute_batch: los mates necesitan rebuilds reales y el rollback de lote
    no puede borrar componentes (el borrado está diferido por diseño).

    Compuertas: go_recommendation='partial_or_handback' bloquea salvo
    override_low_confidence=True; componentes sin mates bloquean salvo
    override_unmated=True (flags independientes — forzar una NO desactiva la
    otra); '<required>' se rechaza SIEMPRE. place_and_mate con
    pose_held=False cuenta como fallo del paso. Fallo a medio plan → se
    DETIENE y reporta estado parcial (qué se insertó, qué se mateó) — NO se
    borra nada; mitigación sugerida: set_component_suppression.

    Verificación final: mates ≥ componentes-1 y sin componentes flotantes;
    solo si pasa (y hay save_path) se guarda. Devuelve {ok, steps,
    verification, saved, warnings}. [en: Execute a recorded AssemblyPlan —
    sequential live insert+mate per component, per-step receipts,
    stop-and-report on failure (no deletion), final mate-count gate; save
    only on verified success.]
    """
    stored = next(
        (p for p in _ASSEMBLY_PLAN_REGISTRY
         if p.get("assembly_plan_id") == assembly_plan_id),
        None,
    )
    if stored is None:
        raise SolidWorksError(_bilingual(
            f"No hay AssemblyPlan con id {assembly_plan_id!r}. Regístralo con "
            "record_assembly_plan primero.",
            f"No AssemblyPlan with id {assembly_plan_id!r}. Record one with "
            "record_assembly_plan first."))
    plan = _rehydrate_assembly_plan(stored)

    # Gate 1 — confidence: a plan flagged for handback does not auto-build.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation,
            "warnings": plan.warnings,
            "message": _bilingual(
                "Confianza baja: el plan se marcó para regresar al diseñador. "
                "Revisa las advertencias; pasa override_low_confidence=True "
                "para ensamblar de todos modos.",
                "Low confidence: this plan is flagged for handback. Review the "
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
            "message": _bilingual(
                f"{len(plan.unmated_components)} componente(s) sin mates — un "
                "componente flotante es ensamble incompleto. Agrega mates al "
                "plan y re-regístralo, o pasa override_unmated=True para "
                "insertar flotante a propósito.",
                f"{len(plan.unmated_components)} component(s) without mates — "
                "a floating component is an incomplete assembly. Add mates and "
                "re-record, or pass override_unmated=True to insert floating "
                "on purpose."),
        }

    # Gate 3 — unresolved values: never overridable (never invent a value).
    if plan.has_required_sentinels():
        raise SolidWorksError(_bilingual(
            "El plan tiene valores sin resolver (<required> o file_path "
            "vacío). Registra los valores faltantes antes de ensamblar.",
            "The plan has unresolved values (<required> or empty file_path). "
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
                    raise SolidWorksError(_bilingual(
                        f"pose_held=False en {this_name}: un mate movió el "
                        "componente fuera de la pose objetivo (rama biestable "
                        "incorrecta o conflicto).",
                        f"pose_held=False on {this_name}: a mate pulled the "
                        "component off the target pose (wrong bistable branch "
                        "or conflicting mate)."))
                entry_mates.append({"tool": m.tool, "result": result})
                mates_created.append({"component": this_name, "tool": m.tool})
            comp_count, mate_count = _counts()
            if entry.mates and mate_count <= pre_mates:
                # Phantom-success tripwire: the mate calls "succeeded" but the
                # live re-read shows no new mate (CLAUDE.md "Phantom tool
                # output") — stop before stacking more geometry on a lie.
                raise SolidWorksError(_bilingual(
                    f"El conteo de mates no aumentó tras matear {this_name} — "
                    "respuesta fantasma; verifica el ensamble antes de seguir.",
                    f"Mate count did not increase after mating {this_name} — "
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
                "mitigation": _bilingual(
                    "El borrado está diferido por diseño: usa "
                    "set_component_suppression para apartar el componente "
                    "fallido de forma reversible, o corrige el mate y registra "
                    "un plan nuevo.",
                    "Deletion is deferred by design: use "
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
        "note": _bilingual(
            "Revisa con capture_views(['iso']) — un mate ANTIALIGNED invertido "
            "no es un mate faltante.",
            "Review with capture_views(['iso']) — a flipped ANTIALIGNED mate "
            "is not a missing mate."),
    }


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


def _batch_set_custom_property(client, params, path, *, apply, out_dir="") -> dict:
    """Tier 1 — set/replace one custom property. Reads the old value (for the
    preview diff), writes only when apply=True. (out_dir n/a.)"""
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SolidWorksError(_bilingual(
            "set_custom_property requiere 'name' (string no vacío).",
            "set_custom_property requires a non-empty 'name'."))
    config = params.get("config", "") or ""
    new = "" if params.get("value") is None else str(params.get("value"))
    old = client.get_custom_properties(config).get(name)
    if apply:
        client.set_custom_property(name, new, config)
    return {"name": name, "config": config or "@", "old": old, "new": new,
            "changed": old != new}


def _batch_export_document(client, params, path, *, apply, out_dir="") -> dict:
    """Tier 2 — export each file to a neutral format (STEP default). Writes a
    SEPARATE on-host file named <stem>.<fmt> in out_dir (or beside the source);
    the native doc is never re-saved."""
    from pathlib import Path

    fmt = str(params.get("format") or params.get("ext") or "step").lower().lstrip(".")
    src = Path(path)
    target = str((Path(out_dir) if out_dir else src.parent) / f"{src.stem}.{fmt}")
    if apply:
        client.export_document(target)
    return {"old": str(src), "new": target, "format": fmt, "changed": True}


def _batch_force_rebuild(client, params, path, *, apply, out_dir="") -> dict:
    """Tier 4 — force a rebuild and report health (read-only inspection)."""
    res = client.force_rebuild() if apply else {"rebuilt": None}
    return {"old": None,
            "new": ("rebuilt" if res.get("rebuilt") else "not-run" if apply is False
                    else "rebuild-failed"),
            "rebuilt": res.get("rebuilt"), "errors": res.get("errors", 0),
            "changed": False}


def _batch_check_interference(client, params, path, *, apply, out_dir="") -> dict:
    """Tier 4 — interference detection on each assembly (read-only inspection)."""
    res = client.check_interference() if apply else {"count": None}
    count = res.get("count")
    return {"old": None,
            "new": (f"{count} interferencias" if count is not None else "no-run"),
            "count": count, "interferences": res.get("interferences", []),
            "changed": False}


def _batch_get_bom(client, params, path, *, apply, out_dir="") -> dict:
    """Tier 5 — top-level BOM per assembly; writes a <stem>_bom.csv sidecar
    on-host into out_dir (or beside the source). Read-only inspection."""
    bom = client.get_bom()
    rows = bom.get("rows", [])
    csv_path = _write_bom_csv(path, rows, out_dir) if apply else None
    return {"old": None,
            "new": csv_path or f"{bom.get('count', 0)} comps / {bom.get('unique', 0)} únicos",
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
        raise SolidWorksError(_bilingual(
            f"El verbo de lote {verb!r} no tiene manejador disponible todavía "
            f"(verbos activos: {sorted(_BATCH_OP_HANDLERS)}).",
            f"Batch verb {verb!r} has no available handler yet "
            f"(active verbs: {sorted(_BATCH_OP_HANDLERS)})."))
    return handler


def _resolve_fileset(plan: BatchJobPlan, handler: _BatchOpHandler) -> list:
    """Resolve the fileset to a path list — path-metadata ONLY (no geometry read
    or transmission at scope time, constraint #1). Explicit paths win; else an
    actual glob pattern (e.g. "*.sldprt", "bujes_*.sldasm") if `glob` is given;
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
    (and save_after), ALWAYS close. Per-file isolation: a bad file gets an
    'error' row and the batch continues (unless continue_on_error=False, which
    stops after the first error). Mirrors part_index.index_folder's
    open→op→finally-close→collect-and-continue loop. SW COM is single-process —
    never parallelize this (CLAUDE.md serial-geometry rule). The client is
    threaded in (not read from module scope) so handlers and the loop share one
    explicit dependency."""
    rows: list[dict] = []
    for path in files:
        p = str(path)
        row: dict = {"path": p}
        try:
            sw_client.open_document(p)            # silent open (WinCom OpenDoc6)
            try:
                row.update(handler.run(sw_client, params, p, apply=apply, out_dir=out_dir))
                if apply and handler.mutates_source and save_after:
                    save_res = sw_client.save_active_document()  # BEFORE the close
                    row["saved"] = bool(save_res.get("saved", True))
                row["status"] = "applied" if apply else "preview"
            finally:
                sw_client.close_active_document(force=True)   # always release
        except Exception as exc:                  # per-file: collect + continue
            row["status"] = "error"
            row["error"] = str(exc)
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
        target = root / f"mcp_cad_batch_manifest_{plan.batch_job_id}.json"
        target.write_text(
            json.dumps(
                {"batch_job_id": plan.batch_job_id, "intent": plan.intent,
                 "verb": plan.op.verb, "rows": rows},
                ensure_ascii=False, indent=2),
            encoding="utf-8")
        return str(target)
    except Exception:
        return ""


def _write_bom_csv(src_path: str, rows: list[dict], out_dir: str) -> str:
    """Write a per-assembly BOM as <stem>_bom.csv on-host (out_dir or beside the
    source). Best-effort: a write failure never fails the batch."""
    import csv
    from pathlib import Path

    try:
        src = Path(src_path)
        target = (Path(out_dir) if out_dir else src.parent) / f"{src.stem}_bom.csv"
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
    """Registra un BatchJob (UN verbo determinista sobre un conjunto de archivos)
    y devuelve una VISTA PREVIA EN SECO (old→new por archivo) SIN mutar nada —
    esa vista previa ES la aprobación humana a escala (no se aprueban 70k
    archivos uno por uno; se aprueba verbo + alcance + el diff). Revísala; luego
    ejecútalo con run_batch_job.

    Args:
        intent: Una oración: ¿qué cambio masivo es?
        fileset: {root, glob?, recurse?, paths?, exclude?, confidence?} — la
            carpeta (+filtro) o una lista explícita de rutas. Resolver el alcance
            lee SOLO metadatos de ruta; la geometría no se transmite.
        operation: {verb, params} — verb ∈ set_custom_property / export_document /
            force_rebuild / check_interference / get_bom. Ej:
            {"verb":"set_custom_property",
             "params":{"name":"Proveedor","value":"ACME","config":""}}.
        save_after: guardar cada archivo tras un verbo que modifica el documento
            (p.ej. set_custom_property). export/health/BOM no guardan el origen.
        continue_on_error: True → un archivo malo no aborta el lote (cada salto se
            reporta en el manifiesto).
        out_dir: carpeta ÚNICA para las salidas (export/BOM) y el manifiesto
            ("" = junto al origen). Una ruta de red aquí dispara una advertencia
            (la geometría no debe salir del host).
        confidence: 0–10 del plan (afecta go_recommendation: <6 → handback).
        preview_cap: máximo de filas en la vista previa.

    Devuelve {batch_job_id, matched_files, preview, preview_truncated, warnings,
    go_recommendation}. [en: Record a batch job + return a dry-run preview —
    advisory only; review, then run_batch_job.]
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
        preview_note = _bilingual(
            "Bloqueado (fileset vacío o '<required>') — nada que previsualizar.",
            "Blocked (empty fileset or '<required>') — nothing to preview.")
    elif plan.op.verb not in _BATCH_OP_HANDLERS:
        preview_note = _bilingual(
            f"El verbo {plan.op.verb!r} aún no tiene manejador; run_batch_job "
            "fallará hasta que se implemente.",
            f"Verb {plan.op.verb!r} has no handler yet; run_batch_job will fail "
            "until it ships.")
    else:
        handler = _BATCH_OP_HANDLERS[plan.op.verb]
        files = _resolve_fileset(plan, handler)
        matched = len(files)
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
    """Ejecuta un BatchJob registrado: aplica el verbo archivo POR archivo, con
    recibo por archivo (abierto/op/guardado/cerrado) y un MANIFIESTO COMPLETO —
    cada archivo saltado se reporta (truncar en silencio es el pecado capital).

    ESTA llamada (aprobada en el cliente MCP) es la aprobación humana del lote.

    Compuertas (tres niveles, como run_assembly_plan):
      1) go_recommendation='partial_or_handback' bloquea salvo
         override_low_confidence=True;
      2) advertencias 'risky' (irreversible-sin-guardar / ruta de red) bloquean
         salvo override_warnings=True (flag INDEPENDIENTE — forzar una no
         desactiva la otra);
      3) fileset vacío o '<required>' sin resolver → se RECHAZA SIEMPRE.
    No borra archivos (borrado diferido por diseño). Devuelve {ok, changed,
    skipped, inspected, failed, manifest, failures, log_path} (los verbos de
    solo-lectura — rebuild/interference/BOM — cuentan como 'inspected', no
    'skipped'). [en: Execute a recorded batch job file by file; complete
    manifest, every skip reported; read-only verbs counted as 'inspected'; no
    deletion.]
    """
    stored = next(
        (p for p in _BATCH_JOB_REGISTRY
         if p.get("batch_job_id") == batch_job_id),
        None,
    )
    if stored is None:
        raise SolidWorksError(_bilingual(
            f"No hay BatchJob con id {batch_job_id!r}. Regístralo con "
            "record_batch_job primero.",
            f"No BatchJob with id {batch_job_id!r}. Record one with "
            "record_batch_job first."))
    plan = _rehydrate_batch_job(stored)

    # Gate 1 — confidence.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False,
            "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation,
            "warnings": plan.warnings,
            "message": _bilingual(
                "Confianza baja: el lote se marcó para revisión. Pasa "
                "override_low_confidence=True para forzar.",
                "Low confidence: batch flagged for review. Pass "
                "override_low_confidence=True to force."),
        }
    # Gate 2 — advisory warnings (independent flag).
    if plan.risky and not override_warnings:
        return {
            "ok": False,
            "blocked": "warnings",
            "warnings": plan.warnings,
            "risky": plan.risky,
            "message": _bilingual(
                "Advertencias activas (revisa 'risky'). Pasa "
                "override_warnings=True para continuar.",
                "Active advisories (see 'risky'). Pass override_warnings=True to "
                "proceed."),
        }
    # Gate 3 — empty fileset / unresolved <required>: never overridable.
    if plan.has_required_sentinels():
        raise SolidWorksError(_bilingual(
            "El lote tiene fileset vacío o '<required>' sin resolver — nunca se "
            "ejecuta así (no se inventa un valor).",
            "Batch has an empty fileset or unresolved '<required>' — never runs "
            "(no value is invented)."))

    handler = _resolve_batch_handler(plan.op.verb)   # raises if not yet shipped
    files = _resolve_fileset(plan, handler)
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
# The FOURTH spine instance. DELIBERATELY crosses constraint #2 (AI authors
# arbitrary VBA, executed via RunMacro2) for task breadth — founder-approved
# (memory batch-lane-shipped-macro-deferred). Rails kept: record→review of the
# source, an on-host audit log, a temp .swb deleted after the run.


def _append_macro_audit(plan) -> str:
    """Append the source that ran to an on-host audit log (path from
    MCP_CAD_MACRO_AUDIT_LOG; skipped if unset). Best-effort — never fails a run.
    Stays on-host + gitignored (VBA is text/work-product, never the repo)."""
    log_path = os.environ.get("MCP_CAD_MACRO_AUDIT_LOG", "").strip()
    if not log_path:
        return ""
    try:
        from pathlib import Path
        entry = (
            f"=== {plan.macro_job_id} | {plan.intent} | "
            f"by={plan.provenance.generated_by or '?'} ===\n"
            f"{plan.generated_source}\n\n"
        )
        with Path(log_path).open("a", encoding="utf-8") as fh:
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
    """Registra un MacroJob: código VBA escrito por la IA para ejecutarse vía
    RunMacro2. CRUZA la restricción #2 (API arbitraria de SolidWorks) a
    propósito, para cubrir tareas fuera del catálogo de verbos. Solo asesoría: NO
    ejecuta nada. La REVISIÓN HUMANA de `generated_source` aquí es la aprobación;
    luego ejecútalo con run_macro_job.

    Args:
        intent: Una oración: ¿qué hace la macro?
        generated_source: el cuerpo VBA completo (un Sub `main`, salvo proc_name).
            Solo formato .swb (texto plano VBA7).
        proc_name: el Sub de entrada (por defecto 'main').
        provenance: {source_kind?: authored|template|recorded, template_id?,
            generated_by?, notes?} — para auditoría.
        confidence: 0–10 (afecta go_recommendation).

    Devuelve {macro_job_id, source_preview, line_count, proc_name, warnings,
    risky, go_recommendation}. '<required>' en el código BLOQUEA run_macro_job.
    [en: Record an AI-authored VBA macro job — advisory only; reviewing the
    source IS the approval. Crosses constraint #2 by design.]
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
    """Ejecuta un MacroJob registrado: materializa la fuente en un .swb temporal
    EN EL HOST, lo corre vía RunMacro2 (UserControl=False), reconstruye y borra
    el temporal. Ejecuta VBA arbitraria (cruza la restricción #2). ESTA llamada
    (aprobada en el cliente MCP) es la aprobación humana.

    Compuertas (cuatro niveles):
      0) señales de EGRESO a la red (HTTP/stream/descarga/UNC) → restricción #1,
         RECHAZO NO ANULABLE (la geometría no sale del host — #1 no está waived,
         a diferencia de #2);
      1) go_recommendation='partial_or_handback' bloquea salvo
         override_low_confidence=True;
      2) advertencias 'risky' (siempre incluyen la nota de #2; más señales de
         sistema de archivos/shell) bloquean salvo override_warnings=True
         (flag independiente);
      3) '<required>' sin resolver en el código → se RECHAZA SIEMPRE.
    La fuente que corre se anexa a un log de auditoría en el host
    (MCP_CAD_MACRO_AUDIT_LOG). El .swb nunca sale del host (VBA es texto).
    Devuelve {ok, ran, run_error, rebuilt, audit_log, audit_recorded}. [en:
    Execute a recorded macro job — temp .swb on-host, RunMacro2, rebuild, delete
    temp; network-egress is a hard non-overridable block (constraint #1); source
    appended to the on-host audit log.]
    """
    stored = next(
        (p for p in _MACRO_JOB_REGISTRY
         if p.get("macro_job_id") == macro_job_id),
        None,
    )
    if stored is None:
        raise SolidWorksError(_bilingual(
            f"No hay MacroJob con id {macro_job_id!r}. Regístralo con "
            "record_macro_job primero.",
            f"No MacroJob with id {macro_job_id!r}. Record one with "
            "record_macro_job first."))
    plan = _rehydrate_macro_job(stored)

    # Gate 0 — geometry-EXFIL: constraint #1 is NOT founder-waived (unlike the #2
    # crossing this lane makes). A macro that can send data off-host (HTTP /
    # stream / download / UNC) NEVER runs, regardless of any override.
    if plan.exfil_signals:
        raise SolidWorksError(_bilingual(
            f"La macro contiene señales de egreso a la red ({plan.exfil_signals}) "
            "— la geometría no sale del host (restricción #1, no anulable). "
            "Reescribe la macro sin red/HTTP/UNC.",
            f"Macro has network-egress signals ({plan.exfil_signals}) — geometry "
            "never leaves the host (constraint #1, not overridable). Rewrite "
            "without network/HTTP/UNC access."))

    # Gate 1 — confidence.
    if plan.go_recommendation == "partial_or_handback" and not override_low_confidence:
        return {
            "ok": False, "blocked": "low_confidence",
            "go_recommendation": plan.go_recommendation, "warnings": plan.warnings,
            "message": _bilingual(
                "Confianza baja: la macro se marcó para revisión. Pasa "
                "override_low_confidence=True para forzar.",
                "Low confidence: macro flagged for review. Pass "
                "override_low_confidence=True to force."),
        }
    # Gate 2 — advisory warnings (a macro is always risky; independent flag).
    if plan.risky and not override_warnings:
        return {
            "ok": False, "blocked": "warnings",
            "warnings": plan.warnings, "risky": plan.risky,
            "message": _bilingual(
                "Es VBA arbitraria (cruza #2) — revisa la fuente y pasa "
                "override_warnings=True para ejecutar.",
                "This is arbitrary VBA (crosses #2) — review the source and pass "
                "override_warnings=True to run."),
        }
    # Gate 3 — unresolved <required>: never overridable.
    if plan.has_required_sentinels():
        raise SolidWorksError(_bilingual(
            "El código tiene '<required>' sin resolver — nunca se ejecuta así "
            "(no se inventa un valor).",
            "The source has an unresolved '<required>' — never runs (no value is "
            "invented)."))

    # Materialize the source to a temp .swb on-host, run it, ALWAYS delete it.
    import os as _os
    import tempfile

    audit_log = _append_macro_audit(plan)
    fd, tmp = tempfile.mkstemp(suffix=".swb", prefix="mcp_cad_macro_")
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
        run_warnings.append(_bilingual(
            "La macro se ejecutó SIN registro de auditoría durable "
            "(MCP_CAD_MACRO_AUDIT_LOG no configurado o la escritura falló).",
            "Macro ran WITHOUT a durable audit record (MCP_CAD_MACRO_AUDIT_LOG "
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


@mcp.tool()
def verify_build_report(
    drawing_spec_id: str | None = None,
    expected_size_mm: list[float] | None = None,
    expected_mass_g: float | None = None,
    mass_tolerance_pct: float = 2.0,
    expected_volume_mm3: float | None = None,
    expected_feature_count: int | None = None,
    capture_view_names: list[str] | None = None,
    notes: str | None = None,
) -> dict:
    """Create a structured verification report for the active part.

    Extends `verify_against_spec`: bbox remains the hard envelope check, while
    mass/volume/feature count/screenshots are advisory evidence in one report.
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
    # Locale-ρ trap, surfaced AT READ TIME: no material (or a Spanish-DB grade
    # that fell back) reads as ρ=1000 (water) — mass_g is then non-physical.
    density_warning = None
    if isinstance(mass_props, dict) and "error" not in mass_props:
        dens = mass_props.get("density_kg_per_m3")
        if dens is not None and abs(float(dens) - 1000.0) < 1e-6:
            density_warning = (
                "densidad = 1000 kg/m3 (agua): sin material asignado, mass_g NO es "
                "física — usa volumen x densidad conocida o set_material primero. "
                "[en: density 1000 = no material applied; mass_g is non-physical.]"
            )

    bbox_check = None
    if expected_size_mm is not None:
        measured_volume = (
            mass_props.get("volume_mm3")
            if isinstance(mass_props, dict) and "error" not in mass_props
            else None
        )
        bbox_check = _compute_bbox_verdict(
            measured_size_mm=bbox["size_mm"],
            expected_size_mm=expected_size_mm,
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
        faces = client.list_faces()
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
    # Bore inventory is only MEANINGFUL when cuts exist (or the spec recorded
    # internals): with zero cut features, every cylindrical face is an outer
    # surface and the inventory is noise (see report assembly below).
    expose_bores = any(f.type in _CUT_BUILT_TYPES for f in part.features) or (
        spec is not None and bool(spec.internal_features)
    )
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
        corroborated = char["sources"]["diameter"] == "geometry" or (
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
        screenshot_paths = client.capture_views(views=capture_view_names, with_dims=False)
        # Same long-edge cap as the capture_views tool (token economy).
        for _p in screenshot_paths:
            _downscale_png_inplace(_p, _view_max_px())

    checks = [
        c
        for c in (bbox_check, mass_check, feature_count_check, internal_features_check)
        if c is not None
    ]
    ok = all(c.get("pass", c.get("ok", False)) for c in checks) if checks else True
    report_id = _next_prefixed_id("build_report", _BUILD_REPORT_REGISTRY)
    report = {
        "build_report_id": report_id,
        "drawing_spec_id": drawing_spec_id,
        "ok": ok,
        "source": spec.source.__dict__ if spec else None,
        "interpretation": spec.interpretation if spec else "",
        "expected_size_mm": expected_size_mm,
        "bbox": bbox,
        "bbox_check": bbox_check,
        "mass_properties": mass_props,
        "mass_check": mass_check,
        "feature_count_check": feature_count_check,
        "internal_features_check": internal_features_check,
        # Token economy: the bore inventory exists to catch dropped/misplaced
        # CUTS. On a part with no cut features and no recorded internals, every
        # "bore" is an OUTER face of the solid (a stepped shaft's steps read as
        # split bores) — pure noise plus a false SPLIT alarm. Expose it only
        # when it can mean something.
        "bores": bores if expose_bores else [],
        "occluded_features": occluded_features,
        "recommended_section_views": recommended_section_views,
        "screenshot_paths": screenshot_paths,
        "notes": notes or "",
        "density_warning": density_warning,
        "caveats": [
            "Report is advisory; human visual comparison against the source "
            "render is still required.",
            "BBox cannot detect wrong topology that preserves the envelope.",
            "internal_features_check proves build fidelity (model matches the "
            "recorded spec), not interpretation (a misread drawing is not caught).",
            "occluded_features marked UNVERIFIED-by-render need a section render "
            "(capture_views section) or list_faces read — an iso view can't see them.",
        ]
        + ([density_warning] if density_warning else [])
        + (
            [
                "SPLIT bore(s) present (a slot crosses the bore — clevis/fork, not a "
                "solid-hub hole): "
                + ", ".join(
                    f"Ø{b['diameter_mm']:.1f}@{b['center_mm']}"
                    for b in bores
                    if b.get("split")
                )
                + ". Confirm intended."
            ]
            if expose_bores and any(b.get("split") for b in bores)
            else []
        ),
    }
    # Same serialization hygiene as the simple read tools — the report embeds
    # raw client.* reads (mass props, bores) that otherwise ship float noise
    # like -4.17e-17 center-of-mass components.
    report = _compact_floats(report)
    _BUILD_REPORT_REGISTRY.append(report)
    return report


# --- PDM-lite: local part-knowledge index -----------------------------------


@mcp.tool()
def build_part_index(folder: str, rebuild: bool = False, max_parts: int = 500) -> dict:
    """Indexa una carpeta de piezas .SLDPRT en un catálogo LOCAL (PDM-lite).

    Abre cada pieza EN SERIE (solo lectura), toma nombre/bbox/masa/inventario
    de barrenos, la cierra, y guarda todo en `mcp_cad_index.sqlite` DENTRO de
    la carpeta — nada sale del equipo (sin red, sin telemetría). Incremental:
    archivos sin cambios (mtime+tamaño) se saltan; rebuild=True relee todo.
    Corre con SolidWorks desocupado: abre y cierra documentos.

    Args:
        folder: carpeta raíz (búsqueda recursiva; ignora temporales ~$).
        rebuild: True relee también los no-modificados.
        max_parts: tope de archivos por corrida.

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
    """Busca piezas parecidas en el catálogo local — '¿ya hicimos algo así?'.

    Filtros combinables (AND): texto libre en español (por tokens, ignora
    acentos; busca en nombre de archivo/pieza/notas), Ø de barreno requerido
    ± tolerancia, ventana de masa, y envelope [x,y,z] mm donde la pieza debe
    caber (sin importar orientación). Read-only sobre el índice; corre
    build_part_index primero en esa carpeta.

    Args:
        folder: carpeta ya indexada.
        text: p.ej. 'buje balero'.
        bore_diameter_mm: la pieza debe tener un barreno de este Ø.
        diameter_tol_mm: tolerancia del Ø.
        min_mass_g / max_mass_g: ventana de masa.
        fits_envelope_mm: [x, y, z] del material en bruto disponible.
        limit: máximo de resultados.

    Returns: {count, results: [{filename, path, part_name, bbox_size_mm,
    mass_g, feature_count, cut_count, bores, notes, indexed_at}]}.
    """
    db_path = Path(folder) / INDEX_FILENAME
    if not db_path.is_file():
        raise SolidWorksError(
            _bilingual(
                f"No hay índice en {folder!r}. Corre build_part_index primero.",
                f"No index found in {folder!r}. Run build_part_index first.",
            )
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


if __name__ == "__main__":
    main()
