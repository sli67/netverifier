"""The staged workflow, driven with a scripted model and fake Batfish results."""

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from verifier_worker import workflow
from verifier_worker.workflow import CheckPlan, Clarified, Edit, Proposal, Requirement

FILES = {"edge.cfg": "ip access-list extended GUEST\n 10 permit ip any any\n 20 deny ip any 10.0.0.0 0.255.255.255\n"}
PARSED = [{"path": "edge.cfg", "format": "CISCO_IOS", "status": "PASSED", "nodes": ["edge"]}]
INVENTORY = {"edge": {"filters": ["GUEST"], "policies": [], "interfaces": ["Gi0/0"]}}
CHECK = {"requirement": "R1", "kind": "filter", "description": "guests cannot reach 10/8", "node": "edge",
         "expect": "deny", "filter": "GUEST", "dst_ips": "10.0.0.0/8"}  # fmt: skip
GOOD_EDIT = Edit(path="edge.cfg", search=" 10 permit ip any any\n", replace="")
WRONG_EDIT = Edit(path="edge.cfg", search=" 20 deny", replace=" 25 deny")
CLEAN = [{"name": "Parsing", "status": "pass", "summary": "ok", "items": []}]


class Script:
    """Answers the workflow's model calls from queues, and records what was asked."""

    def __init__(self, **answers):
        self.answers = {name: list(queue) for name, queue in answers.items()}
        self.asked = []

    def ask(self, schema, system, user, *, budget=None):
        self.asked.append((schema.__name__, system + "\n" + user))
        return self.answers[schema.__name__].pop(0)

    def prompts(self, name):
        return [user for asked, user in self.asked if asked == name]


def result(status):
    return [{"index": 0, "requirement": "R1", "description": CHECK["description"], "kind": "filter",
             "status": status, "evidence": "evidence"}]  # fmt: skip


def make(script, effects=CLEAN):
    """A graph whose check fails on the current configs, and passes on a candidate without the broad permit."""
    stored = []
    stages = []

    def run_checks(checks, candidate):
        status = "pass" if candidate and candidate["fixed"] else "fail"
        return [{**result(status)[0], "index": i, "description": c["description"]} for i, c in enumerate(checks)]

    def make_candidate(number, files, summary, diff):
        stored.append(files)
        fixed = "10 permit ip any any" not in files["edge.cfg"]
        return {"id": f"cand-{number}", "content_hash": f"hash-{number}", "changed": ["edge.cfg"], "fixed": fixed}

    deps = workflow.Deps(
        ask=script.ask,
        investigate=lambda task: ("GUEST line 10 permits everything first.", [{"tool": "read_config", "args": {}}]),
        files=FILES,
        parsed_files=PARSED,
        inventory=INVENTORY,
        run_checks=run_checks,
        side_effects=lambda candidate, checks: effects,
        make_candidate=make_candidate,
        progress=stages.append,
    )
    graph = workflow.build(deps, InMemorySaver())
    return graph, {"configurable": {"thread_id": "run"}}, stages, stored


REQS = Clarified(requirements=[Requirement(id="R1", text="Guests cannot reach 10.0.0.0/8")])
PLAN = CheckPlan(checks=[workflow.Check(**CHECK)])
CHANGE = {"mode": "change", "intent": "block guests from 10/8"}
VERIFY = {"mode": "verify", "intent": "block guests from 10/8"}


def proposal(*edits, summary="s"):
    return Proposal(summary=summary, edits=list(edits))


def waiting(graph, cfg):
    state = graph.get_state(cfg)
    return state.next, [i.value for task in state.tasks for i in task.interrupts]


def start_change(graph, cfg, **review):
    """Start a change run, which stops for the checks to be reviewed, and confirm them."""
    graph.invoke(CHANGE, cfg)
    assert waiting(graph, cfg) == (("review_checks",), [{"kind": "checks", "count": 1}])
    graph.invoke(Command(resume={"drop": [], "by": "owner", **review}), cfg)


