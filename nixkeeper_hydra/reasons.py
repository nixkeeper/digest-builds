"""Why a build failed, from its log: a reason ("cmake4", "hash", "patch",
...) and the few lines that say so. Each failed build's log is read once
(reasons.json keeps what was found, by build id with when it finished: a
build Hydra doesn't redo keeps its id from one evaluation to the next, and
a restarted one finishes again, so it's read again).

The rules come from nixpkgs-failure-dashboard's classifier
(https://github.com/Sigmanificient/nixpkgs-failure-dashboard, app/tagging.py
and app/classify.py, MIT License, Copyright (c) 2026 Sigmanificient), under
nixkeeper's own reason names: each is a pattern, and hints that must all be
somewhere in the log too; the log is read from its end, and the first rule
that matches, in order, says why. A log no rule explains is "other"."""

import json
import os
import re
import time
from dataclasses import dataclass, field

CACHE = "reasons.json"
# A terminal's colours and links, which build logs keep (rustc's errors,
# GCC's links to its warnings' documentation).
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# Other control characters a log can hold (a NUL in one, 2026-10-09): not
# for the digest's CSV, which some readers refuse with them (Python's before
# 3.11). Tabs and line breaks stay.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# The lines kept to say why: the one a rule matched and those after it,
# each cut to so many characters.
EXCERPT_LINES = 3
EXCERPT_WIDTH = 200
# Each line is matched on its first so many characters: a rule's text is
# near a line's start, and some patterns (compile's \S+\.(c|h|...)) take time
# growing with the square of a line's length. atuin's log on 2026-10-26 was
# one line of 4.2 million characters, hours for that pattern alone.
MATCH_WIDTH = 1000
# The rules' version, kept with each log read (reasons.json's fourth
# value): 2 since pytest's excerpt starts at its failed tests (2026-10-23),
# 3 since Cabal's missing dependencies are kept (missing_deps, 2026-12-05).
# A log an older version read that it now says better is read again, once.
VERSION = 3
# Cabal's list of the dependencies a Haskell package's bounds rule out, one
# per line or several on a line, comma-separated, each indented:
#
#     Error: [Cabal-8010]
#     Encountered missing or private dependencies:
#         QuickCheck >=2.14.3 && <2.15,
#         base >=4.14 && <4.20
MISSING_DEPS = "Encountered missing or private dependencies:"
# At most so many characters of the list are kept.
MISSING_DEPS_WIDTH = 2000
# A reason for a log Hydra doesn't have (gone, or never kept).
NO_LOG = "noLog"
OTHER = "other"


class TooSlow(Exception):
    """Raised when classify passes its deadline."""


@dataclass(frozen=True)
class Rule:
    reason: str
    pattern: str
    hints: tuple[str, ...] = field(default=())
    # Where the excerpt starts instead, when it's on a line before the
    # match: the line after it (pytest's failed tests, under its "short test
    # summary info", rather than only its count of them after).
    start: str | None = None


