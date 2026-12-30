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

class GcovBranch(TypedDict, total=False):
    """Branch data from gcov JSON output."""
    count: int
    fallthrough: bool
    throw: bool
    source_block_id: int
    destination_block_id: int


class GcovLine(TypedDict, total=False):
    """Line data from gcov JSON output."""
    line_number: int
    count: int
    branches: List[GcovBranch]
    function_name: Optional[str]
    unexecuted_block: bool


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


class FunctionData(TypedDict, total=False):
    """Function coverage data in fastcov internal format."""
    start_line: int
    execution_count: int
    end_line: int


# One recorded BRDA identity: exact block token, branch token, and whether the
# edge was evaluated. False is LCOV "-"; True is a numeric count, including 0.
BranchIdentity = Tuple[str, str, bool]


class _TestCoverage(TypedDict):
    functions: Dict[str, FunctionData]
    branches: Dict[int, List[int]]
    lines: Dict[int, int]


class TestCoverage(_TestCoverage, total=False):
    """Test coverage data for a single source file and test name."""
    source_version: str
    line_checksums: Dict[int, str]
    modern_functions: bool
    branch_meta: Dict[int, List[BranchIdentity]]
    branch_exceptions: Dict[int, List[Tuple[str, str]]]
    # Capture-only. A name owns the line's native block numbers; None means those
    # numbers were rewritten as private owner tags after a second function arrived.
    capture_branch_owners: Dict[int, Optional[str]]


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


class CoverageConflictError(Exception):
    """Two tracefiles disagree about one source file's version or line checksum."""
    pass


class NegativeCoverageCountError(CoverageConflictError):
    """An imported coverage record contains a negative execution count."""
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
                        dropLine(report_data, line)

                for branch_line in list(report_data["branches"].keys()):
                    if branch_line not in diff_lines:
                        dropBranches(report_data, branch_line)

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


def tryParseNumber(s: str, location: str = "") -> int:
    """Try to parse an imported count, returning 0 for unsupported values."""
    try:
        count = int(s)
    except ValueError:
        # Log a warning if not hyphen
        if s != "-":
            logging.warning(f"Unsupported numerical value '{s}', using 0")
        # Default to 0 if we can't parse the number (e.g. "-", "NaN", etc.)
        return 0
    if count < 0:
        suffix = f" at {location}" if location else ""
        raise NegativeCoverageCountError(f"Negative coverage count '{s}'{suffix}")
    return count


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

    finalizeCaptureBranches(base_fastcov)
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


_LCOV_FLAGGED_BLOCK: Final = re.compile(r"([ef]?)(U?)([0-9]+)")


def _flaggedBlock(token: str) -> Optional[Tuple[str, str, str]]:
    """Split a known LCOV 2.6 block token into type, unreachable flag, and digits."""
    match = _LCOV_FLAGGED_BLOCK.fullmatch(token)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def _maybePadded(token: str) -> bool:
    if len(token) > 2:
        return True
    return len(token) == 2 and token[0] == "0"


def _canonicalBranchToken(token: str) -> str:
    """Drop leading zeros from an ASCII decimal ID. Opaque labels stay intact."""
    if len(token) > 1 and token.startswith("0") and token.isascii() and token.isdecimal():
        return token.lstrip("0") or "0"
    return token


def _canonicalBlockToken(token: str) -> str:
    """Canonicalize digits after a valid e/f/U prefix, leaving other text opaque."""
    if not token or token[0] not in "efU0":
        return token
    if token[0] == "0":
        return _canonicalBranchToken(token)
    flagged = _flaggedBlock(token)
    if flagged is None:
        return token
    origin, unreachable, digits = flagged
    compact = _canonicalBranchToken(digits)
    if compact is digits:
        return token
    return f"{origin}{unreachable}{compact}"


def dumpBranchCoverageToLcovInfo(
    f: TextIO,
    branches: Dict[int, List[int]],
    branch_meta: Optional[Dict[int, List[BranchIdentity]]] = None,
) -> None:
    branch_miss = 0
    branch_found = 0
    records: List[str] = []
    for line_num in sorted(branches):
        counts = branches[line_num]
        meta = None if branch_meta is None else branch_meta.get(line_num)
        if meta is None:
            for index, count in enumerate(counts):
                records.append(f"BRDA:{line_num},{index // 2},{index},{count}\n")
                if len(records) == LCOV_RECORD_BATCH_SIZE:
                    f.write("".join(records))
                    records.clear()
                branch_miss += count == 0
                branch_found += 1
            continue
        for index, count in enumerate(counts):
            block, branch, evaluated = meta[index]
            taken = count if evaluated else "-"
            records.append(f"BRDA:{line_num},{block},{branch},{taken}\n")
            if len(records) == LCOV_RECORD_BATCH_SIZE:
                f.write("".join(records))
                records.clear()
            if "U" in block:
                flagged = _flaggedBlock(block)
                if flagged is not None and flagged[1] == "U":
                    continue
            branch_miss += not evaluated or count == 0
            branch_found += 1
    if len(records) + 2 > LCOV_RECORD_BATCH_SIZE:
        f.write("".join(records))
        records.clear()
    records.append(f"BRF:{branch_found}\n")                # Branches Found
    records.append(f"BRH:{branch_found - branch_miss}\n")  # Branches Hit
    f.write("".join(records))


