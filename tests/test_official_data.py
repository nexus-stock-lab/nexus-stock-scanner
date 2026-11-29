import copy
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
from urllib.error import HTTPError
from historical_probe import decision
from official_data import (EXCHANGE_MAP_URL, TICKER_MAP_URL, accepted_filings, collect_financials,
                           extract_financials, foreign_financials, load_ticker_map, public_json,
                           quarter_values, sec_user_agent)

AT=decision('2026-10-23T23:45:00+09:00')

def filings():
    return {'filings':{'recent':{'accessionNumber':['a','b','future'],
           'acceptanceDateTime':['2026-08-01T20:00:00Z','2025-08-01T20:00:00Z','2026-10-23T20:00:00Z'],
           'form':['10-Q','10-Q','10-Q'],'reportDate':['2026-06-30','2025-06-30','2026-09-30']}}}

def factrows(current,prior):
    return [{'start':'2026-04-01','end':'2026-06-30','val':current,'accn':'a','form':'10-Q'},
            {'start':'2025-04-01','end':'2025-06-30','val':prior,'accn':'b','form':'10-Q'}]

def facts():
    return {'facts':{'us-gaap':{'Revenues':{'units':{'USD':factrows(110,100)}},
                              'OperatingIncomeLoss':{'units':{'USD':factrows(-5,-10)}}}}}

