"""Synthetic calendar entries and local-only monitor recovery checks."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

import intake_alerts as alerts
import intake_monitor as watch
import operations_intake as op
import test_intake_monitor as monitor


class Windows(unittest.TestCase):
    def setUp(self):
        t=self.t=monitor.Monitor()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.sid=op.AREA['Florence']
        self.site={'Task Name':'Example site','Portal Job Type':'CRQ','Status':'Assigned',
                   'Portal CRQ ID':'CRQ005000111111'}
        self.marker='CRQ005000111111 | 2027-01-04, 2027-01-05 | 08:00-17:00 ET'
        t.now=datetime(2027,1,5,18,tzinfo=timezone.utc)
        t.quiet['Last Checked']=t.age(1)

    def _released(self):
        t=self.t
        watch.receipts.initialize(t.db)
        t.sheets[self.sid]=monitor.sheet({**t.job,'Status':'Available'})
        t.conn.execute('INSERT INTO intake_held_sources VALUES (?,?,?)',('florence:1',t.key,t.now.timestamp()-600))
        t.conn.execute('INSERT INTO intake_receipts VALUES (?,?,?,?,?,?)',
                       ('florence:1',t.key,'ACCEPTED',t.age(60*24*8),'draft',''))
        return t

    def test_released_after_eight_days_checks_the_exact_saved_draft(self):
        t=self._released()
        with patch.object(watch.receipts,'receipt_in_sent',return_value=True) as found:
            self.assertEqual(t.run_pass()['releasedVerified'],1)
            t.run_pass()
            found.assert_called_once_with('token','florence:1',expected='draft')
        self.assertEqual(t.conn.execute('SELECT state FROM intake_receipts').fetchone()[0],'VERIFIED_SENT')
        self.assertFalse(t.messages)

    def test_released_without_sent_copy_still_alerts_once(self):
        t=self._released()
        with patch.object(watch.receipts,'receipt_in_sent',return_value=False) as found:
            for _ in range(3):
                self.assertEqual(t.run_pass()['releasedWarnings'],1)
            found.assert_called_once_with('token','florence:1',expected='draft')
        msg,=t.messages
        self.assertEqual(str(msg['To']),alerts.RECIPIENT)
        self.assertIn('without a verified acknowledgment',msg.get_content())

    def test_missing_date_privately_once_and_resets(self):
        t=self.t
        t.sheets[self.sid]=monitor.sheet(self.site)
        for _ in range(4):
            stats=t.run_pass()
            self.assertEqual((stats['missingWindowDates'],stats['windowWarnings']),(1,1))
        msg,=t.messages
        self.assertEqual(str(msg['To']),alerts.RECIPIENT)
        self.assertFalse(msg['Cc'] or msg['Bcc'])
        self.assertIn('no planned date',msg.get_content())
        self.assertIn('job=florence%3A1',msg.get_content())
        t.sheets[self.sid]=monitor.sheet({**self.site,'Portal Planned Date':'2027-01-09'})
        self.assertEqual(t.run_pass()['windowWarnings'],0)
        t.sheets[self.sid]=monitor.sheet({**self.site,'Portal Job Type':'Project'})
        self.assertEqual(t.run_pass()['missingWindowDates'],1)
        self.assertEqual(len(t.messages),2)
        t.store._request.assert_not_called()

    def test_legacy_titles_closed_holds_and_unrelated_jobs_do_not_trigger(self):
        variants=[{'Done':True},{'Archived':True},{'Date Completed':'2026-12-24'},
                  {'Portal Original Job Key':'florence:9'},{'Status':'Canceled'},
                  {'Status':'On hold','Portal Hold Reason':'Awaiting release'},
                  {'Status':'Complete'},{'Portal Job Type':'Standard'},{'Task Name':''},
                  {'Portal CRQ ID':'none'},{'Portal CRQ ID':'','Task Name':'CRQ005000111111'}]
        self.t.sheets[self.sid]=monitor.sheet(*[{**self.site,**v} for v in variants])
        self.assertEqual(self.t.run_pass()['windowWarnings'],0)
        self.assertFalse(self.t.messages)

    def test_one_grouped_notice_for_existing_backlog(self):
        self.t.sheets[self.sid]=monitor.sheet(*[dict(self.site) for _ in range(27)])
        for _ in range(3):
            self.assertEqual(self.t.run_pass()['missingWindowDates'],27)
        msg,=self.t.messages
        self.assertIn('27 active CRQs',msg.get_content())

    def test_use_last_calendar_day_only_for_this_crq_and_this_appointment(self):
        site={**self.site,'Portal Planned Date':'2027-01-04'}
        for marker in (self.marker.replace('111111','111112'),self.marker.replace('01-04','01-03'),
                       self.marker.replace('01-05','01-03'),self.marker.replace('01-05','01-04'),
                       self.marker.replace('01-05','01-07'),self.marker.replace('01-05','01-40'),
                       self.marker.replace('17:00','28:00'),self.marker.replace('17:00','08:00'),
                       'Other note\n'+self.marker,self.marker+' unverified'):
            with self.subTest(marker=marker):
                issues={}
                watch._readiness(dict(site,Notes=marker),'florence:1','Example',self.t.now,issues)
                self.assertEqual(len(issues),1)
        self.t.sheets[self.sid]=monitor.sheet(dict(site,Notes=self.marker+'\nAnother note'))
        self.assertEqual(self.t.run_pass()['windowWarnings'],0)
        self.t.now+=timedelta(days=1)
        self.t.quiet['Last Checked']=self.t.age(1)
        self.assertEqual(self.t.run_pass()['windowWarnings'],1)
        self.assertIn('2027-01-05',self.t.messages[0].get_content())

    def test_prior_setup_or_flush_failure_is_not_silent(self):
        t=self.t
        for method in ('_setup','_flush'):
            t.sheets[1]=monitor.sheet(t.quiet)
            stats={}
            with patch.object(watch,method,side_effect=RuntimeError('private provider payload')),patch('builtins.print'):
                watch.reconcile(t.store,t.db,'token',1,stats,at=t.now)
            self.assertTrue(stats['watchErrors'])
            t.quiet['Detail']='Inbox checked. '+json.dumps(stats)
            for _ in range(3):
                self.assertEqual(t.run_pass()['watchResumed'],1)
            self.assertEqual(len(t.messages),1)
        msg,=t.messages
        self.assertEqual(str(msg['To']),alerts.RECIPIENT)
        self.assertIn('earlier intake verification',msg.get_content())
        self.assertNotIn('private provider',msg.get_content())
        self.assertEqual(t.run_pass()['officeDeliveryIssues'],0)
        t.conn.execute("UPDATE intake_alert_attempts SET started=started-300")
        self.assertEqual(t.run_pass()['officeDeliveryIssues'],1)

    def test_existing_board_warning_does_not_get_a_recovery_duplicate(self):
        self.t.quiet['Detail']='Inbox checked. '+json.dumps({'watchErrors':1,'watchErrorStep':'job sheets: Florence'})
        self.assertEqual(self.t.run_pass()['watchResumed'],1)
        self.assertFalse(self.t.messages)
