#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright 2018-present, Bryan Gillespie
"""
    Author: Bryan Gillespie
    https://github.com/RPGillespie6/fastcov

    A massively parallel gcov wrapper for generating intermediate coverage formats fast

    The goal of fastcov is to generate code coverage intermediate formats as fast as possible,
    even for large projects with hundreds of gcda objects. The intermediate formats may then be
    consumed by a report generator such as lcov's genhtml, or a dedicated frontend such as coveralls.

    Sample Usage:
        $ cd build_dir
        $ ./fastcov.py --zerocounters
        $ <run unit tests>
        $ ./fastcov.py --exclude /usr/include test/ --lcov -o report.info
        $ genhtml -o code_coverage report.info
"""

from bisect import bisect_right
import re
import os
import sys
import glob
import json
import time
import fnmatch
import logging
import argparse
import tempfile
import shutil
import subprocess
import multiprocessing
from pathlib import Path
from collections.abc import Iterable
from itertools import islice
from typing import Dict, List, Set, Tuple, TypedDict, Optional, cast, Any, Final, TextIO, TypeVar, Literal

# ==================== Type Definitions ====================

class GcovBranch(TypedDict):
    """Branch data from gcov JSON output."""
    count: int
    fallthrough: bool
    throw: bool


class GcovLine(TypedDict):
    """Line data from gcov JSON output."""
    line_number: int
    count: int
    branches: List[GcovBranch]
    function_name: Optional[str]


class GcovFunction(TypedDict):
    """Function data from gcov JSON output."""
    name: str
    start_line: int
    execution_count: int


class GcovFile(TypedDict, total=False):
    """File data from gcov JSON output - file_abs added by fastcov."""
    file: str
    functions: List[GcovFunction]
    lines: List[GcovLine]
    file_abs: str  # Added by fastcov during processing


class GcovJsonOutput(TypedDict):
    """Complete gcov JSON output structure."""
    files: List[GcovFile]
    current_working_directory: str
    gcov_version: str


class FunctionData(TypedDict):
    """Function coverage data in fastcov internal format."""
    start_line: int
    execution_count: int


class TestCoverage(TypedDict):
    """Test coverage data for a single source file and test name."""
    functions: Dict[str, FunctionData]
    branches: Dict[int, List[int]]
    lines: Dict[int, int]


class FastcovReport(TypedDict):
    """Fastcov internal report format."""
    sources: Dict[str, Dict[str, TestCoverage]]


class GcovFilterOptions(TypedDict):
    """Filtering options for gcov processing."""
    sources: Set[str]
    include: List[str]
    exclude: List[str]
    exclude_glob: List[str]


# ==================== Globals ====================

FASTCOV_VERSION: Tuple[int, int] = (1, 18)
MINIMUM_PYTHON: Tuple[int, int] = (3, 8)
MINIMUM_GCOV: Tuple[int, int, int] = (9, 0, 0)

# Interesting metrics
START_TIME: float = time.monotonic()
GCOVS_TOTAL: int = 0
GCOVS_SKIPPED: int = 0

# A worker flushes its partial report after this many new coverage entries so the
# parent can merge it while gcov is still running. A few hundred thousand dict
# entries is on the order of 64MB, which is the copy we no longer want to keep.
PARTIAL_REPORT_ENTRY_BUDGET: Final = 300_000
LCOV_RECORD_BATCH_SIZE: Final = 1_024
JSON_RECORD_ENTRY_BUDGET: Final = 8_192
JSON_FAST_FUNCTION_NAME_CHARS: Final = 64 << 10
JSON_FAST_INT_BITS: Final = 64

# Gcov Coverage File Extensions
GCOV_GCNO_EXT: str = ".gcno"  # gcno = "[gc]ov [no]te"
GCOV_GCDA_EXT: str = ".gcda"  # gcda = "[gc]ov [da]ta"

# For when things go wrong...
EXIT_CODE: int = 0
EXIT_CODES: Dict[str, int] = {
    "gcov_version": 3,
    "python_version": 4,
    "unsupported_coverage_format": 5,
    "excl_not_found": 6,
    "bad_chunk_file": 7,
    "missing_json_key": 8,
    "no_coverage_files": 9,
}

# Disable all logging in case developers are using this as a module
logging.disable(level=logging.CRITICAL)


class FastcovFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.levelname = record.levelname.lower()
        log_message = super().format(record)
        return f"[{stopwatch():.3f}s] {log_message}"


class DiffParseError(Exception):
    """Custom exception for errors while parsing diff files."""
    pass


class DiffParser:
    """Parser for unified diff files to support --diff-filter option."""

    def _refinePaths(self, diff_metadata: Dict[str, Set[int]], diff_base_dir: str) -> None:
        diff_metadata.pop('/dev/null', None)
        diff_metadata.pop('', None)
        for key, value in list(diff_metadata.items()):
            diff_metadata.pop(key)
            # sources without added lines will be excluded
            if value:
                newpath = os.path.join(diff_base_dir, key) if diff_base_dir else os.path.abspath(key)
                diff_metadata[newpath] = value

    def _parseTargetFile(self, line_with_target_file: str) -> str:
        # f.e. '+++ b/README.md1' or '+++ b/README.md1   timestamp'
        target_source = line_with_target_file[4:].partition('\t')[0].strip()
        target_source = target_source[2:] if target_source.startswith('b/') else target_source
        return target_source

    def _parseHunkBoundaries(self, line_with_hunk_boundaries: str, line_index: int) -> Tuple[int, int, int, int]:
        # f.e. '@@ -121,4 +122,4 @@ ...'
        lines_info = line_with_hunk_boundaries[3:].partition("@@")[0].strip().split(' ')
        if len(lines_info) != 2:
            raise DiffParseError(f"Found invalid hunk. Line #{line_index}. {line_with_hunk_boundaries}")

        # Target lines info
        target_lines_info = lines_info[1].strip('+').partition(',')
        target_line_current = int(target_lines_info[0])
        target_lines_count = int(target_lines_info[2]) if target_lines_info[2] else 1

        # Source lines info
        source_lines_info = lines_info[0].strip('-').partition(',')
        source_line_current = int(source_lines_info[0])
        source_lines_count = int(source_lines_info[2]) if source_lines_info[2] else 1

        return target_line_current, target_lines_count, source_line_current, source_lines_count

    def parseDiffFile(
        self,
        diff_file: str,
        diff_base_dir: str,
        fallback_encodings: Optional[List[str]] = None
    ) -> Dict[str, Set[int]]:
        if fallback_encodings is None:
            fallback_encodings = []

        diff_metadata: Dict[str, Set[int]] = {}
        target_source: Optional[str] = None
        target_hunk: Set[int] = set()
        target_line_current: int = 0
        target_line_end: int = 0
        source_line_current: int = 0
        source_line_end: int = 0
        found_hunk: bool = False

        for i, line in enumerate(getSourceLines(diff_file, fallback_encodings), 1):
            line = line.rstrip()

            if not found_hunk:
                if line.startswith('+++ '):
                    target_source = self._parseTargetFile(line)
                elif line.startswith('@@ '):
                    (target_line_current, target_lines_count,
                     source_line_current, source_lines_count) = self._parseHunkBoundaries(line, i)
                    target_line_end = target_line_current + target_lines_count
                    source_line_end = source_line_current + source_lines_count
                    target_hunk = set()
                    found_hunk = True
                continue

            if target_line_current > target_line_end or source_line_current > source_line_end:
                raise DiffParseError(f"Hunk longer than expected. Line #{i}. {line}")

            if line.startswith('+'):
                target_hunk.add(target_line_current)
                target_line_current += 1
            elif line.startswith(' ') or line == '':
                target_line_current += 1
                source_line_current += 1
            elif line.startswith('-'):
                source_line_current += 1
            elif not line.startswith('\\'):  # No newline at end of file
                raise DiffParseError(f"Found unrecognized hunk line type. Line #{i}. {line}")

            if target_line_current == target_line_end and source_line_current == source_line_end:
                if target_source is not None:
                    if target_source in diff_metadata:
                        diff_metadata[target_source] = target_hunk.union(diff_metadata[target_source])
                    else:
                        diff_metadata[target_source] = target_hunk
                target_hunk = set()
                found_hunk = False

        if target_line_current != target_line_end or source_line_current != source_line_end:
            raise DiffParseError(
                f"Unexpected end of file. Expected hunk with {target_line_end - target_line_current} "
                f"target lines, {source_line_end - source_line_current} source lines"
            )

        self._refinePaths(diff_metadata, diff_base_dir)
        return diff_metadata

    def filterByDiff(
        self,
        diff_file: str,
        diff_base_dir: str,
        fastcov_json: FastcovReport,
        fallback_encodings: Optional[List[str]] = None
    ) -> FastcovReport:
        if fallback_encodings is None:
            fallback_encodings = []

        diff_metadata = self.parseDiffFile(diff_file, diff_base_dir, fallback_encodings)

        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug("Include only next files: %s", list(diff_metadata.keys()))

        excluded_files_count = 0
        excluded_lines_count = 0

        for source in list(fastcov_json["sources"].keys()):
            diff_lines = diff_metadata.get(source)
            if not diff_lines:
                excluded_files_count += 1
                logging.debug("Exclude %s according to diff file", source)
                fastcov_json["sources"].pop(source)
                continue

            for test_name, report_data in list(fastcov_json["sources"][source].items()):
                # No info about functions boundaries, removing all
                for function in list(report_data["functions"].keys()):
                    report_data["functions"].pop(function, None)

                for line in list(report_data["lines"].keys()):
                    if line not in diff_lines:
                        excluded_lines_count += 1
                        report_data["lines"].pop(line)

                for branch_line in list(report_data["branches"].keys()):
                    if branch_line not in diff_lines:
                        report_data["branches"].pop(branch_line)

                if len(report_data["lines"]) == 0:
                    fastcov_json["sources"][source].pop(test_name)

            if len(fastcov_json["sources"][source]) == 0:
                excluded_files_count += 1
                logging.debug("Exclude %s file as it has no lines due to diff filter", source)
                fastcov_json["sources"].pop(source)

        logging.info(f"Excluded {excluded_files_count} files and {excluded_lines_count} lines according to diff file")
        return fastcov_json


