#!/usr/bin/env python3
"""
    Author: Bryan Gillespie

    Make sure fastcov internal utils are working as expected
"""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from io import StringIO
from pathlib import Path

import pytest
import fastcov

def test_tupleToDotted():
    actual_to_expected = {
        (1,0): "1.0",
        (0,7,8): "0.7.8",
        (1,2,3,4,5): "1.2.3.4.5",
    }

    for actual, expected in actual_to_expected.items():
        assert fastcov.tupleToDotted(actual) == expected

    with pytest.raises(TypeError):
        fastcov.tupleToDotted(123)

def test_chunk():
    chunk_me = [1,2,3,4,5,6,7,8,9,10]
    expected = [
        [1,2,3,4],
        [5,6,7,8],
        [9,10],
    ]

    assert len(list(fastcov.chunks(chunk_me, 4))) == len(expected)
    for i, chunk in enumerate(fastcov.chunks(chunk_me, 4)):
        assert chunk == expected[i]

def test_addDicts():
    left = {"a": 1}
    right = {"a": 0, "b": 1, "c": 200}

    result = fastcov.addDicts(left, right)
    assert result is left
    assert left == {"a": 1, "b": 1, "c": 200}
    assert right == {"a": 0, "b": 1, "c": 200}

    more = {"a": 0, "b": 1, "c": 200}
    result2 = fastcov.addDicts(left, more)
    assert result2 is left
    assert left == {"a": 1, "b": 2, "c": 400}
    assert more == {"a": 0, "b": 1, "c": 200}

def test_addLists():
    left = [1, 2, 3, 4]
    right = [1, 0, 0, 4]
    assert fastcov.addLists(left, right) is left
    assert left == [2, 2, 3, 8]
    assert right == [1, 0, 0, 4]

    longer = [1, 2, 3, 4]
    shorter = [1, 0]
    assert fastcov.addLists(longer, shorter) is longer
    assert longer == [2, 2, 3, 4]
    assert shorter == [1, 0]

    shorter = [9, 9, 9]
    longer = [1, 2, 3, 4]
    assert fastcov.addLists(shorter, longer) is shorter
    assert shorter == [10, 11, 12, 4]
    assert longer == [1, 2, 3, 4]

def _coverage(lines, branches, functions):
    return {"functions": functions, "branches": branches, "lines": lines}

def test_combineReports_sums_shared_coverage_and_keeps_disjoint_files():
    base = {"sources": {
        "/a.cpp": {"": _coverage(
            {10: 3, 11: 0},
            {10: [1, 0]},
            {"foo": {"start_line": 4, "execution_count": 2}},
        )},
        "/only_base.cpp": {"": _coverage({1: 1}, {}, {})},
    }}
    overlay = {"sources": {
        "/a.cpp": {"": _coverage(
            {10: 1, 12: 8},
            {10: [0, 5, 7]},
            {
                "foo": {"start_line": 99, "execution_count": 4},
                "bar": {"start_line": 20, "execution_count": 1},
            },
        )},
        "/only_overlay.cpp": {"test_b": _coverage({2: 0}, {}, {})},
    }}

    fastcov.combineReports(base, overlay)

    shared = base["sources"]["/a.cpp"][""]
    assert shared["lines"] == {10: 4, 11: 0, 12: 8}
    assert shared["branches"][10] == [1, 5, 7]
    assert shared["functions"]["foo"] == {"start_line": 4, "execution_count": 6}
    assert shared["functions"]["bar"] == {"start_line": 20, "execution_count": 1}
    assert base["sources"]["/only_base.cpp"][""]["lines"] == {1: 1}
    assert base["sources"]["/only_overlay.cpp"]["test_b"]["lines"] == {2: 0}

