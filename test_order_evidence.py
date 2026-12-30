"""Offline regressions for work-order forms and Spectrum permit handoffs."""
import unittest
from unittest.mock import patch

import operations_intake as op
from intake_order_evidence import issued_order
from test_assignment_evidence import mail, order


def form(city='Maxton', state='NC', street='110 Fictional Rd'):
    name, text = order(city, street)[0]
    return [(name, text.replace(', SC 29803', ', '+state+' 28300'))]


def forward(subject, request, direct=''):
    return mail('FW: '+subject, direct+'\nFrom: dispatch@spectrum.com\nTo: crew@graycliffent.com\n'
                'Subject: '+subject+'\n'+request)


class IssuedOrderTests(unittest.TestCase):
    def test_purchase_order_supplies_identity_for_an_unnumbered_forward(self):
        msg = forward('Subdivision splicing', 'Here is the job. This is for splicing only.',
                      'The due date for this one is 1.8.27')
        _, text = order('Graniteville', '42 Example Run')[0]
        text = text.replace('WORK ORDER', 'PURCHASE ORDER').replace(
            'Est. Completion: 01/02/2027', 'PO #: 4500099999\nEst. Completion: Jan 8, 2027').replace(
            '42 Example Run'.ljust(39)+'NAME\n'+' '*34+'Graniteville, SC 29803',
            '42 Example Run  Graniteville SC\n'+' '*34+'29803')
        documents = [('Purchase Order.pdf', text)]
        item = op.parse(msg, [], documents=documents)
        self.assertEqual((item['pid'], item['wo'], item['address'], item['market'], item['ntp_due']),
                         ('7999800', '3999901', '42 Example Run', 'Columbia', '2027-01-08'))
        existing = ('Columbia', 1, {'id': 2}, {'Portal Intake Key': 'older-source'})
        with patch.object(op, 'thread_match', return_value=None), patch.object(op, 'locate', return_value=existing):
            with self.assertRaisesRegex(op.GuardReview, 'already on an existing job'):
                op.save_job_row(None, msg, item, 'new-source', {}, None)
        reference = forward('Subdivision splicing', 'This is for reference only.', 'The due date is 1.8.27')
        self.assertIsNone(issued_order(reference, [], documents, 'Standard'))

    def test_authoritative_columns_and_state_specific_territory(self):
        message = forward('NTP for light push', 'Dispatch office at 80 Other Rd, Columbia, SC')
        for city, state, area in [('Maxton', 'NC', 'Florence'), ('Laurinburg', 'NC', 'Florence'),
                                  ('Rowland', 'NC', 'Florence'), ('Clio', 'SC', 'Florence'),
                                  ('Blenheim', 'SC', 'Florence'), ('Branchville', 'SC', 'Columbia')]:
            with self.subTest(city=city):
                result = op.parse(message, [], documents=form(city, state, '42 Hwy 101'))
                self.assertEqual((result['market'], result['city'], result['address']), (area, city, '42 Hwy 101'))
                self.assertEqual((result['pid'], result['wo'], result['ntp_due']), ('7999800', '3999901', '2027-01-02'))
                self.assertTrue(result['_ntp_confirmed'])
        for city, state in [('Maxton', 'SC'), ('Aiken', 'NC'), ('Unknown Florence', 'SC')]:
            self.assertIsNone(issued_order(message, [], form(city, state), 'Standard'))

    def test_internal_forward_requires_addressed_original(self):
        subject = 'NTP for new build'
        body = ('From: Coordinator <crew@graycliffent.com>\nTo: manager@firstdigitalsc.com\n'
                'Subject: '+subject+'\nPlease splice.')
        message = mail('FW: '+subject, body)
        message['from']['emailAddress']['address'] = 'manager@firstdigitalsc.com'
        self.assertEqual(issued_order(message, [], form(), 'Standard')['city'], 'Maxton')
        for changed in [body.replace('graycliffent.com', 'graycliffent.com.invalid'),
                        body.replace('firstdigitalsc.com', 'example.invalid'), body.replace(subject, 'Other work'),
                        'From: outside@example.invalid\n'+body, body.replace('Please splice.', 'Cancel this job.')]:
            self.assertIsNone(issued_order(dict(message, body={'content': changed}), [], form(), 'Standard'))
        message['sender'] = {'emailAddress': {'address': 'outside@example.invalid'}}
        self.assertIsNone(issued_order(message, [], form(), 'Standard'))

    def test_forward_of_named_site_in_existing_territory(self):
        subject = 'Build - 110 Fictional Rd, Darlington, SC'
        body = ('From: Dispatch <dispatch@spectrum.com>\nTo: intake@firstdigitalsc.com\n'
                'Subject: '+subject+'\nPlease complete the attached order.')
        message = mail('FW: '+subject, body)
        message['from']['emailAddress']['address'] = 'intake@firstdigitalsc.com'
        self.assertEqual(issued_order(message, [], form('Darlington', 'SC'), 'Standard')['city'], 'Darlington')
        self.assertIsNone(issued_order(message, [], form('Columbia', 'SC'), 'Standard'))

    def test_qualified_work_order_and_active_request_only(self):
        msg = mail('New NTP', 'Please proceed.')
        for kind in ('Project', 'Outage', 'CRQ'):
            self.assertIsNone(issued_order(msg, [], form(), kind))
        for words in ['On hold', 'Funding is not approved yet', 'FYI only', 'Do not proceed', 'Case audit']:
            self.assertIsNone(issued_order(mail('New NTP', words), [], form(), 'Standard'))
        self.assertIsNone(issued_order(dict(msg, toRecipients=[]), [], form(), 'Standard'))
        self.assertIsNone(issued_order(dict(msg, subject='Re: New NTP'), [], form(), 'Standard'))
        name, text = form()[0]
        for field in ('Graycliff Enterprise', 'Issued By:', 'Work Order Details:', 'Site Contact'):
            self.assertIsNone(issued_order(msg, [], [(name, text.replace(field, 'Other'))], 'Standard'))
        with self.assertRaisesRegex(ValueError, 'more than one site'):
            issued_order(msg, [], form()+form('Rowland'), 'Standard')
        with self.assertRaisesRegex(ValueError, 'Multiple work orders'):
            issued_order(msg, [], form()+[(name, text.replace('3999901', '3999902'))], 'Standard')
        with self.assertRaisesRegex(ValueError, 'conflict'):
            issued_order(mail('PID 7999899', 'Attached'), [], form(), 'Standard')
        with self.assertRaisesRegex(ValueError, 'different sites'):
            issued_order(mail('NTP for 20 Wrong St', 'Attached'), [], form(), 'Standard')

    def test_map_authority_and_disagreements(self):
        m = mail('NTP for new build', 'Attached.')
        plan = ('Marked map.pdf', 'PRISM ID: 7999800\nWO: 3999922\nSite Address: 45 New Rd, Rowland, NC')
        result = issued_order(m, [], form()+[plan], 'Standard')
        self.assertEqual((result['wo'], result['address'], result['city']), ('3999922', '45 New Rd', 'Rowland'))
        with self.assertRaisesRegex(ValueError, 'disagree'):
            issued_order(m, [], form()+[plan, ('Map B.pdf', 'PRISM ID: 7999800\nWO: 3999923')], 'Standard')

    def test_crq_context_preserved_without_inventing_appointment(self):
        title = 'PO Number for NTP 3999901 PRISM 7999800 Created/Revised.'
        request = forward(title, 'Attached is the WO.', 'This is ready for splicing. When do we set the CRQ?')
        result = op.parse(request, [], documents=form('Hamer', 'SC'))
        self.assertEqual(result['type'], 'CRQ')
        self.assertFalse(result.get('planned_date'))
        request = forward('PID 7999800', 'This is for the job with a scheduled CRQ on Tuesday.')
        self.assertEqual(op.parse(request, [], documents=form('Nichols', 'SC'))['type'], 'CRQ')

    def test_permit_ties_approved_location_to_scope_instead_of_billing_office(self):
        subject = '110 Fictional Rd - PID 7999800'
        words = ('We need a bore so the job can be placed on hold while the conduit is run. '
                 'Splicing has not been completed. We need to get this put-on hold ASAP.')
        title = 'Dillon SCDOT Permit Approval# EP99-12345 - 110 Fictional Rd.pdf'
        text = ('Permit No: EP99-12345\nLocation: Route Street Name\nDILLON SC 99\n'
                'Permittee: Spectrum Southeast\nCity: Columbia State: SC\nScope of Work: PID: 7999800')
        result = op.parse(forward(subject, words), [], documents=[(title, text)])
        self.assertEqual((result['address'], result['city'], result['market']), ('110 Fictional Rd', 'Dillon', 'Florence'))
        self.assertFalse(result.get('_ntp_confirmed'))
        for extra in (' This is on hold.', ' Stop. Do not proceed.', ' Funding not yet approved.'):
            self.assertIsNone(issued_order(forward(subject, words+extra), [], [(title, text)], 'Standard'))
        for changed in [text.replace('DILLON', 'CAMDEN'), text.replace('EP99', 'EP88'), text.replace('Spectrum', 'Example')]:
            self.assertIsNone(issued_order(forward(subject, words), [], [(title, changed)], 'Standard'))
        with self.assertRaisesRegex(ValueError, 'conflicts'):
            issued_order(forward(subject, words), [], [(title, text.replace('7999800', '7999801'))], 'Standard')

    def test_ready_splice_requires_both_site_references(self):
        subject = 'Fiber Line Extension - 110 Fictional Rd, Hartsville, SC'
        details = 'This is a fiber line extension for 110 Fictional Rd in Hartsville, SC.'
        request = 'This is ready for splicing.'
        result = op.parse(forward(subject, details, request), [], documents=[])
        self.assertEqual((result['city'], result['market'], result['pid']), ('Hartsville', 'Florence', ''))
        for changed in [details.replace('110', '112'), details.replace('Hartsville', 'Aiken'), 'See paperwork.']:
            self.assertIsNone(issued_order(forward(subject, changed, request), [], [], 'Standard'))
        self.assertIsNone(issued_order(forward(subject, details), [], [], 'Standard'))


if __name__ == '__main__':
    unittest.main()
