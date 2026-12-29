"""In-memory direct-mail tests. No live account, job or outbound provider."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import intake_direct as direct
import intake_direct_updates as updates
import operations_intake as op
import test_intake_guards as fixture
import test_delivery_resilience as delivery
from test_intake_monitor import sheet


class Conversation(unittest.TestCase):
    # Reuse the existing isolated MIME, board and mailbox fixture.
    setUp=fixture.Direct.setUp
    mime=fixture.Direct.mime
    read=fixture.Direct.read
    run_pass=fixture.Direct.run_pass

    def _reply(self,note,subject=None,minutes=6):
        return dict(self.msg,subject=subject or 'RE: '+self.msg['subject'],
                    id='answer',internetMessageId='<answer@example.invalid>',
                    receivedDateTime=self.ago(minutes),body={'content':note})

    def _batch(self,*messages):
        self.pages.return_value=[[m] for m in messages]
        def get(token,root,m,raw=False):
            return self.raw if raw else m
        self.enterContext(patch.object(direct,'_get',side_effect=get))

    def test_clear_instructions_and_neutral_replies(self):
        for body,kind in [('Please dispatch a splicer.','request'),
                          ('The permit is now approved.','release'),('The fiber is in.','release'),
                          ('Please keep this on your job board.','tracking'),
                          ('Move your crew to 400 Example Lane.','redirect'),
                          ('This can be handled in the morning.','schedule'),
                          ('They are scheduling the cutover 1.8.27','schedule'),
                          ('I wanted to update some attachments.','documents'),
                          ('Wrong splicing map.','documents'),('PID 7999911','identifier'),
                          ('This one is on hold for now','hold'),('Team, disregard.','stop'),
                          ('This was done already.','stop'),('Thank you',''),('Yes sir',''),
                          ('Thanks<br>From: dispatch@example.invalid<br>Disregard.','')]:
            with self.subTest(note=body):
                self.assertEqual(updates.classify(self._reply(body)),kind)

    def test_separate_pages_and_recent_stop_block_dispatch_even_in_reverse_order(self):
        self.msg['conversationId']='original'
        stop=self._reply('Please disregard.',minutes=1)
        self._batch(self.msg,stop)
        stats=self.run_pass()
        self.assertEqual(stats['directSuppressed'],1)
        self.assertEqual(stats['directAlerts'],1)
        self.now+=direct.timedelta(minutes=8)
        self.run_pass()
        self.save.assert_not_called()
        self.phone.assert_not_called()
        self.report.assert_called_once()

    def test_punctuation_and_negated_or_conditional_stop(self):
        for note,kind in [('Team, disregard. I will resend.','stop'),
                          ('Please disregard this one! Another email will follow.','stop'),
                          ('The job was canceled.','stop'),
                          ('Do not send the map.',''),
                          ('Do not cancel this job.','conditional'),
                          ('Should we hold this job?','conditional'),
                          ('If the permit fails, disregard this.','conditional')]:
            with self.subTest(note=note):
                self.assertEqual(updates.classify(self._reply(note)),kind)

    def test_conditional_does_not_persist_as_an_order(self):
        self.msg['conversationId']='original'
        maybe=self._reply('If the permit fails, hold this job.',minutes=12)
        self._batch(maybe)
        self.run_pass()
        self.assertFalse(self.conn.execute('SELECT scope FROM direct_stops').fetchall())
        self.pages.return_value=[[maybe,self.msg]]
        self.assertEqual(self.run_pass()['directImported'],1)
        self.report.assert_called_once()

    def test_new_phase_with_same_pid_is_not_blocked_by_another_ticket(self):
        self.msg['conversationId']='daytime'
        cutover=dict(self._reply('Stand down.',subject='RE: PID '+fixture.PID+' CRQ009999900000'),
                     conversationId='overnight')
        self._batch(cutover)
        self.run_pass()
        self.pages.return_value=[[cutover,self.msg]]
        self.assertEqual(self.run_pass()['directImported'],1)
        self.phone.assert_called_once()
        self.report.assert_called_once()
        now=updates.scopes(self.owner,cutover)
        self.assertFalse(now & updates.scopes(self.owner,dict(cutover,conversationId='different',
                                                               internetMessageId='<next@example.invalid>',
                                                               subject='PID '+fixture.PID+' CRQ009999900001')))
        self.assertTrue(now & updates.scopes(self.owner,dict(cutover,conversationId='different',
                                                             internetMessageId='<revised@example.invalid>')))

    def test_prior_stop_prevents_forwarded_copy_in_next_poll(self):
        self.msg['conversationId']='original'
        stop=self._reply('Disregard.',minutes=10)
        self._batch(stop)
        self.run_pass()
        self.pages.return_value=[[stop,self.msg]]
        self.assertEqual(self.run_pass()['directSuppressed'],1)
        self.save.assert_not_called()
        self.phone.assert_not_called()

    def test_status_cannot_displace_an_original(self):
        self.msg['conversationId']='original'
        self._batch(self._reply('Thanks for the update.'),self.msg)
        self.assertEqual(self.run_pass()['directImported'],1)
        self.save.assert_called_once()
        self.phone.assert_called_once()
        self.report.assert_not_called()

    def test_unrelated_stop_does_not_redirect_or_apply_to_open_job(self):
        self.msg['conversationId']='original'
        other=dict(self._reply('Disregard.',subject='RE: PID 7999922'),conversationId='unrelated')
        self._batch(other,self.msg)
        self.assertEqual(self.run_pass()['directImported'],1)
        self.phone.assert_called_once()
        self.report.assert_called_once()

    def test_revision_cannot_start_an_old_order(self):
        self.msg.update(subject='FW: NTP for PID 7999901',body={'content':(
            'From: planner@spectrum.com<br>To: operator@graycliffent.com<br>'
            'Subject: NTP for PID 7999901<br>I just wanted to update some attachments.')})
        self.assertEqual(self.run_pass()['directAlerts'],1)
        self.save.assert_not_called()
        self.parse.assert_not_called()
        self.phone.assert_not_called()

    def test_scoped_alert_for_private_history_and_no_ingestion(self):
        reply=self._reply('Please roll an experienced OTDR splicer to this outage.<br>'
                          'From: example@example.invalid<br>sentinel compensation information')
        self._batch(reply)
        self.run_pass()
        self.run_pass()
        self.report.assert_called_once()
        for value in (reply['subject'],self.sender,self.owner,'sentinel','OTDR'):
            self.assertNotIn(value,str(self.report.call_args))
        self.save.assert_not_called()
        self.parse.assert_not_called()
        self.phone.assert_not_called()

    def test_mixed_stop_only_blocks_field_work(self):
        self.msg['conversationId']='unit-thread'
        stop=self._reply('Hold this job until billing confirms.')
        self._batch(self.msg,stop)
        self.assertEqual(self.run_pass()['directSuppressed'],1)
        self.run_pass()
        self.phone.assert_not_called()
        self.save.assert_not_called()
        self.report.assert_called_once()
        self.assertNotIn('billing',str(self.report.call_args))
        for text in ['Please cancel the invoice.','Please hold this payment.',
                     'Are the billing details correct?', 'Please disregard the estimate.',
                     'Invoice copied.<br>From: old@example.invalid<br>Do not dispatch.']:
            self.assertFalse(updates.classify(self._reply(text)))

    def test_replies_match_exact_parent_across_mailbox_threads(self):
        parent=dict(self.msg,subject='Service outage',conversationId='a')
        control=dict(self._reply('Disregard.'),subject='Re: Service outage',conversationId='b',
                     internetMessageHeaders=[{'name':'In-Reply-To','value':parent['internetMessageId']}])
        self.assertTrue(updates.scopes(self.owner,parent) & updates.scopes(self.owner,control,control=True))
        self.assertFalse(updates.scopes(self.owner,parent) & updates.scopes(self.owner,dict(control,
                         internetMessageHeaders=[{'name':'References','value':parent['internetMessageId']}]),control=True))

    def test_only_known_disclaimer_is_ignored(self):
        self.msg['body']={'content':'may contain information that is confidential,<br>'
                         '&gt; privileged or otherwise protected from disclosure.'}
        self.assertTrue(direct.candidate(self.msg))
        self.msg['body']['content']+=' confidential information'
        self.assertFalse(direct.candidate(self.msg))

    def _hold_fixture(self):
        self.msg.update(self._reply('This one is on hold for now.'))
        self.msg['conversationId']='original'
        self.raw=b'References: <start@example.invalid>\r\n'+self.mime()
        old={'Portal Intake Key':hashlib.sha256(b'<start@example.invalid>').hexdigest(),
             'Portal Email Updated At':self.ago(60*30),'Portal Email Threads':'["original"]',
             'Portal Job Type':'Standard','Portal Project ID':fixture.PID,'Portal Work Order':'','Status':'Available',
             'Task Name':fixture.SITE,'City':'Florence','Portal Hold Waiting':'','Portal Hold Reason':''}
        self.thread.side_effect=lambda *args:('Florence',op.AREA['Florence'],{'id':1},old.copy())
        self.store.get_sheet.side_effect=lambda *args,**kw:sheet(old)
        self.write=self.enterContext(patch.object(op,'write',side_effect=lambda s,sid,values,rid:old.update(values)))
        return old

    def test_exact_referenced_hold_only_writes_status_and_hold_fields(self):
        old=self._hold_fixture()
        self.run_pass()
        self.run_pass()
        self.assertEqual(old['Status'],'On hold')
        self.write.assert_called_once()
        self.assertEqual(set(self.write.call_args.args[2]),{'Status','Portal Hold Reason',
                                                              'Portal Hold Waiting','Portal Email Updated At'})
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[-1],'florence:1')
        self.phone.assert_not_called()
        self.save.assert_not_called()

    def test_mismatched_reference_cannot_touch_job(self):
        self._hold_fixture()
        self.raw=self.raw.replace(b'<start@',b'<other@')
        self.run_pass()
        self.write.assert_not_called()
        self.phone.assert_not_called()
        self.report.assert_called_once()

    def test_changed_subject_or_claimed_or_already_active_suppresses_mutation(self):
        old=self._hold_fixture()
        for fields in [{'Assigned Technician':'Synthetic'},{'Portal Project ID':'7999922'},
                       {'Status':'In progress'},{'Portal Email Updated At':self.ago(3)},
                       {'Portal Email Threads':json.dumps(['unrelated'])}]:
            with self.subTest(fields=fields),patch.dict(old,fields):
                self.assertFalse(updates.hold(self.store,'offline','https://example.invalid',self.msg))
        self.write.assert_not_called()
        self.phone.assert_not_called()

    def test_hold_race_does_not_displace_dispatch(self):
        old=self._hold_fixture()
        def alternate(*args):
            result=('Florence',op.AREA['Florence'],{'id':1},old.copy())
            old['Portal Assigned At']=self.ago(1)
            return result
        self.thread.side_effect=alternate
        self.run_pass()
        self.write.assert_not_called()
        self.phone.assert_not_called()
        self.report.assert_called_once()

    def test_hold_cannot_override_field_work_or_newer_dispatch(self):
        old=self._hold_fixture()
        for field in ('Date Started','Date Field Completed','Field File Complete','Work Performed'):
            with self.subTest(field=field),patch.dict(old,{field:'started'}):
                self.assertFalse(updates.hold(self.store,'offline','https://example.invalid',self.msg))
        # Late receipt of a hold written before the latest verified job update.
        delayed=dict(self.msg,sentDateTime=self.ago(60*31))
        self.assertFalse(updates.hold(self.store,'offline','https://example.invalid',delayed))
        next_mail=dict(self.msg,id='new',receivedDateTime=self.ago(4),
                       internetMessageId='<next@example.invalid>',subject='PID '+fixture.PID,
                       body={'content':'Please send a splicer.'})
        self._batch(self.msg,next_mail)
        self.run_pass()
        self.write.assert_not_called()
        self.phone.assert_not_called()
        self.report.assert_called_once()


class CrossMailbox(unittest.TestCase):
    def setUp(self):
        original_alert=op.intake_alert_detail
        self.c=c=delivery.Delivery()
        self.addCleanup(c.doCleanups)
        c.setUp()
        op.intake_alert_detail.side_effect=original_alert
        c.source.update(conversationId='cross')
        self.shared=c.source['toRecipients'][0]['emailAddress']['address']
        self.owner='unit-office@firstdigitalsc.com'
        c.mailbox.return_value=self.shared
        self.enterContext(patch.dict(os.environ,{direct.SETTING:json.dumps(
            {'mailbox':self.owner,'after':c.ago(60)})}))
        self.stop=dict(c.source,id='two',internetMessageId='<two@example.invalid>',
                       subject='RE: Service request',body={'content':'Do not dispatch. Waiting on the estimate.'},
                       receivedDateTime=c.ago(3))
        self.meta=self.enterContext(patch.object(direct,'_metadata'))
        self.get=self.enterContext(patch.object(direct,'_get',side_effect=lambda token,root,m:m))
        self.phone=self.enterContext(patch.object(op,'notify_import_assignment',return_value=None))
        self.packet=self.enterContext(patch.object(direct,'_packet',side_effect=AssertionError('Unexpected MIME')))
        self.report=self.enterContext(patch('intake_monitor.report'))
        self.enterContext(patch('intake_monitor.reconcile'))

    def route(self,private,primary):
        self.meta.return_value=[dict(private,toRecipients=[fixture.recipient(self.owner)])] if private else []
        self.c.list_recent_messages.return_value=[primary] if primary else []
        self.c.get_message_details.return_value=primary

    def poll(self,*,healthy=True):
        stats=op.run(self.c.store,self.c.db,monitor_intake=True)
        self.assertEqual(stats['ok'],healthy)
        return stats

    def test_direct_stop_precedes_shared_dispatch_and_one_notice(self):
        self.route(self.stop,self.c.source)
        self.assertEqual(self.poll()['created'],0)
        self.assertIn('office instruction',self.c.info['Detail'])
        self.route(None,None)
        self.poll()
        self.phone.assert_not_called()
        self.packet.assert_not_called()
        self.report.assert_not_called()
        self.assertEqual(self.c.send.call_count,1)
        self.assertNotIn('estimate',str(self.c.info))

    def test_shared_stop_precedes_direct_dispatch_and_one_notice(self):
        self.stop['body']={'content':'This one is on hold for now.'}
        self.route(self.c.source,self.stop)
        self.assertEqual(self.poll()['directSuppressed'],1)
        self.route(self.c.source,None)
        self.poll()
        self.phone.assert_not_called()
        self.packet.assert_not_called()
        self.report.assert_not_called()
        self.assertEqual(self.c.send.call_count,1)
        self.assertEqual(self.c.store.rows,[])

    def test_stop_persists_when_assignment_arrives_one_poll_later(self):
        self.route(self.stop,None)
        self.poll()
        self.route(None,self.c.source)
        self.assertEqual(self.poll()['created'],0)
        self.phone.assert_not_called()

    def test_shared_stop_persists_after_inbox_move(self):
        self.stop['body']={'content':'Disregard.'}
        self.route(None,self.stop)
        self.poll()
        self.route(self.c.source,None)
        self.assertEqual(self.poll()['directSuppressed'],1)
        self.phone.assert_not_called()
        self.packet.assert_not_called()

    def test_verified_parent_header_links_different_mailbox_threads(self):
        self.stop.update(conversationId='other-thread',body={'content':'Disregard.'})
        self.route(self.c.source,self.stop)
        self.c.get_message_details.return_value=dict(self.stop,internetMessageHeaders=[
            {'name':'In-Reply-To','value':self.c.source['internetMessageId']}])
        self.assertEqual(self.poll()['directSuppressed'],1)
        self.phone.assert_not_called()
        self.packet.assert_not_called()
        self.c.get_message_details.return_value['internetMessageId']='<wrong@example.invalid>'
        self.assertFalse(direct._shared_scopes('offline',self.owner,self.stop)
                         & updates.scopes(self.owner,self.c.source))

    def test_unrelated_financial_message_does_not_block(self):
        self.stop['body']={'content':'Please cancel the invoice.'}
        self.route(self.stop,self.c.source)
        self.assertEqual(self.poll()['created'],1)
        self.phone.assert_called_once()

    def test_direct_reader_unavailable_preserves_primary(self):
        self.route(None,self.c.source)
        self.meta.side_effect=RuntimeError('offline')
        with patch('builtins.print'):
            stats=self.poll(healthy=False)
        self.assertEqual((stats['created'],stats['directCheckErrors']),(1,1))
        self.phone.assert_called_once()
        self.report.assert_called_once()
