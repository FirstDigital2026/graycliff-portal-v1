import unittest
from unittest.mock import patch

import intake_direct as direct
import intake_direct_forms as forms
import graph_import as graph


def mail(subject, body):
    return dict(subject=subject, body={'content':body.replace('\n','<br>')},
                receivedDateTime='2026-05-05T17:10:00Z',
                _direct_request=direct._VERIFIED,
                **{'from':{'emailAddress':{'address':'dispatch@graycliffent.com'}}})


def quote(subject, text, to='dispatch@graycliffent.com'):
    return ('From: dispatcher@spectrum.com\nSent: Tuesday, May 5, 2026 12:00 PM\n'
            'To: Other <other@spectrum.com>;\n'+to+'\nSubject: '+subject+'\n\n'+text+'\n')


class DirectForms(unittest.TestCase):
    def setUp(self):
        self.subject = '8Z85E No Light at OLT'
        self.address = 'OLT location - 123 Sample Rd, Cheraw, SC'
        self.first = quote('RE: '+self.subject, 'Graycliff please send a splicer to this one.')
        self.second = quote(self.subject,self.address)
        self.start = 'FW: RE: '+self.subject

    def test_current_dispatch(self):
        m = mail(self.start,self.first+self.second)
        item = forms.recover(m,[],None)
        self.assertEqual((item['type'],item['market'],item['address']),('Outage','Florence','123 Sample Rd'))
        self.assertIsNone(forms.recover(m,[],dict(item,address='886 Example St')))
        m['_direct_request']=True
        self.assertIsNone(forms.recover(m,[],None))

    def test_outlook_formatting(self):
        m=mail(self.start,self.first+self.second)
        m['body']['content']='<head><style>p {margin:1px}</style></head>[cid:image01]<br>'+m['body']['content'].replace('Sent:','  Sent:  ').replace('Subject:', ' Subject: ')
        self.assertEqual(forms.recover(m,[],None)['address'],'123 Sample Rd')
        m['body']['content']='Cancel dispatch.<br>'+m['body']['content']
        self.assertIsNone(forms.recover(m,[],None))

    def test_named_signature_without_a_cover_note(self):
        m=mail(self.start,'Example Sender Manager/Project I\n'+self.first+self.second)
        self.assertIsNone(forms.recover(m,[],{}))
        m['from']['emailAddress']['name']='Example Sender'
        self.assertEqual(forms.recover(m,[],{})['type'],'Outage')
        m['body']['content']='Hold this.<br>'+m['body']['content']
        self.assertIsNone(forms.recover(m,[],{}))

    def test_corrective_visit_must_be_current_and_held(self):
        title='123 Sample Rd Splice Enclosure'
        update=quote(title,'Please replace the lid on this enclosure. Address is 123 Sample Rd.')
        old=quote('Previous visit','123 Sample Rd, Cheraw, SC, 29520')
        m=mail('FW: '+title,update+old)
        result=forms.recover(m,[],{})
        self.assertEqual((result['address'].lower(),result['city']),('123 sample rd','Cheraw'))
        self.assertTrue(result['_pending_order'])
        for bad in (update,update.replace('is 123','is 124')+old,update+old.replace('123','124'),
                    update.replace('Please','Canceled. Please')+old,update+old+old.replace('Cheraw','Dillon')):
            self.assertIsNone(forms.recover(mail('FW: '+title,bad),[],{}))

    def test_do_not_resurrect(self):
        for data in [self.first.replace('May 5','May 2')+self.second,
                     self.first+self.second.replace('8Z85E','5Y12E'),
                     self.first.replace('spectrum.com','example.org')+self.second,
                     self.first+self.second+'\nAddress: 456 Test St, Marion, SC',
                     self.first.replace('please send','received')+self.second,
                     'Already done.\n'+self.first+self.second,
                     'Status update only.\n'+self.first+self.second,
                     'Billed last week.\n'+self.first+self.second,
                     self.first+'This is on hold.\n'+self.second]:
            with self.subTest(data=data):
                self.assertIsNone(forms.recover(mail(self.start,data),[],None))

    def test_adding_requires_actual_work(self):
        subject = '4D93E 723 Example St, Rowland, NC 28000 No light'
        start = quote(subject,'Adding Graycliff.')
        m = mail('FW: '+subject,start)
        self.assertIsNone(forms.recover(m,[],None))
        m = mail('FW: '+subject,start+quote(subject,'Can you deploy a splitter?'))
        self.assertEqual(forms.recover(m,[],None)['market'],'Florence')

    def test_maintenance(self):
        start = quote('Maintenance','Would you please have this corrected?')
        original = quote('Maintenance','443 Sample Ave Marion SC 29000\nNo light. Anyone available to resolve?')
        m = mail('FW: Maintenance',start+original)
        self.assertEqual(forms.recover(m,[],None)['address'],'443 Sample Ave')

    def test_dated_push_for_tracking(self):
        subject = 'Push Light-123 Example Rd-PID:9876543'
        text = 'This is a push light with a TSD date of 5/8/26. Will send you NTP tomorrow.'
        item = dict(address='123 Example Rd',pid='9876543',type='Standard',market='',city='')
        files = [{'name':'Sample Splice Matrix.pdf'}]
        m = mail('FW: '+subject,quote(subject,text,'ntp-columbia@graycliffent.com'))
        got = forms.recover(m,files,item)
        self.assertTrue(got['_pending_order'])
        self.assertEqual(got['market'],'Columbia')
        self.assertIsNone(forms.recover(m,[],item))
        self.assertIsNone(forms.recover(m,files,dict(item,pid='9876544')))

    def test_future_construction_only(self):
        m = mail('9876543 722 Example Rd','Please stay in touch with Sam he will let you know when construction is completed.')
        doc = ('WORK ORDER\nPRISM ID: 9876543   Work Order #: 8765432\n'
               'Vendor Name: Graycliff Enterprise   Issued By: Coordinator\n'
               'Work Order Date: 05/05/2026    Est. Completion: 05/17/2026\n'
               'Job Address                   Site Contact\n722 Example Rd\nTrenton, SC 29000\n'
               'Work Order Details:\n')
        with patch.object(graph,'_candidate_document_texts',return_value=[('NTP.pdf',doc)]):
            got = forms.recover(m,[],None)
            self.assertTrue(got['_pending_order'])
            self.assertEqual(got['wo'],'8765432')
            self.assertIsNone(forms.recover(dict(m,subject='9876543 721 Other Rd'),[],None))
            self.assertIsNone(forms.recover(dict(m,body={'content':'Construction is completed.'}),[],None))
