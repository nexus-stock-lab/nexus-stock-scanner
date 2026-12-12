"""Public SEC financial evidence. Qualitative IR assertions require archived review.

Never regards missing words in an SEC filing as proof that risks are absent.
"""
import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.parse import urlparse

from historical_probe import timestamp_ns
from paper_engine import digest
from strategy_rules import VERSION, financial_quality

REVENUE_TAGS = ('RevenueFromContractWithCustomerExcludingAssessedTax',
                'RevenueFromContractWithCustomerIncludingAssessedTax', 'Revenues', 'SalesRevenueNet')
DOMESTIC_FORMS = ('10-Q', '10-K')
FOREIGN_FORMS = ('6-K', '20-F', '40-F')
FOREIGN_CONCEPTS = {
    'us-gaap': (REVENUE_TAGS, 'OperatingIncomeLoss'),
    'ifrs-full': (('Revenue',), 'ProfitLossFromOperatingActivities'),
}
NO_DOMESTIC_REPORT = 'no accepted quarterly US-GAAP report'
NO_COMPARISON = 'latest report lacks unambiguous comparable quarterly revenue/operating income'
NO_FOREIGN_COMPARISON = 'latest foreign SEC filing lacks one comparable consolidated quarterly pair'
MAX_SEC_DOCUMENT_BYTES = 8_000_000
TICKER_MAP_URL = 'https://www.sec.gov/files/company_tickers.json'
EXCHANGE_MAP_URL = 'https://www.sec.gov/files/company_tickers_exchange.json'
TRANSIENT_SEC_STATUS = {408, 429, 500, 502, 503, 504}


class NoSecRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def sec_open(request,timeout):
    url=urlparse(request.full_url)
    if (url.scheme!='https' or url.netloc not in ('www.sec.gov','data.sec.gov')
            or url.query or url.fragment or request.get_method()!='GET'):
        raise ValueError('fixed official SEC HTTPS GET required')
    # Reject before following: a post-redirect hostname check is too late to
    # prevent the contact-bearing User-Agent from reaching another host.
    return build_opener(NoSecRedirect()).open(request,timeout=timeout)


