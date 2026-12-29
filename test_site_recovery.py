"""Synthetic mail and mock Graph responses for repeat-site verification."""
import unittest
from unittest.mock import patch
from html import escape

import intake_site_recovery as recovery
from test_assignment_evidence import mail, order

TITLE = 'No light 87 Example Star Ln 2Z70E'
REQUEST = ('Please dispatch a crew to investigate a repeat no light at the same address. '
           'The attached service ticket covers the previous visit.')
FIELD = '8300000000011111\n87 Example Star Lane Florence SC 29501\nNo light on a TC.'
FILE = {'id':'attachment+1=', '@odata.type':'#microsoft.graph.itemAttachment',
        'name':'Re: Maintenance','contentType':'message/rfc822','size':56000}


def current(request=REQUEST, subject=TITLE, note=''):
    text = (note+'\nGet Outlook for iOS\nFrom: Crew <coordinator@spectrum.com>\n'
            'To: operator@graycliffent.com\nSubject: '+subject+'\n'+request+
            '\nThank you,\n71 Office Rd, Aiken SC')
    return dict(mail('FW: [EXTERNAL] FW: '+subject,text), id='message+A=')


def history(text=FIELD, address='field@spectrum.com'):
    return {'@odata.type':'#microsoft.graph.message','subject':'RE: Maintenance',
            'from':{'emailAddress':{'address':address}},'sentDateTime':'2026-09-22T13:00:00Z',
            'body':{'content':text,'contentType':'text'}}


def recover(item, message=None, docs=()):
    return recovery.recover_outage(message or current(),[dict(FILE,item=item)],docs)


class SiteRecovery(unittest.TestCase):
    def test_targeted_read_and_repeat_site_only(self):
        prior = history(FIELD+'\nPrior PID: 7999101\nWO: 3876543\nCompleted last month.')
        files = [FILE, {'isInline':True,'name':'logo.jpg'}]
        msg = current()
        with patch.object(recovery.graph,'_request',return_value=dict(FILE,item=prior)) as get:
            hydrated = recovery.hydrate('test',msg,files)
            item = recovery.recover_outage(msg,hydrated,[])
            self.assertIs(recovery.hydrate('test',msg,hydrated),hydrated)
        get.assert_called_once()
        method,url = get.call_args.args
        self.assertEqual(method,'GET')
        self.assertIn('/messages/message%2BA%3D/attachments/attachment%2B1%3D?',url)
        self.assertTrue(url.endswith('?$expand=microsoft.graph.itemattachment/item'))
        self.assertNotIn('item',FILE)
        self.assertEqual((item['address'],item['city'],item['market'],item['type']),
                         ('87 Example Star Ln','Florence','Florence','Outage'))
        self.assertEqual((item['pid'],item['wo']),('',''))
        self.assertNotIn('7999101',item['body'])

    def test_forwarded_account_report_in_html(self):
        text = ('Forwarded prior repair\nFrom: Team <dispatch@charter.com>\nSent: Tuesday\n'
                'Subject: Maintenance\n'+FIELD+'\nThank you,\n82 Office Dr, Aiken SC 29801')
        item = history(address='supervisor@graycliffent.com')
        item['body']={'contentType':'html','content':''.join('<div>'+escape(t)+'</div>' for t in text.splitlines())}
        self.assertEqual(recover(item)['city'],'Florence')
        self.assertIsNone(recover(history(text,address='relay@firstdigitalsc.com')))
        second = text+'\nFrom: crew@spectrum.com\nSubject: Maintenance\n'+FIELD
        self.assertEqual(recover(history(second,address='relay@firstdigitalsc.com'))['city'],'Florence')

    def test_untrusted_or_unneeded_messages_never_read(self):
        msg = current()
        changes = [current(note='Stand down.'), current(note='Please disregard this.'),
                   current(note='Awaiting approval.'), current(note='Use 84 Other St, Columbia SC.'),
                   current(REQUEST+' Service restored.'), current(REQUEST+' PID: 7999111.'),
                   current(REQUEST+' Node 2Z71E.'), current('Please roll a splicer.'),
                   current(subject=TITLE.replace(' Ln ', ' Ln, Florence SC ')),dict(msg,toRecipients=[]),
                   dict(msg,subject='RE: '+TITLE),dict(msg,sender={'emailAddress':{'address':'other@test.invalid'}})]
        with patch.object(recovery.graph,'_request') as get:
            for m in changes:
                with self.subTest(message=m):
                    self.assertEqual(recovery.hydrate('test',m,[FILE]),[FILE])
                    self.assertIsNone(recover(history(),m))
            for files in ([],[FILE,FILE],[dict(FILE,size=990000)],[dict(FILE,isInline=True)],
                          [dict(FILE,contentType='application/pdf')],[dict(FILE,id='')]):
                self.assertEqual(recovery.hydrate('test',msg,files),files)
            get.assert_not_called()

    def test_mismatched_graph_response_fails_closed(self):
        for changes in ({'id':'other'},{'isInline':True},{'size':500},
                        {'@odata.type':'#microsoft.graph.fileAttachment'},{'item':None}):
            data = dict(dict(FILE,item=history()),**changes)
            with patch.object(recovery.graph,'_request',return_value=data), self.assertRaises(recovery.graph.GraphImportError):
                recovery.hydrate('test',current(),[FILE])

    def test_incomplete_or_competing_report_cannot_supply_city(self):
        for text in (FIELD.replace('87 Example', '88 Example'),FIELD.replace('SC 29501','NC 29501'),
                     FIELD.replace(' 29501',''),FIELD.replace('8300000000011111',''),
                     FIELD.replace('No light','No fault'),FIELD+'\n2Z72E',FIELD+'\nLumos',
                     FIELD+'\n'+FIELD.replace('Florence','Dillon'), FIELD+'\n'+FIELD.replace('29501','29502'),
                     FIELD+'\n'+FIELD.replace('1111','2222'),FIELD+'\nAddress: 55 Different Rd, Elsewhere SC',
                     FIELD+'\n12 Another Ln, Aiken SC 29801'):
            with self.subTest(text=text):
                self.assertIsNone(recover(history(text)))
        for item in (history(address='field@spectrum.com.example.invalid'),dict(history(),isDraft=True),
                     dict(history(),sentDateTime='2027-01-01T00:00:00Z'),
                     dict(history(),sender={'emailAddress':{'address':'other@charter.com'}})):
            self.assertIsNone(recover(item))

    def test_current_work_order_and_map_protections(self):
        self.assertIsNone(recover(history(),docs=order()))
        with self.assertRaises(ValueError):
            recover(history(),docs=[('Map.pdf','Job Address: 89 Example Star Ln, Florence SC')])
        item = recover(history(),docs=[('Map.pdf','Job Address: 87 Example Star Ln, Florence SC\nPID: 7999222')])
        self.assertEqual(item['pid'],'7999222')


if __name__=='__main__':
    unittest.main()
