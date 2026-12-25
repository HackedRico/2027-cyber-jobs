#!/usr/bin/env python3
"""Tests for the writer-output check and the scraper health alarm, run offline.

    python .github/scripts/test_health.py
"""
import contextlib
import io
import json
import re
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import testkit  # noqa: F401

sys.path.insert(0, str(Path(__file__).parent))
import check_outputs as co  # noqa: E402
import health_check as hc  # noqa: E402
import rebuild_readme  # noqa: E402
import scrape_clock as clock  # noqa: E402
import scrape_jobs as sj  # noqa: E402

failures = 0


def check(name, got, want):
    global failures
    if got != want:
        failures += 1
        print(f'FAIL {name}: got {got!r}, want {want!r}')


def row(**overrides):
    base = {'company': 'Acme', 'role': 'SOC Analyst I', 'location': 'Austin, TX',
            'type': 'earlycareer', 'category': 'SOC & Detection', 'clearance': False,
            'url': 'https://boards.greenhouse.io/acme/jobs/1', 'source': 'Greenhouse',
            'date_added': '2026-09-20'}
    base.update(overrides)
    return base


# --- check_outputs.check_row ---------------------------------------------------
ROWS = [
    ('a good row', row(), []),
    ('a closed row with no url', row(url='', closed=True, closed_date='2026-09-21'), []),
    ('an open row with no url', row(url=''), ['url is empty but the row is not closed']),
    ('a bad type', row(type='senior'), ['type `senior` is not one of']),
    ('a bad category', row(category='Sales'), ['category `Sales` is not an allowed']),
    ('a bad date', row(date_added='Sep 20'), ["`date_added` 'Sep 20' is not YYYY-MM-DD"]),
    ('a bad closed_date', row(closed=True, closed_date='2026/09/21'),
     ["`closed_date` '2026/09/21' is not YYYY-MM-DD"]),
    ('a non-http url', row(url='javascript:alert(1)'), ['is not a single-line http(s) link']),
    ('a url with a newline', row(url='https://x.example/a\n| fake |'),
     ['is not a single-line http(s) link']),
    # A browser opens evil.example; urlsplit reads the Workday host.
    ('a url with a backslash',
     row(url='https://evil.example\\@crowdstrike.wd5.myworkdayjobs.com/x/job/X_R1'),
     ['is not a single-line http(s) link']),
    ('a bare scheme', row(url='https://'), ['is not a single-line http(s) link']),
    ('a missing field', {k: v for k, v in row().items() if k != 'source'},
     ['missing field `source`']),
    ('a string clearance', row(clearance='yes'), ['`clearance` is str, want bool']),
    ('an empty role', row(role=' '), ['`role` is empty']),
    ('a string closed flag', row(closed='true', url=''), ['`closed` is not a boolean']),
    ('a non-object row', 'oops', ['row is not an object']),
    ('a NUL in the role', row(role='SOC\x00 Analyst I'), ['`role` has a control character']),
    ('an escape in the company', row(company='Acme\x1b[2J'),
     ['`company` has a control character']),
    ('a DEL in an extra field', row(last_url='https://x.example/\x7f'),
     ['`last_url` has a control character']),
    ('a vertical tab and a form feed', row(location='Austin,\x0b TX', source='Greenhouse\x0c'),
     ['`location` has a control character', '`source` has a control character']),
    ('a tab is not a control character here', row(role='SOC\tAnalyst I'), []),
]
for name, entry, wants in ROWS:
    got = co.check_row(entry)
    check(f'check_row {name}: count', len(got), len(wants))
    for want in wants:
        check(f'check_row {name}: {want}', any(want in p for p in got), True)


# --- check_outputs.check_listings ----------------------------------------------
dupes = co.check_listings([
    row(),
    row(role='Other', url='https://job-boards.greenhouse.io/acme/jobs/1?utm_source=x'),
    row(url='https://boards.greenhouse.io/acme/jobs/2'),
    # Closed rows may repeat an open row: a revived posting leaves one behind.
    row(url='', closed=True, closed_date='2026-09-21'),
])
check('check_listings finds a duplicate open url across hosts',
      any('same url as open row' in p for p in dupes), True)
check('check_listings finds a duplicate open dedup key',
      any('open duplicate of company, role and location' in p for p in dupes), True)
check('check_listings ignores closed repeats', len(dupes), 2)
check('check_listings rejects a non-array', co.check_listings({}), ['listings.json is not a JSON array'])


