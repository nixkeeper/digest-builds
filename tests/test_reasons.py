"""Why failed builds failed, from their logs (reasons.py,
cli.look_up_reasons, hydra.build_drv and hydra.build_log)."""

import io
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from nixkeeper_hydra import cli, digest, hydra, reasons

FINISHED = "2026-10-06T00:00:00+00:00"


def row(attr, status, build_id, finished=FINISHED):
    return {
        "attr": attr,
        "system": "x86_64-linux",
        "build": build_id,
        "status": status,
        "finished": finished,
        "name": f"{attr}-2.0",
        "lastSuccessBuild": "",
        "lastSuccessAt": "",
        "lastSuccessName": "",
    }


CMAKE4 = """\
-- The C compiler identification is GNU 14.3.0
CMake Error at CMakeLists.txt:1 (cmake_minimum_required):
  Compatibility with CMake < 3.5 has been removed from CMake.

  Update the VERSION argument <min> value.  Or, use the <min>...<max> syntax
  to tell CMake that the project requires at least <min> but has been updated
  to work with policies introduced by <max> or earlier.

  Or, add -DCMAKE_POLICY_VERSION_MINIMUM=3.5 to try configuring anyway.

-- Configuring incomplete, errors occurred!
"""

RUST = """\
\x1b[1m\x1b[91merror\x1b[0m\x1b[1m: cannot find `rustc_layout`\x1b[0m
\x1b[1m\x1b[91merror\x1b[0m: could not compile `rustix` (lib) due to 4 previous errors
\x1b[1m\x1b[33mwarning\x1b[0m: build failed, waiting for other jobs to finish...
"""

HASH = """\
error: hash mismatch in fixed-output derivation '/nix/store/abc-source.drv':
         specified: sha256-AAAA
            got:    sha256-BBBB
"""


def log(text):
    """A log as hydra.build_log reads it."""
    raw = text.encode()
    return hydra.Log(raw, len(raw))


PATCH = """\
applying patch /nix/store/xyz-fix-build.patch
patching file src/main.c
Hunk #1 FAILED at 12.
1 out of 1 hunk FAILED -- saving rejects to file src/main.c.rej
"""

# python313Packages.python-prctl on aarch64-linux (Hydra build 350260653;
# its FAILED line shortened).
PYTEST = """\
>           self.assertRaises(OSError, prctl.get_tsc)
E           AssertionError: OSError not raised by call_prctl

test_prctl.py:375: AssertionError
=========================== short test summary info ============================
FAILED test_prctl.py::PrctlTest::test_tsc - AssertionError: OSError not raised
================== 1 failed, 28 passed, 4 deselected in 0.14s ==================
"""