def test_parseInfo_preserves_branch_counts_order_and_final_duplicate_line_count(
    tmp_path: Path,
) -> None:
    info = tmp_path / "coverage.info"
    info.write_text(
        "TN:parser-regression\n"
        "SF:/src/example.cpp\n"
        "DA:10,3\n"
        "DA:10,7\n"
        "BRDA:10\n"
        "BRDA:10,0,0,4,9\n"
        "BRDA:10,0,1,-\n"
        "end_of_record\n",
        encoding="utf-8",
    )

    report = fastcov.parseInfo(str(info))
    coverage = report["sources"]["/src/example.cpp"]["parser-regression"]

    assert coverage["branches"][10] == [10, 9, 0]
    assert coverage["lines"] == {10: 7}


def test_parseInfo_preserves_order_across_bounded_numeric_batches_and_long_lines(
    tmp_path: Path,
) -> None:
    block_size = 64 * 1024
    prefix = "TN:parser-boundary\nSF:/src/boundary.cpp\nDA:2,3\nBRDA:2,0,0,1\n"
    pad = "ignored:".ljust(block_size - len(prefix) - len("DA:4,") - 1, "x")
    long_row = "ignored:".ljust(block_size, "x") + "DA:999,999\n"
    text = (
        prefix
        + pad
        + "\nDA:4,12\n"
        + long_row
        + "DA:1,4\nDA:2,8\nBRDA:2,0,1,0\nDA:3,5"
    )
    info = tmp_path / "coverage.info"
    info.write_bytes(text.replace("\n", "\r\n").encode("ascii"))

    report = fastcov.parseInfo(str(info))
    coverage = report["sources"]["/src/boundary.cpp"]["parser-boundary"]

    assert list(coverage["lines"].items()) == [(2, 8), (4, 12), (1, 4), (3, 5)]
    assert list(coverage["branches"].items()) == [(2, [1, 0])]


def test_dumpToLcovInfo_preserves_empty_branch_totals_and_record_order(tmp_path: Path) -> None:
    report: fastcov.FastcovReport = {"sources": {
        "/src/a.cpp": {
            "z-test": {"functions": {}, "branches": {}, "lines": {}},
            "a-test": {
                "functions": {
                    "zeta": {"start_line": 10, "execution_count": 1},
                    "alpha": {"start_line": 10, "execution_count": 1},
                },
                "branches": {12: []},
                "lines": {10: 1},
            },
        },
    }}
    output = tmp_path / "coverage.info"

    fastcov.dumpToLcovInfo(report, str(output))

    assert output.read_text(encoding="utf-8") == (
        "TN:a-test\n"
        "SF:/src/a.cpp\n"
        "FN:10,alpha\n"
        "FN:10,zeta\n"
        "FNDA:1,alpha\n"
        "FNDA:1,zeta\n"
        "FNF:2\n"
        "FNH:2\n"
        "BRF:0\n"
        "BRH:0\n"
        "DA:10,1\n"
        "LF:1\n"
        "LH:1\n"
        "end_of_record\n"
        "TN:z-test\n"
        "SF:/src/a.cpp\n"
        "FNF:0\n"
        "FNH:0\n"
        "LF:0\n"
        "LH:0\n"
        "end_of_record\n"
    )


def test_dumpToJson_preserves_stdlib_bytes_for_legacy_and_bounded_records(
    tmp_path: Path,
) -> None:
    source = "/src/é\\n.cpp"
    input_payload = {"sources": {
        source: {
            'ordinary "test\\n': {
                "lines": {"7": 2},
                "functions": {"z\\\\fn\\\"": {"start_line": 7, "execution_count": 2}},
                "branches": {"3": [1, 0]},
            },
            "legacy": {"functions": {"old": None}, "branches": {}, "lines": {}},
            "legacy-branches": {
                "functions": {},
                "branches": {"5": None, "6": 2},
                "lines": {},
            },
            "oversized": {
                "functions": {},
                "branches": {"1": list(range(8_193))},
                "lines": {},
            },
            "oversized-normal": {
                "functions": {
                    f"fn_{index:04d}": {
                        "execution_count": index % 7,
                        "start_line": index + 1,
                    }
                    for index in reversed(range(3_000))
                },
                "branches": {
                    str(index + 1): [index % 5, 0, (index + 1) % 5]
                    for index in reversed(range(3_000))
                },
                "lines": {
                    str(index + 1): index % 3
                    for index in reversed(range(3_000))
                },
            },
        },
        "/src/following.cpp": {
            "after\\\"test": {
                "lines": {"99": 0},
                "functions": {},
                "branches": {},
            },
        },
    }}
    input_json = tmp_path / "input.json"
    input_json.write_text(json.dumps(input_payload), encoding="utf-8")

    combined = fastcov.parseAndCombine([str(input_json)])
    output = tmp_path / "output.json"
    fastcov.dumpToJson(combined, str(output))

    assert output.read_bytes() == json.dumps(input_payload).encode()


