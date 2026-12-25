"""`python3 -m nixkeeper_hydra [DATA_DIR]`: bring the digest in DATA_DIR
(default data/) up to date with Hydra's newest evaluation of nixpkgs master,
downloading its page only when that can bring something new (due); and the
branches' beside it (branches.py: haskell-updates, staging-next), likewise."""

import os
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from . import archive, blocked, branches, digest, hydra, lastsuccess, page, reasons

# While builds of the evaluation are still queued, its page is read again
# this often, for their results; and at least this often anyway, for builds
# Hydra restarted (same build, new result).
QUEUED_EVERY = timedelta(hours=6)
ANYWAY_EVERY = timedelta(hours=24)
# Fewer builds than this means the page was cut short, or Hydra changed it:
# nothing is published (nixkeeper then asks Hydra itself).
MIN_BUILDS = 100_000
# Build pages read a run (which dependency failed, blocked.py), a second
# apart: the rest wait for the next run. So many failures in a row: Hydra
# isn't answering, the rest wait too.
MAX_PAGES = 1500
MAX_MINUTES = 40
MAX_FAILURES_IN_A_ROW = 10
# Jobs asked their last successful build a run (lastsuccess.py), a second
# apart, within the same MAX_MINUTES: the 4,805 the digest lacked on
# 2026-10-07 take a few runs; after that, a handful a new evaluation.
MAX_LOOKUPS = 1500
# Failed builds' logs read a run (reasons.py), two requests each (the
# build's derivation, then its log), a second apart, within the same
# MAX_MINUTES: the ~4,700 failing on 2026-10-08 take several runs; after
# that, those a new evaluation brings (a build Hydra doesn't redo keeps its
# id, and its log).
MAX_LOGS = 600
# Seconds a log may take to classify (reasons.classify): MAX_MINUTES is
# only checked between logs, so one log that takes hours would run the job
# into its timeout every hour, before it publishes. Past it, the log is
# "other", saying so.
LOG_SECONDS = 30
# Logs read from our own archive (archive.py) at once, to judge them again
# under newer rules: no need for Hydra's pace, nor to count in MAX_LOGS.
ARCHIVE_AT_ONCE = 16
# And at most so long a run, of its MAX_MINUTES: the builds never read, which
# only Hydra has the logs of, need the rest.
ARCHIVE_MINUTES = 10


def look_up_blocked(rows, found, started):
    """Read the pages of the dependency-failed builds found (blocked.json's)
    doesn't know yet, at most MAX_PAGES and MAX_MINUTES since started, into
    found; drop what it has on builds that aren't any more. Returns how many
    were read and how many are still to read."""
    current = {r["build"] for r in rows if r["status"] == "dependency"}
    for build in set(found) - current:
        del found[build]
    read = read_pages(sorted(current - set(found)), found, started, MAX_PAGES)
    return read, len(current - set(found))


def read_pages(builds, found, started, max_pages):
    """Read the pages of builds (their failed steps) into found, at most
    max_pages, and within MAX_MINUTES since started. Returns how many were
    read."""
    read = in_a_row = 0
    for build in builds[: max(max_pages, 0)]:
        if time.monotonic() - started > MAX_MINUTES * 60:
            break
        if in_a_row >= MAX_FAILURES_IN_A_ROW:
            print(
                "::warning::Hydra stopped answering for build pages.", file=sys.stderr
            )
            break
        try:
            found[build] = blocked.failed_steps(hydra.build_page(build))
            read += 1
            in_a_row = 0
        except OSError as e:  # urllib's errors are OSErrors
            print(f"  build {build}: {e}", file=sys.stderr)
            in_a_row += 1
    return read


