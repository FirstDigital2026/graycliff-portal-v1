"""Offline request parsing at the live message boundary. Synthetic mail only."""
import unittest
from html import escape
from unittest.mock import Mock, patch

import operations_intake as op
import intake_assignment as assignments
from test_assignment_evidence import mail, order


class AssignmentPressure(unittest.TestCase):
    def recognize(self, msg, docs=()):
        store = Mock()
        store.get_sheet.return_value = {'rows': [], 'columns': []}
        with patch.object(op.graph, '_candidate_document_texts', return_value=docs):
            return op.message_item(store, msg, [])

    def test_multiline_jobs_and_units(self):
        for site, address, city in [
            ('50 Example Rd.\nFlorence SC', '50 Example Rd', 'Florence'),
            ('50 Example Rd,\nUnit 4B,\nFlorence, SC 29501', '50 Example Rd Unit 4B', 'Florence'),
            ('50 Example Rd\nCity: Florence\nState: SC', '50 Example Rd', 'Florence'),
            ('50 Example Rd #4B\nCity/State/Zip: Florence SC 29501', '50 Example Rd #4B', 'Florence'),
            ('50 Example Rd Suite 2 West Columbia SC', '50 Example Rd Suite 2', 'West Columbia'),
            ('50 US Hwy 123, Florence SC', '50 US Hwy 123', 'Florence'),
            ('50 SC-123, Florence SC', '50 SC-123', 'Florence'),
            ('50 Example Rd A Florence SC', '50 Example Rd A', 'Florence'),
            ('50 Example Trl\nAPT #5\nLake City South Carolina', '50 Example Trl APT #5', 'Lake City'),
            ('<div>50 Example Lane</div><div>Florence,&nbsp;SC</div>', '50 Example Lane', 'Florence'),
        ]:
            with self.subTest(site=site):
                msg = mail('Today', 'Please repair the MST.\nPRISM ID #: 7999721\nJob Address: '+site)
                item = self.recognize(msg)
                self.assertEqual((item['address'], item['city'], item['pid']), (address, city, '7999721'))

    def test_forward_cannot_overrule_current_stop_or_direct_site(self):
        forward = ('\nFrom: team@spectrum.com\nTo: team@graycliffent.com\nSubject: Repair\n'
                   'Please repair MST at 55 Fake Rd, Florence SC')
        self.assertEqual(self.recognize(mail('FW: Work',forward))['address'], '55 Fake Rd')
        for change in ('No need to dispatch.', 'Already fixed.', 'No work required.',
                       'Please do not proceed.', 'Service back up.', 'Was this taken care of?',
                       'Disregard.', 'Use 44 Other Loop, Aiken SC.', 'Customer is back online.'):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.recognize(mail('FW: Work', change+forward))
        with self.assertRaises(ValueError):
            self.recognize(mail('FW: Work',forward.replace('Subject: Repair','Subject: Cancelled')))
        self.assertEqual(self.recognize(mail('FW: Work',forward+'\nSend photos when completed.'))['address'],
                         '55 Fake Rd')

    def test_no_work_from_quotes_signatures_or_ambiguous_sites(self):
        request = 'Please repair this MST.\nPID 7999721\n'
        site = '55 Fake Rd\nFlorence SC'
        for body in ('<blockquote>'+request+site+'</blockquote>', request+'Best regards,\n'+site,
                     request+'Office address: '+site, request+'Sent from my iPhone\n'+site,
                     request+site+'\n22 Second Trail, Columbia SC', request+site+'\nPID #: 7999722',
                     request+'55 Fake Rd Unit 2 Florence SC\n55 Fake Rd Unit 3 Florence SC',
                     request+'55 Fake Rd near Florence SC', request+'55 Fake Rd\nFlorence NC',
                     request+site+'\nLumos', request+site+'\nAlready completed.'):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.recognize(mail('Work', body))

    def test_column_aligned_form_variants(self):
        base = order()[0][1].replace('PRISM ID: 7999800    Work Order #:', 'PRISM ID: 7999800\nWork Order No.:')
        base = base.replace('Vendor Name:', 'Vendor  Name :').replace('Issued By:', 'Issued By :')
        msg = mail('Dispatch', 'See attached.')
        for second_line, expected in [('Aiken SC 29803', '110 Fictional Rd'),
                                      ('Aiken\n'+' '*34+'SC 29803', '110 Fictional Rd'),
                                      ('Unit 7B\n'+' '*34+'Aiken SC 29803-1111', '110 Fictional Rd Unit 7B')]:
            with self.subTest(address=second_line):
                text = base.replace('Aiken, SC 29803',second_line).replace('\n','\r\n')
                item = self.recognize(msg, [('NTP.pdf',text)])
                self.assertEqual((item['address'], item['city'], item['pid'], item['wo'], item['ntp_due']),
                                 (expected, 'Aiken', '7999800', '3999901', '2027-01-02'))
        for text in (base.replace('Graycliff Enterprise','Other Vendor'),base.replace('Aiken, SC','Aiken, NC'),
                     base.replace('Job Address','Job Account'),base.replace('Issued By','Requested')):
            with self.subTest(document=text), self.assertRaises(ValueError):
                self.recognize(msg,[('NTP.pdf',text)])
        with self.assertRaisesRegex(ValueError, 'Multiple work orders'):
            self.recognize(msg, order()+[('Second.pdf',base.replace('7999800','7999801'))])

    def test_site_and_id_still_come_from_matching_map(self):
        msg = mail('Today', 'Please repair this MST.\nPID 7999721\n55 Fake Rd\nFlorence SC')
        item = self.recognize(msg,[('Map.pdf', 'PID: 7999721\nJob Address: 57 Real Road, Aiken SC')])
        self.assertEqual((item['address'], item['city'], item['market']), ('57 Real Road', 'Aiken', 'Columbia'))

    def test_prior_order_attached_to_nonassignment(self):
        for note in ('FYI', 'Work complete', 'Request a quote', 'Billing', 'No need to dispatch.'):
            with self.subTest(note=note), self.assertRaises(ValueError):
                self.recognize(mail('Work', note), order())

    def light_forward(self, request):
        title = 'No Light 2Z99E'
        header = ('Office: 88 Other Rd, Aiken SC 29803\nFrom: Coordinator <desk@spectrum.com>\n'
                  'To: desk@graycliffent.com\nSubject: '+title+'\n')
        msg = mail('FW: [EXTERNAL] '+title,'')
        msg['body'] = {'contentType':'html',
                       'content':''.join('<div>'+escape(x)+'</div>' for x in (header+request).splitlines())}
        return msg

    def test_unverified_light_fallback_requires_active_source_and_one_site(self):
        item = {'type':'Outage','address':'101 Example Rd'}
        site = '101 Example Rd, Florence SC 29501.'
        request = 'Please send a splicer to '+site+'\nPID: 7999900'
        for text in (request+'\nPID: 7999901', 'Please send a splicer.\nBest regards,\n'+site,
                     'Please dispatch.\nFrom: older@spectrum.com\nSubject: Another job\n'+site,
                     'No need to dispatch.\n'+request, 'Please send a splicer to 1'+site):
            with self.subTest(text=text),self.assertRaises(ValueError):
                assignments.validate_new_light_forward(self.light_forward(text),item)
        for field in ('sender','from'):
            msg = self.light_forward(request)
            msg[field] = {'emailAddress':{'address':'other@example.invalid'}}
            with self.assertRaises(ValueError):
                assignments.validate_new_light_forward(msg,item)
        assignments.validate_new_light_forward(self.light_forward(request+'\nPID: 7999900'),item)
        assignments.validate_new_light_forward(self.light_forward('Please send a splicer to '+site),item)

    def test_light_guard_respects_verified_sources_and_office_decisions(self):
        msg = self.light_forward('See field report below.')
        for evidence in ({'_review_target':''},{'_body_dispatch':True,'_defer_on_call':True},
                         {'_verified_work_order':True},{'printed_identifiers':{'address':'101 Example Rd'}}):
            assignments.validate_new_light_forward(msg,dict(evidence,type='Outage',address='101 Example Rd'))
        assignments.validate_new_light_forward(dict(msg,subject='FW: Downed cable'),{'type':'Outage'})

    def test_old_customer_header_cannot_qualify_direct_request_without_pid(self):
        request = 'Please send a splicer to 55 Example Rd, Florence SC 29501.'
        old = '\nFrom: desk@spectrum.com\nSubject: Earlier job\nPID: 7999888'
        with self.assertRaises(ValueError):
            self.recognize(mail('Work',request+old))
        item = self.recognize(mail('Spectrum work',request+old))
        self.assertEqual((item['address'],item['pid']),('55 Example Rd',''))


if __name__ == '__main__':
    unittest.main()