def chunks(l: List[Any], n: int) -> Iterable[List[Any]]:
    """Yield successive n-sized chunks from l."""
    for i in range(0, len(l), n):
        yield l[i:i + n]


def setExitCode(key: str) -> None:
    """Set global exit code using a named key."""
    global EXIT_CODE
    EXIT_CODE = EXIT_CODES[key]


def setExitCodeRaw(code: int) -> None:
    """Set global exit code directly with a raw integer."""
    global EXIT_CODE
    EXIT_CODE = code


def incrementCounters(total: int, skipped: int) -> None:
    """Increment global counters for processed gcov files."""
    global GCOVS_TOTAL, GCOVS_SKIPPED
    GCOVS_TOTAL += total
    GCOVS_SKIPPED += skipped


def stopwatch() -> float:
    """Return number of seconds since last time this was called."""
    global START_TIME
    end_time = time.monotonic()
    delta = end_time - START_TIME
    START_TIME = end_time
    return delta


def parseVersionFromLine(version_str: str) -> Tuple[int, ...]:
    """Given a string containing a dotted integer version, parse out integers and return as tuple."""
    version = re.search(r'(\d+\.\d+\.\d+)', version_str)

    if not version:
        return (0, 0, 0)

    return tuple(map(int, version.group(1).split(".")))


def getGcovVersion(gcov: str) -> Tuple[int, ...]:
    p = subprocess.Popen([gcov, "-v"], stdout=subprocess.PIPE)
    output = p.communicate()[0].decode('UTF-8')
    p.wait()
    return parseVersionFromLine(output.split("\n")[0])


def tryParseNumber(s: str) -> int:
    """Try to parse a string as integer, return 0 on failure (with warning)."""
    try:
        return int(s)
    except ValueError:
        # Log a warning if not hyphen
        if s != "-":
            logging.warning(f"Unsupported numerical value '{s}', using 0")
        # Default to 0 if we can't parse the number (e.g. "-", "NaN", etc.)
        return 0


def removeFiles(files: List[str]) -> None:
    """Remove a list of files from the filesystem."""
    for file in files:
        os.remove(file)


def processPrefix(path: str, prefix: str, prefix_strip: int) -> str:
    """Process GCOV_PREFIX and GCOV_PREFIX_STRIP logic."""
    p = Path(path)
    if p.exists() or not p.is_absolute():
        return path

    if prefix_strip > 0:
        segments = p.parts

        if len(segments) < prefix_strip + 1:
            logging.warning(f"Couldn't strip {prefix_strip} path levels from {path}.")
            return path

        segments = segments[prefix_strip + 1:]
        p = Path(segments[0])
        segments = segments[1:]
        for s in segments:
            p = p.joinpath(s)

    if len(prefix) > 0:
        if p.is_absolute():
            p = Path(prefix).joinpath(p.relative_to('/'))
        else:
            p = Path(prefix).joinpath(p)

    return str(p)


def getFilteredCoverageFiles(coverage_files: List[str], exclude: List[str]) -> List[str]:
    """Filter out gcda/gcno files based on --exclude-gcda option."""
    def excludeGcda(gcda: str) -> bool:
        for ex in exclude:
            if ex in gcda:
                logging.debug("Omitting %s due to '--exclude-gcda %s'", gcda, ex)
                return False
        return True

    return list(filter(excludeGcda, coverage_files))


def globCoverageFiles(cwd: str, coverage_type: str) -> List[str]:
    """Recursively find all files with given extension using glob."""
    return glob.glob(
        os.path.join(os.path.abspath(cwd), "**/*" + coverage_type),
        recursive=True
    )


def findCoverageFiles(
    cwd: str,
    coverage_files: List[str],
    use_gcno: bool
) -> List[str]:
    """Find coverage files (gcda or gcno) to process."""
    coverage_type = "user provided"
    if not coverage_files:
        # gcov strips off extension and searches for both .gcno/.gcda
        coverage_type = GCOV_GCNO_EXT if use_gcno else GCOV_GCDA_EXT
        coverage_files = globCoverageFiles(cwd, coverage_type)

    logging.info(f"Found {len(coverage_files)} coverage files ({coverage_type})")
    if logging.getLogger().isEnabledFor(logging.DEBUG):
        logging.debug("Coverage files found:\n    %s", "\n    ".join(coverage_files))
    return coverage_files


def _pick_tmp_dir(estimated_need: int = 0, user_dir: str = "") -> str:
    """Pick a temp directory with space check.

    Prefers /dev/shm (tmpfs, RAM-backed) for performance, falls back to the
    system temporary directory if /dev/shm has insufficient free space or is
    unavailable.

    *estimated_need* is a rough upper bound in bytes; if 0 it's treated as
    "always use the preferred candidate".
    """
    if user_dir:
        return user_dir

    candidates = ["/dev/shm"]
    for d in candidates:
        try:
            usage = shutil.disk_usage(d)
            if estimated_need == 0 or usage.free >= estimated_need:
                return d
        except OSError:
            continue

    return tempfile.gettempdir()


def _prepare_merged_chunk(
    chunk: List[str],
    gcno_dir: str,
    search_dir: str,
    tmpdir: str,
) -> Tuple[str, List[str]]:
    """Stage inputs with matching notes from ``gcno_dir`` in private siblings.

    Each original object directory receives a private numeric directory so
    gcov can resolve sibling notes without allowing paths outside ``tmpdir``.
    """

    new_chunk: List[str] = []
    search_dir = os.path.abspath(search_dir)
    gcno_dir = os.path.abspath(gcno_dir)
    explicit_inputs = {os.path.abspath(path) for path in chunk}
    explicit_notes = {
        os.path.splitext(path)[0] for path in explicit_inputs if path.endswith(GCOV_GCNO_EXT)
    }
    staged_dirs: Dict[str, str] = {}
    staged_destinations: Set[str] = set()
    created_dirs: Set[str] = set()

    def source_path(input_path: str) -> str:
        if os.path.isabs(input_path):
            return os.path.abspath(input_path)
        return os.path.abspath(os.path.join(search_dir, input_path))

    def stage(path: str, staged_dir: str) -> str:
        destination = os.path.abspath(os.path.join(tmpdir, staged_dir, os.path.basename(path)))
        parent = os.path.dirname(destination)
        if parent not in created_dirs:
            os.makedirs(parent, exist_ok=True)
            created_dirs.add(parent)
        if destination not in staged_destinations:
            os.symlink(path, destination)
            staged_destinations.add(destination)
        return destination

    for input_path in chunk:
        path = source_path(input_path)
        object_dir = os.path.dirname(path)
        staged_dir = staged_dirs.get(object_dir)
        if staged_dir is None:
            staged_dir = os.path.join("objects", str(len(staged_dirs)))
            staged_dirs[object_dir] = staged_dir
        staged_path = stage(path, staged_dir)
        new_chunk.append(staged_path)

        if path.endswith(GCOV_GCDA_EXT):
            stem = os.path.splitext(path)[0]
            note_path = stem + GCOV_GCNO_EXT
            if stem not in explicit_notes:
                note_rel = os.path.splitext(os.path.relpath(path, search_dir))[0] + GCOV_GCNO_EXT
                note_path = os.path.join(gcno_dir, note_rel)
            if os.path.exists(note_path) or note_path in explicit_inputs:
                stage(note_path, staged_dir)
        elif path.endswith(GCOV_GCNO_EXT):
            counter_path = os.path.splitext(path)[0] + GCOV_GCDA_EXT
            if os.path.exists(counter_path) and counter_path not in explicit_inputs:
                stage(counter_path, staged_dir)

    return tmpdir, new_chunk


