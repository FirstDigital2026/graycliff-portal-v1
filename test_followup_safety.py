"""Exercise intake end to end with synthetic messages and memory-only boards."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

import intake_changes as changes
from intake_guards import GuardReview, Withdrawn, withdrawals
from intake_instructions import OfficeInstruction
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail


class Safety(unittest.TestCase):
    def setUp(self):
        self.sid=op.AREA['Florence']
        self.title='Re: 7999901 42 Synthetic Rd Florence SC Spectrum push light'
        self.source={'Task Name':'7999901 · 42 Synthetic Rd','City':'Florence','Portal Project ID':'7999901',
                     'Portal Intake Key':'original','Portal Email Threads':'["thread"]','Portal Job Type':'Standard',
                     'Portal Email Updated At':'2026-12-20T13:00:00Z','Due Date':'2027-01-15',
                     'Notes':'Email intake: Synthetic scope'}
        self.board=replay.SimulatedBoards()
        columns=self.board.boards[self.sid]['columns']
        for field in ['Manager notes','Portal Project Note','Portal Last Field Update','Portal Field Audit','Physical Address']:
            if field not in {c['title'] for c in columns}:
                columns.append({'id':len(columns)+1,'title':field})
        self.enterContext(patch.object(op,'assign_on_call',return_value='Synthetic on-call action'))

    def seed(self,**more):
        op.write(self.board,self.sid,{**self.source,**more})

    def message(self,note,title='',thread='thread',day=21):
        return dict(mail(title or self.title,note),id='synthetic-'+str(day),conversationId=thread,
                    receivedDateTime=f'2026-12-{day}T18:10:00Z')

    def only(self,message):
        rows=replay.simulate(message,[],self.board)
        self.assertEqual(len(rows),1)
        return rows[0]

    def rejected(self,message,error):
        before=deepcopy(self.board.boards)
        with self.assertRaises(error):
            self.only(message)
        self.assertEqual(before,self.board.boards)
        op.assign_on_call.assert_not_called()

    def test_confirmed_orders_awaiting_a_window_get_one_undated_hold(self):
        for i,note in enumerate(('This is ready for splicing. When do you want to set the CRQ for?',
                                 'This site will need a CRQ to be scheduled. Please let us know in advance.')):
            self.board=replay.SimulatedBoards()
            subject='7999901 42 Synthetic Rd Florence SC'
            msg=self.message(note,subject)
            item=dict(type='CRQ',subject=subject,body=note,pid='7999901',wo='9988776' if i==0 else '',
                      address='42 Synthetic Rd',city='Florence',market='Florence',ntp_due='2027-01-10' if i==0 else '',
                      crq_id='',incident_id='',planned_date='',work_shift='',email_deadline={})
            state=dict(created=0,updated=0)
            market,sid,row,kind,closed=op.save_job_row(self.board,msg,item,'source',state,None)
            v=op.vals(self.board.get_sheet(sid),row)
            self.assertEqual((kind,v['Status'],state['created']),('CRQ','On hold',1))
            self.assertTrue(item['_pending_order'] and item['_suppress_dispatch'] and item['_office_action'])
            self.assertTrue(v['Portal Hold Reason'] and v['Portal Hold Waiting'])
            self.assertFalse(any(v.get(k) for k in ('Portal Planned Date','Due Date','Portal NTP Due Date',
                                                    'Portal Work Shift','Assigned Technician','Portal Claimed By')))
            self.assertEqual(len(self.board.get_sheet(sid)['rows']),1)
            op.assign_on_call.assert_not_called()

    def test_window_question_requires_a_confirmed_new_site(self):
        item=dict(type='CRQ',market='Florence',city='Florence',pid='7999901',address='42 Synthetic Rd',wo='9966554')
        note='When do you want to schedule a cutover?'
        for msg,extra in [(self.message(note),{}),(self.message(note,'New order'),{'pid':''}),
                          (self.message(note,'New order'),{'city':''}),
                          (self.message(note,'New order'),{'planned_date':'2027-02-02'}),
                          (self.message(note,'New order'),{'wo':''}),
                          (self.message('Do not schedule a cutover. '+note,'New order'),{})]:
            self.assertFalse(changes.needs_window(msg,{**item,**extra}))

    def test_cancellations_are_not_assignments_or_correspondence(self):
        for prior in [False,True]:
            if prior:
                self.seed()
            for note in ('This one is cancelled.', 'This one has been canceled.', 'Please cancel this job.',
                         'Please disregard this request.', 'Stand down on this one.', 'Stop work.',
                         'We no longer need a splicer here.', 'A crew is no longer needed.',
                         'Please disregard this one.', 'Please ignore this job.', 'Please stop.',
                         'No need to send anyone.', 'We no longer need you to dispatch a crew.'):
                with self.subTest(note=note,existing=prior):
                    self.rejected(self.message(note),OfficeInstruction)

    def test_actionable_updates_get_office_alerts_on_replies(self):
        with patch('intake_alerts.notify',return_value='accepted') as alert:
            for text in ('Stand down.', 'Hold off for now.', 'Please put this job on hold.',
                         'The hold is lifted.', 'We no longer need a splicer here.'):
                op.intake_alert_detail(None,'offline','one',self.message(text),'Confirm before dispatch.')
            self.assertEqual(alert.call_count,5)
            for note in ('Acknowledged.', 'Okay\nFrom: old\nPlease put this job on hold.',
                         'Please do not cancel this job.', 'FYI<blockquote>Stand down</blockquote>'):
                op.intake_alert_detail(None,'offline','two',self.message(note),'Informational')
            self.assertEqual(alert.call_count,5)
            op.intake_alert_detail(None,'offline','three',self.message('See attached.'),'Conflicting CRQs',review=True)
            self.assertEqual(alert.call_count,6)

    def test_pauses_only_for_verified_existing_job(self):
        for note in ('Please put this job on hold.', 'This one has been placed on hold.',
                     'Hold off for now.', 'Do not send a crew.', 'Do not send anyone to this site.',
                     'Please do not roll a truck.', "Don't dispatch.", 'This job has been put on hold.'):
            with self.subTest(note=note):
                self.board=replay.SimulatedBoards()
                msg=self.message(note)
                self.assertTrue(changes.is_change(msg))
                self.rejected(msg,ValueError)
                self.seed()
                created,_,_,row,item=self.only(msg)
                self.assertFalse(created)
                self.assertEqual(row['Status'],'On hold')
                self.assertTrue(item['_suppress_dispatch'] and item['_office_action'])
                self.assertEqual(row['Due Date'],self.source['Due Date'])

    def test_unverified_or_allocated_pause_alerts_without_changing_work(self):
        for extra,thread in [({'Status':'Assigned'},'thread'), ({},'other')]:
            self.board=replay.SimulatedBoards()
            self.seed(**extra)
            _,_,_,row,item=self.only(self.message('Please put this job on hold.',thread=thread))
            self.assertNotEqual(row.get('Status'),'On hold')
            self.assertTrue(item['_office_action'] and item['_suppress_dispatch'])

    def test_hold_releases_require_complete_unchanged_clearance(self):
        go='The hold is lifted. You may proceed with this job.'
        self.rejected(self.message(go),ValueError)
        self.seed()
        self.only(self.message('Put this job on hold.'))
        held=deepcopy(self.board.boards)
        for note,extra in [
            (go+'\nThanks, please do not send anyone until Monday.',{}),
            (go+'\nThanks\nCorrection: This work is on hold.',{}),
            ('<div>'+go+'</div><div>Thanks</div><div>Do not dispatch.</div>',{}),
            (go,{'Notes':'Office: Do not dispatch.'}),
            (go,{'Manager notes':'Permit is still pending.'}),
            (go,{'Portal Project Note':'Build not complete.'}),
            (go,{'Portal Last Field Update':'2026-12-21T22:00:00Z'}),
            (go,{'Portal Field Audit':'Technician already working.'}),
            (go,{'Physical Address':'44 Synthetic Road'}),
            (go,{'Portal Hold Reason':'Funding authorization outstanding'}),
            (go,{'Due Date':'2027-01-16'}),
        ]:
            with self.subTest(note=note,extra=extra):
                self.board.boards=deepcopy(held)
                if extra:
                    op.write(self.board,self.sid,extra,1)
                _,_,_,row,item=self.only(self.message(note,day=22))
                self.assertEqual(row['Status'],'On hold')
                self.assertTrue(item['_office_action'] and item['_suppress_dispatch'])
        self.board.boards=held
        _,_,_,row,item=self.only(self.message(go+'\nFrom: previous\nDo not dispatch.',day=22))
        self.assertEqual(row['Status'],'Available')
        self.assertTrue(item['_suppress_dispatch'])

    def test_withdrawn_site_without_pid_requires_confirmation(self):
        rules=withdrawals([{'State':'Withdrawn','Message Key':'withdrawn:synthetic',
                            'Detail':json.dumps(dict(pid='7999901',market='Florence',
                                                     city='Florence',address='42 Synthetic Road'))}])
        def outage(number):
            site=f'{number} Synthetic Rd Florence, SC'
            return dict(self.message('Spectrum outage. Please send a splicer to '+site+'.',
                                     'Outage '+site),_withdrawn=rules)
        self.rejected(outage(42),GuardReview)
        self.rejected(dict(self.message('Please proceed.'),_withdrawn=rules),Withdrawn)
        self.assertTrue(self.only(outage(420))[0])
        op.assign_on_call.assert_called_once()
        for extra in [{'incident_id':'INC009999999991'},{'crq_id':'CRQ009999999991'},
                      {'pid':'7999902'},{'city':'Elsewhere'},{'market':'Columbia'}]:
            from intake_guards import check_withdrawal
            item=dict(pid='',address='42 Synthetic Road',city='Florence',market='Florence')
            check_withdrawal(outage(42),{**item,**extra},'synthetic',creating=True)

    def test_phase_conflicts_cannot_overwrite_existing_job_by_identifier(self):
        for old in ({},{'Portal Job Type':'CRQ','Portal CRQ ID':'CRQ005009999901'}):
            self.board=replay.SimulatedBoards()
            self.seed(**old)
            for number in (42,420):
                for thread in ('thread','other'):
                    with self.subTest(old=old,number=number,thread=thread):
                        msg=self.message('Spectrum confirmed the CRQ005009999902 for 12/25/26 at 11:30 pm.',
                            f'CRQ005009999902 PID 7999901 {number} Synthetic Rd Florence, SC',thread=thread)
                        self.rejected(msg,GuardReview)
            self.rejected(self.message('Spectrum dispatch.','7999901 420 Synthetic Rd Florence SC',
                                        thread='other'),GuardReview)

    def test_retained_crq_cannot_hide_a_new_ticket_on_same_thread(self):
        self.seed(**{'Portal Job Type':'CRQ','Portal CRQ ID':'CRQ005009999901',
                     'Portal Printed Identifiers':json.dumps({'crq_id':'CRQ005009999901'})})
        self.rejected(self.message('Spectrum confirmed the CRQ005009999902 for 12/25/26 at 11:30 pm.',
                      'CRQ005009999902 PID 7999901 42 Synthetic Rd Florence, SC'),GuardReview)

    def test_delayed_clearance_cannot_release_past_due_work(self):
        self.seed()
        self.only(self.message('Please hold this job.'))
        msg=self.message('The hold is lifted. You may proceed with this job.',day=22)
        item=op.message_item(self.board,msg,[])
        with patch.object(op,'now',return_value='2027-01-16T05:00:00Z'):
            _,sid,row,_,_=op.save_job_row(self.board,msg,item,'late',{'updated':0},Mock())
        self.assertEqual(op.vals(self.board.get_sheet(sid),row)['Status'],'On hold')
        self.assertTrue(item['_office_action'] and item['_suppress_dispatch'])

    def test_delayed_or_uncertain_crq_preserves_original_window(self):
        self.seed(**{'Portal Job Type':'CRQ','Portal CRQ ID':'CRQ005009999901','Portal Planned Date':'2027-01-07'})
        baseline=deepcopy(self.board.boards)
        for note in ('Confirmed for 12/22/26 10:00 AM','Confirmed for 12/24/26 12:00 AM',
                     'Please reschedule this cutover.', 'This window has been postponed.',
                     'Confirmed for 12/28/26 12:00 AM if approved.'):
            with self.subTest(note=note):
                self.board.boards=deepcopy(baseline)
                msg=self.message(note,'Re: CRQ005009999901 PID 7999901 42 Synthetic Rd Florence SC')
                item=op.message_item(self.board,msg,[])
                with patch.object(op,'now',return_value='2026-12-24T05:30:00Z'):
                    _,sid,row,_,_=op.save_job_row(self.board,msg,item,'late',{'updated':0},Mock())
                self.assertEqual(op.vals(self.board.get_sheet(sid),row)['Portal Planned Date'],'2027-01-07')
                self.assertTrue(item['_office_action'] and item['_suppress_dispatch'])
        with self.assertRaises(GuardReview):
            changes.check_window(dict(self.message('Approved.'),_intake_at='2026-12-25T05:00:00Z'),
                                 dict(type='CRQ',planned_date='2026-12-24'))

    def test_steady_jobs_do_not_match_nearby_house_numbers(self):
        self.seed()
        for number in (4,420,142):
            self.assertIsNone(op.locate(self.board,dict(pid='',wo='',address=f'{number} Synthetic Rd',city='Florence')))
        found=op.locate(self.board,dict(pid='7999901',wo='',address='42 Synthetic Road',city='Florence'))
        self.assertEqual(found[2]['id'],1)

    def test_field_review_survives_followup(self):
        self.seed()
        msg=self.message('Use the back gate.')
        item=op.message_item(self.board,msg,[])
        item['_document_followup']='Check attachment.'
        with patch.object(op,'capture_email_files'),patch.dict('sys.modules',
                {'field_documents':Mock(sync_row=Mock(return_value={'review':'Check labels.'}))}), \
                patch.object(op,'write',wraps=op.write) as write:
            op.save_message(self.board,'offline',msg,item,[],'source',{'created':0,'updated':0})
            self.assertEqual(write.call_args.args[2]['Portal Field Document Review'],'Check labels.\nCheck attachment.')
            self.assertEqual(op.merge_document_review('Check labels.\nCheck attachment.','Check attachment.'),
                             'Check labels.\nCheck attachment.')


if __name__=='__main__':
    unittest.main()
