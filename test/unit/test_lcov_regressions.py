import json
import subprocess
import sys
from pathlib import Path

import pytest

import fastcov


def _write_info(path: Path, body: str, test_name: str = "regression") -> None:
    path.write_text(
        f"TN:{test_name}\nSF:/src/example.c\n{body}end_of_record\n",
        encoding="utf-8",
    )


def _branch_lines(path: Path) -> set[str]:
    return {
        line for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("BRDA:")
    }


def _coverage() -> fastcov.TestCoverage:
    return {"functions": {}, "branches": {}, "lines": {}}


def test_parseInfo_keeps_checksum_and_positive_da_count_through_round_trip(
    tmp_path: Path,
) -> None:
    info = tmp_path / "checksum.info"
    _write_info(info, "DA:10,4,checksum\n")

    report = fastcov.parseInfo(str(info))
    output = tmp_path / "round-trip.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert report["sources"]["/src/example.c"]["regression"]["lines"] == {10: 4}
    assert "DA:10,4,checksum" in output.read_text(encoding="utf-8").splitlines()


def test_parseAndCombine_writes_modern_alias_group_and_legacy_function_once(
    tmp_path: Path,
) -> None:
    modern = tmp_path / "modern.info"
    legacy = tmp_path / "legacy.info"
    _write_info(modern, "FNL:7,10,12\nFNA:7,3,alias-hit\nFNA:7,0,alias-zero\nDA:10,3\n")
    _write_info(legacy, "FN:20,legacy-only\nFNDA:2,legacy-only\nDA:20,2\n")

    report = fastcov.parseAndCombine([str(modern), str(legacy)])
    output = tmp_path / "functions.info"
    fastcov.dumpToLcovInfo(report, str(output))
    lines = output.read_text(encoding="utf-8").splitlines()
    functions = fastcov.parseInfo(str(output))["sources"]["/src/example.c"]["regression"]["functions"]
    fnl_by_start = {int(row.split(",")[1]): row for row in lines if row.startswith("FNL:")}
    fna_by_name = {row.rsplit(",", 1)[1]: row for row in lines if row.startswith("FNA:")}

    assert fnl_by_start == {10: "FNL:0,10,12", 20: "FNL:1,20"}
    assert fna_by_name == {
        "alias-hit": "FNA:0,3,alias-hit",
        "alias-zero": "FNA:0,0,alias-zero",
        "legacy-only": "FNA:1,2,legacy-only",
    }
    assert functions == {
        "alias-hit": {"start_line": 10, "end_line": 12, "execution_count": 3},
        "alias-zero": {"start_line": 10, "end_line": 12, "execution_count": 0},
        "legacy-only": {"start_line": 20, "execution_count": 2},
    }
    assert "FNF:2" in lines
    assert "FNH:2" in lines


@pytest.mark.parametrize(
    ("first_rows", "second_rows", "expected"),
    [
        (
            "BRDA:10,0,0,1\nBRDA:10,0,1,2\n",
            "BRDA:10,0,1,3\nBRDA:10,0,0,4\n",
            {"BRDA:10,0,0,5", "BRDA:10,0,1,5"},
        ),
        (
            "BRDA:10,0,0,1\nBRDA:10,0,1,2\n",
            "BRDA:10,0,1,3\n",
            {"BRDA:10,0,0,1", "BRDA:10,0,1,5"},
        ),
        (
            "BRDA:10,0,²,1\nBRDA:10,0,10,2\nBRDA:10,0,2,0\n",
            "BRDA:10,0,²,3\nBRDA:10,0,10,4\nBRDA:10,0,2,5\n",
            {"BRDA:10,0,2,5", "BRDA:10,0,10,6", "BRDA:10,0,²,4"},
        ),
        (
            "BRDA:10,00,01,1\nBRDA:10,0,1,2\n",
            "BRDA:10,0,1,3\nBRDA:10,00,1,4\n",
            {"BRDA:10,0,1,10"},
        ),
    ],
)
def test_parseAndCombine_merges_branches_by_lcov_identity(
    tmp_path: Path,
    first_rows: str,
    second_rows: str,
    expected: set[str],
) -> None:
    first = tmp_path / "first.info"
    second = tmp_path / "second.info"
    _write_info(first, first_rows)
    _write_info(second, second_rows)

    report = fastcov.parseAndCombine([str(first), str(second)])
    output = tmp_path / "combined.info"
    fastcov.dumpToLcovInfo(report, str(output))

    branch_lines = [
        line for line in output.read_text(encoding="utf-8").splitlines()
        if line.startswith("BRDA:")
    ]
    assert set(branch_lines) == expected
    if "²" in second_rows:
        assert branch_lines == [
            "BRDA:10,0,2,5", "BRDA:10,0,10,6", "BRDA:10,0,²,4",
        ]