def _cleanup_tmpdir(tmpdir: Optional[str]) -> None:
    """Remove a temporary directory created by _prepare_merged_chunk."""
    if tmpdir is not None:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _flushPartial(data_q: multiprocessing.Queue, report: FastcovReport) -> FastcovReport:
    data_q.put(report)
    return {"sources": {}}


def gcovWorker(
    data_q: multiprocessing.Queue,
    metrics_q: multiprocessing.Queue,
    args: argparse.Namespace,
    chunk: List[str],
    gcov_filter_options: GcovFilterOptions
) -> None:
    """Worker process that runs gcov on a chunk of files and returns coverage data."""
    base_report: FastcovReport = {"sources": {}}
    pending_entries = 0
    gcovs_total = 0
    gcovs_skipped = 0
    tmpdir = None

    try:
        gcov_bin = args.gcov
        gcov_args = ["--json-format", "--stdout"]
        if getattr(args, 'branchcoverage', False) or getattr(args, 'xbranchcoverage', False):
            gcov_args.append("--branch-probabilities")

        encoding = sys.stdout.encoding if sys.stdout.encoding else 'UTF-8'
        workdir = args.cdirectory if args.cdirectory else "."

        # When --gcno-dir is set, build an ephemeral merged directory so gcov can
        # find both .gcda and .gcno side by side.  /dev/shm (tmpfs) is preferred
        # for performance; fall back to system temp if unavailable.
        gcno_dir = getattr(args, 'gcno_dir', "")
        if gcno_dir:
            tmpdir = tempfile.mkdtemp(
                prefix="fastcov_",
                dir=_pick_tmp_dir(len(chunk) * 65536, gcno_dir),
            )
            source_chunk = [
                path if os.path.isabs(path) else os.path.abspath(os.path.join(workdir, path))
                for path in chunk
            ]
            _, merged_chunk = _prepare_merged_chunk(
                source_chunk, gcno_dir, args.directory, tmpdir,
            )
            gcov_input = merged_chunk
        else:
            gcov_input = chunk

        def dataPath(path: str) -> str:
            absolute_path = path if os.path.isabs(path) else os.path.join(workdir, path)
            return os.path.splitext(os.path.abspath(absolute_path))[0] + GCOV_GCDA_EXT

        # A regular file cannot block gcov waiting for us to drain stderr while reading stdout.
        with tempfile.TemporaryFile(mode="w+b") as stderr, subprocess.Popen(
            [gcov_bin] + gcov_args + gcov_input,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env={**os.environ, "LC_ALL": "C"},
        ) as p:
            stderr_fd = stderr.fileno()
            stderr_offset = 0
            pending_stderr: Optional[bytes] = b""
            diagnostic_pattern = re.compile(
                rb"(.+\.gcda):(stamp mismatch with notes file|cannot open data file, assuming not executed)"
            )
            original_inputs: Optional[Dict[str, List[str]]] = None
            required_counters: Set[str] = set()
            requested_notes: Set[str] = set()
            drop_paths: Set[str] = set()
            saw_fatal_capture_error = False

            def readCaptureDiagnostics(final: bool = False) -> None:
                nonlocal stderr_offset, pending_stderr, original_inputs, saw_fatal_capture_error
                # Snapshot the length; pread leaves gcov's write position alone.
                end = os.fstat(stderr_fd).st_size
                block_size = 64 * 1024
                while stderr_offset < end or (final and pending_stderr):
                    if stderr_offset < end:
                        block = os.pread(stderr_fd, min(block_size, end - stderr_offset), stderr_offset)
                        stderr_offset += len(block)
                    else:
                        block = b"\n"
                    *lines, tail = block.split(b"\n")
                    if not lines:
                        # Keep at most one partial path-sized line, even for noisy gcov wrappers.
                        if pending_stderr is not None:
                            pending_stderr = pending_stderr + tail
                            if len(pending_stderr) > block_size:
                                pending_stderr = None
                        continue
                    if pending_stderr is None:
                        del lines[0]
                    else:
                        lines[0] = pending_stderr + lines[0]
                    pending_stderr = tail
                    for diagnostic in lines:
                        match = diagnostic_pattern.fullmatch(diagnostic)
                        if match is None:
                            continue
                        if original_inputs is None:
                            original_inputs = {}
                            for operand, path in zip(gcov_input, chunk):
                                key = dataPath(operand)
                                original_inputs.setdefault(key, []).append(path)
                                if path.endswith(GCOV_GCDA_EXT):
                                    required_counters.add(key)
                                elif path.endswith(GCOV_GCNO_EXT):
                                    requested_notes.add(key)
                        path = os.fsdecode(match[1])
                        key = dataPath(path)
                        original_paths = original_inputs.get(key, [])
                        original_path = next(
                            (candidate for candidate in original_paths if candidate.endswith(GCOV_GCDA_EXT)),
                            original_paths[0] if original_paths else path,
                        )
                        message = match[2]
                        if message == b"stamp mismatch with notes file":
                            saw_fatal_capture_error = True
                            drop_paths.add(key)
                            if tmpdir is not None:
                                path = original_path
                            logging.error(
                                "gcov: %s:stamp mismatch with notes file; rebuild and rerun tests to regenerate matching .gcno and .gcda files",
                                path,
                            )
                        elif key in required_counters:
                            saw_fatal_capture_error = True
                            if key not in requested_notes:
                                drop_paths.add(key)
                            if tmpdir is not None:
                                path = original_path
                            logging.error("gcov: %s:cannot open data file, assuming not executed", path)

            assert p.stdout is not None
            for i, line in enumerate(iter(p.stdout.readline, b'')):
                # Native GCC writes the stamp diagnostic before the affected JSON record.
                readCaptureDiagnostics()
                try:
                    intermediate_json = cast(GcovJsonOutput, json.loads(line.decode(encoding)))
                except json.decoder.JSONDecodeError as e:
                    logging.error(f"Could not process chunk file '{gcov_input[i]}' ({i+1}/{len(gcov_input)})")
                    logging.error(str(e))
                    setExitCode("bad_chunk_file")
                    continue
                finally:
                    del line

                if "current_working_directory" not in intermediate_json:
                    data_file = intermediate_json.get("data_file", gcov_input[i] if i < len(gcov_input) else "")
                    data_file_name = os.path.basename(data_file) if isinstance(data_file, str) else "?"
                    logging.warning(f"Missing 'current_working_directory' for '{data_file_name}' "
                                   f"— gcov could not find source files (try --gcno-directory)")
                    setExitCode("missing_json_key")
                    gcovs_total += 1
                    gcovs_skipped += 1
                    del intermediate_json
                    continue

                if drop_paths:
                    data_file = intermediate_json.get("data_file", gcov_input[i] if i < len(gcov_input) else "")
                else:
                    data_file = ""
                if drop_paths and isinstance(data_file, str) and dataPath(data_file) in drop_paths:
                    skipped = len(intermediate_json["files"])
                    gcovs_total += skipped
                    gcovs_skipped += skipped
                    del intermediate_json
                    continue

                intermediate_json_files = processGcovs(
                    args.cdirectory,
                    intermediate_json["files"],
                    intermediate_json["current_working_directory"],
                    gcov_filter_options
                )

                for f in intermediate_json_files:
                    pending_entries += distillSource(
                        f, base_report["sources"], args.test_name, getattr(args, 'xbranchcoverage', False)
                    )
                    del f
                    if pending_entries >= PARTIAL_REPORT_ENTRY_BUDGET:
                        base_report = _flushPartial(data_q, base_report)
                        pending_entries = 0

                gcovs_total += len(intermediate_json["files"])
                gcovs_skipped += len(intermediate_json["files"]) - len(intermediate_json_files)
                del intermediate_json_files
                del intermediate_json

            gcov_exit_code = p.wait()
            readCaptureDiagnostics(final=True)
            if gcov_exit_code:
                logging.error(
                    "gcov exited with status %d while processing the chunk",
                    gcov_exit_code,
                )
            if (gcov_exit_code or saw_fatal_capture_error) and EXIT_CODE == 0:
                setExitCode("bad_chunk_file")
    finally:
        _cleanup_tmpdir(tmpdir)
        if base_report["sources"]:
            data_q.put(base_report)
        metrics_q.put((gcovs_total, gcovs_skipped))
        data_q.put(None)

    sys.exit(EXIT_CODE)


