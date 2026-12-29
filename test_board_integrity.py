"""In-memory board completeness, filtering and partial-monitor checks."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

import intake_alerts as alerts
import intake_monitor as monitor
import operations_intake as op
from smartsheet_api import SmartsheetClient, SmartsheetError
import test_intake_monitor as support


FLO=op.AREA['Florence']
COL=op.AREA['Columbia']


def board(sid,rid=1):
    data=support.sheet({'Task Name':'Synthetic outage','Status':'New','City':'Florence',
                        'Portal Project ID':'','Portal Job Type':'Outage','Portal Intake Key':'',
                        'Portal Claimed By':'','Assigned Technician':'','Portal Assigned At':''})
    data.update(id=sid,version=7,totalRowCount=1)
    data['rows'][0].update(id=rid,filteredOut=True)
    return data


class BoardIntegrity(unittest.TestCase):
    def setUp(self):
        self.store=SmartsheetClient('unused')
        self.store._request=Mock()

    def test_unfiltered_active_boards_and_history_only(self):
        for sid in (*op.SEARCH_SHEETS.values(),42):
            self.store._request.return_value=board(sid)
            self.assertEqual(len(self.store.get_sheet(sid)['rows']),1)
            query=self.store._request.call_args.kwargs['query']
            if sid==42:
                self.assertEqual(query['exclude'],'filteredOutRows')
            else:
                self.assertNotIn('exclude',query)

    def test_complete_consistent_version_across_pages(self):
        self.store._request.side_effect=[dict(board(FLO,i),totalRowCount=2) for i in (1,2)]
        result=self.store.get_sheet(FLO)
        self.assertEqual([r['id'] for r in result['rows']],[1,2])
        self.assertEqual(self.store._request.call_args.kwargs['query']['page'],2)
        self.assertIs(self.store.get_sheet(FLO),result)
        self.assertEqual(self.store._request.call_count,2)

    def test_uncounted_history_needs_matching_last_row_and_version(self):
        sid=op.SEARCH_SHEETS['History']
        snapshot=board(sid)
        del snapshot['totalRowCount']
        self.store._request.side_effect=[snapshot,deepcopy(snapshot)]
        result=self.store.get_sheet(sid,force=True)
        self.assertEqual(result['totalRowCount'],1)
        self.assertEqual(self.store._request.call_args.kwargs['query'],{'pageSize':1,'page':2})
        for change in ({'version':8},{'rows':board(sid,2)['rows']},{'rows':[]}):
            self.store._request.side_effect=[snapshot,{**snapshot,**change}]
            with self.assertRaises(SmartsheetError):
                self.store.get_sheet(sid,force=True)

    def test_no_broken_page_can_replace_or_reuse_cached_data(self):
        self.store._request.return_value=board(FLO)
        self.store.get_sheet(FLO)
        for change in ({'id':COL},{'version':8},{'totalRowCount':3},
                       {'columns':[]},{'rows':[]},{'rows':board(FLO,1)['rows']}):
            page=dict(board(FLO,2),totalRowCount=2)
            page.update(change)
            self.store._request.side_effect=[dict(board(FLO,1),totalRowCount=2),page]
            with self.subTest(change=list(change)),self.assertRaises(SmartsheetError):
                self.store.get_sheet(FLO,force=True)
            self.assertNotIn('sheet:'+str(FLO),self.store._cache)

    def test_incomplete_count_identity_columns_or_cells(self):
        original=board(FLO)
        renamed=deepcopy(original)
        next(c for c in renamed['columns'] if c['title']=='Portal Job Type')['title']='Other'
        for bad in (renamed,dict(original,id=COL),dict(original,rows=[]),dict(original,totalRowCount=0),
                    dict(original,columns=[]),dict(original,rows=[{'id':1,'cells':[{'columnId':999}]}]),
                    dict(original,rows=original['rows']*2,totalRowCount=2),
                    {'columns':[],'rows':[]},dict(original,rows=[{'id':1}])):
            self.store._request.return_value=bad
            with self.assertRaises(SmartsheetError):
                self.store.get_sheet(FLO,force=True)


class IndependentAlerts(unittest.TestCase):
    def setUp(self):
        self.t=support.Monitor()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.t.sheets[1]=support.sheet(self.t.quiet)
        self.t.sheets[FLO]=board(FLO)
        self.t.sheets[COL]=dict(board(COL),rows=[])

    def scan(self):
        stats={}
        with patch('builtins.print'):
            monitor.reconcile(self.t.store,self.t.db,'token',1,stats,at=self.t.now)
        return stats

    def test_one_missing_board_does_not_silence_an_unassigned_outage(self):
        monitor._conditions(self.t.db,'assignment',{'action:columbia:44':('Other','Outage assignment is missing','columbia:44')})
        for _ in range(4):
            stats=self.scan()
            self.assertEqual(stats['unavailableBoards'],['Columbia'])
            self.assertEqual(stats['watchErrors'],1)
            self.assertEqual(stats['unassignedOutages'],1)
            self.assertNotIn('watchChecked',stats)
            self.assertEqual(len(self.t.messages),2)
            for m in self.t.messages:
                self.assertEqual(str(m['To']),alerts.RECIPIENT)
                self.assertFalse(m['Cc'] or m['Bcc'])
        self.assertEqual(sum('job=florence%3A1' in m.get_content() for m in self.t.messages),1)
        self.assertEqual(sum('Job sheet unavailable: Columbia' in m.get_content() for m in self.t.messages),1)
        lookup="SELECT active FROM intake_conditions WHERE name='assignment/action:columbia:44'"
        self.assertEqual(self.t.conn.execute(lookup).fetchone()[0],1)
        self.t.sheets[COL].update(totalRowCount=0)
        self.assertIn('watchChecked',self.scan())
        self.assertEqual(self.t.conn.execute(lookup).fetchone()[0],0)
        self.assertEqual(len(self.t.messages),2)
        self.t.store._request.assert_not_called()

    def test_missing_type_cannot_retire_a_prior_alert(self):
        self.t.sheets[COL].update(totalRowCount=0)
        self.assertEqual(self.scan()['unassignedOutages'],1)
        next(c for c in self.t.sheets[FLO]['columns'] if c['title']=='Portal Job Type')['title']='Other'
        stats=self.scan()
        self.assertEqual(stats['unavailableBoards'],['Florence'])
        self.assertNotIn('watchChecked',stats)
        self.assertEqual(self.t.conn.execute("SELECT active FROM intake_conditions WHERE name='assignment/action:florence:1'").fetchone()[0],1)
        self.assertEqual(len(self.t.messages),2)
