"""Mailbox and dispatch invariants with simulated providers only."""
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

import intake_alerts as alerts
import intake_monitor as monitor
import intake_receipt as receipts
import operations_intake as op
import test_intake_monitor as harness


class Accuracy(unittest.TestCase):
    def setUp(self):
        case=self.case=harness.Monitor()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.area=op.AREA['Florence']
        self.history=op.SEARCH_SHEETS['History']
        self.job='florence:1'
        self.site=case.job
        self.entry=case.entry
        self.src=case.key
        self.case.store.list_row_attachments.return_value=[
            {'name':next(iter(op.review_source_names(self.src))),'size':1024}]
        receipts.initialize(case.db)
        self.route={'to':['one@example.invalid','two@example.invalid'],'cc':['cc@example.invalid'],
                    'messageId':'<original@example.invalid>','subject':'Example request'}
        self.draft=receipts.draft(self.job,'Test Site',self.route)

    def save(self,state='ACCEPTED'):
        if self.case.conn.execute("SELECT 1 FROM sqlite_master WHERE name='intake_receipt_checks'").fetchone():
            self.case.conn.execute('DELETE FROM intake_receipt_checks')
        self.case.conn.execute('INSERT OR REPLACE INTO intake_receipts VALUES (?,?,?,?,?,?)',
             (self.job,self.src,state,self.case.age(30),json.dumps(self.draft),'Synthetic'))
        self.case.conn.commit()

    def hit(self):
        def envelope(names):
            return [{'emailAddress':{'address':name.upper()}} for name in reversed(names)]
        return {'internetMessageId':receipts.receipt_id(self.job),'subject':self.draft['subject'],
                'isDraft':False,'toRecipients':envelope(self.route['to']),'ccRecipients':envelope(self.route['cc']),
                'bccRecipients':[],'internetMessageHeaders':[{'name':'in-reply-to','value':self.route['messageId']}]}

    def test_routing_and_parent_checks(self):
        with patch.object(receipts.graph,'_request') as lookup:
            for overrides in [{'toRecipients':[]},{'ccRecipients':[]},{'subject':'Different thread'},
                              {'bccRecipients':[{'emailAddress':{'address':'other@example.invalid'}}]},
                              {'internetMessageHeaders':[{'name':'In-Reply-To','value':'<other@example.invalid>'}]},
                              {'internetMessageHeaders':[]},
                              {'toRecipients':self.hit()['toRecipients']*2}]:
                with self.subTest(fields=tuple(overrides)):
                    self.save()
                    lookup.return_value={'value':[dict(self.hit(),**overrides)]}
                    warnings=receipts.reconcile_recent(self.case.db,'offline')
                    self.assertEqual([w['state'] for w in warnings],['CHECK_SENT'])
                    self.assertFalse(receipts.office_status(None,self.case.db,self.job)['canRetry'])
            self.save()
            lookup.return_value={'value':[self.hit()]}
            self.assertFalse(receipts.reconcile_recent(self.case.db,'offline'))
            self.assertEqual(receipts.office_status(None,self.case.db,self.job)['state'],'VERIFIED_SENT')
            self.assertTrue(all(c.args[0]=='GET' for c in lookup.call_args_list))

    def test_split_packet_requires_its_own_thread(self):
        self.draft.update(subject='Job received - Test Site',parent='',references=[])
        self.save()
        with patch.object(receipts.graph,'_request') as lookup:
            lookup.return_value={'value':[self.hit()]}
            self.assertEqual(receipts.reconcile_recent(self.case.db,'offline')[0]['state'],'CHECK_SENT')
            self.save()
            hit=self.hit()
            hit['internetMessageHeaders']=[{'name':'Message-ID','value':hit['internetMessageId']}]
            lookup.return_value={'value':[hit]}
            self.assertEqual(receipts.reconcile_recent(self.case.db,'offline'),[])

    def test_ndr_links_only_an_exact_receipt_no_payload_disclosure_or_resend(self):
        t=self.case
        self.save('VERIFIED_SENT')
        notice=dict(t.message,subject='Undeliverable: Private metadata',
                    **{'from':{'emailAddress':{'address':'postmaster@example.invalid'}}})
        t.pages=[[notice,dict(notice,id='moved')]]
        detail={'internetMessageHeaders':[{'name':'References','value':receipts.receipt_id(self.job)}],
                'body':{'content':'Private payload'}}
        with patch.object(monitor.graph,'get_message_details',return_value=detail) as read:
            for _ in range(4):
                stats=t.run_pass()
                self.assertNotIn('missingIntake',stats)
            read.assert_called_once()
        self.assertEqual(len(t.messages),1)
        alert=t.messages[0]
        self.assertEqual(str(alert['To']),alerts.RECIPIENT)
        self.assertFalse(alert['Cc'] or alert['Bcc'])
        self.assertIn('job=florence%3A1',alert.get_content())
        self.assertNotIn('Private',alert.get_content())
        self.assertEqual(sum(c.args[0]=='POST' for c in t.transport.call_args_list),1)

    def test_repeated_bounces_of_office_alerts_never_form_a_notification_loop(self):
        t=self.case
        notice={'from':{'emailAddress':{'address':'postmaster@example.invalid'}},
                'subject':'Undeliverable: Graycliff assignment needs office action'}
        for count in range(1,6):
            t.pages=[[dict(t.message,**notice,internetMessageId='<%d@bounce.invalid>'%n) for n in range(count)]]
            self.assertEqual(t.run_pass()['officeAlertBounces'],count)
        self.assertEqual(len(t.messages),1)
        self.assertEqual(str(t.messages[0]['To']),alerts.RECIPIENT)

    def test_forwarded_reports_and_non_system_note_are_not_ndrs(self):
        source={'emailAddress':{'address':'mailer-daemon@example.invalid'}}
        system={'from':source,'subject':'Delivery Status Notification (Failure)'}
        self.assertTrue(monitor.is_delivery_notice(system))
        self.assertFalse(monitor.is_delivery_notice(dict(system,subject='FW: Undeliverable: work')))
        self.assertFalse(monitor.is_delivery_notice(dict(system,isDraft=True)))
        self.assertFalse(monitor.is_delivery_notice(dict(self.case.message,subject='Undeliverable: work')))

    def test_malformed_envelope_cannot_hide_other_mail_or_outages(self):
        t=self.case
        t.pages=[[None,{},dict(t.message,**{'from':{'emailAddress':[]}})],[t.message]]
        t.sheets[self.area]=harness.sheet({'Status':'Available','Portal Job Type':'Outage'})
        stats=t.run_pass()
        self.assertEqual([stats[k] for k in ('unreadableHeaders','missingIntake','unassignedOutages')],[3,1,1])
        self.assertEqual(len(t.messages),3)

    def test_duplicates_active_and_archive_only_one_notice_per_source(self):
        t=self.case
        for copies in (2,1,0):
            t.sheets[self.area]=harness.sheet(*([self.site]*copies))
            t.sheets[self.history]=harness.sheet(*([self.site]*(2-copies)))
            self.assertEqual(t.run_pass(self.entry)['duplicateSources'],1)
        self.assertEqual(len(t.messages),1)
        self.assertIn('multiple jobs',t.messages[0].get_content())

    def test_old_archive_only_counted(self):
        t=self.case
        t.sheets[self.history]=harness.sheet(self.site,self.site)
        self.assertEqual(t.run_pass()['priorArchiveDuplicates'],1)
        self.assertFalse(t.messages)

    def test_archive_reference_must_exist(self):
        t=self.case
        t.run_pass(dict(self.entry,**{'Job Key':'history:999'}))
        self.assertIn('no matching active row',t.messages[0].get_content())

    def test_conflicting_ledger_and_wrong_source_are_detected(self):
        t=self.case
        t.sheets[self.area]=harness.sheet({'Portal Intake Key':'other'},self.site)
        stats=t.run_pass(dict(self.entry,State='Import failed'),self.entry)
        self.assertEqual(stats['duplicateLedger'],1)
        self.assertEqual(stats['linkWarnings'],1)
        self.assertEqual(len(t.messages),2)

    def test_released_hold_followed_even_when_email_aged_out(self):
        t=self.case
        t.sheets[self.area]=harness.sheet(dict(self.site,Status='On hold',**{'Portal Hold Reason':'Awaiting approval'}))
        t.run_pass(self.entry)
        t.now+=timedelta(days=2)
        t.quiet['Last Checked']=t.age(1)
        t.sheets[self.area]=harness.sheet(dict(self.site,Status='Available'))
        t.run_pass(self.entry)
        self.assertFalse(t.messages)
        t.now+=timedelta(minutes=6)
        self.assertEqual(t.run_pass(self.entry)['releasedWarnings'],1)
        self.assertIn('released without a verified',t.messages[0].get_content())
        self.assertEqual(t.conn.execute('SELECT COUNT(*) FROM intake_receipts').fetchone()[0],0)

    def test_previously_released_marker_does_not_mask_missing_receipt(self):
        t=self.case
        t.sheets[self.area]=harness.sheet(self.site)
        stats=t.run_pass(dict(self.entry,Detail='Office tracking only. No acceptance or dispatch.'))
        self.assertEqual(stats['missingReceiptRecords'],1)

    def test_assignment_rearms_only_after_it_is_resolved(self):
        t=self.case
        outage={**self.site,'Portal Job Type':'Outage','Status':'Available'}
        t.sheets[self.area]=harness.sheet(outage)
        for _ in range(3):
            t.run_pass()
        self.assertEqual(len(t.messages),1)
        t.conn.execute("UPDATE intake_office_alerts SET state='Verified in Sent Items'")
        t.sheets[self.area]=harness.sheet(dict(outage,Status='Complete'))
        t.run_pass()
        t.sheets[self.area]=harness.sheet(outage)
        t.run_pass()
        self.assertEqual(len(t.messages),2)
        self.assertNotEqual(t.messages[0]['Message-ID'],t.messages[1]['Message-ID'])

    def test_missing_dispatch_then_matching_proof_then_wrong_directory(self):
        t=self.case
        outage={**self.site,'Portal Job Type':'Outage','Status':'Assigned','Portal Assigned At':t.age(12),
                'Portal Claimed By':'a@example.invalid','Assigned Technician':'Example One'}
        t.sheets[self.area]=harness.sheet(outage)
        self.assertEqual(t.run_pass()['assignmentWarnings'],1)
        result={'state':'ACCEPTED','jobKey':self.job,'technician':'Example One'}
        for wrong in ({'technician':'Other'},{'jobKey':'florence:22'},{'state':'NEEDS_ATTENTION'}):
            self.assertTrue(monitor.record_dispatch(t.db,self.job,self.src,outage,dict(result,**wrong)))
        self.assertFalse(monitor.record_dispatch(t.db,self.job,self.src,outage,result))
        self.assertEqual(t.run_pass()['assignmentWarnings'],0)
        t.sheets[7015354675974020]=harness.sheet({'Active':True,'Technician Email':'a@example.invalid',
                                                'Technician Name':'Example Two'})
        self.assertEqual(t.run_pass()['assignmentWarnings'],1)
        self.assertEqual(len(t.messages),2)
        self.assertIn('active technician',t.messages[-1].get_content())

    def test_accepted_receipt_does_not_apply_to_reassignment(self):
        t=self.case
        outage={**self.site,'Portal Job Type':'Outage','Status':'Assigned','Portal Assigned At':t.age(15),
                'Portal Claimed By':'a@example.invalid','Assigned Technician':'Example One'}
        result={'state':'ACCEPTED','jobKey':self.job,'technician':'Example One'}
        self.assertFalse(monitor.record_dispatch(t.db,self.job,self.src,outage,result))
        t.sheets[self.area]=harness.sheet({**outage,'Portal Assigned At':t.age(10)})
        self.assertEqual(t.run_pass()['assignmentWarnings'],1)


if __name__=='__main__':
    unittest.main()
