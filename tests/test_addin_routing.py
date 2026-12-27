import pytest

from solidworks_harness.addin_client import _batch_needs_com


@pytest.mark.parametrize("tool, flt, needs_com", [
    ("fillet", {"geom": "circle", "radius_mm": 5}, False),
    ("fillet", {"geom": "circle", "closed": True}, True),
    ("chamfer", {"within_mm": [0, 0, 0, 1, 1, 1]}, True),
    ("create_sketch_on_face", {"geom": "planar", "normal_axis": "+z"}, False),
    ("create_sketch_on_face", {"direction": "z"}, True),
    ("create_sketch_on_face", {"radius_mm": 5}, True),
])
def test_selector_keys_the_addin_refuses_go_to_com(tool, flt, needs_com):
    assert _batch_needs_com([{"tool": tool, "args": {"selector": {"filter": flt}}}]) is needs_com


def test_origin_axis_letters_go_to_com():
    for tool, key in (("circular_pattern", "axis_name"), ("linear_pattern", "direction_reference")):
        assert _batch_needs_com([{"tool": tool, "args": {key: "z"}}])
        assert not _batch_needs_com([{"tool": tool, "args": {key: "Axis1"}}])
