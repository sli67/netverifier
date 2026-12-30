"""Check specifications are validated in code before anything runs on Batfish."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from verifier_worker import checks

INVENTORY = {"edge1": {"filters": [], "policies": ["ISP-A-OUT"], "interfaces": []}}


def policy_check(**fields):
    base = {"requirement": "R1", "kind": "route_policy", "description": "d", "node": "edge1",
            "expect": "deny", "policy": "ISP-A-OUT", "prefix": "8.8.8.0/24:24-32"}  # fmt: skip
    return checks.Check(**{**base, **fields})


def test_communities_may_be_negated_but_must_be_one_community():
    assert checks.spec_errors(policy_check(communities="65001:100"), INVENTORY) == []
    assert checks.spec_errors(policy_check(communities="!65001:100"), INVENTORY) == []
    for bad in ("65001:100,65001:200", "not 65001:100", "/^65001:/"):
        assert "communities must be one community" in checks.spec_errors(policy_check(communities=bad), INVENTORY)[0]


@pytest.mark.parametrize("removed", [False, True])
def test_policy_diff_does_not_hide_later_policy_names(monkeypatch, removed):
    def inventory(bf, snapshot):
        policies = ["ISP-A-OUT"]
        if snapshot == "base" or not removed:
            policies.append("NO-TRANSIT")
        return {"edge1": {"policies": policies}}

    monkeypatch.setattr(checks, "inventory_of", inventory)
    bf = MagicMock()
    diff = {"Input_Route": SimpleNamespace(network="8.8.8.0/24", communities=[]),
            "Reference_Action": "permit", "Snapshot_Action": "deny"}
    frame = bf.q.compareRoutePolicies.return_value.answer.return_value.frame.return_value
    frame.iterrows.side_effect = [[(0, diff)], []]
    report = {"files": [{"path": "edge", "nodes": ["edge1"], "status": "PASSED"}], "issues": []}
    effects = checks.side_effects(bf, "base", "candidate", report, report, [policy_check().model_dump()], ["edge"])
    policies = next(e for e in effects if e["name"] == "Routing policies")
    assert policies["status"] == ("fail" if removed else "review")
    assert ("edge1 NO-TRANSIT: removed" in policies["items"]) is removed
    assert bf.q.compareRoutePolicies.call_count == (1 if removed else 2)


def test_numeric_router_is_looked_up_raw_and_quoted_in_routes():
    check = checks.Check(requirement="R1", kind="route", description="route", node="1_edge",
                         expect="absent", prefix="192.0.2.0/24")
    assert checks.spec_errors(check, {"1_edge": INVENTORY["edge1"]}) == []
    bf = MagicMock()
    assert checks._run(bf, check, "base")[0]
    bf.q.routes.assert_called_once_with(nodes='"1_edge"', network=check.prefix)
    assert check.node == "1_edge"


@pytest.mark.parametrize("interface, expected", [(None, '"1_edge"'), ("eth0", '@enter("1_edge"[eth0])')])
def test_reachability_encodes_only_the_device(interface, expected):
    check = checks.Check(requirement="R1", kind="reachability", description="reachable", node="1_edge",
                         expect="success", dst_ips="192.0.2.1", enter_interface=interface)
    bf = MagicMock()
    assert checks._run(bf, check, "base")[0]
    assert bf.q.reachability.call_args.kwargs["pathConstraints"].startLocation == expected
