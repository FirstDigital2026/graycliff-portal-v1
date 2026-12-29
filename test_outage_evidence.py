"""Offline synthetic checks for forwarded outage dispatches. No mailbox access."""
from html import escape
import unittest
from unittest.mock import Mock, patch

import intake_outage_evidence as outages
import operations_intake as op
from test_assignment_evidence import mail, order

LIGHT = 'No Light 2Z77E'
REPORT = ('Node: 2Z77E, acct# 8300000000001100\n'
          'Address: 77 Example Rd, Florence, SC 29501\nComments: only one active port.')
REQUEST = 'Please engage a splicer to the below address and activate a second port.'
SIG = '\nExample Person | Construction Coordinator III\n101 Office St | Aiken, SC 29803'


def forward(request=REQUEST, report=REPORT, title=LIGHT, *, outer='', routing='', html=False, relay=''):
    text = outer+'\n'
    if relay:
        text += ('From: desk@graycliffent.com\nTo: relay@firstdigitalsc.com\nSubject: FW: '+title+'\n'
                 +relay+'\nGet Outlook for iOS\n')
    text += ('From: Example <dispatch@spectrum.com>\nTo: desk@graycliffent.com\n'+routing+
             'Subject: [EXTERNAL] Re: '+title+'\n'+request+SIG)
    if report:
        text += '\nFrom: field@charter.com\nSubject: '+title+'\n'+report
    msg = mail('FW: [EXTERNAL] '+title,text)
    msg['from'] = {'emailAddress':{'address':'desk@graycliffent.com'}}
    if relay:
        msg['sender'] = msg['from'] = {'emailAddress':{'address':'relay@firstdigitalsc.com'}}
    if html:
        msg['body'] = {'contentType':'html','content':''.join('<div>'+escape(x)+'</div>' for x in text.splitlines())}
    return msg


