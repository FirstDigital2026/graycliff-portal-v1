"""Synthetic rotation checks at assignment and notification. Never send a push."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import sqlite3
import unittest
from unittest.mock import patch

import intake_coverage as rotation
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail
from test_coverage_safety import roster, shift


SWITCH=datetime(2027,1,1,5,tzinfo=timezone.utc)
BEFORE=SWITCH-timedelta(seconds=5)
AFTER=SWITCH+timedelta(seconds=15)


class RotationDispatch(unittest.TestCase):
    def setUp(self):
        self.expected={}
        self.assertEqual(rotation.assign_on_call(roster(shift()),'Florence',self.expected,at=BEFORE),'')
        self.current=deepcopy(self.expected)

    def check(self,store,when=BEFORE):
        before=deepcopy((self.expected,self.current))
        warning=rotation.automatic_dispatch_issue(store,'Florence',self.expected,self.current,at=when)
        self.assertEqual(before,(self.expected,self.current))
        return warning

    def test_notification_rechecks_fresh_roster_and_identity(self):
        store=roster(shift())
        self.current['Portal Assigned At']=self.expected['Portal Assigned At'].replace('+00:00','Z')
        self.current['Portal Claimed By']=' TECH@example.invalid '
        self.assertEqual(self.check(store),'')
        store.get_sheet.assert_called_once_with(123,force=True)
        for change in ({'Assigned Technician':'Reassigned'}, {'Portal Claimed By':'other@example.invalid'},
                       {'Portal Claimed By':''},{'Portal Assigned At':SWITCH.isoformat()},
                       {'Portal Assigned At':'invalid'}, {'Portal Assigned At':'2026-12-31T23:59:55'}):
            with self.subTest(change=change):
                self.current={**self.expected,**change}
                self.assertTrue(self.check(store))

    def test_no_push_to_previous_shift_even_with_same_technician(self):
        for following in ([],[shift(start='2027-01-01',end='2027-02-01')],
                          [shift(start='2027-01-01',end='2027-02-01',Technician='Second',Email='next@example.invalid')],
                          [shift(start='2027-01-01',end='2027-02-01',**{'Not On Call':'Yes'})]):
            store=roster(shift(),*following)
            self.assertEqual(self.check(store,SWITCH-timedelta(seconds=1)),'')
            self.assertTrue(self.check(store,SWITCH))
            self.assertTrue(self.check(store,AFTER))
        self.assertTrue(self.check(roster(shift()),BEFORE-timedelta(seconds=1)))

    def test_mid_shift_edits_and_unavailable_roster(self):
        for rows in ([],[shift(),shift()],[shift(Technician='New')],[shift(Email='new@example.invalid')],
                     [shift(**{'Not On Call':'Yes'})],[shift(end='unknown')]):
            with self.subTest(rows=rows):
                self.assertTrue(self.check(roster(*rows)))
        store=roster(shift())
        store.get_sheet.side_effect=TimeoutError('sensitive provider text')
        warning=self.check(store)
        self.assertTrue(warning)
        self.assertNotIn('sensitive',warning)

    def test_malformed_unrelated_shift_warns_without_blocking_current_assignment(self):
        for invalid in (shift(start='2027-03-01',end='2027-02-01'),
                        shift(start='2027-03-01',end='invalid'),
                        shift(start='invalid',end='2026-10-01'),
                        shift(start='2026-10-01',end='2026-09-01')):
            store=roster(invalid,shift())
            alerts=rotation.coverage_alerts(store,at=BEFORE)
            self.assertEqual(len(alerts),1)
            self.assertIn('invalid rotation dates',alerts[0][1])
            values={}
            self.assertEqual(rotation.assign_on_call(store,'Florence',values,at=BEFORE),'')
            self.assertEqual(values,self.expected)
            self.assertEqual(self.check(store),'')
        alerts=rotation.coverage_alerts(roster(invalid,shift(),shift()),at=BEFORE)
        self.assertEqual(len(alerts),2)
        self.assertTrue(any('overlapping' in reason for _,reason in alerts))

    def test_potentially_active_malformed_shift_still_blocks(self):
        for row in (shift(start='2027-01-02',end='2026-12-28'),shift(start='invalid'),
                    shift(end='invalid'),shift(start='',end='')):
            store=roster(shift(),row)
            values={}
            self.assertIn('invalid rotation dates',rotation.assign_on_call(store,'Florence',values,at=BEFORE))
            self.assertFalse(values)
            self.assertTrue(self.check(store))

    def test_unknown_area_warns_without_guessing_or_warning_about_empty_periods(self):
        for area in ('Florecne',''):
            store=roster(shift(area),shift('Columbia'))
            alerts=rotation.coverage_alerts(store,at=BEFORE)
            self.assertEqual(len(alerts),1)
            self.assertEqual(alerts[0][0],'rotation-unknown-area')
            values={}
            self.assertIn('no on-call shift',rotation.assign_on_call(store,'Florence',values,at=BEFORE))
            self.assertFalse(values)
        for store in (roster(),roster({}),roster({'Not On Call':'No'}),roster(shift(' FLORENCE '))):
            self.assertEqual(rotation.coverage_alerts(store,at=BEFORE,lookahead_hours=72),[])


class AutomaticPhoneDispatch(unittest.TestCase):
    """Run the actual row builder, simulate a delay, then intercept the phone bridge."""
    def setUp(self):
        self.board=replay.SimulatedBoards()
        schedule=roster(shift())
        self.board.boards[123]=schedule.get_sheet.return_value
        self.board.list_sheets=schedule.list_sheets
        self.at=BEFORE
        eastern=rotation._eastern
        self.enterContext(patch.object(rotation,'_eastern',side_effect=lambda at:eastern(self.at if at is None else at)))
        message=dict(mail('Outage INC009999999992 42 Synthetic Rd Florence, SC',
                          'Spectrum outage. Please send a splicer to 42 Synthetic Rd, Florence, SC.'),
                     id='synthetic-source',internetMessageId='<shift-check@example.invalid>',
                     conversationId='new-thread',receivedDateTime='2027-01-01T04:59:50Z')
        [(created,market,kind,values,item)]=replay.simulate(message,[],self.board)
        self.assertEqual((created,market,kind),(1,'Florence','Outage'))
        self.expected=item['_auto_assignment']
        self.assertEqual(self.expected,{k:values[k] for k in ('Portal Claimed By','Assigned Technician','Portal Assigned At')})
        self.key=values['Portal Intake Key']
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.bridge=self.enterContext(patch('mail_automation.bridge',return_value={
            'state':'ACCEPTED','technician':values['Assigned Technician'],'jobKey':'florence:1'}))

    def notify(self):
        snapshot=deepcopy(self.board.boards)
        response=op.notify_import_assignment(self.board,'florence:1',self.key,lambda:self.conn,expected=self.expected)
        self.assertEqual(snapshot,self.board.boards)
        return response

    def test_valid_original_assignment_notifies_once(self):
        self.at=SWITCH-timedelta(seconds=1)
        self.assertEqual(self.notify()['state'],'ACCEPTED')
        self.bridge.assert_called_once_with(self.board,'POST','/fdgc/v1/assignment-alert',{'jobKey':'florence:1'})
        self.assertEqual(self.conn.execute('SELECT outcome FROM intake_dispatch_checks').fetchall(),[('ACCEPTED',)])

    def test_shift_expired_or_replaced_before_notification(self):
        self.at=AFTER
        self.assertEqual(self.notify()['state'],'NEEDS_ATTENTION')
        self.board.boards[123]=roster(shift(),shift(start='2027-01-01',end='2027-02-01',
            Technician='Next',Email='next@example.invalid')).get_sheet.return_value
        self.assertEqual(self.notify()['state'],'NEEDS_ATTENTION')
        self.bridge.assert_not_called()

    def test_office_claim_and_source_edits_block_stale_push(self):
        for changes in ({'Assigned Technician':'New','Portal Claimed By':'new@example.invalid'},
                        {'Portal Claimed By':''},{'Portal Intake Key':''}):
            with self.subTest(changes=changes):
                op.write(self.board,op.AREA['Florence'],{**self.expected,**changes},1)
                self.assertEqual(self.notify()['state'],'NEEDS_ATTENTION')
        self.bridge.assert_not_called()
