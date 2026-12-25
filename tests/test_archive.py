"""archive.py: the failed builds' logs kept for build-logs.nixkeeper.com,
and cli.look_up_reasons adding the logs it reads."""

import gzip
import http.client
import io
import os
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from nixkeeper_hydra import archive, cli, digest, hydra, reasons
from tests.test_reasons import FINISHED, HASH
from tests.test_reasons import row as failed_row


def row(attr, build="352346093", system="x86_64-linux"):
    return {
        **failed_row(attr, "failed", build),
        "system": system,
    }


class Path(unittest.TestCase):
    def test_a_folder_per_package(self):
        self.assertEqual(
            archive.path(row("python313Packages.foo")),
            "python313Packages.foo/2026-10-06T0000-x86_64-linux-352346093.log",
        )

    def test_unsafe_names_are_left_out(self):
        for attr in ("../etc", "a/b", ".hidden", "", "a..b"):
            self.assertIsNone(archive.path(row(attr)), attr)
        self.assertIsNone(archive.path(row("hello", build="1/2")))
        self.assertIsNone(archive.path({**row("hello"), "finished": ""}))


TEXT = HASH.encode()
LOG = hydra.Log(TEXT, len(TEXT))


class Site:
    """The Worker: what it was sent, {path: body}; refusing with error, if
    set."""

    def __init__(self, error=None):
        self.logs, self.error, self.asked, self.requests = {}, error, 0, []

    def urlopen(self, request, timeout):
        self.asked += 1
        if self.error:
            raise self.error
        self.requests.append(request)
        self.logs[request.full_url.removeprefix(archive.URL + "/")] = request.data
        return io.BytesIO(b"Kept.")

    def __enter__(self):
        self.patches = [
            mock.patch("urllib.request.urlopen", self.urlopen),
            mock.patch("sys.stderr", io.StringIO()),
        ]
        self.stderr = [p.start() for p in self.patches][1]
        return self

    def __exit__(self, *_):
        for p in self.patches:
            p.stop()