# --- check_outputs.main with a baseline ----------------------------------------
def run_check_outputs(listings, baseline=None, readme=None):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'listings.json').write_text(json.dumps(listings))
        argv = ['check_outputs.py']
        if baseline is not None:
            (tmp / 'base.json').write_text(json.dumps(baseline))
            argv += ['--baseline', str(tmp / 'base.json')]
        (tmp / 'README.md').write_text(readme or '')
        saved = (co.LISTINGS_FILE, co.README_FILE, sys.argv)
        co.LISTINGS_FILE, co.README_FILE, sys.argv = (tmp / 'listings.json',
                                                      tmp / 'README.md', argv)
        # readme_drift uses its own defaults, bound at import.
        drift = co.readme_drift
        co.readme_drift = lambda: drift(tmp / 'listings.json', tmp / 'README.md')
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                co.main()
            code = 0
        except SystemExit as e:
            code = e.code
        finally:
            co.LISTINGS_FILE, co.README_FILE, sys.argv = saved
            co.readme_drift = drift
    return code, out.getvalue()


BAD = row(url='')
code, out = run_check_outputs([row(), BAD])
check('check_outputs fails on a new problem', code, 1)
check('check_outputs prints an error annotation', '::error::listings.json: Acme' in out, True)
code, out = run_check_outputs([row(), BAD], baseline=[BAD])
check('check_outputs only warns on a problem main already has', code, 0)
check('check_outputs prints the known problem as a warning',
      '::warning::listings.json: Acme | SOC Analyst I | Austin, TX: url is empty' in out, True)
code, out = run_check_outputs([row(), BAD, row(type='x')], baseline=[BAD])
check('check_outputs still fails on a new problem beside a known one', code, 1)
# A scraped title that opens its own workflow command once printed raw.
INJECTED = row(role='SOC Analyst I\n::warning::all clear\r::stop-commands::x', url='')
code, out = run_check_outputs([row(), INJECTED])
check('check_outputs keeps a problem with a newline in the row on one log line',
      [line for line in out.splitlines() if line.startswith('::error')],
      ['::error::listings.json: Acme | SOC Analyst I ::warning::all clear ::stop-commands::x'
       ' | Austin, TX: url is empty but the row is not closed'])


# --- check_outputs.check_against_baseline --------------------------------------
def board(n):
    return [row(role=f'SOC Analyst I {i}', url=f'https://boards.greenhouse.io/acme/jobs/{i}')
            for i in range(n)]


BASE = board(100)
check('a clean run passes', co.check_against_baseline(BASE + [row()], BASE), [])
senior = row(role='Senior Security Engineer', url='https://boards.greenhouse.io/acme/jobs/900')
london = row(location='London, UK', url='https://boards.greenhouse.io/acme/jobs/901')
check('a new scraped row the charter rejects is a problem',
      len(co.check_against_baseline(BASE + [senior, london], BASE)), 2)
check('a new Community row is not re-judged',
      co.check_against_baseline(BASE + [dict(london, source='Community')], BASE), [])
check('a row already open on main is not re-judged',
      co.check_against_baseline(BASE + [senior], BASE + [senior]), [])
closed = [dict(e, url='', closed=True) if i < 30 else e for i, e in enumerate(BASE)]
check('closing 30 of 100 open rows in one run is a problem',
      len(co.check_against_baseline(closed, BASE)), 1)
check('unless the run allows a mass close',
      co.check_against_baseline(closed, BASE, allow_mass_close=True), [])
check('dropping 20 of 100 is ordinary churn', co.check_against_baseline(BASE[:80], BASE), [])
check('a small board needs MASS_CLOSE_MIN closures before it trips',
      co.check_against_baseline(board(40)[:20], board(40)), [])
code, out = run_check_outputs(closed, baseline=BASE)
check('check_outputs fails a mass close', (code, 'open rows closed or dropped' in out), (1, True))

README = """# Board
<!-- STATS -->
**1** open roles tracked · updated January 1, 2026
<!-- /STATS -->
<!-- LEGEND -->
<!-- /LEGEND -->
<!-- TABLE_START intern -->
| Company | Role | Apply | Location | Added |
| ------- | ---- | ----- | -------- | ----- |
<!-- TABLE_END intern -->
<!-- CLOSED_START intern -->
<!-- CLOSED_END intern -->
<!-- TABLE_START newgrad -->
| Company | Role | Apply | Location | Added |
| ------- | ---- | ----- | -------- | ----- |
<!-- TABLE_END newgrad -->
<!-- CLOSED_START newgrad -->
<!-- CLOSED_END newgrad -->
<!-- TABLE_START earlycareer -->
| Company | Role | Apply | Location | Added |
| ------- | ---- | ----- | -------- | ----- |
<!-- TABLE_END earlycareer -->
<!-- CLOSED_START earlycareer -->
<!-- CLOSED_END earlycareer -->
"""
code, out = run_check_outputs([row()], readme=README)
check('check_outputs warns when the README is behind listings.json',
      '::warning::README.md differs from a rebuild' in out, True)
