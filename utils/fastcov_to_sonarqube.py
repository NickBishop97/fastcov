#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright 2020-present, Bryan Gillespie

SCRIPT_DESCRIPTION = """
    Author: Bryan Gillespie
    https://github.com/RPGillespie6/fastcov

    A simple utility for converting fastcov JSON format to Sonarqube generic coverage format (https://docs.sonarqube.org/latest/analysis/generic-test/).

    Sample Usage:
        $ ./fastcov_to_sonarqube.py coverage.json -o sonarcube_coverage.xml --pretty
"""

import argparse
import json
import os
import re
import sys
import time
import xml.dom.minidom
import xml.etree.ElementTree as ET
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Dict, List, Optional, Tuple

# LCOV 2.x: U marks an excluded block. e/f without U are edge types, not exclusions.
_EXCLUDED_BLOCK = re.compile(r"^([ef]?)U([0-9]+)$")
_PADDED_TYPED_BLOCK = re.compile(r"^([ef]?)(0[0-9]+)$")
_XML_ILLEGAL = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class CoverageError(Exception):
    pass


def _foreign_path(path: str) -> PurePath:
    windows = PureWindowsPath(path)
    return windows if windows.drive else PurePosixPath(path)


def _relative_to(path: PurePath, root: PurePath) -> Optional[PurePath]:
    try:
        return path.relative_to(root)
    except ValueError:
        return None


class SourceRoot:
    def __init__(self, root: Path, prefixes: List[PurePath]) -> None:
        self.prefixes = sorted(prefixes, key=lambda prefix: len(prefix.parts), reverse=True)
        try:
            self.lexical = Path(os.path.abspath(root))
            self.real = root.resolve(strict=True)
            if not root.is_dir() or (".." in root.parts and self.lexical.resolve(strict=True) != self.real):
                raise CoverageError(f"--root {root}: expected an unambiguous source directory")
        except (OSError, RuntimeError, ValueError) as error:
            raise CoverageError(f"--root {root}: {error}") from error

    def map(self, path: str) -> Tuple[str, Path]:
        native, foreign = Path(path), _foreign_path(path)
        candidate = self.lexical / native
        try:
            for prefix in self.prefixes:
                suffix = _relative_to(foreign, prefix) if type(foreign) is type(prefix) else None
                if suffix is not None:
                    local_suffix = Path(suffix.as_posix())
                    if local_suffix.anchor or ".." in local_suffix.parts:
                        raise CoverageError(f"{path}: --strip-prefix must leave a relative path without '..'")
                    candidate = normalized = self.lexical / local_suffix
                    relative = _relative_to(normalized, self.lexical)
                    break
            else:
                normalized = Path(os.path.normpath(candidate))
                relative = _relative_to(normalized, self.lexical)
                if relative is None:
                    relative = _relative_to(normalized, self.real)
                if not native.is_absolute() and (native.anchor or foreign.drive):
                    relative = None
                elif relative is not None and os.name != "nt" and not native.anchor and "\\" in path:
                    windows = PureWindowsPath(path)
                    if not windows.anchor and not candidate.exists() and not candidate.is_symlink():
                        candidate = self.lexical.joinpath(*windows.parts)
                        normalized = Path(os.path.normpath(candidate))
                        relative = _relative_to(normalized, self.lexical)
            if relative is None:
                raise CoverageError(f"{path}: outside --root {self.lexical}; check --root or --strip-prefix")
            key = relative.as_posix()
            if "\\" in key:
                raise CoverageError(f"{path}: mapped path {key!r} contains a literal backslash; Sonar treats backslashes as separators")
            target = normalized.resolve(strict=True)
            if _relative_to(target, self.real) is None:
                raise CoverageError(f"{path}: resolves outside --root {self.lexical}")
            # A cancelled directory may be absent, but a symlink must not redirect '..'.
            if ".." in candidate.parts:
                try:
                    raw_target = candidate.resolve(strict=True)
                    candidate.stat()
                except FileNotFoundError:
                    raw_target = candidate.resolve(strict=False)
                if raw_target != target:
                    raise CoverageError(f"{path}: ambiguous '..' through a symlink")
        except (OSError, RuntimeError, ValueError) as error:
            raise CoverageError(f"{path}: cannot resolve source {candidate}: {error}") from error
        return key, target


def _line_limit(path: str, target: Path) -> int:
    try:
        if not target.is_file():
            raise CoverageError(f"{path}: source {target} is not a regular file")
        # Count CRLF, CR and LF without assuming the scanner's source encoding.
        with target.open(encoding="latin-1") as source:
            return 1 + sum(chunk.count("\n") for chunk in iter(lambda: source.read(65536), ""))
    except OSError as error:
        raise CoverageError(f"{path}: cannot read source {target}: {error}") from error


def _mapping(value: object, where: str) -> Dict[str, object]:
    if not isinstance(value, dict):
        raise CoverageError(f"{where}: expected a JSON object")
    return value


