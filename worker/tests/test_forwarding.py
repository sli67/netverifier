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
            if "quiet" in candidate["files"]["a.cfg"]:  # a loss small enough for review, which the request does not mention
                return [dict(name="Lost paths", status="review", summary="lost", items=["b no longer reaches x"], unlisted=2)]
            return [dict(name="Lost paths", status="fail" if bad else "pass", summary="lost", items=["x"] if bad else [])]

        def make_candidate(number, files, summary, diff):
            key = str(hash(files["a.cfg"]))
            return dict(id=key, content_hash=key, changed=["a.cfg"], snapshot=key, report={}, files=files)

        def repair(task, try_change, show, calls):
            self.asked.append(task)
            for edits, from_try, *reason in self.script:
                self.seen.append(try_change("why", [dict(path="a.cfg", section="", search=s, replace=r) for s, r in edits], from_try, *reason)[0])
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
    world = World([([("keep", "kept")], None), ([("bad", "good")], None)])
    state = world.run()
    assert state.next == ("approve",)
    assert [a["passed"] for a in state.values["attempts"]] == [False, True]
    assert "+kept" in state.values["attempts"][-1]["diff"] and "+good" in state.values["attempts"][-1]["diff"]
    assert "0 of 3" in world.seen[0] and "3 of 3" in world.seen[1]


def test_a_passing_change_outranks_a_later_experiment():
    state = World([([("bad", "good")], None), ([("keep", "harm")], None)]).run()
    assert state.next == ("approve",)
    assert "harm" not in state.values["attempts"][-1]["diff"] and len(state.values["attempts"]) == 2


def test_a_change_that_loses_paths_is_never_offered():
    state = World([([("bad", "good harm")], None)]).run()
    assert state.next == () and state.values["outcome"] == "not_validated"


def test_an_unmentioned_lost_path_needs_a_reason_before_a_change_passes():
    world = World([([("bad", "good quiet")], None)])
    state = world.run()
    assert "NOT accepted" in world.seen[0] and "2 path(s)" in world.seen[0] and "from_try 1" in world.seen[0]
    assert state.next == () and "loses 2 working path(s) without a reason" in state.values["headline"]


def test_the_reason_for_a_lost_path_reaches_the_reviewer():
    for from_try in (1, None):
        world = World([([("bad", "good quiet")], None), ([], from_try, "It existed only through the mistake.")])
        state = world.run()
        last = state.values["attempts"][-1]
        assert state.next == ("approve",) and last["passed"] and len(state.values["attempts"]) == 1
        assert "It existed only through the mistake." in last["side_effects"][0]["summary"]


def test_a_reason_counts_only_for_a_change_that_was_measured():
    world = World([([("bad", "good quiet")], None, "Trust me.")])
    assert world.run().next == () and "Trust me." not in str(world.seen)
    world = World([([("keep", "quiet")], None), ([], 1, "Fine.")])  # nothing is fixed yet, so there is nothing to excuse
    assert world.run().next == () and "passes" not in world.seen[1]


def test_a_repair_that_keeps_the_paths_replaces_one_that_lost_them():
    state = World([([("bad", "good quiet")], None), ([("bad", "good")], 0)]).run()
    assert state.next == ("approve",) and "quiet" not in state.values["attempts"][-1]["diff"]


def test_wrong_edits_change_nothing_and_no_try_is_not_a_success():
    world = World([([("missing", "x")], None)])
    state = world.run()
    assert "No edits were applied" in world.seen[0]
    assert state.values["outcome"] == "not_validated"


def test_going_back_to_the_original_files():
    world = World([([("keep", "harm")], None), ([("bad", "good")], 0)])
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


CONFIG = """interface e0

 ip address 1.1.1.1
 shutdown
!
interface e1
 ip address 2.2.2.2
 no shutdown
 mtu 1500
interface e2
 mtu 1500
router bgp 1
 neighbor 9.9.9.9 remote-as 2
 address-family ipv4
  neighbor 9.9.9.9 activate
"""


def edited(section, search, replace="", files=None):
    out, problems = workflow.edit_sections(files or {"a.cfg": CONFIG}, [dict(path="a.cfg", section=section, search=search, replace=replace)])
    return out["a.cfg"], "\n".join(problems)


def test_an_edit_lands_only_in_the_section_it_names():
    out, problems = edited("interface e2", " mtu 1500", " mtu 9000")
    assert not problems and out == CONFIG.replace("interface e2\n mtu 1500", "interface e2\n mtu 9000")
    out, problems = edited("interface e0", " mtu 1500", " mtu 9000")
    assert out == CONFIG and "They are in: interface e1, interface e2" in problems and "3:  ip address 1.1.1.1" in problems


def test_an_edit_must_name_its_section():
    out, problems = edited("", " neighbor 9.9.9.9 remote-as 2")
    assert out == CONFIG and "inside 'router bgp 1'" in problems
    out, problems = edited("", " mtu 1500")
    assert out == CONFIG and "2 times" in problems and "in interface e1" in problems and "in interface e2" in problems
    assert "no line 'interface e9'" in edited("interface e9", " mtu 1500")[1]


def test_part_of_a_line_is_not_a_match():
    out, problems = edited("interface e1", " shutdown", " no shutdown")
    assert out == CONFIG and "8:  no shutdown" in problems