def test_dumpToJson_bounds_large_record_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    class BoundedStringIO(StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.write_count = 0

        def write(self, text: str) -> int:
            assert len(text) <= 131_072
            self.write_count += 1
            return super().write(text)

    sink = BoundedStringIO()
    monkeypatch.setattr(
        fastcov,
        "open",
        lambda *args, **kwargs: nullcontext(sink),
        raising=False,
    )
    line_count = 20_000
    branch_count = 12_500
    report: fastcov.FastcovReport = {"sources": {
        "/src/bounded.cpp": {"bounded-test": {
            "functions": {
                f"function_{index:04d}_with_a_distinct_name_that_is_long_enough_{index:04d}": (
                    {
                        "start_line": index + 1,
                        "execution_count": index % 7,
                    }
                    if index % 2
                    else {
                        "execution_count": index % 7,
                        "start_line": index + 1,
                    }
                )
                for index in reversed(range(1_500))
            },
            "branches": {
                index + 1: [index % 5, 0, (index + 1) % 5]
                for index in reversed(range(branch_count))
            },
            "lines": {
                index + 1: index % 3
                for index in reversed(range(line_count))
            },
        }},
    }}

    fastcov.dumpToJson(report, "bounded.json")

    expected = json.dumps(report)
    assert len(expected) > 131_072
    assert sink.getvalue() == expected
    assert sink.write_count <= 100


def test_dumpToLcovInfo_preserves_large_record_order_and_tails(tmp_path: Path) -> None:
    count = 2_101
    functions = {}
    branches = {}
    lines = {}
    for index in reversed(range(count)):
        line = index + 1
        name = f"function_{index:04d}_with_a_long_name"
        functions[name] = {"start_line": line, "execution_count": index % 5}
        branches[line] = [index % 5, 0, (index + 1) % 5, 0]
        lines[line] = index % 3

    report: fastcov.FastcovReport = {"sources": {
        "/src/large.cpp": {"large-test": {
            "functions": functions,
            "branches": branches,
            "lines": lines,
        }},
    }}
    output = tmp_path / "large-coverage.info"

    fastcov.dumpToLcovInfo(report, str(output))

    expected = ["TN:large-test\n", "SF:/src/large.cpp\n"]
    expected.extend(
        f"FN:{index + 1},function_{index:04d}_with_a_long_name\n"
        for index in range(count)
    )
    expected.extend(
        f"FNDA:{index % 5},function_{index:04d}_with_a_long_name\n"
        for hit_count in range(5)
        for index in range(count)
        if index % 5 == hit_count
    )
    expected.extend([f"FNF:{count}\n", f"FNH:{count - 421}\n"])
    expected.extend(
        f"BRDA:{index + 1},{branch // 2},{branch},{count}\n"
        for index in range(count)
        for branch, count in enumerate([index % 5, 0, (index + 1) % 5, 0])
    )
    expected.extend(["BRF:8404\n", "BRH:3361\n"])
    expected.extend(f"DA:{index + 1},{index % 3}\n" for index in range(count))
    expected.extend([f"LF:{count}\n", "LH:1400\n", "end_of_record\n"])

    assert output.read_text(encoding="utf-8") == "".join(expected)


@pytest.mark.parametrize("function_count, line_count, branch_count", [
    (510, 30000, 0),
    (0, 1019, 0),
    (0, 0, 1023),
])
def test_dumpToLcovInfo_bounds_stream_writes(
    function_count: int,
    line_count: int,
    branch_count: int,
    monkeypatch,
) -> None:
    class BoundedStringIO(StringIO):
        def write(self, text: str) -> int:
            assert text.count("\n") <= fastcov.LCOV_RECORD_BATCH_SIZE
            return super().write(text)

    sink = BoundedStringIO()
    monkeypatch.setattr(
        fastcov,
        "open",
        lambda *args, **kwargs: nullcontext(sink),
        raising=False,
    )
    report: fastcov.FastcovReport = {"sources": {"/src/bounded.cpp": {"bounded-test": {
        "functions": {
            f"fn_{index}": {"start_line": index + 1, "execution_count": 1}
            for index in range(function_count)
        },
        "branches": {1: [1] * branch_count} if branch_count else {},
        "lines": {
            index + 1: 1
            for index in range(line_count)
        },
    }}}}

    fastcov.dumpToLcovInfo(report, "bounded.info")

    assert "end_of_record\n" in sink.getvalue()


def test_processGcdas_sums_coverage_flushed_in_partials(tmp_path, monkeypatch):
    monkeypatch.setattr(fastcov, "PARTIAL_REPORT_ENTRY_BUDGET", 1)
    fastcov.EXIT_CODE = 0
    fastcov.GCOVS_TOTAL = 0
    fastcov.GCOVS_SKIPPED = 0

    gcov = tmp_path / "gcov"
    gcov.write_text(
        "import json, os, sys\n"
        "paths = [a for a in sys.argv[1:] if not a.startswith('-')]\n"
        "for path in paths:\n"
        "    source = os.path.basename(path).split('.')[0].split('_')[0] + '.cpp'\n"
        "    print(json.dumps({\n"
        "        'current_working_directory': '/src',\n"
        "        'files': [{\n"
        "            'file': source,\n"
        "            'functions': [{'name': 'foo', 'start_line': 1, 'execution_count': 1}],\n"
        "            'lines': [\n"
        "                {'line_number': 1, 'count': 1, 'branches': [], 'function_name': 'foo'},\n"
        "                {'line_number': 2, 'count': 0, 'branches': [\n"
        "                    {'count': 1, 'fallthrough': True, 'throw': False},\n"
        "                    {'count': 0, 'fallthrough': False, 'throw': False},\n"
        "                ], 'function_name': 'foo'},\n"
        "            ],\n"
        "        }],\n"
        "    }), flush=True)\n"
    )
    os.chmod(gcov, 0o755)

    coverage_files = []
    for name in ("a_1.gcda", "a_2.gcda", "b_1.gcda", "b_2.gcda"):
        path = tmp_path / name
        path.write_text("")
        coverage_files.append(str(path))

    args = type("Args", (), {})()
    wrapper = tmp_path / "gcov.sh"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {gcov} \"$@\"\n")
    os.chmod(wrapper, 0o755)
    args.gcov = str(wrapper)
    args.branchcoverage = False
    args.xbranchcoverage = False
    args.cdirectory = ""
    args.gcno_dir = ""
    args.directory = str(tmp_path)
    args.test_name = ""
    args.use_gcno = False
    args.jobs = 4
    args.minimum_chunk = 1

    report = fastcov.processGcdas(args, coverage_files, {
        "sources": set(), "include": [], "exclude": [], "exclude_glob": [],
    })

    assert fastcov.GCOVS_TOTAL == 4
    assert fastcov.GCOVS_SKIPPED == 0
    assert fastcov.EXIT_CODE == 0
    assert set(report["sources"]) == {"/src/a.cpp", "/src/b.cpp"}
    for source in report["sources"].values():
        data = source[""]
        assert data["lines"] == {1: 2, 2: 0}
        assert data["branches"][2] == [2, 0]
        assert data["functions"]["foo"] == {"start_line": 1, "execution_count": 2}

