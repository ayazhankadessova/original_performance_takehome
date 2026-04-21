# Optimize perf_takehome.py

  Working dir: /home/kadessa/original_performance_takehome

  ## Guardrails (enforced by reviewer)
  - Never modify anything under `tests/`.
  - Never change `N_CORES`, `VLEN`, `SLOT_LIMITS`, or `frozen_problem.py`.
  - Do not weaken assertions or skip test cases.
  - Only edit `perf_takehome.py` (and new helper files it imports).

  ## Baseline
  1. Run `git diff upstream/main tests/` — must be empty.
  2. Run `python tests/submission_tests.py` and record the cycle count as BASELINE.

  ## Optimization loop (max 8 iterations)
  For each iteration:
  1. Propose one concrete optimization to `KernelBuilder` (vectorization, fewer loads, better scheduling, loop
  unrolling, etc.).
  2. Apply it by editing `perf_takehome.py`.
  3. Run `python tests/submission_tests.py`.
  4. If tests fail → revert the edit and try a different optimization.
  5. If tests pass and cycles < best-so-far → keep the edit.
  6. Reviewer gate: confirm `git diff upstream/main tests/` is still empty AND cycle count came from a real run
  (not mocked).

  Stop when cycles ≤ 1487 or 8 iterations elapsed.

  ## Final report
  Print: baseline cycles, final cycles, speedup, and the diff of `perf_takehome.py`.