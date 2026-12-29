"""Synthetic offline checks for private historical job recognition."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import unittest
from unittest.mock import patch
import intake_replay as rp
from test_assignment_evidence import mail,order


class Replay(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.m = dict(mail('Service request','Please repair the MST.\nPID: 7999181\n50 Example Rd, Florence SC'),id='one',internetMessageId='<one@example.invalid>')
        self.spec = {'from':(self.now-timedelta(days=90)).isoformat(),'until':self.now.isoformat(),
                     'expires':(self.now+timedelta(minutes=5)).isoformat(),'run':'ab00de99',
                     'keys':[rp.fingerprint(self.m['internetMessageId'])]}
        self.enterContext(patch.object(rp.graph,'_request',side_effect=AssertionError('Unexpected network call')))
        self.enterContext(patch.object(rp.intake,'save_message',side_effect=AssertionError('Live save')))

    def test_reader_never_raises_an_inherited_memory_limit(self):
        from unittest.mock import Mock
        from intake_pdf_text import apply_reader_limit
        mb = 1024**2
        for soft,hard,expected in [(-1,-1,320),(256,256,256),(256,320,256),(400,500,320)]:
            resource = Mock(RLIM_INFINITY=-1, RLIMIT_AS=9)
            resource.getrlimit.return_value = tuple(n*mb if n>0 else n for n in (soft,hard))
            apply_reader_limit(resource)
            resource.setrlimit.assert_called_once_with(9,(expected*mb,expected*mb))

    def test_boundaries(self):
        for edit in ({'expires':self.now.isoformat()},{'until':(self.now+timedelta(days=1)).isoformat()},
                     {'from':(self.now-timedelta(days=180)).isoformat()},{'keys':[]},{'keys':self.spec['keys']*2},
                     {'keys':['bad']},{'run':'not a label'}):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                rp.config(json.dumps(dict(self.spec,**edit)),self.now)
        with patch.dict(rp.os.environ,{rp.SETTING:''}),patch.object(rp.subprocess,'Popen') as spawn:
            rp.launch()
            spawn.assert_not_called()

    def test_no_live_store_or_notifications(self):
        boards=rp.SimulatedBoards()
        with patch.object(rp.intake,'notify_import_assignment') as phone,patch('intake_receipt.finish') as send:
            first=rp.simulate(self.m,[],boards)
            self.assertEqual(first[0][:3],(1,'Florence','Standard'))
            self.assertEqual(rp.simulate(self.m,[],boards)[0][0],0)
            self.assertEqual(sum(len(s['rows']) for s in boards.boards.values()),1)
            phone.assert_not_called()
            send.assert_not_called()

    def test_real_row_builder_and_private_output(self):
        original=mail('Re: 7999820 110 Fictional Rd Aiken Push Light','This one is due 1.2.27')
        with patch.object(rp.graph,'_candidate_document_texts',return_value=order()):
            verdict=rp.verdict(dict(original,id='x'),[])
        self.assertEqual(verdict[0][:3],['new','Columbia','Standard'])
        self.assertEqual(verdict[0][4],rp.fingerprint('7999800')[:12])
        self.assertNotIn('Fictional',str(verdict))

    def test_limit_and_redaction(self):
        with patch.object(rp.graph,'list_attachment_metadata',return_value=[{'size':rp.LIMIT+1}]):
            self.assertEqual(rp.examine('fake',self.m),['oversize'])
        with patch.object(rp.intake,'message_item',side_effect=ValueError('Address conflict at 50 Example Rd')):
            self.assertEqual(rp.verdict(self.m,[]),['conflict'])

    def test_file_page_is_complete_and_inline_images_are_metadata_only(self):
        data = [{'name':'map.pdf','id':'a','contentBytes':'data'},
                {'name':'logo.png','isInline':True,'id':'b','contentType':'image/png','contentBytes':'data'}]
        with patch.object(rp.graph,'list_attachment_metadata',return_value=data), \
             patch.object(rp.graph,'list_attachments',side_effect=[data[:1],[dict(x) for x in data]]), \
             patch.object(rp,'verdict',return_value=['tested']) as parser:
            self.assertEqual(rp.examine('fake',self.m),['provider'])
            self.assertEqual(rp.examine('fake',self.m),['tested'])
        inputs=parser.call_args.args[1]
        self.assertIn('contentBytes',inputs[0])
        self.assertNotIn('contentBytes',inputs[1])

    def test_only_named_sources_once(self):
        out=io.StringIO()
        with patch.object(rp.graph,'access_token',return_value='fake'), \
             patch.object(rp.graph,'message_pages',return_value=[[dict(self.m,internetMessageId='other')],[self.m,self.m]]), \
             patch.object(rp.graph,'list_attachment_metadata',return_value=[]) as files,redirect_stdout(out):
            rp.run(rp.config(json.dumps(self.spec),self.now))
        files.assert_called_once_with('fake','one')
        self.assertIn('remaining 0',out.getvalue())
        self.assertIn('new',out.getvalue())
        for value in ('Example Rd','7999181','example.invalid','Service request'):
            self.assertNotIn(value,out.getvalue())


if __name__=='__main__':
    unittest.main()
