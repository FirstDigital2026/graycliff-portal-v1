"""Verify the classification and assignment of an existing job, without live services."""
import unittest
from unittest.mock import patch
import intake_replay as replay
import operations_intake as op
import intake_escalation as escalation
from test_assignment_evidence import mail


def reply(text='Please handle this as an outage.'):
    return dict(mail('Re: [EXTERNAL] FW: Cold install',text+'\nGet Outlook for iOS\n'),
                conversationId='shared',id='two',receivedDateTime='2026-12-21T13:00:00Z')


class Escalation(unittest.TestCase):
    def setUp(self):
        self.store = replay.SimulatedBoards()
        self.sid = op.AREA['Florence']
        self.sheet = self.store.get_sheet(self.sid)
        self.sheet['columns'] += [{'title':name,'id':i} for i,name in enumerate(
            ('Portal Job Type Audit','Portal Planning Audit','Portal Billing Status'),200)]
        op.write(self.store,self.sid,{
            'Portal Intake Key':'a'*64,'Portal Job Type':'Standard','Task Name':'7999651 · 45 Example Rd',
            'City':'Florence','Portal Project ID':'7999651','Portal Email Threads':'["shared"]',
            'Notes':'Email intake: FW: [EXTERNAL] FW: Cold install\nCheck scheduling.',
            'Portal Email Updated At':'2026-12-21T12:42:00Z'})
        roster = {'columns':[{'title':k,'id':n} for n,k in enumerate(
            ['Area','Start Date','End Date','Email','Technician'])],
            'rows':[{'id':1,'cells':[{'columnId':n,'value':v} for n,v in enumerate(
                ['Florence','2000-01-01','2099-01-01','oncall@example.invalid','Test Tech'])]}]}
        self.store.boards[123] = roster
        self.store.list_sheets=lambda:[{'id':123,'name':'Graycliff On Call Rotation'}]

    def test_explicit_order_updates_one_job_once(self):
        msg=reply("I have been instructed to treat this as a no light. Per the coordinator.")
        first=replay.simulate(msg,[],self.store)[0]
        self.assertEqual(first[:3],(0,'Florence','Outage'))
        self.assertEqual(first[4]['_alert_source'],'a'*64)
        second=replay.simulate(msg,[],self.store)[0]
        self.assertNotIn('_alert_source',second[4])
        self.assertEqual(len(self.sheet['rows']),1)
        self.assertEqual(first[3]['Portal Incident ID'],second[3]['Portal Incident ID'])
        self.assertEqual(second[3]['Assigned Technician'],'Test Tech')
        self.assertEqual(second[3]['Portal Intake Key'],'a'*64)
        self.assertEqual(second[3]['Portal Project ID'],'7999651')

    def test_preserves_crew_or_ambiguous_rotation(self):
        self.store.boards[123]['rows']*=2
        self.assertFalse(replay.simulate(reply(),[],self.store)[0][3].get('Assigned Technician'))
        self.setUp()
        op.write(self.store,self.sid,{'Status':'Assigned','Assigned Technician':'Original Crew',
                                      'Portal Claimed By':'assigned@example.invalid'},1)
        result=replay.simulate(reply(),[],self.store)[0]
        self.assertEqual(result[2],'Outage')
        self.assertEqual(result[3]['Assigned Technician'],'Original Crew')
        self.assertNotIn('_alert_source',result[4])

    def test_closed_scheduled_manual_and_held_work(self):
        for changes in [{'Status':'Complete'},{'Status':'On hold'},{'Status':'Canceled'},
                        {'Portal Job Type Audit':'office override'},{'Portal Hold Reason':'funding'},
                        {'Portal CRQ ID':'CRQ123456'},{'Portal Planned Date':'2026-12-31'},
                        {'Portal Billing Status':'Submitted'},{'Portal Job Type':'Project'},
                        {'Portal Job Type':'CRQ'},{'Notes':'Other work'}, {'Portal Project ID':''},
                        {'Portal Email Updated At':'2026-12-21T14:00:00Z'}]:
            with self.subTest(change=changes):
                self.setUp()
                op.write(self.store,self.sid,changes,1)
                linked=op.thread_match(self.store,reply())
                self.assertFalse(escalation.eligible(reply(),linked))

    def test_ambiguous_or_external_text_cannot_promote(self):
        for text in ['Is this an outage?', 'Please handle this as an outage?',
                     'Do not handle this as an outage.', 'Never run this as a no light.',
                     'Please handle this as an outage. Job closed.',
                     'If this fails, please treat this as an outage.',
                     'Please treat it as an outage at 11 Other St.',
                     'Regular request.\nFrom: Example\nPlease treat it as an outage.',
                     '<blockquote>Please handle this as an outage.</blockquote>']:
            self.assertFalse(escalation.instruction(reply(text),[]))
        for changes in [{'toRecipients':[]},{'subject':'FW: Cold install'},
                        {'sender':{'emailAddress':{'address':'untrusted@example.invalid'}}},
                        {'subject':'Re: Job number 8177'}]:
            self.assertFalse(escalation.instruction(dict(reply(),**changes),[]))
        self.assertFalse(escalation.instruction(reply(),[{'name':'new.pdf'}]))
        self.assertIsNone(op.message_item(self.store,reply(),[],allow_body_dispatch=False).get('_outage_reply'))

    def test_recheck_under_lock(self):
        msg=reply()
        item=op.message_item(self.store,msg,[])
        self.assertIn('_outage_reply',item)
        op.write(self.store,self.sid,{'Status':'Complete'},1)
        with patch.object(op,'assign_on_call') as assign:
            result=op.save_job_row(self.store,msg,item,'b'*64,{'created':0,'updated':0},None)
            self.assertEqual(result[3:5],('Standard',True))
            assign.assert_not_called()
        op.write(self.store,self.sid,{'Portal Email Threads':'[]'},1)
        with self.assertRaises(ValueError):
            op.save_job_row(self.store,msg,item,'b'*64,{'created':0,'updated':0},None)


if __name__=='__main__':
    unittest.main()
