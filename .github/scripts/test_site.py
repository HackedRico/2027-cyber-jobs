#!/usr/bin/env python3
"""Tests for the GitHub Pages build, run offline.

    python .github/scripts/test_site.py
"""
import contextlib
import copy
import io
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import testkit  # noqa: F401

sys.path.insert(0, str(Path(__file__).parent))
import build_site as bs  # noqa: E402
import classify  # noqa: E402
import find_jobs as fj  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 9, 28)
A = '{http://www.w3.org/2005/Atom}'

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


# --- derive_places -------------------------------------------------------------
PLACES = [
    ('Arlington, VA', (['VA'], False)),
    ('Remote (US)', ([], True)),
    ('Remote, GA', (['GA'], True)),
    ('Remote (US); San Francisco, CA; New York City, NY; Washington, DC',
     (['CA', 'NY', 'DC'], True)),
    ('Baltimore, MD; Waldorf, MD; Washington, DC; Woodbridge, VA', (['MD', 'DC', 'VA'], False)),
    ('CA (US); AZ (US)', (['CA', 'AZ'], False)),
    ('VA, McLean', (['VA'], False)),
    ('Chicago, IL, More...', (['IL'], False)),
    ('Hybrid - Massachusetts - Boston, US - Headquarters - Maryland - Columbia',
     (['MA', 'MD'], False)),
    ('Aguadilla, PR', (['PR'], False)),
    # The capital's spelling read as Washington state.
    ('Washington, D.C.', (['DC'], False)),
    ('Washington D.C.', (['DC'], False)),
    ('Remote - Washington, D.C.', (['DC'], True)),
    ('Washington, D.C. / Arlington, VA', (['DC', 'VA'], False)),
    # The words classify reads as remote missed the Remote filter.
    ('Virtual (US)', ([], True)),
    ('Telework (US)', ([], True)),
    ('Work From Home (US)', ([], True)),
    ('US Virtual', ([], True)),
    ('Austin, TX (Non-Remote)', (['TX'], False)),
    ('Austin, TX (Not Remote)', (['TX'], False)),
    ('Arlington, VA **NO REMOTE WORK**', (['VA'], False)),
    ('United States', ([], False)),
    ('', ([], False)),
]
for location, want in PLACES:
    check(f'derive_places({location!r})', bs.derive_places(location), want)


# --- select_rows -----------------------------------------------------------------
OPEN = row(role='Open role')
RECENT = row(role='Closed last week', url='', closed=True, closed_date='2026-09-20')
EDGE = row(role='Closed 14 days ago', url='', closed=True, closed_date='2026-09-14')
OLD = row(role='Closed 15 days ago', url='', closed=True, closed_date='2026-09-13')
DEAD = row(role='No url, not flagged closed', url='')
picked = [r['role'] for r in bs.select_rows([OPEN, RECENT, EDGE, OLD, DEAD], TODAY)]
check('select_rows keeps open rows and rows closed within 14 days', picked,
      ['Open role', 'Closed last week', 'Closed 14 days ago'])

page = bs.page_row(RECENT)
check('page_row carries the last check of an open row and drops it from a closed one',
      [bs.page_row(row(last_checked='2026-09-20')).get('last_checked'),
       bs.page_row(dict(RECENT, last_checked='2026-09-20')).get('last_checked'),
       'last_checked' in bs.page_row(row())], ['2026-09-20', None, False])
check('page_row flags a closed row', (page['closed'], page['url'], page['closed_date']),
      (True, '', '2026-09-20'))
check('page_row keeps only the page fields',
      sorted(bs.page_row(OPEN)),
      sorted(['id', 'company', 'role', 'location', 'type', 'category', 'clearance', 'url',
              'date_added', 'states', 'remote']))
check('page_row drops source and missing_since',
      {'source', 'missing_since'} & set(bs.page_row(row(missing_since='2026-09-01'))), set())


# --- row_id ----------------------------------------------------------------------
check('row_id is stable across calls', bs.row_id(OPEN), bs.row_id(dict(OPEN)))
check('row_id ignores url and category',
      bs.row_id(OPEN), bs.row_id(row(role='Open role', url='https://x.example/2',
                                     category='GRC & Risk')))
# The scraper's renormalize and repair passes rewrite stored locations; a feed
# entry id that moved with them showed readers the same job twice.
check('row_id ignores the location',
      bs.row_id(OPEN), bs.row_id(row(role='Open role', location='Austin, TX; Remote (US)')))