def dumpToLcovInfo(fastcov_json: FastcovReport, output: str) -> None:
    finalizeCaptureBranches(fastcov_json)
    with open(output, "w") as out_f:
        sources = fastcov_json["sources"]
        for sf in sorted(sources.keys()):
            for tn in sorted(sources[sf].keys()):
                data = sources[sf][tn]
                records: List[str] = [f"TN:{tn}\n", f"SF:{sf}\n"]
                source_version = data.get("source_version")
                if source_version is not None:
                    records.append(f"VER:{source_version}\n")

                def flush_records() -> None:
                    out_f.write("".join(records))
                    records.clear()

                fn_miss = 0
                if data.get("modern_functions"):
                    grouped: Dict[int, List[Tuple[str, int]]] = {}
                    for function, fdata in data["functions"].items():
                        grouped.setdefault(fdata["start_line"], []).append(
                            (function, fdata["execution_count"])
                        )
                    found = len(grouped)
                    hit_groups = sum(any(count > 0 for _, count in aliases) for aliases in grouped.values())
                    for index, start_line in enumerate(sorted(grouped)):
                        aliases = grouped[start_line]
                        ends = [
                            data["functions"][alias]["end_line"]
                            for alias, _ in aliases
                            if "end_line" in data["functions"][alias]
                        ]
                        end_field = f",{max(ends)}" if ends else ""
                        records.append(f"FNL:{index},{start_line}{end_field}\n")
                        if len(records) == LCOV_RECORD_BATCH_SIZE:
                            flush_records()
                        for alias, count in aliases:
                            records.append(f"FNA:{index},{count},{alias}\n")
                            if len(records) == LCOV_RECORD_BATCH_SIZE:
                                flush_records()
                else:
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
                    found = len(data["functions"])
                    hit_groups = found - fn_miss
                if len(records) + 2 >= LCOV_RECORD_BATCH_SIZE:
                    flush_records()
                records.append(f"FNF:{found}\n")
                records.append(f"FNH:{hit_groups}\n")
                line_counts = data["lines"]
                if data["branches"]:
                    flush_records()
                    dumpBranchCoverageToLcovInfo(out_f, data["branches"], data.get("branch_meta"))

                line_miss = 0
                line_checksums = data.get("line_checksums", {})
                for line_num in sorted(line_counts):
                    count = line_counts[line_num]
                    checksum = line_checksums.get(line_num)
                    checksum_field = f",{checksum}" if checksum is not None else ""
                    records.append(f"DA:{line_num},{count}{checksum_field}\n")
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
    exception_branch_marks: Set[int] = set()
    line_boundaries: List[int] = []
    branch_boundaries: List[int] = []
    exception_boundaries: List[int] = []
    line_open_start = 0
    branch_open_start = 0
    exception_open_start = 0
    source_lines = getSourceLines(source_to_open, fallback_encodings)

    for i, line in enumerate(source_lines, 1):
        if any(marker in line for marker in exclude_line_marker):
            line_marks.add(i)
        if "LCOV_EXCL_START" in line:
            line_open_start = i
        if "LCOV_EXCL_STOP" in line:
            if line_open_start:
                line_boundaries.extend((line_open_start, i))
                line_open_start = 0
        if "LCOV_EXCL_BR_START" in line:
            branch_open_start = i
        if "LCOV_EXCL_BR_STOP" in line:
            if branch_open_start:
                branch_boundaries.extend((branch_open_start, i))
                branch_open_start = 0
        if "LCOV_EXCL_EXCEPTION_BR_START" in line:
            exception_open_start = i
        if "LCOV_EXCL_EXCEPTION_BR_STOP" in line:
            if exception_open_start:
                exception_boundaries.extend((exception_open_start, i))
                exception_open_start = 0
        if "LCOV_EXCL_BR_LINE" in line:
            branch_marks.add(i)
        if "LCOV_EXCL_EXCEPTION_BR_LINE" in line:
            exception_branch_marks.add(i)

    def excluded(line_number: int, boundaries: List[int]) -> bool:
        return bisect_right(boundaries, line_number) % 2 == 1

    exclude_prefixes = tuple(exclude_branches_sw)
    include_prefixes = tuple(include_branches_sw)
    for fastcov_data in fastcov_sources[source].values():
        for line_number in line_marks:
            dropLine(fastcov_data, line_number)
        for line_number in branch_marks:
            dropBranches(fastcov_data, line_number)
        line_range_lines = {
            line_number for line_number in fastcov_data["lines"]
            if excluded(line_number, line_boundaries)
        }
        line_range_branches = {
            line_number for line_number in fastcov_data["branches"]
            if excluded(line_number, line_boundaries)
        }
        for line_number in line_range_lines | line_range_branches:
            if line_number in line_range_lines:
                dropLine(fastcov_data, line_number)
            else:
                dropBranches(fastcov_data, line_number)

        if branch_boundaries:
            for line_number in [
                line_number for line_number in fastcov_data["branches"]
                if excluded(line_number, branch_boundaries)
            ]:
                dropBranches(fastcov_data, line_number)

        exception_lines = exception_branch_marks | {
            line_number for line_number in fastcov_data["branches"]
            if excluded(line_number, exception_boundaries)
        }
        branch_meta = fastcov_data.get("branch_meta")
        branch_exceptions = fastcov_data.get("branch_exceptions")
        for line_number in exception_lines:
            counts = fastcov_data["branches"].get(line_number)
            if counts is None:
                continue
            meta = None if branch_meta is None else branch_meta.get(line_number)
            identities = (
                meta
                if meta is not None and len(meta) == len(counts)
                else [_legacyBranchIdentity(index) for index in range(len(counts))]
            )
            exception_ids = set() if branch_exceptions is None else set(
                branch_exceptions.pop(line_number, [])
            )
            kept = []
            for index, identity in enumerate(identities):
                flagged = _flaggedBlock(identity[0])
                if identity[:2] in exception_ids or (flagged is not None and flagged[0] == "e"):
                    continue
                kept.append(index)
            if len(kept) == len(counts):
                continue
            if not kept:
                dropBranches(fastcov_data, line_number)
                continue
            fastcov_data["branches"][line_number] = [counts[index] for index in kept]
            if branch_meta is None:
                branch_meta = fastcov_data.setdefault("branch_meta", {})
                fastcov_data["branch_meta"] = branch_meta
            if meta is None:
                meta = identities
            branch_meta[line_number] = [meta[index] for index in kept]

        if exclude_prefixes or include_prefixes:
            for line_number in [
                line_number for line_number in fastcov_data["branches"]
                if 0 < line_number <= len(source_lines)
                and (
                    (exclude_prefixes and source_lines[line_number - 1].lstrip().startswith(exclude_prefixes))
                    or (include_prefixes and not source_lines[line_number - 1].lstrip().startswith(include_prefixes))
                )
            ]:
                dropBranches(fastcov_data, line_number)

        if line_marks or line_boundaries:
            for func_name in [
                func_name for func_name, function_data in fastcov_data["functions"].items()
                if function_data["start_line"] in line_marks
                or excluded(function_data["start_line"], line_boundaries)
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


def _nonNegativeCount(count: int, function_name: Optional[str]) -> int:
    if count >= 0:
        return count
    if function_name:
        logging.warning(f"Ignoring negative count found in '{function_name}'.")
    else:
        logging.warning("Ignoring negative count.")
    return 0


def distillFunction(
    function_raw: GcovFunction,
    functions: Dict[str, FunctionData]
) -> int:
    """Record one function's execution count. Returns 1 when a new entry was stored."""
    function_name = function_raw["name"]
    start_line = int(function_raw["start_line"])
    execution_count = _nonNegativeCount(int(function_raw["execution_count"]), function_name)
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


def _enteredSourceBlocks(gcov_branches: List[GcovBranch]) -> Dict[int, bool]:
    entered: Dict[int, bool] = {}
    for branch in gcov_branches:
        raw_block = branch.get("source_block_id")
        if raw_block is None:
            continue
        entered[raw_block] = entered.get(raw_block, False) or int(branch["count"]) > 0
    return entered


def _gcovBranchEvaluated(branch: GcovBranch, line_never_entered: bool, block_entered: Dict[int, bool]) -> bool:
    raw_block = branch.get("source_block_id")
    if raw_block is None:
        return not line_never_entered
    return block_entered[raw_block]


def _legacyBranchIdentity(index: int) -> BranchIdentity:
    return (str(index // 2), str(index), True)


def _gcovBranchIdentity(
    branch: GcovBranch,
    groups: Dict[int, int],
    ordinals: Dict[int, int],
    block_entered: Dict[int, bool],
    line_never_entered: bool,
) -> Tuple[str, str, Optional[int]]:
    raw_block = branch.get("source_block_id")
    if raw_block is None:
        block_token = "0"
        branch_token = str(ordinals.get(-1, 0))
        ordinals[-1] = ordinals.get(-1, 0) + 1
    else:
        block_number = groups.get(raw_block)
        if block_number is None:
            block_number = len(groups)
            groups[raw_block] = block_number
            ordinals[raw_block] = 0
        block_token = str(block_number)
        branch_token = str(ordinals[raw_block])
        ordinals[raw_block] += 1
    evaluated = _gcovBranchEvaluated(branch, line_never_entered, block_entered)
    count = _nonNegativeCount(int(branch["count"]), None)
    return block_token, branch_token, count if evaluated else None


def _scopedBlock(data: TestCoverage, line_number: int, owner: str, block_token: str) -> str:
    owners = data.get("capture_branch_owners")
    if owners is None or owners.get(line_number) is not None:
        return block_token
    return _ownedBlockToken(owner, block_token)


def _recordGcovBranches(
    data: TestCoverage,
    line_number: int,
    gcov_branches: List[GcovBranch],
    line_never_entered: bool,
    raw_branches: List[GcovBranch],
    function_name: Optional[str],
) -> int:
    """Fold one filtered gcov edge list into the line, summing an edge already recorded."""
    if not gcov_branches:
        return 0
    before = len(data["branches"].get(line_number, []))
    owner = "" if function_name is None else function_name
    _rememberCaptureOwner(data, line_number, owner)
    if (
        len(gcov_branches) == 2
        and all(branch.get("source_block_id") is None for branch in gcov_branches)
        and not line_never_entered
        and _lineBranchMeta(data, line_number) is None
        and _captureBranchOwner(data, line_number) == owner
    ):
        counts = data["branches"].get(line_number)
        if counts is None:
            data["branches"][line_number] = [
                _nonNegativeCount(int(branch["count"]), function_name) for branch in gcov_branches
            ]
            for index, branch in enumerate(gcov_branches):
                if branch.get("throw"):
                    _noteBranchException(data, line_number, "0", str(index))
            return 2
        if len(counts) == 2:
            counts[0] += _nonNegativeCount(int(gcov_branches[0]["count"]), function_name)
            counts[1] += _nonNegativeCount(int(gcov_branches[1]["count"]), function_name)
            for index, branch in enumerate(gcov_branches):
                if branch.get("throw"):
                    _noteBranchException(data, line_number, "0", str(index))
            return 0
    groups: Dict[int, int] = {}
    ordinals: Dict[int, int] = {}
    block_entered = _enteredSourceBlocks(raw_branches)
    for branch in gcov_branches:
        block_token, branch_token, taken = _gcovBranchIdentity(
            branch, groups, ordinals, block_entered, line_never_entered,
        )
        block_token = _scopedBlock(data, line_number, owner, block_token)
        addLcovBranch(data, line_number, block_token, branch_token, taken)
        if branch.get("throw"):
            _noteBranchException(data, line_number, block_token, branch_token)
    return len(data["branches"].get(line_number, [])) - before


def _noteBranchException(data: TestCoverage, line_number: int, block: str, branch: str) -> None:
    stored = data.get("branch_exceptions")
    if stored is None:
        stored = {}
        data["branch_exceptions"] = stored
    pairs = stored.get(line_number)
    if pairs is None:
        pairs = []
        stored[line_number] = pairs
    pair = (block, branch)
    if pair not in pairs:
        pairs.append(pair)


def distillLine(
    line_raw: GcovLine,
    data: TestCoverage,
    include_exceptional_branches: bool,
) -> int:
    """Record one line's hit count and branches. Returns how many new entries were stored."""
    added = 0
    line_number = int(line_raw["line_number"])
    count = _nonNegativeCount(int(line_raw["count"]), line_raw.get("function_name"))

    lines = data["lines"]
    if line_number not in lines:
        lines[line_number] = count
        added += 1
    else:
        lines[line_number] += count

    raw_branches = line_raw["branches"]
    if not raw_branches:
        return added

    branches_to_process = raw_branches
    # Filter out exceptional branches by default unless requested otherwise
    if not include_exceptional_branches:
        branches_to_process = filterExceptionalBranches(raw_branches)

    line_never_entered = bool(line_raw.get("unexecuted_block")) and count == 0
    added += _recordGcovBranches(
        data, line_number, branches_to_process, line_never_entered, raw_branches,
        line_raw.get("function_name"),
    )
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

    for function in functions_raw:
        added += distillFunction(function, functions)

    for line in lines_raw:
        added += distillLine(line, test_coverage, include_exceptional_branches)
    return added


_JsonKey = TypeVar("_JsonKey", int, str)
_JsonValue = TypeVar("_JsonValue")
JsonRecordMode = Literal["small", "batch", "legacy"]


_JSON_OPTIONAL_FIELDS: Final = frozenset({
    "branch_meta", "branch_exceptions", "line_checksums", "source_version", "modern_functions",
})


def _jsonBranchExceptionsFast(exceptions: object) -> bool:
    if not isinstance(exceptions, dict):
        return False
    for line_number, pairs in exceptions.items():
        if (not isinstance(line_number, int)
                or line_number.bit_length() > JSON_FAST_INT_BITS
                or not isinstance(pairs, list)):
            return False
        for pair in pairs:
            if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                    or not isinstance(pair[0], str) or not isinstance(pair[1], str)
                    or len(pair[0]) + len(pair[1]) > JSON_FAST_FUNCTION_NAME_CHARS):
                return False
    return True


def _jsonBranchMetaFast(branch_meta: object, branch_count: Dict[int, int]) -> bool:
    if not isinstance(branch_meta, dict):
        return False
    for line_number, rows in branch_meta.items():
        if (not isinstance(line_number, int)
                or line_number.bit_length() > JSON_FAST_INT_BITS
                or not isinstance(rows, list)
                or len(rows) != branch_count.get(line_number, -1)):
            return False
        for row in rows:
            if (not isinstance(row, (tuple, list))) or len(row) != 3:
                return False
            block, branch, evaluated = row
            if (not isinstance(block, str) or not isinstance(branch, str)
                    or not isinstance(evaluated, bool)
                    or len(block) + len(branch) > JSON_FAST_FUNCTION_NAME_CHARS):
                return False
    return True


def _jsonRecordMode(record: TestCoverage) -> JsonRecordMode:
    if not isinstance(record, dict):
        return "legacy"
    fields = set(record)
    fields.difference_update(_JSON_OPTIONAL_FIELDS)
    if fields != {"functions", "branches", "lines"}:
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
                or not 2 <= len(function) <= 3
                or not all(key in function for key in ("start_line", "execution_count"))
                or any(key not in ("start_line", "execution_count", "end_line") for key in function)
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
    branch_meta = record.get("branch_meta")
    if branch_meta is not None and not _jsonBranchMetaFast(
        branch_meta, {line: len(counts) for line, counts in branches.items()}
    ):
        return "legacy"
    exceptions = record.get("branch_exceptions")
    if exceptions is not None and not _jsonBranchExceptionsFast(exceptions):
        return "legacy"
    checksums = record.get("line_checksums")
    if checksums is not None and (
        not isinstance(checksums, dict)
        or not all(isinstance(line, int) and isinstance(value, str) for line, value in checksums.items())
    ):
        return "legacy"
    if "source_version" in record and not isinstance(record["source_version"], str):
        return "legacy"
    if "modern_functions" in record and not isinstance(record["modern_functions"], bool):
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
        elif key == "lines":
            _jsonWriteBatchedMap(f, record["lines"])
        elif key == "branch_meta":
            _jsonWriteBatchedMap(f, record["branch_meta"], weighted=True)
        elif key == "branch_exceptions":
            _jsonWriteBatchedMap(f, record["branch_exceptions"], weighted=True)
        elif key == "line_checksums":
            _jsonWriteBatchedMap(f, record["line_checksums"])
        elif key == "source_version":
            f.write(json.dumps(record["source_version"]))
        else:
            f.write(json.dumps(record["modern_functions"]))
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
    if fast_path:
        finalizeCaptureBranches(intermediate)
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


def _branchTaken(count: int, evaluated: bool) -> Optional[int]:
    if evaluated:
        return count
    return None


def _lineBranchMeta(data: TestCoverage, line_number: int) -> Optional[List[BranchIdentity]]:
    stored = data.get("branch_meta")
    if stored is None:
        return None
    return stored.get(line_number)


def _ensureBranchMeta(data: TestCoverage, line_number: int) -> List[BranchIdentity]:
    stored = data.get("branch_meta")
    if stored is None:
        stored = {}
        data["branch_meta"] = stored
    meta = stored.get(line_number)
    if meta is None:
        meta = [
            _legacyBranchIdentity(index)
            for index in range(len(data["branches"].get(line_number, [])))
        ]
        stored[line_number] = meta
    return meta


def _branchIdentityKey(
    identity: BranchIdentity,
) -> Tuple[Tuple[int, int, str], Tuple[int, int, str], str]:
    def part(token: str) -> Tuple[int, int, str]:
        if token.isascii() and token.isdecimal():
            significant = token.lstrip("0") or "0"
            return (0, len(significant), significant)
        return (1, 0, token)

    block = identity[0]
    if not block or block[0] not in "efU":
        return (part(block), part(identity[1]), "")
    flagged = _flaggedBlock(block)
    if flagged is None:
        return ((1, 0, block), part(identity[1]), "")
    origin, unreachable, digits = flagged
    significant = digits.lstrip("0") or "0"
    return ((0, len(significant), significant), part(identity[1]), f"{origin}{unreachable}")


def _sortBranchLine(counts: List[int], meta: List[BranchIdentity]) -> None:
    order = sorted(range(len(meta)), key=lambda index: _branchIdentityKey(meta[index]))
    if order == list(range(len(meta))):
        return
    sorted_counts = [counts[index] for index in order]
    sorted_meta = [meta[index] for index in order]
    counts[:] = sorted_counts
    meta[:] = sorted_meta


def addLcovBranch(
    data: TestCoverage,
    line_number: int,
    block: str,
    branch: str,
    taken: Optional[int],
) -> None:
    """Record one imported BRDA edge, accumulating a repeated identity instead of appending it again."""
    counts = data["branches"].get(line_number)
    if counts is None:
        counts = []
        data["branches"][line_number] = counts
    meta = _lineBranchMeta(data, line_number)
    evaluated = taken is not None
    identity = (block, branch, evaluated)
    if meta is None:
        canonical_index = len(counts)
        if identity == _legacyBranchIdentity(canonical_index):
            counts.append(0 if taken is None else taken)
            return
        meta = _ensureBranchMeta(data, line_number)
    for index, existing in enumerate(meta):
        if existing[0] == block and existing[1] == branch:
            if taken is None:
                return
            counts[index] = taken if not existing[2] else counts[index] + taken
            meta[index] = (block, branch, True)
            return
    counts.append(0 if taken is None else taken)
    meta.append(identity)


_CAPTURE_OWNER_MARK: Final = "\x1ffastcov-owner:"


def _tagCaptureLine(data: TestCoverage, line_number: int, owner: Optional[str]) -> None:
    if owner is None:
        return
    meta = _lineBranchMeta(data, line_number)
    if meta is None:
        meta = _ensureBranchMeta(data, line_number)
    for index, identity in enumerate(meta):
        if not identity[0].startswith(_CAPTURE_OWNER_MARK):
            meta[index] = (_ownedBlockToken(owner, identity[0]), identity[1], identity[2])
    _retokenExceptions(data, line_number, owner)
    owners = data.get("capture_branch_owners")
    if owners is not None:
        owners[line_number] = None


def _ownedTokens(
    identities: List[BranchIdentity], owner: Optional[str],
) -> List[BranchIdentity]:
    if owner is None:
        return list(identities)
    return [
        (_ownedBlockToken(owner, identity[0]), identity[1], identity[2])
        for identity in identities
    ]


def _prepareOwnedBranchMerge(
    base: TestCoverage, overlay: TestCoverage, line_number: int,
) -> Optional[List[BranchIdentity]]:
    """Return tagged incoming rows only when two captured functions share the line."""
    base_owners = base.get("capture_branch_owners")
    overlay_owners = overlay.get("capture_branch_owners")
    if (base_owners is None or line_number not in base_owners
            or overlay_owners is None or line_number not in overlay_owners
            or line_number not in base["branches"] or line_number not in overlay["branches"]):
        return None
    base_owner = base_owners[line_number]
    overlay_owner = overlay_owners[line_number]
    if base_owner == overlay_owner:
        return None
    _tagCaptureLine(base, line_number, base_owner)
    overlay_meta = _lineBranchMeta(overlay, line_number)
    if overlay_meta is None:
        overlay_meta = [
            _legacyBranchIdentity(index)
            for index in range(len(overlay["branches"][line_number]))
        ]
    return _ownedTokens(overlay_meta, overlay_owner)


def mergeBranchCoverage(base: TestCoverage, overlay: TestCoverage) -> None:
    """Merge branch rows by recorded identity. Metadata-free lists stay positional."""
    base_branches = base["branches"]
    base_sidecar = base.get("branch_meta")
    overlay_sidecar = overlay.get("branch_meta")
    for line_number, overlay_counts in overlay["branches"].items():
        projected = _prepareOwnedBranchMerge(base, overlay, line_number)
        base_counts = base_branches.get(line_number)
        base_sidecar = base.get("branch_meta")
        overlay_sidecar = overlay.get("branch_meta")
        overlay_meta = projected if projected is not None else (
            None if overlay_sidecar is None else overlay_sidecar.get(line_number)
        )
        if base_counts is None:
            base_branches[line_number] = list(overlay_counts)
            if overlay_meta is not None:
                _ensureBranchMeta(base, line_number)[:] = list(overlay_meta)
            continue
        base_meta = None if base_sidecar is None else base_sidecar.get(line_number)
        if base_meta is None and overlay_meta is None:
            addLists(base_counts, overlay_counts)
            continue
        if base_meta is None:
            base_meta = _ensureBranchMeta(base, line_number)
        if overlay_meta is None:
            overlay_meta = [_legacyBranchIdentity(index) for index in range(len(overlay_counts))]
        positions = {
            (identity[0], identity[1]): index
            for index, identity in enumerate(base_meta)
        }
        for index, identity in enumerate(overlay_meta):
            key = (identity[0], identity[1])
            base_index = positions.get(key)
            taken = _branchTaken(overlay_counts[index], identity[2])
            if base_index is None:
                positions[key] = len(base_counts)
                base_counts.append(0 if taken is None else taken)
                base_meta.append(identity)
                continue
            existing = base_meta[base_index]
            if taken is None:
                continue
            if not existing[2]:
                base_counts[base_index] = taken
                base_meta[base_index] = (identity[0], identity[1], True)
                continue
            base_counts[base_index] += taken
            base_meta[base_index] = (identity[0], identity[1], True)
        _sortBranchLine(base_counts, base_meta)


def _ownedBlockToken(owner: str, block: str) -> str:
    return f"{_CAPTURE_OWNER_MARK}{owner}\x1f{block}"


def _captureBranchOwner(data: TestCoverage, line_number: int) -> Optional[str]:
    owners = data.get("capture_branch_owners")
    if owners is None:
        return None
    return owners.get(line_number)


def _rememberCaptureOwner(data: TestCoverage, line_number: int, owner: str) -> None:
    """Keep native block numbers while one function owns the line; tag them when another arrives."""
    owners = data.get("capture_branch_owners")
    if owners is None:
        owners = {}
        data["capture_branch_owners"] = owners
    if line_number not in owners:
        owners[line_number] = owner
        return
    current = owners[line_number]
    if current is None or current == owner:
        return
    _tagCaptureLine(data, line_number, current)


def _retokenExceptions(data: TestCoverage, line_number: int, owner: str) -> None:
    exceptions = data.get("branch_exceptions")
    if exceptions is None:
        return
    pairs = exceptions.get(line_number)
    if pairs is None:
        return
    exceptions[line_number] = [
        pair if pair[0].startswith(_CAPTURE_OWNER_MARK) else (_ownedBlockToken(owner, pair[0]), pair[1])
        for pair in pairs
    ]


def _ownedIdentityKey(token: str, branch: str) -> Tuple[str, Tuple[int, int, str], Tuple[int, int, str]]:
    _mark, owner, block = token.split("\x1f", 2)
    return owner, _branchIdentityKey((block, branch, True))[0], _branchIdentityKey((block, branch, True))[1]


def finalizeCaptureBranches(report: FastcovReport) -> None:
    """Assign one numeric block range per source line after every object has merged."""
    for tests in report["sources"].values():
        for coverage in tests.values():
            owners = coverage.pop("capture_branch_owners", None)
            if not owners:
                continue
            for line_number, owner in owners.items():
                if owner is not None:
                    continue
                _materializeOwnedLine(coverage, line_number)


def _materializeOwnedLine(data: TestCoverage, line_number: int) -> None:
    meta = _lineBranchMeta(data, line_number)
    counts = data["branches"].get(line_number)
    if meta is None or counts is None:
        return
    order = sorted(
        range(len(meta)),
        key=lambda index: _ownedIdentityKey(meta[index][0], meta[index][1]),
    )
    assigned: Dict[Tuple[str, str], str] = {}
    next_block = 0
    renumbered: List[BranchIdentity] = []
    for index in order:
        owner = meta[index][0].split("\x1f", 2)[1]
        native = meta[index][0].split("\x1f", 2)[2]
        key = (owner, native)
        block_token = assigned.get(key)
        if block_token is None:
            block_token = str(next_block)
            assigned[key] = block_token
            next_block += 1
        renumbered.append((block_token, meta[index][1], meta[index][2]))
    data["branches"][line_number] = [counts[index] for index in order]
    meta[:] = renumbered
    exceptions = data.get("branch_exceptions")
    pairs = None if exceptions is None else exceptions.get(line_number)
    if exceptions is None or pairs is None:
        return
    exceptions[line_number] = [
        (assigned[(pair[0].split("\x1f", 2)[1], pair[0].split("\x1f", 2)[2])], pair[1])
        for pair in pairs
    ]


def dropBranches(data: TestCoverage, line_number: int) -> None:
    data["branches"].pop(line_number, None)
    stored = data.get("branch_meta")
    if stored is not None:
        stored.pop(line_number, None)
    exceptions = data.get("branch_exceptions")
    if exceptions is not None:
        exceptions.pop(line_number, None)
    owners = data.get("capture_branch_owners")
    if owners is not None:
        owners.pop(line_number, None)


def dropLine(data: TestCoverage, line_number: int) -> None:
    data["lines"].pop(line_number, None)
    checksums = data.get("line_checksums")
    if checksums is not None:
        checksums.pop(line_number, None)
    dropBranches(data, line_number)


def addLists(list1: List[int], list2: List[int]) -> List[int]:
    """Add list2 onto list1 by index and return list1. list2 is not modified.

    list1 is extended with zeros when list2 is longer, so no second list is allocated.
    """
    if len(list2) > len(list1):
        list1.extend([0] * (len(list2) - len(list1)))
    for i, value in enumerate(list2):
        list1[i] += value
    return list1


def _mergeFunctionCoverage(base: TestCoverage, overlay: TestCoverage) -> None:
    base_functions = base["functions"]
    for function_name, func_cov in overlay["functions"].items():
        if function_name not in base_functions:
            base_functions[function_name] = func_cov
            continue
        existing = base_functions[function_name]
        existing["execution_count"] += func_cov["execution_count"]
        if "end_line" in func_cov and "end_line" not in existing:
            existing["end_line"] = func_cov["end_line"]
    if overlay.get("modern_functions") or base.get("modern_functions"):
        base["modern_functions"] = True


def _mergeLineChecksums(base: TestCoverage, overlay: TestCoverage, source: str) -> None:
    overlay_checksums = overlay.get("line_checksums")
    if not overlay_checksums:
        return
    base_checksums = base.setdefault("line_checksums", {})
    for line_number, checksum in overlay_checksums.items():
        existing = base_checksums.get(line_number)
        if existing is not None and existing != checksum:
            raise CoverageConflictError(
                f"Conflicting checksum for {source}:{line_number}: '{existing}' vs '{checksum}'"
            )
        base_checksums[line_number] = checksum


def _mergeSourceVersion(base: TestCoverage, overlay: TestCoverage, source: str) -> None:
    overlay_version = overlay.get("source_version")
    if overlay_version is None:
        return
    base_version = base.get("source_version")
    if base_version is not None and base_version != overlay_version:
        raise CoverageConflictError(
            f"Conflicting source version for {source}: '{base_version}' vs '{overlay_version}'"
        )
    base["source_version"] = overlay_version


def _promotedCaptureOwner(base: TestCoverage, overlay: TestCoverage, line_number: int) -> Optional[str]:
    owners = overlay.get("capture_branch_owners")
    if owners is None or line_number not in owners:
        return None
    owner = owners[line_number]
    if owner is None:
        return None
    base_owners = base.get("capture_branch_owners")
    if base_owners is None or line_number not in base_owners or base_owners[line_number] is not None:
        return None
    return owner


def _mergeBranchExceptions(base: TestCoverage, overlay: TestCoverage) -> None:
    overlay_exceptions = overlay.get("branch_exceptions")
    if not overlay_exceptions:
        return
    base_exceptions = base.get("branch_exceptions")
    if base_exceptions is None:
        base_exceptions = {}
        base["branch_exceptions"] = base_exceptions
    for line_number, pairs in overlay_exceptions.items():
        owner = _promotedCaptureOwner(base, overlay, line_number)
        incoming = [
            (_ownedBlockToken(owner, block) if owner is not None else block, branch)
            for block, branch in pairs
        ]
        stored = base_exceptions.get(line_number)
        if stored is None:
            base_exceptions[line_number] = incoming
            continue
        for pair in incoming:
            if pair not in stored:
                stored.append(pair)


def _mergeCaptureOwners(base: TestCoverage, overlay: TestCoverage) -> None:
    overlay_owners = overlay.get("capture_branch_owners")
    if not overlay_owners:
        return
    base_owners = base.get("capture_branch_owners")
    if base_owners is None:
        base["capture_branch_owners"] = dict(overlay_owners)
        return
    for line_number, owner in overlay_owners.items():
        if line_number not in base_owners:
            base_owners[line_number] = owner


def _mergeTestCoverage(base: TestCoverage, overlay: TestCoverage, source: str) -> None:
    base["lines"] = addDicts(base["lines"], overlay["lines"])
    mergeBranchCoverage(base, overlay)
    _mergeFunctionCoverage(base, overlay)
    _mergeLineChecksums(base, overlay, source)
    _mergeSourceVersion(base, overlay, source)
    _mergeBranchExceptions(base, overlay)
    _mergeCaptureOwners(base, overlay)


def _unreachableEdges(coverage: TestCoverage) -> Dict[int, Dict[Tuple[str, str, str], str]]:
    """Map each excluded edge to its canonical block token. Lines without U are absent."""
    meta = coverage.get("branch_meta")
    if meta is None:
        return {}
    unreachable: Dict[int, Dict[Tuple[str, str, str], str]] = {}
    for line_number, identities in meta.items():
        for block, branch, _evaluated in identities:
            if "U" not in block:
                continue
            flagged = _flaggedBlock(block)
            if flagged is None or flagged[1] != "U":
                continue
            unreachable.setdefault(line_number, {})[(flagged[0], flagged[2], branch)] = block
    return unreachable


def _checkBranchFlags(source: str, tests: Dict[str, TestCoverage]) -> None:
    """Reject a preserved U token that disagrees with a counted edge of the same source."""
    excluded: Dict[int, Dict[Tuple[str, str, str], str]] = {}
    for coverage in tests.values():
        for line_number, edges in _unreachableEdges(coverage).items():
            excluded.setdefault(line_number, {}).update(edges)
    if not excluded:
        return
    for coverage in tests.values():
        meta = coverage.get("branch_meta")
        for line_number, edges in excluded.items():
            identities = None if meta is None else meta.get(line_number)
            if identities is None:
                counts = coverage["branches"].get(line_number)
                if counts is None:
                    continue
                identities = [_legacyBranchIdentity(index) for index in range(len(counts))]
            for block, branch, _evaluated in identities:
                if "U" in block:
                    continue
                flagged = _flaggedBlock(block)
                if flagged is None:
                    continue
                token = edges.get((flagged[0], flagged[2], branch))
                if token is None:
                    continue
                raise CoverageConflictError(
                    f"Conflicting unreachable flag for {source}:{line_number}: '{token}' vs '{block}'"
                )


def checkSourceMetadata(report: FastcovReport) -> None:
    """Reject disagreeing versions, checksums, or unreachable flags for one source."""
    for source, tests in report["sources"].items():
        version: Optional[str] = None
        checksums: Dict[int, str] = {}
        for coverage in tests.values():
            candidate = coverage.get("source_version")
            if candidate is not None:
                if version is not None and version != candidate:
                    raise CoverageConflictError(
                        f"Conflicting source version for {source}: '{version}' vs '{candidate}'"
                    )
                version = candidate
            for line_number, checksum in coverage.get("line_checksums", {}).items():
                existing = checksums.get(line_number)
                if existing is not None and existing != checksum:
                    raise CoverageConflictError(
                        f"Conflicting checksum for {source}:{line_number}: '{existing}' vs '{checksum}'"
                    )
                checksums[line_number] = checksum
        _checkBranchFlags(source, tests)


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

            _mergeTestCoverage(base_test_data, tcov, source)


_LCOV_NUMERIC_RUN: Final = re.compile(
    r"^(?:DA:[0-9]{1,20},[0-9]{1,20}\n)+|"
    r"^(?:BRDA:([0-9]{1,20}),0,0,[0-9]{1,20}\nBRDA:\1,0,1,[0-9]{1,20}\n)+",
    re.MULTILINE,
)
_JSON_NEGATIVE_TOKEN: Final = re.compile(
    r"-(?:[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|Infinity)"
    r"(?=[ \t\r\n,}\]]|$)"
)
_DECIMAL_FIELD: Final = re.compile(r"[0-9]{1,20}")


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


def _emptyCoverage() -> TestCoverage:
    return {"functions": {}, "branches": {}, "lines": {}}


def _parseChecksummedDa(payload: str, location: str = "") -> Tuple[int, int, Optional[str]]:
    line_text, _, remainder = payload.partition(",")
    count_text, separator, checksum = remainder.partition(",")
    return int(line_text), tryParseNumber(count_text, location), checksum if separator else None


def _recordChecksummedLine(data: TestCoverage, payload: str, location: str = "") -> None:
    line_number, count, checksum = _parseChecksummedDa(payload, location)
    data["lines"][line_number] = count
    if checksum is None:
        return
    checksums = data.setdefault("line_checksums", {})
    existing = checksums.get(line_number)
    if existing is not None and existing != checksum:
        raise CoverageConflictError(
            f"Conflicting checksum for line {line_number}: '{existing}' vs '{checksum}'"
        )
    checksums[line_number] = checksum


def _appendFastBranches(data: TestCoverage, line: str) -> None:
    branches = data["branches"]
    numbers = map(
        int,
        line.replace("BRDA:", "").replace(",0,0,", " ").replace(",0,1,", " ").split(),
    )
    for line_number, first, _, second in zip(numbers, numbers, numbers, numbers):
        if line_number in branches:
            addLcovBranch(data, line_number, "0", "0", first)
            addLcovBranch(data, line_number, "0", "1", second)
        else:
            branches[line_number] = [first, second]


def _recordBranch(data: TestCoverage, payload: str, location: str = "") -> None:
    first_comma = payload.find(",")
    if first_comma == -1:
        line_number = int(payload)
        counts = data["branches"].get(line_number, [])
        block, branch, _ = _legacyBranchIdentity(len(counts))
        addLcovBranch(data, line_number, block, branch, tryParseNumber(payload, location))
        return
    second_comma = payload.find(",", first_comma + 1)
    last_comma = payload.rfind(",")
    if second_comma == -1:
        second_comma = last_comma
    line_number = int(payload[:first_comma])
    block = _canonicalBlockToken(payload[first_comma + 1:second_comma])
    branch = _canonicalBranchToken(
        payload[second_comma + 1:last_comma] if second_comma != last_comma else "0"
    )
    taken_text = payload[last_comma + 1:]
    addLcovBranch(
        data, line_number, block, branch,
        None if taken_text == "-" else tryParseNumber(taken_text, location),
    )


def _functionRecord(start_line: int, end_line: Optional[int]) -> FunctionData:
    record: FunctionData = {"start_line": start_line, "execution_count": 0}
    if end_line is not None:
        record["end_line"] = end_line
    return record


def _optionalEnd(payload: str) -> Tuple[int, Optional[int], str]:
    start_text, separator, remainder = payload.partition(",")
    end_text, end_separator, name = remainder.partition(",")
    if separator and end_separator and _DECIMAL_FIELD.fullmatch(end_text):
        return int(start_text), int(end_text), name
    return int(start_text), None, remainder


def _leaderRange(payload: str) -> Tuple[int, Optional[int]]:
    start_text, separator, remainder = payload.partition(",")
    end_text, end_separator, _ = remainder.partition(",")
    if separator and not end_separator and _DECIMAL_FIELD.fullmatch(end_text):
        return int(start_text), int(end_text)
    return int(start_text), None


def _orderBranchRows(data: TestCoverage) -> None:
    """Group one section's flagged rows by numeric block. Plain rows stay put."""
    meta_by_line = data.get("branch_meta")
    if meta_by_line is None:
        return
    for line_number, meta in meta_by_line.items():
        if not any("U" in identity[0] or identity[0][:1] in "ef" for identity in meta):
            continue
        _sortBranchLine(data["branches"][line_number], meta)


def _finishSection(
    report: FastcovReport,
    pending: TestCoverage,
    source: str,
    test_name: str,
) -> None:
    if not source:
        return
    _orderBranchRows(pending)
    tests = report["sources"].setdefault(source, {})
    current = tests.get(test_name)
    if current is None:
        tests[test_name] = pending
        return
    _mergeTestCoverage(current, pending, source)


def parseInfo(path: str) -> FastcovReport:
    """Parse an lcov .info file into fastcov json."""
    fastcov_json: FastcovReport = {"sources": {}}
    current_test_name = ""
    current_sf = ""
    section_test_name = ""
    pending: Optional[TestCoverage] = None
    function_leaders: Dict[str, Tuple[int, Optional[int]]] = {}

    with open(path) as f:
        first_block = True
        for is_numeric_run, raw_line in _iterInfoRuns(f):
            if first_block and raw_line.startswith("\ufeff"):
                raw_line = raw_line.lstrip("\ufeff")
            first_block = False
            if is_numeric_run:
                if pending is None:
                    continue
                if raw_line.startswith("DA:"):
                    numbers = map(int, raw_line.replace("DA:", "").replace(",", " ").split())
                    pending["lines"].update(zip(numbers, numbers))
                else:
                    _appendFastBranches(pending, raw_line)
                continue
            line = raw_line.strip()
            if line.startswith("DA:"):
                if pending is not None:
                    _recordChecksummedLine(pending, line[3:], f"{path}:{line}")
            elif line.startswith("BRDA:"):
                if pending is not None:
                    _recordBranch(pending, line[5:], f"{path}:{line}")
            elif line.startswith("TN:"):
                current_test_name = line[3:]
            elif line.startswith(("SF:", "KF:")):
                if pending is not None:
                    _finishSection(fastcov_json, pending, current_sf, section_test_name)
                current_sf = line[3:]
                section_test_name = current_test_name
                pending = _emptyCoverage()
                function_leaders = {}
            elif line.startswith("VER:"):
                if pending is not None:
                    pending["source_version"] = line[4:]
            elif line.startswith("FNL:"):
                if pending is None:
                    continue
                index, _, payload = line[4:].partition(",")
                function_leaders[index] = _leaderRange(payload)
                pending["modern_functions"] = True
            elif line.startswith("FNA:"):
                if pending is None or not line[4:]:
                    continue
                index, _, remainder = line[4:].partition(",")
                count_text, separator, name = remainder.partition(",")
                if not separator or index not in function_leaders:
                    continue
                start_line, end_line = function_leaders[index]
                previous = pending["functions"].get(name)
                if previous is None:
                    pending["functions"][name] = _functionRecord(start_line, end_line)
                elif end_line is not None and "end_line" not in previous:
                    previous["end_line"] = end_line
                pending["functions"][name]["execution_count"] += tryParseNumber(
                    count_text, f"{path}:{line}"
                )
                pending["modern_functions"] = True
            elif line.startswith("FN:"):
                if pending is None:
                    continue
                start_line, end_line, function_name = _optionalEnd(line[3:])
                if not function_name:
                    continue
                previous = pending["functions"].get(function_name)
                record = _functionRecord(start_line, end_line)
                if previous is not None:
                    record["execution_count"] = previous["execution_count"]
                pending["functions"][function_name] = record
            elif line.startswith("FNDA:"):
                if pending is None:
                    continue
                count_text, separator, function_name = line[5:].partition(",")
                if not separator or function_name not in pending["functions"]:
                    continue
                pending["functions"][function_name]["execution_count"] += tryParseNumber(
                    count_text, f"{path}:{line}"
                )
            elif line == "end_of_record":
                if pending is not None:
                    _finishSection(fastcov_json, pending, current_sf, section_test_name)
                pending = None
                function_leaders = {}
        if pending is not None:
            _finishSection(fastcov_json, pending, current_sf, section_test_name)

    checkSourceMetadata(fastcov_json)
    return fastcov_json


def _jsonBranchExceptions(raw: object) -> Dict[int, List[Tuple[str, str]]]:
    if not isinstance(raw, dict):
        return {}
    normalized: Dict[int, List[Tuple[str, str]]] = {}
    for line_key, pairs in raw.items():
        identities: List[Tuple[str, str]] = []
        if isinstance(pairs, list):
            for pair in pairs:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    identities.append((
                        _canonicalBlockToken(str(pair[0])),
                        _canonicalBranchToken(str(pair[1])),
                    ))
        normalized[int(line_key)] = identities
    return normalized


def _jsonBranchMeta(raw: object) -> Tuple[Dict[int, List[BranchIdentity]], Set[int]]:
    if not isinstance(raw, dict):
        return {}, set()
    normalized: Dict[int, List[BranchIdentity]] = {}
    folded_lines: Set[int] = set()
    for line_key, rows in raw.items():
        identities: List[BranchIdentity] = []
        changed = False
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, (list, tuple)) and len(row) == 3 and isinstance(row[2], bool):
                    block = str(row[0])
                    branch = str(row[1])
                    canonical_block = _canonicalBlockToken(block) if _maybePadded(block) else block
                    canonical_branch = _canonicalBranchToken(branch) if _maybePadded(branch) else branch
                    changed = changed or canonical_block is not block or canonical_branch is not branch
                    identities.append((canonical_block, canonical_branch, row[2]))
        line_number = int(line_key)
        normalized[line_number] = identities
        if changed:
            folded_lines.add(line_number)
    return normalized, folded_lines


def _coalesceBranchRows(counts: List[int], meta: List[BranchIdentity]) -> Tuple[List[int], List[BranchIdentity]]:
    """Fold one imported line's canonical duplicates. A dash yields to a counted hit."""
    folded_counts: List[int] = []
    folded_meta: List[BranchIdentity] = []
    positions: Dict[Tuple[str, str], int] = {}
    for index, identity in enumerate(meta):
        key = (identity[0], identity[1])
        stored = positions.get(key)
        if stored is None:
            positions[key] = len(folded_counts)
            folded_counts.append(counts[index])
            folded_meta.append(identity)
            continue
        if not identity[2]:
            continue
        existing = folded_meta[stored]
        folded_counts[stored] = counts[index] if not existing[2] else folded_counts[stored] + counts[index]
        folded_meta[stored] = (existing[0], existing[1], True)
    return folded_counts, folded_meta


def _rejectNegativeJsonCounts(report: FastcovReport, path: str) -> None:
    for source, tests in report["sources"].items():
        for test_name, coverage in tests.items():
            for line_number, count in coverage["lines"].items():
                if isinstance(count, (int, float)) and count < 0:
                    raise NegativeCoverageCountError(
                        f"Negative line coverage count {count} in {path} at "
                        f"{source}:{line_number}"
                    )
            for line_number, counts in coverage["branches"].items():
                branch_counts = counts if isinstance(counts, list) else [counts]
                for branch_number, count in enumerate(branch_counts):
                    if isinstance(count, (int, float)) and count < 0:
                        raise NegativeCoverageCountError(
                            f"Negative branch coverage count {count} in {path} at "
                            f"{source}:{line_number} branch {branch_number}"
                        )
            for function_name, function in coverage["functions"].items():
                if isinstance(function, dict):
                    function_count = function.get("execution_count")
                    if isinstance(function_count, (int, float)) and function_count < 0:
                        raise NegativeCoverageCountError(
                            f"Negative function coverage count {function_count} in {path} at "
                            f"{source}:{test_name} function '{function_name}'"
                        )


def convertKeysToInt(report: FastcovReport) -> None:
    for source in report["sources"].keys():
        for test_name in report["sources"][source].keys():
            report_data = report["sources"][source][test_name]
            report_data["lines"] = {int(k): v for k, v in report_data["lines"].items()}
            report_data["branches"] = {int(k): v for k, v in report_data["branches"].items()}
            checksums = report_data.get("line_checksums")
            if checksums is not None:
                report_data["line_checksums"] = {int(k): v for k, v in checksums.items()}
            raw_meta = report_data.get("branch_meta")
            if raw_meta is not None:
                meta, folded_lines = _jsonBranchMeta(raw_meta)
                if folded_lines:
                    branches = report_data["branches"]
                    for line_number in folded_lines:
                        counts = branches.get(line_number)
                        identities = meta.get(line_number)
                        if not isinstance(counts, list) or identities is None or len(counts) != len(identities):
                            continue
                        branches[line_number], meta[line_number] = _coalesceBranchRows(counts, identities)
                report_data["branch_meta"] = meta
            raw_exceptions = report_data.get("branch_exceptions")
            if raw_exceptions is not None:
                report_data["branch_exceptions"] = _jsonBranchExceptions(raw_exceptions)


def parseAndCombine(paths: List[str]) -> FastcovReport:
    base_report: Optional[FastcovReport] = None

    for path in paths:
        if path.endswith(".json"):
            with open(path) as f:
                raw_json = f.read()
            has_negative_token = _JSON_NEGATIVE_TOKEN.search(raw_json) is not None
            report = cast(FastcovReport, json.loads(raw_json))
            del raw_json
            # JSON keys are strings; .info keys are parsed as ints.
            if has_negative_token:
                _rejectNegativeJsonCounts(report, path)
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
    checkSourceMetadata(base_report)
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
    try:
        if args.combine:
            fastcov_json = getCombineCoverage(args)
            skip_exclusion_markers = not args.scan_exclusion_markers
        else:
            fastcov_json = getGcovCoverage(args)
            skip_exclusion_markers = args.skip_exclusion_markers
    except CoverageConflictError as error:
        logging.error("%s", error)
        sys.exit(1)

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
