#!/usr/bin/env python3
"""Start a scrape once a slot has passed with no run for it.

A full scrape has two slots a day and a quick one six between them. A full run
serves a quick slot, a quick run never serves a full one, and a full slot that
is still waiting goes first.

GitHub starts a scheduled workflow hours after its cron time: over 30 days
the 11:17 UTC scrape started a median 5.9 hours late and never less than 2.9,
and the 23:17 one a median 3.2. One late event decided when the board
refreshed. scrape-clock.yml ticks every half hour instead, and a tick that
finds no scrape run since the latest slot dispatches one. Every tick is as
late as any other scheduled event, but the ticks arrive spread across the
day, so some tick lands soon after each slot and the scrape no longer waits
on a single event.

A run that GITHUB_TOKEN dispatched raises no workflow_run event when it ends:
the first scrape the clock started, on 2026-11-16, pushed its rows and neither
Pages nor Scraper Health ran after it. So the tick that starts a scrape waits
for it to finish, and every tick dispatches each follower that has not run
since the newest finished scrape. A later tick repairs whatever an earlier one
missed. Stdlib only, like health_check.py, whose client it shares.
"""

import os
import sys
import time
from datetime import UTC, datetime, timedelta

from health_check import GitHub

# Daily scrape times, UTC, as (hour, minute). A quick scrape reads the boards
# that answer in a request or two (`scrape_jobs.QUICK_SCRAPERS`), so a role on
# Greenhouse, Ashby, Lever, Amazon or Simplify lands within hours of posting
# without asking the slower sites more than twice a day.
SLOTS = ((11, 17), (23, 17))
QUICK_SLOTS = ((2, 17), (5, 17), (8, 17), (14, 17), (17, 17), (20, 17))
SCRAPE_WORKFLOW = 'scrape-jobs.yml'
# The run-name scrape-jobs.yml gives a quick scrape. The run list carries no
# inputs, so the title is all that tells the two kinds apart.
QUICK_TITLE = 'Quick Scrape'
FULL, QUICK = 'full', 'quick'
# The workflows that follow a writer through workflow_run, and whether each
# runs after a scrape that did not succeed. A failed scrape pushed nothing for
# Pages to publish, and is what the health check is there to report.
FOLLOWERS = {'pages.yml': False, 'health.yml': True}
# How long the tick that started a scrape waits for it to finish, so Pages
# publishes the new rows at once. The scrape step stops at 25 minutes and the
# run can queue behind another writer first. A scrape that outlasts the wait
# is followed up by a later tick.
FINISH_TRIES = 70
FINISH_DELAY = 30
# How long a tick waits for the run it dispatched to show in the run list. The
# next tick reads that list, so leaving before the run is there could start a
# second scrape for the same slot.
CONFIRM_TRIES = 10
CONFIRM_DELAY = 3


def latest_slot(now, slots=SLOTS):
    """The most recent of `slots` at or before `now`."""
    candidates = [(now - timedelta(days=back)).replace(hour=hour, minute=minute,
                                                       second=0, microsecond=0)
                  for back in (0, 1) for hour, minute in slots]
    return max(t for t in candidates if t <= now)


def _created(run):
    value = run.get('created_at')
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if value else None


def is_quick(run):
    """Whether a scrape run was a quick one."""
    return run.get('display_title') == QUICK_TITLE


def _ran_since(slot, runs):
    return any(t and t >= slot for t in map(_created, runs))


def scrape_due(now, runs):
    """The kind of scrape to start now, FULL or QUICK, or None when no slot waits.

    A slot is served by a run in any state created since it: a queued,
    running, failed or cancelled run counts, and health_check.py reports a
    failure. So does a run someone dispatched by hand. A full scrape serves a
    quick slot, but a quick one never serves a full slot, or a late tick that
    came after the next quick slot would skip the full scrape for the day.
    """
    if not _ran_since(latest_slot(now), [r for r in runs if not is_quick(r)]):
        return FULL
    if not _ran_since(latest_slot(now, SLOTS + QUICK_SLOTS), runs):
        return QUICK
    return None


