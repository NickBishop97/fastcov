#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Convert fastcov 1.16 lcov tracefiles into Cobertura XML for GitLab 19.3.

    fastcov -b -l -o coverage.info
    python3 fastcov_lcov_to_cobertura.py -i coverage.info -o coverage.xml --root "$CI_PROJECT_DIR"

Requires Python 3.9+, standard library only.

Why this exists
---------------
GitLab 19.3 registers exactly two coverage parsers (lib/gitlab/ci/parsers.rb):
``cobertura`` and ``jacoco``.  fastcov 1.16 can only emit its own JSON or an
lcov ``.info`` tracefile.  Neither side speaks the other's format, so the
report has to be translated.

What GitLab actually reads
--------------------------
Everything below was read off GitLab v19.3.3-ee, not guessed.  The Cobertura
SAX handler (lib/gitlab/ci/parsers/coverage/documents/cobertura_document.rb)
looks at precisely three things:

  * ``<class filename="...">``   - the repo-relative path,
  * ``<line number="N" hits="H">`` - integers only,
  * ``<source>``                 - optional path prefixes, capped at 100.

Every other attribute in a Cobertura report - ``line-rate``, ``branch-rate``,
``condition-coverage``, ``complexity``, ``timestamp``, ``<method>`` names,
package names - is parsed by nothing.  This script still writes them so the
output is valid coverage-04 for other consumers (pycobertura, Jenkins,
SonarQube), but none of it affects what GitLab shows.

Consequences that shaped this script:

1. ``number`` and ``hits`` go through Ruby's ``Integer()``, and a single bad
   value raises ``InvalidLineInformationError`` which discards the *entire*
   report.  Ruby's ``Integer()`` also honours base prefixes, so a zero-padded
   ``number="010"`` would silently parse as 8.  Every integer written here is
   an unpadded decimal, and non-integer input is repaired or dropped at parse
   time rather than passed through.

2. Malformed XML raises ``InvalidXMLError``, again discarding the whole
   report.  Attribute values are escaped, and characters illegal in XML 1.0
   (including lone surrogates from odd filesystem encodings) are replaced with
   U+FFFD.

3. ``determine_filename`` returns the ``filename`` attribute verbatim when no
   ``<source>`` element was collected.  That is the only deterministic mode:
   emit repo-root-relative paths and no ``<sources>``.  This script therefore
   omits ``<sources>`` by default.  ``--source`` opts back in for non-GitLab
   consumers; if you use it, note that GitLab then requires each
   ``source``+``filename`` candidate to exist in the worktree, drops classes
   that do not match, and - because ``parsed_lines`` is only reset on a
   *successful* ``</class>`` - leaks the dropped class's lines into the next
   class that does match.  Unresolvable paths thus corrupt neighbouring files,
   which is a second reason to leave ``<sources>`` out.

4. ``<source>`` entries only contribute anything if they look like
   ``<CI_BUILDS_DIR>/<PROJECT_FULL_PATH>/...``; GitLab keeps the remainder
   after the project path.  Only the first 100 are tried per class.

5. ``CoverageReport#add_file`` *sums* hits when the same filename appears in
   more than one ``<class>``.  This script merges per file first so a line is
   written exactly once, which keeps the report honest if GitLab also merges
   it with reports from other jobs.

6. GitLab's ``start_element`` matches ``<line>`` anywhere inside a ``<class>``,
   including inside ``<methods>``.  Emitting Cobertura ``<method>`` elements
   therefore injects extra line entries - a function's declaration line, which
   gcov need not have instrumented - into GitLab's line map.  ``<methods>`` is
   written empty by default for that reason; ``--methods`` is available for
   other tools and warns.  A function whose start line is unknown gets an empty
   ``<lines/>`` rather than a guessed line number.

7. The documented "10 MiB per Cobertura file" has no per-file check behind it
   in 19.3; the enforced ceiling is on the *merged* JSON instead.  See Scale
   below.  The 100 ``<source>`` node cap is real but moot here, since this
   script emits no ``<sources>``.

   GitLab does accept several coverage files per job - they are stored as one
   gzip multistream archive and every blob is parsed into one report - so a
   wildcard ``path:`` works if you produce several reports.  Writing this one
   report in pieces would not help anything, so there is no option for it.

8. Annotations appear only on files in the merge request diff, only after the
   pipeline completes, and ``coverage_report`` never produces a percentage.
   For the MR widget percentage use the separate ``coverage:`` keyword with
   ``--summary`` (see README).

fastcov 1.16 specifics handled here
-----------------------------------
* ``SF:`` paths are always absolute - fastcov builds them with
  ``os.path.abspath`` - so relativising against the repo root is mandatory,
  not cosmetic.  ``os.path.abspath`` does not resolve symlinks; if the build
  tree is reached through one, use ``--realpath`` or ``--strip-prefix``.
* fastcov writes one ``TN:``/``SF:`` block per test name per source file, so
  the same file legitimately appears several times in one tracefile.  Line
  hits and branch counts are summed across blocks, matching ``lcov -a``.
* ``FN:``/``FNDA:`` names are gcov's mangled symbols and may contain commas,
  so they are split from the correct end.  ``FN:start,end,name`` from lcov 2.x
  is accepted too.
* fastcov writes ``BRDA`` taken counts as integers; lcov's ``-`` (block never
  entered) is accepted and counted as an untaken branch.
* ``DA:line,hits,checksum`` from ``lcov --checksum`` is accepted.
* ``LF/LH/BRF/BRH/FNF/FNH`` totals are ignored and recomputed, since they can
  disagree with the records they summarise.
* Malformed records are tallied and skipped rather than fatal, so a truncated
  tracefile still converts.  That covers ``inf`` and ``nan`` counts, which
  ``int()`` rejects with two different exception types.
* A leading UTF-8 BOM is stripped before it can corrupt the first record, and
  CRLF tracefiles are accepted.
* The same tracefile passed twice is read once; different tracefiles are merged
  by summing.
* A Windows absolute ``SF:`` path (``C:\\build\\a.cpp``) is recognised as
  absolute even though ``posixpath.isabs`` says otherwise, so it obeys
  ``--outside-root`` instead of masquerading as a repo-relative path.  A
  drive-letter ``--root`` works on such a tracefile, and ``--strip-prefix`` is
  an alternative; ``--realpath`` leaves these paths alone, since it could only
  resolve POSIX ones.
* Two paths differing only in characters XML cannot carry would collapse onto
  one ``filename`` when sanitised, and GitLab sums duplicate filenames, so they
  are merged on the sanitised spelling and the merge is reported.
