"""Synthetic interruption, MIME, reservation and Sent Items checks. No real mail."""
import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import intake_receipt as receipt
import intake_review as review
import mail_automation as mail
import operations_intake as intake
import test_delivery_resilience as delivery


def sent_id(job):
    return '<fdgc-receipt-'+hashlib.sha256(job.encode()).hexdigest()+'@firstdigitalsc.com>'


class ReceiptRecovery(unittest.TestCase):
    def setUp(self):
        self.t=delivery.Delivery()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.store,self.db,self.key=self.t.store,self.t.db,self.t.key
        self.job='florence:91'
        self.payload=dict(role='office',actor='reviewer@example.invalid',messageKey=self.key,
                          action='resolve',address='50 Example Rd',city='Florence',market='Florence',
                          type='Standard',body='Service request',pid='7999721')
        with self.db() as conn:
            conn.execute('CREATE TABLE operations_mail (message_key TEXT PRIMARY KEY,job_key TEXT,state TEXT)')
        self.enterContext(patch.object(review,'records',return_value=(1,[{'Message Key':self.key,'State':'Needs review'}])))
        self.enterContext(patch.object(review,'find_message',return_value=self.t.source))
        self.enterContext(patch.object(intake,'review_attachment_inputs',return_value=([],False)))
        self.t.send.return_value={'value':[]}

    def interrupt(self):
        with patch.object(intake,'capture_review_files',side_effect=TimeoutError()),self.assertRaises(TimeoutError):
            review.handle(self.store,self.db,self.payload)
        self.assertEqual(self.store.effects,['POST'])
        self.assertEqual(receipt.office_status(self.store,self.db,self.job)['state'],'WAITING_SOURCE')
        self.t.send.assert_not_called()

    def test_instruction_cannot_be_resolved_as_job(self):
        self.t.source['body']['content']='Please cancel this job.'
        self.assertEqual(review.suggested_review_fields(self.t.source,[],'office'),{})
        with patch.object(review,'reviewed_item') as parse,self.assertRaisesRegex(ValueError,'Confirm the affected job'):
            review.handle(self.store,self.db,self.payload)
        parse.assert_not_called()
        self.assertFalse(self.store.effects)
        self.t.send.assert_not_called()
        with patch.object(review.graph,'list_attachment_metadata',return_value=[]):
            result=review.handle(self.store,self.db,dict(self.payload,action='detail'))
            self.assertEqual(result['suggested'],{})
        result=review.handle(self.store,self.db,dict(self.payload,action='dismiss',reason='Handled separately.'))
        self.assertIn('No job was created',result['message'])

    def retain(self,mid=None,duplicates=1):
        raw=('From: dispatch@example.invalid\r\nSubject: New work\r\nMessage-ID: '
             +(mid or self.t.source['internetMessageId'])+'\r\n\r\nSynthetic request').encode()
        self.store.list_row_attachments=lambda *args:[
            {'id':k+1,'name':'Email-'+self.key[:20]+'.eml'} for k in range(duplicates)]
        self.store.download_attachment=Mock(return_value=(raw,None,None))

    def methods(self):
        return [call.args[0] for call in self.t.send.call_args_list]

    def test_office_recovers_one_unsent_acknowledgment(self):
        self.interrupt()
        self.retain()
        with patch.object(intake,'capture_review_files',return_value=''):
            for _ in range(2):
                self.assertEqual(review.handle(self.store,self.db,self.payload)['jobKey'],self.job)
        self.assertEqual(self.store.effects,['POST'])
        self.assertEqual(self.methods(),['GET','POST'])
        self.assertEqual(self.t.info['State'],'Imported')
        self.assertIn('ACCEPTED',self.t.info['Detail'])
        self.store.download_attachment.assert_called_once()

    def test_unconfirmed_or_already_sent_delivery_never_retries(self):
        self.interrupt()
        self.retain()
        self.t.send.side_effect=[TimeoutError(),{'value':[{'internetMessageId':sent_id(self.job)}]}]
        self.assertEqual(self.resume(),'WAITING_SOURCE')
        # A sent id with no saved draft prevents retry but cannot prove routing.
        self.assertEqual(self.resume(),'CHECK_SENT')
        self.assertEqual(self.resume(),'CHECK_SENT')
        self.assertEqual(self.methods(),['GET','GET'])

    def resume(self):
        return receipt.recover_waiting(self.store,self.db,'fake',self.job,self.key)

    def test_missing_or_ambiguous_original_and_changed_job_cannot_send(self):
        self.interrupt()
        for changes,copies,mid in [
            ({},0,None),({},2,None),({},1,'<other@example.invalid>'),
            ({'Status':'On hold'},1,None),({'Status':'Field complete'},1,None),
            ({'Status':'Closed'},1,None),({'Status':'Canceled'},1,None),
            ({'Portal Intake Key':'b'*64},1,None)]:
            with self.subTest(changes=changes,copies=copies,mid=mid):
                with self.db() as c:
                    c.execute("UPDATE intake_receipts SET state='WAITING_SOURCE'")
                intake.write(self.store,intake.AREA['Florence'],{'Status':'','Portal Intake Key':self.key,**changes},91)
                self.retain(mid,copies)
                self.assertEqual(self.resume(),'NEEDS_REVIEW')
        self.assertNotIn('POST',self.methods())

    def test_no_new_reservation_or_uncertain_send(self):
        self.assertIsNone(self.resume())
        receipt.reserve(self.db,self.job,self.key)
        self.assertIsNone(receipt.recover_waiting(self.store,self.db,'fake',self.job,'b'*64))
        for state in ('UNCERTAIN','DISPATCHING','NEEDS_REVIEW','PAUSED','REJECTED','ACCEPTED'):
            with self.db() as c:
                c.execute('UPDATE intake_receipts SET state=?',(state,))
            self.assertEqual(self.resume(),state)
        self.t.send.assert_not_called()

    def test_manual_retry_needs_verified_import_and_exact_original(self):
        self.interrupt()
        self.retain()
        with self.assertRaises(ValueError):
            receipt.office_status(self.store,self.db,self.job,'retry')
        self.t.hold(**{'State':'Imported','Job Key':self.job})
        self.assertEqual(receipt.office_status(self.store,self.db,self.job,'retry')['state'],'ACCEPTED')
        self.assertEqual(self.methods(),['GET','GET','POST'])

    def test_local_mime_error_is_not_an_uncertain_transport(self):
        with patch.object(mail,'mime_message',side_effect=ValueError('bad local header')):
            self.t.run_poll()
        self.t.send.assert_not_called()
        status=receipt.office_status(self.store,self.db,self.job)
        self.assertEqual(status['state'],'NEEDS_REVIEW')
        self.assertTrue(status['canRetry'])

    def test_timeout_after_transport_remains_nonretryable(self):
        self.t.send.side_effect=TimeoutError()
        self.t.run_poll()
        self.assertEqual(self.resume(),'UNCERTAIN')
        self.assertFalse(receipt.office_status(self.store,self.db,self.job)['canRetry'])
        self.assertEqual(self.methods(),['POST'])


