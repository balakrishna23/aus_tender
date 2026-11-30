"""Phase sign-off report: honest statuses and safe output.

The rendering test runs everywhere; the measurement test needs the disposable PostgreSQL test database."""
from datetime import date
import json
import os
from pathlib import Path
import tempfile
import unittest

from market_intelligence.acceptance import _criterion, write_acceptance


class AcceptanceRenderingTests(unittest.TestCase):
    def test_html_escapes_source_text_and_keeps_statuses(self):
        report = dict(as_of=date(2026, 11, 27), status='measured', summary={'2': {'owner_review': 1}},
                      criteria=[_criterion('2', 'Top 25 <agencies>', 'owner_review',
                                           rows=[dict(buyer='<script>alert(1)</script>', value_12m=1)])])
        with tempfile.TemporaryDirectory() as tmp:
            out = write_acceptance(report, tmp)
            page = Path(out['html']).read_text(encoding='utf-8')
            data = json.loads(Path(out['json']).read_text(encoding='utf-8'))
        self.assertNotIn('<script>', page)
        self.assertIn('&lt;script&gt;', page)
        self.assertIn('Needs your review', page)
        self.assertEqual(data['criteria'][0]['status'], 'owner_review')

    def test_rows_are_capped(self):
        self.assertEqual(len(_criterion('1', 'x', 'owner_review', rows=[{'a': i} for i in range(40)])['rows']), 25)


class RapSpotCheckTests(unittest.TestCase):
    def check(self, **summary):
        from market_intelligence.rap_documents import PARSER_REVISION
        base = dict(plans_checked=30, fields_checked=360, correct=340, wrong=12, unclear=8, accuracy=0.9659, by_field={})
        return dict(checked_on='2026-12-01', parser_revision=PARSER_REVISION, method='30 random matched plans',
                    summary=dict(base, **summary), wrong=[dict(organisation='Example', field='period')])

    def test_passing_check_goes_to_the_owner_never_met(self):
        from market_intelligence.acceptance import rap_spotcheck_criterion
        item = rap_spotcheck_criterion(self.check())
        self.assertEqual((item['status'], item['value'], item['target']), ('owner_review', 0.9659, 0.9))
        self.assertEqual(item['rows'], [dict(organisation='Example', field='period')])
        self.assertEqual(item['evidence']['unclear'], 8)

    def test_low_accuracy_small_sample_old_reader_or_no_check_is_not_met(self):
        from market_intelligence.acceptance import rap_spotcheck_criterion
        self.assertEqual(rap_spotcheck_criterion(self.check(accuracy=0.85))['status'], 'not_met')
        self.assertEqual(rap_spotcheck_criterion(self.check(plans_checked=20))['status'], 'not_met')
        old = dict(self.check(), parser_revision='rap-rules-1')
        self.assertEqual(rap_spotcheck_criterion(old)['status'], 'not_met')
        self.assertIn('repeat it', rap_spotcheck_criterion(old)['note'])
        self.assertEqual(rap_spotcheck_criterion(None, 0)['status'], 'not_met')

    def test_recorded_check_file_is_well_formed(self):
        from market_intelligence.acceptance import RAP_SPOTCHECK, load_rap_spotcheck
        check = load_rap_spotcheck()
        if check is None:
            self.skipTest('no spot check recorded')
        s = check['summary']
        self.assertEqual(s['fields_checked'], s['correct'] + s['wrong'] + s['unclear'])
        self.assertAlmostEqual(s['accuracy'], round(s['correct'] / (s['correct'] + s['wrong']), 4))
        self.assertEqual(len(check['wrong']), s['wrong'])
        self.assertNotRegex(RAP_SPOTCHECK.read_text(encoding='utf-8'), r'@|\b0[2-9]\d{8}\b')   # no emails or phones


@unittest.skipUnless(os.getenv('ILLOURA_MARKET_TEST_DATABASE_URL'), 'Disposable PostgreSQL test database not configured')
class AcceptanceDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from market_intelligence.db import engine, migrate
        cls.engine = engine(os.environ['ILLOURA_MARKET_TEST_DATABASE_URL'])
        if cls.engine.url.database != 'illoura_market_test':
            raise RuntimeError('Integration tests require the dedicated illoura_market_test database')
        migrate(cls.engine)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def test_measures_without_claiming_unmeasured_criteria(self):
        from market_intelligence.acceptance import build_acceptance
        report = build_acceptance(self.engine, date(2026, 11, 27))
        statuses = {c['status'] for c in report['criteria']}
        self.assertTrue(statuses <= {'met', 'not_met', 'owner_review', 'not_measurable_here'})
        by_spec = {c['spec']: c for c in report['criteria']}
        self.assertEqual(by_spec['Tests pass']['status'], 'not_measurable_here')
        # A recorded spot check is the owner's to accept; it is never reported as met.
        self.assertIn(by_spec['Extraction is spot-checked on 30 RAPs with at least 90% field accuracy']['status'],
                      ('not_met', 'owner_review'))
        for item in report['criteria']:
            if item['spec'].endswith('look plausible to me') or item['spec'].endswith('reviewed by me'):
                self.assertNotEqual(item['status'], 'met')


if __name__ == '__main__':
    unittest.main()