def _line_number(raw: str, where: str, limit: Optional[int] = None) -> int:
    digits = raw.lstrip("0")
    number = int(digits) if 0 < len(digits) <= 10 and raw.isascii() and raw.isdecimal() else 0
    if not 1 <= number <= 2147483647:
        raise CoverageError(f"{where}: invalid line number {raw!r}, expected decimal 1–2147483647")
    if limit is not None and number > limit:
        raise CoverageError(f"{where}: line {raw} is out of range (source has {limit} lines)")
    return number


BranchKey = Tuple[str, str]


def _branch_key(block: str, branch: str) -> BranchKey:
    flagged = _PADDED_TYPED_BLOCK.fullmatch(block)
    if flagged:
        block = flagged[1] + (flagged[2].lstrip("0") or "0")
    if branch.startswith("0") and branch.isascii() and branch.isdecimal():
        branch = branch.lstrip("0") or "0"
    return block, branch


def _match_branch_meta(test: Dict[str, object], branches: Dict[str, object], where: str) -> Dict[str, List[object]]:
    field = f"{where} branch_meta"
    rows = _mapping(test["branch_meta"], field)
    metadata: Dict[str, List[object]] = {}
    aliases: Dict[str, List[str]] = {}
    if rows.keys() - branches.keys():
        for raw in branches:
            if raw not in rows:
                aliases.setdefault(raw.lstrip("0"), []).append(raw)
    for raw, value in rows.items():
        key = raw
        if raw not in branches:
            number = _line_number(raw, field)
            keys = aliases.get(str(number))
            if not keys or len(keys) != 1 or keys[0] in metadata:
                raise CoverageError(f"{field} line {raw!r}: expected one corresponding branches entry")
            key = keys[0]
        if not isinstance(value, list):
            raise CoverageError(f"{field} line {raw!r}: expected an array of branch identities")
        metadata[key] = value
    return metadata


