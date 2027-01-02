#!/usr/bin/env python3
"""Scrape ATS job-board APIs for US new-grad, early-career, and internship
cybersecurity roles.

Classification, location filtering, and URL normalization live in the
dependency-free `classify` and `common` modules so the scraper, the
community-submission scripts, and the test suite share one source of truth.
This file owns the ATS scrapers, persistence, and orchestration.
"""

import argparse
import html
import json
import os
import random
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlparse

import check_outputs
import reader
import rebuild_readme
import requests
import yaml
from classify import (
    AI_CATEGORY_RE,
    LOCATION_SPLIT_RE,
    US_STATE_ABBRS,
    US_TOKEN_RE,
    _is_bare_remote,
    _is_foreign_part,
    classify_level,
    fold_title,
    is_cyber_title,
    is_rejected_title,
    is_us_location,
    judge_job,
    listing_dedup_key,
    normalize_location,
    prune_seen,
    purge_stale_listings,
    reclassify_listings,
    renormalize_locations,
    requires_clearance,
    stamp_twins,
    strip_html,
    takes_flat_path,
    title_places_abroad,
)
from common import normalize_url, security_company_flags, write_run_events

LISTINGS_FILE = Path('listings.json')
SEEN_JOBS_FILE = Path('.github/data/seen_jobs.json')
BOARD_BASELINE_FILE = Path('.github/data/board_baseline.json')
# The day each Workday posting last gave its description, by `posting_key`.
DESCRIBED_FILE = Path('.github/data/described.json')
# Read by health_check.py, which opens the "Scraper health" issue.
HEALTH_FILE = Path('.github/data/health.json')

HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; cyber-jobs-scraper/1.0)'}

REQUEST_TIMEOUT = 20
MAX_RETRIES = 3
BACKOFF_BASE = 1.6
MAX_BACKOFF = 30
# Hard caps so a bad `total` or a page that echoes forever can't loop until the
# workflow timeout.
MAX_PAGES = 60

# Boards scrape on a small thread pool (see `scrape_boards`). Each board is its
# own host or one of a handful of shared ATS API hosts, so this many in flight
# keeps the run minutes long as companies.yml grows without leaning on any one
# ATS; the sequential sweep outgrew the workflow timeout at ~350 boards. Six
# workers took the scrape from 4.5 minutes to 13 between September and
# November 2026 as boards were added, against the step's 25-minute limit.
# Ten cut a local dry run to under 8 minutes with no new failures, and the
# first production run at ten, on 2026-11-16, drew 64 HTTP 429 lines across 11
# Workday tenants and lost 8 boards. That run does not show ten is too many: a
# run at six 16 minutes later drew 66 from the same tenants, and in both the
# first request to Capital One was already refused. The tenants were throttling
# before either run began, most likely from a day of full dry runs (see
# "Verifying a scraper change" in AGENTS.md). Six is the count with a clean
# production record, so it stays until ten is tried on a quiet day.
SCRAPE_WORKERS = 6

# requests.Session is not guaranteed thread-safe, so each worker thread gets
# its own connection-pooled session.
_thread_local = threading.local()


def _session():
    session = getattr(_thread_local, 'session', None)
    if session is None:
        session = requests.Session()
        session.headers.update(HEADERS)
        _thread_local.session = session
    return session


# Config values interpolated into a request HOST must not contain characters
# ('/', '@', '?', '#', ':') that could reparent the host — defense-in-depth on
# a malicious companies.yml entry.
_SLUG_RE = re.compile(r'^[A-Za-z0-9_-]+$')
_HOST_RE = re.compile(r'^[A-Za-z0-9.-]+$')


def _valid_slug(value):
    return bool(value) and bool(_SLUG_RE.fullmatch(value))


def _valid_host(value):
    # Phenom and Jibe hosts are the employer's own domain, so no suffix can pin
    # them, but a careers site is never an IP literal, localhost or a bare
    # intranet name. An all-digit last label also covers the shorthand IPv4
    # forms ('127.1') the resolver accepts.
    if not value or not isinstance(value, str) or not _HOST_RE.fullmatch(value):
        return False
    labels = value.lower().split('.')
    if len(labels) < 2 or '' in labels or labels[-1].isdigit():
        return False
    return labels[-1] != 'localhost'


def _valid_oracle_host(value):
    # Every Oracle Recruiting Cloud tenant lives under oraclecloud.com, so an
    # entry naming any other host is a typo or a hijack, never a board.
    return _valid_host(value) and value.lower().endswith('.oraclecloud.com')


def _safe_path(value):
    # A path from a payload is appended to a fixed host. '//evil.com' would be
    # read as a new host, and '@' or '\' in it can move the host a browser
    # sees ('https://www.amazon.jobs@evil.com/').
    return (isinstance(value, str) and value.startswith('/') and not value.startswith('//')
            and not re.search(r'[@\\\s]', value))


def _sleep_backoff(attempt, retry_after=None):
    if retry_after and str(retry_after).strip().isdigit():
        delay = float(retry_after)
    else:
        delay = BACKOFF_BASE ** attempt + random.uniform(0, 0.5)
    time.sleep(min(delay, MAX_BACKOFF))


# The largest board payload in September 2026 was Greenhouse andurilindustries
# with content at 41.6 MB, then Ashby openai at 13.9 MB, so a 25 MB cap would
# have failed Anduril every run. A body past this is a tenant misbehaving or
# hostile, and reading it whole could exhaust the runner's memory mid-scrape.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def _host_of(url):
    try:
        return (urlparse(url).hostname or '').lower()
    except ValueError:
        return ''


# Hosts that refused the scraper this run. Nothing asks one again until the
# next run. On 2026-11-16 Workday's wd12 and wd103 data centres answered every
# request with a Cloudflare bot check, and the scrape kept asking: each of a
# tenant's five to nine search terms was tried three times, then every missing
# row was probed, for 64 and 66 refused requests in two runs. A board that says
# no is skipped, not pressed. The set is shared by the worker threads.
_refused_hosts = set()
_refused_lock = threading.Lock()
# The boards a refused host failed this run, so the health issue can name the
# refusal once instead of 110 broken boards. On 2026-11-16 every Workday
# tenant but three answered a bot check, health.json recorded 110 failed
# boards, and the issue sent its reader to repair each one. A refusal is not a
# broken board: nothing in companies.yml is wrong, and the next run asks again.
_refused_boards = {}
# Hosts that took no connection this run, kept apart from refusals so their boards stay FAILED.
# Four dead Jibe hosts retried per search term ran four scrapes past the step limit from 2026-12-18.
_down_hosts = set()
# Hosts that sent the patient loop any response this run, so a later connect timeout is a blip.
_answered_hosts = set()


def _is_bot_check(resp):
    # Cloudflare names the page it serves in place of an answer. A script
    # cannot pass one and must not try.
    return resp.headers.get('cf-mitigated', '').lower() == 'challenge'


def _host_skipped(url):
    host = _host_of(url)
    if host in _down_hosts:
        return True
    if host not in _refused_hosts:
        return False
    _note_refused_board(host)
    return True


def _note_refused_board(host):
    # run_board names the board on its worker thread; a probe outside a board
    # sweep has no board to charge.
    board = getattr(_thread_local, 'board', None)
    if board:
        with _refused_lock:
            _refused_boards.setdefault(board, host)


def _mark_refused(url, label, why):
    host = _host_of(url)
    if not host:
        return
    # Charged before the early return: two boards on one API host can both
    # draw the refusal before either marks it, and the second must not land in
    # the health issue as a broken board.
    _note_refused_board(host)
    with _refused_lock:
        if host in _refused_hosts:
            return
        _refused_hosts.add(host)
    print(f'  [{_oneline(label)}] {why}: {host} is skipped for the rest of this run')


def _mark_down(url, label):
    host = _host_of(url)
    if not host:
        return
    with _refused_lock:
        if host in _down_hosts:
            return
        _down_hosts.add(host)
    print(f'  [{_oneline(label)}] no connection: {host} is skipped '
          'for the rest of this run')


def _left_host(url, resp, label):
    # requests follows a redirect to any host. A board API that answers from a
    # host other than the one companies.yml names is no longer that employer's
    # board, so its postings must not reach the table under the employer's name.
    final = _host_of(resp.url)
    if final == _host_of(url):
        return False
    print(f'  [{_oneline(label)}] redirected from {_host_of(url)} to '
          f'{_oneline(final) or "?"}, treating as a failed fetch')
    return True


def _read_capped(resp, label):
    # Returns the body, or None once it passes MAX_RESPONSE_BYTES. The size is
    # counted after decompression, which is what the JSON parse holds in memory.
    declared = resp.headers.get('Content-Length', '')
    if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
        print(f'  [{_oneline(label)}] response of {declared} bytes is over the cap, '
              'treating as a failed fetch')
        return None
    chunks, size = [], 0
    for chunk in resp.iter_content(chunk_size=1 << 16):
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            print(f'  [{_oneline(label)}] response over {MAX_RESPONSE_BYTES} bytes, '
                  'treating as a failed fetch')
            return None
        chunks.append(chunk)
    return b''.join(chunks)


def fetch_json(url, *, method='GET', label='', **kwargs):
    """HTTP request returning parsed JSON, or None on unrecoverable failure.

    Retries transient failures (timeouts, connection resets, 429 and any 5xx
    honoring Retry-After, and 200s with a non-JSON body) with exponential
    backoff plus jitter, over the calling thread's pooled Session. Returning
    None (not []) lets callers tell a broken fetch apart from a genuinely
    empty board. A redirect to another host or a body over
    MAX_RESPONSE_BYTES is a failed fetch, not retried. Neither is a bot
    check: it and a 429 that outlasts the retries put the host in
    `_refused_hosts`, and a request to a host in that set is not sent.
    """
    if _host_skipped(url):
        return None
    kwargs.setdefault('timeout', REQUEST_TIMEOUT)
    kwargs['stream'] = True
    for attempt in range(MAX_RETRIES):
        last = attempt + 1 == MAX_RETRIES
        try:
            resp = _session().request(method, url, **kwargs)
        except requests.RequestException as e:
            if last:
                print(f'  [{_oneline(label)}] request error: {_oneline(e)}')
                if isinstance(e, requests.exceptions.ConnectTimeout):
                    _mark_down(url, label)
                return None
            _sleep_backoff(attempt)
            continue
        with resp:
            if _left_host(url, resp, label):
                return None
            # A bot check is not retried: the next try draws the same page.
            if _is_bot_check(resp):
                _mark_refused(url, label, f'HTTP {resp.status_code} (bot check)')
                return None
            # A lone Workday 502 or 504 used to end the whole search term on its
            # first try, and the term's postings with it.
            if resp.status_code == 429 or resp.status_code >= 500:
                if last:
                    reason = ' (rate limited)' if resp.status_code in (429, 503) else ''
                    print(f'  [{_oneline(label)}] HTTP {resp.status_code}{reason}')
                    # A 429 that outlasts the backoff is the host saying no.
                    # A 5xx is the host being down, which the next board on a
                    # shared API host may not find.
                    if resp.status_code == 429:
                        _mark_refused(url, label, 'still rate limited after retries')
                    return None
                _sleep_backoff(attempt, resp.headers.get('Retry-After'))
                continue
            if resp.status_code != 200:
                print(f'  [{_oneline(label)}] HTTP {resp.status_code}')
                return None
            try:
                body = _read_capped(resp, label)
            except requests.RequestException as e:
                if last:
                    print(f'  [{_oneline(label)}] request error: {_oneline(e)}')
                    return None
                _sleep_backoff(attempt)
                continue
            if body is None:
                return None
            try:
                return json.loads(body)
            except ValueError:
                if last:
                    print(f'  [{_oneline(label)}] non-JSON 200 response')
                    return None
                _sleep_backoff(attempt)
    return None


def _oneline(text):
    # Collapse newlines so a scraped title can't inject a ::workflow-command::
    # at the start of a log line that GitHub Actions parses.
    return ' '.join(str(text).split())


# C0 controls other than tab, newline and carriage return, plus DEL. XML 1.0
# forbids them, so one in a stored title breaks every Atom feed build_site.py
# writes, not just the row's own entry.
_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _strip_controls(text):
    return _CONTROL_RE.sub('', text) if isinstance(text, str) else text


def scrub_control_characters(listings):
    """Strip control characters from each row's company, role and location.

    Returns the number of rows changed. Rows stored before the insert pass
    stripped them keep them otherwise, since nothing else rewrites those fields.
    """
    changed = 0
    for entry in listings:
        dirty = False
        for field in ('company', 'role', 'location'):
            value = entry.get(field)
            clean = _strip_controls(value)
            if clean != value:
                entry[field] = clean
                dirty = True
        changed += dirty
    return changed


def check_container(data, key, label):
    """Warn (as a GitHub annotation) when an expected top-level key is missing.

    A 200 whose container key vanished is schema drift, indistinguishable from
    an empty board unless surfaced.
    """
    if isinstance(data, dict) and key not in data:
        print(f'::warning::[{_oneline(label)}] response missing expected key {key!r} '
              f'(schema drift?); got keys {sorted(data)[:8]}')


# ---------------------------------------------------------------------------
# ATS scrapers — each yields dicts with:
#   id, company, title, location, url, board, description (optional),
#   partial_sweep (optional: True when the board's feed was cut short),
#   detail_failed (optional: True when a candidate's detail fetch failed, so
#   its description is missing rather than empty),
#   detail_refused (optional: True when it failed because the host refuses this
#   run, and not because the req may have closed)
# Scrapers return None on an unrecoverable fetch failure and a (possibly empty)
# list otherwise, so the run summary can tell breakage from an empty board.
# ---------------------------------------------------------------------------

# Some boards put the workplace type where the location belongs; the real
# location is then in `offices` / "Job Posting Location" metadata.
WORKPLACE_LABELS = {'in-office', 'hybrid', 'distributed', 'remote', 'onsite',
                    'on-site', 'flexible', ''}

# Metadata fields that hold a place. Matching any name containing "location"
# read Dropbox's 'Career Page Allocation' ('Sales') and 'Location Cost Tier'
# ('Mid'), Anthropic's 'Location Type' and Fastly's 'Work Location Type'
# ('Hybrid') as locations.
GREENHOUSE_LOCATION_FIELDS = {
    'job posting location', 'job post location', 'primary location',
    'additional locations', 'additional job post location', 'office location',
    'careers page: location',
}


# Greenhouse, Lever, Ashby, Recruitee and Pinpoint hand back whatever apply
# link the tenant configured, and it becomes the row's Apply button. A board
# filed under the wrong employer, or a hijacked tenant, could send students to
# any domain, so the link must sit on the ATS's own host or on a host the
# company's companies.yml entry lists in `apply_hosts`.
VENDOR_APPLY_HOSTS = {
    'Greenhouse': ('greenhouse.io',),
    'Lever': ('lever.co',),
    'Ashby': ('ashbyhq.com',),
}


class _ApplyLinks:
    def __init__(self, label, vendor_hosts, apply_hosts=()):
        self.label = label
        self.vendor_hosts = tuple(vendor_hosts)
        self.apply_hosts = {h.lower() for h in apply_hosts or () if _valid_host(h)}
        self.refused = Counter()

    def _allowed(self, url):
        try:
            parts = urlparse(url)
        except ValueError:
            return False
        host = (parts.hostname or '').lower()
        # A userinfo, port or backslash can make a browser land on a host
        # other than the one urlparse reports.
        if (parts.scheme not in ('http', 'https') or parts.netloc.lower() != host
                or re.search(r'[\\\s]', url)):
            return False
        return host in self.apply_hosts or any(
            host == v or host.endswith(f'.{v}') for v in self.vendor_hosts)

    def pick(self, url, fallback):
        if isinstance(url, str) and url and self._allowed(url):
            return url
        if url:
            self.refused[_host_of(str(url)) or '?'] += 1
        return fallback

    def report(self):
        if self.refused:
            hosts = ', '.join(f'{_oneline(h)} x{n}' for h, n in sorted(self.refused.items()))
            print(f'  [{_oneline(self.label)}] apply link off the allowed hosts '
                  f'({hosts}), using the vendor URL')


def greenhouse_location(job):
    loc = (job.get('location') or {}).get('name', '') or ''
    label = loc.strip().lower()
    if label not in WORKPLACE_LABELS:
        return loc
    parts = [o.get('name') for o in job.get('offices') or [] if o.get('name')]
    for m in job.get('metadata') or []:
        if (isinstance(m, dict)
                and (m.get('name') or '').strip().lower() in GREENHOUSE_LOCATION_FIELDS):
            v = m.get('value')
            if isinstance(v, list):
                parts.extend(str(x) for x in v)
            elif v:
                parts.append(str(v))
    if label == 'remote':
        # 'Remote' is already a location, so only a part that names a place or
        # a remote scope may replace it. GuidePoint files its US-remote GPSU
        # internship under the office 'GuidePoint University (GPSU)', which
        # failed the US check. A part saying 'remote' stays so Bitwarden's
        # 'UK Remote' does not revert to a US 'Remote'.
        parts = [p for p in parts if 'remote' in p.lower() or is_us_location(p)
                 or _is_foreign_part(p)]
    return '; '.join(dict.fromkeys(parts)) if parts else loc


def scrape_greenhouse(company, slug, apply_hosts=()):
    url = f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true'
    data = fetch_json(url, label=f'{company} Greenhouse')
    if data is None:
        return None
    check_container(data, 'jobs', f'{company} Greenhouse')
    links = _ApplyLinks(f'{company} Greenhouse', VENDOR_APPLY_HOSTS['Greenhouse'], apply_hosts)
    jobs = []
    for job in data.get('jobs', []):
        jobs.append({
            'id': f'greenhouse_{slug}_{job["id"]}',
            'company': company,
            'title': job.get('title', ''),
            'location': greenhouse_location(job),
            # The /jobs/<id> shape keeps job_fingerprint on the same req id
            # that gh_jid carries in an employer-hosted link.
            'url': links.pick(job.get('absolute_url', ''),
                              f'https://job-boards.greenhouse.io/{slug}/jobs/{job["id"]}'),
            'board': 'Greenhouse',
            # The Job Board API escapes `content` once more than the posting's
            # HTML, and strip_html unescapes once, so '5+&nbsp;years' and
            # 'U.S.&nbsp;citizen' reached the experience and clearance rules as
            # literal entities and a 5-year req passed as early career.
            'description': html.unescape(job.get('content') or ''),
        })
    links.report()
    return jobs


# An ATS label naming the intern track: Lever's commitment 'Internship', Jibe
# tenants' custom fields (APL's tags9 'Internship', PNNL's tags2 'University
# Internships', Exelon's category 'Intern/Co-Op'). The word boundary keeps
# 'International' and 'Internal Transfer Eligible' out.
_INTERN_LABEL_RE = re.compile(r'\bintern(?:ships?|s)?\b', re.IGNORECASE)


def scrape_lever(company, slug, apply_hosts=()):
    url = f'https://api.lever.co/v0/postings/{slug}?mode=json'
    data = fetch_json(url, label=f'{company} Lever')
    if data is None:
        return None
    links = _ApplyLinks(f'{company} Lever', VENDOR_APPLY_HOSTS['Lever'], apply_hosts)
    jobs = []
    for job in data:
        cats = job.get('categories') or {}
        # `location` and `country` describe the primary site only. Saviynt
        # files a Vancouver + Milpitas req under country CA, and Shield AI
        # lists 'Wichita Metro Area' first with six US sites behind it in
        # `allLocations`.
        sites = [cats.get('location') or '']
        sites += [x for x in cats.get('allLocations') or [] if isinstance(x, str)]
        location = '; '.join(dict.fromkeys(x.strip() for x in sites if x and x.strip()))
        country = job.get('country', '')
        # A bare 'Remote' reads as US, so a GB req at 'Remote' was kept as
        # Remote (US). Under a foreign country only a named US site counts.
        if country and country.upper() != 'US' and not any(
                is_us_location(p) and not _is_bare_remote(p)
                for p in LOCATION_SPLIT_RE.split(location) if p.strip()):
            continue
        # Lever's commitment category ("Internship", "Intern") flags intern
        # reqs whose titles omit the word.
        commitment = cats.get('commitment') or ''
        jobs.append({
            'id': f'lever_{slug}_{job["id"]}',
            'company': company,
            'title': job.get('text', ''),
            'location': location,
            'url': links.pick(job.get('hostedUrl', ''),
                              f'https://jobs.lever.co/{slug}/{job["id"]}'),
            'board': 'Lever',
            'description': _lever_description(job),
            'intern_hint': bool(_INTERN_LABEL_RE.search(commitment)),
        })
    links.report()
    return jobs


