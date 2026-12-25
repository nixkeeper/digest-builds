"""Failed builds' whole logs, kept at build-logs.nixkeeper.com: a folder per
package, a log per failed build, as nixpkgs-update-logs.nixos.org keeps the
update bot's.

The digest already reads every failed build's log once (cli.look_up_reasons)
and keeps only a reason and a few lines (reasons.py). With BUILD_LOGS_TOKEN
set, each log read is also sent, gzipped, to the Worker there (worker/), at
the path it's then read from:

    <attr>/<finished>-<system>-<build>.log   e.g.
    hello/2026-11-11T1556-x86_64-linux-352346093.log

build-logs.json.gz, in the digest's folder, lists the logs kept. A failed
build it doesn't list is read from Hydra again by the next run, so a log that
couldn't be sent isn't lost, and the builds that were failing before there
was an archive get theirs."""

import gzip
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib

from .hydra import LOG_MAX, USER_AGENT, Deadline, Log

URL = "https://build-logs.nixkeeper.com"
INDEX = "build-logs.json.gz"
# Seconds without an answer before a log counts as not sent, and how many of
# those in a row mean the archive is down: the run sends no more.
TIMEOUT = 60
MAX_FAILURES_IN_A_ROW = 3
# Hydra's job names: a folder each. Anything else (a path separator, "..")
# isn't kept. The Worker takes the same names (worker.mjs).
ATTR = re.compile(r"[A-Za-z0-9_+'-][A-Za-z0-9_.+'-]{0,199}")
SYSTEM = re.compile(r"[a-z0-9_]+-[a-z0-9_]+")


def path(row):
    """The path row's log is read from: <attr>/<finished>-<system>-<build>.log,
    finished as 2026-11-11T1556 (UTC, to the minute). None for a row whose
    names don't make a safe path."""
    attr, system, build = row["attr"], row["system"], str(row["build"])
    if not (
        ATTR.fullmatch(attr)
        and ".." not in attr
        and SYSTEM.fullmatch(system)
        and build.isdigit()
        and row.get("finished")
    ):
        return None
    stamp = row["finished"][:16].replace(":", "")
    return f"{attr}/{stamp}-{system}-{build}.log"