def test_change_run_proposes_validates_and_waits_for_approval():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, stages, stored = make(script)
    start_change(graph, cfg)

    assert waiting(graph, cfg) == (("approve",), [{"kind": "approval", "candidate_hash": "hash-1"}])
    values = graph.get_state(cfg).values
    assert stages == [
        "clarify", "investigate", "plan_checks", "baseline", "review_checks", "review_checks", "propose", "validate",
        "existing_rules", "report",
    ]  # fmt: skip (review_checks reports again when resumed)
    assert values["checks_confirmed_by"] == "owner"
    assert values["baseline"][0]["status"] == "fail"
    attempt = values["attempts"][0]
    assert attempt["passed"] and attempt["content_hash"] == "hash-1"
    assert "- 10 permit ip any any" in attempt["diff"]
    assert "10 permit" not in stored[0]["edge.cfg"]
    assert values["outcome"] is None and "waiting for approval" in values["headline"]

    graph.invoke(Command(resume={"decision": "approved", "candidate_hash": "hash-1", "by": "u1"}), cfg)
    state = graph.get_state(cfg)
    assert state.next == ()
    assert state.values["outcome"] == "approved" and state.values["decision"]["by"] == "u1"


def test_rejection_and_a_decision_on_another_candidate():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script)
    start_change(graph, cfg)
    graph.invoke(Command(resume={"decision": "rejected", "candidate_hash": "hash-1"}), cfg)
    assert graph.get_state(cfg).values["outcome"] == "rejected"

    # An approval that names other content approves nothing.
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script)
    start_change(graph, cfg)
    graph.invoke(Command(resume={"decision": "approved", "candidate_hash": "other"}), cfg)
    values = graph.get_state(cfg).values
    assert values["outcome"] == "rejected" and "different candidate" in values["headline"]


def test_failed_validation_is_fed_back_and_repaired():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(WRONG_EDIT), proposal(GOOD_EDIT)])
    graph, cfg, stages, _ = make(script)
    start_change(graph, cfg)

    attempts = graph.get_state(cfg).values["attempts"]
    assert [a["passed"] for a in attempts] == [False, True]
    assert stages.count("propose") == 2 and stages.count("validate") == 2
    second_prompt = script.prompts("Proposal")[1]
    assert "Attempt 1 was rejected" in second_prompt and "Check not met" in second_prompt
    # Each attempt edits the current configs, not the previous attempt.
    assert "25 deny" not in attempts[1]["diff"]
    assert waiting(graph, cfg)[0] == ("approve",)


def test_gives_up_after_three_rounds_without_asking_for_approval():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(WRONG_EDIT)] * 3)
    graph, cfg, _, _ = make(script)
    start_change(graph, cfg)
    state = graph.get_state(cfg)
    assert state.next == ()
    assert len(state.values["attempts"]) == 3
    assert state.values["outcome"] == "not_validated"


def test_side_effect_fails_validation():
    effects = [{"name": "Routing tables", "status": "fail", "summary": "Routes change.", "items": ["removed x"]}]
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)] * 3)
    graph, cfg, _, _ = make(script, effects=effects)
    start_change(graph, cfg)
    values = graph.get_state(cfg).values
    assert values["outcome"] == "not_validated"
    assert "Unwanted side effect (Routing tables)" in values["attempts"][0]["problem"]


def test_edits_that_do_not_apply_are_retried_then_recorded():
    missing = Edit(path="edge.cfg", search="no such text", replace="x")
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(missing), proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script)
    start_change(graph, cfg)
    # The bad edit was corrected within the same round.
    attempts = graph.get_state(cfg).values["attempts"]
    assert len(attempts) == 1 and attempts[0]["passed"]
    assert "occurs 0 times" in script.prompts("Proposal")[1]

    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(missing)] * 9)
    graph, cfg, _, stored = make(script)
    start_change(graph, cfg)
    values = graph.get_state(cfg).values
    assert stored == [] and values["outcome"] == "not_validated"
    assert "could not be applied" in values["attempts"][0]["problem"]


def test_verify_run_reports_and_stops():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN])
    graph, cfg, stages, _ = make(script)
    graph.invoke(VERIFY, cfg)
    state = graph.get_state(cfg)
    assert state.next == ()
    assert state.values["outcome"] == "violated"
    assert stages == ["clarify", "investigate", "plan_checks", "baseline", "report"]