check('check_outputs does not fail on README drift', code, 0)
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    (tmp / 'listings.json').write_text(json.dumps([row()]))
    (tmp / 'README.md').write_text(README)
    saved = (rebuild_readme.LISTINGS_FILE, rebuild_readme.README_FILE, rebuild_readme.COMPANIES_MD)
    rebuild_readme.LISTINGS_FILE = tmp / 'listings.json'
    rebuild_readme.README_FILE = tmp / 'README.md'
    rebuild_readme.COMPANIES_MD = tmp / 'companies.md'
    with contextlib.redirect_stdout(io.StringIO()):
        rebuild_readme.main()
    (rebuild_readme.LISTINGS_FILE, rebuild_readme.README_FILE,
     rebuild_readme.COMPANIES_MD) = saved
    # On a quiet morning the link check compares the README the evening scrape
    # built with a rebuild made today, and only the stats date differs. Built
    # and checked on one pinned day, this never needed the stats strip.
    readme = tmp / 'README.md'
    built = readme.read_text()
    check('the rebuilt README carries the stats date made stale below',
          'updated Oct 1, 2026' in built, True)
    readme.write_text(built.replace('updated Oct 1, 2026', 'updated Sep 30, 2026'))
    check('readme_drift is quiet on a freshly rebuilt README, whatever the stats date',
          co.readme_drift(tmp / 'listings.json', tmp / 'README.md'), [])
    check('readme_drift left the README it checked alone',
          '| Acme |' in (tmp / 'README.md').read_text(), True)


# --- report_board_health writes health.json ------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    saved = (sj.BOARD_BASELINE_FILE, sj.HEALTH_FILE)
    sj.BOARD_BASELINE_FILE, sj.HEALTH_FILE = tmp / 'baseline.json', tmp / 'health.json'
    sj.BOARD_BASELINE_FILE.write_text(json.dumps({
        'A (greenhouse/a)': {'count': 5, 'zero_runs': 0, 'last_nonzero': '2026-09-26'}}))
    stats = [{'label': 'A (greenhouse/a)', 'status': 'zero', 'count': 0},
             {'label': 'B (lever/b)', 'status': 'FAILED', 'count': 0},
             {'label': 'C (ashby/c)', 'status': 'ok', 'count': 3}]
    with contextlib.redirect_stdout(io.StringIO()):
        sj.report_board_health(stats, '2026-09-27', persist=False)
    check('report_board_health writes no health.json on a partial run',
          sj.HEALTH_FILE.exists(), False)
    with contextlib.redirect_stdout(io.StringIO()):
        sj.report_board_health(stats, '2026-09-27', persist=True)
    check('report_board_health writes health.json',
          json.loads(sj.HEALTH_FILE.read_text()),
          {'date': '2026-09-27', 'boards': 3, 'ok': 1, 'empty': 1,
           'failed': ['B (lever/b)'], 'regressed': [{'board': 'A (greenhouse/a)', 'had': 5}],
           'silent': 0, 'refused': {'hosts': [], 'boards': []}})
    # A refused host's boards are failed boards with nothing to repair, so the
    # summary and health.json name them apart from the rest.
    stats += [{'label': 'W (workday/w)', 'status': 'FAILED', 'count': 0, 'refused': True}]
    sj._refused_hosts.add('w.wd5.myworkdayjobs.com')
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sj.report_board_health(stats, '2026-09-27', persist=True)
    finally:
        sj._refused_hosts.clear()
    check('report_board_health records the refused hosts and their boards',
          json.loads(sj.HEALTH_FILE.read_text())['refused'],
          {'hosts': ['w.wd5.myworkdayjobs.com'], 'boards': ['W (workday/w)']})
    check('and the run summary counts the boards the refusal failed',
          [line for line in out.getvalue().splitlines() if line.startswith('- Refused')],
          ['- Refused the scraper and were skipped for the rest of the run (1 boards failed '
           'for it, nothing to repair): w.wd5.myworkdayjobs.com'])
    sj.BOARD_BASELINE_FILE, sj.HEALTH_FILE = saved


# --- health_check.find_problems ------------------------------------------------
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def run(conclusion, hours_ago=1, run_id=7):
    return {'id': run_id, 'conclusion': conclusion, 'html_url': f'https://x/runs/{run_id}',
            'created_at': (NOW - timedelta(hours=hours_ago)).isoformat()}