@pytest.mark.parametrize(
    ("second_count", "expected"),
    [("-", {"BRDA:10,0,0,-", "BRDA:10,0,1,-"}), ("0", {"BRDA:10,0,0,0", "BRDA:10,0,1,-"})],
)
def test_parseAndCombine_preserves_unexecuted_branch_dashes(
    tmp_path: Path,
    second_count: str,
    expected: set[str],
) -> None:
    first = tmp_path / "first.info"
    second = tmp_path / "second.info"
    _write_info(first, "BRDA:10,0,0,-\nBRDA:10,0,1,-\n")
    _write_info(second, f"BRDA:10,0,0,{second_count}\nBRDA:10,0,1,-\n")

    report = fastcov.parseAndCombine([str(first), str(second)])
    output = tmp_path / "roundtrip.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_lines(output) == expected


def test_parseInfo_sums_repeated_complete_sections(
    tmp_path: Path,
) -> None:
    info = tmp_path / "repeated-sections.info"
    info.write_text(
        "TN:regression\nSF:/src/example.c\nFN:10,12,worker\n"
        "FNDA:2,worker\nBRDA:10,0,0,1\nDA:10,2\nend_of_record\n"
        "TN:regression\nSF:/src/example.c\nFN:10,12,worker\n"
        "FNDA:2,worker\nBRDA:10,0,0,1\nDA:10,2\nend_of_record\n",
        encoding="utf-8",
    )

    report = fastcov.parseInfo(str(info))
    coverage = report["sources"]["/src/example.c"]["regression"]

    assert coverage["lines"] == {10: 4}
    assert coverage["branches"] == {10: [2]}
    assert coverage["functions"]["worker"]["execution_count"] == 4


def test_parseInfo_reads_legacy_comma_function_name_and_end_field(
    tmp_path: Path,
) -> None:
    info = tmp_path / "legacy-function.info"
    _write_info(info, "FN:10,12,worker,with,comma\nFNDA:3,worker,with,comma\n")

    report = fastcov.parseInfo(str(info))
    function = report["sources"]["/src/example.c"]["regression"]["functions"][
        "worker,with,comma"
    ]

    assert {key: function[key] for key in ("start_line", "execution_count")} == {
        "start_line": 10,
        "execution_count": 3,
    }


@pytest.mark.parametrize(
    ("rows", "location"),
    [
        ("FN:10,foo\nFNDA:-1,foo\n", "FNDA:-1,foo"),
        ("FNL:0,10\nFNA:0,-1,foo\n", "FNA:0,-1,foo"),
        ("DA:10,-1\n", "DA:10,-1"),
        ("BRDA:10,0,0,-1\n", "BRDA:10,0,0,-1"),
    ],
)
def test_cli_rejects_negative_lcov_counts_without_writing_output(
    tmp_path: Path, rows: str, location: str
) -> None:
    info = tmp_path / "negative.info"
    _write_info(info, rows)
    output = tmp_path / "combined.info"

    result = subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"),
            "-C", str(info), "-l", "-o", str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    assert str(info) in result.stderr
    assert location in result.stderr
    assert not output.exists()


def test_cli_accepts_negative_token_in_json_strings(tmp_path: Path) -> None:
    coverage = tmp_path / "string-token.json"
    payload = {
        "sources": {
            "/src/-1.c": {
                "function--1": {
                    "functions": {"function--1": {"start_line": 10, "execution_count": 0}},
                    "branches": {},
                    "lines": {"10": 0},
                },
            },
        },
    }
    coverage.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / "combined.info"

    result = subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"),
            "-C", str(coverage), "-l", "-o", str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert output.exists()


