"""Regression and load checks for intake classification and interrupted saves."""
import base64
import hashlib
import io
import os
import sqlite3
import unittest
import zipfile
from contextlib import ExitStack
from unittest.mock import Mock, patch

import operations_intake as intake


def message(subject, body, sender='coordinator@graycliffent.com'):
    return {'subject': subject, 'body': {'content': body},
            'from': {'emailAddress': {'address': sender}}}


class IntakePressureTests(unittest.TestCase):
    def test_current_coordinator_work_type_and_document_location(self):
        site = '7123240 1340 Test Rd'
        attachments = [{'name': 'Design.pdf'}]
        source = message(site, 'This one will need a CRQ to be scheduled.')
        docs = [('Design.pdf', 'Spectrum design\n1340 TEST RD\n COLUMBIA, SC 29201')]
        with patch.object(intake.graph, '_candidate_document_texts', return_value=docs), \
             patch.object(intake, 'thread_match', return_value=None):
            item = intake.message_item(Mock(), source, attachments)
        self.assertEqual((item['pid'], item['type'], item['city'], item['market']),
                         ('7123240', 'CRQ', 'Columbia', 'Columbia'))
        self.assertEqual((item['planned_date'], item['crq_id']), ('', ''))

    def test_case_audits_are_projects_even_when_crqs_are_also_needed(self):
        for text in (
            'Need a strand and case audit for this one.',
            "This one still needs the case audit done.\nWe need to schedule CRQ's for each case.",
            'Please perform a case audit.',
        ):
            source = message('7063077 1340 Test Rd Columbia SC', text)
            with self.subTest(text=text):
                self.assertEqual(intake.parse(source, [])['type'], 'Project')
        item = intake.parse(message('7060507 CCR PH 4&5', 'Need a strand and case audit.'), [])
        self.assertEqual((item['type'], item['pid']), ('Project', '7060507'))

    def test_scope_and_conflicts_still_hold(self):
        source = message('7123240 1340 Test Rd', 'This one will need a CRQ to be scheduled.')
        with patch.object(intake, 'thread_match', return_value=None), \
             patch.object(intake, 'locate', return_value=None):
            with self.assertRaisesRegex(ValueError, 'scope is not established'):
                intake.message_item(Mock(), source, [])
        docs = [('Map.pdf', '1400 TEST RD, COLUMBIA, SC 29201')]
        with patch.object(intake.graph, '_candidate_document_texts', return_value=docs):
            self.assertEqual(intake.parse(source, [])['market'], '')
        docs.append(('Map 2.pdf', '1340 TEST RD, COLUMBIA, SC 29201\n1340 TEST RD, FLORENCE, SC 29501'))
        with patch.object(intake.graph, '_candidate_document_texts', return_value=docs):
            with self.assertRaisesRegex(ValueError, 'different cities'):
                intake.parse(source, [])

    def test_negations_quotes_and_untrusted_sender_do_not_change_category(self):
        site = '7123240 1340 Test Rd Columbia SC'
        for source in (
            message(site, 'Hold off. We need to schedule a CRQ.'),
            message(site, 'No need to schedule a CRQ.'),
            message(site, '<p>Thanks</p><blockquote>Please schedule a CRQ.</blockquote>'),
            message(site, 'Thanks.\nFrom: Someone\nPlease schedule a CRQ.'),
            message(site, 'Please schedule a CRQ.', 'other@example.test'),
            message('Re: '+site, 'Please perform a case audit.'),
        ):
            with self.subTest(body=source['body']):
                self.assertEqual(intake.parse(source, [])['type'], 'Standard')

    def test_review_prefills_verified_fields_only(self):
        import intake_review as review
        source = message('7123240 1340 Test Rd', 'This one will need a CRQ to be scheduled.')
        self.assertEqual(review.suggested_review_fields(source, [], 'office'),
                         {'address':'1340 Test Rd','type':'CRQ','pid':'7123240'})
        project = message('7060507 CCR PH 4&5', 'Need a strand and case audit.')
        self.assertEqual(review.suggested_review_fields(project, [], 'office'),
                         {'address':'CCR PH 4&5','type':'Project','pid':'7060507'})
        self.assertNotIn('type', review.suggested_review_fields(project, [], 'lead'))

    def test_forwarded_node_down_routes_the_address_near_the_mux(self):
        subject = 'Fw: [EXTERNAL] 2G13E Down'
        header = ('From: Technician <tech@spectrum.com>\nSent: Monday\n'
                  'To: Coordinator <work@graycliffent.com>\nSubject: [EXTERNAL] 2G13E Down\n\n')
        request = ('Please send a splicer out to start trouble shooting and see if they can find out '
                   'why 2G13E is down. Close address near the mux is. 5300 S Hwy 41a, Marion, SC 29571\n'
                   'Mux location follows.\n4000 Alternate Rd, Florence, SC\n')
        source = message(subject, header+request)
        item = intake.body_dispatch(source)
        self.assertEqual((item['address'],item['city'],item['market'],item['type']),
                         ('5300 S Hwy 41a','Marion','Florence','Outage'))
        for body in (
            header.replace('Subject: [EXTERNAL] 2G13E','Subject: [EXTERNAL] 2G15E')+request,
            header+request+'Address: 935 Test Rd, Florence, SC 29501',
            header+'Please disregard.\n'+request,
        ):
            with self.subTest(body=body):
                self.assertIsNone(intake.body_dispatch(message(subject, body)))

    def test_charter_plan_can_name_joint_utilities_without_changing_work_scope(self):
        source = message('7060507 CCR PH 4&5', 'Need a strand and case audit for this one.')
        cover = ('CHARTER COMMUNICATIONS / SPECTRUM\n'
                 'FERNANDINA RD - I-26 CORRIDOR, COLUMBIA SC\n'
                 'CCR 4-5 FERNANDINA RD RELOCATION\n'
                 'U19: AT&T, Charter, Verizon and Segra to retain existing telecom lines.\n'
                 'Charter to install: joint with\nAT&T, Verizon, Segra.')
        documents = [('CCR 4-5 design.pdf', cover)]
        with patch.object(intake.graph,'_candidate_document_texts',return_value=documents), \
             patch.object(intake,'thread_match',return_value=None):
            item = intake.message_item(Mock(), source, [])
            self.assertEqual((item['type'],item['city'],item['market'],item['address']),
                             ('Project','Columbia','Columbia','CCR PH 4&5'))
        for candidate in (
            [('CCR 4-5 design.pdf', cover+'\nCustomer: SEGRA')],
            [('CCR 8-9 design.pdf', cover.replace('CCR 4-5','CCR 8-9'))],
            documents+[('Separate customer instructions.pdf', 'Lumos order')],
        ):
            with patch.object(intake.graph,'_candidate_document_texts',return_value=candidate):
                with self.assertRaisesRegex(ValueError,'mixed Spectrum scope'):
                    intake.message_item(Mock(), source, [])

    def test_charter_crq_checks_same_address_and_the_map_prism(self):
        def workbook(creator='coordinator@charter.com', city='COLUMBIA, SC 29201', crq=''):
            cells = {'B3':'Construction SRO Referral &amp; GO 95/128','D5':'Address','E5':'1340 Test Rd',
                     'L5':'City/State/Zip','M5':city,'L6':'PRISM ID#','L10':'Job Type','M10':'Span Replacement'}
            if crq:
                cells.update(S10='CRQ #', T10=crq)
            root = '<worksheet><sheetData><row>' + ''.join(
                f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>' for ref,value in cells.items()
            ) + '</row></sheetData></worksheet>'
            raw = io.BytesIO()
            with zipfile.ZipFile(raw,'w') as book:
                book.writestr('xl/worksheets/sheet1.xml',root)
                book.writestr('docProps/core.xml',f'<coreProperties><creator>{creator}</creator></coreProperties>')
                book.writestr('xl/workbook.xml','<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Project Info" r:id="rId1"/></sheets></workbook>')
                book.writestr('xl/_rels/workbook.xml.rels','<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
            return {'name':'1340 Test Rd.xlsx','@odata.type':'#microsoft.graph.fileAttachment',
                    'contentBytes':base64.b64encode(raw.getvalue()).decode()}
        source = message('7123240 1340 Test Rd', 'This one will need a CRQ to be scheduled.')
        expected = [('Magellan-1340 Test Rd.pdf','1340 TEST RD\nNODE 1A106 / PRISM 7123240')]
        with patch.object(intake,'thread_match',return_value=None), patch.object(intake,'locate',return_value=None):
            with patch.object(intake.graph,'_candidate_document_texts',return_value=expected):
                approved = intake.message_item(Mock(), source, [workbook(crq='005000123459')])
                self.assertEqual(approved['crq_id'],'CRQ005000123459')
                self.assertEqual((approved['market'],approved['city'],approved['type']),('Columbia','Columbia','CRQ'))
                with self.assertRaisesRegex(ValueError,'scope is not established'):
                    intake.message_item(Mock(), source, [workbook(creator='third-party@example.test')])
                with self.assertRaisesRegex(ValueError,'disagree on the city'):
                    intake.message_item(Mock(), source, [workbook(),workbook(city='FLORENCE, SC 29501')])
            conflicting = [('Magellan-1340 Test Rd.pdf','1340 TEST RD\nNODE 1A106 / PRISM 7123290')]
            with patch.object(intake.graph,'_candidate_document_texts',return_value=conflicting):
                corrected = intake.message_item(Mock(), source, [workbook()])
                self.assertEqual(corrected['pid'], '7123290')
                self.assertFalse(corrected['crq_id'])
                self.assertEqual(corrected['market'], 'Columbia')
            wrong_street = [('Magellan-1400 Test Rd.pdf','1400 TEST RD\nNODE 1A106 / PRISM 7123240')]
            with patch.object(intake.graph,'_candidate_document_texts',return_value=wrong_street):
                with self.assertRaisesRegex(ValueError,'scope is not established'):
                    intake.message_item(Mock(), source, [workbook()])

    def test_matching_map_beats_typed_and_paperwork_identifiers(self):
        source = message('PID 7123240 1340 Test Rd Columbia SC CRQ 005000123456',
                         'Spectrum. This one will need a CRQ to be scheduled.')
        plan = ('Magellan-1340 Test Rd.pdf',
                'SITE ADDRESS: 1340 Test Rd, Columbia SC\nPRISM 7123290\nCRQ 005000123459\n')
        paperwork = ('CRQ change request.pdf','1340 Test Rd\nCRQ 005000123458')
        item = intake.parse(source, [], documents=[plan,paperwork])
        self.assertEqual((item['pid'],item['crq_id'],item['address'],item['city']),
                         ('7123290','CRQ005000123459','1340 Test Rd','Columbia'))
        self.assertEqual(item['planned_date'],'')
        without_map_crq = (plan[0],plan[1].split('CRQ')[0])
        self.assertEqual(intake.parse(source, [], documents=[without_map_crq,paperwork])['crq_id'],
                         'CRQ005000123458')
        with self.assertRaisesRegex(ValueError,'Matching attachments disagree'):
            intake.parse(source, [], documents=[plan, (plan[0],plan[1].replace('7123290','7123291'))])

    def test_prior_printed_ids_survive_a_typed_follow_up(self):
        row = {'Task Name':'7123290 · 1340 Test Rd','Portal Printed Identifiers':'{"pid":"7123290","crq_id":"CRQ005000123459"}'}
        update = intake.retained_printed_identifiers(row, {'address':'1340 Test Rd','pid':'7123240',
                                                          'crq_id':'CRQ005000123456','planned_date':'2026-12-25'})
        self.assertEqual((update['pid'],update['crq_id'],update['planned_date']),
                         ('7123290','CRQ005000123459',''))
        self.assertFalse(intake.retained_printed_identifiers(row, {'address':'999 Example Rd'}))

    def test_pdf_worker_reads_a_real_plan_and_preserves_work_order_layout(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

        def pdf(lines):
            writer = PdfWriter()
            page = writer.add_blank_page(width=600,height=800)
            font = DictionaryObject({NameObject('/Type'):NameObject('/Font'),
                                     NameObject('/Subtype'):NameObject('/Type1'),
                                     NameObject('/BaseFont'):NameObject('/Helvetica')})
            page[NameObject('/Resources')] = DictionaryObject({
                NameObject('/Font'):DictionaryObject({NameObject('/F1'):writer._add_object(font)}),
            })
            stream = DecodedStreamObject()
            stream.set_data(('BT /F1 11 Tf 35 740 Td '+r' 0 -16 Td '.join(
                f'({line}) Tj' for line in lines
            )+' ET').encode())
            page[NameObject('/Contents')] = writer._add_object(stream)
            out = io.BytesIO()
            writer.write(out)
            return out.getvalue()

        plan = intake.graph._pdf_text(pdf(['CHARTER COMMUNICATIONS / SPECTRUM','CORRIDOR, COLUMBIA SC']))
        self.assertIn('CORRIDOR, COLUMBIA SC', plan)
        order = intake.graph._pdf_text(pdf(['WORK ORDER DETAILS:', 'Job Address        Site Contact Name',
                                            '1340 Test Rd       Site Contact']))
        self.assertRegex(order, r'Job Address\s{2,}Site Contact Name')
        self.assertIn('1340 Test Rd', order)

    def test_slow_map_worker_cannot_stop_the_next_attachment(self):
        import subprocess
        def attachment(name):
            return {'name':name,'@odata.type':'#microsoft.graph.fileAttachment',
                    'contentBytes':base64.b64encode(b'%PDF-fixture').decode()}
        finished = subprocess.CompletedProcess([],0,b'Project plan text',b'')
        paths = [attachment('First plan.pdf'),attachment('Second plan.pdf')]
        with patch.object(intake.graph.subprocess,'run',side_effect=[
            subprocess.TimeoutExpired('pdf-reader',12),finished,
        ]) as worker:
            self.assertEqual(intake.graph._candidate_document_texts(paths),
                             [('Second plan.pdf','Project plan text')])
            self.assertTrue(all(call.kwargs['timeout'] == 12 for call in worker.call_args_list))

    def test_batch_continues_and_committed_job_is_not_replayed(self):
        # Hold/no-write, deferred ledger write, partial save, and failed
        # notification can coexist with a full inbox and with an Inbox replay.
        messages = [dict(message(f'PID {7000000+i}', ''), id=str(i)) for i in range(100)]
        by_key = {hashlib.sha256(m['id'].encode()).hexdigest(): m['id'] for m in messages}
        attempts = {}
        destinations = {}
        records = {}
        first_confirm = {str(4)}
        connection = sqlite3.connect(':memory:')
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)

        def save(store, db, token, m, item, attachments, key, stats, recovered):
            msgid = m['id']
            attempts[msgid] = attempts.get(msgid, 0)+1
            if msgid == '2':
                stats['_saved_job_key'] = 'columbia:502'
                raise ValueError('Attachment confirmation timed out')
            return 'columbia:' + str(500+int(msgid))

        def classify(store, m, attachments, **kwargs):
            if m['id'] == '1':
                raise ValueError('Conflicting source locations')
            return {}

        def audit(store, sid, key, **fields):
            msgid = by_key.get(key)
            if msgid == '0' and fields.get('State') == 'Received':
                raise TimeoutError('Smartsheet temporarily unavailable')
            if msgid in first_confirm and fields.get('State') == 'Imported':
                first_confirm.remove(msgid)
                raise TimeoutError('Smartsheet temporarily unavailable')
            records[msgid] = fields

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, RENDER_SERVICE_ID='srv-d9p0jflbedkc73ds5tn0',
                                           GRAYCLIFF_RECEIPT_RECOVERY=''))
            for method, options in {
                'ledger_id': {'return_value': 1},
                'reconcile_confirmed_import': {'side_effect': TimeoutError()},
                'seed_imported_threads': {'side_effect': TimeoutError()},
                'message_item': {'side_effect': classify},
                'save_intake_delivery': {'side_effect': save},
                'audit': {'side_effect': audit},
                'notify_import_assignment': {'side_effect': TimeoutError()},
                'retained_import': {'return_value': True},
            }.items():
                stack.enter_context(patch.object(intake, method, **options))
            for method, options in {
                'access_token': {'return_value': 'token'},
                'ensure_mail_folder': {'side_effect': lambda token, name: name},
                'list_recent_messages': {'side_effect': [messages, [messages[4]]]},
                'list_attachments': {'return_value': []},
                'move_message': {'side_effect': lambda token, mid, dest: destinations.update({mid: dest})},
            }.items():
                stack.enter_context(patch.object(intake.graph, method, **options))
            stack.enter_context(patch.object(intake.urllib.request, 'urlopen'))
            stack.enter_context(patch('billing_recaps.sync_sheet'))
            stack.enter_context(patch('financial_workflow.monitor'))
            sheet = Mock()
            sheet.get_sheet.return_value = {'rows': []}
            stats = intake.run(sheet, lambda: connection)
            self.assertEqual((stats['failed'], stats['ignored'], stats['ledgerWriteDeferred']), (1, 1, 2))
            self.assertEqual(stats['threadBackfillDeferred'], 1)
            self.assertNotIn('0', destinations)
            self.assertNotIn('4', destinations)
            self.assertEqual(destinations['1'], 'Manual Review')
            self.assertEqual(destinations['2'], 'Import Failed')
            self.assertEqual(records['2']['Job Key'], 'columbia:502')
            self.assertEqual(sum(d == 'Imported' for d in destinations.values()), 96)
            self.assertIn('Phone alert could not be confirmed', records['3']['Detail'])
            intake.run(sheet, lambda: connection)
            self.assertEqual(attempts['4'], 1)
            self.assertEqual(destinations['4'], 'Imported')


if __name__ == '__main__':
    unittest.main()