class OfficialDataTests(unittest.TestCase):
    def test_companyconcept_falls_back_and_archives_matching_comparisons(self):
        mapping = {'0': {'ticker': 'TEST', 'cik_str': 1}}
        submission = {**filings(), 'cik': 1}
        calls = []

        def fetch(url):
            calls.append(url)
            if '/submissions/' in url:
                return submission
            if '/companyfacts/' in url:
                raise HTTPError(url, 503, 'unavailable', None, None)
            tag = url.rsplit('/', 1)[-1].removesuffix('.json')
            if tag not in facts()['facts']['us-gaap']:
                raise HTTPError(url, 404, 'tag unavailable', None, None)
            return {'cik': 1, 'taxonomy': 'us-gaap', 'tag': tag,
                    **facts()['facts']['us-gaap'][tag]}

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = collect_financials('TEST', AT, AT, root, fetch, mapping, include_documents=False)
            evidence = json.loads((root/'official_evidence'/(output['evidence_sha256']+'.json')).read_text())
        self.assertEqual(output['financial_acquisition'], 'SEC_COMPANY_CONCEPT')
        self.assertEqual((output['revenue'], output['prior_revenue']), (110, 100))
        self.assertEqual(output['comparison_accessions'], ['a', 'b'])
        self.assertEqual(set(evidence['payload']['concept_sources']), {'Revenues', 'OperatingIncomeLoss'})
        self.assertEqual(len(calls), 7)

    def test_foreign_latest_filing_requires_same_accession_and_currency(self):
        submission = {'filings': {'recent': {'accessionNumber': ['a', 'future'],
                                              'acceptanceDateTime': ['2026-08-01T00:00:00Z', '2026-10-24T00:00:00Z'],
                                              'reportDate': ['', ''], 'form': ['6-K', '6-K']}}}
        def rows(current, prior):
            return [{**row, 'form': '6-K', 'accn': 'a'} for row in factrows(current, prior)]
        gaap = {'Revenue': {'units': {'EUR': rows(110, 100)}},
                'ProfitLossFromOperatingActivities': {'units': {'EUR': rows(-5, -10)}}}
        alternate = {'facts': {'ifrs-full': gaap}}
        result = foreign_financials('TEST', alternate, submission, AT, AT)
        self.assertEqual((result['reporting_currency'], result['comparison_accessions']), ('EUR', ['a']))
        self.assertTrue(result['quality']['pass'])
        conflict = copy.deepcopy(alternate)
        conflict['facts']['ifrs-full']['Revenue']['units']['EUR'][1]['accn'] = 'future'
        with self.assertRaisesRegex(ValueError, 'latest foreign SEC filing lacks'):
            foreign_financials('TEST', conflict, submission, AT, AT)
        submission['filings']['recent']['acceptanceDateTime'][1] = '2026-10-21T00:00:00Z'
        with self.assertRaisesRegex(ValueError, 'latest foreign SEC filing lacks'):
            foreign_financials('TEST', alternate, submission, AT, AT)

    def test_sec_json_retries_transient_failure_after_provider_delay(self):
        response = io.BytesIO(b'{"cik": 1}')
        response.url = TICKER_MAP_URL
        unavailable = HTTPError(TICKER_MAP_URL, 503, 'unavailable', {'Retry-After': '3'}, None)
        with patch('official_data.sec_user_agent', return_value='Nexus contact@example.com'), \
             patch('official_data.sec_open', side_effect=[unavailable, response]) as open_sec, \
             patch('official_data.time.sleep') as sleep:
            self.assertEqual(public_json(TICKER_MAP_URL), {'cik': 1})
        self.assertEqual(open_sec.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.2, 3])

    def test_sec_ticker_map_falls_back_to_exchange_mapping(self):
        calls = []

        def fetch(url):
            calls.append(url)
            if url == TICKER_MAP_URL:
                return {}
            return {'fields': ['ticker', 'exchange', 'cik'],
                    'data': [['TEST', 'NYSE', 1], ['TEST', 'Nasdaq', 1]]}

        self.assertEqual(load_ticker_map(fetch), {'0': {'ticker': 'TEST', 'cik_str': 1}})
        self.assertEqual(calls, [TICKER_MAP_URL, EXCHANGE_MAP_URL])

    def test_asof_accepted_filing_no_future_report(self):
        self.assertNotIn('future',accepted_filings(filings(),AT))
        result=extract_financials('TEST',facts(),filings(),AT,AT.isoformat(),'a'*64)
        self.assertEqual(result['period_end'],'2026-06-30')
        self.assertTrue(result['quality']['pass'])
    def test_revenue_not_enough_if_income_deteriorates(self):
        f=facts();f['facts']['us-gaap']['OperatingIncomeLoss']['units']['USD']=factrows(-15,-10)
        r=extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
        self.assertFalse(r['quality']['pass'])
    def test_missing_latest_quarter_never_falls_back_to_old(self):
        s=filings();s['filings']['recent']['acceptanceDateTime'][2]='2026-10-23T13:00:00Z'
        with self.assertRaises(ValueError):extract_financials('TEST',facts(),s,AT,AT.isoformat(),'a'*64)
    def test_cumulative_six_month_fact_not_treated_as_quarter(self):
        f=facts();f['facts']['us-gaap']['Revenues']['units']['USD'][0]['start']='2026-01-01'
        with self.assertRaises(ValueError):extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
    def test_conflicting_restatement_blocks(self):
        f=facts();rows=f['facts']['us-gaap']['Revenues']['units']['USD'];rows.append({**rows[0],'val':111})
        with self.assertRaises(ValueError):extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
    def test_q4_is_annual_minus_nine_months(self):
        units=[{'start':'2025-01-01','end':'2025-12-31','val':450,'accn':'a','form':'10-K'},
               {'start':'2025-01-01','end':'2025-09-30','val':320,'accn':'b','form':'10-Q'}]
        values=quarter_values(units,{'a':{'accepted_at':'2026-02-01T00:00:00Z'},'b':{'accepted_at':'2025-11-01T00:00:00Z'}})
        self.assertEqual(values[0]['val'],130)
        self.assertEqual(values[0]['start'],'2025-10-01')

    def test_unrelated_old_revision_does_not_block_current_comparison(self):
        f=facts()
        for tag in ('Revenues','OperatingIncomeLoss'):
            f['facts']['us-gaap'][tag]['units']['USD'].extend([
                {'start':'2023-04-01','end':'2023-06-30','val':1,'accn':'a','form':'10-Q'},
                {'start':'2023-04-01','end':'2023-06-30','val':2,'accn':'b','form':'10-Q'}])
        result=extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
        self.assertEqual(result['revenue'],110)
        self.assertEqual(result['prior_revenue'],100)

    def test_comparison_year_revision_still_blocks(self):
        f=facts(); rows=f['facts']['us-gaap']['Revenues']['units']['USD']
        rows.append({**rows[1],'val':99})
        with self.assertRaisesRegex(ValueError,'conflicting reported quarter'):
            extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)

    def test_scoped_q4_still_uses_nine_month_input(self):
        units=[{'start':'2025-01-01','end':'2025-12-31','val':450,'accn':'a','form':'10-K'},
               {'start':'2025-01-01','end':'2025-09-30','val':320,'accn':'b','form':'10-Q'}]
        values=quarter_values(units,{'a':{'accepted_at':'2026-02-01T00:00:00Z'},
                                    'b':{'accepted_at':'2025-11-01T00:00:00Z'}},'2025-12-31')
        self.assertEqual([(r['start'],r['val']) for r in values],[('2025-10-01',130)])

    def test_latest_filing_complete_recast_comparison_uses_same_basis(self):
        f=facts()
        for tag,value in (('Revenues',105),('OperatingIncomeLoss',-6)):
            rows=f['facts']['us-gaap'][tag]['units']['USD']
            rows.append({**rows[1],'accn':'a','val':value})
        r=extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
        self.assertEqual((r['prior_revenue'],r['prior_operating_income']),(105,-6))
        self.assertEqual(r['comparison_basis'],'SAME_LATEST_FILING')
        self.assertEqual(r['comparison_accessions'],['a'])

    def test_incomplete_recast_does_not_mix_comparison_bases(self):
        f=facts();rows=f['facts']['us-gaap']['Revenues']['units']['USD']
        rows.append({**rows[1],'accn':'a','val':105})
        with self.assertRaisesRegex(ValueError,'conflicting reported quarter'):
            extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)

    def test_latest_filing_deterioration_never_falls_back_to_better_old_numbers(self):
        f=facts()
        for tag,value in (('Revenues',120),('OperatingIncomeLoss',-4)):
            rows=f['facts']['us-gaap'][tag]['units']['USD']
            rows.append({**rows[1],'accn':'a','val':value})
        r=extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)
        self.assertFalse(r['quality']['pass'])
        self.assertEqual(r['prior_revenue'],120)

    def test_conflict_inside_latest_filing_still_blocks(self):
        f=facts()
        for tag in ('Revenues','OperatingIncomeLoss'):
            rows=f['facts']['us-gaap'][tag]['units']['USD']
            rows.append({**rows[1],'accn':'a'})
        rows=f['facts']['us-gaap']['Revenues']['units']['USD']
        rows.append({**rows[-1],'val':101})
        with self.assertRaisesRegex(ValueError,'conflicting reported quarter'):
            extract_financials('TEST',f,filings(),AT,AT.isoformat(),'a'*64)