@pytest.mark.parametrize(
    ("negative_record", "diagnostic"),
    [
        ({"lines": {"10": -1}}, "line coverage count"),
        ({"functions": {"foo": {"start_line": 10, "execution_count": -1}}, "lines": {}}, "function coverage count"),
        ({"branches": {"10": [-1]}, "lines": {}}, "branch coverage count"),
        ({"lines": {"10": -1.5}}, "line coverage count -1.5"),
    ],
)
def test_cli_rejects_each_negative_json_count_without_writing_output(
    tmp_path: Path, negative_record: dict[str, object], diagnostic: str
) -> None:
    coverage = tmp_path / "negative.json"
    record = {"functions": {}, "branches": {}, "lines": {}}
    record.update(negative_record)
    coverage.write_text(
        json.dumps({"sources": {"/src/example.c": {"regression": record}}}),
        encoding="utf-8",
    )
    output = tmp_path / "combined.info"

    result = subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"),
            "-C", str(coverage), "-l", "-o", str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    assert str(coverage) in result.stderr
    assert diagnostic in result.stderr
    assert not output.exists()


def test_cli_rejects_conflicting_ver_for_same_source_under_distinct_tests(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.info"
    second = tmp_path / "second.info"
    first.write_text(
        "TN:first\nSF:/src/example.c\nVER:one\nDA:10,1\nend_of_record\n",
        encoding="utf-8",
    )
    second.write_text(
        "TN:second\nSF:/src/example.c\nVER:two\nDA:10,1\nend_of_record\n",
        encoding="utf-8",
    )
    output = tmp_path / "combined.info"

    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"), "-C", str(first), str(second), "-l", "-o", str(output)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    assert not output.exists()


def test_distillSource_format_one_keeps_four_edge_group_identities(
    tmp_path: Path,
) -> None:
    source: fastcov.GcovFile = {
        "file_abs": "/src/example.c",
        "functions": [],
        "lines": [{
            "line_number": 3,
            "count": 1,
            "unexecuted_block": False,
            "function_name": "choose",
            "branches": [
                {"count": 0, "fallthrough": True, "throw": False},
                {"count": 1, "fallthrough": False, "throw": False},
                {"count": 0, "fallthrough": True, "throw": False},
                {"count": 0, "fallthrough": False, "throw": False},
            ],
        }, {
            "line_number": 4,
            "count": 0,
            "unexecuted_block": True,
            "function_name": "choose",
            "branches": [],
        }],
    }
    sources = {"/src/example.c": {"": _coverage()}}

    fastcov.distillSource(source, sources, "", True)
    output = tmp_path / "format1.info"
    fastcov.dumpToLcovInfo({"sources": sources}, str(output))

    assert _branch_lines(output) == {
        "BRDA:3,0,0,0", "BRDA:3,0,1,1", "BRDA:3,0,2,0", "BRDA:3,0,3,0",
    }


def test_distillSource_format_two_uses_local_block_ordinals_and_dash(
    tmp_path: Path,
) -> None:
    source: fastcov.GcovFile = {
        "file_abs": "/src/example.c",
        "functions": [],
        "lines": [{
            "line_number": 3,
            "count": 1,
            "unexecuted_block": False,
            "function_name": "choose",
            "branches": [
                {"count": 0, "fallthrough": True, "throw": False, "source_block_id": 2, "destination_block_id": 3},
                {"count": 1, "fallthrough": False, "throw": False, "source_block_id": 2, "destination_block_id": 5},
                {"count": 0, "fallthrough": True, "throw": False, "source_block_id": 3, "destination_block_id": 4},
                {"count": 0, "fallthrough": False, "throw": False, "source_block_id": 3, "destination_block_id": 5},
            ],
        }],
    }
    sources = {"/src/example.c": {"": _coverage()}}

    fastcov.distillSource(source, sources, "", True)
    output = tmp_path / "format2.info"
    fastcov.dumpToLcovInfo({"sources": sources}, str(output))

    assert _branch_lines(output) == {
        "BRDA:3,0,0,0", "BRDA:3,0,1,1", "BRDA:3,1,0,-", "BRDA:3,1,1,-",
    }


def test_distillSource_accumulates_same_line_without_extra_edges(
    tmp_path: Path,
) -> None:
    source: fastcov.GcovFile = {
        "file_abs": "/src/example.c",
        "functions": [],
        "lines": [{
            "line_number": 3,
            "count": 1,
            "unexecuted_block": False,
            "function_name": "choose",
            "branches": [
                {"count": 1, "fallthrough": True, "throw": False},
                {"count": 3, "fallthrough": False, "throw": False},
            ],
        }],
    }
    sources = {"/src/example.c": {"": _coverage()}}

    fastcov.distillSource(source, sources, "", True)
    fastcov.distillSource(source, sources, "", True)
    output = tmp_path / "repeated-capture.info"
    fastcov.dumpToLcovInfo({"sources": sources}, str(output))

    assert _branch_lines(output) == {"BRDA:3,0,0,2", "BRDA:3,0,1,6"}


def _branch_section(path: Path) -> list[str]:
    return [
        line for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith(("BRDA:", "BRF:", "BRH:"))
    ]


def test_parseAndCombine_keeps_unreachable_flags_out_of_branch_totals(
    tmp_path: Path,
) -> None:
    info = tmp_path / "flags.info"
    _write_info(
        info,
        "BRDA:3,0,0,1\nBRDA:3,U0,1,0\nBRDA:3,f0,2,0\n"
        "BRDA:4,eU1,0,-\nBRDA:4,fU2,1,4\n",
    )

    report = fastcov.parseAndCombine([str(info)])
    output = tmp_path / "flags-round.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:3,0,0,1",
        "BRDA:3,U0,1,0",
        "BRDA:3,f0,2,0",
        "BRDA:4,eU1,0,-",
        "BRDA:4,fU2,1,4",
        "BRF:2",
        "BRH:1",
    ]


