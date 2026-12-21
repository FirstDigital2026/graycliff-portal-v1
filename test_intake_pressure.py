"""Regression and load checks for intake classification and interrupted saves."""
import hashlib
import os
import sqlite3
import unittest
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