* Bad paths fail cleanly on both sides: a directory or unreadable file given to
  ``-i``, an unknown ``--encoding``, and an output path that is a directory,
  sits under a file, or is read-only all produce an error and exit 1 rather than
  a traceback.

Scale
-----
Linear in records.  1024 files with ~189k ``DA`` and ~119k ``BRDA`` records
convert in about 0.6 s and 85 MB on CPython 3.9, producing ~10.4 MB of XML.

The XML size is not the constraint.  No per-XML-file size check exists in
v19.3.3-ee: the upload is gzipped (~0.7 MB for that tree) against a plan limit
that defaults to unlimited on self-managed, and the decompressed guard is 4 GB.
The one hard ceiling is ``Ci::PipelineArtifact::FILE_SIZE_LIMIT`` = 10 MB,
validated on the JSON of the *merged* report for the whole pipeline - about
1.7 MB for that tree.  Because every report in the pipeline is merged before
that check, splitting a report into pieces cannot get under it, and neither can
``--compact`` or ``--no-branches`` since the JSON holds only paths and line
hits.  Only fewer files or lines do: ``--exclude``, or ``-e`` in fastcov.
``estimated_gitlab_payload_bytes`` reports that number on every run.
"""

import argparse
import codecs
import fnmatch
import io
import json
import os
import posixpath
import re
import sys
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

TOOL_NAME = "fastcov_lcov_to_cobertura"
TOOL_VERSION = "1.5.0"

COBERTURA_DTD = "http://cobertura.sourceforge.net/xml/coverage-04.dtd"

# LCOV 2.x block grammar: optional e/f type, then U plus a decimal block id for an unreachable edge.
_TYPED_BLOCK = re.compile(r"^([ef])?(U)?([0-9]+)$")
COBERTURA_FORMAT_VERSION = "2.0.3"

GITLAB_MAX_SOURCES = 100

# The one hard, code-enforced ceiling: Ci::PipelineArtifact::FILE_SIZE_LIMIT =
# 10.megabytes, validated on the JSON of the *merged* coverage report for the
# whole pipeline.  Exceeding it means no coverage artifact and no annotations.
GITLAB_PIPELINE_ARTIFACT_LIMIT = 10 * 1024 * 1024

# Warn when a report lands this close to the ceiling.
_NEAR_LIMIT_FRACTION = 0.9

# XML 1.0 forbids everything outside these ranges; lone surrogates included.
# Built from code points so the pattern carries no backslash escapes.
_XML_LEGAL_RANGES = (
    (0x09, 0x09), (0x0A, 0x0A), (0x0D, 0x0D),
    (0x20, 0xD7FF), (0xE000, 0xFFFD), (0x10000, 0x10FFFF),
)
_REPLACEMENT_CHAR = chr(0xFFFD)

# lcov 2.x writes FN:<start>,<end>,<name>; no demangled name starts with
# digits followed by a comma, so this reliably tells the two layouts apart.
_FN_END_LINE_RE = re.compile(r"\A[0-9]+,(.+)\Z", re.S)

# posixpath.isabs says False for "C:/build/a.cpp", which would make a Windows
# absolute path look repo-relative.  Requiring a separator (or end of string)
# after the drive letter leaves a Linux file genuinely named "C:foo" alone.
_WINDOWS_DRIVE_RE = re.compile(r"\A[A-Za-z]:(?:/|\Z)")
_XML_ILLEGAL_RE = re.compile(
    "[^" + "".join(chr(lo) + "-" + chr(hi) for lo, hi in _XML_LEGAL_RANGES) + "]"
)


# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------


class Reporter:
    """stderr logging plus deduplicated warning counters."""

    def __init__(self, verbose: bool = False, quiet: bool = False) -> None:
        self.verbose = verbose
        self.quiet = quiet
        self.counts: Dict[str, int] = {}
        self.samples: Dict[str, str] = {}
        self.fatal: Optional[str] = None

    def debug(self, msg: str) -> None:
        if self.verbose:
            sys.stderr.write("debug: %s\n" % msg)

    def info(self, msg: str) -> None:
        if not self.quiet:
            sys.stderr.write("%s\n" % msg)

    def warn(self, msg: str) -> None:
        sys.stderr.write("warning: %s\n" % msg)

    def fail(self, msg: str) -> None:
        if self.fatal is None:
            self.fatal = msg
            sys.stderr.write("error: %s\n" % msg)

    def tally(self, kind: str, sample: str = "", count: int = 1) -> None:
        """Count a recurring problem instead of printing it thousands of times."""
        self.counts[kind] = self.counts.get(kind, 0) + count
        if sample and kind not in self.samples:
            self.samples[kind] = sample

    def flush_tallies(self) -> None:
        for kind in sorted(self.counts):
            sample = self.samples.get(kind)
            suffix = " (e.g. %s)" % sample if sample else ""
            self.warn("%s: %d%s" % (kind, self.counts[kind], suffix))


# --------------------------------------------------------------------------
# lcov model
# --------------------------------------------------------------------------


class FileCoverage:
    """Merged coverage for one source file, keyed the way lcov keys it."""

    __slots__ = ("lines", "branches", "functions", "excluded", "revision", "checksums")

    def __init__(self) -> None:
        # line number -> summed hits
        self.lines: Dict[int, int] = {}
        # line number -> {(block, branch) -> summed taken count}
        self.branches: Dict[int, Dict[Tuple[str, str], int]] = {}
        self.excluded: Set[Tuple[int, str, str]] = set()
        self.revision = ""
        self.checksums: Optional[Dict[int, str]] = None
        # mangled name -> [start_line, summed execution count]
        self.functions: Dict[str, List[int]] = {}

    def note_revision(self, revision: str, source: str, reporter: Reporter) -> None:
        if revision:
            if self.revision and self.revision != revision:
                reporter.fail("source revision mismatch at %s (%s vs %s)"
                              % (source, self.revision, revision))
            else:
                self.revision = revision

    def note_checksum(self, number: int, checksum: str, source: str, reporter: Reporter) -> None:
        if self.checksums is None:
            self.checksums = {}
        existing = self.checksums.get(number)
        if existing is not None and existing != checksum:
            reporter.fail("source checksum mismatch at %s:%d (%s vs %s)"
                          % (source, number, existing, checksum))
        else:
            self.checksums[number] = checksum

    def merge_metadata(self, other: "FileCoverage", source: str, reporter: Reporter) -> None:
        """Apply the metadata compatibility checks to a coalesced source."""
        self.note_revision(other.revision, source, reporter)
        if other.checksums:
            for number, checksum in other.checksums.items():
                self.note_checksum(number, checksum, source, reporter)

    def add_line(self, number: int, hits: int) -> None:
        self.lines[number] = self.lines.get(number, 0) + hits

    def add_branch(self, number: int, block: str, branch: str, taken: int) -> None:
        per_line = self.branches.setdefault(number, {})
        key = (block, branch)
        per_line[key] = per_line.get(key, 0) + taken

    def note_excluded(self, number: int, block: str, branch: str) -> bool:
        """Remember an excluded edge. False when that same edge is already counted."""
        if (block, branch) in self.branches.get(number, {}):
            return False
        self.excluded.add((number, block, branch))
        return True

    def exclusion_conflict(self, number: int, block: str, branch: str) -> bool:
        return (number, block, branch) in self.excluded

    def add_function(self, name: str, start_line: Optional[int], hits: Optional[int]) -> None:
        entry = self.functions.setdefault(name, [0, 0])
        if start_line is not None:
            entry[0] = start_line
        if hits is not None:
            entry[1] += hits

    def prune_orphan_branches(self) -> int:
        """Drop BRDA records whose line has no DA record.

        Cobertura can only hang branch data off a ``<line>``, and inventing
        that line would make GitLab annotate code gcov never instrumented.
        """
        orphans = [number for number in self.branches if number not in self.lines]
        for number in orphans:
            del self.branches[number]
        return len(orphans)

    def line_totals(self) -> Tuple[int, int]:
        covered = 0
        for hits in self.lines.values():
            if hits > 0:
                covered += 1
        return len(self.lines), covered

    def branch_totals(self) -> Tuple[int, int]:
        total = 0
        covered = 0
        for per_line in self.branches.values():
            for taken in per_line.values():
                total += 1
                if taken > 0:
                    covered += 1
        return total, covered

    def function_totals(self) -> Tuple[int, int]:
        covered = 0
        for _, hits in self.functions.values():
            if hits > 0:
                covered += 1
        return len(self.functions), covered


def _parse_count(raw: str, reporter: Reporter) -> Optional[int]:
    """Parse an lcov execution count into a non-negative int, or None.

    gcov can emit counts in scientific notation and, on some versions,
    negative counts.  Both are repaired here: passing either through to the
    XML would make GitLab reject the whole report (non-integer ``hits``) or
    misreport coverage.  ``inf`` and ``nan`` are rejected outright - int()
    raises OverflowError on the former and ValueError on the latter.
    """
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text, 10)
    except ValueError:
        try:
            value = int(float(text))
        except (ValueError, OverflowError):
            reporter.tally("unparsable counts ignored", text)
            return None
        reporter.tally("non-integer counts rounded", text)
    if value < 0:
        reporter.tally("negative counts clamped to 0", text)
        return 0
    return value


def _parse_line_number(raw: str, reporter: Reporter) -> Optional[int]:
    text = raw.strip()
    try:
        value = int(text, 10)
    except ValueError:
        reporter.tally("unparsable line numbers ignored", text)
        return None
    if value <= 0:
        reporter.tally("non-positive line numbers ignored", text)
        return None
    return value


def parse_lcov_file(
    path: str,
    files: Dict[str, FileCoverage],
    reporter: Reporter,
    encoding: str = "utf-8",
) -> None:
    """Parse one lcov tracefile, merging records into ``files`` by SF path."""
    # surrogateescape keeps odd filesystem encodings readable; the XML writer
    # sanitises whatever comes through.  stdin is re-wrapped rather than used
    # directly so its strict locale decoder cannot abort the run.
    if path == "-":
        stream = io.TextIOWrapper(sys.stdin.buffer, encoding=encoding,
                                  errors="surrogateescape") \
            if hasattr(sys.stdin, "buffer") else sys.stdin
        close = False
    else:
        stream = open(path, "r", encoding=encoding, errors="surrogateescape")
        close = True

    current: Optional[FileCoverage] = None
    current_sf = ""
    test_name = ""
    records = 0
    first_line = True
    test_names: List[str] = []
    function_lines: Dict[int, Optional[int]] = {}

    try:
        for raw_line in stream:
            if first_line:
                # A tool that wrote a BOM would otherwise corrupt the first
                # record, which for fastcov output is TN: but need not be.
                raw_line = raw_line.lstrip("﻿")
                first_line = False
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            if line == "end_of_record":
                current = None
                current_sf = ""
                continue

            # partition, not split, so a Windows SF: path keeps its drive colon.
            head, separator, rest = line.partition(":")
            if not separator:
                reporter.tally("unrecognised tracefile lines ignored", line[:60])
                continue

            if head == "TN":
                test_name = rest.strip()
                if test_name and test_name not in test_names:
                    test_names.append(test_name)
                continue

            if head == "SF":
                function_lines = {}
                current_sf = rest.strip()
                if not current_sf:
                    reporter.tally("empty SF records ignored")
                    current = None
                    continue
                current = files.get(current_sf)
                if current is None:
                    current = FileCoverage()
                    files[current_sf] = current
                records += 1
                continue

            if current is None:
                # Records outside an SF block cannot be attributed to a file.
                reporter.tally("records before any SF ignored", line[:60])
                continue

            if head == "DA":
                fields = rest.split(",")
                if len(fields) < 2:
                    reporter.tally("malformed DA records ignored", line[:60])
                    continue
                number = _parse_line_number(fields[0], reporter)
                hits = _parse_count(fields[1], reporter)
                if number is None or hits is None:
                    continue
                if len(fields) > 2:
                    checksum = fields[2].strip()
                    if checksum:
                        current.note_checksum(number, checksum, current_sf, reporter)
                current.add_line(number, hits)

            elif head == "BRDA":
                first, separator, remainder = rest.partition(",")
                block, separator2, remainder = remainder.partition(",")
                branch, separator3, taken_raw = remainder.rpartition(",")
                if not separator or not separator2 or not separator3:
                    reporter.tally("malformed BRDA records ignored", line[:60])
                    continue
                number = _parse_line_number(first, reporter)
                if number is None:
                    continue
                block = block.strip()
                typed = _TYPED_BLOCK.fullmatch(block)
                if typed is not None:
                    kind, excluded, block_digits = typed.groups()
                    block = (kind or "") + (block_digits.lstrip("0") or "0")
                else:
                    excluded = None
                    block_id = _parse_count(block, reporter)
                    if block_id is None:
                        reporter.tally("malformed BRDA records ignored", line[:60])
                        continue
                    block = str(block_id)
                branch = branch.strip()
                if not branch:
                    reporter.tally("malformed BRDA records ignored", line[:60])
                    continue
                if branch.isascii() and branch.isdecimal():
                    branch = branch.lstrip("0") or "0"
                taken_raw = taken_raw.strip()

                if taken_raw == "-":
                    # lcov: the enclosing block was never entered.
                    taken = 0
                else:
                    parsed = _parse_count(taken_raw, reporter)
                    if parsed is None:
                        continue
                    taken = parsed
                if excluded:
                    if not current.note_excluded(number, block, branch):
                        reporter.fail(
                            "BRDA exclusion mismatch at %s:%d block %s branch %s"
                            % (current_sf, number, block, branch)
                        )
                    continue
                if current.exclusion_conflict(number, block, branch):
                    reporter.fail(
                        "BRDA exclusion mismatch at %s:%d block %s branch %s"
                        % (current_sf, number, block, branch)
                    )
                current.add_branch(number, block, branch, taken)

            elif head == "FNL":
                fields = rest.split(",")
                if len(fields) < 2:
                    reporter.tally("malformed FNL records ignored", line[:60])
                    continue
                index = _parse_count(fields[0], reporter)
                start = _parse_line_number(fields[1], reporter)
                if index is None or start is None:
                    continue
                function_lines[index] = start

            elif head == "FNA":
                index_text, separator, remainder = rest.partition(",")
                if not separator:
                    reporter.tally("malformed FNA records ignored", line[:60])
                    continue
                index = _parse_count(index_text, reporter)
                count_text, separator, name = remainder.partition(",")
                if index is None or not separator or index not in function_lines:
                    reporter.tally("malformed FNA records ignored", line[:60])
                    continue
                hits = _parse_count(count_text, reporter)
                name = name.strip()
                if hits is None or not name:
                    continue
                current.add_function(name, function_lines[index], hits)

            elif head == "FN":
                # fastcov 1.16: FN:<start>,<name>.  lcov 2.x: FN:<start>,<end>,<name>.
                # Demangled names contain commas, so split on the *first* comma
                # the way lcov's own reader does, then peel off an end line only
                # if what follows looks like one.  Splitting from the right would
                # cut "void f<int, char>(int)" in half.
                first, sep, remainder = rest.partition(",")
                if not sep:
                    reporter.tally("malformed FN records ignored", line[:60])
                    continue
                start = _parse_line_number(first, reporter)
                end_match = _FN_END_LINE_RE.match(remainder)
                name = (end_match.group(1) if end_match else remainder).strip()
                if not name:
                    reporter.tally("unnamed FN records ignored", line[:60])
                    continue
                current.add_function(name, start, None)

            elif head == "FNDA":
                count_text, sep, name = rest.partition(",")
                if not sep:
                    reporter.tally("malformed FNDA records ignored", line[:60])
                    continue
                hits = _parse_count(count_text, reporter)
                name = name.strip()
                if not name or hits is None:
                    continue
                current.add_function(name, None, hits)

            elif head == "VER":
                revision = rest.strip()
                if revision:
                    current.note_revision(revision, current_sf, reporter)
                if reporter.fatal:
                    continue

            elif head in ("LF", "LH", "BRF", "BRH", "FNF", "FNH"):
                # Redundant summaries (recomputed).
                continue

            else:
                reporter.tally("unrecognised tracefile lines ignored", line[:60])
    finally:
        if close:
            stream.close()

    reporter.debug("%s: %d SF records, test names: %s"
                   % (path, records, ", ".join(test_names) or "(none)"))


# --------------------------------------------------------------------------
# path mapping
# --------------------------------------------------------------------------


def posixify(path: str) -> str:
    return path.replace("\\", "/")


def normalise_root(root: str, realpath: bool) -> str:
    expanded = posixify(os.path.expanduser(root))
    if _WINDOWS_DRIVE_RE.match(expanded):
        # abspath would read "C:/build" as relative and prepend the cwd, while
        # PathMapper.map treats such a path as absolute.  Normalise lexically so
        # the two agree; realpath cannot resolve a Windows path here anyway.
        return posixpath.normpath(expanded).rstrip("/")
    absolute = os.path.realpath(expanded) if realpath else os.path.abspath(expanded)
    return posixify(absolute).rstrip("/")


class PathMapper:
    """Turn fastcov's absolute SF paths into repo-root-relative paths."""

    def __init__(
        self,
        root: str,
        strip_prefixes: Sequence[str],
        outside_root: str,
        realpath: bool,
        reporter: Reporter,
    ) -> None:
        self.root = root
        # Longest first so the most specific prefix wins.
        self.strip_prefixes = sorted(
            (posixify(p).rstrip("/") for p in strip_prefixes if p.strip()),
            key=len,
            reverse=True,
        )
        self.outside_root = outside_root
        self.realpath = realpath
        self.reporter = reporter
        # Counted rather than collected: a tracefile full of system headers
        # would otherwise retain every one of those strings.
        self.dropped = 0
        self.dropped_sample = ""

    def map(self, source_file: str) -> Optional[str]:
        path = posixify(source_file.strip())
        if not path:
            return None

        for prefix in self.strip_prefixes:
            if path == prefix:
                return None
            if path.startswith(prefix + "/"):
                path = path[len(prefix) + 1:]
                break

        if posixpath.isabs(path) or _WINDOWS_DRIVE_RE.match(path):
            if self.realpath and posixpath.isabs(path):
                # Only a genuine POSIX path can be resolved here; realpath on a
                # Windows path would prepend the cwd and corrupt it.
                path = posixify(os.path.realpath(path))
            path = posixpath.normpath(path)
            if path == self.root:
                return None
            if path.startswith(self.root + "/"):
                relative = path[len(self.root) + 1:]
            else:
                return self._outside(source_file)
        else:
            relative = posixpath.normpath(path)

        if relative in (".", "..") or relative.startswith("../") or posixpath.isabs(relative):
            # A path GitLab could never match against a repository blob.
            return self._outside(source_file)
        return relative

    def _outside(self, source_file: str) -> Optional[str]:
        if self.outside_root == "error":
            raise SystemExit(
                "error: %s is outside --root %s; pass --strip-prefix, fix --root, "
                "or use --outside-root drop" % (source_file, self.root)
            )
        if self.outside_root == "keep":
            self.reporter.tally("paths kept outside the repo root", source_file)
            return posixify(source_file).lstrip("/")
        self.dropped += 1
        if not self.dropped_sample:
            self.dropped_sample = source_file
        return None


