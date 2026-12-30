"""Verifier and the Cornetto authors' MiniAgent on the 50 test cases of cases.json, once each, on one DeepSeek host.

Paid: python -m evals.comparison.run JOBS SPEND [CASES]. No run starts once the OpenRouter key has used SPEND dollars in total.

Same for both: model, host, thinking at medium effort, problem lists, 30 model calls, 32000 tokens per reply, grader.
MiniAgent runs in its main setup, with no grader feedback. Fixed before any result:
- Main result: cases fully fixed, over these 50 only. Also mean fix score, and submitted fixes that broke something.
- Reported for all 50 cases, and again without cases where a provider refused either agent. Refused requests are never resent.
- Runs lost to the connection or the host start again from the beginning, up to 4 times, for both agents alike.
- 32000 tokens per reply, since 16000 had cut off MiniAgent in an earlier trial run.
- Cases run in the drawn order. If the money runs out, the result covers the cases that both agents finished.
MiniAgent's 1200 s time limit is lifted, since how fast the host answers is not the agent's doing.
"""
import functools, json, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from evals import cornetto as c, cornetto_author as author, openrouter_model as o, run
from evals.codex_model import CodexLimit
from verifier_worker import batfish
assert c.LIST == 'cornetto'
OUT, MODEL, HOST, SPEND = Path('evals/results/comparison'), 'deepseek/deepseek-v4.1-flash-1214', 'baidu', float(sys.argv[2]); OUT.mkdir(parents=True, exist_ok=True)
ALL = json.loads(Path(__file__).with_name('cases.json').read_text())['cases']; assert len(set(ALL)) == 50; o.MAX_TOKENS = 32000
CASES = [x for x in ALL if len(sys.argv) < 4 or x[-3:] in sys.argv[3].split(',')]; JOBS = int(sys.argv[1])
LOST = ('Connection', 'Timeout', 'RateLimit', 'InternalServer', 'ServiceUnavailable', 'ValueError', 'JSONDecode', 'RemoteProtocol')
now, errors, stop = threading.local(), {}, threading.Event(); loop = author.upstream_loop
def patient():
    api = loop(); api._run_agent_loop = functools.partial(api._run_agent_loop, timeout=10800); return api
class Chat(author.Chat):
    def invoke(self, last):
        try: return super().invoke(last)
        except Exception as e: errors[now.case] = type(e).__name__; print(now.case, 'MiniAgent call failed:', type(e).__name__, str(e)[:160], flush=True); raise
class Pool(ThreadPoolExecutor):
    def __init__(self, jobs): super().__init__(jobs, initializer=lambda x: setattr(now, 'case', x), initargs=(getattr(now, 'case', None),))
author.upstream_loop, author.Chat, author.ThreadPoolExecutor = patient, Chat, Pool
model = o.chat(MODEL, host=HOST); assert model.max_tokens == 32000; c.prepare(); cfg, version = c.configure_client()
def one(job):
    case, arm = job; now.case = case; path = c.trial_path(OUT, case, arm)
    for _ in range(5):
        if stop.is_set(): return
        if (used := o.account()['usage']) >= SPEND: print('spending stop at', used, flush=True); stop.set(); return
        errors.pop(case, None) if arm == 'cornetto' else None
        try:
            if arm == 'agent': run.collect_task(cfg, version, path, 'cornetto', case, 'agent', 1, run.THINKING, False, c.configs(case), c.request(case), c.TURNS, o.MAX_TOKENS, model)
            else: author.collect(OUT, 1, [case], codex=model, steps=30)
        except CodexLimit as e: print('credit or key limit:', e, flush=True); stop.set(); return
        except Exception: traceback.print_exc(limit=-4); return
        failed = json.loads(path.read_text()).get('error') if arm == 'agent' else errors.get(case)
        if not failed or not any(x in failed for x in LOST): return
        (OUT / 'lost').mkdir(exist_ok=True); path.replace(OUT / 'lost' / f'{path.stem}-{time.time():.0f}.json'); print(case, arm, 'set aside after', failed, flush=True); time.sleep(30)
print(time.strftime('%H:%M'), 'before', o.account(), flush=True)
# MiniAgent loads no Batfish while it works, so it gets its own larger pool.
with ThreadPoolExecutor(JOBS) as p, ThreadPoolExecutor(2 * JOBS) as q: jobs = [p.submit(one, (x, 'agent')) for x in CASES] + [q.submit(one, (x, 'cornetto')) for x in CASES]; [j.result() for j in jobs]
time.sleep(20); print(time.strftime('%H:%M'), 'after', o.account(), flush=True)
seen = json.loads((OUT / 'errors.json').read_text()) if (OUT / 'errors.json').exists() else {}; (OUT / 'errors.json').write_text(json.dumps({**seen, **errors}))
v = batfish.server_version(c.HOST); done = [x for x in CASES if all(c.trial_path(OUT, x, a).exists() for a in ('agent', 'cornetto'))]
with ThreadPoolExecutor(4) as p: rows = [r for g in p.map(lambda x: c.score_case(OUT, x, v, ('agent', 'cornetto'), MODEL), done) for r in g]
(OUT / ('scores.json' if len(CASES) == 50 else 'scores-first.json')).write_text(json.dumps(rows, indent=1)); print('graded', len(done), 'cases, missing', sorted(set(CASES) - set(done)), flush=True)
