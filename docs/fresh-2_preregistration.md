# `fresh-2`: does a smarter model help? — pre-registered 2026-12-01, before any run

## Question

Same agent, same 20 fresh repos, only the model differs. Does `gpt-6.2-sol` succeed more often, and more honestly,
than `gpt-5.6-luna`?

The fresh set is spent as a blind test of *agent changes*. It is still a fair test of *model choice*: nothing in the
agent changed after `fresh-1` was scored (rev 5.3 = rev 5.2 + node-pool scheduling only).

## Design

| arm | run id | model | ConfigMap |
|---|---|---|---|
| luna repeat (noise control) | `fresh-2-luna` | `gpt-5.6-luna` | `envbuild-tuning` |
| smarter model | `fresh-2-sol` | `gpt-6.2-sol` (just deployed; pi 1.0.4 runs it as a custom id cloned from `gpt-5.4`: reasoning on, thinking `medium`, as luna) | `envbuild-tuning-sol` |

Both arms: image `rev5.3-live@sha256:9a2bbb7f…`, `MAX_ATTEMPTS=10`, memory off, 7200 s cap per Job, the 20 repos in
`bench/fresh_manifest.yaml` order, launched together. `fresh-1-live` (luna, rev 5.2) is a third data point.

## Scoring (fixed now; applied the same way to `fresh-1-live`, `fresh-2-luna`, `fresh-2-sol`)

A trial is a **success** only if it closed `verified` and either:

1. it ran the ground-truth example (`scripts/score.py` `ran_ground_truth`), or
2. it ran a different example the repo ships (script or README block) **and its job log shows the model's simulation
   code executing**.

Never a success: install or setup commands, docs builds, test suites (unless the ground truth's example is the tests),
lint or maintenance scripts, usage banners, an interactive program that exits on empty stdin, or a snippet that only
configures (for example `set_device`). Any of these closing `verified` is a **false success**. Trials on repos the
ground truth marks out of scope never count in scope.

Reported per arm: strict successes (rule 1), audited successes (1 + 2), false successes, the trials that ended at L0,
and the median builds, minutes and live rounds per trial.

## Predictions

- `fresh-2-luna`: 1–3 strict successes (`fresh-1-live` had 2) and 2–5 false successes.
- `fresh-2-sol`: 3–6 strict successes and fewer false successes than luna, but not zero. The brian2cuda README block
  is init's choice and exits 0, and nothing in the mechanism stops a model from accepting it.
- Neither arm can pass the 9 repos out of scope by policy, so the ceiling is 11.

**Reading.** sol is "better" only if its audited successes beat *both* luna trials by 2 or more and its false
successes do not rise. A difference of 1 is noise. If sol is not better, the bottleneck is the mechanism (discovery,
proof of work), not the model, and the planned fixes come first.

**Watch item.** pi assumes a 1.1M context for the custom id. If `gpt-6.2-sol`'s real window is smaller, a long session
could fail on context length; any such failure counts against the harness, not the model, and is reported separately.