def processGcdas(
    args: argparse.Namespace,
    coverage_files: List[str],
    gcov_filter_options: GcovFilterOptions
) -> FastcovReport:
    """Spawn multiple gcovWorker processes in parallel and combine their results."""
    chunk_size = max(args.minimum_chunk, int(len(coverage_files) / args.jobs) + 1)

    processes = []
    # Two slots: the partial being merged plus one pickled ahead of it. Workers
    # block here rather than accumulating one full report per core.
    data_q: multiprocessing.Queue = multiprocessing.Queue(maxsize=2)
    metrics_q: multiprocessing.Queue = multiprocessing.Queue()

    for chunk in chunks(coverage_files, chunk_size):
        p = multiprocessing.Process(
            target=gcovWorker,
            args=(data_q, metrics_q, args, chunk, gcov_filter_options)
        )
        processes.append(p)
        p.start()

    logging.info(f"Spawned {len(processes)} gcov processes, each processing at most {chunk_size} coverage files")

    base_fastcov: FastcovReport = {"sources": {}}
    remaining = len(processes)
    while remaining:
        partial = data_q.get()
        if partial is None:
            remaining -= 1
            incrementCounters(*metrics_q.get())
            continue
        combineReports(base_fastcov, partial)
        del partial

    for p in processes:
        p.join()
        if p.exitcode is not None and p.exitcode != 0:
            setExitCodeRaw(p.exitcode)

    return base_fastcov


def shouldFilterSource(source: str, gcov_filter_options: GcovFilterOptions) -> bool:
    """Returns true if the provided source file should be filtered due to CLI options."""
    # If explicit sources were passed, check for match
    if gcov_filter_options["sources"]:
        if source not in gcov_filter_options["sources"]:
            logging.debug("Filtering coverage for '%s' due to option '--source-files'", source)
            return True

    # Check exclude filter
    for ex in gcov_filter_options["exclude"]:
        if ex in source:
            logging.debug("Filtering coverage for '%s' due to option '--exclude %s'", source, ex)
            return True

    # Check exclude-glob filter
    for ex_glob in gcov_filter_options["exclude_glob"]:
        if fnmatch.fnmatch(source, ex_glob):
            logging.debug("Filtering coverage for '%s' due to option '--exclude-glob %s'", source, ex_glob)
            return True

    # Check include filter
    if gcov_filter_options["include"]:
        included = any(inc in source for inc in gcov_filter_options["include"])
        if not included:
            if logging.getLogger().isEnabledFor(logging.DEBUG):
                logging.debug(
                    "Filtering coverage for '%s' due to option '--include %s'",
                    source,
                    ' '.join(gcov_filter_options['include'])
                )
            return True

    return False


def filterFastcov(fastcov_json: FastcovReport, args: argparse.Namespace) -> None:
    """Apply all source file filtering options (--include, --exclude, --source-files, etc.)."""
    logging.info("Performing filtering operations (if applicable)")
    gcov_filter_options = getGcovFilterOptions(args)

    for source in list(fastcov_json["sources"].keys()):
        if shouldFilterSource(source, gcov_filter_options):
            del fastcov_json["sources"][source]


def processGcov(
    cwd: str,
    gcov: GcovFile,
    source_base_dir: str,
    files: List[GcovFile],
    gcov_filter_options: GcovFilterOptions
) -> None:
    # Uses cwd if set, else source_base_dir from gcov json. If both are empty, uses "."
    base_dir = cwd if cwd else source_base_dir
    base_dir = base_dir if base_dir else "."
    # Add absolute path - create a new dict with the additional field
    gcov_with_abs: GcovFile = {**gcov, "file_abs": os.path.abspath(os.path.join(base_dir, gcov["file"]))}

    if shouldFilterSource(gcov_with_abs["file_abs"], gcov_filter_options):
        return

    files.append(gcov_with_abs)
    logging.debug("Accepted coverage for '%s'", gcov_with_abs['file_abs'])


def processGcovs(
    cwd: str,
    gcov_files: List[GcovFile],
    source_base_dir: str,
    gcov_filter_options: GcovFilterOptions
) -> List[GcovFile]:
    files: List[GcovFile] = []
    for gcov in gcov_files:
        processGcov(cwd, gcov, source_base_dir, files, gcov_filter_options)
    return files


def dumpBranchCoverageToLcovInfo(f: TextIO, branches: Dict[int, List[int]]) -> None:
    branch_miss = 0
    branch_found = 0
    records: List[str] = []
    for line_num in sorted(branches):
        for i, count in enumerate(branches[line_num]):
            # Branch (<line number>, <block number>, <branch number>, <taken>)
            records.append(f"BRDA:{line_num},{int(i/2)},{i},{count}\n")
            if len(records) == LCOV_RECORD_BATCH_SIZE:
                f.write("".join(records))
                records.clear()
            branch_miss += count == 0
            branch_found += 1
    if len(records) + 2 > LCOV_RECORD_BATCH_SIZE:
        f.write("".join(records))
        records.clear()
    records.append(f"BRF:{branch_found}\n")                # Branches Found
    records.append(f"BRH:{branch_found - branch_miss}\n")  # Branches Hit
    f.write("".join(records))


def dumpToLcovInfo(fastcov_json: FastcovReport, output: str) -> None:
    with open(output, "w") as out_f:
        sources = fastcov_json["sources"]
        for sf in sorted(sources.keys()):
            for tn in sorted(sources[sf].keys()):
                data = sources[sf][tn]
                records: List[str] = [f"TN:{tn}\n", f"SF:{sf}\n"]

                def flush_records() -> None:
                    out_f.write("".join(records))
                    records.clear()

                fn_miss = 0
                fn_list_local: List[Tuple[int, str]] = []
                fnda: List[Tuple[int, str]] = []
                for function, fdata in data["functions"].items():
                    fn_list_local.append((fdata["start_line"], function))
                    fnda.append((fdata["execution_count"], function))
                    fn_miss += fdata["execution_count"] == 0
                for start_line, function in sorted(fn_list_local):
                    records.append(f"FN:{start_line},{function}\n")
                    if len(records) == LCOV_RECORD_BATCH_SIZE:
                        flush_records()
                for count, function in sorted(fnda):
                    records.append(f"FNDA:{count},{function}\n")
                    if len(records) == LCOV_RECORD_BATCH_SIZE:
                        flush_records()
                if len(records) + 2 >= LCOV_RECORD_BATCH_SIZE:
                    flush_records()
                records.append(f"FNF:{len(data['functions'])}\n")
                records.append(f"FNH:{len(data['functions']) - fn_miss}\n")
                line_counts = data["lines"]
                if data["branches"]:
                    flush_records()
                    dumpBranchCoverageToLcovInfo(out_f, data["branches"])

                line_miss = 0
                for line_num in sorted(line_counts):
                    count = line_counts[line_num]
                    records.append(f"DA:{line_num},{count}\n")
                    if len(records) == LCOV_RECORD_BATCH_SIZE:
                        flush_records()
                    line_miss += count == 0
                if len(records) + 3 > LCOV_RECORD_BATCH_SIZE:
                    flush_records()
                records.append(f"LF:{len(line_counts)}\n")
                records.append(f"LH:{len(line_counts) - line_miss}\n")
                records.append("end_of_record\n")
                flush_records()


def getSourceLines(source: str, fallback_encodings: Optional[List[str]] = None) -> List[str]:
    """Return a list of lines from the provided source, trying to decode with fallback encodings if the default fails."""
    if fallback_encodings is None:
        fallback_encodings = []

    default_encoding = sys.getdefaultencoding()
    for encoding in [default_encoding] + fallback_encodings:
        try:
            with open(source, encoding=encoding) as f:
                return f.readlines()
        except UnicodeDecodeError:
            pass

    logging.warning(f"Could not decode '{source}' with {default_encoding} or fallback encodings ({','.join(fallback_encodings)}); ignoring errors")
    with open(source, errors="ignore") as f:
        return f.readlines()


def containsMarker(markers: List[str], strBody: str) -> bool:
    for marker in markers:
        if marker in strBody:
            return True
    return False


