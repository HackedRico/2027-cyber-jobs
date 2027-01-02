#!/usr/bin/env python3
"""Parser tests for the ATS scrapers, run offline against mocked HTTP.

    python .github/scripts/test_scrapers.py

Exercises the response-shape handling that only broke in production before —
location extraction, pagination stops, intern hints, schema drift, and the
retry/backoff fetch layer — without touching the network.
"""
import contextlib
import html
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import testkit  # noqa: F401

sys.path.insert(0, str(Path(__file__).parent))
import check_links  # noqa: E402
import check_outputs  # noqa: E402
import check_slugs  # noqa: E402
import classify  # noqa: E402
import compare_runs  # noqa: E402
import responses  # noqa: E402
import scrape_jobs as sj  # noqa: E402

# No real backoff/politeness sleeps during tests.
sj.time.sleep = lambda *a, **k: None

failures = 0


def check(name, got, want):
    global failures
    if got != want:
        failures += 1
        print(f'FAIL {name}: got {got!r}, want {want!r}')


# --- greenhouse_location (pure) ------------------------------------------------
check('greenhouse_location prefers offices over a workplace label',
      sj.greenhouse_location({'location': {'name': 'Hybrid'},
                              'offices': [{'name': 'Austin, TX'}]}),
      'Austin, TX')
check('greenhouse_location keeps a real location',
      sj.greenhouse_location({'location': {'name': 'New York, NY'}}),
      'New York, NY')
check('greenhouse_location reads Job Posting Location metadata',
      sj.greenhouse_location({'location': {'name': 'Remote'}, 'offices': [],
                              'metadata': [{'name': 'Job Posting Location',
                                            'value': ['Reston, VA']}]}),
      'Reston, VA')


def test_greenhouse_location_reads_only_location_fields():
    """Dropbox 'Career Page Allocation' and Fastly 'Work Location Type' are not places."""
    def loc(label, *metadata):
        return sj.greenhouse_location({'location': {'name': label}, 'offices': [],
                                       'metadata': [{'name': n, 'value': v}
                                                    for n, v in metadata]})
    check('a non-location field holding "location" is ignored',
          loc('Hybrid', ('Career Page Allocation', 'Sales'), ('Location Cost Tier', 'Mid'),
              ('Work Location Type', 'Hybrid'), ('Location Type', 'On-Site')),
          'Hybrid')
    check('the real location fields are read and joined',
          loc('Hybrid', ('Location Type', 'Hybrid'), ('Primary Location', 'Austin, TX'),
              ('Additional Locations', ['Boston, MA']),
              ('Additional Job Post Location', ['Reston, VA'])),
          'Austin, TX; Boston, MA; Reston, VA')


# --- scrape_greenhouse ---------------------------------------------------------
# The Job Board API sends `content` HTML-escaped: '&lt;p&gt;' for '<p>'.
@responses.activate
def test_greenhouse():
    responses.get(
        'https://boards-api.greenhouse.io/v1/boards/acme/jobs',
        json={'jobs': [{'id': 1, 'title': 'Security Engineer',
                        'location': {'name': 'Remote'},
                        'offices': [{'name': 'Austin, TX'}],
                        'absolute_url': 'https://x/1',
                        'content': html.escape('<p>desc</p>')}]})
    jobs = sj.scrape_greenhouse('Acme', 'acme')
    check('greenhouse parses one job', len(jobs), 1)
    check('greenhouse uses offices for location', jobs[0]['location'], 'Austin, TX')
    check('greenhouse id', jobs[0]['id'], 'greenhouse_acme_1')
    check('greenhouse stores the posting html', jobs[0]['description'], '<p>desc</p>')


@responses.activate
def test_greenhouse_entities_reach_the_gates():
    """'5+&nbsp;years' arrives as '5+&amp;nbsp;years' and read as no floor at all."""
    def posting(n, title, body):
        return {'id': n, 'title': title, 'location': {'name': 'Austin, TX'},
                'absolute_url': GH_JOBS.format('acme', n), 'content': html.escape(body)}
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': [
        posting(1, 'Security Engineer I', '<p>Join our detection team.</p>'
                '<ul><li>5+&nbsp;years of experience in security engineering</li></ul>'),
        posting(2, 'Security Analyst I', '<p>Entry level SOC role.</p>'
                '<p>Must be a U.S.&nbsp;citizen.</p>')]})
    jobs = sj.scrape_greenhouse('Acme', 'acme')
    added, _ = sj.insert_new_listings([], jobs, {}, {}, '2026-10-29')
    check('the escaped years floor keeps the 5-year req off the board',
          [r['role'] for r in added], ['Security Analyst I'])
    check('the escaped citizenship line sets clearance',
          [r['clearance'] for r in added], [True])


@responses.activate
def test_greenhouse_http_error_returns_none():
    # A real 404 carries a JSON body; a bodiless mock reached None through the
    # non-JSON retry even with the status check gone.
    responses.get('https://boards-api.greenhouse.io/v1/boards/dead/jobs', status=404,
                  json={'status': 404, 'error': 'Job not found'})
    check('greenhouse 404 -> None', sj.scrape_greenhouse('Dead', 'dead'), None)


# --- scrape_lever --------------------------------------------------------------
@responses.activate
def test_lever():
    responses.get(
        'https://api.lever.co/v0/postings/acme',
        json=[
            {'id': 'a', 'text': 'Security Analyst', 'country': 'US',
             'categories': {'location': 'Austin, TX', 'commitment': 'Full-time'},
             'hostedUrl': 'https://jobs.lever.co/acme/a', 'descriptionPlain': ''},
            {'id': 'b', 'text': 'Security Analyst', 'country': 'CA',  # dropped
             'categories': {'location': 'Toronto'}, 'hostedUrl': 'x'},
            {'id': 'c', 'text': 'Security Engineer', 'country': 'US',
             'categories': {'location': 'Remote', 'commitment': 'Internship'},
             'hostedUrl': 'https://jobs.lever.co/acme/c'},
            {'id': 'd', 'text': 'Security Engineer II', 'country': 'US',
             'categories': {'location': 'Austin, TX',
                            'commitment': 'Full-time (Internal Transfer Eligible)'},
             'hostedUrl': 'https://jobs.lever.co/acme/d'},
            {'id': 'e', 'text': 'Security Engineer II', 'country': 'US',
             'categories': {'location': 'Austin, TX', 'commitment': 'International Assignment'},
             'hostedUrl': 'https://jobs.lever.co/acme/e'},
        ])
    jobs = sj.scrape_lever('Acme', 'acme')
    check('lever drops non-US', len(jobs), 4)
    check('lever intern_hint from commitment, never from Internal or International',
          [j['intern_hint'] for j in jobs], [False, True, False, False])


@responses.activate
def test_lever_reads_all_locations():
    """Saviynt files a Vancouver + Milpitas req under country CA."""
    def posting(pid, country, primary, *others):
        return {'id': pid, 'text': 'Security Engineer', 'country': country,
                'categories': {'location': primary, 'allLocations': [primary, *others]},
                'hostedUrl': f'https://jobs.lever.co/acme/{pid}'}
    responses.get('https://api.lever.co/v0/postings/acme', json=[
        posting('a', 'CA', 'Vancouver', 'Milpitas, California'),
        posting('b', 'US', 'Wichita Metro Area', 'San Diego, California', 'Dallas, Texas'),
        posting('c', 'CA', 'Vancouver'),
        posting('d', 'DK', 'Remote Denmark', 'Remote Sweden'),
        {'id': 'e', 'text': 'Security Analyst', 'country': 'US',
         'categories': {'location': 'Austin, TX'}, 'hostedUrl': 'x'},
        # A bare remote names no country, so the GB country decides.
        posting('f', 'GB', 'Remote'),
        posting('g', 'CA', 'Flexible / Remote'),
        posting('h', 'CA', 'Remote', 'Remote (US)'),
        posting('i', 'US', 'Remote'),
    ])
    jobs = sj.scrape_lever('Acme', 'acme')
    check('lever joins allLocations and skips only a req with no US site',
          [(j['id'], j['location']) for j in jobs],
          [('lever_acme_a', 'Vancouver; Milpitas, California'),
           ('lever_acme_b', 'Wichita Metro Area; San Diego, California; Dallas, Texas'),
           ('lever_acme_e', 'Austin, TX'), ('lever_acme_h', 'Remote; Remote (US)'),
           ('lever_acme_i', 'Remote')])
    check('each kept req passes the US filter',
          [sj.is_us_location(j['location']) for j in jobs], [True] * 5)


# --- scrape_ashby --------------------------------------------------------------
@responses.activate
def test_ashby():
    responses.get(
        'https://api.ashbyhq.com/posting-api/job-board/acme',
        json={'jobs': [
            {'id': 'x', 'title': 'Security Engineer', 'location': 'Austin, TX',
             'secondaryLocations': [{'location': 'Remote (US)'}],
             'jobUrl': 'https://jobs.ashbyhq.com/acme/x', 'employmentType': 'FullTime'},
            {'id': 'y', 'title': 'Security Intern', 'location': 'Boston, MA',
             'employmentType': 'Intern', 'isListed': False},  # unlisted -> skipped
        ]})
    jobs = sj.scrape_ashby('Acme', 'acme')
    check('ashby skips unlisted', len(jobs), 1)
    check('ashby merges secondary locations',
          jobs[0]['location'], 'Austin, TX; Remote (US)')


@responses.activate
def test_ashby_schema_drift_warns(capsys=None):
    responses.get('https://api.ashbyhq.com/posting-api/job-board/acme',
                  json={'unexpected': []})
    jobs = sj.scrape_ashby('Acme', 'acme')  # missing both jobs/jobPostings keys
    check('ashby unknown schema -> empty list', jobs, [])


def _ashby_address(city, region, country='United States'):
    return {'postalAddress': {'addressLocality': city, 'addressRegion': region,
                              'addressCountry': country}}


@responses.activate
def test_ashby_falls_back_to_the_postal_address():
    """Bare 'San Mateo' and 'North America' failed the US check beside a US address."""
    responses.get('https://api.ashbyhq.com/posting-api/job-board/acme', json={'jobs': [
        {'id': 'a', 'title': 'Security Engineer', 'location': 'San Mateo',
         'address': _ashby_address('San Mateo', 'California'),
         'secondaryLocations': [
             {'location': 'Ann Arbor', 'address': _ashby_address('Ann Arbor', 'Michigan')},
             {'location': 'London', 'address': _ashby_address('London', 'Greater London',
                                                              'United Kingdom')}]},
        {'id': 'b', 'title': 'Security Analyst', 'location': 'North America',
         'address': {'postalAddress': {'addressCountry': 'United States'}}},
        {'id': 'c', 'title': 'Security Engineer', 'location': 'San Francisco',
         'address': _ashby_address('San Francisco', 'California')},
        {'id': 'd', 'title': 'Security Engineer', 'location': 'Toronto',
         'address': _ashby_address('Toronto', 'Ontario', 'Canada')},
        {'id': 'e', 'title': 'Product Security Engineer', 'location': 'United States & Canada',
         'address': _ashby_address('San Francisco', 'California')},
        {'id': 'f', 'title': 'Security Engineer', 'location': '',
         'address': _ashby_address('Oakland', 'CA')},
    ]})
    jobs = sj.scrape_ashby('Acme', 'acme')
    check('ashby builds City, ST from a US address when the label fails',
          [j['location'] for j in jobs],
          ['San Mateo, CA; Ann Arbor, MI; London', 'North America; United States',
           'San Francisco', 'Toronto', 'United States & Canada; United States',
           'Oakland, CA'])
    check('only the US postings pass the US filter',
          [sj.is_us_location(j['location']) for j in jobs],
          [True, True, True, False, True, True])


@responses.activate
def test_ashby_address_does_not_move_a_foreign_label():
    """A head-office address in San Francisco put 'EMEA' and 'London, UK' in the US,
    and a bare 'Remote' beside a Toronto address read as Remote (US). The address's
    own city is not a foreign place: 'Vienna' in 'Vienna, VA (Hybrid)' read as Austria.
    A posting remote at both a US and a Toronto address read 'Remote; Remote (Canada)',
    which is foreign."""
    sf = _ashby_address('San Francisco', 'California')
    responses.get('https://api.ashbyhq.com/posting-api/job-board/acme', json={'jobs': [
        {'id': 'a', 'title': 'Security Engineer', 'location': 'EMEA', 'address': sf},
        {'id': 'b', 'title': 'Security Engineer', 'location': 'Remote - Canada', 'address': sf},
        {'id': 'c', 'title': 'Security Engineer', 'location': 'London, UK', 'address': sf},
        {'id': 'd', 'title': 'Security Engineer Intern', 'location': 'Remote',
         'isRemote': True, 'address': _ashby_address('Toronto', 'Ontario', 'Canada')},
        {'id': 'e', 'title': 'Security Engineer', 'location': 'Remote', 'address': sf},
        {'id': 'f', 'title': 'Security Engineer', 'location': 'Waterloo',
         'address': _ashby_address('Waterloo', 'Iowa')},
        {'id': 'g', 'title': 'Security Engineer Intern', 'location': 'Vienna, VA (Hybrid)',
         'address': _ashby_address('Vienna', 'Virginia')},
        {'id': 'h', 'title': 'Security Engineer I', 'location': 'Remote',
         'address': {'postalAddress': {'addressCountry': 'United States'}},
         'secondaryLocations': [{'location': 'Remote', 'address': _ashby_address(
             'Toronto', 'Ontario', 'Canada')}]},
    ]})
    jobs = sj.scrape_ashby('Acme', 'acme')
    check('a foreign label keeps its own place and a bare remote takes the country',
          [j['location'] for j in jobs],
          ['EMEA', 'Remote - Canada', 'London, UK', 'Remote (Canada)', 'Remote (United States)',
           'Waterloo, IA', 'Vienna, VA (Hybrid); United States',
           'Remote (United States); Remote (Canada)'])
    check('only the US-address remotes and the two US cities pass the US filter',
          [sj.is_us_location(j['location']) for j in jobs],
          [False, False, False, False, True, True, True, True])


# --- scrape_smartrecruiters (pagination) --------------------------------------
@responses.activate
def test_smartrecruiters_pagination_short_page_stops():
    # One short page (< limit) must stop the loop even if totalFound lies.
    responses.get(
        'https://api.smartrecruiters.com/v1/companies/Acme/postings',
        json={'content': [{'id': '1', 'name': 'Security Engineer',
                           'location': {'country': 'us', 'city': 'Austin',
                                        'region': 'TX'}}],
              'totalFound': 999})
    jobs = sj.scrape_smartrecruiters('Acme', 'Acme')
    check('smartrecruiters short page stops', len(jobs), 1)
    check('smartrecruiters location', jobs[0]['location'], 'Austin, TX')


# --- check_slugs SmartRecruiters id probe --------------------------------------
@responses.activate
def test_check_slugs_flags_unknown_smartrecruiters_id():
    # The postings API returns 200 and an empty list for a made-up id, so only
    # the careers page's 302 tells a typo from a quiet board.
    responses.get('https://careers.smartrecruiters.com/zzqnotarealco987', status=302,
                  headers={'Location': 'https://jobs.smartrecruiters.com/'})
    responses.get('https://careers.smartrecruiters.com/Acme', body='<html></html>')
    check('check_slugs flags a redirecting SmartRecruiters id',
          check_slugs._smartrecruiters_id_unknown('zzqnotarealco987'), True)
    check('check_slugs passes a real SmartRecruiters id',
          check_slugs._smartrecruiters_id_unknown('Acme'), False)


# --- scrape_oracle -------------------------------------------------------------
@responses.activate
def test_oracle():
    responses.get(
        'https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/'
        'recruitingCEJobRequisitions',
        json={'items': [{'TotalJobsCount': 1, 'requisitionList': [
            {'Id': '77', 'Title': 'Cybersecurity Analyst',
             'PrimaryLocation': 'Austin, TX, United States',
             'secondaryLocations': [{'Name': 'Remote'}]}]}]})
    jobs = sj.scrape_oracle('Acme', 'acme.fa.us2.oraclecloud.com', 'CX_1')
    check('oracle parses one req', len(jobs), 1)
    check('oracle id', jobs[0]['id'], 'oracle_acme.fa.us2.oraclecloud.com_CX_1_77')
    check('oracle merges locations', jobs[0]['location'],
          'Austin, TX, United States; Remote')


# --- fetch_json retry/backoff --------------------------------------------------
@responses.activate
def test_fetch_json_retries_transient():
    responses.get('https://api.test/x', status=503)          # attempt 1: retry
    responses.get('https://api.test/x', json={'ok': True})   # attempt 2: success
    check('fetch_json retries 503 then succeeds',
          sj.fetch_json('https://api.test/x', label='t'), {'ok': True})


@responses.activate
def test_fetch_json_gives_up_on_404():
    responses.get('https://api.test/y', status=404, json={'error': 'Not Found'})
    check('fetch_json 404 -> None', sj.fetch_json('https://api.test/y', label='t'), None)


@responses.activate
def test_fetch_json_retries_5xx():
    """One transient Workday 502 ended a whole search term."""
    responses.post('https://api.test/wd', status=502)
    responses.post('https://api.test/wd', json={'jobPostings': []})
    check('fetch_json retries a 502 then succeeds',
          sj.fetch_json('https://api.test/wd', method='POST', label='t'),
          {'jobPostings': []})
    responses.get('https://api.test/down', status=500)
    check('fetch_json gives up on a 500 that persists',
          sj.fetch_json('https://api.test/down', label='t'), None)
    check('fetch_json tries a persistent 500 MAX_RETRIES times',
          len([c for c in responses.calls if c.request.url.endswith('/down')]),
          sj.MAX_RETRIES)


# --- SSRF: config host components must be validated (no network call) ---------
def test_slug_validation_blocks_host_reparenting():
    check('recruitee rejects a slug with /', sj.scrape_recruitee('X', 'evil.com/'), None)
    check('pinpoint rejects a slug with @', sj.scrape_pinpoint('X', 'a@b'), None)
    check('workday rejects a tenant with /', sj.scrape_workday('X', 'evil.com/', 'wd5', 'B'), None)
    check('oracle rejects a host with a path', sj.scrape_oracle('X', 'evil.com/x', 'CX_1'), None)
    # Outside responses, so a scraper that skips its guard raises NetworkAccess
    # instead of failing on an unmocked url and returning None anyway.
    check('jibe rejects a host with a path', sj.scrape_jibe('X', 'evil.com/x'), None)


# --- a total failure is None (FAILED), not [] (empty board) -------------------
@responses.activate
def test_workday_total_failure_returns_none():
    responses.post('https://t.wd5.myworkdayjobs.com/wday/cxs/t/B/jobs', status=500)
    check('workday all-fetch-fail -> None', sj.scrape_workday('X', 't', 'wd5', 'B'), None)
    # A migrated tenant (Comcast, Walmart in triage-board) answers 410 with a
    # JSON body, which must read as a failed board, not an empty one.
    responses.post('https://m.wd5.myworkdayjobs.com/wday/cxs/m/B/jobs', status=410,
                   json={'errorCode': 'ERR_TENANT_MIGRATED', 'httpStatus': 410})
    check('workday 410 ERR_TENANT_MIGRATED -> None', sj.scrape_workday('X', 'm', 'wd5', 'B'),
          None)


# --- pagination keeps going when the total field is absent --------------------
def _at_offset(offset):
    # responses serves unmatched mocks in order whatever the query, so a pager
    # that never advanced its offset still read page two. ServiceNow's 449
    # SmartRecruiters postings take five pages.
    return [responses.matchers.query_param_matcher({'offset': str(offset)}, strict_match=False)]


@responses.activate
def test_smartrecruiters_missing_total_keeps_paging():
    page1 = {'content': [{'id': str(i), 'name': 'Security Engineer',
                          'location': {'country': 'us', 'city': 'Austin', 'region': 'TX'}}
                         for i in range(100)]}  # full page, NO totalFound
    page2 = {'content': [{'id': 'x', 'name': 'Security Analyst',
                          'location': {'country': 'us', 'remote': True}}]}  # short page
    responses.get('https://api.smartrecruiters.com/v1/companies/Acme/postings', json=page1,
                  match=_at_offset(0))
    responses.get('https://api.smartrecruiters.com/v1/companies/Acme/postings', json=page2,
                  match=_at_offset(100))
    jobs = sj.scrape_smartrecruiters('Acme', 'Acme')
    check('smartrecruiters paged past a full first page with no total', len(jobs), 101)


@responses.activate
def test_smartrecruiters_remote_is_us_only_for_us_postings():
    """Sectigo's remote 'Software Engineer (Java)' is in Iasi, Romania."""
    def posting(pid, name, **loc):
        return {'id': pid, 'name': name, 'location': loc}
    responses.get('https://api.smartrecruiters.com/v1/companies/Sectigo/postings', json={
        'totalFound': 4, 'content': [
            posting('1', 'Software Engineer (Java)', city='Iași', region='IS', country='ro',
                    remote=True, fullLocation='Iași, IS, Romania'),
            posting('2', 'Network Engineer', city='Manchester', region='England',
                    country='gb', remote=True),
            posting('3', 'Channel Sales Engineer', city='Austin', region='TX', country='us',
                    remote=True),
            posting('4', 'Security Analyst', city='Roseland', region='NJ', country='us',
                    remote=False)]})
    jobs = sj.scrape_smartrecruiters('Sectigo', 'Sectigo')
    check('smartrecruiters skips remote postings outside the US',
          [(j['title'], j['location']) for j in jobs],
          [('Channel Sales Engineer', 'Remote (US)'), ('Security Analyst', 'Roseland, NJ')])


RECRUITEE_API = 'https://aikidosecurity.recruitee.com/api/offers/'


def _recruitee_offer(oid, title, sites, remote=False, **extra):
    """An offer in the live shape: flat fields from the first site plus `locations`."""
    code, state, city, country = sites[0]
    offer = {'id': oid, 'slug': f'offer-{oid}', 'title': title, 'remote': remote,
             'city': city, 'country': country, 'country_code': code, 'state_code': state,
             'state_name': state, 'careers_url': f'https://aikidosecurity.recruitee.com/o/{oid}',
             'locations': [{'country_code': c, 'state_code': s, 'city': ci, 'country': co}
                           for c, s, ci, co in sites],
             'description': '<p>Join the team.</p>', 'requirements': ''}
    offer.update(extra)
    return offer


@responses.activate
def test_recruitee_reads_state_sites_and_description():
    """Aikido's remote Customer Success Engineers in Romania and Dubai read as US."""
    ro = ('RO', 'B', 'Bucharest', 'Romania')
    responses.get(RECRUITEE_API, json={'offers': [
        _recruitee_offer(1, 'Customer Success Engineer Romania', [ro], remote=True),
        _recruitee_offer(2, 'Customer Success Engineer Dubai',
                         [('AE', 'DU', 'Dubai', 'United Arab Emirates')], remote=True),
        _recruitee_offer(3, 'Security Engineer I', [('US', 'VA', 'Herndon', 'United States')],
                         requirements='<p>0 to 2 years of experience.</p>'),
        _recruitee_offer(4, 'Channel Business Manager Austin',
                         [('US', 'TX', 'Austin', 'United States')], remote=True),
        _recruitee_offer(5, 'Analyst Relations Lead',
                         [('BE', 'VOV', 'Ghent', 'Belgium'),
                          ('US', 'IL', 'Chicago', 'United States')]),
        _recruitee_offer(6, 'Site Reliability Engineer', [('BE', 'VOV', 'Ghent', 'Belgium')]),
    ]})
    jobs = sj.scrape_recruitee('Aikido Security', 'aikidosecurity')
    check('recruitee keeps only offers with a US site, remote or not',
          [(j['title'], j['location']) for j in jobs],
          [('Security Engineer I', 'Herndon, VA'),
           ('Channel Business Manager Austin', 'Remote (US)'),
           ('Analyst Relations Lead', 'Ghent, Belgium; Chicago, IL')])
    check('a US city with its state code passes the US filter',
          [sj.is_us_location(j['location']) for j in jobs], [True, True, True])
    check('recruitee joins description and requirements', jobs[0]['description'],
          '<p>Join the team.</p>\n<p>0 to 2 years of experience.</p>')
    check('an offer with no requirements keeps its description alone',
          jobs[1]['description'], '<p>Join the team.</p>')
    check('a flat-field offer with no locations[] still reads its state',
          sj.recruitee_location({'city': 'Herndon', 'country': 'United States',
                                 'state_code': 'VA'}), 'Herndon, VA')


# --- amazon splits its experience bars out of `description` -------------------
def test_amazon_description_includes_qualifications():
    """amazon.jobs keeps the years bars in basic/preferred_qualifications.

    Reading only `description` made every Amazon req look like it stated no
    floor, so "Security Engineer II @ 4+ years" landed on the board as
    earlycareer (issue #11).
    """
    job = {
        'description': 'The AppSec Security Engineer evaluates service design.',
        'basic_qualifications': '4+ years of experience in information security',
        'preferred_qualifications': '2+ years of AWS experience',
    }
    body = sj._amazon_description(job)
    check('amazon description keeps the posting body',
          'AppSec Security Engineer' in body, True)
    check('amazon description carries the basic bar',
          '4+ years of experience in information security' in body, True)
    check('amazon description labels the sections so the gate can tell them apart',
          body.index('BASIC QUALIFICATIONS') < body.index('PREFERRED QUALIFICATIONS'),
          True)
    check('amazon over-experienced req is now rejected',
          classify.evaluate_job('Security Engineer II', 'Seattle, WA', body), None)
    # A posting with only the two optional fields empty must still round-trip.
    check('amazon description with no qualification fields',
          sj._amazon_description({'description': 'Body only.'}), 'Body only.')


# --- stored rows are re-judged against their live posting ---------------------
GH_JOBS = 'https://boards.greenhouse.io/{}/jobs/{}'


def _stored(company, role, n, kind='earlycareer', **extra):
    row = {'company': company, 'role': role, 'location': 'Austin, TX', 'type': kind,
           'category': 'Security Engineering', 'clearance': False,
           'url': GH_JOBS.format(company.lower(), n), 'source': 'Greenhouse'}
    row.update(extra)
    return row


def _live(company, title, n, description='', location='Austin, TX', **extra):
    job = {'id': f'gh-{company}-{n}', 'company': company, 'title': title,
           'location': location, 'url': GH_JOBS.format(company.lower(), n),
           'board': 'Greenhouse', 'description': description}
    job.update(extra)
    return job


def _reevaluate(listings, raw, flags=None):
    kept, dropped, refreshed = sj.reevaluate_stored_listings(listings, raw, flags or {})
    return (kept, [(e['company'], e['role'], reason) for e, reason in dropped],
            [(e['role'], field, old, new) for e, field, old, new in refreshed])


def test_reevaluate_drops_rows_the_pipeline_now_rejects():
    listings = [
        # Admitted on a security_company flag the company has since lost.
        _stored('Jumio', 'Research Engineer - Machine Learning & Robotics', 1,
                kind='newgrad', category='Engineering @ Security Co'),
        # An AI flat title whose posting states no years.
        _stored('Anthropic', 'Safeguards Enforcement Analyst, Child Safety', 2),
        _stored('Acme', 'Security Engineer II', 3),
        _stored('ExtraHop', 'Support Engineer I - UK', 4, location='Remote (US)'),
        _stored('Acme', 'SOC Analyst I', 5),
    ]
    raw = [
        _live('Jumio', 'Research Engineer - Machine Learning & Robotics', 1,
              'Join our new grad research team.'),
        _live('Anthropic', 'Safeguards Enforcement Analyst, Child Safety', 2,
              'Minimum years of experience: Years of experience required will correlate '
              'with the internal job level requirements.'),
        _live('Acme', 'Security Engineer II', 3, 'Requires 6+ years of experience.'),
        _live('ExtraHop', 'Support Engineer I - UK', 4, 'Support our customers.',
              location='Remote | United Kingdom'),
        _live('Acme', 'SOC Analyst I', 5, 'Requires 1+ year of experience.'),
    ]
    kept, dropped, _ = _reevaluate(listings, raw, {'Jumio': False, 'ExtraHop': True})
    check('re-evaluation drops each row with the gate that failed', dropped, [
        ('Jumio', 'Research Engineer - Machine Learning & Robotics', 'not-cyber'),
        ('Anthropic', 'Safeguards Enforcement Analyst, Child Safety', 'no-level'),
        ('Acme', 'Security Engineer II', 'over-experienced'),
        ('ExtraHop', 'Support Engineer I - UK', 'non-us-location'),
    ])
    check('re-evaluation keeps the row that still passes', [e['role'] for e in kept],
          ['SOC Analyst I'])


def test_reevaluate_refreshes_category_type_and_clearance():
    listings = [
        _stored('Acme', 'SOC Analyst I', 1, category='Security Engineering'),
        _stored('Acme', 'Cyber Analyst', 2, kind='earlycareer'),
        _stored('Acme', 'Security Engineer I', 3, clearance=False),
        _stored('Acme', 'Security Engineer I', 4, location='Reston, VA', clearance=True),
    ]
    raw = [
        _live('Acme', 'SOC Analyst I', 1, 'Monitor alerts.'),
        _live('Acme', 'Cyber Analyst', 2, 'Open to new graduates of 2026 programs.'),
        _live('Acme', 'Security Engineer I', 3,
              'Must hold an active TS/SCI clearance.'),
        _live('Acme', 'Security Engineer I', 4, 'Build detection tooling.',
              location='Reston, VA'),
    ]
    kept, dropped, refreshed = _reevaluate(listings, raw)
    check('refresh drops nothing', dropped, [])
    check('refresh rewrites category, type and clearance from the live posting', refreshed, [
        ('SOC Analyst I', 'category', 'Security Engineering', 'SOC & Detection'),
        ('Cyber Analyst', 'type', 'earlycareer', 'newgrad'),
        ('Security Engineer I', 'clearance', False, True),
        ('Security Engineer I', 'clearance', True, False),
    ])
    check('refresh writes the new values onto the rows',
          [(e['category'], e['type'], e['clearance']) for e in kept],
          [('SOC & Detection', 'earlycareer', False),
           ('Security Engineering', 'newgrad', False),
           ('Security Engineering', 'earlycareer', True),
           ('Security Engineering', 'earlycareer', False)])


def test_reevaluate_guardrails_keep_rows():
    listings = [
        # No live match on a board that did return postings.
        _stored('Acme', 'SOC Analyst I', 1),
        # A company whose board returned nothing this run.
        _stored('Ghost', 'Research Engineer - Machine Learning & Robotics', 2,
                kind='newgrad'),
        # Flat title whose level came from a description the live copy lacks.
        _stored('Acme', 'Security Engineer', 3),
        # Community rows carry a maintainer's judgment.
        _stored('Acme', 'Senior Staff Security Architect', 4, source='Community'),
        # Interns keep their type even when the live title reads otherwise.
        _stored('Acme', 'Security Engineer', 5, kind='intern'),
        # A blank live location says nothing about where the job is.
        _stored('Acme', 'Cyber Analyst I', 6),
    ]
    raw = [
        _live('Acme', 'Security Engineer', 3, '   '),
        _live('Acme', 'Senior Staff Security Architect', 4, 'Requires 10+ years.'),
        _live('Acme', 'Security Engineer', 5, 'Requires 6+ years of experience.'),
        _live('Acme', 'Cyber Analyst I', 6, 'Entry level.', location=''),
    ]
    kept, dropped, refreshed = _reevaluate(listings, raw, {'Ghost': False})
    check('guardrails drop nothing', dropped, [])
    check('guardrails keep every row', len(kept), len(listings))
    check('guardrails refresh nothing on a Community row or an intern type',
          [r for r in refreshed if r[1] == 'type' or r[0].startswith('Senior')], [])
    check('an intern row stays an intern', kept[4]['type'], 'intern')


def test_reevaluate_matches_a_moved_req_by_dedup_key():
    # Only a row with no fingerprint may be matched by key: a fingerprinted
    # row missing from the feed is not judged by a sibling req.
    listings = [_stored('Acme', 'Security Engineer II', 1,
                        url='https://acme.example/careers/security-engineer-ii')]
    moved = [dict(_live('Acme', 'Security Engineer II', 1,
                        'Requires 6+ years of experience.'),
                  url='https://acme.example/careers?id=77', board='')]
    _, dropped, _ = _reevaluate(listings, moved)
    check('row matched by dedup key when the req URL changed', len(dropped), 1)


# --- a req that leaves its board's feed is retired ----------------------------
def test_job_fingerprint_reads_every_ats_url_shape():
    cases = [
        # Greenhouse's own host, and a company-hosted board where the path
        # carries no req id at all and only gh_jid identifies the posting.
        ('Acme', 'Greenhouse', 'https://boards.greenhouse.io/acme/jobs/4242', '4242'),
        ('Acme', 'Greenhouse', 'https://acme.com/careers/jobs/99?gh_jid=4242', '4242'),
        ('Acme', 'Lever',
         'https://jobs.lever.co/acme/59991dcb-2ca8-46d4-9b89-0d1b00e3e5eb',
         '59991dcb-2ca8-46d4-9b89-0d1b00e3e5eb'),
        ('Acme', 'Ashby',
         'https://jobs.ashbyhq.com/acme/b9dee2a0-9bb3-447e-9bce-2b1bed784e5b',
         'b9dee2a0-9bb3-447e-9bce-2b1bed784e5b'),
        ('Acme', 'Workday',
         'https://acme.wd1.myworkdayjobs.com/External/job/Austin-TX/Cyber-Eng_R123',
         'R123'),
        ('Acme', 'Oracle',
         'https://x.fa.us8.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/2615114',
         '2615114'),
        ('Amazon', 'Amazon Jobs',
         'https://www.amazon.jobs/en/jobs/10464931/security-engineer-ii', '10464931'),
        ('Acme', 'SmartRecruiters',
         'https://jobs.smartrecruiters.com/Acme/114671999', '114671999'),
    ]
    for company, source, url, want in cases:
        check(f'fingerprint {source}', sj.job_fingerprint(company, source, url),
              (company, source, want))
    # Anything unrecognized yields None, which exempts the row from retirement
    # rather than guessing an id and deleting the wrong listing.
    check('unknown URL shape has no fingerprint',
          sj.job_fingerprint('Acme', 'Greenhouse', 'https://acme.com/careers'), None)
    check('blank url has no fingerprint', sj.job_fingerprint('Acme', 'Lever', ''), None)
    # Two boards may both number a req 4242; the company keeps them apart.
    check('fingerprints are company-scoped',
          sj.job_fingerprint('Other', 'Greenhouse',
                             'https://boards.greenhouse.io/other/jobs/4242')
          != sj.job_fingerprint('Acme', 'Greenhouse',
                                'https://boards.greenhouse.io/acme/jobs/4242'), True)


def _listing(company, role, url, source='Greenhouse', **extra):
    row = {'company': company, 'role': role, 'location': 'Austin, TX',
           'type': 'earlycareer', 'source': source, 'url': url}
    row.update(extra)
    return row


def test_retire_vanished_listings():
    listings = [
        _listing('Acme', 'Still Open', 'https://boards.greenhouse.io/acme/jobs/1'),
        _listing('Acme', 'Just Vanished', 'https://boards.greenhouse.io/acme/jobs/2'),
        _listing('Acme', 'Long Gone', 'https://boards.greenhouse.io/acme/jobs/3',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Briefly Missing', 'https://boards.greenhouse.io/acme/jobs/4',
                 missing_since='2026-09-09'),
        _listing('Acme', 'Back Again', 'https://boards.greenhouse.io/acme/jobs/5',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Maintainer Pick', 'https://boards.greenhouse.io/acme/jobs/6',
                 source='Community'),
        _listing('Acme', 'Already Closed', '', closed=True),
        _listing('Acme', 'No Req Id', 'https://acme.com/careers'),
        # Ghost's board returned nothing this run — a broken slug must not
        # retire everything behind it.
        _listing('Ghost', 'Unverifiable', 'https://boards.greenhouse.io/ghost/jobs/9',
                 missing_since='2026-09-01'),
    ]
    raw = [
        {'company': 'Acme', 'board': 'Greenhouse',
         'url': 'https://boards.greenhouse.io/acme/jobs/1'},
        {'company': 'Acme', 'board': 'Greenhouse',
         'url': 'https://boards.greenhouse.io/acme/jobs/5'},
    ]
    retired = sj.retire_vanished_listings(listings, raw, '2026-09-10')
    check('only the long-missing row retires', [e['role'] for e in retired],
          ['Long Gone'])

    by_role = {e['role']: e for e in listings}
    check('retired row is blanked and closed',
          (by_role['Long Gone']['url'], by_role['Long Gone']['closed'],
           by_role['Long Gone']['closed_date'], 'missing_since' in by_role['Long Gone']),
          ('', True, '2026-09-10', False))
    check('a row still in the feed carries no streak',
          by_role['Still Open'].get('missing_since'), None)
    check('a newly missing row only starts its streak',
          (by_role['Just Vanished'].get('missing_since'),
           by_role['Just Vanished'].get('closed')),
          ('2026-09-10', None))
    check('a row missing for under VANISHED_DAYS keeps its original stamp',
          (by_role['Briefly Missing']['missing_since'],
           by_role['Briefly Missing'].get('closed')),
          ('2026-09-09', None))
    check('a reappearing row has its streak cleared',
          by_role['Back Again'].get('missing_since'), None)
    check('community, already-closed, unfingerprintable and unhealthy-board rows '
          'are untouched',
          [(e['role'], e.get('missing_since'), e.get('closed')) for e in listings
           if e['role'] in ('Maintainer Pick', 'Already Closed', 'No Req Id',
                            'Unverifiable')],
          [('Maintainer Pick', None, None), ('Already Closed', None, True),
           ('No Req Id', None, None), ('Unverifiable', '2026-09-01', None)])