def _lever_description(job):
    # descriptionPlain is only the intro. The requirement bullets live in
    # `lists`, so Immuta 'Software Engineer II (Marketplace)' hid its "3 to 5
    # years" from the experience gate. Headings stay so the gate can tell a
    # REQUIRED list from a PREFERRED one.
    parts = [job.get('descriptionPlain') or '']
    for section in job.get('lists') or []:
        if not isinstance(section, dict):
            continue
        heading = (section.get('text') or '').strip()
        body = strip_html(section.get('content') or '').strip()
        if heading or body:
            parts.append(f'{heading}\n{body}'.strip())
    return '\n\n'.join(p for p in parts if p.strip())


def scrape_ashby(company, slug, apply_hosts=()):
    url = f'https://api.ashbyhq.com/posting-api/job-board/{slug}'
    data = fetch_json(url, label=f'{company} Ashby')
    if data is None:
        return None
    if isinstance(data, dict) and 'jobs' not in data and 'jobPostings' not in data:
        check_container(data, 'jobs', f'{company} Ashby')
    links = _ApplyLinks(f'{company} Ashby', VENDOR_APPLY_HOSTS['Ashby'], apply_hosts)
    jobs = []
    for job in data.get('jobs') or data.get('jobPostings') or []:
        if job.get('isListed') is False:
            continue
        locations = [_ashby_place(job.get('location', '') or job.get('locationName', ''),
                                  job.get('address'))]
        locations += [_ashby_place(s.get('location', ''), s.get('address'))
                      for s in job.get('secondaryLocations') or [] if isinstance(s, dict)]
        location = '; '.join(dict.fromkeys(x for x in locations if x))
        apply_url = links.pick(job.get('jobUrl', '') or job.get('applyUrl', ''),
                               f'https://jobs.ashbyhq.com/{slug}/{job.get("id", "")}')
        jobs.append({
            'id': f'ashby_{slug}_{job["id"]}',
            'company': company,
            'title': job.get('title', ''),
            'location': location,
            'url': apply_url,
            'board': 'Ashby',
            'description': job.get('descriptionPlain', ''),
            'intern_hint': job.get('employmentType', '') == 'Intern',
        })
    links.report()
    return jobs


US_COUNTRY_NAMES = {'us', 'usa', 'united states', 'united states of america'}


def _ashby_place(label, address):
    # Boards name a site however they like: bare 'San Mateo', 'Ann Arbor' or
    # 'Oakland', or 'North America', all of which fail the US check, while
    # the structured address beside them says United States. 105 postings
    # across the Ashby boards read that way. The label wins whenever it
    # already reads as US, except a bare 'Remote', which names no country:
    # beside a Toronto address it is 'Remote (Canada)', not Remote (US). A US
    # one is scoped too, or a posting remote in both read 'Remote; Remote
    # (Canada)', and a bare Remote beside a foreign place reads as foreign.
    postal = (address or {}).get('postalAddress') or {}
    country = (postal.get('addressCountry') or '').strip()
    if label and country and _is_bare_remote(label):
        if country.lower() in US_COUNTRY_NAMES:
            country = 'United States'
        return f'{label.strip()} ({country})'
    if label and is_us_location(label):
        return label
    if country.lower() not in US_COUNTRY_NAMES:
        return label
    city = (postal.get('addressLocality') or '').strip()
    region = (postal.get('addressRegion') or '').strip()
    if label and label.strip().lower() != city.lower():
        # A scope label is not the address, which is often the head office:
        # WorkOS's 'United States & Canada' roles carry San Francisco, so
        # the scope stays and only the country is added. For the same reason
        # an 'EMEA' or 'London, UK' label beside that address is not in the US.
        # The address's own city is not that foreign place: 'Vienna, VA
        # (Hybrid)' at a Vienna, Virginia address fails the US check only for
        # its tag, and 'Vienna' read as Austria.
        rest = re.sub(rf'\b{re.escape(city)}\b', '', label, flags=re.IGNORECASE) if city else label
        if _is_foreign_part(rest) and not US_TOKEN_RE.search(label.lower()):
            return label
        return f'{label}; United States'
    if not region or region.lower() in US_COUNTRY_NAMES:
        # 'San Mateo, United States' normalizes back to the bare city.
        return 'United States'
    region = US_STATE_ABBRS.get(region.lower(), region)
    return ', '.join(p for p in (city, region) if p)


def scrape_smartrecruiters(company, identifier, security_company=False):
    url = f'https://api.smartrecruiters.com/v1/companies/{identifier}/postings'
    limit = 100
    params = {'limit': limit, 'offset': 0}
    jobs = []
    # Cleared when a page fails or MAX_PAGES runs out, as in scrape_workday:
    # a sweep cut short used to come back as a plain list, so
    # retire_vanished_listings read the reqs past the cut as closed.
    complete = True
    for _page in range(MAX_PAGES):
        data = fetch_json(url, params=params, label=f'{company} SmartRecruiters')
        if data is None:
            complete = False
            break
        content = data.get('content', [])
        if not content:
            break
        for job in content:
            loc = job.get('location') or {}
            # `remote` says nothing about the country: Sectigo's remote
            # 'Software Engineer (Java)' is in Iasi, Romania and its remote
            # 'Network Engineer' in Manchester, and both were stored as
            # Remote (US).
            if (loc.get('country') or '').lower() != 'us':
                continue
            city = loc.get('city', '')
            region = loc.get('region', '')
            if loc.get('remote'):
                location = 'Remote (US)'
            elif city and region:
                location = f'{city}, {region}'
            else:
                location = city or 'United States'
            job_id = job.get('id', '')
            jobs.append({
                'id': f'smartrecruiters_{identifier}_{job_id}',
                'company': company,
                'title': job.get('name', ''),
                'location': location,
                'url': f'https://jobs.smartrecruiters.com/{identifier}/{job_id}',
                'board': 'SmartRecruiters',
            })
        total = data.get('totalFound')
        params['offset'] += len(content)
        # Stop on a short page (end of list) or once we've fetched `total`. A
        # missing `total` is NOT treated as 0, so a full first page keeps
        # paging instead of silently truncating.
        if len(content) < limit or (total is not None and params['offset'] >= total):
            break
        time.sleep(0.3)
    else:
        complete = False

    if not complete and not jobs:
        return None
    if not complete:
        for job in jobs:
            job['partial_sweep'] = True

    # The postings list carries no description, so Kudelski 'Network Support
    # Engineer I/II' passed the experience gate on its title while the posting
    # asks for 2 to 3 years. Candidates are judged under the company's own
    # flag: judged as a security company, LLNL spent its cap on generic
    # intern titles that evaluate_job rejects anyway.
    for job in _detail_queue(jobs, security_company, SMARTRECRUITERS_DETAIL_CAP):
        description = fetch_smartrecruiters_description(
            f'{url}/{job["id"].rsplit("_", 1)[-1]}', label=f'{company} SmartRecruiters')
        if description is None:
            job['detail_failed'] = True
        elif description:
            job['description'] = description
        time.sleep(0.3)
    return jobs


# Detail requests per SmartRecruiters board per run, as ORACLE_DETAIL_CAP.
SMARTRECRUITERS_DETAIL_CAP = 30


def fetch_smartrecruiters_description(url, label=''):
    """Return a posting's jobAd sections as one body, or None on a failed fetch."""
    data = fetch_json(url, label=label)
    if data is None:
        return None
    sections = (data.get('jobAd') or {}).get('sections') or {}
    parts = []
    for section in sections.values():
        if not isinstance(section, dict):
            continue
        text = (section.get('text') or '').strip()
        if text:
            parts.append(f'<h3>{section.get("title") or ""}</h3>{text}')
    return '\n'.join(parts)


def _workable_part(city, region, country, code):
    place = [p.strip() for p in (city, region) if p and p.strip()]
    if code == 'US':
        return ', '.join(place)
    # A foreign part keeps its country so the US filter can reject it: "Attica"
    # alone says nothing about Greece.
    return ', '.join(place + [country or code])


def workable_location(job):
    """Build a location from the widget API's `locations[]` and flat fields.

    The widget API has no `location` object. Each posting carries flat `city`,
    `state`, `country` (a full name) and `telecommuting`, plus `locations[]`
    with a `countryCode` per site. Reading a `location` key that does not
    exist gave every Workable posting a blank location, so none ever passed
    the US filter (Trail of Bits 'Security Engineer I, Application Security').
    """
    sites = [(s.get('city'), s.get('region'), s.get('country'),
              (s.get('countryCode') or '').upper())
             for s in job.get('locations') or []
             if isinstance(s, dict) and not s.get('hidden')]
    if not sites:
        country = job.get('country') or ''
        code = 'US' if country.strip().lower() in ('united states', 'us', 'usa') else country
        sites = [(job.get('city'), job.get('state'), country, code)]
    parts = [(site[3], _workable_part(*site)) for site in sites]
    us = any(code == 'US' for code, _ in parts)
    names = [part for _, part in parts if part]
    if us and job.get('telecommuting'):
        names.append('Remote (US)')
    elif us and not any(part for code, part in parts if code == 'US'):
        names.append('United States')
    return '; '.join(dict.fromkeys(names))


def scrape_workable(company, slug):
    # details=true adds each posting's description to the same response.
    url = f'https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true'
    data = fetch_json(url, label=f'{company} Workable')
    if data is None:
        return None
    check_container(data, 'jobs', f'{company} Workable')
    jobs = {}
    for job in data.get('jobs', []):
        job_id = job.get('shortcode', job.get('id', ''))
        # The widget lists a req once per site under one shortcode: Saalex
        # 'Cybersecurity Engineer I' came back for Tidewater, VA and again for
        # San Diego, CA, and URL dedup kept the first alone.
        held = jobs.get(job_id)
        if held:
            parts = f"{held['location']}; {workable_location(job)}".split('; ')
            held['location'] = '; '.join(dict.fromkeys(p for p in parts if p))
            continue
        jobs[job_id] = {
            'id': f'workable_{slug}_{job_id}',
            'company': company,
            'title': job.get('title', ''),
            'location': workable_location(job),
            'url': f'https://apply.workable.com/{slug}/j/{job_id}/',
            'board': 'Workable',
            'description': job.get('description', ''),
        }
    return list(jobs.values())


def scrape_recruitee(company, slug, apply_hosts=()):
    if not _valid_slug(slug):
        print(f'  [{_oneline(company)}] invalid recruitee slug {slug!r} — skipping')
        return None
    url = f'https://{slug}.recruitee.com/api/offers/'
    data = fetch_json(url, label=f'{company} Recruitee')
    if data is None:
        return None
    check_container(data, 'offers', f'{company} Recruitee')
    links = _ApplyLinks(f'{company} Recruitee', (f'{slug}.recruitee.com',), apply_hosts)
    jobs = []
    for job in data.get('offers', []):
        location = recruitee_location(job)
        if not location:
            continue
        job_id = str(job.get('id', ''))
        offer = job.get('slug')
        offer = offer if isinstance(offer, str) and _valid_slug(offer) else job_id
        jobs.append({
            'id': f'recruitee_{slug}_{job_id}',
            'company': company,
            'title': job.get('title', ''),
            'location': location,
            'url': links.pick(job.get('careers_url', ''),
                              f'https://{slug}.recruitee.com/o/{offer}'),
            'board': 'Recruitee',
            # The requirements block holds the years bar, so reading neither
            # field kept every Recruitee posting out of the experience gate.
            'description': '\n'.join(filter(None, (job.get('description'),
                                                   job.get('requirements')))),
        })
    links.report()
    return jobs


def _recruitee_country(site):
    code = (site.get('country_code') or '').strip().upper()
    if code:
        return code
    name = (site.get('country') or '').strip().lower()
    return 'US' if name in ('us', 'usa', 'united states') else name


def _recruitee_part(site):
    city = (site.get('city') or '').strip()
    if _recruitee_country(site) == 'US':
        region = site.get('state_code') or site.get('state_name') or ''
        return ', '.join(p for p in (city, region.strip()) if p) or 'United States'
    # A foreign site keeps its country so the US filter can reject it.
    country = site.get('country') or site.get('country_code') or ''
    return ', '.join(p for p in (city, country.strip()) if p)


def recruitee_location(job):
    """Build a location from an offer's sites, or '' when none is in the US.

    The offers API has `state_code`, not the `province` this once read, so a US
    posting came out as a bare city ('Herndon') and failed the US check. And
    `remote` names no country: Aikido's remote Customer Success Engineers in
    Romania, Dubai and Sydney were stored as Remote (US).
    """
    if job.get('remote') and _recruitee_country(job) == 'US':
        return 'Remote (US)'
    sites = [s for s in job.get('locations') or [] if isinstance(s, dict)] or [job]
    if not any(_recruitee_country(s) == 'US' for s in sites):
        return ''
    return '; '.join(dict.fromkeys(p for p in map(_recruitee_part, sites) if p))


# Only a listed code reads as a country: any three leading capitals also put a
# US site named 'NYC Office' or 'ATL Office' abroad. A site whose code is
# missing here falls back to its city and province. Each country is named the
# way NON_US_RE reads it.
PINPOINT_FOREIGN_COUNTRIES = {
    'ARE': 'UAE', 'AUS': 'Australia', 'BEL': 'Belgium', 'CAN': 'Canada',
    'CHE': 'Switzerland', 'DEU': 'Germany', 'DNK': 'Denmark', 'ESP': 'Spain',
    'FRA': 'France', 'GBR': 'United Kingdom', 'HKG': 'Hong Kong', 'IND': 'India',
    'IRL': 'Ireland', 'ISR': 'Israel', 'ITA': 'Italy', 'JPN': 'Japan',
    'LTU': 'Lithuania', 'MEX': 'Mexico', 'NLD': 'Netherlands', 'NOR': 'Norway',
    'NZL': 'New Zealand', 'POL': 'Poland', 'PRT': 'Portugal', 'SGP': 'Singapore',
    'SWE': 'Sweden',
}


def scrape_pinpoint(company, slug, apply_hosts=()):
    if not _valid_slug(slug):
        print(f'  [{_oneline(company)}] invalid pinpoint slug {slug!r} — skipping')
        return None
    url = f'https://{slug}.pinpointhq.com/postings.json'
    data = fetch_json(url, label=f'{company} Pinpoint')
    if data is None:
        return None
    check_container(data, 'data', f'{company} Pinpoint')
    links = _ApplyLinks(f'{company} Pinpoint', (f'{slug}.pinpointhq.com',), apply_hosts)
    jobs = []
    for job in data.get('data', []):
        loc = job.get('location') or {}
        name = (loc.get('name') or '').strip()
        # location.name leads with the site's ISO-3 country ('GBR Cambridge',
        # 'USA Remote - Central Time'), which city and province leave out: an
        # NCC Group site at 'Cambridge, Cambridgeshire' read as Massachusetts.
        # A foreign site keeps its country, as in _recruitee_part: a blank
        # location is no evidence to the stored-row pass, so a row stored at
        # that site before stayed open while its posting was live.
        code = re.match(r'([A-Z]{3})\b', name)
        if code and code.group(1) in PINPOINT_FOREIGN_COUNTRIES:
            location = ', '.join(p for p in (loc.get('city'), loc.get('province'),
                                             PINPOINT_FOREIGN_COUNTRIES[code.group(1)]) if p)
        # Pinpoint marks a Manchester-based home worker 'remote' too (NCC Group
        # 'Associate SOC Analyst'), so only a USA location name reads as US.
        elif job.get('workplace_type') == 'remote' and name.upper().startswith('USA'):
            location = 'Remote'
        else:
            location = ', '.join(p for p in (loc.get('city'), loc.get('province')) if p)
        job_id = str(job.get('id', ''))
        # The page path carries the posting's uuid, which job_fingerprint
        # reads; /postings/<numeric id> is a 404.
        path = job.get('path')
        path = path if _safe_path(path) else f'/postings/{job_id}'
        jobs.append({
            'id': f'pinpoint_{slug}_{job_id}',
            'company': company,
            'title': job.get('title', ''),
            'location': location,
            'url': links.pick(job.get('url', ''), f'https://{slug}.pinpointhq.com{path}'),
            'board': 'Pinpoint',
            # The requirement sections sit beside the intro, as Recruitee's do,
            # so a years floor in skills_knowledge_expertise never reached the
            # experience gate. 'benefits' stays out: service-year perks could
            # read as a floor.
            'description': '\n'.join(filter(None, (job.get('description'),
                                                   job.get('key_responsibilities'),
                                                   job.get('skills_knowledge_expertise')))),
        })
    links.report()
    return jobs


# Most tenants hide a multi-site req behind "N Locations"; Motorola lists its
# first site and a trailing "More..." ("Chicago, IL, More...") instead.
MULTI_LOCATION_RE = re.compile(r'^\d+ locations$|(?:^|[\s,])more\.{3}$', re.IGNORECASE)

# Search results are relevance-ranked, so student cyber titles sit near the top.
# Paging every term to the end reached 227 title candidates across 73 tenants
# in 3,243 pages and pushed a full dry run past 14 minutes; 15 pages reach 197
# of them in 1,551. Most of what lies deeper is Palo Alto Networks reposting
# 'Associate Systems Engineer'. A sweep that stops here is flagged partial, and
# retire_vanished_listings asks the detail endpoint about its missing rows.
WORKDAY_MAX_PAGES = 15

# What each search term costs and finds, per tenant, for the run summary.
# Workday was four fifths of a scrape in November 2026 and 42 tenants hit the
# page cap every run, and nothing showed which terms paid for it: a term whose
# title candidates every other term also returns can be dropped without losing
# a row. Keyed by board label and written once per sweep, so the worker
# threads never share an entry.
_workday_terms = {}
# DESCRIBED_FILE as this run found it and has added to it. main() fills it.
_described = {}

_POSTED_RE = re.compile(r'\bposted\s+(today|yesterday|(\d+)\+?\s+days?\s+ago)', re.IGNORECASE)


def _posted_age(text):
    m = _POSTED_RE.search(text or '')
    if not m:
        return None
    if m.group(2):
        return int(m.group(2))
    return 0 if m.group(1).lower() == 'today' else 1


def _result_order(ages):
    # The code has said both that cxs ranks by relevance and that it sorts by
    # date, and which one decides what the page cap cuts off. Newest first
    # leaves ages non-decreasing down the result list.
    ages = [a for a in ages if a is not None]
    if len(set(ages)) < 2:
        return None
    return 'date' if ages == sorted(ages) else 'other'


def _record_workday_terms(label, term_stats, path_terms, candidates):
    stats = {}
    for term, stat in term_stats.items():
        found = [p for p in candidates if term in path_terms[p]]
        stats[term] = {
            **{k: v for k, v in stat.items() if k != 'ages'},
            'candidates': len(found),
            'only_here': sum(1 for p in found if len(path_terms[p]) == 1),
            'order': _result_order(stat['ages']),
        }
    _workday_terms[label] = stats


