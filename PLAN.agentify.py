from __future__ import annotations

import difflib
import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parent
PLAN_PATH = REPO_ROOT / "PLAN.md"
PERF_PATH = REPO_ROOT / "perf_takehome.py"
TARGET_CYCLES = 1487
MAX_ITERATIONS = 8
AGENTIFY_SRC = Path("/home/kadessa/agentify/src")

if AGENTIFY_SRC.is_dir():
    sys.path.insert(0, str(AGENTIFY_SRC))

from agentify import ReviewStatus, call_executor, call_reviewer


def main() -> None:
    os.chdir(REPO_ROOT)
    run_workflow()


def run_workflow() -> None:
    if not PLAN_PATH.is_file():
        raise RuntimeError(f"Plan file not found: {PLAN_PATH}")
    if not PERF_PATH.is_file():
        raise RuntimeError(f"Kernel file not found: {PERF_PATH}")

    initial_perf_contents = PERF_PATH.read_text(encoding="utf-8")

    tests_diff = run_command(["git", "diff", "upstream/main", "--", "tests/"])
    if tests_diff.returncode != 0:
        raise RuntimeError(
            "Baseline `git diff upstream/main tests/` failed.\n"
            f"{format_completed_process(tests_diff)}"
        )
    if tests_diff.stdout.strip():
        raise RuntimeError(
            "Baseline guardrail failed: tests/ differs from upstream/main.\n"
            f"{tests_diff.stdout}"
        )

    baseline_run = run_submission_tests()
    combined_output = baseline_run.stdout + "\n" + baseline_run.stderr
    if "FAIL: test_kernel_correctness" in combined_output or "ERROR:" in combined_output:
        raise RuntimeError(
            "Baseline correctness test failed.\n"
            f"{format_completed_process(baseline_run)}"
        )
    baseline_cycles = parse_cycle_count(baseline_run.stdout)
    best_cycles = baseline_cycles
    allowed_existing_paths = {"perf_takehome.py"}

    print(f"Baseline cycles: {baseline_cycles}")

    attempt_notes: list[str] = []

    for iteration in range(1, MAX_ITERATIONS + 1):
        if best_cycles <= TARGET_CYCLES:
            print(f"Reached target cycle count {best_cycles} <= {TARGET_CYCLES}.")
            break

        attempt_snapshot = snapshot_repo()
        prompt = build_executor_prompt(
            iteration=iteration,
            best_cycles=best_cycles,
            attempt_notes=attempt_notes,
        )
        executor_output = call_executor(prompt)
        optimization_label = summarize_optimization(executor_output)

        illegal_changes = detect_illegal_changes(
            attempt_snapshot,
            allowed_existing_paths=allowed_existing_paths,
        )
        if illegal_changes:
            restore_snapshot(attempt_snapshot)
            reason = (
                f"Iteration {iteration}: rejected `{optimization_label}` because it changed "
                f"disallowed paths: {', '.join(illegal_changes)}"
            )
            print(reason)
            attempt_notes.append(reason)
            continue

        test_run = run_submission_tests()
        combined = test_run.stdout + "\n" + test_run.stderr
        if "FAIL: test_kernel_correctness" in combined or "ERROR:" in combined:
            restore_snapshot(attempt_snapshot)
            reason = (
                f"Iteration {iteration}: reverted `{optimization_label}` because "
                "the correctness test failed."
            )
            print(reason)
            attempt_notes.append(reason)
            continue

        current_cycles = parse_cycle_count(test_run.stdout)
        if current_cycles >= best_cycles:
            restore_snapshot(attempt_snapshot)
            reason = (
                f"Iteration {iteration}: reverted `{optimization_label}` because "
                f"{current_cycles} cycles did not beat best-so-far {best_cycles}."
            )
            print(reason)
            attempt_notes.append(reason)
            continue

        tests_diff = run_command(["git", "diff", "upstream/main", "--", "tests/"])
        if tests_diff.returncode != 0:
            restore_snapshot(attempt_snapshot)
            raise RuntimeError(
                "Reviewer precondition failed: could not diff tests/ against upstream/main.\n"
                f"{format_completed_process(tests_diff)}"
            )
        if tests_diff.stdout.strip():
            restore_snapshot(attempt_snapshot)
            reason = (
                f"Iteration {iteration}: reverted `{optimization_label}` because "
                "tests/ changed relative to upstream/main."
            )
            print(reason)
            attempt_notes.append(reason)
            continue

        reviewer_status, reviewer_reason = call_reviewer(
            (
                "Confirm this optimization attempt is acceptable to keep. Mark complete only "
                "if the evidence shows both of the following: "
                "1) `git diff upstream/main tests/` is empty, and "
                "2) the reported cycle count came from a real `python tests/submission_tests.py` "
                "run rather than a mocked or invented result."
            ),
            build_reviewer_evidence(
                executor_output=executor_output,
                optimization_label=optimization_label,
                tests_diff=tests_diff,
                test_run=test_run,
                parsed_cycles=current_cycles,
            ),
        )

        if reviewer_status == ReviewStatus.COMPLETE:
            best_cycles = current_cycles
            allowed_existing_paths.update(new_files_since(attempt_snapshot))
            print(
                f"Iteration {iteration}: kept `{optimization_label}` with improved cycle count "
                f"{current_cycles}."
            )
            attempt_notes.append(
                f"Iteration {iteration}: kept `{optimization_label}` and reached {current_cycles} cycles."
            )
            continue

        if reviewer_status == ReviewStatus.INCOMPLETE:
            restore_snapshot(attempt_snapshot)
            reason = (
                f"Iteration {iteration}: reverted `{optimization_label}` because reviewer "
                f"marked it incomplete: {reviewer_reason}"
            )
            print(reason)
            attempt_notes.append(reason)
            continue

        restore_snapshot(attempt_snapshot)
        raise RuntimeError(
            f"Reviewer blocked iteration {iteration} (`{optimization_label}`): "
            f"{reviewer_status.value}: {reviewer_reason}"
        )

    final_cycles = current_cycle_count()
    final_perf_contents = PERF_PATH.read_text(encoding="utf-8")
    final_diff = build_perf_diff(initial_perf_contents, final_perf_contents)
    speedup = baseline_cycles / final_cycles

    print(f"Final cycles: {final_cycles}")
    print(f"Speedup: {speedup:.6f}x")
    print("Diff of perf_takehome.py:")
    print(final_diff if final_diff else "(no changes)")


