import re
from types import SimpleNamespace

import pandas as pd
import pytest

from verifier_worker import checks, workflow
from verifier_worker.forwarding import Forwarding, Graph, parse_table


def iface(node, name):
    return SimpleNamespace(hostname=node, interface=name)


class Fake:
    """a - b - d and a - c - d. d owns 192.0.2.0/24 on a loopback, and routes are given per test."""

    def __init__(self, routes, table=False):
        links = {("a", "e0"): "10.0.0.0", ("b", "e0"): "10.0.0.1", ("a", "e1"): "10.0.0.2", ("c", "e0"): "10.0.0.3",
                 ("b", "e1"): "10.0.0.4", ("d", "e0"): "10.0.0.5", ("c", "e1"): "10.0.0.6", ("d", "e1"): "10.0.0.7"}
        connected = [dict(Node=n, VRF="default", Network=f"{ip.rsplit('.', 1)[0]}.{int(ip.rsplit('.', 1)[1]) // 2 * 2}/31",
                          Next_Hop_IP="AUTO", Next_Hop_Interface=i, Protocol="connected") for (n, i), ip in links.items()]
        lo = dict(Node="d", VRF="default", Network="192.0.2.0/24", Next_Hop_IP="AUTO", Next_Hop_Interface="Loopback1", Protocol="connected")
        rows = connected + [lo] + [dict(Node=n, VRF="default", Network=p, Next_Hop_IP=h, Next_Hop_Interface="dynamic", Protocol="ospf")
                                   for n, p, h in routes]
        frames = dict(
            ipOwners=[dict(Node=n, IP=ip) for (n, _), ip in links.items()], routes=rows,
            interfaceProperties=[dict(Interface=iface(n, i), Outgoing_Filter_Name=None) for n, i in links],
        )
        self.q = SimpleNamespace(**{k: self.question(v) for k, v in frames.items()})

    @staticmethod
    def question(rows):
        return lambda **kw: SimpleNamespace(answer=lambda **kw: SimpleNamespace(frame=lambda: pd.DataFrame(rows)))


NET = "192.0.2.0/24"
BOTH = [("a", NET, "10.0.0.1"), ("a", NET, "10.0.0.3"), ("b", NET, "10.0.0.5"), ("c", NET, "10.0.0.7")]


def test_properties_over_two_paths():
    f = Forwarding(Fake(BOTH), "s")
    assert all(f.holds("reachability", n, NET) for n in "abcd")
    assert f.holds("load_balancing", "a", NET, count=2) and not f.holds("load_balancing", "a", NET, count=3)
    assert not f.holds("waypointing", "a", NET, waypoint="b")
    assert not f.holds("isolation", "a", NET)


def test_a_single_path_makes_its_transit_device_a_waypoint():
    f = Forwarding(Fake([r for r in BOTH if r[2] != "10.0.0.3"]), "s")
    assert f.holds("waypointing", "a", NET, waypoint="b") and not f.holds("waypointing", "a", NET, waypoint="c")
    assert not f.holds("load_balancing", "a", NET, count=2)


def test_isolation_needs_a_route_and_no_route_is_neither():
    # a routes to the far link b-d, which no device accepts. c has no route to it.
    f = Forwarding(Fake([("a", "10.0.0.4/31", "10.0.0.1")]), "s")
    assert f.holds("isolation", "a", "10.0.0.4/31") and not f.holds("reachability", "a", "10.0.0.4/31")
    assert not f.holds("isolation", "c", "10.0.0.4/31") and not f.holds("reachability", "c", "10.0.0.4/31")
    assert "no route" in f.describe("c", "10.0.0.4/31")


def test_a_next_hop_is_followed_through_the_routing_table():
    f = Forwarding(Fake([("a", NET, "10.0.0.5"), ("a", "10.0.0.4/31", "10.0.0.1"), ("b", NET, "10.0.0.5")]), "s")
    assert f.graphs[NET].next_hops["a"] == {"b"}
    assert f.holds("waypointing", "a", NET, waypoint="b")