def report_workday_terms(terms_by_board):
    """Summarise what each Workday search term cost and found this run.

    `terms_by_board` maps a board label to its per-term stats from
    `scrape_workday`. Returns the run-summary lines and prints one
    `WORKDAY_TERMS` JSON line holding every board's stats, so a week of runs
    can be read back from the job logs.
    """
    if not terms_by_board:
        return []
    totals = {}
    for stats in terms_by_board.values():
        for term, stat in stats.items():
            row = totals.setdefault(term, {
                'opt_in': stat['opt_in'], 'tenants': 0, 'requests': 0, 'seconds': 0.0,
                'postings': 0, 'candidates': 0, 'only_here': 0, 'capped': 0,
                'date': 0, 'ordered': 0})
            row['tenants'] += 1
            for key in ('requests', 'seconds', 'postings', 'candidates', 'only_here'):
                row[key] += stat[key]
            row['capped'] += stat['capped']
            row['date'] += stat['order'] == 'date'
            row['ordered'] += stat['order'] is not None
    requests_total = sum(row['requests'] for row in totals.values())
    lines = [
        '', f'<details><summary>Workday search terms ({len(terms_by_board)} tenants, '
            f'{requests_total} search requests)</summary>', '',
        'Summed over tenants. **Candidates** are postings whose title passes the cyber '
        'title rules; **only here** counts those no other term returned at the same '
        'tenant, what dropping the term would lose. **Capped** tenants hit the '
        f'{WORKDAY_MAX_PAGES}-page cap on the term. **Seconds** add up the tenants\' '
        'sweeps, which run in parallel. **Newest first** counts the tenants '
        'whose results came back in date order, of those whose order could be read.', '',
        '| Term | Tenants | Requests | Seconds | Postings | Candidates | Only here '
        '| Capped | Newest first |',
        '|---|--:|--:|--:|--:|--:|--:|--:|--:|',
    ]
    ordered = sorted(totals.items(), key=lambda item: item[1]['opt_in'])
    for term, row in ordered:
        name = f'`{_oneline(term)}`' + (' (opt-in)' if row['opt_in'] else '')
        lines.append(f'| {name} | {row["tenants"]} | {row["requests"]} | '
                     f'{row["seconds"]:.0f} | {row["postings"]} | {row["candidates"]} | '
                     f'{row["only_here"]} | {row["capped"]} | '
                     f'{row["date"]}/{row["ordered"]} |')
    lines += ['', '</details>']
    print('WORKDAY_TERMS ' + json.dumps(terms_by_board, sort_keys=True))
    return lines


def _is_flat_title(title):
    return classify_level(title) is None and not AI_CATEGORY_RE.search(fold_title(title))


def _wants_detail(title, location, security_company):
    if is_rejected_title(title) or not is_cyber_title(title, security_company):
        return False
    # Leveled candidates need the description, since the experience gate in
    # evaluate_job runs on every level; AI flat titles need it for the same
    # reason.
    if not _is_flat_title(title):
        return True
    # judge_job levels a flat security title from its description alone, a
    # rule that reached only the boards that send every description: SAIC 'PKI
    # Engineer' asks for "Bachelors and two (2) years or more experience" and
    # BAE Systems 'Cyber Defense Full Stack Engineer' for a degree "and 2-4
    # years", and neither was ever read. A site listed abroad fails the
    # location gate whatever the body says, so it costs no request.
    return takes_flat_path(title) and is_us_location(location)


def _detail_queue(jobs, security_company, cap):
    wanted = [job for job in jobs
              if _wants_detail(job['title'], job['location'], security_company)]
    # Leveled and AI titles keep first call on a capped board, each tier in
    # feed order: flat titles outnumber them and few qualify, so in feed
    # order they would spend the cap a leveled req needs.
    return sorted(wanted, key=lambda job: _is_flat_title(job['title']))[:cap]


def fetch_workday_detail(cxs_root, path, wd_headers, label=''):
    """Fetch a posting's real locations and description (list view hides both)."""
    data = fetch_json(f'{cxs_root}{path}', headers=wd_headers, label=label)
    if data is None:
        return None, ''
    info = data.get('jobPostingInfo', {})
    locations = [info.get('location', '')]
    locations += info.get('additionalLocations', []) or []
    location = '; '.join(dict.fromkeys(x for x in locations if x))
    return location, info.get('jobDescription', '')


_WORKDAY_JOB_URL_RE = re.compile(
    r'^https://([A-Za-z0-9_-]+)\.(wd\d+)\.myworkdayjobs\.com/'
    r'(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)(/job/[^?#]+)')


def workday_posting(url):
    """Ask Workday's detail endpoint about one posting.

    Returns (state, info). `state` is 'live', 'gone', or None when the answer
    says nothing. The public job page answers 200 even after a req closes, but
    the cxs detail endpoint does not: a live req is 200 with canApply, a closed
    one 403 with errorCode S22 (Nightwing JR102051, RTX 01870858), an unknown
    path 404 with S21. `info` is the live posting's `jobPostingInfo` (title,
    location, additionalLocations, jobDescription), else None, so a row past a
    capped sweep can be re-judged off the same request.
    """
    m = _WORKDAY_JOB_URL_RE.match(url or '')
    if not m:
        return None, None
    tenant, instance, board, path = m.groups()
    api = f'https://{tenant}.{instance}.myworkdayjobs.com/wday/cxs/{tenant}/{board}{path}'
    label = f'Workday detail {tenant}'
    if _host_skipped(api):
        return None, None
    try:
        with _session().get(api, headers={'Accept': 'application/json'},
                            timeout=REQUEST_TIMEOUT, stream=True) as resp:
            if _left_host(api, resp, label):
                return None, None
            # One refusal ends the probes for this tenant: each missing row
            # would otherwise draw its own.
            if _is_bot_check(resp) or resp.status_code == 429:
                _mark_refused(api, label, f'HTTP {resp.status_code} (refused)')
                return None, None
            raw = _read_capped(resp, label)
        body = json.loads(raw) if raw is not None else None
    except (requests.RequestException, ValueError):
        return None, None
    # A JSON null or list body raised AttributeError out of the vanished pass
    # and took the whole scrape down with it.
    if not isinstance(body, dict):
        return None, None
    if resp.status_code == 200:
        info = body.get('jobPostingInfo')
        info = info if isinstance(info, dict) else {}
        if info.get('canApply') is False:
            return 'gone', None
        return 'live', info
    if resp.status_code in (403, 404) and body.get('errorCode') in ('S21', 'S22'):
        return 'gone', None
    return None, None


def workday_posting_state(url):
    """Return only the 'live', 'gone' or None state from `workday_posting`."""
    return workday_posting(url)[0]


def scrape_workday(company, tenant, instance, board, security_company=False,
                   extra_terms=None):
    if not _valid_slug(tenant) or not _valid_slug(instance):
        print(f'  [{_oneline(company)}] invalid workday tenant/instance — skipping')
        return None
    if board and not _valid_slug(board):
        print(f'  [{_oneline(company)}] invalid workday board {board!r} — skipping')
        return None
    if board:
        cxs_root = f'https://{tenant}.{instance}.myworkdayjobs.com/wday/cxs/{tenant}/{board}'
    else:
        cxs_root = f'https://{tenant}.{instance}.myworkdayjobs.com/wday/cxs/{tenant}'
    api_url = f'{cxs_root}/jobs'
    base_url = f'https://{tenant}.{instance}.myworkdayjobs.com'
    wd_headers = {**HEADERS, 'Content-Type': 'application/json',
                  'Accept': 'application/json'}

    # 'cloud engineer' finds the cloud roles the charter admits at any employer:
    # Cisco 'Cloud Engineer II', Northrop 'Associate Cloud Engineer'. cxs sorts
    # by date, so at Adobe and Capital One it passes the page cap and marks the
    # sweep partial, which sends retirement there to the detail endpoint.
    search_terms = ['cyber', 'security', 'cloud engineer', 'new grad', 'early career']
    if security_company:
        # A bare 'intern' sweep at a general employer pages through hundreds
        # of non-cyber intern reqs that is_cyber_title rejects anyway (cyber
        # interns already match 'cyber'/'security'). Only at pure-play
        # security companies do generic titles like "Software Engineer
        # Intern" count, so only there is the broad term worth the requests.
        search_terms += ['graduate', 'associate engineer', 'engineer i',
                         'intern']
    # Opt-in per-company terms (companies.yml `search_terms:`) for cohort-heavy
    # tenants whose GRC/identity/privacy roles avoid the 'cyber'/'security'
    # tokens; each term is a full paginated sweep, so only add where it pays.
    default_count = len(search_terms)
    if extra_terms:
        search_terms += [t for t in extra_terms if t not in search_terms]
    # cxs search matches description text too, so an opt-in term can find a
    # flat title whose level only the description states: Palo Alto Networks'
    # new-grad 'Software Engineer' reqs under 'earned recently'. Those hits
    # need the detail fetch that _wants_detail saves for leveled titles.
    opt_in_terms = set(search_terms[default_count:])
    opt_in_paths = set()

    limit = 20
    jobs = []
    seen_paths = set()
    any_ok = False
    # Cleared when a term hits the page cap or a page fails mid-sweep. Postings
    # past that point went unseen, so their absence says nothing about closure
    # and retire_vanished_listings must not judge this board this run.
    complete = True
    # Every term that returned a path, before the dedup, so a candidate only
    # one term finds can be told from one every term finds.
    path_terms = {}
    candidates = set()
    term_stats = {term: {'requests': 0, 'postings': 0, 'new': 0, 'total': None,
                         'capped': False, 'seconds': 0.0, 'ages': [],
                         'opt_in': term in opt_in_terms}
                  for term in search_terms}
    offsets = dict.fromkeys(search_terms, 0)
    by_path = {}
    queued = set()
    read_before = []

    # One page of every term, then the next page of each. A tenant behind the
    # bot check answers a few requests and refuses the rest: F5 gave three pages
    # of 'cyber' on 2026-12-22 and was never asked for 'new grad'. Results come
    # newest first, so the first page of each term holds what is new.
    #
    # A posting that has never given its description is asked for it before the
    # next search, since it cannot join the board without one. Read last, they
    # met a host that had already refused a search: Software Engineering
    # Institute 'AI Red Team Engineer' went unread for 35 scrapes, and its
    # description then turned it down. A description can be refused as well, as
    # Leidos 'Junior Cyber Analyst' was on 2026-12-25. One read on an earlier
    # run waits for the end, so each run gets to the next unread one, and that
    # Leidos role was on the board by 2026-12-28.
    running = list(search_terms)
    for page in range(WORKDAY_MAX_PAGES):
        for term in list(running):
            stat = term_stats[term]
            asked_at = time.monotonic()
            payload = {'appliedFacets': {}, 'limit': limit, 'offset': offsets[term],
                       'searchText': term}
            stat['requests'] += 1
            data = fetch_json(api_url, method='POST', json=payload,
                              headers=wd_headers,
                              label=f'{company} Workday "{term}"')
            stat['seconds'] += time.monotonic() - asked_at
            if data is None:
                complete = False
                running.remove(term)
                continue
            any_ok = True
            postings = data.get('jobPostings') or []
            if page == 0:
                # cxs reports `total` on the first page only and 0 after it
                # (Leidos 'security': 1662 at offset 0, 0 at offset 20). Re-read
                # per page, it stopped every term after 40 postings and hid
                # Booz Allen's 2027 Summer Games cyber interns at position 93.
                stat['total'] = data.get('total')
            stat['postings'] += len(postings)
            for job in postings:
                path = job.get('externalPath', '')
                stat['ages'].append(_posted_age(job.get('postedOn')))
                if path and _safe_path(path):
                    if path not in path_terms:
                        path_terms[path] = set()
                        title = job.get('title', '')
                        if is_cyber_title(title, security_company) and not is_rejected_title(title):
                            candidates.add(path)
                    path_terms[path].add(term)
                # Marked before the dedup, since an earlier term may have
                # listed the same req.
                if path and term in opt_in_terms:
                    opt_in_paths.add(path)
                if not path or path in seen_paths:
                    continue
                # Appended to the tenant host for both the job page and the
                # detail fetch, so a path that could name another host is
                # dropped rather than linked.
                if not _safe_path(path):
                    print(f'  [{_oneline(company)}] unsafe workday path '
                          f'{_oneline(repr(path))}, skipping')
                    continue
                seen_paths.add(path)
                stat['new'] += 1
                # Job pages 404 without the board segment in the URL.
                public_root = f'{base_url}/{board}' if board else base_url
                by_path[path] = {
                    'id': f'workday_{tenant}_{path}',
                    'company': company,
                    'title': job.get('title', ''),
                    'location': job.get('locationsText', ''),
                    'url': f'{public_root}{path}',
                    'board': 'Workday',
                }
                jobs.append(by_path[path])
            unread = []
            for path in dict.fromkeys(job.get('externalPath', '') for job in postings):
                if (path in by_path and path not in queued
                        and _wants_workday_detail(by_path[path], security_company,
                                                  path in opt_in_paths)):
                    queued.add(path)
                    read_on = _described.get(posting_key('Workday', by_path[path]['url']))
                    if read_on:
                        read_before.append((read_on, path))
                    else:
                        unread.append(path)
            for path in unread:
                _add_workday_detail(by_path[path], cxs_root, path, wd_headers)
            offsets[term] += len(postings)
            # A short or empty page, the first page's `total`, or the page cap
            # ends the term, so a lying `total` can't run to the timeout.
            if len(postings) < limit or (stat['total'] and offsets[term] >= stat['total']):
                running.remove(term)
                continue
            time.sleep(0.3)
        if not running:
            break
    # Longest unread first, so a tenant that never answers them all rotates.
    for _, path in sorted(read_before, key=lambda pair: pair[0]):
        _add_workday_detail(by_path[path], cxs_root, path, wd_headers)
    for term in running:
        complete = False
        term_stats[term]['capped'] = True
    for stat in term_stats.values():
        stat['seconds'] = round(stat['seconds'], 1)

    # A board that never answered sent at most one request per term, or none
    # past a refused host, and the board health lines already name it.
    if any_ok:
        _record_workday_terms(getattr(_thread_local, 'board', None) or company,
                              term_stats, path_terms, candidates)

    # No page fetched at all -> a real failure, not an empty board. A sweep
    # that lost pages and found nothing is not proof of an empty board either.
    if not any_ok or (not complete and not jobs):
        return None
    if not complete:
        for job in jobs:
            job['partial_sweep'] = True
    return jobs


def _wants_workday_detail(job, security_company, opt_in):
    # The list view gives no description and hides multi-location postings
    # behind "N Locations". Fetch details for the few title-level candidates
    # so the US filter and clearance detection see real data.
    #
    # A flat security title is not read here, though 601 sat on Workday on
    # 2026-11-15 and 44 of them were early career. Workday answers 429 to
    # one address across tenants, and the sweep already runs near that
    # rate: 200 to 520 more detail requests a run (5, 30 or 50 per tenant,
    # paused 0.3 or 1 second) took a dry run from 4 to 7 search terms or
    # details lost to a 429 up to 27 to 34, most on tenants with no flat
    # title at all.
    title = job['title']
    if opt_in and is_cyber_title(title, security_company) and not is_rejected_title(title):
        return True
    return (_wants_detail(title, job['location'], security_company)
            and not _is_flat_title(title))


def _add_workday_detail(job, cxs_root, path, wd_headers):
    # Parsons and Accenture leave locationsText out of the list view, and a
    # blank location reads as non-US, so neither had ever had a row.
    needs_locations = (not job['location'].strip()
                       or MULTI_LOCATION_RE.search(job['location'].strip()))
    location, description = fetch_workday_detail(cxs_root, path, wd_headers,
                                                 label=f'{job["company"]} Workday')
    if location is None:
        job['detail_failed'] = True
        job['detail_refused'] = _host_of(cxs_root) in _refused_hosts
    else:
        _described[posting_key('Workday', job['url'])] = datetime.now().strftime('%Y-%m-%d')
    if needs_locations and location:
        job['location'] = location
    if description:
        job['description'] = description
    time.sleep(0.3)


# Detail requests per Oracle board per run. JPMorgan's CX_1001 lists 7,500
# reqs and today yields 7 candidates, SAIC 3; each detail call is a round trip.
ORACLE_DETAIL_CAP = 30


def fetch_oracle_description(host, site, req_id, label=''):
    """Return a req's external description and qualifications, or None on a failed fetch."""
    api = f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails'
    params = {'onlyData': 'true', 'finder': f'ById;Id="{req_id}",siteNumber={site}'}
    data = fetch_json(api, params=params, label=label)
    if data is None:
        return None
    items = data.get('items') or []
    if not items:
        return ''
    fields = (items[0].get('ExternalDescriptionStr'), items[0].get('ExternalQualificationsStr'))
    return '\n\n'.join(f for f in fields if f and f.strip())


def scrape_oracle(company, host, site, security_company=False):
    """Oracle Recruiting Cloud (Candidate Experience) public JSON API.

    `host` is the tenant host (e.g. 'company.fa.us2.oraclecloud.com'); `site`
    is the CE site number (e.g. 'CX_1'). Unlocks large enterprises/banks that
    run cyber-analyst new-grad programs but aren't on the other ATSs.
    """
    if not _valid_oracle_host(host) or not _valid_slug(site):
        print(f'  [{_oneline(company)}] invalid oracle host/site — skipping')
        return None
    api = f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions'
    limit = 200
    jobs = []
    offset = 0
    complete = True
    for _page in range(MAX_PAGES):
        finder = (f'findReqs;siteNumber={site},limit={limit},offset={offset},'
                  f'sortBy=POSTING_DATES_DESC')
        params = {'onlyData': 'true',
                  'expand': 'requisitionList.secondaryLocations',
                  'finder': finder}
        data = fetch_json(api, params=params, label=f'{company} Oracle')
        if data is None:
            if not jobs:
                return None
            complete = False
            break
        items = data.get('items') or []
        req_list = items[0].get('requisitionList', []) if items else []
        if not req_list:
            break
        for job in req_list:
            job_id = str(job.get('Id', ''))
            secondary = [s.get('Name', '') for s in job.get('secondaryLocations') or []]
            locations = [job.get('PrimaryLocation', '')] + secondary
            location = '; '.join(dict.fromkeys(x for x in locations if x))
            jobs.append({
                # Amex and Honeywell both post under site CX_1, so the site
                # alone does not scope a req id.
                'id': f'oracle_{host}_{site}_{job_id}',
                'company': company,
                'title': job.get('Title', ''),
                'location': location,
                'url': f'https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job_id}',
                'board': 'Oracle',
                '_req': job_id,
            })
        total = items[0].get('TotalJobsCount') if items else None
        offset += len(req_list)
        if len(req_list) < limit or (total is not None and offset >= total):
            break
        time.sleep(0.3)
    else:
        complete = False

    # The list view carries no description, so the experience gate and the
    # clearance flag saw only the title: SAIC 'Tier II or III ... IAM
    # Administrator' wants 5 years and 'Cyber Engineer Associate' a TS/SCI
    # with polygraph. Newest reqs come first, so the cap spends its requests
    # on the postings a student is most likely to still apply to. Judged as a
    # general employer, Fortinet never fetched 'Software Engineer I' and its
    # like, so they skipped the experience gate.
    for job in _detail_queue([job for job in jobs if job['_req']], security_company,
                             ORACLE_DETAIL_CAP):
        description = fetch_oracle_description(host, site, job['_req'],
                                               label=f'{company} Oracle')
        if description is None:
            job['detail_failed'] = True
        elif description:
            job['description'] = description
        time.sleep(0.3)
    for job in jobs:
        del job['_req']
        if not complete:
            job['partial_sweep'] = True
    return jobs


# Eightfold and Phenom search is fuzzy and relevance-ranked: Lockheed's
# 'security' query matches 3,039 postings led by badge and facility-security
# reps, and BAE's 'cyber' matches nearly its whole board. Cyber, intern and
# early-career titles rank near the top, so each term reads a bounded prefix
# instead of the whole feed.
# 'cloud engineer' reaches the cloud roles the charter admits at any employer:
# Microsoft 'Azure Advanced Cloud Engineer 2' and 'Cloud Network Engineer II'
# were in no other term's results.
EIGHTFOLD_TERMS = ('cyber', 'intern', 'early career', 'cloud engineer')
EIGHTFOLD_MAX_PAGES = 50
PHENOM_TERMS = ('cyber', 'intern', 'cloud engineer')
PHENOM_PAGE_SIZE = 50
PHENOM_MAX_PAGES = 4

# microsoft.eightfold.ai answers 429 with no Retry-After after about ten quick
# requests and clears within seconds, which fetch_json's short retries do not
# outlast.
RATE_LIMIT_DELAYS = (2, 4, 8, 16)
EIGHTFOLD_PAGE_DELAY = 0.5

