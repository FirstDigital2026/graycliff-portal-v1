"""Fictional tower repair requests, processed entirely on simulated boards."""
from copy import deepcopy
from html import escape
import unittest
from unittest.mock import patch

import intake_replay as replay
import intake_return_visit as visit
import operations_intake as op
from test_assignment_evidence import mail


TITLE='No light at T-Mobile tower in Hartsville'
REQUEST='The cell tower does not have light. PID 7999834 is the job. Please send your splicer back to provide light.'
SITE='42 Fictional Road, Hartsville SC 29550'
REPORT=('The T-Mobile site in Hartsville is without light or power.\n'
        'Salesforce is showing construction completed on 11/08, but we still need light.\n'+SITE)
LOGO={'name':'logo.png','isInline':True,'contentType':'image/png'}


def message(cover='',request=REQUEST,report=REPORT,*,html=False):
    content=f"""{cover}
---
Example Sender Director of Operations Graycliff Enterprise Solutions
630 Example Street, Florence SC 29501
From: Alpha <alpha@spectrum.com>
To: Operator <operator@graycliffent.com>
Subject: [EXTERNAL] RE: {TITLE}
{request}
From: Beta <beta@charter.com>
To: Alpha <alpha@spectrum.com>
Subject: RE: {TITLE}
Can you dispatch Graycliff to resolve?
Beta Example | Construction Supervisor
422 Staff Road | Columbia SC 29201
From: Gamma
<[gamma@spectrum.com](mailto:gamma@spectrum.com)>
To: Beta <beta@charter.com>
Subject: {TITLE}
Importance: High

{report}

Gamma Example | Field Service Supervisor
99 Office Lane, Darlington SC 29532"""
    if html:
        content=content.replace('[gamma@spectrum.com](mailto:gamma@spectrum.com)','gamma@spectrum.com')
        content='<div>'+'</div><div>'.join(escape(content).replace('From:','<b>From:</b>').splitlines())+'</div>'
    m=mail('Fw: [EXTERNAL] RE: '+TITLE,content)
    m.update(id='synthetic',conversationId='return-request',internetMessageId='<return@example.invalid>')
    m['body']['contentType']='html' if html else 'text'
    return m


