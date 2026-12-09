"""Fail a pull request that changes protected files without the matching approval label.

The label is a speed bump, not the real gate: CODEOWNERS review (with branch
protection) is the gate. The bot or agent account that opens PRs must not have
permission to add these labels itself.

CI usage (labels come in through an environment variable, never pasted into the shell):
    PR_LABELS='["pricing-change-approved"]' python scripts/check_protected_paths.py --base origin/main
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# path prefix -> (why it is protected, label needed to change it)
PROTECTED = {
    "order_assistant/pricing.py": ("pricing logic: changes what customers pay", "pricing-change-approved"),
    "tests/golden/": ("hand-checked expected prices", "pricing-change-approved"),
    "config/tool_policy.json": ("which tools each agent role may use", "security-approved"),
    ".github/": ("CI checks and code owners", "security-approved"),
    "scripts/": ("the guardrail scripts themselves", "security-approved"),
}


def changed_files(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True, help="base ref, e.g. origin/main")
    args = parser.parse_args()
    labels = set(json.loads(os.environ.get("PR_LABELS") or "[]"))

    files = changed_files(args.base)
    problems = []
    for path in files:
        for prefix, (why, label) in PROTECTED.items():
            if path.startswith(prefix):
                status = "approved" if label in labels else f"needs label '{label}'"
                print(f"protected: {path} ({why}) -> {status}")
                if label not in labels:
                    problems.append(path)

    code_changed = "order_assistant/pricing.py" in files
    expectations_changed = any(f.startswith("tests/golden/") for f in files)
    if code_changed and expectations_changed:
        print("\nWARNING: the pricing code AND its expected prices changed in the same pull request.\n"
              "Tests passing proves nothing here: the reviewer must check the new expected numbers by hand.")

    if problems:
        print(f"\nFAIL: {len(problems)} protected file(s) changed without approval.")
        return 1
    print("OK: no unapproved changes to protected files." if files else "OK: no changed files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
