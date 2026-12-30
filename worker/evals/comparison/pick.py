"""Draw 50 of the 160 untouched test cases: the split's own seeded shuffle, first 50 whose broken network grades as published.
Only the grade of the unrepaired network is looked at. No model is called."""
import json
from concurrent.futures import ThreadPoolExecutor
from evals import cornetto as c
assert c.LIST == 'cornetto'
OUT, N = c.Path(__file__).with_name('cases.json'), 50; assert not OUT.exists()
c.prepare(); c.configure_client(); print('controls', c.calibration(), flush=True)
order = json.loads((c.ROOT / 'cornetto-split.json').read_text())['test']; assert len(set(order)) == 160; c.random.Random(c.SEED).shuffle(order)
def usable(case):
    try:
        with c.network(c.HOST) as bf: bf.init_snapshot(str(c.DATA / case / 'final_configs'), name='base'); b = c.evaluate(bf, 'base', case)
        c.request(case); return not b['fixed'] and not b['side_effects'] and b['not_fixed'] > 0
    except Exception as e: print(case, 'cannot be graded:', type(e).__name__, str(e)[:200], flush=True); return False
good, bad, at = [], [], 0
with ThreadPoolExecutor(4) as p:
    while len(good) < N:
        batch = order[at:at + N - len(good)]; at += len(batch)
        for case, ok in zip(batch, p.map(usable, batch)): (good if ok else bad).append(case)
OUT.write_text(json.dumps(dict(cases=good, unusable=bad))); print(len(good), 'cases, unusable', bad, flush=True)