def look_up_staging_next_blocked(directory, master, started, max_pages):
    """Which dependency each staging-next job fails because of, for those
    that build on master at the same version (what staging-next breaks: a
    dependency's failure there, not the package's own): their pages read
    as master's (read_pages, within what's left of the run's max_pages),
    kept in blocked-staging-next.json, and staging-next.json.gz rewritten
    with a blockedBy column (named by master's and staging-next's jobs) and
    "blocked": {"known", "pending"}. master: the master digest's rows by
    (attr, system). Returns (read, pending)."""
    body = branches.read(directory, "staging-next")
    if not body or not master:
        return 0, 0
    columns = [c for c in body["columns"] if c != "blockedBy"]
    jobs = [dict(zip(body["columns"], values, strict=True)) for values in body["jobs"]]
    wanted = {
        j["build"]
        for j in jobs
        if j["status"] == "dependency"
        and (m := master.get((j["attr"], j["system"])))
        and m["status"] == "ok"
        and m["name"] == j["name"]
    }
    found = blocked.read(directory, blocked.STAGING_NEXT_CACHE)
    for build in set(found) - wanted:
        del found[build]
    read = read_pages(sorted(wanted - set(found)), found, started, max_pages)
    blocked.write(directory, found, blocked.STAGING_NEXT_CACHE)
    by_build, by_name = blocked.names([*master.values(), *jobs])
    for j in jobs:
        j["blockedBy"] = (
            blocked.blocked_by(j, found, by_build, by_name)
            if j["build"] in wanted
            else ""
        )
    pending = len(wanted - set(found))
    known = sum(1 for j in jobs if j["blockedBy"])
    branches.write(
        directory,
        "staging-next",
        {
            **{k: v for k, v in body.items() if k not in ("format", "jobs")},
            "columns": [*columns, "blockedBy"],
            "blocked": {"known": known, "pending": pending},
            "jobs": [[j.get(c) or "" for c in [*columns, "blockedBy"]] for j in jobs],
        },
    )
    print(
        f"staging-next's dependency failures: {read:,} read now, {known:,} known, "
        f"{pending:,} to read"
    )
    return read, pending


def look_up_last_success(rows, never, started):
    """Ask Hydra the last successful build of the rows lastsuccess.wanted
    picks, at most MAX_LOOKUPS and MAX_MINUTES since started: the answer
    goes into the row (lastSuccessAt "never" when there's none), and "never"
    into never too. Returns how many were asked."""
    asked = in_a_row = 0
    for row in lastsuccess.wanted(rows, never)[:MAX_LOOKUPS]:
        if time.monotonic() - started > MAX_MINUTES * 60:
            break
        if in_a_row >= MAX_FAILURES_IN_A_ROW:
            print(
                "::warning::Hydra stopped answering for last successes.",
                file=sys.stderr,
            )
            break
        try:
            found = hydra.last_success(row["attr"], row["system"])
        except (OSError, ValueError) as e:  # urllib's errors are OSErrors
            print(f"  {row['attr']}.{row['system']}: {e}", file=sys.stderr)
            in_a_row += 1
            continue
        in_a_row = 0
        asked += 1
        lastsuccess.fill(row, found)
        if found:
            never.pop(lastsuccess.job(row), None)
        else:
            never[lastsuccess.job(row)] = row["build"]
    return asked


def judge(row, log, found):
    """Put why row's build failed into found, from its log (hydra.Log, or
    None: Hydra has none). One read before under older rules keeps what they
    said when its log is gone or takes over LOG_SECONDS, marked read under
    these so it isn't asked for again. Returns the reason."""
    build = row["build"]
    before = found.get(build)
    again = before and before[0] == row["finished"]
    if log is None:
        if again:
            found[build] = before[:3] + [reasons.VERSION]
            return before[1]
        reason, lines = reasons.NO_LOG, ""
    else:
        try:
            reason, lines = reasons.classify(
                log.tail, deadline=time.monotonic() + LOG_SECONDS
            )
        except reasons.TooSlow:
            if again:
                found[build] = before[:3] + [reasons.VERSION]
                return before[1]
            print(
                f"::warning::build {build}: its log took over "
                f"{LOG_SECONDS} s to classify, left as {reasons.OTHER}",
                file=sys.stderr,
            )
            reason, lines = reasons.OTHER, f"not classified: over {LOG_SECONDS} s"
    found[build] = [row["finished"], reason, lines, reasons.VERSION]
    if reason == "haskellDeps":
        found[build].append(reasons.missing_deps(log.tail))
    return reason


def judge_again(rows, found, started, kept):
    """Judge rows, builds newer rules say better, from the logs kept,
    ARCHIVE_AT_ONCE at a time, for ARCHIVE_MINUTES and within MAX_MINUTES
    since started. One that can't be read there is left for Hydra, and so are
    the rest once a whole batch can't. Returns how many were judged."""
    judged = 0
    deadline = min(time.monotonic() + ARCHIVE_MINUTES * 60, started + MAX_MINUTES * 60)
    with ThreadPoolExecutor(ARCHIVE_AT_ONCE) as pool:
        for at in range(0, len(rows), ARCHIVE_AT_ONCE):
            if time.monotonic() > deadline:
                break
            batch = rows[at : at + ARCHIVE_AT_ONCE]
            logs = list(pool.map(lambda row: kept.read(row, deadline), batch))
            if not any(logs):
                break
            for row, log in zip(batch, logs, strict=True):
                if log is not None and time.monotonic() <= deadline:
                    kept.add(row, log, judge(row, log, found))
                    judged += 1
    return judged