def wanted(relative: str, includes: Sequence[str], excludes: Sequence[str]) -> bool:
    if includes:
        if not any(fnmatch.fnmatch(relative, pattern) for pattern in includes):
            return False
    for pattern in excludes:
        if fnmatch.fnmatch(relative, pattern):
            return False
    return True


# --------------------------------------------------------------------------
# XML serialisation
# --------------------------------------------------------------------------


def sanitise(text: str) -> str:
    """Drop characters XML 1.0 cannot represent (Nokogiri rejects the report)."""
    return _XML_ILLEGAL_RE.sub(_REPLACEMENT_CHAR, text)


def escape_attr(value: str) -> str:
    """Escape an attribute value, always double-quoted."""
    out = sanitise(value)
    out = out.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    out = out.replace('"', "&quot;")
    # Keep the payload on one line so the SAX stream stays predictable.
    out = out.replace("\r", "&#13;").replace("\n", "&#10;").replace("\t", "&#9;")
    return '"%s"' % out


def rate(total: int, covered: int) -> str:
    """Cobertura rates are plain decimals; never emit nan or exponents."""
    if total <= 0:
        return "%.4f" % 0.0
    return "%.4f" % (float(covered) / float(total))


def percent(total: int, covered: int) -> float:
    if total <= 0:
        return 0.0
    return 100.0 * float(covered) / float(total)