def test_retire_vanished_needs_the_whole_board_not_one_posting():
    """A board that returns SOME postings still retires only what it did not return."""
    listings = [
        _listing('Acme', 'Gone', 'https://boards.greenhouse.io/acme/jobs/1',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Present', 'https://boards.greenhouse.io/acme/jobs/2',
                 missing_since='2026-09-01'),
    ]
    raw = [{'company': 'Acme', 'board': 'Greenhouse',
            'url': 'https://boards.greenhouse.io/acme/jobs/2'}]
    retired = sj.retire_vanished_listings(listings, raw, '2026-09-10')
    check('partial board retires only the absent req',
          [e['role'] for e in retired], ['Gone'])


def _simplify_row(row_id, company, title, url, **extra):
    row = {'id': row_id, 'company_name': company, 'title': title, 'url': url,
           'locations': ['Austin, TX'], 'active': True, 'is_visible': True}
    row.update(extra)
    return row


@responses.activate
def test_simplify_names_each_employer_as_companies_yml_does():
    interns, new_grad = (url for url, _ in sj.SIMPLIFY_FEEDS)
    responses.get(interns, json=[
        _simplify_row('a1', 'General Dynamics Information Technology', 'Cyber Intern',
                      'https://gdit.wd5.myworkdayjobs.com/en-US/External_Career_Site/job/X_R1'),
        _simplify_row('a6', 'Carnegie Mellon University', 'Agentic Development Intern',
                      'https://gdit.wd5.myworkdayjobs.com/cmu/job/X_R2'),
        _simplify_row('a2', 'Nintendo', 'Platform Security Intern',
                      'https://boards.greenhouse.io/nintendo/jobs/7',
                      locations=['Redmond, WA', 'Remote in USA']),
        _simplify_row('a3', 'Closed Co', 'Security Intern', 'https://x.example/1', active=False),
        _simplify_row('a4', 'Hidden Co', 'Security Intern', 'https://x.example/2',
                      is_visible=False),
        _simplify_row('a5', 'Plain Co', 'Security Intern', 'http://x.example/3'),
    ])
    responses.get(new_grad, json=[
        _simplify_row('b1', 'Acme Security', 'Software Engineer I',
                      'https://jobs.ashbyhq.com/acme/0f6b2f8e-1111-2222-3333-444455556666'),
    ])
    owners = sj.board_owners({
        'workday': [{'name': 'GDIT', 'tenant': 'gdit', 'instance': 'wd5',
                     'board': 'External_Career_Site'}],
        'ashby': [{'name': 'Acme', 'slug': 'acme', 'security_company': True}]})
    jobs = sj.scrape_simplify(owners)
    check('simplify keeps open, visible https rows and names configured employers our way',
          [(j['id'], j['company'], j['security_company'], j['intern_hint'], j['board'])
           for j in jobs],
          [('simplify_a1', 'GDIT', False, True, 'Simplify'),
           ('simplify_a6', 'Carnegie Mellon University', False, True, 'Simplify'),
           ('simplify_a2', 'Nintendo', False, True, 'Simplify'),
           ('simplify_b1', 'Acme', True, False, 'Simplify')])
    check('simplify joins a row\'s locations', jobs[2]['location'], 'Redmond, WA; Remote in USA')



def test_an_eu_greenhouse_link_names_its_board_owner():
    owners = sj.board_owners({'greenhouse': [{'name': 'Veeam', 'slug': 'veeamsoftware'}]})
    check('a Simplify link on the EU host is read as our board',
          [sj._board_owner(f'https://{host}/veeamsoftware/jobs/1', owners)
           for host in ('job-boards.eu.greenhouse.io', 'boards.eu.greenhouse.io')],
          [('Veeam', False)] * 2)


def test_simplify_rows_keep_their_board_owners_flag_after_a_rename():
    owners = sj.board_owners({'workday': [
        {'name': 'Entrust Corporation', 'tenant': 'entrust', 'instance': 'wd1',
         'board': 'EntrustCareers', 'security_company': True}]})
    rows = [
        {'company': 'Entrust', 'role': 'Firmware Engineer Co-op', 'type': 'intern',
         'source': 'Simplify',
         'url': 'https://entrust.wd1.myworkdayjobs.com/EntrustCareers/job/US/Firmware_R1'},
        {'company': 'TikTok', 'role': 'Machine Learning Engineer Intern - Trust and Safety',
         'type': 'intern', 'source': 'Simplify', 'url': 'https://lifeattiktok.com/search/1'},
        {'company': 'Entrust', 'role': 'Firmware Engineer Co-op', 'type': 'intern',
         'source': 'Workday', 'url': 'https://example.com/1'},
    ]
    flags = sj.simplify_owner_flags(rows, owners)
    check('a simplify row on a renamed board keeps its owner\'s flag', flags, {'Entrust': True})
    _, _, rejected = sj.reclassify_listings([dict(r) for r in rows[:2]],
                                            {**flags, 'Entrust Corporation': True})
    check('the re-check drops only the row admitted as a non-security company',
          [(e['company'], why) for e, why in rejected], [('TikTok', 'not-cyber')])


@responses.activate
def test_simplify_fails_whole_when_one_file_fails():
    interns, new_grad = (url for url, _ in sj.SIMPLIFY_FEEDS)
    responses.get(interns, json=[_simplify_row('a1', 'Acme', 'Security Intern',
                                               'https://x.example/1')])
    responses.get(new_grad, status=404)
    check('one failed simplify file fails the source', sj.scrape_simplify({}), None)


@responses.activate
def test_simplify_fails_whole_when_one_file_empties():
    interns, new_grad = (url for url, _ in sj.SIMPLIFY_FEEDS)
    responses.get(interns, json=[_simplify_row('a1', 'Acme', 'Security Intern',
                                               'https://x.example/1')])
    responses.get(new_grad, json=[_simplify_row('b1', 'Acme', 'Security Analyst I',
                                                'https://x.example/2', active=False)])
    check('a simplify file with no open rows fails the source, so its rows are not '
          'read as closed', sj.scrape_simplify({}), None)


def test_simplify_postings_yield_to_an_employer_that_answered_itself():
    raw = [{'company': 'Acme', 'board': 'Greenhouse', 'id': 'gh_1'},
           {'company': 'acme ', 'board': 'Simplify', 'id': 'simplify_1'},
           {'company': 'Boeing', 'board': 'Simplify', 'id': 'simplify_2'}]
    check('a simplify posting joins only for an employer no board of ours answered for',
          [j['id'] for j in sj.uncovered_simplify_jobs(raw)], ['gh_1', 'simplify_2'])


def test_retire_vanished_judges_simplify_rows_by_the_whole_feed():
    gone = 'https://boeing.wd1.myworkdayjobs.com/EXTERNAL_CAREERS/job/X/Cyber-Intern_R1'
    listings = [
        _listing('Boeing', 'Cyber Intern', gone, source='Simplify', missing_since='2026-09-01'),
        _listing('Boeing', 'Security Analyst I',
                 'https://boeing.wd1.myworkdayjobs.com/EXTERNAL_CAREERS/job/X/Analyst_R2',
                 source='Workday', missing_since='2026-08-01'),
    ]
    feed = [{'company': 'Tanium', 'board': 'Simplify', 'url': 'https://x.example/1'},
            {'company': 'Boeing', 'board': 'Simplify', 'url': 'https://x.example/2'}]
    retired = sj.retire_vanished_listings(listings, feed, '2026-09-10',
                                          probe=lambda url: None,
                                          failed_companies=frozenset({'Boeing'}))
    check('a simplify row closes once the feed drops it, though its employer failed; a '
          'simplify posting never vouches for that employer\'s own board',
          [e['role'] for e in retired], ['Cyber Intern'])
    listings = [_listing('Tanium', 'Gone Intern', 'https://x.example/9', source='Simplify',
                         missing_since='2026-09-01')]
    check('simplify rows wait while the feed did not answer',
          sj.retire_vanished_listings(listings, [], '2026-09-10'), [])
    stats = [{'label': 'Simplify (simplify/github)', 'status': 'FAILED', 'count': 0}]
    gone = sj.unreachable_boards(stats, {'Simplify (simplify/github)':
                                         {'last_answered': '2026-08-01'}}, '2026-09-10')
    retired, _ = sj.retire_unreachable_listings(listings, gone, '2026-09-10', 10)
    check('simplify rows close once the feed has been unreachable for UNREACHABLE_DAYS',
          [e['role'] for e in retired], ['Gone Intern'])


def test_repair_broken_locations():
    """A location the normalizer destroyed is re-read off the live posting."""
    wd = ('https://globalhr.wd5.myworkdayjobs.com/REC_RTX_Ext_Gateway/job/'
          'US-AZ-TUCSON-801--1151-E-Hermans-Rd--BLDG-801-External-Site/'
          'Systems-Security-Engineer-I_01874755')
    gh = 'https://boards.greenhouse.io/acme/jobs/'
    listings = [
        # The real regression: "US-AZ-TUCSON-801 ~ ..." became "Az" (#18) and
        # no amount of re-normalizing two letters brings Tucson back.
        _listing('RTX', 'Systems Security Engineer I', wd, source='Workday', location='Az'),
        # Already fine, and the live posting disagrees: must not be rewritten,
        # or a board that reorders a multi-location req churns the file forever.
        _listing('Acme', 'Healthy', gh + '1', location='Austin, TX'),
        # Broken, but a maintainer wrote it.
        _listing('Acme', 'Maintainer Pick', gh + '2', source='Community', location='Zz'),
        # Broken, but this run never saw the req / the live location is blank.
        _listing('Acme', 'Unseen', gh + '3', location='Zz'),
        _listing('Acme', 'No Live Location', gh + '4', location='Zz'),
        # Broken, but the URL carries no req id to match on.
        _listing('Acme', 'No Req Id', 'https://acme.com/careers', location='Zz'),
        # Broken, and the req has moved abroad: a US-only board must not gain a
        # London row because a repair pass rewrote it.
        _listing('Acme', 'Moved Abroad', gh + '5', location='Zz'),
        # Broken, and the live string only looks US once normalized. Ingestion
        # judges the raw string, so the repair must too.
        _listing('Acme', 'Offshore Remote', gh + '6', location='Zz'),
        # One wrecked part beside a healthy one is still a candidate.
        _listing('Acme', 'Half Wrecked', gh + '7', location='Az; Remote (US)'),
        # Repairing this row would give it the key 'Healthy' already holds, so it
        # is folded away instead of becoming a duplicate row on the board.
        _listing('Acme', 'Healthy', gh + '8', location='Tx'),
        # Mid-decay: still reads as US today, but the normalizer turns it into
        # "Ma" next run, so it is repaired now rather than after that happens.
        _listing('Acme', 'Decaying', gh + '9', location='Ma, US'),
    ]
    raw = [
        {'company': 'RTX', 'board': 'Workday', 'url': wd,
         'location': 'US-AZ-TUCSON-801 ~ 1151 E Hermans Rd ~ BLDG 801'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '1', 'location': 'Remote (US)'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '2', 'location': 'Austin, TX'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '4', 'location': '   '},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '5', 'location': 'London, UK'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '6',
         'location': 'Remote - India (US business hours)'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '7',
         'location': 'US-AZ-TUCSON-801 ~ 1151 E Hermans Rd; Remote (US)'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '8', 'location': 'Austin, TX'},
        {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '9',
         'location': 'US-MA-TEWKSBURY-TB1 ~ 50 Apple Hill Dr ~ ASSABET BLDG'},
    ]
    kept, repaired, folded = sj.repair_broken_locations(listings, raw)
    check('only destroyed locations with a US live posting are repaired',
          [(e['role'], before, after) for e, before, after in repaired],
          [('Systems Security Engineer I', 'Az', 'Tucson, AZ'),
           ('Half Wrecked', 'Az; Remote (US)', 'Tucson, AZ; Remote (US)'),
           ('Decaying', 'Ma, US', 'Tewksbury, MA')])
    check('a repair that would duplicate another row folds the row away',
          [(e['role'], e['location']) for e in folded], [('Healthy', 'Tx')])
    check('every other row keeps its stored location',
          {e['role']: e['location'] for e in kept},
          {'Systems Security Engineer I': 'Tucson, AZ', 'Healthy': 'Austin, TX',
           'Maintainer Pick': 'Zz', 'Unseen': 'Zz', 'No Live Location': 'Zz',
           'No Req Id': 'Zz', 'Moved Abroad': 'Zz', 'Offshore Remote': 'Zz',
           'Half Wrecked': 'Tucson, AZ; Remote (US)', 'Decaying': 'Tewksbury, MA'})
    check('the folded duplicate is gone from the kept rows', len(kept), len(listings) - 1)
    # Idempotent: a repaired row now reads as US, so a second pass skips it.
    check('a repaired row is not repaired again',
          sj.repair_broken_locations(kept, raw)[1:], ([], []))


# --- board orchestration: pooled scraping keeps config order -------------------
def test_scrape_boards_preserves_config_order():
    import threading
    release = threading.Event()

    def slow():
        release.wait(5)  # finishes after `fast`; map() must still yield it first
        return [{'id': 'slow_1'}]

    def fast():
        release.set()
        return [{'id': 'fast_1'}, {'id': 'fast_2'}]

    def crashes():
        raise RuntimeError('boom')

    tasks = [
        sj.BoardTask('Slow', slow, (), True),
        sj.BoardTask('Fast', fast, ()),
        sj.BoardTask('Broken', lambda: None, ()),
        sj.BoardTask('Crash', crashes, ()),
        sj.BoardTask('Empty', lambda: [], ()),
    ]
    results = list(sj.scrape_boards(tasks, workers=2))
    check('scrape_boards yields in config order, not completion order',
          [r['label'] for r in results], ['Slow', 'Fast', 'Broken', 'Crash', 'Empty'])
    check('scrape_boards statuses: None -> FAILED, raise -> CRASHED, [] -> zero',
          [r['status'] for r in results], ['ok', 'ok', 'FAILED', 'CRASHED', 'zero'])
    check('scrape_boards counts', [r['count'] for r in results], [1, 2, 0, 0, 0])
    check('scrape_boards carries the security_company flag',
          [r['security_company'] for r in results], [True, False, False, False, False])
    check('a crashed board contributes no postings', results[3]['jobs'], [])


def test_scrape_boards_starts_in_the_order_given():
    started = []

    def board(name):
        def run():
            started.append(name)
            return [{'id': name}]
        return sj.BoardTask(name, run, ())

    results = list(sj.scrape_boards([board('A'), board('B'), board('C')], workers=1,
                                    order=[2, 0, 1]))
    check('boards start in the given order', started, ['C', 'A', 'B'])
    check('and still come back in config order', [r['label'] for r in results], ['A', 'B', 'C'])


def _mixed_tasks():
    return [sj.BoardTask('G (greenhouse/g)', sj.scrape_greenhouse, ()),
            *(sj.BoardTask(f'W{n} (workday/w{n})', sj.scrape_workday, ()) for n in range(12)),
            sj.BoardTask('Two (workday/two)', sj.scrape_workday, ()),
            sj.BoardTask('Two (workday/two/Interns)', sj.scrape_workday, ()),
            sj.BoardTask('O (oracle/o)', sj.scrape_oracle, ()),
            sj.BoardTask('J (jibe/j)', sj.scrape_jibe, ()),
            sj.BoardTask('Simplify (simplify/github)', sj.scrape_simplify, ())]


def test_asking_order_favours_the_tenant_unanswered_longest():
    import random
    tasks = _mixed_tasks()
    history = {t.label: {'last_answered': '2026-12-22'} for t in tasks}
    history['W11 (workday/w11)'] = {'last_answered': '2026-11-23'}
    del history['W10 (workday/w10)']
    rng = random.Random(7)
    orders = [sj.asking_order(tasks, history, '2026-12-22', rng=rng) for _ in range(200)]
    check('every order asks every board once',
          all(sorted(o) == list(range(len(tasks))) for o in orders), True)
    check('only Workday boards move',
          all([o[0], *o[-3:]] == [0, 15, 16, 17] for o in orders), True)
    first = sj.Counter(tasks[o[1]].label for o in orders)
    check('the stalest tenant leads most often, then the one with no date',
          [label for label, _ in first.most_common(2)],
          ['W11 (workday/w11)', 'W10 (workday/w10)'])
    # AeroVironment had not answered in a month; a plain sort would give it the
    # front every run until it did.
    check('and leaves the lead to others some of the time', len(first) > 2, True)
    # Days alone gave Booz Allen Hamilton's turns to tenants with no cyber row.
    even = {t.label: {'last_answered': '2026-12-20'} for t in tasks}
    orders = [sj.asking_order(tasks, even, '2026-12-22', {'W3': 20, 'G': 50}, rng)
              for _ in range(200)]
    first = sj.Counter(tasks[o[1]].label for o in orders)
    check('among tenants equally stale, the one with rows leads most often',
          first.most_common(1)[0][0], 'W3 (workday/w3)')
    check('and rows move no other platform', all(o[0] == 0 for o in orders), True)


def test_quick_selection_keeps_the_fast_boards_and_a_few_tenants():
    tasks = _mixed_tasks()
    order = [0, *range(14, 0, -1), 15, 16, 17]
    chosen, starts, unasked = sj.quick_selection(tasks, order)
    labels = [t.label for t in chosen]
    check('the searched platforms and Jibe are left out',
          [x for x in labels if 'workday' not in x],
          ['G (greenhouse/g)', 'Simplify (simplify/github)'])
    check('the tenants at the front of the order are the ones asked',
          [chosen[i].label for i in starts][1:9],
          [tasks[i].label for i in order[1:9]])
    check('boards stay in config order', labels, [t.label for t in tasks if t.label in labels])
    check('a company with a board left out is unasked', {'O', 'J', 'W0', 'W5'} <= unasked, True)
    check('and one asked in full is not', 'W11' in unasked, False)
    chosen, _, unasked = sj.quick_selection(tasks, [0, 14, *range(1, 14), 15, 16, 17])
    check('a company with one of its two boards asked is still unasked',
          ('Two (workday/two/Interns)' in [t.label for t in chosen], 'Two' in unasked),
          (True, True))


def test_quick_scrape_holds_simplify_copies_of_boards_it_left_out():
    raw = [{'company': 'Acme', 'board': 'Greenhouse'}, {'company': 'Acme', 'board': 'Simplify'},
           {'company': 'Boeing', 'board': 'Simplify'}, {'company': 'Seagate', 'board': 'Simplify'}]
    check('a Simplify posting waits while its employer has a board unasked',
          [j['company'] for j in sj.uncovered_simplify_jobs(raw, {'Boeing '})
           if j['board'] == 'Simplify'], ['Seagate'])


def test_save_answers_records_answers_alone():
    original = sj.BOARD_BASELINE_FILE
    with tempfile.TemporaryDirectory() as folder:
        try:
            sj.BOARD_BASELINE_FILE = Path(folder) / 'baseline.json'
            sj.BOARD_BASELINE_FILE.write_text(json.dumps({
                'A (greenhouse/a)': {'count': 3, 'zero_runs': 5, 'empty_runs': 5,
                                     'last_nonzero': '2026-12-01', 'last_answered': '2026-12-20'},
                'B (workday/b)': {'count': 9, 'zero_runs': 4, 'empty_runs': 0,
                                  'last_nonzero': '2026-12-01', 'last_answered': '2026-12-01'},
                'C (oracle/c)': {'count': 2, 'zero_runs': 0, 'empty_runs': 0,
                                 'last_nonzero': '2026-12-21', 'last_answered': '2026-12-21'}}))
            before = sj.load_board_baseline()
            sj.save_answers([{'label': 'A (greenhouse/a)', 'status': 'ok', 'count': 4},
                             {'label': 'B (workday/b)', 'status': 'FAILED', 'count': 0}],
                            '2026-12-22')
            after = sj.load_board_baseline()
        finally:
            sj.BOARD_BASELINE_FILE = original
    check('an answer clears the streaks and stamps the day',
          (after['A (greenhouse/a)']['zero_runs'], after['A (greenhouse/a)']['last_answered']),
          (0, '2026-12-22'))
    check('a failure and an unasked board keep their entries',
          [after[k] for k in ('B (workday/b)', 'C (oracle/c)')],
          [before[k] for k in ('B (workday/b)', 'C (oracle/c)')])


def test_build_tasks_honors_board_and_limit():
    config = {
        'greenhouse': [{'name': 'A', 'slug': 'a', 'security_company': True},
                       {'name': 'B', 'slug': 'b'}, {'name': 'C', 'slug': 'c'}],
        'workday': [{'name': 'W', 'tenant': 'w', 'instance': 'wd5', 'board': 'Ext',
                     'search_terms': ['grc']}],
        'oracle': [{'name': 'O', 'host': 'o.fa.us2.oraclecloud.com', 'site': 'CX_1'}],
    }
    check('build_tasks walks boards in config order and ends with Amazon and Simplify',
          [t.label for t in sj.build_tasks(config)],
          ['A (greenhouse/a)', 'B (greenhouse/b)', 'C (greenhouse/c)', 'W (workday/w)',
           'O (oracle/o.fa.us2.oraclecloud.com/CX_1)', 'Amazon (amazon.jobs)',
           'Simplify (simplify/github)'])
    subset = sj.build_tasks(config, board='greenhouse', limit=2)
    check('--board/--limit narrow the task list',
          [(t.label, t.args, t.security_company) for t in subset],
          [('A (greenhouse/a)', ('A', 'a'), True), ('B (greenhouse/b)', ('B', 'b'), False)])
    workday = sj.build_tasks(config, board='workday')[0]
    check('workday task passes board and per-company search terms through',
          workday.args, ('W', 'w', 'wd5', 'Ext', False, ['grc']))


def test_board_health_streaks():
    """A dead board has to keep warning, not warn once and go quiet."""
    zero = [{'label': 'Acme', 'status': 'zero', 'count': 0}]
    # Regression: postings last run, none now.
    history, regressed, dead = sj.board_health(
        zero, {'Acme': {'count': 12, 'zero_runs': 0, 'last_nonzero': '2026-09-13'}},
        '2026-09-14')
    check('board_health reports a fresh regression', regressed, [('Acme', 12)])
    check('a one-run outage is not yet called dead', dead, [])
    check('the streak starts at one', history['Acme']['zero_runs'], 1)
    check('the last healthy date is carried forward',
          history['Acme']['last_nonzero'], '2026-09-13')

    # Keep it silent: the streak grows and the alert eventually fires, and
    # keeps firing — the old count-only baseline reported nothing from here on.
    for run in range(2, sj.ZERO_RUN_ALERT + 2):
        history, regressed, dead = sj.board_health(zero, history, '2026-09-14')
        check(f'run {run}: no repeat regression once the count is already 0',
              regressed, [])
        check(f'run {run}: streak', history['Acme']['zero_runs'], run)
        want = [('Acme', run, '2026-09-13')] if run >= sj.ZERO_RUN_ALERT else []
        check(f'run {run}: dead list', dead, want)

    # Recovery resets everything.
    history, regressed, dead = sj.board_health(
        [{'label': 'Acme', 'status': 'ok', 'count': 7}], history, '2026-09-20')
    check('a recovered board clears its streak', history['Acme'],
          {'count': 7, 'zero_runs': 0, 'empty_runs': 0, 'last_nonzero': '2026-09-20',
           'last_answered': '2026-09-20'})
    check('a recovered board is not reported dead', dead, [])


def test_a_failed_board_is_not_reported_empty():
    """The run summary says each listed board answered with an empty list, so a
    board a refused host or a crash failed must not be on it (89 Workday boards
    were, 2026-11-19). The failure still grows `zero_runs`, which keeps the
    health issue's failed-board line alive."""
    almost = sj.ZERO_RUN_ALERT - 1
    baseline = {'Acme': {'count': 0, 'zero_runs': almost, 'empty_runs': almost,
                         'last_nonzero': '2026-09-01'}}
    history, _, dead = sj.board_health(
        [{'label': 'Acme', 'status': 'FAILED', 'count': 0}], baseline, '2026-09-14')
    check('a failed run grows the zero streak but not the empty streak',
          (history['Acme']['zero_runs'], history['Acme']['empty_runs']),
          (sj.ZERO_RUN_ALERT, almost))
    check('and the board is not reported as empty', dead, [])
    history, _, dead = sj.board_health(
        [{'label': 'Acme', 'status': 'zero', 'count': 0}], baseline, '2026-09-14')
    check('an empty answer is reported with the empty streak',
          dead, [('Acme', sj.ZERO_RUN_ALERT, '2026-09-01')])
    # A baseline older than `empty_runs` is read by its zero streak, so an
    # upgrade does not restart every board's count from scratch.
    history, _, dead = sj.board_health(
        [{'label': 'Acme', 'status': 'zero', 'count': 0}],
        {'Acme': {'count': 0, 'zero_runs': almost, 'last_nonzero': None}}, '2026-09-14')
    check('an old baseline keeps its streak', dead, [('Acme', sj.ZERO_RUN_ALERT, None)])
    # A board at the alert that fails this run did not answer empty this run.
    history, _, dead = sj.board_health(
        [{'label': 'Acme', 'status': 'CRASHED', 'count': 0}],
        {'Acme': {'count': 0, 'zero_runs': 9, 'empty_runs': 9, 'last_nonzero': None}}, '2026-09-14')
    check('a board that failed this run is on the failed list, not the empty one', dead, [])


def test_a_refused_board_holds_its_count_until_the_host_answers():
    """A refusal says nothing about the board, so the regression it would mask is
    reported on the run the host answers empty instead of being lost."""
    had = {'Acme (workday/t)': {'count': 9, 'zero_runs': 0, 'empty_runs': 0, 'last_nonzero': '2026-09-13'}}
    refused = [{'label': 'Acme (workday/t)', 'status': 'FAILED', 'count': 0, 'refused': True}]
    history, regressed, _ = sj.board_health(refused, had, '2026-09-14')
    check('a refused run reports no regression', regressed, [])
    check('and holds the count while the zero streak grows',
          history['Acme (workday/t)'],
          {'count': 9, 'zero_runs': 1, 'empty_runs': 0, 'last_nonzero': '2026-09-13',
           'last_answered': '2026-09-14'})
    history, regressed, _ = sj.board_health(refused, history, '2026-09-15')
    check('a second refused run holds it still', (history['Acme (workday/t)']['count'], regressed), (9, []))
    history, regressed, _ = sj.board_health(
        [{'label': 'Acme (workday/t)', 'status': 'zero', 'count': 0}], history, '2026-09-16')
    check('the host answering empty reports the regression', regressed, [('Acme (workday/t)', 9)])
    check('and the count falls', history['Acme (workday/t)']['count'], 0)
    plain = [{'label': 'Acme (workday/t)', 'status': 'FAILED', 'count': 0}]
    history, regressed, _ = sj.board_health(plain, had, '2026-09-14')
    check('a failure that is not a refusal still regresses at once (a wrong slug 404s)',
          (regressed, history['Acme (workday/t)']['count']), ([('Acme (workday/t)', 9)], 0))


@responses.activate
def test_run_board_charges_a_refusal_to_its_board():
    """health.json names the boards a refused host failed, so the health issue
    can say "refused" once instead of listing 110 broken boards."""
    sj._refused_hosts.clear()
    sj._refused_boards.clear()
    responses.post(WD_API, status=403, headers=BOT_CHECK, body='<!DOCTYPE html>')
    other = 'https://u.wd5.myworkdayjobs.com/wday/cxs/u/B/jobs'
    responses.post(other, status=500)
    refused = sj.run_board(sj.BoardTask('Acme (workday/t)', sj.scrape_workday, ('Acme', 't', 'wd5', 'B')))
    down = sj.run_board(sj.BoardTask('Other (workday/u)', sj.scrape_workday, ('Other', 'u', 'wd5', 'B')))
    check('a bot check fails the board and charges it with the refusal',
          (refused['status'], refused['refused']), ('FAILED', True))
    check('a host that is down fails the board without a refusal',
          (down['status'], down['refused']), ('FAILED', False))
    # Two boards on one API host can both draw the refusal before either marks
    # it; the second's mark must still charge its board.
    sj._thread_local.board = 'Beta (greenhouse/beta)'
    sj._mark_refused('https://t.wd5.myworkdayjobs.com/wday/cxs/t/C/jobs', 'Beta', 'HTTP 403 (bot check)')
    sj._thread_local.board = None
    check('a refusal drawn after the host was marked still charges its board',
          sj._refused_boards.get('Beta (greenhouse/beta)'), 't.wd5.myworkdayjobs.com')
    del sj._refused_boards['Beta (greenhouse/beta)']
    # The second board on a refused host sends nothing, and is still charged.
    again = sj.run_board(sj.BoardTask('Acme early talent (workday/t/Early)', sj.scrape_workday,
                                      ('Acme', 't', 'wd5', 'Early')))
    check('a board skipped for an earlier refusal is charged too',
          (again['status'], again['refused'], len(responses.calls)), ('FAILED', True, 1 + sj.MAX_RETRIES * 5))
    check('the refusals are recorded by board',
          sj._refused_boards, {'Acme (workday/t)': 't.wd5.myworkdayjobs.com',
                               'Acme early talent (workday/t/Early)': 't.wd5.myworkdayjobs.com'})
    check('a probe outside a board sweep charges no board',
          (sj.workday_posting_state('https://t.wd5.myworkdayjobs.com/B/job/Austin-TX/SOC-Analyst-I_R1'),
           len(sj._refused_boards)), (None, 2))
    sj._refused_hosts.clear()
    sj._refused_boards.clear()


def test_board_health_stamps_the_last_answer():
    """`last_answered` is the clock `unreachable_boards` reads."""
    label = 'Acme (workday/acme)'
    run = lambda status, prev, today: sj.board_health(  # noqa: E731
        [{'label': label, 'status': status, 'count': 3 if status == 'ok' else 0}],
        {label: prev} if prev else {}, today)[0][label]['last_answered']
    old = {'count': 0, 'zero_runs': 2, 'last_nonzero': None}
    check('a board with postings answered today', run('ok', old, '2026-11-01'), '2026-11-01')
    check('an empty answer is an answer', run('zero', old, '2026-11-01'), '2026-11-01')
    answered = dict(old, last_answered='2026-10-20')
    check('a failed run holds the date', run('FAILED', answered, '2026-11-01'), '2026-10-20')
    check('so does a crash', run('CRASHED', answered, '2026-11-01'), '2026-10-20')
    check('a baseline from before the field starts the clock on this run, failing or not',
          (run('FAILED', old, '2026-11-01'), run('FAILED', None, '2026-11-01')),
          ('2026-11-01', '2026-11-01'))
    # The loader rebuilds each entry field by field, and the first cut left this
    # one out, so every failing board was stamped afresh each run.
    saved = sj.BOARD_BASELINE_FILE
    with tempfile.TemporaryDirectory() as tmp:
        try:
            sj.BOARD_BASELINE_FILE = Path(tmp) / 'baseline.json'
            history, _, _ = sj.board_health(
                [{'label': label, 'status': 'ok', 'count': 3}], {}, '2026-11-01')
            history['Odd (lever/odd)'] = {'count': 0, 'zero_runs': 1, 'last_answered': 7}
            sj.BOARD_BASELINE_FILE.write_text(json.dumps(history))
            loaded = sj.load_board_baseline()
        finally:
            sj.BOARD_BASELINE_FILE = saved
    check('last_answered survives the save and load',
          loaded[label]['last_answered'], '2026-11-01')
    check('and a value that is not a date is dropped', 'last_answered' in loaded['Odd (lever/odd)'], False)
    history, _, _ = sj.board_health(
        [{'label': label, 'status': 'FAILED', 'count': 0}], loaded, '2026-11-20')
    check('so a failing board keeps the date it last answered on',
          history[label]['last_answered'], '2026-11-01')