def look_up_reasons(rows, found, started, kept=None):
    """Read the logs of the failed builds reasons.wanted picks into found
    ({build: [finished, reason, excerpt, version, missingDeps?]}); drop what
    it has on builds that aren't failed any more. Those only read again
    under newer rules (reasons.outdated) come from kept (an
    archive.Archive), if given and it has them; the others from Hydra, at
    most MAX_LOGS and MAX_MINUTES since started. Each log read there is also
    added to kept, and then those of the failed builds it has no log of yet.
    Returns how many were read."""
    current = {r["build"] for r in rows if r["status"] == "failed"}
    for build in set(found) - current:
        del found[build]
    read = in_a_row = 0
    todo = reasons.wanted(rows, found)
    if kept is not None:
        # Not one Hydra built again since: its log here may be the old one's.
        again = [
            r
            for r in todo
            if (found.get(r["build"]) or [None])[0] == r["finished"]
            and archive.path(r) in kept.logs
        ]
        read += judge_again(again, found, started, kept)
        todo = reasons.wanted(rows, found)
    to_classify = {row["build"] for row in todo}
    if kept is not None:
        todo += [
            r
            for r in rows
            if r["status"] == "failed"
            and r["build"]
            and r["build"] not in to_classify
            and kept.wants(r)
        ]
    for row in todo[:MAX_LOGS]:
        if row["build"] not in to_classify and kept.down:
            break
        if time.monotonic() - started > MAX_MINUTES * 60:
            break
        if in_a_row >= MAX_FAILURES_IN_A_ROW:
            print("::warning::Hydra stopped answering for build logs.", file=sys.stderr)
            break
        try:
            log = hydra.build_log(hydra.build_drv(row["build"]))
        except (OSError, ValueError) as e:  # urllib's errors are OSErrors
            print(f"  build {row['build']}: {e}", file=sys.stderr)
            in_a_row += 1
            continue
        in_a_row = 0
        if log is None and kept is not None and archive.path(row) in kept.logs:
            # Gone from Hydra, and the archive couldn't be read this time: it
            # still has it, for the next run.
            continue
        read += 1
        if row["build"] in to_classify:
            reason = judge(row, log, found)
        else:  # only for the archive
            reason = found[row["build"]][1]
        if kept is not None:
            kept.add(row, log, reason)
    return read


def archive_from_env(directory):
    """The archive the logs read go to, its index in directory, or None
    without BUILD_LOGS_TOKEN (the tests, local runs, forks)."""
    token = os.environ.get("BUILD_LOGS_TOKEN")
    return archive.Archive(directory, token) if token else None


def report_archive(kept):
    """Say what the run archived: printed, and in the job's summary on GitHub
    Actions (GITHUB_STEP_SUMMARY)."""
    if kept is None:
        return
    lines = kept.summary()
    print("  " + lines[0])
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as f:
            f.write("\n".join(lines) + "\n")


def due(latest, meta, now):
    """Why the page should be read now, or None: never read yet, a newer
    evaluation, builds of this one still queued (every QUEUED_EVERY), or
    ANYWAY_EVERY since it was."""
    if not meta:
        return "no digest yet"
    if meta.get("eval") != latest:
        return f"evaluation {latest} (the digest has {meta.get('eval')})"
    age = now - datetime.fromisoformat(meta["fetchedAt"])
    queued = (meta.get("counts") or {}).get("queued", 0)
    if queued and age >= QUEUED_EVERY:
        return f"{queued} builds were still queued"
    if age >= ANYWAY_EVERY:
        return "a day since it was read"
    return None