check('row_id changes with date_added',
      bs.row_id(OPEN) == bs.row_id(row(role='Open role', date_added='2026-09-21')), False)
check('row_id is a short hex string', (len(bs.row_id(OPEN)), set(bs.row_id(OPEN)) <= set(
    '0123456789abcdef')), (12, True))

TWINS = [row(role='Fraud Analyst', location='Washington, DC'),
         row(role='Fraud Analyst', location='New York, NY'),
         row(role='Fraud Analyst', location='Boston, MA')]
twin_ids = bs.row_ids(TWINS)
check('row_ids tells apart one role posted per site on the same day',
      len(set(twin_ids)), 3)
check('row_ids gives the first twin the plain row_id', twin_ids[0], bs.row_id(TWINS[0]))
moved = [dict(t) for t in TWINS]
moved[1]['location'] = 'New York City, NY'
check('row_ids survives a twin location rewrite', bs.row_ids(moved), twin_ids)
data = bs.page_data(TWINS, TODAY)
check('page_data uses row_ids', sorted(r['id'] for r in data['rows']), sorted(twin_ids))

real = json.loads((ROOT / 'listings.json').read_text(encoding='utf-8'))
ids = bs.row_ids(real)
check('row_ids is unique across listings.json', len(ids), len(set(ids)))

# The scraper stamps `twin` on later twins before any pass removes a row.
stamped = copy.deepcopy(real)
classify.stamp_twins(stamped)
check('stamping twins moves no id in listings.json', bs.row_ids(stamped), ids)
check('stamping twins numbers only later twins',
      all(e['twin'] >= 1 for e in stamped if 'twin' in e), True)

# Purging the closed Tewksbury twin renumbered the other two by position and
# moved an Applied mark from El Segundo onto Tucson.
RTX = [row(company='RTX', role='Embedded Security Software Engineer I (Onsite)',
           location=place, date_added='2026-10-10', **extra)
       for place, extra in (('Tewksbury, MA', {'url': '', 'closed': True,
                                               'closed_date': '2026-10-18'}),
                            ('El Segundo, CA', {}), ('Tucson, AZ', {}))]
before = dict(zip((r['location'] for r in RTX), bs.row_ids(RTX), strict=True))
classify.stamp_twins(RTX)
kept, _ = classify.purge_stale_listings(RTX, '2026-12-18')
check('a purged twin leaves the stamped twins their ids',
      dict(zip((r['location'] for r in kept), bs.row_ids(kept), strict=True)),
      {'El Segundo, CA': before['El Segundo, CA'], 'Tucson, AZ': before['Tucson, AZ']})
late = {k: v for k, v in RTX[1].items() if k != 'twin'} | {'location': 'Andover, MA'}
check('a twin added after the stamp never takes a stamped twin\'s number',
      len(set(bs.row_ids(kept + [late]))), 3)

# The orphan pass renames rows to the company name companies.yml now uses.
# Folding 'Acme Federal' into 'Acme' merged two groups that each held a
# stamped twin 1, and Denver and Columbia shared one id.
MERGED = [row(company=company, role='Security Analyst I', location=place,
              date_added='2026-10-01')
          for company, place in (('Acme', 'Austin, TX'), ('Acme', 'Denver, CO'),
                                 ('Acme Federal', 'Reston, VA'),
                                 ('Acme Federal', 'Columbia, MD'))]
classify.stamp_twins(MERGED)
denver = bs.row_ids(MERGED)[1]
for r in MERGED:
    r['company'] = 'Acme'
merged_ids = bs.row_ids(MERGED)
check('a merged group with one stamped number twice gives every row its own id',
      (len(set(merged_ids)), merged_ids[1]), (4, denver))
classify.stamp_twins(MERGED)
check('stamping the merged group rewrites the later stamp and moves no id',
      ([r.get('twin') for r in MERGED], bs.row_ids(MERGED)), ([None, 1, 2, 3], merged_ids))


# --- build and feeds -------------------------------------------------------------
LISTINGS = [
    row(company='Acme', role='Security Intern', type='intern', date_added='2026-09-25'),
    row(company='Beta & Co', role='Cyber <Analyst>', type='newgrad', clearance=True,
        location='Arlington, VA; Remote (US)', date_added='2026-09-24'),
    row(company='Gamma', role='SOC Analyst', date_added='2026-09-23'),
    RECENT,
    OLD,
]