# Returns whether source coverage changed or not
def exclProcessSource(
    fastcov_sources: Dict[str, Dict[str, TestCoverage]],
    source: str,
    exclude_branches_sw: List[str],
    include_branches_sw: List[str],
    exclude_line_marker: List[str],
    fallback_encodings: List[str],
    gcov_prefix: str,
    gcov_prefix_strip: int
) -> bool:
    source_to_open = processPrefix(source, gcov_prefix, gcov_prefix_strip)

    # Before doing any work, check if this file even needs to be processed
    if not exclude_branches_sw and not include_branches_sw:
        with open(source_to_open, errors="ignore") as f:
            if not containsMarker(exclude_line_marker + ["LCOV_EXCL"], f.read()):
                return False

    line_marks: Set[int] = set()
    branch_marks: Set[int] = set()
    line_boundaries: List[int] = []
    function_boundaries: List[int] = []
    open_start = 0
    source_lines = getSourceLines(source_to_open, fallback_encodings)

    for i, line in enumerate(source_lines, 1):
        if any(marker in line for marker in exclude_line_marker):
            line_marks.add(i)
        elif "LCOV_EXCL_START" in line:
            open_start = i
        elif "LCOV_EXCL_STOP" in line:
            if open_start:
                line_boundaries.extend((open_start, i + 1))
                function_boundaries.extend((open_start, i))
                open_start = 0
        elif "LCOV_EXCL_BR_LINE" in line:
            branch_marks.add(i)

    def excluded(line_number: int, boundaries: List[int]) -> bool:
        return bisect_right(boundaries, line_number) % 2 == 1

    exclude_prefixes = tuple(exclude_branches_sw)
    include_prefixes = tuple(include_branches_sw)
    for fastcov_data in fastcov_sources[source].values():
        for line_number in line_marks:
            fastcov_data["lines"].pop(line_number, None)
            fastcov_data["branches"].pop(line_number, None)
        for line_number in branch_marks:
            fastcov_data["branches"].pop(line_number, None)

        if line_boundaries:
            for line_number in [
                line_number for line_number in fastcov_data["lines"]
                if excluded(line_number, line_boundaries)
            ]:
                fastcov_data["lines"].pop(line_number)
            for line_number in [
                line_number for line_number in fastcov_data["branches"]
                if excluded(line_number, line_boundaries)
            ]:
                fastcov_data["branches"].pop(line_number)

        if exclude_prefixes or include_prefixes:
            for line_number in [
                line_number for line_number in fastcov_data["branches"]
                if 0 < line_number <= len(source_lines)
                and (
                    (exclude_prefixes and source_lines[line_number - 1].lstrip().startswith(exclude_prefixes))
                    or (include_prefixes and not source_lines[line_number - 1].lstrip().startswith(include_prefixes))
                )
            ]:
                fastcov_data["branches"].pop(line_number)

        if line_marks or function_boundaries:
            for func_name in [
                func_name for func_name, function_data in fastcov_data["functions"].items()
                if function_data["start_line"] in line_marks
                or excluded(function_data["start_line"], function_boundaries)
            ]:
                fastcov_data["functions"].pop(func_name)

    return True


def exclMarkerWorker(
    data_q: multiprocessing.Queue,
    fastcov_sources: Dict[str, Dict[str, TestCoverage]],
    chunk: List[str],
    exclude_branches_sw: List[str],
    include_branches_sw: List[str],
    exclude_line_marker: List[str],
    fallback_encodings: List[str],
    gcov_prefix: str,
    gcov_prefix_strip: int
) -> None:
    changed_sources: List[Tuple[str, Dict[str, TestCoverage]]] = []

    for source in chunk:
        try:
            if exclProcessSource(fastcov_sources, source, exclude_branches_sw, include_branches_sw,
                                exclude_line_marker, fallback_encodings, gcov_prefix, gcov_prefix_strip):
                changed_sources.append((source, fastcov_sources[source]))
        except FileNotFoundError:
            logging.error(f"Could not find '{source}' to scan for exclusion markers...")
            setExitCode("excl_not_found")  # Set exit code because of error

    # Write out changed sources back to main fastcov file
    data_q.put(changed_sources)

    # Exit current process with appropriate code
    sys.exit(EXIT_CODE)


def processExclusionMarkers(
    fastcov_json: FastcovReport,
    jobs: int,
    exclude_branches_sw: List[str],
    include_branches_sw: List[str],
    exclude_line_marker: List[str],
    min_chunk_size: int,
    fallback_encodings: List[str],
    gcov_prefix: str,
    gcov_prefix_strip: int
) -> None:
    chunk_size = max(min_chunk_size, int(len(fastcov_json["sources"]) / jobs) + 1)

    processes = []
    data_q: multiprocessing.Queue = multiprocessing.Queue()
    for chunk in chunks(list(fastcov_json["sources"].keys()), chunk_size):
        p = multiprocessing.Process(
            target=exclMarkerWorker,
            args=(data_q, fastcov_json["sources"], chunk, exclude_branches_sw, include_branches_sw,
                  exclude_line_marker, fallback_encodings, gcov_prefix, gcov_prefix_strip)
        )
        processes.append(p)
        p.start()

    logging.info(f"Spawned {len(processes)} exclusion marker scanning processes, each processing at most {chunk_size} source files")

    changed_sources: List[Tuple[str, Dict[str, TestCoverage]]] = []
    for _ in processes:
        changed_sources.extend(data_q.get())

    for p in processes:
        p.join()
        if p.exitcode is not None and p.exitcode != 0:
            setExitCodeRaw(p.exitcode)

    for changed_source in changed_sources:
        fastcov_json["sources"][changed_source[0]] = changed_source[1]


def validateSources(
    fastcov_json: FastcovReport,
    gcov_prefix: str,
    gcov_prefix_strip: int
) -> None:
    logging.info("Checking if all sources exist")
    for source in fastcov_json["sources"].keys():
        source = processPrefix(source, gcov_prefix, gcov_prefix_strip)
        if not os.path.exists(source):
            logging.error(f"Cannot find '{source}'")


def distillFunction(
    function_raw: GcovFunction,
    functions: Dict[str, FunctionData]
) -> int:
    """Record one function's execution count. Returns 1 when a new entry was stored."""
    function_name = function_raw["name"]
    start_line = int(function_raw["start_line"])
    execution_count = int(function_raw["execution_count"])
    if function_name not in functions:
        functions[function_name] = {
            "start_line": start_line,
            "execution_count": execution_count
        }
        return 1
    functions[function_name]["execution_count"] += execution_count
    return 0


def emptyBranchSet(branch1: GcovBranch, branch2: GcovBranch) -> bool:
    return (branch1["count"] == 0 and branch2["count"] == 0)


def matchingBranchSet(branch1: GcovBranch, branch2: GcovBranch) -> bool:
    return (branch1["count"] == branch2["count"])


def filterExceptionalBranches(branches: List[GcovBranch]) -> List[GcovBranch]:
    filtered_branches: List[GcovBranch] = []
    exception_branch = False
    for i in range(0, len(branches), 2):
        if i+1 >= len(branches):
            filtered_branches.append(branches[i])
            break

        # Filter exceptional branch noise
        if branches[i+1]["throw"]:
            exception_branch = True
            continue

        # Filter initializer list noise
        if exception_branch and emptyBranchSet(branches[i], branches[i+1]) and len(filtered_branches) >= 2 and matchingBranchSet(filtered_branches[-1], filtered_branches[-2]):
            return []

        filtered_branches.append(branches[i])
        filtered_branches.append(branches[i+1])

    return filtered_branches


def distillLine(
    line_raw: GcovLine,
    lines: Dict[int, int],
    branches: Dict[int, List[int]],
    include_exceptional_branches: bool
) -> int:
    """Record one line's hit count and branches. Returns how many new entries were stored."""
    added = 0
    line_number = int(line_raw["line_number"])
    count = int(line_raw["count"])
    if count < 0:
        if "function_name" in line_raw and line_raw["function_name"] is not None:
            logging.warning(f"Ignoring negative count found in '{line_raw['function_name']}'.")
        else:
            logging.warning("Ignoring negative count.")
        count = 0

    if line_number not in lines:
        lines[line_number] = count
        added += 1
    else:
        lines[line_number] += count

    branches_to_process = line_raw["branches"]
    if not branches_to_process:
        return added

    # Filter out exceptional branches by default unless requested otherwise
    if not include_exceptional_branches:
        branches_to_process = filterExceptionalBranches(branches_to_process)

    # Increment all branch counts
    for i, branch in enumerate(branches_to_process):
        if line_number not in branches:
            branches[line_number] = []
            added += 1
        blen = len(branches[line_number])
        glen = len(branches_to_process)
        if blen < glen:
            branches[line_number] += [0] * (glen - blen)
            added += glen - blen
        # branch["count"] is int from GcovBranch
        branches[line_number][i] += int(branch["count"])
    return added


