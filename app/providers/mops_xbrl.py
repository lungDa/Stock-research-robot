"""MOPS XBRL bulk filings: full-year operating cash flow and PPE purchases.

One ``tifrs-{Y}Q4.zip`` (about 130 MB, ~2,700 inline-XBRL reports) covers every
listed, OTC and emerging company's annual report for fiscal year Y. Only the
two cash-flow facts needed for free cash flow are read, and only for the exact
full-year context of Y. Anything ambiguous (conflicting duplicates, an inflow
sign on a purchase, a foreign currency) stays absent: no guesses.
"""
import os
import re
import tempfile
import time
import zipfile
from decimal import Decimal

import requests

from app.providers.mops_bulk import BASE, ContractError, SourceBlocked, check_blocked

PATH = '/server-java/FileDownLoad'
MAX_BYTES = 300 * 1024 * 1024
MAX_SECONDS = 300
MAX_MEMBER_BYTES = 8 * 1024 * 1024
OCF = 'ifrs-full:CashFlowsFromUsedInOperatingActivities'
# Only PPE purchases. The broader concept (PPE + intangibles + investment
# property + other assets, ~12 filings a year) is a different capex basis and
# is deliberately not used.
CAPEX = ('ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities',)
# Consolidated report first, then the individual report of a company without
# subsidiaries; any other report type is not used.
REPORT_RANK = {'cr': 0, 'ir': 1}
# Cash dividends paid (cash-flow statement): Financing first; Operating only when Financing is
# absent (about 25 filings a year). Read from consolidated reports only.
DIVIDENDS = ('ifrs-full:DividendsPaidClassifiedAsFinancingActivities',
             'ifrs-full:DividendsPaidClassifiedAsOperatingActivities')
# Basic EPS of the full year (TWD per share): the tie-breaker when the two MOPS summary pages
# (t163sb04 income statement, t51sb02 ratios) print different EPS for one company.
EPS = 'ifrs-full:BasicEarningsLossPerShare'
MEMBER = re.compile(r'^tifrs-fr\d-m\d-([a-z]+)-([a-z]{2})-(\d{4})-(\d{4})Q4\.html$')
FACT = re.compile(r'<ix:nonFraction\b([^>]*)>([^<]*)</ix:nonFraction>', re.S)
ATTR = re.compile(r'([A-Za-z:_-]+)="([^"]*)"')


def params(year):
    if type(year) is not int or not 2013 <= year <= 2100:
        raise ValueError('Invalid year')
    return {'step': '9', 'functionName': 'show_file2', 'fileName': f'tifrs-{year}Q4.zip',
            'filePath': f'/ifrs/{year}/'}


def url(year):
    query = '&'.join(f'{k}={v}' for k, v in params(year).items())
    return f'{BASE}{PATH}?{query}'


def download(year, *, session=None, directory=None):
    """Stream one yearly zip to a temporary file. Returns its path (caller deletes)."""
    http = session or requests
    started = time.monotonic()
    size = 0
    handle = tempfile.NamedTemporaryFile(prefix=f'tifrs-{year}-', suffix='.zip', dir=directory, delete=False)
    try:
        with handle, http.get(BASE + PATH, params=params(year), timeout=(15, 120), stream=True,
                              allow_redirects=False,
                              headers={'User-Agent': 'Stock-Lighthouse/2.0',
                                       'Referer': BASE + '/mops/web/t203sb02'}) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ContractError('No direct successful response')
            kind = response.headers.get('Content-Type', '')
            first = True
            for chunk in response.iter_content(1 << 20):
                if first:
                    first = False
                    if not chunk.startswith(b'PK'):
                        # The WAF and error pages are HTML; read them as such.
                        check_blocked(chunk[:65536].decode('utf-8', errors='replace'))
                        raise ContractError(f'Not a zip archive ({kind[:40]})')
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ContractError('Archive exceeds size budget')
                if time.monotonic() - started > MAX_SECONDS:
                    raise requests.ReadTimeout('Download time budget exceeded')
                handle.write(chunk)
        if size == 0:
            raise ContractError('Empty archive')
        return handle.name
    except BaseException:
        os.unlink(handle.name)
        raise


