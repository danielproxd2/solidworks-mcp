"""What each MCP tool may do, declared in one place.

Two consumers read these sets:

* the MCP annotations shipped with ``tools/list``, so a client can tell a read
  from an edit when it decides what needs approval;
* the run limits in ``guarded_mcp.py``, which count only ``MODEL`` tools.

Every registered tool must appear in exactly one group. Registration fails for
an unclassified tool, so a new one cannot ship looking like something it isn't.
"""

from __future__ import annotations

from mcp.types import ToolAnnotations

# Reads state and changes neither a document nor a user file. (Renders write
# temporary PNGs; that is not a change to the user's work.)
READ_ONLY = frozenset({
    "capture_views", "describe_feature", "get_active_assembly_info",
    "get_active_part_info", "get_bounding_box", "get_feature_inventory",
    "get_mass_properties", "list_capabilities", "list_dimensions", "list_edges",
    "list_faces", "list_materials", "list_recent_plans", "profile_properties",
    "query_part_library", "search_part_catalog", "verify_against_spec",
    "verify_assembly_report", "verify_build_report", "verify_setup",
})

# Stores a plan in server memory, or an index file of our own. No model change.
PLANNING = frozenset({
    "build_part_index", "compile_feature_plan_from_drawing_spec",
    "record_assembly_plan", "record_batch_job", "record_drawing_spec",
    "record_macro_job",
})

# Opens, saves, closes or steps back. Never limited: these are the way out when
# a run goes wrong.
DOCUMENT = frozenset({
    "close_active_document", "new_assembly", "new_part", "open_document",
    "rollback_to_end", "rollback_to_feature", "save_active_document", "save_as",
    "undo",
})

# Changes the model (or, for the batch and macro runners, many of them).
MODEL = frozenset({
    "activate_configuration", "add_angle_mate", "add_bolt_circle",
    "add_coincident_mate", "add_concentric_mate", "add_distance_mate",
    "add_drill_pattern", "add_end_keyway", "add_global_variable",
    "add_mate_by_face_position", "add_sketch_chamfer", "add_sketch_dimension",
    "add_sketch_fillet", "add_sketch_relation", "break_all_edges",
    "build_closed_profile", "build_extruded_closed_profile", "build_flange_boss",
    "build_l_bracket", "build_part_dsl", "build_plate_with_hole_pattern",
    "build_rectangular_pocket", "build_revolved_profile", "build_stepped_shaft",
    "build_threaded_boss", "build_variant_family", "chamfer", "circular_pattern",
    "combine_bodies", "create_arc", "create_circle", "create_configuration",
    "create_line", "create_rectangle", "create_reference_axis",
    "create_reference_plane", "create_sketch", "create_sketch_on_face",
    "create_slot", "create_spline", "delete_configuration", "delete_faces",
    "edit_sketch", "execute_batch", "extrude_cut", "extrude_sketch", "fillet",
    "fillet_all_edges", "hole_wizard", "insert_component", "linear_pattern",
    "loft_sketches", "mirror_feature", "modify_dimension", "move_body",
    "move_component", "move_faces", "place_and_mate", "revolve_cut",
    "revolve_sketch", "run_assembly_plan", "run_batch_job", "run_feature_plan",
    "run_macro_job", "set_component_suppression", "set_components_suppression",
    "set_global_variable", "set_mate_suppression", "set_material",
    "sheet_metal_base", "sheet_metal_bend", "shell_part", "stack_components",
    "sweep_cut", "sweep_sketch",
})

GROUPS = {
    "read_only": READ_ONLY, "planning": PLANNING, "document": DOCUMENT, "model": MODEL,
}

# Can lose existing work or overwrite a user's file. Ordinary features (cuts
# included) are not here: they add to the tree and can be undone.
DESTRUCTIVE = frozenset({
    "close_active_document", "delete_configuration", "delete_faces",
    "run_batch_job", "run_macro_job", "save_active_document", "save_as", "undo",
})

# Repeating the same call leaves the same state.
IDEMPOTENT = frozenset({
    "activate_configuration", "modify_dimension", "rollback_to_end",
    "rollback_to_feature", "set_component_suppression",
    "set_components_suppression", "set_global_variable", "set_mate_suppression",
    "set_material",
})

# Only a VBA macro can reach beyond the local CAD session.
OPEN_WORLD = frozenset({"run_macro_job"})

# An end-of-build check. Running one restarts the run limits.
VERIFIERS = frozenset({
    "verify_against_spec", "verify_assembly_report", "verify_build_report",
})

# Reads that never look at the open document, so they don't count as having
# checked its state after a run of failures.
_OFFLINE_READS = frozenset({
    "list_capabilities", "list_materials", "list_recent_plans",
    "profile_properties", "query_part_library", "search_part_catalog",
    "verify_setup",
})
LIVE_READS = READ_ONLY - _OFFLINE_READS


def annotations_for(name: str) -> ToolAnnotations:
    """MCP annotations for a tool. Raises if the tool is not classified."""
    groups = [group for group, names in GROUPS.items() if name in names]
    if len(groups) != 1:
        raise ValueError(
            f"Tool {name!r} must be in exactly one group of tool_policy.py; found {groups}."
        )
    if groups == ["read_only"]:
        return ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    return ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=name in DESTRUCTIVE,
        idempotentHint=name in IDEMPOTENT,
        openWorldHint=name in OPEN_WORLD,
    )