def distillSource(
    source_raw: GcovFile,
    sources: Dict[str, Dict[str, TestCoverage]],
    test_name: str,
    include_exceptional_branches: bool
) -> int:
    """Fold one gcov file into the report. Returns how many new entries were stored."""
    added = 0
    source_name = source_raw["file_abs"]
    if source_name not in sources:
        sources[source_name] = {
            test_name: {
                "functions": {},
                "branches": {},
                "lines": {}
            }
        }
        added += 1

    functions_raw = source_raw["functions"]
    lines_raw = source_raw["lines"]
    if not functions_raw and not lines_raw:
        return added

    test_coverage = sources[source_name][test_name]
    functions = test_coverage["functions"]
    lines = test_coverage["lines"]
    branches = test_coverage["branches"]

    for function in functions_raw:
        added += distillFunction(function, functions)

    for line in lines_raw:
        added += distillLine(line, lines, branches, include_exceptional_branches)
    return added


_JsonKey = TypeVar("_JsonKey", int, str)
_JsonValue = TypeVar("_JsonValue")
JsonRecordMode = Literal["small", "batch", "legacy"]


def _jsonRecordMode(record: TestCoverage) -> JsonRecordMode:
    if not isinstance(record, dict) or len(record) != 3:
        return "legacy"
    if not all(key in record for key in ("functions", "branches", "lines")):
        return "legacy"
    functions = record["functions"]
    branches = record["branches"]
    lines = record["lines"]
    if not all(isinstance(value, dict) for value in (functions, branches, lines)):
        return "legacy"
    slots = len(functions) + len(branches) + len(lines)
    name_chars = 0
    for function_name, function in functions.items():
        if not isinstance(function_name, str) or len(function_name) > JSON_FAST_FUNCTION_NAME_CHARS:
            return "legacy"
        name_chars += len(function_name)
        if (not isinstance(function, dict)
                or len(function) != 2
                or not all(key in function for key in ("start_line", "execution_count"))
                or any(not isinstance(value, int) or value.bit_length() > JSON_FAST_INT_BITS
                       for value in function.values())):
            return "legacy"
    for branch_line, branch in branches.items():
        if (not isinstance(branch_line, int)
                or branch_line.bit_length() > JSON_FAST_INT_BITS
                or not isinstance(branch, list)):
            return "legacy"
        slots += len(branch)
        if len(branch) + 1 > JSON_RECORD_ENTRY_BUDGET or any(
                not isinstance(count, int) or count.bit_length() > JSON_FAST_INT_BITS
                for count in branch):
            return "legacy"
    if not all(
        isinstance(line, int) and line.bit_length() <= JSON_FAST_INT_BITS
        and isinstance(count, int) and count.bit_length() <= JSON_FAST_INT_BITS
        for line, count in lines.items()
    ):
        return "legacy"
    if slots <= JSON_RECORD_ENTRY_BUDGET and name_chars <= JSON_FAST_FUNCTION_NAME_CHARS:
        return "small"
    return "batch"


def _jsonWriteBatchedMap(
    f: TextIO, values: Dict[_JsonKey, _JsonValue], weighted: bool = False,
) -> None:
    f.write("{")
    first = True
    items = iter(values.items())
    if not weighted:
        while True:
            flat_batch = dict(islice(items, JSON_RECORD_ENTRY_BUDGET))
            if not flat_batch:
                break
            encoded = json.dumps(flat_batch)
            f.write(encoded[1:-1] if first else ", " + encoded[1:-1])
            first = False
        f.write("}")
        return
    pending = next(items, None)
    while pending is not None:
        batch: Dict[_JsonKey, _JsonValue] = {}
        slots = 0
        name_chars = 0
        while pending is not None:
            key, value = pending
            value_slots = len(value) + 1 if isinstance(value, (list, dict)) else 1
            value_name_chars = len(key) if isinstance(key, str) else 0
            if batch and (slots + value_slots > JSON_RECORD_ENTRY_BUDGET
                          or name_chars + value_name_chars > JSON_FAST_FUNCTION_NAME_CHARS):
                break
            batch[key] = value
            slots += value_slots
            name_chars += value_name_chars
            pending = next(items, None)
        encoded = json.dumps(batch)
        f.write(encoded[1:-1] if first else ", " + encoded[1:-1])
        first = False
    f.write("}")


def _jsonWriteBatchedRecord(record: TestCoverage, f: TextIO) -> None:
    f.write("{")
    for index, key in enumerate(record):
        if index:
            f.write(", ")
        f.write(json.dumps(key) + ": ")
        if key == "branches":
            _jsonWriteBatchedMap(f, record["branches"], weighted=True)
        elif key == "functions":
            _jsonWriteBatchedMap(f, record["functions"], weighted=True)
        else:
            _jsonWriteBatchedMap(f, record["lines"])
    f.write("}")


def dumpToJson(intermediate: FastcovReport, output: str) -> None:
    sources = intermediate.get("sources")
    fast_path = list(intermediate) == ["sources"] and isinstance(sources, dict)
    if fast_path:
        fast_path = all(
            isinstance(source, str)
            and isinstance(tests, dict)
            and all(isinstance(test_name, str) for test_name in tests)
            for source, tests in sources.items()
        )
    with open(output, "w") as f:
        if not fast_path:
            json.dump(intermediate, f)
            return
        f.write('{"sources": {')
        for source_index, (source_name, tests) in enumerate(sources.items()):
            if source_index:
                f.write(", ")
            f.write(json.dumps(source_name))
            f.write(": {")
            for test_index, (test_name, record) in enumerate(tests.items()):
                if test_index:
                    f.write(", ")
                f.write(json.dumps(test_name))
                f.write(": ")
                mode = _jsonRecordMode(record)
                if mode == "small":
                    f.write(json.dumps(record))
                elif mode == "batch":
                    _jsonWriteBatchedRecord(record, f)
                else:
                    json.dump(record, f)
            f.write("}")
        f.write("}}")


def getGcovFilterOptions(args: argparse.Namespace) -> GcovFilterOptions:
    return {
        "sources": set([os.path.abspath(s) for s in args.sources]),  # Make paths absolute, use set for fast lookups
        "include": args.includepost,
        "exclude": args.excludepost,
        "exclude_glob": args.excludepost_glob
    }


def addDicts(dict1: Dict[int, int], dict2: Dict[int, int]) -> Dict[int, int]:
    """Add dict2's values into dict1 and return dict1. dict2 is not modified."""
    for k, v in dict2.items():
        dict1[k] = dict1.get(k, 0) + v
    return dict1


def addLists(list1: List[int], list2: List[int]) -> List[int]:
    """Add list2 onto list1 by index and return list1. list2 is not modified.

    list1 is extended with zeros when list2 is longer, so no second list is allocated.
    """
    if len(list2) > len(list1):
        list1.extend([0] * (len(list2) - len(list1)))
    for i, value in enumerate(list2):
        list1[i] += value
    return list1


def combineReports(base: FastcovReport, overlay: FastcovReport) -> None:
    base_sources = base.get("sources", {})
    overlay_sources = overlay.get("sources", {})

    for source, scov in overlay_sources.items():
        # Combine Source Coverage
        if source not in base_sources:
            base_sources[source] = scov
            continue

        for test_name, tcov in scov.items():
            # Combine Source Test Name Coverage
            if test_name not in base_sources[source]:
                base_sources[source][test_name] = tcov
                continue

            # Get the existing test coverage data
            base_test_data = base_sources[source][test_name]

            # Combine Line Coverage
            base_test_data["lines"] = addDicts(base_test_data["lines"], tcov["lines"])

            # Combine Branch Coverage
            for branch, cov in tcov["branches"].items():
                if branch not in base_test_data["branches"]:
                    base_test_data["branches"][branch] = cov
                else:
                    base_test_data["branches"][branch] = addLists(base_test_data["branches"][branch], cov)

            # Combine Function Coverage
            for function_name, func_cov in tcov["functions"].items():
                if function_name in base_test_data["functions"]:
                    # Update existing function data
                    base_test_data["functions"][function_name]["execution_count"] += func_cov["execution_count"]
                else:
                    # Add new function data
                    base_test_data["functions"][function_name] = func_cov


_LCOV_NUMERIC_RUN: Final = re.compile(
    r"^(?:DA:[0-9]{1,20},[0-9]{1,20}\n)+|"
    r"^(?:BRDA:[0-9]{1,20},[0-9]{1,20},[0-9]{1,20},[0-9]{1,20}\n)+",
    re.MULTILINE,
)


def _iterInfoRuns(f: TextIO) -> Iterable[Tuple[bool, str]]:
    while block := f.read(64 * 1024):
        end = block.rfind("\n") + 1
        position = 0
        for match in _LCOV_NUMERIC_RUN.finditer(block, 0, end):
            for line in block[position:match.start()].split("\n"):
                if line:
                    yield False, line
            yield True, match.group()
            position = match.end()
        for line in block[position:end].split("\n"):
            if line:
                yield False, line
        if end < len(block):
            # Finish a partial line without exposing its block fragment.
            yield False, block[end:] + f.readline()