class FileCoverage:
    def __init__(self, path: str, target: Optional[Path]) -> None:
        self.path = path
        self.limit = _line_limit(path, target) if target else None
        self.lines: Dict[int, bool] = {}
        # None marks a U edge; False is a countable edge with no hit.
        self.branches: Dict[int, Dict[BranchKey, Optional[bool]]] = {}
        self.version: Optional[str] = None
        self.checksums: Dict[int, str] = {}

    def merge(self, tests: Dict[str, object], path: str) -> None:
        for name, value in tests.items():
            where = f"{path} (test {name!r})"
            test = _mapping(value, where)
            if self.limit is not None:
                self._check_source_metadata(test, where)
            line_field, branch_field = f"{where} lines", f"{where} branches"
            for raw, hits in _mapping(test.get("lines"), line_field).items():
                number = _line_number(raw, line_field, self.limit)
                if type(hits) is not int:
                    raise CoverageError(f"{line_field} line {raw!r}: expected an integer hit count")
                if hits > 0:
                    self.lines[number] = True
                else:
                    self.lines.setdefault(number, False)
            branches = _mapping(test.get("branches"), branch_field)
            metadata = _match_branch_meta(test, branches, where) if "branch_meta" in test else None
            for raw, counts in branches.items():
                number = _line_number(raw, branch_field, self.limit)
                self._merge_branches(number, counts, metadata.get(raw) if metadata else None, branch_field)

    def _check_source_metadata(self, test: Dict[str, object], where: str) -> None:
        if "source_version" in test:
            version = test["source_version"]
            if not isinstance(version, str):
                raise CoverageError(f"{where} source_version: expected a string")
            if self.version is not None and self.version != version:
                raise CoverageError(f"{where}: conflicting source_version for {self.path}: {self.version!r} vs {version!r}")
            self.version = version
        field = f"{where} line_checksums"
        for raw, checksum in _mapping(test.get("line_checksums", {}), field).items():
            number = _line_number(raw, field)
            if not isinstance(checksum, str):
                raise CoverageError(f"{field} line {raw!r}: expected a string checksum")
            if self.checksums.setdefault(number, checksum) != checksum:
                raise CoverageError(f"{field} line {raw!r}: conflicting checksum for {self.path}")

    def _merge_branches(self, number: int, counts: object, metadata: Optional[List[object]], where: str) -> None:
        if not isinstance(counts, list):
            raise CoverageError(f"{where} line {number}: expected an array of hit counts")
        if metadata is not None and len(metadata) != len(counts):
            raise CoverageError(f"{where} line {number}: branch_meta length must match the branch counts")
        if not counts:
            return
        edges = self.branches.setdefault(number, {})
        for index, hits in enumerate(counts):
            if type(hits) is not int:
                raise CoverageError(f"{where} line {number}, branch index {index}: expected an integer hit count")
            covered = hits > 0
            state: Optional[bool]
            if metadata is None:
                key, state = (str(index // 2), str(index)), covered
            else:
                row = metadata[index]
                if not isinstance(row, list) or len(row) != 3:
                    raise CoverageError(f"{where} line {number}: branch_meta index {index} must be [block, branch, evaluated]")
                block, branch, evaluated = row
                if not isinstance(block, str) or not isinstance(branch, str) or not isinstance(evaluated, bool):
                    raise CoverageError(f"{where} line {number}: branch_meta index {index} requires two string IDs and a boolean evaluated flag")
                excluded = _EXCLUDED_BLOCK.fullmatch(block)
                key = _branch_key(excluded[1] + excluded[2] if excluded else block, branch)
                state = None if excluded else evaluated and covered
            existing = edges.setdefault(key, state)
            if (existing is None) != (state is None):
                raise CoverageError(f"{where} line {number}: conflicting unreachable (U) flag for branch {key!r}")
            if state:
                edges[key] = True

    def emit(self, root: ET.Element) -> None:
        source = ET.SubElement(root, "file", path=self.path)
        for line, branch_hits in self.branches.items():
            if line not in self.lines and any(hit is not None for hit in branch_hits.values()):
                raise CoverageError(f"{self.path}: line {line} has branches but no line hit count in lines")
        for line, hit in self.lines.items():
            row = ET.SubElement(source, "lineToCover", lineNumber=str(line), covered="true" if hit else "false")
            edges = self.branches.get(line) if self.branches else None
            if edges is not None:
                total = covered = 0
                for edge in edges.values():
                    if edge is not None:
                        total += 1
                        covered += edge
                if total:
                    row.set("branchesToCover", str(total))
                    row.set("coveredBranches", str(covered))


def _report_xml(coverage: object, mapper: Optional[SourceRoot]) -> ET.Element:
    root = ET.Element("coverage", version="1")
    groups: Dict[str, List[Tuple[str, Dict[str, object]]]] = {}
    targets: Dict[str, Path] = {}
    for path, tests in _mapping(_mapping(coverage, "coverage").get("sources"), "sources").items():
        if not path or _XML_ILLEGAL.search(path):
            raise CoverageError(f"sources: invalid XML file path {path!r}")
        key = path
        if mapper is not None:
            key, target = mapper.map(path)
            targets[key] = target
        groups.setdefault(key, []).append((path, _mapping(tests, path)))
    for key, aliases in groups.items():
        file = FileCoverage(key, targets.get(key))
        for path, tests in aliases:
            file.merge(tests, path)
        file.emit(root)
    return root

def _strip_prefix(raw: str) -> PurePath:
    prefix = _foreign_path(raw)
    if not prefix.is_absolute() or ".." in prefix.parts or _XML_ILLEGAL.search(raw):
        raise argparse.ArgumentTypeError(f"expected an absolute directory prefix without '..': {raw!r}")
    return prefix


def parseArgs() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SCRIPT_DESCRIPTION)
    parser.add_argument('fastcov_coverage', help='The fastcov coverage file to convert')
    parser.add_argument('-p', '--pretty', action="store_true", help='Pretty print XML')
    parser.add_argument('-o', '--output', default="sonarqube_coverage.xml", help='Name of the output file')
    parser.add_argument('--root', type=Path, metavar='DIR', help='Sonar analysis project base (sonar.projectBaseDir if set), not a child module of that analysis')
    parser.add_argument('--strip-prefix', action='append', type=_strip_prefix, default=[], metavar='PREFIX',
                        help='Map an old absolute directory prefix to the analysis project base (--root; repeatable)')
    args = parser.parse_args()
    if args.strip_prefix and args.root is None:
        parser.error('--strip-prefix requires --root')
    return args


def _serialize(root: ET.Element, pretty: bool) -> bytes:
    document = ET.tostring(root, encoding="unicode")
    if pretty:
        with xml.dom.minidom.parseString(document) as parsed:
            document = parsed.childNodes[0].toprettyxml()
        # minidom writes literal attribute whitespace, which XML readers would turn into spaces.
        escapes = str.maketrans({"\t": "&#09;", "\n": "&#10;", "\r": "&#13;"})
        document = re.sub(r'(?<= path=")[^"]*(?=")', lambda match: match[0].translate(escapes), document)
    return document.encode("utf-8")


def main() -> int:
    start = time.monotonic()
    args = parseArgs()
    try:
        with open(args.fastcov_coverage, encoding="utf-8") as source:
            coverage = json.load(source)
    except (OSError, ValueError, RecursionError) as error:
        print(f"error: {args.fastcov_coverage}: cannot read UTF-8 JSON: {error}", file=sys.stderr)
        return 1
    try:
        mapper = SourceRoot(args.root, args.strip_prefix) if args.root is not None else None
        root = _report_xml(coverage, mapper)
    except CoverageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    total_processing_time = time.monotonic() - start
    document = _serialize(root, args.pretty)
    try:
        with open(args.output, "wb") as output:
            output.write(document)
    except OSError as error:
        print(f"error: {args.output}: cannot write XML: {error}", file=sys.stderr)
        return 1
    print("Total Processing Time: {:.3f}s".format(total_processing_time))
    try:
        print(f"Results written to: {args.output}")
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "ascii"
        display_path = args.output.encode(encoding, "backslashreplace").decode(encoding)
        print(f"Results written to: {display_path}")
    return 0


if __name__ == '__main__':
    sys.exit(main())