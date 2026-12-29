"""Synthetic withdrawal, work phase and private mailbox boundaries."""
import base64
import hashlib
import json
import os
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import intake_direct as direct
import intake_guards as guards
import operations_intake as op
from test_assignment_evidence import mail
from test_intake_monitor import sheet


PID='7999901'
CRQ='CRQ005009999901'
SITE='42 Synthetic Rd'
AREA='Florence'
WORK=dict(pid=PID,address=SITE,market=AREA,city=AREA,type='Standard',wo='',crq_id='')


class Guards(unittest.TestCase):
    def setUp(self):
        self.rule={'Message Key':'withdrawn:unit','State':'Withdrawn','Detail':json.dumps(WORK)}
        self.message={'_withdrawn':guards.withdrawals([self.rule])}
        self.day={'Portal Project ID':PID,'Portal Job Type':'Standard','Task Name':SITE,'City':AREA}
        self.night={**self.day,'Portal Job Type':'CRQ','Portal CRQ ID':CRQ,
                    'Notes':'Overnight cutover for florence:1\nSynthetic handoff'}
        self.store=Mock()
        self.store.get_sheet.side_effect=lambda sid,force=True: sheet(self.day,self.night) if sid==op.AREA[AREA] else sheet()

    def test_only_valid_withdrawal_rules(self):
        extra=[dict(self.rule,Detail=value) for value in ('{}','null','[','{"pid":"123"}',None)]
        extra.extend(dict(self.rule,Detail=json.dumps(dict(WORK,**change))) for change in
                     ({'pid':''},{'pid':'bad'},{'city':''},{'market':'History'},{'address':''}))
        extra.extend([dict(self.rule,State='Imported'),{**self.rule,'Message Key':'other:unit'}])
        self.assertEqual(guards.withdrawals(extra),())
        self.assertEqual(guards.withdrawals(extra+[self.rule]),self.message['_withdrawn'])

    def test_withdrawn_retransmission_cannot_create_job(self):
        for address in [SITE,'42 SYNTHETIC ROAD']:
            with self.assertRaises(guards.Withdrawn):
                guards.check_withdrawal(self.message,dict(WORK,address=address,city='Florence, SC'),'another-source')
        boards=Mock()
        boards.get_sheet.return_value=sheet()
        with patch.object(op,'create_job_once') as create,self.assertRaises(guards.Withdrawn):
            op.save_job_row(boards,self.message,WORK.copy(),'another-source',{'created':0},None)
        create.assert_not_called()
        boards._request.assert_not_called()

    def test_neighbor_different_pid_city_market_or_explicit_review(self):
        for change in [{'pid':'7999902'},{'pid':''},{'address':'420 Synthetic Rd'},{'address':'42 Synthetic Ave'},
                       {'city':'Example'},{'market':'Columbia'},{'_review_target':'florence:99'}]:
            with self.subTest(change=change):
                guards.check_withdrawal(self.message,dict(WORK,**change),'source')
        guards.check_withdrawal({},WORK,'source')

    def test_linked_day_and_night_choose_only_the_explicit_phase(self):
        night=dict(WORK,type='CRQ',crq_id=CRQ)
        day_match=op.locate(self.store,WORK)
        night_match=op.locate(self.store,night)
        self.assertEqual((day_match[2]['id'],night_match[2]['id']),(1,2))
        for request,expected,other in [(WORK,day_match,night_match),(night,night_match,day_match)]:
            self.assertEqual(op.locate(self.store,request,expected)[2]['id'],expected[2]['id'])
            with self.assertRaises(ValueError):
                op.locate(self.store,request,other)
            for found in ([expected,other],[other,expected]):
                self.assertEqual(guards.phase_matches(found,request,expected),[expected])

    def test_unlinked_same_site_or_conflicting_work_order_stays_ambiguous(self):
        for change in [{'Notes':'Generic cutover'},{'Notes':'Overnight cutover for florence:5'},
                       {'Notes':'Overnight cutover for columbia:1'},{'Portal CRQ ID':''}]:
            with self.subTest(change=change),patch.dict(self.night,change),self.assertRaises(ValueError):
                op.locate(self.store,WORK)
        with patch.dict(self.day,{'Portal Work Order':'3999901'}),self.assertRaises(ValueError):
            op.locate(self.store,dict(WORK,wo='3999902'))
        with self.assertRaises(ValueError):
            op.locate(self.store,dict(WORK,type='Outage'))