class Kept(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def test_sent_and_remembered(self):
        hello, big = row("hello"), row("a+b", build="2")
        kept = archive.Archive(self.dir, "secret")
        with Site() as site:
            kept.add(hello, LOG, "hash")
            kept.add(big, hydra.Log(b"head [...] tail", 5_000_000, True), "other")
            kept.add(row("../x"), LOG, "other")
        self.assertEqual(
            list(site.logs),
            [archive.path(hello), "a%2Bb/2026-10-06T0000-x86_64-linux-2.log"],
        )
        self.assertEqual(gzip.decompress(site.logs[archive.path(hello)]), TEXT)
        sent = site.requests[0]
        self.assertEqual(sent.get_method(), "PUT")
        self.assertEqual(sent.get_header("Authorization"), "Bearer secret")
        self.assertEqual(sent.get_header("X-log-reason"), "hash")
        self.assertEqual(sent.get_header("X-log-bytes"), str(len(TEXT)))
        lines = kept.summary()
        self.assertTrue(lines[0].startswith("Build logs: 2 archived, 5.00 MB, "))
        self.assertTrue(lines[1].startswith("- a+b/"))
        kept.write([hello, big])
        again = archive.Archive(self.dir, "secret")
        self.assertFalse(again.wants(hello))
        # Built again by Hydra: another log.
        self.assertTrue(again.wants({**hello, "finished": "2026-12-01T00:00:00"}))
        self.assertTrue(again.logs[archive.path(big)]["truncated"])
        self.assertEqual(
            again.counts([hello, big, row("new", build="3")]),
            {"kept": 2, "gzip": sum(map(len, site.logs.values())), "pending": 1},
        )
        self.assertEqual(again.summary(), ["Build logs: none archived this run."])
        # Read again under newer rules: not sent again, but the index says why.
        with Site() as site:
            again.add(big, LOG, "pythonName")
        self.assertEqual(site.asked, 0)
        self.assertEqual(again.logs[archive.path(big)]["reason"], "pythonName")

    def test_no_log_on_hydra(self):
        kept = archive.Archive(self.dir, "secret")
        kept.add(row("hello"), None, reasons.NO_LOG)
        self.assertFalse(kept.wants(row("hello")))
        kept.write([row("hello")])
        self.assertFalse(archive.Archive(self.dir, "secret").wants(row("hello")))
        kept.write([])  # it builds again
        self.assertEqual(archive.Archive(self.dir, "secret").gone, {})

    def test_down(self):
        kept = archive.Archive(self.dir, "secret")
        with Site(OSError("no route")) as site:
            for build in range(5):
                kept.add(row("hello", build=str(build)), LOG, "hash")
        self.assertEqual(site.asked, archive.MAX_FAILURES_IN_A_ROW)
        self.assertTrue(kept.down)
        self.assertTrue(kept.wants(row("hello", build="0")))

    def test_answer_cut_short(self):
        kept = archive.Archive(self.dir, "secret")
        with Site(http.client.IncompleteRead(b"Ke", 3)):
            kept.add(row("hello"), LOG, "hash")
        self.assertTrue(kept.wants(row("hello")))

    def test_token_refused(self):
        kept = archive.Archive(self.dir, "wrong")
        refused = urllib.error.HTTPError("", 401, "Unauthorized", {}, None)
        with Site(refused) as site:
            kept.add(row("a"), LOG, "hash")
            kept.add(row("b"), LOG, "hash")
        self.assertEqual(site.asked, 1)
        self.assertIn("no more are sent", site.stderr.getvalue())
        self.assertNotIn("wrong", site.stderr.getvalue())


class LookUp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        # "new" isn't classified yet; "before" was, when there was no archive,
        # and so was "gone", whose log Hydra has dropped since.
        self.rows = [
            row("before", build="1"),
            row("gone", build="2"),
            row("new", build="3"),
        ]
        self.found = {
            "1": [FINISHED, "patch", "Hunk #1 FAILED"],
            "2": [FINISHED, "tests", "1 failed"],
        }

    def look_up(self, kept, site):
        logs = {"1": LOG, "2": None, "3": LOG}
        with (
            site,
            mock.patch.object(hydra, "build_drv", side_effect=lambda b: b) as asked,
            mock.patch.object(hydra, "build_log", side_effect=logs.get),
        ):
            cli.look_up_reasons(self.rows, self.found, time.monotonic(), kept)
        return [c.args[0] for c in asked.call_args_list]

    def test_the_new_first_then_those_without_a_log(self):
        before = dict(self.found)
        kept = archive.Archive(self.dir, "secret")
        self.assertEqual(self.look_up(kept, Site()), ["3", "1", "2"])
        self.assertEqual(
            {where.split("/")[0]: e["reason"] for where, e in kept.logs.items()},
            {"before": "patch", "new": "hash"},
        )
        # What was read before stays as it was.
        self.assertEqual({b: self.found[b] for b in before}, before)
        self.assertEqual(self.look_up(kept, Site()), [])

    def test_down_hydra_is_only_asked_for_the_new(self):
        kept = archive.Archive(self.dir, "secret")
        refused = urllib.error.HTTPError("", 401, "Unauthorized", {}, None)
        self.assertEqual(self.look_up(kept, Site(refused)), ["3"])
        self.assertEqual(self.found["3"][1], "hash")
        self.assertEqual(self.look_up(archive.Archive(self.dir, "t"), Site())[0], "1")

    def outdated_and_kept(self):
        """An archive with every row's log, their reasons from older rules
        ("other", which the log says is a hash)."""
        kept = archive.Archive(self.dir, "secret")
        with Site() as site:
            for r in self.rows:
                kept.add(r, LOG, "other")
                self.found[r["build"]] = [FINISHED, "other", "x", 3]
        return kept, site.logs

    def test_read_again_from_the_archive(self):
        kept, logs = self.outdated_and_kept()

        def urlopen(request, timeout):
            self.assertEqual(request.get_method(), "GET")
            return io.BytesIO(logs[request.full_url.removeprefix(archive.URL + "/")])

        site = Site()
        site.urlopen = urlopen
        self.assertEqual(self.look_up(kept, site), [])  # Hydra isn't asked
        for build in "123":
            self.assertEqual(self.found[build][1], "hash")
            self.assertEqual(self.found[build][3], reasons.VERSION)
        self.assertEqual({e["reason"] for e in kept.logs.values()}, {"hash"})

    def test_what_the_archive_cannot_give_comes_from_hydra(self):
        kept, logs = self.outdated_and_kept()

        site = Site()
        sent = site.urlopen

        def urlopen(request, timeout):
            if request.get_method() == "PUT":
                return sent(request, timeout)
            if "/before/" in request.full_url:
                raise urllib.error.HTTPError("", 404, "Not Found", {}, None)
            body = logs[request.full_url.removeprefix(archive.URL + "/")]
            return io.BytesIO(body[:-9] if "/new/" in request.full_url else body)

        site.urlopen = urlopen
        # One gone there, and one cut short.
        self.assertEqual(self.look_up(kept, site), ["1", "3"])
        self.assertEqual({self.found[b][1] for b in "123"}, {"hash"})
        self.assertEqual(list(site.logs), [archive.path(self.rows[0])])  # sent again

    def test_archive_down_hydra_is_asked(self):
        kept, _ = self.outdated_and_kept()
        self.assertEqual(self.look_up(kept, Site(OSError("down"))), ["1", "2", "3"])
        self.assertEqual(self.found["1"][1], "hash")
        # Gone from Hydra, but the archive has it: for the next run.
        self.assertEqual(self.found["2"], [FINISHED, "other", "x", 3])

    def test_built_again_is_read_from_hydra(self):
        """Within the same minute, its path is the build's before."""
        kept, _ = self.outdated_and_kept()
        self.rows = [{**self.rows[0], "finished": FINISHED.replace(":00+", ":30+")}]
        self.assertEqual(archive.path(self.rows[0]), archive.path(row("before", "1")))
        self.assertEqual(self.look_up(kept, Site(OSError("not asked"))), ["1"])
        self.assertEqual(self.found["1"][0], self.rows[0]["finished"])

    def test_no_time_left_for_the_archive(self):
        kept, _ = self.outdated_and_kept()
        read = mock.Mock(return_value=LOG)
        with mock.patch.object(kept, "read", read):
            with mock.patch.object(cli, "ARCHIVE_MINUTES", -1):
                self.assertEqual(
                    cli.judge_again(self.rows, self.found, time.monotonic(), kept), 0
                )
            read.assert_not_called()
            # It ran out while they downloaded: none is judged.
            now = time.monotonic()
            late = now + cli.ARCHIVE_MINUTES * 60 + 1
            with mock.patch.object(
                cli.time, "monotonic", side_effect=[now, now, late, late, late]
            ):
                self.assertEqual(cli.judge_again(self.rows, self.found, now, kept), 0)
        self.assertEqual(self.found["1"][3], 3)

    def test_longer_than_any_log_kept(self):
        kept, logs = self.outdated_and_kept()
        r = self.rows[0]
        with Site() as site, mock.patch.object(archive, "LOG_MAX", len(TEXT) - 1):
            site.asked = 0
            with mock.patch(
                "urllib.request.urlopen",
                return_value=io.BytesIO(logs[archive.path(r)]),
            ):
                self.assertIsNone(kept.read(r, time.monotonic() + 9))

    def test_without_a_token_as_before(self):
        self.assertEqual(self.look_up(None, Site()), ["3"])
        for env in ({}, {"BUILD_LOGS_TOKEN": ""}):  # a secret not set is empty
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertIsNone(cli.archive_from_env(self.dir))

    def test_published(self):
        kept = archive.Archive(self.dir, "secret")
        self.look_up(kept, Site())
        with mock.patch("builtins.print"):
            cli.publish(
                self.dir, self.rows, {}, {"eval": 8}, 0, 0, {}, 0, self.found, kept
            )
        _, meta = digest.read(self.dir)
        self.assertEqual(meta["buildLogs"]["kept"], 2)
        self.assertEqual(meta["buildLogs"]["pending"], 0)
        self.assertEqual(archive.Archive(self.dir, "secret").logs, kept.logs)

    def test_reported(self):
        summary = os.path.join(self.dir, "summary.md")
        env = {"BUILD_LOGS_TOKEN": "secret", "GITHUB_STEP_SUMMARY": summary}
        with mock.patch.dict(os.environ, env), mock.patch("builtins.print"):
            cli.report_archive(cli.archive_from_env(self.dir))
        with open(summary) as f:
            self.assertEqual(f.read(), "Build logs: none archived this run.\n")


if __name__ == "__main__":
    unittest.main()