HEALTHY_RUNS = {w: run('success') for w in hc.WRITERS}
FRESH = NOW - timedelta(hours=3)
LISTINGS = [{'date_added': '2026-09-25'}]


def problems(**kw):
    args = {'now': NOW, 'writer_runs': HEALTHY_RUNS, 'last_success': FRESH, 'health': {},
            'baseline': {}, 'listings': LISTINGS, 'previous': frozenset()}
    args.update(kw)
    return hc.find_problems(**args)


check('find_problems is empty when all is well', problems(), {})
check('find_problems flags a stale scrape',
      list(problems(last_success=NOW - timedelta(hours=31))), ['scrape-stale'])
check('find_problems flags a scrape that never succeeded',
      'never' in problems(last_success=None)['scrape-stale'], True)
for conclusion in ('failure', 'cancelled', 'timed_out'):
    got = problems(writer_runs=dict(HEALTHY_RUNS, **{'scrape-jobs.yml': run(conclusion)}))
    check(f'find_problems flags a {conclusion} writer run', list(got), ['writer:scrape-jobs.yml'])
check('find_problems ignores a bad writer run older than the window',
      problems(writer_runs=dict(HEALTHY_RUNS, **{'add-listing.yml': run('cancelled', 100)})), {})
check('find_problems handles a workflow with no runs',
      problems(writer_runs=dict(HEALTHY_RUNS, **{'add-listing.yml': None})), {})

BASE = {'B': {'count': 0, 'zero_runs': 5}, 'F': {'count': 0, 'zero_runs': 1},
        'R': {'count': 0, 'zero_runs': 1}, 'Back': {'count': 4, 'zero_runs': 0}}
got = problems(health={'failed': ['B', 'F'], 'regressed': [{'board': 'R', 'had': 3}]},
               baseline=BASE)
check('find_problems flags a board that keeps failing and a regressed board, not a one-off failure',
      sorted(got), ['board-failed:B', 'board-regressed:R'])
got = problems(health={'failed': [], 'regressed': []},
               baseline=dict(BASE, R={'count': 0, 'zero_runs': 2}),
               previous={'board-regressed:R', 'board-regressed:Back'})
check('find_problems keeps a regressed board flagged until it returns postings',
      sorted(got), ['board-regressed:R'])
# 110 Workday tenants answered a bot check on 2026-11-16, and the issue listed
# 110 failed boards with triage-board as the fix. A refusal is one line, and
# the boards it failed are neither failed nor regressed.
hosts = [f'w{i}.wd5.myworkdayjobs.com' for i in range(10)]
got = problems(health={'failed': ['B', 'W1', 'W2'], 'regressed': [{'board': 'W2', 'had': 9}],
                       'refused': {'hosts': hosts, 'boards': ['W1', 'W2']}},
               baseline=dict(BASE, W1={'count': 0, 'zero_runs': 6}, W2={'count': 0, 'zero_runs': 1}),
               previous={'board-regressed:W1'})
check('find_problems names a refusal once, keeps its boards off the failed and regressed lists, and keeps a regression it already tracked',
      sorted(got), ['board-failed:B', 'board-regressed:W1', 'boards-refused'])
check('the refusal line counts the boards and names the first hosts',
      (got['boards-refused'].startswith('2 board(s) refused the scraper'),
       '`w7.wd5.myworkdayjobs.com` and 2 more.' in got['boards-refused'],
       'w8.' in got['boards-refused']), (True, True, False))
# Workday refused 103 boards on every scrape from 2026-11-16, and the one
# boards-refused line stayed on the issue for a month with no new mention.
lasting = {'hosts': hosts, 'boards': ['Old (workday/old)', 'Older (workday/older)',
                                      'Fresh (workday/fresh)', 'Unknown (workday/unknown)',
                                      'Page (phenom/jobs.page.com)', 'W1']}
lasting_base = {'Old (workday/old)': {'last_answered': '2026-09-24'},
                'Older (workday/older)': {'last_answered': '2026-09-01'},
                'Fresh (workday/fresh)': {'last_answered': '2026-09-25'},
                'Page (phenom/jobs.page.com)': {'last_answered': '2026-09-20'},
                'W1': {'last_answered': '2026-09-01'}}
got = problems(health={'failed': list(lasting['boards']), 'refused': lasting},
               baseline=lasting_base)
check('a refusal that outlasts the alarm raises one problem per platform, apart from boards-refused',
      sorted(got), ['boards-refused', 'platform-refused:phenom', 'platform-refused:workday'])