CONTEXT = re.compile(r'<xbrli:context\b[^>]*\bid="([^"]*)"[^>]*>(.*?)</xbrli:context>', re.S)
UNIT = re.compile(r'<xbrli:unit\b[^>]*\bid="([^"]*)"[^>]*>(.*?)</xbrli:unit>', re.S)
FORMATS = ('ixt:numdotdecimal', 'ixt:num-dot-decimal', 'ixt:fixed-zero', 'ixt:zerodash', 'ixt:fixed-zero-dash')
ZERO_FORMATS = ('ixt:fixed-zero', 'ixt:zerodash', 'ixt:fixed-zero-dash')


def _number(attrs, text):
    """Inline-XBRL numeric fact value in TWD (Decimal), or None when it cannot be read exactly."""
    if attrs.get('xsi:nil') == 'true':
        return None
    fmt = attrs.get('format', 'ixt:numdotdecimal')
    if fmt not in FORMATS:
        return None
    raw = re.sub(r'\s+', '', text)
    if fmt in ZERO_FORMATS or raw in ('-', '－'):
        value = Decimal(0)
    elif re.fullmatch(r'\d{1,3}(,\d{3})*(\.\d+)?|\d+(\.\d+)?', raw):
        value = Decimal(raw.replace(',', ''))
    else:
        return None
    try:
        scale = int(attrs.get('scale', '0'))
    except ValueError:
        return None
    if not -6 <= scale <= 12:
        return None
    sign = attrs.get('sign')
    if sign not in (None, '-'):
        return None
    value = value.scaleb(scale)
    return -value if sign == '-' else value


def _full_year_contexts(html, year, code):
    """Context ids whose period is exactly fiscal year ``year`` for this company, with no dimensions."""
    out = set()
    for cid, body in CONTEXT.findall(html):
        if '<xbrli:segment' in body or '<xbrli:scenario' in body:
            continue
        ident = re.search(r'<xbrli:identifier\b[^>]*>\s*([^<\s]+)\s*</xbrli:identifier>', body)
        start = re.search(r'<xbrli:startDate>\s*([^<\s]+)\s*</xbrli:startDate>', body)
        end = re.search(r'<xbrli:endDate>\s*([^<\s]+)\s*</xbrli:endDate>', body)
        if not (ident and start and end) or ident.group(1) != code:
            continue
        if start.group(1) == f'{year}-01-01' and end.group(1) == f'{year}-12-31':
            out.add(cid)
    return out


def _twd_units(html):
    return {uid for uid, body in UNIT.findall(html)
            if re.fullmatch(r'\s*<xbrli:measure>\s*iso4217:TWD\s*</xbrli:measure>\s*', body)}


def _per_share_units(html):
    """Unit ids of exactly TWD divided by shares."""
    out = set()
    for uid, body in UNIT.findall(html):
        flat = re.sub(r'\s+', '', body)
        if flat == ('<xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso4217:TWD</xbrli:measure>'
                    '</xbrli:unitNumerator><xbrli:unitDenominator><xbrli:measure>xbrli:shares'
                    '</xbrli:measure></xbrli:unitDenominator></xbrli:divide>'):
            out.add(uid)
    return out


def _dividends(found, bad, used_context):
    """Cash dividends paid as a non-negative TWD amount, or a rejection reason.

    An outflow is reported with sign="-"; a non-zero value without it would be an inflow and is
    rejected, never flipped. Both concepts with different non-zero amounts is ambiguous."""
    financing, operating = DIVIDENDS
    if financing in bad or (financing not in found and operating in bad):
        return {'dividends_rejected': 'unreadable_or_conflicting'}
    if financing in found and operating in found and found[financing] and found[operating] \
            and found[financing] != found[operating]:
        return {'dividends_rejected': 'both_concepts'}
    name = financing if financing in found else operating if operating in found else None
    if name is None:
        return {}
    value = found[name]
    if value > 0:
        return {'dividends_rejected': 'inflow_signed_dividends'}
    return {'dividends_paid': int(-value), 'dividends_concept': name.split(':', 1)[1],
            'dividends_context': used_context[name], 'dividends_signed': int(value)}