class ClassChunk:
    """One serialised ``<class>`` element and its totals."""

    __slots__ = ("relative", "package", "xml", "lines_valid",
                 "lines_covered", "branches_valid", "branches_covered")

    def __init__(self, relative: str, package: str, xml: str, lines_valid: int,
                 lines_covered: int, branches_valid: int, branches_covered: int) -> None:
        self.relative = relative
        self.package = package
        self.xml = xml
        self.lines_valid = lines_valid
        self.lines_covered = lines_covered
        self.branches_valid = branches_valid
        self.branches_covered = branches_covered


def estimated_gitlab_payload_bytes(merged: Dict[str, FileCoverage]) -> int:
    """Estimate the JSON GitLab stores after merging every coverage report.

    That JSON, not the XML, is what hits a hard 10 MB ceiling
    (Ci::PipelineArtifact::FILE_SIZE_LIMIT).  GitLab builds it by dumping the
    merged report's instance values, giving

        {"files":{"<path>":{"<line>":<hits>,...},...}}

    with line numbers stringified.  Only paths and line hits survive: branch
    data, indentation, rates and method names cost nothing here, which is why
    --compact and --no-branches shrink the XML but not this.

    Path keys are sized with ensure_ascii=False, because Ruby's JSON.generate
    emits raw UTF-8 rather than \\uXXXX escapes (checked against ruby 3.3.8),
    and through sanitise() because that is the spelling the XML carries - which
    also keeps a lone surrogate from an odd filesystem encoding encodable.
    """
    total = len('{"files":{}}')
    for index, (path, coverage) in enumerate(merged.items()):
        if index:
            total += 1                              # comma between files
        key = json.dumps(sanitise(path), ensure_ascii=False).encode("utf-8")
        total += len(key) + 1 + 2                   # "path":{}
        entries = 0
        for number, hits in coverage.lines.items():
            # "<number>":<hits>
            entries += len(str(number)) + 3 + len(str(hits)) + 1
        if entries:
            total += entries - 1                    # no trailing comma
    return total


