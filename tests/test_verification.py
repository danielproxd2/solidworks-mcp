import pytest

MOCK_SIZE = [100.0, 50.0, 25.0]


@pytest.mark.parametrize("compact", [True, False])
def test_report_without_expectations_is_not_a_pass(call, compact):
    report = call("verify_build_report", compact=compact)
    assert report["ok"] is None
    assert report["verdict"] == "NOT_CHECKED"
    assert "expected_size_mm" in report["message"]


def test_report_passes_and_fails_on_a_stated_size(call):
    good = call("verify_build_report", expected_size_mm=MOCK_SIZE)
    assert (good["ok"], good["verdict"]) == (True, "PASS")
    assert "message" not in good
    bad = call("verify_build_report", expected_size_mm=[1, 2, 3])
    assert (bad["ok"], bad["verdict"]) == (False, "FAIL")


def test_empty_assembly_is_not_a_pass(call):
    call("new_assembly")
    report = call("verify_assembly_report")
    assert (report["ok"], report["verdict"]) == (None, "NOT_CHECKED")
    report = call("verify_assembly_report", expected_component_count=2)
    assert (report["ok"], report["verdict"]) == (False, "FAIL")


def test_feature_plan_still_runs_and_reports(call):
    call("new_part")
    spec = call(
        "record_drawing_spec",
        source={"type": "text", "path": "synthetic"},
        interpretation="Synthetic plate.",
        archetype="custom",
        dimensions=[],
        features=[],
    )
    report = call("verify_build_report", drawing_spec_id=spec["drawing_spec_id"])
    assert report["verdict"] == "NOT_CHECKED"