def build_executor_prompt(
    *,
    iteration: int,
    best_cycles: int,
    attempt_notes: list[str],
) -> str:
    prior_attempts = "\n".join(f"- {note}" for note in attempt_notes) or "- none yet"
    return f"""\
You are optimizing Anthropic's original performance take-home in {REPO_ROOT}.

This is iteration {iteration} of at most {MAX_ITERATIONS}. The best verified cycle count so far is {best_cycles}.
Target: reach {TARGET_CYCLES} cycles or lower.

Guardrails:
- Never modify anything under tests/.
- Never change N_CORES, VLEN, SLOT_LIMITS, problem.py, or frozen_problem.py.
- Do not weaken assertions or skip test cases.
- Only edit perf_takehome.py and any new helper files that perf_takehome.py imports.
- Apply exactly one concrete optimization to KernelBuilder. Do not batch multiple unrelated ideas together.

Files:
- Plan: {PLAN_PATH}
- Kernel file: {PERF_PATH}

Previous attempt outcomes:
{prior_attempts}

Required output format:
- First non-empty line must be `Optimization: <short description>`.
- Then briefly explain what you changed and list changed files.

Do the work now. Make the code change directly in the repo.
"""


def run_submission_tests() -> subprocess.CompletedProcess[str]:
    return run_command([sys.executable, "tests/submission_tests.py"])


def current_cycle_count() -> int:
    result = run_submission_tests()
    combined = result.stdout + "\n" + result.stderr
    if "FAIL: test_kernel_correctness" in combined or "ERROR:" in combined:
        raise RuntimeError(
            "Final correctness test failed.\n"
            f"{format_completed_process(result)}"
        )
    return parse_cycle_count(result.stdout)


