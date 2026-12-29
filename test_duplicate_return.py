"""Synthetic evidence for forwarding correspondence off a canceled duplicate."""
from copy import deepcopy
import hashlib
import unittest
from unittest.mock import patch

import intake_replay as replay
from intake_guards import GuardReview, Withdrawn
from intake_instructions import OfficeInstruction
import operations_intake as op
import test_delivery_resilience as delivery
from test_assignment_evidence import mail
from test_return_visit import TITLE, message, LOGO


LIVE=op.AREA['Florence']
HISTORY=op.SEARCH_SHEETS['History']
MARKER='[Return follow-up: history:1]'


def reply(text,quoted=False):
    if quoted:
        text+='\nFrom: Operator <operator@graycliffent.com>\nTo: dispatch@example.invalid\nSubject: Fw: '+TITLE+'\n'+message()['body']['content']
    return dict(mail('Re: '+TITLE,text),id='new',conversationId='return-request',
                internetMessageId='<new@example.invalid>',receivedDateTime='2026-12-20T17:00:00Z')


def fixture(active=None,archived=None):
    store=replay.SimulatedBoards()
    for sheet in store.boards.values():
        for name in ('Manager notes','Portal Field Audit','Archived','Done','Date Completed'):
            if not any(c['title']==name for c in sheet['columns']):
                sheet['columns'].append({'id':len(sheet['columns'])+1,'title':name})
    original={'Task Name':'7999834 · 42 FICTIONAL RD','City':'Hartsville','Status':'En route',
              'Portal Job Type':'Standard','Portal Project ID':'7999834','Portal Work Order':'1234567',
              'Portal Intake Key':'a'*64,'Notes':'Urgent no-light return requested by coordinator.\nInitial order.',
              'Manager notes':'En route\n'+MARKER+'\nSee office','Due Date':'2026-12-30',
              'Portal Email Threads':'["construction"]','Portal Email Updated At':'2026-12-20T16:15:00Z',
              'Assigned Technician':'Test technician','Portal Claimed By':'test@example.invalid'}
    duplicate={'Task Name':'7999834 · 42 Fictional Road · No light return visit',
               'City':'Hartsville','Portal Job Type':'Outage','Status':'Canceled','Portal Project ID':'7999834',
               'Portal Field Audit':'Portal status: Canceled | Operator | 2026-12-20T16:30:00Z\nduplicate job',
               'Portal Intake Key':hashlib.sha256(message()['internetMessageId'].encode()).hexdigest(),
               'Portal Email Threads':'["return-request"]','Portal Email Updated At':'2026-12-20T16:00:00Z',
               'Notes':'Service return.\nEmail intake: Fw: [EXTERNAL] RE: '+TITLE,'Archived':True}
    op.write(store,LIVE,{**original,**(active or {})})
    op.write(store,HISTORY,{**duplicate,**(archived or {})})
    return store


def values(store,sid=LIVE):
    sheet=store.get_sheet(sid)
    return op.vals(sheet,sheet['rows'][0])