class Archive:
    """The logs kept, as the last run left them in directory, and those this
    run adds.

    logs: {path: {"reason", "bytes", "gzip", "truncated"?}}, bytes as Hydra
    sent it, gzip as kept.
    gone: {build: finished} of the failed builds Hydra has no log of, not to
    be asked again.
    down: whether the archive stopped answering, or refused the token."""

    def __init__(self, directory, token, url=URL):
        self.directory, self.token, self.url = directory, token, url
        self.added = []
        self.in_a_row = 0
        self.down = False
        try:
            with gzip.open(os.path.join(directory, INDEX)) as f:
                index = json.load(f)
        except FileNotFoundError:
            index = {}
        self.logs = index.get("logs", {})
        self.gone = index.get("gone", {})

    def wants(self, row):
        """Whether row, a failed build, has no log here, and may get one."""
        where = path(row)
        return (
            where is not None
            and where not in self.logs
            and self.gone.get(row["build"]) != row["finished"]
        )

    def read(self, row, deadline):
        """The log kept of row's build (hydra.Log), or None when there's none
        here or it can't be read by deadline (time.monotonic()'s): Hydra is
        asked for it then. One the archive says it doesn't have leaves the
        index, so it's sent again."""
        where = path(row)
        entry = self.logs.get(where)
        if entry is None:
            return None
        request = urllib.request.Request(
            f"{self.url}/{urllib.parse.quote(where)}",
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
        )
        try:
            with (
                urllib.request.urlopen(request, timeout=TIMEOUT) as answer,
                gzip.open(Deadline(answer, deadline)) as unpacked,
            ):
                # No log kept is longer (hydra.build_log).
                body = unpacked.read(LOG_MAX + 1)
            if len(body) > LOG_MAX:
                raise OSError(f"over {LOG_MAX:,} bytes")
        except (OSError, EOFError, zlib.error, http.client.HTTPException) as e:
            print(f"  {where}: not read from the archive: {e}", file=sys.stderr)
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                del self.logs[where]
            return None
        return Log(body, entry["bytes"], entry.get("truncated", False))

    def add(self, row, log, reason):
        """Send log (hydra.Log, or None: Hydra has none) of row's build, with
        reason. One that can't be sent is left for the next run; one already
        kept only gets its reason in the index brought up to date."""
        if (where := path(row)) in self.logs:
            self.logs[where]["reason"] = reason
        if not self.wants(row) or self.down:
            return
        if log is None:
            self.gone[row["build"]] = row["finished"]
            return
        body = gzip.compress(log.kept, compresslevel=9, mtime=0)
        try:
            self._put(where, body, reason, log.size)
        except (OSError, http.client.HTTPException) as e:
            # urllib's errors are OSErrors; an answer cut short isn't.
            self.in_a_row += 1
            refused = isinstance(e, urllib.error.HTTPError) and e.code == 401
            self.down = refused or self.in_a_row >= MAX_FAILURES_IN_A_ROW
            more = "; no more are sent this run" if self.down else ""
            print(f"::warning::{where}: not archived: {e}{more}", file=sys.stderr)
            return
        self.in_a_row = 0
        self.logs[where] = {"reason": reason, "bytes": log.size, "gzip": len(body)}
        if log.truncated:
            self.logs[where]["truncated"] = True
        self.added.append(where)

    def _put(self, where, body, reason, size):
        request = urllib.request.Request(
            f"{self.url}/{urllib.parse.quote(where)}",
            data=body,
            method="PUT",
            headers={
                "Authorization": f"Bearer {self.token}",
                "User-Agent": USER_AGENT,
                "Content-Type": "application/gzip",
                "X-Log-Reason": reason,
                "X-Log-Bytes": str(size),
            },
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
            answer.read()

    def counts(self, rows):
        """meta.json's "buildLogs": how many logs are kept, their size (as
        kept), and how many of rows' failed builds still have none."""
        return {
            "kept": len(self.logs),
            "gzip": sum(e["gzip"] for e in self.logs.values()),
            "pending": sum(
                1
                for r in rows
                if r["status"] == "failed" and r["build"] and self.wants(r)
            ),
        }

    def write(self, rows):
        """Write build-logs.json.gz, forgetting the builds without a log that
        aren't among rows' failed ones any more."""
        failed = {r["build"] for r in rows if r["status"] == "failed"}
        self.gone = {b: at for b, at in self.gone.items() if b in failed}
        index = {"url": self.url, "logs": self.logs, "gone": self.gone}
        body = json.dumps(index, separators=(",", ":"), sort_keys=True).encode()
        os.makedirs(self.directory, exist_ok=True)
        with open(os.path.join(self.directory, INDEX), "wb") as f:
            f.write(gzip.compress(body, compresslevel=9, mtime=0))

    def summary(self, largest=5):
        """What this run sent, as Markdown lines: how many logs, their size
        and the largest."""
        if not self.added:
            return ["Build logs: none archived this run."]
        sent = {where: self.logs[where] for where in self.added}
        raw = sum(e["bytes"] for e in sent.values())
        packed = sum(e["gzip"] for e in sent.values())
        lines = [
            f"Build logs: {len(sent):,} archived, {_mb(raw)}, {_mb(packed)} gzipped."
        ]
        top = sorted(sent.items(), key=lambda kv: -kv[1]["bytes"])[:largest]
        lines += [
            f"- {where}: {_mb(e['bytes'])}, {_mb(e['gzip'])} gzipped"
            for where, e in top
        ]
        return lines


def _mb(n):
    """n bytes as MB, to two decimals."""
    return f"{n / 1e6:,.2f} MB"
