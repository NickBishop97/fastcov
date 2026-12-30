#!/usr/bin/env python3

import json
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
from pathlib import Path


REPO = Path(__file__).parents[2]
FASTCOV = REPO / "fastcov.py"
SUMMARY = REPO / "utils" / "fastcov_summary.py"
SONAR = REPO / "utils" / "fastcov_to_sonarqube.py"


def write_lcov(path: Path, test_name: str, branch_index: int, taken: int) -> None:
    path.write_text(
        f"TN:{test_name}\n"
        "SF:/src/example.cpp\n"
        "DA:10,1\n"
        f"BRDA:10,0,{branch_index},{taken}\n"
        "LF:1\n"
        "LH:1\n"
        "BRF:1\n"
        f"BRH:{int(taken > 0)}\n"
        "end_of_record\n",
        encoding="utf-8",
    )

def make_producer_json(tmp_path: Path) -> Path:
    first = tmp_path / "first.info"
    second = tmp_path / "second.info"
    output = tmp_path / "coverage.json"
    write_lcov(first, "covered", 0, 1)
    write_lcov(second, "uncovered", 1, 0)
    result = subprocess.run(
        [sys.executable, "-B", str(FASTCOV), "-C", str(first), str(second), "-o", str(output)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return output


def run_summary(coverage: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SUMMARY), str(coverage), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_summary_uses_taken_count_for_evaluated_metadata(tmp_path: Path) -> None:
    coverage = make_producer_json(tmp_path)
    summary = run_summary(coverage, "--branch-coverage-threshold", "75")

    assert summary.returncode == 5
    assert "branch: 50.0% (1 of 2)" in summary.stdout


@pytest.mark.parametrize(
    ("metric", "threshold", "expected_rate"),
    [
        ("function", "75", "function: 0.0% (0 of 1)"),
        ("line", "75", "line: 0.0% (0 of 1)"),
        ("branch", "75", "branch: 0.0% (0 of 1)"),
    ],
)
def test_summary_treats_negative_legacy_counters_as_uncovered(
    tmp_path: Path, metric: str, threshold: str, expected_rate: str
) -> None:
    coverage = tmp_path / f"negative-{metric}.json"
    coverage.write_text(
        json.dumps({
            "sources": {
                "/src/example.cpp": {
                    "negative": {
                        "functions": {"foo": {"execution_count": -1}},
                        "lines": {"10": -1},
                        "branches": {"10": [-1]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    summary = run_summary(
        coverage,
        "--function-coverage-threshold", threshold,
        "--line-coverage-threshold", threshold,
        "--branch-coverage-threshold", threshold,
    )

    assert summary.returncode != 0
    assert expected_rate in summary.stdout


def test_sonarqube_uses_taken_count_for_evaluated_metadata(tmp_path: Path) -> None:
    coverage = make_producer_json(tmp_path)
    output = tmp_path / "coverage.xml"
    sonar = subprocess.run(
        [sys.executable, "-B", str(SONAR), str(coverage), "-o", str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert sonar.returncode == 0, sonar.stderr
    line = ET.parse(output).find("./file/lineToCover")
    assert line is not None
    assert line.attrib["branchesToCover"] == "2"
    assert line.attrib["coveredBranches"] == "1"


def test_sonarqube_serializes_negative_legacy_counters_as_uncovered(tmp_path: Path) -> None:
    coverage = tmp_path / "negative.json"
    coverage.write_text(
        json.dumps({
            "sources": {
                "/src/example.cpp": {
                    "negative": {
                        "functions": {"foo": {"execution_count": -1}},
                        "lines": {"10": -1},
                        "branches": {"10": [-1]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )
    output = tmp_path / "negative.xml"

    sonar = subprocess.run(
        [sys.executable, "-B", str(SONAR), str(coverage), "-o", str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert sonar.returncode == 0
    line = ET.parse(output).find("./file/lineToCover")
    assert line is not None
    assert line.attrib["covered"] == "false"
    assert line.attrib["coveredBranches"] == "0"


def write_flagged_lcov(path: Path) -> None:
    path.write_text(
        "TN:audit\n"
        "SF:/src/example.cpp\n"
        "DA:3,1\n"
        "BRDA:3,0,0,1\n"
        "BRDA:3,U0,1,0\n"
        "BRDA:3,f0,2,0\n"
        "end_of_record\n",
        encoding="utf-8",
    )


def make_flagged_json(tmp_path: Path) -> Path:
    info = tmp_path / "flags.info"
    output = tmp_path / "flags.json"
    write_flagged_lcov(info)
    result = subprocess.run(
        [sys.executable, "-B", str(FASTCOV), "-C", str(info), "-o", str(output)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return output


def test_summary_drops_excluded_blocks_and_keeps_typed_edges(tmp_path: Path) -> None:
    coverage = make_flagged_json(tmp_path)
    too_high = run_summary(coverage, "--branch-coverage-threshold", "75")
    native = run_summary(coverage, "--branch-coverage-threshold", "50")

    assert too_high.returncode == 5
    assert "branch: 50.0% (1 of 2)" in too_high.stdout
    assert native.returncode == 0
    assert "branch coverage threshold passed" in native.stdout


def test_sonarqube_drops_excluded_blocks_and_keeps_typed_edges(tmp_path: Path) -> None:
    coverage = make_flagged_json(tmp_path)
    output = tmp_path / "flags.xml"
    sonar = subprocess.run(
        [sys.executable, "-B", str(SONAR), str(coverage), "-o", str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert sonar.returncode == 0, sonar.stderr
    line = ET.parse(output).find("./file/lineToCover")
    assert line is not None
    assert line.attrib["branchesToCover"] == "2"
    assert line.attrib["coveredBranches"] == "1"


def write_direct_coverage(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps({"sources": {"/src/example.cpp": payload}}), encoding="utf-8")


def test_summary_merges_padded_explicit_ids_across_tests(tmp_path: Path) -> None:
    coverage = tmp_path / "padded-summary.json"
    write_direct_coverage(coverage, {
        "counted": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [1, 0]},
            "branch_meta": {"3": [["0", "0", True], ["0", "1", True]]},
        },
        "padded": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [4, 1]},
            "branch_meta": {"3": [["00", "00", True], ["00", "01", True]]},
        },
    })

    summary = run_summary(coverage)

    assert summary.returncode == 0
    assert "branch: 100.0% (2 of 2)" in summary.stdout


def test_summary_matches_positional_row_to_padded_metadata(tmp_path: Path) -> None:
    coverage = tmp_path / "mixed-summary.json"
    write_direct_coverage(coverage, {
        "positional": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [1, 0]},
        },
        "explicit": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [0, 1]},
            "branch_meta": {"3": [["00", "00", True], ["00", "01", True]]},
        },
    })

    summary = run_summary(coverage)

    assert summary.returncode == 0
    assert "branch: 100.0% (2 of 2)" in summary.stdout


def test_summary_keeps_same_row_duplicate_as_one_edge(tmp_path: Path) -> None:
    coverage = tmp_path / "duplicate-summary.json"
    write_direct_coverage(coverage, {
        "duplicate": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [1, 0]},
            "branch_meta": {"3": [["00", "01", True], ["0", "1", True]]},
        },
    })

    summary = run_summary(coverage)

    assert summary.returncode == 0
    assert "branch: 100.0% (1 of 1)" in summary.stdout


def test_sonarqube_merges_padded_explicit_ids(tmp_path: Path) -> None:
    coverage = tmp_path / "padded-sonar.json"
    write_direct_coverage(coverage, {
        "counted": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [1]},
            "branch_meta": {"3": [["0", "0", True]]},
        },
        "padded": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [0]},
            "branch_meta": {"3": [["00", "00", True]]},
        },
    })
    output = tmp_path / "padded-sonar.xml"

    sonar = subprocess.run(
        [sys.executable, "-B", str(SONAR), str(coverage), "-o", str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert sonar.returncode == 0, sonar.stderr
    line = ET.parse(output).find("./file/lineToCover")
    assert line is not None
    assert line.attrib["branchesToCover"] == "1"
    assert line.attrib["coveredBranches"] == "1"


def test_summary_keeps_opaque_and_comma_labels_distinct(tmp_path: Path) -> None:
    coverage = tmp_path / "opaque-summary.json"
    write_direct_coverage(coverage, {
        "opaque": {
            "functions": {},
            "lines": {"3": 1},
            "branches": {"3": [1, 0, 0]},
            "branch_meta": {"3": [["00", "1,0", True], ["0", "1", True], ["block-00", "0", True]]},
        },
    })

    summary = run_summary(coverage)

    assert summary.returncode == 0
    assert "branch: 33.3% (1 of 3)" in summary.stdout


def test_legacy_branch_slots_still_union_by_implied_ids(tmp_path: Path) -> None:
    coverage = tmp_path / "legacy.json"
    coverage.write_text(
        json.dumps({
            "sources": {
                "/src/example.cpp": {
                    "covered": {"functions": {}, "lines": {"10": 1}, "branches": {"10": [1]}},
                    "uncovered": {"functions": {}, "lines": {"10": 0}, "branches": {"10": [0]}},
                },
            },
        }),
        encoding="utf-8",
    )

    summary = run_summary(coverage)
    assert summary.returncode == 0
    assert "branch: 100.0% (1 of 1)" in summary.stdout

    output = tmp_path / "legacy.xml"
    sonar = subprocess.run(
        [sys.executable, "-B", str(SONAR), str(coverage), "-o", str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert sonar.returncode == 0, sonar.stderr
    line = ET.parse(output).find("./file/lineToCover")
    assert line is not None
    assert line.attrib["branchesToCover"] == "1"
    assert line.attrib["coveredBranches"] == "1"
