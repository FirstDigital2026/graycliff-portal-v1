"""Synthetic HFC dispatches, no recorded sites or identities."""
import unittest

import intake_outage_evidence as outages
import intake_node_site as node_site
from test_outage_evidence import forward

TITLE = '2Z123 HFC Node no light'
ROUTE = 'N Example Dr and Sampleburgh Way'
CORNER = 'N Example Dr and Sampleberg Way'
ORDER = 'Please send a crew rolling toward '+ROUTE+' in Florence.'
REPORT = 'Node is at the corner of '+CORNER+' in Florence SC.'


def dispatch(request=ORDER, report=REPORT, title=TITLE, *, outer='', files=(), docs=(), html=False):
    msg = forward(request, report, title, outer=outer, html=html)
    return outages.forwarded_outage(msg,files,docs)


class NodeSite(unittest.TestCase):
    def test_original_location_preferred_for_same_crossing(self):
        for html in (False,True):
            item = dispatch(html=html)
            self.assertEqual((item['address'],item['city'],item['type']),(CORNER,'Florence','Outage'))
            self.assertEqual((item['pid'],item['wo']),('',''))

    def test_reports_are_tied_to_same_service_and_subject(self):
        for report in ('',REPORT.replace('Florence','Aiken'),REPORT.replace(' SC.',' NC.'),
                       REPORT.replace('Example','Another'),REPORT.replace('N Example','S Example'),
                       REPORT.replace('Dr','Rd'),REPORT.replace('Way','St'),
                       REPORT.replace('Sampleberg','Simplerberg'),REPORT.replace('Sampleberg','Sample'),
                       REPORT.replace('Node is','Node was'),REPORT+' Address changed.',
                       REPORT+'\nFrom: another@spectrum.com\nSubject: '+TITLE+'\n'+REPORT):
            with self.subTest(report=report):
                self.assertEqual(dispatch(report=report)['address'],ROUTE)
        for source in ['thirdparty@example.invalid','field@charter.com.example.invalid']:
            msg = forward(ORDER,REPORT,TITLE)
            msg['body']['content']=msg['body']['content'].replace('field@charter.com',source)
            self.assertEqual(outages.forwarded_outage(msg,[],[])['address'],ROUTE)
        msg=forward(ORDER,REPORT,TITLE)
        msg['body']['content']=msg['body']['content'].replace('Subject: '+TITLE,'Subject: 2Z456 HFC Node no light')
        self.assertEqual(outages.forwarded_outage(msg,[],[])['address'],ROUTE)

    def test_corrections_and_definitive_routes_are_preserved(self):
        for order in ['Correction. '+ORDER,ORDER+' Spelling confirmed.',ORDER+' 2Z456',
                      ORDER.replace('toward','to'),ORDER+' Use this route.']:
            self.assertEqual(dispatch(order)['address'],ROUTE)
        self.assertEqual(dispatch(outer='Updated directions.')['address'],ROUTE)
        self.assertFalse(node_site._matching_roads('Testburg Dr and Exampleburgh Way',
                                                  'Testberg Dr and Exampleberg Way'))

    def test_new_map_suppresses_spelling_fallback(self):
        for material in [dict(files=[{'name':'map.pdf'}]),dict(docs=[('plan.pdf','site plan')]),
                         dict(files=[{'name':'image001.png','isInline':True,'contentType':'image/png'}])]:
            self.assertEqual(dispatch(**material)['address'],ROUTE)
        msg = forward(ORDER,REPORT,TITLE)
        msg['hasAttachments']=True
        self.assertEqual(outages.forwarded_outage(msg,[],[])['address'],ROUTE)

    def test_inline_image_must_be_linked_only_in_old_report(self):
        image = {'name':'image001.png','isInline':True,'contentType':'image/png'}
        tag = '<img src="cid:image001.png@abcd">'
        for prefix,tail,expected in [('',tag,CORNER),(tag,'',ROUTE),(tag,tag,ROUTE)]:
            msg=forward(ORDER,REPORT,TITLE)
            msg['body']['content']=msg['body']['content'].replace(ORDER,prefix+ORDER).replace(REPORT,REPORT+tail)
            self.assertEqual(outages.forwarded_outage(msg,[image],[])['address'],expected)


if __name__=='__main__':
    unittest.main()