class SecContactTests(unittest.TestCase):
    def test_sec_redirect_is_rejected_before_forwarding_contact_header(self):
        from official_data import NoSecRedirect,sec_open
        from urllib.request import Request
        self.assertIsNone(NoSecRedirect().redirect_request(None,None,302,'Found',{},'https://other.example/'))
        with patch('official_data.build_opener') as opener:
            for url in ('http://www.sec.gov/file','https://user:secret@www.sec.gov/file',
                        'https://www.sec.gov:8443/file','https://data.sec.gov/file?key=secret'):
                with self.subTest(url=url),self.assertRaises(ValueError):sec_open(Request(url),timeout=1)
            opener.assert_not_called()

    def test_document_acquisition_records_actual_completion_and_identity(self):
        import json
        import tempfile
        from pathlib import Path
        from datetime import timedelta
        from official_data import collect_documents
        class Response:
            url='https://www.sec.gov/Archives/edgar/data/1/000000000126000001/report.htm'
            def read(self,limit):return b'<body>Official source fixture</body>'
            def __enter__(self):return self
            def __exit__(self,*args):pass
        submissions={'filings':{'recent':{'accessionNumber':['0000000001-26-000001'],
            'acceptanceDateTime':[(AT-timedelta(hours=1)).isoformat()],
            'form':['10-Q'],'primaryDocument':['report.htm']}}}
        completed=AT+timedelta(seconds=1)
        with tempfile.TemporaryDirectory() as d,patch('official_data.sec_user_agent',return_value='fixture'),\
                patch('official_data.sec_open',return_value=Response()),patch('official_data.time.sleep'):
            root=Path(d)
            result=collect_documents(submissions,'1',AT,AT-timedelta(minutes=1),root,
                                     symbol='TEST',clock=lambda:completed)
            archive=json.loads((root/'official_documents'/(result[0]['evidence_sha256']+'.json')).read_text())
            self.assertEqual(archive['retrieved_at'],completed.isoformat())
            self.assertEqual((archive['issuer_symbol'],archive['issuer_cik']),('TEST','1'))
    def test_missing_contact_blocks_without_inventing_identity(self):
        with patch.dict(os.environ,{},clear=True),self.assertRaisesRegex(ValueError,'SEC contact not configured'):
            sec_user_agent()

    def test_declared_contact_is_preserved(self):
        with patch.dict(os.environ,{'NEXUS_SEC_USER_AGENT':'NEXUS contact@example.org'}):
            self.assertEqual(sec_user_agent(),'NEXUS contact@example.org')

    def test_header_injection_and_url_only_identity_are_rejected_without_echo(self):
        for value in ('NEXUS contact@example.org\r\nX-Header: private',
                      'NEXUS https://github.com/nexus-stock-lab/nexus-stock-scanner'):
            with self.subTest(value=value),patch.dict(os.environ,{'NEXUS_SEC_USER_AGENT':value}):
                with self.assertRaises(ValueError) as error:
                    sec_user_agent()
                self.assertNotIn(value,str(error.exception))


class SourceOnlyAcquisitionTests(unittest.TestCase):
    def test_document_only_acquisition_never_manufactures_financial_quality(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from official_data import collect_company_documents
        from historical_probe import decision
        at=decision('2026-10-29T23:45:00+09:00')
        values={'https://www.sec.gov/files/company_tickers.json':{'0':{'ticker':'APLD','cik_str':1144879}},
                'https://data.sec.gov/submissions/CIK0001144879.json':{'cik':1144879,'filings':{'recent':{
                    'accessionNumber':[],'acceptanceDateTime':[],'form':[],'reportDate':[]}}}}
        with tempfile.TemporaryDirectory() as directory,patch('official_data.collect_documents',return_value=[]):
            result=collect_company_documents('APLD',at,at,Path(directory),fetch=values.__getitem__)
            self.assertEqual(result['financial_status'],'NOT_EVALUATED_SOURCE_REVIEW_ONLY')
            self.assertNotIn('quality',result);self.assertNotIn('revenue',result)
            self.assertEqual(result['cik'],'0001144879')
            values['https://data.sec.gov/submissions/CIK0001144879.json']['cik']=320193
            with self.assertRaisesRegex(ValueError,'SEC entity mismatch'):
                collect_company_documents('APLD',at,at,Path(directory),fetch=values.__getitem__)
