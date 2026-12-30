"""Run the pinned Cornetto MiniAgent loop with DeepSeek and deferred verification."""

import argparse
import ast
import csv
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from . import cornetto as c
from . import run
from .codex_model import CodexLimit
from .session import digest


def upstream_loop():
    # Import just the published loop and environment. The full experiment launcher
    # imports other model providers, GPU libraries and private diagnosis scoring.
    path = c.UPSTREAM / "src/modules/MiniAgent.py"
    tree = ast.parse(path.read_text())
    keep = {"ToolEnvironment", "_run_agent_loop", "_query_model", "_truncate_old_observations"}
    tree.body = [n for n in tree.body if (
        isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name in keep or
        isinstance(n, ast.Import) or
        isinstance(n, ast.ImportFrom) and n.module in {
            "typing", "datetime", "langchain_core.messages", "src.utils.parser_utils.parsers",
            "src.utils.prompt_utils.prompts_alt_patch"})]
    # Upstream estimates are logging-only. Count actual provider usage via Budget.
    import logging
    ns = dict(token_counter=lambda text: 0, logger=logging.getLogger("cornetto"))
    exec(compile(tree, str(path), "exec"), ns)
    return SimpleNamespace(**ns)


class Chat:
    """MiniAgent loads the full truncated history into memory before each invoke."""

    def __init__(self, model):
        messages = []
        self.memory = SimpleNamespace(chat_memory=SimpleNamespace(
            messages=messages, clear=messages.clear, add_message=messages.append))
        self.model = model
        self.limit = None

    def invoke(self, last):
        messages = self.memory.chat_memory.messages
        if messages[-1:] != last:
            raise ValueError("MiniAgent history is missing the current turn")
        try:
            return self.model.invoke(list(messages))
        except CodexLimit as error:
            self.limit = error  # the upstream loop would record it as a model failure
            raise


def environment(api, case, files):
    with c.specfile(case, c.shown_percent(case)).open(newline="") as f:
        violations = [",".join(row) for row in csv.reader(f) if row[-1].startswith("broken")]
    topology = json.loads((c.DATA / case / "data_and_metrics/topology.json").read_text())

    def forbidden(**kwargs):
        raise AssertionError("Hidden grading is unavailable during inference")

    return api.ToolEnvironment(
        faulty_configs=files, original_configs={}, full_faulty_configs=files, topology=topology,
        violated_specs=violations, specification_csv_path=None, original_specs=None,
        net_env=forbidden, evaluator=forbidden, evaluator_kwargs={}, verification_mode="post_hoc",
    )


def collect(folder, jobs, cases=None, codex=None, steps=20):
    """codex is a codex_model.CodexChat to use in place of the DeepSeek API. The paper's main setup has 30 steps."""
    cfg, version = c.configure_client()
    api = upstream_loop()
    folder.mkdir(parents=True, exist_ok=True)

    def solve(case):
        files = c.configs(case)
        path = c.trial_path(folder, case, "cornetto")
        if path.exists():
            old = c.load_trial(path, case, "cornetto", version, files, codex.model if codex else "deepseek-flash")
            if old["thinking"] != run.THINKING or old["verification"] != "post_hoc":
                raise ValueError("Use a fresh output folder")
            return
        budget = run.Budget(steps)
        if codex:
            model = codex.model_copy(update={"callbacks": [budget]})
        else:
            model = run.ChatDeepSeek(model=cfg.agent_model, api_key=cfg.deepseek_api_key,
                                     extra_body={"thinking": {"type": run.THINKING}},
                                     max_retries=0, timeout=120, max_tokens=6000, callbacks=[budget])
        chat = Chat(model)
        env = environment(api, case, files)
        print("Starting", case, flush=True)
        start = time.monotonic()
        output, meta = api._run_agent_loop(chat, env, api._agent_system_prompt(steps), max_steps=steps)
        if chat.limit:
            raise chat.limit
        status = meta["terminated_reason"].split(":")[0]
        row = dict(lab="cornetto", case=case, arm="cornetto", trial=1, model=codex.model if codex else cfg.agent_model,
                   steps_allowed=steps, **(dict(provider=getattr(codex, "provider", "codex-exec"), effort=codex.effort,
                                                empty_replies=budget.empty_replies) if codex else {}),
                   thinking=run.THINKING, batfish=version, input_hash=digest(files),
                   intent=c.request(case), clarification="default", verification="post_hoc",
                   status=status, seconds=round(time.monotonic()-start, 2), calls=budget.calls,
                   **({"cost_usd": round(budget.cost, 6)} if budget.cost else {}),
                   tokens=budget.usage_metadata, actions=[s["action"] for s in meta["steps"]],
                   finish_reasons=budget.finish_reasons)
        if status in ("submitted", "max_steps_reached", "timeout"):
            row["output"] = output
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(row, indent=2) + "\n")
        temp.replace(path)
        print(case, status, budget.calls, row["seconds"], flush=True)

    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(solve, cases or c.sample()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--folder", type=c.Path, default=c.ROOT / "results/cornetto-pilot-thinking")
    args = parser.parse_args()
    c.prepare()
    collect(args.folder, args.jobs)
