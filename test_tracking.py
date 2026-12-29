"""Exercise saved hold state, dispatch boundaries, safe retries and release."""
import base64
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

import field_documents
import intake_receipt
import intake_replay as replay
import intake_tracking as tracking
import operations_intake as op
from test_assignment_evidence import mail, order
from test_pending_order import handoff, issued, PLAN
from test_site_recovery import current, history, FILE


class HoldLifecycle(unittest.TestCase):
    def setUp(self):
        self.store = replay.SimulatedBoards()
        self.msg = dict(handoff(),id='one',conversationId='a')
        self.files = [{'name':PLAN[0]}]
        with patch.object(op.graph,'_candidate_document_texts',return_value=[PLAN]):
            self.item = op.message_item(self.store,self.msg,self.files,allow_body_dispatch=False)
        self.state = {'created':0,'updated':0}
        self.sid = op.AREA['Florence']
        self.sheet = self.store.get_sheet(self.sid)

    def save(self):
        return op.save_job_row(self.store,self.msg,self.item,'key',self.state,None)

    def test_hold_is_atomic_and_does_not_accept_or_send(self):
        with patch.object(op,'original_before_write',return_value=b'original'), \
             patch.object(op,'capture_email_files') as capture, \
             patch.object(op,'create_job_once',side_effect=lambda s,i,v,k,d: op.write(s,i,v)) as create, \
             patch.object(field_documents,'sync_row') as sync, patch.object(intake_receipt,'reserve') as reserve, \
             patch.object(intake_receipt,'finish') as finish:
            for _ in range(2):
                op.save_message(self.store,None,self.msg,self.item,self.files,'key',self.state,Mock())
            create.assert_called_once()
            self.assertEqual(len(self.sheet['rows']),1)
            self.assertEqual(self.state['created'],1)
            self.assertTrue(capture.called)
            saved = op.vals(self.sheet,self.sheet['rows'][0])
            self.assertTrue(tracking.office_hold(saved))
            self.assertEqual(saved['Status'],'On hold')
            self.assertTrue(saved['Portal Hold Waiting'])
            for key in ['Assigned Technician','Portal Assigned At','Portal Claimed By','Due Date',
                        'Portal NTP Due Date','Portal Planned Date','Portal Project ID','Portal Work Order']:
                self.assertFalse(saved.get(key))
            for mock in [sync,reserve,finish]:
                mock.assert_not_called()

    def test_hold_cannot_replace_existing_completed_or_assigned_work(self):
        self.save()
        for status in ['Complete','Assigned']:
            op.write(self.store,self.sid,{'Status':status,'Assigned Technician':'Example'},1)
            original = deepcopy(self.sheet['rows'])
            self.save()
            self.assertEqual(self.sheet['rows'],original)

    def test_mismatched_key_is_not_attached(self):
        op.write(self.store,self.sid,{'Portal Intake Key':'key','Task Name':'47 Other St'})
        with self.assertRaisesRegex(ValueError,'source key'):
            self.save()

    def test_lost_response_requires_a_confirmed_hold(self):
        write = op.write
        def interrupted(store,sid,values,rid=None):
            write(store,sid,dict(values,Status='Assigned'))
            raise TimeoutError()
        with patch.object(op,'write',side_effect=interrupted),self.assertRaisesRegex(RuntimeError,'on hold'):
            self.save()
        self.assertEqual(len(self.sheet['rows']),1)

    def test_required_columns_and_unsafe_dates(self):
        self.item['ntp_due']='2026-02-01'
        with self.assertRaises(ValueError):
            self.save()
        self.item['ntp_due']=''
        self.sheet['columns']=[c for c in self.sheet['columns'] if c['title']!='Portal Hold Reason']
        with self.assertRaisesRegex(ValueError,'hold columns'):
            self.save()
        self.assertFalse(self.sheet['rows'])

    def test_document_worker_waits_for_release_and_skips_held_rows(self):
        self.save()
        with patch.object(field_documents,'ensure_columns',return_value=self.sheet):
            self.assertEqual(field_documents._sync_row(self.store,self.sid,1,force=True)['files'],0)
        op.write(self.store,self.sid,{'Task Name':'New job'})
        with patch.object(field_documents,'sync_row') as sync:
            field_documents.backfill(self.store)
            sync.assert_called_once_with(self.store,self.sid,2)
        op.write(self.store,self.sid,{'Status':'Available'},1)
        self.assertFalse(tracking.office_hold(op.vals(self.sheet,self.sheet['rows'][0])))
        with patch.object(field_documents,'sync_row') as sync:
            field_documents.backfill(self.store)
            sync.assert_called_once_with(self.store,self.sid,1)

    def test_cover_or_handoff_cannot_release_an_unapproved_job(self):
        for note in ['This job is currently on hold. Please wait for the green light.',
                     'Please hold this job.', 'Hold off until approval.', 'Not approved yet. Do not proceed.',
                     'Funding is pending. Please hold this job.']:
            msg=handoff('PID 7999800 - 110 Fictional Rd, Aiken, SC 29803',note)
            with patch.object(op.graph,'_candidate_document_texts',return_value=order()):
                with self.assertRaises(ValueError):
                    replay.simulate(dict(msg,id='blocked'),[{'name':'NTP.pdf'}])
        self.assertFalse(op.assignments.withheld_instruction('Complete the bore so the job can be placed on hold.'))

    def test_issued_hold_does_not_set_a_due_date(self):
        docs = order(address='110 South Fictional Road')
        with patch.object(op.graph,'_candidate_document_texts',return_value=docs):
            result = replay.verdict(dict(issued(),id='test'),[{'name':'NTP.pdf'}])
        self.assertEqual(result[0][-1],'on-hold')