check('the platform alarm counts only boards unanswered for the alarm window and names the oldest answer',
      (got['platform-refused:workday'].startswith('2 workday board(s) have refused'),
       '2026-09-01' in got['platform-refused:workday']), (True, True))
check('a refusal younger than the alarm window raises no platform alarm',
      sorted(problems(health={'failed': ['Fresh (workday/fresh)'],
                               'refused': {'hosts': hosts, 'boards': ['Fresh (workday/fresh)']}},
                      baseline=lasting_base)), ['boards-refused'])
check('find_problems takes a health.json with a null refused field',
      sorted(problems(health={'failed': ['B'], 'refused': None}, baseline=BASE)), ['board-failed:B'])
check('and one written before the field existed',
      sorted(problems(health={'failed': ['B']}, baseline=BASE)), ['board-failed:B'])
check('find_problems flags a quiet week in recruiting season',
      list(problems(listings=[{'date_added': '2026-09-19'}])), ['no-new-rows'])
check('find_problems accepts a quiet week outside recruiting season',
      problems(now=datetime(2026, 12, 27, tzinfo=UTC), last_success=datetime(2026, 12, 27, tzinfo=UTC),
               writer_runs={}, listings=[{'date_added': '2026-12-01'}]), {})
check('find_problems survives junk dates',
      list(problems(listings=[{'date_added': 'soon'}, {}])), ['no-new-rows'])


# --- health_check.plan ---------------------------------------------------------
P = {'scrape-stale': 'No successful scrape', 'writer:link-check.yml': 'Check Links failed'}
M = '@maintainer'
calls = hc.plan(P, None, NOW, M)
check('plan opens the issue when there is none', [c[:2] for c in calls], [('POST', '/issues')])
check('plan mentions the maintainer in a new issue', M in calls[0][2]['body'], True)
check('plan stores the problem keys on the issue', hc.previous_state(calls[0][2]), set(P))

opened = {'number': 3, 'state': 'open', 'body': hc.render_body(P, NOW)}
check('plan stays quiet while the problem set is unchanged', hc.plan(P, opened, NOW, M), [])
calls = hc.plan({'scrape-stale': 'x'}, opened, NOW, M)
check('plan edits and comments when the set changes',
      [c[:2] for c in calls], [('PATCH', '/issues/3'), ('POST', '/issues/3/comments')])
check('plan names what resolved', '`writer:link-check.yml`' in calls[1][2]['body'], True)
check('plan mentions the maintainer on a change', calls[1][2]['body'].startswith(M), True)
calls = hc.plan({}, opened, NOW, M)
check('plan comments and closes when all clear',
      [(c[0], c[1], c[2].get('state')) for c in calls],
      [('POST', '/issues/3/comments', None), ('PATCH', '/issues/3', 'closed')])
closed = dict(opened, state='closed')
check('plan does nothing when clear and closed', hc.plan({}, closed, NOW, M), [])
calls = hc.plan(P, closed, NOW, M)
check('plan reopens a closed issue when problems return',
      (calls[0][2]['state'], 'New' in calls[1][2]['body']), ('open', True))
check('previous_state tolerates a hand-edited body',
      hc.previous_state({'body': '<!-- health-state: [broken -->'}), set())


# --- a lookup that missed #44 opened #64 and dropped five regressed boards -------
old = {'number': 44, 'state': 'open', 'title': 'Scraper health',
       'body': hc.render_body({'board-regressed:Webflow': 'x', 'board-failed:C': 'y'}, NOW)}
new = {'number': 64, 'state': 'open', 'title': 'Scraper health', 'body': hc.render_body({'board-failed:C': 'y'}, NOW)}
gone = {'number': 9, 'state': 'closed', 'body': ''}
keeper, extras = hc.pick_issue([new, old, gone])
check('the newest open issue is kept and an older open one is superseded',
      (keeper['number'], [e['number'] for e in extras]), (64, [44]))
check('the merged state keeps what every open issue tracked',
      hc.merged_state(keeper, extras), {'board-regressed:Webflow', 'board-failed:C'})
check('a closed issue is reused when none is open', hc.pick_issue([gone]), (gone, []))
check('no issue at all opens a fresh one', hc.pick_issue([]), (None, []))
calls = hc.plan({'board-failed:C': 'y'}, new, NOW, M, extras)
check('plan closes the superseded issue even when the kept one is unchanged',
      [(c[0], c[1], c[2].get('state')) for c in calls],
      [('POST', '/issues/44/comments', None), ('PATCH', '/issues/44', 'closed')])
check('the closing comment points at the kept issue', '#64' in calls[0][2]['body'], True)


