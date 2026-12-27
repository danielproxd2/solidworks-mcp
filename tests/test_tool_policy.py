from itertools import combinations

import pytest

from solidworks_harness import tool_policy as policy
from solidworks_harness.solidworks import _BATCH_MUTATING_OPS


def test_every_tool_is_classified_once_and_no_name_is_stale(tools):
    assert set().union(*policy.GROUPS.values()) == set(tools)
    for a, b in combinations(policy.GROUPS.values(), 2):
        assert not a & b


def test_hint_sets_only_name_tools_that_change_something(tools):
    changing = set(tools) - policy.READ_ONLY
    assert policy.DESTRUCTIVE | policy.IDEMPOTENT | policy.OPEN_WORLD <= changing
    assert policy.VERIFIERS <= policy.LIVE_READS <= policy.READ_ONLY


def test_batch_mutators_are_model_tools(tools):
    assert _BATCH_MUTATING_OPS & set(tools) <= policy.MODEL


def test_annotations_reach_the_client(tools):
    assert tools["list_faces"].annotations.readOnlyHint is True
    delete = tools["delete_faces"].annotations
    assert (delete.readOnlyHint, delete.destructiveHint) == (False, True)
    assert tools["extrude_sketch"].annotations.destructiveHint is False


def test_unclassified_tool_cannot_be_registered():
    with pytest.raises(ValueError, match="exactly one group"):
        policy.annotations_for("brand_new_tool")
