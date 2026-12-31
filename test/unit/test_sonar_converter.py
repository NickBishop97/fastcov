import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Mapping, TypeAlias

import pytest

JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
Sources: TypeAlias = dict[str, dict[str, dict[str, JSONValue]]]

REPO = Path(__file__).parents[2]
SONAR = REPO / "utils" / "fastcov_to_sonarqube.py"


def invoke(
    tmp_path: Path,
    sources: Sources,
    *options: str,
    keep_output: bool = False,
    python_options: tuple[str, ...] = ("-X", "utf8=0"),
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    report = tmp_path / "coverage.json"
    output = tmp_path / "coverage.xml"
    report.write_text(json.dumps({"sources": sources}, ensure_ascii=False), encoding="utf-8")
    if keep_output:
        output.write_text("previous", encoding="utf-8")
    command = [sys.executable, *python_options, "-B", str(SONAR), str(report), "-o", str(output), *options]
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", **(extra_env or {})}
    return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=False, timeout=10)


def record(
    lines: dict[str, int],
    branches: dict[str, list[int]] | None = None,
    meta: Mapping[str, list[tuple[str, ...]]] | None = None,
) -> dict[str, dict[str, JSONValue]]:
    line_values: dict[str, JSONValue] = dict(lines)
    branch_values: dict[str, JSONValue] = {key: list(values) for key, values in (branches or {}).items()}
    value: dict[str, JSONValue] = {"functions": {}, "lines": line_values, "branches": branch_values}
    if meta is not None:
        value["branch_meta"] = {key: [list(row) for row in rows] for key, rows in meta.items()}
    return {"run": value}


def error_case(result: subprocess.CompletedProcess[bytes], name: str, detail: str, output: Path, previous: bool = False) -> None:
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.returncode == 1
    assert name in stderr and detail in stderr
    assert "Traceback" not in stderr
    if previous:
        assert output.read_text(encoding="utf-8") == "previous"
    else:
        assert not output.exists()


@pytest.mark.parametrize("pretty", [False, True])
def test_unicode_json_and_pretty_xml_are_utf8_stable(tmp_path: Path, pretty: bool) -> None:
    source = "src/café & tea.c"
    option = "--pretty" if pretty else ""
    result = invoke(tmp_path / str(pretty), {source: record({"1": 1})}, *(option,) if option else ())
    output = tmp_path / str(pretty) / "coverage.xml"
    assert result.returncode == 0, result.stderr.decode()
    file_node = ET.parse(output).find("./file")
    assert file_node is not None and file_node.attrib == {"path": source}


def test_unicode_output_path_and_ascii_stdout_are_independent(tmp_path: Path) -> None:
    case_dir = tmp_path / "résultat"
    result = invoke(
        case_dir,
        {"src/demo.c": record({"1": 1})},
        python_options=("-X", "utf8=1"),
        extra_env={"PYTHONUTF8": "1", "PYTHONIOENCODING": "ascii"},
    )
    output = case_dir / "coverage.xml"
    assert result.returncode == 0, result.stderr.decode()
    assert output.is_file()
    file_node = ET.parse(output).find("./file")
    assert file_node is not None and file_node.attrib["path"] == "src/demo.c"


