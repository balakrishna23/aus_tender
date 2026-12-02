"""Offline RAP document rules. Source excerpts are deliberately only a few lines."""
from datetime import date
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from market_intelligence import rap_documents as R

AECOM_SPEND = ('Allocate at least 2% of AECOM Australia spend to be with First Nations businesses '
               '(in line with our Procurement Strategy). September 2026, 2027, 2028 Regional Procurement Operations Lead, ANZ')
AECOM_BUSINESSES = ('Maintain commercial relationships with 40 Aboriginal and/or Torres Strait Islander businesses. '
                    'September 2026, 2027, 2028 Regional Procurement Operations Lead, ANZ')
AECOM_EMPLOYMENT = ('Work towards a target of 1% of total Australian staff base to be First Nations people. '
                    'December 2026, 2027, 2028')
DELOITTE_EMPLOYMENT = ('\u2022 Increase First Nations peoples FTE employment from 0.03% (3) in baseline year 2020, '
                       'to a more representative level of at least 0.3% (30).\nMay 2027 Director, Talent')
NIAA = 'Develop internal protocols for handling\ncommunity data requests.\n1st Quarter\n2027 - ongoing\nGrants & Finance Group'


def directory(**kwargs):
    return dict(dict(record_key='fixture-rap',organisation='AECOM Australia',rap_type='Stretch',
                     period_as_published='March 2026 to March 2029'),**kwargs)


def page(body):
    return 'AECOM Australia\nStretch Reconciliation Action Plan\nMarch 2026 - March 2029\nAction Deliverable Timeline Responsibility\n'+body


