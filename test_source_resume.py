"""Verify source recovery against synthetic board snapshots and in-memory receipts."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import intake_receipt as receipts
import intake_source_resume as resume
import operations_intake as op
from test_intake_monitor import sheet


class Resume(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.key='a'*64
        self.job='florence:123'
        self.fields={'Message Key':self.key,'Job Key':self.job,'State':'Import failed',
                     'Received At':self.age(8),'Last Checked':self.age(3),
                     'Detail':'Failed while saving job and source files. SmartsheetError: Attachment pagination changed during retrieval.'}
        self.item={'type':'Outage','market':'Florence','pid':'70001234','city':'Florence',
                   'address':'42 Synthetic Rd','_return_visit':True}
        self.expected={'Portal Claimed By':'tech@example.invalid','Assigned Technician':'Example Tech',
                       'Portal Assigned At':self.age(7)}
        self.v={**self.expected,'Task Name':'70001234 · 42 Synthetic Rd · No light return visit',
                'City':'Florence','Status':'Assigned','Portal Job Type':'Outage',
                'Portal Intake Key':self.key,'Portal Project ID':'70001234'}
        self.sid=op.AREA['Florence']
        self.store=Mock()
        self.extra={}
        self.store.get_sheet.side_effect=self.board
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.db=lambda:self.conn
        self.conn.executescript("""
          CREATE TABLE operations_mail(message_key TEXT PRIMARY KEY,job_key TEXT,state TEXT);
          CREATE TABLE operations_meta(key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE portal_intake_review(message_key TEXT PRIMARY KEY,actor TEXT,started REAL,job_key TEXT);
        """)
        self.conn.execute('INSERT INTO operations_meta VALUES (?,?)',('auto_shift:'+self.key,json.dumps(self.expected)))
        self.conn.execute("INSERT INTO operations_mail VALUES (?, '', 'Saving job')",(self.key,))
        receipts.reserve(self.db,self.job,self.key)

    def age(self,minutes):
        return (self.now-timedelta(minutes=minutes)).isoformat()

    def board(self,sid,force=False):
        rows=[self.v] if sid==self.sid else []
        result=sheet(*rows,*self.extra.get(sid,[]))
        for i,r in enumerate(result['rows'],123):
            r['id']=i
        return result

    def target(self):
        return resume._target(self.store,self.db,self.key,self.job,self.item)

    def test_only_recent_exact_pagination_failure_with_backoff(self):
        for age in (3,119,120):
            row={**self.fields,'Received At':self.age(age),'Last Checked':self.age(1)}
            self.assertTrue(resume.eligible(row,self.now))
        for change in ({'Received At':self.age(121)},{'Received At':self.age(-1)},
                       {'Received At':'bad'},{'Last Checked':self.age(.5)},{'Last Checked':'bad'},
                       {'State':'Imported'},{'State':'Needs review'},{'Job Key':''},
                       {'Job Key':'history:123'},{'Job Key':'florence:bad'},
                       {'Detail':'Failed while confirming import.'},{'Detail':'Other '+self.fields['Detail']}):
            with self.subTest(change=change):
                self.assertFalse(resume.eligible({**self.fields,**change},self.now))

    def test_exact_target_and_automatic_reservation_can_resume(self):
        self.assertEqual(self.target(),(self.sid,123,self.expected))
        self.conn.execute('DELETE FROM operations_mail')
        with self.assertRaises(ValueError):
            self.target()
        self.conn.execute("INSERT INTO portal_intake_review VALUES (?, 'Automatic intake reconciliation', 1, '')",(self.key,))
        self.assertEqual(self.target(),(self.sid,123,self.expected))
        self.store._request.assert_not_called()
        self.store.attach_file_to_row.assert_not_called()

    def test_job_identity_and_field_state_are_fresh(self):
        for field,value in (('Task Name','Changed'),('City','Columbia'),('Portal Job Type','Standard'),
                            ('Portal Project ID','70001235'),('Portal Intake Key','b'*64),
                            ('Status','On hold'),('Status','Available'),('Status','Completed'),
                            ('Assigned Technician','Different'),('Portal Claimed By','other@example.invalid'),
                            ('Portal Assigned At',self.age(5)),
                            ('Done',True),('Archived',True),('Date Completed','2026-01-01')):
            with self.subTest(field=field),patch.dict(self.v,{field:value}),self.assertRaises(ValueError):
                self.target()

    def test_duplicate_source_row_blocks_recovery(self):
        for board in (self.sid,op.AREA['Columbia']):
            with self.subTest(board=board),patch.dict(self.extra,{board:[dict(self.v)]}),self.assertRaises(ValueError):
                self.target()

    def test_reject_office_claim_or_confirmed_import(self):
        self.conn.execute("INSERT INTO portal_intake_review VALUES (?, 'Operator', 1, '')",(self.key,))
        with self.assertRaises(ValueError):
            self.target()
        self.conn.execute('DELETE FROM portal_intake_review')
        self.conn.execute("UPDATE operations_mail SET job_key=?,state='Imported'",(self.job,))
        with self.assertRaises(ValueError):
            self.target()

    def test_reject_prepared_or_uncertain_receipt(self):
        for state,draft in [('WAITING_SOURCE','{}'),('DISPATCHING',None),('ACCEPTED',None),('UNCERTAIN',None)]:
            self.conn.execute('UPDATE intake_receipts SET state=?,draft=?',(state,draft))
            with self.subTest(state=state),self.assertRaises(ValueError):
                self.target()
        self.conn.execute('DELETE FROM intake_receipts')
        with self.assertRaises(ValueError):
            self.target()

    def test_no_original_shift_snapshot(self):
        self.conn.execute('DELETE FROM operations_meta')
        with self.assertRaises(ValueError):
            self.target()
