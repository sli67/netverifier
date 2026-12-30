"""Seeded Cornetto pilot. Reuse the three solver paths and upstream forwarding scorer."""

import argparse
import csv
import json
import os
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from pathlib import Path
from statistics import median

from verifier_worker import batfish, config

from . import run
from .codex_model import CodexChat
from .session import digest, network

ROOT = Path(__file__).parent
UPSTREAM = ROOT / "results/cornetto-upstream"
DATA = ROOT / "results/cornetto-data/main_dataset"
CODE_REV = "21641495fb6485c1d6d61d44597a58d87ed29de2"
DATA_REV = "cdf3d68ecc47b4afe63e6b3ca8f5c07821c191bd"
ARMS = ("direct", "react", "agent")
EXAMPLE = "scenario-003"
SEED = 42
TURNS = 30  # model calls per case for the agents, as in the paper's main setup
HOST = os.environ.get("CORNETTO_BATFISH", "127.0.0.1")
# Which violated properties a solver sees. "cornetto" follows the benchmark. "10" is the fixed 10% sample, graded on
# the full list, that runs before 2026-12-27 15:00 used by mistake. Set it only to reproduce those.
LIST = os.environ.get("CORNETTO_LIST", "cornetto")
MAX_LIST_TOKENS = 50_000  # upstream cornetto_generation.py


def sample():
    pool = [f"scenario-{n:03}" for n in range(1, 232) if n != 3]
    return sorted(random.Random(SEED).sample(pool, 20))


def prepare():
    for path, expected in [(DATA.parent, DATA_REV), (UPSTREAM, CODE_REV)]:
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
        if rev != expected:
            raise ValueError(f"Unexpected revision for {path}")
        subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=path, check=True)
    sys.path.extend([str(UPSTREAM), str(ROOT / "results/cornetto-deps")])
    import networkx  # Required by the reference evaluator for forwarding dominators.
    if networkx.__version__ != "3.5":
        raise ValueError("Expected networkx 3.5")


def configs(case, group="final_configs"):
    folder = DATA / case / group / "configs"
    return {p.name: p.read_text() for p in sorted(folder.glob("*.cfg"))}


def specfile(case, percent):
    return DATA / case / "specifications" / f"specifications_{percent}pct.csv"


def violated(case, percent):
    """Rows upstream would show: everything without an "intact" label."""
    with specfile(case, percent).open(newline="") as f:
        return [r for r in csv.DictReader(f) if "intact" not in r["sources"]]


@cache
def shown_percent(case):
    """The largest published list within the token limit, as upstream selects it."""
    if LIST != "cornetto":
        return int(LIST)
    import tiktoken
    encoder = tiktoken.get_encoding("o200k_base")
    sizes = [p for p in (100, 75, 50, 20, 10, 5, 2) if specfile(case, p).exists()]
    return next((p for p in sizes if len(encoder.encode("\n".join(
        ",".join(r.values()) for r in violated(case, p)))) <= MAX_LIST_TOKENS), sizes[-1])


def request(case):
    percent = shown_percent(case)
    if LIST == "cornetto":
        rows = violated(case, percent)
    else:
        with specfile(case, percent).open(newline="") as f:
            rows = [r for r in csv.DictReader(f) if r["sources"].startswith("broken")]
    for row in rows:
        # A few rows carry a second "intact" label. The reference evaluator scores them by the broken one.
        row["sources"] = row["sources"].removesuffix("|intact")
    if not rows or any(r["sources"] not in ("broken_removed", "broken_added") for r in rows):
        raise ValueError(f"Unexpected fault labels for {case}")
    changes = ["desired,type,node,prefix,waypoint,num_routes"]
    for row in rows:
        desired = "present" if row["sources"] == "broken_removed" else "absent"
        changes.append(",".join([desired, *(row[k] for k in ("predicate_type", "node", "prefix", "waypoint", "num_routes"))]))
    return (
        "Fix the faulty router configurations to restore the intended forwarding behavior. "
        f"Find and correct the underlying fault. The CSV {'lists the' if percent == 100 else 'gives a sample of'} violated properties. "
        "Make each listed property present or absent as indicated. Preserve all working behavior. "
        "Reachability means a forwarding path from the node to the prefix. Isolation means no path. "
        "Waypointing means all such paths pass through the waypoint. Load balancing specifies the "
        "number of distinct next hops. Use minimal exact edits.\n" + "\n".join(changes)
    )