class OutageEvidence(unittest.TestCase):
    def recognize(self, msg, documents=(), attachments=()):
        store = Mock()
        store.get_sheet.return_value = {'rows': [], 'columns': []}
        with patch.object(op.graph, '_candidate_document_texts',return_value=documents):
            return op.message_item(store, msg, attachments)

    def test_same_node_account_report_and_scoped_project(self):
        for html in (True,False):
            msg = forward(report=REPORT+' Per PID 7999111, address is immediately serviceable.',html=html)
            item = self.recognize(msg)
            self.assertEqual((item['address'],item['city'],item['pid'],item['wo'],item['type']),
                             ('77 Example Rd','Florence','7999111','','Outage'))
            self.assertIn('email_deadline',item)
        item = self.recognize(forward(report=REPORT+' Previous PID 7999111. WO 123455644324111.'))
        self.assertEqual((item['pid'],item['wo']),('',''))

    def test_flattened_survey_has_no_phantom_cross_street(self):
        table = ("Please roll a splicer to 77 Example Rd, Florence, SC 29501.\n"
                 "Survey Info PRISM ID: 7999111 Address: 77 Example Rd City/State/Zip: Florence, SC 29501 "
                 "Total Project Cost: 0 Cross Street: Input Date: 10/10/26\n"
                 "Example Person, Construction Coordinator 555-555-0100\n198 Business Rd, Aiken, SC")
        item = self.recognize(forward(table,html=True))
        self.assertEqual((item['address'],item['city'],item['pid']),("77 Example Rd","Florence","7999111"))
        with self.assertRaises(ValueError):
            self.recognize(forward(table.replace('Input Date:', '15 Another Rd, Aiken, SC Input Date:'),html=True))

    def test_outer_table_loses_its_separator_in_outlook(self):
        for html in (True, False):
            for company in ("Graycliff Enterprise Solutions, LLC", "Communications & Broadband Services"):
                footer = "Example Person Field Supervisor "+company+"\n301 Office Road, Aiken, SC Office: 555"
                item = self.recognize(forward(outer=footer,html=html))
                self.assertEqual((item['address'],item['city']),("77 Example Rd","Florence"))
                with self.assertRaises(ValueError):
                    self.recognize(forward(outer="Please roll to 11 Another Rd, Aiken, SC.\n"+footer,html=html))

    def test_signature_is_not_a_dispatch_or_a_second_site(self):
        item = self.recognize(forward('Please roll a splicer to 77 Example Road Florence 29501.\n'
                                      'Send photos once completed.\nPID for billing - 7999111'))
        self.assertEqual((item['address'],item['city'],item['pid']),('77 Example Road','Florence','7999111'))
        self.assertFalse(op.formats.resolved_incident(item['_incident_check_body']))
        for tail in (SIG,'\nOffice: 77 Example Rd, Florence SC','\nRegards,\n77 Example Rd, Florence SC',
                     '\nA Person\n77 Example Rd, Florence, SC 29501'):
            with self.subTest(tail=tail):
                self.assertIsNone(outages.forwarded_outage(forward('Please send a splicer.'+tail,''),[],[]))

    def test_closed_conditional_and_conflicting_requests(self):
        for change in ('Disregard.', 'No action needed.', 'Service restored.', 'Already handled.',
                       'On hold.', 'Cancelled.', 'If approved,', 'Do not dispatch.', 'FYI',
                       'Waiting on approval.', 'If the bill is approved,', 'If we have coverage,',
                       'The tech has fixed this.', 'Job finished.', 'Closed.', 'Service is up.',
                       'Stand by.', 'Hold.', 'Not yet approved.', 'This is a duplicate.'):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.recognize(forward(change+' '+REQUEST))
        for message in (forward(outer='Stand down.'), forward(report=REPORT+'\nOutage resolved.'),
                        forward(REQUEST+'\nPID: 7999111\nPID: 7999222'),
                        forward(REQUEST+'\nAddress: 79 Example Rd, Florence SC'),
                        forward(report=REPORT+'\nAddress: 88 Other Ln, Columbia SC 29201'),
                        forward(report=REPORT.replace('2Z77E','2Z78E')),
                        forward(report=REPORT+'\nAccount: 8300000000001101')):
            with self.subTest(message=message),self.assertRaises(ValueError):
                self.recognize(message)

    def test_missing_scope_wrong_headers_and_stale_quotes(self):
        for before,after in [('dispatch@spectrum.com','dispatch@spectrum.com.other.test'),
                             ('desk@graycliffent.com','other@graycliffent.com'),
                             ('field@charter.com','field@example.invalid'),
                             ('Subject: '+LIGHT,'Subject: Previous job'),
                             ('acct#',''),('Node: 2Z77E','Other'),
                             ('Address:','Contact:')]:
            msg = forward()
            msg['body']['content'] = msg['body']['content'].replace(before,after)
            with self.subTest(change=after):
                self.assertIsNone(outages.forwarded_outage(msg,[],[]))
        msg = forward()
        for untrusted in (dict(msg,toRecipients=[]),dict(msg,subject='Re: '+LIGHT),
                          dict(msg,sender={'emailAddress':{'address':'staff@example.invalid'}})):
            self.assertIsNone(outages.forwarded_outage(untrusted,[],[]))
        self.assertIsNone(outages.forwarded_outage(msg,[],order()))

    def test_contemporaneous_map_outranks_old_project(self):
        msg = forward(REQUEST+'\nPID: 7999111')
        item = self.recognize(msg,[('Map.pdf','Job Address: 77 Example Rd, Florence SC\nPID: 7999444')])
        self.assertEqual(item['pid'],'7999444')
        with self.assertRaises(ValueError):
            self.recognize(msg,[('Map.pdf','Job Address: 80 Elsewhere St, Columbia SC\nPID: 7999111')])

    def test_historical_build_is_not_the_current_job(self):
        text = ('Please investigate this no light. Your team had a project, PID 7999111, for '
                '66 New St in Effingham that was completed on 1/4/26. Please resolve this now.')
        msg = forward(text,'')
        old = [{'name':'7999111_66 New St_asbuilt.pdf'}]
        item = self.recognize(msg,attachments=old)
        self.assertEqual((item['address'],item['city'],item['pid']),('66 New St','Effingham',''))
        with self.assertRaises(ValueError):
            self.recognize(msg)
        with self.assertRaises(ValueError):
            self.recognize(forward(text+' Outage resolved.',''),attachments=old)

    def test_hfc_crossing_and_fractional_house_numbers(self):
        item = self.recognize(forward('Please have a splicer start rolling towards E Sample Dr and Test Way in Florence.',
                                      '', '2Z121 HFC Node no light'))
        self.assertEqual((item['address'],item['pid']),('E Sample Dr and Test Way',''))
        site = '45 1/2 Sample Rd, Lake City, SC 29560'
        item = self.recognize(forward('Please send a splicer to '+site+' PID 7999111','',LIGHT+' '+site))
        self.assertEqual((item['address'],item['pid']),('45 1/2 Sample Rd','7999111'))

    def test_unit_across_state_line_requires_dispatch_area(self):
        title = 'Maintenance issues, 66 X Way Rd Unit B SB, Gibson NC, 28343, Node: 2Z77E'
        text = 'Please engage a splicer to resolve this low light.'
        msg = forward(text,'',title,routing='Cc: DL-FLORENCE-\nCONSTRUCTION@charter.com\n')
        item = self.recognize(msg)
        self.assertEqual((item['address'],item['market']),('66 X Way Rd Unit B SB','Florence'))
        self.assertIsNone(outages.forwarded_outage(forward(text,'',title),[],[]))

    def test_mst_street_suffix_requires_corroborating_node_map(self):
        msg = forward('Sending this one over to you. Missing the MST. Please update once completed.\n'
                      '55 Sample Dr., Florence SC. 2Z77E','','No MSTs 2Z77E 55 Sample Rd')
        for docs in ([],[('FWM.pdf','2Z78E_A\n55\nSample Dr')],[('FWM.pdf','2Z77E_A\n44\nSample Dr')]):
            with self.assertRaises(ValueError):
                self.recognize(msg,docs)
        item = self.recognize(msg,[('FWM.pdf','2Z77E_A\n55\nSample Dr')])
        self.assertEqual(item['address'],'55 Sample Dr')

    def test_only_a_transparent_internal_relay(self):
        msg = forward(report=REPORT.replace('77 Example Rd','25 State Highway 41 W').replace('Florence','Ridgeway'),
                      relay='Please roll on this one.')
        item = self.recognize(msg)
        self.assertEqual((item['address'],item['market']),('25 State Highway 41 W','Columbia'))
        self.assertTrue(item['_defer_on_call'])
        for before,after in [('To: relay@','To: other@'),('desk@graycliffent.com','desk@invalid.test'),
                             ('Please roll on this one.', 'See below.'),('From: desk','Do not send.\nFrom: desk')]:
            changed = dict(msg,body={'content':msg['body']['content'].replace(before,after)})
            with self.subTest(change=after):
                self.assertIsNone(outages.forwarded_outage(changed,[],[]))
        changed = dict(msg,sender={'emailAddress':{'address':'other@firstdigitalsc.com'}})
        self.assertIsNone(outages.forwarded_outage(changed,[],[]))

    def test_missing_city_does_not_come_from_the_signature(self):
        request = 'Can you get a splicer over to this no light? We need to get this resolved.'
        msg = forward(request,'',LIGHT+' 55 Example St')
        self.assertIsNone(outages.forwarded_outage(msg,[],[]))

    def test_business_repair_and_cut_mst_require_two_sources(self):
        msg = forward('Please send splice and underground crew to repair temp fiber.',
                      '', 'Business Ticket [EGT-99999991] assigned, 55 Example Rd, Columbia SC 29201',
                      relay='Need a splicer on this.')
        self.assertEqual(self.recognize(msg)['address'],'55 Example Rd')
        msg = forward('MST cut at 2Z77E - 88 Sample Rd. Barnwell SC.',
                      '', 'Request map location 8300000000001100',
                      relay='Please roll a splicer and send light levels once completed.')
        self.assertEqual(self.recognize(msg)['address'],'88 Sample Rd')
        msg['body']['content'] = msg['body']['content'].replace('MST cut','Map')
        self.assertIsNone(outages.forwarded_outage(msg,[],[]))

    def test_crew_request_and_corresponding_maintenance_survey(self):
        title = '58 Sample Rd, Florence, SC 29501 main line cut 2Z77E'
        report = ('Can we get crews headed this way?\nPRISM ID:| 7999888\n'
                  'Construction Type:| Plant Maintenance| Address:| 58 SAMPLE RD\n'
                  'City/State/Zip:| FLORENCE, SC 29501')
        item = self.recognize(forward('+Dispatcher',report,title))
        self.assertEqual((item['address'],item['pid']),('58 Sample Rd','7999888'))
        for stale in (report.replace('58 SAMPLE','59 SAMPLE'),report.replace('7999888','')):
            self.assertIsNone(outages.forwarded_outage(forward('+Dispatcher',stale,title),[],[]))


if __name__=='__main__':
    unittest.main()