class Rules(unittest.TestCase):
    def analyse(self, body):
        return R.analyse([page(body)],directory())

    def test_aecom_targets_timelines_responsibilities(self):
        findings = self.analyse('\n'.join([AECOM_SPEND,AECOM_BUSINESSES,AECOM_EMPLOYMENT]))
        self.assertEqual(findings['match_status'],'matched')
        spend, suppliers, employment = findings['commitments']
        self.assertEqual((spend['category'],spend['target_kind'],spend['target_value']),('procurement','percent',Decimal(2)))
        self.assertEqual(spend['timeline'],'September 2026, 2027, 2028')
        self.assertEqual(spend['responsibility'],'Regional Procurement Operations Lead, ANZ')
        self.assertEqual((suppliers['category'],suppliers['target_kind'],suppliers['target_value']),('supplier_relationships','count',Decimal(40)))
        self.assertEqual((employment['category'],employment['target_value']),('employment',Decimal(1)))
        self.assertTrue(all(c['quote']==c['deliverable'] and c['page']==1 for c in findings['commitments']))

    def test_wrapped_bullets_future_target_and_count(self):
        rows=self.analyse(DELOITTE_EMPLOYMENT)['commitments']
        self.assertEqual([(r['target_kind'],r['target_value']) for r in rows],[('percent',Decimal('0.3')),('count',Decimal(30))])
        self.assertTrue(all(r['category']=='employment' and r['responsibility']=='Director, Talent' for r in rows))
        wrapped=AECOM_SPEND.replace('businesses (','businesses\n(')
        self.assertEqual(self.analyse(wrapped)['commitments'][0]['deliverable'],self.analyse(AECOM_SPEND)['commitments'][0]['deliverable'])

    def test_membership_is_not_certification_and_cultural_training_not_employment(self):
        rows=self.analyse('Maintain our Supply Nation membership. October 2026 Regional Procurement Lead\n'
                          'Ensure 95% of all staff complete cultural learning. December 2026 Director, Talent')['commitments']
        self.assertEqual(rows[0]['category'],'supply_nation')
        self.assertEqual(rows[1]['category'],'other')
        # rules-7 (1 Dec spot check): looking into membership is not a commitment to hold it.
        for maybe in ('Investigate Supply Nation membership.', 'Continue to investigate Supply Nation membership.'):
            self.assertEqual(R.category(maybe),'other')

    def test_money_and_counts(self):
        for money,expected in [('$2 million',2000000),('$1.5m',1500000),('$500,000',500000),('$2bn',2000000000),('$50k',50000)]:
            self.assertEqual(R.targets('Allocate '+money+' procurement spend.')[0],('money',Decimal(expected),'AUD'))
        self.assertEqual(R.targets('Recruit 20 First Nations employees.')[0],('count',Decimal(20),'employees'))

    def test_numbered_items_role_before_abbreviated_timeline(self):
        rows=self.analyse('1. Establish and\nmaintain relationships.\n1.1. Develop and implement an engagement guide for external partners.\n'
                          'Manager, Office of the\nExecutive Director\nOct 2026\n'
                          '1.2. Aboriginal partners to guide one formal partnership each year.\nExecutive Director Apr 2027,\n2028, 2029')['commitments']
        self.assertEqual([(r['timeline'],r['responsibility']) for r in rows],
                         [('Oct 2026','Manager, Office of the Executive Director'),('Apr 2027, 2028, 2029','Executive Director')])
        self.assertTrue(rows[0]['deliverable'].startswith('Develop and implement'))
        self.assertIsNone(R.TIMELINE.search('Market 2026 and Decision 2027'))

    def test_numbered_deliverable_cadence_and_stacked_dates(self):
        rows=self.analyse('1. Our community team to grow Indigenous supplier spend 10% year-on-year\nMonitor quarterly\nDecember 2025\n'
                          'March, June, September, December 2026\nMarch, June 2027\nGeneral Manager, Procurement')['commitments']
        r=rows[0]
        self.assertEqual(r['deliverable'],'Our community team to grow Indigenous supplier spend 10% year-on-year')
        self.assertEqual(r['timeline'],'Monitor quarterly December 2025 March, June, September, December 2026 March, June 2027')
        self.assertEqual((r['responsibility'],r['category'],r['target_value']),('General Manager, Procurement','procurement',Decimal('10')))

    def test_column_separated_table_keeps_undated_deliverables(self):
        rows=R.commitments(['Action 1: Establish relationships with communities\nMay\n2023, 2024, 2025\nJuly\n2023, 2024, 2025\n'
                            'Engage with First Nations organisations to co-design programs.\nShare the engagement plan with all staff each year.'])
        self.assertEqual([(r['deliverable'][:6],r['timeline']) for r in rows],[('Engage',None),('Share ',None)])

    def test_type_beyond_cover_period_inner_page_states_and_bad_page(self):
        pages=['Commonwealth Example','Message from our CEO','Our Stretch Reconciliation Action Plan sets out','Our Stretch RAP',
               'This plan runs from July 2024 to June 2027']
        self.assertEqual(R.detect_type(pages),'Stretch')
        self.assertEqual(R.detect_period(pages),'July 2024 to June 2027')
        self.assertTrue(R.organisation_found('SA Department for Education','Government of South Australia Department for Education'))
        class Page:
            def __init__(self,text):self.text=text
            def extract_text(self):
                if self.text is None:raise RuntimeError('Reached maximum number of tokens per stream')
                return self.text
        with patch('pypdf.PdfReader',return_value=MagicMock(pages=[Page('One'),Page(None),Page('Three')])):
            self.assertEqual(R.page_texts('ignored.pdf'),['One','','Three'])

    def test_rules_6_numbered_activities_with_owner_lines(self):
        # CommBank Elevate layout (short excerpt): numbered activities, timeline in brackets, owner line per group.
        page_text = ('Business Success and Growth.\nReconciliation Priorities FY26-28 RAP Activities and Implementation\n'
                     '7. First Nations Supplier Diversity\nFirst Nations Lead Team: Indigenous Procurement\nand Engagement (FS)\n'
                     '7.4 Investigate opportunities to work with\nsuppliers in regional areas (June 2028).\n'
                     '7.5 Spend a cumulative $100m with First Nations businesses between 1 July 2025 and 30\n'
                     'June 2028, (including Direct and Directed spend), and report progress annually (annual).\n'
                     '8. First Nations Business Banking\nFirst Nations Lead Team: Indigenous Business\nBanking (BB)\n'
                     '8.1 P\nartner with Supply Nation to jointly deliver the Indigenous Business Education Series (annual).\n'
                     'Reconciliation Action Plan FY26-28 21')
        rows = R.commitments([page_text])
        self.assertEqual([(r['timeline'], r['responsibility']) for r in rows],
                         [('June 2028', 'Indigenous Procurement and Engagement (FS)'),
                          ('annual', 'Indigenous Procurement and Engagement (FS)'),
                          ('annual', 'Indigenous Business Banking (BB)')])
        spend = rows[1]
        self.assertEqual((spend['category'], spend['target_kind'], spend['target_value']), ('procurement', 'money', Decimal(100000000)))
        self.assertTrue(spend['deliverable'].endswith('report progress annually'))
        self.assertTrue(rows[2]['deliverable'].startswith('Partner with Supply Nation'))

    def test_rules_6_standard_tables_keep_the_table_reader(self):
        # SA Water: a Reconciliation Australia column table with "(annually)" cells is not the activity layout.
        table = ('Timeline Responsibility (Job title)\n37.1 Complete the annual RAP questionnaire.\n37.2 Publicly report.\n'
                 '37.3 Submit a report.\n37.1 - 30 September\n(annually)\n37.4 - January 2025\n(quarterly)')
        self.assertIsNone(R.numbered_activities(table))
        self.assertIsNone(R.numbered_activities('Our plan (2025) and goals (2026) in prose.'))

    def test_scanned_plans_are_read_with_ocr_when_the_tools_exist(self):
        class Page:
            def __init__(self, text): self.text = text
            def extract_text(self): return self.text
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] == 'tesseract':
                return MagicMock(stdout='Barwon Water Stretch Reconciliation Action Plan\npage ' + cmd[1][-5])
            return MagicMock(stdout='')
        reader = MagicMock(pages=[Page(''), Page(' '), Page('A real text page with more than forty characters in it.')])
        with patch('pypdf.PdfReader', return_value=reader), patch.object(R, 'ocr_tools', return_value=True), \
                patch.object(R.subprocess, 'run', side_effect=run):
            texts = R.page_texts('scan.pdf')
        self.assertEqual(texts[0], 'Barwon Water Stretch Reconciliation Action Plan\npage 1')
        self.assertTrue(texts[1].endswith('page 2'))
        self.assertTrue(texts[2].startswith('A real text page'))   # pages with text are not re-read
        self.assertEqual(calls, ['pdftoppm', 'tesseract', 'pdftoppm', 'tesseract'])
        # Without the tools (or with OCR off) a scanned plan is returned as before.
        with patch('pypdf.PdfReader', return_value=reader), patch.object(R, 'ocr_tools', return_value=False):
            self.assertEqual(R.page_texts('scan.pdf')[0], '')
        self.assertFalse(R.scanned(['A real text page with more than forty characters in it.'] * 3))

    def test_garbled_text_layers_are_read_with_ocr(self):
        # Rules-11, YFS: the font maps glyphs to other characters ("Review and update" -> "\x88øžĕøs\x02Ñıñ\x02ūŔñÑťø").
        cipher = ('\x88øžĕøs\x02Ñıñ\x02ūŔñÑťø\x02\x03êĺŗĕČĕıÑĩ\x02Ñıñ\x02\x96ĺŗŗøŜ\x02\x8dťŗÑĕť\x02HŜĩÑıñøŗ\x02'
                  'Ŕŗĺëūŗøİøıť\x02ŜťŗÑťøČƅ\n') * 6
        plain = 'Review and update the Aboriginal and Torres Strait Islander procurement strategy each year. ' * 4
        self.assertTrue(R.garbled('Action Deliverable Timeline Responsibility\n' + cipher))
        self.assertFalse(R.garbled(plain))
        self.assertFalse(R.garbled('Café résumé naïve. ' * 20))
        self.assertFalse(R.garbled('ĺıñūëť'))   # too little text to judge

        class Page:
            def __init__(self, text): self.text = text
            def extract_text(self): return self.text
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd[0])
            return MagicMock(stdout='Review and update procurement strategy' if cmd[0] == 'tesseract' else '')
        reader = MagicMock(pages=[Page(plain), Page(cipher), Page(plain)])
        with patch('pypdf.PdfReader', return_value=reader), patch.object(R, 'ocr_tools', return_value=True), \
                patch.object(R.subprocess, 'run', side_effect=run):
            texts = R.page_texts('yfs.pdf')
        self.assertEqual(texts[1], 'Review and update procurement strategy')
        self.assertTrue(texts[0].startswith('Review and update the Aboriginal'))   # readable pages keep their text
        self.assertEqual(calls, ['pdftoppm', 'tesseract'])
        with patch('pypdf.PdfReader', return_value=reader), patch.object(R, 'ocr_tools', return_value=False):
            self.assertTrue(R.garbled(R.page_texts('yfs.pdf')[1]))   # without the tools the text layer is kept
        # The plain-letter table header of a garbled page is kept when OCR does not read it, so the page is a table.
        reader = MagicMock(pages=[Page(plain), Page('Action Deliverable Timeline Responsibility\n' + cipher)])
        with patch('pypdf.PdfReader', return_value=reader), patch.object(R, 'ocr_tools', return_value=True), \
                patch.object(R.subprocess, 'run', side_effect=run):
            texts = R.page_texts('yfs.pdf')
        self.assertEqual(texts[1], 'Action Deliverable Timeline Responsibility\nReview and update procurement strategy')

    def test_damaged_files_poppler_refuses_are_rewritten_once_then_read(self):
        rendered = []

        def run(cmd, **kwargs):
            if cmd[0] == 'pdftoppm':
                rendered.append(cmd[-2])
                if cmd[-2] == 'gowrie.pdf':
                    raise R.subprocess.CalledProcessError(1, cmd, stderr="Couldn't find trailer dictionary")
                return MagicMock(stdout='')
            return MagicMock(stdout='Gowrie SA Stretch Reconciliation Action Plan')
        with patch.object(R, 'rewrite_pdf', return_value='clean.pdf') as rewrite, patch.object(R.subprocess, 'run', side_effect=run):
            texts = R.ocr_texts('gowrie.pdf', ['', ''])
        self.assertEqual(texts, ['Gowrie SA Stretch Reconciliation Action Plan'] * 2)
        self.assertEqual(rendered, ['gowrie.pdf', 'clean.pdf', 'clean.pdf'])
        rewrite.assert_called_once()

    def test_files_pypdf_cannot_open_use_ocr_or_stay_unreadable(self):
        def run(cmd, **kwargs):
            if cmd[0] == 'pdfinfo':
                return MagicMock(stdout='Title: x\nPages:          2\n')
            return MagicMock(stdout='KPMG Stretch RAP' if cmd[0] == 'tesseract' else '')
        with patch('pypdf.PdfReader', side_effect=ValueError('broken xref')), patch.object(R, 'ocr_tools', return_value=True), \
                patch.object(R.subprocess, 'run', side_effect=run):
            self.assertEqual(R.page_texts('kpmg.pdf'), ['KPMG Stretch RAP', 'KPMG Stretch RAP'])
        with patch('pypdf.PdfReader', side_effect=ValueError('broken xref')), patch.object(R, 'ocr_tools', return_value=False):
            with self.assertRaises(ValueError):
                R.page_texts('kpmg.pdf')

    def test_organisation_abbreviations_and_employment_wording(self):
        self.assertTrue(R.organisation_found('Brisbane South Primary Health Network (BSPHN)','Brisbane South PHN Reconciliation Action Plan'))
        self.assertTrue(R.organisation_found('Australian Federal Police (AFP)','AFP Stretch Reconciliation Action Plan'))
        self.assertFalse(R.organisation_found('Example Holdings','Another Company Stretch Reconciliation Action Plan'))
        self.assertEqual(R.category('Circulate NRW resources and reconciliation materials to all staff.'),'other')
        self.assertEqual(R.category('Provide internal communications on reconciliation.'),'other')
        self.assertEqual(R.category('Increase First Nations staff to 3% of our workforce.'),'employment')

    def test_minimum_plus_increment_thresholds_and_training(self):
        both=R.targets('Maintain a 7% minimum procurement spend with First Nations businesses, with an increase of 0.5% each year.')
        self.assertEqual([v for k,v,u in both if k=='percent'],[Decimal('7'),Decimal('0.5')])
        goal=R.targets('Increase First Nations staff in our workforce from 2.5% to 3.0% over the plan.')
        self.assertEqual([v for k,v,u in goal if k=='percent'],[Decimal('3.0')])
        for threshold in ('Include cultural requirements in contracts valued at $250,000 or more.',
                          'Double the number of Indigenous suppliers with whom we spend over $100,000 per annum.'):
            self.assertFalse([k for k,v,u in R.targets(threshold) if k=='money'])
        self.assertEqual(R.targets('Commit to a minimum spend of $750,000 each year.')[0][1],Decimal('750000'))
        self.assertEqual(R.category('Ensure 100% attendance by employees at the mandatory training workshop.'),'other')
        self.assertEqual(R.category('Increase employment through a traineeship training program.'),'employment')

    def test_unlabelled_contact_block_and_bracketed_phone(self):
        rows=self.analyse('Contact details\nRobin Example\nDirector for First Nations\nPartnerships\n(07) 0000 0000\nrap@example.invalid')['people']
        contact=[r for r in rows if r['context']=='contact'][0]
        self.assertEqual((contact['name'],contact['title'],contact['phone'],contact['email']),
                         ('Robin Example','Director for First Nations Partnerships','(07) 0000 0000','rap@example.invalid'))

    def test_contact_blocks_both_layouts_are_personal(self):
        for name,title in [('Robin Example','First Nations Engagement Lead'),('Chris Example','RAP Chair and Deloitte Partner')]:
            # Contact details are synthetic; no real mailboxes are committed.
            body='Contact details\nName: '+name+'\nPosition: '+title+'\nPhone: +61 2 0000 0000\nEmail: contact@example.invalid'
            for value in (body,body.replace(' ','\t')):
                rows=self.analyse(value)['people'];self.assertEqual(len(rows),1)
                r=rows[0]
                self.assertEqual((r['name'],r['title'],r['phone'],r['email']),(name,title,'+61 2 0000 0000','contact@example.invalid'))
                self.assertIs(r['is_personal'],True)

    def test_people_signatory_roles_and_group(self):
        body=('Jordan Example\nChief Executive O\ufb03  cer\nDeloitte Australia\n'
              'RAP Executive Sponsors Jordan Example (Chief Executive Officer)\n'
              'RAP Ambassador Casey Example (Chair, Deloitte Australia)\n'
              'RAP Working Group\nJane Example Director, Procurement\n'
              'RAP Champions\nAlex Example & Sam Example')
        rows=self.analyse(body)['people']
        self.assertEqual({r['context'] for r in rows},{'ceo','sponsor','ambassador','working_group','champion'})
        self.assertTrue(any(r['name']=='Jordan Example' and r['context']=='sponsor' for r in rows))
        self.assertTrue(all(r['is_personal'] for r in rows))
        ra=self.analyse('Taylor Example\nChief Executive Officer\nReconciliation Australia')['people']
        self.assertFalse(any(r['context']=='ceo' for r in ra))

    def test_generic_contact_and_niaa_quarter(self):
        rows=self.analyse('Enquiries: RAP-Team@example.invalid or call 02 0000 0000')['people']
        self.assertEqual((rows[0]['context'],rows[0]['phone']),('generic_contact','02 0000 0000'))
        row=self.analyse(NIAA)['commitments'][0]
        self.assertEqual((row['timeline'],row['responsibility']),('1st Quarter 2027 - ongoing','Grants & Finance Group'))

    def test_normalisation(self):
        self.assertEqual(R.normalise('Lead:\tFirst\tNations\ncertifi ed O\ufb03  cer workfl ow staff base'),
                         'Lead: First Nations\ncertified Officer workflow staff base')
        # A whole word ending in a ligature keeps its space; "off" joins only real continuations.
        self.assertEqual(R.normalise('staﬀ awareness and staﬀ  meetings, time off work, off ered'),
                         'staff awareness and staff meetings, time off work, offered')

    def test_type_period_and_match_status(self):
        result=self.analyse(AECOM_SPEND)
        self.assertEqual((result['rap_type_detected'],result['period_detected']),('Stretch','March 2026 - March 2029'))
        for changes,expected in [({'rap_type':'Reflect'},'type_mismatch'),({'organisation':'Unrelated Entity'},'organisation_not_found'),
                                  ({'period_as_published':'2020-2023'},'period_mismatch'),({'period_as_published':'2029-2031'},'matched')]:
            row=directory();row.update(changes)
            self.assertEqual(R.analyse([page(AECOM_SPEND)],row)['match_status'],expected)
        self.assertEqual(R.analyse([''],directory())['match_status'],'unreadable')
        self.assertEqual(R.analyse(['AECOM Australia Stretch RAP 2025-2028'],dict(directory(),period_as_published='2025-2028'))['match_status'],'matched')
        self.assertEqual(R.years('2026-29'),{2026,2027,2028,2029})

    def test_rules_5_period_and_type_hints(self):
        # Cover shows the previous plan first (CatholicCare NT): the period overlapping the directory wins.
        cover=['Stretch Reconciliation ACTION PLAN Jan 2018 – Dec 2020 Stretch Reconciliation ACTION PLAN Jan 2023 – Dec 2026']
        self.assertEqual(R.detect_period(cover),'Jan 2018 – Dec 2020')
        self.assertEqual(R.detect_period(cover,'January 2023 to December 2026'),'Jan 2023 – Dec 2026')
        # "FY26-28" on the cover; a history page lists past plans (CommBank).
        pages=['FY26–28 Reconciliation Action Plan','Our journey: 2013–2014 Elevate RAP; FY23–25 Elevate RAP']
        self.assertEqual(R.detect_period(pages,'July 2025 to June 2028'),'FY26–28')
        self.assertEqual(R.years('FY26–28'),{2026,2027,2028})
        # "1 January 2025 > December 2027" (NWRH).
        self.assertEqual(R.years(R.detect_period(['1 January 2025 > December 2027'])),{2025,2026,2027})
        # The cover opens on the previous plan's type (Main Roads WA); a named plan type matching the directory wins.
        pages=['After the success of our Innovate RAP, we are excited to take the next step',
               'present Main Roads Western Australia\'s Stretch Reconciliation Action Plan (RAP) 2025-2028']
        self.assertEqual(R.detect_type(pages),'Innovate')
        self.assertEqual(R.detect_type(pages,'Stretch'),'Stretch')
        self.assertEqual(R.detect_type(pages,'Elevate'),'Innovate')
        # An old plan that names the directory's type is still rejected on its period.
        old=['AECOM Australia Innovate Reconciliation Action Plan 2021-2023. Our next step is a Stretch RAP.']
        self.assertEqual(R.analyse(old,directory())['match_status'],'period_mismatch')

    def test_rules_5_directory_without_a_usable_period(self):
        # ANZ's directory row reads "from November -0001": accept a plan still running at the as-of date, not an old one.
        row=directory(period_as_published='from November -0001')
        current=['AECOM Australia Stretch Reconciliation Action Plan October 2026 – September 2028']
        ended=['AECOM Australia Stretch Reconciliation Action Plan 2021-2024 Final Report']
        self.assertEqual(R.analyse(current,row,as_of=date(2026,11,28))['match_status'],'matched')
        self.assertEqual(R.analyse(ended,row,as_of=date(2026,11,28))['match_status'],'period_mismatch')
        self.assertEqual(R.analyse(current,row,as_of=date(2029,1,5))['match_status'],'period_mismatch')


