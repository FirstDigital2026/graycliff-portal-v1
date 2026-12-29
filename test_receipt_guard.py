"""Reproduce office edits between original thread resolution and receipt dispatch."""
import hashlib
import unittest
from unittest.mock import patch

import intake_alerts as alerts
import intake_receipt as receipt
import mail_automation as mail
import operations_intake as intake
import test_intake_monitor as harness


class ReceiptGuard(unittest.TestCase):
    def setUp(self):
        self.t=t=harness.Monitor()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.enterContext(patch.object(mail,'SEND_ARMED',True))
        mail.initialize(t.db)
        with t.db() as conn:
            conn.execute("INSERT OR REPLACE INTO mail_bridge_meta VALUES ('live_after',?)",(t.age(60),))
        self.job='florence:1'
        self.sid=intake.AREA['Florence']
        self.mid='<test-source@example.invalid>'
        self.key=hashlib.sha256(self.mid.encode()).hexdigest()
        self.initial={'Task Name':'Synthetic job','City':'Example','Status':'Assigned',
                      'Portal Project ID':'9990100','Portal Work Order':'9990101',
                      'Portal Intake Key':self.key,'Portal Job Type':'Standard'}
        self.file={'id':10,'name':'Email-'+self.key[:20]+'.eml','size':125}
        t.store.download_attachment.return_value=((
            'From: dispatcher@example.invalid\r\nTo: '+mail.SENDER+'\r\nSubject: Incoming assignment\r\n'
            'Message-ID: '+self.mid+'\r\n\r\nSynthetic work').encode(),'original.eml','message/rfc822')
        self.reset()

    def reset(self):
        t=self.t
        t.sheets[self.sid]=harness.sheet(self.initial)
        t.store.list_row_attachments.return_value=[dict(self.file)]
        with t.db() as conn:
            receipt.initialize(t.db)
            conn.execute('DELETE FROM intake_receipts')
            conn.execute('DELETE FROM intake_warnings')
        receipt.reserve(t.db,self.job,self.key)

    def during_serialization(self,change,**options):
        build=mail.mime_message
        def serialize(draft):
            payload=build(draft)
            change()
            return payload
        with patch.object(mail,'mime_message',side_effect=serialize) as serialized:
            result=receipt.finish(self.t.store,self.t.db,'offline',self.job,self.key,**options)
        serialized.assert_called_once()
        return result

    def update(self,values):
        self.t.sheets[self.sid]=harness.sheet({**self.initial,**values})

    def warnings(self):
        return self.t.conn.execute('SELECT key,reason FROM intake_warnings').fetchall()

    def test_holds_cancel_source_and_title_are_checked_after_serialization(self):
        for change in ({'Status':'On hold'},{'Status':'Canceled'},{'Status':'Cancelled'},
                       {'Status':'Closed'},{'Status':'Hold'},{'Done':True},{'Archived':True},
                       {'Date Completed':'2031-01-02'},{'Portal Billing Status':'Submitted'},
                       {'Task Name':'Different site'},{'Task Name':' '},{'City':'Elsewhere'},
                       {'Portal Intake Key':'b'*64},{'Portal Project ID':'9998888'},
                       {'Portal Work Order':'9997777'},{'Portal CRQ ID':'CRQ9996666'},
                       {'Portal Incident ID':'ABC123'},{'Portal Job Type':'CRQ'}):
            with self.subTest(fields=change):
                self.reset()
                self.assertEqual(self.during_serialization(lambda:self.update(change)),'NEEDS_REVIEW')
                self.assertEqual([w['key'] for w in self.warnings()],['receipt:'+self.job])
                # Restoring a prior edit is not authorization for another attempt.
                self.update({})
                self.assertEqual(receipt.finish(self.t.store,self.t.db,'offline',self.job,self.key),'NEEDS_REVIEW')
                self.assertFalse(self.t.messages)
        self.t.transport.assert_not_called()

    def test_split_and_recovery_paths_have_the_same_guard(self):
        for options in ({'separate':True},{'recovery':True}):
            with self.subTest(options=options):
                self.reset()
                state=self.during_serialization(lambda:self.update({'Status':'On hold'}),**options)
                self.assertEqual(state,'NEEDS_REVIEW')
                self.assertEqual(len(self.warnings()),1)
        self.t.transport.assert_not_called()

    def test_removed_duplicated_or_unavailable_job_blocks_delivery(self):
        for final in (harness.sheet(),harness.sheet(self.initial,self.initial),TimeoutError('private error')):
            with self.subTest(result=type(final).__name__):
                self.reset()
                if isinstance(final,dict) and final['rows']:
                    final['rows'][1]['id']=1
                def replace():
                    self.t.store.get_sheet.side_effect=[final]
                self.assertEqual(self.during_serialization(replace),'NEEDS_REVIEW')
                self.assertNotIn('private error',self.warnings()[0]['reason'])
                self.t.store.get_sheet.side_effect=lambda sid,force=True:self.t.sheets[sid]
        self.t.transport.assert_not_called()

    def test_missing_or_replaced_original_and_duplicate_archives_never_send(self):
        for files in ([],[dict(self.file,id=20)],[dict(self.file,size=0)],
                      [self.file,dict(self.file,id=21,name=self.file['name']+'.zip')]):
            with self.subTest(files=files):
                self.reset()
                def replace():
                    self.t.store.list_row_attachments.return_value=files
                self.assertEqual(self.during_serialization(replace),'NEEDS_REVIEW')
                self.assertEqual(len(self.warnings()),1)
        self.t.transport.assert_not_called()

    def test_one_private_office_alert_even_after_regular_reconciliation(self):
        state=self.during_serialization(lambda:self.update({'Task Name':'Private correction'}))
        self.assertEqual(state,'NEEDS_REVIEW')
        self.t.transport.assert_not_called()
        self.assertEqual(self.t.run_pass()['officeAlertsSent'],1)
        with self.t.db() as conn:
            conn.execute('UPDATE intake_receipts SET created_at=?',(self.t.age(15),))
            conn.execute('UPDATE intake_warnings SET checked=0')
        for _ in range(3):
            self.assertEqual(self.t.run_pass()['receiptWarnings'],1)
        self.assertEqual(len(self.t.messages),1)
        alert=self.t.messages[0]
        self.assertEqual(str(alert['To']),alerts.RECIPIENT)
        self.assertFalse(alert['Cc'] or alert['Bcc'])
        self.assertIn('No acknowledgment sent.',alert.get_content())
        self.assertIn('job=florence%3A1',alert.get_content())
        self.assertNotIn('Private correction',alert.get_content())
        self.assertNotIn('dispatcher@example.invalid',alert.get_content())

    def test_losing_worker_never_overwrites_a_transport_claim(self):
        def concurrent_claim():
            with self.t.db() as conn:
                conn.execute("UPDATE intake_receipts SET state='DISPATCHING'")
            self.update({'Status':'Canceled'})
        self.assertEqual(self.during_serialization(concurrent_claim),'DISPATCHING')
        self.assertFalse(self.warnings())
        self.t.transport.assert_not_called()

    def test_ordinary_field_activity_and_additional_files_allow_one_send(self):
        def activity():
            self.update({'Status':'Working','Notes':'Progress','Assigned Technician':'Test crew'})
            self.t.store.list_row_attachments.return_value=[dict(self.file),{'id':22,'name':'map.pdf'}]
        self.assertEqual(self.during_serialization(activity),'ACCEPTED')
        self.assertEqual(receipt.finish(self.t.store,self.t.db,'offline',self.job,self.key),'ACCEPTED')
        self.assertFalse(self.warnings())
        self.assertEqual(len(self.t.messages),1)
        self.assertEqual(str(self.t.messages[0]['To']),'dispatcher@example.invalid')
        self.assertEqual(str(self.t.messages[0]['In-Reply-To']),self.mid)
        self.t.store.download_attachment.assert_called_once()
        self.assertTrue(all(call.kwargs['force'] for call in self.t.store.get_sheet.call_args_list))


if __name__=='__main__':
    unittest.main()