def test_clarify_asks_then_resumes_with_the_answer():
    script = Script(Clarified=[Clarified(question="Which upstream do you mean?"), REQS], CheckPlan=[PLAN])
    graph, cfg, _, _ = make(script)
    graph.invoke(VERIFY, cfg)
    assert waiting(graph, cfg) == (("ask_user",), [{"kind": "question", "question": "Which upstream do you mean?"}])
    assert graph.get_state(cfg).values["pending_question"] == "Which upstream do you mean?"

    graph.invoke(Command(resume="The one on edge."), cfg)
    values = graph.get_state(cfg).values
    assert values["qa"] == [{"question": "Which upstream do you mean?", "answer": "The one on edge."}]
    assert "A: The one on edge." in script.prompts("Clarified")[1]
    # The model was asked exactly twice: resuming did not repeat the first call.
    assert len(script.prompts("Clarified")) == 2
    assert values["outcome"] == "violated"


def test_stops_asking_after_the_question_limit():
    script = Script(Clarified=[Clarified(question="Which?")] * 4)
    graph, cfg, _, _ = make(script)
    graph.invoke(VERIFY, cfg)
    for _ in range(2):
        graph.invoke(Command(resume="that one"), cfg)
    # A fourth question is not put to the user; with no requirements the run fails.
    with pytest.raises(workflow.WorkflowError):
        graph.invoke(Command(resume="that one"), cfg)
    assert "may not ask further questions" in script.prompts("Clarified")[3]


def test_bad_checks_are_corrected_or_dropped_never_run():
    bad = workflow.Check(**{**CHECK, "filter": "NOPE"})
    script = Script(Clarified=[REQS], CheckPlan=[CheckPlan(checks=[bad]), PLAN])
    graph, cfg, _, _ = make(script)
    graph.invoke(VERIFY, cfg)
    assert graph.get_state(cfg).values["checks"][0]["filter"] == "GUEST"
    assert "has no filter 'NOPE'" in script.prompts("CheckPlan")[1]

    script = Script(Clarified=[REQS], CheckPlan=[CheckPlan(checks=[bad])] * 3)
    graph, cfg, _, _ = make(script)
    graph.invoke(VERIFY, cfg)
    values = graph.get_state(cfg).values
    assert values["checks"] == [] and values["outcome"] == "inconclusive"
    assert values["uncheckable"][0]["requirement"] == "R1"


def test_apply_edits_and_public_state():
    files, problems = workflow.apply_edits({"a": "x\nx\n"}, [Edit(path="a", search="x", replace="y")])
    assert files == {"a": "x\nx\n"} and "occurs 2 times" in problems[0]
    _, problems = workflow.apply_edits({"a": "x"}, [Edit(path="a", search="x", replace="x")])
    assert "unchanged" in problems[0]
    assert workflow.public({"mode": "verify", "candidate": {"report": 1}, "findings": "f"}) == {"findings": "f"}


def test_reviewer_drops_a_check():
    second = {**CHECK, "requirement": "R1", "description": "guests cannot reach 10.1/16", "dst_ips": "10.1.0.0/16"}
    plan = CheckPlan(checks=[workflow.Check(**CHECK), workflow.Check(**second)])
    script = Script(Clarified=[REQS], CheckPlan=[plan], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script)
    graph.invoke(CHANGE, cfg)
    graph.invoke(Command(resume={"drop": [0, 99], "by": "owner"}), cfg)
    values = graph.get_state(cfg).values
    # The dropped check is gone from the checks and the baseline, and is not used to validate.
    assert [c["description"] for c in values["checks"]] == ["guests cannot reach 10.1/16"]
    assert [r["index"] for r in values["baseline"]] == [0]
    assert values["dropped_checks"][0]["description"] == CHECK["description"]
    assert values["dropped_checks"][0]["by"] == "owner"
    assert len(values["attempts"][0]["validation"]) == 1
    assert "1 check(s) were removed by the reviewer" in values["headline"]


def test_dropping_every_failing_check_proposes_nothing():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN])
    graph, cfg, stages, _ = make(script)
    graph.invoke(CHANGE, cfg)
    graph.invoke(Command(resume={"drop": [0], "by": "owner"}), cfg)
    state = graph.get_state(cfg)
    assert state.next == () and "propose" not in stages
    assert state.values["outcome"] == "inconclusive"


