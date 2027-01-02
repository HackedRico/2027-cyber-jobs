# 2027-cyber-jobs

A job board rendered by GitHub. `listings.json` holds every accepted role, the `README.md`
tables and `companies.md` are rebuilt from it, and GitHub Actions do all the writing on `main`.
The audience is cybersecurity students, so the intern and new-grad tables come first and a
change is judged by what a student sees. A wrong row on the board costs more than a missed one.

## Who you are helping

- **A student looking for a role**: run [find-jobs](.agents/skills/find-jobs/SKILL.md). It
  searches the open roles with `find_jobs.py`, and needs nothing below this list.
- **A contributor with a missed role or a wrong row**: CONTRIBUTING.md states what qualifies,
  and the Add Job and Report a Listing issue forms take it from there. Give them the form link
  to open.
- **A developer changing the board**: the rest of this file.

## Charter

A row belongs only if it is all three: a cybersecurity role (or any engineering role at a
`security_company: true` employer, or a cloud engineering or early-career solutions
architecture role at any employer), internship or new grad or 0 to 2 years, and in the US
or Remote (US). CONTRIBUTING.md states the rules for humans; `classify.evaluate_job` is the
executable version, and the two must agree. The title rules match words, so they propose a
row and a reader confirms it: `reader.py` gives Claude the posting and the role rules of
CONTRIBUTING.md, and a posting goes on the board only on an accept.

## Who writes what

Bots own these on `main`: `listings.json`, the README tables and stats block, `companies.md`,
and `.github/data/`. Change the board by changing its inputs (`companies.yml`,
`overrides.yml`, the scripts, or an approved issue), never by editing the outputs. The one
exception: a maintainer closes a bad Community row in `listings.json` from a Report a Listing
issue, since no rule and no reading re-judges it.

`overrides.yml` is the maintainer's verdict on one scraped posting: a list of `url`,
`verdict` (`accept` or `reject`) and `reason` entries, with no comments. A `reject` removes
the row on the next scrape and keeps its posting off the board. An `accept` posts a row the
reader rejected or was unsure of. It works with the reader off.

Three workflows share the `readme-updates` concurrency group and commit as
`github-actions[bot]`: the scrape with slots at 11:17 and 23:17 UTC, the link check at 09:43
UTC that marks 🔒, and add-listing when a maintainer applies the `approved` label. GitHub
starts each scheduled run 2 to 10 hours after its cron time, so read a run's start time from
the Actions tab, not from the cron line. Since the clock took over, the scrapes have started
between 17:00 and 18:30 UTC and between 23:30 and 00:30 UTC. The scrape has no cron line for that reason: `scrape-clock.yml`
ticks every half hour and `scrape_clock.py` dispatches the scrape once a slot has passed with
no run, so the slot times live in `scrape_clock.SLOTS`. `QUICK_SLOTS` holds six more a day for
a quick scrape (`scrape_jobs.py --quick`), which reads the boards that answer in a request or
two plus the first eight Workday tenants in `asking_order`. A quick run closes no row of a
board it left out, holds that employer's Simplify postings, leaves renamed and removed companies
to the next full run, and leaves the silent-board counts alone. The clock and the health check tell it apart by its `run-name`, "Quick Scrape", since a
quick success must not cover a failed full scrape. A run that `GITHUB_TOKEN` dispatched
raises no `workflow_run` event, so the clock also dispatches Pages and Scraper Health once
that scrape finishes. `health.yml` and `pages.yml` each carry a `clock` job that runs the same
tick, so the scrape does not hang on one schedule. Each writer runs
`check_outputs.py` before committing, and `health.yml` runs `health_check.py` after each one to
keep the "Scraper health" issue current. A branch a day old is
behind `main`. Rebase before opening a PR, and take `main` for any conflict in a bot-owned file.

## Module map

- `classify.py` is the taxonomy and the US location rules. Stdlib only, so
  `test_classification.py` runs on a bare interpreter and the scraper, the issue flow and the
  tests share one source of truth.
- `common.py` is URL normalisation and issue-body parsing, shared for the same reason: dedup
  only works when the scraper and the submission flow normalise identically.
