"""Synthetic relocation with non-destructive failure injection."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import json
import sqlite3
import unittest
import intake_archive as archive
import operations_intake as op


class Boards:
    def __init__(self):
        self.history=op.SEARCH_SHEETS['History']
        self.writes=[]
        self.fail=''
        self.shares=[{'accessLevel':'OWNER'}]
        self.sheets={self.history:{'id':self.history,'version':5,'name':'History','rows':[],
          'columns':[{'id':1,'title':'Task Name','type':'TEXT_NUMBER','primary':True},
                     {'id':2,'title':'Portal Original Job Key','type':'TEXT_NUMBER'},
                     {'id':3,'title':'Portal Intake Key','type':'TEXT_NUMBER'},
                     {'id':4,'title':'Status','type':'PICKLIST','options':['Complete','Available']}]}}
        self.sheets[8]={'name':archive.NAME,'id':8,'accessLevel':'OWNER','version':1,'rows':[],
                        'workspace':{'id':7},
                        'columns':[dict(c,id=c['id']+20) for c in self.sheets[self.history]['columns']]}
        self.files={}
        self.discussions={}
        for rid in (11,12,21,22):
            number=rid//10
            vals=['Synthetic site '+str(number),'market:'+str(number),'source'+str(number),'Complete']
            self.sheets[self.history]['rows'].append({'id':rid,'cells':[{'columnId':n,'value':x} for n,x in enumerate(vals,1)]})
            self.files[rid]=[{'id':rid*1000+j,'name':f'file-{j}.pdf','sizeInKb':j+1,'attachmentType':'FILE',
                             'createdAt':'2025-05-05T00:00:00Z','mimeType':'application/pdf'} for j in range(25 if number==1 else 14)]

    def invalidate(self,*args):
        pass

    def _request(self,method,path,*,body=None,query=None,retries=1):
        parts=path.strip('/').split('/')
        if method=='GET':
            if path=='/sheets':
                return {'data':[{'id':k,'name':v['name']} for k,v in self.sheets.items()]}
            if path=='/shares':
                assert query['sharingInclude']=='WORKSPACE'
                return {'items':self.shares}
            if int(parts[1]) not in self.sheets:
                raise ValueError('Unknown destination.')
            sheet=self.sheets[int(parts[1])]
            if len(parts)==2:
                return dict(deepcopy(sheet),totalRowCount=len(sheet['rows']))
            if parts[-1]=='version':
                return {'version':sheet['version']+int(self.fail=='version')}
            if parts[-1]=='discussions':
                return {'data':self.discussions.get(int(parts[3]),[])}
            if parts[-1]=='attachments':
                files=self.files[int(parts[3])]
                return {'data':deepcopy(files),'totalCount':len(files)+int(self.fail=='pagination')}
            raise AssertionError(path)
        assert method=='POST' and retries==1
        self.writes.append((path,body))
        assert path==f'/sheets/{self.history}/rows/move'
        assert body['to']=={'sheetId':8} and query=={'include':'attachments,discussions','ignoreRowsNotFound':'false'}
        if self.fail=='before':
            raise TimeoutError
        for rid in body['rowIds']:
            rows=self.sheets[self.history]['rows']
            row=next(x for x in rows if x['id']==rid)
            rows.remove(row)
            for c in row['cells']:
                c['columnId']+=20
            row['id']+=100
            self.files[rid+100]=self.files.pop(rid)
            self.sheets[8]['rows'].append(row)
        if self.fail=='after':
            raise TimeoutError
        if self.fail=='loss':
            self.files[112].pop()
        return {'resultCode':0}


class Archive(unittest.TestCase):
    def setUp(self):
        self.store=Boards()
        self.conn=sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.args={'destination':8,'expires':(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),'pairs':[[11,12],[21,22]]}
        self.rows=self.store.sheets[self.store.history]['rows']

    def call(self,**kwargs):
        return archive.run(self.store,lambda:self.conn,json.dumps({**self.args,**kwargs}))

    def test_preserve_all_files_and_idempotent(self):
        result=self.call()
        self.assertEqual(result,{'moved':2,'verified':2,'attachments':39,'destination':8})
        self.assertEqual([r['id'] for r in self.rows],[11,21])
        self.assertEqual(self.call(destination=8),dict(result,moved=0))
        self.assertEqual(self.call(),dict(result,moved=0))
        self.assertEqual(len(self.store.writes),1)
        self.assertEqual(self.store.writes[-1][1]['rowIds'],[12,22])

    def test_changed_date_or_name_stops_before_write(self):
        for attr in ('name','createdAt','sizeInKb','mimeType'):
            before=deepcopy(self.store.files[22])
            self.store.files[22][-1][attr]='changed'
            with self.assertRaises(ValueError):
                self.call()
            self.store.files[22]=before
        self.assertFalse(self.store.writes)

    def test_bad_cell_missing_key_and_incomplete_job(self):
        for idx,value in ((0,'different'),(1,''),(2,''),(3,'Available')):
            original=deepcopy(self.rows)
            if idx:
                self.rows[0]['cells'][idx]['value']=value
            self.rows[1]['cells'][idx]['value']=value
            with self.assertRaises(ValueError):
                self.call()
            self.rows[:]=original
        self.assertFalse(self.store.writes)

    def test_no_children_links_or_discussions(self):
        self.store.discussions[21]=[{'id':1}]
        with self.assertRaises(ValueError):
            self.call()
        self.store.discussions.clear()
        self.rows[3]['cells'][0]['formula']='formula'
        with self.assertRaises(ValueError):
            self.call()
        self.rows[3]['cells'][0].pop('formula')
        self.rows.append({'id':15,'parentId':12,'cells':[]})
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.store.writes)

    def test_selection_must_be_current_unique_explicit(self):
        for options in ({'pairs':[]},{'pairs':[[11,12],[12,13]]},{'pairs':[[11,12],[21,22],[31,32]]},
                        {'pairs':[[11,True]]},{'destination':999},{'expires':'2020-01-01T00:00:00Z'},
                        {'expires':'2100-01-01T00:00:00Z'},{'extra':1}):
            with self.assertRaises(ValueError):
                self.call(**options)
        self.assertFalse(self.store.writes)

    def test_share_permission_and_version_checks(self):
        self.store.shares.append({'accessLevel':'VIEWER'})
        with self.assertRaises(ValueError):
            self.call()
        self.store.shares.pop()
        self.store.fail='version'
        with self.assertRaises(ValueError):
            self.call(destination=8)
        self.assertEqual(len(self.store.writes),0)
        self.assertEqual(len(self.rows),4)

    def test_incomplete_listing_stops(self):
        self.store.fail='pagination'
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.store.writes)

    def test_lost_response_reads_both_ends_once(self):
        self.store.fail='after'
        self.assertEqual(self.call()['attachments'],39)
        self.assertEqual(len(self.store.writes),1)

    def test_failure_before_commit_never_reissues(self):
        self.store.fail='before'
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.call()
        self.assertEqual(len(self.store.writes),1)
        self.assertEqual(len(self.rows),4)

    def test_failed_verification_does_not_repeat_move(self):
        self.store.fail='loss'
        for _ in range(2):
            with self.assertRaises(ValueError):
                self.call()
        self.assertEqual(len(self.store.writes),1)


if __name__=='__main__':
    unittest.main()
