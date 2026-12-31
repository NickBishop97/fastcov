[![Build and Test](https://github.com/RPGillespie6/fastcov/actions/workflows/build.yaml/badge.svg?branch=master)](https://github.com/RPGillespie6/fastcov/actions/workflows/build.yaml?query=branch%3Amaster)
[![Code Coverage](https://img.shields.io/codecov/c/github/rpgillespie6/fastcov.svg)](https://codecov.io/gh/RPGillespie6/fastcov)
[![PyPI Version](https://img.shields.io/pypi/v/fastcov.svg)](https://pypi.org/project/fastcov/)
<!-- # SPDX-License-Identifier: MIT -->

# fastcov
A parallelized gcov wrapper for generating intermediate coverage formats *fast*

The goal of fastcov is to generate code coverage intermediate formats *as fast as possible*, even for large projects with hundreds of gcda objects. The intermediate formats may then be consumed by a report generator such as lcov's genhtml, or a dedicated front end such as coveralls, codecov, etc. fastcov was originally designed to be a drop-in replacement for lcov (application coverage only, not kernel coverage).

Currently the only coverage formats supported by fastcov are:

- fastcov json format
- lcov info format
- sonarqube xml format (via [utility](utils/) script)
- cobertura xml format (via [utility](utils/) script)

A few prerequisites apply before you can run fastcov:

1. GCC version >= 9.0.0

GCC 9 was the version that introduced support for JSON intermediate format as well as streaming report data straight to stdout. This second feature (the ability for gcov to stream report data to stdout) is critical - without it, fastcov cannot run multiple instances of gcov in parallel without loss of correctness.

2. Object files must be either be built:

- Using absolute paths for all `-I` flags passed to the compiler

or

- Invoking the compiler from the same root directory

If you use CMake, you are almost certainly satisfying this second constraint (unless you care about `ExternalProject` coverage).

## Quick Start

Assuming you have a local copy of fastcov, it's easy to use:

```bash
$ python3 fastcov.py --exclude /usr/include --lcov -o report.info
$ genhtml -o code_coverage report.info
$ firefox code_coverage/index.html
```

See the [example](example/) directory for a working CMake example.

## Installation

A minimum of Python 3.10 is currently required. Older versions of fastcov will work with older versions of Python 3.

Fastcov is a single source python tool. That means you can simply copy `fastcov.py` from this repository and run it directly with no other hassle.

However, fastcov is also available as a Python3 package that can be installed via pip.

Install newest stable fastcov release from PyPI:

```bash
$ pip3 install fastcov
```

Or install the bleeding edge version from GitHub:

```bash
$ pip3 install git+https://github.com/rpgillespie6/fastcov.git
```

## Filtering Options

Fastcov uses *substring matching* (not regex) for all of its filtering options. Furthermore, all filtering options take a list of parameters as arguments.

Here are some common filtering combinations you may find useful:

```bash
$ fastcov.py --exclude /usr/include test/ # Exclude system header files and test files from final report
$ fastcov.py --include src/ # Only include files with "src/" in its path in the final report
$ fastcov.py --source-files ../src/source1.cpp ../src/source2.cpp # Only include exactly ../src/source1.cpp and ../src/source2.cpp in the final report
$ fastcov.py --branch-coverage # Only include most useful branches (discards exceptional branches and initializer list branches)
$ fastcov.py --exceptional-branch-coverage # Include ALL branches in coverage report
```

It's possible to include *both* `--include` and `--exclude`. In this case, `--exclude` always takes priority. This could be used, for example, to include files that are in `src/` but not in `src/test/` by passing `--include src/ --exclude test/`.

Branch filters furthermore can stack:

```bash
$ fastcov.py --branch-coverage --include-br-lines-starting-with if else       # Only include branch coverage for lines starting with "if" or "else"
$ fastcov.py --branch-coverage --exclude-br-lines-starting-with assert ASSERT # Don't include coverage for lines starting with "assert" or "ASSERT"
```

It's possible to include *both* `--include-br-lines-starting-with` and `--exclude-br-lines-starting-with`. In this case, the branch will be removed if either the line does not start with one of `--include-br-lines-starting-with` or the line does start with one of `--exclude-br-lines-starting-with`. This could be used, for example, to include branches starting with `else` but not with `else if` by passing `--include-br-lines-starting-with else --exclude-br-lines-starting-with "else if"`.

`LCOV_EXCL_START`/`LCOV_EXCL_STOP` exclude whole-line regions, including their lines and branches and functions starting inside, while retaining the `STOP` line; `LCOV_EXCL_BR_START`/`LCOV_EXCL_BR_STOP` leave lines and functions in place while excluding branches; and `LCOV_EXCL_EXCEPTION_BR_START`/`LCOV_EXCL_EXCEPTION_BR_STOP` leave lines and functions in place while excluding exception-only branches. All three range types use the half-open `[START, STOP)` interval. `LCOV_EXCL_EXCEPTION_BR_LINE` excludes exception-only branches on a line. Throw-only ranges and line directives require compiler throw metadata, or imported `e`/`eU` markers.

Each captured `.gcda` requires its matching `.gcno`; any gcov-reported stamp mismatch is an error, so rebuild and rerun the tests when this occurs. A selected `.gcda` that gcov cannot open is also an error, including when `--process-gcno` is set. A usable `.gcno` input may still produce zero coverage, while other usable inputs contribute to a partial report as fastcov returns nonzero. For separate build and test trees, pass `--gcno-directory` so the notes can be found.

## Combine Operations

Fastcov can combine `.info` and `.json` reports from the same source build, with compatible branch IDs, into a single report by setting the combine flag `-C`. Known source version IDs and embedded checksums are compared between inputs, not against on-disk source, and mismatches are rejected; modern `FNL`/`FNA` function coverage is supported, while legacy positional JSON remains accepted but cannot recover IDs it never recorded. Cross-object branches are separated when gcov names different functions and the objects are captured together. Already-emitted numeric LCOV or ordinary JSON shards still require the same branch layouts; capture all affected objects together and keep the compiler and options unchanged, since collapsed records cannot be recovered. Furthermore, the same pipeline that is run during non-combine operations can optionally be applied to the combined report (filtering, exclusion scanning, select output format).

Combine records match decimal branch identities regardless of leading zeros, retain `e` exception and `f` fallthrough markers, omit `U` branches from summary counts, and reject mismatched exclusion flags when matching edges. Edge types and opaque labels remain unchanged; arbitrary IDs are not promised to be stable. `-C` rejects imported negative hit counts; existing direct legacy summary and Sonar use positive hits. Direct compiler-captured LCOV remains numeric for older readers; exception types are available in new capture JSON and imported `.info` carrying `e` flags, and source rescan can remove exception branches only when the report carries exception metadata.

Combine operations are not subject to the gcov and python minimum version requirements.

A few example snippets:
```bash
# Basic combine operation combining 3 reports into 1
$ fastcov.py -C report1.info report2.info report3.json --lcov -o report_final.info
# Read in report1.info, remove all coverage for files containing "/usr/include" and write out the result
$ fastcov.py -C report1.info --exclude /usr/include --lcov -o report1_filtered.info
# Combine 2 reports, (re-)scanning all of the source files contained in the final report for exclusion markers
$ fastcov.py -C report1.json report2.json --scan-exclusion-markers -o report3.json
```

## Utilities

This repository contains a few utilities that are complementary to fastcov. They are located in the [utils](utils/) directory, and like fastcov, are single source python scripts that can be copied from this repository and runned directly. Alternatively, installing the latest version of fastcov using pip will also install this utilities. Here is a brief description of what each utility does:

- [fastcov_summary](utils/fastcov_summary.py)

This utility will summarize a provided fastcov JSON file similar to the way [genhtml](https://linux.die.net/man/1/genhtml) summarizes a given lcov info file. Additionally, flags can be passed that check if a certain coverage threshold is met for function, line, or branch coverage.

This script is useful for 2 purposes. It can be used to print out a coverage summary on the command line for a CI system to parse using regex (such as GitLab CI, for example). This script can also be used to fail builds if (for example) line coverage drops below a certain percentage. 

- [fastcov_to_sonarqube](utils/fastcov_to_sonarqube.py)

This script converts fastcov JSON to UTF-8 Sonar Generic Coverage XML v1. It writes `sonarqube_coverage.xml` by default in its current working directory. If that directory is the analysis project base, configure `sonar.coverageReportPaths=sonarqube_coverage.xml`; otherwise use a report path relative to the project base or an absolute path.

Without `--root`, paths are left as supplied and no source checkout is required.

`--root` is the local Sonar analysis project base (`sonar.projectBaseDir` when configured), not a child module in a project-wide scan. `$CI_PROJECT_DIR` is valid only when it is that analysis base. Relative input paths must already be relative to the project base; `--root` does not add a child-module prefix.

For coverage collected in a different CI workspace, use the old absolute project base with `--strip-prefix`:

```bash
$ ./utils/fastcov_to_sonarqube.py coverage.json --root "$CI_PROJECT_DIR" --strip-prefix /old/build/project
```

Here `/old/build/project` is the old absolute project base, so `--strip-prefix` maps `/old/build/project/app/src/demo.c` to `app/src/demo.c`, not `src/demo.c`.

`--strip-prefix` requires `--root` and can be repeated. In this mode the converter merges aliases into one project-relative path and checks that the source is present under the root and the line numbers fit. This does not check the scanner's analysis exclusions. In either mode, a countable branch line with no line-hit record after merging is rejected rather than guessed.

See SonarQube's [Generic Test Coverage](https://docs.sonarsource.com/sonarqube-server/analyzing-source-code/test-coverage/generic-test-data#generic-test-coverage) documentation for the XML format.

- [fastcov_lcov_to_cobertura](utils/fastcov_lcov_to_cobertura.py)

This script converts a fastcov lcov tracefile into Cobertura XML that GitLab can read. fastcov writes absolute paths and one record block per test name, which the usual `lcov_cobertura` converter mishandles, so this one merges those blocks and rewrites the paths relative to the repository root. For merged sources, direct Cobertura conversion checks known `VER` IDs and per-line `DA` checksums, including paths mapped to the same repository-relative file; absent metadata leaves compatibility unresolved.

For a line-only GitLab report, optionally omit branch collection flags and pass the resulting `.info` file directly to the converter:

```bash
$ ./fastcov.py --lcov -o coverage.info
$ ./utils/fastcov_lcov_to_cobertura.py -i coverage.info -o coverage.xml --root "$CI_PROJECT_DIR" --summary --check
```

This line-only recipe is opt-in: keep `-b`/`-B` whenever the LCOV artifact, downstream XML, or summary needs branch data. `--no-branches` suppresses branch output but still parses branch records.

Keep any existing compiler directory (`-c`) and filters regardless of branch flags. To narrow collection, set `COVERAGE_BUILD_DIR` to the actual coverage build directory and add `-d "$COVERAGE_BUILD_DIR"` only when it finds the same relevant `.gcda` inputs (or `.gcno` inputs with `--process-gcno`) without changing source resolution or the relative layout used by `--gcno-directory`.

Use `-C` when any JSON input, fastcov-side filtering, rescan, other combine processing, or a combined LCOV artifact is needed. Otherwise, direct inputs must be distinct, compatible fastcov-generated `.info` shards from the same build with consistent source paths and branch IDs:

```bash
$ ./utils/fastcov_lcov_to_cobertura.py -i coverage-part1.info coverage-part2.info -o coverage.xml --root "$CI_PROJECT_DIR" --summary --check
```

Use the same converter flags and the same `--timestamp` value in both commands when a byte-for-byte comparison is useful.

The converter's `--compact` option reduces the raw XML artifact size, but does not promise faster conversion.

## Benchmarks

Anecdotal testing on my own projects indicate that fastcov is over 100x faster than lcov and over 30x faster than gcovr:

Project Size: ~250 .gcda, ~500 .gcov generated by gcov

Time to process all gcda and parse all gcov:

- fastcov: ~700ms
- lcov:    ~90s
- gcovr:   ~30s

Your mileage may vary depending on the number of cores you have available for fastcov to use!
