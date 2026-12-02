"""Own-site RAP PDF acquisition and deterministic, page-cited document rules."""
from collections import Counter
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from urllib import error, request, robotparser
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

# Database and parser imports stay lazy: `fetch` must also run in the collectors' venv,
# which has the stealth browser but not SQLAlchemy/defusedxml.


def text(sql):
    from sqlalchemy import text as sql_text
    return sql_text(sql)


PARSER_REVISION = 'rap-rules-11'
USER_AGENT = 'IllouraResearchBot/1.0 (internal research; respects robots.txt)'
MAX_BYTES = 150 * 1024 * 1024   # artwork-heavy plans exceed 40 MB (City of Fremantle)
BLOCKED_HOST = 'reconciliation.my.salesforce.com'
MONTH = (r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?'
         r'|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?(?![a-z])')
YEAR = r'(?:19|20)\d{2}'
TIMELINE = re.compile(r'\b(?:\d{1,2}\s+)?' + MONTH + r'(?:\s*(?:,|and|[-\u2013\u2014])\s*(?:\d{1,2}\s+)?' + MONTH + r')*\s*,?\s*' + YEAR + r'(?:\s*[,/-]\s*(?:' + MONTH + r'\s*)?' + YEAR + r')*', re.I)
# Several date lines in a row (e.g. "December 2025 March, June 2026 ...") form one timeline.
MORE_TIMELINE = re.compile(r'[\s,;]*(?:' + TIMELINE.pattern + r')', re.I)
CADENCE = re.compile(r'^\w+\s+(?:quarterly|annually|monthly|bi-?annually|biannually|ongoing)$', re.I)
# "30-Sep-28" (ANZ): day, month and two-digit year.
SHORT_DATE = re.compile(r'\b\d{1,2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{2}\b(?:\s+\d{1,2}-(?:Jan|Feb|Mar|Apr'
                        r'|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{2}\b)*', re.I)
QUARTER = re.compile(r'\b[1-4](?:st|nd|rd|th)\s+quarter\s+' + YEAR + r'(?:\s*[-\u2013\u2014]\s*(?:[1-4](?:st|nd|rd|th)\s+quarter\s+)?(?:' + YEAR + r'|ongoing))?', re.I)
# "June (annually)" (Horizon Power): a month with a cadence and no year.
MONTH_CADENCE = re.compile(r'\b' + MONTH + r'\s*\((?:annually|ongoing|quarterly|bi-?annually|yearly|each year)\)', re.I)
# Case-sensitive: deliverables start with a capital; wrapped lines ("support improved ...") continue.
VERB = re.compile(r'^(?:Allocate|Maintain|Work|Increase|Develop|Implement|Investigate|Continue|Support|Ensure|Engage|Review|Establish|Promote|Provide|Report|Train|Build|Communicate|Create|Participate|Organise|Organize|Conduct|Identify|Register|Meet|Embed|Source|Commit|Encourage|Celebrate|Raise|Explore|Consult|Include|Measure|Appoint|Define|Demonstrate|Improve|Share|Recognise|Recognize|Partner|Collaborate|Monitor|Update|Submit|Complete|Deliver|Achieve|Publish|Hold|Host|Distribute|Circulate|Scope|Undertake|Facilitate|Invest|Grow|Offer|Attend|Display|Acknowledge|Seek|Strengthen|Expand|Introduce|Launch|Design|Co-design|Set|Track|Assess|Audit|Run|Sponsor|Fund|Advocate|Leverage|Plan|Prioritise|Prioritize|Procure|Purchase|Spend|Recruit|Retain|Mentor|Educate|Contact|Reach|Form|Convene|Nominate|Revise|Refresh|Renew'
                  r'|Aim|Target|Employ|Hire|Lift|Double|Utilise|Utilize|Use|Enter|Award|Attract|Exceed|Sustain|Invite'
                  r'|Place|Remain|Foster|Enhance|Enable|Pursue|Consolidate)\b')
# "ED6. Achieve ..." (BHP): a letter-coded action number, always with its dot.
# Rules-9: "e) Achieve ..." (SA Treasury) and three-digit action numbers with a decimal ("123.6 Commit ...", City of
# Adelaide) number rows too. Rules-10: so do plain three-digit action numbers ("104. Maintain ...", CSIRO).
NUMBERED = re.compile(r'^(?:[A-Z]{2,3}\d{1,2}(?:\.\d{1,2})*\.\s+|\d{1,2}(?:\.\d{1,2})*\.?\s+|\d{3}(?:\.\d{1,2})+\.?\s+'
                      r'|\d{3}\.\s+(?=[A-Z])|[a-z]\)\s+)(?=\S)')
# "Annually review and implement ...", "Proactively increase ..." (KPMG, Australia Post): an adverb before the verb.
ADVERB = re.compile(r'^(?:Annually|Quarterly|Biannually|Regularly|Continually|Continuously|Actively|Proactively|Formally'
                    r'|Publicly|Jointly|Collectively|Progressively|Periodically)\s+(?=[a-z])')


# Rules-9: deliverables that open with their subject instead of a verb ("Annual procurement expenditure for ... to be set
# at a minimum of $500,000 per annum", NRL; "Finance will work towards ...").
NOUN_START = re.compile(r'^(?:(?:Annual|Yearly)\s+(?:procurement|spend|expenditure|target)\b|(?:In line|In accordance|Consistent)'
                        r'\s+with\b'
                        r"|[A-Z][\w&'’ -]{1,40}?\s+will\s+(?:aim|work|commit|continue|achieve|increase|maintain|seek|strive)\b)")


def verb_start(text):
    """A deliverable's opening verb, also after an adverb."""
    adverb = ADVERB.match(text)
    return bool(VERB.match(text) or adverb and VERB.match(text[adverb.end()].upper() + text[adverb.end() + 1:])
                or NOUN_START.match(text))
ACTION_TITLE = re.compile(r'^Action\s+\d+\s*:')   # an action heading, never a deliverable
# "4.2.2 Maintain ..." (City of Melbourne), "123.6 Commit ..." and "e) Achieve ..." start a new row (rules-9).
SUB_NUMBERED = re.compile(r'^(?:(?:\d{1,2}|\d{3}(?=\.))(?:\.\d{1,2}){1,3}\.?\s+\S|[a-z]\)\s+[A-Z])')
TABLE_HEADER = re.compile(r'Action\s+Deliverable|Deliverables?\s+(?:Timelines?|Timeframes?)|(?:Timelines?|Timeframes?)\s+Responsib'
                          r'|Responsib\w*(?:\s+persons?)?\s+(?:Timelines?|Timeframes?)|Success is demonstrated|^Action\s+\d+:'
                          r'|commitment\s+Target\s+Timeline|(?:Timelines?|Timeframes?)\s+(?:\S+\s+){1,2}responsib'
                          # Rules-9: "Commitment Timeline" (Wesfarmers); "Theme Outcome Task Responsibility" over
                          # "Deliverables 2026 Deliverables 2027 ..." (Department of Finance).
                          r'|^Commitments?\s+(?:Timelines?|Timeframes?)\s*$|Outcome\s+Task\s+Responsib'
                          r'|Deliverables\s+(?:19|20)\d{2}\s+Deliverables', re.I | re.M)
PHONE = re.compile(r'(?<![\w(])(?:\+61[ ()\d-]{8,18}\d|\(?0[2-478]\)?(?:[ -]*\d){8})(?!\d)')
PERSON = r"[A-Z][a-zA-Z'\u2019-]+(?: [A-Z][a-zA-Z'\u2019-]+){1,3}"
# Complete words that end in a ligature: never glue them to the next word ("staff awareness").
LIGATURE_WORDS = {'staff', 'off', 'stuff', 'tariff', 'cliff', 'sheriff', 'bluff', 'plaintiff', 'cuff', 'puff', 'scoff', 'handoff',
                  'kickoff', 'cutoff', 'layoff', 'payoff', 'signoff', 'takeoff', 'tradeoff', 'playoff', 'wifi', 'hifi'}


def _ligature_join(m):
    word = unicodedata.normalize('NFKC', m[1]).lower()
    return m[0] if word.rsplit('-', 1)[-1] in LIGATURE_WORDS else m[1]


def normalise(value):
    value = value.replace('\t', ' ')
    # PDF fonts split after ligature glyphs, and sometimes emit expanded fi/fl/ff.
    value = re.sub(r'([\w-]*[\ufb00-\ufb06]) +(?=[a-z])', _ligature_join, value)
    value = re.sub(r'([A-Za-z-]*[A-Za-z](?:ffi|ffl|fi|fl)) +(?=[a-z])', _ligature_join, value)
    value = re.sub(r'\b(ffi|ffl|fi|fl) +(?=[a-z])', r'\1', value)
    value = re.sub(r'\b(eff|diff|aff|suff) +(?=[a-z])', r'\1', value)
    value = re.sub(r'\b(off) +(?=(?:er|ers|ered|ering|ice|ices|icer|icers|icial|icially|ence|ences|ensive)\b)', r'\1', value)
    value = unicodedata.normalize('NFKC', value)
    return '\n'.join(re.sub(r'[^\S\n]+', ' ', line).strip() for line in value.splitlines())


OCR_DPI = 200
OCR_MAX_PAGES = 120
OCR_STEP_TIMEOUT = 180


def ocr_tools():
    """Poppler's pdftoppm renders pages, Tesseract reads them (Ubuntu: poppler-utils, tesseract-ocr)."""
    return bool(shutil.which('pdftoppm') and shutil.which('tesseract'))


def scanned(texts):
    """Most pages have no text layer: a plan printed and scanned (Barwon Water, Gowrie SA)."""
    return bool(texts) and sum(len(t) < 40 for t in texts) * 2 >= len(texts) and sum(map(len, texts)) < 120 * len(texts)


PLAIN_LETTERS = frozenset('abcdefghijklmnopqrstuvwxyzéèêëáàâäíìîïóòôöúùûüç')