class IntegrationOffline(unittest.TestCase):
    def test_build_rap_fallback_and_legacy_precedence(self):
        from market_intelligence.research import build_rap
        fields={'has_procurement_target':{'value':True},'employment_target':{'value':True},
                'requires_supply_nation_certified':{'value':'unknown'}}
        record=dict(directory(),document_sha256='legacy-sha')
        finding=dict(record_key=record['record_key'],fields=fields,document_sha256='document-sha',source_url='https://example.invalid/rap.pdf')
        legacy=dict(id='approved-run',document_sha256='legacy-sha',fields={'employment_target':{'value':False}},
                    source_url='https://example.invalid/legacy.pdf',licence='Retained copyright',pages=[1],provenance={'method':'legacy'})
        for approved in ([],[legacy]):
            db=MagicMock();conn=db.connect.return_value.execution_options.return_value.__enter__.return_value
            def execute(statement,params=None):
                result=MagicMock();sql=str(statement)
                if 'current_research WHERE' in sql:
                    result.mappings.return_value=[dict(payload=record,snapshot_id='snapshot',provenance={})]
                elif 'current_approved_rap_extractions' in sql:
                    result.mappings.return_value=approved
                elif 'current_rap_document_findings' in sql:
                    result.mappings.return_value=[finding]
                else:
                    result.mappings.return_value=[];result.__iter__.return_value=iter([]);result.scalar.return_value=None
                return result
            conn.execute.side_effect=execute
            row=build_rap(db,date(2026,11,28))['targets'][0]
            self.assertEqual(row['approved_extraction'],legacy['fields'] if approved else fields)
            self.assertEqual(row['approved_extraction_provenance']['document_sha256'],'legacy-sha' if approved else 'document-sha')
            if not approved:
                self.assertEqual(row['approved_extraction_provenance']['source'],'rule_based_document_extraction')
                self.assertEqual(row['score_components']['approved_procurement_target'],10)

    def test_export_allowlist_and_report_files(self):
        import ast
        from deploy.illoura_research_export import TABLES
        tree=ast.parse(Path('api/app.py').read_text(encoding='utf-8'))
        allowed=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='ALLOWED' for t in n.targets))
        for name in ('rap_document_findings','rap_commitments','rap_people'):
            self.assertIn(name,allowed['research']);self.assertIn('ORDER BY',TABLES[name]);self.assertIn('LIMIT',TABLES[name])
        db=MagicMock();conn=db.connect.return_value.__enter__.return_value
        conn.execute.return_value.mappings.return_value=[dict(record_key='one',organisation='Example',match_status='matched',commitments=2,people=1)]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(R.report(db,tmp)['documents'],1)
            self.assertEqual(json.loads((Path(tmp)/'rap_documents.json').read_text())[0]['people'],1)
            self.assertIn('commitments,people',(Path(tmp)/'rap_documents.csv').read_text())


class Response:
    def __init__(self, payload=b'', status=200, headers=None):
        self.payload=payload;self.status_code=status;self.headers=headers or {};self.closed=False

    def iter_content(self, size):
        for start in range(0,len(self.payload),size):
            yield self.payload[start:start+size]

    def close(self):
        self.closed=True


