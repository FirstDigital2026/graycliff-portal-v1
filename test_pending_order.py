"""Synthetic held-job handoffs. No writes, dispatches, replies or acceptances."""
import unittest

from intake_pending_order import pending_order
from test_assignment_evidence import mail, order


PLAN = ('1234567_AFTER_FIBER.pdf', 'Example Road\nFIBER EQUIPMENT\nFE1 EXAMPLE FTTX_CO_EXAMPLE')
FUNDING = ('Here is another light push for your team. It is in for funding but is not approved yet. '
           'I will send the NTP when it gets approved.')
HOLD = 'Here is another one. It is currently on hold until the site is released for entry.'
ASSIGN = 'Your team has been assigned the permitting. Please submit for the required permits.'


def handoff(title='Another light push 123 Example Rd Marston NC', body=FUNDING, direct=''):
    message = mail('FW: [EXTERNAL] '+title, direct+'\nFrom: Order desk <dispatch@spectrum.com>\n'
                   'To: Agent <agent@graycliffent.com>\nSubject: [EXTERNAL] '+title+'\n'+body)
    message['from']['emailAddress']['name'] = 'Casey Example'
    return message


def issued():
    return handoff('PID 7999800 - 110 S Fictional Rd, Aiken, SC 29803', ASSIGN, HOLD)


def detect(message, docs=(PLAN,), category='Standard'):
    return pending_order(message, [{'name': name} for name, _ in docs], docs, category)


class PendingOrders(unittest.TestCase):
    def test_issue_held_by_coordinator_needs_matching_assigned_form(self):
        docs = order(address='110 South Fictional Road')
        result = detect(issued(), docs)
        self.assertTrue(result['_pending_order'])
        self.assertEqual((result['market'], result['city']), ('Columbia', 'Aiken'))
        self.assertEqual((result['pid'], result['wo']), ('7999800', '3999901'))
        self.assertEqual(result['printed_identifiers'], {'pid': '7999800', 'wo': '3999901'})
        for key in ('_ntp_confirmed', 'planned_date', 'work_shift', 'ntp_due'):
            self.assertFalse(result.get(key))
        name, form = docs[0]
        for wrong in [[], order(city='Hartsville'), order(address='111 South Fictional Rd'),
                      [(name, form.replace('Graycliff Enterprise', 'Other vendor'))],
                      [(name, form.replace('7999800', '7999900'))],
                      docs+[(name, form.replace('3999901', '3999902'))]]:
            with self.assertRaisesRegex(ValueError, 'Pending assignment'):
                detect(issued(), wrong)

    def test_unfunded_assignment_must_not_infer_identifiers(self):
        for title, wording, filename in [
            ('Another light push 123 Example Rd Marston NC', FUNDING, '1234567_AFTER_FIBER.pdf'),
            ('123 Example Rd. Marston, NC', 'Here is a new work order. '
             'Funding is pending approval. NTP will follow once approved.', '1234567_7123456_FWM.pdf'),
        ]:
            with self.subTest(title=title):
                result = detect(handoff(title, wording), [(filename, PLAN[1])])
                self.assertEqual((result['address'], result['city'], result['market']), ('123 Example Rd', 'Marston', 'Florence'))
                self.assertTrue(result['_pending_order'])
                self.assertEqual((result['pid'], result['wo'], result['printed_identifiers']), ('', '', {}))
                self.assertIn('funding', result['_pending_reason'])

    def test_decline_status_replies_and_nonassignments(self):
        for text in ['Funding pending. NTP will follow.', 'Will this be funded? NTP will follow.',
                     'Here is another light push. Please proceed.', 'Status only. No funding yet.']:
            self.assertIsNone(detect(handoff(body=text)))
        message = handoff()
        for changed in [dict(message, subject='Re: '+message['subject']), dict(message, subject='FW: Re: '+message['subject']),
                        dict(message, toRecipients=[]), dict(message, sender={'emailAddress': {'address': 'other@example.invalid'}})]:
            self.assertIsNone(detect(changed))
        for kind in ('CRQ', 'Outage', 'Project'):
            self.assertIsNone(detect(message, category=kind))
        for note in ['Cancel this assignment.', 'FYI', 'Duplicate, please ignore.', 'We already completed this.',
                     'Update only', 'Funding approved.', 'Status check', 'Attached is billing.', 'This is closed.']:
            with self.subTest(note=note), self.assertRaises(ValueError):
                detect(handoff(direct=note))
        self.assertIsNone(detect(handoff(body=ASSIGN, direct='This is still on hold.'), order()))
        self.assertIsNone(detect(handoff(body='Funding pending. NTP will follow.\nFrom: prior@spectrum.com\n'+FUNDING)))

    def test_signature_without_outlook_divider_does_not_hide_real_instructions(self):
        signature = ('| | Casey Example Field Supervisor II Graycliff Enterprise Solutions, LLC\n'
                     'Communications & Broadband Services\n21 Test Rd, Columbia, SC\nOffice: 555-0100')
        self.assertTrue(detect(handoff(direct=signature))['_pending_order'])
        self.assertTrue(detect(handoff(direct='---\n'+signature))['_pending_order'])
        for note in ['Do not proceed.', 'This was already completed.', 'Update only.', 'Please call me.']:
            with self.assertRaises(ValueError):
                detect(handoff(direct=note+'\n'+signature))

    def test_reject_unverified_location_or_missing_source(self):
        for changed in [[], [('1234567_AFTER_FIBER.pdf', PLAN[1].replace('Example Road', 'Elsewhere St'))],
                        [('invoice.pdf', PLAN[1])], [(PLAN[0], 'Example Road')],
                        [(PLAN[0], PLAN[1]+'\nSite Address: 111 Something St, Aiken, SC')]]:
            with self.assertRaisesRegex(ValueError, 'Pending assignment'):
                detect(handoff(), changed)
        message = handoff()
        for text in [message['body']['content'].replace('spectrum.com', 'spectrum.com.example.invalid'),
                     message['body']['content'].replace('agent@graycliffent.com', 'agent@example.invalid')]:
            self.assertIsNone(detect(dict(message, body={'content': text})))
        for title in ['123 Example Rd Marston SC', '123 Example Rd', 'Example Rd Marston NC',
                      '100 Other Ln and 123 Example Rd Marston NC']:
            with self.assertRaises(ValueError):
                detect(handoff(title=title))
        with self.assertRaises(ValueError):
            detect(dict(message, subject=message['subject'].replace('123', '125')))


if __name__ == '__main__':
    unittest.main()