def test_a_forwarding_loop_is_isolated():
    f = Forwarding(Fake([("a", NET, "10.0.0.1"), ("b", NET, "10.0.0.0")]), "s")
    assert f.holds("isolation", "a", NET) and f.holds("isolation", "b", NET)


def test_empty_graph():
    assert Graph().members == set() and Graph().reaching() == set()


TABLE = """Please fix this.
desired,type,node,prefix,waypoint,num_routes
present,reachability,A,192.0.2.0/24,,
absent,waypointing,a,192.0.2.0/24,b,
present,load_balancing,a,192.0.2.0/24,,2
present,nonsense,a,192.0.2.0/24,,
present,isolation,a,not-a-prefix,,"""


def test_a_formal_list_is_taken_as_written():
    rows = parse_table(TABLE)
    assert [(r["property"], r["expect"], r["waypoint"], r["count"]) for r in rows] == [
        ("reachability", "present", None, None), ("waypointing", "absent", "b", None), ("load_balancing", "present", None, 2)]
    assert rows[0]["node"] == "a"
    assert parse_table("make a reach b, please, now") == []


def test_check_specs_are_validated():
    inv = {n: {"filters": [], "policies": [], "interfaces": []} for n in "ab"}
    base = dict(requirement="R1", kind="forwarding", description="x", node="a", expect="present", prefix=NET)
    assert not checks.spec_errors(checks.Check(**base, property="reachability"), inv)
    assert checks.spec_errors(checks.Check(**base), inv)
    assert checks.spec_errors(checks.Check(**base, property="waypointing", waypoint="zz"), inv)
    assert checks.spec_errors(checks.Check(**base, property="load_balancing"), inv)


# --- the repair conversation, with a scripted model and a one-line "network" ---


class World:
    """The file says which properties hold: 'good' anywhere in it meets the check, 'harm' loses a path."""

    def __init__(self, script):
        self.script, self.asked, self.seen, self.looked = script, [], [], []

    def deps(self):
        def run_checks(specs, candidate):
            text = (candidate or {"files": {"a.cfg": "bad\nkeep\n"}})["files"]["a.cfg"]
            return [dict(index=i, requirement="R1", description=c["description"], kind=c["kind"],
                         status="pass" if "good" in text else "fail", evidence="seen") for i, c in enumerate(specs)]

        def side_effects(candidate, specs):
            bad = "harm" in candidate["files"]["a.cfg"]
            return [dict(name="Lost paths", status="fail" if bad else "pass", summary="lost", items=["x"] if bad else [])]

        def make_candidate(number, files, summary, diff):
            key = str(hash(files["a.cfg"]))
            return dict(id=key, content_hash=key, changed=["a.cfg"], snapshot=key, report={}, files=files)

        def repair(task, try_change, show, calls):
            self.asked.append(task)
            for edits, start_over in self.script:
                self.seen.append(try_change("why", [dict(path="a.cfg", search=s, replace=r) for s, r in edits], start_over)[0])
            return "done", []

        def no_model(*a, **k):
            raise AssertionError("a formal list needs no model reading")

        return workflow.Deps(
            ask=no_model, investigate=no_model, files={"a.cfg": "bad\nkeep\n"}, parsed_files=[dict(path="a.cfg", status="PASSED", format="x", nodes=["a"])],
            inventory={n: {"filters": [], "policies": [], "interfaces": []} for n in "ab"},
            run_checks=run_checks, side_effects=side_effects, make_candidate=make_candidate, repair=repair,
            look_at=lambda files, c: self.looked.append((files["a.cfg"], c and c["snapshot"])))

    def run(self):
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.types import Command

        graph = workflow.build(self.deps(), InMemorySaver())
        thread = {"configurable": {"thread_id": "t"}}
        graph.invoke({"mode": "change", "intent": TABLE}, thread)
        assert graph.get_state(thread).next == ("review_checks",)  # a person sees the checks before any edit
        graph.invoke(Command(resume={"by": "me", "drop": []}), thread)
        return graph.get_state(thread)