@pytest.mark.parametrize("windows", [False, True])
def test_root_and_repeatable_strip_prefix_merge_path_aliases(tmp_path: Path, windows: bool) -> None:
    root = tmp_path / "scanner"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("a\nb\nif (x)\nd\ne\n", encoding="utf-8")
    if windows:
        relative, absolute = "src\\demo.c", str(root / "src/demo.c")
        prefix, old, old_prefix = "c:\\build", "C:\\OLD\\BUILD\\src\\demo.c", "c:\\old\\build"
    else:
        relative, absolute = "src/demo.c", str(root / "src/demo.c")
        prefix, old, old_prefix = "/old/build", "/old/build/src/demo.c", "/old/build"
    sources = {
        relative: record({"1": 1, "3": 1}, {"3": [0, 1]}),
        absolute: record({"3": 1, "5": 1}, {"3": [1, 0]}),
        old: record({"2": 1}),
    }
    result = invoke(tmp_path / ("win" if windows else "posix"), sources, "--root", str(root), "--strip-prefix", prefix, "--strip-prefix", old_prefix)
    output = tmp_path / ("win" if windows else "posix") / "coverage.xml"
    assert result.returncode == 0, result.stderr.decode()
    files = ET.parse(output).findall("./file")
    assert len(files) == 1
    assert files[0].attrib == {"path": "src/demo.c"}
    rows = {node.attrib["lineNumber"]: node.attrib for node in files[0]}
    assert set(rows) == {"1", "2", "3", "5"}
    assert rows["3"]["branchesToCover"] == "2" and rows["3"]["coveredBranches"] == "2"


def test_nested_old_prefix_merges_existing_aliases_to_one_file(tmp_path: Path) -> None:
    root = tmp_path / "module"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("a\nb\nif (x)\nd\n", encoding="utf-8")
    old = root / "old-checkout" / "src/demo.c"
    old.parent.mkdir(parents=True)
    old.write_text("a\nb\nif (x)\nd\n", encoding="utf-8")
    sources = {
        "src/demo.c": record({"1": 1, "3": 1}, {"3": [1, 0]}),
        str(old): record({"2": 1, "3": 1}, {"3": [0, 1]}),
    }
    result = invoke(tmp_path / "nested", sources, "--root", str(root), "--strip-prefix", str(root / "old-checkout"))
    assert result.returncode == 0, result.stderr.decode()
    files = ET.parse(tmp_path / "nested/coverage.xml").findall("./file")
    assert len(files) == 1
    assert files[0].attrib == {"path": "src/demo.c"}
    rows = {node.attrib["lineNumber"]: node.attrib for node in files[0]}
    assert set(rows) == {"1", "2", "3"}
    assert rows["3"]["branchesToCover"] == "2" and rows["3"]["coveredBranches"] == "2"


def test_root_accepts_missing_cancelled_parent_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("line\n", encoding="utf-8")
    case_dir = tmp_path / "cancelled"

    result = invoke(case_dir, {"src/generated/../demo.c": record({"1": 1})}, "--root", str(root))

    assert result.returncode == 0, result.stderr.decode()
    file_node = ET.parse(case_dir / "coverage.xml").find("./file")
    assert file_node is not None and file_node.attrib == {"path": "src/demo.c"}
    row = file_node.find("lineToCover")
    assert row is not None and row.attrib == {"lineNumber": "1", "covered": "true"}


