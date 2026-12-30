#!/usr/bin/env python3
"""Tests for fastcov_lcov_to_cobertura.

Standard library only, runs on Python 3.9+:

    python3.9 -m unittest discover -s tests -v

Every assertion about GitLab's behaviour is checked against
tests/gitlab_parser_sim.py, a port of GitLab v19.3.3-ee's
lib/gitlab/ci/parsers/coverage/documents/cobertura_document.rb and
lib/gitlab/ci/reports/coverage_report.rb.  The Ruby Integer() emulation in
that port was verified against ruby 3.3.8.
"""

import io
import json
import os
import subprocess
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


def write(directory, name, text):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def run_converter(argv):
    """Run main() with stderr captured; return (exit code, stderr text)."""
    saved_err, saved_out = sys.stderr, sys.stdout
    sys.stderr = io.StringIO()
    sys.stdout = io.StringIO()
    try:
        code = conv.main(argv)
        return code, sys.stderr.getvalue(), sys.stdout.getvalue()
    finally:
        sys.stderr, sys.stdout = saved_err, saved_out


def gitlab_view(xml_path, project_path=None, worktree=None):
    """What GitLab's coverage report would contain after parsing xml_path."""
    return gitlab.parse(xml_path, project_path, worktree).files


BASIC_INFO = """TN:unit
SF:/builds/grp/prj/src/math/ops.cpp
FN:3,_ZN5mathx5clampEiii
FNDA:2,_ZN5mathx5clampEiii
FNF:1
FNH:1
BRDA:4,0,0,1
BRDA:4,0,1,0
BRF:2
BRH:1
DA:3,2
DA:4,2
DA:5,0
LF:3
LH:2
end_of_record
"""


class PathMappingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_absolute_paths_become_repo_relative(self):
        info = write(self.dir, "c.info", BASIC_INFO)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", "/builds/grp/prj", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        names = [c.get("filename") for c in root.iter("class")]
        self.assertEqual(["src/math/ops.cpp"], names)

    def test_no_sources_element_by_default(self):
        """GitLab uses filename verbatim only when no <source> was collected."""
        info = write(self.dir, "c.info", BASIC_INFO)
        out = os.path.join(self.dir, "c.xml")
        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj", "--timestamp", "1"])
        root = ET.parse(out).getroot()
        self.assertEqual([], list(root.iter("source")))
        # And GitLab therefore sees the path unchanged, with no worktree lookup.
        view = gitlab_view(out, "grp/prj", ["src/math/ops.cpp"])
        self.assertEqual({"src/math/ops.cpp": {3: 2, 4: 2, 5: 0}}, view)

    def test_sources_outside_root_are_dropped(self):
        info = write(self.dir, "c.info", BASIC_INFO + """TN:unit
SF:/usr/include/c++/12/vector
DA:1,1
end_of_record
""")
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", "/builds/grp/prj", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(["src/math/ops.cpp"], names)

    def test_outside_root_error_mode(self):
        info = write(self.dir, "c.info", """SF:/elsewhere/a.cpp
DA:1,1
end_of_record
""")
        out = os.path.join(self.dir, "c.xml")
        with self.assertRaises(SystemExit):
            run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj",
                           "--outside-root", "error"])

    def test_strip_prefix_rewrites_container_paths(self):
        info = write(self.dir, "c.info", BASIC_INFO)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", "/home/ci/checkout",
             "--strip-prefix", "/builds/grp/prj", "--timestamp", "1"])
        self.assertEqual(0, code, err)
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(["src/math/ops.cpp"], names)

    def test_no_filename_is_ever_absolute_or_dotdot(self):
        info = write(self.dir, "c.info", """SF:/builds/grp/prj/../outside/a.cpp
DA:1,1
end_of_record
SF:/builds/grp/prj/src/ok.cpp
DA:1,1
end_of_record
""")
        out = os.path.join(self.dir, "c.xml")
        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj", "--timestamp", "1"])
        for klass in ET.parse(out).getroot().iter("class"):
            name = klass.get("filename")
            self.assertFalse(name.startswith("/"), name)
            self.assertNotIn("..", name)

    def test_include_and_exclude_globs(self):
        info = write(self.dir, "c.info", BASIC_INFO + """SF:/builds/grp/prj/tests/main.cpp
DA:1,1
end_of_record
""")
        out = os.path.join(self.dir, "c.xml")
        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj",
                       "--exclude", "tests/*", "--timestamp", "1"])
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(["src/math/ops.cpp"], names)

        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj",
                       "--include", "tests/*", "--timestamp", "1"])
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(["tests/main.cpp"], names)


class RecordParsingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def convert(self, info_text, extra=()):
        info = write(self.dir, "c.info", info_text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(
            ["-i", info, "-o", out, "--root", "/r", "--timestamp", "1"] + list(extra))
        return code, err, out

    def test_duplicate_sf_blocks_are_summed(self):
        """fastcov writes one TN/SF block per test name; hits must add up."""
        text = """TN:unit
SF:/r/a.cpp
DA:1,2
BRDA:1,0,0,1
end_of_record
TN:regression
SF:/r/a.cpp
DA:1,3
BRDA:1,0,0,4
end_of_record
"""
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        classes = list(ET.parse(out).getroot().iter("class"))
        self.assertEqual(1, len(classes), "one <class> per source file")
        self.assertEqual("5", classes[0].find("lines/line").get("hits"))

    def test_da_checksum_field_tolerated(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,4,e0d123ab\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("4", ET.parse(out).getroot().find(".//line").get("hits"))

    def test_scientific_notation_is_repaired_not_passed_through(self):
        """Passing 1e3 through would make GitLab discard the whole report."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,1e3\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("1000", ET.parse(out).getroot().find(".//line").get("hits"))
        # Prove GitLab accepts the repaired value.
        self.assertEqual({"a.cpp": {1: 1000}}, gitlab_view(out))

    def test_negative_counts_clamped(self):
        code, err, out = self.convert("SF:/r/a.cpp\nDA:1,-7\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("0", ET.parse(out).getroot().find(".//line").get("hits"))

    def test_line_numbers_are_never_zero_padded(self):
        """Ruby Integer('013') is 11 in octal terms - GitLab would annotate line 11."""
        code, err, out = self.convert("SF:/r/a.cpp\nDA:013,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual("13", ET.parse(out).getroot().find(".//line").get("number"))
        self.assertEqual({"a.cpp": {13: 1}}, gitlab_view(out))

    def test_malformed_records_are_skipped_not_fatal(self):
        text = """SF:/r/a.cpp
DA:1,1
DA:2
DA:,9
DA:3,abc
BRDA:1,0
NOT_A_RECORD
totally bogus line
end_of_record
"""
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_brda_dash_counts_as_untaken(self):
        text = "SF:/r/a.cpp\nDA:1,1\nBRDA:1,0,0,-\nBRDA:1,0,1,5\nend_of_record\n"
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        line = ET.parse(out).getroot().find(".//line")
        self.assertEqual("true", line.get("branch"))
        self.assertEqual("50% (1/2)", line.get("condition-coverage"))

    def test_branches_on_lines_without_da_are_dropped(self):
        """Cobertura cannot express them, and inventing the line would lie."""
        text = "SF:/r/a.cpp\nDA:1,1\nBRDA:99,0,0,1\nend_of_record\n"
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual(["1"], [l.get("number") for l in root.iter("line")])
        self.assertEqual("0", root.get("branches-valid"))

    def test_fn_name_containing_commas(self):
        text = ("SF:/r/a.cpp\nDA:1,1\n"
                "FN:20,void f<int, char>(int)\n"
                "FNDA:5,void f<int, char>(int)\n"
                "end_of_record\n")
        code, err, out = self.convert(text, ["--methods"])
        self.assertEqual(0, code, err)
        methods = list(ET.parse(out).getroot().iter("method"))
        self.assertEqual(1, len(methods))
        self.assertEqual("void f<int, char>(int)", methods[0].get("name"))

    def test_lcov2_three_field_fn_record(self):
        text = ("SF:/r/a.cpp\nDA:1,1\n"
                "FN:10,14,_ZN3foo3barEi\nFNDA:3,_ZN3foo3barEi\nend_of_record\n")
        code, err, out = self.convert(text, ["--methods"])
        self.assertEqual(0, code, err)
        method = ET.parse(out).getroot().find(".//method")
        self.assertEqual("_ZN3foo3barEi", method.get("name"))
        self.assertEqual("10", method.find("lines/line").get("number"))

    def test_modern_function_aliases_use_their_section_index(self):
        text = ("SF:/r/one.cpp\nDA:1,1\n"
                "FNL:0,20\nFNA:0,3,_Z3foov\nFNA:0,2,demangled foo()\n"
                "end_of_record\n"
                "SF:/r/two.cpp\nDA:1,1\n"
                "FNL:0,30\nFNA:0,4,second()\nend_of_record\n")
        code, err, out = self.convert(text, ["--methods"])
        self.assertEqual(0, code, err)
        methods = {
            (klass.get("filename"), method.get("name")):
            method.find("lines/line").get("number")
            for klass in ET.parse(out).getroot().iter("class")
            for method in klass.iter("method")
        }
        self.assertEqual({
            ("one.cpp", "_Z3foov"): "20",
            ("one.cpp", "demangled foo()"): "20",
            ("two.cpp", "second()"): "30",
        }, methods)

    def test_modern_function_alias_without_leader_is_not_invented(self):
        text = ("SF:/r/a.cpp\nDA:1,1\nFNA:0,7,orphan alias\nend_of_record\n")
        code, err, out = self.convert(text, ["--methods"])
        self.assertEqual(0, code, err)
        self.assertEqual([], list(ET.parse(out).getroot().iter("method")))

    def test_brda_exception_and_string_labels_count_with_commas(self):
        text = ("SF:/r/a.cpp\nDA:10,1\n"
                "BRDA:10,e0,enable,fast path,1\n"
                "BRDA:10,0,!enable,0\n"
                "BRDA:10,0,2,0\nend_of_record\n")
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("3", root.get("branches-valid"))
        self.assertEqual("1", root.get("branches-covered"))
        self.assertEqual("33% (1/3)", root.find(".//line").get("condition-coverage"))

    def test_brda_numeric_ids_ignore_zero_padding(self):
        text = ("SF:/r/a.cpp\nDA:10,1\n"
                "BRDA:10," + "0" * 5000 + ",01,1\n"
                "BRDA:10,0,1,0\nend_of_record\n")
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("1", root.get("branches-valid"))
        self.assertEqual("1", root.get("branches-covered"))

    def test_excluded_block_markers_leave_the_denominator(self):
        text = ("SF:/r/a.cpp\nDA:3,1\n"
                "BRDA:3,0,0,1\n"
                "BRDA:3,U0,1,0\n"
                "BRDA:3,eU00,2,1\n"
                "BRDA:3,fU0,3,0\n"
                "BRDA:3,f0,2,0\nend_of_record\n")
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        self.assertNotIn("malformed BRDA", err)
        root = ET.parse(out).getroot()
        self.assertEqual("2", root.get("branches-valid"))
        self.assertEqual("1", root.get("branches-covered"))
        line = root.find(".//line")
        self.assertEqual("50% (1/2)", line.get("condition-coverage"))
        self.assertEqual("0.5000", line.get("branch-rate") or root.get("branch-rate"))

    def test_typed_edges_stay_distinct_when_the_numeric_id_is_reused(self):
        text = ("SF:/r/a.cpp\nDA:3,1\n"
                "BRDA:3,0,0,1\n"
                "BRDA:3,e0,0,0\n"
                "BRDA:3,f0,0,0\nend_of_record\n")
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("3", root.get("branches-valid"))
        self.assertEqual("1", root.get("branches-covered"))
        self.assertEqual("33% (1/3)", root.find(".//line").get("condition-coverage"))

    def test_exclusion_state_conflict_is_fatal(self):
        text = ("SF:/r/a.cpp\nDA:3,1\n"
                "BRDA:3,0,0,1\n"
                "BRDA:3,U0,0,0\nend_of_record\n")
        code, err, out = self.convert(text)
        self.assertEqual(1, code)
        self.assertIn("exclusion mismatch", err)
        self.assertFalse(os.path.exists(out))

    def test_path_spellings_of_one_file_reject_inverse_exclusion(self):
        counted = "SF:/r/a.cpp\nDA:3,1\nBRDA:3,0,0,1\nend_of_record\n"
        unreachable = "SF:/r/./a.cpp\nDA:3,1\nBRDA:3,U0,0,0\nend_of_record\n"
        for text in (counted + unreachable, unreachable + counted):
            code, err, out = self.convert(text, ["--check"])
            self.assertEqual(1, code)
            self.assertIn("exclusion mismatch", err)
            self.assertFalse(os.path.exists(out))

    def test_incompatible_revisions_in_one_source_are_rejected_before_output(self):
        text = ("SF:/r/a.cpp\nVER:build-a\nDA:1,1\nend_of_record\n"
                "SF:/r/a.cpp\nVER:build-b\nDA:2,1\nend_of_record\n")
        code, err, out = self.convert(text, ["--check"])
        self.assertEqual(1, code)
        self.assertIn("revision", err)
        self.assertFalse(os.path.exists(out))

    def test_incompatible_checksums_at_one_line_are_rejected_before_existing_output_changes(self):
        first = write(self.dir, "first.info",
                      "SF:/r/a.cpp\nVER:build\nDA:1,1,aaa\nend_of_record\n")
        second = write(self.dir, "second.info",
                       "SF:/r/a.cpp\nDA:1,2,bbb\nend_of_record\n")
        out = os.path.join(self.dir, "existing.xml")
        write(self.dir, "existing.xml", "keep this artifact")
        code, err, stdout = run_converter(
            ["-i", first, second, "-o", out, "--root", "/r", "--check"])
        self.assertEqual(1, code)
        self.assertIn("checksum", err)
        with open(out, encoding="utf-8") as handle:
            self.assertEqual("keep this artifact", handle.read())
        self.assertEqual("", stdout)

    def test_path_aliases_reject_incompatible_metadata_after_mapping(self):
        cases = (
            ("revision", "SF:/r/a.cpp\nVER:build-a\nDA:1,1\nend_of_record\n"
             "SF:/r/./a.cpp\nVER:build-b\nDA:2,1\nend_of_record\n"),
            ("checksum", "SF:/r/a.cpp\nDA:1,1,aaa\nend_of_record\n"
             "SF:/r/./a.cpp\nDA:1,2,bbb\nend_of_record\n"),
        )
        for kind, text in cases:
            with self.subTest(kind=kind):
                code, err, out = self.convert(text, ["--check"])
                self.assertEqual(1, code)
                self.assertIn(kind, err)
                self.assertFalse(os.path.exists(out))

    def test_path_alias_metadata_only_record_is_checked_when_later_alias_has_lines(self):
        text = ("SF:/r/./a.cpp\nVER:build-a\nend_of_record\n"
                "SF:/r/a.cpp\nVER:build-b\nDA:1,1\nend_of_record\n")
        code, err, out = self.convert(text, ["--check"])
        self.assertEqual(1, code)
        self.assertIn("revision", err)
        self.assertFalse(os.path.exists(out))

    def test_metadata_only_aliases_of_discarded_path_are_ignored(self):
        text = ("SF:/r/a.cpp\nDA:1,1\nend_of_record\n"
                "SF:/r/./discarded.cpp\nVER:build-a\nend_of_record\n"
                "SF:/r//discarded.cpp\nVER:build-b\nend_of_record\n")
        code, err, out = self.convert(text, ["--check"])
        self.assertEqual(0, code, err)
        self.assertEqual(["a.cpp"],
                         [klass.get("filename") for klass in ET.parse(out).getroot().iter("class")])

    def test_matching_and_unknown_metadata_do_not_conflict(self):
        text = ("SF:/r/a.cpp\nVER:build\nDA:1,1,aaa\nDA:2,1,bbb\n"
                "end_of_record\nSF:/r/a.cpp\nVER:build\nDA:1,2,aaa\n"
                "end_of_record\nSF:/r/b.cpp\nDA:1,1,aaa\nend_of_record\n")
        code, err, out = self.convert(text, ["--check"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 3, 2: 1}, "b.cpp": {1: 1}},
                         gitlab_view(out))

    def test_records_before_any_sf_are_ignored(self):
        code, err, out = self.convert("DA:1,1\nSF:/r/a.cpp\nDA:2,1\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {2: 1}}, gitlab_view(out))

    def test_empty_input_is_an_error(self):
        info = write(self.dir, "empty.info", "")
        code, err, _ = run_converter(["-i", info, "-o", "-", "--root", "/r"])
        self.assertEqual(1, code)
        self.assertIn("no SF records", err)

    def test_missing_input_is_an_error(self):
        code, err, _ = run_converter(["-i", os.path.join(self.dir, "nope.info"),
                                      "-o", "-", "--root", "/r"])
        self.assertEqual(1, code)
        self.assertIn("no such tracefile", err)

    def test_infinite_and_nan_counts_are_rejected(self):
        """int(float('inf')) raises OverflowError, not ValueError."""
        code, err, out = self.convert(
            "SF:/r/a.cpp\nDA:1,1\nDA:2,inf\nDA:3,nan\nDA:4,-inf\nend_of_record\n")
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_utf8_bom_does_not_eat_the_first_record(self):
        info = write(self.dir, "bom.info", "﻿SF:/r/a.cpp\nDA:1,1\nend_of_record\n")
        out = os.path.join(self.dir, "bom.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 1}}, gitlab_view(out))

    def test_crlf_line_endings(self):
        info = write(self.dir, "crlf.info",
                     "TN:unit\r\nSF:/r/a.cpp\r\nDA:1,2\r\nend_of_record\r\n")
        out = os.path.join(self.dir, "crlf.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 2}}, gitlab_view(out))

    def test_same_tracefile_twice_is_not_double_counted(self):
        info = write(self.dir, "once.info", "SF:/r/a.cpp\nDA:1,2\nend_of_record\n")
        out = os.path.join(self.dir, "once.xml")
        code, err, _ = run_converter(["-i", info, info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 2}}, gitlab_view(out))

    def test_distinct_tracefiles_are_merged(self):
        one = write(self.dir, "one.info", "SF:/r/a.cpp\nDA:1,2\nend_of_record\n")
        two = write(self.dir, "two.info", "SF:/r/a.cpp\nDA:1,3\nend_of_record\n")
        out = os.path.join(self.dir, "both.xml")
        code, err, _ = run_converter(["-i", one, two, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({"a.cpp": {1: 5}}, gitlab_view(out))

    def test_all_files_filtered_out_explains_itself(self):
        info = write(self.dir, "f.info", "SF:/r/src/a.cpp\nDA:1,1\nend_of_record\n")
        code, err, _ = run_converter(["-i", info, "-o", "-", "--root", "/r",
                                      "--include", "nothing/*"])
        self.assertEqual(1, code)
        self.assertIn("--include/--exclude removed all", err)
        self.assertIn("src/a.cpp", err)

    def test_file_with_no_da_records_is_skipped(self):
        text = "SF:/r/nolines.cpp\nFN:1,f\nFNDA:0,f\nend_of_record\nSF:/r/a.cpp\nDA:1,1\nend_of_record\n"
        code, err, out = self.convert(text)
        self.assertEqual(0, code, err)
        names = [c.get("filename") for c in ET.parse(out).getroot().iter("class")]
        self.assertEqual(["a.cpp"], names)


class XmlSafetyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_control_characters_in_paths_do_not_break_xml(self):
        text = "SF:/r/we%sird\x01/a\x0b.cpp\nDA:1,1\nend_of_record\n" % ""
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        # Must be parseable; GitLab raises InvalidXMLError otherwise.
        view = gitlab_view(out)
        self.assertEqual(1, len(view))
        self.assertNotIn("\x01", list(view)[0])

    def test_xml_metacharacters_in_paths_are_escaped(self):
        text = 'SF:/r/a&b<c>"d\'.cpp\nDA:1,1\nend_of_record\n'
        info = write(self.dir, "c.info", text)
        out = os.path.join(self.dir, "c.xml")
        code, err, _ = run_converter(["-i", info, "-o", out, "--root", "/r",
                                      "--timestamp", "1"])
        self.assertEqual(0, code, err)
        self.assertEqual({'a&b<c>"d\'.cpp': {1: 1}}, gitlab_view(out))

    def test_every_number_and_hits_is_a_plain_decimal(self):
        info = write(self.dir, "c.info", BASIC_INFO)
        out = os.path.join(self.dir, "c.xml")
        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj",
                       "--timestamp", "1"])
        for line in ET.parse(out).getroot().iter("line"):
            for attribute in ("number", "hits"):
                value = line.get(attribute)
                self.assertRegex(value, r"\A(0|[1-9][0-9]*)\Z",
                                 "%s=%r must be an unpadded decimal" % (attribute, value))
                # Ruby agrees with the decimal reading.
                self.assertEqual(int(value), gitlab.ruby_integer(value))


class OutputShapeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.info = write(self.dir, "c.info", BASIC_INFO)

    def convert(self, extra=()):
        out = os.path.join(self.dir, "c.xml")
        code, err, stdout = run_converter(
            ["-i", self.info, "-o", out, "--root", "/builds/grp/prj",
             "--timestamp", "1"] + list(extra))
        return code, err, out, stdout

    def test_methods_are_empty_by_default(self):
        code, err, out, _ = self.convert()
        self.assertEqual(0, code, err)
        self.assertEqual([], ET.parse(out).getroot().findall(".//methods/method"))

    def test_methods_flag_injects_lines_gitlab_will_absorb(self):
        """Documented hazard: GitLab collects <line> from inside <methods>."""
        text = ("SF:/builds/grp/prj/a.cpp\nDA:5,1\n"
                "FN:99,_Z4decl\nFNDA:7,_Z4decl\nend_of_record\n")
        info = write(self.dir, "m.info", text)
        out = os.path.join(self.dir, "m.xml")
        run_converter(["-i", info, "-o", out, "--root", "/builds/grp/prj",
                       "--methods", "--timestamp", "1"])
        self.assertEqual({"a.cpp": {99: 7, 5: 1}}, gitlab_view(out),
                         "line 99 comes from <methods>, not from any DA record")
        out2 = os.path.join(self.dir, "m2.xml")
        run_converter(["-i", info, "-o", out2, "--root", "/builds/grp/prj",
                       "--timestamp", "1"])
        self.assertEqual({"a.cpp": {5: 1}}, gitlab_view(out2),
                         "default output contains only real DA lines")

    def test_no_branches_zeroes_branch_totals(self):
        code, err, out, _ = self.convert(["--no-branches"])
        self.assertEqual(0, code, err)
        root = ET.parse(out).getroot()
        self.assertEqual("0", root.get("branches-valid"))
        self.assertIsNone(root.find(".//line").get("condition-coverage"))

    def test_compact_is_smaller_and_equivalent(self):
        _, _, pretty, _ = self.convert()
        pretty_bytes = os.path.getsize(pretty)
        pretty_view = gitlab_view(pretty)
        out = os.path.join(self.dir, "compact.xml")
        run_converter(["-i", self.info, "-o", out, "--root", "/builds/grp/prj",
                       "--timestamp", "1", "--compact"])
        self.assertLess(os.path.getsize(out), pretty_bytes)
        self.assertEqual(pretty_view, gitlab_view(out))

    def test_no_doctype(self):
        _, _, out, _ = self.convert(["--no-doctype"])
        with open(out, encoding="utf-8") as handle:
            self.assertNotIn("DOCTYPE", handle.read())

    def test_doctype_present_by_default(self):
        _, _, out, _ = self.convert()
        with open(out, encoding="utf-8") as handle:
            self.assertIn("coverage-04.dtd", handle.read())

    def test_rates_are_plain_decimals(self):
        _, _, out, _ = self.convert()
        root = ET.parse(out).getroot()
        for element in list(root.iter("coverage")) + list(root.iter("package")) + \
                list(root.iter("class")):
            for attribute in ("line-rate", "branch-rate"):
                value = element.get(attribute)
                self.assertRegex(value, r"\A[01]\.[0-9]+\Z", "%s=%r" % (attribute, value))

    def test_dtd_element_order(self):
        """coverage-04 requires sources?, packages; and methods before lines."""
        _, _, out, _ = self.convert(["--source", "/builds/grp/prj/"])
        root = ET.parse(out).getroot()
        self.assertEqual(["sources", "packages"], [child.tag for child in root])
        for klass in root.iter("class"):
            self.assertEqual(["methods", "lines"], [child.tag for child in klass])

    def test_summary_lines_match_genhtml_shape(self):
        _, err, _, _ = self.convert(["--summary"])
        self.assertIn("lines......:", err)
        self.assertRegex(err, r"lines\.+: \d+\.\d+% \(\d+ of \d+ lines\)")

    def test_output_to_stdout_with_non_utf8_stream(self) -> None:
        info = write(self.dir, "utf8.info",
                     "SF:/builds/grp/prj/src/café.cpp\nDA:1,1\nend_of_record\n")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "latin-1"
        result = subprocess.run(
            [sys.executable, os.path.join(REPO, "utils", "fastcov_lcov_to_cobertura.py"),
             "-i", info, "-o", "-", "--root", "/builds/grp/prj", "--timestamp", "1",
             "--check"],
            capture_output=True, env=env, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr.decode("utf-8", "replace"))
        root = ET.fromstring(result.stdout)
        self.assertEqual(["src/café.cpp"],
                         [element.attrib["filename"] for element in root.iter("class")])

    def test_stdin_input(self):
        saved = sys.stdin
        sys.stdin = io.StringIO(BASIC_INFO)
        try:
            code, err, stdout = run_converter(
                ["-i", "-", "-o", "-", "--root", "/builds/grp/prj", "--timestamp", "1"])
        finally:
            sys.stdin = saved
        self.assertEqual(0, code, err)
        self.assertIn('filename="src/math/ops.cpp"', stdout)

    def test_deterministic_output(self):
        _, _, first, _ = self.convert()
        with open(first, "rb") as handle:
            first_bytes = handle.read()
        second = os.path.join(self.dir, "again.xml")
        run_converter(["-i", self.info, "-o", second, "--root", "/builds/grp/prj",
                       "--timestamp", "1"])
        with open(second, "rb") as handle:
            self.assertEqual(first_bytes, handle.read())

    def test_source_date_epoch_honoured(self):
        os.environ["SOURCE_DATE_EPOCH"] = "1234567890"
        try:
            out = os.path.join(self.dir, "sde.xml")
            run_converter(["-i", self.info, "-o", out, "--root", "/builds/grp/prj"])
            self.assertEqual("1234567890", ET.parse(out).getroot().get("timestamp"))
        finally:
            del os.environ["SOURCE_DATE_EPOCH"]

    def test_source_flag_warns(self):
        _, err, _, _ = self.convert(["--source", "/builds/grp/prj/build/"])
        self.assertIn("<sources>", err)

    def test_too_many_sources_warns(self):
        extra = []
        for index in range(conv.GITLAB_MAX_SOURCES + 1):
            extra.extend(["--source", "/builds/grp/prj/dir%d/" % index])
        _, err, _, _ = self.convert(extra)
        self.assertIn("exceeds GitLab's limit", err)



class PipelineArtifactCeilingTests(unittest.TestCase):
    """The hard 10 MB is on GitLab's merged JSON, not on the XML.

    Ci::PipelineArtifact::FILE_SIZE_LIMIT is validated against the JSON dump of
    the merged coverage report for the whole pipeline, built after every part of
    every report has been parsed. Splitting the XML therefore cannot help.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        blocks = []
        for index in range(8):
            lines = "".join("DA:%d,%d\n" % (n, n * 37) for n in range(1, 40))
            blocks.append("SF:/r/src/mod%02d.cpp\n%send_of_record\n" % (index, lines))
        self.info = write(self.dir, "c.info", "".join(blocks))

    def test_estimate_is_exact_against_a_real_json_dump(self):
        merged = {}
        for path, lines in (
            ("src/plain.cpp", {1: 0, 2: 5, 300: 99000}),
            ("src/deep/nested/name with spaces.cpp", {7: 1}),
            ('src/odd"quote\\back.cpp', {12: 18446744073709551616}),
            ("src/unicöde/файл.cpp", {1: 1, 2: 2, 3: 3}),
        ):
            coverage = conv.FileCoverage()
            for number, hits in lines.items():
                coverage.add_line(number, hits)
            merged[path] = coverage

        # The shape GitLab stores: instance_values of the merged report.
        # ensure_ascii=False models Ruby's JSON.generate, which emits raw UTF-8
        # instead of \uXXXX escapes - checked against ruby 3.3.8, where
        # {"files":{"src/café/naïve.cpp":{"1":2}}} is 42 bytes.
        payload = {"files": {path: {str(n): h for n, h in cov.lines.items()}
                             for path, cov in merged.items()}}
        exact = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                    .encode("utf-8"))
        self.assertEqual(exact, conv.estimated_gitlab_payload_bytes(merged))

    def test_over_the_ceiling_warns_with_the_only_remedy_that_works(self):
        saved = conv.GITLAB_PIPELINE_ARTIFACT_LIMIT
        conv.GITLAB_PIPELINE_ARTIFACT_LIMIT = 500
        try:
            out = os.path.join(self.dir, "c.xml")
            code, err, _ = run_converter(
                ["-i", self.info, "-o", out, "--root", "/r", "--timestamp", "1"])
            self.assertEqual(0, code, err)
            self.assertIn("merged coverage payload", err)
            self.assertIn("no annotations at all", err)
            self.assertIn("Only fewer files or lines helps", err)
        finally:
            conv.GITLAB_PIPELINE_ARTIFACT_LIMIT = saved


    def test_near_the_ceiling_warns(self):
        saved = conv.GITLAB_PIPELINE_ARTIFACT_LIMIT
        out = os.path.join(self.dir, "c.xml")
        run_converter(["-i", self.info, "-o", out, "--root", "/r", "--timestamp", "1"])
        # Size the ceiling so the payload lands inside the warning band.
        view = gitlab_view(out)
        actual = len(json.dumps(
            {"files": {p: {str(n): h for n, h in lines.items()}
                       for p, lines in view.items()}},
            separators=(",", ":")).encode("utf-8"))
        conv.GITLAB_PIPELINE_ARTIFACT_LIMIT = int(actual * 1.05)
        try:
            code, err, _ = run_converter(
                ["-i", self.info, "-o", out, "--root", "/r", "--timestamp", "1"])
            self.assertEqual(0, code, err)
            self.assertIn("within 10% of GitLab's", err)
            self.assertIn("other jobs in the pipeline", err)
        finally:
            conv.GITLAB_PIPELINE_ARTIFACT_LIMIT = saved

    def test_ceiling_constant_matches_rails_10_megabytes(self):
        self.assertEqual(10 * 1024 * 1024, conv.GITLAB_PIPELINE_ARTIFACT_LIMIT)

    def test_branch_data_and_indentation_do_not_affect_the_payload(self):
        """--compact and --no-branches shrink the XML but not the merged JSON."""
        plain = os.path.join(self.dir, "plain.xml")
        lean = os.path.join(self.dir, "lean.xml")
        info = write(self.dir, "br.info",
                     "SF:/r/a.cpp\nDA:1,1\nDA:2,0\nBRDA:1,0,0,1\nBRDA:1,0,1,0\n"
                     "end_of_record\n")
        run_converter(["-i", info, "-o", plain, "--root", "/r", "--timestamp", "1"])
        run_converter(["-i", info, "-o", lean, "--root", "/r", "--timestamp", "1",
                       "--compact", "--no-branches"])
        self.assertLess(os.path.getsize(lean), os.path.getsize(plain))
        self.assertEqual(gitlab_view(plain), gitlab_view(lean))


class CheckModeTests(unittest.TestCase):
    def setUp(self):
        self.reporter = conv.Reporter(quiet=True)
        self.saved = sys.stderr
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stderr = self.saved

    def test_accepts_good_document(self):
        good = ('<?xml version="1.0"?><coverage><packages><package name="p"><classes>'
                '<class name="a" filename="a.cpp"><methods/><lines>'
                '<line number="1" hits="0"/></lines></class>'
                '</classes></package></packages></coverage>')
        self.assertTrue(conv.check_document(good, self.reporter))

    def test_rejects_non_integer_hits(self):
        bad = ('<?xml version="1.0"?><coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="1.5"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertFalse(conv.check_document(bad, self.reporter))

    def test_rejects_zero_padded_number(self):
        bad = ('<?xml version="1.0"?><coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="010" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertFalse(conv.check_document(bad, self.reporter))

    def test_rejects_absolute_filename(self):
        bad = ('<?xml version="1.0"?><coverage><packages><package name="p"><classes>'
               '<class name="a" filename="/abs/a.cpp"><lines>'
               '<line number="1" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertFalse(conv.check_document(bad, self.reporter))

    def test_rejects_malformed_xml(self):
        self.assertFalse(conv.check_document("<coverage><oops>", self.reporter))


class GitLabParserContractTests(unittest.TestCase):
    """Pin the GitLab behaviours this converter is designed around."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def parse_xml(self, xml, project_path=None, worktree=None):
        path = write(self.dir, "t.xml", xml)
        return gitlab.parse(path, project_path, worktree).files

    def test_one_bad_hits_value_discards_the_whole_report(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="1" hits="1"/><line number="2" hits="1e3"/>'
               '</lines></class></classes></package></packages></coverage>')
        with self.assertRaises(gitlab.InvalidLineInformationError):
            self.parse_xml(xml)

    def test_zero_padded_number_is_read_as_octal(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines>'
               '<line number="010" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {8: 1}}, self.parse_xml(xml))

    def test_duplicate_filenames_are_summed(self):
        xml = ('<coverage><packages><package name="p"><classes>'
               '<class name="a" filename="a.cpp"><lines><line number="1" hits="2"/></lines></class>'
               '<class name="a" filename="a.cpp"><lines><line number="1" hits="3"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"a.cpp": {1: 5}}, self.parse_xml(xml))

    def test_unresolved_class_leaks_lines_into_the_next_class(self):
        xml = ('<coverage><sources><source>/builds/grp/prj/sub</source></sources>'
               '<packages><package name="p"><classes>'
               '<class name="ghost" filename="missing.cpp">'
               '<lines><line number="500" hits="42"/></lines></class>'
               '<class name="real" filename="real.cpp">'
               '<lines><line number="1" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"sub/real.cpp": {500: 42, 1: 1}},
                         self.parse_xml(xml, "grp/prj", ["sub/real.cpp"]))

    def test_build_dir_source_drops_every_class(self):
        xml = ('<coverage><sources><source>/builds/grp/prj/build</source></sources>'
               '<packages><package name="p"><classes>'
               '<class name="real" filename="src/real.cpp">'
               '<lines><line number="1" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({}, self.parse_xml(xml, "grp/prj", ["src/real.cpp"]))

    def test_source_without_project_path_is_ignored(self):
        xml = ('<coverage><sources><source>/elsewhere/sub</source></sources>'
               '<packages><package name="p"><classes>'
               '<class name="real" filename="src/real.cpp">'
               '<lines><line number="1" hits="1"/></lines></class>'
               '</classes></package></packages></coverage>')
        self.assertEqual({"src/real.cpp": {1: 1}},
                         self.parse_xml(xml, "grp/prj", ["src/real.cpp"]))

    def test_ruby_integer_emulation(self):
        """Verified against ruby 3.3.8 (Integer('010') == 8, Integer('1e3') raises)."""
        self.assertEqual(8, gitlab.ruby_integer("010"))
        self.assertEqual(31, gitlab.ruby_integer("0x1f"))
        self.assertEqual(1000, gitlab.ruby_integer("1_000"))
        self.assertEqual(-5, gitlab.ruby_integer("-5"))
        for bad in ("", "3.0", "1e3", "abc", "12abc", None):
            with self.assertRaises((ValueError, TypeError)):
                gitlab.ruby_integer(bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