def parse_report(html, year, code):
    """Return {'ocf', 'capex' (>= 0), 'capex_concept', 'context'} in TWD for fiscal year ``year``.

    Missing or unreadable facts stay absent. A purchase reported as an inflow
    (non-zero, no sign) is ``capex_rejected``; the caller never writes half a pair."""
    contexts = _full_year_contexts(html, year, code)
    units = _twd_units(html)
    per_share = _per_share_units(html)
    found = {}
    bad = set()
    used_context = {}
    seen_dividends = set()
    for match in FACT.finditer(html):
        attrs = dict(ATTR.findall(match.group(1)))
        name = attrs.get('name')
        if name and 'dividend' in name.lower() and attrs.get('contextRef') in contexts \
                and attrs.get('unitRef') in units:
            seen_dividends.add(name)   # Diagnostic only: which concept carries dividends paid.
        if name != OCF and name != EPS and name not in CAPEX and name not in DIVIDENDS:
            continue
        if attrs.get('contextRef') not in contexts or attrs.get('unitRef') not in (per_share if name == EPS else units):
            continue
        value = _number(attrs, match.group(2))
        if value is None or (name in found and found[name] != value):
            bad.add(name)
            continue
        found[name] = value
        used_context[name] = attrs['contextRef']
    out = {'dividend_concepts': sorted(seen_dividends)} if seen_dividends else {}
    out.update(_dividends(found, bad, used_context))
    if EPS in bad:
        out['eps_rejected'] = 'unreadable_or_conflicting'
    elif EPS in found:
        out['eps'] = float(found[EPS])
    dividend_keys = {k: out[k] for k in ('dividend_concepts', 'dividends_paid', 'dividends_concept',
                                         'dividends_context', 'dividends_signed', 'dividends_rejected',
                                         'eps', 'eps_rejected') if k in out}
    if OCF in found and OCF not in bad:
        out['ocf'] = int(found[OCF])
    for name in CAPEX:
        if name in bad:
            out['capex_rejected'] = 'unreadable_or_conflicting'
            break   # the preferred concept is present but unusable: no fallback
        if name in found:
            purchase = found[name]
            if purchase > 0:
                out['capex_rejected'] = 'inflow_signed_purchase'
            else:
                out['capex'] = int(-purchase)
                out['capex_concept'] = name.split(':', 1)[1]
            break
    if 'ocf' in out and 'capex' in out:
        if used_context[OCF] != used_context[CAPEX[0]]:
            return {'pair_rejected': 'different_contexts', **dividend_keys}
        out['context'] = used_context[OCF]
    return out


MAX_MEMBERS = 6000
MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
PARSE_SECONDS = 240