def test_reviewer_correction_rewrites_the_checks():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN, PLAN], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, stages, _ = make(script)
    graph.invoke(CHANGE, cfg)
    graph.invoke(Command(resume={"drop": [0], "note": "Only check the 10.1/16 part.", "by": "owner"}), cfg)
    # Back to planning with the note, then baseline again, then waiting for review again.
    assert waiting(graph, cfg)[0] == ("review_checks",)
    assert stages.count("plan_checks") == 2 and stages.count("baseline") == 2
    second = script.prompts("CheckPlan")[1]
    assert "Only check the 10.1/16 part." in second and "Your latest checks:" in second
    values = graph.get_state(cfg).values
    # A correction ignores the ticks sent with it: the checks are rewritten instead.
    assert len(values["checks"]) == 1 and not values.get("dropped_checks")
    assert values["check_notes"] == [{"note": "Only check the 10.1/16 part.", "by": "owner"}]

    graph.invoke(Command(resume={"drop": [], "by": "owner"}), cfg)
    assert waiting(graph, cfg)[0] == ("approve",)


def test_corrections_stop_at_the_limit():
    script = Script(Clarified=[REQS], CheckPlan=[PLAN] * 4, Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script)
    graph.invoke(CHANGE, cfg)
    for _ in range(workflow.MAX_CHECK_REVISIONS):
        graph.invoke(Command(resume={"note": "again", "by": "owner"}), cfg)
    # One more correction is not taken: the checks are confirmed as they are.
    graph.invoke(Command(resume={"note": "again", "by": "owner"}), cfg)
    assert len(script.prompts("CheckPlan")) == 1 + workflow.MAX_CHECK_REVISIONS
    assert waiting(graph, cfg)[0] == ("approve",)


def test_a_report_request_stops_before_investigating():
    script = Script(Clarified=[Clarified(not_checkable="It asks for a list of where FEDNET is defined.")])
    graph, cfg, stages, _ = make(script)
    with pytest.raises(workflow.WorkflowError) as error:
        graph.invoke(VERIFY, cfg)
    assert str(error.value).startswith(workflow.NOT_A_CHECK) and "list of where FEDNET" in str(error.value)
    assert stages == ["clarify"]
    # The model is told what Batfish can decide, and not to write report-style requirements.
    assert workflow.CHECKABLE in script.asked[0][1] and "never one about the verification itself" in script.asked[0][1]


def test_unresolved_change_uses_investigation_before_rejecting():
    script = Script(Clarified=[Clarified(not_checkable="The policy name is missing.")], CheckPlan=[PLAN])
    graph, cfg, stages, stored = make(script)
    intent = "Restore the service for the branch in the interface description."
    graph.invoke({**CHANGE, "intent": intent}, cfg)
    values = graph.get_state(cfg).values
    assert values["requirements"] == [{"id": "R1", "text": intent}]
    assert "investigate" in stages and "plan_checks" in stages
    assert waiting(graph, cfg)[0] == ("review_checks",)
    assert not stored


def test_report_only_in_change_mode_still_stops():
    script = Script(Clarified=[Clarified(not_checkable="Just a report.")])
    graph, cfg, stages, _ = make(script)
    with pytest.raises(workflow.WorkflowError):
        graph.invoke({**CHANGE, "intent": "List all routing policies."}, cfg)
    assert stages == ["clarify"]


def test_retry_keeps_partial_progress_and_rechecks_the_whole_change():
    files = {"a": "bad A", "b": "bad B", "other": "unchanged"}
    specs = [workflow.Check(**{**CHECK, "node": n}) for n in ("a", "b")]
    script = Script(
        Clarified=[REQS], CheckPlan=[CheckPlan(checks=specs)],
        Proposal=[proposal(Edit(path=n, search=files[n], replace="fixed")) for n in ("a", "b")],
    )
    evaluated = []

    def run_checks(specs, candidate):
        current = candidate["files"] if candidate else files
        evaluated.append(current)
        return [{**result("pass" if current[s["node"]] == "fixed" else "fail")[0], "index": i}
                for i, s in enumerate(specs)]

    deps = workflow.Deps(
        ask=script.ask, investigate=lambda task: ("", []), files=files,
        parsed_files=[{**PARSED[0], "path": n, "nodes": [n]} for n in files],
        inventory={n: INVENTORY["edge"] for n in files},
        run_checks=run_checks, side_effects=lambda c, specs: CLEAN,
        make_candidate=lambda n, data, summary, diff: {
            "id": str(n), "content_hash": str(n), "files": data, "changed": [p for p in files if data[p] != files[p]],
        },
    )
    graph = workflow.build(deps, InMemorySaver())
    cfg = {"configurable": {"thread_id": "partial"}}
    graph.invoke(CHANGE, cfg)
    graph.invoke(Command(resume={"drop": [], "by": "owner"}), cfg)
    assert evaluated == [files, {**files, "a": "fixed"}, {**files, "a": "fixed", "b": "fixed"}]
    working = script.prompts("Proposal")[1].split("Working files to edit:")[1]
    assert "=== a ===\nfixed" in working and "=== b ===\nbad B" in working and "other" not in working
    state = graph.get_state(cfg)
    assert state.next == ("approve",)
    assert state.values["attempts"][-1]["diff"] == workflow.unified_diff(files, evaluated[-1])
    assert "draft" not in workflow.public(state.values)