def package_name(relative: str) -> str:
    directory = posixpath.dirname(relative)
    return directory.replace("/", ".") if directory else ""


def build_class_chunk(
    relative: str,
    coverage: FileCoverage,
    emit_branches: bool,
    emit_methods: bool,
    indent: bool,
) -> ClassChunk:
    lines_valid, lines_covered = coverage.line_totals()
    if emit_branches:
        branches_valid, branches_covered = coverage.branch_totals()
    else:
        # Keep the totals consistent with what is actually written out.
        branches_valid, branches_covered = 0, 0

    pad = "        " if indent else ""
    nl = "\n" if indent else ""
    inner = pad + "  " if indent else ""
    deep = pad + "    " if indent else ""

    parts: List[str] = []
    parts.append(
        "%s<class name=%s filename=%s line-rate=%s branch-rate=%s complexity=\"0\">%s"
        % (
            pad,
            escape_attr(relative.replace("/", ".")),
            escape_attr(relative),
            escape_attr(rate(lines_valid, lines_covered)),
            escape_attr(rate(branches_valid, branches_covered)),
            nl,
        )
    )

    if emit_methods and coverage.functions:
        parts.append("%s<methods>%s" % (inner, nl))
        for name in sorted(coverage.functions):
            start, hits = coverage.functions[name]
            method_rate = "1.0" if hits > 0 else "0.0"
            if start > 0:
                method_lines = '<lines><line number="%d" hits="%d"/></lines>' % (start, hits)
            else:
                # An FNDA with no matching FN leaves the start line unknown.
                # Guessing one would make GitLab annotate a line gcov never
                # reported, since it reads <line> inside <methods> as a class
                # line.  An empty <lines/> is valid coverage-04.
                method_lines = "<lines/>"
            parts.append(
                "%s<method name=%s signature=\"()\" line-rate=%s branch-rate=\"0.0\">"
                "%s</method>%s"
                % (
                    deep,
                    escape_attr(name),
                    escape_attr(method_rate),
                    method_lines,
                    nl,
                )
            )
        parts.append("%s</methods>%s" % (inner, nl))
    else:
        parts.append("%s<methods/>%s" % (inner, nl))

    parts.append("%s<lines>%s" % (inner, nl))
    for number in sorted(coverage.lines):
        hits = coverage.lines[number]
        per_line = coverage.branches.get(number) if emit_branches else None
        if per_line:
            total = len(per_line)
            taken = sum(1 for count in per_line.values() if count > 0)
            condition = "%d%% (%d/%d)" % (int(percent(total, taken)), taken, total)
            parts.append(
                '%s<line number="%d" hits="%d" branch="true" condition-coverage="%s"/>%s'
                % (deep, number, hits, condition, nl)
            )
        else:
            parts.append(
                '%s<line number="%d" hits="%d"/>%s'
                % (deep, number, hits, nl)
            )
    parts.append("%s</lines>%s" % (inner, nl))
    parts.append("%s</class>%s" % (pad, nl))

    return ClassChunk(relative, package_name(relative), "".join(parts),
                      lines_valid, lines_covered, branches_valid, branches_covered)