def garbled(text):
    """Rules-11. A page whose font maps glyphs to the wrong characters ("ĺıñūëť" for "conduct", YFS): most of its letters
    fall outside the Latin alphabet, or are control characters. Such pages are read by OCR like scanned ones."""
    letters = [c for c in text if c.isalpha() or ('\x00' < c < ' ' and c not in '\n\r\t') or '\x7f' <= c <= '\x9f']
    if len(letters) < 200:
        return False
    return sum(c.lower() not in PLAIN_LETTERS for c in letters) >= 0.3 * len(letters)


def pdf_page_count(pdf_path, run=None):
    run = run or subprocess.run   # looked up at call time (a default bound at definition ignores patches)
    out = run(['pdfinfo', str(pdf_path)], capture_output=True, text=True, timeout=OCR_STEP_TIMEOUT).stdout
    found = re.search(r'^Pages:\s+(\d+)', out, re.M)
    return int(found[1]) if found else 0


def rewrite_pdf(pdf_path, work):
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter()
    for p in PdfReader(pdf_path).pages:
        writer.add_page(p)
    target = Path(work) / 'rewritten.pdf'
    with open(target, 'wb') as stream:
        writer.write(stream)
    return str(target)


def ocr_texts(pdf_path, texts=None, run=None):
    """Text for each page; pages that already carry text keep it, the rest are rendered and read by OCR."""
    run = run or subprocess.run
    count = len(texts) if texts else pdf_page_count(pdf_path, run)
    result = list(texts or [''] * count)
    with tempfile.TemporaryDirectory(prefix='rap-ocr-') as work:
        source = str(pdf_path)
        for number in range(1, min(count, OCR_MAX_PAGES) + 1):
            if len(result[number - 1]) >= 40:
                continue
            image = Path(work) / ('p%d' % number)
            render = lambda pdf: run(['pdftoppm', '-r', str(OCR_DPI), '-gray', '-png', '-singlefile', '-f', str(number), '-l',
                                      str(number), pdf, str(image)], check=True, capture_output=True, timeout=OCR_STEP_TIMEOUT)
            try:
                render(source)
            except subprocess.CalledProcessError:
                if source != str(pdf_path):
                    raise
                # Poppler refuses some damaged files that pypdf still opens (Gowrie SA: no trailer): render a clean copy.
                source = rewrite_pdf(pdf_path, work)
                render(source)
            read = run(['tesseract', str(image) + '.png', 'stdout', '-l', 'eng', '--psm', '3'],
                       check=True, capture_output=True, text=True, timeout=OCR_STEP_TIMEOUT)
            result[number - 1] = normalise(read.stdout or '')
    return result


def page_texts(pdf_path, ocr=True):
    from pypdf import PdfReader
    try:
        reader_pages = PdfReader(pdf_path).pages
        texts = []
        for p in reader_pages:
            # One oversized page (pypdf LimitReachedError, Main Roads WA / NRMA) must not lose the whole plan.
            try:
                texts.append(normalise(p.extract_text() or ''))
            except Exception:
                texts.append('')
    except Exception:
        # pypdf cannot open the file at all (KPMG): OCR may still render it, else the document stays unreadable.
        if not (ocr and ocr_tools()):
            raise
        return ocr_texts(pdf_path)
    # Rules-11: pages with a garbled text layer are blanked so OCR reads them too; the other pages keep their text.
    flagged = [garbled(t) for t in texts]
    if ocr and (scanned(texts) or any(flagged)) and ocr_tools():
        try:
            read = ocr_texts(pdf_path, ['' if g else t for g, t in zip(flagged, texts)])
        except Exception:
            return texts
        # OCR does not always read a styled table header, but a garbled page's text layer can still carry it in plain
        # letters ("Action Deliverable Timeline Responsibility", YFS): keep it, so the page is read as an action table.
        for i, g in enumerate(flagged):
            header = g and next((l for l in texts[i].splitlines() if TABLE_HEADER.search(l)), None)
            if header and not TABLE_HEADER.search(read[i]):
                read[i] = header + '\n' + read[i]
        return read
    return texts


def domain(host):
    """Conservative own-site boundary for common publisher domains, no PSL network lookup.

    Unknown country-code structures permit the exact host and its children only.
    This deliberately loses some sibling-domain coverage rather than crossing tenants.
    """
    host = (host or '').lower().rstrip('.')
    parts = host.split('.')
    if len(parts) < 2:
        return host
    if '.'.join(parts[-2:]) in {'com.au','org.au','net.au','gov.au','edu.au','asn.au','id.au','co.uk','org.uk','gov.uk','ac.uk','co.nz','org.nz','govt.nz','ac.nz'}:
        return '.'.join(parts[-3:])
    if len(parts[-1]) == 2 and len(parts) > 2:
        return host.removeprefix('www.')
    # Shared hosting suffixes must never make two tenants the same organisation.
    if '.'.join(parts[-2:]) in {'github.io','pages.dev','wordpress.com','blogspot.com','azurewebsites.net','appspot.com','cloudfront.net'}:
        return '.'.join(parts[-3:])
    return '.'.join(parts[-2:])


def own_site(url, base):
    host, origin = urlsplit(url).hostname or '', urlsplit(base).hostname or ''
    boundary = domain(origin)
    return host == boundary or host.endswith('.' + boundary)


def secure_url(url):
    p = urlsplit(url)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.port not in (None,80,443):
        raise ValueError('invalid URL')
    return urlunsplit(('https', p.hostname.lower().rstrip('.'), p.path or '/', p.query, ''))


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.links = []; self.href = None; self.label = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.href = dict(attrs).get('href'); self.label = []

    def handle_data(self, data):
        if self.href is not None:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.href is not None:
            self.links.append((self.href, ' '.join(self.label))); self.href = None


RAP_WORDS = re.compile(r'reconciliation|(?<![a-z])rap(?![a-z])', re.I)
# CMS download routes that serve PDFs without a .pdf path (Sitecore/Umbraco /media/<id>, Contentful assets).
DOWNLOAD_PATH = re.compile(r'/download\b|/ctfassets/|/media/\d+|/getmedia/|/-/media/', re.I)


def discover_links(html, base_url):
    parser = Links(); parser.feed(html)
    title = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
    # A page that is itself about the RAP: its PDFs are candidates even when the link text is just "Download".
    rap_page = bool(RAP_WORDS.search(urlsplit(base_url).path) or (title and RAP_WORDS.search(title[1])))
    links = {}
    for href, label in parser.links:
        try:
            url = secure_url(urljoin(base_url, href))
        except ValueError:
            continue
        path = urlsplit(url).path.lower()
        named = bool(RAP_WORDS.search(href + ' ' + label))
        if own_site(url, base_url) and ((path.endswith('.pdf') and (named or rap_page)) or (DOWNLOAD_PATH.search(path) and named)):
            links[url] = links.get(url, False) or named
    # RAP-named links first, then newest-looking.
    return sorted(links, key=lambda u: (links[u], max(re.findall(YEAR, u), default=''), u), reverse=True)[:3]


# A bot wall served in place of robots.txt is not "no rules".
CHALLENGE = re.compile(r'captcha|security verification|verify you are (?:a )?human|access denied|attention required'
                       r'|just a moment|enable javascript and cookies|request unsuccessful|incapsula|perimeterx|cf-chl', re.I)


class HTTPClient:
    """Small streaming urllib adapter. Redirects are handled explicitly after policy checks."""
    def get(self, url, **kwargs):
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        try:
            response = request.build_opener(NoRedirect).open(
                request.Request(url, headers={'User-Agent': USER_AGENT}), timeout=120)
        except error.HTTPError as exc:
            response = exc
        response.status_code = response.code
        response.iter_content = lambda size: iter(lambda: response.read(size), b'')
        return response


# Standing rule: no stealth on QLD, WA or data.gov.au; those hosts keep the plain transport only.
NO_STEALTH = ('qld.gov.au', 'wa.gov.au', 'data.gov.au')


def stealth_allowed(url):
    host = (urlsplit(url).hostname or '').lower()
    return not any(host == d or host.endswith('.' + d) for d in NO_STEALTH)


class Headers(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)


class BrowserResponse:
    def __init__(self, status, headers, payload, url):
        self.status_code = status; self.headers = Headers({k.lower(): v for k, v in headers.items()})
        self.payload = payload; self.url = url

    def iter_content(self, size):
        for start in range(0, len(self.payload), size):
            yield self.payload[start:start + size]

    def close(self):
        pass


class BrowserClient:
    """Stealth Chromium fallback, initialised like the browser collectors (undetected_playwright).

    Only used after the plain transport was refused. Policy stays in fetch(): robots.txt for
    every URL (including where a navigation lands), blocked host, own-site boundary, size cap.
    """
    def __init__(self):
        self.playwright = self.browser = self.context = None

    def start(self):
        from playwright.sync_api import sync_playwright
        from undetected_playwright import stealth_sync
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=True)
        self.context = self.browser.new_context(accept_downloads=True)
        stealth_sync(self.context)

        def route(r):
            host = (urlsplit(r.request.url).hostname or '').lower()
            # Never contact the robots-blocked host, even as a subresource; skip heavy media.
            if host == BLOCKED_HOST or host.endswith('.' + BLOCKED_HOST) or r.request.resource_type in ('image','media','font'):
                return r.abort()
            return r.continue_()
        self.context.route('**/*', route)

    def get(self, url, **kwargs):
        if self.context is None:
            self.start()
        if urlsplit(url).path.endswith('/robots.txt'):
            r = self.context.request.get(url, max_redirects=0, timeout=120000, fail_on_status_code=False)
            return BrowserResponse(r.status, r.headers, r.body(), url)
        page = self.context.new_page(); downloads = []
        page.on('download', lambda d: downloads.append(d))   # Playwright needs a Python callable
        try:
            response = self.navigate(page, url, downloads)
            if response is not None and response.status in (403, 429, 503) and not downloads:
                page.wait_for_timeout(8000)   # interstitial check pages finish, then retry once
                if not downloads:
                    response = self.navigate(page, url, downloads)
            if downloads:
                path = downloads[0].path()
                size = os.path.getsize(path)
                if size > MAX_BYTES:
                    return BrowserResponse(200, {'Content-Length': str(size)}, b'', downloads[0].url)
                return BrowserResponse(200, {'Content-Type': 'application/pdf'}, Path(path).read_bytes(), downloads[0].url)
            if response is None:
                raise RuntimeError('navigation failed')
            content_type = response.headers.get('content-type', '')
            payload = page.content().encode() if 'html' in content_type else response.body()
            return BrowserResponse(response.status, {'Content-Type': content_type}, payload, page.url)
        finally:
            page.close()

    @staticmethod
    def navigate(page, url, downloads):
        try:
            return page.goto(url, wait_until='load', timeout=120000)
        except Exception:
            # A PDF navigation raises "Download is starting"; wait for the download event.
            if not downloads:
                try:
                    downloads.append(page.wait_for_event('download', timeout=15000))
                except Exception:
                    pass
            return None

    def close(self):
        for item in (self.context, self.browser):
            try:
                item and item.close()
            except Exception:
                pass
        if self.playwright:
            self.playwright.stop()
        self.playwright = self.browser = self.context = None


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def private_write(path, body):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(body)
    os.chmod(path, 0o600)


