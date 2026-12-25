#!/usr/bin/env python3
"""Keep one "Scraper health" issue in step with the board's automation.

    python .github/scripts/health_check.py [--dry-run]

Flags a scrape that has not succeeded in 30 hours, a writer workflow whose
latest run in the last 3 days failed, was cancelled or timed out, boards that fail or fell to
zero postings, hosts that refused the scraper (named once, since a refusal is
not a broken board), a platform whose refused boards have not answered for 3
days, a board with no new row for 7 days while employers
post student roles, a reader that answered no posting, and each posting the
reader is unsure of. The issue body stores the current problem keys; the maintainer
is mentioned only when that set changes, and the issue closes when it empties.
From Aug 2 to Sep 4 every scheduled scrape was cancelled and nothing said so.
Stdlib only.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

API = 'https://api.github.com'
WRITERS = {
    'scrape-jobs.yml': 'Scrape Job Boards',
    'link-check.yml': 'Check Links',
    'add-listing.yml': 'Add Approved Listings',
}
BAD_CONCLUSIONS = {'failure', 'cancelled', 'timed_out', 'startup_failure'}
SCRAPE_STALE_HOURS = 30
# scrape_clock.QUICK_TITLE, which imports this module.
QUICK_SCRAPE_TITLE = 'Quick Scrape'
WRITER_WINDOW_HOURS = 72
QUIET_DAYS = 7
# Aug to Nov is when 2027 internships and new-grad roles open; a quiet week
# outside it is normal.
RECRUITING_MONTHS = range(8, 12)
# A board that failed once is usually a flaky host; two empty runs in a row
# is a broken slug.
FAILED_MIN_ZERO_RUNS = 2
# 110 Workday tenants refused one scrape; the issue names the first few hosts.
REFUSED_HOSTS_SHOWN = 8
# Six scrapes in a row; the 2026-11-16 throttling of wd12 cleared in two hours.
REFUSAL_ALARM_DAYS = 3
PLATFORM_RE = re.compile(r'\((\w+)/[^()]*\)$')

ISSUE_TITLE = 'Scraper health'
ISSUE_LABEL = 'scraper-health'
LABEL_COLOR = 'b60205'
STATE_RE = re.compile(r'<!-- health-state: (\[.*?\]) -->')

HEALTH_FILE = Path('.github/data/health.json')
READINGS_FILE = Path('.github/data/readings.json')
BASELINE_FILE = Path('.github/data/board_baseline.json')
LISTINGS_FILE = Path('listings.json')


class GitHub:
    """Minimal REST client; writes are refused in dry-run mode."""

    def __init__(self, token, repo, dry_run=False):
        self.token, self.repo, self.dry_run = token, repo, dry_run

    def call(self, method, path, body=None, ok=()):
        if method != 'GET' and self.dry_run:
            print(f'[dry-run] {method} {path} {json.dumps(body)[:300] if body else ""}')
            return None
        req = urllib.request.Request(
            f'{API}{path}', method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': f'Bearer {self.token}',
                     'Accept': 'application/vnd.github+json',
                     'X-GitHub-Api-Version': '2022-11-28'})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            # `ok` lists error codes that mean the write is already done.
            if e.code in ok:
                return None
            raise

    def repo_path(self, path):
        return f'/repos/{self.repo}{path}'


def _parse_time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if value else None


def completed_runs(gh, workflow):
    """A workflow's recent completed runs, newest first.

    The runs endpoint's `status=` filter answers from a lagging index: on Sep
    30 `status=success` still named a Sep 25 run as the latest, hours after a
    success, and opened a false 'no successful scrape' issue (#44). The
    unfiltered list is current, so the filtering happens here.
    """
    # Every label event but 'approved' adds a skipped add-listing run, so
    # fifteen add-job submissions, two labels each, fill a page of 30 and hide
    # a failed run behind them. 100 is the API's largest page.
    data = gh.call('GET', gh.repo_path(f'/actions/workflows/{workflow}/runs?per_page=100'))
    return [r for r in (data or {}).get('workflow_runs', []) if r.get('status') == 'completed']


def latest_writer_runs(gh):
    """{workflow file: latest completed run that did not skip, or None}."""
    runs = {}
    for workflow in WRITERS:
        # add-listing fires on every label event and skips unless it is
        # 'approved', so the latest run is usually a skip that says nothing.
        done = [r for r in completed_runs(gh, workflow) if r.get('conclusion') != 'skipped']
        latest = next(iter(done), None)
        # A quick scrape follows a full one within hours, and its success must
        # not cover the full one's failure.
        full = next((r for r in done if r.get('display_title') != QUICK_SCRAPE_TITLE), None)
        failed = [r for r in (full, latest) if r and r.get('conclusion') in BAD_CONCLUSIONS]
        runs[workflow] = failed[0] if failed else latest
    return runs


def last_successful_scrape(gh):
    # A quick scrape skips the boards that broke every full one from 2026-12-18
    # to 20, so its success does not show the full scrape works.
    run = next((r for r in completed_runs(gh, 'scrape-jobs.yml')
                if r.get('conclusion') == 'success'
                and r.get('display_title') != QUICK_SCRAPE_TITLE), None)
    return _parse_time(run.get('updated_at')) if run else None


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def reader_held_key(posting_key):
    """Problem key of a posting the reader is unsure of.

    Hashed because the key lives in the issue's `health-state` comment, which
    a `]` or `-->` in a posting URL would cut short.
    """
    return 'reader-held:' + hashlib.sha256(posting_key.encode()).hexdigest()[:12]


def _code(text):
    # A code span renders no mention, link or markup from a scraped posting.
    return '`' + ' '.join(str(text).replace('`', ' ').split()) + '`'


def reader_problems(readings):
    """Return {problem key: markdown line} from the scrape's readings.json."""
    readings = readings if isinstance(readings, dict) else {}
    status = readings.get('reader') if isinstance(readings.get('reader'), dict) else {}
    postings = readings.get('postings') if isinstance(readings.get('postings'), dict) else {}
    problems = {}
    if status.get('state') == 'on' and status.get('unanswered') and not status.get('read'):
        problems['reader-failing'] = (
            f"The reader answered none of {status['unanswered']} posting(s) on the last "
            f"scrape ({_code(status.get('error') or 'no error recorded')}). New postings "
            'join on the title rules alone until it answers. Check the '
            '`ANTHROPIC_API_KEY` secret and its credit balance.')
    for key, entry in postings.items():
        if not isinstance(entry, dict):
            continue
        # A Simplify posting is read on its title alone, so unsure is common
        # there and the posting already waits off the board.
        if key.startswith('Simplify|'):
            continue
        if entry.get('by') == 'reader' and entry.get('verdict') == 'unsure':
            posting = _code(f"{entry.get('company')}, {entry.get('title')}")
            problems[reader_held_key(key)] = (
                f"The reader is unsure of {posting}: {_code(entry.get('reason'))} "
                f"{_code(entry.get('url'))} Decide it with an entry in `overrides.yml`.")
    return problems


def lasting_refusals(now, refused_boards, baseline):
    """Return one problem per platform whose refused boards have not answered for days.

    The boards-refused line stays the same while a refusal lasts, so it mentions
    the maintainer once. From 2026-11-16 Workday refused 103 boards on every
    scrape for a month under that one line while their rows closed.
    """
    silent_since = {}
    for label in refused_boards:
        platform = PLATFORM_RE.search(label)
        entry = baseline.get(label)
        try:
            answered = date.fromisoformat(entry.get('last_answered'))
        except (AttributeError, TypeError, ValueError):
            continue
        if platform and (now.date() - answered).days >= REFUSAL_ALARM_DAYS:
            silent_since.setdefault(platform.group(1), []).append(answered)
    return {
        f'platform-refused:{platform}': (
            f'{len(dates)} {platform} board(s) have refused the scraper for '
            f'{REFUSAL_ALARM_DAYS} days or more, the longest silent since {min(dates)}. '
            'A refusal this long is the platform turning automated clients away, and '
            "these boards' rows close once they stay unanswered for `UNREACHABLE_DAYS` "
            '(`scrape_jobs.py`). Move the employers that matter to a board that answers '
            '(`.agents/skills/add-company`), or point contributors at the Add Job form.')
        for platform, dates in sorted(silent_since.items())}


def find_problems(now, writer_runs, last_success, health, baseline, listings,
                  previous=frozenset(), readings=None):
    """Return {problem key: markdown line} for the current state.

    `previous` is the key set stored on the issue. A board flagged as
    regressed stays flagged while it still returns zero postings, because
    health.json names a regression only on the run it happens.
    """
    problems = {}
    if last_success is None or now - last_success > timedelta(hours=SCRAPE_STALE_HOURS):
        when = last_success.strftime('%b %-d %H:%M UTC') if last_success else 'never'
        problems['scrape-stale'] = (f'No successful scrape in {SCRAPE_STALE_HOURS} hours '
                                    f'(last success: {when})')

    for workflow, run in writer_runs.items():
        started = _parse_time((run or {}).get('created_at'))
        # add-listing runs only when a maintainer approves, so its latest run
        # can be weeks old; a bad run that old has been seen or superseded.
        if started and now - started > timedelta(hours=WRITER_WINDOW_HOURS):
            continue
        if run and run.get('conclusion') in BAD_CONCLUSIONS:
            note = ''
            if run['conclusion'] == 'cancelled':
                note = ', which is also how a job timeout shows'
            kind = ''
            if workflow == 'scrape-jobs.yml':
                quick = run.get('display_title') == QUICK_SCRAPE_TITLE
                kind = 'quick ' if quick else 'full '
            problems[f'writer:{workflow}'] = (
                f"{WRITERS[workflow]}: the latest {kind}run was {run['conclusion']}{note} "
                f"([run {run.get('id')}]({run.get('html_url')}))")

    baseline = baseline if isinstance(baseline, dict) else {}

    def zero_runs(label):
        entry = baseline.get(label)
        return entry.get('zero_runs', 0) if isinstance(entry, dict) else 0

    health = health if isinstance(health, dict) else {}
    # A board a refused host failed is not broken: companies.yml is right and
    # the next scrape asks again. On 2026-11-16 the issue listed 110 Workday
    # boards as failed and sent the reader to repair each one.
    refused = health.get('refused') if isinstance(health.get('refused'), dict) else {}
    refused_boards = {b for b in refused.get('boards') or [] if isinstance(b, str)}
    refused_hosts = [h for h in refused.get('hosts') or [] if isinstance(h, str)]
    if refused_boards:
        shown = ', '.join(f'`{h}`' for h in refused_hosts[:REFUSED_HOSTS_SHOWN])
        more = len(refused_hosts) - REFUSED_HOSTS_SHOWN
        problems['boards-refused'] = (
            f'{len(refused_boards)} board(s) refused the scraper on the last scrape with a '
            f'bot check or a lasting 429, so they were skipped, not repaired: {shown}'
            + (f' and {more} more' if more > 0 else '')
            + '. Not a broken board; nothing in `companies.yml` to fix, and the next '
              'scrape asks again. Their rows stay as they are until the host answers.')
    problems.update(lasting_refusals(now, refused_boards, baseline))
    for label in health.get('failed', []):
        if label in refused_boards:
            continue
        if zero_runs(label) >= FAILED_MIN_ZERO_RUNS:
            problems[f'board-failed:{label}'] = (
                f'Board `{label}` failed and has returned nothing for '
                f'{zero_runs(label)} runs')
    # Only this run's list is filtered. A regression carried on the issue is
    # health_check's one memory of it, and a refusal must not erase it.
    regressed = {r.get('board') for r in health.get('regressed', []) if isinstance(r, dict)}
    regressed -= refused_boards
    regressed |= {k.split(':', 1)[1] for k in previous if k.startswith('board-regressed:')
                  and zero_runs(k.split(':', 1)[1]) > 0}
    for label in sorted(regressed - {None}):
        if f'board-failed:{label}' not in problems:
            problems[f'board-regressed:{label}'] = (
                f'Board `{label}` fell to 0 postings after returning some '
                f'({zero_runs(label)} empty runs so far)')

    if now.month in RECRUITING_MONTHS:
        dates = []
        for entry in listings if isinstance(listings, list) else []:
            try:
                dates.append(date.fromisoformat(entry.get('date_added', '')))
            except (AttributeError, TypeError, ValueError):
                continue
        newest = max(dates, default=None)
        if newest is None or (now.date() - newest).days > QUIET_DAYS:
            problems['no-new-rows'] = (
                f'No new row in {QUIET_DAYS} days during recruiting season '
                f'(newest date_added: {newest or "none"})')
    problems.update(reader_problems(readings))
    return problems


def render_body(problems, now):
    lines = [f'<!-- health-state: {json.dumps(sorted(problems))} -->',
             'The automation that keeps the board current has problems. This issue '
             'updates itself: it gets a comment when the set of problems changes and '
             'closes when they clear. The board repair procedures are in '
             '`.agents/skills/triage-board`.',
             '',
             f'Checked {now.strftime("%Y-%m-%d %H:%M UTC")}:',
             '']
    lines += [f'- {problems[k]}' for k in sorted(problems)]
    return '\n'.join(lines) + '\n'


def render_change(problems, previous, mention):
    new = sorted(set(problems) - previous)
    kept = sorted(set(problems) & previous)
    resolved = sorted(previous - set(problems))
    lines = [f'{mention} the scraper health changed.', '']
    if new:
        lines += ['**New**'] + [f'- {problems[k]}' for k in new] + ['']
    if resolved:
        lines += ['**Resolved**'] + [f'- `{k}`' for k in resolved] + ['']
    if kept:
        lines += ['**Still open**'] + [f'- {problems[k]}' for k in kept] + ['']
    return '\n'.join(lines)


def previous_state(issue):
    """Problem keys stored on the issue body, or an empty set."""
    if not issue:
        return set()
    m = STATE_RE.search(issue.get('body') or '')
    try:
        return set(json.loads(m.group(1))) if m else set()
    except ValueError:
        return set()


def merged_state(issue, extras):
    """Problem keys stored on the kept issue and on every issue it supersedes."""
    return set().union(previous_state(issue), *(previous_state(e) for e in extras))


def plan(problems, issue, now, mention, extras=()):
    """Return the (method, path suffix, body) calls that bring the issue in step.

    `extras` are other open health issues; each is closed with a pointer to
    `issue`, so a duplicate lasts one run.
    """
    calls = _plan_issue(problems, issue, now, mention)
    keeper = issue['number'] if issue else None
    for extra in extras:
        n = extra['number']
        note = f'Superseded by #{keeper}, closing.' if keeper else 'Superseded, closing.'
        calls += [('POST', f'/issues/{n}/comments', {'body': note}),
                  ('PATCH', f'/issues/{n}', {'state': 'closed'})]
    return calls


def _plan_issue(problems, issue, now, mention):
    previous = previous_state(issue)
    is_open = bool(issue) and issue.get('state') == 'open'
    if problems:
        body = render_body(problems, now)
        if not issue:
            return [('POST', '/issues', {'title': ISSUE_TITLE, 'labels': [ISSUE_LABEL],
                                         'body': body + f'\n{mention}\n'})]
        if set(problems) == previous and is_open:
            return []
        n = issue['number']
        return [('PATCH', f'/issues/{n}', {'body': body, 'state': 'open'}),
                ('POST', f'/issues/{n}/comments',
                 {'body': render_change(problems, previous if is_open else set(), mention)})]
    if is_open:
        n = issue['number']
        return [('POST', f'/issues/{n}/comments',
                 {'body': f'{mention} all clear as of {now.strftime("%Y-%m-%d %H:%M UTC")}, '
                          f'closing.'}),
                ('PATCH', f'/issues/{n}', {'body': render_body({}, now), 'state': 'closed'})]
    return []


def find_issues(gh):
    """Every "Scraper health" issue, newest first."""
    data = gh.call('GET', gh.repo_path(
        f'/issues?state=all&labels={ISSUE_LABEL}&per_page=100&sort=created&direction=desc'))
    return [i for i in data or [] if i.get('title') == ISSUE_TITLE
            and 'pull_request' not in i]


def pick_issue(issues):
    """Return (issue to keep, older open issues to close).

    On 2026-10-22 one lookup came back without #44, so the run opened #64.
    The regressed boards lived only on #44's stored state, and five of them
    dropped off the report. Keeping the newest open issue and reading every
    open issue's state lets the next run fold the duplicate back in.
    """
    open_issues = [i for i in issues if i.get('state') == 'open']
    if open_issues:
        return open_issues[0], open_issues[1:]
    return (issues[0] if issues else None), []


def _token(dry_run):
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if not token and dry_run:
        # Local dry runs borrow the gh CLI login.
        token = subprocess.run(['gh', 'auth', 'token'], capture_output=True,
                               text=True).stdout.strip()
    return token


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true',
                        help='read GitHub state and print the plan without writing')
    parser.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY'))
    args = parser.parse_args()

    token = _token(args.dry_run)
    if not token or not args.repo:
        print('GITHUB_TOKEN and GITHUB_REPOSITORY (or --repo) are required')
        sys.exit(1)
    gh = GitHub(token, args.repo, args.dry_run)
    mention = os.environ.get('HEALTH_MENTION', '@HackedRico')
    now = datetime.now(UTC)

    issue, extras = pick_issue(find_issues(gh))
    problems = find_problems(
        now, latest_writer_runs(gh), last_successful_scrape(gh),
        _read_json(HEALTH_FILE, {}), _read_json(BASELINE_FILE, {}),
        _read_json(LISTINGS_FILE, []), merged_state(issue, extras),
        _read_json(READINGS_FILE, None))

    print(f'{len(problems)} problem(s):')
    for key in sorted(problems):
        print(f'  {key}: {problems[key]}')
    print(f'Issue: #{issue["number"]} ({issue["state"]})' if issue else 'Issue: none yet')
    if extras:
        print('Superseding: ' + ', '.join(f'#{e["number"]}' for e in extras))

    calls = plan(problems, issue, now, mention, extras)
    if not calls:
        print('No change to report')
        return
    if not issue:
        # 422 means the label exists already.
        gh.call('POST', gh.repo_path('/labels'),
                {'name': ISSUE_LABEL, 'color': LABEL_COLOR,
                 'description': 'Automation problems found by health_check.py'}, ok=(422,))
    for method, path, body in calls:
        gh.call(method, gh.repo_path(path), body)


if __name__ == '__main__':
    main()
