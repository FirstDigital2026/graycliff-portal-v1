"""Synthetic direct-mail packets and private disposition checks, no live I/O."""
import unittest
from unittest.mock import patch

import intake_direct as direct
import operations_intake as intake
from test_assignment_evidence import order
import test_intake_guards as fixture


class Triage(unittest.TestCase):
    mime=fixture.Direct.mime
    read=fixture.Direct.read
    run_pass=fixture.Direct.run_pass

    def setUp(self):
        parse=intake.message_item
        fixture.Direct.setUp(self)
        self.parse.side_effect=parse
        self.msg.update(subject='Work for today',body={'content':'Please complete the attached job.'},
                        hasAttachments=True)
        self.files=[dict(name='NTP.pdf',isInline=False)]
        self.raw=self.mime(name='NTP.pdf')
        self.docs=self.enterContext(patch.object(intake.graph,'_candidate_document_texts',return_value=order()))
        self.get.side_effect=self.request

    def request(self,method,url,**kwargs):
        if '/attachments?' in url:
            self.assertIn('id,name,isInline,contentType',url)
            self.assertNotIn('contentBytes',url)
            return {'value':self.files}
        return self.read(method,url,**kwargs)

    def result(self,expected):
        self.run_pass()
        self.run_pass()
        self.assertEqual(list(map(tuple,self.conn.execute('SELECT key,outcome FROM direct_dispositions'))),
                         [(self.key,expected)])

    def test_name_only_original_recovers_one_verified_order(self):
        self.msg['subject']='Mock subdivision'
        self.raw=self.mime(name='NTP.pdf')
        self.result('imported')
        self.assertEqual(self.get.call_count,3)
        self.save.assert_called_once()
        item=self.save.call_args.args[3]
        self.assertEqual((item['pid'],item['wo'],item['market']),('7999800','3999901','Columbia'))
        self.report.assert_not_called()

    def test_numeric_subjects_separators_and_address_only(self):
        for subject in ['7999800','110 Fictional Rd Aiken']+[
                '7999800'+mark+'110 Fictional Rd Aiken' for mark in (' - ','—',':','_',' / ')]:
            with self.subTest(subject=subject):
                if self.save.call_count:
                    self.conn.execute('DELETE FROM direct_checked')
                    self.conn.execute('DELETE FROM operations_mail')
                self.msg['subject']=subject
                self.raw=self.mime(name='NTP.pdf')
                before=self.save.call_count
                self.result('imported')
                self.assertEqual(self.save.call_count,before+1)

    def test_mst_and_truck_without_reliable_assignment_evidence(self):
        for instruction in ('Please fix this MST.','Please roll a truck.','Can a tech repair the damaged OTE?'):
            with self.subTest(instruction=instruction):
                if self.report.call_count:
                    self.conn.execute('DELETE FROM direct_checked')
                self.msg.update(body={'content':instruction+' Job address: 50 Example Rd, Florence, SC.'},
                                hasAttachments=False)
                self.raw=self.mime()
                self.docs.return_value=[]
                before=self.report.call_count
                self.result('routed')
                self.assertEqual(self.report.call_count,before+1)
                self.assertNotIn('Example Rd',str(self.report.call_args))
        self.save.assert_not_called()
        self.phone.assert_not_called()

    def test_ambiguous_zip_goes_to_office_once(self):
        self.files=[dict(name='files.zip')]
        self.raw=self.mime(name='files.zip')
        self.docs.return_value=[]
        self.result('routed')
        self.report.assert_called_once()
        self.save.assert_not_called()
        self.phone.assert_not_called()

    def test_empty_provider_listing_requires_attention_without_mime(self):
        self.files=[]
        self.result('routed')
        self.report.assert_called_once()
        self.assertEqual(self.get.call_count,2)
        self.parse.assert_not_called()

    def test_private_name_on_second_page_excludes_whole_packet(self):
        def paged(method,url,**kwargs):
            if '/attachments?' in url:
                if 'page=2' in url:
                    return {'value':[dict(name='2026_Payroll_1.pdf')]}
                return {'value':self.files,'@odata.nextLink':url+'&page=2'}
            return self.read(method,url,**kwargs)
        self.get.side_effect=paged
        self.result('skipped_private')
        self.assertEqual(self.get.call_count,3)
        self.report.assert_not_called()
        self.save.assert_not_called()
        self.ledger.assert_not_called()

    def test_ordinary_progress_reply_stays_private(self):
        self.msg.update(subject='Re: Project',body={'content':'Located the fiber cut. Starting work.'})
        self.result('skipped_reply')
        self.assertEqual(self.get.call_count,1)
        self.report.assert_not_called()

    def test_screenshot_needs_office_review_but_logo_does_not(self):
        self.msg.update(subject='Mock subdivision',body={'content':''})
        self.files=[dict(name='image001.png',isInline=True),dict(name='emailbanner-small.jpg')]
        self.result('skipped_other')
        self.report.assert_not_called()
        self.conn.execute('DELETE FROM direct_checked')
        self.files.append(dict(name='Screenshot 123.png',isInline=False))
        self.result('routed')
        self.report.assert_called_once()
        self.save.assert_not_called()

    def test_verified_assignment_identity_passes_to_phone_guard(self):
        expected={'name':'Test Tech','email':'tech@example.invalid'}
        self.msg.update(subject='Outage',hasAttachments=False)
        self.raw=self.mime()
        self.parse.side_effect=None
        self.parse.return_value=dict(fixture.WORK,verified_work_package=True,_auto_assignment=expected)
        self.result('imported')
        self.assertEqual(self.phone.call_args.kwargs,{'expected':expected})

    def test_no_dispatch_on_question_even_with_order(self):
        self.msg['body']={'content':'Can you check if this job is ready?'}
        self.result('routed')
        self.report.assert_called_once()
        self.parse.assert_not_called()
        self.save.assert_not_called()

    def test_verified_printed_pid_blocked_by_an_earlier_instruction(self):
        scope=direct.updates.scopes(self.owner,dict(self.msg,subject='PID 7999800'))
        screened=direct.screen_run(self.store,self.db,'unit',1,{},[],at=self.now)
        screened['blocked'].update(s for s in scope if s not in direct.updates.scopes(self.owner,self.msg))
        self.assertTrue(screened['blocked'])
        stats={}
        direct.check_direct(self.store,self.db,'unit',1,stats,(),at=self.now,screened=screened)
        self.assertEqual(stats.get('directSuppressed'),1)
        self.report.assert_called_once()
        self.save.assert_not_called()
        self.ledger.assert_not_called()
        self.phone.assert_not_called()