def test_unreachable_cap_stays_under_the_mass_close_limit():
    """169 Workday rows at once would fail check_outputs and lose every scrape
    until a hand rerun."""
    limit = lambda n: max(sj.check_outputs.MASS_CLOSE_MIN, int(sj.check_outputs.MASS_CLOSE_SHARE * n))  # noqa: E731
    check('half the limit on a quiet run', sj.unreachable_cap(415, 0), limit(415) // 2)
    check('the small-board floor applies', (limit(40), sj.unreachable_cap(40, 0)), (25, 12))
    check('a run that already closed many takes only what is left under the limit',
          sj.unreachable_cap(415, limit(415) - 10), 10)
    check('and a run already over the limit closes nothing here',
          (sj.unreachable_cap(415, limit(415)), sj.unreachable_cap(415, limit(415) + 30)), (0, 0))
    check('under the limit, the pass never pushes a run over it', all(
        closed + sj.unreachable_cap(415, closed) <= limit(415) for closed in range(limit(415) + 1)), True)


def test_rows_of_a_quiet_board_say_when_it_last_answered():
    """21 Johns Hopkins APL rows stayed open from 2026-12-17 with no sign that
    their site had stopped answering."""
    history = {'APL (jibe/careers.apl.example)': {'last_answered': '2026-12-17'},
               'Fresh (workday/fresh)': {'last_answered': '2026-12-19'},
               'Dual (oracle/a.example.com/A)': {'last_answered': '2026-12-01'},
               'Dual (oracle/b.example.com/B)': {'last_answered': '2026-12-21'},
               'Legacy (lever/legacy)': {'count': 3}}
    rows = [{'company': 'APL', 'source': 'Jibe', 'url': 'u1'},
            {'company': 'Fresh', 'source': 'Workday', 'url': 'u2', 'last_checked': '2026-12-15'},
            {'company': 'Dual', 'source': 'Oracle', 'url': 'u3'},
            {'company': 'Legacy', 'source': 'Lever', 'url': 'u4'},
            {'company': 'APL', 'source': 'Community', 'url': 'u5'},
            {'company': 'APL', 'source': 'Jibe', 'url': '', 'closed': True,
             'last_checked': '2026-12-17'}]
    check('the quiet row gains a stamp, and the answered and closed rows lose theirs',
          sj.stamp_last_checked(rows, history, '2026-12-20'), 3)
    check('only the open row of the board three days quiet carries the date',
          [r.get('last_checked') for r in rows], ['2026-12-17'] + [None] * 5)
    check('a second pass changes nothing', sj.stamp_last_checked(rows, history, '2026-12-20'), 0)
    check('two days quiet is not yet stamped',
          sj.stamp_last_checked([dict(rows[0], last_checked='2026-12-17')], history, '2026-12-19'), 1)


def test_unreachable_boards_and_their_rows():
    """110 Workday tenants met the runners with a bot check from 2026-11-16, and
    their 169 open rows had no path to a refresh or a close."""
    today = '2026-12-01'
    stale, fresh = {'last_answered': '2026-11-17'}, {'last_answered': '2026-11-18'}
    history = {'Acme (workday/acme)': stale, 'Beta (workday/beta)': fresh,
               'Gamma (workday/gamma)': stale, 'Delta (workday/delta)': stale,
               'Dual (oracle/a.example.com/A)': stale, 'Dual (oracle/b.example.com/B)': fresh,
               'Legacy (greenhouse/legacy)': {'count': 0, 'zero_runs': 40},
               'Garbled (lever/garbled)': {'last_answered': 'never'}}
    failed = lambda label: {'label': label, 'status': 'FAILED', 'count': 0}  # noqa: E731
    stats = [failed('Acme (workday/acme)'), failed('Beta (workday/beta)'),
             {'label': 'Gamma (workday/gamma)', 'status': 'CRASHED', 'count': 0},
             {'label': 'Delta (workday/delta)', 'status': 'zero', 'count': 0},
             failed('Dual (oracle/a.example.com/A)'), failed('Dual (oracle/b.example.com/B)'),
             failed('Legacy (greenhouse/legacy)'), failed('Garbled (lever/garbled)')]
    check('only a board that has failed since UNREACHABLE_DAYS ago is unreachable',
          sj.unreachable_boards(stats, history, today), {('Acme', 'workday')})
    check('the day it turns fourteen counts and the day before does not',
          (sj.unreachable_boards(stats, history, '2026-11-30'),
           sj.unreachable_boards(stats, history, '2026-12-02')),
          (set(), {('Acme', 'workday'), ('Beta', 'workday'), ('Dual', 'oracle')}))
    check('a board missing from the baseline is not unreachable',
          sj.unreachable_boards([failed('New (ashby/new)')], history, today), set())

    rows = [
        {'company': 'Acme', 'source': 'Workday', 'role': 'SOC Analyst I', 'location': 'Austin, TX',
         'url': 'https://acme.wd5.myworkdayjobs.com/x/job/R3', 'date_added': '2026-10-03'},
        {'company': 'Acme', 'source': 'Workday', 'role': 'Cyber Intern', 'location': 'Austin, TX',
         'url': 'https://acme.wd5.myworkdayjobs.com/x/job/R1', 'date_added': '2026-10-01'},
        {'company': 'Acme', 'source': 'Workday', 'role': 'GRC Analyst', 'location': 'Austin, TX',
         'url': 'https://acme.wd5.myworkdayjobs.com/x/job/R2', 'date_added': '2026-10-02'},
        {'company': 'Acme', 'source': 'Community', 'role': 'Security Intern', 'location': 'Remote (US)',
         'url': 'https://acme.wd5.myworkdayjobs.com/x/job/R9', 'date_added': '2026-10-01'},
        {'company': 'Acme', 'source': 'Workday', 'role': 'Closed', 'location': 'Austin, TX',
         'url': '', 'closed': True, 'closed_date': '2026-09-01', 'date_added': '2026-08-01'},
        {'company': 'Beta', 'source': 'Workday', 'role': 'SOC Analyst I', 'location': 'Austin, TX',
         'url': 'https://beta.wd5.myworkdayjobs.com/x/job/R1', 'date_added': '2026-09-01'},
    ]
    retired, waiting = sj.retire_unreachable_listings(rows, {('Acme', 'workday')}, today, 2)
    check('the oldest rows close first, up to the cap',
          [r['role'] for r in retired], ['Cyber Intern', 'GRC Analyst'])
    check('and the rest wait for the next run', waiting, 1)
    check('a closed row writes what a dead link writes, so the revive path reopens it',
          {k: rows[1][k] for k in ('url', 'closed', 'closed_date')},
          {'url': '', 'closed': True, 'closed_date': today})
    check('the newest row, the Community row and the other company are untouched',
          [bool(r.get('closed')) for r in rows], [False, True, True, False, True, False])
    retired, waiting = sj.retire_unreachable_listings(rows, {('Acme', 'workday')}, today, 0)
    check('a cap of zero closes nothing', (retired, waiting), ([], 1))
    check('no unreachable board closes nothing',
          sj.retire_unreachable_listings(rows, set(), today, 50), ([], 0))


def test_board_health_migrates_and_survives_a_corrupt_baseline():
    original = sj.BOARD_BASELINE_FILE
    try:
        sj.BOARD_BASELINE_FILE = Path(tempfile.mkdtemp()) / 'baseline.json'
        check('a missing baseline reads as empty', sj.load_board_baseline(), {})
        sj.BOARD_BASELINE_FILE.write_text('{not json')
        check('a corrupt baseline reads as empty', sj.load_board_baseline(), {})
        # The legacy {label: count} shape has no history to inherit.
        sj.BOARD_BASELINE_FILE.write_text(json.dumps({'Old': 3, 'Dead': 0}))
        check('legacy int entries migrate', sj.load_board_baseline(),
              {'Old': {'count': 3, 'zero_runs': 0, 'last_nonzero': None},
               'Dead': {'count': 0, 'zero_runs': 0, 'last_nonzero': None}})
        # A board configured with a bad slug from day one has no prior count, so
        # it never regressed and the old baseline could never flag it.
        stats = [{'label': 'Dead', 'status': 'zero', 'count': 0}]
        history = sj.load_board_baseline()
        for _run in range(1, sj.ZERO_RUN_ALERT + 1):
            history, regressed, dead = sj.board_health(stats, history, '2026-09-14')
        check('a never-healthy board is eventually reported dead',
              dead, [('Dead', sj.ZERO_RUN_ALERT, None)])
        check('...with no phantom regression', regressed, [])
    finally:
        sj.BOARD_BASELINE_FILE = original


def test_compare_runs_reports_flips_only():
    before = compare_runs.parse_log(
        'Checking Acme (greenhouse/acme)... ok (12 postings, 1.0s)\n'
        'Checking Beta (lever/beta)... ok (3 postings, 0.4s)\n'
        '  RECLASSIFY [earlycareer -> newgrad] Acme — Analyst\n'
        "  REPAIRED [location] Acme — Systems Engineer I: 'Az' -> 'Tucson, AZ'\n"
        "  REPAIRED [location] Acme — Lost Repair: 'Ma' -> 'Woburn, MA'\n"
        '  NEW [newgrad] Acme — Security Analyst - New Grad @ Austin, TX\n'
        '  NEW [earlycareer] Acme — Security Engineer II @ Remote (US)\n'
        '  NEW [intern] Beta — SOC Intern @ Boston, MA\n')
    after = compare_runs.parse_log(
        'Checking Acme (greenhouse/acme)... ok (12 postings, 1.0s)\n'
        'Checking Beta (lever/beta)... FAILED (0 postings, 0.4s)\n'
        '  RECLASSIFY [earlycareer -> newgrad] Acme — Analyst\n'
        '  DROP [rejected-title] Acme — Physical Security Guard\n'
        '  NEW [newgrad] Acme — Security Analyst - New Grad @ Austin, TX\n'
        '  NEW [intern] Acme — Security Engineer II @ Remote (US)\n'
        "  REPAIRED [location] Acme — Systems Engineer I: 'Az' -> 'Tucson, AZ'\n"
        "  REPAIRED [location] Acme — Intern: Cybersecurity Undergrad: 'Ar' -> 'Bentonville, AR'\n"
        "  REPAIRED [location] Acme — Site Intern: 'Ri' -> 'Portsmouth, RI'\n"
        "  REPAIRED [location] Acme — Site Intern: 'Ma' -> 'Tewksbury, MA'\n"
        "  REFRESHED [category] Acme — SOC Analyst I: 'Security Engineering' -> "
        "'SOC & Detection'\n"
        '  REFRESHED [clearance] Acme — Cyber Analyst I: False -> True\n')
    check('compare_runs parses board status and count',
          before.boards['Beta (lever/beta)'], ('ok', 3))
    report = compare_runs.diff(before, after)
    check('compare_runs lists the row only the first run accepted',
          '  - [intern] Beta — SOC Intern @ Boston, MA' in report, True)
    check('compare_runs lists a level change',
          '  - Acme — Security Engineer II @ Remote (US): earlycareer -> intern' in report, True)
    check('compare_runs lists a new drop of an existing row',
          '  - Acme — Physical Security Guard [rejected-title]' in report, True)
    check('compare_runs ignores a reclassify present in both runs',
          any('Analyst:' in line for line in report), False)
    check('compare_runs ignores a repair present in both runs',
          any('Systems Engineer I' in line for line in report), False)
    check('compare_runs keeps a title containing ": " whole in a repair line',
          "  - Acme — Intern: Cybersecurity Undergrad: 'Ar' -> 'Bentonville, AR'" in report, True)
    check('compare_runs lists same-title repairs at different sites separately',
          [line for line in report if 'Site Intern' in line],
          ["  - Acme — Site Intern: 'Ma' -> 'Tewksbury, MA'",
           "  - Acme — Site Intern: 'Ri' -> 'Portsmouth, RI'"])
    check('compare_runs lists a repair only the first run made',
          "  - Acme — Lost Repair: 'Ma' -> 'Woburn, MA'" in report, True)
    check('compare_runs lists refreshed categories and clearance flags',
          [line for line in report if '[category]' in line or '[clearance]' in line],
          ["  - Acme — Cyber Analyst I [clearance]: False -> True",
           "  - Acme — SOC Analyst I [category]: 'Security Engineering' -> 'SOC & Detection'"])
    check('compare_runs lists a board status change',
          '  - Beta (lever/beta): ok (3) -> FAILED (0)' in report, True)
    check('compare_runs reports identical runs as equivalent',
          compare_runs.diff(before, before), [])


@responses.activate
def test_check_links_closes_after_two_dead_days():
    # Only rows nothing else can close are checked: a fingerprinted Greenhouse
    # row is the scraper's job, so it must not cost a request here.
    community = {'company': 'Acme', 'role': 'Analyst', 'source': 'Community',
                 'url': 'https://acme.com/careers/analyst', 'missing_since': '2026-09-20'}
    amazon = {'company': 'Amazon', 'role': 'Security Engineer', 'source': 'Amazon Jobs',
              'url': 'https://www.amazon.jobs/en/jobs/123'}
    greenhouse = {'company': 'Acme', 'role': 'SOC Analyst', 'source': 'Greenhouse',
                  'url': 'https://boards.greenhouse.io/acme/jobs/9'}
    closed = {'company': 'Acme', 'role': 'Old', 'source': 'Community', 'url': '',
              'closed': True}
    check('link check targets community and amazon rows only',
          [check_links.is_check_target(e) for e in (community, amazon, greenhouse, closed)],
          [True, True, False, False])

    responses.add(responses.GET, community['url'], status=404)
    responses.add(responses.GET, amazon['url'], status=403)
    check('403 is not dead', check_links.record_result(
        amazon, check_links.fetch_status(amazon['url']), '2026-09-26'), False)
    check('403 starts no streak', 'dead_since' in amazon, False)

    status = check_links.fetch_status(community['url'])
    check('first dead day only starts the streak',
          check_links.record_result(community, status, '2026-09-26'), False)
    check('dead_since stamped', community.get('dead_since'), '2026-09-26')
    check('a second run the same day does not close',
          check_links.record_result(community, status, '2026-09-26'), False)
    check('second dead day closes', check_links.record_result(community, 410, '2026-09-27'), True)
    check('closed row keeps its link and sheds its streaks',
          {k: community.get(k) for k in ('url', 'last_url', 'closed', 'closed_date',
                                        'dead_since', 'missing_since')},
          {'url': '', 'last_url': 'https://acme.com/careers/analyst', 'closed': True,
           'closed_date': '2026-09-27', 'dead_since': None, 'missing_since': None})

    flaky = {'url': 'https://x/j', 'dead_since': '2026-09-25'}
    check('a live answer resets the streak',
          (check_links.record_result(flaky, 200, '2026-09-26'), 'dead_since' in flaky),
          (False, False))


# --- Workday paging: `total` only arrives on the first page ------------------
WD_API = 'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B/jobs'
BOT_CHECK = {'cf-mitigated': 'challenge'}


# --- a host that refuses is not asked again this run --------------------------
@responses.activate
def test_a_bot_check_ends_the_board_for_the_run():
    """On 2026-11-16 two Workday data centres answered every request with a
    Cloudflare bot check, and two runs sent 64 and 66 requests into it."""
    responses.post(WD_API, status=429, headers=BOT_CHECK, body='<!DOCTYPE html>')
    check('a bot check fails the board', sj.scrape_workday('Acme', 't', 'wd5', 'B'), None)
    check('after one request, not one per term and retry', len(responses.calls), 1)
    check('a second sweep of that tenant sends nothing',
          (sj.scrape_workday('Acme', 't', 'wd5', 'B'), len(responses.calls)), (None, 1))
    detail = 'https://t.wd5.myworkdayjobs.com/B/job/Austin-TX/SOC-Analyst-I_R1'
    check('nor does a probe of one of its rows',
          (sj.workday_posting_state(detail), len(responses.calls)), (None, 1))
    other = 'https://u.wd5.myworkdayjobs.com/wday/cxs/u/B/jobs'
    responses.post(other, json={'total': 0, 'jobPostings': []})
    check('another tenant is still asked', sj.scrape_workday('Other', 'u', 'wd5', 'B'), [])
    # A bot check can come with any status, and is never retried.
    sj._refused_hosts.clear()
    responses.reset()
    responses.post(WD_API, status=403, headers=BOT_CHECK, body='<!DOCTYPE html>')
    check('a 403 bot check ends the board the same way',
          (sj.scrape_workday('Acme', 't', 'wd5', 'B'), len(responses.calls)), (None, 1))


@responses.activate
def test_a_lasting_429_ends_the_board_and_a_5xx_does_not():
    responses.post(WD_API, status=429)
    check('a lasting 429 fails the board', sj.scrape_workday('Acme', 't', 'wd5', 'B'), None)
    check('after the retries of one term', len(responses.calls), sj.MAX_RETRIES)
    # A 5xx is the host being down, not the host saying no, and on a shared
    # API host the next board may get through. Every term still gets its try.
    sj._refused_hosts.clear()
    responses.reset()
    responses.post(WD_API, status=502)
    check('a lasting 502 fails the board', sj.scrape_workday('Acme', 't', 'wd5', 'B'), None)
    check('after every term was tried', len(responses.calls), sj.MAX_RETRIES * 5)
    # A 429 that clears inside the retries is not a refusal.
    sj._refused_hosts.clear()
    responses.reset()
    responses.post(WD_API, status=429)
    responses.post(WD_API, json={'total': 0, 'jobPostings': []})
    check('a 429 that clears leaves the board swept',
          (sj.scrape_workday('Acme', 't', 'wd5', 'B'), sorted(sj._refused_hosts)), ([], []))


@responses.activate
def test_a_refused_probe_ends_the_probes_for_that_host():
    detail = 'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B/job/Austin-TX/SOC-Analyst-I_R1'
    row = 'https://t.wd5.myworkdayjobs.com/B/job/Austin-TX/SOC-Analyst-I_R'
    responses.get(detail, status=429, headers=BOT_CHECK, body='<!DOCTYPE html>')
    check('a refused Workday probe says nothing', sj.workday_posting_state(row + '1'), None)
    check('and the next missing row is not asked about',
          (sj.workday_posting_state(row + '2'), len(responses.calls)), (None, 1))
    responses.get(BAE_JOB + '9BR', status=429)
    check('a refused Phenom page says nothing', sj.phenom_posting_state(BAE_JOB + '9BR'), None)
    before = len(responses.calls)
    check('and the next page on that site is not asked for',
          (sj.phenom_posting_state(BAE_JOB + '10BR'), len(responses.calls) - before), (None, 0))
    responses.get(EF_DETAIL, status=429)
    job = 'https://acme.eightfold.ai/careers/job/'
    check('an Eightfold probe that stays rate limited says nothing',
          sj.eightfold_posting_state(job + '1'), None)
    before = len(responses.calls)
    check('and the next position is not asked about',
          (sj.eightfold_posting_state(job + '2'), len(responses.calls) - before), (None, 0))


def _workday_pages(pages_by_term, fail_at=None):
    """A cxs /jobs callback serving `pages_by_term[term][offset // 20]`."""
    def callback(request):
        body = json.loads(request.body)
        term, page = body['searchText'], body['offset'] // body['limit']
        if fail_at == (term, page):
            return 500, {}, '{}'
        pages = pages_by_term.get(term, [])
        return 200, {}, json.dumps(pages[page] if page < len(pages)
                                   else {'total': 0, 'jobPostings': []})
    return callback


def _wd_page(total, start, count):
    # Non-cyber titles, so no detail fetch is attempted.
    return {'total': total, 'jobPostings': [
        {'title': f'Accountant {i}', 'externalPath': f'/job/Austin-TX/Acct_R{i}',
         'locationsText': 'Austin, TX'} for i in range(start, start + count)]}


@responses.activate
def test_workday_total_only_on_first_page():
    """Leidos 'security' reports 1662 at offset 0 and 0 at offset 20."""
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
        'cyber': [_wd_page(45, 0, 20), _wd_page(0, 20, 20), _wd_page(0, 40, 5)]}))
    jobs = sj.scrape_workday('X', 't', 'wd5', 'B')
    check('workday pages past a zero total on page 2', len(jobs), 45)
    check('a sweep that reached every short page is complete',
          any(j.get('partial_sweep') for j in jobs), False)
    check('workday url keeps the board segment', jobs[0]['url'],
          'https://t.wd5.myworkdayjobs.com/B/job/Austin-TX/Acct_R0')


@responses.activate
def test_workday_reads_each_new_description_then_every_term():
    """A tenant that refuses after a few requests has still shown each term's newest."""
    asked = []

    def answer(request):
        if request.method == 'GET':
            asked.append('detail')
            return (200, {}, json.dumps({'jobPostingInfo': {
                'location': 'Austin, TX', 'jobDescription': 'Defend networks.'}}))
        body = json.loads(request.body)
        asked.append((body['searchText'], body['offset']))
        if body['offset']:
            return (429, {'cf-mitigated': 'challenge'}, '')
        slug = body['searchText'].replace(' ', '-')
        rows = [{'title': f'Accountant {n}', 'externalPath': f'/job/Austin-TX/{slug}-{n}',
                 'locationsText': 'Austin, TX'} for n in range(20)]
        if body['searchText'] == 'new grad':
            rows[0]['title'] = 'Cybersecurity Analyst New Grad'
        return (200, {}, json.dumps({'total': 100, 'jobPostings': rows}))

    responses.add_callback(responses.POST, WD_API, callback=answer)
    responses.add_callback(responses.GET, sj.re.compile(r'https://t\.wd5\..*'), callback=answer)
    sj._described.clear()
    jobs = sj.scrape_workday('X', 't', 'wd5', 'B')
    terms = ['cyber', 'security', 'cloud engineer', 'new grad', 'early career']
    check('the first page of every term, a new candidate as it turns up, then page two',
          asked, [(t, 0) for t in terms[:4]] + ['detail', (terms[4], 0), ('cyber', 20)])
    found = next(j for j in jobs if 'New Grad' in j['title'])
    check('the candidate has its description though the sweep was cut short',
          (found['description'], found['partial_sweep'], 'detail_failed' in found),
          ('Defend networks.', True, False))
    check('no internal field reaches a posting', any('_path' in j for j in jobs), False)


@responses.activate
def test_a_strict_workday_tenant_gives_up_one_new_posting_a_run():
    """The institute's 'AI Red Team Engineer' was found and left unread 35 runs in a row."""
    left = []
    asked = []

    def answer(request):
        if not left:
            return (429, {'cf-mitigated': 'challenge'}, '')
        left.pop()
        if request.method == 'GET':
            asked.append(request.url.rsplit('_', 1)[1])
            return (200, {}, json.dumps({'jobPostingInfo': {
                'location': 'Austin, TX', 'jobDescription': 'Entry level.'}}))
        rows = [{'title': f'Security Engineer II - Team {n}', 'locationsText': 'Austin, TX',
                 'externalPath': f'/job/Austin-TX/Eng_R{n}'} for n in range(3)]
        return (200, {}, json.dumps({'total': 3, 'jobPostings': rows}))

    responses.add_callback(responses.POST, WD_API, callback=answer)
    responses.add_callback(responses.GET, sj.re.compile(r'https://t\.wd5\..*'), callback=answer)
    sj._described.clear()

    def run(answers):
        sj._refused_hosts.clear()
        left[:] = [1] * answers
        asked.clear()
        jobs = sj.scrape_workday('X', 't', 'wd5', 'B')
        return list(asked), sum('description' in j for j in jobs)

    try:
        # Two answers a run: one search and one description.
        check('each run reads the next posting, not the first one again',
              [run(2) for _ in range(3)], [(['R0'], 1), (['R1'], 1), (['R2'], 1)])
        for day, n in (('2026-09-03', 0), ('2026-09-01', 1), ('2026-09-02', 2)):
            url = f'https://t.wd5.myworkdayjobs.com/B/job/Austin-TX/Eng_R{n}'
            key = sj.posting_key('Workday', url)
            check(f'R{n} is remembered by its req id', key in sj._described, True)
            sj._described[key] = day
        check('with nothing new, every search goes first and then the longest unread',
              run(6), (['R1'], 1))
        check('a tenant that answers everything still gives every description', run(20)[1], 3)
    finally:
        sj._refused_hosts.clear()
        sj._described.clear()


def test_described_file_round_trip():
    original = sj.DESCRIBED_FILE
    with tempfile.TemporaryDirectory() as folder:
        sj.DESCRIBED_FILE = Path(folder) / 'data' / 'described.json'
        try:
            readings = {'Workday|R1|a': {'by': 'reader', 'read': '2026-09-20'},
                        'Workday|R2|a': {'by': 'title-reader', 'read': '2026-09-20'},
                        'Workday|R3|a': {'by': 'reader', 'read': '2026-09-20'},
                        'Greenhouse|4|b': {'by': 'reader', 'read': '2026-09-20'}}
            check('a posting read by its title alone still wants its description',
                  sorted(sj.load_described(readings)), ['Workday|R1|a', 'Workday|R3|a'])
            sj.save_described({'Workday|R1|a': '2026-09-30', 'Workday|R9|a': '2026-01-01'},
                              '2026-10-01')
            check('the file wins over the reading, and old entries are dropped',
                  sj.load_described(readings),
                  {'Workday|R1|a': '2026-09-30', 'Workday|R3|a': '2026-09-20'})
        finally:
            sj.DESCRIBED_FILE = original


@responses.activate
def test_workday_flags_a_cut_short_sweep():
    original = sj.WORKDAY_MAX_PAGES
    try:
        sj.WORKDAY_MAX_PAGES = 2
        responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
            'cyber': [_wd_page(100, 0, 20), _wd_page(0, 20, 20), _wd_page(0, 40, 20)]}))
        jobs = sj.scrape_workday('X', 't', 'wd5', 'B')
        check('workday stops at the page cap', len(jobs), 40)
        check('a capped sweep flags every posting partial',
              all(j.get('partial_sweep') for j in jobs), True)
    finally:
        sj.WORKDAY_MAX_PAGES = original

    responses.reset()
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages(
        {'cyber': [_wd_page(60, 0, 20), _wd_page(0, 20, 20), _wd_page(0, 40, 20)]},
        fail_at=('cyber', 1)))
    jobs = sj.scrape_workday('X', 't', 'wd5', 'B')
    check('a page that fails mid-sweep keeps what came before it', len(jobs), 20)
    check('...and flags the sweep partial', all(j.get('partial_sweep') for j in jobs), True)

    responses.reset()
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages(
        {}, fail_at=('security', 0)))
    check('a partial sweep that found nothing is a failure, not an empty board',
          sj.scrape_workday('X', 't', 'wd5', 'B'), None)


@responses.activate
def test_workday_counts_what_each_term_costs_and_finds():
    """The run summary's term table: a candidate every term returns costs nothing
    to drop, one only a single term returns is what dropping it would lose."""
    def posting(slug, title, posted):
        return {'title': title, 'externalPath': f'/job/Austin-TX/{slug}',
                'locationsText': 'Austin, TX', 'postedOn': posted}

    sj._workday_terms.clear()
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
        'cyber': [{'total': 3, 'jobPostings': [
            posting('C', 'Cyber Defense Analyst', 'Posted Today'),
            posting('A', 'Security Analyst', 'Posted 2 Days Ago'),
            posting('B', 'Accountant', 'Posted 30+ Days Ago')]}],
        'security': [{'total': 2, 'jobPostings': [
            posting('A', 'Security Analyst', 'Posted 5 Days Ago'),
            posting('D', 'Network Security Engineer', 'Posted Today')]}]}))
    sj.run_board(sj.BoardTask('X (workday/t)', sj.scrape_workday, ('X', 't', 'wd5', 'B')))
    stats = sj._workday_terms['X (workday/t)']
    pick = ('requests', 'postings', 'new', 'candidates', 'only_here', 'capped', 'order')
    check('a term is charged its requests and credited the candidates it alone found',
          {term: tuple(stats[term][k] for k in pick) for term in ('cyber', 'security', 'new grad')},
          {'cyber': (1, 3, 3, 2, 1, False, 'date'),
           'security': (1, 2, 1, 2, 1, False, 'other'),
           'new grad': (1, 0, 0, 0, 0, False, None)})
    check('every default term is counted', list(stats),
          ['cyber', 'security', 'cloud engineer', 'new grad', 'early career'])

    original = sj.WORKDAY_MAX_PAGES
    try:
        sj.WORKDAY_MAX_PAGES = 2
        responses.reset()
        responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
            'cyber': [_wd_page(100, 0, 20), _wd_page(0, 20, 20), _wd_page(0, 40, 20)]}))
        sj.scrape_workday('Y', 't', 'wd5', 'B')
        cyber = sj._workday_terms['Y']['cyber']
        check('a term that hits the page cap is marked capped',
              (cyber['requests'], cyber['capped'], cyber['total']), (2, True, 100))
    finally:
        sj.WORKDAY_MAX_PAGES = original
        sj._workday_terms.clear()


def test_report_workday_terms_sums_each_term_over_tenants():
    def stat(requests, candidates, only_here, capped=False, order='date', opt_in=False):
        return {'requests': requests, 'postings': requests * 20, 'new': 0, 'total': 0,
                'capped': capped, 'seconds': 1.5, 'opt_in': opt_in,
                'candidates': candidates, 'only_here': only_here, 'order': order}
    boards = {'A (workday/a)': {'cyber': stat(2, 5, 1), 'new grad': stat(15, 3, 0, True, 'other')},
              'B (workday/b)': {'cyber': stat(1, 2, 2, order=None), 'new grad': stat(15, 0, 0, True),
                                'grc': stat(3, 1, 1, opt_in=True)}}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        lines = sj.report_workday_terms(boards)
    check('the summary heads the table with tenants and requests', lines[1],
          '<details><summary>Workday search terms (2 tenants, 36 search requests)</summary>')
    check('a term row sums its tenants', [x for x in lines if x.startswith('| `new grad`')],
          ['| `new grad` | 2 | 30 | 3 | 600 | 3 | 0 | 2 | 1/2 |'])
    check('an unreadable order counts toward neither side',
          [x for x in lines if x.startswith('| `cyber`')],
          ['| `cyber` | 2 | 3 | 3 | 60 | 7 | 3 | 0 | 1/1 |'])
    check('opt-in terms come after the defaults', lines[-3],
          '| `grc` (opt-in) | 1 | 3 | 2 | 60 | 1 | 1 | 0 | 1/1 |')
    logged = out.getvalue().strip()
    check('the full per-tenant stats go to the log as one JSON line',
          logged.startswith('WORKDAY_TERMS {')
          and json.loads(logged.removeprefix('WORKDAY_TERMS ')) == boards, True)
    check('no Workday boards, no section', sj.report_workday_terms({}), [])


def test_incomplete_sweep_with_no_answer_retires_nothing_yet():
    wd = 'https://acme.wd1.myworkdayjobs.com/Ext/job/Austin-TX/'
    gh = 'https://boards.greenhouse.io/acme/jobs/'
    listings = [
        _listing('Acme', 'Seen', wd + 'Seen_R1', source='Workday',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Past The Cap', wd + 'Deep_R2', source='Workday',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Not Yet Missing', wd + 'Deep_R3', source='Workday'),
        # The same company's complete Greenhouse board is still judged.
        _listing('Acme', 'Greenhouse Gone', gh + '7', missing_since='2026-09-01'),
    ]
    raw = [{'company': 'Acme', 'board': 'Workday', 'url': wd + 'Seen_R1',
            'partial_sweep': True},
           {'company': 'Acme', 'board': 'Greenhouse', 'url': gh + '8'}]
    retired = sj.retire_vanished_listings(listings, raw, '2026-09-10',
                                          probe=lambda url: None)
    check('a partial sweep with no answer retires none of its rows inside the long streak',
          [e['role'] for e in retired], ['Greenhouse Gone'])
    check('rows behind a partial sweep keep their streak or start one',
          [(e['role'], e.get('missing_since'), e.get('closed')) for e in listings[:3]],
          [('Seen', None, None), ('Past The Cap', '2026-09-01', None),
           ('Not Yet Missing', '2026-09-10', None)])


def test_partial_workday_sweep_asks_the_detail_endpoint():
    """CVS, RTX and Northrop stop at the page cap every run."""
    wd = 'https://acme.wd1.myworkdayjobs.com/Ext/job/Austin-TX/'
    listings = [
        _listing('Acme', 'Closed Deep', wd + 'Gone_R1', source='Workday',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Live Deep', wd + 'Live_R2', source='Workday',
                 missing_since='2026-09-01'),
        _listing('Acme', 'Closed Fresh', wd + 'Gone_R3', source='Workday'),
    ]
    raw = [{'company': 'Acme', 'board': 'Workday', 'url': wd + 'Other_R9',
            'partial_sweep': True}]
    asked = []

    def probe(url):
        asked.append(url)
        return 'gone' if 'Gone' in url else 'live'

    retired = sj.retire_vanished_listings(listings, raw, '2026-09-10', probe=probe)
    check('a gone answer retires a row whose streak has run',
          [e['role'] for e in retired], ['Closed Deep'])
    check('a live answer clears the streak, a fresh gone one starts it',
          [(e['role'], e.get('missing_since')) for e in listings[1:]],
          [('Live Deep', None), ('Closed Fresh', '2026-09-10')])
    check('only rows missing from the sweep are asked about', len(asked), 3)


GDIT_JOB = 'https://gdit.wd5.myworkdayjobs.com/'


def _gdit_rows():
    return [_listing('GDIT', 'Information Technology/Assurance (IT/IA) Specialist I (24/7)',
                     GDIT_JOB + 'External_Career_Site/job/USA-CO-Colorado-Springs/'
                     'Information-Technology-Assurance--IT-IA--Specialist-I--24-7-_RQ229810-1',
                     source='Workday'),
            _listing('GDIT', 'Summer 2027 Cybersecurity Associate Internship',
                     GDIT_JOB + 'GDIT_EarlyTalent/job/USA-LA-Bossier-City/'
                     'Summer-2027-Cybersecurity-Associate-Internship_RQ228929-2',
                     source='Workday')]


def test_an_unanswered_workday_probe_waits_the_long_streak():
    """GDIT 'IT/IA Specialist I (24/7)' stayed open after req RQ229810 closed (#94).

    gdit.wd5.myworkdayjobs.com answers a page or two of the sweep and then
    refuses, so External_Career_Site is cut short, GDIT_EarlyTalent fails and
    no probe of that run gets an answer.
    """
    roles = [e['role'] for e in _gdit_rows()]
    feed = [{'company': 'GDIT', 'board': 'Workday', 'partial_sweep': True,
             'url': GDIT_JOB + 'External_Career_Site/job/USA-CO-Colorado-Springs/ISSO-II_RQ226644-1'}]
    refused = {'probe': lambda url: None, 'failed_companies': {'GDIT'}}

    listings = _gdit_rows()
    retired_on = {}
    for day in range(1, 21):
        today = f'2026-12-{day:02d}'
        for entry in sj.retire_vanished_listings(listings, feed, today, **refused):
            retired_on[entry['role']] = today
    check('a Workday row whose probe never answers retires after PARTIAL_VANISHED_DAYS',
          retired_on, dict.fromkeys(roles, '2026-12-15'))

    listings = _gdit_rows()
    whole_feed = [dict(feed[0], partial_sweep=False)]
    sj.retire_vanished_listings(listings, whole_feed, '2026-12-01', **refused)
    check('a failed sibling board alone starts the streak too',
          [e.get('missing_since') for e in listings], ['2026-12-01', '2026-12-01'])
    sj.retire_vanished_listings(listings, feed, '2026-12-10', probe=lambda url: 'live',
                                failed_companies={'GDIT'})
    check('one live answer clears the streak',
          [e.get('missing_since') for e in listings], [None, None])

    listings = _gdit_rows()
    sj.retire_vanished_listings(listings, feed, '2026-12-01', **refused)
    check('a gone answer retires on the short streak',
          [e['role'] for e in sj.retire_vanished_listings(
              listings, feed, '2026-12-04', probe=lambda url: 'gone',
              failed_companies={'GDIT'})], roles)


MS_JOB ='https://microsoft.eightfold.ai/careers/job/'
BAE_JOB = 'https://jobs.baesystems.com/global/en/job/'


def _cut_short_rows():
    return [_listing('Microsoft', 'Security Research INTERN', MS_JOB + '1970393556962157',
                     source='Eightfold'),
            _listing('BAE Systems', 'System Security Engineer I', BAE_JOB + '128449BR',
                     source='Phenom')]


def _cut_short_feed(*extra):
    live = [MS_JOB + '1970393556988227', BAE_JOB + '128460BR', *extra]
    return [{'company': 'Microsoft' if 'eightfold' in url else 'BAE Systems',
             'board': 'Eightfold' if 'eightfold' in url else 'Phenom',
             'url': url, 'partial_sweep': True} for url in live]


def _no_probe(url):
    raise AssertionError(f'the Workday probe was asked about {url}')


# A cut-short sweep on a platform with no gone probe, the way every one was
# before Eightfold and Phenom got theirs.
_UNPROBED = {'probe': _no_probe, 'gone_probes': {}}


def test_cut_short_sweep_without_a_probe_retires_after_a_longer_streak():
    """Microsoft 'Security Research INTERN' stayed open a month after its req closed.

    Microsoft's Eightfold 'security' term matches 970 postings against a 500
    cap, and BAE's Phenom 'cyber' 1,837 against 200, so every sweep is cut
    short, and with no detail probe outside Workday their rows never retired.
    A platform with no gone probe still waits out this longer streak.
    """
    listings = _cut_short_rows()
    retired_on = {}
    for day in range(1, 21):
        today = f'2026-10-{day:02d}'
        for entry in sj.retire_vanished_listings(listings, _cut_short_feed(), today,
                                                 **_UNPROBED):
            retired_on[entry['role']] = today
    check('a row missing behind a cut-short sweep retires after PARTIAL_VANISHED_DAYS',
          retired_on, {'Security Research INTERN': '2026-10-15',
                       'System Security Engineer I': '2026-10-15'})

    listings = _cut_short_rows()
    sj.retire_vanished_listings(listings, _cut_short_feed(), '2026-10-01', **_UNPROBED)
    sightings = _cut_short_feed(MS_JOB + '1970393556962157', BAE_JOB + '128449BR')
    sj.retire_vanished_listings(listings, sightings, '2026-10-10', **_UNPROBED)
    check('one sighting clears the streak',
          [e.get('missing_since') for e in listings], [None, None])
    check('...so a later miss starts a fresh one',
          (sj.retire_vanished_listings(listings, _cut_short_feed(), '2026-10-16',
                                       **_UNPROBED),
           [e.get('missing_since') for e in listings]),
          ([], ['2026-10-16', '2026-10-16']))

    listings = [dict(e, missing_since='2026-09-29') for e in _cut_short_rows()]
    check('a company with a failed board neither retires nor restamps its rows',
          (sj.retire_vanished_listings(listings, _cut_short_feed(), '2026-10-29',
                                       **_UNPROBED,
                                       failed_companies={'Microsoft', 'BAE Systems'}),
           [e.get('missing_since') for e in listings]),
          ([], ['2026-09-29', '2026-09-29']))
    listings = _cut_short_rows()
    sj.retire_vanished_listings(listings, _cut_short_feed(), '2026-10-29', **_UNPROBED,
                                failed_companies={'Microsoft', 'BAE Systems'})
    check('...and stamps no fresh streak', [e.get('missing_since') for e in listings],
          [None, None])

    import contextlib
    import io
    saved = sj.BOARD_BASELINE_FILE
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            sj.BOARD_BASELINE_FILE = Path(tmp) / 'board_baseline.json'
            with contextlib.redirect_stdout(out):
                sj.report_board_health(
                    [{'label': 'Microsoft (eightfold/microsoft)', 'status': 'ok',
                      'count': 500, 'partial': True},
                     {'label': 'Lockheed Martin (eightfold/lockheedmartin)', 'status': 'ok',
                      'count': 40, 'partial': False}], '2026-10-29', persist=False)
        finally:
            sj.BOARD_BASELINE_FILE = saved
    check('the run summary names each board whose sweep was cut short',
          [line for line in out.getvalue().splitlines() if line.startswith('- Cut short')],
          ['- Cut short (Workday, Eightfold and Phenom rows are probed, any other missing '
           f'row retires after {sj.PARTIAL_VANISHED_DAYS} days): '
           'Microsoft (eightfold/microsoft)'])


def test_cut_short_sweep_asks_eightfold_and_phenom_about_a_missing_row():
    """Microsoft, MITRE and BAE showed 15 closed reqs as open on 2026-11-11.

    Their sweeps are cut short every run, so each missing row waited out
    PARTIAL_VANISHED_DAYS, while Eightfold's detail endpoint answered 404 and
    the Phenom job page 410 for every one of them.
    """
    answers = {}
    asked = []

    def ask(url):
        asked.append(url)
        return answers.get(url)

    probes = {'probe': _no_probe, 'gone_probes': {'Eightfold': ask, 'Phenom': ask}}

    def retire_dates(listings, days):
        retired_on = {}
        for day in range(1, days + 1):
            today = f'2026-10-{day:02d}'
            for entry in sj.retire_vanished_listings(listings, _cut_short_feed(), today,
                                                     **probes):
                retired_on[entry['role']] = today
        return retired_on

    answers.update({MS_JOB + '1970393556962157': 'gone', BAE_JOB + '128449BR': 'gone'})
    check('a gone answer retires a missing row after VANISHED_DAYS',
          retire_dates(_cut_short_rows(), 10),
          {'Security Research INTERN': '2026-10-04',
           'System Security Engineer I': '2026-10-04'})

    answers.clear()
    check('an answer that says nothing leaves the row on the longer streak',
          retire_dates(_cut_short_rows(), 20),
          {'Security Research INTERN': '2026-10-15',
           'System Security Engineer I': '2026-10-15'})

    asked.clear()
    sightings = _cut_short_feed(MS_JOB + '1970393556962157', BAE_JOB + '128449BR')
    sj.retire_vanished_listings(_cut_short_rows(), sightings, '2026-10-01', **probes)
    check('a row the sweep still lists is not asked about', asked, [])
    sj.retire_vanished_listings(_cut_short_rows(), _cut_short_feed(), '2026-10-01',
                                failed_companies={'Microsoft', 'BAE Systems'}, **probes)
    check('nor is a row at a company with a failed board', asked, [])
    complete = [dict(job, partial_sweep=False) for job in _cut_short_feed()]
    sj.retire_vanished_listings(_cut_short_rows(), complete, '2026-10-01', **probes)
    check('nor is a row behind a complete sweep, which absence alone retires', asked, [])

    jibe = 'https://careers.jhuapl.edu/jobs/'
    listings = [_listing('Johns Hopkins APL', 'Cyber Intern', jibe + '100', source='Jibe')]
    feed = [{'company': 'Johns Hopkins APL', 'board': 'Jibe', 'url': jibe + '200',
             'partial_sweep': True}]
    check('a platform with no gone probe is not asked',
          (sj.retire_vanished_listings(listings, feed, '2026-10-01', **probes), asked),
          ([], []))


