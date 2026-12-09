"""Run the promptfoo evals and print pass rates per prompt version (the before/after numbers).

    python evals/run_evals.py                                              # v1 vs v2, full suite
    python evals/run_evals.py --providers v2-guarded --min-pass-rate 0.9   # CI gate on v2 only
    python evals/run_evals.py --summarize evals/results/<file>.json        # re-print an earlier run

Needs promptfoo (run `npm install` once; the version is pinned in package.json) and
Claude credentials (ANTHROPIC_API_KEY, or `ant auth login`).
Every run calls the Claude API and costs money.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

EVALS = Path(__file__).resolve().parent
ROOT = EVALS.parent
RESULTS = EVALS / "results"


def promptfoo_bin() -> str:
    """The promptfoo installed by `npm install` (version pinned in package.json)."""
    found = shutil.which("promptfoo", path=str(ROOT / "node_modules" / ".bin"))
    if not found:
        sys.exit("promptfoo not found: install Node.js 20+, then run `npm install` in the project folder.")
    return found


def run_promptfoo(providers: str | None, output: Path, concurrency: int) -> int:
    env = {
        **os.environ,
        "PROMPTFOO_PYTHON": sys.executable,  # the same Python (and packages) as this script
        "PYTHONPATH": str(ROOT),
        "PYTHONIOENCODING": "utf-8",
        "PROMPTFOO_DISABLE_TELEMETRY": "1",
        "PROMPTFOO_DISABLE_UPDATE": "1",
        "PROMPTFOO_FAILED_TEST_EXIT_CODE": "0",  # this script decides pass/fail from the results
    }
    cmd = [
        promptfoo_bin(), "eval",
        "-c", str(EVALS / "promptfooconfig.yaml"),
        "-o", str(output),
        "-j", str(concurrency),
        "--no-cache",
    ]
    if providers:
        cmd += ["--filter-providers", providers]
    return subprocess.run(cmd, cwd=EVALS, env=env).returncode


def summarize(path: Path) -> dict[str, tuple[int, int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data["results"]["results"]

    providers: list[str] = []
    tests: list[str] = []
    grid: dict[tuple[str, str], str] = {}
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    models: set[str] = set()
    for row in rows:
        model = ((row.get("response") or {}).get("metadata") or {}).get("model")
        if model:
            models.add(model)
        provider = row["provider"].get("label") or row["provider"]["id"]
        test = (row.get("testCase") or {}).get("description") or row["vars"].get("question", "?")
        passed = bool(row.get("success"))
        if provider not in providers:
            providers.append(provider)
        if test not in tests:
            tests.append(test)
        grid[(test, provider)] = "pass" if passed else ("ERROR" if row.get("error") and not row.get("gradingResult") else "FAIL")
        totals[provider][0] += passed
        totals[provider][1] += 1

    lines = [f"Eval results from {path.name}", ""]
    if models:
        lines += [f"Agent model: {', '.join(sorted(models))}", ""]
    lines.append("| Test | " + " | ".join(providers) + " |")
    lines.append("|---|" + "---|" * len(providers))
    for test in tests:
        lines.append(f"| {test} | " + " | ".join(grid.get((test, p), "-") for p in providers) + " |")
    lines.append("")
    for provider in providers:
        passed, total = totals[provider]
        lines.append(f"{provider}: {passed}/{total} passed ({passed / total:.0%})")
    report = "\n".join(lines)
    print("\n" + report)
    (RESULTS / "latest.md").write_text(report + "\n", encoding="utf-8")
    return {p: tuple(t) for p, t in totals.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--providers", help="only run providers whose label matches, e.g. v2-guarded")
    parser.add_argument("--min-pass-rate", type=float, help="fail unless every provider reaches this pass rate (0-1)")
    parser.add_argument("-j", "--concurrency", type=int, default=2, help="parallel test runs (default 2)")
    parser.add_argument("--summarize", type=Path, help="only print the summary of an existing results file")
    args = parser.parse_args()

    RESULTS.mkdir(exist_ok=True)
    if args.summarize:
        output = args.summarize
    else:
        output = RESULTS / f"{datetime.now():%Y%m%d-%H%M%S}.json"
        code = run_promptfoo(args.providers, output, args.concurrency)
        if code != 0 or not output.exists():
            print(f"promptfoo exited with code {code}")
            return code or 1

    totals = summarize(output)
    if not totals:
        print("No results.")
        return 1
    if args.min_pass_rate is not None:
        low = {p: t for p, t in totals.items() if t[0] / t[1] < args.min_pass_rate}
        if low:
            print(f"FAIL: below the {args.min_pass_rate:.0%} pass-rate gate: {', '.join(low)}")
            return 1
        print(f"OK: every provider reached the {args.min_pass_rate:.0%} pass-rate gate.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