def _package_open(package: str, lines_valid: int, lines_covered: int,
                  branches_valid: int, branches_covered: int, indent: bool) -> str:
    nl = "\n" if indent else ""
    return (
        "%s<package name=%s line-rate=%s branch-rate=%s complexity=\"0\">%s%s<classes>%s"
        % (
            "    " if indent else "",
            escape_attr(package),
            escape_attr(rate(lines_valid, lines_covered)),
            escape_attr(rate(branches_valid, branches_covered)),
            nl,
            "      " if indent else "",
            nl,
        )
    )


def _package_close(indent: bool) -> str:
    nl = "\n" if indent else ""
    return "%s</classes>%s%s</package>%s" % (
        "      " if indent else "", nl, "    " if indent else "", nl)



def render_document(
    chunks: Sequence[ClassChunk],
    sources: Sequence[str],
    timestamp: int,
    doctype: bool,
    indent: bool,
) -> str:
    lines_valid = sum(c.lines_valid for c in chunks)
    lines_covered = sum(c.lines_covered for c in chunks)
    branches_valid = sum(c.branches_valid for c in chunks)
    branches_covered = sum(c.branches_covered for c in chunks)

    nl = "\n" if indent else ""
    out: List[str] = ['<?xml version="1.0" encoding="UTF-8"?>\n']
    if doctype:
        out.append("<!DOCTYPE coverage SYSTEM '%s'>\n" % COBERTURA_DTD)
    out.append("<!-- Generated by %s %s from fastcov lcov output -->\n"
               % (TOOL_NAME, TOOL_VERSION))
    out.append(
        "<coverage line-rate=%s branch-rate=%s lines-covered=%s lines-valid=%s "
        "branches-covered=%s branches-valid=%s complexity=\"0\" version=%s "
        "timestamp=%s>%s"
        % (
            escape_attr(rate(lines_valid, lines_covered)),
            escape_attr(rate(branches_valid, branches_covered)),
            escape_attr(str(lines_covered)),
            escape_attr(str(lines_valid)),
            escape_attr(str(branches_covered)),
            escape_attr(str(branches_valid)),
            escape_attr(COBERTURA_FORMAT_VERSION),
            escape_attr(str(timestamp)),
            nl,
        )
    )

    if sources:
        out.append("%s<sources>%s" % ("  " if indent else "", nl))
        for source in sources:
            # One line per source: GitLab's `characters` callback is chunked,
            # so never wrap or pretty-print the text node itself.
            out.append(
                "%s<source>%s</source>%s"
                % ("    " if indent else "", sanitise(posixify(source))
                   .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), nl)
            )
        out.append("%s</sources>%s" % ("  " if indent else "", nl))

    out.append("%s<packages>%s" % ("  " if indent else "", nl))

    by_package: Dict[str, List[ClassChunk]] = {}
    for chunk in chunks:
        by_package.setdefault(chunk.package, []).append(chunk)

    for package in sorted(by_package):
        members = by_package[package]
        out.append(_package_open(
            package,
            sum(c.lines_valid for c in members),
            sum(c.lines_covered for c in members),
            sum(c.branches_valid for c in members),
            sum(c.branches_covered for c in members),
            indent,
        ))
        for chunk in sorted(members, key=lambda c: c.relative):
            out.append(chunk.xml)
        out.append(_package_close(indent))

    out.append("%s</packages>%s" % ("  " if indent else "", nl))
    out.append("</coverage>\n")
    return "".join(out)



# --------------------------------------------------------------------------
# self check
# --------------------------------------------------------------------------


def check_document(xml_text: str, reporter: Reporter) -> bool:
    """Check XML, integer line attributes, and basic class filenames.

    Checkout paths are not verified.  Streamed with iterparse and cleared at
    each ``</class>``, so checking a 10 MiB report does not cost a 10 MiB
    element tree.
    """
    import xml.etree.ElementTree as ET

    ok = True
    # Ruby accepts a negative integer, but this converter clamps counts to zero,
    # so a minus sign here would mean the writer misbehaved.
    strict_int = re.compile(r"\A[0-9]+\Z")
    filenames: Set[str] = set()
    duplicates = 0
    classes = 0

    def check_line(element) -> bool:
        for attribute in ("number", "hits"):
            value = element.get(attribute)
            if value is None or not strict_int.match(value):
                reporter.warn(
                    "check: <line %s=%r> is not a plain non-negative integer; GitLab "
                    "would reject the entire report" % (attribute, value)
                )
                return False
            if len(value) > 1 and value[0] == "0":
                reporter.warn(
                    "check: <line %s=%r> is zero-padded; Ruby Integer() reads it as octal"
                    % (attribute, value)
                )
                return False
        return True

    try:
        for _event, element in ET.iterparse(io.BytesIO(xml_text.encode("utf-8")),
                                            events=("end",)):
            tag = element.tag
            if tag == "line":
                ok = check_line(element) and ok
            elif tag == "class":
                classes += 1
                filename = element.get("filename")
                if not filename:
                    reporter.warn("check: a <class> has no filename; GitLab reuses "
                                  "the previous one")
                    ok = False
                else:
                    if filename in filenames:
                        duplicates += 1
                    filenames.add(filename)
                    if filename.startswith("/") or filename.startswith("../"):
                        reporter.warn("check: filename %s cannot match a repository path"
                                      % filename)
                        ok = False
                element.clear()
            elif tag in ("classes", "package", "packages"):
                element.clear()
    except ET.ParseError as exc:
        reporter.warn("check: output is not well-formed XML: %s" % exc)
        return False

    if duplicates:
        reporter.warn(
            "check: %d duplicate class filenames; GitLab sums their hits" % duplicates
        )
    if not classes:
        reporter.warn("check: no <class> elements; GitLab would show no annotations")
        ok = False
    return ok


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=TOOL_NAME,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Convert fastcov 1.16 lcov tracefiles to Cobertura XML for GitLab.",
        epilog=(
            "example:\n"
            "  fastcov -b -l -o coverage.info\n"
            "  %s -i coverage.info -o coverage.xml --root \"$CI_PROJECT_DIR\" --summary\n"
            % TOOL_NAME
        ),
    )
    parser.add_argument("-i", "--input", dest="inputs", nargs="+", default=["coverage.info"],
                        metavar="INFO",
                        help="lcov tracefile(s) to read, or - for stdin "
                             "(default: coverage.info). Multiple files are merged.")
    parser.add_argument("-o", "--output", default="-", metavar="XML",
                        help="output file, or - for stdout (default: -)")
    parser.add_argument("-r", "--root", default=None, metavar="DIR",
                        help="repository root that filenames are made relative to "
                             "(default: $CI_PROJECT_DIR, else the current directory)")
    parser.add_argument("--strip-prefix", dest="strip_prefixes", action="append", default=[],
                        metavar="PATH",
                        help="strip this leading path from SF records before "
                             "relativising; repeatable (for gcov_prefix or container "
                             "path mismatches)")
    parser.add_argument("--realpath", action="store_true",
                        help="resolve symlinks in --root and in SF paths before "
                             "comparing (fastcov uses abspath, which does not)")
    parser.add_argument("--outside-root", choices=("drop", "keep", "error"), default="drop",
                        help="what to do with sources outside --root, such as system "
                             "headers (default: drop)")
    parser.add_argument("--include", dest="includes", action="append", default=[],
                        metavar="GLOB",
                        help="only keep relative paths matching this glob; repeatable")
    parser.add_argument("--exclude", dest="excludes", action="append", default=[],
                        metavar="GLOB",
                        help="drop relative paths matching this glob; repeatable")
    parser.add_argument("--source", dest="sources", action="append", default=[],
                        metavar="PATH",
                        help="emit a <sources> entry. Not needed for GitLab and risky "
                             "there; see the module docstring. Repeatable.")
    parser.add_argument("--no-branches", dest="branches", action="store_false",
                        help="omit branch/condition-coverage attributes (GitLab ignores "
                             "them; dropping them shrinks the file)")
    parser.add_argument("--methods", action="store_true",
                        help="emit <method> elements from FN/FNDA. GitLab miscounts "
                             "their <line> children as class lines, so this is off by "
                             "default.")
    parser.add_argument("--no-doctype", dest="doctype", action="store_false",
                        help="omit the coverage-04 DOCTYPE line")
    parser.add_argument("--compact", dest="indent", action="store_false",
                        help="write without indentation or newlines (smaller output)")
    parser.add_argument("--timestamp", type=int, default=None, metavar="EPOCH",
                        help="value for the timestamp attribute in seconds "
                             "(default: SOURCE_DATE_EPOCH, else now)")
    parser.add_argument("--summary", action="store_true",
                        help="print genhtml-style totals to stderr, for the GitLab "
                             "coverage: keyword to scrape")
    parser.add_argument("--check", action="store_true",
                        help="check XML, integer line attributes, and basic class "
                             "filenames; checkout paths are not verified")
    parser.add_argument("--encoding", default="utf-8", metavar="ENC",
                        help="encoding of the input tracefiles (default: utf-8)")
    parser.add_argument("-v", "--verbose", action="store_true", help="verbose diagnostics")
    parser.add_argument("-q", "--quiet", action="store_true", help="suppress progress output")
    parser.add_argument("--version", action="version",
                        version="%s %s" % (TOOL_NAME, TOOL_VERSION))
    return parser