@responses.activate
def test_retire_asks_the_real_eightfold_and_phenom_probes_by_default():
    responses.get('https://microsoft.eightfold.ai/api/pcsx/position_details', status=404,
                  json={'status': 404, 'error': {'message': 'Position not found'},
                        'data': {}, 'metadata': None})
    responses.get(BAE_JOB + '128449BR', status=410)
    listings = [dict(e, missing_since='2026-10-01') for e in _cut_short_rows()]
    retired = sj.retire_vanished_listings(listings, _cut_short_feed(), '2026-10-04',
                                          probe=_no_probe)
    check('a 404 from Eightfold and a 410 from Phenom retire their rows',
          [e['role'] for e in retired],
          ['Security Research INTERN', 'System Security Engineer I'])


@responses.activate
def test_eightfold_posting_state():
    api = 'https://microsoft.eightfold.ai/api/pcsx/position_details'
    gone = {'status': 404, 'error': {'message': 'Position not found'}, 'data': {},
            'metadata': None}

    def answer(pid, *replies):
        for status, body in replies:
            responses.get(api, status=status, json=body, match=[
                responses.matchers.query_param_matcher({'position_id': pid, 'hl': 'en'})])

    answer('1', (404, gone))
    answer('2', (200, {'status': 200, 'data': {'id': 2, 'name': 'Security Engineer II'}}))
    answer('3', (404, {'message': 'Not Found'}))
    answer('4', (429, {}), (429, {}), (404, gone))
    answer('5', *[(429, {})] * (len(sj.RATE_LIMIT_DELAYS) + 1))
    answer('6', (500, {}))
    responses.get(api, status=404, body='<html>Not Found</html>', match=[
        responses.matchers.query_param_matcher({'position_id': '7', 'hl': 'en'})])
    check("404 'Position not found' is a closed req",
          sj.eightfold_posting_state(MS_JOB + '1'), 'gone')
    # A 200 has only been seen for an open req, but one closed req answering
    # 200 would then hold its row open for good.
    check('a 200 says nothing', sj.eightfold_posting_state(MS_JOB + '2'), None)
    check("a 404 without Eightfold's own message says nothing",
          sj.eightfold_posting_state(MS_JOB + '3'), None)
    check('a rate limit is waited out', sj.eightfold_posting_state(MS_JOB + '4'), 'gone')
    check('a rate limit that never clears says nothing',
          sj.eightfold_posting_state(MS_JOB + '5'), None)
    check('a 500 says nothing', sj.eightfold_posting_state(MS_JOB + '6'), None)
    check('a 404 page that is not JSON says nothing',
          sj.eightfold_posting_state(MS_JOB + '7'), None)
    before = len(responses.calls)
    check('a url off eightfold.ai says nothing',
          (sj.eightfold_posting_state(BAE_JOB + '128449BR'),
           sj.eightfold_posting_state('https://evil.example/careers/job/1'),
           len(responses.calls) - before), (None, None, 0))


@responses.activate
def test_phenom_posting_state():
    responses.get(BAE_JOB + '128449BR', status=410)
    responses.get(BAE_JOB + '1BR', status=404)
    responses.get(BAE_JOB + '2BR', body='<title>Cyber Analyst II</title>')
    responses.get(BAE_JOB + '3BR', status=302,
                  headers={'Location': 'https://jobs.baesystems.com/global/en/search-results'})
    responses.get(BAE_JOB + '4BR', status=503)
    responses.get(BAE_JOB + '5BR', body=sj.requests.ConnectionError('reset'))
    check('410 is a closed req', sj.phenom_posting_state(BAE_JOB + '128449BR'), 'gone')
    check('404 is an unknown req', sj.phenom_posting_state(BAE_JOB + '1BR'), 'gone')
    check('a 200 says nothing', sj.phenom_posting_state(BAE_JOB + '2BR'), None)
    before = len(responses.calls)
    check('a redirect says nothing and is not followed',
          (sj.phenom_posting_state(BAE_JOB + '3BR'), len(responses.calls) - before),
          (None, 1))
    check('a 503 says nothing', sj.phenom_posting_state(BAE_JOB + '4BR'), None)
    check('a dropped connection says nothing', sj.phenom_posting_state(BAE_JOB + '5BR'), None)
    before = len(responses.calls)
    check('a url that is not an https job page on a real host is never fetched',
          ([sj.phenom_posting_state(url) for url in (
              '', 'http://jobs.baesystems.com/global/en/job/128449BR',
              'https://127.0.0.1/global/en/job/128449BR',
              'https://localhost/global/en/job/128449BR')],
           len(responses.calls) - before), ([None] * 4, 0))


@responses.activate
def test_workday_posting_state():
    base = 'https://acme.wd1.myworkdayjobs.com'
    api = base + '/wday/cxs/acme/Ext/job/Austin-TX/'
    responses.add(responses.GET, api + 'Live_R1',
                  json={'jobPostingInfo': {'canApply': True}})
    responses.add(responses.GET, api + 'Closed_R2', status=403,
                  json={'errorCode': 'S22', 'httpStatus': 403})
    responses.add(responses.GET, api + 'Unknown_R3', status=404,
                  json={'errorCode': 'S21', 'httpStatus': 404})
    responses.add(responses.GET, api + 'Flaky_R4', status=500, json={})
    responses.add(responses.GET, api + 'Closed_R5',
                  json={'jobPostingInfo': {'title': 'Cyber Analyst I', 'canApply': False}})
    responses.add(responses.GET, api + 'Live_R6',
                  json={'jobPostingInfo': {'title': 'Cyber Analyst I'}})
    public = base + '/Ext/job/Austin-TX/'
    check('a 200 with canApply is live', sj.workday_posting_state(public + 'Live_R1'), 'live')
    check('403 S22 is a closed req', sj.workday_posting_state(public + 'Closed_R2'), 'gone')
    check('404 S21 is an unknown path', sj.workday_posting_state(public + 'Unknown_R3'), 'gone')
    check('a 500 says nothing', sj.workday_posting_state(public + 'Flaky_R4'), None)
    # Only the detail probe retires a row behind a capped sweep (CVS, RTX and
    # Northrop hit the cap every run), and a closed req read as live never goes.
    check('a 200 with canApply false is a closed req',
          sj.workday_posting_state(public + 'Closed_R5'), 'gone')
    check('a 200 without canApply is live', sj.workday_posting_state(public + 'Live_R6'),
          'live')
    check('a locale prefix is skipped',
          sj.workday_posting_state(base + '/en-US/Ext/job/Austin-TX/Live_R1'), 'live')
    check('a non-workday url says nothing',
          sj.workday_posting_state('https://boards.greenhouse.io/acme/jobs/1'), None)


def test_long_silent_board_retires_its_rows():
    """Lakera's board sat empty for 24 runs while its open row stayed up."""
    stats = [
        {'label': 'Lakera (ashby/lakera.ai)', 'status': 'zero', 'count': 0},
        {'label': 'Todyl (ashby/Todyl)', 'status': 'FAILED', 'count': 0},
        {'label': 'Quiet (greenhouse/quiet)', 'status': 'zero', 'count': 0},
        # One of two tenants is still posting, so the pair is not silent.
        {'label': 'Duo (workday/a)', 'status': 'zero', 'count': 0},
        {'label': 'Duo (workday/b)', 'status': 'ok', 'count': 5},
    ]
    history = {'Lakera (ashby/lakera.ai)': {'zero_runs': 24},
               'Todyl (ashby/Todyl)': {'zero_runs': sj.SILENT_BOARD_RUNS},
               'Quiet (greenhouse/quiet)': {'zero_runs': sj.SILENT_BOARD_RUNS - 1},
               'Duo (workday/a)': {'zero_runs': 30}}
    silent = sj.long_silent_boards(stats, history)
    check('only boards silent for SILENT_BOARD_RUNS on every tenant are silent',
          sorted(silent), [('Lakera', 'ashby'), ('Todyl', 'ashby')])

    ashby = 'https://jobs.ashbyhq.com/lakera.ai/b9dee2a0-9bb3-447e-9bce-2b1bed784e5b'
    listings = [
        _listing('Lakera', 'AI Security Engineer', ashby, source='Ashby'),
        _listing('Lakera', 'Maintainer Pick', ashby, source='Community'),
        _listing('Lakera', 'Other Board Row', 'https://boards.greenhouse.io/l/jobs/1'),
        _listing('Quiet', 'Not Silent Long Enough', 'https://boards.greenhouse.io/q/jobs/2'),
    ]
    retired = sj.retire_vanished_listings(listings, [], '2026-09-27', silent)
    check('a long-silent board retires its rows at once',
          [e['role'] for e in retired], ['AI Security Engineer'])
    check('the retired row is blanked the way the revive path expects',
          (listings[0]['url'], listings[0]['closed'], listings[0]['closed_date']),
          ('', True, '2026-09-27'))
    check('community, other-ATS and short-silence rows keep their url',
          [bool(e['url']) for e in listings[1:]], [True, True, True])


def test_greenhouse_remote_keeps_a_remote_label():
    def loc(label, *offices):
        return sj.greenhouse_location({'location': {'name': label},
                                       'offices': [{'name': o} for o in offices]})
    check('a department-style office does not replace Remote',
          loc('Remote', 'GuidePoint University (GPSU)'), 'Remote')
    check('a foreign remote scope still replaces Remote', loc('Remote', 'UK Remote'),
          'UK Remote')
    check('a foreign office still replaces Remote', loc('Remote', 'London'), 'London')
    check('only the place-like office parts survive',
          loc('Remote', 'Headquarters', 'Reston, VA'), 'Reston, VA')
    check('the office fallback for a non-remote label is unchanged',
          loc('Hybrid', 'Professional Services'), 'Professional Services')
    check('GPSU internship is accepted once its location stays Remote',
          classify.evaluate_job('GPSU Cybersecurity Spring Internship',
                          loc('Remote', 'GuidePoint University (GPSU)'), '', True),
          ('intern', 'Security Engineering'))


@responses.activate
def test_pinpoint_remote_is_us_only_for_usa_locations():
    responses.get('https://acme.pinpointhq.com/postings.json', json={'data': [
        {'id': '1', 'title': 'Associate SOC Analyst', 'workplace_type': 'remote',
         'location': {'city': 'Manchester', 'province': 'Greater Manchester',
                      'name': 'GBR Manchester Hardman Boulevard'}},
        {'id': '2', 'title': 'SOC Analyst', 'workplace_type': 'remote',
         'location': {'city': 'Remote', 'province': 'Illinois',
                      'name': 'USA Remote - Central Time'}},
        {'id': '3', 'title': 'SOC Analyst', 'workplace_type': 'remote',
         'location': {'city': 'Remote', 'province': 'Greater London',
                      'name': 'GBR Remote'}},
        # City and province alone put Cambridge, England in Massachusetts.
        {'id': '4', 'title': 'Associate Security Consultant', 'workplace_type': 'hybrid',
         'location': {'city': 'Cambridge', 'province': 'Cambridgeshire',
                      'name': 'GBR Cambridge Science Park'}},
        {'id': '5', 'title': 'Graduate Security Consultant', 'workplace_type': 'onsite',
         'location': {'city': 'Cambridge', 'province': '', 'name': 'GBR Cambridge'}},
        {'id': '6', 'title': 'Security Consultant', 'workplace_type': 'onsite',
         'location': {'city': 'Austin', 'province': 'Texas', 'name': 'USA Austin'}},
        # A US site can lead with a city's code, which is no country.
        {'id': '7', 'title': 'Security Consultant I', 'workplace_type': 'onsite',
         'location': {'city': 'New York', 'province': 'New York', 'name': 'NYC Office'}},
    ]})
    jobs = sj.scrape_pinpoint('Acme', 'acme')
    check('pinpoint names the country of a site outside the USA',
          [j['location'] for j in jobs],
          ['Manchester, Greater Manchester, United Kingdom', 'Remote',
           'Remote, Greater London, United Kingdom',
           'Cambridge, Cambridgeshire, United Kingdom', 'Cambridge, United Kingdom',
           'Austin, Texas', 'New York, New York'])
    check('only the USA postings read as US',
          [sj.is_us_location(j['location']) for j in jobs],
          [False, True, False, False, False, True, True])
    check('every listed country reads as abroad beside a US city name',
          [c for c, name in sj.PINPOINT_FOREIGN_COUNTRIES.items()
           if sj.is_us_location(f'Cambridge, {name}')], [])


@responses.activate
def test_pinpoint_site_abroad_drops_a_row_stored_as_us():
    """A blank live location is no evidence, so the stored UK row stayed open."""
    path = '/en/postings/0d6c1b8e-1111-4d4d-8f8f-123456789abc'
    responses.get('https://nccgroup.pinpointhq.com/postings.json', json={'data': [
        {'id': '4', 'title': 'Graduate Security Consultant', 'workplace_type': 'hybrid',
         'path': path, 'location': {'city': 'Cambridge', 'province': 'Cambridgeshire',
                                    'name': 'GBR Cambridge Science Park'}}]})
    raw = sj.scrape_pinpoint('NCC Group', 'nccgroup')
    row = {'company': 'NCC Group', 'role': 'Graduate Security Consultant',
           'location': 'Cambridge, Cambridgeshire', 'type': 'newgrad',
           'category': 'Offensive Security', 'clearance': False,
           'url': f'https://nccgroup.pinpointhq.com{path}', 'source': 'Pinpoint'}
    _, dropped, _ = _reevaluate([row], raw, {'NCC Group': True})
    check('a pinpoint row stored at a UK site drops on its live posting', dropped,
          [('NCC Group', 'Graduate Security Consultant', 'non-us-location')])


@responses.activate
def test_pinpoint_reads_the_requirement_sections():
    """The intro alone let a leveled NCC Group req past the experience gate."""
    responses.get('https://nccgroup.pinpointhq.com/postings.json', json={'data': [
        {'id': '1', 'title': 'Security Consultant II', 'workplace_type': 'onsite',
         'location': {'city': 'Austin', 'province': 'Texas', 'name': 'USA Austin'},
         'description': '<p>Join our technical assurance practice.</p>',
         'key_responsibilities': '<ul><li>Deliver web application tests.</li></ul>',
         'skills_knowledge_expertise': '<ul><li>4+ years of penetration testing '
                                       'experience</li></ul>',
         'benefits': '<p>An extra day of leave after 5 years of service.</p>'}]})
    job = sj.scrape_pinpoint('NCC Group', 'nccgroup')[0]
    check('pinpoint joins the intro, responsibilities and skills, not benefits',
          (job['description'].count('<ul>'), 'years of penetration' in job['description'],
           'service' in job['description']), (2, True, False))
    check('the skills floor now reaches the experience gate',
          classify.evaluate_job(job['title'], job['location'], job['description'], True), None)
    check('...where the intro alone let the req through',
          classify.evaluate_job(job['title'], job['location'],
                          '<p>Join our technical assurance practice.</p>', True)
          is not None, True)


@responses.activate
def test_oracle_fetches_descriptions_for_candidates():
    host = 'acme.fa.us2.oraclecloud.com'
    base = f'https://{host}/hcmRestApi/resources/latest/'
    responses.get(base + 'recruitingCEJobRequisitions', json={'items': [{
        'TotalJobsCount': 3, 'requisitionList': [
            {'Id': '1', 'Title': 'Cyber Engineer Associate', 'PrimaryLocation': 'Reston, VA'},
            {'Id': '2', 'Title': 'Accountant', 'PrimaryLocation': 'Reston, VA'},
            {'Id': '3', 'Title': 'DevSecOps Engineer Associate',
             'PrimaryLocation': 'Reston, VA'}]}]})
    responses.get(base + 'recruitingCEJobRequisitionDetails', json={'items': [{
        'ExternalDescriptionStr': '<p>Requires an active TS/SCI with polygraph.</p>',
        'ExternalQualificationsStr': "<p>Bachelor's degree and 5 years of experience</p>"}]})
    original = sj.ORACLE_DETAIL_CAP
    try:
        sj.ORACLE_DETAIL_CAP = 1
        jobs = sj.scrape_oracle('Acme', host, 'CX_1')
    finally:
        sj.ORACLE_DETAIL_CAP = original
    detail_calls = [c.request.url for c in responses.calls
                    if 'recruitingCEJobRequisitionDetails' in c.request.url]
    check('oracle fetches detail for the first candidate only, within the cap',
          len(detail_calls), 1)
    check('oracle detail uses the ById finder',
          'ById%3BId%3D%221%22%2CsiteNumber%3DCX_1' in detail_calls[0], True)
    check('oracle description joins the body and qualifications',
          jobs[0].get('description'),
          "<p>Requires an active TS/SCI with polygraph.</p>\n\n"
          "<p>Bachelor's degree and 5 years of experience</p>")
    check('non-candidates and reqs past the cap carry no description',
          ['description' in j for j in jobs[1:]], [False, False])
    check('the description reaches the clearance flag',
          sj.requires_clearance(jobs[0]['title'], jobs[0]['description']), True)
    check('oracle keeps its internal req id out of the posting', '_req' in jobs[0], False)


# --- scrape_eightfold ----------------------------------------------------------
EF_SEARCH = 'https://acme.eightfold.ai/api/pcsx/search'
EF_DETAIL = 'https://acme.eightfold.ai/api/pcsx/position_details'


def _ef_page(positions, count):
    return {'status': 200, 'data': {'positions': positions, 'count': count}}


def _ef_pos(pid, name, level=None, locations=('Orlando, FL, US',)):
    pos = {'id': pid, 'name': name, 'locations': ['Orlando, FL'],
           'standardizedLocations': list(locations),
           'positionUrl': f'/careers/job/{pid}', 'atsJobId': f'R{pid}'}
    if level:
        pos['efcustomTextLevelofexperience'] = [level]
    return pos


def _ef_search(term, start, **kwargs):
    responses.get(EF_SEARCH, match=[responses.matchers.query_param_matcher(
        {'query': term, 'start': str(start), 'domain': 'acme.com',
         'location': 'United States'})], **kwargs)


@responses.activate
def test_eightfold_paginates_backs_off_and_gates_levels():
    first = [_ef_pos(i, f'Mechanical Engineer {i}', 'Experienced Professional')
             for i in range(1, 9)]
    first += [_ef_pos(9, 'Cybersecurity Intern', 'Co-op/Summer Intern'),
              _ef_pos(10, 'Associate Cyber Software Engineer', 'Experienced Professional')]
    _ef_search('cyber', 0, json=_ef_page(first, 12))
    _ef_search('cyber', 10, json=_ef_page(
        [_ef_pos(11, 'Cyber Systems Security Engineering Associate - Early Career',
                 '4 yr and up College', ('Colorado Springs, CO, US', 'Remote, US')),
         _ef_pos(12, 'Security Rep Sr - E3', 'Hourly/Non-Exempt')], 12))
    _ef_search('intern', 0, json=_ef_page([], 0))
    # microsoft.eightfold.ai answers 429 mid-sweep; the page must be retried,
    # not dropped, and a repeat of an id already read must not duplicate it.
    _ef_search('early career', 0, status=429)
    _ef_search('early career', 0, json=_ef_page(
        [_ef_pos(9, 'Cybersecurity Intern', 'Co-op/Summer Intern'),
         _ef_pos(13, 'Cyber Analyst I - Early Career', '4 yr and up College')], 2))
    _ef_search('cloud engineer', 0, json=_ef_page([], 0))
    responses.get(EF_DETAIL, json={'data': {'jobDescription': '<p>Pursuing a BS.</p>'}})

    jobs = sj.scrape_eightfold('Acme', 'acme', 'acme.com')
    check('eightfold skips the experienced-hire track and dedupes ids',
          [j['title'] for j in jobs],
          ['Cybersecurity Intern',
           'Cyber Systems Security Engineering Associate - Early Career',
           'Security Rep Sr - E3', 'Cyber Analyst I - Early Career'])
    check('eightfold id, url, board and the ATS req it mirrors',
          (jobs[0]['id'], jobs[0]['url'], jobs[0]['board'], jobs[0]['ats_req']),
          ('eightfold_acme_9', 'https://acme.eightfold.ai/careers/job/9', 'Eightfold', 'R9'))
    check('eightfold joins standardized locations', jobs[1]['location'],
          'Colorado Springs, CO, US; Remote, US')
    detail_ids = [parse_qs(urlparse(c.request.url).query)['position_id'][0]
                  for c in responses.calls if c.request.url.startswith(EF_DETAIL)]
    check('eightfold fetches detail for title-level candidates only',
          sorted(detail_ids), ['11', '13', '9'])
    check('eightfold attaches the description', jobs[0].get('description'),
          '<p>Pursuing a BS.</p>')
    check('eightfold leaves a non-candidate without a description',
          'description' in jobs[2], False)


@responses.activate
def test_eightfold_none_vs_empty():
    for term in sj.EIGHTFOLD_TERMS:
        _ef_search(term, 0, json=_ef_page([], 0))
    check('eightfold empty board -> []', sj.scrape_eightfold('Acme', 'acme', 'acme.com'), [])
    responses.reset()
    responses.get(EF_SEARCH, status=403, json={'message': 'Not authorized for PCSX'})
    check('eightfold PCSX disabled -> None',
          sj.scrape_eightfold('Acme', 'acme', 'acme.com'), None)


@responses.activate
def test_eightfold_gives_up_after_sustained_429():
    responses.get(EF_SEARCH, status=429)
    check('eightfold sustained 429 -> None',
          sj.scrape_eightfold('Acme', 'acme', 'acme.com'), None)
    # One term's backoff steps, and no more: the other terms would only draw
    # the same refusal from a host that has already said no.
    check('eightfold stops at the first term that stays rate limited',
          len(responses.calls), len(sj.RATE_LIMIT_DELAYS) + 1)


@responses.activate
def test_eightfold_schema_drift_is_empty_not_crash():
    responses.get(EF_SEARCH, json={'status': 200, 'data': None})
    check('eightfold null data -> []', sj.scrape_eightfold('Acme', 'acme', 'acme.com'), [])


# --- scrape_phenom -------------------------------------------------------------
PH_API = 'https://careers.acme.org/widgets'


def _ph_job(n, title='Mechanical Engineer', locations=('McLean, Virginia, United States',)):
    return {'jobId': f'R{n}', 'reqId': f'R{n}', 'jobSeqNo': f'ACMEUSR{n}EXTERNAL',
            'title': title, 'location': locations[0], 'multi_location': list(locations)}


def _ph_search(term, offset, jobs, total):
    responses.post(PH_API, match=[responses.matchers.json_params_matcher(
        {'ddoKey': 'refineSearch', 'keywords': term, 'from': offset,
         'lang': 'en_us', 'country': 'us'}, strict_match=False)],
        json={'refineSearch': {'status': 200, 'totalHits': total,
                               'data': {'jobs': jobs}}})


@responses.activate
def test_phenom_paginates_and_fetches_details():
    size = sj.PHENOM_PAGE_SIZE
    full = [_ph_job(n) for n in range(size - 1)]
    full.append(_ph_job(900, 'Embedded Security Intern - Electronics Prototype',
                        ('Bedford, Massachusetts, United States',
                         'McLean, Virginia, United States')))
    _ph_search('cyber', 0, full, size + 1)
    _ph_search('cyber', size, [_ph_job(901, 'Cyber Analyst I')], size + 1)
    _ph_search('intern', 0, [_ph_job(900, 'Embedded Security Intern - Electronics Prototype')], 1)
    _ph_search('cloud engineer', 0, [], 0)
    responses.post(PH_API, match=[responses.matchers.json_params_matcher(
        {'ddoKey': 'jobDetail'}, strict_match=False)],
        json={'jobDetail': {'data': {'job': {'description': 'Requires 1 year.'}}}})

    jobs = sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')
    check('phenom pages past a full first page and dedupes across terms',
          len(jobs), size + 1)
    intern = next(j for j in jobs if j['id'] == 'phenom_careers.acme.org_R900')
    check('phenom url uses the site locale path', intern['url'],
          'https://careers.acme.org/us/en/job/R900')
    check('phenom keeps the ATS req it mirrors', intern['ats_req'], 'R900')
    check('phenom joins multi_location', intern['location'],
          'Bedford, Massachusetts, United States; McLean, Virginia, United States')
    check('phenom attaches the jobDetail description', intern.get('description'),
          'Requires 1 year.')
    details = [json.loads(c.request.body) for c in responses.calls
               if json.loads(c.request.body).get('ddoKey') == 'jobDetail']
    check('phenom fetches detail for title-level candidates only',
          sorted(d['jobId'] for d in details), ['R900', 'R901'])
    check('phenom detail carries the job sequence number',
          next(d['jobSeqNo'] for d in details if d['jobId'] == 'R900'),
          'ACMEUSR900EXTERNAL')
    check('phenom drops its private fields', any('_seq' in j for j in jobs), False)


@responses.activate
def test_phenom_caps_pages_on_a_fuzzy_match():
    # BAE's 'cyber' query matches 1,843 postings; only the ranked prefix is read.
    size = sj.PHENOM_PAGE_SIZE
    for page in range(sj.PHENOM_MAX_PAGES + 2):
        _ph_search('cyber', page * size, [_ph_job(page * size + n) for n in range(size)],
                   5000)
    _ph_search('intern', 0, [], 0)
    _ph_search('cloud engineer', 0, [], 0)
    jobs = sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')
    check('phenom stops at PHENOM_MAX_PAGES', len(jobs), sj.PHENOM_MAX_PAGES * size)