def evaluate(bf, snapshot, case):
    from src.utils.evaluation_utils.forwarding_analysis.extract_forwarding_predicates import extract_forwarding_predicates
    from src.utils.evaluation_utils.newer_spec_evaluator import generate_spec_fix_report
    table = bf.q.forwardingBehaviorTable().answer(snapshot=snapshot).frame()
    preds = extract_forwarding_predicates(table, snapshot=snapshot, bf=bf)
    # Upstream scores against the same file it showed.
    percent = shown_percent(case) if LIST == "cornetto" else 100
    report = generate_spec_fix_report(specification_csv_path=str(specfile(case, percent)), compared_spec=preds)
    return {key: report["summary"][key] for key in ("fixed", "not_fixed", "side_effects", "total_spec_predicates", "fix_rate")}


def calibration():
    results = {}
    with network(HOST) as bf:
        for name in ("final_configs", "initial_configs"):
            bf.init_snapshot(str(DATA / EXAMPLE / name), name=name)
            results[name] = evaluate(bf, name, EXAMPLE)
            print(name, results[name], flush=True)
    broken, clean = results.values()
    if (broken["fixed"] or broken["side_effects"] or not broken["not_fixed"] or
            clean["fixed"] != broken["not_fixed"] or clean["fix_rate"] != 1):
        raise ValueError("Published control failed")
    return results


def trial_path(folder, case, arm):
    return folder / f"{case}-{arm}.json"


def configure_client():
    # The custom coordinator uses 500 for malformed question arguments. Let
    # the solver see that error instead of retrying the same invalid PUT.
    from pybatfish.client import restv2helper
    from requests.adapters import HTTPAdapter
    client = restv2helper._requests_session
    endpoint = f"http://{HOST}:9996/"
    retry = client.get_adapter(endpoint).max_retries
    client.mount(endpoint, HTTPAdapter(max_retries=retry.new(
        status_forcelist=[s for s in retry.status_forcelist if s != 500])))
    cfg = config.load()
    if cfg.batfish_host != HOST or cfg.agent_model != "deepseek-flash" or not cfg.deepseek_api_key:
        raise ValueError("Expected local Batfish and a configured deepseek-flash model")
    return cfg, batfish.server_version(HOST)


def collect(folder, jobs, arms=ARMS, cases=None, tokens=6000, codex=None):
    cfg, version = configure_client()
    folder.mkdir(parents=True, exist_ok=True)

    def solve(case, arm):
        run.collect_task(cfg, version, trial_path(folder, case, arm), "cornetto", case, arm,
                         1, run.THINKING, False, configs(case), request(case), TURNS, tokens, codex)

    with ThreadPoolExecutor(jobs) as pool:
        tasks = [pool.submit(solve, case, arm) for case in (cases or sample()) for arm in arms]
        for job in tasks:
            job.result()


def recorded_thinking(rows):
    modes = {r["thinking"] for r in rows}
    if len(modes) != 1:
        raise ValueError("Results mix thinking modes")
    return modes.pop()


def metrics(rows, arms=ARMS):
    summary = {}
    for arm in arms:
        group = [r for r in rows if r["arm"] == arm]
        n = len(group)
        changed = [r for r in group if r["changed_files"]]
        summary[arm] = dict(
            trials=n, complete=sum(r["passed"] for r in group),
            complete_rate=sum(r["passed"] for r in group) / n,
            changed=len(changed), regressions=sum(r["side_effects"] > 0 for r in changed),
            mean_fix_rate=sum(r["fix_rate"] for r in group) / n,
            partial=sum(r["fixed"] > 0 and not r["passed"] for r in group),
            median_seconds=median(r["seconds"] for r in group),
            calls=sum(r["calls"] for r in group), tokens=sum(r["tokens"] for r in group),
        )
        if any("partial_result" in r for r in group):
            summary[arm]["mean_fix_rate_with_partial"] = sum(r.get("partial_result", r)["fix_rate"] for r in group) / n
    return summary


