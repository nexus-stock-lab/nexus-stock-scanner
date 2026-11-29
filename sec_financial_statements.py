"""Strict extraction of explicitly labeled quarterly consolidated SEC statements."""
import hashlib
import re
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urljoin

from lxml import html

REVENUE = {'revenue', 'total revenue', 'revenues', 'total revenues', 'net revenue', 'net sales'}
OPERATING = {'operating income', 'operating profit', 'income from operations',
             'income (loss) from operations', 'profit (loss) from operations'}
CURRENCIES = {'u.s. dollars': 'USD', 'us dollars': 'USD', 'brazilian reais': 'BRL',
              'canadian dollars': 'CAD', 'argentine pesos': 'ARS', 'euros': 'EUR',
              'pounds sterling': 'GBP', 'mexican pesos': 'MXN', 'japanese yen': 'JPY'}
CURRENCY_CODES = set(CURRENCIES.values()) | set('CHF CNY HKD DKK SEK NOK PLN COP CLP INR IDR AUD NZD ILS KRW SGD TWD ZAR'.split())
STATEMENT = re.compile(r'\bconsolidated\s+(?:statements? of (?:income|earnings|operations|profit or loss|comprehensive income)|income statements?)\b', re.I)
UNITS = re.compile(r'\b[Ii]n\s+(?:(thousands|millions)\s+of\s+)?((?i:'
                   + '|'.join(map(re.escape, CURRENCIES)) + r')|[A-Z]{3})\b')
QUARTER = re.compile(r'(?:three|3)[- ]months?(?: periods?)? ended', re.I)
GOVERNANCE = re.compile(r'\bresults of (?:an? |the )?(?:annual|extraordinary)(?: general)? (?:shareholders. )?meeting\b', re.I)
FINANCIAL_CHANGE = re.compile(r'\b(?:restat\w+|amended financial statements|operating income|quarterly financial results)\b', re.I)
NUMBER = re.compile(r'(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?')


def normalize(value):
    return ' '.join(value.split())


def preceding_context(table):
    pieces = []
    for sibling in table.itersiblings(preceding=True):
        if not isinstance(sibling.tag, str):
            continue
        if sibling.tag == 'table' or sibling.xpath('.//table'):
            break
        pieces.append(normalize(sibling.text_content()))
        if len(pieces) == 12:
            break
    return ' '.join(reversed(pieces))


def statement_rows(table):
    for row in table.xpath('./tr|./tbody/tr|./thead/tr|./tfoot/tr'):
        columns = []
        for cell in row.xpath('./td|./th'):
            span = int(cell.get('colspan', 1))
            if cell.get('rowspan', '1') != '1' or not 1 <= span <= 20:
                return
            columns.extend([normalize(cell.text_content())] * span)
        if columns:
            yield columns


