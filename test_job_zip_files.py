from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import job_zip_files as worker


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as z:
        for name, data in files:
            z.writestr(name, data)
    return output.getvalue()


class Store:
    def __init__(self):
        self.files = {1: {'id': 1, 'name': 'old-work.zip', 'attachmentType': 'FILE', 'mimeType': 'application/zip'}}
        self.data = {1: archive([('design/map.pdf', b'MAP'), ('quantities.xlsx', b'WORKBOOK')])}
        self.downloads = 0
        self.attachment_lists = 0
        self.timeout_after_save = False
        self.status = 'On site'
        self.billing = ''
    def get_sheet(self, sid, **kw):
        return {'columns': [{'id': 1, 'title': 'Status'}, {'id': 2, 'title': 'Portal Billing Status'}],
                'rows': [{'id': 7, 'attachments': list(self.files.values()), 'cells': [
                    {'columnId': 1, 'value': self.status}, {'columnId': 2, 'value': self.billing}]}]}
    def list_row_attachments(self, *args):
        self.attachment_lists += 1
        return list(self.files.values())
    def download_attachment(self, sid, aid):
        self.downloads += 1
        return self.data[aid], self.files[aid]['name'], self.files[aid]['mimeType']
    def attach_file_to_row(self, *args, filename, mime_type, data):
        aid = max(self.files) + 1
        self.files[aid] = {'id': aid, 'name': filename, 'mimeType': mime_type, 'attachmentType': 'FILE'}
        self.data[aid] = data
        if self.timeout_after_save:
            self.timeout_after_save = False
            raise TimeoutError('Simulated timeout after committed upload')


class ExistingZipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.path = Path(self.temp.name) / 'receipts.sqlite'
        @contextmanager
        def db():
            c = sqlite3.connect(self.path)
            c.row_factory = sqlite3.Row
            try:
                with c:
                    yield c
            finally:
                c.close()
        self.db = db
        self.store = Store()
        self.env = patch.dict(os.environ, {'RENDER_SERVICE_ID': 'srv-d9p0jflbedkc73ds5tn0'})
        self.env.start()
        self.sheets = patch.object(worker, 'AREA', {'Florence': 99})
        self.sheets.start()
    def tearDown(self):
        self.env.stop()
        self.sheets.stop()
        self.temp.cleanup()
    def test_backfill_and_repeated_scans_preserve_zip_without_duplicate_members(self):
        result = worker.run(self.store, self.db)
        self.assertEqual((result['processed'], result['added'], result['errors']), (1, 2, []))
        self.assertIn(1, self.store.files)
        self.assertEqual(len(self.store.files), 3)
        result = worker.run(self.store, self.db)
        self.assertEqual((result['processed'], result['added']), (0, 0))
        self.assertEqual(self.store.downloads, 1)
        self.assertEqual(self.store.attachment_lists, 1)
    def test_no_archive_writes_on_missing_titles_or_holds(self):
        for state in ('On hold','Held','Withdrawn','Removed'):
            self.store.status=state
            self.assertEqual(worker.run(self.store,self.db)['archives'],0)
        self.store.status='Available'
        sheet=self.store.get_sheet(99)
        sheet['columns'].append({'id':3,'title':'Task Name'})
        with patch.object(self.store,'get_sheet',return_value=sheet):
            self.assertEqual(worker.run(self.store,self.db)['archives'],0)
        self.assertEqual(self.store.downloads,0)

    def test_zip_after_page_one_is_seen_without_duplicate_expansion(self):
        sheet=self.store.get_sheet(99)
        page=[dict(id=1000+i,name=str(i)+'.pdf') for i in range(100)]
        sheet['rows'][0]['attachments']=page
        self.store.files.update({f['id']:f for f in page})
        with patch.object(self.store,'get_sheet',return_value=sheet):
            self.assertEqual(worker.run(self.store,self.db)['added'],2)
            self.assertEqual(worker.run(self.store,self.db)['processed'],0)
        self.assertEqual(self.store.downloads,1)

    def test_removed_member_is_restored_automatically(self):
        worker.run(self.store, self.db)
        del self.store.files[2]
        result = worker.run(self.store, self.db)
        self.assertEqual(result['added'], 1)
        self.assertEqual(len(self.store.files), 3)
    def test_existing_unhashed_office_upload_is_reused(self):
        self.store.files[2] = {'id': 2, 'name': 'map.pdf', 'mimeType': 'application/pdf'}
        self.store.data[2] = b'MAP'
        result = worker.run(self.store, self.db)
        self.assertEqual(result['added'], 1)
        self.assertEqual(len(self.store.files), 3)
    def test_revised_same_name_file_is_retained_as_separate_version(self):
        self.store.files[2] = {'id': 2, 'name': 'map.pdf', 'mimeType': 'application/pdf'}
        self.store.data[2] = b'OLDER MAP'
        result = worker.run(self.store, self.db)
        self.assertEqual(result['added'], 2)
        self.assertEqual(self.store.data[2], b'OLDER MAP')
    def test_ambiguous_upload_recovers_without_duplicate(self):
        self.store.timeout_after_save = True
        first = worker.run(self.store, self.db)
        self.assertEqual(len(first['errors']), 1)
        second = worker.run(self.store, self.db, retry_errors=True)
        self.assertEqual((second['added'], second['errors']), (1, []))
        self.assertEqual(len(self.store.files), 3)
    def test_invalid_zip_records_issue_and_retains_original(self):
        self.store.data[1] = b'broken ZIP'
        result = worker.run(self.store, self.db)
        self.assertEqual(len(result['errors']), 1)
        self.assertEqual(len(self.store.files), 1)
        self.assertEqual(worker.run(self.store, self.db)['processed'], 0)
    def test_batch_limit_defers_work_and_other_services_do_not_scan(self):
        self.assertEqual(worker.run(self.store, self.db, limit=0)['pending'], 1)
        with patch.dict(os.environ, {'RENDER_SERVICE_ID': 'another-service'}):
            self.assertFalse(worker.run(self.store, self.db)['enabled'])
    def test_live_durable_claim_is_not_replayed(self):
        worker.initialize(self.db)
        import time
        with self.db() as c:
            c.execute('INSERT INTO job_zip_files VALUES (?,?,?,?,?,?,?,?)', (99, 7, 1, '', 'Processing', '[]', time.time(), ''))
        self.assertEqual(worker.run(self.store, self.db)['pending'], 1)
        self.assertEqual(self.store.downloads, 0)

    def test_closed_and_submitted_jobs_are_excluded(self):
        for status in ['Billed', 'Canceled', 'Closed']:
            self.store.status = status
            self.assertEqual(worker.run(self.store, self.db)['archives'], 0)
        self.store.status = 'Complete'
        self.store.billing = 'Submitted'
        self.assertEqual(worker.run(self.store, self.db)['archives'], 0)

    def test_blocked_html_is_exposed_as_readable_text_with_original_bytes(self):
        data = b'<html>Source picture markup</html>'
        digest = hashlib.sha256(data).hexdigest()[:10]
        self.store.files[1]['name'] = 'picture-' + digest + '.html.zip'
        self.store.data[1] = archive([('picture.html', data)])
        original = self.store.attach_file_to_row
        def attach(*args, **kwargs):
            if kwargs['filename'].endswith('.html'):
                raise RuntimeError('{"errorCode": 5021}')
            return original(*args, **kwargs)
        with patch.object(self.store, 'attach_file_to_row', side_effect=attach):
            result = worker.run(self.store, self.db)
            self.assertEqual((result['added'], result['errors']), (1, []))
            self.assertTrue(self.store.files[2]['name'].endswith('.html.txt'))
            self.assertEqual(self.store.data[2], data)
            # A second archive containing the same source does not add a copy.
            self.store.files[3] = {'id': 3, 'name': 'same-picture.zip', 'mimeType': 'application/zip'}
            self.store.data[3] = self.store.data[1]
            self.assertEqual(worker.run(self.store, self.db)['added'], 0)


if __name__ == '__main__':
    unittest.main()
