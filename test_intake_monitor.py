"""Synthetic mail and board boundaries. No external requests."""
import base64
import hashlib
import json
import sqlite3
import time
import unittest
from email import policy, message_from_bytes
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import intake_alerts as alerts
from intake_coverage import coverage_alerts
import intake_monitor as watch
import operations_intake as op
import test_delivery_resilience as delivery


def sheet(*rows):
    names=sorted({k for row in rows for k in row})
    return {'columns':[{'title':k,'id':i} for i,k in enumerate(names)],
            'rows':[{'id':n,'cells':[{'columnId':names.index(k),'value':v} for k,v in row.items()]}
                    for n,row in enumerate(rows,1)]}


class Monitor(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.db=lambda:self.conn
        self.now=datetime.now(timezone.utc)
        self.age=lambda n:(self.now-timedelta(minutes=n)).isoformat()
        self.pages=[]
        self.messages=[]
        self.transport=self.enterContext(patch.object(watch.graph,'_request',side_effect=self.request))
        self.pages_mock=self.enterContext(patch.object(watch.graph,'message_pages',side_effect=lambda *args:self.pages))
        self.enterContext(patch.object(watch.graph,'mailbox',return_value='system@example.invalid'))
        self.gaps=self.enterContext(patch.object(watch.coverage,'coverage_alerts',return_value=[]))
        self.store=Mock()
        self.store.get_sheet.side_effect=lambda sid,force=True:self.sheets.get(sid,sheet())
        self.sheets={}
        self.quiet={'Message Key':'SYSTEM','Last Checked':self.age(1),
                    'Detail':'Inbox checked. '+json.dumps({'watchSince':self.age(60)})}
        self.key=hashlib.sha256(b'<source>').hexdigest()
        self.message={'id':'id','internetMessageId':'<source>','receivedDateTime':self.age(8),
                      'subject':'Service request','from':{'emailAddress':{'address':'test@graycliffent.com'}}}
        self.entry={'Message Key':self.key,'Received At':self.age(8),'State':'Imported','Job Key':'florence:1'}
        self.job={'Task Name':'Synthetic site','Portal Intake Key':self.key,'Portal Job Type':'Standard'}
        watch._setup(self.db)

    def request(self,method,url,**kw):
        if method=='GET':
            return {'value':[]}
        self.assertEqual((method,url.rsplit('/',1)[1]),('POST','sendMail'))
        self.messages.append(message_from_bytes(base64.b64decode(kw['body']),policy=policy.default))

    def run_pass(self,*rows,**stats):
        self.sheets[1]=sheet(self.quiet,*rows)
        watch.reconcile(self.store,self.db,'token',1,stats,at=self.now)
        self.assertFalse(stats.get('watchErrors'),stats)
        return stats

    def test_unavailable_board_named_once_and_rearmed_only_after_restoration(self):
        self.sheets[1]=sheet(self.quiet)
        missing={op.AREA['Florence']}
        def reader(sid,force=True):
            if sid in missing:
                raise RuntimeError('Private provider diagnostic')
            return self.sheets.get(sid,sheet())
        self.store.get_sheet.side_effect=reader
        for count in (1,1,1):
            stats={}
            watch.reconcile(self.store,self.db,'token',1,stats,at=self.now)
            self.assertEqual(stats['unavailableBoards'],['Florence'])
            self.assertEqual(stats['watchErrorStep'],'job sheets: Florence')
            self.assertNotIn('watchChecked',stats)
            self.assertEqual(len(self.messages),count)
            self.assertIn('Florence',self.messages[0].get_content())
            self.assertIn('Deleted Items',self.messages[0].get_content())
            self.assertNotIn('Private provider',str(self.messages[0]))
            self.assertEqual(str(self.messages[0]['To']),alerts.RECIPIENT)
            self.assertFalse(self.messages[0]['Cc'] or self.messages[0]['Bcc'])
        missing.clear()
        self.assertIn('watchChecked',self.run_pass())
        missing.add(op.AREA['Florence'])
        watch.reconcile(self.store,self.db,'token',1,{},at=self.now)
        self.assertEqual(len(self.messages),2)

    def test_bad_board_cannot_clear_other_warnings_or_be_counted_as_empty(self):
        self.sheets[1]=sheet(self.quiet)
        watch._conditions(self.db,'assignment',{'dispatch:saved':('A','B','florence:8')})
        for bad in ({},{'columns':[], 'rows':None},dict(sheet(),id=43)):
            self.sheets[op.AREA['Columbia']]=bad
            stats={}
            watch.reconcile(self.store,self.db,'token',1,stats,at=self.now)
            self.assertEqual(stats['unavailableBoards'],['Columbia'])
            self.assertEqual(self.conn.execute("SELECT active FROM intake_conditions WHERE name='assignment/dispatch:saved'").fetchone()[0],1)
        self.assertEqual(len(self.messages),1)

    def test_readiness_private_once_per_change_and_recurs_after_clear(self):
        sid=op.AREA['Florence']
        self.sheets[sid]=sheet(dict(self.job,**{'Portal Field Document Review':'Office note\n[Field files] Private file description'}))
        for _ in range(4):
            self.assertEqual(self.run_pass()['fieldWarnings'],1)
        self.assertEqual(len(self.messages),1)
        self.assertNotIn('Private file description',self.messages[0].get_content())
        self.assertEqual(str(self.messages[0]['To']),alerts.RECIPIENT)
        self.assertFalse(self.messages[0]['Cc'] or self.messages[0]['Bcc'])
        self.sheets[sid]=sheet(dict(self.job,**{'Portal Field Document Review':'Office note'}))
        self.assertEqual(self.run_pass()['fieldWarnings'],0)
        self.sheets[sid]=sheet(dict(self.job,**{'Portal Field Document Review':'[Field files] Private file description'}))
        self.run_pass()
        self.assertEqual(len(self.messages),2)
        self.store._request.assert_not_called()

    def test_crq_expiry_eastern_with_overnight_and_inactive_rows(self):
        sid=op.AREA['Florence']
        site={'Portal Planned Date':'2026-01-31','Portal Work Shift':'Night','Portal Job Type':'CRQ',
              'Status':'On hold','Portal Hold Reason':'Waiting','Task Name':'Test site'}
        self.sheets[sid]=sheet(site,dict(site,Status='Canceled'),dict(site,Done=True),
            dict(site,**{'Task Name':''}),dict(site,**{'Portal Job Type':'Project'}))
        self.now=datetime(2026,2,1,12,59,tzinfo=timezone.utc)
        self.quiet['Last Checked']=self.age(1)
        self.assertEqual(self.run_pass()['windowWarnings'],0)
        self.now+=timedelta(minutes=1)
        self.assertEqual(self.run_pass()['windowWarnings'],1)
        self.run_pass()
        self.assertEqual(len(self.messages),1)
        self.assertIn('replacement window',self.messages[0].get_content())
        self.store._request.assert_not_called()

    def test_all_folders_and_dedup(self):
        self.pages=[[self.message,dict(self.message,isDraft=True)],[dict(self.message,id='moved'),
                     dict(self.message,id='other',internetMessageId='other',**{'from':{'emailAddress':{'address':'a@graycliffent.com.invalid'}}})]]
        for _ in range(20):
            stats=self.run_pass()
            self.assertEqual((stats['missingIntake'],stats['inboundChecked']),(1,1))
        self.assertEqual(len(self.messages),1)
        self.assertNotIn('mailFolders',self.pages_mock.call_args.args[1])
        msg=self.messages[0]
        self.assertEqual(str(msg['To']),alerts.RECIPIENT)
        self.assertFalse(msg['Cc'] or msg['Bcc'])
        self.assertIn('no intake record',msg.get_content())

    def test_five_minute_sweep_and_no_reopening_old_removals(self):
        self.run_pass(dict(self.entry,**{'Received At':self.age(1)}))
        self.run_pass(dict(self.entry,**{'Received At':self.age(100)}))
        self.assertFalse(self.messages)
        self.run_pass(self.entry)
        self.assertIn('no matching active row',self.messages[0].get_content())
        self.store._request.assert_not_called()

    def test_imported_blank_title_one_private_alert_until_repaired(self):
        board=op.AREA['Florence']
        old=dict(self.entry,Subject='Private assignment',**{'Received At':self.age(43200)})
        followup=dict(old,**{'Message Key':'b'*64})
        self.sheets[board]=sheet({'Task Name':' \t '},{})
        for _ in range(4):
            self.assertEqual(self.run_pass(old,followup)['blankJobTitles'],1)
        self.assertEqual(len(self.messages),1)
        alert=self.messages[0]
        self.assertEqual(str(alert['To']),alerts.RECIPIENT)
        self.assertFalse(alert['Cc'] or alert['Bcc'])
        self.assertIn('blank Task Name',alert.get_content())
        self.assertIn('job=florence%3A1',alert.get_content())
        self.assertNotIn('Private assignment',alert.get_content())
        self.sheets[board]=sheet(self.job)
        self.assertEqual(self.run_pass(old)['blankJobTitles'],0)
        self.sheets[board]=sheet({})
        self.assertEqual(self.run_pass(old)['blankJobTitles'],1)
        self.assertEqual(len(self.messages),2)
        self.store._request.assert_not_called()

    def test_blank_title_skips_archived_dismissed_and_unlinked_rows(self):
        self.sheets[op.AREA['Florence']]=sheet({}, {'Archived':True},{'Status':'Canceled'},
            {'Status':'Completed'},{'Portal Billing Status':'Submitted'},{},{})
        self.sheets[op.SEARCH_SHEETS['History']]=sheet({'Portal Original Job Key':'florence:1'})
        entries=[{'Message Key':hashlib.sha256(str(i).encode()).hexdigest(),'Job Key':'florence:'+str(i),
                  'Received At':self.age(43200),'State':'Dismissed' if i==6 else 'Imported'} for i in range(1,7)]
        self.assertEqual(self.run_pass(*entries)['blankJobTitles'],0)
        self.assertFalse(self.messages)

    def test_split_parent_needs_exact_child_and_late_import_is_checked(self):
        parent=dict(self.entry,**{'Job Key':'','Detail':'Separate work orders imported: florence:1, columbia:2'})
        self.run_pass(parent)
        self.assertIn('child receipt',self.messages[-1].get_content())
        self.run_pass(dict(self.entry,**{'Received At':self.age(360),'Last Checked':self.age(8)}))
        self.assertIn('no matching active row',self.messages[-1].get_content())

    def test_archive_move_and_automatic_reply(self):
        self.sheets[op.SEARCH_SHEETS['History']]=sheet(self.job)
        self.run_pass(self.entry)
        self.run_pass(dict(self.entry,State='Needs review',Subject='Automatic reply: away'))
        self.assertFalse(self.messages)

    def test_abandoned_review_and_stale_failure(self):
        self.conn.execute('CREATE TABLE portal_intake_review(message_key TEXT, started REAL, job_key TEXT)')
        for key,job,age in [('old','PENDING:florence:1',1000),('new','',60),('done','DISMISSED',900)]:
            self.conn.execute('INSERT INTO portal_intake_review VALUES (?,?,?)',(key,time.time()-age,job))
        stats=self.run_pass(dict(self.entry,State='Import failed',**{'Received At':self.age(3000)}))
        self.assertEqual(stats['staleClaims'],1)
        self.assertEqual(len(self.messages),2)

    def test_imported_document_warning_needs_delivery(self):
        self.run_pass(dict(self.entry,Detail='Check files. Office alert: Rejected.',**{'Job Key':'history:8'}))
        self.assertIn('Check files',self.messages[0].get_content())

    def test_original_missing_and_receipt_missing(self):
        self.sheets[op.AREA['Florence']]=sheet(self.job)
        self.store.list_row_attachments.return_value=[]
        self.run_pass(self.entry)
        self.assertIn('Original email is missing',self.messages[-1].get_content())
        self.store.list_row_attachments.return_value=[{'name':next(iter(op.review_source_names(self.key)))}]
        self.run_pass(self.entry)
        self.assertEqual(len(self.messages),2)
        self.assertIn('No acknowledgment',self.messages[-1].get_content())
        self.assertIn('job=florence%3A1',self.messages[-1].get_content())

    def test_real_receipt_blocks_warning_and_followups_do_not_need_new_receipts(self):
        self.sheets[op.AREA['Florence']]=sheet(self.job)
        self.store.list_row_attachments.return_value=[{'name':next(iter(op.review_source_names(self.key)))}]
        watch.receipts.reserve(self.db,'florence:1',self.key)
        self.run_pass(self.entry)
        self.assertFalse(self.messages)
        self.sheets[op.AREA['Florence']]=sheet({**self.job,'Portal Intake Key':'another'})
        self.conn.execute('DELETE FROM intake_inspections')
        self.conn.execute('DELETE FROM intake_receipts')
        self.run_pass(self.entry)
        self.assertFalse(self.messages)

    def test_empty_roster_resolves_old_warning_and_real_outage_alerts_once(self):
        from test_coverage_safety import roster
        empty=roster()
        self.gaps.side_effect=lambda store,**kwargs:coverage_alerts(empty,**kwargs)
        watch._conditions(self.db,'rotation',{'old-gap':('Rotation','No shift','')})
        self.assertEqual(self.run_pass()['rotationWarnings'],0)
        self.assertFalse(self.messages)
        self.assertEqual(self.conn.execute("SELECT active FROM intake_conditions WHERE name='rotation/old-gap'").fetchone()[0],0)
        self.sheets[op.AREA['Florence']]=sheet({'Task Name':'Test outage','Portal Job Type':'Outage'})
        for _ in range(3):
            stats=self.run_pass()
            self.assertEqual(stats['rotationWarnings'],0)
            self.assertEqual(stats['unassignedOutages'],1)
        self.assertEqual(len(self.messages),1)
        self.assertIn('Outage assignment is missing',self.messages[0].get_content())
        self.assertEqual(str(self.messages[0]['To']),alerts.RECIPIENT)
        self.assertFalse(self.messages[0]['Cc'] or self.messages[0]['Bcc'])

    def test_gaps_pending_unassigned_and_closed(self):
        self.gaps.return_value=[('coverage','Verify rotation.')]
        self.sheets[op.AREA['Florence']]=sheet({'Status':'On hold'},{'Status':'On hold','Portal Hold Reason':'Awaiting release'},
             {'Portal Job Type':'Outage'},{'Portal Job Type':'Outage','Status':'Completed'})
        for _ in range(4):
            stats=self.run_pass()
            self.assertEqual([stats[k] for k in ('rotationWarnings','unassignedOutages','undocumentedHolds')],[1,1,1])
        self.assertEqual(len(self.messages),3)

    def test_interrupted_before_token_then_healthy(self):
        watch.interrupted(self.db,None,{})
        watch.interrupted(self.db,None,{})
        self.assertFalse(self.messages)
        self.run_pass()
        self.assertEqual(len(self.messages),1)
        self.assertIn('stopped before completion',self.messages[0].get_content())

    def test_stuck_received_and_failed_claims(self):
        for state in ('Received','Import failed','Needs review'):
            stats=self.run_pass(dict(self.entry,State=state,**{'Job Key':''}))
            self.assertEqual(stats['unresolvedIntake'],1)
        self.assertEqual(len(self.messages),1)
        self.assertIn('review='+self.key,self.messages[0].get_content())

    def test_ambiguous_transport_never_reposts(self):
        def fail(method,*a,**kw):
            if method=='POST':
                raise TimeoutError
            return {'value':[]}
        self.transport.side_effect=fail
        for _ in range(15):
            self.conn.execute('UPDATE intake_warnings SET checked=0')
            self.run_pass(dict(self.entry,State='Received'))
        self.assertEqual(sum(c.args[0]=='POST' for c in self.transport.call_args_list),1)
        self.assertEqual(alerts.status(self.db,self.key),'Delivery could not be confirmed')

    def test_explicit_rejection_retries_after_backoff(self):
        def busy(method,*a,**kw):
            if method=='POST':
                raise HTTPError('',429,'Busy',None,None)
            return {'value':[]}
        self.transport.side_effect=busy
        self.run_pass(dict(self.entry,State='Received'))
        self.assertEqual(alerts.status(self.db,self.key),'Rejected')
        self.transport.side_effect=self.request
        self.run_pass(dict(self.entry,State='Received'))
        self.assertFalse(self.messages)
        self.conn.execute('UPDATE intake_warnings SET checked=0')
        self.run_pass(dict(self.entry,State='Received'))
        self.assertEqual(len(self.messages),1)

    def test_fresh_database_checks_existing_sent_copy(self):
        self.transport.side_effect=None
        found={'internetMessageId':alerts.alert_id(self.key),'toRecipients':[{'emailAddress':{'address':alerts.RECIPIENT}}]}
        self.transport.return_value={'value':[found]}
        self.run_pass(dict(self.entry,State='Received'))
        self.assertEqual(alerts.status(self.db,self.key),'Verified in Sent Items')
        self.assertTrue(all(c.args[0]=='GET' for c in self.transport.call_args_list))
        found['ccRecipients']=[{'emailAddress':{'address':'another@example.invalid'}}]
        with self.assertRaises(ValueError):
            alerts.already_sent('token',self.key)

    def test_system_gap_and_deferred_ledger(self):
        self.quiet['Last Checked']=self.age(28)
        for _ in range(3):
            self.run_pass(ledgerWriteDeferred=1)
        self.assertEqual(len(self.messages),2)
        self.assertTrue(any('gap' in m.get_content() for m in self.messages))

    def test_recent_receipt_unconfirmed_one_notice(self):
        issue={'job_key':'florence:3','message_key':self.key,'state':'UNCERTAIN','detail':'Check Sent Items.'}
        with patch.object(watch.receipts,'reconcile_recent',return_value=[issue]):
            self.assertEqual(self.run_pass()['receiptWarnings'],1)
            self.run_pass()
        self.assertEqual(len(self.messages),1)
        self.assertIn('UNCERTAIN',self.messages[0].get_content())

    def test_funding_hold_without_readable_project_block_flags_only_the_office(self):
        from test_tracking import HoldLifecycle
        fixture=HoldLifecycle()
        fixture.setUp()
        with patch.object(watch.receipts,'reserve') as reserve:
            fixture.save()
            row=op.vals(fixture.sheet,fixture.sheet['rows'][0])
            self.assertEqual(row['Status'],'On hold')
            self.assertFalse(row.get('Portal Project ID') or row.get('Assigned Technician'))
            self.assertIn('map',row['Portal Hold Waiting'])
            self.assertIn('provisional',fixture.item['_office_action'])
            fixture.save()
            self.assertFalse(fixture.item.get('_office_action'))
            self.assertEqual(len(fixture.sheet['rows']),1)
            reserve.assert_not_called()

    def test_busy_writer_retries_locally_without_repeating_alert_or_mailbox_read(self):
        busy=sqlite3.OperationalError('write contention')
        busy.sqlite_errorcode=sqlite3.SQLITE_BUSY
        self.gaps.return_value=[('test','Test coverage')]
        with patch.object(watch,'_setup',side_effect=[busy,None]),patch.object(watch.time,'sleep'):
            stats=self.run_pass()
        self.assertEqual(stats['watchDBRetry'],1)
        self.assertEqual(len(self.messages),1)
        self.pages_mock.assert_called_once()

    def test_unavailable_check_is_visible_without_provider_payload(self):
        result={}
        with patch.object(watch,'_setup',side_effect=RuntimeError('provider payload')),patch('builtins.print') as log:
            watch.reconcile(self.store,self.db,'test',1,result)
        self.assertEqual(result,{'watchErrors':1,'watchErrorStep':'initialization'})
        self.assertNotIn('provider payload',str(log.call_args))
        self.assertFalse(self.messages)

    def test_reporting_lock_retries_only_the_snapshot(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        busy=sqlite3.OperationalError('busy writer')
        busy.sqlite_errorcode=sqlite3.SQLITE_BUSY
        with patch('financial_workflow.monitor',side_effect=[busy,None]) as health, \
             patch('time.sleep'),patch.object(watch,'interrupted') as incident, \
             patch.object(watch,'reconcile') as scan:
            result=op.run(case.store,case.db,monitor_intake=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['healthDBRetry'],1)
        self.assertNotIn('financialMonitorDeferred',result)
        self.assertEqual(health.call_count,2)
        self.assertEqual(result['created'],1)
        case.list_recent_messages.assert_called_once()
        scan.assert_called_once()
        incident.assert_not_called()

    def test_failed_reports_do_not_skip_direct_mail_or_create_false_alerts(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        with patch('financial_workflow.monitor',side_effect=RuntimeError('sensitive details')), \
             patch('billing_recaps.sync_sheet',side_effect=TimeoutError('sensitive details')), \
             patch('intake_direct.check_direct') as direct,patch.object(watch,'interrupted') as incident, \
             patch.object(watch,'reconcile') as scan,patch('builtins.print') as log:
            result=op.run(case.store,case.db,monitor_intake=True)
        self.assertTrue(result['ok'])
        self.assertEqual(result['financialMonitorDeferred'],1)
        self.assertEqual(result['recapSyncDeferred'],1)
        self.assertNotIn('sensitive details',str(log.call_args_list))
        self.assertEqual(result['created'],1)
        case.list_recent_messages.assert_called_once()
        direct.assert_called_once()
        scan.assert_called_once()
        incident.assert_not_called()

    def test_real_mail_failure_still_alerts_if_reporting_fails(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.list_recent_messages.side_effect=TimeoutError('mailbox error')
        with patch('financial_workflow.monitor',side_effect=RuntimeError('other error')), \
             patch.object(watch,'interrupted') as incident,patch('builtins.print'):
            with self.assertRaisesRegex(TimeoutError,'mailbox error'):
                op.run(case.store,case.db,monitor_intake=True)
        incident.assert_called_once()
        self.assertEqual(len(case.store.rows),0)

    def test_loop_continues_after_early_failure_and_bad_objects(self):
        case=delivery.Delivery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.list_recent_messages.return_value=[case.source,dict(case.source,internetMessageId='broken'),None,{}]
        with patch.object(op,'terminal_receipt',side_effect=[RuntimeError('early failure'),None]), \
             patch.object(watch,'reconcile') as monitor:
            result=op.run(case.store,case.db,monitor_intake=True)
        self.assertEqual(result['created'],1)
        self.assertEqual(result['failed'],3)
        self.assertEqual(result['intakeCheckErrors'],1)
        monitor.assert_called_once()


if __name__=='__main__':
    unittest.main()