class Client:
    def __init__(self,routes):
        self.routes=routes;self.calls=[];self.now=0;self.delays=[]

    def get(self,url,**kwargs):
        self.calls.append((url,self.now,kwargs))
        value=self.routes[url]
        if isinstance(value,Exception):raise value
        payload,status,headers=value
        return Response(payload,status,headers)

    def sleep(self,seconds):
        self.delays.append(seconds);self.now+=seconds


class Browser(Client):
    """Stands in for the stealth BrowserClient: may land elsewhere (redirects are followed)."""
    def __init__(self,routes,landed=None):
        super().__init__(routes);self.landed=landed or {};self.closed=False

    def get(self,url,**kwargs):
        response=super().get(url,**kwargs);response.url=self.landed.get(url,url)
        return response

    def close(self):
        self.closed=True


class Fetch(unittest.TestCase):
    def run_fetch(self,urls,routes,root):
        client=Client(routes)
        result=R.fetch([dict(directory(),url=u,found_via='fixture') for u in urls],root,client,
                       clock=lambda:client.now,sleeper=client.sleep)
        return result,client

    def test_blocked_host_before_any_request(self):
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['http://reconciliation.my.salesforce.com./a.pdf'],{},root)
        self.assertEqual(result['counts'],{'blocked_host':1});self.assertEqual(client.calls,[])

    def test_robots_rules_rfc9309_and_bot_walls(self):
        wall=b'<!doctype html><html><body>Performing security verification</body></html>'
        for robots,expected in [((b'User-agent: *\nDisallow: /',200,{}),'robots_disallowed'),
                                ((b'',503,{}),'robots_disallowed'),((b'',403,{}),'robots_disallowed'),
                                # No rules in the body (an error page served for /robots.txt): no restriction.
                                ((b'Error: unavailable',200,{}),'downloaded'),
                                ((b'<html>System unavailable</html>',200,{'Content-Type':'text/html'}),'downloaded'),
                                ((wall,200,{'Content-Type':'text/html'}),'robots_disallowed'),
                                # A real robots.txt mentioning "captcha" is rules, not a bot wall.
                                ((b'User-agent: *\nDisallow: /captcha/',200,{}),'downloaded'),
                                ((b'',404,{}),'downloaded'),((b'',410,{}),'downloaded'),
                                (OSError('offline'),'robots_disallowed')]:
            with tempfile.TemporaryDirectory() as root:
                result,client=self.run_fetch(['https://example.invalid/rap.pdf'],{
                    'https://example.invalid/robots.txt':robots,'https://example.invalid/rap.pdf':(b'%PDF fixture',200,{})},root)
            self.assertEqual(result['attempts'][0]['status'],expected)
            if expected=='robots_disallowed':self.assertEqual(len(client.calls),1)

    def test_stealth_browser_retries_only_refused_candidates(self):
        plain={'https://example.invalid/robots.txt':(b'',404,{}),
               'https://example.invalid/rap.pdf':(b'',403,{}),
               'https://example.invalid/gone.pdf':(b'',404,{}),
               'https://example.invalid/old.pdf':(b'',410,{}),
               'https://ruled.invalid/robots.txt':(b'User-agent: *\nDisallow: /',200,{}),
               'https://www.agency.wa.gov.au/robots.txt':(b'',404,{}),
               'https://www.agency.wa.gov.au/rap.pdf':(b'',403,{}),
               'https://walled.invalid/robots.txt':(b'',403,{})}
        browser=Browser({'https://example.invalid/robots.txt':(b'',404,{}),
                         'https://example.invalid/rap.pdf':(b'%PDF browser',200,{}),
                         'https://example.invalid/gone.pdf':(b'%PDF only for browsers',200,{}),
                         'https://walled.invalid/robots.txt':(b'User-agent: *\nDisallow: /private/',200,{}),
                         'https://walled.invalid/rap.pdf':(b'%PDF walled',200,{})})
        urls=['https://example.invalid/rap.pdf','https://example.invalid/gone.pdf','https://example.invalid/old.pdf',
              'https://ruled.invalid/rap.pdf','https://www.agency.wa.gov.au/rap.pdf','https://walled.invalid/rap.pdf','']
        with tempfile.TemporaryDirectory() as root:
            client=Client(plain)
            result=R.fetch([dict(directory(),url=u) for u in urls],root,client,
                           clock=lambda:client.now,sleeper=client.sleep,browser=browser)
        # 410, a robots.txt rule, the WA government host and the empty row are never retried; a 404 to bots is.
        self.assertEqual(result['browser_retries'],3);self.assertTrue(browser.closed)
        self.assertNotIn('https://www.agency.wa.gov.au/rap.pdf',[c[0] for c in browser.calls])
        retried=[r for r in result['attempts'] if r['found_via']=='stealth_browser']
        self.assertEqual([(r['url'],r['status']) for r in retried],
                         [('https://example.invalid/rap.pdf','downloaded'),('https://example.invalid/gone.pdf','downloaded'),
                          ('https://walled.invalid/rap.pdf','downloaded')])
        walled=[r for r in result['attempts'] if r['url']=='https://walled.invalid/rap.pdf'][0]
        self.assertEqual((walled['status'],walled['detail']),('robots_disallowed','robots_unavailable'))
        self.assertFalse(R.stealth_allowed('https://data.gov.au/x.pdf'))
        self.assertFalse(R.stealth_allowed('https://www.publications.qld.gov.au/x.pdf'))

    def test_browser_landing_place_gets_the_same_checks(self):
        routes={'https://example.invalid/robots.txt':(b'User-agent: *\nDisallow: /private/',200,{}),
                'https://example.invalid/rap':(b'%PDF x',200,{}),'https://example.invalid/plan':(b'%PDF y',200,{})}
        browser=Browser(routes,{'https://example.invalid/rap':'https://elsewhere.invalid/rap.pdf',
                                'https://example.invalid/plan':'https://example.invalid/private/plan.pdf'})
        with tempfile.TemporaryDirectory() as root:
            result=R.fetch([dict(directory(),url='https://example.invalid/rap'),dict(directory(),url='https://example.invalid/plan')],
                           root,browser,clock=lambda:browser.now,sleeper=browser.sleep)
        self.assertEqual([(r['status'],r['detail']) for r in result['attempts']],
                         [('error','cross_site_redirect'),('robots_disallowed','robots_rule')])

    def test_migration_sql_has_no_accidental_bind_parameters(self):
        # op.execute() goes through text(): ':name' (e.g. a regex '(?:19') becomes a bind parameter.
        import importlib.util
        from sqlalchemy import text
        for name in ('026_rap_documents.py','027_rap_findings_rules7.py'):
            path=Path(R.__file__).parent/'migrations'/'versions'/name
            spec=importlib.util.spec_from_file_location('m'+name[:3],path);module=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module);captured=[]
            with patch.object(module.op,'execute',side_effect=captured.append):
                module.upgrade()
            self.assertTrue(captured)
            for sql in captured:
                self.assertEqual(text(sql).compile().params,{},name)

    @unittest.skipIf(os.name=='nt','POSIX permissions')
    def test_shared_raw_folder_keeps_its_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            raw=Path(root)/'raw';raw.mkdir();os.chmod(raw,0o755)
            R.fetch([],root,Client({}))
            self.assertEqual(raw.stat().st_mode&0o777,0o755)
            self.assertEqual((raw/'rap_documents').stat().st_mode&0o777,0o700)

    def test_robots_redirect_is_followed(self):
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['https://example.invalid/rap.pdf'],{
                'https://example.invalid/robots.txt':(b'',301,{'Location':'https://www.example.invalid/robots.txt'}),
                'https://www.example.invalid/robots.txt':(b'User-agent: *\nAllow: /',200,{}),
                'https://example.invalid/rap.pdf':(b'%PDF fixture',200,{})},root)
        self.assertEqual(result['counts'],{'downloaded':1})
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['https://example.invalid/rap.pdf'],{
                'https://example.invalid/robots.txt':(b'',302,{'Location':'https://www.example.invalid/robots.txt'}),
                'https://www.example.invalid/robots.txt':(b'User-agent: *\nDisallow: /',200,{}),
                'https://example.invalid/rap.pdf':(b'%PDF fixture',200,{})},root)
        self.assertEqual(result['counts'],{'robots_disallowed':1});self.assertEqual(len(client.calls),2)

    def test_html_discovery_robots_per_pdf_and_newest_order(self):
        html=b'<html><a href="/rap-2025.pdf">RAP</a><a href="/rap-2027.pdf">RAP</a><a href="https://other.invalid/rap.pdf">RAP</a></html>'
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['http://example.invalid/plan'],{
                'https://example.invalid/robots.txt':(b'User-agent: *\nDisallow: /rap-2025.pdf',200,{}),
                'https://example.invalid/plan':(html,200,{'Content-Type':'text/html'}),
                'https://example.invalid/rap-2027.pdf':(b'%PDF fixture',200,{})},root)
            self.assertEqual(result['counts'],{'not_pdf':1,'downloaded':1,'robots_disallowed':1})
            self.assertEqual(result['attempts'][1]['url'],'https://example.invalid/rap-2027.pdf')
            self.assertTrue(all(b[1]-a[1]>=2 for a,b in zip(client.calls,client.calls[1:])))
            self.assertTrue(all(call[2]['allow_redirects'] is False and call[2]['timeout']==120 for call in client.calls))
            self.assertTrue(list((Path(root)/'raw/rap_documents/fetches').glob('*.json')))

    def test_not_pdf_cap_and_duplicate(self):
        with tempfile.TemporaryDirectory() as root:
            routes={'https://example.invalid/robots.txt':(b'',404,{}),
                    'https://example.invalid/not.pdf':(b'not a PDF',200,{}),
                    'https://example.invalid/big.pdf':(b'',200,{'Content-Length':str(R.MAX_BYTES+1)}),
                    'https://example.invalid/rap.pdf':(b'%PDF fixture',200,{})}
            result,client=self.run_fetch(['https://example.invalid/'+p for p in ['not.pdf','big.pdf','rap.pdf','rap.pdf']],routes,root)
            self.assertEqual([r['status'] for r in result['attempts']],['not_pdf','too_large','downloaded','duplicate'])
            paths=list((Path(root)/'raw/rap_documents').glob('*.pdf'));self.assertEqual(len(paths),1)
            self.assertEqual(paths[0].stem,hashlib.sha256(b'%PDF fixture').hexdigest())
            # Exercise the streaming cap without allocating 40 MB for the unit test.
            with patch.object(R,'MAX_BYTES',8):
                result,client=self.run_fetch(['https://example.invalid/rap.pdf'],routes,root)
            self.assertEqual(result['counts'],{'too_large':1})

    def test_redirect_blocked_before_request_and_new_host_robots(self):
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['https://example.invalid/rap'],{
                'https://example.invalid/robots.txt':(b'',404,{}),
                'https://example.invalid/rap':(b'',302,{'Location':'https://reconciliation.my.salesforce.com/file.pdf'})},root)
        self.assertEqual(result['counts'],{'blocked_host':1});self.assertEqual(len(client.calls),2)
        with tempfile.TemporaryDirectory() as root:
            result,client=self.run_fetch(['https://example.invalid/rap'],{
                'https://example.invalid/robots.txt':(b'',404,{}),
                'https://example.invalid/rap':(b'',302,{'Location':'https://cdn.example.invalid/rap.pdf'}),
                'https://cdn.example.invalid/robots.txt':(b'User-agent: *\nDisallow: /',200,{})},root)
        self.assertEqual(result['counts'],{'robots_disallowed':1});self.assertEqual(len(client.calls),3)

    def test_rap_page_download_links_and_manual_add(self):
        html=('<html><head><title>Our Reconciliation Action Plan</title></head>'
              '<a href="/files/plan-2025.pdf">Download</a><a href="/media/28716/download">Stretch RAP</a>'
              '<a href="/media/1/download">Annual report</a><a href="https://other.example/x.pdf">Download</a></html>')
        links=R.discover_links(html,'https://www.example.com.au/about/reconciliation')
        self.assertEqual(set(links),{'https://www.example.com.au/files/plan-2025.pdf','https://www.example.com.au/media/28716/download'})
        self.assertFalse(R.discover_links(html.replace('Reconciliation Action Plan','News'),'https://www.example.com.au/news')[1:])
        with tempfile.TemporaryDirectory() as root:
            good=Path(root)/'good.pdf';good.write_bytes(b'%PDF manual');bad=Path(root)/'bad.pdf';bad.write_bytes(b'<html>')
            rows=[dict(record_key='k1',organisation='Example',file=str(good),source_url='https://www.example.com.au/rap.pdf'),
                  dict(record_key='k2',organisation='Example',file=str(bad),source_url=''),
                  dict(record_key='k1',organisation='Example',file=str(good),source_url='')]
            result=R.add_manual(rows,root)
            self.assertEqual([r['status'] for r in result['attempts']],['downloaded','not_pdf','duplicate'])
            self.assertTrue(all(r['found_via']=='manual_download' for r in result['attempts']))
            self.assertTrue((Path(root)/'raw/rap_documents'/(hashlib.sha256(b'%PDF manual').hexdigest()+'.pdf')).exists())

    def test_link_scope_limit_and_order(self):
        html=''.join('<a href="https://docs.example.com.au/rap-'+str(year)+'.pdf">Plan</a>' for year in range(2020,2027))
        html+='<a href="https://other.com.au/rap-2030.pdf">RAP</a><a href="https://example.com.au/financial.pdf">Report</a>'
        links=R.discover_links(html,'https://www.example.com.au/plans')
        self.assertEqual(len(links),3);self.assertIn('2026',links[0]);self.assertTrue(all('docs.example.com.au' in u for u in links))


