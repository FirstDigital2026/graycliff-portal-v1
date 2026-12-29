"""Office review should never turn a house number into a project identifier."""
import sqlite3
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

import intake_review as review
from test_assignment_evidence import mail


class ReviewIdentifiers(unittest.TestCase):
    def setUp(self):
        self.payload = dict(role='office', actor='office@example.invalid', action='resolve',
                            messageKey='b'*64, address='988 Example Rd', market='Florence',
                            city='Florence', type='Standard', body='Repair MST', pid='988', wo='988')
        self.msg = mail('Dispatch', 'Please repair MST at 988 Example Road, Florence SC.\nPID: 7999888')
        self.msg['id'] = 'test'

    def test_suggestion_uses_current_label_on_parse_failure(self):
        item = review.suggested_review_fields(self.msg, [], 'office')
        self.assertEqual((item['pid'],item['address']), ('7999888','988 Example Road'))
        self.assertNotIn('wo',item)
        with patch.object(review.intake,'parse', return_value=dict(address='988 Example Rd',pid='988',wo='988')):
            self.assertEqual(review.suggested_review_fields(self.msg, [], 'office'),
                             {'address':'988 Example Rd', 'pid':'7999888'})

    def test_correct_only_the_bad_default(self):
        result = review.reviewed_item(self.payload,self.msg)
        self.assertEqual((result['pid'],result['wo']), ('7999888',''))
        for pid,wo in [('7999777','3999999'),('',''),('1234','7')]:
            result = review.reviewed_item(dict(self.payload,pid=pid,wo=wo),self.msg)
            self.assertEqual((result['pid'],result['wo']),(pid,wo))
        linked = review.reviewed_item(dict(self.payload,target='florence:1'),self.msg)
        self.assertEqual((linked['pid'],linked['wo']), ('',''))

    def test_unrelated_ids_and_conflicts_do_not_leak(self):
        request = 'Please repair MST at 988 Example Road, Florence SC.\n'
        for suffix in ('From: other@example.invalid\nPID: 7999888', '> PID 7999888',
                       'Respectfully\nPID 7999888','PID 7999888 and PRISM ID: 7999889',
                       'Contact 5551234567, ZIP 29501, CRQ005000888888',
                       'PID: 7999888 at 991 Second Rd, Florence SC.',
                       'Canceled. PID: 7999888','<blockquote>PID 7999888</blockquote>'):
            with self.subTest(suffix=suffix):
                item = review.reviewed_item(self.payload,mail('Work',request+suffix))
                self.assertEqual((item['pid'],item['wo']), ('',''))
        for msg in [dict(self.msg,subject='RE: Dispatch'), dict(self.msg,sender={'emailAddress':{'address':'other@example.invalid'}})]:
            self.assertEqual(review.reviewed_item(self.payload,msg)['pid'],'')

    def test_forwarded_pid_requires_matching_forwarded_site(self):
        header = 'From: engineer@spectrum.com\nTo: dispatch@graycliffent.com\nSubject: Work\n'
        for request, expected in [('PID: 7999888', ''), ('988 Example Road, Florence SC\nPID: 7999888','7999888')]:
            msg = mail('FW: 988 Example Rd', header+request)
            self.assertEqual(review.reviewed_item(self.payload,msg)['pid'],expected)

    def test_map_and_north_area_win_before_lookup_and_save(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        store = Mock()
        store.list_row_attachments.return_value = [{'name':'Email-'+'b'*20+'.eml'}]
        with ExitStack() as stack:
            for obj, name, value in [
                (review,'records',(1,[{'Message Key':'b'*64, 'State':'Needs review'}])),
                (review,'find_message',self.msg),(review.graph,'access_token','test'),
                (review.intake,'review_attachment_inputs',([],False)),
                (review.graph,'_candidate_document_texts',[('Map.pdf','Job Address: 988 Example Rd, North SC\nPID: 7999991\nWO: 3999999')]),
                (review.intake,'thread_match',None),(review.intake,'audit',None),
                (review.graph,'ensure_mail_folder','Imported'),(review.graph,'move_message',None)]:
                stack.enter_context(patch.object(obj,name,return_value=value))
            locate = stack.enter_context(patch.object(review.intake,'locate',return_value=None))
            save = stack.enter_context(patch.object(review.intake,'save_message',return_value='columbia:1'))
            result = review.handle(store,lambda:db,self.payload)
            self.assertEqual(result['jobKey'],'columbia:1')
            for item in (locate.call_args.args[1],save.call_args.args[3]):
                self.assertEqual((item['pid'],item['wo'],item['city'],item['market']),
                                 ('7999991','3999999','North','Columbia'))


if __name__ == '__main__':
    unittest.main()