def test_scan_exclusion_markers_applies_to_every_test_name(tmp_path: Path) -> None:
    source = tmp_path / "covered.cpp"
    source.write_text(
        "int before() { return 1; }\n"
        "// LCOV_EXCL_START\n"
        "int excluded() { return 2; }\n"
        "// LCOV_EXCL_STOP\n"
        "int after() { return 3; }\n",
        encoding="utf-8",
    )
    input_report = tmp_path / "input.json"
    input_report.write_text(json.dumps({
        "sources": {
            str(source): {
                "first test": {
                    "functions": {
                        "before": {"start_line": 1, "execution_count": 1},
                        "excluded": {"start_line": 3, "execution_count": 1},
                        "stop": {"start_line": 4, "execution_count": 1},
                        "after": {"start_line": 5, "execution_count": 1},
                    },
                    "branches": {2: [1, 0], 3: [2, 0], 4: [3, 0], 5: [4, 0]},
                    "lines": {1: 1, 2: 1, 3: 1, 4: 1, 5: 1},
                },
                "second test": {
                    "functions": {
                        "before": {"start_line": 1, "execution_count": 2},
                        "excluded": {"start_line": 3, "execution_count": 2},
                        "stop": {"start_line": 4, "execution_count": 2},
                        "after": {"start_line": 5, "execution_count": 2},
                    },
                    "branches": {2: [4, 0], 3: [5, 0], 4: [6, 0], 5: [7, 0]},
                    "lines": {1: 2, 2: 2, 3: 2, 4: 2, 5: 2},
                },
            },
        },
    }), encoding="utf-8")
    output_report = tmp_path / "output.json"
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).parents[2] / "fastcov.py"),
            "-C",
            str(input_report),
            "--scan-exclusion-markers",
            "-j",
            "1",
            "-o",
            str(output_report),
        ],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )

    result = json.loads(output_report.read_text(encoding="utf-8"))
    expected = {
        "first test": {
            "functions": {"before": {"start_line": 1, "execution_count": 1}, "stop": {"start_line": 4, "execution_count": 1}, "after": {"start_line": 5, "execution_count": 1}},
            "branches": {"5": [4, 0]},
            "lines": {"1": 1, "5": 1},
        },
        "second test": {
            "functions": {"before": {"start_line": 1, "execution_count": 2}, "stop": {"start_line": 4, "execution_count": 2}, "after": {"start_line": 5, "execution_count": 2}},
            "branches": {"5": [7, 0]},
            "lines": {"1": 2, "5": 2},
        },
    }
    assert result["sources"][str(source)] == expected