def resolve_timestamp(explicit: Optional[int]) -> int:
    if explicit is not None:
        return explicit
    source_date_epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if source_date_epoch:
        try:
            return int(source_date_epoch)
        except ValueError:
            pass
    return int(time.time())


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    reporter = Reporter(verbose=args.verbose, quiet=args.quiet)

    root_raw = args.root or os.environ.get("CI_PROJECT_DIR") or os.getcwd()
    root = normalise_root(root_raw, args.realpath)
    reporter.debug("root: %s" % root)

    if len(args.sources) > GITLAB_MAX_SOURCES:
        reporter.warn(
            "%d <source> entries exceeds GitLab's limit of %d; the rest are ignored "
            "per class" % (len(args.sources), GITLAB_MAX_SOURCES)
        )
    if args.sources:
        reporter.warn(
            "<sources> makes GitLab resolve filenames against the worktree; classes "
            "that fail to match are dropped and can corrupt the next class's lines"
        )
    if args.methods:
        reporter.warn(
            "--methods: GitLab reads <line> elements inside <methods> as class lines, "
            "which can annotate uninstrumented declaration lines"
        )

    try:
        codecs.lookup(args.encoding)
    except LookupError:
        sys.stderr.write("error: unknown --encoding: %s\n" % args.encoding)
        return 1

    raw_files: Dict[str, FileCoverage] = {}
    seen_inputs = set()
    for path in args.inputs:
        if path != "-":
            if not os.path.exists(path):
                sys.stderr.write("error: no such tracefile: %s\n" % path)
                return 1
            if not os.path.isfile(path):
                # A glob that matched a directory is an easy CI mistake.
                sys.stderr.write("error: not a file: %s\n" % path)
                return 1
        # Reading the same tracefile twice would double every count.
        key = os.path.realpath(path) if path != "-" else "-"
        if key in seen_inputs:
            reporter.warn("%s given more than once; reading it only once" % path)
            continue
        seen_inputs.add(key)
        try:
            parse_lcov_file(path, raw_files, reporter, encoding=args.encoding)
        except OSError as exc:
            sys.stderr.write("error: cannot read %s: %s\n" % (path, exc.strerror or exc))
            return 1
        if reporter.fatal:
            return 1

    if not raw_files:
        sys.stderr.write("error: no SF records found in %s\n" % ", ".join(args.inputs))
        return 1

    mapper = PathMapper(root, args.strip_prefixes, args.outside_root,
                        args.realpath, reporter)

    merged: Dict[str, FileCoverage] = {}
    pending_revisions: Dict[str, List[str]] = {}
    filtered = 0
    filtered_sample = ""
    empty = 0
    for source_file in sorted(raw_files):
        coverage = raw_files[source_file]
        relative = mapper.map(source_file)
        if relative is None:
            continue
        # Key on the spelling the XML will carry.  Two paths differing only in
        # characters XML cannot represent both become the same filename, and
        # GitLab sums duplicate filenames, so they have to merge here rather
        # than be written as two <class> elements.
        relative = sanitise(relative)
        if not wanted(relative, args.includes, args.excludes):
            filtered += 1
            if not filtered_sample:
                filtered_sample = relative
            continue
        existing = merged.get(relative)
        if existing is None:
            if not coverage.lines:
                if coverage.revision:
                    pending_revisions.setdefault(relative, []).append(coverage.revision)
                # GitLab skips a <class> with no <line> children anyway.
                empty += 1
                continue
            for revision in pending_revisions.pop(relative, []):
                coverage.note_revision(revision, relative, reporter)
                if reporter.fatal:
                    return 1
            merged[relative] = coverage
        else:
            # Two absolute paths collapsed onto one repo path: merge, matching
            # the summing GitLab would do across duplicate <class> elements.
            existing.merge_metadata(coverage, relative, reporter)
            if reporter.fatal:
                return 1
            if not coverage.lines:
                continue
            for number, hits in coverage.lines.items():
                existing.add_line(number, hits)
            clash = None
            if coverage.excluded:
                for number, block, branch in coverage.excluded:
                    if not existing.note_excluded(number, block, branch):
                        clash = (number, block, branch)
                        break
            if clash is None and existing.excluded:
                for number, per_line in coverage.branches.items():
                    for block, branch in per_line:
                        if existing.exclusion_conflict(number, block, branch):
                            clash = (number, block, branch)
                            break
                    if clash is not None:
                        break
            if clash is not None:
                number, block, branch = clash
                reporter.fail(
                    "BRDA exclusion mismatch at %s:%d block %s branch %s"
                    % (relative, number, block, branch)
                )
                return 1
            for number, per_line in coverage.branches.items():
                for (block, branch), taken in per_line.items():
                    existing.add_branch(number, block, branch, taken)
            for name, (start, hits) in coverage.functions.items():
                existing.add_function(name, start or None, hits)
            reporter.tally("source paths merged onto one repo path", relative)

    if mapper.dropped:
        reporter.debug("dropped %d sources outside the root, e.g. %s"
                       % (mapper.dropped, mapper.dropped_sample))
    if not merged:
        # Name the cause rather than blaming path mapping for everything: the
        # three counters above already know which stage dropped the files.
        sys.stderr.write("error: no source files left to write.\n")
        if filtered:
            sys.stderr.write(
                "  --include/--exclude removed all %d of them, e.g. %s. Note that "
                "* also matches / in these globs.\n" % (filtered, filtered_sample))
        if mapper.dropped:
            sys.stderr.write(
                "  %d were outside --root %s, e.g. %s. Check --root, or pass "
                "--strip-prefix.\n" % (mapper.dropped, root, mapper.dropped_sample))
        if empty:
            sys.stderr.write(
                "  %d had no usable DA (line) records, so there was nothing to "
                "annotate. This is not a path problem.\n" % empty)
        if not (filtered or mapper.dropped or empty):
            sys.stderr.write(
                "  the tracefile held SF records but nothing usable in them; the "
                "first was %s.\n" % sorted(raw_files)[0])
        return 1

    orphan_branches = 0
    for coverage in merged.values():
        orphan_branches += coverage.prune_orphan_branches()
    if orphan_branches:
        reporter.tally("branch records on lines with no DA record dropped",
                       count=orphan_branches)

    chunks = [
        build_class_chunk(relative, merged[relative], args.branches, args.methods, args.indent)
        for relative in sorted(merged)
    ]

    # The ceiling that actually bites, and the one splitting cannot help with:
    # every coverage report in the pipeline is merged before it is measured.
    payload = estimated_gitlab_payload_bytes(merged)
    if payload > GITLAB_PIPELINE_ARTIFACT_LIMIT:
        reporter.warn(
            "the merged coverage payload is about %d bytes, over GitLab's hard %d "
            "byte ceiling (Ci::PipelineArtifact::FILE_SIZE_LIMIT). The pipeline "
            "would store no coverage and show no annotations at all. Only fewer "
            "files or lines helps: --exclude here, or -e in fastcov. Shrinking "
            "the XML does not, since this JSON holds only paths and line hits."
            % (payload, GITLAB_PIPELINE_ARTIFACT_LIMIT)
        )
    elif payload > GITLAB_PIPELINE_ARTIFACT_LIMIT * _NEAR_LIMIT_FRACTION:
        reporter.warn(
            "the merged coverage payload is about %d bytes, within %d%% of GitLab's "
            "%d byte ceiling; reports from other jobs in the pipeline count towards "
            "the same total."
            % (payload, int(100 - _NEAR_LIMIT_FRACTION * 100),
               GITLAB_PIPELINE_ARTIFACT_LIMIT)
        )

    timestamp = resolve_timestamp(args.timestamp)
    document = render_document(chunks, args.sources, timestamp, args.doctype,
                               args.indent)

    ok = check_document(document, reporter) if args.check else True
    document_bytes = document.encode("utf-8")
    size = len(document_bytes)

    if args.output == "-":
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(document_bytes)
        else:
            sys.stdout.write(document)
    else:
        # The read side validates its paths; the write side has to cope with a
        # destination that is a directory, sits under a file, or is read-only.
        try:
            directory = os.path.dirname(os.path.abspath(args.output))
            if directory and not os.path.isdir(directory):
                os.makedirs(directory, exist_ok=True)
            with open(args.output, "wb") as handle:
                handle.write(document_bytes)
        except OSError as exc:
            sys.stderr.write("error: cannot write %s: %s\n"
                             % (args.output, exc.strerror or exc))
            return 1
        reporter.info("wrote %s" % args.output)

    total_lines = sum(c.lines_valid for c in chunks)
    covered_lines = sum(c.lines_covered for c in chunks)
    total_branches = sum(c.branches_valid for c in chunks)
    covered_branches = sum(c.branches_covered for c in chunks)
    total_functions = 0
    covered_functions = 0
    for relative in merged:
        found, hit = merged[relative].function_totals()
        total_functions += found
        covered_functions += hit

    if args.summary:
        # genhtml's shape, so the usual GitLab coverage: regexes match.
        sys.stderr.write("Overall coverage rate:\n")
        sys.stderr.write("  lines......: %.1f%% (%d of %d lines)\n"
                         % (percent(total_lines, covered_lines), covered_lines, total_lines))
        sys.stderr.write("  functions..: %.1f%% (%d of %d functions)\n"
                         % (percent(total_functions, covered_functions),
                            covered_functions, total_functions))
        if total_branches:
            sys.stderr.write("  branches...: %.1f%% (%d of %d branches)\n"
                             % (percent(total_branches, covered_branches),
                                covered_branches, total_branches))

    reporter.info(
        "%d files, %d lines (%d covered), %d bytes XML, merged payload about %d "
        "bytes (%d%% of GitLab's %d byte ceiling)"
        % (len(chunks), total_lines, covered_lines, size, payload,
           int(100.0 * payload / GITLAB_PIPELINE_ARTIFACT_LIMIT),
           GITLAB_PIPELINE_ARTIFACT_LIMIT))
    if filtered:
        reporter.debug("%d files removed by --include/--exclude" % filtered)
    if empty:
        reporter.debug("%d files had no DA records and were skipped" % empty)
    reporter.flush_tallies()

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