def workflow_runs(gh, workflow):
    """A workflow's most recent runs, newest first, unfiltered since `status=` lags (#44)."""
    data = gh.call('GET', gh.repo_path(f'/actions/workflows/{workflow}/runs?per_page=20'))
    return (data or {}).get('workflow_runs', [])


def scrape_runs(gh):
    """The scrape workflow's most recent runs."""
    return workflow_runs(gh, SCRAPE_WORKFLOW)


def _dispatch(gh, workflow, inputs=None):
    body = {'ref': 'main', **({'inputs': inputs} if inputs else {})}
    gh.call('POST', gh.repo_path(f'/actions/workflows/{workflow}/dispatches'), body)


def _finished(run):
    value = run.get('updated_at')
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if value else None


def followers_due(scrapes, follower_runs):
    """The followers that have not run since the newest finished scrape.

    `follower_runs` maps each follower's file name to its recent runs. A
    follower run in any state created after the scrape finished counts, so one
    that workflow_run started for a scrape dispatched by hand is not doubled,
    and neither is one an earlier tick dispatched. Pages looks for the newest
    successful scrape past any failed one, or a quick scrape that failed an hour
    after a full one would leave the full one's rows unpublished.
    """
    finished = [r for r in scrapes if r.get('status') == 'completed' and _finished(r)]
    due = []
    for workflow, after_failure in FOLLOWERS.items():
        done = next((r for r in finished
                     if after_failure or r.get('conclusion') == 'success'), None)
        if done is None:
            continue
        since = _finished(done)
        if not any(t and t >= since for t in map(_created, follower_runs.get(workflow, []))):
            due.append(workflow)
    return due


def follow_up(gh):
    """Dispatch each follower that is due and return their file names."""
    due = followers_due(scrape_runs(gh), {w: workflow_runs(gh, w) for w in FOLLOWERS})
    for workflow in due:
        _dispatch(gh, workflow)
    return due


def _slot_run_finished(now, runs):
    slot = latest_slot(now, SLOTS + QUICK_SLOTS)
    run = next((r for r in runs if _created(r) and _created(r) >= slot), None)
    return run is not None and run.get('status') == 'completed'


def tick(gh, now, wait=time.sleep):
    """Dispatch the scrape that is due, then any follower that is due.

    Returns (outcome, followers): outcome is 'not-due', 'started' or
    'unconfirmed', and followers lists the workflows dispatched.
    """
    outcome = 'not-due'
    kind = scrape_due(now, scrape_runs(gh))
    if kind:
        _dispatch(gh, SCRAPE_WORKFLOW, {'quick': 'true'} if kind == QUICK else None)
        outcome = 'unconfirmed'
        for _ in range(CONFIRM_TRIES):
            wait(CONFIRM_DELAY)
            if scrape_due(now, scrape_runs(gh)) != kind:
                outcome = 'started'
                break
        if outcome == 'started':
            for _ in range(FINISH_TRIES):
                wait(FINISH_DELAY)
                if _slot_run_finished(now, scrape_runs(gh)):
                    break
    return outcome, follow_up(gh)


def main():
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    repo = os.environ.get('GITHUB_REPOSITORY')
    if not token or not repo:
        sys.exit('GITHUB_TOKEN and GITHUB_REPOSITORY are required')
    now = datetime.now(UTC)
    outcome, followers = tick(GitHub(token, repo), now)
    slot = latest_slot(now, SLOTS + QUICK_SLOTS)
    print(f'{now:%Y-%m-%d %H:%M} UTC, slot {slot:%Y-%m-%d %H:%M}: {outcome}, '
          f'followers started: {", ".join(followers) or "none"}')
    # The dispatch was accepted but no run appeared. Fail so the tick shows
    # red; the next tick dispatches again if the run never arrives.
    if outcome == 'unconfirmed':
        sys.exit(1)


if __name__ == '__main__':
    main()
