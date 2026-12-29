"""Fictional, offline regression tests for independent assignments in one email."""
import base64
import io
import sqlite3
import unittest
import zipfile
from contextlib import ExitStack
from email.message import EmailMessage
from unittest.mock import Mock, patch

import intake_packets as packets
import operations_intake as intake


def file(name, content):
    return {'@odata.type': '#microsoft.graph.fileAttachment',
            'name': name, 'contentBytes': base64.b64encode(content).decode(),
            'contentType': 'application/zip' if name.endswith('.zip') else 'application/pdf'}


def archive(*names):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as container:
        for name in names:
            container.writestr(name, name.encode())
    return file('WO_3999991.zip', data.getvalue())


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.get_sheet.return_value = {'columns': [], 'rows': []}
        self.message = {'id': 'fake', 'conversationId': 'shared', 'subject': 'Two new jobs',
                        'from': {'emailAddress': {'address': 'coordinator@graycliffent.com'}},
                        'body': {'content': 'Please schedule both.'}}
        self.docs = [
            ('a.pdf', 'Spectrum\nPRISM ID: 7999991 Work Order #: 3999991\n901 First Rd\nFlorence, SC 29501'),
            ('b.pdf', 'Spectrum\nPRISM ID: 7999992 Work Order #: 3999992\n902 Second St\nAiken, SC 29801'),
            ('map.pdf', 'PRISM ID: 7999992\n9Z11E_SE_001'),
            ('9Z11E_Splice Matrix.pdf', '9Z11E'),
        ]
        self.files = [archive('a.pdf')] + [file(name, name.encode()) for name, _ in self.docs[1:]]

    def plan(self, allow_new=True):
        return packets.plan_packets(self.store, self.message, self.files, self.docs, allow_new=allow_new)

    def test_disjoint_sites_choose_own_markets_and_files_even_with_a_subject_pid(self):
        self.message['subject'] = 'PID 7999992 and another order'
        self.files.reverse()
        first, second = self.plan()
        self.assertEqual((first[1]['market'], first[1]['address']), ('Florence', '901 First Rd'))
        self.assertEqual((second[1]['market'], second[1]['address']), ('Columbia', '902 Second St'))
        self.assertEqual([a['name'] for a in first[2]], ['WO_3999991.zip'])
        self.assertEqual({a['name'] for a in second[2]}, {'b.pdf', 'map.pdf', '9Z11E_Splice Matrix.pdf'})
        self.assertFalse(first[0]['conversationId'] or second[0]['conversationId'])
        self.assertEqual(self.message['conversationId'], 'shared')
        self.assertIsNone(packets.plan_packets(self.store, self.message, [], self.docs[:1], allow_new=True))

    def test_split_labels_match_the_same_forms_as_single_order_intake(self):
        for label in ('Work Order No.:','Work Order Number:', 'Work Order:'):
            with self.subTest(label=label):
                self.docs[0] = ('a.pdf','Spectrum\nPRISM ID: 7999991\n'+label+' 3999991\n901 First Rd\nFlorence, SC 29501')
                plans = self.plan()
                self.assertEqual([(item['pid'],item['wo']) for _,item,_ in plans],
                                 [('7999991','3999991'),('7999992','3999992')])

    def test_signature_only_email_lists_both_jobs_in_subject(self):
        self.message['subject'] = '7999991 901 First Rd. 7999992 902 Second St'
        self.message['body'] = {'content':'Respectfully\nSignature\nImportant: For intended recipient only.'}
        orphan = 'Example_SCHEMATIC_FIBER.pdf'
        self.files.append(file(orphan, b'Unlabeled design'))
        self.docs.append((orphan,'Splice case 42'))
        plans = self.plan()
        self.assertEqual(len(plans),2)
        for _,item,files in plans:
            self.assertIn(orphan,item['_document_followup'])
            self.assertNotIn(orphan,[a['name'] for a in files])
        self.message['subject'] = self.message['subject'].replace('901 First','999 Wrong')
        with self.assertRaisesRegex(ValueError,'different site'):
            self.plan()

    def test_shared_subjects_preserve_scope_and_reject_unknown_third_order(self):
        self.message['body'] = {'content': 'Regards,\nDispatch'}
        for subject in ('Fw: PID 7999991 / PRISM 7999992', 'WO 3999991 + WO 3999992',
                        '[EXTERNAL] Fw: 7999991 - 901 First Rd | 7999992 - 902 Second St',
                        'Fwd: 7999991 & 7999992'):
            with self.subTest(subject=subject):
                self.message['subject'] = subject
                self.assertEqual(len(self.plan()), 2)
        for subject in ('PID 7999991, PID 7999992, PID 7999993', 'Two jobs WO 3999993',
                        'No action needed on both jobs', 'Two jobs for SEGRA'):
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                self.message['subject'] = subject
                self.plan()

    def test_identical_zip_member_names_must_match_their_own_bytes(self):
        original = self.docs[:2]
        self.docs[:2] = [('NTP.pdf', body) for _, body in original]
        self.files = self.files[2:]
        for n, body in enumerate(self.docs[:2], 1):
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, 'w') as z:
                z.writestr('NTP.pdf', body[1].encode())
            self.files.insert(0, file(f'WO_399999{n}.zip', raw.getvalue()))
        with patch.object(intake.graph, '_pdf_text', side_effect=lambda raw, **_: raw.decode()):
            a, b = self.plan()
            self.assertEqual([f['name'] for f in a[2]], ['WO_3999991.zip'])
            self.assertEqual(b[2][0]['name'], 'WO_3999992.zip')
            self.files[0]['name'] = 'WO_3999991.zip'
            with self.assertRaisesRegex(ValueError, 'file or ZIP'):
                self.plan()

    def test_unmatched_ancillary_evidence_kept_in_original_with_office_alert(self):
        self.files += [file('reference diagram.pdf', b'no text'),
                       dict(file('site photograph.jpg', b'image'), contentType='image/jpeg')]
        plans = self.plan()
        for _, item, files in plans:
            self.assertIn('reference diagram.pdf', item['_document_followup'])
            self.assertIn('site photograph.jpg', item['_document_followup'])
            self.assertNotIn('site photograph.jpg', [f['name'] for f in files])
        with patch.object(intake, 'save_message', side_effect=['florence:100', 'columbia:200']), \
                patch.object(intake, 'audit'), patch.object(intake.graph, 'move_message'), \
                patch.object(intake, 'intake_alert_detail', return_value='office notified') as alert:
            self._saver(plans)()
            self.assertEqual(alert.call_count, 1)
            self.assertIn('reference diagram.pdf', alert.call_args.args[-1])

    def test_missing_second_location_preserves_first_and_names_unresolved_order(self):
        self.docs[1] = ('b.pdf', self.docs[1][1].split('\n902')[0])
        plans = self.plan()
        self.assertEqual(len(plans), 1)
        with patch.object(intake, 'save_message', return_value='florence:100') as save, \
                patch.object(intake, 'audit') as audit, patch.object(intake.graph, 'move_message') as move, \
                patch.object(intake.graph, 'ensure_mail_folder', return_value='review'), \
                patch.object(intake, 'intake_alert_detail', side_effect=lambda *args: args[-1]):
            self._saver(plans)()
            self.assertEqual(save.call_count, 1)
            self.assertEqual(save.call_args.args[3]['pid'], '7999991')
            self.assertEqual(audit.call_args.kwargs['State'], 'Needs review')
            self.assertIn('7999992', audit.call_args.kwargs['Detail'])
            self.assertIn('3999992', audit.call_args.kwargs['Detail'])
            self.assertEqual(move.call_args.args[-1], 'review')

    def test_unknown_attachment_mixed_zip_or_shared_node_never_split(self):
        self.files.append(file('which.pdf', b'unlabeled'))
        self.docs.append(('which.pdf', 'Unlabeled plan'))
        with self.assertRaisesRegex(ValueError, 'supporting file'):
            self.plan()
        self.files.pop()
        self.docs.pop()
        self.files[:2] = [archive('a.pdf', 'b.pdf')]
        with self.assertRaisesRegex(ValueError, 'file or ZIP'):
            self.plan()
        self.files[:1] = [archive('a.pdf'), file('b.pdf', b'example')]
        self.docs[0] = ('a.pdf', self.docs[0][1] + '\n9Z11E')
        with self.assertRaisesRegex(ValueError, 'supporting file'):
            self.plan()

    def test_no_cross_packet_scope_or_identifier_guess(self):
        name, body = self.docs[1]
        self.docs[1] = (name, body.replace('Spectrum', ''))
        with self.assertRaisesRegex(ValueError, 'independent Spectrum'):
            self.plan()
        self.docs[1] = (name, body.replace('Spectrum', 'Kinetic'))
        with self.assertRaisesRegex(ValueError, 'mixed Spectrum'):
            self.plan()
        self.docs[1] = (name, body.replace('3999992', '3999991'))
        with self.assertRaisesRegex(ValueError, 'share a PID'):
            self.plan()
        self.docs[1] = (name, body.replace('902 Second St', '901 First Rd'))
        with self.assertRaisesRegex(ValueError, 'share a service address'):
            self.plan()

    def test_historical_reply_canceled_or_different_job_held(self):
        with self.assertRaises(ValueError):
            self.plan(allow_new=False)
        for subject in ['Re: Two jobs', 'Cancel both', 'Two CRQ jobs', 'Two jobs on hold',
                        'Status on both jobs?', 'Only schedule the first', 'Duplicate assignments']:
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                self.message['subject'] = subject
                self.plan()
        self.message['subject'] = 'Two jobs'
        with patch.object(intake, 'locate', return_value=('Florence', 3, {'id': 4}, {})):
            with self.assertRaisesRegex(ValueError, 'both identifiers'):
                self.plan()

    def _saver(self, plans):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
        return lambda: packets.save_packets(self.store, lambda: conn, 'fake', 1, self.message,
                                            'f'*64, plans, {'created': 0, 'updated': 0}, 'imported')

    def test_separate_keys_sources_and_receipts_survive_repeated_delivery(self):
        save = self._saver(self.plan())
        source = EmailMessage()
        source.set_content('Fictional work requests')
        for attachment in self.files:
            name, mime, raw = intake.graph.attachment_bytes(attachment)
            source.add_attachment(raw, maintype='application', subtype=mime.split('/')[1], filename=name)
        self.store.list_row_attachments.return_value = []
        with ExitStack() as stack:
            stack.enter_context(patch.object(intake.graph, 'get_message_mime', return_value=source.as_bytes()))
            stack.enter_context(patch.object(intake, 'ensure_columns'))
            stack.enter_context(patch.object(intake, 'retained_import', return_value=True))
            stack.enter_context(patch.dict('sys.modules', {'field_documents': Mock()}))
            from intake_replay import SimulatedBoards
            boards=SimulatedBoards()
            self.store.get_sheet.side_effect=boards.get_sheet
            real_write=intake.write
            ids=iter([101,102])
            def persist(store,sid,values,rid=None):
                row=real_write(boards,sid,values,rid)
                if rid is None:
                    row['id']=next(ids)
                return row
            write=stack.enter_context(patch.object(intake,'write',side_effect=persist))
            finish = stack.enter_context(patch('intake_receipt.finish', return_value='ACCEPTED'))
            audit = stack.enter_context(patch.object(intake, 'audit'))
            move = stack.enter_context(patch.object(intake.graph, 'move_message'))
            save()
            save()
        self.assertEqual(sum(len(call.args) == 3 for call in write.call_args_list), 2)
        self.assertEqual(finish.call_count, 2)
        self.assertEqual(len({call.args[4] for call in finish.call_args_list}), 2)
        self.assertEqual([call.kwargs['Job Key'] for call in audit.call_args_list],
                         ['florence:101', 'columbia:102', '', ''])
        self.assertEqual(move.call_count, 2)
        calls = self.store.attach_file_to_row.call_args_list
        saved = {rid: [call.kwargs['filename'] for call in calls if call.args[1] == rid] for rid in [101, 102]}
        self.assertEqual([len(saved[101]), len(saved[102])], [3, 4])
        self.assertTrue(any(n.startswith('WO_') for n in saved[101]))
        self.assertTrue(any(n.startswith('map-') for n in saved[102]))
        self.assertFalse(set(saved[101]) & set(saved[102]))

    def test_partial_failure_does_not_move_original_or_reissue_uncertain_write(self):
        save = self._saver(self.plan())
        with patch.object(intake, 'save_message', side_effect=['florence:100', TimeoutError]) as write, \
                patch.object(intake, 'retained_import', return_value=True), \
                patch.object(intake, 'audit'), patch.object(intake.graph, 'move_message') as move:
            with self.assertRaises(TimeoutError):
                save()
            with self.assertRaisesRegex(ValueError, 'previous packet save'):
                save()
            move.assert_not_called()
            self.assertEqual(write.call_count, 2)

    def test_ledger_timeout_does_not_abort_sibling_or_repeat_either_job(self):
        save = self._saver(self.plan())
        with patch.object(intake, 'save_message', side_effect=['florence:100', 'columbia:200']) as write, \
                patch.object(intake, 'retained_import', return_value=True), \
                patch.object(intake, 'audit', side_effect=[TimeoutError, None, None, None]) as audit, \
                patch.object(intake.graph, 'move_message') as move:
            save()
            move.assert_not_called()
            self.assertEqual(write.call_count, 2)
            save()
            self.assertEqual(write.call_count, 2)
            self.assertEqual([call.kwargs['Job Key'] for call in audit.call_args_list],
                             ['florence:100', 'columbia:200', 'florence:100', ''])
            self.assertEqual(move.call_count, 1)

    def test_interruption_after_confirmed_first_save_only_retries_missing_ledger_and_sibling(self):
        save = self._saver(self.plan())
        with patch.object(intake, 'save_message', side_effect=['florence:100', 'columbia:200']) as write, \
                patch.object(intake, 'retained_import', return_value=True), \
                patch.object(intake, 'audit', side_effect=[SystemExit, None, None, None]), \
                patch.object(intake.graph, 'move_message') as move:
            with self.assertRaises(SystemExit):
                save()
            move.assert_not_called()
            save()
            self.assertEqual([call.args[3]['pid'] for call in write.call_args_list], ['7999991','7999992'])
            self.assertEqual(move.call_count, 1)
