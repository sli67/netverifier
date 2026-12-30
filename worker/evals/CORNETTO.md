# Verifier and MiniAgent on Cornetto

[Cornetto](https://github.com/nsg-ethz/cornetto/tree/21641495fb6485c1d6d61d44597a58d87ed29de2) is a public benchmark of broken router
configurations. MiniAgent is its authors' own repair agent. Both agents get the same configurations and the same list of violated
forwarding properties. The benchmark's own evaluator scores the result with Batfish.

## Result, 29 and 30 December 2026

| | Fully fixed | Mean fix score | Handed in a wrong fix |
|---|---|---|---|
| Verifier | 44 of 50 (88%) | 97% | 0 |
| MiniAgent with Batfish checking | 19 of 50 (38%) | 72% | 2 |
| MiniAgent without checking | 18 of 50 (36%) | 62% | 12 |

Verifier fixed 25 cases that MiniAgent with checking did not, and none the other way round (exact p = 6e-08).

- **Same for all:** DeepSeek V4.1 Flash on one host, thinking on, medium effort, at most 30 model calls and 32,000 tokens per reply, one run per case.
- **Cases:** 50 drawn with a fixed seed from the 160 test cases in the [split](cornetto-split.json), none of them used before. Verifier was developed on other Cornetto cases.
- **Checking:** Verifier always checks its edits with Batfish. The second row uses MiniAgent's published `per_step` mode, a tool that reports fixed, unfixed and newly broken properties. The third row is the paper's main setup.
- **Fully fixed:** every violated property is fixed and no working one that the benchmark lists breaks. The mean score also counts unfinished fixes: Verifier's best one, and MiniAgent's files as it left them.

## Limits

- This compares agents under a call limit. MiniAgent with checking used all 30 calls in 29 of its 31 misses. Without a limit, a bare loop with
  Batfish fixed 29 of 30 cases and Codex with Batfish all 30 (another draw, 10 of them also in these 50).
- The checking run was made a day later than the other two. It was interrupted once, and cases lost in progress started again from the beginning.
- Verifier ran before the warning about existing rules was added. It has not been rerun since.

## Files

- [comparison/compare.py](comparison/compare.py) prints the table from the saved scores of [both agents](comparison/scores.json) and of [MiniAgent with checking](comparison/scores-checking.json).
- [comparison/run.py](comparison/run.py) and [comparison/run_checking.py](comparison/run_checking.py) made the runs. [comparison/pick.py](comparison/pick.py) drew the [cases](comparison/cases.json).
- `cornetto.py` loads and grades cases, `cornetto_author.py` runs the published MiniAgent loop, and `run.py` runs Verifier.

## Running it

From the worker directory. The downloads go to the ignored `results` folder.

```bash
uv run --frozen python -m evals.comparison.compare  # free, needs nothing else

mkdir -p evals/results
git clone https://github.com/nsg-ethz/cornetto.git evals/results/cornetto-upstream
git -C evals/results/cornetto-upstream checkout --detach 21641495fb6485c1d6d61d44597a58d87ed29de2
git clone https://huggingface.co/datasets/iprotogeros/cornetto-benchmark evals/results/cornetto-data
git -C evals/results/cornetto-data checkout --detach cdf3d68ecc47b4afe63e6b3ca8f5c07821c191bd
uv pip install --target evals/results/cornetto-deps networkx==3.5
docker run --detach --rm --name verifier-cornetto --memory=10g -p 127.0.0.1:9996:9996 iprotogeros/batfish-allione@sha256:333119e3ccd448d0d096973f1002552c580d0daefc90a0331f84cef7a656ff47

# Paid. .env needs OPENROUTER_API_KEY. DEEPSEEK_API_KEY must be set too, but these runs do not use it.
# 8 cases at a time, stopping once the OpenRouter key has used 5 dollars in total.
uv run --frozen --env-file .env python -m evals.comparison.run 8 5
uv run --frozen --env-file .env python -m evals.comparison.run_checking 8 5
```