# Lockheed tags each req with a hiring track. 'Experienced Professional' is its
# lateral-hire track and holds 'Associate Cyber Software Engineer' and 'Level 2
# DevSecOps Engineer' reqs whose titles read as early career.
EIGHTFOLD_LEVEL_FIELD = 'efcustomTextLevelofexperience'
EIGHTFOLD_EXPERIENCED_LEVELS = {'experienced professional'}


def _get_json_patiently(url, *, method='GET', label='', **kwargs):
    if _host_skipped(url):
        return None
    kwargs.setdefault('timeout', REQUEST_TIMEOUT)
    kwargs['stream'] = True
    for delay in (*RATE_LIMIT_DELAYS, None):
        try:
            resp = _session().request(method, url, **kwargs)
        except requests.exceptions.ConnectTimeout as e:
            # These delays outwait a rate limit. A host that has taken no
            # connection is not limiting us, and five tries cost four dead Jibe
            # hosts 350 seconds each, two thirds of the 2026-12-20 scrape.
            if delay is None or _host_of(url) not in _answered_hosts:
                print(f'  [{_oneline(label)}] request error: {_oneline(e)}')
                _mark_down(url, label)
                return None
            time.sleep(delay)
            continue
        except requests.RequestException as e:
            if delay is None:
                print(f'  [{_oneline(label)}] request error: {_oneline(e)}')
                return None
            time.sleep(delay)
            continue
        _answered_hosts.add(_host_of(url))
        with resp:
            if _left_host(url, resp, label):
                return None
            if _is_bot_check(resp):
                _mark_refused(url, label, f'HTTP {resp.status_code} (bot check)')
                return None
            if resp.status_code in (429, 503):
                if delay is None:
                    print(f'  [{_oneline(label)}] HTTP {resp.status_code} (rate limited)')
                    _mark_refused(url, label, 'still rate limited after retries')
                    return None
                time.sleep(delay)
                continue
            if resp.status_code != 200:
                print(f'  [{_oneline(label)}] HTTP {resp.status_code}')
                return None
            try:
                body = _read_capped(resp, label)
            except requests.RequestException as e:
                if delay is None:
                    print(f'  [{_oneline(label)}] request error: {_oneline(e)}')
                    return None
                time.sleep(delay)
                continue
            if body is None:
                return None
            try:
                return json.loads(body)
            except ValueError:
                print(f'  [{_oneline(label)}] non-JSON 200 response')
                return None
    return None


def _needs_detail(title, location, security_company):
    # The same candidate filter scrape_workday applies before its detail
    # fetch: only titles that can still pass evaluate_job are worth a request,
    # and those need the description for the experience gate.
    return _wants_detail(title, location, security_company)


_STATE_ONLY_RE = re.compile(r'^\s*[A-Z]{2}\s*,\s*[A-Z]{2}\s*$')


def _eightfold_locations(pos):
    # The standardized list is cleaner ('Orlando, FL, US' over Microsoft's
    # 'United States, Washington, Redmond') but sometimes drops the city:
    # Lockheed's Hanover and Annapolis Junction reqs read 'MD,US' there. The
    # two lists run in parallel, so a state-only entry takes its raw twin.
    std = pos.get('standardizedLocations') or []
    raw = pos.get('locations') or []
    if not std:
        return raw
    if len(std) == len(raw):
        return [r if isinstance(s, str) and _STATE_ONLY_RE.match(s) and r else s
                for s, r in zip(std, raw, strict=True)]
    return std


def scrape_eightfold(company, tenant, domain, security_company=False,
                     extra_terms=None):
    """Eightfold PCSX careers search (`<tenant>.eightfold.ai/careers`).

    Reads 10 US postings per page for each search term, skips reqs on the
    tenant's experienced-hire track, and fetches descriptions for title-level
    candidates so the experience gate can run.
    """
    if not _valid_slug(tenant) or not _valid_host(domain):
        print(f'  [{_oneline(company)}] invalid eightfold tenant/domain — skipping')
        return None
    root = f'https://{tenant}.eightfold.ai'
    headers = {**HEADERS, 'Accept': 'application/json'}
    terms = list(EIGHTFOLD_TERMS)
    if extra_terms:
        terms += [t for t in extra_terms if t not in terms]

    jobs = []
    seen_ids = set()
    any_ok = False
    # Cleared when a term hits the page cap or a page fails. Microsoft's
    # 'security' matches 970 postings against a 500 cap, and without the flag
    # retire_vanished_listings read the reqs past the cut as closed.
    complete = True
    for term in terms:
        start = 0
        for _page in range(EIGHTFOLD_MAX_PAGES):
            params = {'domain': domain, 'query': term, 'location': 'United States',
                      'start': start}
            data = _get_json_patiently(f'{root}/api/pcsx/search', params=params,
                                       headers=headers,
                                       label=f'{company} Eightfold "{term}"')
            if data is None:
                complete = False
                break
            any_ok = True
            page = data.get('data') if isinstance(data, dict) else None
            if not isinstance(page, dict):
                check_container(data, 'data', f'{company} Eightfold')
                break
            check_container(page, 'positions', f'{company} Eightfold')
            positions = page.get('positions') or []
            if not positions:
                break
            for pos in positions:
                pid = str(pos.get('id', ''))
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                levels = {str(v).strip().lower() for v in pos.get(EIGHTFOLD_LEVEL_FIELD) or []}
                if levels & EIGHTFOLD_EXPERIENCED_LEVELS:
                    continue
                locations = _eightfold_locations(pos)
                jobs.append({
                    'id': f'eightfold_{tenant}_{pid}',
                    'company': company,
                    'title': pos.get('name', ''),
                    'location': '; '.join(dict.fromkeys(x for x in locations if x)),
                    'url': f'{root}/careers/job/{pid}',
                    'board': 'Eightfold',
                    'ats_req': str(pos.get('atsJobId') or ''),
                })
            start += len(positions)
            total = page.get('count')
            if total is not None and start >= total:
                break
            time.sleep(EIGHTFOLD_PAGE_DELAY)
        else:
            complete = False

    if not any_ok or (not complete and not jobs):
        return None

    for job in jobs:
        if not complete:
            job['partial_sweep'] = True
        if not _needs_detail(job['title'], job['location'], security_company):
            continue
        pid = job['id'].rsplit('_', 1)[-1]
        data = _get_json_patiently(f'{root}/api/pcsx/position_details',
                                   params={'position_id': pid, 'domain': domain,
                                           'hl': 'en'},
                                   headers=headers, label=f'{company} Eightfold detail')
        if data is None:
            job['detail_failed'] = True
        detail = (data or {}).get('data') or {}
        if isinstance(detail, dict) and detail.get('jobDescription'):
            job['description'] = detail['jobDescription']
        time.sleep(EIGHTFOLD_PAGE_DELAY)
    return jobs


def _phenom_body(lang, country, **fields):
    return {'lang': lang, 'country': country, 'deviceType': 'desktop',
            'siteType': 'external', **fields}


def scrape_phenom(company, host, lang, country, security_company=False,
                  extra_terms=None):
    """Phenom People career sites, read through their `/widgets` search API.

    `lang` and `country` are the site's locale pair (MITRE `en_us`/`us`, BAE
    `en_global`/`global`); a wrong pair returns no jobs. Descriptions come from
    the same endpoint's jobDetail call, for title-level candidates only.
    """
    if not _valid_host(host) or not _valid_slug(lang) or not _valid_slug(country):
        print(f'  [{_oneline(company)}] invalid phenom host/lang/country — skipping')
        return None
    api = f'https://{host}/widgets'
    headers = {**HEADERS, 'Content-Type': 'application/json',
               'Accept': 'application/json'}
    locale_path = f'{country}/{lang.split("_")[0]}'
    terms = list(PHENOM_TERMS)
    if extra_terms:
        terms += [t for t in extra_terms if t not in terms]

    jobs = []
    seen_ids = set()
    any_ok = False
    # Cleared when a term hits the page cap or a page fails, as in
    # scrape_eightfold. BAE's 'cyber' matches 1,837 postings against 200.
    complete = True
    for term in terms:
        offset = 0
        for _page in range(PHENOM_MAX_PAGES):
            body = _phenom_body(lang, country, pageName='search-results',
                                ddoKey='refineSearch', keywords=term, jobs=True,
                                size=PHENOM_PAGE_SIZE, selected_fields={})
            body.update({'from': offset, 'global': True})
            data = _get_json_patiently(api, method='POST', json=body, headers=headers,
                                       label=f'{company} Phenom "{term}"')
            if data is None:
                complete = False
                break
            any_ok = True
            check_container(data, 'refineSearch', f'{company} Phenom')
            search = data.get('refineSearch') or {}
            postings = (search.get('data') or {}).get('jobs') or []
            if not postings:
                break
            for job in postings:
                job_id = str(job.get('jobId') or job.get('reqId') or '')
                if not _valid_slug(job_id) or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                locations = job.get('multi_location') or [job.get('location', '')]
                jobs.append({
                    'id': f'phenom_{host}_{job_id}',
                    'company': company,
                    'title': job.get('title', ''),
                    'location': '; '.join(dict.fromkeys(x for x in locations if x)),
                    'url': f'https://{host}/{locale_path}/job/{job_id}',
                    'board': 'Phenom',
                    'ats_req': job_id,
                    '_seq': job.get('jobSeqNo', ''),
                })
            offset += len(postings)
            total = search.get('totalHits')
            if len(postings) < PHENOM_PAGE_SIZE or (total is not None and offset >= total):
                break
            time.sleep(0.3)
        else:
            complete = False

    if not any_ok or (not complete and not jobs):
        return None

    for job in jobs:
        seq = job.pop('_seq', '')
        if not complete:
            job['partial_sweep'] = True
        if not _needs_detail(job['title'], job['location'], security_company):
            continue
        job_id = job['id'].rsplit('_', 1)[-1]
        body = _phenom_body(lang, country, pageName='job', ddoKey='jobDetail',
                            jobId=job_id, jobSeqNo=seq)
        data = _get_json_patiently(api, method='POST', json=body, headers=headers,
                                   label=f'{company} Phenom detail')
        if data is None:
            job['detail_failed'] = True
        detail = ((data or {}).get('jobDetail') or {}).get('data') or {}
        description = (detail.get('job') or {}).get('description', '')
        if description:
            job['description'] = description
        time.sleep(0.3)
    return jobs


_EIGHTFOLD_JOB_URL_RE = re.compile(
    r'^https://([A-Za-z0-9_-]+)\.eightfold\.ai/careers/job/(\d+)$')


def eightfold_posting_state(url):
    """Ask Eightfold's detail endpoint whether one posting has closed.

    Returns 'gone', or None when the answer says nothing. A closed or unknown
    req is 404 with the message 'Position not found' (Microsoft
    1970393556999315, 'Penetration Testing INTERN'), an open one 200. The
    endpoint needs no `domain`, which a stored row does not carry.

    A 200 is not read as 'live'. Every 200 seen was an open req, but a closed
    one answering 200 would then hold its row open for good, and a row left
    unanswered still retires after PARTIAL_VANISHED_DAYS.
    """
    m = _EIGHTFOLD_JOB_URL_RE.match(url or '')
    if not m:
        return None
    tenant, pid = m.groups()
    api = f'https://{tenant}.eightfold.ai/api/pcsx/position_details'
    label = f'Eightfold detail {tenant}'
    if _host_skipped(api):
        return None
    status, raw = None, None
    for delay in (*RATE_LIMIT_DELAYS, None):
        try:
            with _session().get(api, params={'position_id': pid, 'hl': 'en'},
                                headers={'Accept': 'application/json'},
                                timeout=REQUEST_TIMEOUT, stream=True) as resp:
                if _left_host(api, resp, label):
                    return None
                if _is_bot_check(resp):
                    _mark_refused(api, label, f'HTTP {resp.status_code} (bot check)')
                    return None
                status = resp.status_code
                raw = _read_capped(resp, label) if status == 404 else None
        except requests.RequestException:
            return None
        if status not in (429, 503) or delay is None:
            break
        time.sleep(delay)
    if status in (429, 503):
        _mark_refused(api, label, 'still rate limited after retries')
        return None
    time.sleep(EIGHTFOLD_PAGE_DELAY)
    if status != 404 or raw is None:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    # A bare 404 is what a renamed endpoint would answer for every row at once.
    error = body.get('error') if isinstance(body, dict) else None
    message = error.get('message') if isinstance(error, dict) else None
    return 'gone' if message == 'Position not found' else None


def phenom_posting_state(url):
    """Ask a Phenom careers site whether one job page has closed.

    Returns 'gone', or None when the answer says nothing. MITRE, BAE and
    Battelle answer 410 for a closed or unknown req (MITRE R117094, 'Cyber
    Defense Intern') and 200 for an open one. A 200 is not read as 'live',
    for the reason `eightfold_posting_state` gives, and a redirect is not
    followed, since it leaves the page the row links to.
    """
    if not (url or '').startswith('https://') or not _valid_host(_host_of(url)):
        return None
    if _host_skipped(url):
        return None
    try:
        with _session().get(url, timeout=REQUEST_TIMEOUT, stream=True,
                            allow_redirects=False) as resp:
            status = resp.status_code
            if _is_bot_check(resp) or status == 429:
                _mark_refused(url, 'Phenom job page', f'HTTP {status} (refused)')
                return None
    except requests.RequestException:
        return None
    time.sleep(0.3)
    return 'gone' if status in (404, 410) else None


# The platforms besides Workday that answer for one posting. Microsoft, MITRE
# and BAE are cut short every run, and on 2026-11-11 they showed 15 closed reqs
# as open, 12 of them for 13 days, each one already answering 404 or 410.
GONE_PROBES = {'Eightfold': eightfold_posting_state, 'Phenom': phenom_posting_state}


# Jibe search matches descriptions as well as titles, so these stay small:
# JHU APL answers 58 for 'cyber', 71 for 'cybersecurity' and 73 for 'intern',
# against 503 for 'security'. 'cyber' alone misses APL's '2027 Internship -
# Cybersecurity - Mission Engineering', which only the whole word matches.
JIBE_TERMS = ('cyber', 'cybersecurity', 'intern', 'cloud')
JIBE_PAGE_SIZE = 100
JIBE_MAX_PAGES = 5
# careers.jhuapl.edu, careers.pnnl.gov and jobs.exeloncorp.com all set
# crawl-delay: 5 in robots.txt.
JIBE_REQUEST_DELAY = 5


def _jibe_place(place):
    city, state = place.get('city') or '', place.get('state') or ''
    if city.isupper():
        city = city.title()
    # Exelon files DC as city 'Washington', state 'Washington, DC'.
    if city and state.startswith(f'{city},'):
        return state
    return ', '.join(p for p in (city, state) if p) or 'United States'


def _jibe_location(data):
    parts = []
    for place in (data, *(data.get('additional_locations') or [])):
        country = (place.get('country_code') or place.get('country') or '').upper()
        if country and country not in ('US', 'USA', 'UNITED STATES'):
            continue
        parts.append(_jibe_place(place))
    return '; '.join(dict.fromkeys(parts))


def _jibe_intern_hint(data):
    labels = [c.get('name', '') for c in data.get('categories') or [] if isinstance(c, dict)]
    for key, value in data.items():
        if key.startswith('tags') and isinstance(value, list):
            labels += [str(v) for v in value]
    return any(_INTERN_LABEL_RE.search(label) for label in labels)


def scrape_jibe(company, host, extra_terms=None):
    """iCIMS Jibe career sites, read through the site's own `/api/jobs` search.

    `host` is the branded careers host (careers.jhuapl.edu). Each search page
    already carries the full description, so there is no detail pass. A
    posting's link is the Jibe job page, since the payload's `apply_url` is an
    iCIMS login wall.
    """
    if not _valid_host(host):
        print(f'  [{_oneline(company)}] invalid jibe host {host!r}, skipping')
        return None
    api = f'https://{host}/api/jobs'
    headers = {**HEADERS, 'Accept': 'application/json'}
    terms = list(JIBE_TERMS)
    if extra_terms:
        terms += [t for t in extra_terms if t not in terms]

    jobs = []
    seen_ids = set()
    any_ok = False
    # Cleared when a page fails or a term hits the page cap, so
    # retire_vanished_listings gives a row missing from a cut-short sweep
    # PARTIAL_VANISHED_DAYS instead of VANISHED_DAYS.
    complete = True
    first_request = True
    for term in terms:
        for page in range(1, JIBE_MAX_PAGES + 1):
            if not first_request:
                time.sleep(JIBE_REQUEST_DELAY)
            first_request = False
            params = {'keywords': term, 'page': page, 'limit': JIBE_PAGE_SIZE}
            data = _get_json_patiently(api, params=params, headers=headers,
                                       label=f'{company} Jibe "{term}"')
            if data is None:
                complete = False
                break
            any_ok = True
            if not isinstance(data, dict):
                break
            check_container(data, 'jobs', f'{company} Jibe')
            postings = data.get('jobs') or []
            for posting in postings:
                info = (posting or {}).get('data') or {}
                slug = str(info.get('slug') or info.get('req_id') or '')
                if not _valid_slug(slug) or slug in seen_ids:
                    continue
                seen_ids.add(slug)
                location = _jibe_location(info)
                if not location:
                    continue
                jobs.append({
                    'id': f'jibe_{host}_{slug}',
                    'company': company,
                    'title': info.get('title', ''),
                    'location': location,
                    'url': f'https://{host}/jobs/{slug}',
                    'board': 'Jibe',
                    # Keeping only the first non-empty field dropped a years
                    # floor or clearance line filed under qualifications.
                    'description': '\n\n'.join(filter(None, (
                        info.get('description'), info.get('responsibilities'),
                        info.get('qualifications')))),
                    'intern_hint': _jibe_intern_hint(info),
                })
            total = data.get('totalCount')
            if len(postings) < JIBE_PAGE_SIZE or (total is not None
                                                 and page * JIBE_PAGE_SIZE >= total):
                break
        else:
            complete = False

    if not any_ok or (not complete and not jobs):
        return None
    if not complete:
        for job in jobs:
            job['partial_sweep'] = True
    return jobs


def _index_live_postings(raw_jobs, companies):
    by_fingerprint, by_url, by_key = {}, {}, {}

    def put(index, key, job):
        held = index.get(key)
        # Eightfold and Workday list one req under several search terms, and
        # only some copies carry the detail body; keep the one that does.
        if held is None or (not reader.has_description(held) and reader.has_description(job)):
            index[key] = job

    for job in raw_jobs:
        company = job.get('company', '')
        if company not in companies:
            continue
        fingerprint = job_fingerprint(company, job.get('board', ''), job.get('url', ''))
        if fingerprint:
            put(by_fingerprint, fingerprint, job)
        if job.get('url'):
            put(by_url, normalize_url(job['url']), job)
        put(by_key, listing_dedup_key(company, job.get('title', ''),
                                      normalize_location(job.get('location', ''))), job)
    return by_fingerprint, by_url, by_key


def _partial_boards(raw_jobs):
    return {(job.get('company', ''), job.get('board', ''))
            for job in raw_jobs if job.get('partial_sweep')}


def _needs_probe(entry, fingerprint, partial, failed_companies):
    # Only an open Workday row the sweep could have missed: one behind a
    # capped or broken sweep, which absence alone cannot judge.
    company = entry.get('company', '')
    return (fingerprint is not None and entry.get('source') == 'Workday'
            and bool(entry.get('url')) and not entry.get('closed')
            and ((company, 'Workday') in partial or company in failed_companies))


def _probed_posting(answer):
    state, info = answer
    if state != 'live' or not isinstance(info, dict):
        return None
    title = info.get('title')
    if not isinstance(title, str) or not title.strip():
        return None
    locations = [info.get('location')] + list(info.get('additionalLocations') or [])
    description = info.get('jobDescription')
    return {'title': title,
            'location': '; '.join(dict.fromkeys(x for x in locations
                                                if isinstance(x, str) and x)),
            'description': description if isinstance(description, str) else ''}