def load_trial(path, case, arm, version, original, model="deepseek-flash"):
    row = json.loads(path.read_text())
    expected = dict(lab="cornetto", case=case, arm=arm, trial=1,
                    model=model, batfish=version, clarification="default",
                    input_hash=digest(original), intent=request(case))
    if row.get("thinking") not in ("enabled", "disabled") or any(row.get(k) != v for k, v in expected.items()):
        raise ValueError(f"Trial inputs changed for {path}")
    if "output" in row and set(row["output"]) != set(original):
        raise ValueError(f"Unexpected output files in {path}")
    return row


def score_case(folder, case, version, arms=ARMS, model="deepseek-flash"):
    original = configs(case)
    rows = [load_trial(trial_path(folder, case, arm), case, arm, version, original, model) for arm in arms]
    if "cornetto" in arms:
        if recorded_thinking(rows) != "enabled":
            raise ValueError("Expected thinking enabled for the four-way comparison")
        for row in rows:
            if row["arm"] == "cornetto" and row.get("verification") != "post_hoc":
                raise ValueError("Expected deferred verification")
            if row["calls"] > (1 if row["arm"] == "direct" else TURNS):
                raise ValueError("Call budget exceeded")
    scores = score_rows(case, original, rows)
    for score, row in zip(scores, rows, strict=True):
        score["reasoning_tokens"] = sum(v.get("output_token_details", {}).get("reasoning", 0)
                                        for v in row["tokens"].values())
        if row.get("finish_reasons"):
            score["last_finish"] = row["finish_reasons"][-1]
    return scores


def score_rows(case, original, rows):
    with network(HOST) as bf:
        bf.init_snapshot(str(DATA / case / "final_configs"), name="base")
        base = evaluate(bf, "base", case)
        reproducible = not base["fixed"] and not base["side_effects"] and base["not_fixed"] > 0
        if not reproducible:
            print("Reference mismatch, retaining raw scores separately", case, base, flush=True)
        scores = {digest(original): base}
        results = []
        for row in rows:
            output = row.get("output", original)
            key = digest(output)
            if key not in scores:
                batfish.load_candidate(bf, "base", key, output)
                scores[key] = evaluate(bf, key, case)
            counts = scores[key]
            # Invalid, missing, and no-change responses leave the faulty network unchanged.
            record = {k: row[k] for k in ("case", "arm", "thinking", "status", "seconds", "calls", "error", "failed_at") if k in row}
            record.update(**counts, input_hash=digest(original), output_hash=key,
                          baseline=base, reproducible=reproducible,
                          routers=len(original), shown=len(request(case).splitlines()) - 2, shown_pct=shown_percent(case),
                          tokens=sum(v["total_tokens"] for v in row["tokens"].values()),
                          changed_files=sum(original[p] != output[p] for p in original),
                          passed=counts["fix_rate"] == 1.0)
            if partial := row.get("partial_output"):
                # Reported next to the main score, never in it.
                key = digest(partial)
                if key not in scores:
                    batfish.load_candidate(bf, "base", key, partial)
                    scores[key] = evaluate(bf, key, case)
                record["partial_result"] = scores[key]
            results.append(record)
            print(case, row["arm"], row["status"], counts, flush=True)
    return results


def paired_summary(rows, arms):
    """Compare only cases with a usable trial for every requested arm."""
    completed = [r for r in rows if r.get("error") not in {
        "OpenAIRateLimitError", "APIStatusError", "APITimeoutError", "APIConnectionError"
    } and r["status"] != "llm_error"]
    groups = {arm: {r["case"] for r in completed if r["arm"] == arm and r["reproducible"]}
              for arm in arms}
    paired = sorted(set.intersection(*groups.values()))
    usable = [r for r in completed if r["case"] in paired]
    return dict(completed=len(completed), paired_cases=paired,
                summary=metrics(usable, arms) if paired else {},
                pending=[dict(case=r["case"], arm=r["arm"], reason=r.get("error", r["status"]))
                         for r in rows if r not in completed],
                trials=completed)


