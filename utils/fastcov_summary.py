#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright 2020-present, Bryan Gillespie

SCRIPT_DESCRIPTION = """
    Author: Bryan Gillespie
    https://github.com/RPGillespie6/fastcov

    A simple utility for summarizing a fastcov coverage file and returning non-zero rc if coverage thresholds are not met.

    Sample Usage:
        $ ./fastcov_summary.py coverage.json --line-coverage-threshold 70
"""

import sys
import json
import time
import argparse
import re
from collections import defaultdict
from typing import Tuple

# LCOV 2.x: U marks an excluded block. e/f without U are edge types, not exclusions.
_EXCLUDED_BLOCK = re.compile(r"^[ef]?U[0-9]+$")
_PADDED_TYPED_BLOCK = re.compile(r"^([ef]?)(0[0-9]+)$")


def _branchKey(block: str, branch: str) -> Tuple[str, str]:
    if len(block) == 2 and block.startswith("0") and block.isascii() and block.isdecimal():
        block = block.lstrip("0") or "0"
    elif len(block) > 2:
        if block.startswith("0") and block.isascii() and block.isdecimal():
            block = block.lstrip("0") or "0"
        else:
            flagged = _PADDED_TYPED_BLOCK.fullmatch(block)
            if flagged:
                block = flagged.group(1) + (flagged.group(2).lstrip("0") or "0")
    if len(branch) > 1 and branch.startswith("0") and branch.isascii() and branch.isdecimal():
        branch = branch.lstrip("0") or "0"
    return block, branch

# Interesting metrics
START_TIME    = time.monotonic()

# For when things go wrong...
# Start error codes at 3 because 1-2 are special
# See https://stackoverflow.com/a/1535733/2516916
EXIT_CODE  = 0
EXIT_CODES = {
    "function_coverage_threshold": 3,
    "line_coverage_threshold": 4,
    "branch_coverage_threshold": 5,
}

def setExitCode(key):
    global EXIT_CODE
    EXIT_CODE = EXIT_CODES[key]

def stopwatch():
    """Return number of seconds since last time this was called."""
    global START_TIME
    end_time   = time.monotonic()
    delta      = end_time - START_TIME
    START_TIME = end_time
    return delta

def parseArgs():
    parser = argparse.ArgumentParser(description=SCRIPT_DESCRIPTION)
    parser.add_argument('fastcov_coverage', help='The fastcov coverage file to summarize')
    parser.add_argument('-f', '--function-coverage-threshold', type=float, default=0, help='Fail if function coverage falls below this %%')
    parser.add_argument('-l', '--line-coverage-threshold',     type=float, default=0, help='Fail if line coverage falls below this %%')
    parser.add_argument('-b', '--branch-coverage-threshold',   type=float, default=0, help='Fail if branch coverage falls below this %%')
    return parser.parse_args()

def main():
    args = parseArgs()

    with open(args.fastcov_coverage) as f:
        coverage = json.load(f)

    totals = {
        "function": {"percent": 0, "total": 0, "hit": 0},
        "line":     {"percent": 0, "total": 0, "hit": 0},
        "branch":   {"percent": 0, "total": 0, "hit": 0},
    }

    for source in coverage["sources"].values():
        ss = {
            "function": defaultdict(bool),
            "line": defaultdict(bool),
            "branch": defaultdict(bool),
        }

        for test in source.values():
            for name, info in test["functions"].items():
                ss["function"][name] = ss["function"][name] or info["execution_count"] > 0

            for line, hits in test["lines"].items():
                ss["line"][line] = ss["line"][line] or hits > 0

            for line, branches in test["branches"].items():
                metadata = test.get("branch_meta", {}).get(str(line))
                for i, hits in enumerate(branches):
                    if metadata is None:
                        key = (line, str(i // 2), str(i))
                        covered = hits > 0
                    else:
                        block, branch, evaluated = metadata[i]
                        if _EXCLUDED_BLOCK.fullmatch(block):
                            continue
                        key = (line,) + _branchKey(block, branch)
                        covered = evaluated and hits > 0
                    ss["branch"][key] = ss["branch"][key] or covered

        for t in ["function", "line", "branch"]:
            totals[t]["total"] += len(ss[t].keys())
            totals[t]["hit"]   += sum(ss[t].values())

    for t in ["function", "line", "branch"]:
        if totals[t]["total"]:
            totals[t]["percent"] = 100 * totals[t]["hit"] / totals[t]["total"]

    total_processing_time = stopwatch()

    print("Total Processing Time: {:.3f}s".format(total_processing_time))
    print()
    print("Coverage Rates")
    print("==============")
    for t in ["function", "line", "branch"]:
        if totals[t]["total"]:
            print("{}: {:.1f}% ({} of {})".format(t, totals[t]["percent"], totals[t]["hit"], totals[t]["total"]))
        else:
            print("{}: {:.1f}% (not measured)".format(t, totals[t]["percent"]))
    print()

    for t in ["function", "line", "branch"]:
        arg_key = t + "_coverage_threshold"
        threshold = getattr(args, arg_key)
        if totals[t]["percent"] < threshold:
            print("{} coverage threshold failed ({:.1f}% < {:.1f}%)".format(t, totals[t]["percent"], threshold))
            setExitCode(arg_key)
        elif threshold > 0:
            print("{} coverage threshold passed ({}%)".format(t, threshold))

    # If there was an error along the way...
    if EXIT_CODE:
        sys.exit(EXIT_CODE)

if __name__ == '__main__':
    main()