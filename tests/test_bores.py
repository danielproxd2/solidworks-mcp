from solidworks_harness.solidworks import Feature
from solidworks_harness.verification import enumerate_bores, group_bores, without_fillet_faces

BOX = [0, 0, 0, 100, 50, 10]
FEATURES = [Feature("Cut-Extrude1", "cut_extrude", {}), Feature("Fillet1", "fillet", {})]


def wall(x, y, radius, feature, z=(0, 10)):
    return {
        "type": "cylindrical", "concave": True, "radius_mm": radius, "axis": [0, 0, 1],
        "centroid_mm": [x, y, sum(z) / 2], "feature": feature,
        "box_mm": [x - radius, y - radius, z[0], x + radius, y + radius, z[1]],
    }


def bores(faces):
    return group_bores(enumerate_bores(without_fillet_faces(faces, FEATURES), BOX))


def test_identical_holes_are_one_entry():
    [hole] = bores([wall(x, 25, 4, "Cut-Extrude1") for x in (20, 50, 80)])
    assert (hole["diameter_mm"], hole["count"]) == (8, 3)
    assert [c[0] for c in hole["centers_mm"]] == [20, 50, 80]
    assert "split" not in hole and "segments_mm" not in hole


def test_different_holes_stay_apart():
    faces = [wall(20, 25, 4, "Cut-Extrude1"), wall(50, 25, 4, "Cut-Extrude1", z=(4, 10)),
             wall(80, 25, 5, "Cut-Extrude1")]
    assert [b["count"] for b in bores(faces)] == [1, 1, 1]


def test_an_interrupted_bore_keeps_its_segments():
    faces = [wall(50, 25, 4, "Cut-Extrude1", z=z) for z in ((0, 3), (7, 10))]
    [hole] = bores(faces)
    assert hole["split"] is True and hole["segments_mm"] == [[0, 3], [7, 10]]


def test_a_fillet_is_not_a_hole():
    faces = [wall(50, 25, 4, "Cut-Extrude1"), wall(5, 5, 5, "Fillet1")]
    assert [b["features"] for b in bores(faces)] == [["Cut-Extrude1"]]
    # Without the owning feature nothing can be ruled out.
    assert len(bores([wall(50, 25, 4, None), wall(5, 5, 5, None)])) == 2


def test_a_rounded_corner_is_not_a_hole_but_a_slot_end_is_kept():
    corner = {**wall(5, 5, 5, None), "sweep_deg": 90.0}
    slot_end = {**wall(50, 25, 5, None), "sweep_deg": 180.0, "centroid_mm": [47.5, 25, 5],
                "axis_point_mm": [50, 25, 0], "axial_mm": [0, 10]}
    [kept] = bores([corner, slot_end])
    assert kept["centers_mm"] == [[50, 25, 5]]  # on the axis, not the middle of the half face
    assert kept["sweep_deg"] == 180


def test_a_hole_in_two_halves_is_one_hole():
    halves = [{**wall(50, 25, 5, None), "box_mm": box, "axis_point_mm": [50, 25, 3],
               "centroid_mm": [x, 25, 5]}
              for x, box in ((47.5, [45, 20, 0, 50, 30, 10]), (52.5, [50, 20, 0, 55, 30, 10]))]
    [hole] = bores(halves)
    assert (hole["count"], hole["through"], hole["centers_mm"]) == (1, True, [[50, 25, 5]])


def test_depth_comes_from_the_surface_not_the_loose_box():
    # SolidWorks' face box can reach past the face; the axis may point either way.
    hole = {**wall(50, 25, 4, None, z=(-0.1, 10)), "axis": [0, 0, -1], "sweep_deg": 360.0,
            "axis_point_mm": [50, 25, 10], "axial_mm": [0, 10]}
    assert bores([hole])[0]["axial_span_mm"] == [0, 10]


def test_the_sign_of_zero_does_not_split_identical_holes():
    faces = [{**wall(x, 25, 4, None), "axis": axis}
             for x, axis in ((20, [0.0, 0.0, 1.0]), (50, [-0.0, 0.0, 1.0]), (80, [0.0, -0.0, 1.0]))]
    assert [b["count"] for b in bores(faces)] == [3]


def test_a_pattern_and_its_original_are_one_entry():
    [hole] = bores([wall(20, 25, 4, "Cut-Extrude1"), wall(50, 25, 4, "CirPattern1")])
    assert (hole["count"], hole["features"]) == (2, ["Cut-Extrude1", "CirPattern1"])


def test_two_bends_in_line_are_not_half_a_hole():
    bends = [{**wall(50, 25, 1, None, z=z), "sweep_deg": 90.0} for z in ((0, 3), (7, 10))]
    assert bores(bends) == []
    halves = [{**wall(50, 25, 1, None), "sweep_deg": 180.0} for _ in range(2)]
    assert "sweep_deg" not in bores(halves)[0]


def test_a_position_on_a_rounding_edge_does_not_lose_the_chamfer():
    def hole(y, off):
        rim = {"type": "conical", "concave": True, "axis": [0, 0, 1],
               "centroid_mm": [20, y + off, 9.5], "box_mm": [15, y - 5, 9, 25, y + 5, 10]}
        return [{**wall(20, y, 4, "Cut-Extrude1", z=(0, 9)), "axis_point_mm": [20, y, 0]}, rim]

    faces = hole(22.5, 0.001) + hole(-22.5, -0.001) + hole(0, 0)
    assert [(b["count"], b["axial_span_mm"]) for b in bores(faces)] == [(3, [0, 10])]