RULES = (
    Rule(
        "autotools",
        r"aclocal: error: couldn't open directory '.*': No such file or directory",
        ("error: aclocal failed with exit status: 1",),
    ),
    Rule(
        "boost",
        r"CMake Error at",
        ("(requested version 1.89.0)", "lib/cmake/Boost-1.89.0"),
    ),
    # CMake 4 dropped compatibility with projects asking for CMake < 3.5.
    Rule(
        "cmake4",
        r"CMake Error at",
        (
            "Compatibility with CMake < 3.5 has been removed",
            "add -DCMAKE_POLICY_VERSION_MINIMUM=3.5 to try configuring anyway",
        ),
    ),
    Rule(
        "cmake",
        r"CMake Error at",
        (
            "cmake flags:",
            "CMakeLists.txt",
            "-- Configuring incomplete, errors occurred!",
        ),
    ),
    Rule(
        "patchelf",
        r"auto-patchelf: \d+ dependencies could not be satisfied",
        (
            "auto-patchelf could not satisfy dependency",
            "auto-patchelf failed to find all the required dependencies",
        ),
    ),
    Rule(
        "pythonImport",
        r"(ImportError: cannot import name '.*' from '.*'"
        r"|ModuleNotFoundError: No module named '.*')",
        ("<module>",),
    ),
    Rule(
        "pythonDeps",
        r"(not installed)|(not satisfied by version)",
        ("Checking runtime dependencies", "Executing pythonRuntimeDepsCheck"),
    ),
    Rule(
        "pythonBuild",
        r"Traceback \(most recent call last\):",
        (
            "FileNotFoundError: [Errno 2]",
            "No such file or directory: 'setup.py'",
            "exec(compile(getattr(tokenize",
        ),
    ),
    Rule(
        "pythonBuild",
        r"(BackendUnavailable|ERROR Backend .* is not available)",
        ("Executing pypaBuildPhase", "pyproject_hooks._impl.BackendUnavailable"),
    ),
    Rule(
        "pythonDeps",
        r"ERROR Missing dependencies:",
        ("Creating a wheel...", "pypa build flags"),
    ),
    Rule(
        "tests",
        r"=========+.*(errors?|failed)",
        ("==== short test summary info ====",),
        start=r"=+ short test summary info =+",
    ),
    Rule(
        "pythonBuild",
        r"error: .* should use `buildPythonPackage` or `toPythonModule` if it is "
        r"to be part of the Python packages set.",
    ),
    Rule(
        "pythonMetadata",
        r"but \.dist-info/METADATA specifies version",
        ("Executing pythonMetadataCheckPhase", "pyprojectVersionPatchHook"),
    ),
    Rule(
        "pythonMetadata",
        r"importlib.metadata.PackageNotFoundError: No package metadata was found "
        r"for",
        ("pythonMetadataCheckPhase",),
    ),
    # Not in the dashboard's (2026-10-08, from a sample of Hydra's failed
    # builds): a header the compiler can't find, C++ and fatal errors,
    # Rust's, the linker's, and tests other than pytest's.
    Rule("header", r"fatal error: .*(file not found|No such file or directory)"),
    Rule(
        "compile",
        r"\S+\.(c|h|cc|cpp|cxx|c\+\+|hh|hpp|hxx|ipp|tcc|m|mm|cu|hs):\d+:\d+: "
        r"(fatal )?error:",
    ),
    Rule("compile", r"error: could not compile `[^`]+`"),
    Rule(
        "link",
        r"(collect2: error: ld returned \d+ exit status|ld(\.lld)?: error: "
        r"|undefined reference to `|clang(\+\+)?: error: linker command failed"
        r"|ERROR: modpost: .* undefined!)",
    ),
    Rule("tests", r"^FAILED \((failures|errors)=\d+", ("Ran ",)),
    Rule("tests", r"Test suite \S+: FAIL"),
    Rule("tests", r"^FAILED \S+::\S+"),
    Rule("tests", r"error: test failed, to rerun pass"),
    Rule(
        "haskellDeps",
        r"Error: \[Cabal-8010\]",
        ("Encountered missing or private dependencies:",),
    ),
    Rule("npm", r"npm error", ("package-lock.json",)),
    Rule(
        "npm",
        r"ERROR: npm failed to install dependencies",
        ("npm error", "Here are a few things you can try", "--legacy-peer-deps"),
    ),
    Rule(
        "lisp",
        r"BUILD FAILED: Can't create directory /homeless-shelter",
        ("; compilation unit aborted",),
    ),
    Rule("lisp", r"; compilation unit aborted", ("SBCL is free software",)),
    Rule("lisp", r"BUILD FAILED: Component .* not found", ("SBCL is free software",)),
    # Writing to $HOME, which builds don't have (/homeless-shelter).
    Rule(
        "home",
        r"(?i)(/homeless-shelter\S*:? .*(permission denied|read-only file system"
        r"|no such file or directory|can't create)|(permission denied|read-only "
        r"file system|no such file or directory).*/homeless-shelter)",
    ),
    Rule(
        "header",
        r": No such file or directory",
        ("#include <", "compilation terminated."),
    ),
    Rule(
        "download",
        r"error: cannot download .* from any mirror",
        ("curl: (", "Warning: Problem"),
    ),
    Rule(
        "hash",
        r"error: hash mismatch in fixed-output derivation",
        ("specified: ", "got: "),
    ),
    Rule(
        "patch",
        r"(hunks? FAILED -- saving rejects|\d+ out of \d+ hunk ignored)",
        ("Hunk #", "applying patch"),
    ),
    Rule(
        "patch",
        r"(hunks ignored -- saving rejects|\d+ out of \d+ hunk ignored)",
        ("Skipping patch", "applying patch"),
    ),
    Rule("substitute", r"substituteStream\(\) in derivation", ("ERROR:",)),
    Rule("substitute", r"substitute\(\): ERROR:", ("does not exist",)),
    Rule("missingFile", r"No such file or directory", ("error:",)),
    Rule(
        "symlinks",
        r"ERROR: noBrokenSymlinks: found \d+ dangling symlinks, \d+ reflexive "
        r"symlinks and \d+ unreadable symlinks",
    ),
    # Hydra's side, not the package's.
    Rule(
        "disk",
        r"note: build failure may have been caused by lack of free disk space",
    ),
)
_COMPILED = tuple(
    (rule, re.compile(rule.pattern), rule.start and re.compile(rule.start))
    for rule in RULES
)
# How far back from its match a rule's start is looked for.
START_WITHIN = 200
# Any error at all: the line to show for a log no rule explains (a Python
# exception, "error:", "fatal:").
ANY_ERROR = re.compile(r"(?i)(error:|exception:|fatal:)")