def test_large_routing_repair_prioritizes_checked_and_investigated_devices(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(workflow, "MAX_PROMPT_FILE_CHARS", 12)
    files = {"a": "unrelated", "b": "peer", "c": "edge", "d": "core"}
    deps = SimpleNamespace(files=files, parsed_files=[{**PARSED[0], "path": "c"}])
    state = {
        "checks": [{"node": "edge", "kind": "route"}],
        "baseline": [{"index": 0, "status": "fail"}],
        "steps": [{"tool": "read_config", "args": {"path": "b"}},
                  {"tool": "read_config", "args": {"ranges": [{"path": "d"}]}}],
    }
    prompt = workflow._prompt_files(deps, state, files)
    assert "unrelated" not in prompt
    assert all(name in prompt for name in ("peer", "edge", "core"))


def test_with_no_checks_the_findings_are_the_answer():
    script = Script(Clarified=[REQS], CheckPlan=[CheckPlan(uncheckable=[{"requirement": "R1", "reason": "no kind fits"}])])
    graph, cfg, _, _ = make(script)
    graph.invoke(VERIFY, cfg)
    values = graph.get_state(cfg).values
    assert values["outcome"] == "inconclusive" and "findings are below" in values["headline"]


def test_audit_infers_intent_waits_for_confirmation_then_reports():
    from verifier_worker.workflow import Inferred

    inferred = Inferred(purpose="GUEST keeps guests out of 10/8.", requirements=[Requirement(id="R1", text="GUEST denies guests to 10.0.0.0/8")])
    script = Script(Inferred=[inferred], CheckPlan=[PLAN])
    stages = []
    deps = workflow.Deps(
        ask=script.ask, investigate=lambda task: ("unused", []), files=FILES, parsed_files=PARSED, inventory=INVENTORY,
        run_checks=lambda checks, candidate: result("fail") if checks else [], side_effects=lambda c, k: CLEAN,
        make_candidate=lambda *a: {}, progress=stages.append,
        describe=lambda name: "=== extended ipv4 access-list GUEST, on edge ===\n10 permit ip any any",
        code_findings=lambda name: [{"description": "edge: line 20 can never match", "evidence": "line 10 catches it"}],
    )  # fmt: skip
    graph = workflow.build(deps, InMemorySaver())
    cfg = {"configurable": {"thread_id": "audit"}}
    graph.invoke({"mode": "audit", "intent": "Audit GUEST", "target": "GUEST"}, cfg)
    # No clarify and no investigation: the structure itself is the evidence. It always stops for confirmation.
    assert stages == ["infer", "plan_checks", "baseline", "review_checks"]
    values = graph.get_state(cfg).values
    assert values["purpose"] == "GUEST keeps guests out of 10/8." and "10 permit ip any any" in values["findings"]
    assert "Structure to audit: GUEST" in script.prompts("Inferred")[0]

    graph.invoke(Command(resume={"drop": [], "by": "owner"}), cfg)
    values = graph.get_state(cfg).values
    assert graph.get_state(cfg).next == () and values["outcome"] == "violated"
    assert "GUEST: 0 of 1 check(s)" in values["headline"] and "found 1 problem(s) in it directly" in values["headline"]
    assert values["code_findings"][0]["description"] == "edge: line 20 can never match"


def test_audit_of_an_unknown_name_stops_at_once():
    deps = workflow.Deps(ask=Script().ask, investigate=lambda t: ("", []), files=FILES, parsed_files=PARSED, inventory=INVENTORY,
                         run_checks=lambda *a: [], side_effects=lambda *a: [], make_candidate=lambda *a: {},
                         describe=lambda name: "No structure named 'NOPE' is defined or referenced.")  # fmt: skip
    graph = workflow.build(deps, InMemorySaver())
    with pytest.raises(workflow.WorkflowError) as error:
        graph.invoke({"mode": "audit", "intent": "Audit NOPE", "target": "NOPE"}, {"configurable": {"thread_id": "x"}})
    assert "Nothing named 'NOPE'" in str(error.value)


@pytest.mark.parametrize("effect", ["changed", "unavailable", "missing"])
def test_user_routing_freeze_overrides_generated_checks(effect):
    route = workflow.Check(requirement="R1", kind="route", node="edge", prefix="198.51.100.8/32",
                           description="Invented route requirement", expect="present")
    plan = CheckPlan(checks=[workflow.Check(**CHECK), route])
    script = Script(Clarified=[REQS], CheckPlan=[plan], Proposal=[proposal(GOOD_EDIT)] * 3)
    effects = [] if effect == "missing" else [
        {"name": "Routing tables", "status": "review", "summary": effect, "items": []}
    ]
    graph, cfg, _, _ = make(script, effects=effects)
    intent = "Fix GUEST. Leave interface settings and routing unchanged."
    graph.invoke({**CHANGE, "intent": intent}, cfg)
    graph.invoke(Command(resume={"drop": [], "by": "owner"}), cfg)
    state = graph.get_state(cfg)
    assert state.next == ()
    assert state.values["outcome"] == "not_validated"
    assert "Routing tables" in state.values["attempts"][0]["problem"]
    assert intent in script.prompts("CheckPlan")[0] and intent in script.prompts("Proposal")[0]


@pytest.mark.parametrize("intent,expected", [
    ("Block guest traffic. Do not change routing.", True),
    ("Keep all routes unchanged.", True),
    ("Leave interface settings and routing unchanged.", True),
    ("Routing must remain unchanged.", True),
    ("Leave archive, core and all routing unchanged.", True),
    ("Do not change staff access or routing.", True),
    ("Do not change routing policies on the other router.", False),
    ("Fix routing and leave ACLs unchanged.", False),
    ("Change the route-map to export customer routes.", False),
])
def test_recognize_explicit_routing_freeze(intent, expected):
    assert workflow.routing_frozen({"intent": intent}) is expected


def test_routing_freeze_allows_unchanged_table():
    effects = [{"name": "Routing tables", "status": "pass", "summary": "Unchanged", "items": []}]
    script = Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)])
    graph, cfg, _, _ = make(script, effects=effects)
    graph.invoke({**CHANGE, "intent": "Fix GUEST. Keep routing unchanged."}, cfg)
    graph.invoke(Command(resume={"drop": [], "by": "owner"}), cfg)
    assert graph.get_state(cfg).next == ("approve",)