@responses.activate
def test_phenom_none_vs_empty():
    _ph_search('cyber', 0, [], 0)
    _ph_search('intern', 0, [], 0)
    _ph_search('cloud engineer', 0, [], 0)
    check('phenom empty board -> []',
          sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us'), [])
    responses.reset()
    responses.post(PH_API, status=404)
    check('phenom dead host -> None',
          sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us'), None)


def _partial_flags(jobs):
    return sorted({bool(j.get('partial_sweep')) for j in jobs or []})


@responses.activate
def test_eightfold_prefers_a_city_over_a_state_only_standardized_location():
    """Lockheed 'Software Cyber Engineer - SWE 0' read 'MD,US' for Hanover, MD."""
    def pos(pid, std, raw):
        return {'id': pid, 'name': 'Software Cyber Engineer - SWE 0',
                'standardizedLocations': std, 'locations': raw}
    _ef_search('cyber', 0, json=_ef_page([
        pos(1, ['MD,US'], ['Hanover, MD']),
        pos(2, ['MD,US', 'Orlando, FL, US'], ['Annapolis Junction, MD', 'Orlando, FL']),
        pos(3, ['Redmond, WA, US'], ['United States, Washington, Redmond']),
        pos(4, ['US', 'Redmond, WA, US'],
            ['United States, Multiple Locations, Multiple Locations',
             'United States, Washington, Redmond']),
        pos(5, [], ['Hanover, MD'])], 5))
    for term in sj.EIGHTFOLD_TERMS[1:]:
        _ef_search(term, 0, json=_ef_page([], 0))
    responses.get(EF_DETAIL, json={'data': {}})
    jobs = sj.scrape_eightfold('Lockheed Martin', 'acme', 'acme.com')
    check('eightfold takes the raw twin of a state-only standardized entry',
          [j['location'] for j in jobs],
          ['Hanover, MD', 'Annapolis Junction, MD; Orlando, FL, US', 'Redmond, WA, US',
           'US; Redmond, WA, US', 'Hanover, MD'])


@responses.activate
def test_eightfold_flags_a_cut_short_sweep():
    """Microsoft 'security' matches 970 postings against a 500 cap."""
    def run(max_pages):
        original = sj.EIGHTFOLD_MAX_PAGES
        try:
            sj.EIGHTFOLD_MAX_PAGES = max_pages
            return sj.scrape_eightfold('Acme', 'acme', 'acme.com')
        finally:
            sj.EIGHTFOLD_MAX_PAGES = original

    def search(second_page, **kwargs):
        responses.reset()
        _ef_search('cyber', 0, json=_ef_page(
            [_ef_pos(i, f'Mechanical Engineer {i}') for i in range(10)], 20))
        _ef_search('cyber', 10, **(kwargs or {'json': _ef_page(second_page, 20)}))
        for term in sj.EIGHTFOLD_TERMS[1:]:
            _ef_search(term, 0, json=_ef_page([], 0))

    search([_ef_pos(i, f'Mechanical Engineer {i}') for i in range(10, 20)])
    check('eightfold: a whole sweep is not partial', _partial_flags(run(2)), [False])
    check('eightfold: a term that hits the page cap flags every posting',
          _partial_flags(run(1)), [True])
    search(None, status=500)
    jobs = run(2)
    check('eightfold: a failed page mid-term keeps what it read, flagged',
          (len(jobs), _partial_flags(jobs)), (10, [True]))
    responses.reset()
    _ef_search('cyber', 0, status=500)
    for term in sj.EIGHTFOLD_TERMS[1:]:
        _ef_search(term, 0, json=_ef_page([], 0))
    check('eightfold: a sweep that lost pages and found nothing -> None', run(2), None)


@responses.activate
def test_phenom_flags_a_cut_short_sweep():
    """BAE 'cyber' matches 1,837 postings against a 200 cap."""
    size = sj.PHENOM_PAGE_SIZE
    _ph_search('cyber', 0, [_ph_job(n) for n in range(size)], 5000)
    _ph_search('intern', 0, [], 0)
    _ph_search('cloud engineer', 0, [], 0)
    responses.post(PH_API, status=500, match=[responses.matchers.json_params_matcher(
        {'ddoKey': 'refineSearch', 'keywords': 'cyber', 'from': size}, strict_match=False)])
    jobs = sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')
    check('phenom: a failed page mid-term keeps what it read, flagged',
          (len(jobs), _partial_flags(jobs)), (size, [True]))
    original = sj.PHENOM_MAX_PAGES
    try:
        sj.PHENOM_MAX_PAGES = 1
        jobs = sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')
    finally:
        sj.PHENOM_MAX_PAGES = original
    check('phenom: a term that hits the page cap flags every posting',
          _partial_flags(jobs), [True])
    responses.reset()
    _ph_search('cyber', 0, [_ph_job(1)], 1)
    _ph_search('intern', 0, [], 0)
    _ph_search('cloud engineer', 0, [], 0)
    check('phenom: a whole sweep is not partial',
          _partial_flags(sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')),
          [False])


# --- scrape_jibe ---------------------------------------------------------------
JB_API = 'https://careers.acme.org/api/jobs'


def _jb_job(n, title='Mechanical Engineer', city='Laurel', state='Maryland',
            country='US', **extra):
    data = {'slug': str(n), 'req_id': str(n), 'title': title, 'city': city,
            'state': state, 'country_code': country,
            'description': f'<p>Posting {n}.</p>',
            'apply_url': f'https://careers-acme.icims.com/jobs/{n}/login', **extra}
    return {'data': data}


def _jb_search(term, page, jobs=(), total=None, **kwargs):
    if 'status' not in kwargs:
        kwargs['json'] = {'jobs': list(jobs), 'totalCount': total, 'count': total}
    responses.get(JB_API, match=[responses.matchers.query_param_matcher(
        {'keywords': term, 'page': str(page), 'limit': str(sj.JIBE_PAGE_SIZE)})], **kwargs)


@responses.activate
def test_jibe_paginates_maps_fields_and_keeps_the_crawl_delay():
    size = sj.JIBE_PAGE_SIZE
    _jb_search('cyber', 1, [_jb_job(n) for n in range(size)], size + 1)
    _jb_search('cyber', 2, [_jb_job(900, '2027 Internship - Cyber Security - Cyber Dominance',
                                    tags9=['Internship'])], size + 1)
    # Exelon's '(Various Exelon Locations)' reqs list their other sites in
    # additional_locations, one of them foreign here.
    _jb_search('cybersecurity', 1, [
        _jb_job(900, '2027 Internship - Cyber Security - Cyber Dominance'),
        _jb_job(901, '2027 Summer Internship - Cyber Security', city='OAKBROOK TERRACE',
                state='Illinois', categories=[{'name': 'Intern/Co-Op'}],
                additional_locations=[
                    {'city': 'Washington', 'state': 'Washington, DC', 'country_code': 'US'},
                    {'city': 'Toronto', 'state': 'Ontario', 'country_code': 'CA'}]),
        _jb_job(902, 'Cyber Analyst', city=None, state=None,
                tags2=['International Programs'])], 3)
    _jb_search('intern', 1, [_jb_job(903, 'Security Intern', city='London', state='England',
                                     country='GB')], 1)
    _jb_search('cloud', 1, [], 0)
    delays = []
    sj.time.sleep = delays.append
    try:
        jobs = sj.scrape_jibe('Acme', 'careers.acme.org')
    finally:
        sj.time.sleep = lambda *a, **k: None

    check('jibe pages past a full first page, dedupes, skips a foreign-only req',
          len(jobs), size + 3)
    intern = next(j for j in jobs if j['id'] == 'jibe_careers.acme.org_900')
    check('jibe links the Jibe job page, not the iCIMS login wall',
          (intern['url'], intern['board']), ('https://careers.acme.org/jobs/900', 'Jibe'))
    check('jibe keeps the payload description', intern['description'], '<p>Posting 900.</p>')
    check('jibe reads an intern tag as an intern hint', intern['intern_hint'], True)
    multi = next(j for j in jobs if j['id'].endswith('_901'))
    check('jibe joins US locations and drops foreign ones', multi['location'],
          'Oakbrook Terrace, Illinois; Washington, DC')
    check('jibe reads an intern category as an intern hint', multi['intern_hint'], True)
    bare = next(j for j in jobs if j['id'].endswith('_902'))
    check('jibe falls back to the country for a placeless US req', bare['location'],
          'United States')
    check('jibe does not read International as intern', bare['intern_hint'], False)
    check('jibe waits the crawl delay between requests', delays,
          [sj.JIBE_REQUEST_DELAY] * len(sj.JIBE_TERMS))
    check('jibe sweep that finished is not partial',
          any(j.get('partial_sweep') for j in jobs), False)


@responses.activate
def test_jibe_joins_the_qualifications():
    """An iCIMS posting can file its years floor apart from the overview."""
    _jb_search('cyber', 1, [_jb_job(
        61001, 'Cybersecurity Engineer II',
        description='<p>As a cybersecurity engineer you will harden mission systems.</p>',
        responsibilities='<ul><li>Perform vulnerability assessments</li></ul>',
        qualifications='<p>You meet our minimum qualifications if you have a BS and 5+ '
                       'years of experience in cyber operations.</p>')], 1)
    for term in sj.JIBE_TERMS[1:]:
        _jb_search(term, 1, [], 0)
    job = sj.scrape_jibe('Acme', 'careers.acme.org')[0]
    check('jibe keeps the overview, responsibilities and qualifications',
          ('harden mission' in job['description'], 'vulnerability' in job['description'],
           '5+ years' in job['description']), (True, True, True))
    check('the qualifications floor reaches the experience gate',
          classify.evaluate_job(job['title'], job['location'], job['description']), None)


@responses.activate
def test_jibe_none_vs_empty():
    for term in sj.JIBE_TERMS:
        _jb_search(term, 1, [], 0)
    check('jibe empty board -> []', sj.scrape_jibe('Acme', 'careers.acme.org'), [])
    responses.reset()
    responses.get(JB_API, status=404)
    check('jibe dead host -> None', sj.scrape_jibe('Acme', 'careers.acme.org'), None)


@responses.activate
def test_jibe_retries_429_and_flags_a_cut_short_sweep():
    _jb_search('cyber', 1, status=429)
    _jb_search('cyber', 1, [_jb_job(1, 'Cyber Analyst I')], 1)
    _jb_search('cybersecurity', 1, [], 0)
    # A term that fails outright leaves postings unseen, so the sweep is partial
    # and retire_vanished_listings must not read the gap as closures.
    _jb_search('intern', 1, status=500)
    _jb_search('cloud', 1, [], 0)
    jobs = sj.scrape_jibe('Acme', 'careers.acme.org')
    check('jibe retries a 429 page', [j['title'] for j in jobs], ['Cyber Analyst I'])
    check('jibe flags a sweep with a failed term', jobs[0].get('partial_sweep'), True)
    responses.reset()
    responses.get(JB_API, status=429)
    check('jibe sustained 429 -> None', sj.scrape_jibe('Acme', 'careers.acme.org'), None)
    check('jibe stops at the first term that stays rate limited', len(responses.calls),
          len(sj.RATE_LIMIT_DELAYS) + 1)


@responses.activate
def test_a_host_that_takes_no_connection_is_asked_once_per_run():
    """On 2026-12-18 four Jibe hosts stopped taking connections, and each of
    their four terms was tried five times at a 20s connect timeout. The four
    boards ran past the 25-minute step limit and lost four scrapes in a row."""
    sj._down_hosts.clear()
    sj._refused_boards.clear()
    responses.get(JB_API, body=sj.requests.exceptions.ConnectTimeout('connect timeout=20'))
    first = sj.run_board(sj.BoardTask('Acme (jibe/careers.acme.org)', sj.scrape_jibe,
                                      ('Acme', 'careers.acme.org')))
    check('a host that takes no connection fails the board, not as a refusal',
          (first['status'], first['refused']), ('FAILED', False))
    check('after one try, since the delays outwait a rate limit and not a dead host',
          len(responses.calls), 1)
    again = sj.run_board(sj.BoardTask('Acme interns (jibe/careers.acme.org)', sj.scrape_jibe,
                                      ('Acme', 'careers.acme.org', ['intern'])))
    check('a second board on that host sends nothing',
          (again['status'], len(responses.calls)), ('FAILED', 1))
    responses.reset()
    sj._down_hosts.clear()
    responses.get(JB_API, body=sj.requests.exceptions.ReadTimeout('read timeout=20'))
    sj._get_json_patiently(JB_API)
    check('a host that connects and then stalls keeps every try, and is not down',
          (len(responses.calls), sorted(sj._down_hosts)), (len(sj.RATE_LIMIT_DELAYS) + 1, []))
    responses.reset()
    responses.get(JB_API, json={'jobs': []})
    responses.get(JB_API, body=sj.requests.exceptions.ConnectTimeout('connect timeout=20'))
    responses.get(JB_API, json={'jobs': [1]})
    check('a host that answered earlier in the run is tried again after one connect timeout',
          (sj._get_json_patiently(JB_API), sj._get_json_patiently(JB_API), sorted(sj._down_hosts)),
          ({'jobs': []}, {'jobs': [1]}, []))
    responses.reset()
    gh = 'https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true'
    responses.get(gh, body=sj.requests.exceptions.ConnectTimeout('connect timeout=20'))
    check('fetch_json gives up on the host the same way',
          (sj.fetch_json(gh), sj.fetch_json(gh), len(responses.calls)),
          (None, None, sj.MAX_RETRIES))
    responses.reset()
    responses.get(gh, body=sj.requests.exceptions.ConnectTimeout('connect timeout=20'))
    responses.get(gh, json={'jobs': []})
    sj._down_hosts.clear()
    check('a connect timeout that clears inside the retries leaves the host asked',
          (sj.fetch_json(gh), sorted(sj._down_hosts)), ({'jobs': []}, []))
    check('a host that is down is not a refusal', (sorted(sj._refused_hosts), sj._refused_boards),
          ([], {}))
    sj._down_hosts.clear()


@responses.activate
def test_jibe_caps_pages():
    size = sj.JIBE_PAGE_SIZE
    for page in range(1, sj.JIBE_MAX_PAGES + 2):
        _jb_search('cyber', page, [_jb_job(page * size + n) for n in range(size)], 5000)
    _jb_search('cybersecurity', 1, [], 0)
    _jb_search('intern', 1, [], 0)
    _jb_search('cloud', 1, [], 0)
    jobs = sj.scrape_jibe('Acme', 'careers.acme.org')
    check('jibe stops at JIBE_MAX_PAGES', len(jobs), sj.JIBE_MAX_PAGES * size)
    check('jibe flags a capped sweep', all(j.get('partial_sweep') for j in jobs), True)


def test_jibe_plumbs_through_config_and_retirement():
    config = {'jibe': [{'name': 'J', 'host': 'careers.j.org', 'search_terms': ['reverse']}]}
    check('build_tasks passes jibe entries through',
          [(t.label, t.args) for t in sj.build_tasks(config, board='jibe')],
          [('J (jibe/careers.j.org)', ('J', 'careers.j.org', ['reverse']))])
    check('fingerprint Jibe',
          sj.job_fingerprint('Acme', 'Jibe', 'https://careers.acme.org/jobs/59772'),
          ('Acme', 'Jibe', '59772'))


def test_new_boards_validate_config_and_plumb_through():
    check('eightfold rejects a tenant with /',
          sj.scrape_eightfold('X', 'evil.com/', 'x.com'), None)
    check('eightfold rejects a domain with @',
          sj.scrape_eightfold('X', 'acme', 'a@b.com'), None)
    check('phenom rejects a host with a path',
          sj.scrape_phenom('X', 'evil.com/x', 'en_us', 'us'), None)
    check('phenom rejects a lang with /', sj.scrape_phenom('X', 'a.org', 'en/us', 'us'), None)
    config = {
        'eightfold': [{'name': 'E', 'tenant': 'e', 'domain': 'e.com',
                       'search_terms': ['security']}],
        'phenom': [{'name': 'P', 'host': 'jobs.p.com', 'lang': 'en_global',
                    'country': 'global'}],
    }
    check('build_tasks passes eightfold and phenom entries through',
          [(t.label, t.args) for t in sj.build_tasks(config)][:2],
          [('E (eightfold/e)', ('E', 'e', 'e.com', False, ['security'])),
           ('P (phenom/jobs.p.com)', ('P', 'jobs.p.com', 'en_global', 'global', False, None))])
    check('fingerprint Eightfold',
          sj.job_fingerprint('Acme', 'Eightfold',
                             'https://acme.eightfold.ai/careers/job/996476900832'),
          ('Acme', 'Eightfold', '996476900832'))
    check('fingerprint Phenom',
          sj.job_fingerprint('Acme', 'Phenom', 'https://careers.acme.org/us/en/job/R117365'),
          ('Acme', 'Phenom', 'R117365'))


@responses.activate
def test_main_writes_run_events_with_inserted_row():
    responses.get(
        'https://boards-api.greenhouse.io/v1/boards/acme/jobs',
        json={'jobs': [{'id': 7, 'title': 'Security Engineering Intern',
                        'location': {'name': 'Austin, TX'},
                        'absolute_url': 'https://boards.greenhouse.io/acme/jobs/7',
                        'content': 'Summer 2027 internship'}]})
    saved = (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, os.getcwd())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'companies.yml').write_text('greenhouse:\n  - name: Acme\n    slug: acme\n')
        events_file = tmp / 'run_events.json'
        os.environ['RUN_EVENTS_FILE'] = str(events_file)
        try:
            os.chdir(tmp)
            sj.LISTINGS_FILE = tmp / 'listings.json'
            sj.SEEN_JOBS_FILE = tmp / 'seen_jobs.json'
            sj.BOARD_BASELINE_FILE = tmp / 'board_baseline.json'
            sj.rebuild_readme.main = lambda: None
            sys.argv = ['scrape_jobs.py', '--board', 'greenhouse']
            sj.main()
            events = json.loads(events_file.read_text())
        finally:
            del os.environ['RUN_EVENTS_FILE']
            (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, cwd) = saved
            os.chdir(cwd)
    check('events file carries the schema version', events['schema_version'], 1)
    check('events file lists the inserted row',
          [(r['company'], r['role'], r['type']) for r in events['added']],
          [('Acme', 'Security Engineering Intern', 'intern')])
    check('events file has no revived or retired rows',
          (events['revived'], events['retired']), ([], []))


@responses.activate
def test_main_stamps_twins_before_the_purge():
    """Purging RTX's closed Tewksbury twin renumbered the El Segundo and Tucson rows."""
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': []})
    twin = {'company': 'RTX', 'role': 'Embedded Security Software Engineer I (Onsite)',
            'type': 'newgrad', 'category': 'Security Engineering', 'clearance': False,
            'source': 'Community', 'date_added': '2026-07-10'}
    rows = [{**twin, 'location': 'Tewksbury, MA', 'url': '', 'closed': True,
             'closed_date': '2026-07-18'},
            {**twin, 'location': 'El Segundo, CA', 'url': 'https://rtx.example/job/1'},
            {**twin, 'location': 'Tucson, AZ', 'url': 'https://rtx.example/job/2'}]
    saved = (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, os.getcwd())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'companies.yml').write_text('greenhouse:\n  - name: Acme\n    slug: acme\n')
        try:
            os.chdir(tmp)
            sj.LISTINGS_FILE = tmp / 'listings.json'
            sj.LISTINGS_FILE.write_text(json.dumps(rows))
            sj.SEEN_JOBS_FILE = tmp / 'seen_jobs.json'
            sj.BOARD_BASELINE_FILE = tmp / 'board_baseline.json'
            sj.rebuild_readme.main = lambda: None
            sys.argv = ['scrape_jobs.py', '--board', 'greenhouse']
            sj.main()
            stored = json.loads(sj.LISTINGS_FILE.read_text())
        finally:
            (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, cwd) = saved
            os.chdir(cwd)
    check('the twins left after the purge keep the numbers they had',
          [(r['location'], r.get('twin')) for r in stored],
          [('El Segundo, CA', 1), ('Tucson, AZ', 2)])


# --- scrape_workable: the widget API has flat fields and locations[] ---------
WORKABLE_API = 'https://apply.workable.com/api/v1/widget/accounts/trailofbits'


def _workable_job(shortcode, title, *sites, telecommuting=False, city='', state='',
                  country='United States', description=''):
    return {'title': title, 'shortcode': shortcode, 'code': '',
            'employment_type': 'Full-time', 'telecommuting': telecommuting,
            'department': 'Assurance', 'url': f'https://apply.workable.com/j/{shortcode}',
            'shortlink': f'https://apply.workable.com/j/{shortcode}',
            'application_url': f'https://apply.workable.com/j/{shortcode}/apply',
            'published_on': '2026-08-27', 'created_at': '2026-08-27',
            'country': country, 'city': city, 'state': state, 'education': '',
            'experience': 'Entry level', 'function': '', 'industry': '',
            'locations': [{'country': c, 'countryCode': code, 'city': town,
                           'region': region, 'hidden': hidden}
                          for c, code, town, region, hidden in sites],
            'description': description}


US_ANYWHERE = ('United States', 'US', '', None, False)


@responses.activate
def test_workable_joins_the_sites_of_one_req():
    """Saalex 'Cybersecurity Engineer I' came back once for each of its two cities."""
    title = 'Cybersecurity Engineer I'
    responses.get(WORKABLE_API, json={'name': 'Saalex', 'jobs': [
        _workable_job('7EC6013170', title, city='Tidewater', state='Virginia'),
        _workable_job('A1B2C3D4E5', 'Help Desk Analyst', city='Austin', state='Texas'),
        _workable_job('7EC6013170', title, city='San Diego', state='California'),
        _workable_job('7EC6013170', title, city='San Diego', state='California')]})
    check('one posting per req, holding every site',
          [(j['title'], j['location']) for j in sj.scrape_workable('Saalex', 'trailofbits')],
          [(title, 'Tidewater, Virginia; San Diego, California'),
           ('Help Desk Analyst', 'Austin, Texas')])


@responses.activate
def test_workable_reads_locations_and_description():
    """Trail of Bits 'Security Engineer I, Application Security' never landed."""
    responses.get(WORKABLE_API, json={'name': 'Trail of Bits', 'description': '', 'jobs': [
        _workable_job('A1B2C3D4E5', 'Security Engineer I, Application Security', US_ANYWHERE,
                      telecommuting=True,
                      description='<p>Entry-level role on the application security team.</p>'),
        _workable_job('B1B2C3D4E5', 'Principal Scientist',
                      ('United States', 'US', 'Arlington', 'Virginia', False),
                      city='Arlington', state='Virginia'),
        _workable_job('C1B2C3D4E5', 'Security Engineer, Research',
                      ('United States', 'US', 'Portland', 'Oregon', False),
                      ('Croatia', 'HR', 'Zagreb', 'Grad Zagreb', False),
                      ('United States', 'US', 'Boston', 'Massachusetts', True)),
        _workable_job('D1B2C3D4E5', 'Senior Security Engineer Cryptography',
                      ('United Kingdom', 'GB', '', None, False),
                      telecommuting=True, country='United Kingdom'),
        _workable_job('E1B2C3D4E5', 'Security Analyst', city='Austin', state='Texas'),
        _workable_job('F1B2C3D4E5', 'SOC Analyst', US_ANYWHERE),
    ]})
    jobs = sj.scrape_workable('Trail of Bits', 'trailofbits')
    check('workable asks for descriptions in the same request',
          'details=true' in responses.calls[0].request.url, True)
    check('workable builds each location from locations[] and the flat fields',
          [j['location'] for j in jobs],
          ['Remote (US)', 'Arlington, Virginia',
           'Portland, Oregon; Zagreb, Grad Zagreb, Croatia',
           'United Kingdom', 'Austin, Texas', 'United States'])
    check('workable keeps the posting description',
          jobs[0]['description'], '<p>Entry-level role on the application security team.</p>')
    check('workable url and id use the shortcode',
          (jobs[0]['id'], jobs[0]['url']),
          ('workable_trailofbits_A1B2C3D4E5',
           'https://apply.workable.com/trailofbits/j/A1B2C3D4E5/'))
    check('a Workable req now passes the US filter, a UK one still fails',
          [sj.is_us_location(j['location']) for j in jobs[:4]], [True, True, True, False])
    check('the Trail of Bits entry-level req is accepted',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description'],
                          True), ('earlycareer', 'AppSec & ProdSec'))


# --- scrape_lever: requirement bullets live in `lists` ------------------------
@responses.activate
def test_lever_appends_lists_to_description():
    """Immuta 'Software Engineer II (Marketplace)' asks for 3 to 5 years in `lists`."""
    required = ('<div>\n\n<li><strong>Professional Experience:&nbsp;</strong>Typically '
                '3\u20135 years of professional software engineering experience.</li>\n'
                '<li>Proficiency with TypeScript.</li>\n\n</div>')
    responses.get('https://api.lever.co/v0/postings/immuta', json=[{
        'id': '7f6f1d3a-8f64-4a4e-9b1c-1a2b3c4d5e6f', 'text': 'Software Engineer II (Marketplace)',
        'country': 'US', 'categories': {'location': 'College Park, MD', 'commitment': 'Full Time'},
        'hostedUrl': 'https://jobs.lever.co/immuta/7f6f1d3a-8f64-4a4e-9b1c-1a2b3c4d5e6f',
        'descriptionPlain': 'Immuta is hiring a software engineer.',
        'lists': [{'text': 'CORE RESPONSIBILITIES', 'content': '<div><li>Build APIs.</li></div>'},
                  {'text': 'REQUIRED EXPERIENCE', 'content': required}]}])
    job = sj.scrape_lever('Immuta', 'immuta')[0]
    check('lever description keeps the intro and appends each list with its heading',
          job['description'].startswith('Immuta is hiring a software engineer.\n\n'
                                        'CORE RESPONSIBILITIES\n'), True)
    check('lever list html is stripped',
          ('<li>' in job['description'], 'Typically 3\u20135 years' in job['description']),
          (False, True))
    check('the years in lists now reach the experience gate',
          classify.evaluate_job(job['title'], job['location'], job['description'], True), None)
    check('...where the intro alone let the req through',
          classify.evaluate_job(job['title'], job['location'], 'Immuta is hiring.', True),
          ('earlycareer', 'Engineering @ Security Co'))


# --- scrape_smartrecruiters: descriptions for title-level candidates ---------
SR_POSTINGS = 'https://api.smartrecruiters.com/v1/companies/KudelskiSecurityInc/postings'
KUDELSKI_QUALIFICATIONS = (
    '<p>Qualifications<br />Education<br />*High School diploma, or equivalent '
    'experience/combined education, with additional specialized technical training '
    'equivalent to a technical Associate degree and/or demonstrated ability to perform '
    'assigned technical/para-engineering tasks and 3 years of experience<br />Experience'
    '<br />*2-3 years&apos; experience working with LAN and WAN topologies, TCP/IP '
    'protocol, SSL/TLS, OSI Model, firewalls, routers and switches required.</p>')


def _sr_posting(pid, name):
    return {'id': pid, 'name': name, 'uuid': f'uuid-{pid}', 'refNumber': f'REF{pid}',
            'ref': f'{SR_POSTINGS}/{pid}',
            'location': {'city': 'Atlanta', 'region': 'GA', 'country': 'us', 'remote': False},
            'typeOfEmployment': {'id': 'permanent', 'label': 'Full-time'}}


@responses.activate
def test_smartrecruiters_fetches_descriptions_for_candidates():
    """Kudelski 'Network Support Engineer I/II' wants 2 to 3 years."""
    responses.get(SR_POSTINGS, json={'offset': 0, 'limit': 100, 'totalFound': 3, 'content': [
        _sr_posting('114671999', 'Network Support Engineer I/II'),
        _sr_posting('114672000', 'Account Executive'),
        _sr_posting('114672001', 'Security Analyst I')]})
    responses.get(f'{SR_POSTINGS}/114671999', json={'id': '114671999', 'jobAd': {'sections': {
        'companyDescription': {'title': 'Company Description',
                               'text': '<p>Kudelski Security, Inc.</p>'},
        'jobDescription': {'title': 'Job Description', 'text': '<p>Support F5 customers.</p>'},
        'qualifications': {'title': 'Qualifications',
                           'text': KUDELSKI_QUALIFICATIONS},
        'additionalInformation': {'title': 'Additional Information', 'text': ''}}}})
    original = sj.SMARTRECRUITERS_DETAIL_CAP
    try:
        sj.SMARTRECRUITERS_DETAIL_CAP = 1
        jobs = sj.scrape_smartrecruiters('Kudelski Security', 'KudelskiSecurityInc', True)
    finally:
        sj.SMARTRECRUITERS_DETAIL_CAP = original
    detail_calls = [c.request.url for c in responses.calls if '/postings/' in c.request.url]
    check('smartrecruiters fetches detail for the first candidate only, within the cap',
          detail_calls, [f'{SR_POSTINGS}/114671999'])
    check('smartrecruiters description joins the jobAd sections with their titles',
          jobs[0]['description'],
          '<h3>Company Description</h3><p>Kudelski Security, Inc.</p>\n'
          '<h3>Job Description</h3><p>Support F5 customers.</p>\n'
          f'<h3>Qualifications</h3>{KUDELSKI_QUALIFICATIONS}')
    check('non-candidates and reqs past the cap carry no description',
          ['description' in j for j in jobs[1:]], [False, False])
    check('the posting years now reach the experience gate',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description'],
                          True), None)


@responses.activate
def test_oracle_and_smartrecruiters_use_the_security_flag():
    """Fortinet (Oracle) never fetched 'Software Engineer I'; LLNL spent its cap on interns."""
    host = 'fortinet.fa.us2.oraclecloud.com'
    base = f'https://{host}/hcmRestApi/resources/latest/'
    responses.get(base + 'recruitingCEJobRequisitions', json={'items': [{
        'TotalJobsCount': 1, 'requisitionList': [
            {'Id': '1', 'Title': 'Software Engineer I', 'PrimaryLocation': 'Sunnyvale, CA'}]}]})
    responses.get(base + 'recruitingCEJobRequisitionDetails', json={'items': [{
        'ExternalDescriptionStr': '<p>3+ years of experience.</p>'}]})
    responses.get(SR_POSTINGS, json={'totalFound': 1, 'content': [
        _sr_posting('1', 'Software Engineering Intern')]})
    responses.get(f'{SR_POSTINGS}/1', json={'jobAd': {'sections': {
        'qualifications': {'title': 'Qualifications', 'text': '<p>Enrolled in a BS.</p>'}}}})

    def details(fn, *args):
        responses.calls.reset()
        jobs = fn(*args)
        return len([c for c in responses.calls
                    if 'Details' in c.request.url or '/postings/' in c.request.url]), jobs

    check('oracle at a general employer skips a generic leveled title',
          details(sj.scrape_oracle, 'Acme', host, 'CX_1')[0], 0)
    count, jobs = details(sj.scrape_oracle, 'Fortinet', host, 'CX_1', True)
    check('oracle at a security company fetches it', count, 1)
    check('...so the experience gate sees the years',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description'],
                          True), None)
    check('smartrecruiters at a general employer skips a generic intern title',
          details(sj.scrape_smartrecruiters, 'LLNL', 'KudelskiSecurityInc')[0], 0)
    check('smartrecruiters at a security company fetches it',
          details(sj.scrape_smartrecruiters, 'Acme', 'KudelskiSecurityInc', True)[0], 1)

    config = {'smartrecruiters': [{'name': 'S', 'slug': 's', 'security_company': True}],
              'oracle': [{'name': 'O', 'host': 'o.fa.us2.oraclecloud.com', 'site': 'CX_1',
                          'security_company': True}],
              'greenhouse': [{'name': 'G', 'slug': 'g', 'security_company': True}]}
    check('build_tasks passes the flag to smartrecruiters and oracle only',
          [t.args for t in sj.build_tasks(config)][:3],
          [('G', 'g'), ('S', 's', True), ('O', 'o.fa.us2.oraclecloud.com', 'CX_1', True)])


# --- Workday: Motorola writes "More..." where others write "N Locations" -----
@responses.activate
def test_workday_more_suffix_fetches_locations():
    check('multi-location labels',
          [bool(sj.MULTI_LOCATION_RE.search(x)) for x in
           ('3 Locations', 'Chicago, IL, More...', 'Chicago, IL', 'Elmore...')],
          [True, True, False, False])
    path = '/job/Chicago-IL/Cybersecurity-Analyst-I_R59000'
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({'cyber': [{
        'total': 1, 'jobPostings': [{'title': 'Cybersecurity Analyst I', 'externalPath': path,
                                     'locationsText': 'Chicago, IL, More...'}]}]}))
    responses.get(f'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B{path}', json={
        'jobPostingInfo': {'location': 'Chicago, IL',
                           'additionalLocations': ['Plantation, FL', 'Allen, TX'],
                           'jobDescription': '<p>Entry-level SOC role.</p>'}})
    jobs = sj.scrape_workday('Motorola Solutions', 't', 'wd5', 'B')
    check('a trailing More... takes every site from the detail endpoint',
          jobs[0]['location'], 'Chicago, IL; Plantation, FL; Allen, TX')


# --- Workday: Parsons and Accenture list views carry no locationsText -------
@responses.activate
def test_workday_blank_list_location_fetches_detail():
    """Parsons puts its site in bulletFields and Accenture behind its req id,
    never in locationsText, so every candidate read as non-US."""
    path = '/job/US---FL-Melbourne/Associate-Vulnerability-Researcher-Engineer_R186346'
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({'cyber': [{
        'total': 1, 'jobPostings': [{
            'title': 'Associate Vulnerability Researcher Engineer', 'externalPath': path,
            'bulletFields': ['US - FL, Melbourne', 'R186346']}]}]}))
    responses.get(f'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B{path}', json={
        'jobPostingInfo': {'location': 'US - FL, Melbourne',
                           'jobDescription': '<p>Reverse engineer embedded systems.</p>'}})
    jobs = sj.scrape_workday('Parsons', 't', 'wd5', 'B')
    check('a blank list location takes the detail endpoint\'s site',
          jobs[0]['location'], 'US - FL, Melbourne')
    check('the detail site reaches the board as a US row',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'],
                          jobs[0].get('description', '')) is not None, True)


@responses.activate
def test_workday_opt_in_term_hits_fetch_details():
    """Palo Alto Networks' new-grad reqs are titled a flat 'Software Engineer' and
    only the description says "Bachelor's degree earned recently". cxs search
    reads descriptions, so the opt-in term finds them, and only the detail
    can prove the level."""
    hit = '/job/Office---USA---CA---Headquarters/Software-Engineer_JR-011497'
    flat = '/job/Office---USA---CA---Headquarters/Software-Engineer_JR-009999'
    sales = '/job/Office---USA---CA---Headquarters/Account-Manager_JR-011500'
    loc = 'Office - USA - CA - Headquarters'

    def posting(path, title='Software Engineer'):
        return {'title': title, 'externalPath': path, 'locationsText': loc}

    # The 'graduate' sweep lists the hit first, so it must still count as an
    # opt-in hit after the dedup.
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
        'graduate': [{'total': 2, 'jobPostings': [posting(hit), posting(flat)]}],
        'earned recently': [{'total': 2, 'jobPostings': [posting(hit),
                                                         posting(sales, 'Account Manager')]}]}))
    detail = responses.get(f'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B{hit}', json={
        'jobPostingInfo': {'location': loc,
                           'jobDescription': "<p>Bachelor's degree earned recently or anticipated "
                                             'to be earned within the next 12 months.</p>'}})
    jobs = sj.scrape_workday('Palo Alto Networks', 't', 'wd5', 'B', True, ['earned recently'])
    by_path = {j['url'].rsplit('/', 1)[-1]: j for j in jobs}
    found = by_path['Software-Engineer_JR-011497']
    check('only the cyber-eligible opt-in hit gets a detail fetch',
          (detail.call_count, len([c for c in responses.calls if c.request.method == 'GET'])),
          (1, 1))
    check('the detail marks the opt-in hit new grad',
          classify.evaluate_job(found['title'], found['location'], found['description'], True),
          ('newgrad', 'Engineering @ Security Co'))
    check('a flat title from a default term still skips the detail',
          'description' in by_path['Software-Engineer_JR-009999'], False)


# --- a failed detail fetch defers a candidate instead of admitting it -------
@responses.activate
def test_a_failed_workday_detail_defers_the_posting():
    """A 503 on the detail fetch admitted a 6-year 'Security Engineer II' as early career."""
    path = '/job/Reston-VA/Security-Engineer-II_R9'
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({'security': [{
        'total': 1, 'jobPostings': [{'title': 'Security Engineer II', 'externalPath': path,
                                     'locationsText': 'Reston, VA'}]}]}))
    detail = f'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B{path}'
    responses.get(detail, status=503)
    jobs = sj.scrape_workday('Acme', 't', 'wd5', 'B')
    check('the posting stays in the scrape, marked and without a description',
          [(j['title'], j.get('detail_failed'), 'description' in j) for j in jobs],
          [('Security Engineer II', True, False)])
    check('a 503 is not a refusal', jobs[0]['detail_refused'], False)
    responses.replace(responses.GET, detail, status=403, json={'errorCode': 'S22'})
    check('nor is the 403 of a closed req',
          [j['detail_refused'] for j in sj.scrape_workday('Acme', 't', 'wd5', 'B')], [False])
    responses.replace(responses.GET, detail, status=403, headers={'cf-mitigated': 'challenge'})
    check('a bot check is',
          [j['detail_refused'] for j in sj.scrape_workday('Acme', 't', 'wd5', 'B')], [True])
    sj._refused_hosts.clear()
    responses.replace(responses.GET, detail, status=503)
    seen = {}
    added, _ = sj.insert_new_listings([], jobs, seen, {}, '2026-10-29')
    check('the posting is neither added nor stamped seen', (added, seen), ([], {}))
    responses.replace(responses.GET, detail, json={'jobPostingInfo': {
        'location': 'Reston, VA',
        'jobDescription': '<p>Requires 6+ years of security engineering experience.</p>'}})
    jobs = sj.scrape_workday('Acme', 't', 'wd5', 'B')
    added, _ = sj.insert_new_listings([], jobs, seen, {}, '2026-10-30')
    check('the next run reads the description and the experience gate keeps it off',
          ('detail_failed' in jobs[0], added), (False, []))


@responses.activate
def test_a_failed_detail_defers_only_an_unheld_posting():
    """A req an open row held logged DEFERRED though it could add nothing, and no
    deferral reached the closing summary, so a detail endpoint failing every run
    stopped new candidates while its board read 'ok'."""
    path = '/job/Reston-VA/Security-Engineer-II_R9'
    url = f'https://t.wd5.myworkdayjobs.com/B{path}'
    job = {'id': f'workday_t_{path}', 'company': 'Acme', 'title': 'Security Engineer II',
           'location': 'Reston, VA', 'url': url, 'board': 'Workday', 'detail_failed': True}
    # The open row holds the req under the location slug Workday moved off.
    row = {'company': 'Acme', 'role': 'Security Engineer II', 'location': 'Herndon, VA',
           'type': 'earlycareer', 'category': 'Security Engineering', 'clearance': False,
           'url': url.replace('Reston-VA', 'Herndon-VA'), 'source': 'Workday',
           'date_added': '2026-10-01'}
    other = dict(job, id=job['id'].replace('_R9', '_R10'), url=url.replace('_R9', '_R10'))
    deferred = []
    added, _ = sj.insert_new_listings([row], [job, other], {}, {}, '2026-10-29', deferred)
    check('only the req no row holds is deferred, and nothing is added',
          ([j['id'] for j in deferred], added), ([other['id']], []))

    responses.get(SR_POSTINGS, json={'totalFound': 1, 'content': [
        _sr_posting('1', 'Security Analyst I')]})
    detail = responses.get(f'{SR_POSTINGS}/1', status=502)
    config = 'smartrecruiters:\n  - name: Kudelski Security\n    slug: KudelskiSecurityInc\n'
    out, _ = _run_main(config, [], ['--dry-run', '--board', 'smartrecruiters'])
    check('the closing summary counts the deferral',
          (compare_runs.parse_log(out).summary or '').endswith(
              ', deferred 1 on a failed detail fetch'), True)
    responses.replace(detail.method, detail.url, json={'jobAd': {'sections': {}}})
    out, _ = _run_main(config, [], ['--dry-run', '--board', 'smartrecruiters'])
    check('a run with no deferral prints the summary it always has',
          'deferred' in (compare_runs.parse_log(out).summary or 'deferred'), False)


def test_a_posting_an_earlier_run_read_is_not_counted_as_deferred():
    """Software Engineering Institute's four reqs were read and turned down by
    2026-12-26, and made 16 of the 23 deferrals in the four full scrapes after
    2026-12-31, beside Arete 'Cyber Threat Intelligence Intern', which no run had read."""
    def job(company, title, req):
        path = f'/job/Pittsburgh-PA/{req}'
        return {'id': f'workday_t_{path}', 'company': company, 'title': title,
                'location': 'Pittsburgh, PA', 'board': 'Workday', 'detail_failed': True,
                'url': f'https://t.wd5.myworkdayjobs.com/B{path}'}

    turned_down = job('Software Engineering Institute', 'AI Red Team Engineer', 'AI_R1')
    unread = job('Arete', 'Cyber Threat Intelligence Intern', 'CTI_R2')
    # Read, accepted and on the board until its row closed, so it can join again.
    accepted = job('AeroVironment', 'Computer Network Defense Analyst (CNDA) Level 1', 'CNDA_R3')
    keys = {j['id']: sj.posting_key('Workday', j['url']) for j in (turned_down, accepted)}
    store = {keys[accepted['id']]: {'title': accepted['title'], 'verdict': 'accept',
                                    'reason': 'SOC work.', 'by': 'reader'}}
    deferred, out = [], io.StringIO()
    sj._described.clear()
    sj._described.update(dict.fromkeys(keys.values(), '2026-12-26'))
    try:
        with contextlib.redirect_stdout(out):
            added, _ = sj.insert_new_listings(
                [], [turned_down, unread, accepted], {}, {}, '2027-01-02', deferred,
                sj.reader.Readings(store, {}, '2027-01-02'))
    finally:
        sj._described.clear()
    check('a posting read before and turned down is not counted, one that can still join is',
          ([j['company'] for j in deferred], added), (['Arete', 'AeroVironment'], []))
    check('the log tells the two apart, and compare_runs reads both',
          dict(compare_runs.parse_log(out.getvalue()).deferred),
          {('Software Engineering Institute — AI Red Team Engineer', 'read-before'): 1,
           ('Arete — Cyber Threat Intelligence Intern', 'detail'): 1,
           ('AeroVironment — Computer Network Defense Analyst (CNDA) Level 1', 'detail'): 1})


@responses.activate
def test_failed_detail_fetches_are_marked_on_every_detail_source():
    host = 'acme.fa.us2.oraclecloud.com'
    base = f'https://{host}/hcmRestApi/resources/latest/'
    responses.get(base + 'recruitingCEJobRequisitions', json={'items': [{
        'TotalJobsCount': 1, 'requisitionList': [
            {'Id': '1', 'Title': 'Cyber Engineer Associate', 'PrimaryLocation': 'Reston, VA'}]}]})
    oracle_detail = responses.get(base + 'recruitingCEJobRequisitionDetails', status=500)
    responses.get(SR_POSTINGS, json={'totalFound': 1, 'content': [
        _sr_posting('1', 'Security Analyst I')]})
    responses.get(f'{SR_POSTINGS}/1', status=502)
    for term in sj.EIGHTFOLD_TERMS:
        _ef_search(term, 0, json=_ef_page([_ef_pos(1, 'Cyber Analyst I')], 1))
    responses.get(EF_DETAIL, status=429)
    for term in sj.PHENOM_TERMS:
        _ph_search(term, 0, [_ph_job(1, 'Cyber Analyst I')], 1)
    responses.post(PH_API, match=[responses.matchers.json_params_matcher(
        {'ddoKey': 'jobDetail'}, strict_match=False)], status=503)

    def flags(jobs):
        return [(j.get('detail_failed', False), 'description' in j) for j in jobs]

    check('oracle, smartrecruiters, eightfold and phenom mark a failed detail fetch',
          [flags(sj.scrape_oracle('Acme', host, 'CX_1')),
           flags(sj.scrape_smartrecruiters('Acme', 'KudelskiSecurityInc')),
           flags(sj.scrape_eightfold('Acme', 'acme', 'acme.com')),
           flags(sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us'))],
          [[(True, False)]] * 4)
    responses.replace(oracle_detail.method, oracle_detail.url, json={'items': []})
    check('an oracle detail with no items is an empty body, not a failure',
          flags(sj.scrape_oracle('Acme', host, 'CX_1')), [(False, False)])


# --- flat security titles on the boards that pay a request per description ---
FLAT_BODY = '<p>2+ years of experience with security monitoring and incident response.</p>'


@responses.activate
def test_workday_leaves_flat_security_titles_unread():
    """Reading them took a dry run from 4 terms or details lost to a 429 up to
    34, most on tenants that list no flat title, so Workday reads leveled
    titles only."""
    rows = [{'title': title, 'externalPath': f'/job/McLean-VA/{req}', 'locationsText': site}
            for title, req, site in (('Cybersecurity Analyst', 'R1', 'McLean, VA'),
                                     ('Cybersecurity Analyst', 'R2', '2 Locations'),
                                     ('Cyber Analyst I', 'R3', 'McLean, VA'))]
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
        'cyber': [{'total': len(rows), 'jobPostings': rows}]}))
    for row in rows:
        responses.get(f'https://t.wd5.myworkdayjobs.com/wday/cxs/t/B{row["externalPath"]}',
                      json={'jobPostingInfo': {'location': 'McLean, VA',
                                               'jobDescription': FLAT_BODY}})
    jobs = sj.scrape_workday('Acme', 't', 'wd5', 'B')
    check('workday asks for the leveled title only',
          [c.request.url.rsplit('/', 1)[-1] for c in responses.calls
           if c.request.method == 'GET'], ['R3'])
    check('...and the flat titles carry no description and no failure',
          [('description' in j, j.get('detail_failed', False)) for j in jobs],
          [(False, False), (False, False), (True, False)])


@responses.activate
def test_oracle_and_smartrecruiters_read_leveled_titles_before_flat_ones():
    """Both boards stop at 30 detail requests, and flat titles outnumber leveled
    ones, so in feed order a flat title would take the request a leveled req
    further down the feed needs."""
    host = 'acme.fa.us2.oraclecloud.com'
    base = f'https://{host}/hcmRestApi/resources/latest/'
    titles = ['Cybersecurity Analyst', 'Cyber Engineer Associate', 'SOC Analyst',
              'Security Analyst I', 'Penetration Tester']
    responses.get(base + 'recruitingCEJobRequisitions', json={'items': [{
        'TotalJobsCount': 6, 'requisitionList': [
            {'Id': str(n), 'Title': title, 'PrimaryLocation': 'Reston, VA'}
            for n, title in enumerate(titles, 1)]
        + [{'Id': '6', 'Title': 'Cybersecurity Analyst', 'PrimaryLocation': 'Pune, India'}]}]})
    responses.get(base + 'recruitingCEJobRequisitionDetails', json={'items': [{
        'ExternalDescriptionStr': FLAT_BODY}]})
    responses.get(SR_POSTINGS, json={'totalFound': 5, 'content': [
        _sr_posting(str(n), title) for n, title in enumerate(titles, 1)]})
    for n in range(1, 6):
        responses.get(f'{SR_POSTINGS}/{n}', json={'jobAd': {'sections': {
            'qualifications': {'title': 'Qualifications', 'text': FLAT_BODY}}}})

    def read(fn, name, cap, *args):
        responses.calls.reset()
        original = getattr(sj, name)
        try:
            setattr(sj, name, cap)
            jobs = fn(*args)
        finally:
            setattr(sj, name, original)
        asked = [parse_qs(urlparse(c.request.url).query)['finder'][0].split('"')[1]
                 if 'Details' in c.request.url else c.request.url.rsplit('/', 1)[-1]
                 for c in responses.calls
                 if 'Details' in c.request.url or '/postings/' in c.request.url]
        return asked, jobs

    asked, jobs = read(sj.scrape_oracle, 'ORACLE_DETAIL_CAP', 3, 'Acme', host, 'CX_1')
    check('oracle spends its cap on the leveled titles, then the first flat one',
          asked, ['2', '4', '1'])
    check('...and the flat title it read reaches the board',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description']),
          ('earlycareer', 'Security Engineering'))
    check('oracle with room reads every flat title listed in the US, never one abroad',
          read(sj.scrape_oracle, 'ORACLE_DETAIL_CAP', 30, 'Acme', host, 'CX_1')[0],
          ['2', '4', '1', '3', '5'])
    check('oracle still keeps its internal req id out of every posting',
          any('_req' in j for j in jobs), False)
    asked, jobs = read(sj.scrape_smartrecruiters, 'SMARTRECRUITERS_DETAIL_CAP', 3,
                       'Acme', 'KudelskiSecurityInc')
    check('smartrecruiters spends its cap the same way', asked, ['2', '4', '1'])
    check('a flat title past the cap carries no description',
          ['description' in j for j in jobs], [True, True, False, True, False])


