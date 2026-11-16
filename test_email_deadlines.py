import unittest
from email_deadlines import completion_deadline, deadline_values


class EmailDeadlineTests(unittest.TestCase):
    def message(self, **extra):
        return {'from': {'emailAddress': {'address': 'dispatch@graycliffent.com'}},
                'receivedDateTime': '2026-11-13T19:48:53Z', **extra}

    def test_explicit_splice_deadline_not_cable_arrival_or_five_days(self):
        text = 'This job has had the permit approved today and now has 5 days to be completed. The cable will be in today 11/13 and it will need to be spliced by EOD 11/17.\nThanks'
        self.assertEqual(completion_deadline(self.message(), text)['date'], '2026-11-17')

    def test_quoted_history_and_tentative_requests_do_not_change_dates(self):
        for text in ['Map attached.\nFrom: dispatch@graycliffent.com\nMust be completed by 11/17.',
                     'Could we complete this job by 11/17?',
                     'This does not need to be completed by 11/17.',
                     'Permit approved. Cable arrives 11/13. Five days to complete.']:
            self.assertEqual(completion_deadline(self.message(), text), {})

    def test_conflicting_deadlines_require_review(self):
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            completion_deadline(self.message(), 'Must be spliced by 11/17. Must be completed by 11/19.')

    def test_forwarded_office_copy_and_untrusted_sender(self):
        text = 'From: Dispatch <dispatch@graycliffent.com>\nSent: Friday November 13, 2026\nTo: Office\nSubject: Permit\n\nMust be spliced by EOD 11/17.\nFrom: older@graycliffent.com\nMust be spliced by 11/25.'
        office = self.message(**{'from': {'emailAddress': {'address': 'thomas.bramlette@firstdigitalsc.com'}}})
        self.assertEqual(completion_deadline(office, text)['date'], '2026-11-17')
        stranger = self.message(**{'from': {'emailAddress': {'address': 'stranger@example.com'}}})
        self.assertEqual(completion_deadline(stranger, text), {})

    def test_dates_use_message_year_and_roll_over_new_year(self):
        self.assertEqual(completion_deadline(self.message(), 'Please complete this job by November 17.')['date'], '2026-11-17')
        self.assertEqual(completion_deadline(self.message(receivedDateTime='2026-12-29T19:00:00Z'), 'Must be spliced by 1/3.')['date'], '2027-01-03')

    def test_buffer_provenance_and_existing_office_override(self):
        incoming = {'email_deadline': {'date': '2026-11-17', 'instruction': 'must be spliced by EOD 11/17'}}
        values = deadline_values(incoming, {'Portal Office Due Date': '2026-11-15'}, self.message(), 'source-key', True, 'Standard')
        self.assertEqual(values['Due Date'], '2026-11-16')
        self.assertEqual(values['Portal Email Due Source'], 'source-key')
        self.assertNotIn('Portal Office Due Date', values)
        self.assertNotIn('Portal NTP Due Date', values)
        self.assertEqual(deadline_values(incoming, {'Portal Email Due Updated At': '2026-11-14T19:00:00Z'}, self.message(), 'key', True, 'Standard'), {})
        for eligible, kind in [(False, 'Standard'), (True, 'CRQ'), (True, 'Outage')]:
            self.assertEqual(deadline_values(incoming, {}, self.message(), 'key', eligible, kind), {})


if __name__ == '__main__':
    unittest.main()
