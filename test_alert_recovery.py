"""Exercise the real outbox with in-memory boards, mocked Outlook and SQLite."""
import json
import sqlite3
import unittest
from urllib.error import HTTPError

import intake_alerts as alerts
import intake_monitor as watch
import operations_intake as op
import test_intake_monitor as monitor


class Recovery(unittest.TestCase):
    def setUp(self):
        self.t=monitor.Monitor()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.sid=op.AREA['Florence']
        self.db=self.t.db
        self.job={'Task Name':'Private synthetic site','Portal Job Type':'Outage'}

    def due(self):
        with self.db() as c:
            c.execute('UPDATE intake_warnings SET checked=checked-300')
            c.execute('UPDATE intake_alert_attempts SET started=started-300')

    @staticmethod
    def reject(method,*args,**kwargs):
        if method=='POST':
            raise HTTPError('',429,'busy',None,None)
        return {'value':[]}

    def sent(self,key):
        self.t.transport.side_effect=None
        self.t.transport.return_value={'value':[{'internetMessageId':alerts.alert_id(key),
            'toRecipients':[{'emailAddress':{'address':alerts.RECIPIENT}}]}]}

    def test_read_only_without_setup(self):
        with sqlite3.connect(':memory:') as c:
            c.execute('PRAGMA query_only=1')
            self.assertEqual(watch.office_delivery_issues(lambda:c),[])
            self.assertEqual(c.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()[0],0)
        c.close()

    def test_stopped_before_post_is_visible_without_duplicate_and_clears_on_late_evidence(self):
        self.t.transport.side_effect=SystemExit
        with self.assertRaises(SystemExit):
            alerts.notify(self.db,'token',self.t.key,'Secret title','Private text',job_key='florence:1')
        self.assertEqual(alerts.status(self.db,self.t.key),'Sending')
        self.assertEqual(watch.office_delivery_issues(self.db),[])
        self.t.transport.side_effect=self.t.request
        for _ in range(30):
            self.due()
            self.assertEqual(self.t.run_pass()['officeAlertsPending'],1)
        self.assertFalse(self.t.messages)
        self.assertEqual(alerts.status(self.db,self.t.key),'Delivery could not be confirmed')
        issue,=watch.office_delivery_issues(self.db)
        self.assertEqual((issue['state'],issue['kind'],issue['jobKey']),('unverified','review','florence:1'))
        for hidden in ('Secret','Private',self.t.key,alerts.RECIPIENT):
            self.assertNotIn(hidden,json.dumps(issue))
        self.sent(self.t.key)
        self.due()
        self.assertEqual(self.t.run_pass()['officeAlertsPending'],0)
        self.assertFalse(watch.office_delivery_issues(self.db))

    def test_accepted_with_missing_copy_never_posts_again(self):
        watch.report(self.db,'token',{},'direct:synthetic','Subject','Reason')
        self.assertFalse(watch.office_delivery_issues(self.db))
        for _ in range(6):
            self.due()
            self.t.run_pass()
        self.assertEqual(len(self.t.messages),1)
        self.assertEqual(watch.office_delivery_issues(self.db)[0]['state'],'unverified')

    def test_retry_stops_when_outage_closes_and_recurs_once_if_reopened(self):
        self.t.sheets[self.sid]=monitor.sheet(self.job)
        self.t.transport.side_effect=self.reject
        self.t.run_pass()
        issue,=watch.office_delivery_issues(self.db)
        self.assertEqual((issue['state'],issue['kind']),('rejected','dispatch'))
        self.t.sheets[self.sid]=monitor.sheet(dict(self.job,Status='Complete'))
        self.t.transport.side_effect=self.t.request
        self.due()
        watch._flush(self.db,'token',{})  # Partial check, no live job snapshot.
        self.assertFalse(self.t.messages)
        self.assertEqual(self.t.run_pass()['officeAlertsPending'],0)
        self.assertFalse(self.t.messages)
        self.assertFalse(watch.office_delivery_issues(self.db))
        self.t.sheets[self.sid]=monitor.sheet(self.job)
        self.t.run_pass()
        self.t.run_pass()
        self.assertEqual(len(self.t.messages),1)

    def test_ledger_does_not_resurrect_resolved_unassigned_alert(self):
        row={**self.job,'Status':'Complete','Portal Intake Key':self.t.key}
        self.t.sheets[self.sid]=monitor.sheet(row)
        entry=dict(self.t.entry,Detail='Imported. Office action: Florence outage saved unassigned (no on-call shift).')
        self.t.store.list_row_attachments.return_value=[{'name':next(iter(op.review_source_names(self.t.key)))}]
        watch.receipts.reserve(self.db,'florence:1',self.t.key)
        for _ in range(3):
            self.t.run_pass(entry)
            self.due()
        self.assertFalse(self.t.messages)

    def test_new_assignment_supersedes_rejected_dispatch(self):
        self.t.sheets[self.sid]=monitor.sheet(self.job)
        self.t.transport.side_effect=self.reject
        self.t.run_pass()
        self.t.sheets[self.sid]=monitor.sheet({**self.job,'Status':'Assigned',
            'Portal Claimed By':'tech@example.invalid','Assigned Technician':'Synthetic'})
        self.t.transport.side_effect=self.t.request
        self.due()
        self.assertEqual(self.t.run_pass()['officeAlertsPending'],0)
        self.assertFalse(self.t.messages)

    def test_confirmed_sent_copy_before_retry_and_bounded_rejections(self):
        self.t.transport.side_effect=self.reject
        for _ in range(12):
            self.t.run_pass(dict(self.t.entry,State='Received'))
            self.due()
        self.assertEqual(sum(call.args[0]=='POST' for call in self.t.transport.call_args_list),3)
        self.assertEqual(watch.office_delivery_issues(self.db)[0]['state'],'rejected')
        self.sent(self.t.key)
        self.assertEqual(self.t.run_pass()['officeAlertsPending'],0)
        self.assertFalse(watch.office_delivery_issues(self.db))

    def test_delayed_first_scan_updates_unassigned_to_phone_issue(self):
        self.t.transport.side_effect=self.reject
        watch.report(self.db,'token',{},'action:'+self.t.key,'Outage',
                     'Florence outage saved unassigned.','florence:1')
        row={**self.job,'Status':'Assigned','Portal Intake Key':self.t.key,
             'Portal Claimed By':'tech@example.invalid','Assigned Technician':'Synthetic'}
        watch.record_dispatch(self.db,'florence:1',self.t.key,row,{'state':'CHECK'})
        self.t.sheets[self.sid]=monitor.sheet(row)
        self.due()
        self.t.transport.side_effect=self.t.request
        self.t.run_pass()
        msg,=self.t.messages
        self.assertIn('Phone acceptance',msg.get_content())
        self.assertNotIn('unassigned',msg.get_content())

    def test_rejected_retry_needs_clean_sent_lookup(self):
        self.t.transport.side_effect=self.reject
        self.t.run_pass(dict(self.t.entry,State='Received'))
        self.due()
        self.t.transport.side_effect=TimeoutError
        self.assertEqual(self.t.run_pass(dict(self.t.entry,State='Received'))['alertCheckErrors'],1)
        self.due()
        self.sent(self.t.key)
        self.assertEqual(self.t.run_pass(dict(self.t.entry,State='Received'))['officeAlertsPending'],0)
        self.assertEqual(sum(call.args[0]=='POST' for call in self.t.transport.call_args_list),1)

    def test_bounces_visible_without_exposing_headers_or_sending_more_mail(self):
        self.t.pages=[[dict(self.t.message,**{'from':{'emailAddress':{'address':'postmaster@example.invalid'}},
            'subject':'Undeliverable: Graycliff assignment needs office action private text',
            'internetMessageId':'<bounce%d@example.invalid>'%i}) for i in range(5)]]
        for _ in range(3):
            self.t.run_pass()
        self.assertEqual(len(self.t.messages),1)
        with self.db() as c:
            c.execute('PRAGMA query_only=1')
            issue,=watch.office_delivery_issues(self.db)
            c.execute('PRAGMA query_only=0')
        self.assertEqual((issue['state'],issue['kind'],issue['jobKey']),('returned','delivery',''))
        self.assertNotIn('private text',json.dumps(issue))

    def test_only_safe_job_links_and_bounded_result(self):
        for i in range(30):
            watch.report(self.db,None,{},'direct:'+str(i),'Private subject','Private notes','florence:1?other')
        rows=watch.office_delivery_issues(self.db,limit=3)
        self.assertEqual(len(rows),3)
        self.assertTrue(all(r['jobKey']=='' and r['state']=='pending' for r in rows))
        self.assertNotIn('Private',json.dumps(rows))