# --- rules already in the configs ---------------------------------------------

NOTED = {"edge.cfg": "! Guests must never reach 10.0.0.0/8.\n! uplink\n" + FILES["edge.cfg"] + " remark printers stay reachable from one site at least\n"}
RULE = dict(CHECK, requirement="W1")


def with_notes(script, monkeypatch, results, silenced=()):
    """A graph over configs with notes in them. results[description] is (status now, status on the candidate)."""
    graph, cfg, stages, _ = make(script)
    monkeypatch.setitem(FILES, "edge.cfg", NOTED["edge.cfg"])

    def rebuild(deps):
        plain = deps.run_checks

        def run_checks(checks, candidate):
            if any(c["requirement"] == "R1" for c in checks):
                return plain(checks, candidate)
            return [{**result(results[c["description"]][bool(candidate)])[0], "index": i, "description": c["description"]}
                    for i, c in enumerate(checks)]  # fmt: skip

        deps.run_checks, deps.silenced_lines = run_checks, lambda candidate: list(silenced)
        return deps

    build = workflow.build
    monkeypatch.setattr(workflow, "build", lambda deps, saver: build(rebuild(deps), saver))
    graph, cfg, stages, _ = make(script)
    start_change(graph, cfg)
    return graph, cfg, stages


def change_script(*plans):
    return Script(Clarified=[REQS], CheckPlan=[PLAN], Proposal=[proposal(GOOD_EDIT)], RulePlan=list(plans))


def rule_plan(*checks, notes=(1,)):
    return workflow.RulePlan(rules=[workflow.Rule(id="W1", notes=list(notes))], checks=[workflow.RuleCheck(**c) for c in checks])