def test_exclProcessSource_respects_custom_marker_types(tmp_path: Path) -> None:
    source = tmp_path / "markers.cpp"
    source.write_text(
        "int local_skip(); // LOCAL_SKIP\n"
        "int default_marker(); // LCOV_EXCL_LINE\n"
        "int unknown_marker(); // LCOV_EXCL_UNKNOWN\n"
        "int branch_only(); // LCOV_EXCL_BR_LINE\n",
        encoding="utf-8",
    )
    coverage: fastcov.TestCoverage = {
        "functions": {
            "local_skip": {"start_line": 1, "execution_count": 1},
            "default_marker": {"start_line": 2, "execution_count": 2},
            "unknown_marker": {"start_line": 3, "execution_count": 3},
            "branch_only": {"start_line": 4, "execution_count": 4},
        },
        "branches": {1: [1, 0], 2: [2, 0], 3: [3, 0], 4: [4, 0]},
        "lines": {1: 1, 2: 2, 3: 3, 4: 4},
    }
    sources: dict[str, dict[str, fastcov.TestCoverage]] = {
        str(source): {"custom test": coverage}
    }

    assert fastcov.exclProcessSource(
        sources, str(source), [], [], ["LOCAL_SKIP"], [], "", 0
    )

    assert coverage["lines"] == {2: 2, 3: 3, 4: 4}
    assert coverage["branches"] == {2: [2, 0], 3: [3, 0]}
    assert coverage["functions"] == {
        "default_marker": {"start_line": 2, "execution_count": 2},
        "unknown_marker": {"start_line": 3, "execution_count": 3},
        "branch_only": {"start_line": 4, "execution_count": 4},
    }