class RecentChecks(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.db=lambda:self.conn
        receipt.initialize(self.db)
        self.graph=self.enterContext(patch.object(receipt.graph,'_request',return_value={'value':[]}))

    def add(self,n,state='UNCERTAIN',minutes=30):
        job='florence:'+str(n)
        when=(datetime.now(timezone.utc)-timedelta(minutes=minutes)).isoformat()
        self.conn.execute('INSERT INTO intake_receipts VALUES (?,?,?,?,?,?)',
            (job,hashlib.sha256(job.encode()).hexdigest(),state,when,None,'Check receipt.'))
        return job

    def test_exact_sent_copy_only(self):
        job=self.add(1)
        route={'to':['test@example.invalid'],'cc':[],'messageId':'<source@example.invalid>','subject':'Check'}
        draft=receipt.draft(job,'Example',route)
        self.conn.execute('UPDATE intake_receipts SET draft=?',(json.dumps(draft),))
        self.graph.return_value={'value':[{'internetMessageId':sent_id(job),'isDraft':False,
            'toRecipients':[{'emailAddress':{'address':route['to'][0]}}],'ccRecipients':[],'bccRecipients':[],
            'subject':draft['subject'],'internetMessageHeaders':[{'name':'In-Reply-To','value':route['messageId']}]}]}
        self.assertEqual(receipt.reconcile_recent(self.db,'fake'),[])
        self.assertEqual(receipt.office_status(None,self.db,job)['state'],'VERIFIED_SENT')
        self.assertEqual(self.graph.call_args.args[0],'GET')
        self.assertIn('/mailFolders/sentitems/messages?',self.graph.call_args.args[1])
        self.assertEqual(receipt.reconcile_recent(self.db,'fake'),[])
        self.graph.assert_called_once()

    def test_no_reissue_even_on_lookup_failure_or_wrong_evidence(self):
        for i in range(1,6):
            self.add(i)
        duplicate={'internetMessageId':sent_id('florence:4')}
        self.graph.side_effect=[TimeoutError(),{'value':[]},{'value':[{'internetMessageId':'other'}]},
                                {'value':[duplicate,duplicate]},
                                {'value':[{'internetMessageId':sent_id('florence:5'),'isDraft':True}]}]
        alerts=receipt.reconcile_recent(self.db,'fake')
        self.assertEqual(len(alerts),5)
        self.assertTrue(all(set(x)=={'state','job_key','message_key','detail'} and x['state']=='UNCERTAIN' for x in alerts))
        self.assertEqual({v.args[0] for v in self.graph.call_args_list},{'GET'})

    def test_grace_and_check_budget(self):
        self.add(1,'ACCEPTED',8)
        self.add(2,'UNCERTAIN',60*26)
        self.add(3,'DISPATCHING',1)
        self.add(4,'VERIFIED_SENT')
        self.add(5,'WAITING_SOURCE')
        self.add(6,'ACCEPTED',20)
        result=receipt.reconcile_recent(self.db,'fake')
        self.assertEqual({x['job_key'] for x in result},{'florence:5','florence:6'})
        self.assertEqual(self.graph.call_count,2)
        self.assertEqual(receipt.reconcile_recent(self.db,'fake'),result)
        self.assertEqual(self.graph.call_count,2)
        for i in range(7,12):
            self.add(i)
        receipt.reconcile_recent(self.db,'fake',limit=2)
        self.assertEqual(self.graph.call_count,4)


if __name__=='__main__':
    unittest.main()