def build_twice():
    outs = []
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'listings.json'
            src.write_text(json.dumps(LISTINGS), encoding='utf-8')
            out = Path(tmp) / '_site'
            bs.build(out, listings_file=src, src=ROOT / 'site', today=TODAY)
            outs.append({p.name: p.read_bytes() if p.suffix == '.png'
                         else p.read_text(encoding='utf-8') for p in out.iterdir()})
    return outs


first, second = build_twice()
check('build is deterministic', first == second, True)
check('build copies the page and writes data and feeds',
      {'index.html', 'app.js', 'styles.css', 'listings.json', 'feed.xml', 'feed-intern.xml',
       'feed-newgrad.xml', 'feed-earlycareer.xml'} <= set(first), True)

# A link unfurler shows a blank card when og:image points at a file the build did not ship.
og_images = re.findall(r'<meta property="og:image" content="https://hackedrico\.github\.io/'
                       r'2027-cyber-jobs/([^"]+)"', first['index.html'])
check('index.html names one og:image on the Pages site', len(og_images), 1)
check('the og:image file ships with the build', og_images[0] in first, True)
check('the og:image is a 1280x640 png', first[og_images[0]][:8] == b'\x89PNG\r\n\x1a\n'
      and int.from_bytes(first[og_images[0]][16:20], 'big') == 1280
      and int.from_bytes(first[og_images[0]][20:24], 'big') == 640, True)

data = json.loads(first['listings.json'])
check('site data holds open rows and recent closed rows',
      [r['role'] for r in data['rows']],
      ['Security Intern', 'Cyber <Analyst>', 'SOC Analyst', 'Closed last week'])
check('site data lists every category', 'Engineering @ Security Co' in data['categories'], True)
beta = data['rows'][1]
check('site data carries states and remote', (beta['states'], beta['remote']), (['VA'], True))

# A student's assistant reads llms.txt to learn the data file and its fields,
# since a fetch of the page itself gets the empty table JavaScript fills.
llms = first['llms.txt']
check('llms.txt opens with the board name and a summary',
      llms.splitlines()[:3], ['# 2027 Cyber Jobs', '', llms.splitlines()[2]])
check('llms.txt counts the open rows by type', '1 internships, 1 new grad and 1 early career open'
      in llms, True)
check('llms.txt links the data file', f'({bs.SITE_URL}listings.json)' in llms, True)
check('llms.txt names every field a page row carries',
      [f for f in (*bs.PAGE_FIELDS, 'id', 'states', 'remote', 'closed', 'closed_date')
       if f'`{f}`' not in llms], [])
check('llms.txt names every top-level key of the data file',
      [k for k in data if f'`{k}`' not in llms], [])
check('llms.txt describes every category',
      [c for c in data['categories'] if f'- **{c}**: ' not in llms], [])


# --- find_jobs -----------------------------------------------------------------------
# The search a student's assistant runs in a clone, over the same page rows.
def found(**filters):
    return [r['company'] for r in fj.search(data['rows'], today=TODAY, **filters)]


check('find_jobs skips closed rows', found(), ['Acme', 'Beta & Co', 'Gamma'])
check('find_jobs matches any of several types', found(types=('intern', 'newgrad')),
      ['Acme', 'Beta & Co'])
check('find_jobs reads --state and --remote as either', found(states=['TX'], remote=True),
      ['Acme', 'Beta & Co', 'Gamma'])
check('find_jobs --remote alone keeps remote rows', found(remote=True), ['Beta & Co'])
check('find_jobs drops clearance rows on request', found(no_clearance=True), ['Acme', 'Gamma'])
check('find_jobs matches a keyword at the start of a title word', found(keywords=['analy']),
      ['Beta & Co', 'Gamma'])
# Word starts only, so a search for "intern" skips "International".
check('find_jobs never matches a keyword mid-word', found(keywords=['tern']), [])
check('find_jobs matches a keyword in the category', found(keywords=['detection']),
      ['Acme', 'Beta & Co', 'Gamma'])
check('find_jobs --since counts back from today', found(since_days=4), ['Acme', 'Beta & Co'])
check('find_jobs matches part of a company name', found(companies=['gam']), ['Gamma'])
check('find_jobs resolves part of a category name',
      fj.resolve_categories(['soc', 'CLOUD'], data['categories']),
      ['SOC & Detection', 'Cloud & Infra Security', 'Cloud Engineering'])
check('find_jobs resolves codes and state names', fj.resolve_states(['va', 'New York']),
      ['VA', 'NY'])