def reevaluate_stored_listings(listings, raw_jobs, sec_flags, probe=None,
                               failed_companies=frozenset()):
    """Re-judge stored rows against this run's copy of their live posting.

    Returns (kept, dropped, refreshed). `dropped` holds (row, reason) pairs,
    reason one of classify.JUDGE_REASONS; `refreshed` holds
    (row, field, old, new) for each changed `type`, `category` or `clearance`.

    Every run re-scrapes each live posting, so a stored row can go through the
    full `judge_job` pipeline on its live title, raw location and description,
    with the company's current `security_company` flag from `sec_flags`.
    Without this, a rule or flag change reached only rows inserted after it:
    Jumio kept a 'Research Engineer - Machine Learning & Robotics' new-grad row
    after losing the flag, ExtraHop 'Support Engineer I - UK' stayed Remote (US),
    and categories and 🇺🇸 flags froze at insert. A row is matched to its
    posting by `job_fingerprint`, then normalized URL. Only a row with no
    fingerprint falls back to the (company, role, location) dedup key: the key
    also fits a sibling req with the same title, and the capped RTX sweep that
    missed R100 but reached R200, which asks for 5+ years, deleted R100 while
    it was live.

    `probe` is `workday_posting` or a cached copy of it. The capped RTX, CVS and
    Northrop sweeps never reach some stored rows, so those rows were never
    re-judged: RTX 'Security Specialist II' sat open with NISPOM duties in its
    description. An open Workday row the sweep missed on a partial board, or
    at a company in `failed_companies`, is judged on the detail endpoint's
    answer instead, under the same guardrails.

    Guardrails, all in the keep direction:
      * only companies that returned postings this run are judged, and a row
        with no live match is kept, so a broken slug or a `--board` subset
        cannot erase rows;
      * Community rows carry a maintainer's judgment and are never judged;
      * a posting with no description (Workday and Oracle fetch detail only
        for candidate titles) is not evidence: a 'no-level' verdict, the one
        gate an empty body trips alone, keeps the row with its stored type, and
        `clearance` only turns on from the title;
      * a blank live location never fails the location gate, nor does
        Workday's list-view placeholder ("2 Locations") left behind by a
        failed detail fetch, though a live title placed abroad still drops;
      * intern rows stay interns: their level may come from an ATS hint, and
        the experience gate exempts them, as it does at insert.
    """
    healthy = {job.get('company', '') for job in raw_jobs}
    candidates = [e for e in listings
                  if e.get('source') != 'Community' and e.get('company', '') in healthy]
    if not candidates:
        return listings, [], []
    by_fingerprint, by_url, by_key = _index_live_postings(
        raw_jobs, {e.get('company', '') for e in candidates})
    partial = _partial_boards(raw_jobs)

    dropped, refreshed = [], []
    for entry in candidates:
        company, url = entry.get('company', ''), entry.get('url', '')
        fingerprint = job_fingerprint(company, entry.get('source', ''), url)
        job = ((by_fingerprint.get(fingerprint) if fingerprint else None)
               or (by_url.get(normalize_url(url)) if url else None))
        if job is None and fingerprint is None:
            job = by_key.get(listing_dedup_key(company, entry.get('role', ''),
                                               entry.get('location', '')))
        if (job is None and probe is not None
                and _needs_probe(entry, fingerprint, partial, failed_companies)):
            job = _probed_posting(probe(url))
        if job is None:
            continue
        described = reader.has_description(job)
        description = job.get('description', '') if described else ''
        was_intern = entry.get('type') == 'intern'
        verdict, reason = judge_job(
            job.get('title', ''), job.get('location', ''), description,
            sec_flags.get(company, False), job.get('intern_hint', False) or was_intern)
        if verdict is None:
            if reason == 'no-level' and not described:
                continue
            live_location = (job.get('location') or '').strip()
            # The waiver is for the location gate only: a live retitle to
            # Parsons' '...located at Ramstein AFB, Germany**' stayed open
            # behind a '2 Locations' placeholder.
            if (reason == 'non-us-location' and not title_places_abroad(job.get('title', ''))
                    and (not live_location or MULTI_LOCATION_RE.search(live_location))):
                continue
            dropped.append((entry, reason))
            continue
        level, category = verdict
        clearance = requires_clearance(job.get('title', ''), description)
        updates = [('category', category)]
        if not was_intern:
            updates.append(('type', level))
        if described or clearance:
            updates.append(('clearance', clearance))
        for field, new in updates:
            old = entry.get(field)
            if old != new:
                entry[field] = new
                refreshed.append((entry, field, old, new))
    gone = {id(e) for e, _ in dropped}
    kept = [e for e in listings if id(e) not in gone]
    return kept, dropped, refreshed


# A row is retired once its requisition has been missing from a healthy board
# for this many days. A full scrape runs twice daily, so this is at least 6
# consecutive misses: long enough to ride out one partial fetch of a paginated board, short
# enough that a student is not sent to a req that closed last week.
VANISHED_DAYS = 3

# Behind a sweep cut short by a page cap or a failed page, absence is weaker
# evidence, so a row waits this long instead unless its platform says the req
# is gone (Workday's probe, GONE_PROBES). A live req that ranking pushes past
# the cap is usually seen again within two weeks, and any sighting clears the
# streak; the revive path brings back one that reappears later. Holding such
# rows outright kept Microsoft 'Security Research INTERN' open a month after
# its req closed, since Microsoft's 'security' term matches 970 postings
# against a 500 cap every run, and the charter counts a dead row shown forever
# as worse than a live one hidden.
PARTIAL_VANISHED_DAYS = 14

# Per source, the part of an apply URL that identifies the requisition. Both a
# stored row and a freshly scraped posting are reduced through these, so the
# vanished check compares like with like without parsing the scraper's internal
# id format — which a stored row cannot rebuild anyway, since a company-hosted
# Greenhouse board keeps the board token out of the URL entirely.
_REQ_PATTERNS = {
    'Greenhouse': (r'/jobs/(\d+)',),
    'Lever': (r'/([0-9a-fA-F-]{36})',),
    'Ashby': (r'/([0-9a-fA-F-]{36})',),
    # Workday rewrites the location and title slugs of a live req
    # (/job/Chantilly-VA/X_R123 -> /job/Reston-VA/X_R123), which made the row
    # look vanished and let a duplicate in. The req id follows the first '_'
    # of the last segment, since a title slug never holds one and Arctic
    # Wolf's ids do ('Professional-Services-Engineer-1_R26_1068').
    'Workday': (r'/job/(?:.*/)?[^/_]*_([^/]+)$', r'(/job/.+)$'),
    'Oracle': (r'/job/(\d+)',),
    'Amazon Jobs': (r'/jobs/(\d+)',),
    'SmartRecruiters': (r'/(\d+)/?$',),
    'Workable': (r'/j/([0-9A-F]{8,})',),
    'Recruitee': (r'/o/([\w-]+)$',),
    'Pinpoint': (r'/postings/([0-9a-fA-F-]{36})',),
    'Eightfold': (r'/careers/job/(\d+)',),
    'Phenom': (r'/job/([A-Za-z0-9_-]+)$',),
    'Jibe': (r'/jobs/([A-Za-z0-9_-]+)$',),
}


def job_fingerprint(company, source, url):
    """Identify one requisition by the stable id inside its apply URL.

    Returns a (company, source, id) tuple, or None when the URL carries nothing
    recognizable. None is the safe answer: an unfingerprintable row is never
    judged by `retire_vanished_listings`, so an unfamiliar URL shape keeps a row
    rather than dropping it.

    Scoped by company because req ids are only unique within a board — two
    Greenhouse tenants can both number a posting 12345.
    """
    if not url or not source:
        return None
    try:
        parts = urlparse(url)
    except ValueError:
        return None
    # Greenhouse's company-hosted boards put the req id in gh_jid and leave the
    # path pointing at a generic careers page, so the query string wins there.
    if source == 'Greenhouse':
        jid = (parse_qs(parts.query).get('gh_jid') or [''])[0].strip()
        if jid:
            return (company, source, jid)
    # A Simplify link can point at any ATS, so the whole link is the req.
    if source == 'Simplify':
        return (company, source, normalize_url(url))
    for pattern in _REQ_PATTERNS.get(source, ()):
        match = re.search(pattern, parts.path)
        if match:
            return (company, source, match.group(1))
    return None


# A board silent this many runs in a row is treated as gone, which is twice
# VANISHED_DAYS at two runs a day. Lakera's board sat empty for 24 runs and
# Todyl's answered 404 for 12 while their open rows stayed on the board, since
# retirement only ever judged boards that returned something.
SILENT_BOARD_RUNS = 4 * VANISHED_DAYS

# A board whose host has not answered for this long has rows nothing can
# refresh or close: the vanished pass judges only companies that answered, and
# the link check skips a URL with a req id. Since 2026-11-16 Cloudflare has met
# GitHub's runners with a bot check on 110 Workday tenants, and 169 open rows,
# 68 of them internships, kept their apply links while the reqs behind them
# closed. A row closed here revives on the run the host answers with it again.
UNREACHABLE_DAYS = 14


def _labelled_board(label):
    name, _, rest = label.rpartition(' (')
    return name, rest.split('/', 1)[0].rstrip(')').lower()


def failed_board_companies(board_stats):
    """Return the companies with at least one FAILED or CRASHED board this run."""
    return {_labelled_board(b['label'])[0] for b in board_stats
            if b['status'] in ('FAILED', 'CRASHED')}


def _empty_runs(entry):
    # Entries written before `empty_runs` existed carry only `zero_runs`; every
    # board on a zero streak when it landed was a real empty, none failed.
    runs = entry.get('empty_runs')
    return entry.get('zero_runs', 0) if runs is None else runs


def long_silent_boards(board_stats, history):
    """Return the (company, ats) pairs silent for SILENT_BOARD_RUNS runs straight.

    `board_stats` is this run's per-board result and `history` the stored
    board baseline, so a `--board`/`--limit` run only judges what it fetched.
    A company with two boards on one ATS is silent only when both are.

    The streak is `empty_runs`, which only a real empty answer grows. Counting
    FAILED and CRASHED runs let a six-day IP ban or a scraper crash retire
    every row of a board at once, while the board still held them.
    """
    silent = {}
    for b in board_stats:
        board = _labelled_board(b['label'])
        streak = _empty_runs(history.get(b['label'])
                             or history.get(_legacy_label(b['label'])) or {})
        quiet = b['count'] == 0 and streak >= SILENT_BOARD_RUNS
        silent[board] = silent.get(board, True) and quiet
    return {key for key, is_silent in silent.items() if is_silent}


def unreachable_boards(board_stats, history, today):
    """Return the (company, ats) pairs whose boards have all failed for UNREACHABLE_DAYS.

    Read from `last_answered` in the stored baseline, which `board_health`
    stamps on every run a board answers, so a board a refused host or a dead
    tenant has failed since that date counts and a crash, which is the parser's
    fault, does not. A baseline entry written before the field existed carries
    no date until a run writes one, so its clock starts there. Like
    `long_silent_boards`, a company with two boards on one ATS is unreachable
    only when both are.
    """
    cutoff = datetime.strptime(today, '%Y-%m-%d').date() - timedelta(days=UNREACHABLE_DAYS)
    unreachable = {}
    for b in board_stats:
        board = _labelled_board(b['label'])
        entry = history.get(b['label']) or history.get(_legacy_label(b['label'])) or {}
        try:
            last = datetime.strptime(entry.get('last_answered') or '', '%Y-%m-%d').date()
        except ValueError:
            last = None
        gone = b['status'] == 'FAILED' and last is not None and last <= cutoff
        unreachable[board] = unreachable.get(board, True) and gone
    return {key for key, is_gone in unreachable.items() if is_gone}


def stamp_last_checked(listings, history, today):
    """Stamp `last_checked` on each open row whose board has gone quiet.

    The date is the last day any of the row's boards answered, read from the
    baseline's `last_answered`, and the README and the board page show it. A
    row gets it once that day is VANISHED_DAYS old, when a board that answers
    would have retired a req it no longer lists, and loses it when the board
    answers. Returns how many rows changed.
    """
    answered = {}
    for label, entry in history.items():
        board = _labelled_board(label)
        answered[board] = max(answered.get(board, ''), entry.get('last_answered') or '')
    cutoff = (datetime.strptime(today, '%Y-%m-%d') - timedelta(days=VANISHED_DAYS)
              ).strftime('%Y-%m-%d')
    quiet = {board: last for board, last in answered.items() if last and last <= cutoff}
    changed = 0
    for entry in listings:
        stamp = None if entry.get('closed') else quiet.get(_board_of(entry))
        if entry.get('last_checked') == stamp:
            continue
        if stamp:
            entry['last_checked'] = stamp
        else:
            del entry['last_checked']
        changed += 1
    return changed


def _board_of(entry):
    # A Simplify row names its employer, but its board is the Simplify feed.
    if entry.get('source') == 'Simplify':
        return ('Simplify', 'simplify')
    return (entry.get('company', ''), entry.get('source', '').lower())


