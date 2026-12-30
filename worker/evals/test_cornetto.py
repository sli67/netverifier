"""Local tests for the Cornetto adapter. No downloaded dataset or credentials required."""

import json

import pytest

from . import cornetto as c


def test_pilot_sample_is_pinned_and_excludes_the_worked_example():
    assert c.EXAMPLE not in c.sample()
    assert c.sample() == [f"scenario-{i:03}" for i in (
        8, 9, 10, 24, 25, 28, 30, 37, 57, 59, 64, 72, 110, 141, 153, 165, 175, 190, 191, 230
    )]


def test_solver_gets_only_sampled_violations_in_correct_direction(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "DATA", tmp_path)
    monkeypatch.setattr(c, "LIST", "10")
    c.shown_percent.cache_clear()
    path = c.specfile("sample", 10)
    path.parent.mkdir(parents=True)
    path.write_text(
        "predicate_type,node,prefix,waypoint,num_routes,sources\n"
        "isolation,r1,10.0.0.0/24,,,broken_added\n"
        "waypointing,r2,10.0.0.0/24,r3,,broken_removed\n"
        "load_balancing,r4,10.0.1.0/24,,2,broken_removed\n"
        "isolation,r5,10.0.0.0/24,,,intact\n"
    )
    c.specfile("sample", 100).write_text("private reference")
    intent = c.request("sample")
    assert "absent,isolation,r1" in intent
    assert "present,waypointing,r2,10.0.0.0/24,r3" in intent
    assert "present,load_balancing,r4,10.0.1.0/24,,2" in intent
    assert "r5" not in intent and "private reference" not in intent


def test_metrics_include_failures_and_distinguish_regressions():
    rows = []
    for arm in c.ARMS:
        base = dict(arm=arm, seconds=4, tokens=50, calls=1)
        rows.extend([
            dict(**base, changed_files=1, fixed=3, side_effects=0, fix_rate=1, passed=True),
            dict(**base, changed_files=2, fixed=2, side_effects=1, fix_rate=0.5, passed=False),
            dict(**base, changed_files=0, fixed=0, side_effects=0, fix_rate=0, passed=False),
        ])
    for m in c.metrics(rows).values():
        assert m["complete_rate"] == 1 / 3
        assert m["mean_fix_rate"] == 0.5
        assert m["regressions"] == m["partial"] == 1
        assert m["changed"] == 2


def test_stale_trial_cannot_be_scored(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "request", lambda case: "current request")
    path = tmp_path / "stale.json"
    path.write_text(json.dumps({"lab": "cornetto", "intent": "different request"}))
    with pytest.raises(ValueError, match="inputs changed"):
        c.load_trial(path, "sample", "react", "0", {})


def test_saved_split_holds_back_210_cases():
    split = json.loads((c.ROOT / "cornetto-split.json").read_text())
    assert split["dataset"] == c.DATA_REV and split["example"] == c.EXAMPLE
    assert split["development"] == c.sample()
    assert len(split["validation"]) == 50 and len(split["test"]) == 160
    assert set(split["test_seen_topology"]) < set(split["test"])
    assert len(split["test_seen_topology"]) == 12
    cases = [c.EXAMPLE, *split["development"], *split["validation"], *split["test"]]
    assert sorted(cases) == [f"scenario-{i:03}" for i in range(1, 232)]


def test_recorded_thinking_preserves_history_and_rejects_mixed_runs():
    for mode in ("disabled", "enabled"):
        assert c.recorded_thinking([{"thinking": mode}]) == mode
    with pytest.raises(ValueError, match="mix thinking modes"):
        c.recorded_thinking([{"thinking": "enabled"}, {"thinking": "disabled"}])


def test_author_uses_only_published_violations_and_deferred_verification(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from . import cornetto_author

    monkeypatch.setattr(c, "DATA", tmp_path)
    monkeypatch.setattr(c, "LIST", "10")
    c.shown_percent.cache_clear()
    path = c.specfile("sample", 10)
    path.parent.mkdir(parents=True)
    path.write_text(
        "predicate_type,node,prefix,waypoint,num_routes,sources\n"
        "isolation,r1,10.0.0.0/24,,,broken_added\n"
        "waypointing,r2,10.0.1.0/24,r3,,broken_removed\n"
        "isolation,r5,10.0.2.0/24,,,intact\n"
    )
    topology = tmp_path / "sample/data_and_metrics/topology.json"
    topology.parent.mkdir()
    topology.write_text("{}")
    env = cornetto_author.environment(SimpleNamespace(ToolEnvironment=dict), "sample", {"r1.cfg": "input"})
    assert env["verification_mode"] == "post_hoc"
    assert env["specification_csv_path"] is None and not env["original_configs"]
    assert env["violated_specs"] == ["isolation,r1,10.0.0.0/24,,,broken_added",
                                     "waypointing,r2,10.0.1.0/24,r3,,broken_removed"]
    with pytest.raises(AssertionError):
        env["evaluator"]()


def test_author_chat_uses_upstream_history_once():
    from unittest.mock import Mock
    from langchain_core.messages import HumanMessage, SystemMessage
    from .cornetto_author import Chat

    model = Mock()
    chat = Chat(model)
    messages = [SystemMessage("system"), HumanMessage("task")]
    for message in messages:
        chat.memory.chat_memory.add_message(message)
    chat.invoke(messages[-1:])
    model.invoke.assert_called_once_with(messages)


def test_solver_gets_the_largest_list_that_fits_as_upstream_selects_it(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "DATA", tmp_path)
    monkeypatch.setattr(c, "LIST", "cornetto")
    monkeypatch.setattr(c, "MAX_LIST_TOKENS", 60)
    head = "predicate_type,node,prefix,waypoint,num_routes,sources\n"
    broken = "isolation,r{},10.0.0.0/24,,,broken_added\n"
    for case, rows in (("small", 2), ("large", 40)):
        c.specfile(case, 100).parent.mkdir(parents=True)
        c.specfile(case, 100).write_text(
            head + "".join(broken.format(i) for i in range(rows)) + "isolation,r99,10.0.0.0/24,,,intact\n"
            "isolation,r98,10.0.0.0/24,,,broken_removed|intact\n")
        c.specfile(case, 10).write_text(head + broken.format(7))
    c.shown_percent.cache_clear()
    assert c.shown_percent("small") == 100 and c.shown_percent("large") == 10
    small = c.request("small")
    assert "lists the violated" in small and small.count("isolation,r") == 2 and "r99" not in small and "r98" not in small
    assert "gives a sample" in c.request("large")
    c.shown_percent.cache_clear()


def test_the_saved_comparison_matches_the_write_up():
    folder = c.ROOT / "comparison"
    cases = json.loads((folder / "cases.json").read_text())["cases"]
    saved = json.loads((folder / "scores.json").read_text())
    arms = {arm: [r for r in saved if r["arm"] == arm] for arm in ("agent", "cornetto")}
    arms["checking"] = json.loads((folder / "scores-checking.json").read_text())
    split = json.loads((c.ROOT / "cornetto-split.json").read_text())
    assert len(set(cases)) == 50 and set(cases) <= set(split["test"])
    for rows in arms.values():
        assert sorted(r["case"] for r in rows) == sorted(cases)
        assert all(r["passed"] == (r["not_fixed"] == r["side_effects"] == 0 and r["fixed"] > 0) for r in rows)
    assert {arm: sum(r["passed"] for r in rows) for arm, rows in arms.items()} == {"agent": 44, "cornetto": 18, "checking": 19}