for bad in (lambda: fj.resolve_categories(['nope'], data['categories']),
            lambda: fj.resolve_states(['XX']), lambda: fj.resolve_states(['Narnia'])):
    try:
        bad()
        check('find_jobs refuses a name it cannot resolve', 'accepted', 'ValueError')
    except ValueError:
        pass
# A title holding '|' split a delimited line into the wrong columns.
check('find_jobs prints the title whole on its own line',
      fj.format_row(bs.page_row(row(role='2027 | Americas | Summer Analyst'))).splitlines()[0],
      'Acme: 2027 | Americas | Summer Analyst')
out = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
    fj.main(['--json', '--limit', '0'], today=TODAY)
printed = json.loads(out.getvalue())
check('find_jobs --json prints open rows of the real listings.json',
      (len(printed) > 0, all(r['url'] and not r.get('closed') for r in printed)), (True, True))


# --- the Updated stamp -------------------------------------------------------------
# pages.yml rebuilds every six hours, and stamping the build's own date said
# the board was updated with no scrape behind it.
def generated_with(health_text):
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / 'listings.json'
        src.write_text(json.dumps(LISTINGS), encoding='utf-8')
        health = Path(tmp) / 'health.json'
        if health_text is not None:
            health.write_text(health_text, encoding='utf-8')
        out = Path(tmp) / '_site'
        bs.build(out, listings_file=src, src=ROOT / 'site', today=TODAY, health_file=health)
        return json.loads((out / 'listings.json').read_text(encoding='utf-8'))['generated']


check('the page is stamped with the last scrape in health.json',
      generated_with(json.dumps({'date': '2026-09-26', 'boards': 410, 'ok': 396})),
      '2026-09-26')
check('the page falls back to today without a readable health.json',
      [generated_with(text) for text in (None, '{"date": "2026-09', '[]', '{"date": 20260926}',
                                         '{"boards": 410}')],
      ['2026-09-28'] * 5)


def entries(xml_text):
    feed = ET.fromstring(xml_text)
    check('feed root is an Atom feed', feed.tag, f'{A}feed')
    for tag in ('id', 'title', 'updated', 'author'):
        check(f'feed has <{tag}>', feed.find(f'{A}{tag}') is not None, True)
    return feed, feed.findall(f'{A}entry')


feed, items = entries(first['feed.xml'])
check('feed.xml carries open rows only, newest first',
      [e.find(f'{A}title').text for e in items],
      ['Acme: Security Intern', 'Beta & Co: Cyber <Analyst> 🇺🇸', 'Gamma: SOC Analyst'])
check('feed updated is the newest date_added', feed.find(f'{A}updated').text,
      '2026-09-25T00:00:00Z')
entry = items[1]
check('entry id is a tag: URI from the stable id', entry.find(f'{A}id').text,
      f'{bs.TAG_AUTHORITY}:job:{data["rows"][1]["id"]}')
check('entry updated comes from date_added', entry.find(f'{A}updated').text,
      '2026-09-24T00:00:00Z')
check('entry links to the apply url', entry.find(f'{A}link').get('href'),
      'https://boards.greenhouse.io/acme/jobs/1')
content = entry.find(f'{A}content')
check('entry content is escaped html', content.get('type'), 'html')
for needle in ('Beta &amp; Co', 'Cyber &lt;Analyst&gt;', 'Arlington, VA; Remote (US)',
               'SOC &amp; Detection', 'New grad', '🇺🇸'):
    check(f'entry content names {needle!r}', needle in content.text, True)
for e in items:
    for tag in ('id', 'title', 'updated', 'link', 'content'):
        check(f'every entry has <{tag}>', e.find(f'{A}{tag}') is not None, True)

for kind, want in (('intern', ['Acme: Security Intern']),
                   ('newgrad', ['Beta & Co: Cyber <Analyst> 🇺🇸']),
                   ('earlycareer', ['Gamma: SOC Analyst'])):
    _, items = entries(first[f'feed-{kind}.xml'])
    check(f'feed-{kind}.xml carries its type only',
          [e.find(f'{A}title').text for e in items], want)

# The cap is checked on rows of its own: listings.json is a bot output, and a
# board under 50 open rows would have failed every PR with no code change.
MANY = [row(role=f'SOC Analyst {i}', url=f'https://boards.greenhouse.io/acme/jobs/{i}')
        for i in range(60)]