def publish(
    directory, rows, found, meta, read, pending, never, asked, because=None, kept=None
):
    """Write the digest: rows with their blockedBy (from found), meta with
    how many dependency failures are known and still to read, and how many
    last successes are known, never were, and are still to ask (never,
    asked: look_up_last_success's); and why failed builds failed (because:
    look_up_reasons' found, {} for none read yet), with how many of each; and
    the index of the logs kept (an archive.Archive), if given."""
    because = {} if because is None else because
    for r in rows:
        r.update(reasons.columns(r, because))
    by_build, by_name = blocked.names(rows)
    for r in rows:
        r["blockedBy"] = (
            blocked.blocked_by(r, found, by_build, by_name)
            if r["status"] == "dependency"
            else ""
        )
    known = sum(1 for r in rows if r["blockedBy"])
    meta = {k: v for k, v in meta.items() if k != "format"}
    meta["blocked"] = {"known": known, "pending": pending}
    # Jobs that succeed again, or left the evaluation, needn't be remembered.
    current = {
        lastsuccess.job(r): r["build"]
        for r in rows
        if r["status"] in lastsuccess.NOT_OK
    }
    for job in [j for j in never if j not in current]:
        del never[job]
    lastsuccess.mark_never(rows, never)
    meta["lastSuccess"] = lastsuccess.counts(rows, never)
    meta["reasons"] = reasons.counts(rows)
    if kept is not None:
        meta["buildLogs"] = kept.counts(rows)
        kept.write(rows)
    blocked.write(directory, found)
    lastsuccess.write(directory, never)
    reasons.write(directory, because)
    digest.write(directory, rows, meta)
    print(
        f"  dependency failures: {read:,} read now, {known:,} known, "
        f"{pending:,} to read"
    )
    ls = meta["lastSuccess"]
    print(
        f"  last successes: {asked:,} asked now, {ls['known']:,} known, "
        f"{ls['never']:,} never, {ls['pending']:,} to ask"
    )
    rs = meta["reasons"]
    print(
        f"  failed builds' logs: {rs['known']:,} read, {rs['pending']:,} to read; "
        + ", ".join(f"{n:,} {reason}" for reason, n in rs["by"].items())
    )


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    directory = argv[0] if argv else "data"
    now = datetime.now(UTC)
    started = time.monotonic()
    previous, meta = digest.read(directory)
    found = blocked.read(directory)
    never = lastsuccess.read(directory)
    because = reasons.read(directory)
    kept = archive_from_env(directory)
    # The branches first, on their own: a failure keeps their last files.
    branches.update_all(directory, now, due, previous, meta.get("eval"))
    latest = hydra.latest_eval()
    why = due(latest, meta, now)
    if not why:
        # Nothing new on the evaluation, but its dependency failures may
        # still be to read (the first runs, or a capped one).
        rows = sorted(previous.values(), key=lambda r: (r["attr"], r["system"]))
        read, pending = look_up_blocked(rows, found, started)
        # staging-next's after master's, with the pages left.
        look_up_staging_next_blocked(directory, previous, started, MAX_PAGES - read)
        asked = look_up_last_success(rows, never, started)
        logs = look_up_reasons(rows, because, started, kept)
        report_archive(kept)
        if not read and not asked and not logs:
            print(f"Evaluation {latest}: nothing new since {meta['fetchedAt']}.")
            return 0
        publish(
            directory, rows, found, meta, read, pending, never, asked, because, kept
        )
        return 0
    print(f"Reading evaluation {latest}: {why}...")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "eval.html")
        hydra.download_eval(latest, path)
        size = os.path.getsize(path)
        with open(path, encoding="utf-8", errors="replace") as f:
            builds, revision = page.parse(f.read())
    took = time.monotonic() - started
    print(f"  {size / 1e6:.0f} MB, {len(builds):,} builds, in {took:.0f} s")
    if len(builds) < MIN_BUILDS:
        print(
            f"::error::Only {len(builds):,} builds on evaluation {latest}'s page "
            f"(expected over {MIN_BUILDS:,}): not published.",
            file=sys.stderr,
        )
        return 1
    rows = digest.merge(builds, previous)
    counts = Counter(r["status"] for r in rows)
    read, pending = look_up_blocked(rows, found, started)
    look_up_staging_next_blocked(
        directory,
        {(r["attr"], r["system"]): r for r in rows},
        started,
        MAX_PAGES - read,
    )
    asked = look_up_last_success(rows, never, started)
    look_up_reasons(rows, because, started, kept)
    report_archive(kept)
    known = sum(1 for r in rows if r["status"] != "ok" and r["lastSuccessBuild"])
    publish(
        directory,
        rows,
        found,
        {
            "eval": latest,
            "revision": revision,
            "fetchedAt": now.isoformat(timespec="seconds"),
            "builds": len(rows),
            "counts": dict(sorted(counts.items())),
        },
        read,
        pending,
        never,
        asked,
        because,
        kept,
    )
    print(
        "  "
        + ", ".join(f"{n:,} {status}" for status, n in sorted(counts.items()))
        + f"; last success known for {known:,} of {len(rows) - counts['ok']:,} not ok"
    )
    return 0
