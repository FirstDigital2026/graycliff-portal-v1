"""Regression tests for varied light dispatch instructions and review recovery."""
import unittest
from datetime import datetime, timezone, timedelta
from html import escape
from unittest.mock import Mock, patch
import operations_intake as op


class LightRecovery(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.get_sheet.return_value = {'columns': [], 'rows': []}
        self.body = (
            "Office: 808 Other Drive, Columbia, SC 29201\n"
            "From: Dispatch <test@spectrum.com>\nSubject: [EXTERNAL] RE: FTTP TC Low Light 2Z99E\n"
            "Please send out a splicer to 123 W TEST 4TH HWY B, SCRANTON, SC 29591. "
            "Customer offline. Please collect proof of light.\nPID: 7999901\n"
            "From: Lead <lead@spectrum.com>\nSubject: FTTP TC Low Light 2Z99E\n"
            "123 W TEST 4TH HWY B, SCRANTON, SC 29591-0000\nNODE 2Z99E\n"
        )
        self.mail = {'subject': 'Fw: [EXTERNAL] RE: FTTP TC Low Light 2Z99E',
                     'from': {'emailAddress': {'address':'test@graycliffent.com'}},
                     'body': {'content': self.body}}

    def test_recover_current_forward_once_and_preserve_unit(self):
        now = datetime.now(timezone.utc)
        fields = {'State':'Needs review', 'Subject':self.mail['subject'],
                  'Detail':op.LOCATION_HOLD+' Office alert: Accepted.',
                  'Received At':(now-timedelta(minutes=8)).isoformat()}
        self.assertTrue(op.morning_light_retry(fields,now))
        for change in [{'State':'Imported'},{'Job Key':'florence:42'},
                       {'Received At':(now-timedelta(days=2)).isoformat()}]:
            self.assertFalse(op.morning_light_retry({**fields, **change},now))
        item = op.message_item(self.store, self.mail, [], allow_body_dispatch=False, morning_light_retry_detail=op.LOCATION_HOLD)
        self.assertEqual((item['address'],item['city'],item['market'],item['pid'],item['type']),
                         ('123 W TEST 4TH HWY B','Scranton','Florence','7999901','Outage'))
        old = {'Task Name':'7999901 · 123 W TEST 4TH HWY B', 'City':'Scranton',
               'Portal Job Type':'Outage','Portal Project ID':'7999901','Status':'Complete'}
        match = ('Florence', op.AREA['Florence'], {'id':44}, old)
        with patch.object(op,'thread_match',return_value=match), patch.object(op,'locate',return_value=match), \
                patch.object(op,'ensure_columns'), patch.object(op,'write') as write:
            state = {'created':0, 'updated':0}
            op.save_job_row(self.store,self.mail,item,'a'*64,state,None)
            self.assertEqual((state['created'],state['updated']),(0,1))
            self.assertNotIn('Status',write.call_args.args[2])
            self.store.list_sheets.assert_not_called()

    def test_outlook_html_and_wording(self):
        for verb in ('roll a splicer over', 'send a splicer out', 'send out a splicer', 'dispatch a fiber splicer'):
            text = self.body.replace('send out a splicer',verb)
            self.mail['body']={'contentType':'html','content':''.join('<div>'+escape(line)+'</div>' for line in text.splitlines())}
            item = op.message_item(self.store,self.mail,[])
            self.assertEqual((item['type'],item['market']),('Outage','Florence'))

    def test_no_stale_or_conflicting_dispatch(self):
        for text in (self.body.replace('Please send','If approved please send'),
                     self.body.replace('Please send','Do not send'),
                     self.body.replace(' B, SCRANTON',' C, SCRANTON',1),
                     self.body.replace('Please send','Disregard. Please send'),
                     self.body+'Service restored.'):
            self.mail['body']['content'] = text
            with self.assertRaises(ValueError):
                op.forwarded_pid_light_dispatch(self.mail,[],[])


if __name__ == '__main__':
    unittest.main()
