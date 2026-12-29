"""Run the real mailbox loop against synthetic Graph and Smartsheet boundaries."""
import hashlib
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import intake_receipt
import mail_automation
import operations_intake as op
from test_assignment_evidence import mail


class Sheet:
    def __init__(self):
        fields = list(dict.fromkeys(['Task Name','City','Status','Notes','Due Date',
                                     'Portal Printed Identifiers', *op.EXTRA]))
        self.columns = [{'title':v,'id':k} for k,v in enumerate(fields,1)]
        self.rows = []
        self.files = []
        self.effects = []
        self.loss = ''

    def get_sheet(self, sid, force=False):
        return {'columns': self.columns, 'rows':self.rows if sid == op.AREA['Florence'] else []}

    def list_sheets(self):
        return []

    def invalidate(self, *args):
        pass

    def _request(self, method, path, body, retries):
        assert retries == 1 and path.endswith('/rows')
        self.effects.append(method)
        if method == 'POST':
            if self.loss == 'before':
                raise TimeoutError()
            self.rows.append({'id':91,'cells':body[0]['cells']})
            if self.loss == 'after':
                raise TimeoutError()
        else:
            assert method == 'PUT' and body[0]['id'] == 91
            self.rows[0]['cells'].extend(body[0]['cells'])
        return {'result':self.rows}

    def list_row_attachments(self, *args):
        return [{'name':name} for name in self.files]

    def attach_file_to_row(self, *args, filename, **kwargs):
        self.files.append(filename)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.store = Sheet()
        self.now = datetime.now(timezone.utc)
        self.source = dict(mail('Service request',
            'Please repair the MST.\nPRISM ID #: 7999721\nJob Address: 50 Example Rd, Florence SC'),
            id='one', internetMessageId='<one@example.invalid>',
            receivedDateTime=self.ago(6))
        self.key = hashlib.sha256(self.source['internetMessageId'].encode()).hexdigest()
        self.info = {}
        self.ledger = {'columns':[], 'rows':[]}
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        @contextmanager
        def db():
            conn = sqlite3.connect(Path(tmp)/'inbox.sqlite', timeout=10)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield conn
            finally:
                conn.close()
        self.db = db
        mail_automation.initialize(db)
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO mail_bridge_meta VALUES ('live_after',?)",(self.ago(20),))
        self.enterContext(patch.dict(os.environ, RENDER_SERVICE_ID='srv-d9p0jflbedkc73ds5tn0',
                                     GRAYCLIFF_RECEIPT_RECOVERY=''))
        real_get = self.store.get_sheet
        self.store.get_sheet = lambda sid,force=False: self.ledger if sid==1 else real_get(sid,force)
        self.enterContext(patch.object(op, 'ledger_id', return_value=1))
        self.enterContext(patch.object(op, 'seed_imported_threads'))
        self.enterContext(patch.object(op, 'clean_legacy_mail_folders'))
        self.enterContext(patch.object(op, 'intake_alert_detail', side_effect=lambda db,t,k,m,d,**opts:d))
        self.enterContext(patch.object(op,'audit',side_effect=lambda s,i,k,**fields:self.info.update(fields) if k==self.key else None))
        self.enterContext(patch('billing_recaps.sync_sheet'))
        self.enterContext(patch('financial_workflow.monitor'))
        self.enterContext(patch('field_documents.sync_row'))
        self.enterContext(patch.object(mail_automation,'SEND_ARMED',True))
        self.enterContext(patch.object(mail_automation,'resolve_thread',return_value={
            'subject':'Service request','messageId':self.source['internetMessageId'],
            'to':['dispatch@example.invalid'],'cc':[],'references':[]}))
        self.enterContext(patch.object(op.urllib.request,'urlopen',side_effect=AssertionError('Network disabled')))
        self.send = self.enterContext(patch.object(op.graph,'_request'))
        for name, value in dict(access_token='fake',mailbox='test@example.invalid',
                list_recent_messages=[self.source], list_attachments=[], message_pages=[],
                get_message_details=self.source,get_message_mime=b'Subject: Service request\r\n\r\nOriginal',
                move_message=None).items():
            setattr(self,name,self.enterContext(patch.object(op.graph,name,return_value=value)))
        self.enterContext(patch.object(op.graph,'ensure_mail_folder',side_effect=lambda token,name:name))

    def ago(self, minutes):
        return (self.now-timedelta(minutes=minutes)).isoformat()

    def hold(self, **overrides):
        values = {'Message Key':self.key,'Subject':self.source['subject'],'State':'Import failed',
                  'Last Checked':self.ago(3),'Received At':self.ago(6),'Job Key':'',
                  'Detail':'Failed while reading documents. GraphImportError.'}
        values.update(overrides)
        self.ledger = {'columns':[{'title':v,'id':i} for i,v in enumerate(values,1)],
                       'rows':[{'id':5,'cells':[{'columnId':i,'value':v} for i,v in enumerate(values.values(),1)]}]}
        return values

    def run_poll(self,*,healthy=True):
        result = op.run(self.store,self.db)
        self.assertEqual(result['ok'],healthy,result)
        return result

    def test_retry_and_overlapping_pages_create_one_job_and_one_ack(self):
        self.hold()
        self.message_pages.return_value = [[self.source],[self.source]]
        self.list_recent_messages.return_value = [self.source]*40
        result = self.run_poll()
        self.assertEqual((result['created'],result['updated'],self.send.call_count),(1,0,1))
        self.assertEqual(len(self.store.files),1)
        self.assertIn('ACCEPTED',self.info['Detail'])
        self.hold(**self.info)
        self.info.clear()
        self.run_poll()
        self.assertEqual(self.info,{})
        self.assertEqual(self.store.effects.count('POST'),1)
        self.assertEqual(self.send.call_count,1)

    def test_provider_recognition_read_can_retry_but_saved_or_old_job_cannot(self):
        fields = self.hold(Detail='Failed while recognizing job and area. TimeoutError.')
        self.assertTrue(op.prewrite_retry_due(fields,self.now))
        for change in [{'Last Checked':self.ago(1)}, {'Received At':self.ago(5000)},
                       {'Detail':'Failed while saving job and source files. TimeoutError.'},
                       {'Job Key':'florence:91'}]:
            self.assertFalse(op.prewrite_retry_due({**fields,**change},self.now))

    def test_wrong_source_in_retry_folder_is_never_released(self):
        self.hold()
        self.message_pages.return_value = [[self.source]]
        self.get_message_details.return_value = dict(self.source,internetMessageId='<other@example.invalid>')
        self.list_recent_messages.return_value = []
        self.assertEqual(self.run_poll()['reviewRetryDeferred'],1)
        self.assertEqual(self.store.effects,[])
        self.send.assert_not_called()

    def test_row_response_lost_after_commit_recovers_only_by_exact_identity(self):
        self.store.loss='after'
        self.run_poll()
        self.assertEqual(self.info['State'],'Imported')
        self.assertEqual(self.store.effects.count('POST'),1)
        self.assertEqual(self.send.call_count,1)

    def test_unconfirmed_post_survives_lost_ledger_and_restart(self):
        self.store.loss='before'
        self.run_poll(healthy=False)
        self.store.loss=''
        self.run_poll(healthy=False)
        self.assertEqual(self.info['State'],'Import failed')
        self.assertEqual(self.store.effects,['POST'])
        self.send.assert_not_called()

    def test_partial_or_imported_mail_never_reopens_when_move_fails(self):
        for state in ['Import failed','Imported']:
            self.hold(**{'State':state,'Last Checked':self.ago(61),'Job Key':'history:712'})
            self.run_poll(healthy=state!='Imported')
            self.assertEqual(self.store.effects,[])
            self.send.assert_not_called()

    def test_source_kept_and_document_followup_does_not_lose_dispatch(self):
        self.list_attachments.return_value = [{'@odata.type':'#microsoft.graph.referenceAttachment','name':'Link'}]
        self.run_poll()
        self.assertEqual(self.info['State'],'Imported')
        self.assertIn('Check work files',self.info['Detail'])
        self.assertEqual(self.send.call_count,1)
        self.assertTrue(self.store.files[0].endswith('.eml'))

    def test_missing_mime_retries_before_write_and_then_sends_once(self):
        self.get_message_mime.return_value=b''
        self.run_poll(healthy=False)
        self.assertEqual(self.info['State'],'Import failed')
        self.assertTrue(self.info['Detail'].startswith('Failed while reading documents.'))
        self.assertNotIn('Job Key',self.info)
        self.assertFalse(self.store.effects)
        self.send.assert_not_called()
        self.hold(**self.info)
        self.get_message_mime.return_value=b'Subject: Service request\r\n\r\nOriginal'
        self.message_pages.return_value = [[self.source]]
        self.list_recent_messages.return_value = []
        self.run_poll()
        self.assertEqual(self.get_message_mime.call_count,2)
        self.assertEqual(self.info['State'],'Imported')
        self.assertEqual(self.store.effects.count('POST'),1)
        self.assertEqual(self.send.call_count,1)

    def test_unconfirmed_original_upload_never_sends(self):
        with patch.object(self.store,'attach_file_to_row',side_effect=TimeoutError()):
            self.run_poll(healthy=False)
        self.assertEqual(self.info['State'],'Import failed')
        self.assertEqual(self.info['Job Key'],'florence:91')
        self.send.assert_not_called()

    def test_concurrent_source_claims_issue_one_create(self):
        barrier = threading.Barrier(8)
        def create(i):
            barrier.wait(timeout=10)
            try:
                return op.create_job_once(self.store,op.AREA['Florence'],{
                    'Portal Intake Key':self.key,'Task Name':'50 Example Rd'}, self.key, self.db)['id']
            except RuntimeError as exc:
                self.assertIn('already recorded',str(exc))
                return None
        with ThreadPoolExecutor(8) as pool:
            ids = list(pool.map(create,range(8)))
        self.assertEqual(ids.count(91),1)
        self.assertEqual(self.store.effects,['POST'])

    def test_issued_return_order_at_completed_site_is_a_distinct_job(self):
        old = {'Task Name':'7999123 · 50 Example Rd','City':'Florence','Status':'Field complete',
               'Portal Project ID':'7999123','Portal Work Order':'3999123'}
        self.store.rows.append({'id':8,'cells':[{'columnId':col['id'],'value':old[col['title']]}
                               for col in self.store.columns if col['title'] in old]})
        item = {'address':'50 Example Rd','city':'Florence','market':'Florence','type':'Standard',
                'pid':'7999124','wo':'3999124','_ntp_confirmed':True}
        self.assertIsNone(op.locate(self.store,item))
        self.assertFalse(op.closed_job('Florence', {'Status':'Incomplete'}))
        for change in ({'_ntp_confirmed':False},{'wo':'3999123'},{'pid':'7999123'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                op.save_job_row(self.store,self.source,dict(item,**change),'next',{},None)
        self.assertEqual(self.store.effects,[])

    def test_id_collision_cannot_overwrite_an_unrelated_job(self):
        self.run_poll()
        count = len(self.store.effects)
        old = op.vals(self.store.get_sheet(op.AREA['Florence']),self.store.rows[0])
        item = {'address':'60 Another Rd','city':'Florence','market':'Florence','type':'Standard',
                'pid':'7999032','wo':'3999687'}
        match = ('Florence',op.AREA['Florence'],self.store.rows[0],{**old,'Portal Work Order':'3999687'})
        with patch.object(op,'locate',return_value=match), self.assertRaisesRegex(ValueError,'identifier'):
            op.save_job_row(self.store,self.source,item,'other',{},None)
        self.assertEqual(len(self.store.effects),count)

    def test_eight_concurrent_receipt_attempts_one_transport(self):
        self.run_poll()
        self.send.reset_mock()
        with self.db() as conn:
            conn.execute("UPDATE intake_receipts SET state='WAITING_SOURCE'")
        barrier = threading.Barrier(8)
        def submit(i):
            barrier.wait(timeout=10)
            return intake_receipt.finish(self.store,self.db,'fake','florence:91',self.key)
        with ThreadPoolExecutor(8) as pool:
            states = list(pool.map(submit,range(8)))
        self.assertTrue(set(states) <= {'ACCEPTED','ALREADY_CLAIMED','DISPATCHING'}, states)
        self.assertEqual(self.send.call_count,1)


if __name__ == '__main__':
    unittest.main()