- `scrape_jobs.py` owns one `scrape_<ats>` function per platform, persistence (`seen_jobs.json`
  is per-posting last-seen, `board_baseline.json` is per-board counts for the silent-board
  alarm, `described.json` is the day each Workday posting last gave its description), and
  `main()`, which stamps `twin` on later same-day twins (the number the board page tells them
  apart by), then runs purge, renormalise, reclassify, the stored-row re-evaluation,
  the location repair, the vanished-req retire, the orphan retire (a row whose company has no
  board for its source in `companies.yml`) and the unreachable retire (a board whose host has
  not answered for `UNREACHABLE_DAYS`, closed in batches under the mass-close limit, revived
  when the host answers) over existing rows before dedup and insert of new ones, and last
  stamps `last_checked` on open rows whose board has not answered for `VANISHED_DAYS`, the date
  the README and the board page show. `insert_new_listings` asks `reader.Readings` about each
  posting that would join the board, and `read_stored_listings` then reads up to
  `STORED_READS_PER_RUN` open rows that have no reading yet and drops the ones a reading
  rejects. `scrape_simplify` reads SimplifyJobs' two public lists. A Simplify posting carries
  no description, so it joins only for an employer none of its own boards answered for that run
  (`uncovered_simplify_jobs`), the passes that judge or read stored rows match only `own_jobs`,
  so `judge_job` never re-judges a Simplify row. A Simplify posting joins only on an accept:
  the reader reads its title, an override on its apply link decides it, and with the reader off
  none joins. A reading the employer's own board stored for the same req outranks it: anything
  but an accept there holds the Simplify copy. A Simplify row closes when the feed drops it or
  stays unreachable, and a feed file with no open rows fails the source.
- `reader.py` reads a posting with Claude and returns accept, reject or unsure with a one-line
  reason. `.github/data/readings.json` keeps each verdict by `posting_key`, so a posting is
  read once and a dry run or a test decides from stored data. A reject or an unsure posting
  stays off the board. A posting the reader could not answer joins on the title rules, so a key
  with no credit never stops the board, and its row is read on a later run; a Simplify posting
  waits instead. A posting whose detail fetch failed is deferred to the next run, except an
  internship on a host that refused the fetch, which joins when the reader accepts its title. A
  failure without a refusal can mean the req closed. A reading made without a description is
  stored with `by` as `title-reader` and is made again once the description loads.
  `health_check.py` raises each unsure posting outside Simplify that was read with its
  description, and a reader that answered nothing. The reader is on only when the scrape has
  `ANTHROPIC_API_KEY`; with the secret unset, or in a dry run, the title rules and
  `overrides.yml` decide alone, and no Simplify posting joins, so a dry run cannot show what
  Simplify adds. `test_reader.py` covers it with a fake reader, so no suite calls Claude.
- `check_links.py` is the daily link check. It visits the rows the scraper cannot retire,
  Community rows and rows with no req id in the URL, plus amazon.jobs rows, which answer a real
  404 and so close here sooner than the scraper's retire. A 404 or 410 closes the row on its
  second day. For a Community row, a 200 whose `<title>` reads as not found or is empty, or a
  redirect that drops the req id, closes it on its third day, and a Community row 120 days old
  ages out.
- `notify.py` turns the events file a scrape or add-listing run writes into a GitHub Release
  and one comment per matching alert issue, unlocking and relocking each thread.
  `test_notify.py` covers it.
- `compare_runs.py` diffs two dry-run logs; see "Verifying a scraper change".
- `rebuild_readme.py` regenerates the tables between the `TABLE_START <type>` markers.
- `validate_issue.py` and `process_approved.py` are the community path: issue form, one
  advisory verdict comment edited in place, `approved` label, row added, issue closed after
  the push lands. `test_community.py` covers them.