def test_spacing_differences_and_nested_or_top_level_sections_work():
    assert not edited("interface  e0", "interface e0\nip address  1.1.1.1", "interface e0\n ip address 3.3.3.3")[1]
    out, problems = edited("address-family ipv4", "  neighbor 9.9.9.9 activate", "")
    assert not problems and out.endswith(" address-family ipv4\n")
    out, problems = edited("", "interface e2\n mtu 1500", "")
    assert not problems and "e2" not in out


def test_sections_work_in_juniper_style_files():
    text = "interfaces {\n    ge-0/0/0 {\n        disable;\n    }\n    ge-0/0/1 {\n        disable;\n    }\n}\n"
    out, problems = edited("ge-0/0/1 {", "disable;", files={"a.cfg": text})
    assert not problems and out == text[: text.rindex("        disable;")] + "    }\n}\n"


LOOSE = """interface e0
 ip address 1.1.1.1
router ospf 1
 router-id 9.9.9.9
!

network 10.0.0.0 0.0.0.1 area 0
network 10.0.0.2 0.0.0.1 area 0
!
router bgp 1
 address-family ipv4
  neighbor 9.9.9.9 activate

network 10.0.0.0
ip prefix-list PL seq 10 permit 10.0.0.0/8
route-map RM permit 10
 match ip address prefix-list PL
"""


def test_unindented_commands_belong_to_the_section_above():
    files = {"a.cfg": LOOSE}
    out, problems = edited("router ospf 1", " network 10.0.0.2 0.0.0.1 area 0", "network 10.0.0.4 0.0.0.1 area 0", files)
    assert not problems and out == LOOSE.replace("10.0.0.2 0.0.0.1", "10.0.0.4 0.0.0.1")
    for section in ("router bgp 1", "address-family ipv4"):
        assert not edited(section, "network 10.0.0.0", "network 10.0.0.8", files)[1]
    assert "They are in: router ospf 1." in edited("interface e0", "network 10.0.0.2 0.0.0.1 area 0", files=files)[1]


def test_unindented_commands_that_start_something_new_end_a_section():
    files = {"a.cfg": LOOSE}
    for section, line in (("router bgp 1", "ip prefix-list PL seq 10 permit 10.0.0.0/8"), ("router ospf 1", "router bgp 1"),
                          ("interface e0", " router-id 9.9.9.9"), ("router bgp 1", " match ip address prefix-list PL")):
        out, problems = edited(section, line, "x", files)
        assert out == LOOSE and problems


def test_an_unindented_line_needs_no_section_if_it_is_unique():
    assert not edited("", "network 10.0.0.2 0.0.0.1 area 0", files={"a.cfg": LOOSE})[1]


def test_one_wrong_edit_applies_none():
    good = dict(path="a.cfg", section="interface e2", search=" mtu 1500", replace=" mtu 9000")
    files, problems = workflow.edit_sections({"a.cfg": CONFIG}, [good, dict(good, section="interface e0")])
    assert files["a.cfg"] == CONFIG and len(problems) == 1


def test_a_repeated_change_is_not_measured_again():
    world = World([([("bad", "worse")], None), ([("worse", "bad")], None), ([("bad", "worse")], None), ([("worse", "good")], None)])
    state = world.run()
    assert "same as the original files" in world.seen[1] and "same as try 1, where 0 of 3" in world.seen[2]
    assert [a["round"] for a in state.values["attempts"]] == [1, 2] and state.next == ("approve",)
    assert [snapshot is None for _, snapshot in world.looked] == [False, True, False, False]


def test_going_back_needs_no_edits_and_undoing_twice_is_explained():
    world = World([([("keep", "kept")], None), ([("bad", "worse")], None), ([], 1), ([("worse", "bad")], None),
                   ([("bad", "worse")], None), ([("worse", "bad")], 1), ([], 7), ([], None)])
    world.run()
    assert "same as try 1" in world.seen[2] and world.looked[2][0] == "bad\nkept\n"
    assert "No edits were applied" in world.seen[3]
    assert "same as try 2" in world.seen[4]
    assert "do not undo it again" in world.seen[5]
    assert "no try 7" in world.seen[6] and "No edits were applied" in world.seen[7]


def test_side_effects_for_review_are_not_reported_as_errors():
    world = World([([("keep", "kept")], None)])
    deps = world.deps

    def with_note():
        d = deps()
        d.side_effects = lambda c, s: [dict(name="BGP sessions", status="review", summary="lost", items=["a with b"])]
        return d

    world.deps = with_note
    world.run()
    assert "These are not errors" in world.seen[0] and "a with b" in world.seen[0] and "Unwanted" not in world.seen[0]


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


TRY = [("try_change", {"summary": "s", "edits": [{"path": "a.cfg", "section": "", "search": "x", "replace": "y"}]})]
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
    world = World([([("keep", "kept")], None), ([("missing", "x")], None), ([("kept", "keep")], None)])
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
    state = World([([("bad", "good harm")], None), ([("harm", "harm more")], None)]).run()
    last = state.values["attempts"][-1]
    assert state.next == () and state.values["outcome"] == "not_validated"
    assert last["round"] == 1 and last["partial"] and "incomplete: it meets 3 of 3" in state.values["headline"]