class Classify(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(reasons.classify(CMAKE4)[0], "cmake4")
        self.assertEqual(reasons.classify(HASH)[0], "hash")
        self.assertEqual(reasons.classify(PATCH)[0], "patch")

    def test_colours_dropped_and_the_lines_that_say_so(self):
        reason, lines = reasons.classify(RUST)
        self.assertEqual(reason, "compile")
        self.assertEqual(
            lines,
            "error: could not compile `rustix` (lib) due to 4 previous errors\n"
            "warning: build failed, waiting for other jobs to finish...",
        )

    def test_pytest_from_its_failed_tests(self):
        reason, lines = reasons.classify(PYTEST)
        self.assertEqual(reason, "tests")
        self.assertEqual(
            lines.splitlines(),
            [
                "FAILED test_prctl.py::PrctlTest::test_tsc - AssertionError: OSError "
                "not raised",
                "================== 1 failed, 28 passed, 4 deselected in 0.14s "
                "==================",
            ],
        )

    def test_hints_must_all_be_there(self):
        """npm's error without the words beside it is nothing particular."""
        plain = "npm error code ENOENT\n"
        self.assertEqual(reasons.classify(plain)[0], "other")
        self.assertEqual(
            reasons.classify("reading package-lock.json\n" + plain)[0], "npm"
        )

    def test_cmake_unless_another_reason_says_more(self):
        plain = "CMake Error at CMakeLists.txt:5 (find_package):\n  no Foo\n"
        self.assertEqual(reasons.classify(plain)[0], "cmake")
        self.assertEqual(
            reasons.classify("foo.c:3:1: error: oops\n" + plain)[0], "compile"
        )

    def test_the_first_rule_in_order_wins(self):
        """Both a compile error and a missing file: the earlier rule says why."""
        both = "foo.c:3:1: error: oops\nerror: x: No such file or directory\n"
        self.assertEqual(reasons.classify(both)[0], "compile")

    def test_other_shows_the_last_error(self):
        log = "building\nerror: first\nmore\nerror: builder failed\n"
        self.assertEqual(reasons.classify(log), ("other", "error: builder failed"))
        self.assertEqual(reasons.classify(""), ("other", ""))
        # No line says error: how it ended.
        ended = "a\nb\n\nsed: no input files\n"
        self.assertEqual(reasons.classify(ended), ("other", "b\n\nsed: no input files"))

    def test_what_tools_say(self):
        """A log's lines, as tools wrote them on Hydra (2026-12-24), and the
        reason and first line they give."""
        unmet = (
            "Executing pypaBuildPhase\nERROR Unmet dependencies (checked against "
            "/nix/store/x-python3-3.14.11/bin/python3.14):\n"
        )
        metadata = "Executing pythonMetadataCheckPhase\n"
        pytest = "Executing pytestCheckPhase\npytest flags: -m pytest\n"
        for reason, before, line, after in (
            (
                "pythonName",
                metadata,
                "No package metadata was found for pex-entysec",
                "This usually means that the derivation's pname does not correspond "
                "to the project name, as found on PyPI",
            ),
            (
                "pythonMetadata",
                metadata,
                "Invalid version: '2016-01-04'",
                "Make sure you follow the versioning rules.",
            ),
            (
                "flit4",
                unmet,
                "\tflit_core<4,>=3.4",
                "\t\twanted: <4,>=3.4\n\t\tfound: 4.2.0",
            ),
            (
                "flit4",
                unmet,
                "\tflit_scm -> flit-core~=3.5",
                "\t\twanted: ~=3.5\n\t\tfound: 4.2.0",
            ),
            (
                "flit4",
                "",
                "flit_core.config.ConfigError: The [tool.flit.metadata] table is no "
                "longer supported. Switch to the standard [project] table",
                "ERROR Backend subprocess exited",
            ),
            (
                "pythonDeps",
                unmet,
                "\tsetuptools<84,>=83",
                "\t\twanted: <84,>=83\n\t\tfound: 84.2.1",
            ),
            (
                "pythonDeps",
                "Executing pythonRuntimeDepsCheck\nChecking runtime dependencies "
                "for x.whl\n",
                "  - foo not satisfied by version 2.0",
                "",
            ),
            (
                "pyo3",
                "",
                "  error: the configured Python interpreter version (3.15) is newer "
                "than PyO3's maximum supported version (3.14)",
                "warning: build failed, waiting for other jobs to finish...",
            ),
            (
                "pytest",
                pytest,
                "INTERNALERROR> pytest.PytestDeprecationWarning: The configuration "
                'option "asyncio_default_fixture_loop_scope" is unset.',
                "",
            ),
            ("pytest", pytest, 'Error while loading plugin "pytest11".', ""),
            (
                "compilerCrash",
                "",
                "LLVM ERROR: Can't create a MachineFunction",
                "PLEASE submit a bug report to https://github.com/llvm/",
            ),
            (
                "compile",
                "Building subPackage .\n",
                "vendor/google.golang.org/grpc/x.go:271:18: undefined: http2.Foo",
                "",
            ),
            ("compile", "", "FAIL\tgithub.com/etkecc/agru/e2e [setup failed]", "FAIL"),
            ("compile", "", "Clock.hsc:259:16: error: undeclared 'TIMER'", ""),
            ("tests", "", "    --- FAIL: TestDiff (0.00s)", "FAIL"),
            ("tests", "", "FAIL\tgithub.com/x/create\t0.002s", "FAIL"),
            (
                "tests",
                "The following tests FAILED:\n",
                "\t 28 - coal-octree (Failed)",
                "Errors while running CTest",
            ),
            ("tests", "", " Test Files  24 failed | 49 passed (73)", ""),
            ("tests", "", "# FAIL:  2", "# XPASS: 0"),
            ("tests", "", "Result: FAIL", "Failed 3/7 test programs."),
            (
                "home",
                "",
                "    x_test.go:61: mkdir /homeless-shelter: read-only file system",
                "--- FAIL: TestTiers (0.00s)",
            ),
            (
                "missingFile",
                "",
                "install: cannot stat 'libcue.so': No such file or directory",
                "",
            ),
            (
                "configure",
                "",
                "Package libnghttp2 was not found in the pkg-config search path.",
                "",
            ),
            ("configure", "", "configure: error: GnuTLS found, but not gcrypt", ""),
            (
                "cargoDeps",
                "",
                "error: failed to select a version for the requirement `quote`",
                "",
            ),
            (
                "missingTool",
                "",
                "bash: line 1: gcc: command not found",
                "make: *** [Makefile:104: uncom.o] Error 127",
            ),
            ("missingTool", "", "error: tool 'git' not found", ""),
        ):
            with self.subTest(line=line):
                found, lines = reasons.classify(f"{before}{line}\n{after}\n")
                self.assertEqual((found, lines.splitlines()[0]), (reason, line))

    def test_what_only_looks_like_a_reason(self):
        """Passing tests' counts, a skipped test's "not installed", a command
        not found that stopped nothing, and a package that isn't installed."""
        for text in (
            "# FAIL:  0\n# ERROR: 0\nFail: 0\n Tests  632 passed (632)\n",
            "Executing pythonRuntimeDepsCheck\nChecking runtime dependencies for x\n"
            "SKIPPED [71] tests/x.py:90: node not installed - install Node.js\n",
            "bash: line 1: pkgutil: command not found\nmake: *** [deps] Error 1\n",
            "Executing pythonMetadataCheckPhase\nimportlib.metadata."
            "PackageNotFoundError: No package metadata was found for setuptools-scm\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(reasons.classify(text)[0], "other")

    def test_read_again_under_version_4(self):
        """What its rules take logs from, after the builds never read."""
        rows = [row(a, "failed", str(i)) for i, a in enumerate("abcdef")]
        found = {
            "0": [FINISHED, "other", "x", 3],
            "1": [FINISHED, "pythonDeps", "  - foo not installed", 3],
            "2": [FINISHED, "pythonDeps", "SKIPPED [1] node not installed", 3],
            "3": [FINISHED, "compile", "x", 3],
            "4": [FINISHED, "other", "x", 4],
        }
        self.assertEqual(
            [r["build"] for r in reasons.wanted(rows, found)], ["5", "0", "2"]
        )

    def test_control_characters_dropped(self):
        log = "a.c:1:1: error: bad\x00 byte\x07\nnext\tline\n"
        self.assertEqual(
            reasons.classify(log)[1], "a.c:1:1: error: bad byte\nnext\tline"
        )
        seen = {"1": [FINISHED, "compile", "old\x00 excerpt"]}
        self.assertEqual(
            reasons.columns(row("a", "failed", "1"), seen)["failedExcerpt"],
            "old excerpt",
        )

    def test_excerpt_cut(self):
        long = "x" * 500
        log = f"a.c:1:1: error: {long}\n" + "\n".join(f"line {i}" for i in range(9))
        reason, lines = reasons.classify(log)
        self.assertEqual(reason, "compile")
        first, *rest = lines.split("\n")
        self.assertEqual(len(first), reasons.EXCERPT_WIDTH)
        self.assertEqual(len(rest), reasons.EXCERPT_LINES - 1)

    def test_a_line_of_millions_of_characters_is_quick(self):
        # atuin's log on 2026-10-26: one line of 4.2 million characters,
        # hours for compile's pattern before lines were cut (MATCH_WIDTH).
        log = "x" * 4_187_120 + " please look into it\nerror: builder failed\n"
        began = time.monotonic()
        self.assertEqual(reasons.classify(log), ("other", "error: builder failed"))
        self.assertLess(time.monotonic() - began, 2)

    def test_a_rule_past_the_cut_isnt_seen(self):
        log = "x" * reasons.MATCH_WIDTH + " a.c:1:1: error: bad\n"
        self.assertNotEqual(reasons.classify(log)[0], "compile")

    def test_past_its_deadline(self):
        with self.assertRaises(reasons.TooSlow):
            reasons.classify("error: x\n", deadline=time.monotonic() - 1)


class Bookkeeping(unittest.TestCase):
    def test_wanted_failed_not_read_for_this_finish(self):
        rows = [
            row("ok", "ok", "1"),
            row("dep", "dependency", "2"),
            row("read", "failed", "3"),
            row("restarted", "failed", "4", finished="2026-10-07T00:00:00+00:00"),
            row("new", "failed", "5"),
        ]
        found = {"3": [FINISHED, "hash", ""], "4": [FINISHED, "patch", ""]}
        self.assertEqual(
            [r["attr"] for r in reasons.wanted(rows, found)], ["restarted", "new"]
        )

    def test_wanted_again_once_when_the_rules_say_it_better(self):
        rows = [row("old", "failed", "1"), row("again", "failed", "2")]
        count = "===== 1 failed, 28 passed in 0.14s ====="
        found = {"1": [FINISHED, "tests", count], "2": [FINISHED, "tests", count, 2]}
        self.assertEqual([r["attr"] for r in reasons.wanted(rows, found)], ["old"])

    def test_wanted_again_for_cabals_missing_dependencies(self):
        rows = [row("old", "failed", "1"), row("again", "failed", "2")]
        found = {
            "1": [FINISHED, "haskellDeps", "Error: [Cabal-8010]", 2],
            "2": [FINISHED, "haskellDeps", "Error: [Cabal-8010]", 3, "base <4.20"],
        }
        self.assertEqual([r["attr"] for r in reasons.wanted(rows, found)], ["old"])

    def test_missing_deps(self):
        """Cabal's list, on one line or one per line, the last one said."""
        one_line = (
            "Configuring byline-1.1.3...\n"
            "Error: [Cabal-8010]\n"
            "Encountered missing or private dependencies:\n"
            "    haskeline >=0.8 && <0.8.4, optparse-applicative >=0.18 && <0.19\n"
            "CallStack (from HasCallStack):\n"
        )
        self.assertEqual(
            reasons.missing_deps(one_line),
            "haskeline >=0.8 && <0.8.4, optparse-applicative >=0.18 && <0.19",
        )
        per_line = (
            "Encountered missing or private dependencies:\n"
            "    old <1\n"
            "Configuring again...\n"
            "Error: [Cabal-8010]\n"
            "Encountered missing or private dependencies:\n"
            "    QuickCheck >=2.14.3 && <2.15,\n"
            "    \x1b[1mbytestring >=0.11.5 && <0.12\x1b[0m,\n"
            "\tcontainers >=0.6.7 && <0.7\n"
            "    \n"
            "    after a blank line, not one\n"
        )
        self.assertEqual(
            reasons.missing_deps(per_line),
            "QuickCheck >=2.14.3 && <2.15, bytestring >=0.11.5 && <0.12, "
            "containers >=0.6.7 && <0.7",
        )
        self.assertEqual(reasons.missing_deps("error: builder failed\n"), "")

    def test_columns_and_counts(self):
        rows = [row("a", "failed", "1"), row("b", "failed", "2"), row("c", "ok", "3")]
        found = {"1": [FINISHED, "hash", "error: hash mismatch"]}
        for r in rows:
            r.update(reasons.columns(r, found))
        self.assertEqual(rows[0]["failedBecause"], "hash")
        self.assertEqual(rows[0]["failedExcerpt"], "error: hash mismatch")
        self.assertEqual(rows[0]["missingDeps"], "")
        self.assertEqual(rows[2]["missingDeps"], "")
        cabal = {"1": [FINISHED, "haskellDeps", "Error: [Cabal-8010]", 3, "base <4.20"]}
        self.assertEqual(reasons.columns(rows[0], cabal)["missingDeps"], "base <4.20")
        self.assertEqual(rows[1]["failedBecause"], "")
        self.assertEqual(
            reasons.counts(rows), {"known": 1, "pending": 1, "by": {"hash": 1}}
        )


class LookUp(unittest.TestCase):
    def test_reads_classifies_and_remembers(self):
        rows = [row("a", "failed", "1"), row("b", "failed", "2"), row("c", "ok", "3")]
        found = {"9": [FINISHED, "hash", ""]}  # a build no longer failing
        logs = {"/nix/store/a.drv": log(HASH), "/nix/store/b.drv": None}
        with (
            mock.patch.object(
                hydra,
                "build_drv",
                side_effect=lambda b: f"/nix/store/{'ab'[int(b) - 1]}.drv",
            ),
            mock.patch.object(hydra, "build_log", side_effect=logs.get),
        ):
            self.assertEqual(cli.look_up_reasons(rows, found, time.monotonic()), 2)
        self.assertEqual(found["1"][:2], [FINISHED, "hash"])
        self.assertEqual(found["2"], [FINISHED, reasons.NO_LOG, "", reasons.VERSION])
        self.assertNotIn("9", found)

    def test_cabals_missing_dependencies_kept(self):
        rows = [row("a", "failed", "1")]
        cabal = (
            "Error: [Cabal-8010]\n"
            "Encountered missing or private dependencies:\n"
            "    QuickCheck >=2.14.3 && <2.15\n"
            "CallStack (from HasCallStack):\n"
        )
        found = {}
        with (
            mock.patch.object(hydra, "build_drv", return_value="/nix/store/a.drv"),
            mock.patch.object(hydra, "build_log", return_value=log(cabal)),
        ):
            cli.look_up_reasons(rows, found, time.monotonic())
        self.assertEqual(found["1"][1], "haskellDeps")
        self.assertEqual(
            found["1"][3:], [reasons.VERSION, "QuickCheck >=2.14.3 && <2.15"]
        )

    def test_read_again_but_gone_keeps_what_was_read(self):
        """A log read again under newer rules that Hydra no longer has keeps
        its reason, and isn't asked for again; a restarted build's is noLog."""
        rows = [row("a", "failed", "1"), row("b", "failed", "2")]
        found = {
            "1": [FINISHED, "haskellDeps", "Error: [Cabal-8010]", 2],
            "2": ["2026-01-01T00:00:00+00:00", "compile", "error: x", 3],
        }
        with (
            mock.patch.object(hydra, "build_drv", return_value="/nix/store/a.drv"),
            mock.patch.object(hydra, "build_log", return_value=None),
        ):
            kept = mock.Mock(down=False, logs={})
            cli.look_up_reasons(rows, found, time.monotonic(), kept)
        self.assertEqual(
            found["1"],
            [FINISHED, "haskellDeps", "Error: [Cabal-8010]", reasons.VERSION],
        )
        # Gone for the archive too (an add with no log marks it so).
        self.assertIn(mock.call(rows[0], None, "haskellDeps"), kept.add.call_args_list)
        self.assertEqual(reasons.wanted(rows, found), [])
        self.assertEqual(found["2"], [FINISHED, reasons.NO_LOG, "", reasons.VERSION])

    def test_at_most_so_many_and_gives_up_on_failures(self):
        rows = [row(f"p{i}", "failed", str(i)) for i in range(20)]
        with (
            mock.patch.object(cli, "MAX_LOGS", 3),
            mock.patch.object(hydra, "build_drv", return_value="/nix/store/x.drv"),
            mock.patch.object(hydra, "build_log", return_value=log(HASH)) as read,
        ):
            cli.look_up_reasons(rows, {}, time.monotonic())
        self.assertEqual(read.call_count, 3)
        with (
            mock.patch.object(hydra, "build_drv", side_effect=OSError("down")) as asked,
            mock.patch("sys.stderr", io.StringIO()),
        ):
            self.assertEqual(cli.look_up_reasons(rows, {}, time.monotonic()), 0)
        self.assertEqual(asked.call_count, cli.MAX_FAILURES_IN_A_ROW)

    def test_a_log_too_slow_to_classify_is_other(self):
        rows = [row("a", "failed", "1"), row("b", "failed", "2")]
        found, err = {}, io.StringIO()
        with (
            mock.patch.object(hydra, "build_drv", return_value="/nix/store/x.drv"),
            mock.patch.object(hydra, "build_log", return_value=log(HASH)),
            mock.patch.object(
                reasons, "classify", side_effect=[reasons.TooSlow, ("hash", "")]
            ),
            mock.patch("sys.stderr", err),
        ):
            self.assertEqual(cli.look_up_reasons(rows, found, time.monotonic()), 2)
        self.assertEqual(
            found["1"],
            [
                FINISHED,
                "other",
                f"not classified: over {cli.LOG_SECONDS} s",
                reasons.VERSION,
            ],
        )
        self.assertEqual(found["2"][1], "hash")  # the next log is still read
        self.assertIn("::warning::build 1: its log took over", err.getvalue())

    def test_read_again_too_slow_keeps_what_was_read(self):
        rows = [row("a", "failed", "1")]
        found = {"1": [FINISHED, "haskellDeps", "Error: [Cabal-8010]", 2]}
        with (
            mock.patch.object(hydra, "build_drv", return_value="/nix/store/x.drv"),
            mock.patch.object(hydra, "build_log", return_value=log(HASH)),
            mock.patch.object(reasons, "classify", side_effect=reasons.TooSlow),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            kept = mock.Mock(down=False, logs={})
            cli.look_up_reasons(rows, found, time.monotonic(), kept)
        self.assertEqual(
            found["1"],
            [FINISHED, "haskellDeps", "Error: [Cabal-8010]", reasons.VERSION],
        )
        # The log read is still kept, under the reason that stands.
        kept.add.assert_called_once()
        self.assertEqual(kept.add.call_args.args[2], "haskellDeps")

    def test_published_with_counts_and_the_cache(self):
        rows = [row("a", "failed", "1"), row("b", "failed", "2")]
        because = {"1": [FINISHED, "patch", "Hunk #1 FAILED"]}
        with tempfile.TemporaryDirectory() as d, mock.patch("builtins.print"):
            cli.publish(d, rows, {}, {"eval": 8}, 0, 0, {}, 0, because)
            written, meta = digest.read(d)
            self.assertEqual(reasons.read(d), because)
        self.assertEqual(written[("a", "x86_64-linux")]["failedBecause"], "patch")
        self.assertEqual(
            written[("a", "x86_64-linux")]["failedExcerpt"], "Hunk #1 FAILED"
        )
        self.assertEqual(
            meta["reasons"], {"known": 1, "pending": 1, "by": {"patch": 1}}
        )


class Hydra(unittest.TestCase):
    def test_derivation_and_log(self):
        answer = io.BytesIO(
            b'{"id": 1, "drvpath": "/nix/store/abc-aerogramme-0.3.0.drv"}'
        )
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra.urllib.request, "urlopen", return_value=answer),
        ):
            self.assertEqual(hydra.build_drv(1), "/nix/store/abc-aerogramme-0.3.0.drv")
        log = io.BytesIO(b"0123456789" * 10)
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra, "LOG_KEEP", 25),
            mock.patch.object(hydra.urllib.request, "urlopen", return_value=log) as get,
        ):
            found = hydra.build_log("/nix/store/abc-x.drv")
            self.assertEqual(found.tail, "5678901234567890123456789")
        # The whole log is kept (under LOG_MAX); only the rules read its end.
        self.assertEqual(
            (found.kept, found.size, found.truncated), (b"0123456789" * 10, 100, False)
        )
        self.assertTrue(get.call_args.args[0].full_url.endswith("/log/abc-x.drv"))

    def test_a_long_log_keeps_its_head_and_tail(self):
        body = bytes(range(48, 58)) * 10  # 100 bytes: "0123456789" ten times
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra, "LOG_KEEP", 7),
            mock.patch.object(hydra, "LOG_HEAD", 5),
            mock.patch.object(hydra, "LOG_MAX", 50),
            mock.patch.object(
                hydra.urllib.request, "urlopen", return_value=io.BytesIO(body)
            ),
        ):
            found = hydra.build_log("/nix/store/abc-x.drv")
            self.assertEqual(found.tail, "3456789")
        self.assertTrue(found.truncated)
        self.assertEqual(found.size, 100)
        self.assertEqual(
            found.kept, b"01234\n[... 88 bytes left out by nixkeeper ...]\n3456789"
        )

    def test_no_log_and_other_failures(self):
        gone = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b""))
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra.urllib.request, "urlopen", side_effect=gone),
        ):
            self.assertIsNone(hydra.build_log("/nix/store/abc-x.drv"))
        other = urllib.error.HTTPError("u", 502, "Bad Gateway", {}, io.BytesIO(b""))
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra.urllib.request, "urlopen", side_effect=other),
            self.assertRaises(urllib.error.HTTPError),
        ):
            hydra.build_log("/nix/store/abc-x.drv")
        no_drv = io.BytesIO(b'{"id": 1}')
        with (
            mock.patch.object(hydra.time, "sleep"),
            mock.patch.object(hydra.urllib.request, "urlopen", return_value=no_drv),
            self.assertRaises(OSError),
        ):
            hydra.build_drv(1)


if __name__ == "__main__":
    unittest.main()