def parse_archive(path, year, *, clock=time.monotonic, with_dividends=False, with_eps=False):
    """Map four-digit company code -> facts of its chosen annual report.

    Returns (companies, stats). A company's report is chosen by type first
    (consolidated, else individual); a missing fact in the chosen report never
    falls back to another report, and two reports of the same type are ambiguous.
    ``with_eps`` appends {code: {'eps', 'scope', 'filing'}} (basic EPS of the full year)."""
    started = clock()
    stats = {'members': 0, 'reports': 0, 'codes': 0, 'pairs': 0, 'rejected': {}, 'uncompressed_bytes': 0,
             'dividend_concepts': {}, 'dividends': 0, 'dividends_zero': 0, 'dividends_operating': 0,
             'dividends_rejected': {}, 'dividends_individual_skipped': 0, 'eps': 0, 'eps_rejected': 0}
    dividends = {}
    eps = {}
    chosen = {}
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > MAX_MEMBERS:
            raise ContractError('Archive has too many members')
        stats['members'] = len(infos)
        for info in infos:
            match = MEMBER.fullmatch(os.path.basename(info.filename))
            if not match or int(match.group(4)) != year:
                continue
            industry, report, code = match.group(1), match.group(2), match.group(3)
            stats['reports'] += 1
            if report not in REPORT_RANK:
                continue
            rank = REPORT_RANK[report]
            current = chosen.get(code)
            if current is not None and current[0] < rank:
                continue
            if current is not None and current[0] == rank:
                chosen[code] = (rank, None, industry, info.filename)   # ambiguous
                continue
            chosen[code] = (rank, info, industry, info.filename)
        for code, (rank, info, industry, filename) in sorted(chosen.items()):
            if clock() - started > PARSE_SECONDS:
                raise TimeoutError('Archive parse time budget exceeded')
            if info is None:
                facts = {'pair_rejected': 'duplicate_reports'}
            elif info.file_size > MAX_MEMBER_BYTES:
                facts = {'pair_rejected': 'report_too_large'}
            else:
                stats['uncompressed_bytes'] += info.file_size
                if stats['uncompressed_bytes'] > MAX_TOTAL_BYTES:
                    raise ContractError('Archive expands beyond the size budget')
                with archive.open(info) as member:
                    raw = member.read(MAX_MEMBER_BYTES + 1)
                if len(raw) > MAX_MEMBER_BYTES:
                    facts = {'pair_rejected': 'report_too_large'}
                else:
                    facts = parse_report(raw.decode('utf-8', errors='replace'), year, code)
            chosen[code] = (rank, facts, industry, filename)
    out = {}
    for code, (rank, facts, industry, filename) in chosen.items():
        stats['codes'] += 1
        if 'eps' in facts:
            stats['eps'] += 1
            eps[code] = {'eps': facts['eps'], 'scope': 'cr' if rank == 0 else 'ir', 'filing': os.path.basename(filename)}
        stats['eps_rejected'] += 'eps_rejected' in facts
        for name in facts.get('dividend_concepts', ()):
            stats['dividend_concepts'][name] = stats['dividend_concepts'].get(name, 0) + 1
        # Dividends stand on their own: a filing without a usable FCF pair still counts.
        if 'dividends_paid' in facts or 'dividends_rejected' in facts:
            if rank != 0:
                stats['dividends_individual_skipped'] += 1
            elif 'dividends_rejected' in facts:
                why = facts['dividends_rejected']
                stats['dividends_rejected'][why] = stats['dividends_rejected'].get(why, 0) + 1
            else:
                stats['dividends'] += 1
                stats['dividends_zero'] += facts['dividends_paid'] == 0
                stats['dividends_operating'] += facts['dividends_concept'].endswith('OperatingActivities')
                dividends[code] = {'paid': facts['dividends_paid'], 'signed': facts['dividends_signed'],
                                   'concept': facts['dividends_concept'], 'context': facts['dividends_context'],
                                   'filing': os.path.basename(filename), 'industry': industry}
        reason = facts.get('pair_rejected') or facts.get('capex_rejected') or (
            None if 'ocf' in facts and 'capex' in facts else
            'missing_ocf' if 'capex' in facts else 'missing_capex' if 'ocf' in facts else 'missing_both')
        if reason:
            stats['rejected'][reason] = stats['rejected'].get(reason, 0) + 1
            continue
        stats['pairs'] += 1
        out[code] = {'ocf': facts['ocf'], 'capex': facts['capex'], 'context': facts['context'],
                     'filing': os.path.basename(filename), 'scope': 'cr' if rank == 0 else 'ir',
                     'industry': industry}
    stats['parse_seconds'] = round(clock() - started, 1)
    parts = (out, stats) + ((dividends,) if with_dividends else ()) + ((eps,) if with_eps else ())
    return parts


def fetch(year, *, session=None):
    """Download and parse one year. Returns {'pairs', 'stats', 'dividends', 'eps'}."""
    started = time.monotonic()
    path = download(year, session=session)
    try:
        download_seconds = round(time.monotonic() - started, 1)
        pairs, stats, dividends, eps = parse_archive(path, year, with_dividends=True, with_eps=True)
        stats.update(zip_bytes=os.path.getsize(path), download_seconds=download_seconds)
        # 'dividends' is not written anywhere yet: it is checked by the dry run first.
        return {'pairs': pairs, 'stats': stats, 'dividends': dividends, 'eps': eps}
    finally:
        os.unlink(path)