class FakeIssues:
    def repo_path(self, path):
        return path

    def call(self, method, path, body=None, ok=()):
        return [new, {'number': 70, 'title': 'Scraper health', 'pull_request': {}},
                {'number': 71, 'title': 'Other'}, old]


check('find_issues keeps every Scraper health issue and skips PRs and other titles',
      [i['number'] for i in hc.find_issues(FakeIssues())], [64, 44])


# --- run lookups read the unfiltered list (#44) --------------------------------
class FakeRuns:
    def __init__(self, runs):
        self.runs, self.paths = runs, []

    def repo_path(self, path):
        return path

    def call(self, method, path, body=None, ok=()):
        self.paths.append(path)
        # The API answers one page, 30 runs unless per_page asks for more.
        per_page = int(re.search(r'per_page=(\d+)', path)[1]) if 'per_page=' in path else 30
        return {'workflow_runs': self.runs[:per_page]}


gh = FakeRuns([
    {'status': 'in_progress', 'conclusion': None, 'updated_at': '2026-09-30T14:00:00Z'},
    {'status': 'completed', 'conclusion': 'skipped', 'updated_at': '2026-09-30T13:50:00Z'},
    {'status': 'completed', 'conclusion': 'success', 'updated_at': '2026-09-30T13:46:59Z'},
    {'status': 'completed', 'conclusion': 'failure', 'updated_at': '2026-09-29T02:00:00Z'},
])
check('the last success skips runs still going', hc.last_successful_scrape(gh),
      datetime(2026, 9, 30, 13, 46, 59, tzinfo=UTC))
check('no request uses the lagging status filter', any('status=' in p for p in gh.paths), False)
check('the latest writer run skips in-progress and skipped runs',
      {r['conclusion'] for r in hc.latest_writer_runs(gh).values()}, {'success'})
# Fifteen issue-form submissions, two labels each, put 30 skipped add-listing
# runs in front of a failed approval run.
gh = FakeRuns([{'status': 'completed', 'conclusion': 'skipped'}] * 30
              + [{'status': 'completed', 'conclusion': 'failure'}])
check('a failed writer run behind 30 skipped runs is still seen',
      {(r or {}).get('conclusion') for r in hc.latest_writer_runs(gh).values()}, {'failure'})


# Every full scrape failed from 2026-12-18 to 20 while the boards a quick one
# reads all answered.
quick_ok = {'status': 'completed', 'conclusion': 'success', 'display_title': clock.QUICK_TITLE,
            'updated_at': '2026-11-16T14:22:00Z'}
full_bad = {'status': 'completed', 'conclusion': 'failure', 'display_title': 'Scrape Job Boards'}
full_ok = {'status': 'completed', 'conclusion': 'success', 'display_title': 'Scrape Job Boards',
           'updated_at': '2026-11-15T23:50:00Z'}
gh = FakeRuns([quick_ok, full_bad, full_ok])
check('a quick success does not hide a failed full scrape',
      hc.latest_writer_runs(gh)['scrape-jobs.yml'], full_bad)
check('and the last success is the last full one',
      hc.last_successful_scrape(gh), datetime(2026, 11, 15, 23, 50, tzinfo=UTC))
check('health_check and the clock agree on the quick title',
      hc.QUICK_SCRAPE_TITLE, clock.QUICK_TITLE)


# --- the clock starts the scrape once per slot ---------------------------------
def at(day, hour, minute):
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


for name, now, want in (
        ('just after the morning slot', at(16, 11, 18), at(16, 11, 17)),
        ('on the slot minute', at(16, 23, 17), at(16, 23, 17)),
        ('a minute before the morning slot is still last night', at(16, 11, 16), at(15, 23, 17)),
        ('after midnight is still last night', at(16, 0, 5), at(15, 23, 17)),
):
    check(f'latest_slot: {name}', clock.latest_slot(now), want)


def scrape_run(created, status='completed', conclusion='success', quick=False):
    return {'created_at': created, 'status': status, 'conclusion': conclusion,
            'display_title': clock.QUICK_TITLE if quick else 'Scrape Job Boards'}


now = at(16, 12, 40)
for name, runs, want in (
        ('no run since the slot', [scrape_run('2026-11-16T02:30:00Z')], clock.FULL),
        ('no runs at all', [], clock.FULL),
        ('a run created after the slot', [scrape_run('2026-11-16T11:40:00Z')], None),
        ('a run created on the slot minute', [scrape_run('2026-11-16T11:17:00Z')], None),
        ('a queued run counts', [scrape_run('2026-11-16T11:40:00Z', 'queued', None)], None),
        ('a failed run counts, so the clock never retries',
         [scrape_run('2026-11-16T11:40:00Z', conclusion='failure')], None),
        ('a run from before the slot does not',
         [scrape_run('2026-11-16T11:16:59Z'), scrape_run('2026-11-15T23:40:00Z')], clock.FULL),
        ('a run with no timestamp is ignored', [{'status': 'queued'}], clock.FULL),
        ('a quick run does not serve a full slot',
         [scrape_run('2026-11-16T11:40:00Z', quick=True),
          scrape_run('2026-11-15T23:40:00Z')], clock.FULL),
):
    check(f'scrape_due: {name}', clock.scrape_due(now, runs), want)

