"""Synthetic assignments, boundaries and office-only follow-up checks."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock

import intake_coverage as coverage
from test_assignment_evidence import mail, order


NOW = datetime(2026,12,31,18,0,tzinfo=timezone.utc)


def shift(area='Florence',start='2026-12-01',end='2027-01-01',**changes):
    return {'Area':area,'Start Date':start,'End Date':end,'Technician':'Example Tech',
            'Email':'tech@example.invalid','Not On Call':'',**changes}


def roster(*rows):
    cols=list(shift())
    sheet={'columns':[{'title':k,'id':i} for i,k in enumerate(cols)],
           'rows':[{'id':rid,'cells':[{'columnId':i,'value':row.get(k)} for i,k in enumerate(cols)]}
                   for rid,row in enumerate(rows)]}
    store=Mock()
    store.list_sheets.return_value=[{'id':123,'name':'Graycliff On Call Rotation'}]
    store.get_sheet.return_value=sheet
    return store


class Coverage(TestCase):
    def test_exact_eastern_month_boundary(self):
        store=roster(shift(),shift(start='2027-01-01T00:00',end='2027-02-01',Technician='Second'),
                     shift('Columbia',end='2027-02-01'))
        switch=datetime(2027,1,1,5,tzinfo=timezone.utc)
        for instant,expected in [(switch-timedelta(seconds=1),'Example Tech'),(switch,'Second')]:
            values={}
            self.assertEqual(coverage.assign_on_call(store,'Florence',values,at=instant),'')
            self.assertEqual(values['Assigned Technician'],expected)
            self.assertEqual(values['Status'],'Assigned')
        self.assertEqual(coverage.coverage_alerts(store,at=NOW),[])

    def test_failures_preserve_unassigned_row(self):
        for rows,reason in [([], 'no on-call'),([shift(),shift()], 'overlapping'),
                             ([shift(Email='')],'incomplete'),([shift(Email='not-an-address')],'invalid'),
                             ([shift(Technician='')],'incomplete'),([shift(end='bogus')],'invalid'),
                             ([shift(**{'Not On Call':'Yes'})],'Not On Call')]:
            values={'Task Name':'Example'}
            self.assertIn(reason,coverage.assign_on_call(roster(*rows),'Florence',values,at=NOW))
            self.assertEqual(values,{'Task Name':'Example'})

    def test_unreadable_or_missing_rotation(self):
        store=roster(shift())
        store.get_sheet.side_effect=TimeoutError('sensitive provider text')
        for label in ['unavailable','multiple','missing']:
            if label=='multiple':
                store.list_sheets.return_value*=2
            elif label=='missing':
                store.list_sheets.return_value=[]
            message=coverage.assign_on_call(store,'Columbia',{},at=NOW)
            self.assertIn(label,message)
            self.assertNotIn('sensitive',message)
            self.assertEqual(len(coverage.coverage_alerts(store,at=NOW)),1)

    def test_planned_off_call_is_not_missing(self):
        off=shift('Columbia',end='2027-02-01',**{'Not On Call':'Yes','Email':'','Technician':'Not on call'})
        store=roster(off,shift())
        for instant in (NOW,NOW+timedelta(hours=12)):
            self.assertEqual(coverage.coverage_alerts(store,at=instant,lookahead_hours=72),[])
        self.assertIn('Not On Call',coverage.assign_on_call(store,'Columbia',{},at=NOW))
        self.assertIn('overlapping',coverage.assign_on_call(roster(off,shift('Columbia')),'Columbia',{},at=NOW))

    def test_no_continuous_coverage_is_required(self):
        switch=datetime(2027,1,1,5,tzinfo=timezone.utc)
        for store in (roster(),roster(shift()),roster(shift(start='2027-01-02',end='2027-01-05'))):
            for instant in (NOW,switch,switch+timedelta(hours=12)):
                self.assertEqual(coverage.coverage_alerts(store,at=instant,lookahead_hours=72),[])
        values={'Task Name':'Test outage'}
        self.assertIn('no on-call shift',coverage.assign_on_call(roster(shift()),'Florence',values,at=switch))
        self.assertEqual(values,{'Task Name':'Test outage'})

    def test_invalid_shifts_still_reported(self):
        for row,reason in ((shift(Email=''),'incomplete'),(shift(end='bad'),'invalid rotation')):
            alerts=coverage.coverage_alerts(roster(row),at=NOW)
            self.assertEqual(len(alerts),1)
            self.assertIn(reason,alerts[0][1])

    def test_gap_is_quiet_but_overlapping_shifts_still_warn(self):
        store=roster(shift(),shift('Columbia'),
                     shift(start='2027-01-01T00:01',end='2027-01-15'),
                     shift('Columbia',start='2026-12-31T23:59',end='2027-01-12'))
        pending=coverage.coverage_alerts(store,at=NOW)
        self.assertEqual(len(pending),1)
        self.assertTrue(any('Columbia' in s and 'overlapping' in s for _,s in pending))
        self.assertEqual(coverage.coverage_alerts(store,at=NOW,lookahead_hours=1),[])


class Release(TestCase):
    def setUp(self):
        self.old={'Status':'On hold','Task Name':'110 Fictional Rd','City':'Aiken',
                  'Portal Email Updated At':'2026-12-18T11:00:00Z'}
        self.item={'type':'Standard','address':'110 Fictional Rd','city':'Aiken'}
        self.msg=dict(mail('Re: Job','Please proceed with work.'),conversationId='shared')

    def test_legacy_release_requires_current_authority(self):
        copied=deepcopy(self.old)
        check=coverage.release_notice
        self.assertTrue(check(self.msg,self.old,self.item,same_thread=True))
        self.assertEqual(copied,self.old)
        self.assertFalse(check(self.msg,self.old,self.item,same_thread=False))
        for text in ['If the permit arrives please proceed.','Please proceed?','Please do not proceed.',
                     'Next week.\nFrom: Team\nPlease proceed.','This is still pending.','Hold off.']:
            self.assertFalse(check(dict(self.msg,body={'content':text}),self.old,self.item,same_thread=True))
        for changes in [{'toRecipients':[]},{'receivedDateTime':self.old['Portal Email Updated At']},
                        {'from':{'emailAddress':{'address':'fake@example.invalid'}}}]:
            self.assertFalse(check(dict(self.msg,**changes),self.old,self.item,same_thread=True))
        for changes in [{'Status':'Complete'},{'Status':'Assigned'},{'City':'Other'},{'Task Name':'22 Other Ln'}]:
            self.assertFalse(check(self.msg,dict(self.old,**changes),self.item,same_thread=True))

    def test_matching_funding_form_reaches_office_without_releasing(self):
        self.old['Portal Hold Reason']='Awaiting funding approval and the NTP.'
        self.msg['body']['content']='Attached NTP.'
        files=[{'name':'NTP.pdf'}]
        linked=('Columbia',1,{},self.old)
        self.assertFalse(coverage.release_notice(self.msg,self.old,self.item,same_thread=True))
        self.assertTrue(coverage.funding_evidence(self.msg,linked,order(),files))
        self.item['_funding_evidence']=True
        self.assertIn('NTP',coverage.release_notice(self.msg,self.old,self.item,same_thread=True))
        self.assertEqual(self.old['Status'],'On hold')
        for docs in [[],order(address='22 Wrong Rd'),order(city='Florence'),order()+order(),
                     [(name,text.replace('Graycliff Enterprise','Other Vendor')) for name,text in order()]]:
            self.assertFalse(coverage.funding_evidence(self.msg,linked,docs,files))
        self.assertFalse(coverage.funding_evidence(self.msg,linked,order(),[]))
        self.msg['body']['content']='Cancelled.'
        self.assertFalse(coverage.release_notice(self.msg,self.old,self.item,same_thread=True))
