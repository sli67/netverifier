"""The Cornetto authors' MiniAgent with their own Batfish checking tool on, on the same 50 cases. Once each.

Paid: python -m evals.comparison.run_checking JOBS SPEND. No run starts once the OpenRouter key has used SPEND dollars in total.
In run.py MiniAgent ran in the paper's main setup, without checking (18 of 50 fully fixed), and Verifier, which checks, fixed 44.
Everything else as in run.py: model, host, thinking, medium effort, problem lists, 30 model calls, 32000 tokens per reply, grader.
Fixed before any result:
- Main result: cases fully fixed out of 50, next to the saved 44 and 18. Also mean fix score, and submitted fixes that broke something.
- Checking is MiniAgent's published per_step mode: the benchmark's own report of fixed, unfixed and newly broken properties.
- The other two results are not rerun. All three are one run per case.
- Runs lost to the connection or the host start again, up to 4 times. Refused requests are never resent.
- If the money runs out, the result covers the cases that finished, in the drawn order.
"""
import functools, json, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from evals import cornetto as c, cornetto_author as author, openrouter_model as o
O = Path('evals/results/comparison-checking'); ARMS = {'mini-30-check': (30, True)}; SPEND = float(sys.argv[2])
o.MAX_TOKENS = 32000; now, errors, slots = threading.local(), {}, threading.Semaphore(4)
LOST = ('Connection', 'Timeout', 'RateLimit', 'InternalServer', 'ServiceUnavailable', 'ValueError', 'JSONDecode', 'RemoteProtocol')
def cases(): return json.loads(Path(__file__).with_name('cases.json').read_text())['cases']
def simulate(local_scenario_path):
    from src.utils.evaluation_utils.forwarding_analysis.extract_forwarding_predicates import extract_forwarding_predicates
    with slots, c.network(c.HOST) as bf:
        bf.init_snapshot(str(local_scenario_path), name='try'); return extract_forwarding_predicates(bf.q.forwardingBehaviorTable().answer(snapshot='try').frame(), snapshot='try', bf=bf)
plain = author.environment
def environment(api, case, files):
    env = plain(api, case, files); now.env = env
    if now.check:
        from src.utils.evaluation_utils.newer_spec_evaluator import generate_spec_fix_report
        env.verification_mode, env.net_env, env.evaluator, env.evaluator_kwargs, env.specification_csv_path = 'per_step', simulate, lambda reference_spec=None, **k: generate_spec_fix_report(**k), {}, str(c.specfile(case, c.shown_percent(case)))
    return env
loop = author.upstream_loop
def patient(): api = loop(); api._run_agent_loop = functools.partial(api._run_agent_loop, timeout=10800); return api
class Chat(author.Chat):
    def invoke(self, last):
        try: return super().invoke(last)
        except Exception as e: errors[now.key] = type(e).__name__; print(now.key, 'call failed:', type(e).__name__, str(e)[:160], flush=True); raise
class Here:  # author.collect starts a pool of its own. Stay in this thread, which knows its case and arm.
    def __init__(self, jobs): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def map(self, f, xs): return map(f, xs)
author.environment, author.upstream_loop, author.Chat, author.ThreadPoolExecutor = environment, patient, Chat, Here
def one(job):
    case, arm = job; steps, now.check = ARMS[arm]; now.key = (case, arm); path = c.trial_path(O / arm, case, 'cornetto')
    for _ in range(5):
        if path.exists(): return
        if o.account()['usage'] >= SPEND: print('spending stop', case, arm, flush=True); return
        errors.pop(now.key, None)
        try: author.collect(O / arm, 1, [case], codex=MODEL, steps=steps)
        except Exception: traceback.print_exc(limit=-4); return
        row = json.loads(path.read_text()); row.update(verification=now.env.verification_mode, checks=[{k: h[k] for k in ('fixed', 'not_fixed', 'side_effects')} for h in now.env.verification_history]); path.write_text(json.dumps(row, indent=1))
        if not any(x in errors.get(now.key, '') for x in LOST): print(time.strftime('%T'), case, arm, row['status'], row['calls'], 'calls', len(row['checks']), 'checks', f"${row.get('cost_usd', 0)}", flush=True); return
        (O / 'lost').mkdir(exist_ok=True); path.replace(O / 'lost' / f'{arm}-{case}-{time.time():.0f}.json'); time.sleep(30)
if __name__ == '__main__':
    MODEL = o.chat('deepseek/deepseek-v4.1-flash-1214', host='baidu'); assert MODEL.max_tokens == 32000; c.prepare(); c.configure_client(); C = cases(); print(time.strftime('%T'), C, 'before', o.account()['usage'], flush=True)
    with ThreadPoolExecutor(int(sys.argv[1])) as p: list(p.map(one, [(x, a) for a in ARMS for x in C]))
    time.sleep(15); print(time.strftime('%T'), 'after', o.account()['usage'], flush=True); rows = []
    def grade(x):
        p = c.trial_path(O / 'mini-30-check', x, 'cornetto')
        if not p.exists(): return []
        r = json.loads(p.read_text()); return [{**s, 'arm': 'mini-30-check', 'checks': r['checks'], 'cost': r.get('cost_usd'), 'actions': r['actions']} for s in c.score_rows(x, c.configs(x), [r])]
    with ThreadPoolExecutor(4) as p: rows = [r for g in p.map(grade, C) for r in g]
    (O / 'scores.json').write_text(json.dumps(rows, indent=1))
    for a in ARMS: print(a, [(r['case'][-3:], 'FULL' if r['passed'] else round(r['fix_rate'], 2), 'broke' if r['side_effects'] else '', r['status'], r['calls']) for r in rows if r['arm'] == a], flush=True)
    print('graded', len(rows), flush=True)