_, items = entries(bs.build_feed(bs.page_data(MANY, TODAY)['rows'])[1])
check('feed.xml caps at 50 entries', len(items), bs.FEED_SIZE)
check('feed entry ids are unique', len({e.find(f'{A}id').text for e in items}), len(items))
real_rows = bs.page_data(real, TODAY)['rows']
_, items = entries(bs.build_feed(real_rows)[1])
check('the real feed holds the newest open rows up to the cap', len(items),
      min(bs.FEED_SIZE, sum(not r.get('closed') for r in real_rows)))
check('real feed entry ids are unique', len({e.find(f'{A}id').text for e in items}), len(items))


# --- --out never overlaps the source ----------------------------------------------
# The build empties --out first: '--out site' deleted the page source and
# '--out .' the whole checkout. '--out site/preview' wrote the build into site/.
def build_into(root, out):
    saved = sys.argv, Path.cwd()
    sys.argv = ['build_site.py', '--out', out, '--today', TODAY.isoformat()]
    try:
        os.chdir(root)
        bs.main()
        return 'built'
    except SystemExit as e:
        return str(e.code).split(':')[0]
    finally:
        sys.argv = saved[0]
        os.chdir(saved[1])


with tempfile.TemporaryDirectory() as tmp:
    shutil.copytree(ROOT / 'site', Path(tmp) / 'site')
    (Path(tmp) / 'listings.json').write_text(json.dumps(LISTINGS), encoding='utf-8')
    files = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob('*'))
    refused = [build_into(tmp, out) for out in ('site', '.', 'site/..', tmp, 'site/preview')]
    check('--out refuses the page source, every folder above it and any inside it',
          refused, ['Refusing to build into site', 'Refusing to build into .',
                    'Refusing to build into site/..', f'Refusing to build into {tmp}',
                    'Refusing to build into site/preview'])
    check('a refused build leaves every file in place',
          sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob('*')), files)
    check('--out _site still builds', (build_into(tmp, '_site'),
                                       (Path(tmp) / '_site' / 'index.html').exists()),
          ('built', True))


# --- one bad row cannot break the feeds ----------------------------------------
HOSTILE = [
    row(company='Acme\x00', role='SOC\x1b[31m Analyst\x0b I', date_added='2026-09-27',
        url='javascript:alert(document.domain)'),
    row(company='Beta', role='Security Intern \ud800', type='intern', date_added='2026-09-26',
        category='SOC & Detection\x7f', url='data:text/html,<script>alert(1)</script>'),
    row(company='Gamma', role='Cyber Analyst I', date_added='2026-09-25',
        url='https://gamma.example/jobs/1'),
]
with tempfile.TemporaryDirectory() as tmp:
    src = Path(tmp) / 'listings.json'
    src.write_text(json.dumps(HOSTILE), encoding='utf-8')
    out = Path(tmp) / '_site'
    bs.build(out, listings_file=src, src=ROOT / 'site', today=TODAY)
    feed_text = (out / 'feed.xml').read_text(encoding='utf-8')
    page = json.loads((out / 'listings.json').read_text(encoding='utf-8'))
_, items = entries(feed_text)
check('a feed with control characters and a lone surrogate still parses',
      [e.find(f'{A}title').text for e in items],
      ['Acme: SOC[31m Analyst I', 'Beta: Security Intern', 'Gamma: Cyber Analyst I'])
check('a feed links only to http(s) urls, else to the board',
      [e.find(f'{A}link').get('href') for e in items],
      [bs.SITE_URL, bs.SITE_URL, 'https://gamma.example/jobs/1'])
check('a feed category drops a DEL', items[1].find(f'{A}category').get('term'),
      'SOC & Detection')
check('the page data drops the same characters',
      [(r['company'], r['role']) for r in page['rows']],
      [('Acme', 'SOC[31m Analyst I'), ('Beta', 'Security Intern'),
       ('Gamma', 'Cyber Analyst I')])

# A browser opens jobs-crowdstrike.example; urlsplit sees boards.greenhouse.io.
SPOOF = 'https://jobs-crowdstrike.example\\@boards.greenhouse.io/crowdstrike/jobs/7012345'
_, items = entries(bs.build_feed([bs.page_row(row(url=SPOOF))])[1])
check('a feed never links to a url holding a backslash',
      items[0].find(f'{A}link').get('href'), bs.SITE_URL)
check('the feed link rule needs a host and takes any case',
      [bool(bs.HTTP_URL_RE.match(u)) for u in ('https://', 'HTTPS://acme.example/jobs/1')],
      [False, True])


if failures:
    print(f'\n{failures} site test(s) failed')
    sys.exit(1)
print('All site tests passed')
