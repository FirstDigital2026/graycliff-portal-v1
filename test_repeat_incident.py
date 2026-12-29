"""Integration tests for a second outage at one site, using memory-only boards."""
from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import patch

import intake_replay as replay
from intake_guards import GuardReview
import operations_intake as op
from test_assignment_evidence import mail


class RepeatIncident(unittest.TestCase):
    site='42 Synthetic Rd'
    ticket='INC009999999992'
    title=f'Outage {ticket} {site} Florence, SC'
    command=f'Spectrum outage. Please send a splicer to {site}, Florence, SC.'

    def setUp(self):
        self.board=replay.SimulatedBoards()
        self.on_call=self.enterContext(patch.object(op,'assign_on_call',return_value='Synthetic on-call action'))
        self.message=dict(mail(self.title,self.command),id='new-source',
                          internetMessageId='<repeat-incident@example.invalid>',
                          conversationId='new-thread',receivedDateTime='2026-12-29T16:00:00Z')
        self.key=hashlib.sha256(self.message['internetMessageId'].encode()).hexdigest()

    def seed(self,area='Florence',**extra):
        old={'Task Name':self.site,'City':'Florence','Status':'Assigned',
             'Portal Job Type':'Outage','Portal Incident ID':'EV-ABCDEF123456',
             'Portal Email Threads':'["old-thread"]','Portal Intake Key':'old-source',
             'Portal Email Updated At':'2026-12-15T16:00:00Z',
             'Notes':'Synthetic prior outage'}
        op.write(self.board,op.SEARCH_SHEETS[area],{**old,**extra})

    def rows(self,area='Florence'):
        sheet=self.board.get_sheet(op.SEARCH_SHEETS[area])
        return [op.vals(sheet,row) for row in sheet['rows']]

    def process(self,**changes):
        results=replay.simulate({**self.message,**changes},[],self.board)
        self.assertEqual(len(results),1)
        created,area,kind,fields,item=results[0]
        self.assertEqual((area,kind),('Florence','Outage'))
        self.assertEqual(fields['Portal Incident ID'],self.ticket)
        return created,fields,item

    def review(self,**changes):
        before=deepcopy(self.board.boards)
        with self.assertRaises(GuardReview):
            self.process(**changes)
        self.assertEqual(self.board.boards,before)
        self.on_call.assert_not_called()

    def test_ticket_dispatch_preserves_history_and_only_creates_once(self):
        self.seed('History',Status='Billed')
        before=self.rows('History')
        created,fields,item=self.process()
        self.assertEqual(created,1)
        self.assertEqual(fields['Portal Intake Key'],self.key)
        self.assertEqual(item['_new_incident_source'],self.key)
        self.assertEqual(json.loads(fields['Portal Email Threads']),['new-thread'])
        for retry in ({},{'id':'after-folder-move'},{'id':'redelivered','conversationId':'another-thread'}):
            with self.subTest(retry=retry):
                created,again,_=self.process(**retry)
                self.assertEqual(created,0)
                self.assertEqual(again['Portal Intake Key'],self.key)
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(self.rows('History'),before)
        self.on_call.assert_called_once()

    def test_closed_placeholder_on_operational_board_also_survives(self):
        for status in ('Field complete','Billed'):
            with self.subTest(status=status):
                self.board=replay.SimulatedBoards()
                self.seed(Status=status)
                old=self.rows()[0]
                self.assertEqual(self.process()[0],1)
                self.assertEqual(self.process()[0],0)
                self.assertEqual(self.rows()[0],old)
                self.assertEqual(len(self.rows()),2)
        self.assertEqual(self.on_call.call_count,2)

    def test_active_placeholder_cannot_claim_an_independent_ticket(self):
        self.seed()
        self.review()
        self.seed('History',Status='Billed')
        self.review()

    def test_non_dispatch_cannot_bypass_the_history_guard(self):
        self.seed('History',Status='Billed')
        self.review(body={'content':'Spectrum reference only.'})
        self.review(subject='Re: '+self.title)
        self.review(body={'content':self.command+' Also see INC009999999993.'})

    def test_exact_ticket_beats_ambiguous_address_and_other_incident(self):
        self.seed()
        self.seed(**{'Portal Incident ID':'INC009999999991','Portal Intake Key':'different-incident'})
        self.seed(**{'Portal Incident ID':self.ticket,'Portal Intake Key':'correct-incident'})
        before=self.rows()
        created,fields,_=self.process()
        self.assertEqual(created,0)
        self.assertEqual(fields['Portal Intake Key'],'correct-incident')
        self.assertEqual(self.rows()[:2],before[:2])
        self.assertEqual(len(self.rows()),3)
        self.on_call.assert_not_called()

    def test_matching_original_source_can_fill_in_its_missing_ticket(self):
        self.seed(**{'Portal Intake Key':self.key})
        created,fields,_=self.process()
        self.assertEqual(created,0)
        self.assertEqual(fields['Portal Intake Key'],self.key)
        self.assertEqual(len(self.rows()),1)
        self.on_call.assert_not_called()

    def test_genuine_same_thread_ticket_enrichment_is_retained(self):
        self.seed(Status='Field complete')
        created,fields,_=self.process(conversationId='old-thread')
        self.assertEqual(created,0)
        self.assertEqual(fields['Status'],'Field complete')
        self.assertEqual(fields['Portal Intake Key'],'old-source')
        self.on_call.assert_not_called()

    def test_empty_rows_cannot_absorb_thread_or_incident(self):
        for extra in ({'Portal Email Threads':'["new-thread"]'},{'Portal Incident ID':self.ticket}):
            with self.subTest(field=next(iter(extra))):
                self.board=replay.SimulatedBoards()
                self.seed(**{'Task Name':'   ',**extra})
                self.review()
        self.board=replay.SimulatedBoards()
        self.seed('History',**{'Task Name':'','Portal Email Threads':'["new-thread"]'})
        self.review()

    def test_reply_target_gets_a_fresh_identity_check(self):
        self.seed()
        sid=op.AREA['Florence']
        rid=self.board.get_sheet(sid)['rows'][0]['id']
        op.confirm_reply_target(self.board,sid,rid)
        op.write(self.board,sid,{'Task Name':'  '},rid)
        with self.assertRaises(GuardReview):
            op.confirm_reply_target(self.board,sid,rid)
        with self.assertRaises(GuardReview):
            op.confirm_reply_target(self.board,sid,'missing')

    def test_no_phone_notification_after_a_hold_or_close(self):
        self.seed(**{'Portal Claimed By':'Synthetic'})
        sid=op.AREA['Florence']
        rid=self.board.get_sheet(sid)['rows'][0]['id']
        with patch('mail_automation.bridge') as send:
            for status in ('On hold','Hold','Complete','Cancelled','Deleted','Archived','Resolved'):
                with self.subTest(status=status):
                    op.write(self.board,sid,{'Status':status},rid)
                    result=op.notify_import_assignment(self.board,'florence:'+str(rid),'old-source')
                    self.assertEqual(result['state'],'NEEDS_ATTENTION')
            send.assert_not_called()

    def test_missing_or_malformed_thread_list_is_not_a_match(self):
        for stored in ('','[]','null','"new-thread"','{"new-thread":true}','not json'):
            with self.subTest(stored=stored):
                self.board=replay.SimulatedBoards()
                self.seed(**{'Portal Email Threads':stored})
                self.assertIsNone(op.thread_match(self.board,self.message))
                self.review()


if __name__=='__main__':
    unittest.main()
