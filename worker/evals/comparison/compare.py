"""Print the table in CORNETTO.md from the saved scores. Free: python -m evals.comparison.compare. Written before the results."""
import json
from math import comb
from pathlib import Path
R = Path(__file__).parent; new = {r['case']: r for r in json.loads((R / 'scores-checking.json').read_text())}; old = json.loads((R / 'scores.json').read_text())
arms = {'Verifier': {r['case']: r for r in old if r['arm'] == 'agent'}, 'MiniAgent, no checking': {r['case']: r for r in old if r['arm'] == 'cornetto'}, 'MiniAgent, checking': new}
C = sorted(new); print(len(C), 'cases; missing', sorted(set(arms['Verifier']) - set(C))); assert all(arms[a][x]['input_hash'] == new[x]['input_hash'] for a in arms for x in C)
for a, r in arms.items():
    q = [r[x] for x in C]; done = [x for x in q if x['status'] in ('submitted', 'approve')]
    print(f"{a}: fully fixed {sum(x['passed'] for x in q)} of {len(q)}; mean fix score {sum((x.get('partial_result') or x)['fix_rate'] for x in q) / len(q):.0%}; handed in {len(done)}, of these wrong {sum(not x['passed'] for x in done)}, broke something {sum(x['side_effects'] > 0 for x in done)}; hit the limit {sum(x['calls'] >= 30 for x in q)}; median calls {sorted(x['calls'] for x in q)[len(q) // 2]}")
def pair(a, b):
    m = sum(arms[a][x]['passed'] and not arms[b][x]['passed'] for x in C); n = sum(arms[b][x]['passed'] and not arms[a][x]['passed'] for x in C); t = m + n
    print(f'{a} only {m}, {b} only {n}, exact p = {min(1, 2 * sum(comb(t, i) for i in range(min(m, n) + 1)) / 2 ** t) if t else 1:.2g}')
pair('Verifier', 'MiniAgent, checking'); pair('MiniAgent, checking', 'MiniAgent, no checking')
print('cost', round(sum(x.get('cost') or 0 for x in new.values()), 4), '; never used verify:', sum(not x['checks'] for x in new.values()))
