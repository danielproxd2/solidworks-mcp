import pytest
from mcp.server.fastmcp.exceptions import ToolError

from solidworks_harness import server
from solidworks_harness.guarded_mcp import RunLimits


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


# --- unknown arguments ------------------------------------------------------


def test_misspelled_argument_is_rejected_before_anything_runs(call):
    call("new_part")
    call("create_sketch", plane_name="front")
    call("create_rectangle", x1_mm=0, y1_mm=0, x2_mm=50, y2_mm=30)
    with pytest.raises(ToolError, match=r"'direction' \(did you mean 'reverse_direction'\?\)"):
        call("extrude_sketch", depth_mm=10, direction="reverse")
    assert call("get_feature_inventory")["feature_count"] == 0


def test_schemas_publish_the_rule(tools):
    assert all(t.inputSchema["additionalProperties"] is False for t in tools.values())


def test_misspelled_key_in_a_dict_argument_is_rejected(call):
    with pytest.raises(ToolError, match="offset"):
        call("capture_views", views=["iso"], section={"plane": "front", "offset": 5})
    with pytest.raises(ToolError, match="alignment"):
        call("place_and_mate", component_name="a", origin_mm=[0, 0, 0], mates=[{
            "type": "coincident", "entity1_id": "Top", "entity2_id": "Top",
            "component2_name": "b", "alignment": "ANTIALIGNED",
        }])


# --- run limits -------------------------------------------------------------


def test_repeated_failures_stop_changes_until_the_model_is_read(call):
    call("new_part")
    for _ in range(6):
        with pytest.raises(ToolError, match="Error executing"):
            call("extrude_sketch", depth_mm=10)
    with pytest.raises(ToolError, match="last 6 model changes failed"):
        call("create_sketch", plane_name="front")
    call("list_capabilities")  # does not look at the model, so does not unlock
    with pytest.raises(ToolError, match="Not run"):
        call("create_sketch", plane_name="front")
    call("undo")  # the way out is never limited
    call("get_feature_inventory")
    call("create_sketch", plane_name="front")


def test_in_band_failure_counts_but_a_preview_does_not(call):
    bad = [{"tool": "create_circle", "args": {"nope": 1}}]
    assert call("execute_batch", ops=bad)["ok"] is False
    assert server.mcp.limits.failures == 1
    call("build_part_dsl", dry_run=True,
         script="Part().sketch('front').circle(0,0,20).extrude(30)")
    with pytest.raises(ToolError, match="Invalid DSL"):
        call("build_part_dsl", dry_run=True, script="Part(")
    assert (server.mcp.limits.failures, server.mcp.limits.changes) == (1, 1)


def test_change_limit_is_cleared_by_a_verification(call, monkeypatch):
    monkeypatch.setattr(server.mcp, "limits", RunLimits(max_changes=2))
    call("create_sketch", plane_name="front")
    call("create_line", x1_mm=0, y1_mm=0, x2_mm=5, y2_mm=0)
    with pytest.raises(ToolError, match="2 model changes without a verification"):
        call("create_line", x1_mm=5, y1_mm=0, x2_mm=5, y2_mm=5)
    assert call("verify_against_spec", expected_size_mm=[1, 1, 1])["ok"] is False
    call("create_line", x1_mm=5, y1_mm=0, x2_mm=5, y2_mm=5)


def test_time_limit_applies_to_a_streak_and_not_to_a_pause():
    clock = Clock()
    limits = RunLimits(max_minutes=60, clock=clock)
    for minute in (0, 30, 59):
        clock.now = minute * 60
        limits.check("fillet")
        limits.record("fillet", ok=True)
    clock.now = 61 * 60
    with pytest.raises(ToolError, match="60 minutes"):
        limits.check("fillet")
    clock.now = 59 * 60 + 60 * 60  # an hour after the last change
    limits.check("fillet")


def test_limits_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("SOLIDWORKS_HARNESS_MUTATOR_CAP", "0")
    monkeypatch.setenv("SOLIDWORKS_HARNESS_CONSEC_FAIL_CAP", "2")
    limits = RunLimits.from_env()
    for _ in range(500):
        limits.check("fillet")
        limits.record("fillet", ok=True)
    assert limits.max_failures == 2
    monkeypatch.setenv("SOLIDWORKS_HARNESS_MUTATOR_CAP", "many")
    with pytest.raises(ValueError, match="MUTATOR_CAP must be a number"):
        RunLimits.from_env()


def test_server_reports_its_own_version():
    from importlib.metadata import version

    options = server.mcp._mcp_server.create_initialization_options()
    assert options.server_version == version("solidworks-harness")
