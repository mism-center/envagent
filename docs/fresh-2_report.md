# `fresh-2`: a smarter model — 2026-12-01/02

Design, scoring rule and predictions: `docs/fresh-2_preregistration.md` (committed before any run, 6511c04).
Image `rev5.3-live@sha256:9a2bbb7f…` for both arms; only `AI_MODEL` differs. Canary `gate-rev5.3-sol` verified
first. All 40 Jobs completed under their cap; sol had one uncharged infra retry and no context-length errors (pi runs
`gpt-6.2-sol` as a custom id). Raw rows and scorer output: `docs/records/*fresh-2-*`.

## Result

| | luna #1 (`fresh-1-live`) | luna #2 (`fresh-2-luna`) | **sol (`fresh-2-sol`)** |
|---|---|---|---|
| scorer: verified, counted | 7 | 5 | 9 |
| rule 1: ran the ground-truth example | 2 | 1 | **5** |
| rule 2: shipped example, simulation shown in the log | 1 (opqua) | 0 | 2 (cbmpy, on-growth-and-form) |
| **audited successes (of 11 in scope)** | **3** | **1** | **7** |
| false success: nothing simulated | 4 | 4 | **0** |
| false success: test suite only | 2 | 2 | 2 |
| out of scope, verified, not counted | 0 | 0 | 2 |
| ended at L0 / reached L2+ | 6 / 12 | 7 / 11 | 4 / 15 |
| live rounds (sum) | 93 | 91 | 44 |
| minutes: median per repo / total | 5.1 / 139 | 5.4 / 131 | 3.5 / 191 |

**By the pre-registered reading, sol is better:** its 7 audited successes beat both luna trials by 4 or more (the
bar was 2), and its false successes fell from 6 to 2. Luna's own trials differ by 2, so the gap is well past noise.
Predictions: luna 1–3 strict (got 2 and 1); sol 3–6 strict (got 5) with fewer false successes but not none (got 2,
both test suites; no non-run passed).

## Audit notes

- **cbmpy (rule 2):** sol ran the README's untagged block as one command, exactly the form the ground truth names;
  GLPK solved the FBA (objective 1.0). Our README extractor cannot see untagged fences; the model could.
- **on-growth-and-form (rule 2):** README command plus `--preview`. `render.py:695` runs the whole phyllotaxis
  simulation before writing the cover; `--preview` skips only the per-frame re-run and the video encode, so ffmpeg
  was not exercised. sol said so in its verdict.
- **Out of scope, not counted:** mepognn ran one training epoch on CPU with validation, test and 8 artifacts, a real
  run the policy line excludes (the README documents only `cuda:0`). cleo ran a light-transmittance notebook, a
  component calculation rather than the closed-loop simulation.
- **Luna's false successes:** `make html`, `install_packages.R`, the `set_device` README block, `fly_chat.py` on
  empty stdin (#1), and `python -m myokit system`, a system-info printout (#2).

## What changed with the smarter model

1. **It fixed init's bad choices itself.** Of the seven discovery mistakes in fresh-1, sol corrected six:
   `make html` → the README block (2 live rounds, not 8), banner script → the phyllotaxis renderer, installer → the
   vignette, `fly_chat.py` → `chat_with_fly.py` with the documented arguments, `myokit icons` → `run example`, and it
   wrote cbmpy's untagged block. Only pymanga stayed on `pytest`.
2. **It closed honestly where luna passed something.** brian2cuda escalated (needs `nvcc`); opqua escalated on a
   crash in the repo's own code (`host.py:87`) instead of moving to another tutorial.
3. **It got further for less search.** Fewer L0 endings, more L2+, half the live rounds. Total time is higher only
   because two hard repos ran long (sbi4abm 81 min to L2, where luna stopped at L0; biosimspace 32 min).

## Caveats

One sol trial. The fresh set had been seen by the auditor, not the agent. LLM tokens are not recorded (every row
has `tokens: 0`), so this compares outcomes and wall time, not LLM cost.

## What it means for the plan

Most of fresh-1's failures were judgement, and the judgement came from the model. The model-independent fixes still
stand: the image command must be the verified command, L3 output kept, driver pods owned by the agent pod, and token
accounting so model cost can be compared. Proof of work stays as a guard: zero non-runs is one sol trial, not a guarantee. The discovery
heuristics (setup exclusions, untagged fences) matter less with sol, and could be left to the model.
