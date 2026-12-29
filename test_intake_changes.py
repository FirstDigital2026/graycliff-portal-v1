"""Offline regression coverage for genuine changes and passive correspondence."""
import unittest
from unittest.mock import patch

import email_deadlines as deadlines
import intake_changes as changes
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail


class Followup(unittest.TestCase):
    def setUp(self):
        self.old={'Task Name':'7888123 · 99 Example Rd','City':'Florence','Portal Project ID':'7888123',
                  'Portal Intake Key':'source','Portal Email Threads':'["thread"]','Portal Job Type':'Standard',
                  'Portal Email Updated At':'2026-12-20T13:00:00Z','Due Date':'2027-01-15'}
        self.item={'pid':'7888123','wo':'','type':'Standard','address':'99 Example Rd','city':'Florence'}
        self.title='Re: [EXTERNAL] 7888123 99 Example Rd'
        self.hold='Please hold off on this job. We need to walk the site first.'
        self.clear='The hold is lifted. You may proceed with this job.'

    def message(self,note,**kwargs):
        return {**mail(self.title,note),'conversationId':'thread','receivedDateTime':'2026-12-21T03:11:28Z',**kwargs}

    def apply(self,note,*,old=None,values=None,same_thread=True,closed=False,**kwargs):
        item=self.item.copy()
        row=self.old if old is None else old
        vals={} if values is None else dict(values)
        changes.apply_followup(self.message(note,**kwargs),row,item,vals,same_thread=same_thread,closed=closed)
        return vals,item

    def test_held_job_requires_exact_explicit_newer_clearance(self):
        vals,action=self.apply(self.hold)
        self.assertEqual(vals['Status'],'On hold')
        self.assertTrue(action['_suppress_dispatch'])
        old={**self.old,**vals,'Portal Email Updated At':'2026-12-21T03:11:28Z'}
        fresh='2026-12-23T03:11:28Z'
        unlocked,alert=self.apply(self.clear,old=old,receivedDateTime=fresh)
        self.assertEqual(unlocked['Status'],'Available')
        self.assertFalse(unlocked['Portal Hold Reason'] or unlocked['Portal Hold Waiting'])
        self.assertIn('No crew dispatched',alert['_office_action'])
        for patch in ({'Portal Hold Reason':'Office hold'},{'Portal Hold Waiting':'Another reason'},
                      {'Portal Assigned At':'2026-12-22T08:00:00Z'},{'Portal Email Updated At':'2026-12-22T08:00:00Z'},
                      {'Portal Planning Audit':'changed'},{'Portal Office Due Date':'2027-01-12'},
                      {'Portal Field Document Review':'confirm'},{'Due Date':'2027-01-13'}):
            vals,action=self.apply(self.clear,old={**old,**patch},receivedDateTime=fresh)
            self.assertNotIn('Status',vals)
            self.assertTrue(action.get('_office_action'))
        for other in ({'conversationId':'other'},{'hasAttachments':True},
                      {'from':{'emailAddress':{'address':'alternate@graycliffent.com'}}}):
            vals,action=self.apply(self.clear,old=old,receivedDateTime=fresh,**other)
            self.assertNotIn('Status',vals)
        vals,action=self.apply(self.clear,old=old)
        self.assertFalse(vals or action.get('_office_action'))

    def test_existing_crew_or_office_decision_protected(self):
        for extra in ({'Status':'Assigned'},{'Portal Claimed By':'worker@example.invalid'},
                      {'Portal Planning Audit':'manual'},{'Assigned Technician':'Worker'},
                      {'Portal Job Type':'Outage'},{'Status':'In progress'}):
            vals,item=self.apply(self.hold,old={**self.old,**extra})
            self.assertNotIn('Status',vals)
            self.assertTrue(item['_office_action'])
        vals,item=self.apply(self.hold,closed=True)
        self.assertFalse(vals or item.get('_office_action'))
        vals,item=self.apply(self.hold,old={**self.old,'Portal Billing Status':'Submitted'})
        self.assertFalse(vals or item.get('_office_action'))

    def test_hold_without_match_never_changes_another_job(self):
        for kwargs in ({'subject':'Re: 7888999 99 Example Rd'},{'same_thread':False},
                       {'subject':'Re: 7888123 15 Other Rd'},{'receivedDateTime':'2026-01-01T00:00:00Z'},
                       {'toRecipients':[]},{'isDraft':True},{'from':{'emailAddress':{'address':'other@example.invalid'}}}):
            vals,item=self.apply(self.hold,**kwargs)
            self.assertFalse(vals)
        vals,item=self.apply('Please hold off on this job at 12 Other Rd.')
        self.assertFalse(vals)
        self.assertTrue(item['_office_action'])

    def test_conditional_quoted_and_ambiguous(self):
        for note in ('FYI\nFrom: old@example.invalid\n'+self.hold,'Ok<blockquote>'+self.hold+'</blockquote>',
                     'Could you hold off on this job?', 'If needed, please hold off on this job.',
                     'Please do not hold this job.', 'Got it, thanks.'):
            vals,item=self.apply(note)
            self.assertNotIn('Status',vals)
        vals,item=self.apply('Just an update, thanks.')
        self.assertFalse(item.get('_office_action'))

    def test_hold_release_is_office_only_without_both_confirmations(self):
        old={**self.old,'Status':'On hold','Portal Hold Reason':'Awaiting release'}
        for note in ('Cable is in. Ready for splicing.',self.clear,'The permit is approved.'):
            vals,item=self.apply(note,old=old)
            self.assertNotIn('Status',vals)
            self.assertTrue(item['_office_action'])
            self.assertTrue(item['_suppress_dispatch'])
        for note in ('Not ready for splicing.','Once ready for splicing we will let you know.'):
            vals,item=self.apply(note,old=old)
            self.assertFalse(item.get('_office_action'))

    def test_orphaned_passive_replies_cannot_start_jobs(self):
        for note in ('Good job guys!!!','Waiting for one','I requested one earlier I will ask again',
                     "Thanks. No problem at all. Just wanted to make sure you weren't shorting yourself on billing."):
            with self.assertRaises(changes.PassiveReply):
                changes.validate_new(self.message(note+'\n\nFrom: old@example.invalid\nPlease send a splicer.'),self.item)
        with self.assertRaisesRegex(ValueError,'Hold requested'):
            changes.validate_new(self.message(self.hold),self.item)
        changes.validate_new(self.message('Please send a splicer today.'),self.item)
        changes.validate_new(self.message('Thanks for taking this new work.'),self.item)
        changes.validate_new(self.message('Thanks.'),dict(self.item,verified_work_package=True))

    def test_deadlines_use_local_date_and_preserve_prior_office_choice(self):
        for note,day in [('The due date on this one is 12.22.26','2026-12-22'),
                         ('Due date for this job is tomorrow the 21st.','2026-12-21'),
                         ('Due date for this one is today.','2026-12-20')]:
            msg=self.message(note)
            result=deadlines.completion_deadline(msg,note)
            self.assertEqual(result['date'],day)
            values=deadlines.deadline_values(dict(self.item,email_deadline=result),self.old,msg,'one',True,'Standard')
            self.assertEqual(values['Portal Email Due Date'],day)
            vals,_=self.apply(note,old={**self.old,'Portal Office Due Date':'2026-12-18'},values=values)
            self.assertNotIn('Due Date',vals)
            self.assertEqual(vals['Portal Email Due Date'],day)
        with self.assertRaises(ValueError):
            deadlines.completion_deadline(self.message(''), 'The due date for this one is tomorrow the 23rd.')
        self.assertEqual(deadlines.completion_deadline(self.message('',receivedDateTime='2027-01-01T01:00:00Z'),
                                                        'Due date is tomorrow the 1st.')['date'],'2027-01-01')

    def test_proposed_quoted_or_stale_deadlines(self):
        for note in ('Could the due date for this one be 12.22.26?', 'New due date is 12.22.26 if approved.',
                     'Is the due date on this one 12.22.26?', 'Original due date is 12.22.26.',
                     'FYI\nFrom: old@example.invalid\nDue date for this one is tomorrow.'):
            self.assertFalse(deadlines.completion_deadline(self.message(note),note))
        msg=self.message('Due date is 12.22.26',sender={'emailAddress':{'address':'other@example.invalid'}})
        self.assertFalse(deadlines.completion_deadline(msg,msg['body']['content']))
        old={**self.old,'Portal Email Updated At':'2026-12-24T02:15:00Z'}
        incoming={'email_deadline':{'date':'2026-12-22','instruction':'Due date is 12.22.26'}}
        self.assertFalse(deadlines.deadline_values(incoming,old,msg,'one',True,'Standard'))

    def test_confirmed_crq_changes_and_override_guards(self):
        old={**self.old,'Portal Job Type':'CRQ','Portal CRQ ID':'CRQ009991234567','Portal Planned Date':'2027-01-01'}
        self.title='Re: CRQ009991234567'
        for note,shift in [('The window is confirmed for 1/7/27 at 10:00 AM','Day'),
                           ('CRQ009991234567 for 1/7/27 00:00 to 06:00','Night')]:
            vals,_=self.apply(note,old=old)
            self.assertEqual(vals,{'Due Date':'2027-01-07','Portal Planned Date':'2027-01-07','Portal Work Shift':shift})
        stale={'Portal Planned Date':'2026-12-23','Due Date':'2026-12-23','Portal Work Shift':'Night'}
        for note in ('Confirmed for 1/7/27 00:00 if approved.','Tentative window for 1/7/27 at 00:00.',
                     'Window confirmed for 1/7/27 25:00.','Ok\nFrom: old@example.invalid\nConfirmed for 1/7/27 00:00.'):
            vals,_=self.apply(note,old=old,values=stale)
            self.assertFalse(vals)
        for extra in ({'Status':'On hold'},{'Portal Office Due Date':'2026-12-28'},
                      {'Portal Planning Audit':'manual'},{'Portal CRQ ID':'CRQ009991234568'}):
            vals,_=self.apply('Confirmed for 1/7/27 00:00',old={**old,**extra},values=stale)
            self.assertFalse(vals)

    def test_linked_hold_through_row_save(self):
        board=replay.SimulatedBoards()
        op.write(board,op.AREA['Florence'],self.old)
        msg=self.message(self.hold)
        source={**self.item,'subject':self.title,'body':self.hold,'ntp_due':''}
        state={'created':0,'updated':0}
        op.save_job_row(board,msg,source,'next',state,None)
        sheet=board.get_sheet(op.AREA['Florence'])
        self.assertEqual(state['created'],0)
        self.assertEqual(op.vals(sheet,sheet['rows'][0])['Status'],'On hold')
        self.assertTrue(source.get('_office_action'))


if __name__=='__main__':
    unittest.main()