def sec_user_agent():
    """Use the owner's declared contact, never invent an email or log the header."""
    value=os.getenv('NEXUS_SEC_USER_AGENT','').strip()
    if (not value or len(value)>500 or '\r' in value or '\n' in value
            or not re.search(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+',value)):
        raise ValueError('SEC contact not configured: save app name and contact email as NEXUS_SEC_USER_AGENT Secret')
    return value


def public_json(url):
    host = urlparse(url).hostname
    if host not in ('www.sec.gov','data.sec.gov'):
        raise ValueError('SEC host required')
    time.sleep(0.2)  # Below SEC's 10 requests/second ceiling, sequential only.
    request = Request(url, headers={'User-Agent':sec_user_agent(),
                      'Accept':'application/json'})
    for attempt in range(3):
        try:
            with sec_open(request, timeout=15) as response:
                if urlparse(response.url).hostname != host:
                    raise ValueError('unexpected SEC redirect')
                return json.load(response)
        except HTTPError as exc:
            if exc.code not in TRANSIENT_SEC_STATUS or attempt == 2:
                raise
            retry_after = exc.headers.get('Retry-After', '') if exc.headers else ''
            if retry_after and (not retry_after.isdecimal() or len(retry_after) > 2):
                raise
            delay = max(2 ** attempt, int(retry_after or '0'))
            if delay > 15:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            delay = 2 ** attempt
        time.sleep(delay)


def exchange_ticker_map(fetch):
    payload = fetch(EXCHANGE_MAP_URL)
    fields = payload['fields']
    cik, ticker = fields.index('cik'), fields.index('ticker')
    pairs = dict.fromkeys((row[ticker], int(row[cik])) for row in payload['data'])
    if not pairs:
        raise ValueError('SEC exchange ticker map is empty')
    return {str(i): {'ticker': symbol, 'cik_str': company}
            for i, (symbol, company) in enumerate(pairs)}


def load_ticker_map(fetch=public_json):
    try:
        mapping = fetch(TICKER_MAP_URL)
        if not mapping or not all(isinstance(row, dict) and {'ticker','cik_str'} <= row.keys()
                                  for row in mapping.values()):
            raise ValueError('invalid SEC ticker map')
        return mapping
    except (OSError, ValueError, AttributeError):
        return exchange_ticker_map(fetch)


def store_json(root, url, payload, at):
    value={'source':url,'retrieved_at':at,'payload':payload}
    sha=digest(value)
    path=root/'official_evidence'/f'{sha}.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    return sha


def accepted_filings(submissions, at):
    recent=submissions['filings']['recent']
    result={}
    for i, accession in enumerate(recent['accessionNumber']):
        accepted=recent['acceptanceDateTime'][i]
        if timestamp_ns(accepted) <= timestamp_ns(at.isoformat()):
            result[accession]={'accepted_at':accepted,'form':recent['form'][i],
                               'report_date':recent['reportDate'][i],
                               'items':recent.get('items',['']*len(recent['accessionNumber']))[i]}
    return result


def quarter_values(units, filings, relevant_end=None, forms=DOMESTIC_FORMS, *, derive=True):
    """Use accepted, non-amended consolidated USD facts and derive Q4 as FY-9M."""
    rows=[]
    for row in units:
        filing = filings.get(row.get('accn'))
        if not filing or row.get('form') not in forms or (filing.get('form') and filing['form'] != row['form']):
            continue
        if not row.get('start') or not row.get('end'):
            continue
        duration=(date.fromisoformat(row['end'])-date.fromisoformat(row['start'])).days+1
        rows.append({**row,'duration':duration,'accepted_at':filings[row['accn']]['accepted_at']})
    quarters=[dict(row) for row in rows if 70<=row['duration']<=100]
    for annual in (row for row in rows if derive and 330<=row['duration']<=400):
        nine=[r for r in rows if r['start']==annual['start'] and 250<=r['duration']<=300
              and 70<=(date.fromisoformat(annual['end'])-date.fromisoformat(r['end'])).days<=100]
        if nine:
            last=max(nine,key=lambda r:(r['end'],r['accepted_at']))
            quarters.append({**annual,'start':str(date.fromisoformat(last['end'])+timedelta(days=1)),
                             'val':annual['val']-last['val'],
                             'derived_from':[annual['accn'],last['accn']]})
    # Multiple as-of-visible revisions with conflicting values are not silently chosen.
    unique={}
    for row in quarters:
        # Keep derivation inputs above intact, but unrelated historical
        # revisions must not invalidate the current comparison. Every possible
        # prior-year comparator remains in scope and conflicting values in
        # that scope still block rather than selecting a convenient revision.
        if relevant_end is not None:
            age=(date.fromisoformat(relevant_end)-date.fromisoformat(row['end'])).days
            if age != 0 and not 350 <= age <= 380:
                continue
        key=(row['start'],row['end'])
        old=unique.get(key)
        if old and old['val']!=row['val']:
            raise ValueError('conflicting reported quarter values; review restatement')
        unique[key]=row
    return list(unique.values())


def extract_financials(symbol, facts, submissions, at, checked_at, evidence_sha256):
    filings=accepted_filings(submissions,at)
    reports=[f for f in filings.values() if f['form'] in ('10-Q','10-K') and f['report_date']]
    if not reports:
        raise ValueError(NO_DOMESTIC_REPORT)
    latest=max(reports,key=lambda f:(f['report_date'],f['accepted_at']))
    # An earnings release or amendment newer than the last structured report
    # prevents silently evaluating an outdated quarter.
    for filing in filings.values():
        if timestamp_ns(filing['accepted_at']) > timestamp_ns(latest['accepted_at']):
            if filing['form'] in ('10-Q/A','10-K/A') or (filing['form']=='8-K' and '2.02' in filing.get('items','')):
                raise ValueError('newer official results/amendment require financial reconciliation')
    end=latest['report_date']
    gaap=facts.get('facts', {}).get('us-gaap', {})
    # A complete comparison presented in the latest filing uses that filing's
    # current comparative basis, including explicit recasts of prior periods.
    # Never mix a recast revenue with an old-basis operating income. If the four
    # numbers are not all present there, retain the strict cross-filing check.
    latest_only={k:v for k,v in filings.items() if v is latest}
    for basis, scope in (('SAME_LATEST_FILING', latest_only), ('UNAMBIGUOUS_CROSS_FILING', filings)):
        if match := match_quarters(gaap, REVENUE_TAGS, 'OperatingIncomeLoss', 'USD', scope, end):
            tag, selected = match
            return financial_result(symbol, selected, tag, latest, basis, checked_at, evidence_sha256)
    raise ValueError(NO_COMPARISON)


def match_quarters(concepts, revenue_tags, operating_tag, currency, filings, end,
                   forms=DOMESTIC_FORMS):
    def values(tag):
        units = concepts.get(tag, {}).get('units', {}).get(currency, [])
        return quarter_values(units, filings, end, forms, derive=forms == DOMESTIC_FORMS)

    operating = values(operating_tag)
    for tag in revenue_tags:
        revenue = values(tag)
        current = [row for row in revenue if row['end'] == end]
        current_op = [row for row in operating if row['end'] == end]
        if len(current) != 1 or len(current_op) != 1 or current[0]['start'] != current_op[0]['start']:
            continue
        prior = [row for row in revenue
                 if 350 <= (date.fromisoformat(end) - date.fromisoformat(row['end'])).days <= 380
                 and 350 <= (date.fromisoformat(current[0]['start']) - date.fromisoformat(row['start'])).days <= 380]
        if len(prior) != 1:
            continue
        old = prior[0]
        old_op = [row for row in operating if row['start'] == old['start'] and row['end'] == old['end']]
        if len(old_op) == 1:
            return tag, (current[0], old, current_op[0], old_op[0])
    return None


def financial_result(symbol, selected, tag, latest, basis, checked_at, evidence_sha256):
    current, prior, operating, prior_operating = selected
    accessions = sorted({a for row in selected for a in row.get('derived_from', [row['accn']])})
    return {'symbol':symbol,'period_end':current['end'],'prior_period_end':prior['end'],
            'revenue':current['val'],'prior_revenue':prior['val'],
            'operating_income':operating['val'],'prior_operating_income':prior_operating['val'],
            'revenue_tag':tag,'quality':financial_quality(*(row['val'] for row in selected)),
            'checked_at':checked_at,'published_at':latest['accepted_at'],'evidence_sha256':evidence_sha256,
            'comparison_basis':basis,'comparison_accessions':accessions,'rules_version':VERSION}


def foreign_financials(symbol, facts, submissions, at, now):
    filings = accepted_filings(submissions, at)
    candidates = [(a, f) for a, f in filings.items()
                  if f['form'].removesuffix('/A') in FOREIGN_FORMS]
    if not candidates:
        raise ValueError(NO_DOMESTIC_REPORT)
    accession, latest = max(candidates, key=lambda pair: timestamp_ns(pair[1]['accepted_at']))
    if latest['form'] not in FOREIGN_FORMS:
        raise ValueError('newer official results/amendment require financial reconciliation')
    # A later untagged release may change the result. Use only figures explicitly
    # tagged in the newest accepted foreign filing, never an earlier filing.
    scope = {accession: latest}
    accepted_day = date.fromisoformat(latest['accepted_at'][:10])
    matches = []
    latest_end = ''
    for taxonomy, (tags, operating_tag) in FOREIGN_CONCEPTS.items():
        concepts = facts.get('facts', {}).get(taxonomy, {})
        for currency, rows in concepts.get(operating_tag, {}).get('units', {}).items():
            if not re.fullmatch(r'[A-Z]{3}', currency):
                continue
            values = quarter_values(rows, scope, forms=FOREIGN_FORMS, derive=False)
            for tag in tags:
                units = concepts.get(tag, {}).get('units', {}).get(currency, [])
                values.extend(quarter_values(units, scope, forms=FOREIGN_FORMS, derive=False))
            end = max((r['end'] for r in values if date.fromisoformat(r['end']) <= accepted_day), default='')
            if not end:
                continue
            latest_end = max(latest_end, end)
            if ((accepted_day - date.fromisoformat(end)).days <= 120
                    and (match := match_quarters(concepts, tags, operating_tag, currency, scope,
                                                  end, FOREIGN_FORMS))):
                matches.append((taxonomy, currency, operating_tag, *match))
    if len(matches) != 1:
        raise ValueError(NO_FOREIGN_COMPARISON)
    taxonomy, currency, operating_tag, tag, selected = matches[0]
    if selected[0]['end'] != latest_end:
        raise ValueError(NO_FOREIGN_COMPARISON)
    result = financial_result(symbol, selected, tag, latest, 'SAME_LATEST_FOREIGN_FILING',
                              now.isoformat(), 'pending')
    result.update(accounting_taxonomy=taxonomy, reporting_currency=currency,
                  operating_income_tag=operating_tag)
    return result


def fetch_company_concepts(cik, fetch):
    concepts, sources = {}, {}
    for tag in ('OperatingIncomeLoss', *REVENUE_TAGS):
        url = f'https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{tag}.json'
        try:
            payload = fetch(url)
        except HTTPError as exc:
            if exc.code == 404:
                continue
            raise
        if (int(payload['cik']) != int(cik) or payload.get('taxonomy') != 'us-gaap'
                or payload.get('tag') != tag):
            raise ValueError('SEC entity or concept mismatch')
        concepts[tag] = {'units': payload['units']}
        sources[tag] = {'source': url, 'raw_response_sha256': digest(payload)}
    return {'cik': cik, 'facts': {'us-gaap': concepts}}, sources


def verify_concept_overlap(aggregate, alternate, result):
    original = aggregate.get('facts', {}).get('us-gaap', {})
    accessions = set(result['comparison_accessions'])
    for tag in (result['revenue_tag'], 'OperatingIncomeLoss'):
        rows = original.get(tag, {}).get('units', {}).get('USD', [])
        comparison = alternate['facts']['us-gaap'][tag]['units'].get('USD', [])
        values = {(r.get('accn'), r.get('start'), r.get('end')): r['val'] for r in comparison
                  if r.get('accn') in accessions}
        for row in rows:
            key = (row.get('accn'), row.get('start'), row.get('end'))
            if key in values and row['val'] != values[key]:
                raise ValueError('conflicting reported quarter values; review restatement')


def public_statement_html(url):
    request = Request(url, headers={'User-Agent': sec_user_agent(), 'Accept': 'text/html'})
    time.sleep(0.2)
    with sec_open(request, timeout=10) as response:
        raw = response.read(MAX_SEC_DOCUMENT_BYTES + 1)
        if response.url != url or len(raw) > MAX_SEC_DOCUMENT_BYTES:
            raise ValueError('invalid SEC financial statement response')
        return raw


def collect_financials(symbol, at, now, root=Path('input'), fetch=public_json, ticker_map=None,
                       *, include_documents=True, fetch_html=public_statement_html):
    if ticker_map is None:
        ticker_map=load_ticker_map(fetch)
    matches=[r for r in ticker_map.values() if r['ticker'].replace('-','.')==symbol]
    if len(matches)!=1:
        raise ValueError('SEC ticker mapping unavailable or ambiguous')
    cik=f"{int(matches[0]['cik_str']):010d}"
    fact_url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json'
    sub_url=f'https://data.sec.gov/submissions/CIK{cik}.json'
    submissions = fetch(sub_url)
    if int(submissions['cik']) != int(cik):
        raise ValueError('SEC entity mismatch')
    sources = {}
    statement = None
    try:
        facts = fetch(fact_url)
    except HTTPError as exc:
        if exc.code not in (404, 500, 502, 503, 504):
            raise
        facts = None
    except (URLError, TimeoutError, json.JSONDecodeError):
        facts = None
    if facts is not None and int(facts['cik']) != int(cik):
        raise ValueError('SEC entity mismatch')
    try:
        result = extract_financials(symbol, facts or {}, submissions, at, now.isoformat(), 'pending')
    except ValueError as exc:
        if str(exc) == NO_DOMESTIC_REPORT:
            try:
                result = foreign_financials(symbol, facts or {}, submissions, at, now)
            except ValueError as foreign_exc:
                if str(foreign_exc) != NO_FOREIGN_COMPARISON:
                    raise
                from sec_financial_statements import archived_statement
                statement = archived_statement(cik, submissions, accepted_filings(submissions, min(at, now)), fetch_html)
                if statement is None:
                    raise
        elif str(exc) == NO_COMPARISON:
            alternate, sources = fetch_company_concepts(cik, fetch)
            result = extract_financials(symbol, alternate, submissions, at, now.isoformat(), 'pending')
            verify_concept_overlap(facts or {}, alternate, result)
            facts = alternate
        else:
            raise
    accepted = accepted_filings(submissions, at)
    if statement is not None:
        accession = statement['accession']
        published_at = accepted[accession]['accepted_at']
        figures = financial_quality(*statement['amounts'])
        current, prior, operating, prior_operating = map(float, statement['amounts'])
        source = statement['source']
        fsha = store_json(root, source, statement, now.isoformat())
        related = [accession, *(x['accession'] for x in statement['newer_governance_filings'])]
        ssha = store_json(root, sub_url, {'accepted_filings': {key: accepted[key] for key in related},
                                        'raw_response_sha256': digest(submissions)}, now.isoformat())
        result = {'symbol': symbol, 'period_end': statement['period_end'],
                  'prior_period_end': statement['prior_period_end'], 'revenue': current,
                  'prior_revenue': prior, 'operating_income': operating, 'prior_operating_income': prior_operating,
                  'quality': figures, 'reporting_currency': statement['currency'], 'checked_at': now.isoformat(),
                  'published_at': published_at, 'comparison_basis': 'SAME_FILED_CONSOLIDATED_STATEMENT',
                  'comparison_accessions': [accession], 'financial_acquisition': 'SEC_FILED_STATEMENT',
                  'evidence_sha256': fsha, 'submissions_sha256': ssha, 'source': source, 'cik': cik,
                  'rules_version': VERSION}
        if include_documents:
            result['official_documents'] = collect_documents(submissions, cik, at, now, root, symbol=symbol,
                                                              include_foreign=True)
        return result
    taxonomy = result.get('accounting_taxonomy', 'us-gaap')
    currency = result.get('reporting_currency', 'USD')
    operating_tag = result.get('operating_income_tag', 'OperatingIncomeLoss')
    # Keep evidence bytes for the exact comparison, and link each alternate concept to its SEC URL.
    oldest = date.fromisoformat(result['prior_period_end']).replace(month=1, day=1)
    selected = {}
    for tag in (result['revenue_tag'], operating_tag):
        selected[tag] = [r for r in facts['facts'][taxonomy][tag]['units'][currency]
                         if r.get('start') and oldest <= date.fromisoformat(r['start'])
                         and r['end'] <= result['period_end']]
    if sources:
        fact_url = sources[result['revenue_tag']]['source']
        result['financial_acquisition'] = 'SEC_COMPANY_CONCEPT'
        proof = {'selected_us_gaap_usd': selected, 'concept_sources': {k: sources[k] for k in selected}}
    elif taxonomy != 'us-gaap' or 'reporting_currency' in result:
        result['financial_acquisition'] = 'SEC_FOREIGN_COMPANY_FACTS'
        proof = {'selected_consolidated_facts': selected, 'taxonomy': taxonomy, 'currency': currency,
                 'raw_response_sha256': digest(facts)}
    else:
        proof = {'selected_us_gaap_usd': selected, 'raw_response_sha256': digest(facts)}
    fsha = store_json(root, fact_url, proof, now.isoformat())
    selected_accns={r['accn'] for rows in selected.values() for r in rows}
    ssha=store_json(root,sub_url,{'accepted_filings':{k:v for k,v in accepted.items() if k in selected_accns},
                                'raw_response_sha256':digest(submissions)},now.isoformat())
    result.update(evidence_sha256=fsha,submissions_sha256=ssha,source=fact_url,cik=cik)
    if include_documents:
        result['official_documents']=collect_documents(submissions,cik,at,now,root,symbol=symbol,
                                                        include_foreign='reporting_currency' in result)
    return result


def collect_company_documents(symbol,at,now,root=Path('input'),fetch=public_json,*,cik=None):
    """Qualitative source acquisition only: NEVER a substitute financial PASS."""
    if cik is None:
        mapping=load_ticker_map(fetch)
        matches=[r for r in mapping.values() if r['ticker'].replace('-','.')==symbol]
        if len(matches)!=1:raise ValueError('SEC ticker mapping unavailable or ambiguous')
        cik=matches[0]['cik_str']
    cik=f'{int(cik):010d}'
    url=f'https://data.sec.gov/submissions/CIK{cik}.json'
    submissions=fetch(url)
    if int(submissions['cik'])!=int(cik):raise ValueError('SEC entity mismatch')
    sha=store_json(root,url,{'accepted_filings':accepted_filings(submissions,at),
                           'raw_response_sha256':digest(submissions)},now.isoformat())
    return {'symbol':symbol,'cik':cik,'source':url,'submissions_sha256':sha,
            'financial_status':'NOT_EVALUATED_SOURCE_REVIEW_ONLY',
            'official_documents':collect_documents(submissions,cik,at,now,root,symbol=symbol)}


def collect_documents(submissions, cik, at, now, root, symbol=None, clock=None, *, include_foreign=False):
    """Archive latest official filings and 99.1 earnings exhibits for review.

    Source collection is automatic. It does not itself assert guidance, explain
    a stock-price decline, or prove the absence of business impairment.
    """
    from html.parser import HTMLParser
    from urllib.parse import urljoin
    class DocumentParser(HTMLParser):
        def __init__(self):
            super().__init__();self.parts=[];self.links=[];self.skip=0;self.anchor=None
            self.rows=[];self.exhibit_links=[]
        def handle_starttag(self,tag,attrs):
            attrs=dict(attrs)
            if tag in ('script','style'):
                self.skip+=1
            if tag=='a':
                self.anchor=[attrs.get('href',''),'']
            if tag=='tr':self.rows.append([[],[]])
        def handle_endtag(self,tag):
            if tag in ('script','style'):
                self.skip=max(0,self.skip-1)
            if tag=='a' and self.anchor is not None:
                self.links.append(tuple(self.anchor));self.anchor=None
                for row in self.rows:row[1].append(self.links[-1][0])
            if tag=='tr' and self.rows:
                text,links=self.rows.pop()
                label=' '.join(text).strip()
                if (re.search(r'(?<![\d.])99\s*[.\-]\s*0?1(?!\d)', label) or
                        re.match(r'^(?:Exhibit\s+)?99\s+(?:Press\s+Release|Earnings\s+Release)\b',label,re.I)):
                    self.exhibit_links.extend(links)
        def handle_data(self,data):
            if not self.skip:
                self.parts.append(data)
            if self.anchor is not None:
                self.anchor[1]+=data
            for row in self.rows:row[0].append(data)
    recent=submissions['filings']['recent'];items=[]
    forms = ('8-K', '10-Q', '10-K', '10-Q/A', '10-K/A')
    if include_foreign:
        forms += (*FOREIGN_FORMS, '6-K/A', '20-F/A', '40-F/A')
    for i,acc in enumerate(recent['accessionNumber']):
        accepted=recent['acceptanceDateTime'][i]
        if timestamp_ns(accepted)>timestamp_ns(at.isoformat()) or recent['form'][i] not in forms:
            continue
        fields=recent.get('items',[])
        earnings=recent['form'][i]=='8-K' and i<len(fields) and '2.02' in fields[i]
        priority=0 if earnings else 1 if recent['form'][i]!='8-K' else 2
        items.append((priority,accepted,acc,recent['primaryDocument'][i]))
    ordered=sorted(items,key=lambda x:(-x[0],x[1]),reverse=True)
    items=[];counts={}
    for item in ordered:
        if counts.get(item[0],0)>=2:continue
        counts[item[0]]=counts.get(item[0],0)+1
        items.append(item)
    result=[];attempts=0
    for priority,published,acc,name in items:
        if attempts>=8:
            result.append({"status":"DEFERRED_SOURCE_BUDGET"});break
        base='https://www.sec.gov/Archives/edgar/data/'+str(int(cik))+'/'+acc.replace('-','')+'/'
        queue=[urljoin(base,name)];seen=set()
        while queue and len(seen)<3 and attempts<8:
            url=queue.pop(0)
            if url in seen or not url.startswith(base):
                continue
            seen.add(url)
            try:
                attempts+=1
                req=Request(url,headers={'User-Agent':sec_user_agent()})
                time.sleep(0.2)
                with sec_open(req,timeout=10) as response:
                    if not response.url.startswith(base):
                        raise ValueError('unexpected archive redirect')
                    raw=response.read(MAX_SEC_DOCUMENT_BYTES+1)
                    if len(raw)>MAX_SEC_DOCUMENT_BYTES:
                        raise ValueError('source too large; do not silently truncate')
                parser=DocumentParser();parser.feed(raw.decode('utf-8',errors='replace'))
                text=' '.join(' '.join(parser.parts).split())
                retrieved=clock() if clock else datetime.now(now.tzinfo)
                document={'source':url,'published_at':published,'retrieved_at':retrieved.isoformat(),
                          'official_source_verified':True,'text':text,'raw_sha256':hashlib.sha256(raw).hexdigest()}
                document['issuer_cik']=str(int(cik))
                if symbol is not None:document['issuer_symbol']=symbol
                sha=digest(document);path=root/'official_documents'/f'{sha}.json'
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text(json.dumps(document,ensure_ascii=False),encoding='utf-8')
                result.append({'source':url,'evidence_sha256':sha,'published_at':published,'status':'ARCHIVED_NOT_REVIEWED'})
                for href,label in parser.links:
                    if '99.1' in label or '99.01' in label or '99-1' in href.lower() or 'ex99' in href.lower():
                        queue.append(urljoin(url,href))
                # SEC exhibit numbers are often in a separate table cell from
                # the descriptive link (RRX/QXO); never follow unrelated rows.
                queue.extend(urljoin(url,href) for href in parser.exhibit_links)
            except Exception as exc:
                result.append({'source':url,'status':'UNVERIFIED','reason':type(exc).__name__})
    return result


def verify_review_documents(review, root, names=None, financials=None):
    """Check archived quotation/provenance; semantic assertions remain explicit."""
    for name in names or ('guidance_not_lowered','decline_explanation_verified','no_material_business_impairment','next_earnings'):
        item=review[name]
        sha=item['evidence_sha256']
        if len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha):
            raise ValueError('invalid document hash')
        document=json.loads((root/'official_documents'/f'{sha}.json').read_text())
        if digest(document)!=sha or document['source']!=item['source']:
            raise ValueError('official document provenance mismatch')
        if financials is not None and financials.get('symbol')!=review['symbol']:
            raise ValueError('official review financial identity mismatch')
        if document.get('issuer_symbol',review['symbol'])!=review['symbol']:
            raise ValueError('official document issuer mismatch')
        url=urlparse(document['source'])
        if url.scheme=='https' and url.netloc=='www.sec.gov':
            match=re.fullmatch(r'/Archives/edgar/data/([1-9][0-9]*)/[0-9]+/[^/]+',url.path)
            if not match or url.query or url.fragment or '%' in url.path or '..' in url.path:
                raise ValueError('official SEC document URL invalid')
            # Existing archives without symbol metadata may be bound using the
            # current financial packet's independently resolved SEC identity.
            cik=financials.get('cik') if financials is not None else document.get('issuer_cik')
            if not cik or int(cik)!=int(match[1]):
                raise ValueError('official SEC document entity mismatch')
            if financials is None and document.get('issuer_symbol')!=review['symbol']:
                raise ValueError('official SEC document issuer not bound')
        elif document.get('source_kind') == 'VERIFIED_PUBLIC_NEWS':
            if (url.scheme != 'https' or url.netloc not in
                    ('finance.yahoo.com', 'www.reuters.com', 'reuters.com',
                     'www.businesswire.com', 'www.globenewswire.com', 'www.prnewswire.com')
                    or not url.path or url.fragment
                    or document.get('issuer_symbol') != review['symbol']
                    or document.get('public_source_verified') is not True):
                raise ValueError('public news provenance mismatch')
        else:
            from issuer_ir import verify_document
            if not verify_document(review['symbol'],document):
                raise ValueError('official issuer IR provenance mismatch')
        if item['excerpt'] not in document['text'] or not item['excerpt'].strip():
            raise ValueError('review excerpt missing from archived document')
        if document.get('published_at')!=item['published_at'] or timestamp_ns(document['published_at'])>timestamp_ns(document['retrieved_at']):
            raise ValueError('official document publication metadata mismatch')
        if timestamp_ns(document['retrieved_at']) > timestamp_ns(item['checked_at']):
            raise ValueError('review precedes source acquisition')
        if document.get('source_kind') != 'VERIFIED_PUBLIC_NEWS' or url.netloc == 'www.sec.gov':
            if document.get('official_source_verified') is not True:
                raise ValueError('issuer/SEC official source not verified')
    if names is None or 'next_earnings' in names:
        earnings = review.get('next_earnings', {})
        if earnings.get('previous_earnings_date'):
            prior = earnings.get('previous_earnings_evidence')
            if not isinstance(prior, dict) or prior.get('excerpt') != earnings.get('previous_earnings_excerpt'):
                raise ValueError('previous earnings requires archived evidence')
            if timestamp_ns(prior['checked_at']) > timestamp_ns(earnings['checked_at']):
                raise ValueError('previous earnings evidence checked too late')
            verify_review_documents({**review, 'previous_earnings': prior}, root,
                                    names=('previous_earnings',), financials=financials)
        dates = earnings.get('alternative_estimated_dates', [])
        evidence = earnings.get('alternative_estimated_evidence', [])
        if len(dates) != len(evidence):
            raise ValueError('alternative estimates require archived evidence')
        if dates:
            from strategy_rules import quoted_earnings_date
            for day, item in zip(dates, evidence):
                if quoted_earnings_date({**item, 'date': day}) != day:
                    raise ValueError('alternative estimated date mismatch')
                if timestamp_ns(item['checked_at']) > timestamp_ns(earnings['checked_at']):
                    raise ValueError('alternative estimate checked too late')
                verify_review_documents({**review, 'estimated_earnings': item}, root,
                                        names=('estimated_earnings',), financials=financials)
    return review