def recipient(address):
    return {'emailAddress':{'address':address}}


class Direct(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc).replace(microsecond=0)
        self.ago=lambda n:(self.now-timedelta(minutes=n)).isoformat()
        self.msg=mail('PID '+PID+' new assignment','Please dispatch a splicer to '+SITE+'.')
        self.shared=self.msg['toRecipients'][0]['emailAddress']['address']
        self.owner='unit-test-owner@'+self.shared.partition('@')[2]
        self.sender=self.msg['from']['emailAddress']['address']
        self.msg.update(id='new/id',internetMessageId='<unit@example.invalid>',toRecipients=[recipient(self.owner)],
                        ccRecipients=[],receivedDateTime=self.ago(8),isDraft=False)
        self.key=hashlib.sha256(self.msg['internetMessageId'].encode()).hexdigest()
        self.config={'mailbox':self.owner,'after':self.ago(75)}
        self.enterContext(patch.dict(os.environ,{direct.SETTING:json.dumps(self.config)}))
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        self.db=lambda:self.conn
        self.store=Mock()
        self.store.get_sheet.return_value=sheet()
        self.enterContext(patch.object(direct.graph,'mailbox',return_value=self.shared))
        self.pages=self.enterContext(patch.object(direct.graph,'message_pages',return_value=[[self.msg]]))
        self.raw=self.mime()
        self.get=self.enterContext(patch.object(direct.graph,'_request',side_effect=self.read))
        self.report=self.enterContext(patch('intake_monitor.report'))
        self.parse=self.enterContext(patch.object(op,'message_item',return_value=dict(WORK,verified_work_package=True)))
        self.thread=self.enterContext(patch.object(op,'thread_match',return_value=None))
        self.locate=self.enterContext(patch.object(op,'locate',return_value=None))
        self.ledger=self.enterContext(patch.object(op,'record_intake_state',return_value=True))
        self.save=self.enterContext(patch.object(op,'save_message',return_value='florence:1'))
        self.phone=self.enterContext(patch.object(op,'notify_import_assignment',return_value=None))
        for module in ('billing_closeout','kinetic_finance','billing_recaps'):
            self.enterContext(patch(module+'.candidate',return_value=False))

    def mime(self,sender=None,mid=None,name='',auto=False):
        m=EmailMessage(policy=policy.SMTP)
        m['From']=sender or self.sender
        m['To']=', '.join(x['emailAddress']['address'] for x in self.msg['toRecipients'])
        if self.msg['ccRecipients']:
            m['Cc']=', '.join(x['emailAddress']['address'] for x in self.msg['ccRecipients'])
        m['Subject']=self.msg['subject']
        m['Message-ID']=mid or self.msg['internetMessageId']
        if auto:
            m['Auto-Submitted']='auto-generated'
        m.set_content(self.msg['body']['content'])
        if name:
            m.add_attachment(b'unit file',maintype='application',subtype='pdf',filename=name)
        return m.as_bytes()

    def read(self,method,url,**opts):
        self.assertEqual(method,'GET')
        return self.raw if url.endswith('/$value') else dict(self.msg)

    def run_pass(self,rules=()):
        stats={'created':0,'updated':0}
        direct.check_direct(self.store,self.db,'offline',1,stats,rules,at=self.now)
        self.assertTrue(all(c.args[0]=='GET' for c in self.get.call_args_list))
        return stats

    def test_matched_tower_and_work_order_attachments(self):
        basic=dict(type='Standard',city='Example',address=SITE,pid=PID)
        m=mail('FW: PID '+PID+' FW: 8ZZ9999A - NTP & COP - RIP - '+SITE+', Example, SC','')
        files=[{'name':'8ZZ9999A CHARTER COP NTP.zip'}]
        self.assertTrue(direct._confirmed_order(basic,m,files))
        self.assertFalse(direct._confirmed_order(dict(basic,address='43 Synthetic Rd'),m,files))
        self.assertFalse(direct._confirmed_order(basic,m,[{'name':'8ZZ9998A CHARTER COP NTP.zip'}]))
        order=dict(basic,wo='3999901',ntp_due='2026-01-01')
        m=mail('NTP 3999901 PRISM '+PID,'')
        self.assertTrue(direct._confirmed_order(order,m,[{'name':'WO_3999901.zip'}]))
        self.assertFalse(direct._confirmed_order(order,m,[{'name':'WO_3999902.zip'}]))
        self.assertFalse(direct._confirmed_order(dict(order,wo=PID),m,[{'name':'NTP.pdf'}]))

    def test_plain_fallback_needs_identical_original_identity(self):
        m=dict(self.msg,body={'contentType':'html','content':'<p>Forward</p>'})
        answer=dict(m,body={'contentType':'text','content':'Forward from <demo@example.invalid>'})
        with patch.object(direct.graph,'_request',return_value=answer):
            self.assertIn('&lt;demo',direct._rendered('offline','https://example.invalid',m)['body']['content'])
            answer['internetMessageId']='<different@example.invalid>'
            self.assertIs(m,direct._rendered('offline','https://example.invalid',m))

    def test_disabled_and_not_yet_activated(self):
        for config in ('',json.dumps(dict(self.config,after=self.ago(1)))):
            with patch.dict(os.environ,{direct.SETTING:config}):
                self.run_pass()
        self.pages.assert_not_called()
        self.get.assert_not_called()
        self.report.assert_not_called()

    def test_owner_only_and_cc_exclude_primary_mailbox_spoofs_and_unrelated(self):
        self.assertTrue(direct.direct(dict(self.msg,toRecipients=[],ccRecipients=[recipient(self.owner)]),self.owner))
        self.pages.return_value=[[dict(self.msg,**change) for change in [
            {'isDraft':True},{'sender':recipient('different@example.invalid')},
            {'from':recipient(self.sender+'.invalid')},{'ccRecipients':[recipient(self.shared)]},
            {'toRecipients':[recipient('other@example.invalid')]}]]]
        self.run_pass()
        self.get.assert_not_called()
        self.save.assert_not_called()
        self.report.assert_not_called()

    def test_footer_and_pid_label_are_not_financial_correspondence(self):
        for suffix in ('This email may contain confidential and/or legally privileged information.',
                       'PID for billing - 7999901'):
            self.assertTrue(direct.candidate(mail('Dispatch',SITE+' '+suffix)))
            self.assertFalse(direct.candidate(mail('Dispatch',SITE+' Payroll disclosure '+suffix)))

    def test_no_reply_private_financial_or_routine_ingestion(self):
        for subject,note in [('RE: Assignment','Please dispatch'),('Automatic reply: Outage',''),
                             ('Confidential project assignment',''),('Invoice for PID',''),
                             ('Dispatch please','Please review the payroll statement.'),('Hello','Thanks')]:
            with self.subTest(subject=subject):
                self.assertFalse(direct.candidate(mail(subject,note)))
        self.msg['subject']='RE: outage'
        self.msg['body']={'content':'Thanks for the update.'}
        self.run_pass()
        self.get.assert_called_once()
        self.save.assert_not_called()
        self.report.assert_not_called()

    def test_verified_mime_preserved_and_stable_across_pages_and_runs(self):
        self.msg['ccRecipients']=[recipient('copy@example.invalid')]
        self.raw=self.mime(name='plan.pdf')
        self.msg['hasAttachments']=True
        self.pages.return_value=[[self.msg],[dict(self.msg,id='another')]]
        rules=(('7999912','unused','example',AREA),)
        self.assertEqual(self.run_pass(rules)['directImported'],1)
        self.run_pass(rules)
        self.save.assert_called_once()
        self.phone.assert_called_once()
        self.assertEqual([c.kwargs['State'] for c in self.ledger.call_args_list],['Received','Imported'])
        saved=self.save.call_args.args
        self.assertTrue(direct.authorized(saved[2]))
        self.assertTrue(op.assignments.job_mailbox(saved[2]))
        self.assertFalse(direct.authorized(dict(self.msg,_direct_request=True)))
        self.assertEqual(saved[2]['_withdrawn'],rules)
        self.assertEqual(saved[2]['_original_mime'],self.raw)
        self.assertEqual(base64.b64decode(saved[4][0]['contentBytes']),b'unit file')
        self.assertEqual(saved[5],self.key)
        self.assertIn('_packet_target',saved[3])
        self.assertIsNone(saved[3]['_packet_target'])
        metadata=parse_qs(urlsplit(self.pages.call_args.args[1]).query)['$select'][0].split(',')
        self.assertTrue({'subject','body','bodyPreview'}.isdisjoint(metadata))
        self.assertEqual(self.get.call_count,2)
        self.report.assert_not_called()

    def test_existing_shared_receipt_is_skipped_before_body_download(self):
        self.store.get_sheet.return_value=sheet({'Message Key':self.key,'State':'Imported'})
        self.run_pass()
        self.get.assert_not_called()
        self.save.assert_not_called()

    def test_existing_job_or_previous_claim_is_not_duplicated(self):
        self.locate.return_value=('existing',)
        self.run_pass()
        self.save.assert_not_called()
        self.report.assert_called_once()
        self.locate.return_value=None
        self.conn.execute('DELETE FROM direct_checked')
        self.conn.execute('CREATE TABLE IF NOT EXISTS operations_mail(message_key TEXT PRIMARY KEY,job_key TEXT,state TEXT)')
        self.conn.execute("INSERT INTO operations_mail VALUES (?,'','Saving job')",(self.key,))
        self.run_pass()
        self.save.assert_not_called()
        self.assertEqual(self.report.call_count,2)

    def test_hold_never_phones_and_flag_goes_to_office(self):
        self.parse.return_value.update(_pending_order=True,_office_action='Confirm drawing')
        self.assertEqual(self.run_pass()['directImported'],1)
        self.phone.assert_not_called()
        self.assertIn('No acceptance or dispatch',self.ledger.call_args.kwargs['Detail'])
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[3],'action:'+self.key)

    def test_invalid_source_cannot_reach_parser(self):
        for raw in (b'',self.mime(sender='other@example.invalid'),self.mime(mid='<other@example.invalid>'),
                    b'Message-ID: <duplicate@example.invalid>\r\n'+self.mime(),
                    self.mime().replace(self.owner.encode(),b'other@example.invalid'),
                    b'Cc: other@example.invalid\r\n'+self.mime(),
                    self.mime(auto=True),self.mime(name='payroll.pdf')):
            with self.subTest(size=len(raw)):
                self.raw=raw
                with self.assertRaises(ValueError):
                    direct._packet('offline','https://example.invalid',self.msg)
        self.raw=self.mime()
        self.msg['hasAttachments']=True
        self.assertEqual(self.run_pass()['directAlerts'],1)
        self.parse.assert_not_called()
        self.save.assert_not_called()
        self.assertNotIn(self.msg['subject'],str(self.report.call_args))

    def test_malformed_metadata_does_not_block_next_job(self):
        self.pages.return_value=[[None,dict(self.msg,internetMessageId=''),self.msg]]
        stats=self.run_pass()
        self.assertEqual(stats['directImported'],1)
        self.assertGreaterEqual(stats['directMetadataErrors'],1)
        self.report.assert_called_once()

    def test_old_forwarded_permanent_repair_is_not_a_new_dispatch(self):
        self.msg['subject']='FW: NTP for permanent repair'
        self.msg['body']={'content':'<p>Sent: Thursday, March 11, 2021 7:15 AM</p><p>Permanent repair</p>'}
        self.assertEqual(self.run_pass()['directAlerts'],1)
        self.save.assert_not_called()
        self.report.assert_called_once()

    def test_retrospective_ntp_not_redispatched(self):
        self.msg.update(subject='NTP for PID '+PID,body={'content':'The work was completed on Tuesday.'})
        self.assertEqual(self.run_pass()['directAlerts'],1)
        self.save.assert_not_called()
        self.phone.assert_not_called()

    def test_suppressed_dispatch_does_not_call_phone(self):
        self.parse.return_value.update(_suppress_dispatch=True)
        self.assertEqual(self.run_pass()['directImported'],1)
        self.phone.assert_not_called()

    def test_unconfirmed_details_failure_is_alerted_once_and_not_retried_as_a_write(self):
        self.parse.return_value.update(_format_fallback=True)
        self.assertEqual(self.run_pass()['directAlerts'],1)
        self.run_pass()
        self.save.assert_not_called()
        self.report.assert_called_once()

    def test_dispatch_outcome_needing_followup_is_recorded(self):
        self.phone.return_value={'state':'UNCERTAIN'}
        self.run_pass()
        self.report.assert_called_once()
        self.assertIn('technician',self.ledger.call_args.kwargs['Detail'])

    def test_uncertain_save_never_posts_twice(self):
        self.save.side_effect=TimeoutError
        self.run_pass()
        self.run_pass()
        self.save.assert_called_once()
        self.phone.assert_not_called()
        self.report.assert_called_once()


if __name__=='__main__':
    unittest.main()