def parseInfo(path: str) -> FastcovReport:
    """Parse an lcov .info file into fastcov json."""
    fastcov_json: FastcovReport = {"sources": {}}

    with open(path) as f:
        current_test_name: str = ""
        current_sf: str = ""

        for is_numeric_run, line in _iterInfoRuns(f):
            if is_numeric_run:
                if line.startswith("DA:"):
                    numbers = map(int, line.replace("DA:", "").replace(",", " ").split())
                    current_data["lines"].update(zip(numbers, numbers))
                else:
                    fields = iter(line.replace("BRDA:", "").replace(",", " ").split())
                    branches = current_data["branches"]
                    for line_number, _, _, count_text in zip(fields, fields, fields, fields):
                        branches.setdefault(int(line_number), []).append(int(count_text))
                continue
            line = line.strip()
            if line.startswith("DA:"):
                line_num_str, count_str = line[3:].split(",", maxsplit=1)
                line_num: int = int(line_num_str)
                count_val: int = tryParseNumber(count_str)  # Explicit type annotation
                current_data["lines"][line_num] = count_val
            elif line.startswith("BRDA:"):
                first_comma = line.find(",", 5)
                if first_comma == -1:
                    line_num = int(line[5:])
                    count_val = tryParseNumber(line[5:])
                else:
                    line_num = int(line[5:first_comma])
                    count_val = tryParseNumber(line[line.rfind(",") + 1:])  # This returns int
                if line_num not in current_data["branches"]:
                    current_data["branches"][line_num] = []
                current_data["branches"][line_num].append(count_val)  # Should be int now
            elif line.startswith("TN:"):
                current_test_name = line[3:]
            elif line.startswith("SF:"):
                current_sf = line[3:]
                if current_sf not in fastcov_json["sources"]:
                    fastcov_json["sources"][current_sf] = {}
                if current_test_name not in fastcov_json["sources"][current_sf]:
                    fastcov_json["sources"][current_sf][current_test_name] = {
                        "functions": {},
                        "branches": {},
                        "lines": {},
                    }
                current_data: TestCoverage = fastcov_json["sources"][current_sf][current_test_name]
            elif line.startswith("FN:"):
                line_nums, function_name = line[3:].rsplit(",", maxsplit=1)
                line_num_start = line_nums.split(",")[0]
                current_data["functions"][function_name] = {
                    "start_line": tryParseNumber(line_num_start),
                    "execution_count": 0
                }
            elif line.startswith("FNDA:"):
                count_str, function_name = line[5:].split(",", maxsplit=1)
                count: int = tryParseNumber(count_str)  # Explicit type annotation
                if function_name in current_data["functions"]:
                    current_data["functions"][function_name]["execution_count"] = count

    return fastcov_json


def convertKeysToInt(report: FastcovReport) -> None:
    for source in report["sources"].keys():
        for test_name in report["sources"][source].keys():
            report_data = report["sources"][source][test_name]
            report_data["lines"] = {int(k): v for k, v in report_data["lines"].items()}
            report_data["branches"] = {int(k): v for k, v in report_data["branches"].items()}


def parseAndCombine(paths: List[str]) -> FastcovReport:
    base_report: Optional[FastcovReport] = None

    for path in paths:
        if path.endswith(".json"):
            with open(path) as f:
                report = cast(FastcovReport, json.load(f))
            # JSON keys are strings; .info keys are parsed as ints.
            convertKeysToInt(report)
        elif path.endswith(".info"):
            report = parseInfo(path)
        else:
            logging.error(f"Currently only fastcov .json and lcov .info supported for combine operations, aborting due to {path}...\n")
            sys.exit(EXIT_CODES["unsupported_coverage_format"])

        if base_report is None:
            base_report = report
            logging.info(f"Setting {path} as base report")
        else:
            combineReports(base_report, report)
            del report
            logging.info(f"Adding {path} to base report")

    if base_report is None:
        return {"sources": {}}
    return base_report


def getCombineCoverage(args: argparse.Namespace) -> FastcovReport:
    logging.info("Performing combine operation")
    fastcov_json = parseAndCombine(args.combine)
    filterFastcov(fastcov_json, args)
    return fastcov_json


def getGcovCoverage(args: argparse.Namespace) -> FastcovReport:
    checkPythonVersion(sys.version_info[0:2])

    # Need at least gcov 9.0.0 because that's when gcov JSON and stdout streaming was introduced
    checkGcovVersion(getGcovVersion(args.gcov))

    # Get list of gcda files to process
    coverage_files = findCoverageFiles(args.directory, args.coverage_files, args.use_gcno)

    # If gcda/gcno filtering is enabled, filter them out now
    if args.excludepre:
        coverage_files = getFilteredCoverageFiles(coverage_files, args.excludepre)
        logging.info(f"Found {len(coverage_files)} coverage files after filtering")

    # We "zero" the "counters" by simply deleting all gcda files
    if args.zerocounters:
        removeFiles(globCoverageFiles(args.directory, GCOV_GCDA_EXT))
        logging.info(f"Removed {len(coverage_files)} .gcda files")
        sys.exit()

    if not coverage_files:
        logging.error(f"No coverage files found in directory '{args.directory}'")
        setExitCode("no_coverage_files")
        sys.exit(EXIT_CODE)

    # Fire up one gcov per cpu and start processing gcdas
    gcov_filter_options = getGcovFilterOptions(args)
    fastcov_json = processGcdas(args, coverage_files, gcov_filter_options)

    # Summarize processing results
    logging.info(f"Processed {GCOVS_TOTAL - GCOVS_SKIPPED} .gcov files ({GCOVS_TOTAL} total, {GCOVS_SKIPPED} skipped)")
    if logging.getLogger().isEnabledFor(logging.DEBUG):
        logging.debug(
            "Final report will contain coverage for the following %d source files:\n    %s",
            len(fastcov_json['sources']),
            "\n    ".join(fastcov_json['sources'])
        )

    return fastcov_json


def formatCoveredItems(covered: int, total: int) -> str:
    coverage = (covered * 100.0) / total if total > 0 else 100.0
    coverage = round(coverage, 2)
    return f"{coverage:.2f}%, {covered}/{total}"


def dumpStatistic(fastcov_json: FastcovReport) -> None:
    total_lines = 0
    covered_lines = 0
    total_functions = 0
    covered_functions = 0
    total_files = len(fastcov_json["sources"])
    covered_files = 0

    for source_name, source in fastcov_json["sources"].items():
        is_file_covered = False
        for test_name, test in source.items():
            total_lines += len(test["lines"])
            for execution_count in test["lines"].values():
                covered_lines += 1 if execution_count > 0 else 0
                is_file_covered = is_file_covered or execution_count > 0
            total_functions += len(test["functions"])
            for function in test["functions"].values():
                covered_functions += 1 if function['execution_count'] > 0 else 0
                is_file_covered = is_file_covered or function['execution_count'] > 0
        if is_file_covered:
            covered_files = covered_files + 1

    logging.info(f"Files Coverage: {formatCoveredItems(covered_files, total_files)}")
    logging.info(f"Functions Coverage: {formatCoveredItems(covered_functions, total_functions)}")
    logging.info(f"Lines Coverage: {formatCoveredItems(covered_lines, total_lines)}")


def dumpFile(fastcov_json: FastcovReport, args: argparse.Namespace) -> None:
    if args.lcov:
        dumpToLcovInfo(fastcov_json, args.output)
        logging.info(f"Created lcov info file '{args.output}'")
    else:
        dumpToJson(fastcov_json, args.output)
        logging.info(f"Created fastcov json file '{args.output}'")

    if args.dump_statistic:
        dumpStatistic(fastcov_json)


def tupleToDotted(tup: Tuple[int, ...]) -> str:
    return ".".join(map(str, tup))


