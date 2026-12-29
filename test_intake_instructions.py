"""Synthetic cross-thread instructions. Never send mail or write live sheets."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

import intake_instructions as instructions
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail


REMOVE = 'Please remove the Exampleville push light from your queue.'


def reply(text):
    return dict(mail('Re: 7999901 18 Wrong Street Push Light', text),
                id='example-message', conversationId='unrelated-thread')


class Instructions(unittest.TestCase):
    def setUp(self):
        self.store = replay.SimulatedBoards()
        self.sid = op.AREA['Columbia']
        op.write(self.store, self.sid, {
            'Task Name':'7999901 · 18 Wrong Street', 'City':'Elsewhere',
            'Portal Job Type':'Standard', 'Portal Project ID':'7999901',
            'Notes':'Email intake: 18 Wrong Street Push Light',
            'Portal Email Threads':'["unrelated-thread"]'})

    def target(self, **changes):
        fields = {'Task Name':'7999902 · 19 Fictional Rd', 'City':'Exampleville, SC',
                  'Portal Job Type':'Standard', 'Portal Project ID':'7999902',
                  'Portal Work Order':'3999902', 'Notes':'Email intake: 19 Fictional Rd Push Light'}
        op.write(self.store, self.sid, {**fields, **changes})

    def check(self, text, key=''):
        before = deepcopy(self.store.boards)
        message = reply(text)
        self.assertTrue(instructions.is_instruction(message))
        with self.assertRaises(instructions.OfficeInstruction) as caught:
            instructions.require_office_review(self.store, message)
        self.assertEqual(caught.exception.job_key,key)
        self.assertNotIn('7999901', str(caught.exception))
        self.assertEqual(before,self.store.boards)

    def test_no_fallback_to_subject_or_thread_after_deletion(self):
        self.check(REMOVE)
        self.check('Please cancel this job.')
        self.check('Correction: use PID 7999902 instead.')
        self.check('Please remove this from your work queue.')
        self.check('Please withdraw this assignment.')

    def test_one_matching_city_and_job_kind_is_an_office_hint_only(self):
        self.target()
        self.check(REMOVE, 'columbia:2')
        self.check('<div>Please remove the Exampleville</div><div>push light from your queue</div>'
                   '<div id="divRplyFwdMsg">Cancel PID 7999901</div>', 'columbia:2')
        self.target(Notes='Other work')
        self.check(REMOVE)

    def test_city_alone_never_suffices(self):
        self.target(Notes='Unrelated\nFrom: quoted push light report')
        self.check(REMOVE)
        self.check('Please remove the Exampleville job from the queue.')

    def test_never_suggest_closed_or_conflicting_records(self):
        self.target(Status='Completed')
        self.check(REMOVE)
        self.check('Cancel PID 7999902 WO 3999902.')
        self.target()
        self.check('Cancel PID 7999902 WO 3999902.', 'columbia:3')
        self.check('Cancel PID 7999902 for 19 Fictional Road.', 'columbia:3')
        self.check('Cancel PID 7999902 for 18 Wrong Street.')
        self.check('Cancel PID 7999902 WO 3999903.')
        self.check('Cancel PID 7999902 and PID 7999901 for 19 Fictional Road.')
        self.check('Change the PID from 7999902 to 7999901.')
        self.check('Correct address is 19 Fictional Road.')
        self.target()
        self.check('Cancel PID 7999902 WO 3999902.')

    def test_unavailable_sheet_still_requires_office_review(self):
        self.target()
        with patch.object(self.store,'get_sheet',side_effect=TimeoutError('unavailable')):
            self.check(REMOVE)

    def test_skip_quoted_history_negations_signatures_and_field_work(self):
        for text in [
            'OK.\nFrom: Crew\n'+REMOVE, 'Thank you.\n'+REMOVE, 'OK.\n> '+REMOVE,
            '<p>Fine.</p><blockquote>'+REMOVE+'</blockquote>',
            '<p>Fine.</p><div class="gmail_quote">'+REMOVE+'</div>',
            '<div>OK</div><div id="divRplyFwdMsg">'+REMOVE+'</div>',
            'Please do not cancel this job.', "Don't remove this job from your queue.",
            'Please remove 2 fiber cables.', 'Remove the damaged OTE and add a splitter.',
            'Please remove job photos.', 'The matrix is correct.', 'Cancel the meeting.',
            'Please remove this code from your invoice.', 'Change the due date to Friday.',
        ]:
            with self.subTest(text=text):
                self.assertFalse(instructions.is_instruction(reply(text)))

    def test_untrusted_senders_and_automatic_mail(self):
        store = Mock()
        for message in [
            dict(reply(REMOVE),sender={'emailAddress':{'address':'other@example.invalid'}}),
            dict(reply(REMOVE),toRecipients=[]), dict(reply(REMOVE),isDraft=True),
            dict(reply(REMOVE),subject='Re: Automatic reply: Work'),
            {**reply(REMOVE),'from':{'emailAddress':{'address':'sender@graycliffent.com.invalid'}}},
        ]:
            self.assertFalse(instructions.is_instruction(message))
            instructions.require_office_review(store,message)
        store.get_sheet.assert_not_called()

    def test_message_gate_precedes_parsing_and_alerts_only_actionable_replies(self):
        with patch.object(op.graph,'_candidate_document_texts') as docs, \
             patch.object(op,'thread_match') as link:
            with self.assertRaises(instructions.OfficeInstruction):
                op.message_item(self.store, reply(REMOVE), [])
            docs.assert_not_called()
            link.assert_not_called()
        with patch('intake_alerts.notify',return_value='Accepted') as notify:
            op.intake_alert_detail(None,'test','key',reply(REMOVE),'Needs office review')
            op.intake_alert_detail(None,'test','another',reply('Acknowledged.'),'Needs office review')
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[2],'key')


if __name__=='__main__':
    unittest.main()