def test_a_passing_change_that_breaks_a_written_rule_waits_with_a_warning(monkeypatch):
    script = change_script(rule_plan(dict(RULE, description="a"), dict(RULE, description="b")))
    graph, cfg, stages = with_notes(script, monkeypatch, {"a": ("pass", "pass"), "b": ("pass", "fail")})
    values = graph.get_state(cfg).values
    assert waiting(graph, cfg)[0] == ("approve",) and stages[-2:] == ["existing_rules", "report"]
    [rule] = values["rules"]
    assert (rule["status"], rule["text"], rule["where"]) == ("broken", "Guests must never reach 10.0.0.0/8.", "edge.cfg line 1")
    assert rule["evidence"].startswith("b: ")
    assert "goes against 1 rule" in values["headline"] and values["candidate"] is None
    assert workflow.public(values)["rules"] == values["rules"]
    # The model that reads the rules sees neither the request nor the change.
    prompt = script.prompts("RulePlan")[0]
    assert "block guests from 10/8" not in prompt and "uplink (" not in prompt and proposal(GOOD_EDIT).summary not in prompt.splitlines()
    assert "2. printers stay reachable from one site at least (edge.cfg line 6)" in prompt


@pytest.mark.parametrize("now, then, expected", [
    ({"a": "pass", "b": "pass"}, {"a": "fail", "b": "pass"}, "kept"),  # one of the two is enough
    ({"a": "pass", "b": "fail"}, {"a": "fail", "b": "fail"}, "broken"),
    ({"a": "fail", "b": "fail"}, {"a": "fail", "b": "fail"}, "unknown"),  # not true before the change either
    ({"a": "pass", "b": "fail"}, {"a": "error", "b": "fail"}, "unknown"),
])  # fmt: skip
def test_one_alternative_is_enough_and_only_a_rule_that_held_can_break(monkeypatch, now, then, expected):
    script = change_script(rule_plan(*(dict(RULE, description=d, either="x") for d in "ab"), notes=(2,)))
    graph, cfg, _ = with_notes(script, monkeypatch, {d: (now[d], then[d]) for d in "ab"})
    values = graph.get_state(cfg).values
    assert [r["status"] for r in values["rules"]] == [expected]
    assert ("goes against" in values["headline"]) == (expected == "broken")


def test_a_rule_with_a_part_that_already_fails_is_not_reported_as_kept(monkeypatch):
    script = change_script(rule_plan(dict(RULE, description="a"), dict(RULE, description="b")))
    graph, cfg, _ = with_notes(script, monkeypatch, {"a": ("pass", "pass"), "b": ("fail", "fail")})
    [rule] = graph.get_state(cfg).values["rules"]
    assert rule["status"] == "unknown" and rule["evidence"].startswith("Part of it")
    assert "goes against" not in graph.get_state(cfg).values["headline"]


def test_rules_that_cannot_be_read_or_checked_are_listed_never_counted_as_kept(monkeypatch):
    bad = rule_plan(dict(RULE, filter="NO-SUCH"))
    script = change_script(bad, bad)
    graph, cfg, _ = with_notes(script, monkeypatch, {})
    [rule] = graph.get_state(cfg).values["rules"]
    assert rule["status"] == "unknown" and "No Batfish check" in rule["evidence"]
    assert "NO-SUCH" in script.prompts("RulePlan")[1]
    assert waiting(graph, cfg)[0] == ("approve",)


def test_an_unusable_answer_about_rules_does_not_fail_the_run(monkeypatch):
    script = change_script()
    ask = script.ask

    def broken(schema, *args, **kwargs):
        if schema is workflow.RulePlan:
            raise workflow.StructuredError("no usable answer")
        return ask(schema, *args, **kwargs)

    script.ask = broken
    graph, cfg, _ = with_notes(script, monkeypatch, {})
    [rule] = graph.get_state(cfg).values["rules"]
    assert rule["status"] == "unknown" and "could not be read" in rule["text"]


def test_a_line_the_change_silences_is_a_warning_unless_the_change_added_it(monkeypatch):
    lines = [{"text": t, "where": "edge: GUEST", "evidence": "e"} for t in ("20 deny ip any 10.0.0.0 0.255.255.255", "5 permit tcp any any")]
    graph, cfg, _ = with_notes(change_script(workflow.RulePlan()), monkeypatch, {}, lines)
    assert [(r["kind"], r["status"], r["text"]) for r in graph.get_state(cfg).values["rules"]] == [("line", "broken", lines[0]["text"])]