def test_edits_build_on_each_other_and_a_pass_waits_for_approval():
    world = World([([("keep", "kept")], False), ([("bad", "good")], False)])
    state = world.run()
    assert state.next == ("approve",)
    assert [a["passed"] for a in state.values["attempts"]] == [False, True]
    assert "+kept" in state.values["attempts"][-1]["diff"] and "+good" in state.values["attempts"][-1]["diff"]
    assert "0 of 3" in world.seen[0] and "3 of 3" in world.seen[1]


def test_a_passing_change_outranks_a_later_experiment():
    state = World([([("bad", "good")], False), ([("keep", "harm")], False)]).run()
    assert state.next == ("approve",)
    assert "harm" not in state.values["attempts"][-1]["diff"] and len(state.values["attempts"]) == 2


def test_a_change_that_loses_paths_is_never_offered():
    state = World([([("bad", "good harm")], False)]).run()
    assert state.next == () and state.values["outcome"] == "not_validated"


def test_wrong_edits_change_nothing_and_no_try_is_not_a_success():
    world = World([([("missing", "x")], False)])
    state = world.run()
    assert "No edits were applied" in world.seen[0]
    assert state.values["outcome"] == "not_validated"


def test_start_over_uses_the_original_files():
    world = World([([("keep", "harm")], False), ([("bad", "good")], True)])
    state = world.run()
    assert state.next == ("approve",) and "harm" not in state.values["attempts"][-1]["diff"]


def test_the_request_and_only_failing_properties_reach_the_model():
    world = World([])
    world.run()
    assert "Please fix this." in world.asked[0] and len(re.findall(r"^- \[fail\]", world.asked[0], re.M)) == 3


@pytest.mark.parametrize("kind", ["reachability", "isolation"])
def test_many_failures_are_grouped_by_device(kind):
    rows = [dict(property=kind, node="a", prefix=f"192.0.2.{i}/32", expect="present", waypoint=None, count=None) for i in range(30)]
    specs = workflow._listed_checks(rows)
    text = workflow._forwarding_results(specs, [dict(index=i, status="fail", description=c["description"], evidence="e")
                                                for i, c in enumerate(specs)])
    assert text.count("\n") == 0 and "Same for 29 more" in text


def test_spacing_differences_do_not_waste_a_try():
    files = {"a.cfg": "interface e0\n\n ip address 1.1.1.1\n!\ninterface e1\n ip address 2.2.2.2\n"}
    edit = workflow._align(files, workflow.Edit(path="a.cfg", search="  interface e0\nip address  1.1.1.1", replace="interface e0\n ip address 3.3.3.3"))
    out, problems = workflow.apply_edits(files, [edit])
    assert not problems and out["a.cfg"].startswith("interface e0\n ip address 3.3.3.3\n!\n")
    vague = workflow.Edit(path="a.cfg", search="ip  address", replace="x")
    assert workflow._align(files, vague) == vague


class Scripted:
    """A model that replays replies. Each is a list of tool calls, text, or None for a cut-off turn."""

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        from langchain_core.messages import AIMessage

        self.prompts.append(list(messages))
        reply = self.replies.pop(0)
        if reply is None:
            return AIMessage("", response_metadata={"finish_reason": "length"})
        if isinstance(reply, str):
            return AIMessage(reply)
        return AIMessage("", tool_calls=[dict(name=n, args=a, id=f"c{len(self.prompts)}-{i}") for i, (n, a) in enumerate(reply)])


def converse(monkeypatch, replies, passes=(), calls=8):
    from verifier_worker import agent

    monkeypatch.setattr(agent, "system_prompt", lambda ctx: "system")
    ctx = agent.Context("s", {"a.cfg": "x"}, [], None, None)
    verdicts = iter(passes)
    model = Scripted(replies)
    out = agent.repair(model, ctx, "task", lambda *a: ("verdict", next(verdicts)), lambda p: f"graph {p}", calls)
    return model, out


TRY = [("try_change", {"summary": "s", "edits": [{"path": "a.cfg", "search": "x", "replace": "y"}]})]
LOOK = [("show_forwarding", {"prefix": NET})]