class Rules7(unittest.TestCase):
    """rap-rules-7: what the 1 Dec 2026 spot check of 30 plans found the reader missing (wording from real plans)."""

    def test_numbers_in_words_per_cent_and_repeats(self):
        self.assertEqual(R.numbers('Maintain commercial relationships with three First Nations businesses'),
                         'Maintain commercial relationships with 3 First Nations businesses')
        self.assertEqual(R.numbers('at least ten (10) suppliers'),'at least 10 suppliers')
        self.assertEqual(R.numbers('three and a half per cent (3.5%) representation'),'3.5% representation')
        self.assertEqual(R.numbers('from 5% percent to 8% percent of FTEs'),'from 5% to 8% of FTEs')
        self.assertEqual(R.numbers('40 plus business partners'),'40 business partners')
        self.assertEqual(R.numbers('a total value of 20 million dollars'),'a total value of $20 million')
        self.assertEqual(R.numbers('10% (25) of FTE'),'10% (25) of FTE')      # a headcount in brackets stays

    def test_counts_of_businesses_and_people(self):
        for words,value,unit in [('Maintain commercial relationships with a minimum of ten Aboriginal and/or Torres Strait Islander businesses.',10,'businesses'),
                                 ('Utilise the services of at least 15 First Nations-owned businesses per year.',15,'businesses'),
                                 ('Enter into five new commercial relationships with Aboriginal and Torres Strait Islander organisations.',5,'relationships'),
                                 ('Minimum of 10 internship placements offered per annum.',10,'placements'),
                                 ('Increase First Nations staff from four employees in 2025 to six in 2028.',6,'employees')]:
            self.assertIn(('count',Decimal(value),unit),R.targets(words),words)
        rows=R.commitments([page('Maintain commercial relationships with a minimum of 12 First Nations businesses. June 2026 Procurement Lead')])
        self.assertEqual((rows[0]['category'],rows[0]['target_value']),('supplier_relationships',Decimal(12)))

    def test_growth_rates_thresholds_scholarships_and_totals(self):
        self.assertEqual(R.targets('Our First Nations business spend will improve by 2% year on year.')[0],('percent',Decimal(2),'% growth'))
        self.assertEqual(R.targets('Deliver 2.5% per year total procurement target for goods and services.')[0],('percent',Decimal('2.5'),'%'))
        self.assertEqual(R.targets('Aim for over $500,000 per year in procurement from Supply Nation suppliers.')[0][:2],('money',Decimal(500000)))
        self.assertEqual(R.targets('Maintain a minimum total procurement target of $5 million. This breaks down to $800,000 over the first'
                                   ' 6 months and $2.2 million in the last 12 months.')[0][:2],('money',Decimal(5000000)))
        self.assertNotEqual(R.category('Provide financial support for four university students of up to $8,000 per year through the'
                                       ' undergraduate scholarship program.'),'procurement')

    def test_categories_membership_strategy_and_employment_share(self):
        self.assertEqual(R.category('Maintain annual memberships with business directories nationally, including Supply Nation.'),'supply_nation')
        self.assertNotEqual(R.category('Continue to utilise Supply Nation members.'),'supply_nation')
        for strategy in ('Conduct an annual review of procurement practices and policy.',
                         'Continuously review and adapt Indigenous procurement opportunity plan and policy.'):
            self.assertEqual(R.category(strategy),'procurement_strategy',strategy)
        self.assertEqual(R.category('Increase Aboriginal and Torres Strait Islander representation across the organisation to 8%.'),'employment')
        rows=R.commitments([page('80% of all new employees will complete the compulsory orientation module on cultural awareness. June 2026 HR\n'
                                 'Increase Aboriginal and Torres Strait Islander employment within the organisation to 10%. June 2027 HR')])
        self.assertEqual([(r['category'],r['target_value']) for r in rows],[('other',Decimal(80)),('employment',Decimal(10))])

    def test_pages_the_old_reader_skipped(self):
        # A table carried onto a page without its header, a garbled action number, and an undated target row.
        pages=[page('Maintain Supply Nation membership. June 2026 Procurement Lead'),
               'Ensure at least 3% procurement from Indigenous suppliers.\nJune 2026\nDecember 2027\nHead of Procurement\n'
               '15�9 Increase the percentage of First Nations staff to 10 per cent of all staff.\nDecember\n2028\nHR Manager']
        rows=R.commitments(pages)
        found={(r['page'],r['category'],r['target_value']) for r in rows}
        self.assertIn((2,'procurement',Decimal(3)),found)
        self.assertIn((2,'employment',Decimal(10)),found)
        anz=R.commitments([page('Spend $30 million with First Nations-owned businesses over the plan. 30-Sep-28 Head of Procurement\n'
                                'Provide ten scholarships over the duration of this action plan. 30-Sep-28 Head of Strategy')])
        self.assertEqual([r['timeline'] for r in anz],['30-Sep-28','30-Sep-28'])


