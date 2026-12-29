"""Synthetic sheet and receipt failures. No live mail or sheet access."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

import intake_readback as rb
import intake_receipt as receipt
import intake_review as review
import operations_intake as op
import test_delivery_resilience as delivery
import test_receipt_recovery as recovery
from intake_guards import GuardReview
from test_intake_monitor import sheet


SID=op.AREA['Florence']
KEY='a'*64
JOB='florence:1'
WANTED={'Task Name':'7999988 · 42 Example Rd','City':'Florence','Portal Intake Key':KEY,
        'Portal Job Type':'Standard','Portal Project ID':'7999988','Portal Work Order':'000123',
        'Status':'Assigned','Assigned Technician':'Example Tech','Portal Claimed By':'tech@example.invalid',
        'Portal Assigned At':'2026-04-12T14:00:00Z','Portal Email Threads':'["example"]',
        'Portal Printed Identifiers':'{"pid":"7999988"}','Due Date':'2026-04-14',
        'Portal Planned Date':'2026-04-12','Portal NTP Due Date':'2026-04-13',
        'Portal Field Audit':'Saved schedule','Notes':'Synthetic field notes'}


def change_city(store,value):
    cid=next(c['id'] for c in store.columns if c['title']=='City')
    cell=next(c for c in store.rows[0]['cells'] if c['columnId']==cid)
    cell['value']=value


class Readback(unittest.TestCase):
    def setUp(self):
        self.store=Mock()
        self.item={}
        rb.expect(self.item,{},WANTED)
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        self.db=lambda:self.conn
        receipt.reserve(self.db,JOB,KEY)

    def test_allow_equivalent_storage_and_read_fresh(self):
        self.store.get_sheet.return_value=sheet({**WANTED,'Portal Project ID':7999988.0,
            'Portal Assigned At':'2026-04-12T10:00:00-04:00','Portal Email Threads':'[ "example" ]',
            'Portal Printed Identifiers':'{ "pid": "7999988" }'})
        rb.verify(self.store,SID,1,self.item)
        self.store.get_sheet.assert_called_once_with(SID,force=True)

    def test_each_lost_or_changed_field_blocks_before_release(self):
        for name in WANTED:
            with self.subTest(field=name),self.assertRaises(GuardReview):
                self.store.get_sheet.return_value=sheet({k:v for k,v in WANTED.items() if k!=name})
                rb.verify(self.store,SID,1,self.item)
        self.store.get_sheet.return_value=sheet({**WANTED,'Portal Work Order':123})
        with self.assertRaisesRegex(GuardReview,'Portal Work Order'):
            rb.verify(self.store,SID,1,self.item)

    def test_missing_ambiguous_or_unreadable_rows(self):
        duplicate=sheet(WANTED,{'Task Name':'Different'})
        duplicate['rows'][1]['id']=1
        for response in (sheet(),sheet(WANTED,WANTED),duplicate,{}):
            self.store.get_sheet.return_value=response
            with self.assertRaises(GuardReview):
                rb.verify(self.store,SID,1,self.item)
        self.store.get_sheet.side_effect=TimeoutError('private detail')
        with self.assertRaises(GuardReview) as caught:
            rb.verify(self.store,SID,1,self.item)
        self.assertNotIn('private detail',str(caught.exception))

    def test_preserve_schedule_and_check_explicit_clears_on_update(self):
        rb.expect(self.item,WANTED,{'Due Date':''})
        for wrong in (WANTED,{**WANTED,'Due Date':'','Portal Planned Date':''}):
            self.store.get_sheet.return_value=sheet(wrong)
            with self.assertRaises(GuardReview):
                rb.verify(self.store,SID,1,self.item)
        self.store.get_sheet.return_value=sheet({**WANTED,'Due Date':''})
        rb.verify(self.store,SID,1,self.item)

    def test_same_key_alone_cannot_confirm_partial_job(self):
        partial={**WANTED,'City':''}
        item={'address':'42 Example Rd','pid':'7999988','city':'Florence','type':'Standard'}
        rb.expect(item,partial,{'Portal Job Type':'Standard'},prior_key=KEY)
        self.store.get_sheet.return_value=sheet(partial)
        with self.assertRaisesRegex(GuardReview,'City'):
            rb.verify(self.store,SID,1,item)

    def test_never_allow_a_crew_on_new_unassigned_hold(self):
        item={'_pending_order':True}
        values={'Task Name':'42 Example Rd','Status':'On hold','Portal Intake Key':KEY}
        rb.expect(item,{},values)
        self.store.get_sheet.return_value=sheet({**values,'Assigned Technician':'Example Tech'})
        with self.assertRaisesRegex(GuardReview,'Assigned Technician'):
            rb.verify(self.store,SID,1,item)

    def test_hold_exact_waiting_receipt_and_verify_before_recovery(self):
        self.store.get_sheet.return_value=sheet({**WANTED,'City':''})
        with self.assertRaises(GuardReview):
            rb.verify(self.store,SID,1,self.item,db=self.db,key=KEY)
        status=receipt.office_status(self.store,self.db,JOB)
        self.assertEqual(status['state'],'NEEDS_REVIEW')
        self.assertTrue(status['canRetry'])
        with patch.object(receipt.graph,'_request') as sends:
            self.assertEqual(receipt.recover_waiting(self.store,self.db,'fake',JOB,KEY),'NEEDS_REVIEW')
            sends.assert_not_called()
        checks=self.conn.execute('SELECT checks FROM intake_readback_failures').fetchone()[0]
        for secret in ('42 Example','tech@example.invalid',KEY):
            self.assertNotIn(secret,checks)
        with self.assertRaises(GuardReview):
            rb.recheck(self.store,self.db,JOB,KEY)
        self.store.get_sheet.return_value=sheet(WANTED)
        rb.recheck(self.store,self.db,JOB,KEY)
        self.assertFalse(self.conn.execute('SELECT 1 FROM intake_readback_failures').fetchall())

    def test_completed_claimed_and_unrelated_reservations_are_untouched(self):
        self.store.get_sheet.return_value=sheet()
        for state,draft,key in [('ACCEPTED',None,KEY),('DISPATCHING',None,KEY),
                     ('VERIFIED_SENT',None,KEY),('WAITING_SOURCE','{}',KEY),('WAITING_SOURCE',None,'b'*64)]:
            with self.subTest(state=state,key=key):
                self.conn.execute('UPDATE intake_receipts SET state=?,draft=?,message_key=?',(state,draft,key))
                before=tuple(self.conn.execute('SELECT * FROM intake_receipts').fetchone())
                with self.assertRaises(GuardReview):
                    rb.verify(self.store,SID,1,self.item,db=self.db,key=KEY)
                self.assertEqual(tuple(self.conn.execute('SELECT * FROM intake_receipts').fetchone()),before)


class Release(unittest.TestCase):
    def test_capture_interruption_does_not_bypass_a_dropped_field(self):
        case=recovery.ReceiptRecovery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.interrupt()
        case.retain()
        change_city(case.store,'')
        self.assertEqual(case.resume(),'NEEDS_REVIEW')
        self.assertEqual(receipt.office_status(case.store,case.db,case.job)['state'],'NEEDS_REVIEW')
        self.assertNotIn('POST',case.methods())
        change_city(case.store,'Florence')
        with patch.object(op,'capture_review_files',return_value=''):
            self.assertEqual(review.handle(case.store,case.db,case.payload)['jobKey'],case.job)
        self.assertNotIn('POST',case.methods())
        case.t.ledger.update(sheet({'Message Key':case.key,'State':'Imported','Job Key':case.job}))
        self.assertEqual(receipt.office_status(case.store,case.db,case.job,'retry')['state'],'ACCEPTED')
        self.assertEqual(case.methods().count('POST'),1)
        with self.assertRaises(ValueError):
            receipt.office_status(case.store,case.db,case.job,'retry')
        self.assertEqual(case.methods().count('POST'),1)
        self.assertEqual(case.store.effects.count('POST'),1)

    def test_successful_first_save_clears_the_pending_verification(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.assertEqual(case.run_poll()['created'],1)
        with case.db() as conn:
            self.assertFalse(conn.execute('SELECT 1 FROM intake_readback_failures').fetchall())
        self.assertEqual(receipt.office_status(case.store,case.db,'florence:91')['state'],'ACCEPTED')
        case.send.assert_called_once()

    def test_edit_during_document_sync_blocks_external_release(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        def change(*args,**opts):
            change_city(case.store,'Different')
            return {}
        with patch('field_documents.sync_row',side_effect=change) as sync, \
                patch.object(op,'notify_import_assignment') as phone:
            self.assertEqual(case.run_poll(healthy=False)['failed'],1)
        sync.assert_called_once()
        phone.assert_not_called()
        case.send.assert_not_called()
        self.assertEqual(receipt.office_status(case.store,case.db,'florence:91')['state'],'NEEDS_REVIEW')

    def test_actual_poll_silent_sheet_loss_blocks_receipt_and_phone(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        write=case.store._request
        def drop(method,path,body,retries):
            result=write(method,path,body,retries)
            if method=='POST':
                change_city(case.store,'')
            return result
        case.store._request=drop
        with patch.object(op,'notify_import_assignment') as phone:
            self.assertEqual(case.run_poll(healthy=False)['failed'],1)
        phone.assert_not_called()
        case.send.assert_not_called()
        self.assertEqual(case.info['State'],'Import failed')
        self.assertEqual(case.info['Job Key'],'florence:91')
        self.assertFalse(op.reconcile_confirmed_import(case.store,1,{**case.info,'Message Key':case.key}))
        self.assertEqual(receipt.office_status(case.store,case.db,'florence:91')['state'],'NEEDS_REVIEW')
        self.assertEqual(case.store.effects.count('POST'),1)
        self.assertTrue(case.store.files)

    def test_office_recovery_rechecks_row_even_with_original_email_retained(self):
        case=recovery.ReceiptRecovery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        def damage(*args,**opts):
            change_city(case.store,'Wrong')
            return ''
        with patch.object(op,'capture_review_files',side_effect=damage),self.assertRaises(GuardReview):
            review.handle(case.store,case.db,case.payload)
        case.retain()
        with patch.object(op,'capture_review_files',return_value=''):
            with self.assertRaises(GuardReview):
                review.handle(case.store,case.db,case.payload)
            change_city(case.store,'Florence')
            self.assertEqual(review.handle(case.store,case.db,case.payload)['jobKey'],case.job)
        case.t.send.assert_not_called()
        self.assertEqual(case.t.info['State'],'Imported')
        self.assertEqual(receipt.office_status(case.store,case.db,case.job)['state'],'NEEDS_REVIEW')
        self.assertEqual(case.store.effects.count('POST'),1)