def parseArgs() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='A parallel gcov wrapper for fast coverage report generation')
    parser.add_argument('-z', '--zerocounters', dest='zerocounters', action="store_true", help='Recursively delete all gcda files')

    # Enable Branch Coverage
    parser.add_argument('-b', '--branch-coverage', dest='branchcoverage', action="store_true", help='Include only the most useful branches in the coverage report.')
    parser.add_argument('-B', '--exceptional-branch-coverage', dest='xbranchcoverage', action="store_true", help='Include ALL branches in the coverage report (including potentially noisy exceptional branches).')
    parser.add_argument('-A', '--exclude-br-lines-starting-with', dest='exclude_branches_sw', nargs="+", metavar='', default=[], help='Exclude branches from lines starting with one of the provided strings (i.e. assert, return, etc.)')
    parser.add_argument('-a', '--include-br-lines-starting-with', dest='include_branches_sw', nargs="+", metavar='', default=[], help='Include only branches from lines starting with one of the provided strings (i.e. if, else, while, etc.)')
    parser.add_argument('-X', '--skip-exclusion-markers', dest='skip_exclusion_markers', action="store_true", help='Skip reading source files to search for lcov exclusion markers (such as "LCOV_EXCL_LINE")')
    parser.add_argument('-x', '--scan-exclusion-markers', dest='scan_exclusion_markers', action="store_true", help='(Combine operations) Force reading source files to search for lcov exclusion markers (such as "LCOV_EXCL_LINE")')

    # Capture untested file coverage as well via gcno
    parser.add_argument('-n', '--process-gcno', dest='use_gcno', action="store_true", help='Process both gcno and gcda coverage files. This option is useful for capturing untested files in the coverage report.')

    # Filtering Options
    parser.add_argument('-s', '--source-files', dest='sources', nargs="+", metavar='', default=[], help='Filter: Specify exactly which source files should be included in the final report. Paths must be either absolute or relative to current directory.')
    parser.add_argument('-e', '--exclude', dest='excludepost', nargs="+", metavar='', default=[], help='Filter: Exclude source files from final report if they contain one of the provided substrings (i.e. /usr/include test/, etc.)')
    parser.add_argument('-eg', '--exclude-glob', dest='excludepost_glob', nargs="+", metavar='', default=[], help='Filter: Exclude source files by glob pattern from final report if they contain one of the provided substrings (i.e. /usr/include test/, etc.)')
    parser.add_argument('-i', '--include', dest='includepost', nargs="+", metavar='', default=[], help='Filter: Only include source files in final report that contain one of the provided substrings (i.e. src/ etc.)')
    parser.add_argument('-f', '--gcda-files', dest='coverage_files', nargs="+", metavar='', default=[], help='Filter: Specify exactly which gcda or gcno files should be processed. Note that specifying gcno causes both gcno and gcda to be processed.')
    parser.add_argument('-E', '--exclude-gcda', dest='excludepre', nargs="+", metavar='', default=[], help='Filter: Exclude gcda or gcno files from being processed via simple find matching (not regex)')
    parser.add_argument('-u', '--diff-filter', dest='diff_file', default='', help='Unified diff file with changes which will be included into final report')
    parser.add_argument('-ub', '--diff-base-dir', dest='diff_base_dir', default='', help='Base directory for sources in unified diff file, usually repository dir')
    parser.add_argument('-ce', '--custom-exclusion-marker', dest='exclude_line_marker', nargs="+", metavar='', default=["LCOV_EXCL_LINE"], help='Filter: Add filter for lines that will be excluded from coverage (same behavior as "LCOV_EXCL_LINE")')

    parser.add_argument('-g', '--gcov', dest='gcov', default='gcov', help='Which gcov binary to use')

    parser.add_argument('-d', '--search-directory', dest='directory', default=".", help='Base directory to recursively search for gcda files (default: .)')
    parser.add_argument('-c', '--compiler-directory', dest='cdirectory', default="", help='Base directory compiler was invoked from (default: . or read from gcov)')
    parser.add_argument('-G', '--gcno-directory', dest='gcno_dir', default="", help='Directory containing .gcno files. When .gcda and .gcno are in separate directory trees, fastcov symlinks both into an ephemeral temp dir so gcov can find the .gcno sibling. Combine with -c to help gcov resolve relative source paths.')

    parser.add_argument('-j', '--jobs', dest='jobs', type=int, default=multiprocessing.cpu_count(), help=f'Number of parallel gcov to spawn (default: {multiprocessing.cpu_count()}).')
    parser.add_argument('-m', '--minimum-chunk-size', dest='minimum_chunk', type=int, default=5, help='Minimum number of files a thread should process (default: 5).')

    parser.add_argument('-F', '--fallback-encodings', dest='fallback_encodings', nargs="+", metavar='', default=[], help='List of encodings to try if opening a source file with the default fails (i.e. latin1, etc.). This option is not usually needed.')

    parser.add_argument('-l', '--lcov', dest='lcov', action="store_true", help='Output in lcov info format instead of fastcov json')
    parser.add_argument('-o', '--output', dest='output', default="", help='Name of output file (default: coverage.json or coverage.info, depends on --lcov option)')
    parser.add_argument('-q', '--quiet', dest='quiet', action="store_true", help='Suppress output to stdout')

    parser.add_argument('-t', '--test-name', dest='test_name', default="", help='Specify a test name for the coverage. Equivalent to lcov\'s `-t`.')
    parser.add_argument('-C', '--add-tracefile', dest='combine', nargs="+", help='Combine multiple coverage files into one. If this flag is specified, fastcov will do a combine operation instead invoking gcov. Equivalent to lcov\'s `-a`.')

    parser.add_argument('-V', '--verbose', dest="verbose", action="store_true", help="Print more detailed information about what fastcov is doing")
    parser.add_argument('-w', '--validate-sources', dest="validate_sources", action="store_true", help="Check if every source file exists")
    parser.add_argument('-p', '--dump-statistic', dest="dump_statistic", action="store_true", help="Dump total statistic at the end")
    parser.add_argument('-v', '--version', action="version", version=f'%(prog)s {__version__}', help="Show program's version number and exit")

    parser.add_argument('-gps', '--gcov_prefix_strip', dest="gcov_prefix_strip", action="store", default=0, type=int, help="The number of initial directory names to strip off the absolute paths in the object file.")
    parser.add_argument('-gp', '--gcov_prefix', dest="gcov_prefix", action="store", default="", help="The prefix to add to the paths in the object file.")

    args = parser.parse_args()
    if not args.output:
        args.output = 'coverage.info' if args.lcov else 'coverage.json'
    return args


def checkPythonVersion(version: Tuple[int, int]) -> None:
    """Exit if the provided python version is less than the supported version."""
    if version < MINIMUM_PYTHON:
        sys.stderr.write(f"Minimum python version {tupleToDotted(MINIMUM_PYTHON)} required, found {tupleToDotted(version)}\n")
        sys.exit(EXIT_CODES["python_version"])


def checkGcovVersion(version: Tuple[int, ...]) -> None:
    """Exit if the provided gcov version is less than the supported version."""
    if version < MINIMUM_GCOV:
        sys.stderr.write(f"Minimum gcov version {tupleToDotted(MINIMUM_GCOV)} required, found {tupleToDotted(version)}\n")
        sys.exit(EXIT_CODES["gcov_version"])


def setupLogging(quiet: bool, verbose: bool) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(FastcovFormatter("[%(levelname)s]: %(message)s"))

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    if not quiet:
        logging.disable(level=logging.NOTSET)  # Re-enable logging

    if verbose:
        root.setLevel(logging.DEBUG)


def main() -> None:
    # Python 3.14+ changed the default multiprocessing start method from "fork" to "spawn" on POSIX.
    # This causes massive slowdowns (13 times) due to pickling overhead. Workers are safe to fork (no threads exist at this point).
    multiprocessing.set_start_method("fork")

    args = parseArgs()

    # Setup logging
    setupLogging(args.quiet, args.verbose)

    if args.gcov_prefix_strip > 0:
        os.environ["GCOV_PREFIX_STRIP"] = str(args.gcov_prefix_strip)

    if len(args.gcov_prefix) > 0:
        os.environ["GCOV_PREFIX"] = args.gcov_prefix

    # Get report from appropriate source
    if args.combine:
        fastcov_json = getCombineCoverage(args)
        skip_exclusion_markers = not args.scan_exclusion_markers
    else:
        fastcov_json = getGcovCoverage(args)
        skip_exclusion_markers = args.skip_exclusion_markers

    # Scan for exclusion markers
    if not skip_exclusion_markers:
        processExclusionMarkers(fastcov_json, args.jobs, args.exclude_branches_sw, args.include_branches_sw,
                               args.exclude_line_marker, args.minimum_chunk, args.fallback_encodings,
                               args.gcov_prefix, args.gcov_prefix_strip)
        logging.info(f"Scanned {len(fastcov_json['sources'])} source files for exclusion markers")

    if args.diff_file:
        logging.info(f"Filtering according to {args.diff_file} file")
        DiffParser().filterByDiff(args.diff_file, args.diff_base_dir, fastcov_json, args.fallback_encodings)

    if args.validate_sources:
        validateSources(fastcov_json, args.gcov_prefix, args.gcov_prefix_strip)

    # Dump to desired file format
    dumpFile(fastcov_json, args)

    # If there was an error along the way, but we still completed the pipeline...
    if EXIT_CODE:
        sys.exit(EXIT_CODE)


# Set package version... it's way down here so that we can call tupleToDotted
__version__: str = tupleToDotted(FASTCOV_VERSION)

if __name__ == '__main__':
    main()
