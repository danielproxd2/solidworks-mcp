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


def test_volume_alone_is_compared_but_is_not_a_pass(call):
    volume = call("get_mass_properties")["volume_mm3"]
    for expected, close in ((volume, True), (volume * 100, False)):
        report = call("verify_build_report", expected_volume_mm3=expected)
        assert (report["ok"], report["verdict"]) == (None, "NOT_CHECKED")
        assert report["volume_check"]["within_order_of_magnitude"] is close
        assert "expected_volume_mm3 is only a rough check" in report["message"]


def test_volume_never_decides_the_verdict(call):
    volume = call("get_mass_properties")["volume_mm3"]
    report = call(
        "verify_build_report", expected_size_mm=MOCK_SIZE, expected_volume_mm3=volume * 100
    )
    assert report["verdict"] == "PASS"
    assert report["bbox_check"]["volume"]["within_order_of_magnitude"] is False
    assert "volume_check" not in report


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


def test_holes_are_listed_on_a_part_without_a_cut_feature(call, monkeypatch):
    from solidworks_harness import server

    call("new_part")
    call("create_sketch", plane_name="front")
    call("create_rectangle", x1_mm=0, y1_mm=0, x2_mm=100, y2_mm=50)
    call("extrude_sketch", depth_mm=10)
    hole = {"type": "cylindrical", "concave": True, "radius_mm": 4, "axis": [0, 0, 1],
            "centroid_mm": [50, 25, 5], "box_mm": [46, 21, 0, 54, 29, 10]}
    monkeypatch.setattr(server.client, "list_faces", lambda *a, **k: [hole])
    assert call("verify_build_report")["bores"][0]["diameter_mm"] == 8


def test_size_tolerance_is_tight_and_can_be_set(call):
    off_by_one = [MOCK_SIZE[0] + 1, *MOCK_SIZE[1:]]
    report = call("verify_build_report", expected_size_mm=off_by_one)
    assert report["verdict"] == "FAIL"
    assert report["message"] == "Failed: size."
    assert call("verify_build_report", expected_size_mm=off_by_one, size_tolerance_mm=2)["ok"]


def test_a_failed_report_names_every_failed_check(call):
    report = call("verify_build_report", expected_size_mm=[1, 2, 3], expected_feature_count=99)
    assert report["message"] == "Failed: size, feature count."


def test_advice_after_a_rollback_does_not_name_the_removed_sketch():
    from solidworks_harness.solidworks import _sketch_state_note, _stamp_sketch_after_rollback

    text = "No geometry. " + _sketch_state_note(False, None, "Sketch8")
    failure = _stamp_sketch_after_rollback({"error": {"message": text}}, (False, None))
    message = failure["error"]["message"]
    assert "Sketch8" not in message
    assert message.startswith("No geometry. The batch was rolled back")


def test_a_batch_whose_cut_leaves_several_bodies_warns(call, monkeypatch):
    from solidworks_harness import server

    call("new_part")
    summary = {"feature_count": 2, "solid_bodies": 3}
    monkeypatch.setattr(server, "_cheap_build_summary", lambda: summary)
    block = [
        {"tool": "create_sketch", "args": {"plane_name": "front"}},
        {"tool": "create_rectangle", "args": {"x1_mm": 0, "y1_mm": 0, "x2_mm": 50, "y2_mm": 20}},
    ]
    boss = call("execute_batch", ops=[*block, {"tool": "extrude_sketch", "args": {"depth_mm": 9}}])
    assert boss["ok"] and "warning" not in boss
    cut = call("execute_batch", ops=[*block, {"tool": "extrude_cut", "args": {"depth_mm": 3}}])
    assert cut["ok"] and "3 separate solid bodies" in cut["warning"]


def test_open_document_says_when_it_was_already_open(call, monkeypatch):
    from solidworks_harness import server

    answer = {"name": "a", "opened": True, "errors": 0, "warnings": 128}
    monkeypatch.setattr(server.client, "open_document", lambda path: answer)
    assert "already open" in call("open_document", path="a.SLDPRT")["note"]
    answer["warnings"] = 0
    assert "note" not in call("open_document", path="a.SLDPRT")