@pytest.mark.skipif(os.name == "nt", reason="directory symlink resolution differs on native Windows")
@pytest.mark.parametrize("alternate_target_exists", [False, True])
def test_root_rejects_symlink_parent_cancelled_path_without_overwriting_report(
    tmp_path: Path, alternate_target_exists: bool
) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("scanner\n", encoding="utf-8")
    alternate = root / "alternate"
    (alternate / "generated").mkdir(parents=True)
    if alternate_target_exists:
        (alternate / "demo.c").write_text("raw target\n", encoding="utf-8")
    (root / "src/generated").symlink_to(alternate / "generated", target_is_directory=True)
    case_dir = tmp_path / ("symlink-present" if alternate_target_exists else "symlink-absent")

    result = invoke(case_dir, {"src/generated/../demo.c": record({"1": 1})}, "--root", str(root), keep_output=True)

    error_case(result, "src/generated/../demo.c", "ambiguous '..'", case_dir / "coverage.xml", previous=True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permits a literal backslash in a filename")
def test_root_rejects_literal_backslash_path_separator_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("target\n", encoding="utf-8")
    (root / "src\\demo.c").write_text("literal\n", encoding="utf-8")
    source = "src\\demo.c"
    result = invoke(tmp_path / "separator", {source: record({"1": 1})}, "--root", str(root), keep_output=True)
    error_case(result, source, "backslash", tmp_path / "separator/coverage.xml", previous=True)


def test_mapped_absent_target_and_prefix_false_match_fail_before_output(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("a\n", encoding="utf-8")
    cases = (("src/missing.c", "missing.c"), ("/old/root-other/src/demo.c", "root-other"))
    for source, detail in cases:
        case_dir = tmp_path / detail
        result = invoke(case_dir, {source: record({"1": 1})}, "--root", str(root), "--strip-prefix", "/old/root", keep_output=True)
        error_case(result, source.split("/")[-1], detail, case_dir / "coverage.xml", previous=True)


@pytest.mark.parametrize("line", ["0", "x", "2147483648"])
def test_unmapped_line_numbers_are_rejected_without_root(tmp_path: Path, line: str) -> None:
    result = invoke(tmp_path / line, {"src/demo.c": record({line: 1})})
    error_case(result, "src/demo.c", line, tmp_path / line / "coverage.xml")


def test_root_rejects_excessive_source_line_and_accepts_newline_boundary(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_bytes(b"a\nb\r\nc\r\n")
    bad = invoke(tmp_path / "bad", {"src/demo.c": record({"5": 1})}, "--root", str(root))
    error_case(bad, "src/demo.c", "5", tmp_path / "bad/coverage.xml")
    good = invoke(tmp_path / "good", {"src/demo.c": record({"4": 1})}, "--root", str(root))
    assert good.returncode == 0, good.stderr.decode()
    row = ET.parse(tmp_path / "good/coverage.xml").find("./file/lineToCover")
    assert row is not None and row.attrib["lineNumber"] == "4"


@pytest.mark.parametrize("field", ["source_version", "line_checksums"])
def test_mapped_alias_metadata_conflicts_fail_before_output(tmp_path: Path, field: str) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src/demo.c").write_text("a\n", encoding="utf-8")
    first = record({"1": 1})["run"]
    second = record({"1": 1})["run"]
    if field == "source_version":
        first[field] = "one"
        second[field] = "two"
    else:
        first[field] = {"1": "aaa"}
        second[field] = {"1": "bbb"}
    sources = {
        "src/demo.c": {"first": first},
        str(root / "src/demo.c"): {"second": second},
    }
    result = invoke(tmp_path / field, sources, "--root", str(root), keep_output=True)
    error_case(result, field, "src/demo.c", tmp_path / field / "coverage.xml", previous=True)


def test_branch_only_requires_companion_line_and_accepts_same_source_hit(tmp_path: Path) -> None:
    branch = {"3": [1, 0]}
    no_line = invoke(tmp_path / "no-line", {"src/demo.c": {"branch": record({}, branch)["run"]}})
    error_case(no_line, "src/demo.c", "line", tmp_path / "no-line/coverage.xml")
    sources = {"src/demo.c": {"branch": record({}, branch)["run"], "line": record({"3": 0})["run"]}}
    result = invoke(tmp_path / "with-line", sources)
    assert result.returncode == 0, result.stderr.decode()
    row = ET.parse(tmp_path / "with-line/coverage.xml").find("./file/lineToCover")
    assert row is not None and row.attrib == {"lineNumber": "3", "covered": "false", "branchesToCover": "2", "coveredBranches": "1"}


@pytest.mark.parametrize(
    "meta",
    [[("0", "0")], [("0", "0", True), ("0", "1", True), ("0", "2", True)], [("0", "0", "yes"), ("0", "1", True)]],
)
def test_malformed_branch_metadata_is_a_diagnostic(tmp_path: Path, meta: list[tuple[str, ...]]) -> None:
    payload = record({"3": 1}, {"3": [1, 0]}, {"3": meta})
    result = invoke(tmp_path / str(len(meta)), {"src/demo.c": payload})
    error_case(result, "branch_meta", "src/demo.c", tmp_path / str(len(meta)) / "coverage.xml")