class Rules8(unittest.TestCase):
    """rap-rules-8: what the blind check of plans 31-60 (1 Dec 2026) found rules-7 missing (wording from real plans)."""

    def found(self,rows):
        return {(r['category'],r['target_kind'],r['target_value']) for r in rows}

    def test_split_letters_dash_bullets_and_mid_line_bullets(self):
        lines=R.repair_lines(['—','R','eview and adapt Indigenous Procurement Strategy for continuous improvement. R','eview in March 2027',
                              '10. I mprove Aboriginal employment outcomes.','J','une 2029 Executive Leadership Team',
                              'improved economic, • Maintain commercial relationships with June 2026 GM Investment',
                              'T','wo (2) Executive Leadership Members'])
        self.assertEqual(lines,['• Review and adapt Indigenous Procurement Strategy for continuous improvement.','Review in March 2027',
                                '10. Improve Aboriginal employment outcomes.','June 2029 Executive Leadership Team','improved economic,',
                                '• Maintain commercial relationships with June 2026 GM Investment','T','wo (2) Executive Leadership Members'])
        # Tourism Australia: a lone number after "with" is not an action number.
        rows=R.commitments([page('—\nM\naintain commercial relationships with\n20\nFirst Nations\nbusinesses. June 2029 Executive General Manager')])
        self.assertIn(('supplier_relationships','count',Decimal(20)),self.found(rows))

    def test_letter_coded_actions_header_and_period(self):
        bhp=('Our 2023–2027 RAP commitments and targets continued\nRAP commitment Target Timeline BHP responsible team/s\n'
             'ED1. Increase Indigenous representation to 9.7 per cent of our total Australian workforce by 30 June 2027.\n'
             '30 June 2027 Human Resources\n'
             'ED6. Achieve A$1.5 billion spend with Traditional Owner and Indigenous businesses in aggregate across\n'
             'all Australian assets through strategic and sustainable initiatives.\n30 June 2027 Indigenous Procurement')
        found=self.found(R.commitments([bhp]))
        self.assertIn(('employment','percent',Decimal('9.7')),found)
        self.assertIn(('procurement','money',Decimal(1500000000)),found)
        period=R.detect_period(['Reconciliation Action Plan 1 July 2023 – 30 June 2027'])
        self.assertEqual(period,'July 2023 – 30 June 2027')
        self.assertEqual(R.years(period),set(range(2023,2028)))
        self.assertEqual(R.years('2025-28'),set(range(2025,2029)))

    def test_month_cadence_timeline_contracts_and_dates_inside_the_sentence(self):
        rows=R.commitments([page('• Annual procurement from Aboriginal and Torres Strait Islander businesses is\n'
                                 '10 new contracts awarded and/or $30M spend per annum.\nJune (annually) CFO Finance & Corporate Services')])
        self.assertEqual(rows[0]['timeline'],'June (annually)')
        self.assertEqual(self.found(rows),{('procurement','money',Decimal(30000000)),('procurement','count',Decimal(10))})
        rows=R.commitments([page('Increase the proportion of addressable spend from First Nations owned businesses to at least 3% by\n'
                                 '30 June 2029\nwhich equals $650,000. June 2029 Executive General Manager, Corporate Services')])
        self.assertEqual(rows[0]['timeline'],'June 2029')
        self.assertIn(('procurement','money',Decimal(650000)),self.found(rows))
        rows=R.commitments([page('Display Acknowledgement of Country plaques in our main facilities. Jul 2025 to Jun 2028 Facilities Manager')])
        self.assertEqual(rows[0]['deliverable'],'Display Acknowledgement of Country plaques in our main facilities.')

    def test_yearly_steps_lead_ins_and_adverbs(self):
        rows=R.commitments([page('Increase overall addressable spend annually with Aboriginal and Torres Strait Islander businesses\n'
                                 'from 0.13% to at least\n0.25% in 2025\n0.50% in 2026\n0.75% in 2027\nJune 2027 Procurement')])
        self.assertIn(('procurement','percent',Decimal('0.75')),self.found(rows))
        rows=R.commitments([page('Target for Aboriginal and Torres Strait Islander\nemployment:\n• 2025 target is 5.6% (Stretch target 6.3%)\n'
                                 '• 2026 target is 6% (Stretch target 7%).\nAugust 2024, 2025, 2026 Project Manager Indigenous')])
        self.assertIn(('employment','percent',Decimal(6)),self.found(rows))
        rows=R.commitments([page('Annually review and implement the Aboriginal and Torres Strait Islander procurement strategy. March 2026 CFO')])
        self.assertEqual(rows[0]['category'],'procurement_strategy')

    def test_numbers_units_and_thresholds(self):
        for words,value,unit in [('Maintain commercial relationships with a minimum of [5] Aboriginal and/or Torres Strait Islander businesses.',5,'businesses'),
                                 ('Support a diverse range of First Nations suppliers (minimum 5)',5,'suppliers'),
                                 ('Increase First Nations staff to 39 (15%).',39,'staff'),
                                 ('Map professional areas and provide the opportunity for one traineeship.',1,'traineeship'),
                                 ('Identify and maintain commercial relationships with at least four existing Aboriginal and/or Torres Strait Islander businesses.',4,'businesses'),
                                 ('Provide at least 10 employment opportunities for First Nations Peoples at AMP.',10,'employment opportunities')]:
            self.assertIn(('count',Decimal(value),unit),R.targets(words),words)
        self.assertEqual(R.targets('Our existing procurement policy supports a certificate of exemption for spends of up to $20k.'),[('none',None,None)])
        self.assertIn(('money',Decimal(30000000),'AUD'),R.targets('This equates to an increase in our spend with approx. 30+ mil annually.'))
        self.assertNotIn('count',[t[0] for t in R.targets('Hold events in 2025 for staff.')])   # a year is not a count

    def test_categories(self):
        self.assertNotEqual(R.category('Annually review potential for Supply Nation membership based on expenditure.'),'supply_nation')
        self.assertEqual(R.category('Remain an active supporter of Supply Nation through financial membership.'),'supply_nation')
        self.assertEqual(R.category('Review and develop procedures for implementing the Procurement Guidelines regarding First Nations'
                                    ' and Social Procurement.'),'procurement_strategy')
        sbs='Achieve a minimum of 10% Aboriginal and Torres Strait Islander representation each year on the Emerging Leaders and Accelerated Development programs.'
        self.assertEqual(R.target_category(R.category(sbs),sbs,'percent','%'),'other')
        amp='Partner with Eora TAFE to co-design and deliver pre-employment programs for 20 First Nations Peoples to enter the workforce.'
        self.assertEqual(R.target_category(R.category(amp),amp,'count','peoples'),'other')
        hire='Recruit 5 Aboriginal and Torres Strait Islander trainees each year.'
        self.assertEqual(R.target_category(R.category(hire),hire,'count','trainees'),'employment')