def excerpt(lines, at):
    """The lines that say why: lines[at] and up to EXCERPT_LINES - 1 after
    it, each cut to EXCERPT_WIDTH characters, without trailing blanks."""
    kept = [
        CONTROL.sub("", line).rstrip()[:EXCERPT_WIDTH]
        for line in lines[at : at + EXCERPT_LINES]
    ]
    while kept and not kept[-1]:
        kept.pop()
    return "\n".join(kept)


def classify(log, deadline=None):
    """(reason, excerpt) for a failed build's log (text): the first rule
    whose pattern is on some line, nearest the end, and whose hints are all
    in the log; else "other", with the last line that has an error, or the
    log's last lines. Each line is matched on its first MATCH_WIDTH
    characters.

    Raises TooSlow once time.monotonic() passes deadline, when one is
    given: a log no rule should take long on, read whatever it holds."""
    text = ANSI.sub("", log)
    lines = [line[:MATCH_WIDTH] for line in text.splitlines()]

    def in_time():
        if deadline is not None and time.monotonic() > deadline:
            raise TooSlow
        return True

    for rule, pattern, start in _COMPILED:
        if any(hint not in text for hint in rule.hints):
            continue
        for at in range(len(lines) - 1, -1, -1):
            if in_time() and pattern.search(lines[at]):
                if start:
                    for before in range(at - 1, max(-1, at - START_WITHIN), -1):
                        if start.search(lines[before]):
                            return rule.reason, excerpt(lines, before + 1)
                return rule.reason, excerpt(lines, at)
    for at in range(len(lines) - 1, -1, -1):
        if in_time() and ANY_ERROR.search(lines[at]):
            return OTHER, excerpt(lines, at)
    # No line says error: how it ended, its last lines.
    last = max((at for at, line in enumerate(lines) if line.strip()), default=None)
    if last is None:
        return OTHER, ""
    return OTHER, excerpt(lines, max(0, last - EXCERPT_LINES + 1))


def missing_deps(log):
    """The dependencies Cabal says a package's bounds rule out, from its log
    (text), as Cabal writes them, ", "-separated: "QuickCheck >=2.14.3 &&
    <2.15, base >=4.14 && <4.20". "" when it says none."""
    lines = ANSI.sub("", log).splitlines()
    at = next(
        (i for i in range(len(lines) - 1, -1, -1) if MISSING_DEPS in lines[i]), None
    )
    if at is None:
        return ""
    deps = []
    for line in lines[at + 1 :]:
        # The list ends at the first line that isn't indented, or is blank.
        if not line[:1].isspace() or not line.strip():
            break
        deps += [d.strip() for d in CONTROL.sub("", line).split(",") if d.strip()]
    return ", ".join(deps)[:MISSING_DEPS_WIDTH]


def outdated(seen):
    """Whether what was read (found's [finished, reason, excerpt, version,
    missingDeps?]) is one the rules now say better: a pytest excerpt of only
    its count of failed tests, read before VERSION 2; Cabal's missing
    dependencies, not kept before VERSION 3."""
    version = seen[3] if len(seen) > 3 else 1
    return (
        version < 2
        and seen[1] == "tests"
        and re.match(r"=+ .*(errors?|failed)", seen[2] or "") is not None
    ) or (version < 3 and seen[1] == "haskellDeps")


def wanted(rows, found):
    """The failed rows whose log to read: not read for this build as it
    finished (found: read's), or read with rules that now say it better
    (outdated)."""
    return [
        r
        for r in rows
        if r["status"] == "failed"
        and r["build"]
        and (
            (found.get(r["build"]) or [None])[0] != r["finished"]
            or outdated(found[r["build"]])
        )
    ]


def columns(row, found):
    """A row's failedBecause, failedExcerpt and missingDeps: what its log
    said, for a failed build read as it finished; else empty."""
    seen = found.get(row["build"]) if row["status"] == "failed" else None
    if not seen or seen[0] != row["finished"]:
        return {"failedBecause": "", "failedExcerpt": "", "missingDeps": ""}
    # Cleaned here too: excerpts read before CONTROL was.
    return {
        "failedBecause": seen[1],
        "failedExcerpt": CONTROL.sub("", seen[2]),
        "missingDeps": seen[4] if len(seen) > 4 else "",
    }


def counts(rows):
    """{"known", "pending", "by": {reason: failed jobs}} among the failed
    rows, from their columns."""
    failed = [r for r in rows if r["status"] == "failed"]
    by = {}
    for r in failed:
        if r.get("failedBecause"):
            by[r["failedBecause"]] = by.get(r["failedBecause"], 0) + 1
    known = sum(by.values())
    return {
        "known": known,
        "pending": len(failed) - known,
        "by": dict(sorted(by.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def read(directory):
    """reasons.json: {build id: [finished, reason, excerpt, version,
    missingDeps?]}, or {} (version: the rules', VERSION; none before 2;
    missingDeps: missing_deps', for haskellDeps since 3)."""
    try:
        with open(os.path.join(directory, CACHE)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def write(directory, found):
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, CACHE), "w") as f:
        json.dump(found, f, separators=(",", ":"), sort_keys=True)
        f.write("\n")