@responses.activate
def test_eightfold_and_phenom_read_flat_security_titles():
    for term in sj.EIGHTFOLD_TERMS:
        _ef_search(term, 0, json=_ef_page(
            [_ef_pos(1, 'Cybersecurity Analyst'),
             _ef_pos(2, 'Cybersecurity Analyst', locations=('Bengaluru, KA, IN',)),
             _ef_pos(3, 'Security Administrator')], 3))
    responses.get(EF_DETAIL, json={'data': {'jobDescription': FLAT_BODY}})
    for term in sj.PHENOM_TERMS:
        _ph_search(term, 0, [
            _ph_job(1, 'Cybersecurity Analyst'),
            _ph_job(2, 'Cybersecurity Analyst', ('Farnborough, Hampshire, United Kingdom',)),
            _ph_job(3, 'Security Administrator')], 3)
    responses.post(PH_API, match=[responses.matchers.json_params_matcher(
        {'ddoKey': 'jobDetail'}, strict_match=False)],
        json={'jobDetail': {'data': {'job': {'description': FLAT_BODY}}}})

    jobs = sj.scrape_eightfold('Acme', 'acme', 'acme.com')
    check('eightfold reads the flat security title listed in the US only',
          [parse_qs(urlparse(c.request.url).query)['position_id'][0]
           for c in responses.calls if c.request.url.startswith(EF_DETAIL)], ['1'])
    check('...and its description levels it',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description']),
          ('earlycareer', 'Security Engineering'))
    jobs = sj.scrape_phenom('Acme', 'careers.acme.org', 'en_us', 'us')
    check('phenom reads the flat security title listed in the US only',
          [body['jobId'] for body in (json.loads(c.request.body) for c in responses.calls
                                      if c.request.url == PH_API)
           if body.get('ddoKey') == 'jobDetail'], ['R1'])
    check('...and its description levels it',
          classify.evaluate_job(jobs[0]['title'], jobs[0]['location'], jobs[0]['description']),
          ('earlycareer', 'Security Engineering'))


# --- amazon.jobs: loc_query ranks, the country filter restricts --------------
@responses.activate
def test_amazon_restricts_to_us_reqs():
    responses.get('https://www.amazon.jobs/en/search.json', json={'hits': 0, 'jobs': []})
    check('an empty amazon search is an empty board', sj.scrape_amazon(), [])
    query = parse_qs(urlparse(responses.calls[0].request.url).query)
    check('amazon search filters to US reqs', query.get('normalized_country_code[]'), ['USA'])


@responses.activate
def test_smartrecruiters_and_amazon_flag_a_cut_short_sweep():
    """A failed page mid-sweep used to come back as a plain, unflagged list."""
    sr = 'https://api.smartrecruiters.com/v1/companies/Acme/postings'
    full = {'totalFound': 300, 'content': [
        {'id': str(i), 'name': 'Accountant',
         'location': {'country': 'us', 'city': 'Austin', 'region': 'TX'}} for i in range(100)]}
    responses.get(sr, json=full, match=_at_offset(0))
    responses.get(sr, status=404, match=_at_offset(100))
    jobs = sj.scrape_smartrecruiters('Acme', 'Acme')
    check('smartrecruiters: a failed second page keeps the first, flagged',
          (len(jobs), _partial_flags(jobs)), (100, [True]))

    amazon = 'https://www.amazon.jobs/en/search.json'

    def hits(start, count, total=300):
        return {'hits': total, 'jobs': [{'id_icims': str(i), 'title': 'Accountant',
                                         'location': 'US, WA, Seattle'}
                                        for i in range(start, start + count)]}
    page = hits(0, 100)
    responses.get(amazon, json=page, match=_at_offset(0))
    responses.get(amazon, status=404, match=_at_offset(100))
    jobs = sj.scrape_amazon()
    check('amazon: a failed second page keeps the first, flagged',
          (len(jobs), _partial_flags(jobs)), (100, [True]))
    # Amazon's 324 US reqs span four pages.
    responses.reset()
    responses.get(amazon, json=hits(0, 100, 150), match=_at_offset(0))
    responses.get(amazon, json=hits(100, 50, 150), match=_at_offset(100))
    jobs = sj.scrape_amazon()
    check('amazon: a whole sweep pages by offset',
          (len({j['id'] for j in jobs}), len(jobs), _partial_flags(jobs)), (150, 150, [False]))

    responses.reset()
    responses.get(sr, json=full)
    responses.get(amazon, json=page)
    original = sj.MAX_PAGES
    try:
        sj.MAX_PAGES = 1
        capped = (sj.scrape_smartrecruiters('Acme', 'Acme'), sj.scrape_amazon())
    finally:
        sj.MAX_PAGES = original
    check('smartrecruiters and amazon: the page cap flags every posting',
          [_partial_flags(jobs) for jobs in capped], [[True], [True]])

    responses.reset()
    responses.get(sr, status=404)
    responses.get(amazon, status=404)
    check('a first page that fails is still None, not []',
          (sj.scrape_smartrecruiters('Acme', 'Acme'), sj.scrape_amazon()), (None, None))


@responses.activate
def test_oracle_pages_and_flags_a_cut_short_sweep():
    """JPMorgan's Oracle site CX_1001 lists 7,300 reqs, 200 to a page."""
    # Every other Oracle mock is one short page, so the offset and the partial
    # flag on a failed page never ran.
    host = 'acme.fa.us2.oraclecloud.com'
    offsets, failing = [], set()

    def reqs(request):
        finder = parse_qs(urlparse(request.url).query)['finder'][0]
        offset = int(dict(p.split('=') for p in finder.split(';')[1].split(','))['offset'])
        offsets.append(offset)
        if offset in failing:
            return 500, {}, ''
        page = [{'Id': str(n), 'Title': 'Accountant', 'PrimaryLocation': 'Austin, TX'}
                for n in range(offset, min(offset + 200, 400))]
        return 200, {}, json.dumps({'items': [{'TotalJobsCount': 400, 'requisitionList': page}]})
    responses.add_callback(responses.GET, f'https://{host}/hcmRestApi/resources/latest/'
                           'recruitingCEJobRequisitions', callback=reqs)
    jobs = sj.scrape_oracle('Acme', host, 'CX_1')
    check('oracle pages by offset through a whole board',
          (offsets, len({j['id'] for j in jobs}), _partial_flags(jobs)), ([0, 200], 400, [False]))
    failing.add(200)
    jobs = sj.scrape_oracle('Acme', host, 'CX_1')
    check('oracle: a failed second page keeps the first, flagged',
          (len(jobs), _partial_flags(jobs)), (200, [True]))
    # With page 200 still failing, a pager that ignored the cap was flagged
    # for that failure and passed.
    failing.clear()
    offsets.clear()
    original = sj.MAX_PAGES
    try:
        sj.MAX_PAGES = 1
        jobs = sj.scrape_oracle('Acme', host, 'CX_1')
    finally:
        sj.MAX_PAGES = original
    check('oracle: the page cap stops the sweep and flags every posting',
          (offsets, len(jobs), _partial_flags(jobs)), ([0], 200, [True]))


# --- rows whose board left companies.yml --------------------------------------
def test_retire_orphaned_listings():
    """Todyl's Ashby entry was dropped in 4e80f86 and its row stayed open."""
    config = {'ashby': [{'name': 'Lakera', 'slug': 'lakera.ai'}],
              'greenhouse': [{'name': 'Acme', 'slug': 'acme'}]}
    ashby = 'https://jobs.ashbyhq.com/Todyl/7ebf4aa1-b1eb-451d-a81e-c1f49336a8a3'
    listings = [
        _listing('Todyl', 'Site Reliability Engineer II', ashby, source='Ashby'),
        _listing('Lakera', 'AI Security Engineer', ashby, source='Ashby'),
        _listing('ACME', 'Case Differs', 'https://boards.greenhouse.io/acme/jobs/1'),
        _listing('Acme', 'Moved Off Workday', 'https://acme.wd1.myworkdayjobs.com/x/job/y',
                 source='Workday'),
        _listing('Amazon', 'Security Engineer I', 'https://www.amazon.jobs/en/jobs/1',
                 source='Amazon Jobs'),
        _listing('Todyl', 'Maintainer Pick', 'https://todyl.com/careers', source='Community'),
        _listing('Todyl', 'Unknown Feed', 'https://todyl.com/jobs/1', source='Some Feed'),
        _listing('Todyl', 'Already Closed', '', source='Ashby', closed=True),
    ]
    retired, renamed = sj.retire_orphaned_listings(listings, config, '2026-09-28')
    check('without a live posting only a case-only difference is renamed',
          [(e['role'], old, e['company']) for e, old in renamed],
          [('Case Differs', 'ACME', 'Acme')])
    check('rows whose company has no board for their source retire',
          [e['role'] for e in retired], ['Site Reliability Engineer II', 'Moved Off Workday'])
    check('an orphaned row is blanked the way the revive path expects',
          (listings[0]['url'], listings[0]['closed'], listings[0]['closed_date']),
          ('', True, '2026-09-28'))
    check('configured, Amazon, Community, unknown-source and closed rows are untouched',
          [bool(e['url']) for e in listings[1:3] + listings[4:7]], [True] * 5)
    check('an empty config retires nothing',
          sj.retire_orphaned_listings([_listing('Todyl', 'X', ashby, source='Ashby')], {},
                                      '2026-09-28'), ([], []))


# --- check_links: a 200 whose title says the job is gone ----------------------
def test_check_links_stops_asking_a_host_that_refuses():
    rows = [{'company': 'Amazon', 'role': f'Security Engineer {n}', 'source': 'Amazon Jobs',
             'url': f'https://www.amazon.jobs/en/jobs/{n}', 'date_added': '2026-09-20'}
            for n in (1, 2, 3)]
    rows.append({'company': 'Acme', 'role': 'Analyst', 'source': 'Community',
                 'url': 'https://acme.com/careers/analyst', 'date_added': '2026-09-20'})
    asked = []

    def refuse_amazon(url, soft_404=False):
        asked.append(url)
        return 429 if 'amazon.jobs' in url else 200

    saved = check_links.LISTINGS_FILE, check_links.fetch_status_within
    with tempfile.TemporaryDirectory() as tmp:
        check_links.LISTINGS_FILE = Path(tmp) / 'listings.json'
        check_links.LISTINGS_FILE.write_text(json.dumps(rows))
        check_links.fetch_status_within = refuse_amazon
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                check_links.main()
            stored = json.loads(check_links.LISTINGS_FILE.read_text())
        finally:
            check_links.LISTINGS_FILE, check_links.fetch_status_within = saved
    check('a 429 ends the requests to that host, and other hosts are still asked', asked,
          ['https://www.amazon.jobs/en/jobs/1', 'https://acme.com/careers/analyst'])
    check('the rows it skipped are named', out.getvalue().count('host refused earlier'), 2)
    check('and no row is closed or marked dead for a refusal', stored, rows)


@responses.activate
def test_check_links_soft_404():
    def page(url, title, content_type='text/html;charset=utf-8'):
        body = '<html><head>' + ('' if title is None else f'<title>{title}</title>')
        responses.get(url, status=200, body=body + '</head><body></body></html>',
                      content_type=content_type)

    bofa = 'https://careers.bankofamerica.com/en-us/students/job-detail/99999/x'
    page(bofa, '404 Page not found')
    page('https://jobs.hii-tsd.com/job/x/1391900000/', '')
    page('https://jobs.hii-tsd.com/job/x/1391937800/',
         'Cyberspace Operations Analyst 1 Job Details | HII&#39;s Mission Technologies')
    page('https://acme.com/expired', ' This job has expired\n')
    page('https://acme.com/no-title', None)
    page('https://acme.com/pdf', '', content_type='application/pdf')
    soft = check_links.SOFT_404
    check('a 200 with a not-found title or an empty title is a soft 404',
          [check_links.fetch_status(r.url, soft_404=True) for r in responses.registered()],
          [soft, soft, 200, soft, 200, 200])
    check('without soft_404 the raw status stands',
          check_links.fetch_status(bofa), 200)

    row = {'company': 'Bank of America', 'role': 'Analyst', 'source': 'Community', 'url': bofa}
    check('a soft 404 starts the streak like a real one',
          check_links.record_result(row, check_links.fetch_status(bofa, soft_404=True),
                                    '2026-09-27'), False)
    check('a second soft day is not enough, since an app can load with no title',
          check_links.record_result(row, soft, '2026-09-28'), False)
    check('the third distinct day closes it',
          (check_links.record_result(row, soft, '2026-09-29'), row['url']), (True, ''))


# --- check_links: a redirect that drops the req id -----------------------------
@responses.activate
def test_check_links_redirect_that_drops_the_req():
    gone = 'https://boards.greenhouse.io/acme/jobs/4412345'
    responses.get(gone, status=302, headers={'Location': 'https://boards.greenhouse.io/acme?error=true'})
    responses.get('https://boards.greenhouse.io/acme', status=200, body='<title>Jobs at Acme</title>',
                  content_type='text/html')
    search = 'https://careers.acme.com/job/SOC-Analyst/882211'
    responses.get(search, status=301, headers={'Location': 'https://careers.acme.com/search'})
    responses.get('https://careers.acme.com/search', status=200,
                  body='<title>Search jobs</title>', content_type='text/html')
    moved = 'https://careers.acme.com/job/882299'
    responses.get(moved, status=301,
                  headers={'Location': 'https://careers.acme.com/en/job/882299/soc-analyst'})
    responses.get('https://careers.acme.com/en/job/882299/soc-analyst', status=200,
                  body='<title>SOC Analyst</title>', content_type='text/html')
    check('a redirect to an error page or a page without the req id is a soft 404',
          [check_links.fetch_status(u, soft_404=True) for u in (gone, search, moved)],
          [check_links.SOFT_404, check_links.SOFT_404, 200])
    check('a scraped-row check does not read redirects',
          check_links.fetch_status(search), 200)
    # The req id is 14391; the 2027 in the slug is the cohort year.
    bofa = ('https://careers.bankofamerica.com/en-us/students/job-detail/14391/'
            'global-technology-summer-analyst-2027-cybersecurity-analyst-multiple-locations')
    retitled = ('https://careers.bankofamerica.com/en-us/students/job-detail/14391/'
                'global-technology-summer-analyst-cybersecurity-analyst')
    program = 'https://careers.bankofamerica.com/en-us/students/job-search?q=summer-analyst-2027'
    responses.get(bofa, status=301, headers={'Location': retitled})
    responses.get(retitled, status=200, body='<title>Cybersecurity Analyst</title>',
                  content_type='text/html')
    responses.get(program, status=200, body='<title>Students</title>', content_type='text/html')
    statuses = [check_links.fetch_status(bofa, soft_404=True)]
    responses.replace(responses.GET, bofa, status=301, headers={'Location': program})
    statuses.append(check_links.fetch_status(bofa, soft_404=True))
    check('a cohort year in the slug is not read as the req id',
          statuses, [200, check_links.SOFT_404])
    check('a four-digit year-shaped id still counts when it is the only one',
          check_links.lost_req_on_redirect('https://careers.acme.com/job/2024',
                                           'https://careers.acme.com/search'), True)
    # Idaho National Laboratory's req id is 2092; 1002 is the Oracle site id.
    inl = ('https://elhe.fa.us8.oraclecloud.com/hcmUI/CandidateExperience/en/'
           'sites/CX_1002/job/2092')
    requisitions = ('https://elhe.fa.us8.oraclecloud.com/hcmUI/CandidateExperience/en/'
                    'sites/CX_1002/requisitions')
    responses.get(inl, status=302, headers={'Location': requisitions})
    responses.get(requisitions, status=200, body='<title>Careers</title>',
                  content_type='text/html')
    # A Workday req id after '_R' is no slug year, and the zip code is no req.
    check('a year-shaped req id outside a slug is still the req id',
          (check_links.fetch_status(inl, soft_404=True),
           check_links.lost_req_on_redirect(
               'https://acme.wd5.myworkdayjobs.com/en-US/External/job/McLean-VA-22102/'
               'Cyber-Analyst_R2045',
               'https://acme.wd5.myworkdayjobs.com/en-US/External?q=McLean-VA-22102')),
          (check_links.SOFT_404, True))


# --- check_links: a hostile Community page cannot stall the check ------------
@responses.activate
def test_check_links_reads_a_capped_body_in_linear_time():
    """2 MB of unclosed <title tags ran past the 30-minute job timeout."""
    import time
    pages = {
        'https://evil.example/job/1': '<html><head>' + '<title' * 350_000,
        'https://evil.example/job/2': '<title>' + 'x' * 2_000_000,
        'https://evil.example/job/3': '<title x' * 300_000 + '>',
        'https://evil.example/job/4': '<title></title' * 150_000,
        # A title past the cap is never read, so the page is not judged.
        'https://evil.example/job/5': ' ' * (check_links.MAX_BODY_BYTES + 10)
                                      + '<title>404 Not Found</title>',
    }
    for url, body in pages.items():
        responses.get(url, status=200, body=body, content_type='text/html')
    started = time.monotonic()
    statuses = [check_links.fetch_status(url, soft_404=True) for url in pages]
    elapsed = time.monotonic() - started
    check('hostile pages read as live, not as soft 404s, except an empty title',
          statuses, [200, 200, 200, check_links.SOFT_404, 200])
    check(f'hostile pages are checked in well under a second each ({elapsed:.2f}s)',
          elapsed < 5, True)

    started = time.monotonic()
    for text in ('<title' * 45_000, '<title x' * 33_000, '<title>' + 'a' * 262_144):
        check_links.TITLE_RE.search(text)
    check('TITLE_RE stays linear on 256 KB of unclosed tags',
          time.monotonic() - started < 1, True)
    check('TITLE_RE still reads an ordinary title',
          check_links.TITLE_RE.search('<TITLE lang="en">SOC Analyst I</title >').group(1),
          'SOC Analyst I')

    responses.get('https://evil.example/big', status=200, body=b'a' * 3_000_000,
                  content_type='text/html')
    import requests
    resp = requests.get('https://evil.example/big', stream=True)
    check('read_body stops at MAX_BODY_BYTES',
          len(check_links.read_body(resp)), check_links.MAX_BODY_BYTES)


def test_check_links_body_read_has_a_deadline():
    # time.sleep is stubbed out in this file, so a fake clock stands in for
    # a server that brings one byte per second.
    clock = {'now': 0.0}

    class Clock:
        @staticmethod
        def monotonic():
            return clock['now']

    class Raw:
        def read1(self, amt, decode_content=True):
            clock['now'] += 1
            return b'<'

    class Resp:
        raw = Raw()

    saved = check_links.time
    check_links.time = Clock
    try:
        body = check_links.read_body(Resp(), seconds=20)
    finally:
        check_links.time = saved
    check('read_body gives up at its deadline on a drip-fed body', len(body), 20)


@responses.activate
def test_check_links_follows_redirects_through_the_guard():
    start = 'https://careers.acme.com/job/4412345'
    responses.get(start, status=302, headers={'Location': 'http://careers.acme.com:6379/'})
    other = 'https://careers.acme.com/job/4412346'
    responses.get(other, status=302, headers={'Location': 'file:///etc/passwd'})
    check('a redirect to another port or scheme is blocked before it is fetched',
          [check_links.fetch_status(u, soft_404=True) for u in (start, other)],
          [check_links.BLOCKED, check_links.BLOCKED])
    check('only the first hop of each was fetched', len(responses.calls), 2)
    loop = 'https://careers.acme.com/job/loop'
    responses.get(loop, status=302, headers={'Location': loop})
    check('a redirect loop is a failed request, not a dead link',
          check_links.fetch_status(loop), None)
    check('a link on another port is blocked without a request',
          (check_links.fetch_status('https://careers.acme.com:8443/job/1'),
           len(responses.calls)), (check_links.BLOCKED, 2 + check_links.MAX_REDIRECTS + 1))

    row = {'company': 'Acme', 'role': 'Analyst', 'source': 'Community', 'url': start}
    check('a blocked link starts a dead streak',
          check_links.record_result(row, check_links.BLOCKED, '2026-09-27'), False)
    check('a blocked link closes on its second day',
          check_links.record_result(row, check_links.BLOCKED, '2026-09-28'), True)


def test_check_links_redirect_to_a_private_address_is_never_fetched():
    """The real session: a public hop that redirects to cloud metadata."""
    import http.server
    import threading

    import common
    from validate_issue import public_session

    hosts = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers['Host'])
            self.send_response(302)
            self.send_header('Location', 'http://169.254.169.254/latest/meta-data/')
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    saved = common.ALLOWED_PORTS
    # The test server cannot listen on 80, and careers.acme.com stands in for
    # a public host, so both are let through for this one check.
    common.ALLOWED_PORTS = saved | {port}
    session = public_session(resolve=lambda host, p: (
        '127.0.0.1' if host == 'careers.acme.com' else common.public_address(host, p)))
    try:
        status = check_links.fetch_status(f'http://careers.acme.com:{port}/job/4412345',
                                          soft_404=True, session=session)
    finally:
        common.ALLOWED_PORTS = saved
        server.shutdown()
        server.server_close()
    check('a redirect to link-local metadata is blocked', status, check_links.BLOCKED)
    check('the first hop went to the pinned address with the real Host header',
          hosts, [f'careers.acme.com:{port}'])


def test_check_links_caps_each_link_in_wall_clock_time():
    """A header dripped a byte at a time held one fetch for 60 s and still read 200."""
    import signal
    import socket
    import threading
    import time

    import common
    from validate_issue import public_session

    page = b'<html><title>SOC Analyst I</title></html>'

    def answer(conn):
        with conn:
            request = conn.recv(65536)
            try:
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n')
                if b'/drip/' in request:
                    conn.sendall(b'X-Drip: ')
                    for _ in range(50):
                        # time.sleep is stubbed out for this file.
                        threading.Event().wait(0.1)
                        conn.sendall(b'a')
                    conn.sendall(b'\r\n')
                conn.sendall(b'Content-Length: %d\r\nConnection: close\r\n\r\n'
                             % len(page) + page)
            except OSError:
                pass

    def serve(sock):
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            threading.Thread(target=answer, args=(conn,), daemon=True).start()

    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    sock.listen(4)
    threading.Thread(target=serve, args=(sock,), daemon=True).start()
    port = sock.getsockname()[1]
    saved = common.ALLOWED_PORTS
    common.ALLOWED_PORTS = saved | {port}
    session = public_session(resolve=lambda host, p: '127.0.0.1')
    handler = signal.getsignal(signal.SIGALRM)
    try:
        started = time.monotonic()
        dripped = check_links.fetch_status_within(
            f'http://careers.acme.com:{port}/drip/job/4412345', soft_404=True,
            session=session, seconds=1)
        elapsed = time.monotonic() - started
        prompt = check_links.fetch_status_within(
            f'http://careers.acme.com:{port}/job/4412345', soft_404=True,
            session=session, seconds=1)
    finally:
        common.ALLOWED_PORTS = saved
        sock.close()
    check('a link over its time budget reads as over budget, not a 200',
          (dripped, elapsed < 2.5), (check_links.OVER_BUDGET, True))
    check('a prompt link inside the budget reads as usual', prompt, 200)
    check('the budget disarms its timer and restores the old handler',
          (signal.getitimer(signal.ITIMER_REAL), signal.getsignal(signal.SIGALRM)),
          ((0.0, 0.0), handler))

    calls = []
    row = {'company': 'Acme', 'role': 'SOC Analyst I', 'source': 'Community',
           'url': 'https://careers.acme.com/job/4412345', 'date_added': '2026-09-20'}
    saved = check_links.LISTINGS_FILE, check_links.fetch_status_within
    with tempfile.TemporaryDirectory() as tmp:
        check_links.LISTINGS_FILE = Path(tmp) / 'listings.json'
        check_links.LISTINGS_FILE.write_text(json.dumps([row]))
        check_links.fetch_status_within = lambda url, soft_404: calls.append(url) or 200
        try:
            check_links.main()
        finally:
            check_links.LISTINGS_FILE, check_links.fetch_status_within = saved
    check('the daily check fetches through the budget', calls, [row['url']])

    # A dead page answering 404 only after the budget reset its streak each
    # day and never closed.
    slow = dict(row, dead_since='2026-09-27')
    check('a link over its budget neither resets nor advances the streak',
          (check_links.record_result(slow, check_links.OVER_BUDGET, '2026-09-28'),
           slow.get('dead_since')), (False, '2026-09-27'))
    check('the held streak closes on the next dead answer',
          check_links.record_result(slow, 404, '2026-09-29'), True)


def test_check_links_skip_matches_the_parsed_host():
    urls = ['https://careers.ibm.com/job/1', 'https://www.usajobs.gov/job/1',
            'https://usajobs.gov/job/1', 'https://evil.example/careers.ibm.com/job/1',
            'https://careers.ibm.com.evil.example/job/1', 'https://notusajobs.gov/job/1',
            'https://evil.example/?next=lockheedmartinjobs.com']
    check('should_skip matches a bot-blocked host or its subdomain only',
          [check_links.should_skip(u) for u in urls],
          [True, True, True, False, False, False, False])


def test_check_links_ages_out_old_community_rows():
    old = {'company': 'Acme', 'role': 'SOC Intern', 'source': 'Community',
           'url': 'https://x/1', 'date_added': '2026-05-01'}
    young = dict(old, date_added='2026-08-01')
    scraped = dict(old, source='Greenhouse')
    check('only a Community row past the age limit ages out',
          [check_links.is_aged_out(e, '2026-09-30') for e in (old, young, scraped)],
          [True, False, False])


# --- a board that leaves the config leaves the baseline -----------------------
def test_board_health_forgets_a_removed_board():
    """USAJOBS left the scrape with a 26-run zero streak in the baseline."""
    baseline = {'USAJOBS (data.usajobs.gov)': {'count': 0, 'zero_runs': 26,
                                               'last_nonzero': None},
                'Acme (greenhouse/acme)': {'count': 4, 'zero_runs': 0,
                                           'last_nonzero': '2026-09-27'}}
    stats = [{'label': 'Acme (greenhouse/acme)', 'status': 'ok', 'count': 5}]
    history, regressed, dead = sj.board_health(stats, baseline, '2026-09-28')
    check('a removed board drops out of the rolled baseline', sorted(history),
          ['Acme (greenhouse/acme)'])
    check('a removed board is neither regressed nor dead', (regressed, dead), ([], []))
    check('a removed board is not silent', sj.long_silent_boards(stats, baseline), set())
    check('the scrape no longer builds a USAJOBS task',
          [t.label for t in sj.build_tasks({}, board='usajobs')], [])


def test_compare_runs_reports_retirements():
    board = 'Checking Acme (greenhouse/acme)... ok (12 postings, 1.0s)\n'
    before = compare_runs.parse_log(board + '  RETIRED [vanished] Acme — Old Req\n')
    after = compare_runs.parse_log(board + '  RETIRED [vanished] Acme — Old Req\n'
                                   '  RETIRED [orphaned] Todyl — Site Reliability Engineer II\n')
    check('compare_runs lists a retirement only one run made',
          compare_runs.diff(before, after),
          ['Existing rows retired only after (1):',
           '  - Todyl — Site Reliability Engineer II [orphaned]', ''])


def test_compare_runs_counts_repeats_and_reads_every_event():
    # 57 stored rows share a company and role with another row, and keyed on
    # the title one DROP of two same-title rows vanished; REVIVED, RENAMED,
    # SKIPPED and the count lines were never read. Both pairs exited 0.
    board = 'Checking Acme (workday/acme)... ok (120 postings, 3.1s)\n'
    drop = '  DROP [not-cyber] Acme — Security Officer I\n'
    retire = '  RETIRED [vanished] Acme — SOC Analyst I\n'
    before = compare_runs.parse_log(board + drop * 2 + retire
                                    + '  RECLASSIFY [newgrad -> earlycareer] Acme — Analyst\n')
    after = compare_runs.parse_log(board + drop + retire * 2
                                   + '  DROP [no-level] Acme — Analyst\n'
                                   '  REVIVED Acme — Cyber Intern\n'
                                   '  RENAMED [company] Acme Corp -> Acme — SOC Analyst I\n')
    check('compare_runs counts repeats and lists revives, renames and changed events',
          compare_runs.diff(before, after),
          ['Existing rows dropped only after (1):', '  - Acme — Analyst [no-level]', '',
           'Existing rows dropped only before (1):',
           '  - Acme — Security Officer I [not-cyber]', '',
           'Existing rows retired only after (1):', '  - Acme — SOC Analyst I [vanished]', '',
           'Existing rows reclassified only before (1):',
           '  - Acme — Analyst: newgrad -> earlycareer', '',
           'Closed rows revived only after (1):', '  - Acme — Cyber Intern', '',
           'Existing rows whose company was renamed only after (1):',
           '  - Acme Corp -> Acme — SOC Analyst I', ''])
    reason = '  DROP [{}] Acme — Security Engineer\n'
    check('compare_runs lists a drop whose reason changed on both sides',
          compare_runs.diff(compare_runs.parse_log(board + reason.format('over-experienced')),
                            compare_runs.parse_log(board + reason.format('no-level'))),
          ['Existing rows dropped only after (1):', '  - Acme — Security Engineer [no-level]', '',
           'Existing rows dropped only before (1):',
           '  - Acme — Security Engineer [over-experienced]', ''])
    # listings.json holds two CrowdStrike "Analyst I, Falcon Complete (Remote)"
    # rows at one location, so a (title, old location) key repeats too.
    repair = "  REPAIRED [location] Acme — SOC Analyst I: 'US' -> '{}'\n"
    check('compare_runs counts repairs of same-title rows at one stored location',
          compare_runs.diff(
              compare_runs.parse_log(board + repair.format('Austin, TX')
                                     + repair.format('Reston, VA')),
              compare_runs.parse_log(board + repair.format('Reston, VA'))),
          ['Existing rows whose location was repaired only before (1):',
           "  - Acme — SOC Analyst I: 'US' -> 'Austin, TX'", ''])
    deferred = '  DEFERRED [detail] Acme — Cyber Analyst I\n'
    check('compare_runs lists a posting only one run deferred on a failed detail fetch',
          compare_runs.diff(compare_runs.parse_log(board + deferred),
                            compare_runs.parse_log(board)),
          ['Postings deferred on a failed detail fetch only before (1):',
           '  - Acme — Cyber Analyst I [detail]', ''])
    summary = ('\nAdded 1 new listing(s), revived {}, reclassified 0, purged 0, '
               'repaired 0 location(s) + folded 0 duplicate(s), retired 0 vanished '
               '(0 more missing) + 0 orphaned, dropped 0 (none), '
               'refreshed 0 category or clearance field(s)\n')
    before = compare_runs.parse_log(board + summary.format(0))
    after = compare_runs.parse_log(
        board + 'Renormalized 57 location(s)\n'
        'Stripped control characters from 3 row(s)\n'
        "  SKIPPED [stored-form] Palo Alto Networks — Solutions Consultant 2 @ 'Narnia'\n"
        + summary.format(1))
    report = compare_runs.diff(before, after)
    check('compare_runs lists a posting only one run skipped at insert',
          report[:2], ['Postings skipped at insert only after (1):',
                       "  - Palo Alto Networks — Solutions Consultant 2 @ 'Narnia' [stored-form]"])
    check('compare_runs lists a changed renormalized count',
          report[3:6], ['Locations renormalized:', '  - before: 0', '  - after:  57'])
    check('compare_runs lists a changed control-character count',
          report[7:10], ['Rows stripped of control characters:', '  - before: 0',
                         '  - after:  3'])
    check('compare_runs lists a changed closing summary',
          [line[:34] for line in report[11:14]],
          ['Closing summary:', '  - before: Added 1 new listing(s)',
           '  - after:  Added 1 new listing(s)'])
    check('compare_runs still reports identical runs as equivalent',
          compare_runs.diff(after, after), [])


@responses.activate
def test_compare_runs_reads_the_lines_main_prints():
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': [
        {'id': 1, 'title': 'SOC Analyst I', 'location': {'name': 'Austin, TX'},
         'absolute_url': GH_JOBS.format('acme', 1), 'content': 'Entry level.'},
        {'id': 2, 'title': 'Cyber Security Intern', 'location': {'name': 'Austin, TX'},
         'absolute_url': GH_JOBS.format('acme', 2), 'content': 'Summer 2027 internship'}]})
    rows = [_stored('Acme', 'SOC Analyst I', 1),
            _stored('Acme Corp', 'Cyber Security Intern', 2, url='', closed=True,
                    closed_date='2026-10-01'),
            _stored('Acme Corp', 'Cyber Analyst I\x07', 3, url='', closed=True,
                    closed_date='2026-10-01', location='Austin, Texas')]
    out, _ = _run_main('greenhouse:\n  - name: Acme Corp\n    slug: acme\n', rows,
                       ['--dry-run', '--board', 'greenhouse'])
    run = compare_runs.parse_log(out)
    check('compare_runs reads the REVIVED, RENAMED, Renormalized and Stripped lines '
          'main prints',
          (dict(run.revived), dict(run.renamed), run.renormalized, run.stripped),
          ({'Acme Corp — Cyber Security Intern': 1},
           {'Acme -> Acme Corp — SOC Analyst I': 1}, 1, 1))
    check('compare_runs reads the closing summary main prints',
          (run.summary or '').startswith('Added 0 new listing(s), revived 1,'), True)


# --- Oracle: one host can carry two sites, one site name two hosts ------------
def test_oracle_ids_and_labels_carry_host_and_site():
    config = {'oracle': [
        {'name': 'Idaho National Laboratory', 'host': 'inl.fa.us2.oraclecloud.com',
         'site': 'CX_1001'},
        {'name': 'Idaho National Laboratory', 'host': 'inl.fa.us2.oraclecloud.com',
         'site': 'CX_1002'}]}
    check('two sites on one host get two labels, so two baseline keys',
          [t.label for t in sj.build_tasks(config, board='oracle')],
          ['Idaho National Laboratory (oracle/inl.fa.us2.oraclecloud.com/CX_1001)',
           'Idaho National Laboratory (oracle/inl.fa.us2.oraclecloud.com/CX_1002)'])
    check('an oracle label maps back to its pre-site key',
          sj._legacy_label('SAIC (oracle/eihu.fa.us8.oraclecloud.com/CX)'),
          'SAIC (oracle/eihu.fa.us8.oraclecloud.com)')
    check('other labels have no legacy key',
          [sj._legacy_label(x) for x in ('SAIC (oracle/eihu.fa.us8.oraclecloud.com)',
                                         'Acme (greenhouse/acme)', 'Amazon (amazon.jobs)')],
          [None, None, None])


def test_second_workday_board_gets_its_own_history():
    """GDIT posts its Summer 2027 cyber intern only on GDIT_EarlyTalent, so one
    tenant carries two boards, and both shared the label 'GDIT (workday/gdit)'."""
    config = {'workday': [
        {'name': 'GDIT', 'tenant': 'gdit', 'instance': 'wd5', 'board': 'External_Career_Site'},
        {'name': 'Intel', 'tenant': 'intel', 'instance': 'wd1', 'board': 'External'},
        {'name': 'GDIT', 'tenant': 'gdit', 'instance': 'wd5', 'board': 'GDIT_EarlyTalent'}]}
    labels = [t.label for t in sj.build_tasks(config, board='workday')]
    check('the first board on a tenant keeps its label, a later one adds its board',
          labels, ['GDIT (workday/gdit)', 'Intel (workday/intel)',
                   'GDIT (workday/gdit/GDIT_EarlyTalent)'])
    check('a second workday board has no legacy key to inherit the first one\'s history',
          sj._legacy_label(labels[2]), None)
    baseline = {'GDIT (workday/gdit)': {'count': 300, 'zero_runs': 0,
                                        'last_nonzero': '2026-09-29'}}
    history, regressed, _ = sj.board_health(
        [{'label': labels[0], 'status': 'ok', 'count': 310},
         {'label': labels[2], 'status': 'zero', 'count': 0}], baseline, '2026-09-30')
    check('the new board starts its own streak and the old one keeps its count',
          (regressed, history[labels[0]]['count'], history[labels[2]]['zero_runs']),
          ([], 310, 1))
    quiet = {label: {'count': 0, 'zero_runs': sj.SILENT_BOARD_RUNS,
                     'empty_runs': sj.SILENT_BOARD_RUNS} for label in labels}
    stats = [{'label': labels[0], 'status': 'ok', 'count': 310},
             {'label': labels[2], 'status': 'zero', 'count': 0}]
    check('a silent student board does not make its company silent',
          sj.long_silent_boards(stats, quiet), set())
    check('a failed student board marks its company failed',
          sj.failed_board_companies([{'label': labels[2], 'status': 'FAILED', 'count': 0}]),
          {'GDIT'})