def test_processGcdas_keeps_the_partial_that_never_reaches_the_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(fastcov, "PARTIAL_REPORT_ENTRY_BUDGET", 1_000_000)
    fastcov.EXIT_CODE = 0
    fastcov.GCOVS_TOTAL = 0
    fastcov.GCOVS_SKIPPED = 0

    gcov = tmp_path / "gcov"
    gcov.write_text(
        "import json, os, sys\n"
        "paths = [a for a in sys.argv[1:] if not a.startswith('-')]\n"
        "for path in paths:\n"
        "    source = os.path.basename(path).split('.')[0].split('_')[0] + '.cpp'\n"
        "    print(json.dumps({\n"
        "        'current_working_directory': '/src',\n"
        "        'files': [{\n"
        "            'file': source,\n"
        "            'functions': [{'name': 'foo', 'start_line': 1, 'execution_count': 3}],\n"
        "            'lines': [\n"
        "                {'line_number': 1, 'count': 3, 'branches': [], 'function_name': 'foo'},\n"
        "            ],\n"
        "        }],\n"
        "    }), flush=True)\n"
    )
    os.chmod(gcov, 0o755)

    coverage_files = []
    for name in ("a_1.gcda", "b_1.gcda"):
        path = tmp_path / name
        path.write_text("")
        coverage_files.append(str(path))

    wrapper = tmp_path / "gcov.sh"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {gcov} \"$@\"\n")
    os.chmod(wrapper, 0o755)

    args = type("Args", (), {})()
    args.gcov = str(wrapper)
    args.branchcoverage = False
    args.xbranchcoverage = False
    args.cdirectory = ""
    args.gcno_dir = ""
    args.directory = str(tmp_path)
    args.test_name = "suite"
    args.use_gcno = False
    args.jobs = 2
    args.minimum_chunk = 1

    report = fastcov.processGcdas(args, coverage_files, {
        "sources": set(), "include": [], "exclude": [], "exclude_glob": [],
    })

    assert set(report["sources"]) == {"/src/a.cpp", "/src/b.cpp"}
    for source in report["sources"].values():
        data = source["suite"]
        assert data["lines"] == {1: 3}
        assert data["functions"]["foo"]["execution_count"] == 3


def test_cli_keeps_valid_gcov_records_after_malformed_stdout(tmp_path: Path) -> None:
    gcov = tmp_path / "gcov"
    gcov.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"-v\" ]; then\n"
        "    printf '%s\\n' 'gcov (GCC) 12.2.0'\n"
        "    exit 0\n"
        "fi\n"
        "printf '%s\\n' \\\n"
        "  '{\"current_working_directory\":\"/src\",\"files\":[{\"file\":\"example.cpp\",\"functions\":[],\"lines\":[{\"line_number\":10,\"count\":1,\"branches\":[],\"function_name\":null}]}]}' \\\n"
        "  '{malformed' \\\n"
        "  '{\"current_working_directory\":\"/src\",\"files\":[{\"file\":\"example.cpp\",\"functions\":[],\"lines\":[{\"line_number\":20,\"count\":3,\"branches\":[],\"function_name\":null}]}]}'\n",
        encoding="utf-8",
    )
    os.chmod(gcov, 0o755)
    coverage_files = [tmp_path / name for name in ("first.gcda", "broken.gcda", "last.gcda")]
    for path in coverage_files:
        path.write_text("")
    output = tmp_path / "coverage.json"

    result = subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"),
            "-g", str(gcov), "-X", "-j", "1", "-f", *(str(path) for path in coverage_files),
            "-o", str(output),
        ],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=10,
    )

    report = json.loads(output.read_text(encoding="utf-8"))
    assert result.returncode == 7
    assert report["sources"]["/src/example.cpp"][""]["lines"] == {"10": 1, "20": 3}
    assert any(
        str(coverage_files[1]) in line and "(2/3)" in line
        for line in result.stderr.splitlines()
    )