def unreachable_cap(open_at_start, closed_so_far):
    """How many rows the unreachable pass may close this run.

    `check_outputs` fails a run that closes more than its mass-close limit of
    the rows open when the run began, and a failed writer loses the whole
    scrape, every run, until someone reruns it by hand. The pass takes at most
    half the limit, and never more than the run's other closes have left under
    it, so a semester-end wave of vanished reqs plus this pass still commits.
    """
    limit = max(check_outputs.MASS_CLOSE_MIN,
                int(check_outputs.MASS_CLOSE_SHARE * open_at_start))
    return max(0, min(limit // 2, limit - closed_so_far))


def retire_unreachable_listings(listings, unreachable, today, limit):
    """Close up to `limit` open rows of the boards in `unreachable`, oldest first.

    Returns (rows retired, rows left for the next run). `unreachable` holds
    the (company, ats) pairs from `unreachable_boards`. Retirement writes what
    a dead link writes, blank url plus `closed`, so the revive path reopens a
    row on the run its host answers with the posting again. `limit` keeps a
    run under `check_outputs`'s mass-close guard: the 169 Workday rows of
    November 2026 closed at once would fail the run and lose the whole scrape,
    so a board drains over a few runs instead. Community rows carry a
    maintainer's judgment and are exempt.
    """
    due = [e for e in listings
           if e.get('source') != 'Community' and not e.get('closed') and e.get('url')
           and _board_of(e) in unreachable]
    due.sort(key=lambda e: (e.get('date_added', ''), e.get('company', ''), e.get('role', '')))
    retired = due[:max(limit, 0)]
    for entry in retired:
        _retire(entry, today)
    return retired, len(due) - len(retired)


def retire_vanished_listings(listings, raw_jobs, today, silent_boards=frozenset(),
                             probe=workday_posting_state, failed_companies=frozenset(),
                             gone_probes=GONE_PROBES):
    """Close rows whose requisition has left its own board's feed.

    Mutates and returns the rows it retired. A posting that stops appearing
    among its company's results is a closed req. This is the only path that
    can retire a Workday, Ashby, Oracle or Greenhouse row: those hosts all
    answer 200 for a job that no longer exists, so the dead-link sweep never
    marks one closed and such a row would otherwise sit on the board forever.

    `silent_boards` holds the (company, ats) pairs from `long_silent_boards`.
    Their rows retire at once: the board has held nothing for longer than
    VANISHED_DAYS, so no posting behind it is still live.

    Guardrails, all in the keep direction:
      * only companies that returned at least one posting this run are judged,
        so a broken slug, a failed fetch, or a `--board`/`--limit` subset can
        never retire anything it did not actually look at;
      * a board whose sweep was cut short (postings flagged `partial_sweep`,
        from a page cap or a failed page) may have missed a live req past the
        cut. A Workday row there is asked about directly through `probe`, and
        a 'live' answer clears its streak; the big tenants (CVS, RTX,
        Northrop) cut short every run. A row there on a platform in
        `gone_probes` is asked about the same way: Microsoft (Eightfold), BAE
        and MITRE (Phenom) are cut short every run too. A 'gone' answer puts
        it on the VANISHED_DAYS streak. Without one, or on any other
        platform, it must be missing for PARTIAL_VANISHED_DAYS, since
        retiring nothing there kept closed reqs open for weeks. A Workday
        probe with no answer counts the same way: GDIT's host answers a page
        or two and then refuses every probe, which held 'Information
        Technology/Assurance (IT/IA) Specialist I (24/7)' open with no streak
        after its req closed (#94);
      * a company in `failed_companies` had a board fail or crash this run, so
        its Workday rows are probed as above and its other rows keep their
        streak as it was. Idaho National Laboratory has two Oracle sites, and
        one failing while the other answered used to stamp the failed site's
        rows missing;
      * a row must be missing for VANISHED_DAYS before it goes, so one partial
        fetch that went unnoticed costs a re-check rather than the listings;
      * Community rows carry a maintainer's judgment and never appear in
        `raw_jobs`, so they are exempt, as are rows with no fingerprint.

    Retirement writes exactly what a dead link writes, blank url plus
    `closed`, so the existing revive path self-heals a false positive and
    `purge_stale_listings` does the eventual removal.
    """
    live, healthy = set(), set()
    # A Simplify posting names an employer it did not ask, so it never vouches
    # for that employer's own board; the feed answering vouches for its rows.
    simplify_answered = False
    for job in raw_jobs:
        company = job.get('company', '')
        if job.get('board') == 'Simplify':
            simplify_answered = True
        else:
            healthy.add(company)
        fingerprint = job_fingerprint(company, job.get('board', ''), job.get('url', ''))
        if fingerprint:
            live.add(fingerprint)
    partial = _partial_boards(raw_jobs)

    retired = []
    for entry in listings:
        if (entry.get('source') == 'Community' or entry.get('closed')
                or not entry.get('url')):
            continue
        company, source = entry.get('company', ''), entry.get('source', '')
        if _board_of(entry) in silent_boards:
            _retire(entry, today)
            retired.append(entry)
            continue
        from_simplify = source == 'Simplify'
        if not (simplify_answered if from_simplify else company in healthy):
            continue
        fingerprint = job_fingerprint(company, source, entry.get('url', ''))
        if fingerprint is None:
            continue
        if fingerprint in live:
            # Seen again: drop any half-finished streak so a req that flickers
            # out of one page never accumulates its way to retirement.
            entry.pop('missing_since', None)
            continue
        grace = VANISHED_DAYS
        cut_short = (company, source) in partial
        if source == 'Workday' and (cut_short or company in failed_companies):
            state = probe(entry['url'])
            if state == 'live':
                entry.pop('missing_since', None)
                continue
            if state != 'gone':
                grace = PARTIAL_VANISHED_DAYS
        elif company in failed_companies and not from_simplify:
            continue
        elif cut_short:
            ask = gone_probes.get(source)
            if ask is None or ask(entry['url']) != 'gone':
                grace = PARTIAL_VANISHED_DAYS
        first_missed = entry.get('missing_since')
        if not first_missed:
            entry['missing_since'] = today
            continue
        if _days_since(first_missed, today) < grace:
            continue
        _retire(entry, today)
        retired.append(entry)
    return retired


# Sources whose rows come from one companies.yml entry each. Amazon Jobs is a
# hardcoded scraper with no entry, so its rows are never orphans.
CONFIGURED_SOURCES = {'greenhouse', 'lever', 'ashby', 'smartrecruiters', 'workable',
                      'recruitee', 'pinpoint', 'workday', 'oracle', 'eightfold', 'phenom',
                      'jibe'}


def _req_identity(source, url):
    # A fingerprint without its company, plus the URL host so Workday req ids,
    # which only count within one tenant, cannot match across employers.
    fingerprint = job_fingerprint('', source, url)
    if fingerprint is None:
        return None
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return None
    return (source, fingerprint[2], host)


def _community_req(url):
    # A Community row has no ATS source, so job_fingerprint reads no req id
    # off it, and Workday moves a live req's location slug (Chantilly-VA to
    # Reston-VA), so a resubmitted Workday link and the posting the scraper
    # finds next can share only the req id.
    if not _host_of(url).endswith('.myworkdayjobs.com'):
        return None
    return _req_identity('Workday', normalize_url(url))


def _workday_req(url):
    if not _host_of(url).endswith('.myworkdayjobs.com'):
        return None
    fingerprint = job_fingerprint('', 'Workday', normalize_url(url))
    return fingerprint and fingerprint[2]


def posting_key(source, url):
    """Name one posting for the reader's store: its req identity, else its normalized URL."""
    url = normalize_url(url)
    identity = _req_identity(source, url)
    return '|'.join(identity) if identity else url


def override_index(overrides):
    """Map every key a maintainer's override URL can take to its `Reading`.

    An override names a URL alone, and `posting_key` needs the row's source
    to find the req id, so the URL is keyed under each source that reads one.
    """
    index = {}
    for url, reading in overrides:
        for source in ('', 'Simplify', *_REQ_PATTERNS):
            index[posting_key(source, url)] = reading
    return index


def _own_board_reading(readings, url):
    for source in _REQ_PATTERNS:
        entry = readings.postings.get(posting_key(source, url))
        if entry:
            return entry
    return None


# The first run with the reader on finds every open row unread. Twenty a run
# clears a 300-row board in about a week without crowding out new postings.
STORED_READS_PER_RUN = 20


def read_stored_listings(listings, raw_jobs, readings, sec_flags, limit):
    """Drop each open scraped row whose reading rejects it.

    Returns (kept, dropped, unread). `dropped` holds (row, reason) pairs,
    reason 'reader-reject' or 'maintainer-reject', and `unread` counts the
    open rows no reading covers yet.

    The title rules accepted BDO 'Advisory Intern, Forensics, Claims Recovery'
    on 2026-11-03 and no rule ever re-judged it. Closing it by hand did not
    hold either, since `insert_new_listings` revived it from its live posting.
    A reject here removes the row, and the stored reading keeps its posting
    off the board on every later run.

    At most `limit` unread rows are read, each on this run's copy of its
    posting and only when that copy has a description. An unsure row stays,
    and health_check raises it for the maintainer. Community rows carry a
    maintainer's judgment and are never read.
    """
    live = {}
    for job in raw_jobs:
        if not job.get('url'):
            continue
        key = posting_key(job.get('board', ''), job['url'])
        if key not in live or (reader.has_description(job)
                               and not reader.has_description(live[key])):
            live[key] = job
    dropped, unread = [], 0
    for entry in listings:
        if entry.get('source') == 'Community' or entry.get('closed') or not entry.get('url'):
            continue
        key = posting_key(entry.get('source', ''), entry['url'])
        job = live.get(key)
        asked_before = readings.asked
        reading = readings.settle(
            key,
            job or {'company': entry.get('company', ''), 'title': entry.get('role', ''),
                    'url': entry['url']},
            sec_flags.get(entry.get('company', ''), False),
            ask=limit > 0 and job is not None and reader.has_description(job))
        limit -= readings.asked - asked_before
        if reading is None:
            unread += 1
        elif reading.verdict == reader.REJECT:
            dropped.append((entry, f'{reading.by}-reject'))
    gone = {id(e) for e, _ in dropped}
    return [e for e in listings if id(e) not in gone], dropped, unread


def retire_orphaned_listings(listings, config, today, raw_jobs=()):
    """Close open rows whose company no longer has a board for their source.

    Mutates `listings` and returns (retired, renamed). `renamed` holds
    (row, old_company) pairs. `retire_vanished_listings` only judges boards
    this run scraped, and `long_silent_boards` only boards still in the
    baseline, so a row outlives the removal of its board: Todyl 'Site
    Reliability Engineer II' stayed open after 4e80f86 dropped Todyl's Ashby
    entry, since the job page still answers 200.

    A company renamed in companies.yml orphans its rows by name while their
    reqs are still live. An open row whose req is in this run's `raw_jobs`
    under another company takes that company's name instead of retiring, so
    the insert pass does not add the same req again beside a closed copy. A
    rename that lands on a run where the board fails finds no live req, so
    the rows retire; a retired row keeps `last_url`, and once its req is
    live again under the new name the row takes that name too, closed, and
    the insert pass revives it instead of announcing every req as NEW. An
    open row whose name differs from the configured one only in case takes
    the configured spelling: every other pass keys on the exact name, so a
    'Crowdstrike' row under a 'CrowdStrike' entry was never judged again.

    Guardrails, all in the keep direction:
      * Community rows and any source outside the config-driven ATSs (Amazon
        Jobs, or a new hardcoded scraper) are never judged;
      * a config with no boards at all retires nothing, so an empty or
        truncated companies.yml cannot close the board.
    """
    sources = CONFIGURED_SOURCES | {key.lower() for key in config}
    configured, spelling = set(), {}
    for kind, entries in config.items():
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict):
                name = str(entry.get('name', ''))
                configured.add((name, kind.lower()))
                spelling.setdefault((name.casefold(), kind.lower()), name)
    if not configured:
        return [], []
    live_owner = None
    retired, renamed = [], []
    for entry in listings:
        source = (entry.get('source') or '').lower()
        company = entry.get('company', '')
        if (source not in sources or entry.get('source') == 'Community'
                or (company, source) in configured):
            continue
        is_open = bool(entry.get('url')) and not entry.get('closed')
        url = entry['url'] if is_open else entry.get('last_url')
        if not url:
            continue
        if is_open and (company.casefold(), source) in spelling:
            renamed.append((entry, company))
            entry['company'] = spelling[(company.casefold(), source)]
            # A stamp from before the case change went unchecked while the
            # row was stranded, so one miss on the next run retired it.
            entry.pop('missing_since', None)
            continue
        if live_owner is None:
            live_owner = {}
            for job in raw_jobs:
                identity = _req_identity(job.get('board', ''), job.get('url', ''))
                if identity and job.get('company'):
                    live_owner.setdefault(identity, job['company'])
        owner = live_owner.get(_req_identity(entry.get('source', ''), url))
        if owner and owner != company:
            renamed.append((entry, company))
            entry['company'] = owner
            entry.pop('missing_since', None)
            continue
        if is_open:
            entry['last_url'] = entry['url']
            _retire(entry, today)
            retired.append(entry)
    return retired, renamed


def _retire(entry, today):
    entry['url'] = ''
    entry['closed'] = True
    entry.setdefault('closed_date', today)
    entry.pop('missing_since', None)


def _location_is_broken(location):
    # Judged per part: is_us_location accepts "Az; Remote (US)" on the strength
    # of its second part, which would leave the wrecked first part on the board.
    # A part the normalizer would decay to something non-US ("Ma, US" -> "Ma")
    # is broken too, so this does not depend on renormalize_locations having
    # run first.
    parts = [p for p in re.split(r'[;|]', location or '') if p.strip()]
    return not parts or any(
        not is_us_location(p) or not is_us_location(normalize_location(p, mark_us=False))
        for p in parts)


def repair_broken_locations(listings, raw_jobs):
    """Re-derive a stored location that no longer reads as a US one.

    Returns (kept, repaired, folded). `repaired` rows carry their new location
    and come back as (entry, before, after). `folded` rows were removed from
    `kept`: the repair would have given them the (company, role, location) key
    another live row already holds, the duplicate the insert path's dedup
    exists to refuse (RTX posted "Systems Engineer I, V&V Testing" twice at
    Aguadilla, one copy wrecked to "Pr").

    `renormalize_locations` re-runs the normalizer over the string a row already
    holds, which cannot help a row the normalizer itself destroyed:
    "US-AZ-TUCSON-805 ~ 1151 E Hermans Rd" collapsed to "Az" before #18 repaired
    the country-prefix bug, and no later pass recovers Tucson from two letters.
    Such a row also fails the US-only filter, so no other pass can reach it.
    Every run already fetches the live posting, so take the location from there.

    Guardrails follow `retire_vanished_listings`: Community rows carry a
    maintainer's judgment, and a row is matched to its requisition by
    fingerprint so an unfamiliar URL shape is left alone. A live location is
    accepted only when its RAW string passes `is_us_location`, the gate
    ingestion applies; the normalizer is not a gate on its own, since it turns
    "Remote - India (US business hours)" into "Remote (US)", and a req that
    moved abroad must not be rewritten onto a US-only board. Rows whose every
    stored part still reads as US are never touched, so a board that reorders a
    multi-location req cannot churn the file run after run.
    """
    candidates = []
    for entry in listings:
        if entry.get('source') == 'Community':
            continue
        if not _location_is_broken(entry.get('location', '')):
            continue
        fingerprint = job_fingerprint(entry.get('company', ''), entry.get('source', ''),
                                      entry.get('url', ''))
        if fingerprint:
            candidates.append((entry, fingerprint))
    if not candidates:
        return listings, [], []

    # Index only the companies that have a candidate: raw_jobs holds ~45k
    # postings and almost every run has nothing to repair.
    wanted = {entry.get('company', '') for entry, _ in candidates}
    live = {}
    for job in raw_jobs:
        if job.get('company', '') not in wanted:
            continue
        fingerprint = job_fingerprint(job.get('company', ''), job.get('board', ''),
                                      job.get('url', ''))
        if fingerprint:
            live.setdefault(fingerprint, job.get('location', '') or '')

    held = {listing_dedup_key(e.get('company', ''), e.get('role', ''), e.get('location', ''))
            for e in listings}
    repaired, folded = [], []
    for entry, fingerprint in candidates:
        raw = _strip_controls(live.get(fingerprint, ''))
        after = normalize_location(raw)
        if not is_us_location(raw) or not is_us_location(after):
            continue
        before = entry.get('location', '')
        if after == before:
            continue
        key = listing_dedup_key(entry.get('company', ''), entry.get('role', ''), after)
        if key in held:
            folded.append(entry)
            continue
        held.add(key)
        entry['location'] = after
        repaired.append((entry, before, after))
    gone = {id(e) for e in folded}
    kept = [e for e in listings if id(e) not in gone]
    return kept, repaired, folded


def _days_since(stamp, today):
    """Whole days from `stamp` to `today`, or 0 if either date is unreadable.

    0 keeps an unparseable stamp below every threshold, so bad data delays a
    retirement instead of forcing one.
    """
    try:
        start = datetime.strptime(stamp, '%Y-%m-%d').date()
        end = datetime.strptime(today, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return 0
    return (end - start).days


def _amazon_description(job):
    """Join Amazon's split description fields into one gate-readable body.

    amazon.jobs keeps the years-of-experience bars in `basic_qualifications`
    and `preferred_qualifications`, NOT in `description` — so reading only
    `description` made every Amazon req look like it stated no experience
    floor at all (issue #11). The headings are emitted verbatim because the
    classifier keys off them to tell required bars from preferred ones.
    """
    parts = [job.get('description', '') or '']
    for field, heading in (('basic_qualifications', 'BASIC QUALIFICATIONS'),
                           ('preferred_qualifications', 'PREFERRED QUALIFICATIONS')):
        text = job.get(field) or ''
        if text.strip():
            parts.append(f'{heading}\n{text}')
    return '\n\n'.join(p for p in parts if p.strip())


def scrape_amazon():
    base_url = 'https://www.amazon.jobs/en/search.json'
    params = {
        # Exact phrases reach AWS early-career cloud roles ('Associate Solutions
        # Architect, AGS-Tech, Early Career - 2027') for about 80 more hits; a
        # bare "solutions architect" added 3,400, nearly all senior.
        'base_query': ('security engineer OR "security analyst" OR cybersecurity OR '
                       '"cloud engineer" OR "associate solutions architect"'),
        'loc_query': 'united states',
        # loc_query only ranks: without this filter a page held GBR, AUS, IND
        # and SGP reqs next to the US ones.
        'normalized_country_code[]': 'USA',
        'result_limit': 100,
        'offset': 0,
    }
    jobs = []
    # Cleared on a failed page or the page cap, as in scrape_smartrecruiters.
    complete = True
    for _page in range(MAX_PAGES):
        data = fetch_json(base_url, params=params, label='Amazon')
        if data is None:
            complete = False
            break
        postings = data.get('jobs', [])
        if not postings:
            break
        for job in postings:
            job_id = str(job.get('id_icims', job.get('id', '')))
            job_path = job.get('job_path', '')
            if job_path and not _safe_path(job_path):
                print(f'  [Amazon] unsafe job_path {_oneline(repr(job_path))}, '
                      'using the req id')
                job_path = ''
            url = (f'https://www.amazon.jobs{job_path}' if job_path
                   else f'https://www.amazon.jobs/en/jobs/{job_id}')
            jobs.append({
                'id': f'amazon_{job_id}',
                'company': 'Amazon',
                'title': job.get('title', ''),
                'location': job.get('location', ''),
                'url': url,
                'board': 'Amazon Jobs',
                'description': _amazon_description(job),
            })
        total = data.get('hits')
        params['offset'] += len(postings)
        if (len(postings) < params['result_limit']
                or (total is not None and params['offset'] >= total)):
            break
        time.sleep(0.5)
    else:
        complete = False

    if not complete and not jobs:
        return None
    if not complete:
        for job in jobs:
            job['partial_sweep'] = True
    return jobs


# SimplifyJobs' two student lists, each one JSON file in a public GitHub repo,
# with whether its rows are internships.
SIMPLIFY_FEEDS = (
    ('https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/'
     '.github/scripts/listings.json', True),
    ('https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/'
     '.github/scripts/listings.json', False),
)

# The host, or host and first path segment, of each configured board, so a
# Simplify apply link names the employer as companies.yml spells it: Simplify
# writes "General Dynamics Information Technology" for gdit.wd5. Greenhouse
# hosts Veeam, Cymulate and Netcraft in the EU, and without that host a Simplify
# 'Veeam Software' row passed for an employer no board of ours reads.
_BOARD_KEYS = {
    'greenhouse': ('boards.greenhouse.io/{slug}', 'job-boards.greenhouse.io/{slug}',
                   'boards.eu.greenhouse.io/{slug}', 'job-boards.eu.greenhouse.io/{slug}'),
    'lever': ('jobs.lever.co/{slug}',),
    'ashby': ('jobs.ashbyhq.com/{slug}',),
    'smartrecruiters': ('jobs.smartrecruiters.com/{slug}',),
    'workable': ('apply.workable.com/{slug}',),
    'recruitee': ('{slug}.recruitee.com',),
    'pinpoint': ('{slug}.pinpointhq.com',),
    'workday': ('{tenant}.{instance}.myworkdayjobs.com/{board}',),
    'oracle': ('{host}',),
    'eightfold': ('{tenant}.eightfold.ai',),
    'phenom': ('{host}',),
    'jibe': ('{host}',),
}


def board_owners(config):
    """Map each configured board's host key to its entry's (name, security_company)."""
    owners = {}
    for ats, patterns in _BOARD_KEYS.items():
        for entry in (config or {}).get(ats) or []:
            for pattern in patterns:
                try:
                    key = pattern.format(**entry).lower()
                except KeyError:
                    continue
                owners.setdefault(key, (entry['name'], bool(entry.get('security_company'))))
    return owners


_LOCALE_RE = re.compile(r'[a-z]{2}-[a-z]{2}')


def _board_owner(url, owners):
    try:
        parts = urlparse(url)
    except ValueError:
        return None
    host = (parts.hostname or '').lower()
    segments = [s.lower() for s in parts.path.split('/') if s]
    if segments and _LOCALE_RE.fullmatch(segments[0]):
        segments = segments[1:]
    first = segments[0] if segments else ''
    return owners.get(f'{host}/{first}') or owners.get(host)


def scrape_simplify(owners):
    """Read SimplifyJobs' internship and new-grad lists, all or nothing.

    Each open row keeps its employer's own apply link. An employer whose link
    lands on a configured board takes that entry's name and security flag;
    any other keeps Simplify's name and judges its titles as a non-security
    employer. One failed or emptied file fails the source, since the
    vanished pass would read the other file's rows as the whole feed.
    """
    jobs = []
    for feed, internship in SIMPLIFY_FEEDS:
        rows = fetch_json(feed, label='Simplify')
        if not isinstance(rows, list):
            return None
        before = len(jobs)
        for row in rows:
            if not isinstance(row, dict) or not (row.get('active') and row.get('is_visible')):
                continue
            url, row_id = str(row.get('url') or ''), str(row.get('id') or '')
            if not url.startswith('https://') or not _valid_slug(row_id):
                continue
            name, flag = (_board_owner(url, owners)
                          or (str(row.get('company_name') or ''), False))
            locations = row.get('locations') if isinstance(row.get('locations'), list) else []
            jobs.append({
                'id': f'simplify_{row_id}',
                'company': name,
                'title': str(row.get('title') or ''),
                'location': '; '.join(str(x) for x in locations if x),
                'url': url,
                'board': 'Simplify',
                'intern_hint': internship,
                'security_company': flag,
            })
        if len(jobs) == before:
            return None
    return jobs


def uncovered_simplify_jobs(raw_jobs, unasked=frozenset()):
    """Drop each Simplify posting whose employer answered on a board of its own.

    That board's scraper judged the same req with its description, which
    Simplify does not carry, so the Simplify copy could only admit what the
    full pipeline turned down. A refused Workday tenant answers nothing, so
    its employer's Simplify postings stay. A company in `unasked` has a board
    a quick scrape left out, so its postings wait for a full one to ask it.
    """
    def name(job):
        return ' '.join(str(job.get('company') or '').split()).casefold()

    answered = {name(job) for job in raw_jobs if job.get('board') != 'Simplify'}
    answered |= {name({'company': company}) for company in unasked}
    return [job for job in raw_jobs
            if job.get('board') != 'Simplify' or name(job) not in answered]


def simplify_owner_flags(listings, owners):
    """Map each stored Simplify row on a configured board to that board's flag.

    `scrape_simplify` admitted the row under its board owner's flag, and the
    row keeps the owner's name from that day, so a renamed entry leaves the
    name out of `security_company_flags`.
    """
    flags = {}
    for entry in listings:
        if entry.get('source') != 'Simplify':
            continue
        owner = _board_owner(entry.get('url') or '', owners)
        if owner:
            flags[entry['company']] = owner[1]
    return flags


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def load_seen_jobs():
    """Return {job_id: last_seen_date}. Accepts the legacy list format."""
    if SEEN_JOBS_FILE.exists():
        with open(SEEN_JOBS_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        today = datetime.now().strftime('%Y-%m-%d')
        return {jid: today for jid in data}
    return {}


def save_seen_jobs(seen):
    SEEN_JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(SEEN_JOBS_FILE, 'w') as f:
        json.dump(dict(sorted(seen.items())), f, indent=2)


def load_described(postings):
    """Return {posting key: day} for each Workday posting whose description was read.

    `postings` is the reader's store. A posting it read with its description
    counts from that day, so the postings read before DESCRIBED_FILE existed
    do not all stand ahead of the new ones.
    """
    described = {key: entry.get('read') or '' for key, entry in postings.items()
                 if key.startswith('Workday|') and entry.get('by') == 'reader'}
    if DESCRIBED_FILE.exists():
        described.update(json.loads(DESCRIBED_FILE.read_text()))
    return described


def save_described(described, today):
    """Write DESCRIBED_FILE without the postings last read more than 120 days ago."""
    DESCRIBED_FILE.parent.mkdir(parents=True, exist_ok=True)
    DESCRIBED_FILE.write_text(json.dumps(prune_seen(described, today, ttl_days=120),
                                         indent=2, sort_keys=True) + '\n')


# A board that yields nothing for this many consecutive runs is reported as
# likely dead. The full scrape runs twice a day, and a quick one never adds to
# the count, so this is ~3 days of silence:
# long enough to ride out a genuine hiring pause at a small vendor, short
# enough that a typo'd slug surfaces the week it lands.
ZERO_RUN_ALERT = 6


def load_board_baseline():
    """Return {label: {count, zero_runs, last_nonzero}}, migrating the old shape.

    The file used to hold a bare {label: count}. Those entries carry no history,
    so a board already sitting at zero starts its streak from this run rather
    than pretending to know how long it has been silent.
    """
    if not BOARD_BASELINE_FILE.exists():
        return {}
    try:
        data = json.loads(BOARD_BASELINE_FILE.read_text())
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    history = {}
    for label, value in data.items():
        if isinstance(value, dict):
            history[label] = {
                'count': value.get('count') or 0,
                'zero_runs': value.get('zero_runs') or 0,
                'last_nonzero': value.get('last_nonzero'),
            }
            if isinstance(value.get('empty_runs'), int):
                history[label]['empty_runs'] = value['empty_runs']
            # Dropped here on the first cut, which stamped every failing board
            # afresh each run and left `unreachable_boards` nothing to read.
            if isinstance(value.get('last_answered'), str):
                history[label]['last_answered'] = value['last_answered']
        elif isinstance(value, int):
            history[label] = {'count': value, 'zero_runs': 0, 'last_nonzero': None}
    return history


# Oracle labels gained the site once Idaho National Laboratory put two sites
# on one host; a board keeps the history stored under its old label.
_ORACLE_LABEL_RE = re.compile(r'^(.* \(oracle/[^/()]+)/[^/()]+\)$')


def _legacy_label(label):
    m = _ORACLE_LABEL_RE.match(label)
    return f'{m.group(1)})' if m else None


def board_health(board_stats, baseline, today):
    """Fold this run's counts into the stored per-board history.

    Returns (history, regressed, dead): `regressed` boards produced postings
    last run and none this one; `dead` boards have answered empty for
    ZERO_RUN_ALERT consecutive runs. `zero_runs` counts every run without
    postings, failures included, since a board that keeps failing still needs
    triage and health_check.py reads it; `empty_runs` counts only real empty
    answers and drives both `dead` and `long_silent_boards`. The summary
    describes `dead` as boards that answered with an empty list, and until
    2026-11-19 it was built from `zero_runs`, so the 89 Workday boards a bot
    check had failed for six runs were listed as empty.

    The count-only baseline could report the first case but never the second.
    It overwrote the previous count with 0, so a board that broke warned on
    exactly one run and then compared 0 > 0 forever after — and a board that
    was mis-configured from the day it was added never warned at all. Both
    shapes of breakage are invisible until someone diffs the baseline by hand,
    which is how nine boards stayed broken long enough to need repairing in
    bulk (#14). Keeping the streak makes the warning stick until it is fixed.
    """
    history, regressed, dead = {}, [], []
    for b in board_stats:
        label = b['label']
        prev = baseline.get(label) or baseline.get(_legacy_label(label)) or {}
        if b['count'] > 0:
            history[label] = {'count': b['count'], 'zero_runs': 0, 'empty_runs': 0,
                              'last_nonzero': today, 'last_answered': today}
            continue
        streak = prev.get('zero_runs', 0) + 1
        # A failed fetch says nothing about whether the board is empty, so it
        # holds the silent streak rather than growing or resetting it.
        empty = _empty_runs(prev) + (b['status'] == 'zero')
        # A refused host said nothing about the board either, so its count is
        # held too and no regression is reported until the host answers. The
        # count set to 0 here made the regression vanish from every record:
        # health.json names one only on the run the count falls, and the
        # health issue dropped the refused board's line.
        refused = bool(b.get('refused'))
        # `last_answered` feeds `unreachable_boards`. An entry from before the
        # field existed is stamped with this run's date whatever it answered,
        # so a board already failing starts its clock here, not in the past.
        answered = today if b['status'] == 'zero' else prev.get('last_answered') or today
        history[label] = {'count': prev.get('count', 0) if refused else 0,
                          'zero_runs': streak, 'empty_runs': empty,
                          'last_nonzero': prev.get('last_nonzero'), 'last_answered': answered}
        if prev.get('count', 0) > 0 and not refused:
            regressed.append((label, prev['count']))
        # Listed only on a run that answered empty: the summary reads "empty
        # the last N scrapes", and a board that failed this run was not.
        if empty >= ZERO_RUN_ALERT and b['status'] == 'zero':
            dead.append((label, empty, prev.get('last_nonzero')))
    dead.sort(key=lambda d: (-d[1], d[0]))
    return history, regressed, dead


def save_answers(board_stats, today):
    """Record in the stored baseline which boards answered a quick scrape.

    Only an answer is written. A quick scrape comes several times a day, and
    counting its failures would end the empty and failing streaks, which are
    measured in full scrapes, in a fraction of the days they stand for. An
    empty answer moves the day alone, for the same reason.
    """
    history = load_board_baseline()
    answered, _, _ = board_health([b for b in board_stats if b['count'] > 0], history, today)
    for b in board_stats:
        if b['status'] == 'zero' and b['label'] in history:
            answered[b['label']] = {**history[b['label']], 'last_answered': today}
    BOARD_BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
    BOARD_BASELINE_FILE.write_text(
        json.dumps({**history, **answered}, indent=2, sort_keys=True))


def report_board_health(board_stats, today=None, persist=True):
    """Print a run summary, emit GitHub annotations, roll the board history.

    Breakage is otherwise invisible: a dead board looks identical to one with
    no new cyber jobs. Two annotations cover it — a board that returned
    postings last run and none this one (a fresh broken slug / ATS drift), and
    a board that has been silent for ZERO_RUN_ALERT runs, which keeps being
    reported until someone fixes or drops it.
    """
    today = today or datetime.now().strftime('%Y-%m-%d')
    ok = sum(1 for b in board_stats if b['status'] == 'ok')
    zero = [b for b in board_stats if b['status'] == 'zero']
    broken = [b for b in board_stats if b['status'] in ('FAILED', 'CRASHED')]
    total_raw = sum(b['count'] for b in board_stats)

    history, regressed, dead = board_health(board_stats, load_board_baseline(), today)
    for label, was in regressed:
        print(f'::warning::[{_oneline(label)}] returned 0 postings but had {was} last run '
              f'(broken slug or ATS drift?)')
    if dead:
        # One aggregated annotation, not one per board: a long-neglected config
        # can hold dozens, and 40 warnings bury the regression above them. A
        # notice, not a warning: on Greenhouse, Ashby, Lever, Workable and
        # Recruitee a wrong slug 404s and lands in `broken`, so an empty answer
        # is a live board with nothing open. All 14 silent boards in October 2026
        # checked out that way. SmartRecruiters answers 200 for any slug.
        print(f'::notice::{len(dead)} board(s) answered with no openings for '
              f'{ZERO_RUN_ALERT}+ scrapes in a row, see the run summary')

    lines = [
        '## Scrape run summary',
        '',
        f'- Boards queried: **{len(board_stats)}** '
        f'({ok} ok · {len(zero)} empty · {len(broken)} failed)',
        f'- Raw postings fetched: **{total_raw}**',
    ]
    if broken:
        lines.append('- ⚠️ Failed/crashed: ' + ', '.join(_oneline(b['label']) for b in broken))
    if regressed:
        lines.append('- ⚠️ Regressed to zero: '
                     + ', '.join(_oneline(label) for label, _ in regressed))
    # Names the boards where retire_vanished_listings runs slow, so a board that
    # stays on this line is visibly holding closed reqs longer than the rest.
    cut_short = [b['label'] for b in board_stats if b.get('partial')]
    if cut_short:
        lines.append('- Cut short (Workday, Eightfold and Phenom rows are probed, any other '
                     f'missing row retires after {PARTIAL_VANISHED_DAYS} days): '
                     + ', '.join(_oneline(x) for x in cut_short))
    # A refused host fails its boards for the run. Named apart from a crash,
    # since the fix is to ask less, not to repair the board.
    refused = sorted(b['label'] for b in broken if b.get('refused'))
    if _refused_hosts:
        lines.append(f'- Refused the scraper and were skipped for the rest of the run '
                     f'({len(refused)} boards failed for it, nothing to repair): '
                     + ', '.join(sorted(_refused_hosts)))
    if dead:
        # "50 runs" read as 50 requests. Each scrape asks a board once and gets
        # its whole job list back, so the count is scrapes, not calls.
        lines += ['', f'<details><summary>💤 Empty for {ZERO_RUN_ALERT}+ scrapes in a row '
                      f'({len(dead)})</summary>', '',
                  'Each board answered with an empty job list, one request per scrape. '
                  'A wrong slug shows as failed instead, except on SmartRecruiters. '
                  'The triage-board skill checks one against the careers page.', '']
        lines += [f'- `{_oneline(label)}`: empty the last {runs} scrapes, '
                  + (f'last had postings {last}' if last else 'never had postings')
                  for label, runs, last in dead]
        lines += ['', '</details>']
    summary = '\n'.join(lines)
    print('\n' + summary)

    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a') as f:
            f.write(summary + '\n')

    if persist:
        BOARD_BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
        BOARD_BASELINE_FILE.write_text(
            json.dumps(history, indent=2, sort_keys=True))
        HEALTH_FILE.write_text(json.dumps({
            'date': today,
            'boards': len(board_stats),
            'ok': ok,
            'empty': len(zero),
            'failed': sorted(b['label'] for b in broken),
            'regressed': [{'board': label, 'had': was} for label, was in regressed],
            'silent': len(dead),
            'refused': {'hosts': sorted(_refused_hosts), 'boards': refused},
        }, indent=2) + '\n')


def load_listings():
    if LISTINGS_FILE.exists():
        with open(LISTINGS_FILE) as f:
            return json.load(f)
    return []


def save_listings(listings):
    tmp = LISTINGS_FILE.with_suffix('.tmp')
    with open(tmp, 'w') as f:
        json.dump(listings, f, indent=2)
    tmp.replace(LISTINGS_FILE)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

SIMPLE_BOARDS = {
    'greenhouse': scrape_greenhouse,
    'lever': scrape_lever,
    'ashby': scrape_ashby,
    'smartrecruiters': scrape_smartrecruiters,
    'workable': scrape_workable,
    'recruitee': scrape_recruitee,
    'pinpoint': scrape_pinpoint,
}
# Simple boards whose scraper fetches descriptions for title-level candidates,
# which is_cyber_title judges under the company's security_company flag.
FLAGGED_SIMPLE_BOARDS = {'smartrecruiters'}
# Simple boards whose scraper passes the API's own apply link through, checked
# against the entry's optional `apply_hosts`.
APPLY_LINK_BOARDS = {'greenhouse', 'lever', 'ashby', 'recruitee', 'pinpoint'}


class BoardTask(NamedTuple):
    """One configured board: a scraper plus the positional args it takes."""
    label: str
    scraper: Callable[..., list[dict] | None]
    args: tuple
    security_company: bool = False


def build_tasks(config, board=None, limit=None):
    """Turn companies.yml into `BoardTask`s in config order, honoring `--board`/`--limit`."""
    def want(name):
        return not board or board == name

    def limited(entries):
        entries = entries or []
        return entries[:limit] if limit else entries

    tasks = []
    for name, scraper in SIMPLE_BOARDS.items():
        if not want(name):
            continue
        for entry in limited(config.get(name)):
            flag = entry.get('security_company', False)
            args = (entry['name'], entry['slug'])
            if name in FLAGGED_SIMPLE_BOARDS:
                args += (flag,)
            if name in APPLY_LINK_BOARDS and entry.get('apply_hosts'):
                args += (tuple(entry['apply_hosts']),)
            tasks.append(BoardTask(
                f'{entry["name"]} ({name}/{entry["slug"]})', scraper, args, flag))
    if want('workday'):
        tenants = set()
        for entry in limited(config.get('workday')):
            # GDIT posts its Summer 2027 cyber intern only on its early-talent
            # board. A tenant's first board keeps the label its baseline
            # history is stored under; a later board gets its own entry.
            ident = entry['tenant']
            if ident in tenants:
                ident = f'{ident}/{entry.get("board", "")}'
            tenants.add(entry['tenant'])
            tasks.append(BoardTask(
                f'{entry["name"]} (workday/{ident})', scrape_workday,
                (entry['name'], entry['tenant'], entry['instance'], entry.get('board', ''),
                 entry.get('security_company', False), entry.get('search_terms')),
                entry.get('security_company', False)))
    if want('oracle'):
        for entry in limited(config.get('oracle')):
            tasks.append(BoardTask(
                f'{entry["name"]} (oracle/{entry["host"]}/{entry["site"]})', scrape_oracle,
                (entry['name'], entry['host'], entry['site'],
                 entry.get('security_company', False)),
                entry.get('security_company', False)))
    if want('eightfold'):
        for entry in limited(config.get('eightfold')):
            tasks.append(BoardTask(
                f'{entry["name"]} (eightfold/{entry["tenant"]})', scrape_eightfold,
                (entry['name'], entry['tenant'], entry['domain'],
                 entry.get('security_company', False), entry.get('search_terms')),
                entry.get('security_company', False)))
    if want('phenom'):
        for entry in limited(config.get('phenom')):
            tasks.append(BoardTask(
                f'{entry["name"]} (phenom/{entry["host"]})', scrape_phenom,
                (entry['name'], entry['host'], entry['lang'], entry['country'],
                 entry.get('security_company', False), entry.get('search_terms')),
                entry.get('security_company', False)))
    if want('jibe'):
        for entry in limited(config.get('jibe')):
            tasks.append(BoardTask(
                f'{entry["name"]} (jibe/{entry["host"]})', scrape_jibe,
                (entry['name'], entry['host'], entry.get('search_terms')),
                entry.get('security_company', False)))
    if want('amazon'):
        tasks.append(BoardTask('Amazon (amazon.jobs)', scrape_amazon, ()))
    if want('simplify'):
        tasks.append(BoardTask('Simplify (simplify/github)', scrape_simplify,
                               (board_owners(config),)))
    return tasks


def run_board(task):
    """Scrape one board and report its status, count, and postings; never raises."""
    started = time.monotonic()
    status, jobs = 'ok', []
    _thread_local.board = task.label
    try:
        found = task.scraper(*task.args)
    except Exception as e:
        # One misbehaving board must not take the rest of the run down with it;
        # the summary reports it as CRASHED and the baseline check flags a
        # board that stays broken.
        print(f'  [{_oneline(task.label)}] Scraper crashed: {_oneline(e)}')
        status = 'CRASHED'
    else:
        if found is None:
            status = 'FAILED'
        else:
            jobs = found
            status = 'ok' if jobs else 'zero'
    finally:
        _thread_local.board = None
    return {
        'label': task.label,
        'status': status,
        'count': len(jobs),
        'refused': status == 'FAILED' and task.label in _refused_boards,
        'jobs': jobs,
        'security_company': task.security_company,
        'seconds': time.monotonic() - started,
    }


def asking_order(tasks, history, today, posted=None, rng=random):
    """Return the indexes of `tasks` in the order to start them.

    Workday tasks trade places among themselves and every other task keeps its
    own. Over the 60 scrapes that succeeded up to 2026-12-24, the first eight tenants
    behind the bot check answered 78 of 480 times and the rest 139 of 5,906, and config
    order gave the same eight the front every run, with Leidos tenth and Northrop
    Grumman thirteenth. A tenant's chance of an early place is the days since it last
    answered times the rows it has had, `posted` by company name. Days alone took turns
    from Booz Allen Hamilton for tenants that never posted a cyber role. It is a draw
    and not a sort, since a tenant that never answers would hold the front of a sort for
    good.
    """
    posted = posted or {}

    def weight(task):
        last = (history.get(task.label) or {}).get('last_answered')
        days = max(0, _days_since(last, today)) if last else UNREACHABLE_DAYS
        return (1 + days) * (1 + posted.get(_labelled_board(task.label)[0], 0))

    slots = [i for i, task in enumerate(tasks) if task.scraper is scrape_workday]
    drawn = sorted(slots, key=lambda i: rng.random() ** (1 / weight(tasks[i])), reverse=True)
    order = list(range(len(tasks)))
    for slot, i in zip(slots, drawn, strict=True):
        order[slot] = i
    return order


# A quick scrape reads the boards that answer with one or two requests, which
# held 239 of the 428 open rows on 2026-12-22 and took 103 of that evening
# scrape's 1,374 worker-seconds. The sites it leaves out are searched term by
# term, and Jibe asks for five seconds between requests.
QUICK_SCRAPERS = (*SIMPLE_BOARDS.values(), scrape_amazon, scrape_simplify)
# How many Workday tenants a quick scrape asks: the places where one in six
# answers, against one in forty past them (see `asking_order`).
QUICK_WORKDAY_TENANTS = 8


def quick_selection(tasks, order):
    """Cut a run down to a quick scrape's boards.

    Returns (tasks, order, unasked): the boards to scrape in config order, the
    order to start them in, and the companies with a board left out.
    """
    workday = [i for i in order if tasks[i].scraper is scrape_workday]
    chosen = sorted([i for i, task in enumerate(tasks) if task.scraper in QUICK_SCRAPERS]
                    + workday[:QUICK_WORKDAY_TENANTS])
    place = {i: n for n, i in enumerate(chosen)}
    unasked = {_labelled_board(task.label)[0]
               for i, task in enumerate(tasks) if i not in place}
    return [tasks[i] for i in chosen], [place[i] for i in order if i in place], unasked


def scrape_boards(tasks, workers=SCRAPE_WORKERS, order=None):
    """Run every board on a thread pool, yielding results in `tasks` order.

    `order` is the order boards start in, `tasks` order without one. Results
    come back in config order (not start or completion order), which keeps
    `raw_jobs` and the dedup passes downstream on the same sequence a
    sequential sweep produced, and keeps the log readable run to run. Results
    stream as boards finish, so a stalled run still shows how far it got.
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        running = {i: pool.submit(run_board, tasks[i])
                   for i in (range(len(tasks)) if order is None else order)}
        for i in range(len(tasks)):
            yield running.pop(i).result()


def _turned_down_before(job, readings):
    # A req read, accepted and since closed can join again once it loads, so a
    # stored accept keeps it among the postings that wait.
    if job.get('board') != 'Workday':
        return False
    key = posting_key('Workday', job.get('url', ''))
    stored = readings.postings.get(key, {}) if readings is not None else {}
    return key in _described and stored.get('verdict') != reader.ACCEPT


def _defer(job, deferred, readings):
    # Counted as waiting, four Software Engineering Institute reqs that had been
    # read and turned down made 16 of the 23 deferrals in four full scrapes, and
    # hid Arete 'Cyber Threat Intelligence Intern', which had not been read.
    before = _turned_down_before(job, readings)
    print(f'  DEFERRED [{"read-before" if before else "detail"}] '
          f'{_oneline(job["company"])} — {_oneline(job["title"])}')
    if deferred is not None and not before:
        deferred.append(job)


def insert_new_listings(listings, raw_jobs, seen, sec_flags, today, deferred=None,
                        readings=None):
    """Add each accepted posting that no row holds yet, and revive blanked rows.

    Mutates `listings` and `seen` and returns (added_rows, revived_rows).
    `sec_flags` maps a posting id to its board's `security_company` flag.
    Each posting deferred for a failed detail fetch is appended to `deferred`
    when one is given, except one an earlier run read and turned down.

    A seen posting is skipped only while a row already holds its normalized
    URL, dedup key or fingerprint, or, for a Workday posting, an open
    Community row lists its req id (`_community_req`). Skipping every seen
    id, as this once did, meant a row that the stored-row pass dropped or
    the orphan pass retired never came back while its posting stayed live,
    since each run re-stamped the id. Such a posting goes back through
    `evaluate_job` instead. That is stable: a row the re-eval pass drops
    this run fails the same gates here, since `evaluate_job` is `judge_job`
    without the intern and flag leniency the re-eval pass adds, and a row
    the repair pass folded carries the key of the row it folded into.

    A posting whose detail fetch failed and that no row holds is deferred:
    neither added nor stamped seen, so the next run fetches it again. An
    internship behind a host that refused the fetch is the exception. Its title
    settles its level and the experience gate exempts it, so it joins when the
    reader accepts the title. Any other failure can mean the req has closed.

    With `readings`, a posting the reader or the maintainer rejects, or the
    reader is unsure of, stays off the board and unseen. One the reader could
    not answer joins on the title rules, and `read_stored_listings` reads its
    row on a later run. The title rules alone put Microsoft 'SoC Integration
    Engineer', a chip role, on the board on 2026-12-12.
    """
    existing_urls = {normalize_url(e.get('url', '')) for e in listings if e.get('url')}
    # Secondary key catches the same role reposted per-location under distinct
    # req-ID URLs (e.g. one "Intern - Software Engineer" ×10) that URL dedup
    # can't see. Location stays in the key so genuinely different sites remain
    # separate rows.
    existing_keys = {listing_dedup_key(e.get('company', ''), e.get('role', ''),
                                       e.get('location', '')) for e in listings}
    existing_fps = {job_fingerprint(e.get('company', ''), e.get('source', ''), e['url'])
                    for e in listings if e.get('url')} - {None}
    community_reqs = {_community_req(e['url']) for e in listings
                      if e.get('url') and e.get('source') == 'Community'} - {None}
    # An Eightfold or Phenom site fronts its employer's Workday reqs under its
    # own URLs and titles, so only the req id ties its posting to a row that
    # links to Workday: NVIDIA's Eightfold 'PhD Research Intern, Agentic
    # Cybersecurity - Summer 2027' (JR2031797) went on beside its Simplify row.
    workday_reqs = {(e.get('company', '').casefold(), _workday_req(e['url']))
                    for e in listings if e.get('url') and not e.get('closed')}
    # Rows a dead-link sweep blanked; a still-live posting revives them so a
    # 403/transient false positive self-heals instead of staying 🔒 forever.
    blanked = {listing_dedup_key(e.get('company', ''), e.get('role', ''),
                                 e.get('location', '')): e
               for e in listings if not e.get('url')}
    open_keys = {listing_dedup_key(e.get('company', ''), e.get('role', ''),
                                   e.get('location', ''))
                 for e in listings if e.get('url') and not e.get('closed')}
    added_rows = []
    revived_rows = []

    for job in raw_jobs:
        jid = job['id']
        url = job.get('url', '')
        job = {**job, **{field: _strip_controls(job.get(field) or '')
                         for field in ('company', 'title', 'location')}}
        location = normalize_location(job.get('location', ''))
        key = listing_dedup_key(job['company'], job.get('title', ''), location)
        # The fingerprint catches a Workday req whose URL and location both
        # moved, which neither the URL nor the key can see.
        fingerprint = job_fingerprint(job['company'], job.get('board', ''), url)
        held = ((url and normalize_url(url) in existing_urls)
                or (fingerprint and fingerprint in existing_fps)
                or (community_reqs and url
                    and _req_identity(job.get('board', ''), normalize_url(url))
                    in community_reqs)
                or (job.get('ats_req')
                    and (job['company'].casefold(), job['ats_req']) in workday_reqs))
        on_board = held or key in existing_keys
        if jid in seen and on_board and key not in blanked:
            continue
        # The scraper asks for a candidate's description because its title
        # alone cannot settle the experience gate, and a 429 or 5xx on that
        # request admitted a 6-year 'Security Engineer II' as early career.
        # Left off the board and unstamped, the posting is fetched again next run.
        # A held posting adds nothing either way, so it needs no deferral.
        unread = job.get('detail_failed') and not held
        verdict, reason = judge_job(
            job.get('title', ''), job.get('location', ''),
            job.get('description', ''), sec_flags.get(jid, False),
            job.get('intern_hint', False),
        )
        title_decides = (readings is not None and job.get('detail_refused')
                         and verdict is not None and verdict[0] == 'intern')
        if unread and not title_decides:
            _defer(job, deferred, readings)
            continue
        if verdict is None:
            # The one gate that reads an internship's description. Unrecorded,
            # a tenant refused every other run would add the row on its title
            # and drop it on its description, over and over.
            if reason == 'facility-security' and readings is not None and url:
                readings.reject_title(posting_key(job.get('board', ''), url), job,
                                      'The description is physical or facility security work.')
            continue
        level, category = verdict

        if not url:
            # Don't record a URL-less posting as seen — otherwise it's skipped
            # forever even after the ATS later populates the URL.
            continue
        joins_board = not on_board or (key in blanked and not held and key not in open_keys)
        if readings is not None and joins_board:
            label = f'{_oneline(job["company"])} — {_oneline(job["title"])}'
            from_simplify = job.get('board') == 'Simplify'
            own = _own_board_reading(readings, url) if from_simplify else None
            if own is not None:
                # The employer's board usually gave the reader the description, so its
                # reading decides the Simplify copy, and a held copy keeps that
                # reading stored past KEEP_DAYS while the tenant stays refused.
                own['seen'] = readings.today
                if own.get('verdict') != reader.ACCEPT:
                    print(f'  HELD [{own.get("by")}-{own.get("verdict")}] {label}: own board')
                    continue
            else:
                reading = readings.settle(posting_key(job.get('board', ''), url), job,
                                          sec_flags.get(jid, False),
                                          ask=(reader.has_description(job) or from_simplify
                                               or unread))
                if reading is None:
                    if unread:
                        _defer(job, deferred, readings)
                        continue
                    if from_simplify:
                        # A Simplify posting never gains a description, and the title
                        # rules alone accepted Samsung 'Memory Subsystem Intern - SoC
                        # Architecture', so it waits for a reading.
                        print(f'  HELD [unread] {label}')
                        continue
                    if readings.reader_on:
                        # An API key with no credit left answers nothing for days, and
                        # the board must keep taking new rows through that.
                        print(f'  UNREAD [reader] {label}')
                elif reading.verdict != reader.ACCEPT:
                    print(f'  HELD [{reading.by}-{reading.verdict}] {label}: '
                          f'{_oneline(reading.reason)}')
                    continue
        seen[jid] = today
        # ExtraHop's Dallas req moved from 'Dallas, TX' to 'Remote | Dallas, TX',
        # the key of a closed row, and reviving it put the open row's url on
        # two rows, which failed check_outputs and lost two scrapes. An open
        # row holding the key fails the same check.
        if key in blanked and not held and key not in open_keys:
            row = blanked.pop(key)
            row['url'] = url
            # A company that moved ATS revives on its new board; a stale source
            # left the row orphaned again on the next run, RETIRED then REVIVED
            # every run. A Community row hands over too: left Community, one
            # past check_links' 120-day age-out was closed every morning and
            # revived every evening. On its board's source the vanished pass
            # owns it from here.
            if job.get('board'):
                row['source'] = job['board']
            row.pop('closed', None)
            row.pop('closed_date', None)
            # Clear the absence streak too: a revived row that later vanishes
            # again must earn a fresh VANISHED_DAYS grace period, not inherit a
            # months-old stamp and retire on the next run.
            row.pop('missing_since', None)
            existing_urls.add(normalize_url(url))
            if fingerprint:
                existing_fps.add(fingerprint)
            revived_rows.append(row)
            print(f'  REVIVED {_oneline(job["company"])} — {_oneline(job["title"])}')
            continue
        if on_board:
            continue
        existing_urls.add(normalize_url(url))
        existing_keys.add(key)
        if fingerprint:
            existing_fps.add(fingerprint)

        row = {
            'company': job['company'],
            'role': job['title'].strip(),
            'location': location,
            'type': level,
            'category': category,
            'clearance': requires_clearance(job.get('title', ''),
                                            job.get('description', '')),
            'url': url,
            'source': job.get('board', ''),
            'date_added': today,
        }
        # check_outputs.py re-judges each new row's stored form and fails the
        # whole run on one it rejects, which dropped every other new row and
        # closure from two scrapes over one Cleveland row. Skip it here instead.
        if is_rejected_title(row['role']) or not is_us_location(row['location']):
            print(f'  SKIPPED [stored-form] {_oneline(job["company"])} — '
                  f'{_oneline(job["title"])} @ {_oneline(location)!r}')
            continue
        listings.append(row)
        added_rows.append(row)
        print(f'  NEW [{level}] {_oneline(job["company"])} — {_oneline(job["title"])} '
              f'@ {_oneline(job.get("location", ""))}')
    return added_rows, revived_rows


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description='Scrape ATS boards for early-career US cyber roles.')
    parser.add_argument('--dry-run', action='store_true',
                        help='scrape + classify but write no files and skip the '
                             'README rebuild — safe to run locally')
    parser.add_argument('--board',
                        help='only run this ATS (e.g. greenhouse, workday, '
                             'eightfold, phenom, jibe, amazon, simplify) for fast '
                             'local iteration')
    parser.add_argument('--limit', type=int,
                        help='only scrape the first N configured companies per board')
    parser.add_argument('--quick', action='store_true',
                        help='only scrape the boards that answer in a request or two, plus '
                             f'{QUICK_WORKDAY_TENANTS} Workday tenants')
    return parser.parse_args(argv)


def main():
    args = parse_args()
    if args.dry_run:
        print('DRY RUN — no files will be written\n')

    try:
        with open('companies.yml') as f:
            config = yaml.safe_load(f) or {}
    except Exception as e:
        print(f'ERROR: Failed to load companies.yml: {e}')
        sys.exit(1)

    seen = load_seen_jobs()
    try:
        overrides = override_index(reader.load_overrides())
    except ValueError as e:
        print(f'ERROR: {e}')
        sys.exit(1)
    raw_jobs = []
    sec_flags = {}
    # Read from the whole config, not this run's tasks, so a --board run still
    # judges every stored row against its company's current flag.
    company_flags = security_company_flags(config)
    board_stats = []

    _described.clear()
    _described.update(load_described(reader.load_postings()))
    tasks = build_tasks(config, board=args.board, limit=args.limit)
    started = time.monotonic()
    order = asking_order(tasks, load_board_baseline(), datetime.now().strftime('%Y-%m-%d'),
                         Counter(row.get('company', '') for row in load_listings()))
    unasked = set()
    if args.quick:
        tasks, order, unasked = quick_selection(tasks, order)
    for result in scrape_boards(tasks, order=order):
        print(f'Checking {_oneline(result["label"])}... {result["status"]} '
              f'({result["count"]} postings, {result["seconds"]:.1f}s)')
        for job in result['jobs']:
            # A Simplify posting carries its own employer's flag.
            flag = job.pop('security_company', result['security_company'])
            sec_flags[job['id']] = flag
            # Amazon has no companies.yml entry to read.
            company_flags.setdefault(job['company'], flag)
        raw_jobs.extend(result['jobs'])
        board_stats.append({**{key: result[key] for key in ('label', 'status', 'count', 'refused')},
                            'partial': any(job.get('partial_sweep') for job in result['jobs'])})
    print(f'\nScraped {len(tasks)} board(s) in {time.monotonic() - started:.0f}s')

    # Only a full run may roll the baseline — a --board/--limit run holds counts
    # for a subset and would blind the zero-regression check for the rest.
    full_run = not (args.dry_run or args.board or args.limit or args.quick)
    today = datetime.now().strftime('%Y-%m-%d')
    report_board_health(board_stats, today, persist=full_run)
    if args.quick and not (args.dry_run or args.board or args.limit):
        save_answers(board_stats, today)
    terms_summary = report_workday_terms(_workday_terms)
    if terms_summary:
        print('\n'.join(terms_summary))
        step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if step_summary:
            with open(step_summary, 'a') as f:
                f.write('\n'.join(terms_summary) + '\n')
    print(f'\nScraped {len(raw_jobs)} raw postings; filtering...')
    # A Simplify posting carries no description and may share its URL with a
    # row another board owns, so the passes that judge or read a stored row
    # match only postings from the employers' own boards.
    own_jobs = [job for job in raw_jobs if job.get('board') != 'Simplify']

    listings = load_listings()
    # check_outputs judges this run's closes against main's listings.json, so
    # the mass-close limit is read off the board as the run found it.
    open_at_start = sum(1 for e in listings if not e.get('closed') and e.get('url'))

    # Before any pass below removes a row. RTX posted 'Embedded Security Software
    # Engineer I (Onsite)' in Tewksbury, El Segundo and Tucson on one day, and
    # purging the closed Tewksbury row renumbered the other two, moving a
    # student's Applied mark on El Segundo onto Tucson.
    stamp_twins(listings)

    # Drop long-closed rows so the board doesn't accumulate dead postings.
    listings, purged = purge_stale_listings(listings, today)
    if purged:
        print(f'Purged {purged} stale closed listing(s)')

    # Let normalizer improvements reach already-scraped rows; a location is
    # otherwise only normalized once, when the row lands.
    renormalized = renormalize_locations(listings)
    if renormalized:
        print(f'Renormalized {renormalized} location(s)')
    scrubbed = scrub_control_characters(listings)
    if scrubbed:
        print(f'Stripped control characters from {scrubbed} row(s)')

    # Let classifier improvements reach already-scraped listings (title-only).
    reclass_flags = {**simplify_owner_flags(listings, board_owners(config)), **company_flags}
    listings, reclass_changes, rejected = reclassify_listings(listings, reclass_flags)
    for company, role, old, new in reclass_changes:
        print(f'  RECLASSIFY [{old} -> {new}] {_oneline(company)} — {_oneline(role)}')
    reclassified = len(reclass_changes)

    # Re-judge each row against its live posting with the full pipeline, so a
    # description, location or flag rule reaches rows inserted before it: a
    # pre-gate "Engineer II @ 6 yrs" row would otherwise sit here forever
    # (issue #11), as would a category or 🇺🇸 flag set at insert.
    # A company with any failed or crashed board is judged like a partial sweep.
    # So is one with a board this run did not ask: another of its boards
    # answering says nothing about that board's rows.
    failed_companies = failed_board_companies(board_stats)
    # The re-eval and vanished passes both ask Workday about the same missed
    # rows; one detail request per row per run serves both.
    probed = {}

    def probe(url):
        if url not in probed:
            probed[url] = workday_posting(url)
        return probed[url]

    listings, reevaluated, refreshed = reevaluate_stored_listings(
        listings, own_jobs, company_flags, probe=probe, failed_companies=failed_companies)
    drops = rejected + reevaluated
    for entry, reason in drops:
        print(f'  DROP [{reason}] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')
    for entry, field, old, new in refreshed:
        label = f'{_oneline(entry.get("company", ""))} — {_oneline(entry.get("role", ""))}'
        if field == 'type':
            print(f'  RECLASSIFY [{old} -> {new}] {label}')
        else:
            print(f'  REFRESHED [{field}] {label}: {old!r} -> {new!r}')
    relevelled = sum(1 for _, field, _, _ in refreshed if field == 'type')
    reclassified += relevelled
    drop_counts = Counter(reason for _, reason in drops)

    # A location the normalizer destroyed cannot be recovered by normalizing it
    # again, so re-read it off the live posting. Runs after the drop passes so a
    # row leaving the board this run is not logged as repaired first.
    listings, repaired, folded = repair_broken_locations(listings, own_jobs)
    for entry, before, after in repaired:
        print(f'  REPAIRED [location] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}: {before!r} -> {after!r}')
    for entry in folded:
        print(f'  DROP [duplicate-after-repair] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')

    # Retire rows whose req has left its board's feed. Nothing else can retire a
    # Workday/Ashby/Oracle/Greenhouse row: those hosts answer 200 for a job that
    # no longer exists, so check_links.py never sees one die.
    # On a full run report_board_health has already rolled this run into the
    # baseline; a dry or partial run reads it one run behind, which only keeps.
    # A quick scrape asks one of GDIT's two Workday boards, and neither that
    # board's answer nor its silence says anything about the other one's rows.
    judged = [e for e in listings if e.get('company') not in unasked]
    vanished = retire_vanished_listings(
        judged, raw_jobs, today, long_silent_boards(board_stats, load_board_baseline()),
        probe=lambda url: probe(url)[0], failed_companies=failed_companies)
    for entry in vanished:
        print(f'  RETIRED [vanished] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')
    # The orphan pass tells a renamed company from a dropped one by finding its
    # req in this run's postings, which a quick scrape did not all fetch.
    orphaned, renamed = (([], []) if args.quick
                         else retire_orphaned_listings(listings, config, today, own_jobs))
    for entry in orphaned:
        print(f'  RETIRED [orphaned] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')
    # Rows of a host that has not answered for UNREACHABLE_DAYS, closed in
    # batches of half the mass-close limit so the rest of the run's closes fit
    # under it and every run still commits.
    # A quick scrape asks one of a company's two Workday boards, which cannot
    # show that both are gone.
    unreachable = (set() if args.quick
                   else unreachable_boards(board_stats, load_board_baseline(), today))
    # A repaired location, a folded duplicate or a renamed company moves a
    # row's key, which the guard counts as a close too.
    closed_so_far = sum(len(x) for x in (vanished, orphaned, drops, folded, repaired, renamed))
    stale, waiting = retire_unreachable_listings(
        listings, unreachable, today, unreachable_cap(open_at_start, closed_so_far))
    for entry in stale:
        print(f'  RETIRED [unreachable] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')
    if unreachable:
        print(f'  {len(unreachable)} board(s) unreachable for {UNREACHABLE_DAYS}+ days: '
              + ', '.join(sorted(f'{c} ({a})' for c, a in unreachable))
              + f'; closed {len(stale)} row(s), {waiting} wait for the next run')
    for entry, old in renamed:
        print(f'  RENAMED [company] {_oneline(old)} -> {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')

    # A dry run never calls the reader, so two dry runs of one tree agree and
    # compare_runs.py stays an equivalence proof.
    reader_enabled = bool(os.environ.get('ANTHROPIC_API_KEY')) and not args.dry_run
    readings = reader.Readings(reader.load_postings(), overrides, today,
                               reader=reader.connect() if reader_enabled else None)
    deferred = []
    added_rows, revived_rows = insert_new_listings(listings,
                                                   uncovered_simplify_jobs(raw_jobs, unasked),
                                                   seen, sec_flags, today,
                                                   deferred, readings)
    # After the insert, so a backlog of unread rows never spends the reader's
    # time budget ahead of a new posting.
    closed_so_far += len(stale)
    listings, unposted, unread = read_stored_listings(
        listings, own_jobs, readings, company_flags,
        min(STORED_READS_PER_RUN, unreachable_cap(open_at_start, closed_so_far)))
    for entry, reason in unposted:
        print(f'  DROP [{reason}] {_oneline(entry.get("company", ""))} — '
              f'{_oneline(entry.get("role", ""))}')
    drops += unposted
    drop_counts.update(reason for _, reason in unposted)

    stamped = stamp_last_checked(listings, load_board_baseline(), today)

    # Refresh last-seen for every still-live id, then expire the stale ones.
    for job in raw_jobs:
        if job['id'] in seen:
            seen[job['id']] = today
    seen = prune_seen(seen, today)

    added, revived = len(added_rows), len(revived_rows)

    # `missing_since` stamps land on rows that stay, so a run that only starts a
    # streak still has to save listings.json or the streak resets every run.
    pending = sum(1 for e in listings if e.get('missing_since'))
    changed = (added or reclassified or revived or purged or drops or refreshed
               or renormalized or scrubbed or repaired or folded or vanished or orphaned
               or stale or renamed or pending or stamped)
    dropped_by = ', '.join(f'{n} {reason}' for reason, n in sorted(drop_counts.items()))
    # A detail endpoint that fails every run while the list endpoint answers
    # stops every new candidate and leaves its board 'ok', so the summary
    # counts deferrals. Left off at zero, a run with none prints its usual line.
    deferral = f', deferred {len(deferred)} on a failed detail fetch' if deferred else ''
    reading_line = (f'Reader {"on" if readings.reader_on else "off"}: read {readings.read} '
                    f'posting(s), {readings.unanswered} unanswered, '
                    f'{unread} open row(s) unread')
    print(f'\nAdded {added} new listing(s), revived {revived}, '
          f'reclassified {reclassified}, purged {purged}, '
          f'repaired {len(repaired)} location(s) + folded {len(folded)} duplicate(s), '
          f'retired {len(vanished)} vanished ({pending} more missing) + {len(orphaned)} orphaned '
          f'+ {len(stale)} unreachable, '
          f'dropped {len(drops)} ({dropped_by or "none"}), '
          f'refreshed {len(refreshed) - relevelled} category or clearance field(s){deferral}')
    print(reading_line)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a') as f:
            f.write(f'- {reading_line}\n')

    if args.dry_run:
        print('[dry-run] no files written; skipping README rebuild')
        print('Done')
        return

    if changed:
        save_listings(listings)
        rebuild_readme.main()

    save_seen_jobs(seen)
    save_described(_described, today)
    readings.save(quick=args.quick)
    events_file = os.environ.get('RUN_EVENTS_FILE')
    if events_file:
        write_run_events(events_file, added_rows, revived_rows, vanished + orphaned + stale)
    print('Done')


if __name__ == '__main__':
    main()