def insert(conn, table, row):
    columns = list(row)
    conn.execute(text('INSERT INTO market.' + table + ' (' + ','.join(columns) + ') VALUES (' +
                      ','.join(':' + c for c in columns) + ')'), row)


def needs_browser(rows):
    """Retry with the stealth browser only when the plain transport was refused or saw no PDF."""
    if not rows or not stealth_allowed(rows[0]['url']):
        return False
    if any(r['status'] in ('downloaded','duplicate','blocked_host','too_large') for r in rows):
        return False
    # A robots.txt rule is final; only an unreachable robots.txt (e.g. a bot wall) is retried.
    if any(r['status'] == 'robots_disallowed' and r.get('detail') != 'robots_unavailable' for r in rows):
        return False
    # Some sites answer automated clients with 404 for files that exist; only 410 (gone) is final.
    return not (rows[0]['status'] == 'http_error' and rows[0]['http_status'] == 410)


def fetch(candidates, data_root, client=None, *, clock=time.monotonic, sleeper=time.sleep, engine=None, browser=None):
    """Return and retain an audit row for every candidate/discovered-PDF attempt.

    Injectable client implements get(url, headers, timeout, stream, allow_redirects),
    returning status_code, headers, iter_content(size), close() and optionally url (where
    the request landed). The plain client never follows redirects. `browser` (BrowserClient)
    is a second pass for candidates the plain transport could not get; same policy checks.
    """
    active = {'client': client or HTTPClient()}
    root = Path(data_root) / 'raw' / 'rap_documents'
    # Only the RAP folders are made private; the shared raw/ folder keeps its permissions.
    (Path(data_root) / 'raw').mkdir(parents=True, exist_ok=True)
    private_dir(root); private_dir(root / 'fetches')
    robots = {}; last = {}; attempts = []

    def get(url):
        host = urlsplit(url).hostname
        if host in last:
            delay = 2 - (clock() - last[host])
            if delay > 0:
                sleeper(delay)
        last[host] = clock()
        return active['client'].get(url, headers={'User-Agent': USER_AGENT}, timeout=120, stream=True, allow_redirects=False)

    def body(response, cap):
        data = bytearray()
        try:
            length = response.headers.get('Content-Length', '')
            if length.isdigit() and int(length) > cap:
                raise OverflowError()
            for chunk in response.iter_content(65536):
                if len(data) + len(chunk) > cap:
                    raise OverflowError()
                data.extend(chunk)
            return bytes(data)
        finally:
            response.close()

    def robots_response(origin):
        # RFC 9309: follow at least five redirects (e.g. apex -> www) before deciding.
        url = origin + '/robots.txt'
        for _ in range(6):
            response = get(url)
            if response.status_code not in (301,302,303,307,308):
                return response
            location = response.headers.get('Location', ''); response.close()
            url = secure_url(urljoin(url, location))
            if urlsplit(url).hostname == BLOCKED_HOST:
                raise ValueError('blocked host')
        raise ValueError('robots redirect limit')

    def allowed(url):
        p = urlsplit(url); origin = 'https://' + p.netloc
        if origin not in robots:
            try:
                response = robots_response(origin)
            except Exception:
                robots[origin] = False
                return False
            code = response.status_code
            if code in (404, 410):
                response.close(); robots[origin] = True
            elif code == 200:
                try:
                    content_type = response.headers.get('Content-Type', '').lower()
                    rules = body(response, 1024 * 1024).decode('utf-8', errors='replace')
                    html = 'html' in content_type or re.search(r'<(?:!doctype|html|body)\b', rules[:4000], re.I)
                    if html and CHALLENGE.search(rules[:20000]):
                        raise ValueError('bot wall instead of robots.txt')
                    # RFC 9309: lines that are not rules are ignored, so a page without any rules (e.g. an HTML
                    # error page served for /robots.txt) places no restriction. Real rules are always honoured.
                    parser = robotparser.RobotFileParser(); parser.parse(rules.splitlines()); robots[origin] = parser
                except Exception:
                    robots[origin] = False
            else:
                response.close(); robots[origin] = False
        policy = robots[origin]
        return policy if isinstance(policy, bool) else policy.can_fetch(USER_AGENT, url)

    def attempt(candidate, landing=True):
        row = dict(id=str(uuid4()),record_key=candidate['record_key'],organisation=candidate['organisation'],
                   url=candidate['url'],final_url=None,status='error',http_status=None,bytes=None,
                   sha256=None,robots_allowed=None,found_via=candidate.get('found_via'),detail=None)
        links = []
        try:
            url = secure_url(candidate['url'])
            for _ in range(6):
                row['final_url'] = url
                host = urlsplit(url).hostname
                if host == BLOCKED_HOST or host.endswith('.' + BLOCKED_HOST):
                    row.update(status='blocked_host',robots_allowed=None); break
                if not allowed(url):
                    unavailable = robots.get('https://' + urlsplit(url).netloc) is False
                    row.update(status='robots_disallowed',robots_allowed=False,
                               detail='robots_unavailable' if unavailable else 'robots_rule'); break
                row['robots_allowed'] = True
                response = get(url); code = response.status_code; row['http_status'] = code
                landed = getattr(response, 'url', None)
                if code == 200 and landed and secure_url(landed) != url:
                    # The browser follows redirects itself: apply the same checks where it landed.
                    landed = secure_url(landed); row['final_url'] = landed
                    if not own_site(landed, candidate['url']):
                        response.close(); row.update(status='error',detail='cross_site_redirect'); break
                    if not allowed(landed):
                        response.close(); row.update(status='robots_disallowed',robots_allowed=False,detail='robots_rule'); break
                if code in (301,302,303,307,308):
                    location = response.headers.get('Location', ''); response.close()
                    next_url = secure_url(urljoin(url, location))
                    if urlsplit(next_url).hostname == BLOCKED_HOST:
                        url = next_url; continue
                    if not own_site(next_url, candidate['url']):
                        row.update(status='error',detail='cross_site_redirect'); break
                    url = next_url; continue
                if code != 200:
                    response.close(); row['status'] = 'http_error'; break
                content_type = response.headers.get('Content-Type','').lower()
                payload = body(response, MAX_BYTES); row['bytes'] = len(payload)
                if not payload.startswith(b'%PDF'):
                    row['status'] = 'not_pdf'
                    if landing and ('html' in content_type or payload.lstrip().lower().startswith((b'<!doctype html',b'<html'))):
                        links = discover_links(payload.decode('utf-8',errors='replace'), url)
                        row['detail'] = 'landing_page'
                    break
                sha = hashlib.sha256(payload).hexdigest(); row['sha256'] = sha
                path = root / (sha + '.pdf')
                if path.exists():
                    row['status'] = 'duplicate'
                else:
                    private_write(path, payload); row['status'] = 'downloaded'
                break
            else:
                row['detail'] = 'redirect_limit'
        except OverflowError:
            row['status'] = 'too_large'
        except Exception:
            # Do not copy transport exceptions (which can contain credentials) into logs.
            row.update(status='error',detail='request_or_robots_error')
        row['fetched_at'] = datetime.now(timezone.utc).isoformat()
        private_write(root / 'fetches' / (row['id'] + '.json'), json.dumps(row).encode())
        if engine is not None:
            with engine.begin() as conn:
                insert(conn, 'rap_document_fetches', row)
        attempts.append(row)
        via = row['final_url'] if active['client'] is not browser else 'stealth_browser ' + str(row['final_url'])
        for link in links:
            attempt(dict(candidate,url=link,found_via=via), False)

    if isinstance(candidates, (str, Path)):
        with open(candidates, encoding='utf-8-sig', newline='') as stream:
            candidates = list(csv.DictReader(stream))
    retry = []
    for candidate in candidates:
        if not (candidate.get('url') or '').strip():
            continue
        start = len(attempts); attempt(candidate)
        if browser is not None and needs_browser(attempts[start:]):
            retry.append(candidate)
    if retry:
        # Fresh robots decisions through the browser; per-host spacing carries over.
        active['client'] = browser; robots.clear()
        try:
            for candidate in retry:
                attempt(dict(candidate,found_via='stealth_browser'))
        finally:
            browser.close()
    return dict(attempts=attempts,counts=dict(Counter(r['status'] for r in attempts)),browser_retries=len(retry))


# "July 2024 to June 2027", "2025-28", "1 January 2025 > December 2027" (NWRH), "FY26-28" (CommBank).
# "1 July 2023 \u2013 30 June 2027" (BHP): the "30" is a day, not a two-digit year.
PERIOD = re.compile(r'\b((?:' + MONTH + r'\s+)?' + YEAR + r'\s*(?:[-\u2013\u2014>]|to)\s*(?:\d{1,2}\s+(?=' + MONTH + r'))?(?:' + MONTH
                    + r'\s+)?(?:' + YEAR + r'|\d{2}\b(?!\s+' + MONTH + r'))'
                    r'|FY\s?\d{2}\s*[-\u2013\u2014]\s*(?:FY\s?)?\d{2}\b)', re.I)


