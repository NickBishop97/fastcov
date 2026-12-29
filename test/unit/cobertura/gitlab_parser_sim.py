"""Faithful port of GitLab v19.3.3-ee Cobertura coverage parsing.

Mirrors lib/gitlab/ci/parsers/coverage/documents/cobertura_document.rb and
lib/gitlab/ci/reports/coverage_report.rb, including Ruby Integer() strictness.
"""
import re
import sys
import xml.sax


class InvalidLineInformationError(Exception):
    pass


class InvalidXMLError(Exception):
    pass


_RUBY_INT = re.compile(r"""
    \A\s*
    (?P<sign>[+-])?
    (?:
        0[xX](?P<hex>_?[0-9a-fA-F](?:_?[0-9a-fA-F])*)
      | 0[bB](?P<bin>_?[01](?:_?[01])*)
      | 0[oO](?P<oct1>_?[0-7](?:_?[0-7])*)
      | 0[dD](?P<dec1>_?[0-9](?:_?[0-9])*)
      | 0(?P<oct2>_?[0-7](?:_?[0-7])*)
      | (?P<dec2>[0-9](?:_?[0-9])*)
      | (?P<zero>0)
    )
    \s*\Z
""", re.X)


def ruby_integer(value):
    """Emulate Ruby's Kernel#Integer() for strings; raise on anything it rejects."""
    if value is None:
        raise ValueError("Integer(nil)")
    m = _RUBY_INT.match(value)
    if not m:
        raise ValueError("invalid value for Integer(): %r" % value)
    sign = -1 if m.group("sign") == "-" else 1
    for group, base in (("hex", 16), ("bin", 2), ("oct1", 8), ("dec1", 10),
                        ("oct2", 8), ("dec2", 10), ("zero", 10)):
        text = m.group(group)
        if text is not None:
            return sign * int(text.replace("_", ""), base)
    raise ValueError(value)


class CoverageReport:
    def __init__(self):
        self.files = {}

    def add_file(self, name, line_coverage):
        if self.files.get(name):
            for line, hits in line_coverage.items():
                if self.files[name].get(line) is not None:
                    self.files[name][line] += hits
                else:
                    self.files[name][line] = hits
        else:
            self.files[name] = dict(line_coverage)

    def pick(self, keys):
        return {k: v for k, v in self.files.items() if k in keys}


class CoberturaDocument(xml.sax.ContentHandler):
    GO_SOURCE_PATTERN = "/usr/local/go/src"
    MAX_SOURCES = 100

    def __init__(self, report, project_path=None, worktree_paths=None):
        super().__init__()
        self.report = report
        self.project_path = project_path
        self.paths = set(worktree_paths) if worktree_paths is not None else None
        self.matched_filenames = []
        self.parsed_lines = []
        self.sources = []
        self.node_name = None
        self.filename = None

    # --- ruby: start_element
    def startElement(self, name, attrs):
        if not name:
            return
        self.node_name = name
        if name == "class" and attrs.get("filename"):
            self.filename = self.determine_filename(attrs.get("filename"))
            if self.filename:
                self.matched_filenames.append(self.filename)
        elif name == "line":
            self.parsed_lines.append(self.parse_line(attrs))

    def characters(self, content):
        if self.node_name == "source":
            self.parse_source(content)

    def endElement(self, name):
        if name == "package":
            self.remove_matched_filenames()
        elif name == "class" and self.filename and self.parsed_lines:
            self.report.add_file(self.filename, dict(self.parsed_lines))
            self.filename = None
            self.parsed_lines = []

    # --- private
    def parse_line(self, attrs):
        try:
            return (ruby_integer(attrs.get("number")), ruby_integer(attrs.get("hits")))
        except Exception:
            raise InvalidLineInformationError("Line information had invalid values")

    def parse_source(self, node):
        if not (self.project_path and self.paths is not None):
            return
        if self.GO_SOURCE_PATTERN in node:
            return
        source = self.build_source_path(node)
        if source and source.strip():          # ruby: present?
            self.sources.append(source)

    def build_source_path(self, node):
        parts = self.unixify(node).split("%s/" % self.project_path, 1)
        return parts[1] if len(parts) > 1 else None

    @staticmethod
    def unixify(path):
        return path.replace("\\", "/")

    def remove_matched_filenames(self):
        if self.paths is None:
            return
        for f in self.matched_filenames:
            self.paths.discard(f)

    def determine_filename(self, filename):
        filename = self.unixify(filename)
        if not self.sources:
            return filename
        for index, source in enumerate(self.sources):
            if index >= self.MAX_SOURCES:
                break
            full = self.check_source(source, filename)
            if full:
                return full
        return None

    def check_source(self, source, filename):
        full_path = "/".join([source.rstrip("/"), filename]) if source else filename
        return full_path if (self.paths and full_path in self.paths) else None


def parse(xml_path, project_path=None, worktree_paths=None):
    report = CoverageReport()
    handler = CoberturaDocument(report, project_path, worktree_paths)
    parser = xml.sax.make_parser()
    parser.setFeature(xml.sax.handler.feature_external_ges, False)
    parser.setContentHandler(handler)
    try:
        parser.parse(xml_path)
    except xml.sax.SAXParseException as exc:
        raise InvalidXMLError("XML parsing failed with error: %s" % exc)
    return report


if __name__ == "__main__":
    import json
    path = sys.argv[1]
    project_path = sys.argv[2] if len(sys.argv) > 2 else None
    worktree = sys.argv[3:] if len(sys.argv) > 3 else None
    rep = parse(path, project_path, worktree)
    print(json.dumps({k: {str(n): h for n, h in sorted(v.items())}
                      for k, v in sorted(rep.files.items())}, indent=2))