def split_cases(split, limit=None):
    """The pilot sample, or cases of the frozen validation split in a fixed random order."""
    if split == "development":
        cases = sample()
    else:
        cases = json.loads((ROOT / "cornetto-split.json").read_text())[split]
        random.Random(SEED).shuffle(cases)
    return sorted(cases[:limit])


def grade(folder, jobs, out, wait=False, arms=ARMS, cases=None, model="deepseek-flash"):
    import time
    version = batfish.server_version(HOST)
    controls = calibration()
    def score(case):
        paths = [trial_path(folder, case, arm) for arm in arms]
        deadline = time.monotonic() + 3600
        while wait and not all(p.exists() for p in paths) and time.monotonic() < deadline:
            time.sleep(3)
        results = score_case(folder, case, version, arms, model)
        (folder / (case + ".grade")).write_text(json.dumps(results, indent=2) + "\n")
        return results
    with ThreadPoolExecutor(jobs) as pool:
        rows = [row for group in pool.map(score, cases or sample()) for row in group]
    eligible = [r for r in rows if r["reproducible"]]
    report = dict(benchmark=CODE_REV, dataset=DATA_REV, seed=SEED, batfish=version, model=model,
                  thinking=recorded_thinking(rows), violation_list=LIST, scored_spec_pct="as shown" if LIST == "cornetto" else 100, controls=controls,
                  excluded=sorted({r["case"] for r in rows if not r["reproducible"]}),
                  summary=metrics(eligible, arms), all_raw=metrics(rows, arms), trials=rows)
    if "cornetto" in arms:
        report.update(verification="post_hoc", max_completion_tokens=6000, max_agent_calls=TURNS)
        paired = paired_summary(rows, arms)
        if paired["pending"]:
            report.pop("all_raw")
        report.update(paired)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["summary"], indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["calibrate", "collect", "grade"])
    parser.add_argument("--live", action="store_true", help="Allow paid DeepSeek calls")
    parser.add_argument("--folder", type=Path, default=ROOT / "results/cornetto-pilot-thinking")
    parser.add_argument("--jobs", type=int, help="Trials at once. Default 16 when collecting with --codex, else 2")
    parser.add_argument("--arm", choices=ARMS, action="append", help="Collect or grade only these approaches")
    parser.add_argument("--split", choices=["development", "validation"], default="development")
    parser.add_argument("--limit", type=int, help="First cases of a seeded shuffle of the split")
    parser.add_argument("--tokens", type=int, default=6000, help="Completion limit per call, including reasoning")
    parser.add_argument("--wait", action="store_true", help="Wait for each case to finish")
    parser.add_argument("--with-author", action="store_true", help="Include Cornetto MiniAgent in grading")
    parser.add_argument("--out", type=Path, default=ROOT / "results/cornetto.scores.json")
    parser.add_argument("--codex", metavar="MODEL", help="Use this model through the Codex CLI and a ChatGPT plan")
    parser.add_argument("--effort", default="medium", help="Reasoning effort with --codex")
    args = parser.parse_args()
    if args.with_author and args.mode != "grade":
        parser.error("Collect MiniAgent separately with evals.cornetto_author")
    if args.live != (args.mode == "collect"):
        parser.error("--live is required exclusively for collection")
    # Codex trials mostly wait for replies. Grading loads Batfish, so it stays low.
    args.jobs = args.jobs or (16 if args.codex and args.mode == "collect" else 2)
    arms = tuple(args.arm or ARMS)
    cases = split_cases(args.split, args.limit)
    prepare()
    if args.mode == "collect":
        codex = CodexChat(model=args.codex, effort=args.effort) if args.codex else None
        collect(args.folder, args.jobs, arms, cases, args.tokens, codex)
    elif args.mode == "calibrate":
        calibration()
    else:
        grade(args.folder, args.jobs, args.out, args.wait, (*ARMS, "cornetto") if args.with_author else arms, cases,
              args.codex or "deepseek-flash")


if __name__ == "__main__":
    main()
