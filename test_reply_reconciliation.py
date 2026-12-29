"""Only in-memory held jobs, messages and file copies."""
from datetime import datetime, timedelta, timezone
import sqlite3
import unittest
from unittest.mock import Mock, patch

import reply_reconciliation as repair
import field_documents as docs
import operations_intake as op
from test_intake_monitor import sheet


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.execute('CREATE TABLE operations_mail(message_key,job_key,state)')
        reply=repair._hash(b'<reply@example.invalid>')
        parent=repair._hash(b'<original@example.invalid>')
        self.conn.execute('INSERT INTO operations_mail VALUES (?,?,?)',(reply,'florence:1','Imported'))
        self.now=datetime.now(timezone.utc)
        self.spec=dict(market='Florence',src=1,dst=2,title='Synthetic',pid='70000001',
                       anchor=parent,reply=reply,reply_row=2,thread=repair._hash(b'synthetic'),
                       source_count=4,existing_count=3,same=1,file_pairs=1,
                       expires=(self.now+timedelta(minutes=10)).isoformat())
        self.store=Mock()
        self.sid=op.AREA['Florence']
        self.store.list_sheets.return_value=[dict(id=42,name=op.LEDGER)]
        site={'Task Name':'Synthetic','Portal Intake Key':parent,'Portal Email Threads':'["synthetic"]',
              'Portal Project ID':'70000001','Status':'On hold','Portal Hold Reason':'Do not release',
              'Portal Email Updated At':'2026-01-01T10:00:00Z'}
        site.update(docs._pack({'5':dict(mode='office'),'6':dict(mode='field'),'7':dict(mode='field')},{},True,held=True)[0])
        self.rows={self.sid:[{},site],42:[
            {'Message Key':parent,'State':'Imported','Job Key':'florence:2','Subject':'FW: 70000001',
             'Received At':'2026-01-01T10:00:00Z'},
            {'Message Key':reply,'State':'Imported','Job Key':'florence:1','Subject':'Re: 70000001',
             'Received At':'2026-01-01T11:00:00Z'}]}
        self.store.get_sheet.side_effect=lambda sid,force=False:sheet(*self.rows[sid])
        self.enterContext(patch.object(op,'write',side_effect=lambda store,sid,fields,rid:self.rows[sid][rid-1].update(fields)))
        self.files={1:[1,2,3,4],2:[5,6,7]}
        self.data={1:(b'Message-ID: <reply@example.invalid>\r\nSubject: Re: 70000001\r\nFrom: test@firstdigitalsc.com\r\n\r\nOK',
                      'Email-'+reply[:20]+'.eml'),
                   2:(b'one','drawing.pdf'),3:(b'two','file.zip'),4:(b'icon','emailbanner1.png'),
                   5:(b'raw','Email-'+parent[:20]+'.eml.zip'),6:(b'one','drawing-'+repair._hash(b'one')[:10]+'.pdf'),
                   7:(b'two','file.zip')}
        self.store.list_row_attachments.side_effect=lambda sid,rid:[dict(id=k,name=self.data[k][1],sizeInKb=1) for k in self.files[rid]]
        self.store.download_attachment.side_effect=lambda sid,k:(*self.data[k],'')
        def add(sid,rid,filename,mime_type,data):
            self.assertEqual((sid,rid),(self.sid,2))
            self.files[2].append(8)
            self.data[8]=(data,filename)
        self.store.attach_file_to_row.side_effect=add

    def run_once(self):
        return repair.reconcile(self.store,lambda:self.conn,self.spec,self.now)

    def test_verified_internal_reply_only_and_retry(self):
        for _ in range(2):
            self.assertEqual(self.run_once(),4)
            job=self.rows[self.sid][1]
            self.assertEqual(job['Status'],'On hold')
            self.assertEqual(job['Portal Hold Reason'],'Do not release')
            self.assertEqual(self.rows[42][1]['Job Key'],'florence:2')
            self.assertEqual(self.conn.execute('SELECT job_key FROM operations_mail').fetchone()[0],'florence:2')
            self.assertEqual(docs.read_policy(job)['8'],dict(mode='office'))
            self.assertEqual(docs.read_policy(job)['6'],dict(mode='field'))
            self.assertEqual(job['Portal Email Updated At'],self.rows[42][1]['Received At'])
            self.assertEqual(self.files[1],[1,2,3,4])
        self.store.attach_file_to_row.assert_called_once()

    def test_stop_on_changed_evidence(self):
        for data in [dict(pid='12345670'),dict(thread='a'*64),dict(expires=self.now.isoformat()),
                     dict(reply_row=1),dict(source_count=1),dict(file_pairs=0)]:
            with patch.dict(self.spec,data),self.assertRaises(ValueError):
                self.run_once()
        for data in [{'Status':'Active'},{'Assigned Technician':'Test'},{'Portal Intake Key':'wrong'}]:
            with patch.dict(self.rows[self.sid][1],data),self.assertRaises(ValueError):
                self.run_once()
        for k in (1,6):
            with patch.dict(self.data,{k:(b'changed',self.data[k][1])}),self.assertRaises(ValueError):
                self.run_once()
        self.store.attach_file_to_row.assert_not_called()
        self.assertEqual(self.rows[42][1]['Job Key'],'florence:1')