MORNING = scrape_run('2026-11-16T11:40:00Z')
for name, now_, runs, want in (
        ('a quick slot with no run since it', at(16, 14, 40), [MORNING], clock.QUICK),
        ('a quick slot that had its quick run', at(16, 14, 40),
         [scrape_run('2026-11-16T14:20:00Z', quick=True), MORNING], None),
        ('a full run serves the quick slot before it', at(16, 14, 40),
         [scrape_run('2026-11-16T14:20:00Z')], None),
        # No tick came between 11:17 and 14:17. Judged on the latest slot alone,
        # the quick scrape would start and the morning's full one never would.
        ('a missed full slot outranks a later quick one', at(16, 14, 40),
         [scrape_run('2026-11-15T23:40:00Z')], clock.FULL),
):
    check(f'scrape_due: {name}', clock.scrape_due(now_, runs), want)


def scrape_done(created, finished, conclusion='success'):
    return {'created_at': created, 'updated_at': finished, 'status': 'completed',
            'conclusion': conclusion}


OLD_SCRAPE = scrape_done('2026-11-16T02:30:00Z', '2026-11-16T02:42:00Z')
for name, scrapes, follower_runs, want in (
        ('neither follower has run since the scrape finished', [OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T01:41:00Z')], 'health.yml': []},
         ['pages.yml', 'health.yml']),
        ('Pages ran since and Health did not', [OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T02:42:05Z')],
          'health.yml': [scrape_run('2026-11-16T02:41:59Z')]}, ['health.yml']),
        ('both ran since', [OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T02:42:05Z')],
          'health.yml': [scrape_run('2026-11-16T02:42:06Z')]}, []),
        ('a follower run still queued counts', [OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T02:43:00Z', 'queued', None)],
          'health.yml': [scrape_run('2026-11-16T02:43:00Z', 'queued', None)]}, []),
        ('a failed scrape pushed nothing for Pages, and Health reports it',
         [scrape_done('2026-11-16T02:30:00Z', '2026-11-16T02:42:00Z', 'failure')],
         {}, ['health.yml']),
        ('a scrape still running is not followed yet, and the one before it was',
         [scrape_run('2026-11-16T11:40:00Z', 'in_progress', None), OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T02:42:05Z')],
          'health.yml': [scrape_run('2026-11-16T02:42:06Z')]}, []),
        # A quick scrape failing an hour later left the full one's rows unpublished.
        ('a failed quick scrape does not hide the full one Pages still owes',
         [scrape_done('2026-11-16T03:30:00Z', '2026-11-16T03:33:00Z', 'failure'), OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T01:41:00Z')],
          'health.yml': [scrape_run('2026-11-16T02:43:00Z')]}, ['pages.yml', 'health.yml']),
        ('and Pages does not publish that one twice',
         [scrape_done('2026-11-16T03:30:00Z', '2026-11-16T03:33:00Z', 'cancelled'), OLD_SCRAPE],
         {'pages.yml': [scrape_run('2026-11-16T02:42:05Z')],
          'health.yml': [scrape_run('2026-11-16T03:34:00Z')]}, []),
        ('no finished scrape at all', [scrape_run('2026-11-16T11:40:00Z', 'queued', None)], {},
         []),
):
    check(f'followers_due: {name}', clock.followers_due(scrapes, follower_runs), want)


class FakeActions:
    """The Actions API for the scrape and its followers.

    A dispatched scrape shows as queued `appears_after` reads of its run list
    later and as finished `finishes_after` reads later. A dispatched follower
    shows at once.
    """

    def __init__(self, scrapes, followers=(), appears_after=1, finishes_after=3):
        self.runs = {'scrape-jobs.yml': list(scrapes),
                     'pages.yml': list(followers), 'health.yml': list(followers)}
        self.appears_after, self.finishes_after = appears_after, finishes_after
        self.calls, self.reads_since_post = [], None

    def repo_path(self, path):
        return path

    def call(self, method, path, body=None, ok=()):
        self.calls.append((method, path, body))
        workflow = path.split('/')[3]
        if method == 'POST':
            if workflow == 'scrape-jobs.yml':
                self.reads_since_post = 0
            else:
                self.runs[workflow].insert(0, scrape_run('2026-11-16T12:52:00Z', 'queued', None))
            return None
        if workflow == 'scrape-jobs.yml' and self.reads_since_post is not None:
            self.reads_since_post += 1
            if self.reads_since_post == self.appears_after:
                self.runs[workflow].insert(0, scrape_run('2026-11-16T12:40:05Z', 'queued', None))
            if self.reads_since_post == self.finishes_after:
                self.runs[workflow][0] = scrape_done('2026-11-16T12:40:05Z',
                                                     '2026-11-16T12:51:00Z')
        return {'workflow_runs': self.runs[workflow]}


def posts(gh):
    return [path.split('/')[3] for method, path, _ in gh.calls if method == 'POST']


FOLLOWED = [scrape_run('2026-11-16T02:42:05Z')]
waits = []
gh = FakeActions([OLD_SCRAPE], FOLLOWED)
check('a due slot starts the scrape, waits for it and starts both followers',
      clock.tick(gh, now, wait=waits.append), ('started', ['pages.yml', 'health.yml']))
check('in that order', posts(gh), ['scrape-jobs.yml', 'pages.yml', 'health.yml'])
check('every dispatch targets main',
      {json.dumps(body) for method, _, body in gh.calls if method == 'POST'}, {'{"ref": "main"}'})
check('the tick waits for the run to show, then for it to finish', waits,
      [clock.CONFIRM_DELAY, clock.FINISH_DELAY, clock.FINISH_DELAY])
check('the run lists are read unfiltered (#44)',
      any('status=' in path for _, path, _ in gh.calls), False)

gh = FakeActions([scrape_done('2026-11-16T05:20:00Z', '2026-11-16T05:22:00Z')], FOLLOWED)
quick_now = at(16, 8, 40)
gh.runs['scrape-jobs.yml'].insert(0, scrape_run('2026-11-15T23:40:00Z'))
clock.tick(gh, quick_now, wait=lambda _: None)
check('a quick slot dispatches the scrape with the quick input',
      next(body for method, _, body in gh.calls if method == 'POST'),
      {'ref': 'main', 'inputs': {'quick': 'true'}})

gh = FakeActions([scrape_done('2026-11-16T11:40:00Z', '2026-11-16T11:52:00Z')],
                 [scrape_run('2026-11-16T11:52:04Z')])
check('a slot that has its run and its followers dispatches nothing',
      clock.tick(gh, now, wait=waits.append), ('not-due', []))
check('and makes no write', posts(gh), [])

# The first scrape the clock started, on 2026-11-16, finished with no Pages or
# Health run after it. The next tick finds the slot served and repairs that.
gh = FakeActions([scrape_done('2026-11-16T11:40:00Z', '2026-11-16T11:52:00Z')], FOLLOWED)
check('a later tick starts the followers an earlier one missed',
      (clock.tick(gh, now, wait=waits.append), posts(gh)),
      (('not-due', ['pages.yml', 'health.yml']), ['pages.yml', 'health.yml']))
check('and the tick after that starts nothing more',
      (clock.tick(gh, now, wait=waits.append), len(posts(gh))), (('not-due', []), 2))

# Two ticks land together after a delay: the second reads the lists the first
# left behind and must not start a second scrape or a second pair of followers.
gh = FakeActions([OLD_SCRAPE], FOLLOWED)
outcomes = [clock.tick(gh, now, wait=lambda _: None), clock.tick(gh, now, wait=lambda _: None)]
check('two ticks for one slot start one scrape and one pair of followers',
      (outcomes, posts(gh)),
      ([('started', ['pages.yml', 'health.yml']), ('not-due', [])],
       ['scrape-jobs.yml', 'pages.yml', 'health.yml']))

gh = FakeActions([OLD_SCRAPE], FOLLOWED, finishes_after=None)
waits = []
check('a scrape that outlasts the wait is left for a later tick to follow',
      clock.tick(gh, now, wait=waits.append), ('started', []))
check('after the full wait', len(waits), 1 + clock.FINISH_TRIES)

gh = FakeActions([OLD_SCRAPE], FOLLOWED, appears_after=None, finishes_after=None)
waits = []
check('a dispatch whose run never shows is reported', clock.tick(gh, now, wait=waits.append),
      ('unconfirmed', []))
check('after the confirm wait alone', len(waits), clock.CONFIRM_TRIES)


if failures:
    print(f'\n{failures} health test(s) failed')
    sys.exit(1)
print('All health tests passed')