@responses.activate
def test_oracle_ids_differ_across_hosts_on_one_site():
    for host in ('amex.fa.us2.oraclecloud.com', 'honeywell.fa.us2.oraclecloud.com'):
        responses.get(f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions',
                      json={'items': [{'TotalJobsCount': 1, 'requisitionList': [
                          {'Id': '77', 'Title': 'Accountant', 'PrimaryLocation': 'Austin, TX'}]}]})
    amex = sj.scrape_oracle('Amex', 'amex.fa.us2.oraclecloud.com', 'CX_1')[0]
    honeywell = sj.scrape_oracle('Honeywell', 'honeywell.fa.us2.oraclecloud.com', 'CX_1')[0]
    check('the same req number on site CX_1 of two hosts gets two ids',
          (amex['id'], honeywell['id']),
          ('oracle_amex.fa.us2.oraclecloud.com_CX_1_77',
           'oracle_honeywell.fa.us2.oraclecloud.com_CX_1_77'))


def test_board_health_carries_an_oracle_board_across_the_label_change():
    old = 'SAIC (oracle/eihu.fa.us8.oraclecloud.com)'
    new = 'SAIC (oracle/eihu.fa.us8.oraclecloud.com/CX)'
    baseline = {old: {'count': 40, 'zero_runs': 0, 'last_nonzero': '2026-09-27'},
                'JPMorgan Chase (oracle/jpmc.fa.oraclecloud.com)': {
                    'count': 0, 'zero_runs': sj.SILENT_BOARD_RUNS, 'last_nonzero': None}}
    healthy = [{'label': new, 'status': 'ok', 'count': 41}]
    history, regressed, dead = sj.board_health(healthy, baseline, '2026-09-28')
    check('a renamed healthy board raises nothing and is stored under its new label',
          (regressed, dead, sorted(history)), ([], [], [new]))
    history, regressed, _ = sj.board_health(
        [{'label': new, 'status': 'zero', 'count': 0}], baseline, '2026-09-28')
    check('a renamed board that empties still reports a real regression',
          (regressed, history[new]['last_nonzero']), ([(new, 40)], '2026-09-27'))
    stats = [{'label': 'JPMorgan Chase (oracle/jpmc.fa.oraclecloud.com/CX_1001)',
              'status': 'zero', 'count': 0}]
    check('a silent streak survives the rename',
          sj.long_silent_boards(stats, baseline), {('JPMorgan Chase', 'oracle')})
    check('the streak carries into the new key',
          sj.board_health(stats, baseline, '2026-09-28')[0][stats[0]['label']]['zero_runs'],
          sj.SILENT_BOARD_RUNS + 1)


@responses.activate
def test_main_does_not_re_announce_an_oracle_req_under_its_new_id():
    host = 'eihu.fa.us8.oraclecloud.com'
    url = f'https://{host}/hcmUI/CandidateExperience/en/sites/CX/job/5'
    responses.get(f'https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions',
                  json={'items': [{'TotalJobsCount': 2, 'requisitionList': [
                      {'Id': '5', 'Title': 'Cybersecurity Analyst Intern',
                       'PrimaryLocation': 'Reston, VA'},
                      {'Id': '6', 'Title': 'Security Operations Center Intern',
                       'PrimaryLocation': 'Reston, VA'}]}]})
    responses.get(f'https://{host}/hcmRestApi/resources/latest/'
                  'recruitingCEJobRequisitionDetails', json={'items': []})
    saved = (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, os.getcwd())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'companies.yml').write_text(
            f'oracle:\n  - name: SAIC\n    host: {host}\n    site: CX\n')
        # Req 5 was judged under its pre-host id and its row is on the board.
        # A new id alone must not announce it a second time: the row's URL
        # already holds it, with no carry-over of the old seen stamp needed.
        # That carry-over let a new Honeywell req on site CX_1 inherit an Amex
        # stamp for the same number.
        (tmp / 'listings.json').write_text(json.dumps([{
            'company': 'SAIC', 'role': 'Cybersecurity Analyst Intern', 'location': 'Reston, VA',
            'type': 'intern', 'category': 'Security Engineering', 'clearance': False,
            'url': url, 'source': 'Oracle', 'date_added': '2026-09-27'}]))
        (tmp / 'seen_jobs.json').write_text(json.dumps({'oracle_CX_5': '2026-09-27'}))
        events_file = tmp / 'run_events.json'
        os.environ['RUN_EVENTS_FILE'] = str(events_file)
        try:
            os.chdir(tmp)
            sj.LISTINGS_FILE = tmp / 'listings.json'
            sj.SEEN_JOBS_FILE = tmp / 'seen_jobs.json'
            sj.BOARD_BASELINE_FILE = tmp / 'board_baseline.json'
            sj.rebuild_readme.main = lambda: None
            sys.argv = ['scrape_jobs.py', '--board', 'oracle']
            sj.main()
            events = json.loads(events_file.read_text())
            seen = json.loads((tmp / 'seen_jobs.json').read_text())
            rows = json.loads((tmp / 'listings.json').read_text())
        finally:
            del os.environ['RUN_EVENTS_FILE']
            (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, cwd) = saved
            os.chdir(cwd)
    check('a req on the board under its old id is not announced again',
          ([r['role'] for r in events['added']], [r['url'] for r in rows]),
          (['Security Operations Center Intern'], [url, url.replace('/job/5', '/job/6')]))
    check('seen_jobs.json carries the req under its new id',
          f'oracle_{host}_CX_5' in seen, True)


# --- persistence passes: probes, matching, re-adds and renames -----------------
@responses.activate
def test_workday_posting_survives_a_non_dict_body():
    api = 'https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Ext/job/Austin-TX/'
    public = 'https://acme.wd1.myworkdayjobs.com/Ext/job/Austin-TX/'
    responses.add(responses.GET, api + 'Null_R1', body='null',
                  content_type='application/json')
    responses.add(responses.GET, api + 'List_R2', status=403, json=[])
    responses.add(responses.GET, api + 'Live_R3', json={'jobPostingInfo': {
        'canApply': True, 'title': 'Security Specialist II', 'location': 'Cambridge, MA'}})
    check('a JSON null body says nothing', sj.workday_posting(public + 'Null_R1'),
          (None, None))
    check('a JSON list body says nothing', sj.workday_posting_state(public + 'List_R2'), None)
    state, info = sj.workday_posting(public + 'Live_R3')
    check('a live answer carries the posting info',
          (state, info.get('title')), ('live', 'Security Specialist II'))


def test_workday_fingerprint_survives_a_location_move():
    root = 'https://acme.wd1.myworkdayjobs.com/Ext'
    cases = [
        ('/job/Chantilly-VA/Cyber-Analyst-I_R123', 'R123'),
        ('/job/Reston-VA/Cyber-Analyst-I-Updated_R123', 'R123'),
        ('/job/Remote/Software-Engineer-2_JR102090', 'JR102090'),
        ('/job/Remote/Intern---Threat-Intelligence_JR-013988-1', 'JR-013988-1'),
        ('/job/Austin-TX/Security-Analyst_R-00123', 'R-00123'),
        # Arctic Wolf ids carry their own underscore.
        ('/job/Waterloo-ON-CAN/Professional-Services-Engineer-1_R26_1068', 'R26_1068'),
        ('/job/Cyber-Analyst_R77', 'R77'),
        # No '_<id>' suffix: the whole path is all there is to go on.
        ('/job/Austin-TX/Cyber-Analyst', '/job/Austin-TX/Cyber-Analyst'),
    ]
    for path, want in cases:
        check(f'workday fingerprint {path}', sj.job_fingerprint('Acme', 'Workday', root + path),
              ('Acme', 'Workday', want))
    moved = [_listing('Acme', 'Cyber Analyst I', root + '/job/Chantilly-VA/Cyber-Analyst-I_R123',
                      source='Workday', missing_since='2026-09-01')]
    raw = [{'company': 'Acme', 'board': 'Workday',
            'url': root + '/job/Reston-VA/Cyber-Analyst-I_R123'}]
    check('a req whose location slug moved is not vanished',
          (sj.retire_vanished_listings(moved, raw, '2026-09-10'),
           moved[0].get('missing_since')), ([], None))
    seen = {}
    added, _ = sj.insert_new_listings(
        moved, [dict(raw[0], id='wd-moved', title='Cyber Analyst I', location='Reston, VA')],
        seen, {}, '2026-09-10')
    check('...and is not inserted again under its new location', added, [])


def test_insert_sees_a_community_row_for_the_same_workday_req():
    """A revived Leidos 'Junior Cyber Analyst' row is Community, so it had no fingerprint,
    and the scraped req under a moved location slug went on the board beside it."""
    root = 'https://leidos.wd5.myworkdayjobs.com'
    community = _listing('Leidos', 'Junior Cyber Analyst',
                         root + '/en-US/External/job/Fort-Meade-MD/Junior-Cyber-Analyst_R-00183704',
                         source='Community', location='Fort Meade, MD')
    job = {'id': 'wd-leidos', 'company': 'Leidos', 'board': 'Workday',
           'title': 'Junior Cyber Analyst', 'location': 'Annapolis Junction, MD',
           'url': root + '/External/job/Annapolis-Junction-MD/Junior-Cyber-Analyst_R-00183704'}
    # At its own site, so the dedup key does not hold it instead.
    other = dict(job, id='wd-other', location='Chantilly, VA',
                 url=job['url'].replace('R-00183704', 'R-00183705'))
    # Workday req ids count only within one tenant.
    elsewhere = dict(job, id='wd-elsewhere', company='SAIC',
                     url=job['url'].replace('leidos.', 'saic.'))
    listings = [community]
    added, _ = sj.insert_new_listings(listings, [job, other, elsewhere], {}, {}, '2026-10-29')
    check('the same req is held by the Community row; another req or tenant is not',
          [(r['company'], r['url'].rsplit('_', 1)[-1]) for r in added],
          [('Leidos', 'R-00183705'), ('SAIC', 'R-00183704')])
    check('the Community row stays Community, so the vanished pass leaves it alone',
          (community['source'], sj.retire_vanished_listings(listings, [job], '2026-10-29')),
          ('Community', []))


def test_insert_sees_a_simplify_row_for_the_req_a_front_end_mirrors():
    """NVIDIA's Eightfold site lists its Workday req JR2031797 under its own URL and
    title, and went on the board beside the open Simplify row linking to Workday."""
    simplify = _listing(
        'NVIDIA', 'PhD Research Intern - Agentic Cybersecurity',
        'https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA-Santa-Clara/'
        'PhD-Research-Intern--Agentic-Cybersecurity---Summer-2027_JR2031797',
        source='Simplify', location='Santa Clara, CA')
    job = {'id': 'eightfold_nvidia_893399358704', 'company': 'NVIDIA', 'board': 'Eightfold',
           'title': 'PhD Research Intern, Agentic Cybersecurity - Summer 2027',
           'location': 'Santa Clara, CA, US', 'ats_req': 'JR2031797',
           'url': 'https://nvidia.eightfold.ai/careers/job/893399358704'}
    other = dict(job, id='eightfold_nvidia_1', ats_req='JR2031798',
                 url='https://nvidia.eightfold.ai/careers/job/1')
    # Req ids count only within one employer.
    elsewhere = dict(job, id='eightfold_acme_2', company='Acme',
                     url='https://acme.eightfold.ai/careers/job/2')
    added, _ = sj.insert_new_listings([simplify], [job, other, elsewhere], {}, {}, '2026-12-19')
    check('the mirrored req is held by the Simplify row; another req or employer is not',
          [(r['company'], r['url']) for r in added],
          [('NVIDIA', other['url']), ('Acme', elsewhere['url'])])
    # The orphan retire closes a moved employer's Workday rows before the insert.
    closed = dict(simplify, source='Workday', closed=True, closed_date='2026-12-19')
    added, _ = sj.insert_new_listings([closed], [job], {}, {}, '2026-12-19')
    check('a closed row does not hold the req', [r['url'] for r in added], [job['url']])


def test_insert_keeps_only_rows_check_outputs_accepts():
    """Palo Alto Networks' Cleveland row failed check_outputs.py two runs running."""
    job = {'company': 'Palo Alto Networks', 'board': 'Workday', 'id': 'wd-cle',
           'title': 'Solutions Consultant 2 - Strategic Accounts',
           'location': 'Cleveland, United States of America',
           'url': 'https://jobs.paloaltonetworks.com/job/Cleveland/SC-2_R1'}
    added, _ = sj.insert_new_listings([], [job], {}, {'wd-cle': True}, '2026-10-07')
    check('a US city with no state lands with a US marker',
          [r['location'] for r in added], ['Cleveland (US)'])
    original = sj.normalize_location
    try:
        sj.normalize_location = lambda location: 'Narnia'
        added, _ = sj.insert_new_listings([], [dict(job, id='wd-x')], {}, {'wd-x': True},
                                          '2026-10-07')
    finally:
        sj.normalize_location = original
    check('a row whose stored location is not US is skipped, not written', added, [])


RTX = 'https://globalhr.wd5.myworkdayjobs.com/REC_RTX_Ext_Gateway/job/'


def _wd_row(role, req, kind='earlycareer', location='Cambridge, MA', **extra):
    row = {'company': 'RTX', 'role': role, 'location': location, 'type': kind,
           'category': 'Security Engineering', 'clearance': False,
           'url': f'{RTX}US-MA-CAMBRIDGE/{role.replace(" ", "-")}_{req}', 'source': 'Workday'}
    row.update(extra)
    return row


def _wd_live(title, req, description='', location='Cambridge, MA', **extra):
    job = {'id': f'workday_globalhr_{req}', 'company': 'RTX', 'title': title,
           'location': location, 'url': f'{RTX}US-MA-CAMBRIDGE/{title.replace(" ", "-")}_{req}',
           'board': 'Workday', 'description': description}
    job.update(extra)
    return job


def test_reevaluate_keeps_a_row_behind_a_multi_location_placeholder():
    """A failed Workday detail fetch leaves the list view's '2 Locations'."""
    listings = [_wd_row('Cyber Analyst I', 'R1'), _wd_row('SOC Analyst I', 'R2')]
    raw = [_wd_live('Cyber Analyst I', 'R1', 'Entry level.', location='2 Locations'),
           _wd_live('SOC Analyst I', 'R2', 'Entry level.', location='Austin, TX, More...')]
    kept, dropped, _ = _reevaluate(listings, raw)
    check('a multi-location placeholder drops nothing', (dropped, len(kept)), ([], 2))
    # ...unless the live title places the role abroad, which no placeholder hides.
    abroad = ('Cyber Security Systems Engineer Associate**This position is located at '
              'Ramstein AFB, Germany**')
    listings = [_wd_row('Cyber Security Systems Engineer Associate', 'R3'),
                _wd_row('Cyber Security Systems Engineer Associate', 'R4')]
    raw = [_wd_live(abroad, 'R3', 'Entry level.', location='2 Locations'),
           _wd_live(abroad, 'R4', 'Entry level.', location='')]
    _, dropped, _ = _reevaluate(listings, raw)
    check('a live title abroad drops the row behind a placeholder or a blank',
          [reason for _, _, reason in dropped], ['non-us-location'] * 2)


def test_reevaluate_does_not_judge_a_fingerprinted_row_by_a_sibling():
    """The capped RTX sweep missed R100 but reached sibling R200 (5+ years)."""
    listings = [_wd_row('Systems Security Engineer I', 'R100')]
    raw = [_wd_live('Systems Security Engineer I', 'R200',
                    'Requires 5+ years of experience.', partial_sweep=True)]
    kept, dropped, refreshed = _reevaluate(listings, raw)
    check('a fingerprinted row missing from the feed is not judged by its sibling',
          (dropped, refreshed, len(kept)), ([], [], 1))


def _probe_from(answers, asked):
    def probe(url):
        asked.append(url)
        return answers.get(url, (None, None))
    return probe


def test_reevaluate_rejudges_a_row_past_the_workday_cap():
    """RTX 'Security Specialist II' sat open with NISPOM duties in its description.

    The title rules now reject that title outright, so a title they still
    accept stands in for it here.
    """
    facility = _wd_row('Security Analyst II', '01877097')
    silent = _wd_row('Security Engineer', 'R3')
    intern = _wd_row('Security Engineer', 'R4', kind='intern')
    matched = _wd_row('Cyber Analyst I', 'R5')
    listings = [facility, silent, intern, matched]
    answers = {
        facility['url']: ('live', {
            'title': 'Security Analyst II', 'location': 'US-MA-CAMBRIDGE-BBN04',
            'additionalLocations': [],
            'jobDescription': '<p>Administer the NISPOM program and classified document '
                              'control for the site.</p>'}),
        # An empty body is not evidence against a flat title.
        silent['url']: ('live', {'title': 'Security Engineer', 'location': 'Cambridge, MA',
                                 'jobDescription': ''}),
        # The experience gate exempts interns here as it does at insert.
        intern['url']: ('live', {'title': 'Security Engineer', 'location': 'Cambridge, MA',
                                 'jobDescription': 'Requires 6+ years of experience.'}),
    }
    raw = [_wd_live('Cyber Analyst I', 'R5', 'Entry level.', partial_sweep=True)]
    asked = []
    kept, dropped, refreshed = _reevaluate(listings, raw)
    check('without a probe nothing past the cap is judged', dropped, [])
    kept, dropped, refreshed = sj.reevaluate_stored_listings(
        listings, raw, {}, probe=_probe_from(answers, asked))
    check('the probed posting drops a facility-security row',
          [(e['role'], reason) for e, reason in dropped],
          [('Security Analyst II', 'facility-security')])
    check('an empty probed body and an intern row are kept',
          [(e['role'], e['type']) for e in kept],
          [('Security Engineer', 'earlycareer'), ('Security Engineer', 'intern'),
           ('Cyber Analyst I', 'earlycareer')])
    check('only the unmatched rows are probed', sorted(asked),
          sorted([facility['url'], silent['url'], intern['url']]))

    asked.clear()
    complete = [dict(raw[0], partial_sweep=False)]
    sj.reevaluate_stored_listings(listings, complete, {}, probe=_probe_from(answers, asked))
    check('a complete sweep probes nothing', asked, [])
    sj.reevaluate_stored_listings(listings, complete, {}, probe=_probe_from(answers, asked),
                                  failed_companies={'RTX'})
    check('a company with a failed board is probed like a partial sweep', len(asked), 3)


@responses.activate
def test_main_probes_each_missed_workday_row_once():
    base = 'https://t.wd5.myworkdayjobs.com'
    facility = f'{base}/B/job/US-MA-CAMBRIDGE/Security-Analyst-II_01877097'
    analyst = f'{base}/B/job/US-MA-CAMBRIDGE/Cyber-Analyst-I_JR555'
    responses.add_callback(responses.POST, WD_API, callback=_workday_pages({
        'cyber': [_wd_page(100, 0, 20)]}))
    responses.get(facility.replace(f'{base}/B', f'{base}/wday/cxs/t/B'), json={
        'jobPostingInfo': {'canApply': True, 'title': 'Security Analyst II',
                           'location': 'Cambridge, MA',
                           'jobDescription': 'Maintain NISPOM compliance.'}})
    responses.get(analyst.replace(f'{base}/B', f'{base}/wday/cxs/t/B'), json={
        'jobPostingInfo': {'canApply': True, 'title': 'Cyber Analyst I',
                           'location': 'Cambridge, MA', 'jobDescription': 'Entry level.'}})
    rows = [dict(_wd_row('Security Analyst II', '01877097'), company='X', url=facility),
            dict(_wd_row('Cyber Analyst I', 'JR555'), company='X', url=analyst)]
    original = sj.WORKDAY_MAX_PAGES
    try:
        sj.WORKDAY_MAX_PAGES = 1
        out, after = _run_main(
            'workday:\n  - name: X\n    tenant: t\n    instance: wd5\n    board: B\n',
            rows, ['--dry-run', '--board', 'workday'])
    finally:
        sj.WORKDAY_MAX_PAGES = original
    detail = [c.request.url for c in responses.calls if '/wday/cxs/t/B/job/' in c.request.url]
    check('each missed row costs one detail request across both passes',
          sorted(detail), sorted([facility.replace(f'{base}/B', f'{base}/wday/cxs/t/B'),
                                  analyst.replace(f'{base}/B', f'{base}/wday/cxs/t/B')]))
    check('the re-judged row logs a DROP line compare_runs reads',
          compare_runs.parse_log(out).dropped,
          {('X — Security Analyst II', 'facility-security'): 1})
    check('a dry run writes nothing', after, rows)


@responses.activate
def test_main_never_judges_a_row_by_its_simplify_copy():
    url = 'https://boards.greenhouse.io/acme/jobs/1'
    interns, new_grad = (feed for feed, _ in sj.SIMPLIFY_FEEDS)
    responses.get(interns, json=[_simplify_row('a1', 'Acme Inc', 'Barista', url)])
    responses.get(new_grad, json=[_simplify_row('b1', 'Beta', 'Barista',
                                                'https://x.example/1')])
    rows = [_listing('Acme', 'Security Analyst I', url, date_added='2026-09-01')]
    out, after = _run_main('greenhouse:\n  - name: Acme\n    slug: acme\n', rows,
                           ['--dry-run', '--board', 'simplify'])
    check('a simplify posting that shares a URL with a greenhouse row does not re-judge it',
          compare_runs.parse_log(out).dropped, {})



@responses.activate
def test_main_judges_a_simplify_row_under_its_renamed_owners_flag():
    interns, new_grad = (feed for feed, _ in sj.SIMPLIFY_FEEDS)
    responses.get(interns, json=[_simplify_row('a1', 'Beta', 'Barista', 'https://x.example/1')])
    responses.get(new_grad, json=[_simplify_row('b1', 'Beta', 'Barista', 'https://x.example/2')])
    rows = [
        _listing('Entrust', 'Firmware Engineer Co-op',
                 'https://entrust.wd1.myworkdayjobs.com/EntrustCareers/job/US/Firmware_R1',
                 source='Simplify', type='intern'),
        _listing('TikTok', 'Machine Learning Engineer Intern - Trust and Safety',
                 'https://lifeattiktok.com/search/1', source='Simplify', type='intern'),
        _listing('Entrust', 'Software Developer 1', '', source='Simplify', closed=True),
        # companies.yml wins over the owner's flag: Acme's Greenhouse entry marks it.
        _listing('Acme', 'Software Engineer Intern',
                 'https://acme.wd1.myworkdayjobs.com/AcmeCareers/job/US/Intern_R2',
                 source='Simplify', type='intern'),
    ]
    companies = ('workday:\n  - name: Entrust Corporation\n    tenant: entrust\n'
                 '    instance: wd1\n    board: EntrustCareers\n    security_company: true\n'
                 '  - name: Acme\n    tenant: acme\n    instance: wd1\n    board: AcmeCareers\n'
                 'greenhouse:\n  - name: Acme\n    slug: acme\n    security_company: true\n')
    out, _ = _run_main(companies, rows, ['--dry-run', '--board', 'simplify'])
    check('the re-check keeps a simplify row its renamed board owner admitted',
          dict(compare_runs.parse_log(out).dropped),
          {('TikTok — Machine Learning Engineer Intern - Trust and Safety', 'not-cyber'): 1})


def _run_main(companies, listings, argv, seen=None, baseline=None):
    # `baseline`, a dict, is the stored board history, and holds the run's afterwards.
    import contextlib
    import io
    saved = (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, os.getcwd())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'companies.yml').write_text(companies)
        (tmp / 'listings.json').write_text(json.dumps(listings))
        (tmp / 'seen_jobs.json').write_text(json.dumps(seen or {}))
        (tmp / 'board_baseline.json').write_text(json.dumps(baseline or {}))
        # A full run also writes health.json, by its path in the repo.
        (tmp / '.github' / 'data').mkdir(parents=True)
        out = io.StringIO()
        try:
            os.chdir(tmp)
            sj.LISTINGS_FILE = tmp / 'listings.json'
            sj.SEEN_JOBS_FILE = tmp / 'seen_jobs.json'
            sj.BOARD_BASELINE_FILE = tmp / 'board_baseline.json'
            sj.rebuild_readme.main = lambda: None
            sys.argv = ['scrape_jobs.py', *argv]
            with contextlib.redirect_stdout(out):
                sj.main()
            after = json.loads((tmp / 'listings.json').read_text())
            if baseline is not None:
                baseline.update(json.loads((tmp / 'board_baseline.json').read_text()))
        finally:
            (sj.LISTINGS_FILE, sj.SEEN_JOBS_FILE, sj.BOARD_BASELINE_FILE,
             sj.rebuild_readme.main, sys.argv, cwd) = saved
            os.chdir(cwd)
    return out.getvalue(), after


@responses.activate
def test_quick_run_judges_only_the_boards_it_asked():
    """A quick run leaves Oracle out, and Acme's Oracle rows must not read as gone."""
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': [
        {'id': 7, 'title': 'SOC Analyst I', 'location': {'name': 'Austin, TX'},
         'absolute_url': 'https://boards.greenhouse.io/acme/jobs/7', 'content': 'Entry level.'}]})
    responses.post(re.compile(r'https://gone\.wd1\.myworkdayjobs\.com/.*'), status=404)
    responses.get(re.compile(r'https://acme\.fa\.us2\.oraclecloud\.com/.*'), status=404)
    companies = ('greenhouse:\n  - name: Acme\n    slug: acme\n'
                 'workday:\n  - name: Gone\n    tenant: gone\n    instance: wd1\n    board: Ext\n'
                 'oracle:\n  - name: Acme\n    host: acme.fa.us2.oraclecloud.com\n    site: CX\n')
    rows = [_stored('Acme', 'Cyber Analyst I', 5, source='Oracle', missing_since='2026-01-01',
                    url='https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/'
                        'sites/CX/job/5'),
            _stored('Gone', 'Cyber Analyst I', 6, source='Workday',
                    url='https://gone.wd1.myworkdayjobs.com/Ext/job/Austin-TX/Analyst_R6')]
    old = {'count': 4, 'zero_runs': 2, 'empty_runs': 0, 'last_nonzero': '2026-01-01',
           'last_answered': '2026-01-01'}
    given = {}
    real = (sj.asking_order, sj.uncovered_simplify_jobs)

    def order(tasks, history, today, posted=None, **kw):
        given['posted'] = dict(posted or {})
        return real[0](tasks, history, today, posted, **kw)

    def uncovered(raw_jobs, unasked=frozenset()):
        given['unasked'] = set(unasked)
        return real[1](raw_jobs, unasked)

    runs = {}
    sj.asking_order, sj.uncovered_simplify_jobs = order, uncovered
    try:
        for argv in (['--quick'], []):
            sj._refused_hosts.clear()
            baseline = {label: dict(old) for label in
                        ('Acme (greenhouse/acme)', 'Gone (workday/gone)')}
            _, after = _run_main(companies, [dict(r) for r in rows], argv, baseline=baseline)
            runs[bool(argv)] = {(r['company'], r['source']): r for r in after}, baseline
            if argv:
                quick_given = dict(given)
    finally:
        sj.asking_order, sj.uncovered_simplify_jobs = real
    quick, baseline = runs[True]
    check('a quick run leaves a row of an unasked board as it was',
          quick[('Acme', 'Oracle')], rows[0])
    check('and closes no row for a long-silent host',
          bool(quick[('Gone', 'Workday')].get('closed')), False)
    check('a full run does close that one, so the check above means something',
          bool(runs[False][0].get(('Gone', 'Workday'), {'closed': True}).get('closed')), True)
    check('a quick run still adds what it finds', ('Acme', 'Greenhouse') in quick, True)
    check('it records the board that answered and counts no failure',
          (baseline['Acme (greenhouse/acme)']['last_answered'] > '2026-01-01',
           baseline['Gone (workday/gone)']), (True, old))
    check('it holds the Simplify postings of the companies it left out',
          quick_given['unasked'], {'Acme'})
    check('it draws the Workday order by the rows each employer has',
          quick_given['posted'], {'Acme': 1, 'Gone': 1})


def _run_pair(companies, rows, argv, baseline, answers, first):
    # One quick or full run with only one Workday place on a quick one. `answers`
    # maps a board's label to its postings, None for a board that fails, and
    # `first` is the board that goes first. Returns (output, rows, start order).
    started = []

    def order(tasks, *args, **kw):
        return sorted(range(len(tasks)), key=lambda i: tasks[i].label != first)

    def boards(tasks, order=None):
        started.extend(tasks[i].label for i in order or () if tasks[i].label in answers)
        return real[1](tasks, order=order)

    def board(task):
        jobs = answers.get(task.label, [])
        return {'label': task.label, 'security_company': False, 'refused': False,
                'seconds': 0.0, 'jobs': [dict(j) for j in jobs or []], 'count': len(jobs or []),
                'status': 'FAILED' if jobs is None else 'ok' if jobs else 'zero'}

    real = (sj.asking_order, sj.scrape_boards, sj.run_board, sj.QUICK_WORKDAY_TENANTS,
            sj.workday_posting)
    sj.asking_order, sj.scrape_boards, sj.run_board = order, boards, board
    sj.QUICK_WORKDAY_TENANTS = 1
    sj.workday_posting = lambda url: (None, None)
    try:
        out, after = _run_main(companies, [dict(r) for r in rows], argv, baseline=baseline)
    finally:
        (sj.asking_order, sj.scrape_boards, sj.run_board, sj.QUICK_WORKDAY_TENANTS,
         sj.workday_posting) = real
    return out, after, started


def test_quick_run_never_closes_a_row_of_the_board_it_left_out():
    """GDIT, Boeing, PwC and Kyndryl each have two Workday boards."""
    companies = ('workday:\n  - name: GDIT\n    tenant: gdit\n    instance: wd5\n    board: Main\n'
                 '  - name: GDIT\n    tenant: gdit\n    instance: wd5\n    board: Early\n')
    main, early = 'GDIT (workday/gdit)', 'GDIT (workday/gdit/Early)'

    def job(board, n, title='Cyber Analyst I'):
        url = f'https://gdit.wd5.myworkdayjobs.com/{board}/job/Austin-TX/Analyst_R{n}'
        return _live('GDIT', title, n, 'Entry level.', url=url, board='Workday')

    held = job('Main', 1)
    rows = [_stored('GDIT', 'Cyber Analyst I', 1, source='Workday', url=held['url'],
                    missing_since='2026-01-01')]
    entry = {'count': 5, 'zero_runs': 0, 'empty_runs': 0, 'last_nonzero': '2026-09-30',
             'last_answered': '2026-09-30'}
    silent = {**entry, 'count': 0, 'zero_runs': 40, 'empty_runs': 40}
    for name, answer in (('answers', [job('Early', 9, 'Chef')]), ('is long silent', [])):
        baseline = {main: dict(entry), early: dict(entry if answer else silent)}
        _, after, asked = _run_pair(companies, rows, ['--quick'], baseline,
                                    {main: [held], early: answer}, early)
        check(f'the quick run asked the sibling alone (it {name})', asked, [early])
        check(f'and left the other board\u2019s row as it was (sibling {name})', after, rows)
        check('an empty answer moves the day it answered and no streak',
              (baseline[early]['last_answered'], baseline[early]['empty_runs']),
              ('2026-10-01', 0 if answer else 40))
    _, after, asked = _run_pair(companies, rows, [], {main: dict(entry), early: dict(entry)},
                                {main: [], early: [job('Early', 9, 'Chef')]}, early)
    check('main starts the boards in the order asking_order gives', asked[0], early)
    check('a full run that finds the req gone does close it', bool(after[0].get('closed')), True)


def test_quick_run_leaves_a_renamed_company_to_the_full_one():
    url = 'https://x.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/5'
    companies = 'oracle:\n  - name: NewCo\n    host: x.fa.us2.oraclecloud.com\n    site: CX\n'
    rows = [_stored('OldCo', 'Cyber Analyst I', 5, source='Oracle', url=url)]
    answers = {'NewCo (oracle/x.fa.us2.oraclecloud.com/CX)': [
        _live('NewCo', 'Cyber Analyst I', 5, 'Entry level.', url=url, board='Oracle')]}
    _, after, asked = _run_pair(companies, rows, ['--quick'], {}, answers, '')
    check('a quick run that asked nobody keeps the old name open', (asked, after), ([], rows))
    _, after, _ = _run_pair(companies, rows, [], {}, answers, '')
    check('the full run renames the row',
          [(r['company'], r.get('closed')) for r in after], [('NewCo', None)])


def test_quick_dry_run_writes_nothing():
    baseline = {'Acme (greenhouse/acme)': {'count': 1, 'zero_runs': 3, 'empty_runs': 3,
                                           'last_nonzero': '2026-01-01',
                                           'last_answered': '2026-01-01'}}
    before = json.loads(json.dumps(baseline))
    _run_pair('greenhouse:\n  - name: Acme\n    slug: acme\n', [], ['--quick', '--dry-run'],
              baseline, {'Acme (greenhouse/acme)': [_live('Acme', 'SOC Analyst I', 1)]}, '')
    check('a quick dry run leaves the baseline alone', baseline, before)


def test_insert_readds_a_dropped_row_while_its_posting_is_live():
    listings = [
        _stored('Acme', 'SOC Analyst I', 1),
        # Folded by the repair pass: its key is held by the row above.
        _stored('Acme', 'Cyber Analyst I', 3, location='Austin, TX'),
    ]
    raw = [
        _live('Acme', 'SOC Analyst I', 1, 'Monitor alerts.'),
        # Dropped or orphan-retired on an earlier run, still live and passing.
        _live('Acme', 'Cyber Analyst I', 2, 'Entry level.', location='Reston, VA'),
        # Dropped by the re-eval pass this run: the same gates refuse it here.
        _live('Acme', 'Security Engineer II', 4, 'Requires 6+ years of experience.'),
        # A second copy of the folded row's req under its repaired location.
        _live('Acme', 'Cyber Analyst I', 5, 'Entry level.'),
    ]
    seen = {job['id']: '2026-09-01' for job in raw}
    added, revived = sj.insert_new_listings(listings, raw, seen, {}, '2026-09-10')
    check('a seen posting whose row left the board comes back, nothing else does',
          [(r['role'], r['location']) for r in added], [('Cyber Analyst I', 'Reston, VA')])
    check('the re-added posting is stamped seen today', seen['gh-Acme-2'], '2026-09-10')
    added, _ = sj.insert_new_listings(listings, raw, seen, {}, '2026-09-10')
    check('a second pass adds nothing', added, [])


def test_insert_keeps_one_row_per_key_in_a_run():
    # CrowdStrike posted 'Analyst I, Falcon Complete (Remote)' under two reqs
    # whose locations both stored as Remote (US). Two rows in one run fail
    # check_outputs and lose the whole scrape.
    raw = [_live('CrowdStrike', 'Analyst I, Falcon Complete (Remote)', n, location=place)
           for n, place in ((101, 'USA - Remote'), (102, 'Remote, USA'))]
    listings = []
    added, _ = sj.insert_new_listings(listings, raw, {}, {job['id']: True for job in raw},
                                      '2026-10-01')
    check('two reqs under one key in one run add one row',
          [(r['role'], r['location']) for r in added],
          [('Analyst I, Falcon Complete (Remote)', 'Remote (US)')])
    check('...which check_outputs accepts', check_outputs.check_listings(listings), [])


def test_revive_takes_the_new_source():
    """A company that moved ATS was RETIRED [orphaned] then REVIVED every run."""
    listings = [_stored('Acme', 'SOC Analyst I', 1, url='', closed=True,
                        closed_date='2026-09-09')]
    ashby = 'https://jobs.ashbyhq.com/acme/b9dee2a0-9bb3-447e-9bce-2b1bed784e5b'
    raw = [dict(_live('Acme', 'SOC Analyst I', 1, 'Monitor alerts.'), url=ashby, board='Ashby')]
    _, revived = sj.insert_new_listings(listings, raw, {}, {}, '2026-09-10')
    check('a revived row takes its new board as its source',
          [(r['role'], r['url'], r['source']) for r in revived],
          [('SOC Analyst I', ashby, 'Ashby')])
    # A revive that kept closed: True gave the row its url and hid it anyway.
    check('a revived row is open and carries no closed stamp',
          [(sj.rebuild_readme.is_open(r), {'closed', 'closed_date'} & set(r)) for r in revived],
          [(True, set())])
    check('the revived row is no orphan under the new config',
          sj.retire_orphaned_listings(listings, {'ashby': [{'name': 'Acme', 'slug': 'acme'}]},
                                      '2026-09-11', raw)[0], [])


