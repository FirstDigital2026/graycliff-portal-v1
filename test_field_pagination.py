"""Offline, synthetic coverage for field-document paging and recovery."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import Mock, patch

import field_documents as field
from smartsheet_api import SmartsheetClient, SmartsheetError


def attachment(i, suffix='jpg'):
    return {'id':1000000000000000+i,'name':f'drawing-{i}.{suffix}'}


class AttachmentPages(unittest.TestCase):
    def setUp(self):
        self.store=SmartsheetClient('unused')

    def test_second_page_and_server_page_size(self):
        for size in (100,122,125,202):
            with self.subTest(size=size):
                files=[attachment(i) for i in range(size)]
                def page(method,path,query):
                    self.assertEqual(method,'GET')
                    self.assertEqual(query['pageSize'],100)
                    start=(query['page']-1)*100
                    return {'totalPages':(size+99)//100,'pageNumber':query['page'],
                            'totalCount':size,'data':files[start:start+100]}
                self.store._request=Mock(side_effect=page)
                self.assertEqual(self.store.list_row_attachments(1,2),files)
                self.assertEqual(self.store._request.call_count,(size+99)//100)

    def test_inconsistent_or_missing_pages_never_replace_working_policy(self):
        first={'data':[attachment(1)],'totalPages':2,'totalCount':2}
        for second in ({},None,{'data':[]},first,
                       {'data':[attachment(2)],'pageNumber':1},
                       {'data':[attachment(2)],'totalCount':3},
                       {'data':[attachment(2)],'totalPages':3},
                       {'data':[{}]}):
            with self.subTest(second=second):
                self.store._request=Mock(side_effect=[first,second])
                with self.assertRaises(SmartsheetError):
                    self.store.list_row_attachments(1,2)

    def test_page_count_optional(self):
        for payload in ([{'totalCount':2,'data':[attachment(1)]},{'data':[attachment(2)]}],
                        [{'data':[attachment(1)],'pageSize':1},{'data':[attachment(2)],'pageSize':1},
                         {'data':[],'pageSize':1}]):
            self.store._request=Mock(side_effect=payload)
            self.assertEqual(self.store.list_row_attachments(1,2),[attachment(1),attachment(2)])


class Store:
    """Reject unknown or oversized writes just like the real sheet should."""
    def __init__(self):
        self.boards={sid:{} for sid in field.BOARDS}
        self.columns=['Task Name','Status','Portal Work Order','Portal NTP Due Date',
                      'Portal Job Type','Archived','Portal Original Job Key','Portal Billing Status',
                      field.FACTS_COLUMN,field.FILES_COLUMN,field.REVIEW_COLUMN]
        self.files={}
        self.updates=[]
        self.downloads=[]
        self.added=[]
        self.data={}
        self.uploads=0

    def job(self,rid,files,board=0,**values):
        sid=field.BOARDS[board]
        self.boards[sid][rid]={'Task Name':'Synthetic site','Status':'Assigned',**values}
        self.files[sid,rid]=files
        return self.boards[sid][rid]

    def get_sheet(self,sid,force=False):
        rows=[{'id':rid,'cells':[{'columnId':self.columns.index(k)+1,'value':v} for k,v in row.items()],
               'attachments':self.files[sid,rid][:100]} for rid,row in self.boards[sid].items()]
        return deepcopy({'rows':rows,'columns':[{'id':i+1,'title':v} for i,v in enumerate(self.columns)]})

    def add_columns(self,sid,cols):
        for c in cols:
            assert c['title'] not in self.columns
            self.columns.append(c['title'])
            self.added.append(c['title'])

    def list_row_attachments(self,sid,rid):
        return deepcopy(self.files[sid,rid])

    def download_attachment(self,sid,aid):
        self.downloads.append(aid)
        data=self.data.get(aid,b'fiber splice plan with route instructions')
        if isinstance(data,Exception):raise data
        return data,'file','application/octet-stream'

    def update_row(self,sid,rid,data):
        assert all(k in self.columns and len(v)<=3900 for k,v in data.items())
        self.updates.append((sid,rid,data))
        self.boards[sid][rid].update(data)

    def attach_file_to_row(self,*args,**kwargs):
        self.uploads+=1
        raise AssertionError('Unexpected new field attachment')


class FieldVisibility(unittest.TestCase):
    def setUp(self):
        self.store=Store()
        self.sid=field.BOARDS[0]
        self.enterContext(patch.dict(os.environ,{'FIELD_POLICY_PARTS_ENABLED':'0'}))
        self.enterContext(patch.object(field,'pdf_text',side_effect=lambda raw:raw.decode('ascii')))
        self.enterContext(patch.object(field,'image_text',return_value='Route photo'))

    def sync(self,**options):
        return field.sync_row(self.store,self.sid,1,**options)

    def test_large_job_preserves_restrictions_and_paged_policy_on_repeat(self):
        files=[attachment(i,'pdf') for i in range(125)]
        files[-2]['name']='private-invoice.pdf'
        self.store.data[files[-1]['id']]=b'PO Amount: 555.55'
        row=self.store.job(1,files,**{'Portal NTP Due Date':'2030-02-01',
                            field.REVIEW_COLUMN:'Keep this office note.'})
        result=self.sync()
        self.assertEqual((result['files'],result['parts'],result['officeOnly']),(125,2,2))
        self.assertIn(str(result['overflow'])+' additional',result['review'])
        primary=json.loads(row[field.FILES_COLUMN])
        secondary=json.loads(row[field.FILES_COLUMN+' 2'])
        self.assertEqual(set(secondary),{k for k,v in secondary.items() if k.isdecimal() and v=={'mode':'field'}})
        self.assertEqual(primary['_parts'],2)
        for a in files[-2:]:self.assertEqual(primary[str(a['id'])]['mode'],'office')
        self.assertFalse(set(secondary)&set(primary))
        self.assertEqual(set(secondary)|{k for k in primary if k.isdecimal()},{str(a['id']) for a in files})
        self.assertEqual(self.store.added,[field.FILES_COLUMN+' 2'])
        self.assertEqual(self.store.uploads,0)
        self.store.downloads.clear()
        self.assertEqual(self.sync(),result)
        self.assertFalse(self.store.downloads)
        self.assertEqual(len(self.store.updates),1)
        with patch.dict(os.environ,{'FIELD_POLICY_PARTS_ENABLED':'1'}):
            self.assertEqual(field.backfill(self.store),1)
        self.assertEqual(row[field.REVIEW_COLUMN],'Keep this office note.')
        self.assertNotIn('555.55',str(self.store.updates))

    def test_three_pages_repair_and_shrink_remove_stale_approvals(self):
        files=[attachment(i) for i in range(255)]
        row=self.store.job(1,files)
        self.assertEqual(self.sync()['parts'],3)
        del row[field.FILES_COLUMN+' 2']
        self.assertEqual(field.backfill(self.store),1)
        self.assertTrue(row[field.FILES_COLUMN+' 2'])
        self.store.files[self.sid,1]=files[:10]
        self.assertEqual(self.sync()['parts'],1)
        self.assertEqual(row[field.FILES_COLUMN+' 2'],'')
        self.assertEqual(row[field.FILES_COLUMN+' 3'],'')
        self.assertNotIn('_parts',field.read_policy(row))
        self.assertNotIn(str(files[-1]['id']),field.read_policy(row))

    def test_truncated_embedded_row_and_explicit_first_page_approvals(self):
        files=[attachment(i) for i in range(125)]
        row=self.store.job(1,files[:100])
        self.sync()
        old=field.read_policy(row)
        self.store.files[self.sid,1]=files
        self.assertEqual(field.backfill(self.store),1)
        first=json.loads(row[field.FILES_COLUMN])
        self.assertTrue(set(old).issubset(first))
        self.assertIn(str(files[-1]['id']),field.read_policy(row))
        self.assertEqual(field.backfill(self.store),0)

    def test_held_refresh_is_explicit_scoped_and_never_uploads(self):
        files=[attachment(1,'pdf'),dict(attachment(2),name='NTP.pdf'),attachment(3,'zip')]
        row=self.store.job(1,files,Status='On hold',**{field.FACTS_COLUMN:'{"comments":"Preserve me."}'})
        self.assertTrue(self.sync(force=True)['skipped'])
        self.assertFalse(field.backfill(self.store))
        for title,allow in [('Synthetic site',False),('Wrong site',True),('',True)]:
            with self.assertRaises(ValueError):
                field.refresh_job_documents(self.store,self.sid,1,expected_title=title,allow_held=allow)
        with self.assertRaises(ValueError):
            field.refresh_job_documents(self.store,999,1,expected_title='Synthetic site',allow_held=True)
        self.assertFalse(self.store.updates or self.store.downloads)
        result=field.refresh_job_documents(self.store,self.sid,1,expected_title='Synthetic site',allow_held=True)
        self.assertEqual(result['officeOnly'],2)
        self.assertEqual(self.store.uploads,0)
        self.assertEqual(row['Status'],'On hold')
        self.assertEqual(set(self.store.updates[-1][2]),{field.FILES_COLUMN,field.REVIEW_COLUMN})
        self.assertEqual(self.store.downloads,[files[0]['id']])

    def test_header_archive_and_duplicate_rows_stay_untouched(self):
        for i,values in enumerate([{'Task Name':' '},{'Archived':True},{'Status':'Complete'},
                                  {'Status':'Canceled'},{'Portal Original Job Key':'example:4'},
                                  {'Portal Billing Status':'Submitted'}],1):
            self.store.job(i,[attachment(i)],**values)
            self.assertTrue(field.sync_row(self.store,self.sid,i,force=True)['skipped'])
        self.assertEqual(field.backfill(self.store),0)
        self.assertFalse(self.store.updates or self.store.downloads)

    def test_held_refresh_defers_instructions_until_release(self):
        files=[attachment(1,'eml')]
        self.store.data[files[0]['id']]=b'Subject: Route\r\n\r\nUse incoming port 4.'
        row=self.store.job(1,files,Status='On hold')
        field.refresh_job_documents(self.store,self.sid,1,expected_title='Synthetic site',allow_held=True)
        self.assertTrue(field.read_policy(row)['_held'])
        self.assertNotIn(field.FACTS_COLUMN,row)
        self.assertEqual(field.backfill(self.store),0)
        row['Status']='Assigned'
        self.assertEqual(field.backfill(self.store),1)
        self.assertNotIn('_held',field.read_policy(row))
        self.assertIn('Use incoming port 4.',row[field.FACTS_COLUMN])
        self.assertEqual(field.backfill(self.store),0)

    def test_one_unreadable_email_does_not_block_map_and_recovers(self):
        files=[attachment(1,'eml'),attachment(2,'pdf')]
        row=self.store.job(1,files)
        self.store.data[files[0]['id']]=TimeoutError()
        self.assertEqual(self.sync()['pending'],1)
        self.assertEqual(field.read_policy(row)[str(files[0]['id'])]['mode'],'review')
        self.assertEqual(field.read_policy(row)[str(files[1]['id'])]['mode'],'field')
        self.store.data[files[0]['id']]=b'Subject: Route\r\n\r\nUse incoming port 4.'
        self.assertEqual(self.sync()['pending'],0)
        self.assertEqual(field.read_policy(row)[str(files[0]['id'])]['mode'],'preview')
        self.assertEqual(row[field.REVIEW_COLUMN],'')

    def test_failed_redaction_retries_without_exposing_original(self):
        files=[dict(attachment(1),name='NTP.pdf')]
        row=self.store.job(1,files)
        with patch('field_pdf.prepare',side_effect=TimeoutError()) as prepare:
            self.assertIn('NTP copy unavailable.',self.sync()['review'])
            self.assertEqual(field.backfill(self.store),1)
            self.assertEqual(field.backfill(self.store),0)
            self.assertEqual(prepare.call_count,2)
        self.assertEqual(field.read_policy(row)[str(files[0]['id'])]['mode'],'office')
        self.assertEqual(self.store.uploads,0)

    def test_failure_on_one_board_does_not_starve_next_board(self):
        first=self.store.job(1,[attachment(1)])
        second=self.store.job(2,[attachment(2)],board=1)
        initial=self.store.list_row_attachments
        def listing(sid,rid):
            if rid==1:raise TimeoutError()
            return initial(sid,rid)
        with patch.object(self.store,'list_row_attachments',side_effect=listing),self.assertLogs(field.LOG):
            self.assertEqual(field.backfill(self.store),1)
        self.assertIn('Retry',first[field.REVIEW_COLUMN])
        self.assertIn(str(attachment(2)['id']),field.read_policy(second))
        self.assertEqual(field.backfill(self.store),0)
        with patch.object(field.time,'monotonic',return_value=10**12):
            self.assertEqual(field.backfill(self.store),1)
        self.assertEqual(first[field.REVIEW_COLUMN],'')

    def test_pending_review_does_not_starve_new_manual_crq(self):
        self.store.job(1,[attachment(1,'unknown')])
        self.assertEqual(field.backfill(self.store),1)
        self.store.job(2,[attachment(2)])
        row=self.store.job(3,[attachment(3,'pdf')],board=1,**{'Portal Job Type':'CRQ'})
        self.assertEqual(field.backfill(self.store),1)
        self.assertEqual(field.read_policy(row)[str(attachment(3)['id'])],{'mode':'field'})
        self.assertEqual(field.backfill(self.store),1)
        self.assertEqual([r for _,r,_ in self.store.updates],[1,3,2])

    def test_new_map_bypasses_prior_pending_cooldown(self):
        row=self.store.job(1,[attachment(1,'unknown')],**{'Portal Job Type':'CRQ'})
        self.assertEqual(field.backfill(self.store),1)
        self.assertEqual(field.backfill(self.store),0)
        self.store.files[self.sid,1].append(attachment(2,'pdf'))
        self.assertEqual(field.backfill(self.store),1)
        self.assertEqual(field.read_policy(row)[str(attachment(2)['id'])],{'mode':'field'})

    def test_old_photo_policy_rechecks_new_ntp_context_only_once(self):
        files=[attachment(1)]
        row=self.store.job(1,files)
        self.sync()
        self.assertNotIn('_ntp',field.read_policy(row))
        row['Portal Work Order']='999001'
        with patch.object(field,'image_text',return_value='PO Amount: 44.55') as read:
            self.assertEqual(field.backfill(self.store),1)
            self.assertEqual(field.backfill(self.store),0)
            self.sync()
            read.assert_called_once()
        self.assertTrue(field.read_policy(row)['_ntp'])
        self.assertEqual(field.read_policy(row)[str(files[0]['id'])],{'mode':'office'})

    def test_enabled_reader_supports_multiple_pages_of_private_files(self):
        files=[dict(attachment(i),name='Invoice.pdf') for i in range(125)]
        row=self.store.job(1,files)
        with patch.dict(os.environ,{'FIELD_POLICY_PARTS_ENABLED':'1'}):
            result=self.sync()
        self.assertEqual((result['files'],result['parts'],result['officeOnly']),(125,2,125))
        self.assertEqual(result['review'],'')
        policy=field.read_policy(row)
        self.assertTrue(all(policy[str(a['id'])]['mode']=='office' for a in files))
        self.assertFalse(self.store.downloads)

    def test_force_retains_office_only_and_unknown_pdf_needs_review(self):
        files=[attachment(i,'pdf') for i in range(3)]
        self.store.data[files[1]['id']]=TimeoutError()
        self.store.data[files[2]['id']]=b' '
        row=self.store.job(1,files,**{field.FILES_COLUMN:json.dumps({str(files[0]['id']):{'mode':'office'}})})
        with patch.object(field,'scan_text',return_value=''):
            self.assertEqual(self.sync(force=True)['pending'],2)
        self.assertEqual(field.read_policy(row)[str(files[0]['id'])],{'mode':'office'})
        self.assertIn('2 attachment',row[field.REVIEW_COLUMN])
        self.assertEqual(self.store.uploads,0)

    def test_hold_changed_during_download_and_oversized_restrictions_fail_closed(self):
        row=self.store.job(1,[attachment(3,'pdf')])
        def changed(*args):
            row['Status']='On hold'
            return b'route plan','',''
        with patch.object(self.store,'download_attachment',side_effect=changed),self.assertRaises(ValueError):
            self.sync()
        self.assertFalse(self.store.updates)
        row['Status']='Assigned'
        self.store.files[self.sid,1]=[dict(attachment(i),name='Invoice.pdf') for i in range(125)]
        with self.assertRaisesRegex(ValueError,'Private restrictions'):
            self.sync()
        self.assertFalse(self.store.updates)

if __name__=='__main__':unittest.main()
