#!/usr/bin/env python3
"""Edge-case coverage for fastcov_lcov_to_cobertura.

Complements tests/test_converter.py, which covers the main paths. This file
pushes on boundaries: malformed records, unusual paths, encoding hazards,
output shape, CLI defaults, and the payload estimator.

    python3.9 tests/test_edge_cases.py

Ten defects were found across two passes over these cases; all are fixed, and
the regression test for each has a docstring beginning "regression:".
"""

import io
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, os.path.join(REPO, "utils"))
sys.path.insert(0, HERE)

import fastcov_lcov_to_cobertura as conv  # noqa: E402
import gitlab_parser_sim as gitlab  # noqa: E402


# --------------------------------------------------------------------------
# helpers (kept local so this file stands alone)
# --------------------------------------------------------------------------


def write(directory, name, text, encoding="utf-8"):
    path = os.path.join(directory, name)
    with open(path, "w", encoding=encoding) as handle:
        handle.write(text)
    return path


def write_bytes(directory, name, payload):
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


def run_converter(argv):
    """Run main() with stdio captured; return (exit code, stderr, stdout)."""
    saved_err, saved_out = sys.stderr, sys.stdout
    sys.stderr, sys.stdout = io.StringIO(), io.StringIO()
    try:
        code = conv.main(argv)
        return code, sys.stderr.getvalue(), sys.stdout.getvalue()
    finally:
        sys.stderr, sys.stdout = saved_err, saved_out


def gitlab_view(xml_path):
    return gitlab.parse(xml_path).files


def quiet_reporter():
    return conv.Reporter(quiet=True)


def coverage_of(lines=(), branches=(), functions=()):
    """Build a FileCoverage directly, bypassing the parser."""
    result = conv.FileCoverage()
    for number, hits in lines:
        result.add_line(number, hits)
    for number, block, branch, taken in branches:
        result.add_branch(number, block, branch, taken)
    for name, start, hits in functions:
        result.add_function(name, start, hits)
    return result


# --------------------------------------------------------------------------
# count and line-number parsing
# --------------------------------------------------------------------------


class CountParsingTests(unittest.TestCase):
    def setUp(self):
        self.reporter = quiet_reporter()
        self.saved = sys.stderr
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stderr = self.saved

    def parse_count(self, text):
        return conv._parse_count(text, self.reporter)

    def parse_line(self, text):
        return conv._parse_line_number(text, self.reporter)

    def test_plain_and_padded_counts(self):
        self.assertEqual(0, self.parse_count("0"))
        self.assertEqual(7, self.parse_count("7"))
        self.assertEqual(7, self.parse_count("007"))
        self.assertEqual(7, self.parse_count("  7  "))
        self.assertEqual(7, self.parse_count("+7"))

    def test_underscore_separators_match_ruby(self):
        """Ruby's Integer('1_000') is also 1000, so this agrees with GitLab."""
        self.assertEqual(1000, self.parse_count("1_000"))

    def test_empty_count_is_none(self):
        self.assertIsNone(self.parse_count(""))
        self.assertIsNone(self.parse_count("   "))

    def test_negative_counts_clamp_to_zero(self):
        self.assertEqual(0, self.parse_count("-1"))
        self.assertEqual(0, self.parse_count("-999999"))

    def test_float_counts_truncate_towards_zero(self):
        self.assertEqual(3, self.parse_count("3.7"))
        self.assertEqual(0, self.parse_count("0.9"))
        # -0.5 truncates to 0, which is not negative, so no clamp happens.
        self.assertEqual(0, self.parse_count("-0.5"))

    def test_scientific_notation(self):
        self.assertEqual(1000, self.parse_count("1e3"))
        self.assertEqual(1500, self.parse_count("1.5e3"))

    def test_non_finite_counts_are_rejected(self):
        for text in ("inf", "-inf", "infinity", "nan", "1e400"):
            self.assertIsNone(self.parse_count(text), text)

    def test_hex_and_junk_counts_are_rejected(self):
        for text in ("0x10", "abc", "12abc", "1,2", "--5"):
            self.assertIsNone(self.parse_count(text), text)

    def test_counts_far_beyond_64_bits_survive(self):
        self.assertEqual(2 ** 70, self.parse_count(str(2 ** 70)))

    def test_line_numbers_must_be_positive(self):
        self.assertIsNone(self.parse_line("0"))
        self.assertIsNone(self.parse_line("-3"))
        self.assertIsNone(self.parse_line(""))
        self.assertIsNone(self.parse_line("3.5"))
        self.assertEqual(13, self.parse_line("013"))
        self.assertEqual(42, self.parse_line(" 42 "))

    def test_tallies_are_counted_not_printed_per_occurrence(self):
        for _ in range(5):
            self.parse_count("abc")
        self.assertEqual(5, self.reporter.counts["unparsable counts ignored"])
        self.assertEqual("abc", self.reporter.samples["unparsable counts ignored"])


# --------------------------------------------------------------------------
# record-level parsing
# --------------------------------------------------------------------------


class UnitHelperTests(unittest.TestCase):
    """Direct tests for the small pure helpers."""

    def test_wanted_with_no_patterns_keeps_everything(self):
        self.assertTrue(conv.wanted("src/a.cpp", [], []))

    def test_wanted_include_only(self):
        self.assertTrue(conv.wanted("src/a.cpp", ["src/*"], []))
        self.assertFalse(conv.wanted("tests/a.cpp", ["src/*"], []))

    def test_wanted_exclude_only(self):
        self.assertFalse(conv.wanted("tests/a.cpp", [], ["tests/*"]))
        self.assertTrue(conv.wanted("src/a.cpp", [], ["tests/*"]))

    def test_wanted_exclude_beats_include(self):
        self.assertFalse(conv.wanted("src/gen/a.cpp", ["src/*"], ["*/gen/*"]))

    def test_wanted_star_crosses_directory_separators(self):
        """fnmatch, not shell globbing: * spans /."""
        self.assertFalse(conv.wanted("tests/unit/deep/a.cpp", [], ["tests/*"]))
        self.assertTrue(conv.wanted("tests/unit/a.cpp", [], ["tests"]),
                        "a bare directory name matches nothing")

    def test_wanted_supports_character_classes_and_question_marks(self):
        self.assertFalse(conv.wanted("src/a1.cpp", [], ["src/a[0-9].cpp"]))
        self.assertFalse(conv.wanted("src/ab.cpp", [], ["src/a?.cpp"]))

    def test_wanted_any_include_match_is_enough(self):
        self.assertTrue(conv.wanted("lib/a.cpp", ["src/*", "lib/*"], []))

    def test_file_coverage_totals(self):
        cov = coverage_of(lines=[(1, 0), (2, 5), (3, 0)],
                          branches=[(2, 0, 0, 1), (2, 0, 1, 0)],
                          functions=[("f", 1, 0), ("g", 2, 3)])
        self.assertEqual((3, 1), cov.line_totals())
        self.assertEqual((2, 1), cov.branch_totals())
        self.assertEqual((2, 1), cov.function_totals())

    def test_file_coverage_empty_totals(self):
        cov = conv.FileCoverage()
        self.assertEqual((0, 0), cov.line_totals())
        self.assertEqual((0, 0), cov.branch_totals())
        self.assertEqual((0, 0), cov.function_totals())

    def test_add_function_ignores_none_arguments(self):
        cov = conv.FileCoverage()
        cov.add_function("f", None, None)
        self.assertEqual([0, 0], cov.functions["f"])
        cov.add_function("f", 12, None)
        cov.add_function("f", None, 4)
        cov.add_function("f", None, 6)
        self.assertEqual([12, 10], cov.functions["f"], "hits accumulate, start is set once")

    def test_prune_orphan_branches_returns_the_count(self):
        cov = coverage_of(lines=[(1, 1)],
                          branches=[(1, 0, 0, 1), (9, 0, 0, 1), (10, 0, 0, 0)])
        self.assertEqual(2, cov.prune_orphan_branches())
        self.assertEqual([1], sorted(cov.branches))
        self.assertEqual(0, cov.prune_orphan_branches(), "idempotent")

    def test_posixify_and_normalise_root(self):
        self.assertEqual("a/b/c", conv.posixify("a\\b\\c"))
        self.assertEqual("/tmp", conv.normalise_root("/tmp/", realpath=False))
        self.assertEqual("/tmp", conv.normalise_root("/tmp/./", realpath=False))

    def test_reporter_tallies_are_sorted_and_counted(self):
        reporter = conv.Reporter()
        reporter.tally("zebra", "z")
        reporter.tally("apple", "a", count=3)
        reporter.tally("apple")
        saved, sys.stderr = sys.stderr, io.StringIO()
        try:
            reporter.flush_tallies()
            lines = sys.stderr.getvalue().strip().split("\n")
        finally:
            sys.stderr = saved
        self.assertEqual(2, len(lines))
        self.assertIn("apple: 4 (e.g. a)", lines[0])
        self.assertIn("zebra: 1 (e.g. z)", lines[1])

    def test_reporter_quiet_and_verbose_switches(self):
        saved = sys.stderr
        try:
            sys.stderr = io.StringIO()
            conv.Reporter(quiet=True).info("hidden")
            self.assertEqual("", sys.stderr.getvalue())

            sys.stderr = io.StringIO()
            conv.Reporter(verbose=False).debug("hidden")
            self.assertEqual("", sys.stderr.getvalue())

            sys.stderr = io.StringIO()
            conv.Reporter(quiet=True).warn("shown")
            self.assertIn("shown", sys.stderr.getvalue())
        finally:
            sys.stderr = saved


class RecordEdgeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def convert(self, text, extra=(), root="/r"):
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", root, "--timestamp", "1"] + list(extra))
        return code, err, out

    def test_comment_and_blank_lines_are_skipped(self):
        code, err, out = self.convert(
            "# leading comment\n\n   \nSF:/r/a.cpp\n# mid comment\nDA:1,1\n"
            "end_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))
        self.assertNotIn("unrecognised", err)

    def test_empty_sf_value_is_ignored(self):
        code, err, out = self.convert("SF:\nDA:1,1\nSF:/r/a.cpp\nDA:2,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertIn("empty SF records ignored", err)
        self.assertEqual({"a.cpp": {2: 1}}, gitlab_view(out))

    def test_empty_test_name_is_accepted(self):
        code, err, out = self.convert("TN:\nSF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_missing_final_end_of_record(self):
        """A truncated tracefile still yields the records it did contain."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nDA:2,0\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1, 2: 0}}, gitlab_view(out))

    def test_lcov2_extension_records_are_ignored_silently(self):
        code, err, out = self.convert(
            "VER:1\nSF:/r/a.cpp\nFNL:0,3,9\nFNA:0,2,f\nDA:1,1\nLF:1\nLH:1\n"
            "end_of_record\n")
        self.assertEqual(0, code, err)
        self.assertNotIn("unrecognised", err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_da_with_extra_fields_uses_the_first_two(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,4,checksum,extra\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 4}}, gitlab_view(out))

    def test_brda_taken_is_read_from_the_last_field(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,9\nend_of_record\n")
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//line")
        self.assertEqual("100% (1/1)", line.get("condition-coverage"))

    def test_unparsable_branch_ids_drop_the_record(self):
        """regression: non-numeric BRDA ids used to collapse distinct arms.

        _parse_count returns None for an unreadable id; coercing that to 0 keyed
        every such record to arm (0, 0) and summed counts belonging to different
        branches, reporting 1/1 for what were two arms.
        """
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:1,x,y,1\nBRDA:1,p,q,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//line")
        self.assertIsNone(line.get("condition-coverage"))
        self.assertIsNone(line.get("branch"))
        self.assertIn("malformed BRDA records ignored", err)

    def test_branch_id_zero_is_still_a_valid_id(self):
        """The fix must not confuse a legitimate 0 with an unreadable id."""
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,1\nBRDA:1,0,1,0\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("50% (1/2)",
                         ET.parse(out).getroot().find(".//line").get("condition-coverage"))

    def test_brda_with_too_few_fields_is_tallied(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nBRDA:1,0\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertIn("malformed BRDA records ignored", err)
        self.assertIsNone(ET.parse(out).getroot().find(".//line").get("branch"))

    def test_repeated_da_for_one_line_in_one_block_sums(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,2\nDA:1,3\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 5}}, gitlab_view(out))

    def test_records_after_end_of_record_are_orphans(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nend_of_record\nDA:2,1\nBRDA:2,0,0,1\n")
        self.assertEqual(0, code, err)
        self.assertIn("records before any SF ignored", err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_fn_with_empty_name_is_ignored(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nFN:3,\nend_of_record\n",
                                      ["--methods"])
        self.assertEqual(0, code, err)
        self.assertIn("unnamed FN records ignored", err)
        self.assertEqual([], ET.parse(out).getroot().findall(".//method"))

    def test_fn_with_no_comma_is_malformed(self):
        code, err, _ = self.convert("SF:/r/a.cpp\nDA:1,1\nFN:3\nend_of_record\n")
        self.assertEqual(0, code)
        self.assertIn("malformed FN records ignored", err)

    def test_fnda_with_no_comma_is_malformed(self):
        code, err, _ = self.convert("SF:/r/a.cpp\nDA:1,1\nFNDA:3\nend_of_record\n")
        self.assertEqual(0, code)
        self.assertIn("malformed FNDA records ignored", err)

    def test_fnda_before_fn_still_pairs_up(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:7,1\nFNDA:4,_Z1fv\nFN:7,_Z1fv\nend_of_record\n",
            ["--methods"])
        self.assertEqual(0, code, err)
        method = ET.parse(out).getroot().find(".//method")
        self.assertEqual("_Z1fv", method.get("name"))
        self.assertEqual("7", method.find("lines/line").get("number"))
        self.assertEqual("4", method.find("lines/line").get("hits"))

    def test_fn_without_fnda_counts_as_uncovered(self):
        code, err, _ = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nFN:3,_Z1fv\nend_of_record\n", ["--summary"])
        self.assertEqual(0, code, err)
        self.assertIn("functions..: 0.0% (0 of 1 functions)", err)

    def test_function_hits_sum_across_blocks(self):
        code, err, _ = self.convert(
            "TN:a\nSF:/r/a.cpp\nDA:1,1\nFN:3,f\nFNDA:2,f\nend_of_record\n"
            "TN:b\nSF:/r/a.cpp\nDA:1,1\nFN:3,f\nFNDA:5,f\nend_of_record\n",
            ["--methods"])
        self.assertEqual(0, code, err)
        out = os.path.join(self.dir, "c.xml")
        self.assertEqual("7", ET.parse(out).getroot().find(".//method/lines/line").get("hits"))

    def test_line_with_only_branch_records_is_dropped_entirely(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nBRDA:50,0,0,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))
        self.assertIn("branch records on lines with no DA record dropped", err)

    def test_branch_counts_sum_per_arm_across_blocks(self):
        code, err, out = self.convert(
            "TN:a\nSF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,0\nBRDA:1,0,1,1\nend_of_record\n"
            "TN:b\nSF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,3\nBRDA:1,0,1,0\nend_of_record\n")
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//line")
        # arm 0: 0+3 taken, arm 1: 1+0 taken -> both covered
        self.assertEqual("100% (2/2)", line.get("condition-coverage"))


# --------------------------------------------------------------------------
# path mapping
# --------------------------------------------------------------------------


class PathEdgeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def convert(self, text, extra=(), root="/r"):
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", root, "--timestamp", "1"] + list(extra))
        return code, err, out

    def filenames(self, out):
        return [c.get("filename") for c in ET.parse(out).getroot().iter("class")]

    def test_relative_sf_paths_are_kept_as_given(self):
        code, err, out = self.convert("SF:src/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/a.cpp"], self.filenames(out))

    def test_dot_slash_prefix_is_normalised_away(self):
        code, err, out = self.convert("SF:./src/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/a.cpp"], self.filenames(out))

    def test_dotdot_resolving_inside_the_root_is_accepted(self):
        code, err, out = self.convert("SF:/r/src/../a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual(["a.cpp"], self.filenames(out))

    def test_sf_equal_to_the_root_is_dropped(self):
        code, err, _ = self.convert("SF:/r\nDA:1,1\nend_of_record\n")
        self.assertEqual(1, code)
        self.assertIn("no source files left", err)

    def test_root_with_a_trailing_slash(self):
        code, err, out = self.convert("SF:/r/src/a.cpp\nDA:1,1\nend_of_record\n",
                                      root="/r/")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/a.cpp"], self.filenames(out))

    def test_sibling_directory_sharing_a_prefix_is_not_matched(self):
        """A root of /r must not swallow /rx."""
        code, err, _ = self.convert("SF:/rx/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(1, code)
        self.assertIn("no source files left", err)

    def test_longest_strip_prefix_wins(self):
        code, err, out = self.convert(
            "SF:/a/b/c/src/x.cpp\nDA:1,1\nend_of_record\n",
            ["--strip-prefix", "/a", "--strip-prefix", "/a/b/c"], root="/nowhere")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/x.cpp"], self.filenames(out))

    def test_strip_prefix_trailing_slash_is_tolerated(self):
        code, err, out = self.convert(
            "SF:/a/b/src/x.cpp\nDA:1,1\nend_of_record\n",
            ["--strip-prefix", "/a/b/"], root="/nowhere")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/x.cpp"], self.filenames(out))

    def test_strip_prefix_equal_to_the_whole_path_drops_the_file(self):
        code, err, _ = self.convert(
            "SF:/a/b\nDA:1,1\nend_of_record\n", ["--strip-prefix", "/a/b"])
        self.assertEqual(1, code)
        self.assertIn("no source files left", err)

    def test_outside_root_keep_mode_strips_the_leading_slash(self):
        code, err, out = self.convert(
            "SF:/usr/include/x.h\nDA:1,1\nend_of_record\n", ["--outside-root", "keep"])
        self.assertEqual(0, code, err)
        self.assertEqual(["usr/include/x.h"], self.filenames(out))
        self.assertIn("paths kept outside the repo root", err)

    def test_realpath_resolves_a_symlinked_root(self):
        real = os.path.join(self.dir, "real", "src")
        os.makedirs(real)
        open(os.path.join(real, "a.cpp"), "w").close()
        link = os.path.join(self.dir, "link")
        os.symlink(os.path.join(self.dir, "real"), link)
        text = "SF:%s/a.cpp\nDA:1,1\nend_of_record\n" % real

        code, err, _ = self.convert(text, root=link)
        self.assertEqual(1, code, "without --realpath the symlinked root cannot match")
        self.assertIn("no source files left", err)

        code, err, out = self.convert(text, ["--realpath"], root=link)
        self.assertEqual(0, code, err)
        self.assertEqual(["src/a.cpp"], self.filenames(out))

    def test_ci_project_dir_is_the_default_root(self):
        os.environ["CI_PROJECT_DIR"] = "/r"
        try:
            info = write(self.dir, "e.info", "SF:/r/src/a.cpp\nDA:1,1\nend_of_record\n")
            out = os.path.join(self.dir, "e.xml")
            code, err, _ = run_converter(["-i", info, "-o", out, "--timestamp", "1"])
            self.assertEqual(0, code, err)
            self.assertEqual(["src/a.cpp"], self.filenames(out))
        finally:
            del os.environ["CI_PROJECT_DIR"]

    def test_cwd_is_the_fallback_root(self):
        saved_cwd = os.getcwd()
        saved_env = os.environ.pop("CI_PROJECT_DIR", None)
        work = os.path.join(self.dir, "work")
        os.makedirs(work)
        try:
            os.chdir(work)
            info = write(work, "w.info",
                         "SF:%s/src/a.cpp\nDA:1,1\nend_of_record\n" % work)
            out = os.path.join(work, "w.xml")
            code, err, _ = run_converter(["-i", info, "-o", out, "--timestamp", "1"])
            self.assertEqual(0, code, err)
            self.assertEqual(["src/a.cpp"], self.filenames(out))
        finally:
            os.chdir(saved_cwd)
            if saved_env is not None:
                os.environ["CI_PROJECT_DIR"] = saved_env

    def test_filesystem_root_makes_every_path_relative(self):
        """--root / is degenerate but well defined: nothing is ever outside it."""
        code, err, out = self.convert(
            "SF:/usr/include/x.h\nDA:1,1\nend_of_record\n", root="/")
        self.assertEqual(0, code, err)
        self.assertEqual(["usr/include/x.h"], self.filenames(out))

    def test_windows_absolute_paths_are_treated_as_absolute(self):
        """regression: a drive-letter path used to pass as repo-relative.

        posixpath.isabs('C:/build/a.cpp') is False, so the path escaped the
        --root containment check and was emitted as
        filename="C:/build/src/a.cpp", which GitLab can never match.
        """
        code, err, _ = self.convert("SF:C:\\build\\src\\a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(1, code)
        self.assertIn("no source files left", err)
        self.assertIn("outside --root", err)

    def test_windows_paths_can_be_rescued_with_strip_prefix(self):
        code, err, out = self.convert(
            "SF:C:\\build\\src\\a.cpp\nDA:1,1\nend_of_record\n",
            ["--strip-prefix", "C:/build"], root="/nowhere")
        self.assertEqual(0, code, err)
        self.assertEqual(["src/a.cpp"], self.filenames(out))

    def test_a_drive_letter_without_a_separator_stays_relative(self):
        """The deliberate boundary: 'C:foo' is a legal Linux filename."""
        code, err, out = self.convert("SF:C:foo.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual(["C:foo.cpp"], self.filenames(out))

    def test_two_absolute_paths_collapsing_onto_one_relative_path_merge(self):
        code, err, out = self.convert(
            "SF:/r/src/a.cpp\nDA:1,2\nend_of_record\n"
            "SF:/r/./src/a.cpp\nDA:1,3\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual(1, len(self.filenames(out)))
        self.assertEqual({"src/a.cpp": {1: 5}}, gitlab_view(out))
        self.assertIn("source paths merged onto one repo path", err)


# --------------------------------------------------------------------------
# encoding and XML safety
# --------------------------------------------------------------------------


class EncodingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_invalid_utf8_byte_becomes_the_replacement_char(self):
        info = write_bytes(self.dir, "c.info",
                           b"SF:/r/bad\xffname.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        name = list(gitlab_view(out))[0]
        self.assertEqual("bad\ufffdname.cpp", name)

    def test_latin1_tracefile_with_explicit_encoding(self):
        info = write_bytes(self.dir, "l.info",
                           "SF:/r/caf\xe9.cpp\nDA:1,1\nend_of_record\n".encode("latin-1"))
        out = os.path.join(self.dir, "l.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--encoding", "latin-1"])
        self.assertEqual(0, code, err)
        self.assertEqual(["café.cpp"], list(gitlab_view(out)))

    def test_unknown_encoding_is_a_clean_error(self):
        """regression: --encoding with a bad codec raised LookupError."""
        info = write(self.dir, "e.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        code, err, _ = run_converter(
            ["-i", info, "-o", "-", "--root", "/r", "--encoding", "not-a-codec"])
        self.assertEqual(1, code)
        self.assertIn("unknown --encoding", err)
        self.assertNotIn("Traceback", err)

    def test_encoding_is_validated_before_any_file_is_read(self):
        code, err, _ = run_converter(
            ["-i", os.path.join(self.dir, "missing.info"), "-o", "-",
             "--root", "/r", "--encoding", "not-a-codec"])
        self.assertEqual(1, code)
        self.assertIn("unknown --encoding", err)

    def test_tab_inside_a_path_is_numerically_escaped(self):
        info = write(self.dir, "t.info", "SF:/r/we\tird.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "t.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        with open(out, encoding="utf-8") as handle:
            self.assertIn("&#9;", handle.read())
        self.assertEqual(["we\tird.cpp"], list(gitlab_view(out)))

    def test_astral_plane_characters_survive(self):
        info = write(self.dir, "a.info", "SF:/r/rocket\U0001f680.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "a.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual(["rocket\U0001f680.cpp"], list(gitlab_view(out)))

    def test_existing_replacement_char_is_left_alone(self):
        info = write(self.dir, "r.info", "SF:/r/a\ufffdb.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "r.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual(["a\ufffdb.cpp"], list(gitlab_view(out)))

    def test_sanitise_removes_every_illegal_codepoint(self):
        for bad in ("\x00", "\x01", "\x08", "\x0b", "\x0c", "\x1f", "\ufffe", "\uffff",
                    "\ud800", "\udfff"):
            self.assertEqual(conv._REPLACEMENT_CHAR, conv.sanitise(bad), repr(bad))
        for good in ("\t", "\n", "\r", " ", "~", "é", "\U0001f680", "\ufffd"):
            self.assertEqual(good, conv.sanitise(good), repr(good))

    def test_escape_attr_quotes_and_ampersands(self):
        self.assertEqual('"a&amp;b"', conv.escape_attr("a&b"))
        self.assertEqual('"&lt;x&gt;"', conv.escape_attr("<x>"))
        self.assertEqual('"&quot;q&quot;"', conv.escape_attr('"q"'))
        self.assertEqual('"it\'s"', conv.escape_attr("it's"),
                         "apostrophes need no escaping inside double quotes")
        self.assertEqual('"a&#10;b"', conv.escape_attr("a\nb"))
        self.assertEqual('"a&#13;b"', conv.escape_attr("a\rb"))
        self.assertEqual('"&amp;lt;"', conv.escape_attr("&lt;"),
                         "ampersand must be escaped before anything else")

    def test_source_text_nodes_are_escaped(self):
        info = write(self.dir, "s.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "s.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--source", "/b/a&b/<x>/"])
        self.assertEqual(0, code, err)
        self.assertEqual("/b/a&b/<x>/",
                         ET.parse(out).getroot().find(".//source").text)

    def test_backslashes_in_sources_are_posixified(self):
        info = write(self.dir, "s2.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "s2.xml")
        run_converter(["-i", info, "-o", out, "--root", "/r", "--timestamp", "1",
                       "--source", "D:\\builds\\app\\"])
        self.assertEqual("D:/builds/app/",
                         ET.parse(out).getroot().find(".//source").text)


# --------------------------------------------------------------------------
# output shape
# --------------------------------------------------------------------------


class RenderShapeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def convert(self, text, extra=()):
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", "/r", "--timestamp", "1"] + list(extra))
        return code, err, out

    def test_top_level_file_gets_an_empty_package_name(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        packages = [p.get("name") for p in ET.parse(out).getroot().iter("package")]
        self.assertEqual([""], packages)

    def test_nested_paths_become_dotted_package_and_class_names(self):
        code, err, out = self.convert("SF:/r/src/deep/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("src.deep", root.find(".//package").get("name"))
        self.assertEqual("src.deep.a.cpp", root.find(".//class").get("name"))

    def test_package_name_helper(self):
        self.assertEqual("", conv.package_name("a.cpp"))
        self.assertEqual("src", conv.package_name("src/a.cpp"))
        self.assertEqual("src.deep", conv.package_name("src/deep/a.cpp"))

    def test_condition_coverage_percentage_truncates(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,1\nBRDA:1,0,1,0\nBRDA:1,1,2,0\n"
            "end_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("33% (1/3)",
                         ET.parse(out).getroot().find(".//line").get("condition-coverage"))

    def test_four_arm_branch_line(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,1\nBRDA:1,0,1,1\nBRDA:1,1,2,0\n"
            "BRDA:1,1,3,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("75% (3/4)",
                         ET.parse(out).getroot().find(".//line").get("condition-coverage"))

    def test_zero_coverage_line_is_still_emitted(self):
        """A red annotation needs the line present with hits=0."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,0\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 0}}, gitlab_view(out))

    def test_methods_flag_with_no_functions_emits_an_empty_element(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nend_of_record\n", ["--methods"])
        self.assertEqual(0, code, err)
        klass = ET.parse(out).getroot().find(".//class")
        self.assertEqual(["methods", "lines"], [child.tag for child in klass])
        self.assertEqual([], klass.findall("methods/method"))

    def test_methods_omits_lines_for_an_unpaired_fnda(self):
        """regression: --methods used to invent line 1 for such a function.

        An FNDA with no matching FN leaves the start line unknown, and the
        writer fell back to number="1". GitLab reads <line> inside <methods> as
        a class line, so line 1 was annotated as covered with the function's hit
        count. An empty <lines/> keeps the method without fabricating a line.
        """
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:5,1\nFNDA:9,_Z3fooi\nend_of_record\n", ["--methods"])
        self.assertEqual(0, code, err)
        method = ET.parse(out).getroot().find(".//method")
        self.assertEqual("_Z3fooi", method.get("name"), "the method is still reported")
        self.assertEqual([], method.findall("lines/line"))
        self.assertEqual({"a.cpp": {5: 1}}, gitlab_view(out),
                         "only the real DA line reaches GitLab")

    def test_methods_keeps_the_line_when_fn_supplies_a_start(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:5,1\nFN:5,_Z3fooi\nFNDA:9,_Z3fooi\nend_of_record\n",
            ["--methods"])
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//method/lines/line")
        self.assertEqual(("5", "9"), (line.get("number"), line.get("hits")))

    def test_method_without_a_start_line_is_still_dtd_shaped(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:5,1\nFNDA:9,_Z3fooi\nend_of_record\n", ["--methods"])
        self.assertEqual(0, code, err)
        method = ET.parse(out).getroot().find(".//method")
        self.assertEqual(["lines"], [child.tag for child in method],
                         "coverage-04 requires a lines child, empty or not")

    def test_lines_are_written_in_ascending_order(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:30,1\nDA:4,1\nDA:100,1\nDA:2,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        numbers = [int(l.get("number")) for l in ET.parse(out).getroot().iter("line")]
        self.assertEqual(sorted(numbers), numbers)

    def test_classes_are_written_in_sorted_path_order(self):
        code, err, out = self.convert(
            "SF:/r/z/b.cpp\nDA:1,1\nend_of_record\n"
            "SF:/r/a/b.cpp\nDA:1,1\nend_of_record\n"
            "SF:/r/m/b.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(sorted(names), names)

    def test_rate_helper_boundaries(self):
        self.assertEqual("0.0000", conv.rate(0, 0))
        self.assertEqual("0.0000", conv.rate(5, 0))
        self.assertEqual("1.0000", conv.rate(5, 5))
        self.assertEqual("0.3333", conv.rate(3, 1))
        self.assertEqual("0.0000", conv.rate(-1, 5), "guards against a negative total")

    def test_percent_helper_boundaries(self):
        self.assertEqual(0.0, conv.percent(0, 0))
        self.assertEqual(100.0, conv.percent(2, 2))
        self.assertAlmostEqual(33.3333, conv.percent(3, 1), places=3)

    def test_render_document_with_no_classes_is_still_valid_xml(self):
        text = conv.render_document((), (), 7, True, True)
        root = ET.fromstring(text.split("?>", 1)[1].split("-->", 1)[1])
        self.assertEqual("coverage", root.tag)
        self.assertEqual("0", root.get("lines-valid"))
        self.assertEqual("7", root.get("timestamp"))

    def test_compact_output_has_no_newlines_inside_the_body(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nDA:2,1\nend_of_record\n", ["--compact"])
        self.assertEqual(0, code, err)
        with open(out, encoding="utf-8") as handle:
            body = handle.read().split("<coverage", 1)[1]
        self.assertNotIn("\n", body.rstrip("\n"))

    def test_xml_declaration_and_generator_comment(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        with open(out, encoding="utf-8") as handle:
            head = handle.read(400)
        self.assertTrue(head.startswith('<?xml version="1.0" encoding="UTF-8"?>'))
        self.assertIn(conv.TOOL_NAME, head)
        self.assertIn(conv.TOOL_VERSION, head)

    def test_coverage_element_totals_match_the_classes(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nDA:2,0\nBRDA:1,0,0,1\nBRDA:1,0,1,0\nend_of_record\n"
            "SF:/r/b.cpp\nDA:1,3\nend_of_record\n")
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("3", root.get("lines-valid"))
        self.assertEqual("2", root.get("lines-covered"))
        self.assertEqual("2", root.get("branches-valid"))
        self.assertEqual("1", root.get("branches-covered"))
        self.assertEqual("0.6667", root.get("line-rate"))
        self.assertEqual("0.5000", root.get("branch-rate"))


# --------------------------------------------------------------------------
# --check
# --------------------------------------------------------------------------


class CheckModeEdgeTests(unittest.TestCase):
    HEAD = ('<?xml version="1.0"?><coverage><packages><package name="p"><classes>')
    TAIL = '</classes></package></packages></coverage>'

    def setUp(self):
        self.reporter = quiet_reporter()
        self.saved = sys.stderr
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stderr = self.saved

    def check(self, middle):
        return conv.check_document(self.HEAD + middle + self.TAIL, self.reporter)

    def stderr(self):
        return sys.stderr.getvalue()

    def test_document_with_no_classes_is_rejected(self):
        self.assertFalse(conv.check_document(
            '<?xml version="1.0"?><coverage><packages/></coverage>', self.reporter))
        self.assertIn("no <class> elements", self.stderr())

    def test_class_without_a_filename_is_rejected(self):
        self.assertFalse(self.check(
            '<class name="a"><lines><line number="1" hits="1"/></lines></class>'))
        self.assertIn("no filename", self.stderr())

    def test_duplicate_filenames_warn_but_do_not_fail(self):
        ok = self.check(
            '<class name="a" filename="a.cpp"><lines><line number="1" hits="1"/>'
            '</lines></class>'
            '<class name="a" filename="a.cpp"><lines><line number="2" hits="1"/>'
            '</lines></class>')
        self.assertTrue(ok)
        self.assertIn("duplicate class filenames", self.stderr())

    def test_negative_hits_are_rejected(self):
        self.assertFalse(self.check(
            '<class name="a" filename="a.cpp"><lines><line number="1" hits="-1"/>'
            '</lines></class>'))
        self.assertIn("non-negative integer", self.stderr())

    def test_missing_hits_attribute_is_rejected(self):
        self.assertFalse(self.check(
            '<class name="a" filename="a.cpp"><lines><line number="1"/></lines></class>'))

    def test_dotdot_filename_is_rejected(self):
        self.assertFalse(self.check(
            '<class name="a" filename="../a.cpp"><lines><line number="1" hits="1"/>'
            '</lines></class>'))
        self.assertIn("cannot match a repository path", self.stderr())

    def test_a_bad_line_inside_methods_is_also_caught(self):
        """GitLab reads those as class lines, so the checker must too."""
        self.assertFalse(self.check(
            '<class name="a" filename="a.cpp"><methods><method name="f">'
            '<lines><line number="1" hits="1.5"/></lines></method></methods>'
            '<lines><line number="2" hits="1"/></lines></class>'))

    def test_truncated_xml_is_rejected(self):
        self.assertFalse(conv.check_document("<coverage><packages>", self.reporter))
        self.assertIn("not well-formed", self.stderr())

    def test_large_hits_are_accepted(self):
        self.assertTrue(self.check(
            '<class name="a" filename="a.cpp"><lines>'
            '<line number="999999" hits="18446744073709551616"/></lines></class>'))


# --------------------------------------------------------------------------
# CLI behaviour
# --------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.info = write(self.dir, "c.info",
                          "SF:/r/a.cpp\nDA:1,1\nDA:2,0\nBRDA:1,0,0,1\nBRDA:1,0,1,0\n"
                          "FN:1,f\nFNDA:1,f\nend_of_record\n")

    def run_it(self, extra=()):
        out = os.path.join(self.dir, "c.xml")
        code, err, stdout = run_converter(
            ["-i", self.info, "-o", out, "--root", "/r", "--timestamp", "1"] + list(extra))
        return code, err, stdout, out

    def test_directory_as_input_is_a_clean_error(self):
        """regression: a directory passed to -i raised IsADirectoryError.

        os.path.exists() is true for a directory, so the pre-check passed and
        open() blew up with a traceback. A glob matching a directory is an easy
        CI mistake and deserves the same treatment as a missing file.
        """
        target = os.path.join(self.dir, "adir")
        os.makedirs(target)
        code, err, _ = run_converter(["-i", target, "-o", "-", "--root", "/r"])
        self.assertEqual(1, code)
        self.assertIn("not a file", err)
        self.assertIn("adir", err)
        self.assertNotIn("Traceback", err)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root ignores file permissions")
    def test_unreadable_input_is_a_clean_error(self):
        blocked = write(self.dir, "blocked.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        os.chmod(blocked, 0)
        try:
            code, err, _ = run_converter(["-i", blocked, "-o", "-", "--root", "/r"])
            self.assertEqual(1, code)
            self.assertIn("cannot read", err)
            self.assertNotIn("Traceback", err)
        finally:
            os.chmod(blocked, 0o644)

    def test_error_names_missing_da_records_instead_of_blaming_paths(self):
        """regression: this case used to print "after path mapping ... Check
        --root/--strip-prefix", sending the reader after a path problem that did
        not exist."""
        info = write(self.dir, "bad.info",
                     "SF:/r/a.cpp\nDA:x,y\nDA:nope\nend_of_record\n")
        code, err, _ = run_converter(["-i", info, "-o", "-", "--root", "/r"])
        self.assertEqual(1, code)
        self.assertIn("no usable DA (line) records", err)
        self.assertIn("not a path problem", err)
        self.assertNotIn("Check --root", err)

    def test_error_lists_every_reason_that_applied(self):
        info = write(self.dir, "mixed.info",
                     "SF:/usr/include/x.h\nDA:1,1\nend_of_record\n"
                     "SF:/r/keep.cpp\nDA:nope\nend_of_record\n"
                     "SF:/r/tests/t.cpp\nDA:1,1\nend_of_record\n")
        code, err, _ = run_converter(["-i", info, "-o", "-", "--root", "/r",
                                      "--exclude", "tests/*"])
        self.assertEqual(1, code)
        self.assertIn("--include/--exclude removed", err)
        self.assertIn("outside --root", err)
        self.assertIn("no usable DA (line) records", err)

    def test_error_when_sf_records_yield_nothing_at_all(self):
        info = write(self.dir, "odd.info", "SF:/r\nend_of_record\n")
        code, err, _ = run_converter(["-i", info, "-o", "-", "--root", "/r"])
        self.assertEqual(1, code)
        self.assertIn("nothing usable in them", err)

    def test_version_and_help_exit_cleanly(self):
        for flag in ("--version", "--help"):
            with self.assertRaises(SystemExit) as caught:
                run_converter([flag])
            self.assertEqual(0, caught.exception.code, flag)

    def test_summary_reports_all_three_rates(self):
        code, err, _, _ = self.run_it(["--summary"])
        self.assertEqual(0, code, err)
        self.assertIn("lines......: 50.0% (1 of 2 lines)", err)
        self.assertIn("functions..: 100.0% (1 of 1 functions)", err)
        self.assertIn("branches...: 50.0% (1 of 2 branches)", err)

    def test_summary_omits_branches_when_there_are_none(self):
        info = write(self.dir, "nb.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "nb.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--summary"])
        self.assertEqual(0, code, err)
        self.assertIn("lines......:", err)
        self.assertNotIn("branches...:", err)

    def test_summary_with_no_functions_does_not_divide_by_zero(self):
        info = write(self.dir, "nf.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "nf.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--summary"])
        self.assertEqual(0, code, err)
        self.assertIn("functions..: 0.0% (0 of 0 functions)", err)

    def test_no_branches_also_hides_them_from_the_summary(self):
        """Documented consequence: the summary describes the emitted report."""
        code, err, _, _ = self.run_it(["--summary", "--no-branches"])
        self.assertEqual(0, code, err)
        self.assertIn("lines......:", err)
        self.assertNotIn("branches...:", err)

    def test_quiet_suppresses_the_info_line_but_not_warnings(self):
        code, err, _, _ = self.run_it(["-q", "--methods"])
        self.assertEqual(0, code, err)
        self.assertNotIn("wrote ", err)
        self.assertIn("--methods", err)

    def test_verbose_reports_the_root_and_test_names(self):
        info = write(self.dir, "v.info", "TN:unit\nSF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "v.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "-v"])
        self.assertEqual(0, code, err)
        self.assertIn("debug: root: /r", err)
        self.assertIn("test names: unit", err)

    def test_invalid_source_date_epoch_falls_back_silently(self):
        os.environ["SOURCE_DATE_EPOCH"] = "not-a-number"
        try:
            code, err, _, out = self.run_it([])
            self.assertEqual(0, code, err)
            stamp = ET.parse(out).getroot().get("timestamp")
            self.assertTrue(stamp.isdigit())
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]

    def test_explicit_timestamp_beats_source_date_epoch(self):
        os.environ["SOURCE_DATE_EPOCH"] = "111"
        try:
            out = os.path.join(self.dir, "t.xml")
            code, err, _ = run_converter(["-i", self.info, "-o", out, "--root", "/r",
                                          "--timestamp", "222"])
            self.assertEqual(0, code, err)
            self.assertEqual("222", ET.parse(out).getroot().get("timestamp"))
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]

    def test_missing_output_directory_is_created(self):
        out = os.path.join(self.dir, "new", "deeper", "c.xml")
        code, err, _ = run_converter(["-i", self.info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertTrue(os.path.exists(out))

    def test_existing_output_is_overwritten(self):
        out = os.path.join(self.dir, "c.xml")
        with open(out, "w", encoding="utf-8") as handle:
            handle.write("stale content")
        code, err, _ = run_converter(["-i", self.info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        with open(out, encoding="utf-8") as handle:
            self.assertNotIn("stale", handle.read())

    def test_empty_but_existing_tracefile_alongside_a_good_one(self):
        empty = write(self.dir, "empty.info", "")
        out = os.path.join(self.dir, "m.xml")
        code, err, _ = run_converter(["-i", empty, self.info, "-o", out,
                                      "--root", "/r", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1, 2: 0}}, gitlab_view(out))

    def test_info_line_reports_the_payload_estimate(self):
        code, err, _, _ = self.run_it([])
        self.assertEqual(0, code, err)
        self.assertIn("merged payload about", err)
        self.assertIn("byte ceiling", err)

    def test_stdout_output_is_not_polluted_by_diagnostics(self):
        code, err, stdout = run_converter(
            ["-i", self.info, "-o", "-", "--root", "/r", "--timestamp", "1",
             "--summary", "--methods", "-v"])
        self.assertEqual(0, code, err)
        self.assertTrue(stdout.startswith("<?xml"))
        self.assertTrue(stdout.rstrip().endswith("</coverage>"))
        self.assertNotIn("debug", stdout)
        self.assertNotIn("lines......", stdout)


# --------------------------------------------------------------------------
# payload estimator
# --------------------------------------------------------------------------


class PayloadEstimateTests(unittest.TestCase):
    def python_json_size(self, merged):
        """Model Ruby's JSON.generate: raw UTF-8, no backslash-u escaping."""
        payload = {"files": {path: {str(n): h for n, h in cov.lines.items()}
                             for path, cov in merged.items()}}
        return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                   .encode("utf-8"))

    def test_empty_report(self):
        self.assertEqual(len('{"files":{}}'), conv.estimated_gitlab_payload_bytes({}))

    def test_single_file_single_line(self):
        merged = {"a.cpp": coverage_of(lines=[(1, 2)])}
        self.assertEqual(self.python_json_size(merged),
                         conv.estimated_gitlab_payload_bytes(merged))

    def test_many_files_and_wide_numbers(self):
        merged = {
            "src/a.cpp": coverage_of(lines=[(1, 0), (2, 999999), (1000000, 1)]),
            "src/deep/nested/b.cpp": coverage_of(lines=[(7, 2 ** 70)]),
            "c.cpp": coverage_of(lines=[(1, 1)]),
        }
        self.assertEqual(self.python_json_size(merged),
                         conv.estimated_gitlab_payload_bytes(merged))

    def test_file_with_no_lines_still_costs_its_key(self):
        merged = {"a.cpp": coverage_of()}
        self.assertEqual(self.python_json_size(merged),
                         conv.estimated_gitlab_payload_bytes(merged))

    def test_quotes_and_backslashes_in_paths(self):
        merged = {'a"b\\c.cpp': coverage_of(lines=[(1, 1)])}
        self.assertEqual(self.python_json_size(merged),
                         conv.estimated_gitlab_payload_bytes(merged))

    def test_estimate_matches_ruby_for_non_ascii_paths(self):
        """regression: the estimate used to escape non-ASCII, over-counting.

        json.dumps defaults to ensure_ascii=True and expands 'é' to a six-byte
        escape, while Ruby's JSON.generate emits raw UTF-8. Verified against
        ruby 3.3.8: {"files":{"src/café/naïve.cpp":{"1":2}}} is 42 bytes; the
        estimator used to report 50.
        """
        merged = {"src/café/naïve.cpp": coverage_of(lines=[(1, 2)])}
        self.assertEqual(42, conv.estimated_gitlab_payload_bytes(merged))

    def test_estimate_uses_the_sanitised_path(self):
        """A lone surrogate reaches the XML as U+FFFD, so size that spelling."""
        merged = {"bad\udcffname.cpp": coverage_of(lines=[(1, 1)])}
        expected = {"bad�name.cpp": coverage_of(lines=[(1, 1)])}
        self.assertEqual(self.python_json_size(expected),
                         conv.estimated_gitlab_payload_bytes(merged))

    def test_estimate_grows_monotonically_with_lines(self):
        smaller = {"a.cpp": coverage_of(lines=[(1, 1)])}
        larger = {"a.cpp": coverage_of(lines=[(1, 1), (2, 1)])}
        self.assertLess(conv.estimated_gitlab_payload_bytes(smaller),
                        conv.estimated_gitlab_payload_bytes(larger))


# --------------------------------------------------------------------------
# GitLab contract re-checks that only matter at the boundaries
# --------------------------------------------------------------------------


class GitLabBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def parse_xml(self, xml):
        path = write(self.dir, "t.xml", xml)
        return gitlab.parse(path).files

    def test_class_with_no_lines_is_not_recorded(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><methods/><lines/></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({}, self.parse_xml(xml))

    def test_empty_filename_leaks_its_lines_into_the_next_class(self):
        """Why the converter guarantees a non-empty filename on every class.

        GitLab skips a class whose filename attribute is blank, but its line
        buffer is only reset on a *successful* </class>, so the skipped class's
        lines are merged into the next class that does have a filename. Unlike
        the <sources> variant of this defect, no <sources> element is needed to
        trigger it.
        """
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="1"/></lines></class>'
               '<class name="b" filename=""><lines>'
               '<line number="2" hits="5"/></lines></class>'
               '<class name="c" filename="c.cpp"><lines>'
               '<line number="3" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {1: 1}, "c.cpp": {2: 5, 3: 1}},
                         self.parse_xml(xml))

    def test_hits_may_exceed_64_bits(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="18446744073709551616"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {1: 18446744073709551616}}, self.parse_xml(xml))

    def test_whitespace_around_integers_is_accepted_by_ruby(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number=" 1 " hits=" 2 "/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {1: 2}}, self.parse_xml(xml))

    def test_hex_hits_would_be_accepted_as_hex(self):
        """Another reason never to hand-format these numbers."""
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="0x10"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {1: 16}}, self.parse_xml(xml))

    def test_more_than_max_sources_are_not_all_tried(self):
        sources = "".join("<source>/builds/g/p/d%d</source>" % i for i in range(150))
        xml = ('<coverage><sources>%s</sources>'
               '<packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>' % sources)
        path = write(self.dir, "s.xml", xml)
        # The only matching candidate sits past the 100-source cutoff.
        files = gitlab.parse(path, "g/p", ["d149/a.cpp"]).files
        self.assertEqual({}, files)



# --------------------------------------------------------------------------
# timestamps and environment
# --------------------------------------------------------------------------


class TimestampAndEnvTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.info = write(self.dir, "c.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")

    def stamp(self, extra=()):
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", self.info, "-o", out, "--root", "/r"] + list(extra))
        self.assertEqual(0, code, err)
        return ET.parse(out).getroot().get("timestamp")

    def test_timestamp_zero_is_honoured_not_treated_as_missing(self):
        """A falsy-but-valid value must survive the default handling."""
        self.assertEqual("0", self.stamp(["--timestamp", "0"]))

    def test_negative_timestamp_is_passed_through(self):
        self.assertEqual("-5", self.stamp(["--timestamp", "-5"]))

    def test_source_date_epoch_zero_is_honoured(self):
        os.environ["SOURCE_DATE_EPOCH"] = "0"
        try:
            self.assertEqual("0", self.stamp())
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]

    def test_empty_source_date_epoch_falls_back_to_now(self):
        os.environ["SOURCE_DATE_EPOCH"] = ""
        try:
            self.assertTrue(int(self.stamp()) > 0)
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]

    def test_resolve_timestamp_helper(self):
        self.assertEqual(0, conv.resolve_timestamp(0))
        self.assertEqual(99, conv.resolve_timestamp(99))
        os.environ["SOURCE_DATE_EPOCH"] = "77"
        try:
            self.assertEqual(77, conv.resolve_timestamp(None))
            self.assertEqual(5, conv.resolve_timestamp(5), "explicit wins")
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]


# --------------------------------------------------------------------------
# input de-duplication
# --------------------------------------------------------------------------


class InputDeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.text = "SF:/r/a.cpp\nDA:1,2\nend_of_record\n"
        self.info = write(self.dir, "c.info", self.text)

    def test_symlink_to_the_same_tracefile_is_read_once(self):
        link = os.path.join(self.dir, "link.info")
        os.symlink(self.info, link)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", self.info, link, "-o", out,
                                      "--root", "/r", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertIn("more than once", err)
        self.assertEqual({"a.cpp": {1: 2}}, gitlab_view(out))

    def test_stdin_listed_twice_is_read_once(self):
        saved = sys.stdin
        sys.stdin = io.StringIO(self.text)
        try:
            code, err, stdout = run_converter(
                ["-i", "-", "-", "-o", "-", "--root", "/r", "--timestamp", "1"])
        finally:
            sys.stdin = saved
        self.assertEqual(0, code, err)
        self.assertIn("more than once", err)
        self.assertIn('hits="2"', stdout)

    def test_distinct_copies_of_the_same_content_do_sum(self):
        """Only identical paths are de-duplicated, not identical content."""
        twin = write(self.dir, "twin.info", self.text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", self.info, twin, "-o", out,
                                      "--root", "/r", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertNotIn("more than once", err)
        self.assertEqual({"a.cpp": {1: 4}}, gitlab_view(out))

    def test_same_sf_from_two_inputs_with_different_test_names(self):
        one = write(self.dir, "one.info", "TN:unit\nSF:/r/a.cpp\nDA:1,2\nend_of_record\n")
        two = write(self.dir, "two.info", "TN:regr\nSF:/r/a.cpp\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", one, two, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 5}}, gitlab_view(out))


# --------------------------------------------------------------------------
# --root resolution
# --------------------------------------------------------------------------


class RootResolutionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_relative_root_is_resolved_against_the_cwd(self):
        work = os.path.join(self.dir, "work", "repo")
        os.makedirs(work)
        info = write(self.dir, "c.info",
                     "SF:%s/src/a.cpp\nDA:1,1\nend_of_record\n" % work)
        out = os.path.join(self.dir, "c.xml")
        saved = os.getcwd()
        try:
            os.chdir(os.path.join(self.dir, "work"))
            code, err, _ = run_converter(["-i", info, "-o", out, "--root", "repo",
                                          "--timestamp", "1"])
        finally:
            os.chdir(saved)
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_tilde_in_root_is_expanded(self):
        home = os.path.join(self.dir, "home")
        os.makedirs(os.path.join(home, "repo", "src"))
        info = write(self.dir, "c.info",
                     "SF:%s/repo/src/a.cpp\nDA:1,1\nend_of_record\n" % home)
        out = os.path.join(self.dir, "c.xml")
        saved = os.environ.get("HOME")
        os.environ["HOME"] = home
        try:
            code, err, _ = run_converter(["-i", info, "-o", out, "--root", "~/repo",
                                          "--timestamp", "1"])
        finally:
            if saved is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = saved
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_empty_strip_prefix_is_ignored(self):
        info = write(self.dir, "c.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--strip-prefix", "", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_strip_prefix_written_with_backslashes(self):
        info = write(self.dir, "c.info",
                     "SF:C:\\b\\src\\a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/nowhere",
                                      "--strip-prefix", "C:\\b", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_windows_root_should_match_a_windows_sf_path(self):
        """regression: normalise_root did not recognise a drive-letter root.

        PathMapper.map treats "C:/build/src/a.cpp" as absolute, but
        normalise_root ran --root through os.path.abspath, which reads
        "C:/build" as *relative* and prepends the cwd. The root became
        "<cwd>/C:/build", nothing matched it, and the error pointed at --root
        while quoting a path the user never typed.
        """
        info = write(self.dir, "w.info",
                     "SF:C:\\build\\src\\a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "w.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "C:/build",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_windows_root_with_a_trailing_slash(self):
        info = write(self.dir, "w.info",
                     "SF:C:\\build\\src\\a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "w.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "C:/build/",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_realpath_does_not_corrupt_a_windows_path(self):
        """realpath can only resolve POSIX paths; a drive path must pass through."""
        info = write(self.dir, "w2.info",
                     "SF:C:\\build\\src\\a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "w2.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "C:/build",
                                      "--realpath", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"src/a.cpp": {1: 1}}, gitlab_view(out))

    def test_normalise_root_helper_handles_drive_letters(self):
        self.assertEqual("C:/build", conv.normalise_root("C:/build", realpath=False))
        self.assertEqual("C:/build", conv.normalise_root("C:/build/", realpath=False))
        self.assertEqual("C:/build", conv.normalise_root("C:\\build", realpath=True))

    def test_outside_root_keep_may_collide_with_a_real_repo_path(self):
        """Documented consequence of --outside-root keep: paths can merge."""
        info = write(self.dir, "c.info",
                     "SF:/usr/include/x.h\nDA:1,2\nend_of_record\n"
                     "SF:/r/usr/include/x.h\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--outside-root", "keep", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertIn("source paths merged onto one repo path", err)
        self.assertEqual({"usr/include/x.h": {1: 5}}, gitlab_view(out))


# --------------------------------------------------------------------------
# writing the output file
# --------------------------------------------------------------------------


class OutputWritingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.info = write(self.dir, "c.info", "SF:/r/a.cpp\nDA:1,1\nend_of_record\n")

    def test_output_path_that_is_a_directory_should_be_a_clean_error(self):
        """regression: -o <existing directory> used to raise IsADirectoryError.

        The read side validated its paths while the write side had no error
        handling at all, so any unwritable destination ended in a traceback.
        """
        target = os.path.join(self.dir, "outdir")
        os.makedirs(target)
        code, err, _ = run_converter(["-i", self.info, "-o", target, "--root", "/r"])
        self.assertEqual(1, code)
        self.assertNotIn("Traceback", err)
        self.assertIn("cannot write", err)
        self.assertIn("outdir", err)

    def test_output_path_under_a_file_should_be_a_clean_error(self):
        """regression: a parent component that is a file used to raise
        NotADirectoryError from os.makedirs."""
        target = os.path.join(self.dir, "c.info", "sub", "out.xml")
        code, err, _ = run_converter(["-i", self.info, "-o", target, "--root", "/r"])
        self.assertEqual(1, code)
        self.assertNotIn("Traceback", err)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root ignores directory permissions")
    def test_unwritable_output_directory_should_be_a_clean_error(self):
        """regression: an unwritable destination used to raise
        PermissionError."""
        blocked = os.path.join(self.dir, "ro")
        os.makedirs(blocked)
        os.chmod(blocked, 0o500)
        try:
            code, err, _ = run_converter(
                ["-i", self.info, "-o", os.path.join(blocked, "c.xml"), "--root", "/r"])
            self.assertEqual(1, code)
            self.assertNotIn("Traceback", err)
        finally:
            os.chmod(blocked, 0o700)

    def test_output_is_written_with_unix_line_endings(self):
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", self.info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        with open(out, "rb") as handle:
            self.assertNotIn(b"\r\n", handle.read())

    def test_output_is_valid_utf8(self):
        info = write(self.dir, "u.info",
                     "SF:/r/rocket\U0001f680.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "u.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        with open(out, "rb") as handle:
            handle.read().decode("utf-8")


# --------------------------------------------------------------------------
# path sanitisation collisions
# --------------------------------------------------------------------------


class SanitisationCollisionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_paths_differing_only_in_illegal_bytes_should_not_double_count(self):
        """BUG: two files can collapse to one <class filename> and be summed.

        Merging happens on the raw relative path, but the XML carries the
        sanitised spelling, so two paths differing only in bytes that become
        U+FFFD produce two <class> elements with the same filename. GitLab's
        add_file then sums them: the converter reports two files and two lines
        while GitLab stores one file whose line 1 has 2+3=5 hits. The totals and
        the payload estimate are both wrong, and coverage from two different
        files is silently combined. --check does warn about the duplicate.
        """
        info = write_bytes(self.dir, "c.info",
                           b"SF:/r/bad\xffname.cpp\nDA:1,2\nend_of_record\n"
                           b"SF:/r/bad\xfename.cpp\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(len(names), len(set(names)),
                         "every <class> filename must be unique")

    def test_collision_merges_and_reports_it(self):
        """The merge is announced, and --check finds no duplicate to report."""
        info = write_bytes(self.dir, "c.info",
                           b"SF:/r/bad\xffname.cpp\nDA:1,2\nend_of_record\n"
                           b"SF:/r/bad\xfename.cpp\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--check"])
        self.assertEqual(0, code, err)
        self.assertIn("source paths merged onto one repo path", err)
        self.assertNotIn("duplicate class filenames", err)

    def test_collision_totals_match_what_gitlab_stores(self):
        """The converter's own counts must agree with the merged report."""
        info = write_bytes(self.dir, "c.info",
                           b"SF:/r/bad\xffname.cpp\nDA:1,2\nend_of_record\n"
                           b"SF:/r/bad\xfename.cpp\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertIn("1 files, 1 lines", err)
        self.assertEqual({"bad\ufffdname.cpp": {1: 5}}, gitlab_view(out))


# --------------------------------------------------------------------------
# <sources> resolution, end to end
# --------------------------------------------------------------------------


class SourcesIntegrationTests(unittest.TestCase):
    """Run real converter output through GitLab's resolution algorithm."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.info = write(self.dir, "c.info",
                          "SF:/builds/g/p/src/a.cpp\nDA:1,1\nend_of_record\n")

    def convert(self, extra=()):
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", self.info, "-o", out, "--root", "/builds/g/p",
             "--timestamp", "1"] + list(extra))
        self.assertEqual(0, code, err)
        return out

    def test_without_sources_the_filename_is_used_verbatim(self):
        out = self.convert()
        files = gitlab.parse(out, "g/p", ["src/a.cpp"]).files
        self.assertEqual({"src/a.cpp": {1: 1}}, files)

    def test_a_source_equal_to_the_project_dir_contributes_nothing(self):
        """The remainder after "g/p/" is empty, so GitLab drops the source."""
        out = self.convert(["--source", "/builds/g/p/"])
        files = gitlab.parse(out, "g/p", ["src/a.cpp"]).files
        self.assertEqual({"src/a.cpp": {1: 1}}, files)

    def test_a_deeper_source_makes_gitlab_prepend_it(self):
        out = self.convert(["--source", "/builds/g/p/sub"])
        files = gitlab.parse(out, "g/p", ["sub/src/a.cpp"]).files
        self.assertEqual({"sub/src/a.cpp": {1: 1}}, files)

    def test_a_deeper_source_that_does_not_exist_drops_the_class(self):
        out = self.convert(["--source", "/builds/g/p/sub"])
        files = gitlab.parse(out, "g/p", ["src/a.cpp"]).files
        self.assertEqual({}, files)

    def test_duplicate_source_entries_are_both_emitted(self):
        out = self.convert(["--source", "/x", "--source", "/x"])
        sources = [s.text for s in ET.parse(out).getroot().iter("source")]
        self.assertEqual(["/x", "/x"], sources)

    def test_source_containing_a_newline_still_parses(self):
        out = self.convert(["--source", "a\nb"])
        self.assertEqual("a\nb", ET.parse(out).getroot().find(".//source").text)

    def test_empty_source_value_is_emitted_and_ignored_by_gitlab(self):
        out = self.convert(["--source", ""])
        root = ET.parse(out).getroot()
        self.assertEqual(1, len(list(root.iter("source"))))
        files = gitlab.parse(out, "g/p", ["src/a.cpp"]).files
        self.assertEqual({"src/a.cpp": {1: 1}}, files)


# --------------------------------------------------------------------------
# remaining behaviour
# --------------------------------------------------------------------------


class MiscBehaviourTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def convert(self, text, extra=(), root="/r"):
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", root, "--timestamp", "1"] + list(extra))
        return code, err, out

    def test_output_is_independent_of_record_order(self):
        first = write(self.dir, "1.info",
                      "SF:/r/b.cpp\nDA:1,1\nend_of_record\n"
                      "SF:/r/a.cpp\nDA:2,1\nend_of_record\n")
        second = write(self.dir, "2.info",
                       "SF:/r/a.cpp\nDA:2,1\nend_of_record\n"
                       "SF:/r/b.cpp\nDA:1,1\nend_of_record\n")
        one = os.path.join(self.dir, "1.xml")
        two = os.path.join(self.dir, "2.xml")
        run_converter(["-i", first, "-o", one, "--root", "/r", "--timestamp", "1"])
        run_converter(["-i", second, "-o", two, "--root", "/r", "--timestamp", "1"])
        with open(one, "rb") as a, open(two, "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_unicode_digits_are_normalised_to_ascii(self):
        """int() accepts them; Ruby would not, so they must not be passed on."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:\uff11,\uff15\nend_of_record\n")
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//line")
        self.assertEqual(("1", "5"), (line.get("number"), line.get("hits")))

    def test_utf16_tracefile(self):
        payload = "SF:/r/caf\u00e9.cpp\nDA:1,1\nend_of_record\n".encode("utf-16")
        info = write_bytes(self.dir, "u16.info", payload)
        out = os.path.join(self.dir, "u16.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1", "--encoding", "utf-16"])
        self.assertEqual(0, code, err)
        self.assertEqual(["caf\u00e9.cpp"], list(gitlab_view(out)))

    def test_exclude_pattern_must_be_relative(self):
        """Patterns are matched against repo-relative paths, never absolute."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1\nend_of_record\n",
                                      ["--exclude", "/r/*"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_tracefile_of_only_comments_is_an_error(self):
        code, err, _ = self.convert("# nothing here\n# at all\n")
        self.assertEqual(1, code)
        self.assertIn("no SF records", err)

    def test_tracefile_of_only_end_of_record(self):
        code, err, _ = self.convert("end_of_record\nend_of_record\n")
        self.assertEqual(1, code)
        self.assertIn("no SF records", err)

    def test_orphan_branch_warning_also_fires_with_no_branches(self):
        """Current behaviour: pruning is reported even when branches are not
        emitted, so the warning describes work that had no effect."""
        code, err, _ = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nBRDA:99,0,0,1\nend_of_record\n", ["--no-branches"])
        self.assertEqual(0, code, err)
        self.assertIn("branch records on lines with no DA record dropped", err)

    def test_same_function_name_with_two_start_lines_keeps_the_last(self):
        """Ambiguous input; documented so a change of mind is visible."""
        code, err, out = self.convert(
            "TN:a\nSF:/r/a.cpp\nDA:1,1\nFN:10,f\nFNDA:1,f\nend_of_record\n"
            "TN:b\nSF:/r/a.cpp\nDA:1,1\nFN:20,f\nFNDA:1,f\nend_of_record\n",
            ["--methods"])
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//method/lines/line")
        self.assertEqual(("20", "2"), (line.get("number"), line.get("hits")))

    def test_function_name_with_a_tab_is_escaped(self):
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nFN:1,f\tg\nFNDA:1,f\tg\nend_of_record\n",
            ["--methods"])
        self.assertEqual(0, code, err)
        self.assertEqual("f\tg", ET.parse(out).getroot().find(".//method").get("name"))

    def test_many_packages_are_sorted(self):
        blocks = "".join("SF:/r/%s/a.cpp\nDA:1,1\nend_of_record\n" % d
                         for d in ("zeta", "alpha", "mid"))
        code, err, out = self.convert(blocks)
        self.assertEqual(0, code, err)
        names = [p.get("name") for p in ET.parse(out).getroot().iter("package")]
        self.assertEqual(["alpha", "mid", "zeta"], names)

    def test_check_handles_a_line_outside_any_class(self):
        reporter = conv.Reporter(quiet=True)
        saved, sys.stderr = sys.stderr, io.StringIO()
        try:
            ok = conv.check_document(
                '<coverage><lines><line number="1" hits="1"/></lines></coverage>',
                reporter)
            output = sys.stderr.getvalue()
        finally:
            sys.stderr = saved
        self.assertFalse(ok)
        self.assertIn("no <class> elements", output)

    def test_payload_estimate_comma_accounting_over_many_files(self):
        merged = {}
        for index in range(25):
            merged["src/f%02d.cpp" % index] = coverage_of(
                lines=[(n, n % 4) for n in range(1, 12)])
        payload = {"files": {path: {str(n): h for n, h in cov.lines.items()}
                             for path, cov in merged.items()}}
        exact = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                    .encode("utf-8"))
        self.assertEqual(exact, conv.estimated_gitlab_payload_bytes(merged))


if __name__ == "__main__":
    unittest.main(verbosity=2)