def period(value):
    for pattern in ('%B %d, %Y', '%d %B %Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    return None


def signed_number(value, multiple):
    parentheses = value.startswith('(') and value.endswith(')')
    negative = parentheses or value.startswith(('-', '−'))
    number = value[1:-1] if parentheses else value[1:] if negative else value
    if not NUMBER.fullmatch(number):
        raise ValueError('unclear SEC statement amount')
    return str((-1 if negative else 1) * Decimal(number.replace(',', '')) * multiple)


def extract_statement(document, report_date):
    matches = []
    for table in document.xpath('//table[not(ancestor::table) and not(.//table)]'):
        context = preceding_context(table)
        if not STATEMENT.search(context) or re.search(r'\b(?:non[- ]GAAP|segment information)\b', context, re.I):
            continue
        units = list(UNITS.finditer(context))
        if len(units) != 1:
            continue
        scale, unit = units[0].groups()
        currency = CURRENCIES.get(unit.lower(), unit)
        if currency not in CURRENCY_CODES:
            continue
        multiple = {None: 1, 'thousands': 1000, 'millions': 1000000}[scale]
        rows = list(statement_rows(table))
        income_rows = [row for row in rows if row[0].lower() in OPERATING]
        revenue_rows = [row for row in rows if row[0].lower() in REVENUE]
        if len(income_rows) != 1 or len(revenue_rows) != 1:
            continue
        for duration, dates in zip(rows[:10], rows[1:11]):
            columns = [(index, period(dates[index])) for index in range(1, min(len(duration), len(dates)))
                       if QUARTER.fullmatch(duration[index])]
            if len(columns) != 2:
                continue
            (i, current), (j, prior) = columns
            if (current is None or prior is None or current != report_date
                    or not 350 <= (current - prior).days <= 380
                    or not all(len(row) == len(dates) for row in (*revenue_rows, *income_rows))):
                continue
            try:
                raw = [row[column] for row in (*revenue_rows, *income_rows) for column in (i, j)]
                amounts = [signed_number(value, multiple) for value in raw]
            except ValueError:
                continue
            matches.append({'period_end': str(current), 'prior_period_end': str(prior),
                            'currency': currency, 'amounts': amounts, 'statement_context': context,
                            'column_headings': [dates[i], dates[j]], 'amounts_as_filed': raw,
                            'row_labels': [revenue_rows[0][0], income_rows[0][0]]})
    return matches[0] if len(matches) == 1 else None


def exhibits(document, primary):
    base = primary.rsplit('/', 1)[0] + '/'
    links = {}
    for anchor in document.xpath('//a[@href]'):
        label = normalize(anchor.text_content())
        url = urljoin(primary, anchor.get('href'))
        if url.startswith(base) and re.fullmatch(r'[\w.-]+\.html?', url.removeprefix(base), re.I):
            if re.fullmatch(r'99\s*[.\-]\s*0?\d+', label) or re.search(r'(?:ex|exhibit)[-_]?99', url, re.I):
                links.setdefault(url, []).append(label)
    return links


def archived_statement(cik, submissions, filings, fetch_html):
    recent = submissions['filings']['recent']
    names = dict(zip(recent['accessionNumber'], recent.get('primaryDocument', [])))
    candidates = sorted(((acc, filing) for acc, filing in filings.items()
                         if filing['form'] in ('6-K', '6-K/A', '20-F', '20-F/A', '40-F', '40-F/A')),
                        key=lambda row: row[1]['accepted_at'], reverse=True)
    skipped = []
    for accession, filing in candidates[:3]:
        if (filing['form'] != '6-K' or not re.fullmatch(r'\d{10}-\d{2}-\d{6}', accession)
                or not re.fullmatch(r'[\w.-]+\.html?', names.get(accession, ''), re.I)):
            return None
        folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        primary = folder + names[accession]
        raw = fetch_html(primary)
        document = html.fromstring(raw)
        linked = exhibits(document, primary)
        if len(linked) > 3:
            return None
        matches = []
        report_date = date.fromisoformat(filing['report_date']) if filing['report_date'] else None
        accepted = date.fromisoformat(filing['accepted_at'][:10])
        for url in (primary, *linked):
            body = raw if url == primary else fetch_html(url)
            page = document if url == primary else html.fromstring(body)
            if report_date is not None and 0 <= (accepted - report_date).days <= 120:
                if result := extract_statement(page, report_date):
                    matches.append({**result, 'source': url, 'accession': accession,
                                    'raw_sha256': hashlib.sha256(body).hexdigest(),
                                    'newer_governance_filings': skipped})
            if url != primary and len(linked) == 1 and any(GOVERNANCE.search(x) for x in linked[url]):
                text = normalize(' '.join(page.itertext()))
                if GOVERNANCE.search(text) and not FINANCIAL_CHANGE.search(text):
                    skipped.append({'accession': accession, 'source': url, 'raw_sha256': hashlib.sha256(body).hexdigest()})
        if matches:
            return matches[0] if len(matches) == 1 else None
        if not skipped or skipped[-1]['accession'] != accession:
            return None
    return None