class DuplicateReturn(unittest.TestCase):
    def setUp(self):
        self.assign=self.enterContext(patch.object(op,'assign_on_call',side_effect=AssertionError('No new dispatch')))

    def assert_routes(self,m,urgent):
        store=fixture()
        active=values(store)
        archived=deepcopy(store.get_sheet(HISTORY))
        for _ in range(2):
            [(created,area,kind,row,item)]=replay.simulate(m,[LOGO],store)
            self.assertEqual((created,area,kind),(0,'Florence','Standard'))
            self.assertTrue(item['_suppress_dispatch'])
            self.assertEqual(bool(item.get('_office_action')),urgent)
            self.assertEqual(row,{**active,'Portal Email Updated At':m['receivedDateTime']})
            self.assertEqual(store.get_sheet(HISTORY),archived)
            self.assertEqual(len(store.get_sheet(LIVE)['rows']),1)
        self.assign.assert_not_called()

    def test_ack_and_operational_replies_with_or_without_quoted_signatures(self):
        for quoted in (True,False):
            for text,urgent in [('Thank you!',False),('Thanks for the update.',False),('ETA?',True),
                                ('Thanks!\n---\nOperator, Graycliff Enterprise Solutions\n22 Work Rd, Florence SC',False),
                                ('Thanks. Please send someone back immediately.',True),
                                ('Please hold this job.',True),('We still have no light. Send a splicer now.',True),
                                ('Please send a splicer to 42 Fictional Road, Hartsville SC 29550. PID 7999834.',True)]:
                with self.subTest(text=text,quoted=quoted):
                    self.assert_routes(reply(text,quoted),urgent)

    def test_repeated_forward_never_reattaches_original_canceled_message(self):
        self.assert_routes(dict(message(),internetMessageId='<new-visit@example.invalid>',
                                receivedDateTime='2026-12-20T17:00:00Z'),True)
        with self.assertRaises(GuardReview):
            replay.simulate(message(),[],fixture())

    def test_ambiguous_or_unconfirmed_handoff_never_writes(self):
        for missing in ({'Manager notes':''},{'Manager notes':MARKER+' pending'},
                        {'Manager notes':'[Return follow-up: history:2]'},
                        {'Portal Project ID':'7999835'},{'City':'Florence'},
                        {'Task Name':'7999834 · 42 Fictional Rd Unit B'},
                        {'Status':'Complete'},{'Status':'On hold'},{'Notes':'Original order'}):
            store=fixture(missing)
            with self.subTest(change=missing),self.assertRaises(GuardReview):
                replay.simulate(reply('Dispatch now.'),[],store)
        for change in ({'Portal Field Audit':'Portal status: Canceled\nNo more work.'},
                       {'Portal Field Audit':'duplicate job'},{'Portal Intake Key':''}):
            with self.subTest(change=change),self.assertRaises(GuardReview):
                replay.simulate(reply('Dispatch now.'),[],fixture(archived=change))
        store=fixture()
        op.write(store,LIVE,dict(values(store),**{'Manager notes':''}))
        with self.assertRaises(GuardReview):
            replay.simulate(reply('Dispatch now.'),[],store)

    def test_current_contradictions_and_instructions_bypass_correspondence(self):
        store=fixture()
        before=deepcopy(store.boards)
        for text in ('PID 7999835','WO 9999999','INC123456789','43 Fictional Rd, Hartsville SC',
                     '42 Fictional Rd Unit B','42 Fictional Rd, Florence SC','Another job for you',
                     'The tower in Florence','42 Fictional Rd in Hartsville NC'):
            with self.subTest(text=text),self.assertRaises(GuardReview):
                replay.simulate(reply(text),[],store)
        for text in ('Stand down.','Please cancel this job.','Correct the PID to 7999835.'):
            with self.assertRaises(OfficeInstruction):
                replay.simulate(reply(text),[],store)
        for m in (dict(reply('ETA?'),isDraft=True),dict(reply('ETA?'),subject='Re: Other site'),
                  dict(reply('ETA?'),toRecipients=[]),dict(reply('ETA?'),sender={'emailAddress':{'address':'external@example.invalid'}})):
            with self.assertRaises(GuardReview):
                replay.simulate(m,[],store)
        with self.assertRaises(GuardReview):
            replay.simulate(reply('ETA?'),[dict(name='updated.pdf',contentType='application/pdf')],store)
        with self.assertRaises(Withdrawn):
            replay.simulate(dict(reply('ETA?'),_withdrawn=[('7999834','42fictionalrd','hartsville','Florence')]),[],store)
        self.assertEqual(store.boards,before)

    def test_fresh_identity_check_under_save_guard(self):
        store=fixture()
        m=reply('Please send the crew.')
        item=op.message_item(store,m,[])
        for sid,change in [(LIVE,{'Manager notes':''}),(LIVE,{'Portal Intake Key':'c'*64}),
                           (HISTORY,{'Portal Field Audit':''}),(HISTORY,{'Portal Email Threads':'[]'})]:
            changed=deepcopy(store)
            op.write(changed,sid,change,1)
            before=deepcopy(changed.boards)
            with self.assertRaises(GuardReview):
                op.save_job_row(changed,m,item,hashlib.sha256(m['internetMessageId'].encode()).hexdigest(),
                                dict(created=0,updated=0),None)
            self.assertEqual(changed.boards,before)

    def test_mailbox_loop_retains_reply_and_requests_one_private_alert(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        source=dict(reply('The tower still has no light. Please send the splicer back.',True),
                    receivedDateTime=case.ago(3))
        case.key=hashlib.sha256(source['internetMessageId'].encode()).hexdigest()
        case.list_recent_messages.return_value=[source]
        case.get_message_details.return_value=source
        store=fixture()
        store.boards[1]=case.ledger
        store.list_row_attachments=case.store.list_row_attachments
        store.attach_file_to_row=case.store.attach_file_to_row
        with patch('intake_monitor.reconcile'),patch('intake_monitor.report') as alert, \
             patch.object(op,'notify_import_assignment') as phone,patch('intake_receipt.finish') as receipt, \
             patch.object(op,'capture_email_files',wraps=op.capture_email_files) as capture:
            stats=op.run(store,case.db,monitor_intake=True)
        self.assertEqual((stats['created'],stats['updated'],stats['failed']),(0,1,0))
        self.assertEqual((case.info['State'],case.info['Job Key']),('Imported','florence:1'))
        self.assertEqual(capture.call_args.args[3:5],(LIVE,1))
        alert.assert_called_once()
        self.assertIn('Urgent return follow-up',alert.call_args.args[-2])
        self.assertEqual(alert.call_args.args[-1],'florence:1')
        self.assign.assert_not_called()
        phone.assert_not_called()
        receipt.assert_not_called()
