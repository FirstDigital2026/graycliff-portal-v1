"""Prospective field instructions must survive the final job creation check."""
import unittest
from unittest.mock import Mock, patch

import operations_intake as op
from test_assignment_evidence import mail


class IncidentWording(unittest.TestCase):
    def check_write(self, note, specialized=False):
        subject = 'Re: No Light/Low Light 2B98E' if specialized else 'Another request'
        msg = mail('FW: '+subject,
                   'From: dispatch@spectrum.com\nTo: operator@graycliffent.com\n'
                   'Subject: '+subject+'\nPlease dispatch a splicer to '
                   '50 Example Road, Florence, SC 29501.\nCustomer offline.\n'+note+
                   ('\nPID for billing - 7999999\n' if specialized else ''))
        store = Mock()
        store.get_sheet.return_value = {'rows': [], 'columns': []}
        with patch.object(op.graph, '_candidate_document_texts', return_value=[]), \
                patch.object(op, 'ensure_columns', side_effect=RuntimeError('ready to save')):
            item = op.message_item(store, msg, [])
            self.assertEqual(item['type'], 'Outage')
            self.assertIn(note, item['body'])
            op.save_job_row(store, msg, item, 'test', {}, None)

    def test_future_instructions_reach_safe_write_boundary(self):
        for specialized in (False, True):
            for note in ('Send pictures once completed.', 'Notify after the work has been completed.',
                         'Keep us informed until service is restored.', 'Send photos once the job is complete.',
                         'Please let us know once you have completed the repair.'):
                with self.subTest(note=note, specialized=specialized), self.assertRaisesRegex(RuntimeError, 'ready to save'):
                    self.check_write(note, specialized)

    def test_separate_closure_or_stop_still_blocks_dispatch(self):
        for specialized in (False, True):
            for status in ('Service restored.', 'The job has been completed.', 'Cancel the dispatch.',
                           'Work complete.', 'Customer is back online.'):
                with self.subTest(status=status, specialized=specialized), self.assertRaises(ValueError):
                    self.check_write('Send pictures once completed.\n'+status, specialized)
