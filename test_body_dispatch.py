import unittest
from unittest.mock import Mock, patch

import operations_intake as intake


def message(body, subject='Fw: [EXTERNAL] FW: Refer to construction',
            sender='supervisor@graycliffent.com', content_type='text'):
    return dict(subject=subject, body=dict(content=body, contentType=content_type),
                **{'from': {'emailAddress': {'address': sender}}})


def forwarded(request, author='dispatch@spectrum.com', recipient='supervisor@graycliffent.com'):
    return (f'Forwarded for intake\nFrom: Dispatch <{author}>\nSent: Sunday 08:39\n'
            f'To: Supervisor <{recipient}>\nSubject: [EXTERNAL] FW: Refer to construction\n\n'
            f'Graycliff,\n\n{request}\n\nThanks.\nFrom: Earlier <earlier@spectrum.com>\n'
            'Subject: Earlier thread\nBystander address: 44 Earlier Rd., Camden, SC.\n')


REQUEST = 'Please send splicer to replace this OTE in 2C17E 10 Sample Store Rd. Camden, SC.'


class BodyDispatchTests(unittest.TestCase):
    def test_current_forward_routed_as_repair(self):
        email = message(forwarded(REQUEST))
        with patch.object(intake, 'thread_match', return_value=None):
            result = intake.message_item(Mock(), email, [])
        self.assertEqual(('10 Sample Store Rd', 'Camden', 'Columbia', 'Standard'),
                         tuple(result[k] for k in ('address', 'city', 'market', 'type')))

    def test_html_forward_and_explicit_outage(self):
        from html import escape
        html = ''.join('<div>'+escape(line)+'</div>' for line in
                       forwarded('Outage. '+REQUEST).splitlines())
        result = intake.parse(message(html, content_type='html'), [])
        self.assertEqual(('Camden', 'Outage'), (result['city'], result['type']))

    def test_direct_from_spectrum(self):
        result = intake.parse(message(REQUEST, 'Repair request', 'dispatch@spectrum.com'), [])
        self.assertEqual('Columbia', result['market'])

    def test_existing_hold_not_released_by_new_rule(self):
        with self.assertRaisesRegex(ValueError, 'no reliable PID'):
            intake.parse(message(forwarded(REQUEST)), [], allow_body_dispatch=False)

    def test_confirmed_bishopville_nodes_only(self):
        for node in ('2C17E', '2H17E'):
            value = intake.parse(message(forwarded(
                REQUEST.replace('2C17E', node).replace('Camden', 'Bishopville'))), [])
            self.assertEqual('Florence', value['market'])
        with self.assertRaisesRegex(ValueError, 'portal area is not mapped'):
            intake.parse(message(forwarded(REQUEST.replace('2C17E', '2A11E').replace('Camden', 'Bishopville'))), [])

    def test_unmapped_town_requires_office_routing(self):
        with self.assertRaisesRegex(ValueError, 'portal area is not mapped'):
            intake.parse(message(forwarded(REQUEST.replace('Camden', 'Unmappedville'))), [])

    def test_reject_stale_or_ambiguous_instructions(self):
        for mail in [
            message(forwarded('For reference only. '+REQUEST)),
            message(forwarded(REQUEST + ' Stand down; the terminal is already replaced.')),
            message(forwarded('See below.') + '\n' + REQUEST),
            message(forwarded(REQUEST+' Alt site is 88 Other Rd., Camden, SC.')),
            message(forwarded('Earlier they asked us to send splicer to replace the OTE at 10 Sample Store Rd. Camden, SC.')),
            message(forwarded(REQUEST, author='elsewhere@example.test')),
            message(forwarded(REQUEST, recipient='elsewhere@example.test')),
            message(forwarded(REQUEST), sender='external@example.test'),
            message(forwarded(REQUEST), subject='Re: Refer to construction'),
            message(forwarded(REQUEST).replace('Forwarded for intake', 'Disregard')),
        ]:
            with self.subTest(mail=mail), self.assertRaisesRegex(ValueError, 'no reliable PID'):
                intake.parse(mail, [])

    def test_conflicting_linked_job_not_reused(self):
        item = intake.parse(message(forwarded(REQUEST)), [])
        with patch.object(intake, 'thread_match', return_value=(
                'Columbia', 1, {'id': 42}, {'Task Name': '55 Wrong Rd', 'City': 'Camden'}
        )), patch.object(intake, 'locate', return_value=None):
            with self.assertRaisesRegex(ValueError, 'site conflicts'):
                intake.save_job_row(Mock(), {}, item, 'a'*64, {}, None)

    def test_existing_scope_guard_remains(self):
        with self.assertRaisesRegex(ValueError, 'Outside or mixed Spectrum scope'):
            intake.message_item(Mock(), message(forwarded(REQUEST+' Lumos is the owner.')), [])


if __name__ == '__main__':
    unittest.main()