class Detection(unittest.TestCase):
    def test_flattened_design_and_annotation(self):
        plan = {'name':'7999800_AFTER_FIBER.pdf'}
        before = {'name':'7999800_BEFORE_FIBER.pdf'}
        title = '7999800 AFTER NODE: 1O91E INSTANCE: TWSC PAGE 1/2'
        labels = '99 110 114 Fictional Road\n1O91E_FT_10\n'
        msg = mail('7999800 110 Fictional Rd','')
        def check(text,files=(plan,before)):
            return tracking.held_packet(msg,files,[(plan['name'],text)])
        value=check(labels+title)
        self.assertEqual((value['city'],value['market'],value['pid']),('','Columbia','7999800'))
        self.assertTrue(value['_pending_order'])
        for bad in [labels,title,labels.replace('110','1100')+title,labels.replace('91E','55E')+title,
                    labels+title.replace('TWSC','TWNJ')]:
            with self.assertRaises(ValueError) if 'TWNJ' in bad else self.subTest(bad=bad):
                self.assertFalse(check(bad))
        self.assertFalse(check(labels+title,[plan]))
        with patch.object(tracking,'_design_titles',return_value=[title]):
            self.assertTrue(check(labels.replace(' ','\n',3))['_pending_order'])
            with self.assertRaises(ValueError):
                check(labels+title.replace('7999800','7999801'))

    def test_different_vendor_needs_matching_notice_and_is_never_ready(self):
        raw = ('To: utility@spectrum.com\nSubject: Customer Project Number: 110 Fictional Rd - 7999800\n\n'
               'Company Name: Spectrum Cable\nCustomer Project Number: 110 Fictional Rd - 7999800')
        def notice(body):
            return {'name':'notice.eml','@odata.type':'#microsoft.graph.fileAttachment','contentBytes':base64.b64encode(body.encode()).decode()}
        msg = mail('7999800 110 Fictional Rd','')
        docs = [(n,t.replace('Graycliff Enterprise','Another Vendor')) for n,t in order()]
        with patch.object(op,'spectrum_branded_order',return_value=True) as check:
            value=tracking.held_packet(msg,[notice(raw)],docs)
            self.assertTrue(check.call_args.kwargs['other_vendor'])
            self.assertTrue(value['_pending_order'])
            self.assertIn('vendor',value['_pending_reason'])
            for wrong in [raw.replace('7999800','7999801',1),raw.replace('110','111'),raw.replace('spectrum.com','invalid.test')]:
                with self.assertRaises(ValueError):
                    tracking.held_packet(msg,[notice(wrong)],docs)
            msg['body']['content']='Cancelled'
            self.assertIsNone(tracking.held_packet(msg,[notice(raw)],docs))

    def test_prior_closed_repair_does_not_swallow_repeat_fault(self):
        b=replay.SimulatedBoards()
        sid=op.AREA['Florence']
        op.write(b,sid,{'Task Name':'87 Example Star Lane','City':'Florence','Status':'Completed',
                        'Portal Intake Key':'other','Portal Job Type':'Standard'})
        msg=current()
        files=[dict(FILE,item=history())]
        for created in [1,0]:
            result=replay.simulate(msg,files,b)[0]
            self.assertEqual(result[:3],(created,'Florence','Outage'))
            self.assertFalse(result[3].get('Portal Project ID'))
        self.assertEqual(len(b.get_sheet(sid)['rows']),2)
        self.assertEqual(op.vals(b.get_sheet(sid),b.get_sheet(sid)['rows'][0])['Status'],'Completed')


if __name__=='__main__':
    unittest.main()