def test_revive_hands_a_community_row_to_its_board():
    """A Community row past the 120-day age-out flipped closed and open every day.

    check_links aged it out each morning, the scrape revived it each evening
    from the live posting and kept it Community, so the next link check aged
    it out again.
    """
    row = {'company': 'Acme', 'role': 'Cybersecurity Intern', 'location': 'Austin, TX',
           'type': 'intern', 'category': 'Security Engineering', 'clearance': False,
           'url': GH_JOBS.format('acme', 555), 'source': 'Community',
           'date_added': '2026-05-20'}
    listings = [row]
    today = '2026-10-01'
    check('the link check ages the Community row out', check_links.is_aged_out(row, today),
          True)
    check_links._close(row, today)
    raw = [_live('Acme', 'Cybersecurity Intern', 555, 'Summer 2027 internship.')]
    _, revived = sj.insert_new_listings(listings, raw, {}, {}, today)
    check('a board posting revives the row onto its board',
          [(r['url'], r['source'], r['date_added']) for r in revived],
          [(GH_JOBS.format('acme', 555), 'Greenhouse', '2026-05-20')])
    check('...so the link check leaves it alone',
          (check_links.is_aged_out(row, today), check_links.is_check_target(row)),
          (False, False))
    sj.retire_vanished_listings(listings, [_live('Acme', 'SOC Analyst I', 1)], '2026-10-02')
    check('...and the vanished pass owns it', row.get('missing_since'), '2026-10-02')


def test_revive_skips_a_url_an_open_row_holds():
    """ExtraHop's Dallas req moved from 'Dallas, TX' to 'Remote | Dallas, TX'.

    The new location matched a closed row's key, so the run revived it with the
    open row's url and check_outputs failed the commit on the duplicate.
    """
    listings = [_stored('ExtraHop', 'Support Engineer I - Dallas, TX', 1, url='',
                        location='Remote (US); Dallas, TX', closed=True,
                        closed_date='2026-09-25'),
                _stored('ExtraHop', 'Support Engineer I - Dallas, TX', 2,
                        location='Dallas, TX')]
    raw = [_live('ExtraHop', 'Support Engineer I - Dallas, TX', 2, 'Entry level.',
                 location='Remote | Dallas, TX')]
    added, revived = sj.insert_new_listings(listings, raw, {}, {'gh-ExtraHop-2': True},
                                            '2026-10-09')
    check('a posting an open row already holds revives nothing', (added, revived), ([], []))
    check('the closed row stays closed and blank',
          (listings[0]['url'], listings[0].get('closed')), ('', True))
    # The same failure through the dedup key: an open row under another req
    # already holds the closed row's company, role and location.
    listings[1]['location'] = 'Remote (US); Dallas, TX'
    raw = [dict(raw[0], id='gh-ExtraHop-3', url=GH_JOBS.format('extrahop', 3))]
    added, revived = sj.insert_new_listings(listings, raw, {}, {'gh-ExtraHop-3': True},
                                            '2026-10-09')
    check('a key an open row already holds revives nothing', (added, revived), ([], []))


def test_orphan_pass_renames_a_renamed_company():
    config = {'greenhouse': [{'name': 'Acme Corp', 'slug': 'acme'}]}
    listings = [_stored('Acme', 'SOC Analyst I', 1, missing_since='2026-09-09'),
                _stored('Acme', 'Cyber Analyst I', 2),
                # Same req number on another tenant's board is not this req.
                _stored('Acme', 'Security Analyst I', 7,
                        url='https://acme.wd1.myworkdayjobs.com/Ext/job/Austin-TX/X_R1',
                        source='Workday')]
    raw = [_live('Acme Corp', 'SOC Analyst I', 1, 'Monitor alerts.'),
           dict(_live('Other', 'Security Analyst I', 8),
                url='https://other.wd1.myworkdayjobs.com/Ext/job/Austin-TX/X_R1', board='Workday')]
    retired, renamed = sj.retire_orphaned_listings(
        listings, dict(config, workday=[{'name': 'Other'}]), '2026-09-10', raw)
    check('a live req takes the new company name instead of retiring',
          [(e['role'], old, e['company']) for e, old in renamed],
          [('SOC Analyst I', 'Acme', 'Acme Corp')])
    check('the renamed row keeps its url and drops its absence streak',
          (listings[0]['url'], 'missing_since' in listings[0]),
          (GH_JOBS.format('acme', 1), False))
    check('rows with no live req, or a req on another tenant, still retire',
          [e['role'] for e in retired], ['Cyber Analyst I', 'Security Analyst I'])
    added, _ = sj.insert_new_listings(listings, raw[:1], {'gh-Acme Corp-1': '2026-09-01'},
                                      {}, '2026-09-10')
    check('the insert pass does not add the renamed req again', added, [])


def test_orphan_pass_takes_the_configured_spelling():
    """A 'Crowdstrike' row under a 'CrowdStrike' entry was never judged again.

    The orphan pass compared names casefolded and kept the row, while the
    re-eval and vanished passes key on the exact name, so a closed req at
    such a row stayed open and its URL's req id kept check_links away too. A
    stamp from before the case change, never re-checked while the row was
    stranded, then retired it on its first miss under the new spelling.
    """
    config = {'greenhouse': [{'name': 'CrowdStrike', 'slug': 'crowdstrike',
                              'security_company': True}]}
    listings = [_stored('Crowdstrike', 'SOC Analyst I', 111),
                _stored('Crowdstrike', 'Security Engineer I', 222,
                        missing_since='2026-09-20'),
                _stored('CrowdStrike', 'Threat Analyst I', 333)]
    retired, renamed = sj.retire_orphaned_listings(listings, config, '2026-10-01')
    check('a case-only rename takes the configured spelling, with no live posting needed',
          ([e['role'] for e in retired], [(e['role'], old, e['company']) for e, old in renamed]),
          ([], [('SOC Analyst I', 'Crowdstrike', 'CrowdStrike'),
                ('Security Engineer I', 'Crowdstrike', 'CrowdStrike')]))
    check('...dropping the stale stamp, as the other rename paths do',
          listings[1].get('missing_since'), None)
    raw = [_live('CrowdStrike', 'SOC Analyst I', 111), _live('CrowdStrike', 'Threat Analyst I', 333)]
    sj.retire_vanished_listings(listings, raw, '2026-10-01')
    check('...so the vanished pass judges the renamed rows',
          listings[1].get('missing_since'), '2026-10-01')


def test_rename_on_a_failed_run_revives_instead_of_re_adding():
    """A rename whose first run hit a failed fetch announced every live req again.

    No live req named an owner, so each row retired as orphaned with its url
    blanked, and the next run inserted every posting as NEW under the new name.
    """
    config = {'greenhouse': [{'name': 'Acme Corp', 'slug': 'acme'}]}
    listings = [_stored('Acme', 'SOC Analyst I', 1, date_added='2026-09-01'),
                _stored('Acme', 'Cyber Analyst I', 2, date_added='2026-09-01')]
    retired, _ = sj.retire_orphaned_listings(listings, config, '2026-10-01', [])
    check('with the board down the rows retire, keeping last_url',
          [(e['url'], e.get('closed'), e.get('last_url')) for e in retired],
          [('', True, GH_JOBS.format('acme', 1)), ('', True, GH_JOBS.format('acme', 2))])
    raw = [dict(_live('Acme Corp', 'SOC Analyst I', 1, 'Monitor alerts.'),
                url=GH_JOBS.format('acme', 1)),
           dict(_live('Acme Corp', 'Cyber Analyst I', 2, 'Entry level.'),
                url=GH_JOBS.format('acme', 2))]
    retired, renamed = sj.retire_orphaned_listings(listings, config, '2026-10-02', raw)
    check('next run the closed rows take the new name',
          (retired, [(old, e['company'], e.get('closed')) for e, old in renamed]),
          ([], [('Acme', 'Acme Corp', True), ('Acme', 'Acme Corp', True)]))
    added, revived = sj.insert_new_listings(listings, raw, {}, {}, '2026-10-02')
    check('...and come back as revived rows, not new ones',
          (added, [(r['company'], r['url'], r['date_added']) for r in revived]),
          ([], [('Acme Corp', GH_JOBS.format('acme', 1), '2026-09-01'),
                ('Acme Corp', GH_JOBS.format('acme', 2), '2026-09-01')]))
    check('a renamed row is not renamed again',
          sj.retire_orphaned_listings(listings, config, '2026-10-03', raw), ([], []))


def test_failed_board_holds_its_companys_rows():
    """Idaho National Laboratory has two Oracle sites; one failed, one answered."""
    host = 'https://inl.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/'
    stats = [{'label': 'Idaho National Laboratory (oracle/inl.fa.us2.oraclecloud.com/CX_1001)',
              'status': 'ok', 'count': 1},
             {'label': 'Idaho National Laboratory (oracle/inl.fa.us2.oraclecloud.com/CX_1002)',
              'status': 'FAILED', 'count': 0},
             {'label': 'Acme (greenhouse/acme)', 'status': 'CRASHED', 'count': 0},
             {'label': 'Fine (lever/fine)', 'status': 'zero', 'count': 0}]
    failed = sj.failed_board_companies(stats)
    check('companies with a failed or crashed board', sorted(failed),
          ['Acme', 'Idaho National Laboratory'])
    inl = 'Idaho National Laboratory'
    listings = [_listing(inl, 'Cyber Intern', host + 'CX_1002/job/9', source='Oracle',
                         missing_since='2026-09-01'),
                _listing(inl, 'Fresh', host + 'CX_1002/job/10', source='Oracle')]
    raw = [{'company': inl, 'board': 'Oracle', 'url': host + 'CX_1001/job/1'}]
    check('a failed site retires nothing on absence',
          sj.retire_vanished_listings(listings, raw, '2026-09-10', failed_companies=failed), [])
    check('...and stamps no streak', [e.get('missing_since') for e in listings],
          ['2026-09-01', None])
    check('without the failed set the old behavior retired the row',
          [e['role'] for e in sj.retire_vanished_listings(listings, raw, '2026-09-10')],
          ['Cyber Intern'])


def test_failed_boards_do_not_grow_the_silent_streak():
    """A six-day IP ban retired every row of a board that still held them."""
    label = 'Acme (greenhouse/acme)'
    history = {label: {'count': 4, 'zero_runs': 0, 'last_nonzero': '2026-09-01'}}
    for status in ['FAILED'] * sj.SILENT_BOARD_RUNS + ['CRASHED']:
        history, _, _ = sj.board_health([{'label': label, 'status': status, 'count': 0}],
                                        history, '2026-09-10')
    check('failed runs still count toward the dead-board alert',
          history[label]['zero_runs'], sj.SILENT_BOARD_RUNS + 1)
    check('...but not toward the silent streak', history[label]['empty_runs'], 0)
    failed = [{'label': label, 'status': 'FAILED', 'count': 0}]
    check('a board that only failed is not silent', sj.long_silent_boards(failed, history),
          set())
    for _run in range(sj.SILENT_BOARD_RUNS - 1):
        history, _, _ = sj.board_health([{'label': label, 'status': 'zero', 'count': 0}],
                                        history, '2026-09-10')
    history, _, _ = sj.board_health(failed, history, '2026-09-10')
    check('a failure holds an empty streak without growing it',
          history[label]['empty_runs'], sj.SILENT_BOARD_RUNS - 1)
    history, _, _ = sj.board_health([{'label': label, 'status': 'zero', 'count': 0}],
                                    history, '2026-09-10')
    check('real empty runs make a board silent',
          sj.long_silent_boards([{'label': label, 'status': 'zero', 'count': 0}], history),
          {('Acme', 'greenhouse')})


def test_orphan_pass_covers_jibe_rows():
    row = _listing('Gone', 'Cyber Analyst', 'https://careers.gone.org/jobs/59772', source='Jibe')
    retired, _ = sj.retire_orphaned_listings([row], {'jibe': [{'name': 'Other'}]}, '2026-09-10')
    check('a Jibe row whose board left the config retires', [e['role'] for e in retired],
          ['Cyber Analyst'])


@responses.activate
def test_fetches_refuse_a_redirect_to_another_host():
    """A board API that answers from a host companies.yml does not name is not that board."""
    responses.get('https://api.test/moved', status=302,
                  headers={'Location': 'https://evil.test/jobs'})
    responses.get('https://evil.test/jobs', json={'jobs': [{'id': 1}]})
    responses.get('https://api.test/old', status=301,
                  headers={'Location': 'https://api.test/new'})
    responses.get('https://api.test/new', json={'ok': True})
    check('fetch_json refuses a cross-host redirect',
          sj.fetch_json('https://api.test/moved', label='t'), None)
    check('...and does not retry it',
          len([c for c in responses.calls if c.request.url == 'https://api.test/moved']), 1)
    check('fetch_json follows a redirect on the same host',
          sj.fetch_json('https://api.test/old', label='t'), {'ok': True})
    check('_get_json_patiently refuses a cross-host redirect',
          sj._get_json_patiently('https://api.test/moved', label='t'), None)
    check('_get_json_patiently follows a redirect on the same host',
          sj._get_json_patiently('https://api.test/old', label='t'), {'ok': True})
    page = 'https://t.wd5.myworkdayjobs.com/B/job/Reston-VA/Analyst_R1'
    responses.get('https://t.wd5.myworkdayjobs.com/wday/cxs/t/B/job/Reston-VA/Analyst_R1',
                  status=302, headers={'Location': 'https://evil.test/jobs'})
    check('workday_posting_state says nothing about a cross-host redirect',
          sj.workday_posting_state(page), None)


@responses.activate
def test_fetches_cap_the_response_size():
    body = json.dumps({'jobs': ['x' * 200]})
    responses.get('https://api.test/big', body=body, content_type='application/json')
    responses.get('https://api.test/small', json={'jobs': []})
    original = sj.MAX_RESPONSE_BYTES
    try:
        sj.MAX_RESPONSE_BYTES = 100
        check('fetch_json treats a body over the cap as a failed fetch',
              sj.fetch_json('https://api.test/big', label='t'), None)
        check('_get_json_patiently does too',
              sj._get_json_patiently('https://api.test/big', label='t'), None)
        check('a body under the cap still parses',
              sj.fetch_json('https://api.test/small', label='t'), {'jobs': []})
    finally:
        sj.MAX_RESPONSE_BYTES = original
    check('the real cap fits the largest board, Anduril at 41.6 MB',
          sj.MAX_RESPONSE_BYTES > 42 * 1024 * 1024, True)


@responses.activate
def test_apply_links_stay_on_the_vendor_or_listed_hosts():
    """A misfiled or hijacked tenant could point the Apply button at any domain."""
    uuid = '6ed76ce8-4156-4b60-b120-403538bd66cd'
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': [
        {'id': 11, 'title': 'Security Engineer', 'absolute_url':
         'https://acme.com/careers/jobs/11?gh_jid=11'},
        {'id': 12, 'title': 'Security Engineer', 'absolute_url': 'https://evil.test/12'},
        {'id': 13, 'title': 'Security Engineer', 'absolute_url':
         'https://acme.com@evil.test/careers?gh_jid=13'},
        {'id': 14, 'title': 'Security Engineer', 'absolute_url':
         'https://evil.test\\@acme.com/careers?gh_jid=14'},
        {'id': 15, 'title': 'Security Engineer', 'absolute_url':
         'https://job-boards.greenhouse.io/acme/jobs/15'},
        {'id': 16, 'title': 'Security Engineer', 'absolute_url': 'javascript:alert(1)'},
    ]})
    jobs = sj.scrape_greenhouse('Acme', 'acme', ('acme.com',))
    check('greenhouse keeps a listed employer host and the vendor host, and falls back '
          'for the rest', [j['url'] for j in jobs],
          ['https://acme.com/careers/jobs/11?gh_jid=11',
           'https://job-boards.greenhouse.io/acme/jobs/12',
           'https://job-boards.greenhouse.io/acme/jobs/13',
           'https://job-boards.greenhouse.io/acme/jobs/14',
           'https://job-boards.greenhouse.io/acme/jobs/15',
           'https://job-boards.greenhouse.io/acme/jobs/16'])
    check('the fallback fingerprints the same req as the employer link',
          sj.job_fingerprint('Acme', 'Greenhouse', 'https://job-boards.greenhouse.io/acme/jobs/11'),
          sj.job_fingerprint('Acme', 'Greenhouse', jobs[0]['url']))
    check('without apply_hosts the employer host falls back too',
          sj.scrape_greenhouse('Acme', 'acme')[0]['url'],
          'https://job-boards.greenhouse.io/acme/jobs/11')

    responses.get('https://api.lever.co/v0/postings/acme', json=[
        {'id': uuid, 'text': 'Security Analyst', 'country': 'US',
         'categories': {'location': 'Austin, TX'}, 'hostedUrl': f'https://evil.test/{uuid}'}])
    check('lever falls back to jobs.lever.co', sj.scrape_lever('Acme', 'acme')[0]['url'],
          f'https://jobs.lever.co/acme/{uuid}')

    responses.get('https://api.ashbyhq.com/posting-api/job-board/acme', json={'jobs': [
        {'id': uuid, 'title': 'Security Engineer', 'location': 'Austin, TX',
         'jobUrl': f'https://evil.test/{uuid}'}]})
    check('ashby falls back to jobs.ashbyhq.com', sj.scrape_ashby('Acme', 'acme')[0]['url'],
          f'https://jobs.ashbyhq.com/acme/{uuid}')

    responses.get(RECRUITEE_API, json={'offers': [
        dict(_recruitee_offer(1, 'Security Engineer I',
                              [('US', 'VA', 'Herndon', 'United States')]),
             slug='security-engineer-i', careers_url='https://other.recruitee.com/o/x'),
        dict(_recruitee_offer(2, 'Security Engineer II',
                              [('US', 'VA', 'Herndon', 'United States')]),
             slug='security-engineer-ii', careers_url='https://careers.aikido.dev/o/y')]})
    check('recruitee pins the tenant subdomain and honours apply_hosts',
          [j['url'] for j in sj.scrape_recruitee('Aikido Security', 'aikidosecurity',
                                                 ('careers.aikido.dev',))],
          ['https://aikidosecurity.recruitee.com/o/security-engineer-i',
           'https://careers.aikido.dev/o/y'])

    responses.get('https://acme.pinpointhq.com/postings.json', json={'data': [
        {'id': '7', 'title': 'SOC Analyst', 'location': {'city': 'Austin', 'province': 'TX'},
         'url': f'https://evil.test/en/postings/{uuid}', 'path': f'/en/postings/{uuid}'}]})
    url = sj.scrape_pinpoint('Acme', 'acme')[0]['url']
    check('pinpoint falls back to the tenant page path', url,
          f'https://acme.pinpointhq.com/en/postings/{uuid}')
    check('...which still fingerprints', sj.job_fingerprint('Acme', 'Pinpoint', url),
          ('Acme', 'Pinpoint', uuid))

    config = {'greenhouse': [{'name': 'A', 'slug': 'a', 'apply_hosts': ['a.com']},
                             {'name': 'B', 'slug': 'b'}]}
    check('build_tasks passes apply_hosts only when an entry lists them',
          [t.args for t in sj.build_tasks(config, board='greenhouse')],
          [('A', 'a', ('a.com',)), ('B', 'b')])


def test_host_validation_pins_oracle_and_refuses_local_hosts():
    for host in ('127.0.0.1', '127.1', '10.0.0.8', 'localhost', 'jobs.localhost', 'intranet',
                 'careers..acme.com', ''):
        check(f'_valid_host refuses {host!r}', sj._valid_host(host), False)
    for host in ('careers.mitre.org', 'jobs.baesystems.com', 'careers.pnnl.gov'):
        check(f'_valid_host accepts {host!r}', sj._valid_host(host), True)
    check('oracle refuses a host outside oraclecloud.com',
          sj.scrape_oracle('X', 'careers.evil.test', 'CX_1'), None)
    check('oracle refuses a look-alike suffix',
          sj.scrape_oracle('X', 'evil-oraclecloud.com', 'CX_1'), None)
    check('phenom refuses an IP literal',
          sj.scrape_phenom('X', '169.254.169.254', 'en_us', 'us'), None)
    check('jibe refuses localhost', sj.scrape_jibe('X', 'localhost'), None)


@responses.activate
def test_payload_paths_cannot_name_another_host():
    """amazon.jobs and a boardless Workday tenant append a path from the payload."""
    responses.get('https://www.amazon.jobs/en/search.json', json={'hits': 4, 'jobs': [
        {'id_icims': '1', 'title': 'Security Engineer', 'location': 'US, WA, Seattle',
         'job_path': '//evil.test/jobs/1'},
        {'id_icims': '2', 'title': 'Security Engineer', 'location': 'US, WA, Seattle',
         'job_path': '/@evil.test/jobs/2'},
        {'id_icims': '3', 'title': 'Security Engineer', 'location': 'US, WA, Seattle',
         'job_path': '/en\\@evil.test'},
        {'id_icims': '4', 'title': 'Security Engineer', 'location': 'US, WA, Seattle',
         'job_path': '/en/jobs/4/security-engineer'}]})
    check('amazon uses the req id for an unsafe job_path',
          [j['url'] for j in sj.scrape_amazon()],
          ['https://www.amazon.jobs/en/jobs/1', 'https://www.amazon.jobs/en/jobs/2',
           'https://www.amazon.jobs/en/jobs/3',
           'https://www.amazon.jobs/en/jobs/4/security-engineer'])

    responses.post('https://t.wd5.myworkdayjobs.com/wday/cxs/t/jobs', json={
        'total': 2, 'jobPostings': [
            {'title': 'Accountant', 'externalPath': '//evil.test/job/X_R1',
             'locationsText': 'Reston, VA'},
            {'title': 'Accountant', 'externalPath': '/job/Reston-VA/Accountant_R2',
             'locationsText': 'Reston, VA'}]})
    check('boardless workday drops a posting whose path names another host',
          [j['url'] for j in sj.scrape_workday('T', 't', 'wd5', '')],
          ['https://t.wd5.myworkdayjobs.com/job/Reston-VA/Accountant_R2'])


def test_control_characters_never_reach_a_row():
    """One control character in a title breaks every Atom feed."""
    raw = [{'id': 'greenhouse_acme_1', 'company': 'Ac\x07me',
            'title': 'Security\x00 Engineering\x1b Intern\x7f', 'location': 'Austin,\x0b TX',
            'url': 'https://job-boards.greenhouse.io/acme/jobs/1', 'board': 'Greenhouse',
            'description': 'Summer 2027 internship'}]
    listings = []
    added, _ = sj.insert_new_listings(listings, raw, {}, {}, '2026-09-30')
    check('insert strips controls from company, role and location',
          [(r['company'], r['role'], r['location']) for r in added],
          [('Acme', 'Security Engineering Intern', 'Austin, TX')])
    stored = [_listing('Ac\x1fme', 'SOC\x0c Analyst I', 'https://x/1'),
              _listing('Acme', 'SOC Analyst I\tRemote', 'https://x/2')]
    check('stored rows are scrubbed once', sj.scrub_control_characters(stored), 1)
    check('...keeping tab, which is legal XML',
          [(r['company'], r['role']) for r in stored],
          [('Acme', 'SOC Analyst I'), ('Acme', 'SOC Analyst I\tRemote')])
    check('a second pass has nothing to do', sj.scrub_control_characters(stored), 0)


@responses.activate
def test_log_lines_cannot_start_a_workflow_command():
    """A stored role reaches the RECLASSIFY line, which printed it raw."""
    responses.get('https://boards-api.greenhouse.io/v1/boards/acme/jobs', json={'jobs': []})
    row = _listing('Acme', 'Security Analyst I\n::error::pwned', 'https://x/1', type='newgrad')
    out, _ = _run_main('greenhouse:\n  - name: Acme\n    slug: acme\n', [row],
                       ['--dry-run', '--board', 'greenhouse'])
    check('the reclassify line is printed', 'RECLASSIFY [newgrad -> earlycareer]' in out, True)
    check('no log line starts a workflow command',
          [line for line in out.splitlines() if line.startswith('::error')], [])


@responses.activate
def test_check_slugs_reports_who_owns_each_board():
    """Ashby `menlo` served Menlo Research as Menlo Security; `primer` a K-8 school."""
    for configured, reported, want in (
            ('Abnormal AI', 'Abnormal Security', True), ('Ping Identity', 'PingIdentity', True),
            ('Primer', 'primer.ai', True), ('Check Point', 'Check Point Software Technologies',
                                            True),
            ('Lawrence Livermore National Laboratory', 'LLNL', True),
            ('Corelight', 'Job Board', False), ('Govini', 'Air', False),
            ('Acme Security', 'Other Security', False)):
        check(f'names_match({configured!r}, {reported!r})',
              check_slugs.names_match(configured, reported), want)
    responses.get('https://boards-api.greenhouse.io/v1/boards/air', json={'name': 'Air'})
    responses.post('https://jobs.ashbyhq.com/api/non-user-graphql', json={'data': {
        'organization': {'name': 'Menlo', 'publicWebsite': 'https://menlo.ai/'}}})
    responses.get('https://api.smartrecruiters.com/v1/companies/Acme/postings', json={
        'content': [{'company': {'identifier': 'Acme', 'name': 'Acme Inc'}}]})
    responses.get('https://apply.workable.com/api/v1/widget/accounts/tob',
                  json={'name': 'Trail of Bits', 'jobs': []})
    responses.get('https://acme.recruitee.com/api/offers/', json={'offers': []})
    check('greenhouse board name is compared',
          check_slugs.ownership_line('greenhouse', {'name': 'Govini', 'slug': 'air'}, []),
          ('greenhouse/Govini (air): board name "Air"', True))
    check('ashby shows the org name and website',
          check_slugs.ownership_line('ashby', {'name': 'Menlo Security', 'slug': 'menlo'}, []),
          ('ashby/Menlo Security (menlo): board name "Menlo", website https://menlo.ai/',
           False))
    check('smartrecruiters reads company.name',
          check_slugs.ownership_line('smartrecruiters', {'name': 'Acme', 'slug': 'Acme'}, [])[1],
          False)
    check('workable reads the account name',
          check_slugs.ownership_line('workable', {'name': 'Trail of Bits', 'slug': 'tob'}, [])[1],
          False)
    check('an empty recruitee board reports no name',
          check_slugs.ownership_line('recruitee', {'name': 'Acme', 'slug': 'acme'}, []),
          ('recruitee/Acme (acme): board reports no name', False))
    lever = {'name': 'Shield AI', 'slug': 'shieldai'}
    check('lever falls back to the posting text',
          check_slugs.ownership_line('lever', lever,
                                     [{'description': '<p>At Shield&nbsp;AI we build</p>'}]),
          ('lever/Shield AI (shieldai): named in posting text', False))
    check('...and flags a board whose postings never name the company',
          check_slugs.ownership_line('lever', lever, [{'description': 'Menlo Research'}])[1],
          True)
    check('an acronym in the posting text counts',
          [check_slugs.named_in_text(name, [text]) for name, text in (
              ('Very Good Security', 'About VGS'), ('SANS Institute', 'the SANS portfolio'),
              ('Menlo Security', 'About Menlo Research'))],
          [True, True, False])
    check('workday has no owner check',
          check_slugs.ownership_line('workday', {'name': 'X', 'slug': 'x'}, []), (None, False))


for fn in (test_greenhouse_location_reads_only_location_fields,
           test_greenhouse, test_greenhouse_entities_reach_the_gates,
           test_greenhouse_http_error_returns_none, test_lever,
           test_lever_reads_all_locations,
           test_ashby, test_ashby_schema_drift_warns,
           test_ashby_falls_back_to_the_postal_address,
           test_ashby_address_does_not_move_a_foreign_label,
           test_smartrecruiters_pagination_short_page_stops,
           test_check_slugs_flags_unknown_smartrecruiters_id, test_oracle,
           test_fetch_json_retries_transient, test_fetch_json_gives_up_on_404,
           test_fetch_json_retries_5xx,
           test_slug_validation_blocks_host_reparenting,
           test_workday_total_failure_returns_none,
           test_smartrecruiters_missing_total_keeps_paging,
           test_smartrecruiters_remote_is_us_only_for_us_postings,
           test_recruitee_reads_state_sites_and_description,
           test_amazon_description_includes_qualifications,
           test_reevaluate_drops_rows_the_pipeline_now_rejects,
           test_reevaluate_refreshes_category_type_and_clearance,
           test_reevaluate_guardrails_keep_rows,
           test_reevaluate_matches_a_moved_req_by_dedup_key,
           test_job_fingerprint_reads_every_ats_url_shape,
           test_retire_vanished_listings,
           test_retire_vanished_needs_the_whole_board_not_one_posting,
           test_simplify_names_each_employer_as_companies_yml_does,
           test_an_eu_greenhouse_link_names_its_board_owner,
           test_simplify_rows_keep_their_board_owners_flag_after_a_rename,
           test_main_judges_a_simplify_row_under_its_renamed_owners_flag,
           test_simplify_fails_whole_when_one_file_fails,
           test_simplify_fails_whole_when_one_file_empties,
           test_simplify_postings_yield_to_an_employer_that_answered_itself,
           test_retire_vanished_judges_simplify_rows_by_the_whole_feed,
           test_repair_broken_locations,
           test_scrape_boards_preserves_config_order,
           test_scrape_boards_starts_in_the_order_given,
           test_asking_order_favours_the_tenant_unanswered_longest,
           test_quick_run_judges_only_the_boards_it_asked,
           test_quick_run_never_closes_a_row_of_the_board_it_left_out,
           test_quick_run_leaves_a_renamed_company_to_the_full_one,
           test_quick_dry_run_writes_nothing,
           test_quick_selection_keeps_the_fast_boards_and_a_few_tenants,
           test_quick_scrape_holds_simplify_copies_of_boards_it_left_out,
           test_save_answers_records_answers_alone,
           test_build_tasks_honors_board_and_limit, test_board_health_streaks,
           test_board_health_migrates_and_survives_a_corrupt_baseline,
           test_compare_runs_reports_flips_only,
           test_check_links_closes_after_two_dead_days,
           test_workday_total_only_on_first_page,
           test_workday_reads_each_new_description_then_every_term,
           test_a_strict_workday_tenant_gives_up_one_new_posting_a_run,
           test_described_file_round_trip, test_workday_flags_a_cut_short_sweep,
           test_workday_counts_what_each_term_costs_and_finds,
           test_report_workday_terms_sums_each_term_over_tenants,
           test_incomplete_sweep_with_no_answer_retires_nothing_yet,
           test_partial_workday_sweep_asks_the_detail_endpoint,
           test_an_unanswered_workday_probe_waits_the_long_streak,
           test_cut_short_sweep_without_a_probe_retires_after_a_longer_streak,
           test_cut_short_sweep_asks_eightfold_and_phenom_about_a_missing_row,
           test_retire_asks_the_real_eightfold_and_phenom_probes_by_default,
           test_eightfold_posting_state,
           test_phenom_posting_state,
           test_workday_posting_state,
           test_long_silent_board_retires_its_rows,
           test_greenhouse_remote_keeps_a_remote_label,
           test_pinpoint_remote_is_us_only_for_usa_locations,
           test_pinpoint_site_abroad_drops_a_row_stored_as_us,
           test_pinpoint_reads_the_requirement_sections,
           test_oracle_fetches_descriptions_for_candidates,
           test_eightfold_paginates_backs_off_and_gates_levels,
           test_eightfold_none_vs_empty, test_eightfold_gives_up_after_sustained_429,
           test_eightfold_schema_drift_is_empty_not_crash,
           test_phenom_paginates_and_fetches_details,
           test_phenom_caps_pages_on_a_fuzzy_match, test_phenom_none_vs_empty,
           test_eightfold_prefers_a_city_over_a_state_only_standardized_location,
           test_eightfold_flags_a_cut_short_sweep, test_phenom_flags_a_cut_short_sweep,
           test_jibe_paginates_maps_fields_and_keeps_the_crawl_delay,
           test_jibe_joins_the_qualifications,
           test_jibe_none_vs_empty, test_jibe_retries_429_and_flags_a_cut_short_sweep,
           test_a_host_that_takes_no_connection_is_asked_once_per_run,
           test_jibe_caps_pages, test_jibe_plumbs_through_config_and_retirement,
           test_new_boards_validate_config_and_plumb_through,
           test_main_writes_run_events_with_inserted_row,
           test_main_stamps_twins_before_the_purge,
           test_workable_reads_locations_and_description,
           test_workable_joins_the_sites_of_one_req,
           test_lever_appends_lists_to_description,
           test_smartrecruiters_fetches_descriptions_for_candidates,
           test_oracle_and_smartrecruiters_use_the_security_flag,
           test_workday_more_suffix_fetches_locations,
           test_workday_blank_list_location_fetches_detail,
           test_workday_opt_in_term_hits_fetch_details,
           test_a_failed_workday_detail_defers_the_posting,
           test_a_failed_detail_defers_only_an_unheld_posting,
           test_a_posting_an_earlier_run_read_is_not_counted_as_deferred,
           test_failed_detail_fetches_are_marked_on_every_detail_source,
           test_workday_leaves_flat_security_titles_unread,
           test_oracle_and_smartrecruiters_read_leveled_titles_before_flat_ones,
           test_eightfold_and_phenom_read_flat_security_titles,
           test_amazon_restricts_to_us_reqs,
           test_smartrecruiters_and_amazon_flag_a_cut_short_sweep,
           test_oracle_pages_and_flags_a_cut_short_sweep,
           test_retire_orphaned_listings, test_check_links_soft_404,
           test_check_links_redirect_that_drops_the_req,
           test_check_links_ages_out_old_community_rows,
           test_check_links_reads_a_capped_body_in_linear_time,
           test_check_links_body_read_has_a_deadline,
           test_check_links_follows_redirects_through_the_guard,
           test_check_links_redirect_to_a_private_address_is_never_fetched,
           test_check_links_caps_each_link_in_wall_clock_time,
           test_check_links_skip_matches_the_parsed_host,
           test_board_health_forgets_a_removed_board,
           test_a_failed_board_is_not_reported_empty,
           test_run_board_charges_a_refusal_to_its_board,
           test_a_refused_board_holds_its_count_until_the_host_answers,
           test_board_health_stamps_the_last_answer,
           test_unreachable_cap_stays_under_the_mass_close_limit,
           test_rows_of_a_quiet_board_say_when_it_last_answered,
           test_unreachable_boards_and_their_rows,
           test_compare_runs_reports_retirements,
           test_compare_runs_counts_repeats_and_reads_every_event,
           test_compare_runs_reads_the_lines_main_prints,
           test_oracle_ids_and_labels_carry_host_and_site,
           test_second_workday_board_gets_its_own_history,
           test_oracle_ids_differ_across_hosts_on_one_site,
           test_board_health_carries_an_oracle_board_across_the_label_change,
           test_main_does_not_re_announce_an_oracle_req_under_its_new_id,
           test_workday_posting_survives_a_non_dict_body,
           test_workday_fingerprint_survives_a_location_move,
           test_insert_sees_a_community_row_for_the_same_workday_req,
           test_insert_sees_a_simplify_row_for_the_req_a_front_end_mirrors,
           test_reevaluate_keeps_a_row_behind_a_multi_location_placeholder,
           test_reevaluate_does_not_judge_a_fingerprinted_row_by_a_sibling,
           test_reevaluate_rejudges_a_row_past_the_workday_cap,
           test_main_probes_each_missed_workday_row_once,
           test_main_never_judges_a_row_by_its_simplify_copy,
           test_insert_readds_a_dropped_row_while_its_posting_is_live,
           test_insert_keeps_one_row_per_key_in_a_run,
           test_revive_takes_the_new_source,
           test_revive_hands_a_community_row_to_its_board,
           test_revive_skips_a_url_an_open_row_holds,
           test_orphan_pass_renames_a_renamed_company,
           test_orphan_pass_takes_the_configured_spelling,
           test_rename_on_a_failed_run_revives_instead_of_re_adding,
           test_failed_board_holds_its_companys_rows,
           test_failed_boards_do_not_grow_the_silent_streak,
           test_orphan_pass_covers_jibe_rows,
           test_fetches_refuse_a_redirect_to_another_host,
           test_fetches_cap_the_response_size,
           test_apply_links_stay_on_the_vendor_or_listed_hosts,
           test_host_validation_pins_oracle_and_refuses_local_hosts,
           test_payload_paths_cannot_name_another_host,
           test_control_characters_never_reach_a_row,
           test_log_lines_cannot_start_a_workflow_command,
           test_check_slugs_reports_who_owns_each_board,
           test_insert_keeps_only_rows_check_outputs_accepts,
           test_a_bot_check_ends_the_board_for_the_run,
           test_a_lasting_429_ends_the_board_and_a_5xx_does_not,
           test_a_refused_probe_ends_the_probes_for_that_host,
           test_check_links_stops_asking_a_host_that_refuses):
    # A host refused in one test must not stay refused in the next.
    sj._refused_hosts.clear()
    sj._down_hosts.clear()
    sj._answered_hosts.clear()
    sj._workday_terms.clear()
    fn()

if failures:
    print(f'\n{failures} scraper test(s) failed')
    sys.exit(1)
print('All scraper parser tests passed')