class Rules9(unittest.TestCase):
    """rap-rules-9: what the blind check of plans 61-90 (2 Dec 2026) found rules-8 missing (wording from real plans)."""

    def found(self,rows):
        return {(r['category'],r['target_kind'],r['target_value']) for r in rows}

    def test_lettered_three_digit_three_level_and_spaced_numbers(self):
        # SA Treasury: "e) ..." items; City of Adelaide: "123.6 ..."; City of Melbourne: "4.2.2 ..."; Hearing Australia: "9. 6 ...".
        rows=R.commitments([page('d) Advertise job vacancies to effectively reach Aboriginal and\nTorres Strait Islander stakeholders.\n'
                                 'May 2023 HR Manager\ne) Achieve a minimum of 4% of total DTF employees (across all\n'
                                 'classifications) identifying as Aboriginal and/or Torres Strait\nIslander people.\nDecember\n2025\n'
                                 'Under Treasurer\nf) Maintain Supply Nation membership. June, 2023,\n2024, 2025\nManager DTF\nProcurement')])
        found=self.found(rows)
        self.assertIn(('employment','percent',Decimal(4)),found)
        self.assertIn(('supply_nation','none',None),found)
        rows=R.commitments([page('123.6 Commit to achieving an\nAboriginal and Torres Strait Islander\nemployment target of 2% of all City of\n'
                                 'Adelaide employees by 2027.\nJune 2027 Manager, People\n134.1 Maintain commercial relationships with two '
                                 'Aboriginal and/or Torres Strait Islander businesses.\nJune 2026 Manager, Procurement')])
        self.assertTrue({('employment','percent',Decimal(2)),('supplier_relationships','count',Decimal(2))}<=self.found(rows))
        rows=R.commitments([page('Spend $2 million\nannually with\nAboriginal businesses.\n4.2.2 Maintain Supply Nation and Kinaway '
                                 'memberships. Director\nProcurement\nJune\n2025')])
        self.assertTrue({('procurement','money',Decimal(2000000)),('supply_nation','none',None)}<=self.found(rows))
        rows=R.commitments([page('9. 5 Establish a peer mentoring program for staff.\nSeptember\n2024, 2025\nHead of People\n'
                                 '9. 6 Increase the percentage of Aboriginal and\nTorres Strait Islander staff employed by Hearing\n'
                                 'Australia overall from 3.5% to 4.5%.\nDecember\n2024 Head of People')])
        self.assertIn(('employment','percent',Decimal('4.5')),self.found(rows))

    def test_rows_that_open_with_their_subject_and_new_table_headers(self):
        rows=R.commitments([page('Maintain commercial relationships with four (4) Aboriginal and/or Torres\nStrait Islander businesses.\n'
                                 'Dec 2024, 2025, 2026, 2027 Executive General Manager -\nFinance & Investment\n'
                                 'Annual procurement expenditure for Aboriginal and Torres Strait Islander\n'
                                 'businesses to be set at a minimum of $500,000 per annum.\nDec 2024, 2025, 2026, 2027 Executive General Manager')])
        self.assertTrue({('supplier_relationships','count',Decimal(4)),('procurement','money',Decimal(500000))}<=self.found(rows))
        finance=('Theme Outcome Task Responsibility\nDeliverables 2026 Deliverables 2027 Deliverables 2028 Lead/Action:\n'
                 'Finance will work towards\nincreasing Aboriginal\nand Torres Strait Islander\nrepresentation in its workforce\n'
                 'to align with the Australian\nPublic Service Commission’s\ntarget of 5% by 2030.\nRefresh the Indigenous\n'
                 'Recruitment, Retention and\nProfessional development\nstrategy.')
        self.assertIn(('employment','percent',Decimal(5)),self.found(R.commitments([finance])))
        wesfarmers=('Commitment Timeline\nDevelop and implement a Group-wide Aboriginal and Torres Strait Islander procurement\n'
                    'guideline and panel to support increased engagement with suppliers\nDevelop in 2027;\nimplement in 2028\n'
                    'Maintain relevant Aboriginal and Torres Strait Islander business and procurement\n'
                    'memberships, including Supply Nation, to strengthen supplier relationships\nAnnually')
        categories={r['category'] for r in R.commitments([wesfarmers])}
        self.assertTrue({'procurement_strategy','supply_nation'}<=categories)
        rows=R.commitments([page('In line with commitments within the Equity Plan, Melbourne Water will aim\nto increase its First Peoples '
                                 'employment ratios up to 3.5% by 2027 (with\n1200 employees that is 34 employees in total).\n'
                                 'February, annually EGM People &\nTransformation')])
        self.assertTrue({('employment','percent',Decimal('3.5')),('employment','count',Decimal(34))}<=self.found(rows))

    def test_dated_steps_inside_the_sentence(self):
        rows=R.commitments([page('12.6 Maintain commercial relationships with Aboriginal and/or Torres Strait Islander businesses and engage\n'
                                 'with more businesses each year. Targets are\nJuly 2022: 50 businesses\nJuly 2023: 60 businesses\n'
                                 'July 2024: 70 businesses\nReview yearly July\n2023, 2024, 2025\nGeneral Manager, Finance Operations')])
        values={r['target_value'] for r in rows if r['category']=='supplier_relationships'}
        self.assertTrue(values and values<={Decimal(50),Decimal(60),Decimal(70)},values)

    def test_baselines_units_growth_and_categories(self):
        self.assertNotIn('percent',[t[0] for t in R.targets('Increase our current 0.9% representation of First Nations employees year-on-year.')])
        self.assertNotIn('percent',[t[0] for t in R.targets('1.7% First Nations representation across our domestic workforce, as at 30 September 2024.')])
        self.assertIn(('percent',Decimal(3),'%'),R.targets('Increase representation from our current 1.7% to 3% by 2030.'))
        self.assertIn(('count',Decimal(60),'suppliers'),R.targets('Maintain commercial relationships with more than 60 First Nation suppliers.'))
        self.assertIn(('count',Decimal(2),'places'),
                      R.targets('Allocate at least two dedicated places to First Nations candidates in the Apprenticeship Program annual intake.'))
        vincent=R.targets('Encourage staff to achieve a five per cent increase in annual procurement from Aboriginal and Torres Strait '
                          'Islander businesses each year and increase the number of Aboriginal and/or Torres Strait Islander businesses '
                          'engaged by the City by 20 per cent.')
        self.assertIn(('percent',Decimal(20),'% growth'),vincent)
        self.assertIn(('percent',Decimal(10),'%'),R.targets('Increase the number of Aboriginal and Torres Strait Islander Employees by 10% annually.'))
        self.assertEqual(R.category('Develop and implement a Group-wide Aboriginal and Torres Strait Islander procurement guideline and panel.'),
                         'procurement_strategy')
        review='Review HR and recruitment procedures to remove barriers, including 1200 employees that is 34 employees in total.'
        self.assertEqual(R.target_category('supplier_relationships',review,'count','employees'),'employment')
        uq='Increase representation of Aboriginal and Torres Strait Islander people in engagement activities to 10%.'
        self.assertEqual(R.target_category(R.category(uq),uq,'percent','%'),'other')


class Rules10(unittest.TestCase):
    """rap-rules-10: misses from the 10-plan blind check of 2 Dec 2026 and the earlier checks (wording from real plans)."""

    def found(self,rows):
        return {(r['category'],r['target_kind'],r['target_value']) for r in rows}

    def test_three_digit_numbers_and_a_numbered_row_that_opens_with_its_target(self):
        csiro=page('100. Continue to implement the Aboriginal and Torres Strait\nIslander procurement strategy.\nJune 2025,\n2026 and\n'
                   '2027\nDirector, Finance\n104. Maintain commercial relationships with at least\n10 Aboriginal and/or Torres Strait '
                   'Islander businesses.\nJune 2027 Directors, Research Units')
        self.assertTrue({('procurement_strategy','none',None),('supplier_relationships','count',Decimal(10))}
                        <=self.found(R.commitments([csiro])))
        gowrie=page('Review and update an Aboriginal and Zenadth Kes recruitment, retention, and professional\n'
                    'development. Co-convening role RAP WG July 2024, CEO and IA\nloading to recognise additional Planning and cultural load\n'
                    '4. 5% target for increasing Aboriginal and Zenadth Kes employment in in our workforce. Dec 2026 Program Leaders')
        self.assertIn(('employment','percent',Decimal(5)),self.found(R.commitments([gowrie])))

    def test_bracketed_date_inside_the_sentence(self):
        sa_water=page('Consolidate the outputs of our formal engagement (April 2024) with\nour Aboriginal and Torres Strait Islander '
                      'employees, and through\nongoing consultation, update our Aboriginal and Torres Strait Islander\nemployment and '
                      'retention plan.\nThe outcome will outline our commitment to increasing employment\nof Aboriginal and Torres Strait '
                      'Islander peoples to 3 per cent across\nall levels including people leadership roles.\n(M #8)\nDecember\n2024\n'
                      'Senior Manager,\nPeople')
        self.assertIn(('employment','percent',Decimal(3)),self.found(R.commitments([sa_water])))

    def test_timeline_printed_before_the_deliverable(self):
        abc=('Review in June 2025, 2026 and 2027 Fund at least four secondments to Indigenous communities.\n'
             'June 2025, 2026 and 2027 Continue to increase awareness of engaging with Indigenous business via promotion of the '
             'ABC’s Social and\nSustainable Procurement Strategy.\nReview in July 2024, 2025 and 2026 Ensure at least 3% procurement '
             'from Indigenous suppliers (excepting major technical and broadcast contracts).\nProcurement\nTeam\n'
             'Review in June 2025 and 2027 Periodically review and update the guidance on Indigenous procurement in the ABC’s Social '
             'and Sustainable Procurement Strategy.')
        rows=R.commitments([abc])
        self.assertTrue({('procurement','percent',Decimal(3)),('procurement_strategy','none',None)}<=self.found(rows))
        self.assertTrue(all(r['timeline'] for r in rows))
        melbourne=page('In line with commitments within the Equity Plan, Melbourne Water will aim\nto increase its First Peoples '
                       'employment ratios up to 3.5% by 2027 (with\n1200 employees that is 34 employees in total).\n'
                       'February, annually EGM People &\nTransformation\nOpportunities\nDeliverable Responsibility Timeline\n'
                       'Action 11. Increase Aboriginal and Torres Strait Islander supplier diversity to support improved economic')
        self.assertIn(('employment','percent',Decimal('3.5')),self.found(R.commitments([melbourne])))

    def test_baselines_and_shares_of_contracts(self):
        richmond=R.targets('Increase Aboriginal and Torres Strait Islander employment at the Club to 7% by 2025 (from 6% currently) '
                           'and specifically, in roles outside of KGI to 5% (from 4% currently).')
        self.assertEqual({t[1] for t in richmond if t[0]=='percent'},{Decimal(7),Decimal(5)})
        self.assertNotIn('percent',[t[0] for t in R.targets('Increase the percentage of Aboriginal and Torres Strait Islander team '
                                                            'members in senior roles each year, from a baseline of 30% of all staff.')])
        asic='Increase the percentage of Aboriginal and Torres Strait Islander team members at ASIC, from a baseline of 1.44% to a target of 3%.'
        self.assertEqual(R.category(asic),'employment')
        self.assertEqual([t for t in R.targets(asic) if t[0]=='percent'],[('percent',Decimal(3),'%')])
        self.assertIn(('percent',Decimal(3),'% of contracts'),R.targets('number target is 3% of average number of contracts over 3 years'))
        self.assertIn(('percent',Decimal(6),'% of contracts'),
                      R.targets('Award 6% of eligible departmental procurements (by volume) to Aboriginal and/or Torres Strait Islander businesses.'))
        self.assertIn(('money',Decimal(20000000),'AUD'),
                      R.targets('Award 30 contracts to Aboriginal suppliers with a total value of 20 million dollars'))

    def test_counts_memberships_strategies_and_programmes(self):
        self.assertIn(('count',Decimal(12),'businesses'),R.targets('Maintain commercial relationships with a minimum of 12 First Peoples businesses'))
        self.assertIn(('count',Decimal(4),'employees'),R.targets('A target of 3% First Nations employees (4) of the ~130 Australian workforce.'))
        self.assertEqual(R.category('Investigate and maintain Supply Nation membership.'),'supply_nation')
        self.assertNotEqual(R.category('Investigate Supply Nation membership.'),'supply_nation')
        northcott=('Ensure a minimum of two Aboriginal and Torres Strait Islander staff are included in the internal leadership '
                   'Future Ready Program annually.')
        self.assertEqual(R.target_category('employment',northcott,'count','staff'),'other')
        aoc='Increase the AOC’s existing Vendor Register to include thirty (30) Aboriginal and Torres Strait Islander businesses.'
        self.assertEqual(R.target_category('supplier_relationships',aoc,'count','businesses'),'other')
        richmond=page('Review existing Procurement Policy and preferred supplier list and amend to reflect the following priorities: '
                      '- Indigenous owned and operated businesses; - 5% total spend on Aboriginal and Torres Strait Islander businesses.\n'
                      'Oct 2023 Chief Financial Officer')
        self.assertTrue({('procurement_strategy','none',None),('procurement','percent',Decimal(5))}<=self.found(R.commitments([richmond])))