def detect_period(pages, expected=None):
    """The plan period stated on the first pages (some plans state it only on an inner page: CommBank, NRMA).
    Covers can show the previous plan's period first (CatholicCare NT) and history pages list past plans (CommBank),
    so when the directory period is known, the first stated period that overlaps it wins."""
    found = [m[1] for page in pages[:8] for m in PERIOD.finditer(' '.join(page.split()))]
    want = years(expected)
    for period in found if want else ():
        if years(period) & want:
            return period
    return found[0] if found else None


def years(value):
    fy = re.fullmatch(r'FY\s?(\d{2})\s*[-\u2013\u2014]\s*(?:FY\s?)?(\d{2})', (value or '').strip(), re.I)
    if fy:
        return set(range(2000 + int(fy[1]), 2000 + int(fy[2]) + 1))
    found = [int(y) for y in re.findall(YEAR, value or '')]
    short = re.search(r'(?:19|20)\d{2}\s*[-\u2013\u2014]\s*(\d{2})\b(?!\s+' + MONTH + r')', value or '', re.I)
    if short and found:
        found.append(found[0] // 100 * 100 + int(short[1]))
    return set(range(min(found), max(found)+1)) if found else set()


SUPPLY_NATION_MEMBERSHIP = re.compile(r'membership|\bmembers? of supply nation|\bas a member\b|\bbecome a member\b', re.I)
# "Annually review potential for Supply Nation membership" (ac.care) is not a commitment to hold it either (rules-8).
# Rules-10: "Investigate and maintain Supply Nation membership" (Anglicare WA) does commit to keeping it.
NOT_YET = re.compile(r'^(?:continue to\s+)?(?:(?:annually\s+)?(?:investigate|explore|consider|scope|research|assess)\b'
                     r'(?!\s+and\s+(?:maintain|renew|retain|hold|keep)\b)'
                     r'|(?:annually\s+)?review\s+(?:the\s+)?(?:potential|feasibility|need|benefits?|value|options?)\b)', re.I)
SPEND_CONTEXT = re.compile(r'spend|procur|purchas|supplier|business|contract|goods and services', re.I)
PROCUREMENT_STRATEGY = re.compile(r'procurement\b[^.;]{0,40}?\b(?:strateg(?:y|ies)|polic(?:y|ies)|plans?|guidance|guidelines'
                                  r'|guideline|framework|practices)\b', re.I)


def category(deliverable):
    s = deliverable.lower()
    # Supply Nation membership: a commitment to hold or keep it, not one to investigate it (rules-7, 1 Dec spot check).
    if 'supply nation' in s and SUPPLY_NATION_MEMBERSHIP.search(s) and not NOT_YET.match(s):
        return 'supply_nation'
    if PROCUREMENT_STRATEGY.search(s) and not re.search(r'\$|\d\s*%', s):
        return 'procurement_strategy'
    # A dollar figure alone (a scholarship, a sponsorship) is not procurement (rules-7).
    if re.search(r'\bspend|\bexpenditure|\bpurchas|procurement target', s) or ('$' in s and SPEND_CONTEXT.search(s)):
        return 'procurement'
    if re.search(r'(?:commercial|supplier|business) relationships|relationships with.*(?:business|supplier)|supplier diversity', s):
        return 'supplier_relationships'
    if (re.search(r'cultural (?:learning|training|education|capability|competency|induction)|cross.cultural|cultural awareness', s)
            and not re.search(r'employ|recruit|retention', s)):
        return 'other'
    # Training / attendance items mention employees but are not employment commitments.
    if (re.search(r'\b(?:training|workshops?|attendance|induction|e-?learning)\b', s)
            and not re.search(r'recruit|retention|\bretain|employment|\bfte\b|traineeship|internship|apprentic|\bpositions?\b|career|\bhir(?:e|es|ing)\b', s)):
        return 'other'
    # "staff" alone (e.g. "circulate resources to all staff") is not an employment commitment; "intern" != "internal".
    if re.search(r'employ|recruit|retention|\bretain|\bfte\b|trainee|\binterns?\b|internship|apprentic|\bpositions?\b|workforce'
                 r'|talent|career|\bhir(?:e|es|ing)\b|staff base|\bcadet|\bgraduates?\b|placements?\b|representation'
                 r'|proportion of [^.]{0,40}(?:staff|employees)|(?:first nations|aboriginal|indigenous|islander)\s+'
                 r'(?:staff|employees|people employed|workforce|talent|team members)', s):   # team members: ASIC (rules-10)
        return 'employment'
    if 'supply nation' in s and re.search(r'certif', s):
        return 'supply_nation'
    if PROCUREMENT_STRATEGY.search(s):
        return 'procurement_strategy'
    if re.search(r'procurement|contracting|supplier', s):
        return 'procurement'
    return 'other'


NUMBER_WORDS = {w: str(i) for i, w in enumerate('zero one two three four five six seven eight nine ten eleven twelve thirteen '
                                                 'fourteen fifteen sixteen seventeen eighteen nineteen twenty'.split())}
NUMBER_WORDS.update(thirty='30', forty='40', fifty='50', sixty='60', seventy='70', eighty='80', ninety='90', hundred='100')
BUSINESS_UNITS = {'businesses', 'business', 'suppliers', 'supplier', 'organisations', 'organizations', 'enterprises', 'partners',
                  'vendors', 'companies', 'providers', 'contractors', 'relationships', 'contracts'}
GROWTH = re.compile(r'^\s*(?:year[- ]on[- ]year|each year|every year|per year|per annum|a year|annual(?:ly)?\s+(?:growth|increase))', re.I)


def numbers(text):
    """The deliverable with numbers in one form for matching only (the stored quote keeps the plan's words):
    '10 per cent'/'10 percent'/'10% percent' -> '10%', 'three' -> '3', 'ten (10)' -> '10', '40 plus'/'40+' -> '40',
    '20 million dollars' -> '$20 million'."""
    s = re.sub(r'\b(' + '|'.join(NUMBER_WORDS) + r')\b', lambda m: NUMBER_WORDS[m[1].lower()], text, flags=re.I)
    s = re.sub(r'\b(\d+) and a half\b', lambda m: m[1] + '.5', s)
    s = re.sub(r'(\d+(?:\.\d+)?)\s*(?:%\s*)?(?:per\s*cent|percent)\b', r'\1%', s, flags=re.I)
    s = re.sub(r'\b(\d+(?:\.\d+)?)(%?)\s*\(\s*\1\s*%?\s*\)', r'\1\2', s)   # only a repeat of the same number
    s = re.sub(r'\b(\d+)\s*(?:\+|plus\b)', r'\1', s, flags=re.I)
    s = re.sub(r'\[\s*(\d+(?:\.\d+)?)\s*\]', r'\1', s)   # "a minimum of [5] businesses" (a template's blank, filled in)
    s = re.sub(r'(?<!\$)\b(\d[\d,.]*)\s*mil\b\.?', r'$\1 million', s, flags=re.I)   # "approx. 30+ mil annually" (Ventia)
    return re.sub(r'\b(\d[\d,.]*)\s*(million|billion)\s+dollars\b', r'$\1 \2', s, flags=re.I)


def targets(deliverable):
    # For baseline -> future targets use the final numeric goal, retaining the full quote.
    result = []
    deliverable = numbers(deliverable)
    # Rules-9: a share as it stands today is a baseline, not a target ("increase our current 0.9% representation",
    # AGL; "1.7% First Nations representation across our domestic workforce, as at 30 September 2024", CommBank).
    # Rules-10: so is "(from 6% currently)" after the goal (Richmond FC).
    percents = [p for p in re.finditer(r'(\d+(?:\.\d+)?)\s*%', deliverable)
                if not (re.search(r'\bcurrent(?:ly)?\s+(?:\w+\s+){0,2}$|\bbaseline\s+(?:of|is|was|at)?\s*$',
                                  deliverable[max(0, p.start() - 40):p.start()], re.I)
                        or re.match(r'[^.%]{0,80}?\bas at\b', deliverable[p.end():], re.I)
                        or re.match(r'\s*\)?\s*currently\b', deliverable[p.end():], re.I))]
    if percents:
        # "from X% ... to Y%" is baseline -> goal: keep Y. Otherwise every distinct percentage is a target
        # ("maintain a 7% minimum spend ... with an increase of 0.5% each year" keeps 7 and 0.5). Rules-10: only when
        # the "from" share is one of those kept ("to 7% by 2025 (from 6% currently) and ... to 5%" keeps 7 and 5).
        rise_pct = re.search(r'\bfrom\b[^%]{0,80}%.{0,160}?\bto\b', deliverable, re.I | re.S)
        if len(percents) == 1 or rise_pct and any(rise_pct.start() <= p.start() < rise_pct.end() for p in percents):
            chosen = [percents[-1][1]]
        else:
            chosen = list(dict.fromkeys(p[1] for p in percents))
        # A rate of growth ("improve by 2% year on year") is not a share of spend or of staff.
        by_value = {p[1]: p for p in percents}
        grows = re.search(r'increas|improv|\bgrow|growth|\blift|uplift', deliverable, re.I)
        result.extend(('percent', Decimal(value), '% growth' if grows and GROWTH.match(deliverable[by_value[value].end():])
                       or re.search(r'\b(?:increase|improve|grow|growth|lift)\w*\b[^%.]{0,40}\bby\s*$',
                                    deliverable[max(0, by_value[value].start() - 60):by_value[value].start()], re.I)
                       # "increase the number of ... businesses engaged by the City by 20 per cent" (City of Vincent)
                       or re.search(r'\bincrease\w*\s+the\s+number\s+of\b[^%.]{0,80}\b(?:businesses|suppliers)\b[^%.]{0,60}\bby\s*$',
                                    deliverable[max(0, by_value[value].start() - 200):by_value[value].start()], re.I)
                       # Rules-10: "3% of average number of contracts" (ATO), "6% of eligible departmental procurements
                       # (by volume)" (Industry) are shares of contracts, not of spend.
                       else '% of contracts' if re.match(r'\s*of\s+(?:the\s+)?(?:average\s+|total\s+)?number\s+of\s+(?:\w+\s+){0,2}'
                                                         r'contracts\b|[^.%]{0,60}\(by (?:volume|number)\)',
                                                         deliverable[by_value[value].end():], re.I)
                       else '%') for value in chosen)
    # Contract-size thresholds ("contracts valued at $250,000 or more") are not spend targets; "aim for over $500,000"
    # is. Savings are not spend.
    # Rules-10: "contracts with a total value of $20 million" (Water Corporation) is a target, not a contract size.
    money = [m for m in re.finditer(r'\$\s*(\d[\d,.]*)\s*(billion|million|bn|m|k)?\b', deliverable, re.I)
             if not (re.search(r'(?:valued at|worth|(?<!total )value of|over|above|exceeding|greater than|more than|in excess of|up to'
                               r'|under|below|less than)\s*$',
                               deliverable[max(0, m.start() - 40):m.start()], re.I)
                     and not re.search(r'(?:aim(?:ing)? (?:for|to (?:spend|reach|achieve))|target(?:ing)?(?: of)?|reach|achieve)\s+'
                                       r'(?:over|above|more than|in excess of)\s*$', deliverable[max(0, m.start() - 40):m.start()], re.I))
             and not re.match(r'\s*(?:(?:billion|million|bn|m|k)\b\s*)?(?:or more|or above|and above|\+|in savings|savings)',
                              deliverable[m.end():], re.I)]
    if money:
        # The largest figure: a total with its yearly steps ("$5 million ... $800,000 ... $2.2 million") is the total.
        scale = {None:1,'k':1000,'m':1000000,'million':1000000,'bn':1000000000,'billion':1000000000}
        amounts = [Decimal(m[1].replace(',', '').rstrip('.') or '0') * scale[(m[2] or '').lower() or None] for m in money]
        result.append(('money', max(amounts), 'AUD'))
    # Rules-8: singular units ("one traineeship", "one ... trainee and/or cadet") and employment opportunities.
    unit = (r'(businesses|business|suppliers|organisations|organizations|enterprises|partners|vendors|companies|providers'
            r'|contractors|relationships|contracts|staff|employees|employee|people|peoples|positions|position|roles|role'
            r'|trainees|trainee|traineeships|traineeship|interns|intern|internships|internship|graduates|graduate|cadets|cadet'
            r'|cadetships|cadetship|placements|placement|apprentices|apprentice|apprenticeships|apprenticeship|workers|worker|places'
            r'|(?:employment|job|career)\s+opportunit(?:y|ies)|FTE)\b')
    # Rules-10: "12 First Peoples businesses" (Melbourne Water).
    filler = (r"(?:(?:Aboriginal|and|or|Torres|Strait|Islander|Islanders|First|Nations?|Peoples?|People['’]s|Australian|total"
              r'|full.time|new|additional'
              r'|Indigenous|owned|major|different|local|business|commercial|registered|certified|verified|arts|internship|cadet'
              r'|graduate|identified|paid|direct|small|social|community|existing|school|based|entry|level|ongoing|permanent'
              r'|casual|part.time|emerging|young|dedicated)[ /-]+){0,12}')
    rise = re.search(r'\bfrom\s+\d+\s+' + filler + unit + r'.{0,80}?\bto\s+(?!(?:19|20)\d{2}\b)(\d+)\b', deliverable, re.I | re.S)
    counts = list(re.finditer(r'\b(?!(?:19|20)\d{2}\b)(\d+)\s+' + filler + unit, deliverable, re.I))
    # The number after the unit: "suppliers (minimum 5)" (Goodstart), "First Nations staff to 39 (15%)" (ac.care).
    # Rules-10: "3% First Nations employees (4)" (Tourism Australia).
    after = list(re.finditer(unit + r'\s*\(\s*(?:a\s+)?(?:minimum|min\.?|at least)(?:\s+of)?\s+(\d+)\s*\)', deliverable, re.I)) or \
        list(re.finditer(r'\b(staff|employees|workforce|positions)\s+to\s+(?!(?:19|20)\d{2}\b)(\d+)\b(?!\.\d|\s*%)', deliverable, re.I)) or \
        list(re.finditer(r'%\s+' + filler + r'\b(staff|employees|positions)\s*\((\d+)\)', deliverable, re.I))
    if rise:
        result.append(('count', Decimal(rise[2]), rise[1].lower()))   # "from 4 employees in 2025 to 6 in 2028": 6
    elif counts:
        m = counts[-1]; result.append(('count', Decimal(m[1]), m[2].lower() if m[2] != 'FTE' else 'FTE'))
    elif after:
        m = after[-1]; result.append(('count', Decimal(m[2]), m[1].lower()))
    elif percents and re.search(r'\bFTE\b|employment', deliverable, re.I):
        m = re.search(r'%\s*\((\d+)\)', deliverable[percents[-1].start():])
        if m:
            result.append(('count',Decimal(m[1]),'FTE'))
    return result or [('none',None,None)]


# Bullets, including the private-use and replacement characters some PDFs give for them (Brotherhood of St Laurence).
BULLET = re.compile(r'^[\u2022\u2023\u25cf\u25aa\u25e6\u2219\u00b7\u25a0\u25ba\uf0b7\uf0a7\ufffd]\s*')
ROLE = re.compile(r'\b(?:Manager|Director|Officer|Lead|Chair|Board|Team|Executive|Head|Coordinator|Advis[eo]r|Committee|Group'
                  r'|CEO|Partner|Specialist|Counsel|Secretary|Commissioner|Owner|President|Leadership)\b')
CADENCE_TAIL = re.compile(r'\b(?:Monitor(?:ed)?|Review(?:ed)?|Report(?:ed)?|Measured|Updated)\s+'
                          r'(?:quarterly|annually|monthly|bi-?annually|biannually|ongoing)$')


TIMELINE_GLUE = re.compile(r'\s*(?:to|until|till|and|or|through|thru|onwards?|ongoing|then|annually|quarterly|monthly|yearly'
                           r'|bi-?annually|biannually|each|every|per|in|from|with|review|reviewed|&|-|–|—)\b', re.I)


# Rules-10: "February, annually" (Melbourne Water). Case-sensitive, so "we may, annually" in a sentence is not a date.
MONTH_ANNUAL = re.compile(r'\b(?:January|February|March|April|May|June|July|August|September|October|November|December),\s*'
                          r'(?:annually|quarterly|ongoing|yearly|bi-?annually|biannually)\b')


def split_deliverable(joined):
    """deliverable / timeline / responsibility from one segment, or None without a timeline."""
    def find(pos):
        return (TIMELINE.search(joined, pos) or QUARTER.search(joined, pos) or SHORT_DATE.search(joined, pos)
                or MONTH_CADENCE.search(joined, pos) or MONTH_ANNUAL.search(joined, pos))
    match = find(0)
    if not match:
        return None
    # A date inside the sentence ("... to at least 3% by 30 June 2029 which equals $650,000.", Tourism Australia) is
    # followed by more of the sentence: the timeline column comes later (rules-8).
    # "Jul 2025 to Jun 2028", "May & November 2026", "2025 and annually" are one timeline, not more sentence.
    # Rules-9: "Targets are July 2022: 50 businesses July 2023: 60 businesses" (Australian Unity): a date with its target
    # is part of the sentence too.
    # Rules-10: so is a bracketed date the sentence carries on after ("our formal engagement (April 2024) with our
    # employees", SA Water).
    while ((re.match(r'\s*(?:[a-z]|\$|:\s*\$?\d)', joined[match.end():]) and not TIMELINE_GLUE.match(joined[match.end():])
            or joined[max(0, match.start() - 1):match.start()] == '(' and re.match(r'\)\s+[a-z]', joined[match.end():]))
           and (later := find(match.end()))):
        match = later
    end = match.end()
    while (more := MORE_TIMELINE.match(joined, end)):
        end = more.end()
    deliverable = joined[:match.start()].strip()
    timeline = joined[match.start():end].strip()
    responsibility = joined[end:].strip() or None
    cadence = CADENCE_TAIL.search(deliverable)
    if cadence and cadence.start() >= 15:
        timeline = cadence[0] + ' ' + timeline; deliverable = deliverable[:cadence.start()].strip()
    if responsibility:
        # Page footers are not responsibility text.
        responsibility = re.split(r'\b(?:Relationships|Respect|Opportunities|Governance)\s+(?:Success|Measure)', responsibility)[0].strip()
        responsibility = re.split(r'\bDeloitte Australia\s*\||\bAECOM\s*\|', responsibility)[0].strip() or None
    else:
        # Responsibility printed before the timeline ("... organisation. Executive Director Jun 2028").
        tail = re.search(r'[.)]\s+([A-Z][^.]{2,100})$', deliverable)
        if tail and ROLE.search(tail[1]) and not VERB.match(tail[1]):
            responsibility = tail[1].strip(); deliverable = deliverable[:tail.start() + 1].strip()
    return dict(deliverable=deliverable, timeline=timeline, responsibility=responsibility)


ACTIVITY = re.compile(r'^(\d{1,2}\.\d{1,2})\.?\s+(\S.*)$')
PAREN_TIMELINE = re.compile(r'\(([^()]*?(?:' + YEAR + r'|annual(?:ly)?|ongoing|quarterly|bi-?annual(?:ly)?|monthly'
                            r'|six-monthly|half-yearly)[^()]*)\)', re.I)
LEAD_LINE = re.compile(r'^(?:[A-Z][\w&/ -]{0,60}?\bLead Team|Lead|Owner|Responsib\w*)\s*:\s*(\S.*)$')
PRIORITY_HEADING = re.compile(r'^\d{1,2}\.\s+[A-Z]')


def numbered_activities(page):
    """Activity lists such as '7.5 Spend a cumulative $100m ... (annual).' under an owner line ('First Nations Lead
    Team: ...'), as in the CommBank Elevate RAP. None when the page is not in that layout."""
    lines = [l for l in page.splitlines() if l]
    # Reconciliation Australia's column tables (SA Water's "(annually)" column) keep the table reader.
    if TABLE_HEADER.search(page) or sum(bool(ACTIVITY.match(l)) for l in lines) < 3 or len(PAREN_TIMELINE.findall(page)) < 2:
        return None
    rows, owner, item, owner_open = [], None, None, False

    def close():
        if not item:
            return
        joined = re.sub(r'^([A-Z]) (?=[a-z])', r'\1', ' '.join(item))   # "P artner" (split glyph) -> "Partner"
        stamps = list(PAREN_TIMELINE.finditer(joined))
        if stamps:
            rows.append(dict(deliverable=joined[:stamps[-1].start()].rstrip(' ,;'), timeline=stamps[-1][1].strip(),
                             responsibility=owner))

    for line in lines:
        activity, lead = ACTIVITY.match(line), LEAD_LINE.match(line)
        if activity:
            close(); item = [activity[2]]; owner_open = False
        elif lead:
            close(); item = None; owner = lead[1].strip(); owner_open = True
        elif PRIORITY_HEADING.match(line):
            close(); item = None; owner_open = False
        elif item is not None:
            item.append(line)
        elif owner_open and len(owner) < 100:
            owner += ' ' + line   # an owner name wrapped onto the next line
    close()
    return rows


def target_category(base, deliverable, kind, unit):
    """The category of one target in a commitment: a number of businesses is a supplier-relationship target, and a
    spend figure in a membership or strategy item is still a procurement target (rules-7)."""
    # A number of contracts is a procurement target, not a number of businesses (rules-8: Horizon Power's "10 new
    # contracts awarded and/or $30M spend").
    if kind == 'count' and unit == 'contracts' and base != 'employment':
        return 'procurement'
    # Rules-10: businesses added to a vendor register or list (AOC's "Vendor Register to include thirty (30) ...
    # businesses") are not commercial relationships.
    if kind == 'count' and unit in BUSINESS_UNITS and base != 'employment' \
            and re.search(r'\b(?:vendor|supplier)\s+(?:register|database|list|directory)\b', deliverable, re.I) \
            and not re.search(r'relationship|contract|spend|procure|purchas', deliverable, re.I):
        return 'other'
    if kind == 'count' and unit in BUSINESS_UNITS and base != 'employment':
        return 'supplier_relationships'
    # A number of people is never a number of businesses (rules-9: Melbourne Water's "34 employees").
    if kind == 'count' and unit in PEOPLE_UNITS and base in ('supplier_relationships', 'procurement'):
        return 'employment' if re.search(r'employ|recruit|workforce|staff', deliverable, re.I) else 'other'
    if kind in ('money', 'percent') and base in ('supply_nation', 'procurement_strategy', 'supplier_relationships') \
            and re.search(r'spend|procure|purchas|\$', deliverable, re.I):
        return 'procurement'
    # "80% of new employees complete the cultural module", "a 60% transition rate for trainees": a rate of taking
    # part in something, not the share of First Nations staff (no plan here sets a staff share of 50% or more).
    if kind == 'percent' and base == 'employment' and (value_at_least(deliverable, 50) or ACTIVITY_RATE.search(deliverable)):
        return 'other'
    # People on a pre-employment or work-experience programme, or students, are not jobs (rules-8: AMP's "pre-employment
    # programs for 20 First Nations Peoples").
    if kind == 'count' and base == 'employment' and PROGRAMME_PEOPLE.search(deliverable):
        return 'other'
    return base


# Rules-8: shares of a leadership/development programme or of scholars (SBS, Westpac) are not staff shares either.
PEOPLE_UNITS = {'staff', 'employees', 'employee', 'people', 'peoples', 'positions', 'position', 'roles', 'role', 'trainees',
                'trainee', 'interns', 'intern', 'graduates', 'graduate', 'cadets', 'cadet', 'apprentices', 'apprentice',
                'workers', 'worker', 'fte'}
# Rules-9: "representation ... in engagement activities" (UQ) is not a share of staff.
ACTIVITY_RATE = re.compile(r'engagement activit|complet|training|\bcultural (?:learning|awareness|immersion|competenc)|learning'
                           r'|\bmodule|induction'
                           r'|orientation|participat|transition rate|compliance|development plan|immersion|survey|satisfaction'
                           r'|scholar|(?:leadership|leaders|development|mentoring|accelerat\w*)\s+(?:[A-Z][\w-]*\s+){0,3}'
                           r'program(?:me)?s?\b', re.I)
# Rules-10: "the internal leadership Future Ready Program" (Northcott): a named programme between the words.
PROGRAMME_PEOPLE = re.compile(r'pre-?employment|work experience|school students|scholarships?\b|mentees|to participate in'
                              r'|(?:leadership|development|mentoring|accelerat\w*)\s+(?:[A-Z][\w-]*\s+){0,3}program'
                              r'|\battend|NAIDOC|celebrat', re.I)


def value_at_least(deliverable, floor):
    return any(Decimal(p) >= floor for p in re.findall(r'(\d+(?:\.\d+)?)\s*%', numbers(deliverable)))


def date_lines(page):
    return sum(bool(TIMELINE.match(l.strip()) or QUARTER.match(l.strip()) or SHORT_DATE.match(l.strip())
                    or MONTH_CADENCE.match(l.strip())) and len(l.strip()) <= 40
               for l in page.splitlines())


SPLIT_INITIAL = re.compile(r'^((?:[A-Z]{2,3}\d{1,2}(?:\.\d{1,2})*\.|\d{1,2}(?:\.\d{1,2})*\.?)\s+)?([A-Z]) ([a-z]{2,})')
MID_BULLET = re.compile(r'^(\S.*?)\s+•\s+(?=[A-Z])')
DANGLING = re.compile(r'\b(?:to|least|of|by|minimum|from|and|than|reach|achieve|is|at|approx\.?|approximately|with|for)\s*$',
                      re.I)
YEAR_STEP = re.compile(r'^\d+(?:\.\d+)?%\s+(?:in|by)\s+(?:19|20)\d{2}\b')


def a_word(text):
    return bool(VERB.match(text) or re.match(MONTH, text))


def repair_lines(lines):
    """Rules-8. Text from some designed PDFs splits a word's first letter from the rest ("R" / "eview", "J" / "une
    2029", "10. I mprove") and prints each bullet as a lone dash (Tourism Australia); columns printed side by side put
    a bullet in the middle of a line (Australia Post). Rejoin the letter only where that makes a deliverable verb or a
    month, turn a lone dash into a bullet, and start a new line at a mid-line bullet."""
    out = []
    for line in lines:
        if out and re.match(r'[a-z]', line):
            split = re.search(r'(?:^|\s)([A-Z])$', out[-1])
            if split and a_word(split[1] + line):
                head = out.pop()[:split.start(1)].rstrip()
                line = split[1] + line
                if head in ('•', '—'):
                    line = '• ' + line
                elif head:
                    out.append(head)
        initial = SPLIT_INITIAL.match(line)
        if initial and a_word(initial[2] + initial[3]):
            line = (initial[1] or '') + initial[2] + initial[3] + line[initial.end():]
        if out and out[-1] == '—':
            out.pop(); line = '• ' + line
        elif line.startswith('— ') and re.match(r'[A-Z]', line[2:]):
            line = '• ' + line[2:]
        mid = MID_BULLET.match(line)
        if mid and not BULLET.match(line):
            out.append(mid[1]); line = '• ' + line[mid.end():]
        out.append(line)
    return out


# Rules-10: the timeline column printed before the deliverable on the same line ("Review in July 2024, 2025 and 2026
# Ensure at least 3% procurement ...", "June 2025, 2026 and 2027 Continue to ...", ABC).
LEAD_TIMELINE = re.compile(r'^(?:Review(?:ed)?\s+in\s+)?(' + TIMELINE.pattern + r'(?:\s*(?:,|and|&)\s*(?:' + MONTH + r'\s+)?'
                           + YEAR + r')*)\s+(?=[A-Z])', re.I)


def lead_timeline(line):
    m = LEAD_TIMELINE.match(line)
    return m if m and verb_start(line[m.end():]) else None


STRATEGY_ITEM = re.compile(r'^(?:Develop|Implement|Review|Update|Refresh|Embed|Establish|Continue to (?:implement|review|update))\b'
                           r'[^.;:]{0,60}?\bprocurement\s+(?:strateg(?:y|ies)|polic(?:y|ies))\b', re.I)


def commitments(pages):
    output = []
    table_open = False
    for page_number, page in enumerate(pages,1):
        activities = numbered_activities(page)
        # Some PDFs garble the dot of an action number ("15�9 Increase ...", Legal Aid WA).
        # Others print a space after it ("9. 6 Increase ...", Hearing Australia; rules-9).
        lines = [] if activities else repair_lines(
            [re.sub(r'^(\d{1,2})\. (\d{1,2})(?=\s+[A-Z])', r'\1.\2', re.sub(r'^(\d{1,2})�(\d{1,2})(?=\s)', r'\1.\2', l))
             for l in page.splitlines() if l])
        # Action tables and bullet lists carry commitments; introductory prose does not. An action table that runs
        # onto the next page does not repeat its header there (ABC, Brotherhood of St Laurence): a page right after a
        # table page that still has a column of dates continues it.
        headed = bool(TABLE_HEADER.search(page))
        led = sum(bool(lead_timeline(l)) for l in lines)
        in_table = (headed or led >= 3 or (table_open and (date_lines(page) >= 2 or led >= 2))) and not activities
        table_open = in_table
        dated, undated = [], []
        context, context_end = None, -1
        i = 0
        while i < len(lines):
            line = lines[i]
            lead = lead_timeline(line) if in_table and led else None
            if lead:
                line = line[lead.end():]
            bullet = bool(BULLET.match(line)); numbered = bool(NUMBERED.match(line))
            start = NUMBERED.sub('', BULLET.sub('', line))
            if ACTION_TITLE.match(line) or re.match(r'^(?:Lead|Support):|^(?:Partner|Director|Manager|Lead)$', start) or not (
                    bullet or in_table and (verb_start(start) or numbered and len(start) >= 15 or re.match(r'^\d+(?:\.\d+)?%',start))):
                i += 1; continue
            # A bullet list's lead-in ("Target for Aboriginal and Torres Strait Islander employment:" over "• 2026 target is
            # 6%", Ventia) says what the bullets are about; consecutive bullets share it (rules-8).
            if bullet and i > 0 and lines[i - 1].rstrip().endswith(':') and not BULLET.match(lines[i - 1]):
                before = lines[i - 2] if i >= 2 and not BULLET.match(lines[i - 2]) and not re.search(r'[.:;]$', lines[i - 2]) else ''
                context = (before + ' ' + lines[i - 1]).strip()
            elif not (bullet and context_end == i):
                context = None
            segment = [start]; j = i + 1
            while j < len(lines):
                following = lines[j]
                if CADENCE.match(following):   # "Monitor quarterly" belongs to the timeline
                    segment.append(following); j += 1; continue
                # A row cut at "from 0.13% to at least" carries on with "0.25% in 2025 0.50% in 2026" (St Vincent's).
                # So does "Maintain commercial relationships with" / "20" / "First Nations businesses" (Tourism Australia):
                # a bare number after a dangling word is part of the sentence, not an action number.
                step = re.match(r'^\d+(?:\.\d+)?%|^\d{1,3}$', following) and (
                    DANGLING.search(segment[-1]) or YEAR_STEP.match(following) and YEAR_STEP.match(segment[-1]))
                if not step and (BULLET.match(following) or re.match(r'^\d{1,2}[.)]?\s*$',following) or SUB_NUMBERED.match(following)
                        or (verb_start(following) and not re.match(r'^(?:Support:|Partner$|Director$|Manager$|Lead$)',following))
                        or re.match(r'^\d+(?:\.\d+)?%',following)
                        or led and lead_timeline(following)
                        # Rules-10: a numbered row that opens with its target ("4. 5% target for ...", Gowrie SA).
                        or re.match(r'^\d+\.\s+[A-Z]|^\d{1,2}\.\s+\d+(?:\.\d+)?%|^[A-Z]{2,3}\d{1,2}(?:\.\d{1,2})*\.\s|^Action\s+\d+:'
                                    r'|^Contact details'
                                    r'|^Action Deliverable', following)):
                    break
                if len(' '.join(segment)) > 2000:
                    break
                segment.append(following); j += 1
            joined = ' '.join(segment) + (' ' + lead[1] if lead else '')
            row = split_deliverable(joined)
            if row:
                dated.append(dict(row, context=context if bullet else None))
            elif in_table:
                undated.append(dict(deliverable=joined.strip(), bullet=bullet, context=context if bullet else None))
            if bullet:
                context_end = max(i + 1, j)
            i = max(i+1,j)
        rows = activities or dated
        if in_table:
            # Column-by-column extraction separated dates from their rows: keep the deliverables, undated. That also
            # happens to single rows on a page whose other rows kept their dates (Main Roads 8.4, Monadelphous).
            # On such a page only undated items that state a number or a membership/strategy commitment are kept, so
            # section headings ("1. Establish and maintain relationships.") stay out. A bullet that states a target
            # needs no verb ("• 2024 target is 5.2%", rules-8).
            def stated(d):
                return targets(d)[0][0] != 'none'
            extra = [u for u in undated if len(u['deliverable']) >= 25
                     and (verb_start(u['deliverable']) or u['bullet'] and stated(u['deliverable']))]
            # Rules-10: one dated row among many undated ones (Our Watch's "October [2025, 2026, 2027]" dates are not
            # read, but its "August, annually" is) is the exception: the page's dates were not read, keep its rows.
            if rows and not (len(rows) == 1 and len(extra) >= 5):
                extra = [u for u in extra if stated(u['deliverable'])
                         or category(u['deliverable']) in ('supply_nation', 'procurement_strategy')]
            rows = rows + [dict(deliverable=u['deliverable'], timeline=None, responsibility=None, context=u['context'])
                           for u in extra]
        for r in rows:
            if len(r['deliverable']) >= 15:
                base = category(r['deliverable'])
                if base == 'other' and r.get('context'):
                    base = category(r['context'] + ' ' + r['deliverable'])
                for kind, value, unit in targets(r['deliverable']):
                    output.append(dict(category=target_category(base, r['deliverable'], kind, unit),deliverable=r['deliverable'],
                                       target_kind=kind,target_value=value,target_unit=unit,timeline=r['timeline'],
                                       responsibility=r['responsibility'],page=page_number,quote=r['deliverable']))
                # Rules-10: reviewing a procurement policy so that it carries a spend target ("Review existing Procurement
                # Policy ... - 5% total spend", Richmond FC) is a strategy commitment as well as the target.
                if base in ('procurement', 'supplier_relationships') and STRATEGY_ITEM.match(r['deliverable']):
                    output.append(dict(category='procurement_strategy', deliverable=r['deliverable'], target_kind='none',
                                       target_value=None, target_unit=None, timeline=r['timeline'],
                                       responsibility=r['responsibility'], page=page_number, quote=r['deliverable']))
    return output


def people(pages):
    from .parsers import EMAIL_PATTERN
    output = []

    def add(context, page, quote, name=None, title=None, email=None, phone=None):
        row = dict(context=context,name=name,title=title,email=email,phone=phone,page=page,quote=quote,is_personal=True)
        if not any(all(r[k] == row[k] for k in ('context','name','title','email','phone')) for r in output):
            output.append(row)

    for number, page in enumerate(pages,1):
        lines = [l for l in page.splitlines() if l]
        flat = ' '.join(lines)
        block = re.search(r'Contact details\s+(.*)',page,re.I|re.S)
        captured_emails = set()
        if block:
            values = {}
            for m in re.finditer(r'(Name|Position|Title|Phone|Telephone|Email):\s*(.*?)(?=\n(?:Name|Position|Title|Phone|Telephone|Email):|\Z)',block[1],re.I|re.S):
                values[m[1].lower()] = ' '.join(m[2].split())
            if values:
                email = EMAIL_PATTERN.search(values.get('email',''))
                phone = PHONE.search(values.get('phone',values.get('telephone','')))
                add('contact',number,' '.join(block[0].split()),values.get('name'),values.get('position',values.get('title')),
                    email[0] if email else None,phone[0] if phone else None)
                if email:
                    captured_emails.add(email[0])
            else:
                # Unlabelled block: name line, title lines, then phone / email / address.
                after = [l.strip() for l in block[1].splitlines() if l.strip()][:8]
                name = next((l for l in after[:2] if re.fullmatch(PERSON, l)), None)
                if name:
                    title = []
                    for l in after[after.index(name) + 1:]:
                        if EMAIL_PATTERN.search(l) or PHONE.search(l) or re.search(r'\d', l):
                            break
                        title.append(l)
                    flat_block = ' '.join(after)
                    email = EMAIL_PATTERN.search(flat_block); phone = PHONE.search(flat_block)
                    add('contact',number,'Contact details '+flat_block,name,' '.join(title[:3]) or None,
                        email[0] if email else None,phone[0] if phone else None)
                    if email:
                        captured_emails.add(email[0])
        # A name followed by a CEO title, excluding Reconciliation Australia's own statement.
        for i, line in enumerate(lines[:-1]):
            if re.fullmatch(PERSON,line) and re.search(r'Chief Executive|\bCEO\b',lines[i+1],re.I):
                tail = ' '.join(lines[i+1:i+3])
                if 'Reconciliation Australia' not in tail and line != 'Reconciliation Australia':
                    title = lines[i+1]
                    if title.endswith(',') and i+2 < len(lines):
                        title += ' ' + lines[i+2]
                    add('ceo',number,line+' '+title,line,title)
        for m in re.finditer(r'RAP\s+(?:Executive\s+)?(Sponsors?|Champions?|Ambassadors?)\s+('+PERSON+r')\s*\(([^)]+)\)',flat):
            context = re.sub(r's$','',m[1].lower())
            add(context,number,m[0],m[2],m[3])
            if context == 'sponsor':
                preceding = re.search('('+PERSON+r')\s*\(([^)]+)\)$',flat[max(0,m.start()-130):m.start()])
                if preceding:
                    add('sponsor',number,preceding[0],preceding[1],preceding[2])
        # Names on a standalone champion heading (including paired champions).
        for i, line in enumerate(lines[:-1]):
            if re.search(r'RAP Champions?$',line):
                for name in re.split(r'\s*&\s*|\s+and\s+',lines[i+1]):
                    if re.fullmatch(PERSON,name):
                        add('champion',number,line+' '+name,name,'RAP Champion')
        group = False
        for i,line in enumerate(lines):
            if re.fullmatch(r'(?:Our |National |RAP )?(?:RAP )?Working[- ]Group(?: members| membership)?',line,re.I):
                group = True; continue
            if group and re.fullmatch(PERSON,line) and not re.search(r'Office|Managing|National|Group|Council',line) and i+1 < len(lines):
                title = lines[i+1]
                if re.match(r'(?:Chief|Director|Manager|Head|Chair|Partner|Lead|Officer|Executive|Senior|Regional|First Nations)',title):
                    add('working_group',number,line+' '+title,line,title)
            if group:
                pair = re.fullmatch('('+PERSON+r')\s+((?:Chief|Director|Manager|Head|Chair|Partner|Lead|Officer|Executive|Senior|Regional)\b.*)',line)
                if pair:
                    add('working_group',number,line,pair[1],pair[2])
                if re.match(r'^(?:Action |Our business|Relationships|Respect|Opportunities|Governance|Contact details)',line):
                    group = False
        for m in EMAIL_PATTERN.finditer(flat):
            if m[0] in captured_emails:
                continue
            nearby = flat[max(0,m.start()-80):m.end()+70]
            phone = PHONE.search(nearby)
            add('generic_contact',number,nearby,email=m[0],phone=phone[0] if phone else None)
    return output


STATES = {'sa': ('south', 'australia'), 'wa': ('western', 'australia'), 'nsw': ('new', 'south', 'wales'), 'vic': ('victoria',),
          'qld': ('queensland',), 'nt': ('northern', 'territory'), 'act': ('australian', 'capital', 'territory'), 'tas': ('tasmania',)}
RAP_TYPE = re.compile(r'\b(Reflect|Innovate|Stretch|Elevate)\b(?=\s+(?:Reconciliation|RAP|Action))', re.I)


def detect_type(pages, expected=None):
    """The directory's type when the first pages name it as a plan ("present Ventia's Stretch Reconciliation Action Plan";
    covers can open on the previous plan: "after the success of our Innovate RAP"). Otherwise cover first, then the
    type the document names most often ("our Stretch RAP"). Old plans are still caught by the period check."""
    if expected and any(m[1].casefold() == expected.casefold() for m in RAP_TYPE.finditer(' '.join(pages[:8]))):
        return expected.title()
    cover = ' '.join(pages[:2])
    found = RAP_TYPE.search(cover) or re.search(r'\b(Reflect|Innovate|Stretch|Elevate)\b', pages[0] if pages else '', re.I)
    if found:
        return found[1].title()
    counts = Counter(m[1].title() for m in RAP_TYPE.finditer(' '.join(pages)))
    return counts.most_common(1)[0][0] if counts else None


def organisation_found(name, text):
    """The directory organisation appears on the first pages (abbreviations and 'PHN' accepted)."""
    from .parsers import legal_key, name_key
    document = set(name_key(text).split())
    if 'phn' in document:
        document |= {'primary', 'health', 'network'}
    # Directory names use state abbreviations ("SA Department for Education"); plans spell them out.
    for short, words in STATES.items():
        if set(words) <= document:
            document.add(short)
    abbreviations = [name_key(a).replace(' ', '') for a in re.findall(r'\(([A-Za-z&]{2,12})\)', name or '')]
    tokens = [t for t in legal_key(re.sub(r'\([^)]*\)', ' ', name or '')).split() if t not in ('the', 'of', 'and', 'for')]
    if not tokens:
        return False
    if set(tokens) <= document or any(a and a in document for a in abbreviations):
        return True
    return len(tokens) >= 3 and sum(t in document for t in tokens) / len(tokens) >= 0.75


def analyse(pages, directory_row, as_of=None):
    pages = [normalise(p) for p in pages]
    first = ' '.join(pages[:6])
    expected_period = directory_row.get('period_as_published')
    rap_type = detect_type(pages, directory_row.get('rap_type'))
    period = detect_period(pages, expected_period)
    found = organisation_found(directory_row.get('organisation',''), first)
    stated, listed = years(period), years(expected_period)
    status = 'matched'
    if not first.strip() or not rap_type or not period:
        status = 'unreadable'
    elif not found:
        status = 'organisation_not_found'
    elif rap_type.casefold() != (directory_row.get('rap_type') or '').casefold():
        status = 'type_mismatch'
    elif listed and not (stated & listed):
        status = 'period_mismatch'
    elif not listed and (not stated or max(stated) < (as_of or date.today()).year):
        # The directory sometimes carries no usable date (ANZ: "from November -0001"): accept only a plan still running.
        status = 'period_mismatch'
    return dict(rap_type_detected=rap_type,period_detected=period,organisation_found=found,
                match_status=status,pages=len(pages),characters=sum(map(len,pages)),
                commitments=commitments(pages),people=people(pages))


def directory_rows(conn):
    return {r['record_key']:dict(r['payload'],record_key=r['record_key']) for r in conn.execute(text(
        "SELECT record_key,payload FROM market.current_research WHERE source='rap_directory'")).mappings()}


def extract(engine, data_root):
    root = Path(data_root) / 'raw' / 'rap_documents'
    with engine.begin() as conn:
        # Retained fetch audits also support acquisition with no attached database.
        for path in sorted((root / 'fetches').glob('*.json')):
            row = json.loads(path.read_text(encoding='utf-8'))
            if not conn.execute(text('SELECT 1 FROM market.rap_document_fetches WHERE id=:id'),row).scalar():
                insert(conn,'rap_document_fetches',row)
        directory = directory_rows(conn)
        stored = list(conn.execute(text('''SELECT DISTINCT ON (f.sha256) f.* FROM market.rap_document_fetches f
            LEFT JOIN market.rap_documents d ON d.sha256=f.sha256
            WHERE f.status IN ('downloaded','duplicate') AND (d.parser_revision IS DISTINCT FROM :revision)
            ORDER BY f.sha256,f.fetched_at DESC,f.id'''),dict(revision=PARSER_REVISION)).mappings())
    counts = Counter()
    for fetched in stored:
        if fetched['record_key'] not in directory:
            counts['no_directory_record'] += 1; continue
        sha = fetched['sha256']; path = root / (sha+'.pdf')
        if not path.exists():
            counts['missing_pdf'] += 1; continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            counts['hash_mismatch'] += 1; continue
        try:
            findings = analyse(page_texts(path),directory[fetched['record_key']])
        except Exception:
            findings = dict(pages=0,characters=0,rap_type_detected=None,period_detected=None,
                            organisation_found=False,match_status='unreadable',commitments=[],people=[])
        commitments_found = findings.pop('commitments'); people_found = findings.pop('people')
        document = dict(findings,sha256=sha,record_key=fetched['record_key'],organisation=fetched['organisation'],
                        source_url=fetched['final_url'] or fetched['url'],parser_revision=PARSER_REVISION,
                        extracted_at=datetime.now(timezone.utc))
        with engine.begin() as conn:
            # Lock the document before replacing children: concurrent runs stay idempotent.
            conn.execute(text('SELECT pg_advisory_xact_lock(hashtext(:sha))'),dict(sha=sha))
            conn.execute(text('DELETE FROM market.rap_commitments WHERE document_sha256=:sha'),dict(sha=sha))
            conn.execute(text('DELETE FROM market.rap_people WHERE document_sha256=:sha'),dict(sha=sha))
            conn.execute(text('DELETE FROM market.rap_documents WHERE sha256=:sha'),dict(sha=sha))
            insert(conn,'rap_documents',document)
            for row in commitments_found:
                insert(conn,'rap_commitments',dict(row,document_sha256=sha,record_key=fetched['record_key']))
            for row in people_found:
                insert(conn,'rap_people',dict(row,document_sha256=sha,record_key=fetched['record_key']))
        counts[document['match_status']] += 1
    return dict(parser_revision=PARSER_REVISION,documents=sum(counts.values()),counts=dict(counts))


def report(engine, output):
    with engine.connect() as conn:
        rows = [dict(r) for r in conn.execute(text('''SELECT d.*,
            (SELECT count(*) FROM market.rap_commitments c WHERE c.document_sha256=d.sha256) AS commitments,
            (SELECT count(*) FROM market.rap_people p WHERE p.document_sha256=d.sha256) AS people
            FROM market.rap_documents d ORDER BY organisation,record_key,extracted_at DESC,sha256''')).mappings()]
    directory = Path(output); private_dir(directory)
    private_write(directory/'rap_documents.json',json.dumps(rows,default=str,indent=2).encode())
    import io
    stream = io.StringIO(newline='')
    columns = list(rows[0]) if rows else ['record_key','organisation','match_status','commitments','people']
    writer = csv.DictWriter(stream,fieldnames=columns); writer.writeheader(); writer.writerows(rows)
    private_write(directory/'rap_documents.csv',stream.getvalue().encode())
    return dict(documents=len(rows),output=str(directory))


def add_manual(rows, data_root, engine=None):
    """RAP PDFs a person downloaded in a normal browser (sites that block automated access).

    rows: record_key, organisation, file, source_url (CSV path or dicts). Same checks as fetch (%PDF, size cap,
    sha256, 0600 storage) and one audit row each, found_via='manual_download'; extract then reads them.
    """
    root = Path(data_root) / 'raw' / 'rap_documents'
    (Path(data_root) / 'raw').mkdir(parents=True, exist_ok=True)
    private_dir(root); private_dir(root / 'fetches')
    if isinstance(rows, (str, Path)):
        with open(rows, encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
    attempts = []
    for r in rows:
        source = (r.get('source_url') or '').strip() or None
        row = dict(id=str(uuid4()), record_key=r['record_key'], organisation=r['organisation'], url=source or 'manual_download',
                   final_url=source, status='error', http_status=None, bytes=None, sha256=None, robots_allowed=None,
                   found_via='manual_download', detail=None)
        try:
            payload = Path(r['file']).read_bytes(); row['bytes'] = len(payload)
            if len(payload) > MAX_BYTES:
                row['status'] = 'too_large'
            elif not payload.startswith(b'%PDF'):
                row['status'] = 'not_pdf'
            else:
                sha = hashlib.sha256(payload).hexdigest(); row['sha256'] = sha
                path = root / (sha + '.pdf')
                if path.exists():
                    row['status'] = 'duplicate'
                else:
                    private_write(path, payload); row['status'] = 'downloaded'
        except OSError:
            row['detail'] = 'file_unreadable'
        row['fetched_at'] = datetime.now(timezone.utc).isoformat()
        private_write(root / 'fetches' / (row['id'] + '.json'), json.dumps(row).encode())
        if engine is not None:
            with engine.begin() as conn:
                insert(conn, 'rap_document_fetches', row)
        attempts.append(row)
    return dict(attempts=attempts, counts=dict(Counter(r['status'] for r in attempts)), browser_retries=0)


def main(argv=None):
    """Database-free fetch, runnable in the collectors' venv: `extract` later loads the audit files."""
    import argparse
    parser = argparse.ArgumentParser(description='Fetch own-site RAP PDFs (robots.txt respected)')
    parser.add_argument('--data-root', required=True)
    parser.add_argument('--candidates', required=True)
    parser.add_argument('--stealth-fallback', action='store_true',
                        help='retry refused candidates with the collectors\' stealth browser')
    parser.add_argument('--manual', action='store_true',
                        help='candidates CSV lists human-downloaded files (record_key,organisation,file,source_url)')
    args = parser.parse_args(argv)
    if args.manual:
        result = add_manual(args.candidates, args.data_root)
    else:
        result = fetch(args.candidates, args.data_root, browser=BrowserClient() if args.stealth_fallback else None)
    print(json.dumps(dict(counts=result['counts'], attempts=len(result['attempts']),
                          browser_retries=result['browser_retries']), indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