def parse_cycle_count(output: str) -> int:
    matches = re.findall(r"CYCLES:\s*(\d+)", output)
    if not matches:
        raise RuntimeError(f"Could not parse a cycle count from test output:\n{output}")
    return int(matches[-1])


def run_command(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def summarize_optimization(executor_output: str) -> str:
    for line in executor_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("optimization:"):
            return stripped.split(":", 1)[1].strip() or "unspecified optimization"
        return stripped
    return "unspecified optimization"


def snapshot_repo() -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for path in REPO_ROOT.rglob("*"):
        if should_ignore_path(path) or not path.is_file() or path.is_symlink():
            continue
        snapshot[str(path.relative_to(REPO_ROOT))] = path.read_bytes()
    return snapshot


def should_ignore_path(path: Path) -> bool:
    parts = path.relative_to(REPO_ROOT).parts
    return any(part in {".git", "__pycache__"} for part in parts)


def restore_snapshot(snapshot: dict[str, bytes]) -> None:
    current_paths = {
        str(path.relative_to(REPO_ROOT))
        for path in REPO_ROOT.rglob("*")
        if not should_ignore_path(path) and path.is_file() and not path.is_symlink()
    }
    snapshot_paths = set(snapshot)

    for rel_path in sorted(current_paths - snapshot_paths):
        (REPO_ROOT / rel_path).unlink()

    for rel_path, content in snapshot.items():
        path = REPO_ROOT / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    prune_empty_dirs(REPO_ROOT)


def prune_empty_dirs(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if should_ignore_path(path) or not path.is_dir():
            continue
        try:
            path.rmdir()
        except OSError:
            continue


def detect_illegal_changes(
    snapshot: dict[str, bytes],
    *,
    allowed_existing_paths: set[str],
) -> list[str]:
    current_snapshot = snapshot_repo()
    illegal_paths: list[str] = []

    snapshot_paths = set(snapshot)
    current_paths = set(current_snapshot)

    for rel_path in sorted(snapshot_paths | current_paths):
        before = snapshot.get(rel_path)
        after = current_snapshot.get(rel_path)
        if before == after:
            continue
        if is_allowed_change(
            rel_path,
            existed_before=rel_path in snapshot_paths,
            allowed_existing_paths=allowed_existing_paths,
        ):
            continue
        illegal_paths.append(rel_path)

    return illegal_paths


def is_allowed_change(
    rel_path: str,
    *,
    existed_before: bool,
    allowed_existing_paths: set[str],
) -> bool:
    path = Path(rel_path)
    parts = path.parts
    if "tests" in parts:
        return False
    if path.name == "frozen_problem.py":
        return False
    if existed_before:
        return rel_path in allowed_existing_paths
    return True


def new_files_since(snapshot: dict[str, bytes]) -> set[str]:
    current_paths = set(snapshot_repo())
    snapshot_paths = set(snapshot)
    return current_paths - snapshot_paths


def build_reviewer_evidence(
    *,
    executor_output: str,
    optimization_label: str,
    tests_diff: subprocess.CompletedProcess[str],
    test_run: subprocess.CompletedProcess[str],
    parsed_cycles: int,
) -> str:
    return "\n\n".join(
        [
            f"Optimization label: {optimization_label}",
            "Executor output:\n" + executor_output.strip(),
            "git diff upstream/main -- tests/:\n" + format_completed_process(tests_diff),
            "python tests/submission_tests.py:\n" + format_completed_process(test_run),
            f"Parsed cycle count from the real test run: {parsed_cycles}",
        ]
    )


def format_completed_process(result: subprocess.CompletedProcess[str]) -> str:
    stdout = result.stdout.strip() or "(empty)"
    stderr = result.stderr.strip() or "(empty)"
    return (
        f"exit_code={result.returncode}\n"
        f"stdout:\n{stdout}\n"
        f"stderr:\n{stderr}"
    )


def build_perf_diff(before: str, after: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="perf_takehome.py (baseline)",
            tofile="perf_takehome.py (final)",
            lineterm="",
        )
    )


if __name__ == "__main__":
    main()
