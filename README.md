# nixkeeper-hydra

A digest of [Hydra](https://hydra.nixos.org)'s builds of nixpkgs master, for
[nixkeeper](https://github.com/nixkeeper/nixkeeper): every job of the newest
evaluation with its newest finished build, its status, and the last time it
built successfully, in one small file kept up to date by a workflow.
nixkeeper reads it instead of asking Hydra about each of its packages' jobs
one at a time.

## The digest

On the `data` branch:

- [`data/builds.csv.gz`](https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/builds.csv.gz):
  one row per job on x86_64-linux, aarch64-linux and aarch64-darwin, sorted
  by attribute and platform:

  | Column | Meaning |
  |---|---|
  | `attr`, `system` | the job (`wesnoth`, `x86_64-linux`) |
  | `build` | its newest finished build: `https://hydra.nixos.org/build/<build>`. From the newest evaluation, or while its build there is still queued, from an earlier one (what Hydra's latest builds of the job say) |
  | `status` | `ok`, `failed` (the package's own failure), `dependency` (a dependency failed), `unfinished` (aborted, timed out, a limit exceeded, ...) or `queued` (a job new to the digest, not built yet) |
  | `finished` | when it finished (ISO 8601, UTC); empty when queued |
  | `name` | what it builds (`wesnoth-1.18.8`): master's version |
  | `lastSuccessBuild`, `lastSuccessAt`, `lastSuccessName` | for a build that isn't ok, the job's last successful build, when it finished, and its name; `lastSuccessAt` is `never` (the others empty) when Hydra says the job never succeeded; all empty while it isn't known yet (below) |
  | `blockedBy` | for a `dependency` build, which dependency failed: the nixpkgs attribute of its job (`python314Packages.python-ldap`), or its derivation's name when no job of that platform builds it (`source`, a download; `python3.12-anyio-4.14.2`); several space-separated; empty until its page is read (below) |
  | `failedBecause`, `failedExcerpt` | for a `failed` build, why, from its log: `compile`, `tests`, `link`, `header`, `cmake4` (CMake 4 dropped CMake < 3.5), `cmake`, `boost`, `configure` (autotools, Meson or pkg-config stopped, mostly at a library that isn't there), `compilerCrash`, `pythonImport`, `pythonDeps`, `pythonBuild`, `pythonMetadata` (its version isn't the derivation's), `pythonName` (its name isn't the derivation's `pname`), `flit4` (flit_core 4 refuses it), `pyo3` (its PyO3 doesn't know this Python yet), `pytest` (pytest stopped before running a test), `haskellDeps`, `cargoDeps`, `npm`, `lisp`, `home` (writes to `$HOME`), `download`, `hash`, `patch`, `substitute`, `missingFile`, `missingTool`, `symlinks`, `patchelf`, `autotools`, `disk` (Hydra's side), or `other` (none of those); `noLog` when Hydra has no log. `failedExcerpt` is up to three lines that say so (the one a rule matched and those after it; for pytest's tests, its failed tests from its short test summary, then its count; or for `other` the last error line, or how the log ended). Both empty until its log is read (below) |
  | `missingDeps` | for a `failed` build whose reason is `haskellDeps`: the dependencies Cabal says the package's version bounds rule out, as Cabal writes them, `, `-separated (`QuickCheck >=2.14.3 && <2.15, base >=4.14 && <4.20`); empty otherwise |

- [`data/meta.json`](https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/meta.json):
  which evaluation it is (`eval`), the nixpkgs commit Hydra evaluated
  (`revision`), when its page was read (`fetchedAt`), and how many jobs
  have each status (`counts`); `blocked`: how many dependency failures'
  blockers are known, and how many are still to read; `lastSuccess`: of
  the jobs that aren't ok, how many have a known last success, never
  succeeded, and are still to ask (below); `reasons`: of the failed jobs,
  how many have a reason known and still to read, and how many have each
  reason (`by`). A reader can compare `eval` with the newest
  on Hydra's [list of evaluations](https://hydra.nixos.org/jobset/nixpkgs/unstable/evals)
  to know whether the digest is current. (Not with `latest-eval`: that's the
  newest evaluation whose builds have all finished, often a day or more
  behind.)

- [`data/haskell-updates.json.gz`](https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/haskell-updates.json.gz)
  (about 125 KB): the same for the `haskell-updates` branch, where the
  Haskell team updates `haskellPackages` before merging into master (about
  every two weeks): its jobset's newest evaluation, each job's build there,
  status and name (the branch's version), with which evaluation and commit
  it is:

  ```json
  {"format": 1, "jobset": "nixpkgs/haskell-updates", "eval": 1829685,
   "revision": "4e9d3032...", "fetchedAt": "...", "builds": 8709,
   "counts": {"ok": 7777, "failed": 437, ...},
   "columns": ["attr", "system", "build", "status", "name"],
   "jobs": [["haskellPackages.Agda", "x86_64-linux", "347795412", "ok", "Agda-2.8.0.2"], ...]}
  ```

  Read on the same terms as master's (below); its page is small (about 350
  KB), and the jobset is evaluated when the branch changes, every few days.
  A run that can't read it keeps the last.

- [`data/staging-next.json.gz`](https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/staging-next.json.gz):
  the same for `staging-next`, where mass rebuilds (libraries, compilers,
  glibc) wait for their merge into master, about every two to three weeks.
  Its jobset is all of nixpkgs (about 217,000 jobs, a 150 MB page Hydra
  sends in under a minute), evaluated every day or two, so its
  evaluation is a day or two old, more between cycles (`evaluatedAt`,
  from its list of evaluations; `fetchedAt` is when it was read, `eval`
  and `revision` which one). Only the jobs that differ from master's digest
  are kept: another status or another version (its updates, and what
  builds or fails differently there), with `differentFrom`, the master
  evaluation compared with; `builds` and `counts` are still all of them.
  For a job that fails there by a dependency while it builds on master at
  the same version, `blockedBy` names that dependency (as in
  `builds.csv.gz`; its page read like master's, after master's within the
  run's pages, kept in `blocked-staging-next.json`), and `blocked` says how
  many are known and still to read: what staging-next breaks, by the
  dependency that breaks it.
  Plain `staging` isn't here: Hydra builds only a handful of its jobs.

The `data` branch is `main` plus one commit with the digest: each run replaces
it, so no history piles up.

## How it's kept up to date

The "Digest" workflow runs hourly. It asks Hydra which evaluation is the
newest, one small request, and reads that evaluation's full page (all of
nixpkgs, a big one that takes Hydra a few minutes to make) only when it can
bring something new:

- a new evaluation;
- builds of the current one still queued: every 6 hours, for their results;
- otherwise once a day, for builds Hydra restarted.

Hydra evaluates master every 8 hours or so, and its builds take a day or
more to finish, so the page is read about four times a day. Each job is read
from every table of builds on the page (newly failing, still failing,
aborted, newly succeeding, new, still succeeding, unfinished).

A page with far fewer builds than nixpkgs has (cut short, or changed by
Hydra) isn't published: nixkeeper then asks Hydra itself, as it does without
the digest.

**Which dependency failed.** Hydra's "Dependency failed" doesn't say which;
the build's own page does, in its build steps, as
[zh.fail](https://zh.fail/) reads it. Each run reads the pages of the
dependency-failed builds it doesn't know yet, one a second, at most 1,500
and 40 minutes a run (about 1,300 the first time, then only the new ones a
new evaluation brings: a build Hydra doesn't redo keeps its id), whether
or not there's a new evaluation. `data/blocked.json` keeps what each
build's page said. A step's derivation is named by the job that builds it:
the build Hydra says the failure came from, when that job builds the same
derivation (it may be another package that needed it), else a job of the
same platform building a derivation of that name.

**When it last built.** The digest learns a job's last success by seeing
it succeed and then fail, so a job already failing when it started
(2026-10-04), or failing from its first build, had none: 4,805 jobs then.
Each run asks Hydra about those it doesn't know yet
(`/job/nixpkgs/unstable/<job>/latest`, the job's latest successful build),
one a second, at most 1,500 a run within the same 40 minutes, whether or
not there's a new evaluation. The answer goes into the row, which later
digests carry on, so each job is asked once; one that never succeeded says
`never`, so readers needn't ask Hydra either, and is remembered in
`data/last-success.json`, asked again only when Hydra builds it again.

**Why it failed.** Each run reads the logs of the failed builds it hasn't
read yet: the build's derivation (`/build/<id>`, its JSON), then that
derivation's log (`/log/<derivation>`; Hydra serves logs whole, so only
the last 4 MB of a longer one is classified), one request a second, at most 600
builds a run within the same 40 minutes, whether or not there's a new
evaluation. About 4,700 failing on 2026-10-08 take several runs; after
that, only those a new evaluation brings (a build Hydra doesn't redo keeps
its id, and its log) and builds Hydra restarted (read again when they
finish again). `data/reasons.json` keeps what each log said, with the rules' version: a log whose excerpt newer rules say better is read once more (pytest's excerpts, 349 of them, on 2026-10-23; those `other` and a few more, about 1,400, for the rules of 2026-12-24): from the logs kept (below), all in one run, or from Hydra when it isn't there, after those never read. Each line is matched on its first 1,000 characters, and each log gets 30 seconds: one that takes longer is `other`, its excerpt saying so (on 2026-10-26 a log of one 4.2-million-character line held every run from 11:15 until the job's timeout). The rules come
from [nixpkgs-failure-dashboard](https://github.com/Sigmanificient/nixpkgs-failure-dashboard)'s
classifier (MIT), under nixkeeper's names, with a few more (C++, Rust,
linker, Haskell and unittest failures, `$HOME`); on a sample of 100 failed
builds (2026-10-08), 89 got a reason other than `other`. On 2026-12-24, 37% of
3,713 were `other`, most of them for a few new causes; with rules for those,
tried on the logs kept (below), 6% are.

**The logs themselves.** Each log read is also kept at
[build-logs.nixkeeper.com](https://build-logs.nixkeeper.com/), a folder per
package, at `<attr>/<finished>-<system>-<build>.log` (finished as
`2026-11-11T1556`): the whole log up to 16 MB, else its first 1 MB and last
4 MB. [`data/build-logs.json.gz`](https://raw.githubusercontent.com/nixkeeper/digest-builds/data/data/build-logs.json.gz)
lists them, with each one's reason and size. A failed build without one is
read from Hydra again, within the same 600 a run: one that couldn't be sent,
or that was failing before the archive started. `meta.json`'s `buildLogs`
says how many are kept and still to come.

The site is a Cloudflare Worker over an R2 bucket ([`worker/`](worker)). Only
a run with its token (the secret `BUILD_LOGS_TOKEN`) writes there; without
it, a run reads the logs as before and keeps none. The Worker is deployed by
hand when it changes:

```bash
nix run --inputs-from . nixpkgs#wrangler -- deploy --config worker/wrangler.jsonc
```

## Running it

```bash
nix run . -- data
```

brings the digest in `data/` up to date (it reads the page only when due,
as above). `nix flake check` runs the tests and lint, `nix fmt` formats.

The idea, reading Hydra's evaluation page instead of asking about each job,
comes from
[nixpkgs-failure-notify](https://github.com/Sigmanificient/nixpkgs-failure-notify).

## AI & automation disclosure

This digest's code and documentation are written with the assistance of an
AI (Claude, by Anthropic), with a person in the loop: nixkeeper's maintainer
decides what to build, and reviews and tests every change before it's
merged. The digest itself is automation: a scheduled workflow that reads
public sources and publishes what it finds. It never comments on, closes or
merges anything in nixpkgs.

## License

MIT