@unittest.skipUnless(os.getenv('ILLOURA_MARKET_TEST_DATABASE_URL'),'Disposable PostgreSQL test database not configured')
class Database(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from market_intelligence.db import engine,migrate
        cls.db=engine(os.environ['ILLOURA_MARKET_TEST_DATABASE_URL'])
        if cls.db.url.database!='illoura_market_test':raise RuntimeError('Dedicated test database required')
        migrate(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.db.dispose()

    def test_extract_view_shape_idempotence_and_build_rap(self):
        from uuid import uuid4
        from sqlalchemy import text
        from reportlab.pdfgen.canvas import Canvas
        from market_intelligence.research import build_rap
        snapshot=str(uuid4());record=directory()
        # A current directory fixture uses existing clearance keys; document people have no redaction.
        provenance={'rap_privacy_review':{'contains_personal_data':False}}
        with self.db.begin() as conn:
            conn.execute(text("INSERT INTO market.research_snapshots(id,source,observed_at,provenance,row_count,sha256) VALUES(:id,'rap_directory',now(),CAST(:p AS jsonb),1,:sha)"),
                         dict(id=snapshot,p=json.dumps(provenance),sha=hashlib.sha256(snapshot.encode()).hexdigest()))
            conn.execute(text("INSERT INTO market.research_records(snapshot_id,record_key,payload) VALUES(:id,:key,CAST(:p AS jsonb))"),
                         dict(id=snapshot,key=record['record_key'],p=json.dumps(dict(record,document_sha256='0'*64))))
            conn.execute(text("INSERT INTO market.current_research_snapshots(source,snapshot_id) VALUES('rap_directory',:id) ON CONFLICT(source) DO UPDATE SET snapshot_id=excluded.snapshot_id"),dict(id=snapshot))
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);pdf=root/'fixture.pdf';canvas=Canvas(str(pdf));y=800
            for line in page(AECOM_SPEND+'\n'+AECOM_EMPLOYMENT+'\nContact details\nName: Jane Example\nPosition: RAP Lead\nEmail: rap@example.invalid').splitlines():
                canvas.drawString(10,y,line);y-=15
            canvas.save();payload=pdf.read_bytes();sha=hashlib.sha256(payload).hexdigest()
            R.fetch([dict(record,url='https://example.invalid/rap.pdf')],root,
                    Client({'https://example.invalid/robots.txt':(b'',404,{}),'https://example.invalid/rap.pdf':(payload,200,{})}),
                    clock=lambda:0,sleeper=lambda _:None,engine=self.db)
            first=R.extract(self.db,root);self.assertEqual(first['counts'],{'matched':1})
            self.assertEqual(R.extract(self.db,root)['documents'],0)
            with self.db.connect() as conn:
                finding=conn.execute(text('SELECT * FROM market.current_rap_document_findings WHERE record_key=:key'),dict(key=record['record_key'])).mappings().one()
                self.assertEqual(finding['procurement_spend_percent'],2)
                self.assertEqual(finding['fields'],{'has_procurement_target':{'value':True},'employment_target':{'value':True},'requires_supply_nation_certified':{'value':'unknown'}})
                self.assertTrue(conn.execute(text('SELECT bool_and(is_personal) FROM market.rap_people WHERE document_sha256=:sha'),dict(sha=sha)).scalar())
            result=build_rap(self.db,date(2026,11,28))
            target=next(r for r in result['targets'] if r['record_key']==record['record_key'])
            self.assertTrue(target['approved_extraction']['has_procurement_target']['value'])
            self.assertEqual(target['approved_extraction_provenance']['source'],'rule_based_document_extraction')
            self.assertEqual(target['approved_extraction_provenance']['document_sha256'],sha)

    def test_findings_view_rules7_counts_businesses_and_leaves_growth_rates_out(self):
        from sqlalchemy import text
        sha,key='7'*64,'rules7-view-fixture'
        rows=[('supplier_relationships','count',10,'businesses','Maintain commercial relationships with 10 First Nations businesses.'),
              ('procurement','percent',2,'% growth','Improve First Nations business spend by 2% year on year.'),
              ('employment','percent',3,'% growth','Increase First Nations employee numbers by 3% each year.'),
              ('employment','percent',4,'%','Increase First Nations employment to 4%.')]
        try:
            with self.db.begin() as conn:
                conn.execute(text('''INSERT INTO market.rap_documents(sha256,record_key,organisation,source_url,pages,characters,
                    rap_type_detected,period_detected,organisation_found,match_status,parser_revision,extracted_at)
                    VALUES(:s,:k,'Example Org','https://example.invalid/rap.pdf',1,100,'Stretch','2025 - 2028',true,'matched',
                    'rap-rules-7',now())'''),dict(s=sha,k=key))
                for category,kind,value,unit,words in rows:
                    conn.execute(text('''INSERT INTO market.rap_commitments(document_sha256,record_key,category,deliverable,
                        target_kind,target_value,target_unit,page,quote) VALUES(:s,:k,:c,:d,:kind,:v,:u,1,:d)'''),
                        dict(s=sha,k=key,c=category,d=words,kind=kind,v=value,u=unit))
            with self.db.connect() as conn:
                f=conn.execute(text('SELECT * FROM market.current_rap_document_findings WHERE record_key=:k'),dict(k=key)).mappings().one()
            self.assertTrue(f['has_procurement_target'])                # a number of businesses is a procurement target
            self.assertEqual(f['supplier_relationships_target'],10)
            self.assertIsNone(f['procurement_spend_percent'])           # 2% growth is not a share of spend
            self.assertEqual(f['employment_target_percent'],4)          # 3% growth is not a share of staff
        finally:
            with self.db.begin() as conn:
                conn.execute(text('DELETE FROM market.rap_commitments WHERE document_sha256=:s'),dict(s=sha))
                conn.execute(text('DELETE FROM market.rap_documents WHERE sha256=:s'),dict(s=sha))


if __name__=='__main__':unittest.main()