class ReturnVisit(unittest.TestCase):
    def test_current_return_dispatch_uses_field_report_not_offices(self):
        for html in (False,True):
            item=visit.recognize(message(html=html),[LOGO],[])
            self.assertEqual((item['address'],item['city'],item['market'],item['pid'],item['type']),
                             ('42 Fictional Road','Hartsville','Florence','7999834','Outage'))
            self.assertTrue(item['_return_visit'] and item['_verified_pid_light_dispatch'] and item['_body_dispatch'])
            self.assertNotIn('completed',item['_incident_check_body'])
            self.assertNotIn('Office Lane',item['_incident_check_body'])
            self.assertNotIn('Office Lane',item['body'])

    def test_new_request_and_recovery_respect_completed_construction(self):
        for retry in (False,True):
            board=replay.SimulatedBoards()
            history=op.SEARCH_SHEETS['History']
            op.write(board,history,{'Task Name':'7999834 · 42 Fictional Rd','City':'Hartsville','Status':'Complete',
                                    'Portal Job Type':'Standard','Portal Project ID':'7999834','Portal Intake Key':'old'})
            before=deepcopy(board.get_sheet(history))
            m=message()
            with patch.object(op,'assign_on_call',return_value='testing') as assign:
                if retry:
                    item=op.message_item(board,m,[LOGO],allow_body_dispatch=False,
                                         morning_light_retry_detail=op.LIGHT_RESOLUTION_HOLD)
                    self.assertTrue(item['_return_visit'])
                first=replay.simulate(m,[LOGO],board)[0]
                second=replay.simulate(m,[LOGO],board)[0]
                self.assertEqual((first[0],second[0]),(1,0))
                self.assertEqual(first[2],'Outage')
                self.assertEqual(board.get_sheet(history),before)
                assign.assert_called_once()

    def test_open_order_gets_request_once_without_duplicate_or_reassignment(self):
        for status in ('','Assigned','In progress'):
            board=replay.SimulatedBoards()
            sid=op.AREA['Florence']
            prior={'Task Name':'7999834 · 42 Fictional Rd','City':'Hartsville','Status':status,
                   'Portal Job Type':'Standard','Portal Project ID':'7999834','Portal Intake Key':'old',
                   'Due Date':'2030-04-12','Portal Work Order':'1234567','Notes':'Original directions'}
            if status:
                prior['Assigned Technician']='Example'
            op.write(board,sid,prior)
            m=dict(message(),conversationId='new-return-chain')
            with patch.object(op,'assign_on_call') as assign:
                for _ in range(2):
                    item=op.message_item(board,m,[])
                    stats=dict(created=0,updated=0)
                    op.save_job_row(board,m,item,'a'*64,stats,None)
                    self.assertEqual((stats['created'],stats['updated']),(0,1))
                    self.assertIn('Confirm a splicer',item['_office_action'])
                    sheet=board.get_sheet(sid)
                    self.assertEqual(len(sheet['rows']),1)
                    v=op.vals(sheet,sheet['rows'][0])
                    self.assertEqual(v['Notes'].count('No-light return requested'),1)
                    self.assertTrue(v['Notes'].endswith('Original directions'))
                    for k in prior.keys()-{'Notes'}:
                        self.assertEqual(v.get(k,''),prior[k])
                assign.assert_not_called()

    def test_existing_hold_cancellation_or_mismatched_order_cannot_be_released(self):
        for change in ({'Status':'On hold'},{'Status':'Canceled'},{'Portal Project ID':'1111111'},
                       {'Portal Intake Key':''},{'Portal Job Type':'Project'}):
            board=replay.SimulatedBoards()
            sid=op.AREA['Florence']
            op.write(board,sid,{'Task Name':'7999834 · 42 Fictional Rd','City':'Hartsville',
                                'Portal Job Type':'Standard','Portal Project ID':'7999834','Portal Intake Key':'old',**change})
            m=message()
            before=deepcopy(board.get_sheet(sid))
            with self.assertRaises(ValueError):
                op.save_job_row(board,m,op.message_item(board,m,[]),'a'*64,dict(created=0,updated=0),None)
            self.assertEqual(before,board.get_sheet(sid))

    def test_never_take_a_return_command_or_pid_from_old_mail(self):
        for m in (message(request='Please check the archive.',report=REQUEST+'\n'+REPORT),
                  dict(message(),subject='Re: '+TITLE),dict(message(),isDraft=True),
                  dict(message(),toRecipients=[]),dict(message(),sender={'emailAddress':{'address':'test@example.invalid'}})):
            self.assertIsNone(visit.recognize(m,[],[]))
        with self.assertRaises(ValueError):
            visit.recognize(message(request=REQUEST.replace('PID 7999834','This'),report='PID 7999834\n'+REPORT),[],[])

    def test_real_stop_or_resolution_is_never_ignored(self):
        for m in [message(cover=t) for t in ('Hold off.','FYI only','Do not send a splicer.','Already resolved.')]+[
                message(request=REQUEST+' Service restored.'),message(request=REQUEST+' If authorized.'),
                message(report=REPORT+' We now have light.'),message(cover='Light is now working.'),
                message(report=REPORT+' Service restored.'),message(report=REPORT+' The repair was completed.'),
                message(report=REPORT.replace('construction completed','splicing completed'))]:
            with self.assertRaises(ValueError):
                visit.recognize(m,[],[])

    def test_do_not_borrow_a_signature_or_unrelated_job_site(self):
        for report in (SITE,REPORT.replace(SITE,''),REPORT.replace('Hartsville','Florence'),
                       REPORT.replace('SC 29550','NC 28301'),REPORT+'\n43 Fictional Rd, Hartsville SC 29550',
                       REPORT+'\nPID 7999000',REPORT+'\n'+SITE.replace('29550','29551')):
            with self.assertRaises(ValueError):
                visit.recognize(message(report=report),[],[])
        for change in ('Subject: Unrelated site','Subject: No light at T-Mobile tower in Florence'):
            m=message()
            m['body']['content']=m['body']['content'].replace('Subject: '+TITLE,change)
            with self.assertRaises(ValueError):
                visit.recognize(m,[],[])

    def test_conflicting_prints_and_crq_stay_in_review(self):
        for text in ('PID 7999000','PID 7999834\nService Address: 88 Other Street, Hartsville SC',
                     'CRQ 999990000','PID 7999834\nService Address: 42 Fictional Road, Florence SC'):
            with self.assertRaises(ValueError):
                visit.recognize(message(),[LOGO],[('Fiber Map.pdf',text)])