- `check_outputs.py` and `health_check.py` are stdlib-only guards on the bot's output and runs;
  `test_health.py` covers them. Against main's listings.json, `check_outputs.py` also fails a
  new scraped row whose stored role `is_rejected_title` rejects or whose stored location is not
  US, and a run that closes more than a quarter of the open rows. It does not re-run the rest
  of the charter (cyber under the company's flag, level, experience cap); `evaluate_job` in
  `scrape_jobs.insert_new_listings` judges that before a row is stored. Rerun the writer by
  hand with `allow_mass_close` once the cause is understood.
- `build_site.py` turns `site/` (plain HTML, CSS and JS, no build step), `listings.json` and the
  last scrape's date in `.github/data/health.json` into the untracked `_site/`: the Pages board,
  its trimmed data file, the Atom feeds, and `llms.txt`, which tells a student's AI assistant
  how to search that data file. `find_jobs.py` runs the same search over a clone's rows.
  `pages.yml` deploys it after each writer finishes, because a push made with `GITHUB_TOKEN`
  starts no Pages build, and every six hours, because a follow-on run can be lost to a runner
  outage before it starts. `test_site.py` covers both.
- `test_corpus.py` snapshots the title rules over `fixtures/title_corpus.tsv`, the titles of
  a full scrape plus every stored row, and holds each accepted title to invariants such as
  "a senior prefix rejects". `refresh_corpus.py` rebuilds that title list from a live scrape.
  `test_wiring.py` checks the wiring: CI runs each suite alone in a step that fails with it,
  testkit really pins the clock and cuts the network, actions pin a commit SHA, writers run
  `check_outputs.py` unswallowed in the step that commits, follow-on workflows have a
  schedule, the scrape is started by the clock alone, the issue form offers exactly the
  classifier's categories.

## Changing the classifier

Every keyword or location change lands with a case in `test_classification.py`, and the PR
names the example titles that flip. Rejects are cheap. An accept rule costs precision, so it
needs a real title the current rules miss and a reason no existing rule should catch it.
Every rule reaches existing scraped rows on the next scrape. Community rows keep the
maintainer's verdict and are never re-judged, so no input closes a bad one: the link check
closes it once its link dies or it turns 120 days old, or a maintainer closes it in
`listings.json` from a Report a Listing issue, the maintainer's exception to "Who writes what".
Each scraped row gets the title rules under its company's current `security_company` flag, and
a row whose posting is still in the feed also goes through the full `judge_job` pipeline, which
drops it or refreshes its type, category and 🇺🇸 flag. A missing description never drops a
row. A new category is added in `CATEGORY_RULES`, the issue template dropdown, the category
list in CONTRIBUTING.md and `rebuild_readme.CATEGORY_BLURBS` together; `test_wiring.py` and
`test_classification.py` check all four.

A moved verdict fails `test_corpus.py` until `--update` rewrites the snapshot. That diff is
the change's blast radius: the PR names the titles it moves, and a reviewer reads every
changed line. `test_corpus.py --base origin/main` lists the same moves without the
snapshot, over the corpus and the current stored rows. Refresh the corpus in its own commit,
never inside a rule change.

## Verifying a scraper change

1. `ruff check .github/scripts`, then every test script under `.github/scripts/`:
   `test_classification.py`, `test_corpus.py`, `test_scrapers.py`, `test_reader.py`,
   `test_community.py`, `test_health.py`, `test_notify.py`, `test_site.py` and
   `test_wiring.py`. All offline, and
   `tests.yml` runs the same set.
2. `scrape_jobs.py --dry-run --board <ats> --limit 3` while iterating on one parser.
3. A full `--dry-run` on `main` and on the branch, minutes apart, each redirected to a log,
   then `compare_runs.py before.log after.log`. A clean exit is the equivalence proof; the
   flipped rows it prints are the example titles the PR names.

Workday's front refuses most GitHub runners after the first few tenants, so `asking_order`
draws who goes first by days since each last answered times the rows it has had. A tenant that
does answer often refuses midway, and a posting that needs its description and has none stays
off the board. So `scrape_workday` asks for the description of a posting it has never read
before it searches again, reads page one of every term before any page two, and leaves the
postings `described.json` holds for last. A description request can be refused too: 6 of the 682
bot checks in the 20 scrapes from 2026-12-25 to 28 met one. None of the 6,682 in the 63 scrapes
before did, when descriptions came after every search. What a run read stays in
`described.json`, so the tenant's next visit starts with the rest. A `DEFERRED [read-before]` line
is a posting an earlier run read and turned down, and the summary does not count it. A
`DEFERRED [detail]` line is one still waiting to be read.

Workday tenants are most of the wall clock. The scrape step stops at 25 minutes (the job at
30), and a timed-out scrape fails the run and drops the whole scrape. Anything new that runs per
Workday job needs the full dry-run timing before merge.

Workday throttles on volume, and a throttled tenant refuses the production scrape as well as
your dry run. On 2026-11-16, after about eight full dry runs from one machine in a day and two
more running at once, eleven tenants answered HTTP 429 to every request, and two production
scrapes lost 8 and 6 boards. So:

- Iterate with `--board <ats> --limit N`, and keep the full dry-run pair for the final proof.
- Never run two full dry runs at once, and keep clear of the hours the production scrapes
  start in, 17:00 to 18:30 and 23:30 to 00:30 UTC as of November 2026. Check the Actions tab,
  since the slot times in `scrape_clock.SLOTS` are not when they run.
- A comparison with a `FAILED` board or an `HTTP 429` line in either log proves nothing.
  Rerun it once one request to that tenant answers 200.

## Adding or repairing a board

`companies.yml` carries no comments; the reason for a slug fix or drop goes in the commit
message. Two skills under `.agents/skills/` hold the procedures, and each ends on a `Checking
<board>... ok (N postings` line as its proof:

- [add-company](.agents/skills/add-company/SKILL.md) takes a careers URL to a verified entry.
- [triage-board](.agents/skills/triage-board/SKILL.md) takes a failed, regressed or silent
  board to a repaired or dropped entry. It holds what each ATS status code means.

## Reviewing a change

[review-change](.agents/skills/review-change/SKILL.md) is the review procedure: the gates,
the corpus diff, probes of every new accept path, the live dry run, and a ranked report of
reproduced findings. Use it for every code review here.

## Skills

A skill lives once, in `.agents/skills/<name>/SKILL.md`, the shared Agent Skills path that
Codex, Cursor and Gemini CLI read. `.claude/skills` and `.github/skills` link to that
directory for Claude Code and Copilot's agent, and `test_wiring.py` keeps them links. Add or
edit a skill under `.agents/skills/` only.

## Code and test style

Everything under `.github/scripts/` is plain Python 3.12 checked by the `ruff.toml` at the
root. Beyond what the linter enforces:

- A comment says why, never what. Most comments in this repo cite the title or board that
  broke and the issue number; match that.
- Public functions carry a short docstring; private helpers do not.
- `classify.py` and `common.py` import from the standard library only. New third-party
  dependencies belong in `scrape_jobs.py`, and `reader.py` holds the Anthropic SDK. Add them to `requirements.in`, then regenerate the
  hash-locked `requirements.txt` and `requirements-dev.txt` with the `uv pip compile` command
  at the top of each `.in` file. The workflows install with `--require-hashes`.
- Tests are plain scripts run with `python <file>`, no pytest. `test_classification.py` is
  data tables of `(input, expected)` rows looped through `check`; `test_scrapers.py` is
  `test_*` functions over mocked HTTP, each registered in the tuple at the bottom of the
  file. Add a row or a function in the same shape.
- Every test script imports `testkit.py` before the modules it tests. It pins the clock to
  the date the fixtures were written, refuses the network past loopback and clears the runner
  variables the writers read (`ALLOW_MASS_CLOSE`, `GITHUB_STEP_SUMMARY`, `GITHUB_OUTPUT`,
  `ANTHROPIC_API_KEY`), so
  a suite gives the same result on any day and machine. A test passes `today=` to cover a
  date rollover.
- Reshape a suite, an invariant or a review checklist when the code moves, and keep what
  makes them trustworthy: `test_classification.py` stays tables of real titles, every suite
  stays offline on the pinned clock, and the corpus diff stays the record of what a rule
  change moves.
- A scraper function returns `None` for a broken fetch and `[]` for an empty board. The
  health check relies on the difference.
- A board that refuses is skipped, not pressed. A bot check, or an HTTP 429 that outlasts the
  retries, puts the host in `scrape_jobs._refused_hosts`, and no request path asks it again
  that run. New request code checks `_host_skipped` first and calls `_mark_refused` on a
  refusal. Never retry a bot check, and never dress the scraper as a browser to pass one.
  A connect timeout puts the host in `_down_hosts`, which `_host_skipped` also skips, while
  its boards stay FAILED rather than refused. `_get_json_patiently` gives up on the first one
  from a host that has not answered this run, and `fetch_json` on its last retry, since one blip on a shared API host would drop every
  board behind it.

## Commits

Conventional Commits, lowercase, present tense, no trailing period, with scope `classify`,
`scraper`, `companies`, `skills`, `readme` or `ci`, as in `fix(classify): reject non-cyber
titles`. Every scraper or classifier PR states the example titles it flips. The bot commit
subjects are fixed strings the workflows own.
