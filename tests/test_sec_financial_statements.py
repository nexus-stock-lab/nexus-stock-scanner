import unittest
from datetime import date

from lxml import html

from sec_financial_statements import archived_statement, extract_statement


QUARTER_END = date(2026, 9, 30)
PAGE = '''
<p>Unaudited condensed consolidated statements of income</p>
<p>(In thousands of Brazilian reais)</p>
<table>
<tr><td></td><th colspan="2">Three-month periods ended</th><th colspan="2">Nine-month periods ended</th></tr>
<tr><td></td><td>September 30, 2026</td><td>September 30, 2025</td><td>September 30, 2026</td><td>September 30, 2025</td></tr>
<tr><td>Revenue</td><td>985,161</td><td>928,505</td><td>2,969,970</td><td>2,784,265</td></tr>
<tr><td>Operating income</td><td>(304,800)</td><td>-277,433</td><td>996,262</td><td>935,188</td></tr>
</table>'''
LATEST = '0000000001-26-000011'
EARLIER = '0000000001-26-000010'


class SecFiledStatementTests(unittest.TestCase):
    def test_reads_signed_quarter_values_and_explicit_currency(self):
        figures = extract_statement(html.fromstring(PAGE), QUARTER_END)
        self.assertEqual(figures['currency'], 'BRL')
        self.assertEqual(figures['amounts'], ['985161000', '928505000', '-304800000', '-277433000'])

    def test_holds_nonconsolidated_adjusted_cumulative_and_ambiguous_statements(self):
        for content in (PAGE.replace('consolidated ', ''), PAGE.replace('Operating income', 'Adjusted operating income'),
                        PAGE.replace('Three-month', 'Six-month'), PAGE + PAGE, PAGE.replace('Brazilian reais', 'EPS')):
            with self.subTest(content=content):
                self.assertIsNone(extract_statement(html.fromstring(content), QUARTER_END))

    def test_only_proven_governance_item_can_be_skipped(self):
        filings = {LATEST: {'form': '6-K', 'report_date': '', 'accepted_at': '2026-11-25T00:00:00Z'},
                   EARLIER: {'form': '6-K', 'report_date': str(QUARTER_END), 'accepted_at': '2026-11-12T00:00:00Z'}}
        submissions = {'filings': {'recent': {'accessionNumber': [LATEST, EARLIER],
                                             'primaryDocument': ['later.htm', 'other.htm']}}}
        documents = {'later.htm': b'<a href="ex99-1.htm">Results of Extraordinary General Meeting</a>',
                     'ex99-1.htm': b'<p>Results of Extraordinary General Meeting</p><p>Appointment of auditor.</p>',
                     'other.htm': PAGE.encode()}
        def fetch(url):
            return documents[url.rsplit('/', 1)[1]]

        result = archived_statement(1, submissions, filings, fetch)
        self.assertEqual(result['accession'], EARLIER)
        self.assertEqual(result['newer_governance_filings'][0]['accession'], LATEST)
        documents['ex99-1.htm'] += b' Restatement of quarterly revenue.'
        self.assertIsNone(archived_statement(1, submissions, filings, fetch))