def test_parseAndCombine_sums_compatible_unreachable_rows(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.info"
    second = tmp_path / "second.info"
    _write_info(first, "BRDA:3,0,0,1\nBRDA:3,U0,1,2\nBRDA:3,f0,2,0\n")
    _write_info(second, "BRDA:3,U0,1,3\nBRDA:3,f0,2,4\n")

    report = fastcov.parseAndCombine([str(first), str(second)])
    output = tmp_path / "flags-sum.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:3,0,0,1",
        "BRDA:3,U0,1,5",
        "BRDA:3,f0,2,4",
        "BRF:2",
        "BRH:2",
    ]


def test_parseInfo_rejects_unreachable_flag_once_the_section_is_assembled(
    tmp_path: Path,
) -> None:
    info = tmp_path / "same-section.info"
    _write_info(info, "BRDA:3,0,1,1\nBRDA:3,U0,1,2\n")

    with pytest.raises(fastcov.CoverageConflictError) as error:
        fastcov.parseInfo(str(info))

    assert "/src/example.c:3" in str(error.value)
    assert "'U0'" in str(error.value)
    assert "'0'" in str(error.value)


@pytest.mark.parametrize(
    ("counted_rows", "excluded_rows"),
    [
        ("BRDA:3,0,0,1\nBRDA:3,0,1,0\n", "BRDA:3,U0,0,0\nBRDA:3,0,1,1\n"),
        ("BRDA:3,e0,1,1\n", "BRDA:3,eU0,1,0\n"),
        ("BRDA:3,f0,1,1\n", "BRDA:3,fU0,1,0\n"),
        ("BRDA:3,0,0,1\nBRDA:3,0,1,0\n", "BRDA:3,U00,0,0\nBRDA:3,00,1,1\n"),
        ("BRDA:3,e0,01,1\n", "BRDA:3,eU00,1,0\n"),
    ],
)
def test_cli_rejects_unreachable_flag_conflict_across_test_names(
    tmp_path: Path,
    counted_rows: str,
    excluded_rows: str,
) -> None:
    counted = tmp_path / "counted.info"
    excluded = tmp_path / "excluded.info"
    counted.write_text(
        f"TN:counted\nSF:/src/example.c\n{counted_rows}end_of_record\n",
        encoding="utf-8",
    )
    excluded.write_text(
        f"TN:excluded\nSF:/src/example.c\n{excluded_rows}end_of_record\n",
        encoding="utf-8",
    )
    output = tmp_path / "combined.info"

    result = subprocess.run(
        [
            sys.executable, "-B", str(Path(__file__).parents[2] / "fastcov.py"),
            "-C", str(counted), str(excluded), "-l", "-o", str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode != 0
    assert not output.exists()


def test_parseInfo_rejects_padded_unreachable_flag_in_one_section(tmp_path: Path) -> None:
    info = tmp_path / "padded-same-section.info"
    _write_info(info, "BRDA:3,0,0,1\nBRDA:3,U00,0,0\n")

    with pytest.raises(fastcov.CoverageConflictError) as error:
        fastcov.parseInfo(str(info))

    message = str(error.value)
    assert "/src/example.c:3" in message
    assert "'U0'" in message
    assert "'0'" in message


def test_parseInfo_coalesces_repeated_padded_rows_in_one_section(tmp_path: Path) -> None:
    info = tmp_path / "padded-repeat.info"
    _write_info(info, "BRDA:10,00,01,1\nBRDA:10,0,1,4\nBRDA:10,e00,02,-\nBRDA:10,e0,2,3\n")

    report = fastcov.parseInfo(str(info))
    output = tmp_path / "padded-repeat-round.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:10,0,1,5",
        "BRDA:10,e0,2,3",
        "BRF:2",
        "BRH:2",
    ]


def test_parseAndCombine_matches_padded_json_metadata_to_lcov(tmp_path: Path) -> None:
    info = tmp_path / "plain.info"
    coverage = tmp_path / "padded.json"
    _write_info(info, "BRDA:10,0,1,2\n")
    coverage.write_text(
        json.dumps({
            "sources": {
                "/src/example.c": {
                    "regression": {
                        "functions": {},
                        "lines": {},
                        "branches": {"10": [4, 0]},
                        "branch_meta": {"10": [["00", "01", True], ["e00", "02", False]]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    report = fastcov.parseAndCombine([str(coverage), str(info)])
    output = tmp_path / "json-lcov.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:10,0,1,6",
        "BRDA:10,e0,2,-",
        "BRF:2",
        "BRH:1",
    ]


def test_parseInfo_dumps_padded_excluded_rows_as_canonical_json(tmp_path: Path) -> None:
    info = tmp_path / "padded-excluded.info"
    output = tmp_path / "padded-excluded.json"
    _write_info(info, "BRDA:3,U00,0,0\nBRDA:3,00,1,1\nDA:3,1\n", test_name="excluded")

    report = fastcov.parseInfo(str(info))
    fastcov.dumpToJson(report, str(output))
    coverage = json.loads(output.read_text(encoding="utf-8"))["sources"]["/src/example.c"]["excluded"]

    assert set(coverage) <= {"functions", "branches", "lines", "branch_meta", "modern_functions"}
    assert coverage["branches"] == {"3": [0, 1]}
    assert coverage["branch_meta"] == {"3": [["U0", "0", True], ["0", "1", True]]}


def test_parseAndCombine_coalesces_duplicate_json_rows_and_keeps_dash(tmp_path: Path) -> None:
    coverage = tmp_path / "duplicate-row.json"
    coverage.write_text(
        json.dumps({
            "sources": {
                "/src/example.c": {
                    "regression": {
                        "functions": {},
                        "lines": {},
                        "branches": {"10": [4, 0, 7, 0, 0, 0, 0]},
                        "branch_meta": {"10": [
                            ["00", "01", True],
                            ["0", "1", False],
                            ["0", "1", True],
                            ["e00", "02", False],
                            ["e0", "2", False],
                            ["f00", "1", False],
                            ["f0", "1", True],
                        ]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    report = fastcov.parseAndCombine([str(coverage)])
    output = tmp_path / "duplicate-row.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:10,0,1,11",
        "BRDA:10,e0,2,-",
        "BRDA:10,f0,1,0",
        "BRF:3",
        "BRH:1",
    ]


def test_parseAndCombine_rejects_padded_json_unreachable_against_positional(
    tmp_path: Path,
) -> None:
    counted = tmp_path / "counted.json"
    excluded = tmp_path / "excluded.json"
    counted.write_text(
        json.dumps({
            "sources": {
                "/src/example.c": {
                    "counted": {"functions": {}, "lines": {}, "branches": {"3": [1, 0]}},
                },
            },
        }),
        encoding="utf-8",
    )
    excluded.write_text(
        json.dumps({
            "sources": {
                "/src/example.c": {
                    "excluded": {
                        "functions": {},
                        "lines": {},
                        "branches": {"3": [0]},
                        "branch_meta": {"3": [["U00", "00", True]]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    with pytest.raises(fastcov.CoverageConflictError) as error:
        fastcov.parseAndCombine([str(counted), str(excluded)])

    message = str(error.value)
    assert "/src/example.c:3" in message
    assert "'U0'" in message
    assert "'0'" in message


def test_parseAndCombine_rescans_padded_exception_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "padded.c"
    coverage = tmp_path / "sidecar.json"
    source.write_text("if (value) return 1; // LCOV_EXCL_EXCEPTION_BR_LINE\n", encoding="utf-8")
    coverage.write_text(
        json.dumps({
            "sources": {
                str(source): {
                    "regression": {
                        "functions": {},
                        "lines": {"1": 1},
                        "branches": {"1": [1, 0]},
                        "branch_exceptions": {"1": [["00", "01"]]},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    report = fastcov.parseAndCombine([str(coverage)])
    fastcov.processExclusionMarkers(report, 1, [], [], ["LCOV_EXCL_LINE"], 1, [], "", 0)
    output = tmp_path / "sidecar.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == ["BRDA:1,0,0,1", "BRF:1", "BRH:1"]


def test_parseAndCombine_keeps_opaque_block_order_and_dash(
    tmp_path: Path,
) -> None:
    info = tmp_path / "opaque.info"
    _write_info(info, "BRDA:8,block-b,0,-\nBRDA:8,block-a,1,2\n")

    report = fastcov.parseAndCombine([str(info)])
    output = tmp_path / "opaque-round.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:8,block-b,0,-",
        "BRDA:8,block-a,1,2",
        "BRF:2",
        "BRH:1",
    ]


def _same_line_source(reversed_rows: bool) -> fastcov.GcovFile:
    choose_a: list[fastcov.GcovBranch] = [
        {"count": 1, "fallthrough": True, "throw": False},
        {"count": 0, "fallthrough": False, "throw": False},
        {"count": 7, "fallthrough": True, "throw": False},
        {"count": 0, "fallthrough": False, "throw": False},
    ]
    choose_b: list[fastcov.GcovBranch] = [
        {"count": 0, "fallthrough": True, "throw": False, "source_block_id": 2, "destination_block_id": 3},
        {"count": 4, "fallthrough": False, "throw": False, "source_block_id": 2, "destination_block_id": 4},
        {"count": 2, "fallthrough": True, "throw": False, "source_block_id": 5, "destination_block_id": 6},
        {"count": 0, "fallthrough": False, "throw": False, "source_block_id": 5, "destination_block_id": 7},
    ]
    rows: list[fastcov.GcovLine] = [
        {"line_number": 1, "count": 1, "unexecuted_block": True, "function_name": "choose_a", "branches": choose_a},
        {"line_number": 1, "count": 4, "unexecuted_block": False, "function_name": "choose_b", "branches": choose_b},
        {"line_number": 4, "count": 1, "unexecuted_block": False, "function_name": "main", "branches": [
            {"count": 3, "fallthrough": True, "throw": False},
            {"count": 0, "fallthrough": False, "throw": False},
        ]},
    ]
    functions: list[fastcov.GcovFunction] = [
        {"name": "choose_a", "start_line": 1, "execution_count": 1},
        {"name": "choose_b", "start_line": 1, "execution_count": 4},
        {"name": "main", "start_line": 3, "execution_count": 1},
    ]
    if reversed_rows:
        rows[:2] = rows[1::-1]
        functions[:2] = functions[1::-1]
    return {"file_abs": "/src/same-line.c", "functions": functions, "lines": rows}


@pytest.mark.parametrize("reversed_rows", [False, True])
def test_distillSource_keeps_disjoint_edges_for_two_functions_on_one_line(
    tmp_path: Path,
    reversed_rows: bool,
) -> None:
    sources: dict[str, dict[str, fastcov.TestCoverage]] = {}
    fastcov.distillSource(_same_line_source(reversed_rows), sources, "", True)
    output = tmp_path / "same-line.info"
    fastcov.dumpToLcovInfo({"sources": sources}, str(output))

    assert _branch_lines(output) == {
        "BRDA:1,0,0,1",
        "BRDA:1,0,1,0",
        "BRDA:1,0,2,7",
        "BRDA:1,0,3,0",
        "BRDA:1,1,0,0",
        "BRDA:1,1,1,4",
        "BRDA:1,2,0,2",
        "BRDA:1,2,1,0",
        "BRDA:4,0,0,3",
        "BRDA:4,0,1,0",
    }


def test_combineReports_merges_reversed_same_line_records(
    tmp_path: Path,
) -> None:
    first: dict[str, dict[str, fastcov.TestCoverage]] = {}
    second: dict[str, dict[str, fastcov.TestCoverage]] = {}
    fastcov.distillSource(_same_line_source(False), first, "", True)
    fastcov.distillSource(_same_line_source(True), second, "", True)
    fastcov.combineReports({"sources": first}, {"sources": second})
    output = tmp_path / "shards.info"
    fastcov.dumpToLcovInfo({"sources": first}, str(output))

    assert _branch_lines(output) == {
        "BRDA:1,0,0,2",
        "BRDA:1,0,1,0",
        "BRDA:1,0,2,14",
        "BRDA:1,0,3,0",
        "BRDA:1,1,0,0",
        "BRDA:1,1,1,8",
        "BRDA:1,2,0,4",
        "BRDA:1,2,1,0",
        "BRDA:4,0,0,6",
        "BRDA:4,0,1,0",
    }


def test_distillSource_keeps_compact_v1_throw_through_json_combine_and_rescan(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "compact.c"
    source_path.write_text("int may_throw(int value) { if (value) throw value; return 3; } // LCOV_EXCL_EXCEPTION_BR_LINE\n", encoding="utf-8")
    captured: fastcov.GcovFile = {
        "file_abs": str(source_path),
        "functions": [{"name": "may_throw", "start_line": 1, "execution_count": 1}],
        "lines": [{
            "line_number": 1,
            "count": 5,
            "unexecuted_block": False,
            "function_name": "may_throw",
            "branches": [
                {"count": 2, "fallthrough": True, "throw": False},
                {"count": 3, "fallthrough": False, "throw": True},
            ],
        }],
    }
    repeated = json.loads(json.dumps(captured))
    repeated["lines"][0]["count"] = 1
    repeated["lines"][0]["branches"][0]["count"] = 4
    repeated["lines"][0]["branches"][1]["count"] = 6
    first: dict[str, dict[str, fastcov.TestCoverage]] = {}
    second: dict[str, dict[str, fastcov.TestCoverage]] = {}
    fastcov.distillSource(captured, first, "", True)
    fastcov.distillSource(repeated, second, "", True)
    first_json = tmp_path / "first.json"
    second_json = tmp_path / "second.json"
    fastcov.dumpToJson({"sources": first}, str(first_json))
    fastcov.dumpToJson({"sources": second}, str(second_json))

    report = fastcov.parseAndCombine([str(first_json), str(second_json)])
    fastcov.processExclusionMarkers(report, 1, [], [], ["LCOV_EXCL_LINE"], 1, [], "", 0)
    output = tmp_path / "compact.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:1,0,0,6",
        "BRF:1",
        "BRH:1",
    ]
    assert "DA:1,6" in output.read_text(encoding="utf-8").splitlines()


def _object_line(function_name: str, left: int, right: int) -> fastcov.GcovFile:
    return {
        "file_abs": "/src/common.h",
        "functions": [{"name": function_name, "start_line": 8, "execution_count": left + right}],
        "lines": [{
            "line_number": 8,
            "count": 1,
            "unexecuted_block": True,
            "function_name": function_name,
            "branches": [
                {"count": left, "fallthrough": True, "throw": False},
                {"count": right, "fallthrough": False, "throw": False},
            ],
        }],
    }


@pytest.mark.parametrize(
    ("version", "partial_grouping", "grouped"),
    [("v1", "sequential", False), ("v1", "nested", True), ("v2", "sequential", True), ("v2", "nested", False)],
)
def test_separate_objects_keep_same_line_function_edges(
    tmp_path: Path,
    version: str,
    partial_grouping: str,
    grouped: bool,
) -> None:
    first = _object_line("first_function", 1, 0)
    second = _object_line("second_function", 0, 1)
    repeated = _object_line("first_function", 3, 4)
    if version == "v2":
        for source, block in ((first, 4), (second, 9), (repeated, 4)):
            source["lines"][0]["branches"][0]["source_block_id"] = block
            source["lines"][0]["branches"][1]["source_block_id"] = block
    reports: list[dict[str, dict[str, fastcov.TestCoverage]]] = []
    for source in ((first, repeated, second) if grouped else (second, first, repeated)):
        sources: dict[str, dict[str, fastcov.TestCoverage]] = {}
        fastcov.distillSource(source, sources, "", True)
        reports.append(sources)
    if partial_grouping == "sequential":
        merged = reports[0]
        for report in reports[1:]:
            fastcov.combineReports({"sources": merged}, {"sources": report})
    else:
        merged = {}
        fastcov.combineReports({"sources": merged}, {"sources": reports[0]})
        partial = reports[1]
        fastcov.combineReports({"sources": partial}, {"sources": reports[2]})
        fastcov.combineReports({"sources": merged}, {"sources": partial})

    output = tmp_path / "objects.info"
    fastcov.dumpToLcovInfo({"sources": merged}, str(output))

    assert _branch_section(output) == [
        "BRDA:8,0,0,4",
        "BRDA:8,0,1,4",
        "BRDA:8,1,0,0",
        "BRDA:8,1,1,1",
        "BRF:4",
        "BRH:3",
    ]
    assert "DA:8,3" in output.read_text(encoding="utf-8").splitlines()


def _captured_line(
    function_name: str,
    line_number: int,
    counts: tuple[int, int],
    unevaluated: bool,
    throws: tuple[bool, bool] = (False, False),
    source_path: str = "/tmp/header.h",
) -> fastcov.GcovFile:
    return {
        "file_abs": source_path,
        "functions": [],
        "lines": [{
            "line_number": line_number,
            "count": 0 if unevaluated else 1,
            "unexecuted_block": unevaluated,
            "function_name": function_name,
            "branches": [
                {"count": counts[0], "fallthrough": True, "throw": throws[0]},
                {"count": counts[1], "fallthrough": False, "throw": throws[1]},
            ],
        }],
    }


def _combine_captures(*sources: fastcov.GcovFile) -> fastcov.FastcovReport:
    report: fastcov.FastcovReport = {"sources": {}}
    for source in sources:
        captured: dict[str, dict[str, fastcov.TestCoverage]] = {}
        fastcov.distillSource(source, captured, "", True)
        fastcov.combineReports(report, {"sources": captured})
    return report


def test_same_owner_dash_then_count_stays_two_edges(tmp_path: Path) -> None:
    report = _combine_captures(
        _captured_line("foo", 8, (0, 0), True),
        _captured_line("foo", 8, (1, 0), False),
    )
    output = tmp_path / "same-owner.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:8,0,0,1",
        "BRDA:8,0,1,0",
        "BRF:2",
        "BRH:1",
    ]


def test_copied_disjoint_line_keeps_native_dash_ids(tmp_path: Path) -> None:
    report = _combine_captures(
        _captured_line("foo", 8, (1, 0), False),
        _captured_line("bar", 9, (0, 0), True),
    )
    output = tmp_path / "disjoint.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:8,0,0,1",
        "BRDA:8,0,1,0",
        "BRDA:9,0,0,-",
        "BRDA:9,0,1,-",
        "BRF:4",
        "BRH:1",
    ]


def test_copied_exception_line_keeps_a_native_throw_token(tmp_path: Path) -> None:
    source = tmp_path / "copied.h"
    source.write_text("int base;\nint overlay; // LCOV_EXCL_EXCEPTION_BR_LINE\n", encoding="utf-8")
    report = _combine_captures(
        _captured_line("base", 1, (1, 0), False, source_path=str(source)),
        _captured_line("overlay", 2, (1, 0), False, (False, True), str(source)),
    )
    fastcov.processExclusionMarkers(report, 1, [], [], ["LCOV_EXCL_LINE"], 1, [], "", 0)
    output = tmp_path / "copied.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:1,0,0,1",
        "BRDA:1,0,1,0",
        "BRDA:2,0,0,1",
        "BRF:3",
        "BRH:2",
    ]


def test_repeat_after_another_owner_keeps_four_edges_and_throw(tmp_path: Path) -> None:
    source = tmp_path / "shared.h"
    source.write_text("int shared; // LCOV_EXCL_EXCEPTION_BR_LINE\n", encoding="utf-8")
    path = str(source)
    report = _combine_captures(
        _captured_line("foo", 1, (1, 0), False, (False, True), path),
        _captured_line("bar", 1, (2, 0), False, source_path=path),
        _captured_line("foo", 1, (4, 0), False, source_path=path),
    )
    fastcov.processExclusionMarkers(report, 1, [], [], ["LCOV_EXCL_LINE"], 1, [], "", 0)
    output = tmp_path / "repeat.info"
    fastcov.dumpToLcovInfo(report, str(output))

    assert _branch_section(output) == [
        "BRDA:1,0,0,2",
        "BRDA:1,0,1,0",
        "BRDA:1,1,0,5",
        "BRF:3",
        "BRH:2",
    ]