def test_a_cut_off_reply_is_dropped_and_the_repair_goes_on(monkeypatch):
    model, (answer, _) = converse(monkeypatch, [None, TRY, "done"], [True])
    assert answer == "done" and "cut off" in model.prompts[1][-1].content and len(model.prompts[1]) == 3


def test_answering_without_a_passing_change_is_sent_back(monkeypatch):
    model, (answer, _) = converse(monkeypatch, ["I think it is e0", TRY, "still sure", TRY, "done"], [False, True])
    assert answer == "done" and "No change has passed" in model.prompts[1][-1].content


def test_a_repair_that_only_looks_is_told_to_try(monkeypatch):
    model, _ = converse(monkeypatch, [LOOK] * 5 + [TRY, "done"], [True], calls=8)
    assert "Call try_change now" in model.prompts[4][-1].content
    assert any("Same result" in str(m.content) for m in model.prompts[2])


def test_a_repair_ends_soon_after_passing(monkeypatch):
    model, (_, steps) = converse(monkeypatch, [TRY] + [LOOK] * 7, [True], calls=8)
    assert len(model.prompts) == 3


def test_lookups_follow_the_working_copy():
    world = World([([("keep", "kept")], False), ([("missing", "x")], False), ([("kept", "keep")], False)])
    world.run()
    (first, snapshot), back = world.looked  # the rejected edit in between moved nothing
    assert "kept" in first and snapshot and back == ("bad\nkeep\n", None)


def test_context_shows_the_working_copy_and_returns_to_the_original():
    from dataclasses import replace

    from verifier_worker import agent

    asked = []

    class Batfish:
        class q:
            @staticmethod
            def routes():
                class Answer:
                    def answer(self, **kwargs):
                        import pandas as pd

                        asked.append(kwargs)
                        return type("F", (), {"frame": lambda s: pd.DataFrame({"x": [1]})})()
                return Answer()

    ctx = agent.Context("s", {"a.cfg": "old"}, [], None, Batfish())
    live = replace(ctx)
    tools = {t.name: t for t in agent.build_tools(live)}
    live.look_at({"a.cfg": "new"}, {"snapshot": "try1", "report": {"files": []}}, ctx)
    assert "new" in tools["read_config"].invoke({"path": "a.cfg"}) and ctx.files == {"a.cfg": "old"}
    tools["batfish_question"].invoke({"question": "routes"})
    live.look_at(ctx.files, None, ctx)
    assert "old" in tools["read_config"].invoke({"path": "a.cfg"})
    tools["batfish_question"].invoke({"question": "routes"})
    assert asked == [{"snapshot": "try1"}, {}]


def test_a_lookup_runs_again_after_a_try(monkeypatch):
    model, _ = converse(monkeypatch, [LOOK, TRY, LOOK, TRY, "done"], [False, True])
    assert model.prompts[3][-1].content == f"graph {NET}"


def _tried(round, held, harm=False):
    return dict(round=round, passed=False, side_effects=[dict(status="fail" if harm else "pass")],
                validation=[dict(index=i, status="pass" if i in held else "fail") for i in range(4)])


def test_the_best_partial_repair_is_kept():
    start = _tried(0, {0})["validation"]
    tries = [_tried(1, {0, 1}), _tried(2, {0, 1, 2}), _tried(3, {0, 1, 2}, harm=True), _tried(4, {1, 2, 3}), dict(round=5, passed=False)]
    assert workflow._best_partial(tries, start)["round"] == 2
    assert workflow._best_partial([_tried(1, {0}), dict(round=2, passed=False)], start) is None


def test_a_partial_repair_is_shown_but_never_offered():
    state = World([([("bad", "good harm")], False), ([("harm", "harm more")], False)]).run()
    last = state.values["attempts"][-1]
    assert state.next == () and state.values["outcome"] == "not_validated"
    assert last["round"] == 1 and last["partial"] and "incomplete: it meets 3 of 3" in state.values["headline"]
